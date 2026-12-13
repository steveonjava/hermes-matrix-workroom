"""Deterministic Matrix room creation, separate from the originating agent turn."""
from __future__ import annotations

import asyncio
from contextlib import closing
import hashlib
import json
import logging
import os
import re
import sqlite3
import stat
import time
from urllib.parse import quote, unquote, urlsplit

import httpx

from agent.secret_scope import get_secret
from plugins.plugin_storage import plugin_data_dir


NAME = 'matrix-workroom'
STAMP = 'org.hermes.matrix_workroom.request'
ENCRYPTION = 'm.megolm.v1.aes-sha2'

DENIED = ('Use this command as the configured owner in an invite-only room with just you and this Hermes agent. '
          'The origin must be encrypted unless the profile explicitly allows a private unencrypted origin.')
UNAVAILABLE = 'Workroom is not configured for this Matrix profile.'
FAILED = 'Workroom preflight failed; no create request was sent by this attempt.'
UNKNOWN = ('I could not verify this workroom. Check your Matrix invites before sending a new command; '
           'this message will not be used to create a second room.')
BASE = '/_matrix/client/v3'
ROOM_ID = re.compile(r'![A-Za-z0-9_+=/.:\-]{1,254}')
EVENT_ID = re.compile(r'\$[A-Za-z0-9_+=/.:\-]{1,254}')
MXID = re.compile(r'@[a-z0-9._=/+\-]+:[A-Za-z0-9.\-]+(?::[0-9]{1,5})?')
MAX_SCAN = 128
RUN_TIMEOUT = 16
log = logging.getLogger(__name__)


class Unverified(ValueError):
    pass


HELP = '''**🛠 Workroom help**
• `!workroom new <name>` — create a private, encrypted workroom.
• `!workroom list` — show open workrooms and your membership.
• `!workroom list closed` — show closed workrooms.
• `!workroom status` — see which rooms are running or need you.
• `!workroom close <target>` — remove a room from the open list.
• `!workroom reopen <target>` — put it back on the open list.
• `!workroom reinvite <room link>` — get an invite back to a room you left.
• `!workroom help` — show this help.

Use `here` for close or reopen inside that workroom, or paste its Matrix link.
Close and reopen change only the list; they don't stop a turn or change membership.
`/workroom` also works if your client sends slash commands to the bot.'''


def parse_args(raw):
    if not isinstance(raw, str) or len(raw) > 1024 or not raw.isprintable():
        return None
    parts = raw.split(maxsplit=1)
    if not parts:
        return None
    verb = parts[0].lower()
    value = parts[1].strip() if len(parts) == 2 else ''
    if verb == 'new' and 1 <= len(value) <= 64:
        return verb, value
    if (verb == 'list' and value in ('', 'closed')) or (verb == 'status' and not value):
        return verb, value
    if verb in ('close', 'reopen') and value == 'here':
        return verb, value
    if verb in ('close', 'reopen', 'reinvite') and room_from_link(value):
        return verb, value
    return None


def matches(pattern, value):
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def server(mxid):
    return mxid.split(':', 1)[1]


def https_origin(value):
    parts = urlsplit(value)
    return (value.isascii() and value.isprintable() and not any(c.isspace() or c in '\\?#' for c in value)
            and parts.scheme == 'https' and parts.hostname and not parts.path
            and parts.username is None and parts.password is None
            and (parts.port is None or 0 < parts.port <= 65535))


def creation_request(title, owner, key):
    # Adapted from Matrix Utils' newroom creation_request (MIT; see THIRD-PARTY-NOTICES.txt).
    return {
        'name': title, 'preset': 'private_chat', 'visibility': 'private',
        'invite': [owner], 'is_direct': False,
        'creation_content': {'m.federate': False, STAMP: key},
        'initial_state': [
            {'type': 'm.room.encryption', 'state_key': '', 'content': {'algorithm': ENCRYPTION}},
            {'type': 'm.room.history_visibility', 'state_key': '', 'content': {'history_visibility': 'joined'}},
            {'type': 'm.room.guest_access', 'state_key': '', 'content': {'guest_access': 'forbidden'}},
        ],
        'power_level_content_override': {'invite': 50},
    }


def room_path(room_id):
    return f'{BASE}/rooms/{quote(room_id, safe="")}'


def room_link(room_id, via):
    return f'https://matrix.to/#/{quote(room_id, safe="!")}?via={quote(via, safe="")}'


def room_from_link(value):
    if not value.startswith('https://matrix.to/#/'):
        return None
    path = value[len('https://matrix.to/#/'):].partition('?')[0]
    # This is a local identifier parser, never a URL the plugin visits. Refuse event paths.
    if '/' in path:
        return None
    room = unquote(path, errors='replace')
    return room if matches(ROOM_ID, room) else None


def link(room_id, via, membership):
    status = 'invited' if membership == 'invite' else 'joined'
    return f'Workroom ready ({status}): {room_link(room_id, via)}'


def receipt_path(*, create=False):
    path = plugin_data_dir(NAME) / 'requests.sqlite3'
    if create:
        try:
            os.close(os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600))
        except FileExistsError:
            pass
    try:
        mode = path.lstat().st_mode
    except FileNotFoundError:
        if not create:
            return None
        raise
    if not stat.S_ISREG(mode) or (os.name == 'posix' and mode & 0o077):
        raise Unverified('receipt file is not private and regular')
    return path


def ledger(operation, key, room_id=None):
    path = receipt_path(create=True)
    with closing(sqlite3.connect(path, timeout=0.75, isolation_level=None)) as db:
        db.execute('PRAGMA synchronous=FULL')
        db.execute('CREATE TABLE IF NOT EXISTS requests (request_key TEXT PRIMARY KEY, room_id TEXT)')
        if operation == 'reserve':
            # Autocommit before any POST. Only an actually inserted row grants the right to send.
            won = db.execute('INSERT OR IGNORE INTO requests VALUES (?, NULL)', (key,)).rowcount == 1
            row = db.execute('SELECT room_id FROM requests WHERE request_key = ?', (key,)).fetchone()
            if row is None or (row[0] is not None and not matches(ROOM_ID, row[0])):
                raise Unverified('invalid receipt')
            return won, row[0]
        if operation == 'record' and matches(ROOM_ID, room_id):
            if db.execute('UPDATE requests SET room_id = ? WHERE request_key = ? AND (room_id IS NULL OR room_id = ?)',
                          (room_id, key, room_id)).rowcount == 1:
                return None
        raise Unverified('conflicting receipt')


class Matrix:
    def __init__(self, client):
        self.client = client

    async def request(self, method, path, kind=dict, *, body=None):
        # Bound both in-flight time (the caller's deadline) and decoded response size.
        chunks = bytearray()
        async with self.client.stream(method, path, json=body) as response:
            response.raise_for_status()
            async for chunk in response.aiter_bytes(chunk_size=16384):
                if len(chunks) + len(chunk) > 2 * 1024 * 1024:
                    raise Unverified('response too large')
                chunks.extend(chunk)
        value = json.loads(chunks)
        if not isinstance(value, kind):
            raise Unverified('unexpected response')
        return value

    async def state(self, room_id):
        result = {}
        for event in await self.request('GET', f'{room_path(room_id)}/state', list):
            if not isinstance(event, dict):
                raise Unverified('non-object state')
            kind, key, content = event.get('type'), event.get('state_key'), event.get('content')
            if not isinstance(kind, str) or not isinstance(key, str) or not isinstance(content, dict):
                raise Unverified('malformed state')
            if (kind, key) in result:
                raise Unverified('duplicate state')
            result[kind, key] = event
        return result

    async def find(self, key):
        rooms = (await self.request('GET', f'{BASE}/joined_rooms')).get('joined_rooms')
        if not isinstance(rooms, list) or len(rooms) > MAX_SCAN or not all(matches(ROOM_ID, r) for r in rooms):
            raise Unverified('inconclusive recovery index')
        found = None
        for room in rooms:
            create = await self.request('GET', f'{room_path(room)}/state/m.room.create/')
            if create.get(STAMP) == key:
                if found is not None:
                    raise Unverified('more than one stamped room')
                found = room
        return found


def state_value(state, event_type, field):
    return state.get((event_type, ''), {}).get('content', {}).get(field)


def active_members(state):
    result = {}
    for (kind, key), row in state.items():
        if kind != 'm.room.member':
            continue
        member = row['content'].get('membership')
        if member not in ('invite', 'join', 'knock', 'leave', 'ban'):
            raise Unverified('unknown membership')
        if member in ('invite', 'join', 'knock'):
            result[key] = member
    return result


def is_encrypted_private(state):
    return (state_value(state, 'm.room.encryption', 'algorithm') == ENCRYPTION
            and state_value(state, 'm.room.join_rules', 'join_rule') == 'invite')


async def native_origin(matrix, room_id, event_id, owner, bot, operation, allow_unencrypted):
    event = await matrix.request('GET', f'{room_path(room_id)}/event/{quote(event_id, safe="")}')
    sent = event.get('origin_server_ts')
    if (event.get('sender') != owner or event.get('event_id') != event_id
        or event.get('room_id', room_id) != room_id or 'state_key' in event
        or type(sent) is not int or not -60 <= time.time() - sent / 1000 <= 600
        or (isinstance(event.get('unsigned'), dict) and 'redacted_because' in event['unsigned'])):
        return False
    kind = event.get('type')
    if kind != 'm.room.encrypted':
        if not allow_unencrypted or kind != 'm.room.message':
            return False
        content = event.get('content')
        if not isinstance(content, dict) or content.get('msgtype') != 'm.text' or 'm.new_content' in content:
            return False
        relation = content.get('m.relates_to', {})
        body = content.get('body')
        if (not isinstance(relation, dict) or relation.get('rel_type') == 'm.replace'
            or not isinstance(body, str) or not body.isprintable()):
            return False
        words = body.split(maxsplit=1)
        if len(words) != 2 or words[0].lower() not in ('!workroom', '/workroom') or parse_args(words[1]) != operation:
            return False
    state = await matrix.state(room_id)
    if (state_value(state, 'm.room.join_rules', 'join_rule') != 'invite'
        or active_members(state) != {owner: 'join', bot: 'join'}):
        return False
    if kind == 'm.room.encrypted':
        return state_value(state, 'm.room.encryption', 'algorithm') == ENCRYPTION
    # The exception is for genuinely unencrypted rooms, not a plaintext event in an encrypted room.
    return not any(event_type == 'm.room.encryption' for event_type, _ in state)


async def verified_room(matrix, room_id, owner, bot, key, *, new_title=None):
    state = await matrix.state(room_id)
    members = active_members(state)
    creator = state.get(('m.room.create', ''), {})
    member = state.get(('m.room.member', owner), {}).get('content', {}).get('membership')
    title = state_value(state, 'm.room.name', 'name')
    if (not is_encrypted_private(state) or members.get(bot) != 'join' or set(members) - {owner, bot}
        or member not in ('invite', 'join', 'leave') or creator.get('sender') != bot
        or state_value(state, 'm.room.create', STAMP) != key
        or state_value(state, 'm.room.create', 'm.federate') is not False
        or state_value(state, 'm.room.history_visibility', 'history_visibility') != 'joined'
        or state_value(state, 'm.room.guest_access', 'guest_access') != 'forbidden'
        or not isinstance(title, str) or not title.isprintable() or not 1 <= len(title) <= 64
        or (new_title is not None and (member not in ('join', 'invite') or title != new_title))
        or (new_title is None and any(k == 'm.room.member' and mxid not in {owner, bot} for k, mxid in state))):
        raise Unverified('workroom policy did not match')
    visibility = await matrix.request('GET', f'{BASE}/directory/list/room/{quote(room_id, safe="")}')
    if visibility.get('visibility') != 'private':
        raise Unverified('room listed publicly')
    return title, member


async def execute_command(ctx, operation, source):
    maybe_created = False
    verb, title = operation
    try:
        platform = getattr(source, 'platform', None)
        origin, event = getattr(source, 'chat_id', None), getattr(source, 'message_id', None)
        if (getattr(platform, 'value', platform) != 'matrix' or getattr(source, 'is_bot', True)
            or not matches(ROOM_ID, origin) or not matches(EVENT_ID, event)):
            return DENIED
        owner = await asyncio.to_thread(ctx.get_config, 'owner_mxid')
        if not matches(MXID, owner):
            return UNAVAILABLE
        if getattr(source, 'user_id', None) != owner:
            return DENIED

        allow_unencrypted = (await asyncio.to_thread(ctx.get_config, 'allow_unencrypted_origin', False)) is True
        bot = get_secret('MATRIX_USER_ID')
        host = (get_secret('MATRIX_HOMESERVER') or '').rstrip('/')
        token = get_secret('MATRIX_ACCESS_TOKEN')
        if (not matches(MXID, bot) or bot == owner or server(bot) != server(owner) or not token
            or (get_secret('MATRIX_E2EE_MODE') or '').strip().lower() != 'required' or not https_origin(host)):
            return UNAVAILABLE
        # The delivery's identity is independent of aliases for the HTTPS endpoint.
        key = hashlib.sha256(json.dumps([NAME, bot, origin, event], separators=(',', ':')).encode()).hexdigest()
        async with asyncio.timeout(RUN_TIMEOUT), httpx.AsyncClient(
            base_url=host, headers={'Authorization': f'Bearer {token}'}, timeout=5.0,
            trust_env=False, follow_redirects=False,
        ) as client:
            matrix = Matrix(client)
            profile = await matrix.request('GET', f'{BASE}/account/whoami')
            if profile.get('user_id') != bot or not await native_origin(
                matrix, origin, event, owner, bot, operation, allow_unencrypted,
            ):
                return DENIED
            if verb != 'new':
                from .lifecycle import manage
                return await manage(matrix, owner, bot, source, operation, key)
            won, room = await asyncio.to_thread(ledger, 'reserve', key)
            maybe_created = True
            if won:
                room = (await matrix.request('POST', f'{BASE}/createRoom',
                                             body=creation_request(title, owner, key))).get('room_id')
                if not matches(ROOM_ID, room) or room == origin:
                    return UNKNOWN
                await asyncio.to_thread(ledger, 'record', key, room)
            elif room is None:
                room = await matrix.find(key)
            if room is None or room == origin:
                return UNKNOWN
            _, membership = await verified_room(matrix, room, owner, bot, key, new_title=title)
            if not won:
                await asyncio.to_thread(ledger, 'record', key, room)
            return link(room, server(bot), membership)
    except Exception as exc:
        # Never send remote response bodies, URLs, account ids, credentials, or titles to logs/chat.
        log.info('matrix-workroom outcome=unverified error_class=%s', type(exc).__name__)
        if verb == 'reinvite':
            return 'Could not verify the invite. Check your invites before trying again.'
        if verb != 'new':
            return 'Could not verify the workroom operation. Check the list before retrying.'
        return UNKNOWN if maybe_created else FAILED

"""Profile-local workroom inventory and explicit, owner-only lifecycle operations."""
from __future__ import annotations

import asyncio
from contextlib import closing
from dataclasses import dataclass
import math
import re
import sqlite3
import time

import httpx

from .workroom import MAX_SCAN, ROOM_ID, Unverified, matches, receipt_path, room_from_link
from .workroom import room_link, room_path, server, verified_room


HEX_KEY = re.compile(r'[0-9a-f]{64}')
LABEL_ESCAPE = str.maketrans({ch: f'&#{ord(ch)};' for ch in '&\\`*_{}[]()<>!|~$'})
STATUS = {
    'question': ('❓', 'Needs answer'),
    'approval': ('🛑', 'Needs approval'),
    'input': ('💬', 'Waiting for input'),
    'running': ('⚙️', 'Running'),
    'queued': ('⏳', 'Queued'),
    'unknown': ('❔', 'Status unknown'),
    'idle': ('💤', 'Idle'),
}
MEMBERSHIP = {'join': 'joined', 'invite': 'invited', 'leave': 'left · needs invite'}
NOT_MANAGED = 'That is not a verified workroom on this agent.'
INVITE_UNKNOWN = 'Could not verify the invite. Check your invites before trying again.'


@dataclass(frozen=True)
class Room:
    room_id: str
    key: str
    closed: bool
    name: str = ''
    member: str = ''


def records(target=None):
    """The v0.2 request table is authoritative; do not scan unrelated joined rooms."""
    path = receipt_path()
    if path is None:
        return [], 0
    with closing(sqlite3.connect(path.absolute().as_uri() + '?mode=ro', uri=True, timeout=0.75)) as db:
        db.execute('BEGIN')  # Count and rows from the same snapshot, with no migration-on-read.
        tables = {r[0] for r in db.execute('SELECT name FROM sqlite_master WHERE type = ?', ('table',))}
        if 'requests' not in tables:
            return [], 0
        if target is None:
            total = db.execute('SELECT count(*) FROM requests WHERE room_id IS NOT NULL').fetchone()[0]
            raw = db.execute('SELECT request_key, room_id FROM requests WHERE room_id IS NOT NULL '
                             'ORDER BY rowid DESC LIMIT ?', (MAX_SCAN,)).fetchall()
        else:
            raw = db.execute('SELECT request_key, room_id FROM requests WHERE room_id = ? LIMIT 2', (target,)).fetchall()
            if len(raw) > 1:
                raise Unverified('ambiguous workroom receipt')
            total = len(raw)
        rooms = []
        for key, rid in raw:
            if not matches(HEX_KEY, key) or not matches(ROOM_ID, rid):
                continue
            archived = 'closed_workrooms' in tables and db.execute(
                'SELECT 1 FROM closed_workrooms WHERE request_key = ?', (key,)).fetchone() is not None
            rooms.append(Room(rid, key, archived))
        if len({r.room_id for r in rooms}) != len(rooms):
            raise Unverified('ambiguous workroom receipts')
        return rooms, total - len(rooms)


def mutate(room, verb, event_key):
    """Reserve one event before a Matrix invite; change list state and event receipt atomically."""
    path = receipt_path()
    if path is None:
        raise Unverified('missing creation receipt')
    with closing(sqlite3.connect(path, isolation_level=None, timeout=0.75)) as db:
        db.execute('PRAGMA synchronous=FULL')
        db.execute('BEGIN IMMEDIATE')
        if db.execute('SELECT room_id FROM requests WHERE request_key = ?', (room.key,)).fetchone() != (room.room_id,):
            raise Unverified('creation receipt changed')
        db.execute('CREATE TABLE IF NOT EXISTS lifecycle_events (event_key TEXT PRIMARY KEY, operation TEXT NOT NULL, '
                   'request_key TEXT NOT NULL)')
        db.execute('CREATE TABLE IF NOT EXISTS closed_workrooms (request_key TEXT PRIMARY KEY)')
        won = db.execute('INSERT OR IGNORE INTO lifecycle_events VALUES (?, ?, ?)',
                         (event_key, verb, room.key)).rowcount == 1
        if not won and db.execute('SELECT operation, request_key FROM lifecycle_events WHERE event_key = ?',
                                  (event_key,)).fetchone() != (verb, room.key):
            raise Unverified('lifecycle event does not match its receipt')
        if won and verb == 'close':
            db.execute('INSERT OR IGNORE INTO closed_workrooms VALUES (?)', (room.key,))
        elif won and verb == 'reopen':
            db.execute('DELETE FROM closed_workrooms WHERE request_key = ?', (room.key,))
        closed = db.execute('SELECT 1 FROM closed_workrooms WHERE request_key = ?', (room.key,)).fetchone() is not None
        db.execute('COMMIT')
        return won, closed


def name_link(room, via):
    # Keep the whole title inside one link for Hermes's outbound mention scanner,
    # whose link recognition does not understand backslash-escaped brackets.
    return f'[{room.name.translate(LABEL_ESCAPE)}]({room_link(room.room_id, via)})'


def ago(when, now):
    if type(when) not in (float, int) or not math.isfinite(when) or not 0 < when <= now + 60:
        return ''
    seconds = max(0, int(now - when))
    for unit, period in (('d', 86400), ('h', 3600), ('m', 60)):
        if seconds >= period:
            return f'{seconds // period}{unit} ago'
    return 'just now'


def format_status(rooms, observations, via, now):
    ranked = []
    parked = 0
    for room in rooms:
        kind, when = observations.get(room.room_id, ('unknown', None))
        if kind not in STATUS:
            kind = 'unknown'
        if room.closed and kind == 'idle':
            parked += 1
            continue
        icon, label = STATUS[kind]
        fields = [f'{icon} **{label}**', name_link(room, via)]
        if room.closed:
            fields.append('🔒 closed')
        if room.member != 'join':
            fields.append(MEMBERSHIP[room.member])
        ts = ago(when, now)
        if ts:
            fields.append(ts)
        ranked.append((list(STATUS).index(kind), -when if ts else 0, room.name.casefold(), room.room_id,
                       ' · '.join(fields)))
    lines = ['**🛠 Workroom pulse**']
    lines += [item[-1] for item in sorted(ranked)] or ['No open or active workrooms.']
    if parked:
        lines.append(f'📦 {parked} closed and idle · `!workroom list closed`')
    return lines


async def check_room(matrix, owner, bot, record):
    title, membership = await verified_room(matrix, record.room_id, owner, bot, record.key)
    return Room(record.room_id, record.key, record.closed, title, membership)


async def inventory(matrix, owner, bot, rows):
    gate = asyncio.Semaphore(8)

    async def check(record):
        async with gate:
            try:
                return await check_room(matrix, owner, bot, record)
            except (Unverified, httpx.HTTPError, ValueError):
                return None

    return await asyncio.gather(*(check(row) for row in rows))


async def manage(matrix, owner, bot, source, operation, event_key):
    verb, arg = operation
    via = server(bot)
    if verb in ('list', 'status'):
        rows, omitted = await asyncio.to_thread(records)
        checked = await inventory(matrix, owner, bot, rows)
        rooms = [room for room in checked if room is not None]
        if verb == 'status':
            from .activity import snapshot
            readings = await snapshot(source, [r.room_id for r in rooms])
            lines = format_status(rooms, readings, via, time.time())
        else:
            closed = arg == 'closed'
            label = 'closed' if closed else 'open'
            lines = [f'**{"📦" if closed else "🗂"} {label.capitalize()} workrooms**']
            lines += [f'• {name_link(r, via)} · {MEMBERSHIP[r.member]}'
                      for r in sorted(rooms, key=lambda r: (r.name.casefold(), r.room_id))
                      if r.closed == closed] or [f'No verified {label} workrooms.']
        if None in checked:
            lines.append(f'⚠️ {checked.count(None)} room(s) hidden: current policy or membership not verified.')
        if omitted:
            lines.append(f'⚠️ {omitted} receipt(s) not checked (inventory safety limit or invalid record).')
        return '\n'.join(lines)

    target = source.chat_id if arg == 'here' else room_from_link(arg)
    if target is None:
        return NOT_MANAGED
    rows, _ = await asyncio.to_thread(records, target)
    if len(rows) != 1:
        return NOT_MANAGED
    room = await check_room(matrix, owner, bot, rows[0])
    if verb in ('close', 'reopen'):
        won, closed = await asyncio.to_thread(mutate, room, verb, event_key)
        state = 'closed' if closed else 'open'
        result = ('Closed' if closed else 'Reopened') if won else f'Already handled; currently {state}'
        return f'{result}: {name_link(room, via)}. This changed the list only.'
    if verb != 'reinvite':
        raise Unverified('invalid operation')
    if room.member == 'join':
        return f'Already joined: {name_link(room, via)}.'
    if room.member == 'invite':
        return f'Already invited: {name_link(room, via)}.'
    won, _ = await asyncio.to_thread(mutate, room, verb, event_key)
    if won:
        try:
            await matrix.request('POST', f'{room_path(room.room_id)}/invite', body={'user_id': owner})
        except httpx.HTTPError:
            # A lost or failed response is not a license to POST again. Read back the exact room.
            pass
    verified = await check_room(matrix, owner, bot, room)
    if verified.member not in ('join', 'invite'):
        return INVITE_UNKNOWN
    how = 'invited' if verified.member == 'invite' else 'already joined'
    return f'Invite verified ({how}): {name_link(verified, via)}. List state unchanged.'

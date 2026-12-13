"""No-network contract tests; accepts the predecessor plugin path for the RED slice."""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import patch

import httpx

OWNER = '@operator:example.test'
BOT = '@hermes:example.test'
ORIGIN = '!origin:example.test'
DEST = '!child-with-room-v12-id'
EVENT = '$native-event'
ALGORITHM = 'm.megolm.v1.aes-sha2'
STAMP = 'org.hermes.matrix_workroom.request'
TOKEN = '-'.join(('test', 'credential', 'not', 'a', 'real', 'token'))

ROOT = Path(__file__).resolve().parents[1]
PLUGIN = Path(os.environ.get('WORKROOM_TEST_PLUGIN', ROOT))


def load_plugin():
    spec = importlib.util.spec_from_file_location('workroom_candidate', PLUGIN / '__init__.py')
    if spec is None or spec.loader is None:
        raise AssertionError(f'plugin is not loadable: {PLUGIN}')
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


class CaptureContext:
    def __init__(self):
        self.commands = {}
        self.settings: dict[str, object] = {'owner_mxid': OWNER}

    def register_command(self, name, handler, **kwargs):
        self.commands[name] = (handler, kwargs)

    def register_hook(self, *args):
        pass

    def get_config(self, key, default=None):
        return self.settings.get(key, default)


def message_source(**changes):
    return SimpleNamespace(**({'platform': 'matrix', 'user_id': OWNER, 'chat_id': ORIGIN,
                               'chat_type': 'dm', 'message_id': EVENT, 'is_bot': False} | changes))


def state_event(kind, content, key='', sender=BOT):
    return {'type': kind, 'state_key': key, 'sender': sender, 'content': content}


class Homeserver:
    """Build readback from the actual create payload; never start a real connection."""

    def __init__(self):
        self.calls = []
        self.creates = []
        self.extra_members = []
        self.origin_encrypted = True
        self.origin_join_rule = 'invite'
        self.whoami = BOT
        self.alter_event = {}
        self.ready = None
        self.drop_after_create = False
        self.drop_before_create = False
        self.bad_readback = False
        self.hide_readback = False
        self.destination_visibility = None
        self.destination = DEST
        self.events = {EVENT}
        self.owner_membership = 'invite'
        self.wrong_stamp = False
        self.drop_after_invite = False

    async def __call__(self, request):
        assert request.url.host == 'matrix.example.test'
        assert request.headers['authorization'] == f'Bearer {TOKEN}'
        path = request.url.path.removeprefix('/_matrix/client/v3')
        self.calls.append((request.method, path))
        if path == '/account/whoami':
            return httpx.Response(200, json={'user_id': self.whoami})
        event = path.removeprefix(f'/rooms/{ORIGIN}/event/')
        if event != path and event in self.events:
            return httpx.Response(200, json={'event_id': event, 'room_id': ORIGIN, 'sender': OWNER,
                                             'type': 'm.room.encrypted', 'origin_server_ts': int(time.time()*1000)}
                                            | self.alter_event)
        if path == '/joined_rooms':
            return httpx.Response(200, json={'joined_rooms': [ORIGIN] + ([self.destination] if self.ready else [])})
        if path == '/createRoom':
            assert request.method == 'POST'
            payload = json.loads(request.content)
            self.creates.append(payload)
            if self.drop_before_create:
                raise httpx.ReadTimeout('fixture timeout', request=request)
            self.ready = payload
            if self.drop_after_create:
                raise httpx.ReadTimeout('fixture timeout', request=request)
            return httpx.Response(200, json={'room_id': self.destination})
        if path == f'/rooms/{ORIGIN}/state':
            return httpx.Response(200, json=[
                state_event('m.room.member', {'membership': 'join'}, BOT),
                state_event('m.room.member', {'membership': 'join'}, OWNER, OWNER),
                *([state_event('m.room.encryption', {'algorithm': ALGORITHM})] if self.origin_encrypted else []),
                state_event('m.room.join_rules', {'join_rule': self.origin_join_rule}),
                *self.extra_members,
            ])
        if path == f'/rooms/{ORIGIN}/state/m.room.create/':
            return httpx.Response(200, json={})
        if self.ready and not self.hide_readback:
            c = self.ready
            if path == f'/rooms/{self.destination}/invite' and request.method == 'POST':
                assert json.loads(request.content) == {'user_id': OWNER}
                self.owner_membership = 'invite'
                if self.drop_after_invite:
                    raise httpx.ReadTimeout('fixture lost invite response', request=request)
                return httpx.Response(200, json={})
            if path == f'/rooms/{self.destination}/state/m.room.create/':
                return httpx.Response(200, json=c['creation_content'])
            if path == f'/directory/list/room/{self.destination}':
                return httpx.Response(200, json={'visibility': self.destination_visibility or c['visibility']})
            if path == f'/rooms/{self.destination}/state':
                data = [
                    state_event('m.room.create', c['creation_content'] | ({STAMP:'wrong'} if self.wrong_stamp else {})),
                    state_event('m.room.name', {'name': c['name']}),
                    state_event('m.room.member', {'membership': 'join'}, BOT),
                    state_event('m.room.join_rules', {'join_rule': 'invite' if c['preset']=='private_chat' else 'public'}),
                    *(state_event('m.room.member', {'membership': self.owner_membership}, target) for target in c['invite']),
                    *(state_event(s['type'], s['content'], s['state_key']) for s in c['initial_state']),
                ]
                if self.bad_readback:
                    data = [s for s in data if s['type'] != 'm.room.encryption']
                return httpx.Response(200, json=data)
        return httpx.Response(404, json={'errcode': 'M_NOT_FOUND'})


class CommandExecution(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.hs = Homeserver()
        self.secrets = {'MATRIX_USER_ID': BOT, 'MATRIX_ACCESS_TOKEN': TOKEN,
                        'MATRIX_HOMESERVER': 'https://matrix.example.test', 'MATRIX_E2EE_MODE': 'required'}
        self.ctx = CaptureContext()
        load_plugin().register(self.ctx)
        self.home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, self.secrets))
        self.enterContext(patch('hermes_constants.get_hermes_home', return_value=self.home))
        self.enterContext(patch.object(httpx, 'AsyncHTTPTransport', side_effect=AssertionError('no real transport')))
        native, original = httpx.MockTransport(self.hs), httpx.AsyncClient
        self.clients = self.enterContext(patch.object(httpx, 'AsyncClient',
                                         side_effect=lambda **kw: original(transport=native, **kw)))

    async def command(self, title='A workroom', **changes):
        return await self.operate('new ' + title, **changes)

    async def operate(self, text, **changes):
        return await self.ctx.commands['workroom'][0](text, source=message_source(**changes))

    async def test_help_and_typos_never_create_a_room(self):
        for text in ('', 'help', 'lsit', 'close', 'status extra'):
            reply = await self.operate(text)
            self.assertIn('!workroom new <name>', reply)
            self.assertIn('!workroom status', reply)
        self.assertEqual(self.hs.calls, [])

    async def test_explicit_new_uses_only_the_remainder_as_title(self):
        reply = await self.operate('new A workroom')
        self.assertIn('Workroom ready', reply)
        self.assertEqual(self.hs.creates[0]['name'], 'A workroom')

    async def lifecycle_event(self, text, i):
        event = f'$lifecycle-{i}'
        self.hs.events.add(event)
        return await self.operate(text, message_id=event)

    async def test_existing_receipt_is_listed_and_close_reopen_only_change_list(self):
        exact = await self.command()
        address = exact.split(': ', 1)[1]
        self.assertIn('A workroom', await self.lifecycle_event('list', 1))
        self.assertIn('Closed', await self.lifecycle_event('close ' + address, 2))
        self.assertNotIn(address, await self.lifecycle_event('list', 3))
        self.assertIn(address, await self.lifecycle_event('list closed', 4))
        self.assertIn('Reopened', await self.lifecycle_event('reopen ' + address, 5))
        await self.lifecycle_event('close ' + address, 2)  # a redelivery after reopen is not a new close
        self.assertIn(address, await self.lifecycle_event('list', 6))
        self.assertEqual([(m,p) for m,p in self.hs.calls if m != 'GET'], [('POST','/createRoom')])
        self.assertEqual(await self.command(), exact, 'closing must not remove dedupe receipts')
        self.assertEqual(len(self.hs.creates), 1)

    async def test_reinvite_reuses_verified_room_and_preserves_closed_state(self):
        address = (await self.command()).split(': ', 1)[1]
        await self.lifecycle_event('close ' + address, 1)
        self.hs.owner_membership = 'leave'
        self.hs.drop_after_invite = True
        result = await self.lifecycle_event('reinvite ' + address, 2)
        self.assertIn('verified', result)
        self.hs.drop_after_invite = False
        self.assertIn('Already invited', await self.lifecycle_event('reinvite ' + address, 2))
        self.assertIn(address, await self.lifecycle_event('list closed', 3))
        self.assertEqual(self.hs.calls.count(('POST',f'/rooms/{DEST}/invite')), 1)

    async def test_management_refuses_unbound_targets_and_membership_drift(self):
        address = (await self.command()).split(': ', 1)[1]
        self.hs.owner_membership = 'leave'
        for i, bad in enumerate(('https://wrong.example/#/!other', 'https://matrix.to/#/!other', 'here')):
            response = await self.lifecycle_event('close ' + bad, i)
            self.assertNotIn('Closed:', response)
        self.hs.wrong_stamp = True
        self.assertNotIn(address, await self.lifecycle_event('list', 10))
        self.assertNotIn('Invite verified', await self.lifecycle_event('reinvite ' + address, 11))
        self.hs.wrong_stamp = False
        self.hs.owner_membership = 'ban'
        self.assertNotIn('Invite verified', await self.lifecycle_event('reinvite ' + address, 12))
        self.assertEqual(self.hs.calls.count(('POST',f'/rooms/{DEST}/invite')), 0)

    async def test_management_keeps_plaintext_native_event_and_owner_checks(self):
        address = (await self.command()).split(': ', 1)[1]
        self.plaintext_origin(body='!workroom close ' + address)
        self.ctx.settings['allow_unencrypted_origin'] = True
        self.assertIn('configured owner', await self.lifecycle_event('list', 1))
        self.plaintext_origin(body='!workroom list')
        self.assertIn(address, await self.lifecycle_event('list', 2))
        self.assertIn('configured owner', await self.operate('list', user_id='@person:example.test'))

    async def test_status_compact_rows_keep_closed_work_that_needs_attention(self):
        from workroom_candidate.lifecycle import Room, format_status

        names = [('Done', 'idle', True), ('Paused', 'question', True), ('Build', 'running', False),
                 ('Wait', 'input', False), ('Overdue', 'unknown', False), ('Ready', 'idle', False)]
        rows = [Room('!' + name, '', closed, name, 'join') for name, _, closed in names]
        now = 1_900_000_000
        data = {'!' + name: (kind, now - 180) for name, kind, _ in names}
        lines = format_status(rows, data, 'example.test', now)
        self.assertEqual(lines[0], '**🛠 Workroom pulse**')
        self.assertIn('❓ **Needs answer**', lines[1])
        self.assertIn('🔒 closed', lines[1])
        self.assertIn('3m ago', lines[1])
        self.assertIn('💬 **Waiting for input**', lines[2])
        self.assertIn('⚙️ **Running**', lines[3])
        self.assertIn('❔ **Status unknown**', lines[4])
        self.assertIn('💤 **Idle**', lines[5])
        self.assertIn('📦 1 closed and idle', lines[6])
        self.assertNotIn('Done', '\n'.join(lines))

    async def test_title_cannot_create_extra_links_or_mentions_in_native_matrix_output(self):
        from plugins.platforms.matrix.adapter import MatrixAdapter
        from workroom_candidate.lifecycle import Room, name_link

        adapter = object.__new__(MatrixAdapter)
        adapter._allow_room_mentions = True
        room = Room(DEST, '', False, 'x] @room @outsider:example.test [y](https://invalid.test)', 'join')
        content = adapter._build_text_message_content(name_link(room, 'example.test'))
        self.assertNotIn('m.mentions', content)
        self.assertEqual(content['formatted_body'].count('<a href='), 1)
        self.assertIn('https://matrix.to/', content['formatted_body'])

    async def test_creates_and_reads_back_one_private_encrypted_room(self):
        homeserver = self.hs
        reply = await self.command()
        self.assertIn('https://matrix.to/#/!child-with-room-v12-id?via=example.test', reply)
        self.assertEqual(len(homeserver.creates), 1)
        payload = homeserver.creates[0]
        self.assertEqual(payload['invite'], [OWNER])
        self.assertEqual(payload['visibility'], 'private')
        self.assertEqual(payload['preset'], 'private_chat')
        self.assertIs(payload['creation_content']['m.federate'], False)
        self.assertIn(STAMP, payload['creation_content'])
        self.assertIn(('GET', f'/rooms/{DEST}/state'), homeserver.calls)
        self.assertIn(('GET', f'/directory/list/room/{DEST}'), homeserver.calls)
        self.assertEqual(self.clients.call_args.kwargs['follow_redirects'], False)
        self.assertEqual(self.clients.call_args.kwargs['trust_env'], False)

    async def test_wrong_sender_platform_and_source_are_refused_before_client(self):
        for changes in ({'user_id':'@other:example.test'}, {'platform':'local'},
                        {'is_bot':True}, {'message_id': None}, {'chat_id': '!path?bad'}):
            with self.subTest(changes=changes):
                self.assertIn('configured owner', await self.command(**changes))
        self.assertIn('configured owner', await self.ctx.commands['workroom'][0]('new A room', source=None))
        self.clients.assert_not_called()

    async def test_bad_title_is_refused_before_client(self):
        for title in ('', ' ', 'two\nlines', 'a\u202eb', 'x'*65):
            self.assertIn('!workroom new <name>', await self.command(title))
        self.clients.assert_not_called()

    async def test_bad_origin_or_encryption_mode_does_not_use_token(self):
        for var, value in (('MATRIX_E2EE_MODE', 'optional'), ('MATRIX_HOMESERVER', 'http://matrix.example.test'),
                           ('MATRIX_HOMESERVER', 'https://user@matrix.example.test'),
                           ('MATRIX_HOMESERVER', 'https://matrix.example.test/other'),
                           ('MATRIX_HOMESERVER', 'https://matrix.example.test\\@other.example.test')):
            with self.subTest(var=var, value=value), patch.dict(os.environ, {var:value}):
                self.assertIn('not configured', await self.command())
        self.clients.assert_not_called()

    async def test_mismatched_bot_account_refuses_before_room_reads(self):
        self.hs.whoami = '@different:example.test'
        self.assertIn('configured owner', await self.command())
        self.assertEqual(self.hs.calls, [('GET','/account/whoami')])

    async def test_only_exact_encrypted_native_events_are_accepted(self):
        for values in ({'type':'m.room.message'}, {'sender':'@other:example.test'}, {'event_id':'$other'},
                       {'room_id': DEST}, {'origin_server_ts':0}, {'unsigned':{'redacted_because':{}}}):
            with self.subTest(values=values):
                self.hs.alter_event = values
                self.assertIn('configured owner', await self.command())
        self.assertEqual(self.hs.creates, [])

    async def test_pending_third_invite_invalidates_origin_room(self):
        self.hs.extra_members.append(state_event('m.room.member', {'membership':'invite'}, '@other:example.test'))
        self.assertIn('configured owner', await self.command())
        self.assertFalse(self.hs.creates)

    def plaintext_origin(self, **content):
        self.hs.origin_encrypted = False
        self.hs.alter_event = {'type': 'm.room.message',
                               'content': {'msgtype': 'm.text', 'body': '!workroom new A workroom'} | content}

    async def test_plaintext_requires_literal_boolean_opt_in(self):
        self.plaintext_origin()
        self.assertIn('configured owner', await self.command())
        for value in (False, 'true', 1, None):
            with self.subTest(value=value):
                self.ctx.settings['allow_unencrypted_origin'] = value
                self.assertIn('configured owner', await self.command())
        self.assertFalse(self.hs.creates)
        self.assertFalse((self.home / 'plugin-data').exists())

    async def test_opt_in_plaintext_creates_only_one_encrypted_workroom(self):
        self.plaintext_origin()
        self.ctx.settings['allow_unencrypted_origin'] = True
        self.assertIn('Workroom ready', await self.command())
        self.assertIn('Workroom ready', await self.command())
        payload, = self.hs.creates
        self.assertEqual(payload['invite'], [OWNER])
        self.assertEqual(payload['preset'], 'private_chat')
        self.assertIn({'type':'m.room.encryption','state_key':'','content':{'algorithm':ALGORITHM}},
                      payload['initial_state'])

    async def test_opt_in_checks_the_native_plaintext_command(self):
        self.ctx.settings['allow_unencrypted_origin'] = True
        for content in ({'body':'/workroom new Different title'}, {'body':'!other new A workroom'},
                        {'msgtype':'m.notice'}, {'m.relates_to':{'rel_type':'m.replace'}},
                        {'body':'!workroom\nnew A workroom'}):
            with self.subTest(content=content):
                self.plaintext_origin(**content)
                self.assertIn('configured owner', await self.command())
        self.plaintext_origin(body='/workroom new A workroom')
        self.assertIn('Workroom ready', await self.command())
        self.assertEqual(len(self.hs.creates), 1)

    async def test_opt_in_does_not_relax_origin_identity_or_membership(self):
        self.ctx.settings['allow_unencrypted_origin'] = True
        self.plaintext_origin()
        valid = self.hs.alter_event.copy()
        for alteration in ({'sender':'@other:example.test'}, {'room_id': DEST}, {'event_id':'$other'},
                           {'origin_server_ts':0}, {'unsigned':{'redacted_because':{}}}, {'state_key':''}):
            with self.subTest(alteration=alteration):
                self.hs.alter_event = valid | alteration
                self.assertIn('configured owner', await self.command())
        self.hs.alter_event = valid
        for rule in ('public','knock'):
            self.hs.origin_join_rule = rule
            self.assertIn('configured owner', await self.command())
        self.hs.origin_join_rule = 'invite'
        for membership in ('join','invite','knock'):
            self.hs.extra_members = [state_event('m.room.member', {'membership': membership}, '@third:example.test')]
            self.assertIn('configured owner', await self.command())
        self.assertFalse(self.hs.creates)

    async def test_opt_in_never_accepts_plaintext_in_a_room_marked_encrypted(self):
        self.ctx.settings['allow_unencrypted_origin'] = True
        self.plaintext_origin()
        for room_encryption in ({'algorithm': ALGORITHM}, {'algorithm':'other'}, {}):
            self.hs.extra_members = [state_event('m.room.encryption', room_encryption)]
            self.assertIn('configured owner', await self.command())
        self.assertFalse(self.hs.creates)

    async def test_duplicate_delivery_and_concurrent_dispatch_send_one_post(self):
        replies = await asyncio.gather(self.command(), self.command())
        self.assertTrue(any('Workroom ready' in x for x in replies), replies)
        self.assertIn('Workroom ready', await self.command())
        self.assertEqual(len(self.hs.creates), 1)

    async def test_lost_response_can_be_reconciled_by_stamp_without_second_post(self):
        self.hs.drop_after_create = True
        self.assertIn('could not verify', await self.command())
        self.assertIn('Workroom ready (invited)', await self.command())
        self.assertEqual(len(self.hs.creates), 1)
        self.assertIn(('GET','/joined_rooms'), self.hs.calls)

    async def test_homeserver_url_alias_does_not_change_same_event_identity(self):
        self.assertIn('Workroom ready', await self.command())
        with patch.dict(os.environ, {'MATRIX_HOMESERVER':'https://matrix.example.test:443'}):
            self.assertIn('Workroom ready', await self.command())
        self.assertEqual(len(self.hs.creates), 1)

    async def test_missing_room_after_uncertain_create_never_resends(self):
        self.hs.drop_before_create = True
        self.assertIn('could not verify', await self.command())
        self.assertIn('could not verify', await self.command())
        self.assertEqual(len(self.hs.creates), 1)

    async def test_readback_requires_encryption_and_private_directory(self):
        self.hs.bad_readback = True
        self.assertNotIn('matrix.to', await self.command())
        self.hs.bad_readback = False
        self.hs.destination_visibility = 'public'
        self.assertNotIn('matrix.to', await self.command())
        self.assertEqual(len(self.hs.creates), 1)

    async def test_receipt_storage_refusal_causes_no_post(self):
        path = self.home / 'plugin-data' / 'matrix-workroom' / 'requests.sqlite3'
        path.parent.mkdir(parents=True)
        path.mkdir()
        self.assertIn('preflight failed', await self.command())
        self.assertFalse(self.hs.creates)

    async def test_two_distinct_command_events_are_not_deduplicated_by_title(self):
        self.assertIn('Workroom ready', await self.command())
        self.hs.events.add('$second')
        self.hs.destination = '!second-room'
        self.assertIn('matrix.to/#/!second-room', await self.command(message_id='$second'))
        self.assertEqual(len(self.hs.creates), 2)
        self.assertNotEqual(self.hs.creates[0]['creation_content'][STAMP], self.hs.creates[1]['creation_content'][STAMP])


class Registration(unittest.TestCase):
    def test_room_creation_is_a_busy_dispatch_command(self):
        ctx = CaptureContext()
        load_plugin().register(ctx)
        self.assertTrue(ctx.commands, 'plugin does not register any command')
        name = 'workroom' if 'workroom' in ctx.commands else 'newroom'
        self.assertEqual(ctx.commands[name][1].get('busy_policy'), 'dispatch',
                         'the room-creation handler must run even while a turn is active')
        self.assertEqual(set(ctx.commands), {'workroom'})


if __name__ == '__main__':
    unittest.main()

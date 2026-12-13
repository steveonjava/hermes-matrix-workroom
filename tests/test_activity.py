"""Read-only activity projection against native Hermes routing, prompts and busy lanes."""
from __future__ import annotations

import importlib.util
import os
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch
import weakref

from approval import clarify_gateway
from gateway.config import GatewayConfig, Platform
from gateway.run import GatewayRunner
from gateway.session import SessionEntry, SessionSource, SessionStore
from gateway.session_identity import RoutingIdentity, _IDENTITY_ATTR, replace_source
from hermes_constants import get_hermes_home

HOME = Path(get_hermes_home())
OWNER = '@operator:example.test'
ROOMS = ('!answer', '!text', '!running', '!queued', '!idle', '!wrong-user', '!approval')


class Adapter(SimpleNamespace):
    pass


class Activity(IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        module_path = Path(os.environ.get('WORKROOM_TEST_ACTIVITY', Path(__file__).resolve().parents[1] / 'activity.py'))
        if module_path.exists():
            spec = importlib.util.spec_from_file_location('activity_candidate', module_path)
            assert spec is not None and spec.loader is not None
            self.module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(self.module)
        else:
            # Behavioral predecessor control: the old product has no observable activity.
            async def old_snapshot(source, rooms):
                return dict.fromkeys(rooms, ('unknown', None))
            self.module = SimpleNamespace(snapshot=old_snapshot)
        self.runner = object.__new__(GatewayRunner)
        self.runner.config = GatewayConfig(multiplex_profiles=False)
        self.runner._sessions = {}
        self.runner.session_store = SessionStore(HOME / 'sessions', self.runner.config)
        self.runner.session_store._loaded = True
        self.runner.session_store._routing_db_loaded = True
        self.adapter = Adapter(platform=Platform.MATRIX, is_connected=True, _pending_messages={},
                               _dm_auto_thread=False, _dm_mention_threads=False)
        self.transport = weakref.ref(self.adapter)
        self.source = SessionSource(platform=Platform.MATRIX, chat_id='!origin', chat_type='dm', user_id=OWNER)
        self.identity = RoutingIdentity('default', 'default', HOME, HOME, False, self.transport)
        setattr(self.source, _IDENTITY_ATTR, self.identity)
        self.now = datetime.now(timezone.utc)
        self.keys = {}
        self.pending = {}
        self.authority = SimpleNamespace(profile_id=str(HOME), retiring=False, retired=False, sessions={},
            logical_owner=lambda sid:sid,
            persistence=SimpleNamespace(scope=SimpleNamespace(profile_dir=HOME),
                bindings=SimpleNamespace(lineage_owner=lambda sid:sid),
                sessions=SimpleNamespace(live_listing_facts=self.read_facts)))
        self.runner.session_authorities = SimpleNamespace(for_home=lambda home:self.authority if home==HOME else None)
        for i, room in enumerate(ROOMS):
            src = replace_source(self.source, chat_id=room)
            key = self.runner._session_key_for_source(src)
            self.keys[room] = key
            if room == '!wrong-user':
                src = replace_source(src, user_id='@outsider:example.test')
            self.runner.session_store._entries[key] = SessionEntry(key, f'session-{i}', self.now, self.now,
                                                                  origin=src, platform=Platform.MATRIX)
        for room in ('!answer', '!text', '!running', '!wrong-user', '!approval'):
            self.runner._sessions[self.keys[room]] = SimpleNamespace(turn=SimpleNamespace(agent=object()),
                                                                      conversation=SimpleNamespace(queued_events=[]))
        self.pending['session-3'] = [SimpleNamespace(status='queued')]
        self.stack = patch('gateway.run._gateway_runner_ref', weakref.ref(self.runner))
        self.stack.start()
        self.addCleanup(self.stack.stop)
        for room in ROOMS:
            self.addCleanup(clarify_gateway.clear_session, self.keys[room])

    def read_facts(self, ids):
        # This seam substitutes only the backing store; native routing/slot/prompt APIs run.
        return SimpleNamespace(rows={sid: object() for sid in ids},
                               pending={sid: self.pending.get(sid, []) for sid in ids})

    async def test_native_turn_queue_prompts_and_idle(self):
        clarify_gateway.register('answer', self.keys['!answer'], 'private question', ['true', 'false'], authority={})
        clarify_gateway.register('text', self.keys['!text'], 'private request', None, authority={})
        with patch('approval.gate.has_blocking_approval', side_effect=lambda key:key==self.keys['!approval']):
            actual = await self.module.snapshot(self.source, ROOMS)
        self.assertEqual({room: stat[0] for room, stat in actual.items()}, dict(zip(ROOMS, (
            'question', 'input', 'running', 'queued', 'idle', 'unknown', 'approval'), strict=True)))
        self.assertEqual(actual['!running'][1], self.now.timestamp())
        self.assertNotIn('private', repr(actual))
        self.assertNotIn('session-', repr(actual))

    async def test_native_prompt_resolution_cannot_leave_stale_wait_state(self):
        clarify_gateway.register('resolve', self.keys['!answer'], 'question', ['option'], authority={})
        self.assertEqual((await self.module.snapshot(self.source, ['!answer']))['!answer'][0], 'question')
        self.assertTrue(clarify_gateway.resolve_gateway_clarify('resolve', 'option'))
        self.assertEqual((await self.module.snapshot(self.source, ['!answer']))['!answer'][0], 'running')

    async def test_foreign_runtime_or_offline_adapter_cannot_borrow_room_state(self):
        foreign = RoutingIdentity('default', 'other', HOME, HOME / 'profiles/other', True, self.transport)
        src = replace_source(self.source)
        setattr(src, _IDENTITY_ATTR, foreign)
        result = await self.module.snapshot(src, ROOMS)
        self.assertEqual(set(result.values()), {('unknown', None)})
        self.adapter.is_connected = False
        result = await self.module.snapshot(self.source, ROOMS)
        self.assertEqual(set(result.values()), {('unknown', None)})

    async def test_missing_or_unreadable_state_is_not_idle(self):
        self.runner.session_store._loaded = False
        with patch.object(self.runner.session_store, '_ensure_loaded', side_effect=AssertionError('must not load')):
            actual = await self.module.snapshot(self.source, ['!idle'])
        self.assertEqual(actual, {'!idle': ('unknown', None)})
        self.runner.session_store._loaded = True
        with patch.object(self.authority.persistence.sessions, 'live_listing_facts', side_effect=OSError('lost')):
            actual = await self.module.snapshot(self.source, ['!idle'])
        self.assertEqual(actual, {'!idle': ('unknown', None)})

"""A bounded read-only projection of the serving Hermes gateway's room-turn lanes.

This is an internal Hermes compatibility seam, not a storage API. Unknown adapters
or unreadable routing/turn state deliberately don't become idle. No transcript or
prompt content is used to guess whether an agent needs the owner.
"""
from __future__ import annotations

import asyncio
from dataclasses import asdict
import logging
from pathlib import Path

_UNKNOWN = ('unknown', None)
log = logging.getLogger(__name__)


def _entries(store, keys):
    # Native lookup's _ensure_loaded can reconcile/repair the routing index. Read only
    # the already-loaded projection under the same lock instead, with no cold load.
    with store._lock:
        if not store._loaded or not store._routing_db_loaded:
            return {}
        return {key: store._entries.get(key) for key in keys}


def _room_origin(origin, source, room):
    return (origin is not None and origin.platform == source.platform and origin.chat_id == room
            and origin.user_id == source.user_id and origin.chat_type == 'dm'
            and origin.profile in (None, source.profile) and origin.thread_id is None
            and not origin.shared_session and not origin.detached_route)


def _facts(authority, routes):
    from gateway.session_authorities import admission_owner
    from gateway.session_live_listing import masked_pending, shown_before_read
    from gateway.session_persistence import authority_persistence

    owners = {room: admission_owner(authority, entry.session_id) for room, (_, entry) in routes.items()}
    lives = {sid: authority.sessions.get(sid) for sid in set(owners.values()) if sid}
    if not lives:
        return {}
    shown = {sid: shown_before_read(live) for sid, live in lives.items()}
    data = authority_persistence(authority).sessions.live_listing_facts(list(lives))
    results = {}
    for room, sid in owners.items():
        if sid not in data.rows:
            continue
        statuses = data.pending.get(sid, ())
        live = lives[sid]
        if live is not None:
            if authority.sessions.get(sid) is not live or live.route != routes[room][0]:
                continue

            # Same pre-read and post-read fences as Hermes's session.active_list.
            rows = masked_pending(live, [asdict(row) for row in statuses], shown[sid])
            kinds = set(live.controls.waiting_kinds())
            results[room] = ({row['status'] for row in rows}, kinds)
        else:
            results[room] = ({row.status for row in statuses}, set())
    return results


def _prompts(keys):
    from approval.clarify_gateway import get_pending, get_pending_for_session
    from approval.gate import has_blocking_approval

    out = {}
    for key in keys:
        clarify = get_pending_for_session(key, include_choice_prompts=True)
        if clarify is not None and get_pending(clarify.clarify_id) is clarify:
            out[key] = 'input' if clarify.awaiting_text else 'question'
        elif has_blocking_approval(key):
            out[key] = 'approval'
    return out


async def snapshot(source, rooms):
    """Return only verified room -> (activity label, last route update epoch)."""
    result = dict.fromkeys(rooms, _UNKNOWN)
    try:
        from gateway.config import Platform
        from gateway.run import _gateway_runner_ref
        from gateway.session import SessionSource, build_session_key
        from gateway.session_authorities import authority_for_home
        from gateway.session_identity import identity_of
        from hermes_constants import get_hermes_home

        if not isinstance(source, SessionSource) or source.platform != Platform.MATRIX or not source.user_id:
            return result
        runner, identity = _gateway_runner_ref(), identity_of(source)
        if runner is None or identity is None:
            return result
        adapter = identity.adapter()
        if adapter is None or adapter.platform != Platform.MATRIX or not adapter.is_connected:
            return result
        home = Path(get_hermes_home())
        if (identity.runtime_home != home or identity.authorization_home != home
                or identity.transport_profile != identity.runtime_profile or source.profile_route_rejected
                or source.detached_route or adapter._dm_auto_thread or adapter._dm_mention_threads):
            return result
        authority = authority_for_home(runner, home)
        if authority is None or authority.retiring or authority.retired:
            return result
        keys = {}
        for room in result:
            # Verified rooms are Matrix DMs in Hermes (at most two joined members), even with names.
            target = SessionSource(platform=Platform.MATRIX, chat_id=room, chat_type='dm',
                                   user_id=source.user_id, profile=source.profile,
                                   scope_id=room.rsplit(':', 1)[1] if ':' in room else None)
            if runner.config.multiplex_profiles:
                # Never reuse the origin's runtime pin to follow a different room's route.
                primary = runner._primary_profile_name
                named = None if identity.transport_profile == primary else identity.transport_profile
                routed = runner._profile_name_for_source(target, adapter_profile=named)
                if routed not in (None, identity.runtime_profile):
                    continue
            keys[room] = build_session_key(target, profile=identity.session_key_profile)
        async with asyncio.timeout(3):
            entries = await asyncio.to_thread(_entries, runner.session_store, keys.values())
            routes = {room: (key, entry) for room, key in keys.items()
                      if (entry := entries.get(key)) is not None and entry.session_key == key
                      and _room_origin(entry.origin, source, room)}
            facts, prompts = await asyncio.to_thread(lambda: (_facts(authority, routes), _prompts(k for k, _ in routes.values())))
            current = await asyncio.to_thread(_entries, runner.session_store, (key for key, _ in routes.values()))
        if not adapter.is_connected or authority.retiring or authority.retired:
            return result
        for room, (key, entry) in routes.items():
            if room not in facts or current.get(key) is not entry:
                continue
            statuses, wait_kinds = facts[room]
            # Don't present an uncertain admission as normal processing. Pending prompt labels
            # are only visible for the current supported room lane with an active turn.
            if statuses - {'queued', 'started'}:
                continue
            if runner._is_session_running(key) or 'started' in statuses:
                label = prompts.get(key)
                if label is None:
                    label = 'question' if 'clarify' in wait_kinds else 'approval' if 'approval' in wait_kinds else 'running'
            elif 'queued' in statuses or key in adapter._pending_messages or runner._overflow_queue(key):
                label = 'queued'
            else:
                label = 'idle'
            result[room] = label, entry.updated_at.timestamp()
    except Exception as exc:
        # Adapter shape failures may not leak source IDs, prompt text, or paths.
        log.info('matrix-workroom activity unavailable error_class=%s', type(exc).__name__)
    return result

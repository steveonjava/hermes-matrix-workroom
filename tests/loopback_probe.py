"""Run the installed plugin + Hermes dispatch against a disposable TLS Synapse.

Usage: inside an isolated network namespace with only loopback up, pass
Hermes source path and a Synapse-venv python path. HERMES_HOME must be empty.
No live creds, no real Megolm payload, no call to a model.
"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from pathlib import Path
from contextlib import contextmanager
import json
import os
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import time
from unittest.mock import patch
from urllib.parse import quote

import httpx

HERE = Path(__file__).resolve().parents[1]
ALGORITHM = 'm.megolm.v1.aes-sha2'


def disposable_synapse(work, interpreter):
    with socket.socket() as s:
        s.bind(('127.0.0.1', 0))
        port = s.getsockname()[1]
    key, cert = work / 'key.pem', work / 'cert.pem'
    subprocess.run(['/usr/bin/openssl', 'req', '-x509', '-nodes', '-newkey', 'rsa:2048', '-days', '1',
                    '-subj', '/CN=127.0.0.1', '-addext', 'subjectAltName=IP:127.0.0.1',
                    '-keyout', str(key), '-out', str(cert)], check=True, capture_output=True)
    config = work / 'synapse.yaml'
    config.write_text(json.dumps({
        'server_name': 'example.test', 'pid_file': str(work / 'synapse.pid'),
        'report_stats': False, 'trusted_key_servers': [], 'suppress_key_server_warning': True,
        'federation_domain_whitelist': [], 'tls_certificate_path': str(cert), 'tls_private_key_path': str(key),
        'listeners': [{'port': port, 'tls': True, 'type': 'http', 'bind_addresses': ['127.0.0.1'],
                       'resources': [{'names': ['client'], 'compress': False}]}],
        'enable_registration': True, 'enable_registration_without_verification': True,
        'default_room_version': '12', 'media_store_path': str(work / 'media'),
        'database': {'name': 'sqlite3', 'args': {'database': str(work / 'synapse.sqlite3')}},
    }))
    subprocess.run([interpreter, '-m', 'synapse.app.homeserver', '-c', str(config), '--generate-keys'],
                   cwd=work, check=True, capture_output=True)
    return config, f'https://127.0.0.1:{port}', ssl.create_default_context(cafile=str(cert))


async def exercise(host, tls, home):
    from gateway.config import GatewayConfig, Platform
    from gateway.platforms.event import MessageEvent
    from gateway.run import GatewayRunner
    from gateway.session import SessionSource, build_session_key
    from hermes_cli.plugins import discover_plugins, get_plugin_commands
    from plugins.platforms.matrix.adapter import _normalize_matrix_bang_command

    expected_owner = '@operator:example.test'
    prefix = '/_matrix/client/v3'
    plaintext = os.environ.get('WORKROOM_TEST_PLAINTEXT') == '1'
    async with httpx.AsyncClient(base_url=host, verify=tls, trust_env=False, timeout=5) as admin:
        async def req(method, path, token=None, body=None):
            headers = {'Authorization': f'Bearer {token}'} if token else None
            result = await admin.request(method, path, json=body, headers=headers)
            if not result.is_success:
                raise AssertionError(f'{method} {path}: {result.status_code} {result.text}')
            return result.json()

        async def register(name):
            return await req('POST', f'{prefix}/register', body={'username': name, 'password':'test-only-password',
                                                                'auth': {'type':'m.login.dummy'}})
        bot, owner = await register('hermes'), await register('operator')
        assert owner['user_id'] == expected_owner
        origin = (await req('POST', f'{prefix}/createRoom', bot['access_token'], {
            'name': 'Origin', 'preset': 'private_chat', 'invite': [expected_owner],
            'initial_state': [] if plaintext else [
                {'type':'m.room.encryption', 'state_key':'', 'content':{'algorithm':ALGORITHM}},
            ],
        }))['room_id']
        encoded = quote(origin, safe='')
        await req('POST', f'{prefix}/join/{encoded}', owner['access_token'], {})
        async def send_command(txn, text):
            kind = 'm.room.message' if plaintext else 'm.room.encrypted'
            # Plaintext uses a real Matrix text event. The encrypted fixture is not valid ciphertext;
            # Hermes gets the decoded test command without any Matrix device credentials.
            data = ({'msgtype': 'm.text', 'body': text} if plaintext else
                    {'algorithm': ALGORITHM, 'ciphertext': 'fixture ciphertext', 'session_id': 'fixture_session'})
            return (await req('PUT', f'{prefix}/rooms/{encoded}/send/{kind}/{txn}', owner['access_token'], data))['event_id']

        event_id = await send_command('synthetic-command', '!workroom Real server fixture')
        source = SessionSource(platform=Platform.MATRIX, user_id=expected_owner, chat_id=origin,
                               chat_type='dm', message_id=event_id)
        shutil.copytree(HERE, home/'plugins/matrix-workroom', ignore=shutil.ignore_patterns('.git', 'tests', '__pycache__'))
        (home/'config.yaml').write_text(json.dumps({'plugins': {'enabled': ['matrix-workroom'], 'entries':{
            'matrix-workroom': {'settings':{'owner_mxid':expected_owner, 'allow_unencrypted_origin':plaintext}},
        }}}))
        settings = {'MATRIX_HOMESERVER': host, 'MATRIX_USER_ID': bot['user_id'],
                    'MATRIX_ACCESS_TOKEN': bot['access_token'], 'MATRIX_E2EE_MODE':'required'}
        discover_plugins(force=True)
        assert get_plugin_commands()['workroom']['busy_policy'] == 'dispatch'
        incoming = _normalize_matrix_bang_command('!workroom Real server fixture')
        assert incoming == '/workroom Real server fixture'
        event = MessageEvent(text=incoming, source=source, message_id=event_id)
        runner = object.__new__(GatewayRunner)
        runner.config = GatewayConfig()
        runner._session_key_for_source = lambda source: build_session_key(source, profile='loopback')
        runner._resident_agent_for = lambda session_key: None
        @contextmanager
        def session_scope(context):
            yield
        runner._session_env_scope = session_scope
        runner._check_slash_access = lambda source, canonical_cmd: None
        release = asyncio.Event()
        finished = asyncio.Event()

        async def busy_task():
            await release.wait()
            finished.set()

        active = asyncio.create_task(busy_task())
        original = httpx.AsyncClient
        discard_response = False

        async def maybe_lose_create_response(response):
            if discard_response and response.request.url.path == f'{prefix}/createRoom':
                response.raise_for_status()
                raise httpx.ReadTimeout('deliberately lost response after real server commit',
                                        request=response.request)
        try:
            with patch.dict(os.environ, settings), patch.object(httpx, 'AsyncClient',
                         side_effect=lambda **kw: original(verify=tls,
                             event_hooks={'response':[maybe_lose_create_response]}, **kw)):
                handled, reply = await runner._busy_command_turn(event, runner._session_key_for_source(source), None)
                assert handled and reply and reply.startswith('Workroom ready (invited):'), reply
                assert not active.done() and not finished.is_set(), 'originating task retired before command replied'
                repeats = await runner._busy_command_turn(event, runner._session_key_for_source(source), None)
                assert repeats == (True, reply)

                loss_id = await send_command('lost-response', '/workroom Recovery fixture')
                loss_source = replace(source, message_id=loss_id)
                loss = MessageEvent(text='/workroom Recovery fixture', source=loss_source, message_id=loss_id)
                discard_response = True
                handled, uncertain = await runner._busy_command_turn(loss, runner._session_key_for_source(source), None)
                assert handled and uncertain and uncertain.startswith('I could not verify'), uncertain
                discard_response = False
                handled, recovered = await runner._busy_command_turn(loss, runner._session_key_for_source(source), None)
                assert handled and recovered and recovered.startswith('Workroom ready (invited):'), recovered
                assert not active.done()
            created = await req('GET', f'{prefix}/joined_rooms', bot['access_token'])
            assert len(created['joined_rooms']) == 3, created
            others = set(created['joined_rooms']) - {origin}
            (dest,) = [room for room in others if quote(room, safe='!') in reply]
            (recovery,) = others - {dest}
            assert quote(recovery, safe='!') in recovered
            assert ':' not in dest, 'expected a v12 homeserver room ID'
            assert quote(dest, safe='!') in reply
            ds = quote(dest, safe='')
            await req('POST', f'{prefix}/join/{ds}', owner['access_token'], {})
            members = await req('GET', f'{prefix}/rooms/{ds}/joined_members', bot['access_token'])
            assert set(members['joined']) == {expected_owner, bot['user_id']}
            encryption = await req('GET', f'{prefix}/rooms/{ds}/state/m.room.encryption', bot['access_token'])
            assert encryption['algorithm'] == ALGORITHM
            assert runner._session_key_for_source(source) != runner._session_key_for_source(replace(source, chat_id=dest))
            release.set()
            await asyncio.wait_for(active, timeout=2)
            assert finished.is_set()
        finally:
            if not active.done():
                active.cancel()
                await asyncio.gather(active, return_exceptions=True)
    print('PASS: real Hermes plugin discovery, Matrix ! parsing and busy handler, real TLS Synapse v12 create/readback, '
          'no duplicates after replays, lost response recovered from real state, owner accepted invite, '
          'distinct room keys, held turn finished normally; '
          + ('plaintext origin with configured opt-in' if plaintext else 'encrypted origin fixture'))


def main():
    # Refuse execution in an ordinary production network or profile, even if invoked accidentally.
    if {name for _, name in socket.if_nameindex()} != {'lo'}:
        raise RuntimeError('test requires a loopback-only network namespace')
    core, interpreter = sys.argv[1:]
    env_home = Path(os.environ['HERMES_HOME'])
    if not env_home.is_dir() or any(env_home.iterdir()):
        raise RuntimeError('test requires an empty temporary HERMES_HOME')
    sys.path.insert(0, core)
    with tempfile.TemporaryDirectory(prefix='synapse-fixture-') as path:
        work = Path(path)
        config, host, tls = disposable_synapse(work, interpreter)
        with (work/'synapse.log').open('w+') as log:
            server = subprocess.Popen([interpreter, '-m', 'synapse.app.homeserver', '-c', str(config)],
                                      cwd=work, stdout=log, stderr=subprocess.STDOUT)
            try:
                with httpx.Client(base_url=host, verify=tls, trust_env=False, timeout=1) as health:
                    for _ in range(80):
                        if server.poll() is not None:
                            raise RuntimeError('test Synapse exited')
                        try:
                            if health.get('/_matrix/client/versions').is_success:
                                break
                        except httpx.TransportError:
                            pass
                        time.sleep(0.1)
                    else:
                        raise RuntimeError('test Synapse did not become ready')
                asyncio.run(exercise(host, tls, env_home))
            except Exception:
                log.seek(0)
                print(log.read()[-7000:], file=sys.stderr)
                raise
            finally:
                if server.poll() is None:
                    server.terminate()
                    try:
                        server.wait(timeout=5)
                    except subprocess.TimeoutExpired:
                        server.kill()
                        server.wait(timeout=5)


if __name__ == '__main__':
    main()

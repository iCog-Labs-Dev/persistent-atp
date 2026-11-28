"""Real HTTP, signal and restart checks for the deployed receiver contract."""
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import threading
import time

import httpx
import pytest

from omegaclaw.api import serve
from omegaclaw.receiver import ReferenceReceiver
from omegaclaw.service import OperationService
from omegaclaw.deployment import wait_ready

TOKEN = 'deployment-lifecycle-test-token'


def test_container_bind_requires_explicit_opt_in(tmp_path):
    service = OperationService(tmp_path)
    try:
        with pytest.raises(ValueError, match='loopback'):
            serve(service, TOKEN, '0.0.0.0')
        server = serve(service, TOKEN, '0.0.0.0', allow_container_bind=True)
        server.server_close()
    finally:
        service.close()


def test_readiness_is_bounded_and_drain_rejects_new_work(tmp_path):
    service = OperationService(tmp_path)
    receiver = ReferenceReceiver(service)
    server = serve(service, TOKEN, receiver=receiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f'http://127.0.0.1:{server.server_port}'
    entered, release = threading.Event(), threading.Event()
    def slow():
        entered.set()
        release.wait(5)
    service.artifacts.check_ready = slow
    try:
        assert httpx.get(url + '/ready', timeout=1).status_code == 503
        assert entered.wait(1)
        assert httpx.get(url + '/health', timeout=1).status_code == 200
        assert httpx.get(url + '/ready', timeout=1).status_code == 503
        release.set()
        deadline = time.monotonic() + 2
        while httpx.get(url + '/ready').status_code != 200:
            assert time.monotonic() < deadline
            time.sleep(.01)
        receiver.begin_drain()
        assert httpx.get(url + '/ready').json()['status'] == 'draining'
        assert httpx.post(url + '/v1/operations', headers={'Authorization': 'Bearer ' + TOKEN}, json={}).status_code == 503
        assert httpx.get(url + '/health').status_code == 200
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        receiver.close()
        service.close()


def test_health_probe_waits_for_refresh_with_a_bounded_deadline(tmp_path):
    service = OperationService(tmp_path)
    receiver = ReferenceReceiver(service)
    server = serve(service, TOKEN, receiver=receiver)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    release = threading.Event()
    service.artifacts.check_ready = lambda: release.wait(3)
    url = f'http://127.0.0.1:{server.server_port}/ready'
    try:
        started = time.monotonic()
        assert wait_ready(url, seconds=.2)['ready'] is False
        assert time.monotonic() - started < 1
        threading.Timer(.15, release.set).start()
        assert wait_ready(url, seconds=2)['ready'] is True
        receiver.begin_drain()
        assert wait_ready(url, seconds=2)['status'] == 'draining'
    finally:
        release.set()
        server.shutdown()
        server.server_close()
        receiver.close()
        service.close()


def test_real_sigterm_exits_cleanly_and_state_reopens(tmp_path):
    config = tmp_path / 'config.json'
    state = tmp_path / 'state'
    config.write_text(json.dumps({'root': str(state), 'workspace': 'reference',
        'host': '127.0.0.1', 'port': 0, 'token_env': 'PERSISTENT_ATP_OMEGA_TOKEN'}))
    process = subprocess.Popen([sys.executable, '-m', 'omegaclaw.cli', 'serve', '--config', str(config)],
        env={**os.environ, 'PERSISTENT_ATP_OMEGA_TOKEN': TOKEN, 'PYTHON_DOTENV_DISABLED': '1'},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    try:
        # The service emits the listening address before it enters the loop.
        address = json.loads(process.stdout.readline())
        assert address['status'] == 'listening'
        url = f"http://127.0.0.1:{address['port']}"
        body = {'schema_version': 1, 'request_id': 'before-stop', 'workspace': 'reference',
            'operation': 'proof-create', 'arguments': {'spec': json.dumps({
                'proof_id': 'restart', 'title': 'Restart', 'literal_target': 'True'})}}
        created = httpx.post(url + '/v1/operations', json=body,
            headers={'Authorization': 'Bearer ' + TOKEN}).json()
        assert created['phase'] == 'finished'
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=5) == 0, process.stderr.read()
        reopened = OperationService(state)
        try:
            assert reopened.submit(body) == created
            assert reopened.store.verify_chain('restart') == 1
        finally:
            reopened.close()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()


def test_sigterm_is_bounded_even_when_http_client_stalls_body(tmp_path):
    config = tmp_path / 'config.json'
    config.write_text(json.dumps({'root': str(tmp_path / 'state'), 'workspace': 'reference',
        'host': '127.0.0.1', 'port': 0, 'token_env': 'PERSISTENT_ATP_OMEGA_TOKEN'}))
    process = subprocess.Popen([sys.executable, '-m', 'omegaclaw.cli', 'serve', '--config', str(config)],
        env={**os.environ, 'PERSISTENT_ATP_OMEGA_TOKEN': TOKEN, 'PYTHON_DOTENV_DISABLED': '1',
            'PERSISTENT_ATP_SHUTDOWN_TIMEOUT_S': '.5'},
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    connection = None
    try:
        port = json.loads(process.stdout.readline())['port']
        connection = socket.create_connection(('127.0.0.1', port), timeout=2)
        connection.sendall((f'POST /v1/operations HTTP/1.1\r\nHost: localhost\r\n'
            f'Authorization: Bearer {TOKEN}\r\nContent-Length: 500\r\n\r\n{{').encode())
        # Synchronize with the handler entering its body read: a second request
        # cannot finish while the single HTTP handler is occupied.
        with pytest.raises(httpx.ReadTimeout):
            httpx.get(f'http://127.0.0.1:{port}/health', timeout=.1)
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=3) == 75
        assert 'drain-timeout' in process.stdout.read()
        reopened = OperationService(tmp_path / 'state')
        try:
            assert reopened.store.proof_ids() == []
        finally:
            reopened.close()
    finally:
        if connection:
            connection.close()
        if process.poll() is None:
            process.kill()
            process.wait()

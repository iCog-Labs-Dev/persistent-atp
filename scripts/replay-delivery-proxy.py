"""Test-only HTTP fault: lose one verified replay response after provider commit."""
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import socket
import threading
import time
import urllib.error
import urllib.request

receipt = Path('/evidence/replay-delivery-fault.json')
lock = threading.Lock()


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *_args):
        pass

    def do_GET(self):
        if self.path.startswith('/formal-replays/') and os.environ.get('REPLAY_LEGACY_CONTROL') == '1':
            self.send_error(404)
            return
        if self.path == '/proxy-health':
            self.send_response(200)
            self.end_headers()
            self.wfile.write(b'{"ready":true}')
            return
        self.forward()

    def do_POST(self):
        self.forward()

    def do_PUT(self):
        self.forward()

    def forward(self):
        size = int(self.headers.get('Content-Length', '0'))
        if not 0 <= size <= 16 * 1024 * 1024:
            self.send_error(413)
            return
        body = self.rfile.read(size) if size else None
        headers = {'Content-Type': self.headers.get('Content-Type', 'application/json')}
        if self.headers.get('Authorization'):
            headers['Authorization'] = self.headers['Authorization']
        request = urllib.request.Request('http://provider:8000' + self.path, data=body,
            headers=headers, method=self.command)
        try:
            upstream = urllib.request.urlopen(request, timeout=125)
        except urllib.error.HTTPError as error:
            upstream = error
        with upstream:
            raw, status = upstream.read(), upstream.code
            response_headers = list(upstream.headers.items())
        if ((self.command == 'POST' and self.path == '/formal-replay')
                or (self.command == 'PUT' and self.path.startswith('/formal-replays/'))) and status == 200:
            response = json.loads(raw)
            with lock:
                verdict = response.get('receipt', response)
                if verdict.get('status') == 'verified' and not receipt.exists():
                    evidence = {'fault': 'verified-replay-response-lost-after-provider-commit',
                        'request': json.loads(body), 'response': response,
                        'response_sha256': hashlib.sha256(raw).hexdigest()}
                    temporary = receipt.with_suffix('.pending')
                    with temporary.open('w') as stream:
                        json.dump(evidence, stream, sort_keys=True)
                        stream.flush()
                        os.fsync(stream.fileno())
                    temporary.replace(receipt)
                    time.sleep(float(os.environ.get('REPLAY_FAULT_HOLD_SECONDS', '0')))
                    self.close_connection = True
                    self.connection.shutdown(socket.SHUT_RDWR)
                    self.connection.close()
                    return
        self.send_response(status)
        for name, value in response_headers:
            if name.lower() not in {'content-length', 'transfer-encoding', 'connection', 'server', 'date'}:
                self.send_header(name, value)
        self.send_header('Content-Length', str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


ThreadingHTTPServer(('0.0.0.0', 8001), Handler).serve_forever()

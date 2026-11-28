"""Signal-aware receiver shutdown with a bounded drain of durable work."""
from __future__ import annotations

import json
import os
import signal
import threading
import time


def run_server(server, receiver, service, *, drain_seconds=25, hard_exit=os._exit):
    if not 0 < drain_seconds <= 300:
        raise ValueError('drain_seconds must be within (0, 300]')
    stopping = threading.Event()
    deadline = None
    watchdog = None

    def expired():
        print(json.dumps({'status': 'drain-timeout', 'pending_work': 'requires-recovery'}), flush=True)
        hard_exit(75)

    def stop(_signum, _frame):
        nonlocal deadline, watchdog
        if stopping.is_set():
            return
        stopping.set()
        deadline = time.monotonic() + drain_seconds
        watchdog = threading.Timer(drain_seconds, expired)
        watchdog.daemon = True
        watchdog.start()
        # HTTPServer.shutdown must run outside its serve_forever thread.
        def drain():
            receiver.begin_drain()
            server.shutdown()
        threading.Thread(target=drain, daemon=True).start()

    previous = {number: signal.signal(number, stop) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        server.serve_forever(poll_interval=.1)
    finally:
        drained = threading.Event()

        def close():
            receiver.begin_drain()
            server.server_close()
            receiver.close()
            service.close()
            drained.set()

        threading.Thread(target=close, daemon=True).start()
        remaining = max(0, deadline - time.monotonic()) if deadline else drain_seconds
        if not drained.wait(remaining):
            # Do not close databases under live workers or rewrite pending work
            # as successful. Recovery must inspect the original durable intent.
            expired()
        if watchdog:
            watchdog.cancel()
        for number, handler in previous.items():
            signal.signal(number, handler)

"""Real loopback HTTP latency while slow dependencies and a control are outstanding."""
from concurrent.futures import ThreadPoolExecutor
import json
import threading
import time
import unittest
from urllib.request import build_opener, ProxyHandler
from unittest.mock import patch

from studio_orchestrator import StudioOrchestrator
from test_v3_bridge import bridge_with, StartApi
from v4_bridge import Handler, StudioHTTPServer


class Latency(unittest.TestCase):
    def test_delayed_refresh_and_control(self):
        for delay in (1.2, 5):
            b = bridge_with(StartApi(True))
            b.orchestrator = StudioOrchestrator(b)
            def delayed(**_):
                time.sleep(delay)
                return {"ok": True}
            b._collect_status = delayed
            class Local(Handler):
                bridge = b
                def log_message(self, *args):
                    pass
            with StudioHTTPServer(("127.0.0.1", 0), Local) as server:
                thread = threading.Thread(target=server.serve_forever, args=(.02,), daemon=True)
                thread.start()
                try:
                    def request(path):
                        client = build_opener(ProxyHandler({}))
                        started = time.monotonic()
                        with client.open(f"http://127.0.0.1:{server.server_port}/" + path, timeout=2) as response:
                            value = json.load(response)
                        if path == "v4/status":
                            self.assertTrue(value["stale"])
                            self.assertFalse(value["ok"])
                        else:
                            self.assertIn("sampledAt", value)
                        return 1000 * (time.monotonic() - started)
                    with ThreadPoolExecutor(8) as pool, patch.object(
                            b.orchestrator, "_ensure_just_in_ready", side_effect=delayed), patch.object(
                                b, "discover", return_value={"rodecaster_usb_detected": True}):
                        arm = pool.submit(b.orchestrator.arm, skip_cameras=True, synchronous=True)
                        for path in ("v4/status", "studio/state"):
                            samples = sorted(pool.map(request, [path] * 40))
                            print(f"{path} delay={delay}s n=40 p95={samples[37]:.2f}ms max={samples[-1]:.2f}ms")
                            self.assertLess(samples[-1], 1000)
                        self.assertTrue(arm.result(timeout=7)["ok"], arm.result())
                finally:
                    server.shutdown()
                    thread.join(timeout=2)

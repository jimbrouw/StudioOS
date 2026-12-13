import json
import socket
import struct
import threading
import unittest

from kasa_control import (
    decrypt_kasa_payload,
    encrypt_kasa_payload,
    get_plug_info,
    set_plug_state,
    set_plugs,
)


class FakeKasaPlugServer:
    """Minimal TCP server implementing the TP-Link Kasa XOR-autokey protocol."""

    def __init__(self, alias="Cameras", initial_on=False):
        self.alias = alias
        self.relay_state = 1 if initial_on else 0
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.port = self.sock.getsockname()[1]
        self.sock.listen(8)
        self.running = True
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while self.running:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                break
            with conn:
                header = conn.recv(4)
                if len(header) < 4:
                    continue
                (length,) = struct.unpack(">I", header)
                body = conn.recv(length)
                req = json.loads(decrypt_kasa_payload(body))
                system = req.get("system") or {}
                if "set_relay_state" in system:
                    self.relay_state = int(system["set_relay_state"]["state"])
                    resp = {"system": {"set_relay_state": {"err_code": 0}}}
                else:
                    resp = {
                        "system": {
                            "get_sysinfo": {
                                "err_code": 0,
                                "alias": self.alias,
                                "model": "HS103",
                                "relay_state": self.relay_state,
                            }
                        }
                    }
                conn.sendall(encrypt_kasa_payload(json.dumps(resp)))

    def close(self):
        self.running = False
        self.sock.close()


class KasaControlTests(unittest.TestCase):
    def test_encrypt_decrypt_round_trip(self):
        payload = '{"system":{"set_relay_state":{"state":1}}}'
        wire = encrypt_kasa_payload(payload)
        (length,) = struct.unpack(">I", wire[:4])
        self.assertEqual(length, len(payload))
        self.assertEqual(decrypt_kasa_payload(wire[4:]), payload)

    def test_set_and_verify_plug_state_over_tcp(self):
        server = FakeKasaPlugServer(alias="Camera Plug 1", initial_on=False)
        try:
            info = get_plug_info("127.0.0.1", port=server.port)
            self.assertFalse(info["on"])
            self.assertEqual(info["alias"], "Camera Plug 1")

            on_result = set_plug_state("127.0.0.1", True, port=server.port, retries=0)
            self.assertTrue(on_result["ok"])
            self.assertTrue(on_result["on"])

            off_result = set_plug_state("127.0.0.1", False, port=server.port, retries=0)
            self.assertTrue(off_result["ok"])
            self.assertFalse(off_result["on"])
        finally:
            server.close()

    def test_set_plugs_handles_empty_list_and_unreachable_plug(self):
        empty = set_plugs([], True)
        self.assertTrue(empty["ok"])
        self.assertTrue(empty["skipped"])

        with socket.socket() as unused:
            unused.bind(("127.0.0.1", 0))
            failed = set_plugs(["127.0.0.1"], True, port=unused.getsockname()[1], timeout=0.2, retries=0)
        self.assertFalse(failed["ok"])
        self.assertIn("error", failed)


if __name__ == "__main__":
    unittest.main()

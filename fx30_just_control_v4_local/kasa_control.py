#!/usr/bin/env python3
"""Zero-dependency native TP-Link Kasa local LAN controller (TCP port 9999).

Replaces external shell wrappers (Developer/build/kasa_plug_control/companion_kasa.command)
with direct, parallel, verified LAN control inside StudioOS V4 Service.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import socket
import struct
import time


DEFAULT_KASA_PORT = 9999


class KasaError(RuntimeError):
    """Raised when a TP-Link Kasa smart plug command fails or cannot be verified."""


def encrypt_kasa_payload(plaintext: str) -> bytes:
    """TP-Link Kasa XOR-autokey cipher with 4-byte big-endian length prefix."""
    raw = plaintext.encode("utf-8")
    key = 171
    out = bytearray(struct.pack(">I", len(raw)))
    for byte in raw:
        cipher = key ^ byte
        key = cipher
        out.append(cipher)
    return bytes(out)


def decrypt_kasa_payload(ciphertext: bytes) -> str:
    """Decode TP-Link Kasa XOR-autokey payload (without the 4-byte length header)."""
    key = 171
    out = bytearray()
    for byte in ciphertext:
        plain = key ^ byte
        key = byte
        out.append(plain)
    return out.decode("utf-8", errors="replace")


def _recv_exact(sock: socket.socket, count: int) -> bytes:
    chunks = []
    remaining = count
    while remaining > 0:
        chunk = sock.recv(remaining)
        if not chunk:
            raise KasaError("Kasa plug closed connection before sending full response")
        chunks.append(chunk)
        remaining -= len(chunk)
    return b"".join(chunks)


def send_kasa_command(
    host: str,
    command: dict,
    *,
    port: int = DEFAULT_KASA_PORT,
    timeout: float = 4.0,
) -> dict:
    """Send one JSON command to a TP-Link Kasa plug over TCP 9999 and return parsed JSON."""
    payload = encrypt_kasa_payload(json.dumps(command, separators=(",", ":")))
    try:
        with socket.create_connection((host, int(port)), timeout=float(timeout)) as sock:
            sock.settimeout(float(timeout))
            sock.sendall(payload)
            header = _recv_exact(sock, 4)
            (length,) = struct.unpack(">I", header)
            if length <= 0 or length > 1_048_576:
                raise KasaError(f"Unexpected Kasa response length {length} from {host}")
            body = _recv_exact(sock, length)
    except OSError as exc:
        raise KasaError(f"Cannot reach Kasa plug {host}:{port}: {exc}") from exc

    decoded = decrypt_kasa_payload(body)
    try:
        return json.loads(decoded)
    except json.JSONDecodeError as exc:
        raise KasaError(f"Invalid JSON from Kasa plug {host}: {exc}") from exc


def get_plug_info(host: str, *, port: int = DEFAULT_KASA_PORT, timeout: float = 4.0) -> dict:
    """Read sysinfo from a Kasa plug and return normalized state."""
    resp = send_kasa_command(host, {"system": {"get_sysinfo": {}}}, port=port, timeout=timeout)
    info = (resp.get("system") or {}).get("get_sysinfo") or {}
    if not info:
        raise KasaError(f"Kasa plug {host} returned empty sysinfo")
    err_code = int(info.get("err_code", 0))
    if err_code != 0:
        raise KasaError(f"Kasa plug {host} sysinfo error {err_code}")
    return {
        "host": host,
        "alias": str(info.get("alias") or host),
        "model": str(info.get("model") or ""),
        "on": bool(info.get("relay_state", 0)),
    }


def set_plug_state(
    host: str,
    on: bool,
    *,
    port: int = DEFAULT_KASA_PORT,
    timeout: float = 4.0,
    retries: int = 2,
    retry_delay: float = 0.5,
) -> dict:
    """Switch a Kasa smart plug ON or OFF and verify its relay_state via sysinfo."""
    desired = 1 if on else 0
    last_error: Exception | None = None
    attempts = max(1, int(retries) + 1)

    for attempt in range(attempts):
        try:
            resp = send_kasa_command(
                host,
                {"system": {"set_relay_state": {"state": desired}}},
                port=port,
                timeout=timeout,
            )
            set_res = (resp.get("system") or {}).get("set_relay_state") or {}
            err_code = int(set_res.get("err_code", -1))
            if err_code != 0:
                raise KasaError(f"Kasa plug {host} rejected relay_state={desired} (err_code={err_code})")
            info = get_plug_info(host, port=port, timeout=timeout)
            if info["on"] != bool(on):
                raise KasaError(f"Kasa plug {host} read back on={info['on']}, expected {bool(on)}")
            return {"ok": True, **info}
        except KasaError as exc:
            last_error = exc
            if attempt + 1 < attempts:
                time.sleep(max(0.0, float(retry_delay)))

    return {"ok": False, "host": host, "on": None, "error": str(last_error or "Kasa plug failed")}


def set_plugs(
    hosts: list[str],
    on: bool,
    *,
    port: int = DEFAULT_KASA_PORT,
    timeout: float = 4.0,
    retries: int = 2,
    retry_delay: float = 0.5,
) -> dict:
    """Switch multiple Kasa plugs in parallel and return aggregated verification."""
    clean_hosts = [str(item).strip() for item in hosts if str(item).strip()]
    if not clean_hosts:
        return {"ok": True, "skipped": True, "desiredOn": bool(on), "plugs": []}

    if len(clean_hosts) == 1:
        results = [
            set_plug_state(
                clean_hosts[0],
                on,
                port=port,
                timeout=timeout,
                retries=retries,
                retry_delay=retry_delay,
            )
        ]
    else:
        with ThreadPoolExecutor(max_workers=len(clean_hosts)) as executor:
            futures = [
                executor.submit(
                    set_plug_state,
                    host,
                    on,
                    port=port,
                    timeout=timeout,
                    retries=retries,
                    retry_delay=retry_delay,
                )
                for host in clean_hosts
            ]
            results = [future.result() for future in futures]

    all_ok = all(item.get("ok") for item in results)
    return {
        "ok": all_ok,
        "desiredOn": bool(on),
        "plugs": results,
        **({} if all_ok else {"error": "; ".join(f"{r['host']}: {r.get('error')}" for r in results if not r.get("ok"))}),
    }

#!/usr/bin/env python3
"""Built-in Resend email notifications for StudioOS V4 completion & live alerts.

Replaces the legacy polling LaunchAgent (com.buildstudio.studioos.completion-email)
by sending completion and fault emails directly when events occur, while sharing
the same deduplication state file (v4-email-state.json) for a clean cutover.
"""

from __future__ import annotations

import hashlib
import html
import fcntl
from contextlib import contextmanager
import json
import os
import subprocess
import threading
import time
import uuid
from pathlib import Path
from urllib.error import HTTPError
from urllib.request import Request, urlopen


DEFAULT_EMAIL_STATE_PATH = Path.home() / "Library/Application Support/StudioOS/State/v4-email-state.json"
DEFAULT_API_KEY_ENV = "FX30_RESEND_API_KEY"
ALERT_RETRY_COOLDOWN_SECONDS = 300.0


def _resolve_email_config(raw_config: dict | None) -> dict:
    """Resolve V4 email config, optionally inheriting fields from fx30-bridge.json."""
    email_cfg = dict(raw_config or {})
    inherit_path = email_cfg.get("inheritFromConfig")
    if inherit_path:
        try:
            inherited_root = json.loads(Path(str(inherit_path)).expanduser().read_text(encoding="utf-8"))
            inherited = inherited_root.get("email") or {}
            merged = dict(inherited)
            for key, value in email_cfg.items():
                if value is not None:
                    merged[key] = value
            return merged
        except (OSError, json.JSONDecodeError, TypeError):
            return email_cfg
    return email_cfg


def resolve_resend_api_key(email_config: dict) -> str | None:
    """Read Resend API key from environment first, then macOS Keychain."""
    api_key_name = str(email_config.get("apiKeyEnv") or DEFAULT_API_KEY_ENV)
    env_key = os.environ.get(api_key_name)
    if env_key:
        return env_key.strip()
    try:
        completed = subprocess.run(
            ["/usr/bin/security", "find-generic-password", "-s", api_key_name, "-w"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if completed.returncode == 0 and completed.stdout.strip():
            return completed.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return None
    return None


def send_resend_message(
    email_config: dict,
    subject: str,
    text_body: str,
    html_body: str,
    *,
    files: str = "",
    timeout_seconds: float = 20.0,
) -> dict:
    """Send one email via the Resend HTTP API."""
    sender = email_config.get("from")
    recipients = email_config.get("to") or []
    if isinstance(recipients, str):
        recipients = [recipients]
    recipients = [str(item).strip() for item in recipients if str(item).strip()]
    api_key = resolve_resend_api_key(email_config)

    missing = [
        name
        for name, value in (("from", sender), ("to", recipients), ("apiKey", api_key))
        if not value
    ]
    if missing:
        return {"ok": False, "provider": "resend", "error": f"Missing Resend email settings: {', '.join(missing)}"}

    payload = json.dumps({
        "from": sender,
        "to": recipients,
        "subject": subject,
        "text": text_body,
        "html": html_body,
    }).encode("utf-8")
    request = Request(
        "https://api.resend.com/emails",
        data=payload,
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "User-Agent": "StudioOS-V4/2.0",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout_seconds) as response:
            response_body = response.read().decode("utf-8", errors="replace")
        return {
            "ok": True,
            "provider": "resend",
            "to": recipients,
            "files": files,
            "response": response_body,
        }
    except HTTPError as exc:
        body = exc.read().decode("utf-8", errors="replace")
        return {"ok": False, "provider": "resend", "error": f"Resend HTTP {exc.code}: {body}"}
    except Exception as exc:
        return {"ok": False, "provider": "resend", "error": str(exc)}


class EmailNotifier:
    """Event-driven Resend email notifier embedded directly inside V4 Bridge."""

    def __init__(self, config: dict | None = None):
        cfg = config or {}
        raw_email = cfg.get("email") or {}
        self.email_config = _resolve_email_config(raw_email)
        self.enabled = bool(self.email_config.get("enabled", False))
        self.provider = str(self.email_config.get("provider", "resend")).lower()
        state_override = self.email_config.get("stateFile")
        self.state_path = Path(str(state_override)).expanduser() if state_override else DEFAULT_EMAIL_STATE_PATH
        self._lock = threading.RLock()
        self.last_result: dict | None = None

    def _read_state(self) -> dict:
        with self._lock:
            try:
                if self.state_path.exists():
                    return json.loads(self.state_path.read_text(encoding="utf-8"))
            except FileNotFoundError:
                pass
            return {}

    def _write_state(self, state: dict) -> None:
        with self._lock:
            self.state_path.parent.mkdir(parents=True, exist_ok=True)
            temp_path = self.state_path.with_name(f".{self.state_path.name}.tmp-{uuid.uuid4().hex}")
            try:
                with temp_path.open("x", encoding="utf-8") as f:
                    json.dump(state, f)
                    f.flush()
                    os.fsync(f.fileno())
                os.replace(temp_path, self.state_path)
                fd = os.open(self.state_path.parent, os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            finally:
                temp_path.unlink(missing_ok=True)

    @contextmanager
    def _transaction(self):
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self.state_path.with_suffix(".lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            yield self._read_state()

    def _send_event(self, key, metadata, subject, text, body, **kwargs):
        """Reserve before provider I/O. An interrupted send is ambiguous on restart."""
        try:
            with self._transaction() as state:
                events = state.setdefault("events", {})
                old = events.get(key)
                legacy = (state.get("lastEmailedJobId") == metadata["jobId"] if metadata["type"] == "completion"
                          else state.get("lastAlertFingerprint") == key)
                if old or legacy:
                    sent = not old or old.get("delivery") == "sent"
                    return {"ok": sent, "skipped": True, "delivery": "sent" if sent else "unknown",
                            "reason": "Previously sent" if sent else "Check provider before retry"}
                events[key] = {**metadata, "delivery": "pending", "at": time.time()}
                self._write_state(state)
        except (OSError, ValueError) as exc:
            return {"ok": False, "delivery": "blocked", "error": str(exc)}
        try:
            response = send_resend_message(self.email_config, subject, text, body, **kwargs)
        except Exception as exc:
            response = {"ok": False, "error": str(exc)}
        sent = response.get("ok") is True
        entry = {**metadata, **response, "delivery": "sent" if sent else "unknown", "at": time.time()}
        try:
            with self._transaction() as state:
                state["events"][key] = entry
                if sent and metadata["type"] == "completion":
                    state.update(lastEmailedJobId=metadata["jobId"], sentAt=entry["at"])
                elif sent:
                    state.update(lastAlertFingerprint=key, lastAlertCategory=metadata["category"],
                                 lastAlertJobId=metadata["jobId"], lastAlertSentAt=entry["at"])
                self._write_state(state)
        except (OSError, ValueError, KeyError) as exc:
            entry.update(ok=False, delivery="unknown", error=str(exc))
        self.last_result = dict(entry)
        return entry

    def status(self) -> dict:
        with self._lock:
            last = dict(self.last_result) if isinstance(self.last_result, dict) else None
        return {
            "enabled": self.enabled,
            "provider": self.provider,
            "statePath": str(self.state_path),
            "needsReconciliation": [key for key, e in self._read_state().get("events", {}).items()
                                    if e.get("delivery") != "sent"] if self.enabled else [],
            "lastResult": last,
        }

    def notify_post_record_complete(
        self,
        job_id: str,
        result: dict,
        *,
        local_only: bool = False,
        delivery_provider: str = "LucidLink",
        require_volumes_mount: bool = True,
    ) -> dict:
        if not self.enabled:
            return {"ok": True, "skipped": True, "reason": "Email notifications are disabled"}
        if self.provider != "resend":
            return {"ok": False, "error": f"Unsupported email provider: {self.provider}"}
        if local_only or delivery_provider != "LucidLink" or not job_id:
            return {"ok": True, "skipped": True, "reason": "Not a LucidLink delivery"}

        masters = result.get("masters") or []
        proxies = result.get("proxiesDelivered") or []
        audio = result.get("audioDelivered") or []
        video_receipts = [*masters, *proxies]
        all_receipts = video_receipts + audio
        if (result.get("state") != "complete" or result.get("ok") is not True or result.get("jobId") != job_id
                or (len(masters), len(proxies), len(audio)) != (3, 3, 4)
                or {r.get("role") for r in audio} != {"main_mix", "mic1", "mic2", "mic3"}
                or len({r.get("destination") for r in all_receipts}) != 10
                or not all(r.get("verified") is True and r.get("takeId") == job_id and r.get("destination")
                           for r in all_receipts)):
            return {"ok": False, "skipped": True, "reason": "Verified delivery receipts incomplete"}

        destinations = [Path(str(item["destination"])) for item in all_receipts]
        if require_volumes_mount and not all(p.is_absolute() and p.parts[1:2] == ("Volumes",) for p in destinations):
            return {"ok": True, "skipped": True, "reason": "Delivery destinations are not under /Volumes"}

        prefix = str(self.email_config.get("studioSubjectPrefix") or "StudioOS recording ready")
        video_names = ", ".join(Path(str(item["destination"])).name for item in video_receipts)
        subject = f"{prefix}: {video_names}"
        if len(subject) > 220:
            subject = subject[:217] + "..."

        lines = [
            "StudioOS recording is ready in LucidLink:",
            "",
            f"Masters ({len(masters)}), Proxies ({len(proxies)}), Audio Stems ({len(audio)})",
            "",
            *[str(path) for path in destinations],
        ]
        folder_url = str(self.email_config.get("lucidLinkWebUrl") or "https://app.lucidlink.com/")
        folder = str(destinations[0].parent)
        audio_note = (
            f'<p style="color:#344054;font-size:14px">Audio stems delivered: {len(audio)} WAV files</p>'
            if audio
            else ""
        )
        html_body = (
            '<!doctype html><html><body style="font-family:Arial,sans-serif;color:#17202a;line-height:1.5">'
            '<h2 style="margin:0 0 12px">StudioOS recording is ready</h2>'
            f'<p>{html.escape(video_names)}</p>'
            f'{audio_note}'
            '<p style="margin:24px 0">'
            f'<a href="{html.escape(folder_url, quote=True)}" '
            'style="background:#2463a2;color:#fff;text-decoration:none;padding:12px 18px;border-radius:6px;font-weight:bold">'
            'Open in LucidLink</a></p>'
            '<p style="color:#344054;font-size:14px">Location: studio / Studio Recordings</p>'
            f'<p style="color:#667085;font-size:13px">{html.escape(folder)}</p>'
            '</body></html>'
        )
        return self._send_event("completion/" + job_id, {"jobId": job_id, "type": "completion"},
                                subject, "\n".join(lines), html_body, files=video_names)

    def notify_alert(
        self,
        category: str,
        subject: str,
        problems: list[str],
        *,
        job_id: str | None = None,
    ) -> dict:
        if not self.enabled:
            return {"ok": True, "skipped": True, "reason": "Email notifications are disabled"}
        if self.provider != "resend":
            return {"ok": False, "error": f"Unsupported email provider: {self.provider}"}

        clean_problems = list(dict.fromkeys(str(item).strip() for item in problems if str(item).strip()))
        if not clean_problems:
            return {"ok": True, "skipped": True, "reason": "No alert problems supplied"}

        fingerprint_payload = json.dumps(
            {"category": category, "jobId": job_id, "problems": clean_problems},
            sort_keys=True,
        ).encode("utf-8")
        fingerprint = hashlib.sha256(fingerprint_payload).hexdigest()

        body_lines = ["StudioOS detected an urgent studio recording issue:", ""]
        body_lines.extend(f"- {item}" for item in clean_problems)
        if job_id:
            body_lines.append("")
            body_lines.append(f"Job ID: {job_id}")
        body_lines.append("Dashboard: http://127.0.0.1:3060")
        text_body = "\n".join(body_lines)
        escaped_body = html.escape(text_body).replace("\n", "<br>")
        html_body = (
            '<!doctype html><html><body style="font-family:Arial,sans-serif;color:#17202a;line-height:1.5">'
            f'<h2 style="color:#b42318">{html.escape(subject)}</h2>'
            f'<p>{escaped_body}</p></body></html>'
        )
        return self._send_event(fingerprint, {"category": category, "jobId": job_id, "type": "alert"},
                                subject, text_body, html_body)

    def clear_alert_state(self) -> None:
        if not self.enabled:
            return
        with self._transaction() as persisted:
            for key in ("lastAlertFingerprint", "lastAlertCategory", "lastAlertJobId", "lastAlertSentAt"):
                persisted.pop(key, None)
            self._write_state(persisted)

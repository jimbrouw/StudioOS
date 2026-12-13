"""Single-flight read-only polling. Command authorization never consumes cached results."""
import copy
import threading
import time


class Snapshot:
    def __init__(self):
        self.lock = threading.Lock()
        self.busy = False
        self.finished = threading.Event()
        self.value = {}
        self.timestamp = None
        self.started = self.next_poll = 0
        self.error = None

    def read(self, probe, *, deadline=1, interval=.5, cold_wait=.12):
        now = time.monotonic()
        with self.lock:
            if not self.busy and now >= self.next_poll:
                self.busy = True
                self.finished.clear()
                threading.Thread(target=self.refresh, args=(probe, deadline, interval),
                                 name="studio-status-refresh", daemon=True).start()
            cold = self.timestamp is None
        if cold:
            self.finished.wait(cold_wait)
        with self.lock:
            age = time.monotonic() - self.started if self.timestamp else None
            stale = age is None or age > deadline or self.error is not None
            value = self.value
            meta = {"stale": stale, "ageSeconds": age, "sampledAt": self.timestamp,
                    "refreshing": self.busy, "refreshError": self.error}
        return copy.deepcopy(value), meta

    def refresh(self, probe, deadline, interval):
        started, timestamp = time.monotonic(), time.time()
        try:
            value = copy.deepcopy(probe())
            if not isinstance(value, dict):
                raise ValueError("Status probe returned invalid data")
            if time.monotonic() - started > deadline:
                raise TimeoutError("Refresh missed deadline")
            with self.lock:
                self.started, self.timestamp = started, timestamp
                self.value, self.error = value, None
        except Exception as exc:
            with self.lock:
                self.error = str(exc)
        finally:
            with self.lock:
                self.busy = False
                self.next_poll = time.monotonic() + interval
                self.finished.set()

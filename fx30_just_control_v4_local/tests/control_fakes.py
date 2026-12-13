"""Stateful isolated FX30 protocol peer. Acknowledgment is distinct from completion."""
IDLE = {"ok": True, "token": "test.lease", "cameras": dict.fromkeys(("a", "b", "c"), "idle")}


class Cameras:
    def __init__(self):
        self.calls = []
        self.outcome = {}

    def __call__(self, url, **kwargs):
        action = url.split("/")[-1]
        self.calls.append(action)
        if action == "status":
            return {"ok": True, "cameraStatus": [{"id": c, "warmConnection": True} for c in "abc"]}
        if action in ("start", "stop"):
            body = kwargs["payload"]
            self.outcome = dict(body, record_action=action, record_action_running=False, commandOk=True,
                                cameras=dict.fromkeys("abc", "recording" if action == "start" else "idle"))
            return dict(body, ok=True, started=True)
        if action == "operation":
            return self.outcome
        if action in ("reserve", "validate", "release"):
            return IDLE
        raise AssertionError(url)

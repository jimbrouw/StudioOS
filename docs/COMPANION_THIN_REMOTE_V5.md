# Bitfocus Companion — Thin Remote Setup (StudioOS Phase 3 / V5)

Once `orchestrator.enabled` is set to `true` in `~/Library/Application Support/StudioOS/Config/v4.json`, StudioOS V4 Service (`http://127.0.0.1:3060`) owns the entire studio state machine:

- **TP-Link Kasa camera smart plugs** (native LAN TCP `9999`, parallel & verified)
- **Just In Mac Lite NDI** (auto-launch on ARM, auto-quit 30s after STOP to prevent RAM leaks)
- **ZowieBox 4K Main Stream verification** (parallel across all 3 boxes)
- **Sony FX30 bridge** (`:3030` warm / start / stop)
- **RØDECaster Pro II** (24-bit CoreAudio 4-stem WAV + toggle-safe native CoreMIDI CC17 for microSD backup)
- **LucidLink delivery** (proxies → 4 WAV stems → 4K masters + Resend email + 14-day verified retention)

## Turning Companion Into a Simple 4-Button Stream Deck Remote

You no longer need any hidden Companion buttons (`4/1/2`, `4/1/5`, `4/1/6`, `4/2/5`), shell launchers, or `/private/tmp/*.lock` files. Each Stream Deck button simply sends **one HTTP POST** using Companion's built-in `generic-http` connection:

| Stream Deck Button | Method | URL | JSON Body |
|---|---|---|---|
| **ARM** | `POST` | `http://127.0.0.1:3060/studio/arm` | `{}` |
| **RECORD** | `POST` | `http://127.0.0.1:3060/studio/record` | `{}` |
| **STOP** | `POST` | `http://127.0.0.1:3060/studio/stop` | `{}` |
| **CAMS OFF** | `POST` | `http://127.0.0.1:3060/studio/cams-off` | `{}` |
| **EMERGENCY REC (No FX30)** *(optional)* | `POST` | `http://127.0.0.1:3060/studio/record` | `{"skipCameras": true}` |

## Live Button Status Polling (Optional)
- Poll `GET http://127.0.0.1:3060/studio/state` to display live text/colors:
  - `state == "arming"` → amber (`phase` / `detail`)
  - `state == "armed"` → green (`READY`)
  - `state == "recording"` → red (`REC`)
  - `state == "arm_failed"` → red (`error`)

## Enabling Direct Orchestrator Mode in `v4.json`
Add this block to `~/Library/Application Support/StudioOS/Config/v4.json` (back up `v4.json` first):

```json
"orchestrator": {
  "enabled": true,
  "fx30BaseUrl": "http://127.0.0.1:3030",
  "fx30ArmLauncher": "/Users/podcaststudio/Developer/StudioOS-Build-V4/arm_fx30_studio.sh",
  "justInApp": "/Applications/Just In Mac Lite NDI.app",
  "quitJustInAfterStopSeconds": 30,
  "autoConfirmRodecasterOnArm": true,
  "autoConfirmRodecasterMinutes": 600,
  "kasa": {
    "command": "/Users/podcaststudio/Developer/build/kasa_plug_control/companion_kasa.command",
    "armGroups": ["cameras", "lights"],
    "offGroups": ["cameras", "lights"],
    "optionalGroups": ["lights"]
  },
  "rodecasterMidi": {
    "enabled": true,
    "match": "RODECaster",
    "channel": 1,
    "cc": 17,
    "value": 127
  },
  "obs": {
    "enabled": false
  },
  "zowie": {
    "enabled": true,
    "configPath": "/Users/podcaststudio/Developer/StudioOS-Build-V4/fx30_bridge/config.json"
  }
}
```

## Safe Rollback
Setting `"orchestrator": {"enabled": false}` immediately returns `StudioOS.app` to legacy Companion Page 4 control with zero other changes needed.

# StudioOS

StudioOS coordinates a macOS recording studio: Sony FX30 cameras, NDI video,
OBS, Just In Mac Lite NDI, RØDECaster audio, Bitfocus Companion/Stream Deck,
and local storage with optional LucidLink delivery.

It provides local HTTP services and browser dashboards, guarded recording
controls, media ingest and verification, proxy creation, storage checks, and
operator feedback. It integrates the recorders and devices; it does not replace
their applications or the Sony Camera Remote SDK.

## Project at a glance

| Component | Responsibility | Typical local address |
| --- | --- | --- |
| FX30 bridge | Camera control, warm SDK connections, recording catalog, selected downloads, newest-file ingest and recovery | `http://127.0.0.1:3030/` |
| V4 local control | Just In recording coordination, capacity gates, post-record delivery and proxies | `http://127.0.0.1:3060/` |
| Companion | Operator buttons, shared controls, status variables and guarded camera power-off | Configured separately |
| Just In Mac Lite NDI | NDI recording through its local API | API typically `127.0.0.1:8080` |
| OBS | Program recording and configured audio/video integrations | WebSocket typically port `4455` |
| Sony native helper | SDK connection, status, recording and Contents Transfer | `fx30_bridge/sony-rec` |

Addresses, enabled cameras, destinations and recording modes are configuration
specific. A running dashboard proves service availability, not that every
recorder or audio input is ready.

## How the studio fits together

```text
Sony FX30 cameras ── HDMI ── ZowieBox NDI encoders ── NDI network ── recorders
        │                                                       │
        │ Sony SDK control / Contents Transfer                  ├─ OBS
        │                                                       └─ Just In
        ▼
    FX30 bridge ◄──── Companion / Stream Deck ────► V4 local control
        │                                               │
        └─ camera downloads                 completed recordings / proxies
                            │                           │
                            └──── configured storage ───┘
                                          │
                                  optional LucidLink delivery

RØDECaster supplies the configured USB/MIDI audio workflow and separate card
recordings; its transfer and archive actions are explicit parts of the setup.
```

Different studio modes enable different parts of this diagram. Do not assume
OBS, Just In and all three camera-card recorders run in every mode.

## Repository layout

| Path | Contents |
| --- | --- |
| [`fx30_bridge/`](fx30_bridge/) | Python camera HTTP service, dashboard, ingest helpers and configuration example |
| [`fx30_bridge/sony_rec_src/`](fx30_bridge/sony_rec_src/) | C++ Sony SDK helper source, candidate build and SDK-boundary mocks |
| [`fx30_just_control_v4_local/`](fx30_just_control_v4_local/) | V4 service, dashboard, capacity/storage management, ingest and recovery code |
| [`tests/`](tests/) | Tests for shared root-level helpers |
| Root `.command`, `.sh` and `.py` files | Studio launchers, ARM/RECORD/STOP orchestration, Companion status and power controls |
| Component `service/` directories | Service wrappers, LaunchAgent definitions and deployment notes |
| [`codex.md`](codex.md) | Engineering lessons and hardware-specific implementation notes |

## Requirements

- A macOS studio host. The supplied Sony binaries and build target are for
  Apple Silicon (`arm64`); other platforms are not established by this project.
- Python 3. The core Python services use the standard library; there is no
  root npm package or Python dependency manifest to install.
- Full Xcode for the current native build script, which uses Xcode's Clang
  path, `xcrun`, C++17 and the macOS SDK.
- Sony SDK runtime libraries and supported camera firmware/configuration.
  The checkout includes the helper and runtime files; their presence does not
  establish redistribution rights. Follow Sony's applicable licensing terms.
- FFmpeg and FFprobe for media inspection and proxy processing. Examples use
  `/opt/homebrew/bin/ffmpeg` and `/opt/homebrew/bin/ffprobe`.
- The applications and hardware needed for the chosen mode: Companion, OBS,
  Just In Mac Lite NDI, RØDECaster App/device, cameras and NDI encoders.
- Reachable device networks, sufficient destination space, and a mounted
  LucidLink filespace when delivery is enabled.

Some application automation needs macOS Accessibility permissions. First-time
Sony trust approval may require an operator to confirm on the camera itself.

## Configuration and startup

This repository is a studio integration, not an installation wizard. Review the
configuration before starting a service: the examples can connect to hardware
and enable post-record work; they are not isolated mock configurations.

1. Review [`fx30_bridge/config.example.json`](fx30_bridge/config.example.json)
   and [`fx30_just_control_v4_local/config.example.json`](fx30_just_control_v4_local/config.example.json).
2. Prepare a machine-specific configuration with the correct camera identities,
   enabled devices, IP addresses, paths, recorder channels and delivery settings.
   Preserve an existing configuration instead of replacing it with an example.
3. Keep passwords, API keys and other credentials out of commits. The FX30
   `config.json` is ignored, but the V4 directory currently contains a tracked
   `config.json`: review changes carefully before staging that file. Prefer
   the integrations' supported environment-variable/Keychain mechanisms.
4. Check that the intended ports are free and identify any already-running
   service. Start only one owner of each production port.

For the FX30 bridge, from the repository root, using your reviewed config:

```sh
cd fx30_bridge
python3 bridge.py --background-service --config /absolute/path/to/fx30-config.json
```

The `--background-service` mode avoids the normal OBS/browser startup behavior;
configured warm camera connections can still be established. Studio preflight
and ARM/RECORD/STOP orchestration are handled directly by the V4
`StudioOrchestrator` (`POST http://127.0.0.1:3060/studio/*`).

For V4, from the repository root:

```sh
cd fx30_just_control_v4_local
python3 v4_bridge.py --config /absolute/path/to/v4-config.json --open-dashboard
```

The V4 `.command` launcher uses its own directory. Many root launchers have
absolute paths tied to the studio Mac, so inspect them before using a different
checkout. In the studio deployment used for the recording-browser work, the
active FX30 source was:

```text
/Users/podcaststudio/Developer/StudioOS-Build-V4/fx30_bridge
```

Recheck the actual listener, process command, working directory and config before
deployment. Older docs also reference `/Users/jim/Developer/build`,
`/Users/podcaststudio/Developer/build` and older network addresses; these are
historical installation examples, not portable defaults.

## Everyday operation

### Prepare, record and stop

Use the configured Companion page or appropriate dashboard for the selected
studio mode. Confirm storage, recorder readiness, required warm camera links
and audio/device evidence before ARM/RECORD. STOP must reach a verified terminal
state before another take or a power-off action.

V4 capacity checks combine configured recording/proxy rates and a safety margin.
RØDECaster remaining time uses operator-confirmed device evidence, not a claimed
live capacity API. Overrides are explicit and remain visibly amber.

Leave the service process running while post-record work is active. Closing a
browser tab does not stop the worker, but closing the Terminal that owns the
service can interrupt it. Follow the V4 dashboard's completion/attention result.

### Browse and download individual camera recordings

The FX30 dashboard has a separate recording list and **Download selected** button
for each camera:

1. Browse the desired camera while the studio is idle.
2. Review its SDK-visible recordings and coverage limitations.
3. Tick the desired files. Nothing is selected automatically.
4. Review the count, total size in **GB**, and local destination; confirm download.
5. Watch the camera's progress bar, percentage, GB copied and final result.

Browsing lists metadata; it does not provide in-browser video playback. Sizes
use decimal GB: **1 GB = 1,000,000,000 bytes**.

Files are stored beneath that camera's configured `ingestFolder`:

```text
Selected recordings/<stable source ID>/<original filename>
Selected recordings/manifest.json
```

This feature copies only the approved selection. It does not automatically send
these files through the older newest-file/LucidLink/email delivery workflow.
Originals remain on the camera card.

### Other media workflows

- **COPY FILES / newest-file ingest:** the existing camera/OBS delivery route,
  with behavior determined by its configuration and Companion wiring.
- **Emergency camera master recovery:** an explicit newest-4K-master action for
  the selected camera; it is separate from selected recording downloads.
- **V4 post-record processing:** finalizes the configured recorder outputs and
  performs the configured delivery/proxy work.
- **RØDECaster ingest/archive:** separate guarded transfer operations. The
  official app's UI-based automation has a manual fallback and must be retested
  after application updates.
- **Cameras off:** use Companion's guarded camera-off action after recording,
  copying and camera-dependent operations have finished. Preserve any service
  still needed for post-record processing.

## Verification and limits

Selected camera downloads enforce configured camera identity, confirmed idle
state, serialized operations, free-space preflight and target-only warm-link
restoration. Catalogs report unsupported/inaccessible SDK content explicitly;
**SDK-visible recordings are not a complete card image**.

Downloads use fresh temporary directories, require successful SDK completion and
an exact expected-size match, and publish without overwriting conflicting files.
A manifest records source identity, destination, status, errors and local SHA-256.
Re-selecting the same source skips only a verified matching local copy; incomplete
transfers are retried in a new temporary directory, not resumed byte by byte.

A local checksum supports later local integrity checks. It is not proof of source
checksum equality when the camera cannot supply a source checksum. Likewise,
recording timestamps and matching durations alone do not prove frame/audio sync.

The selected-download route has been exercised on the studio cameras, including
a completed 62.15 GB Camera 2 transfer. That is evidence for this route, not a
blanket validation of every firmware, network, recording mode or recovery path.

Experimental NDI/Source Record configurations and the V4 fixture-based automatic
recovery layer have separate proof boundaries. The recovery layer must not be
presented as enabled automatic real-camera recovery merely because the selected
Sony download feature works. See the component docs for details.

## Local APIs

| Service | Endpoint | Purpose |
| --- | --- | --- |
| FX30 | `GET /health` | Service health |
| FX30 | `GET /record/status` | Cached state, camera/browser jobs and progress |
| FX30 | `POST /record/start`, `/record/stop`, `/record/ingest` | Existing recording/ingest jobs |
| FX30 | `POST /record/recordings/inventory` | Catalog one configured camera |
| FX30 | `POST /record/recordings/download` | Download explicitly confirmed source IDs from that catalog |
| V4 | `GET /v4/status`, `/v4/storage` | State and capacity information |
| V4 | `POST /v4/prepare`, `/v4/record/start`, `/v4/record/stop` | Recording workflow |

Mutating endpoints can operate real hardware. Use the documented dashboard and
payload contracts; HTTP acceptance of a background job is not its final result.
These services are intended for the configured local studio environment. The
FX30 example binds `0.0.0.0`; review network access before using it elsewhere.

## Development and checks

Run from the repository root:

```sh
python3 -m unittest discover -s tests -v
PYTHONPATH=fx30_bridge python3 -m unittest discover -s fx30_bridge/tests -v
PYTHONPATH=fx30_just_control_v4_local python3 -m unittest discover -s fx30_just_control_v4_local/tests -v
bash fx30_bridge/sony_rec_src/test_recording_browser.sh
```

The C++ test uses SDK-boundary mocks and does not initialize a real camera.
A deployment-configuration test can be skipped when the deliberately untracked
FX30 config is absent. Unit tests are not an end-to-end studio recording proof.

Build the native candidate on the supported Mac:

```sh
bash fx30_bridge/sony_rec_src/build.sh
```

This produces **`fx30_bridge/sony-rec.new`**, not a replacement for the live
`sony-rec`. Review and test the candidate before installing it.

## Deployment and rollback

Deploy only during an idle maintenance window. Identify the actual production
source/config and preserve existing changes, the running revision, live binary,
launch method and rollback files. Run the relevant tests and build a candidate
before stopping the identified service. Preserve credentials and media locally.

After replacement, verify the listener, `/health`, status, expected warm links
and a read-only camera inventory. Keep a previous working binary/source revision
and restart procedure available. Do not enable a LaunchAgent merely because its
plist exists in the repository; inspect its wrapper, ports and activation notes.

Detailed procedures:

- [Recording browser, verification, API and rollback](fx30_bridge/RECORDING_BROWSER.md)
- [FX30 service packaging](fx30_bridge/service/README.md)
- [V4 service packaging](fx30_just_control_v4_local/service/README.md)

## Troubleshooting and further reading

| Symptom | First checks |
| --- | --- |
| Dashboard unavailable | Correct port, owning process, config and service Terminal/logs |
| Camera unreachable | Device power, network/switch, address and configured MAC; camera trust/pairing |
| Browse/download refused | Recording or another transfer active, unknown idle state, identity mismatch, expired catalog |
| Download failed or appears stalled | Job error, free space, manifest and partial-file growth; keep incomplete data separate from verified files |
| V4 remains busy after STOP | Recorder finalization and post-record state; use its documented recovery controls |
| Delivery missing | Actual configured destination, mount availability and terminal job result |
| Notification absent | Submission logs, macOS notification settings and Focus; a banner is not recording proof |

- [FX30 bridge details and historical setup notes](fx30_bridge/README.md)
- [FX30 handover](fx30_bridge/FX30_HANDOVER.md)
- [V4 operation, storage and recovery boundaries](fx30_just_control_v4_local/README.md)
- [Companion V4 wiring](fx30_just_control_v4_local/COMPANION_V4.md)
- [V4 changelog](fx30_just_control_v4_local/CHANGELOG.md)

When component documentation conflicts with a deployed machine, inspect the
current code and active configuration before changing hardware or services.

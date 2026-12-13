# Compatibility register

37 deletions between b2462b8 and ad21fe6. Consumer assignments below come from repository call sites and script contracts. Verify the actual export, hidden actions, triggers, feedback, environment, absolute paths, Terminal permissions, external Kasa, LaunchAgents and installed app before release. A blocked entry returns a diagnostic and exits 1. Historical bypasses cannot be enabled by a mode file.

The seven public commands in test_command_contracts.py accept STUDIO_V4_URL. Direct controls print a terminal JSON receipt and exit 0 on confirmed success, 1 on rejected, incomplete or ambiguous results. STOP accepts --defer-upload, --no-upload and DEFER_UPLOAD. Companion ARM and RECORD launch print STARTING and exit 0 on dispatch only. Read companion-{arm,record}.json under the user's StudioOS State directory for checking, ready, recording or blocked. Never infer readiness from a launcher exit. Use the V4 dashboard after an interrupted worker. Verify any strings parsed by the installed export. Legacy no-camera command and receipt paths are ignored by the production orchestrator. Disabling it blocks new studio operations, preserves controlled STOP, physical reconciliation, writer protection and the direct local V4 route. A matched prior installation is required for rollback.

| Historical path | Consumer, arguments and current behavior |
|---|---|
| `archive_rodecaster_v4_local.command` | Companion, no args. archive via V4. JSON or STARTING contract above. |
| `arm_fx30_studio.command` | Terminal startup, no args. Forward to arm_fx30_studio.sh. Exit reflects launch only. Custom config or skip options blocked. |
| `arm_no_camera_v4_local.command` | Companion, no args. arm --skip-sony via V4. JSON or STARTING contract above. |
| `arm_no_camera_v4_local_launch.command` | Companion, no args. launch arm --skip-sony via V4. JSON or STARTING contract above. |
| `companion_arm_status.py` | Companion --field phase/display. ARM text, exit 0. Expired or lost status loses readiness. |
| `companion_arm_with_fx30.command.pre-fast-arm` | Historical backup. No runtime consumer identified. |
| `companion_arm_with_fx30.command.pre-retry` | Historical backup. No runtime consumer identified. |
| `fx30_bridge/bridge.py.pre-direct-ip` | Historical backup. No runtime consumer identified. |
| `fx30_bridge/companion_camera_status.sh` | Camera feedback. No args or --camera/--field/--url for Python. Text or numeric value, OFFLINE/0 on failure. Display only. |
| `fx30_bridge/companion_record_status.py` | Camera feedback. No args or --camera/--field/--url for Python. Text or numeric value, OFFLINE/0 on failure. Display only. |
| `fx30_bridge/config.json.pre-direct-ip` | Historical backup. No runtime consumer identified. |
| `fx30_bridge/service/watch_v4_completion_email.py` | LaunchAgent polling loop. Retire and verify removal on site. V4 owns notifications. |
| `fx30_bridge/sony-rec.backup-20260826T233327Z` | Historical backup. No runtime consumer identified. |
| `fx30_bridge/sony-rec.mvp-backup-20260827T231849Z` | Historical backup. No runtime consumer identified. |
| `fx30_bridge/sony-rec.pre-direct-ip-20261009` | Historical backup. No runtime consumer identified. |
| `fx30_bridge/sony-rec.pre-mtp-master-20260827T235712Z` | Historical backup. No runtime consumer identified. |
| `fx30_bridge/sony-rec.pre-transfer-mode-20260827T232736Z` | Historical backup. No runtime consumer identified. |
| `fx30_bridge/sony_rec_src/SonyRec.cpp.pre-direct-ip` | Historical backup. No runtime consumer identified. |
| `fx30_bridge/start_fx30_bridge.command` | Terminal startup, no args. Forward to arm_fx30_studio.sh. Exit reflects launch only. Custom config or skip options blocked. |
| `fx30_bridge/start_fx30_bridge_terminal.command` | Terminal startup, no args. Forward to arm_fx30_studio.sh. Exit reflects launch only. Custom config or skip options blocked. |
| `fx30_bridge/studio_launcher.py` | Terminal startup, no args. Forward to arm_fx30_studio.sh. Exit reflects launch only. Custom config or skip options blocked. |
| `fx30_bridge/zowie_guard.py.pre-fast-arm` | Historical backup. No runtime consumer identified. |
| `hard_cancel_post_process.command` | Companion, no args. cancel via V4. JSON or STARTING contract above. |
| `quit_recorders_after_stop_v4_local.command` | Legacy delayed quit, no args. Blocked, use V4 idle guard. |
| `record_no_camera_v4_local_launch.command` | Companion, no args. launch record --skip-sony via V4. JSON or STARTING contract above. |
| `record_obs_rodecaster_v4_local.command` | Legacy independent OBS and CC17 toggle, no args. Blocked, use guarded studio controls. |
| `start_fx30_bridge.command` | Terminal startup, no args. Forward to arm_fx30_studio.sh. Exit reflects launch only. Custom config or skip options blocked. |
| `stop_obs_rodecaster_v4_local.command` | Legacy independent OBS and CC17 toggle, no args. Blocked, use guarded studio controls. |
| `strict_studio_arm_v4_local_no JUSTIN.command` | Legacy ARM without Just In, no args. Blocked, use strict ARM. |
| `strict_studio_record_v4_local_worker.command` | Companion, no args. record via V4. JSON or STARTING contract above. |
| `studio_capacity_status_v4_local.command` | Companion status/open-dashboard. CAPACITY text. Exit 0 only if gate open. |
| `studio_mode_fx30_test.command` | Companion mode switch or status. Strict only, status prints STRICT and exits 0. Test profiles blocked. |
| `studio_mode_ndi_test.command` | Companion mode switch or status. Strict only, status prints STRICT and exits 0. Test profiles blocked. |
| `studio_mode_strict.command` | Companion mode switch or status. Strict only, status prints STRICT and exits 0. Test profiles blocked. |
| `studio_record_mode.command` | Companion mode switch or status. Strict only, status prints STRICT and exits 0. Test profiles blocked. |
| `studio_recording_lock.command` | Legacy lock start/clear/status. Blocked, inspect /studio/state. |
| `zowie_main_stream_status.py.pre-fast-arm` | Historical backup. No runtime consumer identified. |

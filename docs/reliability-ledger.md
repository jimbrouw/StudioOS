# StudioOS offline reliability ledger

Starting SHA `ad21fe618d2061c0a758d9807d70720db0410605` on `audit/phase4-hardening-check`. Clean tree. No subsequent commits. Historical comparison `b2462b8` is not a certified rollback. Work on `codex/studioos-reliability-repair` only. No installation or live access.

The inspected replay ran from a temporary export with disposable HOME, generated media, simulated devices, a private ephemeral loopback port and blocked external connections. Observations on the start revision follow. A successful process exit does not pass a gate.

| Findings | Starting evidence | Required external check |
|---|---|---|
| P0-01/02 | Denied START followed by one STOP send. Restart before send saw alreadyStopped | Physical REC light and timer, real helper |
| P0-03/04 | Simulated OFF during V4 recording despite aborted quit and after one of two cameras failed STOP | All three Sony outcomes and external Kasa paths |
| P0-05/06/07/09 | Deleted a wrong-directory match. Accepted different five-byte cloud content. Three 1 s video / 15 s audio MOVs completed with one WAV. Short write rejected, no partial left | Exact LucidLink identity and durable acknowledgment, independent deletion review |
| P0-07/P1-06 | USB absent, capture and MIDI failed, three channels started and RECORD reported success | Card minutes, USB, wired destinations, four real inputs |
| P0-08 | Queued protection absent in orchestrator, deferred job omitted | STOP then immediate shutdown during transfer |
| P0-10 | Precheck accepts offline, signing after swap | Actual matched rollback and trusted identities |
| P1-01/07 | Status 1.207 s with 1.2 s delay. Captured 16,777,216 stderr bytes | Responsive host p95, max and long export |
| P1-02/03/04/05/08 | 37 deletions, blocking shim, reduced FX page, premature Swift readiness, inconsistent flag, optional duplicate watcher | Export, hidden buttons, plists, installed watchers and provider |

## Focused changes

- P0-05/06/07/09 · f794365 red, 153da75 containment. DeliverySafety 7/9 red then 9/9 green, RetentionTests 3/3. No production durability verifier wired. Tests use a disposable independent byte verifier. A failed sync or incomplete local subset now requires attention even if files were preserved. Old positive copy assertions remain covered with real files.
- P0-03/04 · c974b4d red, 3112e6c camera service. PowerSafety and FX30 suite 78 pass, deployed config skipped. Rebuild Sony helper with this source before staging. A restart while reserved leaves a physical reconciliation interlock.
- P0-01/02/03/04/07, P1-06 · ControlSafety covers both worker orders, 12 process exits before/after intent, send and outcome on START/STOP, real state reopen, write failure, denied execution, command replay, late STOP, USB/capture refusal and blocked OFF. V4 run 231 tests, 228 pass, one physical skip, two known P1 latency/resource failures awaiting package 5. Accepted CC17 is dispatch evidence only. Interrupted or ambiguous actions need a named physical REC/timer confirmation. No exception authorizes unconfirmed power or quit.
- Control changes a5db2a7. P0-08 · Finalization tests before changes exposed lost legacy and missing writers and absent deferred persistence. Four focused passes after changes including late third file, reopen from disk, explicit resume and changed PID. Idle exception approved: keep power and warn if evidence is uncertain. On site verify actual writer closure, timings and uninterrupted delivery.
- P0-08 lifecycle 247b20d. P1-01/07 and vDSP · ControlSafety and Latency. Before: 1.207 s status, 16 MiB stderr, no progress deadline, native mean-square on non-double buffer. After: bounded tails of 65,536 bytes per pipe, no temporary capture files, 52,117,504 bytes peak RSS for the isolated 16 MiB diagnostic test including Python. Local loopback, concurrent ARM, 40 samples per endpoint, milliseconds p95/max. At 1.2 s delay V4 126.35/128.01 and studio 6.33/8.57. At 5 s V4 126.43/136.15 and studio 6.47/10.28. These are responsive-host observations. No speedup claim.
- Status and resources d9fe2ba. P1-08 · Events and EmailNotifier tests. Starting A/B/A after restart sent three messages and one missing stem still triggered mail. Per-job reservation now suppresses duplicates. Timeouts before and after fake acceptance stay unknown across restart. Verify provider lookup and disable external watchers before cutover.
- Notification ownership 40361b9. P1-02/03/04/05 · Contracts originally refused the five fixed-service wrappers without executing them and detected absent recovery UI. All seven commands exercised against a fake endpoint including 20.2 s RECORD, double launch, deferred flags, false HTTP 200 and blocked power. FX30 and dashboard JavaScript syntax pass. Xcode Release built locally. See compatibility.md for all 37 deletions. Rehearse actual Companion feedback, late ARM errors and FX recovery controls on site. No production export inspected.

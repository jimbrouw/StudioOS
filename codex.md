# Working notes

- Sony Contents Transfer can append the source extension to a requested filename
  (`payload.part` became `payload.part.MP4` on the studio FX30). Progress polling,
  inactivity detection and completion verification must agree on that path.
  Keep the SDK boundary regression that appends the extension; a mock that writes
  the requested name verbatim alone does not establish hardware compatibility.
- Approval for per-camera progress includes a conventional progress bar. Avoid
  asking for the same approved behavior again when choosing its UI presentation.
- Keep backup receipts tied to the current take: a failed restart must never
  inherit the previous take's successful file, and device reprobes must preserve
  capture errors. Persist queued state before releasing a job to its worker.

## Reliability regression rules

- Treat accepted requests, terminal device state and durable delivery as distinct evidence. Missing fields, stale snapshots and uncertain writes never grant permission to power off or resubmit a toggle.
- Scope delayed work by take and device. Reopen persisted state in tests before assuming a cancellation, launch, verification or operator confirmation survives restart.
- After changing common contracts, compile and exercise every consumer. Include worker reordering and late completion, plus a real positive control for each rejection gate.

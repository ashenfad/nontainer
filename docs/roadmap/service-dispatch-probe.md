# Service dispatch probe (S2)

[Services roadmap](services.md) · [Private implementation](../../nontainer/apps/_service.py) · [Process tests](../../tests/test_service_dispatch.py)

The experiment runs a mutable dashboard and a frozen provider on the
local process executor. Only the test host installs the object. Run
`pytest tests/test_service_dispatch.py` to reproduce it.

- Capture the caller and exact local routes before dispatch. An authoring
  handler already holds its workspace lock. The host resolves the allowed
  commit once per call, then opens a reader at that commit. A racing owner
  commit changes the next call, even with the owner's lock held.
- Use an isolated tree. A frozen session still exposes private files and
  can call writers. The test host copies one handler from the exact ref
  into an ephemeral store, disables cache and binds a read facade over
  live provider data. The dashboard's test database, headers and body
  stay local. The host must vouch for the facade, data scope and files.
  The runtime cannot infer those from the name `db` or a frozen flag.
- Use a typed host object and raise in the caller's stub. A separate
  status preserves JSON null, empty results and successful `error`
  fields. Only 2xx JSON succeeds. A handler's 404 is a provider failure.
  A missing local name or route fails before resolution. The probe caps
  encoded queries at 8 KiB and responses at 1 MiB. App logs include
  query values and handler output, so the probe discards them and logs
  only caller, source, route, commit, outcome and elapsed time.
- Share an admission limit across callers. Warm worker counts only limit
  idle residency. With one slot occupied, a second request promptly
  raises `RuntimeError`. The deadline starts before admission. The
  provider gets the remaining budget and late results are discarded.
  A blocked worker can be killed. Synchronous host work, including
  storage, reader calls and cleanup, needs its own timeouts. A deadline
  cannot preempt it.
- An interrupt targets one runtime. The test host interrupts both active
  workers and releases the blocked database call. The next request can
  use the slot. Tests check for live child processes and retained snapshot
  objects after success, failure, timeout and cancellation.

S3 still needs per-workspace binding capture, current offer validation
and host authorization at the same commit, a policy for packaging helper
imports, and cancellation wiring. A host could watch the caller's
`Runtime.interrupts` during a call and interrupt that call's reader.
The probe uses an explicit host mapping and a single handler. It does
not establish behavior for arbitrary databases, forks, scheduled work,
published consumers or other executors.

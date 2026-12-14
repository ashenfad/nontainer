# Service dispatch probe (S2)

[Services roadmap](services.md) · [Private implementation](../../nontainer/apps/_service.py) · [Process tests](../../tests/test_service_dispatch.py)

Run `pytest tests/test_service_dispatch.py` to exercise a mutable Dashboard
and two frozen providers on the local process executor. The test host
supplies the bindings and selects the test databases. Dashboard calls
Staffing, which uses its own binding to book a shift in Calendar. Dashboard
has no Calendar binding. Calendar imports a helper from the committed tree.
The write reaches its test database. Removing Calendar from Staffing's
audience blocks the next request.

## Dispatch contract

- Install `services_object` with the caller identity and a binding map or
  a reader that never reacquires the author's workspace lock. The resolver
  checks the immediate caller's visibility and offered route. It holds
  that provider revision and its onward bindings until dispatch closes.
  A concurrent owner commit affects the next resolution.
- The opener supplies a frozen process workspace at the checked session
  and commit. The embedder selects resources for that target in the
  originating environment and scope. The supplied child client must be
  installed unchanged. A frozen handler can still write through its
  host objects. A local database substitution cannot redirect a service.
- The worker stub offers GET, POST, PUT, PATCH and DELETE on exact public
  API paths. Encode writes as JSON. Never forward incoming credentials
  or headers. Bound encoded queries to 8 KiB and each body to 1 MiB.
  Only 2xx JSON succeeds. Separate transport status preserves JSON null,
  empty results and successful payloads containing an `error` field.
  Discard app diagnostics. Log origin, immediate caller, source, route,
  commit, status and elapsed time without query values or bodies.

## Bounds and cancellation

Each top-level service invocation shares one deadline, a total call count
and an active path with its descendants. Defaults are five seconds,
32 calls and four hops. Sibling calls may reuse the same target. Re-entering
a provider already on the path fails even through a different alias.
Every hop takes a shared capacity slot without waiting. Saturated chains
fail promptly. Warm worker counts limit idle residency only.

The host watches the originating runtime's interrupt counter and repeatedly
interrupts active descendants until they unwind. The tests interrupt only
Dashboard while Calendar is blocked in a database callback, check that both
provider runtimes receive cancellation, then release the callback. The
next request succeeds. Tests also check for retained snapshots, workers and
slots after failure, cancellation and a timeout following a successful write.
The caller sees an unknown outcome and the dispatcher never retries the write.

Synchronous host operations still need their own deadlines. Cancellation
takes effect at a worker checkpoint. An unresponsive worker can be killed
by its deadline, but neither mechanism preempts arbitrary host I/O. Test
real Commons resolution, scope isolation and reset separately in integration.

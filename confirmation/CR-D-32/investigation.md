# CR-D-32: investigation record (evidence only)

Source revision: `aea893f0298328321d57015d84717082358c2d2d`. On 2026-12-24 this was also the head of
upstream `main` (`git ls-remote`), so no newer upstream commit exists that could contain a fix.

## Step 1: code audit

All lines are in `src/clients/c/tb_client/context.zig` unless another file is named.

**Two queues and one request in flight.** `tb_client_submit` (`src/clients/c/tb_client_exports.zig:121`)
calls `vtable_submit_fn` (917), which pushes the batch to `submitted` and notifies the library's I/O
thread. `signal_notify_callback` (689) moves batches from `submitted` to `batch_enqueue` (570):

- nothing in flight: the batch is sent now (576-607);
- a request is in flight: the batch is stored in `pending` (615-625, `batch.zig:204-285`).

**Who empties `pending`.** Only two places call `self.pending.pop()` in a loop:

- 813, `client_result_callback`: runs when a reply arrives. After an eviction no reply is processed
  (`src/vsr/client.zig:207`), and the callback asserts that there was no eviction (802).
- 470, `io_thread`: runs after `tb_client_deinit` has stopped the signal.

**What an eviction does.** `vsr.Client.on_eviction` (`src/vsr/client.zig:431`) calls
`client_eviction_callback` (769). It stores the reason (778), cancels the request in flight (786), and
calls `signal_notify_callback` (787), which only looks at `submitted`. `pending` is not touched.

State afterwards: `request_inflight == null` and `pending` not empty. Consequences:

1. Nothing completes the batches in `pending` until `tb_client_deinit`.
2. The next submitted batch reaches `batch_enqueue`. `request_inflight == null` (576), so
   `assert(self.pending.empty())` (577) fails. If a batch is already in `submitted` when the eviction
   arrives, this happens inside the eviction callback.

**Is the assertion live in released libraries?** Yes. `build.zig:89` prefers `ReleaseSafe` for
`-Drelease`, and `src/scripts/release.zig` builds every language client with `-Drelease` (for example
line 560 for Python). `std.debug.assert` panics in `ReleaseSafe`, and the panic calls `abort()`.

**Safeguard that looks like it covers this, but does not.** `batch_send` (636-640) cancels a batch
instead of sending it once the client is evicted. Nothing calls `batch_send` for the queued batches
after an eviction, so the check is never reached for them.

**Reachability.** Ordinary use of the public API:

- The server evicts the least recently active session when a 65th client registers
  (`src/vsr/replica.zig:5771-5787`; `clients_max = 64`, `src/config.zig:228`). Sessions of closed
  clients stay in the table, so clients that come and go are enough.
- The evicted client learns this from the answer to its next request (`replica.zig:6675-6679`) or its
  next ping, sent every 30 s (`replica.zig:6069-6081`, `src/vsr/client.zig:178`).
- The documentation tells applications to share one client between threads or tasks
  (`docs/coding/requests.md:81`, and every client README), and says that additional requests are queued
  (`docs/reference/sessions.md:9`). Two concurrent requests are enough for a non-empty `pending`.
- Limits: if the ping reports the eviction while the client is idle, `pending` is empty and later
  requests fail correctly. If only one request is outstanding, the same holds.
- Other eviction reasons use the same callback. For example, after an upgrade that raises
  `release_client_min`, busy older clients are evicted with `client_release_too_low`
  (`replica.zig:6330-6342`). Not tested.

**Safeguards in callers.** None found. The bindings translate the status of each completed batch and
do not close or replace the client on eviction. They wait without a timeout:
`src/clients/python/src/tigerbeetle/client.py:241` and `:305`, `src/clients/go/tb_client.go:176`,
`src/clients/java/src/main/java/com/tigerbeetle/BlockingRequest.java:136`,
`src/clients/dotnet/TigerBeetle/Request.cs:197`.

**Trigger scenario.** (1) A client registers and makes a request. (2) 64 other clients register.
(3) The first client issues several requests at once: the first is sent, the others are queued.
(4) The server answers the first with an eviction. (5) The application makes another request.

## Step 2: what the developers know

**Stated intent: every outstanding request gets an answer after an eviction.**

- `src/clients/c/tb_client.h:310`: the callback is "invoked every time a `tb_client_submit` completes
  or is canceled".
- Commit `7fc2b414c` (2026-09-03), which introduced the current callback: "With the I/O thread still
  running after eviction, subsequent submissions will surface errors asynchronously on completion".
- PR #3754, matklad, 2026-05-29: "Between eviction and subsequent client-driven deinit, we should
  maintain just enough state to be able to respond with "no" for every incoming request." batiati:
  "Yes, I think that's the way to go."
- PR #3485 review: "Here I documented the current behavior, where inflight/enqueued requests will fail
  with the eviction reason".
- PR #3509: the eviction response "is sent for every in-flight and enqueued packet".
- PR #2484 (2024): "any in-flight (or future) packets fail with `PacketStatus.ClientEvicted`".
- `CHANGELOG.md:323-326` (0.18.0): requests submitted with an evicted client now return "the specific
  eviction reason".

**Tests.** The Rust test `client_evicted` (`src/clients/rust/tests/tests.rs:1264`) and the Java test
`testClientEvicted` (`IntegrationTest.java:910`) submit after an eviction and expect the eviction error.
Both make one request at a time, so `pending` is always empty. No test evicts a client with queued
requests.

**History.** Before `7fc2b414c`, the eviction callback stopped the I/O thread, and `io_thread` then
completed `pending` with the eviction reason. The commit kept the thread running and moved only
`cancel_request_inflight()` into the callback. Tag 0.17.9 has the old callback; 0.18.0, 0.18.1 and
0.18.2 have the new one.

**Comments.** No TODO, FIXME or known-issue note about this in `src/clients/c` or `src/vsr/client.zig`.

## Step 3: prior reports

Searched in `tigerbeetle/tigerbeetle`, all states, on 2026-12-24:

- issues and PRs matching evict, eviction, evicted, ClientEvicted, `client_eviction_callback`,
  `cancel_request_inflight`, `request_inflight`, `packet_enqueue`, "never completes", client hang,
  client stuck, SIGABRT, "reached unreachable code";
- titles of all 20 issues and 54 PRs opened since 2026-08-15, before the regression;
- published security advisories (none), sibling repositories, open PRs, a web search;
- `git log` for the callback and for the assertion; `specular findings lookup` (no records).

Closest results, none of which reports this defect:

| Report | Why it is a different defect |
|---|---|
| Commit `def82a491` (2026-10-06, in 0.18.0): panic on eviction during registration, "introduced by git commit 7fc2b41" | Same originating commit, different state. Nothing can be in `pending` before registration completes. The fix handles a missing `batch_size_limit` and leaves `pending` alone; the target contains it. |
| Commit `181ee99db` (2026-11-25, in 0.18.0): crash when a message arrives after an eviction | Assertion in `vsr.Client.on_messages`, unrelated to queued batches. |
| PR #3373 (closed, 2025): crash when a submit races with an eviction | The submitting thread used the signal object after the I/O thread had destroyed it. PR #3485 removed that code before the regression. |
| PR #3754 (closed, 2026): I/O thread neither joined nor detached after an eviction | Resource leak; its discussion led to `7fc2b414c`. |
| Issue #3944 (closed, 2026): an idle live client is evicted before dead sessions | Server-side choice of session. Shows that evictions of live clients happen in real deployments. |
| Issue #206 (closed, 2022): requests never finish while the cluster is unreachable | No eviction involved; retrying forever is by design. |

**Novelty: NEW.** Not dropped; continue with Phase 2.

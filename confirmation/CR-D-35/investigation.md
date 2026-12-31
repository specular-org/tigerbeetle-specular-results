# CR-D-35 investigation (evidence only)

Source: aea893f0298328321d57015d84717082358c2d2d (0.18.2-2). `src/message_bus.zig` is identical to
upstream `main` on 2026-12-24.

## 1. Code audit

Cited code
- `src/message_bus.zig:330-343` `tick_connect`: calls `connect(replica)` for each replica without a
  connection, then `assert(bus.connections_used >= bus.replicas.len - replica_next)` (line 342).
  For a client `replica_next` is 0 and there is exactly one connection per replica
  (`connections_max = configuration.len`, line 119). So one missing connection fails the assertion.
- `src/message_bus.zig:433-451` `connect`: the comment at 438-439 says that `connect_connection`
  "will return early if a socket file descriptor cannot be obtained", and 441-445 accepts the state
  `.free` with `bus.replicas[replica] == null` afterwards.
- `src/message_bus.zig:505-521` `connect_connection`: "Failure is silent and returns the connection to
  an unused state." If `init_tcp` fails it logs `connect_to_replica: init_tcp error=...` and returns
  before `connections_used += 1` (line 524).

Call chain (client)
- `tb_client_init` starts the IO thread: `src/clients/c/tb_client/context.zig` `io_thread` (451) ->
  `tick` (441, called at 458) -> `vsr/client.zig:265 tick` -> `message_bus.tick_client` (270) ->
  `tick_connect` -> `connect` -> `connect_connection` -> `init_tcp` -> `open_socket_tcp`
  (`src/stdx/io/linux_epoll.zig:458`) -> `socket(2)`.
- It runs every 10 ms (`tick_ms`, `src/config.zig:120`). Whenever a replica has no connection, a new
  socket is needed: at start, after a lost connection, and after every failed attempt while a replica
  is down (backoff 50 ms to 1 s, `src/config.zig:106-107`).
- Other embedders of the same client tick: REPL, benchmark, CDC runner (`src/repl.zig:704`,
  `src/tigerbeetle/benchmark_load.zig:437`, `src/cdc/runner.zig:957`). All language clients load
  libtb_client (for example `src/clients/python/src/tigerbeetle/lib.py:65`).

Errors that reach this path: every error of `socket(2)` or of the socket options
(`src/stdx/posix.zig:419-471`): EMFILE, ENFILE, ENOBUFS, ENOMEM, EACCES, EAFNOSUPPORT...

Reachability: normal operation of a client while the process or system is short of descriptors.
Before a reconnect the client closes its old socket, which frees one descriptor. The bug needs that
descriptor to be taken by another thread before the next tick (at most ~10 ms). A listener with a
backlog does that. A first connect does not have this window.

Safeguards looked for: none. `tb_client_init` reports missing descriptors for epoll, timer and event
fds as `TB_INIT_SYSTEM_RESOURCES`, but the socket is created later on the IO thread. Assertions are
enabled in ReleaseSafe, which is what the published clients use (`src/scripts/release.zig:395-653`).

Trigger scenario: see `repro/test_bugCR-D-35_socket_failure_aborts_client.py`.

## 2. Developer knowledge

- `docs/TIGER_STYLE.md:104`: "Assertions detect programmer errors. Unlike operating errors, which are
  expected and which must be handled, assertion failures are unexpected."
- `docs/coding/requests.md:93`: "Requests do not time out. Clients will continuously retry requests
  until they receive a reply from the cluster."
- `git blame`: the assertion comes from bbfb444d3 (2025-03-11, PR #2811 "bus: idiomatic log message
  fromat"), first released in 0.16.32. The commit message only mentions log messages. PR #2811 has no
  review discussion about it. In 0.16.31 `open_socket(...) catch return` left the connection unused and
  the next tick tried again, with no assertion.
- c7d838853 (2025-10-30, PR #3345 "vsr: log socket creation errors") added the `log.err` to this path
  seven months later. So the path is meant to be survivable. The PR has no discussion.
- `src/message_bus_fuzz.zig:753`: the fuzzer's `open_socket_tcp` never fails, although the fuzzer
  injects accept, connect, recv, send, shutdown and close errors (lines 90-101). No test covers this.
- `src/testing/vortex/faulty_network.zig:298-308` handles a failed `open_socket_tcp` as a normal error.

- Affected releases: `src/message_bus.zig` at each tag contains the assertion in all 60 numbered
  releases from 0.16.32 to 0.18.2, and in none before 0.16.32.

## 3. Prior-report search (2026-12-24)

Searched issues and PRs in every state in tigerbeetle/tigerbeetle, by code symbol (`init_tcp`,
`connections_used`, `tick_connect`, `connect_connection`, `connect_to_replica`, `open_socket`,
`ProcessFdQuotaExceeded`, `SystemFdQuotaExceeded`) and by symptom (too many open files, EMFILE, file
descriptors, ulimit, client crash/panic/abort/SIGABRT/segfault, resource exhaustion, socket creation,
reconnect). Also other GitHub repositories (`tigerbeetle` + the same symptoms), GitHub advisories
(none), discussions (none), the web, the Swival TigerBeetle audit (10 findings, none is this one), the
Specular case studies (no TigerBeetle entry), and `git log` messages and pickaxe on the assertion.

Nearest reports, none of which is this defect:
- #3913 (closed) / PR #3914 (open): `tb_client_init` aborts when `IO.init` fails. Another operation
  (IO setup during init), another cause (`else => unreachable` in `context.zig`), other errors.
- #3020: SIGILL in `tb_client_init`, caused by a client/cluster version mismatch.
- PR #3748: reclaims connections on the accept path. The assertion is quoted in the review, but nobody
  mentions a failed socket.

Novelty: NEW. Not dropped, so it goes to reproduction.

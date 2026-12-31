# CR-D-34 investigation record

Audited commit: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18), which was also upstream
`main` when checked on 2026-12-24. The files under `src/clients` are identical in release 0.18.2.

## Step 1: code audit

Call chain, all reachable from the public API:

- `tb_client_init` is exported by `src/tigerbeetle/libtb_client.zig` and implemented at
  `src/clients/c/tb_client_exports.zig:89-119`. It calls `Context.init` at line 110 and converts
  any error to a `TB_INIT_STATUS` with `init_error_to_status` (lines 78-87).
- `Context.init`, `src/clients/c/tb_client/context.zig`:
  - 388 `try context.signal.init(...)`. `Signal.init` ends with `self.wait()` (`signal.zig:40`), so
    the signal is listening (`event_state = waiting`, `listening = true`) when it returns.
  - 389 `errdefer context.signal.deinit();`
  - 392 `client.register(...)`. This only queues the register message: connections are opened in
    `tick`, on the IO thread, so no socket exists yet.
  - 395-412 `std.Thread.spawn(...) catch`. The switch maps `SystemResources`,
    `ThreadQuotaExceeded` and `LockedMemoryLimitExceeded` to `error.SystemResources`.
- Zig's pthread implementation maps `pthread_create` `EAGAIN` to `error.SystemResources`
  (`lib/std/Thread.zig:777` in Zig 0.16.0).
- `Signal.deinit`, `src/clients/c/tb_client/signal.zig:43-49`, asserts
  `self.status() == .shutdown_completed` (line 45). That state is reached only by `stop()` followed
  by running the IO loop until `on_event` executes (lines 51-59, 130-144). Nothing on the failure
  path does either.

Reachability: any call to `tb_client_init` made while the process, user or container is at its
thread limit. No caller-side check exists, and the library cannot be told not to start the thread.

Safeguards looked for: none found. Assertions are active in shipped builds: the client libraries are
published as `ReleaseSafe` (`-Drelease`, `build.zig:89`), and the published 0.18.2 package aborts.

Callers with handling for this status that never runs: `src/clients/python/src/tigerbeetle/client.py:151-152`,
`src/clients/go/tb_client.go:101-102`, `src/clients/node/node.zig:208-210`,
`src/clients/java/src/main/java/com/tigerbeetle/InitializationException.java:30-31`.

## Step 2: developer knowledge

- Intent: the `catch` at `context.zig:399-412` exists only to turn this failure into an error, and
  the status is part of the public header (`src/clients/c/tb_client.h:280`).
- `Signal` documentation states the violated precondition: "No pending listening events. It is safe
  to call `deinit()`." (`signal.zig:70`).
- History: the `errdefer` dates from 347238326 (2024-03-14). The assertion came with 66371b5fd
  (2025-01-10, PR #2611, merged 2025-01-14), which replaced the socket-based signal. Before it,
  `Signal.deinit` only closed its sockets, so the `errdefer` was correct.
- No TODO, FIXME or known-issue comment in `context.zig`, `signal.zig` or `tb_client_exports.zig`.
- Tests: no test makes thread creation fail. The init-failure tests in the language clients cover
  invalid addresses.

## Step 3: prior reports

Searched the upstream tracker (issues and PRs in every state) with 22 queries covering the function
names, the status and error names, `errdefer`, thread limits, `ulimit`, cgroup pids and the symptom;
commit messages; the review threads of PRs 2611, 2664, 2689, 2742, 2923, 3373, 3485, 3509, 3518,
3734, 3754 and 3914; the Go, Node, Java and .NET repositories; and the changelog. The project's Slack
is not searchable from here.

- Issue #3913 (closed 2026-11-30, "Closed as fixed"): the Go client aborts instead of returning
  `ErrSystemResources` when io_uring setup fails. Same operation and same wrong outcome through
  another path, the `else => unreachable` in the `IO.init` error switch (`context.zig:311-315`). It
  was closed because Linux clients moved to epoll in 0.18.0.
- PR #3914 (open, unmerged): makes that switch exhaustive. It does not touch the signal cleanup.
- Nothing found that reports the thread-start path.

Classification: PARTIALLY KNOWN, not dropped.

## Phase 2 result

Level 0 (public API, operating-system limit imposed from outside) reproduced it, so no escalation was
needed. See `repro-run.log`, and `logs/` for one log per process.

| Batch | Build | Result |
|---|---|---|
| pids cgroup limit of 8, C application | affected, `-Drelease` | 20/20 aborted |
| `ulimit -u 1`, C application | affected, `-Drelease` | 20/20 aborted |
| `ulimit -u 1`, Python | published 0.18.2 | 20/20 aborted |
| no limit, C application (control) | affected, `-Drelease` | 0/20 aborted, 20 returned 0 |
| no limit, Python (control) | published 0.18.2 | 0/20 aborted |
| `ulimit -n 5`, C application (control) | affected, `-Drelease` | 0/20 aborted, 20 returned 5 |
| pids cgroup limit of 8, C application | with the fix | 0/20 aborted, 20 returned 5, 20 retries succeeded |
| `ulimit -u 1`, C application | with the fix | 0/20 aborted, 20 returned 5 |

The debug build's stack trace names `signal.zig:45`, `context.zig:389` and
`tb_client_exports.zig:110`, which is the reported path.

Published Python packages under `ulimit -u 1`, one run each: 0.16.21 raised
`InitError(SYSTEM_RESOURCES)`; 0.16.23, 0.16.26, 0.17.0, 0.17.9 and 0.18.0 aborted. There is no
0.16.22 tag or package.

Fix (`fix.patch`): stop the signal and run the IO loop until its shutdown completes before
`deinit`. Tested in Debug and ReleaseSafe on Linux x86_64. A trace shows the failed init closing the
three descriptors it opened, and the 6 upstream unit tests selected by `signal`, `Locker` and
`u128 consistency` pass. Not tested on macOS or Windows.

## Build notes

Built from `git archive` copies under `/mnt/run/tmp/crd34`, so the shared worktree was not modified.
`build.zig` runs `git tag`, so exported copies need `GIT_DIR=/mnt/run/tigerbeetle/.git`.

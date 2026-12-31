# Investigation: client creation aborts on unhandled IO setup errors (macOS, Windows)

Status: DROPPED (code-review × known, cite: https://github.com/tigerbeetle/tigerbeetle/pull/3914)

Source revision: aea893f0298328321d57015d84717082358c2d2d (0.18.2-2). Upstream state checked 2026-12-24.

## Step 1: code audit

- Call chain: `tb_client_init` (src/clients/c/tb_client.h:324) -> `init` (src/clients/c/tb_client_exports.zig:89)
  -> `tb.Context.init` (src/clients/c/tb_client_exports.zig:110) -> `IO.init(32, 0, null)`
  (src/clients/c/tb_client/context.zig:307). Every client creation takes this path.
- The error `switch` (src/clients/c/tb_client/context.zig:311-315) maps `ProcessFdQuotaExceeded` and `Unexpected`;
  line 314 is `else => unreachable`.
- macOS: `posix.kqueue()` (src/stdx/io/darwin.zig:49) returns `SystemFdQuotaExceeded` on ENFILE (src/stdx/posix.zig:1079).
- Windows: `WSAStartup` (src/stdx/io/windows.zig:50) returns `SystemNotAvailable`, `VersionNotSupported` or
  `BlockingOperationInProgress` (src/stdx/windows.zig:367-369).
- Linux clients use epoll (build.zig:251); that `init` returns only the two mapped errors.
- Safeguards: none found between `IO.init` and the `switch`. The C API has a status for this case,
  `TB_INIT_SYSTEM_RESOURCES` (src/clients/c/tb_client.h:280), but the process aborts before returning it.
- Trigger: create a client on macOS while the system-wide file table is full, or on Windows while Winsock reports
  one of the three conditions above. Not triggered at runtime here.

## Step 2: developer knowledge

- Issue #3913 (2026-08-14; closed 2026-11-30 as completed): the Go client aborts on an IO setup failure instead of
  returning the documented error. Closed because Linux clients moved to epoll in 0.18.0.
- PR #3914 (2026-08-15; open, not merged, no reviews): "handle all IO.init errors instead of aborting on unreachable".
  Its body names this file and this `else => unreachable` as the root cause, and lists `SystemFdQuotaExceeded`
  ("system-wide fd limit"). Its current diff (head d8ff5b88, 2026-12-09) also maps the three Windows errors.
- The PR's base (3f5893b29, 2026-12-08) already used epoll for Linux clients, and linux_epoll.zig has not changed since.
  So the current diff changes behaviour only on macOS and Windows.
- Upstream main still has the same `switch`. PR #3509 (closed, unmerged) shows it only as diff context.
- No comment, document or test found that accepts the abort. Local history has no other fix.
- Searches: 18 GitHub issue/PR queries (error names, API names, kqueue, WSAStartup, winsock, ENFILE, client crash on
  macOS/Windows) and git log. Only #3913 and #3914 report this defect.

## Step 3: novelty

KNOWN, unfixed. PR #3914 reports the same root cause at the same lines, and its mapping covers every error this
finding relies on. PARTIALLY KNOWN was considered because the PR text discusses only Linux; rejected because the diff
itself handles the macOS and Windows errors, leaving no part of the finding unreported.

### Coverage check (type-check only, nothing executed)

The PR's mapping has no `else`, so it compiles only if it covers every error `IO.init` can return on that target.

| Target | Errors `IO.init` can return (compiler output) | PR #3914 mapping | Negative control |
|---|---|---|---|
| aarch64-macos | ProcessFdQuotaExceeded SystemFdQuotaExceeded Unexpected | compiles | without SystemFdQuotaExceeded: "unhandled error value" |
| x86_64-windows | SystemNotAvailable VersionNotSupported BlockingOperationInProgress ProcessFdQuotaExceeded Unexpected | compiles | without SystemNotAvailable: "unhandled error value" |
| x86_64-linux (epoll) | ProcessFdQuotaExceeded Unexpected | compiles | not run |

Rerun one case: `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-45/coverage-check/one.sh pr3914 aarch64-macos`; logs and exit codes are in `coverage-check/out/`.

## Phase 2

Not run: the skill drops a code-review finding that is KNOWN before reproduction. No `repro/` test and no `issue.json`.
Upstream copies: `upstream/issue-3913.json`, `upstream/issue-3913-comments.json`, `upstream/pr-3914.json`, `upstream/pr-3914.diff`.

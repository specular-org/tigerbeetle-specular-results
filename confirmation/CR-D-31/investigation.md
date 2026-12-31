# Investigation: a file that fills the read buffer at the binary path aborts the replica

Evidence only. Source revision `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18).
`src/multiversion.zig` is byte-identical in the official release 0.18.2 (`45b27bac`) and in upstream
`main` on 2026-12-24.

## Step 1: Code audit

### The reader

- `MultiversionOS.init` allocates a fixed `source_buffer` (`src/multiversion.zig:725-742`).
- Its size comes from `src/config.zig:141` (64 MiB) and `src/constants.zig:93-105`:

  | Reader | Buffer |
  |---|---|
  | replica, Linux or Windows, `ReleaseSafe` (production) | 64 MiB |
  | replica, Linux or Windows, any other mode | 128 MiB |
  | replica, macOS | twice the above |
  | `tigerbeetle multiversion <path>`, `version --verbose` (`.detect`) | 256 MiB |

- `binary_read_callback` (`:1106-1145`) adds `bytes_read` to `source_offset`, and accepts a full
  buffer: `assert(source_offset <= source_buffer.len)` (`:1130`), then the comment and
  `maybe(source_offset == source_buffer.len)` (`:1131-1132`).
- The end of the file is only detected by one more read that returns 0 (`:1134`). After any other
  read the callback calls `binary_read()` (`:1143`).
- `binary_read` asserts `source_offset < source_buffer.len` (`:1093`). With a full buffer this fails.
  The callback has the same assertion (`:1114`), which would fail next.
- So every file of at least the size of the buffer fails the assertion. This is before
  `target_update` (`:1138`) looks at the contents, so it does not matter whether the file is valid.
- Assertions are enabled in production builds. The panic ends the process with SIGABRT.

### Call chains from public entry points

1. Startup: `command_start` (`src/tigerbeetle/main.zig:399-411`) -> `open_sync` (`:916`) ->
   `binary_statx` -> `binary_open` -> `binary_read`.
2. Running replica: `timeout_start` (`main.zig:485`) -> `tick` (`:952`) -> `on_timeout` (`:969`) ->
   `binary_statx`, every `multiversion_poll_interval` = 1000 ms (`src/config.zig:142`). If the
   `statx` result changed (`:1022-1037`) -> `binary_open` -> `binary_read`.
3. Command line: `print_information` (`:2133-2160`) -> `open_sync`.

### Reachability

- Path 2 is the documented upgrade procedure: `docs/operating/upgrading.md`, "Upgrading binary-based
  installations", replaces the file at the path of the running binary with `mv`.
- Conditions of the replica: Linux for path 2, a release other than 0.0.1 (a plain `zig build` is
  65535.0.0), no `--aof-recovery`, no `--addresses=0`, and for path 2 no `--development`.
- Condition of the file: executable by its owner (`:1015`), and at least as large as the buffer.

### Safeguards

- The execute-bit check rejects files such as data files or logs with the usual mode.
- There is no check of the size, although `timeout_statx` has it.
- `handle_error` (`:1267`) logs the problem and leaves the running releases as they are. The caller
  ignores the error of `open_sync` on purpose (`main.zig:407-411`). The assertion fires before
  either is reached.
- The build asserts that a multiversion binary is at most as large as the buffer
  (`src/build_multiversion.zig:103-108`, `<=`). This keeps official production builds below the
  limit. The limit is inclusive there and exclusive in the reader.
- Nothing in the process recovers from the panic.

### Trigger scenario

1. A production replica runs from `/usr/local/bin/tigerbeetle` and serves clients.
2. Somebody replaces that file with an executable file of 64 MiB or more, for example with a debug
   build of that size, or with the wrong file.
3. Within about a second the replica sees the change, reads 64 MiB, and aborts.

### Sizes of the official Linux x86_64 downloads

Read from the zip directories of the 100 newest releases (`search/official_sizes.tsv`):

- Production builds: 18.5 MiB for 0.18.2, at most 20.25 MiB. An upgrade to an official production
  build does not reach the limit.
- Debug builds: 60.16 MiB for 0.18.2, 94% of the buffer of a production replica (56.10 MiB for
  0.17.9, 58.41 MiB for 0.18.0, 60.06 MiB for 0.18.1).
- Debug builds of the 22 listed releases from 0.16.8 to 0.16.32 were 105.5 to 126.1 MiB. All of these
  releases have the assertion.

## Step 2: Developer knowledge

### History of the lines

- `6b3e84873` (2024-10-02, "Read the entire binary") first compared the offset with the size from
  `statx`. A file larger than the buffer led to an empty read and `error.FileModifiedDuringRead`.
- `38efe9401` (2024-10-02, "Read until zero-read, don't use statx()") removed that size and added
  `assert(source_offset < source_buffer.len)` to `binary_read`. First release with it: 0.16.8
  (0.16.5 to 0.16.7 do not have it).
- `2805a010e` (2025-02-20, "add/tidy asserts") added the same assertion to the callback.
- `837d7db65` (2024-10-03): "We weren't actually asserting this properly, and our debug build blew
  past the limit in the latest release!" This is the check of the build, not of the reader.

### Review of PR #2369, which contains both commits

- <https://github.com/tigerbeetle/tigerbeetle/pull/2369#discussion_r1785194070>, on the first
  version: "assert source_offset < self.source_buffer.len".
- <https://github.com/tigerbeetle/tigerbeetle/pull/2369#discussion_r1786026680>, on commit
  `4c98190419`: "Hm, so what happens here if we read a binary that's larger than our buffer? It seems
  that: we'll read right to the end of the buffer; and then we'll do another `read` syscall
  passing-in an empty slice; and that'll return 0 bytes read [...] So we have to deal with truncated
  binaries anyway, and we do, by verifying checksum [...] So I'd say the logic here is correct", and
  the proposal of the comment and the `maybe` that are now at `:1131-1132`.
- `4c98190419` already had the assertion (line 914 of `src/multiversioning.zig` there), so the empty
  read of this reasoning could not happen. Nobody pointed this out.
- <https://github.com/tigerbeetle/tigerbeetle/pull/2369#issuecomment-2389754012>, about a binary that
  is too large for a running replica: it "can't read it (too big), so it assumes it is invalid and
  won't auto upgrade". This describes 0.16.4, which does not have the assertion.

### Error policy

`docs/TIGER_STYLE.md:104`: "Assertions detect programmer errors. Unlike operating errors, which are
expected and which must be handled, assertion failures are unexpected."

### Tests

No unit or integration test, and no Vortex scenario, uses an oversized file. The unit tests of
`multiversion.zig` cover release parsing, `advertisable` and `parse_elf`, not the reader.

## Step 3: Known status

Searches on 2026-12-24, issues and pull requests in every state (`search/`):

- Names: `binary_read`, `binary_read_callback`, `source_buffer`, `source_offset`,
  `multiversion_binary_size_max`, `multiversion_binary_platform_size_max`.
- Symptoms: `multiversion` alone and with crash, panic, assert, size, buffer, truncated;
  `multiversioning read`; `binary larger upgrade`; `upgrade debug binary`; `"reached unreachable"
  binary`.
- The discussions of 22 pull requests that concern multiversion binaries (`search/prs/`).
- Open pull requests that touch `multiversion` files: none. Published security advisories: none.
- Commits to `src/multiversion.zig` on upstream `main`: no change since the target revision.

Nothing reports the abort. The nearest discussions:

- PR #2369: considers the same input, but concludes that the file is rejected. It is not a report of
  a defect. The same review introduced the assertion.
- PR #2375 (closed, not merged): proposes a larger limit for debug builds. It does not mention what a
  replica does with a file over the limit.

Novelty: **NEW**.

Limits of the search: public tracker, git history and source only. GitHub's issue search does not
cover every inline review comment, which is why the 22 discussions were read separately.

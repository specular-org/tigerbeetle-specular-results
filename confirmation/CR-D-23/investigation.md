# Investigation: unaligned partial read aborts the replica (src/storage.zig:237)

Status: DROPPED (code-review × known, cite: https://github.com/tigerbeetle/tigerbeetle/issues/3987)

Source: code review (no counterexample, scenario or invariant attached).
Checkout: `aea893f0298328321d57015d84717082358c2d2d`, unmodified. Upstream `main` was at the same commit on 2026-12-24.

## Step 1: code audit

Cited code
- `src/storage.zig:237`: `start_read` asserts `read.offset % constants.sector_size == 0` on every call, including continuations.
- `src/storage.zig:243`: only afterwards does it add the bytes read, so an unaligned count passes once and fails on the next call.
- `src/storage.zig:408`: `start_write` has the same assertion; `on_write` calls it again at `:478` after `:464` advances the offset.

Call chain for the read
1. `tigerbeetle start` opens the file through `Storage.init` (`src/tigerbeetle/main.zig:169`) with `size_min = data_file_size_min`.
2. `open_data_file` panics only if the file is smaller than that minimum (`src/stdx/io/linux.zig:1663-1664`). A file cut near its end is larger, so it is accepted.
3. The grid reads a whole block-sized buffer (`src/vsr/grid.zig:1348`).
4. The kernel returns the bytes up to the end of the file, for example 3584. `on_read` calls `start_read(read, 3584)`; `:237` passes and `:243` leaves the offset unaligned.
5. The next read is at the end of the file and returns 0. `on_read` zeroes the rest and calls `start_read` again (`:363-365`). `:237` fails and the process aborts.

Reachability: reachable from the normal start command once the data file ends at an offset that is not a multiple of 4096.

Safeguards: the block checksum check (`src/vsr/grid.zig:1387`) and repair from peers would handle the zeroed block, but the abort comes first. Assertions stay enabled in the default ReleaseSafe build (`build.zig:89`).

Write path: no trigger found. Not investigated further, because the upstream report already says the same.

## Existing logs from the earlier code analysis (read here, not rerun)

Files: `/mnt/run/tmp/ca/work_i1/e2e/run3987.out`, `/mnt/run/tmp/ca/work_i1/e2e/run3987/`, `/mnt/run/tmp/ca/rerun/bin/d23_*`, `/mnt/run/tmp/ca/rerun/bin_d23.log`.

| Bytes cut | Unmodified build | Build without `:237` |
|---|---|---|
| 512 | 6 of 6 starts aborted (2 batches of 3) | 0 of 2 |
| 4340 | 1 of 8 first starts aborted; 0 of 2 restarts after that abort | 0 of 2 |
| 4096 (control) | 0 of 2 | 0 of 2 |
| 0 (control) | 0 of 2 | 0 of 2 |

- The finding's "6 of 6" claim for 512 bytes is supported.
- "Every start" does not hold for 4340 bytes. Three of those eight starts were watched for less than 20 s after listening, because a 90 s limit ran out.
- Likely reason (inference): block 43 lies past the end of the file, reads as zeros and is repaired; that write extends the file again. If it lands before block 42 is read, block 42 no longer comes back short. The file had grown back to full size in 5 of the 6 clusters where the size was recorded.
- The logs have no stack trace. The link to `:237` rests on the build without that assertion never aborting.

## Step 2: developer knowledge

Issue tracker: https://github.com/tigerbeetle/tigerbeetle/issues/3987, "storage: unaligned partial read continuation aborts in start_read (regression from 1f3a22d00a + 69d75a8d2)". Open, filed 2026-12-22 by `perfloop-agent`, no comments, no linked pull request, no maintainer reply. Saved in `evidence/upstream-issue-3987.json`.

History
- `6bbf85d2a` (#1207, 2023-09-28) stopped panicking on reads past the end of the file: "Instead, just return the bytes (as many as we found, possibly none) to the caller. The caller will test the checksum and decide what to do from there."
- `1f3a22d00` (#1228, 2023-10-17) added both assertions. It also removed `assert_alignment`, whose comment said: "We check this only at the start of a read or write because the physical sector size may be less than our logical sector size so that partial IOs then leave us no longer aligned." The pull request says it merged "divergent assertions between the real storage and the testing storage".
- `69d75a8d2` (#1439, 2024-01-18) sent the end-of-file case back through `start_read`, "to have 'a single return' from the async loop".

Comments: `:41-62` describes unaligned partial reads as expected; `:354-362` lists a truncated file as an expected cause of a read past the end. Nothing found says that aborting here is intended.

Docs: `docs/concepts/safety.md:76`: "TigerBeetle assumes that its disk _will_ fail".

Tests: the storage fuzzer's mock IO always returns the full length (`src/stdx/io/io_testing.zig:194-196`), so no existing test covers short reads.

## Step 3: known status

| Claim in the finding | In issue #3987 |
|---|---|
| Continuation asserts alignment before advancing the offset | Yes, same lines and explanation |
| Trigger: byte count not a multiple of 4096, such as a file cut at an unaligned length | Yes, same trigger |
| `Read.target()` is written for such reads | Yes |
| Replica aborts after restart with 512 bytes cut | Yes, `delta=512`. It does not say whether later starts abort too |
| Removing the assertion lets the replica run | Yes |
| Same assertion on the write path, no known trigger | Yes |

The one detail it lacks, repeated aborts on later starts, is the same outcome from the same trigger, so it is not a new part of the defect.

Search coverage: issues and pull requests in every state for `start_read`, `unaligned read storage`, `partial read`, `short read`, `truncated data file`, `storage.zig 237`, `sector_size == 0`, `3987`, `EIO read storage assert`. #3987 is the only report of this mechanism. #3808 matched `start_read` only through an unrelated stack trace. All 19 open pull requests were checked and none changes `src/storage.zig`, `src/storage_fuzz.zig`, `src/io/` or `src/stdx/io/` (where the IO code lives now). No published security advisory was listed.

Classification: KNOWN, unfixed. Code review × KNOWN means drop before Phase 2, so no `repro/` test was written or run.

## Separate observation, outside this finding

`:241` asserts `bytes <= read.target().len`. After a latent sector error, `target_max` is reduced (`:303`). If the same read then reaches the end of the file with more than `target_max` bytes left, `:365` passes the whole remainder and `:241` would fail. Removing `:237` does not change that. Basis: reading the code plus an arithmetic model (`evidence/model_start_read.py`, output in `evidence/model_start_read.out`). It was not run against TigerBeetle. A short tracker search (`target_max`, `latent sector error`, `EIO read storage assert`, `read_sectors panic`) found no report of it.

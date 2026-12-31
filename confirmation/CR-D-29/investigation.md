# Investigation: `aof merge` and a damaged `size` field

Revision: aea893f0298328321d57015d84717082358c2d2d (0.18.2). `src/aof.zig` on upstream `main` was
identical on 2026-12-24 (last change 5079b6464, 2026-12-01).

## Code

- `AOFEntry` is a 16-byte magic number followed by the prepare. `size_disk()` is 16 + `header.size`, read
  from disk (src/aof.zig:51-53). `size` is at header offset 96, so at entry offset 112
  (src/vsr/message_header.zig:688-695).
- `Iterator.next` reads at most 1 MiB + 16 bytes and compares that with `size_disk()` first
  (src/aof.zig:531-535, `AOFShortRead`). The magic number (:537) and the header checksum (:542), which
  covers `size`, are checked later.
- `merge` calls `skip` and continues after a bad magic number or checksum (:668-687). After
  `AOFShortRead` it prints "Skipping truncated entry at EOF." and leaves the loop for this file (:689-695).
- A size above 1 MiB is always a short read, wherever the entry is. A smaller wrong size is one only if
  fewer bytes than that are left.

## Call chain and reachability

- `aof merge` -> `main` (:1196-1203) -> `merge` (:609) -> `next`.
- Damage without a disk fault: the server appends with `write` (:172-189), which can end in a partial write
  plus an error when the volume is full. The replica then panics (src/vsr/replica.zig:5475). On restart
  `aof_blocking_open` seeks to the end of the file (src/stdx/io/common.zig:261) and keeps the partial
  entry. Later entries follow it directly. If the cut is in front of offset 112, the reader takes `size`
  from the bytes of the following entry.
- Damage by a disk fault: any change of the upper bits of `size`.

## Safeguards looked at

- WAL replay after the restart appends the cut op again, so the file holds every op intact. It does not
  repair the file, and the reader never gets there.
- Another input AOF that has the later entries hides the loss (tested: 328 of 328 ops).
- Replicas write identical AOFs, so equal volumes are cut at the same byte (tested: all three).
- `aof debug` and `aof recover` stop with an error on such a file. Only `merge` continues.

## Developer evidence

- src/aof.zig:34-35: "In case of extreme corruption, start each entry with a fixed random integer, to allow
  skipping over corrupted entries."
- src/aof.zig:658-661: "We might have a file that has a broken chain, but still contains valid data that can
  be used for recovery with other files."
- `aof` help: merge is for "extracting entries from each one that pass validation"; "Make sure to run merge
  with at least half of the replicas' AOFs, otherwise entries might be lost."
- PR 355, discussion_r1158279208: the subcommand "can take in multiple potentially corrupted and/or
  incomplete AOFs and output a single one with a consistent hash chain".
- Commit 500390736 (2026-11-26), about a damaged magic number: "This is quite an edge case but can happen
  under our failure model." and "recovery missed the valid entry". Fixed in 4f12e3582.
- The short-read branch is from 002f5426f (2023-04-17), "Check readAll() return, don't read uninitialized
  memory". Nothing there mentions a damaged size in the middle of a file.
- No test covers it. `test "aof merge" {}` is empty, and the simulator's AOF has no write faults
  (src/stdx/io/io_testing.zig:318).

## Prior reports

Searched on 2026-12-24: GitHub issues and pull requests in every state for "aof" (129 hits, newest 100
titles read) and for "aof merge", "AOFShortRead", "aof truncated", "aof corrupt", "aof torn", "append-only
file"; the 19 open pull requests; commit search for "aof" (88 hits, newest 60 read); history and blame of
the cited lines; the changelog; two web searches; the public list of case studies (no TigerBeetle entry).

- Nothing reports this defect.
- Closest: 500390736 / 4f12e3582 (`skip` missed a marker that straddles two reads). Different field and
  cause, already fixed, and present in the tested revision.
- Issue 2844 is about recovery of a large AOF over the network. Unrelated.

Novelty: NEW.

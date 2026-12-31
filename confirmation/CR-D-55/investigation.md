# CR-D-55: investigation and evidence record

Finding: on Windows, a data-file read that hits a bad sector panics the replica instead of being repaired.
Source: Code Review. Commit: `aea893f0298328321d57015d84717082358c2d2d` (upstream `main` on 2026-12-24).
Paths below are relative to the source root unless they start with `confirmation/` or `repro/` (output root).

## 1. Is the claim about the code right?

Yes, checked line by line.

- `src/stdx/io/windows.zig:924-933`: `do_file_io` turns `GetLastError()` into a Zig error. It handles
  `IO_PENDING`, `INVALID_USER_BUFFER`, `NOT_ENOUGH_MEMORY`, `NOT_ENOUGH_QUOTA`, `OPERATION_ABORTED` and
  `HANDLE_EOF`. Everything else goes to `unexpectedError(err)` at line 932, which returns `error.Unexpected`.
- `src/stdx/io/windows.zig:936-946`: `ReadError` declares `InputOutput`, but no read on Windows ever returns it.
- `src/storage.zig:278-334`: `error.InputOutput` is the only error treated as a latent sector error (split the
  read, zero the one bad sector, let the checksum fail, repair from another replica).
- `src/storage.zig:336-351`: `error.Unexpected` logs "impossible read" and calls `@panic("impossible read")`.
- `src/stdx/io/linux.zig:625` and `src/stdx/io/darwin.zig:634` map `EIO` to `error.InputOutput`.

Both ways a Windows read can fail end in the same switch: `ReadFile` failing at once (line 916), and a
pending read that later completes with an error, picked up by `GetOverlappedResult` (line 893).
Checked with a small Win32 program (`tools/ovlprobe.c`, `logs/ovlprobe.log`):

| Request completed with | `GetLastError()` after `GetOverlappedResult` |
|---|---|
| `STATUS_DEVICE_DATA_ERROR` | 23 (`ERROR_CRC`) |
| `STATUS_NONEXISTENT_SECTOR` | 27 (`ERROR_SECTOR_NOT_FOUND`) |
| `STATUS_IO_DEVICE_ERROR` | 1117 (`ERROR_IO_DEVICE`) |

What Windows returns for a bad sector:
- Microsoft's disk class driver sample maps a SCSI medium error ("bad block") to `STATUS_DEVICE_DATA_ERROR`
  (`refs/classpnp_class.c:4965-4973`).
- That status is Win32 error 23 (`refs/wine_error.h:521`, `refs/ntstatus_doc.md`).
- SQL Server also reads its files with `ReadFile` (`refs/sql823.html`). A user's log excerpt of such a failure reads
  "error: 23(Data error (cyclic redundancy check).)" (`refs/tc.html`).

## 2. Developer intent

- `docs/concepts/safety.md:80-81`: "In case of a latent sector error, the error is detected and repaired without
  any operator involvement." No platform exception.
- `docs/ARCHITECTURE.md:88-90`: durability and availability "even in the presence of latent sector errors".
- `src/vsr/grid_scrubber.zig:7-12`: the background scrubber exists to find latent sector errors early.
- `src/storage.zig:279-280`: the repair path is meant for "an internal CRC or hardware failure".
- History: repair path from `fcdde8820` (2021-04-08). The Windows mapping came later, in `05c6910be0`
  (2024-05-10, async file IO on Windows), without an equivalent for device errors. Review comments on PR #1133
  and PR #2630 do not discuss it. No TODO or FIXME marks it as known.
- Tests: `io_testing.zig:191` and `storage_fuzz.zig` inject `error.InputOutput` above the platform layer, so no
  test exercises the Windows mapping.

Limit on severity: Windows is not a supported production platform (`docs/internals/HACKING.md:5-6`; CHANGELOG
entry for #2630). Windows binaries are released (`docs/operating/installing.md:36-48`), and crashes of Windows
replicas have been fixed as bugs (`CHANGELOG.md:209-211`).

## 3. Prior reports

No report of this defect found. Searched: about 27 GitHub issue and PR queries in all states, open PR list, git
log, pickaxe and blame, two web searches. Details: `logs/prior-report-search.txt`.
Closest, all different: #473 (Windows *write* failing because the disk was full), #3987 (assertion on an unaligned
partial read), #1133 and #2630 (introduced the code). Private channels such as Slack were not searched.

## 4. Reachability checklist

| Question | Answer |
|---|---|
| 1. Did Level 0/1 alone trigger it? | Yes, Level 0: released commands only (`format`, `start`, `repl`, `benchmark`), no source change, no added timing, no edited replica state. The fault is one unreadable sector under the file. |
| 2. If not, which real API sequence creates the state? | Not applicable. |
| 3. Which real consumer sees a wrong result? | WAL recovery `src/vsr/journal.zig:1124` and `:1004`, superblock `src/vsr/superblock.zig:1246`, block reads `src/vsr/grid.zig:1348` (used by lookups and by the scrubber, `src/vsr/grid_scrubber.zig:309`). The process exits. With one other replica down, client requests get no reply. |
| 4. Permanent, or resolved later? | Not masked. The sector is never rewritten, so the replica dies each time it reads it. |

## 5. Escalation

Only Level 0 was needed. Levels 1 to 3 were not used.

## 6. Test rig

- Unmodified `tigerbeetle.exe` from this commit under WineHQ Wine 12.0-rc3. The build options set the release to
  0.0.1, the minimum, because the self-upgrade code does not work under Wine.
- The data files sit on an unprivileged FUSE filesystem (`tools/badsector_fs.c`) that fails reads of one 4 KiB
  sector and heals it when it is overwritten, as a drive does when it remaps a sector. The old content is
  destroyed, so only a repair from replica 0 can bring it back.
- 3 replicas: 1 is stopped, 0 is healthy, 2 has the bad sector.
- Controls: the same Windows cluster without the bad sector, and the Linux binary on byte-identical data files.

Two things differ from a real Windows machine:
1. Wine turns a Linux `EIO` into `STATUS_DEVICE_NOT_READY` (error 21). Most arms use a Wine copy with one constant
   changed so that it reports `STATUS_DEVICE_DATA_ERROR` (error 23), as Windows does. The arm
   `restart/windows-stock-wine` uses Wine as shipped and dies too, so the result does not depend on the change.
2. Wine reports the failure directly from `ReadFile`. Real Windows normally completes such a read later. Both
   paths reach the same switch (section 1), but only the direct one was run end to end.

Wine lacks the `\Device\CNG` random device, so a 40-line driver (`tools/cngshim.c`) supplies it. It takes no part
in file IO. Nothing was run on real Windows or on a physically failing disk.

## 7. Scenarios and results

Command (about 45 s with the cached builds, about 4 min from an empty work directory):

```
python3 repro/test_bugCR-D-55_windows_bad_sector.py
```

Run in full on two data sets, each with its own builds, Wine installation and data files. Both gave the same counts:

| Arm | Bad sector | Windows | Linux, same data files | Windows, patched |
|---|---|---|---|---|
| `restart` | WAL entry that must be replayed at startup | 3 of 3 starts died | stays up, sector restored | stays up, sector restored |
| `restart/windows-debug` | same, debug build | 3 of 3 died, `GetLastError(23): CRC` | | |
| `restart/windows-stock-wine` | same, Wine as shipped (error 21) | 3 of 3 died | | |
| `serving` | block of the transfer-id index, goes bad while serving | 3 of 3 starts died | stays up, sector restored | stays up, sector restored |
| `scrubber` | block read only by the background scrubber, no clients | died | stays up, sector restored | stays up, sector restored |
| `superblock` | first of four superblock copies | died | starts | not run |
| `wal_headers` | last sector of the WAL headers | died | starts | not run |
| `restart/windows-no-fault` | none | stays up | | |

Totals per run: Windows starts that hit the bad sector and died 15 of 15, controls 0 of 6, patched build 0 of 3.

Client view, with replica 1 stopped: no reply within 20 s after replica 2 died (`restart`, `serving`). The same
write takes 6 to 7 s right after a healthy restart and about 1 s once the cluster is running.

Decisive lines (`logs/run-final.log`):

```
replica2.start1: error.Unexpected: GetLastError(23): CRC
replica2.start1: 2026-12-24 22:52:53.821Z error(storage): impossible read: offset=1027964928 buffer.len=1048576 error=Unexpected
replica2.start1: thread 384 panic: impossible read
filesystem:      3 failed reads, 0 rewrites of the bad sector
```

Linux, same sector:

```
replica2.start1: 2026-12-24 22:52:50.344Z warning(storage): latent sector error: offset=1027964928, zeroing sector...
replica2.start1: 2026-12-24 22:52:50.479Z info(main): 2: cluster=0: listening on 127.0.0.1:60871
filesystem:      22:52:51.837Z HEAL  write file=0_2.tigerbeetle offset=1027964928 size=4096 (bad sector at 1027964928 remapped)
```

Scrubber, no client requests:

```
replica2.start1: 2026-12-24 22:52:59.308Z debug(grid_scrubber): 2: read_next: address=13 checksum=1a506ffe1d40c0251f2536131aa03937 type=value
replica2.start1: 2026-12-24 22:52:59.308Z error(storage): impossible read: offset=1147666432 buffer.len=524288 error=Unexpected
```

Per-replica logs: `logs/final-run/`, `logs/final-run-second-dataset/`.

## 8. Attempts, including the ones that went wrong

| Log | What happened |
|---|---|
| `logs/run1.log` | Stopped in the calibration step: the first request after a restart takes 6 to 7 s and my client limit was shorter. No results. |
| `logs/run2.log` | Hung and was terminated: a Wine background service held a pipe open. No results. |
| `logs/run-quick.log` | Stopped in the calibration step: the lookup query I used first did not read a block from disk on both replicas. Replaced by an ordinary transfer. No results. |
| `logs/run3.log` | 12 of 14 bug starts died. Script flaw: start 3 was launched while start 2 was still shutting down and failed with `AccessDenied`. Fixed by waiting for the exit. |
| `logs/run-serving.log` | Recheck of that scenario: 3 of 3 died, controls fine. |
| `logs/run4.log` | Full run: 14 of 14 died, controls 0 of 5, patched build 0 of 2. |
| `logs/run-from-scratch.log` | Empty work directory: clone, builds, Wine download and data set creation all worked. Result 12 of 13, "NOT REPRODUCED AS DESCRIBED", see below. |
| `logs/whoreads.log` | Diagnosis of that result with TigerBeetle's debug log. |
| `logs/run-scrubber.log` | New scrubber scenario with its controls: as expected. |
| `logs/run-final.log`, `logs/run-final-second-dataset.log` | Final script version, two data sets. |

The from-scratch result: in `serving/windows`, replica 2 died on the chosen sector before the first request was
answered, and its second start then stayed up for the 10 s it was watched. Cause: the background scrubber read
that block before the test's transfer did.
- The scrubber starts at a random table. In 28 of 28 replicas with debug logs, its second read came 0.494 to
  0.516 s after the replica reached normal status (`logs/scrubber-timing.txt`). The death came 0.507 s after it.
- That run had no debug log, so the scrubber is inferred from this timing. The `scrubber` arm shows it directly.
- In the same data set, neither log replay nor the first request reads that block
  (`logs/from-scratch-run/calibrate/events.log`).
- The transfer was therefore never logged, so nothing made the second start read the sector within 10 s.

This changed two things. The `serving` scenario now lets the sector go bad only after the first reply. And the
scrubber became its own scenario. It also limits a claim: a restart dies *at once* only if startup or log replay
needs the sector. Otherwise the replica runs until a request or the scrubber reads it again.

## 9. Fix

`suggested-fix.patch` maps `.CRC`, `.SECTOR_NOT_FOUND` and `.IO_DEVICE` to `error.InputOutput` in `do_file_io`.
Tested in the `*-fixed` arms: the replica stays up and the sector is restored from replica 0. Only `.CRC` (error
23) was exercised; the other two codes are mapped by reading the driver source and documentation.
`do_file_io` also serves writes. A write failing with one of these codes would then reach the explicit "latent
sector error: no spare sectors to reallocate" panic (`src/storage.zig:432`) instead of "impossible write". That
is the Linux behaviour; it was read, not tested.

## 10. Side observation, not part of this finding

`src/stdx/io/linux.zig:611-641` does not map `ENODATA`. Linux v5.15 returns `ENODATA`, not `EIO`, for medium errors
to direct-IO callers (`refs/blk-core.c:177`, `refs/iomap-dio.c:157`). With the filesystem returning `ENODATA`, the
Linux replica dies with the same panic (`restart/linux-ENODATA`, 3 of 3). Not tested on a real device. So the Linux
comparison in this record holds for `EIO` only.

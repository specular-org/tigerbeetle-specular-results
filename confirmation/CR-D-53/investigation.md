# Investigation: temporary write errors stop the replica

Target: tigerbeetle/tigerbeetle at `aea893f0298328321d57015d84717082358c2d2d` (`main`, 2026-12-18). Evidence only; the
verdict is in the final report.

## 1. Code audit

`Storage.on_write` (`src/storage.zig:426-479`) is the only completion handler for data file writes.

| Result of the write | Path | Outcome |
|---|---|---|
| `EIO` | `src/stdx/io/linux.zig:764` maps it to `error.InputOutput` | `@panic` at `src/storage.zig:432` |
| `ETIMEDOUT` | not in the Linux write table; `src/stdx/io/linux.zig:771` turns it into `error.Unexpected` | `else` branch, `@panic` at `src/storage.zig:449` |
| 0 bytes | passed through as a successful write of 0 bytes | `@panic` at `src/storage.zig:461` |

The finding cites `:433` and `:456`; those are comment lines. The panics for these two cases are at `:449` and `:461`.

Contrast in the same file and backend:
- A read that returns `EIO` is retried in smaller pieces, then the sector is zeroed and repaired (`src/storage.zig:278-336`).
- A read that returns `EAGAIN` is submitted again (`src/stdx/io/linux.zig:615-620`). A write is submitted again only for
  `EINTR` (`:753`); `EAGAIN` becomes `error.WouldBlock` (`:757`) and so also reaches the panic at `:449` (by reading only).
- A partial write is already continued with `self.start_write(write)` (`src/storage.zig:478`).

Callers of `write_sectors`: `src/vsr/journal.zig:2068` (WAL headers and prepares), `src/vsr/client_replies.zig:421`,
`src/vsr/grid.zig:1002`, `src/vsr/superblock.zig:1174`, `src/vsr/replica_format.zig:139,188`. Every client request
writes the WAL, so the path is reached in normal operation.

Safeguards that could hide the effect: other replicas, and an external supervisor that restarts the process.
Nothing inside TigerBeetle restarts it.

## 2. Can a write error be temporary, and does it reach the application?

- `docs/operating/hardware.md:11-13` allows remote block storage (EBS, NVMe-oF) in production.
- AWS on EBS: when the I/O latency exceeds the NVMe timeout, the Linux driver fails the I/O and returns an error to the
  file system or application (https://docs.aws.amazon.com/ebs/latest/userguide/timeout-nvme-ebs-volumes.html, read through a
  search summary).
- Linux v5.15 `block/blk-core.c:172` maps `BLK_STS_TIMEOUT` to `-ETIMEDOUT` and `:191` maps `BLK_STS_IOERR` to `-EIO`;
  `drivers/block/nbd.c:409` sets `BLK_STS_TIMEOUT`; `fs/iomap/direct-io.c:157` hands the errno to the direct I/O caller.
- 0 bytes: no evidence found beyond the developers' comment "block devices are known to exhibit this behavior in the wild"
  (`src/storage.zig:455`).

## 3. What the developers know

- `src/storage.zig:430-434`: "We assume that the disk will attempt to reallocate a spare sector for any LSE. / TODO What if we
  receive a temporary EIO error because of a faulty cable?" and "TODO: It seems like it might be possible for some
  filesystems to return ETIMEDOUT here. Consider handling this without panicking."
- `src/storage.zig:454-460`: "TODO: Consider retrying with a timeout if this panic proves problematic ..."
- The comments date from 2021 (`253ba2358`, `ea805baf3`). The lines were only moved since.
- Issue 473, member comment of 2023-02-22: 'The "impossible write" panic is where we get an error from the write syscall, that
  should not be possible. i.e. We expect the write to succeed, for the disk to remap the faulty sector.'
- PR 224, member comment of 2022-10-26 (`#discussion_r1006194876`): "storage faults can be transient (e.g. latent sector errors).
  So retrying _may_ eventually succeed."
- `src/vsr.zig:715-724`: `vsr.fatal` is for errors "where stopping is the intended end response". `ENOSPC` uses it with "NB:
  Intentionally crash" (`src/storage.zig:436`). The three cases here use `@panic`, with TODOs.
- Against a defect: `docs/operating/deploying/README.md:43` expects "a supervisor process to restart a replica process after a
  crash" in production, and `docs/start.md:47-49` says a single-replica cluster "of course doesn't provide high-availability".
- For a defect: the systemd recipe (`docs/operating/deploying/systemd.md`) starts a single-node cluster and sets no `Restart=`;
  no file under `docs/` contains `Restart=`. `docs/concepts/safety.md:80-81` promises that a latent sector error is "detected
  and repaired without any operator involvement".
- Tests: `src/storage_fuzz.zig` injects read errors only. The mock write (`src/stdx/io/io_testing.zig:235-242`) always succeeds
  in full, and the simulator's write faults corrupt sectors but never return an error. No test asserts the panics.

## 4. Prior reports

Searched on 2026-12-24: 20 GitHub searches, then a local scan of all 3,984 issues and PRs, 5,036 issue comments and 14,505 inline
review comments (`logs/prior_report_scan.txt`, 16 matches, all read). GitHub Discussions are off and there are no published
advisories. Three web searches found no report. The project's Slack was not searched.

- Issue 473 (closed) has the same `impossible write` panic from a permanent cause: a full disk on Windows. Fixed by PR 2289, which
  gave `ENOSPC` its own message.
- Issue 3987 (open) concerns unaligned partial reads. It mentions `EIO` on reads only.
- No report covers a temporary write error.

The stored findings lookup returned no record.

**Known status: PARTIALLY KNOWN.** The code comments name the three cases, and issue 473 covers another cause of one panic. Code
review with a partially known status goes on to reproduction.

## 5. Trigger scenario

1. A replica runs in production mode; its data file is on storage that is healthy.
2. One write fails once with `EIO` or `ETIMEDOUT`, or reports 0 bytes. The storage is healthy again at once.
3. `on_write` panics and the process aborts. The client keeps resending to a replica that no longer exists.

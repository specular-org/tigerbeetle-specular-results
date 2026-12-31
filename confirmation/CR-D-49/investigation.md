# CR-D-49 investigation

Tested commit `aea893f0298328321d57015d84717082358c2d2d`, identical to upstream `main` on 2026-12-24
(`src/stdx/io/linux.zig` compared byte for byte). Binary: `/mnt/run/tigerbeetle/tigerbeetle`,
ReleaseSafe, reports `65535.0.0+aea893f`, built before any harness instrumentation, unmodified.
Host: Linux 5.15.0-203-generic (Ubuntu 22.04), systemd 249, SATA hard disks shared with other jobs.

## Phase 1, step 1: code audit

- `src/stdx/io/linux.zig:1494-1512`: for a block device, unless Direct I/O is disabled, the open
  flags get `O_EXCL` (`flags.EXCL = true`, line 1511). For a block device this is a claim on the
  device; the kernel answers EBUSY while anyone else holds a claim.
- `src/stdx/io/linux.zig:1566`: `const fd = try posix.openat(...)`. One attempt. EBUSY becomes
  `error.DeviceBusy` (`zig/lib/std/posix.zig`) and is returned.
- `src/stdx/io/linux.zig:1582-1607`: `flock()` on the resulting fd, retried 40 x 50 ms = 2 s. The
  comment gives the reason: io_uring keeps the file of a terminated process open until all
  asynchronous operations have completed.
- The open precedes the lock, so for a block device the retry is never reached in that situation.
- Call chain: `tigerbeetle start` -> `src/tigerbeetle/main.zig:169` `try Storage.init` ->
  `src/storage.zig:123` `try io.open_data_file` -> `linux.zig:1566`. No caller handles the error:
  the process prints `error: DeviceBusy` and exits with status 1. The open is reached about 3 ms
  after the process is spawned (measured), before the replica allocates its memory.
- TigerBeetle installs no SIGTERM handler, so an ordinary stop is a kill with I/O in flight.
- Safeguards found: none in the code. Outside: a supervisor that restarts a failed service.

Kernel (v5.15 `fs/io_uring.c`, `block/bdev.c`): on process exit `io_uring_cancel_generic(false)`
waits only for "tracked" requests, not for storage I/O. The ring is torn down from a workqueue
(`io_ring_exit_work`). An in-flight request holds a reference to the file. The claim is dropped in
`blkdev_put()`, called from the final `__fput()` of that file. `bd_prepare_to_claim()` returns
-EBUSY until then. exec() is different: it waits for all requests (`cancel_all == true`).

Affected kernels: v7.4 (released 2026-12-20) made process exit wait for in-flight storage I/O
(torvalds/linux 044e5f30b3e0, 89baa3154a72). Not present in v7.3, nor in the stable branch tips
checked on 2026-12-24: 5.15.227, 6.1.196, 6.6.166, 6.12.123, 6.18.71, 7.3.11. TigerBeetle requires
5.11 (`linux.zig:68-71`), so 5.11 to 7.3 are affected.

Trigger scenario: replica on a block device under load; stop or crash; start again at once; I/O
that was in flight takes longer than the exit of the old process.

## Phase 1, step 2: developer knowledge

- 1928cf6c4 / PR #2578 (2024-12-18, merged) "io: add retry for flock": "it's possible to kill a
  tigerbeetle replica, have it really be dead, start another one on the same data file and get a
  `another process holds the data file lock` error!"
- The retry budget was raised six times since: 9e708b88c (PR #3604), 5be75f890 (PR #3622),
  68a21be1a (PR #3736), 9d66c9b37, e222f92f6, 5ccedf523 (2026-10-09, "We are still seeing daily
  vortex flakes due to flock bug"): 2 -> 3 -> 4 -> 5 -> 10 -> 20 -> 40 attempts.
- PR #3622, matklad: "Did we try to raise this issue with axboe @cb22? [...] it feels like retry N
  times might not be the intended solution."
- 2e0407a1f3 / PR #1415 (2024-01-10, merged) added block devices and the O_EXCL open. Eleven months
  before the flock retry. The review does not discuss restarts or EBUSY.
- Comment at `linux.zig:1499-1510` explains O_EXCL (no mounts, stronger than flock). It does not
  mention that a terminated process can still hold the claim.
- Docs: "TigerBeetle can also be run against the raw block device" (`docs/operating/hardware.md:20`);
  remote block storage "may be used but will be slower" (same file). The deployment README asks for
  "a supervisor process to restart a replica process after a crash"
  (`docs/operating/deploying/README.md:43`); the documented systemd unit
  (`docs/operating/deploying/systemd.md`) has no `Restart=`.
- No test covers a block device as the data file.
- Kernel side, Jens Axboe, 044e5f30b3e0: "a task that was doing IO on a file in /mnt, for example,
  will leave /mnt busy for a brief period of time after close(ring_fd) is done."

## Phase 1, step 3: prior reports

Searched: GitHub issues and pull requests in every state (title, body, comments): block device,
DeviceBusy, EBUSY, device busy, O_EXCL, flock, data file lock, another process holds, raw device,
exclusive open, io_uring exit restart, loop device, /dev/nvme, Device or resource busy, restart
replica lock, open_data_file, blockdev, raw block, lvm, EBS volume, systemd restart, fails to start
after restart, kill replica restart lock, fd outlives process, partition datafile, exclusive lock;
GitHub Discussions (5 queries, no result); git log (message grep and pickaxe) and blame; CHANGELOG;
two web searches. Read in full: PRs 1415, 2490, 2578, 3198, 3592, 3604, 3622, 3635, 3736. Not
searchable from here: the community Slack.

Result: PARTIALLY KNOWN. Known: io_uring keeps the data file of a terminated process open, and that
makes a quick restart fail at the flock() step (PR #2578, comment at `linux.zig:1582-1589`); worked
around by the retry. New: on a block device the restart fails earlier, at the O_EXCL open, which
has no retry. Nothing found reports this. Not dropped.

## Phase 2: reproduction

Tests: `repro/test_bugCR-D-49_block_device_restart.py`, `repro/test_bugCR-D-49_systemd_restart.py`.
Block device: a loop device of our own, on a file on the hard disk or in /dev/shm. Load:
`tigerbeetle benchmark`, 16 clients. Logs: `confirmation/CR-D-49/logs/`; the logs of every single
TigerBeetle process: `confirmation/CR-D-49/work/logs/`.

### Every batch on a block device

| # | Storage | Moment of the signal | Failed restarts | Record |
|---|---|---|---|---|
| a | disk, 1 client | random | 0/5 | first version of the script, output not kept |
| b | RAM, 1 client | random | 0/5 | same |
| c | disk | random | 1/6 | same |
| d | RAM | random | 0/8 | same |
| e | disk | random | 1/11 | work/logs/block-disk-1796272 |
| f | RAM | random | 0/12 | work/logs/block-ram-1796273 |
| g | disk, traced | random | 4/12 | logs/1-level0-block-disk.log |
| h | disk, traced | meant to be at 8 writes in flight, but most had completed by then | 2/6 | first version, output not kept |
| i | disk | 8 writes in flight | 4/6 | work/logs/block-disk-1776618 |
| j | disk, traced | 8 writes in flight | 3/6 | work/logs/block-disk-1782137 |
| k | disk, traced, SIGKILL | 8 writes in flight | 8/8 | logs/3-level1-block-disk-sigkill.log |
| l | RAM + 200 ms per write | random | 1/6 | work/logs/block-ram-1788865 |
| m | RAM + 200 ms per write | random | 5/6 | work/logs/block-ram-1788866 |
| n | RAM + 200 ms per write | random | 7/8 | logs/4-level1-block-ram-200ms-a.log |
| o | RAM + 200 ms per write | random | 6/8 | logs/4-level1-block-ram-200ms-b.log |

Batches a to d and h used --cache-grid=512MiB, all others the documented 1GiB.
Level 0: a to g. Level 1: h to o. Levels 2 and 3 were not needed.

### Cause, from the kernel's own trace (g, j, k)

26 traced restarts. 15 failed, 11 worked. In all 15 failures the claim of the terminated process was
dropped after the new process had asked for the device, 21 to 128 ms after the old process had been
reaped, by a kworker (`blkdev_put < blkdev_close < __fput < delayed_fput`). In all 11 successes the
exiting process had dropped it itself, 27 to 157 ms before it was reaped.
From the first refused open to the first open that worked, 39 failures: 17 to 157 ms, median 61 ms.

### Controls: regular file on ext4 on the same kind of block device

- RAM + 200 ms per write: 0/4, 0/6, 0/6, 0/6, 0/6 failed (28 restarts); traced. In 19 of them the
  file of the terminated process was still open, and the new process needed 3 to 21 flock() attempts.
- Disk, 8 writes in flight: 0/2 failed (slow, stopped by the time budget); 4 flock() attempts at one.
- systemd: 4/4 and 6/6 restarts came back.

### systemd, RAM + 200 ms per write

- Settings of the documented unit: the service went down for good in 4 of 4 runs, at restart no. 5,
  5, 3 and 2. 15 s later still `failed`, port closed, no client progress. A manual
  `systemctl start` worked in the 3 runs that tried it correctly.
- Plus `Restart=always`: always came back (6 and 12 restarts; 4 at 500 ms per write). It took an
  extra automatic start at 1, 6 and 4 of them (the first of the three may be undercounted).

### Other restart paths

- In-place upgrade (execveat), official releases 0.18.1 -> 0.18.2 under load on a block device: 5/5
  worked (disk; RAM + 10, 20, 30, 40 ms). Not affected. Three runs at 200 ms did not get as far as
  the upgrade within 150 s and say nothing.
- `tigerbeetle inspect` on the block device of a running replica always fails with DeviceBusy, on a
  regular file it warns and works (logs/9-inspect-live-replica.log). Same O_EXCL line, separate
  problem, not part of this finding.

### Limits

- The rates belong to this storage. The disk is a shared hard disk (67 ms per write on average). On
  the RAM-backed device without added latency there was no failure in 25 restarts: the I/O has to
  outlast the exit of the process, which took 42 to 320 ms.
- The suggested fix was not built or tested.
- A cluster of several replicas was not tested.

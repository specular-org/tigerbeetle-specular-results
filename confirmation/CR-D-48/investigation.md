# Investigation: EAGAIN on a data-file write

Status: DROPPED (code-review × known, cite: https://github.com/tigerbeetle/tigerbeetle/pull/2474#issuecomment-2474418479)

Checkout: aea893f0298328321d57015d84717082358c2d2d. Upstream `main` was the same commit when checked on 2026-12-24.
Everything below was read, not executed. No replica was run and no EAGAIN was produced.

## Step 1: code audit

- `src/stdx/io/linux.zig:757`: the `.write` arm maps `.AGAIN` to `error.WouldBlock`. Only `.INTR` is resubmitted (753-756).
- `src/stdx/io/linux.zig:615-620`: the `.read` arm resubmits on `.INTR, .AGAIN`.
- `src/storage.zig:444-450`: `on_write` handles `InputOutput` and `NoSpaceLeft` by name. Every other error, `WouldBlock` included, reaches `@panic("impossible write")`.
- Callers of `Storage.write_sectors`: `src/vsr/journal.zig:2068` (WAL prepares and headers), `src/vsr/superblock.zig:1174`, `src/vsr/grid.zig:1002`, `src/vsr/client_replies.zig:421`, `src/vsr/replica_format.zig:139` and `:188`. All of a replica's data-file writes go through this path.
- The ring is created with flags 0 (`src/tigerbeetle/main.zig:110`), so IOPOLL is not used. The data file is opened without O_NONBLOCK.
- Safeguards between the completion and the panic: none found.

### Can the kernel report EAGAIN for such a write?

io_uring sets IOCB_NOWAIT itself on the first, non-blocking attempt (5.15.y `io_uring/io_uring.c:3782`, in `io_write`, which starts at 3753), although the application never asked for it. An EAGAIN returned synchronously is retried from a worker. One delivered by the asynchronous completion is retried only if `io_rw_should_reissue` allows it.

- That function refuses when the completion runs outside the submitting process or outside task context (5.15.y `io_uring/io_uring.c:2712-2717`). `__io_complete_rw_common` (2747-2764) then stores the error as the result.
- The check is present in the copies read for 5.15, 5.15.y, 6.1.y, 6.8 and 6.12.y, and absent in 6.14 and master.
- Kernel commit 039a2e800bcd (2024-04-25): "This unfortunately then re-opens the fact that -EAGAIN can get bubbled to userspace for some cases where the kernel very well could just sanely retry them."

Raw block device: kernel commit 67d59247d4b5 (2023-01-16) describes a large request split across bios: "This will result in a partially completed read or write request, where the caller gets EAGAIN even though parts of the IO completed just fine." The companion fix is 9cea62b2cbab (2023-01-04). Both are tagged for stable 5.15+, and the 5.15.y copy has the guard (`block/fops.c:246-260`). TigerBeetle supports raw block devices (`docs/operating/hardware.md:20`) and accepts kernels from 5.11 (`src/stdx/io/linux.zig:68-71`). A kernel without these fixes is therefore a plausible trigger. Not tested.

XFS: kernel commit 883a790a8440 (2020-11-19) fixed a partially issued NOWAIT write that returned EAGAIN. The guard is in 5.15.y `fs/xfs/xfs_iomap.c:784-794`. `xfs_read_iomap_begin` (1154) has no equivalent guard, which may explain why only reads were seen to fail (inference). No other XFS write route was found, but this was not an exhaustive audit.

Trigger scenario (from reading, not run): a replica on a raw block device, on a kernel without the January 2023 fixes, issues a write larger than the device's request limit while request tags are scarce. Part of it is issued, part fails with EAGAIN, the final completion arrives in interrupt context, and the replica receives -EAGAIN and panics.

## Step 2: developer knowledge

1. PR #2474 "io: handle eagain by submitting again", merged 2024-11-13, commit 887c8de8a. It changed only the `.read` arm.
2. The PR author, in that PR's thread, 2024-11-13T18:29:52Z, https://github.com/tigerbeetle/tigerbeetle/pull/2474#issuecomment-2474418479, verbatim:
   > Was thinking the same thing! Was also wondering if we might ever need this for `write()`... I haven't encountered it, but from the XFS source, it might indeed be possible to hit.
   >
   > (but indeed, spinning on a retry that's always returning EAGAIN would be Very Bad™ - I'll add the counter and it for write() EAGAIN in a follow up)
3. No follow-up found. The write arm on upstream `main` is unchanged, no later commit to the Linux IO file touches it, and no later PR title by the same author covers it.
4. Issue #473 (closed) hit the same panic on Windows; the cause was a full disk. A maintainer wrote there: 'The "impossible write" panic is where we get an error from the write syscall, that should not be possible.' Different trigger.
5. Issue #3978 (closed) is EAGAIN on a client socket send with the epoll backend. Issue #3968 (closed) lists unbounded retry loops. Neither reports this defect.
6. Tests: the storage fuzzer's mock IO never fails a write; its `write` always returns the full length (`src/stdx/io/io_testing.zig`). It injects only `error.InputOutput`, on reads (:191). No test asserts the current behaviour.

Search limits: GitHub issues, PRs and commits of tigerbeetle/tigerbeetle, plus local git history. Queries: EAGAIN, "impossible write", WouldBlock, "impossible read", RWF_NOWAIT, XFS, EAGAIN write, io_uring write panic, safety counter retry, WouldBlock write storage, XFS panic. Hits not named above were judged by title only. Chat and private trackers were not searchable. Raw results: `search/`. Kernel sources read: `kernel-src/`.

## Step 3: known status

KNOWN, unfixed. The comment names the same operation (`write()`), the same error (EAGAIN), the same missing handling (the resubmit just added for reads) and the same intended fix. The panic is what that resubmit prevents, so the finding adds no separate defect. The finding comes from code review and has no counterexample, so the pre-filter applies: dropped before Phase 2, no `repro/` test.

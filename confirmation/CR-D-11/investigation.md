# Investigation: CR-D-11 (evidence only, no verdict)

Finding: on macOS a state-synced replica acknowledges prepares, and so vouches for its
checkpoint, while grid blocks of that checkpoint are written but not flushed.

- Source revision: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18). It is also the head of
  upstream `main` (`git fetch --dry-run origin main` plus the GitHub commit list), so no later fix exists.
- Finding source: code review. No counterexample.
- Everything in sections 1 to 6 comes from reading code, history and the tracker, before anything was
  executed. Items marked "to test" were predictions. Section 7 says how they turned out.

## 1. Code audit

### 1.1 Cited lines (all read as the finding says)

| Location | What it does |
|---|---|
| `src/vsr.zig:203-208` | `Zone.dsync()` returns false for `.grid` and true for every other zone |
| `src/storage.zig:411` | `const dsync = if (self.purpose == .format) false else write.zone.dsync();` |
| `src/storage.zig:473` | A completed grid write only increments `durable.writes_completed`; then the callback runs |
| `src/stdx/io/darwin.zig:22` | `pub const dsync_all = false;` (linux.zig:28 and windows.zig:24 are `true`) |
| `src/stdx/io/darwin.zig:847-857` | `pwrite`, then `fs_sync` only `if (op.dsync)` |
| `src/stdx/io/darwin.zig:1126-1131` | `fs_sync` is `F_FULLFSYNC`, falling back to `fsync` |
| `src/stdx/io/darwin.zig:1080-1082` | Data file uses `F_NOCACHE`. That avoids the page cache; it does not flush the drive's own cache |
| `src/vsr/replica.zig:5135-5151` | `commit_checkpoint_data_flush`: the only `flush_sectors` call in the running replica (the other is `replica_format.zig:225`) |
| `src/vsr/replica.zig:10899` | `send_prepare_oks_after_syncing_tables()`, with no flush before it |

The comment at `darwin.zig:1041-1043` ("Grid writes aren't, and are flushed before returning from
compaction after each beat") is out of date. The flush moved to the checkpoint in `306620e69`.

### 1.2 Call chain

    on_block (peer sends a requested table block)
     -> grid.repair_block (grid.zig:912) -> storage.write_sectors(.grid) -> pwrite, no F_FULLFSYNC
     -> grid.write_block_callback (grid.zig:1011-1076)
     -> grid_repair_block_callback (replica.zig:3572)
     -> sync_reclaim_tables (10904) -> sync_enqueue_tables (10808)
          last table done: sync_tables = null, sync_tables_op_range = null
     -> send_prepare_oks_after_syncing_tables (10899 -> 8780)
     -> send_prepare_oks_from (8807) -> send_prepare_ok (8675)
          op_prepare_ok_max (7172) now sees sync_grid_done() == true (10800)

`sync_grid_done()` is `sync_tables == null and grid_repair_tables.executing() == 0`. Neither it nor
`send_prepare_ok` looks at `storage.completed_writes_flushed()`.

### 1.3 What the acknowledgement promises

- `docs/internals/sync.md:46-47`: "_Durable checkpoint_: A checkpoint whose state is present on at
  least replication quorum different replicas."
- `docs/internals/sync.md:150-153`: "Sending a `prepare_ok` signals that the replica has a recent
  checkpoint fully synced. As a consequence, observing a `commit_max` sufficiently ahead of a
  checkpoint signifies the durability of the checkpoint."
- `replica.zig:7184-7187`: "To avoid falsely contributing to checkpoint durability, we withhold some
  prepare_oks till we finish syncing all tables."
- `replica.zig:338`: "Flush grid writes before the superblock references the written blocks." That rule
  is kept for a local checkpoint. State sync is the reverse order: its superblock already references
  the blocks, and they are written afterwards.

Peers act on the promise. Once `Checkpoint.durable(Cn, commit_max)` holds they free the blocks Cn
released (`commit_checkpoint_durable`, 4994-5014; `grid.zig:567-609`), stop repairing older WAL ops
(`op_repair_min`, 7250-7292), and a backup still on Cn-1 may overwrite WAL ops from (Cn-1, Cn]
(`on_prepare`, 2152-2174).

### 1.4 Reachability

Normal operation: a replica restarts more than a checkpoint behind, state syncs, repairs tables from
peers, acknowledges. No special configuration. Requires a macOS build, because `dsync_all` is
`true` on Linux and Windows.

## 2. Safeguards and masks found (recorded, not judged)

1. **Later synchronous writes on the same file.** The finding does not mention this one. All zones
   share one file descriptor. Each WAL, superblock and client-reply write is `pwrite` + `F_FULLFSYNC`
   on it, so it also persists every grid `pwrite` that finished earlier. The physical exposure on
   macOS is therefore from the last table-block `pwrite` until the replica's **next synchronous
   write**, not until the next checkpoint. The finding's wording ("before the next flush") is right
   only if "flush" includes these.
   - The acknowledgements at 10899 are still always sent inside that window: the last block's
     `pwrite` and the callback that queues them run in the same completion. The `send` itself is
     queued, so a synchronous write already ahead of it closes the window first.
   - Acknowledgements sent from `write_prepare_callback` are physically safe. Their own WAL flush
     follows the grid writes.
2. **Table sync restarts from the superblock range.** `sync_op_min..sync_op_max` stays in the
   superblock until the next checkpoint (5192-5202), so a restarted replica requests those tables
   again (910-922, 1039). This recovers lost blocks if any peer still has them.
3. **WAL replay elsewhere.** A replica on Cn-1 with an intact WAL for (Cn-1, Cn] can rebuild Cn and
   serve the blocks, because grid contents are deterministic across replicas.
4. **Scope.** If Cn is already durable by commit number, `op_prepare_ok_max` never withheld, and the
   acknowledgement at 10899 adds nothing. Only a not-yet-durable Cn matters. The View comment
   (2851-2911) says such a sync target "is not guaranteed to be durable on a quorum".

## 3. Trigger scenario (to test)

Three replicas; replication and view-change quorums are 2. A = primary, B = backup, C = synced replica.

1. C is down. A and B commit up to C2's trigger. A checkpoints C2. B is slower and is still on C1.
2. C returns, state syncs to C2 and repairs C2's tables from A. Its later acknowledgements are withheld.
3. C writes the last table block and sends the withheld acknowledgements. The block is not flushed.
4. C loses power before its next synchronous write. The block is gone.
5. A counts C's acknowledgements and commits past C2's trigger + pipeline. C2 now looks durable.
6. B learns that commit number and accepts newer prepares, overwriting WAL ops from (C1, C2].
7. A's disk is lost. That is one permanent failure, which a 3-replica cluster should tolerate.
8. B and C run. C needs the lost block; B neither has it nor can rebuild C2.

Prediction: the cluster cannot make progress. Open questions for Phase 2:

- whether B's overwritten ops are really unavailable everywhere, since C's own WAL may hold them;
- whether the stall is permanent or only appears when the lost block is read;
- whether the same steps recover when nothing is lost, and when a flush precedes the acknowledgement.
  Without both controls a stall proves nothing about this defect.

**Trap to avoid.** A model that loses every grid write since the last `flush_sectors`, even after a
later WAL write, overstates the loss on macOS (section 2, item 1). The verdict must rest on a model
in which any completed synchronous write also persists earlier grid writes.

## 4. Developer evidence

### Commits
- `1ed4b25f7` (2026-08-11, PR #3904) introduced the unflushed grid writes: "this specifically targets
  macOS fsync. All other platforms continue to run with DSYNC on"; "roughly a 7x speedup".
- `4d5845081` (2026-11-05) made the flush asynchronous.
- `306620e69` (2026-11-26) moved the flush from every compaction bar to the checkpoint only.
- `bb7c1b369` (2025-01-30, PR #2692) added the acknowledgement at 10899. It predates the unflushed
  grid writes by 18 months, so it was correct when written. None of the three commits above touches
  the state-sync path.

### Tests
- `src/testing/storage.zig` models "grid writes need a flush" on every host, but `reset()` (281-305)
  drops only in-flight writes. Completed, unflushed writes survive a simulated crash, so upstream's
  simulator cannot find this.
- PR #2368 review (sentientwaffle, 2025-08-11): "I think we need to properly simulate loss of
  unflushed writes"; "On `reset()` unsynced writes can be randomly reverted." Not implemented.
- No existing test asserts that acknowledging before a flush is acceptable.
- Method precedent: issue #3970, also macOS-only, was demonstrated with test-only simulator changes
  ("These test-only changes recreate the macOS ordering. No production code changes.") and was fixed
  upstream a week later.

### Platform status (bears on severity)
- `docs/internals/HACKING.md:5-6`: "While at the moment only Linux is supported for production
  deployments, TigerBeetle also works on Windows and MacOS."
- `docs/operating/installing.md:36-44` offers an official macOS release binary without that caveat.

## 5. Prior-report search and novelty

GitHub issues and pull requests in `tigerbeetle/tigerbeetle`, all states. Result lists for the last
six rows are in `upstream/s_*.txt`; every title in them was read.

| Query | Hits | Query | Hits |
|---|---|---|---|
| fsync | 17 | withheld prepare_ok | 2 |
| dsync | 11 | sync tables prepare_ok durability | 3 |
| flush_sectors | 2 | checkpoint durable grid blocks flushed | 1 |
| macos fsync | 5 | macos data loss | 1 |
| power loss | 2 | macos state sync | 6 |
| power failure | 8 | darwin flush grid | 2 |
| op_prepare_ok_max | 5 | fullfsync | 2 |
| state sync durable | 40 | flush storage checkpoint | 11 |
| prepare_ok syncing tables | 6 | grid flush macos | 3 |
| unflushed | 3 | | |

None reports this defect. The nearest:

- **PR #2221** (closed 2024-08-21), "vsr: syncing replicas shouldn't falsely contribute to checkpoint
  durability". Same protocol harm: replicas "may be falsely and prematurely contributing to the
  durability of that checkpoint, since they haven't yet finished making all the grid changes from
  that checkpoint durable. This could lead to liveness issues in the presence of storage faults."
  Its cause was acknowledging before the tables were *fetched*. It was fixed by withholding. Here the
  tables have been fetched and written, but not flushed.
- **Issue #3970** (closed 2026-12-08): a pending macOS flush resumes a canceled commit and crashes.
  Different defect.
- **PR #2368** review: asks for a simulator feature. It does not name an acknowledgement path.

Not `KNOWN`, so the code-review pre-filter does not drop the finding. Candidate classification:
`PARTIALLY KNOWN`, citing #2221. Known: a synced replica's early acknowledgement can falsely make a
checkpoint look durable. New: on macOS that still happens after the withholding fix, through
unflushed writes. To be finalised with the verdict.

Limits: GitHub search indexes titles, bodies and comments, not every inline review comment. To cover
that gap, the bodies, comments and available reviews of the 14 most relevant items were fetched into
`upstream/` and searched for flush, fsync, dsync, unsynced, power loss and durability terms. Every hit
was read; none describes an acknowledgement sent before a flush.

## 6. Phase 2 environment notes

- Host is Linux x86_64. No macOS machine is available and `darwin.zig` cannot run here.
- Zig 0.16.0, the pinned version, is at `/mnt/run/tigerbeetle/zig/zig`. Its archive's SHA-256 matches
  the checksum in `zig/download.sh`. That checkout is at the same commit.
- The simulator runs the real `replica.zig` and `grid.zig` over simulated storage. It needs a
  test-only power-loss model in `src/testing/storage.zig`, hence a writable worktree.

## 7. Added after Phase 2: what was executed

Full output: `../../repro/test_bugCR-D-11_unflushed_sync_ack.log`. Supporting logs: `evidence/`.

How the scenario of section 3 changed:

- **Step 2 is stricter in the test.** C's power fails only after A has counted the acknowledgement
  (`commit_max=48`), so nothing depends on a packet outliving the machine that sent it.
- **An extra step was needed.** B restarts and state syncs its superblock to the new checkpoint from A
  before A is lost.
- **Two replicas lack the blocks, not one.** B has a newer superblock but not the blocks, and C lost them.

Answers to the open questions of section 3:

- B's overwritten ops: in every one of 96 seeds, 1 to 4 of the ops B needed had been replaced in its log.
  In 94 of those seeds some of C's lost blocks were then on neither B nor C.
- The stall is permanent once A is gone: no reply for 1200 simulated seconds while both replicas kept
  requesting blocks (`evidence/long_stall.log`). It does not wait for the lost block to be read. Both
  replicas withhold acknowledgements until their tables are complete.
- Both controls complete all requests in 96 of 96 seeds: synchronous writes, and the same loss one tick
  before the acknowledgement.

Item 1 of section 2 was confirmed in the model: C's next synchronous write came 70 to 660 simulated ms
after the acknowledgement (median 150), and that closes the window.

New fact about scope: the unflushed grid writes first shipped in release 0.18.0. In 0.17.0,
`src/stdx/io/darwin.zig` called `fs_sync` after every write. This is from reading the tags; only
`aea893f0` was tested.

Also relevant to section 4: the walk-through in PR #2221 has the same shape as this scenario, including
a backup that logs prepares but executes none because "perhaps its disk is very slow".

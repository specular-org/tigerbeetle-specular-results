# CR-D-12: Phase 1 investigation (evidence only)

Target: `aea893f0298328321d57015d84717082358c2d2d` (upstream `main`, 2026-12-18).
`git diff 45b27bacd72 aea893f0298` (0.18.2 tag vs target) touches only `src/lsm/manifest_level.zig`; `src/vsr*`, `src/config.zig`, `src/constants.zig` are identical, so the official 0.18.2 release runs the same code for this finding.

## Step 1: code audit

### Cited code
- `src/vsr/journal.zig:1359-1403` `torn_prepares`. Early returns for `op_max < op_checkpoint` (1378) and `op_max >= op_prepare_max` (1381). When `op_checkpoint > 0 and op_max == op_checkpoint` (1394) it runs `assert(op_prepare_max_slot.index == op_checkpoint_slot.index)` (1395).
- `op_prepare_max()` = `prepare_max_for_checkpoint(op_checkpoint_next())` (`src/vsr/replica.zig:7138`), and `prepare_max_for_checkpoint(c)` = `c + lsm_compaction_ops + 2 * pipeline_prepare_queue_max` (`src/vsr.zig:1689-1697`).
- `vsr_checkpoint_ops` = `slots - lsm - lsm * div_ceil(2 * pipeline, lsm)` (`src/constants.zig:40-42`).

### Arithmetic (also printed by the production binary: `tigerbeetle inspect op 959`)
| config | slots | lsm | pipeline | checkpoint_ops | op_prepare_max | slot(op_prepare_max) vs slot(C) |
|---|---|---|---|---|---|---|
| production | 1024 | 32 | 8 | 960 | C+1008 | 943 vs 959 at C=959: never equal |
| test_min | 32 | 4 | 4 | 20 | C+32 | 19 vs 19 at C=19: always equal |

The assertion needs `2 * pipeline` to be a multiple of `lsm_compaction_ops`. True for test_min (8 % 4), false for production (16 % 32). The unit tests and the VOPR use test_min, so they cannot see it.

### Call chain (normal startup, no caller-side guard)
`tigerbeetle start` -> `Replica.open` (`src/vsr/replica.zig:650`) -> `journal.recover(journal_recover_callback)` (`:763`) -> `recover_slots` (`src/vsr/journal.zig:1240`) -> `torn_prepares` (`:1278`) -> assert (`:1395`).
Nothing between the entry point and the assertion checks `op_max == op_checkpoint`. The release build is ReleaseSafe, so `assert` is live.

### Can a replica start with op_max == op_checkpoint > 0?
- Not by checkpointing itself: it commits through C+32 (the trigger) first, so its log is at least 32 ops past C.
- By state sync, yes. Sync replaces the superblock checkpoint without writing the WAL (`sync_superblock_update_finish`, `:10591`). `valid_hash_chain` documents the state: "However, state sync arrives at the op_checkpoint unconventionally" (`:11042-11055`).
- Steps: a backup whose newest logged op is C, and which has also committed C, loses contact. The cluster commits past C+40, making C durable, but not up to the next checkpoint. The backup returns, `repair_stuck()` (`:8520`) is true because commits did not advance for one `repair_sync_timeout` (1 s), `on_repair_sync_timeout` (`:3803`) asks for a `View`, and `on_view_set_checkpoint` (`:2851`) starts state sync.
- If C was logged but not yet committed, committing it after the return counts as progress, so the backup repairs its log instead of syncing (one run, `logs/exploration.txt`).
- A replica that was further behind does not get here: after the sync `op_repair_min` is C+1 (`:7250-7292`), so op C itself is never fetched and `op_max < op_checkpoint` holds until a newer op is logged.
- Window: from the superblock write until the first WAL write above C. `repair()` returns early while `!state_machine_opened` (`:7618`), and opening the state machine after sync needs grid blocks from peers.
- No crash is needed if the synced checkpoint has a newer release: `sync_superblock_update_finish` calls `release_transition`, which re-execs right after the superblock write (`:10620-10626`).

### Safeguards looked at
- `op_max < op_checkpoint` early return: does not cover equality.
- A newer prepare logged first moves op_max past C and avoids the state. Measured: with a busy client the kill-based variant hit the state in 0 of 10 trials. This does not protect the upgrade variant (2 of 2 with a busy client): prepares arriving during the sync are ignored (`on_prepare: ignoring (sync)`, `:2057-2060`) and the replica re-executes itself right after the superblock write.
- Nothing repairs the data file while the process is down; the on-disk state that trips the assertion does not change between starts.

## Step 2: developer knowledge
- Blame: the assertion is from `87cb2cbff` (2024-09-25, PR #2345), first released in 0.16.4 (tag contains it, 0.16.3 does not); still in 0.18.1 and 0.18.2.
- PR #2345 review, author: "op wouldn't be strictly less than `op_checkpoint`; our range's tail is op_prepare_max's slot, which is the same as the current op_checkpoint's slot!" and "if `op_checkpoint=19`, `op_prepare_max=51` (which is in the same slot as op_checkpoint=19)". The assumption was taken from the test constants.
- PR #3828 (merged 2026-06-25) set prepare_max to `checkpoint + journal_slot_count - vsr_checkpoint_ops`, which would have satisfied the assertion. PR #3841 (merged 2026-06-27) reverted it because of mixed-version `View` handling. Neither mentions `torn_prepares` or this assertion.
- `src/vsr/replica.zig:7066-7068` `op_head_certain` carries the same belief in a comment: "If faulty, this slot may hold either op=op_checkpoint, or op=op_prepare_max".
- No existing test asserts that startup should fail in this state.

## Step 3: known status
Searched: GitHub issues and PRs in all states (25 GraphQL queries plus 16 text searches on symbols and symptoms), advisories (none), discussions (none), `git log --all` messages and pickaxe on the assertion text, changelog, source comments, two web searches, the persistent findings registry (empty result).
- PR #3901 "vsr: revisit torn prepares logic" (open since 2026-07-26): one commit "vsr: torn prepares v2", empty body, no comments or reviews. Its diff deletes the assertion as part of a rewrite. It does not say that the assertion fails, name a trigger, or mention production constants.
- PR #2745 (0.16.25 -> 0.16.26 crash loop after state sync): different cause, `assert_free_set_consistent` after a CheckpointState format change.
- Issue #3928 / `689ac4a9e`: a different assertion in the same file (`write_prepare_header`).
- PRs #2078, #2382, #2313: other startup assertions around state sync, already fixed.
- Issues #3641, #3692, #3808: startup failures with other causes or no matching evidence.

Novelty: NEW. No issue, PR, advisory or comment reports this failure. Not dropped; proceed to Phase 2.

# Phase 2: reproduction

Test: `repro/test_bugCR-D-12_sync_head_checkpoint.py` (sha256 of the final version in `logs/final_script.sha256`). Three real `tigerbeetle` processes, unmodified binaries, a TCP proxy in front of replica 2, real clients (`tigerbeetle benchmark`). No data file is ever written by the test.

Binaries: the production-configuration build of the target commit (`65535.0.0+aea893f`), and the official releases 0.18.1 and 0.18.2 (zip digests match the GitHub API).

"Reached" means: superblock checkpoint op 959 and newest logged op 959 on disk. Every trial that reached the state panicked on all restarts, and no other trial did.

| Output | Level | Binary | Scenario | Never starts / trials |
|---|---|---|---|---|
| upgrade_a.out, upgrade_b.out | 0 | 0.18.1 -> 0.18.2 | upgrade, no kill, idle cluster | 2/3 (in the miss the upgrade began before the cut, newest op 961) |
| final_upgrade_a.out, final_upgrade_b.out | 0 | 0.18.1 -> 0.18.2 | upgrade, no kill, idle cluster | 2/2 |
| final_upgrade_a.out, final_upgrade_b.out | 0 | 0.18.1 -> 0.18.2 | upgrade, no kill, busy client | 2/2 |
| upgrade_keep.out | 0 | 0.18.1 -> 0.18.2 | upgrade, no kill, idle cluster, data file kept | 1/1 |
| random.out | 0 | target | SIGKILL at a random moment in the first second | 9/16 |
| final_crash.out | 0 | target | same, other seed | 5/16 |
| official.out | 0 | 0.18.2 | same | 2/6 |
| timed.out | 1 | target | SIGKILL when the replica logs that the sync finished | 3/3 |
| load.out | 1 | target | same | 1/1 |
| final_crash.out | 1 | target | same | 4/4 |
| official.out | 1 | 0.18.2 | same | 2/2 |
| client.out | 1 | 0.18.2 | same | 3/3 |

Controls (never expected to fail)
- Newest logged op 958 or 960 instead of 959, same kill: 12 of 12 recovered (timed, official, client, final_crash).
- Upgrade with newest logged op 958: 1 of 1 synced, re-executed itself and recovered (upgrade_b.out). A second attempt (upgrade_control.out) is not a valid control: the upgrade had begun before the cut (op 972), so the replica never synced.
- No kill, no upgrade: 4 of 4 caught up (random.out). The time from the end of the sync to the first newer op on disk was 0.24 to 0.48 s.
- Busy client, kill on the sync log line: 0 of 10 (load2.out). An earlier batch of 6 (load.out) had one failure, but there the client connected 0.3 s after the sync, so the cluster was still idle.

Consequences
- client.out: with replica 2 down, stopping replica 1 leaves clients without an answer (3 of 3, 20 s). In the controls the same request is answered after 1.9 s (4 of 4).
- official.out: `tigerbeetle recover` into a new data file brings replica 2 back (4 of 4).
- debug_trace.txt (kill variant) and debug_trace_upgrade.txt (upgrade variant): the official 0.18.2 debug build shows the assertion at `src/vsr/journal.zig:1395`, and a failed start leaves the data file byte-identical (sha256).

Not counted: two early runs in which the test itself miscounted ops and stopped before the network was restored (3 trials and 2 controls of the kill variant, 1 trial of the upgrade variant).

Level 1 was run before Level 0. Both triggered the failure, so Levels 2 and 3 were not needed.

The suggested fix was not built or tested; that needs a writable worktree. After `torn_prepares` nothing on the startup path treats `op_max == op_checkpoint` specially (`Replica.open` `:764-900`, `op_head_certain` `:7044-7106`), and the 958 and 960 controls pass through that code.

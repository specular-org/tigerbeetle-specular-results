# MC-3: Phase 1 investigation (evidence only, no verdict)

Source: `aea893f0298328321d57015d84717082358c2d2d`. `src/vsr`, `src/stdx`, `src/storage.zig`,
`src/config.zig` and `src/constants.zig` are identical to release 0.18.2 (`45b27bacd`); the only
difference between the two is `src/lsm/manifest_level.zig`.

Persistent-findings lookup (`torn_prepares`, `ViewChangeCompletesWithAll`, `nack`): no records.

## Step 1: Code audit

### What the code does

1. **Prepares are written concurrently when replica_count > 1.**
   `Replica.append` (`src/vsr/replica.zig:4246-4261`) serializes WAL appends only for a cluster of
   one; its comment says this is what guarantees "no gaps in the WAL during crash recovery".
   Otherwise `write_prepare` starts at once. Production limits: `pipeline_prepare_queue_max = 8`,
   `journal_iops_write_max = 32`, `message_size_max = 1 MiB`. A small prepare can therefore reach the
   disk before an older, larger one.
2. **The redundant header is written after its prepare, and the acknowledgement after both.**
   `write_prepare` -> `write_prepare_header` -> `write_prepare_on_write_header`
   -> `write_prepare_release` -> `Replica.write_prepare_callback` -> `send_prepare_ok`
   (`src/vsr/replica.zig:11292-11300`). An old redundant header next to a damaged prepare therefore
   shows that this replica never acknowledged the newer op (short of a second, independent fault).
3. **`torn_prepares` uses that evidence only above `op_max`.** `op_max` is the newest op in any valid
   header or prepare. The candidate range is `[op_max + 1, op_prepare_max]`
   (`src/vsr/journal.zig:1391-1403`), and slots outside it are skipped (`:1433-1435`). A torn op X
   below an intact op X+1 is outside the range.
4. **The skipped slot stays faulty.** It keeps decision `.vsr`: the header becomes reserved, and dirty
   and faulty stay set (`src/vsr/journal.zig:1538-1541`).
5. **A faulty slot cannot nack.** `send_join_view` sets the nack bit only if
   `journal_header == null and !faulty` (`src/vsr/replica.zig:8877-8880`). The vote for op X is blank,
   nack=false, present=false.
6. **No view can start.** In `JVQuorum.quorum_headers`, op X has no canonical header, and nacks <
   `quorum_nack_prepare` (2 of 3). With all replicas heard, the result is `.complete_invalid`
   (`src/vsr/replica.zig:11997-12004`), logged as "quorum received, deadlocked" (`:2653-2660`), and the
   handler returns.

### Call chain and reachability

Client request -> `on_request` -> `primary_pipeline_prepare` -> `on_prepare` -> `append` ->
`Journal.write_prepare` (normal operation, all replicas). After power loss: `tigerbeetle start` ->
`Replica.open` -> `Journal.recover` -> `recover_slots` -> `torn_prepares` -> `send_join_view` ->
`on_join_view` -> `quorum_headers`. All of it is reachable in normal use. The only fault needed is a
power loss that hits at least two of three replicas while they write the same two prepares.

### Trigger scenario

Three replicas, WAL past its first wrap (more than 1024 ops), so old headers are real ops at or below
the checkpoint.

1. Client A sends a large batch (op X); client B sends a small one (op X+1).
2. At two or more replicas X+1 is fully written while X is partly written.
3. Power is lost, then restored. All replicas restart with healthy disks and network.
4. At those replicas X is faulty rather than torn. No replica holds X, and at most one can nack it.

If all three replicas have the layout there are no nacks at all. If only one has it, the other two nack
and X is truncated, so the cluster should recover.

### Safeguards looked for (Phase 2 must check whether they fire)

| Safeguard | Location | Expected effect here |
|---|---|---|
| `torn_prepares` truncation | `journal.zig:1359` | Skips the slot (outside the range) |
| `op_head_certain` -> `recovering_head` | `replica.zig:7045` | Not triggered: the faulty slot is left of the head |
| Repair with `get_prepare` | `replica.zig:3056` | No replica has X; repair starts only after a complete quorum |
| View-change retries (5 s status timeout) | `on_view_change_status_timeout` | Next view, same votes |
| Restart | `Journal.recover` | Slot stays faulty; `recover_fix` can overwrite the old header with a reserved one (`journal.zig:1292-1297` copies the reserved in-memory header over the invalidated one), which destroys the evidence that X was torn |
| `tigerbeetle recover` | `docs/operating/recovering.md` | "requires the cluster to be healthy and capable of view-changing" |

### Match with the counterexample

`spec/output/MC_hunt_wal_recovery_below_live.bfs1.out`: states 94-95 are the power loss at R1 and R2
(op 7 torn, op 8 intact); 97 and 100 are the restarts (slot of op 7 faulty); 101-102 are votes with op 7
blank, nack=false, present=false; 103 is the vote of R0, which never received op 7; 104 is stuttering.

## Step 2: Developer knowledge

- **PR #2345** (merged 2024-09-27, introduced the current `torn_prepares`), review thread on
  `src/vsr/journal.zig`, 2024-09-26:
  - sentientwaffle: "Suppose two prepares are being prepared concurrently: op=X, which is 1MiB, and
    op=X+1, which is 1KiB. Op=X+1 finishes successfully, but before op=X is done writing we crash,
    tearing the prepare write."
  - chaitanyabhandari: "in this case couldn't we just let op=X be fixed using our regular repair protocol
    (since our head op is going to be set to op=X+1 anyway [...])?"
  - sentientwaffle: "Ahh, I see, recover-torn-prepares job is just to prevent `recovering_head`!"

  So the exact single-replica layout was discussed and left to repair. The thread does not consider the
  same op being torn on several replicas, where repair has no source.
- **PR #3901** "vsr: revisit torn prepares logic" (open, draft, 2026-07-26, commit "vsr: torn prepares
  v2"): removes the `op_max` range from `torn_prepares`, so torn slots below the head are truncated too.
  It has no description, tests, comments or reviews, and does not name a consequence.
  Diff saved as `pr3901.diff`.
- **PR #605** (merged 2023) defines the states: "deadlocked" is logged when there is "too much corruption
  to nack, but no one has the header".
- **Test `Cluster: view-change: JV, 2/3 faulty header stall`** (`src/vsr/replica_test.zig:881`) asserts a
  deadlock when op 2 is corrupt at two of three replicas. There op 2 was **committed**, both redundant
  headers name op 2, and stalling is needed for safety. Here the op was never acknowledged and the
  redundant headers show it. The test does not cover this layout.
- **VOPR**: `core_missing_prepare` (`src/vopr.zig:1017`) accepts a stuck cluster as "correlated faults"
  when an uncommitted op is missing at a nack quorum of replicas, so the simulator can excuse this state.
- **Documentation**: `docs/concepts/safety.md`: the cluster uses Protocol-Aware Recovery "to remain
  available unless the data gets corrupted on every single replica". `docs/operating/cluster.md`: "All 6
  replicas may be within the same data center". No document says that a power loss at several replicas may
  leave a cluster permanently unavailable.

## Step 3: Known status

Searched the upstream tracker (issues and PRs, any state) by function name, layout, log message and
symptom: torn prepare/write, `torn_prepares`, deadlocked, `complete_invalid`, awaiting repair, view change
stuck, power loss/outage/failure, `recovering_head`, cannot recover, `journal_iops_write_max`. Also `git
log`/`git blame` on the site, code comments, docs and tests.

- The root cause (range restriction in `torn_prepares`) has an open, unmerged change: PR #3901.
- The single-replica layout is described in the review of PR #2345.
- No report describes the consequence (permanent loss of availability when the op is torn on several
  replicas).

The finding has a real counterexample, so the code-review x known pre-filter does not apply. Whether
PR #3901 really covers this layout is to be tested in Phase 2 before the novelty is settled (result: it does,
see "Novelty" at the end).

# Phase 2 record

Script: `repro/test_bugMC-3_powerloss.py`. Unmodified binaries, official Python client 0.18.2, data files on
an emulated disk (FUSE, no root). The disk persists the sectors of a write in order and acknowledges a write
only when it is complete. One power loss hits all replicas at the same moment (SIGKILL plus a stop of the
disk). Then the power stays on.

**A refinement of the root cause found here.** `set_header_as_dirty` (`journal.zig:1779`) replaces the old
header in memory by a reserved one when a new prepare takes over the slot. The next header write in the same
4 KiB sector (16 slots) puts the reserved header on disk. So a torn op below an intact one has two variants:

- the old header is still on disk (this finding: the proof exists, only the range check ignores it);
- the header is already reserved (a separate obstacle; removing the range check would not help).

Only stuck clusters that would recover if the slots with a valid old header were nacked are counted for this
finding. The script computes this from `inspect wal` for every trial.

| Batch (final script) | Binary | Stuck | This finding is the cause | Log |
|---|---|---|---|---|
| Random cut (Level 0) | HEAD | 17/208 | 7/208 | `logs/random-part1.txt`, `logs/random-part2.txt` |
| Timed cut (Level 1) | HEAD | 12/12 | 12/12 | `logs/timed.txt` |
| Timed cut (Level 1) | official 0.18.2 | 4/4 | 4/4 | `logs/timed-official-0.18.2.txt` |
| Timed cut, 6 replicas (Level 1) | HEAD | 4/4 | 4/4 | `logs/timed-6-replicas.txt` |
| Timed cut, new empty scratch directory (Level 1) | HEAD | 2/3 | 2/3 | `logs/timed-empty-scratch.txt` |
| Negative control: newest op torn | HEAD | 0/12 | - | `logs/tail.txt` |

Trial 4002 of the last timed batch recovered, as predicted from the disks: replica 2 had an intact copy of the
older op. The script records completed writes only from the moment when it starts to wait for the layout, so it
does not see a copy that was completed just before. The disks and the outcome are reported correctly.

- Prediction from the disks versus observation: equal in 242 of 243 trials. The exception (random trial 59) was
  an error in my rule: a replica in `recovering_head` does not vote, but it can serve its intact copy. With the
  corrected rule the replay of its images is predicted correctly (`recovers`).
- Permanence: each stuck cluster was observed for 65 s (13 x the 5 s view-change timeout) and for 20 s after a
  second restart. Views and timers advance; no quorum is ever usable. `tigerbeetle recover` for one replica did
  not finish in 45 s (`logs/recover-command.txt`).
- The first restart replaces the old header by a reserved one (`logs/replay-1001-second-start.txt`,
  `logs/replay-64-second-start.txt`).

Earlier versions of the script are superseded (`logs/superseded/`). Stuck because of this finding: random cut
0/16 (light load), 2/64 (trials 2 and 35), 1/117 (trial 63; three more trials are invalid); timed cut 7/10 and
12/12. Trials 2, 35 and 63 recover with the patch below. The defects of these
script versions: random TCP ports on
127.0.0.1 collided between parallel clusters (3 trials), the vote table stopped at the newest intact op, and a
request from before the cut could in principle reach the disk after it. One trial there (timed-v1, 205)
recovered against the prediction; its logs were not kept, so the reason is not known. No such case occurred in
the 243 trials of the final script.

## Test of the upstream patch (PR #3901, `pr3901.diff`)

Built in the isolated worktree with `zig build -Drelease`. A build of the unpatched worktree is byte-identical to
the tested HEAD binary. The patched binary was started on copies of the data files that the trials saved right after
the power loss, before any restart (`logs/pr3901-summary.txt`, 65 s of observation):

| Data files | Recovered with the patch |
|---|---|
| Stuck because of this finding (12 timed, 10 random) | 22/22, after 7 to 21 s |
| Stuck because the old header was already reserved (random 76, 143, 183) | 0/3 |
| Started once with the current binary, then with the patched one (timed 1001, 1004, random 64) | 0/3 |

So the range check is a necessary cause in the 22 cases. The patch has to be installed before the power loss, because
the first start of the current binary destroys the old headers.

In-tree regression test (`regression_test.diff`, `src/vsr/replica_test.zig`): the simulator delays the write of op X,
completes X+1 and crashes all replicas, so its own crash model tears X. No disk state is written by hand.

| Test run (`zig build test:unit -Drelease -- ...`) | aea893f0 | with the patch |
|---|---|---|
| New test | fails: `expected .view_change, found .normal` | passes |
| All `Cluster:` tests including the new one | 63 pass, 1 fails (the new one) | 64 pass |

A scratch copy of the test with `marks.check("quorum received, deadlocked")` hits the mark on the unpatched code, so
the test fails for the right reason. Logs: `logs/in-tree-test/`. Not run: the fuzzers and the VOPR with the patch.

## Comparison with the counterexample (timed trial 1001)

| Step | Counterexample | Trial 1001 |
|---|---|---|
| Two concurrent prepares; replica 0 receives neither | states up to 93 (ops 7 and 8) | ops 1554 and 1555; the newest op of replica 0 is 1553 |
| Power loss tears the older one at replicas 1 and 2 | 94, 95 | 614400 and 696320 of 1048576 bytes persisted; op 1555 intact |
| Restart: the slot stays faulty | 97, 100 | `recovered slot=0530 label=@C decision=vsr` |
| The old header is replaced | 99, 101 | header in slot 530 changes from op 530 to reserved |
| Votes: the older op is blank | 102 | `op=1554 ... nack=false present=false type=blank` from replicas 1 and 2 |
| Vote of replica 0 up to the op before | 103 | `replica=0 ... op=1553` |
| No view starts, forever | 104 (stuttering) | `quorum received, deadlocked` in views 3 to 18 |

## Novelty

PARTIALLY KNOWN. Known: the range restriction, which the open draft PR #3901 removes without describing a trigger or a
failure; and the layout on a single replica, which the review of PR #2345 left to repair. New: with the layout on several
replicas repair has no source and the cluster stays unavailable, and one start of the current binary makes the patch
ineffective.

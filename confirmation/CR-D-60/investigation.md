# Investigation: the simulator aborts while it diagnoses a stuck cluster

Finding CR-D-60, code review, `src/vopr.zig:1102`.
Source: commit `aea893f0298328321d57015d84717082358c2d2d` (upstream `main` on 2026-12-24).
Sections 1-5 are evidence only. Section 6 is the reproduction record.

## 1. Code audit

### The cited check

`src/vopr.zig:1094-1107`, in `Simulator.core_missing_prepare`:

```zig
for (cluster_op_repair_min..cluster_op_head + 1) |op| {
    if (op > cluster_commit_max) {
        if (uncommitted_headers[op % pipeline_max] == null) {
            // We can only be missing an uncommitted *header* (and be unable to nack it)
            // if at least one replica was reformatted.
            var core_replicas = simulator.core.iterate();
            while (core_replicas.next()) |replica| {
                if (simulator.replica_reformats.is_set(replica)) break;
            } else unreachable;

            return op;
        }
    }
}
```

The simulator only builds in Debug and ReleaseSafe (`src/vopr.zig:139`), so `unreachable` always panics.

### Call chain

`main` is the only caller of `cluster_recoverable`:

1. Request phase, `src/vopr.zig:280-298`: random faults. It ends when all requests are answered, or after
   40,000,000 ticks without a reply (`:83`).
2. `src/vopr.zig:323-341`: choice of the core, i.e. the replicas that must recover. It is a random subset
   with at least a view-change quorum if all requests were answered, else all replicas.
3. `transition_to_liveness_mode`, `:902-931`: restarts core replicas without faults, heals the network
   inside the core, and disables crashes and restarts. A replica outside the core that is down stays down.
4. Up to 10,000,000 ticks (`:84`, `:345-352`) for the core to converge.
5. If it did not, `cluster_recoverable` (`:355`, `:874-892`) decides whether the cluster is stuck for a good
   reason. If so it logs `no liveness, op={} is not available in core` (`:880`) and the run counts as passed
   (`:380`). If not, the run fails with `no state convergence` (`:359`).

### Which headers the diagnosis sees

`core_missing_prepare` reads the headers of uncommitted ops (`:1050-1092`) only from replicas that
`core_repairable_replica` accepts (`:988-1008`). It skips replicas outside the core and replicas in status
`recovering_head`. The header of an op is therefore null if only such replicas know it.

### How a header becomes unknown without a reformat

- A write that was in flight when a replica crashed is torn (`src/testing/storage.zig:281-305`). A sector may
  also have been corrupted on disk.
- On restart, a corrupt prepare gets the decision `.vsr` (`src/vsr/journal.zig:2327-2329`). The journal then
  replaces the header by a reserved one and leaves the slot faulty (`:1538-1542`).
- In a view change a replica only nacks an op if it has no header **and** the slot is not faulty
  (`src/vsr/replica.zig:8877-8880`). So this replica neither presents nor nacks the op.
- With three replicas the nack quorum is 2 (`src/vsr.zig:1246`, `:1280`). One nack, from a replica that never
  received the op, is not enough, so the view change waits: `awaiting_repair`, or `complete_invalid` once all
  replicas have voted (`src/vsr/replica.zig:11991-12005`).

That is the correct behaviour of the protocol, because the op may have been committed. It contradicts the
comment at `src/vopr.zig:1097-1098`.

## 2. Reachability

Every event needed is one the simulator generates by itself with its default options (`src/vopr.zig:476-522`):
crashes (2 in 10,000,000 per tick, ten times that while writes are pending, `:1538-1539`), restarts (2 in
1,000,000 per tick), torn writes (80-100 % of the pending writes), disk faults, partitions, packet loss.

Two sequences reach the check with three replicas A, B, C. C is partitioned and never receives op X.

- **corrupt**: B holds X on a corrupt sector, and finds out when it restarts. Then A crashes. The client still
  receives the last reply, so the simulator chooses a random core. If the core is {B, C}, A stays down for
  good. B has a faulty slot, C nacks, and nobody left knows the header of X.
- **torn**: B crashes while it writes X (X+1 is intact) and restarts. Then A crashes while it writes its log
  head and restarts in `recovering_head`. A knows the header but takes no part in view changes, and the
  diagnosis does not ask it.

### Safeguards, and why they do not prevent it

| Safeguard | Effect |
|---|---|
| Restart rule `fault`, `src/vopr.zig:1567-1595` | A restarting replica only sees its torn writes if a view-change quorum of *other* replicas is up. So **one power loss of the whole cluster does not reach the check**. The crashes have to be staggered. |
| Reformat chance, `:1583-1593` | In 30 % of those restarts the replica is reformatted instead, and the check is satisfied. |
| `ClusterFaultAtlas`, `src/testing/storage.zig:13-19` | Keeps at least one valid copy of every log entry with respect to disk faults. Torn writes are exempt by design, and the valid copy may be on a replica that crashed for good. |
| Later crashes in the request phase | End the **torn** state if the phase is long enough: a later restart with `fault=false` repairs the redundant headers (`:1625-1646`), or a replica is reformatted. See section 6, "Partial mask". |
| None in liveness mode | There are no crashes in this phase, so nothing ends the **corrupt** state. |

## 3. What the developers know

- The check and its comment were added by `18254ac9efdc4f7a897079016882e45d38909e46` (2025-05-27, "Test: Add
  VOPR/replica_test reformatting", PR #2996). Before that the function unwrapped the header with `.?`, so the
  assumption that some core replica knows it goes back to `20710a086` / `485051fa5` (March 2025, PR #2797).
- The project's own replica tests create this state without a reformat:
  - `src/vsr/replica_test.zig:846-879`: "R0 never received op=3 (it had already crashed), so it nacks. R1 did
    receive op=3, but upon recovering its WAL, it was corrupt, so it cannot nack." Expected log:
    `quorum received, awaiting repair`.
  - `src/vsr/replica_test.zig:881-900`: the same op is corrupt on two of three replicas. Expected log:
    `quorum received, deadlocked`.
- `src/vopr.zig:1015-1016`: "When generating a FaultAtlas, we don't try to protect core from excessive errors.
  Instead, if the core gets stuck, we verify that this is indeed due to storage faults."
- PR #2103 (2024): "if the cluster gets stuck, we carefully check that the cluster is stuck for a good reason."
- PR #2797 (2025-03-05) describes the end state of **torn** at stock rates, before the check existed, seed
  9161948212551073841: "an uncommitted prepare is missing on more than a nack quorum of replicas (it is
  corrupted on R2, was never replicated to R0, and R1 goes into recovering_head state)".
- The developers treat an abort of this diagnosis on a correctly stuck cluster as a bug: PR #3078 is titled
  "VOPR: Fix false positive uncommitted header mismatch" and was found by their continuous fuzzing.

## 4. Prior reports

Searched: the GitHub tracker (issues and pull requests, any state), the git history of `src/vopr.zig`, comments
and docs in the source, and the web. The local findings registry had no match.

- Positive control: `core_missing_prepare` returns 18 issues and pull requests. All were read or dated; those
  before March 2025 predate the function's header logic.
- No hits: `core_missing_prepare unreachable`, `missing uncommitted header reformatted`, `vopr unreachable
  cluster_recoverable`, `vopr torn prepare quorum awaiting repair`, `replica_reformats`, `"replica was
  reformatted"`, `vopr reformat unreachable`, `vopr nack header`, `vopr crash diagnosis`.
- `"awaiting repair"` after 2025-05-27 only returns #3078.

Reports about the same function aborting instead of reporting a stuck cluster:

| Report | What it says | Relation |
|---|---|---|
| [Comments](https://github.com/tigerbeetle/tigerbeetle/pull/2957#issuecomment-2886836420) of 2025-05-15 and 2025-05-16 in PR #2957, seed 12126348985487966327 | "a crash in the `core_missing_prepare` logic for handling uncommitted headers": `attempt to use null value`, because no replica had a header for op 144. Cause: the cluster's head was taken from a replica with an older `log_view`, so op 144 had already been truncated. | Same outcome, other trigger. Fixed by `2a8870df9`, which is in the tested revision. |
| PR #3078 (2025-07-09) | "we panic because we find two different versions of an uncommitted header" while "the core is (correctly) stuck unable to complete a view change (`quorum received, awaiting repair`)". | Same outcome, other trigger. Fixed by `0c95e0fb9`, which is in the tested revision. |

Neither covers an op that really was lost, nor the check at `src/vopr.zig:1102`, which is unchanged since it
was added. **Novelty: PARTIALLY KNOWN**, by the rule "the same wrong outcome has several trigger paths, and an
existing report covers another path". It is not KNOWN, so the pre-filter does not apply.

Limits: the project's database of failing fuzz seeds (`tigerbeetle/devhubdb`) is not public (404), so I could
not check whether their fuzzers have already hit this line.

## 5. Consequence

A run that should pass aborts. In a release build, which CI uses (`build.zig:678-688`), the compiler merges
identical panics and the trace names an unrelated line, `std/posix.zig:685:13 ... in main`. Only test code is
affected. Servers do not contain this function.

## 6. Reproduction record

Files in `repro/`: `test_bugCR-D-60_lost_op_aborts_diagnosis.py` (test), `test_bugCR-D-60_schedule.zig`
(schedule, compiled into a private clone), `test_bugCR-D-60_lost_op_aborts_diagnosis.log` (output of the last
run). All counts with their flags and seeds: `logs/batches.log`.

### Level 0, public interface: not triggered

Unmodified simulator, release build, stock fault rates: 0 panics in 21 + 136 + 452 = 609 finished runs.

### Level 1, controlled timing: triggered

The schedule only chooses the ticks at which the simulator's own random events fire. It crashes a replica with
the same call as `tick_crash_up` and only when that replica's stability countdown has expired. It restarts one
by making the random draw in `tick_crash_down` succeed. Partitions come from the packet simulator, replies are
lost by setting its loss rate for single ticks. The `fault` rule, the reformat chance, torn and corrupt
sectors, latencies and the core stay random. After the last event nothing is controlled. Everything after
`main()` in `src/vopr.zig` is byte-identical to the original, which the test checks. All line numbers are
unchanged.

A trial is a run in which the whole event sequence completed. In most seeds the schedule gives up earlier,
because the seed's random choices do not fit, and nothing is tested.

| Batch, delivered schedule, every seed in the range | Panics / trials |
|---|---|
| torn, seeds 1-2289 | 5/7 |
| torn, seeds 3000-7137 | 4/10 |
| corrupt, seeds 1-4179 | 0/4 |
| corrupt, seeds 20000-25784 | 1/4 |
| corrupt, seeds 50000-54530 | 0/5 |
| torn, the nine panicking seeds at the default limits | 0/9 |

The corrupt batches use the default request limit and `--ticks-max-convergence=300000`. The first two torn
batches also use `--ticks-max-requests=20000`. In the trials without a panic the cluster recovered, or the
diagnosis reported the lost op, because a replica it asks still knew the header (1911), the replicas knew that
the op was committed (24702), or a replica had been reformatted (52645, 1331 and 3915 at the default limits).

All ten panicking seeds (torn 693, 707, 1144, 1331, 1545, 3548, 3915, 4880, 4883; corrupt 23469) were run again:

- They stay stuck for 1,000,000 ticks (693, 707, 1144), 3,000,000 ticks (the other torn seeds) or the default
  10,000,000 ticks (23469). The view number keeps growing, so timers and view changes run.
- A debug build gives the same three frames each time: `vopr.zig:1102:28 in core_missing_prepare <-
  vopr.zig:879:54 in cluster_recoverable <- vopr.zig:355:50 in main`.
- No replica had been reformatted. In the replicas that the diagnosis asks, the header is unknown, and one of
  them has a faulty slot.
- With the suggested fix each run prints `no liveness, op=N is not available in core` and passes.

In seed 4883 the slot of the lost op is faulty on two of three replicas, i.e. on a replication quorum. This is
the trigger described in the finding. The other seeds show that one unreadable copy is enough.

Levels 2 and 3 were not needed.

### Controls

- Same seed without a schedule (23469): PASSED (23988 ticks).
- Schedule torn, but a replica that the diagnosis asks still knows the header (1911): reported, PASSED
  (1024048 ticks).
- Schedule corrupt, but the remaining replicas know that the op is committed (24702): reported, PASSED
  (1017098 ticks). For committed ops the diagnosis uses the simulator's own record (`src/vopr.zig:1124`).
- Same seeds with the fix: reported, PASSED.

### Partial mask

The torn sequence does not abort at the default limits: 0 of 9. The request phase lasts at least 40,000,000
ticks without a reply, and a later random crash changed the state in every run. Seven runs recovered and passed
after 0.9 to 6.1 million ticks. In two (1331, 3915) a replica was reformatted later, so the diagnosis reported
the lost op. This sequence needs a shorter `--ticks-max-requests`.

The corrupt sequence has no such way out, because all requests are answered and the simulator goes straight to
liveness mode. Seed 23469 aborts with the default limits.

### Not counted

- Seed 701067 (raised crash rates) and seed 484 (unmodified simulator, `--ticks-max-requests=20000
  --ticks-max-convergence=100000`) panic at the same line, but only with my short limits. Both pass with longer
  ones, 484 with 1,000,000 ticks (143,342 used). There the cluster was only slow. In seed 484 all replicas know
  the header, but a new primary is in the middle of a repair and the diagnosis reads its older durable headers.
  The suggested fix does not cover that case.
- Older versions of the schedule on the same seed ranges: see `logs/batches.log`, section 5.

### Full logs in `logs/`

- `corrupt_23469_release_default_limits.log`, `corrupt_23469_debug.log`, `corrupt_23469_with_fix.log`
- `torn_4883_release.log`, `torn_4883_debug.log`
- `batches.log`

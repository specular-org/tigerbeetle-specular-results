# MC-2: investigation record

Source: commit `aea893f0298328321d57015d84717082358c2d2d` (0.18.2). `src/vsr/journal.zig` is byte-identical to
upstream `main` at the time of writing, so the behaviour is unfixed upstream.

## Phase 1: code

Call chain, all reachable from ordinary client requests plus one power loss:

1. `replica.on_prepare` -> `journal.set_header_as_dirty` (`src/vsr/journal.zig:1749`). For a slot that holds an
   entry of the previous wrap it sets `headers_redundant[slot]` to a VALID reserved header (`:1779`).
2. `write_prepare` starts the 1 MiB prepare write (`:1789`).
3. A prepare in the same 16-header sector finishes; `write_prepare_header` (`:1856`) copies the whole sector
   from `headers_redundant` (`header_sector`, `:2122`) and writes it. The queued op's entry is now `reserved` on disk.
4. Power loss while the queued prepare is half written.
5. Recovery: valid reserved header + corrupt prepare = case `@B` (`:2328`), decision `vsr`.
   `torn_prepares` (`:1359`) returns nothing as soon as it meets a reserved header above `op_max` (`:1455`).
6. `op_head_certain` finds the faulty slot above the head -> `recovering_head` (`src/vsr/replica.zig:891-896`, `:7044`).
7. In that status `exit_view` (`:6834`), `join_view` (`:6907`), `get_view` and client requests (`:6302`) are all
   ignored. The only way out is a `view` message from a normal primary, which needs a view-change quorum. With two of
   three replicas in that state there is no quorum, so there is no primary, so there is no `view` message.

New log (the first 1024 ops of a cluster): every slot still has the valid reserved header that `tigerbeetle format` wrote.
Steps 1 to 3 are then not needed. ANY prepare torn by the power loss is case `@B`, with a single client and without a
neighbouring write. So the exception at `:1455` is the defect; the reset at `:1779` only extends it to logs that have wrapped.

Safeguards checked: none intervenes. WAL repair needs a running view. Restarting reads the same disks.
`tigerbeetle recover` needs a cluster that commits. The simulator (VOPR) does not report it, because it un-tears writes
for replicas needed for a quorum (`src/vopr.zig:1567-1596`) and accepts "no quorum of core replicas" as a legitimate stop.

Developer intent: `torn_prepares` says "These torn prepares must be truncated to ensure that the replica doesn't start
up in recovering_head", and that a fault above `op_max` is a torn prepare if the redundant header is valid and the
prepare corrupt. The reserved-header exception is justified (`:1449-1454`) only by a slot found corrupt at an earlier
startup. Such slots have been written with an INVALID header since 933740d8a (May 2022; today `:1574`, checksum = 0). They
only become reserved once they are removed as "precedes the checkpoint, or was truncated" (`src/vsr/replica.zig:8350`), i.e.
when their content is no longer needed. The table comment (`:1279`) says that torn prepares of case `@B`, which is by
definition a reserved header, are refined too. The code never does that.

History: 87cb2cbff (PR #2345, 0.16.4) introduced the truncation of torn prepares and the exception. ed329c5c2 (PR #2653,
17 Jan 2025, first release 0.16.25) added the reset at `:1779`. Before it, the sibling's header write carried the
previous wrap's header and the torn write was truncated, so for a wrapped log this is a regression. For a new log the
exception of 0.16.4 is enough. (Its commit message says that the
entry is set "to an invalid header"; the code sets a valid reserved one. Either makes `torn_prepares` give up.)

Prior reports: see `search/`. No issue or PR describes this trigger. PR #3901 (open draft, no description) edits the same
function but leaves the slot faulty (`continue` instead of `return`). Tested below: it does not help here.

## Phase 2: reproduction, level 0

`repro/test_bugMC-2_power_loss.py` + `repro/test_bugMC-2_disk.c`: unmodified release binary (sha256
76cd14134f580702dad142dbb4326723efcb8ab65a8a819f37fc0ac5f60930f4), real clients, a FUSE disk that only
acknowledges persisted writes and can lose power. Cut instants are uniformly random. "Wrapped": the log has already
wrapped once (more than 1024 ops). "New": the cluster was just formatted (`--first-wrap`).

| batch | replicas | clients | log | disk | clusters dead | replicas that gave up |
|---|---|---|---|---|---|---|
| b2 | 3 | 8 | wrapped | 500 MiB/s, 0.1 ms | 0/4 | 0/12 |
| rate500 | 3 | 8 | wrapped | 500 MiB/s, 0.1 ms | 0/40 | 0/120 |
| b3 | 3 | 8 | wrapped | 125 MiB/s, 1 ms | 4/8 | 11/24 |
| long | 3 | 8 | wrapped | 125 MiB/s, 1 ms | 5/8 | 14/24 |
| rate125 | 3 | 8 | wrapped | 125 MiB/s, 1 ms | 8/24 | 26/72 |
| final | 3 | 8 | wrapped | 125 MiB/s, 1 ms | 4/8 | 12/24 |
| solo0 | 1 | 8 | wrapped | 125 MiB/s, 1 ms | 3/8 (WALCorrupt, the process exits) | 3/8 |
| finalsolo | 1 | 8 | wrapped | 125 MiB/s, 1 ms | 5/8 (WALCorrupt, the process exits) | 5/8 |
| solorestart | 1 | 8 | wrapped | 125 MiB/s, 1 ms | 8/8 (WALCorrupt, the process exits) | 8/8 |
| firstwrap1 | 3 | 1 | new | 125 MiB/s, 1 ms | 3/8 | 11/24 |
| firstwrapsolo | 1 | 1 | new | 125 MiB/s, 1 ms | 7/16 (WALCorrupt, the process exits) | 7/16 |
| solorestart-new | 1 | 1 | new | 125 MiB/s, 1 ms | 4/8 (WALCorrupt, the process exits) | 4/8 |
| firstwrap500 | 3 | 8 | new | 500 MiB/s, 0.1 ms | 6/40 | 28/120 |
| single125 (control: nothing is queued) | 3 | 1 | wrapped | 125 MiB/s, 1 ms | 0/16 | 2/48 |

Check over the raw results of all dead clusters: 110 replicas gave up (83 in clusters of three, 27 single ones). Every one of
them did so because of an `@B` slot whose prepare was being written at the cut and had never been acknowledged.

The firstwrap and solorestart batches ran the current version of the script, `final` and `finalsolo` ran
`evidence/driver-of-the-final-batches.py` (no `--first-wrap` yet), the others `evidence/driver-of-the-earlier-batches.py`.
Every dead cluster has the signature on at least two of three replicas (or on the only one).

- `long.log` prints 3/8 for the signature: the classifier then missed resets done by the first header write of the run.
  With the fixed classifier it is 5/8 (all dead clusters, and every replica that gave up in b3 and long), see
  `evidence/reclassify.txt`.
- Two earlier attempts produced no trials: a wrong check of the REPL output, and a deadlock in the driver's shutdown.
- Fraction of the load during which a cut would hit two disks at once (`evidence/exposure-*.txt`):
  mean 24% at 125 MiB/s, 0.2% at 500 MiB/s. The machine is shared and commits only 30-40 full batches/s.
- Liveness (`evidence/long-t006`, 75 s without faults, longest protocol timeout 10 s): replica 0 is normal, its
  exit_view timer fired 144 times, it sent 293 exit_view; replicas 1 and 2 ignored 146 each; replica 1 sent 361 get_view,
  replica 2 ignored 361; the client got no reply. This is the final state of the counterexample.
- Permanent: every dead cluster that was started a second time stayed dead (long 5/5, rate125 8/8, final 4/4,
  firstwrap1 3/3; single replica: solorestart 8/8, solorestart-new 4/4, WALCorrupt on both starts). `tigerbeetle recover`
  never completes (0/5).
- Cause: putting back only the replaced header entries, on the same disks, revives the clusters (long 5/5, final 4/4).
- Second route to the same state (`evidence/rate125-t007`, 1/16 survivors): recovery truncates a torn prepare but leaves
  it on disk, the next header write in that sector persists the reserved entry, and a later CLEAN restart kills
  the cluster. Also seen on replica 0 of `long-t006`.
- One replica that gives up is healed if the other two can start a view (b3 t000, rate125 t006 and t011). It is not always
  so: see the random test below, where the other two wait forever for the copy of an op that only the third one has.

## Phase 2: in-tree tests (isolated worktree, simulated disks and network)

`evidence/fix-and-tests.patch` adds five tests to `src/vsr/replica_test.zig` and candidate B to `src/vsr/journal.zig`.
Logs of the last run, each from a clean export: `evidence/tests/clean-export-<variant>.log`; full suite:
`evidence/tests/suite-*.log`. (`<variant>-{r1,r3,load}.log` are earlier runs of three of the tests.)

| variant | new log, R=1 | new log, R=3 | next to a written prepare, R=1 | the same, R=3 | random power losses, R=3 | full suite |
|---|---|---|---|---|---|---|
| unpatched | FAIL WALCorrupt | FAIL, no progress | FAIL WALCorrupt | FAIL, no progress | FAIL, no progress | only new tests fail |
| A: `set_header_as_dirty` keeps the previous wrap's header | FAIL WALCorrupt | FAIL, no progress | ok | ok | ok | not run |
| B: `torn_prepares` accepts a valid reserved header | ok | ok | ok | ok | ok | 264/264 |
| draft PR #3901 | FAIL WALCorrupt | FAIL, no progress | FAIL WALCorrupt | FAIL, no progress | ok | not run |
| PR #3901 + B | ok | ok | ok | ok | ok | 262/262 (before the two new-log tests existed) |

- The random test stops at its first failure. Counted per seed (`evidence/tests/seeds/`, 16 clusters of three replicas, up to
  four random power losses each): unpatched 2/16 stuck (seeds 1 and 6), B 1/16 (seed 6), PR #3901 + B 0/16. Seed 1 is this
  finding. Seed 6 is NOT, see "Separate gap" below, so this finding accounts for 1/16.
- Random test on unpatched code (`evidence/tests/unpatched-load-last-view-change.txt`): only replica 0 gave up, because of a
  torn op next to a written one. Replicas 1 and 2 reach their view-change quorum, but op 41 is nacked by one of them and torn
  below the head of the other. Its only copy is on replica 0, so they stay in "quorum received, awaiting repair"
  (`src/vsr/replica.zig:11997-12002`, logged at `:2645`). PR #3901 passes this test because it lets replica 2 nack op 41.
- The existing test "WAL prepare corruption (R=3, corrupt right of head)" damages only the prepare of a slot with a valid
  reserved header and expects recovering_head. With B that prepare is truncated. The test now damages the header as well,
  like its sibling "recovering head: idle cluster".

## Phase 2: level 0 with patched binaries (same profile and seeds as rate125 and solo0)

| binary | 3 replicas: dead | dead at a later clean restart | 1 replica: dead |
|---|---|---|---|
| unpatched (rate125, solo0) | 8/24 | 1/16 | 3/8 |
| B (fixed125, fixedsolo) | 1/24 | 0/23 | 0/8 |
| PR #3901 + B (combined125, combinedsolo) | 0/24 | 0/24 | 0/8 |

- Started on copies of the disks on which the unpatched binary was stuck, B serves requests in every case: final 4/4,
  finalsolo 5/5, firstwrap1 3/3, firstwrapsolo 7/7, firstwrap500 6/6, solorestart 8/8, solorestart-new 4/4 (37/37).
- The one dead cluster with B (`evidence/fixed125-t019`) has another cause, see the next section.
- Simulator (`vopr`, seeds 1000..1299, `evidence/tests/vopr.txt`): 300/300 exit 0 for unpatched, B, and PR #3901 + B.

## Separate gap, not part of this finding (present in the unpatched code, not fixed by B)

`torn_prepares` only examines slots above `op_max`, the newest op with an intact prepare or header
(`src/vsr/journal.zig:1369`). A torn, never acknowledged op BELOW `op_max` stays faulty: the replica can neither nack nor
supply it. No reserved header is involved (case `@C`). Two ways to get there:
- Two prepares are being written, the newer one lands completely, the older one is torn
  (`evidence/tests/seeds/seed6-separate-gap.txt`: op 48 torn, op 49 intact on two of three replicas; both variants recover
  the slots identically and wait in "quorum received, awaiting repair" for ever).
- A view change had truncated an op of an older view whose prepare is still intact on disk (`evidence/fixed125-t019`, op 1177 of
  view 2). `evidence/tests/separate-truncated-op.zig` shows it deterministically: unpatched, A and B fail, PR #3901 passes.
B only removes a bail-out, so it can only truncate more than before and does not make this worse. The combination with
PR #3901 passed everything that was run. The safety of PR #3901's own rule was not analysed here, only tested.

## Why accepting a valid reserved header is safe

- An op is acknowledged only after its own redundant header is on disk, and header writes of one sector are FIFO
  (`lock_sectors`), so an acknowledged op's header cannot be replaced by an older copy of the sector.
- `headers_redundant` becomes a valid reserved header only in `format` (never written), in `remove_entry` (truncated by a view change, or no longer
  needed), in `recover_slot` for `cut`/`cut_torn`, and in `set_header_as_dirty` in the branch that clears the faulty bit
  "+ nack this header". In all of them the running replica may already nack the op. Recovery then only repeats that.
- A slot that may hold an acknowledged prepare is written with an invalid header until it is repaired (since May 2022).

## Separate observation, not part of this finding

One replica, one client, newest op torn, test configuration: if that is op 232, the unpatched replica truncates the torn
prepare correctly and then hits `assert(op_min <= self.op_repair_min())` (`src/vsr/replica.zig:5987`). Ops 225 to 231 are fine,
later ones were not tried. Test and log: `evidence/tests/separate-assertion.zig`, `evidence/tests/separate-assertion-unpatched.log`.

# MC-1 investigation (Phase 1: evidence only, no verdict)

Source under test: tigerbeetle `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18), which is also the
head of upstream `main` on 2026-12-24.

## 0. Persistent findings lookup

`specular findings --work ... lookup --query recover_slots --query CommittedOpSurvives --query journal.zig`
returned `[]`. No historical record to reuse.

## 1. Code audit

### 1.1 The cited lines

| Site | What the code does |
|---|---|
| `src/vsr/journal.zig:1572-1577` (`recover_slot`) | `headers_redundant[slot] = headers[slot]`; if the slot is faulty, `headers_redundant[slot].checksum = 0; // Invalidate the checksum.`; then asserts `faulty.bit(slot) != headers_redundant[slot].valid_checksum()`. |
| `src/vsr/journal.zig:1289-1297` (`recover_slots`) | Calls `recover_slot` for every slot, then `stdx.copy_disjoint(.exact, Header.Prepare, journal.headers_redundant, journal.headers)`: ALL redundant headers are overwritten by `journal.headers`. For a faulty slot `journal.headers` holds a *valid* reserved header (decision `.vsr`, line 1522). The checksum-0 mark is lost. |
| `src/vsr/journal.zig:1690` (`recover_done`) | `assert(std.meta.eql(header.*, journal.headers_redundant[index]))`: codifies the state after the copy, for faulty slots too. |
| `src/vsr/journal.zig:2143-2163` (`header_sector`) | Copies 16 headers of `headers_redundant` into the sector to write. It writes an invalid header only if `headers_redundant[slot].checksum == 0`; it no longer looks at `faulty`. |
| `src/vsr/journal.zig:1609-1659` (`recover_fix`) | Runs at the end of every recovery that has a slot with decision `fix`; writes the whole sector. |
| `src/vsr/journal.zig:1818-1865` (`write_prepare_header`) | Writes the whole sector for every prepare that is journalled. |
| `src/vsr/replica.zig:8876-8880` (`send_join_view`) | `if (journal_header == null and !faulty) nacks.set(i);` "We don't have a prepare at all, and that's not due to a fault." |
| `src/vsr/replica.zig:11990-11995` (`quorum_headers`) | `if (nacks >= quorum_nack_prepare) { assert(op > op_head_min); break op - 1; }`: truncates. R=3: nack quorum is 2. |

### 1.2 Recovery decisions for the slot (table at `journal.zig:1206-1218`)

| On disk | Case | Decision |
|---|---|---|
| header X valid, prepare slot still reserved (first fill of the log) | `@K` | `vsr`: dirty + faulty (correct) |
| header X valid, prepare slot still has op X-1024 (log has wrapped) | `@N` | `vsr`: dirty + faulty (correct) |
| after a neighbour's header-sector write: header reserved, prepare reserved | `@L` | `nil`: clean, "legitimately reserved" |
| after a neighbour's header-sector write: header reserved, prepare X-1024 | `@G` | `fix`: loads op X-1024, clean |

### 1.3 Call chain from normal operation

`tigerbeetle start` -> `Replica.open` -> `journal.recover` -> `recover_slots` -> `recover_slot` ->
(copy) -> `recover_fix` -> `header_sector` -> disk. Runs on every start of a replica.
Then a view change: `transition_to_view_change_status` -> `send_join_view` -> (new primary) `on_join_view` ->
`JVQuorum.quorum_headers` -> `primary_set_log_from_join_view_messages` -> `set_op_and_commit_max` ->
`remove_entries_from`.

### 1.4 Trigger scenario constructed from the code

R=3, view 1, primary R1.
1. R0 is down or partitioned. Two clients have requests in flight: ops X and X+1, X+1 is prepared before X commits
   (so `prepare(X+1).commit < X`).
2. R2 writes prepare X (the disk loses that write but reports success), writes header X, sends prepare_ok.
   R1 commits X and replies to the client.
3. R2 crashes after prepare X+1 is on disk and before header X+1 is. R1 is lost as well.
4. R2 restarts: X -> `@K` vsr (faulty, right), X+1 -> `@G`/`@F` fix. `recover_fix` rewrites the header sector and
   stores a valid reserved header over X.
5. R2 and R0 run a view change: X has 1 nack (R0) and no copy -> "quorum received, awaiting repair" (right).
6. R2 restarts again: X -> `@L` nil (clean). R2 nacks X. 2 nacks -> X is truncated.

### 1.5 Safeguards seen (to be tested in Phase 2, not dismissed on)

- `op_head_certain` (`replica.zig:7044`): a faulty slot at or above the head sends the replica to `recovering_head`,
  where it cannot join a view change. Does not apply when an op above X is intact (X+1 here).
- WAL repair: if a replica that has X is reachable between the two restarts, X is fetched and the fault is gone.
- `commit_max` in the JoinView quorum: X is never truncated if some header in the quorum has `commit >= X`.
  Does not apply to ops of the pipeline that were prepared before X committed (up to 7).
- A JoinView of R1 in the quorum *before* R2's. R1 absent or slower: no protection.

## 2. Developer knowledge

### 2.1 Stated contract

- `docs/internals/vsr.md:218`: "Per PAR's CTRL Protocol, we do not nack corrupt entries, since they _might_ be the
  prepare being requested."
- `docs/ARCHITECTURE.md:561`: "participating replicas can positively state that they _never_ accepted a particular
  prepare."
- `src/vsr/journal.zig:1170-1171`: "When in doubt about whether a particular message was received, it must be marked as
  faulty to avoid nacking a prepare which was received then lost/misdirected/corrupted."
- `src/vsr/journal.zig:1176-1197`: "Redundant headers are written in batches. Slots that are marked faulty are written as
  invalid (zeroed). This ensures that if the replica crashes and recovers, the entries are still faulty rather than
  reserved. [...] 8! Journal recovery again - but now slot 8 is loaded *without* being marked faulty. So we may
  incorrectly nack slot 8's message." This names the same failure, as a hazard that the code prevents.
- `CHANGELOG.md:2716-2720` (#2996): "a newly-formatted replica may nack prepares which its previous incarnation acked --
  a correctness bug."

### 2.2 Fault model

- `docs/concepts/safety.md:59-75`: disks "misdirect IO"; "TigerBeetle assumes that its disk _will_ fail"; available
  "unless the data gets corrupted on every single replica".
- `src/vsr/journal.zig:270-280`: a faulty bit covers "a misdirected write". `@K` (2250): "the corresponding prepare was a
  lost or misdirected read or write".
- PR #2677: a misdirected write is "a 'lost write'" plus a write to another place. At most one per replica, "because
  double-faults are not covered by our fault model". This scenario has ONE storage fault, at one replica.
- `journal.zig:2239` (`@G`): "There is a risk of data loss in the case of 2 lost writes." Here there is one.

### 2.3 History of the site

- `933740d8a` (2022-06-02) "WAL: write faulty entries as corrupt. Ensure that faulty entries are still faulty after a
  crash/restart by writing their redundant headers as corrupt." `header_sector` tested `faulty.bit(slot)`.
- `cc4927e474` (2024-11-25) moved the bulk copy to its present place. Harmless then: `header_sector` still tested
  `faulty.bit(slot)`.
- `ed329c5c21` (2025-01-20, PR #2653, merged 2025-01-24) removed the test of `faulty.bit(slot)` and relied on
  "During journal recovery, initialize `headers_redundant` with invalid headers corresponding to faulty prepares."
  The bulk copy, a few lines after that initialization, undoes it. => regression.
- `ea47664c0c` (review of #2653) added the assertion of line 1576, which holds only until the copy.

### 2.4 Tests

- `src/vsr/replica_test.zig:650` "Cluster: repair: crash, corrupt committed pipeline op, repair it, view-change; dont
  nack": "B2 can nack op=4, but B1 *must not*." One restart only, and the prepare is corrupt instead of lost.
- The VOPR cannot reach the state: `src/testing/storage.zig:570-586` drops the misdirect fault of a WAL prepare as soon
  as the WAL header on disk does not match ("to avoid a double-fault in which the journal tries to `fix` the old
  prepare", `09f36e16f`, 2025-01-27, one week after #2653). The journal itself creates that mismatch from one fault.

## 3. Prior reports

Searched 2026-12-24, all states: issues and PRs of tigerbeetle/tigerbeetle for `headers_redundant`, `recover_slots`,
`recover_slot`, "redundant header(s)", "lost write", misdirect, nack, faulty slot, torn write, recovering_head,
committed op truncated, data loss, committed transfer lost; all issues with "journal" in the title; the files of all 19
open PRs; commit messages of all branches in the clone; the changelog; the Jepsen report on 0.16.11-0.16.30.
Copies are in `upstream/`.

- No report of the overwritten mark, of a replica that forgets a faulty slot after a second restart, or of a committed
  op truncated this way. Upstream `main` has the same `journal.zig` (0 lines of diff).
- PR #3901 (open draft, no description) edits `torn_prepares` only; it does not touch lines 1289-1297.
- Related, different trigger: comment by chaitanyabhandari in PR #2677 (2025-02-11): "a double misdirected fault to both
  the header and the prepare would lead us to *forget* a prepare that we've acked". Same wrong state, but two storage
  faults, which the maintainers put outside of their fault model.
- Related, different cause: #2767 / Jepsen: reformatting a replica makes it nack ops that it acknowledged.
- Jepsen restored snapshots of file chunks "to simulate lost writes" and reported no loss of this kind.

# Phase 2: reproduction

Test: `repro/test_bugMC-1_committed_transfer_lost.py`. Server: `/mnt/run/tigerbeetle/tigerbeetle`, version
65535.0.0+aea893f, ReleaseSafe, git_commit aea893f0298328321d57015d84717082358c2d2d, sha256
`76cd14134f580702dad142dbb4326723efcb8ab65a8a819f37fc0ac5f60930f4`, not modified. Three replicas on localhost, clients are
`tigerbeetle repl` sessions.

## Escalation ladder

| Level | What was done | Result |
|---|---|---|
| 0, public API | scenario `public_api`: 8 concurrent transfers, all acknowledged, crash of B and P, restarts of B (twice), N and P | 0 of 4 trials lost a transfer. A healthy disk keeps prepare X, so no slot is faulty. |
| 1, crash timing | scenario `crash_timing` (called `no_fault` in all1-all3): SIGSTOP/SIGCONT to form one burst, SIGKILL of B while header writes are pending | 0 of 7. Same reason. |
| 2, state injection | the same crashes, and the slot of prepare X on B gets back the bytes it held before the write (one lost write) | 21 of 21 completed trials lost acknowledged transfers: `lost_write` 9/9 (one of them on ext4 on a hard disk with direct I/O), `lost_write_wrapped` 6/6, `primary_paused` 6/6 |
| 3, source timing hook | not needed | - |

Controls with the same lost write: `one_restart` 0 of 7 lost, `no_header_rewrite` (two restarts, but no header-sector
write in between) 0 of 7 lost.

Trials that did not finish, all because of the test script: three early ones stopped before or during the first crash
(`try1`-`try3`, outputs deleted), `hdd1` hit a 13 s limit while B was reading its log from the busy disk, `all1`
`lost_write_wrapped` got stuck while filling the log, `all2` `primary_paused` stopped after the loss was visible
because P aborted again after its restart.

## The injected state is reachable

Counterexample `spec/output/MC_hunt_wal_recovery_committed.bfs1.out`, step to state 8: the prepare write of op 1 at R2 is
lost (`loseWrite` 0 -> 1), state 9: R2 writes the header and acknowledges. The bytes in the slot after the injection are
the bytes that a lost write leaves behind, and B did not read the slot between its write and its crash.
The code names this fault: `journal.zig:1170-1171` "received then lost/misdirected/corrupted", `:2250-2252` case `@K`.

## Mapping to the counterexample

| States | Model | Real run (`run/final1.out`, `lost_write`) |
|---|---|---|
| 2-7 | R1 prepares ops 1, 2, R2 receives them | P=R1 prepares ops 16-23, B=R2 receives them |
| 8-9 | R2 loses the write of prepare 1, writes header 1, acks | prepare 16 lost, header 16 on disk, prepare_ok sent |
| 10 | R1 commits op 1 | client gets `created` for op 16 |
| 11-13 | R1 crashes; R2 crashes with prepare 2 but not header 2 | P down; B crashes with prepares 18-23 but not their headers |
| 14, 16 | R2 recovers: slot 1 faulty, slot 2 fix; header sector written | slot 16 `@K` vsr, slots 18-23 `@G` fix; header 16 on disk is now a VALID reserved header |
| 17-18 | R2 restarts: slot 1 clean | slot 16 `@L` nil |
| 19 | R2 nacks op 1 | `replica 2: nack=true present=false` |
| 20 | R2 is the primary of view 2 and truncates op 1 | B is the primary of view 2, `lookup_transfers`: No transfers were found |

Violated property: the same (a committed op does not survive).

## Is the bad state permanent?

Yes. After the primary of view 1 is back, all three WALs hold another op 16 and the transfer cannot be found. Before
the second restart the damage could still be repaired: `one_restart` shows that B fetches the prepare as soon as P is
back.
If P was only suspended it aborts on the first View message of the new view (7 of 7 runs, `panic: reached unreachable
code` right after `on_view_set_journal: view=2 op=23..17 commit_max=17..17`), because the new log contradicts ops
that it has committed; in `all2` it aborted again after a restart (it had stored commit_max=18, the new head was op 17).

## Logs

`run/final1.out`, `run/final2.out`: complete outputs of the final script. `run/final1/<scenario>/replica<i>.log`: debug logs.
`run/hdd2.out`, `run/hdd2/`: ext4, direct I/O. `run/all1.out`-`all3.out`, `batch1.out`, `batch2.out`, `try4.out`: earlier versions
of the script. `run/all2_primary_paused/replica1.log`: P aborts twice.

# Phase 2b: the proposed fix

`fix.patch` (applied in `worktree/`, not committed):

- `recover_slots` no longer copies `journal.headers` over `journal.headers_redundant`. `recover_slot` has already set
  `headers_redundant[slot]` for every slot: equal to `headers[slot]`, or with checksum 0 if the slot is faulty.
- `recover_done` asserts that a faulty slot still has the checksum-0 mark (it asserted equality for all slots).
- New unit test in `src/vsr/replica_test.zig`: "Cluster: repair: lost prepare write of committed pipeline op, restart
  twice; dont nack".

| Check | Unpatched | Patched |
|---|---|---|
| New unit test | Fails at `replica_test.zig:756`, the first assertion after the SECOND restart: B1 has status `normal`, `view_change` was expected. The assertions after the first restart (749, 750) hold. | Passes |
| `zig build test:unit -- "Cluster:" "journal" "Journal" "vsr"` | not run | 105 of 105 pass |
| End-to-end script, one run of the 7 scenarios | the three fault scenarios lose transfers (runs above) | no transfer lost in any of the 7. Second recovery: slot 16 `@D` vsr, slot 32 `@D` vsr, op 1057 `@E` vsr (still faulty); no nack; the cluster waits for P and repairs the op when P is back |
| Simulator (`vopr`), 30 seeds, both state machines | seed 2002 only, 100 s | 29 seeds PASSED. Seed 2002 (`testing`) did not finish within 170 s. Its log is identical to the log of the unpatched simulator after 100 s (1141 lines), so the patch does not slow it down. |

The simulator runs only check for regressions. The guard in `src/testing/storage.zig:570-590` keeps the simulator from
producing this fault, with or without the patch.

A consequence of the patch: while P is down, the cluster of B and N stays in the view change ("awaiting repair") after
every restart of B, as it already does after the first restart. That is the documented behaviour for an op that might be
committed.

The comment at `journal.zig:1448-1455` (`87cb2cbff`, 2024-09-25: a reserved header can reach the disk for a corrupt slot
"with a write to a nearby header") is outdated with the patch. `torn_prepares` returns `.{}` for an invalid header as well
(line 1446), so its result does not change.

Outputs: `run/fix/unit_without_fix.out`, `unit_with_fix.out`, `unit_cluster_with_fix.out`, `e2e_fixed.out`, `e2e_fixed/`,
`vopr_fixed.out` (30 seeds, limit 45 s), `vopr_fixed_long.out` (the 6 seeds that hit that limit, limit 170 s), `vopr_2002/`.

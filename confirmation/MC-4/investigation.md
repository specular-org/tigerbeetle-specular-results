# MC-4: investigation record (evidence only)

Source: `confirmation/shared-worktree`, commit `aea893f0298328321d57015d84717082358c2d2d` (two merge
commits after release 0.18.2; `journal.zig`, `replica.zig` and `replica_format.zig` are identical to 0.18.2).
All line numbers refer to this commit.

Prior records: `specular findings lookup` for `ViewChangeCompletes`, `torn_prepares`,
`recovering_head` and `journal.zig` returned `[]`.

## 1. The counterexamples

Read with `confirmation/MC-4/tools/tracediff.py` (prints the state differences between steps).

`spec/output/MC_hunt_wal_recovery_live.bfs1.out`, 11 states, violates `ViewChangeCompletes`:

| State | Step | Effect |
|---|---|---|
| 2 | `MCPrepareAnonymous(1)` | r1, the primary of view 1, starts to write op 1 |
| 3 | `MCPowerLoss` | all replicas lose power |
| 4-6 | `MCPowerCrash(0/1/2)` | r1: the prepare in slot 1 is torn, its redundant header is still `reserved` |
| 7 | `MCPowerBack` | |
| 8 | `MCRestart(2)` | r2 is normal |
| 9 | `LiveSendExitView(2)` | r2 votes for a view change |
| 10 | `MCRestart(1)` | r1 is `recovering_head`, slot 1 is dirty and faulty |
| 11 | stuttering | r0 stays down, no view starts |

`spec/output/MC_hunt_wal_recovery_live.all.bfs1.out`, 14 states, violates
`ViewChangeCompletesWithAll`: all three replicas write op 1 when the power fails, it is torn on r1
(state 6) and r2 (state 7) and not on r0 (state 8). All three restart (states 10-12): r1 and r2 are
`recovering_head`, r0 is normal and votes (state 13). Nothing else can happen.

## 2. Code audit

### 2.1 Where the reserved header comes from

* `src/vsr/replica_format.zig:87` `queue_format_wal`: `tigerbeetle format` writes a header into every
  slot of both rings: `root` in slot 0, `reserved` in all others (lines 321-325).
* `src/vsr/replica_reformat.zig:7-8, 91-100`: `tigerbeetle recover` calls the same function. "The data
  file is identical to `tigerbeetle format`'s output *except* that `vsr_state.view` [...]". So a
  replica that was replaced in an old cluster also starts with a log full of reserved headers.
* A slot keeps this header until its first prepare has been written: until op 1023 for a new cluster,
  for one more log cycle (1024 ops) for a replaced replica.

### 2.2 The write path

`journal.zig:1789` `write_prepare` writes the prepare (up to 1 MiB) first. When this write is complete,
`write_prepare_header` (1856) writes the sector with the redundant header. When that is complete too,
`write_prepare_on_write_header` (1910) clears dirty/faulty and `write_prepare_release` (1973) calls
`replica.zig:11292` `write_prepare_callback`, which calls `send_prepare_ok`.

So a power loss during the first write leaves a corrupt prepare next to the old redundant header, and
this replica has never acknowledged the op.

### 2.3 Recovery

1. `journal.zig:1240` `recover_slots`: a valid reserved redundant header and a corrupt prepare is case
   `@B` (2328), decision `vsr` for one and for several replicas.
2. `journal.zig:1278` calls `torn_prepares` (1359) to turn torn prepares into `cut_torn`.
3. `journal.zig:1455`: `if (header_redundant_ok.?.operation == .reserved) return .{};` No slot is
   truncated at all.
4. `recover_slot` (1485), decision `vsr`: the slot stays dirty and faulty.
5. `replica.zig` `open()`:
   * one replica, line 869: `if (self.journal.faulty.count > 0) return error.WALCorrupt;` The server exits.
   * several replicas, lines 887-896: `op_head_certain()` (7044) finds the faulty slot in
     (op, op_prepare_max] and returns false. `transition_to_recovering_head_from_recovering_status()` (9961).

### 2.4 What a replica in `recovering_head` does not do

* `replica.zig:6834` (`ignore_exit_view_message`) and `6907` (`join_view`): it ignores all view-change
  messages and sends none. `on_exit_view` needs `quorum_view_change` votes: 2 of 2, 2 of 3, 4 of 6
  (`src/vsr.zig:1212`, test "quorums").
* Its only way out is `on_view` (2759): a `view` message from a primary with a certain log. This
  exists only if a view change completes, or if the old primary has not restarted.

### 2.5 Reachability

`tigerbeetle start` → `Replica.open` → `Journal.recover` → `recover_slots` → `torn_prepares`. Every start
runs this code. The state on disk needs: a data file whose log has not wrapped, a prepare of at least
two sectors (4 KiB each) in flight, and a power loss after its first sector and before its last
sector is durable. No read fault, no corruption at rest and no second write are needed.

If the first sector is not durable, the slot still has two valid reserved headers (case `@L`, `nil`) and
nothing goes wrong.

What can stop a write in the middle:

* With Direct I/O (always in production): a power loss, a reset or a kernel crash. Not a process
  crash: the kernel finishes a write that was submitted.
* Without Direct I/O (`--development` on tmpfs or on a file system that does not support it,
  `src/stdx/io/linux.zig:1515-1546`): also a killed process. The kernel copies the data page by page and
  stops at a fatal signal.

A short write is normal for the server: `src/storage.zig:464-467` submits the rest (`write.offset +=
bytes_written; write.buffer = write.buffer[bytes_written..];`).

### 2.6 Safeguards found, to be checked by the reproduction

| Safeguard | Expected effect |
|---|---|
| `torn_prepares` | made for this crash, returns early at line 1455 |
| `view` message from a primary | heals the replica if a view-change quorum of other replicas is healthy |
| the `exit_view` timeouts of healthy replicas | only repeat votes that are ignored |
| restarting | reads the same state from disk again |
| `tigerbeetle recover` | needs a cluster that can commit and change views (`docs/operating/recovering.md`) |

### 2.7 A second source of the reserved header (not part of this finding)

`journal.zig:1749` `set_header_as_dirty` resets the redundant header of a slot when an op is queued for it
(line 1779). If the write of a neighbouring header flushes this, a prepare that is torn afterwards
also lies next to a reserved header, in a log that has wrapped, too. This needs several ops in
flight. The controls of the reproduction therefore have only one op in flight.

## 3. Developer knowledge

### 3.1 Intent

* `journal.zig:1345-1347`: "The goal of this function is to identify all prepares that were torn while
  being appended to the log before a crash. These torn prepares must be truncated to ensure that the
  replica doesn't start up in recovering_head."
* `journal.zig:1449-1455`, the reason for the check: "2. Redundant header is set to .reserved. Could
  happen if: i. Slot was found corrupt on a previous startup, which set the header to reserved in
  memory. ii. Replica crashes *before* the corrupt slot was repaired, but *after* the reserved header
  was written to disk with a write to a nearby header (there are multiple headers in a single
  sector)". Formatting, which writes the same header into all slots, is not mentioned.
* `replica.zig:872-874`: "Solo replicas must increment their view after recovery. Otherwise, two different
  versions of an op could exist within a single view (the former version truncated as a torn write)."
  A single replica is expected to survive a torn write.
* `CHANGELOG.md:4735-4739` (0.16.4): "Reduce chance of `recovering_head` status by recovering from torn
  writes in the WAL. This improves the availability of the cluster, as `recovering_head` replicas
  cannot participate in consensus until after they repair."
* `docs/ARCHITECTURE.md:131-132`: "Data in TigerBeetle is stored on disk so power cycles are safe."
* `docs/start.md:67-69`, quick start with one replica: "There's intentionally no way to gracefully shut
  down a replica. You can `^C` it freely, and the data will be safe as long as the underlying storage
  functions correctly."
* `docs/operating/cluster.md`: a cluster of 6 "remains highly available [...] provided that at least 4/6
  machines have not failed (if the primary also failed and a new primary needs to be elected)".

### 3.2 History

* Until 0.16.3, `recover_torn_prepare` handled this case. Its doc: "the redundant header is reserved,
  and/or the op is at least a log cycle behind". Its code: `if (header.operation == .reserved) { // This
  is the first log cycle. // TODO Can we be more sure about this? [...] }`, and then it truncates.
* Commit `87cb2cbff` (2024-09-25, PR #2345 "vsr: handle multiple torn writes at the end of the WAL",
  merged 2024-09-27, first release 0.16.4) replaced it by `torn_prepares`, with the check above.
* Commit `688aeba9b`: decision=vsr "can lead to `!op_head_certain` → `status=recovering_head`, which
  deadlocks a `R=2` cluster."

### 3.3 Tests

* `src/vsr/replica_test.zig:76` "WAL prepare corruption (R=3, corrupt right of head)" corrupts a prepare
  of a fresh log on one replica and expects `recovering_head`. It is about corruption at rest. A
  torn write in the first log cycle leaves the same bytes on disk, and no test covers it.
* `src/vopr.zig:1579-1582`: "To improve VOPR utilization, try to prevent the replica from going into
  `.recovering_head` state if the replica is needed to form a quorum." It restarts such replicas
  without storage faults (1634 ff.), and `core_missing_quorum` (961) excuses clusters whose replicas
  are in `recovering_head`. The simulator does tear writes in a crash (`crash_fault_probability`
  80-100 %, `src/vopr.zig:485`, `src/testing/storage.zig:290`), but cannot report this outcome.

### 3.4 Upstream search (texts in `confirmation/MC-4/upstream/`)

Issues, pull requests (open, closed, merged) and commits were searched for: torn prepare, torn write,
torn_prepares, recover_torn_prepare, recovering_head (also with deadlock, stuck), op_head_certain,
WALCorrupt, WALInvalid, journal corrupt, reserved header, first log cycle, first wrap, power loss,
power outage, unavailable after restart. Also docs, CHANGELOG, tests and two web searches.
Repeated on 2026-12-24 for reports created after 2026-09-01: none.

* PR #2345, comment 2375297161 (2024-09-25): "we can get into recovering_head due to a fault in a prepare
  *along with* a read to a reserved redundant header. This could happen if: 1. Slot was found corrupt
  on a previous startup, which set the header to reserved in memory. 2. Replica crashes *before* the
  corrupt slot was repaired, but *after* the reserved header was written to disk [...] This is the
  only root cause that I've observed amongst all failures on that branch."
* PR #2217 (closed, not merged), "vopr: test that we always survive torn writes only scenario": "I have a
  hunch that the vopr might be overeager with disabling faults around recovering heads, lets check
  that we can survive torn writes only!" Closed because #2345 was merged.
* PR #3901 (open draft, 2026-07-26, no description), "vsr: revisit torn prepares logic": keeps the check
  (`if (header_redundant_ok.?.operation == .reserved) continue;`).
* Read, about other things: PRs #2866, #2103, #1987, #643, #605, #763, #791, #2653, #2350, #2677, issues
  #1727, #1783, #1787, #906, #3692.

Nobody reports that formatting creates the reserved headers, that every torn newest prepare of the
first log cycle is affected, or that 0.16.4 lost the handling of this case.

## 4. Known status

* Known: a torn or corrupt prepare next to a reserved header is not truncated and leads to
  `recovering_head`, if an earlier corruption of the slot had put the header there (PR #2345 comment,
  `journal.zig:1449`).
* Not known: the header is there in every slot of a formatted data file, so no earlier fault is needed;
  the regression; the outage that does not end; the single replica that does not start any more.

Class: PARTIALLY KNOWN. The finding has a real counterexample, so it goes to phase 2 in any case.

# Analysis Report: TigerBeetle replication

This is the audit trail behind [modeling-brief.md](modeling-brief.md) and [defect-ledger.json](defect-ledger.json): what was read, what
was found, how each finding was established, what was rejected and why, and how to repeat the experiments. For modeling, start with the
brief. Use this report to check a claim.

- **Source**: `tigerbeetle/tigerbeetle`, commit `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18, two commits after 0.18.2). The
  checkout was only read.
- **File names**: a name without a directory is in `src/vsr/`. All other paths start at the repository root. Line numbers are those of the
  commit above.
- **D-1 to D-60**: the defects of the ledger. § 4 has one entry for each.
- **Experiments**: source, scripts and logs are under `/mnt/run/tmp/ca/` on the analysis machine. This directory is neither in the
  repository nor next to this report, so copy it if it has to be kept. § 10 lists the commands.

**Contents**

1. [Results at a glance](#1-results-at-a-glance)
2. [Scope, method and coverage](#2-scope-method-and-coverage)
3. [System map](#3-system-map)
4. [Findings in detail](#4-findings-in-detail)
5. [Candidates examined and rejected](#5-candidates-examined-and-rejected)
6. [Bug history](#6-bug-history)
7. [Issues and pull requests](#7-issues-and-pull-requests)
8. [Testing gaps](#8-testing-gaps)
9. [Documentation that does not match the code](#9-documentation-that-does-not-match-the-code)
10. [How to repeat the experiments](#10-how-to-repeat-the-experiments)

Appendices: [A. Confirmed fixes](#appendix-a-confirmed-fixes), [B. Excluded commits](#appendix-b-excluded-commits),
[C. Open issues and pull requests](#appendix-c-open-issues-and-pull-requests), [D. Closed issues](#appendix-d-closed-issues),
[E. Test source for D-1](#appendix-e-test-source-for-d-1)

**Terms**

| Term | Meaning |
|---|---|
| WAL, slot | Write-ahead log, a ring of slots. A slot has a *prepare* (the message with the operation) and, in another area of the disk, a *redundant header* (a copy of the prepare's header). Sixteen redundant headers share one sector and are written together |
| dirty, faulty | Marks per slot. Dirty: the prepare is not on disk. Faulty: the slot may have held a prepare that was damaged or lost |
| nack | A replica's statement "I never acknowledged this op". With enough nacks the new primary deletes ("truncates") the op |
| `join_view`, `exit_view`, `view` | The messages DoViewChange, StartViewChange and StartView of Viewstamped Replication Revisited (VRR). Older commits call them DVC, SVC and SV |
| `log_view` | The last view whose log the replica has installed (v' in VRR) |
| `recovering_head` | Status of a replica that cannot tell after a restart what its last op was. It does not vote |
| Checkpoint, trigger | A checkpoint covers all ops up to op C. It is written when a later op, the trigger, commits |
| State sync | A replica that is too far behind installs a newer checkpoint instead of replaying the log |
| Pulse | An operation that the primary creates itself to let pending transfers expire |
| VOPR | The project's simulator, which runs a whole cluster in one process with injected faults |

---

## 1. Results at a glance

### 1.1 What matters most

- **Two defects can lose an operation that was already confirmed to the client.** In D-1, one lost disk write and two restarts are enough
  in a three-replica cluster. In D-5, a replica rebuilt with `tigerbeetle recover` in a cluster of five or six is contradicted by a vote it
  sent before its disk was lost. In both cases the project's own checker reports two different operations with the same number.
- **Three defects can stop a cluster although enough replicas are running.** D-2 and D-3 follow a power loss with several writes in flight
  and do not heal. D-4 needs only a badly timed crash and heals when the missing replica returns; it was fixed once (#1787), and the fix
  was later removed.
- **Two defects keep one replica from starting.** D-12 is an assertion that is always true with the test constants and always false with
  the production constants. D-6 hits replicas that were rebuilt after an upgrade of a young cluster.
- **Several documented guarantees do not hold in corner cases**: which clients are evicted (D-13, D-14), how operations are timestamped
  (D-15, by reading only), when a primary steps down (D-16 to D-19, by reading only), and what a "durable" checkpoint contains (D-7, D-10).
- **The simulator is unlikely to report most of these.** It avoids the fault behind D-1, gives all replicas the same clock, uses constants
  that hide D-12, and excuses clusters that are stuck for reasons it regards as unavoidable. § 8 lists the gaps.

No operation was executed twice, and no wrong reply was seen, in any experiment.

### 1.2 How the findings were established

| Level | Meaning | Number | Findings |
|---|---|---|---|
| Reproduced in a simulated cluster | Directed test with the project's own test cluster, all replicas in one process | 15 | D-1 to D-10, D-12 to D-14, D-22, D-43 |
| Reproduced with real processes or sockets | Release or debug binaries, the real client library, real TCP connections | 13 | D-23, D-24, D-27 to D-36, D-41 |
| Measured | Statistics over many simulator runs | 1 | D-39 |
| By reading | Code path traced, nothing executed | 31 | D-11, D-15 to D-21, D-25, D-26, D-37, D-38, D-40, D-42, D-44 to D-60 |

"By reading" means that the code path was traced and no protection was found, but nothing was executed. Such a finding can still turn out to
be unreachable.

All reproductions were carried out at least twice. The outcome was the same each time, except for one cut length in D-23 that depends on timing. The second time each test in the simulated cluster was built again from an empty local build cache, and the
real processes got new data files. Five additional experiments were done only once: the measurement for D-39, `aof recover` with two releases (D-30), the edited
production data file (D-12), the second and third checkpoint in D-6, and the control with a higher view in D-5.

### 1.3 All findings

"Known" refers to the project's issue tracker or to a comment in its source code.

| ID | Finding | Scenario | Category | Established | Known |
|---|---|---|---|---|---|
| [D-1](#d-1-a-damaged-log-slot-is-forgotten-after-a-second-restart) | A damaged log slot is forgotten after a second restart | 1 | protocol | simulated cluster | no |
| [D-2](#d-2-queueing-an-op-destroys-the-proof-that-it-was-torn) | Queueing an op destroys the proof that it was torn | 1 | protocol | simulated cluster | no |
| [D-3](#d-3-a-torn-op-below-an-intact-one-blocks-every-view-change) | A torn op below an intact one blocks every view change | 1 | protocol | simulated cluster | PR #3901 (open, not merged) fixes this layout but not D-2 |
| [D-4](#d-4-a-replica-that-crashes-between-two-log-writes-cannot-vote) | A replica that crashes between two log writes cannot vote | 1 | protocol | simulated cluster | #1376 (open) covers the non-voting `recovering_head`; #1787 reported this deadlock and is closed, but its fix (PR #1821) was removed by PR #2711 |
| [D-5](#d-5-a-vote-from-before-a-disk-loss-still-counts-after-recover) | A vote from before a disk loss still counts after `recover` | 2 | protocol | simulated cluster | no |
| [D-6](#d-6-recover-writes-the-wrong-release-into-the-new-data-file) | `recover` writes the wrong release into the new data file | — | low-level | simulated cluster | no |
| [D-7](#d-7-a-checkpoint-counts-as-durable-while-client-replies-are-missing) | A checkpoint counts as durable while client replies are missing | 3 | protocol | simulated cluster | no |
| [D-8](#d-8-one-unobtainable-reply-blocks-the-repair-of-all-others) | One unobtainable reply blocks the repair of all others | 3 | protocol | simulated cluster | no |
| [D-9](#d-9-a-reply-write-that-outlives-a-state-sync-stops-the-replica) | A reply write that outlives a state sync stops the replica | 3 | concurrency | simulated cluster | no |
| [D-10](#d-10-acknowledgments-after-a-state-sync-do-not-wait-for-all-checkpoint-blocks) | Acknowledgments after a state sync do not wait for all checkpoint blocks | 3 | protocol | simulated cluster | no |
| [D-11](#d-11-macos-synced-blocks-are-acknowledged-before-a-flush) | macOS: synced blocks are acknowledged before a flush | — | low-level | by reading | no |
| [D-12](#d-12-a-replica-cannot-restart-when-its-newest-op-is-the-checkpoint-it-synced-to) | A replica cannot restart when its newest op is the checkpoint it synced to | — | low-level | simulated cluster | no |
| [D-13](#d-13-a-stale-primary-evicts-a-client-whose-session-is-alive) | A stale primary evicts a client whose session is alive | 4 | protocol | simulated cluster | no |
| [D-14](#d-14-a-stale-primary-on-the-old-release-evicts-upgraded-clients) | A stale primary on the old release evicts upgraded clients | 4 | protocol | simulated cluster | no |
| [D-15](#d-15-pulses-are-stamped-with-the-unsynchronized-clock) | Pulses are stamped with the unsynchronized clock | 5 | protocol | by reading | no |
| [D-16](#d-16-pulses-keep-a-primary-with-a-broken-clock-in-office) | Pulses keep a primary with a broken clock in office | 5 | protocol | by reading | no |
| [D-17](#d-17-a-healthy-idle-primary-steps-down-after-one-dropped-request) | A healthy idle primary steps down after one dropped request | 5 | protocol | by reading | no |
| [D-18](#d-18-a-primary-with-a-hanging-disk-never-steps-down) | A primary with a hanging disk never steps down | 5 | protocol | by reading | no |
| [D-19](#d-19-a-primary-that-receives-no-requests-never-steps-down) | A primary that receives no requests never steps down | 5 | protocol | by reading | acknowledged TODO at `src/vsr/replica.zig:2392`, not fixed |
| [D-20](#d-20-a-replica-cut-off-only-from-the-primary-cannot-catch-up) | A replica cut off only from the primary cannot catch up | 5 | protocol | by reading | acknowledged TODO at `src/vopr.zig:938`, not fixed |
| [D-21](#d-21-prepares-of-an-old-primary-count-as-heartbeats) | Prepares of an old primary count as heartbeats | 5 | protocol | by reading | no |
| [D-22](#d-22-the-vote-of-a-stopped-replica-counts-for-an-upgrade) | The vote of a stopped replica counts for an upgrade | 6 | protocol | simulated cluster | no |
| [D-23](#d-23-an-unaligned-short-read-stops-the-replica) | An unaligned short read stops the replica | — | low-level | real processes | #3987 (open, not fixed) |
| [D-24](#d-24-an-amqp-heartbeat-lands-inside-a-message) | An AMQP heartbeat lands inside a message | — | concurrency | real processes | #3986 (open, not fixed) |
| [D-25](#d-25-a-block-request-beyond-the-local-storage-limit-stops-the-replica) | A block request beyond the local storage limit stops the replica | — | low-level | by reading | no |
| [D-26](#d-26-a-register-request-with-a-nonzero-body-stops-the-primary) | A register request with a nonzero body stops the primary | — | low-level | by reading | no |
| [D-27](#d-27-aof-recover-does-not-expire-pending-transfers) | `aof recover` does not expire pending transfers | — | low-level | real processes | no |
| [D-28](#d-28-aof-merge-stops-after-1024-entries) | `aof merge` stops after 1,024 entries | — | low-level | real processes | no |
| [D-29](#d-29-aof-merge-drops-the-rest-of-a-file-after-one-damaged-size-field) | `aof merge` drops the rest of a file after one damaged size field | — | low-level | real processes | no |
| [D-30](#d-30-aof-recover-fails-with-two-client-releases-or-when-repeated) | `aof recover` fails with two client releases or when repeated | — | low-level | real processes | no |
| [D-31](#d-31-an-oversized-file-at-the-binary-path-stops-the-replica) | An oversized file at the binary path stops the replica | — | low-level | real processes | no |
| [D-32](#d-32-c-client-queued-batches-hang-after-an-eviction-then-the-process-aborts) | C client: queued batches hang after an eviction, then the process aborts | — | low-level | real processes | no |
| [D-33](#d-33-c-client-tb_client_deinit-can-hang-forever) | C client: `tb_client_deinit` can hang forever | — | concurrency | real processes | no |
| [D-34](#d-34-c-client-a-failed-thread-start-aborts-the-process) | C client: a failed thread start aborts the process | — | low-level | real processes | no |
| [D-35](#d-35-a-failed-socket-creation-aborts-the-client) | A failed socket creation aborts the client | — | low-level | real processes | no |
| [D-36](#d-36-new-clients-can-lock-out-a-returning-replica) | New clients can lock out a returning replica | — | low-level | real processes | no |
| [D-37](#d-37-timeoutreset-keeps-the-backed-off-interval) | `Timeout.reset` keeps the backed-off interval | — | low-level | by reading | no |
| [D-38](#d-38-the-round-trip-time-is-never-measured-with-two-replicas) | The round-trip time is never measured with two replicas | — | low-level | by reading | no |
| [D-39](#d-39-the-simulator-excuses-stuck-clusters-because-of-replies-that-are-not-missing) | The simulator excuses stuck clusters because of replies that are not missing | — | low-level | measured | no |
| [D-40](#d-40-a-simulated-partition-can-isolate-nobody) | A simulated partition can isolate nobody | — | low-level | by reading | PR #3938 (open, not merged) |
| [D-41](#d-41-two-replicas-a-file-recreated-with-format-causes-an-unexplained-abort) | Two replicas: a file recreated with `format` causes an unexplained abort | — | low-level | real processes | #3641 (open, not fixed) |
| [D-42](#d-42-eviction-ignores-whether-a-client-is-alive) | Eviction ignores whether a client is alive | — | protocol | by reading | #3944 (closed), PR #3945 (closed, not merged); by design |
| [D-43](#d-43-a-request-of-an-evicted-session-still-executes) | A request of an evicted session still executes | — | low-level | simulated cluster | no |
| [D-44](#d-44-unexpected-header-fields-stop-the-receiver) | Unexpected header fields stop the receiver | — | low-level | by reading | #316 (open, unknown command is a deliberate stop); #3775 and #2448 (closed as out of scope) |
| [D-45](#d-45-macos-and-windows-rare-start-errors-abort-the-c-client) | macOS and Windows: rare start errors abort the C client | — | low-level | by reading | #3913 (closed, fixed for Linux in 0.18.0) and PR #3914 (open, not merged) |
| [D-46](#d-46-node-client-crashes-with-several-environments) | Node client crashes with several environments | — | concurrency | by reading | #3664 (open) and PR #3905 (open, not merged) |
| [D-47](#d-47-repl-crashes-on-out-of-order-cursor-replies) | REPL crashes on out-of-order cursor replies | — | low-level | by reading | #3846 (open) and PR #3929 (open, not merged) |
| [D-48](#d-48-eagain-on-a-write-is-not-retried) | EAGAIN on a write is not retried | — | low-level | by reading | no |
| [D-49](#d-49-the-exclusive-open-of-a-block-device-is-not-retried) | The exclusive open of a block device is not retried | — | low-level | by reading | no |
| [D-50](#d-50-the-message-pool-is-sized-for-one-connection-too-few) | The message pool is sized for one connection too few | — | low-level | by reading | no |
| [D-51](#d-51-a-superblock-repair-at-startup-is-never-checked) | A superblock repair at startup is never checked | — | low-level | by reading | no |
| [D-52](#d-52-macos-a-failed-full-flush-falls-back-to-a-weaker-one) | macOS: a failed full flush falls back to a weaker one | — | low-level | by reading | acknowledged TODO at `src/stdx/io/darwin.zig:1127`, not fixed |
| [D-53](#d-53-temporary-write-errors-stop-the-replica) | Temporary write errors stop the replica | — | low-level | by reading | acknowledged TODOs at `src/storage.zig:431-456`, not fixed |
| [D-54](#d-54-peer-addresses-and-the-direction-of-connections-are-fixed) | Peer addresses and the direction of connections are fixed | — | low-level | by reading | #74 and #3925 (closed, not planned) |
| [D-55](#d-55-windows-a-bad-sector-stops-the-replica) | Windows: a bad sector stops the replica | — | low-level | by reading | no |
| [D-56](#d-56-macos-a-network-error-on-send-is-unreachable) | macOS: a network error on send is `unreachable` | — | low-level | by reading | no |
| [D-57](#d-57-different---limit-request-values-stop-a-backup) | Different `--limit-request` values stop a backup | — | low-level | by reading | no |
| [D-58](#d-58-replicas-formatted-with-different-releases-diverge) | Replicas formatted with different releases diverge | — | low-level | by reading | related to #621 (open): the configuration is not part of the root prepare |
| [D-59](#d-59-two-unused-functions-are-wrong) | Two unused functions are wrong | — | low-level | by reading | no |
| [D-60](#d-60-the-simulator-may-crash-while-diagnosing-torn-logs) | The simulator may crash while diagnosing torn logs | — | low-level | by reading | no |

---

## 2. Scope, method and coverage

### 2.1 Scope

The analysis covers the replication core (`src/vsr/*.zig` and `src/vsr.zig`, 35,729 lines) and what it directly depends on: storage and IO
(`src/storage.zig`, `src/stdx/io/`), transport (`src/message_bus.zig`, `src/message_pool.zig`, `src/message_buffer.zig`), upgrades
(`src/multiversion.zig`), the append-only file tool (`src/aof.zig`), the C client library (`src/clients/c/tb_client/`) and the simulator
(`src/vopr.zig`, `src/testing/`). The state machine and the storage engine (`src/state_machine.zig`, `src/lsm/`) were read only where the
replication layer relies on them. All Zig code under `src` has 173,600 lines.

TigerBeetle is a Category A system (distributed, message passing). It tolerates crashes, network faults and storage faults. It does not
tolerate malicious peers, so no Byzantine scenarios were examined.

### 2.2 Method

1. **Reconnaissance**: structure, state, message handlers, persistence order, quorums and timers (§ 3).
2. **Bug history**: commits, issues and pull requests, with the cause of every confirmed bug and a check of the related code today
   (§ 6 and § 7).
3. **Deep analysis**: every message handler and timeout was compared with VRR. Five questions guided the reading: Which state survives a
   crash, and in what order is it written? What changes between two steps of an asynchronous operation? Which checks exist on one path and
   not on a similar one? Which rule does a comment state that the code does not enforce? Which timers can be stopped wrongly?
4. **Reproduction**: directed tests in the project's own simulated cluster, or runs of real binaries, usually with a control run in which
   one step is changed.

The work was divided into the protocol core (main analysis) and ten separate parts: four periods of commit history, open issues, closed
issues, and four areas of the code (state sync and grid; clients and transport; time and liveness; upgrades, `recover`, append-only file
and IO). Findings of the parts entered the ledger only after the cited code had been read again. A script checks that every location in the ledger
contains the quoted code and that every citation in the brief and in this report exists.

### 2.3 Coverage

**Commits.** The repository has 13,253 commits since 2020-04-09. Of these, 2,810 non-merge commits touch core files. Two keyword searches
over their messages found 748 (strict list: words such as "fix", "bug", "race", "crash") and 1,136 (broad list, which includes the first).
All messages of both lists were read, plus 11 commits that were added by hand. For every confirmed fix the change to the core files was read
as well.

| Period | Examined | Confirmed fixes | Excluded |
|---|---|---|---|
| 2021-2022 | 387 | 188 | 199 |
| 2023 | 279 | 111 | 168 |
| 2024 | 227 | 62 | 165 |
| 2025-2026 | 254 | 73 | 181 |
| **Total** | **1,147** | **434** | **713** |

A confirmed fix repairs behavior of the running system. Tests, documentation, refactoring, features, assertions without a behavior change
and tuning were excluded. Appendix A lists all confirmed fixes, Appendix B the excluded commits by class. Of the 73 fixes of 2025-2026, 13
repaired bugs that never reached the main branch.

**Issues and pull requests.**

| | Collected | Read in detail | Confirmed problems | Excluded |
|---|---|---|---|---|
| Open | 101 (82 issues, 19 pull requests) | All descriptions; full threads of the runtime bugs, bug-fix pull requests and limitations | 14 of the 22 bug reports, bug fixes and limitations still apply | 79 features, questions, documentation and tools; 8 of the 22, see § 7.1 |
| Closed issues | 604 | About 345 full threads, all 604 descriptions | 188 in the server: 36 core, 3 state machine, 149 simulator reports with 39 causes | 416, among them 73 false alarms of the simulator, see § 7.3 |

Closed pull requests were not collected as a group. Those that matter were read through the issues and commits that mention them.

### 2.4 Limits

- Absence of a finding is not proof. Nothing was model-checked in this phase.
- Reproductions use schedules written by hand. They show that a state is reachable under the stated faults, not how often it occurs.
- Simulated clusters use the test configuration (32 log slots, checkpoint every 20 ops) unless noted. D-12 depends on the difference.
- Real binaries were run on Linux x86_64 only. Statements about macOS and Windows come from reading.
- Fixes whose commit message matches neither keyword list are not covered.
- Effect classes in Appendix A are judgments from reading the change.
- Four simulator runs with artificially slow disks stayed stuck and were not analyzed: seeds 1060, 1627 and 1644 with reply writes 20 times
  slower, and seed 5968 with one write in 50 being 50 times slower. The simulator excused them as unavoidable.

---

## 3. System map

The protocol itself is described in § 1 of the brief (quorums, checkpoint arithmetic, step-by-step baseline, differences from VRR). This
section adds what is needed to find and check things in the code.

### 3.1 Modules

"Displayed" is the share of the lines that appeared in the output of at least one tool call of this analysis. It was measured from the
session logs (`/mnt/run/tmp/ca/scripts/coverage.py`). It shows what was read, not how carefully.

| File | Lines | Responsibility | Displayed |
|---|---|---|---|
| `src/vsr/replica.zig` | 12,489 | Protocol: normal operation, view change, commit, repair, checkpoint, state sync, upgrades | 100% |
| `src/vsr/journal.zig` | 2,585 | Write-ahead log, recovery after a crash | 100% |
| `src/vsr.zig` | 1,827 | Quorums, checkpoint arithmetic, timers, header chains | 100% |
| `src/vsr/message_header.zig` | 1,774 | Message formats and their validation | 100% |
| `src/vsr/superblock.zig`, `src/vsr/superblock_quorums.zig` | 1,980 | Durable replica state in four copies | 100% |
| `src/vsr/grid.zig`, `src/vsr/grid_blocks_missing.zig`, `src/vsr/grid_scrubber.zig` | 3,305 | Block storage, block repair, background checks | 100% |
| `src/vsr/free_set.zig`, `src/vsr/checkpoint_trailer.zig` | 1,874 | Block allocation, checkpoint metadata | 100% |
| `src/vsr/client_sessions.zig`, `src/vsr/client_replies.zig` | 870 | Session table, stored replies | 100% |
| `src/vsr/client.zig` | 793 | Client side of the protocol | 100% |
| `src/vsr/clock.zig`, `src/vsr/marzullo.zig` | 1,323 | Agreed time | 100% |
| `src/vsr/fault_detector.zig`, `src/vsr/repair_budget.zig` | 743 | Failure detection, limits for repair requests | 100% |
| `src/vsr/replica_format.zig`, `src/vsr/replica_reformat.zig` | 645 | `format` and `recover` | 100% |
| `src/message_bus.zig`, `src/message_buffer.zig`, `src/message_pool.zig` | 2,129 | TCP connections, framing, message memory | 100% |
| `src/storage.zig`, `src/stdx/io/linux.zig`, `src/stdx/io/linux_epoll.zig` | 3,801 | Data file and IO on Linux | 100% |
| `src/stdx/io/darwin.zig`, `src/stdx/io/windows.zig` | 3,007 | IO on macOS and Windows | 94%, 68% |
| `src/multiversion.zig` | 2,271 | Binaries with several releases | 100% |
| `src/aof.zig` | 1,205 | Append-only file and its tools | 100% |
| `src/state_machine.zig` | 5,438 | Accounts and transfers. Only timestamps, pulses and prefetching matter here | 28% |
| `src/clients/c/tb_client/context.zig`, `src/clients/c/tb_client/signal.zig` | 1,318 | C client library, basis of most language clients | 93%, 100% |
| `src/cdc/amqp.zig`, `src/cdc/runner.zig` | 3,200 | Publishing changes to an AMQP broker | 100% |
| `src/vopr.zig` | 1,818 | Simulator: options, checks, excuses | 93% |
| `src/testing/cluster.zig`, `src/testing/storage.zig`, `src/testing/packet_simulator.zig` | 3,007 | Simulator: cluster, disks, network | 69%, 96%, 69% |
| `src/vsr/replica_test.zig` | 3,003 | Directed tests of the protocol | 85% |

### 3.2 Messages and where they are handled

All messages enter through `on_messages` (`replica.zig:1639`) and `on_message` (`replica.zig:1725`), which drop those with a wrong cluster id. Most handlers
start with a function that lists the reasons to ignore the message.

| Message | Handler | Reasons to ignore | Effect |
|---|---|---|---|
| `request` | `replica.zig:1940` | `replica.zig:6296` | Primary: check the session, stamp, prepare. Backup: forward |
| `prepare` | `replica.zig:2017` | in the handler | Backup: append and write. Old view or known op: repair |
| `prepare_ok` | `replica.zig:2244` | `replica.zig:6122` | Primary: count, commit at a quorum |
| `commit` | `replica.zig:2396` | in the handler | Heartbeat, raises `commit_max` |
| `exit_view` | `replica.zig:2549` | `replica.zig:6815` | Count votes to leave the view |
| `join_view` | `replica.zig:2608` | `replica.zig:6859` | Candidate: collect votes, choose the log |
| `view` | `replica.zig:2759` | `replica.zig:6859` | Install log and checkpoint, become a normal backup |
| `get_view` | `replica.zig:3022` | `replica.zig:6160` | Primary only: answer with `view` |
| `get_headers`, `headers` | `replica.zig:3159`, `replica.zig:3300` | `replica.zig:6160` | Repair of headers |
| `get_prepare` | `replica.zig:3056` | `replica.zig:6160` | Repair of prepares. No answer if the prepare is missing |
| `get_reply`, `reply` | `replica.zig:3213`, `replica.zig:2342` | `replica.zig:6160` | Repair of client replies |
| `get_blocks`, `block` | `replica.zig:3324`, `replica.zig:3454` | in the handler | Repair of blocks |
| `ping`, `pong` | `replica.zig:1845`, `replica.zig:1894` | in the handler | Clock samples, releases, detection of newer views |
| `ping_client` | `replica.zig:1915` | `replica.zig:6057` | Connection setup, eviction of clients with a wrong release or session |

Two functions guard what a replica sends: `send_message_to_replica_base` drops messages whose view is not durable yet (`replica.zig:9197`, `replica.zig:9379-9414`),
and `op_prepare_ok_max` limits acknowledgments (`replica.zig:7172`).

### 3.3 Timers

One tick is 10 ms. "Backup" includes standbys unless noted.

| Timer | Interval | Runs on | Purpose |
|---|---|---|---|
| `prepare_timeout` | 250 ms, backs off to 10 s | primary, while a prepare lacks its quorum | Send the oldest unacknowledged prepare again (`replica.zig:3632`) |
| `primary_abdicate_timeout` | 10 s | primary, while a prepare lacks its quorum or after a request was dropped for lack of a synchronized clock | Stop heartbeats (`replica.zig:3702`). See D-16 to D-18 |
| `commit_message_timeout` | 500 ms | primary | Heartbeat (`replica.zig:3715`) |
| Failure detector | 3 times the average interval of the signals, which is limited to 0.1 to 2 s | backup | Send `exit_view`. See D-21 |
| `exit_view_window_timeout` | 5 s | all with votes | Forget old `exit_view` votes (`replica.zig:3725`) |
| `exit_view_message_timeout` | 500 ms | all | Repeat `exit_view` (`replica.zig:3739`) |
| `view_change_status_timeout` | 5 s | in `view_change` | Move on to the next view (`replica.zig:3751`) |
| `join_view_message_timeout` | 500 ms | in `view_change` | Repeat `join_view` (`replica.zig:3759`) |
| `get_view_message_timeout` | 1 s | in `view_change`, not the candidate | Ask for `view` (`replica.zig:3774`) |
| `journal_repair_timeout` | 100 ms with jitter | normal; candidate after its quorum | Repair the log (`replica.zig:3795`) |
| `repair_sync_timeout` | 1 s | backup | Decide on state sync (`replica.zig:3803`) |
| `pulse_timeout` | 100 ms | primary | Expire transfers (`replica.zig:3963`). See D-15 |
| `upgrade_timeout` | 5 s | primary | Start an upgrade (`replica.zig:3993`). See D-22 |

Not covered by any timer: a commit that waits for the primary's own disk (D-18), and requests that never reach the primary (D-19). A replica
in `recovering_head` has no timer for `get_view`; the pings of the others trigger it.

### 3.4 Steps that span several events

A replica runs on one thread. Handlers are atomic with respect to each other, so races arise only where an operation waits for the disk and other handlers run in
between.

| Operation | Steps | What may change in between | Protection |
|---|---|---|---|
| Append an op | mark dirty, write the prepare (`journal.zig:1789`), write the header sector (`journal.zig:1856`), mark clean (`journal.zig:1910`) | A view change replaces the op; the header sector is written for another op | The callback compares the header. The sector takes over the memory image: **D-2** |
| Store the view | change memory, write the superblock (`replica.zig:9508`), callback (`replica.zig:9593`) | Another view change | Messages wait for the durable view. The exception for `log_view` in replies: **D-13** |
| Commit | read, stall, wait for a reply slot, execute, compact, write the checkpoint (`replica.zig:4401-4530`) | View change, start of a state sync | State sync waits until stages that cannot be interrupted are finished (`replica.zig:10430-10449`) |
| Checkpoint | flush the append-only file, tables, replies, sessions and free set (`replica.zig:5016`), then write the superblock (`replica.zig:5164`) | Replies and blocks may be repaired | The superblock is written only after all parts have been flushed. Exception on macOS: fixed in 306620e69 |
| State sync | cancel the commit, cancel the grid, write the superblock (`replica.zig:10453`), then fetch tables and replies | A write of a client reply is still running: **D-9** | Marks for tables; none for replies that are being written |
| Block repair | request, verify, wake the readers (`replica.zig:3499`), write (`replica.zig:3538`) | The reader acknowledges before the write is finished: **D-10** | Reads are answered from the write queue |

Real threads matter in two places outside of the replica: the C client library (application thread and IO thread, D-33) and the Node client (D-46).

### 3.5 Where the design leaves VRR, and what follows

| Difference | Reason | Consequence | Findings |
|---|---|---|---|
| Durable log and views instead of a recovery protocol | Survive a power loss of the whole cluster | A replica has to judge its own log after a crash. A wrong judgment is a false nack or a vote that is missing | D-1 to D-4 |
| The log is a ring | Constant size | Old and new ops share a slot. When a slot may be reused depends on "durable" checkpoints | D-7, D-10, D-12 |
| Deletion needs nacks | Do not lose an op because of a disk fault | An op that is torn on a quorum can neither be deleted nor kept | D-2, D-3 |
| A lagging new primary skips views | Avoid a primary without the newest checkpoint | Views do not advance one at a time | D-5 |
| `recover` for a lost disk | VRR handles it with its recovery protocol | The new replica guesses which views its predecessor voted in | D-5, D-6 |
| Two replicas answer the client, requests go to two replicas | Lower latency | Clients see replies of a backup and evictions of an old primary | D-13, D-14 |
| Pulses, created by the primary | Expire pending transfers | An operation without a client, with rules of its own for clock and timers | D-15, D-16, D-27 |
| State sync replaces log and checkpoint | Catch up quickly | Work that was started for the old state must not touch the new one | D-9, D-10 |

---

## 4. Findings in detail

Each entry says what should happen, what happens, how it was established and where the evidence ends. "Forced" lists what a test arranged by
hand, for example lost messages. "Origin" is the commit that introduced the problem, found with `git log` and `git blame`.

### 4.1 Scenario 1: log recovery and the right to nack

After a crash a replica decides from two copies on disk, the prepare and the redundant header, what each log slot held. The decision is one
of 16 cases, called @A to @P in the code (`journal.zig:2204-2344`). A slot in doubt is marked faulty, and then the replica may not nack its op.

#### D-1. A damaged log slot is forgotten after a second restart

*Scenario 1 · protocol · simulated cluster · upstream: not reported*

**What should happen.** A faulty slot must stay faulty until its op has been repaired, even over further crashes. For this the redundant header
of a faulty slot is supposed to be written to disk as invalid. The comment at `journal.zig:1176-1195` states the rule and what goes wrong
without it: "we may incorrectly nack slot 8's message".

**What happens.** `recover_slot` does invalidate the redundant header in memory (`journal.zig:1572-1575`). Right after that, its caller copies the
valid headers over the whole array (`journal.zig:1289-1297`; the target comes first, then the source):

```zig
for (cases, 0..) |case, index| journal.recover_slot(Slot{ .index = index }, case);
assert(cases.len == slot_count);

stdx.copy_disjoint(
    .exact,
    Header.Prepare,
    journal.headers_redundant,
    journal.headers,
);
```

`recover_done` then asserts that both arrays are equal and valid (`journal.zig:1686-1690`), so the branch that would write an invalid header
(`journal.zig:2154-2159`) can never run. The next header write to the same sector of 16 stores a valid "reserved" header for the faulty slot.
Such a write comes from recovery itself (`journal.zig:1649`) or from any append or repair of a neighbor (`journal.zig:1893`). At the next restart
the slot looks unused (case @L), or like an intact older op (case @G). Both clear the faulty mark, and `send_join_view` nacks the op
(`replica.zig:8878`).

**Schedule of the test**, three replicas A, B and C:

1. Ops 1 to 4 are committed everywhere. Then C is cut off.
2. Ops 5 to 8 arrive. A and B write them, but B's acknowledgment of op 8 is lost. Ops 5 to 7 are committed and their clients get replies.
3. B crashes. Its prepare write for op 7 turns out to be lost, which is the only storage fault. The header of op 8 was not written yet.
4. B restarts and marks slot 7 as faulty, which is correct. Recovery completes the header of op 8 and writes the whole sector.
5. B crashes and restarts again before it could repair op 7. Slot 7 is now empty and clean.
6. A stops. B and C change the view. Op 7 has two nacks: one from B, and an implicit one from C, whose vote ends at op 4. Ops 5 and 6
   have only one. The new log ends at op 6.
7. The next request is committed as op 7.

**Result.** The log of the run, shortened:

```
restart #1: slot 7: faulty=true dirty=true | on disk redundant header: valid=true operation=reserved
restart #2: slot 7: faulty=false dirty=false status=normal op=8
panic at src/testing/cluster/state_checker.zig:234   assert(checksum_b == commit.header.checksum);
```

The assertion belongs to the project's own checker. It fires because two different ops were committed with the same number.

**Control.** Without the overwriting copy (and with the assertion at `journal.zig:1690` limited to slots that are not faulty) the same schedule
keeps slot 7 faulty. B and C then refuse to start a view until A returns, which is the safe outcome.

**Forced.** The test changes B's simulated disk as described in step 3 and stops replicas at chosen moments. `journal.zig` and
`replica.zig` are the original files.

**Further cases, by reading.** A misdirected write has the same effect as a lost one. With six replicas, three that never received the op and
one with the forgotten slot are enough to delete it, even if another replica that still has the op takes part. An operator can cause step 5:
after step 4 the cluster is right to wait, and restarting B turns the wait into data loss. A prepare that is merely corrupt is not affected,
because it still fails its checksum after the second restart.

**Origin.** 933740d8a (2022) added the protection. ed329c5c2 (January 2025, first released in 0.16.25) moved the invalidation from
`header_sector` to `recover_slot`, where the older copy statement undoes it.

**Why the simulator does not report it.** `src/testing/storage.zig:572-579` replaces a misdirected prepare write by plain corruption as soon as
the redundant header of the slot differs. 09f36e16f (January 2025) added this after a failed simulator run, as "outside of our fault model".
The history does not show whether that run had hit D-1.

#### D-2. Queueing an op destroys the proof that it was torn

*Scenario 1 · protocol · simulated cluster · upstream: not reported*

**What should happen.** The log writes the prepare first and the redundant header second, and acknowledges only after both. A slot with an old
valid header and a damaged prepare was therefore never acknowledged and can be emptied. `torn_prepares` does this (`journal.zig:1359-1483`).

**What happens.** When op N is queued, `set_header_as_dirty` resets its redundant header in memory to "reserved" (`journal.zig:1779-1780`). Header
sectors are written from memory. If another op of the same sector finishes while N's prepare is still being written, "reserved" for N
reaches the disk. If a power loss then tears N, recovery finds a reserved header next to a damaged prepare. That pattern can also mean older
damage, so recovery empties nothing (`journal.zig:1455`), and N stays faulty.

**Consequence.** If this happens to N on a replication quorum and no replica has N intact, N can be neither served nor nacked. The view number keeps
rising and no view ever starts, or the replicas open in `recovering_head` and nobody votes. N was never acknowledged, so nothing would
have been lost by deleting it.

**How often.** With a full pipeline this is the usual layout, because two neighboring ops share a header sector 15 times out of 16.

**Origin.** ed329c5c2 (0.16.25), the same change as in D-1. The logic it interferes with is from September 2024.

The results are in the table after D-3. This part is not reported upstream.

#### D-3. A torn op below an intact one blocks every view change

*Scenario 1 · protocol · simulated cluster · upstream: PR #3901 (open, not merged) fixes this layout but not D-2*

**What happens.** `torn_prepares` looks only at the slots after the newest intact op (`journal.zig:1391-1403`) and skips all others
(`journal.zig:1433-1435`). It also returns without a result if the newest op lies outside the expected range (`journal.zig:1378-1381`). If ops N and
N+1 are written at the same time, N+1 reaches the disk and N is torn, then N lies below that range and stays faulty.

**Consequence.** With N torn on a replication quorum and intact nowhere, every vote lists N as neither nacked nor present. `quorum_headers`
first returns `awaiting_repair` and, once every replica has voted, `complete_invalid` (`replica.zig:11997-12005`). The log then says "quorum
received, deadlocked" (`replica.zig:2653-2660`).

**Upstream.** PR #3901 (open since July 2026) removes the range and fixes this layout. It has no description, no test and no review.

**Results for D-2 and D-3** in the simulated cluster. Every row was run with none, one, two and (except B) three of three replicas torn. "Stuck"
means no progress in 100,000 further ticks, about 1,000 seconds of simulated time.

| Layout at the power loss | Current code | With PR #3901 | With control | With both |
|---|---|---|---|---|
| A. N torn, N+1 intact, headers in different sectors (D-3) | stuck with 2 or 3 of 3 torn, and 3 or 6 of 6 | recovers | stuck | recovers |
| B. N torn, N+1 intact, headers in the same sector (D-2 and D-3) | stuck with 2 of 3 | stuck | stuck | recovers |
| C. Newest op torn, header of the previous op written after it was queued (D-2) | stuck with 2 or 3 of 3 | stuck | recovers | recovers |
| D. Newest op torn, nothing else in flight | recovers | recovers | recovers | recovers |
| E. Newest op torn while the log is filled for the first time | stuck with 2 or 3 of 3 | stuck | stuck | stuck |

"Control" keeps the old redundant header when an op is queued and resets it only for slots without one. It isolates the cause of D-2 and is not
a proposed fix. Layout E has another cause: a freshly formatted log already contains reserved headers. With one torn replica, or none, all
layouts recovered.

**Forced.** The tests hold back one prepare write on all replicas, stop them, and then damage that prepare on the chosen number of replicas.

**Why the simulator does not report it.** `src/vopr.zig:961-986` and `src/vopr.zig:1139-1156` accept a cluster as stuck if an op without a commit is
damaged on too many replicas. A model that tears only the newest op shows layout D, the one that works.

#### D-4. A replica that crashes between two log writes cannot vote

*Scenario 1 · protocol · simulated cluster · upstream: #1376 (open) covers the non-voting `recovering_head`; #1787 reported this deadlock and is closed, but its fix (PR #1821) was removed by PR #2711*

**What should happen.** Two intact replicas of three can always elect a primary.

**What happens.** After a view change, an op that was not committed is prepared again in the new view. If a backup crashes between the prepare write
and the header write, both copies are valid and belong to different views. This is case @O, and the code calls this order "the most likely"
(`journal.zig:2294-2296`). Recovery cannot tell which copy is newer and marks the slot faulty (`journal.zig:2341`). A faulty slot after the
head makes the head uncertain (`replica.zig:7085-7094`), so the replica opens in `recovering_head`. There it ignores `exit_view`
(`replica.zig:6834-6840`) and `join_view` (`replica.zig:6907-6913`) and leaves only when a primary sends it a `view` message
(`replica.zig:2763-2778`). If the primary is gone, nobody can.

**Results**, three replicas, no storage fault, each with a control in which the crash comes after both writes:

| Test | Schedule | Crash between the writes | Control |
|---|---|---|---|
| M1a | The backup crashes while op 5 is prepared again in view 2. The primary is lost. The backup restarts | `recovering_head`; no commit in 100,000 ticks. Works again when the lost replica returns | commits with 2 of 3 |
| M1b | Same crash, then the cluster runs on to op 90 (checkpoint 79) and the backup catches up fully. Later the idle backup is restarted | `recovering_head` again, because slot 5 still has two versions on disk. If the primary is lost at that moment, no commit in 100,000 ticks | opens as `normal`, commits |
| M1c | As M1b, and the lost primary is replaced with the `recover` procedure | `recover` never finishes, because it needs a cluster that can commit | finishes, commits |

M1b matters in practice: one badly timed crash leaves a slot that forces *every* later restart into `recovering_head`, until the slot or its header
sector is written again. Repair clears such slots only in memory (`replica.zig:8350`).

**Limits.** Only availability is affected; staying silent is the safe choice. The primary has to be lost before the restarted replica receives one
`view` message. The larger log of the production configuration was not tested.

**Upstream.** #1787 reported this deadlock. PR #1821 (April 2024) fixed it by accepting slots below the checkpoint. 190f8bfc3 and 6abf64d2e
(PR #2711, February 2025) removed the fix, because accepting could keep the wrong version, and argued that such an op cannot become the
head. The deadlock does not need that: the slot only has to lie after the head. #1376 (open) covers the general limitation that `recovering_head`
replicas do not vote.

**Why the simulator does not report it.** `src/vopr.zig:877` accepts the state as "core replicas cannot view-change", and `src/vopr.zig:1641-1659`
tolerates `recovering_head` whenever any slot has two views, without comparing the op with the checkpoint.

### 4.2 Scenario 2: rejoining after disk loss

#### D-5. A vote from before a disk loss still counts after `recover`

*Scenario 2 · protocol · simulated cluster · upstream: not reported*

**What should happen.** A replica whose disk is lost forgets every promise it made. `tigerbeetle recover` builds a new data file with a view that is
meant to be higher than any view the old replica voted in. The comment at `replica_reformat.zig:14-21` derives "client view + 2"
(`replica_reformat.zig:173`) from the rule that all votes of a replica for one view must be identical.

**What happens.** The derivation assumes that views advance one at a time. Two paths break this:

- A new primary that lags behind the newest checkpoint gives up its view and jumps to the next view whose primary has that checkpoint. This can
  be up to N−1 views ahead (`replica.zig:2701-2725`).
- A replica that is still syncing and would become primary skips one more view (`replica.zig:10238-10247`).

An old vote can therefore be for a view above the one chosen by `recover`. A would-be primary keeps received votes in memory while it waits, so the old
vote can complete a quorum much later.

**Schedule**, N=5 (replication quorum 3, view-change quorum 3). R is the primary of view x and lags one checkpoint. A, B, S and W are the
primaries of x+1 to x+4. S lags as well, W has the newest checkpoint.

1. In view x, R collects votes from itself, S and W. It lags, so it jumps to x+4, stores that view and sends its vote to W. W is then cut off
   and waits with R's vote.
2. R's disk is lost.
3. A, B and S start view x+1. `recover` commits its eight requests, sees view x+1 and gives the new R the view x+3.
4. The cluster moves to view x+3 with S as primary, and R takes part.
5. S commits op Z with R and A and replies to the client. B has not received Z.
6. W is reconnected and receives B's vote for x+4 first. W now has three votes: its own, the old one of R, and B's. None contains Z. W starts
   view x+4 without Z.

**Results.**

| Test | Outcome |
|---|---|
| N=5, S crashes right after the reply | Four of five replicas are normal without op 31, whose reply the client has. The client's next request is ignored forever because its number leaves a gap (`replica.zig:6641-6647`). Another client's request is committed as a different op 31, and the project's checker stops at `src/testing/cluster/state_checker.zig:234` |
| N=5 and N=6, S stays up | View x+4 (x+5) starts without the op. Then a replica that knows of the commit stops at `replica.zig:9696` |
| Control: "client view + replica count" instead of "+ 2" | The op survives for N=5 and N=6. W cannot use the old vote and moves on to the newer view |

In the silent case at most two of five replicas are unavailable at any time (R and W, then W and S, then S), which five replicas should survive.

**Forced.** The tests drop messages on chosen links to get this order. The protocol code is unmodified.

**By cluster size**, by reasoning. Let u be the view that the client sees. The old replica can have voted for at most u+N−2 with a jump, or u+N−1
if it also skipped a view while syncing. Losing an op needs a vote for u+3 or higher, because the new replica acknowledges only from u+2 on.

| N | Result |
|---|---|
| 1, 2 | `recover` refuses to run (`src/tigerbeetle/cli.zig:826`) |
| 3 | No loss: both surviving replicas are needed for every commit, so every quorum contains one with all commits |
| 4 | A jump alone reaches only u+2. Loss would also need a skip while syncing. Not reproduced |
| 5, 6 | Loss reproduced |

For N of 3 or more, old and new votes for the same view u+2 can differ. The receiver then stops on an assertion (`replica.zig:4093-4094`, by
reading).

**What is safe in `recover`.** The forgotten *acknowledgments* are harmless. The old replica can only have acknowledged ops up to eight above the
commit, and `recover` first commits eight requests, so everything the new replica nacks lies above a point that every quorum knows.

**Origin.** The view jump is from 95820d53c and the skip from d16bf6e91 (both 2023). `recover` came later with 90f0c8a51 (May 2025) and considers
neither.

**Simulator.** It has all ingredients (up to six replicas, partitions, lagging and rebuilt replicas, `src/vopr.zig:1552-1597`), but needs this exact
order.

#### D-6. `recover` writes the wrong release into the new data file

*low-level · simulated cluster · upstream: not reported*

**What happens.** The release number is part of the checkpoint id (`superblock.zig:384-388`, `superblock.zig:444-446`). `recover` writes the release of the
running binary into the root checkpoint of the new file (`src/tigerbeetle/main.zig:643`). If the cluster was formatted with an older release,
its root checkpoint has another id. Prepares carry checkpoint ids (`replica.zig:7202-7234`), so the mismatch is noticed as a failed assertion.

**Results** with checkpoints at ops 19, 39 and 59 (test configuration):

| State of the cluster | `recover` with the current release | With the original release |
|---|---|---|
| First checkpoint reached | panic at `replica.zig:7985` | works |
| Second checkpoint reached | panic at `superblock.zig:1057` | works |
| Third checkpoint reached | works | not run |

In production the third checkpoint is at op 2,879. A busy cluster passes it quickly, a new or quiet one may not. Restarting does not help,
because the file itself is wrong. `docs/operating/recovering.md` does not mention releases.

**Simulator.** `src/testing/cluster.zig:864` always rebuilds with the first release, which never happens in production.

### 4.3 Scenario 3: checkpoints that count as durable but are incomplete

A log slot may be reused once the checkpoint that covers its op is *durable*, which means present on a replication quorum. Replicas vouch for this
through `prepare_ok`: acknowledging an op beyond trigger + pipeline implies that the sender has the checkpoint
(`docs/internals/sync.md:151`). A replica that is still syncing withholds such acknowledgments (`replica.zig:7172-7191`).

#### D-7. A checkpoint counts as durable while client replies are missing

*Scenario 3 · protocol · simulated cluster · upstream: not reported*

**What should happen.** The documentation counts client replies as part of the state (`docs/internals/sync.md:16`) and defines a durable
checkpoint as one whose state is on a replication quorum (`docs/internals/sync.md:46-47`).

**What happens.** `op_prepare_ok_max` asks only `sync_grid_done` (`replica.zig:7174`), which looks at tables (`replica.zig:10800-10805`). The replies
are covered by `sync_content_done` (`replica.zig:10776-10778`), which is not consulted. A replica that lacks replies therefore makes the
checkpoint count as durable.

**Schedule**, three replicas A0, B1 and B2:

1. B2 is away. A0 and B1 commit a request of client K as op x. K does not receive the reply. B1 has written x but does not know that it is
   committed.
2. B1 is cut off. B2 returns and syncs to a checkpoint that only A0 has. It contains K's session, but B2 lacks the reply.
3. B2 acknowledges beyond that checkpoint, so it counts as durable. A0 and B2 continue until the log has wrapped past x.
4. A0 and B2 change the view. B1 returns, is far behind and syncs at once (`replica.zig:2875-2882`), without executing x.
5. A0 fails for good before B2 has fetched the reply. No replica has it any more, and K repeats its request forever.

**Results** with 25 random seeds:

| Variant | Acknowledged without the replies | Reply lost | K served |
|---|---|---|---|
| Current code | 25 | 25 | 0 |
| `op_prepare_ok_max` asks `sync_content_done` | 0 | 0 | 25 |

In the second variant A0 and B2 stop until B1 is back, and B1 then executes x from its log.

**Every step is needed.** Without the log wrap, or without the view change in step 4, B1 executes x and the reply survives.

**Forced.** Replies between replicas are dropped until A0 is gone. In production the window is the time that reply repair needs: one
request per repair round, every 50 to 150 ms, to a random peer, so several seconds for 64 idle sessions. D-8 makes it unbounded.

**Effect.** The request was executed once, but its client never learns the result. Replicas do not diverge.

**Intent.** The check was relaxed on purpose in d4d444099 (PR #3023, June 2025), because the strict one could block the cluster. The argument there,
that a newer reply always replaces an older one, does not cover a client that is still waiting. Restoring the old check would bring the
block back, so the second variant is a control and not a fix. The documentation was not updated.

**Simulator.** The early acknowledgment occurred in 30 of 2,977 random runs. Nothing checks it, and a lost reply would be excused
(`src/vopr.zig:883`, D-39).

#### D-8. One unobtainable reply blocks the repair of all others

*Scenario 3 · protocol · simulated cluster · upstream: not reported*

**What happens.** Background repair of replies always asks for the lowest faulty slot (`replica.zig:7767-7785`). A peer without that reply does not
answer. If nobody has it, the slots above it are never requested, although peers may hold their replies. Block repair avoids this problem
by rotating its queue (`replica.zig:11346`).

**Results**, measured in the test of D-7 with all links healthy again: after two more checkpoints B2 still lacked a reply that B1 held, in 25 of 25
seeds. If a random faulty slot is chosen instead, 0 of 25.

**When it ends.** When the client of the lowest slot sends a new request or is evicted, or at the next state sync.

**Further effect.** While any reply is missing, the range of ops to sync stays open in the superblock (`replica.zig:5196-5202`), so a restart repeats
the table sync. This is caused by the missing reply itself, not by the order.

**Origin.** 6eb7b04d4 (2023).

#### D-9. A reply write that outlives a state sync stops the replica

*Scenario 3 · concurrency · simulated cluster · upstream: not reported*

**What happens.** State sync clears the marks for missing replies, but neither waits for reply writes in flight nor cancels them
(`replica.zig:10557-10560`). When the new session table is loaded, every reply from the synced range is marked faulty without looking at pending
writes (`replica.zig:998-1012`). If one of those writes is for exactly this reply, `read_reply_sync` finds a matching write and a faulty slot,
and its assertion fails (`client_replies.zig:176`). The comment there considers a surviving write, but only one for a *different* reply
(`client_replies.zig:169-172`).

**Trigger.** A repeated request of the client (`replica.zig:6710`) or a peer's `get_reply` (`replica.zig:3241`) while the write is pending.

**Result.** The replica stops with a failed assertion at `client_replies.zig:176`.

**Forced.** The reply write is held back, and replies to this client and reply repair are dropped.

**Likelihood.** Low. The write has to outlast a sync, which takes a replica one or two seconds to start. If only the write is held back, 5 of 100
seeds failed while the client kept repeating its request, and 0 of 100 when it already had its reply. In 2,977 random simulator runs it
never happened: with normal delays no reply write was in flight at the wrong moment, and with slowed writes 192 matching situations arose but no
request arrived in time.

**History.** 4b64528e3 (#1486) introduced the assertion; 72408055e and 4db067f8d (#1511) fixed related cases. #1387 crashed in the same function
and was closed without a cause.

#### D-10. Acknowledgments after a state sync do not wait for all checkpoint blocks

*Scenario 3 · protocol · simulated cluster · upstream: not reported*

**What happens.** When a missing block arrives, `on_block` first runs the callbacks that wait for it (`replica.zig:3499`) and then submits the write to the
local disk (`replica.zig:3538`). If no table falls into the range to sync, the callback for the last block completes the sync and sends the
withheld acknowledgments at once (`replica.zig:10894-10899`). The blocks of the free set, the client sessions and the manifest are then still
being written, and nothing waits for them.

**Result.** In 15 of 15 seeds the acknowledgment left while all three trailer blocks of the checkpoint were missing from the disk. The replica was then
crashed and A0 lost for good; the cluster recovered in 15 of 15 seeds, because the log still contained everything. A loss would also need
the log to wrap within this window (by reading).

**Forced.** A workload that never writes to the storage engine, like a long read-only phase, and grid writes of 5 seconds on that replica.

**Simulator.** 0 of 3,685 such acknowledgments in random runs had a block missing.

**Related fixes.** 772c76a88 (2026) for blocks that were never written at all.

#### D-11. macOS: synced blocks are acknowledged before a flush

*low-level · by reading · upstream: not reported*

Grid blocks are not written synchronously on macOS (`src/vsr.zig:203-208`, `src/storage.zig:411`, `src/stdx/io/darwin.zig:22`). The commit path flushes
them at each checkpoint (`replica.zig:5143-5151`), but the acknowledgment after a table sync leaves without a flush (`replica.zig:10899`). A power
loss in between can lose blocks that the acknowledgment vouched for. Two things limit the damage: the range to sync is still recorded in the
superblock, so the replica fetches the tables again, and only checkpoints that are not yet durable are affected. The simulator cannot show it,
because a finished write always survives a crash there (`src/testing/storage.zig:283-306`). Linux and Windows write synchronously.

#### D-12. A replica cannot restart when its newest op is the checkpoint it synced to

*low-level · simulated cluster · upstream: not reported*

**What happens.** At startup `torn_prepares` handles the special case that the newest op in the log is exactly the checkpoint
(`journal.zig:1394-1395`):

```zig
if (op_checkpoint > 0 and op_max == op_checkpoint) {
    assert(op_prepare_max_slot.index == op_checkpoint_slot.index);
```

This needs the prepare maximum to be exactly one log length above the checkpoint. With the test constants it is checkpoint + 32 and the log has 32
slots, so the assertion always holds. In production it is checkpoint + 1,008 with 1,024 slots (`src/vsr.zig:1689-1693`), so it always fails.

**Trigger.** All of the following, so it is rare:

1. A replica is cut off when the newest op in its log is a checkpoint op. In production this is one op in 960.
2. It reconnects after the others have made that checkpoint durable and before the next one, and syncs to it. This is the usual path: a
   lagging replica first asks for a `view` (`replica.zig:7655-7665`) and then syncs if it made no progress for a second (`replica.zig:2875-2882`).
3. No new prepare reaches it, because the cluster is quiet.
4. It restarts. This needs no crash: if the checkpoint belongs to a newer release, the replica restarts itself at this point
   (`replica.zig:10620-10624`).

**Consequence.** The replica stops on every start until its data file is replaced. The rest of the cluster runs on.

**Results** in the simulated cluster. The pipeline of the test configuration was changed from 4 to 3, so that the two slots differ as in production:

| Schedule | Newest op below the checkpoint | Equal | Above |
|---|---|---|---|
| Cut off, reconnected, synced, crashed, restarted | recovers | **panic at `journal.zig:1395`** | recovers |
| Cut off during an upgrade, reconnected, no crash | recovers | **panic at `journal.zig:1395`** | not run |
| Clients busy all the time | not run | recovers, a newer op arrives first | not run |

**With the production binary.** A data file (checkpoint 959) was edited so that op 959 is the newest in its log. Three of three starts failed at
`journal.zig:1395`, and the file was unchanged after each. With 958 or 960 as the newest op the same file started. The whole sequence was not
run with production processes, and 654 random simulator runs with the changed pipeline did not hit it.

**Origin.** 87cb2cbff (September 2024, first released in 0.16.4). PR #3901 would remove this code.

### 4.4 Scenario 4: a former primary evicts live clients

A primary that is cut off from the other replicas stays `normal` until it hears of a newer view. If clients can still reach it, it answers them
from old knowledge.

#### D-13. A stale primary evicts a client whose session is alive

*Scenario 4 · protocol · simulated cluster · upstream: not reported*

**What should happen.** A client is told `no_session` only if its session was really evicted. A primary that does not know a session has to consider that it
may be behind. The comment at `replica.zig:6670-6674` relies on the view number in the request: a client that has seen a newer view is not
answered by an older primary.

**What happens.** A client can hold a reply without knowing the newer view. A reply carries the view of the prepare, raised to the sender's durable
`log_view` (`replica.zig:9021-9026`). A backup that has just entered a view commits before its new `log_view` is durable (`replica.zig:2994-2996`), so it
can send a reply with an old view. The path for client pings has the check that is missing here: `commit_min >= session`
(`replica.zig:6072-6073`).

**Schedule**, five replicas. P0, P1 and P2 are the primaries of views v, v+1 and v+2:

1. P0 prepares a client's `register` in view v. It does not reach a replication quorum.
2. P1 becomes the primary of v+1 without that op and then loses contact with the replicas, but not with clients.
3. P2 becomes the primary of v+2, keeps the op and commits it.
4. The backup chosen to reply (`replica.zig:5382-5396`) enters v+2 late, commits at once and replies with view v.
5. The reply of P2 is lost or slower.
6. The client's next request also goes to a random second replica (`client.zig:743-753`). P1 answers `no_session` with view v+1, which the
   client accepts (`client.zig:444`).

**Result.** From the log of the test: the client registered with view 1, P1 was still normal in view 2 and knew nothing of the session, and after the
first request `eviction_reason=.no_session`. The real primary in view 3 had the session and had committed that request. The application is
told that its session is gone, although it is alive and the request was executed.

**Forced.** Replies of the real primary to this client are dropped, and messages of the primary to the replying backup are held back until the op is
committed. Without these delays the `log_view` was durable in time and nothing happened.

**Number of replicas.** Four different roles are needed. With three replicas the only backup that can reply already has a durable `log_view`, because it
had to send a `prepare_ok` (`replica.zig:9401-9414`). Five were tested; four and six follow from the quorum sizes.

**Origin.** ca8f92fab (September 2025, first released in 0.16.58) replaced the current view in replies by the durable one. The check on the ping path came
with 2b2753992 (May 2026). #662 (2023) was an older variant of the same problem.

**Simulator.** It only records the eviction reason (`src/testing/cluster.zig:963-982`) and does not check that the session was really evicted.

#### D-14. A stale primary on the old release evicts upgraded clients

*Scenario 4 · protocol · simulated cluster · upstream: not reported*

**What happens.** Requests and pings from a client with a newer release are answered with `client_release_too_high` by any replica that is `normal` and
believes that it is primary (`replica.zig:6345-6358`, `replica.zig:6102-6117`). A new client starts with view 0, so its own check for old evictions
(`client.zig:444`) does not help.

**Schedule**, three replicas: the primary begins an upgrade and is then cut off from the replicas, but not from clients. The other two complete the
upgrade in a new view. An upgraded client starts, and its first message reaches the old primary.

**Result.** The two connected replicas ran release 20 in view 4 and the old primary release 10 in view 2. The client with release 20 was evicted as too
new. A restarted client can meet the same replica again while the partition lasts.

**Origin.** 673293f55 (March 2025, 0.16.31) for the ping path. **Simulator.** Its clients always use the first release (`src/vopr.zig:426`,
`src/vopr.zig:553`).

### 4.5 Scenario 5: a primary that cannot do its job but stays in office

The findings in this section were established by reading. The simulator cannot show most of them, because all simulated replicas share one
clock (`src/testing/cluster.zig:262-264`) and simulated disks always finish (`src/vopr.zig:470-481`).

Two mechanisms are meant to replace a primary that does not make progress. *Heartbeats*: backups start a view change when neither prepares nor
`commit` messages arrive for a while. *Abdication*: a primary that waits 10 seconds for a prepare quorum, or for a synchronized clock, stops
its heartbeats (`replica.zig:3702-3713`, `replica.zig:11428-11436`).

#### D-15. Pulses are stamped with the unsynchronized clock

*Scenario 5 · protocol · by reading · upstream: not reported*

**What should happen.** The primary's clock is compared with the clocks of the other replicas, and only the agreed time is used for timestamps. The
documentation says so in three places (`docs/concepts/safety.md:41-44`, `docs/coding/time.md:33-37`, `docs/ARCHITECTURE.md:496-499`). Client
requests follow this rule: without a synchronized clock they are dropped (`replica.zig:1974-1986`).

**What happens.** `on_pulse_timeout` uses the operating system's clock of the primary (`replica.zig:3975-3982`). The function it calls carries the comment
"This should never be used by the state machine, only for measuring clock offsets" (`clock.zig:335-336`). The way to the other replicas:

1. The raw time is stored as the state machine's `prepare_timestamp`.
2. The pulse is sent as a request with client 0, for which the clock check is skipped (`replica.zig:1974`).
3. The timestamp of the prepare is at least that value (`replica.zig:7386-7394`).
4. Every replica that executes it takes it over (`replica.zig:5502`). Backups do not check whether it is plausible.
5. A later primary starts from the highest timestamp in the votes (`replica.zig:9788-9791`), so a view change does not help.

**Trigger.** One fault: the clock of the primary is ahead by D, for example in a virtual machine that has just started. Its pipeline is idle for
100 ms and a pulse is due. That is the case when a pending transfer seems to have expired, and always after a start or a state sync, because
the time of the next expiry is not known yet (`src/state_machine.zig:5052`, `src/state_machine.zig:5060-5065`).

**Effect.** All pending transfers that expire within D are released too early. The time of the cluster jumps by D and never goes back. Later
requests continue from there, even with a correct clock. If the clock is behind, transfers expire late until the next client request.

**Origin.** f3ecc91bf (March 2024). No commit message explains the choice of clock.

#### D-16. Pulses keep a primary with a broken clock in office

*Scenario 5 · protocol · by reading · upstream: not reported*

**What happens.** A primary without a synchronized clock drops client requests and starts the abdication timer (`replica.zig:1978-1981`). Every prepare
that gets a first acknowledgment resets this timer and cancels an abdication in progress (`replica.zig:2292-2297`), and every quorum with
nothing else pending stops it (`replica.zig:2334-2336`). Pulses need no synchronized clock, so they continue to commit.

**Effect.** As long as a pending transfer expires at least about every 10 seconds, the primary keeps its role while the cluster accepts no client
request. A backup with a good clock is not elected.

**Trigger.** Two conditions together: the clock cannot be synchronized (for example three replicas with one link cut and more than about 20
seconds between the other two clocks), and a steady stream of expiring transfers.

**Origin.** 7e211a63e (September 2024) added the timer for exactly this kind of primary. Its message says that resetting it on an acknowledgment "is fine, as
we are still making progress". For pulses that is not true.

#### D-17. A healthy idle primary steps down after one dropped request

*Scenario 5 · protocol · by reading · upstream: not reported*

The same timer is not stopped when the clock synchronizes. If a client sends one request in the first two seconds of a new primary, before the
clock has collected enough samples, and nothing is prepared in the next 10 seconds, the primary gives up a healthy cluster. The effect is one
unnecessary view change. Normally the client repeats its request and the next prepare stops the timer.

#### D-18. A primary with a hanging disk never steps down

*Scenario 5 · protocol · by reading · upstream: not reported*

**What happens.** The abdication timer covers replication only. Once each prepare has its quorum, it is stopped (`replica.zig:2334-2336`). The
commit that follows needs the primary's own disk: it waits for a free slot to write a reply (`replica.zig:4904-4909`), for blocks to read and for
checkpoint writes. No timer covers this, and disk operations have no time limit. The event loop keeps running, so heartbeats continue.

**Effect.** With three or more replicas the backups form the replication quorum without the primary. Eight more prepares are acknowledged, then the
pipeline is full and requests are dropped (`replica.zig:6807-6810`). With a disk that hangs, the cluster accepts nothing until the disk
answers, the kernel reports an error, or somebody stops the process. With a slow disk it runs at the speed of that disk.

**Documentation.** `docs/concepts/safety.md:88-89` says that the cluster falls back on other replicas if a disk becomes very slow. That is true for
backups, not for the primary.

**What limits it.** An IO error stops the process, and then a view change follows. With `--aof` the event loop itself blocks and heartbeats stop.

#### D-19. A primary that receives no requests never steps down

*Scenario 5 · protocol · by reading · upstream: acknowledged TODO at `src/vsr/replica.zig:2392`, not fixed*

If requests to the primary are lost while its heartbeats still arrive and nothing is in flight, the primary does not know that anything is wrong. The
comment at `replica.zig:2392-2395` describes this as a known issue. The test at `src/vsr/replica_test.zig:479-495` expects the outage and has the wanted
behavior commented out. If something is in flight, the abdication timer works since a56bfbc09 (February 2023), so the comment is partly
outdated. If a link carries nothing at all in one direction, TCP closes it after 17 seconds (`src/constants.zig:481`) and a view change follows.
The lasting case is one in which only some messages are lost, for example large ones.

#### D-20. A replica cut off only from the primary cannot catch up

*Scenario 5 · protocol · by reading · upstream: acknowledged TODO at `src/vopr.zig:938`, not fixed*

Only the primary sends prepares, `commit` and `view`, and only the primary answers `get_view` (`replica.zig:3033`, `replica.zig:6243`), which is always sent to
`primary_index(view)` (`replica.zig:3784`). A replica that has lost its link to the primary, but not to the others, therefore falls behind, and
one in `recovering_head` cannot come back at all. With three replicas a crash of the primary then leaves one voter.

The simulator ends such runs without an error: "repair requires reachable primary" (`src/vopr.zig:875-876`). The comment at `src/vopr.zig:933-939`
describes the gap and asks for a fix. It dates from June 2023 (48ffc3661).

#### D-21. Prepares of an old primary count as heartbeats

*Scenario 5 · protocol · by reading · upstream: not reported*

`on_prepare` signals the failure detector for any prepare above the replica's newest op (`replica.zig:2045-2047`). The view is checked only
afterwards (`replica.zig:2062`). A primary of an older view that can send but not receive keeps repeating its prepare, and each copy looks
like a sign of life of the current primary. If the current primary fails, the backups notice it later than intended.

The delay is bounded: repetitions slow down to one every 10 seconds, and the detector reacts after three times the average interval, at most
6 seconds. `on_commit` does it correctly and compares the view first (`replica.zig:2408-2431`). Origin: 8c7473416 (January 2026).

### 4.6 Scenario 6: votes that never expire

#### D-22. The vote of a stopped replica counts for an upgrade

*Scenario 6 · protocol · simulated cluster · upstream: not reported*

**What should happen.** An upgrade starts when *all* replicas have the new binary (`docs/internals/upgrades.md:34`, `src/vsr.zig:1257-1264`), so that a
replica is not left behind on a release that the cluster no longer runs.

**What happens.** Each replica announces its releases in its pings. The receiver keeps the last announcement of each replica and replaces it only by a newer
one from the same replica (`replica.zig:1869-1871`). It has no age limit. The primary counts the stored announcements
(`replica.zig:4031-4041`), so a replica that has stopped since still counts.

**Results**, three replicas:

| Test | Schedule | Outcome |
|---|---|---|
| D-22 | One replica announces release 20 and stops. Only then does the last replica receive the new binary | The cluster upgrades to 20 with two of three replicas. The third returns with the old binary and cannot start |
| Control | As above, but the two others are restarted in between, which clears their memory of the announcement | No upgrade. The third replica returns and works |

**Effect.** No data is lost, but the cluster has no spare replica until someone installs the new binary on the third one. Restarting with an older
binary than before is close to an operator error, so the severity is low.

**Simulator.** It accepts that such a replica stays down.

### 4.7 Storage, block transfer and the append-only file

#### D-23. An unaligned short read stops the replica

*low-level · real processes · upstream: #3987 (open, not fixed)*

**What happens.** A read of the data file may return fewer bytes than requested. `Read.target()` handles any length (`src/storage.zig:46-76`), and a
comment names a truncated file as a case to survive (`src/storage.zig:357-362`). But `start_read`, which also runs for each continuation,
first asserts that the offset is a multiple of 4,096 (`src/storage.zig:237`), and only then advances it.

**Results** with three real replicas and direct IO on ext4, after cutting bytes off the end of one data file:

| Bytes cut | Current code | Without the assertion |
|---|---|---|
| 0 | runs | runs |
| 4,096 | runs, reports a bad checksum and repairs | runs |
| 512 | aborts on every start | runs |
| 4,340 | aborted in 1 of 8 clusters | runs and repairs |

The first three rows had the same outcome in both runs; with 512 bytes all six starts aborted. The last row depends on timing. That cut removes the
whole last block and 244 bytes of the block before it. The replica fetches the last block from another replica, and writing it brings the
file back to its full length, which was observed in 5 of 6 clusters. So it probably aborts only if it reads the other block before that.

**Limits.** No trigger was found in normal operation. The write path has the same assertion (`src/storage.zig:408`), also without a known trigger.
**Origin.** 1f3a22d00 (October 2023). **Upstream.** #3987. The simulator never returns partial reads.

#### D-24. An AMQP heartbeat lands inside a message

*concurrency · real processes · upstream: #3986 (open, not fixed)*

**What happens.** The process that publishes changes to an AMQP broker answers a heartbeat of the broker at once with its own (`src/cdc/amqp.zig:806-808`).
The only guard checks whether another heartbeat is being sent (`src/cdc/amqp.zig:977`), not whether a publish is half sent
(`src/cdc/amqp.zig:709-718`). So two sends are active on one socket.

**Result.** With real TCP sockets, a slow receiver and a payload of 16 MiB, the bytes `8 0 0 0 0 0 0 206` appeared inside the payload at offset
2,619,280 in three of three runs. Without a heartbeat all 16,777,216 bytes arrived intact. How a broker reacts was not tested; #3986 reports a
frame error. Messages are published again after a restart. The replicas are not affected.

#### D-25. A block request beyond the local storage limit stops the replica

*low-level · by reading · upstream: not reported*

`on_get_blocks` looks up the requested address with `maybe(grid.free_set.is_free(address))` (`grid.zig:1221`). `maybe` only documents that a condition can be
true or false, but its argument is evaluated (`src/stdx/stdx.zig:400-402`). `is_free` indexes a bit set of the size of the local storage limit
(`free_set.zig:469`). A peer with a larger `--limit-storage` can ask for an address beyond it, and the bounds check stops the replica. The
documentation does not say that the limits have to be equal. The simulator gives all replicas the same limit.

#### D-26. A register request with a nonzero body stops the primary

*low-level · by reading · upstream: not reported*

`primary_prepare_register` asserts that all fields in the body of a `register` request are zero (`replica.zig:7528-7529`). The checks before it look only
at the size of the body (`message_header.zig:628-644`, `replica.zig:6418-6431`). A client that sends other values with a valid checksum
stops the primary, and after the view change the next one. The official clients always send zeros.

#### D-27. `aof recover` does not expire pending transfers

*low-level · real processes · upstream: not reported*

**What should happen.** "`aof recover`" replays an append-only file (AOF) into a new cluster, which is then "logically identical" (`src/aof.zig:4-6`).

**What happens.** The replay skips every reserved operation (`src/aof.zig:449`). Pulses have been in the reserved range since 99f176e52 (March 2024), so the line
that is meant to replay them (`src/aof.zig:460-461`) is never reached. The replica in recovery mode creates no pulses of its own either, because
the code relies on the replayed ones (`replica.zig:11464-11465`). Pending transfers therefore never expire during the replay, and their
amounts stay reserved.

**Result** with real binaries. Account 1 has 10 units and may not overdraw. A pending transfer of 10 expires after a second, then transfer 3 moves
the 10 units.

| | Source cluster | Recovered cluster |
|---|---|---|
| Transfer 3 | created | not found |
| `debits_posted` of account 1 | 10 | 0 |
| Exit code of `aof recover` | | 0 |

The tool ignores the results of the replayed operations (`src/aof.zig:475-488`), so nothing hints at the difference. Removing line 449 alone is not
enough, because a pulse that is sent by a client is rejected (`message_header.zig:645`).

#### D-28. `aof merge` stops after 1,024 entries

*low-level · real processes · upstream: not reported*

The AOF writer counts entries since the last flush and asserts that there are fewer than 1,024 (`src/aof.zig:174`). The merge loop (`src/aof.zig:741-776`)
never flushes. **Result:** a file with 2,504 entries gives exit code 134 and an output of exactly 1,024 entries. A log needs `aof merge` as soon as
the replica has been restarted, because the replayed operations are appended again and `aof recover` rejects duplicates (`src/aof.zig:551-555`).
Such logs cannot be recovered with the tool if they are longer. Origin: 57f7eceaa (December 2024). The test for this command is empty
(`src/aof.zig:1072`).

#### D-29. `aof merge` drops the rest of a file after one damaged size field

*low-level · real processes · upstream: not reported*

The reader takes the length of an entry from its header before it has checked the magic number and the checksum (`src/aof.zig:529-535`). If the damaged
length points beyond the end of the file, the merge prints "Skipping truncated entry at EOF." and ignores the rest of the file
(`src/aof.zig:689-695`), even if thousands of entries follow.

**Result:** one changed byte in the length of entry 501 of 900 left 500 entries, with exit code 0 and the message "validated". A changed byte in another
header field costs only that entry. A power loss can cause the same, because a restarted replica appends after the torn entry. Files of other
replicas can fill the gap if they are intact there.

#### D-30. `aof recover` fails with two client releases or when repeated

*low-level · real processes · upstream: not reported*

The tool sends each entry with the release of the client that wrote it (`src/aof.zig:427`), and the client library asserts that this is its own release
(`client.zig:378`). Three cases were run with one replica:

| Case | Result |
|---|---|
| The log contains entries of clients of two releases | aborts at the first entry of the other release |
| Second run with the same release, for example after an interruption | hangs: the client id is fixed (`src/aof.zig:364`), so its registration counts as an old request and is ignored |
| Second run with another release | registers with timestamp 1 after newer operations; the next start of the replica panics at `src/vsr.zig:1463` |

The comment at `src/aof.zig:361-363` says that an upgraded cluster needs one run per release, but there is no option to select the entries of one release.

#### D-31. An oversized file at the binary path stops the replica

*low-level · real processes · upstream: not reported*

A replica reads the file at its own path at the start and then every second, to notice a new release. The buffer has a fixed size, on Linux 64 MiB for
release builds and 128 MiB for debug builds (`src/constants.zig:93-102`). A file that fills it completely passes one check (`src/multiversion.zig:1132`) and fails
the next one, an assertion (`src/multiversion.zig:1093`).

**Result:** with a file of 134,217,728 bytes the debug build aborts at the start; with one byte less it reports an error and handles it. The check that
runs every second uses the same functions but was not tested. The debug builds of releases 0.18.0 to 0.18.2 are 58.4 to 60.2 MiB large. A
debug build of more than 64 MiB that is installed under a running release build would stop that replica. Origin: 38efe9401 (October 2024).

### 4.8 Clients, transport and timers

#### D-32. C client: queued batches hang after an eviction, then the process aborts

*low-level · real processes · upstream: not reported*

**What happens.** When a client is evicted, the library reports the error for the request in flight only (`src/clients/c/tb_client/context.zig:786-787`). Requests that
wait behind it stay in the queue. Their callbacks are never called, and the next request fails an assertion that expects an empty queue
(`src/clients/c/tb_client/context.zig:576-577`). The library is part of the application, so the application aborts.

**Results** with the real server and library, after other clients had pushed the session out:

| Requests of the client when it is evicted | First run | Second run |
|---|---|---|
| 1 | completes with an error, the process goes on | same |
| 2 | the second never completes, the next request aborts the process | same |
| 3 | two never complete, the next request aborts the process | same |

**Effect.** An ordinary eviction is enough. All language clients that use the C library are affected if they send requests concurrently. D-13 and D-14 can
cause an eviction although the session is alive.
**Origin.** 7fc2b414c (September 2026), in 0.18.0 to 0.18.2. Until then an eviction ended the IO thread, which emptied the queue. The eviction tests of the
Java and Rust clients send one request at a time.

#### D-33. C client: `tb_client_deinit` can hang forever

*concurrency · real processes · upstream: not reported*

`stop()` clears the flag `listening` and wakes the IO thread. The IO thread reads the flag and changes its own state in two separate steps
(`src/clients/c/tb_client/signal.zig:132-142`):

| Step | Application | IO thread |
|---|---|---|
| 1 | submits a request, state becomes `notified` | |
| 2 | | reads `listening`: true |
| 3 | `tb_client_deinit` sets `listening` to false | |
| 4 | tries to wake the thread; the state is already `notified`, so it does nothing (`src/clients/c/tb_client/signal.zig:100`) | |
| 5 | | goes on as if it were still running, then waits for the next signal |
| 6 | waits for the thread, forever | waits forever |

**Results.** A stress test of the unmodified `signal.zig` hung in 13 of 192,000 cycles. The real library hung after 31,541, 36,692 and 7,059 cycles of opening, sending
and closing. The timing was chosen to provoke the race, so real applications will see it less often. Origin: 8fa614b98 (January 2025).

#### D-34. C client: a failed thread start aborts the process

*low-level · real processes · upstream: not reported*

If the thread cannot be created, the cleanup calls `deinit` on a signal that is still active (`src/clients/c/tb_client/context.zig:389`), which `deinit` forbids
(`src/clients/c/tb_client/signal.zig:45`). **Result:** with a process limit of zero the application aborted. Without the limit `tb_client_init`
returned 0. The intended result is the error `TB_INIT_SYSTEM_RESOURCES`.

#### D-35. A failed socket creation aborts the client

*low-level · real processes · upstream: not reported*

`connect_connection` tolerates a failure to create a socket and leaves the connection unused (`src/message_bus.zig:507-521`). Its caller asserts right afterwards that
the connections are used (`src/message_bus.zig:342`). **Result:** a client that reconnects while its process has no free file descriptors
aborts; with free descriptors it keeps trying. A replica with few other connections can reach the same assertion (by reading). Origin:
bbfb444d3 (March 2025). In the test of this module, creating a socket never fails.

#### D-36. New clients can lock out a returning replica

*low-level · real processes · upstream: not reported*

**What happens.** When all connection slots are taken, a replica should drop a client to make room for another replica. The code drops only connections in state
`client` (`src/message_bus.zig:474-477`), although the comment says "Any client peer". A new client is `client_likely` until its first ping. It
does send one when it registers (`client.zig:326-328`), but at that moment it has no connection yet and the ping is lost. The next one
follows after 30 seconds.

**Results** with two replicas and ten slots. Replica 0 starts five seconds after the clients:

| New clients | First request completed, first run | Second run |
|---|---|---|
| 4 | after 15.4 s | after 14.3 s |
| 9 | after 15.6 s and 9.6 s | not repeated |
| 10 | after 39.4 s and 34.6 s | not repeated |
| 12 | after 36.3 s and 33.8 s | after 33.0 s |

**Effect.** If the cluster needs this replica for its quorum, it stays unavailable for about 25 seconds longer. The state ends by itself. The default of a
production replica is 32 client connections. Origin: d3167b87f (May 2026) added the ping for this purpose.

#### D-37. `Timeout.reset` keeps the backed-off interval

*low-level · by reading · upstream: not reported*

A timer that backs off stores the longer interval in `after_dynamic`. `reset` clears the number of attempts but not this interval (`src/vsr.zig:772-778`); only
`start` does (`src/vsr.zig:845-852`). Under constant load the prepare timer is never stopped and started, only reset (`replica.zig:2332`). After a
network problem the next lost prepare is therefore repeated late: after up to 2.6 seconds if the problem lasted 1.7 seconds, or 5.2
seconds if it lasted three, instead of 250 ms (calculated, not measured). 7fc9d8d2e (December 2024) introduced `after_dynamic` to solve this
problem and missed `reset`.

#### D-38. The round-trip time is never measured with two replicas

*low-level · by reading · upstream: not reported*

The median round-trip time is returned only if there are at least as many samples as the replication quorum (`clock.zig:372`). The loop above leaves out the
replica itself (`clock.zig:365`), while the quorum counts it. With two replicas there is one sample and two are needed. The same holds for three
replicas while one is unreachable. The prepare timer then keeps the initial value of 300 ms, so each repetition after the first waits at
least 0.6 seconds, even on a fast network. Origin: 72e7087ec (January 2025).

### 4.9 The simulator itself

#### D-39. The simulator excuses stuck clusters because of replies that are not missing

*low-level · measured · upstream: not reported*

**What happens.** If a simulated cluster gets stuck, the simulator looks for an excuse, for example a client reply that no replica has any more
(`src/vopr.zig:1287-1311`). Two kinds of replies are reported as missing although nothing is lost:

- Replies without a body are never stored (`client_replies.zig:7-8`). Every rebuilt replica ends its preparation with such a request.
- A reply that is sent again in a later view gets a new checksum (`replica.zig:9042-9043`). The simulator remembers that one, and it does not match the
  copy on disk.

The run then ends as PASSED.

**Measurement 1**, healthy clusters: 198 runs, no reply lost, but the check reported a missing reply in 126 of them.

**Measurement 2**, with an injected bug (replica 1 stops repairing after op 40), 200 seeds of which 111 got stuck, not counting other excuses:

| Workload | Reported as a failure | Excused although no reply was lost |
|---|---|---|
| Accounting (default) | 16 | 38 |
| Testing | 28 | 29 |
| Total | 44 | 67 |

**Consequence.** "The simulator finds no stuck cluster" is weak evidence for state sync, repair and client replies. A real bug hidden in this way was looked for and
not found. The two causes date from February 2025 (3dd09e6a8) and August 2025 (1c9c60718).

#### D-40. A simulated partition can isolate nobody

*low-level · by reading · upstream: PR #3938 (open, not merged)*

In one partition mode every node draws its side at random. If all have the same side, the code moves one node to side `true`
(`src/testing/packet_simulator.zig:333-336`). If all were already on side `true`, nothing changes and there is no partition. The probability is 1 in
2^n for n nodes, so the simulator loses little coverage. PR #3938 fixes it.

#### D-60. The simulator may crash while diagnosing torn logs

*low-level · by reading · upstream: not reported*

When the simulator examines a stuck cluster, it expects that an op without any header can occur only if a replica was rebuilt, and otherwise reaches
`unreachable` (`src/vopr.zig:1094-1107`). The torn layouts of D-2 and D-3 also lead to ops that no replica can present. Whether this line can be
reached with them was inferred from the code and not tried.

### 4.10 Operation, configuration and rare errors

#### D-41. Two replicas: a file recreated with `format` causes an unexplained abort

*low-level · real processes · upstream: #3641 (open, not fixed)*

**What happens.** In a two-replica cluster one data file is lost and the operator creates a new one with `tigerbeetle format`. The new replica reports op 0 as its
newest op and thereby nacks every op. With two replicas one nack is enough, and an assertion prevents the deletion of committed data
(`replica.zig:11993`).

| Lost replica | Result with real processes |
|---|---|
| 1 | The surviving replica 0 aborts |
| 0 | The new replica 0 aborts, the surviving one waits in `view_change` |

**Assessment.** The assertion does its job. What is missing is an explanation: `docs/operating/recovering.md` forbids `format` for this purpose, but the message is
only "reached unreachable code". The supported command, `recover`, needs a cluster that can commit, which two replicas with one lost
cannot offer. #3641 shows the same assertion. The reporter did not say that they used `format`, so the match is inferred.

#### D-42. Eviction ignores whether a client is alive

*protocol · by reading · upstream: #3944 (closed), PR #3945 (closed, not merged); by design*

If more clients register than `clients_max`, the session with the oldest commit is evicted (`client_sessions.zig:280-300`), even if its client is alive and
connected and other sessions belong to clients that are gone. #3944 reported this and PR #3945 proposed a change. Both were closed; the
maintainers regard the behavior as intended. It is listed because it determines how often D-32 occurs.

#### D-43. A request of an evicted session still executes

*low-level · simulated cluster · upstream: not reported*

`docs/reference/sessions.md:43` says: "After a session is evicted by the cluster, no future requests from that session will ever execute." A request that was already
prepared when the session was evicted is still executed, and the code does this on purpose (`replica.zig:5842-5843`). **Result:** in the
test the client was told `no_session` at commit 8 and its request was executed as op 9, once. An application that repeats the request in a new
session therefore needs its own protection against duplicates. The documentation is wrong, not the code.

#### D-44. Unexpected header fields stop the receiver

*low-level · by reading · upstream: #316 (open, unknown command is a deliberate stop); #3775 and #2448 (closed as out of scope)*

Several handlers use header fields without checking them. The checksum of such a message has to be valid, so only a faulty or modified peer can
send it. No supported older release was found that does.

| Field | Location | Effect |
|---|---|---|
| Command `reserved` | `message_header.zig:200` | `unreachable`, before the cluster id is checked |
| Unknown command | `src/message_buffer.zig:141-153` | Deliberate stop with a message |
| Client 0 in a request on an identified connection | `replica.zig:1676` | Assertion |
| Replica number out of range | `replica.zig:1777`, `replica.zig:2344`, `client.zig:507` | Assertion, or index out of bounds in the client |
| Release list in a ping | `replica.zig:1880`, `replica.zig:12155-12166` | Assertion |
| Release in a reply | `client.zig:538` | Assertion in the client, before the client id is checked |

#### D-45. macOS and Windows: rare start errors abort the C client

*low-level · by reading · upstream: #3913 (closed, fixed for Linux in 0.18.0) and PR #3914 (open, not merged)*

The client library maps two errors of the IO setup and treats all others as impossible (`src/clients/c/tb_client/context.zig:311-315`). An error that
is not mapped aborts the application. On macOS this is the system-wide limit of open files (`src/stdx/posix.zig:1079`), on Windows three
errors of Winsock (`src/stdx/windows.zig:367-369`). PR #3914 (open) proposes to handle all errors.

On Linux this cannot happen any more. #3913 reported it for a system that refuses io_uring, and was closed because clients use epoll since
0.18.0 (133c1f704, `build.zig:247-251`). The setup of that backend returns only the two mapped errors (`src/stdx/io/linux_epoll.zig:57-92`).

#### D-46. Node client crashes with several environments

*concurrency · by reading · upstream: #3664 (open) and PR #3905 (open, not merged)*

The Node client stores JavaScript values in variables of the process (`src/clients/node/node.zig:28`, `src/clients/node/node.zig:31`,
`src/clients/node/node.zig:73`). Each worker thread has an environment of its own, in which these values are not valid. #3664, PR #3905 is open.

#### D-47. REPL crashes on out-of-order cursor replies

*low-level · by reading · upstream: #3846 (open) and PR #3929 (open, not merged)*

The interactive client asks the terminal twice for the cursor position and does not check which answer belongs to which question
(`src/repl/terminal.zig:288-306`). #3846, PR #3929 is open.

#### D-48. EAGAIN on a write is not retried

*low-level · by reading · upstream: not reported*

A read that returns EAGAIN is repeated, with the comment that file systems like XFS can do this (`src/stdx/io/linux.zig:615-620`). A write with the same result ends
in "impossible write" (`src/stdx/io/linux.zig:757`, `src/storage.zig:444-449`). Only the difference is established. No file system is
known to return it for these writes.

#### D-49. The exclusive open of a block device is not retried

*low-level · by reading · upstream: not reported*

After a process has been killed, io_uring can keep its file open for a moment. The lock on the file is therefore tried 40 times
(`src/stdx/io/linux.zig:1590-1594`). The exclusive open of a block device comes earlier and is tried once (`src/stdx/io/linux.zig:1566`). That it can
fail for the same reason is inferred.

#### D-50. The message pool is sized for one connection too few

*low-level · by reading · upstream: not reported*

The pool of messages is sized for all connections of a replica (`src/message_pool.zig:91`). 9720e47bc (June 2026) added one connection to the message
bus (`src/message_bus.zig:113-118`) without changing the pool. It could run out only if every other budget were used up at the same time.

#### D-51. A superblock repair at startup is never checked

*low-level · by reading · upstream: not reported*

At startup a damaged superblock copy is written again from a good one. The code contains a branch for the case "We just verified that the repair completed"
(`superblock.zig:1398-1401`), but nothing leads there: after the write the next copy is repaired and the superblock is released
(`superblock.zig:1193-1197`, `superblock.zig:1423-1437`). A failed repair stays unnoticed until the next superblock update. The remaining
copies still form a quorum, so further faults would be needed for any harm. The code is from October 2022 (47da4f0e0).

#### D-52. macOS: a failed full flush falls back to a weaker one

*low-level · by reading · upstream: acknowledged TODO at `src/stdx/io/darwin.zig:1127`, not fixed*

On macOS only `F_FULLFSYNC` writes the cache of the disk. If it fails, the code calls `fsync` instead (`src/stdx/io/darwin.zig:1126-1131`). If the reason was an IO
error, `fsync` can still succeed and the error is lost. The comment there says "it's _not_ safe".

#### D-53. Temporary write errors stop the replica

*low-level · by reading · upstream: acknowledged TODOs at `src/storage.zig:431-456`, not fixed*

A write error of the data file stops the replica at once. Comments at the three places mention cases that could be temporary: an EIO caused by a cable
(`src/storage.zig:431-432`), ETIMEDOUT from a file system (`src/storage.zig:433-434`), and a write of 0 bytes, which "block devices are known to
exhibit" (`src/storage.zig:453-460`). A restart repairs the state.

#### D-54. Peer addresses and the direction of connections are fixed

*low-level · by reading · upstream: #74 and #3925 (closed, not planned)*

The addresses of all replicas are fixed at the start (`src/message_bus.zig:150`). A replica opens connections only to replicas with a higher number
(`src/message_bus.zig:331-341`). If an address changes, all processes have to be restarted with the new list. If only the replica with the lower
number cannot open connections, the link stays down although the other direction would work. #74 and #3925 were closed as not planned.

#### D-55. Windows: a bad sector stops the replica

*low-level · by reading · upstream: not reported*

On Linux an unreadable sector is replaced by zeros, fails its checksum and is repaired from another replica. On Windows the error of the device is not
translated (`src/stdx/io/windows.zig:924-933`) and ends in a panic (`src/storage.zig:336-351`). Each read of that sector stops the replica
again.

#### D-56. macOS: a network error on send is `unreachable`

*low-level · by reading · upstream: not reported*

On macOS the errors `NetworkUnreachable` and `AddressNotAvailable` of a send are declared impossible (`src/stdx/io/darwin.zig:720-729`). It is not known whether
macOS returns them on a connected socket.

#### D-57. Different `--limit-request` values stop a backup

*low-level · by reading · upstream: not reported*

The batch size that a client receives when it registers is chosen by the primary from its own `--limit-request`. Every replica asserts that this size fits into its
own limit when it executes the registration (`replica.zig:5634-5635`). A backup with a smaller limit stops, and again on each replay.
Nothing compares the limits earlier.

#### D-58. Replicas formatted with different releases diverge

*low-level · by reading · upstream: related to #621 (open): the configuration is not part of the root prepare*

`tigerbeetle format` writes its own release into the root checkpoint (`src/tigerbeetle/main.zig:297`), as `recover` does in D-6. Replicas that were formatted
with different releases work together until prepares carry the id of the first checkpoint, at op 960 or later in production. Then the check at
`replica.zig:2176-2197` ends in "checkpoint diverged". Nothing compares the releases earlier. #621 asks for a related check of the
configuration.

#### D-59. Two unused functions are wrong

*low-level · by reading · upstream: not reported*

`PipelineCache.empty()` returns true if it finds an entry (`replica.zig:12447-12454`). `done()` of one operation in `replica_reformat.zig:76-79` returns a field that does
not exist. Neither has a caller, and Zig does not compile unused functions, so nobody has noticed. Both are harmless until somebody uses them.

---

## 5. Candidates examined and rejected

These looked like defects while reading and turned out not to be, or could not be supported. They are listed so that nobody has to repeat the work, and
because several of the arguments are good invariants for the model. Rejected bug reports from the project's tracker are in § 7.

### 5.1 View change and log

| Candidate | Why it is not a defect |
|---|---|
| The search for a new primary ends in `else unreachable` (`replica.zig:2715`) | The branch is entered only if some vote shows a newer checkpoint. The sender of that vote is a possible primary, so the loop finds one |
| An op outside a vote's header range counts as a nack (`replica.zig:11944-11947`). This was a real bug in 2022 (97faa1caa) | The loop starts at the highest known commit, every vote reaches down to its own commit, and the headers of a vote have no gaps. So the branch cannot be reached. It becomes a bug again if one of these three facts changes |
| A backup commits without checking the whole hash chain if the op has the same view as the head (`replica.zig:4654-4656`, `replica.zig:7959-7963`) | View and op together identify a prepare, because a restarted primary never prepares again in its old view (`replica.zig:868-903`) |
| Installing a view changes many log slots, one after the other. A crash in between leaves a mixture | Headers that do not fit the stored view headers are dropped at the next start (`journal.zig:1299-1332`) |
| A backup in `view_change` commits a cached prepare without the check that it is no longer primary (`replica.zig:4663-4671` versus `replica.zig:4711-4723`) | Only ops that are known to be committed get there |
| `get_prepare` is answered by op number alone if the view is not zero (`replica.zig:3056`) | The receiver checks the header against its hash chain before it takes it (`replica.zig:7956-7975`) |
| A `view` message is accepted in `recovering_head` although it may be older than the crash (`replica.zig:2763-2777`) | Nothing was acknowledged in that view before `log_view` was durable |
| A `view` message is sent before `log_view` is durable | The send function drops it (`replica.zig:9379-9420`) |
| A new primary prepares before its view is durable | Requests, pulses and upgrades are ignored until then (`replica.zig:6436`, `replica.zig:3984`, `replica.zig:4009`), and an assertion checks it (`replica.zig:7340`) |
| Log entries beyond the prepare maximum are cut at recovery | They were never acknowledged: the limit for acknowledgments is one pipeline lower (`replica.zig:7172`) |
| A header is advertised before its prepare has been written | A committed op has another copy in the quorum, an uncommitted one can be nacked (`replica.zig:11674-11680`) |
| `assert(header_index <= headers.slice.len)` allows an index one too high (`replica.zig:11926`) | The equal case cannot occur, for the same reason as in the second row |
| The assertion on the header range in `update_view_headers` (`replica.zig:5951`) fails for a lagging backup | `op_repair_min` has a branch for this case, and the ops that a checkpoint needs cannot be overwritten |
| Two old suspicions within five seconds add up to a quorum | Causes at most an unnecessary view change, which is allowed |
| Views grow without bound, or two candidates keep displacing each other | Each step needs a quorum of `exit_view`, a jump covers at most N−1 views, and repaired prepares survive the change of the candidate |
| "Quorum received, deadlocked" (`replica.zig:2653-2660`) | Documented limit of the truncation rule if too many logs are damaged. It is a defect only if the damage is less than that, as in D-2 and D-3 |

### 5.2 Checkpoint, state sync and blocks

| Candidate | Why it is not a defect |
|---|---|
| The view advances while a `view` message for a state sync is waiting | All other messages are ignored meanwhile (`replica.zig:1763-1773`) |
| State sync starts in a commit stage that ends in `unreachable` | Every asynchronous stage is either waited for or canceled (`replica.zig:10430-10449`) |
| Reads, writes or the scrubber survive the cancellation of the grid | All are released, and assertions check it (`replica.zig:10484-10519`) |
| `client_replies.zig:172` fails when a different reply is being written | A session table is never newer than the replies written for it, so the slot is always marked. 0 cases in 2,977 simulator runs. The sibling assertion four lines below is D-9 |
| The list of missing blocks overflows | Its capacity covers all possible requests (`replica.zig:3462-3463`) |
| The range of tables to sync is lost over several syncs and crashes | It is stored in the superblock and only becomes larger |
| A table is released before it was fetched but counts as synced | Impossible with the production sizes (pipeline 8, half a compaction bar 16) |
| Old reads of replies clear the mark for a missing reply | Writing a reply finishes the matching reads first (`client_replies.zig:361-374`) |
| A single replica starts with damaged slots and nobody to repair them | It refuses to start |
| Grid blocks are acknowledged before a flush on Linux and Windows | Every write is synchronous there. macOS differs, see D-11 |

### 5.3 Clients and transport

| Candidate | Why it is not a defect |
|---|---|
| A stale primary evicts through the ping path | The path checks `commit_min >= session` (`replica.zig:6072-6073`). The request path lacks this check: D-13 |
| D-13 with three replicas | The only backup that can reply already has a durable `log_view` |
| A registration is executed twice | The second one ends in `session_too_low`; no request runs twice |
| A backup replies for work that is not committed | Backups reply only after they have committed |
| A client accepts a wrong or old reply | The reply contains the checksum of the request, and client ids are random |
| Eviction and a repeated registration cause a second execution | The table of open requests and the session checks prevent it |
| Replies of two replicas differ | View and replica in the reply come from the prepare |
| A connection is terminated twice after a suspended message | The result of the check is remembered |
| The CDC process loses events after a crash | Progress is published only after the broker has confirmed |
| A client process reaches `reclaim_connection`, which asserts that it runs in a replica | A client has exactly one connection slot per replica, so it never runs out |
| The limit of 8 or 32 client connections | Intended |

### 5.4 Time and timers

| Candidate | Why it is not a defect |
|---|---|
| The timestamp of a client request comes from a wrong clock | It is limited to the interval that a quorum of clocks agrees on, or the request is dropped |
| A majority of clocks agrees although one is wrong by up to 20 seconds | Documented tolerance. With two sources the error is at most half of it |
| A primary's acknowledgment to itself resets the abdication timer | At most eight times, once per op of the pipeline |
| A candidate loses its role while it is making progress | Slower, but repairs are kept, so it converges |
| A dead replica with a good latency record attracts all repair requests | Requests expire after 500 ms, the record gets worse, and one request in ten goes elsewhere |
| A primary slows down commits (`replica.zig:4804-4901`) | Intended, at most 40 ms per op |
| `recovering_head` has no timer to ask for a view | The pings of the other replicas trigger it |
| A counter of attempts wraps at 255 | One irregular interval |

### 5.5 Upgrades, `recover`, append-only file and IO

| Candidate | Why it is not a defect |
|---|---|
| The nacks of a rebuilt replica delete a committed op | `recover` first commits eight requests, which moves the highest known commit above everything the old replica can have acknowledged. The old *votes* are the problem: D-5 |
| `recover` while another replica is down | It waits and writes nothing until the cluster can commit |
| A release executes ops that belong to another release | Asserted for each op (`replica.zig:5406-5408`). A replica changes to the release of its checkpoint before it executes anything (`replica.zig:744-757`) |
| A crash or a view change interrupts an upgrade | The upgrade ops are in the log and are continued (`replica.zig:3999-4021`) |
| Standbys count for the upgrade quorum | They are excluded (`replica.zig:1867`) |
| A partly written new data file is taken as valid | The superblock is written last, and existing files are refused |
| The append-only file is ahead of or behind the superblock | It is flushed before the superblock is written, and duplicates are expected after a restart |
| A failed `fsync` is ignored | It stops the process on Linux. macOS differs, see D-52 |
| io_uring loses requests when its queue is full | Left-over requests are submitted with the next call, so they are only delayed |

### 5.6 Reported elsewhere, but not a defect of the current code

| Candidate | Result |
|---|---|
| PR #3850: blocks outside of tables are not fetched during state sync | Fixed by 480413a99, released in 0.18.0 |
| #1387: crash in `read_reply_sync`, closed without a cause | Same function as D-9. Whether it was the same problem cannot be decided any more |
| Four simulator runs that stayed stuck (§ 2.4) | Found with artificially slow disks and not analyzed |

---

## 6. Bug history

434 commits were confirmed as fixes of runtime bugs (method in § 2.3, full list in Appendix A). This section shows where they are, which of them left something
behind, and which are good targets for testing the model.

### 6.1 Where the bugs were

| Period | Fixes | By area |
|---|---|---|
| 2021-2022 | 188 | View change 26, message bus and pool 26, client table and sessions 19, log repair 18, log recovery at startup 17, acknowledgments across views 15, commit path 13, journal writes 13, storage and IO 13, old recovery protocol 8, nacks 7, superblock 5, checkpoint and log wrap 4, quorums 2, timers 2 |
| 2023 | 111 | Log recovery and choice of the head 11, grid and free set 11, IO and startup 10, asymmetric partitions and timeouts 9, state sync 9, sessions and replies 9, leaving `recovering_head` 8, headers in votes 8, wrong assertions 8, log wrap and checkpoint 7, commit path 7, state announced before it was durable 6, nacks 5, lost faulty mark 3 |
| 2024 | 62 | State sync 17, IO and transport 15, view change, truncation and repair 13, journal 6, sessions and replies 5, primary, clock and quorums 4, upgrades 2 |
| 2025-2026 | 73 | IO backends and tools 17, state sync, grid and repair 14, log, superblock and flush order 13, protocol 10, clients and message bus 6; 13 more repaired bugs that never reached the main branch |

| Effect | 2021-2022 | 2023 | 2024 | 2025-2026 | Total |
|---|---|---|---|---|---|
| Crash | 75 | 46 | 32 | 35 | 188 |
| Liveness | 47 | 34 | 19 | 22 | 122 |
| Safety | 51 | 23 | 5 | 7 | 86 |
| Resource | 12 | 5 | 2 | 3 | 22 |
| Performance | 3 | 3 | 4 | 6 | 16 |

- **Safety bugs come from few places**: the choice of the log in a view change (13 of the 51 of 2021-2022), what a log slot means after a crash, nacks, and
  state that was announced before it was durable. Scenarios 1 to 3 are in the same places.
- **Attention moved from the view change (until 2023) to state sync (2024) and to checkpoints, repair and IO (since 2025).**
- **One pattern appears in every area**: a condition is checked, an asynchronous step follows, and the condition no longer holds when the step ends. In
  2021-2022 alone this explains ten fixes. D-2, D-9 and D-10 have the same shape.
- **Many crashes were wrong assertions.** The system stops when an assertion fails, so an assertion that is too strict is an outage. D-12 is one that
  depends on configuration constants.

### 6.2 Instructive bugs and what protects against them today

| Bug | Trigger | Protection today |
|---|---|---|
| c4af21150, 550d5a671 (2021): the new log was chosen by the view in the prepare headers | A replica adopts the log of view v and later loses to one that missed v but has a prepare with a higher number | Votes are compared by `log_view` (`replica.zig:11807-11821`). A backup becomes normal only through a `view` message |
| 17ada03ce (2022): the new primary set `log_view` after the repair instead of together with the new headers | A second view change starts before the repair is finished. Two votes with the same `log_view` contradict each other | Both change together (`replica.zig:2730-2737`). Votes with equal `log_view` are compared (`replica.zig:11704-11713`) |
| 5be696a94 (2022): a gap in the new primary's own log cut off ops that were valid | Primary with an old op below the first header of the chosen log | The head comes from the votes, not from the own log (`replica.zig:11876-12018`) |
| 97faa1caa (2022): an op below the header range of a vote counted as a nack | A vote contains only the newest headers | Explicit bits for "nack" and "present". The old rule still exists but cannot be reached, see § 5.1 |
| 0ad9eb45d, a12c2cfa0, 5e51bfcba, c7d879350 (2021-2022): quorums that do not intersect | Two replicas, or flexible quorums with a threshold derived from the wrong quorum | One function with assertions (`src/vsr.zig:1212-1273`) |
| e2cce24bd (2022): acknowledgments of an earlier view were counted | A replica is primary, loses the role, and gets it back with the same op in its pipeline | The pipeline loses its acknowledgments in a view change (`replica.zig:10279-10283`) |
| 933740d8a (2022): a faulty slot was stored as an empty one | A second crash before the repair | The slot was meant to be written as invalid. **This does not work any more: D-1** |
| 669ecb9fc, 060ce75e3, 6d1b6853d (2022): a slot was marked clean while a write was still pending | A view change writes A, B, A into one slot | Three checks after the header write (`journal.zig:1914-1939`). A slot that is being written is not written again |
| 0c9907e32, bb0053dd0, edb678c20 (2022): log slots were reused before the checkpoint was safe | Crash after the last op of a log round, then corruption | Acknowledgments and repairs are limited by durable checkpoints (`replica.zig:7153-7292`). See D-7 and D-10 for what counts as durable |
| c652ff4eb (2022): the repair of the superblock destroyed the only current copy | Misdirected write, crash, torn write | Copies are repaired in a safe order (`superblock_quorums.zig:317-367`) |
| cc4927e47 (2024): a slot became clean because a damaged header was filtered before the recovery decision | One misdirected header write, crash, restart | The decision comes first (`journal.zig:1299-1332`) |
| 5e04ff2e5 (2024): checkpoint and log were fetched by different protocols and did not fit | State sync during a view change | The `view` message carries both, and one superblock write stores them |
| 8b5363f80 (2024): state sync was complete before the replies had been written | Crash in between | `reply_durable` waits for the writes (`replica.zig:10791`). For acknowledgments this check was removed later: D-7 |
| 772c76a88 (2026): blocks outside of tables were not fetched in a state sync | The list of missing blocks is full | They are added just before their repair starts (`replica.zig:3510-3522`) |

### 6.3 Which changes introduced today's findings

The table lists 28 findings whose origin is known. More than half come from a change that repaired something else.

| Finding | Commit | Date | The change |
|---|---|---|---|
| D-1, D-2 | ed329c5c2 | 2025-01 | **Fix**: a repaired slot got an invalid header. The change moved the invalidation and broke the protection from 2022 |
| D-3, D-12 | 87cb2cbff | 2024-09 | **Fix** for several torn writes. It covers one layout, and its assertion fits only the test constants |
| D-4 | 190f8bfc3, 6abf64d2e | 2025-01 | **Fix** for misdirected writes. It removed the fix of #1787 (213b3959d) |
| D-5 | 95820d53c, d16bf6e91, 90f0c8a51 | 2023, 2025 | Feature `recover`, built on the rule that views advance one at a time. That had not been true since 2023 |
| D-6 | 90f0c8a51 | 2025-05 | Feature `recover` |
| D-7 | d4d444099 | 2025-06 | **Fix** for a cluster that could block. It relaxed the condition for acknowledgments |
| D-8 | 6eb7b04d4 | 2023-04 | Feature: repair of client replies |
| D-9 | 4b64528e3 | 2024-01 | **Fix** for a crash in the same function. One combination was left out |
| D-10 | bb7c1b369 | 2025-01 | Improvement: withheld acknowledgments are sent as soon as the tables are complete |
| D-13 | ca8f92fab | 2025-09 | Optimization: replies carry the durable view |
| D-14 | 673293f55 | 2025-03 | Pings of old clients are answered with an eviction |
| D-15 | f3ecc91bf | 2024-03 | Feature: pulses in idle clusters |
| D-16, D-17 | 7e211a63e | 2024-09 | **Fix** for a primary with a broken clock. It shares a timer with another purpose |
| D-21 | 8c7473416 | 2026-01 | Feature: new failure detector |
| D-22 | e1c4aff00 | 2024-03 | Feature: upgrades |
| D-27 | 99f176e52 | 2024-03 | Refactoring of the operation numbers |
| D-28 | 57f7eceaa | 2024-12 | Optimization of the append-only file |
| D-31 | 38efe9401 | 2024-10 | **Fix**: read the whole file instead of asking for its size |
| D-32 | 7fc2b414c | 2026-09 | **Fix** for a thread that was not ended properly after an eviction |
| D-33 | 8fa614b98 | 2025-01 | **Fix** for a wrong assertion in the same file |
| D-35 | bbfb444d3 | 2025-03 | A change of log messages that also added an assertion |
| D-36 | d3167b87f | 2026-05 | **Fix**: clients identify themselves earlier, but not on a new connection |
| D-37 | 7fc9d8d2e | 2024-12 | **Fix** for a backoff that is never reset. It missed one of two places |
| D-38 | 72e7087ec | 2025-01 | Review change: "0 samples" became "fewer than the quorum" |
| D-50 | 9720e47bc | 2026-06 | **Fix**: one more connection, without more messages |

Consequences for the next phases:

- Look at a fix together with its siblings. 15 of these 28 findings go back to a fix that left a similar case open or damaged another rule.
- Two protections from earlier years were lost again (D-1 and D-4). Both have a comment or a commit message that explains the rule, but no test that fails without it.

### 6.4 Fixes that led to the next bug

- **View jumps** (2021): 325aeadbe dropped uncommitted ops before a vote; 6758ff24a removed this and added a barrier; five crashes came from assertions that did
  not know the barrier, then two safety fixes (fd57d2a4d, 1acac90c1); 550d5a671 removed the barrier and required a `view` message. That ended the series.
- **Which votes are the newest** (2021-2022): c4af21150, 60e1c4aad, 17ada03ce, 400c21f71 and 1cc1b1704, five fixes for one rule.
- **Truncation** (2022): 76b818378 repaired a stuck view change and introduced the lost ops of 97faa1caa. c5a9108da and 5be696a94 followed.
- **Pipeline after a view change** (2022): 65c57febc kept ops across views and caused 72d8d6f69, 27ab3b98f, 2e05aeb78 and e2cce24bd.
- **Headers of the next log round** (2024): b9a69838e counted more nacks and was reverted (8de25235f). 10e3f5106 first made sure that the headers are complete, then
  200236fa2 brought the change back.
- **Torn and misdirected writes** (2024-2026): 213b3959d, 87cb2cbff, cc4927e47, ed329c5c2, 190f8bfc3, 6abf64d2e, and now PR #3901. D-1 to D-4 are the open end of
  this series.

### 6.5 Regression targets for the model

§ 7 of the brief recommends these fixed bugs for testing the model: with the old rule it has to find the violation, with today's rule it must not.

| Fix | Old rule | Expected violation | Rule today |
|---|---|---|---|
| 97faa1caa (2022-06-01) | An op outside the header range of a vote counts as a nack | An op that may be committed is deleted | Explicit bits per header (`replica.zig:8869-8913`) |
| d8e3f429f (2023-04-19) | Installing a `view` message clears the faulty mark of a slot | A damaged slot is nacked. Simulator seed 12162487559395126725 on 6eb7b04d4 stopped at `assert(op > op_head_min)`; the message says "could be a correctness bug" | The mark stays (`journal.zig:1771-1774`) and is checked for each nack (`replica.zig:8878`) |
| 8b5363f80 (2024-01-30) | State sync counts as complete while replies are still being written | A reply is missing after a crash and nobody repairs it. Seed 11435969822295410219, #1494 | `replica.zig:10780-10798` |
| 10e3f5106, 200236fa2 (2024-02) | A vote omits headers of the next log round | The view change never completes, or an op is not nacked although it could be (#1510) | A vote with `log_view` v contains all headers from earlier views that survived into v (`replica.zig:10364`) |
| 8ae07501b (2023-12-06) | Prepares are overwritten as soon as the primary has a new checkpoint | Preparing op 60 overwrites op 28 while no quorum has the checkpoint; five replicas are stuck. Seed 9854840972719737644 on bdb770d | Slots are kept until the checkpoint is durable (`replica.zig:7250-7292`) |

---

## 7. Issues and pull requests

The state of the tracker is that of 2026-12-23. "Confirmed" means that the cause is known from a fix, from a maintainer, or from reading the current code.

### 7.1 Open items

101 items were open: 82 issues and 19 pull requests. 22 of them report a bug, fix one, or describe a limitation of the running system. 14 of the 22 still apply:

| Item | Subject | Result |
|---|---|---|
| #3987 | A partial read at an unaligned offset stops the replica | D-23, reproduced |
| #3986 | A heartbeat is written into a publish | D-24, reproduced |
| #3641 | A node of a two-node cluster aborts | D-41, reproduced after a forbidden procedure |
| PR #3901 | New logic for torn prepares | D-3, reproduced. The change fixes D-3 but not D-2 |
| PR #3938 | A partition mode of the simulator isolates nobody | D-40, by reading |
| PR #3929 (#3846) | The interactive client crashes on answers of the terminal | D-47, by reading |
| PR #3914 (#3913, closed) | The client aborts on some errors at its start | Fixed for Linux in 0.18.0. On macOS and Windows still possible: D-45, by reading |
| PR #3905 (#3664) | The Node client crashes with worker threads | D-46, by reading |
| #1376 | Replicas in `recovering_head` do not take part in view changes | Still true (`replica.zig:6834-6840`, `replica.zig:6907-6913`). Part of D-4 |
| #2976, #3178 | Clients repeat a request forever | Intended (`client.zig:666-682`). A client with a wrong address or cluster id hangs without an error |
| #621 | The configuration is not part of the root prepare | Still true. D-58 is a consequence |
| #325 | Blocks that were created and freed between two checkpoints are kept until the next one | Costs space only (`free_set.zig:512`) |
| #1171 | An interrupted `format` leaves a file behind | Harmless, the file has no valid superblock |

The other eight are not open defects:

| Item | Reason |
|---|---|
| #2144: unclear error if there are too many tables | Fixed by 25598da99. The process still stops at the limit, with a message (`src/lsm/manifest_log.zig:538-549`) |
| #2055: crash at the start on a machine with little memory | Required resources. All memory is allocated at the start |
| #316: unknown command or operation | An unknown operation now evicts the client (`replica.zig:6378-6389`). Stopping at an unknown command is a decision of the maintainers. See D-44 |
| PR #3953: Home and End keys | Interactive client only, no wrong result |
| PR #3933: compaction fills the block cache | Mostly replaced by 2a40ed69f and 0b4eebefa, performance only |
| PR #3930: redundant array writes in the Node client | The result is correct |
| PR #3873: more checks in `inspect integrity` | Offline tool. The replica checks the checkpoint id itself |
| PR #3850: blocks outside of tables are not fetched in a state sync | Already fixed by 480413a99, released in 0.18.0 |

The remaining 79 items are features (25), tools, documentation and clients (44) and questions (10). Appendix C lists all 101 with a verdict.

### 7.2 Closed issues

| Category | Issues |
|---|---|
| Runtime bug in replication, storage or core | 91 |
| Bug in the state machine | 3 |
| Bug in a client library | 34 |
| Tools, continuous integration, documentation, simulator | 124 |
| Feature request or question | 145 |
| Duplicate or invalid | 207 |
| **Total** | **604** |

254 of these issues are reports of the simulator:

| Kind | Causes | Issues |
|---|---|---|
| Real defect of TigerBeetle | 39 | 149 |
| False alarm of the simulator | 23 | 73 |
| Seen only on a development branch | 4 | 19 |
| Test of the reporting tool | 1 | 3 |
| Closed without a recorded cause | 5 | 10 |

Confirmed server problems: 36 core issues, 3 state machine issues and the 149 reports with a real cause, together 188. For the important ones the current code was
read again (Appendix D). In most cases the protection is still there. The exceptions became findings:

| Issue | State today |
|---|---|
| #1787: a slot with two versions forces `recovering_head` | The fix was removed on purpose in PR #2711. Reproduced: D-4 |
| #1283 and related: `recovering_head` replicas do not vote | Only the entry through state sync was fixed. D-4, D-20 |
| #662: an old primary evicts a live client | Fixed on the path of that time. Two similar paths remain: D-13, D-14 |
| #913: repair always asks the same peer | Fixed for prepares and blocks. Replies have a similar problem: D-8 |
| #1486, #1511: session table and replies disagree after a state sync | Fixed for different replies. The case of the *same* reply remains: D-9 |
| #2767: a rebuilt replica forgets its acknowledgments | `recover` solves this. The votes remain: D-5 |
| #3944: eviction ignores whether a client is alive | Intended: D-42 |
| #3775, #2448: unexpected header fields stop a replica | Out of scope for the maintainers: D-44 |
| #74, #3925: fixed addresses | Not planned: D-54 |

Not confirmed: #3916, #3692, #2844, #487, #419, #226 and #215 have no known cause or could not be connected to the current code. #3692 (a replica stays isolated after its pod was
restarted) would fit D-54, but this is a guess.

### 7.3 False alarms of the simulator

73 reports with 23 causes were errors of the simulator or of its checks. They are excluded from the bug statistics:

| Issues | Why it was not a defect | Repair of the simulator |
|---|---|---|
| #852 #854 #857 | The checker counted a prepare_ok that the primary had only sent to itself; it vanished with the crash, so nothing was promised. | PR #861 (9c304aec5) |
| #656 #658 #660 #663 #665 #666 #667 #668 #670 #671 #674 #676 | StorageChecker compared WAL prepares at checkpoint. | PR #657 |
| #687 #664 #672 #673 #680 #683 | Simulator corrupted every copy of a prepare. | PR #695 |
| #899 #900 #902 #903 #912 #914 #916 | Tick budget too small. | PR #918 |
| #895 #896 #904 #907 #909 #911 #915 #917 #925 #926 #928 | Prepare available only outside the core. | PR #924 |
| #931 #910 | Wrong assertion about a core that is correctly stuck. | PR #969 |
| #1266 | Tick budget too small. | PR #1268 |
| #1370 | Convergence check ignored state sync. | PR #1381 |
| #1524 | Tick budget too small for 10 replicas. | PR #1570 |
| #1564 | Missing-prepare check ignored later header breaks. | PR #1569 |
| #1624 #1627 | Wrong assertion in the liveness checker. | PR #1626 |
| #1697 #1701 #1710 #1712 #1714 | Checker did not know about upgrade ops. | PR #1707 |
| #1702 #1730 | Callbacks fired after a simulated upgrade. | PR #1732 |
| #1727 #1790 | Simulated WAL has only two header sectors, both can tear at once. | a33279526 |
| #1728 | Bug in the simulator across releases. | none named |
| #1738 #1739 #1747 #1748 #1752 | Uncommitted pulse and upgrade ops confused the checker. | PR #1750 |
| #1740 | Wrong assertion about releases. | PR #1743, d875e5526 |
| #1764 #1761 #1763 | Standby copies do not count as repair sources. | PR #1776 |
| #1777 #1779 | StorageChecker did not allow sparse compactions. | PR #1786 |
| #1778 #1780 | Client-request lookup in the state checker. | PR #1782 |
| #1942 | Fuzzer never ran compaction. | PR #1943 |
| #1944 | Workload read past the end of a queue. | PR #1948 |
| #2015 | Fuzzer check did not handle duplicates. | PR #2022 |

They matter for this analysis in one way: many repairs made the checks more tolerant. § 8 and D-39 show where this now hides real problems.

### 7.4 Other exclusions

- **Development branches** (19 reports): #856 #858 #865 #866 #873 #874 #877 #881 #891 #892 #893 #894 (first version of state sync), #1534 #1535 #1536 #1545 (first
  version of the nack rule in 200236fa2), #1577 #1578, #1741.
- **Tests of the reporting tool** (3): #97 #132 #653.
- **Closed without a recorded cause** (10): #1019 #1021 #1789 #1791 #1837 #110 #112 #114 #115 #129. #1789, #1791 and #1837 fit a documented limit: a new primary needs an intact copy of
  every op in its repair range from an active replica, and standbys do not help.
- **Client libraries** (34): nearly all have a named fix. Not defects: #2884 and #2886 (errors in the user's code), #536 (missing system headers).
- **Two-replica clusters**: a block can exist only once while the other replica is syncing, so the simulator injects no block faults there (`src/vopr.zig:488-494`). This follows
  from the number of replicas and is not a defect.

---

## 8. Testing gaps

The project tests the replication core mainly with a deterministic simulator (VOPR). It has found most of the bugs in § 6. This section lists what it cannot find or does
not report, because this is where the remaining defects are.

### 8.1 Situations that never occur in the simulator

| Gap | Where | Hides |
|---|---|---|
| A misdirected log write becomes plain corruption as soon as the header of the slot differs | `src/testing/storage.zig:571-579` | D-1 |
| All replicas share one clock | `src/testing/cluster.zig:262-264` | D-15, D-16 |
| Disks always complete their operations; the longest average delay is one second | `src/vopr.zig:470-481` | D-18 |
| A finished write survives every crash, also without a flush | `src/testing/storage.zig:283-306` | D-11, D-52 |
| Reads and writes are never partial | `src/testing/storage.zig` | D-23, D-48 |
| The test constants (32 slots, pipeline 4) satisfy an assertion that the production constants violate | `src/config.zig:155-164`, `src/config.zig:256-262` | D-12 |
| Clients always use the oldest release | `src/vopr.zig:426`, `src/vopr.zig:553` | D-14 |
| Lost replicas are always rebuilt with the first release | `src/testing/cluster.zig:864` | D-6 |
| All replicas have the same limits for storage and requests | `src/vopr.zig:423` | D-25, D-57 |
| Faults are switched off while a replica restarts for an upgrade | `src/testing/cluster.zig:817-821` | Variants of D-4 |
| Real sockets, the C client library, the tools for the append-only file, the CDC process and the multiversion loader are not part of it | — | D-24, D-27 to D-36 |

### 8.2 Results that are excused

When a simulated cluster stops making progress, the simulator first looks for a reason that would make this unavoidable (`src/vopr.zig:874-892`). Four of the checks accept more than that:

| Check | Accepts | Hides |
|---|---|---|
| Primary outside the connected core | Ends the run with exit code 0 (`src/vopr.zig:875-876`, `src/vopr.zig:1726-1731`) | D-20 |
| Too few voters | Any replica in `recovering_head`, whatever put it there (`src/vopr.zig:961-986`) | D-4 |
| An op is damaged on a nack quorum | Also ops that were never acknowledged and could be deleted (`src/vopr.zig:1139-1156`) | D-2, D-3 |
| A client reply is missing | Replies that are never stored, or have a new checksum (`src/vopr.zig:1287-1311`) | D-39, and with it stuck clusters of any cause |

In addition, `src/vopr.zig:1657-1660` accepts `recovering_head` after a restart as soon as *any* slot has two views. The return of #1787 (D-4) was therefore not noticed.

### 8.3 Results that are not checked

- The reason of an eviction is recorded but not compared with the session table (`src/testing/cluster.zig:963-982`): D-13.
- No check compares the timestamps of ops with real time: D-15.
- Nothing measures how long a recovery takes, so timers that are too slow are invisible: D-21, D-37, D-38.
- Acknowledgments are not compared with the blocks and replies on the disk: D-7, D-10.
- `test "aof merge" {}` is empty (`src/aof.zig:1072`): D-28, D-29.
- The test for a primary that receives no requests expects the outage (`src/vsr/replica_test.zig:479-495`): D-19.

Two gaps are known to the project: #696 (injected faults are limited to what a cluster should survive) and #693 (the size of the message pool is one sum made by hand, see D-50).

### 8.4 Consequence for the model

The model should not take over these simplifications. The brief therefore asks for lost and misdirected writes in the log (§ 3.3), one clock per replica, and a storage
operation that may never finish, and it treats a stuck cluster as an error unless the fault model explains it.

---

## 9. Documentation that does not match the code

| Text | Says | Code | Finding |
|---|---|---|---|
| `docs/internals/vsr.md:73-75` | Replicas pass each prepare along a chain | The primary sends it to every replica (`replica.zig:8585-8613`), since 3aa232f95 (April 2026) | — |
| `docs/internals/sync.md:46-47`, `docs/internals/sync.md:150-157` | A durable checkpoint is complete on a quorum; `prepare_ok` means "fully synced" | Client replies are not included since d4d444099 | D-7, D-10 |
| `docs/internals/sync.md:130-131` | Blocks may not be written if the list of missing blocks is full | Outdated since 772c76a88 | — |
| `docs/concepts/safety.md:41-44` | The time of the primary comes from all clocks | Not for pulses | D-15 |
| `docs/concepts/safety.md:54-57` | The topology adapts to a slow replica | The mechanism was removed by 3aa232f95 | D-18 |
| `docs/concepts/safety.md:88-89` | The cluster survives a very slow disk | Not if it is the primary's | D-18 |
| `docs/reference/sessions.md:43` | No request of an evicted session is executed any more | One that is already prepared is | D-43 |
| `docs/operating/recovering.md` | How to use `recover` | Does not say which release to use, nor that two-replica clusters are not supported | D-6, D-41 |
| `src/tigerbeetle/cli.zig:99-102`, `replica.zig:5456-5458` | The append-only file is written to disk before the reply | It goes to the page cache and is flushed at checkpoints (`src/aof.zig:169-171`) | — |
| `src/aof.zig:1118` | `merge` writes `merged.aof` | It writes `prepared.aof` (`src/aof.zig:1202`) | — |
| `src/aof.zig:1120-1121` | The files of half of the replicas are enough | When a client gets its reply, only the primary is certain to have the op in its file | — |
| `src/aof.zig:361-363` | An upgraded cluster needs one run per release | There is no way to select a release | D-30 |
| `journal.zig:1176-1195` | A faulty slot is stored as invalid | Not since ed329c5c2 | D-1 |
| `journal.zig:1716` | To do: data on disk may appear again after a crash | Handled at the next start (`journal.zig:1299-1332`) | — |
| `replica.zig:2392-2395` | A primary that cannot be heard does not step down | Partly outdated since a56bfbc09 | D-19 |
| `replica.zig:3047-3055` | `get_prepare` may be answered with a nack | It stays silent if the prepare is missing | — |
| `replica.zig:4001-4003` | An upgrade request to itself may be dropped because of the clock | The clock is not checked for client 0 | D-15 |
| `replica.zig:7732-7734` | More headers than necessary are requested | Only those of the latest gap, since 2b9172ab9 | — |
| `superblock.zig:353-354` | A field may go once #1378 is fixed | #1378 is fixed | — |
| `src/message_bus.zig:454-457` | Any client is disconnected to make room for a replica | New clients are not | D-36 |
| `src/message_bus.zig:507` | A failed connection attempt has no effect | It stops the process | D-35 |

---

## 10. How to repeat the experiments

Everything is under `/mnt/run/tmp/ca/` (about 50 GB with build caches). The original repository was never changed; each tree is a copy of it with added tests. The changes
of a tree can be seen with `diff -r /mnt/run/tigerbeetle/src <tree>/src`.

### 10.1 Tests in the simulated cluster

```sh
cd /mnt/run/tmp/ca/<tree>
ZIG_LOCAL_CACHE_DIR=/tmp/zig-cache-1 ./zig/zig build test:unit -- "<test>"
```

| Finding | Tree | Test | Result |
|---|---|---|---|
| D-1 | `scratch_main/tb` | `S1: faulty slot` | Panic at `src/testing/cluster/state_checker.zig:234` |
| D-1, control | `scratch_main/tb_ctl` | `S1: faulty slot` | Succeeds. The two replicas do not start a view |
| D-2, D-3 | `work_i1/tb`, `work_i1/tb_pr3901`, `work_i1/ctl_tb`, `work_i1/ctl_tb_pr3901` | `i1x:` | * `RESULT` lines for the layouts A to E, see the table in § 4.1 |
| D-4 | `work_i2/scratch_tb` | `scratch M1` | Succeeds. The three tests expect the outages in the table of D-4 |
| D-5, N=5, silent | `scratch_d6/tb` | `D6-B1silent` | Panic at `src/testing/cluster/state_checker.zig:234` |
| D-5, N=5 | `scratch_d6/tb` | `D6-B1:` | Panic at `replica.zig:9696` |
| D-5, N=6 | `scratch_d6/tb` | `D6-B1six` | Panic at `replica.zig:9696` |
| D-6 | `scratch_d6/tb` | `D6-REL-production` | Panic at `replica.zig:7985` |
| D-6, control | `scratch_d6/tb` | `D6-REL-control` | Succeeds |
| D-7, D-8 | `work_d3/tb_p6_asis` | `reply lost after one permanent failure` | * 25 of 25 seeds |
| D-7, control | `work_d3/tb_p6_control` | `reply lost after one permanent failure` | * No reply lost |
| D-8, control | `work_d3/tb_p6_f2ctl` | `reply lost after one permanent failure` | * No repair blocked |
| D-9 | `work_d3/tb_dir` | `reply write in flight across state sync` | Panic at `client_replies.zig:176` |
| D-10 | `work_d3/tb_p1_a` | `ack before trailer blocks are on disk` | 15 of 15 seeds |
| D-12 | `work_i1/tb_vopr` | `i1s: tail equal` | Panic at `journal.zig:1395` |
| D-12, control | `work_i1/tb_vopr` | `i1s: tail below` | Succeeds |
| D-12, upgrade | `work_i1/tb_vopr` | `i1s: partition upgrade equal` | Panic at `journal.zig:1395` |
| D-13 | `work_d4/tb` | `D4: stale primary` | Succeeds, prints `eviction_reason=.no_session` |
| D-14 | `work_d4/tb` | `D4b` | Succeeds, prints `client_release_too_high` |
| D-22 | `scratch_d6/tb` | `D6-U1:` | Fails: the cluster has upgraded |
| D-22, control | `scratch_d6/tb` | `D6-U1-control` | Succeeds |
| D-24 | `work_i1/tb_sym` | `i1: 3986` | Succeeds, prints the position of the heartbeat |
| D-43 | `work_d4/tb` | `D4c` | Succeeds, prints the two op numbers |

A test that ends with a panic of the replica or of the checker shows the defect. The tests that print a result instead always succeed, so read their output. `work_d4/tb` has no git
history and needs `-Dgit-commit=aea893f0298328321d57015d84717082358c2d2d` before `--`. `work_i2/scratch_tb` contains no compiler; use the one of `scratch_main/tb`.
Each test takes about half a minute after the build, those marked with * about three minutes.

What the trees change besides tests:

| Tree | Change |
|---|---|
| `scratch_main/tb_ctl` | `journal.zig`: no copy over the invalidated headers, assertion limited to intact slots |
| `scratch_d6/tb` | `src/testing/cluster.zig`: the release of a rebuilt replica can be chosen |
| `work_i1/tb_pr3901` | `journal.zig` as in PR #3901 |
| `work_i1/ctl_tb` | `journal.zig`: an old redundant header is kept when an op is queued |
| `work_i1/ctl_tb_pr3901` | Both changes |
| `work_i1/tb_vopr` | `src/config.zig`: pipeline of 3 in the test configuration |
| `work_i1/tb_sym` | `src/cdc/amqp.zig`, `build.zig`: access for the test |
| `work_d3/tb_dir` | `src/testing/storage.zig`: a write can be held back |
| `work_d3/tb_p6_control` | `replica.zig`: acknowledgments wait for the replies |
| `work_d3/tb_p6_f2ctl` | `replica.zig`: a random faulty reply is requested |
| `work_d3/tb_p1_a` | `src/testing/state_machine.zig`, `src/testing/storage.zig`: workload without writes to the storage engine, slow block writes |
| `work_d4/tb` | `build.zig`: fixed list of releases; built client libraries |

### 10.2 Real binaries

```sh
python3 -I /mnt/run/tmp/ca/scripts/rerun_bin.py  <new directory>    # D-23, D-27 to D-31, D-33 to D-36, D-41
python3 -I /mnt/run/tmp/ca/scripts/rerun_idle.py <new directory>    # D-32 and D-36, waits for an idle machine
```

Results are written to `results.txt` in the new directory. D-32 and D-36 depend on time limits: on a busy machine the clients register too slowly and the case ends in a timeout. The first
script overloads the disk for some minutes because it creates many data files at once, so use the second one for these two.

| Finding | Files |
|---|---|
| D-12 with the production binary | `scripts/i1_op_max_checkpoint.py`, `scripts/i1_op_max_restart.py` |
| D-23 | `scripts/i1_e2e_3987.py`, `work_i1/e2e/`; `scripts/rerun_d23.py` repeats the cut of 4,340 bytes |
| D-27 to D-31 | `scratch_d6/aof/` |
| D-32 to D-35 | `work_d4/f1/` (`f1.c`, `f11.c`, `f7.c`, `f4.c`), `work_d4/sig/stress.zig` |
| D-36 | `work_d4/f5/f5.c` |
| D-39 | `work_d3/tb_blind2/`, `work_d3/tb_mut/` |
| D-41 | `scripts/i1_e2e_3641.py` |

### 10.3 Checks of this report

`python3 -B /mnt/run/tmp/ca/scripts/build_docs.py check` verifies that every cited line exists, that the code quoted for each ledger entry is at the cited place, and that
the table in the brief and `defect-ledger.json` are identical.

---

## Appendix A. Confirmed fixes

434 commits that repaired a runtime bug, by period and area. The effect is a judgment from reading the change. In the causes, DVC, SVC and SV are the
older names of `join_view`, `exit_view` and `view`; RSV is `get_view`. "(inferred)" means that the commit message gives no cause, so it was read from the change.

### 2021-2022

**View change: log and head selection, canonical headers, view-jump barrier, quorum handling** (26)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 1cc1b1704 | 2022-12-20 | replica.zig, journal.zig | The break-finder required the header at op_min to exist, but the lower bound of a DVC may itself be a gap (follow-up to 400c21f718). | crash |
| 400c21f71 | 2022-12-19 | replica.zig | An ex-primary that had truncated its log but not finished repairing sent a DVC containing a hash-chain break into headers of older views; it now sends only the unbroken suffix. | safety |
| 17ada03ce | 2022-12-18 | replica.zig | The new primary bumped view_normal only after repair, not when it installed the new headers, so two DVCs with equal view_normal could carry conflicting headers. | safety |
| 5be696a94 | 2022-12-18 | replica.zig | op_canonical was computed only from the new primary's own log, so a break between its stale op and the first canonical header caused the canonical chain itself to be discarded. | safety |
| 72a323349 | 2022-10-05 | replica.zig | Asserted that a quorum commit below our own commit_min implies the maximum is our own DVC, but ops can commit asynchronously after that DVC was sent. | crash |
| c5a9108da | 2022-07-09 | replica.zig | DVC carried commit_max instead of commit_min, repair_header reintroduced stale headers not connected to the head, and non-canonical headers were neither replaced nor discarded, so the log could fork. | safety |
| beaef8e58 | 2022-04-22 | replica.zig | prepare_timestamp was not advanced to the new head's timestamp after a view change, so the new primary could issue timestamps that go backwards. | safety |
| 550d5a671 | 2021-09-08 | replica.zig | A replica could jump into a normal view without receiving start_view (the view_jump_barrier design, removed here); the DVC also carried only 8 headers instead of the full pipeline. | safety |
| c4af21150 | 2021-09-07 | replica.zig | The new log was chosen by the view in the prepare header instead of by the replica's latest normal view (v' in the VRR paper), so a stale log could win. | safety |
| b7832886b | 2021-09-04 | replica.zig | The new leader accepted the SVC quorum while it had no free message for its own DVC, then hit an assertion later. | crash |
| 1acac90c1 | 2021-08-25 | replica.zig | on_repair and on_headers repaired while the view-jump barrier was in place, i.e. relative to a self.op that was not yet trusted. | safety |
| fd57d2a4d | 2021-08-24 | replica.zig | The view-jump barrier was imposed only when jumping into normal status and was cleared on entering a view change, so stale uncommitted ops could be committed. | safety |
| 79e68354d | 2021-08-24 | replica.zig | Asserted latest.view < self.view even when the barrier is resolved in normal status. | crash |
| dbb55dc6e | 2021-08-24 | replica.zig | The quorum reset asserted message view == self.view after the replica had already moved to a newer view. | crash |
| 904b2f6d5 | 2021-08-24 | replica.zig | Asserted k >= commit_max and rewound commit_max to k although the old leader may have committed more (now max()); the rewind is also a safety hazard. | crash |
| 34a15f3ad | 2021-08-23 | replica.zig | The view-jump path asserted op == commit_max, but op may be lower. | crash |
| de7355454 | 2021-04-15 | vr.zig | The code assumed the SVC quorum always precedes the DVC quorum; messages can arrive in the other order. | crash |
| 48d2321c6 | 2021-04-14 | vr.zig | send_message asserted view == self.view, which is false for forwarded prepares from an older view. | crash |
| ddbb2103b | 2021-04-14 | vr.zig | on_start_view asserted latest.commit >= commit_min, which does not hold. | crash |
| 1eedaf0f8 | 2021-04-03 | vr.zig | SVC and DVC were sent once and never resent, so a lost message stalled the view change. | liveness |
| 7c5c04ebf | 2021-03-30 | vr.zig | on_start_view did not remove ops after the new head, so a stale tail survived. | safety |
| 6758ff24a | 2021-03-29 | vr.zig | A follower that missed start_view forced needless view changes, and view jumps discarded possibly committed ops; introduced the view-jump barrier. | liveness |
| b76ca589d | 2021-03-24 | vr.zig | Any replica in view_change status could repair and serve headers (followers, and the leader before its DVC quorum), changing its log outside the CTRL rules; added do_view_change_quorum and repairs_allowed(). | safety |
| 5094c9f25 | 2021-03-22 | vr.zig | Repair handlers view-jumped into normal status on newer-view messages, although the sender may itself still be in a view change. | safety |
| cca7a76d4 | 2021-03-22 | vr.zig | Rewinding uncommitted ops could leave self.op pointing at an op that does not exist in the journal. | crash |
| 27f578b72 | 2021-03-16 | vr.zig | on_do_view_change repaired headers before setting the new head, so the head could be overwritten by a repair. | safety |

**Message bus, message pool, loopback** (26)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 4d2ba6a19 | 2022-10-26 | message_bus.zig | deinit leaked the connection arrays. | resource |
| fa7a80ca3 | 2022-10-26 | message_bus.zig | deinit leaked queued messages. | resource |
| 86fef2c9e | 2022-02-08 | message_pool.zig | The message pool size omitted the reply used by commit_op. | resource |
| 2f5d8111d | 2021-09-15 | client.zig, replica.zig | A misdirected message type hit unreachable. | crash |
| 41980226a | 2021-08-21 | replica.zig | The loopback queue was not flushed after send_prepare_ok. | crash |
| f049a3e0c | 2021-08-14 | replica.zig, message_bus.zig | prepare_ok to self was delayed by the message bus (20% regression); loopback moved into Replica. | performance |
| bd2f525c1 | 2021-08-11 | message_bus.zig, replica.zig | Messages to self were delayed by the bus, which broke protocol assertions. | crash |
| c3f28013e | 2021-05-27 | message_bus.zig | on_connect sent on a connection that had just been terminated. | crash |
| 5e6721514 | 2021-05-11 | message_bus.zig | An on_close assertion did not allow for a newer connection that was already gone. | crash |
| a20edab74 | 2021-05-11 | message_bus.zig | An assertion was wrong when socket() fails. | crash |
| 9f3860423 | 2021-05-10 | message_bus.zig | The peer was identified from the first message, which is wrong for forwarded messages. | crash |
| a08429bd8 | 2021-05-10 | message_bus.zig | The process-type assertion fails on misdirected messages. | crash |
| 2d9f596d1 | 2021-05-06 | message_bus.zig | Wrong slice bounds after a partial send (left behind by 9fd610a475). | crash |
| 512bdb28f | 2021-05-06 | message_bus.zig | An assertion failed when a replica messaged itself from tick(). | crash |
| 350f594e0 | 2021-04-29 | message_bus.zig | can_send_to_replica(self) always returned false. | liveness |
| 58a235198 | 2021-04-19 | message_bus.zig | connections_used was not maintained for outgoing connections. | resource |
| 4253da21e | 2021-04-19 | message_bus.zig | Pipelined messages in one buffer were dropped, or the wrong buffer was delivered. | liveness |
| 3daf85aaf | 2021-04-16 | message_bus.zig | Closed connections stayed in the wait queue and broke it. | liveness |
| a7140f793 | 2021-04-13 | message_bus.zig | The header was dropped when no message was free while the body was still in transit, desynchronising the stream. | liveness |
| 25d93f6e5 | 2021-03-31 | message_bus.zig | recv_header and recv_body bounds and reset order were wrong. | crash |
| 50777fdb2 | 2021-03-31 | message_bus.zig | Further recv bounds, reset-order and leak errors in the same code. | crash |
| 418dda793 | 2021-03-31 | message_bus.zig | The connection state was never set to connected. | liveness |
| 946319b47 | 2021-03-26 | message_bus.zig | Messages from another cluster were not rejected. | safety |
| 7026f1b45 | 2021-03-26 | message_bus.zig | Connection state was conflated with the peer type. | liveness |
| 9fd610a47 | 2021-03-25 | message_bus.zig | send() was given the rest of the whole message buffer instead of header.size bytes; trailing garbage desynchronises the stream once buffers are fixed-size (latent). | liveness |
| 834606e83 | 2021-03-24 | message_bus.zig | The socket was closed with IO still pending on it. | safety |

**Client table, sessions, client process** (19)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 5f0b87a32 | 2022-10-24 | vsr.zig | parse_addresses returned a shortened slice of its allocation, so it could not be freed correctly. | resource |
| 90917666e | 2022-09-30 | superblock_client_table.zig | Decoding the client table stored in the superblock asserted bodies.len > 0, which is false when every reply is header-only (e.g. only registers). | crash |
| 735fda770 | 2022-09-19 | superblock_client_table.zig | Decoding the client table stored in the superblock used lengths as end offsets when slicing. | crash |
| f9644518e | 2022-09-15 | superblock_client_table.zig | Encoding the client table into the superblock incremented entries_count twice (asserted at checkpoint with a single client). | crash |
| ddce67f02 | 2022-08-08 | client.zig | set_on_message kept a pointer to a stack-local Client. | crash |
| 95d1e0325 | 2022-01-31 | vsr.zig | Header validation was too strict in some cases and too lax in others (commit context 0, register reply, op_min > op_max). | liveness |
| 90840de13 | 2022-01-25 | client.zig | The request message leaked when the queue was full. | resource |
| a4367a85b | 2021-09-15 | replica.zig | Pong leaked a view that had not started, so the cluster then ignored the client's requests. | liveness |
| b1403c5c5 | 2021-08-30 | replica.zig | The new leader evicted a client whose committed register was still in its reloaded pipeline. | liveness |
| 0e8539603 | 2021-08-24 | replica.zig | Evicting a client leaked its reply message. | resource |
| 6d78391ca | 2021-08-16 | client.zig, journal.zig | register() leaked a message, and copy_latest_headers_between wrote past dest. | crash |
| 0288215a9 | 2021-08-14 | client.zig | The reply callback ran before the next request was sent, so that request could be sent twice. | crash |
| 78fadb5b4 | 2021-06-21 | client.zig | Execution continued after TooManyOutstandingRequests. | crash |
| 3f46abf64 | 2021-06-12 | replica.zig | A duplicate .register (session=0) was treated as a stale session. | liveness |
| 17d63f376 | 2021-06-08 | client.zig | Request message leak. | resource |
| 1757f9fa5 | 2021-06-07 | vr.zig | Two problems inherited from the VRR paper: a request-number collision after a client crash returns the wrong reply, and updating the table with uncommitted requests locks clients out after a view change; added .register sessions. | safety |
| 0a7d35f43 | 2021-05-27 | client.zig | Persistent client IDs let a zombie process share an ID with its successor; IDs are now random per process. | safety |
| db42c5280 | 2021-05-06 | client.zig | Out-of-bounds loops when splitting batch results. | crash |
| b2ad15fd6 | 2021-05-01 | vr.zig | The reply header kept stale fields from a reused buffer. | crash |

**WAL repair of headers and prepares, serving prepares** (18)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 0bdc746cb | 2022-09-29 | replica.zig, journal.zig | Tried to repair an already checkpointed op that has no header; stale headers_redundant was left behind after a remove. | crash |
| da1ed849c | 2022-09-07 | journal.zig | Sector padding was not zeroed when a header-only prepare was served from memory (seed 8320396198111625356). | crash |
| b6d8f52df | 2022-08-03 | journal.zig | read_prepare refused dirty entries (recovery decision=fix) although the prepare on disk was intact. | liveness |
| 8fd5b7b8e | 2022-08-01 | replica.zig, journal.zig | A replica holding a dirty-but-not-faulty prepare would not serve it while the others were faulty or missing it. | liveness |
| c38da0098 | 2022-08-01 | replica.zig | Asserted existing.op == header.op, which is false once the WAL wraps. | crash |
| 8aef1e6a0 | 2022-06-10 | journal.zig | find_latest_headers_break_between assumed that a header with a higher view is better connected. | crash |
| 99c76960b | 2022-05-27 | replica.zig | Faulty slots beyond replica.op in the first WAL wrap were no longer cleared (regression from d357567c43). | liveness |
| 05ed61f22 | 2022-05-20 | replica.zig | An assertion on message.header.view panicked on misdirected messages, and the wrong field (context instead of timestamp) was tested. | crash |
| a783928f9 | 2022-05-06 | journal.zig | A prepare read via prepare_checksums was not rechecked after the asynchronous read, so a changed slot could be served. | safety |
| c98d63079 | 2021-09-03 | journal.zig | on_read did not recheck op and checksum after the read, and a corrupt read did not set the faulty bit, so the entry was never repaired. | liveness |
| 06cf7a054 | 2021-08-26 | replica.zig | repair() was called at points where repair_timeout was not ticking. | liveness |
| 99c6f378b | 2021-04-12 | vr.zig | Repair was skipped when only self.op was dirty, although the leader must repair it during a view change. | liveness |
| 4b724c6e9 | 2021-04-06 | vr.zig | Corrupt prepares at or below commit_min were never repaired. | liveness |
| 8e13d1127 | 2021-03-31 | vr.zig | repair_header assumed that the higher viewstamp always wins (counterexample: Raft thesis figure 3.7); it now relies on the hash chain. | safety |
| f3712562d | 2021-03-19 | vr.zig | repair_header refused ops beyond self.op only in normal status, so during a view change a repair could still install a header past the head. | safety |
| 67d13988d | 2021-03-16 | vr.zig | Repair and commit messages could advance self.op, so a replayed stale header could become the head and be committed. | safety |
| 242504322 | 2021-03-05 | vr.zig | repair_header dropped newer ops as "reordered" during a view change. | safety |
| 4c8774769 | 2021-03-02 | vr.zig | Reordered and dirty headers were handled wrongly, the nonce advanced wrongly, and overlapping writes were not ordered. | safety |

**WAL recovery at startup (slot classification, torn writes, single replica)** (17)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 86fa71b03 | 2022-12-15 | journal.zig | recover_fix never released its write IOP (regression from f39ee80b86). | resource |
| f39ee80b8 | 2022-12-05 | journal.zig | Headers with recovery decision=fix were fetched remotely, or never persisted again, although the local prepare was intact. | performance |
| 46d7f54c6 | 2022-10-14 | journal.zig | Single replica: a torn redundant header next to a reserved prepare (case @D) was classified vsr, which one replica cannot repair; now fix. | crash |
| ecf2008f6 | 2022-08-08 | journal.zig | Journal.is_empty asserted that headers[0] has a valid checksum instead of returning false for a corrupt one. | crash |
| a89a1fa2b | 2022-06-15 | journal.zig | Outdated assertions in WAL recovery. | crash |
| c3403266a | 2022-06-15 | journal.zig | set_header_as_dirty was called before the journal status was recovered. | crash |
| 4eb73400a | 2022-06-15 | replica.zig, journal.zig | Single replica: concurrent WAL writes can leave gaps and a second crash then breaks the chain; appends are now serialized. | safety |
| a093efc5a | 2022-06-10 | journal.zig | Refactor that removed the out-of-bounds loop introduced by a52709bd87 (latent). | crash |
| a52709bd8 | 2022-06-08 | journal.zig | The torn-prepare check used the faulty bits before they were populated (the fix itself added an out-of-bounds loop, see a093efc5ab). | safety |
| 3c21600af | 2022-06-07 | journal.zig | Only the first sector of each prepare was validated at recovery, so torn bodies went undetected. | liveness |
| 8e589edd5 | 2022-06-01 | journal.zig | Inverted dirty-bit assertion. | crash |
| 5e3e8c122 | 2022-05-27 | journal.zig | Header fields, including an enum, were read before the checksum was verified. | crash |
| ce0751ab5 | 2022-05-26 | journal.zig | Same class as 5e3e8c1224: fields of an unverified header were interpreted. | crash |
| 5ce01cb02 | 2022-05-25 | journal.zig | Single replica: op_maximum jumped over a gap (decision=nil) in the WAL, so recovery tried to commit across it (seed 11216667138784013826). | crash |
| f764128b2 | 2022-05-16 | replica.zig | Single replica: an empty journal did not take the is_empty path. | crash |
| 5b4d669d6 | 2022-04-21 | journal.zig | Reserved headers were not bound to the cluster and slot, so misdirected IO was accepted as valid. | safety |
| a16ed5a1a | 2021-04-14 | vr.zig | Reserved headers were all zeroes with checksum 0, so zeroed sectors could not be told from legitimately empty slots. | safety |

**Pipeline and prepare_ok across views** (15)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| e2cce24bd | 2022-08-31 | replica.zig | prepare_ok bits of retained pipeline entries were not reset across views, so stale acks counted towards a new quorum. | safety |
| 2e05aeb78 | 2022-06-15 | replica.zig | Prepares popped from the pipeline were not unref'd. | resource |
| 27ab3b98f | 2022-06-06 | replica.zig | The retained pipeline was diffed against WAL headers at DVC time, but those headers are later repaired or discarded. | safety |
| 526300fca | 2022-06-06 | replica.zig | The pipeline tail assertion compared the message with itself. | crash |
| 72d8d6f69 | 2022-06-03 | replica.zig | The primary kept a pipeline whose head no longer connected to the hash chain of the WAL. | safety |
| da1d41689 | 2021-09-15 | replica.zig | Asserted timeout.attempts > 0 although the counter wraps to 0. | crash |
| 76f768348 | 2021-09-14 | replica.zig | With a pipeline larger than io_depth_write the leader's own write was never started, a deadlock for one or two replicas. | liveness |
| e77ad108f | 2021-08-24 | replica.zig | send_prepare_ok asserted that there is no barrier and that op >= commit_max; neither is guaranteed. | crash |
| cdcc08fc2 | 2021-08-23 | replica.zig | The post-view-change prepare_ok used the old view, skipped the head op and was not sent to self. | liveness |
| fe9535458 | 2021-08-23 | replica.zig | Asserted that a prepare_ok checksum mismatch implies a different viewstamp. | crash |
| c1a5f17b1 | 2021-08-23 | replica.zig | No prepare_ok was sent after a view change (the added loop still missed the head, see cdcc08fc2c). | liveness |
| 7fcd93c01 | 2021-08-21 | replica.zig | Asserted header.view == self.view for prepare_ok of older-view prepares; acks now go only to the primary of the current view. | crash |
| 10e756b89 | 2021-08-21 | replica.zig | Uncommitted ops were not driven through a view change, so the new leader waited forever. | liveness |
| c4c73e818 | 2021-07-30 | replica.zig | Prepare and prepare_ok messages were not unref'd. | resource |
| b3d2b853f | 2021-04-06 | vr.zig | Followers refused to ack uncommitted prepares of an older view after a view change. | liveness |

**Commit path (commit_min/max, hash-chain check, async reads, commit lock)** (13)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 4e95753ce | 2021-09-02 | replica.zig, journal.zig | The hash chain was checked once instead of before each asynchronous commit read, the same op could be written concurrently, and commit_op could return early. | safety |
| 9a1619c06 | 2021-08-26 | replica.zig | The quorum was reached but the commit was blocked on a free message, and the timeout did not retry it. | liveness |
| 8df6465ed | 2021-08-25 | replica.zig | on_commit panicked on a checksum mismatch while the hash chain was still under repair. | crash |
| 0f17a7b80 | 2021-08-24 | replica.zig | The same panic fired while the view-jump barrier was in place. | crash |
| 2c33360ae | 2021-08-24 | replica.zig | commit_op returned early when no reply message was available, but its callers asserted progress. | crash |
| f4f3dbe66 | 2021-08-23 | replica.zig | Status, leader, op and checksum may all change during the asynchronous read, but were asserted unchanged. | crash |
| 411331ad0 | 2021-08-16 | replica.zig | Assertion on the wrong field (introduced by 1e020ecd1f the same day). | crash |
| 1e020ecd1 | 2021-08-16 | replica.zig | A commit_max update was lost when already committing, and the commit lock was kept on a null prepare. | liveness |
| 640509fb6 | 2021-08-12 | replica.zig | The commit lock was not released on an early return (first bug found by the fuzzer). | liveness |
| b0b1a30ff | 2021-04-14 | vr.zig | commit_op called leader(), which asserts normal status, although commits also run during a view change. | crash |
| 89ad7e40d | 2021-04-13 | vr.zig | The new leader could not commit during a view change, and nothing guarded against concurrent commits. | liveness |
| fe3f8adb1 | 2021-04-09 | vr.zig | commit_min advanced before a reply message was obtained; without one the op was never executed, so replica state diverged. | safety |
| b74d68a22 | 2021-03-14 | vr.zig | commit_max was capped at self.op, so an idle replica never learned that it was missing the latest prepare. | liveness |

**Journal write path (redundant headers, slot rewrite, sector locks)** (13)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 6d1b6853d | 2022-12-20 | journal.zig | Rapid rewrites A, B, A of one slot marked it clean while the second write of A was still in flight. | crash |
| a76a69af7 | 2022-09-28 | journal.zig | Headers of prepares that are not durable yet were batch-written to the redundant header ring along with their sector neighbours. | liveness |
| 060ce75e3 | 2022-06-17 | journal.zig | Replaced that fix by keeping prepare_inhabited in remove_entries_from (the guard it dropped came back in 6d1b6853d0). | crash |
| 669ecb9fc | 2022-06-16 | journal.zig | An op removed and then restored during its header write had dirty and faulty cleared while prepare_inhabited was false. | crash |
| d009b4230 | 2022-06-16 | journal.zig | remove_entries_from left faulty reserved slots marked faulty. | liveness |
| d9b8a23d4 | 2022-05-25 | journal.zig | The same leak of non-durable headers during the first WAL wrap. | liveness |
| 933740d8a | 2022-05-16 | journal.zig | Faulty slots (reserved in memory) were written to disk as valid reserved headers, so after a crash the replica could nack an op it had prepared. | safety |
| f2ae77ec4 | 2021-09-01 | journal.zig | Wrong assertion when draining the range-lock wait list. | crash |
| b652d3968 | 2021-07-30 | journal.zig | Wrote the whole message buffer instead of the sector-rounded slice, overwriting neighbouring slots. | safety |
| ab4af1317 | 2021-07-14 | journal.zig | The header was copied before the sector lock was taken, so concurrent writes could persist a stale sector. | safety |
| bfbef4daa | 2021-04-14 | vr.zig | remove_entry zeroed the header that its own argument aliased, and set dirty instead of clearing it. | crash |
| 1fb1ff0e5 | 2021-03-18 | vr.zig | write() took a header pointer that may alias the mutable Journal.headers array (latent). | safety |
| 50b20b4c3 | 2021-03-13 | vr.zig | The range lock treated len as an absolute offset, so overlapping writes were not excluded; also added a hash-chain check before commit. | safety |

**Storage, IO, format** (13)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| a7355886f | 2022-12-08 | constants.zig, superblock.zig | block_count was computed wrongly, hiding a circular config dependency (latent). | crash |
| efddf9b36 | 2022-11-09 | replica_format.zig | errdefer instead of defer leaked wal_buffer in format. | resource |
| 70cec58bc | 2022-09-26 | storage.zig | storage.tick() was a no-op. | liveness |
| e60b9fe6c | 2022-08-08 | vsr.zig, journal.zig | The SuperBlock and WAL zones overlapped on disk. | safety |
| 697ed230d | 2022-08-06 | replica.zig (ReplicaFormat) | ReplicaFormat advanced wal_offset before issuing the write, so every WAL chunk was formatted one chunk too far. | safety |
| 4dc03d641 | 2022-08-04 | replica.zig (ReplicaFormat) | Unaligned O_DIRECT buffer, and a wrong assertion. | crash |
| 2c32d2051 | 2022-05-27 | io/linux.zig | O_DIRECT detection was always false after the Zig 0.9 upgrade (also affects durability). | performance |
| 94ae45ad8 | 2022-01-03 | io/darwin.zig | Darwin: flush() from tick() returned without polling kevent() when nothing was queued, so pending IO never completed. | liveness |
| 6d7c72f90 | 2021-08-23 | io_darwin.zig | Darwin: tick() could block or panic in kevent. | liveness |
| dd8bfb68b | 2021-08-12 | storage.zig | Darwin: wrong fallocate arguments. | crash |
| ea805baf3 | 2021-07-16 | storage.zig | Read subdivision used the remaining buffer instead of the target slice. | crash |
| 552810dc1 | 2021-07-16 | storage.zig | fallocate ignored offset and length, the file size was not verified, and the directory was not fsynced. | safety |
| fcdde8820 | 2021-04-08 | vr.zig | Short reads and latent sector errors were not handled. | safety |

**Old VRR recovery protocol, op_known (since removed)** (8)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| ace0d5eaa | 2022-10-06 | replica.zig | A corrupt root prepare (op 0) was never repaired by replace_headers, plus an off-by-one in do_view_change_op_max. | crash |
| 60e1c4aad | 2022-09-12 | replica.zig | recovery_response carried 8 headers while a DVC carries pipeline_max, so a recovered replica could later send headers conflicting with a peer of equal view_normal. | safety |
| 0e0b3b967 | 2022-06-01 | replica.zig | The recovery quorum was reset after commit_ops, a reentrancy hazard (latent). | crash |
| 6044a0112 | 2022-05-30 | replica.zig | A size assertion checked the wrong message. | crash |
| c7d879350 | 2022-05-17 | replica.zig | Recovery waited for quorum_replication responses instead of quorum_view_change, which need not intersect the commit quorum. | safety |
| b585887d2 | 2022-04-28 | replica.zig | op_known was never set when the last faulty entry was repaired by a header or prepare, so repair() kept returning early. | liveness |
| 94346be22 | 2022-04-13 | replica.zig, vsr.zig | On an idle cluster no prepare arrives, so a recovered replica never learned its op; the commit message now carries op. | liveness |
| 53ece74f6 | 2021-03-03 | vr.zig | Recovering replicas took part in view changes, which VRR section 4.3 forbids because it can lose data. | safety |

**Nacks and truncation (CTRL)** (7)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 97faa1caa | 2022-06-01 | replica.zig | Ops too old to fit in a DVC's attached headers were counted as nacks, so a possibly committed op could be discarded. | safety |
| 76b818378 | 2021-09-05 | replica.zig | The new leader could hold a header gap that nobody could repair; added discard_uncommitted_headers (whose own bug is 97faa1caa5). | liveness |
| 5e51bfcba | 2021-09-04 | replica.zig | The nack threshold was derived from quorum_view_change instead of replica_count - quorum_replication (+1 if faulty), which is over-strict with flexible quorums. | liveness |
| e95d7cfd9 | 2021-09-03 | replica.zig | Cluster of two: an op faulty on the old leader can be neither repaired nor nacked; the new leader now discards it when it is not faulty locally. | liveness |
| a12c2cfa0 | 2021-09-03 | replica.zig | The cluster-of-two nack quorum required a nack from the replica itself. | liveness |
| 0358dbf64 | 2021-04-14 | vr.zig | on_nack_prepare asserted that the slot is faulty although dirty-only is allowed. | crash |
| 24a4d07df | 2021-04-12 | vr.zig | The quorum-counting switch had no .nack_prepare case and fell through to unreachable. | crash |

**Superblock** (5)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| c652ff4eb | 2022-10-24 | superblock.zig | Repair order ignored the slot in which a copy was found, so a torn repair write could regress the working quorum; a corrupt copy index was also used as a bitset index. | safety |
| 4a65d38a5 | 2022-10-24 | superblock.zig | Implicit struct padding inside the checksummed area. | crash |
| 7ad0e4809 | 2022-10-08 | superblock.zig | Over-strict assertion that staging equals the header being written. | crash |
| c9afb5e37 | 2022-10-04 | superblock.zig, replica.zig | The replica checkpointed the same op again after recovery, and view_change compared against a stale working header. | crash |
| 03c81e571 | 2022-10-03 | superblock.zig | Bad copies were not repaired after open, so the next checkpoint could lose the parent quorum. | liveness |

**Checkpoint and WAL-wrap bounds** (4)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| edb678c20 | 2022-10-25 | replica.zig | repair_header accepted op <= op_checkpoint, which could overwrite the header of a newer WAL wrap. | safety |
| bb0053dd0 | 2022-10-04 | replica.zig | All replicas acking the trigger op does not prove that they have checkpointed, so a WAL wrap could overwrite ops still needed (stopgap). | safety |
| 0c9907e32 | 2022-08-05 | replica.zig | Off-by-one in op_checkpoint_trigger allowed overwriting slots that were not checkpointed yet. | safety |
| dffa7c5c0 | 2022-08-05 | replica.zig | view, view_normal, commit and op_checkpoint were initialised from the root prepare instead of the superblock. | safety |

**Quorum sizes for one or two replicas** (2)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 0ad9eb45d | 2021-08-24 | replica.zig | With two replicas f+1 is 1, so one replica alone could commit or form a DVC quorum (split brain). | safety |
| 86617f2a5 | 2021-04-29 | vr.zig | Quorum thresholds computed to 0 for clusters of one or two; incomplete fix, finished by 0ad9eb45da. | liveness |

**Clock and timeouts** (2)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 436fca597 | 2021-08-26 | clock.zig | Clock samples with a round-trip time of 0 were rejected. | liveness |
| 9d2450fb1 | 2021-04-15 | vr.zig | The view-change timeout was 6000 ticks against 500 for the normal timeout. | liveness |

### 2023

**Faulty bit lost, giving a wrong nack** (3)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 160d9a58f | 2023-01-26 | replica open() | Loading the superblock's vsr_headers into the journal cleared the slot's faulty bit. | safety |
| d8e3f429f | 2023-04-19 | on_start_view | Installing SV headers dropped the faulty bit, so a committed op could be nacked. | safety; crash |
| f86411565 | 2023-04-20 | journal.set_header_as_dirty, open() | faulty was cleared for a reserved slot, and open() loaded headers of the previous wrap. | safety |

**State advertised before it was durable** (6)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 57978be80 | 2023-02-03 | send gate | Pings were dropped while the view was not durable, which blocked clock synchronisation. | liveness |
| 59dabb9ce | 2023-02-07 | view_durable_update | SV was never sent once the view became durable (regression from PR 426). | liveness |
| 5aa512340 | 2023-02-08 | SV send | SV was sent before log_view was durable. | safety |
| 6bd611b0e | 2023-03-03 | solo open() | A solo replica reused its view after truncating a torn prepare, so one view had two versions of an op. | safety |
| 593009c28 | 2023-04-21 | solo open() | R=1 became normal before its view update was durable; WAL recovery then dropped a committed op. | safety |
| 8df8ffe7a | 2023-05-09 | prepare_ok send | prepare_ok was sent before log_view was durable. After a crash the replica treats the view as unfinished, and the acked op can be nacked. | safety |

**Nack and present accounting in DVCs** (5)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 58ead15e4 | 2023-03-27 | DVC quorum | An implicit gap in the DVC meant both "never prepared" and "corrupt", and the quorum was evaluated only once, at exactly the threshold. | safety; liveness |
| f2358d6c0 | 2023-04-04 | DVC quorum | The view started although no DVC sender held a copy of a pipeline prepare. | liveness |
| a5c046974 | 2023-05-09 | DVC quorum | "Present" was inferred from "not nacked and not blank", so a faulty prepare with a known header counted as a copy. | liveness |
| beacc45db | 2023-05-11 | on_do_view_change | The duplicate-DVC comparison ignored the `present` bits (issues 773, 774). | crash |
| 8c9f3466e | 2023-06-30 | DVC quorum | Nack and present are not exclusive (a dirty slot being written is both), but the receiver treated nack as absent. | liveness |

**Head op after recovery, WAL recovery decisions** (11)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 18e178ace | 2023-01-21 | replica open() | A replica with a corrupt entry right of its highest op trusted that op as head. Added recovering_head. | safety |
| e66c738f4 | 2023-01-23 | replica open() | header_with_op(0) was null. | crash |
| 688aeba9b | 2023-01-25 | journal recovery | Ops truncated by a view change but not yet overwritten on disk came back as head. | safety |
| c52798d45 | 2023-02-08 | replica open() | A WAL op was left above the durable DVC head, and open() asserted log_view == view. | crash; safety |
| d4fc6fa5d | 2023-03-08 | replica open() | Asserted that only a new primary can have WAL ops above the durable head. | crash |
| f99b896b0 | 2023-03-08 | replica open() | Edge case in the intersection of the durable SV headers and the WAL. | crash |
| 6564cb360 | 2023-03-11 | op_head_certain | Asserted op_checkpoint <= op and trusted a faulty head slot. | crash; safety |
| 676407a9e | 2023-03-28 | replica open() | `unreachable` when no durable header was usable. | crash |
| bd4817ace | 2023-05-17 | journal recovery | Out-of-view headers were replaced by reserved ones before the recovery decision, which faked case @H and a spurious recovering_head (issue 783). | liveness |
| b9ee70723 | 2023-05-24 | journal recovery | cut_view_range asserted that the header is not null (issues 797, 798; regression of bd4817ace2). | crash |
| 8e2779ba5 | 2023-06-12 | op_head_certain | A faulty op_checkpoint slot may have held op_checkpoint_trigger, an acked head, so the head went backwards (issue 869). | safety |

**Leaving recovering_head** (8)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 0e81cffa7 | 2023-01-25 | on_start_view | Needless view_durable_update tripped an assertion. | crash |
| ae3c9944c | 2023-02-04 | on_start_view | An SVC was sent on the way from recovering_head to normal. | liveness (minor) |
| c4933105b | 2023-02-04 | request_start_view | The replica asked itself for an SV. | liveness; crash |
| 6c002dfc9 | 2023-03-08 | on_start_view_change | recovering_head ignored SVCs, and the full-quorum threshold for the first checkpoint was wrong. | liveness |
| 975231d28 | 2023-03-17 | ignore_repair_message | Replicas in recovering_head or in another view refused to help repair. | liveness |
| c69d5fdd4 | 2023-03-20 | ignore_view_change_message | Asserted view > 0 for start_view. | crash |
| 66ec3f7bc | 2023-05-29 | on_start_view | Any old SV was accepted, so the head could be too low, an implicit nack of an acked op. Fixed with a nonce in RSV/SV. | safety |
| 510c8d7e1 | 2023-06-02 | on_start_view | An SV with op == self.op was ignored. | liveness |

**DVC/SV header coverage and commit_max** (8)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 894ab9737 | 2023-01-06 | new primary log selection | op_canonical was set to the gap instead of gap - 1, a header that does not exist. | liveness; crash |
| f61e0fcee | 2023-01-06 | DVC construction | Headers left of a gap in a backup's suffix were omitted, so there was no usable head. | liveness |
| 024087c23 | 2023-01-25 | DVC construction | The DVC was rebuilt from the journal after a crash and could differ from the one already sent. | safety |
| a328c3a5a | 2023-01-28 | DVC construction | A recovered former primary stopped at a gap right of the durable SV and sent too few headers. | safety |
| 23a2aaedd | 2023-01-28 | new primary | SV headers were persisted before repair and nack truncation had finished. | safety |
| 303f60579 | 2023-02-05 | DVC construction | The computed anchor was used instead of the durable SV's head. | safety; liveness |
| e4241d685 | 2023-03-09 | new primary commit_max | commit_max was not derived from the DVC anchor and pipeline bound. | safety (hardening) |
| e0f28eb2a | 2023-03-10 | DVC construction | The DVC was built from the journal although the SV headers belonged to the next wrap, so the op went backwards. | safety |

**Abdication, asymmetric partitions, lost messages, timeouts** (9)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 049dbe761 | 2023-02-07 | SVC protocol | A single SVC bumped the view before a quorum wanted it. Now an SVC is a vote and the view only moves on a quorum. | liveness |
| a56bfbc09 | 2023-02-14 | primary heartbeat | A primary whose prepares fail but whose heartbeats arrive never stepped down. Added primary_abdicating and a monotonic heartbeat timestamp. | liveness |
| 3fa9a724c | 2023-02-16 | prepare_timeout | The timeout did nothing while the pipeline head was committing. | liveness |
| 14ccd1588 | 2023-02-22 | timeouts | prepare_timeout was not reset after a quorum, and every SVC restarted the SVC window. | liveness; performance |
| c7d9a9989 | 2023-02-22 | abdication | Deadlock for R=2 (stopgap, replaced by e699c943a1). | liveness |
| e699c943a | 2023-02-23 | request_start_view | No retry after a lost SV. | liveness |
| cbd4e0055 | 2023-03-08 | new primary | A new primary that lags a checkpoint must give up the view, but did not. | liveness |
| 95820d53c | 2023-03-17 | new primary | It kept giving up although no DVC sender had the next checkpoint either. | liveness |
| db891999d | 2023-12-21 | ping/pong | Pings and pongs carried view = 0, so an old primary never learned of the newer view. | liveness |

**WAL eviction versus checkpoint** (7)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 4f4e7ebb1 | 2023-01-21 | repair() | Repair expected the commit_min header to be in the log. | crash |
| a3109edde | 2023-02-03 | commit heartbeat | Needed the commit_max header although it can be the overwritten checkpoint op. | crash |
| 507baa8b6 | 2023-02-23 | repair order | Repair went newest first and not below op_checkpoint, so the oldest prepares were overwritten before lagging replicas could fetch them. Added op_repair_min. | liveness |
| ef7e8a0f0 | 2023-02-28 | request_prepare, SV | A backup could not advance its head using old-view prepares. Now RSV/SV with hook headers of the previous wrap. | liveness |
| 92c1101c1 | 2023-03-08 | SV headers | SV carried one hook header, but two checkpoint triggers may be needed. | liveness |
| 52a473770 | 2023-06-01 | primary | The primary overwrote a WAL op before a backup quorum had checkpointed (workaround, replaced by 8ae07501bf). | liveness |
| 8ae07501b | 2023-12-06 | checkpoint interval | Preparing trigger + 1 overwrote prepares of the old checkpoint before the new one had a quorum. Fixed by one extra pipeline of slots. | liveness |

**Commit path and repair scheduling** (7)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 89b249e84 | 2023-04-26 | repair() | Commits started only once every prepare had been repaired. | performance; liveness |
| 6406a5db3 | 2023-04-28 | journal reads | Repair reads starved the commit path's read. | crash; liveness |
| 08619e3b6 | 2023-05-02 | on_repair | Already committed prepares were not acked. | liveness |
| 145717c9b | 2023-05-02 | journal reads | The commit path can need two reads at once (#749). | crash |
| 20a2ee482 | 2023-05-30 | request_blocks | Block requests were dropped when the views differed. | liveness |
| eb1d17c4c | 2023-06-28 | repair peer choice | Round-robin choice resonated with periodic loss. | liveness |
| a8c27b48c | 2023-07-13 | new primary | The pipeline was rebuilt while a commit from an earlier primaryship was still prefetching; the op was then popped without a quorum flag. | crash (safety risk) |

**State sync and divergence** (9)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 639f4d32c | 2023-05-31 | prepare_ok | prepare_ok carried no checkpoint id, so a diverged replica could ack. | safety (missing check) |
| d6bbb6ce9 | 2023-06-05 | SyncTrailer | "Not ready yet" and "already received" were swapped. | crash |
| 4059223f1 | 2023-06-07 | sync trailers | The reply was not limited to the message body size. | crash |
| cccc3e0f6 | 2023-06-09 | valid_hash_chain | Assumed op > op_checkpoint (issue 865). | crash |
| eec24593f | 2023-06-15 | sync target quorum | The threshold was the view-change quorum, which an even split cannot reach (issue 856). | liveness |
| 93460fd7b | 2023-06-16 | sync cancel | Invalid assertion in sync_cancel_commit_callback (issue 881). | crash |
| 8f55dfed0 | 2023-06-21 | sync target | Returned early when the candidate quorum was unchanged, although `commit` was already canonical. | liveness |
| e38ec867a | 2023-07-13 | sync trailers | assert(size > offset) fails when both are 0. | crash |
| 0989b1f40 | 2023-12-04 | prepare | Prepares carried no checkpoint_id, so divergence could go unnoticed for more than one checkpoint. | safety (missing check) |

**Client sessions, replies, client** (9)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| e1170e5e0 | 2023-01-14 | StateMachine.prepare | An application-supplied nonzero timestamp hit an assertion in the primary. | crash |
| 0b1996e7b | 2023-04-03 | superblock open | context.copy was not reset before read_client_table, giving a false "client table lost" panic. | crash |
| 1d337943a | 2023-04-24 | replies | A reply carried the prepare's old view, so the client sent its next request to the old primary and was evicted (#662). | liveness (client) |
| 79e26d0b8 | 2023-05-11 | session eviction | Asserted reply.context == 0. | crash |
| 624a2f264 | 2023-06-07 | ClientSessions.put | Backwards assertion (`>` instead of `<`). | crash |
| 54c178b5e | 2023-06-09 | HashMap.fetchRemove | Did not restore `available`. | resource; crash |
| 062ac290c | 2023-07-11 | client | The limit on outstanding requests was checked after get_message. | crash (client) |
| 31a003a32 | 2023-10-09 | client | messages_available was only given back when refcount == 1. | resource; liveness (client) |
| 97c5cb100 | 2023-11-06 | ClientReplies.ready | A next_tick gap let a reply repair take the free Write before the commit used it. | crash |

**Grid, free set, manifest, bounds** (11)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 2d56a898a | 2023-01-17 | superblock manifest | Table extents were keyed by address only (issue 403). | safety (storage) |
| 4f072df8e | 2023-08-17 | grid | A failed read removed the cache entry even with cache_write = false. | performance |
| 2f00011a5 | 2023-08-22 | grid | Invalid assertion after a latent read error. | crash |
| ab1154054 | 2023-08-24 | superblock | grid_blocks_max and data_file_size_min left out the client_replies zone. | resource |
| cb317b86f | 2023-09-11 | grid repair queue | Table blocks were subtracted twice (underflow), and cancelled tables were requested again. | crash |
| fd1ccc788 | 2023-09-25 | manifest log | The extent map was sized for active tables but also held removed ones. | crash |
| 6bbf85d2a | 2023-09-28 | storage | A read at or past end of file panicked. | crash |
| e45e006f0 | 2023-09-28 | grid, superblock | Verify compared the whole block instead of header.size bytes, and the free_set buffer was not sector aligned. Hidden because tests used block_size == sector_size. | crash |
| 9f7a63f42 | 2023-11-07 | GridBlocksMissing | Asserted that a table is enqueued only once (issue 1273). | crash |
| 118036a1d | 2023-11-28 | FreeSet.acquire | The index was updated for the shard the search started in, not the shard of the acquired block. | performance; resource |
| 62d2f07b6 | 2023-12-15 | checkpoint trailer | reserve(0) assertion (theoretical). | crash |

**Invalid assertions on legal protocol states** (8)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 5bf2b0b14 | 2023-01-22 | repair_prepares, view change | Off by one in op - commit_min, and an assertion read the new status instead of the old one. | crash |
| bb52a37d4 | 2023-01-27 | new primary | Bound used commit_max before the new primary had updated it. | crash |
| f6b19c9bd | 2023-03-09 | set_op_and_commit_max | Assumed that SVs are recent. | crash |
| 7a83d6f87 | 2023-03-20 | on_do_view_change | Used op_checkpoint_max instead of op_checkpoint_trigger. | crash |
| f39ec75ec | 2023-03-21 | on_start_view | A rebase brought back a stale `unimplemented("state transfer")`. | crash |
| 4117693d4 | 2023-04-26 | repair() | Asserted commit_max <= op. | crash |
| 5b0863797 | 2023-04-27 | repair() | Asserted dirty.count == 0 when commit_min == commit_max (seed 4085713716653749563). | crash |
| 6f7c81c8f | 2023-07-14 | repair() | Assertion added by a8c27b48c5 ignored that commit_min may already have advanced (seed 2921910364699353307). | crash |

**IO, bus, startup, language** (10)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 33a7f1496 | 2023-01-23 | storage.on_next_tick | The same IO completion was scheduled twice. | liveness (deadlock, UB) |
| d19690b10 | 2023-02-08 | message bus | The accept socket was not closed in deinit. | resource |
| f1c0ef380 | 2023-03-09 | message bus | `unreachable` for an unexpected peer id (regression of bc49485e0e). | crash |
| ed3596478 | 2023-08-14 | create_view_change_message | The narrow BoundedArray.len of Zig 0.11 overflowed at len + 1. | crash |
| 0a3f24f6c | 2023-08-17 | checksum | The message was passed to AEGIS as secret text, not as associated data. | safety (hardening) |
| 128b9662a | 2023-08-18 | io/linux | Distribution kernel release strings failed SemanticVersion.parse. | crash (startup) |
| 5cadb77b6 | 2023-08-18 | message pool | Buffers were freed with their alignment cast away. | resource |
| ce6e8c14b | 2023-10-02 | DVC blank headers | zeroInit changed the bytes of a blank header. | safety (latent) |
| 61b59d3e3 | 2023-10-10 | parse_address | string.len - 1 underflow. | crash (startup) |
| fcc240a85 | 2023-12-04 | demuxer | Wrong assertion added by 18be2e6d38 on the same day. | crash |

### 2024

**State sync** (17)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 5e04ff2e5 | 2024-07-30 | replica, superblock, sync | Checkpoint and log were fetched by separate protocols, so they could be physically disjoint (checkpoint ahead of log) or come from different views. | liveness (most of the cluster in recovering_head), also crash in valid_hash_chain |
| 87682f7cd | 2024-11-07 | replica sync | Sync needed two SVs: the first started cancellation, the second did the work. | liveness (stuck cluster) |
| 7ecd69794 | 2024-12-30 | replica sync, message pool | recovering_head nonce check ran again after the same SV had already bumped self.view. The retained SV also had no pool slot and was not released in deinit. | crash |
| eced32a8e | 2024-02-27 | replica sync | Syncing to a checkpoint from a newer view left the log disconnected from that checkpoint. | crash (hash-chain asserts) |
| 999489a83 | 2024-02-28 | replica sync | Sync-target jump compared `view`, not `view_durable`. | crash |
| 8f6dcae0d | 2024-03-13 | replica sync | A recovering_head replica never updates view_durable, so it could never meet the condition for persisting the synced checkpoint. | liveness |
| bc3dd07cf | 2024-01-22 | replica sync | A checkpoint was a valid target only if a quorum of pings agreed on it ("canonical"). | liveness |
| 749a9f4e3 | 2024-08-28 | replica sync | Stateless repair_stuck() let any SV move a lagging replica from WAL repair to state sync. | performance (needless sync) |
| 755f0e7b5 | 2024-03-14 | sync and upgrade | upgrade_release stayed set after syncing a checkpoint whose last bar was only partly upgrade ops. | crash |
| 8b5363f80 | 2024-01-30 | sync, client replies | Sync was declared complete while repaired replies were still in flight, so they were not repaired after a restart. | safety (durability) |
| 4b64528e3 | 2024-01-29 | sync, client replies | Reply writes started before sync do not match the newly installed client_sessions. | crash |
| 9a81037f6 | 2024-03-15 | superblock | Checkpoint wrote sync_view from the current view. | crash |
| 3d36c98d8 | 2024-03-18 | commit pipeline | Every commit stage was a cancellation point, including cleanup, which performs the release transition. | crash (release mismatch) |
| e071eb647 | 2024-03-18 | commit pipeline | Follow-up to the above: `.cleanup` was wrongly listed as unreachable on cancel. (inferred) | crash |
| 383146509 | 2024-08-29 | sync | Assert used `<` where commit_min may equal the checkpoint trigger. | crash (overstrict assert) |
| 9c575b5a4 | 2024-03-18 | sync | Asserted that the op after the synced checkpoint chains to it, which is only true after repair. | crash (overstrict assert) |
| ea05c21e7 | 2024-03-12 | upgrade, repair | Asserts assumed that in-memory view_headers were already durable. | crash (overstrict assert) |

**View change, truncation, nacks, repair** (13)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| cc4927e47 | 2024-11-18 | journal recovery | View-range truncation also looked at redundant headers, before the recovery decision. The slot became clean and reserved, so the replica could nack an op it had acked. | **safety** (loss of an acked op) |
| 10e3f5106 | 2024-02-13 | view change | SV headers belonging to the next log wrap were not installed in the journal, so they were missing from the next DVC. | liveness (extra repair, weaker nacks) |
| 200236fa2 | 2024-02-14 | DVC quorum | No implicit nack for a header older than the canonical log_view when the canonical log has no header at that op. | liveness (view change never completes) |
| ba43e56d6 | 2024-09-18 | view headers | A backup's durable SV headers were built from self.op and could contain gaps. (inferred) | crash |
| 134e6ef12 | 2024-10-09 | view headers | Assert op_min <= op_repair_min is false for a backup with a missing root op. (inferred) | crash (overstrict assert) |
| 1d3ac71cf | 2024-01-24 | view change, standby | A standby followed an SVC into a higher view. | liveness (standby locked out) |
| 03958b598 | 2024-08-23 | view change, forfeit | A lagging primary forfeited although the newer checkpoint was not known to be durable. (inferred) | liveness |
| 1c7f1604d | 2024-12-30 | repair | Replicas in view_change ignored header/prepare/reply requests from backups. (inferred) | liveness |
| fa224e06a | 2024-12-16 | view change, pipeline repair | WAL read issued in an old view was accepted after the view had advanced by a multiple of replica_count. | crash |
| 537bd807f | 2024-01-26 | repair | SV headers beyond the current checkpoint were skipped and never requested again. | liveness |
| 139627038 | 2024-08-26 | repair | Prepares were not requested until every header was repaired. (borderline) | liveness |
| a1ebdae4e | 2024-07-25 | repair, commit | Missing headers from before the checkpoint blocked commit. | liveness |
| 3d021fdd5 | 2024-02-20 | on_prepare | op advanced before commit_max, breaking commit_max >= op - pipeline. | crash |

**WAL and journal** (6)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| ac89339d5 | 2024-12-31 | journal write | Two writes to one slot; the older completion marked the slot clean while the newer one was overwriting it. | safety (clean slot with wrong contents; caught by an assert) |
| 417a23f2b | 2024-11-08 | journal read | Asserted that a mismatching read implies the header has been replaced. | crash |
| 213b3959d | 2024-03-29 | journal recovery | A slot with one op in two views, below the checkpoint, made the head uncertain. | liveness (recovering_head) |
| d178f556a | 2024-07-05 | recovery | Assert about faulty headers did not allow for headers patched in from the superblock. The assert came from 8acda4e94e. | crash (overstrict assert) |
| 3083cc44a | 2024-12-12 | recovery | op_maximum() returns 0 for both "only root" and "nothing valid". | crash |
| 41b47768a | 2024-12-28 | replication | replicate() asserted header.view >= self.view. (inferred) | crash (overstrict assert) |

**Primary liveness, clock, quorums** (4)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 7e211a63e | 2024-09-13 | primary, clock | A primary with an unsynchronised clock dropped every request but kept sending heartbeats. | liveness (cluster deadlock) |
| 129d1b983 | 2024-07-05 | clock | Clock required a majority, not the replication quorum. | liveness |
| 9fbf69a9a | 2024-12-10 | primary retry | The first retry always went to the same next-in-ring replica. | performance (>1 s per prepare) |
| 7fc9d8d2e | 2024-12-16 | timeouts | backoff() overwrote the base interval permanently. | performance |

**Client sessions and replies** (5)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 1955acc45 | 2024-07-24 | sessions | Request with a session older than the stored one was silently dropped. | liveness (client stuck) |
| e13eff7c4 | 2024-08-07 | sessions | Request with a different release in mid-session was not answered with an eviction. | liveness (client stuck) |
| 4db067f8d | 2024-02-05 | replies | A failing read that completed after a repair write set faulty again. | crash |
| c0ee15983 | 2024-11-20 | replies, checkpoint | Checkpoint asserted that no reply writes were executing, but a repair write may be. | crash |
| e920f13be | 2024-03-08 | execute | Reply carried the replica's own release, not the prepare's. | safety (replies differ between replicas) |

**Upgrades** (2)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 96fd8a450 | 2024-11-27 | upgrade quorum | Quorum was replica_count - 1, so a partial cluster could upgrade. (borderline) | liveness (redundancy lost) |
| c127bd675 | 2024-05-31 | upgrade, solo | Upgrade request-to-self was ignored while the view was being persisted, but the sender asserted success. | crash |

**IO, message bus, storage, other** (15)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 887c8de8a | 2024-11-12 | linux IO | EAGAIN on read treated as impossible. | crash |
| 1928cf6c4 | 2024-12-18 | linux IO | io_uring keeps the fd, and so the flock, alive after the process dies. | crash at start |
| 799a1131a | 2024-11-05 | linux IO | Fixed probe filename for the direct-IO check. | crash at start |
| a590169d1 | 2024-05-08 | windows IO | Format overwrote an existing file and ignored the directory part of the path. | safety (data loss, Windows only) |
| a617af7cc | 2024-11-13 | message bus | Close callback removed the map entry by client id, even if a newer connection owned it. | crash |
| 94b6f6412 | 2024-10-16 | message bus | deinit() did not close client connections. | resource (later clients hang) |
| 99cd0dc65 | 2024-10-28 | message bus | deinit() terminated connections that were already terminating. | crash |
| 0caf44984 | 2024-03-20 | message bus | Header pointer cast assumed 16-byte alignment. | crash |
| 5beb02c86 | 2024-03-11 | ping | Variable-size ping body misaligned the next message. | crash |
| 25598da99 | 2024-12-04 | LSM manifest | Table limit exceeded without a clear error; Pace fields overflowed u32. (borderline) | crash |
| 8a26887b3 | 2024-12-18 | header repair | One header gap repaired per round trip. (borderline) | performance |
| dae675ea1 | 2024-11-02 | grid repair | Cycling index was missing +1, so a request could start from the same faulty block again. (inferred) | liveness (slow block repair) |
| 42e190198 | 2024-04-15 | scrubber | A tour skipped the value blocks of a table whose index block was corrupt. | resource (scrub coverage only) |
| 4fa955a01 | 2024-03-15 | AOF recovery | Asserted not in AOF recovery on a path that recovery uses. (inferred) | crash |
| dde2b542b | 2024-03-12 | client | Division by a zero event size. (inferred) | crash |

### 2025-2026

**WAL, superblock and flush ordering** (13)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 190f8bfc3 | 2025-01-27 | journal recovery table | Same op, different view was decided `fix`, so a stale prepare was accepted as clean. | safety |
| ed329c5c2 | 2025-01-17 | journal `header_sector` | The header sector was built while the faulty bit was still set, so a just-repaired slot got an invalid redundant header. | liveness |
| f0d88e371 | 2025-01-20 | journal `write_prepare_on_write_header` | An entry removed and re-added during its header write was marked clean although the redundant header was reserved. | safety (durability) |
| 7cd9d79a9 | 2025-01-24 | journal `writing()` | Assumed the write IOPs were in chronological order. | performance (author saw only retries) |
| 97e773086 | 2025-05-09 | replica `repair_prepares` | Repair started at last requested op + 1, so op 0 was never requested. | liveness |
| 1571fd88f | 2025-01-28 | grid read | Asserted that sector padding read from disk is zero. | crash |
| 1ea02eb5f | 2025-01-28 | journal read | Same mistake for WAL prepares. | crash |
| 225519836 | 2025-01-29 | grid, journal | Bad padding was tolerated rather than repaired. Now treated as corruption. | safety (integrity) |
| cac302db9 | 2025-01-28 | superblock | `checksum_padding` was not validated. | safety (integrity) |
| f38f29214 | 2025-01-28 | superblock | The `copy` index is outside the checksum and could be used while corrupt. | crash |
| 2ac483649 | 2025-04-11 | journal read | Overlap assert used strict `>`, so it rejected an exactly adjacent buffer. | crash |
| 689ac4a9e | 2026-09-15 | journal header write | The same assert at a second site, missed for 17 months. | crash |
| 306620e69 | 2026-11-26 | storage, checkpoint (macOS) | Since 1ed4b25f7, grid writes were flushed only at the last compaction beat, before the checkpoint trailers were written. The superblock could reference unflushed blocks. | safety (durability) |

**State sync, grid and repair** (14)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 772c76a88 | 2026-07-01 | replica `on_block`, GridBlocksMissing | Non-table blocks were queued for repair best-effort. On overflow a block was served from the network and never written locally. | safety (durability) |
| b8c5f36c8 | 2026-03-17 | grid read path | A coherent read queued behind a non-coherent one without looking in the write queue, so a block still being written was "repaired". | crash |
| a792cefc4 | 2026-03-16 | grid `checkpoint_durable_join` | Asserted that queued writes are all repairs; trailer writes can be queued too. | crash |
| 0abe1880f | 2025-05-19 | grid `fulfill_block` | Release assert ran before the block was matched to a request. | crash |
| 1717efc22 | 2026-09-11 | read_global_queue | Always scanned from the head, so blocks further back were never requested. | liveness |
| 850a97bda | 2026-04-09 | block repair | Cyclic start index moved in step with the replica choice, so the same block kept going to the same replica. | liveness |
| 6b3780d9f | 2026-04-01 | repair timeouts | No jitter, so request patterns repeated. | liveness |
| e94050aa7 | 2026-04-06 | repair budget | A fixed-period budget timeout, which 6fa8c1500 made trigger repair, cancelled out the jitter. | liveness |
| 6fa8c1500 | 2026-04-02 | repair budget | Expired requests returned budget but did not restart repair. | liveness |
| e1082a878 | 2026-03-21 | grid repair budget | One global budget could be held entirely by a slow or dead replica. | performance |
| 92117fc68 | 2025-08-17 | journal repair budget | `repair()` reset the timer that refills its own budget. | liveness |
| 1f9008f08 | 2025-08-15 | grid repair budget | Duplicate requests for a block used budget that was returned only once. | performance |
| 19840aaee | 2025-08-08 | trailer sync | Blocks were requested only on a timer of about 500 ms between trailers. | performance |
| 0df075006 | 2025-08-25 | state sync | Table sync restarted from scratch at each new target. | liveness |

**Replica protocol** (10)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| aefc3b675 | 2025-02-11 | `write_prepare_callback` | The loopback queue was flushed after `repair()`, which can queue a second prepare_ok. | crash |
| 547ff618a | 2025-03-22 | `repair_pipeline_read_callback` | Did not recheck for a header break after the asynchronous read. | crash |
| c0d9e1248 | 2025-07-18 | commit stall | Asserted that no replica has committed beyond the new primary. | crash |
| f7fb40563 | 2025-05-29 | `on_prepare` replication | A reformatted replica on an older release re-replicated a newer-release prepare it had authored. | crash |
| a1c04becc | 2025-06-12 | commit timing | Asserted real time >= prepare timestamp. | crash |
| 2b2753992 | 2026-05-29 | `ignore_ping_client` | Evicted idle clients were never told and held a connection slot. The commit also removes an unmentioned crash: `self.primary()` asserts normal status but was called without a status check. | resource, crash |
| 419c24312 | 2025-01-07 | abdicate timer | Not stopped when the pipeline drained. | liveness |
| c35b5e6ef | 2025-03-11 | prepare timeout | Reset condition was always false. | performance (41 s to 12 s in the author's benchmark) |
| 456e9082f | 2025-09-26 | `repair()` | Returned early on any header break above the checkpoint, blocking commits that were possible. | liveness |
| c9a6a2945 | 2025-09-02 | PRNG seed | Seeded from the replica index, so every restart replayed the same choices. | liveness |

**Client and message bus** (6)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| a1f4e7ef9 | 2025-03-21 | client retries | After one lost request the client went round the whole ring before trying the primary again. | liveness |
| 9720e47bc | 2026-06-01 | bus accept path | No reclaim on accept, so clients could lock out lower-index replicas. | liveness |
| d3167b87f | 2026-05-29 | client `register` | First ping_client was sent only after 30 s, so replicas could misclassify the peer. | liveness |
| 181ee99db | 2026-11-25 | client `on_messages` | `assert(!self.evicted)`, added by 1e3e472fd, fails when another connection delivers a message after eviction. | crash |
| caa7cd9f1 | 2025-09-16 | bus receive | Suspended the message before checking the peer, so a buffer could be invalidated twice. | crash |
| 9ec67bde4 | 2025-02-21 | `Command` enum | Removed command numbers caused a switch on a corrupt enum value. | crash |

**IO backends and tooling** (17)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| df12dc817 | 2026-12-04 | epoll (client) | The same socket was registered twice, for IN and for OUT, which epoll rejects. | liveness |
| 015a320a7 | 2026-12-05 | epoll (client) | Events carrying only ERR or HUP completed nothing. | liveness |
| 0744e0ec8 | 2026-12-15 | macOS accept | `setsockopt` EINVAL was treated as unreachable. | crash |
| 879f60dc7 | 2026-10-16 | errno decoding | Raw Linux syscall results were decoded with the libc errno function. | crash |
| 5713a299a | 2026-05-13 | Linux `event_listen` | Passed an undefined context pointer. | crash |
| 8efaa7e2b | 2026-08-24 | socket buffers | Exact division of a size reported by the kernel. | crash |
| 9e708b88c | 2026-03-23 | data file lock | The kernel releases the lock late after SIGKILL; too few retries. | crash at start |
| 5ccedf523 | 2026-10-09 | data file lock | Same; raised to 40 retries of 50 ms. | crash at start |
| 4c4e370a0 | 2026-10-30 | Windows connect | Bound an IPv4 address to an IPv6 socket. | liveness |
| e341d60f8 | 2026-03-29 | Windows event loop | Busy loop when only timeouts were pending. | performance |
| 96285969f | 2025-01-01 | Windows data file | Read-only open asked for write access and called fsync. | crash (tool) |
| bffe34e71 | 2026-05-07 | reformat | Ran the event loop from inside an event-loop callback, underflowing the timeout count. | crash |
| 12a9fa84d | 2025-02-20 | multiversion | Assumed the binary on disk is the one running. | crash |
| 197dc11c2 | 2026-10-26 | multiversion | `/proc/self/exe` ends in " (deleted)" if the binary was replaced. | crash |
| 744e8fe1f | 2026-05-11 | multiversion (Mach-O) | Asserted on duplicate CPU entries instead of returning an error. | crash |
| ab3a2765d | 2026-11-06 | multiversion | Temporary executable (256 MB) was never deleted on macOS and Windows. | resource |
| 4f12e3582 | 2026-11-26 | AOF `skip` | Missed a magic number split across two reads. | safety (tool drops entries) |

**Never on the main branch** (13)

| Commit | Date | Component | Cause | Effect |
|---|---|---|---|---|
| 188beff99 | 2026-07-03 | introduced by 772c76a88 | Scrub capacity came from two counters released at different times. | crash |
| 82b523318 | 2026-07-07 | introduced by 188beff99 | Scrub counter not decremented when a scrub fault became a table sync. | resource, scrubber stops repairing |
| 54978764b | 2026-05-09 | introduced by 52e149b75 | Grid cancel reused repair-write blocks that a reader still referenced. All other reset paths release and re-acquire correctly. | crash, memory safety |
| 67d3be3d3 | 2025-01-16 | introduced by same PR | Assert that in-memory and on-disk released blocks agree; false during an upgrade. | crash |
| ee4e7874c | 2026-03-25 | introduced by e1082a878 | A block could not be requested again until its request expired. | liveness |
| 3d77d6546 | 2025-08-16 | introduced by 19840aaee8 | View-changing backups stopped requesting blocks. | liveness |
| 09f00bf64 | 2025-07-18 | introduced by b1f0b6e3f3 | View-change repair stopped broadcasting get_prepare. | liveness |
| 7830e769e | 2025-07-21 | introduced by same PR | `jump_view` charged get_view to the repair budget and could be starved. | liveness |
| fefb35818 | 2026-02-03 | introduced by 8c7473416 | Assert re-read the clock; a process pause makes it fail. | crash |
| 1c3dfec5c | 2025-03-25 | introduced by a1f4e7ef92 | Asserted `attempts > 0`, but the u8 wraps by design. | crash |
| 310765f4c | 2026-10-15 | introduced by b93fd3e0b | `sleep` compared an unwritten `remaining` field by field. | crash |
| 98a565402 | 2026-09-22 | introduced by 445384a589 | Epoll completion state not cleared on all paths. | crash |
| 81223082e | 2026-09-29 | introduced by 445384a589 | Timer assert had the comparison reversed. | crash |

---

## Appendix B. Excluded commits

713 commits whose message matched a keyword but that do not repair a bug of the running system.

| Class | 2021-2022 | 2023 | 2024 | 2025-2026 | Total |
|---|---|---|---|---|---|
| Tests, simulator, tools | 18 | 22 | 28 | 28 | 96 |
| Documentation, comments, logs, metrics | 28 | 20 | 31 | 34 | 113 |
| Not released, reverted or duplicate | 5 | 0 | 13 | 0 | 18 |
| Assertions and hardening without a change in behavior | 40 | 50 | 37 | 37 | 164 |
| Build, compiler, Zig version | 32 | 19 | 9 | 8 | 68 |
| Refactoring | 24 | 41 | 25 | 57 | 147 |
| Features, design, tuning | 47 | 16 | 22 | 17 | 102 |
| Storage engine only | 5 | 0 | 0 | 0 | 5 |
| **Total** | **199** | **168** | **165** | **181** | **713** |

**2021-2022**

- Tests, simulator, tools: 18c1ca900 55397c50e 143ccc760 7c0a5a37c 8177ab942 d1e9b6e4b 107cafc6d 38c504bc3 99406139e 7d71139fd 18cb496c8 c82396642 bd19dc7b3 a83e5cc9b e06663847 ad8e80bcb daa1fe435 9e2b29d13
- Documentation, comments, logs, metrics: 403acaa69 ee4943ddc a61f1e08d 46f2e6a25 c9b3fd4d0 1ea7e4e97 142be5b20 e05d0b6f1 e936f8682 1f79b0d5e 0484844e9 d1b3a7233 55dfb9f4d f9f0b54b2 77236cc89 7e289b3d5 f68fbbd66 034c4fe6c f43a50b33 9419319c7 6f99c7b4c 6f0973210 e86a4726e a8c7b558e 9142fc2e4 77d5510f9 a389874e1 493f170c5
- Not released, reverted or duplicate: 675599912 591253044 c54294a4b c5f517ccb 8f2fe7da0
- Assertions and hardening without a change in behavior: 50d90a863 b2fe8022a ab3ce38ac 0fc023f56 3326175ea 0c84c9f5f 3886130fb 835a72b1b 987ce0a9e 03e3d348b 8f712564b 1b96fd02d 086e55134 baf70640c ea117efaf 0b6fc4288 fb52cc949 eed4fc1f7 27d2e9903 021cca64b 4e4ee79c1 8409c06ea 728e4f53a f3c60e056 cb04206f3 6861d7b42 d8107c2c4 208d69ef9 eec59473a 9f9db2876 e972efc29 1140ef6f7 a528a4965 574465d14 0ce296f22 0420adc35 4c4c81213 94c5c9982 2093abd3d 7cf119aaa
- Build, compiler, Zig version: 5ae0007cd d796d8e6f 65f8f9b49 b89d6bcc9 b8c80468e 55b31d652 9f5b5bb3b ea0cb94ab e455beb16 5cdefe57e dcb8e59e2 d83f2b5b3 4ba84f637 50610d282 38a9180c2 f13e185c7 bbb7512fc e15daaa56 ff0c5b5a6 a3be2e310 4ee7823a5 0b134e05f 565fb1589 7c5a1a5a8 aafa82c5a 0d4a1eea7 7efdf0107 0beae75f6 8552dcede 7202c7344 839798112 40df9cbfd
- Refactoring: dd4a9d4d4 eec16c064 63d8c768d 5dbe76a94 165ad5884 d357567c4 2c7e19913 ad6d55286 a26505365 261d7e5bb 49238e0ed 26fbd9984 1e3dfd6c1 459859033 90ba6d62b 5e25630f3 b5c1f8758 5303af2de 31465cc47 ff9e9c644 e9b1799d9 988e538ce 701719005 f38cefd39
- Features, design, tuning: 9fdc5da06 3d3eccc81 6f14dea32 36a3a35b3 b57c58bd0 e618eed28 65c57febc 63d947e67 55deca83e 7ea1d8f04 acb20e982 237a713a4 fecd4f638 33c626ab5 8f6eebf27 08d44d057 253ba2358 e684f4006 e2c1b673d 351cd4844 45b3d5b33 c49d4f4d9 54da673e2 194e4dbb7 8b21cb407 6cd1dea63 5f2f30a7f 7553224ab f8c29f165 027d8181d 2bc24fab6 5c47e456d 325aeadbe a52ac5925 c19c2a69a 44eed6679 6d635dec3 20e1f3553 40798dfbd 6374f0ea7 af7c6cdef 8e5dabf7e 6ac9bf9e0 6ec397ec6 680e55221 57902def9 1b55aeac7
- Storage engine only: 3a3466587 a3e0c55a1 69da883dd 7681edd48 ef3099e18

**2023**

- Tests, simulator, tools: bdbdf0bef eb51eb921 fbec9c0f7 e4fcc61fb a02b26ce3 5ef5baad6 48ffc3661 9c304aec5 c3a89744a eeda459f9 824824b14 6e288ac83 12e0c1c0c 0d8e2b92b 38d457709 3fc024746 61966783e ee3939492 04105eef7 206aa9172 5fac74bbd 682c64165
- Documentation, comments, logs, metrics: d93510e16 dc1a3c9c1 32df7f08a 92347278b 41972f0c4 25eb2dcad f6f7fc767 5cdbcaec5 79b624712 661887a36 8969a2c07 4069f8bb8 a542a5149 d4ba3b0af b083d777f 9815a51bf 2eb63afdf 44693ce27 e663302ed bef570062
- Assertions and hardening without a change in behavior: fd66e32f6 c9397e2ef 0f173e039 20dbfd9bc 2cb26a510 25e1b086a a8921fd44 bc49485e0 18be2e6d3 115479ccc 1e8e6db24 2c9e27dc8 280b53b9f 26adb0cfc 60c494e49 00fc93701 f8e17fef1 c31f782a3 63a4cc27d f017e3628 c49bd86fd b53e04ca4 f1f0db754 9e6015596 ee3eaa545 293fabaa9 0b511f2ab c864c8b2a a2eefd5cb a8df9336f 0391298d8 f4ca669c9 88f51b5ba 2aaa9857d 9254dc1e2 e8e84b98b 6367db29f 5c38d3f0a 4003ca449 545f43980 0c5a07f6f cf94728a5 37c05a99b 00fb7fd4f 0319f02fc 551fd2960 ed53a4ef7 8be75a302 5318c6787 b475efeaa
- Build, compiler, Zig version: 6fe803054 8cba78373 c21af49ce 2d8732830 e4563c36b 01266d850 b150a013d 2e1c06a6b bd80c6f1a e692ad784 69b07964c cf206369c f258366e6 eda9512d9 20824655b b3333123b 7460ee7a9 d0b64e171 989e3e6b1
- Refactoring: f5e3b6c8a 70ccb642d eabccbba1 b2ccb8abd 520fbda19 1e7d987b2 b1be848b1 1e839f844 b5b24c239 328ad3c5f 6eb7b04d4 0740dd851 661d2f108 88ea1ddd3 32c35c81a 30daa91e0 03889fe88 311e037d7 69a8f317b 7d32a3e16 8bb4254c8 e85ef153f 89bbb0a08 f6ac59aba 77e9e9fd4 3ebd98465 c4bc48424 bd8a681c9 f19f45564 e12bca7fa 8f68c7e79 ee68e5867 f5ab4b29b 09c7bf3ae 0607a0318 d4f76f6a4 5a12ad1dd aa6f02b45 0e48d1017 cf00895c4 bd9465fb5
- Features, design, tuning: e22482a02 05c3191a0 7c2522420 63663462a a758ea4a2 322a51b2a aba95680a f74eda450 21a862152 60317331a 7336aaa31 49307ed49 c6f7787de 954d6cbca 7a98655be e4c9e6f46

**2024**

- Tests, simulator, tools: bc3d7e262 b906c413d 20d69690b 937ffe93f 7fcc273ac 686134fc4 6832e4b0c 20b22e93e a33279526 0912e72a8 f14b8c776 d8706db7d 384f0cb8e 9ef654281 883c7c652 41495728c 8b876c32a 14903c612 4363e1048 9cfc28ccc 2c81f3a6b fed22c1e5 2aa823583 a28ca2a1c c88bcb68a cba1af6d7 504ac3f40 1c686fe38
- Documentation, comments, logs, metrics: 149438378 a2061adff 9541c1881 68f3060af bea1512a6 c095607d4 ceb3c372b 2bcf0f8c7 65a8ddfba a83e93e56 dfd476081 f79422897 9de93b96f 80e8f9cf2 a18bbe2ba f2d4b06fa 4d25c5f63 5c2f643a0 3d93027da 7d604ba13 37a750f18 4a6cd6f21 c09926aea e03248122 5557a9c27 058b7c8f5 bdf634981 02bf32ae3 7286305b8 5ecd32601 2fd621ca6
- Not released, reverted or duplicate: b0ad5417a e7f9724be e9d1efbb2 135a9c321 2505c8ebf a73dd783b 05bfc9943 21a6ee2c0 8de25235f a8d7910cf 1e19d4d86 0b4da6442 b9a69838e
- Assertions and hardening without a change in behavior: 247b4ad4d 4c5a86b81 8f9f5b6ba ed77c8ed2 2a656c474 26493f4ee fd14f92db 9f79ba92c 05f7fee93 74ecda1d1 9b814650e 9da6c0396 bd30d9290 55279c7e3 545d84f91 94de0abe4 161ffd065 1064f2fb2 d0748d52c e3754644f c4fc91ca0 1aa037a14 0ea9edbaa 79c8eb327 8acda4e94 5b223cbaa 9ad19d956 f0ad075df bc098573c f9674c355 28f0efc06 57ff7d030 be4d04c92 bcee07a1b 288709f3e 3095ebe3f 1e30b61e9
- Build, compiler, Zig version: 4fe68b4f2 647aaba53 c754c697d 7a6569ee4 c135faa53 6a31b92f3 433283ea0 9bd86a4da c8bcea8b9
- Refactoring: bba2b19d7 cb0596967 5db7871e5 67e67c399 697a65a27 ad7672199 ee3930b8b 8585c35c3 1bed778b7 fd1b2f00a 44e9d77fb 71ad5d6f1 f00555814 7216dfd91 fd0086efe fe3e2f4a6 9c44df8fe 99500f6cc 0610ba69d 2044d32f0 ccb22eb39 84adffcc8 a9fdeea08 d77bf8d17 d06c82c81
- Features, design, tuning: 1aa7680ac 4648b624a b6e02c19d 90d6ac363 9c70230f4 56f3e25d6 1b11c8287 786707be2 5db8681dd 1e616599a 1671571a1 d4164cacb 441cb7533 7d57ccc35 2ba19dadd f9eb62c49 e1c4aff00 0319566cd d73b9eebb 623753511 9c59b5950 8c7320b7e

**2025-2026**

- Tests, simulator, tools: 744ab6982 500390736 29f3b60f0 8dc00e148 841e24203 0b5c35c11 2abb05061 16e8c2477 203ae7038 1a0d28818 337663bca 32d7df8bc a621280bb fc002e923 1a341edf0 f087857ef f4f58d688 e270d2a98 a3e1ba872 0f5817897 9ca86870e f4dc1ff98 0d3880842 5ad061a0e 98b4093ee f5978f3b8 50bc3d6e2 a24fe76ba
- Documentation, comments, logs, metrics: f7144b81c b07aff12e cb0e5c9cf 19747b052 20b7eb444 4c626beab e26c270af 36eb16185 f986106f6 4bd9300cf 7cb3bc190 ab38d884d 499463687 0d310171d c597df18e a4749dfa0 2ee878423 eb4436e17 46e6ed8ef 4fadb05bf 46c3f45d6 d67b9256e 10e359c62 b494e41f8 5ecfc3239 99211d484 909d9ddb0 4de8407e5 ef5687981 b996b2d46 a20c099e5 2a1eb815f eb21f9f9d 69cbcccce
- Assertions and hardening without a change in behavior: c4f9c95de 9137f4f9c 2c62b5a59 cad488190 af184fda6 06f7cbcf8 b0cf1322d ac378db70 dee611759 14717afb4 0f96c15af dfe973974 c61c77858 bd96e94c4 218837c58 7585147ce 246333849 eadb21256 0c7a76539 7062ea07c d44927ab1 ded48e19c 36f9e2503 76f8a1b7f 48f251944 17c229624 d05ade850 5ef0d8c2f b38e0b3bb 783947c2c bfac15d91 07bf7032d c7ff10503 5e5b2180c 0bdca6710 9e754a3db 1e3e472fd
- Build, compiler, Zig version: 2ab3bddd2 fa430e982 22db4e9ad 6b7fe02cf 85f19d690 90cfa1c52 bff10bc19 337199fa7
- Refactoring: d167fd9d9 99cd98723 6efec8d5d 102f9e53f 461fe4897 dfb41b76e 27620e82f f3af2d25d 67b378cef 4ab26d2ed af5437485 e22d31685 75cee9bcd 162a40faf 03ebd7106 371d87a6b 601c9b861 ab3c5e1b5 7c28f8d1c 0b9afa1d4 3fab9811f 53ffb6af5 43e690fd4 6abf64d2e de8360470 ea47664c0 fd229a03e 6896aa0d7 4f028bccd 2bace5cd4 5fa41a47d f25887f82 7c144ed8a bb77e6ae2 98dd1b31a 1fa2caa9d 0e326a0b1 81da13293 ebe339146 448ca5bb0 b1f0b6e3f bb33f75a3 704521030 9a205ba35 056948227 6fe4331a7 1aac2d1a3 8ca2b21f5 65c7bde3f 6a5bea7f6 6e4e35fa7 f9fca8ba4 33ac7bef3 2378f6e05 fd65a7f40 faef12f25 4d5845081
- Features, design, tuning: 52e149b75 3aa232f95 60b8677a1 8c7473416 847aff0a4 a04c92540 445384a58 6c08c6102 2c388970c 58d15b0f3 38baa46f3 badd5eb84 216a92529 7866bda68 2b9172ab9 4e275db15 6b63079ac

---

## Appendix C. Open issues and pull requests

| Item | Title | Class | Result |
|---|---|---|---|
| [#3987](https://github.com/tigerbeetle/tigerbeetle/issues/3987) | storage: unaligned partial read continuation aborts in start_read (regression from 1f3a22d00a + 69d75a8d2) | bug report | Confirmed by running it. Crash. See D-23 |
| [#3986](https://github.com/tigerbeetle/tigerbeetle/issues/3986) | cdc/amqp: heartbeat send races with in-flight publish flush, corrupting AMQP framing | bug report | Confirmed by running it. Low-level, CDC process only. See D-24 |
| [PR #3985](https://github.com/tigerbeetle/tigerbeetle/pull/3985) | K-Way Merge beats Optimization | feature | Performance change to the k-way merge; no defect claimed |
| [#3971](https://github.com/tigerbeetle/tigerbeetle/issues/3971) | Question: absolute deadline enforcement at transaction serialization | question, other | Question about deadline enforcement; no defect claimed |
| [PR #3969](https://github.com/tigerbeetle/tigerbeetle/pull/3969) | docs: document the --cache-grid startup option | tools, docs, clients | Docs for --cache-grid |
| [PR #3966](https://github.com/tigerbeetle/tigerbeetle/pull/3966) | docs: Fix pending transfer behavior in close-account recipe | tools, docs, clients | Docs fix: what still works on a pending transfer when an account is closed |
| [PR #3954](https://github.com/tigerbeetle/tigerbeetle/pull/3954) | repl: Support continuation input | tools, docs, clients | REPL continuation prompts |
| [PR #3953](https://github.com/tigerbeetle/tigerbeetle/pull/3953) | repl: Support Home/End and SS3 escape sequences | bug fix | REPL Home/End/SS3 key sequences only; no server impact |
| [PR #3941](https://github.com/tigerbeetle/tigerbeetle/pull/3941) | docs: fix footnote links and list all client batching guides | tools, docs, clients | Docs links |
| [PR #3938](https://github.com/tigerbeetle/tigerbeetle/pull/3938) | vopr: fix isolating one replica in `uniform_partition` | bug fix | Confirmed by reading. Simulator only: one partition mode can produce no partition. See D-40 |
| [PR #3933](https://github.com/tigerbeetle/tigerbeetle/pull/3933) | lsm: keep compaction reads from polluting the grid cache | bug fix | Mostly superseded today; remainder is cache performance only. See § 7.1 |
| [PR #3930](https://github.com/tigerbeetle/tigerbeetle/pull/3930) | node: set results array element once per result, not per field | bug fix | Redundant array store per field, Node client; output is correct, inefficiency only |
| [PR #3929](https://github.com/tigerbeetle/tigerbeetle/pull/3929) | repl: retry on out-of-order cursor-position responses | bug fix | Confirmed by reading. REPL only: crash on out-of-order cursor replies (issue 3846). See D-47 |
| [PR #3914](https://github.com/tigerbeetle/tigerbeetle/pull/3914) | fix(client): handle all IO.init errors instead of aborting on unreachable | bug fix | Fixed for Linux in 0.18.0. On macOS and Windows some errors still abort the client, by reading. See D-45 |
| [#3909](https://github.com/tigerbeetle/tigerbeetle/issues/3909) | Please allow to build from a non-git directory | tools, docs, clients | Allow building without a git checkout |
| [PR #3905](https://github.com/tigerbeetle/tigerbeetle/pull/3905) | fix(node): Correct handling of napi_values and napi_refs in node client | bug fix | Confirmed by reading. Node client crashes in worker threads (issue 3664). See D-46 |
| [PR #3901](https://github.com/tigerbeetle/tigerbeetle/pull/3901) | vsr: revisit torn prepares logic | bug fix | Confirmed by running it. Liveness. The PR is only a partial fix. See D-3 |
| [PR #3873](https://github.com/tigerbeetle/tigerbeetle/pull/3873) | inspect: validate post-checkpoint WAL prepare IDs in integrity check | bug fix | Not a runtime bug: extra check in the offline inspect tool. See § 7.1 |
| [PR #3854](https://github.com/tigerbeetle/tigerbeetle/pull/3854) | Add a best practices page with a solution report card. | tools, docs, clients | Docs: best-practices page |
| [PR #3853](https://github.com/tigerbeetle/tigerbeetle/pull/3853) | Clarify why we need `2x` for mutating indexes. | tools, docs, clients | Comment-only PR about a 2x bound in src/state_machine.zig:4759-4763; over-estimate, harmless |
| [PR #3850](https://github.com/tigerbeetle/tigerbeetle/pull/3850) | CFO: Add VOPR task with extra requests (WIP) | bug fix | Named bug already fixed, not reachable. See § 7.1 |
| [#3846](https://github.com/tigerbeetle/tigerbeetle/issues/3846) | REPL: out-of-order CPR handling crash | tools, docs, clients | REPL crash that PR 3929 addresses. See D-47 |
| [#3771](https://github.com/tigerbeetle/tigerbeetle/issues/3771) | FYI — Apache-2.0 vendor port of TigerBeetle's IO engine | question, other | FYI post about a third-party port of the IO engine |
| [PR #3747](https://github.com/tigerbeetle/tigerbeetle/pull/3747) | Query two phase transfers | feature | New query for two-phase transfers |
| [#3664](https://github.com/tigerbeetle/tigerbeetle/issues/3664) | tigerbeetle-node 0.17.1: FATAL ERROR: v8::HandleScope::CreateHandle() Cannot create a handle without a HandleScope | tools, docs, clients | Node client crash that PR 3905 addresses. See D-46 |
| [#3641](https://github.com/tigerbeetle/tigerbeetle/issues/3641) | 1 node crashed (terminated) out of 2 nodes TB cluster. | bug report | Crash reproduced, but only through documented operator misuse. See D-41 |
| [#3605](https://github.com/tigerbeetle/tigerbeetle/issues/3605) | Rate limiting Question | question, other | Question about a rate-limiting recipe |
| [#3382](https://github.com/tigerbeetle/tigerbeetle/issues/3382) | Two-Phase Transfers and Linked Transfers | feature | Asks how to combine two-phase and linked transfers; semantics request |
| [#3354](https://github.com/tigerbeetle/tigerbeetle/issues/3354) | Development flag has high memory usage. | tools, docs, clients | Memory use with --development |
| [PR #3333](https://github.com/tigerbeetle/tigerbeetle/pull/3333) | Ad history navigation and eager parsing to repl | tools, docs, clients | REPL history and eager parsing |
| [#3295](https://github.com/tigerbeetle/tigerbeetle/issues/3295) | How to deploy TB via docker compose in isolated network | tools, docs, clients | --addresses takes only IP addresses, awkward with docker compose |
| [#3178](https://github.com/tigerbeetle/tigerbeetle/issues/3178) | Go client hangs on first request | limitation | Client hangs because retries are unbounded; acknowledged. See § 7.1 |
| [#3177](https://github.com/tigerbeetle/tigerbeetle/issues/3177) | Cloudflare Workers: Unsupported arch | tools, docs, clients | Node client on Cloudflare Workers: unsupported platform |
| [#3114](https://github.com/tigerbeetle/tigerbeetle/issues/3114) | a question about VSR ping/pong | question, other | Question about ping/pong clock synchronization |
| [#3106](https://github.com/tigerbeetle/tigerbeetle/issues/3106) | RFC: Format amounts with currencies using ISO4217 alpha 3 codes instead of symbols | tools, docs, clients | Docs/style proposal for currency formatting |
| [#3073](https://github.com/tigerbeetle/tigerbeetle/issues/3073) | How to handle authentication / restrict access? | question, other | Question about authentication; documented as unsupported |
| [#3036](https://github.com/tigerbeetle/tigerbeetle/issues/3036) | Update tigerbeetle and stop | feature | Run an upgrade and then exit |
| [#3035](https://github.com/tigerbeetle/tigerbeetle/issues/3035) | Slow request warning with Go client | tools, docs, clients | Slow-request warning in a docker setup; no wrong result claimed |
| [#3000](https://github.com/tigerbeetle/tigerbeetle/issues/3000) | Web Assembly Build? | feature | WebAssembly build |
| [#2976](https://github.com/tigerbeetle/tigerbeetle/issues/2976) | Client retry control | limitation | No client-side timeout or retry limit; acknowledged. See § 7.1 |
| [#2963](https://github.com/tigerbeetle/tigerbeetle/issues/2963) | Unable to temporarily enforce debits_must_not_exceed_credits on an account with pending debits | feature | Temporary balance enforcement with pending debits; semantics request |
| [#2955](https://github.com/tigerbeetle/tigerbeetle/issues/2955) | Support for per‐account configurable credit limits (minimum balance) with pending transfers | feature | Per-account credit limits |
| [#2875](https://github.com/tigerbeetle/tigerbeetle/issues/2875) | Guidelines on deployment for very low loads | tools, docs, clients | Deployment guidance for low loads |
| [#2865](https://github.com/tigerbeetle/tigerbeetle/issues/2865) | libtb_client.so should explicitly depend on libm | tools, docs, clients | libtb_client.so should link libm explicitly |
| [#2857](https://github.com/tigerbeetle/tigerbeetle/issues/2857) | Feature Request: Add Configurable Periodic Chained Hash Transfers for Integrity Verification | feature | Periodic hash-chain transfers |
| [#2738](https://github.com/tigerbeetle/tigerbeetle/issues/2738) | better messaging needed for issue: createClient in node shows "Illegal Instructions: 4" then hangs on subsequent attempts | tools, docs, clients | Node client: illegal instruction, unclear message |
| [#2704](https://github.com/tigerbeetle/tigerbeetle/issues/2704) | go client: bugs in the assert module | tools, docs, clients | Go client's test assert helper |
| [#2638](https://github.com/tigerbeetle/tigerbeetle/issues/2638) | Python walkthrough fails with illegal hardware instruction | tools, docs, clients | Python client: illegal hardware instruction |
| [#2606](https://github.com/tigerbeetle/tigerbeetle/issues/2606) | benchmark: trap ctrl-c and print stats and cleanup data file | tools, docs, clients | benchmark: handle ctrl-c |
| [#2599](https://github.com/tigerbeetle/tigerbeetle/issues/2599) | A question related to IO handling of `close` in darwin | question, other | Question, answered: not a bug. src/stdx/io/darwin.zig:170-194 queues only some operations |
| [#2594](https://github.com/tigerbeetle/tigerbeetle/issues/2594) | built for newer macOS version warning | tools, docs, clients | macOS linker warning |
| [#2529](https://github.com/tigerbeetle/tigerbeetle/issues/2529) | repl regression: repl no longer supports multi-line commands | tools, docs, clients | REPL no longer accepts multi-line input |
| [#2512](https://github.com/tigerbeetle/tigerbeetle/issues/2512) | Quickstart installation assumes x86_64 on linux | tools, docs, clients | Quickstart docs assume x86_64 |
| [#2494](https://github.com/tigerbeetle/tigerbeetle/issues/2494) | extending state machine | question, other | Question about extending the state machine |
| [#2483](https://github.com/tigerbeetle/tigerbeetle/issues/2483) | Go Client Connecting to Tigerbeetle x86_64-baseline Panics With SIGILL: illegal instruction | tools, docs, clients | Go client: SIGILL on a baseline CPU |
| [#2446](https://github.com/tigerbeetle/tigerbeetle/issues/2446) | Can I use tigerbeetle without using io_uring? | feature | Run without io_uring; the current code has src/stdx/io/linux_epoll.zig |
| [#2231](https://github.com/tigerbeetle/tigerbeetle/issues/2231) | Announcements | question, other | Announcements. Mentions 0.17.5-0.17.7 startup crashes (#3808, #3802), fixed in 0.17.8 |
| [#2144](https://github.com/tigerbeetle/tigerbeetle/issues/2144) | Bad error message when number of tables exceeds limits | bug report | already fixed: clear fatal error instead of an assert. See § 7.1 |
| [#2102](https://github.com/tigerbeetle/tigerbeetle/issues/2102) | Prefetch accounts directly in `prefetch_create_transfers` | feature | Prefetch performance |
| [#2055](https://github.com/tigerbeetle/tigerbeetle/issues/2055) | TigerBeetle crashes on startup for lower RAM systems | bug report | Startup out-of-memory on small machines; a resource requirement, not a protocol bug. See § 7.1 |
| [#2046](https://github.com/tigerbeetle/tigerbeetle/issues/2046) | Data streamming / extraction | feature | Data streaming; the current code has CDC in src/cdc |
| [#1905](https://github.com/tigerbeetle/tigerbeetle/issues/1905) | Handle replica errors better in `tigerbeetle benchmark` | tools, docs, clients | benchmark: better report when its replica fails |
| [#1819](https://github.com/tigerbeetle/tigerbeetle/issues/1819) | UI for balances and transfer history | feature | UI |
| [#1716](https://github.com/tigerbeetle/tigerbeetle/issues/1716) | How do you debug an issue where the client hangs? | question, other | Question about debugging a hanging client (background: 4.3) |
| [#1711](https://github.com/tigerbeetle/tigerbeetle/issues/1711) | docs: document all config options | tools, docs, clients | Docs for all options |
| [#1687](https://github.com/tigerbeetle/tigerbeetle/issues/1687) | REPL: Show more when a create operation is successful | tools, docs, clients | REPL output on success |
| [#1668](https://github.com/tigerbeetle/tigerbeetle/issues/1668) | docs: Update client docs to show them using the id() function | tools, docs, clients | Client docs: use id() |
| [#1664](https://github.com/tigerbeetle/tigerbeetle/issues/1664) | Rename `linked` flag to `linked_to_the_next_{transfer,account}`? | tools, docs, clients | Rename the linked flag |
| [#1641](https://github.com/tigerbeetle/tigerbeetle/issues/1641) | Go client library requires GCC without mention of it | tools, docs, clients | Go client needs gcc; docs |
| [#1432](https://github.com/tigerbeetle/tigerbeetle/issues/1432) | DEEP_DIVE.md demo no longer behaves as described | tools, docs, clients | Outdated demo docs |
| [#1376](https://github.com/tigerbeetle/tigerbeetle/issues/1376) | Allow recovering head replicas to contribute to DVC | limitation | Acknowledged by the maintainers, still true today. Liveness. See D-4 |
| [#1287](https://github.com/tigerbeetle/tigerbeetle/issues/1287) | Optionally log all events | feature | Log all events |
| [#1285](https://github.com/tigerbeetle/tigerbeetle/issues/1285) | Typescript bindings probably need a distinction between creation & result types | tools, docs, clients | TypeScript types for create versus result |
| [#1191](https://github.com/tigerbeetle/tigerbeetle/issues/1191) | Zig tracking issue | question, other | Zig tracker |
| [#1185](https://github.com/tigerbeetle/tigerbeetle/issues/1185) | REPL: Eager parser erroring / clear indication of expected input | tools, docs, clients | REPL input feedback |
| [#1183](https://github.com/tigerbeetle/tigerbeetle/issues/1183) | REPL: Command history / Arrow Key navigation | tools, docs, clients | REPL history |
| [#1171](https://github.com/tigerbeetle/tigerbeetle/issues/1171) | CLI: Rename data file during "format" command | limitation | format writes to the final path; usability, not safety. See § 7.1 |
| [#1058](https://github.com/tigerbeetle/tigerbeetle/issues/1058) | Improve naming for `lookup` property PrefetchWorker in groove.zig | tools, docs, clients | Internal naming in groove.zig |
| [#1007](https://github.com/tigerbeetle/tigerbeetle/issues/1007) | PHP Client | feature | PHP client |
| [#897](https://github.com/tigerbeetle/tigerbeetle/issues/897) | LSM: GridBlockPool | feature | Shared grid block pool |
| [#760](https://github.com/tigerbeetle/tigerbeetle/issues/760) | Consider logging checksums in hex | tools, docs, clients | Log checksums in hex; largely in use today |
| [#696](https://github.com/tigerbeetle/tigerbeetle/issues/696) | VOPR: sometimes run with an unrestricted amount of faults | tools, docs, clients | Testing gap: the simulator still limits injected faults. See § 8.3 |
| [#693](https://github.com/tigerbeetle/tigerbeetle/issues/693) | VSR: Decompose messages_max capacity check | tools, docs, clients | Testing/clarity gap: message pool bound is one hand-made sum. See § 8.3 |
| [#621](https://github.com/tigerbeetle/tigerbeetle/issues/621) | Protect from operator errors by adding hash of the configuration into the initial prepare. | limitation | Configuration is not hashed into the root prepare; operator-error protection. See D-58 |
| [#596](https://github.com/tigerbeetle/tigerbeetle/issues/596) | Add integration tests/benchmarks/whatever else on VMs using the vanilla kernel for major server distros | tools, docs, clients | Tests on distribution kernels |
| [#560](https://github.com/tigerbeetle/tigerbeetle/issues/560) | Prefetch becomes a bottleneck as database size grows | feature | LSM prefetch performance |
| [#551](https://github.com/tigerbeetle/tigerbeetle/issues/551) | Compaction reads seem to entirely miss the grid cache. | feature | LSM compaction cache performance |
| [#550](https://github.com/tigerbeetle/tigerbeetle/issues/550) | Sorting table_mutable starves IO | feature | LSM sort performance |
| [#512](https://github.com/tigerbeetle/tigerbeetle/issues/512) | CLI: Change `log_level` at runtime via cli argument | feature | Change log level at runtime |
| [#496](https://github.com/tigerbeetle/tigerbeetle/issues/496) | End-to-end benchmark | tools, docs, clients | End-to-end benchmark |
| [#491](https://github.com/tigerbeetle/tigerbeetle/issues/491) | Reduce external fragmentation | feature | Allocator fragmentation |
| [#428](https://github.com/tigerbeetle/tigerbeetle/issues/428) | Improve benchmark.zig | tools, docs, clients | benchmark improvements |
| [#408](https://github.com/tigerbeetle/tigerbeetle/issues/408) | Test varying io schedules for the same fuzz ops | tools, docs, clients | Fuzz with varying IO schedules |
| [#325](https://github.com/tigerbeetle/tigerbeetle/issues/325) | Release blocks immediately if they were not present in the last checkpoint | limitation | Blocks are not freed early; space use only. See § 7.1 |
| [#324](https://github.com/tigerbeetle/tigerbeetle/issues/324) | Optimize hashing and merging | feature | Hashing and merging performance |
| [#316](https://github.com/tigerbeetle/tigerbeetle/issues/316) | Discard unknown command/operation | bug report | Half fixed; the other half is a deliberate crash. See § 7.1 |
| [#313](https://github.com/tigerbeetle/tigerbeetle/issues/313) | Config: Move replica timeout constants into `ConfigProcess` | feature | Timeout constants into config |
| [#274](https://github.com/tigerbeetle/tigerbeetle/issues/274) | LSM/Compaction: Performance | feature | Compaction performance |
| [#273](https://github.com/tigerbeetle/tigerbeetle/issues/273) | LSM/Compaction: Level Iterator Acceleration | feature | Compaction performance |
| [#243](https://github.com/tigerbeetle/tigerbeetle/issues/243) | Service discovery | feature | Service discovery |
| [#189](https://github.com/tigerbeetle/tigerbeetle/issues/189) | lsm unit/fuzz testing | tools, docs, clients | LSM test coverage list |

---

## Appendix D. Closed issues

"Read" means that the current code was checked, "test" that the regression test still exists, and "merged" that the fix is an
ancestor of the analyzed commit but its code was not read again.

### Important issues

| Issue | Cause | Fix | State today |
|---|---|---|---|
| #3970 | On macOS the flush after a compaction write was not tracked by `Grid.cancel`. Its late callback resumed a commit that state sync had already cancelled. | 4d5845081, 306620e69; test 744ab6982 | Fixed (read): a flush now happens only at checkpoint, `replica.zig:5146`. |
| #3692 | Not explained. One replica was isolated after its pod had been deleted and restarted. Its log shows only 710 health-probe connections and no peer in 40 minutes. Addresses were resolved once at start. | none | Open. D-54 fits, but this is inference; the reporter says `nc` worked in both directions. Closed by the reporter without explanation. |
| #3960 | Expiry used the last timestamp of the batch, so a pending transfer could expire before its `expires_at`. | 70fb4ea1d | Fixed (merged; all added lines present). |
| #3944 | Eviction picks the oldest commit, not a dead session. | none (PR #3945 unmerged) | Still present, see D-42. |
| #3928 | A strict `>` in an assertion rejected a buffer placed exactly after the header array. | 689ac4a9e | Fixed (read): `journal.zig:1905` uses `stdx.disjoint_slices`. |
| #3978 | The epoll backend registered the same descriptor twice. | df12dc817, 015a320a7, 097742f79, ec02edbbc, fa49df5b0 | Fixed (merged). |
| #3947 | macOS `setsockopt` returns EINVAL when an accepted connection was already reset; the server panicked. | 0744e0ec8 | Fixed (merged; all added lines present). |
| #3915 | Commits stall for about 1 s at each checkpoint under small batches. | none named | Performance only. |
| #3808 | Release 0.17.5 changed two index trees to a different key type but reused their tree IDs, so upgraded files failed an assertion. | a299a7d3f (0.17.8), ebc1da9dc (main, PR #3810) | Fixed (merged). Schema assertions added: f18e72edd, 228e809d6. By inference, files written by 0.17.5 to 0.17.7 could trip them. |
| #3775 | A crafted message with a valid checksum aborts a replica. | none | Still present, see D-44, out of scope for the maintainers. |
| #2942 | Block requests during state sync had no congestion control. | PR #2972 | Fixed (read): `grid_repair_message_budget`, `replica.zig:588`. A later slowdown in the same thread was closed without a cause. |
| #2844 | AOF recovery with a large file failed on 0.16.13; panic without a stack trace. | none | Cause unknown; slow replay remains, because messages are sent one at a time. |
| #2767 | A lost replica that is formatted again forgets the operations it acknowledged. | PR #2996 (`tigerbeetle recover`) | Safe procedure exists; the unsafe one is not blocked, see D-41. |
| #2739 | Repair pacing was poor and the static replication ring depended on a failed node. | PRs #2620 #2950 #2957 #2972 and others | Redesigned (merged): the current code uses star replication. |
| #1783 | Question, not a defect: a prepare is persisted before `prepare_ok`. | - | - |
| #1510 | An op could not be nacked when its canonical header was unknown, so a view change hung. | 10e3f5106, 200236fa2, 28f0efc06 (first version reverted, see #1529) | Fixed (read, test): nack rules `replica.zig:8877-8895`; test "nack older view". |
| #1494 | State sync was declared done while repaired client replies were still being written. | 8b5363f80 (PR #1496) | Fixed (read): `sync_client_replies_done`. |
| #1484 | Duplicate of #1378. | PR #1579 | Fixed. |
| #1467 | A replica skipped headers past its checkpoint and later refused them as coming from an old view. | 537bd807f (PR #1476) | Fixed (read): `replica.zig:2932-2990` keeps headers beyond `prepare_max`. |
| #1378 | A primary could not start a view while log entries at or below its checkpoint were dirty. | PR #1579 (test 14903c612) | Fixed (read, test): `op_repair_min`, `replica.zig:7250`; test "primary with dirty log". The rest is design: a new primary needs its whole log. |
| #1377 | Two replicas that both believed they were primary never learned of each other's view. | PR #1390 (db891999d) | Fixed (read, test): pings carry the view, `replica.zig:11137-11142`; test "duel of the primaries". |
| #1283 | `recovering_head` replicas cannot vote. | 5e04ff2e5 (sync-induced entry only) | Still present, see D-4. |
| #558 | Latency gap after each checkpoint. | closed: "checkpoints are semi-async now" | Performance; related to #3915. |
| #444 | A client cut off from the primary could send requests through a backup, but only the primary replied, so it never got the answer. It could not register either. | PR #3206 | Fixed (read): backups answer repeated requests (`replica.zig:6476`) and forward `register` (`replica.zig:6486`). |
| #403 | A table address was reused while an older manifest log still referred to it, giving nondeterministic state. | 2d56a898a (PR #407) | Fixed (merged; the LSM code has since been rewritten). |

### Other core and state machine issues

| Issue | Cause | Fix | State today |
|---|---|---|---|
| #3974 | `--amqp-timeout-seconds` was not applied while waiting for publish confirms. | a47dba2d5 | merged; all added lines present |
| #3916 | All balances read 0 on a single node (0.17.8). Not reproduced; closed after five days without explanation. | none | **unconfirmed** |
| #3060 | Division by zero in the CDC runner. | PR #3064 | merged |
| #2469 | High write amplification with small batches. | PR #2592 | merged |
| #2039 | High space amplification with one transfer per batch. | PR #2070 | merged |
| #1518 | The message bus assumed aligned headers. | PR #1768 (0caf449) | read: `copy_header()` in `message_buffer.zig` |
| #1131 | Kernel release names with a suffix (Fedora) broke version parsing at start. | PR #1142 | merged; none of that code is left |
| #487 | Debug and release builds diverged. Closed: "Assume this is fixed". | none named | **unconfirmed** |
| #486 | An assertion failed in the LSM tree fuzzer. | PR #485 | merged |
| #419 | API hazard, no failure seen: the block swap in `grid.write_block` was not always immediate. | reference-counted blocks | read: `grid.zig:182`; **unconfirmed** as a defect |
| #404 | Unzeroed block memory made debug and release builds differ. | PR #412 | merged |
| #390 | Parent report of #403 and #404. | see there | merged |
| #345 | Uninitialised cache blocks kept an old address, so a read could return stale data. | PR #346 | merged |
| #240 | False assertion about table precedence in the manifest. | PR #300 | merged |
| #226 | Batch latency rose from 10 ms to 12 s. Closed: "not entirely sure whether this is fixed". | none named | **unconfirmed** |
| #215 | Panics under random load; came from a stale build. | already fixed | **unconfirmed** |
| #205 | Latency spike at each checkpoint; known at the time. | - | performance, related to #558 and #3915 |
| #200 | The superblock client table was decoded wrongly. | 90917666e | merged |
| #188 | The level iterator peeked one value further than was buffered. | PR #177 | merged |
| #187 | The manifest log did not close a full block at once. | PR #191 | merged |
| #186 | The compaction heap was updated in the wrong order. | PR #213 | merged |
| #185 | The immutable table was read with an undefined snapshot. #184 is the same. | PR #191 | merged |
| #184 | See #185. | PR #191 | merged |
| #183 | Compaction iterators did not track their IO correctly. | PR #177 | merged |
| #175 | Manifest panic; closed in favour of #188. Two further bugs in the thread were fixed. | PRs #180 #182 | merged |
| #69 | Too few messages in the pool could deadlock a replica. | PR #72 | merged |
| #59 | The WAL wrapped before snapshots existed. | later design | known limit in 2021 |
| #3041 | CDC failed on data files with an older schema (state machine). | PR #3053 | merged |
| #2118 | Expired pending transfers stayed in balances because the pulse did not fire on an idle cluster (state machine). | PR #2120 | merged |

### Simulator reports with a real cause

The first number stands for the cause. The last column says who connected report and fix: a maintainer, a link in the tracker, or this analysis (inferred).

| Issues | Cause | Fix | Evidence |
|---|---|---|---|
| #661 #669 #681 #684 #686 #688 #689 | A replica that receives start_view forgot that a slot was faulty, so it could nack a prepare that may have been committed. | PR #645 | maintainer |
| #662 #675 | Replies carried the view of the prepare, not the current view, so an old primary could evict a live client. | PR #679 (1d337943a) | maintainer |
| #697 #698 #699 #700 #701 #702 #703 #704 #705 #706 #707 #708 #709 #710 #711 #712 #713 #714 #715 #716 #717 #718 #719 #720 #721 #722 #723 #724 #725 #726 #727 #728 #729 #730 #731 #732 #733 | Wrong assertion in repair(). | PR #734 (5b0863797) | maintainer for 701, 727-733; same frame for the rest (707, 709, 710, 716 have no frame) |
| #739 | Repair reads and commit reads shared IOPS, repair could starve commit. | PR #740 | linked |
| #749 #742 #743 #748 | Commit path and pipeline repair can both need a read at the same time; only one was reserved. | 145717c9b | maintainer |
| #755 | DVC wrongly implied that the sender had a prepare present. | PR #767 (a5c046974) | maintainer |
| #757 | prepare_ok was sent before log_view was durable; after a crash the op could be nacked. | PR #768 | linked |
| #773 #774 | Crash in primary_receive_do_view_change. | PR #775 | linked |
| #783 #795 | WAL recovery truncated prepares of the current view. | PR #791 | maintainer |
| #797 #798 #799 #800 #802 #805 #806 #807 #808 #809 #810 #811 #812 #814 #815 #816 #817 | Regression from the fix for #783 in WAL recovery. | PR #803 (b9ee70723) | maintainer |
| #869 #876 #879 | Head op regressed after recovery when the op_checkpoint slot was faulty. | PR #871 (8e2779ba5) | maintainer |
| #913 | Repair always picked the same unhelpful peer. | PR #934 | maintainer |
| #1013 #1014 #1015 | Assertion on a commit versus view-change race. | PR #1011 | maintainer |
| #1020 #1382 #1430 #1384 #1386 #1391 | No canonical checkpoint to sync to. | PR #1262 (exemption), then PR #1446 (bc3dd07cf) and 5e04ff2e5 | maintainer for 1020 1382 1430; 1384 1386 1391 inferred (same frame, same two days, closed by default) |
| #1273 | sync_enqueue_tables crash. | PR #1278 | linked |
| #1283 #1016 #1017 #1018 #1507 #1601 #1704 #1731 #1758 | recovering_head replicas neither vote nor nack. See D-4. | 5e04ff2e5 (sync-induced part only) | maintainer for 1283 1601 1704 1731 1758; 1016 1017 1018 1507 inferred from final states |
| #1377 | A replica missed the new view. | PR #1390 | maintainer |
| #1455 #1433 #1459 | An isolated replica pulled standbys into a higher view. | PR #1460 | linked for 1455 1459; 1433 inferred from final state |
| #1467 #1434 #1468 #1471 | Headers past the checkpoint trigger were skipped, then refused as coming from an old view. | PR #1476 (537bd807f) | maintainer for 1467 1468 1471; 1434 inferred (identical final state) |
| #1484 | Primary could not start a view with dirty entries below its checkpoint. | PR #1579 (14903c612) | maintainer (duplicate of non-simulator #1378) |
| #1486 #1387 | client_sessions and client_replies disagreed after state sync. | PR #1489 (4b64528) | linked; 1387 inferred (same frame) |
| #1494 | State sync declared done while repaired replies were in flight. | PR #1496 (8b5363f80) | linked |
| #1510 | An op could not be nacked when its canonical header was unknown. | PR #1528, reverted (8de25235f), re-applied in PR #1533 after 10e3f5106 | linked |
| #1529 | Regression from the first fix for #1510: tried to truncate a possibly committed op. | PR #1533 | linked |
| #1511 | Client reply read raced with a write to the same slot. | PR #1515 | linked |
| #1532 #1587 #1590 #1593 #1602 | State sync broke the hash chain at the checkpoint. | PR #1598 | maintainer |
| #1588 | op_repair_min could exceed the head op. | PR #1589 | linked |
| #1610 #1614 #1615 #1616 #1617 | Crash on a sync target jump. | PR #1619; the code was later removed by 5e04ff2e5 | maintainer |
| #1628 #1629 #1630 #1631 #1632 | A recovering_head replica could not state sync. | 8f6dcae0d (PR #1686) | inferred: closed silently right after that merge |
| #1693 #1694 #1695 | Superblock header read crash after an upgrade plus sync. | PR #1696 | linked |
| #1699 | Sync jumped to a new target before the grid was cancelled. | PR #1708 (689c4a6dc) | linked |
| #1703 | Sync used the wrong view when deciding on recovering_head. | PR #1705 (e6d051c9a) | linked |
| #1715 #1725 | sync_view set wrongly during checkpoint. | PR #1720 (9a81037f6) | linked; 1725 inferred (same frame, "fixed on main") |
| #1735 | Cancelling a commit skipped the release transition. | PR #1736 (3d36c98d8) | seed quoted in the commit |
| #1744 | False assertion in the sync superblock callback. | PR #1745 | maintainer |
| #1787 | WAL slot below the checkpoint with two views forces recovering_head. | PR #1821 (213b3959d), but removed again by PR #2711 (190f8bfc3, 6abf64d2e; merged February 2025) | linked; reproduced today, see D-4 |
| #100 #99 #103 #108 #111 | Log fork: a new primary kept its own header instead of the canonical one. | PR #102 | maintainer |
| #104 #105 #106 #107 #113 | A replica that crashed with an empty WAL skipped the recovery protocol. The protocol itself was redesigned later. | PR #116 (changes only the simulator) | maintainer |
| #109 | An intact prepare recovered with decision=fix was not served to peers. | PR #126 (8fd5b7b8e) | maintainer |

### All closed issues by category

- **Runtime bug in replication, storage or core** (91): #3974 #3970 #3947 #3944 #3928 #3916 #3915 #3808 #3775 #3692 #3060 #2942 #2844 #2767 #2739 #2469 #2039 #1837 #1791 #1789 #1787 #1744 #1735 #1715 #1703 #1699 #1693 #1628 #1610 #1588 #1532 #1529 #1518 #1511 #1510 #1494 #1486 #1467 #1455 #1378 #1377 #1283 #1273 #1131 #1021 #1020 #1019 #1013 #913 #869 #797 #783 #773 #757 #755 #749 #739 #697 #662 #661 #558 #487 #486 #444 #419 #404 #403 #390 #345 #240 #226 #215 #205 #200 #188 #187 #186 #185 #184 #183 #175 #129 #115 #114 #112 #110 #109 #104 #100 #69 #59
- **State-machine bug** (3): #3960 #3041 #2118
- **Client-library bug** (34): #3979 #3978 #3913 #3759 #3758 #3757 #3756 #3755 #3731 #3433 #3372 #3315 #3092 #2886 #2884 #2879 #2636 #2547 #2467 #2396 #2348 #1290 #1206 #929 #788 #781 #536 #451 #434 #433 #420 #331 #230 #88
- **Tooling, CI, docs, simulator harness** (124): #3910 #3906 #3681 #3670 #3606 #3590 #3474 #3429 #3413 #3385 #3298 #3158 #3046 #3003 #2969 #2864 #2777 #2752 #2731 #2640 #2575 #2528 #2518 #2515 #2473 #2418 #2406 #2227 #2051 #2050 #2025 #2015 #2007 #1998 #1954 #1944 #1942 #1930 #1876 #1861 #1860 #1778 #1777 #1764 #1740 #1738 #1728 #1727 #1702 #1697 #1673 #1672 #1658 #1639 #1624 #1603 #1586 #1564 #1524 #1492 #1466 #1465 #1464 #1442 #1370 #1335 #1284 #1280 #1266 #1238 #1150 #1137 #1132 #1097 #1072 #1047 #1046 #1037 #1000 #943 #932 #931 #927 #906 #899 #895 #870 #868 #864 #852 #838 #831 #823 #794 #762 #687 #656 #592 #588 #547 #518 #493 #483 #462 #406 #399 #389 #386 #369 #323 #309 #257 #256 #254 #252 #251 #250 #242 #167 #87 #65 #49 #21 #7
- **Feature request or question** (145): #3983 #3981 #3980 #3968 #3925 #3923 #3921 #3903 #3847 #3833 #3814 #3713 #3633 #3443 #3442 #3404 #3388 #3383 #3301 #3232 #3221 #3133 #3132 #3079 #3007 #2935 #2933 #2871 #2843 #2842 #2805 #2786 #2775 #2772 #2726 #2714 #2712 #2693 #2546 #2525 #2519 #2509 #2466 #2445 #2410 #2372 #2361 #2357 #2331 #2325 #2303 #2276 #2194 #2166 #2161 #2130 #2110 #2105 #2045 #1988 #1969 #1968 #1940 #1926 #1919 #1893 #1885 #1884 #1840 #1838 #1783 #1689 #1675 #1644 #1613 #1612 #1604 #1226 #1211 #1186 #1184 #1182 #1143 #1115 #1109 #1089 #1086 #1077 #1009 #986 #642 #632 #599 #566 #529 #490 #489 #375 #357 #353 #352 #349 #341 #340 #329 #315 #298 #295 #294 #292 #285 #277 #276 #272 #271 #270 #269 #265 #264 #262 #259 #255 #253 #241 #233 #212 #206 #202 #157 #144 #136 #92 #74 #71 #70 #68 #67 #63 #52 #44 #39 #29 #28 #27 #8
- **Duplicate or invalid** (207): #3907 #3895 #3061 #3052 #3020 #3013 #2762 #2468 #2448 #2241 #2076 #2065 #1915 #1914 #1839 #1835 #1790 #1780 #1779 #1763 #1761 #1758 #1752 #1748 #1747 #1741 #1739 #1731 #1730 #1725 #1714 #1712 #1710 #1704 #1701 #1695 #1694 #1632 #1631 #1630 #1629 #1627 #1617 #1616 #1615 #1614 #1602 #1601 #1593 #1592 #1590 #1587 #1578 #1577 #1545 #1536 #1535 #1534 #1507 #1484 #1471 #1468 #1459 #1434 #1433 #1430 #1391 #1387 #1386 #1384 #1382 #1193 #1158 #1018 #1017 #1016 #1015 #1014 #928 #926 #925 #917 #916 #915 #914 #912 #911 #910 #909 #907 #904 #903 #902 #900 #896 #894 #893 #892 #891 #881 #879 #877 #876 #874 #873 #866 #865 #858 #857 #856 #854 #817 #816 #815 #814 #812 #811 #810 #809 #808 #807 #806 #805 #802 #801 #800 #799 #798 #795 #774 #748 #743 #742 #733 #732 #731 #730 #729 #728 #727 #726 #725 #724 #723 #722 #721 #720 #719 #718 #717 #716 #715 #714 #713 #712 #711 #710 #709 #708 #707 #706 #705 #704 #703 #702 #701 #700 #699 #698 #689 #688 #686 #684 #683 #681 #680 #676 #675 #674 #673 #672 #671 #670 #669 #668 #667 #666 #665 #664 #663 #660 #658 #653 #473 #132 #113 #111 #108 #107 #106 #105 #103 #99 #97 #53 #51 #50

---

## Appendix E. Test source for D-1

The test belongs at the end of `src/vsr/replica_test.zig` and uses the helpers of that file.

```zig
// Scratch reproduction: a faulty WAL slot is forgotten across a second restart.
// See journal.zig recover_slots()/recover_slot()/header_sector().
fn s1_lose_prepare_write(t: *TestContext, r: u8, slot: usize) void {
    // Model a "lost" prepare write: the disk acknowledged it, but the old content remains.
    // The slot is in its first wrap, so the old content is the formatted reserved prepare.
    const storage = &t.cluster.storages[r];
    const offset = vsr.Zone.wal_prepares.offset(slot * constants.message_size_max);
    const sector = storage.memory[offset..][0..constants.sector_size];
    @memset(sector, 0);
    const header: *vsr.Header.Prepare = @ptrCast(@alignCast(sector.ptr));
    header.* = vsr.Header.Prepare.reserve(0, slot);
}

fn s1_unwrite_header(t: *TestContext, r: u8, slot: usize) void {
    // Model a crash before the redundant header write of `slot` reached the disk.
    const storage = &t.cluster.storages[r];
    const offset = vsr.Zone.wal_headers.offset(slot * @sizeOf(vsr.Header));
    const bytes = storage.memory[offset..][0..@sizeOf(vsr.Header)];
    const header: *vsr.Header.Prepare = @ptrCast(@alignCast(bytes.ptr));
    header.* = vsr.Header.Prepare.reserve(0, slot);
}

test "S1: faulty slot forgotten across second restart" {
    const t = try TestContext.init(.{
        .replica_count = 3,
        .client_count = constants.pipeline_prepare_queue_max,
    });
    defer t.deinit();

    var c = t.clients(.{});
    try c.request(4, 4);

    var a0 = t.replica(.A0);
    var b1 = t.replica(.B1);
    var b2 = t.replica(.B2);
    const b1_index = b1.index();
    try expectEqual(t.replica(.R_).commit(), 4);

    // B2 is partitioned: it never receives ops 5..8.
    b2.drop_all(.R_, .bidirectional);
    // B1's ack for op 8 is lost, so that op 8 remains uncommitted.
    b1.drop_fn(.R_, .outgoing, struct {
        fn drop_message(message: *const Message) bool {
            const header = message.header.into(.prepare_ok) orelse return false;
            return header.op == 8;
        }
    }.drop_message);

    // Ops 5, 6, 7 commit (A0 + B1), and their clients receive replies.
    try c.request(8, 7);
    try expectEqual(a0.commit(), 7);
    try expectEqual(b1.op_head(), 8);

    const op7_checksum = t.cluster.replicas[b1_index].journal.header_with_op(7).?.checksum;
    std.debug.print("\nop=8 header.commit={} op=7 checksum={x}\n", .{
        t.cluster.replicas[b1_index].journal.header_with_op(8).?.commit,
        op7_checksum,
    });

    // Crash #1. Single storage fault: B1's prepare write for op 7 was lost.
    // (Op 8's redundant header had not been written yet when B1 crashed.)
    b1.stop();
    s1_lose_prepare_write(t, b1_index, 7);
    s1_unwrite_header(t, b1_index, 8);

    b1.drop_all(.__, .bidirectional);
    try b1.open();
    {
        const journal = &t.cluster.replicas[b1_index].journal;
        const slot = journal.slot_for_op(7);
        std.debug.print("restart #1: slot 7: faulty={} dirty={} | on disk redundant header: " ++
            "valid={} operation={s}\n", .{
            journal.faulty.bit(slot),
            journal.dirty.bit(slot),
            t.cluster.storages[b1_index].wal_headers()[7].valid_checksum(),
            @tagName(t.cluster.storages[b1_index].wal_headers()[7].operation),
        });
        try expect(journal.faulty.bit(slot)); // Correct so far.
    }

    // Crash #2, before op 7 is repaired. No further storage faults.
    b1.stop();
    try b1.open();
    const faulty_after_second = blk: {
        const journal = &t.cluster.replicas[b1_index].journal;
        const slot = journal.slot_for_op(7);
        std.debug.print("restart #2: slot 7: faulty={} dirty={} status={s} op={}\n", .{
            journal.faulty.bit(slot),
            journal.dirty.bit(slot),
            @tagName(b1.status()),
            b1.op_head(),
        });
        break :blk journal.faulty.bit(slot);
    };

    // A0 crashes. B1 and B2 form a view-change quorum.
    a0.stop();
    b1.pass_all(.__, .bidirectional);
    b1.drop_fn(.R_, .outgoing, null);
    b2.pass_all(.R_, .bidirectional);
    t.run();

    std.debug.print("after view change (A0 down): B1 status={s} view={} op={} commit={} | " ++
        "B2 status={s} view={} op={} commit={} (op 7 was committed and replied)\n", .{
        @tagName(b1.status()), b1.view(), b1.op_head(), b1.commit(),
        @tagName(b2.status()), b2.view(), b2.op_head(), b2.commit(),
    });

    if (faulty_after_second) {
        std.debug.print("NOT REPRODUCED: slot stayed faulty; cluster refuses to truncate.\n", .{});
        try expect(b1.op_head() >= 7);
    } else {
        std.debug.print("REPRODUCED: committed op 7 truncated: head={}\n", .{b1.op_head()});
        try expect(b1.op_head() < 7 or b2.op_head() < 7);
    }
}
```

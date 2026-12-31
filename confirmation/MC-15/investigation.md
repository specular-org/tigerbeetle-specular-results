# MC-15: investigation record

Source: tigerbeetle `aea893f0298328321d57015d84717082358c2d2d`. Every `file:line` below refers to it.
Sections 1-3 are the Phase 1 evidence, sections 4-6 record the reproduction and the fix experiment.
`W` = `.specular-output/confirmation/MC-15`, `R` = `.specular-output/repro`.

## 1. Code audit

### Cited code and what it does

| Where | What it does |
|---|---|
| `src/vsr/replica.zig:531-534` | Field comment of `primary_abdicate_timeout`: "The number of ticks waiting for a prepare_ok. When triggered, set primary_abdicating=true, which pauses outgoing commit heartbeats. (status=normal primary, pipeline has prepare with !ok_quorum_received)" |
| `src/vsr/replica.zig:1367-1371` | The timeout is 10 s |
| `src/vsr/replica.zig:7479-7490` | `primary_pipeline_prepare` starts it when no other prepare waits for a quorum |
| `src/vsr/replica.zig:2292-2297` | `on_prepare_ok`: every new `prepare_ok` clears `primary_abdicating`, even one for a prepare that already has its quorum; it resets the timer if there is no quorum yet |
| `src/vsr/replica.zig:2329-2339` | On the quorum, if no other prepare waits for one: `prepare_timeout.stop()`, `primary_abdicate_timeout.stop()` (2336), then `commit_pipeline()` |
| `src/vsr/replica.zig:4324-4331` | `commit_pipeline` returns if a commit is still running ("already committing") |
| `src/vsr/replica.zig:4904-4909` | `commit_reply_setup` returns `.pending` until `client_replies` has a free write |
| `src/vsr/client_replies.zig:296-302`, `src/config.zig:119` | "Free" means one of 2 writes (`client_replies_iops_write_max: u16 = 2`) |
| `src/vsr/replica.zig:11418-11437` | `send_commit` leaves out the heartbeat only if `primary_abdicating` |
| `src/vsr/replica.zig:2428-2435` | `on_commit`: each newer heartbeat signals the backup's `commit_fault` detector, so the backup does not vote to leave the view |
| `src/storage.zig:426-432` | A failed write (`error.InputOutput`) panics. There is no deadline for a write that never completes |

### Call chain

client -> `on_request` -> `primary_pipeline_prepare` (timer starts) -> backups write the prepare and answer
-> `on_prepare_ok` -> quorum of 2 of 3 without the primary's own write -> timer stops (2336)
-> `commit_pipeline` -> returns at 4324, because the previous commit waits in `.reply_setup` (4904) for a
write that the disk never completes. The reply is only sent by `execute_op`, which is never reached.

### Reachability

Ordinary requests over the public client protocol, plus a disk that stops completing I/O while the process
and its network stay healthy. The commit needs nothing else: `commit_start_pipeline` (4605) checks
`ok_quorum_received`, not whether the primary's own journal write is done.

Real devices do this. AWS offers a fault injection for an EBS volume that does not respond to I/O:
https://docs.aws.amazon.com/ebs/latest/userguide/ebs-fis-pause-io.html
How long the kernel waits before it returns an error depends on the device and its settings. For NVMe the
default is 30 s; for EBS, AWS recommends "the highest value possible" (4294967295), which Amazon Linux sets by
default: https://docs.aws.amazon.com/ebs/latest/userguide/timeout-nvme-ebs-volumes.html
`docs/operating/hardware.md:8-13` recommends local NVMe and allows EBS and NVMe-oF.

### Safeguards that could prevent or mask it

| Safeguard | Does it fire? |
|---|---|
| `primary_abdicate_timeout` (10 s) | No. Stopped by the quorum within 1 ms of its start, for every prepare |
| `commit_fault` of the backups | No. Heartbeats arrive every 0.5 s |
| Panic on a disk error | Only if the kernel returns an error. Then the cluster recovers (control `primary-errors`) |
| Client retry through a backup (`src/vsr/client.zig:743-753`) | The backup forwards the request to the same primary (`src/vsr/replica.zig:6466-6470`, `6487-6491`); seen 177 and 84 times in the final run |

### Trigger scenario

1. A 3-replica cluster serves; replica 1 is the primary.
2. Its disk stops completing reads and writes, without an error. Process and network stay healthy.
3. New clients send requests. The next two operations still execute from memory; their replies occupy both
   reply writes.
4. Every later operation gets its quorum from the two backups at once, which stops the timer. None executes.
5. After 8 such prepares the pipeline is full. No new prepare is made, so nothing starts the timer again.

## 2. Developer knowledge

- `docs/concepts/safety.md:53-57`: "TigerBeetle detects and overcomes Gray Failure automatically. If a replica's
  disk becomes slow or the network interface starts dropping packets, TigerBeetle automatically adjusts
  replication topology to ensure that the slow replica doesn't affect user-visible latencies".
- `docs/concepts/safety.md:70`: disks "just suddenly become extremely slow, without returning an error code".
- `docs/concepts/safety.md:88-89`: "TigerBeetle also tolerates Gray Failure -- if a disk on a replica becomes very
  slow, the cluster falls back on other replicas for durability."
- `src/vsr/replica.zig:2010-2012`: "if our local disk is slow, then any latency spike will be masked by more remote
  prepare_ok messages as they come in."
- `docs/internals/vsr.md:113`: the primary pauses its heartbeats "When the replica has not recently received a
  `prepare_ok` (and it has a prepare in flight)". So the implementation does what this sentence says; the sentence
  does not cover a primary that receives every `prepare_ok` and cannot execute.
- Commit `a56bfbc09` (2023-02-14, introduces abdication): "It is essential that the primary step down if it cannot
  make progress. ... In that case, heartbeats/pings would appear fine, but the cluster would be deadlocked."
- Commit `7e211a63e`, PR #2311 (2024-09-13): "a primary with broken clock can deadlock the cluster. To fix this, let
  the primary abdicate if it is unable to convert a request to prepare."
- PR #3050, review comment of 2025-06-28
  (https://github.com/tigerbeetle/tigerbeetle/pull/3050#discussion_r2173270779): "Primary slower than the rest of the
  cluster --- this one is tricky! Ideally, we'd want the primary to abdicate in this case, but I don't think we have
  sufficient information to make a decision here."
- Tests: no test or simulation has a write that never completes. VOPR draws a mean write latency of at most 1 s
  (`src/vopr.zig:479`). No test asserts that a primary with a hung disk should stay primary.

No statement was found that the outage is accepted or intended.

## 3. Known status

Persistent findings lookup: `[]`.

Upstream: titles and bodies of all 3,984 issues and pull requests created from 2020-10-01 to 2026-12-22, plus the
comments of the related ones. Limit: a report that exists only in a comment elsewhere, or outside GitHub, would be
missed.

| Pattern | Hits | Reports this? |
|---|---|---|
| `abdicat` | 1390, 1776, 2311, 3528, 3534, 3544 | #3528 and #3534 report another trigger, see below |
| gray failure | none | |
| hung, stuck, slow or stalled disk, storage, write or I/O | 274, 560, 1865, 3581, 3730, 3915 | No: compaction speed, fuzzer, asserts, flow control |
| primary or cluster stuck, hung, unavailable | 43 | No: view change, repair, corruption, simulator |

- PR #3528 (merged 2026-02-20): a primary that can send but not receive "still doesn't abdicate". It adds
  `src/vsr/replica_test.zig:479-495` with a `TODO`; `CHANGELOG.md:1250-1252`: "This test documents the current
  behavior, which must be fixed."
- PR #3534 is the same partition seen in another test tool.

Known: a primary that cannot serve keeps sending heartbeats and never abdicates, when a partition keeps requests from
reaching it. New: the same on a healthy network when the primary's disk hangs, where the quorum itself stops the timer.
Novelty: PARTIALLY KNOWN.

## 4. The counterexample and the run

`spec/output/MC_hunt_time_pulse_disk_live.bfs1.out`, property `PrimaryServesOrSteps`, 11 states and stuttering.
Right column: `W/logs/main/primary-hangs-1/`, op 13.

| State | Step | In the run |
|---|---|---|
| 2 | `MCDiskHangs(1)` | hangfs `hang` on the primary's data file, 14:50:30.344 |
| 3 | `MCClientSend(c1)` | `tigerbeetle repl` |
| 4 | `MCOnRequest(1)` | 14:50:36.969 `primary_pipeline_prepare: ... op=13`, `primary_abdicate_timeout started` |
| 5, 10 | `MCOnPrepare(2)`, `MCOnPrepare(0)` | 14:50:36.969 `send_prepare_ok: op=13` on both backups |
| 6 | `MCSendCommit(1)` | 101 heartbeats at each backup in 50 s, at most 0.504 s apart |
| 7-9 | `MCOnAbdicateTimeout(1)`, `LiveSendExitView(0)`, `MCOnPrepareOk(1)` | not needed: the acknowledgements take 1 ms, so the timer never gets to fire |
| 11 | `MCOnPrepareOk(1)` | 14:50:36.969 `quorum received`, `primary_abdicate_timeout stopped` |
| 12 | stuttering | `commit_pipeline: already committing (reply_setup; commit_min=11)` until the end |

One difference: in the counterexample the first operation is already stuck. The real primary still executes two
operations from memory, until both reply writes are taken. The violated property and the code sites are the same.

## 5. Reproduction

Level 0. The server and the client are unmodified release builds; no source change, hook or injected state. The
fault acts from outside: the data file lies on a FUSE file system that stops completing reads and writes. Levels 1-3
were not needed.

Server: `/mnt/run/tigerbeetle/tigerbeetle`, "TigerBeetle version 65535.0.0+aea893f", ReleaseSafe, sha256
`76cd14134f580702dad142dbb4326723efcb8ab65a8a819f37fc0ac5f60930f4`, built from the clean checkout before any
instrumentation existed. Linux 5.15, 64 cores.

| Batch | Log | Shown |
|---|---|---|
| Final run, 50 s window | `W/logs/main.log` | 4/4 |
| Run 1, 50 s, earlier version of the script | `W/logs/main_run1.log` | 4/4 |
| Run 2, 50 s, earlier version of the script | `W/logs/main_run2.log` | 4/4 |
| Smoke run, 12 s | `W/logs/smoke.log` | 2/2 |
| Long run, 300 s, a client every 15 s | `W/logs/long.log` | 1/1 |
| 4 s per I/O instead of a hang | `W/logs/slow.log` | 0/1: 11 of 17 clients answered in 50 s, slowest 18.66 s, no view change |

The earlier versions of the script use the same fault and the same clients, and differ in the analysis of the logs. In
the smoke run, run 1, the long run and the slow run the analysis ran before the fault was ended, so there the fault
lasted longer than the window, by some 40 s in run 1. In run 2 the trial `primary-recovers-1` says "ticking at the end: yes" and lists 7 prepares: lines of the millisecond in which the
disk was released were counted. The log itself shows the same sequence as in the other trials. Fixed since.

Two exploratory starts before these batches failed on setup (a missing `--experimental`, too short a wait) and never
reached the fault.

What a liveness claim needs:

- The condition for progress holds: ops 12-19 have a quorum, and both backups hold all 8.
- The timers keep running: in 50 s `ping_timeout` fired 50 times and `commit_message_timeout` 97 times.
- The wait is several times the relevant timeout (10 s): 50 s, and 300 s in the long run.
- No replica sent an `exit_view` during the hang. The first one was sent 1.4 s after the primary was killed.

Controls in every full run: a hung disk of a backup (17 of 17 clients answered, no view change), and EIO instead of a
hang at the primary (the process panics, view 2, 17 of 17 answered).

## 6. Candidate fix

`W/candidate_fix.patch`: the timer runs until the primary has executed the oldest prepare, not until that prepare has
its quorum. Built in a private clone; binary sha256
`1c9770bd303c6048f6afcc696edb3b464827eafc92f33c897617e0bc2936f8a4`.

| Test | Result | Log |
|---|---|---|
| The reproduction | bug shown in 0 of 4; 17 of 17 clients answered in each trial, slowest 11.92 s; controls unchanged | `W/logs/fixed.log` |
| The reproduction, first run | 0 of 3 | `W/logs/fixed_run1.log` |
| `zig build test:unit -- "Cluster"` | 63 of 63 passed | `W/logs/unit_fixed.log` |
| VOPR, testing state machine, 36 seeds, at most 100 s each | 35 passed; seed 55 ran into the limit, also without the patch | `W/logs/vopr/` |
| 4 s per I/O | no improvement: 11 of 17 answered in 50 s, slowest 16.62 s | `W/logs/fixed_slow.log` |

Limits: VOPR does not simulate a hung disk. The 10 s now also bound a single commit, including its compaction and
checkpoint. The partition of PR #3528 is not covered, because there the pipeline is empty.

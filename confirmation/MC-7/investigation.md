# MC-7 investigation (evidence only, no verdict)

Source under review: `aea893f0298328321d57015d84717082358c2d2d` (upstream main, release 2026-12-18).
All paths are relative to the source checkout.

## 1. Code audit

### Cited code

| Site | What it does |
|---|---|
| `src/vsr/replica.zig:7172-7192` `op_prepare_ok_max` | A syncing replica withholds `prepare_ok` past `trigger + pipeline` of its checkpoint, "to avoid falsely contributing to checkpoint durability", but only until `sync_grid_done()`. |
| `src/vsr/replica.zig:10800-10805` `sync_grid_done` | True as soon as no table sync is left. Does not look at client replies. |
| `src/vsr/replica.zig:10776-10798` `sync_content_done`, `sync_client_replies_done` | The complete predicate (tables and replies). Used only at the next checkpoint (`:5192-5202`, whether `sync_op_{min,max}` is cleared) and by tests (`src/vopr.zig:835`, `src/vsr/replica_test.zig:2810`). |
| `src/vsr/replica.zig:8705-8717` `send_prepare_ok` | The only consumer of `op_prepare_ok_max` that decides about an acknowledgement. |
| `src/vsr.zig:1699-1707` `Checkpoint.durable` | `commit > trigger + pipeline` means "the checkpoint is durable". This is how everybody else reads the acknowledgements. |
| `src/vsr/replica.zig:2843-2905` `on_view_set_checkpoint` (cited line 2851 is its start) | A lagging replica jumps to the checkpoint of a View message when its next checkpoint is durable and it is `far_behind` or `likely_stuck`. The ops in its own log are then not executed. |

### Where the reply of a request is stored, and who can recreate it

* A reply with a body is stored in slot `s` of the `client_replies` zone of every replica that executes the op
  (`replica.zig:5839`, `client_replies.zig`). The header is part of the `client_sessions` trailer of the checkpoint.
* A replica that syncs gets the header with the trailer, marks the slot faulty
  (`replica.zig:997-1014`) and requests the body with `get_reply`.
* `repair()` requests one reply per call, always the first faulty slot, from a random other replica
  (`replica.zig:7767-7786`, `:4295-4307`). So one reply that can not be had blocks the requests for all replies in
  higher slots. `repair()` runs on `journal_repair_timeout` (100 ms, `:1411-1413`), in a backup after every new prepare
  (`:2106-2112`) and after repaired headers.
* A replica that has the body answers (`on_get_reply`, `:3213-3295`), one that has not marks its slot faulty and is silent.
* The body can also be recreated by executing the op. That needs a replica whose checkpoint is older than the op
  and which executes its log instead of jumping over it.
* A synced replica executes the ops between its new checkpoint and the trigger of that checkpoint again (1920..1951 for
  checkpoint 1919). It recreates the replies, sends them to connected clients, but does not store them, even if the slot
  is faulty (`replica.zig:5549-5571`, "skip client table update").

### Call chain of the acknowledgement

`on_prepare` / `write_prepare_callback` -> `send_prepare_ok` -> `op_prepare_ok_max` -> `sync_grid_done`.
Also `sync_enqueue_tables` -> `send_prepare_oks_after_syncing_tables` (`:10895-10899`, `:8780-8793`): the withheld
acknowledgements are sent as soon as the last table is there.

### What the client sees

`on_request` -> `ignore_request_message_duplicate` / `ignore_request_message_backup` -> `on_request_repeat_reply`
(`:6685-6731`) -> read of the slot -> `on_request_repeat_reply_callback` (`:6733-6764`): with no valid body the slot is
marked faulty and **nothing is sent to the client**. The client library retries without an upper limit
(`src/vsr/client.zig:666-682`), so the call of the application never returns. The session has at most one request in flight,
so the client can not do anything else either.

### Reachability

* A View message carries `superblock.working.vsr_state.checkpoint` (`:5881-5892`), the newest checkpoint of the primary.
  It need not be durable yet. So a replica that was away for more than one log can sync to a checkpoint that only the
  primary has. This is the case `op_prepare_ok_max` was written for (its last branch, `:7184-7191`).
* A backup that has acknowledged the ops up to the checkpoint trigger has not executed the last ones yet: it learns the
  commit number with the next prepare or heartbeat (500 ms). If it crashes or is cut off now, the primary is the only
  replica with the replies of these ops.
* Message loss is normal in production, not only in a simulator: a full send queue drops messages
  (`src/message_bus.zig:943-947`, `:918`).

### Trigger scenario (production constants: checkpoint every 960 ops, trigger +32, pipeline 8)

1. L is away. P (primary) and S commit up to op 1951, the trigger of checkpoint 1919. Op 1951 = V is the request of client c.
2. S acknowledged V and is cut off before it hears that V is committed. c loses its network as well.
3. L is back and syncs to checkpoint 1919 of P. All its tables arrive, the reply of V does not.
4. L acknowledges ops > 1959. From now on checkpoint 1919 counts as durable. The cluster (P, L) goes on.
5. P is lost for good (one permanent failure of three replicas).
6. S is back. The cluster is more than one checkpoint ahead (or S has a gap in its log): S jumps over V.
7. c is back and repeats its request. L and S know V is committed, but nobody has the reply, and nobody can recreate it.

### Safeguards on the path (results: section 4)

| Safeguard | Does it help? |
|---|---|
| `get_reply` repair of L from P | Closes the window when it finishes before P is lost. One reply per `repair()` call, half of the requests go to the replica that is away. |
| S executes its log instead of syncing | Yes, if S is at most one checkpoint behind and has no gap: `on_view_set_checkpoint` returns false, S executes V and has the reply. |
| The primary resends the reply when the client retries | Yes, if the client reaches P before P is lost. |
| A random backup sends the reply too (`execute_op_reply_to_client`) | Only a backup that executes V. |
| Session eviction | Ends the wait only when 64 newer sessions register. Then the client gets an `eviction` message, not its reply. |

## 2. Developer knowledge

* **Design doc, `docs/internals/sync.md`**: "In the context of state sync, "state" refers to: ... 4. client replies" (l. 11-16).
  "_Durable checkpoint_: A checkpoint whose state is present on at least replication quorum different replicas." (l. 46-47).
  "The only restriction is that syncing replicas don't contribute to their checkpoint's replication quorum."
  "Sending a `prepare_ok` signals that the replica has a recent checkpoint fully synced."
* **PR #2221** (merged 2024-08-20, "vsr: syncing replicas shouldn't falsely contribute to checkpoint durability") introduced
  the withholding, with `sync_content_done()`, i.e. tables *and replies*. Its description is this finding with a grid block
  in place of a reply: "R2 moves to op_checkpoint=39. R1 necessarily appends all prepares up to that as well, but doesn't
  actually commit anything (perhaps its disk is very slow) and crashes. One block of op_checkpoint=39 gets corrupted on R2
  (the single corruption). R0 syncs to op_checkpoint=39. R0 together with R2 move all the way up to op_checkpoint=59. ...
  R1 restarts, and notices that the cluster is at op_checkpoint=59 and syncs to that. But now that corrupted block becomes
  permanently lost, as R1 no longer has a chance to repair it."
* **PR #3023** (merged 2025-06-12, commit `d4d444099`, "vsr: replicas withhold prepare_ok only while tables are being synced")
  replaced `sync_content_done` by `sync_grid_done`. Reason given: "Fixes a liveness bug ... wherein a syncing replica withholds
  `prepare_ok` while syncing client replies, while the cluster has already moved forward and stored a *higher* client reply in
  the slot being synced. The reason why syncing replicas withhold prepare_ok is to avoid _falsely_ indicating that they have grid
  blocks from a durable checkpoint. However, overwriting a client-reply slot with a higher reply is always safe, so we can refine
  the condition to check *only* if a replica is syncing tables". The case of a client that has no higher reply is not mentioned
  there or in the review.
* **`src/vsr/client_replies.zig:13-20`** knows the outcome, for another cause: "If the same reply is corrupted by all replicas,
  the cluster is still available. If the respective client also never received the reply (due to a network fault), the client may
  be "locked out" of the cluster – continually retrying a request which has been executed, but whose reply has been permanently
  lost. This can be resolved by the operator restarting the client to create a new session."
* **VOPR, `src/vopr.zig:883-884` and `:1286-1312` `core_missing_reply`** (commit `3dd09e6a8`, 2025-02-03, "Needed now that we are
  injecting corruption into the replies zone"): a run in which no core replica has the latest reply of a client is logged as
  "no liveness, reply op=... is not available in core" and is **not** counted as a failure. The check does not ask whether a
  storage fault or a lost replica explains it. So the simulator can not report this finding.
* Tests: no test of `replica_test.zig` looks at replies after a sync. `Cluster: repair: corrupt reply` (`:704`) expects that a
  client gets its reply as long as one replica has it.

## 3. Known status

Searched on 2026-12-24 in `tigerbeetle/tigerbeetle` (issues and pull requests, open and closed; titles and bodies): client replies,
client_replies, get_reply, missing reply, reply lost, locked out, state sync + reply, sync_content_done, sync_grid_done,
op_prepare_ok_max, durable checkpoint, checkpoint durability, withhold prepare_ok, core_missing_reply, no liveness reply,
client stuck/hangs. Also `git log` (messages and pickaxe) and comments/docs of the source.

* No issue or pull request reports that a synced replica acknowledges a checkpoint without its replies, or that a reply is lost
  because of it.
* The outcome (client locked out because its latest reply is gone everywhere) is described for another path: all copies
  corrupted (`client_replies.zig:13-20`), and one copy corrupted while a syncing replica misses it (commit `3dd09e6a8`).

* `src/vsr/replica.zig` of upstream main (last change `6b63079ac`, 2026-12-15) is identical to the version under review
  (checked on 2026-12-24), so the defect is not fixed there.

Classification: `PARTIALLY KNOWN`. Known: the outcome, by corruption of the stored replies. New: the premature
acknowledgement (regression of PR #3023 against PR #2221) that makes the loss of one replica enough, without any corruption.

Source of the finding: model checking with a counterexample, so it goes to phase 2 whatever the novelty.


## 4. Phase 2: reproduction

Test: `repro/test_bugMC-7_reply_lost_with_one_replica.py`, black box, the unmodified ReleaseSafe build of `aea893f`
(`bin/tigerbeetle`, sha256 `76cd14134f580702dad142dbb4326723efcb8ab65a8a819f37fc0ac5f60930f4`, a copy of the build in the
target's source directory; `version --verbose` prints `process.git_commit="aea893f0298328321d57015d84717082358c2d2d"`,
`build.mode=ReleaseSafe`). Started with `--development --experimental --log-debug`, all other options at their default.

| Level | Mode | What the script controls | Client locked out | Why |
|---|---|---|---|---|
| 0 | `crash-only` | crashes and restarts of the processes; the client is cut off until the end | 0/5 | L had all 15 replies before its first `prepare_ok` > 1959 |
| 0 | `crash-only --p-lost-after 1959` | the same, P lost as soon as checkpoint 1919 is durable | 0/5 | also: S is one checkpoint behind only, executes V from its own log and stores the reply |
| 1 | `replica-loss` | network failures of L and S, loss of P with its disk; the link P -> L loses `reply` messages until P is lost | 5/5 | the finding |
| 1 | `control` | the same without the loss of `reply` messages | 0/5 | L had all 15 replies before its first `prepare_ok` > 1959 |
| 2 | `sector-error` | crashes and restarts only, no message is lost; one sector of P (the reply of V) is overwritten after V is committed | 6/6 | the finding (in the 6th trial the client waited 300 s and sent its request 106 times) |

Logs: `logs/<mode>-<trial>.out`, key lines of the replica logs of all trials in `logs/digest.txt`, times of the first
acknowledgement in `logs/window.txt`, full replica logs of trial 1 in `logs/<mode>-1/`.

Observations:

* L sends the first `prepare_ok` for an op > 1959 in the same millisecond in which its last table arrives, with all 15 replies
  missing (`logs/window.txt`, `replica-loss-1`: tables 892 ms, prepare_ok 892 ms, 14 of 14 repaired replies later).
* L executes V again after the sync, before (`replica-loss-1`) or after (`sector-error-1`) the last table, and drops the
  recreated reply: "execute_op: skip client table update: prepare.op=1951 checkpoint=1919".
* S jumps from checkpoint 959 to 2879 ("on_view_set_checkpoint: sync started view=1 checkpoint=959..2879"). There is no
  execution of op 1951 in its log.
* At the end no data file has the reply; the other 14 replies are repaired from S. Every replica receives the repeated request,
  logs "on_request: replying to duplicate request", finds no reply ("read_reply: corrupt reply" / "unexpected header") and
  sends nothing. A new client is served and sees the transfer of the victim.
* `sector-error` loses no message between the replicas, but it needs a write to a data file. The fault is in the documented fault model
  (`docs/concepts/safety.md:59-84`: "remain available unless the data gets corrupted on every single replica"; the VOPR corrupts
  the replies zone since commit `3dd09e6a8`).

Comparison with the counterexample (`spec/output/MC_hunt_checkpoint_sync_reply.bfs1.out`): the same order of events. L = R0
syncs (states 31-37) and acknowledges an op past the trigger while replies are missing (39), P = R1 commits it (40) and is
lost with its disk (41), S = R2 has the op in its log, has not executed it, and jumps over it with a View (43-44). One
difference: in the counterexample S jumps to the next checkpoint. The code does this only if S can not repair its log
(`likely_stuck`); with an intact log S executes V (`crash-only --p-lost-after 1959`). The test therefore lets the cluster go one
checkpoint further (`far_behind`).

A sixth `replica-loss` trial used my own build of the unmodified worktree (byte-identical to `bin/tigerbeetle`) as control
for the patched builds: also locked out, so 6/6. Its log was not kept.

In-tree test (`fix/1-regression-tests.patch`, `src/vsr/replica_test.zig`, deterministic): "Cluster: sync: client reply survives
loss of one replica" replays the schedule in the project's own cluster simulator with the constants of the tests (checkpoint 39,
trigger 43, pipeline 4; V = op 43; the cluster goes on to op 68, then A0 is lost). On unmodified code it fails in the
last line: the cluster is healthy and the other client has all of its replies, but C0 has 1 reply instead of 2
(`logs/fix/in-tree-unmodified.out`; "expected 1, found 2", because this code base passes the actual value first). In my first
version of the test C0 got its reply: a reply that A0 had sent before its crash was still in flight and was delivered
to B1 when the test opened the link again. The final version keeps the links of the lost replica closed.

What was not tried: a run in which the reply repair is slow by itself for a whole checkpoint. L gets at least one reply per
round trip and there are at most 64, while 960 ops need at least 120 round trips (pipeline 8). So without a lost or
unreadable reply the window closes before S is far behind.

## 5. Fix (tested)

Two patches on top of `aea893f`, each works alone:

* `fix/2-keep-replayed-reply.patch` ("keep"): a replica that executes an op again after a sync stores the reply if its slot is
  faulty. Covers replies of ops between the checkpoint and its trigger. Does not cover older ops which S has acknowledged but
  not executed because it is slow.
* `fix/3-wait-for-replies.patch` ("wait"): `op_prepare_ok_max` also asks for the client replies. My first version (only the
  condition) was not enough, the tests showed that three more changes are needed:
  1. Ignore replies that are superseded in the log of L: by a later request of the same client (it has the reply,
     `replica.zig:6627-6632`), or by a `register` that evicts a session. Otherwise the deadlock of PR #3023 is back.
  2. Send the withheld `prepare_ok`s when the last reply is there. Backups are asked again by the primary, but if L
     itself is the primary nobody asks again, and the cluster stays blocked.
  3. Request the missing replies in random order. `faulty.first_set()` always asks for the same one, so one reply that
     nobody has blocks the repair of all others.

| Variant | reply survives (in-tree) | checkpoint not durable without replies (in-tree) | superseded reply, liveness (in-tree) | 61 existing `Cluster:` tests | `replica-loss` | `sector-error` | VOPR seeds 1..36 |
|---|---|---|---|---|---|---|---|
| unmodified | fails: C0 has no reply | fails: commit 63 instead of 47 | ok | 61 ok | locked out 6/6 | locked out 6/6 | 36 pass |
| plain revert of PR #3023 | fails: blocked | ok | fails: blocked | - | - | - | - |
| keep | ok | fails, as expected | ok | 61 ok | answered 3/3 | answered 3/3 | 36 pass |
| wait | ok | ok | ok | 61 ok | answered 3/3 | answered 3/3 | - |
| keep + wait | ok | ok | ok | 61 ok | answered 4/4 | answered 4/4 | 36 pass |

Logs: `logs/fix/`, `logs/*-fixAB-1.out` (one trial of all five schedules with keep + wait, the client is answered in all of them).
`bin/tigerbeetle-fixed` is the ReleaseSafe build with both patches.

Cost of "wait": availability. While a needed reply can not be fetched, P and L stop at trigger + pipeline (commit 1959) until S
is back. Seen in all `replica-loss` and `sector-error` runs with "wait" alone. With both patches it is seen only in `replica-loss`
(every reply message is lost), not in `sector-error` (L recreates the one reply that P has lost). If the reply is gone for good and
S is lost as well, the cluster stays blocked. Today it stays available and one client hangs. This is a choice for the maintainers.

Limits of the evidence: in 109 VOPR seeds with full logs (32 of them cut off by my time limit) "keep" stored a reply in 41, but
no seed withheld a `prepare_ok` because of a missing reply (`logs/fix/vopr/coverage.txt`). So the VOPR says nothing about the
liveness of "wait"; only the in-tree tests and the real processes do. `client_reply_superseded` scans the log for every
missing reply on each `prepare_ok`; I did not measure its cost.

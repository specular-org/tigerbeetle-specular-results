# MC-6: investigation record

Source: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18). Line numbers refer to it.
TigerBeetle's names: EV = `exit_view` (StartViewChange), JV = `join_view` (DoViewChange, "vote"),
`view` message = StartView. N = `replica_count`.

This file records evidence. It contains no verdict.

## 1. Code audit

### 1.1 What the cited code does

| Site | Fact |
|---|---|
| `src/vsr/replica_reformat.zig:171-173` | After 8 committed requests (1 register, 7 noops, one at a time) `recover` sets the view of the new data file: `// +2 since we might have sent a JV as part of +1 before we crashed.` / `reformat.safe_view = reformat.client.view + 2;` |
| `src/vsr/replica_reformat.zig:14-21` | States the invariant that the `+2` has to preserve (quoted in 2.1). |
| `src/vsr/replica.zig:2682-2725` | A would-be primary that has a quorum of JVs, but lags behind a checkpoint, gives up its view. It does not go to the next view, but "jump[s] directly to a view where the primary will have the cluster's latest checkpoint": the first of `view + 1 .. view + N - 1` whose primary is in the quorum and has the highest checkpoint. |
| `src/vsr/replica.zig:10227-10323` | `transition_to_view_change_status(v)` makes view `v` durable and sends a JV for `v`. A syncing replica that would be the primary of `v` goes to `v + 1` (`:10238-10247`). |
| `src/vsr/replica.zig:4072-4144` | The primary of `v` keeps one JV per replica in memory (`join_view_from_all_replicas`). It is cleared only when the view changes (`:10318`) or starts (`:10211`), or with the process. `:4088-4094` asserts that a second JV of the same replica and view is the same. |
| `src/vsr/replica.zig:5528`, `src/vsr/client.zig:491-497, 603-609` | `client.view` is the highest view of a reply (the view of the prepare) or of a `pong_client`. |
| `src/vsr.zig:1212-1272` | Quorums. N=5: replication 3, view change 3. N=6: replication 3, view change 4. |
| `src/vsr/replica.zig:9692-9698` | `// Uncommitted ops may not survive a view change, but never truncate committed ops.` / `assert(op >= @max(commit_max, self.commit_max));` |

### 1.2 How far the last vote of a lost replica can be ahead

All places that raise the view of a replica (`grep transition_to_view_change_status(`):

| Site | Increase |
|---|---|
| `:890` restarted primary | +1 from a view that has started |
| `:2590` EV quorum | +1 from a view in which a view-change quorum has sent an EV |
| `:2725` lagging primary forfeits | up to +(N-1) from a view in which a view-change quorum has sent a JV |
| `:2817`, `:11229` | to a view that another replica is already in |
| `:10245` syncing would-be primary | +1 on top of the above |

Let `c` be the view in which the last requests of `recover` are committed. A replication quorum
acknowledges them in `c` after the loss, and it intersects every view-change quorum. So no
view-change quorum has sent an EV or a JV for a view later than `c`. A primary that forfeited view
`v` never leads `v`, so `c >= v + 1`. Hence the last vote is at most

    c + 1                    after an EV quorum     (the only case that the +2 is made for)
    v + N - 1 <= c + N - 2   after a forfeited view, +1 for each successive syncing skip

For N=3 this is `c + 1`, so `+2` is enough. For N=5 it is `c + 3`, for N=6 `c + 4`: `+2` is not.

### 1.3 Call chain and reachability

* `tigerbeetle recover` -> `src/tigerbeetle/main.zig:195, 607-659` `command_reformat` ->
  `ReplicaReformat.client_request_callback` (`replica_reformat.zig:171-173`) -> `format` with
  `view = client.view + 2`, `log_view = 0`.
* `tigerbeetle start` on that file -> `replica.zig:897-902` (view > log_view) ->
  `transition_to_view_change_status(self.view)`: the replica votes in the new, lower view, becomes a
  backup, repairs itself and sends `prepare_ok`s in that view.
* The old vote: `tick` / `on_message` -> `on_join_view` -> forfeit (`:2725`) -> `send_join_view`.

Everything is reachable with the documented commands plus link failures. No internal function, no
configuration outside the defaults.

### 1.4 Trigger scenario (N=5)

1. View 1, primary R1. R2 and R0 are cut off for more than one checkpoint (960 ops).
2. R1 is cut off. R0, R3, R4 change to view 2 (primary R2). R2 gets the vote of R0, then the one of
   R1, but not those of R3 and R4. Quorum {R0, R1, R2}. R2 lags, so it forfeits. Of its quorum only R1
   has the latest checkpoint; the next view of R1 is 6. R2 votes for view 6, and R1 receives the vote.
3. R1 is cut off again and waits in view 6. The disk of R2 is lost. R0, R3, R4 go on in view 3.
4. `tigerbeetle recover`, `tigerbeetle start`: R2 is back with view 3 + 2 = 5. View 5, primary R0.
5. Split {R1, R4} | {R0, R2, R3}. An op is committed in view 5 by R0, R2, R3 and acknowledged.
   R1 has the old vote of R2, its own and the one of R4: a quorum of 3. It starts view 6 without
   the op.
6. The split heals. View 6 is the highest view; everybody adopts its log.

At most two of the five replicas are unavailable at any time.

### 1.5 Safeguards that were considered

| Safeguard | Effect here |
|---|---|
| The 8 committed requests of `recover` | Protect ops that the lost replica acknowledged (nacks). They say nothing about its votes. |
| `:4088-4094`, JVs of a replica for one view must be identical | Fires only if the rebuilt replica votes in the same view 6 while R1 still waits. In the scenario the old vote has been counted before that. |
| `:9696`, never truncate committed ops | Fires in replicas that know that the op is committed. It stops them; it does not bring the op back. A replica that does not know it truncates silently. |
| Superblock `commit_max` | Same as above: repeated stops until the new view has as many ops. |
| R1 reconnects before R2 is rebuilt | Then the cluster moves to view >= 6 first, and `recover` gets a later view. The scenario needs R1 to stay cut off, or unable to form a quorum, until the rebuilt R2 has acknowledged an op. |
| R1 restarts | Loses the old vote. This is the control experiment of the reproduction. |

### 1.6 Counterexample

`spec/output/MC_hunt_disk_loss_committed.bfs1.out`, 67 states, `CommittedOpSurvives` violated.
Compact version: `confirmation/MC-6/tools/ce_timeline.txt`. Steps that matter, next to the real run:

| Counterexample state | Real cluster (`run/final/n5_heal_1.txt`, `n5_heal_disk_1.txt`) |
|---|---|
| 2-9: ops committed in view 1, only R1 has the checkpoint | bulk load while 2 and 0 are cut off |
| 16: R2 view 2 -> 6, sends JV(6), log_view 1, op 2 | `lagging primary; forfeiting (view=2..6 checkpoint=0..959)` |
| 17: R1 joins view 6 | replica 1: `view=2..6` |
| 18: R2 loses its disk | `kill -9`, data file (view 6) deleted |
| 19-44: view 3, primary R3, more commits | same |
| 50: `disk.2.sb.view 6 => 5, logView 0` | `inspect superblock`: `view 5, log_view 0` |
| 51-61: R2 restarts, view 5, primary R0 | same |
| 62-65: op committed by R0, R2, R3 | transfer 1000 acknowledged to the client |
| 66: R4 joins view 6 and votes | link 1-4 up |
| 67: R1 has {R1, old R2, R4}, starts view 6 without the op | same three votes in the log of replica 1 |

## 2. Developer knowledge

### 2.1 Stated intent

* `src/vsr/replica_reformat.zig:14-21`: "The +2 is because: - We don't want to join in the same view,
  since the replica might have participated in it before being lost, and we can't remember any promises
  we made. - Likewise, we don't want to go to view + 1 -- if we were the first to collect a EV quorum
  before being lost, we might have sent a JV. Since we don't remember, we must skip past `view + 1` to
  ensure that we don't send a different JV. (We have the invariant that if a replica sends a JV for a
  given view, then all JV's it sends for that view will be identical.)"
* PR #2996 "CLI: Add `tigerbeetle recover` subcommand" (merged 2025-05-30, `ccbbfbc3f`), section
  "Explanation for `view + 2`": the same text. "The cluster needs a healthy (view-change) quorum for
  this process to work." The description and the review comments do not mention forfeited views.
* `docs/operating/recovering.md:6-13`: `format` "would create a replica that believes that any
  operation that it hasn't seen can be safely nack'd -- unaware of the promises it made which were lost
  with the old data file. This could cause the cluster to lose committed data. Instead of `tigerbeetle
  format`, use the `tigerbeetle recover` command [...] Note that `tigerbeetle recover` requires the
  cluster to be healthy and capable of view-changing."
* `CHANGELOG.md:2701`: "`tigerbeetle recover` subcommand, which can be used to _safely_ recover a replica
  that is permanently lost."
* `src/vsr/replica.zig:2706-2707`, the jump: "As an optimization, jump directly to a view where the
  primary will have the cluster's latest checkpoint."
* `docs/operating/cluster.md:15`: "The optimal, recommended size for any production cluster is 6
  replicas."

Nothing says that the loss of acknowledged data by `recover` is accepted.

### 2.2 History

* The forfeiting jump existed before `recover`: `95820d53c573be` (2023-03-17), refined in
  `62375351137d00` (2024-09-05). `view + 2`: `90f0c8a51` (2025-05-27), its explanation: `1aac2d1a3`
  (2025-05-29).
* Upstream `main` on 2026-12-24: `replica_reformat.zig` is identical to this checkout; its last commit
  is `67081f822` (2026-06-02).

### 2.3 Tests

* `src/vsr/replica_test.zig:329` and `:357`: `recover` in a cluster of 3 without earlier view changes.
* `src/vopr.zig:519, 1583-1591`: 30 % of the random restarts rebuild the replica.
* No test sets up a vote for a later view before the loss. No test asserts the behaviour above.

### 2.4 Prior reports

Searched on 2026-12-24: issues and pull requests of tigerbeetle/tigerbeetle in all states through the
GitHub search API (hits): `reformat` (17), `"tigerbeetle recover"` (14), `recover data file lost` (7),
`replica_reformat` (0), `recover view "view + 2"` (23), `reformat view change vote` (0), `recover
join_view old vote` (0), `recover DVC lost replica` (8), `recover "higher view"` (2), `lost replica
nack committed` (7), `forfeit view lagging primary` (7), `reformat nack` (1), `recover "promises"` (1),
`stale DVC quorum` (3), `recover data loss committed transfer missing` (0), `reformat vopr correctness`
(2); open pull requests with `recover` (0), open issues with `recover` (6). Also `git log`/`git blame` of
the files above and two web searches. Raw results: `confirmation/MC-6/search/`.

| Report | Relation |
|---|---|
| [#2767](https://github.com/tigerbeetle/tigerbeetle/issues/2767) (closed by #2996) | `tigerbeetle format` forgets *acknowledged operations* of a lost replica. Another command and another promise. |
| [#2996](https://github.com/tigerbeetle/tigerbeetle/pull/2996) | Introduces `recover` and `view + 2`; considers a vote for `view + 1` only. |
| #2969, #3018, #3205, #3255, #3641, #3701, #2284 | Documentation, tests, re-entrancy, evicted sessions, the forfeit heuristic. Not this defect. |

None reports that `recover` can choose a view that is lower than a view of an earlier vote.
Limit of the search: only public GitHub data and the web; no chat or private trackers.

## 3. Reproduction

Test: `repro/test_bugMC-6_recover_forgotten_vote.py` (sha256 `37ef11c4...`), binary
`/mnt/run/tigerbeetle/tigerbeetle` (sha256 `76cd1413...`, `65535.0.0+aea893f`, unmodified ReleaseSafe
build of the same commit). All runs below used exactly these two files (`run/final/SHA256`).
Output: `run/final/*.txt`, counts: `run/final/SUMMARY`, logs of the replicas: `run/final/*/`.

| Level | What | Transfer lost |
|---|---|---|
| 0, documented commands, no fault but the disk loss | `--scenario plain`, N=5 | 0/3 |
| 1, links go down and up at chosen moments | `heal` N=5 5/5, N=6 3/3, on disk with the default options 1/1 | 9/9 |
| 1, the same, and the primary crashes after its reply | `crash` N=5 5/5, N=6 3/3, on disk with the default options 1/1 | 9/9 |
| 1, control: replica 1 restarts, which drops the old vote | `--control restart` N=5 10, N=6 3 | 0/13 |
| 1, control: `recover` runs in a later view; replica 1 keeps the old vote | `--control later-view` N=5 10, N=6 3 | 0/13 |

No run of this set failed in the setup. Levels 2 and 3 were not needed.

Runs with `--development` on a RAM disk: that option allows a file system without Direct IO, makes
caches and batches smaller, and does not lock memory (`src/tigerbeetle/cli.zig:415-427`). The runs on
disk do without it.

The two controls change one factor each: without the old vote, or with a new view beyond it, nothing
is lost.

The failed assertions in `heal`: the replicas that have the committed op stop as long as the last op of
view 6 is lower than it, and adopt view 6 as soon as new requests have reached its number
(`run/final/n5_heal_1.views_and_stops`: stopped at 1033, adopted at 1034). This fits
`src/vsr/replica.zig:9696`. The release build prints no stack trace, so the line is from reading the
code.

### Problems of the test itself during development (not counted, fixed before the measured set)

* The interactive REPL drops input that is typed before it has asked for the cursor position.
* `sync: done` is logged at the next checkpoint only; the test waits for `sync: ops=` instead.
* Ports from the ephemeral range: a replica could not bind its port (`AddressInUse`), and the load hung.
* An early schedule cut the cluster into three parts for a second. The final one keeps three of five
  replicas connected at all times.
* Transfer 2 was sent before the lagging replica of the quorum had caught up and timed out once.

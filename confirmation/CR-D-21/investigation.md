# CR-D-21: evidence record

Checked revision: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18). `src/vsr/replica.zig` on
upstream `main`, fetched 2026-12-24, is byte-identical (`logs/upstream-main-replica.zig`).

Names used below: A is the old primary (view v), B the new primary (view v+1), op P a prepare that
only A has, "survivors" the replicas that are left when A is unreachable and B is dead.

## 1. Code audit

**Where the signal is given.** `on_prepare`, `src/vsr/replica.zig:2043-2047`:

```zig
if (message.header.op > self.commit_min and !self.journal.has_prepare(message.header)) {
    self.replicate(message);
    if (message.header.op > self.op) {
        self.commit_fault.signal(self.clock.monotonic());
    }
}
```

The view of the message is first compared at line 2062, after the signal. An older-view prepare then
goes to `on_repair` (2067), which drops it: "ignoring (would advance self.op)". So the replica cannot
use the message, but has already counted it as a sign of life.

**The same check in the heartbeat handler.** `on_commit` (2396) returns for an older view (2408) and
for a newer view (2413), and counts a heartbeat only if its timestamp is newer than the last one
("Old/duplicate heartbeats don't count.", 2427). Only then does it signal (2431). `on_prepare` has
neither check.

**What the signal does.** `src/vsr/fault_detector.zig`: `signal` (57) clamps the time since the last
signal to 100 ms .. 2 s, averages it (4/5 old, 1/5 new) and restarts the silence. `tardy` (86) is red
once the silence exceeds three times the average. A backup that sees red sends `exit_view`
(`tick_normal_heartbeat_fault`, replica.zig:1587-1627). The average starts at 2 s in every new view
(resets at 10013, 10092, 10134), so the first limit is 6 s, or 5.1 s after one heartbeat. With an idle
primary it settles at 500 ms (limit 1.5 s).

**Who sends old-view prepares.**
- A itself. `on_prepare_timeout` (3632) sends the oldest prepare without a quorum to every replica
  that has not acknowledged it (3698). First after 250 ms, then after 2 x round trip + 10 ms + a random
  time up to min(10 s, 10 ms x 2^attempt) (`src/vsr.zig:747`, `:868`, `src/config.zig:120-125`). It never
  gives up while A believes that it is the primary. The abdication timeout (3702) only stops A's
  heartbeats (11418-11437), not these resends.
- B, while it is alive. `replicate` (8585) lets a normal primary forward any prepare it does not have,
  explicitly also older ones ("maybe(message.header.view < self.view)"). B never stores op P, so it
  forwards every copy again. A backup therefore counts each copy twice, B counts it once.

## 2. Reachability and safeguards

Entry point: any replica connection -> `on_message` (1725) -> `on_prepare` (1803). No test or debug
option is involved.

Needed for a late failover:
1. A holds op P and no other replica has it (A lost its links before the request was replicated).
2. A can send again but still hears from nobody. Any ping, pong, `exit_view` or `join_view` of the
   newer view makes A step down (`jump_view`, 11125), and pings are sent every second.
3. The new view has not prepared anything at the position of op P. Otherwise `op > self.op` is false.
4. B dies while the learned interval is still long, i.e. within about a second of its election.

Safeguards seen: (2) and (3) end the effect as soon as A hears anyone or new requests arrive. The
growing resend gap ends it with probability 1, without a fixed bound. None of them prevents the delay
that has already happened.

One-way faults are part of the project's fault model:
- `docs/internals/vsr.md:120`: "This protocol approach enables liveness under asymmetric network
  partitions. For example, a replica which can send to the cluster but not receive ..."
- `src/vsr/replica_test.zig:450` and `:479` test an isolated primary that can only send.
- `src/testing/packet_simulator.zig:80` has asymmetric partitions.

No existing test combines old-view prepares with the failure detector.

## 3. Developer knowledge

The line was added by PR #3471 (commit 8c7473416, 2026-01-23, merged 2026-02-03). Before it, only
commit messages reset the backup's timeout. The author discussed the line in the review:

- 2026-01-27, https://github.com/tigerbeetle/tigerbeetle/pull/3471#discussion_r2731622512:
  "I am slightly worried here --- we don't do a _strict_ monotonicity check here like we do for commits,
  so potentially there can be a case where an unappendable message falsely signals that the primary is
  not dead?"
- 2026-02-03, https://github.com/tigerbeetle/tigerbeetle/pull/3471#discussion_r2757876762:
  "Finally convinced myself that I don't need to! ... the signaling would escalate that from a
  performance issue to an availability issue. ... our replication topology is not cyclic. ... If in
  view=v we commit op=10 and prepare op=11, and then in v+1 op=11 gets truncated, but is _not_ replaced
  ... the op=11/view=v can get "wrongly" replicated. It will die at the ends of the ring, and so I don't
  think its worth it to make the code more complex to handle that case (realistically, the problematic
  op will die out well before we view change)."
- Same review, https://github.com/tigerbeetle/tigerbeetle/pull/3471#discussion_r2731586083, on the 6 s
  after an election: "slower than necessary for _chained_ failures, but I think that's OK."

That argument covers copies that are forwarded along the ring. It does not cover A resending op P, which
does not die out. The ring is gone since 3aa232f95 (#3669, 2026-04-26), and since 4e275db15 (#3704,
2026-05-08) every resend goes to all replicas without an acknowledgement. Neither review came back to
the question (`logs/pr-3669.txt`, `logs/pr-3704.txt`).

Related, but different:
- `replica.zig:2392-2395`, "Known issue: TODO The primary should stand down if it sees too many retries
  in on_prepare_timeout()". This is about the *current* primary.
- #3528: test for a current primary that cannot receive requests and never abdicates.
- #3534: a truncated message can block a connection and leave the primary "asymmetrically partitioned".
  Comment by the author of the detector, which speaks *against* the relevance of such faults: "I _think_
  we should rely on transport level guarantees for _availability_ here!"
- #476 (2023): commits as heartbeats, with timestamps so that old ones do not count.

## 4. Novelty: PARTIALLY KNOWN

Searched on 2026-12-24: 36 queries over issues and pull requests in every state
(`logs/upstream-search*.txt`), git log and blame of the line, comments, docs, tests, two web searches.
No issue or pull request reports either effect. Known from the review of #3471: an older-view prepare can
be counted here, dismissed for forwarded copies. New: the old primary keeps resending, so it does not die
out; the measured delay; the double counting that makes backups suspect a healthy new primary.

Not `KNOWN`, so the finding is not dropped.

## 5. Reproduction record

Builds: `build/head/tigerbeetle` is the unmodified release build of the checked revision,
`build/fixed/prefix/bin/tigerbeetle` the same with `patch/on_prepare_view_check.diff`
(`zig build install -Drelease`, `logs/build-head.log`, `logs/build/fixed-server.log`).

**Main test:** `repro/test_bugCR-D-21_stale_prepare_delays_failover.py`. Six real servers, the real
`tigerbeetle repl` client, TCP proxies between the replicas that forward, hold back or drop whole
messages. Each trial has a control with the same kill time in which A stays cut off in both directions.
"Late" means: the client's answer came more than 2 s later than in the control *and* the survivors logged
a sign of life from after B's death. "Early" means more than 2 s earlier.

| Batch | B killed after its election | Late | Early | Late with the fix | Log |
|---|---|---|---|---|---|
| Level 0 | random, 0-10 s | 1/12 | 0/12 | - | `logs/level0/` |
| Level 0, final script | random, 0-10 s | 0/12 | 0/12 | 0/12 | `logs/final-level0/` |
| Level 1, first check | 0.5 s | 0/4 | 0/4 | - | `logs/smoke2/` |
| Level 1 | 0.5 s | 7/15 | 0/15 | - | `logs/level1/` |
| Level 1, check after an edit | 0.5 s | 1/3 | 1/3 | - | `logs/sanity-3-pairs.txt` |
| Level 1, check of the final script | 0.5 s | 2/4 | 0/4 | - | `logs/final-check/drop.txt` |
| Level 1, final script | 0.5 s | 9/16 | 1/16 | 0/16 | `logs/final-level1/` |
| Level 1, project's cluster simulator, one trial per seed | 0.5 s | 287/400 | 0/400 | 0/400 | `logs/simulator/` |

One of the 16 controls of `logs/level1/` was invalid (port already in use), so 15 pairs count there.
The simulator measures from the crash of B to the election of the next primary, without a client.

Slowest: 14.9 s without service at Level 0 (5.75 s in the control), 16.39 s at Level 1 (5.34 s), 33.66 s in
the simulator (6.74 s). In the slowest trial of `logs/final-level1/` A logs "abdicating" at 17:31:18.881 and
still resends op P twice after that. In its partner with the fix op P arrives after 3.06 and 4.28 s and the
backups still suspect B after 5.11 s. Levels 2 and 3 were not needed.

Four more trials without a control (`logs/hold-count/senders-drop.jsonl`) had answers after 4.55, 4.66, 5.78
and 12.55 s. Two extra simulator seeds (`logs/simulator/probe.txt`) were both late.

**Second effect of the same line: a healthy new primary is suspected.** If the old copies arrive in one
burst, the average collapses. With n copies B counts n signals and the backups 2n. In all 8 examined trials
in which the backups suspected a live B, the logged interval is exactly 100 + 1900 x 0.8^(2n) ms (n = 8, 9,
10: 153.48, 134.227, 121.905 ms; `logs/hold-count/`, `logs/final-check/hold.jsonl`). Three times that is less
than the 500 ms between heartbeats.

| Relay holds messages back, then delivers them at once | All four suspected a live B | Control | With the fix | Failover late | Log |
|---|---|---|---|---|---|
| | 4/12 | 0/12 | - | 0/12 | `logs/hold/` |
| | 2/4 | 0/4 | - | 0/4 | `logs/final-check/hold.txt` |
| | 11/12 | 0/12 | 0/12 | 0/12 | `logs/hold-fixed/` |

In these batches every failover was early (about 4 s), none was late. The counting runs in
`logs/hold-count/`, without a control, had 4/6 and 2/4.

**Plain TCP, no proxies** (`plain_tcp_check.py`, network namespaces and iptables):
- One-way packet loss, B killed after 0.5 s: never late, 0/4 (`logs/plain-tcp.txt`) and 0/8
  (`logs/plain-tcp-oneway-affected.txt`). The backups suspected B after 0.3-0.6 s or 4.1-4.5 s, with the fix
  after 4.1 or 5.1 s (`logs/plain-tcp-oneway-fixed.txt`). The lost packets include acknowledgements, so TCP
  only repeats old bytes. A late failover therefore needs something between the replicas that ends the TCP
  connections and relays only one direction, or a fault that stops A from reading while it can still send.
- Two-way outage of A that heals 2 s after the election, nobody killed: some backup suspected the healthy B
  in 2/8 (`logs/plain-tcp.txt`) and 2/16 trials (`logs/plain-tcp-heal-affected.txt`), and B was replaced in 1
  of these 24. With the fix 0/16 (`logs/plain-tcp-heal-fixed.txt`). Same outage without a pending request: 0/4.

**Fix.** `patch/fix_and_test.diff` holds the one-line check and a new test in `src/vsr/replica_test.zig`.
- The new test fails on the original code (`FailoverDelayed`, `logs/regression/affected.txt`) and passes with
  the check (`logs/regression/fixed.txt`). Its first version used only the default seed 123, which happens to
  show no delay, and passed on both. It now tries seeds 0, 1 and 2.
- With the check, all 61 existing cluster tests and both failure detector tests pass (`logs/tests-fixed/`), and
  so do VOPR seeds 1-24 (`logs/vopr-fixed/`).

`patch/simulator_measurement.zig` is the code of the simulator measurement. To repeat it, append it to
`src/vsr/replica_test.zig`, run `zig build test:unit:build -Drelease -- CRD21`, then
`CRD21_FROM=0 CRD21_COUNT=20 zig-out/bin/test-unit`.

**Set aside:** `logs/invalid-first-batch/` (see its README). There B was killed long after its election and
op P was prepared late, although the script printed "REPRODUCED". The script now reports such trials as
invalid.

`model/delay_model.py` (`logs/delay-model.txt`) simulates only the two timers. It was used to choose the kill
time and is not evidence about the server.

## 6. Limits

- All servers ran on one Linux host.
- The late failover was not seen on direct TCP connections, see above.
- The delay has no fixed bound. 26.9 s more than the control is the largest value seen, in 1 of 400 seeds.

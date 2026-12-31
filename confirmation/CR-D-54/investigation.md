# CR-D-54: investigation record

Target: TigerBeetle, commit `aea893f0298328321d57015d84717082358c2d2d` (0.18.2-2). On 2026-12-24 this was
also the head of upstream `main`; `src/message_bus.zig` is identical there (`upstream/main-message_bus.zig`).

Claim under test: the addresses of the replicas are fixed at the start, and a replica dials only replicas
with a higher index. If an address changes, or if only the lower-numbered replica of a pair cannot open
connections, the link "is then not re-established until processes are restarted".

Sections 1 to 3 are the evidence of phase 1. Section 4 is the reproduction, section 5 corrects the claim,
and section 6 gives the basis of the verdict.

## 1. Code audit

### What the code does

| Where | Fact |
|---|---|
| `src/message_bus.zig:148-150` | The address list is copied once, in `init`. It is only read after that (`:514`, `:592`). |
| `src/message_bus.zig:330-343` | `tick_connect`: a replica connects to `replica + 1` and up. A client connects to all replicas. |
| `src/message_bus.zig:508-509` | `connect_connection` asserts `replica > bus.process.replica`. |
| `src/message_bus.zig:614-621` | A failed attempt logs a warning and frees the connection. The next tick tries again. |
| `src/config.zig:106-107` | The delay between attempts is 50 ms to 1 s (exponential, with jitter). |
| `src/message_bus.zig:716-771` | `recv_update_peer` accepts a connection from any replica index, and replaces an older one (`:741-748`). It does not require the peer to be lower-numbered. |
| `src/message_bus.zig:366` | If no slot is free, connections are reclaimed only for the sake of preceding replicas. |
| `src/message_bus.zig:902-915` | `send_message_to_replica` drops the message if there is no connection, with a log line at debug level. |

The comment at `src/message_bus.zig:332-334` gives the reason for the rule: "Each replica is responsible for
connecting to replicas that come after it in the configuration. This ensures that replicas never try to
connect to each other at the same time."

### Call chain

`tigerbeetle start` -> `Replica.tick` -> `MessageBus.tick` -> `tick_connect` -> `connect` ->
`connect_connection` -> `connect_timeout_callback` -> `io.connect` -> `connect_callback`.
It runs on each tick of each replica in normal operation. The path is reachable.

Consumers of the missing link:

- `src/vsr/replica.zig:8585-8613` `replicate`: the primary sends each prepare directly to each other replica.
- `src/vsr/replica.zig:11418` `send_commit`: heartbeat of the primary.
- `src/vsr/replica.zig:2549` `on_exit_view`, `:2608` `on_join_view`: view change messages.
- `src/vsr.zig:1212-1273` `quorums`: 2 of 2 replicas, 2 of 3, and for the view change 4 of 6.
- `src/vsr/client.zig:666` `on_request_timeout`: resends for as long as there is no reply.
- `src/repl.zig:703-706` (session registration) and `:718-749` (requests): loops without a time limit.

### Reachability and trigger

The trigger needs a pair of hosts of which only one can open connections to the other: a stateful firewall
or security group that permits one direction only, or a host behind NAT or egress filtering. Then:

1. Replica `a` cannot open connections to replica `b`, with `a < b`. `b` can open connections to `a`.
2. `a` dials and fails. `b` does not dial, because `a` is lower-numbered.
3. There is no connection between `a` and `b`, although an established one would carry both directions.
4. If the cluster needs that pair for a quorum, it does not commit.

It is a persistent condition of the environment, not a race.

### Safeguards that were looked for

- Forwarding through a third replica: none. Prepares, acknowledgements and view change messages go directly
  to the recipient.
- A fallback that makes the higher-numbered replica dial: none.
- Other quorums: if enough other replicas can communicate, the cluster continues without the pair. This is a
  real mask in larger clusters; see section 4, `six-pair-blocked`.
- A check at the start, or a message for the operator: the lower-numbered replica logs `on_connect: error`.
  The higher-numbered one logs only the consequence (`heartbeat lost`), not that a peer never connected.

## 2. What the developers know

### Issue tracker, pull requests and reviews

First, 65 queries with `gh search issues` over issues and pull requests in all states (`upstream/search-*`,
`search2-*`, `search3-*`), the advisories (none were returned), the file list of the Swival audit, and the Jepsen
analysis of 0.16.11. Discussions are disabled in the repository.

That search does not cover inline review comments. So all texts of the repository were downloaded on 2026-12-24 and
searched locally: 3,984 descriptions of issues and pull requests, 5,036 comments, 14,505 inline review comments and
1,007 review summaries. The patterns cover who connects to whom, one-way and asymmetric networks, firewalls and NAT,
failed connections, partial connectivity, and changed addresses (`search-scripts/`, results in
`upstream/all-*hits*.txt`, texts in `upstream/all-texts.tar.xz`).

**Address change: reported, closed as not planned, not fixed.**

- https://github.com/tigerbeetle/tigerbeetle/issues/74 "Support DNS based addresses for nodes", closed as not
  planned on 2026-03-06. https://github.com/tigerbeetle/tigerbeetle/issues/74#issuecomment-2946005387:
  "When Kubernetes reschedules a pod (node failure, resource pressure, updates), it gets a new IP address. The
  remaining cluster members still reference the old IP, leading to: [...] Inability to reach quorum if
  multiple pods are rescheduled". Closing comment: `#issuecomment-4011654813`.
- https://github.com/tigerbeetle/tigerbeetle/issues/3925 "Support client bootstrap / service discovery separate
  from replica addresses", closed as not planned on 2026-12-21.
- Neither the issues nor their comments mention which replica dials.
- #3374 (merged 2025-11-13) made the message bus own the address list, "to allow for changing addresses". At the
  target commit nothing changes the list.

**The mechanism: described by a TigerBeetle developer in a review, not reported as a defect.**

- https://github.com/tigerbeetle/tigerbeetle/pull/3206#discussion_r2316831186 (2025-09-02). The question was whether an
  assertion can fail if a standby S is started with an address list that the running replica R does not have:
  "R will never connect S until it is restarted [...] Consequently, S will not be able to send messages to R till
  R is restarted (since it doesn't directly establish a connection to R and always waits for R to connect to it)."
- This names the root cause. The trigger is an outdated address list, not a network in which only one side can
  connect.

**Only the lower-numbered replica cannot connect: no text was found that describes it.**

**A missing link in general: a known limitation of the protocol.**

- `src/testing/cluster/network.zig:34-40`: the simulator requires liveness only of a core of replicas that have "direct
  bidirectional connectivity".
- `src/vopr.zig:933-939`: "If a primary ends up being outside of a core, and is only partially connected to the core,
  the core might fail to converge".
- #2678: "The *actual* solution is implementing partial connectivity awareness".
- These texts take the missing link as given. Here the network permits the link, and the message bus does not set
  it up. The simulator has its own message bus without connections (`src/testing/cluster/message_bus.zig`), so it
  cannot show this.

Read, and not a report of this defect: #243, #3221, #3641, #2942, #2976, #2509, #2969, and the pull requests
#2476, #476, #3528, #3534, #3272, #17, #888, #3245.

#3692 (closed): the highest of six replicas had no peers after a restart as a pod, although `nc` worked in
both directions. A maintainer suspected the network configuration, and no cause was named. This is
consistent with the address trigger, but nothing in the thread proves it.

### History of the rule

- Proposed in the review of pull request 6, 2021-03-20,
  https://github.com/tigerbeetle/tigerbeetle/pull/6#pullrequestreview-616935775: "Each replica connects to all
  replicas to it's right in the configuration" and "We're not doing NAT hole punching so the above should
  hopefully be okay".
- Introduced by commit `834606e83` (2021-03-24). Before that, each replica dialed all others.
- Restated in https://github.com/tigerbeetle/tigerbeetle/pull/12 (2021-04-21) and in
  https://github.com/tigerbeetle/tigerbeetle/pull/3748#discussion_r3310752587: "we only get incoming
  connections from replicas _preceding_ us in the configuration".

So the rule is deliberate, and it rests on the assumption that each replica can reach the ones after it.

### Documentation

- `docs/operating/deploying/README.md:34-37` and `src/tigerbeetle/cli.zig:398-404`: `--addresses` must match on
  all replicas and clients. So a changed address is documented as a change on all machines.
- `docs/operating/cluster.md:19-23`: six replicas stay available if at least four of the machines have not
  failed.
- `docs/ARCHITECTURE.md:610-614`: the replicas assume a weak transport; the message bus is not tested in the
  simulator.
- `docs/internals/vsr.md:120`: the protocol is meant to stay live under asymmetric partitions.
- No document says which direction has to be open (searched for firewall, NAT, inbound, outbound, port,
  ingress and egress).

### Tests

- `src/message_bus_fuzz.zig:90-101`: random connect errors per attempt, never a direction that stays closed.
- Vortex: its faulty network only delays, corrupts and heals.
- `src/vsr/replica_test.zig:404,417,450,466,479`: asymmetric partitions of messages, above the message bus. They
  assume that the open direction still delivers messages. With one connection per pair, dialed from one side,
  a direction that is open for connections may deliver nothing.

No test asserts the behavior examined here.

## 3. Known status

`PARTIALLY KNOWN`. The same wrong outcome (a pair of replicas stays disconnected) has two triggers:

- known: one side has an outdated address, because a replica moved (#74, #3925; not fixed) or was added (review
  comment in #3206, which also names the root cause);
- new: all address lists are correct, and only the lower-numbered replica of a pair cannot open connections.
  Restarts do not help in this case, in contrast to the known one.

The finding comes from code review. A partially known finding is not dropped, so the new part was reproduced.

## 4. Reproduction (level 0)

Test: `../../repro/test_bugCR-D-54_one_way_dial.py`. It uses only `tigerbeetle format`, `start` and `repl`, with
an unmodified binary. Each replica runs in its own network namespace with its own address. The condition is one
ordinary firewall rule on the host of the target replica:

    iptables -A INPUT -p tcp --syn -s <the other replica> -j REJECT --reject-with tcp-reset

Binary: `/mnt/run/tigerbeetle/tigerbeetle`, bit-identical to a clean build of the commit (`build/provenance.txt`).

    cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro
    timeout -k 10s 5m python3 test_bugCR-D-54_one_way_dial.py --output <new directory> < /dev/null

### Main run (`repro-output.txt`, logs in `runs/main`): 22 trials, exit 0

| Scenario | No reply | Remark |
|---|---|---|
| 2 replicas, 0 cannot connect to 1 | 3/3 in 45 s | replica 1 dialed 0 times |
| the same with DROP | 1/1 in 66 s | three attempts, each ends in `ConnectionTimedOut` |
| the same, both replicas restarted halfway | 1/1 in 45 s | the restart does not help |
| rule added while the cluster runs, then replica 1 restarted | 1/1 in 45 s | the open connection had kept working |
| 3 replicas, 0 cannot connect to 1, replica 2 crashes | 3/3 in 45 s | replica 0 was already stuck in `view_change` |
| 6 replicas, 0 cannot connect to any, replicas 1 and 2 crash | 1/1 in 45 s | 4 of 6 machines are up, only 3 can communicate |
| 6 replicas, only 0 cannot connect to 3, replicas 1 and 2 crash | 0/1 | reply after 19.4 s, see below |
| 3 replicas, 2 moves to a new address, 1 crashes | 1/1 in 45 s | the known trigger |

Controls, all with a reply: the mirror image with 2 replicas (3/3, 1.3 s), with 3 (3/3, 0.7 to 1.3 s) and with 6
(1/1, 6.7 s); no rule with 2 and 3 replicas (1/1 each); replica 0 moves instead of 2 (1/1, 2.7 s).

In each blocked trial, the direction from the higher- to the lower-numbered host was open: checked three times,
on the port of the replica and with an echo server that moved 1 MiB each way. After the rule was removed, the
reply came within 0.2 to 10.5 s, without a restart.

### Production settings, data files on disk (`repro-output-production.txt`, `runs/production`): exit 0

Blocked pair 1/1 without a reply in 45 s; mirror image with a reply after 1.4 s.

### The processes keep running while nothing progresses

- Replica 0 dials 92 to 115 times during the window (REJECT, 2 replicas).
- Replica 1 logs `tick_normal_heartbeat_fault: heartbeat lost` every 6 s, and `synchronization failed, partitioned`.
- The client is connected to both replicas and prints nothing further.
- The window (45 s) is 45 times the longest delay between two connection attempts (1 s) and 4.5 times the longest
  timeout of a replica (10 s, `src/vsr/replica.zig:1357-1452`).

### One affected pair out of six replicas is masked

`six-pair-blocked` always got its reply, after 19.4 s in the main run and 15.0, 14.5 and 12.8 s in three more runs
with a 60 s window (`runs/sixpair1` to `3`), against 6.7 s in the control. The cause is an extra view change: the
primary of view 3 (replica 3) has no link to replica 0, and view 4 succeeds. The mask is the quorum: the other
replicas suffice.

An earlier pass of this scenario with a 12 s window (`runs/debug3`) ended without a reply, and the test printed
`NOT REPRODUCED`. The window was shorter than the failover. It is not counted as an outage.

### Short passes while the test was written

`runs/debug1`, `debug2` and `debug3` (windows of 12 to 15 s) gave the same results for the other scenarios. They are
not counted, because the window is too short.

### Escalation

Level 0 triggered it, so levels 1 to 3 were not needed. There is no timing aid, no injected state and no source
change.

## 5. Corrections to the claim

- "Not re-established until processes are restarted" is wrong for the one-way case. A restart does not help
  (`pair-lower-restarted`), and none is needed: the link comes up when the lower-numbered replica can connect.
- For an address change it depends on which replica moves. If a higher-numbered one moves, the lower-numbered ones
  have to be restarted with the new list (`move-highest`). If replica 0 moves, it reconnects by itself, because it
  dials the others (`move-lowest`).

## 6. Basis of the verdict

`REPRODUCED`:

- Reachable: public commands only, and an ordinary firewall rule. The rule can exist in a real deployment, and
  the documentation does not say that it must not.
- Consequence: a real client waits without an answer. With 3 and 6 replicas, the cluster is unavailable at a
  number of crashes that it otherwise tolerates.
- Not resolved downstream: it lasts for as long as the lower-numbered replica cannot connect.

Limits:

- The rule is a deliberate design, with a stated assumption. A maintainer may treat this as a deployment
  requirement that needs documentation, instead of a code change.
- Not observed: wrong or lost data.
- Not measured: how often such one-way networks occur in practice.
- One affected pair among six replicas caused a slower failover, not an outage.
- The suggested fix was not built or tested.

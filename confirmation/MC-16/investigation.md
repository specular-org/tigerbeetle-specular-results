# A primary that receives no requests keeps its role: investigation record

Evidence only. Source: tigerbeetle `aea893f0298328321d57015d84717082358c2d2d` (tip of upstream `main`
when checked on 2026-12-24). All paths are relative to the source tree.

## 1. Code audit

### What makes a primary step down
`primary_abdicate_timeout` (10 s, `src/vsr/replica.zig:1367-1371`) is the only mechanism by which a
primary notices that it cannot make progress. When it fires, `primary_abdicating` is set (3702-3713)
and `send_commit` stops the heartbeats (11418-11437). The timer is started in three places only:

| Site | Condition |
|---|---|
| `replica.zig:1980` | a request arrived, but the clock is not synchronized |
| `replica.zig:7489` | a request was turned into a prepare |
| `replica.zig:10170` | a new primary starts its view with a non-empty pipeline |

It is stopped when no prepare waits for a quorum (2336). A primary with an empty pipeline that
receives no request therefore never starts it.

### What makes a backup suspect the primary
`tick_normal_heartbeat_fault` (1587-1631) asks the failure detector `commit_fault`, which is fed by
two events: a heartbeat (`on_commit`, 2431) and a new prepare (`on_prepare`, 2046). Each heartbeat also
clears the backup's own exit-view vote (2432-2434). Requests are not an input.

### What a backup does with a request
`ignore_request_message_backup` (6455-6494) forwards a new request or a `register` to the primary and
keeps no record of it: no timer, no counter, no comparison with commit progress.

### Call chain from the public API
application call -> `src/vsr/client.zig:755` `send_request_for_the_first_time` -> 743
`send_request_with_hedging` (primary plus one random backup) -> network -> `replica.zig:1940`
`on_request` -> 6296 `ignore_request_message` -> on a backup 6455, on the primary 7489.
On timeout `client.zig:666` `on_request_timeout` repeats this for ever, with at most about 10 s backoff.

### Safeguards met on the way (each one tested in phase 2)
1. **Forwarding by backups** covers a client that has lost only its own link to the primary.
2. **TCP**: replicas share one TCP connection per pair, and TCP needs acknowledgements in the
   opposite direction. If every packet towards the primary is lost, its heartbeats stall as well.
3. **`TCP_USER_TIMEOUT`** of 17 s (`src/constants.zig:481`) resets a connection whose data is not
   acknowledged. The reconnect takes under about 1 s, below the detector's limit of 3 x 0.5 s.
4. **Abdication** itself, if any other prepare is started and then lacks a quorum.

### Trigger scenario
A path that loses only large packets towards the primary (a path-MTU black hole). Heartbeats
(256-byte header) and bare acknowledgements fit; a request that needs more than one full-size packet
does not (here: 20 transfers, `size=2944`). The sender's kernel retransmits the same large segments, so nothing behind them in that stream arrives.

## 2. Developer knowledge

* `src/vsr/replica_test.zig:479-495`, "partition primary-all (isolate primary, asymmetric,
  send-only)": "Since primary can't see requests, it doesn't know that it needs to abdicate. The rest
  of the cluster needs to view-change anyway." The wanted assertion `c.request(2, 2)` is commented out
  under a `TODO`; the test asserts `c.request(2, 1)`, that is, no progress.
* `CHANGELOG.md:1248-1252` (0.16.74), PR #3528: "Add a replica test for an asymmetric partition where
  the primary can never receive messages, yet still does not abdicate. This test documents the current
  behavior, which must be fixed."
* PR #3528 discussion: "it's only when the primary is shielded from `.request` messages we have a
  problem"; "I think this is exactly the case where the primary itself can't tell if something's off,
  its the case where the rest of the cluster need to coordinate to kick the primary out"; "I think we
  actually can fix it, now? With request hedging, backups can observer when the cluster doesn't make
  progress despite non-zero load!"; "Yes, though I think we will need a timer involved, so that client
  can't too easily trigger a view change."
* PR #3534: upstream's real-process test harness hit the same outage. "An asymmetrically-partitioned
  primary which can't receive requests prevents the cluster from making progress, but primary also
  never abdicates." There the harness had truncated a TCP stream, which real TCP does not do, and the
  fault was removed from the harness.
* Commit a56bfbc09 (2023, introduced abdication, PR #476): "It is essential that the primary step down
  if it cannot make progress. It is possible for all packets _except_ `command=prepare` to succeed
  (`command=prepare` tend to be larger, so are more susceptible to packet loss/corruption). In that
  case, heartbeats/pings would appear fine, but the cluster would be deadlocked." Loss that depends on
  message size is therefore inside the failure model the authors had in mind.
* PR #2311 (2024) fixed the sibling case, a primary that drops requests because its clock is not
  synchronized: "a primary with broken clock can deadlock the cluster".
* `src/vsr/replica.zig:2392-2395` ("Known issue: TODO ...") is adjacent, not the same. It dates from
  2021 and describes lost `prepare_ok`s, which abdication has handled since PR #476.
* `docs/concepts/safety.md:33-34`: consensus "guarantees correct, automatic failover"; 53-57:
  TigerBeetle "detects and overcomes Gray Failure automatically. If [...] the network interface starts
  dropping packets, TigerBeetle automatically adjusts". `docs/reference/sessions.md:64-66`: the client
  "will never time out", "has no retry limits" and "does not surface network errors".
* `src/vopr.zig:933-960` `core_missing_primary`: the simulator does not count a primary outside the
  connected core as a liveness failure. `src/testing/packet_simulator.zig:353-359`: automatic
  partitions never cut client links, so the simulator cannot reach this case on its own.

## 3. Known status

**KNOWN, unfixed.** PR #3528 reports this defect: same trigger, same missing abdication, same outcome.

Searched: upstream issues and PRs in every state (abdicate, asymmetric / one-way partition, step down,
stand down, send-only, gray failure, heartbeat, view change, failover, packet loss, head-of-line
blocking, MTU, client hangs, request never completes), open PRs, commits on `main` after the tested
revision (none), git history and blame, comments, tests, docs, the changelog, the public Specular case
studies and the local persistent findings. No dedicated issue and no fix, open or merged, was found.
Two open issues share only the symptom "client hangs": #3178 was a misconfigured cluster ID, and #1716
has no diagnosis. Neither reports this defect.

The finding comes from a model-checking counterexample, so a known status does not drop it.

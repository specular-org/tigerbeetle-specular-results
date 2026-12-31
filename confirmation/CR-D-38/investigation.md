# CR-D-38: investigation (evidence only, no verdict)

Source: commit `aea893f0298328321d57015d84717082358c2d2d`, the head of upstream `main` on 2026-12-24.
`src/vsr/clock.zig` is identical upstream.

## 1. Code audit

### The cited code

`src/vsr/clock.zig:361-380`, `round_trip_time_median_ns`:

- 363-370: collects the one-way delays of all sources in the current window **except the replica itself**.
- 372: `if (one_way_delays.count() < self.quorum) return null;`

`self.quorum` counts the replica itself:

- The clock is created with `.quorum = quorum_replication` (`src/vsr/replica.zig:1208`). The primary is part of its own
  replication quorum.
- `Epoch.reset` always stores the replica's own sample (`clock.zig:144`), and `synchronize()` counts it when it compares
  with the same `quorum` (`clock.zig:485-486`, own sample asserted in `window_tuples`, 576-578).

So the clock can be synchronized with `quorum - 1` other replicas, but the round-trip time needs `quorum` others.

### Call chain

1. Every replica pings the others. `on_pong` (`replica.zig:1896-1912`) calls `clock.learn(...)`, then
   `round_trip_time_median_ns()`. If the result is not null: `prepare_timeout.set_rtt_ns(rtt_ns)` (1909-1910).
   This is the only caller. Pongs of standbys return before it (1902).
2. If it is always null, `Timeout.rtt` keeps its default (`vsr.zig:738`): `constants.rtt_ticks` = 300 ms (`config.zig:121`).
3. `Timeout.backoff` (`vsr.zig:747`, formula 802): `after = rtt * 2 + backoff with jitter`. Tick = 10 ms.
   Default: 600 ms + 10 to 20 ms or more. Measured on a LAN (1 tick, the minimum): 20 ms + 10 to 20 ms.
4. `on_prepare_timeout` (`replica.zig:3632-3701`) resends **only the first prepare that has no quorum**, after `backoff()`.
5. `on_prepare_ok` (`replica.zig:2326-2335`) calls `prepare_timeout.reset()` when a prepare gets its quorum and others are
   pending. `reset()` (`vsr.zig:772`) keeps the delay that `backoff()` computed.

So n lost prepares are resent one at a time, about 620 ms apart. Only the first resend uses the fixed 250 ms.
Prepares commit in order, so every client with a request in the pipeline (up to 8) waits.

### Reachability

Normal use. The condition is: the primary's process has not heard from `quorum - 1` others plus one more since it started.

- Two replicas: always.
- Three replicas: one is unreachable since the current primary's process started (restart or upgrade of a replica while
  another one is down, start after a power failure without one machine).
- Five replicas: the same with only three running.

Observed with the unmodified binary (`quorums.py`, `logs/quorums.txt`): never measured with 2 of 2, 2 of 3 and 3 of 5;
measured with 3 of 3, 3 of 4, 4 of 4, 4 of 5, 4 of 6 and 6 of 6.

If all replicas were up at first, survivors keep the value that they measured. The finding also names this case ("keeps the
last one"); it is harmless while the network does not change, and it serves as the control in the reproduction.

A resend is needed when a prepare or its `prepare_ok` is lost:

- The connection or the backup's process restarts.
- No fault at all: a replica queues at most 4 messages for a peer (`constants.zig:420`) and drops the rest
  (`message_bus.zig:943-949`). The pipeline has 8 prepares. The backup's queue also carries client requests that it forwards
  to the primary (`replica.zig:6455-6490`), so it drops `prepare_ok` messages.

### Safeguards that may prevent or mask it

- First resend: 250 ms, does not depend on the round-trip time. It helps only the first lost prepare.
- Repair by the backup (`replica.zig:7682-7694`): waits for prepares missing near the head of its log, except on every 50th
  repair timeout, about every 5 s. It then fetches all of them at once. It **does fire** under constant load and rescued
  some fault-free runs. It cannot help when the backup does not know that later prepares exist (after a lost connection or
  a restart), or when only the `prepare_ok` was lost.
- Without message loss there is no resend and no effect.

## 2. Developer knowledge

- `src/constants.zig`, comment at `rtt_ticks` (729): "The conservative round-trip time at startup when there is no network
  knowledge. Adjusted dynamically thereafter for RTT-sensitive timeouts according to network congestion."
- [PR #2583](https://github.com/tigerbeetle/tigerbeetle/pull/2583), merged 2025-01-14 (merge `b4f3d1656`).
  - Commit `e98c0ee58` adds `round_trip_time_median_ns`: "We weren't ever actually adjusting the RTT for timeouts. So when
    computing backoff, we always used `600ms` as the RTT, which is typically too long."
  - The benchmark in the description uses "a cluster-of-3 that only has 2 replicas running": 329.70 s before, 91.80 s after.
  - Review comment afterwards, suggesting `one_way_delays.count() < self.quorum`: "to prevent rtt from jerking abruptly when
    we switch the window?"
  - The last commit, `72e7087ec` "VSR: RTT code review", changes `count() == 0` to `count() < self.quorum`. No later
    benchmark. This disables the measurement in the benchmarked scenario.
- Both commits reached `main` in the same merge. First release: 0.16.23. Before it, no round-trip time was measured at all, so
  **no release ever measured it in the affected clusters**. "Regression" is right between commits, not between releases.
- [PR #2587](https://github.com/tigerbeetle/tigerbeetle/pull/2587) (closed for #2583) wanted to "mitigate slow timeouts in
  compromised clusters".
- No comment, document or test says that a cluster with a bare quorum should keep the default. No test covers
  `round_trip_time_median_ns` (tests in `clock.zig`: 722, 935).
- `docs/operating/cluster.md` recommends 6 replicas. `format` accepts 2 to 6.

## 3. Prior reports

Searched: issues and pull requests in all states including comments (22 queries: rtt, round trip, prepare_timeout, resend,
retransmit, latency with one replica down, two replicas, clock quorum, function and file names), all 19 open pull requests,
all 82 open issues, code search, commits to `clock.zig` since the check, the changelog, the Specular case studies (no
TigerBeetle entry), and two web searches. GitHub discussions are disabled.

**No report of this defect.** Related:

| Report | Relation |
|---|---|
| [#2583](https://github.com/tigerbeetle/tigerbeetle/pull/2583) | Same symptom, other cause (nothing was measured), fixed. Its last commit introduced this defect. |
| [#2587](https://github.com/tigerbeetle/tigerbeetle/pull/2587) | Same goal, other approach, closed. |
| [#2582](https://github.com/tigerbeetle/tigerbeetle/pull/2582), [#2655](https://github.com/tigerbeetle/tigerbeetle/pull/2655), [#2813](https://github.com/tigerbeetle/tigerbeetle/pull/2813), [#3704](https://github.com/tigerbeetle/tigerbeetle/pull/3704) | When `prepare_timeout` is reset, to whom it resends. Not the round-trip time. |
| [#2942](https://github.com/tigerbeetle/tigerbeetle/issues/2942) | Slow cluster of 6, other cause. Shows "queue full, dropping command=prepare" in production. |
| [#3641](https://github.com/tigerbeetle/tigerbeetle/issues/3641) | A real deployment with 2 replicas. |

Novelty: `PARTIALLY KNOWN`. Known: resends that wait for the 300 ms default although the network is fast, reported and fixed in
#2583. New: the quorum check from the end of that pull request keeps the default wherever the primary reaches only
`quorum - 1` others.

## 4. Added after the reproduction

- **Outages of about 2 s or more are dominated by the backoff, with or without this defect.** `backoff()` adds a random
  delay of up to 2^attempts ticks, and nothing resets it when the backup connects again. With a measured round-trip time
  (1 tick) the retries come fast, so an outage of 2 s reaches 8 to 9 attempts and delays of up to 5 s:
  `after=13..509 (rtt=1 ... attempts=9)`. With the default it reaches only 3 to 4 attempts. The `restart` test cannot
  separate the two effects: slow trials also occur in its control (2/25) and with the fix (14/45).
- **With the fix, one outlier can set the round-trip time.** The first pong after a restart includes the time that the backup
  needed to start (up to `rtt=159` ticks). Later pings, one per second, correct it.
- **Load runs react to pauses of the host.** In `logs/load_3.json` stalls of about 450 and 900 ms without any resend hit all
  nine separate clusters at the same instants (12:10.4, 12:16.9, 12:18.4, 12:20.0 local time). The stock and the fixed
  binary were therefore compared side by side (`logs/load_paired_a.txt`, `logs/load_paired_b.txt`).
- The stock binary is byte-identical to a build of the unmodified commit (sha256 `76cd1413...`). The fixed binary
  (`bin/tigerbeetle-fixed`, sha256 `bc75e96c...`) differs only by `fix.diff`.

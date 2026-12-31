# Investigation: `uniform_partition` can leave every node on the same side

Status: DROPPED (code-review × known, cite: https://github.com/tigerbeetle/tigerbeetle/pull/3938)

- Source: Code Review (no counterexample, no model-checking run)
- Novelty: KNOWN (cite: https://github.com/tigerbeetle/tigerbeetle/pull/3938; fix-status: unfixed)
- Location: src/testing/packet_simulator.zig:335
- Source revision: aea893f0298328321d57015d84717082358c2d2d, which was also upstream `main` when checked on 2026-12-24
- Nothing was built or executed. Everything under "Code audit" comes from reading the source.

## Step 1: Code audit

### Cited code

`src/testing/packet_simulator.zig:307-336`

- Line 307, doc comment: `/// Partitions the network. Guaranteed to isolate at least one replica.`
- Lines 323-331: every node draws a side with `self.prng.boolean()`. `only_same` stays true when all draws are equal.
- Lines 333-336, the fallback:

```zig
if (only_same) {
    const n = self.prng.index(partition);
    partition[n] = true;
}
```

If every draw was `false`, one node moves to side `true` and is isolated. If every draw was `true`, the assignment changes nothing.

### Effect of an all-`true` partition

- Lines 345-346 still set `auto_partition_active = true` and start the `partition_stability` countdown.
- Lines 354-361 enable a link when `partition[from] == partition[to]`. That holds for every pair of nodes, so every link gets `LinkFilter.initFull()`. This is the same for symmetric and asymmetric partitions.
- Line 404 still logs `partitioned network: partition={any}`.
- No new partition can start until this one is resolved (lines 390-406).

The simulator reports a partition while the network is fully connected.

### Call chain

1. `src/vopr.zig:462` sets `.partition_mode = prng.enum_uniform(PartitionMode)`, so `uniform_partition` is one of four equally likely modes.
2. `src/testing/cluster.zig:557` calls `cluster.network.tick()`.
3. `src/testing/cluster/network.zig:129` calls `network.packet_simulator.tick()`.
4. `src/testing/packet_simulator.zig:402-403` calls `auto_partition_network()` when `node_count > 1 and should_partition()`.

### Reachability

Reachable in normal VOPR runs. With `n` nodes, the all-`true` draw has probability 1/2^n per partition event in this mode. `n` is `replica_count + standby_count` (`src/vopr.zig:384-386`), with `replicas_max = 6` and `standbys_max = 6` (`src/constants.zig:24,26`), so `n` ranges from 2 to 12 where partitions can happen. For example, 1/8 with 3 nodes and 1/4096 with 12.

### Safeguards

None found. No assertion or in-tree test checks that both sides are non-empty after the fallback. `auto_partition` is read only inside `packet_simulator.zig`.

### Scope of the consequence

Test code only. The simulated fault is not injected, so the run exercises less than it reports. No production code path is involved.

### Trigger scenario

1. A VOPR run selects `partition_mode = .uniform_partition` with at least two nodes.
2. `should_partition()` fires.
3. Every node draws `true`.
4. The fallback sets an already-`true` entry to `true`.

## Step 2: Developer knowledge

### Direct report: PR #3938

- URL: https://github.com/tigerbeetle/tigerbeetle/pull/3938
- Title: "vopr: fix isolating one replica in `uniform_partition`"
- Author rmehri01, opened 2026-09-23. State when checked on 2026-12-24: open, not a draft, not merged, no comments or reviews.
- Body, verbatim:

> Previously if all partition values were the same, i.e. all true or all false, one random value would be set to true regardless of what the partition value was. This means that all nodes can end up in the same partition even though I think the intention was to prevent this from happening.

- The author gives an example seed and output (the author's run, not repeated here):

```console
$ ./zig/zig build vopr -- 6561782382078866302
...
partition: { true, true, true, true, true, true, true, true, true, true }
```

- The whole diff, in the same branch of the same function:

```diff
-                        partition[n] = true;
+                        partition[n] = !partition[0];
```

### Fix status

Unfixed. Upstream `main` still has `partition[n] = true;` at line 335.

### History

- df55f6797 (2021-09-16, PR #43) introduced the mode, the fallback and the "Guaranteed to isolate at least one replica" comment together.
- c9c5b76ca and bcf26eefc renamed the array. 9b3828a06 switched to `node_count`. 53ffb6af5 swapped the PRNG. None changed the logic of the fallback.
- No commit message or nearby comment accepts an all-same partition as intended.

### Other upstream results checked

- PR #577 "vopr: fix partitioning logic" (merged): client and replica ordering in the network. Different defect.
- PR #48 "VOPR: Correct partitioning oversights" (merged): adds a `replica_count > 1` guard and prints options. Different defect.
- PR #43 (merged): introduces the code. No discussion of this case.

### Search coverage and limits

GitHub issue and PR search in tigerbeetle/tigerbeetle, any state, for: `uniform_partition`, `auto_partition_network`, `packet_simulator partition`, `"packet simulator" partition`, `isolate replica partition vopr`, `PartitionMode`, `all nodes same partition`, `only_same`, `partition in:title`, `vopr partition no nodes isolated`, `simulator partition has no effect`, `packet_simulator in:title`.

The broad queries also returned many issues titled only with a seed ("Crash: ...", "Correctness: ..."). Those were judged by title and not opened. Only the first 15 results of each broad query were listed. This does not affect the result, because #3938 alone establishes `KNOWN`.

## Step 3: Known status

| Part of the finding | Covered by PR #3938 |
|---|---|
| Trigger: every node draws side `true` | Yes, "all true" and the example output |
| Root cause: the fallback always writes `true` | Yes, "set to true regardless of what the partition value was" |
| Consequence: no node is isolated | Yes, "all nodes can end up in the same partition" |
| Violated intent | Yes, "the intention was to prevent this from happening" |

Nothing in the finding goes beyond the report, so it is `KNOWN` and not `PARTIALLY KNOWN`. The finding is code-review-sourced, so the pre-filter drops it before Phase 2. No `repro/` test was written, as the skill requires for this case.

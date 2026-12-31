# CR-D-59 investigation record

Source audited: `aea893f0298328321d57015d84717082358c2d2d` (0.18.2-2, equal to upstream `main` on 2026-12-24). Zig 0.16.0.

## Step 1: code audit

### `PipelineCache.empty()`, `src/vsr/replica.zig:12447`

```zig
fn empty(pipeline: *const PipelineCache) bool {
    for (pipeline.prepares[pipeline.capacity..]) |*entry| assert(entry.* == null);

    for (pipeline.prepares[0..pipeline.capacity]) |*entry| {
        if (entry) |_| return true;
    }
    return false;
}
```

- `entry` is a pointer to an optional (`*const ?*Message.Prepare`), and `if (entry) |_|` needs an optional.
  The body therefore does not type-check. The finding says it "returns true when it finds an entry"; it
  cannot return anything, because no caller of it can be compiled.
- The `true`/`false` are also swapped relative to the name. That would only matter after the type error is repaired.
- `PipelineCache` is a file-private `const` and `empty` is not `pub`: only `replica.zig` can call it.
- Consumers of `PipelineCache` in `replica.zig`: lines 477, 1348, 1497 (deinit), 2138, 2519, 4663, 7583, 8119, 8148,
  8266, 9947, 10047, 10281, 11245. None calls `empty()`.

### `ReplicaReformat.done()`, `src/vsr/replica_reformat.zig:76`

- Returns `reformat.result`; the struct has no `result` field (fields are at lines 47-53).
- `ReplicaReformatType` is exported from `vsr.zig:54`, so external Zig code could name `done()`.
- Real consumers: `src/tigerbeetle/main.zig:639-658` (`tigerbeetle recover`) and
  `src/testing/cluster.zig:603-616, 839-871` (simulated cluster). Both use `start`, `pending`, `format`, `deinit`.

### Reachability

No call site for either function in the tree. No `refAllDecls` covers these types (the uses are `RingBufferType`,
`Table.Builder`, `ForestTableIteratorType`, C client `Context`). Zig does not analyze an unreferenced function body,
which is why the tree builds. No trigger scenario can be constructed: any caller fails to compile.

## Step 2: developer knowledge

- `empty()` was added by `bd9465fb5` (2023-01-11, "VSR: Decouple prepare/request pipeline queues") already with
  `if (entry) |_| return true;` over `|*entry|`, and without a caller. `c0b8f7ac44` (PR #1898) added the capacity
  assertion. `git log --all -G'(cache|pipeline)\.empty\('` finds no commit that ever called it.
- `done()` was live until `bffe34e71` (2026-05-07, PR #3701, "reformat: fix re-entrancy bug"). That commit replaced
  the `result` field with `safe_view`, moved both callers to `pending()`/`format()`, and left `done()` and the
  `Result` union behind. No review remark about it.
- The project had an unused-declaration check (`tidy_dead_declarations`, added by `d1938e631`, removed from this
  repository with `src/tidy.zig` in `2f45ef6d4`). It documents itself as "a one-side heuristic: there might be false
  negatives". It counted identifier names per file and skipped `pub`: `empty` occurs many times in `replica.zig`, and
  `done` is `pub`, so it could flag neither.
- Precedent for how maintainers treat this: PR #3217 deleted a different unused function, `KWayMerge.empty()`, as
  "unused and prone to misuse". In issue #3968 a maintainer says style deviations get fixed "gradually as that code
  gets worked on".
- No test asserts anything about either function.

## Step 3: known status

Searched upstream issues, PRs and commit messages (any state) for: PipelineCache, "PipelineCache empty",
ReplicaReformat, "ReplicaReformat done", replica_reformat, "reformat done()", reformat.result, "unused function",
"dead code", "unused code", "remove unused"; read bodies, comments and review comments of
#1898 #2332 #2569 #2571 #2996 #3040 #3147 #3217 #3375 #3701 #3968; listed open issues (82) and open PRs (19), and
read the diffs of the two open PRs touching `replica.zig` (#3850, #3873). Nothing reports either function.
Limits: review comments were read only for the PRs listed, not for every PR, and no PR was found for `bd9465fb5`,
so any review of the original `empty()` was not seen.

Novelty: NEW. #3217 is a same-shape precedent at a different site, not a report of this.

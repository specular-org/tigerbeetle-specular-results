# Investigation: `aof merge` aborts after 1,024 entries

Source revision: `aea893f0298328321d57015d84717082358c2d2d` (upstream `main` on 2026-12-24, one
merge after release 0.18.2). Evidence only; the verdict is in the final report.

## 1. Code audit

### Cited code

- `src/aof.zig:133-135`: the writer counts "calls to write() without checkpoint() to ensure we
  don't ever buffer more than the WAL can hold". The counter starts at 0 (`src/aof.zig:144`).
- `src/aof.zig:172-189` (`write`): `assert(self.state.writing.unflushed <
  constants.journal_slot_count)` on line 174, `unflushed += 1` on line 188.
- `src/config.zig:158`: `journal_slot_count = 1024` in the default configuration. Writes 1 to 1,024
  see a counter of 0 to 1,023 and pass. Write 1,025 sees 1,024 and fails.
- `src/aof.zig:652`: `merge` creates its own writer for the output file.
- `src/aof.zig:741-776`: the loop calls `output_aof.write` once per distinct entry (line 770) and
  nothing else on that writer until `close` on line 778.

### Every place that resets the counter

| Reset | Caller | Reached from `merge`? |
|---|---|---|
| `checkpoint` / `on_fsync` (`src/aof.zig:197-229`) | `src/vsr/replica.zig:5061`, at a checkpoint | No |
| `sync` (`src/aof.zig:191-195`) | `src/vsr/replica.zig:10556`, at state sync | No |
| `reset` (`src/aof.zig:324-326`) | `src/testing/cluster.zig:711`, simulated restart | No |

### Call chain

`aof merge -- <paths>` -> `main` (`src/aof.zig:1196-1203`) -> `AOF.merge` (`src/aof.zig:609`) ->
`AOF.write` (`src/aof.zig:770` -> `172`). No option changes the limit or skips the assertion. The
build offers only Debug (the default for `zig build aof`) and ReleaseSafe (`build.zig:89`), and the
assertion is active in both.

### Why users need `merge`

- A restarted replica replays the operations after its last checkpoint and appends them to its log
  again. `aof_blocking_open` opens the file without truncating it and seeks to the end
  (`src/stdx/io/common.zig:266-283`).
- `aof recover` validates the hash chain and stops with `AOFChecksumChainMismatch` where the log
  backtracks (`src/aof.zig:551-555`, called from line 402).
- `aof --help` (`src/aof.zig:1104-1121`): the log given to `recover` "must have a consistent hash
  chain, which can be ensured using the `merge` subcommand", and `merge` must be run "with at least
  half of the replicas' AOFs, otherwise entries might be lost".

### Safeguards looked for

None found. Nothing splits the output, resets the counter or catches the panic. The abort leaves a
`prepared.aof` with exactly 1,024 entries.

A log whose chain is unbroken (its replica was never restarted) can still be given to `aof recover`
directly. The CI test does that.

### Trigger scenario

1. Run a replica with `--experimental --aof-file=x.aof` and restart it at least once.
2. Let the log grow past 1,024 distinct operations.
3. Run `aof merge -- x.aof` to prepare the log for `aof recover`.

For a cluster no restart is needed: merging the logs of the replicas is enough.

## 2. Developer knowledge

### History

- `57f7eceaa` "aof: improve efficiency" (2024-12-30, PR #2615, first release 0.16.21) added the
  counter, the assertion and the checkpoint reset. The same commit edited the `write` call in the
  merge loop but added no reset there. Before it, `write` had no limit. Neither the PR text nor its
  review comments mention `merge`.
- `c805120f3` and `c8a96544f` (2025-05-09, PR #2959 "AOF: Fix `unflushed` assertion", release
  0.16.40): the same assertion failed in a replica after state sync. The fix added `sync()` and
  calls it from the replica. `merge` is not mentioned.
- `f3bf531aa` "Aof: turn assert into warning" (2025-05-07) exists only on the upstream branch
  `cb22/custom`. Its warning reads "unflushed: {}, journal_slot_count: {} - only expected during
  state sync". It was not merged.
- `4f12e3582`, `500390736`, `5079b6464` (2026-11-26 to 2026-12-01, release 0.18.1 "Fix AOF merge of
  corrupted file"): fix a different defect in how `merge` skips damaged entries. This shows that
  the command is maintained. The new test helper asserts `checksums.len <=
  constants.journal_slot_count` (`src/aof.zig:836`), so it stays under the limit.

All 72 release tags that contain `57f7eceaa` (0.16.21 to 0.18.2) have the assertion and a merge loop
without a reset. This was checked by script on each tag's `src/aof.zig`.

### Stated purpose of `merge`

In PR #355 (2022-12-15) a reviewer asked: "does AOF recovery handle duplicate/backtracking entries
ok? e.g. `A, B, C, D, B, C, D`". The author answered (2023-04-05): "I've now handled backtracking /
duplicate entries and potentially incomplete or corrupted files with a new subcommand - `aof
prepare`". It was renamed `merge` in `e2487cef8`. Nothing found says that a size limit is intended.

### Tests

- `src/aof.zig:1072`: `test "aof merge" {}` has been empty since the command was added.
- `.github/ci/test_aof.sh` runs `aof debug` and `aof recover`, never `aof merge`. Its log has about
  50 batches (400,000 transfers in full batches, line 40).

## 3. Prior reports

Searched on 2026-12-24, in `tigerbeetle/tigerbeetle` unless noted:

- Issues and pull requests in every state, for: `aof merge` (plain and quoted), `aof` in titles,
  `aof unflushed`, `aof assertion`, `aof panic`, `aof journal_slot_count`, `aof recover`,
  `"prepared.aof"`, `"merged.aof"`, `"append only file"`, `aof disaster recovery`.
- All issues opened since 2026-09-01, open pull requests that mention AOF, discussions, security
  advisories, commit messages, and `aof merge` across the organization.
- The local history of `src/aof.zig` on all remote branches, and the changelog.

Results:

- No report of `aof merge` aborting, and no fix. `src/aof.zig` on upstream `main` is identical to
  the tested revision.
- PR #2959 covers the same assertion on another path (state sync in a replica). Fixed there.
- Issue #2844 "AOF recovery with larger file breaks the cluster" (closed 2025-04-01) reports
  `panic: reached unreachable code` during `aof recover` over a network, on 0.16.13. That release
  has no such counter (0 matches for `unflushed` in its `src/aof.zig`), so it is a different
  problem.

Limit of the search: the newest merged pull request found on GitHub was opened on 2026-11-12. Later
changes were merged as plain commits, so their review discussion is not visible there.

Novelty: PARTIALLY KNOWN. The assertion failing because a code path never resets the counter was
reported and fixed for state sync. Its effect on `aof merge` is not reported or fixed.

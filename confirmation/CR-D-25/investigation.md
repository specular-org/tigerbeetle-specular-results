# CR-D-25: evidence record

Finding: a block request beyond the local storage limit panics the replica that receives it.
Source: code review (no counterexample). All `file:line` references are to the shared checkout at
`aea893f0298328321d57015d84717082358c2d2d` (`0.18.2-2-gaea893f02`).

The binary under test is the official 0.18.2 release. `git diff 0.18.2..HEAD` touches only
`src/lsm/manifest_level.zig`, so all cited code is identical in both.

## 1. Code audit

### Cited code

| Where | What it does |
|---|---|
| `src/vsr/replica.zig:3324-3409` | `on_get_blocks` serves a peer's block requests. It skips messages from itself, standbys, a grid that is being cancelled, duplicate reads and requests beyond its read slots. It never looks at `request.block_address` before calling `grid.read_block` (3401-3407). |
| `src/vsr/grid.zig:1216-1222` | `read_block`, case `.from_local_storage`: `maybe(grid.free_set.is_free(address));`. The comment says that a free block may be read. |
| `src/stdx/stdx.zig:400-402` | `maybe(ok)` is `assert(ok or !ok)`. It never fails itself, but its argument is evaluated. |
| `src/vsr/free_set.zig:466-477` | `is_free` returns `!blocks_acquired.isSet(address - 1)` once the free set is open, `false` before. |
| `src/vsr/free_set.zig:119,690-693` | The bit set gets `block_count_max(grid_size_limit)` bits: the local `--limit-storage`, rounded up to whole shards of 4096 blocks. |
| `zig/lib/std/bit_set.zig:823` (from the backtrace) | `isSet` asserts `index < bit_length`. Release builds are ReleaseSafe, so this is a panic. |

With `--limit-storage=3GiB` the grid limit is 3967 blocks and the bit set has 4096 bits. Every address
above 4096 fails the assertion.

### Call chain

`src/tigerbeetle/main.zig:591-593` (main loop) -> message bus -> `Replica.on_messages` ->
`on_message` (dispatch at `src/vsr/replica.zig:1815`) -> `on_get_blocks` (3324) -> `Grid.read_block`
(3401) -> `FreeSet.is_free` (`src/vsr/grid.zig:1221`) -> `isSet` (`src/vsr/free_set.zig:469`).

### Reachability

- The sender picks the destination at random among all other replicas
  (`src/vsr/repair_budget.zig:341-358`, `next_destination`). It knows neither the limit nor the
  progress of that replica.
- The header check of the message covers sizes and reserved fields, not addresses
  (`src/vsr/message_header.zig:1547-1557`).
- `--limit-storage` is a per-replica option of `tigerbeetle start`. It is experimental and requires
  `--experimental` (`src/tigerbeetle/cli.zig:72-76`). The default is 16 TiB (`src/config.zig:98`).
- Block addresses are assigned deterministically (`docs/ARCHITECTURE.md:300`,
  `docs/internals/data_file.md:26`), so a replica that has committed as much as its peers has the same blocks. An address beyond its limit can only belong to state that it has not reached
  yet. The victim is therefore a replica with a smaller limit that is behind.

### Safeguards found, and whether they help

| Safeguard | Helps? |
|---|---|
| Limit check while reserving blocks (`src/vsr/grid.zig:677-689`, exit code 5) | No. It concerns the replica's own writes, and comes later. |
| Limit check when opening or syncing (`src/vsr/superblock.zig:1383-1395`, exit code 4) | No. It concerns the replica's own checkpoint. |
| Reads past the end of the file return zeros (`src/storage.zig:354-367`) and then fail the checksum, after which `on_get_blocks_read_block` ignores the request (`src/vsr/replica.zig:3424-3434`) | This is the intended protection. It works in the `equal-limit` control, but the assertion comes before the read. |
| `is_free` returns `false` while the free set is not open | Only for a short time during startup. |

### Trigger scenario

See section 4, scenario `bug`.

## 2. Developer knowledge

- **PR #1207, commit `6bbf85d2a` (2023-09-28)**, "Storage: Allow reads beyond the data file boundary":
  "Previously, reading beyond the end of the data file triggered a panic. [...] Another replica requested
  a block, but we are lagging far behind them, and the block address in question is beyond the end of our
  data file. Instead, just return the bytes (as many as we found, possibly none) to the caller. The caller
  will test the checksum and decide what to do from there." The comment is still at
  `src/storage.zig:361-362`. A lagging replica is meant to survive such a request.
- **Commit `c1911377c` (2023-04-28)** replaced `assert(!is_free(address))` by `maybe(is_free(address))` on
  this path: "Originally I was going to disallow this by checking `FreeSet.is_free`. But that isn't
  sufficient [...] May as well read anyway". The value is documentation only. `4ec9ad2f1` (2023-11-29)
  only renamed the expression. When #1207 was merged, the check was already in front of the read.
- **Commit `f7f5f6d8b`, PR #351 (2022-12)** sized the free set by the limit instead of the maximum.
- **PR #2333 (2024-09)**, "crash cleanly if the data file is too large": "fatal-error cleanly", and about an
  assertion in the related case: "That'll assert [...] currently which is not ideal."
- **PR #3090 (2025-07)** repaired lowering `--limit-storage`, because it "can be increased but not
  decreased".
- `src/config.zig:82-86`, on the configuration that holds the default limit: "Replica configs need not equal
  each other. [...] Replica configs can change between restarts."
- `src/vsr/free_set.zig:731-732`: the encoding must be "the same regardless of the runtime-configurable
  capacity of the bit set (driven by --limit-storage)".
- `src/vsr.zig:715-724`: `fatal` is for environmental errors where stopping is intended, `assert` and `panic`
  are for bugs.
- **Docs**: no page mentions `--limit-storage` (`src/tigerbeetle/cli.zig:344-345` has a TODO to document it).
  Nothing requires equal limits. Where a flag must match on all replicas, the help says so
  (`--addresses` at 401, `--development` at 421-422).
- **Tests**: the simulator gives every replica the same limit (`src/testing/cluster.zig:725`; line 724: "TODO
  Test restarting with a higher storage limit."). No test covers a request beyond the free set.

## 3. Known-status: PARTIALLY KNOWN, not dropped

Known (PR #1207, merged): a lagging replica panicked when a peer requested a block beyond the end of its data
file, in the storage read. That path is fixed, and the `equal-limit` control shows that the fix works.

New: the same request still panics the replica in the free set check that runs before that read, if the
address exceeds the capacity given by a smaller `--limit-storage`.

It is not `KNOWN`: the scenario of #1207 does not trigger this panic, the failing check is a different one,
and no report or fix covers it.

Search, all on 2026-12-24:
- 23 searches with `gh search issues --include-prs` (`search/issues_*.txt`).
- All 686 issues and 3298 pull requests, titles and descriptions, filtered by seven patterns
  (`search/regex_recheck.txt`). PR #1207 served as positive control. 23 records matched; none reports this.
- Threads read: #3090, #3116, #2333, #340, #339, #1162, #3205, #3860, #1207, #351, #1465, #1120, #3633.
- Issues updated since 2026-12-22. #3987 (open) has the same panic text, but it concerns unaligned partial
  reads in `src/storage.zig:237`.
- `git log` and `git blame` of the cited lines, commits since 2026-12-15, 19 open pull requests.
- Published security advisories of the repository, the GitHub advisory database and NVD: none for TigerBeetle.
  GitHub Discussions is disabled.

Limits: comments were read only in the threads listed. Slack is not searchable. The Specular registry was not
queried, because the task restricts the search to the tracker, the history and the source.

## 4. Reproduction

Script: `repro/test_bugCR-D-25_out_of_range_block_request.py`. It uses only the public command line of the
official binaries and process restarts. Digests of the downloads: release
`96b2ae5a306d6df8972b8c28b701d5384573c049c30d2e6d77641b8e33634aca`, debug build
`40fa5204e41ee247e2ecb94cd9d696e81a14b15e75c767fd7a8d1186dd8a0987`; both match the release page.

### Every measured batch

Level 0, public command line only, both replicas return at the same moment (scenario `bug`):

| Batch | What was special | Panics |
|---|---|---|
| `logs/run1.out` | Invalid: ports were taken. Not a measurement. | - |
| `logs/run2.out` | Replica 0 was itself more than one log length behind. It stopped with the documented error (exit 4) before it was asked. | 0/3 |
| `logs/run3.out` | Replica 5 was less than one log length behind. It repaired from the log and asked for no blocks. | 0/3 |
| `logs/run4.out` | Final history | 3/3 |
| `logs/run8a.out` | Same, with `--log-debug` | 2/2 |
| `logs/final-a.out` | Same | 3/3 |
| `logs/final-d.out` | Same, with `--log-debug` | 1/1 |
| `logs/final.out` | Same | 3/3 |
| `logs/default.out` | Final script, default command | 1/1 |

Final history in total: 13/13, each 2.6 to 3.2 s after replica 0 was started.

Level 1, with help in the order or speed of the restarts:

| Batch | What was special | Panics |
|---|---|---|
| `explore/x1` | First try, replica 5 one second earlier, 11 GiB of data | 1/1 |
| `explore/dbg.out` | Replica 5 one second earlier, `--log-debug` | 1/1 |
| `explore/trace.out` | Replica 0 ran the slower debug build. Documented error (exit 4). | 0/1 |
| `logs/run5.out`, `logs/others.out` | `backtrace`: debug build under gdb | 2/2 |
| `logs/run8b.out`, `logs/final-e.out`, `logs/others.out` | `production`: no `--development`, Direct IO, hard disk | 4/4 |
| `logs/run6b.out`, `logs/run7.out`, `logs/final-b.out`, `logs/final-c.out`, `logs/others.out` | `quorum`: replica 0 is restarted whenever it exits | 9/9 |

Levels 2 and 3 were not needed.

### It is the claimed defect

Backtrace from `logs/others.out` (paths shortened):

    #7  debug.assert (ok=false) at zig/lib/std/debug.zig:420
    #8  bit_set.DynamicBitSetUnmanaged.isSet (self=..., index=6920) at zig/lib/std/bit_set.zig:823
    #9  vsr.free_set.FreeSet.is_free (set=..., address=6921) at src/vsr/free_set.zig:469
    #10 vsr.grid.GridType(...).read_block (..., address=6921, ...)
    #11 vsr.replica.ReplicaType(...).on_get_blocks (...)
    #12 vsr.replica.ReplicaType(...).on_message (...)

In all debug logs of the release build, the first request beyond address 4096 is the last thing that replica 0
logs: addresses 5068 and 6037 (`run8a`), 6575 (`final-d`), 6199 (`explore/dbg`). In the last one it had
handled five requests up to address 1443 before.

### Controls

| Control | Result | Shows |
|---|---|---|
| `no-peer`: replica 5 stays offline | 0/11 panics. 10 runs stopped with the documented error, "restart the replica increasing '--limit-storage'"; with the final history this took 16 to 21 s (exit code 5). In `run5` the replica was only watched for 12 s and was still up. | Without the request, the replica lives longer and stops with a clear error. |
| `equal-limit`: replica 0 has the default limit | 0/10 panics. In the five runs with a debug log it was asked for 74 blocks beyond address 4096 (6 to 28 per run) and ignored all of them. | A request for a block beyond the data file is harmless by itself. |
| `in-range`: same 3GiB limit, less data | 0/4 panics in the runs that count (`logs/in-range.out`, `logs/default.out`). It was asked for 16 to 26 blocks per run, all at or below address 4096. | The smaller limit is harmless by itself. |

Eight more `in-range` runs prove nothing and are not counted. In four of them (`final-d`, `final`) the debug log shows
that replica 0 was not asked for any block, because the smaller sync was over before replica 5 was connected to it.
The other four (`run5`, `final-a`) have no debug log. The script now brings replica 0 up first in this scenario, counts
the requests, and calls a run without them inconclusive.

Expected behavior, from `logs/final/equal-limit-0/r0-back.log`:

    on_get_blocks: reading block (replica=5 address=6645 checksum=a8ac67eb0279084abadaf48d4e475d8a)
    on_get_blocks: error: invalid_checksum: (destination=5 address=6645 checksum=a8ac67eb0279084abadaf48d4e475d8a)

### Effect on the cluster when the vote of the replica is needed

Scenario `quorum`: replica 5 is syncing, the primary and one more replica are lost. Replica 0 is the 4th of 6
replicas, and 4 are needed to elect a primary (`docs/operating/cluster.md:19`).

A backup that has just started votes after 3 x 2 s = 6 s without a heartbeat: `commit_fault` starts with an
interval of 2 s (`src/vsr/replica.zig:1377-1384`, reset at 10092), and turns red after three intervals
(`src/vsr/fault_detector.zig:86-100`), upon which the backup sends `exit_view` (`src/vsr/replica.zig:1618-1627`).

Seconds after the primary was lost (`logs/final-c.out`, `logs/others.out`):

| | New primary active | Replica 5 finished syncing | Client served | Panics |
|---|---|---|---|---|
| 3GiB limit | 17.3, 18.8, 18.6, 16.6 | 13.5, 14.0, 12.5, 12.9 | 22.7, 19.4, not within 30, 21.6 | 3, 4, 4, 3 |
| Control, default limit | 7.5, 7.5, 7.5, 7.5 | 13.7, 13.6, 14.3, 12.8 | 7.8, 12.5, 9.0, 12.3 | 0 |

In all 7 runs with full logs (`final-b`, `final-c`, `others`), each start that ended in the panic had been up for
0.8 to 2.1 s, too short to vote. The last start had the same 3GiB limit, was not hit, and completed the quorum
6.004 to 6.010 s after it was up. In the 7 control runs this took 6.0 s as well. So it is the panic that keeps
the replica from voting.

What this does not show:
- The time until the client is served is not caused by the panic alone. Once there is a new primary, replica 0
  state syncs and stops at its own limit (exit code 4), as documented, and stays down.
- In 2 of these 7 runs the client was not served within 30 s although a new primary was active. The reason was
  not investigated.
- `run6b` showed an outage too, but there the cause was a slow disk of replica 5. It is not used as evidence.
- `final-b` flagged one control run as delayed. That was an error in the script, which read the time from the log
  of replica 5 only. The logs of replicas 0, 2 and 3 show the election before the end of the sync.
- Replica 5 ran the official debug build, so that its sync outlasted the 6 s despite the small amount of data.

## 5. Assessment

- Reachable through the public command line, without any fault injection: 13/13.
- Consequence: the replica process aborts. Nothing in TigerBeetle brings it back, and a restart by a supervisor
  leads to the same panic as long as the peer is syncing. The data file is not damaged; later starts opened it.
- Not masked: the replica's own limit check stops it too, but later and with an error that names the option.
- Limited in scope: it needs an experimental option, different limits, and a replica that is behind. Raising the
  limit on the replica avoids it.

Not tested: a build of HEAD, a fix, and requests for other reasons than state sync (for example, repair of a
corrupted block), which use the same message and handler.

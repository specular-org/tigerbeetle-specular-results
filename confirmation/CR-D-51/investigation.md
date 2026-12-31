# CR-D-51 — investigation (Phase 1 evidence, then the Phase 2 record)

Source: `aea893f0298328321d57015d84717082358c2d2d` (equal to upstream `main` on 2026-12-24).

## 1. Code audit

- `src/vsr/superblock.zig:1183-1206` `write_header_callback`: for `caller == .open` it calls `repair(context)` and
  returns (1193-1197). Every other caller ends with `read_working(context, .verify)` (1199-1201).
- `src/vsr/superblock.zig:1423-1437` `repair`: writes the next copy, or calls `release(context)` when none is left.
  It never calls `read_working`.
- `src/vsr/superblock.zig:1397-1409` `read_header_callback`: `context.repairs` is only set at 1405, after the single
  `.open` read. The branch at 1398-1401 ("We just verified that the repair completed", `threshold == .verify`) needs a
  second read, which nothing issues. It is dead code.
- `src/vsr/superblock_quorums.zig:47-77`: write quorum 3/4 (`verify`), read quorum 2/4 (`open`). "The write quorum plus the
  read quorum must be exactly copies + 1", so that they intersect. A repair that is lost leaves 2/4, which breaks this.
- `src/vsr/superblock_quorums.zig:141-175`: if the newer superblock has 1 valid copy and its direct parent has 2, the parent
  wins without an error, because that looks the same as a crash after the first of four writes.

Call chain: `tigerbeetle start` -> `Replica.open` (`src/vsr/replica.zig:650`) -> `superblock.open` (`:684`) -> `read_working(.open)` ->
`repair` -> `write_header` -> `write_header_callback` -> `repair` -> `release` -> `superblock_open_callback` (`:931`).

### What happens after open (who can be harmed)

- Solo replica: `replica.zig:872-881` always writes a new superblock before it serves requests. That write is verified, so a
  lost repair is noticed (panic). MASKED for replica_count=1.
- Backup with `log_view == view`: `replica.zig:892` -> `transition_to_normal_from_recovering_status` (`:10002`). No superblock write.
  It prepares and acknowledges on an unverified superblock until the next view change or checkpoint.
- Primary of its view: `replica.zig:889-890` starts a view change, which writes (and verifies) a superblock.
- One damaged copy: 3/4 copies remain, which also satisfies the verify threshold. No consequence.

### Consequence of losing the newest superblock

- `journal.zig:1299-1333` `recover_slots` drops prepares whose view is newer than the durable `log_view`. The comment says this
  happens when the crash came "before the view_durable_update() finished", i.e. before anything was acknowledged.
  `replica.zig:800-810` relies on the same thing ("safe because we never prepared any ops in the view we joined").
- `superblock.zig:1009-1013` (doc of `view_change`): the replica "cannot advertise either value until it is certain they will never
  backtrack".

## 2. Developer knowledge

- `03c81e571` (2022-10-03) added the repair: `write callback -> repair -> release`, without a read-back.
- `47da4f0e0` (2022-10-09) added the dead branch. Its message: "because `open()` can write, it uses both quorum sizes depending on
  the situation". So the read-back was intended. All later revisions of `repair()` (checked every one with `git log -L`) end in
  `release`; it was never wired up, and never removed on purpose.
- `superblock_quorums.zig:299-302`: the repair ORDER guards "primarily against torn header writes"; a misdirected write
  that derails repair is called "far more expensive and complex" to prevent. This is about a repair write that lands on a
  good copy, not about a repair write that is lost, and not about reading back.
- `docs/operating/recovering.md`: a replica that is "unaware of the promises it made ... could cause the cluster to lose committed
  data". Same class of consequence.
- `docs/concepts/safety.md` "Storage Fault Tolerance": "TigerBeetle assumes that its disk _will_ fail"; lists corruption and misdirected
  IO. `superblock.zig:689` and `superblock_quorums.zig:144` name lost writes.
- Tests: no test covers a superblock write that is lost. `src/testing/storage.zig:1169-1178` (`.superblock => null`) turns off read, write and
  misdirect faults for the superblock in the VOPR and in `superblock_fuzz.zig` (whose `faulty_superblock = true` has no
  effect). `superblock_quorums_fuzz.zig` checks only the repair order.

## 3. Known status: NEW

Searched the upstream tracker (issues and PRs, every state) for: superblock repair / repair verify / quorum lost / lost write /
misdirected / copy corrupt / quorum / redundancy / dead code / failed verification after writing / parent superseded / forked /
repair copies startup. Read the hits that concern the superblock, and the review comments of #78, #224 (which contains the two
commits above) and #426. Also searched commit messages, code comments, docs and the changelog. Nothing reports a repair
that is not read back, or its consequence. Limit: GitHub search only; the project's chat is not searchable from here.
No earlier run is configured (`persistent-findings-context.json`: `previous: null`, no inherited records).

## 4. Reproduction record

Test: `repro/test_bugCR-D-51_unverified_superblock_repair.py`. It drives the unmodified ReleaseSafe binary `/mnt/run/tigerbeetle/tigerbeetle`
(`version --verbose`: `process.git_commit="aea893f0298328321d57015d84717082358c2d2d"`). A build of the untouched commit in this
finding's own directory (`bin/tigerbeetle-unpatched`) is byte-identical to it (SHA-256 starts with 76cd14134f580702).

Cells: trials in which the acknowledged transfer was lost.

| Batch (log), original code | public-api L0 | crash-timing L1 | lost-repair L2 | lost-update-repair L2 | one-lost-repair (control) | no-bad-sector (control) | solo (control) |
|---|---|---|---|---|---|---|---|
| `run-original-all.log` | 0/3 | 0/3 | 3/3 | 3/3 | - | 0/3 | 0/3 |
| `run-original-batch2.log` | - | 0/7 | 7/7 | 7/7 | - | - | - |
| `run-original-final.log` | 0/3 | 0/3 | 3/3 | 3/3 | - | 0/3 | 0/3 |
| `run-original-final2.log` (final script) | 0/3 | 0/3 | 3/3 | 3/3 | 0/3 | 0/3 | 0/3 |
| `run-unpatched-intree.log` (final script) | 0/3 | 0/3 | 3/3 | 3/3 | 0/3 | 0/2, 1 inconclusive | 0/3 |
| `run-unpatched-intree2.log` (final script) | 0/3 | 0/3 | 3/3 | 3/3 | 0/3 | 0/3 | 0/3 |
| **Total** | **0/15** | **0/22** | **22/22** | **22/22** | 0/9 | 0/14, 1 inconclusive | 0/15 |

The inconclusive control trial never reached the experiment: a view change happened during the setup, before any fault, in all
three attempts ("SETUP RETRY: view changed during setup"). That batch ran together with another one (35 clusters at once). No batch
that ran alone needed a retry, so load is the likely cause.

- `one-lost-repair`: only the write to copy 3 is lost, so 3/4 copies of the newest superblock remain. It still wins after the bad
  sector (2 valid copies against 1). So both startup repairs must be lost.
- `solo`: the replica stops ("superblock quorum lost") at the verified superblock write that follows startup, before it serves.

Not counted (exploratory, before the harness was final): a first run whose disk fault never ended and which had no supervisor
(inconclusive: R0 stopped at its next, verified, superblock write); one run per scenario with a looser oracle (same outcomes as
above); one batch that was inconclusive because the test expected an empty lookup to exit with 0, while the REPL prints
"No transfers were found." and exits with 1.

## 5. Fix, tested

`readback-fix.patch` (4 added lines, 1 removed): `repair()` ends with `read_working(context, .verify)` instead of `release(context)`. The
existing branch at 1398-1401 then releases the context.

| Batch (log), with the fix | public-api | crash-timing | lost-repair | lost-update-repair | one-lost-repair | no-bad-sector | solo |
|---|---|---|---|---|---|---|---|
| `run-fixed.log` | safe 3/3 | safe 3/3 | refused 3/3 | refused 3/3 | safe 3/3 | refused 3/3 | refused 3/3 |
| `run-fixed-batch2.log` | - | safe 7/7 | refused 7/7 | refused 7/7 | - | - | - |

"refused": R0 stops at startup with "superblock quorum lost", so transfer 200 is not acknowledged. After the disk is fixed R0 starts,
the transfer is acknowledged, and it survives the rest of the timeline. (`solo` ends at the refusal.) No transfer was lost in 42 trials.

Regression checks on the patched build (`fix-regression-checks.log`): all 259 unit tests, 2240 superblock fuzzer seeds (every one ran
a startup repair) and 10 simulator seeds pass; `zig fmt --check` is clean.

Limits of the fix: it cannot notice a disk that returns the lost data from its cache on the read-back. A replica with two copies
that cannot be repaired now stops at startup, not at its next superblock write.

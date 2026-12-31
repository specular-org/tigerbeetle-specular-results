# CR-D-6: investigation record

Revision: `aea893f0298328321d57015d84717082358c2d2d` (`0.18.2-2-gaea893f02`). It equals upstream
`main` on 2026-12-24 (`tracker/up_compare.txt`: `ahead_by=0 status=identical`). The only file that
differs from the official 0.18.2 tag is `src/lsm/manifest_level.zig`, so the official 0.18.2 binary
contains the code under test.

Persistent findings lookup (`release`, `recover`, `checkpoint_id`): no record.

## 1. Code audit

### Cited code and call chain

1. `tigerbeetle recover` -> `command_reformat` (`src/tigerbeetle/main.zig:607`). It passes
   `.release = config.process.release` (`main.zig:643`), the release of the running binary.
2. `ReplicaReformat.format` (`src/vsr/replica_reformat.zig:91`) -> `replica_format.format` ->
   `SuperBlock.format` (`src/vsr/superblock.zig:769`), which stores that release in
   `release_format` (798) and in the root checkpoint (`VSRState.root`, 189, called at 848-855).
3. `checkpoint_id()` is the checksum of the whole `CheckpointState` (`superblock.zig:444-446`). The
   struct contains `release` (388). A different release gives a different root checkpoint id.
4. The rest of the cluster keeps referring to the id of its own root checkpoint:
   - prepares with op 960..1919 carry it as `checkpoint_id` (`src/vsr/replica.zig:7429-7432`);
   - checkpoint 959 has it as `parent_checkpoint_id`, checkpoint 1919 as
     `grandparent_checkpoint_id` (`superblock.zig:928-929`);
   - checkpoint 2879 and later do not refer to it.

`tigerbeetle format` with 0.18.1 and with 0.18.2 for the same replica gives superblocks whose
checkpoint differs only in `release` (checked with `tigerbeetle inspect superblock`).

### Where the recovered replica fails

- Cluster at checkpoint 959. `on_view_set_checkpoint` (`replica.zig:2851`) prefers WAL repair over
  state sync (2875-2882). The replica then asks for headers, and `repair_header` asserts
  `header.checkpoint_id == self.checkpoint_id_for_op(header.op).?` (7985). The first header above
  op 959 fails. Seen in the debug log: `repair_header: op=992 ... (gap)`, then the panic.
- Cluster at checkpoint 1919. The replica is two checkpoints behind and state syncs.
  `SuperBlock.view_change` asserts that the grandparent of the new checkpoint is the replica's own
  checkpoint (`superblock.zig:1056-1058`). This fails too. Line 1054 is the same check for the
  parent.
- Cluster at checkpoint 2879 or later. No ancestor id refers to the root. State sync works.

Both stack traces end in `command_start` (`src/tigerbeetle/main.zig:593`):
`logs/official/bug-cp1.0/start2.6.log` and `logs/official/bug-cp2.0/start2.6.log`.

### Reachability

Reachable with normal operations. Production constants: 1024 WAL slots, bars of 32 ops, pipeline 8,
so checkpoints are at ops 959, 1919, 2879 and are taken when op checkpoint+32 commits
(`src/vsr.zig:1652`, `src/constants.zig:40`).

- An upgrade needs a checkpoint, and pads the log with `upgrade` ops to reach it. An upgraded
  cluster is therefore at op 991 or later.
- The window is: first upgrade completed at checkpoint 959 or 1919, and op 2911 not committed yet.
- One op is one client request (up to 8k transfers), so a busy cluster leaves the window quickly. A
  quiet one can stay in it for a long time.

### Safeguards looked at

- `recover` runs a client, and the cluster evicts a client that is newer than the cluster. Tested
  with a 0.18.1 cluster and `recover` from 0.18.2 (`logs/run_recover_too_new.log`): the tool prints
  "your client is too new; downgrade to the same version as your cluster" and exits with
  "panic: error: client evicted: client_release_too_high". This does not help here, because the
  binary has exactly the release that the cluster runs. The message even asks for that release.
- Nothing in `recover` or `start` compares the release or the root checkpoint id with the cluster.
- State sync repairs the replica only from checkpoint 2879 on.

## 2. Developer knowledge

- PR #2996 (added `tigerbeetle recover`, merged 2025-05-30), section "Upgrades": "when you reformat
  a replica what release should you tag the new data file with?" It says the oldest release "always
  works" in the simulator, but might not be bundled in the deployed binaries of a real cluster, and
  "Ideally you would be able to tag it with the current release that is deployed to the remainder of
  the healthy cluster." That recommended choice is the one that fails here. Neither the description
  nor the review mentions the checkpoint id or a panic.
- Review of #2996 (matklad): proposes a follow-up that checks that the file is restored "into the
  latest known release". A search for `release_primary` finds no such follow-up. It would not help.
  The same comment covers a release that is too high ("we won't be able to commit noops").
- PR #1446 "VSR: Panic on checkpoint divergence": storage nondeterminism is not allowed, so a
  replica aborts when checkpoint ids disagree. The two assertions do what they are meant to do. The
  wrong input is the root checkpoint that `recover` writes.
- `superblock.zig:317`: "The content of CheckpointState is deterministic for the corresponding
  checkpoint." The new data file violates this for op 0.
- `docs/operating/recovering.md`: gives the command, says to run `tigerbeetle start` "as normal",
  and says that the new replica "will rejoin the cluster and state sync". No version requirement.
- `git log`/`git blame` for `main.zig:643`: since 90f0c8a51 (2025-05-27); moved by 4c626beab and
  38edadb05 (both refactorings). The messages do not discuss the release.

### Tests

- Simulator: always reformats with `cluster.options.releases[0].release`
  (`src/testing/cluster.zig:864`), which is the release of the initial format. It cannot reach this
  case.
- `src/vsr/replica_test.zig:329` ("reformat unrecoverable replica"): one release.
- Vortex (`src/vortex.zig:256`, `scenario_recover`): formats and recovers with the same release. The
  upgrade scenario never recovers.

No test asserts the current behavior.

## 3. Prior reports

Searched in the upstream tracker, issues and PRs in every state: `recover`, `reformat`,
`"tigerbeetle recover"`, `release_format`, `checkpoint_id release`, `"checkpoint diverged"`,
`"root checkpoint"`, `recover upgrade`, `reformat upgrade`, `recover release`, `lost replica
upgrade`, `checkpoint_id_for_op`, `grandparent_checkpoint_id`, `release_primary`, `recover crash
loop`, `replica cannot start after recover` and others (`tracker/queries.txt`, `tracker/q*.txt`,
`tracker/extra.txt`). Read in full: #2996, #2767, #2969, #3018, #3036, #3255, #3641, #3808, #3873.
Searched for this mechanism only: #1682, #2942, #3205, #3612, #3692, #3947. Also listed all issues
and PRs since 2026-12-01.

- Issue #2767 (closed): "there may be issues where a node reformats with a new version of
  TigerBeetle, but the cluster has not actually migrated to that version yet. TigerBeetle could
  panic in `replica.zig/open` or `replica.zig/sync_superblock_update_finish`." Same operation, and
  also a panic, but the opposite condition (cluster not migrated yet) and another check (release
  order). With `recover` the client is now evicted before the file is formatted: the tool formats
  only after its client has finished (`main.zig:648-653`; section 1, safeguards).
- PR #3873 (open): checks WAL checkpoint ids in `inspect integrity`. The author knows of no real
  way to get a wrong id.
- #3641, #3808: other causes (2-replica cluster, manifest schema).

Novelty: **PARTIALLY KNOWN**. Known: reformatting with a release that the cluster has not reached
can panic (#2767). New: it also happens with the release that the cluster does run, through the root
checkpoint id, until the third checkpoint.

## 4. Reproduction

Level 0, public command line only. Script: `repro/test_bugCR-D-6_recover_after_upgrade.py`.

| Batch | Binaries | Storage | Crashed / starts | Log |
|---|---|---|---|---|
| A | official 0.18.1 -> 0.18.2 | tmpfs, `--development` | 12/12 (4 clusters) | `logs/run_official.log` |
| B | official 0.18.2 -> this revision built as 0.18.3 | tmpfs, `--development` | 6/6 (2 clusters) | `logs/run_head.log` |
| C | official 0.18.1 -> 0.18.2 | disk, Direct I/O, in-place upgrade | 3/3 (1 cluster) | `logs/run_disk.log` |

Controls and workaround: 0 crashes in 12 clusters (6 each in A and B). In these the client was
served after replica 1 stopped.

Notes:

- Batch C used the script as it was before the workaround scenarios were added. The steps of
  `bug-cp1` did not change.
- Earlier batches, while the script was being developed. No start of a replica that was recovered
  with the new release survived in any of them:
  - `logs/run1.log`: no result. Formatting on the slow disk used up the time limits, and no
    recovered replica was started.
  - `logs/run2.log` 2/2 and `logs/run_disk_first.log` 3/3 crashed. The load step committed too few
    ops, so later steps timed out.
  - A first full pass of A and B: 12/12 and 6/6 crashed. Its logs were replaced by those of the
    final pass.
  - `logs/run_workaround.log`: the workaround scenarios alone. The first data files crashed 2/2, and
    the replicas recovered with the old release worked 2/2. The script exits with 1 there because no
    bug scenario was selected.
- The workaround clusters of A and B also start one data file recovered with the new release. These
  crashed too (2/2 and 2/2). They are not included in the table.
- Why tmpfs: the disk of this machine is a shared hard disk, and formatting took up to 48 s.
  `--development` allows storage without Direct I/O. It also turns off polling for a new binary, so
  the script restarts each replica on the new binary there. Batch C uses neither.

Build of this revision, in a private clone (the shared worktree was not touched):

    zig build install -Drelease -Dconfig-release=0.18.3 -Dconfig-release-client-min=0.16.4 \
      -Dmultiversion-file=dl/0.18.2/tigerbeetle -Dgit-commit=aea893f0298328321d57015d84717082358c2d2d

Official binaries, sha256 of the zip files from the GitHub releases:

    0.18.1        9e8f2cd6e0e4b80a846caf73ec3e881cc3dae92f1196e136caab358124d29a49
    0.18.2        96b2ae5a306d6df8972b8c28b701d5384573c049c30d2e6d77641b8e33634aca
    0.18.2-debug  40fa5204e41ee247e2ecb94cd9d696e81a14b15e75c767fd7a8d1186dd8a0987

Binaries kept for a new run:

- `dl/0.18.1`, `dl/0.18.2`, `dl/0.18.2-debug`: official.
- `head_out/bin/tigerbeetle`: this revision, unmodified.
- `fix_out/bin/tigerbeetle`: this revision with the prototype below. It prints the same version,
  `0.18.3+aea893f`, as the unmodified build.

## 5. Prototype fix

`logs/prototype_fix.patch` (one file, `src/vsr/replica_reformat.zig`): `recover` keeps committing
no-ops until the third checkpoint is durable. The client's session number is the op of its register
request, so the tool knows how many are missing.

- Same scenarios with the prototype as the new release: 0/2 crashes, client served 2/2
  (`logs/run_prototype.log`).
- `zig build test:unit -- "recovery: reformat"`: passes without the prototype
  (`logs/baseline_unit.log`). With it, 3 pass and 1 fails (`logs/prototype_unit.log`):
  `src/vsr/replica_test.zig:353` hard-codes the number of no-ops (68 instead of 9).
- Not run: the full test suite and the simulator.

## 6. Verdict

REPRODUCED at Level 0. The panic and the lost redundancy are observed with unmodified official
binaries. Nothing masks them inside the window.

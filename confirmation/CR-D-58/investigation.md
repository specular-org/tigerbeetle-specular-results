# Investigation: data files of a new cluster formatted by different releases

Finding CR-D-58, source: code review. Source tree: commit `aea893f0298328321d57015d84717082358c2d2d`.
This file records evidence only. The verdict is decided after the reproduction.

Persistent-findings lookup (`specular findings ... lookup`): no matching record (`[]`).

## 1. Code audit

### 1.1 What the cited code does

| Location | Fact |
|---|---|
| `src/tigerbeetle/main.zig:294-300` | `tigerbeetle format` passes `.release = config.process.release` (line 297), the release of the binary that runs `format`. |
| `src/vsr/superblock.zig:798` | `format` also stores this release as `release_format`; upgrades never change it. |
| `src/vsr/superblock.zig:156-189` | `VSRState.root` puts the release into the root checkpoint (`CheckpointState.release`, line 189). All other fields are constants or depend only on the cluster id. |
| `src/vsr/superblock.zig:388` | `CheckpointState.release`: "All prepares between `CheckpointState.commit_min` ... must be executed by this release." |
| `src/vsr/superblock.zig:444-446` | `checkpoint_id()` is the checksum of the whole `CheckpointState`, so it covers the release. |
| `src/vsr/replica.zig:744-757` | On start, a replica reads the release from its checkpoint and re-executes that bundled release. The data file therefore also decides which release runs. Line 745 asserts `release_target >= release_format`. |
| `src/vsr/replica.zig:7429-7432` | The primary stamps each prepare: up to the next checkpoint with `parent_checkpoint_id` (0 for a root checkpoint), after it with its own `checkpoint_id()`. |
| `src/vsr/replica.zig:2176-2197` | `on_prepare`: a prepare after the next checkpoint must carry the backup's own `checkpoint_id()` (or its parent); otherwise the backup logs `checkpoint diverged` and panics. |
| `src/vsr/replica.zig:5701-5706` | `execute_op_upgrade`: if the upgrade targets the release that already runs, the code assumes "The replica is replaying this upgrade request after restarting into the new version" and unwraps `trigger_for_checkpoint(self.op_checkpoint()).?`. |
| `src/vsr.zig:1679-1687` | `trigger_for_checkpoint(0)` returns `null`. |
| `src/vsr/replica.zig:2495-2503` | `on_repair` asserts that a prepare from a newer release is beyond the next checkpoint trigger. |
| `src/vsr/replica.zig:11504-11515` | Requests that a primary sends to itself (`pulse`, `upgrade`) carry `self.release`. |
| `src/vsr/superblock.zig:1053-1059` | State sync asserts that the synced checkpoint's parent or grandparent is the replica's own checkpoint. |

Production constants, read with `tigerbeetle inspect op 960`: the first checkpoint is op 959, its
trigger op 991, the last op that may be prepared before it op 1007, the next checkpoint op 1919.
So op 960 is the first op that carries the id of the root checkpoint.

### 1.2 Call chain and reachability

1. `tigerbeetle format` -> `command_format` (`main.zig:280`) -> `vsr.format` -> `SuperBlock.format`
   -> `VSRState.root`.
2. `tigerbeetle start` -> `Replica.open` -> message loop -> `on_message` -> `on_prepare`.
3. `on_upgrade_timeout` (`replica.zig:3993`) -> `send_request_upgrade_to_self` -> commit ->
   `execute_op_upgrade`.

All steps are normal use of the public command line. No fault, crash or special timing is needed.
The only condition is that two machines ran `format` with different releases.

### 1.3 Safeguards looked for

| Candidate | Result |
|---|---|
| `format` | Local command. It cannot see the other data files and prints no warning. |
| `start`, `Replica.open` | Compares only values from its own data file. |
| Pings | Carry `checkpoint_id` and `checkpoint_op` every second (`replica.zig:3611-3612`, period at `:1360`), but `on_ping` (`:1845-1892`) reads only `checkpoint_op` and the release list, never `checkpoint_id`. |
| `--cluster`, `--replica-count` | Checked between replicas. The release is not. |
| State sync | Could replace the odd checkpoint. It runs only for a replica that lags. For the checkpoints at op 959 and 1919 the parent/grandparent assertions fail (`superblock.zig:1053-1059`), so it can only help from op 2879 on. It can then heal a file formatted by an *older* release. For a *newer* one the assertion at `replica.zig:745` fails afterwards. |
| View change | Can move the primary role to a replica whose file matches a majority. |

Phase 2 has to show which of these take effect.

### 1.4 Trigger scenario

1. Three machines install TigerBeetle. A release comes out in between, so one of them has a
   different release.
2. Each machine runs `tigerbeetle format` with the same `--cluster` and `--replica-count`.
3. All replicas start, the cluster accepts requests.
4. The primary prepares op 960 with the id of its root checkpoint. Every replica with another root
   checkpoint panics.
5. Variant: all machines get the newest binary before the cluster reaches op 960, and the cluster
   starts its automatic upgrade.

## 2. What the developers know

Documentation:

- `docs/operating/deploying/README.md:30-31`: "While `--cluster` and `--replica-count` arguments must
  match across all replicas of the cluster, `--replica` arguments must be unique." Nothing about the
  release. `tigerbeetle --help` does not mention it either.
- `docs/operating/deploying/README.md:43`: "There's a supervisor process to restart a replica process
  after a crash."
- `docs/operating/installing.md:34-48` and `docs/operating/deploying/README.md` download the
  *latest* release, so machines set up on different days can get different releases.
- `docs/operating/upgrading.md:87-89`: replicas may run different binaries for a while; the cluster
  upgrades itself once all replicas have the new one.
- `docs/internals/sync.md:174-176`: "If non-determinism is detected (via checkpoint id mismatches) the
  replica which detects the mismatch will panic. This scenario should prompt operator investigation
  and manual intervention."
- `CHANGELOG.md:6678-6683` (PR #1446, January 2024, before one binary bundled several releases):
  "we don't allow any storage engine nondeterminism (mixed version clusters are forbidden) and panic
  if we encounter any."

Commits:

- `cb229d315` (2024-03-15) injects the release at build time and passes it to `format`.
- `e05d61150` (2024-03-17) adds `release_format`: "The release that the data file was originally
  formatted by."
- Neither message discusses replicas that were formatted by different releases.

Tests:

- `src/testing/cluster.zig:89`: "All replicas are formatted and started with releases[0]."
  `:352-364` formats every replica with `releases[0]`. The simulator never builds a cluster with
  mixed formats, so no test asserts the current behaviour.

## 3. Prior reports

Searched: GitHub issues and pull requests of `tigerbeetle/tigerbeetle` in any state (20 queries on
"checkpoint diverged", format/release/version combinations, `release_format`, `checkpoint_id`,
upgrade crashes, operator errors), the phrase "checkpoint diverged" across GitHub and across the
organisation, open pull requests, security advisories (none), git history of the cited lines, two web
searches, and the Jepsen report. Raw results: `search/`. The tested commit is the tip of upstream
`main`, so no fix is merged.

| Report | Relation |
|---|---|
| https://github.com/tigerbeetle/tigerbeetle/issues/2767 (closed, `recover` added by #2996) | Part of this defect: "there may be issues where a node reformats with a new version of TigerBeetle, but the cluster has not actually migrated to that version yet. TigerBeetle could panic in `replica.zig/open` or `replica.zig/sync_superblock_update_finish`." It concerns replacing one lost node of a running cluster. |
| https://jepsen.io/analyses/tigerbeetle-0.16.11 (section 3.12) | Same statement as #2767. |
| https://github.com/tigerbeetle/tigerbeetle/pull/2996 | Design of `recover`: "the reformat should use the release that the replicas are actually running". Does not mention new clusters. |
| https://github.com/tigerbeetle/tigerbeetle/issues/621 (open), PR #598 | Proposes a hash of the *configuration* in the initial prepare, to protect from operator errors. Releases are not mentioned, no failure is described. |
| PR #1446, #1659, #1670 | Design of the divergence panic and of the ids in prepares. |
| PR #3873 (open) | `inspect integrity` check for prepare ids. Unrelated cause. |

Novelty: **PARTIALLY KNOWN**.

- Known (#2767): a data file formatted by a newer release than the running cluster can panic in
  `open` or during state sync.
- New: a brand-new cluster whose files were formatted by different releases accepts writes and then
  panics at op 960, or when the automatic upgrade starts, and this can stop the whole cluster.

The finding is therefore not dropped and goes to Phase 2.

## 4. Questions for Phase 2

1. Do the replicas panic when only the public command line and an official client are used?
2. Is there any earlier warning?
3. What does the client see, and for how long? Does a view change or state sync end the outage?
4. Does it also happen with production flags, and with a build of the commit under test?
5. Do clusters whose files were formatted by one release stay healthy when their binaries differ or
   are upgraded?

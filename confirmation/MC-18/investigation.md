# MC-18 investigation (evidence only, no verdict)

Source: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18). This is release 0.18.2 plus one commit that
only changes `src/lsm/manifest_level.zig`.

## Step 1: code audit

### What the code does

| Site | Fact |
|---|---|
| `src/vsr/replica.zig:377-386` | `upgrade_targets[replica]`: "The latest release list from every other replica. (Constructed from pings.)" Fields: checkpoint, view, releases. No time. |
| `src/vsr/replica.zig:1867-1891` (`on_ping`) | A ping replaces the entry of its sender if the entry is null or not newer in (checkpoint, view). |
| `src/vsr/replica.zig:3993-4062` (`on_upgrade_timeout`) | Every 5 s on the primary: counts itself plus every non-null entry that contains the release. `>= quorums().upgrade` starts the upgrade. |
| `src/vsr.zig:1254-1261` | `quorum_upgrade = replica_count`: "we farther require that all replicas can upgrade". |
| `src/vsr/replica.zig:3590-3632` (`on_ping_timeout`) | A replica advertises `multiversion.releases_bundled()` every 1 s. |
| `src/vsr/replica.zig:5676-5742` (`execute_op_upgrade`) | The first committed `operation=upgrade` sets `upgrade_release`. From then on the votes are not read again. |
| `src/vsr/replica.zig:10939-10975` (`release_transition`) | "our target version is not necessarily available in our binary. (In this case, release_execute() is responsible for error-ing out.)" |
| `src/multiversion.zig:1275-1290` (`replica_release_execute`) | Release not bundled: logs "release X is not available; upgrade (or downgrade) the binary" and `@panic("release not available")`. |

`grep -rn upgrade_targets src` shows two writes only: the initializer (`:382-386`) and `on_ping` (`:1873-1889`).
No timeout, view change, checkpoint or disconnect resets an entry. An entry lives until the same replica
pings again, or until the counting replica's own process restarts.

### Call chain

`Replica.tick` -> `upgrade_timeout.fired()` (table at `:1569`) -> `on_upgrade_timeout` -> `send_request_to_self(.upgrade)`
-> `on_request` -> `primary_pipeline_prepare` -> replication -> `execute_op_upgrade` -> padding with
`operation=upgrade` to the checkpoint trigger -> `commit_checkpoint_superblock` (superblock release := new) ->
`release_transition` -> `exec`. Reached in every normal upgrade.

### Safeguards found (to be tested in phase 2, not dismissed)

1. While a process runs, whatever it advertised stays executable: `target_update` refuses a binary that lacks an
   advertised release (`error.NotSuperset`, `src/multiversion.zig:1224-1229`) and executes from a memfd copy
   (`:732-735` "To keep the invariant that whatever has been advertised can be executed"). So replacing the file
   under a running replica is harmless. Only a process restart breaks the invariant.
2. A restarted replica pings 1 s after it reaches status normal (`ping_timeout`, `:1357-1361`). That ping replaces the
   entry. So the entry is wrong for the whole downtime plus about one second. It does not get corrected while the
   replica is down.
3. (checkpoint, view) monotonicity in `on_ping` cannot help: there is no message to compare.
4. A replica without the release that lags behind can catch up by repair or state sync, but only up to the
   checkpoint with the new release. There it panics (site above).

### Trigger scenario

3 replicas on release A, primary P, backups X and Y.
1. X gets binary B in place (documented procedure), detects it and advertises it. P stores it.
2. X stops, and returns later with the old binary (rolled back, or rebuilt from an image that has it).
3. While X is down, Y and P get binary B.
4. P's next `on_upgrade_timeout` counts P, Y and the old entry of X: 3 of 3. The upgrade starts, commits with P + Y.
5. X starts with binary A. It cannot follow the cluster past the upgrade checkpoint.

### Counterexample steps vs code

State 2 install on R0; 3-4 ping, stored by R1; 5 R0 stops; 6 old binary back; 7 R0 restarts; 8-10 install and ping of
R2, stored by R1; 11 install on R1; 12 R1 prepares the upgrade. All are operator actions, normal messages or a
process stop. In the code state 12 is possible with R0 still down (any time), or with R0 running again but before its
first ping (up to about 1 s). The order of state 7 against 8-11 does not matter to R1's decision.

## Step 2: developer knowledge

* `docs/operating/upgrading.md` (Docker section): "TigerBeetle will then coordinate the actual upgrade when all replicas
  are ready and have the latest version available."
* `docs/internals/upgrades.md:34`: "When the primary determines that all replicas have the new binary, it'll coordinate the
  upgrade". Commit 1b4bfb20d (2026-04-07) changed this from "enough" to "all".
* Commit 96fd8a450 / PR #2517 (2024-11-27) raised the quorum from `replica_count - 1` to `replica_count`: "Since upgrade a
  partial cluster is pretty much never what the operator wants". It removed the comment "The -1 allows for a single
  broken/recovering replica before the upgrade."
* `src/vsr.zig:1257-1260`: "In most cases, not upgrading all replicas together would be a mistake (leading to replicas
  lagging and needing to state sync). If an upgrade is needed while the cluster is compromised, then it should be a
  hotfix upgrade".
* PR #1670 review, https://github.com/tigerbeetle/tigerbeetle/pull/1670#discussion_r1519905640 (2024-03-11): "there's a related
  realistic problem: imagine if you run a binary with a new release on one replica, but then retire it in favor of the
  old binary. The knowledge that that replica has a new release persists until the viewchange/checkpoint boundary,
  although the actual binary does not support that version..." Reply
  (https://github.com/tigerbeetle/tigerbeetle/pull/1670#discussion_r1519934870): "We replace the entire list every time, there is
  no union". The reviewer withdrew the comment. Nobody mentioned that no ping replaces the list while the replica is
  down.
* Test "Cluster: upgrade: state-sync to new release" (`src/vsr/replica_test.zig:1555-1598`): R2 advertises the new release
  "so that the upgrade can begin" and is cut off, then reopened without it: "R2 doesn't have v2 available, so it shuts
  down" / "Start R2 up with v2 available, and it recovers." So the end state is known. The test does not assert that the
  upgrade should have waited.
* Simulator: `replica_upgrade` (`src/vopr.zig:1667-1675`) only ever adds releases. No simulated replica loses one.

## Step 3: prior reports

Searched issues and PRs (all states) of tigerbeetle/tigerbeetle for: upgrade, upgrade quorum, upgrade_targets,
upgrade_release, on_upgrade_timeout, release_execute, releases_bundled, NotSuperset, "release not available",
multiversion, multiversioning, rollback, downgrade, stale ping/upgrade, rolling upgrade, partial cluster, replica down,
crash loop, kubernetes, hotfix; plus two web searches and `git log --grep/-S` on the sites. Read in full: #1670, #1682,
#2184, #2187, #2517, #2766, #3036, #3612, #3632, #3692, #3808, #3819 (docs commit), #2758 (commit). None reports an upgrade that
starts without a stopped or rolled back replica. #3808 is a data format bug, #3692 a wedged view change, #3036 a wish for
a CLI command.

Novelty: PARTIALLY KNOWN. Known: the hazard "primary keeps a release that the replica's binary no longer has", raised and
withdrawn in the review of #1670. New: it does happen, because an entry outlives the replica that sent it; the upgrade
that follows; its effect.

Source is model checking with a counterexample, so the finding goes to phase 2.

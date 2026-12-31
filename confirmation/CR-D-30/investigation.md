# Investigation: `aof recover` with two client releases, and run twice

Source revision: aea893f0298328321d57015d84717082358c2d2d (0.18.2-2). `src/aof.zig` is identical on
upstream `main` on 2026-12-24.

## Step 1: code audit

Call chain of the tool: `zig build aof -- recover` -> `main` (src/aof.zig:1155) ->
`ReplayClient.init` (:336) -> `Client.register` (src/vsr/client.zig:280) -> `ReplayClient.replay`
(:399) -> `Client.raw_request` (src/vsr/client.zig:369).

| Fact | Where |
|---|---|
| The client id of the tool is its own release number. | src/aof.zig:364 |
| The tool registers, then loops until it has the reply. No limit, no message. | src/aof.zig:378-382 |
| The registration has the fixed timestamp 1. | src/vsr/client.zig:301 |
| The tool replays every entry of the file. There is no option to select a release. | src/aof.zig:402, :1075-1080 |
| Each request gets the release of the entry, so of the client that wrote it. | src/aof.zig:427 |
| The client library asserts that a request has its own release. | src/vsr/client.zig:378 |
| A registration of a client that already has a session falls through to the request number check. Its number is 0, so it is older than any replayed request and is ignored. No reply, only a debug message. | src/vsr/replica.zig:6567, :6610-6612 |
| In recovery mode the primary takes the timestamp of the request as it is. | src/vsr/replica.zig:7449-7453 |
| In recovery mode the replica accepts a timestamp that is not newer than the last one. | src/vsr/replica.zig:5453-5454 |
| Without recovery mode the same assertion rejects it when the log is replayed after a restart. | src/vsr/replica.zig:5453 |
| The headers of the last operations must have strictly increasing timestamps, in every mode. | src/vsr.zig:1463, called from src/vsr/replica.zig:5945 and :10411 |

Reachability: normal use. docs/operating/upgrading.md:13-14 says "the client upgrades can be rolled
out gradually", and :37-41 says that no coordination between clients and replicas is required. So a
log with entries of two releases, also interleaved, is an expected input. The entries that the
replica writes itself (`pulse`, client 0) are skipped by the tool and play no role here.

Safeguards looked for:
- Selection of entries by release: none.
- A check that the target cluster is new: none. The help text (src/aof.zig:1104-1107) lists the
  conditions for the cluster and does not say that it must be new.
- A checkpoint after the second registration removes the danger: the restart then no longer replays
  it. A checkpoint covers 960 operations (src/constants.zig:40). Tested: with 1500 requests after the
  second registration the cluster starts, with 2 and with 100 it does not.
- A restart of the replica does not remove the session of the first run. Tested.

Trigger: see the report.

## Step 2: what the developers know

- src/aof.zig:360-363, comment at the client id: "Use a deterministic client id, so that replaying
  the same AOF against different new clusters yields physically identical data files. (It must be
  based on release so that clusters which have upgraded at some point will need a separate "aof
  recover" invocation for each release.)"
- The comment, the release-based id and the timestamp 1 come from commit 602e5e773, PR #3505, merged
  2026-02-06, first released in 0.16.73. Before it the id was `stdx.unique_u128()` and the primary
  assigned the timestamp of the registration. The PR text and its review do not discuss logs with two
  releases or a second run on the same cluster.
- src/vsr/client.zig:298-300: "we send a fixed bogus timestamp (1), to ensure that AOF recovery is
  deterministic."
- src/vsr/replica.zig:1958: the replica asks the operator to "restart replica without --aof-recovery"
  when the recovery is complete. That restart is where the cluster panics.
- Tests: .github/ci/test_aof.sh is the only test of `aof recover`. It uses one release and a newly
  formatted cluster for every run. No test asserts the behavior described here.
- Status of the feature: `--aof-file` and `--aof-recovery` need `--experimental`. CHANGELOG.md:1440
  calls it "experimental AOF feature".

## Step 3: prior reports

Searched on 2026-12-24:
- tigerbeetle/tigerbeetle issues and PRs, open and closed: aof, aof.zig, aof recover, aof recovery, aof
  release, aof upgrade, aof multiversion, aof hang, aof client id, aof replay client, aof raw_request,
  aof timestamp register, aof experimental, append-only file recover, disaster recovery,
  session_release_mismatch, ignoring older request, raw_request release, replay aof different release,
  ViewChangeHeadersSlice verify timestamp, assert header.timestamp child.timestamp.
- All of GitHub: "tigerbeetle aof", "tigerbeetle aof recover".
- git log of all branches for "aof", and history of the cited lines.
- Two web searches. No result about `aof recover`.

Closest report: issue #2844, "AOF recovery with larger file breaks the cluster" (0.16.13, closed by the
reporter in 2025). A replica panicked during one recovery over the network, with clients and replicas
of one release. The cause was not identified. It has neither the trigger nor the cause found here.

Novelty: PARTIALLY KNOWN. The source comment above states one part: a single run cannot handle the
entries of two releases. Not on record: the tool offers no way to run it per release and aborts, the
runs per release leave a cluster that panics at start, and a second run with one release hangs.

# CR-D-57 investigation record

Source revision: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18). Upstream `main` was at the
same commit when checked on 2026-12-24.

## 1. Code audit

### Cited code

`src/vsr/replica.zig:5632-5635`, in `execute_op_register`:

```zig
assert(register_request.batch_size_limit > 0);
assert(register_request.batch_size_limit <= constants.message_body_size_max);
assert(register_request.batch_size_limit <=
    self.request_size_limit - @sizeOf(vsr.Header));
```

### Where the values come from

- `self.request_size_limit`: set once in `init` from `--limit-request` (`src/tigerbeetle/cli.zig:970`,
  `src/tigerbeetle/main.zig:446`, `src/vsr/replica.zig:1179`). Default 1 MiB, or 32 KiB with
  `--development` (`src/tigerbeetle/cli.zig:477`, `:492`). Allowed range: 4 KiB to 1 MiB.
- `register_request.batch_size_limit`: the primary writes its own limit into the prepare in
  `primary_prepare_register` (`src/vsr/replica.zig:7520-7533`).
- Replicas never compare limits with each other. Nothing checks for a mismatch at start.

### Call chains (from the symbolised build)

- Live: `on_message` > `on_commit` (2452) > `commit_journal` (4376) > `commit_dispatch` (4481) >
  `commit_execute` (4921) > `execute_op` (5483) > `execute_op_register` (5634).
- Replay after a restart: `commit_start_journal_callback` (4732) > `commit_dispatch` (4481) >
  `commit_execute` > `execute_op` > `execute_op_register` (5634).

### Reachability

Reachable through the normal command line. Every client registers before its first request, so one
client is enough. The primary must have the larger limit.

### Related checks for the same condition

- `src/vsr/replica.zig:2084-2092`, `on_prepare`: comment "The replica needs to be restarted with a
  higher batch size limit.", then `@panic("Cannot prepare; batch limit too low.")`.
- `src/vsr/replica.zig:4756-4766`, `commit_prefetch`: comment "it is possible that we are replaying a
  message that we prepared before a restart, and the restart changed our batch_size_limit.", then
  `@panic("Cannot commit prepare; batch limit too low.")`.
- `src/vsr/replica.zig:6360`, `on_request`: a primary evicts a client whose request exceeds its limit.

The register check is a bare `assert`, so it does not print a reason. The other two do.

### Safeguards

None hides the abort. Restarting the replica with the primary's limit ends it.

## 2. Developer knowledge

### Operator documentation, `tigerbeetle --help` (`src/tigerbeetle/cli.zig:416-424`)

> Since this shrinks the batch size, note that:
> * All replicas should use the same batch size. That is, if any replica in the cluster has
>   "--development", then all replicas should have "--development".
> * It is always possible to increase the batch size by restarting without "--development".
> * Shrinking the batch size of an existing cluster is possible, but not recommended.

`--limit-request` is not in `--help`. Without `--experimental` it is refused: "--limit-request is marked
experimental, add `--experimental` to continue."

### Commit that added the limit, `90d6ac36327a873b22b3127cd23b4966d3c6fe02`

> 8. If any replica tries to prepare or commit a prepare that is larger than its batch limit, it will
> **panic**.
>     - My assumption here is: This is effectively an operator/configuration error, so we want to fail
>       loudly.

### PR #1981 (merged 2024-06-13), all comments by project members

- 2024-05-31, https://github.com/tigerbeetle/tigerbeetle/pull/1981#issuecomment-2142711917:
  "Great idea to fail loudly. Would we also want a replica to panic if it sees the primary stamping the
  `RegisterRequest` with a limit different (not only larger) compared to its own?"
- 2024-06-03, https://github.com/tigerbeetle/tigerbeetle/pull/1981#issuecomment-2145640909: going from a
  high to a low limit "is not recommended -- I think its edge cases are sufficiently complicated as to
  fall under our "unstable" interface." Lists the steps, starting with "ensure that all "recent" requests
  fit within the new batch size (i.e. requests that are in the WAL)".
- 2024-06-11, https://github.com/tigerbeetle/tigerbeetle/pull/1981#discussion_r1635119580, on the lines
  that are now 5632-5635: "Can we `assert` that the limit is `<=` our current limit? (it could be `<` if
  we restart with a larger limit)". The assertion followed the same day in
  `f96a1d4a5728f8f851131007f22291b86e7b34d1`.
- 2024-06-11, https://github.com/tigerbeetle/tigerbeetle/pull/1981#issuecomment-2161295191:
  "Mixed-batch-size clusters are tricky: Replica's don't actually agree to batch sizes like they do for
  e.g. upgrades. If a "high" batch size is the primary, then it can cause the "low"s to panic. So I don't
  think there' a nice way to test this in the simulator. (And I don't think it is something that we
  "support".) The CLI help describes the situation [...] it is okay to restart the entire cluster without
  worrying about those crashes."

Order within the branch: the `--help` note (`987a55a03`, written 2024-06-03) came before the assertion
(`f96a1d4a5`, written 2024-06-11).

### Tests

No test gives replicas different limits. The VOPR draws one limit for the whole cluster
(`src/vopr.zig:399`), and `src/testing/cluster.zig:727` passes the same options to every replica.

### Tracker search

GitHub issues and pull requests of tigerbeetle/tigerbeetle, any state, for: `limit-request`,
`batch_size_limit`, `request_size_limit`, `"batch limit too low"`, `execute_op_register`, `register
batch_size_limit assertion`, `"--development" replicas batch size`, `"--development" panic cluster`,
`RegisterRequest batch_size_limit`, `different batch size replicas`, `shrink batch size restart`, `Cannot
commit prepare`. Two web searches. Threads read: #1981, #3983, #2875, and #3944 in part.

- No issue or PR reports the abort as a defect.
- #3983 (closed) asks to expose the limit to applications. It is about clients, not replicas.

## 3. Known status

PARTIALLY KNOWN. The maintainers describe the trigger and the outcome themselves in PR #1981, as an
unsupported configuration. That is a design statement in the PR that added the limit, not a report of a
defect, so the "known" drop was not applied and the finding went on to reproduction. Not on record: that
one registration is enough, and that the abort repeats on every restart until the limits match.

## 4. Reproduction (level 0, public command line only)

Test: `repro/test_bugCR-D-57_mixed_request_limits.py`. Higher levels were not needed.

Binaries, both from unmodified source at the revision above:

- `/mnt/run/tigerbeetle/tigerbeetle`: existing ReleaseSafe build, `process.verify=false`, sha256
  `76cd14134f580702dad142dbb4326723efcb8ab65a8a819f37fc0ac5f60930f4`. Stripped.
- `build/src/tigerbeetle` in this directory: Debug build from a local clone, for symbols.

| Scenario | Limits of replicas 0, 1, 2 (primary is 1) | Result | Runs |
|---|---|---|---|
| mixed | 1 MiB, 1 MiB, 32 KiB | replica 2 aborts, again on 2/2 restarts; the others serve | 4/4 |
| mixed-quorum | 32 KiB, 1 MiB, 32 KiB | replicas 0 and 2 abort; clients get no reply | 3/3 |
| development | default, default, `--development` | same as mixed, with stable flags only | 3/3 |
| control-small | 32 KiB everywhere | no abort, also after a restart | 2/2 |
| control-large | 1 MiB everywhere | no abort, also after a restart | 2/2 |
| control-primary | 1 MiB, 32 KiB, 1 MiB | no abort, also after a restart | 1/1 |
| rolling-raise | `--development`, restarted one by one without it | the last small replica aborts; the finished roll is healthy | 1/1 |
| uniform-shrink | default everywhere, all restarted with `--development` | two replicas abort; no quorum; the old limit recovers | 1/1 |
| uniform-shrink-checkpointed | the same after checkpoint 959 | no abort | 1/1 |

Production binary. The Debug build repeated mixed, mixed-quorum, development, rolling-raise and
uniform-shrink once each: 9 of 9 aborts at `replica.zig:5634:19 in execute_op_register`.

An earlier manual run of `mixed` on ext4 with Direct I/O gave the same abort
(`logs/probe-disk/run2.log`). The scripted runs keep data files in `/dev/shm`.

Two first versions of the script gave invalid runs, which are not counted: one timed out because the
shared disk was busy, one checked for a checkpoint that had not happened.

## 5. Separate observation, not part of this finding

`uniform-shrink` fails the same assertion although all replicas have equal limits at any time. The
register in the WAL still carries the old limit. The record itself is 512 bytes, so it passes the size
check in `commit_prefetch`. `--help` calls this transition "possible, but not recommended". It works once
a checkpoint covers the register. No report of it was found. It needs its own finding.

## 6. Housekeeping

A compile check of the test created `repro/__pycache__`, which was then removed without listing it
first. The directory is shared, so other runs' bytecode caches may have been in it. Python regenerates
them.

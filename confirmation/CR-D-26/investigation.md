# CR-D-26 investigation

Status: DROPPED (code-review × known, cite: https://github.com/tigerbeetle/tigerbeetle/pull/3945)

- Source: Code Review. The finding carries no counterexample, scenario, invariant or config.
- Novelty: KNOWN (cite: https://github.com/tigerbeetle/tigerbeetle/pull/3945; fix-status: unfixed)
- Checkout: `aea893f0298328321d57015d84717082358c2d2d` (2026-12-18). This is also the head of upstream
  `main` when checked on 2026-12-24; `src/vsr/replica.zig` was byte-identical to the upstream copy.
- Persistent-findings lookup (`primary_prepare_register`, `register`, `reserved`): no records.
- No `repro/` test was written or executed. The skill drops this class before Phase 2.

## Step 1: Code audit

### Cited code

`src/vsr/replica.zig:7512-7534`, `primary_prepare_register`:

    const register_request = std.mem.bytesAsValue(
        vsr.RegisterRequest,
        request.body_used()[0..@sizeOf(vsr.RegisterRequest)],
    );
    assert(register_request.batch_size_limit == 0);        // 7528
    assert(stdx.zeroed(&register_request.reserved));       // 7529

`RegisterRequest` (`src/vsr.zig:400-411`) is `batch_size_limit: u32` plus `reserved: [252]u8`, so the two
assertions cover all 256 body bytes.

### Call chain, and what each step checks

| Step | Location | Check on the `register` body |
|---|---|---|
| Bytes received | `src/message_buffer.zig:182` | checksum only |
| `on_message` -> `invalid_header` | `src/vsr/replica.zig:1742`, `src/vsr/message_header.zig:628-642` | size only |
| Backup receives it | `src/vsr/replica.zig:6486-6491` | none; forwards it to the primary |
| Release range | `src/vsr/replica.zig:6330`, `:6345` | none |
| `input_valid` | `src/vsr/replica.zig:6390` | skipped: `from_vsr` returns null for reserved operations (`src/tigerbeetle.zig:920-922`) |
| Malformed `register` guard | `src/vsr/replica.zig:6418-6419` | size only; evicts with `invalid_request_body_size` |
| New session | `src/vsr/replica.zig:6649-6651` | none |
| `primary_pipeline_prepare` | `src/vsr/replica.zig:7399` | calls the function that asserts |

By reading, no guard between the socket and the assertion inspects the body contents. Assertions are always
compiled in: `src/tigerbeetle.zig:944-947` rejects ReleaseFast and ReleaseSmall at compile time. The
assertion runs before `on_prepare` journals the message (`src/vsr/replica.zig:7498`), so this path writes
nothing durable.

### Trigger scenario

A client that is not registered yet, with a release the primary accepts, sends a `register` request with a
256-byte body containing any nonzero byte and with valid checksums. It may reach the primary directly or
through a backup.

### Who can send it

- The only code that builds a `register` request is `vsr.Client.register`. It overwrites all 256 bytes with
  zeros (`src/vsr/client.zig:304-309`) and computes the checksums when sending (`:775-776`).
- `tb_client`, the REPL, CDC, the benchmark, AOF replay and `replica_reformat` all call that function.
- Application requests carry a state-machine operation (>= 128, `src/tigerbeetle.zig:683`;
  `src/clients/c/tb_client/context.zig:667`), so they cannot carry `register` (2).
- AOF replay does not re-send logged `register` prepares, whose bodies are nonzero: `replay_message` skips
  reserved operations (`src/aof.zig:449`).
- The client has zeroed this body since it was introduced (`557e8c9c1`, `90d6ac363`).

So no shipped client sends the trigger. It needs a modified or third-party client, or client memory
corrupted before the checksum is computed.

## Step 2: Developer knowledge

### Prior report of this defect

PR #3945, "vsr: evict the session of the client that has been silent the longest". An external contributor
opened it on 2026-10-02. A maintainer closed it unmerged on 2026-10-03, with no public comment or review.
Its description says, verbatim (saved in `search/prior-report-excerpt.txt`):

> 6. **Register body validation.** Not changed here, but noticed: `primary_prepare_register` asserts
>    that the client-supplied `RegisterRequest` bytes are zero, while `ignore_request_message` only
>    checks the body size, so a buggy client could trip the primary's assertion. In the negative
>    control above, the client retries the register after the view change, so the next primary
>    crashes too: one bad client took down two of three replicas. Should such requests be rejected
>    with `invalid_request_body`, in a separate PR first?

and, under "Negative controls on old code":

> - A client that writes a non-zero byte at `RegisterRequest` offset 16 crashes the base's primary
>   at `assert(stdx.zeroed(&register_request.reserved))` in `primary_prepare_register`. The official
>   0.17.9 binary crashes the same way.

These runs are the PR author's claims. They were not re-run here.

### Stated position on this class of input

- `c4f9c95de` (2026-07-10, from PR #3486) relaxed a similar assertion for `client=0`. Its message says
  '"misbehaving client sends valid-checksum garbage to server which causes server to crash" is not really in
  our fault model. But we already ignore some of these cases elsewhere, so to be consistent we do so here as
  well.' The changelog repeats this under `2304d2a`.
- PR #2771 keeps a deliberate crash on unknown commands: a client bit flip before the checksum "can kill a
  replica, but that should be fine, as replica will just restart".
- PR #1850 (2024, earlier than #2771): one maintainer first called crashing correct because the network is
  trusted; another answered "The fact that a malformed request can crash the server makes me nervous, even in
  a trusted network". The thread ends with "we _do_ want to drop connection, rather than panic in this case".
  #2771 later closed it by keeping the crash and making it explicit.
- PR #3773, on the size guard for `register`: "replica should handle them safely, even though we don't expect
  that branch to ever be reachable by a client."
- `2a17b92aa`, "Guard against malformed `.register` requests", added that size guard. It does not check the
  contents.
- Docs: "You should never allow untrusted users or services to interact with it directly"
  (`docs/coding/system-architecture.md:70`); messages may be "corrupted (in non-byzantine way)"
  (`docs/ARCHITECTURE.md:611-612`).

### Tests

`src/vsr/replica_test.zig:1675` covers a `register` request with no body. No test found for a full-size body
with nonzero bytes.

## Step 3: Known status

| Element of the finding | In PR #3945 |
|---|---|
| `primary_prepare_register` asserts the body is zero | yes, same function; covers both fields |
| Earlier validation checks only the size | yes, names `ignore_request_message` |
| Trigger: valid request with nonzero body bytes | yes |
| Consequence: the primary panics instead of rejecting | yes, and it adds the crash of the next primary |

Every element is already reported, so the novelty is KNOWN, not PARTIALLY KNOWN. The finding is
code-review-sourced, so the pre-filter applies: DROPPED.

Fix status is unfixed. The PR was not merged, and it did not change this code. The assertions were last
changed by `cd817bea8` (2025-03-20). No commit on any fetched branch since 2026-10-01 touches
`invalid_request_body` in `src/vsr/replica.zig`.

### Search coverage

Upstream issues and PRs in all states, 26 queries. They covered the function and type names, `malformed`,
`misbehaving client`, `byzantine client`, `invalid_request_body`, `reserved fields`, `denial of service` and
follow-ups after 2026-10-01. Also searched: commit messages and pickaxe history, `CHANGELOG.md`, `docs/`, and
published security advisories (none). Not searched: the maintainers' Slack and private forks. Raw responses
are in `search/`.

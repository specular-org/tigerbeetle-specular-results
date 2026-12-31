# CR-D-43: investigation record (evidence only)

Source: `aea893f0298328321d57015d84717082358c2d2d` (0.18.2 plus two commits). All paths are relative to
the source checkout. Upstream material is saved in `upstream/`.

## 1. Code audit

### What the documentation promises

| Where | Text |
|---|---|
| `src/clients/rust/src/lib.rs:491-492` (`create_transfers`; the same sentence at 408, 564, 639, 717, 742, 767, 792) | "If the operation returns a [`Error`], you can assume that none of the events were processed." |
| `src/clients/rust/src/lib.rs:1190-1193` (`enum Error`, which contains `ClientEvicted` and `ClientClosed`) | "Errors that occur prior to the server processing a batch of operations. When one of these is returned as a result of a transaction request, then all operations in the request can be assumed to have not been processed." |
| `docs/reference/sessions.md:43` | "After a session is evicted by the cluster, no future requests from that session will ever execute." |
| `docs/reference/sessions.md:68-69` | On why the client hides network errors: "surfacing these errors at the client/application level would be misleading. An error would imply that a request did not execute, when that is not known" |
| `docs/reference/sessions.md:94-97` | "If a client session is terminated and restarts, it is _not_ guaranteed to see the effects of updates for which the corresponding reply was _not_ received prior to the restart. Those updates may occur at any point in the future, or never. Handling application crash recovery safely requires using `id`s to idempotently retry events." |

The published crate documentation (docs.rs, 0.18.2) and upstream `main` carry the first two texts
today. The other clients map the same status to an error but say nothing about the outcome (checked: Go,
.NET, Java, Node, Python, Ruby, C).

### What the code does

1. `on_request` (`src/vsr/replica.zig:1940-1998`) accepts a request while its session exists, and
   prepares it or puts it in the request queue.
2. A `register` that commits into a full session table evicts the session with the oldest commit
   (`client_table_entry_create`, `:5746-5802`).
3. `commit_execute` (`:4920-4931`) prepares queued requests without checking the session again, and
   `execute_op` (`:5398-5608`) does not check it either. `client_table_entry_update` expects the case
   (`:5842-5843`): "If no entry exists, then the session must have been evicted while being prepared.
   We can still send the reply, the next request will receive an eviction message."
4. The request path keeps silent towards an evicted client whose request is still in the pipeline
   (`:6652-6662`, using `message_by_client`, `:12321-12333`, which covers prepares and queued requests).
5. The keepalive path does not make that check. `ignore_ping_client` (`:6069-6082`) answers
   `no_session` as soon as the session is gone. The notice overtakes the reply.
6. `tb_client` cancels the pending batch when the notice arrives (`context.zig:769-787`, `498-512`,
   `516-568`) and completes it with `client_evicted` (`:882`). The Rust client returns
   `Err(Error::ClientEvicted)` (`src/clients/rust/src/conversions.rs:45`).

A second path gives the same error without step 5: the request executes, the reply is lost with the
connection, the session is evicted before the client reconnects, and the request path answers the
repeated request with `no_session` (`:6679`).

`TooMuchData`, `InvalidOperation` and `InvalidDataSize` are different. They are raised by
`src/clients/c/tb_client/batch.zig:148-190` before anything is sent.

### Reachability

- Public entry point: any request method of any client. The keepalive is sent every 30 s by every client
  (`src/vsr/client.zig:175-179`).
- A full session table is the normal state of a long-running cluster: closing a client does not end its
  session, so each restarted process leaves one behind until eviction (upstream #3944 and #3946; the
  latter reports 145 evictions in a day on a development cluster, and no production outage).
- The evicted client must be the least recently used one and must have a request waiting at that moment.

### Safeguards

- None in the system. The replica sends the reply of the executed request to the evicted client, but the
  client has already completed the request with an error and closed the connection.
- In the application: repeating the transfer with the same `id`, or looking it up from a new client. The
  general documentation recommends the first (`docs/coding/reliable-transaction-submission.md`). The Rust
  documentation says that neither is needed.

### Trigger scenario

A client has been idle, so its session is the least recently used one. It submits a transfer, which waits
in the replica's queue behind other requests. A new client's registration, ahead of it in the queue,
commits and evicts the session. The client's keepalive arrives before the transfer executes.

## 2. Developer knowledge

- **Rust promise.** Added with the API documentation in `8dacf25f3` (2025-06-15, PR #2993, merged
  2025-08-07): "the caller should assume that none of the submitted events were processed". Reworded in
  `56a708649` (2026-08-05). None of the review comments on #2679, #2993, #3392, #3508 and #3572
  questions it.
- **Keepalive path.** Added by `2b2753992`, PR #3769 (merged 2026-06-01, release 0.17.6). The motivation is
  "an idle client that has been evicted just lingers around holding a connection slot at the replicas,
  without sending any requests to the cluster". The review does not mention a client with a request
  pending. Before that change, a client with a pending request could only learn of the eviction from the
  request path, which waits.
- **Code comment** `replica.zig:5842-5843`: from `8f6eebf27` (2021-07-21). The intended order is reply
  first, eviction message at the next request.
- **sessions.md:43 and :94-97**: both from `305fbbbee` (2022-11-03, #222).
- **Tests.** `src/vsr/replica_test.zig:1720-1824` cover the eviction notices for a request and for a
  keepalive, but no client with a request pending. The Rust test `client_evicted`
  (`src/clients/rust/tests/tests.rs:1264`) only submits requests after the eviction. The simulator allows
  for the case: `src/testing/cluster.zig:978-981` counts requests of evicted clients, and
  `src/state_machine/workload.zig:399-402` allows a permanent gap (PR #2174, merged 2024-08-05: "the client may be
  evicted before a reply arrives").
- **PR #2484** (merged 2024-11-18): "any in-flight (or future) packets fail with
  `PacketStatus.ClientEvicted`". It does not say whether they execute.
- **PR #3946** (closed unmerged, 2026): notes, for a different purpose, that "a request popped from the
  request queue is prepared without re-checking its session".

## 3. Prior reports

Searched in `tigerbeetle/tigerbeetle`, issues and pull requests in any state: evicted, eviction, evict,
no_session, "session evicted", "client session", ClientEvicted, "client evicted retry", "none of the events
were processed", "you can assume that none of the events", "assumed to have not been processed", "rust
client", "rust client docs", "indefinite error", "ambiguous result eviction", and everything created since
2026-10-15. Two web searches and the Jepsen report on 0.16.11 were also checked. One query, for the exact
text `Err(ClientEvicted)`, failed; `ClientEvicted` covers it.

- No report says that the error can be returned for a request that executes.
- #3944, #3945: which session should be evicted. #3769: notify idle clients sooner. #2484, #3373, #3485,
  #3754: crashes and shutdown of the client library on eviction. #206: a request that timed out may
  still execute (2022, general question).
- `specular findings lookup`: no earlier record.

Known: a request whose session is evicted while it is pending still executes (`replica.zig:5842`,
`sessions.md:94-97`). Not on record: the client is told `ClientEvicted` first, or after the execution, and
the Rust documentation defines that error as "not processed".

Novelty: PARTIALLY KNOWN. The code-review x known drop does not apply.

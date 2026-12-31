# Confirmed bugs — tigerbeetle

Specular confirmed 48 bugs (19 Critical, 21 High, 7 Medium, 1 Low) in this revision.

| Bug | What happens | Reproduction | Severity | Likelihood | Why it matters |
|---|---|---|---|---|---|
| [Bug 1](#bug-1-an-acknowledged-transfer-disappears-from-the-whole-cluster-when-a-replica-that-lost-one-wal-write-restarts-twice) | An acknowledged transfer disappears cluster-wide after one replica loses a disk write and restarts twice | [State injection](<repro/test_bugMC-1_committed_transfer_lost.py>) | Critical | Low | An acknowledged transfer disappears from every replica for good when one replica loses a single log write and then restarts twice while the primary is away. The cluster keeps serving without any error, so committed data is lost silently. |
| [Bug 2](#bug-2-after-a-power-loss-during-writes-a-cluster-with-healthy-disks-never-elects-a-primary-again-and-a-single-replica-refuses-to-start) | A power loss during writes can leave a healthy cluster permanently without a primary | [Public API](<repro/test_bugMC-2_disk.c>) | Critical | Medium | A power loss during writes can leave healthy replicas unable to elect a primary, and starting them again does not help. The whole cluster then stays out of service permanently, although no acknowledged data is lost. |
| [Bug 3](#bug-3-cluster-stays-unavailable-after-a-power-loss-that-tears-one-prepare-below-a-newer-intact-one-on-two-of-three-replicas) | A power loss that tears the same large write on two of three replicas stops the cluster for good | [Public API](<repro/test_bugMC-3_powerloss.py>) | Critical | Medium | When a power loss leaves the same log entry half-written below an intact newer one on two of three replicas, no primary is ever elected. Every request hangs, and repair, retries and restarts do not restore service. |
| [Bug 4](#bug-4-a-torn-write-in-a-data-files-first-log-cycle-can-leave-the-whole-cluster-without-a-primary-and-a-single-replica-unable-to-start-again) | A power loss within a data file's first thousand or so operations can leave the cluster without a primary | [Public API](<repro/test_bugMC-4_torn_prepare_first_log_cycle.py>) | Critical | Medium | A write torn by a power loss during a data file's first log cycle keeps replicas from voting, so the cluster cannot elect a primary even with all replicas running. Committed data stays on disk but is unreachable, and restarts do not help. |
| [Bug 5](#bug-5-connected-view-change-quorum-never-elects-a-primary-after-a-replica-crashes-between-the-two-wal-writes-of-a-re-prepared-op) | A crash between two log writes can leave a connected majority unable to replace a lost primary | [Public API](<repro/test_bugMC-5_crashpoint.c>) | Critical | Low | After one replica crashes between two log writes and the primary is lost, a connected majority with undamaged disks never elects a new primary. All requests hang until the lost machine returns with its old data file. |
| [Bug 6](#bug-6-an-acknowledged-transfer-disappears-when-tigerbeetle-recover-rebuilds-a-replica-in-a-lower-view-than-one-its-lost-predecessor-had-already-voted-for) | Rebuilding a lost replica can erase an acknowledged transfer in clusters of five or six replicas | [Controlled timing](<repro/test_bugMC-6_recover_forgotten_vote.py>) | Critical | Low | After a lost replica is rebuilt with the documented recover command, a previously isolated replica can take over without a transfer that was already acknowledged. The transfer is gone from the whole cluster permanently, which breaks the core durability promise. |
| [Bug 7](#bug-7-a-client-waits-forever-for-its-reply-after-the-loss-of-one-replica-because-a-synced-replica-acknowledged-a-checkpoint-without-the-client-replies) | A client can wait forever for its reply after one replica is lost | [Controlled timing](<repro/test_bugMC-7_reply_lost_with_one_replica.py>) | High | Low | A client's call never returns although its transfer was committed, because no surviving replica holds the reply after a sync and the loss of one replica. Only that client is stuck; others are served and no transfer is lost. |
| [Bug 8](#bug-8-client-waits-forever-for-its-reply-because-one-unobtainable-reply-in-a-lower-slot-blocks-the-repair-of-all-other-client-replies) | One damaged stored reply can keep an unrelated client waiting forever for its own | [State injection](<repro/test_bugMC-8_reply_repair_blocked.py>) | High | Low | One unreadable stored reply keeps lagging replicas from fetching any later reply, so another client can wait forever for a request that was committed. The harm is limited to clients still awaiting an answer, which must be restarted without learning the result. |
| [Bug 9](#bug-9-replica-panics-after-a-state-sync-when-it-is-asked-for-a-reply-that-it-is-still-writing-to-disk) | A replica catching up after an outage can crash when asked for a reply it is still writing | [Public API](<repro/test_bugMC-9_sync_reply_write.sh>) | High | Low | A replica that is catching up after an outage crashes when a peer or client requests a reply it is still writing. It stays down until restarted, which costs redundancy, but a restart recovers it and no data is lost. |
| [Bug 10](#bug-10-two-of-three-replicas-can-never-elect-a-primary-after-a-state-synced-replica-loses-power-with-a-checkpoint-block-unwritten-and-the-primary-is-lost) | Two of three replicas can never elect a primary if a freshly synced one loses power and the primary is lost | [Controlled timing](<repro/test_bugMC-10_sync_vouches_before_written.sh>) | Critical | Low | If a freshly synced replica loses power before a checkpoint block reaches its disk and the primary is then lost, the two remaining replicas can never elect a primary. Service stops until the lost primary returns with its data file. |
| [Bug 11](#bug-11-a-client-is-told-that-its-session-was-evicted-although-the-session-is-alive-when-a-partition-leaves-it-in-contact-with-a-replaced-primary) | A client with a live session is told it was evicted after a partition, in clusters of four or more replicas | [Public API](<repro/test_bugMC-11_live_session_evicted.py>) | High | Low | A client in contact with a replaced primary is told that its session was evicted although it is alive, and the cluster still executes the request. That client stays unusable and a careless retry could duplicate work, but server data is unaffected. |
| [Bug 12](#bug-12-new-clients-are-evicted-as-too-new-by-an-old-primary-that-was-cut-off-during-an-upgrade-although-the-cluster-already-runs-their-release) | New clients are rejected as too new by an old primary cut off during an upgrade | [Public API](<repro/test_bugMC-12_stale_primary_evicts_upgraded_client.py>) | High | Medium | During an upgrade, an old primary cut off from its peers rejects new clients as too new although the cluster already runs their release. Each rejected client fails until the application creates a new one; clients that already know the new primary are unaffected. |
| [Bug 13](#bug-13-pending-transfers-expire-early-and-cluster-timestamps-stay-wrong-when-the-primarys-wall-clock-is-ahead) | Pending transfers expire early and timestamps stay wrong when the primary's clock is ahead | [Public API](<repro/test_bugMC-13_pulse_clock.py>) | Critical | Medium | When the primary's wall clock runs ahead, the whole cluster adopts the wrong time: pending transfers expire early, releasing reserved funds, and new records carry wrong timestamps. Correcting the clock, failing over or restarting does not undo it. |
| [Bug 14](#bug-14-expiring-pending-transfers-keep-a-primary-without-a-synchronized-clock-in-office-and-no-client-request-is-served) | Expiring pending transfers keep a primary without a synchronized clock in office, and no client request is served | [Public API](<repro/test_bugMC-14_pulse_keeps_primary.py>) | Critical | Medium | While pending transfers keep expiring, a primary that lost its synchronized clock stays in office and drops every client request. The whole cluster is out of service for minutes or longer although a healthy backup could take over within seconds. |
| [Bug 15](#bug-15-when-the-primarys-disk-hangs-the-cluster-stops-answering-clients-and-no-other-replica-takes-over-until-the-disk-recovers-or-the-primary-is-killed) | A hung disk on the primary stops the whole cluster, and no other replica takes over | [Public API](<repro/test_bugMC-15_hung_primary_disk.py>) | Critical | Medium | When the primary's disk stops completing I/O without reporting an error, the primary keeps its role and nearly all clients hang. Healthy replicas never take over, so the cluster is out of service until the disk recovers or someone kills the primary. |
| [Bug 16](#bug-16-cluster-stays-unavailable-when-client-requests-cannot-reach-the-primary-but-its-heartbeats-still-arrive) | The cluster stays unavailable when client requests cannot reach the primary but its heartbeats still arrive | [Public API](<repro/test_bugMC-16_primary_keeps_role.py>) | Critical | Medium | If client requests are lost on the way to the primary while its heartbeats still arrive, backups never replace it. Client calls hang for as long as the network fault lasts, although a healthy majority could take over within seconds. |
| [Bug 17](#bug-17-cluster-goes-down-when-the-primary-crashes-while-a-backup-in-recovering_head-has-no-link-to-that-primary) | The cluster goes down when the primary crashes while a recovering backup has no link to it | [Controlled timing](<repro/test_bugMC-17_recovering_head_primary_link.py>) | Critical | Low | If the primary crashes while a restarted backup is still waiting for it over a broken link, enough connected replicas remain but none becomes primary. All requests hang until the crashed primary returns with its data file; repairing the link does not help. |
| [Bug 18](#bug-18-a-cluster-upgrades-without-a-replica-that-was-stopped-and-rolled-back-to-the-old-release-and-that-replica-can-then-no-longer-start) | A cluster can upgrade without a rolled-back replica, which then can no longer start | [Public API](<repro/test_bugMC-18_upgrade_counts_stopped_replica.py>) | High | Medium | The cluster upgrades without a replica that was stopped and rolled back, and that replica then panics at every start. The cluster loses its spare, or in a two-replica setup its service, until an operator installs the new release there. |
| [Bug 19](#bug-19-a-replica-rebuilt-with-tigerbeetle-recover-after-an-early-cluster-upgrade-panics-on-every-start-until-the-clusters-third-checkpoint) | A replica rebuilt after an early cluster upgrade crashes on every start until the cluster has processed about 2,900 requests | [Public API](<repro/test_bugCR-D-6_recover_after_upgrade.py>) | High | Medium | A replica rebuilt with the documented recover command crashes at every start although the command reported success. The cluster keeps serving without a spare until it has processed about 2,900 requests; losing a second replica before then stops it. |
| [Bug 20](#bug-20-on-macos-a-cluster-permanently-stops-answering-requests-after-losing-one-machine-if-a-freshly-synced-replica-lost-power-just-after-acknowledging-blocks-it-had-not-flushed) | On macOS, a cluster can stop for good if a freshly synced replica loses power and another machine is lost | [State injection](<repro/test_bugCR-D-11_unflushed_sync_ack.sh>) | Critical | Low | On macOS, a freshly synced replica vouches for blocks it has not flushed; if it loses power and another machine is then lost, the remaining replicas stop committing for good. Every request hangs, and no replacement replica can join. |
| [Bug 21](#bug-21-a-replica-that-state-syncs-to-a-checkpoint-equal-to-its-newest-logged-op-panics-on-every-later-start-even-after-a-routine-upgrade) | A replica that syncs to a checkpoint equal to its newest log entry crashes on every later start | [Public API](<repro/test_bugCR-D-12_sync_head_checkpoint.py>) | High | Low | A replica that resyncs to a checkpoint matching its newest log entry panics at every later start, even after a routine upgrade. The cluster keeps serving but has no spare until an operator rebuilds that replica's data file. |
| [Bug 22](#bug-22-a-healthy-idle-primary-steps-down-10-s-after-it-dropped-a-request-although-its-clock-has-synchronized-since) | A healthy idle primary steps down 10 s after dropping a request, delaying clients if the next replica is down | [Public API](<repro/test_bugCR-D-17_idle_primary_abdicates.py>) | Medium | Low | After dropping one early request, an idle primary steps down ten seconds later although it could serve again. If the next replica is down, clients wait about five seconds for a new primary; the cluster then recovers by itself with no data affected. |
| [Bug 23](#bug-23-failover-after-a-primary-crash-can-take-over-10-s-longer-while-an-older-replaced-primary-keeps-resending-a-prepare) | Failover can take over 10 s longer while an older, replaced primary keeps resending a message | [Public API](<repro/test_bugCR-D-21_stale_prepare_delays_failover.py>) | Medium | Low | After a primary crash, messages resent by an older, replaced primary keep backups from noticing the crash, so clients can wait more than ten seconds longer for service. The delay ends by itself and no data is affected. |
| [Bug 24](#bug-24-replica-with-a-smaller---limit-storage-panics-when-a-peer-requests-a-block-beyond-that-limit) | A replica with a smaller storage limit than its peers crashes when asked for a block beyond it | [Public API](<repro/test_bugCR-D-25_out_of_range_block_request.py>) | Medium | Low | A replica with a smaller storage limit than its peers aborts when one of them requests a block beyond it, which can delay an election by about ten seconds. In the tested case it would soon have stopped at its own limit anyway, so the added harm is limited. |
| [Bug 25](#bug-25-aof-recover-silently-loses-or-alters-acknowledged-transfers-that-relied-on-a-pending-transfer-having-expired) | Recovery from the experimental append-only log silently loses or alters transfers that relied on an expired pending transfer | [Public API](<repro/test_bugCR-D-27_aof_recover_skips_expiry.py>) | Critical | Medium | Rebuilding a cluster from its append-only log silently drops or shrinks acknowledged transfers that relied on an expired pending one, leaving balances wrong while the tool reports success. The recovered cluster never corrects this, although the log itself stays intact. |
| [Bug 26](#bug-26-aof-merge-aborts-when-the-merged-log-has-more-than-1024-entries-so-longer-logs-cannot-be-prepared-for-recovery) | Merging experimental append-only logs aborts once the result would exceed 1,024 entries | [Public API](<repro/test_bugCR-D-28_aof_merge_aborts.py>) | High | Medium | The documented tool for preparing append-only logs aborts on any merge above 1,024 entries, so operators cannot use it to rebuild a cluster from a restarted replica's log. The failure is visible and the original logs stay intact. |
| [Bug 27](#bug-27-aof-merge-drops-all-later-entries-of-a-file-after-one-damaged-size-field-and-exits-with-code-0) | Merging experimental append-only logs silently drops all entries after one damaged size field | [Public API](<repro/test_bugCR-D-29_aof_merge_drops_tail.py>) | Critical | Low | Merging append-only logs silently drops every entry after one damaged size field and still reports success. A cluster rebuilt from the result lacks acknowledged transfers without any warning, although the untouched input files would still contain them. |
| [Bug 28](#bug-28-aof-recover-aborts-on-a-log-with-clients-of-two-releases-and-a-second-run-hangs-or-leaves-a-cluster-that-cannot-start) | Recovery from the experimental append-only log fails if clients of two releases wrote to it | [Public API](<repro/test_bugCR-D-30_aof_recover_two_releases.py>) | High | Medium | Rebuilding a cluster from an append-only log with clients of two releases aborts partway, and further attempts can hang or leave replicas that panic at every start. The operator cannot restore the cluster this way, but the original log stays undamaged. |
| [Bug 29](#bug-29-a-running-replica-aborts-when-the-file-at-its-binary-path-is-64-mib-or-larger-instead-of-rejecting-it) | A running replica aborts when its binary is replaced by a file of 64 MiB or more | [Public API](<repro/test_bugCR-D-31_oversized_binary_aborts_replica.py>) | Critical | Low | A running replica aborts when its binary is replaced by a file of 64 MiB or more, instead of rejecting it. Rolling such a file out to every machine, as an upgrade does, stops the whole cluster until an operator restores a good binary; no data is lost. |
| [Bug 30](#bug-30-after-a-client-is-evicted-queued-requests-never-complete-and-the-next-request-aborts-the-application) | After a client is evicted, its queued requests hang and the next one aborts the application | [Public API](<repro/test_bugCR-D-32_evicted_client.py>) | High | Medium | When the server evicts a client, requests queued behind the current one never complete, and the next request aborts the whole application. The harm is confined to that application, which has to restart; the queued requests were never executed. |
| [Bug 31](#bug-31-tb_client_deinit-hangs-forever-when-a-client-is-closed-while-its-io-thread-is-picking-up-a-request) | Closing a client while a request is being picked up can hang forever | [Public API](<repro/test_bugCR-D-33_JavaClient.java>) | High | Medium | Closing a client just as its background thread picks up a request blocks the calling thread forever, and the request never completes. Only killing the process ends the hang, but the harm stays within that one application. |
| [Bug 32](#bug-32-tb_client_init-aborts-the-host-application-when-its-io-thread-cannot-start-instead-of-returning-tb_init_system_resources) | Creating a client at the application's thread limit aborts the application instead of returning an error | [Public API](<repro/test_bugCR-D-34_thread_limit_aborts_client_init.sh>) | High | Medium | Creating a client while the application is at its thread limit kills the whole host process instead of returning the documented error. The application cannot catch this and loses unrelated work, but the damage is confined to that process, which must be restarted. |
| [Bug 33](#bug-33-the-client-aborts-its-host-process-when-it-cannot-create-a-socket-for-example-when-the-application-is-out-of-file-descriptors) | The client aborts its application when it cannot open a socket, for example when out of file descriptors | [Public API](<repro/test_bugCR-D-35_socket_failure_aborts_client.py>) | High | Medium | When the client cannot open a socket, for example because the application is out of file descriptors, it aborts the whole host process instead of retrying. The application cannot catch this and must be restarted; the harm is confined to that process. |
| [Bug 34](#bug-34-a-returning-replica-can-stay-locked-out-for-up-to-about-30-s-when-clients-fill-every-connection-slot-of-another-replica) | A returning replica can stay locked out for up to about 30 s when clients fill every connection slot | [Public API](<repro/test_bugCR-D-36_replica_lockout.py>) | Medium | Medium | A restarted replica can wait up to about 30 seconds to rejoin because clients occupy every connection slot of another replica. If it is needed for a quorum, all requests wait that long, but the lockout then ends by itself. |
| [Bug 35](#bug-35-after-a-network-outage-ends-clients-can-wait-up-to-about-10-s-for-the-primary-to-resend-the-next-lost-prepare-instead-of-250-ms) | After a network outage ends, clients can wait up to about 10 s for a lost message to be resent | [Public API](<repro/test_bugCR-D-37_backed_off_prepare_timeout.py>) | Medium | Medium | After a network outage ends, the primary can wait up to about ten seconds before resending the next lost message, and no client gets a reply meanwhile. The stall ends by itself, and no data is lost or wrong. |
| [Bug 36](#bug-36-clients-wait-for-seconds-on-a-fast-network-because-lost-prepares-are-resent-620-ms-apart-when-the-primary-reaches-just-enough-replicas-for-a-quorum) | Lost messages are resent too slowly when the primary reaches only the minimum quorum, delaying clients for seconds | [Public API](<repro/test_bugCR-D-38_rtt_never_measured.py>) | Medium | Medium | When the primary reaches only the minimum quorum, lost messages are resent far too slowly, so clients wait seconds on a fast network and throughput under load drops noticeably. All requests still succeed in the end. |
| [Bug 37](#bug-37-the-simulator-reports-a-stuck-cluster-as-passed-when-it-takes-a-client-reply-for-lost-that-the-core-replicas-still-have) | The simulator can report a stuck cluster as passed when it wrongly takes a client reply for lost | [Public API](<repro/test_bugCR-D-39_false_lost_reply.sh>) | Medium | Medium | The simulator can report a stuck cluster as passed, so developers and automated checks may miss a real liveness bug in replica code. Production behaviour is unaffected, and other simulator runs can still expose the same bug. |
| [Bug 38](#bug-38-a-transfer-executes-after-the-rust-clients-create_transfers-returned-errclientevicted-documented-as-not-processed-when-the-client-is-evicted-with-the-request-pending) | A transfer can execute after the Rust client reported it as not processed because of an eviction | [Public API](<repro/test_bugCR-D-43_evicted_inflight_request.py>) | High | Low | A Rust application is told that a transfer was not processed, and the transfer then executes anyway. An application that trusts this and pays again debits the payer twice; the wrong entry is permanent but confined to the affected transfers. |
| [Bug 39](#bug-39-a-healthy-replica-stops-when-a-larger-cluster-with-the-same-cluster-id-sends-it-a-prepare) | A healthy replica crashes when a larger cluster with the same cluster ID sends it log data | [Public API](<repro/test_bugCR-D-44_foreign_prepare_stops_replica.py>) | High | Low | A healthy replica aborts when a larger cluster with the same cluster ID sends it a log entry, and again after every restart while that cluster writes. A single-replica cluster stays down meanwhile, but no data loss was seen. |
| [Bug 40](#bug-40-restarting-a-replica-whose-data-file-is-a-block-device-fails-with-devicebusy-when-the-old-process-still-had-io-in-flight) | Restarting a replica on a block device can fail while the old process's disk I/O is still in flight | [Public API](<repro/test_bugCR-D-49_block_device_restart.py>) | High | Medium | Restarting a replica that stores its data on a block device can fail at once because the old process still has I/O in flight. Under the documented service setup it stays down, without telling the operator, until someone starts it again. |
| [Bug 41](#bug-41-a-replica-with-a-slow-disk-panics-while-serving-a-restarted-peer-because-its-message-pool-counts-one-connection-fewer-than-its-message-bus) | A replica with a slow disk can crash while serving a restarted peer in a two-replica cluster | [Controlled timing](<repro/test_bugCR-D-50_message_pool_exhaustion.zig>) | High | Low | A replica with a slow disk runs out of message buffers and panics while serving a restarted peer. In the affected two-replica clusters this stops all commits until the process is started again; no data loss is known. |
| [Bug 42](#bug-42-acknowledged-transfers-can-be-lost-after-a-replica-restarts-and-its-superblock-repair-writes-silently-fail) | Acknowledged transfers can be lost after a replica restarts and its disk silently drops the repair writes | [State injection](<repro/test_bugCR-D-51_unverified_superblock_repair.py>) | Critical | Low | If a restarted replica's repair writes silently fail and another copy later goes bad, the replica returns to an older state and the cluster loses transfers it had acknowledged. The loss is permanent, and no error reveals it. |
| [Bug 43](#bug-43-one-temporary-disk-write-error-stops-the-replica-and-it-stays-down-until-something-restarts-it) | One temporary disk write error stops a replica until something restarts it | [Public API](<repro/test_bugCR-D-53_write_error_panic.py>) | High | Medium | One temporary write error on the data file stops the replica even if the storage recovers at once. A single-replica service stays down until something restarts it, and a replicated cluster loses its spare; no data was lost. |
| [Bug 44](#bug-44-two-replicas-stay-disconnected-and-the-cluster-can-stop-serving-when-only-the-lower-numbered-one-cannot-open-connections) | Two replicas stay disconnected, and the cluster can stop, when only the lower-numbered one cannot open connections | [Public API](<repro/test_bugCR-D-54_one_way_dial.py>) | Critical | Medium | If only the lower-numbered of two replicas cannot open connections, the pair never links up, although the other direction works. When that pair is needed for a quorum, the whole cluster stops serving, and retries or restarts do not help. |
| [Bug 45](#bug-45-windows-a-replica-panics-when-it-reads-a-bad-sector-in-its-data-file-instead-of-repairing-the-sector-from-another-replica) | On Windows, a replica crashes on a bad disk sector instead of repairing it from another replica | [Public API](<repro/test_bugCR-D-55_windows_bad_sector.py>) | High | Medium | On Windows, reading one bad disk sector kills the replica instead of triggering repair from its peers, and restarts fail again at the same sector. The cluster keeps serving without a spare until an operator steps in; no data loss was seen. |
| [Bug 46](#bug-46-macos-a-replica-aborts-when-the-statsd-host-it-sends-metrics-to-is-offline) | On macOS, a replica aborts when the remote host it sends metrics to is offline | [Public API](<repro/test_bugCR-D-56_statsd_host_offline_abort.py>) | High | Low | On macOS, a replica that sends metrics to another machine aborts when that machine is offline, and again after a restart while it stays offline. Its clients lose their connection, but the data file stays usable, so the harm is a bounded outage. |
| [Bug 47](#bug-47-replicas-of-a-new-cluster-panic-at-op-960-or-at-the-first-automatic-upgrade-if-their-data-files-were-formatted-by-different-releases) | Replicas of a new cluster crash at operation 960 or the first upgrade if different releases formatted their files | [Public API](<repro/test_bugCR-D-58_mixed_format_release.py>) | Critical | Medium | A new cluster whose data files were formatted by different releases accepts writes without warning, then its replicas panic at operation 960 or at the first automatic upgrade. The whole cluster can stop for good, because restarts fail the same way. |
| [Bug 48](#bug-48-the-simulator-aborts-instead-of-reporting-a-stuck-cluster-when-no-remaining-replica-knows-the-header-of-a-lost-log-entry) | The simulator aborts instead of reporting a stuck cluster when no remaining replica can identify a lost log entry | [Controlled timing](<repro/test_bugCR-D-60_lost_op_aborts_diagnosis.py>) | Low | Low | The simulator aborts with a misleading trace where it should explain a correctly stuck cluster and pass. Only people running the simulator see this false alarm; servers and stored data are not affected. |

## Bug 1: An acknowledged transfer disappears from the whole cluster when a replica that lost one WAL write restarts twice

**Prior report** · [#2677](<https://github.com/tigerbeetle/tigerbeetle/pull/2677>) · Partly reported

**Already known** · the maintainers describe the hazard that a replica forgets a faulty slot and then nacks it, and a PR comment names it for two storage faults on one slot

**New here** · since PR #2653 the protection no longer works, so one lost write and two restarts are enough to truncate a committed op

**Likelihood** · Low · Needs an unusual combination: a disk silently loses one of the newest log writes, and that replica restarts twice while the primary stays unreachable.

**Limits** · The lost write was injected by restoring the old bytes on disk; only three-replica clusters were tested

**Location**: src/vsr/journal.zig:1292

### Impact

Clients that received `created` for a transfer later get `No transfers were found.` The transfer is gone from all three replicas for good. The cluster keeps serving requests and reports no error.

- **Needed fault:** one lost prepare write on one replica, plus an outage of the primary while that replica restarts twice. A lost or misdirected write on one replica is a fault TigerBeetle says it tolerates (`docs/concepts/safety.md:59-75`). With healthy disks nothing was lost.
- **Second effect:** if the old primary was only suspended, it aborts when it returns, because the new log contradicts ops it has already committed. This happened in 7 of 7 such runs.
- **Affected versions:** reproduced with 3 replicas on commit `aea893f029`, the head of upstream `main` on 2026-12-24. By the history, the defect arrived with release 0.16.25. I did not run older releases or other cluster sizes.

### Trigger scenario

There are three replicas: P (primary), B (the next primary) and N (the other backup).

1. N is down. Several clients create transfers at the same time, and P and B prepare ops 16-23.
2. B acknowledges op 16, but its disk loses that prepare write. P commits op 16 and the client receives `created`.
3. B crashes when later prepares of the burst are on disk but their redundant headers are not. P goes down too.
4. N and B start. B sees that slot 16 is faulty and does not nack op 16, so the view change waits for P. This is correct. During the same recovery, however, B writes a valid "empty slot" header for slot 16.
5. B restarts again. Slot 16 now looks as if it was never used, so B nacks op 16. N never received it. Two nacks truncate the op, and B becomes primary.
6. P returns and adopts the new log.

Two conditions limit this:
- The op must be in the last pipeline before the crash. A later intact header on B with `commit` at or above the op protects it.
- P must stay unreachable until the view change after the second restart. Otherwise B fetches the missing prepare.

The same loss occurs after the log has wrapped (more than 1024 ops). The slot then falls back to the op from the previous cycle.

### Root cause

1. `recover_slot` handles the faulty slot correctly. It sets the checksum of the in-memory redundant header to 0 so that the slot stays faulty across restarts (`src/vsr/journal.zig:1572-1575`).
2. `recover_slots` then copies `journal.headers` over all of `headers_redundant` (`src/vsr/journal.zig:1292-1297`). For a faulty slot that is a valid reserved header, so the mark is lost.
3. `header_sector` writes an invalid header only if the checksum is 0 (`src/vsr/journal.zig:2143-2163`). The next write to that 16-header sector therefore stores a valid reserved header. `recover_fix` can do this within the same recovery.
4. The next recovery finds a reserved header and a reserved prepare, which is case `@L`: clean. In a wrapped log it is case `@G`, which loads the old op as clean.
5. `send_join_view` nacks a prepare that is missing and not faulty (`src/vsr/replica.zig:8876-8880`). `quorum_headers` truncates on two nacks (`src/vsr/replica.zig:11990-11995`).

The comment at `src/vsr/journal.zig:1176-1197` describes this hazard and says faulty slots are written as invalid to prevent it. PR #2653 removed the `faulty.bit(slot)` test from `header_sector`, which left only the checksum mark, and the older bulk copy erases that mark. The assertion at `src/vsr/journal.zig:1690` expects the copied state, so nothing fires.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 0/4 |
| Controlled timing | 0/7 |
| State injection | 21/21 |

The test runs an unmodified ReleaseSafe server binary as a real three-replica cluster on localhost, with `tigerbeetle repl` sessions as clients. The only injected step is the lost write: B's slot gets back the exact bytes it held before the write.

The 21 state-injection trials are 9 plain, 6 with a wrapped log and 6 with a suspended primary. One of the plain trials ran on ext4 with direct I/O.

Test: `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugMC-1_committed_transfer_lost.py`

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/MC-1/run
timeout -k 8 110 python3 -I /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugMC-1_committed_transfer_lost.py --logs $PWD/final1 < /dev/null > final1.out 2>&1
```

Key lines from `final1.out`:

```
[lost_write   9.7s] op X = 16 is transfer 1349547509862000921553063032551; its client received { "timestamp": "1798108690707868615", "status": "tigerbeetle.CreateTransferStatus.created" }
[lost_write   9.7s] STORAGE FAULT: B's write of prepare 16 is lost. The slot holds what it held before: op=16 operation=reserved view=0 commit=0 checksum=97562055d7756973fe3b90a52657317d
[lost_write  21.3s] FIRST RESTART of B. N is back, P is down
[lost_write  21.3s]   B journal recovery: slot=0016 label=@K decision=vsr
[lost_write  21.3s]   B disk, header  16: VALID reserved header, identical to a freshly formatted slot
[lost_write  21.3s]   votes on op 16: replica 0 (head op 15): log ends before op X = implicit nack, replica 2 (head op 23): nack=false present=false type=blank
[lost_write  23.7s] SECOND RESTART of B. P is still down
[lost_write  23.7s]   B journal recovery: slot=0016 label=@L decision=nil
[lost_write  23.7s]   replica 2: transition_to_normal_from_view_change_status: view=2..2 primary
[lost_write  23.7s]   votes on op 16: replica 0 (head op 15): log ends before op X = implicit nack, replica 2 (head op 23): nack=true present=false type=blank
[lost_write  27.7s] P IS BACK, all three replicas have the same op in slot X
[lost_write  28.6s]   lookup_transfers id=1349547509862000921553063032551: No transfers were found.
[lost_write  30.3s]   acknowledged: ops [16, 17], lost: ops [16, 17]; account 1 debits_posted=0 (each transfer has amount=10)
[lost_write  30.4s] RESULT: the acknowledged transfer IS LOST
```

- **Expected:** after the second restart B still treats slot 16 as faulty, sends no nack, and the cluster waits for P.
- **Observed:** B nacks op 16, and the cluster continues without it.
- **Control, one restart only:** same lost write, 0 of 7 lost.
- **Control, no header write between the two restarts:** same lost write, 0 of 7 lost.

### Suggested fix

Remove the bulk copy, because `recover_slot` has already set every redundant header. Then relax the assertion that expects the copy:

```diff
@@ recover_slots
-            stdx.copy_disjoint(
-                .exact,
-                Header.Prepare,
-                journal.headers_redundant,
-                journal.headers,
-            );
@@ recover_done
-                assert(std.meta.eql(header.*, journal.headers_redundant[index]));
+                if (journal.faulty.bit(Slot{ .index = index })) {
+                    assert(journal.headers_redundant[index].checksum == 0);
+                } else {
+                    assert(std.meta.eql(header.*, journal.headers_redundant[index]));
+                }
```

The full patch, including a new regression test, is `confirmation/MC-1/fix.patch`. It is applied but not committed in the isolated worktree. I tested it:

- **New unit test:** without the fix it fails at the first assertion after the second restart (`replica_test.zig:756`). With the fix it passes.
- **Existing tests:** all 105 tests matching `Cluster:`, `journal`, `Journal` and `vsr` pass, as do the project's `tidy` checks. I did not run the full unit test suite.
- **End-to-end script on a patched server:** one run of all seven scenarios, no transfer lost. The slot stayed faulty after the second restart and was repaired once P returned.
- **Simulator:** 29 of 30 seeds passed. Seed 2002 was still running after 170 s. After 100 s its log was identical to the unpatched simulator's, so it is slow for reasons unrelated to the patch.

With the fix, the cluster stays unavailable until P returns, as it already does after the first restart.

**Reproduction test** · [committed_transfer_lost.py](<repro/test_bugMC-1_committed_transfer_lost.py>)

## Bug 2: After a power loss during writes, a cluster with healthy disks never elects a primary again, and a single replica refuses to start

**Prior report** · [#2345](<https://github.com/tigerbeetle/tigerbeetle/pull/2345#issuecomment-2375297161>) · Partly reported

**Already known** · a reserved redundant header next to a corrupt prepare makes torn-write detection give up, attributed to a slot that was already corrupt at an earlier start

**New here** · ordinary, never acknowledged ops reach that state on healthy disks with one power loss, and it permanently blocks a cluster or a single replica

**Likelihood** · Medium · Needs one power loss that hits at least two of three replicas while log writes are in flight; nothing else has to go wrong.

**Limits** · The disk and power loss were emulated, so production frequency is unknown

**Location**: `src/vsr/journal.zig:1455`

### Impact

- **Three replicas:** power returns, and every process, disk and link works. If at least two replicas were writing an op when power failed, the cluster may never elect a primary, and clients get no reply.
- **One replica:** `tigerbeetle start` exits with `error: WALCorrupt`.
- **It does not recover:** all 20 stuck three-replica clusters that I started a second time stayed stuck, as did all 12 single replicas. `tigerbeetle recover` never completed (0/5).
- **No acknowledged data is lost.** A patched binary opened copies of the same disks in 37 of 37 cases.

A multi-replica outage needs a power loss that hits at least two of three replicas at about the same time. If only one is affected, the other two usually heal it, but not always.

### Trigger scenario

Tested version: 0.18.2 (`aea893f02`). `journal.zig` is byte-identical to upstream `main`, so this is unfixed.

**New log (first 1024 ops):** any prepare torn by the power loss is enough, even with a single client.

**Log that has wrapped:** the torn op must share a 16-header sector with an op that was written while the torn one was queued. Example from replica 0 in trial 000 of `final`:

| Time | Event |
|---|---|
| −110.9 ms | The prepare write of op 1189 (slot 165) is issued. Its old header has been replaced in memory by a reserved one. |
| −74.7 ms | Op 1187's header write persists the whole sector, including the reserved header of slot 165. |
| 0 | Power fails with 182 of 256 sectors of op 1189 on disk. The op was never acknowledged. |
| Restart | Replica 0 does not truncate op 1189 and opens in `recovering_head`. The other two do the same. |

### Root cause

1. Queueing an op replaces its slot's redundant header in memory by a valid reserved header (`src/vsr/journal.zig:1779`). In a new log, `format` already wrote one.
2. A neighbour's header write copies the whole sector from memory to disk (`:1856`, `:2122`).
3. After the power loss the slot has a valid reserved header and a damaged prepare (case `@B`, `:2328`). `torn_prepares` exists to truncate exactly such prepares, but returns nothing at the first reserved header (`:1455`).
4. A single replica then fails with `WALCorrupt` (`src/vsr/replica.zig:869`). Otherwise it enters `recovering_head` (`:895`).
5. In that status it ignores `exit_view` (`:6834`), `join_view` (`:6907`) and client requests (`:6302`). The only way out is a `view` message from a normal primary, which needs two voting replicas.

The exception at `:1455` is meant for slots found corrupt at an earlier start. Those slots have been written with an *invalid* header since May 2022 (`:1574`). A *valid* reserved header only means never written, removed or replaced, and a running replica may already nack the op in all three cases. An op is acknowledged only after its own header is on disk.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 4/8 |
| Public API | 5/8 |
| Public API | 8/24 |
| Public API | 4/8 |
| Public API | 0/4 |
| Public API | 0/40 |
| Public API | 3/8 |
| Public API | 6/40 |
| Public API | 3/8 |
| Public API | 5/8 |
| Public API | 8/8 |
| Public API | 7/16 |
| Public API | 4/8 |
| Controlled timing | 4/4 |
| Controlled timing | 1/16 |

| Rows | Setup | Batches | Stuck |
|---|---|---|---|
| 1–4 | 3 replicas, wrapped log, 8 clients, 125 MiB/s disk | `b3`, `long`, `rate125`, `final` | 21/48 |
| 5–6 | same, 500 MiB/s disk | `b2`, `rate500` | 0/44 |
| 7 | 3 replicas, new log, 1 client, 125 MiB/s | `firstwrap1` | 3/8 |
| 8 | 3 replicas, new log, 8 clients, 500 MiB/s | `firstwrap500` | 6/40 |
| 9–11 | 1 replica, wrapped log, 8 clients, 125 MiB/s | `solo0`, `finalsolo`, `solorestart` | 16/24 |
| 12–13 | 1 replica, new log, 1 client, 125 MiB/s | `firstwrapsolo`, `solorestart-new` | 11/24 |
| 14 | in-tree tests that hold one prepare write while power fails | 4 tests, one run each | 4/4 |
| 15 | in-tree test with random power losses | 16 clusters | 1/16 |

In row 15 a second cluster also got stuck, but from a different defect (see Suggested fix).

**Method, rows 1–13:** the unmodified release binary with real `tigerbeetle benchmark` and `repl` clients. The disk is a FUSE program that acknowledges only persisted writes and never damages them. Power is cut once at a uniformly random moment, and there are no faults afterwards.

**Test files:** `repro/test_bugMC-2_power_loss.py`, `repro/test_bugMC-2_disk.c`, `repro/test_bugMC-2_replica_test.patch`

```
O=/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output; W=$O/confirmation/MC-2
python3 $O/repro/test_bugMC-2_power_loss.py --tigerbeetle /mnt/run/tigerbeetle/tigerbeetle \
  --work $W/run --ram /dev/shm/mc2 --name final --trials 8 --parallel 8 --observe 30 --restarts 1 \
  --patched $W/build/fixB/bin/tigerbeetle --counterfactual \
  --bandwidth-mib 125 --latency-us 1000 --window 1 5 --seed 21 --port 24100
```

Use a new `--name` for each run. Add `--replicas 1` for a single replica, or `--first-wrap --clients 1` for a new log.

**In-tree tests, rows 14–15** (these add test code only). The patch's randomized test stops at its first failure; the 1/16 count comes from `evidence/tests/seeds/count-seeds.zig`.

```
git apply $O/repro/test_bugMC-2_replica_test.patch && ./zig/zig build test:unit -- "power loss"
```

**Decisive output** (`final`, trial 000; cuts marked `[…]`):

```
=== trial 000: no request served in 30.0 + 30.0 s of fault-free operation (2 starts); last status of the replicas: hhH (h/H = recovering_head)
replica 0: newest intact op 1188, gave up because of slot 165, where op 1189 was being written
    -74718.5 us  header write for op [1187] persisted: slot 165 goes from op 165 to reserved
         0.0 us  power cut: 182 of 256 sectors of op 1189 persisted, never acknowledged
  tigerbeetle inspect wal --slot=165: header ring : op=165 view=0 operation=.reserved
  tigerbeetle inspect wal --slot=165: prepare ring: error: invalid prepare body!
a copy of the same disks, started with […]/fixB/bin/tigerbeetle: request served after 5.4 s, status Nnn, […]
final: […] 8 power cuts, 0 trials failed to run; replicas that gave up: 12/24; clusters wedged: 4/8; […]
```

New log, one client (`firstwrap1`), then a single replica (`solo0`):

```
replica 1: newest intact op 84, gave up because of slot 85, where op 85 was being written
              header ring: reserved since `tigerbeetle format`
         0.0 us  power cut: 252 of 256 sectors of op 85 persisted, never acknowledged
2026-12-24 11:01:29.643Z error: WALCorrupt
```

**Expected:** a request is served within seconds, as in the surviving trials.
**Observed:** no reply, in one batch for 75 + 75 s; the longest relevant protocol timeout is 10 s.

**Controls:**
- **Nothing queued** (wrapped log, one client): 0/16 clusters stuck.
- **Only the replaced header entries put back** on the stuck disks: 9/9 clusters serve requests again.

### Suggested fix

Let `torn_prepares` accept a valid reserved header, in `src/vsr/journal.zig`:

```diff
-if (header_redundant_ok.?.operation == .reserved) return .{};
 if (header_prepare_untrusted.valid_checksum()) return .{};
 assert(header_redundant_ok != null);
-assert(header_redundant_ok.?.op < op_max);
-assert(header_redundant_ok.?.op <= op_checkpoint);
+if (header_redundant_ok.?.operation != .reserved) {
+    assert(header_redundant_ok.?.op < op_max);
+    assert(header_redundant_ok.?.op <= op_checkpoint);
+}
```

**Tested:**
- The five new tests fail without the change and pass with it.
- The full unit suite passes (264/264), and so do 300/300 simulator seeds.
- Under the same load as `rate125` and `solo0`, stuck clusters drop from 8/24 to 1/24, and stuck single replicas from 3/8 to 0/8.

**What to know before merging:**
- **One existing test had to change.** "WAL prepare corruption (R=3, corrupt right of head)" damages only the prepare, which is now truncated. The test now damages the header too.
- **Changing only `:1779` is not enough.** The new-log tests still fail.
- **Draft PR #3901 does not fix this.** The four targeted tests still fail with it.
- **A separate gap remains, and it explains the 1/24.** A torn op *below* the newest intact prepare is never examined (`op_max`, `:1369`), so replicas can neither nack nor supply it. Unpatched code has the same gap.
- **Combining this fix with PR #3901 left nothing stuck:** 0/24 clusters, 0/8 single replicas and 0/16 randomized clusters. I tested PR #3901's own rule but did not analyse whether it is safe.

**Reproduction test** · [disk.c](<repro/test_bugMC-2_disk.c>)

## Bug 3: Cluster stays unavailable after a power loss that tears one prepare below a newer intact one on two of three replicas

**Prior report** · [#3901](<https://github.com/tigerbeetle/tigerbeetle/pull/3901>) · Partly reported

**Already known** · the range check in `torn_prepares`, which this open draft patch removes without describing a trigger or a failure, and the same layout on a single replica, which the review of https://github.com/tigerbeetle/tigerbeetle/pull/2345 left to repair

**New here** · when several replicas have the layout, repair has no source and the cluster stays unavailable, and one start of the current binary makes the patch ineffective

**Likelihood** · Medium · Needs one power loss that hits two of three replicas in the short moment when a large write is unfinished but the next small one is stored.

**Limits** · The outage and disks were emulated; stuck data files were not checked for data loss

**Location**: src/vsr/journal.zig:1391

### Impact

After the power returns, all replicas run and are connected, but the cluster serves no request. Calls to `create_transfers` and `lookup_accounts` never return.

- **It does not recover.** Repair, view-change retries and another restart do not help. `tigerbeetle recover` is documented to need a healthy cluster (`docs/operating/recovering.md:13`). In one test it had not finished after 45 s.
- **This is a loss of availability.** The same data files return to service with a patched binary. I did not check their contents for data loss.
- **Affected versions:** the official 0.18.2 release and revision `aea893f0`, with three and with six replicas.

One outage must hit at least two of three (or three of six) replicas at the same moment. The documentation recommends separate racks and data centers, but requires only separate disks and machines (`docs/operating/cluster.md:35-49`).

### Trigger scenario

1. A three-replica cluster has filled its 1024-slot write-ahead log (WAL) at least once, so each slot holds an old prepare.
2. One client sends a large batch (op X, up to 1 MiB) and another sends a small one (op X+1). The replicas write both at once, so X+1 finishes first.
3. All replicas lose power. On two of them X is partly written and X+1 is complete. No replica has all of X.
4. Power returns, and all replicas restart with healthy disks and network.
5. The view change that follows never completes.

### Root cause

- With more than one replica, `append` writes prepares concurrently (`src/vsr/replica.zig:4246-4261`). A crash can therefore leave a torn op below an intact one.
- A replica writes a prepare's redundant header after the prepare, and sends `prepare_ok` after both (`src/vsr/replica.zig:11292-11300`). An old header next to a torn prepare shows that the replica never acknowledged X.
- `torn_prepares` uses that evidence only for slots after the newest intact op (`src/vsr/journal.zig:1391-1403`, `1433-1435`). X lies below X+1, so its slot stays faulty (`1538-1541`).
- A faulty slot cannot nack (`src/vsr/replica.zig:8877-8880`). Only the replica that never received X nacks it, and two nacks are needed.
- No replica holds X, so repair has no source. `quorum_headers` returns `.complete_invalid` (`src/vsr/replica.zig:11997-12004`). `on_join_view` then logs a deadlock and returns (`2653-2660`), and every later view gets the same votes.
- The first restart also destroys the evidence. Recovery copies the reserved in-memory header over the old one (`src/vsr/journal.zig:1292-1297`), and the next write of that header sector stores it.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 7/208 |
| Controlled timing | 12/12 |
| Controlled timing | 4/4 |
| Controlled timing | 4/4 |
| Controlled timing | 2/3 |
| Public API | 0/16 |
| Public API | 2/64 |
| Public API | 1/117 |
| Controlled timing | 7/10 |
| Controlled timing | 12/12 |

Each row counts clusters that stayed stuck because of this range check:
- **Rows 1 to 5** use the final script: a random cut, a timed cut, a timed cut on release 0.18.2, a timed cut with six replicas, and a timed cut from an empty scratch directory.
- **Rows 6 to 10** are batches of earlier script versions.

**Method.** The test is `repro/test_bugMC-3_powerloss.py`. It runs unmodified binaries and the official Python client, with the data files on an emulated disk in user space. The disk acknowledges a write only when it is fully stored. A power cut stops all disks and kills all replicas at one moment, and the power then stays on. The cut comes at a random time (Public API), or when the disks hold the layout (Controlled timing).

**Commands**, run from `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output`. Paths are shortened, and the virtual environment was in `/tmp` and has been removed.

```
python3 -m venv venv && venv/bin/pip install tigerbeetle==0.18.2 typing_extensions

# Row 1, run twice: --seed 1 and --seed 105
timeout -k 10s 592s venv/bin/python -I repro/test_bugMC-3_powerloss.py --tigerbeetle /mnt/run/tigerbeetle/tigerbeetle --cut random --trials 104 --parallel 8 --seed 1 --restart-again 20 --keep-images --logs confirmation/MC-3/logs/random </dev/null

# Row 2
timeout -k 10s 580s venv/bin/python -I repro/test_bugMC-3_powerloss.py --tigerbeetle /mnt/run/tigerbeetle/tigerbeetle --cut timed --load new --batch-clients 3 --single-clients 4 --trials 12 --parallel 5 --seed 1001 --restart-again 20 --keep-images --logs confirmation/MC-3/logs/timed </dev/null
```

**Disk of replica 1 after the power loss, before any restart** (`tigerbeetle inspect wal`). Slot 530 has the old header of op 530 and a torn op 1554, and op 1555 is intact. Replica 2 looks the same, and replica 0 ends at op 1553.

```
|__530: checksum=0x79b716216afd49a38da1d720f8343bfc release=0.18.2 view=1 op=530 size=512 operation=create_transfers
_X_530: checksum=0xc21b13f88703977296c5c67e247af52c release=0.18.2 view=2 op=1554 size=1048576 operation=create_transfers
_|_531: checksum=0x74c27879e170804da5f8f323c3bc02f4 release=0.18.2 view=2 op=1555 size=512 operation=create_transfers
```

**Replica logs after the restart:**

```
2026-12-24 11:14:36.642Z warning(journal): 1: recover_slot: recovered slot=0530 label=@C decision=vsr operation=.reserved op=530 view=0
2026-12-24 11:14:38.201Z error(replica): 0V: on_join_view: view=3 quorum received, deadlocked
2026-12-24 11:14:38.201Z debug(replica): 0V: on_join_view: jv: header: replica=1 op=1554 checksum=00000000000000000000000000000000 nack=false present=false type=blank
2026-12-24 11:14:38.201Z debug(replica): 0V: on_join_view: jv: header: replica=2 op=1554 checksum=00000000000000000000000000000000 nack=false present=false type=blank
2026-12-24 11:15:38.923Z error(replica): 0V: on_join_view: view=15 quorum received, deadlocked
```

**Script output.** The brackets list replicas 0, 1 and 2. "Provable" means torn with the old header still in place.

```
trial 1001: op 1554 [nack provable provable] op 1555 [nack intact intact] op 1556 [nack nack intact]
    observed: stuck (0 of 8 clients got a reply within 65.2 s; 3 replicas running; "deadlocked" in 13 views, 3 to 15)
    after a second restart: stuck (0 of 8 clients got a reply within 20.2 s; 3 replicas running; "deadlocked" in 4 views, 15 to 18)
```

**Expected:** the replicas nack op 1554, a view starts, and the clients' retries succeed. The patched binary does this on the same data files: `observed: recovers (13 of 13 clients got a reply within 8.6 s; 3 replicas running)`.

**Negative control:** when the torn op was the newest one, 0 of 12 clusters got stuck.

### Suggested fix

In `torn_prepares`, judge each damaged slot on its own. If its redundant header is valid and comes from an earlier WAL cycle, truncate it, even below the newest intact op. The draft PR #3901 does this, and I tested it on `aea893f0`:

| Check | Result with the patch |
|---|---|
| Data files of 22 clusters stuck for this reason | 22/22 recover, in 7 to 21 s |
| `Cluster:` tests plus a new regression test | 64/64 pass |
| Data files started once with the current binary first | 0/3 recover |
| Data files whose old header was already overwritten | 0/3 recover |

- **Regression test:** `confirmation/MC-3/regression_test.diff` uses the project's own simulator. Without the patch it fails with `expected .view_change, found .normal`, and the other 63 tests pass.
- **Install it before an outage.** After one start of the current binary, the old header is gone.
- **A related case remains.** Writing a neighbouring header while X is in flight replaces X's old header with a reserved one (`src/vsr/journal.zig:1779`, `2142-2149`). This caused the other 10 of the 17 stuck clusters in the random batch, and they are not counted in the table.
- **Not run:** the fuzzers and the VOPR simulator with the patch.

Until a fix is released, independent power supplies for the replicas reduce the risk.

**Reproduction test** · [powerloss.py](<repro/test_bugMC-3_powerloss.py>)

## Bug 4: A torn write in a data file's first log cycle can leave the whole cluster without a primary, and a single replica unable to start again

**Prior report** · [#2345](<https://github.com/tigerbeetle/tigerbeetle/pull/2345#issuecomment-2375297161>) · Partly reported

**Already known** · a corrupt prepare next to a `reserved` redundant header is not truncated and puts the replica into `recovering_head`, if an earlier corruption of that slot left the header there

**New here** · `format` and `recover` write this header into every slot, so a torn newest prepare hits it without any earlier fault; it is a regression since 0.16.4; the outage can be permanent

**Likelihood** · Medium · Needs a power loss that interrupts a multi-sector write on two of three replicas within about the first thousand operations of their data files.

**Limits** · The power loss was simulated by cutting a write short; no real power cut was made

**Location**: `src/vsr/journal.zig:1455`

### Impact

All requests stop, and in the worst case the outage never ends. The affected window is the first log cycle of a data file: ops 1 to 1023 of a new cluster. It also covers up to 1,024 more ops on a replica replaced with `tigerbeetle recover`, even in an old cluster.

| Setup | Observed result |
|---|---|
| 3 replicas, two torn | All three run, but no request was served in 300 s. Starting again did not help, and `tigerbeetle recover` did not finish. |
| 3 replicas, one torn and one down | No service while the third replica is down. |
| 2 replicas, one torn | No service with both running. |
| 6 replicas, three torn | No service with all six running. |
| 1 replica | `tigerbeetle start` exits with `error: WALCorrupt` every time. |

The torn request was never acknowledged. Committed data stays in the files but cannot be read.

- **With Direct I/O (production):** the trigger is a power loss or kernel crash during the write. I simulated this; there was no real power cut.
- **Without Direct I/O (`--development`, for example on tmpfs):** a plain `kill -9` is enough.
- **Versions:** 0.16.4, 0.18.2 (the newest release) and commit `aea893f0` are affected. 0.16.3 is not.

### Trigger scenario

1. Format and start three replicas. They serve a few requests; the newest op is 4.
2. A client sends a request that needs more than one 4 KiB sector, such as 100 accounts. The replicas write it to log slot 5.
3. The power fails. On replicas 1 and 2 the first sector is on disk and the rest is not. On replica 0 nothing was written.
4. All three start again. Replicas 1 and 2 enter `recovering_head`. Replica 0 is healthy and asks for a view change twice a second.
5. Replicas 1 and 2 ignore these messages. A view change needs 2 of 3 votes and only one exists, so no primary is elected.

### Root cause

1. `src/vsr/replica_format.zig:87` writes a valid `reserved` header into every log slot (`root` in slot 0). `tigerbeetle recover` uses the same code.
2. A replica writes the prepare first and its redundant header afterwards (`journal.zig:1789`, `1856`). A tear in the first log cycle therefore leaves a corrupt prepare next to the header from formatting.
3. `torn_prepares()` exists to truncate such prepares so that "the replica doesn't start up in recovering_head" (`journal.zig:1345`). At line 1455 it gives up as soon as the redundant header is `reserved`. The comment above that line explains such a header only by an earlier corruption, not by formatting.
4. The slot stays faulty (case `@B`, line 2328). The replica enters `recovering_head` (`replica.zig:895`), or returns `error.WALCorrupt` if it is the only one (`replica.zig:869`).
5. In `recovering_head` a replica ignores view-change messages (`replica.zig:6834`, `6907`). Only a `view` message from a primary gets it out, and no primary can be elected.

Until 0.16.3, `recover_torn_prepare` handled this case explicitly ("This is the first log cycle."). PR #2345 replaced that function in 0.16.4 and lost the case.

### Reproduction

Test: `repro/test_bugMC-4_torn_prepare_first_log_cycle.py`. It runs the unmodified server binary and never edits a data file or the source.

| Method | Reproduced |
|---|---|
| Public API | 12/2274 |
| Controlled timing | 46/46 |

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro
T=test_bugMC-4_torn_prepare_first_log_cycle.py
# Public API: normal load, plain kill -9, start again
timeout -k 10s 400s python3 $T --tmpfs --parallel 24 --kill9-buffered 24 < /dev/null
timeout -k 10s 500s python3 $T --tmpfs --parallel 12 --kill9-buffered 12 --replicas 3 < /dev/null
# Controlled timing: simulated power loss, all scenarios and controls (70 s)
timeout -k 10s 120s python3 $T --tmpfs < /dev/null
# The same on disk with Direct I/O
timeout -k 10s 900s python3 $T two-of-three-torn one-torn-one-down single-replica-torn control-not-torn-one-down control-two-torn-log-wrapped < /dev/null
```

**Plain `kill -9`.** With three replicas, all are killed; the torn one and one other are started again:

```
data file   1: kill 8 at op 224/223/224, started again: replicas [2, 0], NO request is served in 45 s
           r2 | warning(journal): 2: recover_slot: recovered slot=0225 label=@B decision=vsr operation=.reserved op=225 view=0
SIGKILL under load, no Direct I/O, 3 replica(s), first log cycle: not available after 5 of 255 kills (5 of 12 data files, 0 errors, 280 s)

data file   1: kill 20 at op 774, started again: replicas [0], the server EXITS: ['error: WALCorrupt']
SIGKILL under load, no Direct I/O, 1 replica(s), first log cycle: not available after 4 of 619 kills (4 of 24 data files, 0 errors, 316 s)
```

**Simulated power loss.** The test uses `ptrace` to shorten the replica's own write to its first sector, stops the replica before it submits the rest, and kills all replicas. On disk with Direct I/O:

```
  122.21s  replica 1 on disk: slot 5 redundant header reserved, prepare header op=5 size=13184 (only the first 4096 bytes are written)
  195.84s  NO request is served in 45 s, although replicas [0, 1, 2] are running
           r1 | warning(replica): 1R: op_head_certain: faulty slot=5
           r1 |   85 view-change messages it ignored, the last one at 10:41:26.369 (log ends 10:41:26.369)
```

**Expected behaviour.** The controls show it:

| Control | Result |
|---|---|
| Same power loss without the tear, with a wrapped log, or with a healthy quorum left | 34 of 34 served |
| Plain `kill -9` after the log has wrapped | 571 kills, 3 torn prepares, all truncated, no failure |
| Plain `kill -9` with release 0.16.3 in the first log cycle | 643 kills, 4 torn prepares, all truncated, no failure |

### Suggested fix

Not tested.

- **Accept the header:** at `journal.zig:1455`, treat a valid `reserved` header as proof that the write never finished, as 0.16.3 did.
- **Do not only remove the check.** It also protects a slot that held an acknowledged op, was found corrupt, and then had its `reserved` header flushed by a neighbouring write. Truncating that op could lose committed data.
- **First keep faulty slots' redundant headers invalid on disk.** `recover_slot` already does this (lines 1572-1575). `recover_slots` then overwrites them with valid headers (1292-1297), and `recover_done` asserts that result (1690).
- **Old data files:** files written by earlier releases may already contain such headers.
- **Existing test:** `src/vsr/replica_test.zig:76` expects `recovering_head` for the same on-disk state and would have to change.

Until then, taking a new data file through its first 1,100 or so requests before relying on it avoids the problem, as the wrapped-log controls show.

**Reproduction test** · [torn_prepare_first_log_cycle.py](<repro/test_bugMC-4_torn_prepare_first_log_cycle.py>)

## Bug 5: Connected view-change quorum never elects a primary after a replica crashes between the two WAL writes of a re-prepared op

**Prior report** · [#1376](<https://github.com/tigerbeetle/tigerbeetle/issues/1376>) · Partly reported

**Already known** · replicas in `recovering_head` cannot take part in a view change, reported for storage faults

**New here** · crashes alone, with undamaged disks, leave a running and connected view-change quorum without a primary, and `tigerbeetle recover` cannot help

**Likelihood** · Low · Needs a partition that strands an uncommitted request, a crash in the short gap between two disk writes, and loss of the primary soon afterwards.

**Limits** · Crashes were timed to hit particular disk writes, and data loss was not checked

**Location**: src/vsr/journal.zig:2341

### Impact

Client requests hang because the cluster has no primary. Enough replicas to elect one are running and connected, and their data files are undamaged.

**Observed**
- **Cluster sizes:** it happens with 2 of 3 replicas up, with 4 of 6 up, and still with 5 of 6 up. The docs promise a new primary with 4 of 6 (`docs/operating/cluster.md:19-23`).
- **No self-recovery:** there was no primary in 300 s, while the longest relevant timeout is 10 s.
- **Restarting** the stuck replica did not help (35/35).
- **`tigerbeetle recover`** for the lost machine did not complete within 20 s (21/21).
- **What ended the outage:** starting the lost replica again with its old data file restored service in 35/35 runs, within 72 s.

**Conditional**
- If the lost machine is gone for good, I found no documented way to restore service.
- It takes two failures: a crash in the short window between two disk writes, and loss of the primary before that replica has rejoined. With 6 replicas it takes two replicas in this state plus one lost machine.
- I have no estimate of how often this happens in production.
- The test does not check for data loss. I saw no sign of it.

### Trigger scenario

Setup: 3 replicas, commit `aea893f`, no storage faults.

1. R1 is primary of view 1. A partition leaves R1 and a client on one side, R0 and R2 on the other. R1 logs the client's request as op 5 but cannot commit it.
2. R0 and R2 elect R2 for view 2. Their log ends at op 4.
3. The partition heals. R1 joins view 2 and stores that view in its superblock. It drops op 5 in memory only, so slot 5 on disk keeps both view-1 copies.
4. The client's request reaches R2, which prepares it as op 5 of view 2. R1 overwrites the prepare in slot 5 and crashes before it overwrites the redundant header.
5. R2 crashes too and stays down.
6. R1 restarts in `recovering_head`. R0 sends a view-change vote every 0.5 s, R1 ignores each one, and no primary is elected.

With 6 replicas, R0 and R1 both play R1's part. A power loss in the middle of the prepare write in step 4 has the same effect, if the new request differs from the old one.

### Root cause

- **How the slot gets two views:** a truncated op is removed only in memory (`src/vsr/journal.zig:1724`). When the op number is reused, the prepare is written first (`:1789`) and the header second (`:1856`). A crash in between leaves an old-view header next to a new-view prepare.
- **How recovery misreads it:** recovery compares the two copies only with each other. Same op with different views is case `@O`, which marks the slot faulty (`:2341`) even though the prepare is valid. The comment at `:2294-2296` describes exactly this crash and calls it "the most likely".
- **Why that blocks elections:**
  - The faulty slot makes the log head uncertain (`src/vsr/replica.zig:7044`), so the replica starts in `recovering_head` (`:895`).
  - In that status it ignores `exit_view` (`:6834`) and `join_view` (`:6907`). It leaves only on a `view` message (`:2998`), which only a primary sends (`:3022`).
  - Electing that primary needs the vote being ignored (`:2560`).

Two existing protections miss this case:
- **`torn_prepares()`** exists so that a replica "doesn't start up in recovering_head" (`src/vsr/journal.zig:1346-1347`). It only accepts headers from an earlier log cycle (`:1355`). The old-view header counts as the newest op (`:1369`), so a torn prepare also stays faulty (case `@C`, `:2329`).
- **The durable `log_view`** shows which copy is outdated. Recovery uses it only after the case decision (`:1313-1331`), which is too late.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 7/8 |
| Public API | 4/8 |
| Public API | 4/4 |
| Controlled timing | 5/5 |
| Controlled timing | 3/3 |
| Controlled timing | 1/1 |
| Controlled timing | 3/3 |
| Controlled timing | 2/2 |
| State injection | 5/5 |
| State injection | 2/2 |

"Reproduced" means that a new request did not complete in 60 s (300 s in row 6) while a view-change quorum was up and connected. The rows, in order:

1. 3 replicas, `kill -9` of all replicas 0–40 ms after op 5 of the new view reached the replica; 2 restarted.
2. Same, 0–1000 ms.
3. 6 replicas, 0–40 ms; 4 restarted, then a fifth.
4. 3 replicas, `kill -9` exactly before the header write.
5. 6 replicas, same, 5 up.
6. 3 replicas, same, observed for 300 s.
7. As row 4, with a binary I built from the unmodified checkout.
8. As row 5, with that same binary.
9. 3 replicas, torn prepare write.
10. 6 replicas, torn prepare write, 5 up.

These are not production rates. The Public API runs time the kill to the arrival of the op, and they ran on a slow, busy hard disk.

**Test:** `repro/test_bugMC-5_two_view_slot_blocks_view_change.py`, with the helper `repro/test_bugMC-5_crashpoint.c`.

**Source modification:** none.
- Controlled timing uses `ptrace` only to choose the moment of the `SIGKILL`.
- State injection gives the last 1–3 of the 4 sectors of the interrupted prepare write their old bytes back, as a power loss would.

Commands, run from `confirmation/MC-5/work`:
```
T=../../../repro/test_bugMC-5_two_view_slot_blocks_view_change.py
timeout -k 10s 1700s python3 $T random --replicas 3 --trials 8 --jobs 4 --max-ms 40 --observe 60 < /dev/null
timeout -k 10s 1700s python3 $T random --replicas 3 --trials 8 --first 100 --jobs 2 --max-ms 1000 --observe 60 --seed 7000 < /dev/null
timeout -k 10s 1700s python3 $T random --replicas 6 --trials 4 --jobs 2 --max-ms 40 --observe 60 --seed 3000 < /dev/null
MC5_WORK=<tmpfs dir> timeout -k 10s 900s python3 $T exact --replicas 3 --trials 5 --jobs 5 --observe 60 < /dev/null
MC5_WORK=<tmpfs dir> timeout -k 10s 900s python3 $T torn --replicas 3 --trials 5 --jobs 10 --observe 60 --keep < /dev/null
```
The other rows use the same subcommands with different `--replicas`, `--trials`, `--case` and `--observe` values. Rows 7–8 also set `TIGERBEETLE=<built binary>`.

**Observed** (Public API, row 2):
```
[random/3#107   45.9s] partition healed; R1 joined view 2 (superblock: view=2 log_view=2)
[random/3#107   46.4s] kill -9 of all replicas 27.8 ms after op N of view 2 reached R1
[random/3#107   46.9s]   R1 WAL slot 5: header=(op 5, view 1)  prepare=(op 5, view 2)  superblock (view, log_view)=(2, 2)   <-- header of the old view, prepare of the new view
[random/3#107   60.2s] running: R0,R1; down: R2; status: {'R0': 'normal', 'R1': 'recovering_head'}
[random/3#107  120.2s] RESULT STUCK: 2/3 replicas up and connected, no primary, a new request did not complete in 60 s
[random/3#107  120.3s]   view-change votes (exit_view) delivered meanwhile: {'R0->R1': 117}; ignored because of status=recovering_head: 117
[random/3#107  120.4s]   R0 status=normal; last vote count: view=2 waiting for quorum (1/2; replicas=000001)
[random/3#107  143.7s]   restarted R1: status ['recovering_head'], the request is still pending after 15 s
[random/3#107  167.9s]   started R2 as well (3/3 up): the request completed after 24.2 s; status {'R0': 'normal', 'R1': 'normal', 'R2': 'normal'}
```
6 replicas (Public API, row 3):
```
[random/6#0  307.0s] RESULT STUCK: 4/6 replicas up and connected, no primary, a new request did not complete in 60 s
[random/6#0  384.9s]   started R3 as well (5/6 up): the request is STILL PENDING after 40 s; status {'R0': 'recovering_head', 'R1': 'recovering_head', 'R3': 'normal', 'R4': 'normal', 'R5': 'normal'}
```
Recovery decision for the slot, first for the crash between the writes, then for the torn prepare:
```
1: recover_slot: recovered slot=0005 label=@O decision=vsr operation=.reserved op=5 view=0
2: recover_slot: recovered slot=0045 label=@C decision=vsr operation=.reserved op=45 view=0
```

**Expected:** the connected quorum elects a primary and the request completes. That happened in all 20 runs without this disk state, after 5.7–17.2 s.

**Controls**, not in the table:
- The 5 Public API trials where the kill missed the window were all served:
```
[random/3#0   94.4s]   R1 WAL slot 5: header=(op 5, view 2)  prepare=(op 5, view 2)  superblock (view, log_view)=(2, 2)
[random/3#0  113.3s] RESULT available: 2/3 replicas up, a new request completed after 9.4 s
```
- A kill just after the header write: 0/8 stuck.
- The same tear over a header from the last log cycle: 0/7 stuck. Recovery truncated it (`label=@TruncateTorn decision=cut_torn`).

### Suggested fix

Use the durable `log_view` to recognise the outdated header, in `src/vsr/journal.zig` only:

1. **`recover_slots()`**, case `@O`: if the prepare fits the view range from `view_for_op()` and the header is older than that range, decide `fix` (keep the prepare, rewrite the header).
2. **`torn_prepares()`**: ignore such outdated headers when computing `op_max`, and truncate a torn prepare over one, as is already done for headers of an earlier log cycle.

The patch is `confirmation/MC-5/suggested_fix.patch` (+63/−8 lines). It applies cleanly to the target commit, and I left the worktree unpatched.

**Tested on a patched build**
- 0/15 stuck in the Controlled timing and State injection scenarios, and all 15 controls were served.
- 259/259 unit tests and 24/24 simulator seeds pass.
- The simulator says little about the change itself: none of the 224 seeds I searched reached case `@O` (89 were cut off by a time limit).
- I did not repeat the Public API runs on the patched build.

**Not covered**
- A crash before the new view's superblock write is durable (from reading the code, not run).
- `recovering_head` after real storage faults.

Both need the general change proposed in #1376.

**Reproduction test** · [crashpoint.c](<repro/test_bugMC-5_crashpoint.c>)

## Bug 6: An acknowledged transfer disappears when `tigerbeetle recover` rebuilds a replica in a lower view than one its lost predecessor had already voted for

**Likelihood** · Low · Needs several network partitions at particular moments before and after a replica loses its disk and is rebuilt, in clusters of five or six replicas.

**Limits** · The test timed the link failures; three- and four-replica clusters were not tested

**Location**: `src/vsr/replica_reformat.zig:173`

### Impact

A client got `created` for a transfer, and the transfer then vanished from the whole cluster. This happened in 18 of 18 runs of an unmodified ReleaseSafe build, with five and with six replicas (six is the recommended production size).

**Observed in every one of these runs:**
- `lookup_transfers` returns nothing, and the balance lacks the amount (`debits_posted=3` instead of `5003`).
- The same transfer id can be created again.
- The client that holds the acknowledgement hangs on its next request. The new primary logs `ignoring newer request (client|network bug)`.

**Observed in the runs where no replica crashed:**
- The three replicas that knew about the commit stopped with failed assertions, 4 to 10 times in total per run.
- They stopped until requests from new clients had filled the lost operation numbers. Then they accepted the new history.

The loss is permanent: all replicas end up running normally on a history without the transfer.

The trigger needs a rare combination of failures. However, `recover` exists to prevent exactly this loss, and at most two of the five replicas are unavailable at any time.

By reading the code, a forfeited view change alone does not get past the `+2` with three or four replicas. I did not test those sizes.

### Trigger scenario

Five replicas, default configuration. A "vote" is a `join_view` message.

1. In view 1 the primary is replica 1. Replicas 2 and 0 are cut off long enough to fall behind a checkpoint.
2. Replica 1 is cut off, and replicas 0, 3 and 4 start changing to view 2, which replica 2 would lead. Replica 2 receives only the votes of 0 and 1. It lags, so it gives up view 2 and votes for view 6, the next view of replica 1. Replica 1 receives that vote.
3. Replica 1 is cut off again and waits in view 6. The disk of replica 2 dies. Replicas 0, 3 and 4 continue in view 3.
4. The operator runs `tigerbeetle recover` and `tigerbeetle start`, as documented. The new data file has view 3 + 2 = **5**. The cluster moves to view 5, and replica 2 acknowledges operations again.
5. The network splits into {1, 4} and {0, 2, 3}. A transfer is committed in view 5 by 0, 2 and 3, and acknowledged to the client.
6. Replica 1 counts the old vote of replica 2, its own vote and the vote of replica 4. That makes a quorum of 3, so it starts view 6 without the transfer.
7. The split heals and every replica follows view 6.

### Root cause

- **What `recover` assumes:** it sets the new view with `reformat.safe_view = reformat.client.view + 2;` (`replica_reformat.zig:173`). The comment at lines 14-21 explains why: the lost replica may have voted for `view + 1`, and "we can't remember any promises we made".
- **Why that is too low:** a would-be primary that lags behind a checkpoint does not move on by one view. It jumps directly to a view whose primary has the latest checkpoint, up to `replica_count - 1` views ahead (`replica.zig:2682-2725`), and votes there. Such a vote can be `replica_count - 2` views past the view that `recover` sees. A syncing replica can skip one more view (`replica.zig:10238-10247`).
- **Why the old vote still counts:** the primary of the later view keeps votes in memory until its view changes or starts (`replica.zig:4072-4144`).
- **Why the protection fails:** the rebuilt replica acknowledges operations in view 5, although its predecessor had voted in view 6. The replication quorum and the view-change quorum then share only a replica that has forgotten its vote.
- **Why the assertion does not help:** "never truncate committed ops" (`replica.zig:9692-9696`) only stops replicas that know about the commit. It does not bring the operation back.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 0/3 |
| Controlled timing | 5/5 |
| Controlled timing | 5/5 |
| Controlled timing | 3/3 |
| Controlled timing | 3/3 |
| Controlled timing | 1/1 |
| Controlled timing | 1/1 |

The rows, in order:
1. The documented commands with a disk loss but no network fault (`--scenario plain`).
2. Five replicas, nobody crashes (`heal`).
3. Five replicas, the primary crashes right after its reply (`crash`).
4. Six replicas, `heal`.
5. Six replicas, `crash`.
6. Five replicas on a real disk with production defaults, `heal`.
7. Five replicas on a real disk with production defaults, `crash`.

The test is `repro/test_bugMC-6_recover_forgotten_vote.py` (Python standard library only). It uses only the command line of TigerBeetle. Links between processes go up and down through TCP forwarders, and no message is read or changed. There is no source modification.

```
python3 repro/test_bugMC-6_recover_forgotten_vote.py --binary /mnt/run/tigerbeetle/tigerbeetle --scenario crash
```

This form needs a disk with Direct IO. The RAM-disk batches (rows 1-5) added `--data <RAM disk> --development`; `--dir` sets the log directory.

Output of `n5_crash_1` (some lines omitted):

```
[ 15.69s] replica 2: 2V: on_join_view: lagging primary; forfeiting (view=2..6 checkpoint=0..959)
[ 15.92s] the machine and the disk of replica 2 are lost (its data file had {'commit_max': 3, 'log_view': 1, 'view': 6}); cut off: [1]
[ 31.16s] `tigerbeetle recover` for replica 2: success; the new data file has {'commit_max': 0, 'log_view': 0, 'view': 5}
[ 38.46s] split [0, 2, 3] | [1, 4]: replica 1 has STARTED view 6 as its primary, with 2 of 5 replicas (a quorum is 3)
[ 38.61s]       vote counted by 1: replica=1 log_view=1 op=1023 commit_min=1023 checkpoint=959
[ 38.61s]       vote counted by 1: replica=2 log_view=1 op=4 commit_min=3 checkpoint=0
[ 38.61s]       vote counted by 1: replica=4 log_view=5 op=1033 commit_min=1033 checkpoint=959
[ 38.61s] split [0, 2, 3] | [1, 4]: transfer 1000 is committed in view 5; reply to the application: {"timestamp": "1798114798110312603", "status": "tigerbeetle.CreateTransferStatus.created"}
[ 47.78s] a new client: lookup_transfers id=1000: []
[ 47.78s] a new client: lookup_accounts id=1: debits_posted=3
[ 49.05s] a new client: create_transfers id=1000 again: [{'timestamp': '1798114808533851014', 'status': 'tigerbeetle.CreateTransferStatus.created'}]
[ 58.19s] RESULT LOST: BUG: the cluster has acknowledged transfer 1000, and it is gone
```

The second counted vote belongs to the replica whose disk was already gone.

**Expected:** replica 1 cannot start view 6 with two of five replicas, and transfer 1000 is still there with `debits_posted=5003`.

**Controls.** Each changes one factor and uses the same binary:

| Control | Transfer lost |
|---|---|
| Replica 1 restarts, which drops the old vote (`--control restart`) | 0/13 |
| `recover` runs a few views later, so the new view lies beyond the old vote, which replica 1 still holds (`--control later-view`) | 0/13 |

### Suggested fix

Choose a view beyond every view the lost replica can have voted for, for example:

```zig
reformat.safe_view = reformat.client.view + 2 * reformat.options.replica_count;
```

This exceeds the largest possible jump, including skips by syncing replicas. It also keeps the same replica as primary, because the view modulo `replica_count` does not change. The comment at lines 14-21 needs the same correction.

**Not tested as a code change.** The `later-view` control tests its effect: with a new view beyond the old vote, nothing was lost.

One side effect to review: the forfeit heuristic `self.view - self.log_view < self.replica_count` (`replica.zig:2691-2693`) would not apply in the first view change after a rebuild.

**Workaround until then:** restart any replica that was cut off when the disk was lost, before it reaches the others again. This is what the `restart` control does.

**Reproduction test** · [recover_forgotten_vote.py](<repro/test_bugMC-6_recover_forgotten_vote.py>)

## Bug 7: A client waits forever for its reply after the loss of one replica, because a synced replica acknowledged a checkpoint without the client replies

**Prior report** · [#3023](<https://github.com/tigerbeetle/tigerbeetle/pull/3023>) · Partly reported

**Already known** · a client can be locked out when every copy of its latest reply is corrupted

**New here** · since PR #3023 a synced replica acknowledges a checkpoint without having its client replies, so losing one replica is enough, with no corruption

**Likelihood** · Low · Needs several faults to coincide: a resyncing replica that misses one reply, a client cut off before its answer, and the loss of the replica holding it.

**Limits** · A proxy dropped reply messages, or one stored reply was damaged; restarting the client was not tested

**Location**: `src/vsr/replica.zig:7174`

### Impact

A client's `create_transfers` call never returns, although the transfer is committed. A session has only one request in flight, so all later requests of that client wait too. Other clients are served normally, and no account or transfer data is lost.

- **Expected:** the cluster should "remain available unless the data gets corrupted on every single replica" (`docs/concepts/safety.md:84`).
- **Observed:** in the longest run the client repeated its request 106 times in 300 s and got no reply. Replacing the lost replica does not help.
- **Ways out:** per the documentation, only restarting the client or eviction by 64 newer sessions ends the wait. I tested neither.
- **Likelihood:** several faults must coincide. With crashes alone it never happened, because the synced replica then fetched all replies before it acknowledged.

### Trigger scenario

There are three replicas: P (primary), L (lagging) and S. Checkpoint 1919 is taken after op 1951 and counts as durable from commit 1960.

1. L is away. P and S acknowledge op 1951, a request of client C. P commits it and takes checkpoint 1919.
2. S is cut off before it learns of the commit, so it has the request in its log but has not executed it. C is cut off too and gets no reply.
3. L returns and syncs to checkpoint 1919 from P. Its tables arrive, but C's reply does not. Either the network loses the `reply` messages, or P's stored copy is unreadable (one bad sector).
4. L acknowledges op 1960 as soon as its last table is there, so checkpoint 1919 counts as durable. P and L commit past op 2919.
5. P is lost with its disk. In the bad-sector case a restart of P is enough.
6. S returns more than one checkpoint behind, syncs to checkpoint 2879 and never executes op 1951.
7. C repeats its request. The replicas know it is committed, but none has the reply. None can recreate it either, because all their checkpoints are past op 1951.

If S is only one checkpoint behind and its log is intact, it executes the request itself and C gets its reply.

### Root cause

`op_prepare_ok_max()` (`src/vsr/replica.zig:7172-7191`) makes a syncing replica withhold `prepare_ok`, so that it does not falsely contribute to checkpoint durability. It stops withholding once `sync_grid_done()` is true (`:10800-10805`), and that function checks only tables, not client replies.

- **Why the acknowledgement matters:** a commit past trigger + pipeline means the checkpoint is durable (`src/vsr.zig:1699-1707`). A replica that is far behind may then skip its own log (`src/vsr/replica.zig:2868-2882`).
- **How it got there:** PR #2221 introduced the check with `sync_content_done()`, which covers tables and replies. PR #3023 narrowed it to fix a deadlock, arguing that "overwriting a client-reply slot with a higher reply is always safe". That does not cover a client that has no newer reply.
- **The recreated reply is thrown away:** L executes op 1951 again after the sync, but does not store the reply (`:5549-5571`).
- **Reply repair can get stuck:** `repair()` always requests the first missing reply (`:7767-7786`), so one unavailable reply blocks all the others.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 0/10 |
| Controlled timing | 6/6 |
| State injection | 6/6 |

All runs use three real, unmodified `tigerbeetle` processes (ReleaseSafe build of `aea893f`).

- **Public API:** only crashes and restarts, in two schedules with five runs each.
- **Controlled timing:** a TCP proxy cuts connections and loses the `reply` messages from P to L. This is network fault injection, not just timing. The proxy never creates or changes a message.
- **State injection:** no message between replicas is lost. The test overwrites one 4096-byte sector of P's data file, which holds the reply.
- **Control (not in the table):** the same network failures and loss of P, but no lost `reply` messages. The client was answered in 5/5 runs.

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output
timeout -k 10s 230s python3 -I repro/test_bugMC-7_reply_lost_with_one_replica.py --logs confirmation/MC-7/logs/replica-loss-1 --mode replica-loss < /dev/null
```

```
[ 19.04s] op 1951 is the request of the victim: S acknowledged it and loses its network, P committed it and is at checkpoint 1919
[ 21.46s] L acknowledges op 1960 > 1959, so it vouches for checkpoint 1919; it has asked 0 times for the reply of V and got it 0 times
[ 25.89s] P is lost with its disk
[ 74.70s] the victim waited 45 s more: it sent its request 19 times; the replicas logged "replying to duplicate request" 19 times and sent 0 replies
[ 76.02s] meanwhile: a new client is served: True; the transfer of the victim is committed: True
[ 77.01s] R0 (S): data file: checkpoint=2879 sync_op_min..max=992..2911 copies of the reply of V: 0
[ 77.69s] R1 (P): data file: checkpoint=2879 sync_op_min..max=0..2911 copies of the reply of V: 0
[ 78.38s] R2 (L): data file: checkpoint=2879 sync_op_min..max=0..1951 copies of the reply of V: 0
RESULT: BUG: the victim is locked out, no replica has its reply
```

Use `--mode sector-error` for the bad-sector case.

A deterministic in-tree test shows the same loss on unmodified replica code:

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/MC-7/worktree
git apply ../fix/1-regression-tests.patch
/mnt/run/tigerbeetle/zig/zig build test:unit -- "client repl"
```

```
error: 'vsr.replica_test.test.Cluster: sync: client reply survives loss of one replica' failed:
       expected 1, found 2
```

The client has 1 reply instead of 2; this code base passes the actual value first.

### Suggested fix

I wrote and tested two patches. Reverting PR #3023 is not an option, because its deadlock returns (the third new test blocks).

- **Keep** (`fix/2-keep-replayed-reply.patch`): when a synced replica executes an op again and its reply is missing, it stores the recreated reply. This is about 15 lines and showed no downside. It does not cover ops at or below the checkpoint, which matter if S was slow to execute.
- **Wait** (`fix/3-wait-for-replies.patch`): `op_prepare_ok_max()` also requires the client replies. My tests showed it needs three more changes:
  - ignore replies that the log already supersedes
  - re-send withheld acknowledgements once the replies are there
  - request missing replies in random order

| Check | Unmodified | Keep | Wait | Both |
|---|---|---|---|---|
| Lost messages, then P lost | locked out 6/6 | answered 3/3 | answered 3/3 | answered 4/4 |
| One bad sector on P | locked out 6/6 | answered 3/3 | answered 3/3 | answered 4/4 |
| New test: reply survives | fails | passes | passes | passes |
| New test: checkpoint not durable without replies | fails | fails | passes | passes |
| New test: no deadlock on a superseded reply | passes | passes | passes | passes |
| 61 existing `Cluster:` tests | pass | pass | pass | pass |
| 36 VOPR seeds | pass | pass | not run | pass |

I recommend applying "keep" first. "Wait" closes the remaining gap but costs availability: while a needed reply can't be fetched, P and L stop at commit 1959 until S returns. If the reply is gone for good and S is lost too, they stay blocked. That trade-off is the maintainers' decision.

None of the 109 VOPR seeds I ran with full logs ever withheld an acknowledgement for a missing reply. The liveness of "wait" therefore rests on the in-tree tests and the real-process runs.

**Reproduction test** · [reply_lost_with_one_replica.py](<repro/test_bugMC-7_reply_lost_with_one_replica.py>)

## Bug 8: Client waits forever for its reply because one unobtainable reply in a lower slot blocks the repair of all other client replies

**Likelihood** · Low · Needs three faults together: one replica far behind, a second one down, and a damaged stored reply on the third, while a client still awaits its answer.

**Limits** · The damage was injected by overwriting one disk sector

**Location**: src/vsr/replica.zig:7767

### Impact

A client can wait forever for the reply to a committed request, although a running and connected replica has that reply on its disk. The cause is one damaged reply that belongs to another client, which got it long ago.

I observed two outcomes with the unmodified binary, three replicas and a real client (`tigerbeetle repl`):

- **No answer from the lagging replica.** A client that could reach only this replica was still waiting after 60 s. The replica holding its reply was connected to the lagging one the whole time.
- **The reply is lost for good.** The lagging replica and a freshly recovered one never fetched the reply. After the only replica that had it was lost, the client kept waiting, even with both remaining replicas connected.

**Recovery:**
- The first outcome lasts until the blocking reply becomes available or its slot is written again. That needs a new request from its owner, or enough clients (64 sessions) to evict the old session.
- The second never ends. The client must be restarted, and it never learns the result of its request.

**Limits:** A client that can reach the replica with the good copy gets its reply from there while that replica lives. The trigger needs three faults together: one replica far enough behind to state-sync, a second one down, and a damaged reply on the third.

### Trigger scenario

There are three replicas: R0, R1 (primary) and R2. Client c1 owns reply slot 0, has its reply and has terminated. Client c2 owns slot 1.

1. R0 is down. The request of c2 commits on R1 and R2, but c2's network fails before the reply arrives. Other clients commit enough requests (2,300 in the test) that R0 will need a state sync.
2. The sector with c1's reply goes bad on R1.
3. R2 fails. R0 restarts and state-syncs from R1. It now misses the replies to both c1 and c2.
4. R0 asks for c1's reply over and over. R1 cannot read it and stays silent, as designed. R0 never asks for c2's reply.
5. Then one of these happens:
   - c2's network comes back, except for its link to R1. c2 repeats its request to R0, which cannot answer.
   - R2 is replaced with `tigerbeetle recover`. All three replicas run, but R0 and R2 are both stuck at c1's reply. Later R1 is lost for good, and c2's network comes back completely.

### Root cause

`repair()` requests one missing reply per call and always takes the lowest faulty slot (`src/vsr/replica.zig:7767`):

```zig
if (self.client_replies.faulty.first_set()) |slot| {
    // Repair replies.
```

The bit is cleared only when the reply in this slot is written. Nothing records earlier attempts, so if no peer can provide this reply, every later call requests it again. No other code sends `get_reply`.

The existing protections do not help:

- **Silent peer:** A peer that cannot read the reply does not answer (`src/vsr/replica.zig:3264-3284`), so the requester never learns that it should move on. The peer also marks its own copy as faulty and gets stuck at the same slot.
- **Random target:** `choose_any_other_replica()` (`:4295`) varies the peer, not the slot.
- **Backup answers:** A backup answers a repeated request only from its own copy. Without one it drops the request silently (`:6743-6751`).
- **Slot reuse:** A terminated client keeps its slot until its session is evicted.

### Reproduction

Test: `repro/test_bugMC-8_reply_repair_blocked.py`. It takes about 2 minutes, and `--bin` selects another binary.

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output
timeout -k 10s 280s python3 -I repro/test_bugMC-8_reply_repair_blocked.py --window 60 --logs $PWD/confirmation/MC-8/logs/run4 < /dev/null
```

The only injected condition is one 4 KiB sector of R1's data file, overwritten with random bytes. The processes, `kill -9`, cut network links and `tigerbeetle recover` are all real. No source was modified.

| Method | Reproduced |
|---|---|
| State injection | 7/7 |
| State injection | 5/5 |

The first row is the case where c2 reaches only R0 (`link-bug` in the output). One of its trials ran without `--development`, with direct I/O. The second row is the case where R1 is lost later (`loss-bug`).

Decisive output, exit status 0 (c3 is another finished client, in slot 2):

```
[    link-bug   26.1s] latent sector error on R1: the reply in slot 0 (op 3) is damaged
[    link-bug   28.3s] ok:   R0 has state-synced (sync: ops=0..1951/0..1951), and the cluster commits with R0 and R1
[    link-bug  100.4s] ok:   BUG: R0 has sent 2152 get_reply for the reply to c1, 0 for the one to c2 and 0 for the one to c3 (its repair timer fired 739 times)
[    link-bug  100.4s] ok:   BUG: c2 still waits after 60 s: its request reached R0 7 times, R0 could not read the reply 7 times and sent 0 replies
[    link-bug  100.4s] ok:   R1 has the reply to c2 on its disk all the time, R0 does not have it
[    link-bug  100.4s] the damaged sector of c1 on R1 is restored; nothing else changes
[    link-bug  101.0s] ok:   R0 has the replies to c1, c2 and c3 after 0.6 s
[    link-bug  108.2s] ok:   c2 got its reply 7.2 s after R0 got it
[    loss-bug   62.2s] ok:   30 s later the reply to c2 is on the disks of [1]
[    loss-bug   62.3s] R1 is lost with its disk
[    loss-bug   62.9s] ok:   R0 and R2 serve other clients; the transfer of c2 exists
[    loss-bug  122.9s] ok:   BUG: c2 still waits after 60 s: its request reached R0 16 times and R2 8 times, they sent 0 replies
[    loss-bug  122.9s] ok:   BUG: no replica has the reply to c2 any more: it is lost for good
```

Expected: a damaged reply affects only its own client, so c2 gets its reply. That is what happened in all controls:

| Control | c2 served | Time until c2 got its reply |
|---|---|---|
| No damage, c2 reaches only R0 (`link-control`) | 3/3 | 4.6 to 16.2 s |
| No damage, R1 lost later (`loss-control`) | 3/3 | 4.7 to 7.8 s |
| Same damage, but in a slot behind c2 (`link-higher`) | 3/3 | 1.5 to 4.4 s |

The last control differs from the failing case only in which reply is damaged.

### Suggested fix

Remember the slot that was requested last and continue with the next faulty slot, wrapping around. Commit `1717efc22` ("rotate the queue to avoid starvation of block repair requests") fixed the same pattern for grid blocks this way. I have not tested this fix.

It would not end the state sync while the damaged reply stays unobtainable. In the last control c2 was served, but in the two runs where the damaged reply was inside the synced range, R0's sync still did not finish.

Two tests would catch the bug:

- **Unit test:** a variant of "Cluster: repair: corrupt reply" (`src/vsr/replica_test.zig:704`) with two clients, where the lower slot cannot be repaired.
- **Simulator:** a check that replies available in the core were repaired. Today `core_missing_reply` (`src/vopr.zig:1287`) excuses the whole run as soon as one reply is missing.

**Reproduction test** · [reply_repair_blocked.py](<repro/test_bugMC-8_reply_repair_blocked.py>)

## Bug 9: Replica panics after a state sync when it is asked for a reply that it is still writing to disk

**Prior report** · [#1486](<https://github.com/tigerbeetle/tigerbeetle/issues/1486>) · Partly reported

**Already known** · a state sync leaves reply writes in progress, and `read_reply_sync` panicked when such a write did not match the synced session table, fixed by PR #1489 and PR #2444

**New here** · the panic when the synced table names exactly the reply being written, still present on `main` at `aea893f02`

**Likelihood** · Low · Needs a replica cut off long enough to resync, an unusually slow disk write of one reply, and a request for that reply within a fraction of a second.

**Limits** · Shown only in TigerBeetle's simulator, not on a real cluster

**Location**: src/vsr/client_replies.zig:176

### Impact

A replica that is catching up after a lost connection can crash with `panic: reached unreachable code`. It stays down until something restarts it.

- **Recovery:** a restart is enough. I crashed the replica in this state and restarted it in 1,996 runs. It recovered every time, and all replicas reached the same commit.
- **Data:** no run showed lost or wrong data.
- **Likelihood:** it needs a slow disk write. With otherwise fast disks and links, the panic appeared once the write of one reply took 400 ms or longer.
- **Most exposed setup:** the recommended layout of six replicas with two per site. Both replicas of a cut-off site catch up together and ask each other for replies.
- **Not tested:** while the replica is down, a 3-replica cluster cannot survive another failure.

### Trigger scenario

This uses six replicas in three sites. R2 and R3 share a site.

1. R2 receives the prepare for op X. Its site then loses the connection, so R2 does not know that X is committed.
2. The rest of the cluster commits X and moves on, usually by two checkpoints (1,920 operations in production). The client of X sends nothing newer.
3. The connection returns. R2 commits X and starts to write its reply. This write is slow.
4. R2 receives a `view` message with a newer checkpoint and starts a state sync. The reply write continues.
5. R2 opens the session table of the new checkpoint. The table names the reply to X, so R2 marks that reply as missing while still writing it.
6. R3 asks R2 for this reply with `get_reply`, and R2 panics. A repeated request from the client of X has the same effect.

R2 also repairs the reply itself, which ended the bad state after 70–440 ms. The request in step 6 must arrive before that.

### Root cause

- **The sync does not wait for reply writes.** `sync_superblock_update_start` clears all `faulty` marks (`src/vsr/replica.zig:10557-10560`) but lets reply writes continue. A normal checkpoint does wait for them (`replica.zig:5068`).
- **The marking ignores writes in progress.** `client_sessions_open_callback` marks every reply in the synced range as faulty (`replica.zig:1005-1011`). Line 999 notes that writes may be in progress, but nothing checks which replies they are.
- **The reader rules this state out.** `read_reply_sync` handles a write that does not match the session table (`client_replies.zig:166-174`). For a write that matches, it asserts that the slot is not faulty (line 176).

Two callers reach the assertion:
- `on_get_reply` (`replica.zig:3241`), which also serves requests during a sync.
- `on_request_repeat_reply` (`replica.zig:6710`), which backups also run for repeated client requests.

Releases are built with `ReleaseSafe`, so the assertion is active in production.

### Reproduction

The test is `repro/test_bugMC-9_sync_reply_write.zig`, with `repro/test_bugMC-9_sync_reply_write.sh` to build and run it. It drives the unmodified replica and client code in TigerBeetle's own simulator, and no TigerBeetle source is changed.

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro
OUT=/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/MC-9/final JOBS=44 ./test_bugMC-9_sync_reply_write.sh
```

| Method | Reproduced |
|---|---|
| Public API | 3/2000 |
| Public API | 0/2000 |
| Public API | 0/600 |
| Controlled timing | 192/1000 |
| Controlled timing | 2/1000 |
| Controlled timing | 43/100 |
| Controlled timing | 1/100 |

The rows, in order:
1. Random latencies in the ranges of TigerBeetle's fuzzer (VOPR) and one site partition at a random moment, with two replicas per site.
2. The same, with one replica and the client in the cut-off site.
3. The unmodified VOPR, 600 seeds. 108 of them were cut off at 45 s.
4. Fast disks and links, where only R2's write of this one reply takes 2 s, with two replicas per site.
5. The same, with one replica and the client in the site.
6. Row 4 with the production log length, checkpoint interval, pipeline and I/O limits.
7. Row 5 with those production values.

I ran every panicking seed again in a Debug build. All 241 panics are the assertion at line 176.

Decisive output for row 1, seed 31 (`harness-debug --mode=natural --scenario=peer --seed=31`, exit status 134):

```
[ 20910 ms] the site is cut off: R2 has op=6 commit_min=5
[ 87750 ms] the site is connected again: R0 has commit_min=58 checkpoint=39, R2 has op=6 commit_min=5
[ 87800 ms] R2 starts to write the reply of op 6 (commit_min=6)
[ 89510 ms] R2 synced to checkpoint 39: the reply of op 6 is marked missing while R2 is writing exactly this reply (since 1710 ms)
thread 2540124 panic: reached unreachable code
src/vsr/client_replies.zig:176:19: 0x1414a7e in read_reply_sync (vsr.zig)
            assert(!client_replies.faulty.is_set(slot.index));
src/vsr/replica.zig:3241:52: 0x1409d83 in on_get_reply (vsr.zig)
```

The client path (`--mode=slow --scenario=client --seed=141`, exit status 134):

```
[ 42040 ms] R2 synced to checkpoint 39: the reply of op 6 is marked missing while R2 is writing exactly this reply (since 230 ms)
src/vsr/client_replies.zig:176:19: 0x1414a7e in read_reply_sync (vsr.zig)
src/vsr/replica.zig:6710:52: 0x14cf143 in on_request_repeat_reply (vsr.zig)
src/vsr/replica.zig:6476:53: 0x14e51d8 in ignore_request_message_backup (vsr.zig)
```

**Expected:** R2 sends the reply, which it still has in memory, or ignores the request. It should not crash.

**How slow the write must be** (100 seeds each, two replicas per site):

| Write takes | Bad state seen | Panic |
|---|---|---|
| 10, 100 or 200 ms | 0 | 0 |
| 300 ms | 49 | 0 |
| 400 ms | 83 | 7 |
| 500 ms | 97 | 10 |
| 1,000 ms | 100 | 16 |

With one replica and the client in the site, the same sweep gave no panic at any duration.

### Suggested fix

Do not mark a reply as missing while exactly this reply is being written:

```zig
// src/vsr/replica.zig:1009
const entry_faulty = entry.header.size > @sizeOf(Header) and
    !self.client_replies.writing_reply(&entry.header);

// src/vsr/client_replies.zig
pub fn writing_reply(client_replies: *ClientReplies, header: *const vsr.Header.Reply) bool {
    var writes = client_replies.writes.iterate();
    while (writes.next()) |write| {
        if (write.message.header.checksum == header.checksum) return true;
    }
    return false;
}
```

`reply_durable` stays false until the write ends, so the sync is still not reported as complete too early.

This source change has not been built. I emulated its effect in the test by clearing the mark before R2 reads any message. On the 2,000 seeds of rows 4 and 5, the panics went from 194 to 0.

**Reproduction test** · [sync_reply_write.sh](<repro/test_bugMC-9_sync_reply_write.sh>)

## Bug 10: Two of three replicas can never elect a primary after a state-synced replica loses power with a checkpoint block unwritten and the primary is lost

**Prior report** · [#2221](<https://github.com/tigerbeetle/tigerbeetle/pull/2221>) · Partly reported

**Already known** · a syncing replica could count towards the durability of its checkpoint while tables were missing, fixed in 0.16.0

**New here** · it still does so while the checkpoint's own free set, client sessions or manifest blocks are not yet written, and the cluster can then be stuck for good

**Likelihood** · Low · Needs a lagging replica, a disk write that hangs for seconds on a syncing one, a power loss before it completes, and then the loss of the primary.

**Limits** · Shown in a simulated cluster with one disk write delayed; six-replica clusters were not tested

**Location**: src/vsr/replica.zig:10800

### Impact

A three-replica cluster that loses one machine stays unavailable, although the other two are up, connected and have working disks. In the reproduction their clients got no reply for 600 s of simulated time, while 147 view changes started and none completed. Nine restarts of the two replicas did not help. Neither did `tigerbeetle recover` for the lost one, which needs a cluster that can change views.

No committed operation is lost: in ten outages that I checked, each one was still in the log of one of the two replicas. But I found no supported way to make the cluster execute them. It recovers only if the lost primary returns with its data file.

The required sequence of faults is rare. I reproduced it with three replicas on `main` (`aea893f02`). With the recommended six, three replicas must have a checkpoint, so more machines would have to fail; I did not test that.

### Trigger scenario

Three replicas; no special configuration is needed. The names are those of the test: a0 is the primary, b1 lags behind, b2 state syncs. The numbers are those of the unit test configuration (32 log slots): checkpoint 39 is created when op 43 commits, and ops above 47 commit only if a quorum has that checkpoint.

1. b2 was offline for more than one checkpoint.
2. a0 commits op 43 and creates checkpoint 39. b1 has acknowledged op 43, but goes offline before its own checkpoint 39 is on disk.
3. b2 comes back and state syncs to checkpoint 39. One write of a block of the checkpoint itself (free set, client sessions or manifest) hangs on b2's disk.
4. b2 opens the checkpoint and acknowledges op 48. a0 commits the op, so the checkpoint now counts as durable.
5. b2 loses power before the write completes and before it reaches its next checkpoint. a0 is lost before b2 can fetch the block again.
6. b1 and b2 come back. Neither has the block.

Two conditions limit how often this can happen:

- **The write must hang for seconds.** b2 first has to catch up with the log, which took 2.5 to 16 s in the tests. An ordinary write took at most 240 ms there and was always done in time. A disk that stalls until its machine is reset would fit; `docs/concepts/safety.md:88` counts very slow disks among the tolerated faults.
- **b1 must be unable to finish checkpoint 39 alone.** This is so if it went offline before learning that op 43 is committed. If its log already proves the commit, b1 replays the log after the restart. It still gets stuck if that takes longer than about 6 s, because the next view change interrupts the replay (also reproduced). In production a replay covers up to 992 ops.

### Root cause

b2 vouches for a checkpoint without checking that the checkpoint's own blocks are on its disk:

- `on_block` first gives a received block to the waiting reads (`src/vsr/replica.zig:3499`) and then starts to write it (`:3538`). b2 can therefore open its state machine (`:1035`) while these writes are pending.
- `sync_grid_done()` (`:10800-10805`) decides whether b2 may vouch for the checkpoint. It looks at `state_machine_opened` and the tables, but not at pending writes. `op_prepare_ok_max()` (`:7172`) then allows acknowledgements beyond the trigger plus pipeline, and `sync_enqueue_tables()` sends the withheld ones (`:10893-10899`).
- According to `docs/internals/sync.md:150-153`, such a `prepare_ok` "signals that the replica has a recent checkpoint fully synced". For client replies the code does check the disk (`reply_durable`, `:10780-10798`).

After the power loss, the wrong claim blocks both replicas:

- When b1 is primary, it sees from `commit_max` that the next checkpoint is durable and gives way unconditionally (`:2689`).
- When b2 is primary, it cannot open its checkpoint, so `repair()` returns early (`:7618`) and the view never starts.
- b1 cannot execute its log in the meantime: during a view change only the primary may commit (`:4687`).

### Reproduction

`repro/test_bugMC-10_sync_vouches_before_written.sh` appends a test to `src/vsr/replica_test.zig` in a temporary clone and runs it on the unmodified server code. The test only chooses when replicas stop and start, and delays the completion of one write on the simulated disk of b2. The variant with the interrupted replay also slows down the reads of b1's disk. The test drops no messages and edits no state.

| Method | Reproduced |
|---|---|
| Public API | 0/400 |
| Controlled timing | 80/80 |
| Controlled timing | 17/300 |

- **0/400**: ordinary write times, b2 loses power at a random moment (`--batch natural 200`, with and without `--read-only`).
- **80/80**: the client sessions block hangs, b2 loses power once it has vouched (`--batch targeted 40`, both).
- **17/300**: a random write of b2 hangs, and b2 loses power at an independent random moment (`--batch any 150`, both). The hung write was a free set block in 8 outages, a client sessions block in 7 and a manifest block in 2. No outage occurred when any other write hung (255 runs).

Command for the scenario and its controls (about 100 s):

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output
ZIG=/mnt/run/tigerbeetle/zig/zig repro/test_bugMC-10_sync_vouches_before_written.sh confirmation/MC-10/worktree
```

Output on the affected code (excerpt, exit status 1):

```
[   28.94 s] b2 received the client_sessions block of checkpoint 39 (address=47). The write hangs
[   29.33 s] b2 has opened checkpoint 39
[   36.07 s] a0 has committed op 48: b2 has claimed to have checkpoint 39
[   36.07 s]     block on disk: a0=true b2=false
[   36.43 s] b2 loses power, a0 is lost for good
[   46.43 s] b1 and b2 are online again
[   46.43 s]     block on disk: b1=false b2=false
[  646.43 s] UNAVAILABLE: no reply in 600 s, 7 clients wait, 147 view changes were started
[  646.43 s]     b1: status=view_change view=148 op=43 commit=39/39 checkpoint=19 state_machine_opened=true
[  646.43 s]     b2: status=view_change view=148 op=53 commit=39/49 checkpoint=39 state_machine_opened=false
[  646.43 s]     messages from b2 to b1: 680 join_view, 2180 get_blocks
FAIL (ClusterUnavailable)
```

With `SYNC_VOUCH_LOG=1` the replicas show the cycle, which repeats every three views (b1 is replica 2, b2 is replica 0):

```
[replica] (info): 2V: on_join_view: view=2 quorum received
[replica] (warn): 2V: on_join_view: lagging primary; forfeiting (view=2..3 checkpoint=19..39)
[replica] (info): 0V: on_join_view: view=3 quorum received
```

Expected: two of three replicas are a quorum, so they start a view and answer the clients.

Controls on the same affected code recover:

- The hung write completes before the power loss: first reply after 9.9 s.
- a0 returns with its disk after 60 s of outage: first reply 2.0 s later.
- b1's log proves the commit and the replay is fast: first reply after 8.5 s.

### Suggested fix

Do not finish the sync while blocks other than tables are still being repaired. `GridBlocksMissing` already tracks a block until its write completes, and `grid_repair_block_callback()` calls this function again after each write. In `sync_enqueue_tables()`:

```diff
             if (self.grid_repair_tables.executing() == 0) {
                 assert(self.sync_tables.?.next(&self.state_machine.forest) == null);

+                if (self.grid.blocks_missing.enqueued_blocks_repair >
+                    self.grid.blocks_missing.enqueued_blocks_repair_scrub)
+                {
+                    log.debug("{f}: sync_enqueue_tables: waiting for checkpoint blocks", .{
+                        self.log_prefix(),
+                    });
+                    return;
+                }
+
```

The full patch is `confirmation/MC-10/candidate_fix.patch`; pass it to the script with `--fix`. Tested:

- All scenarios above recover, the main one after 25.8 s. The two batches with a hanging write give 0/80 and 0/300 outages with the same seeds.
- All 259 unit tests pass, and VOPR seeds 1 to 108 pass, as they do without the patch.

The patch prevents the wrong claim. It does not free a cluster that is already stuck, because b1 would still give way (from reading the code, not tested).

**Reproduction test** · [sync_vouches_before_written.sh](<repro/test_bugMC-10_sync_vouches_before_written.sh>)

## Bug 11: A client is told that its session was evicted although the session is alive, when a partition leaves it in contact with a replaced primary

**Prior report** · [#662](<https://github.com/tigerbeetle/tigerbeetle/issues/662>) · Partly reported

**Already known** · a replaced primary can evict a live client when the reply to its `register` carries an old view, fixed in 2023 by PR 679

**New here** · the same false eviction through a backup that replies before its new log view is durable, possible since 0.16.58

**Likelihood** · Low · Needs two failovers in a row and a partition that leaves the client talking to a replaced primary at the moment it sends its first request.

**Limits** · Partitions came from a message-dropping proxy; duplicate work after a retry was not tested

**Location**: src/vsr/replica.zig:9021, src/vsr/replica.zig:6679, src/vsr/client.zig:444

### Impact

An application's request fails with `ClientEvictedError` although its session is alive. The cluster executes that same request anyway: in all 18 hits the account existed afterwards.

The client object does not recover. In all 16 hits with the Python client, it still failed after the network had healed completely, while a new client worked. In the 2 hits with `tigerbeetle repl`, the process panicked.

This was seen on the official 0.18.2 release with five replicas, and on commit `aea893f` with four, five and six replicas (six is the recommended size). According to the code, every release since 0.16.58 is affected.

It needs two view changes in a row and a cut-off primary that the client can still reach, so it should be rare. The path only affects what the client is told; nothing suggests damage to server data.

Possible further harm, not tested:
- An application that reads the error as "not executed" and retries with new IDs would do the work twice.
- `docs/reference/sessions.md:50` says this error most likely means too many clients, which would mislead an operator. Only 3 of 64 sessions were in use here.

### Trigger scenario

The cluster has four or more replicas, and the only fault is lost messages. Times are from a captured run on release 0.18.2 with five replicas, R0 to R4.

| Seconds | Event |
|---|---|
| 9.10 | A partition leaves the client, R1 (primary of view 1) and R3 on one side. |
| 9.85 | R1 prepares the client's `register` as op 6. Only R3 receives it, so it cannot commit. |
| 18.14 | R1 and R3 have lost contact. R2 is elected for view 2 with the votes of R0 and R4, which do not have op 6. R2's own messages reach no replica. |
| 23.41 | R3 is elected for view 3 and commits op 6. The client cannot reach R3. |
| 27.10 | R1 is back in contact with R0, R3 and R4. The client can reach only R1 and R2. |
| 27.169 | R3's `view` message tells R1 that op 6 is committed. |
| 27.170 | R1 commits op 6 and replies with view 1. The client sends its first request, marked view 1, to R1 and to one random other replica, here R2. |
| 27.171 | R2 does not know the session and sends an eviction with view 2, which the client accepts. R1 has forwarded the request to R3, which executes it as op 7. |

### Root cause

1. **The reply carries an old view.**
   - When a `view` message arrives, the backup enters the new view and commits in the same handler (`src/vsr/replica.zig:2993-2997`). The superblock write for the new view has only been started (`10190-10192`).
   - `send_reply_message_to_client` compares the reply with the *durable* log view, which is still 1, and sends it unchanged with view 1 (`9021`).
   - The comment just above (`9013-9016`) says the client must learn the newer view first, because it might otherwise contact the old primary.
2. **The replaced primary evicts without checking what it has committed.**
   - On a request from an unknown session, it sends `no_session` (`6663-6681`) and relies only on the client's view number for safety.
   - The ping path also requires `commit_min >= session` (`6072-6073`). The request path does not.
3. **The client accepts.** It ignores only evictions from a view older than the one it knows (`src/vsr/client.zig:444`). Here it knows view 1 and the eviction has view 2.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 5/20 |
| Public API | 0/20 |
| Public API | 2/20 |
| Public API | 4/20 |
| Public API | 3/20 |
| Controlled timing | 4/20 |

- **Rows 1 and 2:** release 0.18.2 with the PyPI client, five and six replicas.
- **Rows 3 to 5:** commit `aea893f` with six replicas (REPL), six replicas (Python) and five replicas (Python).
- **Row 6:** commit `aea893f` with four replicas (Python) and symmetric partitions only. Links change when the proxy sees certain messages pass.

The rate is low because R2 must be the client's random second target: 1 in 4 with five replicas, 1 in 5 with six. In the 0/20 row the client got the old view in 16 trials, but its first request never went to R2.

**Test:** `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugMC-11_live_session_evicted.py`. It runs real `tigerbeetle` processes and an official client. TCP proxies between them drop messages per link and direction, and never create, change or reorder one. No source was modified. Level 0 was enough.

**Command for row 1:**
```
timeout -k 10s 420s python3 /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugMC-11_live_session_evicted.py --method=fixed --replicas=5 --client=python --python-client=/dev/shm/mc11-release/py --binary=/dev/shm/mc11-release/bin/tigerbeetle --trials=20 --jobs=10 --output=/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/MC-11/logs/L0_fixed_n5_python_release_0.18.2 --data=/dev/shm/mc11 < /dev/null
```
The release files are now in `.specular-output/confirmation/MC-11/release-0.18.2/` (`tigerbeetle` and `py`), so adjust those two paths to repeat it.

**Output** (exit code 1; `S` is R2, `T` is R3, `victim` is the client):
```
live session evicted: 5/20 trials (harness errors: 0; 84 s)

The first one, trial 6:
  client_output:
    create_accounts: ClientEvictedError: Client was evicted.
    lookup_accounts, same client, healed network: ClientEvictedError: Client was evicted.
    lookup_accounts, new client: [777]
  replies_to_register:
    27.170 R1 -> victim reply view=1 client=3f96fff7 op=6 commit=6 request=0 operation=2
  requests_after_register:
    27.170 victim -> R1 request view=1 client=3f96fff7 session=6 request=1 operation=146
    27.170 victim -> R2 request view=1 client=3f96fff7 session=6 request=1 operation=146
  evictions:
    27.171 R2 -> victim eviction view=2 client=3f96fff7 reason=no_session
  answer_of_T_to_the_same_request: reply view=3 client=3f96fff7 op=7 commit=7 request=1 operation=146
  mechanism: True
```
Server logs of the same trial (long lines cut at `…`):
```
13:44:47.363Z debug(replica): 1n: view_durable_update: view_durable=3..3 log_view_durable=1..3
13:44:47.363Z debug(replica): 1n: execute_op: executing view=3 primary=false op=6 … (register)
13:44:47.363Z debug(replica): 1n: execute_op: replying to client: Reply{ … .view=1, …
13:44:47.364Z debug(replica): 1n: view_durable_update_callback: (view_durable=3 log_view_durable=3)
13:44:47.364Z warning(replica): 2N: on_request: no session (client=84525399885223282632298514446636539569)
13:44:47.364Z warning(replica): 2N: sending eviction message to client=84525399885223282632298514446636539569 reason=no_session
```

**Decisive lines:**
- R1 replies with view 1 while executing in view 3, 1 ms before its log view is durable.
- R2 then evicts the client.
- R3 still answers the same request with a normal reply, so the session is alive.

**Expected:** `create_accounts` returns `CREATED` and the client stays usable.

**Control:** 0/20. The four-replica schedule was repeated, but the client first got R3's reply, which carries view 3. R2 was asked 39 times and ignored every request (`2N: on_request: ignoring (view=2 header.view=3)`).

Over all 140 trials, R2 answered 29 of 29 view-1 requests with an eviction, and 0 of 60 view-3 requests.

### Suggested fix

Neither change was tested.

1. **Narrow fix:** use the ping path's condition on the request path, before the eviction at `src/vsr/replica.zig:6679`:
   ```zig
   if (self.commit_min < message.header.session) return true; // We may not know this session yet.
   ```
   The client then retries with other replicas. A replica that has committed up to the session's op has executed that `register`, so a session missing there really was evicted. In all 29 evictions R2 had executed only up to op 5 and the request named session 6, so this check would have stopped each one.
2. **Root cause:** a backup should skip a reply that is older than its own log view while that log view is not yet durable. The client's retry then gets the reply with the current view. This restores the rule from PR 679.

**Reproduction test** · [live_session_evicted.py](<repro/test_bugMC-11_live_session_evicted.py>)

## Bug 12: New clients are evicted as "too new" by an old primary that was cut off during an upgrade, although the cluster already runs their release

**Prior report** · [#679](<https://github.com/tigerbeetle/tigerbeetle/pull/679>) · Partly reported

**Already known** · an old primary evicted clients with a session that had not learned the newer view, fixed in 2023

**New here** · a newly started client, which knows no view yet, is evicted as too new by a primary left on the old release

**Likelihood** · Medium · Needs an upgrade plus a partition that separates the primary from the other replicas but not from clients; the window stays open as long as the partition lasts.

**Limits** · The partition was emulated on one host, and only the Python client was run

**Location**: `src/vsr/replica.zig:6353` (requests), `src/vsr/replica.zig:6111` (client pings)

### Impact

An application that starts with the upgraded client library can get `ClientReleaseTooHighError: Client was evicted: release too new.` on its first call, although the cluster already runs that release and serves other clients. The error comes from the old primary, which is cut off from the other replicas and still on the old release.

- **Who is hit:** new clients that reach the old primary before they have heard from the new one. In 12 cluster runs, 149 of 240 applications were rejected. With replica 0 as the old primary, which a new client always contacts first, it was 80 of 80. With replica 1 or 2 it was 69 of 160.
- **Recovery:** a rejected client never recovers. In every run it still failed after the network was repaired and all replicas had upgraded, so the application has to create a new client. New clients work again once the partition ends; the old primary then upgraded by itself in every run.
- **Wrong advice:** the client logs "your client is too new; downgrade to the same version as your cluster". An operator who follows this undoes a correct client upgrade.
- **Not affected:** clients that already know the newer view ignore the eviction. From reading the code, no data is lost: a client that accepts such an eviction has had no reply yet, so it has sent only its registration.

### Trigger scenario

The trigger is an upgrade plus a partition that separates the primary from the other replicas but not from the clients. I tested it with three replicas.

1. Replica 1 is the primary of view 1. The operator replaces the binary on all replicas, as `docs/operating/upgrading.md` describes.
2. Replica 1 loses its connections to replicas 0 and 2. This can happen any time after it has announced the new release in its pings and before it has restarted into it.
3. Replicas 0 and 2 elect a new primary, finish the upgrade and serve clients on the new release. Replica 1 stays on the old release and still considers itself the primary of view 1.
4. An application starts with the new client library. Its client sends its registration to replica 0 and to one other replica chosen at random, and repeats this until it gets an answer.
5. If replica 1 receives the registration, it answers with the eviction `client_release_too_high`. If that arrives before the new primary's answer, the client accepts it and the application gets the error.

A client ping that reaches the old primary can have the same effect. This needs a client that has already waited 30 s, because the ping sent at start is dropped before a connection exists (`src/clients/c/tb_client/context.zig:392`, `src/message_bus.zig:906-913`).

### Root cause

- **The old primary does not check whether it was replaced.** Both sites (`src/vsr/replica.zig:6345-6358` and `src/vsr/replica.zig:6102-6117`) compare the client's release only with the replica's own and evict at once. The only condition on the sender is `primary()` (`src/vsr/replica.zig:6954-6957`), which reflects the replica's own view.
- **A cut-off primary keeps that role.** Abdication (`src/vsr/replica.zig:3702-3713`) only stops its heartbeats (`src/vsr/replica.zig:11428`).
- **The existing protection needs a client that knows a view.** Clients ignore evictions from views older than their own (`src/vsr/client.zig:444-450`), and replicas ignore requests from newer views (`src/vsr/replica.zig:6312`). A new client has `view = 0` (`src/vsr/client.zig:95`), so neither check applies.
- **The other replicas can finish the upgrade alone.** Every replica must have announced the new release (`src/vsr.zig:1257-1261`), but the last announcement never expires (`src/vsr/replica.zig:1867-1891`, `src/vsr/replica.zig:4031-4041`).
- **The eviction is final.** The client sets `evicted` (`src/vsr/client.zig:481`), and tb_client completes every batch with `ReleaseTooHigh` (`src/clients/c/tb_client/context.zig:547`).

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 6/20 |
| Public API | 12/20 |
| Public API | 14/20 |
| Public API | 20/20 |
| Controlled timing | 20/20 |
| Controlled timing | 2/20 |
| Public API | 11/20 |
| Public API | 7/20 |
| Public API | 20/20 |
| Public API | 15/20 |
| Controlled timing | 2/20 |
| Controlled timing | 20/20 |

Each row is one cluster run with 20 application starts; each application is its own process with one client.
- **Rows 1-6:** the old primary runs this commit, built as release 0.18.1.
- **Rows 7-12:** it runs the published 0.18.1, whose code at both sites is identical.
- **All rows:** the upgrade goes to the published 0.18.2, with the published Python client 0.18.2.
- **Controlled timing:** the script holds back the applications' network until shortly before their 30 s ping, to reach the ping path.

**Test:** `.specular-output/repro/test_bugMC-12_stale_primary_evicts_upgraded_client.py`. It starts three real replicas that reach each other through TCP forwarders, replaces the binaries, and switches off the primary's forwarders. No source code was changed and no state was injected.

Command for row 1 (about 20 s):

```bash
W=/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output
M=$W/confirmation/MC-12
mkdir -p /dev/shm/mc12
timeout -k 10 110 python3 -I $W/repro/test_bugMC-12_stale_primary_evicts_upgraded_client.py \
  --old $M/build/head/tigerbeetle --new $M/dl/0.18.2/tigerbeetle --client-lib $M/dl/wheel \
  --work /dev/shm/mc12 --keep-logs $M/logs/final/request-stale1-during \
  --cut during --stale 1 < /dev/null
```

Output:

```
[  0.1s] OLD = 0.18.1+aea893f, NEW = 0.18.2+45b27ba, network fault: during
[  4.1s] replica 1 is the primary of view 1, all replicas run 0.18.1
[  8.1s] replica 1 loses its connections to replicas 0 and 2
[ 12.5s] the cluster has upgraded: replicas 0 and 2 run 0.18.2, replica 0 is the primary of view 3
[ 12.5s] replica 1: release 0.18.1, primary of view 1, new release available: True
[ 14.2s] applications with client 0.18.2, stale primary reachable:   6x ClientReleaseTooHighError: Client was evicted: release too new., 14x ok: CREATED
[ 14.2s] applications with client 0.18.2, stale primary unreachable: 20x ok: CREATED
[ 18.2s] network repaired: replica 1 runs 0.18.2, backup of view 3
[ 19.2s] applications with client 0.18.2, after the repair:           20x ok: CREATED
[ 19.2s] a client evicted before the repair, same object, next request:  ClientReleaseTooHighError: Client was evicted: release too new.

the 6 rejected applications were evicted by replica 1 on a request: 6, on a ping: 0
evictions sent by replica 1 on a request: 9, on a ping: 0
  2026-12-24 14:09:55.558Z warning(replica): 1N: on_request: ignoring unsupported client version; too high (client=279159140392302006354270544439507625946 version=0.18.2>0.18.1)
  2026-12-24 14:09:55.558Z warning(replica): 1N: sending eviction message to client=279159140392302006354270544439507625946 reason=client_release_too_high
evictions sent by replicas 0 and 2: 0
log of an evicted application:
  (client): 222427192684363979448675205942621711014: session evicted: reason=client_release_too_high (cluster_release=0.18.1, client_release=0.18.2) - your client is too new; downgrade to the same version as your cluster

REPRODUCED: 6/20 applications rejected with ClientReleaseTooHighError although client and cluster both run 0.18.2; controls served: 20/20 without the stale primary, 20/20 after the repair
```

Ping path, from row 5:

```
the 20 rejected applications were evicted by replica 0 on a request: 11, on a ping: 9
  2026-12-24 14:11:08.309Z warning(replica): 0N: on_ping_client: ignoring unsupported client version; too high (client=162713596513982802550035536515925242797 version=0.18.2>0.18.1)
```

- **Observed:** the "stale primary reachable" line shows 6 applications rejected after the cluster had upgraded. Only replica 1 sent evictions.
- **Expected:** all 20 are served, or keep retrying until they are.
- **Controls, in all 12 runs:** every application was served when the old primary's address was a closed port (240/240), and every one after the repair (240/240).

### Suggested fix

Not tested. At both sites, drop the message instead of evicting if the replica already has the client's release available; the client then retries:

```zig
if (message.header.release.value > self.release.value) {
    if (message.header.release.value <= self.multiversion.releases_bundled().last().value) {
        return true; // The other replicas may already have upgraded to this release.
    }
    // Otherwise evict as before.
```

- **Why it should cover this case:** an upgrade starts only after every replica has announced the new release, so a primary left behind has it available. That held for all 259 evictions in the logs. The first control shows that clients are served when the old primary does not answer.
- **Cost:** a client upgraded before the cluster would wait instead of failing at once, and would wait forever if the upgrade never starts.
- **Alternative:** the client accepts this eviction only after it has learned the current view from a quorum of replicas.

**Reproduction test** · [stale_primary_evicts_upgraded_client.py](<repro/test_bugMC-12_stale_primary_evicts_upgraded_client.py>)

## Bug 13: Pending transfers expire early and cluster timestamps stay wrong when the primary's wall clock is ahead

**Likelihood** · Medium · Needs the primary's clock to jump ahead, for example through an operator or time-sync error; early expiry also needs pending transfers with timeouts, but no special timing.

**Limits** · The clock was shifted for one process on a shared machine; spending the released funds was not tested

**Location**: src/vsr/replica.zig:3975

### Impact

If the primary's wall clock is ahead, the whole cluster adopts the wrong time, even though most of its clocks are right. Observed with a clock 2 h ahead:

- **Pending transfers expire early.** A pending transfer of 100 with a 1 h timeout was gone about 2 s after the clock step. `debits_pending` fell to 0, and posting the transfer failed with `pending_transfer_expired`.
- **Timestamps stay wrong.** New transfers were stamped about 2 h ahead. This continued after the clock was corrected, after fail-over to a replica with the right time, and after all replicas restarted.
- **New pending transfers expire late.** One with a 1 s timeout was still pending after 4 s.

The early expiry and the wrong timestamps are permanent. Cluster time is only right again once true time passes the wrong time.

Conditional, not tested:
- The released funds could be reserved or spent before the original transfer is posted.
- A clock set years ahead would leave cluster time wrong for years.

Releases 0.15.0 and later are affected, including upstream `main` at `aea893f`. Single-replica clusters use their own clock by design.

### Trigger scenario

This needs a cluster of two or more replicas (tested with three) in which only the primary's clock is wrong.

1. Three replicas run with clocks that agree. Replica 1 is the primary.
2. A client creates a pending transfer of 100 with a 1 h timeout.
3. Replica 1's wall clock steps 2 h ahead, for example through an operator or NTP error.
4. Within about 100 ms, replica 1 issues a pulse, the internal operation that expires pending transfers, stamped with its own time. All replicas commit it.
5. A client posts the transfer and gets `pending_transfer_expired`.
6. The clock is corrected, the primary crashes, and later all replicas restart. New transfers are still stamped about 2 h ahead.

No pending transfer is needed if the first primary of a new cluster starts with a wrong clock, because the first pulse is always due.

### Root cause

- **Wrong clock:** `on_pulse_timeout` reads the raw system clock with `self.clock.realtime()` (`src/vsr/replica.zig:3975`). If a pulse is due, it raises `prepare_timestamp` to that time (`:3982`).
- **Protection bypassed:** client requests use `realtime_synchronized()`, which limits the primary to the time a quorum of clocks agrees on. `on_request` skips this for `client == 0`, which is the pulse the primary sends itself (`:1974`).
- **Spread to the cluster:** `primary_pipeline_prepare` never stamps below `prepare_timestamp` (`:7386-7394`), so the pulse carries the wrong time. Backups do not compare it with their own clocks.
- **No way back:** cluster time never decreases, so every later operation is stamped after the wrong time.

The comment on `realtime()` rules out this use: "This should never be used by the state machine, only for measuring clock offsets." (`src/vsr/clock.zig:336`).

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 20/20 |
| Public API | 3/3 |
| Public API | 1/1 |
| Public API | 24/24 |
| Public API | 19/20 |
| Public API | 49/56 |

The rows, in order:
1. **2 h error, final script:** 10 trials where the clock steps while running, and 10 where it is wrong from the start.
2. **60 s error**, with a 40 s timeout.
3. **Production flags**, on ext4 with O_DIRECT.
4. **Batches 1–3 again**, before the script checked which replica was primary.
5. **Batch 1 again on an overloaded machine.** In the one miss, a 1.2 s stall made replica 2 the primary just as the clock stepped, so the wrong clock was on a backup.
6. **Versions of the script during development.** The other 7 trials stopped on setup errors before reaching an outcome.

`repro/test_bugMC-13_pulse_clock.py` starts real clusters from an unmodified release build and talks to them only through `tigerbeetle repl`. Because the replicas share one machine, `repro/test_bugMC-13_wallclock.c` shifts the wall clock seen by one replica process. No source was changed.

Command for batch 1, run from `.specular-output/confirmation/MC-13` (`./run_batches.sh` runs batches 1–3, their controls and the fixed build):

```
timeout -k 10s 420s python3 -u ../../repro/test_bugMC-13_pulse_clock.py --binary /mnt/run/tigerbeetle/tigerbeetle --logs logs/main --trials 10 --controls 4 --parallel 5 < /dev/null
```

Key output from `logs/main.txt` (the script calls a pending transfer a "hold"):

```
--- primary-steps, trial 1: first primary is replica 1
  hold of 100, timeout 3600 s: timestamp off by -0.0 s, debits_pending = 100
  1.6 s after the clock step: debits_pending = 0; posting the hold -> pending_transfer_expired
  new transfer, clock wrong:       timestamp off by +7196.8 s
  new transfer, clock corrected:   timestamp off by +7194.7 s
  new transfer, replica 2 primary: timestamp off by +7193.4 s
  new transfer, cluster restarted: timestamp off by +7190.1 s
  hold of 7 for 1 s: 7 still pending after 4 s
  log of the replica with the wrong clock: 1: system time is 1h59m59.999s ahead, clamping system time to cluster time
    op  7  view 1  lookup_accounts        client 31436056      +8.137 s
    op  8  view 1  pulse                  client 0          +7208.235 s   <-- first wrong timestamp, on replicas [0, 1, 2]
```

| Check | Observed | Expected |
|---|---|---|
| 1 h pending transfer, 1.6 s after the clock step | `debits_pending = 0` | 100 |
| Posting it | `pending_transfer_expired` | `created` |
| Timestamps of new transfers | about 2 h ahead | right to within 0.1 s |
| 1 s pending transfer, after 4 s | still pending | gone |

**Controls:** 0/13 were affected, and they showed the expected values. They cover no clock fault, a backup's clock ahead, and the primary's clock ahead with no pulse due.

### Suggested fix

Use the agreed time in `on_pulse_timeout`, as client requests do:

```zig
const realtime = self.clock.realtime_synchronized() orelse return;
```

This was tested (`fix.patch`):
- **Reproduction:** 0/20 bug trials in each of two runs, with clean controls. Pending transfers with a 1 s timeout still expired.
- **Regression checks:** all 259 unit tests and 16 simulator seeds passed.

Still open:
- **No agreed time:** by the code, expiry would pause while the primary has no agreed time (not tested). Client requests start `primary_abdicate_timeout` in that case (`src/vsr/replica.zig:1978-1981`); pulses may need the same.
- **Clusters already ahead:** the fix does not repair them.
- **Simulator coverage:** the simulator cannot catch this bug, because it gives every replica the same clock offset (`src/testing/cluster.zig:262-264`). Different offsets would make a good regression test.

**Reproduction test** · [pulse_clock.py](<repro/test_bugMC-13_pulse_clock.py>)

## Bug 14: Expiring pending transfers keep a primary without a synchronized clock in office, and no client request is served

**Prior report** · [#2311](<https://github.com/tigerbeetle/tigerbeetle/pull/2311>) · Partly reported

**Already known** · a primary without a synchronized clock can stay in office and drop every request, which that PR fixed by letting it abdicate

**New here** · pulses need no synchronized clock, and their acknowledgements cancel that abdication, so the fix does not work while pending transfers keep expiring

**Likelihood** · Medium · Needs pending transfers that expire every few seconds, plus faults lasting over a minute that cost the primary its clock synchronization but not its ability to replicate.

**Limits** · Outages longer than a few minutes were inferred, not measured

**Location**: src/vsr/replica.zig:2293

### Impact

Every client request, reads included, waits without a reply, although a healthy backup could take over in about 12 s. The client library never times out and reports no error, so applications hang.

- **Observed:** a request waited 174-208 s, until after the last pending transfer had expired. With the same faults but no expiring transfers, it waited 13-19 s.
- **Recovery:** the outage ends by itself once expiries are more than about 11 s apart, or when the faults are repaired. No new pending transfers can be created meanwhile, so the longest existing timeout bounds it.
- **Inferred, not measured:** with one-day timeouts and a steady rate of unresolved transfers, the outage could last up to a day.
- **Data:** I found no wrong data. The only value I checked, the account's pending debits, was correct at the end.

### Trigger scenario

The primary must lose its synchronized clock but still be able to replicate. A partition alone is not enough, because the clock needs the same quorum as replication. I tested two ways, with three replicas (primary P, successor S, other backup O):

- **Wrong clock and broken link:** S's wall clock is 60 s ahead, and the link between P and O is down.
- **Lost pongs:** the network loses only the pong messages to P. The project's own test "Cluster: network: primary no clock sync" uses this fault.

| Time | Event |
|---|---|
| Before | Clients created pending transfers with timeouts. One expires every few seconds. |
| 0 s | The faults begin. |
| about 60 s | P loses its synchronized clock, drops every client request and starts its 10 s abdication timer. S stays synchronized. |
| Every expiry | P prepares a pulse to expire the transfer. The acknowledgements reset and then stop the timer. |
| Meanwhile | P keeps sending heartbeats, so the backups do not change the view. |
| 12-26 s after the last expiry | The timer has run out, P has gone silent, and S has taken over and replied. |

### Root cause

The code treats any replication progress as proof that the primary can serve clients. Pulses make progress without a synchronized clock.

1. `src/vsr/replica.zig:1974-1986`: a client request needs `clock.realtime_synchronized()`. Without it, the request is dropped and `primary_abdicate_timeout` starts. Requests with `client == 0`, such as pulses, skip this check.
2. `src/vsr/replica.zig:11459-11476`: `pulse_enabled()` does not look at the clock, so pulses continue.
3. `src/vsr/replica.zig:2292-2297`: every new `prepare_ok` clears `primary_abdicating`, and resets the timer until there is a quorum.
4. `src/vsr/replica.zig:2334-2336`: when no other prepare is waiting, the quorum stops the timer.

The timer needs 10 s without interruption (`:1367-1371`), so one expiry every 5 s is enough to prevent it from firing. If it does fire, a pulse that arrives before the backups react cancels the abdication.

### Reproduction

`repro/test_bugMC-14_pulse_keeps_primary.py` starts real, unmodified replicas and uses the `tigerbeetle repl` client. There are no source modifications.

| Method | Reproduced |
|---|---|
| Public API | 3/3 |
| Public API | 3/3 |
| Public API | 1/1 |

The rows are: wrong clock with an expiry every 5 s, lost pongs with an expiry every 5 s, and wrong clock with an expiry every 11 s and 20 clients. Commands, run from `.specular-output` (about 5 minutes each):

```
timeout -k 15s 480s python3 -B repro/test_bugMC-14_pulse_keeps_primary.py --logs confirmation/MC-14/logs/definitive/A_clock --fault clock < /dev/null
timeout -k 15s 480s python3 -B repro/test_bugMC-14_pulse_keeps_primary.py --logs confirmation/MC-14/logs/definitive/B_pongs --fault pongs < /dev/null
timeout -k 15s 480s python3 -B repro/test_bugMC-14_pulse_keeps_primary.py --logs confirmation/MC-14/logs/definitive/E_cadence11 --fault clock --trials 1 --kinds expiring --cadence 11 --transfers 20 --clients 20 < /dev/null
```

Lost pongs, first trial. Times count from the loss of the clock:

```
=== expiring_1
  clock lost after faults:          58.4 s
  served after:                     205.2 s
  view change after:                197.3 s
  last expiry after:                181.6 s
  clock synchronized again:         0
  requests dropped:                 100
  pulses committed:                 37
  abdication timer restarted:       178
  abdications:                      1
  pings sent:                       197
  successor lost clock:             0
  exit votes seen by successor:     1
    | 2026-12-24 14:46:57.363Z debug(vsr): 1: primary_abdicate_timeout started
    | 2026-12-24 14:46:57.363Z warning(replica): 1N: on_request: dropping (clock not synchronized)
    | 2026-12-24 14:46:57.363Z warning(replica): 1N: on_request: dropping (clock not synchronized)
    | 2026-12-24 14:46:57.403Z warning(replica): 1N: on_request: dropping (clock not synchronized)
    | 2026-12-24 14:46:57.403Z warning(replica): 1N: on_request: dropping (clock not synchronized)
    | 2026-12-24 14:46:59.283Z debug(vsr): 1: primary_abdicate_timeout started
    | 2026-12-24 14:46:59.283Z debug(vsr): 1: primary_abdicate_timeout reset
    | 2026-12-24 14:46:59.283Z debug(vsr): 1: primary_abdicate_timeout reset
    | 2026-12-24 14:46:59.283Z debug(vsr): 1: primary_abdicate_timeout stopped
    | 2026-12-24 14:46:59.284Z debug(replica): 1N: execute_op: executing view=1 primary=true op=35 (pulse)
  debits_pending at the end:        0
  RESULT: BUG: no service until the transfers stopped expiring
```

With expiries 11 s apart the timer does fire, and the next pulse cancels the abdication:

```
    | 2026-12-24 14:47:37.792Z debug(vsr): 1: primary_abdicate_timeout fired
    | 2026-12-24 14:47:37.792Z debug(vsr): 1: primary_abdicate_timeout reset
    | 2026-12-24 14:47:37.792Z warning(replica): 1N: on_primary_abdicate_timeout: abdicating (view=1)
    | 2026-12-24 14:47:38.002Z debug(replica): 1N: send_commit: primary abdicating (view=1)
    | 2026-12-24 14:47:38.203Z debug(vsr): 1: primary_abdicate_timeout started
    | 2026-12-24 14:47:38.203Z debug(vsr): 1: primary_abdicate_timeout reset
    | 2026-12-24 14:47:38.204Z debug(vsr): 1: primary_abdicate_timeout reset
    | 2026-12-24 14:47:38.204Z debug(vsr): 1: primary_abdicate_timeout stopped
    | 2026-12-24 14:47:38.204Z debug(replica): 1N: execute_op: executing view=1 primary=true op=18 (pulse)
```

In that run the abdication fired 14 times. Pulses cancelled 13 of them within 0.2-1.0 s. The 14th came after the last expiry and led to the view change.

- **Expected:** the primary abdicates about 10 s after it drops a request, and the backup serves the client.
- **Observed:** it stays in office until the transfers stop expiring.

**Controls, reported separately:**
- Same faults and transfers, but with timeouts one day longer: 6 of 6 recovered, in 12.8-19.4 s.
- Expiries 15 s apart: recovered in 13.6 s.

### Suggested fix

Do not send pulses without a synchronized clock:

```diff
-        fn pulse_enabled(self: *const Replica) bool {
+        fn pulse_enabled(self: *Replica) bool {
...
+            // A primary without a synchronized clock drops client requests and must abdicate, see
+            // on_request(). The prepare_oks of a pulse would cancel that, and the backups would
+            // take the pulse's prepare for a heartbeat.
+            if (self.clock.realtime_synchronized() == null) return false;
```

**Tested:**
- All 3 trials with expiring transfers recovered, in 12.6-19.3 s.
- The `Cluster:` tests pass 63/63, the same as without the patch.
- 24 of 24 simulator seeds pass.

**Notes for the maintainer:**
- From reading the code, ignoring only the pulse's acknowledgements is not enough, because backups count its prepare as a heartbeat (`src/vsr/replica.zig:2045-2047`).
- With the patch, a primary without a clock and without client traffic expires nothing until its clock returns. Starting the abdication timer from `on_pulse_timeout` as well would cover that (not tested).
- The existing regression test cannot catch this, because its state machine never needs a pulse (`src/testing/state_machine.zig:160-164`).
- Until this is fixed, restarting the primary should end the outage (not tested).

**Reproduction test** · [pulse_keeps_primary.py](<repro/test_bugMC-14_pulse_keeps_primary.py>)

## Bug 15: When the primary's disk hangs, the cluster stops answering clients and no other replica takes over until the disk recovers or the primary is killed

**Prior report** · [#3528](<https://github.com/tigerbeetle/tigerbeetle/pull/3528>) · Partly reported

**Already known** · a primary that cannot serve keeps sending heartbeats and never abdicates when an asymmetric network partition keeps requests from reaching it

**New here** · the same outage on a healthy network when the primary's disk hangs, where the prepare quorum itself stops the abdication timer

**Likelihood** · Medium · One fault is enough, but it must be the primary's disk hanging for many seconds without an error, which is not part of regular operation.

**Limits** · The hang was emulated with a user-space file system

**Location**: src/vsr/replica.zig:2336

### Impact

When the primary's disk stops answering, a 3-replica cluster stops answering clients. The two other replicas are healthy and already hold the 8 operations waiting in the pipeline. In the test, 1 of 17 new clients got an answer in 50 s. In a longer run it was 1 of 20 in 300 s.

TigerBeetle does not recover from this by itself. The outage ends only in one of these ways:
- **The disk answers again.**
- **The kernel returns an I/O error.** The server then exits and a backup takes over.
- **Someone kills the primary.** This is also the workaround: the first waiting client was answered after 1.3–1.4 s and the last after 7.2–9.1 s.

How long a hang can last depends on the storage. The Linux NVMe driver fails a request after 30 s by default, but AWS recommends the highest possible timeout for EBS volumes ([AWS documentation](https://docs.aws.amazon.com/ebs/latest/userguide/timeout-nvme-ebs-volumes.html)). With that setting there is no practical limit.

No data was lost in the test. Every waiting request was executed once the primary was killed or its disk answered.

The documentation says that if a replica's disk becomes slow, TigerBeetle adjusts "to ensure that the slow replica doesn't affect user-visible latencies" (`docs/concepts/safety.md:53-57`).

### Trigger scenario

The trigger needs a 3-replica cluster with the default configuration (tested at commit `aea893f`). The disk holding the primary's data file stops completing reads and writes without returning an error, while the process and the network stay healthy. An EBS volume can fail this way, and AWS offers it as an [injectable fault](https://docs.aws.amazon.com/ebs/latest/userguide/ebs-fis-pause-io.html).

Times are from the first trial of the final run:

1. Replica 1 is the primary and the cluster serves normally.
2. **T:** the disk of replica 1 hangs.
3. **T+0.6 s to T+1.0 s:** the next client is still answered, because its two operations execute from memory. Their replies occupy both slots for writing replies to disk.
4. **From T+3.6 s:** both backups acknowledge each further operation at once. That quorum stops the primary's 10 s abdication timer, but the primary cannot execute the operation.
5. **T+24.7 s:** 8 such operations fill the pipeline. No new prepare is made, so nothing starts the timer again.
6. **Throughout:** the primary sends a heartbeat every 0.5 s, so the backups keep following it. Clients retry without end, and a retry through a backup is forwarded to the same primary.

### Root cause

The abdication timer is meant to make a primary step down when it makes no progress, but it only watches replication, not execution.

- **The timer stops too early.** `primary_pipeline_prepare` starts `primary_abdicate_timeout` (`src/vsr/replica.zig:7486-7489`). `on_prepare_ok` stops it as soon as no prepare is waiting for a quorum (`src/vsr/replica.zig:2334-2336`), before anything is executed. Two backups form a quorum without the primary's disk, so the timer never ran longer than 1 ms.
- **Execution is stuck for good.** `commit_reply_setup` waits for one of two reply writes (`src/vsr/replica.zig:4904-4909`, `src/config.zig:119`), and both are stuck on the hung disk. Each later quorum calls `commit_pipeline`, which returns because a commit is still running (`src/vsr/replica.zig:4324-4331`).
- **The backups see a healthy primary.** `send_commit` withholds heartbeats only while the primary is abdicating (`src/vsr/replica.zig:11428-11437`). Each heartbeat satisfies the backups' failure detector (`src/vsr/replica.zig:2428-2431`).
- **Storage has no deadline.** A write error panics the process (`src/storage.zig:432`), but a write that never completes is waited on forever.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 4/4 |
| Public API | 4/4 |
| Public API | 4/4 |
| Public API | 2/2 |
| Public API | 1/1 |
| Public API | 0/1 |

The rows are, in order:
1. The final run shown below.
2. An earlier run with the same settings.
3. A second earlier run with the same settings.
4. A 12 s smoke run.
5. The 300 s run.
6. A run where each I/O took 4 s instead of hanging. The cluster was slow but kept answering: 11 of 17 clients in 50 s, the slowest after 18.66 s.

The test is `.specular-output/repro/test_bugMC-15_hung_primary_disk.py`, with `test_bugMC-15_hangfs.c` beside it. It runs three unmodified release servers per cluster and uses the stock `tigerbeetle repl` as the client. The data files lie on a small FUSE file system that can stop completing reads and writes. No source was modified and no root access is needed.

It takes about 75 s and runs 6 clusters at once, at about 7 GiB of memory each. Add `--only primary-hangs --trials 1` to run a single cluster.

```
timeout -k 10s 3m python3 /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugMC-15_hung_primary_disk.py --tigerbeetle /mnt/run/tigerbeetle/tigerbeetle --logs /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/MC-15/logs/main < /dev/null
```

Output of the first trial and the closing lines (exit status 0, meaning the bug was shown and the controls kept serving):

```
== primary-hangs-1
view 1, primary = replica 1; 3 of 3 clients answered, slowest 0.65 s
T = 2026-12-24 14:50:30.344Z: disk of replica 1: hang
T+50s: 1 of 17 new clients answered, the last one at T+1.0s, slowest 1.04 s
  hangfs of replica 1: stats: served=1072 failed=0 holding=11
  replica 1: prepares with a quorum that it has not executed: [12, 13, 14, 15, 16, 17, 18, 19]; commit stage: reply_setup
  the backups hold and have acknowledged [8, 8] of these 8 prepares
  replica 1: timers that fired: ping_timeout 50, commit_message_timeout 97, prepare_timeout 0, primary_abdicate_timeout 0
  replica 1: primary_abdicate_timeout (10 s) was started and stopped 10 times, after at most 1 ms; ticking at the end: no
  heartbeats of view 1 that the backups got: [101, 101]; abdications: 0; view changes: 0
  last such line of replica 1: 2026-12-24 14:50:55.001Z debug(replica): 1N: commit_pipeline: already committing (reply_setup; commit_min=11)
kill -9 replica 1, its disk still hangs: 16 of 16 waiting clients answered, the first one after 1.4 s and the last one after 9.1 s
now in view 2
debits_posted=20 after 20 transfers

The primary kept its role and served nobody in 4 of 4 trials.
backup-hangs: the cluster kept serving
primary-errors: the cluster kept serving
```

- **Expected:** after 10 s without progress the primary stops its heartbeats, a backup takes over, and clients are answered.
- **Observed:** no abdication and no view change in 50 s or in 300 s, and nobody was answered after T+1.0 s.

Controls from the same run:
- **A backup's disk hangs:** 17 of 17 clients answered, the slowest after 1.29 s, with no view change.
- **The primary's disk returns an error instead of hanging:** the server exits, the cluster moves to view 2, and 17 of 17 clients are answered, the slowest after 1.41 s.

### Suggested fix

Keep the abdication timer running until the primary has executed the oldest prepare, not only until that prepare has its quorum:

- **`on_prepare_ok`:** remove the `primary_abdicate_timeout.stop()` at line 2336. Let a `prepare_ok` reset the timer or clear `primary_abdicating` only while the oldest prepare has no quorum.
- **`execute_op`:** after `pop_prepare` (line 5505), clear `primary_abdicating`. Then stop the timer if the pipeline is empty, or reset it otherwise.
- **`primary_pipeline_prepare`:** start the timer only if the pipeline was empty (line 7489).

I tested this as a patch, `confirmation/MC-15/candidate_fix.patch`:

- **Same reproduction:** the bug appeared in 0 of 4 trials. All 17 clients were answered in each, the slowest after 11.92 s. The controls were unchanged.
- **VSR cluster unit tests:** 63 of 63 passed.
- **VOPR simulator:** 35 of 36 seeds passed. The other hit my 100 s limit both with and without the patch. VOPR does not simulate a hung disk, so this only shows that nothing it covers broke.

Limits of the patch:
- It does not help with a disk that is only slow. At 4 s per I/O, 11 of 17 clients were still answered in 50 s.
- It does not cover the one-way partition of PR #3528, where the pipeline is empty.
- The 10 s limit would now also apply to each single commit, including its compaction and checkpoint work. Check it against the slowest legitimate commit.

**Reproduction test** · [hung_primary_disk.py](<repro/test_bugMC-15_hung_primary_disk.py>)

## Bug 16: Cluster stays unavailable when client requests cannot reach the primary but its heartbeats still arrive

**Prior report** · [#3528](<https://github.com/tigerbeetle/tigerbeetle/pull/3528>) · Unfixed

**Likelihood** · Medium · Needs a one-way network fault, such as a path that silently drops large packets toward the primary while its heartbeats still get through.

**Limits** · The packet loss was emulated between processes on one host

**Location**: src/vsr/replica.zig:2431

### Impact

A client's `create_transfers` call never returns, and an established client under steady load stops being served. This happens although a healthy majority could elect a new primary in about 2 seconds. The TigerBeetle client has no timeout by design (`docs/reference/sessions.md:64-66`), so the application simply blocks.

- **Observed:** with the unmodified binary, 28 of 28 trials got no reply for the full 120 s watch. In every one the primary kept its role and no view change happened.
- **Recovery:** nothing inside the cluster ends the outage on its own. Service returned 0.2 to 5.4 s after the network healed.
- **Contrast:** cutting the same primary off completely costs about 2 s, because the backups then fail over.
- **No data loss:** after healing, the client received results for all 20 transfers.

### Trigger scenario

1. Run a cluster of 3 or 6 replicas with Linux defaults (`net.ipv4.tcp_mtu_probing=0`).
2. The path towards the primary starts losing packets above 1,400 bytes, and no ICMP error comes back (a path-MTU black hole). Heartbeats and bare TCP acknowledgements still fit.
3. A client sends a request larger than one packet, here 20 transfers (2,944 bytes). It goes to the primary and to one random backup.
4. The copy sent to the primary is lost. The backup receives its copy and forwards it to the primary, and that is lost too.
5. The primary keeps sending heartbeats, so no backup asks for a view change. The client retries indefinitely.

Two similar faults do **not** cause the outage:
- **Only the client's own link to the primary is down:** backups forward the request, and the reply came in 1.6 s.
- **Every packet towards the primary is lost:** TCP stalls the heartbeats too, so a view change follows, and the reply came in 1.3 to 1.9 s.

### Root cause

Neither side can detect the condition:

- **The primary:** its 10 s abdication timer starts only when a request arrives while the clock is unsynchronized (`src/vsr/replica.zig:1980`), when a request becomes a prepare (`:7489`), or when a view starts with a non-empty pipeline (`:10170`). A primary that receives no request never starts it.
- **The backups:** they judge the primary only by heartbeats (`:2431`) and new prepares (`:2046`). Each heartbeat also clears a backup's own vote to leave the view (`:2433`).
- **The missing link:** a backup that forwards a request (`:6455-6494`) keeps no record of it. It has the evidence that the cluster is not progressing, but never uses it.

### Reproduction

Test: `repro/test_bugMC-16_primary_keeps_role.py`. It runs the prebuilt `65535.0.0+aea893f` ReleaseSafe binary and the real client, each in its own network namespace. The only thing it controls is which IP packets are lost. No source was modified.

| Method | Reproduced |
|---|---|
| Public API | 15/15 |
| Public API | 5/5 |
| Public API | 5/5 |
| Public API | 3/3 |
| Public API | 8/8 |
| Public API | 4/5 |
| Public API | 0/5 |
| Public API | 0/2 |

The rows, in order:
1. Three replicas, replica 1 primary, 120 s watch: large packets lost towards the primary, lost both ways, and lost under an established client's load (5 trials each).
2. Replica 0 as primary, 120 s.
3. Replica 2 as primary, 120 s.
4. Six replicas, 120 s.
5. Shorter runs of the row 1 faults, 40 to 45 s.
6. A second client also sends small requests, 120 s.
7. Every packet towards the primary lost.
8. Only the client's link to the primary cut.

Command for rows 1, 6, 7 and 8 (rows 2 to 4 add `--primary 0`, `--primary 2` or `--replicas 6`):

```
timeout -k 10s 8m python3 -B repro/test_bugMC-16_primary_keeps_role.py --trials 5 --control-trials 2 --parallel 20 --logs <dir> < /dev/null
```

Decisive output (`requests` under "primary saw" counts requests received in the steady state; under "backups saw" it counts forwards):

```
fault                        #  client                 healed   view  roles     | primary saw                     | backups saw
large-to-primary             2  NO REPLY in 120 s      4.2 s    1->1  nNn->nNn  | requests=0 abdicate_timer=0     | requests=17 heartbeats=436 in 110 s, max gap 1.01 s, lost=0, view changes=0
established-client           1  NOT SERVED in 120 s    1.6 s    1->1  nNn->nNn  | requests=0 abdicate_timer=0     | requests=22 heartbeats=436 in 110 s, max gap 1.00 s, lost=0, view changes=0
defect observed in 15 of 15 trials; unexpected outcomes: 0
```

The primary's log for the first of these trials has no timer event between the client's registration and the moment the network healed:

```
2026-12-24 14:43:49.095Z debug(vsr): 1: primary_abdicate_timeout stopped
2026-12-24 14:45:53.428Z debug(replica): 1N: on_request: new request
2026-12-24 14:45:53.428Z debug(vsr): 1: primary_abdicate_timeout started
```

**Expected behavior**, shown by the control that isolates the primary completely:

```
isolated                     1  reply after 1.9 s               1->2  nNn->nNN  | requests=0 abdicate_timer=0     | requests=5 heartbeats=0 in 3 s, max gap -, lost=2, view changes=2
established-client-isolated  1  served: 1998 ops                1->2  nNn->nNN  | requests=0 abdicate_timer=0     | requests=1106 heartbeats=450 in 120 s, max gap 0.69 s, lost=2, view changes=2
```

The other controls also behaved: no fault (0.7 s), and the same packet loss in front of a backup (0.7 to 1.0 s).

### Suggested fix

**Fix (not tested):** let backups use the requests they forward.
- When a backup forwards a valid new request or `register` and `commit_max` does not advance for about the abdication interval, it should vote to leave the view even while heartbeats arrive.
- That suspicion must survive heartbeats, unlike the current vote, and be cleared by commit progress.
- The maintainers proposed this direction in PR #3528. They noted it needs a timer so that a client cannot easily force view changes.

**Mitigation (tested, path-MTU case only):** `net.ipv4.tcp_mtu_probing=1` on client and replica hosts. The request completed in 4.2 and 4.5 s (2 of 2).

**Reproduction test** · [primary_keeps_role.py](<repro/test_bugMC-16_primary_keeps_role.py>)

## Bug 17: Cluster goes down when the primary crashes while a backup in recovering_head has no link to that primary

**Prior report** · [#1376](<https://github.com/tigerbeetle/tigerbeetle/issues/1376>) · Partly reported

**Already known** · a replica in recovering_head cannot vote, and it needs a direct link to the primary to recover

**New here** · the two together take down a cluster that has enough connected replicas, and healing the link, restarting the survivors or tigerbeetle recover do not bring it back

**Likelihood** · Low · Needs three faults together: a backup restarting with a damaged newest log entry, a broken link between it and the primary, and a primary crash before the link returns.

**Limits** · The backup's log fault came from an aimed kill or an overwritten sector; reads were not tested

**Location**: src/vsr/replica.zig:11207

### Impact

After the primary crashes, the cluster answers no requests, although enough replicas for a failover are running and connected (2 of 3, or 4 of 6). In the tests, `create_transfers` got no answer for 40s. With one ingredient of the scenario removed, failover took 1.3–1.9s.

The outage lasts until the crashed primary is started again with its data file; requests were then answered within 2.1–3.3s (6 of 6). These did not end it:
- healing the link (4 of 4 failed)
- restarting the surviving replicas (2 of 2 failed)
- `tigerbeetle recover` for the crashed primary (2 of 2 timed out after 20s)

If the primary's data file is lost, I found no supported way to bring the cluster back. `recover` waits for its own requests to commit (`src/vsr/replica_reformat.zig:3-7`).

No data was lost: the op missing on the affected backup is intact on the healthy one. The scenario needs three faults together, so it should be rare. Before the primary crashes, the only sign is `replica_status` 3 (`recovering_head`) on the backup. I tested writes, not reads.

### Trigger scenario

Three replicas: R1 is the primary, R0 and R2 are backups.

1. R0 restarts and cannot be sure about the newest op in its log. Either of these causes it:
   - R0 crashed in the middle of a log write during the cluster's first 1024 ops.
   - At any age, R0 has a bad sector in its newest prepare, or in the redundant headers after it.
2. The link between R0 and R1 is down when R0 restarts. R0–R2 and R1–R2 work. R0 enters `recovering_head`, where it waits for the current log and takes no part in elections. The cluster still works.
3. R1 crashes before the link is back.
4. R2 votes for a new view and R0 ignores every vote. No new primary is elected.

The same happens with 6 replicas when the primary and one more backup are down.

### Root cause

- **How R0 gets stuck:** on restart, a replica with an uncertain newest op enters `recovering_head` (`src/vsr/replica.zig:887-896`, check at 7044-7098). It leaves only when it receives a `view` message, which only a primary creates (3022-3044).
- **It asks only the primary:** any prepare, commit, ping or vote makes R0 request the view, but the request always goes to `self.primary_index(header.view)` (11206-11215).
- **Nobody else helps:** a backup that receives `get_view` drops it as a "misdirected message (backup)" (6240-6249).
- **R0 cannot vote:** it ignores `exit_view` (6834-6840) and `join_view` (6907-6912). R2 therefore waits below the quorum (2573-2582).

The design assumes that `recovering_head` is short because the primary is reachable. With that one link broken it has no time limit, and the replica is missing from the quorum when it is needed.

### Reproduction

Test: `repro/test_bugMC-17_recovering_head_primary_link.py`. It drives real `tigerbeetle` processes through the command line, with one network namespace per replica. The binary is an unmodified ReleaseSafe build of commit `aea893f0`; no source was changed.

| Method | Reproduced |
|---|---|
| Public API | 0/36 |
| Controlled timing | 3/3 |
| State injection | 5/5 |

- **Public API:** R0 was killed at moments not aimed at a log write. It never restarted in `recovering_head`, so the later steps were not reached.
- **Controlled timing** (`torn-1..3`): R0 was killed about 0.1ms after it logged the start of a 1MiB log write. Nothing but TigerBeetle touched the data files.
- **State injection** (`sector-1..4`, `six-1`): one 4KiB sector of the stopped R0's data file was overwritten.

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro
timeout -k 10s 560s python3 -B test_bugMC-17_recovering_head_primary_link.py --window 40 --logs /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/MC-17/logs/run < /dev/null
```

Excerpt from case `torn-1`:

```
   9.7s  the backup R0 crashes (SIGKILL) while it writes op=11; crash no. 1 under load, the first that tears a write
   9.8s  the network drops all packets between R0 and the primary R1; all other links are fine
  11.9s  R0 restarts: status=recovering_head
  17.7s  client: create_transfers id=10 (R0 is not needed): answered in 0.7s
  17.8s  the primary R1 crashes (SIGKILL): 2/3 replicas are up
  57.8s  client: create_transfers id=11 after the crash: NO ANSWER in 40s
  58.2s  status: R0 recovering_head, R2 normal; R0 has TCP connections with R2
         R2 sends R0 a vote to leave the view: 88x (1.0s..40.0s)
         R0 ignores a vote: 88x (1.0s..40.0s)
         R0 asks the primary R1 for the view: 168x (0.0s..40.0s)
         R0 asks any other replica: 0x
         a replica gets a quorum of votes: 0x
         2026-12-24 15:05:58.033Z debug(replica): 2n: on_exit_view: view=1 waiting for quorum (1/2; replicas=000100)
         2026-12-24 15:06:36.996Z debug(replica): 0h: on_exit_view: ignoring (status=.recovering_head)
```

Summary of the same run (exit status 0, 2m46s):

```
case      log fault   link  R0 before        replicas up  R0 at the end    write                ways out
torn-1    torn        cut   recovering_head  2/3          recovering_head  NO ANSWER in 40s     heal: NO, restart-primary: works
torn-2    torn        cut   recovering_head  2/3          recovering_head  NO ANSWER in 40s     replace-primary: NO
torn-3    torn        cut   recovering_head  2/3          recovering_head  NO ANSWER in 40s     restart-survivors: NO, restart-primary: works
torn-ok   torn        ok    normal           2/3          normal           answered in 1.9s     replace-primary: works
sector-1  prepare     cut   recovering_head  2/3          recovering_head  NO ANSWER in 40s     heal: NO, restart-primary: works
sector-2  prepare     cut   recovering_head  2/3          recovering_head  NO ANSWER in 40s     replace-primary: NO
sector-3  prepare     cut   recovering_head  2/3          recovering_head  NO ANSWER in 40s     restart-survivors: NO, restart-primary: works
sector-4  headers     cut   recovering_head  2/3          recovering_head  NO ANSWER in 40s     heal: NO, restart-primary: works
six-1     prepare     cut   recovering_head  4/6          recovering_head  NO ANSWER in 40s     heal: NO, restart-primary: works
sector-ok prepare     ok    normal           2/3          normal           answered in 1.9s     replace-primary: works
no-crash  prepare     cut   recovering_head  3/3          recovering_head  answered in 0.7s     heal: works
no-fault  none        cut   normal           2/3          normal           answered in 1.3s
six-ok    prepare     ok    normal           4/6          normal           answered in 1.3s

cluster stopped, with enough replicas up and connected: 8/8; other cases that stayed available: 5/5
```

- **Expected:** R0 and R2 are connected and form a quorum, so R2 becomes primary within about 2s, as in the controls.
- **Observed:** no answer in 40s, which is eight times the view-change timeout (5s). R2 kept voting and R0 kept asking R1 until the end of the window.
- **Controls:** all 5 stayed available. `no-crash` also shows that R0 does not recover while the primary is alive: it stayed stuck for 40s and became normal 2.2s after the link healed.

### Suggested fix

None of this has been tested.

1. **Complete fix:** let a replica in `recovering_head` take part in a view change with its uncertain slots marked as unknown, as proposed in [#1376](https://github.com/tigerbeetle/tigerbeetle/issues/1376). This also works after the primary has crashed.
2. **Smaller step:** let a normal backup pass `get_view` on to the primary and hand the `view` back. This only helps while the primary is alive.
   - The backup must not answer from its own log. R0 may have acknowledged an op that only R0 and R1 have; `66ec3f7bc` fixed that bug.
   - Forwarding needs changes in the message bus. `peer_type()` names the author as the peer (`src/vsr/message_header.zig:216-232`), and a second replica on one connection is rejected (`src/vsr.zig:114-118`).
   - The send-side asserts in `send_message_to_replica_base` also require the author to be the sender.
3. **For operators until then:** alert on `replica_status` 3 and repair the link while the primary is alive. If that is not possible, restarting the primary should also free the backup. In `torn-3` and `sector-3`, R1's return made R2 the primary, and R0 recovered with the link still cut. `docs/operating/monitoring.md:35` says the replica recovers "from the remainder of the cluster", but it asks only the primary.

**Reproduction test** · [recovering_head_primary_link.py](<repro/test_bugMC-17_recovering_head_primary_link.py>)

## Bug 18: A cluster upgrades without a replica that was stopped and rolled back to the old release, and that replica can then no longer start

**Prior report** · [#1670](<https://github.com/tigerbeetle/tigerbeetle/pull/1670#discussion_r1519905640>) · Partly reported

**Already known** · a reviewer worried that the primary could remember a release that a replica's binary no longer has, and dropped it because each ping replaces the list

**New here** · it does happen, because no ping arrives while the replica is stopped, and the cluster then upgrades without it

**Likelihood** · Medium · Needs an operator to roll back one stopped replica and then install the new release on the others before starting it again; no special timing is involved.

**Limits** · Container deployments and clusters of four to six replicas were not tested

**Location**: src/vsr/replica.zig:4032 (the count), src/vsr/replica.zig:1869 (the record that never expires)

### Impact

The rolled-back replica can no longer run. Every start ends in `panic: release not available` until the new release is installed on it.

**Observed:**
- **Three replicas:** the cluster keeps serving with two, but it has lost its fault tolerance. When one more replica stopped, a client got no reply in any of 15 runs (14 waited 12 s, one waited 60 s). When all three replicas were usable, the same stop was answered within 5.4 s.
- **Two replicas:** the cluster needs both, so it is already unavailable while one is stopped. That outage did not end when the replica came back (15 of 15 runs). The other replica could not return to the old release either.
- **Recovery:** installing the new release on the replica restored service in all 30 runs, and the account created beforehand was still there. I saw no data loss. The error message tells the operator to upgrade the binary.

**Conditional, not tested:** if the rollback happened because the new release does not work on that machine, this way out is not available.

### Trigger scenario

This needs two or more replicas and the documented upgrade procedure: `mv` the new binary into place, without a restart.

1. The cluster runs 0.18.1, and R1 is the primary.
2. The 0.18.2 binary is moved into place on R0. R0 announces the new release in its pings, and R1 records it.
3. R0 is stopped and gets the 0.18.1 binary back.
4. The 0.18.2 binary is moved into place on R1 and R2. The delay does not matter; the longest I tested was a decision 65 s after R0 stopped.
5. At one of its next checks, which run every five seconds, R1 starts the upgrade although R0 is down and no longer has 0.18.2.
6. R0 starts with its old binary, catches up for a few seconds and panics. Later starts fail while opening the data file.

The same happens if R0 is already running again, until its first ping about one second after it rejoins.

In Docker or Kubernetes, replicas restart to get the new binary, which clears their own records. From reading the code, the deciding primary must then have restarted before R0 announced the new release.

### Root cause

- **The record has no age.** Each replica pings its list of available releases every second. `on_ping` stores the list per sender in `upgrade_targets` (`src/vsr/replica.zig:1867-1891`). Only the next ping from the same replica replaces an entry, so a stopped replica's entry stays.
- **The primary counts every entry.** `on_upgrade_timeout` counts itself plus every entry containing the new release (`src/vsr/replica.zig:4031-4041`). It compares the total with `quorums().upgrade`, which equals `replica_count` (`src/vsr.zig:1261`).
- **The protection therefore fails.** All replicas are required so that none is left behind, but the count shows who had the release at their last ping, not who has it now.
- **The decision is final.** Once the first upgrade operation commits, the records are not consulted again. R0 receives the upgrade through the log, `release_transition` (`src/vsr/replica.zig:10939`) asks its binary for the new release, and `replica_release_execute` panics (`src/multiversion.zig:1288`).

### Reproduction

The test is `repro/test_bugMC-18_upgrade_counts_stopped_replica.py`. It runs real `tigerbeetle` processes on localhost and uses only `mv`, SIGTERM, start and REPL requests. TigerBeetle is not modified.

| Method | Reproduced |
|---|---|
| Public API | 11/11 |
| Public API | 12/12 |
| Public API | 4/4 |
| Public API | 3/3 |
| Controlled timing | 5/7 |
| Controlled timing | 1/1 |

The rows are, in order:
1. Official releases 0.18.1 to 0.18.2, three replicas.
2. Official releases, two replicas.
3. Pinned commit `aea893f02`, three replicas.
4. Pinned commit, two replicas.
5. Official releases, with R0 already running again when the primary decides.
6. Pinned commit, same variant as row 5.

In rows 5 and 6 the test only controls when R0 is started. The two misses came from an early version of the test that started R0 too soon: its first ping arrived about 1.3 s before the primary's check and corrected the record.

Command (exit status 1 means a cluster upgraded without the replica):

```
W=/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/MC-18
R=/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugMC-18_upgrade_counts_stopped_replica.py
timeout -k 10s 280s python3 $R --logs $W/logs/final-official-client60 --old $W/bin/official-0.18.1/tigerbeetle --new $W/bin/official-0.18.2/tigerbeetle --jobs 5 --client-timeout 60 bug:1 two:1 fresh:1 never:1 keep:1 < /dev/null
```

Decisive lines with three replicas (seconds, replica, log line; `--` marks a step of the test):

```
    5.091  --  mv the new binary (0.18.2) into place on R0
    8.016  --  stop R0 (SIGTERM)
    8.130  --  mv the old binary (0.18.1) into place on R0
    9.158  --  mv the new binary (0.18.2) into place on R1
    9.178  --  mv the new binary (0.18.2) into place on R2
   13.570  R1  2026-12-24 15:32:13.880Z info(replica): 1N: on_upgrade_timeout: upgrading from release=0.18.1..0.18.2
   17.224  --  start R0
   24.796  R0  2026-12-24 15:32:25.106Z error(multiversioning): release_execute: release 0.18.2 is not available; upgrade (or downgrade) the binary
   24.796  R0  thread 2691630 panic: release not available
   24.922  --  R0 exited by itself: status -6
   28.087  --  stop R2 (SIGTERM)
   88.158  --  client: lookup_accounts: NO REPLY within 60 s
   88.158  --  mv the new binary (0.18.2) into place on R0
   88.184  --  start R0
   98.301  --  client: lookup_accounts: reply after 9.9 s
```

**Expected:** R1 waits until R0 has the new release, R0 can still start with its old binary, and the cluster survives the stop of R2.

**Controls**, reported separately. X is the replica that is stopped, R0 above:

```
  fresh      upgrade started without X: 0/1   X starts with its binary: 1/1   reply with one more replica down: 1/1
  never      upgrade started without X: 0/1   X starts with its binary: 1/1   reply with one more replica down: 1/1
```

- **`fresh`:** the replica is started again before the others get the new binary. The upgrade started without it in 0 of 9 runs, and in 0 of 5 with two replicas.
- **`never`:** the replica never had the new binary. The upgrade started without it in 0 of 9 runs.

### Suggested fix

Store when each list was received, and count only replicas that still ping. The full patch is `confirmation/MC-18/fix.patch`:

```diff
         upgrade_targets: [constants.replicas_max]?struct {
+            received: stdx.Instant,
 // on_ping
+                        .received = self.clock.monotonic(),
 // on_upgrade_timeout
+            const now = self.clock.monotonic();
+            const recent: stdx.Duration = .ms(3 * self.ping_timeout.after * constants.tick_ms);
+                        if (targets.received.until(now).ns > recent.ns) continue;
```

**Tested:**
- The premature upgrade no longer happened (0 of 3 runs with three replicas, 0 of 2 with two), and the rolled-back replica kept running.
- A replica that only paused with the new binary was waited for, and the upgrade started once it was back (1 of 1).
- The upgrade tests pass (5/5), and 48 of 48 simulator seeds pass, the same as without the patch. I did not run the full test suite.

**Limit:** the patch narrows the window but does not close it. A replica that stopped less than three seconds before the check is still counted. With 0.4 s of silence, the patched build still upgraded (1 of 1).

**Workaround today:** start the rolled-back replica and let it run for a few seconds before installing the new binary on the others. This is what the `fresh` control does.

**Reproduction test** · [upgrade_counts_stopped_replica.py](<repro/test_bugMC-18_upgrade_counts_stopped_replica.py>)

## Bug 19: A replica rebuilt with tigerbeetle recover after an early cluster upgrade panics on every start until the cluster's third checkpoint

**Prior report** · [#2767](<https://github.com/tigerbeetle/tigerbeetle/issues/2767>) · Partly reported

**Already known** · a replica reformatted with a release that the cluster has not migrated to yet could panic

**New here** · it also panics on every start when recovered with the release that the cluster already runs, until the cluster's third checkpoint

**Likelihood** · Medium · Needs a cluster that was upgraded early and then loses a replica's data file, both within about its first 2,900 requests; quiet clusters stay exposed longer.

**Limits** · Tested only with three replicas and two recent versions

**Location**: src/tigerbeetle/main.zig:643

### Impact

`tigerbeetle recover` reports success, but the replica it builds aborts within seconds of every `tigerbeetle start`. Restarting does not help, so the lost replica stays lost.

Observed with the official 0.18.2 binaries and with this revision:

- **Crashes:** all 21 counted starts of a recovered replica crashed, in seven three-replica clusters.
- **Lost redundancy:** with a second replica stopped, none of the seven clusters served a client request within 15 s, although a supervisor kept restarting the recovered replica. In the 12 control and workaround clusters the same request took 1–2 s.
- **Healthy replicas:** the other two replicas never crashed.

The crashes stop once the rest of the cluster completes its third checkpoint (op 2879, taken when op 2911 commits). The same data file then started in all seven clusters. One op is one client request, so a busy cluster gets there quickly and a quiet one can take long. If a second replica is lost first, the cluster cannot commit and stays stuck until that replica returns.

### Trigger scenario

Three replicas, production configuration, release A = 0.18.1, release B = 0.18.2.

1. Format and start the cluster with A.
2. Upgrade all replicas to B. The upgrade itself moves the cluster to its first checkpoint, op 959.
3. Before op 2911 commits, replica 2 loses its data file.
4. Run `tigerbeetle recover` for replica 2 with B, the release the cluster runs. It exits with code 0.
5. Run `tigerbeetle start` on the new data file. It panics.

### Root cause

`recover` writes the release of the running binary into the root checkpoint of the new data file (`src/tigerbeetle/main.zig:643`, `src/vsr/superblock.zig:189`). A checkpoint id is a hash over the whole checkpoint state, including that release (`src/vsr/superblock.zig:388` and `:444-446`). The other replicas were formatted with A, so their root checkpoint has a different id.

The cluster keeps referring to its root id until the third checkpoint:

- **Cluster at checkpoint 959:** the new replica repairs its log. Prepares 960–1919 carry the cluster's root id (`src/vsr/replica.zig:7429-7432`), and `repair_header` asserts that it matches its own (`src/vsr/replica.zig:7985`).
- **Cluster at checkpoint 1919:** the new replica state syncs. That checkpoint has the root id as its grandparent (`src/vsr/superblock.zig:928-929`), and `SuperBlock.view_change` asserts that it matches (`src/vsr/superblock.zig:1057`).
- **Cluster at checkpoint 2879 or later:** nothing refers to the root any more, and state sync works.

Both assertions are correct, because they stop a replica whose storage has diverged. The wrong input is the root checkpoint that `recover` wrote. Neither `recover` nor `start` compares it with the cluster.

### Reproduction

Test: `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-6_recover_after_upgrade.py`. It uses only the `tigerbeetle` command line (Level 0), with no source change and no injected state.

| Method | Reproduced |
|---|---|
| Public API | 12/12 |
| Public API | 6/6 |
| Public API | 3/3 |

One trial is one start of a recovered data file. The rows are:

1. Official 0.18.1 → 0.18.2, four clusters, recovered at checkpoints 959 and 1919.
2. Official 0.18.2 → this revision, built unmodified as 0.18.3, two clusters, same checkpoints.
3. Official 0.18.1 → 0.18.2 on a real disk with Direct I/O and the documented in-place upgrade, one cluster at checkpoint 959.

Command for row 1 (about 90 s). `--development` is TigerBeetle's own flag for storage without Direct I/O, here `/dev/shm`:

```
W=/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output
C=$W/confirmation/CR-D-6
timeout -k 10s 4m python3 -I $W/repro/test_bugCR-D-6_recover_after_upgrade.py \
  --old $C/dl/0.18.1/tigerbeetle --new $C/dl/0.18.2/tigerbeetle \
  --new-debug $C/dl/0.18.2-debug/tigerbeetle \
  --trials 2 --starts 3 --development --dir /dev/shm/crd6-2683868/official < /dev/null
```

Output, exit code 0. `bug-cp1` and `bug-cp2` are recovered with 0.18.2 at checkpoints 959 and 1919; `ctl-old` is recovered with 0.18.1:

```
[  22.4s] bug-cp1.0      cluster ready: release_format=0.18.1 release=0.18.2 checkpoint=959
[  23.7s] bug-cp1.0      recover: exit code 0, new data file has release=0.18.2 checkpoint=0
[  25.2s] bug-cp1.0      start #1: CRASHED after 1.5s (SIGABRT, panic: reached unreachable code)
[  26.6s] bug-cp1.0      start #2: CRASHED after 1.5s (SIGABRT, panic: reached unreachable code)
[  28.2s] bug-cp1.0      start #3: CRASHED after 1.5s (SIGABRT, panic: reached unreachable code)
[  34.8s] ctl-old-cp1.0  replica 1 stopped: client request completed in 1s
[  36.5s] bug-cp1.0      -debug build: panic: reached unreachable code at vsr/replica.zig:7985 (repair_header) <- vsr/replica.zig:3317 (on_headers) <- vsr/replica.zig:1814 (on_message)
[  36.5s] bug-cp1.0      root checkpoint id: recovered file=c2efe61dac6a9d0a8cab8314ff30b029 rest of the cluster=2334ae8d4937cd36ef64f9810dcc36ae
[  46.9s] bug-cp2.0      -debug build: panic: reached unreachable code at vsr/superblock.zig:1057 (view_change) <- vsr/replica.zig:9533 (view_durable_update) <- vsr/replica.zig:10192 (transition_to_normal_from_view_change_status)
[  51.5s] bug-cp1.0      replica 1 stopped, supervisor restarts replica 2 (7 restarts): client request NOT served in 15s
[  83.6s] bug-cp1.0      cluster at checkpoint 2879: same data file starts and stays up
RESULT: BUG REPRODUCED (12/12); controls and workaround: passed in 6 cluster(s)
```

The `CRASHED` and `NOT served` lines show the bug. The expected behavior is that the recovered replica starts, catches up and counts towards the quorum. The controls do that:

- **Same history, recovered with A:** 0 crashes in four clusters.
- **Cluster formatted with B, recovered with B, same op range:** 0 crashes in four clusters.

### Suggested fix

**Code.** Let `recover` commit no-ops until the cluster's third checkpoint is durable. The new replica then state syncs to a checkpoint that does not refer to the root.
- I tested a prototype (`confirmation/CR-D-6/logs/prototype_fix.patch`, one file, +24/−4). Neither recovered replica crashed, one at each checkpoint, and both clusters served the client.
- It costs up to about 2,900 small requests on a nearly empty cluster.
- One unit test needs a new expected value, because `src/vsr/replica_test.zig:353` hard-codes the number of no-ops.
- I did not run the full test suite or the simulator with it.

**Workaround, also worth adding to `docs/operating/recovering.md`.** Recover with the release that formatted the cluster:
1. Run `tigerbeetle inspect superblock <data file>` on a replica that was never recovered, and read `release_format`.
2. Delete the crashing data file and run `recover` with that release's binary.
3. Start the replica with the current binary.

This worked in 4 of 4 clusters. The current binary must still bundle that release; 0.18.2 bundles 0.17.8, 0.17.9, 0.18.0 and 0.18.1.

**Test gap.** The simulator cannot find this, because it always reformats with the release of the initial format (`src/testing/cluster.zig:864`).

**Reproduction test** · [recover_after_upgrade.py](<repro/test_bugCR-D-6_recover_after_upgrade.py>)

## Bug 20: On macOS, a cluster permanently stops answering requests after losing one machine, if a freshly synced replica lost power just after acknowledging blocks it had not flushed

**Prior report** · [#2221](<https://github.com/tigerbeetle/tigerbeetle/pull/2221>) · Partly reported

**Already known** · a syncing replica's early acknowledgement can falsely make a checkpoint look durable, fixed in 0.16.0 by withholding it until all tables are synced

**New here** · on macOS the withheld acknowledgement is still sent before the synced blocks are flushed, so a power loss brings the same harm back

**Likelihood** · Low · Needs a macOS cluster with a lagging replica, a power loss within about one network round trip of a sync finishing, and then the loss of another machine.

**Limits** · Shown in the simulator with injected loss of unflushed writes, not on a Mac

**Location**: src/vsr/replica.zig:10899

### Impact

The two remaining replicas of a three-replica cluster stop committing for good, and every client request hangs. Some blocks of an acknowledged checkpoint then exist on neither replica. `tigerbeetle recover` cannot add a replacement machine either, because it needs a working cluster.

**This was reproduced in TigerBeetle's cluster simulator, not on a Mac.** The power failure is injected. The replica and grid code is unmodified.

- **Platform:** only macOS is affected, because Linux and Windows write synchronously. Upstream ships a macOS binary but supports only Linux for production (`docs/internals/HACKING.md:5`).
- **Likelihood is low.** Power must fail between the acknowledgement and the replica's next synchronous write, which is about one network round trip. Another replica must also be a checkpoint behind.
- **It heals if the machine that served the blocks survives.** The replica then fetches them again (0 stalls in 96 trials).

### Trigger scenario

Three replicas on macOS. The test configuration checkpoints every 20 operations.

1. C is offline for longer than a checkpoint. B's disk is slow, so B logs and acknowledges operations but executes few of them. A reaches checkpoint 39.
2. C returns and state syncs to checkpoint 39. It writes the last missing block and immediately acknowledges operations 48..51, without flushing.
3. A counts those acknowledgements, so checkpoint 39 now looks durable. B may therefore overwrite log entries it still needs to rebuild that checkpoint.
4. C loses power before its next synchronous write, and the unflushed blocks are gone.
5. B restarts and state syncs its superblock to checkpoint 39 from A. A is then lost for good.
6. C's power returns. Neither B nor C has the lost blocks.

### Root cause

- **Grid writes are not flushed on macOS.** `Zone.dsync()` is false for the grid (`src/vsr.zig:205`, used at `src/storage.zig:411`), and `dsync_all` is false (`src/stdx/io/darwin.zig:22`). A grid write is therefore `pwrite` without `F_FULLFSYNC` (`darwin.zig:851-852`).
- **The acknowledgement does not check for that.** After the last table, `sync_enqueue_tables` clears `sync_tables` (`src/vsr/replica.zig:10894`) and sends the withheld acknowledgements (`:10899`). `sync_grid_done()` (`:10800`) only checks that the blocks were written.
- **The existing flush does not cover this path.** The only flush in a running replica is at a checkpoint (`:5143-5146`).
- **Other replicas rely on the acknowledgement.** `docs/internals/sync.md:150` says a `prepare_ok` signals a fully synced checkpoint. The overwrite rule at `replica.zig:2152` depends on that.
- **The stall follows.** B and C both withhold acknowledgements until their tables are complete, which can no longer happen.

The exposure ends at C's next synchronous write to the data file, not at the next checkpoint, because `F_FULLFSYNC` covers the whole file.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 0/96 |
| Controlled timing | 0/96 |
| State injection | 94/96 |
| State injection | 39/96 |
| State injection | 94/96 |

The three injection batches, in order:
1. All unflushed blocks are lost as C sends the acknowledgement.
2. Only the newest block is lost.
3. All unflushed blocks are lost, but only after A has counted the acknowledgement.

**Test:** `.specular-output/repro/test_bugCR-D-11_unflushed_sync_ack.sh`. It clones commit `aea893f0` and patches two test files only (`src/testing/storage.zig`, `src/vsr/replica_test.zig`). The patch adds a power failure that loses grid writes newer than the last synchronous write.

**Command I ran** (exit 0, 164 s; leave `WORK` unset to rerun in a temporary directory):

```
WORK=/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-11/repro-run JOBS=40 timeout -k 10s 9m /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-11_unflushed_sync_ack.sh --with-fix < /dev/null
```

**Observed, one seed:**

```
C acknowledged ops 48..51: unflushed_blocks=13 synchronous_writes_queued=0
A counted it: commit_max=48, while C still has unflushed_blocks=13
C loses power: 13 of 13 unflushed blocks lost
  block address=33 checksum=238ffebee9f8d24fdf03337d042eaefe is on neither B nor C
  B: status=normal view=2 checkpoint=59 commit=67/67 head=71 tables_synced=false blocks_wanted=2 get_blocks_sent=1980
  C: status=normal view=2 checkpoint=59 commit=67/67 head=71 tables_synced=false blocks_wanted=2 get_blocks_sent=2048
replies=67/120, the last 300s without any (simulated)
in the last 60s of that: get_blocks sent by B=373 C=373, clients with an unanswered request=7/7
A's machine is replaced and runs `recover`: A is reformatting, replies=67/120
```

**Expected:** with the same faults and synchronous writes, the same seed gives:

```
replies=120/120, the last 0s without any (simulated)
A's machine is replaced and runs `recover`: A is up, replies=120/120
```

**All seeds:**

```
case                        trials errors stalled blocks lost on neither B nor C B log overwritten
level_0_public_api              96      0       0           0                  0                96
level_1_controlled_timing       96      0       0           0                  0                96
level_2_unflushed_lost          96      0      94          96                 94                96
level_2_last_write_lost         96      0      39          96                 39                96
level_2_lost_after_counted      96      0      94          96                 94                96
control_lost_before_ack         96      0       0          94                  0                 0
control_a_survives              96      0       0          96                  0                96

BUG REPRODUCED (level 2, state injection)
```

The key control is `control_lost_before_ack`. Losing the blocks one tick *before* the acknowledgement never stalls the cluster, so the early acknowledgement is what does the damage.

### Suggested fix

Flush before treating the tables as synced. In `sync_enqueue_tables`, if `completed_writes_flushed()` is false, call `flush_sectors`. Clear `sync_tables` and send the acknowledgements only once the flush has completed. Linux and Windows behaviour does not change.

I tested a 49-line prototype (`evidence/fix_prototype.patch`):
- **Same 96 seeds:** 0 stalls in every case, and `recover` works in the seed shown above.
- **Upstream cluster tests:** the 59 I ran all pass (two others were not run).
- **Upstream fuzzer:** 40 of 40 seeds pass, and the new flush ran 69 times across 25 of them.
- **Not tested:** macOS itself, and the prototype's branch where a checkpoint waits for this flush, which never ran in the fuzzer.

The simulator should also lose unflushed grid writes on a crash. A review of PR #2368 asked for that, but it was never added.

**Reproduction test** · [unflushed_sync_ack.sh](<repro/test_bugCR-D-11_unflushed_sync_ack.sh>)

## Bug 21: A replica that state-syncs to a checkpoint equal to its newest logged op panics on every later start, even after a routine upgrade

**Likelihood** · Low · Needs a replica to lose its connection when its newest operation is exactly a checkpoint one, roughly one in 960, and to restart soon after resyncing.

**Limits** · Older affected versions were identified from source, not run

**Location**: `src/vsr/journal.zig:1395`

### Impact

The affected replica never starts again. Every start panics during log recovery and leaves the data file unchanged, so restarting cannot help.

- **Observed:** all 37 trials that reached this on-disk state panicked on all three restarts. No other trial did.
- **Lost redundancy (observed):** a three-replica cluster has no spare left. When I stopped a second replica, clients got no answer within 20 s (3 of 3 trials). When replica 2 had recovered, the same request took 1.9 s (4 of 4).
- **Recovery (observed):** replacing the data file with `tigerbeetle recover` brought the replica back (4 of 4).
- **Affected versions:** I reproduced it on the official 0.18.1 → 0.18.2 upgrade, on 0.18.2, and on a build of `main` at `aea893f02`. By source, the assertion and these constants date back to 0.16.4.
- **Likelihood:** rare. The replica's newest op must be exactly a checkpoint op, which is one op in 960.

### Trigger scenario

This needs a multi-replica cluster with production constants. The first checkpoint op is 959.

1. The cluster pauses with op 959 as the newest op, committed on every replica.
2. Replica 2 loses its network connection. The others commit to at least op 1000, but not as far as the next checkpoint.
3. The connection returns. Replica 2 state-syncs to checkpoint 959, and its own log still ends at op 959.
4. Replica 2 restarts before it logs a newer op. This happens in one of two ways:
   - **Upgrade, no crash needed:** replica 2 had announced the new release before the cut, and the others upgraded meanwhile. Checkpoint 959 then carries the new release, so replica 2 re-executes itself right after the sync. This also happens with a busy client.
   - **Crash or restart:** it must fall between the end of the sync and the first newer log write. That window was 0.24–0.48 s on an idle cluster. A newer op logged first avoids the problem.
5. Every start from then on panics.

### Root cause

`torn_prepares` (`src/vsr/journal.zig:1359`) scans the log slots between the newest logged op and `op_prepare_max`. If the newest op is the checkpoint op, it assumes `op_prepare_max` lands in that same slot, and asserts it:

```zig
if (op_checkpoint > 0 and op_max == op_checkpoint) {                  // 1394
    assert(op_prepare_max_slot.index == op_checkpoint_slot.index);    // 1395
```

That needs `op_prepare_max` to be exactly one log length above the checkpoint. It is actually the next checkpoint + `lsm_compaction_ops` + 2 × `pipeline_prepare_queue_max` (`src/vsr.zig:1689-1697`):

| Constants | Log slots | `op_prepare_max` | Slots compared | Assertion |
|---|---|---|---|---|
| production (`src/config.zig:155-164`) | 1024 | checkpoint + 1008 | 943 vs 959 | always false |
| test (`src/config.zig:256-262`) | 32 | checkpoint + 32 | 19 vs 19 | always true |

The unit tests and simulator use the test constants, so they cannot catch this.

State sync is what creates the state. It replaces the checkpoint in the superblock without writing the log (`src/vsr/replica.zig:10591`). If the checkpoint has a newer release, it calls `release_transition` immediately (`:10620-10626`). The early return at `src/vsr/journal.zig:1378` only covers a newest op *below* the checkpoint.

### Reproduction

**Test:** `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-12_sync_head_checkpoint.py`

It runs three real, unmodified `tigerbeetle` processes, real clients, and a TCP proxy that cuts and restores replica 2's network. It never writes to a data file, and no source was modified.

| Method | Reproduced |
|---|---|
| Public API | 7/8 |
| Public API | 14/32 |
| Public API | 2/6 |
| Controlled timing | 8/8 |
| Controlled timing | 5/5 |

Each row is one configuration, in this order:
1. **Upgrade 0.18.1 → 0.18.2, nothing killed**, on real disks without `--development`. Two of the eight had a busy client. In the one miss, the upgrade had begun before the cut, so replica 2 had already logged op 961.
2. **SIGKILL at a random moment** in the first second after the network returned, `main` build.
3. The same on 0.18.2.
4. **SIGKILL when replica 2 logs that the sync finished**, `main` build.
5. The same on 0.18.2.

**Commands** (from `.specular-output`; `D=/mnt/run/tmp/crd12/dl`; `DISK` is an existing directory that supports `O_DIRECT`). Exit status 0 means the affected behaviour was seen as expected.

```
timeout -k 10s 580s python3 -B repro/test_bugCR-D-12_sync_head_checkpoint.py $D/tb-target --synced 0 --control 0 --upgrade 1 --upgrade-load 1 --upgrade-from $D/v0181/x/tigerbeetle --upgrade-to $D/v0182/x/tigerbeetle --verbose --jobs 1 --upgrade-dir $DISK < /dev/null
timeout -k 10s 240s python3 -B repro/test_bugCR-D-12_sync_head_checkpoint.py $D/tb-target --random 16 --synced 4 --control 2 --jobs 12 --seed 2 < /dev/null
```

**Decisive output, upgrade without a kill** (`final_upgrade_a.out`):

```
  [ 188.2s] upgrade-959-none-0: replica 2 pid 2712090 died by itself with -6, newest logged op 959
upgrade-959-none-0: synced=True checkpoint=959 newest_logged_op=959 starts=['panic(-6)', 'panic(-6)', 'panic(-6)']; first: pid 2712090 died by itself with -6
  | 2026-12-24 15:54:09.104Z info(replica): 2n: release_transition: release=0.18.1..0.18.2 (reason=sync_superblock_update_finish)
  | 2026-12-24 15:54:11.228Z info(replica): superblock release=0.18.2
  | thread 2712090 panic: reached unreachable code
```

**Same assertion, confirmed with symbols.** This is the official 0.18.2 debug build opening replica 2's data file from another upgrade trial:

```
thread 2726189 panic: reached unreachable code
/home/runner/work/tigerbeetle/tigerbeetle/zig/lib/std/debug.zig:420:14: 0x122a27d in assert (tigerbeetle)
/home/runner/work/tigerbeetle/tigerbeetle/src/vsr/journal.zig:1395:31: 0x19da454 in torn_prepares (tigerbeetle)
/home/runner/work/tigerbeetle/tigerbeetle/src/vsr/journal.zig:1278:57: 0x19d2f9a in recover_slots (tigerbeetle)
```

**Expected:** replica 2 starts and catches up, as it does in the controls:
- **Newest logged op 958 or 960, same kill:** 12 of 12 recovered.
- **Upgrade with newest logged op 958:** 1 of 1 synced, re-executed itself and recovered.
- **No kill and no upgrade:** 4 of 4 caught up.
- **Busy client, kill at the end of the sync:** 0 of 10 failed.

### Suggested fix

Exclude the checkpoint's slot only when `op_prepare_max` really wraps onto it:

```zig
if (op_prepare_max - op_max == slot_count) {
    assert(op_max == op_checkpoint);
    break :prepare_max journal.slot_for_op(op_prepare_max - 1);
} else {
    break :prepare_max op_prepare_max_slot;
}
```

**This fix was not tested**, because that needs a source edit and a build. By reading, nothing later in startup treats this state specially, and the 958 and 960 controls pass through that code.

- **Test coverage:** add a configuration where 2 × pipeline is not a multiple of the compaction interval. Pipeline 3 with the test constants gives checkpoint + 30 with 32 slots.
- **Open PR:** [#3901](https://github.com/tigerbeetle/tigerbeetle/pull/3901) also removes this assertion as part of a rewrite.
- **Until fixed:** replace the replica's data file with `tigerbeetle recover` while the rest of the cluster is healthy.

**Reproduction test** · [sync_head_checkpoint.py](<repro/test_bugCR-D-12_sync_head_checkpoint.py>)

## Bug 22: A healthy idle primary steps down 10 s after it dropped a request, although its clock has synchronized since

**Prior report** · [#2635](<https://github.com/tigerbeetle/tigerbeetle/pull/2635>) · Partly reported

**Already known** · a leftover `primary_abdicate_timeout` made a primary abdicate without a reason and caused spurious view changes, fixed in commit 419c24312 for closed-loop replication, which has since been removed

**New here** · the same timer, started by a request dropped for an unsynchronized clock, keeps running after the clock synchronizes

**Likelihood** · Low · Needs an idle cluster whose only early request arrives within about a second of the primary's election, while the next replica in line is down.

**Limits** · Measured only on localhost; a long-running cluster that loses clock synchronization was not tested

**Location**: src/vsr/replica.zig:3712

### Impact

An idle cluster loses a primary that is able to serve requests, and a client that sends a request during the view change has to wait.

- **Six replicas, with the next replica in line as primary down:** the cluster had no primary for 5.0 s. A client that sent a request in that time was served after 4.0 to 6.3 s. In the control runs it took 0.64 to 0.97 s.
- **Three replicas, all up:** the next primary took over within about 1 ms on localhost, and I measured no client delay.

The cluster recovers by itself and only availability is affected. A cluster under load is not affected, because any prepare that reaches its quorum stops the timer.

### Trigger scenario

This needs more than one replica and a request that arrives while the primary's clock is not synchronized. That is normal for about the first second after a primary is elected on restart. No fault is needed for the view change. The 5 s outage also needs the next replica in line to be down.

These are the times from one run with six replicas:

| Time since restart | Event |
|---|---|
| 0 s | Five of six replicas restart. Replica 3, next in line after replica 2, stays down. |
| 2.151 s | Replica 2 becomes primary of view 2. |
| 2.508 s | A client request arrives. The primary drops it because its clock is not synchronized, and starts the 10 s timer. The client gives up at 3.25 s. |
| 3.166 s | The primary's clock synchronizes. It can now serve requests, but none arrives. |
| 12.541 s | The timer fires. The primary abdicates and stops its heartbeats. |
| 13.767 s | The backups reach a quorum and change the view. View 3 belongs to replica 3, which is down. |
| 15.512 s | Another client sends a request. |
| 18.784 s | Replica 4 becomes primary of view 4. The waiting client is served at 19.63 s. |

### Root cause

1. When `on_request` drops a request because the clock is not synchronized, it starts `primary_abdicate_timeout` (`src/vsr/replica.zig:1977-1981`).
2. The timer stops only when no prepare is waiting for a quorum any more (`src/vsr/replica.zig:2334-2337`) or when a view change begins (`src/vsr/replica.zig:10297`). The clock synchronizes inside `Clock.tick()` (`src/vsr/clock.zig:445-512`), which does not tell the replica.
3. `on_primary_abdicate_timeout` sets `primary_abdicating` without checking whether there is still a reason (`src/vsr/replica.zig:3702-3713`).
4. `send_commit` then returns before it sends a heartbeat (`src/vsr/replica.zig:11428-11436`). The backups report a lost heartbeat and vote to leave the view (`src/vsr/replica.zig:1619-1626`).

The exit-view quorum is meant to ensure "that we do not start a view-change while normal request processing is possible" (`src/vsr/replica.zig:2557-2559`). It does not help here, because all backups lose the heartbeats together.

If the next primary is down, the replicas wait for the 5 s `view_change_status_timeout` before they try the next view (`src/vsr/replica.zig:1395-1399`).

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 0/1 |
| Public API | 3/4 |
| Public API | 4/7 |
| Public API | 7/7 |
| Public API | 7/7 |
| Controlled timing | 4/4 |
| Controlled timing | 2/2 |
| Controlled timing | 2/2 |
| Controlled timing | 2/2 |

The rows for each method are in the order the batches ran. "Reproduced" means that the primary abdicated after its clock had synchronized and the view changed.

- **Test:** `.specular-output/repro/test_bugCR-D-17_idle_primary_abdicates.py`. It starts real replicas on localhost, sends requests with the stock command-line client and reads the replica logs.
- **Public API runs** follow a fixed schedule. **Controlled timing runs** start the clients when the log shows an elected primary or the view change.
- **Source changes:** none. The binary is a ReleaseSafe build of commit `aea893f` with Zig 0.16.0.

Exact command of the final run (exit status 0, 53.8 s):

```
W=/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-17
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro
timeout -k 10s 110s python3 -I test_bugCR-D-17_idle_primary_abdicates.py --binary $W/bin/tigerbeetle --logs $W/logs/run4 > $W/logs/run4.txt 2>&1 < /dev/null
```

The full run starts 63 replicas, each needing about 1.1 GiB in `/dev/shm` and 1.5 GiB of memory. On a small machine, `--only public-3-0` runs one three-replica cluster. Use a new `--logs` directory for each run.

Key log lines from the run in the timeline:

```
+  2.508s 2026-12-24 15:52:15.249Z debug(vsr): 2: primary_abdicate_timeout started
+  2.508s 2026-12-24 15:52:15.249Z warning(replica): 2N: on_request: dropping (clock not synchronized)
+  3.166s 2026-12-24 15:52:15.907Z info(clock): 2: synchronized: accuracy=0ns
+ 12.541s 2026-12-24 15:52:25.282Z debug(vsr): 2: primary_abdicate_timeout fired
+ 12.541s 2026-12-24 15:52:25.282Z warning(replica): 2N: on_primary_abdicate_timeout: abdicating (view=2)
+ 13.750s 2026-12-24 15:52:26.491Z warning(replica): 4: tick_normal_heartbeat_fault: heartbeat lost (interval=519.905ms delay=1.559s)
+ 13.767s 2026-12-24 15:52:26.508Z info(replica): 2N: on_exit_view: view=2 quorum received (replicas=110011)
+ 13.767s 2026-12-24 15:52:26.508Z info(replica): 2N: transition_to_view_change_status: view=2..3 status=.normal...view_change
+ 18.784s 2026-12-24 15:52:31.525Z info(replica): 4N: transition_to_normal_from_view_change_status: view=4..4 primary
```

Selected rows of the final summary. `public-3` has three replicas, `public-6-down1` has six with one down, and `served-*` are controls:

```
run                dropped abdicated after the drop after clock sync  view no primary       late client  bug
public-3-0               3       yes        10.018s           9.222s  2..3     0.000s  served in 0.665s  REPRODUCED
public-6-down1-0         4       yes        10.033s           9.375s  2..4     5.017s  served in 4.122s  REPRODUCED
public-6-down1-1         2       yes        10.019s           9.942s  2..4     5.008s  served in 4.124s  REPRODUCED
public-6-down1-2         3       yes        10.642s           9.817s  2..4     5.011s  served in 4.477s  REPRODUCED
served-6-down1-0         0        no              -                -  2..2          -  served in 0.715s  no
served-6-down1-1         0        no              -                -  2..2          -  served in 0.765s  no

Public API: 7/7 reproduced
Controlled timing: 2/2 reproduced
Controls: 0/5 abdicated
```

**Expected behavior:** the primary's clock had been synchronized for more than 9 s and nothing was waiting for a quorum. The cluster should have stayed in view 2 and served the late client in under 1 s, as in the controls.

**Controls:** no control abdicated in any batch (0/2, 0/6, 0/5, 0/5, 0/5). In some, the first client came after the clock had synchronized. In the others, a request was dropped but a later one was served.

**The primary was healthy:** in separate three-replica runs, a client sent a request right after the abdication. The same primary served it in view 2 in 0.67 to 0.97 s, and the view did not change.

### Suggested fix

Check the reason again when the timer fires. This is not tested. I only checked it by reading, against every assert on the timer and the flag.

```zig
fn on_primary_abdicate_timeout(self: *Replica) void {
    assert(self.status == .normal);
    assert(self.primary());
    self.primary_abdicate_timeout.reset();
    if (self.solo()) return;

    if (self.primary_pipeline_pending() == null and
        self.clock.realtime_synchronized() != null)
    {
        // Started by a request dropped in `on_request()` while the clock was not synchronized.
        // The clock is synchronized now and no prepare is waiting: no reason to abdicate.
        self.primary_abdicating = false;
        self.primary_abdicate_timeout.stop();
        return;
    }
    // ... existing log line and `self.primary_abdicating = true;`
}
```

The flag must be cleared together with the timer, because `send_commit` asserts that the timer is ticking while the primary abdicates. A primary whose clock stays unsynchronized would still abdicate, as intended.

The existing test "Cluster: network: primary no clock sync" (`src/vsr/replica_test.zig:545`) covers only that case. A second test could let the clock synchronize after the drop and assert that the view stays the same.

**Reproduction test** · [idle_primary_abdicates.py](<repro/test_bugCR-D-17_idle_primary_abdicates.py>)

## Bug 23: Failover after a primary crash can take over 10 s longer while an older, replaced primary keeps resending a prepare

**Prior report** · [#3471](<https://github.com/tigerbeetle/tigerbeetle/pull/3471#discussion_r2757876762>) · Partly reported

**Already known** · the failure detector's author noted in review that an older-view prepare can be counted here, and accepted it because forwarded copies die out

**New here** · the old primary itself keeps resending the prepare, so it does not die out, with measured failover delays and false suspicion of a healthy primary

**Likelihood** · Low · Needs a replaced primary that can send but not receive, and a crash of its successor within about a second of its election, in an idle cluster.

**Limits** · One-way loss on direct connections never caused it; tests used a one-way relay or the simulator

**Location**: src/vsr/replica.zig:2045

### Impact

After a primary crash, clients can wait much longer for service than the failure detector intends. In the slowest trial with real servers, the client got its answer after 16.4 s, against 5.3 s in the control. The cluster recovers by itself and no data is affected, but the extra downtime is real.

The conditions are narrow, so I would rate this low severity:
- An older primary, already replaced, can send to the other replicas but receives nothing.
- The new primary crashes within about a second of its election.
- The new view has not yet prepared a request.

**Limit on the trigger:** one-way packet loss on direct TCP connections never caused the delay (0 of 12 trials), because the acknowledgements are lost too. It needs something between the replicas that terminates TCP and relays only one direction.

**Second effect of the same line:** if the old prepares arrive in one burst, backups can suspect a *healthy* new primary.
- With a relay that held messages back, all four remaining backups did so in 4/12, 2/4 and 11/12 trials.
- On direct TCP, after an ordinary two-way outage healed, at least one backup did so in 4 of 24 trials. The healthy primary was replaced in one of them.

### Trigger scenario

This needs six replicas at revision `aea893f02`, with the cluster idle.

1. Primary A loses its links to the other replicas. One client request still reaches A, which prepares it. No other replica has this prepare.
2. The other five replicas elect B.
3. A can send again but still receives nothing. It does not learn that it was replaced and keeps resending the prepare.
4. B crashes. The four survivors are exactly a view-change quorum.
5. Each resent prepare restarts the survivors' timers, so they suspect B late.

Slowest real-server trial, in seconds after B's crash:

| Time | A resends | Control (A stays silent) |
|---|---|---|
| -0.50 | B is elected | B is elected |
| 0 | B is killed | B is killed |
| 1.66, 4.47, 5.77, 8.64, 11.51 | the old prepare arrives | |
| 5.13 | | survivors suspect B |
| 5.34 | | client gets its answer |
| 16.29 | survivors suspect B | |
| 16.39 | client gets its answer | |

### Root cause

`on_prepare` signals the failure detector for any prepare above the replica's newest op, and only checks the view afterwards (line 2062):

```zig
if (message.header.op > self.op) {                       // src/vsr/replica.zig:2045
    self.commit_fault.signal(self.clock.monotonic());
}
```

The replica then drops the older-view prepare, but has already counted it as a sign of life of the current primary. `on_commit` does this correctly: it rejects other views first (2408-2416) and signals only then (2431).

- **Why the signal matters:** a backup suspects the primary once the silence exceeds three times the average signal interval (`src/vsr/fault_detector.zig:86`). Every signal restarts the silence.
- **Why A does not stop:** `on_prepare_timeout` (3632) resends until A hears of the newer view, with random gaps of up to about 10 s. The abdication timeout only stops A's heartbeats. In the slowest trial A resent the prepare twice after logging "abdicating".
- **Why a burst has the opposite effect:** while B is alive, `replicate` (8585) forwards every old copy it receives. Backups count each copy twice and B counts it once, so the backups' limit can fall below B's 500 ms heartbeat period.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 1/12 |
| Public API | 0/12 |
| Controlled timing | 0/4 |
| Controlled timing | 7/15 |
| Controlled timing | 1/3 |
| Controlled timing | 2/4 |
| Controlled timing | 9/16 |
| Controlled timing | 287/400 |
| Controlled timing | 0/12 |
| Controlled timing | 0/4 |
| Controlled timing | 0/12 |
| Controlled timing | 0/4 |
| Controlled timing | 0/8 |

A trial counts if the failover ended more than 2 s later than in its paired control. With real servers, the survivors must also have logged a sign of life from after B's death. The rows are, in order:
- **Rows 1–2:** B is killed at a random time, 0–10 s after its election.
- **Rows 3–7:** B is killed 0.5 s after its election.
- **Row 8:** the project's own cluster simulator, one trial per seed, same kill time.
- **Rows 9–11:** the relay holds messages back and delivers them in one burst. Failover was about 4 s *earlier* here.
- **Rows 12–13:** direct TCP connections with one-way packet loss.

**Test:** `.specular-output/repro/test_bugCR-D-21_stale_prepare_delays_failover.py`. It runs six real, unmodified servers and the real `tigerbeetle repl` client. Proxies between the replicas only forward, hold back or drop whole messages.

Command for row 7:
```
O=/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output; W=$O/confirmation/CR-D-21
timeout -k 10s 4m python3 $O/repro/test_bugCR-D-21_stale_prepare_delays_failover.py \
  --binary $W/build/head/tigerbeetle --fixed-binary $W/build/fixed/prefix/bin/tigerbeetle \
  --modes stale,mute,fixed --trials 16 --kill-after 0.5 --parallel 12 \
  --json $W/logs/final-level1/results.jsonl --keep-logs $W/logs/final-level1 < /dev/null
```

Decisive output. `stale` is the affected build, `mute` the control in which A stays silent, `fixed` the corrected build, and op P the old prepare:
```
 stale   16/16 | min 2.9  median 7.8  mean 7.7  max 16.4   [2.93, 3.81, 4.06, 4.17, 4.21, 4.42, 5.42, 7.69, 7.83, 9.01, 9.28, 9.58, 10.83, 11.8, 12.1, 16.39]
  mute   16/16 | min 5.2  median 5.3  mean 5.3  max 5.4   [5.16, 5.17, 5.18, 5.23, 5.24, 5.24, 5.24, 5.26, 5.26, 5.27, 5.27, 5.28, 5.28, 5.34, 5.41, 5.41]
 fixed   16/16 | min 5.2  median 5.2  mean 5.2  max 5.5   [5.15, 5.16, 5.16, 5.17, 5.2, 5.21, 5.22, 5.22, 5.26, 5.26, 5.27, 5.28, 5.29, 5.29, 5.32, 5.54]
  op P = 4 of view 1 received from A at (s): [-0.15, 1.66, 4.47, 5.77, 8.64, 11.51]
   2026-12-24 17:31:27.366Z warning(replica): 0: tick_normal_heartbeat_fault: heartbeat lost (interval=1.592s delay=4.782s)
   first client answer at 16.39 s, in the paired control at 5.34 s
REPRODUCED in 83 s
```

**Expected:** the survivors suspect B about 5.1 s after its death, as in the control. **Observed:** they waited until 4.8 s after the last old prepare, 16.3 s after B's death. In one of the 16 trials service came back more than 2 s *earlier* than in the control.

**Simulator, 400 seeds, from B's crash to the next election:**

| Build | Median | Longest |
|---|---|---|
| Affected, A resends | 11.0 s | 33.7 s |
| Fixed, A resends | 6.9 s | 7.7 s |
| Either build, A silent | 6.9 s | 7.5 s |

### Suggested fix

Count only prepares of the current view, as `on_commit` does:
```zig
if (message.header.view == self.view and message.header.op > self.op) {
    self.commit_fault.signal(self.clock.monotonic());
}
```

**Tested:**
- **Delay:** 0/16 and 0/12 late trials with real servers, and 0/400 in the simulator.
- **False suspicion of a healthy primary:** 0/12 with held-back messages and 0/16 on direct TCP.
- **Existing tests:** all 61 cluster tests, both failure detector tests and VOPR seeds 1–24 pass.
- **New regression test:** it fails on the original code (`FailoverDelayed`) and passes with the fix. Both are in `confirmation/CR-D-21/patch/fix_and_test.diff`.

**Reproduction test** · [stale_prepare_delays_failover.py](<repro/test_bugCR-D-21_stale_prepare_delays_failover.py>)

## Bug 24: Replica with a smaller --limit-storage panics when a peer requests a block beyond that limit

**Prior report** · [#1207](<https://github.com/tigerbeetle/tigerbeetle/pull/1207>) · Partly reported

**Already known** · a lagging replica panicked when a peer requested a block beyond the end of its data file, in the storage read, fixed in 2023

**New here** · such a request still panics the replica in an earlier check if the address also exceeds a smaller local --limit-storage

**Likelihood** · Low · Needs an experimental storage limit set lower on one replica than on its peers, and that replica returning while another one resyncs.

**Limits** · In the tested setup the replica would soon have stopped at its own limit anyway

**Location**: src/vsr/grid.zig:1221

### Impact

A replica that runs with a smaller `--limit-storage` than its peers aborts when one of them asks it for a grid block beyond that limit. The only message is `panic: reached unreachable code`, which says nothing about storage or the limit.

Observed on 6-replica clusters running the official 0.18.2 release:
- **Crash:** the replica aborted in all 13 trials of the scenario below, about 3 seconds after it was started.
- **Restarting does not help while the peer is syncing:** under a restart loop it aborted 3 to 5 times in a row.
- **The cluster can stay without a primary for longer:** I took down the old primary and one more replica, so that this replica's vote was needed. A new primary was active after 16.6–18.8 s, against 7.5 s when the replica had the default limit (4 runs each).

The severity is limited. `--limit-storage` is experimental, the limits must differ, and the replica must be behind its peers. Its data file is not damaged, and it did not panic with the default limit. Without the request it would still have reached its limit here, but only after 16–21 s and with an error telling the operator to increase `--limit-storage`.

### Trigger scenario

This needs a cluster of 6 replicas on 0.18.2. Replica 0 runs with `--experimental --limit-storage=3GiB`, the others with the default of 16TiB. Limits can also differ while an operator raises them one replica at a time, but I did not test that variant.

1. Replica 5 goes offline. The cluster commits more than 1024 batches, the length of the log, so replica 5 will need state sync.
2. Replica 0 goes offline. The other four keep serving writes for 930 batches, and their data files grow to 4.5 GiB.
3. Both come back together. Replica 0 catches up from the log. Replica 5 state syncs and asks randomly chosen peers, including replica 0, for the blocks it lacks.
4. The first request for an address above 4096 aborts replica 0.

### Root cause

- `on_get_blocks` passes the requested address to `Grid.read_block` without checking it (`src/vsr/replica.zig:3401`).
- `read_block` evaluates `maybe(grid.free_set.is_free(address))` (`src/vsr/grid.zig:1221`). `maybe` accepts both results and only serves as documentation (`src/stdx/stdx.zig:400`), but its argument is still evaluated.
- `is_free` looks up `address - 1` in a bit set (`src/vsr/free_set.zig:469`). That bit set is sized by the local `--limit-storage`, rounded up to 4096 blocks (`src/vsr/free_set.zig:690`). With 3GiB it has 4096 bits, so any higher address fails its bounds assertion. Release builds keep assertions enabled.

The intended protection comes too late. A read beyond the end of the data file returns zeros, fails the checksum, and the request is ignored (`src/storage.zig:354-367`, `src/vsr/replica.zig:3424`). The comment there names this very case: "Another replica requested a block, but we are lagging far behind". The assertion runs before that read.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 0/3 |
| Public API | 0/3 |
| Public API | 13/13 |
| Controlled timing | 2/3 |
| Controlled timing | 4/4 |
| Controlled timing | 2/2 |
| Controlled timing | 9/9 |

- **Public API rows:** 13/13 is the scenario above. The two 0/3 rows are earlier drafts in which replica 0 was never asked for such a block. In one it was itself too far behind; in the other, replica 5 did not need state sync.
- **Controlled timing rows, in order:** first explorations with the restarts one second apart, production flags on a real disk, the official debug build under gdb, and the restart loop.

The test uses the unmodified release binary, its public command line and process restarts. There is no source change. By default it takes about 90 seconds and needs roughly 90 GiB in `/dev/shm` (about 30 GiB with `--jobs 1`).

```
TB_LOGS=/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-25/logs/default timeout -k 10s 400s python3 -I /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-25_out_of_range_block_request.py < /dev/null
```

Key output; the `PANIC` line shows the abort (signal 6, SIGABRT):

```
[bug#0  37.6s] replica 0: PANIC, exit status -6
    2026-12-24 18:05:31.433Z info(replica): 0n: transition_to_normal_from_recovering_status: view=1 backup
    thread 2794388 panic: reached unreachable code
--- summary
bug          1/1 triggered   ['PANIC']
no-peer      0/1 triggered   ['DOCUMENTED LIMIT ERROR']
equal-limit  0/1 triggered   ['ALIVE']
in-range     0/1 triggered   ['ALIVE']
BUG REPRODUCED, controls as expected
```

**Observed**, end of replica 0's log in a run with `--log-debug`:

```
2026-12-24 17:58:10.683Z debug(replica): 0n: on_get_blocks: reading block (replica=5 address=6575 checksum=69dcf949b85903a57b1d44f45b264c59)
thread 2787243 panic: reached unreachable code
Cannot print stack trace: stack tracing is disabled
```

**Expected**, the same situation with the default limit. The request is ignored and the replica stays up:

```
2026-12-24 18:01:02.464Z debug(replica): 0n: on_get_blocks: reading block (replica=5 address=6645 checksum=a8ac67eb0279084abadaf48d4e475d8a)
2026-12-24 18:01:02.467Z debug(replica): 0n: on_get_blocks: error: invalid_checksum: (destination=5 address=6645 checksum=a8ac67eb0279084abadaf48d4e475d8a)
```

The debug build names the failing check. The next frames are `read_block`, `on_get_blocks` and `on_message`:

```
#8  0x0000000001a7adcf in bit_set.DynamicBitSetUnmanaged.isSet (self=..., index=6920) at /home/runner/work/tigerbeetle/tigerbeetle/zig/lib/std/bit_set.zig:823
#9  0x000000000148091e in vsr.free_set.FreeSet.is_free (set=..., address=6921) at /home/runner/work/tigerbeetle/tigerbeetle/src/vsr/free_set.zig:469
```

| Control | Panics | What happened instead |
|---|---|---|
| Replica 5 stays offline (`no-peer`) | 0/11 | Ten runs stopped with "restart the replica increasing '--limit-storage'". One was watched for only 12 s and was still up. |
| Replica 0 has the default limit (`equal-limit`) | 0/10 | In five runs with a debug log it was asked for 74 blocks beyond address 4096 and ignored them all. |
| Same 3GiB limit, less data (`in-range`) | 0/4 | It was asked for 16–26 blocks per run, all within the limit, and stayed up. |

### Suggested fix

In `on_get_blocks`, skip a requested block whose address is larger than `self.grid.free_set.blocks_acquired.bit_length`, before acquiring a read. The handler already ignores blocks it cannot serve, and in the control replica 5 finished its sync despite the ignored requests.

Removing the `maybe` at `src/vsr/grid.zig:1221` should also work, because the read then fails the checksum as in the control. I have not tested either change.

The simulator gives every replica the same limit (`src/testing/cluster.zig:725`), so a regression test needs one replica with a smaller limit. Until this is fixed, running all replicas with the same limit avoids the panic.

**Reproduction test** · [out_of_range_block_request.py](<repro/test_bugCR-D-25_out_of_range_block_request.py>)

## Bug 25: aof recover silently loses or alters acknowledged transfers that relied on a pending transfer having expired

**Likelihood** · Medium · Needs the experimental append-only log, a rebuild from it, and transfers that relied on a pending transfer having expired; no fault or special timing is involved.

**Limits** · The original cluster had a single replica; older affected releases were identified from source only

**Location**: src/aof.zig:449

### Impact

A cluster rebuilt with `aof recover` can be missing transfers that the original cluster acknowledged as `created`, or record them with a smaller amount. Posted account balances are then wrong too.

This affects transfers that relied on an earlier pending transfer having expired. They spent the balance it had reserved, used an account it had temporarily closed, or took their amount from the available balance (`balancing_debit`). Transfers that build on a lost one are lost as well.

In the test, three of four acknowledged payments were missing after recovery. The fourth had an amount of 30 instead of 100, and all seven accounts had wrong posted balances.

- **Silent:** `aof recover` exits 0 without a warning, and `aof debug` prints the same data checksum for both logs.
- **Permanent in the recovered cluster:** a normal restart releases the leftover reservations but does not bring the transfers back. Resubmitting one under its original ID returns `id_already_failed`.
- **The log itself is intact:** a patched build recovered the correct state from the same file.

The append-only file (AOF) is an experimental feature that needs `--experimental`. The defect is in current `main` (aea893f0), where I ran it. By source inspection only, it is also in every release from 0.15.0, the first with automatic expiry, to 0.18.2.

### Trigger scenario

The cluster must write an AOF (`--experimental --aof-file=...`). No fault or race is needed.

1. Account 2 has `debits_must_not_exceed_credits` and holds 100. A pending transfer with `timeout=1` reserves all of it.
2. The pending transfer expires. The cluster releases the 100 and logs this as a `pulse` operation.
3. A payment of 100 from account 2 is acknowledged as `created`.
4. The log is replayed with `aof recover` into a new cluster started with `--experimental --aof-recovery`.
5. The expiry is skipped, so the 100 is still reserved. The recovered cluster rejects the payment, and the tool ignores the rejection.

### Root cause

Each side of the recovery expects the other to expire pending transfers.

- **The tool skips expiry.** `replay_message()` starts with `if (header.operation.vsr_reserved()) return false;` (`src/aof.zig:449`). `pulse` is reserved operation 4 (`src/vsr.zig:315`, `:357-359`). The later case `// Pulses are replayed to handle pending transfer expiry.` / `.pulse => return true,` (`src/aof.zig:460-461`) is therefore never reached.
- **The recovering replicas do not expire anything either.** `pulse_enabled()` returns false under the comment ``// Pulses are replayed during `aof recovery`.`` (`src/vsr/replica.zig:11464-11465`).

Pending transfers therefore stay active for the whole replay, and later transfers run into them:

| What the later transfer meets | Result | Code |
|---|---|---|
| Balance still reserved | `exceeds_credits` | `src/state_machine.zig:3892` |
| Account still closed | `debit_account_already_closed` | `src/state_machine.zig:3826` |
| Less available balance with `balancing_debit` | smaller amount | `src/state_machine.zig:3832-3835` |

The loss stays hidden because `replay_callback()` discards every reply (`src/aof.zig:475-488`) and `aof debug` uses the same filter (`src/aof.zig:1178`).

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 3/3 |
| Public API | 1/1 |

The first row recovers into one replica. The second recovers into a three-replica cluster (`--replicas 3 --controls 0`). Both use unmodified release builds and only `tigerbeetle format|start|repl` and `aof recover|debug`.

Test: `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-27_aof_recover_skips_expiry.py`

```
timeout -k 10s 4m python3 /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-27_aof_recover_skips_expiry.py --trials 3 --controls 1 --workdir /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-27/run/base < /dev/null
```

Decisive output of trial 1. The other two trials differ only in checksums and timing:

```
[expiry-1] source: payments acknowledged as 102=created, 103=created, 202=created, 302=created
[expiry-1] aof recover: exit code 0, 0 error/warning lines about the replay []
[expiry-1] log of the source cluster:    1:pulse 3:create_accounts 5:create_transfers 8:pulse 12:create_transfers
[expiry-1] log of the recovered cluster: 2:create_accounts 3:create_transfers 4:create_transfers
[expiry-1] `aof debug` data checksums of the two logs: equal ['306864222061243205714084059302027936921', '306864222061243205714084059302027936921']
[expiry-1] recovered cluster, normal mode, no holds left: resubmitting transfer 102 returns id_already_failed
[expiry-1] DIFFERENCES:
[expiry-1]   transfer 102: source amount=100, recovered: MISSING
[expiry-1]   transfer 103: source amount=100, recovered: MISSING
[expiry-1]   transfer 202: source amount=50, recovered: MISSING
[expiry-1]   transfer 302: source amount=100, recovered: amount=30
[expiry-1]   account 1: source debits_posted=200 credits_posted=100, recovered: debits_posted=200 credits_posted=0
[expiry-1]   account 2: source debits_posted=100 credits_posted=100, recovered: debits_posted=0 credits_posted=100
holds released by expiry: 3/3 recovered clusters differ from their source, 0 inconclusive
exit=1
```

A "hold" is a pending transfer, and the number before each operation is its position in the log. The expiry at position 8 is absent from the recovered log.

- **Expected:** the recovered cluster has the same accounts and transfers as the original. `src/aof.zig:4-6` says it "should be logically identical".
- **Control:** the same accounts and payments, with the pending transfers voided explicitly instead of expiring. Recovery was correct:

```
[control-1] recovered cluster, normal mode, no holds left: resubmitting transfer 102 returns exists
[control-1] recovered cluster equals the source (7 accounts, 12 transfers)
control, holds voided:    0/1 recovered clusters differ from their source, 0 inconclusive
```

### Suggested fix

Replay pulses, as the comments already promise. This needs two changes:

1. **Filter** (`src/aof.zig:449`): `if (header.operation != .pulse and header.operation.vsr_reserved()) return false;`
2. **Replica**: accept a replayed pulse that carries the tool's client ID, and reply to it. This touches the header checks (`src/vsr/message_header.zig:643-650`, `:793`, `:804`, `:930`) and the client table update (`src/vsr/replica.zig:5574`).

The first change alone is not enough. The replica drops each replayed pulse with `on_message: invalid (command=.request, pulse: client != 0)`, and `aof recover` had not finished after 15 s.

The full patch is `confirmation/CR-D-27/fix-full.patch` (3 files, +28/-16). Tests of the patch:

- The recovered cluster equals the original with one replica and with three (one trial each).
- One log written by an unmodified cluster was recovered with both builds: `same log: unmodified build differs, patched build equal`.
- `zig build test:unit`: 366 of 368 passed, 2 skipped.
- Not run: `.github/ci/test_aof.sh` and the simulator.

The patch lets pulse messages carry a client ID, and maintainers may prefer another design. Outside recovery mode, replicas ignore requests that carry a timestamp (`src/vsr/replica.zig:1963`), so the relaxed request check does not affect normal clusters.

CI misses this defect because `.github/ci/test_aof.sh:40` uses no pending transfers, and its checksum comparison leaves pulses out. A regression test should let pending transfers expire and compare accounts and transfers with the original cluster.

**Reproduction test** · [aof_recover_skips_expiry.py](<repro/test_bugCR-D-27_aof_recover_skips_expiry.py>)

## Bug 26: `aof merge` aborts when the merged log has more than 1,024 entries, so longer logs cannot be prepared for recovery

**Prior report** · [#2959](<https://github.com/tigerbeetle/tigerbeetle/pull/2959>) · Partly reported

**Already known** · the same assertion failed in a replica after state sync, and was fixed on that path only

**New here** · `aof merge` fails it on every merge of more than 1,024 entries, which is unreported and unfixed

**Likelihood** · Medium · Needs the experimental append-only log and a merge of more than 1,024 requests, which any regularly used cluster exceeds; it then happens every time.

**Limits** · Only the current code was run; older affected releases were identified from source

**Location**: src/aof.zig:174

### Impact

`aof merge` is killed by SIGABRT when its output would pass 1,024 entries. It happens every time, in debug and release builds. One entry is one committed operation, which can be a whole batch of transfers.

`merge` is the documented way to prepare logs for `aof recover`. It is needed when a replica was restarted, or when the logs of several replicas are combined. In the test with a restarted replica, neither command restored the data:

- `aof recover` stopped where the log backtracks, after 301 of 1,123 data operations.
- `aof merge` aborted and left a `prepared.aof` with only the first 1,024 entries. That partial file passes `aof debug`.

The recorded logs are not damaged. A tool with the fix below recovered all 1,123 data operations from the same file. A log whose replica was never restarted can still go to `aof recover` directly, as the CI test does.

The AOF requires `--experimental`. I ran the current `main` (`aea893f02`). By source check, all 72 release tags from 0.16.21 (January 2025) to 0.18.2 have the same code.

### Trigger scenario

1. Start a replica in the default configuration with `--experimental --aof-file=x.aof`.
2. Commit some operations and restart the replica. It replays the operations since its last checkpoint and appends them to the log again.
3. Continue until the log holds more than 1,024 distinct operations.
4. Run `aof merge -- x.aof`. It aborts at entry 1,025.

A cluster needs no restart: merging the logs of three replicas with 1,110 operations each aborts in the same way.

### Root cause

The AOF writer counts the entries written since the last reset and asserts a limit of `journal_slot_count`, which is 1,024 (`src/config.zig:158`):

```zig
assert(self.state.writing.unflushed < constants.journal_slot_count);   // src/aof.zig:174
```

The limit belongs to a replica, whose AOF must not run further ahead than its write-ahead log can hold (`src/aof.zig:133-135`). A replica resets the counter at each checkpoint (`src/vsr/replica.zig:5061`) and at state sync (`src/vsr/replica.zig:10556`).

`merge` creates its own writer (`src/aof.zig:652`) and calls `write` once per entry (`src/aof.zig:770`). Nothing in that loop (`src/aof.zig:741-776`) resets the counter, so write 1,025 fails.

Commit `57f7eceaa` added the counter. No test catches the problem: `test "aof merge" {}` is empty (`src/aof.zig:1072`), and `.github/ci/test_aof.sh` never runs `merge`.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 16/16 |

That is four runs with four merges each: a restarted replica's log and a three-replica set, each with a debug and a release build. The affected binaries are unmodified.

- **Test:** `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-28_aof_merge_aborts.py`
- **Duration:** about 35 seconds once the binaries exist. A first run also builds them, which took 142 seconds here.
- **Options:** `--aof-fixed` and `--save` are optional.

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro
timeout -k 10s 20m python3 -B test_bugCR-D-28_aof_merge_aborts.py --aof-fixed /mnt/run/tmp/crd28/cache-aoffixed/o/3f0f4d135b08962d189c1647c79f6287/aof --save /mnt/run/tmp/crd28/save5 < /dev/null
```

Decisive output:

```
[ 11.3s] long log (same, later):    1458 entries, 1148 distinct, ops 1..1148, hash chain breaks at entry 311 (op 310 is followed by op 1)
[ 18.2s]   ok   aof recover: exit status 1, error: AOFChecksumChainMismatch, 301 of 1123 data operations replayed
[ 19.9s]   BUG  long, debug: killed by SIGABRT, prepared.aof has 1024 entries, 1024 distinct, ops 1..1024, hash chain unbroken
[ 19.9s]   BUG  long, release: killed by SIGABRT, prepared.aof has 1024 entries, 1024 distinct, ops 1..1024, hash chain unbroken
[ 19.9s]   BUG  cluster, debug: killed by SIGABRT, prepared.aof has 1024 entries, 1024 distinct, ops 1..1024, hash chain unbroken
[ 19.9s]   BUG  cluster, release: killed by SIGABRT, prepared.aof has 1024 entries, 1024 distinct, ops 1..1024, hash chain unbroken
[ 32.9s] RESULT: BUG PRESENT (4/4 merges of more than 1,024 entries aborted; all controls passed)
```

The debug build names the assertion. This is from the `aof merge -- long.aof` output:

```
thread 2758945 panic: reached unreachable code
src/src/aof.zig:174:19: 0x1184954 in write (aof)
            assert(self.state.writing.unflushed < constants.journal_slot_count);
src/src/aof.zig:770:37: 0x1187778 in merge (aof)
error: process terminated with signal ABRT
```

**Expected:** `merge` exits with status 0 and writes all 1,148 distinct entries.

Controls:

| Control | Result |
|---|---|
| Same log cut after 1,024 operations | Merge succeeds |
| Same log cut after 1,025 operations | Merge aborts |
| Same history at 339 operations, after the restart | Merge and recovery succeed |
| Patched tool on the same logs | All entries written, 1,123 of 1,123 data operations recovered |
| Whole test with the patched tool in place of the original | "bug not present", exit status 1 |

### Suggested fix

Reset the counter in the merge loop, as state sync already does:

```diff
                 try output_aof.write(
                     message,
                 );
+                // `unflushed` bounds how far a replica's AOF can run ahead of the WAL backing it.
+                // Here there is no WAL, and no checkpoint that would reset the counter.
+                output_aof.sync();
```

I tested this patch with the controls above. It is saved as `suggested-fix.patch` in the finding directory.

A regression test should merge a log with more than 1,024 entries, for example in `.github/ci/test_aof.sh`. I have not written one.

**Reproduction test** · [aof_merge_aborts.py](<repro/test_bugCR-D-28_aof_merge_aborts.py>)

## Bug 27: `aof merge` drops all later entries of a file after one damaged `size` field, and exits with code 0

**Likelihood** · Low · Needs the experimental append-only log, damage to one particular field, for example when the volume fills up mid-entry, and no other input with an intact copy.

**Limits** · Tested on small in-memory volumes; power loss and disk volumes were not tested

**Location**: src/aof.zig:531 (and src/aof.zig:689)

### Impact

A cluster restored from AOF files can lack acknowledged transfers, and no step reports an error.

**Observed with one replica:**
- `aof merge` wrote ops 1..225 of 734, printed "validated" and exited with code 0. All 734 ops were intact in the input file.
- The cluster recovered from that output had 2 of 6 accounts. It was missing 100,001 transfers that clients had seen acknowledged.

**Observed with three replicas:** replicas write identical AOFs, so volumes of equal size fill up at the same byte. All three files were damaged at the same offset. Merging two of them (the documented minimum) or all three lost the same 103 of 328 ops.

**Limits:**
- The input files are not changed, so the data can still be extracted if the operator notices. The merged file and the recovered cluster do not repair themselves.
- One input with an intact copy of the later entries hides the problem (tested).
- The AOF option requires `--experimental`.

### Trigger scenario

1. A replica runs with `--aof-file` and small requests.
2. The AOF volume fills up while an entry is being written. The server stops with `panic: aof failure`, and the first bytes of that entry stay in the file.
3. The operator frees space and restarts. The server appends the next entry directly after the incomplete one and keeps serving.
4. Later the operator runs `aof merge` on the file, then `aof recover`.

Entries are lost if the cut leaves 64, 96 or 112 bytes of the entry. The reader then finds a checksum or the next magic number where `size` should be. A disk fault that sets a high bit of `size` has the same effect.

### Root cause

- `Iterator.next` compares the bytes it read with `size_disk()`, which comes from the `size` field on disk (src/aof.zig:531-535). It does this before it checks the magic number (:537) and the header checksum (:542), which would reveal the damage.
- One read returns at most 1 MiB + 16 bytes. Any `size` above 1 MiB is therefore reported as `AOFShortRead`, wherever the entry is in the file.
- After a bad magic number or checksum, `merge` searches for the next entry with `skip` (:668-687). After `AOFShortRead` it assumes a truncated last entry and stops reading the file (:689-695).
- On restart the server seeks to the end of the AOF and leaves the incomplete entry in place (src/stdx/io/common.zig:283).

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 1/1 |
| Public API | 1/1 |
| Public API | 3/33 |
| State injection | 12/32 |

The rows are, in order:
1. One replica with 116 KiB free on the AOF volume, a size chosen so that the cut falls in front of `size`.
2. Three replicas with the same free space.
3. 33 consecutive volume sizes, which covers every cut position of a 528-byte entry (one transfer per request) once. Larger entries are hit less often.
4. Each bit of one `size` field flipped, merged with a second AOF that has that entry intact.

Server, clients and `aof` tool are unmodified release builds of aea893f. The volumes are small tmpfs mounts in a private namespace, and the servers ran with `--development`. The run takes 28 s.

Test: `.specular-output/repro/test_bugCR-D-29_aof_merge_drops_tail.py`

```
AOF_FIXED=/mnt/run/tmp/crd29/aof-fixmin timeout -k 10s 150 python3 -I /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-29_aof_merge_drops_tail.py --out /mnt/run/tmp/crd29/out3 < /dev/null
```

Decisive output:

```
[  4.5s] single   server stopped: thread 54 panic: aof failure
[ 10.1s] single   after the restart: 100000 transfers in 500 requests acknowledged, then transfer id=1 (1000000 from account 1 to 2)
[ 10.1s] single   AOF: 13242336 bytes, incomplete entry at 118672 has 112 bytes, 13123552 intact bytes follow; size field reads 4106550402
[ 10.4s] single     | /mnt/run/tmp/crd29/out3/single-r0.aof: Skipping truncated entry at EOF.
[ 10.4s] single   aof merge: exit code 0, prepared.aof has ops 1..225, 509 of 734 ops missing
[ 10.7s] cluster  aof merge of two AOFs: exit code 0, ops 1..225, 103 of 328 ops missing
[ 11.0s] cluster  aof merge of three AOFs: exit code 0, ops 1..225, 103 of 328 ops missing
[ 14.3s] bitflip  size field:       entries lost for 12 of 32 bits (bits 20,21,22,23,24,25,26,27,28,29,30,31), [293] of 403 entries each, exit codes [0]
[ 25.1s] single   original cluster:   6 accounts, sum of debits 1006663768, account 1 debits 1000000
[ 25.1s] single   recovered cluster:  2 accounts, sum of debits 2089617, account 1 debits NOT FOUND
[ 27.5s] sweep    entries lost in 3 of 33 runs; cut positions seen: 33 different, 0..512 bytes; positions that lose entries: [64, 96, 112]
```

**Expected:** `aof merge` skips the damaged entry and extracts everything after it, as it does for other damage.

**Controls:**

```
[ 11.2s] single   control, same file minus the 112 torn bytes: exit code 0, ops 1..734, 0 missing
[ 25.1s] single   recovered, control: 6 accounts, sum of debits 1006663768, account 1 debits 1000000
[ 14.3s] bitflip  all other bytes:  entries lost for 0 of 268 flips, exit codes [0]
```

For a quick manual check, run `aof merge` on `.specular-output/confirmation/CR-D-29/sample-116KiB.aof`, a file written by the server. It extracts 225 of 248 ops.

### Suggested fix

In `merge`, handle `AOFShortRead` like the other damage: replace `break` with `try aof.skip(allocator, 1); continue;`. At a real end of file, `skip` finds no further entry and the loop ends normally.

**Tested:** with this change alone, nothing was lost in the single-replica file, the two-AOF cluster merge, all 33 volume sizes and all 32 bit flips.

**Optional second change:** in `next`, check the magic number and header checksum before using `size`, so that all subcommands report the real error. I tested it together with the first change:
- It gives identical output on 34 of those AOFs.
- An added unit test fails on the current code and passes with the patch.
- The five existing AOF tests still pass.

Patches: `fix-1-merge.patch` and `fix-2-merge-next-and-test.patch` in `.specular-output/confirmation/CR-D-29/`.

**Reproduction test** · [aof_merge_drops_tail.py](<repro/test_bugCR-D-29_aof_merge_drops_tail.py>)

## Bug 28: `aof recover` aborts on a log with clients of two releases, and a second run hangs or leaves a cluster that cannot start

**Prior report** · Partly reported

**Already known** · a source comment says that upgraded clusters need a separate `aof recover` run for each release

**New here** · the tool cannot do that and aborts, a run per release leaves a cluster that panics at start, and a second run with the same release hangs

**Likelihood** · Medium · Needs the experimental append-only log, a client upgrade while it is being written, and a later rebuild from it; no fault or special timing is involved.

**Limits** · Both releases were builds of the same source with different version numbers

**Location**: src/aof.zig:427, src/aof.zig:364, src/vsr/client.zig:301

### Impact

An operator cannot rebuild a cluster from its append-only file (AOF) with one run if the log has requests from clients of two releases. Any cluster whose clients were upgraded while the log was being written has such a log.

- **Two releases in the log:** the tool aborts on an assertion at the first request from another release. The recovered cluster had 30 of 310 in debits with one tool release, and nothing with the other.
- **One run per release, as the source comment says:** both runs can exit with code 0 and replay every entry, yet the cluster then panics at every start. With three replicas, all three panic.
- **Same release again**, for example after an interrupted run: the tool waits forever and prints no error. Restarting the replica does not help.

The original log is not damaged, so the operator can format a new cluster and try again. With a two-release log, that ends the same way.

The panic only occurs while no checkpoint covers the second registration. With 1500 requests after it, the cluster started normally.

The AOF needs `--experimental`. Clusters that do not use it are not affected.

### Trigger scenario

1. A cluster runs with `--experimental --aof-file=...`. Its applications move from client 0.18.2 to 0.18.3 gradually, which `docs/operating/upgrading.md:13` allows.
2. The operator formats a new cluster, starts it with `--aof-recovery`, and runs `aof recover` built for 0.18.2. It aborts at the first 0.18.3 request.
3. The operator then does one of these:
   - Runs the 0.18.3 tool on the same cluster and restarts without `--aof-recovery`. The replica panics.
   - Runs the 0.18.2 tool again. It hangs.

A log with only one release is also affected if the wrong tool release is tried first. The right tool then exits with code 0, and the cluster still panics at start.

### Root cause

**Abort.** The tool replays every entry in the file (`src/aof.zig:402`) and copies the release of the client that wrote it (`src/aof.zig:427`). The client library asserts that a request carries its own release (`src/vsr/client.zig:378`). The tool has no option to select entries by release.

**Hang.** The tool's client id is its release number (`src/aof.zig:364`), so a second run registers an id that already has a session.
- The primary sees request number 0, which is older than the session's last request, and drops it with only a debug message (`src/vsr/replica.zig:6610`).
- The tool loops until it gets a reply (`src/aof.zig:379`).

**Panic.** Every registration carries the fixed timestamp 1 (`src/vsr/client.zig:301`). In recovery mode the primary uses it as is (`src/vsr/replica.zig:7451`), and the check for increasing timestamps is switched off (`src/vsr/replica.zig:5453`). A second registration therefore puts timestamp 1 after newer operations. At the next start, one of two assertions fails:
- `src/vsr.zig:1463`, in every mode, if the registration is among the last few operations.
- `src/vsr/replica.zig:5453`, if it is older but not yet covered by a checkpoint. The replica then starts only with `--aof-recovery`, which refuses normal clients.

### Reproduction

The test uses real `tigerbeetle` and `aof` binaries through their command lines, with a new cluster for each case. All binaries come from the reviewed source, and only the release number differs. The server and tool code are unmodified, except in the control for the suggested fix.

| Method | Reproduced |
|---|---|
| Public API | 9/9 |
| Public API | 3/3 |
| Public API | 8/8 |
| Public API | 7/8 |
| Public API | 1/1 |

The rows are, in order: the final full run, three cases on a disk with direct I/O, two earlier full runs, and a run that built its own binaries. In the 7/8 run, the eighth replica also panicked at both restarts. The script stopped it before its stack trace was complete, so it did not count.

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro
python3 test_bugCR-D-30_aof_recover_two_releases.py --bin /mnt/run/tmp/crd30/bin --work /dev/shm/crd30-run4
```

`--work` must not exist yet. If the binaries are missing, add `--source <checkout> --zig <zig 0.16.0>` and the script builds them.

| Case | Observed |
|---|---|
| Both releases in the log, tool 0.18.2 | aborts, 30 of 310 recovered |
| Same log, tool 0.18.3 | aborts at the first request, nothing recovered |
| Both tools in turn on the whole log | both abort, replica panics at every start |
| Log cut per release, 2 requests in the second run | both exit 0, replica panics at every start |
| Same, 3 replicas | both exit 0, all three panic at every start |
| Same, about 100 entries in the second run | both exit 0, panics without `--aof-recovery` |
| One release in the log, wrong tool first, then the right one | abort, then exit 0, replica panics at every start |
| Run stopped halfway, replica restarted, same run again | hangs |
| Log in three parts: 0.18.2, 0.18.3, 0.18.2 | third run hangs |

Key output:

```
[ok] defect: two releases in the log, tool of release 0.18.2
    aof recover exit code -6 (SIGABRT = -6)
    thread 2795606 panic: reached unreachable code
    src/vsr/client.zig:378:19: 0x11ae560 in raw_request (aof)
    src/aof.zig:431:44: 0x118391e in replay (aof)
    src/aof.zig:1165:30: 0x1188f1a in main (aof)
    debits in the recovered cluster: 30, in the source cluster: 310

[ok] defect: one run per release, each on its own part (2 entries in the second run)
    run 1 (0.18.2) exit code 0, run 2 (0.18.3) exit code 0, replicas after the runs: ['serving']
    hash of all replayed entries: source 229300217279306581710274524561712446083, recovered 229300217279306581710274524561712446083
    restart without --aof-recovery: exit codes [-6] (None = serving)
    second restart: [-6], restart with --aof-recovery: [-6]
    debug build on the same data file:
    thread 2795712 panic: reached unreachable code
    src/vsr.zig:1463:27: 0x14b3ff2 in verify (tigerbeetle)

[ok] defect: run stopped halfway, then the same run again
    first run: stopped after 2.5 s with 185 of 402 requests prepared, then the replica was restarted: serving
    second run: still waiting after 60 s, stopped by the test
    all output of the tool: ['2026-12-24 18:06:29.854Z info(message_bus): 4610: on_connect: connected to=0']
    requests the primary ignored: 19, requests it prepared: 0
```

The script leaves two socket buffer warnings out of "all output of the tool".

**Expected:** the tool recovers the whole log, or refuses with a clear message and leaves the cluster usable.

**Controls, all passed:**
- One release, one run, new cluster: exit 0, the cluster starts, 30 of 30 recovered.
- Two releases, tool with the first change below: exit 0, the cluster starts, 310 of 310 recovered.
- 1500 entries in the second run: the cluster starts and answers a client.

### Suggested fix

1. **Replay with the tool's own release:** use `.release = self.client.release` at `src/aof.zig:427`. The replica uses a request's release only for checks and one latency metric, not to execute it. One run then recovers the whole log. Tested. The comment at `src/aof.zig:360` needs an update too.
2. **Refuse old timestamps in recovery mode:** next to `src/vsr/replica.zig:1954`, ignore a request whose timestamp is not newer than the last committed one, and log a warning. Tested: the second run was refused, and the cluster then started with its data intact.
3. **Stop with an error:** the tool should give up if its registration gets no reply, and say that the cluster must be new. Not tested. Change 2 alone still leaves the tool waiting.

Until then, build the tool with change 1 and always recover into a newly formatted cluster.

**Reproduction test** · [aof_recover_two_releases.py](<repro/test_bugCR-D-30_aof_recover_two_releases.py>)

## Bug 29: A running replica aborts when the file at its binary path is 64 MiB or larger, instead of rejecting it

**Likelihood** · Low · Needs an executable of 64 MiB or more on every machine, which takes a deployment mistake or an unusually large build, because official production binaries are about 20 MiB.

**Limits** · A cluster in which only some replicas receive the file was not tested

**Location**: src/multiversion.zig:1093

### Impact

A production replica on Linux aborts when the file at its binary path is replaced by an executable file of 64 MiB or more. It should log the file as invalid and keep running, as it does for smaller files. The replica checks the path every second, so the abort usually follows within one or two seconds.

Observed:
- **Single replica:** its clients are no longer served.
- **Three-replica cluster:** when every machine got the file, all three replicas aborted and the cluster stopped serving.
- **Recovery:** the process does not come back by itself. A restart from the same path works only if the new file is itself a TigerBeetle binary that supports the data file.
- **Data:** nothing was lost. With the good binary back in place, the replica restarted and still had the account created earlier.

This takes a deployment mistake or an unusually large build:
- **Production builds:** current official ones are at most 20.25 MiB, so a normal upgrade does not trigger it.
- **Debug builds:** the official 0.18.2 debug build is 60.16 MiB, just under the limit. Those of 22 releases from 0.16.8 to 0.16.32 were 105 to 126 MiB. Replacing the official 0.16.31 production binary with the official 0.16.32 debug build aborted the replica in 3 of 3 trials.

### Trigger scenario

1. Run a production build on Linux, without `--development`, `--aof-recovery` or `--addresses=0`.
2. Create an account with a client.
3. `mv` an executable file of 64 MiB or more over the path of the running binary. This is the upgrade step in `docs/operating/upgrading.md`.
4. At its next check the replica reads 64 MiB and aborts with `panic: reached unreachable code`.

The same happens at startup if the binary itself is that large. For debug builds the limit is 128 MiB.

### Root cause

The replica reads the file into a buffer of fixed size (`src/multiversion.zig:725-742`, `src/constants.zig:93-101`).

```zig
// binary_read_callback, src/multiversion.zig:1130-1143 (shortened)
assert(self.source_offset.? <= self.source_buffer.len);
// This could be a truncated file, but it'll get rejected when we verify the checksum.
maybe(self.source_offset.? == self.source_buffer.len);
if (bytes_read == 0) { ... self.target_update(source_buffer) ... } else { self.binary_read(); }

// binary_read, src/multiversion.zig:1093
assert(self.source_offset.? < self.source_buffer.len);
```

The loop notices the end of the file only when a read returns 0 bytes. A file that fills the buffer needs one more read for that, but `binary_read` asserts that there is still room.

The abort therefore comes before `target_update` can reject the file, whatever it contains. The error handling that keeps a replica running after an invalid file (`handle_error`, and `src/tigerbeetle/main.zig:407-411` at startup) is never reached.

The build check also allows a binary of exactly the buffer size (`<=`, `src/build_multiversion.zig:104-108`), which the reader cannot read.

The assertion first shipped in 0.16.8. The file is unchanged in 0.18.2 and in upstream `main` on 2026-12-24.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 10/10 |
| Public API | 9/9 |
| Public API | 3/3 |
| Public API | 1/1 |

The rows are, in order:
1. **Production build of the target revision:** 6 swaps under a running replica, 1 in a three-replica cluster, 3 at startup.
2. **Official 0.18.2 production release:** 3 files at the limit, 3 one byte over, 3 with the official 126 MiB debug build of 0.16.32.
3. **Official 0.16.31 production release**, replaced by the official 0.16.32 debug build.
4. **Debug build of the target revision**, at its 128 MiB limit.

The test uses only `format`, `start`, `repl` and `mv`, with no source change. It takes about a minute:

```
timeout -k 10s 150s python3 -u /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-31_oversized_binary_aborts_replica.py --tigerbeetle /mnt/run/tmp/crd31/out/install/bin/tigerbeetle --work /tmp/crd31-w/target < /dev/null
```

Output for the target revision:

```
case                  file bytes  aborted  rejected, still serving  trial 1
(control of swaps)      67108863      0/7                      7/7  alive
cluster3-over-limit     67108865      1/1                      0/1  killed by SIGABRT/killed by SIGABRT/killed by SIGABRT after 0.8 s; restart fails (Exec format error)
swap-at-limit           67108864      3/3                      0/3  killed by SIGABRT after 0.8 s; restart fails (Exec format error)
swap-over-limit         67108865      3/3                      0/3  killed by SIGABRT after 0.9 s; restart fails (Exec format error)
startup-under-limit     67108863      0/2                      2/2  alive
startup-at-limit        67108864      3/3                      0/3  killed by SIGABRT after 2.6 s

--- swap-at-limit, trial 1, log of replica 0
2026-12-24 18:39:45.010Z info(multiversioning): binary change detected: $WORK/run/swap-at-limit/host0/tigerbeetle
2026-12-24 18:39:45.055Z error(multiversioning): target_update: binary does not contain valid multiversion data: error.InvalidElfMagic
2026-12-24 18:39:47.050Z info(multiversioning): binary change detected: $WORK/run/swap-at-limit/host0/tigerbeetle
thread 3131055 panic: reached unreachable code
```

- **Expected:** the second change is rejected with the same `error(multiversioning)` line as the first, and the replica keeps serving.
- **Control:** in every swap trial the same process first got a file one byte smaller. It rejected that file and kept serving in 20 of 20 trials across the four batches. The startup control passed 2 of 2.

Trace of the check while running, from the debug build:

```
0x1b4b9f9 in multiversion.MultiversionOS.binary_read (/mnt/run/tmp/crd31/src/src/multiversion.zig:1093)
0x1b515c7 in multiversion.MultiversionOS.binary_read_callback (/mnt/run/tmp/crd31/src/src/multiversion.zig:1143)
0x140d312 in main.command_start (/mnt/run/tmp/crd31/src/src/tigerbeetle/main.zig:593)
```

### Suggested fix

Allow the last, empty read when the buffer is full. Change `<` to `<=` in both assertions, `src/multiversion.zig:1093` and `:1114`:

```zig
assert(self.source_offset.? <= self.source_buffer.len);
```

**Tested on Linux:** all 9 files at or over the limit were rejected and the replicas kept serving, including the cluster and the 126 MiB debug build. The five multiversion unit tests pass, but none of them reads a file. I did not test a valid binary of exactly 64 MiB.

**Optional, not tested:** report a separate error for a file that is too large. With the two-line fix, the genuine 126 MiB debug build is logged as `error.InvalidELF`, which is misleading.

**Reproduction test** · [oversized_binary_aborts_replica.py](<repro/test_bugCR-D-31_oversized_binary_aborts_replica.py>)

## Bug 30: After a client is evicted, queued requests never complete and the next request aborts the application

**Likelihood** · Medium · Needs the client to sit idle while 64 newer sessions register, then several requests at once through the same client; default limits and no fault suffice.

**Limits** · Only the C and Python clients were run

**Location**: src/clients/c/tb_client/context.zig:786

### Impact

When the server evicts a client that has requests queued behind the one in flight, only the request in flight fails with `CLIENT_EVICTED`. The queued requests never get a completion callback, so their callers wait forever. The next request through the same client then kills the whole application with SIGABRT. The cause is a failed assertion inside the library, so the application gets no error code or exception to handle.

I observed both effects in a C application and in the official Python client, against a real server. The Go, Java, .NET, Node and Rust clients wrap the same library, but I did not run them.

The client does not recover by itself. Closing it releases the queued requests as `CLIENT_CLOSED`, and after the abort only a restart helps. According to the code, the queued requests were never sent, so none of them executed.

The faulty code is in 0.18.0, 0.18.1, 0.18.2 and the tested revision `aea893f02`, which was the head of `main` on 2026-12-24. 0.17.9 does not have it.

### Trigger scenario

One replica with the default limit of 64 client sessions is enough, and no fault is needed. The application shares one client between threads or tasks, as the documentation recommends (`docs/coding/requests.md:81`).

1. The application opens a client and makes a request, which registers its session.
2. While the application is idle, 64 newer sessions are registered. Sessions of closed clients count, so short-lived clients are enough. The server drops the application's session as the least recently active one.
3. Before the client's next ping (sent every 30 s), the application issues two or more requests at once. The library sends the first and queues the others.
4. The server answers the first request with an eviction. That request fails with `CLIENT_EVICTED`, and the queued ones hang.
5. The application issues another request and is aborted. If a request is being handed over just as the eviction arrives, the abort already happens in step 4.

The bug does not occur if at most one request is outstanding, or if the ping reports the eviction while the client is idle.

### Root cause

All lines are in `src/clients/c/tb_client/context.zig` unless another file is named.

- **Hang:** `client_eviction_callback` cancels the request in flight (`:786`) and then handles newly submitted batches (`:787`), but it never touches the `pending` queue. Only two places empty that queue:
  - `client_result_callback` (`:813`) needs a reply, which an evicted client never gets.
  - `io_thread` (`:470`) gets there only after the client is closed.
- **Abort:** the cancellation sets `request_inflight` to null. The next batch therefore takes the "nothing in flight" path in `batch_enqueue` (`:576`) and fails `assert(self.pending.empty())` (`:577`). Release builds use `ReleaseSafe` (`build.zig:89`), which keeps this assertion active.
- **Why the existing protection fails:** `batch_send` (`:638`) cancels a batch if the client was evicted, but nothing calls it for batches that are already queued.

Commit `7fc2b414c` introduced the bug. Before it, the eviction callback stopped the I/O thread, which completed the queued batches as it exited. The commit keeps the thread running and moved only the cancellation of the request in flight into the callback.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 20/20 |
| Public API | 10/10 |
| Public API | 5/5 |
| Public API | 5/5 |
| Public API | 5/5 |
| Public API | 10/10 |
| Public API | 1/1 |
| Public API | 20/20 |
| Public API | 10/10 |
| Public API | 20/20 |
| Public API | 20/20 |
| Public API | 5/5 |
| Public API | 5/5 |
| Public API | 0/10 |
| Public API | 0/10 |
| Public API | 0/5 |

A trial counts if queued requests got no callback, the application aborted, or both. The scenarios are:

- **`burst`**: an idle client loses its session to 64 newer ones, submits 8 requests back to back, waits 3 s, then submits one more.
- **`service`**: an application with one client starts a job every 4 s that needs 8 requests at once, while 20 threads open and close short-lived clients. Nothing coordinates the two.
- **`python`**: the same as `burst`, with the official asyncio client.
- **`close`**: the same as `burst`, but it waits 95 s and then closes the client.

Table rows, top to bottom:

- **1–3:** main run on the release build: `burst`, `service`, `python`.
- **4–5:** debug build: `burst`, `service`.
- **6:** `burst` with the data file on disk.
- **7:** `close`.
- **8–9:** commit `7fc2b414c`: `burst`, `service`.
- **10–13:** earlier versions of the test: `burst` on disk, in memory and in debug, then `python`.
- **14–16:** earlier versions of `service` on disk, in memory and in debug. The application was never evicted in these, so they say nothing about the bug.

**Test:** `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-32_evicted_client.py`. It compiles the C application next to it (`test_bugCR-D-32_evicted_client.c`) and starts a real server.

**Commands:** build the checkout under test, then run the test (about 20 s; exit status 1 means the bug was seen):

```
./zig/zig build install clients:c clients:python -Drelease
```
```
PYTHONPATH=/mnt/run/tmp/crd32/pydeps timeout -k 10s 2m python3 /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-32_evicted_client.py --tree /mnt/run/tmp/crd32/head --work /mnt/run/tmp/crd32/run/final/head < /dev/null
```

`pydeps` only provides `typing_extensions`, which the Python client needs before Python 3.11.

**Changes to the system under test:** the client and server sources are unmodified. In `build.zig` I only reduced the platform list to `x86_64-linux-gnu.2.27` to shorten the build. Rows 6, 10 and 14 used production server settings. The others kept the data file in memory, which requires `--development`, and I restored the production limit of 32 client connections there.

**Output of `burst`, release build:**
```
request 1: CLIENT_EVICTED
request 2: NO CALLBACK
request 3: NO CALLBACK
request 4: NO CALLBACK
request 5: NO CALLBACK
request 6: NO CALLBACK
request 7: NO CALLBACK
request 8: NO CALLBACK
without a callback after 3.0 s: 7 of 8 (library thread woke up 298 times)
submitting the next request
thread 2825324 panic: reached unreachable code
```

**Summary of the same run** (`one` is a control):
```
--- summary
burst     20/20  requests hung, then the application aborted
one       20/20  every request completed
service   10/10  application aborted
python     5/5   requests hung, then the application aborted
RESULT: BUG: queued requests hang and/or the application aborts
```

**Location of the abort, debug build:**
```
/mnt/run/tmp/crd32/headdbg/src/clients/c/tb_client/context.zig:577:23: 0x5636723c74b9 in batch_enqueue (tb_client)
                assert(self.pending.empty());
```

**Output of `close`:**
```
without a callback after 95.0 s: 7 of 8 (library thread woke up 9429 times)
closing the client
completed as CLIENT_CLOSED only by tb_client_deinit: 7
```

- **Observed:** 7 of 8 requests never complete, and the next request kills the process.
- **Expected:** the callback runs for every submitted request (`src/clients/c/tb_client.h:310`), here with `CLIENT_EVICTED`, and later requests fail the same way.

**Controls:** none showed the bug, although the server logged an eviction for every application.

- **One request instead of eight (`one`):** completed in 20/20 trials, as did the request after it. On disk the result was 10/10.
- **Parent of the regressing commit, `eea587c51`:** all requests completed in `burst` 20/20 and `service` 10/10.
- **With the fix below:** all requests completed in `burst` 20/20, `service` 10/10 and `python` 5/5.

### Suggested fix

Complete the queued batches in the eviction callback as well:

```diff
             self.cancel_request_inflight();
+            while (self.pending.pop()) |batch| {
+                batch.assert_phase(.pending);
+                self.batch_cancel(batch);
+            }
             signal_notify_callback(&self.signal);
```

I tested this in a private copy. The queued requests and the next one all complete with `CLIENT_EVICTED`, and a new client works afterwards. The 13 unit tests selected by the filter `tb_client` pass; I did not run the rest of the test suite.

The existing eviction tests miss the bug because they send one request at a time (`src/clients/rust/tests/tests.rs:1294-1300`, `src/clients/java/src/test/java/com/tigerbeetle/IntegrationTest.java:935-938`). They should also send several at once.

**Workaround:** after the first `CLIENT_EVICTED`, stop submitting and close the client from an application thread. This releases the queued requests, but any request submitted before the close still aborts the application.

**Reproduction test** · [evicted_client.py](<repro/test_bugCR-D-32_evicted_client.py>)

## Bug 31: tb_client_deinit hangs forever when a client is closed while its IO thread is picking up a request

**Likelihood** · Medium · Needs a narrow race: the client must be closed within tens of microseconds of a submit that is still unanswered; no fault or special configuration is required.

**Limits** · The Python client hung only when a debugger paused one thread; clients besides C, Java and Python were not run

**Location**: src/clients/c/tb_client/signal.zig:132

### Impact

`tb_client_deinit()` never returns. The calling thread stays blocked, the outstanding request never completes, and only killing the process ends the hang. The header promises that such a request completes with `TB_BATCH_CLIENT_CLOSED` (`src/clients/c/tb_client.h:360`).

The language clients close through the same code:

- **Java:** `Client.close()` hung in normal use, with no timing control.
- **Python:** `await client.close()` hung with controlled timing only. It froze the whole event loop, and `asyncio.wait_for(..., timeout=1)` could not interrupt it.
- **Go, Node, .NET, Rust and Ruby:** they make the same call. I only read this code. In Node the call runs on the JavaScript main thread.

**Who is affected:** programs that close a client right after a submit without waiting for the reply, or while other threads are submitting. No server, fault or special configuration is needed. From reading the code, programs that receive all replies before closing should not be affected.

**How often:** in the documented run, which closes 0–40 µs after the submit, 10 of 12,629 closes hung.

**Versions:** tested on x86_64 Linux with release 0.18.2 and commit `aea893f02`, the head of `main` on 2026-12-24. According to the git history, the defect has existed since 0.16.26. Older releases and other platforms were not tested.

### Trigger scenario

A client is open. One thread submits a request, and the same or another thread closes the client about 10–20 µs later, just as the IO thread wakes up.

| Step | IO thread, `on_event()` | Closing thread, `stop()` | `event_state` | `listening` |
|---|---|---|---|---|
| 1 | Reads `listening` = true | | notified | true |
| 2 | | Clears `listening` | notified | false |
| 3 | | Sees `notified`, so sends no new notification | notified | false |
| 4 | Consumes the notification using the old value | | running | false |
| 5 | Waits for the next notification, which never comes | Waits for the IO thread to exit | waiting | false |

### Root cause

`on_event()` reads `listening` (`signal.zig:132`) before it consumes the notification with a compare-and-swap (`signal.zig:133-138`). If `stop()` runs between these two steps:

1. It clears the flag (`signal.zig:55`), but its `notify()` returns early because the state is still `notified` (`signal.zig:100`). That early return assumes the thread consuming the notification will see the cleared flag.
2. The IO thread has already read the old value, so it moves to `running` instead of `shutdown`. `wait()` then goes back to `waiting` without checking `listening` (`signal.zig:121`).
3. The IO thread's loop ends only on `shutdown_completed` (`src/clients/c/tb_client/context.zig:457`), and only `on_event()` can set that.
4. `vtable_deinit_fn` joins the IO thread without a timeout (`context.zig:945-946`).

Nothing sends another notification. `ClientInterface.deinit` has already cleared the context (`context.zig:145`), so later submits return `Closed`. The IO thread's 10 ms tick only checks the status.

Before commit `8fa614b98` (#2689), the loop read `listening` directly, so a lost notification could delay the shutdown by at most one tick.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 0/4208 |
| Public API | 0/36 |
| Public API | 0/559 |
| Public API | 1/1158 |
| Public API | 0/37660 |
| Public API | 0/1369 |
| Public API | 1/1387 |
| Public API | 1/1416 |
| Public API | 0/67 |
| Public API | 0/758 |
| Public API | 0/8488 |
| Public API | 7/30847 |
| Public API | 0/22316 |
| Public API | 0/19171 |
| Public API | 2/3395 |
| Public API | 4/3177 |
| Public API | 3/3247 |
| Public API | 2/4443 |
| Public API | 2/4552 |
| Public API | 1/4158 |
| Public API | 2/3953 |
| Public API | 8/12877 |
| Public API | 7/13619 |
| Public API | 10/12629 |
| Public API | 4/13865 |
| Public API | 0/71 |
| Public API | 0/280 |
| Public API | 0/1049 |
| Public API | 0/8987 |
| Public API | 0/8957 |
| Public API | 2/8674 |
| Public API | 4/8820 |
| Controlled timing | 1/1 |
| Controlled timing | 20/20 |
| Controlled timing | 20/20 |
| Controlled timing | 2/2 |
| Controlled timing | 2/2 |
| Controlled timing | 20/20 |
| Controlled timing | 20/20 |
| Controlled timing | 2/2 |
| Controlled timing | 20/20 |
| Controlled timing | 20/20 |
| Controlled timing | 20/20 |
| Controlled timing | 20/20 |
| Controlled timing | 20/20 |

`logs/measured-batches.txt` describes every row in this order. Totals by client:

| Client | Public API | Controlled timing |
|---|---|---|
| C program, library from the published 0.18.2 package | 44/128,409 | 83/83 |
| C program, library built from `aea893f02` | 11/30,971 | 42/42 |
| Java 0.18.2, request 1 ms after opening | 6/17,494 | not run |
| Java 0.18.2, request right after opening | 0/19,344 | not run |
| Python 0.18.2 | 0/49,975 | 62/62 |

No TigerBeetle source was modified in any of these runs. For controlled timing, gdb pauses the IO thread at one instruction, lets the closing thread run up to `pthread_join`, then detaches. It changes no memory, registers or code.

**C and Python clients.** This takes about a minute and needs gcc and gdb. The package came from `pip install --target /mnt/run/tmp/crd33/site tigerbeetle==0.18.2 typing_extensions`.

```
timeout -k 10s 110s python3 /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-33_close_hang.py \
  --library /mnt/run/tmp/crd33/site/tigerbeetle/lib/x86_64-linux-gnu.2.27/libtb_client.so \
  --include /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/shared-worktree/src/clients/c \
  --python-site /mnt/run/tmp/crd33/site < /dev/null
```

Decisive output, public API:

```
[public API] 48 processes, 30 s, one thread submits, then closes
    closes: 12619 returned (slowest 130.8 ms), 10 hung, 12629 total
    after 20 more seconds: 0 of these 10 closes returned, 10 still hung
      process 4174130: closed 9.5 us after submitting began; inside tb_client_deinit() for 53 s; batches submitted 1, completed 0; IO thread woke up 2016 times in the last 20 s
```

Decisive output, controlled timing:

```
[controlled timing] C program, IO thread paused between the two steps: 20/20 closes hung
    IO thread paused at: lock cmpxchg %dl,0x64(%rsi) | event_state=notified listening=true
    closing thread ran tb_client_deinit() up to: pthread_join | event_state=notified listening=false
    both threads released, debugger detached
    tb_client_deinit(): NEVER RETURNED; batch: callback never called
[controlled timing] Python client, IO thread paused between the two steps: 20/20 closes hung
    Timeout (0:00:10)!
      File "/mnt/run/tmp/crd33/site/tigerbeetle/client.py", line 322 in close
```

**Java client.** The jar is from Maven Central. The `MALLOC_` variables only make reopening clients faster. Two of these ran at the same time:

```
MALLOC_MMAP_THRESHOLD_=1073741824 MALLOC_TRIM_THRESHOLD_=1073741824 timeout -k 5s 110s java -Xmx512m \
  -cp /mnt/run/tmp/crd33/java-jar/tigerbeetle-java-0.18.2.jar \
  /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-33_JavaClient.java 24 50 15 < /dev/null
```

```
closes: 8816 returned, 4 hung, 8820 total
after 15 more seconds: 4 still hung, requests completed: 0
one of them has been inside Client.close() for 34 s:
    at com.tigerbeetle.NativeClient.clientDeinit(Native Method)
    at com.tigerbeetle.NativeClient$CleanableState.close(NativeClient.java:30)
    at com.tigerbeetle.NativeClient.close(NativeClient.java:79)
    at com.tigerbeetle.Client.close(Client.java:341)
```

**Expected behaviour:** the close returns and the request completes. That is what happens when the IO thread is paused just before or just after the two steps instead:

```
    tb_client_deinit(): returned; batch: completed with TB_BATCH_CLIENT_CLOSED
```

**Controls:**
- **Paused before or after the two steps:** 0/20 hung at each point, for both the C and Python clients.
- **With the fix below:** 0/20 at all three pause points, and 0/33,969 through the public API. Those public API runs were done alongside unfixed runs that hung in 11 of 30,971 closes.

### Suggested fix

Consume the notification first, then read `listening`. Each thread writes one atomic and then reads the other, so these operations need `seq_cst`:

```diff
 pub fn stop(self: *Signal) void {
-    const listening = self.listening.swap(false, .release);
+    const listening = self.listening.swap(false, .seq_cst);
 ...
 // compare-and-swap in notify()
-            .release,
-            .acquire,
+            .seq_cst,
+            .seq_cst,
 ...
 // on_event()
-        const listening: bool = self.listening.load(.acquire);
         const state = self.event_state.cmpxchgStrong(
             .notified,
-            if (listening) .running else .shutdown,
-            .release,
+            .running,
+            .seq_cst,
             .acquire,
         ) orelse {
+            const listening: bool = self.listening.load(.seq_cst);
             if (listening) {
                 (self.on_signal_fn)(self);
                 self.wait();
+            } else {
+                self.event_state.store(.shutdown, .release);
             }
             return;
         };
```

**Tested on x86_64 Linux:** besides the controls above, the `signal` unit test, the existing signal fuzzer and `zig fmt --check` pass. The full test suite was not run. The memory ordering on ARM rests on reasoning, not on a test.

**Regression test:** the existing fuzzer can't catch this, because its threads keep calling `notify()` after `stop()` (`src/clients/c/tb_client/signal_fuzz.zig:74-88`). Adding a `return` after `stop()` there makes it effective. At 30,000 iterations, 4 of 9 runs on unfixed code never finished, and all 8 runs with the fix did.

**Workaround until fixed:** wait for all outstanding requests before closing, and don't submit from other threads during the close.

**Reproduction test** · [JavaClient.java](<repro/test_bugCR-D-33_JavaClient.java>)

## Bug 32: `tb_client_init` aborts the host application when its IO thread cannot start, instead of returning `TB_INIT_SYSTEM_RESOURCES`

**Prior report** · [#3913](<https://github.com/tigerbeetle/tigerbeetle/issues/3913>) · Partly reported

**Already known** · `tb_client_init` aborts instead of returning `TB_INIT_SYSTEM_RESOURCES` when io_uring setup fails, closed as fixed in 0.18.0 by moving Linux clients to epoll

**New here** · the same abort when the IO thread cannot start, which comes from different code, still happens in 0.18.2, and is not touched by open PR #3914

**Likelihood** · Medium · Needs the application to be at its thread or process limit when it creates a client; no other fault or timing is involved.

**Limits** · Run only on 64-bit Linux with the C and Python clients

**Location**: src/clients/c/tb_client/context.zig:389

### Impact

An application that creates a TigerBeetle client while it is at its thread limit is killed by SIGABRT. It should get `TB_INIT_SYSTEM_RESOURCES`, which it could log, retry or degrade on.

- **What is lost:** the whole host process, including work unrelated to TigerBeetle. The abort cannot be caught as a Python exception, and nothing recovers short of a restart.
- **Who is affected:** I saw it in a C application and in the published Python client 0.18.2. The Go, Node and Java clients also have handling for this status, and by code reading it can never run for this failure.
- **Since when:** this is a regression. Published 0.16.21 returns the error correctly; 0.16.23 (January 2025) and the later releases I tried abort.

I tested on Linux x86_64 only. macOS and Windows share this cleanup code but were not tested.

### Trigger scenario

1. The application is at a thread limit: a container pids limit, `ulimit -u`, or a system-wide limit.
2. It calls `tb_client_init`, directly or through a language client.
3. `pthread_create` returns `EAGAIN` for the client's IO thread.
4. The process aborts inside `tb_client_init`.

No cluster needs to be running, and timing does not matter.

### Root cause

The failure is handled, but the cleanup crashes before the error can be returned.

- `context.zig:388` initializes the signal, which starts listening immediately (`signal.zig:40`).
- `context.zig:389` registers `errdefer context.signal.deinit()`.
- `context.zig:395-412` spawns the thread and correctly maps the failure to `error.SystemResources`.
- Returning that error runs the `errdefer`. `Signal.deinit` asserts that shutdown has completed (`signal.zig:45`), but nothing has called `stop()` or run the IO loop, so the assertion fails.

The `errdefer` was correct when written, because `deinit` then only closed sockets. Commit 66371b5fd (PR #2611) rewrote the signal and added the assertion without updating this path. Client libraries ship as `ReleaseSafe`, so the assertion is active for users.

### Reproduction

The shortest version needs no build. Run it as a non-root user, because root is exempt from `ulimit -u`. On Python older than 3.11, also install `typing_extensions`.

```
pip install tigerbeetle==0.18.2
bash -c 'ulimit -u 1; exec python3 -c "import tigerbeetle as tb; tb.ClientSync(cluster_id=0, replica_addresses=\"3000\")"'
```

```
(tb_client_context): 174401363318300990728344781163243259017: failed to spawn thread: SystemResources
thread 2898371 panic: reached unreachable code
exit=134
```

Expected: `InitError(SYSTEM_RESOURCES)`, which is what 0.16.21 raises.

| Method | Reproduced |
|---|---|
| Public API | 20/20 |
| Public API | 20/20 |
| Public API | 20/20 |

The rows are, in order:
1. A C application under a pids cgroup limit of 8, the mechanism behind `docker run --pids-limit`.
2. The same application under `ulimit -u 1`.
3. The published 0.18.2 Python client under `ulimit -u 1`.

The two C rows use an unmodified `-Drelease` build of commit `aea893f02`.

**Test files:** `repro/test_bugCR-D-34_thread_limit_aborts_client_init.c` is the application, and the `.sh` file with the same name runs the counted batches. The exact command, run from `.specular-output` with `D=/mnt/run/tmp/crd34`:

```
bash repro/test_bugCR-D-34_thread_limit_aborts_client_init.sh confirmation/CR-D-34/logs $D/clean-rel/src/clients/c $D/clean-rel/src/clients/c/lib/x86_64-linux-gnu.2.27/libtb_client.a $(find $D/fix-rel/.zig-cache/o -name libtb_client.a) $D/venv/bin/python
```

C application under the pids limit:

```
app: 7 workers running, the next one was refused (EAGAIN); carrying on
app: calling tb_client_init, expecting status 5
error(tb_client_context): 245733241538016970981900692807718507468: failed to spawn thread: SystemResources
thread 2839121 panic: reached unreachable code
exit=134
```

A debug build shows that this is the path described above:

```
signal.zig:45:15: in deinit      assert(self.status() == .shutdown_completed);
context.zig:389:43: in init      errdefer context.signal.deinit();
tb_client_exports.zig:110:20: in init
```

(Paths and addresses are shortened here; the full trace is in `logs/debug-stack-trace.log`.)

**Controls**, 20 runs each:

| Control | Result |
|---|---|
| No limit, C application | 20 returned success |
| No limit, Python 0.18.2 | 20 ran normally |
| Out of file descriptors (`ulimit -n 5`) | 20 returned status 5, as documented |

The last control fails one step earlier in the same function, at the signal's `eventfd`, and is reported properly.

### Suggested fix

Stop the signal and let its shutdown complete before calling `deinit`:

```diff
-            errdefer context.signal.deinit();
+            errdefer {
+                // `Signal.deinit()` requires the listener to have completed. The IO thread isn't
+                // running, so process the shutdown notification here.
+                context.signal.stop();
+                while (context.signal.status() != .shutdown_completed) {
+                    context.io.run_for_ns(constants.tick_ms * std.time.ns_per_ms) catch |err| {
+                        log.err("{}: IO.run() failed: {s}", .{
+                            context.client_id,
+                            @errorName(err),
+                        });
+                        @panic("IO.run() failed");
+                    };
+                }
+                context.signal.deinit();
+            }
```

I tested this on Linux x86_64:
- **Release build:** all 40 runs at the limit returned status 5. In the 20 pids-limit runs, a retry succeeded once the application's own threads had stopped.
- **Debug build:** one run under each limit behaved the same way.
- **Cleanup:** a system call trace shows the failed init closing all three descriptors it opened.
- **Unit tests:** the 6 upstream tests matching `signal`, `Locker` and `u128 consistency` pass.

A regression test that makes thread creation fail would be worth adding, since no existing test does.

**Reproduction test** · [thread_limit_aborts_client_init.sh](<repro/test_bugCR-D-34_thread_limit_aborts_client_init.sh>)

## Bug 33: The client aborts its host process when it cannot create a socket, for example when the application is out of file descriptors

**Likelihood** · Medium · Needs the application to run out of file descriptors while the client has to connect or reconnect, for example because a replica is down or restarting.

**Limits** · Only the C client on Linux was run; other clients and socket errors were inferred from the code

**Location**: src/message_bus.zig:342

### Impact

The whole application that embeds the TigerBeetle client dies with SIGABRT, including work unrelated to TigerBeetle. The abort happens on the client's own thread, so the application cannot catch it and has to be restarted.

**Observed** with the C client on Linux x86_64, in three situations where the process was at its descriptor limit:
- The only replica restarts and the client has to reconnect.
- One of three replicas is down. The cluster is still available and answering requests, but the client keeps retrying the missing replica.
- The application creates a client. `tb_client_init` returns `TB_INIT_SUCCESS`, then the process aborts.

**Not tested, inferred from the code:**
- The other language clients use the same library.
- Other `socket()` errors, such as ENFILE, ENOBUFS and ENOMEM, take the same path.
- Replicas run the same assertion. They hit it in the project's simulated IO, but I did not try it on a real replica.

All 60 numbered releases from 0.16.32 to 0.18.2 contain the assertion. I tested commit aea893f02 (0.18.2-2).

### Trigger scenario

1. A service embeds the client and runs with `ulimit -n 1024`. Its own inbound connections use up the descriptors. Requests to TigerBeetle still succeed, because that connection is already open.
2. The replica restarts. The client closes its socket, which frees one descriptor.
3. The service's listener, which has a backlog, takes that descriptor.
4. At its next tick, at most about 10 ms later, the client calls `socket()`, gets EMFILE and aborts.

If nothing else takes the freed descriptor in step 3, the reconnect should succeed. A first connect has no such window.

### Root cause

Two pieces of code disagree about whether a socket can fail to open:

- **Failure is tolerated:** `connect_connection` logs the error and returns before `connections_used += 1` (`src/message_bus.zig:515-524`). Its comment says "Failure is silent and returns the connection to an unused state". Its caller `connect` accepts that state too (`:438-443`).
- **Failure is then ruled out:** `tick_connect` asserts `connections_used >= replicas.len - replica_next` (`:342`). A client has exactly one connection per replica, so a single failed socket breaks this.

Assertions are active in published clients, which are built in ReleaseSafe. The assertion came in with bbfb444d3, a change described only as a log message cleanup. In 0.16.31 the client simply tried again at the next tick (read from the source, not run).

### Reproduction

The test is `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-35_socket_failure_aborts_client.py`. It runs a real server and a small C service that uses only `tb_client.h`. TigerBeetle's source is unmodified, and nothing is injected.

| Method | Reproduced |
|---|---|
| Public API | 30/30 |
| Public API | 30/30 |
| Public API | 30/30 |

Each batch is 10 trials of each of the three situations. The output below is from the last batch.

```
# in a checkout of aea893f02
./zig/zig build install clients:c -Drelease
python3 test_bugCR-D-35_socket_failure_aborts_client.py --tree /mnt/run/tmp/crd35/pristine --expect abort --trials 10 --parallel 16 --logs <dir>
```

Replica restart (`reconnect-1.log`):
```
service:  4.690s fd limit reached with 1016 inbound connections
service:  4.767s request 300: ok
warning(message_bus): 212466944221824606448465047685105454976: on_recv: from=.{ .replica = 0 } error.ConnectionResetByPeer
error(message_bus): 212466944221824606448465047685105454976: connect_to_replica: init_tcp error=ProcessFdQuotaExceeded
thread 3161009 panic: reached unreachable code
```
New client (`init-1.log`):
```
service:  0.022s 3 descriptors free: tb_client_init returned 0 (TB_INIT_SUCCESS)
error(message_bus): 7447167645410929051414414503709514717: connect_to_replica: init_tcp error=ProcessFdQuotaExceeded
thread 3161517 panic: reached unreachable code
```
Summary, where the `ctl-` rows are controls:
```
reconnect   10/10 trials as expected: ABORTED (SIGABRT) after socket() failed: ProcessFdQuotaExceeded
one-down    10/10 trials as expected: ABORTED (SIGABRT) after socket() failed: ProcessFdQuotaExceeded
init        10/10 trials as expected: ABORTED (SIGABRT) after socket() failed: ProcessFdQuotaExceeded
ctl-restart 10/10 trials as expected: survived 0 failed socket() calls, requests complete
ctl-load    10/10 trials as expected: survived 0 failed socket() calls, requests complete
ctl-init    10/10 trials as expected: tb_client_init returned the error 5
```

**Expected:** the client logs the error, keeps retrying, and completes its requests once descriptors are free. The corrected client below does exactly that.

**Controls:** a restart without descriptor pressure, and descriptor pressure without a restart, are both harmless. With only 2 descriptors free, `tb_client_init` correctly returns `TB_INIT_SYSTEM_RESOURCES`.

A debugger backtrace from a Debug build confirms the assertion:
```
#8  debug.assert (ok=false) at zig/lib/std/debug.zig:420
#9  message_bus.MessageBusType(io.linux_epoll.IO).tick_connect at src/message_bus.zig:342
#10 message_bus.MessageBusType(io.linux_epoll.IO).tick_client at src/message_bus.zig:327
#11 vsr.client.ClientType(...).tick at src/vsr/client.zig:270
```

### Suggested fix

Count the slots that stayed empty, so the assertion still covers everything else:

```diff
+            // `connect()` leaves the slot empty when a socket cannot be created, for example
+            // because the process is out of file descriptors. The next tick tries again.
+            var replicas_unreserved: u32 = 0;
             for (bus.replicas[replica_next..], replica_next..) |connection, replica| {
-                if (connection == null) bus.connect(@intCast(replica));
+                if (connection == null) {
+                    bus.connect(@intCast(replica));
+                    if (bus.replicas[replica] == null) replicas_unreserved += 1;
+                }
             }
-            assert(bus.connections_used >= bus.replicas.len - replica_next);
+            assert(bus.connections_used + replicas_unreserved >= bus.replicas.len - replica_next);
```

**Tested:** all 60 trials passed. In the three failing situations the client survived between 50 and 679 failed `socket()` calls per trial, then completed its requests.

Two follow-ups to consider:
- **Fuzzer coverage:** the message bus fuzzer injects errors into accept, connect, recv, send, shutdown and close, but never into socket creation. With that added, 129 of 200 seeds abort without the fix and none abort with it.
- **Log volume:** the client now logs an error at every 10 ms tick while sockets keep failing, so a backoff may be useful.

**Reproduction test** · [socket_failure_aborts_client.py](<repro/test_bugCR-D-35_socket_failure_aborts_client.py>)

## Bug 34: A returning replica can stay locked out for up to about 30 s when clients fill every connection slot of another replica

**Prior report** · [#3748](<https://github.com/tigerbeetle/tigerbeetle/pull/3748>) · Partly reported

**Already known** · clients that take every slot can lock out a preceding replica, which that pull request set out to fix

**New here** · the merged fix skips clients that have not pinged yet, so the lockout still happens

**Likelihood** · Medium · Needs at least 34 clients started within seconds of each other, and a replica returning soon afterwards while another one is down.

**Limits** · Run only on the development version; the latest release has identical code but was not run

**Location**: src/message_bus.zig:477

### Impact

When a replica restarts, another replica can leave its connection waiting for up to about 30 s because clients occupy every slot there.

- **If the returning replica is needed for a quorum**, no request completes during that time. In five trials with the third replica down, applications waited 25.6–30.9 s for the first reply after both healthy replicas were up. With 33 clients, one fewer than it takes to fill the slots, they waited 4.8–5.1 s.
- **If the cluster still has a quorum**, it keeps serving requests, but the returned replica cannot rejoin (10.4–10.6 s in two trials). Another failure in that window would cause an outage.

The lockout ends by itself when the clients send their next periodic ping.

The long wait needs clients that started at about the same time, for example after a deployment. With starts spread evenly over 30 s, the lockout lasted 0.9–3.9 s.

The reclaim code is identical in release 0.18.2 and on upstream `main` (`aea893f`). I ran only the latter.

### Trigger scenario

This needs a three-replica cluster with default flags, which gives each replica 35 connection slots, and at least 34 clients. The documented limit is 64 client sessions. I used 40 clients.

1. Replica 2 is down. Replicas 0 and 1 serve requests.
2. Replica 0 stops.
3. The 40 clients start at about the same time and take every free slot of replica 1.
4. Replica 0 starts again about 4 s later. Its TCP connection to replica 1 succeeds but waits in the accept queue.
5. Replica 1 drops no client, so replica 0 is not accepted and there is no quorum.
6. About 30 s after the clients started, their first pings arrive. Replica 1 then drops a few clients and accepts replica 0 within a fraction of a second.

Two variations give the same result:
- **Long-running clients:** once a replica goes missing, each identified client is dropped once and reconnects without a ping.
- **No failure at all:** the clients start before some of the replicas do.

Only lower-numbered replicas can be locked out, because each replica opens the connections to the higher-numbered ones.

### Root cause

When no slot is free and a lower-numbered replica is missing, `tick_accept` calls `reclaim_connection` on every 10 ms tick (`src/message_bus.zig:345-373`). The comment on `reclaim_connection` promises to drop "Any client peer" (`:453-457`). Its switch handles only `.unknown` and `.client`, and `.client_likely` falls into `else => {}` (`:477`), so nothing is dropped.

A connection that has carried a client's request but no client ping is `client_likely` (`src/vsr/message_header.zig:207-214`). Clients stay in that state for up to 30 s:

- **The first ping is lost.** `register()` sends a ping so that replicas can identify the client (`src/vsr/client.zig:326-328`). `tb_client_init` calls it before any connection exists (`src/clients/c/tb_client/context.zig:392`), so the message bus discards the ping (`src/message_bus.zig:902-915`). The next one follows 30 s later (`src/vsr/client.zig:175-179`).
- **Reconnecting clients do not ping.** A client that was dropped comes back as `client_likely`.

Delivering the first ping is not enough. With a client library changed to do that and an unmodified server, the replica was still locked out in 3 of 3 trials.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 13/16 |
| Public API | 14/14 |
| Public API | 10/10 |
| Public API | 6/6 |
| Public API | 3/3 |
| Public API | 2/3 |

A trial counts when the replica is locked out for 5 s or longer. The first row is the final batch: 13 of 13 trials with clients started together, and 0 of 3 with starts spread over 30 s. The other rows are earlier batches with earlier versions of the test; the last one used exactly 34 clients.

The test is `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-36_replica_lockout.py`. It runs the unmodified server and the public C client library, and only decides when processes start and stop. No source was modified.

Command for the final batch:

```
timeout -k 10s 170s python3 -I /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-36_replica_lockout.py \
  --dir /mnt/run/tmp/crd36/run --data /dev/shm/tb-crd36 --label affected-server \
  --server /mnt/run/tmp/crd36/out/pristine/tigerbeetle \
  --lib /mnt/run/tmp/crd36/out/pristine/lib/libtb_client.so \
  returning:delay=4,trials=5 established:delay=2,trials=3 established:delay=2,spread=30,trials=3 \
  rejoin:delay=15,trials=2 bringup:delay=8,trials=3 ping < /dev/null
```

Decisive output (one trial of the scenario above, then the batch result):

```
                             | slots   returning replica:              next    | first   wait after  clients
scenario     N  spread delay | used    TCP conn.  accepted  LOCKOUT    ping    | reply   quorum up   served
returning    40      0     4 | 34/35       5.9      30.4    24.43     30.2   |  36.7      30.7      36/40
    during_lockout: held=34, accept_queue=7

RESULT: replica locked out for 5 s or longer in 13/16 trials (median 22.06 s)
```

Replica logs of that trial, in seconds after the first client started. The first line is from replica 0, the others from replica 1:

```
  +5.926  info(message_bus): 0: on_connect: connected to=1
 +30.191  info(message_bus): 1: recv_update_peer: connection from client=53745413118523474069110221780346752851
 +30.198  info(message_bus): 1: reclaim_connections: no free connection, disconnectingpeer=.{ .client = 53745413118523474069110221780346752851 }
 +30.359  info(message_bus): 1: recv_update_peer: connection from replica=0
```

- **Expected:** replica 1 drops a client within a few ticks and accepts replica 0. That took 0.93 s in the control.
- **Observed:** replica 1 dropped no connection between +5.926 and +30.198, and the lockout lasted 24.3–24.6 s in all five trials of this scenario.

**Control:** the same server with 33 clients locked the replica out in 0 of 5 trials. Two earlier controls gave 0 of 5 and 0 of 3.

### Suggested fix

Let `reclaim_connection` also drop `client_likely` connections, oldest first, after `client` and before the `unknown` fallback:

```zig
.client_likely => {
    // Oldest first: a replica that forwards a request is `client_likely`
    // too, until its next message identifies it.
    if (connection_client_likely_oldest) |oldest| {
        if (connected_at.ns >= oldest.state.connected.ns) continue;
    }
    connection_client_likely_oldest = connection;
},
.replica => {},
```

The full patch is `evidence/patches/recommended_oldest_client_likely.patch`.

**Tested:** the same batch on a patched server gave 0 of 16 lockouts, with the replica accepted after 0.90–1.02 s. Earlier batches gave 0 of 31. The project's message bus fuzzer passes 150 seeds, and 35 of them ran the new branch.

**Cost to weigh before merging:** while a replica is down and clients outnumber the slots, the patched server keeps dropping about 47 client connections per second. About 1% of requests then took longer than 200 ms, compared with 0.1% without the patch. In return, all 40 clients were served in that period instead of 35.

**Reproduction test** · [replica_lockout.py](<repro/test_bugCR-D-36_replica_lockout.py>)

## Bug 35: After a network outage ends, clients can wait up to about 10 s for the primary to resend the next lost prepare, instead of 250 ms

**Prior report** · [#2582](<https://github.com/tigerbeetle/tigerbeetle/pull/2582>) · Partly reported

**Already known** · the prepare timeout kept its backed-off interval across stop and start, fixed in #2582, and was never reset on a busy pipeline, fixed in #2813

**New here** · reset itself still keeps the backed-off interval, so the reset that #2813 enabled does not shorten the wait

**Likelihood** · Medium · Needs a network outage of several seconds that costs the primary its quorum while several requests are in flight; clusters without a spare replica are most exposed.

**Limits** · Longer waits on links with long round trips were inferred from the code, not tested

**Location**: src/vsr.zig:772

### Impact

Clients keep waiting for seconds after the network has already recovered. The primary resends the oldest lost prepare and it commits, but the next lost prepare can wait up to about 10 s instead of 250 ms. Nothing behind it can commit, so no client gets a reply in that time.

**Observed** on an unmodified build of `aea893f`, the tip of `main` on 2026-12-24:
- The stalls lasted 0.6 to 8.8 s, taken from the clients' own request timings.
- In the same runs, the first prepare lost in the outage was resent after 240–308 ms.

**Who is affected:** every client with a request in flight, whenever the outage leaves the primary without a replication quorum.
- **No spare replica:** this is the most exposed case. It hit 53 of 66 trials with 3 replicas and one down, and 5 of 6 with a 2-replica cluster.
- **Every replica up:** it was less frequent, at 2 of 12 trials with 3 replicas and 3 of 10 with 6 replicas over 3 sites. A view change often replaced the primary first.

**Recovery:** the stall ends by itself, when the late timer fires or a backup's periodic repair fetches the prepare. No data is lost or wrong.

**Conditional, from reading the code only:** with a round trip above about 110 ms, every further lost prepare would also wait longer than 250 ms.

### Trigger scenario

1. Run a cluster with default settings where the outage will cost the primary its quorum, for example 3 replicas with one down.
2. Clients have several requests in flight. The pipeline holds up to 8 prepares.
3. The network between the primary and the remaining backup fails for a few seconds, and two or more prepares are lost. The primary retries and backs off, as intended, so its interval grows to seconds.
4. The network returns. The timer fires, the oldest prepare is resent and reaches its quorum, and the timer is reset.
5. The next prepare was lost too. It should be resent 250 ms later, but the timer runs for the old interval.

The leftover interval is on average about as long as the outage so far, capped at about 10 s. I tested outages of 6 to 20 s.

### Root cause

`backoff()` stores the long interval in `after_dynamic` (`src/vsr.zig:822`), and `fired()` compares against that field (`src/vsr.zig:760`). `start()` restores the configured value (`src/vsr.zig:847`), but `reset()` does not:

```zig
pub fn reset(self: *Timeout) void {
    self.attempts = 0;
    self.ticks = 0;
    assert(self.ticking);
```

`on_prepare_ok` calls `reset()` when the oldest prepare reaches its quorum while a newer one is still pending (`src/vsr/replica.zig:2332`). It calls `stop()`, which does clear the interval, only when nothing is pending (`src/vsr/replica.zig:2335`). With several requests in flight, the long interval therefore survives.

Two other mechanisms can hide the problem, but not reliably:
- **Backup repair** skips the newest 8 ops except on every 50th run of its timer, so every 3.75–7.5 s (`src/vsr/replica.zig:7685-7695`). It also needs a newer prepare to reveal the gap.
- **A view change** needs a quorum of backups that have stopped hearing the primary.

In a 2-replica cluster the timer never learns the real round trip (`src/vsr/clock.zig:372`) and assumes 300 ms. Even a first retry then sets about 0.6 s, and `reset()` keeps that for every further lost prepare.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 14/18 |
| Public API | 16/18 |
| Public API | 16/18 |
| Public API | 7/12 |
| Public API | 5/6 |
| Public API | 2/12 |
| Public API | 3/10 |
| Public API | 1/3 |

Each row pools all runs of one scenario on the affected code. In order:
1. 3 replicas, one down; clients pause 20 ms between requests; 6 s outage.
2. The same, but clients never pause.
3. The same, but no new requests after the outage; 15 s outage. One trial failed to start because of a port clash in my test, and counts as not reproduced.
4. As row 1, but packets vanish silently for 20 s, with no proxy involved.
5. 2 replicas, both up.
6. 3 replicas, all up.
7. 6 replicas over 3 sites, all up, with the links between sites down.
8. A first draft of the test for row 1.

A trial counts only if, after the timer was reset, the next prepare took more than 500 ms and no client got a reply for more than 500 ms.

The test is `repro/test_bugCR-D-37_backed_off_prepare_timeout.py` (rows 1–3). Row 4 uses `silent_outage.py` and rows 5–7 use `healthy_cluster.py`, both in `confirmation/CR-D-37/`. They use only `format`, `start`, `benchmark` and an external network fault.

Command for the output below:

```
O=/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output
W=$O/confirmation/CR-D-37
timeout -k 10s 110s python3 -I $O/repro/test_bugCR-D-37_backed_off_prepare_timeout.py --binary $W/bin/tigerbeetle-head --label final-head --workdir $W/scratch --workload quiet --trials 6 < /dev/null
```

```
max:    client stall=7708 ms
RESULT: in 5/6 trials the next lost prepare waited, and no client got a reply, for more than 500 ms after the timer was reset
```

Primary's log in trial 4 (repeated connection errors to the dead replica left out; `after` is in 10 ms ticks):

```
2026-12-24 19:20:19.145Z debug(vsr): 1: prepare_timeout after=565..766 (rtt=1 min=1 max=1000 attempts=11)
2026-12-24 19:20:19.146Z debug(replica): 1N: on_prepare_ok: quorum received, prepare_checksum=c325b517269244ec8ca5451916de45c3
2026-12-24 19:20:19.146Z debug(vsr): 1: prepare_timeout reset
2026-12-24 19:20:26.853Z debug(vsr): 1: prepare_timeout fired
2026-12-24 19:20:26.853Z debug(vsr): 1: prepare_timeout after=766..4 (rtt=1 min=1 max=1000 attempts=1)
```

Two clients in the same trial, whose replies came 7.7 s apart:

```
2026-12-24 19:20:19.156Z info(benchmark): batch 9: 10 tx in 10786 ms
2026-12-24 19:20:26.864Z info(benchmark): batch 9: 10 tx in 18493 ms
```

`after=766..` shows that the timer ran for the 7.66 s set before the reset. The expected value is `after=25..`, which is what a fixed build logs at the same point:

```
2026-12-24 19:20:19.220Z debug(vsr): 1: prepare_timeout reset
2026-12-24 19:20:19.473Z debug(vsr): 1: prepare_timeout fired
2026-12-24 19:20:19.473Z debug(vsr): 1: prepare_timeout after=25..5 (rtt=1 min=1 max=1000 attempts=1)
```

**Control:** with the fix, 0 of 91 measured trials stalled, against 64 of 81 without it. Trials that failed to start or had a view change before a measurement are left out of both counts.

### Suggested fix

Cap the interval when the timer is reset:

```zig
pub fn reset(self: *Timeout) void {
    self.attempts = 0;
    self.after_dynamic = @min(self.after_dynamic.?, self.after);
    self.ticks = 0;
```

I built and tested this, and also the simpler `self.after_dynamic = self.after`. Both remove the stall. I'd use `@min` because it keeps retry intervals that are already short: in the row 3 scenario the backlog cleared in about 0.5 s, against 1.8 s with the simpler version.

- **New unit test:** it fails on the current code and passes with either fix. It is included in `confirmation/CR-D-37/fix/fix-min.patch`.
- **Existing tests:** all 61 tests in `src/vsr/replica_test.zig` pass with either fix, and simulator seeds 1–8 pass with `@min`. I did not run the rest of the test suite.
- **Trade-off:** if the round trip exceeds 250 ms, the timer can fire before an acknowledgement could arrive, as it already does after `start()`. That could mean some extra resends on such networks.

**Reproduction test** · [backed_off_prepare_timeout.py](<repro/test_bugCR-D-37_backed_off_prepare_timeout.py>)

## Bug 36: Clients wait for seconds on a fast network because lost prepares are resent 620 ms apart when the primary reaches just enough replicas for a quorum

**Prior report** · [#2583](<https://github.com/tigerbeetle/tigerbeetle/pull/2583>) · Partly reported

**Already known** · resends always used the 300 ms default round-trip time, reported and fixed there

**New here** · a quorum check added in the last commit of that pull request keeps the default whenever the primary reaches only quorum - 1 other replicas

**Likelihood** · Medium · Needs a two-replica cluster, or one that has lacked a replica since its primary started; load alone then loses enough messages, without any fault.

**Limits** · With three of five replicas running, the cause was observed but not the client delay

**Location**: src/vsr/clock.zig:372

### Impact

Clients wait for seconds although the network is fast. After the connection between two replicas was down for 150 ms, eight waiting clients got their replies about 620 ms apart. The last reply came 4.3 to 5.4 s after the connection was back. With the one-line fix below, it came after 0.3 to 1.1 s.

It also happens without any fault. Under load, full send queues drop messages, and the same slow resends follow. In side-by-side benchmark runs, the unfixed binary had 29–44% less throughput with two replicas, and 8–15% less with three replicas of which one was down.

All requests succeeded in the end, with no view changes. But the primary never corrects the delay while it reaches only that many replicas.

| Replicas running | Round-trip time |
|---|---|
| 2 of 2, 2 of 3, 3 of 5 | never measured (affected) |
| 3 of 3, 3 of 4, 4 of 4, 4 of 5, 4 of 6, 6 of 6 | measured |

The recommended six-replica cluster was not affected in these runs. A cluster that loses a replica after its primary has measured keeps the measured value and is fine. Without lost messages there is no effect.

### Trigger scenario

1. Run a cluster of two replicas, or a cluster of three with one replica down. With three, the primary's process must not have heard from both others since it started, for example after a restart while another replica is down.
2. Several clients send requests, so several prepares are in the pipeline (at most 8).
3. Two or more prepares, or their acknowledgements, get lost. A 150 ms interruption is enough. So is load: a replica queues at most 4 messages for another one and drops the rest.
4. The primary resends the first lost prepare after 250 ms, and each further one about 620 ms after the previous one.

### Root cause

- **Wrong comparison:** `round_trip_time_median_ns` (`src/vsr/clock.zig:361-380`) skips the primary's own sample, but line 372 requires `self.quorum` samples. That is the replication quorum, which counts the primary (`src/vsr/replica.zig:1208`). With a quorum of two, it needs samples from two other replicas, although one is enough to commit. `synchronize()` uses the same quorum but does count its own sample (`clock.zig:485-486`).
- **Default stays:** `on_pong` (`replica.zig:1909`) never sets the round-trip time, so `prepare_timeout` keeps the 300 ms start-up default (`src/config.zig:121`). Every resend after the first waits twice that plus jitter (`src/vsr.zig:802`).
- **Waits add up:** `on_prepare_timeout` (`replica.zig:3632`) resends only the oldest prepare without a quorum.
- **Repair rarely helps in time:** the backup asks for prepares missing near the head of its log only on every 50th repair timeout, about every 5 s (`replica.zig:7682`).

### Reproduction

Test: `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-38_rtt_never_measured.py`

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro
timeout -k 10s 110 python3 test_bugCR-D-38_rtt_never_measured.py --keep /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-38/logs/final_stock_2.json < /dev/null
```

It takes about a minute. It runs the unmodified `tigerbeetle` binary with eight `tigerbeetle repl` clients, and a TCP forwarder interrupts the connection between the two replicas for 150 ms. The binary is byte-identical to my own build of commit `aea893f`, the head of `main`. No source was modified.

| Method | Reproduced |
|---|---|
| Controlled timing | 90/90 |
| Public API | 28/32 |
| Public API | 50/50 |

Each row adds up all runs of one test on affected clusters:
1. Connection down for 150 ms, slowest client over 3 s.
2. Benchmark load without any fault, slowest batch over 1.5 s.
3. Backup killed and restarted, slowest client over 3 s. This is weak evidence (see Limits).

Results for the 150 ms interruption:

| Binary and cluster | Trials | Slowest client (ms) | Over 3 s |
|---|---|---|---|
| Unmodified, affected clusters | 90 | 4315 to 5351 | 90 |
| Unmodified, control: one of three replicas killed after the primary had measured | 45 | 264 to 551 | 0 |
| Fixed, all clusters | 75 | 253 to 1097 | 0 |

Decisive output (`2of3-cold`: one of three replicas never started; `2of3-warm`: the control):

```
  2of2       2 clusters, 90 samples, median 300 us; used for prepare_timeout: never, rtt stays at 30 ticks = 300 ms
  2of3-cold  2 clusters, 98 samples, median 318 us; used for prepare_timeout: never, rtt stays at 30 ticks = 300 ms
  2of3-warm  2 clusters, 49 samples, median 337 us; used for prepare_timeout: rtt=1 to 1 ticks (2 changes)
```
```
  test      cluster    trials     min  median     max  too long  lost messages  delay of later resends
  burst     2of2           10    4427    4477    4534     10/10              8  median 620 ms
  burst     2of3-cold      10    4366    4434    4593     10/10              8  median 620 ms
  burst     2of3-warm      10     331     379     435      0/10              8  median 40 ms
```
```
burst: clients waited longer than 3.0 s in 20/20 trials of the affected clusters and in 0/10 trials of the control: REPRODUCED
```

Expected behaviour is the control's: a measured round trip and resends about 40 ms apart. In a typical affected trial, the eight replies arrived after 251, 873, 1506, 2128, 2761, 3383, 3994 and 4606 ms. With the fix they arrived after 250, 290, 330, 361, 391, 441, 481 and 511 ms.

One side-by-side pair without any fault, on two replicas (`load.sh`, 16 clients, full batches):

```
stock-3   two   exit=0 tx/s=138493  p50=593   p99=3722  p100=3812  dropped_prepares=4   timeouts=23   max_attempts=1  rtt= 23 30  primary=s1.log
fixed-3   two   exit=0 tx/s=247113  p50=520   p99=894   p100=1041  dropped_prepares=3   timeouts=13   max_attempts=1  rtt= 12 1 1 4  primary=s1.log
```

### Suggested fix

```diff
-    if (one_way_delays.count() < self.quorum) {
+    // The quorum includes this replica, but there is no round trip to it.
+    if (one_way_delays.count() + 1 < self.quorum) {
```

I built and tested this change:
- **Unit test:** a new test over all cluster sizes fails without the change (`expected 2000000, found null`) and passes with it. The existing clock tests pass too.
- **Interruption test:** 0 of 75 trials took over 3 s.
- **Load without faults:** throughput and p99 improved in 8 of 8 side-by-side pairs.
- **Healthy three-replica cluster:** no change beyond noise in two pairs.
- **Not run:** the full test suite and the VOPR simulator.

Two things to know before merging:
- **A single sample can be an outlier.** The check was added so that the value doesn't jump when the sampling window switches. With the change, the first pong after a backup restart can include its start-up time. I saw up to 1.6 s, corrected by later pings.
- **Long waits after longer outages remain.** After about 2 s or more, the exponential backoff dominates, and nothing resets it when the backup reconnects. With the fix, 14 of 45 restart trials still took over 3 s (up to 12.9 s). That is a separate problem.

**Reproduction test** · [rtt_never_measured.py](<repro/test_bugCR-D-38_rtt_never_measured.py>)

## Bug 37: The simulator reports a stuck cluster as PASSED when it takes a client reply for lost that the core replicas still have

**Likelihood** · Medium · Needs replica code that contains a liveness bug and a simulator run that gets stuck on it; the default workload then often ends with the wrong verdict.

**Limits** · Shown on an older revision with a known bug, or with that bug ported to the current code

**Location**: src/vopr.zig:1287

### Impact

When a simulated cluster never converges, the simulator (VOPR) can print `PASSED` and exit with status 0 instead of 128. Developers and the CI step in `build.zig:680-686` then take the seed as passing, and the liveness bug behind the stall goes unreported. Nothing checks the verdict again, and the same seed always gives the same wrong result.

I observed this on c28765b29, an upstream revision with a real liveness bug (PR #3093, fixed in the next commit, never released). With the default workload and options, 1,515 seeds gave ten stuck clusters without a valid excuse. **Nine were reported as `PASSED`, one as a failure.**

Limits:
- Only test code is wrong; production behaviour is not affected.
- Other seeds can still catch the same liveness bug.
- Current `main` (aea893f02) has the same check, but it only does harm if the replica code has a liveness bug, and none is known there. In 552 runs of unmodified `main`, no stuck cluster was wrongly passed.
- With the PR #3093 bug ported to `main`, 2,047 seeds gave 7 wrongly passed stuck clusters and 6 reported ones.

### Trigger scenario

Seed 169 at c28765b29 (one replica, three standbys, one client):

1. The liveness bug: a replica in an old view asks for the current view only while its repair budget has room, and constant repairs use that budget up.
2. Standby 1 belongs to the core that has to converge. It stays in view 1 at op 19, while the primary reaches view 5 and op 153.
3. The client's last reply (op 153) has no body, so replicas keep only its header.
4. After 10 million idle ticks the cluster has still not converged, so the simulator looks for an excuse.
5. It searches for reply 153 only in the `client_replies` zone, does not find it, calls it lost and passes the run.

In step 3, a reply that was first sent after a view change has the same effect.

### Root cause

`core_missing_reply()` (`src/vopr.zig:1287-1311`) expects each client's last reply in the `client_replies` zone of a core replica, with exactly the checksum it was sent with (`:1298`). Two kinds of intact reply never meet that:

- **Replies without a body** are never stored in that zone (`src/vsr/client_replies.zig:6-8`, `src/vsr/replica.zig:5836-5837`). Their header is kept with the client sessions, and they can still be resent (`src/vsr/replica.zig:6700`).
- **Replies first sent after a view change** go out with a newer view and a new checksum (`src/vsr/replica.zig:9042-9043`). The stored copy keeps the old ones.

One such reply is enough. `cluster_recoverable()` returns false (`src/vopr.zig:883`), `main` skips the liveness failure (`:355`) and reaches `PASSED` (`:380`).

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 9/1515 |
| Public API | 2/1178 |
| Public API | 0/596 |
| Public API | 3/5 |
| Public API | 0/263 |
| Public API | 0/161 |
| Public API | 0/294 |
| Public API | 0/258 |
| State injection | 7/2047 |
| State injection | 0/350 |
| State injection | 0/475 |
| State injection | 0/364 |
| State injection | 0/424 |
| State injection | 14/16 |

One trial is one full run of the unmodified simulator with default limits. Rows in order:
- **1-4:** c28765b29, nothing modified.
  - Row 1 is the default workload, seeds 1-1515.
  - Rows 2 and 3 are the `testing` workload.
  - Row 4 is five preselected seeds, the stuck ones from a 1,013-seed search with the corrected check.
- **5-6:** two other upstream revisions with known liveness bugs (9dda56fa9, 251dfee18), nothing modified.
- **7-8:** current `main`, nothing modified, default and `testing` workload.
- **9:** `main` with the PR #3093 bug ported to `src/vsr/replica.zig`, default workload.
- **10-13:** `main` with a first, weaker port, or with one older fix reverted (PR #3023, PR #2692, 537bd807f).
- **14:** `main` with an artificial stall and 16 preselected seeds, for replies first sent after a view change. The verdict does not rest on this row.

Test: `repro/test_bugCR-D-39_false_lost_reply.sh`. It is self-contained and took about 4.5 minutes here:

```
timeout -k 10s 30m ./test_bugCR-D-39_false_lost_reply.sh < /dev/null
```

Decisive output (`confirmation/CR-D-39/logs/repro_final.log`):

```
Part 1: unmodified upstream revision c28765b29
--- old, seed 169: exit status 0
      no liveness, reply op=153 is not available in core
                PASSED (11143421 ticks)
    old_rule (only the reply rule corrected): exit status 128
      shipped rule calls reply op=153 request=96 size=256 view=5 lost: NOT LOST, header-only (never stored in this zone) (core replica=null stored view=null; in the client table of 1 of 1 running core replicas)
      no state convergence: pending upgrade
    old_fixed (no liveness bug): exit status 0
                PASSED (1209990 ticks)
    both logs identical before the verdict (366 lines): yes
```
```
== RESULT
   Part 1: 2 of 2 stuck clusters were reported as PASSED because of a reply that is not lost
   Part 2: 2 of 2 stuck clusters were reported as PASSED because of a reply that is not lost
   Part 3 (artificial stall): 2 of 2 stuck clusters were reported as PASSED because of a reply that is not lost
   reproduced, all controls behaved
exit status 0
```

- **Expected:** exit status 128 and `no state convergence: ...`, as in the run with the corrected check.
- **Source changes:** none in part 1. Part 2 changes only `src/vsr/replica.zig` (the ported bug), and part 3 only adds the artificial stall there.
- **By hand:** the test splits build and run, so I also ran the documented command in the same clones. `zig build vopr -Drelease -- 169` exits with 0 as shipped and with 1 once the check is corrected.

### Suggested fix

Skip replies without a body, and compare `context`, which stays the same when a reply is sent in a newer view (`src/vsr/message_header.zig:978-983`):

```diff
         for (simulator.cluster.state_checker.client_replies.values()) |reply| {
+            // Header-only replies live in the client sessions trailer, never in this zone.
+            if (reply.size == @sizeOf(vsr.Header)) continue;
+
...
-                        if (storage_reply.header.checksum == reply.checksum and
+                        // Unlike the checksum, the context survives a view rewrite.
+                        if (storage_reply.header.context == reply.context and
```

I tested exactly this patch (`confirmation/CR-D-39/suggested_fix.patch`) on `main`:
- With the ported bug, seeds 4064 and 3917 now exit with 128 instead of 0.
- Seed 2125 (`testing` workload), where replies really are lost, is still excused, so the check keeps its purpose.

**Reproduction test** · [false_lost_reply.sh](<repro/test_bugCR-D-39_false_lost_reply.sh>)

## Bug 38: A transfer executes after the Rust client's `create_transfers` returned `Err(ClientEvicted)`, documented as "not processed", when the client is evicted with the request pending

**Prior report** · Partly reported

**Already known** · a request whose session is evicted while it is pending still executes

**New here** · the client is told `ClientEvicted` anyway, and the Rust documentation defines that error as "none of the events were processed"

**Likelihood** · Low · Needs an idle client's session to be evicted just as it submits a request, and its periodic keepalive to arrive before that request executes.

**Limits** · The test chose when calls were made; no report of this in production was found

**Location**: src/clients/rust/src/lib.rs:491 (also src/vsr/replica.zig:6069 and docs/reference/sessions.md:43)

### Impact

A Rust application is told that a transfer was not processed, and the transfer then executes. The documentation of `create_transfers` says: "If the operation returns a `Error`, you can assume that none of the events were processed." In the tests it returned `Err(ClientEvicted)`, and the replica executed the transfer one to three seconds later.

Nothing corrects this afterwards. Transfers are permanent, the evicted client is finished, and the replica's reply reaches nobody. With the final version of the test:

| What the application did after the error | Result |
|---|---|
| Recorded the payment as not made | The payer was debited anyway, 10/10 |
| Paid again with a new transfer id | The payer was debited twice, 10/10 |
| Repeated the transfer with the same id | Safe: `Exists`, debited once, 10/10 |

The other clients return the same error, but their documentation makes no promise about the outcome. I found no report of this happening in production. It needs an eviction to hit a client that has a request pending.

### Trigger scenario

This needs default limits and release 0.17.6 or later. The session table must be full (64 sessions). That is normal for a long-running cluster, because closing a client does not end its session. The payer's client has been idle, so its session is the least recently used.

The payer calls `create_transfers`. The replica accepts the request and queues it behind a new client's registration. Then, for one payer (`logs/run9/replica-1.log`):

| Time (UTC) | Event |
|---|---|
| 20:24:01.502 | The registration commits and evicts the payer's session. |
| 20:24:01.504 | The replica takes the payer's transfer from its queue and prepares it. |
| 20:24:02.082 | The client resends the request. The replica stays silent, because the request is pending. |
| 20:24:02.656 | The client's 30 s keepalive arrives. The replica answers `no_session`, and `create_transfers` returns `Err(ClientEvicted)`. |
| 20:24:05.394 | The replica executes the transfer and sends a reply that nobody receives. |

### Root cause

**The replica treats the same client in two ways.**
- The request path stays silent while the client still has a request in the pipeline (`src/vsr/replica.zig:6652-6662`).
- The keepalive path has no such check and answers `no_session` as soon as the session is gone (`:6069-6082`). It was added in 0.17.6 (#3769) for idle clients.
- The comment at `:5842-5843` shows the intended order: "We can still send the reply, the next request will receive an eviction message." Now the notice overtakes the reply.

**The client turns that notice into a definite error.** `tb_client` cancels the pending request as `client_evicted` (`src/clients/c/tb_client/context.zig:786`, `:882`). The Rust client maps it to `Error::ClientEvicted` (`src/clients/rust/src/conversions.rs:45`). The documentation treats every `Error` as raised before processing (`lib.rs:491`, `:1190-1193`). That holds only for `TooMuchData`, `InvalidOperation` and `InvalidDataSize`, which are raised before sending (`batch.zig:148-190`).

**The documentation is wrong even without the keepalive path.** If the reply is lost with the connection and the session is evicted before the client reconnects, the client gets the same error for a transfer that has already executed (18/18).

`docs/reference/sessions.md:43` has the same gap: "no future requests from that session will ever execute" does not mention requests that were already accepted.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 0/3 |
| Public API | 6/6 |
| Public API | 18/18 |
| Public API | 1/6 |
| Public API | 18/24 |
| Public API | 18/24 |
| Public API | 24/24 |
| Public API | 6/6 |
| Controlled timing | 5/6 |
| Controlled timing | 18/18 |
| Controlled timing | 6/6 |
| Controlled timing | 6/6 |

The last two public-API batches (30/30) are the final version of the test. In the earlier misses, the payment was not pending when the notice came:
- **0/3:** the payments had executed before any eviction.
- **1/6:** the keepalives came about 1 s later than usual, after five payments had executed.
- **18/24, twice:** in one run of each batch, all six payments arrived after the eviction and were refused.
- **5/6:** one keepalive came just after the delayed acknowledgements were released.

**Public API:** `repro/test_bugCR-D-43_rust_client.rs` uses an unmodified server and the unmodified Rust client. Nothing is delayed or injected; the test only chooses when to call. Build steps are in the file header. Run from `confirmation/CR-D-43`:

```
TMPDIR=/dev/shm timeout -k 10s 100s build/out/bin/test_rust_client build/out/bin/tigerbeetle logs/final/rust-replica.log < /dev/null
```

Output (`logs/final/rust.log`):

```
payer  create_transfers returned  payment executed  then the application                books  ledger
0      Err(ClientEvicted)         true              records "not paid"                      0    1000
1      Err(ClientEvicted)         true              pays again with a new id: Created    1000    2000
2      Err(ClientEvicted)         true              retries with the same id: Exists     1000    1000
...
RESULT  Err(ClientEvicted) returned, but the transfer executed: 6/6
CONTROL submitted after the eviction: Err(ClientEvicted) 6/6, executed 0/6
```

**Controlled timing:** `python3 repro/test_bugCR-D-43_evicted_inflight_request.py --part controlled` runs three replicas and delays the backups' acknowledgements by 2 to 4 s (9 s in the first batch).

**Expected:** `Ok(Created)`, or an error that does not claim the transfer was not processed.

**Controls:**
- Transfers submitted after the eviction got the same error and never executed (0/103), so an application cannot tell the two cases apart.
- When the keepalive came only after the transfer had executed, the evicted client got `Ok(Created)` (5/5). The early notice is what causes the wrong answer.

### Suggested fix

**1. Correct the documentation.** This is needed in any case. The wording is a proposal; the recovery it recommends was tested (10/10).

```diff
-/// Errors that occur prior to the server processing a batch of operations.
+/// Errors that complete a request without a result.
 ///
-/// When one of these is returned as a result of a transaction request,
-/// then all operations in the request can be assumed to have not been processed.
+/// `TooMuchData`, `InvalidOperation` and `InvalidDataSize` are raised before the request is sent:
+/// none of its events were processed. After any other error the outcome is unknown: the events may
+/// have been processed, or may still be. Repeat the request with the same `id`s from a new client;
+/// events that were processed return `Exists`.
```

- Replace the matching sentence in the eight request methods (`lib.rs:408, 491, 564, 639, 717, 742, 767, 792`).
- In `sessions.md:43`, say that a request accepted before the primary processed the eviction may still execute, even after the client was notified.

**2. Optionally, let the reply arrive first.** I did not build or test this change. It does not cover lost replies.

```diff
                 if (self.status == .normal and self.primary() and
-                    self.commit_min >= message.header.session)
+                    self.commit_min >= message.header.session and
+                    self.pipeline.queue.message_by_client(message.header.client) == null)
```

The new condition must come after `self.primary()`, because `pipeline.queue` exists only on a primary.

**Reproduction test** · [evicted_inflight_request.py](<repro/test_bugCR-D-43_evicted_inflight_request.py>)

## Bug 39: A healthy replica stops when a larger cluster with the same cluster ID sends it a prepare

**Prior report** · [#316](<https://github.com/tigerbeetle/tigerbeetle/issues/316>) · Partly reported

**Already known** · a reserved or unknown command stops the receiver, and so did an out-of-range replica index in messages that identify their sender until PR 3206 fixed that

**New here** · an out-of-range replica index in a prepare still stops the receiver

**Likelihood** · Low · Needs a setup the documentation warns against: two clusters sharing one cluster ID, with the smaller one's address listed in the larger one's configuration.

**Limits** · The effect on multi-replica clusters was inferred from the code, not tested

**Location**: src/vsr/replica.zig:1777

### Impact

A healthy single-replica cluster goes down. Its only replica exits with SIGABRT, and its clients get no answer. Restarting does not help while the other cluster keeps writing: in the recorded run, all 16 starts stopped within 6 seconds. No data loss was seen. Once the other cluster was stopped, the replica started normally and returned its earlier account.

**This needs a setup the docs warn against.** Both clusters must have the same cluster ID, and the larger one must have the smaller one's address in its `--addresses` list. The docs ask for a globally unique ID and reserve ID 0 for testing, yet their examples use `--cluster=0`. The problem is therefore most likely on test and development machines. With unique IDs the replica kept running.

From the code, not tested:
- In a multi-replica cluster, only the replica at that address would stop.
- Clusters with six or more members can't hit this assertion, because the highest replica index is 5.

### Trigger scenario

1. Cluster B has three replicas, `--cluster=0` and `--addresses=p0,p1,pA`. Replicas 0 and 1 run; the third is down.
2. B's primary is replica 1, for example after replica 0 was restarted.
3. Cluster A is a separate single-replica cluster, also with `--cluster=0`. It listens on `pA`.
4. Replica 1 of B connects to `pA`. If its first message is a ping or commit heartbeat, A drops the connection as misdirected, and B reconnects.
5. A client writes to B. As soon as a prepare is the first message on a new connection, A stops.

### Root cause

A prepare carries the index of the primary that created it, here `replica=1`. A has only replica 0.

- **The guard is skipped.** The message bus drops peers with an unknown index (`src/message_bus.zig:734`), but only if `peer_type()` says the sender is a replica. For prepares it returns `.unknown` (`src/vsr/message_header.zig:203`), because they may be forwarded.
- **Nothing else checks the index.** `Prepare.invalid_header()` does not check it for ordinary operations. The cluster ID check (`src/vsr/replica.zig:1645`) passes because the IDs are equal.
- **The assertion then fails.** `on_message` runs `assert(message.header.replica < self.node_count)` at `src/vsr/replica.zig:1777`. Assertions stay active in release builds, so the process aborts.

### Reproduction

- **Test:** `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-44_foreign_prepare_stops_replica.py`
- **Method:** official 0.18.2 binaries, using only `format`, `start` and `repl`. Nothing is injected, delayed or patched. 0.18.2 has the same code as the affected commit `aea893f02` in every file cited here.
- **Command**, run from `.specular-output/confirmation/CR-D-44`:

```
timeout -k 10s 400s python3 ../../repro/test_bugCR-D-44_foreign_prepare_stops_replica.py < /dev/null
```

| Method | Reproduced |
|---|---|
| Public API | 16/16 |
| Public API | 2/2 |
| Public API | 0/4 |
| Controlled timing | 0/1 |

- **Row 1:** two clusters sharing an ID, official binaries.
- **Row 2:** the same, with A on an unmodified build of `aea893f02`.
- **Rows 3 and 4:** a single cluster set up as documented, where no replica stopped.

Test output (exit status 0):

```
reproduce-1     A stopped in 4/4 starts at vsr/replica.zig:1777, after 0.1, 1.8, 0.5, 3.3 s; dropped connections: 7 misdirected, 0 wrong cluster ID
reproduce-2     A stopped in 4/4 starts at vsr/replica.zig:1777, after 1.8, 5.8, 1.5, 2.3 s; dropped connections: 18 misdirected, 0 wrong cluster ID
reproduce-*: A stopped in 16/16 starts; 8/8 stack traces end at vsr/replica.zig:1777
RESULT: as claimed
```

Log of A, where the guard works for one connection and then a prepare gets through:

```
2026-12-24 20:39:01.600Z warning(message_bus): 0: on_recv: from=.{ .unknown = void } terminating connection: invalid misdirected
thread 1846883 panic: reached unreachable code
/home/runner/work/tigerbeetle/tigerbeetle/src/vsr/replica.zig:1777:19: 0x1451a88 in on_message (tigerbeetle)
```

**Expected:** A drops the connection as misdirected and keeps running, as it does for pings and commit heartbeats from the same peer.

Controls, where A kept running for the full 40 seconds:

```
control-own-id  A stopped in 0/1 starts, ran 40.0 s; dropped connections: 61 misdirected, 60 wrong cluster ID
control-idle    A stopped in 0/1 starts, ran 40.0 s; dropped connections: 71 misdirected, 0 wrong cluster ID
```

In `control-own-id`, A has its own cluster ID. In `control-idle`, nobody writes to B.

### Suggested fix

Apply the existing index check to every message in `recv_buffer_advance` (`src/message_bus.zig:853`):

```zig
if (header.replica < bus.replicas_addresses.len and
    bus.recv_update_peer(connection, header.peer_type()))
```

**Tested:** the patched build ran for 60 seconds under the same traffic and dropped 118 connections. The unmodified build stopped after 2.8 and 4.1 seconds. The message bus fuzzer (3 seeds) and 3 related unit tests pass with the patch.

**Limit:** this does not make a shared cluster ID safe. If B's primary is replica 0, its prepares look like A's own. A then stopped in 2 of 3 starts at another assertion, `src/vsr/replica.zig:6992`, with and without the patch. Only unique cluster IDs prevent that.

**Reproduction test** · [foreign_prepare_stops_replica.py](<repro/test_bugCR-D-44_foreign_prepare_stops_replica.py>)

## Bug 40: Restarting a replica whose data file is a block device fails with `DeviceBusy` when the old process still had I/O in flight

**Prior report** · [#2578](<https://github.com/tigerbeetle/tigerbeetle/pull/2578>) · Partly reported

**Already known** · io_uring keeps a terminated process's data file open, so a quick restart can fail at the `flock()` step, now covered by a retry

**New here** · on a block device the restart fails earlier, at the `O_EXCL` open, which has no retry

**Likelihood** · Medium · Needs a block device as the data file, storage slow enough that I/O outlasts the old process, and an immediate restart under load.

**Limits** · Measured on a single-replica cluster with a loop device on a shared hard disk

**Location**: `src/stdx/io/linux.zig:1566`

### Impact

The restarted replica prints `error: DeviceBusy` and exits with status 1 within milliseconds.

- **It stays down.** With the settings of the documented systemd unit, which has no `Restart=`, the service went down in 4 of 4 runs. After 15 s it was still `failed`, the port was closed and clients had made no progress.
- **The operator is not told.** `systemctl restart` itself returned exit status 0.
- **The cause is brief.** Across 39 refused starts, the device was free again after 17 to 157 ms (median 61 ms). A manual `systemctl start` then worked in all three runs where my script issued it correctly.
- **`Restart=always` limits the damage.** The replica came back in all 22 supervised restarts, usually needing one or two extra starts. The deployment README recommends such a supervisor, but the documented unit does not configure one.
- **Data:** I saw no sign of data loss, but did not test for it specifically.

All of this was measured on a single-replica cluster. In a larger cluster I would expect reduced fault tolerance rather than an outage, but I did not test that.

### Trigger scenario

1. The replica's data file is a block device, on Linux 5.11 to 7.3.
2. The replica is under client load, with storage I/O in flight.
3. It is stopped (SIGTERM) or crashes, and that I/O takes longer than the process takes to exit (42 to 320 ms here).
4. It is started again at once.

Slow storage makes this likely: hard disks, remote block storage or a stalling disk. On a RAM-backed device with no added latency, 0 of 25 restarts failed.

### Root cause

- `linux.zig:1511` adds `O_EXCL` for block devices, and `linux.zig:1566` opens the device exactly once.
- On these kernels a process can exit while its io_uring storage I/O is still running. Each request keeps the file open, so the kernel still holds the old process's exclusive claim and answers `EBUSY`.
- No caller handles the error (`src/storage.zig:123`, `src/tigerbeetle/main.zig:169`), so the process exits.
- The existing protection, 40 `flock()` attempts 50 ms apart (`linux.zig:1590-1607`), was written for this same situation. It comes after the open, so it is never reached.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 0/5 |
| Public API | 0/5 |
| Public API | 1/6 |
| Public API | 0/8 |
| Public API | 1/11 |
| Public API | 0/12 |
| Public API | 4/12 |
| Controlled timing | 2/6 |
| Controlled timing | 4/6 |
| Controlled timing | 3/6 |
| Controlled timing | 8/8 |
| Controlled timing | 1/6 |
| Controlled timing | 5/6 |
| Controlled timing | 7/8 |
| Controlled timing | 6/8 |

Conditions, in row order:
- **Public API** (signal at a random moment): disk and RAM with 1 client, then disk, RAM, disk, RAM, disk with 16 clients.
- **Controlled timing:** four disk batches signalled at a deep write queue (the 8/8 used SIGKILL), then four with 200 ms added to every write.

The binary was unmodified: a ReleaseSafe build of `aea893f`. The block device was a loop device created by the test.

**Direct restart, no timing help:**
```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro
timeout -k 15 190 python3 test_bugCR-D-49_block_device_restart.py --data-file block --medium disk --trials 16 --budget-s 145 --trace < /dev/null
```
```
[block/disk] restart  7: 1r/0w in flight at SIGTERM, exit took 68 ms: FAILED, exit status 1, 'error: DeviceBusy'; manual start no. 20 worked
          kernel: new process claims the device at +3.1 ms, the terminated process's claim is dropped at +118.9 ms by kworker/45:21-1671739
              (blkdev_put < blkdev_close < __fput < delayed_fput < process_one_work < worker_thread < kthread < ret_from_fork)
[block/disk] RESULT: 4/12 restarts failed; file of the terminated process still open when the new one needed it: 4/12
```

**Documented systemd unit** (200 ms per write; adds only the device access the sandbox needs):
```
timeout -k 15 200 python3 test_bugCR-D-49_systemd_restart.py --data-file block --trials 12 --budget-s 130 --seed 5 < /dev/null
```
```
[block] systemctl restart no. 3 (exit status 0): FAILED, after 0 automatic restarts
    journal: Dec 24 13:38:33.947360 tigerbeetle[1846181]: 2026-12-24 20:38:33.947Z error: DeviceBusy
    journal: Dec 24 13:38:33.950199 systemd[1]: crd49-1840835.service: Failed with result 'exit-code'.
    15 s later: ActiveState=failed Result=exit-code, port reachable: False, client batches completed meanwhile: 0
    after a manual `systemctl start`: up
```

**Expected behaviour, shown by the control:** with a regular file on the same kind of device and 200 ms per write, 0 of 28 restarts failed. In 19 of them the old file was still open, and the new process got through after 3 to 21 `flock()` attempts.

### Suggested fix

Retry the `openat` at `linux.zig:1566` on `error.DeviceBusy` for block devices, with the same budget as the lock (40 × 50 ms). If it is still busy, fail with a message saying the device is in use. Every busy period measured was far below that 2 s budget. I did not build or test this patch.

Adding `Restart=always` to the documented systemd unit is a tested mitigation.

**Reproduction test** · [block_device_restart.py](<repro/test_bugCR-D-49_block_device_restart.py>)

## Bug 41: A replica with a slow disk panics while serving a restarted peer, because its message pool counts one connection fewer than its message bus

**Likelihood** · Low · Needs one client more than the configured limit, a slow disk, clients and a peer that read slowly, and that peer restarting with bad sectors, all at once.

**Limits** · Network and disks were simulated; larger clusters were calculated, not run

**Location**: src/message_pool.zig:91 (panic at src/message_pool.zig:263, extra connection at src/message_bus.zig:117)

### Impact

The replica process panics with `attempt to use null value` and exits. Nothing inside the process handles an empty message pool.

- **Affected:** a 2-replica cluster running `tigerbeetle start` with its default request limit. All ten releases from 0.17.6 (2026-06-08) to 0.18.2 (the latest) contain the mismatch, and so does `main`.
- **Observed:** the panic, in the project's own replica, message bus and client code. The network and disks were simulated.
- **Follows from the design:** with 2 replicas both are needed to commit, so the cluster stops until the process is started again. The deployment guide expects a supervisor to restart it, but the systemd recipe has no `Restart=`. I did not run a restart after the panic.
- **Not claimed:** data loss.
- **Larger clusters (calculated, not run):** 3 or 4 replicas need one more message in use at the same time, 5 or 6 need two more. The recommended size is 6.

This should be rare, because all the conditions below have to coincide.

### Trigger scenario

Two replicas, V and P, and one client more than `clients_limit` (33 with the defaults).

1. V starts before P, and all 33 clients connect to it. V keeps the surplus connection, also after P has joined.
2. P is the primary. The clients read slowly, so 4 replies queue up for each of them on V.
3. V's disk becomes slow. Its log writes, reply writes, reply read and current commit are all still in progress.
4. P restarts with some bad sectors. V becomes the new primary and stays in view change until its commit ends.
5. P asks V for the log entries and blocks it lost, and V reads them from its slow disk.
6. P reads slowly too, so 4 messages queue up for it. P's next message, a repair request or just a ping, needs two messages on V, and only one is left.

### Root cause

- **Pool:** `messages_max_replica` reserves 5 messages (a receive buffer and 4 queued sends) for each of `members_count + pipeline_limit - 1` connections (`src/message_pool.zig:91-94`).
- **Bus:** since commit `9720e47bc`, `MessageBus.init` allocates one connection more, the "extra connection for explicit shutdown on overflow" (`src/message_bus.zig:113-118`). That commit did not change the pool, so the pool is 5 messages short.
- **Why the safeguard fails:** `accept_callback` drops the surplus connection only if all other replicas are connected at that moment (`src/message_bus.zig:401-420`). Otherwise the client keeps it, and this is never checked again.
- **Why it panics:** `get_message_base` runs `pool.free_list.pop().?` (`src/message_pool.zig:263`), which panics on an empty list in release builds too.

With 2 replicas, 4 of the 5 missing messages are covered by reserves that a new primary cannot use at that moment. The need is therefore 252 messages, and the pool has 251.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 0/3 |
| Controlled timing | 9/10 |
| Controlled timing | 10/10 |
| Controlled timing | 4/10 |
| Controlled timing | 2/10 |
| Controlled timing | 9/10 |

The rows, in order:
1. The unmodified release binary over real TCP. This shows that the surplus connection stays open, not the panic.
2. The final test with the production configuration.
3. The final test with the project's small `test_min` configuration.
4. Rows 4 to 6 are earlier versions of the test schedule: production constants twice, then `test_min`.

Rows 2 and 3 used seeds that no earlier version had run. The one miss in row 2 stopped before the critical moment.

**Test:** `repro/test_bugCR-D-50_message_pool_exhaustion.zig`. It runs both replicas and all clients in one process, with the project's simulated storage and a simulated TCP layer. The production configuration uses the defaults of `tigerbeetle start`, except `--cache-grid=32MiB`. The test controls only operation times, request timing, one restart and which sectors go bad. The TigerBeetle source is unmodified.

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-50
PRODUCTION=true BIN=$PWD/build/repro-production timeout -k 10s 290s build/build.sh </dev/null
timeout -k 10s 100s build/repro-production bug 201 </dev/null
./run-level1.sh $PWD/build/repro-production $PWD/level1/default_production 201 210 bug
```

Decisive output for seed 201 (numbers are used/budget):

```
mode=bug seed=201 configuration=default_production replicas=2 clients_limit=32 clients=33 pool=251
  V uses 34 of 34 connections; its pool is sized for 33
P restarts. Bad on its disk: 2 prepares, 37 table blocks
[ 15.53 s] PANIC
  V holds 251/251 messages: receive 34/33, send 136/132, WAL read 6/8 write 32/32, reply read 1/1 write 2/2, block read 4/4, pipeline 32/32, commit 1/1, join_view 2/2, other 1/4
  network slow for 5.70 s
thread 2042743 panic: attempt to use null value
/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/shared-worktree/src/message_pool.zig:263:45: 0x1111de1 in get_message_base (root)
```

The two values over budget, `receive 34/33` and `send 136/132`, are the 5 messages of the uncounted connection.

**Expected behavior, shown by a control:** the same seed with a pool that counts the extra connection. It peaks at 252, one more than the shipped pool has, and recovers.

```
NO PANIC. Peak: 252/256 messages: receive 34/34, send 136/136, WAL read 6/8 write 32/32, reply read 1/1 write 2/2, block read 4/4, pipeline 32/32, commit 1/1, join_view 2/2, other 2/4
[ 18.30 s] RECOVERED, every client got 3 more replies
```

| Control | Production configuration | `test_min` |
|---|---|---|
| Pool counts the extra connection | 0/10 panics (1 run stopped early) | 0/10 panics |
| One client fewer | 0/10 panics (2 runs stopped early) | 0/10 panics |

### Suggested fix

Count the extra connection in `src/message_pool.zig:91`:

```zig
// -1 since we never connect to ourself, +1 for the extra connection of MessageBus.
const connections_max = replica.members_count + pipeline_limit;
```

This costs 5 more messages, or 5 MiB in production. I did not patch the source, but the first control gives the pool exactly this size, and it did not panic in 20 runs. Using one shared function for both counts would keep them from drifting apart again.

**Reproduction test** · [message_pool_exhaustion.zig](<repro/test_bugCR-D-50_message_pool_exhaustion.zig>)

## Bug 42: Acknowledged transfers can be lost after a replica restarts and its superblock repair writes silently fail

**Likelihood** · Low · Needs two lost repair writes and a later bad sector on the same replica's disk, followed by a badly timed failover.

**Limits** · The lost writes and the later bad sector were injected through a simulated disk

**Location**: src/vsr/superblock.zig:1435

### Impact

A client is told its transfer was created, and later the cluster no longer has it. In the test, `lookup_transfers id=200` answers `No transfers were found.`, and the debited account shows 5 instead of 1005. The loss is permanent: the transfer is still missing after the third replica returns with its disk intact.

I tested three-replica clusters at commit `aea893f0298328321d57015d84717082358c2d2d`, the current upstream `main`.

This should be rare, because it needs several faults on one replica's disk plus a badly timed failover:
- **Two lost writes:** the disk must lose the repair writes to two of the four superblock copies. If only one is lost, nothing happens.
- **One more bad copy:** one of the two good copies must become unreadable before the replica's next superblock write (a view change or checkpoint). That write either restores all four copies or stops the replica.

Single-replica clusters are not affected. They write and verify a new superblock before serving, and stop if that fails.

### Trigger scenario

The cluster has three replicas and the default four superblock copies. R1 is down, R2 is the primary of view 2, and R0 is a backup.

1. R0 writes its superblock for view 2. Its disk acknowledges the writes to copies 2 and 3 but does not store them. R0 reads the copies back, finds only 2 of 4, and stops with `superblock quorum lost`. This is correct.
2. A supervisor restarts R0. It accepts the two good copies and rewrites the other two, and the disk loses both writes again. R0 does not read them back and rejoins view 2.
3. A client creates a transfer. R2 and R0 store it, and the client gets `created`.
4. R2 is lost. R0's machine restarts, and one sector of superblock copy 0 is now bad. Two old copies outvote the one new copy, so R0 falls back to the superblock from before it finished joining view 2. It discards what it stored in view 2.
5. R1 returns. R0 and R1 form view 3 without the transfer.

Step 1 can also be an ordinary crash after two of the four copies were written. Then only the repair writes need to be lost.

### Root cause

- **Normal updates are verified.** Every superblock update ends by reading all four copies back and requires three good ones (`src/vsr/superblock.zig:1199-1201`). Startup accepts two (`src/vsr/superblock_quorums.zig:47-77`). The two rules only work together if at least three copies really were stored.
- **The startup repair is not verified.** Its write callback returns to `repair()` (`src/vsr/superblock.zig:1193-1197`), which releases the superblock after the last write (`:1435`). The branch for a verified repair exists at `:1398-1401`, but nothing issues the read that would reach it.
- **The replica then serves on two good copies.** A backup rejoins its view without writing the superblock again (`src/vsr/replica.zig:892`).
- **The rollback is silent.** Once another copy goes bad, the older superblock wins 2 to 1. The newer one is exactly one step ahead, which looks like an update interrupted after its first copy, so no error is raised (`src/vsr/superblock_quorums.zig:172-196`).
- **Acknowledged data is dropped.** R0's durable `log_view` goes from 2 back to 1. Recovery then removes the view 2 prepares (`src/vsr/journal.zig:1313-1329`), assuming they were never acknowledged.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 0/15 |
| Controlled timing | 0/22 |
| State injection | 44/44 |

The test drives the unmodified server binary. Only R0's disk is simulated: its data file sits on a small FUSE file that can acknowledge a write without storing it. No superblock is hand-written.

```
timeout -k 10s 110s python3 /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-51_unverified_superblock_repair.py --trials 3 < /dev/null
```

Key lines from `run-original-final2.log`, scenario `lost-update-repair`, trial 0:

```
[ 10.8s] R0 log | thread 1891217 panic: superblock quorum lost
[ 10.8s] --- step 2: the supervisor restarts R0
[ 11.0s] disk R0: superblock write copy=3 sequence=5 view=2 log_view=2 -> acknowledged but LOST
[ 11.0s] disk R0: superblock write copy=2 sequence=5 view=2 log_view=2 -> acknowledged but LOST
[ 12.8s] R0 log | info(replica): 0n: transition_to_normal_from_recovering_status: view=2 backup
[ 16.0s] client: create_transfers id=200 debit_account_id=1 credit_account_id=2 amount=1000 ledger=700 code=10;
           => { "timestamp": "1798146506215671808", "status": "tigerbeetle.CreateTransferStatus.created" }
[ 16.8s] disk R0: one 4 KiB sector is now bad in superblock copy 0
[ 24.3s] client: lookup_transfers id=200;
           => No transfers were found.
[ 24.3s] R0 log | warning(superblock_quorums): quorum: checksum=183d3a73 parent=845870bb sequence=4 count=2 valid=true
[ 24.3s] R0 log | warning(superblock_quorums): quorum: checksum=8490f3b1 parent=183d3a73 sequence=5 count=1 valid=false
[ 24.3s] R0 log | warning(journal): 0: recover_slots: drop header view_range=1..1 view=2 op=6 checksum=ebda7a80
[ 25.7s] --- afterwards: R2 returns with its disk intact
[ 27.5s] client: lookup_transfers id=200;
           => No transfers were found.
```

- **Expected:** R0 refuses to run on 2 of 4 copies at step 2, as it did at step 1, and an acknowledged transfer stays in the cluster.
- **Observed:** R0 rejoins as a normal backup, and the acknowledged transfer is gone for good.

Controls on the same code, counting trials that lost the transfer:

| Control | Transfer lost |
|---|---|
| Only one of the two repair writes lost | 0/9 |
| Both repairs lost, but no bad sector later | 0/14, plus 1 inconclusive |
| Single-replica cluster | 0/15 |

The inconclusive trial never reached the experiment, because a view change happened during setup, before any fault. That batch ran alongside another one, and no batch run alone needed a retry, so load is the likely cause.

### Suggested fix

Read the copies back after the repair. The existing branch at `:1398-1401` then does its job.

```diff
             } else {
-                superblock.release(context);
+                // Read the copies back before we rely on them. A repair that did not reach the disk
+                // leaves us with less than a write quorum: one more fault could then bring back the
+                // parent superblock, and view/log_view would backtrack.
+                superblock.read_working(context, .verify);
             }
```

**Tested: yes.**
- **Transfers:** none was lost in 42 trials. R0 refused to start in all 23 cluster trials where both repairs were lost, and it started normally once the disk worked again.
- **Regression checks:** all 259 unit tests passed, as did 2240 superblock fuzzer seeds (each ran a startup repair) and 10 simulator seeds.

The fix has two limits:
- It cannot catch a disk that serves the lost data from its cache during the read-back.
- A replica with two unrepairable copies now stops at startup instead of at its next superblock write.

The simulated test storage never loses superblock writes (`src/testing/storage.zig:1170-1178`), so the existing fuzzers could not find this. Adding that fault would make a good regression test; I have not tried it.

**Reproduction test** · [unverified_superblock_repair.py](<repro/test_bugCR-D-51_unverified_superblock_repair.py>)

## Bug 43: One temporary disk write error stops the replica, and it stays down until something restarts it

**Prior report** · [#473](<https://github.com/tigerbeetle/tigerbeetle/issues/473>) · Partly reported

**Already known** · code comments say these write errors may be temporary, and the issue reports the `impossible write` panic for a full disk on Windows

**New here** · one temporary error stops a running replica and leaves its client unanswered, shown for all three errors, and the effect per deployment

**Likelihood** · Medium · One failed write at any moment is enough, but such a temporary error, possible for example on remote block storage, is not an everyday event.

**Limits** · The error came from a test file system; the recommended six-replica setup was not tested

**Location**: `src/storage.zig:432` (`EIO`), `src/storage.zig:449` (`ETIMEDOUT`), `src/storage.zig:461` (0 bytes)

### Impact

If one write to the data file fails once, the replica process aborts, even when the storage works again immediately. The client gets no answer until something outside TigerBeetle restarts the replica. No data was lost in any run.

| Deployment | Observed effect |
|---|---|
| One replica, nothing restarts it | Client unanswered for the 10 s observed, then served 3–10 s after a manual restart |
| One replica, restart settings of the project's systemd recipe | Unit stays `failed` with `NRestarts=0`; client unanswered |
| One replica, restarted 100 ms after the abort | Client served in 3.4 s instead of 0.65 s |
| Three replicas, one failed write | That replica stays down; client served in 2.6 s instead of 0.67 s |
| Three replicas, a later failed write on the other backup | Cluster stops serving until the replicas are restarted |

The recommended production setup, six replicas plus a supervisor, should limit a single error to one replica restart. That setup was not tested. The docs also say a single-replica cluster has no high availability.

### Trigger scenario

1. A replica runs on Linux in production mode. Its storage can return a temporary error, such as remote block storage, which `docs/operating/hardware.md:11` allows.
2. A client sends a request, and the replica writes it to its log.
3. That write fails once with `EIO` or `ETIMEDOUT`, or reports 0 bytes written. The next write would succeed.
4. The replica aborts, and the client keeps resending to a process that no longer exists.

Linux does pass `EIO` and `ETIMEDOUT` to applications. For 0 bytes, the only evidence found is the developers' comment that block devices "are known to exhibit this behavior in the wild".

### Root cause

`Storage.on_write` handles the result of every data file write and has no retry for these three results:

| Result | Path to the panic |
|---|---|
| `EIO` | Mapped to `error.InputOutput` (`src/stdx/io/linux.zig:764`), panics at `src/storage.zig:432` |
| `ETIMEDOUT` | Missing from the write error table, so it becomes `error.Unexpected` (`src/stdx/io/linux.zig:771`) and panics at `src/storage.zig:449` |
| 0 bytes | Panics at `src/storage.zig:461` |

Reads behave differently: a read that returns `EIO` is retried in smaller pieces (`src/storage.zig:278`), and the replica keeps running.

### Reproduction

The test runs an unmodified `tigerbeetle` binary built from `aea893f`, with TigerBeetle's own clients. The data file sits on a small FUSE filesystem, included in the test, that fails exactly one write and is otherwise healthy. No real faulty disk was used.

| Method | Reproduced |
|---|---|
| Public API | 1/1 |
| Public API | 13/13 |
| Public API | 3/3 |
| Public API | 13/13 |

The rows are in time order: a first attempt, a full run, an unmodified debug build, and the final run. Each 13-trial run has seven `EIO`, three `ETIMEDOUT` and three 0-byte trials. The `EIO` trials cover every zone the replica writes while running.

Command (30 s, about 23 GB of disk, no root):

```
timeout -k 10s 100s python3 /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-53_write_error_panic.py --workdir /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-53/run/final < /dev/null
```

Key output from the final run (`exit=-6` is `SIGABRT`):

```
[as described] control: no fault, one request
    failed operations=0, replica exit=None, client served=True in 0.65s; debits_posted=5 (expected 5)
[as described] fault: EIO on one wal_prepares write #1
    failed operations=1, replica exit=-6, client served=False (10s without a restart); after a restart=True in 4.57s; debits_posted=5 (expected 5)
    | 1798146365.757 FAULT write offset=4554752 size=4096 -> EIO
    | 1798146380.412 later write at the same offset=4554752 size=4096 -> 4096 bytes
    | thread 1889078 panic: latent sector error: no spare sectors to reallocate
[as described] fault: ETIMEDOUT on one wal_prepares write #1
    failed operations=1, replica exit=-6, client served=False (10s without a restart); after a restart=True in 8.87s; debits_posted=5 (expected 5)
    | 1798146365.905 FAULT write offset=4554752 size=4096 -> ETIMEDOUT
    | 1798146384.799 later write at the same offset=4554752 size=4096 -> 4096 bytes
    | 2026-12-24 21:06:05.905Z error(stdx): unexpected errno: write: code=110 name=TIMEDOUT
    | 2026-12-24 21:06:05.905Z error(storage): impossible write: offset=4554752 buffer.len=4096 error=Unexpected
    | thread 1889105 panic: impossible write
[as described] fault: 0 bytes on one wal_prepares write #1
    failed operations=1, replica exit=-6, client served=False (10s without a restart); after a restart=True in 8.45s; debits_posted=5 (expected 5)
    | 1798146365.740 FAULT write offset=4554752 size=4096 -> 0 bytes
    | 1798146384.270 later write at the same offset=4554752 size=4096 -> 4096 bytes
    | thread 1889087 panic: write operation returned 0 bytes written
[as described] contrast: EIO on one READ at startup
    failed operations=1, replica exit=None, client served=True in 0.67s; debits_posted=5 (expected 5)
[as described] recipe: EIO on one write, documented systemd restart settings
    failed operations=1, unit state after 10s: Restart=no Result=signal NRestarts=0 ActiveState=failed, client served=False
one failed write stopped the replica and blocked its client: 13/13 trials
```

**Expected:** the replica submits the write again and answers the request, as in the control.

**Observed:** it aborts. The same write succeeds after a restart with no repair. The debug build's stack traces name `src/storage.zig:432`, `:449` and `:461`, all in `on_write`.

### Suggested fix

- **Retry in `on_write`:** for these three results, submit the same buffer and offset again after a short delay, a limited number of times, then panic as today. `start_write` already continues partial writes this way (`src/storage.zig:478`).
- **Map `ETIMEDOUT`:** give it its own entry in the Linux write error table so it can be recognised.
- **Check late writes:** a write that timed out may still reach the disk after the retry.
- **Mitigation:** add `Restart=on-failure` to the systemd recipe.

The retry was not tested, and neither was the systemd option itself. Restarting the replica 100 ms after the abort was tested and restored service.

By reading only: `EAGAIN` on a write reaches the same panic at `:449`, while reads resubmit on it (`src/stdx/io/linux.zig:615`).

**Reproduction test** · [write_error_panic.py](<repro/test_bugCR-D-53_write_error_panic.py>)

## Bug 44: Two replicas stay disconnected, and the cluster can stop serving, when only the lower-numbered one cannot open connections

**Prior report** · [#74](<https://github.com/tigerbeetle/tigerbeetle/issues/74>) · Partly reported

**Already known** · a replica with an outdated address list never connects to a higher-numbered one that moved or was added, until it is restarted

**New here** · the pair also stays disconnected when all address lists are correct and only the lower-numbered replica cannot open connections, restarts do not help, and the cluster can stop serving

**Likelihood** · Medium · Needs a firewall or similar block in one direction only, and, with more than two replicas, the additional loss of another replica.

**Limits** · Tested with a one-way firewall rule; how common such networks are was not measured

**Location**: `src/message_bus.zig:335` (also `:509` and `:150`)

### Impact

While the lower-numbered replica of a pair cannot open connections to the higher-numbered one, the two have no link, even if the opposite direction is open. If the cluster needs that pair for a quorum, it stops: client requests neither complete nor fail. Retries and restarts do not help. The link comes back without a restart once the lower-numbered replica can connect.

| Cluster | Observed, with replica 0 as the one that cannot connect |
|---|---|
| 2 replicas | No request completes. If the block appears while the cluster is running, it keeps working until the open connection closes. |
| 3 replicas, 0 cannot reach 1 | Requests complete at first, but replica 0 is stuck in a view change. When replica 2 crashes, the cluster stops, although three replicas should survive one crash. |
| 6 replicas, 0 cannot reach any other | When the primary and one more replica crash, the cluster stops. `docs/operating/cluster.md:19-23` says six replicas survive this. |
| 6 replicas, 0 cannot reach 3 | No outage. After the same two crashes, failover took 12.8 to 19.4 s instead of 6.7 s. |

No lost or wrong data was observed. How common such networks are was not measured.

### Trigger scenario

1. Two replicas run with the same, correct `--addresses`: replica 0 on host `a`, replica 1 on host `b`.
2. `b` can open connections to `a`, but `a` cannot open connections to `b`. The test uses a one-way firewall rule. NAT in front of `b` should have the same effect, but was not tested.
3. Replica 0 keeps dialing replica 1 and fails. Replica 1 never dials.
4. A client sends a request and gets no reply.

If only replica 1 is blocked instead, everything works.

The already reported variant needs no firewall. A higher-numbered replica moves to a new address while the others keep running with the old list. The moved replica knows where the others are, but does not dial them.

### Root cause

Each pair of replicas shares one TCP connection, which carries messages in both directions. Only the lower-numbered replica opens it (`src/message_bus.zig:330-343`):

```zig
// Each replica is responsible for connecting to replicas that come
// after it in the configuration. This ensures that replicas never try
// to connect to each other at the same time.
.replica => |replica| replica + 1,
```

- **No fallback:** `connect_connection` asserts the same rule (`:509`). A failed attempt is retried (`:614-621`), but the other side never takes over.
- **The accepting side is not the obstacle:** `recv_update_peer` (`:716-771`) takes a connection from any replica. A higher-numbered one just never opens it.
- **No forwarding:** prepares (`src/vsr/replica.zig:8585-8613`) and view-change messages go directly to each replica. If one of the two is the primary, it cannot get the other's vote.
- **Known variant:** the address list is copied once at start (`:148-150`), so an outdated address stays in use until a restart.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 10/10 |
| Public API | 1/1 |
| Public API | 1/1 |
| Public API | 0/4 |

Rows from top to bottom:

1. One-way block in a cluster that needs the pair: 6 trials with 2 replicas, 3 with 3 replicas, 1 with 6 replicas.
2. The same with 2 replicas, production settings and data files on disk.
3. The already reported variant: replica 2 of 3 moved to a new address, then replica 1 crashed.
4. One blocked pair among 6 replicas. The link stays down, but the other replicas are enough for a quorum.

A trial counts as reproduced if the client had no reply by the end of the window. The window is 45 s, or 66 s in the trial that drops packets instead of refusing them.

Test: `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-54_one_way_dial.py`

It runs an unmodified binary of commit `aea893f0298328321d57015d84717082358c2d2d` (0.18.2-2, also the head of `main` on 2026-12-24). Each replica has its own network namespace and address, and the test uses only `tigerbeetle format`, `start` and `repl`. The block is one rule on the host of replica 1:

```
iptables -A INPUT -p tcp --syn -s 10.54.0.10 -j REJECT --reject-with tcp-reset
```

Command of the main run (about 80 s; `--output` must be a new directory):

```
cd /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro
timeout -k 10s 5m python3 test_bugCR-D-54_one_way_dial.py --output /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-54/runs/main </dev/null
```

Decisive output (excerpt):

```
scenario              expected  no reply  reply after       waited       links between replicas (at the end)
pair-lower-blocked    no reply  3/3       - - -             45s 45s 45s  none
pair-higher-blocked   reply     0/3       1.3s 1.3s 1.3s    - - -        r0->r1
```
```
  pair-lower-blocked-0, replicas alive: 0 1
    r0->r1: port of the replica refused; echo server refused; the replica dialed 94 times
    r1->r0: port of the replica connected; echo server connected, 1024 KiB sent and 1024 KiB received; the replica dialed 0 times
    replica 0 logged 95 connect errors
    reply 2.7s after the rule was removed, then links: r0->r1
```
```
REPRODUCED: each trial has the expected outcome
```

The `r1->r0` line shows the bug: that direction was open the whole time, yet replica 1 dialed 0 times. The expected behavior is a reply within about 1.3 s, as in the mirror image `pair-higher-blocked`.

Controls, not in the table:

- **Mirror image (only the higher-numbered replica is blocked):** 7 of 7 replied, in 0.7 to 1.3 s with 2 or 3 replicas and in 6.7 s with 6. With production settings, 1 of 1 replied in 1.4 s.
- **No rule:** 2 of 2 replied, in 0.7 and 1.3 s.
- **Replica 0 moves instead of replica 2:** replied in 2.7 s.
- **Rule removed afterwards:** every blocked trial then got its reply within 0.2 to 10.5 s, without a restart.

### Suggested fix

None of this was built or tested.

- **Code:** let a replica also dial a lower-numbered peer that has had no connection for a few seconds.
  - This changes `tick_connect` (`:330`), the assertion at `:509`, and the loop at `:366` that frees slots only for preceding replicas.
  - It also needs a rule for simultaneous connections, such as keeping the one dialed by the lower-numbered replica.
  - It should also reconnect a replica that moved.
- **If the rule stays:** document that each replica must be able to connect to all replicas after it in `--addresses`. Also log a warning on the higher-numbered replica when a lower-numbered one has not connected. Today it logs only `heartbeat lost`.
- **Workaround, based on the controls:** allow connections from every lower-numbered host to every higher-numbered one. In a new cluster, give the lowest number to a host that can only dial out.

**Reproduction test** · [one_way_dial.py](<repro/test_bugCR-D-54_one_way_dial.py>)

## Bug 45: Windows: a replica panics when it reads a bad sector in its data file, instead of repairing the sector from another replica

**Likelihood** · Medium · Needs a replica running on Windows, which is not supported for production, and one unreadable sector in its data file at any time.

**Limits** · Run under Wine with simulated read errors, not on real Windows or a failing disk

**Location**: `src/stdx/io/windows.zig:932` (panic raised at `src/storage.zig:350`)

### Impact

One unreadable 4 KiB sector stops a Windows replica with `panic: impossible read`. On Linux, the same sector is repaired from another replica while the process keeps running.

- **Restarting doesn't fix it.** The replica never rewrites the sector, so it dies each time it reads it. If startup or log replay needs that sector, every start fails until an operator steps in.
- **Idle replicas are affected too.** The background scrubber reads blocks to find bad sectors early. On Windows, finding one kills the process.
- **The cluster loses its spare.** By design, two healthy replicas of three can still commit. With a second replica down, client requests got no reply within 20 s.

I saw no data loss. Upstream releases Windows binaries but supports only Linux in production (`docs/internals/HACKING.md:5-6`), which limits the severity.

### Trigger scenario

1. A three-replica cluster runs `tigerbeetle.exe`.
2. One sector of a replica's data file becomes unreadable.
3. The replica reads that sector at startup, while committing a request, or during background scrubbing.
4. The process exits.

### Root cause

- `do_file_io` (`src/stdx/io/windows.zig:924-933`) has no case for device read errors. `ERROR_CRC` (23), the Windows code for a bad sector, becomes `error.Unexpected`.
- `Storage.on_read` panics on `error.Unexpected` (`src/storage.zig:336-351`). Only `error.InputOutput` starts the repair path (`src/storage.zig:278-334`), and Windows reads never return it.
- Linux and macOS map `EIO` to `error.InputOutput` (`src/stdx/io/linux.zig:625`, `src/stdx/io/darwin.zig:634`).

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 30/30 |

The count is replica starts that read the bad sector: 15 in each of two full runs, on separately built binaries and data files. This is Level 0: ordinary TigerBeetle commands, unmodified source and no timing help.

```
python3 repro/test_bugCR-D-55_windows_bad_sector.py
```

The real Windows binary runs under Wine, on a filesystem that fails reads of one chosen sector and heals it when it is overwritten. Replica 1 is stopped, replica 0 is healthy and replica 2 has the bad sector.

| Where the bad sector is | Windows | Linux, same data files | Windows with the fix |
|---|---|---|---|
| Log entry replayed at startup | 3 of 3 starts died | repaired | repaired |
| Index block read by a transfer | 3 of 3 starts died | repaired | repaired |
| Block read only by the scrubber, no clients | died | repaired | repaired |
| Superblock (first copy) | died | starts normally | not run |
| Log headers | died | starts normally | not run |

The first row also died 3 of 3 with a debug build and 3 of 3 with unmodified Wine, which completes the 15.

Windows, debug build:
```
replica2.start1: error.Unexpected: GetLastError(23): CRC
replica2.start1: 2026-12-24 22:52:53.821Z error(storage): impossible read: offset=1027964928 buffer.len=1048576 error=Unexpected
replica2.start1: thread 384 panic: impossible read
filesystem:      3 failed reads, 0 rewrites of the bad sector
```

Linux, same sector, which is the documented behaviour:
```
replica2.start1: 2026-12-24 22:52:50.344Z warning(storage): latent sector error: offset=1027964928, zeroing sector...
replica2.start1: 2026-12-24 22:52:50.479Z info(main): 2: cluster=0: listening on 127.0.0.1:60871
filesystem:      22:52:51.837Z HEAL  write file=0_2.tigerbeetle offset=1027964928 size=4096 (bad sector at 1027964928 remapped)
```

**Controls:** 0 of 6 died in each run. They are the five Linux cases above and a Windows cluster with no bad sector.

**Not tested on real Windows or a failing disk.** There are two differences:
- **Error code:** unmodified Wine reports error 21 for a failed read. Most cases use a copy with one constant changed to report 23, as Windows does. Both die.
- **Delivery:** Wine fails the read immediately, while Windows normally reports the failure later. A small probe under Wine showed the later path also yields error 23, and it reaches the same switch.

### Suggested fix

```zig
 .HANDLE_EOF => return 0,
+// The device could not transfer some sectors (an internal CRC or hardware failure).
+// Linux and Darwin report this as EIO; Storage repairs it like a checksum failure.
+.CRC, .SECTOR_NOT_FOUND, .IO_DEVICE => error.InputOutput,
 else => |err| return os.windows.unexpectedError(err),
```

I tested this: 0 of 3 patched starts died in each run, and the lost sector was restored from replica 0. Only `.CRC` was exercised; the other two codes come from Microsoft's driver source.

**Reproduction test** · [windows_bad_sector.py](<repro/test_bugCR-D-55_windows_bad_sector.py>)

## Bug 46: macOS: a replica aborts when the StatsD host it sends metrics to is offline

**Prior report** · [#3335](<https://github.com/tigerbeetle/tigerbeetle/pull/3335>) · Partly reported

**Already known** · sending on a socket can fail with `NetworkUnreachable`, and treating that as `unreachable` was wrong, fixed for the Linux `send_now` only

**New here** · the macOS `IO.send` still does it, and an offline StatsD host aborts a macOS replica

**Likelihood** · Low · Needs a macOS replica, which is not meant for production, with metrics sent to another machine against the documented advice, and that machine offline for about a minute.

**Limits** · Run on Apple's open-source kernel in a virtual machine, not on Apple hardware

**Location**: src/stdx/io/darwin.zig:726

### Impact

A macOS replica started with `--statsd=<IP>:<port>` panics and exits with SIGABRT (status 134) when that host is offline.

**Observed**
- Clients that were being served get `ConnectionRefused`.
- The replica does not recover by itself. Restarted while the host was still offline, it aborted again.
- The data file stayed usable: later starts from the same file worked.

**Limits**
- Only macOS is affected. The project describes production deployments as Linux.
- `--statsd` must point to another machine. The documentation recommends a local agent (`127.0.0.1:8125`), and that setup survived with no agent listening.
- Replica and client TCP connections are not affected. In five kernel probes of TCP connections losing the network, `send` never returned an error that aborts.

**Conditional, not run:** macOS replicas that share one StatsD host would probably all abort at about the same time.

### Trigger scenario

1. On macOS, start a replica with `--statsd=<IP>:8125`, where the IP is a machine on the local network.
2. That machine is off, or goes off while the replica is running.
3. The replica sends metrics every 10 seconds, and the kernel's ARP requests for the machine go unanswered.
4. The kernel fails the next `send` with `EHOSTUNREACH`, and the replica aborts.

| StatsD host | Abort, measured from when the replica starts serving |
|---|---|
| Offline from the start | 68–72 s |
| Switched off after receiving metrics | 185–243 s |

### Root cause

- The metrics socket is a connected UDP socket (`src/trace/statsd.zig:147`), and metrics go out through `IO.send` (`src/trace/statsd.zig:325`).
- `src/stdx/posix.zig:1058-1059` maps `EHOSTUNREACH` and `ENETUNREACH` to `error.NetworkUnreachable`.
- `src/stdx/io/darwin.zig:726` maps that error to `unreachable`. Release builds use ReleaseSafe, so this is a panic.
- `StatsD.send_callback` (`src/trace/statsd.zig:342-346`) is written to count send errors and carry on, but the process dies before it is called.
- The Linux `IO.send` passes unknown send errors to the callback.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 7/7 |
| Public API | 6/6 |
| Public API | 3/3 |
| Public API | 0/1 |

Rows, in order:
1. **Final run of the script:** 4 trials with the host offline from the start, 3 with it switched off later.
2. **First run of the script:** its log says 6/7 because one guest never reached a shell, so no replica was started there.
3. **Manual session:** two release-build runs and one debug-build run.
4. **A different trigger:** unplugging the replica's own network cable. The replica survives, because that error (`EADDRNOTAVAIL`) is handled.

**Method:** Level 0. The unmodified release build of commit aea893f, run through its normal command line on Apple's open-source XNU kernel (Darwin 25.5.0, xnu-12377.121.6) in QEMU with the PureDarwin userland. Nothing in TigerBeetle, the kernel or the error path is patched or mocked. The test only decides whether the StatsD host answers the network. It has not been run on Apple hardware or on arm64.

Test: `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-56_statsd_host_offline_abort.py`

```
timeout -k 10s 13m python3 -I /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-56_statsd_host_offline_abort.py
```

Output of one trial, shortened:

```
######## offline-1: tigerbeetle, --statsd=192.168.7.77:8125, StatsD host off -> ABORTED
  ARP requests for the StatsD host: 5, answered: 0
  COMMAND /tb/tigerbeetle start --addresses=127.0.0.1:3000 --development --statsd=192.168.7.77:8125 /Volumes/TBDATA/0_0.tigerbeetle
  CLIENT before: 'lookup_accounts id=1;' answered
  REPLICA-EXIT status=134, 69 s after it started serving
  CLIENT after: 'lookup_accounts id=1;' NOT answered within 20 s (exit 124): on_connect: error to=0 error.ConnectionRefused
  LOG thread 425 panic: attempt to unwrap error: NetworkUnreachable
```

Summary of the final run:

```
unmodified build, StatsD host offline: aborted 7/7
unmodified build, controls:            alive   3/3
patched build, StatsD host offline:    alive   2/2
```

The proof is the `panic: attempt to unwrap error: NetworkUnreachable` line together with `status=134`. Line 726 is the only place in the macOS build that treats this error as unreachable. The debug build's stack trace also shows `posix.sendto` called from `io.darwin.IO.send`.

**Expected:** the replica counts the failed packets and keeps serving, as the patched build does.

**Controls (unmodified build):** all three stayed up and answered the client for at least 261 s: StatsD host online, `127.0.0.1:8125` with no agent, and no `--statsd`.

**On a Mac (not run there):** start a replica with `--statsd=<unused address on your LAN>:8125` and wait about a minute.

### Suggested fix

Remove the `error.NetworkUnreachable => unreachable` arm at `src/stdx/io/darwin.zig:726`, so the error reaches the callback.

The tested patch also passes on `AddressNotAvailable` and `SocketNotConnected` (lines 727–728), because an address or connection can also go away after `connect`. Neither of those two errors was seen reaching these arms.

The patch was tested: with the host offline, the patched release build stayed up and kept answering in 4 of 4 trials. The unit tests were not run with it. Patch: `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-56/suggested-fix.patch`

**Workaround:** run the StatsD agent on the same machine and use `127.0.0.1`.

**Reproduction test** · [statsd_host_offline_abort.py](<repro/test_bugCR-D-56_statsd_host_offline_abort.py>)

## Bug 47: Replicas of a new cluster panic at op 960 or at the first automatic upgrade if their data files were formatted by different releases

**Prior report** · [#2767](<https://github.com/tigerbeetle/tigerbeetle/issues/2767>) · Partly reported

**Already known** · a node that is reformatted with a newer release than its running cluster can panic in `replica.zig/open` or `replica.zig/sync_superblock_update_finish`

**New here** · a brand-new cluster whose data files were formatted by different releases accepts writes, then panics at op 960 or at its first automatic upgrade, which can stop the whole cluster

**Likelihood** · Medium · Needs the machines of a new cluster to format their data files with different releases, which can happen when a release appears during setup; normal traffic does the rest.

**Limits** · Clusters that did not recover were watched for less than a minute

**Location**: src/tigerbeetle/main.zig:297

### Impact

Replicas abort with SIGABRT, usually again after each restart. Nothing warns the operator, and the cluster accepts writes first. The effect depends on which data file differs (shown in bold):

| Formatted by (replicas 0, 1, 2) | Observed effect | Observed recovery |
|---|---|---|
| 0.18.1, **0.18.2**, 0.18.1 (odd file on the first primary) | Replicas 0 and 2 panic at op 960. The client gets no reply after 956 requests. | In 18 of 25 such clusters a view change ended the outage after 18 to 35 s. The other 7 did not reply within 45 s, and stopping replica 1 ended it. |
| 0.18.0, 0.18.1, 0.18.2 | Replicas 0 and 2 panic at op 960. Existing and new clients get no reply. | None in 35 s. No two replicas share a root checkpoint, so op 960 cannot reach a quorum. |
| 0.18.2, **0.18.1**, 0.18.2, all machines running 0.18.2 | Replicas 0 and 2 panic when the automatic upgrade starts, here after 50 transfers. | None in 37 s, including after replica 1 was stopped. The upgrade is in their logs and fails again after restarts. |
| 0.18.1, 0.18.1, **0.18.2** (odd backup, newer) | Replica 2 panics at op 960. The other two keep serving. | Its data file can never be opened again. |
| 0.18.2, 0.18.2, **0.18.1** (odd backup, older) | Replica 2 panics at op 960, or earlier in `on_repair`. The other two keep serving. | State sync repaired it in the run that went past op 2879. |

Where service resumed with an odd first primary, account balances matched the acknowledged transfers. I saw no lost writes.

### Trigger scenario

1. Three machines are set up for a new cluster. A release comes out in between, so one machine has 0.18.2 and the others have 0.18.1. The install page links to the latest release, and the docs only require `--cluster` and `--replica-count` to match.
2. Each machine runs `tigerbeetle format` and `tigerbeetle start` with its own binary.
3. Clients send requests, and the cluster accepts them.
4. The primary prepares op 960. Every replica whose file came from another release panics, is restarted by its supervisor, and typically panics again.

No crash, fault or special timing is needed. In the variant, all machines get the newest binary before op 960. The cluster then starts its automatic upgrade, and replicas already on that release panic.

### Root cause

- **Different root checkpoints:** `format` stores the release of the running binary in the root checkpoint (`src/tigerbeetle/main.zig:297`, `src/vsr/superblock.zig:189`). The checkpoint id is a checksum that covers this release (`src/vsr/superblock.zig:444-446`).
- **Hidden until op 960:** up to op 959, prepares carry the id of the root's parent, which is 0 on every replica. From op 960 on, the primary stamps the id of its own root checkpoint (`src/vsr/replica.zig:7429-7432`). A backup with a different root panics in `on_prepare` (`src/vsr/replica.zig:2176-2197`).
- **Missing check:** pings carry the checkpoint id every second (`src/vsr/replica.zig:3611`), but `on_ping` never compares it (`src/vsr/replica.zig:1845-1892`).
- **Upgrade variant:** `execute_op_upgrade` assumes that a replica already on the target release has passed a checkpoint. It unwraps `trigger_for_checkpoint(0)`, which is `null` (`src/vsr/replica.zig:5701-5706`, `src/vsr.zig:1682-1683`).
- **Two more assertions fail for the same reason:**
  - `on_repair` (`src/vsr/replica.zig:2499`), when an older replica receives an operation created by a newer primary.
  - `open` (`src/vsr/replica.zig:745`), for the newer file after state sync.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 8/8 |
| Public API | 8/8 |
| Public API | 4/5 |
| Public API | 32/32 |
| Public API | 29/42 |

A trial is one cluster with mixed data files. It counts when at least one replica panicked because of the mismatch. The rows are, in order:
1. the test as delivered
2. eight more clusters to measure the outage
3. production flags with Direct I/O
4. earlier versions of the test, plus one run with an empty download cache
5. exploration, including debug builds

None of the 14 misses got as far as op 960: too few requests, or no client traffic at all.

The test uses the official release binaries and the official Python client, and restarts replicas that exit. It patches no source, injects no state and controls no timing. `--commit-binary` adds two scenarios with a release build of commit `aea893f0`; in `commit_majority` the panicking replicas run that build.

```
python3 /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-58_mixed_format_release.py --cache /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-58/bin --logs /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-58/logs/main --commit-binary /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/confirmation/CR-D-58/build/out/bin/tigerbeetle
```

Without options, it downloads what it needs. Excerpts from the recorded run (59 s, exit status 0):

```
== odd_primary_2
   formatted by 0.18.1+6966f63, 0.18.2+45b27ba, 0.18.1+6966f63; running 0.18.1+6966f63, 0.18.2+45b27ba, 0.18.1+6966f63
   client: 956 transfers acknowledged, then no reply for 45.0 s (gave up)
   replica 0: exited 8 times, {'checkpoint diverged': 8}
              on_prepare: checkpoint diverged (op=960 expect=fff2fb015efaa02bfa6256872bb1b88e received=2bf1732c02ee4b03b93aa293df9c335b from=1)
              earlier warnings about releases or checkpoints: 0
```
```
== auto_upgrade
   client: 50 transfers acknowledged, balance 50
   after the automatic upgrade starts: 0 acknowledged, no reply for 12.0 s
   operator stops replica 1: 0 acknowledged, no reply for 25.0 s
   replica 0: exited 14 times, first after 8.0 s, 10 times without replica 1; {'attempt to use null value': 14}
   replica 2: exited 8 times, first after 8.0 s, 1 times without replica 1; {'attempt to use null value': 8}
```
```
== commit_majority
   formatted by 0.18.3+aea893f, 0.18.2+45b27ba, 0.18.3+aea893f; running 0.18.3+aea893f, 0.18.2+45b27ba, 0.18.3+aea893f
   client: 956 transfers acknowledged, then no reply for 24.8 s, then the rest acknowledged by a new primary
   replica 0: exited 3 times, {'checkpoint diverged': 3}
              on_prepare: checkpoint diverged (op=960 expect=f7e3024f5c1706d792d42bcf7c0d4857 received=9c722cf1575afa66ee6cf48b2a0008d2 from=1)
```
```
mixed-format clusters that failed as described: 8/8
of these, clusters that served clients again without an operator: 4
control clusters that stayed healthy: 2/2
exit status 0
```

**Expected:** the cluster reports the mismatch when the replicas first connect, or keeps working.

**Controls:** when 0.18.1 formatted all files, clusters stayed healthy with mixed binaries and through an automatic upgrade to 0.18.2. Each acknowledged 2500 transfers with no exits. So the release that formatted the files matters, not the mix of binaries.

### Suggested fix

1. **Compare `checkpoint_id` in `on_ping`** when both replicas are at the same checkpoint op, and stop with a message that names the release. Do this before sending the pong: without pongs, a mismatched primary cannot synchronize its clock and drops client requests.
2. **Document the rule** on the deployment page and in the `format` help: all data files of a new cluster must be formatted by the same release. Until a fix ships, this is also the workaround.

I tested the first change in a private clone (`confirmation/CR-D-58/fix/on_ping_check.patch`):
- All 9 mixed clusters reported the mismatch within 5 s of starting.
- The 3 clusters without a matching majority acknowledged nothing.
- In 5 of the 6 clusters with a matching majority, that pair served all 4000 transfers. In the sixth, one of the pair kept failing another assertion, and nothing was acknowledged.
- Three control clusters stayed healthy, and 16 simulator seeds passed.

The check makes the failure early and explained. It does not make the odd data file usable.

**Reproduction test** · [mixed_format_release.py](<repro/test_bugCR-D-58_mixed_format_release.py>)

## Bug 48: The simulator aborts instead of reporting a stuck cluster when no remaining replica knows the header of a lost log entry

**Prior report** · [#3078](<https://github.com/tigerbeetle/tigerbeetle/pull/3078>) · Partly reported

**Already known** · the same diagnosis aborted on a missing header when it chose an already truncated entry as the log head, and on two different versions of a header, both fixed

**New here** · it still aborts, at another check, when the entry is really lost and no remaining replica knows its header

**Likelihood** · Low · Needs a particular sequence of simulated faults: a partition, an unreadable log entry on one replica, and the permanent loss of another that still has it.

**Limits** · Needed a modified simulator that chose when its faults happen; unmodified runs never showed it

**Location**: src/vopr.zig:1102

### Impact

A simulator (VOPR) run that should pass aborts instead. When storage faults destroy a log entry and the cluster is rightly stuck, the simulator should log `no liveness, op=N is not available in core` and pass. Instead it panics with `reached unreachable code` and exits with SIGABRT (134).

- **Who is affected:** only people who run the simulator. Servers and stored data are not affected.
- **Cost:** a false alarm that is hard to recognise. In release builds the stack trace names an unrelated line, `std/posix.zig:685:13 ... in main`. CI runs the simulator in release mode with the commit hash as the seed (`build.zig:678-688`), so a commit whose seed reaches this state would fail CI.
- **How often:** rarely. It did not appear in 609 finished runs of the unmodified simulator. It was reproduced by choosing when the simulator's own random faults happen. A given seed always gives the same result.

### Trigger scenario

Both sequences need three replicas A (primary), B and C, and no replica that was reformatted.

**Corrupt sector (aborts with the default limits)**
1. C is partitioned away and never receives entry X.
2. A and B store X, and A commits it. The disk corrupts X on B. B and C do not know yet that X is committed.
3. B crashes, restarts and finds X unreadable. Later entries are intact.
4. A crashes, and the client still receives its last reply. All requests are now answered, so the simulator picks the replicas that must recover: B and C. A stays down for good.
5. B and C cannot finish a view change. After 10,000,000 ticks the simulator diagnoses the cluster and aborts.

**Torn writes (aborts only with a shorter `--ticks-max-requests`)**
1. C is partitioned away as above.
2. B crashes while it writes X, with X+1 already on disk. After its restart X is unreadable.
3. A crashes while it writes the end of its log. It restarts in `recovering_head`, where it takes no part in view changes.
4. B and C cannot finish a view change.

One power loss of the whole cluster is not enough. The simulator lets a restarting replica see its torn writes only while enough other replicas are up (`src/vopr.zig:1567-1595`).

### Root cause

The diagnosis assumes that only a reformatted replica can leave an uncommitted entry without a known header (`src/vopr.zig:1096-1102`):

```zig
if (uncommitted_headers[op % pipeline_max] == null) {
    // We can only be missing an uncommitted *header* (and be unable to nack it)
    // if at least one replica was reformatted.
    var core_replicas = simulator.core.iterate();
    while (core_replicas.next()) |replica| {
        if (simulator.replica_reformats.is_set(replica)) break;
    } else unreachable;
```

An unreadable log entry has the same effect:

- On restart, the journal drops the header of a corrupt entry and marks its slot faulty (`src/vsr/journal.zig:1538-1542`).
- A replica with a faulty slot must not say that it never had the entry (`src/vsr/replica.zig:8877-8880`). So B neither presents X nor rejects it.
- Only C rejects X, but two rejections are needed with three replicas. The view change waits forever (`src/vsr/replica.zig:11991-12005`), which is correct because X may have been committed.
- The diagnosis does not ask replicas that are down for good or in `recovering_head` (`src/vopr.zig:988-1008`). It finds no header and no reformatted replica, and reaches `unreachable`.

### Reproduction

| Method | Reproduced |
|---|---|
| Public API | 0/21 |
| Public API | 0/136 |
| Public API | 0/452 |
| Controlled timing | 1/4 |
| Controlled timing | 0/4 |
| Controlled timing | 0/5 |
| Controlled timing | 5/7 |
| Controlled timing | 4/10 |
| Controlled timing | 0/9 |

Rows from top to bottom:
- **Rows 1-3:** unmodified simulator with default limits, then `--ticks-max-requests=800000 --ticks-max-convergence=100000`, then `--ticks-max-requests=20000 --ticks-max-convergence=1000000`. 18 runs that hit a wall-clock limit are not counted.
- **Rows 4-6:** corrupt-sector sequence with `--ticks-max-convergence=300000`, seeds 20000-25784, 1-4179 and 50000-54530.
- **Rows 7-8:** torn-write sequence with `--ticks-max-requests=20000 --ticks-max-convergence=300000`, seeds 1-2289 and 3000-7137.
- **Row 9:** the nine panicking torn-write seeds again, with default limits. A later random crash changed the state each time: seven runs recovered, and two were reported normally because a replica had been reformatted.

For controlled timing, a trial is a run in which the whole sequence completed. Most seeds never get that far, because their random choices do not fit.

**Test:** `/mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-60_lost_op_aborts_diagnosis.py`, which uses `test_bugCR-D-60_schedule.zig` from the same folder.

**Command** (exit status 0; about 4 minutes with a fresh build):

```
timeout -k 10s 9m python3 -B /mnt/run/specular-home/runs/tigerbeetle-opus56/tigerbeetle/.specular-output/repro/test_bugCR-D-60_lost_op_aborts_diagnosis.py --work /mnt/run/tmp/crd60/final2 < /dev/null
```

**Method:** controlled timing. The schedule only chooses the ticks at which the simulator's own crashes, restarts, partitions, client requests and packet losses happen. Torn and corrupt sectors, the reformat chance, the restart rule and the choice of the surviving replicas stay random.

**Source modification:** in a private clone, seven existing lines of `src/vopr.zig` are extended to call the added schedule file. Everything after `main()`, including the diagnosis, is identical to the original, and the test checks this.

**Observed**, corrupt-sector sequence with default limits:

```
[ok] corrupt: affected      seed=23469  exit=134    95s  aborted (SIGABRT): panic: reached unreachable code
       | schedule: tick=27091 replica 0 is up again: op=116 is unreadable, op=118 is intact; the last reply is in flight
       | schedule: tick=27091 crash replica 1
       | schedule: tick=27091 from here on nothing is controlled
       | liveness mode ends: core=111101 reformatted replicas=0
       | liveness mode ends: replica=0 status=view_change view=19659 log_view=13 op=118 commit_max=114; op=116: header unknown, slot faulty
       | liveness mode ends: replica=1 down
       | liveness mode ends: replica=2 status=view_change view=19659 log_view=13 op=113 commit_max=113; op=116: header unknown, slot not faulty
[ok] corrupt: location      seed=23469  exit=134    18s  vopr.zig:1102:28 in core_missing_prepare <- vopr.zig:879:54 in cluster_recoverable <- vopr.zig:355:50 in main
```

**Expected**, same seed with the fix below:

```
[ok] corrupt: fixed         seed=23469  exit=0      96s  no liveness, op=116 is not available in core; PASSED (10027113 ticks)
```

**Controls:**

```
[ok] control: no schedule   seed=23469  exit=0       4s  PASSED (23988 ticks)
[ok] control: header known  seed=1911   exit=0      23s  no liveness, op=14 is not available in core; PASSED (1024048 ticks)
[ok] control: op committed  seed=24702  exit=0      24s  no liveness, op=125 is not available in core; PASSED (1017098 ticks)
```

The last two clusters also get stuck after the same events. The diagnosis works there because a remaining replica still knows the header, or knows that the entry is committed.

### Suggested fix

Accept a faulty log slot as an explanation, next to a reformatted replica:

```zig
// We can only be missing an uncommitted *header* (and be unable to nack it)
// if at least one replica was reformatted, or if its WAL slot is faulty (e.g.
// a write torn by a crash, or a corrupt sector).
var core_replicas = simulator.core.iterate();
while (core_replicas.next()) |replica| {
    if (simulator.replica_reformats.is_set(replica)) break;
    const journal = &simulator.cluster.replicas[replica].journal;
    if (journal.faulty.bit(journal.slot_for_op(op))) break;
} else unreachable;
```

Tested: with this change all ten panicking seeds log the lost entry and pass. It only adds another way out of the loop, so runs that do not reach `unreachable` today behave as before.

**Reproduction test** · [lost_op_aborts_diagnosis.py](<repro/test_bugCR-D-60_lost_op_aborts_diagnosis.py>)

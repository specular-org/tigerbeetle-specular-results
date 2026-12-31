# tigerbeetle — 48 confirmed bugs

**14 newly identified · 33 partially known · 1 reported upstream but unfixed**

19 Critical · 21 High · 7 Medium · 1 Low

Power loss, crashes, disk errors, network partitions and upgrades can leave a TigerBeetle cluster without a primary, crash replicas or keep them from starting, and in some cases erase transfers that clients saw acknowledged. Client applications can hang or abort when they are evicted, closed or out of system resources, and rebuilding a cluster from its append-only log can fail or silently lose transfers.

## Newly identified bugs

| ID | Severity | Likelihood | Finding | Reproduction |
|---|---|---|---|---|
| [Bug 13](confirmed-bugs.md#bug-13-pending-transfers-expire-early-and-cluster-timestamps-stay-wrong-when-the-primarys-wall-clock-is-ahead) | Critical | Medium | Pending transfers expire early and timestamps stay wrong when the primary's clock is ahead | [Public API](<repro/test_bugMC-13_pulse_clock.py>) |
| [Bug 25](confirmed-bugs.md#bug-25-aof-recover-silently-loses-or-alters-acknowledged-transfers-that-relied-on-a-pending-transfer-having-expired) | Critical | Medium | Recovery from the experimental append-only log silently loses or alters transfers that relied on an expired pending transfer | [Public API](<repro/test_bugCR-D-27_aof_recover_skips_expiry.py>) |
| [Bug 6](confirmed-bugs.md#bug-6-an-acknowledged-transfer-disappears-when-tigerbeetle-recover-rebuilds-a-replica-in-a-lower-view-than-one-its-lost-predecessor-had-already-voted-for) | Critical | Low | Rebuilding a lost replica can erase an acknowledged transfer in clusters of five or six replicas | [Controlled timing](<repro/test_bugMC-6_recover_forgotten_vote.py>) |
| [Bug 27](confirmed-bugs.md#bug-27-aof-merge-drops-all-later-entries-of-a-file-after-one-damaged-size-field-and-exits-with-code-0) | Critical | Low | Merging experimental append-only logs silently drops all entries after one damaged size field | [Public API](<repro/test_bugCR-D-29_aof_merge_drops_tail.py>) |
| [Bug 29](confirmed-bugs.md#bug-29-a-running-replica-aborts-when-the-file-at-its-binary-path-is-64-mib-or-larger-instead-of-rejecting-it) | Critical | Low | A running replica aborts when its binary is replaced by a file of 64 MiB or more | [Public API](<repro/test_bugCR-D-31_oversized_binary_aborts_replica.py>) |
| [Bug 42](confirmed-bugs.md#bug-42-acknowledged-transfers-can-be-lost-after-a-replica-restarts-and-its-superblock-repair-writes-silently-fail) | Critical | Low | Acknowledged transfers can be lost after a replica restarts and its disk silently drops the repair writes | [State injection](<repro/test_bugCR-D-51_unverified_superblock_repair.py>) |
| [Bug 30](confirmed-bugs.md#bug-30-after-a-client-is-evicted-queued-requests-never-complete-and-the-next-request-aborts-the-application) | High | Medium | After a client is evicted, its queued requests hang and the next one aborts the application | [Public API](<repro/test_bugCR-D-32_evicted_client.py>) |
| [Bug 31](confirmed-bugs.md#bug-31-tb_client_deinit-hangs-forever-when-a-client-is-closed-while-its-io-thread-is-picking-up-a-request) | High | Medium | Closing a client while a request is being picked up can hang forever | [Public API](<repro/test_bugCR-D-33_JavaClient.java>) |
| [Bug 33](confirmed-bugs.md#bug-33-the-client-aborts-its-host-process-when-it-cannot-create-a-socket-for-example-when-the-application-is-out-of-file-descriptors) | High | Medium | The client aborts its application when it cannot open a socket, for example when out of file descriptors | [Public API](<repro/test_bugCR-D-35_socket_failure_aborts_client.py>) |
| [Bug 45](confirmed-bugs.md#bug-45-windows-a-replica-panics-when-it-reads-a-bad-sector-in-its-data-file-instead-of-repairing-the-sector-from-another-replica) | High | Medium | On Windows, a replica crashes on a bad disk sector instead of repairing it from another replica | [Public API](<repro/test_bugCR-D-55_windows_bad_sector.py>) |
| [Bug 8](confirmed-bugs.md#bug-8-client-waits-forever-for-its-reply-because-one-unobtainable-reply-in-a-lower-slot-blocks-the-repair-of-all-other-client-replies) | High | Low | One damaged stored reply can keep an unrelated client waiting forever for its own | [State injection](<repro/test_bugMC-8_reply_repair_blocked.py>) |
| [Bug 21](confirmed-bugs.md#bug-21-a-replica-that-state-syncs-to-a-checkpoint-equal-to-its-newest-logged-op-panics-on-every-later-start-even-after-a-routine-upgrade) | High | Low | A replica that syncs to a checkpoint equal to its newest log entry crashes on every later start | [Public API](<repro/test_bugCR-D-12_sync_head_checkpoint.py>) |
| [Bug 41](confirmed-bugs.md#bug-41-a-replica-with-a-slow-disk-panics-while-serving-a-restarted-peer-because-its-message-pool-counts-one-connection-fewer-than-its-message-bus) | High | Low | A replica with a slow disk can crash while serving a restarted peer in a two-replica cluster | [Controlled timing](<repro/test_bugCR-D-50_message_pool_exhaustion.zig>) |
| [Bug 37](confirmed-bugs.md#bug-37-the-simulator-reports-a-stuck-cluster-as-passed-when-it-takes-a-client-reply-for-lost-that-the-core-replicas-still-have) | Medium | Medium | The simulator can report a stuck cluster as passed when it wrongly takes a client reply for lost | [Public API](<repro/test_bugCR-D-39_false_lost_reply.sh>) |

## Partially known bugs

| ID | Severity | Likelihood | Finding | Reproduction | Prior report |
|---|---|---|---|---|---|
| [Bug 2](confirmed-bugs.md#bug-2-after-a-power-loss-during-writes-a-cluster-with-healthy-disks-never-elects-a-primary-again-and-a-single-replica-refuses-to-start) | Critical | Medium | A power loss during writes can leave a healthy cluster permanently without a primary | [Public API](<repro/test_bugMC-2_disk.c>) | [#2345](<https://github.com/tigerbeetle/tigerbeetle/pull/2345#issuecomment-2375297161>) · Partly reported |
| [Bug 3](confirmed-bugs.md#bug-3-cluster-stays-unavailable-after-a-power-loss-that-tears-one-prepare-below-a-newer-intact-one-on-two-of-three-replicas) | Critical | Medium | A power loss that tears the same large write on two of three replicas stops the cluster for good | [Public API](<repro/test_bugMC-3_powerloss.py>) | [#3901](<https://github.com/tigerbeetle/tigerbeetle/pull/3901>) · Partly reported |
| [Bug 4](confirmed-bugs.md#bug-4-a-torn-write-in-a-data-files-first-log-cycle-can-leave-the-whole-cluster-without-a-primary-and-a-single-replica-unable-to-start-again) | Critical | Medium | A power loss within a data file's first thousand or so operations can leave the cluster without a primary | [Public API](<repro/test_bugMC-4_torn_prepare_first_log_cycle.py>) | [#2345](<https://github.com/tigerbeetle/tigerbeetle/pull/2345#issuecomment-2375297161>) · Partly reported |
| [Bug 14](confirmed-bugs.md#bug-14-expiring-pending-transfers-keep-a-primary-without-a-synchronized-clock-in-office-and-no-client-request-is-served) | Critical | Medium | Expiring pending transfers keep a primary without a synchronized clock in office, and no client request is served | [Public API](<repro/test_bugMC-14_pulse_keeps_primary.py>) | [#2311](<https://github.com/tigerbeetle/tigerbeetle/pull/2311>) · Partly reported |
| [Bug 15](confirmed-bugs.md#bug-15-when-the-primarys-disk-hangs-the-cluster-stops-answering-clients-and-no-other-replica-takes-over-until-the-disk-recovers-or-the-primary-is-killed) | Critical | Medium | A hung disk on the primary stops the whole cluster, and no other replica takes over | [Public API](<repro/test_bugMC-15_hung_primary_disk.py>) | [#3528](<https://github.com/tigerbeetle/tigerbeetle/pull/3528>) · Partly reported |
| [Bug 44](confirmed-bugs.md#bug-44-two-replicas-stay-disconnected-and-the-cluster-can-stop-serving-when-only-the-lower-numbered-one-cannot-open-connections) | Critical | Medium | Two replicas stay disconnected, and the cluster can stop, when only the lower-numbered one cannot open connections | [Public API](<repro/test_bugCR-D-54_one_way_dial.py>) | [#74](<https://github.com/tigerbeetle/tigerbeetle/issues/74>) · Partly reported |
| [Bug 47](confirmed-bugs.md#bug-47-replicas-of-a-new-cluster-panic-at-op-960-or-at-the-first-automatic-upgrade-if-their-data-files-were-formatted-by-different-releases) | Critical | Medium | Replicas of a new cluster crash at operation 960 or the first upgrade if different releases formatted their files | [Public API](<repro/test_bugCR-D-58_mixed_format_release.py>) | [#2767](<https://github.com/tigerbeetle/tigerbeetle/issues/2767>) · Partly reported |
| [Bug 1](confirmed-bugs.md#bug-1-an-acknowledged-transfer-disappears-from-the-whole-cluster-when-a-replica-that-lost-one-wal-write-restarts-twice) | Critical | Low | An acknowledged transfer disappears cluster-wide after one replica loses a disk write and restarts twice | [State injection](<repro/test_bugMC-1_committed_transfer_lost.py>) | [#2677](<https://github.com/tigerbeetle/tigerbeetle/pull/2677>) · Partly reported |
| [Bug 5](confirmed-bugs.md#bug-5-connected-view-change-quorum-never-elects-a-primary-after-a-replica-crashes-between-the-two-wal-writes-of-a-re-prepared-op) | Critical | Low | A crash between two log writes can leave a connected majority unable to replace a lost primary | [Public API](<repro/test_bugMC-5_crashpoint.c>) | [#1376](<https://github.com/tigerbeetle/tigerbeetle/issues/1376>) · Partly reported |
| [Bug 10](confirmed-bugs.md#bug-10-two-of-three-replicas-can-never-elect-a-primary-after-a-state-synced-replica-loses-power-with-a-checkpoint-block-unwritten-and-the-primary-is-lost) | Critical | Low | Two of three replicas can never elect a primary if a freshly synced one loses power and the primary is lost | [Controlled timing](<repro/test_bugMC-10_sync_vouches_before_written.sh>) | [#2221](<https://github.com/tigerbeetle/tigerbeetle/pull/2221>) · Partly reported |
| [Bug 17](confirmed-bugs.md#bug-17-cluster-goes-down-when-the-primary-crashes-while-a-backup-in-recovering_head-has-no-link-to-that-primary) | Critical | Low | The cluster goes down when the primary crashes while a recovering backup has no link to it | [Controlled timing](<repro/test_bugMC-17_recovering_head_primary_link.py>) | [#1376](<https://github.com/tigerbeetle/tigerbeetle/issues/1376>) · Partly reported |
| [Bug 20](confirmed-bugs.md#bug-20-on-macos-a-cluster-permanently-stops-answering-requests-after-losing-one-machine-if-a-freshly-synced-replica-lost-power-just-after-acknowledging-blocks-it-had-not-flushed) | Critical | Low | On macOS, a cluster can stop for good if a freshly synced replica loses power and another machine is lost | [State injection](<repro/test_bugCR-D-11_unflushed_sync_ack.sh>) | [#2221](<https://github.com/tigerbeetle/tigerbeetle/pull/2221>) · Partly reported |
| [Bug 12](confirmed-bugs.md#bug-12-new-clients-are-evicted-as-too-new-by-an-old-primary-that-was-cut-off-during-an-upgrade-although-the-cluster-already-runs-their-release) | High | Medium | New clients are rejected as too new by an old primary cut off during an upgrade | [Public API](<repro/test_bugMC-12_stale_primary_evicts_upgraded_client.py>) | [#679](<https://github.com/tigerbeetle/tigerbeetle/pull/679>) · Partly reported |
| [Bug 18](confirmed-bugs.md#bug-18-a-cluster-upgrades-without-a-replica-that-was-stopped-and-rolled-back-to-the-old-release-and-that-replica-can-then-no-longer-start) | High | Medium | A cluster can upgrade without a rolled-back replica, which then can no longer start | [Public API](<repro/test_bugMC-18_upgrade_counts_stopped_replica.py>) | [#1670](<https://github.com/tigerbeetle/tigerbeetle/pull/1670#discussion_r1519905640>) · Partly reported |
| [Bug 19](confirmed-bugs.md#bug-19-a-replica-rebuilt-with-tigerbeetle-recover-after-an-early-cluster-upgrade-panics-on-every-start-until-the-clusters-third-checkpoint) | High | Medium | A replica rebuilt after an early cluster upgrade crashes on every start until the cluster has processed about 2,900 requests | [Public API](<repro/test_bugCR-D-6_recover_after_upgrade.py>) | [#2767](<https://github.com/tigerbeetle/tigerbeetle/issues/2767>) · Partly reported |
| [Bug 26](confirmed-bugs.md#bug-26-aof-merge-aborts-when-the-merged-log-has-more-than-1024-entries-so-longer-logs-cannot-be-prepared-for-recovery) | High | Medium | Merging experimental append-only logs aborts once the result would exceed 1,024 entries | [Public API](<repro/test_bugCR-D-28_aof_merge_aborts.py>) | [#2959](<https://github.com/tigerbeetle/tigerbeetle/pull/2959>) · Partly reported |
| [Bug 28](confirmed-bugs.md#bug-28-aof-recover-aborts-on-a-log-with-clients-of-two-releases-and-a-second-run-hangs-or-leaves-a-cluster-that-cannot-start) | High | Medium | Recovery from the experimental append-only log fails if clients of two releases wrote to it | [Public API](<repro/test_bugCR-D-30_aof_recover_two_releases.py>) | Partly reported |
| [Bug 32](confirmed-bugs.md#bug-32-tb_client_init-aborts-the-host-application-when-its-io-thread-cannot-start-instead-of-returning-tb_init_system_resources) | High | Medium | Creating a client at the application's thread limit aborts the application instead of returning an error | [Public API](<repro/test_bugCR-D-34_thread_limit_aborts_client_init.sh>) | [#3913](<https://github.com/tigerbeetle/tigerbeetle/issues/3913>) · Partly reported |
| [Bug 40](confirmed-bugs.md#bug-40-restarting-a-replica-whose-data-file-is-a-block-device-fails-with-devicebusy-when-the-old-process-still-had-io-in-flight) | High | Medium | Restarting a replica on a block device can fail while the old process's disk I/O is still in flight | [Public API](<repro/test_bugCR-D-49_block_device_restart.py>) | [#2578](<https://github.com/tigerbeetle/tigerbeetle/pull/2578>) · Partly reported |
| [Bug 43](confirmed-bugs.md#bug-43-one-temporary-disk-write-error-stops-the-replica-and-it-stays-down-until-something-restarts-it) | High | Medium | One temporary disk write error stops a replica until something restarts it | [Public API](<repro/test_bugCR-D-53_write_error_panic.py>) | [#473](<https://github.com/tigerbeetle/tigerbeetle/issues/473>) · Partly reported |
| [Bug 7](confirmed-bugs.md#bug-7-a-client-waits-forever-for-its-reply-after-the-loss-of-one-replica-because-a-synced-replica-acknowledged-a-checkpoint-without-the-client-replies) | High | Low | A client can wait forever for its reply after one replica is lost | [Controlled timing](<repro/test_bugMC-7_reply_lost_with_one_replica.py>) | [#3023](<https://github.com/tigerbeetle/tigerbeetle/pull/3023>) · Partly reported |
| [Bug 9](confirmed-bugs.md#bug-9-replica-panics-after-a-state-sync-when-it-is-asked-for-a-reply-that-it-is-still-writing-to-disk) | High | Low | A replica catching up after an outage can crash when asked for a reply it is still writing | [Public API](<repro/test_bugMC-9_sync_reply_write.sh>) | [#1486](<https://github.com/tigerbeetle/tigerbeetle/issues/1486>) · Partly reported |
| [Bug 11](confirmed-bugs.md#bug-11-a-client-is-told-that-its-session-was-evicted-although-the-session-is-alive-when-a-partition-leaves-it-in-contact-with-a-replaced-primary) | High | Low | A client with a live session is told it was evicted after a partition, in clusters of four or more replicas | [Public API](<repro/test_bugMC-11_live_session_evicted.py>) | [#662](<https://github.com/tigerbeetle/tigerbeetle/issues/662>) · Partly reported |
| [Bug 38](confirmed-bugs.md#bug-38-a-transfer-executes-after-the-rust-clients-create_transfers-returned-errclientevicted-documented-as-not-processed-when-the-client-is-evicted-with-the-request-pending) | High | Low | A transfer can execute after the Rust client reported it as not processed because of an eviction | [Public API](<repro/test_bugCR-D-43_evicted_inflight_request.py>) | Partly reported |
| [Bug 39](confirmed-bugs.md#bug-39-a-healthy-replica-stops-when-a-larger-cluster-with-the-same-cluster-id-sends-it-a-prepare) | High | Low | A healthy replica crashes when a larger cluster with the same cluster ID sends it log data | [Public API](<repro/test_bugCR-D-44_foreign_prepare_stops_replica.py>) | [#316](<https://github.com/tigerbeetle/tigerbeetle/issues/316>) · Partly reported |
| [Bug 46](confirmed-bugs.md#bug-46-macos-a-replica-aborts-when-the-statsd-host-it-sends-metrics-to-is-offline) | High | Low | On macOS, a replica aborts when the remote host it sends metrics to is offline | [Public API](<repro/test_bugCR-D-56_statsd_host_offline_abort.py>) | [#3335](<https://github.com/tigerbeetle/tigerbeetle/pull/3335>) · Partly reported |
| [Bug 34](confirmed-bugs.md#bug-34-a-returning-replica-can-stay-locked-out-for-up-to-about-30-s-when-clients-fill-every-connection-slot-of-another-replica) | Medium | Medium | A returning replica can stay locked out for up to about 30 s when clients fill every connection slot | [Public API](<repro/test_bugCR-D-36_replica_lockout.py>) | [#3748](<https://github.com/tigerbeetle/tigerbeetle/pull/3748>) · Partly reported |
| [Bug 35](confirmed-bugs.md#bug-35-after-a-network-outage-ends-clients-can-wait-up-to-about-10-s-for-the-primary-to-resend-the-next-lost-prepare-instead-of-250-ms) | Medium | Medium | After a network outage ends, clients can wait up to about 10 s for a lost message to be resent | [Public API](<repro/test_bugCR-D-37_backed_off_prepare_timeout.py>) | [#2582](<https://github.com/tigerbeetle/tigerbeetle/pull/2582>) · Partly reported |
| [Bug 36](confirmed-bugs.md#bug-36-clients-wait-for-seconds-on-a-fast-network-because-lost-prepares-are-resent-620-ms-apart-when-the-primary-reaches-just-enough-replicas-for-a-quorum) | Medium | Medium | Lost messages are resent too slowly when the primary reaches only the minimum quorum, delaying clients for seconds | [Public API](<repro/test_bugCR-D-38_rtt_never_measured.py>) | [#2583](<https://github.com/tigerbeetle/tigerbeetle/pull/2583>) · Partly reported |
| [Bug 22](confirmed-bugs.md#bug-22-a-healthy-idle-primary-steps-down-10-s-after-it-dropped-a-request-although-its-clock-has-synchronized-since) | Medium | Low | A healthy idle primary steps down 10 s after dropping a request, delaying clients if the next replica is down | [Public API](<repro/test_bugCR-D-17_idle_primary_abdicates.py>) | [#2635](<https://github.com/tigerbeetle/tigerbeetle/pull/2635>) · Partly reported |
| [Bug 23](confirmed-bugs.md#bug-23-failover-after-a-primary-crash-can-take-over-10-s-longer-while-an-older-replaced-primary-keeps-resending-a-prepare) | Medium | Low | Failover can take over 10 s longer while an older, replaced primary keeps resending a message | [Public API](<repro/test_bugCR-D-21_stale_prepare_delays_failover.py>) | [#3471](<https://github.com/tigerbeetle/tigerbeetle/pull/3471#discussion_r2757876762>) · Partly reported |
| [Bug 24](confirmed-bugs.md#bug-24-replica-with-a-smaller---limit-storage-panics-when-a-peer-requests-a-block-beyond-that-limit) | Medium | Low | A replica with a smaller storage limit than its peers crashes when asked for a block beyond it | [Public API](<repro/test_bugCR-D-25_out_of_range_block_request.py>) | [#1207](<https://github.com/tigerbeetle/tigerbeetle/pull/1207>) · Partly reported |
| [Bug 48](confirmed-bugs.md#bug-48-the-simulator-aborts-instead-of-reporting-a-stuck-cluster-when-no-remaining-replica-knows-the-header-of-a-lost-log-entry) | Low | Low | The simulator aborts instead of reporting a stuck cluster when no remaining replica can identify a lost log entry | [Controlled timing](<repro/test_bugCR-D-60_lost_op_aborts_diagnosis.py>) | [#3078](<https://github.com/tigerbeetle/tigerbeetle/pull/3078>) · Partly reported |

## Previously reported, unfixed bugs

| ID | Severity | Likelihood | Finding | Reproduction | Prior report |
|---|---|---|---|---|---|
| [Bug 16](confirmed-bugs.md#bug-16-cluster-stays-unavailable-when-client-requests-cannot-reach-the-primary-but-its-heartbeats-still-arrive) | Critical | Medium | The cluster stays unavailable when client requests cannot reach the primary but its heartbeats still arrive | [Public API](<repro/test_bugMC-16_primary_keeps_role.py>) | [#3528](<https://github.com/tigerbeetle/tigerbeetle/pull/3528>) · Unfixed |

## Other findings

| ID | Status | Severity | Finding | Limitation |
|---|---|---|---|---|
| [Finding 11](index.md#evidence-by-finding) | Environment limited | Critical | On macOS, transfers are acknowledged although the drive failed to flush them to disk | Not confirmed on a Mac; the platform, the drive and the failed flush were emulated, and loss needs a later power cut |

## Other results

- Already reported upstream, so not re-tested — [Finding 1](index.md#evidence-by-finding), [Finding 2](index.md#evidence-by-finding), [Finding 3](index.md#evidence-by-finding), [Finding 4](index.md#evidence-by-finding), [Finding 5](index.md#evidence-by-finding), [Finding 6](index.md#evidence-by-finding), [Finding 7](index.md#evidence-by-finding), [Finding 8](index.md#evidence-by-finding), [Finding 9](index.md#evidence-by-finding), [Finding 10](index.md#evidence-by-finding)
- Ruled out — [Finding 12](index.md#evidence-by-finding), [Finding 13](index.md#evidence-by-finding)

## What Specular checked

- Stages that ran: code analysis, model generation, harness generation, trace validation and model checking, bug confirmation, classification.
- Independent reviews were not run.

## Reports

- [Confirmation report](confirmed-bugs.md)
- [All outputs](index.md)

## Run details

- Run status: **Complete**

| Item | Value |
|---|---|
| Target | tigerbeetle |
| Original source commit | aea893f0298328321d57015d84717082358c2d2d |
| Current attempt source commit | aea893f0298328321d57015d84717082358c2d2d |
| Agent / model | claude-code / claude-opus-5-6 |
| Reasoning effort | max |

## Resource usage

| Phase | Runtime | Tokens | Estimated cost |
|---|---:|---:|---:|
| Phase 1 | 3h 48m | 252.5M total (231.8M cached) | $210.07 |
| Phase 2 | 6h 34m | 120.2M total (113.5M cached) | $97.58 |
| Phase 2.5 | 6h 12m | 112.0M total (106.7M cached) | $77.97 |
| Phase 3 | 6h 54m | 123.3M total (119.0M cached) | $69.61 |
| Phase 4a | 13h 43m | 649.2M total (607.7M cached) | $570.67 |
| Phase 4b | 21m 15s | 7.3M total (6.6M cached) | $9.34 |
| **Total (incomplete)** | 37h 33m | 1.3B total (1.2B cached) | $1035.24 |

- Configured maximum parallelism: phase defaults (ordinary phases 1 at a time; per-finding confirmation 4 at a time)
- Configured TLC limits: 240G memory; unbounded (report only) workers

# tigerbeetle — Output Index

## Reports

- [Summary](summary.md) — Start here for findings, reproduction methods and validation limits
- [Confirmation report](confirmed-bugs.md) — Confirmed bugs, reproduction instructions and impact ratings

> Availability means that a document exists. It does not imply review approval
> or confirmation of every finding.

## Analysis and modeling

| Step | Document | What it contains |
|---:|---|---|
| 1 | [Modeling brief](modeling-brief.md) | System model, Scenarios, and proposed invariants |
| 2 | [Analysis report](analysis-report.md) | Detailed source-code investigation |
| 3 | [Spec coverage](spec/brief-coverage.md) · [Instrumentation map](spec/instrumentation-spec.md) | How the analysis was translated into the model |
| 4 | [Model-checking report](spec/bug-report.md) | Candidate findings from model checking |

- TLA+ models: [base.tla](spec/base.tla) · [MC.tla](spec/MC.tla) · [Trace.tla](spec/Trace.tla)

## Validation

- [Harness guide](harness/INSTRUMENTATION.md) — Trace collection and execution
- [Trace coverage](harness/trace-coverage.md) — Which model actions real executions cover. Real coverage: 51/51 (100.0%)
- [Validation changelog](spec/changelog.md) — Model corrections and validation history

## Evidence by finding

| Finding | Investigation | Reproduction | Logs | Discussion |
|---|---|---|---|---|
| [Bug 1](confirmed-bugs.md#bug-1-an-acknowledged-transfer-disappears-from-the-whole-cluster-when-a-replica-that-lost-one-wal-write-restarts-twice) | [View](confirmation/MC-1/investigation.md) | [committed_transfer_lost.py](repro/test_bugMC-1_committed_transfer_lost.py) | — | — |
| [Bug 2](confirmed-bugs.md#bug-2-after-a-power-loss-during-writes-a-cluster-with-healthy-disks-never-elects-a-primary-again-and-a-single-replica-refuses-to-start) | [View](confirmation/MC-2/investigation.md) | [disk.c](repro/test_bugMC-2_disk.c) · [power_loss.py](repro/test_bugMC-2_power_loss.py) · [replica_test.patch](repro/test_bugMC-2_replica_test.patch) | — | — |
| [Bug 3](confirmed-bugs.md#bug-3-cluster-stays-unavailable-after-a-power-loss-that-tears-one-prepare-below-a-newer-intact-one-on-two-of-three-replicas) | [View](confirmation/MC-3/investigation.md) | [powerloss.py](repro/test_bugMC-3_powerloss.py) | — | — |
| [Bug 4](confirmed-bugs.md#bug-4-a-torn-write-in-a-data-files-first-log-cycle-can-leave-the-whole-cluster-without-a-primary-and-a-single-replica-unable-to-start-again) | [View](confirmation/MC-4/investigation.md) | [torn_prepare_first_log_cycle.py](repro/test_bugMC-4_torn_prepare_first_log_cycle.py) | — | — |
| [Bug 5](confirmed-bugs.md#bug-5-connected-view-change-quorum-never-elects-a-primary-after-a-replica-crashes-between-the-two-wal-writes-of-a-re-prepared-op) | [View](confirmation/MC-5/investigation.md) | [crashpoint.c](repro/test_bugMC-5_crashpoint.c) · [two_view_slot_blocks_view_change.py](repro/test_bugMC-5_two_view_slot_blocks_view_change.py) | — | — |
| [Bug 6](confirmed-bugs.md#bug-6-an-acknowledged-transfer-disappears-when-tigerbeetle-recover-rebuilds-a-replica-in-a-lower-view-than-one-its-lost-predecessor-had-already-voted-for) | [View](confirmation/MC-6/investigation.md) | [recover_forgotten_vote.py](repro/test_bugMC-6_recover_forgotten_vote.py) | — | — |
| [Bug 7](confirmed-bugs.md#bug-7-a-client-waits-forever-for-its-reply-after-the-loss-of-one-replica-because-a-synced-replica-acknowledged-a-checkpoint-without-the-client-replies) | [View](confirmation/MC-7/investigation.md) | [reply_lost_with_one_replica.py](repro/test_bugMC-7_reply_lost_with_one_replica.py) | — | — |
| [Bug 8](confirmed-bugs.md#bug-8-client-waits-forever-for-its-reply-because-one-unobtainable-reply-in-a-lower-slot-blocks-the-repair-of-all-other-client-replies) | [View](confirmation/MC-8/investigation.md) | [reply_repair_blocked.py](repro/test_bugMC-8_reply_repair_blocked.py) | — | — |
| [Bug 9](confirmed-bugs.md#bug-9-replica-panics-after-a-state-sync-when-it-is-asked-for-a-reply-that-it-is-still-writing-to-disk) | [View](confirmation/MC-9/investigation.md) | [sync_reply_write.sh](repro/test_bugMC-9_sync_reply_write.sh) · [sync_reply_write.zig](repro/test_bugMC-9_sync_reply_write.zig) | — | — |
| [Bug 10](confirmed-bugs.md#bug-10-two-of-three-replicas-can-never-elect-a-primary-after-a-state-synced-replica-loses-power-with-a-checkpoint-block-unwritten-and-the-primary-is-lost) | [View](confirmation/MC-10/investigation.md) | [sync_vouches_before_written.sh](repro/test_bugMC-10_sync_vouches_before_written.sh) · [sync_vouches_before_written.zig](repro/test_bugMC-10_sync_vouches_before_written.zig) | — | — |
| [Bug 11](confirmed-bugs.md#bug-11-a-client-is-told-that-its-session-was-evicted-although-the-session-is-alive-when-a-partition-leaves-it-in-contact-with-a-replaced-primary) | [View](confirmation/MC-11/investigation.md) | [live_session_evicted.py](repro/test_bugMC-11_live_session_evicted.py) | — | — |
| [Bug 12](confirmed-bugs.md#bug-12-new-clients-are-evicted-as-too-new-by-an-old-primary-that-was-cut-off-during-an-upgrade-although-the-cluster-already-runs-their-release) | [View](confirmation/MC-12/investigation.md) | [stale_primary_evicts_upgraded_client.py](repro/test_bugMC-12_stale_primary_evicts_upgraded_client.py) | — | — |
| [Bug 13](confirmed-bugs.md#bug-13-pending-transfers-expire-early-and-cluster-timestamps-stay-wrong-when-the-primarys-wall-clock-is-ahead) | [View](confirmation/MC-13/investigation.md) | [pulse_clock.py](repro/test_bugMC-13_pulse_clock.py) · [wallclock.c](repro/test_bugMC-13_wallclock.c) | — | — |
| [Bug 14](confirmed-bugs.md#bug-14-expiring-pending-transfers-keep-a-primary-without-a-synchronized-clock-in-office-and-no-client-request-is-served) | [View](confirmation/MC-14/investigation.md) | [pulse_keeps_primary.py](repro/test_bugMC-14_pulse_keeps_primary.py) | — | — |
| [Bug 15](confirmed-bugs.md#bug-15-when-the-primarys-disk-hangs-the-cluster-stops-answering-clients-and-no-other-replica-takes-over-until-the-disk-recovers-or-the-primary-is-killed) | [View](confirmation/MC-15/investigation.md) | [hangfs.c](repro/test_bugMC-15_hangfs.c) · [hung_primary_disk.py](repro/test_bugMC-15_hung_primary_disk.py) | — | — |
| [Bug 16](confirmed-bugs.md#bug-16-cluster-stays-unavailable-when-client-requests-cannot-reach-the-primary-but-its-heartbeats-still-arrive) | [View](confirmation/MC-16/investigation.md) | [primary_keeps_role.py](repro/test_bugMC-16_primary_keeps_role.py) | — | — |
| [Bug 17](confirmed-bugs.md#bug-17-cluster-goes-down-when-the-primary-crashes-while-a-backup-in-recovering_head-has-no-link-to-that-primary) | [View](confirmation/MC-17/investigation.md) | [recovering_head_primary_link.py](repro/test_bugMC-17_recovering_head_primary_link.py) | — | — |
| [Bug 18](confirmed-bugs.md#bug-18-a-cluster-upgrades-without-a-replica-that-was-stopped-and-rolled-back-to-the-old-release-and-that-replica-can-then-no-longer-start) | [View](confirmation/MC-18/investigation.md) | [upgrade_counts_stopped_replica.py](repro/test_bugMC-18_upgrade_counts_stopped_replica.py) | — | — |
| [Bug 19](confirmed-bugs.md#bug-19-a-replica-rebuilt-with-tigerbeetle-recover-after-an-early-cluster-upgrade-panics-on-every-start-until-the-clusters-third-checkpoint) | [View](confirmation/CR-D-6/investigation.md) | [recover_after_upgrade.py](repro/test_bugCR-D-6_recover_after_upgrade.py) | — | — |
| [Bug 20](confirmed-bugs.md#bug-20-on-macos-a-cluster-permanently-stops-answering-requests-after-losing-one-machine-if-a-freshly-synced-replica-lost-power-just-after-acknowledging-blocks-it-had-not-flushed) | [View](confirmation/CR-D-11/investigation.md) | [unflushed_sync_ack.sh](repro/test_bugCR-D-11_unflushed_sync_ack.sh) | [unflushed_sync_ack.log](repro/test_bugCR-D-11_unflushed_sync_ack.log) | — |
| [Bug 21](confirmed-bugs.md#bug-21-a-replica-that-state-syncs-to-a-checkpoint-equal-to-its-newest-logged-op-panics-on-every-later-start-even-after-a-routine-upgrade) | [View](confirmation/CR-D-12/investigation.md) | [sync_head_checkpoint.py](repro/test_bugCR-D-12_sync_head_checkpoint.py) | — | — |
| [Bug 22](confirmed-bugs.md#bug-22-a-healthy-idle-primary-steps-down-10-s-after-it-dropped-a-request-although-its-clock-has-synchronized-since) | [View](confirmation/CR-D-17/investigation.md) | [idle_primary_abdicates.py](repro/test_bugCR-D-17_idle_primary_abdicates.py) | — | — |
| [Bug 23](confirmed-bugs.md#bug-23-failover-after-a-primary-crash-can-take-over-10-s-longer-while-an-older-replaced-primary-keeps-resending-a-prepare) | [View](confirmation/CR-D-21/investigation.md) | [stale_prepare_delays_failover.py](repro/test_bugCR-D-21_stale_prepare_delays_failover.py) | — | — |
| Finding 1 | [View](confirmation/CR-D-23/investigation.md) | — | — | — |
| Finding 2 | [View](confirmation/CR-D-24/investigation.md) | — | — | — |
| [Bug 24](confirmed-bugs.md#bug-24-replica-with-a-smaller---limit-storage-panics-when-a-peer-requests-a-block-beyond-that-limit) | [View](confirmation/CR-D-25/investigation.md) | [out_of_range_block_request.py](repro/test_bugCR-D-25_out_of_range_block_request.py) | — | — |
| Finding 3 | [View](confirmation/CR-D-26/investigation.md) | — | — | — |
| [Bug 25](confirmed-bugs.md#bug-25-aof-recover-silently-loses-or-alters-acknowledged-transfers-that-relied-on-a-pending-transfer-having-expired) | [View](confirmation/CR-D-27/investigation.md) | [aof_recover_skips_expiry.py](repro/test_bugCR-D-27_aof_recover_skips_expiry.py) | — | — |
| [Bug 26](confirmed-bugs.md#bug-26-aof-merge-aborts-when-the-merged-log-has-more-than-1024-entries-so-longer-logs-cannot-be-prepared-for-recovery) | [View](confirmation/CR-D-28/investigation.md) | [aof_merge_aborts.py](repro/test_bugCR-D-28_aof_merge_aborts.py) | — | — |
| [Bug 27](confirmed-bugs.md#bug-27-aof-merge-drops-all-later-entries-of-a-file-after-one-damaged-size-field-and-exits-with-code-0) | [View](confirmation/CR-D-29/investigation.md) | [aof_merge_drops_tail.py](repro/test_bugCR-D-29_aof_merge_drops_tail.py) | — | — |
| [Bug 28](confirmed-bugs.md#bug-28-aof-recover-aborts-on-a-log-with-clients-of-two-releases-and-a-second-run-hangs-or-leaves-a-cluster-that-cannot-start) | [View](confirmation/CR-D-30/investigation.md) | [aof_recover_two_releases.py](repro/test_bugCR-D-30_aof_recover_two_releases.py) | — | — |
| [Bug 29](confirmed-bugs.md#bug-29-a-running-replica-aborts-when-the-file-at-its-binary-path-is-64-mib-or-larger-instead-of-rejecting-it) | [View](confirmation/CR-D-31/investigation.md) | [oversized_binary_aborts_replica.py](repro/test_bugCR-D-31_oversized_binary_aborts_replica.py) | — | — |
| [Bug 30](confirmed-bugs.md#bug-30-after-a-client-is-evicted-queued-requests-never-complete-and-the-next-request-aborts-the-application) | [View](confirmation/CR-D-32/investigation.md) | [evicted_client.c](repro/test_bugCR-D-32_evicted_client.c) · [evicted_client.py](repro/test_bugCR-D-32_evicted_client.py) | — | — |
| [Bug 31](confirmed-bugs.md#bug-31-tb_client_deinit-hangs-forever-when-a-client-is-closed-while-its-io-thread-is-picking-up-a-request) | [View](confirmation/CR-D-33/investigation.md) | [JavaClient.java](repro/test_bugCR-D-33_JavaClient.java) · [close_hang.c](repro/test_bugCR-D-33_close_hang.c) · [close_hang.py](repro/test_bugCR-D-33_close_hang.py) · [python_client.py](repro/test_bugCR-D-33_python_client.py) | — | — |
| [Bug 32](confirmed-bugs.md#bug-32-tb_client_init-aborts-the-host-application-when-its-io-thread-cannot-start-instead-of-returning-tb_init_system_resources) | [View](confirmation/CR-D-34/investigation.md) | [thread_limit_aborts_client_init.c](repro/test_bugCR-D-34_thread_limit_aborts_client_init.c) · [thread_limit_aborts_client_init.sh](repro/test_bugCR-D-34_thread_limit_aborts_client_init.sh) | — | — |
| [Bug 33](confirmed-bugs.md#bug-33-the-client-aborts-its-host-process-when-it-cannot-create-a-socket-for-example-when-the-application-is-out-of-file-descriptors) | [View](confirmation/CR-D-35/investigation.md) | [socket_failure_aborts_client.py](repro/test_bugCR-D-35_socket_failure_aborts_client.py) | — | — |
| [Bug 34](confirmed-bugs.md#bug-34-a-returning-replica-can-stay-locked-out-for-up-to-about-30-s-when-clients-fill-every-connection-slot-of-another-replica) | [View](confirmation/CR-D-36/investigation.md) | [replica_lockout.py](repro/test_bugCR-D-36_replica_lockout.py) | — | — |
| [Bug 35](confirmed-bugs.md#bug-35-after-a-network-outage-ends-clients-can-wait-up-to-about-10-s-for-the-primary-to-resend-the-next-lost-prepare-instead-of-250-ms) | [View](confirmation/CR-D-37/investigation.md) | [backed_off_prepare_timeout.py](repro/test_bugCR-D-37_backed_off_prepare_timeout.py) | — | — |
| [Bug 36](confirmed-bugs.md#bug-36-clients-wait-for-seconds-on-a-fast-network-because-lost-prepares-are-resent-620-ms-apart-when-the-primary-reaches-just-enough-replicas-for-a-quorum) | [View](confirmation/CR-D-38/investigation.md) | [rtt_never_measured.py](repro/test_bugCR-D-38_rtt_never_measured.py) | — | — |
| [Bug 37](confirmed-bugs.md#bug-37-the-simulator-reports-a-stuck-cluster-as-passed-when-it-takes-a-client-reply-for-lost-that-the-core-replicas-still-have) | [View](confirmation/CR-D-39/investigation.md) | [false_lost_reply.sh](repro/test_bugCR-D-39_false_lost_reply.sh) | — | — |
| Finding 4 | [View](confirmation/CR-D-40/investigation.md) | — | — | — |
| Finding 5 | [View](confirmation/CR-D-41/investigation.md) | — | — | — |
| Finding 6 | [View](confirmation/CR-D-42/investigation.md) | — | — | — |
| [Bug 38](confirmed-bugs.md#bug-38-a-transfer-executes-after-the-rust-clients-create_transfers-returned-errclientevicted-documented-as-not-processed-when-the-client-is-evicted-with-the-request-pending) | [View](confirmation/CR-D-43/investigation.md) | [evicted_inflight_request.py](repro/test_bugCR-D-43_evicted_inflight_request.py) · [rust_client.rs](repro/test_bugCR-D-43_rust_client.rs) | — | — |
| [Bug 39](confirmed-bugs.md#bug-39-a-healthy-replica-stops-when-a-larger-cluster-with-the-same-cluster-id-sends-it-a-prepare) | [View](confirmation/CR-D-44/investigation.md) | [foreign_prepare_stops_replica.py](repro/test_bugCR-D-44_foreign_prepare_stops_replica.py) | — | — |
| Finding 7 | [View](confirmation/CR-D-45/investigation.md) | — | — | — |
| Finding 8 | [View](confirmation/CR-D-46/investigation.md) | — | — | — |
| Finding 9 | [View](confirmation/CR-D-47/investigation.md) | — | — | — |
| Finding 10 | [View](confirmation/CR-D-48/investigation.md) | — | — | — |
| [Bug 40](confirmed-bugs.md#bug-40-restarting-a-replica-whose-data-file-is-a-block-device-fails-with-devicebusy-when-the-old-process-still-had-io-in-flight) | [View](confirmation/CR-D-49/investigation.md) | [block_device_restart.py](repro/test_bugCR-D-49_block_device_restart.py) · [systemd_restart.py](repro/test_bugCR-D-49_systemd_restart.py) | — | — |
| [Bug 41](confirmed-bugs.md#bug-41-a-replica-with-a-slow-disk-panics-while-serving-a-restarted-peer-because-its-message-pool-counts-one-connection-fewer-than-its-message-bus) | [View](confirmation/CR-D-50/investigation.md) | [message_pool_exhaustion.zig](repro/test_bugCR-D-50_message_pool_exhaustion.zig) | — | — |
| [Bug 42](confirmed-bugs.md#bug-42-acknowledged-transfers-can-be-lost-after-a-replica-restarts-and-its-superblock-repair-writes-silently-fail) | [View](confirmation/CR-D-51/investigation.md) | [unverified_superblock_repair.py](repro/test_bugCR-D-51_unverified_superblock_repair.py) | — | — |
| Finding 11 | [View](confirmation/CR-D-52/investigation.md) | [fullfsync_fallback.sh](repro/test_bugCR-D-52_fullfsync_fallback.sh) · [machorun.c](repro/test_bugCR-D-52_machorun.c) | — | — |
| [Bug 43](confirmed-bugs.md#bug-43-one-temporary-disk-write-error-stops-the-replica-and-it-stays-down-until-something-restarts-it) | [View](confirmation/CR-D-53/investigation.md) | [write_error_panic.py](repro/test_bugCR-D-53_write_error_panic.py) | — | — |
| [Bug 44](confirmed-bugs.md#bug-44-two-replicas-stay-disconnected-and-the-cluster-can-stop-serving-when-only-the-lower-numbered-one-cannot-open-connections) | [View](confirmation/CR-D-54/investigation.md) | [one_way_dial.py](repro/test_bugCR-D-54_one_way_dial.py) | — | — |
| [Bug 45](confirmed-bugs.md#bug-45-windows-a-replica-panics-when-it-reads-a-bad-sector-in-its-data-file-instead-of-repairing-the-sector-from-another-replica) | [View](confirmation/CR-D-55/investigation.md) | [windows_bad_sector.py](repro/test_bugCR-D-55_windows_bad_sector.py) | [windows_bad_sector.log](repro/test_bugCR-D-55_windows_bad_sector.log) | — |
| [Bug 46](confirmed-bugs.md#bug-46-macos-a-replica-aborts-when-the-statsd-host-it-sends-metrics-to-is-offline) | [View](confirmation/CR-D-56/investigation.md) | [statsd_host_offline_abort.py](repro/test_bugCR-D-56_statsd_host_offline_abort.py) | [statsd_host_offline_abort.log](repro/test_bugCR-D-56_statsd_host_offline_abort.log) | — |
| Finding 12 | [View](confirmation/CR-D-57/investigation.md) | [mixed_request_limits.py](repro/test_bugCR-D-57_mixed_request_limits.py) | — | — |
| [Bug 47](confirmed-bugs.md#bug-47-replicas-of-a-new-cluster-panic-at-op-960-or-at-the-first-automatic-upgrade-if-their-data-files-were-formatted-by-different-releases) | [View](confirmation/CR-D-58/investigation.md) | [mixed_format_release.py](repro/test_bugCR-D-58_mixed_format_release.py) | — | — |
| Finding 13 | [View](confirmation/CR-D-59/investigation.md) | [dead_code_probe.sh](repro/test_bugCR-D-59_dead_code_probe.sh) | — | — |
| [Bug 48](confirmed-bugs.md#bug-48-the-simulator-aborts-instead-of-reporting-a-stuck-cluster-when-no-remaining-replica-knows-the-header-of-a-lost-log-entry) | [View](confirmation/CR-D-60/investigation.md) | [lost_op_aborts_diagnosis.py](repro/test_bugCR-D-60_lost_op_aborts_diagnosis.py) · [schedule.zig](repro/test_bugCR-D-60_schedule.zig) | [lost_op_aborts_diagnosis.log](repro/test_bugCR-D-60_lost_op_aborts_diagnosis.log) | — |

## Diagnostics

- Full pipeline log: [pipeline.log](pipeline.log)
- [Analysis](agent.log)
- [Model generation](spec-gen.log)
- [Harness](harness-gen.log)
- [Validation](spec-validation.log)
- [Confirmation](bug-confirmation.log)
- [Classification](bug-classification.log)

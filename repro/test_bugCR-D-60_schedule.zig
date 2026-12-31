//! Chooses the *instants* at which the simulator's own random events fire: replica crashes and
//! restarts, one network partition, client requests and packet loss. Every other choice stays with
//! the simulator and its seed: latencies, which sectors a crash tears, which sectors the disk
//! corrupts, the reformat chance, the `fault` rule in tick_crash_down(), and the liveness core.
//!
//! - A crash or restart is only fired for a replica whose own stability countdown has expired,
//!   i.e. when the unmodified simulator could have drawn the same event at random.
//! - A crash makes the same call as tick_crash_up(). A restart goes through tick_crash_down().
//! - The partition is made and healed by the packet simulator itself.
//! - After the last event nothing is controlled any more.
//!
//! Scenario `torn`: two crashes tear the log. One backup is partitioned; the other one loses
//! op X to a torn write (op X+1 is intact), and then the primary loses its log head the same way.
//!
//! Scenario `corrupt`: one backup is partitioned while the last requests are processed. The other
//! backup holds op X, but its disk has corrupted the sector, which it finds out when it restarts.
//! Then the primary crashes, and the client receives the last reply.
const std = @import("std");
const stdx = @import("stdx");
const constants = @import("constants.zig");
const vsr = @import("vsr.zig");
const Ratio = stdx.PRNG.Ratio;
const ratio = stdx.PRNG.ratio;
const log = std.log.scoped(.simulator);

pub const Scenario = enum { off, torn, corrupt };
pub var scenario: Scenario = .off;

const slots = constants.journal_slot_count;
const pipeline_max = constants.pipeline_prepare_queue_max;
const hold = std.math.maxInt(usize) / 2;
const tick_ns: u64 = constants.tick_ms * std.time.ns_per_ms;

const Phase = enum { start, isolate, prepare, backup_down, backup_up, primary_down, verify, done };
var phase: Phase = .start;
var primary: u8 = 0;
var backup: u8 = 0; // Has an unreadable op X in its log.
var lagging: u8 = 0; // Partitioned: never receives op X.
var op_lost: u64 = 0;
var ticks: u64 = 0;

/// The seed's own settings, restored whenever nothing is forced.
var stock: ?struct {
    restart: Ratio,
    request: Ratio,
    partition: Ratio,
    unpartition: Ratio,
    loss: Ratio,
} = null;

var restarting: bool = false;
var saved_stability: [constants.members_max]usize = undefined;

/// A mistake in this file must never look like a crash of the simulator.
fn harness_error(reason: []const u8) noreturn {
    log.err("schedule: HARNESS ERROR in phase {s}: {s}", .{ @tagName(phase), reason });
    std.process.exit(99);
}

fn give_up(reason: []const u8) noreturn {
    log.info("schedule: tick={} gave up in phase {s}: {s}", .{ ticks, @tagName(phase), reason });
    std.process.exit(0);
}

/// Exactly what tick_crash_up() does when its random draw succeeds.
fn crash(sim: anytype, replica: u8) void {
    if (sim.replica_crash_stability[replica] != 0) harness_error("crash: still stable");
    log.info("schedule: tick={} crash replica {}", .{ ticks, replica });
    sim.cluster.replica_crash(replica);
    sim.replica_crash_stability[replica] = sim.options.replica_crash_stability;
}

/// Makes the random draw in tick_crash_down() succeed for this replica in this tick.
/// tick_crash_down() then decides by itself about faults and reformatting.
fn restart(sim: anytype, replica: u8) void {
    if (restarting) harness_error("restart: two in one tick");
    if (sim.replica_crash_stability[replica] != 0) harness_error("restart: still stable");
    log.info("schedule: tick={} restart replica {}", .{ ticks, replica });
    restarting = true;
    for (sim.replica_crash_stability, 0..) |*stability, i| {
        saved_stability[i] = stability.*;
        if (i != replica) stability.* = hold;
    }
    sim.options.replica_restart_probability = ratio(1, 1);
}

pub fn after_tick(sim: anytype) void {
    ticks += 1;
    if (!restarting) return;
    restarting = false;
    sim.options.replica_restart_probability = stock.?.restart;
    for (sim.replica_crash_stability, 0..) |*stability, i| {
        // tick_crash() and tick_pause() each count down by one.
        if (stability.* >= hold - 2) stability.* = saved_stability[i] -| 2;
    }
}

fn up(sim: anytype, replica: usize) bool {
    return sim.cluster.replica_health[replica] == .up and
        !sim.cluster.replica_health[replica].up.paused;
}

fn blocked(sim: anytype, source: u8, target: u8) bool {
    return sim.cluster.network.link_filter(.{
        .source = .{ .replica = source },
        .target = .{ .replica = target },
    }).count() == 0;
}

/// Is a write of `op`'s prepare in flight for at least `ticks_min` more ticks?
fn write_pending(sim: anytype, replica: u8, op: u64, ticks_min: u64) bool {
    const storage = &sim.cluster.storages[replica];
    const offset = (op % slots) * constants.message_size_max;
    for (storage.writes.items) |write| {
        if (write.zone == .wal_prepares and write.offset == offset) {
            return write.ready_at.ns > (storage.ticks + ticks_min) * tick_ns;
        }
    }
    return false;
}

fn write_durable(sim: anytype, replica: u8, op: u64) bool {
    const header = sim.cluster.replicas[replica].journal.header_with_op(op) orelse return false;
    return !write_pending(sim, replica, op, 0) and
        sim.cluster.storages[replica].wal_prepares()[op % slots].header.checksum == header.checksum;
}

/// Does `replica` neither know op's header nor rule out that it once had the prepare?
fn unknown_and_faulty(sim: anytype, replica: u8, op: u64) bool {
    const journal = &sim.cluster.replicas[replica].journal;
    return journal.header_with_op(op) == null and journal.faulty.bit(journal.slot_for_op(op));
}

/// Waits until the packet simulator has cut exactly one backup off from both other replicas.
fn isolate(sim: anytype) bool {
    const net = &sim.cluster.network.packet_simulator;
    net.options.partition_probability = Ratio.zero();
    net.options.unpartition_probability = Ratio.zero();
    primary = for (sim.cluster.replicas[0..3]) |*r| {
        if (up(sim, r.replica) and r.status == .normal and r.primary()) break r.replica;
    } else {
        net.options.unpartition_probability = ratio(1, 1);
        return false;
    };
    const p = &sim.cluster.replicas[primary];
    for (sim.cluster.replicas[0..3], 0..) |*r, i| {
        if (sim.replica_crash_stability[i] != 0 or !up(sim, i) or r.status != .normal or
            r.view != p.view or r.syncing != .idle or
            (scenario == .corrupt and (r.op != p.op or r.commit_max != p.op)))
        {
            net.options.unpartition_probability = ratio(1, 1);
            return false;
        }
    }
    if (scenario == .corrupt and disk_faults_possible(sim, primary))
        give_up("only the primary's disk may be faulty here");
    if (!net.auto_partition_active) {
        net.options.partition_probability = ratio(1, 1);
        return false;
    }
    for (0..3) |i| {
        const c: u8 = @intCast(i);
        if (c == primary) continue;
        const b = 3 - primary - c;
        if (blocked(sim, primary, c) and blocked(sim, b, c) and
            !blocked(sim, primary, b) and !blocked(sim, b, primary) and
            (scenario != .corrupt or disk_faults_possible(sim, b)))
        {
            lagging = c;
            backup = b;
            log.info("schedule: tick={} replica {} is partitioned away at op={}; primary={} " ++
                "backup={}", .{ ticks, lagging, sim.cluster.replicas[c].op, primary, backup });
            return true;
        }
    }
    net.options.unpartition_probability = ratio(1, 1);
    return false;
}

/// May the simulator corrupt the next prepares on this replica's disk?
fn disk_faults_possible(sim: anytype, replica: u8) bool {
    const op = sim.cluster.replicas[replica].op;
    const sector = (op + 1) % slots / @divExact(constants.sector_size, @sizeOf(vsr.Header));
    return sim.cluster.storage_fault_atlas.faulty_wal_header_sectors[replica].isSet(sector);
}

/// Replies on their way from a replica to a client which are due within `ticks_max` ticks.
fn replies_in_flight(sim: anytype, ticks_min: u64, ticks_max: u64) u32 {
    const net = &sim.cluster.network.packet_simulator;
    const nodes: usize = net.options.node_count;
    const processes: usize = nodes + net.options.client_count;
    var count: u32 = 0;
    for (0..nodes) |source| {
        for (nodes..processes) |target| {
            for (net.links[source * processes + target].queue.items) |*link_packet| {
                if (link_packet.packet.header.command == .reply and
                    link_packet.ready_at.ns >= (net.ticks + ticks_min) * tick_ns and
                    link_packet.ready_at.ns <= (net.ticks + ticks_max) * tick_ns) count += 1;
            }
        }
    }
    return count;
}

pub fn before_tick(sim: anytype) void {
    if (scenario == .off or phase == .done) return;
    const net = &sim.cluster.network.packet_simulator;
    if (stock == null) {
        stock = .{
            .restart = sim.options.replica_restart_probability,
            .request = sim.options.request_probability,
            .partition = net.options.partition_probability,
            .unpartition = net.options.unpartition_probability,
            .loss = net.options.packet_loss_probability,
        };
        if (sim.options.cluster.replica_count != 3) give_up("not a three-replica cluster");
        if (net.options.partition_mode == .none or stock.?.partition.numerator == 0)
            give_up("this seed has no partitions");
        if (scenario == .corrupt and stock.?.loss.numerator == 0) give_up("no packet loss");
        if (scenario == .corrupt and sim.options.storage.read_fault_probability.numerator +
            sim.options.storage.write_fault_probability.numerator < 10)
            give_up("this seed has few disk faults");
    }
    if (sim.replica_reformats.count() > 0) give_up("the simulator chose to reformat a replica");
    for (0..3) |i| {
        if (phase != .start and phase != .isolate and sim.cluster.replica_health[i] == .up and
            sim.cluster.replica_health[i].up.paused) give_up("a replica is paused");
    }
    switch (scenario) {
        .off => unreachable,
        .torn => before_tick_torn(sim),
        .corrupt => before_tick_corrupt(sim),
    }
    if (phase == .done) {
        log.info("schedule: tick={} from here on nothing is controlled", .{ticks});
        sim.options.request_probability = stock.?.request;
        net.options.partition_probability = stock.?.partition;
        net.options.unpartition_probability = stock.?.unpartition;
        net.options.packet_loss_probability = stock.?.loss;
    }
}

fn before_tick_torn(sim: anytype) void {
    const p = &sim.cluster.replicas[primary];
    const b = &sim.cluster.replicas[backup];
    const c = &sim.cluster.replicas[lagging];
    // A torn write of a slot that was never used before leaves the log head uncertain.
    if (@max(p.op, b.op) + 2 >= slots) give_up("the log is about to wrap");
    switch (phase) {
        .start => if (p.op >= 3 or b.op >= 3 or c.op >= 3) {
            phase = .isolate;
        },
        .isolate => if (isolate(sim)) {
            phase = .prepare;
        },
        .prepare => {
            if (!up(sim, primary) or p.status != .normal or !p.primary() or
                !up(sim, backup) or b.status != .normal or b.view != p.view)
                give_up("the primary or the backup left normal status");
            const commit_max = @max(p.commit_max, b.commit_max, c.commit_max);
            if (b.op < 2 or b.op - 1 <= commit_max or p.op - commit_max >= pipeline_max) return;
            if (c.op >= b.op - 1) return;
            if (!write_pending(sim, backup, b.op - 1, 0) or !write_durable(sim, backup, b.op)) return;
            op_lost = b.op - 1;
            log.info("schedule: tick={} replica {}: op={} is still being written, op={} is " ++
                "durable; commit_max={}", .{ ticks, backup, op_lost, b.op, commit_max });
            crash(sim, backup);
            sim.options.request_probability = Ratio.zero();
            phase = .backup_down;
        },
        .backup_down => {
            if (!up(sim, primary) or p.status != .normal or !p.primary() or
                p.commit_max >= op_lost) give_up("the primary moved on");
            if (sim.replica_crash_stability[backup] != 0) return;
            const head_pending = write_pending(sim, primary, p.op, 2);
            if (p.op - p.commit_max >= pipeline_max and !head_pending)
                give_up("the pipeline is full");
            sim.options.request_probability = stock.?.request;
            if (p.op <= op_lost + 1 or !head_pending) return;
            sim.options.request_probability = Ratio.zero();
            restart(sim, backup);
            phase = .backup_up;
        },
        .backup_up => {
            if (!up(sim, backup) or b.status != .normal) give_up("the backup is not normal");
            if (!unknown_and_faulty(sim, backup, op_lost)) give_up("nothing was torn");
            if (!write_pending(sim, primary, p.op, 0)) give_up("the primary's write completed");
            log.info("schedule: tick={} replica {} is up again: op={} is unreadable, op={} is " ++
                "intact", .{ ticks, backup, op_lost, op_lost + 1 });
            if (sim.replica_crash_stability[primary] != 0) give_up("the primary is still stable");
            crash(sim, primary);
            phase = .primary_down;
        },
        .primary_down => {
            if (sim.replica_crash_stability[primary] != 0) return;
            restart(sim, primary);
            phase = .verify;
        },
        .verify => {
            if (!up(sim, primary) or p.status != .recovering_head)
                give_up("the primary's log head is certain");
            log.info("schedule: tick={} replica {} is up again: status={s}", .{
                ticks, primary, @tagName(p.status),
            });
            phase = .done;
        },
        .done => {},
    }
}

fn before_tick_corrupt(sim: anytype) void {
    const net = &sim.cluster.network.packet_simulator;
    const p = &sim.cluster.replicas[primary];
    const b = &sim.cluster.replicas[backup];
    const c = &sim.cluster.replicas[lagging];
    var clients: usize = 0; // Clients which are not evicted.
    for (0..sim.options.cluster.client_count) |i| {
        clients += @intFromBool(sim.cluster.client_eviction_reasons[i] == null);
    }
    if (clients < 2) give_up("fewer than two clients");
    const last = @min(pipeline_max, clients);
    const sent = sim.requests_sent - sim.cluster.client_eviction_requests_cancelled;
    const unsent = sim.options.requests_max - sent;
    const unanswered = sent - sim.requests_replied;

    // Lose replies that would complete the run too early.
    net.options.packet_loss_probability = stock.?.loss;
    if (phase == .prepare or phase == .backup_down) {
        if (unsent == 0 and unanswered <= replies_in_flight(sim, 0, 0) +
            replies_overdue(sim)) net.options.packet_loss_probability = ratio(1, 1);
    }

    switch (phase) {
        .start => {
            if (unsent > last) return;
            sim.options.request_probability = Ratio.zero();
            if (unanswered == 0) phase = .isolate;
        },
        .isolate => {
            for (0..3) |i| {
                if (sim.replica_releases[i] != sim.replica_releases_limit) return;
                if (sim.cluster.replicas[i].release.value !=
                    sim.cluster.replicas[0].release.value) return;
            }
            if (isolate(sim)) {
                sim.options.request_probability = stock.?.request;
                phase = .prepare;
            }
        },
        .prepare => {
            if (!up(sim, primary) or p.status != .normal or !p.primary() or
                !up(sim, backup) or b.status != .normal or b.view != p.view)
                give_up("the primary or the backup left normal status");
            if (unsent > 0 or p.commit_min != p.op or b.op != p.op or unanswered > 1) return;
            if (unanswered == 0) give_up("all replies arrived");
            if (sim.replica_crash_stability[backup] != 0) return;
            log.info("schedule: tick={} op={} is committed by the primary; one reply is " ++
                "outstanding", .{ ticks, p.commit_min });
            crash(sim, backup);
            phase = .backup_down;
        },
        .backup_down => {
            if (!up(sim, primary) or p.status != .normal or !p.primary())
                give_up("the primary moved on");
            if (unanswered == 0) give_up("all replies arrived");
            if (sim.replica_crash_stability[backup] != 0) return;
            if (sim.replica_crash_stability[primary] != 0) return;
            if (replies_overdue(sim) + replies_in_flight(sim, 0, 2) > 0) return;
            if (replies_in_flight(sim, 3, 1000) == 0) return;
            restart(sim, backup);
            phase = .backup_up;
        },
        .backup_up => {
            if (!up(sim, backup) or b.status != .normal) give_up("the backup is not normal");
            const uncommitted_min = @max(b.commit_max, c.commit_max) + 1;
            if (uncommitted_min >= b.op) give_up("the backup knows that everything is committed");
            for (uncommitted_min..b.op) |op| {
                if (unknown_and_faulty(sim, backup, op) and c.journal.header_with_op(op) == null) {
                    op_lost = op;
                    break;
                }
            } else give_up("nothing is corrupt");
            log.info("schedule: tick={} replica {} is up again: op={} is unreadable, op={} is " ++
                "intact; the last reply is in flight", .{ ticks, backup, op_lost, b.op });
            crash(sim, primary);
            phase = .done;
        },
        .primary_down, .verify => unreachable,
        .done => {},
    }
}

/// Replies that are deliverable already, e.g. because their path was clogged.
fn replies_overdue(sim: anytype) u32 {
    const net = &sim.cluster.network.packet_simulator;
    const nodes: usize = net.options.node_count;
    const processes: usize = nodes + net.options.client_count;
    var count: u32 = 0;
    for (0..nodes) |source| {
        for (nodes..processes) |target| {
            for (net.links[source * processes + target].queue.items) |*link_packet| {
                if (link_packet.packet.header.command == .reply and
                    link_packet.ready_at.ns < net.ticks * tick_ns) count += 1;
            }
        }
    }
    return count;
}

/// Prints what the replicas know about the lost op.
pub fn dump(sim: anytype, label: []const u8) void {
    if (op_lost == 0) return;
    log.info("{s}: core={b} reformatted replicas={}", .{
        label, sim.core.bits, sim.replica_reformats.count(),
    });
    for (sim.cluster.replicas) |*r| {
        if (r.standby()) continue;
        if (sim.cluster.replica_health[r.replica] != .up) {
            log.info("{s}: replica={} {s}", .{
                label, r.replica, @tagName(sim.cluster.replica_health[r.replica]),
            });
            continue;
        }
        log.info("{s}: replica={} status={s} view={} log_view={} op={} commit_max={}; " ++
            "op={}: header {s}, slot {s}", .{
            label,
            r.replica,
            @tagName(r.status),
            r.view,
            r.log_view,
            r.op,
            r.commit_max,
            op_lost,
            if (r.journal.header_with_op(op_lost) != null) "known" else "unknown",
            if (r.journal.faulty.bit(r.journal.slot_for_op(op_lost))) "faulty" else "not faulty",
        });
    }
}

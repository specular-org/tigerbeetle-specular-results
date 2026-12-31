//! A replica panics when it state-syncs to a checkpoint that names the reply it is still writing.
//!
//! This program drives an UNMODIFIED TigerBeetle cluster (production Replica, ClientReplies,
//! SuperBlock, Grid, StateMachine and Client code) in TigerBeetle's own deterministic simulator
//! (`vsr.testing.cluster`): only the network, the disks and the clocks are simulated. It is built
//! against the source tree from the outside, see test_bugMC-9_sync_reply_write.sh.
//!
//! What happens in every run:
//!   1. All clients register, client 0 sends one request (op X) and then has nothing more to send.
//!   2. One site loses its connection to the others.
//!        --scenario=peer    6 replicas, 2 per site. The site has the replicas 2 and 3.
//!        --scenario=client  3 replicas, 1 per site. The site has replica 2 and client 0.
//!   3. The clients 1, 2 and 3 keep the rest of the cluster busy for two checkpoints.
//!   4. The connection comes back. The replicas of the site commit what they have in their log
//!      (op X), start to write its reply, and learn that they have to state-sync.
//! No message is forged, no replica state is written, no source line of TigerBeetle is changed.
//!
//! --mode=natural  Nothing is steered: the moment of the partition and all latencies are random.
//!                 The latencies have the ranges of the VOPR (src/vopr.zig, options_swarm).
//! --mode=slow     Timing help only: all disks and links are fast, but the single write of client
//!                 0's reply on replica 2 takes --reply-write-ms.
//!
//! Controls (not part of the reproduction):
//! --control=restart  Crash replica 2 when the bad state is seen, and restart it one second later.
//! --control=fix      What the suggested fix does: a reply that is being written is not marked as
//!                    missing. The mark is cleared before replica 2 reads any message. This is the
//!                    only place that writes to a replica's memory.
//!
//! Exit status: 0 = the cluster converged without a panic, 134 = TigerBeetle panicked (SIGABRT),
//! 3 = the cluster did not converge.
const std = @import("std");
const stdx = @import("stdx");
const vsr = @import("vsr");

const assert = std.debug.assert;
const constants = vsr.constants;
const fuzz = stdx.fuzz;
const Ratio = stdx.PRNG.Ratio;

/// Default: the configuration of TigerBeetle's own simulator and unit tests.
/// With `long_log` the constants that decide how far a replica must lag, and how much it can write
/// at the same time, have their production values. (The simulated disk only supports messages and
/// blocks of one sector, 4 KiB. That limits the number of client slots to 14.)
const long_log = @import("harness_options").long_log;
pub const tigerbeetle_config = if (long_log) long_log_config: {
    var config = vsr.configs.test_min;
    const production = vsr.configs.default_production;
    config.cluster.clients_max = 14;
    config.cluster.journal_slot_count = production.cluster.journal_slot_count;
    config.cluster.lsm_compaction_ops = production.cluster.lsm_compaction_ops;
    config.cluster.pipeline_prepare_queue_max = production.cluster.pipeline_prepare_queue_max;
    config.cluster.view_change_headers_suffix_max =
        production.cluster.view_change_headers_suffix_max;
    config.process.journal_iops_read_max = production.process.journal_iops_read_max;
    config.process.journal_iops_write_max = production.process.journal_iops_write_max;
    config.process.grid_iops_read_max = production.process.grid_iops_read_max;
    config.process.grid_iops_write_max = production.process.grid_iops_write_max;
    break :long_log_config config;
} else vsr.configs.test_min;
pub const std_options: std.Options = .{ .log_level = .debug, .logFn = log_filtered };

const Cluster = vsr.testing.cluster.ClusterType(vsr.state_machine.StateMachineType);
const Release = vsr.testing.cluster.Release;
const Path = Cluster.Network.Path;
const Process = @FieldType(Path, "source");
const Account = vsr.tigerbeetle.Account;
const Transfer = vsr.tigerbeetle.Transfer;

const checkpoint_1 = vsr.Checkpoint.checkpoint_after(0);
const checkpoint_2 = vsr.Checkpoint.checkpoint_after(checkpoint_1);
const checkpoint_2_trigger = vsr.Checkpoint.trigger_for_checkpoint(checkpoint_2).?;

const releases = [_]Release{.{
    .release = vsr.Release.from(.{ .major = 0, .minor = 0, .patch = 1 }),
    .release_client_min = vsr.Release.from(.{ .major = 0, .minor = 0, .patch = 1 }),
}};

const Mode = enum { natural, slow };
const Scenario = enum { peer, client };
const Control = enum { none, restart, fix };

const CLIArgs = struct {
    seed: u64 = 1,
    mode: Mode = .natural,
    scenario: Scenario = .peer,
    /// Only for --mode=slow.
    reply_write_ms: u32 = 2_000,
    control: Control = .none,
    /// Print what the replicas of the site do.
    verbose: bool = false,
};

/// The replicas of the site are 2 and, with --scenario=peer, 3. --mode=slow and the controls only
/// change what happens on replica 2.
const lagging = 2;

var log_verbose = false;
var now_ms: u64 = 0;

fn log_filtered(
    comptime level: std.log.Level,
    comptime scope: @EnumLiteral(),
    comptime format: []const u8,
    args: anytype,
) void {
    // The messages of the replicas of the site that belong to the story.
    if (!log_verbose) return;
    if (scope != .replica and scope != .client_replies) return;
    var buffer: [4096]u8 = undefined;
    const line = std.fmt.bufPrint(&buffer, format, args) catch return;
    if (line.len == 0 or (line[0] != '0' + lagging and line[0] != '0' + lagging + 1)) return;
    const interesting = [_][]const u8{
        "sync_dispatch",        "sync started", "sync: ops",
        "write_reply",          "on_get_reply", "on_reply",
        "duplicate request",    "repeat reply", "read_reply",
        "client_table_entry_u", "sync: done",
    };
    for (interesting) |text| {
        if (std.mem.indexOf(u8, line, text) != null) {
            std.debug.print("[{d: >6} ms]     | {s}({s}): {s}\n", .{
                now_ms, @tagName(level), @tagName(scope), line,
            });
            return;
        }
    }
}

/// --control=fix: replica 2 gets its messages through this function.
const MessageBus = Cluster.MessageBus;
const OnMessages = @FieldType(MessageBus, "on_messages_callback");
const MessageBuffer = @typeInfo(@typeInfo(OnMessages).pointer.child).@"fn".params[1].type.?;
var control_test: *Test = undefined;
var control_on_messages: OnMessages = undefined;

fn on_messages_fixed(bus: *MessageBus, buffer: MessageBuffer) void {
    control_test.clear_mark();
    control_on_messages(bus, buffer);
}

/// What is known about client 0's reply on one replica of the site.
const Watch = struct {
    replica: u8,
    /// False while --control=restart keeps the replica down.
    up: bool = true,
    /// When the write of the reply started.
    reply_write_start: ?u64 = null,
    /// --mode=slow: when that write is done, on the clock of the simulated disk.
    reply_write_ready_ns: u64 = 0,
    /// When the reply became "missing" and "being written" at the same time.
    window_start: ?u64 = null,
};

const Test = struct {
    cluster: *Cluster,
    args: CLIArgs,
    ticks: u64 = 0,
    transfer_id: u128 = 1,
    watches: [2]Watch = .{ .{ .replica = lagging }, .{ .replica = lagging + 1 } },
    window_seen: bool = false,

    fn print(t: *const Test, comptime format: []const u8, args: anytype) void {
        std.debug.print("[{d: >6} ms] " ++ format ++ "\n", .{t.ticks * constants.tick_ms} ++ args);
    }

    fn tick(t: *Test) void {
        if (t.args.mode == .slow) t.slow_reply_write();
        t.cluster.tick();
        t.ticks += 1;
        now_ms = t.ticks * constants.tick_ms;
        for (t.watches[0..if (t.args.scenario == .peer) 2 else 1]) |*watch| {
            if (watch.up) t.observe(watch);
        }
        if (t.args.control == .fix) t.clear_mark();
    }

    /// --control=fix: a reply that is being written is not missing.
    fn clear_mark(t: *Test) void {
        const replica = &t.cluster.replicas[lagging];
        const replies = &replica.client_replies;
        var writes = replies.writes.iterate();
        while (writes.next()) |write| {
            const header = write.message.header;
            const entry = replica.client_sessions.get(header.client) orelse continue;
            const slot = replica.client_sessions.get_slot_for_client(header.client).?;
            if (entry.header.checksum == header.checksum and replies.faulty.is_set(slot.index)) {
                replies.faulty.unset(slot.index);
                t.print("control: the mark of the reply of op {} is cleared", .{header.op});
            }
        }
    }

    /// Timing help: the disk of the lagging replica needs `reply_write_ms` for the write of client
    /// 0's reply. All other I/O stays as it is.
    fn slow_reply_write(t: *Test) void {
        const watch = &t.watches[0];
        const storage = &t.cluster.storages[watch.replica];
        const Write = Cluster.Storage.Write;
        var writes: stdx.BoundedArrayType(*Write, 256) = .{};
        while (storage.writes.pop()) |write| writes.push(write);
        for (writes.slice()) |write| {
            if (write.zone == .client_replies and write.offset == 0 and
                watch.reply_write_start != null)
            {
                write.ready_at.ns = @max(write.ready_at.ns, watch.reply_write_ready_ns);
            }
            storage.writes.push(write);
        }
    }

    /// Reads the state of a replica of the site, for the report. Changes nothing.
    fn observe(t: *Test, watch: *Watch) void {
        const replica = &t.cluster.replicas[watch.replica];
        const replies = &replica.client_replies;
        const client = t.cluster.clients[0].?.id;

        var write_checksum: ?u128 = null;
        var write_op: u64 = 0;
        var writes = replies.writes.iterate();
        while (writes.next()) |write| {
            if (write.message.header.client != client) continue;
            if (write.message.header.operation == .register) continue;
            write_checksum = write.message.header.checksum;
            write_op = write.message.header.op;
        }
        if (write_checksum != null and watch.reply_write_start == null) {
            watch.reply_write_start = t.ticks;
            watch.reply_write_ready_ns = std.time.ns_per_ms * t.args.reply_write_ms +
                t.cluster.storages[watch.replica].ticks * constants.tick_ms * std.time.ns_per_ms;
            t.print("R{} starts to write the reply of op {} (commit_min={})", .{
                watch.replica, write_op, replica.commit_min,
            });
        }
        const writing_ms = (t.ticks - (watch.reply_write_start orelse t.ticks)) * constants.tick_ms;
        if (write_checksum == null and watch.reply_write_start != null) {
            t.print("R{} finished all writes of the reply after {} ms", .{
                watch.replica, writing_ms,
            });
            watch.reply_write_start = null;
        }

        const slot = replica.client_sessions.get_slot_for_client(client);
        const window = write_checksum != null and slot != null and
            replica.client_sessions.get(client).?.header.checksum == write_checksum.? and
            replies.faulty.is_set(slot.?.index);
        if (window and watch.window_start == null) {
            watch.window_start = t.ticks;
            t.window_seen = true;
            t.print("R{} synced to checkpoint {}: the reply of op {} is marked missing while " ++
                "R{} is writing exactly this reply (since {} ms)", .{
                watch.replica, replica.op_checkpoint(), write_op, watch.replica, writing_ms,
            });
        }
        if (!window and watch.window_start != null) {
            t.print("R{} is consistent again after {} ms", .{
                watch.replica, (t.ticks - watch.window_start.?) * constants.tick_ms,
            });
            watch.window_start = null;
        }
    }

    /// Whether a process belongs to the site that loses its connection.
    fn in_site(t: *const Test, process: Process) bool {
        return switch (process) {
            .replica => |replica| replica == lagging or
                (replica == lagging + 1 and t.args.scenario == .peer),
            .client => |client| t.args.scenario == .client and
                client == t.cluster.clients[0].?.id,
        };
    }

    /// Cuts the site from all other processes, or connects it again.
    fn site(t: *Test, up: bool) void {
        const LinkFilter = @TypeOf(t.cluster.network.link_filter(undefined).*);
        const filter: LinkFilter = if (up) .initFull() else .initEmpty();

        var processes: stdx.BoundedArrayType(Process, 16) = .{};
        for (0..t.cluster.options.replica_count) |replica| {
            processes.push(.{ .replica = @intCast(replica) });
        }
        for (t.cluster.clients) |client| processes.push(.{ .client = client.?.id });
        for (processes.slice()) |inside| {
            if (!t.in_site(inside)) continue;
            for (processes.slice()) |outside| {
                if (t.in_site(outside)) continue;
                const network = t.cluster.network;
                network.link_filter(.{ .source = inside, .target = outside }).* = filter;
                network.link_filter(.{ .source = outside, .target = inside }).* = filter;
            }
        }
    }

    fn idle(t: *const Test, client_index: usize) bool {
        return t.cluster.clients[client_index].?.request_inflight == null;
    }

    fn request(t: *Test, client_index: usize) void {
        const client = &t.cluster.clients[client_index].?;
        assert(client.request_inflight == null);
        if (client.request_number == 0) return t.cluster.register(client_index);

        const accounts = client_index == 0;
        const message = client.get_message();
        const body = message.buffer[@sizeOf(vsr.Header)..];
        var encoder = vsr.multi_batch.MultiBatchEncoder.init(body, .{ .element_size = 128 });
        const target = encoder.writable().?;
        if (accounts) {
            const events: []Account = @alignCast(std.mem.bytesAsSlice(Account, target[0..256]));
            for (events, 1..) |*event, id| {
                event.* = std.mem.zeroInit(Account, .{ .id = id, .ledger = 1, .code = 1 });
            }
        } else {
            const events: []Transfer = @alignCast(std.mem.bytesAsSlice(Transfer, target[0..256]));
            for (events) |*event| {
                event.* = std.mem.zeroInit(Transfer, .{
                    .id = t.transfer_id,
                    .debit_account_id = 1,
                    .credit_account_id = 2,
                    .amount = 1,
                    .ledger = 1,
                    .code = 1,
                });
                t.transfer_id += 1;
            }
        }
        encoder.add(256);
        t.cluster.request(
            client_index,
            if (accounts) .create_accounts else .create_transfers,
            message,
            encoder.finish(),
        );
    }

    fn converged(t: *const Test) bool {
        for (t.cluster.clients, 0..) |_, client_index| {
            if (!t.idle(client_index)) return false;
        }
        const reference = &t.cluster.replicas[0];
        for (t.cluster.replicas) |*replica| {
            if (replica.status != .normal) return false;
            if (replica.syncing != .idle) return false;
            if (replica.commit_min != reference.commit_min) return false;
            if (replica.client_replies.writes.executing() != 0) return false;
            if (!replica.sync_content_done()) return false;
        }
        return true;
    }
};

pub fn main(init: std.process.Init) !void {
    const gpa = init.gpa;
    var flags = stdx.Flags.init(gpa);
    defer flags.deinit(gpa);
    const args = flags.parse(CLIArgs, init.minimal.args);
    log_verbose = args.verbose;

    var prng = stdx.PRNG.from_seed(args.seed);
    const natural = args.mode == .natural;
    const ms = fuzz.range_inclusive_ms;

    // natural: the ranges of options_swarm() in src/vopr.zig. slow: a fast LAN and fast disks.
    const read_latency_min = if (natural) ms(&prng, 0, 30) else ms(&prng, 0, 1);
    const write_latency_min = if (natural) ms(&prng, 0, 30) else ms(&prng, 0, 1);
    const flush_latency_min = if (natural) ms(&prng, 0, 100) else ms(&prng, 0, 1);
    const read_latency_mean = ms(&prng, read_latency_min, @as(u64, if (natural) 100 else 5));
    const write_latency_mean = ms(&prng, write_latency_min, @as(u64, if (natural) 1_000 else 5));
    const flush_latency_mean = ms(&prng, flush_latency_min, @as(u64, if (natural) 1_000 else 5));
    const delay_min = if (natural) ms(&prng, 0, 30) else ms(&prng, 0, 1);
    const delay_mean = if (natural) ms(&prng, 30, 100) else ms(&prng, 1, 5);

    const replica_count: u8 = if (args.scenario == .peer) 6 else 3;
    const storage_size_limit = vsr.sector_floor(200 * stdx.MiB);
    const cluster = try Cluster.init(gpa, .{
        .cluster = .{
            .cluster_id = 0,
            .replica_count = replica_count,
            .standby_count = 0,
            .client_count = 4,
            .storage_size_limit = storage_size_limit,
            .seed = prng.int(u64),
            .releases = &releases,
            .client_release = releases[0].release,
            .reformats_max = 0,
            .state_machine = .{
                .batch_size_limit = constants.message_body_size_max,
                .lsm_forest_compaction_block_count = 128 +
                    Cluster.StateMachine.Forest.Options.compaction_block_count_min,
                .lsm_forest_node_count = 4096,
                .cache_entries_accounts = 256,
                .cache_entries_transfers = 0,
                .cache_entries_transfers_pending = 0,
                .log_trace = false,
                .aof_recovery = false,
            },
        },
        .network = .{
            .node_count = replica_count,
            .client_count = 4,
            .seed = prng.int(u64),
            .one_way_delay_min = delay_min,
            .one_way_delay_mean = delay_mean,
            .path_maximum_capacity = 20,
            .path_clog_duration_mean = .{ .ns = 0 },
            .path_clog_probability = Ratio.zero(),
        },
        .storage = .{
            .size = storage_size_limit,
            .seed = prng.int(u64),
            .read_latency_min = read_latency_min,
            .read_latency_mean = read_latency_mean,
            .write_latency_min = write_latency_min,
            .write_latency_mean = write_latency_mean,
            .flush_latency_min = flush_latency_min,
            .flush_latency_mean = flush_latency_mean,
        },
        .storage_fault_atlas = .{
            .faulty_superblock = false,
            .faulty_wal_headers = false,
            .faulty_wal_prepares = false,
            .faulty_client_replies = false,
            .faulty_grid = false,
        },
        .callbacks = .{},
    });

    var t: Test = .{ .cluster = cluster, .args = args };
    std.debug.print("config={s} (client slots={}, checkpoint every {} ops) ", .{
        if (long_log) "long_log" else "test_min",
        constants.clients_max,
        constants.vsr_checkpoint_ops,
    });
    std.debug.print("seed={} mode={s} scenario={s} control={s} replicas={} mean latencies: " ++
        "disk write {} ms, disk read {} ms, network {} ms\n", .{
        args.seed,
        @tagName(args.mode),
        @tagName(args.scenario),
        @tagName(args.control),
        replica_count,
        write_latency_mean.ns / std.time.ns_per_ms,
        read_latency_mean.ns / std.time.ns_per_ms,
        delay_mean.ns / std.time.ns_per_ms,
    });
    if (args.control == .fix) {
        const bus = cluster.network.get_message_bus(.{ .replica = lagging });
        control_test = &t;
        control_on_messages = bus.on_messages_callback;
        bus.on_messages_callback = on_messages_fixed;
    }
    const ticks_max = 60 * 60 * 100; // One simulated hour.

    // 1. Client 0 registers first, so it has slot 0. Then the others register.
    t.request(0);
    while (!t.idle(0)) t.tick();
    for (1..4) |client_index| t.request(client_index);
    while (!t.converged()) t.tick();

    // 2. Client 0 sends its request, and the site loses its connection.
    const op_x = cluster.replicas[0].commit_min + 1;
    t.request(0);
    if (natural) {
        for (0..prng.int_inclusive(u32, 100)) |_| t.tick(); // At most 1 s later.
    } else {
        while (cluster.replicas[lagging].op < op_x) t.tick();
    }
    t.site(false);
    t.print("the site is cut off: R2 has op={} commit_min={}", .{
        cluster.replicas[lagging].op, cluster.replicas[lagging].commit_min,
    });

    // 3. The rest of the cluster goes on until checkpoint 2 is durable, so R2 can sync to it.
    const commit_target = checkpoint_2_trigger + constants.pipeline_prepare_queue_max + 1 +
        (if (natural) prng.int_inclusive(u64, 12) else 1);
    while (cluster.replicas[0].commit_min < commit_target) {
        for (1..4) |client_index| if (t.idle(client_index)) t.request(client_index);
        t.tick();
        if (t.ticks > ticks_max) {
            t.print("the rest of the cluster did not reach op {}", .{commit_target});
            std.process.exit(3);
        }
    }

    // 4. The connection comes back.
    t.site(true);
    t.print("the site is connected again: R0 has commit_min={} checkpoint={}, " ++
        "R2 has op={} commit_min={}", .{
        cluster.replicas[0].commit_min,
        cluster.replicas[0].op_checkpoint(),
        cluster.replicas[lagging].op,
        cluster.replicas[lagging].commit_min,
    });
    while (!t.converged()) {
        t.tick();
        const watch = &t.watches[0];
        if (args.control == .restart and watch.window_start != null) {
            t.print("control: R2 crashes and is started again after 1 s", .{});
            watch.* = .{ .replica = lagging, .up = false };
            cluster.replica_crash(lagging);
            for (0..100) |_| t.tick();
            try cluster.replica_restart(lagging);
            watch.up = true;
        }
        if (t.ticks > ticks_max) {
            t.print("did not converge", .{});
            std.process.exit(3);
        }
    }
    t.print("converged without a panic: all replicas at commit_min={}, window_seen={}", .{
        cluster.replicas[0].commit_min, t.window_seen,
    });
}

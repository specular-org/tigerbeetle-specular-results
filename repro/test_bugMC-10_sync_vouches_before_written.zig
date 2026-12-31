// -------------------------------------------------------------------------------------------------
// Reproduction: a replica that state syncs acknowledges ops which claim that it has its checkpoint,
// while a block of this checkpoint is still being written to its disk.
//
// test_bugMC-10_sync_vouches_before_written.sh appends this file to src/vsr/replica_test.zig and
// runs it. It uses the test framework of that file. No message is dropped or changed, and no state
// is edited: replicas stop and start, and one disk write is slow.
//
// Cast (3 replicas; checkpoint 39 is created when op 43 commits):
//   a0  the primary. It creates checkpoint 39, and is lost for good later.
//   b1  goes offline after it has acknowledged op 43, before it learns that op 43 is committed.
//       It has checkpoint 19, and all ops up to 43 in its log.
//   b2  was offline for a while, and state syncs to checkpoint 39.
//
// Ops > 47 only commit if a quorum of replicas has checkpoint 39 (see `vsr.Checkpoint.durable()`),
// so whoever acknowledges op 48 claims to have the checkpoint.
// -------------------------------------------------------------------------------------------------
const SyncVouch = struct {
    const Storage = @import("../testing/storage.zig").Storage;

    /// The first op whose prepare_ok claims "I have checkpoint 39".
    const vouch_op = checkpoint_2_prepare_ok_max + 1;
    const unlimited = std.math.maxInt(u64);

    const Options = struct {
        seed: u64 = 123,
        /// Read-only requests use up op numbers, but create no tables.
        read_only: bool = false,
        /// The moment when b1 goes offline.
        b1_leaves: enum {
            /// When a0 commits op 43. b1 doesn't know yet that the op is committed.
            trigger_committed,
            /// Later: the log on b1's disk proves that op 43 is committed, but b1 hasn't finished
            /// its own checkpoint 39 yet.
            trigger_proved,
        } = .trigger_committed,
        /// Mean read latency of b1's disk: before it goes offline, and after the restart. The
        /// latter determines how long b1 needs to replay its log (24 ops here, up to 992 in
        /// production).
        b1_read_ms: [2]u64 = .{ 50, 50 },
        /// The write that hangs on the disk of b2.
        hang: union(enum) {
            none,
            /// The client sessions block of checkpoint 39.
            checkpoint_block,
            /// Any write that is in progress this long after b2 was started.
            any_at_ms: u64,
        },
        /// The moment when b2 loses power, and a0 is lost.
        power_loss: union(enum) {
            /// As soon as the log on b2's disk proves that `vouch_op` is committed, but at the
            /// latest 15 s after b2 was started.
            vouched,
            /// The same, but not before the write has completed. (Control.)
            vouched_and_written,
            /// This long after b2 was started, whatever it is doing.
            at_ms: u64,
        },
        verbose: bool = false,
    };

    /// A block that belongs to the checkpoint itself: free set, client sessions, or manifest.
    const Block = struct { name: []const u8, address: u64, checksum: u128, submitted_ms: u64 };

    /// Messages from b2 to b1 after the restart.
    var sent_join_view: u64 = 0;
    var sent_get_blocks: u64 = 0;

    options: Options,
    t: *TestContext,
    c: TestClients,
    a0: TestReplicas,
    b1: TestReplicas,
    b2: TestReplicas,
    /// One write of b2 has been slowed down. `block` is set if it writes a block of the checkpoint.
    hung: bool = false,
    block: ?Block = null,

    fn init(options: Options) !SyncVouch {
        const t = try TestContext.init(.{ .replica_count = 3, .seed = options.seed });
        return .{
            .options = options,
            .t = t,
            .c = t.clients(.{}),
            .a0 = t.replica(.A0),
            .b1 = t.replica(.B1),
            .b2 = t.replica(.B2),
        };
    }

    fn deinit(s: *SyncVouch) void {
        s.t.deinit();
    }

    /// Only run the batch?
    fn batch() bool {
        return std.testing.environ.getPosix("BATCH_COUNT") != null;
    }

    // -- helpers ----------------------------------------------------------------------------------

    /// Time since the start of the cluster. (The clock of a client never stops.)
    fn now_ms(s: *const SyncVouch) u64 {
        return s.t.cluster.client_times[0].ticks * constants.tick_ms;
    }

    fn say(s: *const SyncVouch, comptime format: []const u8, args: anytype) void {
        if (!s.options.verbose) return;
        const ms = s.now_ms();
        std.debug.print("[{d:>5}.{d:0>2} s] " ++ format ++ "\n", .{
            ms / 1000, (ms % 1000) / 10,
        } ++ args);
    }

    fn say_replica(s: *const SyncVouch, comptime name: []const u8, r: TestReplicas) void {
        if (r.health() != .up) return s.say("    " ++ name ++ ": {s}", .{@tagName(r.health())});
        s.say("    " ++ name ++ ": status={s} view={} op={} commit={}/{} checkpoint={} " ++
            "state_machine_opened={}", .{
            @tagName(r.status()),     r.view(),
            r.op_head(),              r.commit(),
            r.commit_max(),           r.op_checkpoint(),
            r.state_machine_opened(),
        });
    }

    fn send(s: *SyncVouch, client_index: usize) void {
        const client = &s.t.cluster.clients[client_index].?;
        assert(client.request_inflight == null);
        if (client.request_number == 0) return s.t.cluster.register(client_index);

        const message = client.get_message();
        if (s.options.read_only) {
            const request = message.build(.request);
            request.header.* = .{
                .client = client.id,
                .request = 0, // Set by raw_request().
                .cluster = client.cluster,
                .command = .request,
                .release = client.release,
                .operation = .noop,
                .size = @sizeOf(vsr.Header),
                .previous_request_latency = 0,
            };
            client.raw_request(struct {
                fn callback(
                    _: u128,
                    _: vsr.Operation,
                    _: u64,
                    _: []align(constants.cache_line_size) const u8,
                ) void {}
            }.callback, 0, request);
        } else {
            const body_size = 123;
            @memset(message.buffer[@sizeOf(vsr.Header)..][0..body_size], 42);
            s.t.cluster.request(client_index, .echo, message, body_size);
        }
    }

    /// One tick. A client sends its next request when the previous one is answered, until
    /// `requests` have been sent in total.
    fn tick(s: *SyncVouch, requests: u64) void {
        // (The cluster has more clients, but they are reserved for `replica_reformat()`.)
        const clients = s.t.cluster.clients[0..s.t.cluster.options.client_count];
        var sent: u64 = s.c.replies();
        for (clients) |*client| sent += @intFromBool(client.*.?.request_inflight != null);
        for (clients, 0..) |*client, client_index| {
            if (sent >= requests) break;
            if (client.*.?.request_inflight != null) continue;
            s.send(client_index);
            sent += 1;
        }
        s.t.cluster.tick();
    }

    fn run_ms(s: *SyncVouch, ms: u64) void {
        for (0..ms / constants.tick_ms) |_| s.tick(unlimited);
    }

    fn block_header(write: *const Storage.Write) ?vsr.Header.Block {
        if (write.zone != .grid) return null;
        return std.mem.bytesToValue(vsr.Header.Block, write.buffer[0..@sizeOf(vsr.Header)]);
    }

    /// Called after every tick. Gives one write of b2 a later completion time.
    fn hang_write(s: *SyncVouch, started_ms: u64) void {
        if (s.hung) return;
        const storage = &s.t.cluster.storages[s.b2.index()];
        const index: usize = switch (s.options.hang) {
            .none => return,
            .checkpoint_block => for (storage.writes.items, 0..) |write, index| {
                if (s.b2.op_checkpoint() != checkpoint_2) continue;
                const header = block_header(write) orelse continue;
                if (header.block_type == .client_sessions) break index;
            } else return,
            .any_at_ms => |ms| index: {
                if (s.now_ms() < started_ms + ms) return;
                if (storage.writes.items.len == 0) return;
                break :index @intCast(s.options.seed % storage.writes.items.len);
            },
        };
        const write = storage.writes.pop_index(index).?;
        const hang_ms: u64 = switch (s.options.power_loss) {
            .vouched_and_written => 10_000,
            .vouched, .at_ms => 24 * 60 * 60 * 1_000,
        };
        write.ready_at.ns += hang_ms * std.time.ns_per_ms;
        storage.writes.push(write);
        s.hung = true;

        const header = block_header(write) orelse return;
        switch (header.block_type) {
            .free_set, .client_sessions, .manifest => {},
            else => return,
        }
        s.block = .{
            .name = @tagName(header.block_type),
            .address = header.address,
            .checksum = header.checksum,
            .submitted_ms = s.now_ms(),
        };
        s.say("b2 received the {s} block of checkpoint {} (address={}). The write hangs", .{
            @tagName(header.block_type), s.b2.op_checkpoint(), header.address,
        });
    }

    /// Does the disk of the replica have the block?
    fn on_disk(s: *const SyncVouch, r: TestReplicas, block: Block) bool {
        const data = s.t.cluster.storages[r.index()].grid_block(block.address) orelse return false;
        const header = std.mem.bytesToValue(vsr.Header, data[0..@sizeOf(vsr.Header)]);
        return header.checksum == block.checksum;
    }

    /// Does the log on the disk of the replica prove that the op is committed?
    fn log_proves_commit(s: *const SyncVouch, r: TestReplicas, op: u64) bool {
        const replica = &s.t.cluster.replicas[r.index()];
        for (replica.journal.headers) |*header| {
            if (header.operation == .reserved) continue;
            if (header.op < r.op_checkpoint() or !replica.journal.has_prepare(header)) continue;
            if (header.commit >= op) return true;
            if (header.op >= op + constants.pipeline_prepare_queue_max) return true;
        }
        return false;
    }

    // -- the scenario -----------------------------------------------------------------------------

    /// Runs until b2 has lost power and a0 is lost. Returns whether a0 committed `vouch_op` before.
    fn until_power_loss(s: *SyncVouch) !bool {
        // All replicas commit a few ops, then b2 goes offline.
        while (s.b2.commit() < 5) s.tick(5);
        s.b2.stop();

        // a0 commits op 43, which b1 has acknowledged. b1 goes offline before it has checkpoint 39.
        // a0 creates checkpoint 39.
        const b1_storage = &s.t.cluster.storages[s.b1.index()];
        b1_storage.options.read_latency_mean = .ms(s.options.b1_read_ms[0]);
        while (switch (s.options.b1_leaves) {
            .trigger_committed => s.a0.commit() < checkpoint_2_trigger,
            .trigger_proved => !s.log_proves_commit(s.b1, checkpoint_2_trigger),
        }) s.tick(unlimited);
        s.say("b1 goes offline", .{});
        s.say_replica("b1", s.b1);
        try expectEqual(s.b1.op_checkpoint(), checkpoint_1);
        s.b1.stop();
        b1_storage.options.read_latency_mean = .ms(s.options.b1_read_ms[1]);
        while (s.a0.op_checkpoint() != checkpoint_2) s.tick(unlimited);
        s.say("b2 is started", .{});
        s.say_replica("a0", s.a0);

        try s.b2.open();
        const started_ms = s.now_ms();
        var opened = false;
        var vouched = false;
        while (true) {
            s.tick(unlimited);
            s.hang_write(started_ms);
            if (!opened and s.b2.op_checkpoint() == checkpoint_2 and s.b2.state_machine_opened()) {
                opened = true;
                s.say("b2 has opened checkpoint {}", .{checkpoint_2});
            }
            if (!vouched and s.a0.commit() >= vouch_op) {
                vouched = true;
                s.say("a0 has committed op {}: b2 has claimed to have checkpoint {}", .{
                    s.a0.commit(), checkpoint_2,
                });
                if (s.block) |block| s.say("    block on disk: a0={} b2={}", .{
                    s.on_disk(s.a0, block), s.on_disk(s.b2, block),
                });
            }
            const elapsed_ms = s.now_ms() - started_ms;
            const proved = vouched and s.log_proves_commit(s.b2, vouch_op);
            const written = s.block != null and s.on_disk(s.b2, s.block.?);
            if (switch (s.options.power_loss) {
                .vouched => proved or elapsed_ms >= 15_000,
                .vouched_and_written => proved and written,
                .at_ms => |ms| elapsed_ms >= ms,
            }) break;
        }
        s.say("b2 loses power, a0 is lost for good", .{});
        s.say_replica("a0", s.a0);
        s.say_replica("b2", s.b2);
        if (s.block) |block| {
            s.say("    {} ms after the write was submitted: block on disk: b2={}", .{
                s.now_ms() - block.submitted_ms, s.on_disk(s.b2, block),
            });
        }
        s.b2.stop();
        s.a0.stop();
        return vouched;
    }

    /// The servers of b1 and b2 reboot, and are online again. All links work.
    fn restart_b1_b2(s: *SyncVouch) !void {
        s.run_ms(10_000);
        try s.b1.open();
        try s.b2.open();
        sent_join_view = 0;
        sent_get_blocks = 0;
        s.b2.drop_fn(.B1, .outgoing, struct {
            fn count(message: *const Message) bool {
                sent_join_view += @intFromBool(message.header.command == .join_view);
                sent_get_blocks += @intFromBool(message.header.command == .get_blocks);
                return false; // Don't drop it.
            }
        }.count);
        s.say("b1 and b2 are online again", .{});
        s.say_replica("b1", s.b1);
        s.say_replica("b2", s.b2);
        if (s.block) |block| s.say("    block on disk: b1={} b2={}", .{
            s.on_disk(s.b1, block), s.on_disk(s.b2, block),
        });
    }

    /// Runs until a client gets a reply, at most `wait_ms`. Returns whether it got one.
    fn available(s: *SyncVouch, wait_ms: u64) bool {
        const replies = s.c.replies();
        const start_ms = s.now_ms();
        const view = @max(s.b1.view(), s.b2.view());
        while (s.now_ms() < start_ms + wait_ms) {
            s.tick(unlimited);
            if (s.c.replies() > replies) {
                s.say("AVAILABLE: first reply after {} ms", .{s.now_ms() - start_ms});
                return true;
            }
        }
        s.say("UNAVAILABLE: no reply in {} s, {} clients wait, {} view changes were started", .{
            wait_ms / 1000,
            s.t.cluster.options.client_count,
            @max(s.b1.view(), s.b2.view()) - view,
        });
        return false;
    }
};

test "sync vouch: block write hangs, power loss, primary lost: the other two replicas recover" {
    if (SyncVouch.batch()) return error.SkipZigTest;
    var s = try SyncVouch.init(.{
        .hang = .checkpoint_block,
        .power_loss = .vouched,
        .verbose = true,
    });
    defer s.deinit();
    std.debug.print("\n", .{});

    _ = try s.until_power_loss();
    try s.restart_b1_b2();
    if (std.testing.environ.getPosix("SYNC_VOUCH_LOG") != null) {
        // Show the logs of b1 (replica 2) and b2 (replica 0) for 30 s.
        std.testing.log_level = .info;
        s.run_ms(30_000);
        std.testing.log_level = .err;
    }
    const ok = s.available(600_000);
    s.say_replica("b1", s.b1);
    s.say_replica("b2", s.b2);
    s.say("    messages from b2 to b1: {} join_view, {} get_blocks", .{
        SyncVouch.sent_join_view, SyncVouch.sent_get_blocks,
    });
    if (!ok) return error.ClusterUnavailable;
}

test "sync vouch: the same, then b1 and b2 are restarted, and a0 is replaced" {
    if (SyncVouch.batch()) return error.SkipZigTest;
    var s = try SyncVouch.init(.{
        .hang = .checkpoint_block,
        .power_loss = .vouched,
        .verbose = true,
    });
    defer s.deinit();
    std.debug.print("\n", .{});

    _ = try s.until_power_loss();
    try s.restart_b1_b2();
    if (s.available(60_000)) return;

    for (0..3) |round| {
        s.run_ms(1_700 * round);
        s.say("restart b1", .{});
        s.b1.stop();
        try s.b1.open();
        if (s.available(60_000)) return;

        s.say("restart b2", .{});
        s.b2.stop();
        try s.b2.open();
        if (s.available(60_000)) return;

        s.say("restart b1 and b2", .{});
        s.b1.stop();
        s.b2.stop();
        try s.b1.open();
        try s.b2.open();
        if (s.available(60_000)) return;
    }

    s.say("a0 gets a new disk: tigerbeetle recover", .{});
    try s.a0.open_reformat();
    if (s.available(300_000)) return;
    s.say_replica("a0", s.a0);
    s.say_replica("b1", s.b1);
    s.say_replica("b2", s.b2);
    return error.ClusterUnavailable;
}

// Here b1 leaves later: its log proves that op 43 is committed, so after the restart it replays the
// log to create checkpoint 39 itself. The next view change starts after about 6 s, and interrupts
// the replay.
test "sync vouch: the log of b1 proves the checkpoint, but the replay takes longer than 6 s" {
    try test_b1_replay(400);
}

test "sync vouch: control: the log of b1 proves the checkpoint, and the replay is fast" {
    try test_b1_replay(50);
}

fn test_b1_replay(b1_read_ms: u64) !void {
    if (SyncVouch.batch()) return error.SkipZigTest;
    var s = try SyncVouch.init(.{
        .seed = 6,
        .b1_leaves = .trigger_proved,
        .b1_read_ms = .{ 400, b1_read_ms },
        .hang = .checkpoint_block,
        .power_loss = .vouched,
        .verbose = true,
    });
    defer s.deinit();
    std.debug.print("\n", .{});

    _ = try s.until_power_loss();
    try s.restart_b1_b2();
    const ok = s.available(600_000);
    s.say_replica("b1", s.b1);
    s.say_replica("b2", s.b2);
    if (!ok) return error.ClusterUnavailable;
}

test "sync vouch: control: the block write completes before the power loss" {
    if (SyncVouch.batch()) return error.SkipZigTest;
    var s = try SyncVouch.init(.{
        .hang = .checkpoint_block,
        .power_loss = .vouched_and_written,
        .verbose = true,
    });
    defer s.deinit();
    std.debug.print("\n", .{});

    try expect(try s.until_power_loss());
    try s.restart_b1_b2();
    if (!s.available(600_000)) return error.ClusterUnavailable;
}

test "sync vouch: control: a0 comes back with its disk" {
    if (SyncVouch.batch()) return error.SkipZigTest;
    var s = try SyncVouch.init(.{
        .hang = .checkpoint_block,
        .power_loss = .vouched,
        .verbose = true,
    });
    defer s.deinit();
    std.debug.print("\n", .{});

    _ = try s.until_power_loss();
    try s.restart_b1_b2();
    _ = s.available(60_000);
    s.say("a0 is online again", .{});
    try s.a0.open();
    if (!s.available(600_000)) return error.ClusterUnavailable;
}

// Many seeds: BATCH_SEED (first), BATCH_COUNT, BATCH_READ_ONLY=1, and BATCH_MODE:
//   natural   no write hangs. b2 loses power 10 ms - 20 s after it was started.
//   any       a random write of b2 hangs (0 - 5 s after it was started), and b2 loses power
//             10 ms - 15 s later.
//   targeted  the client sessions block hangs, b2 loses power once it has vouched for the
//             checkpoint.
test "sync vouch: batch" {
    const env = struct {
        fn int(name: []const u8) ?u64 {
            const text = std.testing.environ.getPosix(name) orelse return null;
            return std.fmt.parseInt(u64, text, 10) catch @panic("bad number");
        }
    };
    const count = env.int("BATCH_COUNT") orelse return error.SkipZigTest;
    const first = env.int("BATCH_SEED").?;
    const mode = std.meta.stringToEnum(
        enum { natural, any, targeted },
        std.testing.environ.getPosix("BATCH_MODE").?,
    ).?;
    std.debug.print("\n", .{});
    for (first..first + count) |seed| {
        var prng = stdx.PRNG.from_seed(seed);
        const hang_at_ms = prng.range_inclusive(u64, 0, 5_000);
        const loss_at_ms = switch (mode) {
            .natural => prng.range_inclusive(u64, 10, 20_000),
            .any, .targeted => hang_at_ms + prng.range_inclusive(u64, 10, 15_000),
        };
        var s = try SyncVouch.init(.{
            .seed = seed,
            .read_only = env.int("BATCH_READ_ONLY") != null,
            .hang = switch (mode) {
                .natural => .none,
                .any => .{ .any_at_ms = hang_at_ms },
                .targeted => .checkpoint_block,
            },
            .power_loss = switch (mode) {
                .natural, .any => .{ .at_ms = loss_at_ms },
                .targeted => .vouched,
            },
        });
        defer s.deinit();

        const vouched = try s.until_power_loss();
        const pending = s.block != null and !s.on_disk(s.b2, s.block.?);
        try s.restart_b1_b2();
        const ok = s.available(120_000);
        std.debug.print("BATCH seed={} hung={s} vouched={} checkpoint_block_lost={} outage={}\n", .{
            seed,    if (s.block) |block| block.name else if (s.hung) "other" else "none",
            vouched, pending,
            !ok,
        });
    }
}

#!/usr/bin/env bash
# The TigerBeetle simulator (VOPR) reports a stuck cluster as PASSED, because core_missing_reply() (src/vopr.zig)
# calls a client reply lost although the core replicas still have it.
#
# Usage:  timeout -k 10s 30m ./test_bugCR-D-39_false_lost_reply.sh < /dev/null
#   REPO  TigerBeetle git repository, only read (default: the shared worktree of this run)
#   WORK  scratch directory for private clones, builds and logs; existing builds in it are reused
#   ZIG_0_14_1, ZIG_0_16_0  optional paths of already downloaded compilers (default: each tree's own zig/download.sh)
# Exit status: 0 = the wrong verdict was reproduced and all controls behaved, 1 = not reproduced, 2 = setup failed.
#
# The code under test is the simulator's verdict. It can only go wrong on a cluster that really gets stuck, so the
# replica code that is simulated needs a liveness bug. Upstream had one at c28765b29 and fixed it in the next commit,
# 7830e769e (both 2025-07-21, PR #3093): a replica in an old view asks for the new view only if its repair budget has
# room, and endless repairs can use up that budget.
#
# Part 1, method "Public API": upstream revision c28765b29, nothing modified, documented command, default options.
#   old         c28765b29 as committed                                      expected bug: PASSED, exit 0
#   old_rule    c28765b29, only the reply rule in src/vopr.zig corrected    correct verdict: exit 128
#   old_fixed   7830e769e as committed (upstream fixed the liveness bug)    control: the cluster converges
# Part 2, method "State injection": the pinned revision. Its simulator is not modified. The injected pre-condition is
#   the same upstream liveness bug, ported to the pinned src/vsr/replica.zig (port.patch below).
#   new         aea893f02 + port.patch                                      expected bug: PASSED, exit 0
#   new_rule    aea893f02 + port.patch, reply rule corrected                correct verdict: exit 128
#   new_plain   aea893f02 as committed                                      control: the cluster converges
# Part 3, supplement: the second kind of false loss, replies first sent after a view change. Pinned revision, simulator
#   not modified, workload "testing". The stall is ARTIFICIAL (stall.patch: replica 1 stops repairing after op 40), so
#   this part shows what the rule does with such replies, not how a stall comes about.
#   stall       aea893f02 + stall.patch                                     expected bug: PASSED, exit 0
#   stall_rule  aea893f02 + stall.patch, reply rule corrected               correct verdict: exit 128
#   stall_plain aea893f02 as committed                                      control: the cluster converges
#
# rule.patch corrects the rule (skip header-only replies, compare `context` instead of `checksum`) and adds
# report_shipped_rule(), which only logs where each reply that the shipped rule calls lost really is.
set -u -o pipefail
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO=${REPO:-$here/../confirmation/shared-worktree}
WORK=${WORK:-$here/../confirmation/CR-D-39/repro-work}
OLD=c28765b29f0b1507f3394461c05b0acb7aaae115
OLD_FIXED=7830e769e
PINNED=aea893f0298328321d57015d84717082358c2d2d
SEEDS_OLD=${SEEDS_OLD:-"169 167"}
SEEDS_NEW=${SEEDS_NEW:-"4064 3917"}
SEEDS_STALL=${SEEDS_STALL:-"9202 9219"}
fail() { echo "SETUP FAILED: $*"; exit 2; }
trap 'kill $(jobs -p) 2>/dev/null' EXIT
mkdir -p "$WORK"/{src,bin,log,cache} || fail "cannot create $WORK"
WORK=$(cd "$WORK" && pwd)
GITDIR=$(git -C "$REPO" rev-parse --path-format=absolute --git-common-dir) || fail "no git repository at $REPO"

cat > "$WORK/rule.patch" <<'PATCH'
diff --git a/src/vopr.zig b/src/vopr.zig
index ab76b5510..a72c58731 100644
--- a/src/vopr.zig
+++ b/src/vopr.zig
@@ -1283,11 +1283,64 @@ pub const Simulator = struct {
         }
     }
 
+    /// Report only: apply the shipped rule, and say where each reply it calls lost really is.
+    fn report_shipped_rule(simulator: *const Simulator) void {
+        for (simulator.cluster.state_checker.client_replies.values()) |reply| {
+            var same_checksum = false;
+            var same_reply_replica: ?u8 = null;
+            var same_reply_view: ?u32 = null;
+            for (simulator.cluster.replicas) |replica| {
+                if (simulator.cluster.replica_health[replica.replica] == .reformatting) continue;
+                if (!simulator.core.is_set(replica.replica) or replica.standby()) continue;
+                const storage = &simulator.cluster.storages[replica.replica];
+                for (storage.client_replies(), 0..) |stored, slot| {
+                    if (storage.area_faulty(.{ .client_replies = .{ .slot = slot } })) continue;
+                    if (stored.header.checksum == reply.checksum) same_checksum = true;
+                    if (stored.header.context == reply.context and
+                        stored.header.checksum_body == reply.checksum_body)
+                    {
+                        same_reply_replica = replica.replica;
+                        same_reply_view = stored.header.view;
+                    }
+                }
+            }
+            if (same_checksum) continue;
+            // Header-only replies are kept in the client table (and its checkpoint trailer) instead.
+            var table_holders: u32 = 0;
+            var table_replicas: u32 = 0;
+            for (simulator.cluster.replicas) |*replica| {
+                if (simulator.cluster.replica_health[replica.replica] != .up) continue;
+                if (!simulator.core.is_set(replica.replica) or replica.standby()) continue;
+                table_replicas += 1;
+                if (replica.client_sessions.get(reply.client)) |entry| {
+                    if (entry.header.context == reply.context) table_holders += 1;
+                }
+            }
+            const reason: []const u8 = if (reply.size == @sizeOf(vsr.Header))
+                "NOT LOST, header-only (never stored in this zone)"
+            else if (same_reply_replica != null)
+                "NOT LOST, stored in the core under its original view"
+            else
+                "LOST";
+            log.warn("shipped rule calls reply op={} request={} size={} view={} lost: {s} " ++
+                "(core replica={?} stored view={?}; in the client table of {} of {} running " ++
+                "core replicas)", .{
+                reply.op,           reply.request,   reply.size,    reply.view,     reason,
+                same_reply_replica, same_reply_view, table_holders, table_replicas,
+            });
+        }
+    }
+
     /// Check whether the cluster is stuck because the entire core is missing the same reply[s].
     pub fn core_missing_reply(simulator: *const Simulator) ?vsr.Header.Reply {
         assert(simulator.core.count() > 0);
 
+        simulator.report_shipped_rule();
+
         for (simulator.cluster.state_checker.client_replies.values()) |reply| {
+            // Header-only replies live in the client sessions trailer, never in this zone.
+            if (reply.size == @sizeOf(vsr.Header)) continue;
+
             const reply_in_core = reply_in_core: for (simulator.cluster.replicas) |replica| {
                 if (simulator.cluster.replica_health[replica.replica] == .reformatting) continue;
 
@@ -1295,7 +1348,8 @@ pub const Simulator = struct {
                 const storage_replies = storage.client_replies();
                 if (simulator.core.is_set(replica.replica) and !replica.standby()) {
                     for (storage_replies, 0..) |storage_reply, reply_slot| {
-                        if (storage_reply.header.checksum == reply.checksum and
+                        // Unlike the checksum, the context survives a view rewrite.
+                        if (storage_reply.header.context == reply.context and
                             !storage.area_faulty(.{ .client_replies = .{ .slot = reply_slot } }))
                         {
                             break :reply_in_core true;
PATCH
cat > "$WORK/port.patch" <<'PATCH'
diff --git a/src/vsr/replica.zig b/src/vsr/replica.zig
index 93b60b8cb..95e60f29d 100644
--- a/src/vsr/replica.zig
+++ b/src/vsr/replica.zig
@@ -567,6 +567,9 @@ pub fn ReplicaType(
         /// (status=view-change backup)
         get_view_message_timeout: Timeout,
 
+        /// Port of the upstream bug: the view of the one outstanding get_view request.
+        get_view_requested: ?u32 = null,
+
         /// The number of ticks before repairing missing/disconnected headers, dirty/missing
         /// prepares, and replenishing the repair budget.
         /// (status=normal or (status=view-change and primary)).
@@ -2823,6 +2826,9 @@ pub fn ReplicaType(
                 }
             }
             assert(self.view == message.header.view);
+            if (self.get_view_requested) |view| {
+                if (view == self.view) self.get_view_requested = null;
+            }
 
             // Logically, View atomically updates both the checkpoint state and the log suffix.
             // Physically, updating the checkpoint is an asynchronous operation: it requires waiting
@@ -3797,6 +3803,7 @@ pub fn ReplicaType(
 
             self.journal_repair_timeout.reset_with_jitter(&self.prng);
             self.journal_repair_message_budget.reap_expired_requests(self.clock.monotonic());
+            self.get_view_requested = null;
             self.repair();
         }
 
@@ -10654,6 +10661,7 @@ pub fn ReplicaType(
             // probably not useful, and we are likely to need to repair soon (and quickly) in order
             // to start committing again.
             self.journal_repair_message_budget.refill();
+            self.get_view_requested = null;
             if (self.journal_repair_timeout.ticking) {
                 self.journal_repair_timeout.reset_with_jitter(&self.prng);
             }
@@ -11203,16 +11211,22 @@ pub fn ReplicaType(
                     log.debug("{f}: jump_view: requesting View message", .{
                         self.log_prefix(),
                     });
-                    self.send_header_to_replica(
-                        self.primary_index(header.view),
-                        @bitCast(Header.GetView{
-                            .command = .get_view,
-                            .cluster = self.cluster,
-                            .replica = self.replica,
-                            .view = header.view,
-                            .nonce = self.random_nonce,
-                        }),
-                    );
+                    if (self.journal_repair_message_budget.available > 0 and
+                        (self.get_view_requested == null or
+                        header.view > self.get_view_requested.?))
+                    {
+                        self.get_view_requested = header.view;
+                        self.send_header_to_replica(
+                            self.primary_index(header.view),
+                            @bitCast(Header.GetView{
+                                .command = .get_view,
+                                .cluster = self.cluster,
+                                .replica = self.replica,
+                                .view = header.view,
+                                .nonce = self.random_nonce,
+                            }),
+                        );
+                    }
                 },
                 .view_change => {
                     assert(self.status == .normal or self.status == .view_change);
PATCH
cat > "$WORK/stall.patch" <<'PATCH'
diff --git a/src/vsr/replica.zig b/src/vsr/replica.zig
index 93b60b8cb..dd444d7b1 100644
--- a/src/vsr/replica.zig
+++ b/src/vsr/replica.zig
@@ -7602,6 +7602,7 @@ pub fn ReplicaType(
         /// 5. Commit up to op_repair_max. If committing triggers a checkpoint, op_repair_max
         ///    increases, so go to step 1 and repeat.
         fn repair(self: *Replica) void {
+            if (self.replica == 1 and self.commit_max > 40) return; // Artificial liveness bug.
             if (!self.journal_repair_timeout.ticking) {
                 log.debug("{f}: repair: ignoring (optimistic, not ticking)", .{self.log_prefix()});
                 return;
PATCH

echo "== 1. The rule is the same code at every revision used here (sha256 of core_missing_reply)"
rule_sha() { git --git-dir="$GITDIR" show "$1:src/vopr.zig" | sed -n '/pub fn core_missing_reply(/,/^    }$/p' | sha256sum | cut -c1-16; }
for r in $OLD $OLD_FIXED $PINNED; do echo "   ${r:0:9} $(rule_sha $r)"; done
[ "$(rule_sha $OLD)" = "$(rule_sha $PINNED)" ] || fail "the rule differs between the revisions"

echo "== 2. Build (private clones in $WORK/src)"
tree() { # <name> <revision> [patch...]
    local d=$WORK/src/$1 rev=$2; shift 2
    [ -d "$d/.git" ] && return 0
    git clone -q --shared --no-checkout "$GITDIR" "$d" && git -C "$d" checkout -q --detach "$rev" || return 1
    for p in "$@"; do git -C "$d" apply "$WORK/$p" || return 1; done
}
toolchain() { # <tree> <preset path>: prints the compiler to use
    if [ -n "$2" ]; then echo "$2"; return; fi
    [ -x "$WORK/src/$1/zig/zig" ] || (cd "$WORK/src/$1" && ./zig/download.sh > "$WORK/log/zig_$1.log" 2>&1 < /dev/null) || return 1
    echo "$WORK/src/$1/zig/zig"
}
build() { # <name> <compiler> <workload>: the documented `zig build vopr -Drelease`, split into build and run
    [ -x "$WORK/bin/$1/bin/vopr" ] && return 0
    cd "$WORK/src/$1" && ZIG_GLOBAL_CACHE_DIR=$WORK/cache/global ZIG_LOCAL_CACHE_DIR=$WORK/cache/$1 \
        timeout -k 10s 15m "$2" build vopr:build -Drelease -Dvopr-state-machine="$3" -p "$WORK/bin/$1" < /dev/null > "$WORK/log/build_$1.log" 2>&1
}
tree old $OLD && tree old_rule $OLD rule.patch && tree old_fixed $OLD_FIXED || fail "clones of the old revision"
tree new $PINNED port.patch && tree new_rule $PINNED port.patch rule.patch && tree new_plain $PINNED || fail "clones of the pinned revision"
tree stall $PINNED stall.patch && tree stall_rule $PINNED stall.patch rule.patch && tree stall_plain $PINNED || fail "clones for part 3"
zig_old=$(toolchain old "${ZIG_0_14_1:-}") && zig_new=$(toolchain new_plain "${ZIG_0_16_0:-}") || fail "compiler download"
start=$SECONDS; pids=()
for v in old old_rule old_fixed; do build $v "$zig_old" accounting & pids+=($!); done # accounting is the default workload
for v in new new_rule new_plain; do build $v "$zig_new" accounting & pids+=($!); done
for v in stall stall_rule stall_plain; do build $v "$zig_new" testing & pids+=($!); done
for p in "${pids[@]}"; do wait "$p" || fail "a build failed, see $WORK/log/build_*.log"; done
echo "   ${#pids[@]} simulators ready after $((SECONDS - start)) s"
for v in old old_fixed new_plain stall_plain; do [ -z "$(git -C "$WORK/src/$v" diff --name-only)" ] || fail "$v is modified"; done
for v in new stall; do [ "$(git -C "$WORK/src/$v" diff --name-only)" = src/vsr/replica.zig ] || fail "$v: unexpected change"; done
echo "   not modified: old, old_fixed, new_plain, stall_plain. Only src/vsr/replica.zig modified: new, stall"

echo "== 3. Run every seed with default options, all at the same time (a stuck run needs its 10 million idle ticks)"
run() { # <variant> <seed>
    timeout -k 5s 15m "$WORK/bin/$1/bin/vopr" "$2" < /dev/null > "$WORK/log/$1.$2.log" 2>&1
    echo $? > "$WORK/log/$1.$2.exit"
}
start=$SECONDS; pids=()
for s in $SEEDS_OLD; do for v in old old_rule old_fixed; do run $v "$s" & pids+=($!); done; done
for s in $SEEDS_NEW; do for v in new new_rule new_plain; do run $v "$s" & pids+=($!); done; done
for s in $SEEDS_STALL; do for v in stall stall_rule stall_plain; do run $v "$s" & pids+=($!); done; done
wait "${pids[@]}"
echo "   finished after $((SECONDS - start)) s"

echo "== 4. Verdicts"
check() { # <variant with the liveness bug> <same + corrected rule> <without the liveness bug> <seed>
    local a=$WORK/log/$1.$4 b=$WORK/log/$2.$4 c=$WORK/log/$3.$4 op la lb same
    op=$(grep -a -o 'no liveness, reply op=[0-9]*' "$a.log" | tail -1 | grep -o '[0-9]*$')
    trials=$((trials + 1))
    echo "--- $1, seed $4: exit status $(cat "$a.exit")"; tail -n 3 "$a.log" | sed '/^$/d; s/^/      /'
    echo "    $2 (only the reply rule corrected): exit status $(cat "$b.exit")"
    grep -a 'shipped rule calls\|no state convergence' "$b.log" | sed 's/^/      /'
    echo "    $3 (no liveness bug): exit status $(cat "$c.exit")"; tail -n 1 "$c.log" | sed 's/^/      /'
    if [ -z "$op" ] || [ "$(cat "$a.exit")" != 0 ] || ! grep -a -q 'PASSED (' "$a.log"; then echo "    => the wrong verdict did not occur"; return; fi
    la=$(grep -a -n -m1 'no liveness, reply op=' "$a.log" | cut -d: -f1); lb=$(grep -a -n -m1 'shipped rule calls' "$b.log" | cut -d: -f1)
    same=no; [ -n "$lb" ] && cmp -s <(head -n $((la - 1)) "$a.log") <(head -n $((lb - 1)) "$b.log") && same=yes
    echo "    both logs identical before the verdict ($((la - 1)) lines): $same"
    if [ "$(cat "$b.exit")" = 128 ] && [ $same = yes ] && [ "$(cat "$c.exit")" = 0 ] && ! grep -a -q 'no liveness\|unimplemented' "$c.log" &&
        grep -a -q "shipped rule calls reply op=$op .*NOT LOST" "$b.log" && ! grep -a -q 'lost: LOST' "$b.log"; then
        wrong=$((wrong + 1)); echo "    => WRONG VERDICT: the cluster is stuck, reply op=$op is not lost, the simulator says PASSED"
    else echo "    => a control did not behave as expected"; fi
}
part() { # <title> <seeds> <variant> <variant> <variant>
    trials=0; wrong=0; echo; echo "$1"
    for s in $2; do check "$3" "$4" "$5" "$s"; done
    summary+="   ${1%%:*}: $wrong of $trials stuck clusters were reported as PASSED because of a reply that is not lost"$'\n'
    [ $trials -gt 0 ] && [ $wrong -eq $trials ] || result=1
}
result=0; summary=
part "Part 1: unmodified upstream revision ${OLD:0:9}" "$SEEDS_OLD" old old_rule old_fixed
part "Part 2: pinned revision ${PINNED:0:9}, simulator unmodified, upstream's liveness bug ported to replica.zig" "$SEEDS_NEW" new new_rule new_plain
part "Part 3 (artificial stall): pinned revision, simulator unmodified, replies first sent after a view change" "$SEEDS_STALL" stall stall_rule stall_plain
printf '\n== RESULT\n%s' "$summary"
[ $result -eq 0 ] && echo "   reproduced, all controls behaved" || echo "   NOT reproduced as expected"
exit $result

#!/bin/bash
# macOS: a failed F_FULLFSYNC is hidden by a plain fsync, so TigerBeetle acknowledges transfers that
# are not on the disk (src/stdx/io/darwin.zig:1130).
#
#   timeout -k 10s 3m bash test_bugCR-D-52_fullfsync_fallback.sh < /dev/null
#
# WHAT IS REAL AND WHAT IS NOT
#   real      the macOS executable of the pinned commit, unmodified (ReleaseSafe, x86_64-macos), for
#             every replica, and the native client of the same commit
#   emulated  the macOS system calls and the drive: test_bugCR-D-52_machorun.c. This is a Linux host.
#   injected  the failure of the cache flush command of the drive. macOS returns such a failure from
#             F_FULLFSYNC, and a weaker sync can still succeed. Reported from Macs:
#               EIO on APFS after a device failure: github.com/MacFabric/iSCSI-NVMe-TCP, commit
#               5f06e28, docs/open-questions.md:974-986
#               EIO on an external volume where a weaker sync then succeeded:
#               github.com/bogusyogi/rightkit, commit 395389e
#             Apple's sources: kern_descrip.c:3877, IOMediaBSDClient.cpp:1864-1869 and, for FAT,
#             msdosfs_vnops.c:2937-2958 (F_FULLFSYNC), 1116-1164 (fsync); fsync(2) and fcntl(2)
# So this shows what TigerBeetle does with the failure. It does not show macOS with a failing drive.
#
# LEVELS
#   0 public API    the macOS executable cannot start on this host, and the Linux build does not
#                   contain darwin.zig. Emulated, with a drive that works: no loss (healthy-*)
#   1 timing        a power cut right after the acknowledgement, with a drive that works: no loss
#                   (healthy-*). The bug needs a failed flush, not a race
#   2 injection     the drive fails the flush: the acknowledged transfer is gone (bug-*)
#   3 source patch  not needed. A build with the suggested fix serves only as a control (fixed-*)
#
# The binaries are built in $WORK/build from private clones if they do not exist (about 3 minutes),
# with the Zig 0.16.0 that the repository pins: $ZIG, or $WORK/toolchain/zig/zig.
#   timeout -k 10s 10m bash test_bugCR-D-52_fullfsync_fallback.sh < /dev/null     # the first run
set -u
here=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
output=$(dirname "$here")
WORK=${WORK:-$output/confirmation/CR-D-52}
SOURCE=${SOURCE:-$output/confirmation/shared-worktree}
COMMIT=aea893f0298328321d57015d84717082358c2d2d
TRIALS=${TRIALS:-5}
buggy=$WORK/build/out-macos/bin/tigerbeetle
fixed=$WORK/build/out-fixed/bin/tigerbeetle
linux=$WORK/build/out-linux/bin/tigerbeetle
run=$WORK/run/scenarios
EIO=5 ENOTSUP=45

# The suggested fix, for the controls: only "not supported" falls back to a plain fsync.
fix() { cat <<'PATCH'
diff --git a/src/stdx/io/darwin.zig b/src/stdx/io/darwin.zig
index 5b991dddc..48560a54e 100644
--- a/src/stdx/io/darwin.zig
+++ b/src/stdx/io/darwin.zig
@@ -1123,11 +1123,22 @@ pub const IO = struct {
     /// Darwin's fsync() syscall does not flush past the disk cache. We must use F_FULLFSYNC
     /// instead.
     /// https://twitter.com/TigerBeetleDB/status/1422491736224436225
-    fn fs_sync(fd: fd_t) !void {
-        // TODO: This is of dubious safety - it's _not_ safe to fall back on posix.fsync unless it's
-        // known at startup that the disk (eg, an external disk on a Mac) doesn't support
-        // F_FULLFSYNC.
-        _ = posix.fcntl(fd, posix.F.FULLFSYNC, 1) catch return posix.fsync(fd);
+    fn fs_sync(fd: fd_t) posix.SyncError!void {
+        while (true) {
+            const rc = posix.system.fcntl(fd, posix.F.FULLFSYNC, @as(usize, 1));
+            switch (posix.errno(rc)) {
+                .SUCCESS => return,
+                .INTR => continue,
+                // The file system has no F_FULLFSYNC, so a plain fsync is the most it can offer.
+                .OPNOTSUPP, .NOTTY => return posix.fsync(fd),
+                // Anything else is a failed flush. A plain fsync doesn't flush the disk cache, so
+                // it could succeed and hide the error.
+                .IO => return error.InputOutput,
+                .NOSPC => return error.NoSpaceLeft,
+                .DQUOT => return error.DiskQuota,
+                else => |err| return stdx.unexpected_errno("fcntl(F_FULLFSYNC)", err),
+            }
+        }
     }
 
     /// Allocates a file contiguously using fallocate() if supported.
PATCH
}
checkout() { # <directory>: a private clone of the pinned commit; $SOURCE is only read
  [ -d "$1" ] || { git clone -q --shared "$SOURCE" "$1" && git -C "$1" checkout -q $COMMIT; }
}
build() { # <directory> <out> <arguments>
  local src=$1 out=$2; shift 2
  (cd "$src" && ZIG_GLOBAL_CACHE_DIR=$WORK/build/zig-global timeout -k 10s 9m \
    "${ZIG:-$WORK/toolchain/zig/zig}" build -Drelease "$@" --cache-dir "$out-cache" -p "$out" \
    > "$out.log" 2>&1 < /dev/null)
}
if [ ! -x "$buggy" ] || [ ! -x "$fixed" ] || [ ! -x "$linux" ]; then
  mkdir -p "$WORK/build"
  checkout "$WORK/build/src" && checkout "$WORK/build/src-fixed" || exit 2
  if git -C "$WORK/build/src-fixed" diff --quiet; then fix | git -C "$WORK/build/src-fixed" apply || exit 2; fi
  build "$WORK/build/src" "$WORK/build/out-macos" -Dtarget=x86_64-macos &
  build "$WORK/build/src" "$WORK/build/out-linux" &
  build "$WORK/build/src-fixed" "$WORK/build/out-fixed" -Dtarget=x86_64-macos &
  wait
fi
for binary in "$buggy" "$fixed" "$linux"; do [ -x "$binary" ] || { echo "missing: $binary"; exit 2; }; done
rm -rf "$run"; mkdir -p "$run"
gcc -O2 -Wall -Wextra -o "$run/machorun" "$here/test_bugCR-D-52_machorun.c" -lpthread || exit 2

# ---------------------------------------------------------------- helpers of a scenario
# Every scenario runs in a subshell, in a directory of its own, and writes facts to "result". Every
# replica <r> has a directory r<r> with its data file and with its own drive.
pids=()
drive() { echo "full=$2 fsync=$3 drop=$4 after=${5:-0}" > "r$1/ctl.new" && mv "r$1/ctl.new" "r$1/ctl"; }
note() { echo "=== $2" >> "r$1/drive.log"; }
format() { # <replica> <replicas> <binary>
  mkdir -p "r$1"; drive "$1" 0 0 0
  (cd "r$1" && DRIVE_CTL=ctl DRIVE_LOG=drive.log "$run/machorun" "$3" format --cluster=0 --replica="$1" \
    --replica-count="$2" 0.tigerbeetle > format.log 2>&1 < /dev/null)
}
start() { # <replica> <binary> <log>
  DRIVE_CTL=r$1/ctl DRIVE_LOG=r$1/drive.log "$run/machorun" "$2" start --addresses="$ports" --cache-grid=128MiB \
    "r$1/0.tigerbeetle" > "r$1/$3" 2>&1 < /dev/null &
  pids[$1]=$!
}
power_cut() { kill -9 "${pids[$1]}" 2>/dev/null; wait "${pids[$1]}" 2>/dev/null; } # takes the drive cache along
alive() { if kill -0 "${pids[$1]}" 2>/dev/null; then echo running; else echo stopped; fi; }
client() { timeout -k 1s "${wait_s:-20}s" "$linux" repl --cluster=0 --addresses="$ports" --command="$1" < /dev/null 2>> client.log; }
accounts() { client 'create_accounts id=1 code=10 ledger=700, id=2 code=10 ledger=700;' | grep -c AccountStatus.created; }
transfer() { # <id> <amount>
  if client "create_transfers id=$1 debit_account_id=1 credit_account_id=2 amount=$2 ledger=700 code=10;" |
    grep -q TransferStatus.created; then echo acknowledged; else echo "not acknowledged"; fi
}
lookup() { # <id>: transfer 1 is always asked for too, so that no answer is not taken for an absent transfer
  local r; r=$(client "lookup_transfers id=$1, id=1;")
  if ! grep -q '"id": "1"' <<< "$r"; then echo "no answer"; elif grep -q "\"id\": \"$1\"" <<< "$r"; then echo found; else echo absent; fi
}
balance() { client 'lookup_accounts id=1;' | sed -n 's/.*"debits_posted": "\([0-9]*\)".*/\1/p'; }
fact() { printf '    %-50s %s\n' "$1" "$2" >> result; }
panic() { grep -hoE 'panic: .*|error: [A-Z][A-Za-z]+$' "$1" | head -1; }
free_ports() { python3 -I -c 'import socket,sys
s=[socket.socket() for _ in range(int(sys.argv[1]))]
[x.bind(("127.0.0.1",0)) for x in s]; print(",".join(str(x.getsockname()[1]) for x in s))' "$1"; }

# ---------------------------------------------------------------- one replica
# transfer 1 with a drive that works; transfer 2 with the drive state given; power cut; restart with
# a drive that works; is every acknowledged transfer there?
single() { # <binary> <errno of F_FULLFSYNC> <errno of fsync> <seconds from the acknowledgement to the power cut>
  ports=$(free_ports 1); format 0 1 "$1"
  start 0 "$1" before.log
  [ "$(accounts)" = 2 ] || fact setup FAILED
  fact "transfer 1, amount 100" "$(transfer 1 100)"
  drive 0 "$2" "$3" 0; note 0 "transfer 2"
  wait_s=8; ack=$(transfer 2 50); wait_s=20; note 0 "end of transfer 2"
  fact "transfer 2, amount 50 (F_FULLFSYNC=$2 fsync=$3)" "$ack"
  fact "replica after transfer 2" "$(alive 0) $(panic r0/before.log)"
  if [ "$4" != query ]; then sleep "$4"
  elif [ "$(alive 0)" = running ]; then fact "debits of account 1 before the power cut" "$(balance)"; fi
  power_cut 0; drive 0 0 0 0; note 0 "power cut, restart"
  start 0 "$1" after.log
  after=$(lookup 2)
  fact "transfer 2 after the power cut and restart" "$after"
  if [ "$4" = query ]; then fact "debits of account 1 after the restart" "$(balance)"; fi
  fact "replica after the restart" "$(alive 0) $(panic r0/after.log)"
  power_cut 0
  echo "$ack/$after" > verdict
}
# The flushes of transfer 2 fail and the drive gives up on the cached sectors; then it works again.
transient() { # <binary>
  ports=$(free_ports 1); format 0 1 "$1"
  start 0 "$1" before.log
  accounts > /dev/null; fact "transfer 1" "$(transfer 1 100)"
  drive 0 $EIO 0 1; note 0 "transfer 2"
  wait_s=8; ack=$(transfer 2 50); fact "transfer 2 (flush fails, drive drops its cache)" "$ack"
  fact "replica after transfer 2" "$(alive 0) $(panic r0/before.log)"
  drive 0 0 0 0; note 0 "the drive works again"
  if [ "$(alive 0)" = running ]; then fact "transfer 3 (the drive works again)" "$(transfer 3 7)"; fi
  power_cut 0; note 0 "restart"
  start 0 "$1" after.log
  wait_s=10; after=$(lookup 2)
  fact "transfer 1 and 2 after the restart" "$after"
  fact "replica after the restart" "$(alive 0) $(panic r0/after.log)"
  power_cut 0
  echo "$ack/$after" > verdict
}
# ---------------------------------------------------------------- three replicas
# The WAL prepares that replica 0 wrote while its flushes failed: how many did it write again after
# the restart, when the flush works? (The offsets are those of the zone of the WAL prepares.)
repairs() {
  python3 -I - r0/drive.log <<'PY'
import re, sys
part, lost, again, pending = "", set(), set(), set()
for line in open(sys.argv[1]):
    if line.startswith("==="): part, pending = line[4:].strip(), set()
    m = re.match(r"pwrite +offset=(\d+)", line)
    if m and 1 << 20 < int(m[1]) < 1 << 30:
        if part.endswith("transfer 2"): lost.add(int(m[1]))
        elif part.startswith("power cut"): pending.add(int(m[1]))
    if part.startswith("power cut") and re.match(r"F_FULLFSYNC .*-> 0 ", line): again |= pending
print(f"{len(lost & again)} of {len(lost)}")
PY
}
cluster() { # <binary> <errno of F_FULLFSYNC on replica 0> <repair|failover>
  ports=$(free_ports 3)
  for i in 0 1 2; do format $i 3 "$1"; start $i "$1" before.log; done
  accounts > /dev/null; fact "transfer 1, all replicas up" "$(transfer 1 100)"; sleep 1
  if [ "$3" = failover ]; then power_cut 2; fact "replica 2" "crashes"; fi
  drive 0 "$2" 0 0; note 0 "transfer 2"
  wait_s=8; ack=$(transfer 2 50); wait_s=20; note 0 "end of transfer 2"
  fact "transfer 2 (F_FULLFSYNC=$2 on replica 0)" "$ack"
  fact "replica 0 after transfer 2" "$(alive 0) $(panic r0/before.log)"
  power_cut 0; drive 0 0 0 0; note 0 "power cut, restart"
  if [ "$3" = failover ]; then
    power_cut 1; fact "replica 0 loses power, replica 1 crashes" "0 and 2 restart"
    start 2 "$1" after.log
  fi
  start 0 "$1" after.log
  after=$(lookup 2)
  fact "transfer 2 after the restart" "$after"
  if [ "$3" = failover ]; then
    fact "transfer 3 without replica 1" "$(transfer 3 7)"
    start 1 "$1" after.log; sleep 5
    again=$(lookup 2)
    fact "transfer 2 when replica 1 is back" "$again"
    fact "replica 1" "$(alive 1) $(panic r1/after.log)"
    [ "$again" = "$after" ] || after="$after, then $again"
  else
    for _ in $(seq 50); do repaired=$(repairs); [ "${repaired%% *}" = "${repaired##* }" ] && break; sleep 0.5; done
    fact "lost WAL prepares that replica 0 has again" "$repaired"
    [ "$repaired" != "0 of 0" ] && [ "${repaired%% *}" = "${repaired##* }" ] && after="$after, repaired"
  fi
  for i in 0 1 2; do power_cut $i; done
  echo "$ack/$after" > verdict
}
# ---------------------------------------------------------------- format: the errno values, and the callers
formats() {
  printf '    %-28s %-34s %s\n' "result of F_FULLFSYNC" "commit aea893f0" "with the suggested fix" >> result
  local e name out bin
  one() { # <binary> <errno> <after>
    mkdir -p "f$2-$3-$4"; cd "f$2-$3-$4" || return; echo "full=$2 fsync=0 drop=0 after=$3" > ctl
    DRIVE_CTL=ctl DRIVE_LOG=drive.log "$run/machorun" "$1" format --cluster=0 --replica=0 --replica-count=1 \
      0.tigerbeetle > log 2>&1 < /dev/null; local x=$?
    local medium; medium=$(grep -c 'moved to the medium: [1-9]' drive.log)
    if [ $x = 0 ] && [ "$medium" = 0 ]; then echo "exit 0, NOTHING on the medium"
    elif [ $x = 0 ]; then echo "exit 0, on the medium"; else echo "exit $x $(panic log)"; fi
  }
  for e in 0:success 5:EIO 6:ENXIO 16:EBUSY 28:ENOSPC 60:ETIMEDOUT 83:EDEVERR 45:ENOTSUP 25:ENOTTY; do
    name=${e#*:}; e=${e%%:*}
    printf '    %-28s %-34s %s\n' "$name" "$(one "$buggy" "$e" 0 b)" "$(one "$fixed" "$e" 0 f)" >> result
  done
  # open_data_file() flushes the file and its directory, then the end of format uses IO.fsync().
  printf '    %-28s %-34s %s\n' "EIO, directory of the file" "$(one "$buggy" 5 1 b)" "$(one "$fixed" 5 1 f)" >> result
  printf '    %-28s %-34s %s\n' "EIO, last flush (IO.fsync)" "$(one "$buggy" 5 2 b)" "$(one "$fixed" 5 2 f)" >> result
  if grep -q '^    EIO .*NOTHING.*exit [1-9]' result; then echo hidden/reported; else echo other; fi > verdict
}

# ---------------------------------------------------------------- all scenarios at the same time
trap 'pkill -9 -f "$run/machorun" 2>/dev/null; pkill -9 -f "$linux repl --cluster=0" 2>/dev/null' EXIT
names=()
scenario() { # <name> <expected verdict> <function> <arguments>
  local name=$1 expected=$2; shift 2
  names+=("$name"); mkdir -p "$run/$name"; echo "$expected" > "$run/$name/expected"
  (trap - EXIT; cd "$run/$name" && "$@") > "$run/$name/output" 2>&1 &
}
delays=(query 0 0.1 0.5 1)
for i in $(seq "$TRIALS"); do
  delay=${delays[$(((i - 1) % 5))]}
  scenario bug-one-replica-$i "acknowledged/absent" single "$buggy" $EIO 0 "$delay"
  scenario healthy-one-replica-$i "acknowledged/found" single "$buggy" 0 0 "$delay"
done
scenario both-calls-fail "not acknowledged/absent" single "$buggy" $EIO $EIO query
scenario fixed-one-replica "not acknowledged/absent" single "$fixed" $EIO 0 query
scenario fixed-no-flush-command "acknowledged/absent" single "$fixed" $ENOTSUP 0 query
scenario bug-transient-failure "acknowledged/no answer" transient "$buggy"
scenario fixed-transient-failure "not acknowledged/absent" transient "$fixed"
scenario bug-three-replicas-repair "acknowledged/found, repaired" cluster "$buggy" $EIO repair
scenario bug-three-replicas-failover "acknowledged/absent" cluster "$buggy" $EIO failover
scenario healthy-three-replicas-failover "acknowledged/found" cluster "$buggy" 0 failover
scenario fixed-three-replicas-failover "not acknowledged/absent" cluster "$fixed" $EIO failover
scenario format-errno-values "hidden/reported" formats
for job in $(jobs -p); do wait "$job"; done

echo "commit: $COMMIT  darwin.zig:1130: $(git -C "$WORK/build/src" show $COMMIT:src/stdx/io/darwin.zig | sed -n 1130p | sed 's/^ *//')"
echo "native start of the macOS executable on $(uname -s): $("$buggy" version 2>&1 | grep -oE 'Exec format error|cannot execute.*' | head -1)"
bad=0
for name in "${names[@]}"; do
  got=$(cat "$run/$name/verdict" 2>/dev/null); expected=$(cat "$run/$name/expected")
  if [ "$got" = "$expected" ]; then mark=as-expected; else mark="UNEXPECTED (expected $expected)"; bad=1; fi
  case $name in *-[2-9]) printf '%-34s %s  %s\n' "$name" "$got" "$mark"; continue ;; esac
  printf '%-34s %s  %s\n' "$name" "$got" "$mark"; cat "$run/$name/result" 2>/dev/null
done
echo "bug-one-replica: acknowledged transfer lost in $(cat "$run"/bug-one-replica-*/verdict | grep -c '^acknowledged/absent') of $TRIALS runs"
echo "healthy-one-replica: acknowledged transfer lost in $(cat "$run"/healthy-one-replica-*/verdict | grep -c '^acknowledged/absent') of $TRIALS runs"
exit $bad

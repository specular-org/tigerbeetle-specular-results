#!/usr/bin/env bash
# Counts how often tb_client_init() aborts the application when its IO thread cannot start,
# instead of returning TB_INIT_SYSTEM_RESOURCES (5). Public API only, no source changes.
#
# Usage: <this script> LOG_DIR HEADER_DIR AFFECTED_LIB [FIXED_LIB|-] [PYTHON_WITH_TIGERBEETLE|-]
#   HEADER_DIR    directory holding tb_client.h (src/clients/c)
#   AFFECTED_LIB  libtb_client.a built from the unmodified source
#   FIXED_LIB     optional: libtb_client.a with the suggested fix, run under the same limits
#   PYTHON...     optional: a python that can `import tigerbeetle` (the published package)
# Environment: TRIALS (default 20)
#
# Limits are imposed from outside, the way an operator does it, and only affect the test process:
#   pids    a pids cgroup limit of 8, the mechanism behind `docker run --pids-limit`
#   nproc   `ulimit -u 1`, the per-user limit
set -u
logs=$1 header_dir=$2 affected=$3 fixed=${4:--} python=${5:--}
trials=${TRIALS:-20}
here=$(cd "$(dirname "$0")" && pwd)
source=$here/test_bugCR-D-34_thread_limit_aborts_client_init.c

if [ "$(id -u)" = 0 ]; then echo "SKIP: root is exempt from ulimit -u"; exit 2; fi
mkdir -p "$logs"
cc -Wall -Wextra -I"$header_dir" "$source" "$affected" -o "$logs/app-affected" \
    -lpthread -ldl -lm || exit 2
if [ "$fixed" != - ]; then
    cc -Wall -Wextra -I"$header_dir" "$source" "$fixed" -o "$logs/app-fixed" \
        -lpthread -ldl -lm || exit 2
fi
cat > "$logs/python_app.py" <<'EOF'
import tigerbeetle as tb
from tigerbeetle.client import InitError
print("app: calling tb.ClientSync(...)", flush=True)
try:
    client = tb.ClientSync(cluster_id=0, replica_addresses="3000")
except InitError as error:
    print("app: caught InitError:", repr(error.args[0]), flush=True)
else:
    print("app: client created", flush=True)
    client.close()
print("app: still running, exiting normally", flush=True)
EOF

limited() { # limited LIMIT COMMAND... : `timeout` stays outside the limit, because it forks.
    local limit=$1; shift
    case $limit in
        none) ;;
        pids) set -- systemd-run --user --scope -q -p TasksMax=8 -- "$@" ;;
        nproc) set -- bash -c 'ulimit -u 1; exec "$@"' _ "$@" ;;
        fds) set -- bash -c 'ulimit -n 5; exec "$@"' _ "$@" ;;
    esac
    timeout -k 5s 20s "$@"
}

batch() { # batch NAME LIMIT COMMAND... : runs $trials processes, one log per process.
    local name=$1 limit=$2; shift 2
    local dir=$logs/$name aborted=0 status5=0 status0=0 retry0=0 caught=0 clean=0
    rm -rf "$dir"; mkdir -p "$dir"
    for i in $(seq "$trials"); do
        local out=$dir/$i.log code
        ( limited "$limit" "$@" ) > "$out" 2>&1 < /dev/null
        code=$?
        echo "exit=$code" >> "$out"
        # Only the reported failure counts: the spawn failed and no status was ever returned.
        if [ $code = 134 ] && grep -q 'failed to spawn thread' "$out" &&
            ! grep -q 'tb_client_init returned\|caught InitError' "$out"; then
            aborted=$((aborted + 1))
        fi
        grep -q 'tb_client_init returned 5' "$out" && status5=$((status5 + 1))
        grep -q 'tb_client_init returned 0' "$out" && status0=$((status0 + 1))
        grep -q 'retry returned 0' "$out" && retry0=$((retry0 + 1))
        grep -q 'caught InitError' "$out" && caught=$((caught + 1))
        [ $code = 0 ] && clean=$((clean + 1))
    done
    printf '%-24s aborted=%d/%d returned_5=%d returned_0=%d retry_ok=%d InitError=%d exit_0=%d\n' \
        "$name" $aborted "$trials" $status5 $status0 $retry0 $caught $clean > "$dir.summary"
}

batch affected-pids  pids  "$logs/app-affected" &
batch affected-nproc nproc "$logs/app-affected" &
batch control-nolimit none "$logs/app-affected" &
batch control-fds    fds   "$logs/app-affected" &
if [ "$fixed" != - ]; then
    batch fixed-pids  pids  "$logs/app-fixed" &
    batch fixed-nproc nproc "$logs/app-fixed" &
fi
if [ "$python" != - ]; then
    batch python-nproc   nproc "$python" "$logs/python_app.py" &
    batch python-nolimit none  "$python" "$logs/python_app.py" &
fi
wait

echo "trials per batch: $trials"
cat "$logs"/*.summary
for name in affected-pids python-nproc fixed-pids control-fds; do
    [ -f "$logs/$name/1.log" ] && { echo; echo "--- $name, trial 1"; cat "$logs/$name/1.log"; }
done
total=$(cat "$logs"/affected-*.summary "$logs"/python-nproc.summary 2>/dev/null |
    sed -n 's/.*aborted=\([0-9]*\)\/.*/\1/p' | paste -sd+ | bc)
echo
if [ "${total:-0}" -gt 0 ]; then echo "RESULT: reproduced, $total aborts"; exit 0; fi
echo "RESULT: not reproduced"; exit 1

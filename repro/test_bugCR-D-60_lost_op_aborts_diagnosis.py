#!/usr/bin/env python3
"""TigerBeetle's simulator (VOPR) aborts with `reached unreachable code` when it diagnoses a stuck
cluster in which an uncommitted log entry was lost to a storage fault.

The simulator may crash replicas, tear writes and corrupt sectors. If that leaves the cluster
correctly stuck, it should print `no liveness, op=N is not available in core` and pass. When no
remaining replica even knows the header of the lost entry, src/vopr.zig:1102 panics instead.

What this test does (nothing is written into the source checkout):
  1. Clones the source at the pinned commit into a private work directory, twice.
  2. Adds test_bugCR-D-60_schedule.zig and calls it between simulator ticks. The schedule only picks
     the ticks at which the simulator's own random events fire (crash, restart, partition, client
     request, packet loss). The `fault` rule, the reformat chance, the torn and corrupt sectors and
     the liveness core remain the simulator's own choices. Only main() and its flags are extended;
     the test checks that everything after main() (options, Simulator, diagnosis, core selection)
     is identical to the original.
  3. Builds the affected code (release and debug) and the suggested fix (release), in parallel.
  4. Runs, in parallel:
       corrupt   one corrupt sector, one restart and one crash, at the simulator's DEFAULT limits
       torn      two crashes that tear the log, with shorter tick limits
       controls  the same seeds with the fix; the same seed without a schedule; and two clusters
                 which get stuck after the same events, but where a remaining replica still knows the
                 header, or knows that the entry is committed

usage: test_bugCR-D-60_lost_op_aborts_diagnosis.py [--src DIR] [--zig PATH] [--work DIR]
exit status: 0 = reproduced and all controls behave, 1 = not reproduced, 2 = setup failed
"""
import argparse, concurrent.futures as cf, os, pathlib, re, subprocess, sys, tempfile, time

COMMIT = "aea893f0298328321d57015d84717082358c2d2d"
HERE = pathlib.Path(__file__).resolve().parent
SCHEDULE = HERE / "test_bugCR-D-60_schedule.zig"

CORRUPT_SEEDS = [23469]
TORN_SEEDS = [693, 707, 1144]
HEADER_KNOWN_SEED = 1911  # Schedule `torn`.
COMMITTED_SEED = 24702  # Schedule `corrupt`.

# The hook. Only existing lines are extended, so all line numbers in src/vopr.zig stay the same.
HOOK = [
    ("const Header = vsr.Header;\n",
     'const Header = vsr.Header; const crd60 = @import("crd60_schedule.zig");\n'),
    ("    requests_max: ?u32 = null,\n\n    @",
     "    requests_max: ?u32 = null, schedule: crd60.Scenario = .off,\n\n    @"),
    ("    log_performance_mode = cli_args.performance;\n",
     "    log_performance_mode = cli_args.performance; crd60.scenario = cli_args.schedule;\n"),
    ("""        const requests_replied_old = simulator.requests_replied;
        simulator.tick();
""", """        const requests_replied_old = simulator.requests_replied; crd60.before_tick(&simulator);
        simulator.tick(); crd60.after_tick(&simulator);
"""),
    ("""        simulator.transition_to_liveness_mode(core);

        tick = 0;
        while (tick < cli_args.ticks_max_convergence) : (tick += 1) {
            simulator.tick();
            tick_total += 1;
            if (simulator.pending() == null) {
""", """        simulator.transition_to_liveness_mode(core);

        tick = 0; crd60.dump(&simulator, "liveness mode starts");
        while (tick < cli_args.ticks_max_convergence) : (tick += 1) {
            simulator.tick();
            tick_total += 1;
            if (simulator.pending() == null) {
"""),
    ("        if (simulator.pending()) |reason| {\n",
     '        if (simulator.pending()) |reason| { crd60.dump(&simulator, "liveness mode ends");\n'),
]

# The suggested fix: a faulty WAL slot also explains an unknown header which cannot be nacked.
FIX = [
    ("""                    // if at least one replica was reformatted.
                    var core_replicas = simulator.core.iterate();
                    while (core_replicas.next()) |replica| {
                        if (simulator.replica_reformats.is_set(replica)) break;
                    } else unreachable;
""", """                    // if at least one replica was reformatted, or if its WAL slot is faulty (e.g.
                    // a write torn by a crash, or a corrupt sector).
                    var core_replicas = simulator.core.iterate();
                    while (core_replicas.next()) |replica| {
                        if (simulator.replica_reformats.is_set(replica)) break;
                        const journal = &simulator.cluster.replicas[replica].journal;
                        if (journal.faulty.bit(journal.slot_for_op(op))) break;
                    } else unreachable;
"""),
]


def sh(*cmd, cwd=None):
    return subprocess.run(cmd, cwd=cwd, check=True, stdin=subprocess.DEVNULL,
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True).stdout


def after_main(text):
    """Everything after main(): the options, the Simulator with its diagnosis, the core selection."""
    return text[text.index("fn options_swarm("):]


def checkout(src, work, name, edits):
    dst = work / name
    if not dst.exists():
        sh("git", "clone", "-q", "--shared", "--no-checkout", str(src), str(dst))
    sh("git", "-C", str(dst), "checkout", "-q", "--force", "--detach", COMMIT)
    vopr = dst / "src" / "vopr.zig"
    original = text = vopr.read_text()
    for old, new in edits:
        if text.count(old) != 1:
            sys.exit(f"setup failed: expected exactly one match in vopr.zig for:\n{old}")
        text = text.replace(old, new)
    vopr.write_text(text)
    (dst / "src" / "crd60_schedule.zig").write_text(SCHEDULE.read_text())
    return dst, after_main(original) == after_main(text)


def build(zig, work, tree, name, release):
    log = work / f"build_{name}.log"
    cmd = ["timeout", "-k", "10s", "9m", str(zig), "build", *(["-Drelease"] if release else []),
           "vopr:build", "--cache-dir", str(work / f"cache_{name}"), "--prefix", str(work / f"out_{name}"),
           *([] if release else ["--", "1"])]  # Any seed argument selects the debug build mode.
    with open(log, "w") as f:
        rc = subprocess.run(cmd, cwd=tree, stdin=subprocess.DEVNULL, stdout=f, stderr=f).returncode
    if rc != 0:
        print(log.read_text()[-3000:])
        sys.exit(2)
    return work / f"out_{name}" / "bin" / "vopr"


def run(work, label, binary, flags, seed, limit):
    log = work / f"run_{label.replace(' ', '_').replace(':', '')}_{seed}.log"
    start = time.time()
    with open(log, "w") as f:
        rc = subprocess.run(["timeout", "-k", "5s", str(limit), str(binary), *flags, str(seed)],
                            stdin=subprocess.DEVNULL, stdout=f, stderr=f).returncode
    if rc < 0:
        rc = 128 - rc  # Killed by a signal; use the shell's notation (134 = SIGABRT).
    text = log.read_text(errors="replace")
    summary = [re.sub(r"thread \d+ ", "", l.strip()) for l in text.splitlines()
               if re.search(r"panic: |no liveness, |PASSED|no state convergence|HARNESS|gave up", l)]
    frames = re.findall(r"/src/(vopr\.zig:\d+:\d+): 0x[0-9a-f]+ in (\w+)", text)
    return dict(label=label, seed=seed, rc=rc, secs=time.time() - start, text=text,
                summary=summary, frames=frames, log=log)


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--src", type=pathlib.Path, default=pathlib.Path("/mnt/run/tigerbeetle"),
                    help="a git checkout of tigerbeetle which contains the pinned commit")
    ap.add_argument("--zig", type=pathlib.Path, help="default: SRC/zig/zig")
    ap.add_argument("--work", type=pathlib.Path, help="default: a new temporary directory")
    args = ap.parse_args()
    zig = args.zig or args.src / "zig" / "zig"
    work = args.work or pathlib.Path(tempfile.mkdtemp(prefix="crd60_"))
    work.mkdir(parents=True, exist_ok=True)
    print(f"source: {args.src} at {COMMIT}\nwork directory: {work}")

    affected, unchanged = checkout(args.src, work, "affected", HOOK)
    fixed, _ = checkout(args.src, work, "fixed", HOOK + FIX)
    print(f"affected build: src/vopr.zig after main() is identical to the original: {unchanged}")
    if not unchanged:
        return 2

    start = time.time()
    with cf.ThreadPoolExecutor() as ex:
        release = ex.submit(build, zig, work, affected, "affected_release", True)
        debug = ex.submit(build, zig, work, affected, "affected_debug", False)
        fix = ex.submit(build, zig, work, fixed, "fixed_release", True)
        release, debug, fix = release.result(), debug.result(), fix.result()
    print(f"built 3 binaries in {time.time() - start:.0f}s\n")

    corrupt = ["--schedule=corrupt"]
    torn = ["--schedule=torn", "--ticks-max-requests=20000", "--ticks-max-convergence=1000000"]
    debug_limit = ["--ticks-max-convergence=60000"]  # The debug build is slow.
    jobs = []
    for s in CORRUPT_SEEDS:
        jobs += [("corrupt: affected", release, corrupt, s), ("corrupt: fixed", fix, corrupt, s),
                 ("corrupt: location", debug, corrupt + debug_limit, s)]
    for s in TORN_SEEDS:
        jobs += [("torn: affected", release, torn, s), ("torn: fixed", fix, torn, s),
                 ("torn: location", debug, torn[:2] + debug_limit, s)]
    jobs += [("control: no schedule", release, [], CORRUPT_SEEDS[0]),
             ("control: header known", release, torn, HEADER_KNOWN_SEED),
             ("control: op committed", release, corrupt + ["--ticks-max-convergence=1000000"],
              COMMITTED_SEED)]
    with cf.ThreadPoolExecutor(len(jobs)) as ex:
        results = [f.result() for f in
                   [ex.submit(run, work, l, b, f, s, 280) for l, b, f, s in jobs]]

    ok = True
    expected_frames = [("vopr.zig:1102:28", "core_missing_prepare"),
                       ("vopr.zig:879:54", "cluster_recoverable"), ("vopr.zig:355:50", "main")]
    for r in results:
        if r["label"].endswith("affected"):
            good = r["rc"] == 134 and r["summary"] == ["panic: reached unreachable code"]
            detail = "aborted (SIGABRT): " + "; ".join(r["summary"])
        elif r["label"].endswith("fixed"):
            good = r["rc"] == 0 and re.match(r"no liveness, op=\d+ is not available in core",
                                             r["summary"][0]) is not None
            detail = "; ".join(r["summary"])
        elif r["label"].endswith("location"):
            good = r["rc"] == 134 and r["frames"] == expected_frames
            detail = " <- ".join(f"{where} in {fn}" for where, fn in r["frames"])
        elif r["label"].endswith("no schedule"):
            good = r["rc"] == 0 and len(r["summary"]) == 1 and r["summary"][0].startswith("PASSED")
            detail = "; ".join(r["summary"])
        else:
            good = r["rc"] == 0 and r["summary"][0].startswith("no liveness, op=")
            detail = "; ".join(r["summary"])
        ok &= good
        print(f"[{'ok' if good else 'UNEXPECTED'}] {r['label']:<22} seed={r['seed']:<6} "
              f"exit={r['rc']:<4} {r['secs']:4.0f}s  {detail}")
        if r["label"] == "corrupt: affected" or (r["label"] == "torn: affected" and
                                                 r["seed"] == TORN_SEEDS[0]):
            for line in r["text"].splitlines():
                if line.startswith(("schedule: ", "liveness mode ends: ")):
                    print("       | " + line)
    print("\nRESULT:", "REPRODUCED: the diagnosis aborts at src/vopr.zig:1102; with the fix it "
          "reports the lost op" if ok else "NOT REPRODUCED AS EXPECTED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())

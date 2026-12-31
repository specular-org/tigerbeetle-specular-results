#!/usr/bin/env python3
"""A TigerBeetle client that is evicted while requests are queued behind the one in flight never
completes the queued requests, and the next request aborts the application.

Prepare a checkout (or two, to test a patched client against the same server):

    ./zig/zig build install clients:c clients:python -Drelease

Run all scenarios against it, about 20 s:

    python3 test_bugCR-D-32_evicted_client.py --tree CHECKOUT

  burst       The session of an idle client is evicted because 64 newer clients registered. The
              application then submits 8 requests back to back, waits, and submits one more.
  one         Control. The same, with a single request, so nothing is queued on eviction.
  service     An application with one client starts a job every 4 s that needs 8 requests at once,
              while short-lived clients come and go. No coordination between them.
  python      `burst` with the official Python client (asyncio, 8 concurrent calls).
  close       `burst`, but waits --long seconds and then closes the client. Not part of `all`.

Everything goes through the public API of an unmodified client library and a real server with the
default limit of 64 client sessions. There are no failpoints and no injected delays. The data file
is kept in /dev/shm, which needs --development, but with the 32 client connections that a production
server has. --disk DIR uses a file in DIR and only production settings (slow on a rotating disk).

The Python client needs `typing_extensions` before Python 3.11 (set PYTHONPATH if necessary).

Exit status: 1 if a request hung or the application aborted (bug), 0 if not, 2 on a test error.
"""
import argparse, collections, concurrent.futures, os, pathlib, re, resource, signal
import subprocess, sys, tempfile, time

HERE = pathlib.Path(__file__).resolve().parent
SOURCE = HERE / "test_bugCR-D-32_evicted_client.c"
PLATFORM = "x86_64-linux-gnu.2.27"
SESSIONS = 64  # config.clients_max of a production cluster.

PYTHON_APP = '''
import asyncio, os, sys
sys.path.insert(0, sys.argv[1])
import tigerbeetle as tb

async def main():
    client = tb.ClientAsync(cluster_id=0, replica_addresses=sys.argv[2])
    await client.lookup_accounts([1])
    print("ready", flush=True)
    sys.stdin.readline()
    calls = [asyncio.create_task(client.lookup_accounts([1])) for _ in range(8)]
    await asyncio.wait(calls, timeout=float(sys.argv[3]))
    for index, call in enumerate(calls):
        state = "STILL WAITING" if not call.done() else (repr(call.exception()) or "OK")
        print(f"lookup_accounts {index + 1}: {state}", flush=True)
    hung = sum(not call.done() for call in calls)
    print(f"without a callback after {sys.argv[3]} s: {hung} of 8", flush=True)
    print("calling lookup_accounts again", flush=True)
    try:
        await asyncio.wait_for(client.lookup_accounts([1]), 5)
    except Exception as error:
        print(f"next call: {error!r}", flush=True)
    print("application is still alive", flush=True)
    os._exit(0)

asyncio.run(main())
'''


def no_core_dumps():
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))


class Server:
    """A single-replica cluster on a free port. It exits when its stdin closes."""

    def __init__(self, options, name):
        self.log = options.work / f"{name}.server.log"
        self.directory = pathlib.Path(tempfile.mkdtemp(prefix="tb-evicted-", dir=options.disk or "/dev/shm"))
        self.data = self.directory / "0_0.tigerbeetle"
        development = [] if options.disk else ["--development"]
        mode = [] if options.disk else ["--development", "--experimental", "--limit-pipeline-requests=24"]
        subprocess.run([options.server, "format", *development, "--cluster=0", "--replica=0",
                        "--replica-count=1", self.data], check=True, capture_output=True, timeout=120)
        self.process = subprocess.Popen(
            [options.server, "start", *mode, "--addresses=0", "--cache-grid=256MiB", self.data],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=open(self.log, "wb"))
        self.address = self.process.stdout.readline().decode().strip()
        if not self.address:
            raise RuntimeError(f"server did not start, see {self.log}")

    def __enter__(self):
        return self

    def __exit__(self, *_):
        self.process.stdin.close()
        try:
            self.process.wait(10)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
        self.data.unlink()
        self.directory.rmdir()


class App:
    def __init__(self, command, log):
        self.log = log
        self.process = subprocess.Popen(command, stdin=subprocess.PIPE, stdout=open(log, "wb"),
                                        stderr=subprocess.STDOUT, preexec_fn=no_core_dumps)

    def output(self):
        return self.log.read_text(errors="replace")

    def wait_ready(self):
        deadline = time.monotonic() + 30
        while "ready\n" not in self.output():
            if self.process.poll() is not None or time.monotonic() > deadline:
                raise RuntimeError(f"application did not start, see {self.log}")
            time.sleep(0.02)

    def go(self):
        self.process.stdin.write(b"\n")
        self.process.stdin.flush()

    def finish(self, timeout):
        try:
            self.process.wait(timeout)
        except subprocess.TimeoutExpired:
            self.process.kill()
            self.process.wait()
            return "killed by the test after a timeout"
        text, code = self.output(), self.process.returncode
        hung = re.search(r"without a callback after [\d.]+ s: (\d+) of (\d+)", text)
        aborted = code == -signal.SIGABRT
        if aborted and hung and int(hung[1]):
            return "requests hung, then the application aborted"
        if aborted:
            return "application aborted"
        if hung and int(hung[1]):
            return "requests hung"
        if code == 0:
            return "every request completed"
        raise RuntimeError(f"unexpected exit status {code}, see {self.log}")


def evict_then_go(options, name, trials, make_command, finish_timeout):
    """Rounds of 10 applications. 64 newer sessions replace all of theirs in the client table."""
    results, logs, apps = [], [], []
    with Server(options, name) as server:
        try:
            for start in range(0, trials, 10):
                apps = [App(make_command(server.address), options.work / f"{name}.{index}.log")
                        for index in range(start, min(start + 10, trials))]
                for app in apps:
                    app.wait_ready()
                subprocess.run([options.app, "crowd", server.address, str(SESSIONS)], check=True,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=60)
                for app in apps:
                    app.go()
                for app in apps:
                    results.append(app.finish(finish_timeout))
                    logs.append(app.log)
        finally:
            for app in apps:
                app.process.kill()
        server_log = server.log.read_text(errors="replace")
    clients = [m[1] for log in logs if (m := re.search(r"client_id=(\d+)", log.read_text(errors="replace")))]
    evicted = sum(f"sending eviction message to client={client} reason=no_session" in server_log
                  for client in clients)
    note = f"server logged the eviction of {evicted}/{len(clients)} clients" if clients else ""
    return name, results, logs, note


def burst(options):
    return evict_then_go(options, "burst", options.trials, lambda address: [
        options.app, "burst", address, "8", str(options.watch)], options.watch + 30)


def one(options):
    return evict_then_go(options, "one", options.trials, lambda address: [
        options.app, "burst", address, "1", str(options.watch)], options.watch + 30)


def close(options):
    return evict_then_go(options, "close", 1, lambda address: [
        options.app, "close", address, "8", str(options.long)], options.long + 30)


def python(options):
    package = options.tree / "src/clients/python/src"
    return evict_then_go(options, "python", 5, lambda address: [
        sys.executable, "-c", PYTHON_APP, package, address, str(options.watch)], options.watch + 30)


def service(options):
    """10 applications at a time; 20 connections are used by the short-lived clients."""
    results, logs = [], []
    with Server(options, "service") as server:
        for start in range(0, options.service_trials, 10):
            visitors = subprocess.Popen([options.app, "visitors", server.address, "20", "12"],
                                        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, text=True)
            apps = [App([options.app, "service", server.address, "8", "14"],
                        options.work / f"service.{index}.log")
                    for index in range(start, min(start + 10, options.service_trials))]
            for app in apps:
                try:
                    results.append(app.finish(40))
                except RuntimeError:
                    if app.process.returncode not in (3, 4):
                        raise
                    results.append({3: "requests hung", 4: "never evicted, says nothing"}[
                        app.process.returncode])
                logs.append(app.log)
            note = visitors.communicate(timeout=60)[0].strip()
    return "service", results, logs, note


SCENARIOS = {"burst": burst, "one": one, "service": service, "python": python, "close": close}


def interesting(text):
    return [line for line in text.splitlines() if not re.match(r"(warning)?\(io\): TCP", line)]


def main():
    parser = argparse.ArgumentParser(description=__doc__,
                                     formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--tree", required=True, type=pathlib.Path, help="built checkout to test")
    parser.add_argument("--server-tree", type=pathlib.Path, help="take the server from here")
    parser.add_argument("--scenario", action="append", choices=[*SCENARIOS, "all"])
    parser.add_argument("--trials", type=int, default=20)
    parser.add_argument("--service-trials", type=int, default=10)
    parser.add_argument("--watch", type=float, default=3, help="seconds to wait for callbacks")
    parser.add_argument("--long", type=float, default=95, help="the same, in scenario `close`")
    parser.add_argument("--work", type=pathlib.Path, help="keep logs here")
    parser.add_argument("--disk", type=pathlib.Path, help="production settings, data file in this directory")
    options = parser.parse_args()
    selected = options.scenario or ["all"]
    if "all" in selected:
        selected = ["burst", "one", "service", "python"]
    options.tree = options.tree.resolve()
    server_tree = (options.server_tree or options.tree).resolve()
    options.server = next(path for path in (server_tree / "zig-out/bin/tigerbeetle",
                                            server_tree / "tigerbeetle") if path.exists())
    temporary = None
    if options.work is None:
        temporary = tempfile.TemporaryDirectory(dir=os.environ.get("TMPDIR", "/var/tmp"))
        options.work = pathlib.Path(temporary.name)
    options.work.mkdir(parents=True, exist_ok=True)
    options.work = options.work.resolve()

    header = options.tree / "src/clients/c/tb_client.h"
    options.app = options.work / "app"
    old = ["-DOLD_API"] if "tb_packet_t" in header.read_text() else []
    subprocess.run(["cc", "-O1", "-Wall", "-Wextra", *old, "-I", header.parent, "-o", options.app,
                    SOURCE, header.parent / f"lib/{PLATFORM}/libtb_client.a", "-lpthread", "-lm"],
                   check=True)

    counts, bug = {}, False
    with concurrent.futures.ThreadPoolExecutor() as pool:
        for future in [pool.submit(SCENARIOS[name], options) for name in selected]:
            name, results, logs, note = future.result()
            counts[name] = collections.Counter(results)
            shown = next((i for i, r in enumerate(results) if "every" not in r), 0)
            print(f"--- {name}: output of application {shown + 1} of {len(results)}")
            print("\n".join(interesting(logs[shown].read_text(errors="replace"))))
            if note:
                print(f"[{note}]")
    print("--- summary")
    for name, counter in counts.items():
        for result, count in counter.most_common():
            print(f"{name:8} {count:3}/{sum(counter.values()):<3} {result}")
            bug |= "hung" in result or "aborted" in result
    print("RESULT:", "BUG: queued requests hang and/or the application aborts" if bug
          else "ok: every request completed and no application aborted")
    return 1 if bug else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (RuntimeError, subprocess.SubprocessError) as error:
        print(f"test error: {error}", file=sys.stderr)
        sys.exit(2)

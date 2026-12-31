#!/usr/bin/env python3
"""macOS: a replica aborts when the StatsD host it sends metrics to is offline.

Runs the unmodified release build of tigerbeetle (x86_64-macos, ReleaseSafe) through its normal command line on
Apple's XNU kernel, one fresh QEMU guest per trial. No part of TigerBeetle, the kernel or the error path is mocked or
patched. The only thing the test controls is the power switch of the machine that --statsd points to: class Lan is an
Ethernet segment with one host, which answers ARP and receives UDP while it is on and sends nothing while it is off.

On a Mac none of this is needed. Point --statsd at an unused address of your LAN and wait about a minute:
    tigerbeetle start --addresses=3000 --development --statsd=192.168.1.77:8125 0_0.tigerbeetle

Usage:  test_bugCR-D-56_statsd_host_offline_abort.py [ASSETS_DIR [TRIAL_REGEX]]
Exit status 0: the replica aborted in every offline trial and survived every control. 1: anything else.
ASSETS_DIR holds QEMU, the guest image and a formatted data file; ../harness/PREPARE.md says how they were made.
"""
import io, os, re, shutil, socket, subprocess, sys, tarfile, tempfile, threading, time

OUT = os.path.realpath(os.path.join(os.path.dirname(os.path.abspath(__file__)), '..'))
ASSETS = sys.argv[1] if len(sys.argv) > 1 else OUT + '/confirmation/CR-D-56/scratch'
LOGS = os.path.dirname(ASSETS.rstrip('/')) + time.strftime('/logs/run-%Y%m%d-%H%M%S')
HOST = '192.168.7.77'
WATCH = 300   # upper bound for watching one replica, seconds

TRIALS = [  # name, binary in the guest, --statsd, state of the StatsD host
    *[(f'offline-{i}', 'tigerbeetle', HOST + ':8125', 'off') for i in (1, 2, 3, 4)],
    *[(f'goes-offline-{i}', 'tigerbeetle', HOST + ':8125', 'on, then off') for i in (1, 2, 3)],
    ('control-host-online', 'tigerbeetle', HOST + ':8125', 'on'),
    ('control-loopback', 'tigerbeetle', '127.0.0.1:8125', 'off'),   # the documented address, no agent listening
    ('control-no-statsd', 'tigerbeetle', 'none', 'off'),
    ('patched-offline', 'tigerbeetle-fix', HOST + ':8125', 'off'),
    ('patched-goes-offline', 'tigerbeetle-fix', HOST + ':8125', 'on, then off'),
]

GUEST_SH = r'''#!/bin/sh
# Runs as root in the guest: guest.sh BINARY STATSD|none MAX_SECONDS. Results are the console lines starting with @@.
say() { echo "@@ $*"; }
fail() { say "SETUP-FAILED $*"; tail -5 /tmp/r.log; exit 1; }
B=/tb/$1; D=/Volumes/TBDATA/0_0.tigerbeetle; O=; [ "$2" != none ] && O="--statsd=$2"
i=0; until ifconfig en0 2>/dev/null | grep -q "status: active" && [ -f $D ]; do
  i=$((i+1)); [ $i -gt 90 ] && fail "no network or no data volume"; sleep 1; done
ifconfig en0 inet 192.168.7.15 netmask 255.255.255.0 alias || fail "no address"
launchctl unload /System/Library/LaunchDaemons/org.puredarwin.net-hotplug.plist 2>/dev/null   # DHCP poller, slow under emulation
say "KERNEL $(uname -v)"; say "BINARY $($B version)"
say "COMMAND $B start --addresses=127.0.0.1:3000 --development $O $D"
( $B start --addresses=127.0.0.1:3000 --development $O $D > /tmp/r.log 2>&1; R=$?; date +%s > /tmp/ended; echo $R > /tmp/status ) &
i=0; until grep -q "listening on" /tmp/r.log; do
  i=$((i+1)); [ -f /tmp/status ] && fail "replica exited with $(cat /tmp/status) before serving"; [ $i -gt 200 ] && fail "replica never served"; sleep 1; done
L=$(date +%s)
client() {  # LABEL COMMAND TEXT-THAT-PROVES-SUCCESS
  timeout 20 $B repl --cluster=0 --addresses=127.0.0.1:3000 --command="$2" > /tmp/c.log 2>&1; R=$?
  if grep -q "$3" /tmp/c.log; then say "CLIENT $1: '$2' answered"
  else say "CLIENT $1: '$2' NOT answered within 20 s (exit $R): $(grep -o 'on_connect: error.*' /tmp/c.log | tail -1)"; fi; }
client before "create_accounts id=1 code=10 ledger=700;" CreateAccountStatus
client before "lookup_accounts id=1;" '"ledger": "700"'
say READY; F=
while [ ! -f /tmp/status ] && [ ! -f /tmp/stop ] && [ $(( $(date +%s) - L )) -lt $3 ]; do
  [ -z "$F" ] && grep -q "failed to send" /tmp/r.log && { F=1; say "SEND-ERROR-HANDLED $(( $(date +%s) - L )) s after it started serving"; }
  sleep 1; done
if [ -f /tmp/status ]; then say "REPLICA-EXIT status=$(cat /tmp/status), $(( $(cat /tmp/ended) - L )) s after it started serving"
else say "REPLICA-ALIVE $(( $(date +%s) - L )) s after it started serving"; fi
client after "lookup_accounts id=1;" '"ledger": "700"'
netstat -rn -f inet | grep "^192.168.7.77 " | sed 's/^/@@ ROUTE /'
grep -v "CLIENT\|multiversioning" /tmp/r.log | tail -9 | cut -c1-170 | sed 's/^/@@ LOG /'
say DONE
'''

class Lan(threading.Thread):
    """The network cable of one guest, with the StatsD host at its other end."""
    MAC, IP = bytes.fromhex('525400000077'), socket.inet_aton(HOST)

    def __init__(self, sockdir, on):
        super().__init__(daemon=True)
        self.s = socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM); self.s.bind(sockdir + '/lan.sock')
        self.nic, self.on = sockdir + '/nic.sock', on
        self.asked = self.answered = self.datagrams = 0; self.sample = ''

    def run(self):
        while True:
            f, on = self.s.recv(65536), self.on
            if f[12:14] == b'\x08\x06' and f[20:22] == b'\x00\x01' and f[38:42] == self.IP:   # ARP: who has HOST?
                self.asked += 1
                if on:
                    self.s.sendto(f[6:12] + self.MAC + f[12:20] + b'\x00\x02' + self.MAC + self.IP + f[22:32], self.nic)
                    self.answered += 1
            elif on and f[12:14] == b'\x08\x00' and f[23] == 17 and f[30:34] == self.IP and f[36:38] == b'\x1f\xbd':
                self.datagrams += 1; self.sample = self.sample or f[42:].decode('ascii', 'replace').split('\n')[0]

class Guest:
    ANSI = re.compile(r'\x1b\[[0-9;?]*[a-zA-Z]|\x1b[=>]|\r|\x07|\0')

    def __init__(self, name, sockdir):
        self.d, self.logdir = sockdir, f'{LOGS}/{name}'; os.makedirs(self.logdir)
        data = GUEST_SH.encode(); info = tarfile.TarInfo('guest.sh'); info.size = len(data)
        with tarfile.open(sockdir + '/payload.tar', 'w') as t: t.addfile(info, io.BytesIO(data))
        q = ASSETS + '/noble_root'
        disk = lambda n, f, o: ['-drive', f'if=none,id=d{n},format=raw,cache=unsafe,{o},file={f}', '-device', f'virtio-blk-pci,drive=d{n}' + (',bootindex=1' if n == 0 else '')]
        self.p = subprocess.Popen(
            ['timeout', '-k', '10s', '11m', ASSETS + '/bin/nrun', q + '/usr/bin/qemu-system-x86_64',
             '-L', q + '/usr/share/qemu', '-L', q + '/usr/share/seabios', '-L', q + '/usr/lib/ipxe/qemu', '-bios', q + '/usr/share/ovmf/OVMF.fd',
             '-machine', 'q35,sata=off', '-accel', 'tcg,thread=multi,tb-size=1024', '-cpu', 'Haswell-noTSX,vendor=GenuineIntel',
             '-smp', '2', '-m', '4096', '-display', 'none', '-vga', 'std',
             *disk(0, ASSETS + '/pd_work/guest2.img', 'snapshot=on'), *disk(1, ASSETS + '/pd_work/data.hfs', 'snapshot=on'),
             *disk(2, sockdir + '/payload.tar', 'readonly=on'),
             '-netdev', f'dgram,id=n0,local.type=unix,local.path={sockdir}/nic.sock,remote.type=unix,remote.path={sockdir}/lan.sock',
             '-device', 'e1000,netdev=n0,mac=52:54:00:12:34:56',
             '-chardev', f'socket,id=c0,path={sockdir}/serial.sock,server=on,wait=off,logfile={self.logdir}/serial.log', '-serial', 'chardev:c0'],
            stdin=subprocess.DEVNULL, stdout=open(self.logdir + '/qemu.out', 'w'), stderr=subprocess.STDOUT,
            env=dict(os.environ, TMPDIR=self.logdir, QEMU_MODULE_DIR=q + '/usr/lib/x86_64-linux-gnu/qemu'))

    def text(self):
        try: return self.ANSI.sub('', open(self.logdir + '/serial.log', 'rb').read().decode('utf8', 'replace'))
        except OSError: return ''

    def wait(self, pattern, seconds):
        end = time.time() + seconds
        while time.time() < end and self.p.poll() is None:
            m = re.search(pattern, self.text(), re.M)
            if m: return m
            time.sleep(0.25)
        return None

    def sh(self, cmd, seconds):
        """Type cmd on the serial root shell and wait for it. True if it ended with status 0."""
        tag = 'E%d' % (time.time_ns() % 10**9); text = '\x03\n' + cmd + '; echo "__"%s"_$?__"\n' % tag
        with socket.socket(socket.AF_UNIX) as s:
            s.connect(self.d + '/serial.sock'); s.settimeout(0.2)
            for i in range(0, len(text), 32): s.sendall(text[i:i + 32].encode()); time.sleep(0.02)   # bursts get lost
            end = time.time() + seconds
            while time.time() < end and self.p.poll() is None:
                try: s.recv(65536)
                except socket.timeout: pass
                m = re.search('__' + tag + r'_(\d+)__', self.text())
                if m: return m.group(1) == '0'
        return False

    def boot(self):
        """Wait for the console shell and unpack guest.sh. True if the guest is ready for a trial."""
        # Type nothing before the prompt: the Ctrl-C that starts each command would kill a shell that is still starting.
        return bool(self.wait(r'\(console\)(?![\s\S]*\(console\))[\s\S]*^# ', 150)) and any(self.sh('true', 10) for _ in range(3)) and self.sh(
            'for n in 0 1 2 3; do tar -xf /dev/disk$n -C /tmp guest.sh 2>/dev/null; [ -f /tmp/guest.sh ] && break; done; [ -f /tmp/guest.sh ]', 60)

    def off(self): self.p.terminate(); self.p.wait()

lock, triggers_left, longest = threading.Lock(), 0, 0   # controls keep running until they outlast every trigger

def trial(name, binary, statsd, host):
    global triggers_left, longest
    affected = binary == 'tigerbeetle' and 'off' in host and statsd.startswith(HOST)
    d = tempfile.mkdtemp(prefix='d56.', dir='/tmp'); notes, g = [], None
    try:
        lan = Lan(d, on=host != 'off'); lan.start(); g = Guest(name, d)
        while not g.boot():   # the replica has not been started yet, so this is not a trial
            notes.append('guest did not boot, starting a fresh one'); g.off(); time.sleep(1)
            if len(notes) == 3: raise RuntimeError('no usable guest')
            g = Guest(f'{name}.boot{len(notes) + 1}', d)
        g.sh(f'(sh /tmp/guest.sh {binary} {statsd} {WATCH} &)', 20)
        if g.wait(r'@@ (READY|SETUP-FAILED)', 300):
            ready = time.time()
            if host == 'on, then off':   # switch the host off once it has received metrics
                while not lan.datagrams and time.time() < ready + 60: time.sleep(0.1)
                notes.append(f'host received {lan.datagrams} datagrams, first line "{lan.sample}"; switched off'); lan.on = False
            if not affected:
                need = 'SEND-ERROR-HANDLED|REPLICA-EXIT|SETUP-FAILED' if binary != 'tigerbeetle' else 'READY|SETUP-FAILED'
                while time.time() < ready + WATCH and not g.wait('@@ (REPLICA-EXIT|SETUP-FAILED)', 1):
                    if triggers_left == 0 and time.time() > ready + longest + 30 and g.wait('@@ (%s)' % need, 1): g.sh('touch /tmp/stop', 10); break
            g.wait(r'@@ (DONE|SETUP-FAILED)', WATCH + 60); time.sleep(0.5)
    except Exception as e: notes.append('HARNESS ERROR %r' % e)
    finally:
        lines = [l.split('@@ ', 1)[1] for l in (g.text() if g else '').splitlines() if '@@ ' in l]; text = '\n'.join(lines)
        with lock:
            m = re.search(r'REPLICA-EXIT status=134, (\d+) s', text)
            if affected: triggers_left -= 1; longest = max(longest, int(m.group(1)) if m else 0)
        if g: g.off()
        shutil.rmtree(d)   # created above
    if host == 'on': notes.append(f'host received {lan.datagrams} datagrams, first line "{lan.sample}"')
    notes.append(f'ARP requests for the StatsD host: {lan.asked}, answered: {lan.answered}')
    aborted = bool(m) and 'LOG' in text and 'panic: attempt to unwrap error: NetworkUnreachable' in text
    served = 'CLIENT before: \'lookup_accounts id=1;\' answered' in text
    alive = 'REPLICA-ALIVE' in text and 'CLIENT after: \'lookup_accounts id=1;\' answered' in text
    if binary != 'tigerbeetle': alive = alive and 'SEND-ERROR-HANDLED' in text   # it must have met the same error
    outcome = 'ABORTED' if served and aborted else 'alive' if served and alive else 'INVALID (see below)'
    with lock:
        print(f'\n######## {name}: {binary}, --statsd={statsd}, StatsD host {host} -> {outcome}')
        for l in notes + lines: print('  ' + l)
        sys.stdout.flush()
    return affected, name, outcome

if __name__ == '__main__':
    chosen = [t for t in TRIALS if re.search(sys.argv[2] if len(sys.argv) > 2 else '', t[0])]
    triggers_left = sum(t[0].startswith(('offline', 'goes-offline')) for t in chosen)
    t0, results = time.time(), []; print('console logs:', LOGS, flush=True)
    threads = [threading.Thread(target=lambda t=t: results.append(trial(*t))) for t in chosen]
    for t in threads: t.start()
    for t in threads: t.join()
    hit = [r for r in results if r[0]]; ctl = [r for r in results if not r[0] and r[1].startswith('control')]; fix = [r for r in results if r[1].startswith('patched')]
    count = lambda rs, want: '%d/%d' % (sum(r[2] == want for r in rs), len(rs))
    print(f'\n==== {time.time() - t0:.0f} s\nunmodified build, StatsD host offline: aborted {count(hit, "ABORTED")}'
          f'\nunmodified build, controls:            alive   {count(ctl, "alive")}\npatched build, StatsD host offline:    alive   {count(fix, "alive")}')
    sys.exit(0 if all(r[2] == ('ABORTED' if r[0] else 'alive') for r in results) and hit else 1)

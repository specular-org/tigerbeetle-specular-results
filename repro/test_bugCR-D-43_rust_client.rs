//! `Client::create_transfers` returns `Err(ClientEvicted)`, and the transfer executes afterwards.
//!
//! The documentation of `create_transfers` (src/clients/rust/src/lib.rs) says:
//!
//! > If the operation returns a [`Error`], you can assume that none of the events were processed.
//!
//! This program uses only public API: an unmodified server, the unmodified Rust client and
//! ordinary requests. Nothing is delayed or injected. The one thing it chooses is when to call:
//! the payments are waiting in the replica's queue when their clients send the keepalive that is
//! due every 30 s.
//!
//! 1. Reporting clients grow the ledger until one report, an ordinary query, takes 450 ms.
//! 2. The payers' clients register. After that every other client sends a request, and the 64-entry
//!    session table is full: the payers' sessions are the least recently used ones.
//! 3. The reporters keep running their report, so that a request waits some 6 s in the queue. The
//!    program measures the wait, to choose the times of the next two steps.
//! 4. New clients connect. When their registrations commit, they will evict the payers' sessions.
//! 5. The payers call `create_transfers`. The replica accepts the requests: the sessions exist.
//! 6. The registrations commit and evict the payers. The payers' keepalives arrive, the replica
//!    answers `no_session`, and `create_transfers` returns `Err(ClientEvicted)`.
//! 7. The replica executes the payments that it accepted in step 5.
//!
//! Build and run, from a TigerBeetle checkout (takes ~50 s; TMPDIR needs 1.5 GB):
//!
//!     zig/zig build -Drelease && zig/zig build clients:c -Drelease
//!     rustc --edition 2021 -O --crate-name tigerbeetle --crate-type rlib \
//!         src/clients/rust/src/lib.rs \
//!         -L native=src/clients/c/lib/x86_64-linux-gnu.2.27 -l static=tb_client
//!     rustc --edition 2021 -O THIS_FILE.rs --extern tigerbeetle=libtigerbeetle.rlib -o evicted
//!     TMPDIR=/dev/shm ./evicted path/to/tigerbeetle [path to keep the replica's log]

use std::future::Future;
use std::io::{BufRead as _, BufReader};
use std::path::PathBuf;
use std::process::{Child, Command, Stdio};
use std::sync::atomic::{AtomicBool, AtomicU64, Ordering};
use std::time::{Duration, Instant};
use std::{fs, thread};

use tigerbeetle as tb;

const SESSIONS_MAX: usize = 64; // `clients_max`: the number of sessions that a cluster remembers.
const REPORTERS: usize = 12;
const PAYERS: usize = 6;
const AMOUNT: u128 = 1000;

fn main() {
    let tigerbeetle = std::env::args().nth(1).expect("usage: <program> <tigerbeetle binary>");
    let server = Server::start(&tigerbeetle);
    let connect = |count: usize| -> Vec<tb::Client> {
        (0..count).map(|_| tb::Client::new(0, &server.address).unwrap()).collect()
    };
    // Any request would do. A client's first request returns once its session exists.
    let send_request = |clients: &[tb::Client]| {
        for client in clients {
            block_on(client.lookup_accounts(&[1])).unwrap();
        }
    };

    // 1. The reporters, and a ledger.
    let reporters = connect(REPORTERS);
    send_request(&reporters);
    grow_ledger(&reporters, Duration::from_millis(450));

    // 2. The payers register. Then everyone else sends a request.
    let payers = connect(PAYERS);
    send_request(&payers);
    let registered = Instant::now();
    send_request(&reporters);
    let mut others = SESSIONS_MAX - PAYERS - REPORTERS;
    while others > 0 {
        let group = connect(others.min(11)); // At most 32 clients can be connected.
        send_request(&group);
        others -= group.len();
        group.into_iter().for_each(|client| block_on(client.close()).unwrap());
    }

    let (stop, queue_ms) = (AtomicBool::new(false), AtomicU64::new(0));
    let answers: Vec<Result<_, tb::Error>> = thread::scope(|scope| {
        // 3. The reporters. A request waits until the replica has executed all earlier ones.
        for reporter in &reporters {
            scope.spawn(|| {
                while !stop.load(Ordering::Relaxed) {
                    let start = Instant::now();
                    block_on(reporter.query_transfers(report_filter())).unwrap();
                    queue_ms.store(start.elapsed().as_millis() as u64, Ordering::Relaxed);
                }
            });
        }
        // The payers' keepalives are due 30 s after they registered, and drift by about a second.
        let wait_until = |seconds: f64| {
            let deadline = registered + Duration::from_secs_f64(seconds);
            thread::sleep(deadline.saturating_duration_since(Instant::now()));
        };
        wait_until(17.0);
        let queue = queue_ms.load(Ordering::Relaxed) as f64 / 1000.0;
        println!("a request waits {queue:.1} s in the replica's queue");
        // 4. The new clients. Their registrations arrive after ~0.6 s, and commit at ~28.7 s.
        wait_until(28.7 - queue - 0.6);
        let _newcomers = connect(PAYERS);
        // 5. The payments. They execute at ~32.3 s.
        wait_until(32.3 - queue);
        let payments: Vec<_> = (payers.iter().enumerate())
            .map(|(i, payer)| scope.spawn(move || block_on(payer.create_transfers(&[payment(i)]))))
            .collect();
        let answers = payments.into_iter().map(|payment| payment.join().unwrap()).collect();
        stop.store(true, Ordering::Relaxed);
        answers
    });
    let evicted: Vec<usize> =
        (0..PAYERS).filter(|i| matches!(answers[*i], Err(tb::Error::ClientEvicted))).collect();

    // Which payments executed? This lookup is in the queue behind them, because its client is new.
    let auditor = &connect(1)[0];
    let exists = |id: u128| !block_on(auditor.lookup_transfers(&[id])).unwrap().is_empty();
    let executed: Vec<bool> = (0..PAYERS).map(|i| exists(payment(i).id)).collect();

    // What the application does next. The first two reactions rely on "none of the events were
    // processed". The third does not: it repeats the payment with the same transfer id.
    const REACTIONS: [&str; 3] =
        ["records \"not paid\"", "pays again with a new id", "retries with the same id"];
    let mut books = [AMOUNT; PAYERS]; // What the application believes that each payer has paid.
    let mut then = vec![String::from("-"); PAYERS];
    for &i in &evicted {
        then[i] = REACTIONS[i % 3].to_string();
        let id = match i % 3 {
            0 => {
                books[i] = 0;
                continue;
            }
            1 => tb::id(),
            _ => payment(i).id,
        };
        let again = tb::Transfer { id, ..payment(i) };
        let results = block_on(connect(1)[0].create_transfers(&[again])).unwrap();
        then[i] += &format!(": {:?}", results[0].status);
    }

    // Control: a payment that is submitted after the eviction gets the same error.
    let late = |i: usize| tb::Transfer { id: 3000 + i as u128, ..payment(i) };
    let mut late_evicted = 0;
    for &i in &evicted {
        let answer = block_on(payers[i].create_transfers(&[late(i)]));
        late_evicted += matches!(answer, Err(tb::Error::ClientEvicted)) as usize;
    }

    // What the ledger says.
    let ledger = |i| {
        let accounts = block_on(auditor.lookup_accounts(&[payer_account(i)])).unwrap();
        accounts[0].debits_posted
    };
    println!(
        "\n{:<7}{:<27}{:<18}{:<36}{:>5}{:>8}",
        "payer", "create_transfers returned", "payment executed", "then the application", "books",
        "ledger"
    );
    for i in 0..PAYERS {
        let answer = match &answers[i] {
            Ok(results) => format!("Ok({:?})", results[0].status),
            Err(error) => format!("Err({error:?})"),
        };
        println!(
            "{i:<7}{answer:<27}{:<18}{:<36}{:>5}{:>8}",
            executed[i], then[i], books[i], ledger(i)
        );
    }
    timeline(&fs::read_to_string(server.directory.join("replica.log")).unwrap());
    println!(
        "RESULT  Err(ClientEvicted) returned, but the transfer executed: {}/{PAYERS}",
        evicted.iter().filter(|i| executed[**i]).count()
    );
    for (kind, reaction) in REACTIONS.iter().enumerate() {
        let payers: Vec<_> = evicted.iter().filter(|i| **i % 3 == kind).collect();
        let wrong = payers.iter().filter(|i| books[***i] != ledger(***i)).count();
        println!("RESULT  {reaction}: books and ledger differ: {wrong}/{}", payers.len());
    }
    println!(
        "CONTROL submitted after the eviction: Err(ClientEvicted) {late_evicted}/{total}, \
         executed {}/{total}",
        evicted.iter().filter(|i| exists(late(**i).id)).count(),
        total = evicted.len()
    );
}

fn payer_account(i: usize) -> u128 {
    100 + i as u128
}

fn payment(i: usize) -> tb::Transfer {
    transfer(1000 + i as u128, payer_account(i), AMOUNT)
}

fn transfer(id: u128, debit_account_id: u128, amount: u128) -> tb::Transfer {
    let credit_account_id = 1;
    let (ledger, code) = (1, 1);
    tb::Transfer {
        id, debit_account_id, credit_account_id, amount, ledger, code, ..Default::default()
    }
}

/// The report: transfers with this `user_data_64` and this `code`. There are none.
fn report_filter() -> tb::QueryFilter {
    tb::QueryFilter { user_data_64: 7, code: 2, limit: 8189, ..Default::default() }
}

/// Creates the accounts, and then transfers until one report takes this long.
fn grow_ledger(clients: &[tb::Client], report_min: Duration) {
    let ids = (1..=2).chain((0..PAYERS).map(payer_account));
    let accounts: Vec<_> =
        ids.map(|id| tb::Account { id, ledger: 1, code: 1, ..Default::default() }).collect();
    block_on(clients[0].create_accounts(&accounts)).unwrap();
    let mut count = 0;
    loop {
        for _ in 0..5 {
            let requests: Vec<_> = (clients[..8].iter())
                .map(|client| {
                    let batch: Vec<_> = (0..8189)
                        .map(|_| {
                            count += 1; // Two kinds of transfers, alternating.
                            let (user_data_64, code) = [(7, 1), (8, 2)][(count % 2) as usize];
                            tb::Transfer { user_data_64, code, ..transfer((1 << 64) + count, 2, 1) }
                        })
                        .collect();
                    client.create_transfers(&batch)
                })
                .collect();
            for request in requests {
                let results = block_on(request).unwrap();
                assert!(results.iter().all(|r| r.status == tb::CreateTransferStatus::Created));
            }
        }
        let start = Instant::now();
        assert!(block_on(clients[0].query_transfers(report_filter())).unwrap().is_empty());
        if start.elapsed() >= report_min {
            println!("{count} transfers; one report takes {:.0?}", start.elapsed());
            return;
        }
    }
}

/// Prints, from the replica's own log, what it did for each client that it told `no_session` while
/// it still had a request from that client.
fn timeline(log: &str) {
    let lines: Vec<&str> = log.lines().collect();
    let time = |i: Option<usize>| i.map_or("-", |i| &lines[i][11..23]);
    println!(
        "\n{:<22}{:<17}{:<17}{:<18}{}",
        "replica's log (UTC)", "session evicted", "told no_session", "request prepared", "executed"
    );
    let mut seen = Vec::new();
    for (told, line) in lines.iter().enumerate() {
        let Some((_, rest)) = line.split_once("on_ping_client: no session (client=") else {
            continue;
        };
        let client = rest.trim_end_matches(')');
        if seen.contains(&client) {
            continue;
        }
        seen.push(client);
        let suffix = format!("client={client}");
        let find = |text: &str| {
            let matches = |line: &str| line.contains(text) && line.ends_with(&suffix);
            (0..lines.len()).rev().find(|i| matches(lines[*i]))
        };
        let prepared = find("primary_pipeline_prepare: request");
        let executed = prepared.and_then(|i| {
            let op = format!(" op={} ", lines[i + 1].rsplit_once("op=")?.1);
            let matches = |line: &str| line.contains("execute_op: executing") && line.contains(&op);
            (i..lines.len()).find(|i| matches(lines[*i]))
        });
        if executed > Some(told) {
            println!(
                "{:<22}{:<17}{:<17}{:<18}{}",
                format!("client {}..", &client[..12]),
                time(find("evicting ")), time(Some(told)), time(prepared), time(executed)
            );
        }
    }
    println!();
}

/// One replica, with the production limits for connections and message sizes. `--development` is
/// for the data file, which may be on a file system without direct I/O.
struct Server {
    process: Child,
    directory: PathBuf,
    address: String,
}

impl Server {
    fn start(tigerbeetle: &str) -> Server {
        let directory = std::env::temp_dir().join(format!("crd43-rust-{}", std::process::id()));
        fs::create_dir(&directory).unwrap();
        let data_file = directory.join("0_0.tigerbeetle");
        let format = Command::new(tigerbeetle)
            .args(["format", "--cluster=0", "--replica=0", "--replica-count=1", "--development"])
            .arg(&data_file)
            .stderr(Stdio::null())
            .status();
        assert!(format.unwrap().success());
        let mut process = Command::new(tigerbeetle)
            .args(["start", "--addresses=0", "--development", "--experimental", "--log-debug"])
            .args(["--limit-pipeline-requests=24", "--limit-request=1MiB"])
            .arg(&data_file)
            .stdin(Stdio::piped()) // The server stops when this process does.
            .stdout(Stdio::piped())
            .stderr(fs::File::create(directory.join("replica.log")).unwrap())
            .spawn()
            .unwrap();
        let mut port = String::new();
        BufReader::new(process.stdout.take().unwrap()).read_line(&mut port).unwrap();
        Server { process, directory, address: format!("127.0.0.1:{}", port.trim()) }
    }
}

impl Drop for Server {
    fn drop(&mut self) {
        let _ = self.process.kill();
        let _ = self.process.wait();
        if let Some(keep) = std::env::args().nth(2) {
            let _ = fs::copy(self.directory.join("replica.log"), keep);
        }
        let _ = fs::remove_dir_all(&self.directory);
    }
}

/// The minimal executor from the client's README.
fn block_on<F: Future>(future: F) -> F::Output {
    use std::sync::Arc;
    use std::task::{Context, Poll, Wake, Waker};

    struct ThreadWaker(thread::Thread);
    impl Wake for ThreadWaker {
        fn wake(self: Arc<Self>) {
            self.0.unpark();
        }
    }
    let waker = Waker::from(Arc::new(ThreadWaker(thread::current())));
    let mut future = Box::pin(future);
    loop {
        match future.as_mut().poll(&mut Context::from_waker(&waker)) {
            Poll::Ready(output) => return output,
            Poll::Pending => thread::park(),
        }
    }
}

//! Linux shared worker for RemotePool, protocol v1 (docs/shared-worker.md).
//! ORT_LIBRARY=... SILERO_MODEL=... cargo run --release --example shared_worker -- /private/vad.sock
#![forbid(unsafe_code)]

#[cfg(not(unix))]
fn main() {
    eprintln!("The shared_worker example requires Linux");
    std::process::exit(1);
}

#[cfg(unix)]
fn main() -> Result<(), Box<dyn std::error::Error>> {
    if !cfg!(target_os = "linux") {
        return Err("The shared_worker example requires Linux".into());
    }
    server::run()
}

#[cfg(unix)]
mod server {
    use koetaba::{BatchResult, MAX_BATCH, SubmitError, Worker, WorkerConfig};
    use std::{
        collections::HashMap,
        env, fs,
        io::{self, Read, Write},
        os::unix::{
            fs::{FileTypeExt, MetadataExt},
            net::{UnixListener, UnixStream},
        },
        path::Path,
        sync::{
            Arc, Mutex,
            mpsc::{self, Receiver, SyncSender},
        },
        thread,
        time::Duration,
    };

    const HELLO: &[u8; 16] = b"KOETABA\0\0\x01\0\0\x3e\x80\x02\0";
    const LIMIT: usize = 64;
    const TIMEOUT: Duration = Duration::from_secs(5);
    const IDLE: Duration = Duration::from_secs(300);
    const OK: u8 = 0;
    const FULL: u8 = 1;
    const FAILED: u8 = 2;
    const UNSUPPORTED: u8 = 3;
    type Score = (u8, f32);

    #[derive(Default)]
    struct Routes {
        // Unique connection IDs, never file descriptors or reusable client slots.
        clients: HashMap<u64, SyncSender<Score>>,
        rejecting: usize,
        sizes: [u64; MAX_BATCH],
    }

    impl Routes {
        fn deliver(&mut self, batch: BatchResult) {
            self.sizes[batch.tokens.len() - 1] += 1;
            for (i, id) in batch.tokens.into_iter().enumerate() {
                if let Some(tx) = self.clients.get(&id) {
                    let answer = batch.scores.as_ref().map_or((FAILED, 0.), |s| (OK, s[i]));
                    // Only one outstanding window per connection. A timed-out
                    // client can disappear without blocking the inference thread.
                    let _ = tx.try_send(answer);
                }
            }
        }
    }

    fn reply(socket: &mut UnixStream, seq: u32, (status, score): Score) -> io::Result<()> {
        let mut buf = [0; 9];
        buf[..4].copy_from_slice(&seq.to_be_bytes());
        buf[4] = status;
        buf[5..].copy_from_slice(&score.to_be_bytes());
        socket.write_all(&buf)
    }

    // RemotePool sends header and audio together. Only partial reads need a
    // second syscall and a shorter timeout. Check the header before waiting
    // for audio so a bad length gets an immediate protocol error.
    fn request(
        socket: &mut UnixStream,
        buf: &mut [u8; 1031],
        expected: u32,
        first: bool,
    ) -> io::Result<Option<bool>> {
        let n = socket.read(buf)?;
        if n == 0 {
            return Ok(None);
        }
        if n < buf.len() {
            socket.set_read_timeout(Some(TIMEOUT))?;
            if n < 7 {
                socket.read_exact(&mut buf[n..7])?;
            }
        }
        let seq = u32::from_be_bytes(buf[..4].try_into().unwrap());
        if seq != expected || buf[5..7] != [4, 0] || buf[4] > 1 || (first && buf[4] == 0) {
            reply(socket, seq, (UNSUPPORTED, 0.))?;
            return Ok(None);
        }
        if n < buf.len() {
            socket.read_exact(&mut buf[n.max(7)..])?;
            socket.set_read_timeout(Some(IDLE))?;
        }
        Ok(Some(buf[4] == 1))
    }

    fn handle(
        mut socket: UnixStream,
        worker: &Worker,
        id: u64,
        rx: Receiver<Score>,
        admit: bool,
    ) -> io::Result<()> {
        socket.set_read_timeout(Some(TIMEOUT))?;
        socket.set_write_timeout(Some(TIMEOUT))?;
        let mut hello = [0; 16];
        socket.read_exact(&mut hello)?;
        let mut welcome = *b"KOETABA\0\0\x01\0";
        welcome[10] = if &hello != HELLO {
            UNSUPPORTED
        } else if admit {
            OK
        } else {
            FULL
        };
        socket.write_all(&welcome)?;
        if welcome[10] != OK {
            return Ok(());
        }

        socket.set_read_timeout(Some(IDLE))?;
        let mut expected = 0;
        let mut stream = None;
        let mut buf = [0; 1031];
        while let Some(fresh) = request(&mut socket, &mut buf, expected, stream.is_none())? {
            if fresh {
                stream = Some(worker.open());
            }
            let answer = match stream.as_ref().unwrap().submit(id, &buf[7..]) {
                Ok(()) => match rx.recv_timeout(TIMEOUT) {
                    Ok(answer) => answer,
                    Err(_) => return Ok(()),
                },
                Err(SubmitError::QueueFull) => (FULL, 0.),
                Err(_) => return Ok(()),
            };
            reply(&mut socket, expected, answer)?;
            expected = expected.wrapping_add(1);
        }
        Ok(())
    }

    fn listen(path: &Path) -> io::Result<UnixListener> {
        let dir = path.parent().ok_or(io::ErrorKind::InvalidInput)?;
        let info = dir.symlink_metadata()?;
        if !info.is_dir()
            || info.uid() != fs::metadata("/proc/self")?.uid()
            || info.mode() & 0o077 != 0
        {
            return Err(io::Error::new(
                io::ErrorKind::PermissionDenied,
                "use a private directory (0700)",
            ));
        }
        let lock = fs::File::open(dir)?;
        lock.lock()?;
        if let Ok(info) = path.symlink_metadata() {
            if !info.file_type().is_socket()
                || !matches!(UnixStream::connect(path), Err(e) if e.kind() == io::ErrorKind::ConnectionRefused)
            {
                return Err(io::ErrorKind::AddrInUse.into());
            }
            fs::remove_file(path)?;
        }
        UnixListener::bind(path)
    }

    // A local benchmark controller requests one aggregate snapshot after
    // every job finishes, then closes stdin after checking the clients.
    fn report(worker: &Worker, routes: &Mutex<Routes>) -> io::Result<()> {
        let mut line = String::new();
        if io::stdin().read_line(&mut line)? > 0 {
            let stats = worker.stats();
            let sizes = routes.lock().unwrap().sizes;
            println!(
                r#"{{"sizes":{:?},"queued":{},"queue_full":{},"inference_errors":{},"active_streams":{}}}"#,
                sizes,
                stats.queued,
                stats.queue_full,
                stats.inference_errors,
                worker.active_streams()
            );
            io::stdin().read_line(&mut line)?;
        }
        Ok(())
    }

    pub fn run() -> Result<(), Box<dyn std::error::Error>> {
        let path = env::args_os().nth(1).ok_or("expected a socket path")?;
        let mut config = WorkerConfig::new(
            env::var_os("ORT_LIBRARY").ok_or("set ORT_LIBRARY")?,
            env::var_os("SILERO_MODEL").ok_or("set SILERO_MODEL")?,
        );
        config.max_wait = Duration::from_micros(1800);
        let routes = Arc::new(Mutex::new(Routes::default()));
        let output = routes.clone();
        let worker = Arc::new(Worker::new(config, move |batch| {
            output.lock().unwrap().deliver(batch)
        })?);
        let listener = listen(Path::new(&path))?;
        if env::args_os().nth(2).as_deref() == Some("--report".as_ref()) {
            let (worker, routes) = (worker.clone(), routes.clone());
            thread::spawn(move || std::process::exit(i32::from(report(&worker, &routes).is_err())));
        }
        let watch = worker.clone();
        thread::spawn(move || {
            loop {
                thread::sleep(Duration::from_secs(1));
                let stats = watch.stats();
                if !stats.running || stats.inference_elapsed > TIMEOUT {
                    eprintln!("Inference worker stopped or stalled");
                    std::process::exit(1);
                }
            }
        });
        println!("Listening on {}", Path::new(&path).display());
        for (id, socket) in (0_u64..).zip(listener.incoming()) {
            let socket = socket?;
            let (tx, rx) = mpsc::sync_channel(1);
            let admit = {
                let mut routes = routes.lock().unwrap();
                let admit = routes.clients.len() < LIMIT;
                if admit {
                    routes.clients.insert(id, tx);
                } else if routes.rejecting < LIMIT {
                    routes.rejecting += 1;
                } else {
                    continue;
                }
                admit
            };
            let (worker, routes) = (worker.clone(), routes.clone());
            thread::Builder::new()
                .stack_size(128 * 1024)
                .spawn(move || {
                    let _ = handle(socket, &worker, id, rx, admit);
                    if admit {
                        routes.lock().unwrap().clients.remove(&id);
                    } else {
                        routes.lock().unwrap().rejecting -= 1;
                    }
                })?;
        }
        Ok(())
    }

    #[test]
    fn reject_bad_headers_without_waiting_for_audio() {
        for (seq, flags, len) in [(1_u32, 1, 1024_u16), (0, 0, 1024), (0, 2, 1024), (0, 1, 2)] {
            let (mut client, mut server) = UnixStream::pair().unwrap();
            client.write_all(&seq.to_be_bytes()).unwrap();
            client.write_all(&[flags]).unwrap();
            client.write_all(&len.to_be_bytes()).unwrap();
            assert_eq!(request(&mut server, &mut [0; 1031], 0, true).unwrap(), None);
            let mut buf = [0; 9];
            client.read_exact(&mut buf).unwrap();
            assert_eq!(&buf[..4], &seq.to_be_bytes());
            assert_eq!(buf[4], UNSUPPORTED);
        }
    }

    #[test]
    fn fresh_and_continuing_windows_consume_exactly_one_request() {
        let (mut client, mut server) = UnixStream::pair().unwrap();
        let mut buf = [0; 1031];
        for seq in 0..3_u32 {
            client.write_all(&seq.to_be_bytes()).unwrap();
            client.write_all(&[u8::from(seq != 1), 4, 0]).unwrap();
            client.write_all(&[seq as u8; 1024]).unwrap();
        }
        for seq in 0..3_u32 {
            assert_eq!(
                request(&mut server, &mut buf, seq, seq == 0).unwrap(),
                Some(seq != 1)
            );
            assert_eq!(buf[7..], [seq as u8; 1024]);
        }
    }
}

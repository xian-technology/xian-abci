//! One consensus owner, one admission stream and one-shot readers.
use super::{Dispatch, MAX_FRAME, Reply, Request, Role, frame, handshake, requests, send, wire};
use anyhow::Result;
use std::{
    io,
    net::Shutdown,
    os::unix::net::{UnixListener, UnixStream},
    sync::{
        Arc, Mutex, OnceLock,
        mpsc::{SyncSender, sync_channel},
    },
    thread,
    time::{Duration, Instant},
};

const READ_LIMIT: usize = 11 * 1024 * 1024;
const MAX_READERS: usize = 64;
const HANDSHAKE_TIMEOUT: Duration = Duration::from_secs(5);
const READ_TIMEOUT: Duration = Duration::from_secs(10);
// Leave room for admission, consensus and handshakes at reader capacity.
const MAX_WORKERS: usize = MAX_READERS + 2 + 8;

struct Call {
    request: Request,
    expires: Option<Instant>,
    response: SyncSender<Result<Dispatch>>,
}

type Check<'a> = dyn Fn(&[u8]) -> Result<wire::ResponseCheckTx> + Sync + 'a;

// The admission worker has its own view of the committed store. Exclude
// publication, including any LMDB remap, for the entire multi-key check.
// The replica owner keeps all staging, consensus and query work.
pub fn serve_pair(
    listener: UnixListener,
    check: impl Fn(&[u8]) -> Result<wire::ResponseCheckTx> + Sync,
    mut handle: impl FnMut(Request) -> Result<Dispatch>,
) -> Result<()> {
    listener.set_nonblocking(true)?;
    let publication = Mutex::new(());
    let admit = |tx: &[u8]| {
        let _parent = publication.lock().expect("publication failed");
        check(tx)
    };
    thread::scope(|scope| {
        let (dispatch, incoming) = sync_channel::<Call>(0);
        let session = Session::new(dispatch, &admit);
        let sockets = scope.spawn(move || session.listen(listener));
        // Dropping an expired read releases its caller without touching the VM.
        for call in incoming {
            if call.expires.is_none_or(|end| Instant::now() < end) {
                let result = {
                    let _write = matches!(
                        call.request,
                        Request::InitChain(_) | Request::CommitBlock(_)
                    )
                    .then(|| publication.lock().expect("admission failed"));
                    handle(call.request)
                };
                let _ = call.response.send(result);
            }
        }
        sockets.join().expect("socket thread panicked")
    })
}

struct Session<'a> {
    dispatch: SyncSender<Call>,
    consensus: OnceLock<()>,
    finished: OnceLock<Result<()>>,
    admission: Mutex<&'a Check<'a>>,
    readers: [Mutex<()>; MAX_READERS],
}

impl<'a> Session<'a> {
    fn new(dispatch: SyncSender<Call>, check: &'a Check<'a>) -> Self {
        Self {
            dispatch,
            consensus: OnceLock::new(),
            finished: OnceLock::new(),
            admission: Mutex::new(check),
            readers: std::array::from_fn(|_| Mutex::new(())),
        }
    }

    fn call(&self, request: Request, expires: Option<Instant>) -> Result<Reply> {
        let (response, reply) = sync_channel(0);
        self.dispatch.send(Call {
            request,
            expires,
            response,
        })?;
        match reply.recv()?? {
            Dispatch::Ready(result) => Ok(result),
            Dispatch::Later(run) => run(),
        }
    }

    fn listen(self, listener: UnixListener) -> Result<()> {
        thread::scope(|scope| -> io::Result<()> {
            let mut workers = Vec::new();
            let result = (|| {
                while self.finished.get().is_none() {
                    workers.retain(Worker::active);
                    if let Some(stream) = poll(&listener)?
                        && workers.len() < MAX_WORKERS
                    {
                        workers.push(Worker::start(scope, stream, &self)?);
                    }
                }
                Ok(())
            })();
            for worker in workers {
                let _ = worker.socket.shutdown(Shutdown::Both);
            }
            result
        })?;
        self.finished
            .into_inner()
            .expect("consensus did not finish")
    }

    fn connection(&self, mut stream: UnixStream, deadline: &Deadline) -> Result<()> {
        let hello = handshake(&mut stream)?;
        match hello.role() {
            Role::Consensus if self.consensus.set(()).is_ok() => {
                deadline.start(None);
                let result = self.primary(stream, hello);
                let _ = self.finished.set(result);
                Ok(())
            }
            Role::Admission => {
                deadline.start(None);
                self.admit(stream, hello)
            }
            Role::Read => {
                let end = Instant::now() + READ_TIMEOUT;
                deadline.start(Some(end));
                self.read(stream, hello, end)
            }
            _ => send(
                &mut stream,
                Reply::Error("consensus connection unavailable".into()),
            ),
        }
    }

    fn primary(&self, mut stream: UnixStream, hello: wire::Open) -> Result<()> {
        send(&mut stream, Reply::Open(hello))?;
        requests(stream, MAX_FRAME, |request| match request {
            Request::Open(_) | Request::Query(_) => Ok(unavailable("consensus")),
            _ => self.call(request, None),
        })
    }

    fn admit(&self, mut stream: UnixStream, hello: wire::Open) -> Result<()> {
        let Some(check) = self
            .consensus
            .get()
            .and_then(|_| self.admission.try_lock().ok())
        else {
            return send(
                &mut stream,
                Reply::Error("admission connection unavailable".into()),
            );
        };
        send(&mut stream, Reply::Open(hello))?;
        requests(stream, READ_LIMIT, |request| match request {
            Request::CheckTx(request) => check(&request.tx).map(Reply::CheckTx),
            _ => Ok(unavailable("admission")),
        })
    }

    fn read(&self, mut stream: UnixStream, hello: wire::Open, end: Instant) -> Result<()> {
        let Some(slot) = self.readers.iter().find_map(|slot| slot.try_lock().ok()) else {
            return send(
                &mut stream,
                Reply::Error("too many Malachite readers".into()),
            );
        };
        send(&mut stream, Reply::Open(hello))?;
        let Some(request) = frame(&mut stream, READ_LIMIT)? else {
            return Ok(());
        };
        let reply = match request.value {
            Some(op @ (Request::Query(_) | Request::Info(_))) => self.call(op, Some(end))?,
            _ => unavailable("read"),
        };
        send(&mut stream, reply)?;
        // The listener has a second descriptor for deadlines. Explicit EOF
        // lets the client reuse this reader slot without waiting for a poll.
        drop(slot);
        stream.shutdown(Shutdown::Write)?;
        Ok(())
    }
}

fn unavailable(role: &str) -> Reply {
    Reply::Error(format!("operation is unavailable on the {role} connection"))
}

fn poll(listener: &UnixListener) -> io::Result<Option<UnixStream>> {
    match listener.accept() {
        Ok((stream, _)) => {
            stream.set_nonblocking(false)?;
            Ok(Some(stream))
        }
        Err(e) if e.kind() == io::ErrorKind::WouldBlock => {
            thread::sleep(Duration::from_millis(1));
            Ok(None)
        }
        Err(e) if e.kind() == io::ErrorKind::Interrupted => Ok(None),
        Err(e) => Err(e),
    }
}

// Use absolute deadlines, including time spent waiting on the VM or writing a reply.
struct Deadline {
    handshake: Instant,
    service: OnceLock<Option<Instant>>,
}

impl Deadline {
    fn start(&self, end: Option<Instant>) {
        self.service.set(end).expect("already opened");
    }

    fn expired(&self) -> bool {
        self.service
            .get()
            .copied()
            .unwrap_or(Some(self.handshake))
            .is_some_and(|end| Instant::now() >= end)
    }
}

struct Worker<'scope> {
    socket: UnixStream,
    deadline: Arc<Deadline>,
    task: thread::ScopedJoinHandle<'scope, ()>,
}

impl<'scope> Worker<'scope> {
    fn start(
        scope: &'scope thread::Scope<'scope, '_>,
        stream: UnixStream,
        session: &'scope Session<'_>,
    ) -> io::Result<Self> {
        let socket = stream.try_clone()?;
        let timer = Arc::new(Deadline {
            handshake: Instant::now() + HANDSHAKE_TIMEOUT,
            service: OnceLock::new(),
        });
        let deadline = timer.clone();
        let task = thread::Builder::new().spawn_scoped(scope, move || {
            // Only a lost consensus stream ends the session.
            let _ = session.connection(stream, &timer);
        })?;
        Ok(Self {
            socket,
            deadline,
            task,
        })
    }

    fn active(&self) -> bool {
        if self.deadline.expired() {
            let _ = self.socket.shutdown(Shutdown::Both);
        }
        !self.task.is_finished()
    }
}

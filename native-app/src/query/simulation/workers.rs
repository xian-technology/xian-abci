use std::{
    cell::RefCell,
    sync::mpsc,
    thread::{self, JoinHandle},
    time::{Duration, Instant},
};
use xian_vm_core::lmdb_env::{LmdbEnv, ReadSnapshot};

// The private native profile uses the default simulation service limits.
const CONCURRENCY: usize = 2;
const TIMEOUT: Duration = Duration::from_secs(3);

#[derive(Default)]
pub(crate) struct Workers(RefCell<Vec<JoinHandle<()>>>);

impl Workers {
    pub(super) fn start<T: Send + 'static, F: FnOnce(ReadSnapshot) -> T + Send + 'static>(
        &self,
        env: &LmdbEnv,
        run: F,
    ) -> Result<impl FnOnce() -> Result<T, String> + Send + use<T, F>, String> {
        let mut active = self.0.borrow_mut();
        active.retain(|job| !job.is_finished());
        let slots = env.max_pinned_readers().map_err(fault)?.min(CONCURRENCY);
        if active.len() >= slots {
            return Err("Simulation capacity exceeded on this node; retry later".into());
        }
        let reader = env.snapshot().map_err(fault)?;
        let (send, recv) = mpsc::channel();
        let start = Instant::now();
        let handle = thread::Builder::new()
            .name("simulate".into())
            .spawn(move || {
                let _ = send.send(run(reader));
            })
            .map_err(fault)?;
        active.push(handle);
        Ok(move || {
            recv.recv_timeout(TIMEOUT.saturating_sub(start.elapsed()))
                .map_err(|e| match e {
                    mpsc::RecvTimeoutError::Timeout => format!(
                        "Simulation timed out on this node after {} ms",
                        TIMEOUT.as_millis()
                    ),
                    mpsc::RecvTimeoutError::Disconnected => {
                        "Simulation error: worker stopped".into()
                    }
                })
        })
    }
}

fn fault(error: impl std::fmt::Display) -> String {
    format!("Simulation preparation failed: {error}")
}

impl Drop for Workers {
    fn drop(&mut self) {
        // A timeout only ends the wait. Release every pinned reader before
        // dropping the store lock, even on a broken consensus connection.
        for job in self.0.get_mut().drain(..) {
            let _ = job.join();
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::Store;

    #[test]
    fn readers_outlive_client_waits_and_keep_the_same_parent() {
        let dir = tempfile::tempdir().unwrap();
        Store::create(dir.path()).unwrap();
        let store = Store::open(dir.path()).unwrap();
        let env = store.committed_store();
        env.write(|tx| tx.put(b"key", b"old")).unwrap();
        let workers = Workers::default();
        let (go, wait) = mpsc::channel();
        let first = workers
            .start(env, move |reader| {
                wait.recv().unwrap();
                reader
                    .read(|tx| Ok(tx.get(b"key")?.unwrap().to_vec()))
                    .unwrap()
            })
            .unwrap();
        let (release, hold) = mpsc::channel();
        let second = workers
            .start(env, move |reader| {
                hold.recv().unwrap();
                drop(reader);
            })
            .unwrap();
        drop(second);
        env.write(|tx| tx.put(b"key", b"new")).unwrap();
        assert_eq!(
            workers.start(env, |_| ()).err().unwrap(),
            "Simulation capacity exceeded on this node; retry later"
        );
        go.send(()).unwrap();
        assert_eq!(first().unwrap(), b"old");
        release.send(()).unwrap();
        drop(workers);
        assert_eq!(
            env.read(|tx| Ok(tx.get(b"key")?.unwrap().to_vec()))
                .unwrap(),
            b"new"
        );
    }

    #[test]
    fn timeout_does_not_free_a_running_job() {
        let dir = tempfile::tempdir().unwrap();
        Store::create(dir.path()).unwrap();
        let store = Store::open(dir.path()).unwrap();
        let env = store.committed_store();
        let workers = Workers::default();
        let (go, wait) = mpsc::channel();
        let first = workers.start(env, move |_| wait.recv()).unwrap();
        assert_eq!(
            first().unwrap_err(),
            "Simulation timed out on this node after 3000 ms"
        );
        let (release, hold) = mpsc::channel();
        let second = workers.start(env, move |_| hold.recv()).unwrap();
        assert!(workers.start(env, |_| ()).is_err());
        go.send(()).unwrap();
        release.send(()).unwrap();
        second().unwrap().unwrap();
    }
}

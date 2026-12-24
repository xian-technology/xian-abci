//! Failing disks, damaged files and concurrent use.
use std::io;
use std::sync::Arc;
use std::sync::atomic::{AtomicBool, AtomicI64, Ordering};

use redb::{StorageBackend, backends::FileBackend};

use super::*;

/// A disk that runs out of space after `left` more operations.
#[derive(Debug)]
pub(crate) struct FullDisk {
    file: FileBackend,
    left: Arc<AtomicI64>,
}

impl FullDisk {
    pub(crate) fn open(path: &Path, left: i64) -> (Result<Database, redb::DatabaseError>, Self) {
        let options = || {
            std::fs::OpenOptions::new()
                .read(true)
                .write(true)
                .open(path)
        };
        let left = Arc::new(AtomicI64::new(left));
        let disk = |file| Self {
            file,
            left: Arc::clone(&left),
        };
        let file = FileBackend::new(options().unwrap()).unwrap();
        let database = Database::builder().create_with_backend(disk(file));
        // The second handle only reports how much space is left.
        let idle = tempfile::tempfile().unwrap();
        (database, disk(FileBackend::new(idle).unwrap()))
    }

    /// Whether an operation has failed.
    pub(crate) fn failed(&self) -> bool {
        self.left.load(Ordering::SeqCst) < 0
    }

    fn take(&self) -> io::Result<()> {
        if self.left.fetch_sub(1, Ordering::SeqCst) <= 0 {
            self.left.store(-1, Ordering::SeqCst);
            return Err(io::ErrorKind::StorageFull.into());
        }
        Ok(())
    }
}

impl StorageBackend for FullDisk {
    fn len(&self) -> io::Result<u64> {
        self.file.len()
    }
    fn read(&self, offset: u64, len: usize) -> io::Result<Vec<u8>> {
        self.file.read(offset, len)
    }
    fn set_len(&self, len: u64) -> io::Result<()> {
        self.take()?;
        self.file.set_len(len)
    }
    fn sync_data(&self, eventual: bool) -> io::Result<()> {
        self.take()?;
        self.file.sync_data(eventual)
    }
    fn write(&self, offset: u64, data: &[u8]) -> io::Result<()> {
        self.take()?;
        self.file.write(offset, data)
    }
}

fn assert_consistent(store: &Store, state: &ChainState) {
    let read = store.0.begin_read().unwrap();
    let floor = snapshot::validate_retained(&read, state, false).unwrap();
    let meta = read.open_table(STATE).unwrap();
    snapshot::validate_history(&read, chain_key(&meta).unwrap(), floor).unwrap();
    for height in 1..=state.height {
        let found = store.transaction(&tx_hash(&[height as u8])).unwrap();
        assert_eq!(
            found.map(|(block, _)| block.height),
            (height >= floor).then_some(height)
        );
    }
}

#[test]
fn a_full_disk_at_any_write_leaves_the_block_before_or_after_the_commit() {
    let source = tempfile::tempdir().unwrap();
    let (store, state) = validator_history(source.path(), 6);
    let raw = vec![7];
    let next = decided(7, 80, state.hash, vec![raw.clone()]);
    let txs = std::slice::from_ref(&raw);
    drop(store);
    let mut outcomes = [0; 3];
    for left in 0.. {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("chain.redb");
        std::fs::copy(source.path().join("chain.redb"), &path).unwrap();
        let (database, disk) = FullDisk::open(&path, left);
        let mut published = false;
        let pruned = database.map_err(anyhow::Error::from).and_then(|database| {
            let store = Store(database, watch::Sender::new(6));
            store.stage(&next, txs)?;
            store.complete(&state, &next, &[])?;
            published = true;
            store.prune_batch(3, policy(&store.state()?.unwrap(), None, 1))
        });
        // Closing the store after a successful commit can fail as well.
        assert!(pruned.is_ok() || disk.failed(), "write {left}");

        let store = Store::open(dir.path()).unwrap();
        let staged = store.pending().unwrap().is_some();
        let found = store.state().unwrap().unwrap();
        assert!(!published || found.height == 7, "write {left}");
        outcomes[usize::from(staged) + 2 * usize::from(found.height == 7)] += 1;
        let done = if found.height == 7 {
            assert!(!staged);
            found
        } else {
            // A restart continues from whichever step was durable.
            assert!(store.block(7).unwrap().is_none());
            if !staged {
                store.stage(&next, txs).unwrap();
            }
            store.complete(&found, &next, &[]).unwrap()
        };
        assert_consistent(&store, &store.state().unwrap().unwrap());
        assert_eq!((done.height, done.hash), (7, Some(next.hash)));
        if !disk.failed() {
            break;
        }
    }
    assert!(outcomes.iter().all(|&count| count > 0), "{outcomes:?}");
}

#[test]
fn a_truncated_store_is_refused_or_empty_but_never_shorter() {
    let source = tempfile::tempdir().unwrap();
    let (store, _) = validator_history(source.path(), 6);
    drop(store);
    let whole = std::fs::read(source.path().join("chain.redb")).unwrap();
    for keep in [
        0,
        1,
        64,
        320,
        4096,
        whole.len() / 2,
        whole.len() - 4096,
        whole.len() - 1,
    ] {
        let dir = tempfile::tempdir().unwrap();
        std::fs::write(dir.path().join("chain.redb"), &whole[..keep]).unwrap();
        let opened = std::panic::catch_unwind(|| {
            Store::open(dir.path()).and_then(|store| Ok(store.state()?.map(|state| state.height)))
        });
        println!("keep {keep} of {}: {opened:?}", whole.len());
        // An emptied file is a fresh store. The signing journal and the
        // application then refuse the start.
        assert!(
            matches!(opened, Err(_) | Ok(Err(_)) | Ok(Ok(None | Some(6)))),
            "keep {keep}"
        );
    }
}

#[test]
fn pruning_commits_reads_and_snapshots_run_side_by_side() {
    const TIP: u64 = 120;
    let source = tempfile::tempdir().unwrap();
    let store = Store::open(source.path()).unwrap();
    store.init(&genesis()).unwrap();
    let done = AtomicBool::new(false);
    let working = || !done.load(Ordering::Relaxed);
    let snapshots = std::thread::scope(|scope| {
        scope.spawn(|| {
            let mut state = genesis();
            for height in 1..=TIP {
                let raw = vec![height as u8];
                let next = decided(height, 10 + height * 10, state.hash, vec![raw.clone()]);
                store.stage(&next, std::slice::from_ref(&raw)).unwrap();
                state = store.complete(&state, &next, &[]).unwrap();
            }
            done.store(true, Ordering::Relaxed);
        });
        scope.spawn(|| {
            while working() {
                let Some(state) = store.state().unwrap().filter(|state| state.height > 0) else {
                    continue;
                };
                if let Err(error) = store.prune_batch(5, policy(&state, None, 1)) {
                    let error = error.to_string();
                    assert!(
                        error.contains("does not match the Rust checkpoint")
                            || error.contains("chain advanced")
                            || error.contains("finish the pending"),
                        "{error}"
                    );
                }
            }
        });
        scope.spawn(|| {
            // The reads of a syncing peer and of RPC clients.
            while working() {
                let (state, floor) = store.state_and_floor().unwrap();
                let head = state.unwrap().height;
                let blocks = store.range(floor..=head, 4).unwrap();
                for pair in blocks.windows(2) {
                    assert_eq!(pair[1].previous_hash, Some(pair[0].hash));
                }
                for height in floor..=head {
                    if store.block(height).unwrap().is_none() {
                        assert!(store.history_floor().unwrap() > height || height == 0);
                    }
                    store.transaction(&tx_hash(&[height as u8])).unwrap();
                    let context = store.evidence_context(height).unwrap();
                    assert!(context.is_some() || height == 0, "height {height}");
                }
            }
        });
        let copies = scope.spawn(|| {
            let mut taken = 0;
            while working() {
                let target = tempfile::tempdir().unwrap();
                match store.copy_snapshot(&target.path().join("copy")) {
                    Ok(()) => taken += 1,
                    Err(error) => {
                        let error = format!("{error:#}");
                        // Before the first block, and between stage and complete.
                        assert!(
                            error.contains("finish the pending") || error.contains("contiguous"),
                            "{error}"
                        );
                    }
                }
            }
            taken
        });
        copies.join().unwrap()
    });
    assert!(snapshots > 0);
    let state = store.state().unwrap().unwrap();
    assert_eq!(state.height, TIP);
    store.prune_batch(5, policy(&state, None, 1)).unwrap();
    store.prune_batch(5, policy(&state, None, 1)).unwrap();
    assert_eq!(store.history_floor().unwrap(), TIP - 4);
    assert_consistent(&store, &store.state().unwrap().unwrap());
}

/// An interrupted restore is repeated from the same archive, and compares the
/// file it installed with the one it verified again.
#[test]
fn a_verified_snapshot_copy_has_the_same_bytes_every_time() {
    let source = tempfile::tempdir().unwrap();
    let (store, _) = validator_history(source.path(), 6);
    let archive = tempfile::tempdir().unwrap();
    store.copy_snapshot(archive.path()).unwrap();
    let verified = || {
        let staged = tempfile::tempdir().unwrap();
        let path = staged.path().join("chain.redb");
        std::fs::copy(archive.path().join("chain.redb"), &path).unwrap();
        let copy = Store::open_existing(staged.path()).unwrap();
        copy.validate_snapshot().unwrap();
        copy.state().unwrap();
        drop(copy);
        std::fs::read(path).unwrap()
    };
    assert!(verified() == verified());
}

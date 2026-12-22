use std::path::Path;

use anyhow::{Context, Result, ensure};
use redb::{Database, ReadableTable, TableDefinition};
use sha2::{Digest, Sha256};

use crate::consensus::Address;

const META: TableDefinition<&str, &[u8]> = TableDefinition::new("signing_identity_v1");
const MARKS: TableDefinition<u8, (u64, u32, &[u8; 32])> = TableDefinition::new("signatures_v1");
const CHECKPOINT_FLOOR: &str = "checkpoint_floor";

#[derive(Clone, Copy)]
#[repr(u8)]
pub enum Step {
    Part,
    Proposal,
    Prevote,
    VoteExtension,
    Precommit,
}

pub struct SigningFence(Database);

impl SigningFence {
    pub fn open(
        path: &Path,
        domain: [u8; 32],
        validator: Address,
        peer: &[u8],
        started: bool,
    ) -> Result<Self> {
        let database = Self::open_journal(path, started)?;
        let identity = postcard::to_allocvec(&(domain, validator, peer))?;
        let read = database.begin_read()?;
        if !started && read.list_tables()?.next().is_none() {
            Self::initialize(&database, &identity)?;
        } else {
            Self::verify_binding(&read, &identity)?;
        }
        Ok(Self(database))
    }

    fn open_journal(path: &Path, started: bool) -> Result<Database> {
        if started {
            Database::open(path).with_context(|| {
                format!(
                    "opening required validator signing state {}",
                    path.display()
                )
            })
        } else {
            Database::create(path)
                .with_context(|| format!("opening validator signing state {}", path.display()))
        }
    }

    fn initialize(database: &Database, identity: &[u8]) -> Result<()> {
        let write = database.begin_write()?;
        write.open_table(META)?.insert("identity", identity)?;
        write.open_table(MARKS)?;
        write.commit()?;
        Ok(())
    }

    fn verify_binding(read: &redb::ReadTransaction, identity: &[u8]) -> Result<()> {
        // A write transaction would silently recreate a missing table.
        let meta = read.open_table(META)?;
        let saved = meta
            .get("identity")?
            .context("validator signing state is missing its identity")?;
        ensure!(
            saved.value() == identity,
            "validator signing identity differs from its stored binding"
        );
        read.open_table(MARKS)
            .context("validator signing state is missing its watermarks")?;
        Ok(())
    }

    pub fn check_start(&self, head: u64, started: bool) -> Result<()> {
        let read = self.0.begin_read()?;
        let floor = checkpoint_floor(&read.open_table(META)?)?;
        let table = read.open_table(MARKS)?;
        let (height, _, _) = watermark(&table)?;
        ensure!(
            height.max(floor) == 0 || started,
            "validator signing state requires its original consensus store and WAL"
        );
        ensure!(
            head >= floor,
            "chain store is behind the certified signing floor"
        );
        ensure!(
            height <= head.saturating_add(1),
            "chain store is behind the validator signing state"
        );
        Ok(())
    }

    pub fn record_certified_checkpoint(&self, head: u64) -> Result<()> {
        let write = self.0.begin_write()?;
        {
            let (height, _, _) = watermark(&write.open_table(MARKS)?)?;
            let mut meta = write.open_table(META)?;
            let floor = checkpoint_floor(&meta)?;
            ensure!(
                head > 0 && head >= height.max(floor),
                "certified checkpoint is behind the signing watermark"
            );
            meta.insert(CHECKPOINT_FLOOR, head.to_be_bytes().as_slice())?;
        }
        write.commit()?;
        Ok(())
    }

    pub fn record(&self, step: Step, height: u64, round: u32, message: &[u8]) -> Result<()> {
        ensure!(height > 0, "invalid signing height");
        let digest: [u8; 32] = Sha256::digest(message).into();
        let write = self.0.begin_write()?;
        let floor = checkpoint_floor(&write.open_table(META)?)?;
        ensure!(
            height > floor,
            "refusing a signature at or below the certified signing floor"
        );
        {
            let mut table = write.open_table(MARKS)?;
            if let Some(entry) = table.get(step as u8)? {
                let (saved_height, saved_round, saved_digest) = entry.value();
                if (height, round) == (saved_height, saved_round) {
                    ensure!(
                        digest == *saved_digest,
                        "refusing a conflicting consensus signature"
                    );
                    return Ok(());
                }
            }
            ensure!(
                (height, round, step as u8) > watermark(&table)?,
                "refusing a stale consensus signature; the same key may be running on another node"
            );
            table.insert(step as u8, (height, round, &digest))?;
        }
        // The signature may be sent only after the write has reached durable storage.
        write.commit()?;
        Ok(())
    }
}

fn checkpoint_floor(table: &impl ReadableTable<&'static str, &'static [u8]>) -> Result<u64> {
    let Some(bytes) = table.get(CHECKPOINT_FLOOR)? else {
        return Ok(0);
    };
    Ok(u64::from_be_bytes(bytes.value().try_into()?))
}

fn watermark(
    table: &impl ReadableTable<u8, (u64, u32, &'static [u8; 32])>,
) -> Result<(u64, u32, u8)> {
    table.iter()?.try_fold((0, 0, 0), |latest, entry| {
        let (step, mark) = entry?;
        let (height, round, _) = mark.value();
        Ok(latest.max((height, round, step.value())))
    })
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::store::tests::faults::FullDisk;

    fn open(path: &Path, started: bool) -> Result<SigningFence> {
        SigningFence::open(path, [1; 32], Address([2; 20]), b"peer", started)
    }

    #[test]
    fn reopens_with_identical_retries_and_blocks_signing_rollback() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("guard.redb");
        let guard = open(&path, false).unwrap();
        guard.check_start(0, false).unwrap();
        assert!(guard.record(Step::Part, 0, 0, b"pre-genesis").is_err());
        guard
            .record(Step::Part, 1, 0, b"first proposal part")
            .unwrap();
        guard.record(Step::Part, 2, 0, b"part").unwrap();
        guard.record(Step::Proposal, 2, 0, b"proposal").unwrap();
        guard.record(Step::Prevote, 2, 0, b"vote").unwrap();
        guard
            .record(Step::VoteExtension, 2, 0, b"extension")
            .unwrap();
        guard.record(Step::Precommit, 2, 0, b"commit").unwrap();
        assert!(open(&path, true).is_err());
        drop(guard);

        let guard = open(&path, true).unwrap();
        assert!(guard.check_start(0, true).is_err());
        assert!(guard.check_start(1, false).is_err());
        guard.check_start(1, true).unwrap();
        guard.record(Step::Prevote, 2, 0, b"vote").unwrap();
        assert!(guard.record(Step::Prevote, 2, 0, b"other").is_err());
        guard.record(Step::Prevote, 2, 1, b"vote").unwrap();
        assert!(guard.record(Step::Proposal, 1, 0, b"block").is_err());
    }

    #[test]
    fn refuses_incomplete_journal_instead_of_resetting_the_watermark() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("guard.redb");
        let guard = open(&path, false).unwrap();
        guard.record(Step::Precommit, 1, 0, b"block").unwrap();
        let write = guard.0.begin_write().unwrap();
        assert!(write.delete_table(MARKS).unwrap());
        write.commit().unwrap();
        drop(guard);

        // A pre-existing identity always has a signing table, even on a
        // retry of initial enrollment before the node is marked started.
        assert!(open(&path, true).is_err());
        assert!(open(&path, false).is_err());
    }

    #[test]
    fn started_signer_requires_the_bound_state_file() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("guard.redb");
        assert!(open(&path, true).is_err());
        drop(open(&path, false).unwrap());
        assert!(SigningFence::open(&path, [1; 32], Address([8; 20]), b"peer", true).is_err());
    }

    #[test]
    fn certified_recovery_requires_finalized_signatures_and_durably_advances_the_floor() {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("guard.redb");
        let guard = open(&path, false).unwrap();
        guard.record(Step::Prevote, 2, 0, b"vote").unwrap();
        guard.check_start(1, true).unwrap();
        assert!(guard.record_certified_checkpoint(1).is_err());
        guard.record_certified_checkpoint(4).unwrap();
        drop(guard);

        let guard = open(&path, true).unwrap();
        assert!(guard.check_start(3, true).is_err());
        assert!(guard.record_certified_checkpoint(3).is_err());
        assert!(guard.record(Step::Prevote, 2, 0, b"vote").is_err());
        assert!(guard.record(Step::Prevote, 4, 0, b"vote").is_err());
        guard.check_start(4, true).unwrap();
        guard.record(Step::Prevote, 5, 0, b"vote").unwrap();
    }

    #[test]
    fn a_full_disk_never_releases_a_conflicting_signature() {
        let source = tempfile::tempdir().unwrap();
        let guard = open(&source.path().join("guard.redb"), false).unwrap();
        guard.record(Step::Precommit, 1, 0, b"block").unwrap();
        drop(guard);
        let mut refused = 0;
        for left in 0.. {
            let dir = tempfile::tempdir().unwrap();
            let path = dir.path().join("guard.redb");
            std::fs::copy(source.path().join("guard.redb"), &path).unwrap();
            let (database, disk) = FullDisk::open(&path, left);
            let signed = database.is_ok_and(|journal| {
                let guard = SigningFence(journal);
                let signed = guard.record(Step::Prevote, 2, 0, b"vote").is_ok();
                // After an I/O error the journal refuses until a restart.
                assert!(signed || guard.record(Step::Prevote, 2, 0, b"vote").is_err());
                signed
            });
            refused += usize::from(!signed);

            // Restarted with space: whatever was signed still excludes a conflict.
            let guard = open(&path, true).unwrap();
            assert!(guard.record(Step::Precommit, 1, 0, b"other").is_err());
            let conflict = guard.record(Step::Prevote, 2, 0, b"other");
            assert!(!signed || conflict.is_err(), "write {left}");
            if !disk.failed() {
                break;
            }
        }
        assert!(refused > 0);
    }
}

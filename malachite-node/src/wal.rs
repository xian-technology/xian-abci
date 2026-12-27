use std::fs::OpenOptions;
use std::path::Path;

use anyhow::Result;

const FILE_HEADER: usize = 12;
// Compression flag, payload length and checksum.
const ENTRY_HEADER: usize = 13;

/// Removes the zeros a power loss leaves where the last appends never reached the disk.
///
/// The engine reads 13 zeros as an empty entry, which it never writes, cannot decode and
/// does not drop, so no later start would succeed. It syncs the log before a signature
/// leaves the node, and the signing journal still refuses a conflicting one.
pub fn drop_unwritten_tail(path: &Path) -> Result<()> {
    let log = std::fs::read(path)?;
    let mut end = FILE_HEADER;
    while let Some(entry) = log.get(end..).and_then(<[u8]>::first_chunk::<ENTRY_HEADER>) {
        if *entry == [0; ENTRY_HEADER] {
            break;
        }
        let length = u64::from_be_bytes(*entry[1..].first_chunk().expect("13 bytes"));
        end = end
            .saturating_add(ENTRY_HEADER)
            .saturating_add(length as usize);
    }
    let tail = log.get(end..).unwrap_or_default();
    if !tail.is_empty() && tail.iter().all(|byte| *byte == 0) {
        tracing::warn!(
            bytes = tail.len(),
            "dropped the unwritten end of the consensus WAL"
        );
        let file = OpenOptions::new().write(true).open(path)?;
        file.set_len(end as u64)?;
        file.sync_all()?;
    }
    Ok(())
}

#[cfg(test)]
mod tests {
    use super::*;

    fn entry(payload: &[u8]) -> Vec<u8> {
        let mut entry = vec![0];
        entry.extend((payload.len() as u64).to_be_bytes());
        entry.extend([7; 4]);
        entry.extend(payload);
        entry
    }

    fn after_start(log: &[u8]) -> Vec<u8> {
        let dir = tempfile::tempdir().unwrap();
        let path = dir.path().join("consensus.wal");
        std::fs::write(&path, log).unwrap();
        drop_unwritten_tail(&path).unwrap();
        std::fs::read(path).unwrap()
    }

    #[test]
    fn only_zeros_after_the_last_entry_are_removed() {
        let header = [0, 0, 0, 1, 0, 0, 0, 0, 0, 0, 0, 9];
        // Zeros at the end of a payload belong to their entry.
        let log = [&header[..], &entry(b"vote"), &entry(&[0; 40])].concat();
        for written in [&header[..], &log] {
            for zeros in [0, 1, 13, 4096] {
                assert_eq!(after_start(&[written, &vec![0; zeros]].concat()), written);
            }
        }

        // Anything else is damage, which the engine has to report.
        for damaged in [
            [&log[..], &[0; 13], &entry(b"vote")].concat(),
            [&log[..], &entry(b"vote")[..15]].concat(),
            [&log[..], &[0], &[255; 8], &[0; 40]].concat(),
            header[..7].to_vec(),
        ] {
            assert_eq!(after_start(&damaged), damaged);
        }
    }
}

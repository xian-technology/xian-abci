//! Process-local signing observations. Never feed these into block validation,
//! rewards or penalties: even a valid certificate can omit a healthy validator.
use std::sync::Arc;
use std::sync::atomic::{AtomicU64, Ordering::Relaxed};

use serde::{Deserialize, Serialize};
use tokio::sync::watch;

use super::{Address, Validator, ValidatorSet};
use crate::signing_fence::Step;

#[derive(Clone, Copy, Debug, Default, PartialEq, Serialize, Deserialize)]
#[serde(rename_all = "lowercase")]
pub(crate) enum Mode {
    #[default]
    Replica,
    Local,
    Remote,
}

#[derive(Clone, Debug, Default, PartialEq, Serialize, Deserialize)]
pub(crate) struct SigningStatus {
    pub mode: Mode,
    pub expected: bool,
    pub expected_since_height: u64,
    pub session_up: bool,
    pub last_prevote_height: u64,
    pub last_precommit_height: u64,
    pub failures_total: u64,
}

#[derive(Default)]
pub(super) struct Progress {
    prevote: AtomicU64,
    precommit: AtomicU64,
    failures: AtomicU64,
}

impl Progress {
    pub fn record(&self, step: Step, height: u64, success: bool) {
        if !success {
            self.failures.fetch_add(1, Relaxed);
            return;
        }
        let watermark = match step {
            Step::Prevote => &self.prevote,
            Step::Precommit => &self.precommit,
            _ => return,
        };
        watermark.fetch_max(height, Relaxed);
    }
}

/// Read-only access to the signer's observations, without a key or signing handle.
pub(crate) struct Observer {
    address: Address,
    progress: Arc<Progress>,
    remote_failure: Option<watch::Receiver<bool>>,
    expected_since: AtomicU64,
}

impl Observer {
    pub(super) fn new(
        address: Address,
        progress: Arc<Progress>,
        remote_failure: Option<watch::Receiver<bool>>,
    ) -> Self {
        Self {
            address,
            progress,
            remote_failure,
            expected_since: AtomicU64::default(),
        }
    }

    pub fn active<'a>(&self, validators: &'a ValidatorSet) -> Option<&'a Validator> {
        validators
            .validators()
            .iter()
            .find(|entry| entry.address == self.address)
    }

    /// The host is the only writer. A short catch-up mutes expectations
    /// without granting a new startup grace period on every sync transition.
    pub fn update(&self, height: u64, validators: &ValidatorSet, catching_up: bool) {
        if self.active(validators).is_none() {
            self.expected_since.store(0, Relaxed);
        } else if !catching_up && self.expected_since.load(Relaxed) == 0 {
            self.expected_since.store(height, Relaxed);
        }
    }

    /// Derive eligibility from the same head and roster as the RPC reply.
    /// A read can race a committee transition while the host is publishing.
    pub fn status(&self, eligible_at: Option<u64>) -> SigningStatus {
        let since = eligible_at.map_or(0, |head| match self.expected_since.load(Relaxed) {
            0 => head,
            start => start.min(head),
        });
        let (mode, session_up) = match &self.remote_failure {
            None => (Mode::Local, true),
            Some(failed) => (
                Mode::Remote,
                !*failed.borrow() && failed.has_changed().is_ok(),
            ),
        };
        SigningStatus {
            mode,
            expected: since != 0,
            expected_since_height: since,
            session_up,
            last_prevote_height: self.progress.prevote.load(Relaxed),
            last_precommit_height: self.progress.precommit.load(Relaxed),
            failures_total: self.progress.failures.load(Relaxed),
        }
    }
}

#[cfg(test)]
mod tests {
    use malachitebft_core_types::{Context, NilOrVal, Round};
    use malachitebft_signing::Signer;

    use super::*;
    use crate::consensus::{Height, PrivateKey, XianContext, XianSigner};
    use crate::signing_fence::SigningFence;

    #[test]
    fn eligibility_tracks_current_roster_and_sync_transitions() {
        let roster = |seed| {
            let public = PrivateKey::from([seed; 32]).public_key();
            ValidatorSet::new(vec![Validator::new(public, 1)]).unwrap()
        };
        let observer = XianSigner::new([2; 32], PrivateKey::from([5; 32])).observer();
        let members = roster(5);
        let others = roster(6);
        for (height, validators, syncing, since) in [
            (600, &members, true, 0),
            (601, &members, false, 601),
            (602, &members, false, 601),
            (603, &others, false, 0),
            (604, &members, false, 604),
            (605, &members, true, 0),
            (606, &members, false, 604),
        ] {
            observer.update(height, validators, syncing);
            let active = observer.active(validators).is_some() && !syncing;
            let status = observer.status(active.then_some(height));
            assert_eq!(status.mode, Mode::Local);
            assert!(status.session_up);
            assert_eq!(status.expected, since > 0);
            assert_eq!(status.expected_since_height, since);
        }
        // A stale local watermark cannot override a new roster or older read.
        assert!(!observer.status(None).expected);
        assert_eq!(observer.status(Some(599)).expected_since_height, 599);
    }

    #[tokio::test(flavor = "multi_thread")]
    async fn only_successful_signatures_advance_shared_vote_heights() {
        let dir = tempfile::tempdir().unwrap();
        let key = PrivateKey::from([7; 32]);
        let address = Address::from_public_key(&key.public_key());
        let fence = SigningFence::open(
            &dir.path().join("journal"),
            [2; 32],
            address,
            b"peer",
            false,
        )
        .unwrap();
        let signer = XianSigner::with_fence([2; 32], key, Arc::new(fence));
        let observer = signer.observer();
        let engine = signer.clone();
        let precommit =
            |height| XianContext.new_precommit(Height(height), Round::ZERO, NilOrVal::Nil, address);
        engine.sign_vote(precommit(17)).await.unwrap();
        engine.sign_vote(precommit(17)).await.unwrap();
        assert!(engine.sign_vote(precommit(16)).await.is_err());
        let prevote = XianContext.new_prevote(Height(18), Round::ZERO, NilOrVal::Nil, address);
        signer.sign_vote(prevote).await.unwrap();
        let status = observer.status(None);
        assert_eq!(status.last_precommit_height, 17);
        assert_eq!(status.last_prevote_height, 18);
        assert_eq!(status.failures_total, 1);
    }
}

//! Tells the operator when this node cannot catch up because no peer offers
//! the next block. The engine only mentions that at debug level.

use std::any::Any;
use std::sync::{Arc, Mutex};
use std::time::{Duration, Instant};

use bytes::Bytes;
use malachitebft_app_channel::app::types::codec::{Codec, HasEncodedLen};
use malachitebft_app_channel::app::types::sync::Status;

use crate::consensus::{XianCodec, XianContext};

const POLL: Duration = Duration::from_secs(5);
/// How long a node may stand still before it warns, and how long the last
/// report of a peer counts. Peers report every two seconds.
const PATIENCE: Duration = Duration::from_secs(60);
const MAX_PAUSE: Duration = Duration::from_secs(60 * 60);

/// What the peers last said about the block this node needs next.
#[derive(Debug)]
struct Offers {
    needed: u64,
    peer: Option<Instant>,
    /// A peer that has reached the block, and the highest reported height.
    ahead: Option<(Instant, u64)>,
    /// A peer that has reached the block and still keeps it.
    source: Option<Instant>,
}

impl Offers {
    fn new(needed: u64) -> Self {
        Self {
            needed,
            peer: None,
            ahead: None,
            source: None,
        }
    }

    fn report(&mut self, lowest: u64, tip: u64, now: Instant) {
        self.peer = Some(now);
        if tip < self.needed {
            return;
        }
        let highest = self.ahead.map_or(tip, |(_, highest)| highest.max(tip));
        self.ahead = Some((now, highest));
        if lowest <= self.needed {
            self.source = Some(now);
        }
    }

    /// Whether the node has nobody to sync from, with the highest height of a
    /// peer. A chain that stands still has peers, but none that is ahead.
    fn missing(&self, catching_up: bool, now: Instant) -> Option<Option<u64>> {
        let recent = |seen: Instant| now.duration_since(seen) < PATIENCE;
        if self.source.is_some_and(recent) {
            return None;
        }
        match self.ahead {
            Some((seen, highest)) if recent(seen) => Some(Some(highest)),
            _ => (catching_up && !self.peer.is_some_and(recent)).then_some(None),
        }
    }
}

/// Decides when to warn. The pause between two warnings grows up to an hour.
struct Stall {
    since: Instant,
    pause: Duration,
}

impl Stall {
    fn new(now: Instant) -> Self {
        Self {
            since: now,
            pause: PATIENCE,
        }
    }

    fn is_due(&self, now: Instant) -> bool {
        now.duration_since(self.since) >= self.pause
    }

    fn warned(&mut self, now: Instant) {
        self.since = now;
        self.pause = (self.pause * 10).min(MAX_PAUSE);
    }
}

/// The wire codec of the network, which also notes what peers offer.
#[derive(Clone)]
pub struct SyncWatch(Arc<Mutex<Offers>>);

impl SyncWatch {
    pub fn new(height: u64) -> Self {
        Self(Arc::new(Mutex::new(Offers::new(height + 1))))
    }

    fn offers(&self) -> std::sync::MutexGuard<'_, Offers> {
        self.0.lock().expect("sync watch lock")
    }

    /// Warn while the node stands still without a source, for ever.
    pub async fn run(&self, height: impl Fn() -> u64, catching_up: impl Fn() -> bool) {
        let mut stall = Stall::new(Instant::now());
        loop {
            tokio::time::sleep(POLL).await;
            let (height, now) = (height(), Instant::now());
            let mut offers = self.offers();
            if offers.needed != height + 1 {
                *offers = Offers::new(height + 1);
                stall = Stall::new(now);
            } else if stall.is_due(now)
                && let Some(highest) = offers.missing(catching_up(), now)
            {
                stall.warned(now);
                warn(height, highest);
            }
        }
    }
}

fn warn(height: u64, highest: Option<u64>) {
    let peers = highest.map_or_else(
        || "none heard".to_owned(),
        |highest| format!("up to height {highest}"),
    );
    tracing::warn!(
        height,
        peers,
        "cannot catch up: no peer offers block {}. Either no peer is reachable, or all reachable \
         peers have pruned this block. Check the configured peers, add one with the full history \
         or start this node from a certified state snapshot",
        height + 1
    );
}

impl<T: 'static> Codec<T> for SyncWatch
where
    XianCodec: Codec<T>,
{
    type Error = <XianCodec as Codec<T>>::Error;

    fn decode(&self, bytes: Bytes) -> Result<T, Self::Error> {
        let message = XianCodec.decode(bytes)?;
        if let Some(status) = (&message as &dyn Any).downcast_ref::<Status<XianContext>>() {
            let (lowest, tip) = (status.history_min_height.0, status.tip_height.0);
            self.offers().report(lowest, tip, Instant::now());
        }
        Ok(message)
    }

    fn encode(&self, message: &T) -> Result<Bytes, Self::Error> {
        XianCodec.encode(message)
    }
}

impl<T: 'static> HasEncodedLen<T> for SyncWatch
where
    XianCodec: HasEncodedLen<T>,
{
    fn encoded_len(&self, message: &T) -> Result<usize, <Self as Codec<T>>::Error> {
        XianCodec.encoded_len(message)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use crate::consensus::Height;
    use malachitebft_app_channel::app::types::PeerId;

    const SECOND: Duration = Duration::from_secs(1);

    /// What a node at height 9 finds missing `after` the peers' last reports.
    fn missing(peers: &[(u64, u64)], catching_up: bool, after: Duration) -> Option<Option<u64>> {
        let (mut offers, now) = (Offers::new(10), Instant::now());
        for (lowest, tip) in peers {
            offers.report(*lowest, *tip, now);
        }
        offers.missing(catching_up, now + after)
    }

    #[test]
    fn only_a_node_without_a_source_misses_one() {
        for (peers, catching_up, expected) in [
            // Nobody is there. A validator that was level just waits for votes.
            (&[][..], true, Some(None)),
            (&[], false, None),
            // Every peer that is far enough has pruned block 10.
            (&[(11, 40), (20, 30)], true, Some(Some(40))),
            (&[(11, 40), (1, 9)], false, Some(Some(40))),
            // One peer still keeps it, so the sync is only slow.
            (&[(11, 40), (10, 10)], true, None),
            // The whole chain stands still at height 9.
            (&[(1, 9), (5, 9)], true, None),
        ] {
            assert_eq!(missing(peers, catching_up, SECOND), expected, "{peers:?}");
        }
    }

    #[test]
    fn a_peer_that_went_silent_no_longer_counts() {
        for peers in [&[(1, 40)][..], &[(11, 40)], &[(1, 9)]] {
            assert_ne!(missing(peers, true, PATIENCE - SECOND), Some(None));
            assert_eq!(missing(peers, true, PATIENCE), Some(None));
            assert_eq!(missing(peers, false, PATIENCE), None);
        }
    }

    #[test]
    fn warnings_become_rare() {
        let start = Instant::now();
        let mut stall = Stall::new(start);
        let mut warnings = Vec::new();
        for second in 0..4 * 3600 {
            let now = start + SECOND * second;
            if stall.is_due(now) {
                stall.warned(now);
                warnings.push(second);
            }
        }
        assert_eq!(warnings, [60, 660, 4260, 7860, 11460]);
    }

    #[test]
    fn the_codec_notes_the_reports_of_peers() {
        let watch = SyncWatch::new(9);
        let status = Status::<XianContext> {
            peer_id: PeerId::from_bytes(&[0, 1, 7]).unwrap(),
            tip_height: Height(40),
            history_min_height: Height(11),
        };
        let bytes = watch.encode(&status).unwrap();
        assert_eq!(bytes, XianCodec.encode(&status).unwrap());
        let decoded: Status<XianContext> = watch.decode(bytes).unwrap();
        assert_eq!(decoded, status);
        let offers = watch.offers();
        assert_eq!(offers.missing(true, Instant::now()), Some(Some(40)));
    }
}

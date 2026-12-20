//! Evidence remains valid until *both* ages expire. Grow the duration at
//! most one nanosecond per elapsed nanosecond so pruned proofs stay expired.

pub(super) const DAY: i64 = 86_400_000_000_000;

#[derive(Clone, Copy, PartialEq, Eq, Debug)]
pub(super) struct Retention<T = i64> {
    pub blocks: i64,
    pub base: i64,
    pub bytes: i64,
    pub target: i64,
    pub start: T,
    pub height: i64,
    pub nanos: T,
    pub previous: Option<i64>,
}

impl<T: Ord> Retention<T> {
    pub fn covers(&self, height: i64, nanos: T) -> bool {
        height >= self.height && nanos >= self.start && nanos >= self.nanos
    }
}

impl Retention {
    pub fn limits(&self, height: i64, nanos: i64) -> Option<(i64, i64)> {
        if !self.covers(height, nanos) {
            return None;
        }
        let floor = self.previous.unwrap_or(self.height);
        let duration = self.base.saturating_add(nanos.saturating_sub(self.start));
        Some((self.blocks.max(height - floor), duration.min(self.target)))
    }

    pub fn advance(mut self, height: i64, nanos: i64, required: i64) -> Option<Self> {
        let (_, duration) = self.limits(height, nanos)?;
        if required > self.target {
            self.base = duration;
            self.target = required;
            self.start = nanos;
        }
        // Rotate once at the actual block time, even across a long idle gap.
        if nanos.saturating_sub(self.nanos) >= self.target {
            self.previous = Some(self.height);
            self.height = height;
            self.nanos = nanos;
        }
        Some(self)
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    fn initial() -> Retention {
        Retention {
            blocks: 10,
            base: DAY,
            bytes: 42,
            target: DAY,
            start: 5,
            height: 0,
            nanos: 5,
            previous: None,
        }
    }

    #[test]
    fn growth_precedes_rotation_and_preserves_cutoff() {
        let start = initial();
        assert_eq!(start.advance(1, 6, DAY), Some(start));
        let grown = start.advance(21, 5 + DAY, 3 * DAY).unwrap();
        assert_eq!(grown.height, 0);
        assert_eq!(grown.limits(22, 12 + DAY), Some((22, DAY + 7)));
        let rotated = grown.advance(23, 5 + 3 * DAY, DAY).unwrap();
        assert_eq!((rotated.previous, rotated.height), (Some(0), 23));
        assert_eq!(rotated.limits(23, 5 + 3 * DAY), Some((23, 3 * DAY)));
        let idle = rotated.advance(26, 5 + 10 * DAY, 0).unwrap();
        assert_eq!((idle.previous, idle.height), (Some(23), 26));
        assert_eq!(idle.limits(26, 5 + 10 * DAY), Some((10, 3 * DAY)));
    }

    #[test]
    fn rejects_backwards_checkpoint_and_avoids_overflow() {
        let start = initial();
        assert_eq!(start.limits(0, 4), None);
        assert_eq!(start.limits(0, 5), Some((10, DAY)));
        let late = start.advance(12, i64::MAX, 0).unwrap();
        assert_eq!(late.limits(11, i64::MAX), None);
        assert_eq!(late.limits(12, i64::MAX - 1), None);
        assert_eq!(late.limits(12, i64::MAX), Some((12, DAY)));
    }
}

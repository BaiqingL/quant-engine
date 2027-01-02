//! Equity scales the risk budget but cannot scale the physical order book.
//! Keep the fraction of visible capacity comparable to a larger reference desk.

use super::{solve_adaptive_l2_fill, walk_l2_vwap};

/// Each input side is strictly ordered by the parser. Retain only survivors
/// beyond the new fifth price, without reviving levels pruned by a BBO.
pub(super) fn extend_prefix(side: &mut Vec<(f64, f64)>, prior: &[(f64, f64)], ask: bool) {
    let edge = side[4].0;
    side.extend(
        prior
            .iter()
            .skip(5)
            .copied()
            .filter(|&(px, _)| if ask { px > edge } else { px < edge })
            .take(15),
    );
}

#[derive(Debug, Clone, Copy)]
pub(crate) struct DepthLimit {
    share: f64,
    pub original_qty: f64,
    pub allowed_qty: f64,
}

impl DepthLimit {
    pub fn new(equity: f64, reference: f64) -> Self {
        Self {
            share: if equity.is_finite() && reference.is_finite() && reference > 0.0 {
                (equity / reference).min(1.0)
            } else {
                0.0
            },
            original_qty: 0.0,
            allowed_qty: 0.0,
        }
    }

    pub fn reduced(&self) -> bool {
        self.allowed_qty < self.original_qty
    }

    pub fn share_pct(self) -> f64 {
        self.share * 100.0
    }

    pub(super) fn apply(
        &mut self,
        levels: &[(f64, f64)],
        mid: f64,
        decimals: u32,
        impact_bps: f64,
        original: (f64, f64),
    ) -> Option<(f64, f64)> {
        self.original_qty = original.0;
        self.allowed_qty = 0.0;
        if !self.share.is_finite() || self.share <= 0.0 {
            return None;
        }
        if self.share >= 1.0 {
            self.allowed_qty = original.0;
            return Some(original);
        }
        // Search only far enough to prove that the original order fits. The
        // half-lot padding avoids losing a whole lot to a USD round trip. It
        // never enters the order quantity. Round down only in integer lots.
        let scale = 10_f64.powi(decimals.min(8) as i32);
        let needed = ((original.0 * scale).round() / self.share).ceil();
        let target_usd = (needed + 0.5) / scale * mid;
        let (capacity, _) =
            solve_adaptive_l2_fill(levels, mid, target_usd, decimals, impact_bps, 0.0)?;
        let lots = (capacity * scale).round();
        if lots >= needed {
            self.allowed_qty = original.0;
            return Some(original);
        }
        let qty = ((lots * self.share).floor() / scale).min(original.0);
        self.allowed_qty = qty;
        let price = walk_l2_vwap(levels, qty)?;
        ((price / mid - 1.0).abs() * 10_000.0 <= impact_bps).then_some((qty, price))
    }
}

#[cfg(test)]
mod tests {
    use super::super::{HlBboQuote, HlBookSnapshot, HlPerpStore};
    use super::*;

    fn levels(t: f64, count: i32, offset: f64, size: f64) -> HlBookSnapshot {
        let side = |sign: f64| {
            (1..=count)
                .map(|i| (100. + sign * (f64::from(i) + offset) / 100., size))
                .collect()
        };
        HlBookSnapshot {
            coin: "SOL".into(),
            updated_at_epoch: t,
            bids: side(-1.),
            asks: side(1.),
            mid_px: 100.,
            spread_bps: 2. * (1. + offset),
            ..Default::default()
        }
    }

    #[test]
    fn prefix_replaces_both_sides_and_drops_all_crossed_levels() {
        let store = HlPerpStore::new();
        assert!(store.try_update_book(levels(100., 20, 0., 10.)));
        assert!(store.try_update_book(levels(101., 5, 2., 8.)));
        let book = store.entry_book("SOL", 101.).unwrap();
        for (i, side) in [&book.bids, &book.asks].into_iter().enumerate() {
            assert_eq!(side.len(), 18);
            assert!(side.windows(2).all(|w| if i == 0 {
                w[0].0 > w[1].0
            } else {
                w[0].0 < w[1].0
            }));
            assert!(side[..5].iter().all(|v| v.1 == 8.));
            assert!(side[5..].iter().all(|v| v.1 == 10.));
        }
        assert!(!store.try_update_book(levels(100.5, 20, 0., 5.)));
        assert!(store.try_update_book(levels(102., 5, 0., 5.)));
        assert_eq!(store.entry_book("SOL", 102.).unwrap().bids.len(), 18);
    }

    #[test]
    fn same_epoch_updates_the_ewma_once_and_retains_full_depth_in_either_order() {
        for sizes in [[5, 20], [20, 5]] {
            let store = HlPerpStore::new();
            assert!(store.try_update_book(levels(100., 20, 0., 10.)));
            for size in sizes {
                assert!(store.try_update_book(levels(101., size, 1., 10.)));
            }
            assert!((store.book_ewma.read().unwrap()["SOL"].0 - 2.4).abs() < 1e-12);
            assert_eq!(store.entry_book("SOL", 101.).unwrap().asks.len(), 20);
        }
    }

    #[test]
    fn prefix_and_bbo_never_extend_the_lifetime_of_old_tail_liquidity() {
        let store = HlPerpStore::new();
        let telemetry = |t| {
            store.build_dashboard_telemetry(t, 500., 500., &Default::default(), &Default::default())
        };
        assert!(store.try_update_book(levels(100., 20, 0., 10.)));
        assert!(store.try_update_book(levels(124., 5, 0., 9.)));
        assert_eq!(store.entry_book("SOL", 125.).unwrap().bids.len(), 20);
        assert_eq!(telemetry(125.).full_depth_count, 1);
        assert_eq!(store.entry_book("SOL", 125.1).unwrap().bids.len(), 1);
        assert!(store.update_bbo(HlBboQuote {
            coin: "SOL".into(),
            bid_px: 99.99,
            bid_sz: 8.,
            ask_px: 100.01,
            ask_sz: 8.,
            updated_at_epoch: 125.2,
        }));
        assert_eq!(store.books.read().unwrap()["SOL"].asks, [(100.01, 8.)]);
        assert!(store.try_update_book(levels(126., 5, 0., 9.)));
        let desk = telemetry(126.);
        assert_eq!((desk.full_depth_count, desk.recent_depth_count), (0, 1));
        assert_eq!(store.entry_book("SOL", 126.).unwrap().bids.len(), 5);
        assert!(store.try_update_book(levels(127., 20, 0., 3.)));
        store.withdraw_book("SOL", 128.);
        assert_eq!(telemetry(128.).recent_depth_count, 0);
        assert!(!store.try_update_book(levels(128., 5, 0., 1.)));
        assert!(store.try_update_book(levels(129., 5, 0., 1.)));
        assert_eq!(store.entry_book("SOL", 129.).unwrap().asks.len(), 5);
    }

    #[test]
    fn scale_book_capacity_once_on_both_sides_and_reprice_the_smaller_fill() {
        for dir in [-1., 1.] {
            let levels = [(100. + dir * 0.01, 2.), (100. + dir * 0.04, 4.)];
            let original = solve_adaptive_l2_fill(&levels, 100., 300., 2, 5., 250.).unwrap();
            let mut guard = DepthLimit::new(4_870.84, 50_000.);
            let result = guard.apply(&levels, 100., 2, 5., original).unwrap();
            assert_eq!(result.0, 0.58);
            assert!((result.1 - levels[0].0).abs() < 1e-10);
            assert_eq!(guard.original_qty, 3.);
            assert!(guard.reduced());
        }
    }

    #[test]
    fn a_deep_book_preserves_every_lot_and_never_increases_the_plan() {
        let levels = [(0.046204, 2_000_000.)];
        for equity in [100., 4_984.76, 5_000., 50_000., 70_000.] {
            let mut guard = DepthLimit::new(equity, 50_000.);
            let original = (1_597., 0.046204);
            assert_eq!(
                guard.apply(&levels, 0.0462035, 0, 7., original),
                Some(original)
            );
            assert!(!guard.reduced());
        }
    }

    #[test]
    fn out_of_band_depth_is_not_capacity_and_sub_lot_orders_are_skipped() {
        let levels = [(100.01, 1.), (101., 1000.)];
        let mut guard = DepthLimit::new(4_984.76, 50_000.);
        assert_eq!(guard.apply(&levels, 100., 0, 5., (1., 100.01)), None);
        assert!(guard.reduced());
        assert_eq!(guard.allowed_qty, 0.);
    }

    #[test]
    fn reference_book_bounds_over_prices_lot_steps_and_equity() {
        for mid in [0.0037525, 0.046201, 2.69465, 1004.25] {
            for decimals in [0, 2, 5] {
                for direction in [-1., 1.] {
                    let levels: Vec<_> = (1..=20)
                        .map(|i| (mid * (1. + direction * f64::from(i) / 10_000.), 2000. / mid))
                        .collect();
                    for cap in [5., 7.] {
                        let (capacity, _) =
                            solve_adaptive_l2_fill(&levels, mid, 1e6, decimals, cap, 0.).unwrap();
                        let Some(plan) =
                            solve_adaptive_l2_fill(&levels, mid, 3600., decimals, cap, 0.)
                        else {
                            continue;
                        };
                        for equity in [100., 501., 4_984.76, 20_000., 60_000.] {
                            let mut guard = DepthLimit::new(equity, 50_000.);
                            let actual = guard.apply(&levels, mid, decimals, cap, plan);
                            let scale = 10_f64.powi(decimals as i32);
                            let expected =
                                ((capacity * scale).round() * guard.share).floor() / scale;
                            assert_eq!(actual.map_or(0., |v| v.0), expected.min(plan.0));
                        }
                    }
                }
            }
        }
    }
}

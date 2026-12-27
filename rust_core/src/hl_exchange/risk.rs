//! Restart-safe entry interlocks for the daemon. Risk reduction remains
//! available while entries are blocked. No signing material is persisted.

use super::{HlClearinghouseSnapshot, HlLiveExecutor};
use crate::io_uring_writer::write_path_atomic;
use serde::{Deserialize, Serialize};
use std::path::Path;
use std::sync::atomic::Ordering;

#[derive(Serialize, Deserialize)]
struct Guard {
    version: u8,
    entry_hold: Option<String>,
    account: Option<String>,
    day_anchor: Option<(i64, f64)>,
    halt: Option<String>,
}

/// One observation drives the order preflight, the emergency latch and the
/// operator display. Keep the unrounded trigger independent of display cents.
#[derive(Clone, Copy)]
pub(super) struct DailyLoss {
    pub reference: f64,
    pub trigger: f64,
    pub percent: f64,
    pub breached: bool,
}

impl HlLiveExecutor {
    pub(super) fn daily_loss(&self, reference: f64, value: f64) -> DailyLoss {
        let limit = self.max_daily_loss_pct;
        let trigger = reference.mul_add(-limit / 100.0, reference);
        // Decimal balances are decoded separately. At the boundary, the
        // balance can be one representable float above the calculated trigger
        // (101.10 -> 99.078). This tolerance is far below one micro-USDC at
        // the supported desk sizes. Do not compare rounded percentages.
        let breached = value <= trigger.next_up();
        let percent = ((reference - value) / reference * 100.0).max(0.0);
        DailyLoss {
            reference,
            trigger,
            percent: if breached {
                percent.max(limit)
            } else {
                percent
            },
            breached,
        }
    }

    /// Never initialize or advance the reference from a readiness read.
    pub(super) fn observed_daily_loss(&self, snap: &HlClearinghouseSnapshot) -> Option<DailyLoss> {
        let (day, start) = (*self.day_anchor.lock().ok()?)?;
        let value = snap.account_value_usd;
        if !snap.observed_at_epoch.is_finite()
            || day != (snap.observed_at_epoch.floor() as i64).div_euclid(86_400)
            || !start.is_finite()
            || start <= 0.0
            || !value.is_finite()
            || value <= 0.0
        {
            return None;
        }
        Some(self.daily_loss(start, value))
    }

    // Identify the trading account, not the replaceable agent. A ledger and its
    // day anchor cannot be transferred silently to another account or network.
    pub(super) fn account_tag(&self) -> Option<String> {
        let user = self
            .vault_address_hex
            .as_ref()
            .or(self.account_address.as_ref())?;
        // Keep existing Standard guards compatible. A Unified USDC anchor
        // cannot be applied to the separate perps balance or vice versa.
        let scope = if self.unified { "unified:" } else { "" };
        Some(hex::encode(super::keccak256(
            format!("{scope}{}:{user}", self.is_mainnet).as_bytes(),
        )))
    }

    /// Returns whether a guard was restored. Never pair an existing guard
    /// with a fresh portfolio if the durable ledger has gone missing.
    pub(crate) fn restore_guard(&mut self, ledger: &Path) -> Result<bool, String> {
        let mut filename = ledger.as_os_str().to_owned();
        filename.push(".live-risk");
        let path = std::path::PathBuf::from(filename);
        self.guard_path = Some(path.clone());
        let Some(raw) = crate::util::read_snapshot(&path)? else {
            return Ok(false);
        };
        let guard: Guard = serde_json::from_str(&raw)
            .map_err(|e| format!("invalid execution guard at {}: {e}", path.display()))?;
        if guard.version != 1 {
            return Err("unsupported execution guard version".into());
        }
        *self
            .entry_hold
            .get_mut()
            .map_err(|_| "entry hold lock poisoned")? = guard.entry_hold;
        if self.is_live_active() && guard.account.is_some() && guard.account != self.account_tag() {
            return Err("execution guard belongs to another trading account or network".into());
        }
        if let Some((day, value)) = guard.day_anchor {
            if day < 0 || !value.is_finite() || value <= 0.0 || guard.account.is_none() {
                return Err("invalid daily-loss anchor".into());
            }
            *self
                .day_anchor
                .get_mut()
                .map_err(|_| "anchor lock poisoned")? = Some((day, value));
        }
        self.guard_account = guard.account;
        if let Some(reason) = guard.halt {
            *self
                .kill_switch_reason
                .get_mut()
                .map_err(|_| "halt lock poisoned")? = Some(reason);
            self.kill_switch_active.store(true, Ordering::Release);
        }
        Ok(true)
    }

    fn persist_guard(&self) -> Result<(), String> {
        let Some(path) = &self.guard_path else {
            return Ok(());
        };
        let _update = self.guard_io.lock().map_err(|_| "guard lock poisoned")?;
        let day_anchor = *self.day_anchor.lock().map_err(|_| "anchor lock poisoned")?;
        let halt = self
            .kill_switch_reason
            .read()
            .map_err(|_| "halt lock poisoned")?
            .clone();
        let account = self
            .guard_account
            .clone()
            .or_else(|| day_anchor.and_then(|_| self.account_tag()));
        let entry_hold = self
            .entry_hold
            .read()
            .map_err(|_| "entry hold lock poisoned")?
            .clone();
        let raw = serde_json::to_vec(&Guard {
            version: 1,
            account,
            day_anchor,
            halt,
            entry_hold,
        })
        .map_err(|e| e.to_string())?;
        write_path_atomic(path, &raw)
            .map(|_| ())
            .map_err(|e| format!("cannot persist execution guard ({e})"))
    }

    /// Stop increasing exposure without issuing account-wide orders. Called
    /// when an exchange result needs operator reconciliation.
    pub(crate) fn hold_entries(&self, reason: &str) {
        if let Ok(mut current) = self.entry_hold.write() {
            *current = Some(reason.to_owned());
        }
        if let Err(error) = self.persist_guard() {
            eprintln!("[HlLiveExecutor] {error}. Entry hold is process-local. Do not restart.");
        }
    }

    pub(super) fn latch_halt(&self, reason: &str) -> bool {
        self.kill_switch_active.store(true, Ordering::Release);
        if let Ok(mut current) = self.kill_switch_reason.write() {
            *current = Some(reason.to_owned());
        }
        if let Err(error) = self.persist_guard() {
            eprintln!("[HlLiveExecutor] {error}. Halt is process-local. Do not restart.");
            return false;
        }
        self.guard_path.is_some()
    }

    pub(super) fn check_daily_loss(&self, now_epoch: f64, value: f64) {
        if !now_epoch.is_finite() || now_epoch < 0.0 || !value.is_finite() {
            return;
        }
        let day = (now_epoch.floor() as i64).div_euclid(86_400);
        let (start, changed) = {
            let mut anchor = self.day_anchor.lock().expect("anchor lock poisoned");
            match *anchor {
                Some((d, _)) if d > day => return,
                Some((d, start)) if d == day => (start, false),
                _ if value > 0.0 => {
                    *anchor = Some((day, value));
                    (value, true)
                }
                _ => return,
            }
        };
        if changed && self.persist_guard().is_err() {
            self.hold_entries(
                "Cannot persist the daily-loss anchor. Check storage before restarting.",
            );
        }
        let loss = self.daily_loss(start, value);
        if loss.breached && !self.kill_switch_active() {
            let reason = format!(
                "Daily loss circuit breaker tripped ({:.2}% >= {:.2}% limit; dayStart=${start:.2}, cur=${value:.2})",
                loss.percent, self.max_daily_loss_pct
            );
            // Flattening refreshes the account. No anchor or snapshot lock is held here.
            let _ = self.activate_kill_switch(&reason);
        }
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_exact_decimal_limit_trips_but_one_micro_usdc_above_does_not() {
        for (start, pct, threshold) in [
            (1842.0, 2.0, 1805.16),
            (101.10, 2.0, 99.078),
            (2532.46, 0.25, 2526.12885),
            (5000.0, 20.0, 4000.0),
        ] {
            let mut exec = HlLiveExecutor::paper_for_test();
            exec.max_daily_loss_pct = pct;
            exec.check_daily_loss(1.0, start);
            exec.check_daily_loss(2.0, threshold + 0.000001);
            assert!(!exec.kill_switch_active());
            exec.check_daily_loss(3.0, threshold);
            assert!(exec.kill_switch_active());
            assert!(exec.daily_loss(start, threshold).percent >= pct);
        }
    }

    #[test]
    fn day_anchor_and_halt_survive_restart_and_damaged_guard_is_rejected() {
        let dir = std::env::temp_dir().join(format!("hl-guard-{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let ledger = dir.join("portfolio.json");
        let create = || {
            let mut exec = HlLiveExecutor::paper_for_test();
            exec.account_address = Some("offline-fixture".into());
            exec
        };
        let mut before = create();
        before.restore_guard(&ledger).unwrap();
        before.check_daily_loss(86_400.0, 500.0);
        let mut restarted = create();
        restarted.restore_guard(&ledger).unwrap();
        restarted.check_daily_loss(90_000.0, 490.0);
        assert!(restarted.kill_switch_active());
        let mut next = create();
        next.restore_guard(&ledger).unwrap();
        assert!(next.kill_switch_active());
        assert!(next
            .build_telemetry()
            .kill_switch_reason
            .unwrap()
            .contains("2.00%"));
        std::fs::write(next.guard_path.unwrap(), "{").unwrap();
        assert!(create().restore_guard(&ledger).is_err());
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn a_zero_account_after_a_positive_anchor_trips_the_breaker() {
        let exec = HlLiveExecutor::paper_for_test();
        exec.check_daily_loss(1.0, 0.0);
        assert!(!exec.kill_switch_active());
        exec.check_daily_loss(2.0, 500.0);
        exec.check_daily_loss(3.0, 0.0);
        assert!(exec.kill_switch_active());
    }
}

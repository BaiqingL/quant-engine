//! Shared numeric, clock, and environment utilities.

use serde_json::Value;
use std::collections::HashMap;
use std::path::Path;
use std::time::{SystemTime, UNIX_EPOCH};

/// Only a genuinely missing file permits a fresh ledger. An unreadable file or
/// a dangling symlink must never be replaced with default capital or history.
pub(crate) fn read_snapshot(path: &Path) -> Result<Option<String>, String> {
    match std::fs::read_to_string(path) {
        Ok(raw) => Ok(Some(raw)),
        Err(err)
            if err.kind() == std::io::ErrorKind::NotFound
                && std::fs::symlink_metadata(path)
                    .is_err_and(|e| e.kind() == std::io::ErrorKind::NotFound) =>
        {
            Ok(None)
        }
        Err(err) => Err(format!("cannot read {}: {err}", path.display())),
    }
}

#[inline]
pub fn now_epoch_seconds() -> f64 {
    SystemTime::now()
        .duration_since(UNIX_EPOCH)
        .map(|d| d.as_secs_f64())
        .unwrap_or(0.0)
}

pub fn format_utc_iso(epoch_secs: f64) -> String {
    let clamped = if epoch_secs.is_finite() {
        epoch_secs.clamp(0.0, 253_402_300_799.0)
    } else {
        0.0
    };
    let secs = (clamped as u64) as i64;
    let days = secs.div_euclid(86_400);
    let rem = secs.rem_euclid(86_400);
    let hour = rem / 3600;
    let min = (rem % 3600) / 60;
    let sec = rem % 60;

    // Howard Hinnant civil_from_days algorithm
    let z = days + 719_468;
    let era = if z >= 0 { z } else { z - 146_096 } / 146_097;
    let doe = (z - era * 146_097) as u64;
    let yoe = (doe - doe / 1460 + doe / 36524 - doe / 146_096) / 365;
    let y = (yoe as i64) + era * 400;
    let doy = doe - (365 * yoe + yoe / 4 - yoe / 100);
    let mp = (5 * doy + 2) / 153;
    let d = doy - (153 * mp + 2) / 5 + 1;
    let m = if mp < 10 { mp + 3 } else { mp - 9 };
    let year = if m <= 2 { y + 1 } else { y };
    format!("{year:04}-{m:02}-{d:02}T{hour:02}:{min:02}:{sec:02}Z")
}

/// Parse an ISO-8601 UTC timestamp (`YYYY-MM-DDTHH:MM:SS[.fff]Z`) into Unix epoch seconds.
pub fn parse_utc_iso(ts: &str) -> Option<f64> {
    let text = ts.trim();
    let s = text.strip_suffix(['Z', 'z']).unwrap_or(text);
    let (date_part, time_part) = s.split_once('T').or_else(|| s.split_once(' '))?;
    let mut d_it = date_part.split('-');
    let year: i64 = d_it.next()?.parse().ok()?;
    let month: i64 = d_it.next()?.parse().ok()?;
    let day: i64 = d_it.next()?.parse().ok()?;
    let leap = year % 4 == 0 && (year % 100 != 0 || year % 400 == 0);
    let last_day = match month {
        2 if leap => 29,
        2 => 28,
        4 | 6 | 9 | 11 => 30,
        1 | 3 | 5 | 7 | 8 | 10 | 12 => 31,
        _ => return None,
    };
    if d_it.next().is_some() || !(1970..=9999).contains(&year) || !(1..=last_day).contains(&day) {
        return None;
    }
    let mut t_it = time_part.split(':');
    let hour: i64 = t_it.next()?.parse().ok()?;
    let min: i64 = t_it.next()?.parse().ok()?;
    let seconds = t_it.next()?;
    if !seconds.bytes().all(|b| b.is_ascii_digit() || b == b'.') {
        return None;
    }
    let sec_f: f64 = seconds.parse().ok()?;
    if t_it.next().is_some()
        || !(0..=23).contains(&hour)
        || !(0..=59).contains(&min)
        || !sec_f.is_finite()
        || !(0.0..61.0).contains(&sec_f)
    {
        return None;
    }
    // Howard Hinnant days_from_civil
    let y = year - i64::from(month <= 2);
    let era = if y >= 0 { y } else { y - 399 } / 400;
    let yoe = (y - era * 400) as u64;
    let m_adj = (if month > 2 { month - 3 } else { month + 9 }) as u64;
    let doy = (153 * m_adj + 2) / 5 + (day as u64) - 1;
    let doe = yoe * 365 + yoe / 4 - yoe / 100 + doy;
    let days = era * 146_097 + (doe as i64) - 719_468;
    Some((days as f64) * 86_400.0 + (hour as f64) * 3_600.0 + (min as f64) * 60.0 + sec_f)
}

pub(crate) fn load_dotenv_map() -> HashMap<String, String> {
    let mut out = HashMap::new();
    for path in ["/opt/defi-copy-trader/.env", ".env"] {
        if let Ok(content) = std::fs::read_to_string(path) {
            for raw_line in content.lines() {
                let line = raw_line.trim();
                if line.is_empty() || line.starts_with('#') {
                    continue;
                }
                if let Some((k, v)) = line.split_once('=') {
                    let clean_v = v.trim().trim_matches('"').trim_matches('\'').to_string();
                    out.insert(k.trim().to_string(), clean_v);
                }
            }
        }
    }
    out
}

#[inline]
fn round_scaled(x: f64, factor: f64) -> f64 {
    let scaled = x * factor;
    if scaled.is_finite() {
        scaled.round() / factor
    } else {
        // A finite value this large already has spacing much wider than the
        // requested decimal precision. Preserve it, and leave NaN/Inf invalid
        // inputs intact for the financial-state guards to reject.
        x
    }
}

#[inline]
pub(crate) fn round1(x: f64) -> f64 {
    round_scaled(x, 10.0)
}

#[inline]
pub(crate) fn round2(x: f64) -> f64 {
    round_scaled(x, 100.0)
}

#[inline]
pub(crate) fn round4(x: f64) -> f64 {
    round_scaled(x, 10_000.0)
}

pub(crate) fn parse_f64(v: Option<&Value>) -> f64 {
    match v {
        Some(Value::Number(n)) => n.as_f64().filter(|x| x.is_finite()).unwrap_or(0.0),
        Some(Value::String(s)) => s
            .parse::<f64>()
            .ok()
            .filter(|x| x.is_finite())
            .unwrap_or(0.0),
        _ => 0.0,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn utc_parser_rejects_impossible_dates_instead_of_moving_trades_to_another_day() {
        for bad in [
            "2026-02-29T00:00:00Z",
            "2100-02-29T12:34:56Z",
            "2026-04-31T00:00:00Z",
            "2026-12-09T00:00:00:00Z",
            "2026-12-09T00:00:00ZZ",
            "2026-12-09-12T00:00:00Z",
        ] {
            assert!(parse_utc_iso(bad).is_none());
        }
        for ts in [
            "1970-01-01T00:00:00Z",
            "2000-02-29T12:34:56Z",
            "2024-02-29T23:59:59Z",
        ] {
            assert_eq!(format_utc_iso(parse_utc_iso(ts).unwrap()), ts);
        }
        assert_eq!(parse_utc_iso("1970-01-01T00:00:00.25Z"), Some(0.25));
    }

    #[test]
    fn decimal_rounding_preserves_large_finite_values_and_invalid_inputs() {
        for round in [round1 as fn(f64) -> f64, round2, round4] {
            for value in [f64::MAX, -f64::MAX, 1e307, -1e307] {
                assert_eq!(round(value), value);
            }
            assert!(round(f64::NAN).is_nan());
            assert_eq!(round(f64::INFINITY), f64::INFINITY);
            assert_eq!(round(f64::NEG_INFINITY), f64::NEG_INFINITY);
        }
        assert_eq!(round1(1.25), 1.3);
        assert_eq!(round1(-1.25), -1.3);
        assert_eq!(round2(0.125), 0.13);
        assert_eq!(round2(-0.125), -0.13);
        assert_eq!(round4(0.03125), 0.0313);
        assert_eq!(round4(-0.03125), -0.0313);
    }
}

//! Validated account decoding. Status 0 is success; -2 is an unsupported transfer fee.
use crate::types::{SolanaPool, SolanaPrice, SolanaToken};

pub fn decode_pool(raw: &[u8], kind: i32) -> SolanaPool {
    let mut out = SolanaPool::default();
    let (length, disc, offsets) = match kind {
        1 => (
            211,
            [241, 154, 109, 4, 17, 177, 109, 188],
            [43, 75, 139, 171],
        ),
        2 => (
            637,
            [247, 237, 227, 245, 215, 195, 222, 70],
            [168, 200, 72, 104],
        ),
        3 => (
            653,
            [63, 149, 209, 12, 225, 128, 99, 9],
            [101, 181, 133, 213],
        ),
        _ => return out,
    };
    if raw.len() < length || raw[..8] != disc {
        return out;
    }
    for (i, offset) in offsets.iter().enumerate() {
        out.keys[i].copy_from_slice(&raw[*offset..*offset + 32]);
        if out.keys[i] == [0; 32] || out.keys[..i].contains(&out.keys[i]) {
            return SolanaPool::default();
        }
    }
    out.status = 0;
    out
}

fn extensions(raw: &[u8], token2022: bool, base: usize, typ: u8) -> i32 {
    if raw.len() == base {
        return 0;
    }
    if !token2022
        || raw.len() < 166
        || raw.len() == 355
        || raw[165] != typ
        || raw[base..165].iter().any(|b| *b != 0)
    {
        return -1;
    }
    let mut offset = 166;
    let mut seen = Vec::new();
    while offset < raw.len() {
        let tail = &raw[offset..];
        if tail.iter().all(|b| *b == 0) {
            return 0;
        }
        if tail.len() < 4 {
            return -1;
        }
        let kind = u16::from_le_bytes([tail[0], tail[1]]);
        let len = u16::from_le_bytes([tail[2], tail[3]]) as usize;
        if kind == 0 || seen.contains(&kind) || len > tail.len() - 4 {
            return -1;
        }
        if kind == 1 {
            return -2;
        }
        seen.push(kind);
        offset += 4 + len;
    }
    0
}

pub fn token(raw: &[u8], owner: i32, vault: bool) -> SolanaToken {
    let mut out = SolanaToken::default();
    let (base, state, typ) = if vault { (165, 108, 2) } else { (82, 45, 1) };
    if !(owner == 1 || owner == 2) || raw.len() < base || raw[state] != 1 {
        return out;
    }
    out.status = extensions(raw, owner == 2, base, typ);
    if out.status != 0 {
        return out;
    }
    if vault {
        out.amount = u64_at(raw, 64);
        out.mint.copy_from_slice(&raw[..32]);
    } else {
        out.decimals = raw[44] as i32;
    }
    out
}
fn u64_at(raw: &[u8], offset: usize) -> u64 {
    u64::from_le_bytes(raw[offset..offset + 8].try_into().unwrap())
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct PumpReserveAdjustment {
    pub virtual_quote: i128,
    pub fees_owed: u64,
    pub boost: i128,
}

/// Pump's pinned public IDL (8cda1fa30ea658b20909d8aedf002047119388d2)
/// appends signed virtual reserves at 245 and fee counters at 271/279.
/// https://github.com/pump-fun/pump-public-docs/blob/main/docs/VIRTUAL_QUOTE_RESERVES_FEE_ADJUSTMENT.md
/// Missing trailing fields on legacy pools are zero; partial fields are invalid.
pub fn pump_reserve_adjustment(raw: &[u8]) -> Option<PumpReserveAdjustment> {
    if decode_pool(raw, 1).status != 0 {
        return None;
    }
    for (start, end) in [(211, 243), (245, 261), (261, 269), (271, 279), (279, 287)] {
        if raw.len() > start && raw.len() < end {
            return None;
        }
    }
    let virtual_quote = if raw.len() >= 261 {
        i128::from_le_bytes(raw[245..261].try_into().ok()?)
    } else {
        0
    };
    let protocol_fees = if raw.len() >= 279 {
        u64_at(raw, 271)
    } else {
        0
    };
    let creator_fees = if raw.len() >= 287 {
        u64_at(raw, 279)
    } else {
        0
    };
    let fees_owed = protocol_fees.checked_add(creator_fees)?;
    Some(PumpReserveAdjustment {
        virtual_quote,
        fees_owed,
        boost: virtual_quote.checked_add(i128::from(fees_owed))?,
    })
}

/// Conservative per-leg fee rate for Raydium CP-Swap's paper fill model.
/// Protocol/fund rates split the trade fee; they are not additional trader costs.
/// When the creator fee is on output, summing rates slightly overstates the
/// exact multiplicative haircut. Integer rounding and fee/impact interaction
/// remain approximations of the paper execution model.
/// Source: raydium-cp-swap b3187ae53a1b95a201f855a59024a12ca8f5b51a,
/// programs/cp-swap/src/{states/config,curve/calculator,curve/fees}.rs.
pub fn cpmm_trade_fee_bps(pool: &[u8], config: &[u8]) -> Option<f64> {
    const AMM_CONFIG_DISCRIMINATOR: [u8; 8] = [218, 244, 33, 104, 203, 203, 43, 111];
    if decode_pool(pool, 2).status != 0
        || config.len() < 236
        || config[..8] != AMM_CONFIG_DISCRIMINATOR
        || config[9] > 1
        || pool[389] > 2
        || pool[390] > 1
    {
        return None;
    }
    let protocol_share = u64_at(config, 20);
    let fund_share = u64_at(config, 28);
    if protocol_share.checked_add(fund_share)? > 1_000_000 {
        return None;
    }
    let trade_fee = u64_at(config, 12);
    let creator_fee = if pool[390] == 1 {
        u64_at(config, 108)
    } else {
        0
    };
    let total = trade_fee.checked_add(creator_fee)?;
    (total < 1_000_000).then_some(total as f64 / 100.0)
}

pub fn price(
    raw: &[u8],
    kind: i32,
    mut reserves: [u64; 2],
    decimals: [i32; 2],
    token_index: i32,
    quote_usd: f64,
    now: f64,
) -> SolanaPrice {
    let mut out = SolanaPrice::default();
    if decode_pool(raw, kind).status != 0
        || !(0..=1).contains(&token_index)
        || decimals.iter().any(|d| !(0..=255).contains(d))
        || !quote_usd.is_finite()
        || quote_usd <= 0.0
        || !now.is_finite()
    {
        return out;
    }
    if kind == 2 {
        if raw[329] & 4 != 0 || u64_at(raw, 373) as f64 > now {
            return out;
        }
        for (j, reserve) in reserves.iter_mut().enumerate() {
            for offset in [341, 357, 397] {
                match reserve.checked_sub(u64_at(raw, offset + j * 8)) {
                    Some(n) => *reserve = n,
                    None => return out,
                }
            }
        }
    }
    let mut spendable_reserves = reserves;
    if kind == 1 {
        let Some(adjustment) = pump_reserve_adjustment(raw) else {
            return out;
        };
        let Some(spendable_quote) = reserves[1].checked_sub(adjustment.fees_owed) else {
            return out;
        };
        let Some(effective_quote) = i128::from(reserves[1])
            .checked_add(adjustment.virtual_quote)
            .and_then(|value| u64::try_from(value).ok())
        else {
            return out;
        };
        reserves[1] = effective_quote;
        spendable_reserves[1] = spendable_quote;
    }
    if reserves.contains(&0) {
        return out;
    }
    let amounts = [
        reserves[0] as f64 / 10f64.powi(decimals[0]),
        reserves[1] as f64 / 10f64.powi(decimals[1]),
    ];
    let ti = token_index as usize;
    out.token_amount = amounts[ti];
    out.quote_amount = amounts[1 - ti];
    if kind == 3 {
        let sqrt =
            u128::from_le_bytes(raw[65..81].try_into().unwrap()) as f64 / 18446744073709551616.0;
        let ratio = sqrt * sqrt * 10f64.powi(decimals[0] - decimals[1]);
        out.price = (if ti == 0 { ratio } else { 1.0 / ratio }) * quote_usd;
        // CLMM TVL must never be represented as executable constant-product depth.
        out.liquidity = 0.0;
    } else {
        out.price = out.quote_amount * quote_usd / out.token_amount;
        // Virtual reserves affect price but are not withdrawable cash. Boosted
        // pools are marked execution-unsupported by the oracle until its model
        // carries both effective curve reserves and an available-output bound.
        let spendable_quote = spendable_reserves[1 - ti] as f64 / 10f64.powi(decimals[1 - ti]);
        out.liquidity = 2.0 * spendable_quote * quote_usd;
    }
    if out.price.is_finite() && out.price > 0.0 && out.liquidity.is_finite() {
        out.status = 0;
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;
    fn pool(kind: i32) -> Vec<u8> {
        let (len, disc, offsets) = match kind {
            1 => (
                301,
                [241, 154, 109, 4, 17, 177, 109, 188],
                [43, 75, 139, 171],
            ),
            2 => (
                637,
                [247, 237, 227, 245, 215, 195, 222, 70],
                [168, 200, 72, 104],
            ),
            _ => (
                653,
                [63, 149, 209, 12, 225, 128, 99, 9],
                [101, 181, 133, 213],
            ),
        };
        let mut r = vec![0; len];
        r[..8].copy_from_slice(&disc);
        for (i, o) in offsets.iter().enumerate() {
            r[*o..*o + 32].fill(i as u8 + 1);
        }
        r
    }
    #[test]
    fn layouts_and_truncations() {
        for kind in 1..=3 {
            let mut r = pool(kind);
            assert_eq!(decode_pool(&r, kind).status, 0);
            for n in 0..if kind == 1 { 211 } else { r.len() } {
                assert_ne!(decode_pool(&r[..n], kind).status, 0);
            }
            r[0] ^= 1;
            assert_ne!(decode_pool(&r, kind).status, 0);
        }
    }
    #[test]
    fn pump_signed_virtual_reserves_and_fee_sweeps_preserve_price() {
        let mut raw = pool(1);
        raw[245..261].copy_from_slice(&(-30i128).to_le_bytes());
        raw[271..279].copy_from_slice(&10u64.to_le_bytes());
        raw[279..287].copy_from_slice(&20u64.to_le_bytes());
        let before = price(&raw, 1, [100, 230], [0, 0], 0, 1.0, 100.0);
        assert_eq!(before.status, 0);
        assert_eq!(before.price, 2.0);
        assert_eq!(before.quote_amount, 200.0);
        assert_eq!(before.liquidity, 400.0);
        assert_eq!(pump_reserve_adjustment(&raw).unwrap().boost, 0);
        // Sweeping fees lowers the vault and increases signed virtual reserves.
        raw[245..261].fill(0);
        raw[271..287].fill(0);
        let after = price(&raw, 1, [100, 200], [0, 0], 0, 1.0, 100.0);
        assert_eq!(after.price, before.price);
        assert_eq!(after.quote_amount, before.quote_amount);
        assert_eq!(after.liquidity, before.liquidity);
        // A boost changes the curve price but cannot add spendable quote depth.
        raw[245..261].copy_from_slice(&50i128.to_le_bytes());
        let boosted = price(&raw, 1, [100, 200], [0, 0], 0, 1.0, 100.0);
        assert_eq!(boosted.price, 2.5);
        assert_eq!(boosted.liquidity, 400.0);
        // Positive boost can be hidden by a negative virtual field and unpaid fees.
        raw[245..261].copy_from_slice(&(-10i128).to_le_bytes());
        raw[271..279].copy_from_slice(&30u64.to_le_bytes());
        assert_eq!(pump_reserve_adjustment(&raw).unwrap().boost, 20);
    }

    #[test]
    fn pump_legacy_fields_and_malformed_adjustments_fail_safely() {
        let mut raw = pool(1);
        for len in [211, 243, 244, 245, 261, 269, 270, 271, 279, 287, 301] {
            assert_eq!(
                pump_reserve_adjustment(&raw[..len]).unwrap().virtual_quote,
                0
            );
            assert_eq!(
                price(&raw[..len], 1, [100, 200], [0, 0], 0, 1.0, 100.0).price,
                2.0
            );
        }
        for len in [212, 242, 246, 260, 262, 268, 272, 278, 280, 286] {
            assert!(pump_reserve_adjustment(&raw[..len]).is_none());
        }
        for adjustment in [-201, -200, i128::MAX] {
            raw[245..261].copy_from_slice(&adjustment.to_le_bytes());
            assert_ne!(price(&raw, 1, [100, 200], [0, 0], 0, 1.0, 100.0).status, 0);
        }
        raw[245..261].fill(0);
        raw[271..279].copy_from_slice(&201u64.to_le_bytes());
        assert_ne!(price(&raw, 1, [100, 200], [0, 0], 0, 1.0, 100.0).status, 0);
        raw[271..279].copy_from_slice(&u64::MAX.to_le_bytes());
        raw[279..287].copy_from_slice(&1u64.to_le_bytes());
        assert!(pump_reserve_adjustment(&raw).is_none());
    }

    #[test]
    fn live_pump_accounts_match_pinned_idl_offsets_and_adjusted_price() {
        use base64::Engine;
        // Public getMultipleAccounts snapshot, processed slot 467179372,
        // 2026-11-09. Layout cross-checked against official Pump IDL commit
        // 8cda1fa30ea658b20909d8aedf002047119388d2, not inferred from prices.
        let rows: serde_json::Value = serde_json::from_str(include_str!(
            "../tests/fixtures/pump_coherent_slot_467179372.json"
        ))
        .unwrap();
        for row in rows.as_array().unwrap() {
            let decode = |key: &str| {
                base64::engine::general_purpose::STANDARD
                    .decode(row[key].as_str().unwrap())
                    .unwrap()
            };
            let raw = decode("pool_base64");
            let base = token(&decode("base_vault_base64"), 2, true);
            let quote = token(&decode("quote_vault_base64"), 1, true);
            let adjustment = pump_reserve_adjustment(&raw).unwrap();
            assert_eq!(base.status, 0);
            assert_eq!(quote.status, 0);
            assert_eq!(
                adjustment.virtual_quote,
                i128::from(row["virtual_quote"].as_i64().unwrap())
            );
            assert_eq!(adjustment.boost, i128::from(row["boost"].as_i64().unwrap()));
            assert_eq!(quote.amount, row["raw_quote"].as_u64().unwrap());
            // Unit scaling is intentionally neutral: check the reserve ratio directly.
            let result = price(&raw, 1, [base.amount, quote.amount], [0, 0], 0, 1.0, 100.0);
            let expected = row["effective_quote"].as_u64().unwrap() as f64 / base.amount as f64;
            assert_eq!(result.status, 0);
            assert!((result.price / expected - 1.0).abs() < 1e-12);
            assert_eq!(
                result.liquidity,
                2.0 * row["spendable_quote"].as_u64().unwrap() as f64
            );
        }
    }

    #[test]
    fn cpmm_live_fee_config_uses_creator_fee_but_not_protocol_shares() {
        use base64::Engine;
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../tests/fixtures/raydium_float_fee_snapshot.json"
        ))
        .unwrap();
        let decode = |name: &str| {
            base64::engine::general_purpose::STANDARD
                .decode(fixture["accounts"][name]["raw_base64"].as_str().unwrap())
                .unwrap()
        };
        let mut raw = decode("pool");
        let mut config = decode("config");
        assert_eq!(cpmm_trade_fee_bps(&raw, &config), Some(150.0));
        assert_eq!(u64_at(&config, 12), 50);
        assert_eq!(u64_at(&config, 108), 14950);
        assert_eq!(u64_at(&config, 20), 120000);
        assert_eq!(u64_at(&config, 28), 40000);
        for fee_on in [0, 1, 2] {
            raw[389] = fee_on;
            assert_eq!(cpmm_trade_fee_bps(&raw, &config), Some(150.0));
        }
        raw[390] = 0;
        assert_eq!(cpmm_trade_fee_bps(&raw, &config), Some(0.5));
        raw[390] = 1;
        raw[389] = 3;
        assert_eq!(cpmm_trade_fee_bps(&raw, &config), None);
        raw[389] = 1;
        for len in [0, 8, 108, 235] {
            assert_eq!(cpmm_trade_fee_bps(&raw, &config[..len]), None);
        }
        config[0] ^= 1;
        assert_eq!(cpmm_trade_fee_bps(&raw, &config), None);
        config[0] ^= 1;
        config[12..20].copy_from_slice(&985050u64.to_le_bytes());
        assert_eq!(cpmm_trade_fee_bps(&raw, &config), None);
    }

    #[test]
    fn cpmm_fees_status_and_open_time() {
        let mut r = pool(2);
        for offset in [341, 349, 357, 365, 397, 405] {
            r[offset..offset + 8].copy_from_slice(&10u64.to_le_bytes());
        }
        let p = price(&r, 2, [130, 230], [0, 0], 0, 1.0, 100.0);
        assert_eq!(p.status, 0);
        assert_eq!(p.price, 2.0);
        assert_eq!(p.liquidity, 400.0);
        assert_ne!(price(&r, 2, [20, 230], [0, 0], 0, 1.0, 100.0).status, 0);
        r[329] = 4;
        assert_ne!(price(&r, 2, [130, 230], [0, 0], 0, 1.0, 100.0).status, 0);
        r[329] = 0;
        r[373..381].copy_from_slice(&101u64.to_le_bytes());
        assert_ne!(price(&r, 2, [130, 230], [0, 0], 0, 1.0, 100.0).status, 0);
    }
    #[test]
    fn whirlpool_q64_both_orientations() {
        let mut r = pool(3);
        r[65..81].copy_from_slice(&(2u128 << 64).to_le_bytes());
        let a = price(&r, 3, [100, 200], [9, 6], 0, 2.0, 100.0);
        let b = price(&r, 3, [100, 200], [9, 6], 1, 2.0, 100.0);
        assert_eq!(a.price, 8000.0);
        assert_eq!(b.price, 0.0005);
        assert_eq!(a.liquidity, 0.0);
    }
    #[test]
    fn tlv_framing() {
        let mut r = vec![0; 166];
        r[44] = 6;
        r[45] = 1;
        r[165] = 1;
        r.extend([18, 0, 1, 0, 42]);
        assert_eq!(token(&r, 2, false).status, 0);
        let mut bad = r.clone();
        bad.push(1);
        assert_ne!(token(&bad, 2, false).status, 0);
        bad = r.clone();
        bad.extend([0, 0, 0, 1]);
        assert_ne!(token(&bad, 2, false).status, 0);
        bad = r.clone();
        bad.extend([18, 0, 0, 0]);
        assert_ne!(token(&bad, 2, false).status, 0);
        r.extend([1, 0, 0, 0]);
        assert_eq!(token(&r, 2, false).status, -2);
    }
}

#[cfg(test)]
mod framing_regressions {
    use super::*;
    #[test]
    fn token_2022_account_types_padding_lengths_and_legacy_owners() {
        for vault in [false, true] {
            let base = if vault { 165 } else { 82 };
            let mut raw = vec![0; base];
            raw[if vault { 108 } else { 45 }] = 1;
            assert_eq!(token(&raw, 1, vault).status, 0);
            assert_eq!(token(&raw, 2, vault).status, 0);
            assert_ne!(token(&raw, 0, vault).status, 0);
            for n in 0..base {
                assert_ne!(token(&raw[..n], 2, vault).status, 0);
            }
            raw.resize(166, 0);
            raw[165] = if vault { 2 } else { 1 };
            raw.extend([18, 0, 2, 0, 4, 5]);
            assert_eq!(token(&raw, 2, vault).status, 0);
            assert_ne!(token(&raw, 1, vault).status, 0);
            let mut bad = raw.clone();
            bad[168] = 255;
            assert_ne!(token(&bad, 2, vault).status, 0);
            bad = raw.clone();
            bad[165] = 3;
            assert_ne!(token(&bad, 2, vault).status, 0);
            bad = raw.clone();
            bad.resize(355, 0);
            assert_ne!(token(&bad, 2, vault).status, 0);
            if !vault {
                raw[100] = 1;
                assert_ne!(token(&raw, 2, vault).status, 0);
            }
        }
    }
}

//! Validated account decoding. Status 0 is success; -2 is an unsupported transfer fee.
use crate::types::{SolanaPool, SolanaPrice, SolanaToken};

pub fn decode_pool(raw: &[u8], kind: i32) -> SolanaPool {
    let mut out = SolanaPool::default();
    let (length, disc, offsets) = match kind {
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
        out.liquidity = 2.0 * out.quote_amount * quote_usd;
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
            for n in 0..r.len() {
                assert_ne!(decode_pool(&r[..n], kind).status, 0);
            }
            r[0] ^= 1;
            assert_ne!(decode_pool(&r, kind).status, 0);
        }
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

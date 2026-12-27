//! Validated account decoding. Status 0 is success; -1 is malformed data,
//! -2 is an unsupported transfer fee, and -3 is another unsupported extension.
use crate::types::{SolanaPool, SolanaPrice, SolanaToken};
use sha2::{Digest, Sha256};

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
        // Raydium AMM V4 (`AmmInfo`, exact 752B, `AmmStatus::SwapOnly == 6` post-OpenBook):
        // [coin_mint (400), pc_mint (432), token_coin (336), token_pc (368)].
        4 => {
            if raw.len() != 752 {
                return out;
            }
            (752, [6, 0, 0, 0, 0, 0, 0, 0], [400, 432, 336, 368])
        }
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

/// Only neutral extensions whose complete representation is validated here may
/// authorize a paper fill. MetadataPointer is mint-only and contains two 32-byte
/// optional pubkeys; ImmutableOwner is account-only and has no payload.
/// TokenMetadata is mint-only and its complete Borsh representation is checked
/// below. Other extensions remain unsupported until their layout and execution
/// implications are modeled. This intentionally
/// rejects even benign extensions outside the allowlist, rather than treating
/// unknown transfer behavior as an executable quote.
///
/// Layout/type source: solana-program/token-2022, pinned at
/// f803823e3b4807b1387d67fba3185678eda4dd07, interface/src/extension/
/// {mod.rs,metadata_pointer/mod.rs,immutable_owner.rs,transfer_fee/mod.rs}.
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
        match kind {
            // TransferFeeConfig: two optional pubkeys, withheld u64, and two
            // packed TransferFee values (u64 epoch, u64 maximum, u16 bps).
            1 => return if typ == 1 && len == 108 { -2 } else { -1 },
            // ImmutableOwner applies only to token holding accounts.
            7 if typ == 2 && len == 0 => {}
            // MetadataPointer applies only to mints.
            18 if typ == 1 && len == 64 => {}
            19 if typ == 1 && valid_token_metadata(&tail[4..4 + len]) => {}
            7 | 18 | 19 => return -1,
            _ => return -3,
        }
        seen.push(kind);
        offset += 4 + len;
    }
    0
}

/// TokenMetadata's Borsh payload has two 32-byte pubkeys (the first nullable),
/// name/symbol/URI strings, then a vector of string pairs. Metadata authority is
/// not a mint/freeze authority and does not affect transfer eligibility.
/// Source: solana-program/token-metadata, pinned at
/// c6fa3f8ff6ba90d27697039f6ea6a199cbfa5b2b, interface/src/state.rs.
/// Unlike its unchecked deserializer, this policy also rejects trailing bytes.
/// Parsing borrows slices, never allocates from an attacker-controlled length,
/// and bounds the pair count by the bytes remaining in the u16-sized TLV.
fn valid_token_metadata(payload: &[u8]) -> bool {
    fn read_length(bytes: &mut &[u8]) -> Option<usize> {
        let length = u32::from_le_bytes(bytes.get(..4)?.try_into().ok()?);
        *bytes = &bytes[4..];
        usize::try_from(length).ok()
    }
    fn read_string(bytes: &mut &[u8]) -> Option<()> {
        let length = read_length(bytes)?;
        std::str::from_utf8(bytes.get(..length)?).ok()?;
        *bytes = &bytes[length..];
        Some(())
    }
    let Some(mut fields) = payload.get(64..) else {
        return false;
    };
    for _ in 0..3 {
        if read_string(&mut fields).is_none() {
            return false;
        }
    }
    let Some(count) = read_length(&mut fields) else {
        return false;
    };
    // Even a pair of empty strings requires two u32 lengths.
    if count > fields.len() / 8 {
        return false;
    }
    for _ in 0..count {
        if read_string(&mut fields).is_none() || read_string(&mut fields).is_none() {
            return false;
        }
    }
    fields.is_empty()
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
/// <https://github.com/pump-fun/pump-public-docs/blob/main/docs/VIRTUAL_QUOTE_RESERVES_FEE_ADJUSTMENT.md>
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

/// Checks whether a PumpSwap pool's withdrawable quote vault backs at least
/// `100% - MAX_SUPPORTED_PUMP_BOOST_BPS` (97.0%) of effective curve quote reserves.
/// Standard synthetic-migration PumpSwap graduations carry ~17.58 SOL (< 2% on
/// >= $120k pools), while heavily boosted or drained pools remain excluded.
pub fn pump_execution_liquidity_supported(pool_raw: &[u8], quote_vault_amount: u64) -> bool {
    let Some(adjustment) = pump_reserve_adjustment(pool_raw) else {
        return false;
    };
    if adjustment.boost < 0 {
        return false;
    }
    let Some(spendable_quote) = quote_vault_amount.checked_sub(adjustment.fees_owed) else {
        return false;
    };
    let Some(effective_quote) = i128::from(quote_vault_amount)
        .checked_add(adjustment.virtual_quote)
        .and_then(|value| u64::try_from(value).ok())
    else {
        return false;
    };
    if spendable_quote == 0 || effective_quote == 0 {
        return false;
    }
    let Ok(boost_u128) = u128::try_from(adjustment.boost) else {
        return false;
    };
    boost_u128.saturating_mul(10_000)
        <= u128::from(effective_quote)
            .saturating_mul(u128::from(crate::config::MAX_SUPPORTED_PUMP_BOOST_BPS))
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

/// Verified per-leg swap fee rate for Raydium AMM V4 (`AmmStatus::SwapOnly == 6`, 752B `AmmInfo`),
/// read directly from `trade_fee_numerator/denominator` and `swap_fee_numerator/denominator`.
pub fn raydium_v4_trade_fee_bps(pool: &[u8]) -> Option<f64> {
    if decode_pool(pool, 4).status != 0 {
        return None;
    }
    let tf_num = u64_at(pool, 144);
    let tf_den = u64_at(pool, 152);
    let sf_num = u64_at(pool, 176);
    let sf_den = u64_at(pool, 184);
    if tf_den == 0 || sf_den == 0 || tf_num >= tf_den || sf_num >= sf_den {
        return None;
    }
    let bps = ((tf_num as f64 / tf_den as f64).max(sf_num as f64 / sf_den as f64)) * 10_000.0;
    (bps.is_finite() && (0.0..10_000.0).contains(&bps)).then_some(bps)
}

const PUMP_PROGRAM_ID: [u8; 32] = [
    1, 86, 224, 246, 147, 102, 90, 207, 68, 219, 21, 104, 191, 23, 91, 170, 81, 137, 203, 151, 245,
    210, 255, 59, 101, 93, 43, 182, 253, 109, 24, 176,
];

#[derive(Clone, Copy, PartialEq, Eq)]
struct Fe51([u64; 5]);

impl Fe51 {
    const MASK51: u64 = (1u64 << 51) - 1;
    const P: [u64; 5] = [
        0x7ffffffffffed,
        0x7ffffffffffff,
        0x7ffffffffffff,
        0x7ffffffffffff,
        0x7ffffffffffff,
    ];
    const ZERO: Self = Self([0; 5]);
    const ONE: Self = Self([1, 0, 0, 0, 0]);

    fn from_u64(v: u64) -> Self {
        Self([v & Self::MASK51, v >> 51, 0, 0, 0])
    }

    fn from_canonical_bytes(bytes: &[u8; 32]) -> Option<Self> {
        if bytes[1..31].iter().all(|&b| b == 0xff) && (bytes[31] & 0x7f) == 0x7f && bytes[0] >= 0xed
        {
            return None;
        }
        let load = |off: usize| u64::from_le_bytes(bytes[off..off + 8].try_into().unwrap());
        Some(Self([
            load(0) & Self::MASK51,
            (load(6) >> 3) & Self::MASK51,
            (load(12) >> 6) & Self::MASK51,
            (load(19) >> 1) & Self::MASK51,
            (load(24) >> 12) & Self::MASK51,
        ]))
    }

    fn canonical(self) -> Self {
        let mut l = self.0;
        for _ in 0..2 {
            for i in 0..4 {
                let c = l[i] >> 51;
                l[i] &= Self::MASK51;
                l[i + 1] += c;
            }
            let c = l[4] >> 51;
            l[4] &= Self::MASK51;
            l[0] += c * 19;
        }
        let ge_p = (l[4] == Self::P[4]
            && l[3] == Self::P[3]
            && l[2] == Self::P[2]
            && l[1] == Self::P[1]
            && l[0] >= Self::P[0])
            || l[4] > Self::P[4];
        if ge_p {
            let mut borrow = 0u64;
            for (limb, p_limb) in l.iter_mut().zip(Self::P) {
                let sub = p_limb + borrow;
                if *limb >= sub {
                    *limb -= sub;
                    borrow = 0;
                } else {
                    *limb = (*limb + (1u64 << 51)) - sub;
                    borrow = 1;
                }
            }
        }
        Self(l)
    }

    fn sub(self, rhs: Self) -> Self {
        let a = self.0;
        let b = rhs.canonical().0;
        let mut out = [0u64; 5];
        for i in 0..5 {
            out[i] = a[i] + 2 * Self::P[i] - b[i];
        }
        Self(out).canonical()
    }

    fn mul(self, rhs: Self) -> Self {
        let a = self.0;
        let b = rhs.0;
        let m = |i: usize, j: usize| (a[i] as u128) * (b[j] as u128);
        let b19 = |j: usize| (b[j] as u128) * 19;
        let t0 = m(0, 0)
            + (a[1] as u128) * b19(4)
            + (a[2] as u128) * b19(3)
            + (a[3] as u128) * b19(2)
            + (a[4] as u128) * b19(1);
        let mut t1 = m(0, 1)
            + m(1, 0)
            + (a[2] as u128) * b19(4)
            + (a[3] as u128) * b19(3)
            + (a[4] as u128) * b19(2);
        let mut t2 =
            m(0, 2) + m(1, 1) + m(2, 0) + (a[3] as u128) * b19(4) + (a[4] as u128) * b19(3);
        let mut t3 = m(0, 3) + m(1, 2) + m(2, 1) + m(3, 0) + (a[4] as u128) * b19(4);
        let mut t4 = m(0, 4) + m(1, 3) + m(2, 2) + m(3, 1) + m(4, 0);

        let mask = Self::MASK51 as u128;
        t1 += t0 >> 51;
        let l0 = (t0 & mask) as u64;
        t2 += t1 >> 51;
        let l1 = (t1 & mask) as u64;
        t3 += t2 >> 51;
        let l2 = (t2 & mask) as u64;
        t4 += t3 >> 51;
        let l3 = (t3 & mask) as u64;
        let c4 = (t4 >> 51) * 19;
        let l4 = (t4 & mask) as u64;
        let l0_c = (l0 as u128) + c4;
        Self([(l0_c & mask) as u64, l1 + (l0_c >> 51) as u64, l2, l3, l4]).canonical()
    }

    fn pow_half_p_minus_1(self) -> Self {
        let mut acc = Self::ONE;
        for bit in (0..=253).rev() {
            acc = acc.mul(acc);
            if bit >= 4 || bit == 2 || bit == 1 {
                acc = acc.mul(self);
            }
        }
        acc.canonical()
    }
}

/// Exact RFC 8032 compressed-Edwards-Y decompression check (`bytes_are_curve_point`).
pub fn is_on_ed25519_curve(bytes: &[u8; 32]) -> bool {
    let Some(y) = Fe51::from_canonical_bytes(bytes) else {
        return false;
    };
    let sign = (bytes[31] >> 7) & 1;
    let y2 = y.mul(y);
    let num = Fe51::from_u64(121_666).mul(y2.sub(Fe51::ONE));
    if num == Fe51::ZERO {
        return sign == 0;
    }
    let den = Fe51::from_u64(121_666).sub(Fe51::from_u64(121_665).mul(y2));
    num.mul(den).pow_half_p_minus_1() == Fe51::ONE
}

/// Derives Pump's canonical pool creator PDA `["pool-authority", base_mint]`
/// under `6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P`.
pub fn pump_pool_authority_pda(base_mint: &[u8; 32]) -> Option<[u8; 32]> {
    for bump in (0..=255u8).rev() {
        let mut hasher = Sha256::new();
        hasher.update(b"pool-authority");
        hasher.update(base_mint);
        hasher.update([bump]);
        hasher.update(PUMP_PROGRAM_ID);
        hasher.update(b"ProgramDerivedAddress");
        let candidate: [u8; 32] = hasher.finalize().into();
        if !is_on_ed25519_curve(&candidate) {
            return Some(candidate);
        }
    }
    None
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
struct PumpFeesTuple {
    lp_bps: u64,
    protocol_bps: u64,
    creator_bps: u64,
}

fn read_pump_fees_tuple(raw: &[u8], offset: &mut usize) -> Option<PumpFeesTuple> {
    if *offset + 24 > raw.len() {
        return None;
    }
    let out = PumpFeesTuple {
        lp_bps: u64_at(raw, *offset),
        protocol_bps: u64_at(raw, *offset + 8),
        creator_bps: u64_at(raw, *offset + 16),
    };
    let sum = out
        .lp_bps
        .checked_add(out.protocol_bps)?
        .checked_add(out.creator_bps)?;
    if sum > 10_000 {
        return None;
    }
    *offset += 24;
    Some(out)
}

fn read_pump_fee_tiers(raw: &[u8], offset: &mut usize) -> Option<Vec<(u128, PumpFeesTuple)>> {
    if *offset + 4 > raw.len() {
        return None;
    }
    let count = u32::from_le_bytes(raw[*offset..*offset + 4].try_into().ok()?) as usize;
    *offset += 4;
    if count > 64 || count.checked_mul(40)? > raw.len() - *offset {
        return None;
    }
    let mut tiers = Vec::with_capacity(count);
    let mut prev_threshold = None;
    for _ in 0..count {
        let threshold = u128::from_le_bytes(raw[*offset..*offset + 16].try_into().ok()?);
        if prev_threshold.is_some_and(|prev| threshold < prev) {
            return None;
        }
        prev_threshold = Some(threshold);
        *offset += 16;
        let fees = read_pump_fees_tuple(raw, offset)?;
        tiers.push((threshold, fees));
    }
    Some(tiers)
}

fn select_pump_fee_tier(
    tiers: &[(u128, PumpFeesTuple)],
    market_cap: u128,
) -> Option<PumpFeesTuple> {
    let &(first_threshold, first_fees) = tiers.first()?;
    if market_cap < first_threshold {
        return Some(first_fees);
    }
    for &(threshold, fees) in tiers.iter().rev() {
        if market_cap >= threshold {
            return Some(fees);
        }
    }
    Some(first_fees)
}

/// Verified per-leg fee rate for PumpSwap (`pAMMBay6oceH9fJKBRHGP5D4bD4sWpmSwMn52FMfXEA`)
/// using coherent `Pool`, `GlobalConfig`, `FeeConfig` (`pfeeUxB6jkeY1Hxd7CsFCAjcbHA9rWtchMGdZ6VojVZ`),
/// and `base_mint` accounts from the same RPC snapshot.
/// Source: pump-fun/pump-public-docs 8cda1fa30ea658b20909d8aedf002047119388d2,
/// docs/{FEE_PROGRAM_README,PUMP_SWAP_CREATOR_FEE_README,PUMP_SWAP_README}.md and idl/{pump_amm,pump_fees}.json.
#[allow(clippy::too_many_arguments)]
pub fn pumpswap_trade_fee_bps(
    pool: &[u8],
    global_config: &[u8],
    fee_config: &[u8],
    base_mint_raw: &[u8],
    base_mint_owner: i32,
    vault_reserves: [u64; 2],
    token_index: i32,
    quote_is_stable: bool,
) -> Option<f64> {
    const GLOBAL_CONFIG_DISCRIMINATOR: [u8; 8] = [149, 8, 156, 202, 160, 252, 176, 217];
    const FEE_CONFIG_DISCRIMINATOR: [u8; 8] = [143, 52, 146, 187, 219, 123, 76, 155];
    if decode_pool(pool, 1).status != 0
        || token_index != 0
        || global_config.len() < 321
        || global_config[..8] != GLOBAL_CONFIG_DISCRIMINATOR
        || (global_config[56] & 0x18) != 0
        || fee_config.len() < 69
        || fee_config[..8] != FEE_CONFIG_DISCRIMINATOR
        || token(base_mint_raw, base_mint_owner, false).status != 0
    {
        return None;
    }
    for flag_offset in [243, 244, 269, 270] {
        if pool.get(flag_offset).is_some_and(|&flag| flag > 1) {
            return None;
        }
    }
    let adjustment = pump_reserve_adjustment(pool)?;
    vault_reserves[1].checked_sub(adjustment.fees_owed)?;
    let effective_quote_reserve = i128::from(vault_reserves[1])
        .checked_add(adjustment.virtual_quote)
        .and_then(|value| u64::try_from(value).ok())?;
    let base_reserve = vault_reserves[0];
    let base_mint_supply = u64_at(base_mint_raw, 36);
    if base_reserve == 0 || effective_quote_reserve == 0 || base_mint_supply == 0 {
        return None;
    }

    let mut offset = 8 + 1 + 32;
    let flat_fees = read_pump_fees_tuple(fee_config, &mut offset)?;
    let fee_tiers = read_pump_fee_tiers(fee_config, &mut offset)?;
    if fee_tiers.is_empty() {
        return None;
    }
    let stable_fee_tiers =
        if offset < fee_config.len() && fee_config[offset..].iter().any(|&b| b != 0) {
            let stable = read_pump_fee_tiers(fee_config, &mut offset)?;
            let _exotic = read_pump_fees_tuple(fee_config, &mut offset)?;
            if fee_config[offset..].iter().any(|&b| b != 0) {
                return None;
            }
            stable
        } else {
            Vec::new()
        };

    let base_mint_key: [u8; 32] = pool[43..75].try_into().ok()?;
    let creator_key: [u8; 32] = pool[11..43].try_into().ok()?;
    let canonical_pump_pool = creator_key == pump_pool_authority_pda(&base_mint_key)?;

    let selected = if canonical_pump_pool {
        let market_cap = (u128::from(effective_quote_reserve) * u128::from(base_mint_supply))
            / u128::from(base_reserve);
        let tiers = if quote_is_stable {
            if stable_fee_tiers.is_empty() {
                return None;
            }
            &stable_fee_tiers
        } else {
            &fee_tiers
        };
        select_pump_fee_tier(tiers, market_cap)?
    } else {
        flat_fees
    };

    let coin_creator_set = pool.len() >= 243 && pool[211..243] != [0u8; 32];
    let is_holder_reward = pool.get(270).copied() == Some(1);
    let creator_fee_bps = if coin_creator_set || is_holder_reward {
        selected.creator_bps
    } else {
        0
    };
    let total_bps = selected
        .lp_bps
        .checked_add(selected.protocol_bps)?
        .checked_add(creator_fee_bps)?;
    (total_bps < 10_000).then_some(total_bps as f64)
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
    } else if kind == 4 {
        for (j, reserve) in reserves.iter_mut().enumerate() {
            match reserve.checked_sub(u64_at(raw, 192 + j * 8)) {
                Some(n) => *reserve = n,
                None => return out,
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
            3 => (
                653,
                [63, 149, 209, 12, 225, 128, 99, 9],
                [101, 181, 133, 213],
            ),
            _ => (752, [6, 0, 0, 0, 0, 0, 0, 0], [400, 432, 336, 368]),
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
        for kind in 1..=4 {
            let mut r = pool(kind);
            assert_eq!(decode_pool(&r, kind).status, 0);
            for n in 0..if kind == 1 { 211 } else { r.len() } {
                assert_ne!(decode_pool(&r[..n], kind).status, 0);
            }
            r[0] ^= 1;
            assert_ne!(decode_pool(&r, kind).status, 0);
        }
        let mut v4 = pool(4);
        v4[144..152].copy_from_slice(&25u64.to_le_bytes());
        v4[152..160].copy_from_slice(&10_000u64.to_le_bytes());
        v4[176..184].copy_from_slice(&25u64.to_le_bytes());
        v4[184..192].copy_from_slice(&10_000u64.to_le_bytes());
        v4[192..200].copy_from_slice(&10u64.to_le_bytes());
        v4[200..208].copy_from_slice(&20u64.to_le_bytes());
        assert_eq!(raydium_v4_trade_fee_bps(&v4), Some(25.0));
        let p = price(&v4, 4, [110, 220], [0, 0], 1, 1.0, 100.0);
        assert_eq!(p.status, 0);
        assert_eq!(p.price, 0.5);
        assert_eq!(p.liquidity, 200.0);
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
    fn pumpswap_live_fee_config_matches_canonical_tiers_flat_fees_and_guards() {
        use base64::Engine;
        let fixture: serde_json::Value = serde_json::from_str(include_str!(
            "../tests/fixtures/pumpswap_gato_fee_snapshot.json"
        ))
        .unwrap();
        let decode = |name: &str| {
            base64::engine::general_purpose::STANDARD
                .decode(fixture["accounts"][name]["raw_base64"].as_str().unwrap())
                .unwrap()
        };
        let mut pool_raw = decode("pool");
        let mut global_config = decode("global_config");
        let mut fee_config = decode("fee_config");
        let base_mint = decode("base_mint");
        let v0 = token(&decode("vault0"), 2, true);
        let v1 = token(&decode("vault1"), 1, true);
        assert_eq!(v0.status, 0);
        assert_eq!(v1.status, 0);

        // Live GATO canonical PumpSwap pool (~50k SOL mcap -> 20 lp + 5 proto + 30 creator = 55 bps).
        let fee_bps = pumpswap_trade_fee_bps(
            &pool_raw,
            &global_config,
            &fee_config,
            &base_mint,
            2,
            [v0.amount, v1.amount],
            0,
            false,
        );
        assert_eq!(fee_bps, Some(55.0));

        // High market cap (>= 98,240 SOL) drops to 20 + 5 + 5 = 30 bps; low (< 420 SOL) rises to 125 bps.
        let mut unadjusted_pool = pool_raw.clone();
        unadjusted_pool[245..261].fill(0);
        unadjusted_pool[271..287].fill(0);
        assert_eq!(
            pumpswap_trade_fee_bps(
                &unadjusted_pool,
                &global_config,
                &fee_config,
                &base_mint,
                2,
                [v0.amount / 10, v1.amount],
                0,
                false,
            ),
            Some(30.0)
        );
        assert_eq!(
            pumpswap_trade_fee_bps(
                &unadjusted_pool,
                &global_config,
                &fee_config,
                &base_mint,
                2,
                [v0.amount, v1.amount / 500],
                0,
                false,
            ),
            Some(125.0)
        );

        // Zero coin_creator without holder rewards omits creator fee (20 + 5 = 25 bps).
        let saved_creator: [u8; 32] = pool_raw[211..243].try_into().unwrap();
        pool_raw[211..243].fill(0);
        assert_eq!(
            pumpswap_trade_fee_bps(
                &pool_raw,
                &global_config,
                &fee_config,
                &base_mint,
                2,
                [v0.amount, v1.amount],
                0,
                false,
            ),
            Some(25.0)
        );
        pool_raw[270] = 1; // holder-reward pools still pay creator_bps
        assert_eq!(
            pumpswap_trade_fee_bps(
                &pool_raw,
                &global_config,
                &fee_config,
                &base_mint,
                2,
                [v0.amount, v1.amount],
                0,
                false,
            ),
            Some(55.0)
        );
        pool_raw[270] = 0;
        pool_raw[211..243].copy_from_slice(&saved_creator);

        // Non-canonical permissionless pool uses FeeConfig.flat_fees (25 + 5 + 0 = 30 bps).
        let mut permissionless = pool_raw.clone();
        permissionless[11..43].fill(7);
        assert_eq!(
            pumpswap_trade_fee_bps(
                &permissionless,
                &global_config,
                &fee_config,
                &base_mint,
                2,
                [v0.amount, v1.amount],
                0,
                false,
            ),
            Some(30.0)
        );

        // GlobalConfig buy/sell disable bits (0x08 / 0x10) and malformed discriminators fail closed.
        for flag in [0x08, 0x10] {
            global_config[56] = flag;
            assert_eq!(
                pumpswap_trade_fee_bps(
                    &pool_raw,
                    &global_config,
                    &fee_config,
                    &base_mint,
                    2,
                    [v0.amount, v1.amount],
                    0,
                    false,
                ),
                None
            );
        }
        global_config[56] = 0;
        fee_config[0] ^= 1;
        assert_eq!(
            pumpswap_trade_fee_bps(
                &pool_raw,
                &global_config,
                &fee_config,
                &base_mint,
                2,
                [v0.amount, v1.amount],
                0,
                false,
            ),
            None
        );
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
        r.extend([18, 0, 64, 0]);
        r.extend([42; 64]);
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
        r.extend([1, 0, 108, 0]);
        r.extend([0; 108]);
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
            if vault {
                raw.extend([7, 0, 0, 0]);
            } else {
                raw.extend([18, 0, 64, 0]);
                raw.extend([4; 64]);
            }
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

    fn extended_token(vault: bool, kind: u16, payload: &[u8]) -> Vec<u8> {
        let mut raw = vec![0; 166];
        raw[if vault { 108 } else { 45 }] = 1;
        raw[165] = if vault { 2 } else { 1 };
        raw.extend(kind.to_le_bytes());
        raw.extend((payload.len() as u16).to_le_bytes());
        raw.extend(payload);
        raw
    }

    #[test]
    fn neutral_extensions_require_exact_lengths_and_correct_account_types() {
        for (kind, vault, length) in [(7, true, 0), (18, false, 64)] {
            let valid = extended_token(vault, kind, &vec![7; length]);
            assert_eq!(token(&valid, 2, vault).status, 0);
            // The same TLV on the other base account type is malformed.
            let wrong_type = extended_token(!vault, kind, &vec![7; length]);
            assert_eq!(token(&wrong_type, 2, !vault).status, -1);
            for wrong_length in [0, 1, 63, 64, 65, 108] {
                if wrong_length != length {
                    let invalid = extended_token(vault, kind, &vec![7; wrong_length]);
                    assert_eq!(token(&invalid, 2, vault).status, -1);
                }
            }
            let mut padded = valid.clone();
            padded.extend([0; 8]);
            assert_eq!(token(&padded, 2, vault).status, 0);
            let mut duplicate = valid.clone();
            duplicate.extend(&valid[166..]);
            assert_eq!(token(&duplicate, 2, vault).status, -1);
            let mut truncated = valid;
            truncated.pop();
            assert_eq!(token(&truncated, 2, vault).status, -1);
        }
    }

    #[test]
    fn transfer_affecting_and_unknown_extensions_cannot_authorize_a_fill() {
        // Frozen counterexamples from the audit, plus other unmodeled behavior.
        // A zeroed payload does not make an unsupported extension acceptable:
        // authorities and optional programs may subsequently be changed.
        for (kind, vault, length) in [
            (14, false, 64), // TransferHook
            (9, false, 0),   // NonTransferable
            (12, false, 32), // PermanentDelegate
            (26, false, 33), // Pausable
            (6, false, 1),   // DefaultAccountState
            (8, true, 1),    // MemoTransfer
            (11, true, 1),   // CpiGuard
            (15, true, 1),   // TransferHookAccount
            (27, true, 0),   // PausableAccount
            (2, true, 8),    // TransferFeeAmount, not a validated fee schedule
            (u16::MAX, false, 0),
        ] {
            for byte in [0, 7] {
                let raw = extended_token(vault, kind, &vec![byte; length]);
                assert_eq!(token(&raw, 2, vault).status, -3, "kind {kind}");
            }
        }
        let mut combined = extended_token(false, 18, &[7; 64]);
        combined.extend(&extended_token(false, 14, &[7; 64])[166..]);
        assert_eq!(token(&combined, 2, false).status, -3);
    }

    #[test]
    fn only_a_well_formed_transfer_fee_config_has_transfer_fee_status() {
        let valid = extended_token(false, 1, &[0; 108]);
        assert_eq!(token(&valid, 2, false).status, -2);
        for length in [0, 1, 107, 109] {
            let invalid = extended_token(false, 1, &vec![0; length]);
            assert_eq!(token(&invalid, 2, false).status, -1);
        }
        let wrong_type = extended_token(true, 1, &[0; 108]);
        assert_eq!(token(&wrong_type, 2, true).status, -1);
    }

    fn metadata_payload(fields: [&str; 3], pairs: &[(&str, &str)]) -> Vec<u8> {
        fn write_string(out: &mut Vec<u8>, value: &str) {
            out.extend((value.len() as u32).to_le_bytes());
            out.extend(value.as_bytes());
        }
        let mut payload = vec![7; 64]; // A present metadata authority is permitted.
        for value in fields {
            write_string(&mut payload, value);
        }
        payload.extend((pairs.len() as u32).to_le_bytes());
        for (key, value) in pairs {
            write_string(&mut payload, key);
            write_string(&mut payload, value);
        }
        payload
    }

    #[test]
    fn token_metadata_accepts_complete_empty_and_utf8_borsh_payloads() {
        for payload in [
            metadata_payload(["", "", ""], &[]),
            metadata_payload(
                ["Token 🌱", "TKN", "https://example.invalid/token"],
                &[("description", "méta"), ("image", "")],
            ),
        ] {
            let raw = extended_token(false, 19, &payload);
            assert_eq!(token(&raw, 2, false).status, 0);
            let wrong_type = extended_token(true, 19, &payload);
            assert_eq!(token(&wrong_type, 2, true).status, -1);
            let mut combined = extended_token(false, 18, &[7; 64]);
            combined.extend(&raw[166..]);
            assert_eq!(token(&combined, 2, false).status, 0);
            combined.extend(&extended_token(false, 14, &[7; 64])[166..]);
            assert_eq!(token(&combined, 2, false).status, -3);
        }
        let mut no_authority = metadata_payload(["", "", ""], &[]);
        no_authority[..32].fill(0);
        assert!(valid_token_metadata(&no_authority));
    }

    #[test]
    fn token_metadata_rejects_truncation_bogus_lengths_counts_and_trailing_bytes() {
        let payload = metadata_payload(["n", "s", "u"], &[("k", "v")]);
        for end in 0..payload.len() {
            let raw = extended_token(false, 19, &payload[..end]);
            assert_eq!(token(&raw, 2, false).status, -1, "end {end}");
        }
        // u32 lengths must not allocate or iterate before checking available bytes.
        for offset in [64, 68, 72, 76] {
            let mut invalid = metadata_payload(["", "", ""], &[]);
            invalid[offset..offset + 4].copy_from_slice(&u32::MAX.to_le_bytes());
            assert!(!valid_token_metadata(&invalid));
        }
        for extra in [0, 1] {
            let mut trailing = payload.clone();
            trailing.push(extra);
            assert!(!valid_token_metadata(&trailing));
        }
        let mut too_many_pairs = payload.clone();
        too_many_pairs[79..83].copy_from_slice(&2u32.to_le_bytes());
        assert!(!valid_token_metadata(&too_many_pairs));
        let mut too_few_pairs = payload;
        too_few_pairs[79..83].copy_from_slice(&0u32.to_le_bytes());
        assert!(!valid_token_metadata(&too_few_pairs));
    }

    #[test]
    fn token_metadata_rejects_invalid_utf8_in_every_string_field() {
        // One ASCII byte per string makes each Borsh field offset unambiguous.
        let payload = metadata_payload(["n", "s", "u"], &[("k", "v")]);
        for offset in [68, 73, 78, 87, 92] {
            let mut invalid = payload.clone();
            invalid[offset] = 0xff;
            assert_eq!(
                token(&extended_token(false, 19, &invalid), 2, false).status,
                -1
            );
        }
    }
}

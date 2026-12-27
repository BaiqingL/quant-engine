export function finiteNumber(value) {
    return typeof value === 'number' && Number.isFinite(value) ? value : null;
}
export function nearestBand(c) {
    const upper = finiteNumber(c.dist_upper_bps);
    const lower = finiteNumber(c.dist_lower_bps);
    if (upper !== null && (lower === null || Math.abs(upper) <= Math.abs(lower))) {
        return { side: 'Upper', gap: upper };
    }
    return lower === null ? null : { side: 'Lower', gap: lower };
}
/** Older daemons omit listing metadata. Preserve their scanner behavior. */
export function unavailableMarket(c) {
    return c.listing_status === 'DELISTED' || c.listing_status === 'UNLISTED';
}
/** Report the exchange filters independently of entry signals and the portfolio latch. */
export function marketGate(c) {
    const warning = (reason) => c.held_side
        ? { label: `HELD ${c.held_side} · ${reason}`, tone: 'badge-red' }
        : { label: reason, tone: 'badge-amber' };
    if (unavailableMarket(c)) {
        return warning(c.listing_status === 'DELISTED' ? 'DELISTED' : 'NOT LISTED');
    }
    const age = finiteNumber(c.book_age_sec);
    if (age !== null && (age > 25 || age < -1))
        return warning('STALE BOOK');
    if (c.listing_status === 'ACTIVE' && age === null && finiteNumber(c.mid_px) === null) {
        return warning('NO BOOK');
    }
    if (c.held_side)
        return {
            label: 'HELD ' + c.held_side,
            tone: c.held_side === 'SHORT' ? 'badge-red' : 'badge-green',
        };
    const volume = finiteNumber(c.day_ntl_vlm_usd);
    if (volume !== null && volume < 5_000_000)
        return { label: 'VOL < $5M', tone: '' };
    const eligible = [
        c.sleeve_a_eligible && 'A', c.sleeve_b_eligible && 'B', c.sleeve_c_eligible && 'C',
    ].filter(Boolean);
    if (eligible.length)
        return { label: eligible.join(' + ') + ' READY', tone: 'badge-blue' };
    const spread = finiteNumber(c.spread_bps);
    const effective = finiteNumber(c.eff_spread_bps) ?? spread;
    if (spread !== null && spread > 6)
        return { label: 'RAW > 6 bp', tone: 'badge-amber' };
    if (effective !== null && effective > 3)
        return { label: 'SPREAD > 3 bp', tone: 'badge-amber' };
    return { label: effective === null ? 'NO SPREAD' : 'SCANNING', tone: '' };
}
/** Display-only decomposition of the historical Sleeve B tilt. Rust sizes each order. */
export function scannerTags(c, zEma) {
    const midPx = finiteNumber(c.mid_px);
    const ema24 = finiteNumber(c.ema24_15m);
    const atr15 = finiteNumber(c.atr15_pct);
    const z24Log = midPx !== null && ema24 !== null && atr15 !== null && midPx > 0 && ema24 > 0 && atr15 > 0
        ? Math.abs(Math.log(midPx / ema24)) / Math.max(1e-6, atr15 * Math.sqrt(96.0))
        : zEma;
    const acc10h = finiteNumber(c.ema_acc_10h_bps);
    const psGam = finiteNumber(c.ps_gam_24h);
    const lmswC2 = finiteNumber(c.lmsw_c2_24h);
    const jklNc2 = finiteNumber(c.jkl_nc2_24h);
    const aoibPbdBeta = finiteNumber(c.aoib_pbd_beta4_72h);
    const jpaBetaExc = finiteNumber(c.dlnt_dglrng1h_aprm_exc_70h);
    const v1042Add = finiteNumber(c.v1042_s_add_72h);
    const v1050Vwhip = finiteNumber(c.v1050_v_whip_z12_24h);
    const v1070Z4 = finiteNumber(c.v1070_z4_72h);
    const v1080Sacc = finiteNumber(c.v1080_s_acc_72h);
    const v1090Z6Burst = finiteNumber(c.v1090_z6_burst);
    const v1090Z24Orth = finiteNumber(c.v1090_z24_orth);
    const v1010Ws6Orth = finiteNumber(c.v1010_ws6_orth);
    const v1010WsAdj = finiteNumber(c.v1010_ws_adj);
    const v1011Vr6Orth = finiteNumber(c.v1011_vr6_orth);
    const cFadeTag = c.sleeve_c_eligible && zEma !== null && zEma >= 0.85 ? ' · C≥0.85' : '';
    const rollDampTag = (c.trend_15m === 'BULL' || c.trend_15m === 'BEAR') && acc10h !== null && acc10h < -42.0
        ? ' · R0.3x'
        : '';
    let psTiltTag = '';
    if (rollDampTag === '' && (c.trend_15m === 'BULL' || c.trend_15m === 'BEAR') && psGam !== null) {
        if (lmswC2 !== null) {
            const baseW = psGam < 0 ? (lmswC2 < 0 ? 1.29 : 1.02) : lmswC2 < 0 ? 0.80 : 0.65;
            let effW = baseW;
            if (jklNc2 !== null) {
                const rawJklW = jklNc2 < 0.03
                    ? psGam < 0
                        ? baseW * (1.0 + 0.28 * 0.18)
                        : baseW
                    : Math.max(0.25, baseW * (1.0 - 0.80 * 0.18));
                effW = Math.round(rawJklW * 10000) / 10000;
            }
            if (aoibPbdBeta !== null && aoibPbdBeta > 950.0) {
                effW = Math.round(Math.max(0.25, effW * (1.0 - 0.32)) * 10000) / 10000;
            }
            if (jpaBetaExc !== null && jpaBetaExc > 13.0) {
                effW = Math.round(Math.max(0.25, effW * (1.0 - 0.50)) * 10000) / 10000;
            }
            if (v1042Add !== null && v1042Add > 67.81) {
                const uRamp = Math.min(1.0, Math.max(0.0, (v1042Add - 67.81) / 22.8));
                effW = Math.round((Math.max(0.25, effW * (1.0 - 0.54 * uRamp)) + 1e-12) * 10000) / 10000;
            }
            if (v1042Add !== null) {
                const vz12 = v1050Vwhip !== null ? v1050Vwhip : 0.0;
                const wc72 = Math.max(0.0, v1042Add + 0.65 * vz12);
                const inNotch = vz12 <= 0.5 && v1042Add >= 45.0 && v1042Add < 55.5;
                if (!inNotch) {
                    const eps = (vz12 > 0.5 && wc72 >= 28.0) ||
                        (v1042Add >= 28.0 && v1042Add < 41.5) ||
                        v1042Add >= 55.5
                        ? 0.0003
                        : 0.0002;
                    effW = Math.round((Math.max(0.25, effW - eps) + 1e-12) * 10000) / 10000;
                }
                if (v1070Z4 !== null) {
                    const w60 = effW;
                    const zEff = v1070Z4 * Math.min(1.0, wc72 / 12.0);
                    const eHi = Math.min(1.0, Math.max(0.0, (v1070Z4 - 17.8) / 4.0));
                    const t302 = 0.018 * Math.min(1.0, Math.max(0.0, (zEff - 30.2) / 2.4));
                    const epsZ = 0.00034 * eHi + t302;
                    const dEnt = zEff > 29.5 ? 0.067 : 0.0;
                    const accD = v1080Sacc !== null && wc72 >= 14.0 && v1070Z4 >= 2.5 && -v1080Sacc > 16.5
                        ? 0.035
                        : 0.0;
                    const extD = psGam >= 0.05 &&
                        v1080Sacc !== null &&
                        v1080Sacc <= 100.0 &&
                        v1090Z6Burst !== null &&
                        v1090Z6Burst <= 0.24 &&
                        v1090Z24Orth !== null &&
                        v1090Z24Orth <= 0.82 &&
                        z24Log !== null &&
                        z24Log > 0.726
                        ? 0.0018 * Math.min(1.0, Math.max(0.0, (z24Log - 0.726) / (0.03 * 0.726)))
                        : 0.0;
                    const gFlr = Math.min(1.0, Math.max(0.0, (w60 - 0.26) / 0.04));
                    effW =
                        Math.round((Math.max(0.25, w60 * (1.0 - gFlr * (epsZ + dEnt + accD + extD))) + 1e-12) *
                            10000) / 10000;
                    if (v1070Z4 < 8.0) {
                        const inW60 = (wc72 >= 25.0 && wc72 < 32.0) || (wc72 >= 32.0 && w60 <= 0.6);
                        const inSv56 = v1042Add >= 56.0;
                        const lowEps = v1070Z4 < 1.0 && inW60 ? 0.0004 : inW60 || inSv56 ? 0.0001 : 0.0;
                        if (lowEps > 0.0) {
                            effW = Math.round((Math.max(0.25, effW - lowEps) + 1e-12) * 10000) / 10000;
                        }
                    }
                    if (v1080Sacc !== null) {
                        const inClimax = effW >= 1.2 &&
                            wc72 >= 45.0 &&
                            v1070Z4 >= 2.5 &&
                            v1070Z4 < 4.0 &&
                            v1080Sacc >= 120.0;
                        const inUdecel = effW >= 0.55 &&
                            wc72 >= 27.0 &&
                            v1080Sacc < 0.0 &&
                            (v1070Z4 < 3.0 || (v1070Z4 >= 8.0 && v1070Z4 < 12.0));
                        const inEna1 = effW >= 0.75 &&
                            effW <= 0.85 &&
                            v1042Add < 2.0 &&
                            wc72 >= 27.0 &&
                            wc72 < 30.0 &&
                            v1070Z4 < 0.5 &&
                            v1080Sacc < 35.0;
                        const inB8 = (effW >= 1.0315 &&
                            effW <= 1.0355 &&
                            wc72 >= 32.89 &&
                            wc72 <= 35.89 &&
                            v1070Z4 >= 3.42 &&
                            v1070Z4 <= 4.12 &&
                            v1080Sacc >= -34.3 &&
                            v1080Sacc <= -23.9) ||
                            (effW >= 1.3049 &&
                                effW <= 1.3089 &&
                                wc72 >= 30.67 &&
                                wc72 <= 33.07 &&
                                v1070Z4 >= 2.51 &&
                                v1070Z4 <= 3.11 &&
                                v1080Sacc >= -40.2 &&
                                v1080Sacc <= -9.8) ||
                            (effW >= 0.5539 &&
                                effW <= 0.5579 &&
                                wc72 >= 29.22 &&
                                wc72 <= 31.62 &&
                                v1070Z4 >= 7.02 &&
                                v1070Z4 <= 7.62 &&
                                v1080Sacc >= 55.8 &&
                                v1080Sacc <= 80.8) ||
                            (effW >= 1.3498 &&
                                effW <= 1.3598 &&
                                wc72 >= 7.45 &&
                                wc72 < 9.0 &&
                                v1070Z4 < 0.3 &&
                                v1080Sacc >= 140.0 &&
                                v1080Sacc < 150.0) ||
                            (effW >= 1.3 &&
                                effW < 1.32 &&
                                wc72 >= 60.0 &&
                                wc72 < 63.0 &&
                                v1070Z4 >= 22.0 &&
                                v1070Z4 < 25.0 &&
                                v1080Sacc >= -45.0 &&
                                v1080Sacc < -35.0) ||
                            (effW >= 0.5511 &&
                                effW < 0.5611 &&
                                wc72 >= 85.07 &&
                                wc72 < 86.27 &&
                                v1070Z4 >= 9.79 &&
                                v1070Z4 < 10.39 &&
                                v1080Sacc >= 3.57 &&
                                v1080Sacc < 11.57) ||
                            (effW >= 1.35 &&
                                wc72 >= 1.8 &&
                                wc72 < 2.3 &&
                                v1070Z4 >= 1.2 &&
                                v1070Z4 < 1.8 &&
                                v1080Sacc >= -6.0 &&
                                v1080Sacc < -3.0) ||
                            (effW >= 1.0692 &&
                                effW <= 1.0732 &&
                                wc72 <= 0.63 &&
                                v1070Z4 >= 0.06 &&
                                v1070Z4 <= 0.56 &&
                                v1080Sacc >= 181.57 &&
                                v1080Sacc <= 187.57);
                        if (inClimax || inUdecel || inEna1 || inB8) {
                            effW = Math.round((Math.max(0.25, effW - 0.0003) + 1e-12) * 10000) / 10000;
                        }
                        else if ((effW >= 1.25 && v1042Add >= 56.0 && v1070Z4 < 4.0) ||
                            (effW >= 0.55 && wc72 >= 27.0 && v1070Z4 >= 3.0 && v1070Z4 < 8.0)) {
                            effW = Math.round((Math.max(0.25, effW - 0.0001) + 1e-12) * 10000) / 10000;
                        }
                        if (effW >= 1.33 &&
                            wc72 >= 4.55 &&
                            wc72 <= 7.55 &&
                            v1070Z4 < 1.0 &&
                            v1080Sacc >= 10.4 &&
                            v1080Sacc <= 26.4) {
                            effW = Math.round((Math.max(0.25, effW - 0.0002) + 1e-12) * 10000) / 10000;
                        }
                        if ((effW < 0.5 && wc72 < 1.0 && v1070Z4 >= 14.0 && v1070Z4 < 16.0) ||
                            (effW >= 1.25 &&
                                wc72 < 3.5 &&
                                v1070Z4 >= 1.0 &&
                                v1070Z4 < 2.0 &&
                                -v1080Sacc > 3.5)) {
                            effW = Math.round((Math.max(0.25, effW - 0.0004) + 1e-12) * 10000) / 10000;
                        }
                    }
                }
            }
            const w90 = effW;
            if (psGam >= 0.05 &&
                v1080Sacc !== null &&
                v1080Sacc <= 100.0 &&
                v1090Z6Burst !== null &&
                v1090Z6Burst <= 0.24 &&
                v1090Z24Orth !== null &&
                v1090Z24Orth <= 0.82 &&
                z24Log !== null &&
                z24Log > 0.727) {
                const g1 = Math.min(1.0, Math.max(0.0, (z24Log - 0.727) / (0.03 * 0.727)));
                effW = Math.min(effW, Math.round((Math.max(0.25, effW - 0.0003 * g1) + 1e-12) * 10000) / 10000);
            }
            if (v1010Ws6Orth !== null &&
                v1010WsAdj !== null &&
                v1010Ws6Orth >= 0.09 &&
                v1010WsAdj > 0.352) {
                const g2 = Math.min(1.0, Math.max(0.0, (v1010WsAdj - 0.352) / (0.08 * 0.352)));
                effW = Math.min(effW, Math.round((Math.max(0.25, effW * (1.0 - 0.04 * g2)) + 1e-12) * 10000) / 10000);
            }
            effW = Math.min(effW, w90);
            const w1010 = effW;
            if (v1011Vr6Orth !== null && v1011Vr6Orth > 0.96) {
                const gVro = Math.min(1.0, Math.max(0.0, (v1011Vr6Orth - 0.96) / (0.15 * 0.96)));
                effW = Math.max(0.25, Math.min(w1010, Math.round((Math.max(0.25, w1010 - 0.0001 * gVro) + 1e-12) * 10000) / 10000));
            }
            const w1011 = effW;
            if (v1042Add !== null && v1070Z4 !== null && v1070Z4 > 31.0) {
                const gZ4 = Math.min(1.0, Math.max(0.0, (v1070Z4 - 31.0) / (0.15 * 31.0)));
                effW = Math.max(0.25, Math.min(w1011, Math.round((Math.max(0.25, w1011 - 0.00025 * gZ4) + 1e-12) * 10000) / 10000));
            }
            psTiltTag = ` · PS${effW.toFixed(2)}x`;
        }
        else {
            psTiltTag = psGam < 0 ? ' · PS1.2x' : ' · PS0.8x';
        }
    }
    return cFadeTag + rollDampTag + psTiltTag;
}
//# sourceMappingURL=scanner.js.map
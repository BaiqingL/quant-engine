# Hyperliquid UBTC/BTC forward paper cohort

This study models a funded Unit UBTC spot purchase and a native BTC perpetual short using public `/info` responses. Each adverse-cost scenario has its own 5,000 USDC spot wallet and 5,000 USDC derivatives wallet.

The economic policy and Python implementation are pinned before the first decision. The initial spot quantity is planned before execution references arrive. The first-leg callback publishes the spot fill before requesting the hedge book. A failed hedge leaves the acquired spot inventory in the ledger. Subsequent attempts use the remaining exposure and available collateral.

## Running a registered study

Use the frozen implementation directory as `PYTHONPATH` and the registered Python runtime.

```bash
python -m research.hyperliquid_carry.observe --study /absolute/study/directory
```

The directory must contain an immutable `policy.json` with schema `hyperliquid-carry-forward-policy-v1`, an economic-policy pin, implementation code pins, the two wallet allocations, adverse-cost scenarios, source bounds and qualification text. The deployed study registration provides the complete policy. Every invocation verifies those pins, takes an exclusive writer lock, replays immutable events, captures public data and writes an immutable report.

A prospective close instruction records a rationale and a future UTC nanosecond timestamp. The next eligible observation uses fresh perpetual-cover references followed by spot-sale references.

```bash
python -m research.hyperliquid_carry.observe \
  --study /absolute/study/directory \
  --request-close 'Prospectively selected end of the measurement episode' \
  --effective-at-ns FUTURE_UTC_NANOSECONDS
```

## Accounting and qualifications

- Prices use displayed depth VWAP, the selected adverse allowance and outward integer rounding. Spot purchase fees reduce received UBTC. Other fees reduce USDC cash.
- Native funding timestamps determine payment membership. Settlement precedes fills sharing its timestamp. Funding rates preserve their signs.
- Completed same-hour BTC trade-candle ranges provide conditional settlement-oracle envelopes. The policy declares the containment assumption and any extra oracle or payment error allowance. Pending positive funding can supply a finite lower cash bound while its upper bound remains unknown.
- Reports distinguish original quote time from later funding-evidence time. Unresolved historical quotes remain queued for reconciliation. Closing fills remain recordable while funding is pending.
- The baseline uses fixed inventory, hourly observations and a separately recorded prospective close instruction. Holding remains continuous until that instruction takes effect.
- Current contexts have receipt clocks and unknown native source ages. The default operational freshness allowance is five seconds. Each run permits two execution attempts, followed by later scheduled retries.
- New-order modeled notional uses a conservative 10 USDC qualification. Valid larger intents may have smaller partial fills. Subminimum full perpetual covers retain an explicit unresolved reduce-only exception. Spot dust and residual exposure remain visible.
- Historical candle mark envelopes and retained observed mark samples qualify maintenance-margin survival under the stated current schedule and containment assumptions. Earlier adverse samples remain in the report after a recovery.
- UBTC custody, USDT-denominated perpetual economics settling in USDC, fee rounding and displayed-book execution remain model qualifications.

## Regression checks

```bash
python -m unittest discover -s research/hyperliquid_carry/tests -v
```

The tests cover source failure retention, exact funded sizing, signed funding, partial fills, publication failures, restart recovery, source verification and delayed reconciliation.

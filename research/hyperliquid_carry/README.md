# Hyperliquid spot/perpetual forward paper cohorts

This package models a funded spot purchase and a native perpetual short using public `/info` responses. It supports Unit UBTC/BTC, native HYPE/USDC with HYPE perpetuals, and Wagyu XMR1/USDC with XMR perpetuals. Each adverse-cost scenario has separately funded spot and derivatives wallets, with allocations fixed by its registered policy.

The economic policy and Python implementation are pinned before the first decision. The initial spot quantity is planned before execution references arrive. The first-leg callback publishes the spot fill before requesting the hedge book. A failed hedge leaves the acquired spot inventory in the ledger. Subsequent attempts use the remaining exposure and available collateral.

## Running a registered study

Use the frozen implementation directory as `PYTHONPATH` and the registered Python runtime.

```bash
python -m research.hyperliquid_carry.observe --study /absolute/study/directory
```

Prospective code updates pass `--implementation-amendment /absolute/path/to/amendment.json` (`hyperliquid-carry-implementation-amendment-v1`), binding the unchanged economic-policy pin, effective timestamp, canonical source directory, commit SHA and complete `research/**/*.py` file hashes without rewriting prior events or reports.

The directory must contain an immutable `policy.json` with schema `hyperliquid-carry-forward-policy-v1`, an economic-policy pin, implementation code pins, the two wallet allocations, adverse-cost scenarios, source bounds and qualification text. Set `market` to `HYPE` for the HYPE cohort. Policies and journals created before market selection default to BTC. The deployed study registration provides the complete policy. Every invocation verifies those pins and the declared economic-policy market, wallet allocations and cost scenarios, takes an exclusive writer lock, replays immutable events, captures public data and writes an immutable report.

A prospective close instruction records a rationale and a future UTC nanosecond timestamp. The next eligible observation uses fresh perpetual-cover references followed by spot-sale references.

```bash
python -m research.hyperliquid_carry.observe \
  --study /absolute/study/directory \
  --request-close 'Prospectively selected end of the measurement episode' \
  --effective-at-ns FUTURE_UTC_NANOSECONDS
```

## Accounting and qualifications

- Prices use displayed depth VWAP and the selected adverse allowance. BTC uses the registered outward integer rounding. HYPE uses outward native rounding with five significant figures and the per-leg decimal limits. Spot purchase fees reduce received base inventory. Other fees reduce USDC cash.
- Native funding timestamps determine payment membership. Settlement precedes fills sharing its timestamp. Funding rates preserve their signs.
- Completed same-hour perpetual trade-candle ranges for the selected market provide conditional settlement-oracle envelopes. The policy declares the containment assumption and any extra oracle or payment error allowance. Pending positive funding can supply a finite lower cash bound while its upper bound remains unknown.
- Reports distinguish original quote time from later funding-evidence time. Unresolved historical quotes remain queued for reconciliation. Closing fills remain recordable while funding is pending.
- The baseline uses fixed inventory, hourly observations and a separately recorded prospective close instruction. Holding remains continuous until that instruction takes effect.
- Current contexts have receipt clocks and unknown native source ages. The default operational freshness allowance is five seconds. Each run permits two execution attempts, followed by later scheduled retries.
- New-order modeled notional uses a conservative 10 USDC qualification. Valid larger intents may have smaller partial fills. Subminimum full perpetual covers retain an explicit unresolved reduce-only exception. Spot dust and residual exposure remain visible. Valuations also attach `closing_order_qualification` against `minimum_order_notional`, labeling required closing legs below that minimum as `hypothetical_unsupported_close` and rejecting `onlyIsolated` / `strictIsolated` / `noCross` perpetual modes for new risk.
- Historical candle mark envelopes and retained observed mark samples qualify maintenance-margin survival under the stated current schedule and containment assumptions. Earlier adverse samples remain in the report after a recovery.
- UBTC custody, USDT-denominated perpetual economics settling in USDC, fee rounding and displayed-book execution remain model qualifications.
- HYPE uses a USDC-denominated perpetual oracle. Its registered first-tier maintenance fraction is 5% below 20M USDC marked notional. The exploratory HYPE cohort allocates 2,500 USDC to spot and 7,500 USDC to derivative collateral, with returns measured against all 10,000 USDC. Historical selection and conditional execution remain explicit qualifications.

The XMR fixed-inventory configuration uses `market="XMR"` and an explicit version-1 `margin_mode="marked_one_times"`. The pinned economic policy binds that mode, selected leverage one, fees, minimum order, funding uncertainty and mark envelope. Policies with an omitted margin mode use the legacy default. XMR1 spot quantities use 0.01 units and XMR perpetual quantities use 0.001 units. Native margin-table ID5 defines a single tier with 10% maintenance and an unbounded first tier, represented by `null`. XMR perpetuals use USDT numerical oracle prices with USDC settlement. XMR1 wrapper custody and redemption remain qualifications, including its published 2% bridge withdrawal fee. Exchange spot-USDC exits use the displayed orderbook.

## Regression checks

```bash
python -m unittest discover -s research/hyperliquid_carry/tests -v
```

The tests cover source failure retention, exact funded sizing, signed funding, partial fills, publication failures, restart recovery, source verification and delayed reconciliation.

## HYPE allocation-band comparison

A version-2 forward policy registers four alternative portfolios, each funded with 10,000 USDC. The `band50` portfolios start with 5,000 USDC in each wallet. The same-entry `fixed25` controls start with 2,500 USDC in spot and 7,500 USDC in derivatives. Each strategy uses base and stressed adverse execution assumptions. The policy pins each portfolio's allocation, costs and observation offset to the economic registration.

The band strategy targets short marked notional equal to half of conservative marked portfolio value. It holds within the inclusive one-third to two-thirds band. Signals use the preceding completed spot and perpetual CLOSE, financial state one nanosecond before the hour boundary, and funding evidence available when the decision is made. Calls before the registered minute offset skip the signal. Each consumed slot is recorded once. An absolute target becomes eligible at the following hour's registered offset and remains fixed through partial execution.

Increases buy fee-net spot and add a matched short after a funded internal transfer. Withdrawals and new short exposure use current marked one-times requirements. Derivative cash excluding unrealized PnL can be negative while marked equity satisfies those requirements. Reductions cover the short, sell the corresponding freed spot inventory and sweep spot cash to derivatives. Recorded transfers and fills survive later source or publication failures. Smaller partial fills require a currently qualifying order. Fully sourced subminimum rebalancing intentions retire with their residual inventory and outcome retained. A prospective close overrides pending allocation targets.

Internal transfers assume zero cost. Public depth, fee precision, trade-candle oracle envelopes and historical mark envelopes remain conditional. The allocation band was selected after historical inspection. Historical cases exercised reductions. Increasing exposure has synthetic coverage and is included in the prospective comparison. Each report retains pending targets, transfer counts, residual inventory, funding uncertainty and margin qualifications.

A version-3 policy supports the separate two-thirds allocation experiment. Its candidate starts with 6,666.66 USDC in spot and 3,333.34 USDC in derivatives, selects perpetual leverage two, and holds within the inclusive one-half to three-quarters band. Its same-entry control uses the band50 settings. Each portfolio declares its selected leverage and allocation fractions explicitly. New exposure requires marked derivative equity of at least marked notional divided by selected leverage. Withdrawals retain the greater of that requirement and 10% of marked notional. Maintenance margin continues to use the instrument's current tier schedule.

The two-thirds candidate has higher historical carry income and turnover, with a smaller maintenance cushion. All four shorter stressed historical episodes lost money. Its full-window evidence includes one increase and eight reductions. The version-3 insolvency rule permits renewed zero-exposure targets for remaining shorts after a subminimum reduction retires, while preventing additional exposure for the episode.

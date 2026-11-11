# Fixed BTC SMA200 cost band

This exploratory comparison uses one symmetric 80bps band chosen before its outcomes. Both historical periods had already been inspected. Every case starts with 10,000 USDT and charges 80bps per fill plus 5bps adverse prices in base or 25bps in stress.

## Rule

Let `C` be the latest completed daily closing-hour close and `S` the sum of the same 200 completed calendar-day references used by the original evaluator.

- Start in cash.
- Enter from cash when `200000 * C > 1008 * S`.
- Exit from long when `200000 * C < 992 * S`.
- Retain the actual existing position inside the band and at either equality.
- Apply the same band in both cost scenarios. Execute at the original scheduled 01:00 opening-price proxy and liquidate at the fixed terminal 23:00 OPEN.

Transaction-cost models motivate retaining positions inside a no-trade region. The cited models assume specified predictive processes and long/short positions. The SMA200 indicator, long/cash states and 80bps half-band are our exploratory choices. The papers provide no BTC profitability or optimal-width result for this rule. [Optimal Trading with Linear Costs](https://arxiv.org/abs/1203.5957), [Optimal two-parameter portfolio management strategy with transaction costs](https://arxiv.org/abs/2411.07949).

## Retained historical results

Returns include all modeled costs. Drawdowns are daily sampled loss magnitudes. The original SMA comparison also uses 80bps fees.

| Period | Cost | Band return | Original return | Band daily drawdown | Original daily drawdown | Band/original fills |
|---|---|---:|---:|---:|---:|---:|
| 2019–2021 development | Base | +177.31% | +167.94% | 67.87% | 69.57% | 24 / 28 |
| 2019–2021 development | Stress | +164.31% | +153.34% | 68.82% | 70.70% | 24 / 28 |
| 2022–Oct 2026 already-seen period | Base | +163.04% | +157.16% | 32.63% | 34.19% | 24 / 34 |
| 2022–Oct 2026 already-seen period | Stress | +150.71% | +140.25% | 33.57% | 35.49% | 24 / 34 |

The band reduced turnover and modestly improved these four historical comparisons. Development drawdown remains severe. The band lost 29.38% / 31.47% in 2021 and 10.27% / 11.87% in 2025 under base / stress. Removing the largest development roundtrip multiplicatively leaves a 30.60% / 33.58% loss, a hindsight concentration diagnostic. Buy-and-hold earned 1130.30% / 1125.39% in development and 63.41% / 62.76% in the later period. Cash earned zero throughout.

Both-period mandatory coverage passed with the previously frozen execution-only minute reference. Original unamended coverage still fails. Development retains 47 unknown held-hour marks and 19 known-cash gaps for the band. The later period retains two unknown held-hour marks. Daily endpoints are complete, while hourly gaps and within-hour moves limit path-risk conclusions.

These are Binance BTCUSDT historical price proxies with a Kraken planning fee assumption. Kraken market, quote currency, observation timing and execution feasibility require their own evidence. The registered Kraken paper study uses its separately frozen source snapshot. This result is a fixed exploratory improvement with selection bias and single-asset concentration.

## Verification and reproduction

Thirteen candidate tests and 65 existing BTC tests passed. Two independent reviewers checked exact Fraction boundaries, retained state, funded arithmetic and original behavior. Before candidate evaluation, all 12 original 10bps result dictionaries matched the retained report exactly. The four 80bps original-SMA cases also matched the prior analytical cost diagnostic across 36 endpoint, drawdown, annual and inventory checks within `1e-35` absolute precision.

An independent reconstruction from the retained raw daily closes then checked 5,722 exact Fraction signals, 96 fills and 29,330 numeric fields using a separate 100-digit funded ledger. All differences were below `1e-38`. [Independent reconciliation](/home/seed/.codex/visualizations/2026/11/08/01a1bc70-6841-7ad3-8e86-a336e606f882/btc_cost_band_independent_actual_reconciliation_20261111.json).

The compact summary contains all four models, annual returns, source gaps, fees, exposure and review hashes. The full report contains every signal, fill, daily mark and weekly interval. [Summary](/home/seed/defi-copy-trader/research/btc_cost_band/results_summary.json), [full report](/home/seed/.codex/visualizations/2026/11/08/01a1bc70-6841-7ad3-8e86-a336e606f882/defi-btc-sma200-cost-band-exploratory-results-20261111.json), [source freeze](/home/seed/.codex/visualizations/2026/11/08/01a1bc70-6841-7ad3-8e86-a336e606f882/defi-btc-sma200-cost-band-source-freeze-20261111.json).

Full report SHA256 is `dcf2cf7149dc39612990004f28499189ea90010574fbc70116fe43a3200e7d22`. Source freeze SHA256 is `274ee1544774d840d31a7218a7544db46d678753334fa87912464ed2e5052354`.

From the repository root, use a fresh output path because the evaluator creates its output exclusively.

```sh
python3 -m research.btc_cost_band.backtest evaluate \
  --freeze /home/seed/.codex/visualizations/2026/11/08/01a1bc70-6841-7ad3-8e86-a336e606f882/defi-btc-sma200-cost-band-source-freeze-20261111.json \
  --output /tmp/btc-cost-band-reproduction.json
```

The original historical evaluator source is retained at commit `05574607047802c0aa6055a263a7a82336a401c7`. Its hash and extraction command are recorded in the frozen candidate registration. The current optional callback receives only detached completed-close evidence and actual existing position state. Default policy behavior is covered by the exact retained-output comparison.

# Kraken perpetual research

This package captures public BTCUSD and PF_XBTUSD observations and provides exact
paper accounting for USD-funded long positions and matched spot/perpetual carry.
Prices and balances use USD, quantities use BTC, and event timestamps use integer
UTC nanoseconds.

## Public observations

Capture the book, ticker and historical funding into a new directory beneath an
existing parent. Each invocation writes raw responses, HTTP headers, request
clocks, checksums, parsing results and a final manifest.

```sh
python3 -m research.kraken_perpetual_paper.capture \
  --output /tmp/kraken-perpetual-observation --funding
```

The `--funding` option includes the full historical funding response with a 4 MiB
limit. Omitting it captures the book and ticker. Reusing an existing directory
fails before collection. An interrupted capture retains its written evidence.
A subsequent invocation can use a new directory.

The manifest's `qualified` field summarizes HTTP completion, parsing and server
clock checks. Displayed liquidity and market-event age retain their observation
limitations. A request spanning an hour boundary leaves the ticker's effective
funding hour ambiguous. Historical rows carry explicit effective-hour timestamps,
and their missing intervals remain visible. The ticker's predicted funding is
recorded separately from its current funding. These field meanings follow the
exchange schemas. [Ticker documentation](https://docs.kraken.com/api-reference/market-data/get-ticker-by-symbol.md)
[Historical funding documentation](https://docs.kraken.com/api-reference/historical-funding-rates/historical-funding-rates.md)

## Paired observations

Capture adjacent spot and perpetual books, spot metadata, response clocks and
the perpetual ticker. Include historical funding with `--funding`.

```sh
python3 -m research.kraken_perpetual_paper.paired_capture \
  --output /tmp/kraken-paired-observation --funding
```

Optional `--mark-from-epoch` and `--mark-to-epoch` arguments request an inclusive
window of hourly perpetual mark candles. Both values use hour-aligned UTC epoch
seconds, with at most 500 hour starts. The capture retains missing hours,
pagination and uncommitted candles. Response qualification and candle coverage
have separate fields. Spot book level timestamps describe individual updates.
HTTP Date provides a one-second response-generation interval. Sequential REST
books retain their measured timing gap and asynchronous execution assumption.

## Accounting

`ledger.py` uses immutable state and `Fraction` inputs. Entries use 0.0001 BTC
lots and include fees in affordable sizing. Each modeled portfolio supplies its
own prior 30-day trading volume. The fee table is the public November 11, 2026
schedule and remains an explicit modeling assumption. [Kraken fees](https://www.kraken.com/pro/fees)

For a long position, a funding interval contributes
`-quantity_btc * absolute_usd_per_btc_hour * elapsed_ns / HOUR_NS`.
Settle each crossed funding hour in sequence before closing. The position's
accrual cursor makes a repeated endpoint a zero-cashflow operation. A missing
required rate raises `MissingFundingRate` and preserves the input state.
Fixed BTC units can produce leverage above one after funding debits.

Margin calculations accept the caller's entry-notional requirement. For a
partially held candle, pass `low_attained_while_held=False` when the low's timing
is unknown. The result retains that uncertainty in its headroom bounds.

`carry.py` provides immutable paired wallets and exact book-depth VWAPs. Entry
selects the largest common 0.0001 BTC lot that fits the spot wallet and the short's
funded and marked one-times leverage constraints. Positive funding credits the
short. Closing quotes validate both complete legs before returning a flat model
state. Short margin envelopes use the hourly HIGH, with explicit qualification
for a partially held candle. Default spot/perpetual taker fees are 80/5 bps.

## Prospective carry observations

`observe.py` records a fixed-quantity cohort from its first eligible capture
after a frozen policy. Each cost scenario has separate $5,000 spot and $5,000
derivatives wallets. The policy pins implementation files, fees, execution
allowances, margin assumptions and source-clock bounds.

```sh
python3 -m research.kraken_perpetual_paper.observe \
  --directory /path/to/new-study \
  --policy /path/to/frozen-policy.json \
  --policy-sha256 POLICY_SHA256
```

Each invocation holds the study's exclusive writer lock, captures current books
and funding, and publishes an immutable report. The first successful daily
funding capture supplies the canonical history. Current-hour ticker observations
cover subsequent invocations. Missing held funding triggers a fresh history
request. A 48-hour completed mark window supports margin checks between
observations. Older gaps use bounded 500-hour recovery requests, with daily
retries for unresolved previously requested hours. Funding revisions produce
explicit conflicts and leave the affected rate unknown. Completed mark revisions
retain every published OHLC version. The margin interval spans the lower and
upper bounds of every version, with separate endpoint ranges. Clearance requires
every version to clear; a breach requires every version to establish it. These
bounds assume one retained published version describes the held interval. A
missing required funding hour leaves the financial ledger at its known prefix.

Reports rebuild from retained captures and the fixed entry. They include current
cash-liquidation wealth with closing costs, funding cashflows, completed-hour
margin bounds and sampled current-hour margin. A confirmed primary margin
threshold leaves the liquidation outcome unresolved. Retained observations keep
an earlier breach visible after prices recover. The cohort remains open.
A future exit requires a prospectively recorded policy amendment and execution
handling. All checkpoints remain available for evaluation.

An existing cohort can receive a pinned observer correction using
`--implementation-amendment PATH --implementation-amendment-sha256 SHA256`.
The `kraken-carry-implementation-amendment-v1` document binds the original
`policy_sha256`, immutable `entry_sha256`, `created_wall_ns`, a `reason`, and the
complete replacement `code_pins` map. Only `observe.py` may differ. The ledger,
source collectors, economic assumptions, original policy and entry remain pinned.
The study records the amendment immutably and requires it on subsequent runs.
Publish the corrected source in a separate frozen runtime and retain original
reports. Each new report identifies its recorded amendment.

Later observer corrections extend the current amendment with
`previous_amendment_sha256` and `previous_record_sha256`, binding both its external
document hash and its recorded local bytes. Successors have strictly increasing
creation times and are retained under `implementation-amendments/SHA256.json`.
Amendments cannot predate the fixed entry. The observer validates captures, clocks
and the complete amendment chain before publishing new policy or amendment state.
Rollback, forks and omitted successors fail before a new capture.

If a retained candle HIGH disagrees with the partial-hour entry mark, the report
keeps the inconsistency explicit. Its opening and closing marks still supply
independent endpoint headroom bounds. A threshold reached across all retained
endpoint candidates remains visible after subsequent funding or price recovery.

The trailing 30 completed UTC days provide a funding forecast and cost-recovery
diagnostic. These estimates assume future funding, basis and execution costs
follow the declared scenario. Historical missing-rate cap intervals retain
their source qualifications. This lookback is a forecasting parameter.

## Validation

```sh
python3 -B -m unittest discover -s research/kraken_perpetual_paper/tests -v
```

Tests cover exact partial-hour funding, duplicate settlement, missing rates,
lot sizing, fee windows, margin bounds, public parsing, response limits and
capture publication. Paired tests cover depth, wallet chronology, atomic
publication, restart recovery, source conflicts and fixed-entry replay.
Historical parity checks compare the ledgers with the independently audited
SMA200 and matched carry research cases.

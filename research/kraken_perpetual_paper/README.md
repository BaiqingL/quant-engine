# Kraken perpetual research

This package captures public PF_XBTUSD observations and provides exact paper
accounting for a USD-funded long position. Prices and balances use USD, quantities
use BTC, and event timestamps use integer UTC nanoseconds.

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

## Validation

```sh
python3 -B -m unittest discover -s research/kraken_perpetual_paper/tests -v
```

Tests cover exact partial-hour funding, duplicate settlement, missing rates,
lot sizing, fee windows, margin bounds, public parsing, response limits and
capture publication. Historical parity checks compare the ledger with the
independently audited SMA200 research cases.

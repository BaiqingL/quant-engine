# Kraken paper-study components

These components prepare the fixed BTC SMA200 hypothesis for a future Kraken
BTC/USD paper study. No study is active, no new market data was collected for
this implementation, and no new strategy return was calculated. The prior
Kraken source probe remains failed. Its source, plans and evidence are unchanged.

`lifecycle.py` separates a planned observation cutoff from a later emergency
deadline with a finite cleanup reserve. A late handshake cannot extend an
explicit absolute monotonic cutoff. Returned messages are retained, including
post-cutoff or uncertain records; these are ineligible or unknown rather than
silently discarded. The receipt's `before` clock precedes `recv`; its `after`
clock is an upper bound after encoding, hashing and retention, not a precise
network-arrival or receive-return timestamp.

Connection creation is injected. The optional public factory is lazy, pins
`websockets==17.4`, disables proxies/redirects/retries and uses the supported
context lifecycle. Failed context entry, TLS setup or exit triggers abort of
known owned sockets. Close success requires explicit Close-frame evidence;
returning from the library's `close()` is insufficient. The independent review
fixed two resource-ownership gaps after context entry and before the WebSocket
connection object existed. Tests establish the covered ownership paths, not
atomic cleanup inside every possible interrupted Python/C allocation or live
network reliability.

Lifecycle receipts are memory-only (`durable=false`, `source_validated=false`).
There is no CLI, scheduler, journal or automatic connection. Omitting the
absolute cutoff selects an explicitly labeled relative component-test mode.
The factory's `snapshot=true` trade subscription also differs from the proposed
study's `snapshot=false`; a registered adapter must bind those choices before
collection. No application receive or cleanup drain begins after the cutoff.
If backpressure prevents a clean close, the result remains failed.

`native_daily.py` accepts one supplied REST body per scheduled day. It requires
the exact previous 200 UTC calendar days, excludes the final uncommitted array
row, and checks required OHLC/VWAP/activity fields. Missing days are never filled
from older rows or prior responses. First evidence is retained; conflicting
revisions and invalid first observations cannot be repaired by preferred later
values. The strict `200 * latest > sum` calculation is exact, including equality
and small differences below ordinary ledger precision.

The component's returned value is a candidate, not a live decision: supplied
clocks remain unverified, `decision_committed=false`, and
`contemporaneous_validation=false`. Its [component protocol](native_daily_protocol.json)
was frozen before implementation output checks; earlier drafts remain archived.
A future adapter must preserve raw inputs and acknowledge durable decisions
before the registered deadline and execution reference.

All **52 component tests** pass: 36 lifecycle and 16 native-daily tests. An
independent Fraction-based oracle reconciled **23 fabricated scenarios, 43 calls
and 120,200 fields**, plus bounds and detached-state checks. Initial independent
comparison failures were confined to an assertion that incorrectly expected a
revision to overwrite the first observation's error; the expectations and
implementation stayed unchanged. The [validation summary](validation_summary.json)
links the source pins, original failures, corrections and final reviews.
The final interruption review also verifies that possible message loss remains
flagged after non-alarm exceptions and subsequent cleanup failures.

```sh
/tmp/defi-kraken-probe-py313-20261110/bin/python -m unittest discover \
  -s research/kraken_paper/tests -v
```

The [paper-study draft](paper_study_draft.json) is unregistered and inactive. It
proposes one fixed daily REST chain, bounded execution windows, six dependent
control/cost portfolios and 90 calendar days. Its Kraken-specific trade rule
excludes timestamp-confirmed pre-window backlog before consuming the first live
candidate in wire order. Price and size never determine selection. This new
convention does not alter the earlier Binance protocol or its results.

The [evidence review](evidence_requirements.json) explains the limits: all cash
is zero profit; one profitable holding is one paper episode; six portfolios are
not six independent replications. A positive result under both proposed costs
would pass only the declared limited screen. No annualized short-sample Sharpe,
new trade-count threshold or extension until profitable is added.

The remaining work is the scheduled collector, immutable raw/event journal,
durable decision acknowledgments, clock qualification, registered study dates,
execution observation adapter and independent funded accounting. Source
admission, applicable account fees, accepted lot rounding and actual fills are
unverified. Further generic features do not substitute for the forward evidence
needed to evaluate the trading hypothesis.

Primary source semantics: [REST OHLC](https://docs.kraken.com/api-reference/market-data/get-ohlc-data),
[WebSocket trades](https://docs.kraken.com/exchange/api-reference/spot-websocket-v2/trade),
[current public fees](https://support.kraken.com/articles/cross-platform-fee-tier-changes).

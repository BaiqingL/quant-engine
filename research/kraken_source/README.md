# Kraken BTC/USD source feasibility

This isolated capture checks a different venue and USD cash pair. It does not
reuse Binance BTCUSDT profitability results or run any strategy calculation.

The one authorized capture under [capture_plan_v2.json](capture_plan_v2.json)
has finished **FAILED: `websocket_capture_deadline`**. Do not rerun it. The active
v2 plan hash is `19289e2fe379f22765dd7e13dfc83c4f98082000321b0662726f2dc4d15a9006`;
the earlier [v1 plan](capture_plan.json) remains preserved. Capture source, tests,
and plans are frozen.

The hard alarm may have interrupted processing after a message was dequeued but
before it was recorded. Retained byte integrity and successful subscriptions do
not prove that no message was lost. The recorded close code was 1006. This is
failed evidence, not a completed source-validation or paper-study run. Offline
inspection of retained facts cannot override that failure or authorize another
request.

The [results summary](results_summary.json) links the immutable capture, source
freezes, independent reviews and test log. All 3,355 retained book checksums and
the required 200 daily / 48 recent hourly intervals passed independent checks;
these are partial-source facts, with source admission still false.

`capture.py` fixes four anonymous GETs and one 30-second public WebSocket session
with three subscriptions. All requests are serial, with no proxy, redirect,
retry, reconnect, credentials, or orders. The 120-second network/work budget,
10-second request/handshake limits, 512-KiB REST bodies (64 KiB on errors),
2-MiB WebSocket message limit, 8-MiB captured payload limit, and 10,000-message
limit are fixed. Final evidence persistence runs after network deadlines expire.
Transport headers/framing and the library's bounded receive buffer are additional
to application payload limits; the limits do not claim to count TLS wire bytes.

Output creation is exclusive. Raw REST bodies and concatenated WebSocket message
payloads are preserved with SHA256 hashes and local before/after clocks. Message
offsets locate each payload. WebSocket timestamps surround application dequeue;
they are not exact physical socket-arrival timestamps. The pinned library may
reject an oversized handshake/body or message before exposing its full bytes;
such failures are recorded, and no second route is attempted.

Only JSON/REST error and subscription/symbol schemas are checked during capture.
`transport_capture_complete_pending_offline_audit` is deliberately not a source
validation result. Independently verify candle coverage, book checksums, source
clocks, live activity and metadata afterward. Preserve fee conflicts without
selecting a favorable rate. Snapshot trades are distinct from new updates.

Daily REST warmup cannot reproduce the old 200-closing-hour activity gate: Kraken
limits hourly OHLC to 720 recent rows. Any study needs its own frozen quality gate,
future start and public-fee assumption. The current published base spot taker
rate is 0.80%; account fees and trading eligibility remain unverified.

There are **38 synthetic tests: 23 capture tests and 15 offline validator tests**.
They block external socket creation and include the official Kraken CRC32
example, decimal precision, incomplete response preservation, interruption
regressions, clock bounds, fee conflicts and mandatory rejection of failed
captures:

```sh
/tmp/defi-kraken-probe-py313-20261110/bin/python -m unittest research.kraken_source.tests.test_capture research.kraken_source.tests.test_validate -v
```

Runtime requires Python >=3.11 and exactly `websockets==17.4`. The temporary
Python 3.13 environment above was installed from official PyPI for source/test
review. The actual CLI also requires an explicit matching reviewed-source hash.

The frozen run emitted a websockets 17.4 warning about legacy/context-manager
connection use. The version pin does not remove that compatibility warning, and
the warning does not explain away the failed capture. Any future adapter change
requires a separate review and freeze; do not edit this capture to reinterpret
its outcome.

The separate [offline validator](validate.py) performs no network requests. It
rejects a failed capture before candle or book evaluation, keeping
`source_feasibility_passed=false`. Run it with the pinned v2 plan and a fresh
output file (the example output path must be replaced):

```sh
/tmp/defi-kraken-probe-py313-20261110/bin/python -m research.kraken_source.validate \
  --capture /home/seed/.codex/visualizations/2026/11/08/01a1bc70-6841-7ad3-8e86-a336e606f882/defi-kraken-btcusd-feasibility-capture-v2-20261110 \
  --plan research/kraken_source/capture_plan_v2.json \
  --expected-plan-sha256 19289e2fe379f22765dd7e13dfc83c4f98082000321b0662726f2dc4d15a9006 \
  --output /absolute/path/to/new-audit.json
```

For a complete capture, missing any required recent hourly interval makes the
audit inconclusive. Public fee conflicts remain unresolved, with no effective
fee selected. Integer-second server-clock uncertainty is compared with local
request bounds; exchange-to-dequeue differences include skew and buffering and
are not measured network latency.

[next_experiment_proposal.json](next_experiment_proposal.json) is a separate,
unregistered, inactive proposal. It grants no permission for another capture or
strategy evaluation.

Primary references: [REST public access](https://support.kraken.com/articles/360000919986-public-endpoint-examples-you-can-try-them-directly-in-a-web-browser-),
[OHLC limits](https://docs.kraken.com/api-reference/market-data/get-ohlc-data),
[public WebSocket](https://docs.kraken.com/exchange/guides/websockets/introduction),
[book checksum](https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2),
[current public fees](https://www.kraken.com/pro/fees).

# Forward cost-band comparison

The fixed comparison begins November 12, 2026 at 00:00 UTC and uses 89 daily
windows through February 8, 2027. Its shared terminal reference is February 8
at 23:00 UTC. Each of eight dependent models starts with 10,000 USD. The four
policies are SMA200 with a symmetric 80 bps band, ordinary SMA200, buy-and-hold
and cash, each evaluated with 80 bps fees and 5 or 25 bps adverse execution.

The band enters above 1.008 times SMA200 and exits below 0.992 times SMA200.
Equality and values inside the band retain the actual funded position.
Missing required decisions or execution references make the affected model
permanently unresolved. Source coverage is reported separately.

This offline replay reads an intact, validated snapshot of the existing Kraken
collector. It replays original native OHLC bodies and receipt clocks, verifies
the daily decision acknowledgement chain, and reuses the originally selected
trade reference. Earlier observations remain available for the 200-day reference
history. Financial events before November 12 are excluded from every model.

The report records source acknowledgements separately from its actual computation
time. The prospectively specified rule is evaluated from timely captured evidence.
Source admission and contemporaneous validation remain false. Prices support the
registered funded paper proxy. Account commissions and executable fills remain
unverified.

## Run an offline report

Use a validated evidence copy or a closed store. The active collector holds an
exclusive lock. Snapshot preparation and service lifecycle are handled outside
this component.

```sh
python3 -m research.btc_cost_band_forward.forward \
  --snapshot /absolute/path/to/validated-evidence \
  --freeze /absolute/path/to/source-freeze.json \
  --as-of-ns 1794441600000000000 \
  --output /absolute/path/to/new-report.json
```

The output path must be new. Any available prefix can be reported. A prestart
report preserves its actual as-of clock and shows eight pending models. Full
terminal return requires a known terminal balance. Daily samples retain unknown
and pending states.

The separate source freeze uses schema `btc-cost-band-forward-source-freeze-v1`
and contains `registration_sha256`, the exact `source_hashes()` mapping,
`independent_review_passed=true`, `synthetic_tests_passed=true` and a
`frozen_at_ns` strictly before the November 12 start. The fixed definition is
`forward_registration.json`.

A source freeze may additionally bind `collector_source_amendment_path` and
`collector_source_amendment_sha256`. Both are checked together, and the report
carries the verified amendment hash. Earlier snapshots can use a freeze without
these fields. An amendment preserves the recorded failures of earlier jobs.

The separately versioned `accounting_recovery_amendment.json` permits an original
selected reference to support accounting when its timely durability is proved
and final reporting failed. Completed reports retain priority. Each recovered
reference carries failed source coverage and an audit identifying either its
retained exact acknowledgement or conservative storage-owned completion bound.
Proof rows use the existing append-clock as-of filter and are validated offline.
The original November 12 start, 89-day horizon, February 8 terminal, signal and
cost definition remain fixed. Using this accounting amendment requires a new
source-freeze version that pins the helper, amendment and updated adapter.

## Synthetic verification

```sh
python3 -B -m unittest discover -s research/btc_cost_band_forward/tests -v
```

Tests cover source and acknowledgement joins, first-evidence revisions, exact
native Decimal thresholds, funded state, permanent unresolved states, same-start
controls, prestart reports, the 89-day terminal, and source-freeze checks.

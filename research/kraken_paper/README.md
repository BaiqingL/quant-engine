# Kraken paper-study worker

This package implements one fixed 90-calendar-day BTC/USD paper experiment:
SMA200, buy-and-hold and cash, each under base and stress costs. Every model
starts with $10,000. The assumptions remain 80 bps per fill plus 5/25 bps of
adverse price movement, retained units between cash/long transitions, and no
leverage. These are funded trade-price proxies, not verified account fees,
lot-rounded orders or executable quote fills.

The [dated November 11 study](../kraken_studies/20261111/README.md) uses an
isolated source snapshot. Its first execution job exhausted the original
metadata allowance after retaining a candidate and before final reporting.
The incomplete job remains in the evidence history. The reviewed storage
amendment supports larger, explicitly declared future claims and reserves
capacity for final reports. Collection remains `unverified_external` with
`source_admission=false`.

## Flow

`worker.py` connects the UTC scheduler, `http.py`, `lifecycle.py`, the native
daily decider, `execution.py`, `storage.py` and `ledger.py`. The complete path
is tested with synthetic messages, clocks and real temporary evidence files.

- Each day has one REST job at 00:00:05 UTC: Time, AssetPairs, then native daily
  OHLC, at most three requests. HTTP has fixed deadlines and byte limits,
  preserves partial bodies, and rejects inconsistent Content-Length. No
  redirects, retries, ambient proxies, credentials or account endpoints exist.
- The signal requires exactly the prior 200 calendar days, excludes the final
  uncommitted row, and uses exact `200 * latest > sum`; equality is cash.
  Missing, inactive, invalid or revised required days reject the decision.
  First source evidence survives restarts; missing decisions are never repaired.
- Each execution connection starts at 00:58:45. It needs matching metadata,
  acknowledgements, a CRC-valid book and a durable arm in [00:59,01:00).
  In [01:00,01:01), the first eligible live trade consumes the candidate in
  wire order before its price/size is inspected. No later replacement is allowed.
  The final day adds a fixed 23:00 terminal window.
- Raw inputs are fsynced before interpretation. Decisions, arms and references
  have durable acknowledgement links that must finish before their respective
  deadlines. Final report acknowledgements are linked by a job completion
  record. The accounting recovery amendment also admits an earlier original
  reference whose timely durability is independently proved from retained
  evidence when final reporting was interrupted.
- Every scheduled job is claimed once. Late, failed and interrupted jobs stay
  consumed. A clock discontinuity poisons the process monitor. Restart loses
  that day's clock qualification; it cannot create an extra Time request or
  recover a missed execution window.

All exact schedules, clock conventions and local storage deadlines are in
[worker_protocol.json](worker_protocol.json). A one-second job start allowance
is fixed. Observation ends at C; emergency cleanup ends at E=C+5s. The separate
A=E+2s allowance is exclusively for local archive/report persistence, including
the completion link. It never extends observation, candidate selection or
financial eligibility. Failed cleanup remains failed coverage.

## Evidence and accounting

The evidence directory has an exclusive writer lock, immutable raw files and a
hash-chained journal. Limits are 4 GiB per study and 16 MiB raw per job.
Legacy claims retain their 8 MiB metadata allowance. Amended worker claims
declare 64 MiB metadata, including reserved finalization capacity and a
separate terminal-status allowance. The original header and consumed claims
remain intact. Failed writes poison the writer; truncated/orphaned evidence is never
repaired. Opening, reporting and replaying validate the whole chain and all raw
hashes. Ordinary writes check fixed identities, directory/journal stamps and the
current blob, avoiding a growing scan of old blobs on every message. Unrelated
historical content changes are detected on read or full validation; hashes do
not protect against an adversary controlling the filesystem.

The ledger separates missing source evidence from known cash. An unresolved
required transition remains unresolved; later prices cannot repair it. Held
positions with missing/revised daily marks remain unknown, and adjacent returns
never bridge those gaps. There are 89 ordinary daily marks, initial capital and
the fixed terminal modeled liquidation. A late first mark is labeled late;
activity-only revisions invalidate it even when the close is unchanged.

A valid trade price with a stale or missing book-age audit can support the
price-proxy calculation while failing source coverage. Displayed quantities,
book checksums and public metadata never guarantee actual fills. All six
portfolios are dependent controls, not six independent replications. One
profitable holding would be one paper episode, not proof of repeatable profit.
See [evidence_requirements.json](evidence_requirements.json).

## Validation and operation

Run the offline tests with Python 3.13 and the pinned WebSocket dependency:

```sh
/tmp/defi-kraken-probe-py313-20261110/bin/python -m unittest discover \
  -s research/kraken_paper/tests -v
```

The independent ledger comparison matched 1,080 fields across 12 fabricated
scenarios and 72 models against Fraction calculations frozen before implementation
outputs. Component tests also cover malformed messages, CRC/order failures,
partial HTTP bodies, storage interruptions, clock faults, restart behavior,
late persistence and the full synthetic worker path. Synthetic storage timings
improved from 1.19s to 0.09s for the same 800 blob/event pairs after removing
quadratic historical-inventory scans; this is not a live throughput guarantee.

`cli.py` provides offline registration and reporting and an explicit public-data
run command. Registration freezes future dates, source/test/protocol hashes and
runtime versions. Registering or reporting never connects to a service; running
requires `--collect-public-data`. Use `python -m research.kraken_paper.cli --help`
for arguments. A source amendment explicitly binds the original registration
hash to a reviewed replacement source inventory. Pass `--source-amendment` to
run or report with that inventory. Runtime, schedule and evidence-header
bindings continue to be checked against the original registration.

The original [component validation](validation_summary.json) preserves the
pre-integration lifecycle/native review. The separate worker validation receipt
records the integration tests, independent reviews and preserved failures. The
[original draft](paper_study_draft.json) remains unchanged as development history;
worker protocol clarifications govern the new adapter, including separate book
coverage and price validity, archive deadlines and report completion evidence.

The versioned [accounting recovery amendment](accounting_recovery_amendment.json)
preserves completed-report priority and adds a narrowly validated fallback for
the original selected reference. Recovery replays the raw prefix and checks the
daily attempt, source clocks, arm and reference links. Its audit distinguishes
an exact retained acknowledgement from a conservative storage-owned completion
bound. Proof rows use the journal's append-clock as-of filter and are checked
offline. Every recovered reference retains failed source coverage.

Primary source semantics: [REST OHLC](https://docs.kraken.com/api-reference/market-data/get-ohlc-data),
[WebSocket trades](https://docs.kraken.com/exchange/api-reference/spot-websocket-v2/trade),
[book checksums](https://docs.kraken.com/exchange/guides/websockets/book-checksum-v2),
[public fee assumption](https://support.kraken.com/articles/cross-platform-fee-tier-changes).

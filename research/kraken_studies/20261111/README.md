# Registered Kraken BTC/USD forward observation

Frozen before the first scheduled request. Source commit `247958c` is copied to a separate read-only directory; the application trading process is not changed.

- Start: 2026-11-11 00:00 UTC. First public request: 00:00:05.
- Fixed terminal reference: 2027-02-08 23:00–23:01 UTC. End exclusive: 2027-02-09 00:00 UTC.
- The operational checkpoint is 2026-12-11 02:00 UTC, S+30 days+2 hours; it may include31 daily execution windows. Final reporting uses the fixed endpoint.
- $10,000 per simulated model; SMA200, buy-and-hold and cash, each with80bps fees and5/25bps adverse prices. No orders, credentials, leverage, retries or parameter changes.

`registration.json` contains the exact source/test/protocol and runtime pins; `launch.json` binds the scope, isolated paths and reviewed service/checkpoint scripts. The interpretation memo preserves the existing profit screen and its limits. Evidence remains unverified and no profitability is claimed. Reporting cannot silently revive a failed process, and missing jobs remain missing.

The copied runtime still depends on system Python and libraries. Boot/checkpoint restarts revalidate the registration and preserve every consumed claim. The prior failed v2 source probe is unchanged.

## First window and recovery

The November 11 daily decision completed successfully. The first execution
connection retained a validated and acknowledged reference at 01:00:00 UTC.
At 01:00:47 UTC the original 8 MiB metadata allowance was exhausted before
the final execution report. The original report recorded unresolved execution
state for the invested-policy models. The failed job and its raw evidence are
preserved in [the failure receipt](first_window_failure.json).

The source amendment binds reviewed replacement code to the original dated
registration. Future claims declare larger metadata capacity and reserve
space for final reports and terminal status. The worker continues with the
next scheduled job after verifying the existing journal.

The accounting recovery amendment adds a read-only proof of the originally
selected reference when final reporting was interrupted. Recovery requires
the native daily attempt, qualified clock and instrument metadata, raw
execution prefix, matching observer events, and timely durable reference
links. Completed execution reports retain priority. A retained exact receipt
or an explicitly identified conservative completion bound establishes the
link timing. Recovered references retain failed source coverage.

Daily offline reports run at 02:00 UTC from November 12 through February 7.
The December 11 fixed checkpoint owns that date. Each planned reporting stop
resumes the same healthy worker after reporting, including report errors.
February 8 has no morning restart because the final 23:00 observation needs
that day's midnight clock qualification. Reports add no market requests.

The [cost-band forward comparison](../../btc_cost_band_forward/README.md)
starts November 12 UTC with eight separate $10,000 paper models. It compares
the fixed 80 bps SMA200 band, original SMA200, buy-and-hold and cash under
both cost scenarios using the same collected observations. Its 89-day period
ends at the original February 8 terminal window. Derived decisions retain
their source-evidence and offline-computation timestamps.

## Current-volume fee reporting

The fee-reporting service checks completed checkpoint receipts every five
minutes. It runs the registered current-volume fee replay against each
receipt's hash-bound forward report and writes a fee report with a completion
receipt. Each simulated account funds its own orders and accumulates its own
rolling 30-day volume.

The consumer retains source coverage, unresolved states, checkpoint outcomes,
and the original report's observation time. Its calculation time is recorded
separately. Interrupted publication is recoverable, and matching reruns retain
the existing result. The service uses the pinned Python runtime and a separate
source copy under `source-fees-20261111`.

The fee registration declares its volume-only schedule and assumptions,
including its omission of balance-based discounts. The timer also processes
completed reports after a missed invocation.

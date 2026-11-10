# Registered Kraken BTC/USD forward observation

Frozen before the first scheduled request. Source commit `247958c` is copied to a separate read-only directory; the application trading process is not changed.

- Start: 2026-11-11 00:00 UTC. First public request: 00:00:05.
- Fixed terminal reference: 2027-02-08 23:00–23:01 UTC. End exclusive: 2027-02-09 00:00 UTC.
- The operational checkpoint is 2026-12-11 02:00 UTC, S+30 days+2 hours; it may include31 daily execution windows. Final reporting uses the fixed endpoint.
- $10,000 per simulated model; SMA200, buy-and-hold and cash, each with80bps fees and5/25bps adverse prices. No orders, credentials, leverage, retries or parameter changes.

`registration.json` contains the exact source/test/protocol and runtime pins; `launch.json` binds the scope, isolated paths and reviewed service/checkpoint scripts. The interpretation memo preserves the existing profit screen and its limits. Evidence remains unverified and no profitability is claimed. Reporting cannot silently revive a failed process, and missing jobs remain missing.

The copied runtime still depends on system Python and libraries. Boot/checkpoint restarts revalidate the registration and preserve every consumed claim. The prior failed v2 source probe is unchanged.

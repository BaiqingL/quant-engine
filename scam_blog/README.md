# Scam Blog Post: The "600-SOL PumpSwap" Serial Rug-Pull Syndicate

This directory contains the publication-ready technical blog post (`index.md`, with Hugo/Astro-compatible YAML frontmatter) detailing our on-chain forensic investigation and Rust HFT counter-engineering against the **"600-SOL PumpSwap" Serial Rug-Pull Syndicate**.

## Files

- [`index.md`](./index.md) — Full long-form technical post written in first-person systems/microstructure style, covering:
  1. **The `ZELDA` Incident (`Slot 465,624,150`):** How our sub-slot Rust HFT engine bought `$56.24` of `ZELDA` (`1wo4sTf7xWmHkJvC7FSd5itwxPzSGcLc4a5c8S4NQvo`), took `+$2.61` profit on 60% of the position at `+8.5%`, and caught a single-slot `-84.7%` LP-withdrawal cliff on the `$22.50` runner.
  2. **Slot-by-Slot Forensic Trace:** Complete transaction signatures (`CreatePool` `2EvNyyuV7JYL...`, `CreateLookupTable` `5tp6PKvCoZMN...`, 1,873 wash swaps for `$735,761` volume, and `Withdraw` rug `6rZMGDabUmf2...` draining `751.3164 SOL` down to `1 lamport`).
  3. **The 5-Stage Automated State Machine & 28-Cycle Ledger:** How a revolving `~1,100–1,175 SOL` (`~$105k–$112.6k`) bankroll executed 28 consecutive rug-pull cycles in 15.5 hours, automatically skimming `~75 SOL` (`~$7,000`) to a cold treasury whenever the bankroll hit `~1,175 SOL`.
  4. **The Fixed Sybil Fingerprint:** How the syndicate reuses the exact same 21 fixed Type-A wash-trading wallets (`DhWiyZvAzCGupJHZfyWswjvufQic2MawPVadAQd14QBZ`, `5YxQFdt3Tr9zJLvkFccqXVUwhdTWJQc1fFg2YPbxvxeD`, `62qc2CNXwrYqQScmEdiZFFAnJR262PxWEuNQtxfafNgV`, `8N3GDaZ2iwN65oxVatKTLPNooAVUJTbfiVJ1ahyqwjSk`, etc.) across every rotated deployer.
  5. **Unit Economics (`~$8.0M/Year` Run-Rate):** Breakdown of gross WSOL extracted vs. protocol fee burn and why owning 100% of the unlocked LP rebates the `20 bps` LP fee on synthetic wash volume upon withdrawal, netting `+153.44 SOL` (`~$14,270 USD`) in 15.5 hours (`~$22,000/day`).
  6. **Rust Defense & Live Counter-Play (`commit 5b38747`):** Exact Rust code from `rust_core/src/discovery.rs` and `rust_core/src/hft_engine.rs` (`lp_locked_pct >= 25.0%`, `rugcheck_score <= 35`, zero `danger` flags, `<$65k` drain preemption) and how it caught the syndicate's very next pool (`PREDICT`, `3TcatyZ3BffdhzmMmF2AcBbc4myVHUvtE63iUeeyGHC7`), ejecting our position via Jito Frankfurt at **`+$1.31` net profit** 3 minutes before they rugged `$175,000` of LP down to `$0.0096`.
- Source Forensic Report: [`../reports/SERIAL_RUGGER_FORENSIC_REPORT.md`](../reports/SERIAL_RUGGER_FORENSIC_REPORT.md)

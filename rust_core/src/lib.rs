//! Native Rust Hyperliquid perpetuals desk.
//!
//! [`streamer`] updates the market rings used by [`hl_perp`]. [`engine`] coordinates
//! the portfolio, optional [`hl_exchange`] executor and [`io_uring_writer`] snapshots.
//! [`server`] exposes the dashboard. The spot modules support historical portfolios.

pub mod config;
pub mod discovery;
pub mod engine;
pub mod hft_engine;
pub mod hl_exchange;
mod hl_network;
pub mod hl_perp;
pub mod io_uring_writer;
pub mod oracle;
pub mod research;
pub mod schema;
pub mod server;
pub mod solana_oracle;
pub mod streamer;
pub mod types;
pub mod util;

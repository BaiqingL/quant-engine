//! Multi-Threaded HTTP/1.1 + RFC 6455 WebSocket Push Server (`server.rs`):
//!   - `AuthManager`: HMAC-SHA256 `q5_session` cookie + HTTP Basic Auth reading
//!     `/opt/defi-copy-trader/.dashboard_credentials` or env `DASHBOARD_USERNAME`/`DASHBOARD_PASSWORD`.
//!   - Serves `/` (`frontend/index.html`), `/dist/*`
//!     (`frontend/dist/*.js` with `application/javascript`), `/login`
//!     (`frontend/login.html`), `/api/login`, `/api/logout`,
//!     `/api/v5/status` & `/api/status`, authenticated `GET /api/v5/live_readiness`
//!     and `POST /api/v5/kill_switch`, `/api/v5/candles`, `/ws`
//!     (RFC 6455 WebSocket pushing JSON frames every 250ms on state change or 1.0s tick),
//!     and `/metrics` & `/api/metrics` (Prometheus metrics including
//!     `q5_rust_tick_processing_ns` and `q5_io_uring_flush_ns`).

use crate::engine::HftExecutionEngine;
use crate::schema::{PortfolioSummary, GLOBAL_TICK_TELEMETRY};
use crate::util::{load_dotenv_map, now_epoch_seconds};
use base64::{
    engine::general_purpose::{STANDARD, URL_SAFE_NO_PAD},
    Engine,
};
use hmac::{Hmac, Mac};
use serde_json::Value;
use sha1::Sha1;
use sha2::{Digest, Sha256};
use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::path::{Path, PathBuf};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;
use std::time::{Duration, Instant};

type HmacSha256 = Hmac<Sha256>;

const COOKIE_NAME: &str = "q5_session";
const DEFAULT_CREDENTIALS_PATH: &str = "/opt/defi-copy-trader/.dashboard_credentials";
const DEFAULT_SESSION_TTL_SECONDS: u64 = 86_400 * 7;
const WS_GUID: &str = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11";
const MAX_LOGIN_BYTES: usize = 8192;

const FALLBACK_INDEX_HTML: &str = include_str!("../../frontend/index.html");
const FALLBACK_LOGIN_HTML: &str = include_str!("../../frontend/login.html");

#[derive(Clone, Debug)]
pub struct AuthManager {
    pub credentials_path: PathBuf,
    pub session_ttl_seconds: u64,
}

impl AuthManager {
    pub fn new(credentials_path: impl Into<PathBuf>) -> Self {
        Self {
            credentials_path: credentials_path.into(),
            session_ttl_seconds: DEFAULT_SESSION_TTL_SECONDS,
        }
    }

    fn load_credentials(&self) -> (String, String) {
        // A systemd credential is authoritative. Never fall back to the
        // paper desk's file or process environment when it is unavailable.
        let pinned = std::env::var_os("DASHBOARD_CREDENTIALS_FILE").map(PathBuf::from);
        let local = Path::new(".dashboard_credentials");
        let mut username = "admin".to_string();
        let mut password = String::new();
        let paths = if let Some(path) = pinned.as_deref() {
            [Some(path), None]
        } else {
            let env_map = load_dotenv_map();
            let setting = |name: &str| {
                std::env::var(name)
                    .ok()
                    .or_else(|| env_map.get(name).cloned())
            };
            username = setting("DASHBOARD_USERNAME").unwrap_or(username);
            password = setting("DASHBOARD_PASSWORD").unwrap_or(password);
            [Some(self.credentials_path.as_path()), Some(local)]
        };
        for path in paths.into_iter().flatten() {
            if let Ok(content) = std::fs::read_to_string(path) {
                let mut parsed = HashMap::new();
                for raw_line in content.lines() {
                    let line = raw_line.trim();
                    if line.is_empty() || line.starts_with('#') {
                        continue;
                    }
                    if let Some((k, v)) = line.split_once('=') {
                        parsed.insert(
                            k.trim().to_uppercase(),
                            v.trim().trim_matches('\'').trim_matches('"').to_string(),
                        );
                    }
                }
                if let Some(u) = parsed
                    .get("USERNAME")
                    .or_else(|| parsed.get("DASHBOARD_USERNAME"))
                {
                    if !u.is_empty() {
                        username = u.clone();
                    }
                }
                if let Some(p) = parsed
                    .get("PASSWORD")
                    .or_else(|| parsed.get("DASHBOARD_PASSWORD"))
                {
                    password = p.clone();
                }
                break;
            }
        }
        (username, password)
    }

    /// File-managed LIVE startup needs an authenticated emergency control.
    pub fn configured(&self) -> bool {
        !self.load_credentials().1.is_empty()
    }

    fn secret_key_bytes(&self) -> [u8; 32] {
        let (u, p) = self.load_credentials();
        let material = format!("duality-hmac-secret:{u}:{p}");
        let mut hasher = Sha256::new();
        hasher.update(material.as_bytes());
        hasher.finalize().into()
    }

    fn verify_credentials(&self, username: &str, password: &str) -> bool {
        let (expected_u, expected_p) = self.load_credentials();
        !expected_p.is_empty()
            && constant_time_eq(username.as_bytes(), expected_u.as_bytes())
            && constant_time_eq(password.as_bytes(), expected_p.as_bytes())
    }

    fn create_session_token(&self, username: &str) -> String {
        let iat = now_epoch_seconds() as u64;
        let exp = iat + self.session_ttl_seconds;
        let payload = serde_json::json!({
            "sub": username,
            "iat": iat,
            "exp": exp,
        });
        let payload_b64 = URL_SAFE_NO_PAD.encode(payload.to_string().as_bytes());
        let sig_hex = self.sign_hex(payload_b64.as_bytes());
        format!("{payload_b64}.{sig_hex}")
    }

    fn verify_session_token(&self, token: &str) -> bool {
        if self.load_credentials().1.is_empty() {
            return false;
        }
        let Some((payload_b64, sig_hex)) = token.trim().split_once('.') else {
            return false;
        };
        let expected_sig = self.sign_hex(payload_b64.as_bytes());
        if !constant_time_eq(
            sig_hex.to_ascii_lowercase().as_bytes(),
            expected_sig.to_ascii_lowercase().as_bytes(),
        ) {
            return false;
        }
        let Ok(raw_json) = URL_SAFE_NO_PAD.decode(payload_b64) else {
            return false;
        };
        let Ok(val) = serde_json::from_slice::<Value>(&raw_json) else {
            return false;
        };
        let exp = val.get("exp").and_then(Value::as_u64).unwrap_or(0);
        let now = now_epoch_seconds() as u64;
        exp > now
    }

    fn sign_hex(&self, data: &[u8]) -> String {
        let key = self.secret_key_bytes();
        let mut mac = HmacSha256::new_from_slice(&key).expect("HMAC key length");
        mac.update(data);
        hex_encode(&mac.finalize().into_bytes())
    }

    fn is_authenticated(&self, headers: &HashMap<String, String>) -> bool {
        if let Some(cookie_hdr) = headers.get("cookie") {
            for part in cookie_hdr.split(';') {
                if let Some((k, v)) = part.trim().split_once('=') {
                    if k.trim() == COOKIE_NAME && self.verify_session_token(v.trim()) {
                        return true;
                    }
                }
            }
        }
        if let Some(auth_hdr) = headers.get("authorization") {
            let trimmed = auth_hdr.trim();
            if trimmed
                .get(..6)
                .is_some_and(|prefix| prefix.eq_ignore_ascii_case("basic "))
            {
                if let Ok(decoded) = STANDARD.decode(trimmed[6..].trim()) {
                    if let Ok(creds) = String::from_utf8(decoded) {
                        if let Some((u, p)) = creds.split_once(':') {
                            if self.verify_credentials(u, p) {
                                return true;
                            }
                        }
                    }
                }
            }
        }
        false
    }

    fn build_session_cookie(&self, token: &str) -> String {
        format!(
            "{COOKIE_NAME}={token}; Path=/; Max-Age={}; HttpOnly; SameSite=Lax",
            self.session_ttl_seconds
        )
    }

    fn build_clear_cookie(&self) -> String {
        format!("{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly; SameSite=Lax")
    }
}

impl Default for AuthManager {
    fn default() -> Self {
        Self::new(DEFAULT_CREDENTIALS_PATH)
    }
}

/// Builds RFC 6455 server-to-client unmasked WebSocket frame.
fn ws_frame(payload: &[u8], opcode: u8) -> Vec<u8> {
    let size = payload.len();
    let mut out = Vec::with_capacity(size + 10);
    out.push(0x80 | (opcode & 0x0F));
    if size < 126 {
        out.push(size as u8);
    } else if size <= 65_535 {
        out.push(126);
        out.extend_from_slice(&(size as u16).to_be_bytes());
    } else {
        out.push(127);
        out.extend_from_slice(&(size as u64).to_be_bytes());
    }
    out.extend_from_slice(payload);
    out
}

#[derive(Debug, Clone, PartialEq, Eq)]
pub struct ProtocolError(pub &'static str);

/// Incremental masked client control frame parser (RFC 6455 Ping/Pong/Close).
fn pop_control(buffer: &mut Vec<u8>) -> Result<Option<(u8, Vec<u8>)>, ProtocolError> {
    if buffer.len() < 2 {
        return Ok(None);
    }
    let first = buffer[0];
    let second = buffer[1];
    let opcode = first & 0x0F;
    let size = (second & 0x7F) as usize;
    if (first & 0x70) != 0
        || (first & 0x80) == 0
        || (second & 0x80) == 0
        || !matches!(opcode, 8..=10)
        || size > 125
    {
        return Err(ProtocolError("invalid or unsupported client frame"));
    }
    if buffer.len() < 6 + size {
        return Ok(None);
    }
    let mask = [buffer[2], buffer[3], buffer[4], buffer[5]];
    let mut payload = Vec::with_capacity(size);
    for (i, &b) in buffer[6..6 + size].iter().enumerate() {
        payload.push(b ^ mask[i % 4]);
    }
    buffer.drain(0..6 + size);

    if opcode == 8 {
        if payload.len() == 1 {
            return Err(ProtocolError("invalid close payload"));
        }
        if payload.len() >= 2 {
            let code = u16::from_be_bytes([payload[0], payload[1]]);
            let valid_code = matches!(
                code,
                1000 | 1001 | 1002 | 1003 | 1007 | 1008 | 1009 | 1010 | 1011 | 1012 | 1013 | 1014
            ) || (3000..=4999).contains(&code);
            if !valid_code {
                return Err(ProtocolError("invalid close code"));
            }
            if std::str::from_utf8(&payload[2..]).is_err() {
                return Err(ProtocolError("invalid close reason"));
            }
        }
    }
    Ok(Some((opcode, payload)))
}

/// Generates Prometheus metrics text including `q5_rust_tick_processing_ns` and `q5_io_uring_flush_ns`.
fn generate_prometheus_metrics(summary: &PortfolioSummary) -> String {
    let mut lines: Vec<String> = Vec::with_capacity(96);
    let mut add_metric = |name: &str, help: &str, mtype: &str, samples: Vec<String>| {
        if samples.is_empty() {
            return;
        }
        lines.push(format!("# HELP {name} {help}"));
        lines.push(format!("# TYPE {name} {mtype}"));
        lines.extend(samples);
    };

    let b = &summary.balances;
    let ys = &summary.yield_sweep_state;
    let ws = &summary.ws_stream_telemetry;

    add_metric(
        "q5_portfolio_total_equity_usd",
        "Reported Portfolio Equity in USD Including Modeled Sweep and Legacy Balances",
        "gauge",
        vec![format!(
            "q5_portfolio_total_equity_usd {:.2}",
            summary.total_equity_usd
        )],
    );
    add_metric(
        "q5_portfolio_net_pnl_usd",
        "Reported Portfolio Net PnL in USD Including Modeled Sweep and Legacy Balances",
        "gauge",
        vec![format!(
            "q5_portfolio_net_pnl_usd {:.2}",
            summary.net_pnl_usd
        )],
    );
    add_metric(
        "q5_portfolio_gross_pnl_usd",
        "Reported Portfolio Gross PnL Including Modeled Sweep and Retained Fees in USD",
        "gauge",
        vec![format!(
            "q5_portfolio_gross_pnl_usd {:.2}",
            summary.gross_pnl_before_fees_usd
        )],
    );
    for (name, help, value) in [
        (
            "q5_trading_equity_usd",
            "HFT Ledger Equity Including Transferred Profit Reserve in USD",
            summary.trading_equity_usd,
        ),
        (
            "q5_trading_net_pnl_usd",
            "HFT Realized PnL After Fees Plus Marked Open PnL in USD",
            summary.trading_net_pnl_usd,
        ),
    ] {
        if let Some(value) = value.filter(|v| v.is_finite()) {
            add_metric(name, help, "gauge", vec![format!("{name} {value:.2}")]);
        }
    }
    add_metric(
        "q5_portfolio_total_fees_paid_usd",
        "Fees Paid in Retained Events in USD",
        "gauge",
        vec![format!(
            "q5_portfolio_total_fees_paid_usd {:.2}",
            summary.total_fees_paid_usd
        )],
    );
    add_metric(
        "q5_realized_trading_pnl_usd",
        "Cumulative Realized Trading PnL in USD",
        "gauge",
        vec![format!(
            "q5_realized_trading_pnl_usd {:.2}",
            b.realized_pnl_usd
        )],
    );
    add_metric(
        "q5_combined_unrealized_pnl_usd",
        "Combined Open Unrealized PnL in USD",
        "gauge",
        vec![format!(
            "q5_combined_unrealized_pnl_usd {:.2}",
            summary.unrealized_hft_pnl_usd
        )],
    );
    add_metric(
        "q5_accrued_yield_usd",
        "Accrued Modeled Sweep Yield in USD",
        "counter",
        vec![format!("q5_accrued_yield_usd {:.4}", b.accrued_yield_usd)],
    );
    add_metric(
        "q5_annual_sweep_yield_usd",
        "Modeled Annualized Run-Rate Yield from Cash Sweep in USD/yr",
        "gauge",
        vec![format!(
            "q5_annual_sweep_yield_usd {:.2}",
            ys.est_annual_idle_sweep_yield_usd
        )],
    );

    if !summary.strategy_pods.is_empty() {
        add_metric(
            "q5_strategy_pod_allocated_usd",
            "Allocated Capital per Engine in USD",
            "gauge",
            summary
                .strategy_pods
                .iter()
                .map(|p| {
                    format!(
                        "q5_strategy_pod_allocated_usd{{pod_id=\"{}\",strategy=\"{}\"}} {:.2}",
                        clean_label(&p.pod_id),
                        clean_label(&p.short_name),
                        p.allocated_capital_usd
                    )
                })
                .collect(),
        );
        add_metric(
            "q5_strategy_pod_equity_usd",
            "Engine Total Equity in USD",
            "gauge",
            summary
                .strategy_pods
                .iter()
                .map(|p| {
                    format!(
                        "q5_strategy_pod_equity_usd{{pod_id=\"{}\",strategy=\"{}\"}} {:.2}",
                        clean_label(&p.pod_id),
                        clean_label(&p.short_name),
                        p.current_equity_usd
                    )
                })
                .collect(),
        );
        add_metric(
            "q5_strategy_pod_net_pnl_usd",
            "Engine Net PnL in USD",
            "gauge",
            summary
                .strategy_pods
                .iter()
                .map(|p| {
                    format!(
                        "q5_strategy_pod_net_pnl_usd{{pod_id=\"{}\",strategy=\"{}\"}} {:.2}",
                        clean_label(&p.pod_id),
                        clean_label(&p.short_name),
                        p.net_pnl_usd
                    )
                })
                .collect(),
        );
        add_metric(
            "q5_strategy_pod_fees_paid_usd",
            "Engine Fees Paid in Retained Events in USD",
            "gauge",
            summary
                .strategy_pods
                .iter()
                .map(|p| {
                    format!(
                        "q5_strategy_pod_fees_paid_usd{{pod_id=\"{}\",strategy=\"{}\"}} {:.2}",
                        clean_label(&p.pod_id),
                        clean_label(&p.short_name),
                        p.fees_paid_usd
                    )
                })
                .collect(),
        );
        add_metric(
            "q5_strategy_pod_open_positions",
            "Active Open Positions in Engine",
            "gauge",
            summary
                .strategy_pods
                .iter()
                .map(|p| {
                    format!(
                        "q5_strategy_pod_open_positions{{pod_id=\"{}\",strategy=\"{}\"}} {}",
                        clean_label(&p.pod_id),
                        clean_label(&p.short_name),
                        p.open_positions_count
                    )
                })
                .collect(),
        );
    }

    add_metric(
        "q5_idle_cash_swept_usd",
        "Idle Cash Swept by Protocol in USD",
        "gauge",
        vec![
            format!(
                "q5_idle_cash_swept_usd{{protocol=\"kamino_usdc\"}} {:.2}",
                ys.idle_cash_swept_breakdown.kamino_usdc
            ),
            format!(
                "q5_idle_cash_swept_usd{{protocol=\"jitosol\"}} {:.2}",
                ys.idle_cash_swept_breakdown.jitosol
            ),
        ],
    );

    let tick_ns = ws
        .last_tick_processing_ns
        .unwrap_or_else(|| GLOBAL_TICK_TELEMETRY.last_tick_processing_ns());
    let flush_ns = ws
        .io_uring_flush_ns
        .unwrap_or_else(|| GLOBAL_TICK_TELEMETRY.io_uring_flush_ns());
    add_metric(
        "q5_rust_tick_processing_ns",
        "Server-side Rust HFT tick decision processing latency in nanoseconds",
        "gauge",
        vec![format!("q5_rust_tick_processing_ns {tick_ns}")],
    );
    add_metric(
        "q5_io_uring_flush_ns",
        "Atomic state flush latency in nanoseconds",
        "gauge",
        vec![format!("q5_io_uring_flush_ns {flush_ns}")],
    );
    add_metric(
        "q5_ws_events_per_second",
        "WebSocket Events Per Second",
        "gauge",
        vec![format!(
            "q5_ws_events_per_second {:.1}",
            ws.events_per_second.unwrap_or(0.0)
        )],
    );
    add_metric(
        "q5_ws_events_received_total",
        "Cumulative WebSocket Events by Channel",
        "counter",
        vec![
            format!(
                "q5_ws_events_received_total{{channel=\"hl_l2Book\"}} {}",
                ws.l2_book_updates_received.unwrap_or(0)
            ),
            format!(
                "q5_ws_events_received_total{{channel=\"solana_helius\"}} {}",
                ws.solana_slot_events_pushed.unwrap_or(0)
            ),
        ],
    );

    add_metric(
        "q5_strategy_pod_unrealized_pnl_usd",
        "Unrealized pod PnL in USD",
        "gauge",
        summary
            .strategy_pods
            .iter()
            .map(|p| {
                format!(
                    "q5_strategy_pod_unrealized_pnl_usd{{pod_id=\"{}\",strategy=\"{}\"}} {}",
                    clean_label(&p.pod_id),
                    clean_label(&p.short_name),
                    p.unrealized_pnl_usd
                )
            })
            .collect(),
    );
    add_metric(
        "q5_strategy_pod_realized_pnl_usd",
        "Realized pod PnL in USD",
        "gauge",
        summary
            .strategy_pods
            .iter()
            .map(|p| {
                format!(
                    "q5_strategy_pod_realized_pnl_usd{{pod_id=\"{}\",strategy=\"{}\"}} {}",
                    clean_label(&p.pod_id),
                    clean_label(&p.short_name),
                    p.realized_pnl_usd
                )
            })
            .collect(),
    );
    add_metric(
        "q5_strategy_pod_gross_pnl_usd",
        "Gross pod PnL in USD",
        "gauge",
        summary
            .strategy_pods
            .iter()
            .map(|p| {
                format!(
                    "q5_strategy_pod_gross_pnl_usd{{pod_id=\"{}\",strategy=\"{}\"}} {}",
                    clean_label(&p.pod_id),
                    clean_label(&p.short_name),
                    p.gross_pnl_usd
                )
            })
            .collect(),
    );
    add_metric(
        "q5_strategy_pod_roi_pct",
        "Pod return on initial allocation in percent",
        "gauge",
        summary
            .strategy_pods
            .iter()
            .map(|p| {
                format!(
                    "q5_strategy_pod_roi_pct{{pod_id=\"{}\",strategy=\"{}\"}} {}",
                    clean_label(&p.pod_id),
                    clean_label(&p.short_name),
                    p.roi_pct
                )
            })
            .collect(),
    );
    add_metric(
        "q5_strategy_pod_win_rate_pct",
        "Pod win rate over retained trades in percent",
        "gauge",
        summary
            .strategy_pods
            .iter()
            .map(|p| {
                format!(
                    "q5_strategy_pod_win_rate_pct{{pod_id=\"{}\",strategy=\"{}\"}} {}",
                    clean_label(&p.pod_id),
                    clean_label(&p.short_name),
                    p.win_rate_pct
                )
            })
            .collect(),
    );
    add_metric(
        "q5_strategy_pod_trades_total",
        "Pod trade events in the retained log; not a lifetime counter",
        "gauge",
        summary
            .strategy_pods
            .iter()
            .map(|p| {
                format!(
                    "q5_strategy_pod_trades_total{{pod_id=\"{}\",strategy=\"{}\"}} {}",
                    clean_label(&p.pod_id),
                    clean_label(&p.short_name),
                    p.trades_executed
                )
            })
            .collect(),
    );
    add_metric(
        "q5_hft_position_upnl_usd",
        "HFT position unrealized_pnl_usd",
        "gauge",
        summary
            .hft_positions
            .iter()
            .map(|p| {
                format!(
                    "q5_hft_position_upnl_usd{{symbol=\"{}\"}} {}",
                    clean_label(&p.symbol),
                    p.unrealized_pnl_usd
                )
            })
            .collect(),
    );
    add_metric(
        "q5_hft_position_gain_pct",
        "HFT position gain_pct",
        "gauge",
        summary
            .hft_positions
            .iter()
            .map(|p| {
                format!(
                    "q5_hft_position_gain_pct{{symbol=\"{}\"}} {}",
                    clean_label(&p.symbol),
                    p.gain_pct
                )
            })
            .collect(),
    );
    let sc = &summary.quant_scorecard;
    let sensor = &summary.cross_chain_sensor;
    add_metric(
        "q5_scorecard_profit_factor",
        "Net profit factor",
        "gauge",
        vec![format!(
            "q5_scorecard_profit_factor {}",
            sc.net_profit_factor
        )],
    );
    add_metric(
        "q5_scorecard_win_rate_pct",
        "Exit win rate in percent",
        "gauge",
        vec![format!("q5_scorecard_win_rate_pct {}", sc.win_rate_pct)],
    );
    add_metric(
        "q5_scorecard_payoff_ratio",
        "Average win to average loss ratio",
        "gauge",
        vec![format!("q5_scorecard_payoff_ratio {}", sc.payoff_ratio)],
    );
    add_metric(
        "q5_scorecard_wave_tp_hit_rate_pct",
        "Wave take profit hit rate in percent",
        "gauge",
        vec![format!(
            "q5_scorecard_wave_tp_hit_rate_pct {}",
            sc.wave_tp_hit_rate_pct
        )],
    );
    add_metric(
        "q5_scorecard_fee_drag_pct",
        "Retained Fees Relative to Reported Gross PnL Including Modeled Sweep, NaN When Nonpositive",
        "gauge",
        vec![format!(
            "q5_scorecard_fee_drag_pct {}",
            sc.fee_drag_pct
                .map(|v| v.to_string())
                .unwrap_or_else(|| "NaN".into())
        )],
    );
    add_metric(
        "q5_scorecard_max_drawdown_usd",
        "Maximum Recorded Portfolio Drawdown in USD with Legacy Basis Unreconstructed and Current Modeled Sweep",
        "gauge",
        vec![format!(
            "q5_scorecard_max_drawdown_usd {}",
            sc.max_drawdown_usd
        )],
    );
    add_metric(
        "q5_scorecard_max_drawdown_pct",
        "Maximum Recorded Portfolio Drawdown in Percent with Legacy Basis Unreconstructed and Current Modeled Sweep",
        "gauge",
        vec![format!(
            "q5_scorecard_max_drawdown_pct {}",
            sc.max_drawdown_pct
        )],
    );
    add_metric(
        "q5_scorecard_ema_tick_latency_us",
        "EMA tick processing latency in microseconds",
        "gauge",
        vec![format!(
            "q5_scorecard_ema_tick_latency_us {}",
            sc.ema_tick_latency_us
        )],
    );
    add_metric(
        "q5_sol_sensor_mid_usd",
        "SOL sensor mid price in USD; zero when unavailable",
        "gauge",
        vec![format!(
            "q5_sol_sensor_mid_usd {}",
            sensor.sol_mid_px_usd.unwrap_or(0.0)
        )],
    );
    add_metric(
        "q5_sol_sensor_3s_impulse_pct",
        "SOL sensor three second impulse in percent",
        "gauge",
        vec![format!(
            "q5_sol_sensor_3s_impulse_pct {}",
            sensor.sol_perp_3s_impulse_pct
        )],
    );
    add_metric(
        "q5_sol_sensor_l2_obi",
        "SOL sensor L2 order book imbalance",
        "gauge",
        vec![format!("q5_sol_sensor_l2_obi {}", sensor.sol_perp_l2_obi)],
    );
    add_metric(
        "q5_sol_sensor_veto_active",
        "SOL crash veto active as 1 or 0",
        "gauge",
        vec![format!(
            "q5_sol_sensor_veto_active {}",
            u8::from(sensor.veto_active.unwrap_or(false))
        )],
    );
    add_metric(
        "q5_network_rtt_ms",
        "Network round trip latency in milliseconds; zero when unavailable",
        "gauge",
        vec![format!(
            "q5_network_rtt_ms {}",
            ws.network_rtt_ms.unwrap_or(0.0)
        )],
    );
    add_metric(
        "q5_retained_trade_events",
        "Number of trade events currently retained",
        "gauge",
        vec![format!(
            "q5_retained_trade_events {}",
            summary.trade_log.len()
        )],
    );

    let load1 = read_loadavg_1m();
    add_metric(
        "q5_server_cpu_load1",
        "Server 1-Minute CPU Load Average",
        "gauge",
        vec![format!("q5_server_cpu_load1 {load1:.3}")],
    );

    lines.join("\n") + "\n"
}

pub struct DashboardServer {
    pub engine: Arc<HftExecutionEngine>,
    pub auth: Arc<AuthManager>,
    pub frontend_dir: PathBuf,
    pub poll_duration: Duration,
    pub tick_duration: Duration,
    pub stop_flag: Arc<AtomicBool>,
}

impl DashboardServer {
    pub fn new(engine: Arc<HftExecutionEngine>, frontend_dir: impl Into<PathBuf>) -> Self {
        Self {
            engine,
            auth: Arc::new(AuthManager::default()),
            frontend_dir: frontend_dir.into(),
            poll_duration: Duration::from_millis(250),
            tick_duration: Duration::from_millis(1000),
            stop_flag: Arc::new(AtomicBool::new(false)),
        }
    }

    pub fn bind_and_serve(self: &Arc<Self>, addr: &str) -> std::io::Result<()> {
        let listener = TcpListener::bind(addr)?;
        self.serve_listener(listener)
    }

    pub fn serve_listener(self: &Arc<Self>, listener: TcpListener) -> std::io::Result<()> {
        for incoming in listener.incoming() {
            if self.stop_flag.load(Ordering::Relaxed) {
                break;
            }
            if let Ok(stream) = incoming {
                let srv = Arc::clone(self);
                std::thread::spawn(move || {
                    let _ = srv.handle_connection(stream);
                });
            }
        }
        Ok(())
    }

    pub fn handle_connection(&self, mut stream: TcpStream) -> std::io::Result<()> {
        let _ = stream.set_nodelay(true);
        let _ = stream.set_read_timeout(Some(Duration::from_secs(10)));
        let _ = stream.set_write_timeout(Some(Duration::from_secs(10)));

        let mut reader = BufReader::new(stream.try_clone()?);
        let mut request_line = String::new();
        if (&mut reader).take(8192).read_line(&mut request_line)? == 0 {
            return Ok(());
        }
        let reject = |stream: &mut TcpStream| {
            write_http_response(
                stream,
                400,
                "Bad Request",
                "application/json",
                b"{\"error\":\"Invalid request headers\"}",
                &[],
            )
        };
        let parts: Vec<&str> = request_line.split_whitespace().collect();
        if !request_line.ends_with("\r\n")
            || parts.len() != 3
            || !matches!(parts[2], "HTTP/1.0" | "HTTP/1.1")
        {
            return reject(&mut stream);
        }
        let method = parts[0].to_uppercase();
        let raw_target = parts[1];
        let (raw_path, query_str) = raw_target.split_once('?').unwrap_or((raw_target, ""));
        let path = if raw_path.len() > 1 {
            raw_path.trim_end_matches('/')
        } else {
            "/"
        };

        let mut headers = HashMap::new();
        let mut headers_complete = false;
        for count in 0..=64 {
            let mut line = String::new();
            if (&mut reader).take(8192).read_line(&mut line)? == 0 {
                break;
            }
            if !line.ends_with("\r\n") {
                return reject(&mut stream);
            }
            let trimmed = line.trim_end_matches(['\r', '\n']);
            if trimmed.is_empty() {
                headers_complete = true;
                break;
            }
            if count == 64 {
                return reject(&mut stream);
            }
            let Some((k, v)) = trimmed.split_once(':') else {
                return reject(&mut stream);
            };
            if k.is_empty()
                || !k
                    .bytes()
                    .all(|b| b.is_ascii_alphanumeric() || b"!#$%&'*+-.^_`|~".contains(&b))
            {
                return reject(&mut stream);
            }
            let key = k.to_ascii_lowercase();
            // Ambiguous framing/authentication must not silently take the last value.
            if headers.contains_key(&key)
                && matches!(
                    key.as_str(),
                    "content-length" | "transfer-encoding" | "authorization" | "host"
                )
            {
                return reject(&mut stream);
            }
            headers.insert(key, v.trim().to_string());
        }
        if !headers_complete {
            return reject(&mut stream);
        }

        if method == "POST" {
            return self.handle_post(&mut stream, &mut reader, path, &headers);
        }
        if method == "GET" {
            return self.handle_get(stream, path, query_str, &headers);
        }
        write_http_response(
            &mut stream,
            405,
            "Method Not Allowed",
            "application/json",
            b"{\"error\":\"method not allowed\"}",
            &[],
        )
    }

    fn handle_post(
        &self,
        stream: &mut TcpStream,
        reader: &mut BufReader<TcpStream>,
        path: &str,
        headers: &HashMap<String, String>,
    ) -> std::io::Result<()> {
        if path == "/api/login" {
            if headers.contains_key("transfer-encoding") {
                return write_http_response(
                    stream,
                    400,
                    "Bad Request",
                    "application/json",
                    b"{\"error\":\"Invalid body length\"}",
                    &[],
                );
            }
            let content_len = match headers.get("content-length") {
                Some(v) => match v.parse::<isize>() {
                    Ok(n) if n >= 0 => n as usize,
                    _ => {
                        return write_http_response(
                            stream,
                            400,
                            "Bad Request",
                            "application/json",
                            b"{\"error\":\"Invalid body length\"}",
                            &[],
                        );
                    }
                },
                None => 0,
            };
            if content_len > MAX_LOGIN_BYTES {
                return write_http_response(
                    stream,
                    413,
                    "Payload Too Large",
                    "application/json",
                    b"{\"error\":\"Body too large\"}",
                    &[],
                );
            }
            let mut body_buf = vec![0u8; content_len];
            if content_len > 0 && reader.read_exact(&mut body_buf).is_err() {
                return Ok(());
            }
            let raw_body = if content_len > 0 {
                String::from_utf8_lossy(&body_buf).to_string()
            } else {
                "{}".to_string()
            };

            let (username, password) = match parse_login_body(&raw_body) {
                Some(pair) => pair,
                None => {
                    return write_http_response(
                        stream,
                        400,
                        "Bad Request",
                        "application/json",
                        b"{\"error\":\"Expected object\"}",
                        &[],
                    );
                }
            };
            if self.auth.verify_credentials(username.trim(), &password) {
                let token = self.auth.create_session_token(username.trim());
                let cookie = self.auth.build_session_cookie(&token);
                return write_http_response(
                    stream,
                    200,
                    "OK",
                    "application/json",
                    b"{\"ok\":true}",
                    &[("Set-Cookie", &cookie)],
                );
            } else {
                return write_http_response(
                    stream,
                    401,
                    "Unauthorized",
                    "application/json",
                    b"{\"ok\":false}",
                    &[],
                );
            }
        }

        if path == "/api/logout" {
            let clear = self.auth.build_clear_cookie();
            return write_http_response(
                stream,
                200,
                "OK",
                "application/json",
                b"{\"ok\":true}",
                &[("Set-Cookie", &clear)],
            );
        }

        if path == "/api/v5/kill_switch" {
            if !self.auth.is_authenticated(headers) {
                return write_http_response(
                    stream,
                    401,
                    "Unauthorized",
                    "application/json",
                    b"{\"error\":\"unauthorized\"}",
                    &[],
                );
            }
            if !operator_origin(headers) {
                return write_http_response(
                    stream,
                    403,
                    "Forbidden",
                    "application/json",
                    br#"{"error":"origin mismatch"}"#,
                    &[],
                );
            }
            return match self
                .engine
                .hl_live
                .activate_kill_switch("Manual authenticated POST /api/v5/kill_switch")
            {
                Ok(res) => write_http_response(
                    stream,
                    200,
                    "OK",
                    "application/json; charset=utf-8",
                    &serde_json::to_vec(&res).unwrap_or_else(|_| b"{}".to_vec()),
                    &[],
                ),
                Err(e) => write_http_response(
                    stream,
                    500,
                    "Internal Server Error",
                    "application/json; charset=utf-8",
                    serde_json::json!({ "error": e }).to_string().as_bytes(),
                    &[],
                ),
            };
        }

        write_http_response(
            stream,
            404,
            "Not Found",
            "application/json",
            b"{\"error\":\"not found\"}",
            &[],
        )
    }

    fn handle_get(
        &self,
        mut stream: TcpStream,
        path: &str,
        query_str: &str,
        headers: &HashMap<String, String>,
    ) -> std::io::Result<()> {
        // Static compiled TypeScript modules in `/dist/*`
        if let Some(rel) = path.strip_prefix("/dist/") {
            return self.serve_dist_asset(&mut stream, rel);
        }

        if path == "/login" {
            let html = self.read_frontend_file("login.html", FALLBACK_LOGIN_HTML);
            return write_http_response(
                &mut stream,
                200,
                "OK",
                "text/html; charset=utf-8",
                html.as_bytes(),
                &[],
            );
        }

        if !self.auth.is_authenticated(headers) {
            if path.contains("api") || path.contains("metrics") || path == "/ws" {
                return write_http_response(
                    &mut stream,
                    401,
                    "Unauthorized",
                    "application/json",
                    b"{\"error\":\"unauthorized\"}",
                    &[],
                );
            }
            let html = self.read_frontend_file("login.html", FALLBACK_LOGIN_HTML);
            return write_http_response(
                &mut stream,
                200,
                "OK",
                "text/html; charset=utf-8",
                html.as_bytes(),
                &[],
            );
        }

        if path == "/ws" {
            return self.stream_websocket(stream, headers);
        }

        if path == "/api/research" {
            let revision = std::fs::read_to_string("RELEASE_REVISION")
                .unwrap_or_else(|_| "working-tree".into())
                .trim()
                .to_string();
            let snapshot = match crate::research::snapshot(&self.engine, revision) {
                Ok(snapshot) => snapshot,
                Err(_) => {
                    return write_http_response(
                        &mut stream,
                        503,
                        "Service Unavailable",
                        "application/json; charset=utf-8",
                        b"{\"error\":\"Research snapshot unavailable: portfolio validation or persistence blocked\"}",
                        &[("Cache-Control", "no-store")],
                    );
                }
            };
            let body = serde_json::to_vec(&snapshot).map_err(std::io::Error::other)?;
            return write_http_response(
                &mut stream,
                200,
                "OK",
                "application/json; charset=utf-8",
                &body,
                &[("Cache-Control", "no-store")],
            );
        }

        if matches!(path, "/metrics" | "/api/metrics") {
            let summary = self.get_current_summary();
            let body = generate_prometheus_metrics(&summary);
            return write_http_response(
                &mut stream,
                200,
                "OK",
                "text/plain; version=0.0.4; charset=utf-8",
                body.as_bytes(),
                &[],
            );
        }

        if path == "/api/v5/candles" {
            return self.serve_hl_candles(&mut stream, query_str);
        }

        if path == "/api/v5/live_readiness" {
            let tel = self.engine.live_readiness();
            let body = serde_json::to_vec(&tel).unwrap_or_else(|_| b"{}".to_vec());
            return write_http_response(
                &mut stream,
                200,
                "OK",
                "application/json; charset=utf-8",
                &body,
                &[],
            );
        }

        if matches!(path, "/api/v5/status" | "/api/status") {
            let summary = self.get_current_summary();
            match serde_json::to_vec(&summary) {
                Ok(body) => {
                    return write_http_response(
                        &mut stream,
                        200,
                        "OK",
                        "application/json; charset=utf-8",
                        &body,
                        &[],
                    )
                }
                Err(_) => {
                    return write_http_response(
                        &mut stream,
                        503,
                        "Service Unavailable",
                        "application/json",
                        b"{\"error\":\"Portfolio snapshot unavailable\"}",
                        &[],
                    )
                }
            }
        }

        let html = self.read_frontend_file("index.html", FALLBACK_INDEX_HTML);
        write_http_response(
            &mut stream,
            200,
            "OK",
            "text/html; charset=utf-8",
            html.as_bytes(),
            &[],
        )
    }

    fn serve_hl_candles(&self, stream: &mut TcpStream, query_str: &str) -> std::io::Result<()> {
        let mut coin = String::new();
        let mut interval = "5m".to_string();
        let mut end_ts: Option<u64> = None;
        for pair in query_str.split('&') {
            if let Some((k, v)) = pair.split_once('=') {
                match k {
                    "coin" => coin = v.trim().to_string(),
                    "interval" => interval = v.trim().to_string(),
                    "end_ts" => end_ts = v.trim().parse::<u64>().ok(),
                    _ => {}
                }
            }
        }
        if coin.is_empty()
            || coin.len() > 16
            || !coin.bytes().all(|b| b.is_ascii_alphanumeric())
            || !matches!(interval.as_str(), "1m" | "5m" | "15m" | "1h")
        {
            return write_http_response(
                stream,
                400,
                "Bad Request",
                "application/json; charset=utf-8",
                b"{\"error\":\"invalid coin or interval\"}",
                &[],
            );
        }
        let bar_sec: u64 = match interval.as_str() {
            "1m" => 60,
            "15m" => 900,
            "1h" => 3_600,
            _ => 300,
        };
        let now_sec = crate::util::now_epoch_seconds().max(0.0) as u64;
        let end_sec = end_ts
            .filter(|&t| t > 1_600_000_000)
            .unwrap_or(now_sec + 60)
            .min(now_sec + 120);
        let end_ms = end_sec.saturating_mul(1_000);
        let start_ms = end_ms.saturating_sub(175 * bar_sec * 1_000);
        let agent = ureq::AgentBuilder::new()
            .timeout(std::time::Duration::from_secs(6))
            .build();
        let bars = crate::hl_perp::fetch_hl_candles(&agent, &coin, &interval, start_ms, end_ms)
            .unwrap_or_default();
        let rows: Vec<[f64; 6]> = bars
            .into_iter()
            .map(|b| {
                [
                    b.open_sec as f64,
                    b.open,
                    b.high,
                    b.low,
                    b.close,
                    b.volume_usd,
                ]
            })
            .collect();
        let body = serde_json::to_vec(&serde_json::json!({ "candles": rows }))
            .map_err(std::io::Error::other)?;
        write_http_response(
            stream,
            200,
            "OK",
            "application/json; charset=utf-8",
            &body,
            &[("Cache-Control", "no-store")],
        )
    }

    fn serve_dist_asset(&self, stream: &mut TcpStream, rel: &str) -> std::io::Result<()> {
        if rel.is_empty() || rel.contains("..") || rel.contains('/') || rel.contains('\\') {
            return write_http_response(
                stream,
                404,
                "Not Found",
                "text/plain; charset=utf-8",
                b"Not found",
                &[],
            );
        }
        let asset_path = self.frontend_dir.join("dist").join(rel);
        let Ok(bytes) = std::fs::read(&asset_path) else {
            return write_http_response(
                stream,
                404,
                "Not Found",
                "text/plain; charset=utf-8",
                b"Not found",
                &[],
            );
        };
        let content_type = if rel.ends_with(".js") {
            "application/javascript; charset=utf-8"
        } else if rel.ends_with(".map") || rel.ends_with(".json") {
            "application/json; charset=utf-8"
        } else {
            "text/plain; charset=utf-8"
        };
        write_http_response(stream, 200, "OK", content_type, &bytes, &[])
    }

    fn read_frontend_file(&self, filename: &str, fallback: &str) -> String {
        let path = self.frontend_dir.join(filename);
        std::fs::read_to_string(path).unwrap_or_else(|_| fallback.to_string())
    }

    fn get_current_summary(&self) -> PortfolioSummary {
        let mut summary = HftExecutionEngine::read_portfolio_summary_from_disk(
            &self.engine.state_path,
            &self.engine.equity_history_path,
        )
        .unwrap_or_else(|_| self.engine.get_portfolio_summary());
        // Invalid in-memory state is deliberately not persisted. Keep durable
        // balances visible while surfacing the current trading block and live
        // ephemeral market/stream telemetry (`cross_chain_sensor`, `ws_stream_telemetry`,
        // and `hl_telemetry` which stream at `8 Hz` in RAM between 15s disk flushes).
        let (blocked, persistence_error, live_sensor, live_ws, live_pos, live_cd) = {
            let state = self.engine.state.read().expect("state lock poisoned");
            (
                state
                    .validate_financial_state()
                    .err()
                    .or_else(|| state.execution_blocked_reason.clone()),
                state.persistence_error.clone(),
                state.cross_chain_sensor.clone(),
                state.ws_stream_telemetry.clone(),
                state.hft_positions.clone(),
                state.hft_token_cooldowns.clone(),
            )
        };
        if blocked.is_some() || persistence_error.is_some() {
            // A primary rename may have succeeded before its directory sync
            // failed. Use the confirmed snapshot cache while durability is
            // uncertain, rather than treating a readable file as committed.
            summary = self.engine.get_portfolio_summary();
        } else {
            if live_sensor.updated_at_epoch >= summary.cross_chain_sensor.updated_at_epoch {
                summary.cross_chain_sensor = live_sensor;
            }
            if live_ws.l2_book_updates_received
                >= summary.ws_stream_telemetry.l2_book_updates_received
            {
                summary.ws_stream_telemetry.status = live_ws.status;
                summary.ws_stream_telemetry.endpoints = live_ws.endpoints;
                summary.ws_stream_telemetry.mids_ticks_received = live_ws.mids_ticks_received;
                summary.ws_stream_telemetry.l2_book_updates_received =
                    live_ws.l2_book_updates_received;
                summary.ws_stream_telemetry.events_per_second = live_ws.events_per_second;
                summary.ws_stream_telemetry.last_tick_utc = live_ws.last_tick_utc;
            }
            if !self.engine.solana_cpmm_entries_enabled()
                || !self
                    .engine
                    .hl_perp
                    .books
                    .read()
                    .map_or(true, |books| books.is_empty())
            {
                let tr_eq = summary
                    .trading_equity_usd
                    .unwrap_or(summary.initial_capital_usd);
                summary.hl_telemetry = Some(self.engine.hl_perp.build_dashboard_telemetry(
                    crate::util::now_epoch_seconds(),
                    tr_eq,
                    summary.initial_capital_usd,
                    &live_pos,
                    &live_cd,
                ));
            }
        }
        summary.hl_live_execution = Some(self.engine.live_readiness());
        summary.execution_blocked_reason = blocked;
        summary.persistence_error = persistence_error;
        summary
    }

    fn stream_websocket(
        &self,
        mut stream: TcpStream,
        headers: &HashMap<String, String>,
    ) -> std::io::Result<()> {
        if headers.get("sec-websocket-version").map(String::as_str) != Some("13") {
            return write_http_response(
                &mut stream,
                426,
                "Upgrade Required",
                "text/plain",
                b"WebSocket version 13 required",
                &[("Sec-WebSocket-Version", "13")],
            );
        }

        let key = headers
            .get("sec-websocket-key")
            .cloned()
            .unwrap_or_default();
        let valid_key = STANDARD
            .decode(key.trim())
            .map(|b| b.len() == 16)
            .unwrap_or(false);
        let upgrade_ok = headers
            .get("upgrade")
            .map(|u| u.eq_ignore_ascii_case("websocket"))
            .unwrap_or(false);
        let conn_ok = headers
            .get("connection")
            .map(|c| {
                c.split(',')
                    .any(|tok| tok.trim().eq_ignore_ascii_case("upgrade"))
            })
            .unwrap_or(false);
        if !valid_key || !upgrade_ok || !conn_ok {
            return write_http_response(
                &mut stream,
                400,
                "Bad Request",
                "text/plain",
                b"Invalid WebSocket handshake",
                &[],
            );
        }

        if !operator_origin(headers) {
            return write_http_response(
                &mut stream,
                403,
                "Forbidden",
                "text/plain",
                b"Origin mismatch",
                &[],
            );
        }

        let mut sha1 = Sha1::new();
        sha1.update(key.trim().as_bytes());
        sha1.update(WS_GUID.as_bytes());
        let accept = STANDARD.encode(sha1.finalize());

        let handshake = format!(
            "HTTP/1.1 101 Switching Protocols\r\n\
             Upgrade: websocket\r\n\
             Connection: Upgrade\r\n\
             Sec-WebSocket-Accept: {accept}\r\n\r\n"
        );
        stream.write_all(handshake.as_bytes())?;
        stream.flush()?;

        let _ = stream.set_read_timeout(Some(self.poll_duration));
        let mut buffer: Vec<u8> = Vec::with_capacity(4096);
        let mut previous_payload: Option<Vec<u8>> = None;
        let mut last_signature: Option<(u128, u64)> = None;
        let mut last_tick: Option<Instant> = None;

        while !self.stop_flag.load(Ordering::Relaxed) {
            if !self.auth.is_authenticated(headers) {
                let _ = stream.write_all(&ws_frame(&1008u16.to_be_bytes(), 8));
                return Ok(());
            }

            let cur_sig = file_stamp(&self.engine.state_path);
            let tick_due = last_tick
                .map(|t| t.elapsed() >= self.tick_duration)
                .unwrap_or(true);
            if cur_sig != last_signature || tick_due {
                last_signature = cur_sig;
                last_tick = Some(Instant::now());
                let payload = serde_json::to_vec(&self.get_current_summary())
                    .unwrap_or_else(|_| b"{\"error\":\"Portfolio snapshot unavailable\"}".to_vec());
                if previous_payload.as_ref() != Some(&payload) {
                    if stream.write_all(&ws_frame(&payload, 1)).is_err() {
                        return Ok(());
                    }
                    let _ = stream.flush();
                    previous_payload = Some(payload);
                }
            }

            let mut chunk = [0u8; 4096];
            match stream.read(&mut chunk) {
                Ok(0) => return Ok(()),
                Ok(n) => {
                    buffer.extend_from_slice(&chunk[..n]);
                    loop {
                        match pop_control(&mut buffer) {
                            Ok(Some((8, close_payload))) => {
                                let _ = stream.write_all(&ws_frame(&close_payload, 8));
                                let _ = stream.flush();
                                return Ok(());
                            }
                            Ok(Some((9, ping_payload))) => {
                                if stream.write_all(&ws_frame(&ping_payload, 10)).is_err() {
                                    return Ok(());
                                }
                                let _ = stream.flush();
                            }
                            Ok(Some(_)) => {}
                            Ok(None) => break,
                            Err(_) => {
                                let _ = stream.write_all(&ws_frame(&1002u16.to_be_bytes(), 8));
                                let _ = stream.flush();
                                return Ok(());
                            }
                        }
                    }
                }
                Err(ref e)
                    if e.kind() == std::io::ErrorKind::WouldBlock
                        || e.kind() == std::io::ErrorKind::TimedOut =>
                {
                    continue;
                }
                Err(_) => return Ok(()),
            }
        }
        Ok(())
    }
}

fn write_http_response(
    stream: &mut TcpStream,
    status: u16,
    reason: &str,
    content_type: &str,
    body: &[u8],
    extra_headers: &[(&str, &str)],
) -> std::io::Result<()> {
    let mut header = format!(
        "HTTP/1.1 {status} {reason}\r\n\
         Content-Type: {content_type}\r\n\
         Content-Length: {}\r\n\
         Cache-Control: no-store\r\n\
         Connection: close\r\n",
        body.len()
    );
    for (k, v) in extra_headers {
        header.push_str(&format!("{k}: {v}\r\n"));
    }
    header.push_str("\r\n");
    stream.write_all(header.as_bytes())?;
    stream.write_all(body)?;
    stream.flush()
}

fn parse_login_body(raw: &str) -> Option<(String, String)> {
    if let Ok(val) = serde_json::from_str::<Value>(raw) {
        let obj = val.as_object()?;
        let u = obj
            .get("username")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string();
        let p = obj
            .get("password")
            .and_then(Value::as_str)
            .unwrap_or_default()
            .to_string();
        return Some((u, p));
    }
    if raw.trim().starts_with('[') {
        return None;
    }
    let mut u = String::new();
    let mut p = String::new();
    for pair in raw.split('&') {
        if let Some((k, v)) = pair.split_once('=') {
            match k.trim() {
                "username" => u = url_decode(v),
                "password" => p = url_decode(v),
                _ => {}
            }
        }
    }
    if u.is_empty() && p.is_empty() {
        None
    } else {
        Some((u, p))
    }
}

fn url_decode(s: &str) -> String {
    let mut out = Vec::with_capacity(s.len());
    let bytes = s.as_bytes();
    let mut i = 0;
    while i < bytes.len() {
        if bytes[i] == b'+' {
            out.push(b' ');
            i += 1;
        } else if bytes[i] == b'%' && i + 2 < bytes.len() {
            if let Ok(hex) = std::str::from_utf8(&bytes[i + 1..i + 3]) {
                if let Ok(v) = u8::from_str_radix(hex, 16) {
                    out.push(v);
                    i += 3;
                    continue;
                }
            }
            out.push(bytes[i]);
            i += 1;
        } else {
            out.push(bytes[i]);
            i += 1;
        }
    }
    String::from_utf8_lossy(&out).to_string()
}

// Browsers provide these headers. Authenticated command-line clients can
// omit both. A reverse proxy must preserve the public Host, including port.
fn operator_origin(headers: &HashMap<String, String>) -> bool {
    if headers
        .get("sec-fetch-site")
        .is_some_and(|site| !matches!(site.as_str(), "same-origin" | "none"))
    {
        return false;
    }
    let Some(origin) = headers.get("origin") else {
        return true;
    };
    let Some(authority) = origin
        .strip_prefix("https://")
        .or_else(|| origin.strip_prefix("http://"))
    else {
        return false;
    };
    !authority.is_empty()
        && !authority.contains(['/', '?', '#', '@'])
        && headers
            .get("host")
            .is_some_and(|host| authority.eq_ignore_ascii_case(host))
}

fn file_stamp(path: &Path) -> Option<(u128, u64)> {
    let meta = std::fs::metadata(path).ok()?;
    let mtime_ns = meta
        .modified()
        .ok()?
        .duration_since(std::time::UNIX_EPOCH)
        .ok()?
        .as_nanos();
    Some((mtime_ns, meta.len()))
}

fn clean_label(s: &str) -> String {
    s.replace(['\\', '"'], "")
        .replace('\n', " ")
        .trim()
        .to_string()
}

fn read_loadavg_1m() -> f64 {
    std::fs::read_to_string("/proc/loadavg")
        .ok()
        .and_then(|s| s.split_whitespace().next()?.parse::<f64>().ok())
        .unwrap_or(0.25)
}

fn constant_time_eq(a: &[u8], b: &[u8]) -> bool {
    if a.len() != b.len() {
        return false;
    }
    let mut diff = 0u8;
    for (&x, &y) in a.iter().zip(b.iter()) {
        diff |= x ^ y;
    }
    diff == 0
}

fn hex_encode(bytes: &[u8]) -> String {
    const HEX: &[u8; 16] = b"0123456789abcdef";
    let mut out = String::with_capacity(bytes.len() * 2);
    for &b in bytes {
        out.push(HEX[(b >> 4) as usize] as char);
        out.push(HEX[(b & 0x0F) as usize] as char);
    }
    out
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn rfc6455_framing_and_control_parser() {
        for size in [0usize, 125, 126, 65535, 65536] {
            let payload = vec![b'x'; size];
            let framed = ws_frame(&payload, 1);
            assert_eq!(framed[0], 0x81);
            let offset = if size < 126 {
                assert_eq!(framed[1] as usize, size);
                2
            } else if size <= 65535 {
                assert_eq!(framed[1], 126);
                assert_eq!(u16::from_be_bytes([framed[2], framed[3]]) as usize, size);
                4
            } else {
                assert_eq!(framed[1], 127);
                assert_eq!(
                    u64::from_be_bytes(framed[2..10].try_into().unwrap()) as usize,
                    size
                );
                10
            };
            assert_eq!(&framed[offset..], payload.as_slice());
        }

        let mut buf = vec![0x89, 0x82, b'a', b'b', b'c', b'd'];
        assert_eq!(pop_control(&mut buf), Ok(None));
        buf.push(b'h' ^ b'a');
        buf.push(b'i' ^ b'b');
        assert_eq!(pop_control(&mut buf), Ok(Some((9, b"hi".to_vec()))));
    }

    #[test]
    fn emergency_control_and_stream_accept_matching_browser_and_native_clients() {
        let mut headers = HashMap::from([("host".to_string(), "localhost:8080".to_string())]);
        assert!(operator_origin(&headers));
        headers.insert("origin".into(), "http://localhost:8080".into());
        headers.insert("sec-fetch-site".into(), "same-origin".into());
        assert!(operator_origin(&headers));
        headers.insert("sec-fetch-site".into(), "same-site".into());
        assert!(!operator_origin(&headers));
        headers.remove("sec-fetch-site");
        for value in ["null", "https://operator.example", "https://localhost:8081"] {
            headers.insert("origin".into(), value.into());
            assert!(!operator_origin(&headers));
        }
    }

    #[test]
    fn hmac_cookie_and_prometheus_metrics() {
        let credential_path =
            std::env::temp_dir().join(format!("auth-unit-{}", std::process::id()));
        std::fs::write(&credential_path, "USERNAME=admin\nPASSWORD=unit-test\n").unwrap();
        let auth = AuthManager::new(&credential_path);
        let tok = auth.create_session_token("admin");
        assert!(auth.verify_session_token(&tok));
        assert!(!auth.verify_session_token("tampered.token"));

        let mut headers = HashMap::new();
        headers.insert("cookie".to_string(), format!("q5_session={tok}"));
        assert!(auth.is_authenticated(&headers));

        let tmp_dir = std::env::temp_dir().join(format!("q5_srv_test_{}", std::process::id()));
        let _ = std::fs::create_dir_all(&tmp_dir);
        let engine = HftExecutionEngine::new_with_mirror(
            tmp_dir.join("portfolio_state.json"),
            tmp_dir.join("mirror.json"),
        );
        std::fs::remove_file(&credential_path).unwrap();
        let mut summary = engine.get_portfolio_summary();
        summary.hft_positions.push(crate::schema::HftPosition {
            symbol: "SOL".into(),
            unrealized_pnl_usd: -12.5,
            gain_pct: 3.25,
            ..Default::default()
        });
        summary.quant_scorecard.net_profit_factor = 1.75;
        summary.cross_chain_sensor.sol_mid_px_usd = Some(89.5);
        summary.cross_chain_sensor.veto_active = Some(true);
        summary.ws_stream_telemetry.network_rtt_ms = Some(35.15);
        summary.trading_net_pnl_usd = Some(-12.5);
        summary.trading_equity_usd = Some(9987.5);
        let metrics = generate_prometheus_metrics(&summary);
        for sample in [
            "q5_hft_position_upnl_usd{symbol=\"SOL\"} -12.5",
            "q5_hft_position_gain_pct{symbol=\"SOL\"} 3.25",
            "q5_scorecard_profit_factor 1.75",
            "q5_sol_sensor_mid_usd 89.5",
            "q5_sol_sensor_veto_active 1",
            "q5_network_rtt_ms 35.15",
            "q5_trading_net_pnl_usd -12.50",
            "q5_trading_equity_usd 9987.50",
            "q5_portfolio_total_equity_usd 10000.00",
            "q5_portfolio_net_pnl_usd 0.00",
        ] {
            assert!(metrics.lines().any(|line| line == sample), "{sample}");
        }
        for name in [
            "q5_strategy_pod_unrealized_pnl_usd",
            "q5_strategy_pod_realized_pnl_usd",
            "q5_strategy_pod_gross_pnl_usd",
            "q5_strategy_pod_roi_pct",
            "q5_strategy_pod_win_rate_pct",
            "q5_strategy_pod_trades_total",
            "q5_scorecard_profit_factor",
            "q5_scorecard_win_rate_pct",
            "q5_scorecard_payoff_ratio",
            "q5_scorecard_wave_tp_hit_rate_pct",
            "q5_scorecard_fee_drag_pct",
            "q5_scorecard_max_drawdown_usd",
            "q5_scorecard_max_drawdown_pct",
            "q5_scorecard_ema_tick_latency_us",
            "q5_sol_sensor_mid_usd",
            "q5_sol_sensor_3s_impulse_pct",
            "q5_sol_sensor_l2_obi",
            "q5_sol_sensor_veto_active",
            "q5_network_rtt_ms",
            "q5_retained_trade_events",
            "q5_hft_position_upnl_usd",
            "q5_hft_position_gain_pct",
        ] {
            assert!(
                metrics.contains(&format!("# TYPE {name} gauge\n")),
                "{name}"
            );
            assert!(
                metrics
                    .lines()
                    .any(|line| line.starts_with(&format!("{name} "))
                        || line.starts_with(&format!("{name}{{"))),
                "{name}"
            );
        }

        assert!(metrics.contains("q5_rust_tick_processing_ns"));
        assert!(metrics.contains("q5_io_uring_flush_ns"));
        assert!(metrics.contains("q5_portfolio_total_equity_usd"));
        assert!(metrics.contains("Legacy Basis Unreconstructed"));
        summary.trading_equity_usd = None;
        summary.trading_net_pnl_usd = None;
        let old_metrics = generate_prometheus_metrics(&summary);
        assert!(!old_metrics.contains("q5_trading_equity_usd"));
        assert!(!old_metrics.contains("q5_trading_net_pnl_usd"));
        assert!(old_metrics.contains("q5_portfolio_total_equity_usd 10000.00"));
        let _ = std::fs::remove_dir_all(&tmp_dir);
    }

    #[test]
    fn invalid_memory_is_visible_while_status_retains_valid_durable_balances() {
        let dir =
            std::env::temp_dir().join(format!("q5_http_blocked_state_{}", std::process::id()));
        std::fs::create_dir_all(&dir).unwrap();
        let engine = Arc::new(HftExecutionEngine::new_with_mirror(
            dir.join("state.json"),
            dir.join("mirror.json"),
        ));
        let server = DashboardServer::new(Arc::clone(&engine), &dir);
        let valid_cash = server.get_current_summary().balances.hft_cash_usd;
        engine.state.write().unwrap().balances.hft_cash_usd = f64::NAN;
        assert!(crate::research::snapshot(&engine, "test".into()).is_err());
        let blocked = server.get_current_summary();
        assert_eq!(blocked.balances.hft_cash_usd, valid_cash);
        assert!(blocked.execution_blocked_reason.is_some());
        assert!(!serde_json::to_string(&blocked)
            .unwrap()
            .contains("\"hft_cash_usd\":null"));
        engine.state.write().unwrap().balances.hft_cash_usd = valid_cash;
        assert!(server
            .get_current_summary()
            .execution_blocked_reason
            .is_none());
        assert!(crate::research::snapshot(&engine, "test".into()).is_ok());
        engine.state.write().unwrap().persistence_error = Some("Storage unavailable".into());
        assert_eq!(
            server.get_current_summary().persistence_error.as_deref(),
            Some("Storage unavailable")
        );
        assert!(crate::research::snapshot(&engine, "test".into()).is_err());
        engine.state.write().unwrap().persistence_error = None;
        std::fs::remove_dir_all(dir).unwrap();
    }

    #[test]
    fn http_and_websocket_endpoints_end_to_end() {
        let tmp_dir = std::env::temp_dir().join(format!("q5_http_ws_e2e_{}", std::process::id()));
        let _ = std::fs::create_dir_all(tmp_dir.join("dist"));
        std::fs::write(tmp_dir.join("index.html"), "<html>INDEX</html>").unwrap();
        std::fs::write(tmp_dir.join("login.html"), "<html>LOGIN</html>").unwrap();
        std::fs::write(tmp_dir.join("dist/app.js"), "console.log('ok');").unwrap();

        let mut engine = HftExecutionEngine::new_with_mirror(
            tmp_dir.join("portfolio_state.json"),
            tmp_dir.join("mirror.json"),
        );
        engine.hl_live = Arc::new(crate::hl_exchange::HlLiveExecutor::paper_for_test());
        let engine = Arc::new(engine);
        let mut server = DashboardServer::new(Arc::clone(&engine), &tmp_dir);
        std::fs::write(
            tmp_dir.join("credentials"),
            "USERNAME=admin\nPASSWORD=unit-test\n",
        )
        .unwrap();
        server.auth = Arc::new(AuthManager::new(tmp_dir.join("credentials")));
        server.poll_duration = Duration::from_millis(20);
        server.tick_duration = Duration::from_millis(50);
        let server = Arc::new(server);

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        let srv_thread = {
            let srv = Arc::clone(&server);
            std::thread::spawn(move || {
                let _ = srv.serve_listener(listener);
            })
        };

        let tok = server.auth.create_session_token("admin");
        let cookie = format!("q5_session={tok}");

        // Never accept a truncated/oversized header block or conflicting framing.
        for request in [
            "GET /api/status HTTP/1.1\r\nHost: localhost\r\n".to_string(),
            format!("GET /{} HTTP/1.1\r\n\r\n", "x".repeat(8192)),
            format!(
                "GET /login HTTP/1.1\r\nX-Long: {}\r\n\r\n",
                "x".repeat(8192)
            ),
            format!(
                "GET /login HTTP/1.1\r\n{}\r\n",
                "X-Test: value\r\n".repeat(65)
            ),
            "POST /api/login HTTP/1.1\r\nContent-Length: 0\r\nContent-Length: 2\r\n\r\n{}".into(),
            "GET /login HTTP/1.1\r\nMalformed header\r\n\r\n".into(),
        ] {
            let mut s = TcpStream::connect(addr).unwrap();
            s.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
            s.write_all(request.as_bytes()).unwrap();
            s.shutdown(std::net::Shutdown::Write).unwrap();
            let mut response = String::new();
            let _ = s.read_to_string(&mut response);
            assert!(response.starts_with("HTTP/1.1 400"), "{response}");
        }

        // 1. /dist/app.js served with application/javascript
        {
            let mut s = TcpStream::connect(addr).unwrap();
            write!(s, "GET /dist/app.js HTTP/1.1\r\nHost: localhost\r\n\r\n").unwrap();
            let mut resp = String::new();
            s.read_to_string(&mut resp).unwrap();
            assert!(resp.contains("200 OK"));
            assert!(resp.contains("application/javascript"));
            assert!(resp.contains("console.log('ok');"));
        }

        // Exercise the dashboard protocol with an explicitly disconnected executor.
        let control = |method: &str, route: &str, authenticated: bool| {
            let mut stream = TcpStream::connect(addr).unwrap();
            let session = if authenticated {
                format!("Cookie: {cookie}\r\n")
            } else {
                String::new()
            };
            write!(
                stream,
                "{method} /api/v5/{route} HTTP/1.1\r\nHost: localhost\r\n{session}Content-Length: 0\r\n\r\n"
            )
            .unwrap();
            let mut response = String::new();
            stream.read_to_string(&mut response).unwrap();
            let expected = if authenticated { "200" } else { "401" };
            assert!(response.starts_with(&format!("HTTP/1.1 {expected}")));
            serde_json::from_str::<serde_json::Value>(response.split_once("\r\n\r\n").unwrap().1)
                .unwrap()
        };
        control("GET", "live_readiness", false);
        control("POST", "kill_switch", false);
        let before = control("GET", "live_readiness", true);
        assert_eq!(before["active_mode"], "PAPER");
        assert_eq!(before["kill_switch_active"], false);
        assert_eq!(before["wallet_configured"], false);
        assert_eq!(
            control("POST", "kill_switch", true)["kill_switch_active"],
            true
        );
        assert_eq!(
            control("GET", "live_readiness", true)["kill_switch_active"],
            true
        );

        // 2. Authenticated status and metrics endpoints
        for authenticated in [false, true] {
            let mut s = TcpStream::connect(addr).unwrap();
            let cookie_header = if authenticated {
                format!("Cookie: {cookie}\r\n")
            } else {
                String::new()
            };
            write!(
                s,
                "GET /api/research HTTP/1.1\r\nHost: localhost\r\n{cookie_header}\r\n"
            )
            .unwrap();
            let mut response = String::new();
            s.read_to_string(&mut response).unwrap();
            if authenticated {
                assert!(response.starts_with("HTTP/1.1 200"));
                assert!(response.contains("Cache-Control: no-store"));
                let body: serde_json::Value =
                    serde_json::from_str(response.split_once("\r\n\r\n").unwrap().1).unwrap();
                assert_eq!(body["schema_version"], 1);
                assert!(body["captured_at_epoch"].as_f64().unwrap() > 0.0);
                assert!(body["candidates"].is_array());
                assert!(body["open_positions"].is_object());
            } else {
                assert!(response.starts_with("HTTP/1.1 401"));
                assert!(!response.contains("captured_at_epoch"));
            }
        }
        for status_path in ["/api/v5/status", "/api/status"] {
            let mut s = TcpStream::connect(addr).unwrap();
            write!(
                s,
                "GET {status_path} HTTP/1.1\r\nHost: localhost\r\nCookie: {cookie}\r\n\r\n"
            )
            .unwrap();
            let mut resp = String::new();
            s.read_to_string(&mut resp).unwrap();
            assert!(resp.contains("200 OK"));
            assert!(resp.contains("\"total_equity_usd\""));
        }

        for metrics_path in ["/metrics", "/api/metrics"] {
            let mut s = TcpStream::connect(addr).unwrap();
            write!(
                s,
                "GET {metrics_path} HTTP/1.1\r\nHost: localhost\r\nCookie: {cookie}\r\n\r\n"
            )
            .unwrap();
            let mut resp = String::new();
            s.read_to_string(&mut resp).unwrap();
            assert!(resp.contains("200 OK"));
            assert!(resp.contains("q5_rust_tick_processing_ns"));
            assert!(resp.contains("q5_io_uring_flush_ns"));
        }

        // 3. RFC 6455 WebSocket push + masked Ping/Pong + Close on /ws
        {
            let ws_path = "/ws";
            let mut s = TcpStream::connect(addr).unwrap();
            s.set_read_timeout(Some(Duration::from_secs(2))).unwrap();
            write!(
                s,
                "GET {ws_path} HTTP/1.1\r\n\
                 Host: localhost\r\n\
                 Upgrade: websocket\r\n\
                 Connection: Upgrade\r\n\
                 Sec-WebSocket-Version: 13\r\n\
                 Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==\r\n\
                 Cookie: {cookie}\r\n\r\n"
            )
            .unwrap();
            let mut hdr = Vec::new();
            let mut b = [0u8; 1];
            while !hdr.ends_with(b"\r\n\r\n") {
                s.read_exact(&mut b).unwrap();
                hdr.push(b[0]);
            }
            let hdr_str = String::from_utf8_lossy(&hdr);
            assert!(hdr_str.contains("101 Switching Protocols"));
            assert!(hdr_str.contains("s3pPLMBiTxaQ9kYGzzhZRbK+xOo="));

            // Read initial JSON push frame
            let mut fh = [0u8; 2];
            s.read_exact(&mut fh).unwrap();
            assert_eq!(fh[0] & 0x0F, 1);
            let len = match fh[1] {
                126 => {
                    let mut ext = [0u8; 2];
                    s.read_exact(&mut ext).unwrap();
                    u16::from_be_bytes(ext) as usize
                }
                127 => {
                    let mut ext = [0u8; 8];
                    s.read_exact(&mut ext).unwrap();
                    u64::from_be_bytes(ext) as usize
                }
                n => n as usize,
            };
            let mut payload = vec![0u8; len];
            s.read_exact(&mut payload).unwrap();
            let txt = String::from_utf8(payload).unwrap();
            assert!(txt.contains("\"total_equity_usd\""));

            // Send masked Ping frame -> expect Pong
            let mask = [1u8, 2, 3, 4];
            let ping = [
                0x89,
                0x82,
                mask[0],
                mask[1],
                mask[2],
                mask[3],
                b'o' ^ mask[0],
                b'k' ^ mask[1],
            ];
            s.write_all(&ping).unwrap();
            s.read_exact(&mut fh).unwrap();
            assert_eq!(fh[0] & 0x0F, 10);
            assert_eq!(fh[1], 2);
            let mut pong_body = [0u8; 2];
            s.read_exact(&mut pong_body).unwrap();
            assert_eq!(&pong_body, b"ok");

            // Send masked Close(1000) -> expect Close(1000)
            let c_bytes = 1000u16.to_be_bytes();
            let close_frame = [
                0x88,
                0x82,
                mask[0],
                mask[1],
                mask[2],
                mask[3],
                c_bytes[0] ^ mask[0],
                c_bytes[1] ^ mask[1],
            ];
            s.write_all(&close_frame).unwrap();
            s.read_exact(&mut fh).unwrap();
            assert_eq!(fh[0] & 0x0F, 8);
        }

        server.stop_flag.store(true, Ordering::Relaxed);
        let _ = TcpStream::connect(addr);
        let _ = srv_thread.join();
        let _ = std::fs::remove_dir_all(&tmp_dir);
    }
}

//! Read-only JSONL quote bridge for the isolated whale-flow research observer.
//!
//! One request per line (at most 64 KiB):
//! {"candidates":[DiscoveredTokenCandidate],"conversion":{"price_usd":86.0,
//! "observed_at_epoch":1794289435.0}}
//! One response per request: {"quotes": [...], "completed_at_epoch": ...,
//! "requested_candidates": ..., "status": ..., "error": optional_code}.
//!
//! WHALE_RPC_URL optionally overrides the existing oracle's endpoint selection.
//! Credentials are resolved by that oracle; URLs and provider errors are never
//! emitted. The oracle uses processed account reads and may use public fallback
//! RPCs. This process never constructs an engine, mutates portfolio state,
//! signs a transaction, or submits an order. The caller must supply the actual
//! independently observed FX timestamp; it is never refreshed here.

use serde::{Deserialize, Serialize};
use std::collections::HashSet;
use std::io::{self, BufRead, BufReader, Write};
use web3_quant_core::config::MAX_TAPE_STALENESS_SECONDS;
use web3_quant_core::engine::{DiscoveredTokenCandidate, PoolTapeObservation};
use web3_quant_core::oracle::{QuoteConversion, SolanaOnChainOracle};
use web3_quant_core::util::now_epoch_seconds;

const MAX_LINE_BYTES: usize = 64 * 1024;
const MAX_CANDIDATES: usize = 16;

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Conversion {
    price_usd: f64,
    observed_at_epoch: f64,
}

#[derive(Debug, Deserialize)]
#[serde(deny_unknown_fields)]
struct Request {
    candidates: Vec<DiscoveredTokenCandidate>,
    conversion: Conversion,
}

#[derive(Serialize)]
struct Response {
    quotes: Vec<PoolTapeObservation>,
    completed_at_epoch: f64,
    requested_candidates: usize,
    status: &'static str,
    #[serde(skip_serializing_if = "Option::is_none")]
    error: Option<&'static str>,
}

impl Response {
    fn error(error: &'static str, requested_candidates: usize) -> Self {
        Self {
            quotes: vec![],
            completed_at_epoch: now_epoch_seconds(),
            requested_candidates,
            status: "error",
            error: Some(error),
        }
    }
}

enum Line {
    Data(Vec<u8>),
    TooLong,
}

/// Drain oversized lines without ever allocating their full contents. Continue
/// at the next newline, preserving request/response framing after bad input.
fn read_line_bounded(reader: &mut impl BufRead) -> io::Result<Option<Line>> {
    let mut output = Vec::new();
    let mut too_long = false;
    let mut saw_bytes = false;
    loop {
        let available = reader.fill_buf()?;
        if available.is_empty() {
            return Ok(if !saw_bytes {
                None
            } else if too_long {
                Some(Line::TooLong)
            } else {
                Some(Line::Data(output))
            });
        }
        saw_bytes = true;
        let newline = available.iter().position(|byte| *byte == b'\n');
        let count = newline.unwrap_or(available.len());
        if !too_long {
            if output.len().saturating_add(count) > MAX_LINE_BYTES {
                output.clear();
                too_long = true;
            } else {
                output.extend_from_slice(&available[..count]);
            }
        }
        reader.consume(count + usize::from(newline.is_some()));
        if newline.is_some() {
            return Ok(Some(if too_long {
                Line::TooLong
            } else {
                Line::Data(output)
            }));
        }
    }
}

fn address_syntax_valid(address: &str) -> bool {
    const BASE58: &[u8] = b"123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz";
    (32..=44).contains(&address.len()) && address.bytes().all(|byte| BASE58.contains(&byte))
}

fn parse_request(raw: &[u8], now: f64) -> Result<Request, &'static str> {
    if raw.len() > MAX_LINE_BYTES {
        return Err("request_too_large");
    }
    let request: Request = serde_json::from_slice(raw).map_err(|_| "invalid_json_request")?;
    if request.candidates.len() > MAX_CANDIDATES {
        return Err("too_many_candidates");
    }
    let conversion = &request.conversion;
    if !now.is_finite()
        || now <= 0.0
        || !conversion.price_usd.is_finite()
        || conversion.price_usd <= 0.0
        || !conversion.observed_at_epoch.is_finite()
        || conversion.observed_at_epoch <= 0.0
        || conversion.observed_at_epoch > now
    {
        return Err("invalid_conversion");
    }
    if now - conversion.observed_at_epoch > MAX_TAPE_STALENESS_SECONDS {
        return Err("stale_conversion");
    }
    let mut markets = HashSet::new();
    for candidate in &request.candidates {
        if candidate.chain != "solana"
            || !address_syntax_valid(&candidate.pool_address)
            || !address_syntax_valid(&candidate.token_address)
            || candidate.symbol.len() > 128
            || !candidate.price_usd.is_finite()
            || candidate.price_usd < 0.0
            || !candidate.liquidity_usd.is_finite()
            || candidate.liquidity_usd < 0.0
            || !candidate.price_change_5m_pct.is_finite()
            || !candidate.price_change_1h_pct.is_finite()
        {
            return Err("invalid_candidate");
        }
        if !markets.insert((&candidate.pool_address, &candidate.token_address)) {
            return Err("duplicate_candidate");
        }
    }
    Ok(request)
}

fn fetch(oracle: &SolanaOnChainOracle, request: Request) -> Response {
    let requested_candidates = request.candidates.len();
    let conversion = QuoteConversion {
        price_usd: request.conversion.price_usd,
        observed_at_epoch: request.conversion.observed_at_epoch,
    };
    // Input-side FX can become stale during RPC/metadata fetches. The oracle
    // retains this exact timestamp and rejects stale WSOL conversions; do not
    // substitute now_epoch_seconds() or the request completion time here.
    let mut quotes: Vec<_> = oracle
        .fetch_live_onchain_tape_with_conversion(&request.candidates, conversion, 0)
        .into_values()
        .collect();
    quotes.sort_by(|a, b| {
        (&a.pool_address, &a.token_address).cmp(&(&b.pool_address, &b.token_address))
    });
    let status = if quotes.len() == requested_candidates {
        "ok"
    } else if quotes.is_empty() {
        "unavailable"
    } else {
        "partial"
    };
    Response {
        quotes,
        completed_at_epoch: now_epoch_seconds(),
        requested_candidates,
        status,
        error: (status != "ok").then_some("quote_unavailable"),
    }
}

fn write_response(writer: &mut impl Write, response: &Response) -> io::Result<()> {
    serde_json::to_writer(&mut *writer, response).map_err(io::Error::other)?;
    writer.write_all(b"\n")?;
    writer.flush()
}

fn run() -> io::Result<()> {
    let rpc_url = std::env::var("WHALE_RPC_URL")
        .ok()
        .filter(|value| !value.trim().is_empty());
    let oracle = SolanaOnChainOracle::new(rpc_url);
    let stdin = io::stdin();
    let stdout = io::stdout();
    let mut reader = BufReader::new(stdin.lock());
    let mut writer = stdout.lock();
    while let Some(line) = read_line_bounded(&mut reader)? {
        let response = match line {
            Line::TooLong => Response::error("request_too_large", 0),
            Line::Data(raw) => match parse_request(&raw, now_epoch_seconds()) {
                Ok(request) => fetch(&oracle, request),
                Err(error) => Response::error(error, 0),
            },
        };
        write_response(&mut writer, &response)?;
    }
    Ok(())
}

fn main() {
    if run().is_err() {
        // Never print the underlying I/O/RPC error or request payload.
        eprintln!("research_quote_io_error");
        std::process::exit(1);
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use serde_json::{json, Value};
    use std::io::Cursor;

    fn request() -> Value {
        json!({
            "candidates": [{
                "chain": "solana", "pool_address": "11111111111111111111111111111111",
                "token_address": "So11111111111111111111111111111111111111112",
                "symbol": "TEST", "price_usd": 0.0, "liquidity_usd": 0.0,
                "price_change_5m_pct": 0.0, "price_change_1h_pct": 0.0,
                "buys_5m": 0, "sells_5m": 0
            }],
            "conversion": {"price_usd": 86.5, "observed_at_epoch": 1000.0}
        })
    }

    fn parse(value: &Value) -> Result<Request, &'static str> {
        parse_request(&serde_json::to_vec(value).unwrap(), 1001.0)
    }

    #[test]
    fn preserves_observed_conversion_time() {
        let parsed = parse(&request()).unwrap();
        assert_eq!(parsed.conversion.observed_at_epoch, 1000.0);
        assert_eq!(parsed.conversion.price_usd, 86.5);
        assert_eq!(parsed.candidates.len(), 1);
    }

    #[test]
    fn rejects_stale_future_missing_and_nonpositive_conversion() {
        for timestamp in [0.0, -1.0, 1002.0] {
            let mut value = request();
            value["conversion"]["observed_at_epoch"] = json!(timestamp);
            assert_eq!(parse(&value).unwrap_err(), "invalid_conversion");
        }
        let mut value = request();
        value["conversion"]["observed_at_epoch"] = json!(997.0);
        assert_eq!(parse(&value).unwrap_err(), "stale_conversion");
        value["conversion"]["price_usd"] = json!(0.0);
        assert_eq!(parse(&value).unwrap_err(), "invalid_conversion");
        value["conversion"]
            .as_object_mut()
            .unwrap()
            .remove("observed_at_epoch");
        assert_eq!(parse(&value).unwrap_err(), "invalid_json_request");
    }

    #[test]
    fn rejects_nonfinite_json_without_echoing_secret_content() {
        for raw in [
            br#"{"candidates":[],"conversion":{"price_usd":NaN,"observed_at_epoch":1000}}"#
                .as_slice(),
            br#"{"candidates":[],"conversion":{"price_usd":1e999,"observed_at_epoch":1000}}"#
                .as_slice(),
            b"secret-key-invalid-json".as_slice(),
        ] {
            assert_eq!(
                parse_request(raw, 1001.0).unwrap_err(),
                "invalid_json_request"
            );
        }
    }

    #[test]
    fn bounds_count_and_rejects_invalid_or_duplicate_candidates() {
        let mut value = request();
        value["candidates"] = json!(vec![value["candidates"][0].clone(); 17]);
        assert_eq!(parse(&value).unwrap_err(), "too_many_candidates");
        value["candidates"] = json!(vec![value["candidates"][0].clone(); 2]);
        assert_eq!(parse(&value).unwrap_err(), "duplicate_candidate");
        value = request();
        value["candidates"][0]["pool_address"] = json!("https://invalid/?secret=key");
        assert_eq!(parse(&value).unwrap_err(), "invalid_candidate");
        value = request();
        value["candidates"][0]["chain"] = json!("ethereum");
        assert_eq!(parse(&value).unwrap_err(), "invalid_candidate");
    }

    #[test]
    fn oversized_line_is_drained_then_valid_request_remains_framed() {
        let mut input = vec![b'x'; MAX_LINE_BYTES + 1];
        input.push(b'\n');
        input.extend(serde_json::to_vec(&request()).unwrap());
        input.push(b'\n');
        let mut reader = BufReader::with_capacity(17, Cursor::new(input));
        assert!(matches!(
            read_line_bounded(&mut reader).unwrap(),
            Some(Line::TooLong)
        ));
        let Some(Line::Data(raw)) = read_line_bounded(&mut reader).unwrap() else {
            panic!("next request missing");
        };
        assert!(parse_request(&raw, 1001.0).is_ok());
        assert!(read_line_bounded(&mut reader).unwrap().is_none());
    }

    #[test]
    fn empty_and_exact_limit_lines_are_bounded() {
        let mut input = vec![b'\n'];
        input.extend(vec![b' '; MAX_LINE_BYTES]);
        let mut reader = Cursor::new(input);
        assert!(
            matches!(read_line_bounded(&mut reader).unwrap(), Some(Line::Data(raw)) if raw.is_empty())
        );
        assert!(
            matches!(read_line_bounded(&mut reader).unwrap(), Some(Line::Data(raw)) if raw.len() == MAX_LINE_BYTES)
        );
        assert!(read_line_bounded(&mut reader).unwrap().is_none());
    }

    #[test]
    fn empty_request_does_not_access_rpc_and_response_is_jsonl() {
        let mut value = request();
        value["candidates"] = json!([]);
        let oracle = SolanaOnChainOracle::new(Some("http://127.0.0.1:1".into()));
        let response = fetch(&oracle, parse(&value).unwrap());
        assert!(response.quotes.is_empty());
        assert_eq!(response.status, "ok");
        let mut output = Vec::new();
        write_response(&mut output, &response).unwrap();
        assert!(output.ends_with(b"\n"));
        let decoded: Value = serde_json::from_slice(&output).unwrap();
        assert!(decoded["completed_at_epoch"].as_f64().unwrap() > 0.0);
        assert!(decoded.get("error").is_none());
    }
}

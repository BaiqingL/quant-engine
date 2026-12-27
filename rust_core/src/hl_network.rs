//! One network selection for market data, account requests and order routing.
//! Explicit legacy SOL-only WebSocket endpoints remain supported.

use crate::hl_exchange::HL_MAINNET_API_BASE;
#[cfg(test)]
use crate::hl_exchange::HL_TESTNET_API_BASE;
use std::sync::OnceLock;

const MAIN_WS: &str = "wss://api.hyperliquid.xyz/ws";
const TEST_WS: &str = "wss://api.hyperliquid-testnet.xyz/ws";

pub(crate) struct Network {
    pub base: String,
    pub info: String,
    pub exchange: String,
    pub socket: String,
    pub mainnet: bool,
}

impl Network {
    fn select(base: &str, socket: Option<&str>) -> Self {
        let base = base.trim().trim_end_matches('/');
        let mainnet = !base.contains("testnet");
        let socket = socket
            .map(str::trim)
            .filter(|s| !s.is_empty())
            .unwrap_or(if mainnet { MAIN_WS } else { TEST_WS });
        Self {
            base: base.to_owned(),
            info: format!("{base}/info"),
            exchange: format!("{base}/exchange"),
            socket: socket.to_owned(),
            mainnet,
        }
    }

    pub fn socket_mismatch(&self) -> bool {
        (self.mainnet && self.socket == TEST_WS) || (!self.mainnet && self.socket == MAIN_WS)
    }
}

pub(crate) fn is_perp_socket(socket: &str) -> bool {
    matches!(socket, MAIN_WS | TEST_WS)
}

pub(crate) fn configured() -> &'static Network {
    static CONFIG: OnceLock<Network> = OnceLock::new();
    CONFIG.get_or_init(|| {
        let base = std::env::var("HL_API_BASE_URL").unwrap_or_else(|_| HL_MAINNET_API_BASE.into());
        let socket = std::env::var("HL_WS_URL")
            .ok()
            .or_else(|| crate::util::load_dotenv_map().remove("HL_WS_URL"));
        Network::select(&base, socket.as_deref())
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn official_networks_use_matching_candles_metadata_orders_and_books() {
        let main = Network::select(HL_MAINNET_API_BASE, None);
        assert_eq!(main.info, crate::hl_perp::HL_INFO_URL);
        assert_eq!(main.exchange, crate::hl_perp::HL_TRADE_ENDPOINT);
        assert_eq!(main.socket, MAIN_WS);
        assert!(!main.socket_mismatch());
        let test = Network::select(&format!(" {HL_TESTNET_API_BASE}/ "), None);
        assert!(!test.mainnet);
        assert_eq!(test.info, "https://api.hyperliquid-testnet.xyz/info");
        assert_eq!(
            test.exchange,
            "https://api.hyperliquid-testnet.xyz/exchange"
        );
        assert_eq!(test.socket, TEST_WS);
        assert!(is_perp_socket(&test.socket));
        assert!(!test.socket_mismatch());
        assert!(Network::select(HL_TESTNET_API_BASE, Some(MAIN_WS)).socket_mismatch());
        assert!(Network::select(HL_MAINNET_API_BASE, Some(TEST_WS)).socket_mismatch());
    }
}

"""Bounded, concurrent Solana DEX pool discovery for the HFT engine."""
import math
import time
from concurrent.futures import ThreadPoolExecutor
from config import AppConfig
from network.http_client import HttpSession

GECKOTERMINAL_BASE = 'https://api.geckoterminal.com/api/v2'


class AutoDiscoveryEngine:
    def __init__(self, config=None):
        self.config = config or AppConfig()
        self.session = HttpSession()

    def discover_dex_tokens_and_wallets(self):
        root = f'{GECKOTERMINAL_BASE}/networks/solana'
        urls = [f'{root}/trending_pools?include=base_token&duration={window}&page={pg}' for window in ('5m', '1h', '6h') for pg in (1, 2)]
        urls.append(f'{root}/pools?include=base_token&sort=h6_tx_count_desc')

        def fetch(url):
            try:
                response = self.session.get(url, timeout=6)
                response.raise_for_status()
                return response.json().get('data') or []
            except Exception:
                return []

        seen, pools = set(), []
        with ThreadPoolExecutor(max_workers=4) as executor:
            pages = list(executor.map(fetch, urls))
        for page in pages:
            for pool in page:
                try:
                    attr = pool.get('attributes') or {}
                    rel = pool['relationships']['base_token']['data']['id']
                    if not rel.startswith('solana_'):
                        continue
                    address = attr['address']
                    price = float(attr.get('base_token_price_usd') or 0)
                    liquidity = float(attr.get('reserve_in_usd') or 0)
                    if address in seen or not address or not math.isfinite(price) or not math.isfinite(liquidity):
                        continue
                    if price <= 0 or liquidity < self.config.hft.min_pool_liquidity_usd:
                        continue
                    seen.add(address)
                    changes = attr.get('price_change_percentage') or {}
                    tx = (attr.get('transactions') or {}).get('m5') or {}
                    pools.append({'chain': 'solana', 'pool_address': address,
                        'token_address': rel.split('_', 1)[1],
                        'symbol': str(attr.get('name', '')).split(' / ')[0],
                        'price_usd': price, 'liquidity_usd': liquidity,
                        'price_change_5m_pct': float(changes.get('m5') or 0),
                        'price_change_1h_pct': float(changes.get('h1') or 0),
                        'price_change_6h_pct': float(changes.get('h6') or 0),
                        'buys_5m': int(tx.get('buys') or 0),
                        'sells_5m': int(tx.get('sells') or 0)})
                except (KeyError, TypeError, ValueError):
                    continue
        pools.sort(key=lambda p: (p['buys_5m'], p['liquidity_usd']), reverse=True)
        return {'solana_breakout_tokens': pools}

    def run_full_discovery(self):
        return {'generated_at': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
                'architecture': self.config.architecture,
                'dex_markets': self.discover_dex_tokens_and_wallets()}

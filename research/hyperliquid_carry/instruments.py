"""Frozen instrument assumptions for the registered carry paper cohorts."""
from __future__ import annotations

from dataclasses import dataclass
from fractions import Fraction as F

from research.kraken_perpetual_paper.ledger import exact_positive


@dataclass(frozen=True)
class Instrument:
    market: str
    spot_asset: str
    spot_token_id: str
    spot_size_decimals: int
    perpetual_size_decimals: int
    maintenance_fraction: F
    first_tier_limit: F | None

    @property
    def spot_lot(self):
        return F(1, 10 ** self.spot_size_decimals)

    @property
    def perpetual_lot(self):
        return F(1, 10 ** self.perpetual_size_decimals)


_INSTRUMENTS = {
    "BTC": Instrument("BTC", "UBTC", "0x8f254b963e8468305d409b33aa137c67",
                      5, 5, F(1, 80), F(150_000_000)),
    "HYPE": Instrument("HYPE", "HYPE", "0x0d01dc56dcaaca66ad901c959b4011ec",
                       2, 2, F(1, 20), F(20_000_000)),
    "XMR": Instrument("XMR", "XMR1", "0xbb2057659bd378d17e2e151bb04bdcaa",
                      2, 3, F(1, 10), None),
}


def instrument(market="BTC"):
    if not isinstance(market, str) or market not in _INSTRUMENTS:
        raise ValueError("Unsupported carry market")
    return _INSTRUMENTS[market]


def _power_of_ten(exponent):
    return F(10 ** exponent) if exponent >= 0 else F(1, 10 ** -exponent)


def outward_price(value, side, leg, market="BTC"):
    """Round a positive price outward on the cohort's frozen execution grid.

    BTC retains its original integer grid. Other markets use at most five
    significant figures and the native decimal limit, including the integer exception.
    A sell rounded to zero is returned as zero and rejected by Trade validation.
    This also permits its use as a conservative lower bound in sizing.
    """
    exact_positive(value, "Price")
    profile = instrument(market)
    if side not in ("buy", "sell") or leg not in ("spot", "perpetual"):
        raise ValueError("Invalid price leg or side")
    quantum = F(1)
    if market != "BTC":
        decimals = (8 - profile.spot_size_decimals if leg == "spot"
                    else 6 - profile.perpetual_size_decimals)
        magnitude = len(str(value.numerator)) - len(str(value.denominator))
        if value < _power_of_ten(magnitude):
            magnitude -= 1
        quantum = min(F(1), max(_power_of_ten(-decimals),
                               _power_of_ten(magnitude - 4)))
    steps = value // quantum
    if side == "buy" and value != steps * quantum:
        steps += 1
    return steps * quantum

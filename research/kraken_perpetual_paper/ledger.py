"""Exact, immutable accounting for a USD-funded PF_XBTUSD paper portfolio.

Prices and wallet balances are USD, quantities are BTC, and timestamps are UTC
epoch nanoseconds. All financial inputs are Fractions. Entry sizing uses the
0.0001 BTC lot and the model's own prior 30-day gross trading volume. The taker
schedule is the current-cost assumption captured from https://www.kraken.com/pro/fees
on 2026-11-11, including the strictly greater than $5 billion final threshold.

Funding inputs are signed absolute USD per BTC per hour. Positive rates debit
long positions. Kraken's historical rate timestamp starts its effective hour.
Funding accrues continuously and settles at an hour boundary or position change.
The input rate already includes its calculation-time index conversion.
https://docs.kraken.com/api-reference/historical-funding-rates/historical-funding-rates.md
https://support.kraken.com/articles/4844359082772-linear-multi-collateral-derivatives-contract-specifications

These helpers preserve the audited dated-futures accounting and perpetual funding
arithmetic, with an explicit position cursor for exact partial-hour settlement.
Reference prices, adverse execution costs and margin schedules are caller-supplied
research assumptions. Margin bounds describe conditional headroom and leave the
liquidation execution outcome to independently observed evidence.
"""

from dataclasses import dataclass, replace
from fractions import Fraction
from typing import Sequence


ZERO = Fraction(0)
ONE = Fraction(1)
SECOND_NS = 1_000_000_000
HOUR_NS = 3600 * SECOND_NS
DAY_NS = 24 * HOUR_NS
FUTURES_LOT = Fraction(1, 10_000)
FUTURES_THRESHOLDS = (
    0, 5_000_000, 10_000_000, 15_000_000, 25_000_000, 40_000_000,
    50_000_000, 75_000_000, 100_000_000, 150_000_000, 250_000_000,
    300_000_000, 400_000_000, 500_000_000, 1_000_000_000, 2_000_000_000,
)
FUTURES_TAKER_BPS = (
    "5", "4.5", "4", "3.5", "3", "2.75", "2.5", "2.25",
    "2", "1.8", "1.75", "1.7", "1.6", "1.5", "1.35", "1.3",
)


def exact_nonnegative(value: Fraction, label: str) -> None:
    if not isinstance(value, Fraction) or value < 0:
        raise ValueError(f"{label} must be a nonnegative Fraction")


def exact_positive(value: Fraction, label: str) -> None:
    exact_nonnegative(value, label)
    if value == 0:
        raise ValueError(f"{label} must be positive")


def rate(value: Fraction, label: str) -> None:
    exact_nonnegative(value, label)
    if value >= 1:
        raise ValueError(f"{label} must be below one")


def timestamp_ns(value: int) -> None:
    if type(value) is not int or value < 0:
        raise ValueError("Timestamp must be nonnegative integer epoch nanoseconds")


@dataclass(frozen=True)
class Volume:
    timestamp_ns: int
    gross_usd: Fraction

    def __post_init__(self) -> None:
        timestamp_ns(self.timestamp_ns)
        exact_nonnegative(self.gross_usd, "Gross volume")


def prior_volume(history: Sequence[Volume], at_ns: int) -> Fraction:
    """Gross fills in (at_ns - 30 days, at_ns], recorded before this order.

    Previously recorded legs at the same timestamp qualify for the next leg.
    Funding cashflows leave this trading history unchanged.
    """
    timestamp_ns(at_ns)
    for item in history:
        if not isinstance(item, Volume) or item.timestamp_ns > at_ns:
            raise ValueError("Fee history contains an invalid or future fill")
    return sum(
        (item.gross_usd for item in history if item.timestamp_ns > at_ns - 30 * DAY_NS),
        ZERO,
    )


def futures_taker_rate(volume: Fraction) -> Fraction:
    """Frozen 2026-11-11 taker schedule from this model's prior gross volume."""
    exact_nonnegative(volume, "Qualifying futures volume")
    if volume > 5_000_000_000:
        return Fraction("1.25") / 10_000
    return max(
        (threshold, Fraction(bps) / 10_000)
        for threshold, bps in zip(FUTURES_THRESHOLDS, FUTURES_TAKER_BPS)
        if volume >= threshold
    )[1]


def funded_quantity(
    cash: Fraction, executed_price: Fraction, fee: Fraction,
    lot: Fraction = FUTURES_LOT,
) -> Fraction:
    """Largest lot-rounded quantity whose executed notional plus fee fits cash."""
    exact_nonnegative(cash, "Cash")
    exact_positive(executed_price, "Executed price")
    exact_positive(lot, "Lot increment")
    rate(fee, "Trading fee")
    return (cash // (executed_price * (ONE + fee) * lot)) * lot


@dataclass(frozen=True)
class LongPosition:
    symbol: str
    quantity: Fraction
    entry_price: Fraction
    opened_at_ns: int
    funding_accrued_until_ns: int

    def __post_init__(self) -> None:
        if not isinstance(self.symbol, str) or not self.symbol:
            raise ValueError("An open position requires its contract symbol")
        exact_positive(self.quantity, "Open quantity")
        exact_positive(self.entry_price, "Entry price")
        timestamp_ns(self.opened_at_ns)
        timestamp_ns(self.funding_accrued_until_ns)
        if self.funding_accrued_until_ns < self.opened_at_ns:
            raise ValueError("Funding cursor precedes entry")


@dataclass(frozen=True)
class Ledger:
    """Derivative wallet cash, fixed position and this portfolio's gross fills."""

    cash: Fraction
    position: LongPosition | None = None
    volume: tuple[Volume, ...] = ()

    def __post_init__(self) -> None:
        if not isinstance(self.cash, Fraction):
            raise ValueError("Ledger cash must be an exact Fraction")
        if self.position is not None and not isinstance(self.position, LongPosition):
            raise ValueError("Invalid ledger position")
        if type(self.volume) is not tuple or any(not isinstance(item, Volume) for item in self.volume):
            raise ValueError("Ledger volume must be an immutable tuple of fills")


@dataclass(frozen=True)
class Fill:
    timestamp_ns: int
    symbol: str
    side: str
    quantity: Fraction
    raw_price: Fraction
    executed_price: Fraction
    fee_rate: Fraction
    fee_usd: Fraction
    gross_usd: Fraction


def equity(ledger: Ledger, mark: Fraction | None = None) -> Fraction:
    """Wallet plus unrealized trading PnL after funding already booked in cash."""
    if ledger.position is None:
        return ledger.cash
    if mark is None:
        raise ValueError("An open position requires a mark")
    exact_positive(mark, "Mark price")
    position = ledger.position
    return ledger.cash + position.quantity * (mark - position.entry_price)


def funding_residual(ledger: Ledger) -> Fraction:
    """Cash less entry notional, so marked equity equals residual plus q * mark."""
    if ledger.position is None:
        return ledger.cash
    return ledger.cash - ledger.position.quantity * ledger.position.entry_price


def open_long(
    ledger: Ledger, symbol: str, raw_price: Fraction,
    adverse: Fraction, at_ns: int,
) -> tuple[Ledger, Fill | None]:
    """Enter with fee-inclusive funding and fixed 0.0001 BTC lot rounding.

    At the execution price, post-fee notional/equity is at most one. A quantity
    below one lot returns the original cash state and an absent fill.
    """
    timestamp_ns(at_ns)
    if ledger.position is not None:
        raise ValueError("Close the held contract before opening a new one")
    if not isinstance(symbol, str) or not symbol:
        raise ValueError("An open position requires its contract symbol")
    exact_positive(raw_price, "Raw execution reference")
    rate(adverse, "Adverse fraction")
    fee = futures_taker_rate(prior_volume(ledger.volume, at_ns))
    executed = raw_price * (ONE + adverse)
    quantity = funded_quantity(ledger.cash, executed, fee)
    if quantity == 0:
        return ledger, None
    gross = quantity * executed
    fee_usd = gross * fee
    fill = Fill(at_ns, symbol, "buy", quantity, raw_price, executed, fee, fee_usd, gross)
    updated = Ledger(
        ledger.cash - fee_usd,
        LongPosition(symbol, quantity, executed, at_ns, at_ns),
        ledger.volume + (Volume(at_ns, gross),),
    )
    return updated, fill


def close_long(
    ledger: Ledger, raw_price: Fraction, adverse: Fraction, at_ns: int,
) -> tuple[Ledger, Fill]:
    """Close fixed units after funding has been settled through at_ns."""
    timestamp_ns(at_ns)
    if ledger.position is None:
        raise ValueError("A close requires an open position")
    if ledger.position.funding_accrued_until_ns != at_ns:
        raise ValueError("Settle funding through the close timestamp")
    exact_positive(raw_price, "Raw execution reference")
    rate(adverse, "Adverse fraction")
    fee = futures_taker_rate(prior_volume(ledger.volume, at_ns))
    executed = raw_price * (ONE - adverse)
    position = ledger.position
    gross = position.quantity * executed
    fee_usd = gross * fee
    cash = ledger.cash + position.quantity * (executed - position.entry_price) - fee_usd
    fill = Fill(
        at_ns, position.symbol, "sell", position.quantity,
        raw_price, executed, fee, fee_usd, gross,
    )
    return Ledger(cash, None, ledger.volume + (Volume(at_ns, gross),)), fill


@dataclass(frozen=True)
class FundingPeriod:
    """Absolute USD/BTC/hour rate effective in [start_ns, start_ns + HOUR_NS)."""

    start_ns: int
    absolute_usd_per_btc_hour: Fraction

    def __post_init__(self) -> None:
        timestamp_ns(self.start_ns)
        if self.start_ns % HOUR_NS:
            raise ValueError("Funding start must be an aligned UTC hour")
        if not isinstance(self.absolute_usd_per_btc_hour, Fraction):
            raise ValueError("Absolute funding rate must be an exact Fraction")


class MissingFundingRate(ValueError):
    """A positive-duration held interval lacks its effective-hour rate."""

    def __init__(self, start_ns: int):
        self.period_start_ns = start_ns - start_ns % HOUR_NS
        super().__init__(f"Missing funding rate for hour {self.period_start_ns}")


def long_cashflow(
    quantity: Fraction, period: FundingPeriod, held_start_ns: int, held_end_ns: int,
) -> Fraction:
    """Exact funding over the holding interval's overlap with one effective hour."""
    exact_nonnegative(quantity, "Quantity")
    timestamp_ns(held_start_ns)
    timestamp_ns(held_end_ns)
    if held_start_ns > held_end_ns:
        raise ValueError("Holding interval ends before it starts")
    overlap = max(
        0,
        min(held_end_ns, period.start_ns + HOUR_NS) - max(held_start_ns, period.start_ns),
    )
    return -quantity * period.absolute_usd_per_btc_hour * Fraction(overlap, HOUR_NS)


def accrue(
    ledger: Ledger, period: FundingPeriod | None, interval_end_ns: int,
) -> tuple[Ledger, Fraction]:
    """Settle funding from the held position's cursor through interval_end_ns.

    Process each crossed hour in order. Repeating the current endpoint is an
    exact no-op, including when its rate is unavailable. A missing required rate
    raises MissingFundingRate with the immutable input state intact. Updating the
    cursor, cash and fixed position happens in one returned Ledger value.
    """
    timestamp_ns(interval_end_ns)
    position = ledger.position
    if position is None:
        return ledger, ZERO
    start_ns = position.funding_accrued_until_ns
    if interval_end_ns < start_ns:
        raise ValueError("Funding endpoint precedes the accrued cursor")
    if interval_end_ns == start_ns:
        return ledger, ZERO
    if period is None:
        raise MissingFundingRate(start_ns)
    if not isinstance(period, FundingPeriod):
        raise ValueError("Invalid funding period")
    if not period.start_ns <= start_ns < interval_end_ns <= period.start_ns + HOUR_NS:
        raise ValueError("Accrual interval is outside the supplied funding hour")
    change = long_cashflow(position.quantity, period, start_ns, interval_end_ns)
    updated = Ledger(
        ledger.cash + change,
        replace(position, funding_accrued_until_ns=interval_end_ns),
        ledger.volume,
    )
    return updated, change


def value_with_accrued_funding(
    ledger: Ledger, mark: Fraction | None, accrued_cashflow: Fraction,
) -> Fraction:
    """Value a signed funding amount that has accrued beyond the ledger cursor."""
    if not isinstance(accrued_cashflow, Fraction):
        raise ValueError("Accrued cashflow must be an exact Fraction")
    if ledger.position is None and accrued_cashflow:
        raise ValueError("Flat state cannot have unsettled position funding")
    return equity(ledger, mark) + accrued_cashflow


def margin_headroom(ledger: Ledger, mark: Fraction, requirement_rate: Fraction) -> Fraction:
    """USD equity less the caller's margin fraction times executed entry notional."""
    rate(requirement_rate, "Margin requirement")
    if ledger.position is None:
        return ledger.cash
    required = requirement_rate * ledger.position.quantity * ledger.position.entry_price
    return equity(ledger, mark) - required


def critical_mark(ledger: Ledger, maintenance_rate: Fraction) -> Fraction | None:
    """Mark at zero maintenance headroom under the supplied entry-notional rule."""
    rate(maintenance_rate, "Maintenance margin")
    if ledger.position is None:
        return None
    position = ledger.position
    return maintenance_rate * position.entry_price - funding_residual(ledger) / position.quantity


@dataclass(frozen=True)
class MarginEnvelope:
    minimum_headroom_lower: Fraction
    minimum_headroom_upper: Fraction
    opening_headroom: Fraction
    closing_headroom: Fraction
    status: str


def margin_envelope(
    ledger: Ledger, opening_mark: Fraction, low_mark: Fraction,
    closing_mark: Fraction, funding_change: Fraction, maintenance_fraction: Fraction,
    *, low_attained_while_held: bool = True,
) -> MarginEnvelope:
    """Bound minimum USD headroom across a constant-unit held funding interval.

    Funding changes linearly over this interval. Opening and closing marks belong
    to the held interval's endpoints. A full-bar low bounds a partially held
    interval from below. Pass low_attained_while_held=False when its attainment
    during actual exposure is unknown, so only observed endpoints bound the
    minimum headroom from above. Split intervals at funding-rate boundaries.
    """
    if ledger.position is None:
        raise ValueError("Margin envelope requires a held position")
    for mark in (opening_mark, low_mark, closing_mark):
        exact_positive(mark, "Mark")
    if low_mark > min(opening_mark, closing_mark):
        raise ValueError("Low exceeds an endpoint mark")
    rate(maintenance_fraction, "Maintenance fraction")
    if not isinstance(funding_change, Fraction):
        raise ValueError("Funding change must be an exact Fraction")
    if type(low_attained_while_held) is not bool:
        raise ValueError("Low attainment qualification must be a boolean")
    requirement = maintenance_fraction * ledger.position.quantity * ledger.position.entry_price
    opening = equity(ledger, opening_mark) - requirement
    closing = equity(ledger, closing_mark) + funding_change - requirement
    at_low_without_funding = equity(ledger, low_mark) - requirement
    lower = at_low_without_funding + min(ZERO, funding_change)
    upper = min(opening, closing)
    if low_attained_while_held:
        upper = min(upper, at_low_without_funding + max(ZERO, funding_change))
    if lower > upper:
        raise ValueError("Incoherent headroom bounds")
    if lower > 0:
        status = "clear_under_mark_and_funding_assumptions"
    elif upper < 0:
        status = "maintenance_breached_under_mark_and_funding_assumptions"
    elif upper == 0:
        status = "maintenance_threshold_reached"
    else:
        status = "unknown_intrahour_funding_and_low_timing"
    return MarginEnvelope(lower, upper, opening, closing, status)


def mark_leverage(ledger: Ledger, mark: Fraction) -> Fraction | None:
    """Marked notional/equity, or None when held equity is nonpositive."""
    if ledger.position is None:
        return ZERO
    value = equity(ledger, mark)
    if value <= 0:
        return None
    return ledger.position.quantity * mark / value


def mark_leverage_upper_bound(
    ledger: Ledger, low_mark: Fraction, high_mark: Fraction, funding_change: Fraction,
) -> Fraction | None:
    """Conservative interval leverage bound with exact signed funding cashflow.

    Low/high can enclose a partially held source bar. Funding must stay monotonic
    across the held interval. None means the bounds cannot prove positive equity.
    """
    if ledger.position is None:
        return ZERO
    exact_positive(low_mark, "Low mark")
    exact_positive(high_mark, "High mark")
    if high_mark < low_mark or not isinstance(funding_change, Fraction):
        raise ValueError("Invalid leverage interval")
    quantity = ledger.position.quantity
    residual_minimum = funding_residual(ledger) + min(ZERO, funding_change)
    if residual_minimum + quantity * low_mark <= 0:
        return None
    extremal_mark = high_mark if residual_minimum >= 0 else low_mark
    return quantity * extremal_mark / (residual_minimum + quantity * extremal_mark)

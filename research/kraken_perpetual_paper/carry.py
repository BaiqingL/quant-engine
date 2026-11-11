"""Exact PAPER accounting for funded BTC spot and a matched perpetual short.

Books contain displayed BTC quantities and USD prices. Each modeled fill sweeps
the supplied side and applies the caller's adverse execution allowance. Paired
fills describe a conditional snapshot model. Capture timing, future liquidity
and actual paired execution require independent observations.

The caller supplies separate spot and USD derivatives balances. Fixed units earn
signed short funding, with an immutable nanosecond accrual cursor. Fee defaults
are the current November 11, 2026 first-tier taker scenario. Caller-supplied fees
can represent a separately qualified account schedule.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction

from research.kraken_perpetual_paper.ledger import (
    Fill, FundingPeriod, HOUR_NS, MarginEnvelope, MissingFundingRate,
    ONE, ZERO, exact_nonnegative, exact_positive, long_cashflow, rate, timestamp_ns,
)


LOT = Fraction('0.0001')
SPOT_MIN_QUANTITY = Fraction('0.00006')
SPOT_MIN_NOTIONAL = Fraction('0.5')
SPOT_FEE = Fraction('0.008')
PERPETUAL_FEE = Fraction('0.0005')


@dataclass(frozen=True)
class Book:
    """Immutable complete returned sides, ordered from the best displayed price."""

    bids: tuple[tuple[Fraction, Fraction], ...]
    asks: tuple[tuple[Fraction, Fraction], ...]

    def __post_init__(self) -> None:
        for side, descending in ((self.bids, True), (self.asks, False)):
            if type(side) is not tuple or not side:
                raise ValueError('Book sides must be nonempty tuples')
            previous = None
            for level in side:
                if type(level) is not tuple or len(level) != 2:
                    raise ValueError('Book levels require price and quantity')
                price, quantity = level
                exact_positive(price, 'Book price')
                exact_positive(quantity, 'Book quantity')
                if previous is not None and (price >= previous if descending else price <= previous):
                    raise ValueError('Book prices must be strictly best-first')
                previous = price
        if self.bids[0][0] >= self.asks[0][0]:
            raise ValueError('Book is crossed or locked')

    @classmethod
    def from_parsed(cls, parsed: dict) -> Book:
        """Convert the capture parsers' two-string price/quantity level arrays."""
        if type(parsed) is not dict or not {'bids', 'asks'} <= parsed.keys():
            raise ValueError('Parsed book requires both sides')
        sides = []
        for name in ('bids', 'asks'):
            levels = parsed[name]
            if type(levels) is not list:
                raise ValueError('Parsed book sides must be arrays')
            converted = []
            for level in levels:
                if type(level) is not list or len(level) != 2 or any(type(value) is not str for value in level):
                    raise ValueError('Parsed levels require two exact decimal strings')
                converted.append(tuple(Fraction(value) for value in level))
            sides.append(tuple(converted))
        return cls(*sides)


class InsufficientDepth(ValueError):
    """A full requested quantity exceeds the supplied displayed side."""


def quote_book(
    book: Book, symbol: str, side: str, quantity: Fraction,
    adverse: Fraction, fee: Fraction, at_ns: int,
) -> Fill:
    """Price every requested unit from visible depth, preserving exact VWAP."""
    if not isinstance(book, Book) or not isinstance(symbol, str) or not symbol:
        raise ValueError('A quote requires a valid book and symbol')
    if side not in ('buy', 'sell'):
        raise ValueError('Fill side must be buy or sell')
    exact_positive(quantity, 'Fill quantity')
    rate(adverse, 'Adverse fraction')
    rate(fee, 'Trading fee')
    timestamp_ns(at_ns)
    remaining, reference_gross = quantity, ZERO
    for price, available in book.asks if side == 'buy' else book.bids:
        used = min(remaining, available)
        reference_gross += used * price
        remaining -= used
        if remaining == 0:
            break
    if remaining:
        raise InsufficientDepth('Displayed depth cannot fill the complete quantity')
    raw_price = reference_gross / quantity
    executed_price = raw_price * (ONE + adverse if side == 'buy' else ONE - adverse)
    gross = quantity * executed_price
    return Fill(at_ns, symbol, side, quantity, raw_price, executed_price, fee, gross * fee, gross)


@dataclass(frozen=True)
class CarryPosition:
    quantity: Fraction
    spot_entry_price: Fraction
    perpetual_entry_price: Fraction
    entry_perpetual_mark: Fraction
    opened_at_ns: int
    funding_accrued_until_ns: int

    def __post_init__(self) -> None:
        for value in (self.quantity, self.spot_entry_price, self.perpetual_entry_price,
                      self.entry_perpetual_mark):
            exact_positive(value, 'Position amount')
        if self.quantity % LOT:
            raise ValueError('Position quantity must use the common BTC lot')
        timestamp_ns(self.opened_at_ns)
        timestamp_ns(self.funding_accrued_until_ns)
        if self.funding_accrued_until_ns < self.opened_at_ns:
            raise ValueError('Funding cursor precedes entry')


@dataclass(frozen=True)
class CarryLedger:
    spot_cash: Fraction
    derivative_cash: Fraction
    position: CarryPosition | None = None
    fills: tuple[Fill, ...] = ()
    cumulative_funding: Fraction = ZERO

    def __post_init__(self) -> None:
        exact_nonnegative(self.spot_cash, 'Spot cash')
        if not isinstance(self.derivative_cash, Fraction) or not isinstance(self.cumulative_funding, Fraction):
            raise ValueError('Derivative cash and funding must be exact Fractions')
        if self.position is not None and not isinstance(self.position, CarryPosition):
            raise ValueError('Invalid carry position')
        if type(self.fills) is not tuple or any(not isinstance(fill, Fill) for fill in self.fills):
            raise ValueError('Fill history must be an immutable tuple')
        previous = None
        for fill in self.fills:
            timestamp_ns(fill.timestamp_ns)
            if previous is not None and fill.timestamp_ns < previous:
                raise ValueError('Fill history must be chronological')
            previous = fill.timestamp_ns
        if self.position is not None and self.fills and previous != self.position.opened_at_ns:
            raise ValueError('Held position entry must match its latest fills')


def derivative_equity(ledger: CarryLedger, mark: Fraction | None = None) -> Fraction:
    if ledger.position is None:
        return ledger.derivative_cash
    exact_positive(mark, 'Perpetual mark')
    position = ledger.position
    return ledger.derivative_cash + position.quantity * (position.perpetual_entry_price - mark)


def equity(
    ledger: CarryLedger, spot_mark: Fraction | None = None,
    perpetual_mark: Fraction | None = None,
) -> Fraction:
    if ledger.position is None:
        return ledger.spot_cash + ledger.derivative_cash
    exact_positive(spot_mark, 'Spot mark')
    return ledger.spot_cash + ledger.position.quantity * spot_mark + derivative_equity(ledger, perpetual_mark)


def open_carry(
    ledger: CarryLedger, spot_book: Book, perpetual_book: Book,
    perpetual_mark: Fraction, at_ns: int, *, adverse: Fraction = ZERO,
    spot_fee: Fraction = SPOT_FEE, perpetual_fee: Fraction = PERPETUAL_FEE,
) -> tuple[CarryLedger, tuple[Fill, ...]]:
    """Open the largest funded common lot supported by both displayed books.

    Spot cost includes its fee. Derivative cash funds the short's executed
    notional plus entry fee, and marked notional is at most post-fee marked equity.
    Both constraints use the same fixed BTC units. Existing wallet allocations
    are retained. The feasible quantities form a prefix because the spot cost
    increases and the short marked-equity requirement is convex from zero.
    """
    if ledger.position is not None:
        raise ValueError('Close the held carry position before opening another')
    if not isinstance(spot_book, Book) or not isinstance(perpetual_book, Book):
        raise ValueError('Entry requires both validated books')
    exact_nonnegative(ledger.derivative_cash, 'Derivative entry cash')
    exact_positive(perpetual_mark, 'Perpetual mark')
    timestamp_ns(at_ns)
    if ledger.fills and at_ns < ledger.fills[-1].timestamp_ns:
        raise ValueError('Entry timestamp precedes prior fills')
    rate(adverse, 'Adverse fraction')
    rate(spot_fee, 'Spot fee')
    rate(perpetual_fee, 'Perpetual fee')
    quantity_limit = min(
        ledger.spot_cash / (spot_book.asks[0][0] * (ONE + adverse) * (ONE + spot_fee)),
        sum((quantity for _, quantity in spot_book.asks), ZERO),
        sum((quantity for _, quantity in perpetual_book.bids), ZERO),
    )
    lower, upper = 0, int(quantity_limit // LOT)
    while lower < upper:
        candidate = (lower + upper + 1) // 2
        quantity = candidate * LOT
        spot = quote_book(spot_book, 'BTCUSD', 'buy', quantity, adverse, spot_fee, at_ns)
        perpetual = quote_book(perpetual_book, 'PF_XBTUSD', 'sell', quantity, adverse, perpetual_fee, at_ns)
        affordable = (
            spot.gross_usd + spot.fee_usd <= ledger.spot_cash
            and perpetual.gross_usd + perpetual.fee_usd <= ledger.derivative_cash
            and 2 * quantity * perpetual_mark - perpetual.gross_usd + perpetual.fee_usd <= ledger.derivative_cash
        )
        if affordable:
            lower = candidate
        else:
            upper = candidate - 1
    quantity = lower * LOT
    if quantity < max(LOT, SPOT_MIN_QUANTITY):
        return ledger, ()
    spot = quote_book(spot_book, 'BTCUSD', 'buy', quantity, adverse, spot_fee, at_ns)
    if spot.gross_usd < SPOT_MIN_NOTIONAL:
        return ledger, ()
    perpetual = quote_book(perpetual_book, 'PF_XBTUSD', 'sell', quantity, adverse, perpetual_fee, at_ns)
    fills = (spot, perpetual)
    updated = CarryLedger(
        ledger.spot_cash - spot.gross_usd - spot.fee_usd,
        ledger.derivative_cash - perpetual.fee_usd,
        CarryPosition(quantity, spot.executed_price, perpetual.executed_price, perpetual_mark, at_ns, at_ns),
        ledger.fills + fills, ledger.cumulative_funding,
    )
    if updated.derivative_cash < 0 or derivative_equity(updated, perpetual_mark) < quantity * perpetual_mark:
        raise AssertionError('Funded carry sizing invariant failed')
    return updated, fills


def accrue_short(
    ledger: CarryLedger, period: FundingPeriod | None, interval_end_ns: int,
) -> tuple[CarryLedger, Fraction]:
    """Settle one effective funding hour from the immutable position cursor."""
    timestamp_ns(interval_end_ns)
    position = ledger.position
    if position is None:
        return ledger, ZERO
    start_ns = position.funding_accrued_until_ns
    if interval_end_ns < start_ns:
        raise ValueError('Funding endpoint precedes the accrued cursor')
    if interval_end_ns == start_ns:
        return ledger, ZERO
    if period is None:
        raise MissingFundingRate(start_ns)
    if not isinstance(period, FundingPeriod):
        raise ValueError('Invalid funding period')
    if not period.start_ns <= start_ns < interval_end_ns <= period.start_ns + HOUR_NS:
        raise ValueError('Accrual interval is outside the supplied funding hour')
    change = -long_cashflow(position.quantity, period, start_ns, interval_end_ns)
    return replace(
        ledger, derivative_cash=ledger.derivative_cash + change,
        position=replace(position, funding_accrued_until_ns=interval_end_ns),
        cumulative_funding=ledger.cumulative_funding + change,
    ), change


def close_carry(
    ledger: CarryLedger, spot_book: Book, perpetual_book: Book,
    at_ns: int, *, adverse: Fraction = ZERO,
    spot_fee: Fraction = SPOT_FEE, perpetual_fee: Fraction = PERPETUAL_FEE,
) -> tuple[CarryLedger, tuple[Fill, ...]]:
    """Close complete matched quantities after settling funding through at_ns.

    Both full-depth quotes and wallet cashflows are validated before returning
    the flat state. Any failure preserves the immutable caller state. Realized
    model cashflows remain conditional on source execution and margin survival.
    """
    timestamp_ns(at_ns)
    position = ledger.position
    if position is None:
        raise ValueError('A close requires a held carry position')
    if position.funding_accrued_until_ns != at_ns:
        raise ValueError('Settle funding through the close timestamp')
    spot = quote_book(spot_book, 'BTCUSD', 'sell', position.quantity, adverse, spot_fee, at_ns)
    if spot.gross_usd < SPOT_MIN_NOTIONAL:
        raise ValueError('Spot exit is below the minimum notional')
    perpetual = quote_book(perpetual_book, 'PF_XBTUSD', 'buy', position.quantity, adverse, perpetual_fee, at_ns)
    derivative_cash = (ledger.derivative_cash + position.quantity *
                       (position.perpetual_entry_price - perpetual.executed_price) - perpetual.fee_usd)
    if derivative_cash < 0:
        raise ValueError('Derivative wallet cannot fund the full close')
    fills = (spot, perpetual)
    return CarryLedger(
        ledger.spot_cash + spot.gross_usd - spot.fee_usd, derivative_cash,
        None, ledger.fills + fills, ledger.cumulative_funding,
    ), fills


def margin_headroom(ledger: CarryLedger, mark: Fraction, requirement: Fraction) -> Fraction:
    rate(requirement, 'Margin requirement')
    if ledger.position is None:
        return ledger.derivative_cash
    required = requirement * ledger.position.quantity * ledger.position.perpetual_entry_price
    return derivative_equity(ledger, mark) - required


def critical_mark(ledger: CarryLedger, requirement: Fraction) -> Fraction | None:
    """Short mark at zero headroom under the supplied entry-notional requirement."""
    rate(requirement, 'Margin requirement')
    if ledger.position is None:
        return None
    position = ledger.position
    return position.perpetual_entry_price * (ONE - requirement) + ledger.derivative_cash / position.quantity


def margin_envelope(
    ledger: CarryLedger, opening_mark: Fraction, high_mark: Fraction,
    closing_mark: Fraction, funding_change: Fraction, maintenance_fraction: Fraction,
    *, high_attained_while_held: bool = True,
) -> MarginEnvelope:
    """Bound short margin headroom over one monotonic funding interval."""
    if ledger.position is None:
        raise ValueError('Margin envelope requires a held carry position')
    for mark in (opening_mark, high_mark, closing_mark):
        exact_positive(mark, 'Mark')
    if high_mark < max(opening_mark, closing_mark):
        raise ValueError('High is below an endpoint mark')
    if not isinstance(funding_change, Fraction) or type(high_attained_while_held) is not bool:
        raise ValueError('Invalid funding or high attainment qualification')
    rate(maintenance_fraction, 'Maintenance fraction')
    opening = margin_headroom(ledger, opening_mark, maintenance_fraction)
    closing = margin_headroom(ledger, closing_mark, maintenance_fraction) + funding_change
    high_headroom = margin_headroom(ledger, high_mark, maintenance_fraction)
    lower = high_headroom + min(ZERO, funding_change)
    upper = min(opening, closing)
    if high_attained_while_held:
        upper = min(upper, high_headroom + max(ZERO, funding_change))
    if lower > upper:
        raise ValueError('Incoherent headroom bounds')
    if lower > 0:
        status = 'clear_under_mark_and_funding_assumptions'
    elif upper < 0:
        status = 'maintenance_breached_under_mark_and_funding_assumptions'
    elif upper == 0:
        status = 'maintenance_threshold_reached'
    else:
        status = 'unknown_intrahour_funding_and_high_timing'
    return MarginEnvelope(lower, upper, opening, closing, status)


def marked_leverage(ledger: CarryLedger, mark: Fraction) -> Fraction | None:
    if ledger.position is None:
        return ZERO
    value = derivative_equity(ledger, mark)
    return ledger.position.quantity * mark / value if value > 0 else None

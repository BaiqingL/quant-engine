"""Exact event-sourced UBTC spot and native BTC perpetual paper accounting.

Each wallet starts prefunded in USDC. Spot purchases pay fees in received UBTC.
Perpetual funding is a discrete signed payment at its native event timestamp.
Funding at the same timestamp as a fill precedes that fill. Missing funding
evidence leaves total cash unresolved while completed closing fills remain
recordable. Later observations reconcile the retained trade timeline.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from fractions import Fraction as F

from research.kraken_perpetual_paper.carry import Book, quote_book
from research.kraken_perpetual_paper.ledger import (
    exact_nonnegative, exact_positive, rate, timestamp_ns,
)


ZERO = F(0)
LOT = F("0.00001")
SPOT_FEE = F("0.0007")
PERPETUAL_FEE = F("0.00045")
HOUR_NS = 3_600_000_000_000


class UnresolvedFunding(ValueError):
    """A new short requires identified derivative cash for funded sizing."""


@dataclass(frozen=True)
class Trade:
    operation_id: str
    leg: str
    side: str
    timestamp_ns: int
    quantity: F
    raw_price: F
    price: F
    fee_rate: F
    mark: F | None = None

    def __post_init__(self):
        if not isinstance(self.operation_id, str) or not self.operation_id:
            raise ValueError("Trade operation ID must be a nonempty string")
        if self.leg not in ("spot", "perpetual") or self.side not in ("buy", "sell"):
            raise ValueError("Invalid trade leg or side")
        timestamp_ns(self.timestamp_ns)
        for value in (self.quantity, self.raw_price, self.price):
            exact_positive(value, "Trade amount")
        rate(self.fee_rate, "Trade fee")
        if self.quantity % LOT:
            raise ValueError("Trade quantity must use the BTC lot")
        if self.mark is not None:
            exact_positive(self.mark, "Perpetual mark")

    @property
    def notional(self):
        return self.quantity * self.price

    @property
    def fee_asset(self):
        return "UBTC" if self.leg == "spot" and self.side == "buy" else "USDC"

    @property
    def fee_amount(self):
        basis = self.quantity if self.fee_asset == "UBTC" else self.notional
        return basis * self.fee_rate


@dataclass(frozen=True)
class FundingEvent:
    timestamp_ns: int
    rate: F
    oracle_lower: F | None
    oracle_upper: F | None
    available_at_ns: int
    payment_error_usdc: F = ZERO

    def __post_init__(self):
        timestamp_ns(self.timestamp_ns)
        timestamp_ns(self.available_at_ns)
        if not isinstance(self.rate, F):
            raise ValueError("Funding rate must be an exact Fraction")
        if (self.oracle_lower is None) != (self.oracle_upper is None):
            raise ValueError("Oracle bounds must be both known or both missing")
        if self.oracle_lower is not None:
            exact_positive(self.oracle_lower, "Oracle lower bound")
            exact_positive(self.oracle_upper, "Oracle upper bound")
            if self.oracle_lower > self.oracle_upper:
                raise ValueError("Oracle interval is reversed")
        exact_nonnegative(self.payment_error_usdc, "Funding payment error")

    @property
    def hour_ns(self):
        return self.timestamp_ns // HOUR_NS * HOUR_NS

    def financial_key(self):
        return (self.timestamp_ns, self.rate, self.oracle_lower,
                self.oracle_upper, self.payment_error_usdc)


@dataclass(frozen=True)
class Ledger:
    initial_spot_cash: F = F(5000)
    initial_derivative_cash: F = F(5000)
    trades: tuple[Trade, ...] = ()
    funding_events: tuple[FundingEvent, ...] = ()

    def __post_init__(self):
        exact_nonnegative(self.initial_spot_cash, "Initial spot cash")
        exact_nonnegative(self.initial_derivative_cash, "Initial derivative cash")
        if type(self.trades) is not tuple or any(not isinstance(t, Trade) for t in self.trades):
            raise ValueError("Trades must be an immutable tuple")
        if type(self.funding_events) is not tuple or any(not isinstance(e, FundingEvent) for e in self.funding_events):
            raise ValueError("Funding events must be an immutable tuple")
        ids = [trade.operation_id for trade in self.trades]
        clocks = [trade.timestamp_ns for trade in self.trades]
        if len(ids) != len(set(ids)) or clocks != sorted(clocks):
            raise ValueError("Trade IDs must be unique and clocks chronological")
        balances(self)


@dataclass(frozen=True)
class Balances:
    spot_cash: F
    spot_quantity: F
    derivative_cash_without_funding: F
    short_quantity: F
    short_entry_notional: F


def balances(ledger: Ledger, at_ns: int | None = None) -> Balances:
    """Replay recorded fills, keeping funding in its separately derived ledger."""
    if at_ns is not None:
        timestamp_ns(at_ns)
    spot_cash, derivative_cash = ledger.initial_spot_cash, ledger.initial_derivative_cash
    spot_quantity = short_quantity = short_entry_notional = ZERO
    for trade in ledger.trades:
        if at_ns is not None and trade.timestamp_ns > at_ns:
            break
        if trade.leg == "spot":
            if trade.side == "buy":
                spot_cash -= trade.notional
                spot_quantity += trade.quantity - trade.fee_amount
            else:
                spot_cash += trade.notional - trade.fee_amount
                spot_quantity -= trade.quantity
            if spot_cash < 0 or spot_quantity < 0:
                raise ValueError("Spot fill exceeds funded cash or retained inventory")
        elif trade.side == "sell":
            derivative_cash -= trade.fee_amount
            short_quantity += trade.quantity
            short_entry_notional += trade.notional
        else:
            if trade.quantity > short_quantity:
                raise ValueError("Perpetual cover exceeds the short position")
            removed_basis = short_entry_notional * trade.quantity / short_quantity
            derivative_cash += removed_basis - trade.notional - trade.fee_amount
            short_quantity -= trade.quantity
            short_entry_notional -= removed_basis
    return Balances(spot_cash, spot_quantity, derivative_cash, short_quantity, short_entry_notional)


def quote_trade(book: Book, leg: str, side: str, quantity: F, at_ns: int,
                operation_id: str, adverse: F = ZERO, fee_rate: F | None = None,
                mark: F | None = None) -> Trade:
    """Use depth VWAP followed by adverse movement and outward integer pricing."""
    rate(adverse, "Adverse execution")
    raw = quote_book(book, "UBTC" if leg == "spot" else "BTC", side, quantity, ZERO, ZERO, at_ns)
    adjusted = raw.raw_price * (1 + adverse if side == "buy" else 1 - adverse)
    integer_price = adjusted.numerator // adjusted.denominator
    if side == "buy" and adjusted != integer_price:
        integer_price += 1
    fee = fee_rate if fee_rate is not None else SPOT_FEE if leg == "spot" else PERPETUAL_FEE
    return Trade(operation_id, leg, side, at_ns, quantity, raw.raw_price, F(integer_price), fee, mark)


def _required_funding_hours(ledger, at_ns):
    hours = set()
    quantity = ZERO
    last = None
    for trade in ledger.trades:
        if trade.leg != "perpetual" or trade.timestamp_ns > at_ns:
            continue
        if quantity and last is not None and trade.timestamp_ns > last:
            hours.update(range(last // HOUR_NS * HOUR_NS,
                               trade.timestamp_ns // HOUR_NS * HOUR_NS + HOUR_NS, HOUR_NS))
        quantity += trade.quantity if trade.side == "sell" else -trade.quantity
        last = trade.timestamp_ns
    if quantity and last is not None and at_ns > last:
        hours.update(range(last // HOUR_NS * HOUR_NS, at_ns // HOUR_NS * HOUR_NS + HOUR_NS, HOUR_NS))
    return sorted(hours)


def funding_summary(ledger: Ledger, at_ns: int, evidence_at_ns: int | None = None) -> dict:
    """Price every eligible settlement against quantity held before that event.

    Same-event oracle revisions use the union of supplied envelopes. Conflicting
    event timestamps or rates leave that hour unresolved. Evidence availability
    is checked against the reporting time. Identified sums exclude unknown terms.
    """
    timestamp_ns(at_ns)
    evidence_at_ns = at_ns if evidence_at_ns is None else evidence_at_ns
    timestamp_ns(evidence_at_ns)
    if evidence_at_ns < at_ns:
        raise ValueError("Evidence time must cover the valuation time")
    by_hour = {}
    for event in ledger.funding_events:
        if event.available_at_ns <= evidence_at_ns:
            by_hour.setdefault(event.hour_ns, []).append(event)
    perpetual_trades = [trade for trade in ledger.trades if trade.leg == "perpetual"]
    known_lower = known_upper = ZERO
    cash_lower = cash_upper = ZERO
    lower_resolved = upper_resolved = True
    rows, unknown = [], []
    for hour in _required_funding_hours(ledger, at_ns):
        events = by_hour.get(hour, [])
        identities = {(event.timestamp_ns, event.rate) for event in events}
        if len(identities) != 1:
            unknown.append({"hour_ns": hour, "reason": "missing_event" if not events else "conflicting_event"})
            lower_resolved = upper_resolved = False
            continue
        stamp, funding_rate = next(iter(identities))
        quantity = sum((trade.quantity if trade.side == "sell" else -trade.quantity
                        for trade in perpetual_trades if trade.timestamp_ns < stamp), ZERO)
        if stamp > at_ns or quantity == 0:
            continue
        bounded = [event for event in events if event.oracle_lower is not None]
        error = max(event.payment_error_usdc for event in events)
        if not bounded and funding_rate:
            unknown.append({"hour_ns": hour, "reason": "missing_oracle", "quantity": quantity})
            # A positive oracle gives one finite bound even before its envelope
            # arrives. This permits conservatively funded positive-rate retries.
            if funding_rate > 0:
                cash_lower -= error
                upper_resolved = False
            else:
                cash_upper += error
                lower_resolved = False
            continue
        oracle_lower = min(event.oracle_lower for event in bounded) if bounded else None
        oracle_upper = max(event.oracle_upper for event in bounded) if bounded else None
        lower, upper = sorted((quantity * funding_rate * oracle_lower,
                               quantity * funding_rate * oracle_upper)) if funding_rate else (ZERO, ZERO)
        lower -= error
        upper += error
        rows.append({"timestamp_ns": stamp, "quantity": quantity, "rate": funding_rate,
                     "oracle_lower": oracle_lower, "oracle_upper": oracle_upper,
                     "cash_lower": lower, "cash_upper": upper, "payment_error_usdc": error})
        known_lower += lower
        known_upper += upper
        cash_lower += lower
        cash_upper += upper
    return {"identified_lower": known_lower, "identified_upper": known_upper,
            "cash_lower": cash_lower if lower_resolved else None,
            "cash_upper": cash_upper if upper_resolved else None,
            "lower_bound_resolved": lower_resolved,
            "upper_bound_resolved": upper_resolved,
            "resolved": not unknown, "unknown_hours": unknown, "payments": rows}


def merge_funding(ledger: Ledger, events: tuple[FundingEvent, ...]) -> Ledger:
    merged = {event.financial_key(): event for event in ledger.funding_events}
    for event in events:
        if not isinstance(event, FundingEvent):
            raise ValueError("Funding input must contain FundingEvent values")
        key = event.financial_key()
        prior = merged.get(key)
        if prior is None or event.available_at_ns < prior.available_at_ns:
            merged[key] = event
    ordered = tuple(sorted(merged.values(), key=lambda event: (
        event.timestamp_ns, event.available_at_ns, repr(event.financial_key()))))
    return ledger if ordered == ledger.funding_events else replace(ledger, funding_events=ordered)


def _short_headrooms(balance, funding_lower, trade):
    if trade.mark is None:
        raise ValueError("A new short requires its contemporaneous mark reference")
    quantity = balance.short_quantity + trade.quantity
    entry_notional = balance.short_entry_notional + trade.notional
    cash = balance.derivative_cash_without_funding + funding_lower - trade.fee_amount
    equity = cash + entry_notional - quantity * trade.mark
    return {"executed_notional": equity - entry_notional,
            "marked_notional": equity - quantity * trade.mark}


def apply_trade(ledger: Ledger, trade: Trade) -> Ledger:
    """Commit one funded fill, with exact operation-ID retry behavior."""
    if not isinstance(trade, Trade):
        raise ValueError("A fill requires a Trade")
    for prior in ledger.trades:
        if prior.operation_id == trade.operation_id:
            if prior != trade:
                raise ValueError("Operation ID conflicts with an existing fill")
            return ledger
    if ledger.trades and trade.timestamp_ns < ledger.trades[-1].timestamp_ns:
        raise ValueError("New fill precedes a recorded fill")
    balance = balances(ledger)
    if trade.leg == "perpetual" and trade.side == "sell":
        if balance.short_quantity + trade.quantity > balance.spot_quantity:
            raise ValueError("New short exceeds fee-net retained spot inventory")
        funding = funding_summary(ledger, trade.timestamp_ns)
        if funding["cash_lower"] is None:
            raise UnresolvedFunding("New short funding cash is unresolved")
        if min(_short_headrooms(balance, funding["cash_lower"], trade).values()) < 0:
            raise ValueError("New short exceeds funded one-times entry limits")
    return replace(ledger, trades=ledger.trades + (trade,))


def _largest_lots(upper, feasible):
    low = 0
    while low < upper:
        middle = (low + upper + 1) // 2
        if feasible(middle * LOT):
            low = middle
        else:
            upper = middle - 1
    return low * LOT


def _hedge_upper_bound(balance, cash, book, mark, adverse, available):
    """Bound feasible quantity before exact checks of rounded VWAP prices."""
    exact_positive(mark, "Perpetual mark")
    rate(adverse, "Adverse execution")
    best = F((book.bids[0][0] * (1 - adverse)) // 1)
    worst = F((book.bids[-1][0] * (1 - adverse)) // 1)
    executed_cash = cash - balance.short_quantity * mark
    if executed_cash <= 0:
        return 0
    upper = min(available, sum((q for _, q in book.bids), ZERO),
                executed_cash / (mark + PERPETUAL_FEE * worst))
    marked_denominator = 2 * mark - (1 - PERPETUAL_FEE) * best
    if marked_denominator > 0:
        marked_cash = cash + balance.short_entry_notional - 2 * balance.short_quantity * mark
        upper = min(upper, max(ZERO, marked_cash / marked_denominator))
    return max(0, int(upper // LOT))


def _greatest_feasible(upper, feasible):
    # Rounded sell VWAP can make fee constraints non-monotone at a price step.
    for lots in range(upper, 0, -1):
        quantity = lots * LOT
        if feasible(quantity):
            return quantity
    return ZERO


def plan_entry(ledger, spot_book, perpetual_book, mark, at_ns, adverse=ZERO):
    """Choose gross spot size whose net hedge fits both decision-time wallets."""
    _validate_new_trade_time(ledger, at_ns)
    balance = balances(ledger)
    funding = funding_summary(ledger, at_ns)
    if funding["cash_lower"] is None:
        raise UnresolvedFunding("Decision-time derivative cash is unresolved")
    spot_depth = sum((quantity for _, quantity in spot_book.asks), ZERO)
    perpetual_depth = sum((quantity for _, quantity in perpetual_book.bids), ZERO)
    upper = int(min(spot_depth, balance.spot_cash / spot_book.asks[0][0]) // LOT)
    possible_inventory = max(ZERO, balance.spot_quantity + upper * LOT * (1 - SPOT_FEE) - balance.short_quantity)
    hedge_upper = _hedge_upper_bound(
        balance, balance.derivative_cash_without_funding + funding["cash_lower"],
        perpetual_book, mark, adverse, possible_inventory) * LOT
    strict_gross_limit = (hedge_upper + LOT - balance.spot_quantity + balance.short_quantity) / ((1 - SPOT_FEE) * LOT)
    upper = min(upper, max(0, (strict_gross_limit.numerator - 1) // strict_gross_limit.denominator))

    def feasible(gross):
        spot = quote_trade(spot_book, "spot", "buy", gross, at_ns, "planned-spot", adverse)
        hedge = ((balance.spot_quantity + gross - spot.fee_amount - balance.short_quantity) // LOT) * LOT
        if spot.notional > balance.spot_cash or hedge > perpetual_depth:
            return False
        if hedge <= 0:
            return True
        perpetual = quote_trade(perpetual_book, "perpetual", "sell", hedge, at_ns, "planned-perpetual", adverse, mark=mark)
        return min(_short_headrooms(balance, funding["cash_lower"], perpetual).values()) >= 0

    gross = _greatest_feasible(upper, feasible)
    hedge = ((balance.spot_quantity + gross * (1 - SPOT_FEE) - balance.short_quantity) // LOT) * LOT
    return {"gross_spot_quantity": gross, "planned_hedge_quantity": max(ZERO, hedge),
            "decision_at_ns": at_ns, "displayed_spot_depth": spot_depth,
            "displayed_perpetual_depth": perpetual_depth}


def spot_buy_trade(ledger, book, target_quantity, at_ns, operation_id, adverse=ZERO):
    _validate_new_trade_time(ledger, at_ns)
    balance = balances(ledger)
    exact_nonnegative(target_quantity, "Planned spot quantity")
    upper = int(min(target_quantity, sum((q for _, q in book.asks), ZERO)) // LOT)
    quantity = _largest_lots(upper, lambda q: quote_trade(
        book, "spot", "buy", q, at_ns, operation_id, adverse).notional <= balance.spot_cash)
    return quote_trade(book, "spot", "buy", quantity, at_ns, operation_id, adverse) if quantity else None


def hedge_trade(ledger, book, mark, at_ns, operation_id, adverse=ZERO):
    _validate_new_trade_time(ledger, at_ns)
    balance = balances(ledger)
    available = max(ZERO, balance.spot_quantity - balance.short_quantity)
    if available < LOT:
        return None
    funding = funding_summary(ledger, at_ns)
    if funding["cash_lower"] is None:
        raise UnresolvedFunding("Hedge collateral funding is unresolved")
    upper = _hedge_upper_bound(
        balance, balance.derivative_cash_without_funding + funding["cash_lower"],
        book, mark, adverse, available)

    def feasible(quantity):
        trade = quote_trade(book, "perpetual", "sell", quantity, at_ns, operation_id, adverse, mark=mark)
        return min(_short_headrooms(balance, funding["cash_lower"], trade).values()) >= 0

    quantity = _greatest_feasible(upper, feasible)
    return quote_trade(book, "perpetual", "sell", quantity, at_ns, operation_id, adverse, mark=mark) if quantity else None


def _validate_new_trade_time(ledger, at_ns):
    timestamp_ns(at_ns)
    if ledger.trades and at_ns < ledger.trades[-1].timestamp_ns:
        raise ValueError("Execution sizing precedes a recorded fill")


def liquidation_value(ledger, spot_book, perpetual_book, mark, at_ns, adverse=ZERO,
                      maintenance_fraction=F(1, 80), evidence_at_ns: int | None = None):
    """Conditional full closing quotes with funding and retained dust separate."""
    timestamp_ns(at_ns)
    rate(maintenance_fraction, "Maintenance fraction")
    balance = balances(ledger, at_ns)
    if balance.short_quantity:
        exact_positive(mark, "Perpetual mark")
    funding = funding_summary(ledger, at_ns, evidence_at_ns)
    sell_quantity = (balance.spot_quantity // LOT) * LOT
    spot = quote_trade(spot_book, "spot", "sell", sell_quantity, at_ns, "valuation-spot", adverse) if sell_quantity else None
    cover = quote_trade(perpetual_book, "perpetual", "buy", balance.short_quantity, at_ns, "valuation-cover", adverse) if balance.short_quantity else None
    fixed_cash = balance.spot_cash + balance.derivative_cash_without_funding + balance.short_entry_notional
    if spot:
        fixed_cash += spot.notional - spot.fee_amount
    if cover:
        fixed_cash -= cover.notional + cover.fee_amount
    dust = balance.spot_quantity - sell_quantity
    dust_value = ZERO
    if dust:
        dust_value = dust * spot_book.bids[0][0] if spot_book is not None else None
    initial = ledger.initial_spot_cash + ledger.initial_derivative_cash
    marked_notional = balance.short_quantity * mark if balance.short_quantity else ZERO
    equity_without_funding = balance.derivative_cash_without_funding + balance.short_entry_notional - marked_notional
    maintenance = marked_notional * maintenance_fraction
    return {"funding": funding, "balances": balance, "spot_exit": spot, "perpetual_cover": cover,
            "cash_without_funding": fixed_cash, "dust_quantity": dust, "dust_value": dust_value,
            "cash_lower": fixed_cash + funding["cash_lower"] if funding["cash_lower"] is not None else None,
            "cash_upper": fixed_cash + funding["cash_upper"] if funding["cash_upper"] is not None else None,
            "cash_pnl_lower": fixed_cash + funding["cash_lower"] - initial if funding["cash_lower"] is not None else None,
            "cash_pnl_upper": fixed_cash + funding["cash_upper"] - initial if funding["cash_upper"] is not None else None,
            "equity_without_funding": equity_without_funding,
            "maintenance_requirement": maintenance,
            "maintenance_headroom_lower": equity_without_funding + funding["cash_lower"] - maintenance if funding["cash_lower"] is not None else None,
            "maintenance_headroom_upper": equity_without_funding + funding["cash_upper"] - maintenance if funding["cash_upper"] is not None else None,
            "unhedged_spot_quantity": balance.spot_quantity - balance.short_quantity}


def to_dict(ledger):
    def encode(value):
        return str(value) if isinstance(value, F) else value
    return {"schema": "hyperliquid-carry-ledger-v1",
            "initial_spot_cash": str(ledger.initial_spot_cash),
            "initial_derivative_cash": str(ledger.initial_derivative_cash),
            "trades": [{key: encode(value) for key, value in vars(trade).items()} for trade in ledger.trades],
            "funding_events": [{key: encode(value) for key, value in vars(event).items()} for event in ledger.funding_events]}


def from_dict(value):
    if value.get("schema") != "hyperliquid-carry-ledger-v1":
        raise ValueError("Unsupported carry ledger schema")

    def fraction(item):
        if not isinstance(item, str):
            raise ValueError("Persisted financial values must be exact strings")
        return F(item)

    trades, events = [], []
    for record in value["trades"]:
        fields = dict(record)
        for key in ("quantity", "raw_price", "price", "fee_rate"):
            fields[key] = fraction(fields[key])
        fields["mark"] = None if fields["mark"] is None else fraction(fields["mark"])
        trades.append(Trade(**fields))
    for record in value["funding_events"]:
        fields = dict(record)
        for key in ("rate", "payment_error_usdc"):
            fields[key] = fraction(fields[key])
        for key in ("oracle_lower", "oracle_upper"):
            fields[key] = None if fields[key] is None else fraction(fields[key])
        events.append(FundingEvent(**fields))
    return Ledger(fraction(value["initial_spot_cash"]), fraction(value["initial_derivative_cash"]),
                  tuple(trades), tuple(events))

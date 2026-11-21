"""Exact event-sourced spot and perpetual paper accounting.

Each wallet starts prefunded in USDC. Spot purchases pay fees in received base.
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
from research.hyperliquid_carry.instruments import instrument, outward_price


ZERO = F(0)
LOT = F("0.00001")
SPOT_FEE = F("0.0007")
PERPETUAL_FEE = F("0.00045")
HOUR_NS = 3_600_000_000_000
LEGACY_MARGIN = "legacy_one_times"
MARKED_MARGIN = "marked_one_times"
MARKED_LEVERAGE = "marked_leverage"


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
    market: str = "BTC"

    def __post_init__(self):
        if not isinstance(self.operation_id, str) or not self.operation_id:
            raise ValueError("Trade operation ID must be a nonempty string")
        if self.leg not in ("spot", "perpetual") or self.side not in ("buy", "sell"):
            raise ValueError("Invalid trade leg or side")
        timestamp_ns(self.timestamp_ns)
        for value in (self.quantity, self.raw_price, self.price):
            exact_positive(value, "Trade amount")
        rate(self.fee_rate, "Trade fee")
        profile = instrument(self.market)
        lot = profile.spot_lot if self.leg == "spot" else profile.perpetual_lot
        if self.quantity % lot:
            raise ValueError("Trade quantity must use the instrument lot")
        if self.mark is not None:
            exact_positive(self.mark, "Perpetual mark")

    @property
    def notional(self):
        return self.quantity * self.price

    @property
    def fee_asset(self):
        if self.leg == "spot" and self.side == "buy":
            return instrument(self.market).spot_asset
        return "USDC"

    @property
    def fee_amount(self):
        basis = self.quantity if self.leg == "spot" and self.side == "buy" else self.notional
        return basis * self.fee_rate


@dataclass(frozen=True)
class FundingEvent:
    timestamp_ns: int
    rate: F
    oracle_lower: F | None
    oracle_upper: F | None
    available_at_ns: int
    payment_error_usdc: F = ZERO
    market: str = "BTC"

    def __post_init__(self):
        timestamp_ns(self.timestamp_ns)
        timestamp_ns(self.available_at_ns)
        instrument(self.market)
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
class Transfer:
    operation_id: str
    direction: str
    timestamp_ns: int
    amount: F
    mark: F | None = None
    market: str = "BTC"

    def __post_init__(self):
        if not isinstance(self.operation_id, str) or not self.operation_id:
            raise ValueError("Transfer operation ID must be a nonempty string")
        if self.direction not in ("spot_to_derivative", "derivative_to_spot"):
            raise ValueError("Invalid transfer direction")
        timestamp_ns(self.timestamp_ns)
        exact_positive(self.amount, "Transfer amount")
        instrument(self.market)
        if self.mark is not None:
            exact_positive(self.mark, "Transfer mark")
        if self.direction == "derivative_to_spot" and self.mark is None:
            raise ValueError("Derivative withdrawal requires a contemporaneous mark")


@dataclass(frozen=True)
class Ledger:
    initial_spot_cash: F = F(5000)
    initial_derivative_cash: F = F(5000)
    trades: tuple[Trade, ...] = ()
    funding_events: tuple[FundingEvent, ...] = ()
    market: str = "BTC"
    transfers: tuple[Transfer, ...] = ()
    margin_mode: str = LEGACY_MARGIN
    selected_leverage: int = 1

    def __post_init__(self):
        exact_nonnegative(self.initial_spot_cash, "Initial spot cash")
        exact_nonnegative(self.initial_derivative_cash, "Initial derivative cash")
        profile = instrument(self.market)
        if type(self.trades) is not tuple or any(not isinstance(t, Trade) for t in self.trades):
            raise ValueError("Trades must be an immutable tuple")
        if type(self.funding_events) is not tuple or any(not isinstance(e, FundingEvent) for e in self.funding_events):
            raise ValueError("Funding events must be an immutable tuple")
        if type(self.transfers) is not tuple or any(not isinstance(t, Transfer) for t in self.transfers):
            raise ValueError("Transfers must be an immutable tuple")
        if self.margin_mode not in (LEGACY_MARGIN, MARKED_MARGIN, MARKED_LEVERAGE):
            raise ValueError("Unsupported margin mode")
        if (type(self.selected_leverage) is not int
                or not 1 <= self.selected_leverage <= 1 / (2 * profile.maintenance_fraction)):
            raise ValueError("Selected leverage must be a native integer within the instrument maximum")
        if self.margin_mode != MARKED_LEVERAGE and self.selected_leverage != 1:
            raise ValueError("One-times margin modes require selected leverage one")
        if any(item.market != self.market for item in self.trades + self.funding_events + self.transfers):
            raise ValueError("Ledger entries must use the ledger market")
        ids = [item.operation_id for item in self.trades + self.transfers]
        clocks = [trade.timestamp_ns for trade in self.trades]
        if len(ids) != len(set(ids)) or clocks != sorted(clocks):
            raise ValueError("Trade IDs must be unique and clocks chronological")
        transfer_clocks = [item.timestamp_ns for item in self.transfers]
        if transfer_clocks != sorted(set(transfer_clocks)) or set(clocks) & set(transfer_clocks):
            raise ValueError("Transfers require distinct chronological operation clocks")
        balances(self)

    @property
    def initial_margin_fraction(self):
        return F(1, self.selected_leverage)

    @property
    def transfer_margin_fraction(self):
        return max(self.initial_margin_fraction, F(1, 10))


@dataclass(frozen=True)
class Balances:
    spot_cash: F
    spot_quantity: F
    derivative_cash_without_funding: F
    short_quantity: F
    short_entry_notional: F


def balances(ledger: Ledger, at_ns: int | None = None) -> Balances:
    """Replay fills and internal cash movements with separately derived funding."""
    if at_ns is not None:
        timestamp_ns(at_ns)
    spot_cash, derivative_cash = ledger.initial_spot_cash, ledger.initial_derivative_cash
    spot_quantity = short_quantity = short_entry_notional = ZERO
    operations = sorted(ledger.trades + ledger.transfers, key=lambda item: item.timestamp_ns)
    for trade in operations:
        if at_ns is not None and trade.timestamp_ns > at_ns:
            break
        if isinstance(trade, Transfer):
            if trade.direction == "spot_to_derivative":
                if trade.amount > spot_cash:
                    raise ValueError("Transfer exceeds funded spot cash")
                spot_cash -= trade.amount
                derivative_cash += trade.amount
            else:
                funding = funding_summary(ledger, trade.timestamp_ns)
                if funding["cash_lower"] is None:
                    raise UnresolvedFunding("Withdrawal funding cash is unresolved")
                remaining = (derivative_cash + funding["cash_lower"] + short_entry_notional
                             - short_quantity * trade.mark - trade.amount)
                if remaining < short_quantity * trade.mark * ledger.transfer_margin_fraction:
                    message = ("Withdrawal exceeds selected-leverage transfer limit"
                               if ledger.margin_mode == MARKED_LEVERAGE
                               else "Withdrawal exceeds marked one-times transfer limit")
                    raise ValueError(message)
                spot_cash += trade.amount
                derivative_cash -= trade.amount
            continue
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
                mark: F | None = None, market: str = "BTC") -> Trade:
    """Use depth VWAP followed by adverse movement and outward grid pricing."""
    rate(adverse, "Adverse execution")
    profile = instrument(market)
    raw = quote_book(book, profile.spot_asset if leg == "spot" else market,
                     side, quantity, ZERO, ZERO, at_ns)
    adjusted = raw.raw_price * (1 + adverse if side == "buy" else 1 - adverse)
    price = outward_price(adjusted, side, leg, market)
    fee = fee_rate if fee_rate is not None else SPOT_FEE if leg == "spot" else PERPETUAL_FEE
    return Trade(operation_id, leg, side, at_ns, quantity, raw.raw_price,
                 price, fee, mark, market)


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
        if event.market != ledger.market:
            raise ValueError("Funding event must use the ledger market")
        key = event.financial_key()
        prior = merged.get(key)
        if prior is None or event.available_at_ns < prior.available_at_ns:
            merged[key] = event
    ordered = tuple(sorted(merged.values(), key=lambda event: (
        event.timestamp_ns, event.available_at_ns, repr(event.financial_key()))))
    return ledger if ordered == ledger.funding_events else replace(ledger, funding_events=ordered)


def _short_headrooms(balance, funding_lower, trade, margin_mode=LEGACY_MARGIN,
                     selected_leverage=1):
    if trade.mark is None:
        raise ValueError("A new short requires its contemporaneous mark reference")
    quantity = balance.short_quantity + trade.quantity
    entry_notional = balance.short_entry_notional + trade.notional
    cash = balance.derivative_cash_without_funding + funding_lower - trade.fee_amount
    equity = cash + entry_notional - quantity * trade.mark
    margin_fraction = F(1, selected_leverage) if margin_mode == MARKED_LEVERAGE else F(1)
    headrooms = {"marked_notional": equity - quantity * trade.mark * margin_fraction}
    if margin_mode == LEGACY_MARGIN:
        return {"executed_notional": equity - entry_notional, **headrooms}
    if margin_mode not in (MARKED_MARGIN, MARKED_LEVERAGE):
        raise ValueError("Unsupported margin mode")
    return headrooms


def apply_trade(ledger: Ledger, trade: Trade) -> Ledger:
    """Commit one funded fill, with exact operation-ID retry behavior."""
    if not isinstance(trade, Trade):
        raise ValueError("A fill requires a Trade")
    if trade.market != ledger.market:
        raise ValueError("Trade must use the ledger market")
    for prior in ledger.trades + ledger.transfers:
        if prior.operation_id == trade.operation_id:
            if prior != trade:
                raise ValueError("Operation ID conflicts with an existing fill")
            return ledger
    _validate_new_trade_time(ledger, trade.timestamp_ns)
    balance = balances(ledger)
    if trade.leg == "perpetual" and trade.side == "sell":
        if balance.short_quantity + trade.quantity > balance.spot_quantity:
            raise ValueError("New short exceeds fee-net retained spot inventory")
        funding = funding_summary(ledger, trade.timestamp_ns)
        if funding["cash_lower"] is None:
            raise UnresolvedFunding("New short funding cash is unresolved")
        if min(_short_headrooms(balance, funding["cash_lower"], trade, ledger.margin_mode,
                                ledger.selected_leverage).values()) < 0:
            message = ("New short exceeds funded selected-leverage entry limit"
                       if ledger.margin_mode == MARKED_LEVERAGE
                       else "New short exceeds funded one-times entry limits")
            raise ValueError(message)
    return replace(ledger, trades=ledger.trades + (trade,))


def apply_transfer(ledger: Ledger, transfer: Transfer) -> Ledger:
    """Commit a funded internal USDC movement with idempotent operation IDs."""
    if not isinstance(transfer, Transfer):
        raise ValueError("A cash movement requires a Transfer")
    if transfer.market != ledger.market:
        raise ValueError("Transfer must use the ledger market")
    for prior in ledger.trades + ledger.transfers:
        if prior.operation_id == transfer.operation_id:
            if prior != transfer:
                raise ValueError("Operation ID conflicts with an existing operation")
            return ledger
    operations = ledger.trades + ledger.transfers
    if operations and transfer.timestamp_ns <= max(item.timestamp_ns for item in operations):
        raise ValueError("Transfer must follow recorded operations with a distinct clock")
    return replace(ledger, transfers=ledger.transfers + (transfer,))


def _largest_lots(upper, feasible, lot=LOT):
    low = 0
    while low < upper:
        middle = (low + upper + 1) // 2
        if feasible(middle * lot):
            low = middle
        else:
            upper = middle - 1
    return low * lot


def _hedge_upper_bound(balance, cash, book, mark, adverse, available, market="BTC",
                       margin_mode=LEGACY_MARGIN, selected_leverage=1):
    """Bound feasible quantity before exact checks of rounded VWAP prices."""
    exact_positive(mark, "Perpetual mark")
    rate(adverse, "Adverse execution")
    if not book.bids:
        return 0
    lot = instrument(market).perpetual_lot
    best = outward_price(book.bids[0][0] * (1 - adverse), "sell", "perpetual", market)
    worst = outward_price(book.bids[-1][0] * (1 - adverse), "sell", "perpetual", market)
    upper = min(available, sum((q for _, q in book.bids), ZERO))
    if margin_mode == LEGACY_MARGIN:
        executed_cash = cash - balance.short_quantity * mark
        if executed_cash <= 0:
            return 0
        upper = min(upper, executed_cash / (mark + PERPETUAL_FEE * worst))
    elif margin_mode not in (MARKED_MARGIN, MARKED_LEVERAGE):
        raise ValueError("Unsupported margin mode")
    margin_fraction = F(1, selected_leverage) if margin_mode == MARKED_LEVERAGE else F(1)
    marked_denominator = (1 + margin_fraction) * mark - (1 - PERPETUAL_FEE) * best
    if marked_denominator > 0:
        marked_cash = (cash + balance.short_entry_notional
                       - (1 + margin_fraction) * balance.short_quantity * mark)
        upper = min(upper, max(ZERO, marked_cash / marked_denominator))
    return max(0, int(upper // lot))


def _greatest_feasible(upper, feasible, lot=LOT):
    # Rounded sell VWAP can make fee constraints non-monotone at a price step.
    for lots in range(upper, 0, -1):
        quantity = lots * lot
        if feasible(quantity):
            return quantity
    return ZERO


def plan_entry(ledger, spot_book, perpetual_book, mark, at_ns, adverse=ZERO):
    """Choose gross spot size whose net hedge fits both decision-time wallets."""
    _validate_new_trade_time(ledger, at_ns)
    profile = instrument(ledger.market)
    spot_lot, perpetual_lot = profile.spot_lot, profile.perpetual_lot
    balance = balances(ledger)
    funding = funding_summary(ledger, at_ns)
    if funding["cash_lower"] is None:
        raise UnresolvedFunding("Decision-time derivative cash is unresolved")
    spot_depth = sum((quantity for _, quantity in spot_book.asks), ZERO)
    perpetual_depth = sum((quantity for _, quantity in perpetual_book.bids), ZERO)
    if not spot_depth or not perpetual_depth:
        return {"gross_spot_quantity": ZERO, "planned_hedge_quantity": ZERO,
                "decision_at_ns": at_ns, "displayed_spot_depth": spot_depth,
                "displayed_perpetual_depth": perpetual_depth}
    upper = int(min(spot_depth, balance.spot_cash / spot_book.asks[0][0]) // spot_lot)
    possible_inventory = max(
        ZERO, balance.spot_quantity + upper * spot_lot * (1 - SPOT_FEE) - balance.short_quantity)
    hedge_upper = _hedge_upper_bound(
        balance, balance.derivative_cash_without_funding + funding["cash_lower"],
        perpetual_book, mark, adverse, possible_inventory, ledger.market,
        ledger.margin_mode, ledger.selected_leverage) * perpetual_lot
    strict_gross_limit = ((hedge_upper + perpetual_lot - balance.spot_quantity + balance.short_quantity)
                          / ((1 - SPOT_FEE) * spot_lot))
    upper = min(upper, max(0, (strict_gross_limit.numerator - 1) // strict_gross_limit.denominator))

    def feasible(gross):
        spot = quote_trade(spot_book, "spot", "buy", gross, at_ns,
                           "planned-spot", adverse, market=ledger.market)
        hedge = ((balance.spot_quantity + gross - spot.fee_amount - balance.short_quantity)
                 // perpetual_lot) * perpetual_lot
        if spot.notional > balance.spot_cash or hedge > perpetual_depth:
            return False
        if hedge <= 0:
            return True
        perpetual = quote_trade(perpetual_book, "perpetual", "sell", hedge, at_ns,
                                "planned-perpetual", adverse, mark=mark, market=ledger.market)
        return min(_short_headrooms(balance, funding["cash_lower"], perpetual,
                                    ledger.margin_mode, ledger.selected_leverage).values()) >= 0

    gross = _greatest_feasible(upper, feasible, spot_lot)
    hedge = ((balance.spot_quantity + gross * (1 - SPOT_FEE) - balance.short_quantity)
             // perpetual_lot) * perpetual_lot
    return {"gross_spot_quantity": gross, "planned_hedge_quantity": max(ZERO, hedge),
            "decision_at_ns": at_ns, "displayed_spot_depth": spot_depth,
            "displayed_perpetual_depth": perpetual_depth}


def spot_buy_trade(ledger, book, target_quantity, at_ns, operation_id, adverse=ZERO):
    _validate_new_trade_time(ledger, at_ns)
    lot = instrument(ledger.market).spot_lot
    balance = balances(ledger)
    exact_nonnegative(target_quantity, "Planned spot quantity")
    upper = int(min(target_quantity, sum((q for _, q in book.asks), ZERO)) // lot)
    quantity = _largest_lots(
        upper, lambda q: quote_trade(book, "spot", "buy", q, at_ns, operation_id,
                                     adverse, market=ledger.market).notional <= balance.spot_cash, lot)
    return quote_trade(book, "spot", "buy", quantity, at_ns, operation_id,
                       adverse, market=ledger.market) if quantity else None


def hedge_trade(ledger, book, mark, at_ns, operation_id, adverse=ZERO, max_quantity=None):
    _validate_new_trade_time(ledger, at_ns)
    lot = instrument(ledger.market).perpetual_lot
    balance = balances(ledger)
    available = max(ZERO, balance.spot_quantity - balance.short_quantity)
    if max_quantity is not None:
        exact_nonnegative(max_quantity, "Maximum hedge quantity")
        available = min(available, max_quantity)
    if available < lot:
        return None
    if not book.bids:
        return None
    funding = funding_summary(ledger, at_ns)
    if funding["cash_lower"] is None:
        raise UnresolvedFunding("Hedge collateral funding is unresolved")
    upper = _hedge_upper_bound(
        balance, balance.derivative_cash_without_funding + funding["cash_lower"],
        book, mark, adverse, available, ledger.market, ledger.margin_mode,
        ledger.selected_leverage)

    def feasible(quantity):
        trade = quote_trade(book, "perpetual", "sell", quantity, at_ns, operation_id,
                            adverse, mark=mark, market=ledger.market)
        return min(_short_headrooms(balance, funding["cash_lower"], trade,
                                    ledger.margin_mode, ledger.selected_leverage).values()) >= 0

    quantity = _greatest_feasible(upper, feasible, lot)
    return quote_trade(book, "perpetual", "sell", quantity, at_ns, operation_id,
                       adverse, mark=mark, market=ledger.market) if quantity else None


def _validate_new_trade_time(ledger, at_ns):
    timestamp_ns(at_ns)
    if ledger.trades and at_ns < ledger.trades[-1].timestamp_ns:
        raise ValueError("Execution sizing precedes a recorded fill")
    if ledger.transfers and at_ns <= ledger.transfers[-1].timestamp_ns:
        raise ValueError("Execution sizing must follow recorded transfers with a distinct clock")


def liquidation_value(ledger, spot_book, perpetual_book, mark, at_ns, adverse=ZERO,
                      maintenance_fraction=None, evidence_at_ns: int | None = None,
                      minimum_order_notional: F | None = None):
    """Conditional closing quotes with funding, dust and order minima separate.

    An explicit minimum qualifies each required closing intent. Formula cash
    remains hypothetical when a required intent falls below that minimum.
    Omitting the minimum preserves the low-level quote's original field set.
    Observer valuations and prior quote reconciliations pass the policy minimum.
    """
    timestamp_ns(at_ns)
    if minimum_order_notional is not None:
        exact_positive(minimum_order_notional, "Minimum closing order notional")
    profile = instrument(ledger.market)
    maintenance_fraction = (profile.maintenance_fraction
                            if maintenance_fraction is None else maintenance_fraction)
    rate(maintenance_fraction, "Maintenance fraction")
    balance = balances(ledger, at_ns)
    if balance.short_quantity:
        exact_positive(mark, "Perpetual mark")
    funding = funding_summary(ledger, at_ns, evidence_at_ns)
    sell_quantity = (balance.spot_quantity // profile.spot_lot) * profile.spot_lot
    spot = quote_trade(spot_book, "spot", "sell", sell_quantity, at_ns,
                       "valuation-spot", adverse, market=ledger.market) if sell_quantity else None
    cover = quote_trade(perpetual_book, "perpetual", "buy", balance.short_quantity, at_ns,
                        "valuation-cover", adverse, market=ledger.market) if balance.short_quantity else None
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
    result = {"funding": funding, "balances": balance, "spot_exit": spot, "perpetual_cover": cover,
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
    if minimum_order_notional is not None:
        closing_trades = {"spot": spot, "perpetual": cover}
        unsupported = [leg for leg, trade in closing_trades.items()
                       if trade is not None and trade.notional < minimum_order_notional]
        result["closing_order_qualification"] = {
            "minimum_order_notional": minimum_order_notional,
            "required_closing_notionals": {
                leg: trade.notional if trade is not None else ZERO
                for leg, trade in closing_trades.items()},
            "unsupported_closing_legs": unsupported,
            "native_closing_supported_under_declared_minimum": not unsupported,
            "classification": ("hypothetical_unsupported_close" if unsupported
                               else "conditional_modeled_close"),
            "retained_inventory_if_close_unexecuted": {
                "spot_quantity": balance.spot_quantity,
                "short_quantity": balance.short_quantity} if unsupported else None,
        }
    return result


def to_dict(ledger):
    extended = bool(ledger.transfers) or ledger.margin_mode != LEGACY_MARGIN

    def encode(value):
        return str(value) if isinstance(value, F) else value

    def record(item):
        return {key: encode(value) for key, value in vars(item).items()
                if key != "market" or ledger.market != "BTC" or extended}

    value = {"schema": "hyperliquid-carry-ledger-v1",
             "initial_spot_cash": str(ledger.initial_spot_cash),
             "initial_derivative_cash": str(ledger.initial_derivative_cash),
             "trades": [record(trade) for trade in ledger.trades],
             "funding_events": [record(event) for event in ledger.funding_events]}
    if ledger.market != "BTC":
        value.update(schema="hyperliquid-carry-ledger-v2", market=ledger.market)
    if extended:
        value.update(schema="hyperliquid-carry-ledger-v3", market=ledger.market,
                     margin_mode=ledger.margin_mode,
                     transfers=[record(item) for item in ledger.transfers])
    if ledger.margin_mode == MARKED_LEVERAGE:
        value.update(schema="hyperliquid-carry-ledger-v4",
                     selected_leverage=ledger.selected_leverage)
    return value


def from_dict(value):
    schema = value.get("schema")
    if schema not in ("hyperliquid-carry-ledger-v1", "hyperliquid-carry-ledger-v2",
                      "hyperliquid-carry-ledger-v3", "hyperliquid-carry-ledger-v4"):
        raise ValueError("Unsupported carry ledger schema")
    market = value.get("market", "BTC")
    if schema == "hyperliquid-carry-ledger-v1" and market != "BTC":
        raise ValueError("Legacy carry ledgers require the BTC market")
    explicit_market = schema != "hyperliquid-carry-ledger-v1"
    if explicit_market and "market" not in value:
        raise ValueError("Carry ledger requires an explicit market")
    leveraged = schema == "hyperliquid-carry-ledger-v4"
    extended = schema in ("hyperliquid-carry-ledger-v3", "hyperliquid-carry-ledger-v4")
    if not extended and ("margin_mode" in value or "transfers" in value):
        raise ValueError("Transfer and margin fields require carry ledger v3")
    if leveraged:
        if value.get("margin_mode") != MARKED_LEVERAGE or "selected_leverage" not in value:
            raise ValueError("Carry ledger v4 requires explicit selected leverage and marked-leverage mode")
    elif "selected_leverage" in value or value.get("margin_mode") == MARKED_LEVERAGE:
        raise ValueError("Selected leverage requires carry ledger v4")
    instrument(market)

    def fraction(item):
        if not isinstance(item, str):
            raise ValueError("Persisted financial values must be exact strings")
        return F(item)

    trades, events = [], []
    for record in value["trades"]:
        fields = dict(record)
        if explicit_market and "market" not in fields:
            raise ValueError("Carry ledger trades require an explicit market")
        for key in ("quantity", "raw_price", "price", "fee_rate"):
            fields[key] = fraction(fields[key])
        fields["mark"] = None if fields["mark"] is None else fraction(fields["mark"])
        trades.append(Trade(**fields))
    for record in value["funding_events"]:
        fields = dict(record)
        if explicit_market and "market" not in fields:
            raise ValueError("Carry ledger funding requires an explicit market")
        for key in ("rate", "payment_error_usdc"):
            fields[key] = fraction(fields[key])
        for key in ("oracle_lower", "oracle_upper"):
            fields[key] = None if fields[key] is None else fraction(fields[key])
        events.append(FundingEvent(**fields))
    transfers = []
    if extended:
        for record in value["transfers"]:
            fields = dict(record)
            if "market" not in fields:
                raise ValueError("Carry ledger transfers require an explicit market")
            fields["amount"] = fraction(fields["amount"])
            fields["mark"] = None if fields["mark"] is None else fraction(fields["mark"])
            transfers.append(Transfer(**fields))
    return Ledger(fraction(value["initial_spot_cash"]), fraction(value["initial_derivative_cash"]),
                  tuple(trades), tuple(events), market, tuple(transfers),
                  value["margin_mode"] if extended else LEGACY_MARGIN,
                  value["selected_leverage"] if leveraged else 1)

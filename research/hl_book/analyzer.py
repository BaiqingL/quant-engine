"""Offline descriptive analysis of an existing-Hyperliquid-book capture.

This module never opens a network connection or places orders. Quoted returns
are hypothetical price comparisons, not fills, portfolio returns or validation
of a profitable strategy. Run with ``python -m research.hl_book.analyzer``.
"""
from __future__ import annotations

import argparse
from collections import Counter
from decimal import Decimal, InvalidOperation, localcontext
import hashlib
import json
import math
import os
from pathlib import Path
import stat
import statistics
import sys

# Frozen before inspecting forward returns. This contract is intentionally not
# configurable from the CLI: selecting horizons after seeing outcomes is research.
METHOD = {'version': 'exploratory-hl-quote-benchmark-v1',
 'status': 'descriptive exploratory analysis; no fills, fitted model, holdout or profitability '
           'claim',
 'grid_seconds': 60.0,
 'grid_anchor': 'capture_started_at_epoch',
 'horizons_seconds': [1.0, 5.0, 30.0, 60.0],
 'assumed_outbound_delay_seconds': 1.0,
 'maximum_freshness_and_endpoint_lateness_seconds': 1.5,
 'scenarios': ['top1_imbalance_sign', 'top5_imbalance_sign', 'always_long', 'always_short'],
 'signal': 'sign((bid quantity - ask quantity)/(bid quantity + ask quantity)); zero is no signal',
 'decision': 'first distinct observed book at or after common clock, no more than1.5s late; first '
             'frame cannot be skipped for quality or signal',
 'entry': 'first new source snapshot at or after decision collector time plus1s, source no more '
          'than1.5s late; no skipping invalid/insufficient-depth frame',
 'exit': 'intent at entry collector time plus horizon; first source snapshot at or after intent '
         'plus1s, source no more than1.5s late; no skipping invalid/insufficient-depth frame',
 'coverage': 'same contiguous segment from decision to exit, excluding invalid/stale frames, '
             'missing reads, nonmonotonic clocks, or >1.5s gaps',
 'notional_quote_currency': 100.0,
 'taker_fee_bps_per_side': 4.5,
 'costs': 'normalized long ask to bid and short bid to ask; fees use actual entry and exit '
          'notional, subcent precision, best-level capacity both endpoints; no passive fills or '
          'lot rounding inferred',
 'funding': 'any entry-source through exit-observed window crossing UTC hour labeled '
            'funding_unknown, no zero assumption',
 'limitations': ['assumed1s outbound latency is not measured order/ack latency',
                 'sampled L2 and displayed liquidity do not establish fills or cancellations',
                 'no lot metadata/actual order quantity/funding/oracle/account fee tier',
                 'shared minute grid outcomes and horizons overlap and are dependent',
                 'descriptive net quoted-return excludes unseen slippage and financing beyond '
                 'labeled hourly crossings',
                 'all scenarios and horizons retained; no selected winner or p-value']}

MAX_FILE_BYTES = 64 * 1024 * 1024
MAX_LINE_BYTES = 1024 * 1024
MAX_RECORDS = 40000
D = Decimal
POLL_KINDS = {"book_observation", "duplicate_book", "source_missing", "invalid_source_payload", "source_read_error"}


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def strict_json(raw):
    def reject(_):
        raise ValueError("nonfinite_json_constant")
    def pairs(items):
        result = {}
        for key, value in items:
            if key in result:
                raise ValueError("duplicate_json_key")
            result[key] = value
        return result
    result = json.loads(raw, parse_constant=reject, object_pairs_hook=pairs)
    pending = [(result, 0)]
    while pending:
        value, depth = pending.pop()
        if depth > 64:
            raise ValueError("json_nesting_exceeds_limit")
        if isinstance(value, dict):
            pending.extend((item, depth+1) for item in value.values())
        elif isinstance(value, list):
            pending.extend((item, depth+1) for item in value)
    return result


def number(value):
    try:
        return type(value) in (int, float) and math.isfinite(value)
    except OverflowError:
        return False


def decimal(value, positive=True):
    if not isinstance(value, str) or not 0 < len(value) <= 80:
        raise ValueError("invalid_book_decimal")
    try:
        result = D(value)
    except InvalidOperation:
        raise ValueError("invalid_book_decimal") from None
    if (not result.is_finite() or result < 0 or result > D("1e18")
            or (result != 0 and result < D("1e-18")) or (positive and result == 0)):
        raise ValueError("invalid_book_decimal")
    return result


def book_values(book):
    if not isinstance(book, dict) or book.get("coin") != "SOL":
        raise ValueError("invalid_book_identity")
    if not number(book.get("time")) or book["time"] <= 0:
        raise ValueError("invalid_book_source_time")
    levels = book.get("levels")
    if not isinstance(levels, list) or len(levels) != 2:
        raise ValueError("invalid_book_sides")
    parsed = []
    for side in levels:
        if not isinstance(side, list) or not 1 <= len(side) <= 5:
            raise ValueError("invalid_book_depth")
        values = []
        for level in side:
            if not isinstance(level, dict) or type(level.get("n")) is not int or not 0 < level["n"] <= 10**9:
                raise ValueError("invalid_order_count")
            values.append((decimal(level.get("px")), decimal(level.get("sz"))))
        parsed.append(values)
    bids, asks = parsed
    if bids[0][0] >= asks[0][0]:
        raise ValueError("locked_or_crossed_book")
    if any(a[0] <= b[0] for a, b in zip(bids, bids[1:])) or any(a[0] >= b[0] for a, b in zip(asks, asks[1:])):
        raise ValueError("unordered_or_duplicate_levels")
    bid, ask = bids[0][0], asks[0][0]
    bid_q, ask_q = bids[0][1], asks[0][1]
    bid_5q, ask_5q = sum(q for _, q in bids), sum(q for _, q in asks)
    return dict(bid=bid, ask=ask, mid=(bid + ask)/2, bid_q=bid_q, ask_q=ask_q,
                bid_depth=bid * bid_q, ask_depth=ask * ask_q,
                top1_imbalance=(bid_q-ask_q)/(bid_q+ask_q),
                top5_imbalance=(bid_5q-ask_5q)/(bid_5q+ask_5q))


def validate_footer_semantics(header, footer, events):
    """The final size-rejected attempt is not a written market observation."""
    reason = footer.get("stop_reason")
    if not isinstance(reason, str) or reason not in {"duration_complete", "signal_requested_stop", "output_size_limit", "unexpected_failure"}:
        raise ValueError("invalid_capture_stop_reason")
    elapsed = footer.get("elapsed_monotonic_seconds")
    duration = header["duration_limit_seconds"]
    last_poll = max((event["elapsed_monotonic_seconds"] for event in events), default=0.0)
    if not number(elapsed) or elapsed < 0 or elapsed+1e-6 < last_poll or elapsed > duration+5:
        raise ValueError("invalid_capture_footer_duration")
    if reason == "duration_complete" and elapsed+1e-6 < duration:
        raise ValueError("premature_duration_complete")
    rejected = reason == "output_size_limit"
    attempted = footer.get("attempted_polls")
    if type(attempted) is not int or attempted != len(events)+int(rejected):
        raise ValueError("invalid_attempted_poll_count")
    counters = footer.get("counters")
    if (not isinstance(counters, dict) or any(not isinstance(key, str) or type(value) is not int or value < 0
                                             for key, value in counters.items())):
        raise ValueError("invalid_capture_counters")
    expected = Counter()
    seen = set()
    for event in events:
        expected[event["kind"]] += 1
        expected.update(event.get("flags", []))
        if "source_sha256" in event:
            seen.add(event["source_sha256"])
    if header["version"] == "existing-hl-book-capture-v2":
        if footer.get("counters_scope") != "attempted_polls" or type(footer.get("written_polls")) is not int or footer["written_polls"] != len(events):
            raise ValueError("invalid_written_poll_accounting")
        final = footer.get("unwritten_final_poll")
        if rejected:
            if (not isinstance(final, dict) or not isinstance(final.get("kind"), str) or final["kind"] not in POLL_KINDS
                    or type(final.get("poll_sequence")) is not int or final["poll_sequence"] != len(events)
                    or not isinstance(final.get("flags"), list) or any(not isinstance(flag, str) for flag in final["flags"])):
                raise ValueError("invalid_unwritten_final_poll")
            expected[final["kind"]] += 1
            expected.update(final["flags"])
            expected["output_record_rejected_by_size_limit"] += 1
            if final["kind"] in {"book_observation", "duplicate_book"}:
                digest = final.get("source_sha256")
                if not isinstance(digest, str) or len(digest) != 64 or any(char not in "0123456789abcdef" for char in digest):
                    raise ValueError("invalid_unwritten_book_hash")
                if final["kind"] == "duplicate_book" and (not events or digest != events[-1].get("source_sha256")):
                    # Error polls do not replace the last successful book.
                    prior = next((event.get("source_sha256") for event in reversed(events) if "source_sha256" in event), None)
                    if digest != prior:
                        raise ValueError("unknown_unwritten_duplicate_reference")
                seen.add(digest)
        elif final is not None:
            raise ValueError("unexpected_unwritten_final_poll")
        if Counter(counters) != expected:
            raise ValueError("capture_counter_mismatch")
        if footer.get("distinct_observed_book_fingerprints") != len(seen):
            raise ValueError("capture_fingerprint_count_mismatch")
    elif rejected:
        # v1 omitted the rejected row. Its exact hash/flags cannot be recovered;
        # verify only the bounded possible discrepancy and state that limit.
        delta = Counter(counters)
        delta.subtract(expected)
        if (any(value < 0 or value > 1 for value in delta.values())
                or sum(delta[kind] for kind in POLL_KINDS) != 1
                or delta["output_record_rejected_by_size_limit"] != 1
                or footer.get("distinct_observed_book_fingerprints") not in (len(seen), len(seen)+1)):
            raise ValueError("invalid_legacy_rejected_poll_accounting")
    else:
        if Counter(counters) != expected or footer.get("distinct_observed_book_fingerprints") != len(seen):
            raise ValueError("capture_counter_mismatch")


def load_capture(path, allow_incomplete=False):
    """Validate provenance and retain bad frames as explicit coverage breaks."""
    path = Path(path)
    # The artifact must be an immutable regular file. Nonblocking open prevents
    # FIFO/device input from hanging this offline analysis; the extra byte and
    # before/after metadata checks reject growth while reading.
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as source:
        before = os.fstat(source.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError("capture_not_regular_file")
        if before.st_size > MAX_FILE_BYTES:
            raise ValueError("capture_exceeds_size_limit")
        raw = source.read(MAX_FILE_BYTES + 1)
        after = os.fstat(source.fileno())
    current = path.stat()
    def identity(info):
        return (info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns)
    if identity(before) != identity(after) or identity(after) != identity(current) or len(raw) != after.st_size:
        raise ValueError("capture_changed_during_read")
    if len(raw) > MAX_FILE_BYTES or not raw.endswith(b"\n"):
        raise ValueError("capture_oversized_or_unterminated")
    lines = raw.splitlines(keepends=True)
    if not 1 <= len(lines) <= MAX_RECORDS:
        raise ValueError("invalid_record_count")
    if any(len(line) > MAX_LINE_BYTES for line in lines):
        raise ValueError("record_exceeds_size_limit")
    try:
        rows = [strict_json(line) for line in lines]
    except RecursionError:
        raise ValueError("json_nesting_exceeds_limit") from None
    if any(not isinstance(row, dict) for row in rows):
        raise ValueError("invalid_record_object")
    header = rows[0]
    if header.get("kind") != "capture_start" or header.get("version") not in ("existing-hl-book-capture-v1", "existing-hl-book-capture-v2"):
        raise ValueError("unknown_capture_contract")
    start = header.get("capture_started_at_epoch")
    if not number(start) or start <= 0:
        raise ValueError("invalid_capture_start")
    duration = header.get("duration_limit_seconds")
    if not number(duration) or not 0 < duration <= 3600:
        raise ValueError("invalid_capture_duration")
    footer = rows[-1] if rows[-1].get("kind") == "capture_complete" else None
    if footer:
        prefix = b"".join(lines[:-1])
        if (footer.get("sha256_before_footer") != hashlib.sha256(prefix).hexdigest()
                or footer.get("bytes_before_footer") != len(prefix)
                or footer.get("records_before_footer") != len(lines)-1
                or footer.get("version") != header["version"]):
            raise ValueError("corrupt_capture_footer")
        if not number(footer.get("capture_finished_at_epoch")) or footer["capture_finished_at_epoch"] < start:
            raise ValueError("invalid_capture_finish")
    elif not allow_incomplete:
        raise ValueError("incomplete_capture_requires_explicit_flag")
    events = rows[1:-1] if footer else rows[1:]
    counts, flags, exclusions = Counter(), Counter(), Counter()
    books = []
    quality_breaks = []
    previous_book = None
    previous_hash = None
    source_highwater = receipt_highwater = wall_highwater = mono_highwater = None
    previous_poll_wall = None
    segment = 0
    last_wall = start
    for index, row in enumerate(events):
        kind = row.get("kind")
        if not isinstance(kind, str) or kind not in POLL_KINDS:
            raise ValueError("unexpected_record_kind")
        if row.get("poll_sequence") != index or type(row.get("poll_sequence")) is not int:
            raise ValueError("noncontiguous_poll_sequence")
        wall, mono = row.get("collector_received_at_epoch"), row.get("elapsed_monotonic_seconds")
        if not number(wall) or not number(mono) or wall <= 0 or mono < 0:
            raise ValueError("invalid_collector_clock")
        if mono > duration+5 or wall > start+duration+5:
            raise ValueError("collector_clock_outside_bounded_capture")
        counts[kind] += 1
        last_wall = max(last_wall, wall)
        reasons = []
        if wall < start or (wall_highwater is not None and wall < wall_highwater) or (mono_highwater is not None and mono < mono_highwater):
            reasons.append("collector_clock_regressed")
        if previous_poll_wall is not None and wall - previous_poll_wall > 1.5:
            reasons.append("collector_gap_above_1p5s")
        wall_highwater = max(wall, wall_highwater or wall)
        mono_highwater = max(mono, mono_highwater or mono)
        previous_poll_wall = wall
        row_flags = row.get("flags", [] if header["version"] == "existing-hl-book-capture-v1" and kind not in ("book_observation", "duplicate_book") else None)
        if not isinstance(row_flags, list) or any(not isinstance(flag, str) for flag in row_flags):
            raise ValueError("invalid_flags")
        flags.update(row_flags)
        if kind in ("source_missing", "invalid_source_payload", "source_read_error"):
            exclusions[kind] += 1
            controlled_codes = {"source_file_oversized", "source_not_regular_file", "nonfinite_json_constant",
                                "duplicate_json_key", "invalid_mirror_envelope", "invalid_book_source_identity",
                                "invalid_book_sides", "invalid_book_depth_bound", "invalid_level_order_count",
                                "invalid_level_decimal", "invalid_source_payload", "source_read_error"}
            code = row.get("reason_code")
            failure_reasons = reasons + row_flags + [kind]
            if isinstance(code, str) and code in controlled_codes:
                failure_reasons.append(code)
            quality_breaks.append(dict(poll_sequence=index, observed=wall_highwater,
                                       reasons=sorted(set(failure_reasons))))
            segment += 1
            continue
        if kind == "book_observation":
            book = row.get("book")
            digest = hashlib.sha256(canonical(book)).hexdigest()
            if digest != row.get("source_sha256"):
                raise ValueError("book_hash_mismatch")
            if previous_hash == digest:
                raise ValueError("duplicate_mislabeled_as_new_book")
            previous_book, previous_hash = book, digest
        else:
            if "book" in row or previous_book is None or row.get("source_sha256") != previous_hash:
                raise ValueError("unknown_duplicate_reference")
            book = previous_book
        if not isinstance(book, dict) or row.get("book_source_time_ms") != book.get("time"):
            raise ValueError("book_source_identity_mismatch")
        source_ms, receipt = row.get("book_source_time_ms"), row.get("mirror_received_at_epoch")
        if not number(source_ms) or not number(receipt) or source_ms <= 0 or receipt <= 0:
            raise ValueError("invalid_source_clock")
        source = source_ms / 1000.0
        if source > receipt or receipt > wall:
            reasons.append("noncausal_source_or_receipt_clock")
        if source_highwater is not None and source < source_highwater:
            reasons.append("source_clock_regressed")
        if receipt_highwater is not None and receipt < receipt_highwater:
            reasons.append("receipt_clock_regressed")
        if kind == "book_observation" and source_highwater is not None and source == source_highwater:
            reasons.append("same_source_time_changed_book")
        if source_highwater is not None and source - source_highwater > 1.5:
            reasons.append("source_gap_above_1p5s")
        if wall-source > 1.5:
            reasons.append("source_age_above_1p5s")
        source_highwater = max(source, source_highwater or source)
        receipt_highwater = max(receipt, receipt_highwater or receipt)
        try:
            values = book_values(book)
        except ValueError as error:
            values = {}
            reasons.append(str(error))
        if reasons:
            segment += 1
            quality_breaks.append(dict(poll_sequence=index, observed=wall_highwater,
                                       reasons=sorted(set(reasons + row_flags))))
            exclusions.update(set(reasons))
        if kind == "book_observation":
            books.append(dict(poll_sequence=index, observed=wall, source=source,
                              receipt=receipt, segment=segment, valid=not reasons,
                              invalid_reasons=sorted(set(reasons)), values=values))
    if footer:
        validate_footer_semantics(header, footer, events)
    return dict(path=str(path.resolve()), input_sha256=hashlib.sha256(raw).hexdigest(),
                bytes=len(raw), header=header, footer=footer,
                capture_complete=footer is not None, stop_reason=footer.get("stop_reason") if footer else None,
                legacy_unwritten_poll_details_unknown=bool(footer and header["version"] == "existing-hl-book-capture-v1" and footer["stop_reason"] == "output_size_limit"),
                observed_until_epoch=last_wall, counts=dict(counts), flags=dict(flags),
                exclusions=dict(exclusions), books=books, quality_breaks=quality_breaks)


def distribution(values):
    values = sorted(float(value) for value in values)
    if not values:
        return dict(n=0, mean=None, median=None, minimum=None, maximum=None, p95=None)
    return dict(n=len(values), mean=statistics.fmean(values), median=statistics.median(values),
                minimum=values[0], maximum=values[-1], p95=values[max(0, math.ceil(.95*len(values))-1)])


def sign(value):
    return 1 if value > 0 else -1 if value < 0 else 0


def quoted_return(entry, exit_book, side):
    """Unrounded normalized comparison, with fees on each side's actual notional."""
    with localcontext() as context:
        context.prec = 40
        start, finish = entry["values"], exit_book["values"]
        entry_px = start["ask"] if side == 1 else start["bid"]
        exit_px = finish["bid"] if side == 1 else finish["ask"]
        quantity = D("100")/entry_px
        if quantity > (start["ask_q"] if side == 1 else start["bid_q"]):
            return dict(status="entry_best_level_capacity_insufficient")
        if quantity > (finish["bid_q"] if side == 1 else finish["ask_q"]):
            return dict(status="exit_best_level_capacity_insufficient")
        entry_notional, exit_notional = quantity*entry_px, quantity*exit_px
        fee = (entry_notional+exit_notional)*D("0.00045")
        gross = D(side)*(exit_notional-entry_notional)
        net = gross-fee
        return dict(status="labeled", direction=side,
                    entry_price=str(entry_px), exit_price=str(exit_px),
                    hypothetical_unrounded_quantity=str(quantity),
                    gross_quoted_return_bps=float(gross/entry_notional*10000),
                    fee_bps_of_entry_notional=float(fee/entry_notional*10000),
                    net_quoted_return_bps=float(net/entry_notional*10000),
                    net_quoted_change_per_100=str(net), fees_per_100=str(fee))


def first_source_after(books, start_index, deadline):
    # Keep invalid frames: a bad first post-deadline snapshot must not be
    # bypassed for a later/favorable price. Coverage breaks remain explicit.
    for index in range(start_index, len(books)):
        if books[index]["source"] >= deadline:
            return index
    return None


def benchmark(capture):
    books, start = capture["books"], capture["header"]["capture_started_at_epoch"]
    until = capture["observed_until_epoch"]
    rows = []
    cursor = 0
    if not number(until) or until < start or until-start > 3605:
        raise ValueError("invalid_benchmark_clock_range")
    grids = min(61, max(0, int(math.floor((until-start)/60.0))+1))
    for grid_index in range(grids):
        grid = start + grid_index*60.0
        while cursor < len(books) and books[cursor]["observed"] < grid:
            cursor += 1
        decision = books[cursor] if cursor < len(books) else None
        decision_status = None
        if decision is None:
            decision_status = "decision_missing"
        elif decision["observed"]-grid > 1.5:
            decision_status = "decision_late"
        elif not decision["valid"]:
            decision_status = "decision_invalid"
        elif any(grid <= broken["observed"] <= decision["observed"]
                 and broken["poll_sequence"] <= decision["poll_sequence"]
                 for broken in capture["quality_breaks"]):
            decision_status = "decision_coverage_gap"
        entry_index = None if decision_status else first_source_after(books, cursor+1, decision["observed"]+1.0)
        entry = None if entry_index is None else books[entry_index]
        entry_status = decision_status
        if entry_status is None:
            if entry is None:
                entry_status = "entry_missing"
            elif entry["source"]-(decision["observed"]+1.0) > 1.5:
                entry_status = "entry_late"
            elif not entry["valid"]:
                entry_status = "entry_invalid"
            elif entry["segment"] != decision["segment"]:
                entry_status = "entry_coverage_gap"
        for horizon in METHOD["horizons_seconds"]:
            base = dict(grid_index=grid_index, scheduled_at_epoch=grid, horizon_seconds=horizon,
                        decision_poll=decision["poll_sequence"] if decision else None,
                        decision_observed_epoch=decision["observed"] if decision else None,
                        entry_poll=entry["poll_sequence"] if entry else None,
                        entry_source_epoch=entry["source"] if entry else None,
                        entry_observed_epoch=entry["observed"] if entry else None)
            exit_status = entry_status
            exit_book = None
            if exit_status is None:
                deadline = entry["observed"]+horizon+1.0
                exit_index = first_source_after(books, entry_index+1, deadline)
                exit_book = books[exit_index] if exit_index is not None else None
                if exit_book is None:
                    exit_status = "exit_missing"
                elif exit_book["source"]-deadline > 1.5:
                    exit_status = "exit_late"
                elif not exit_book["valid"]:
                    exit_status = "exit_invalid"
                elif exit_book["segment"] != decision["segment"]:
                    exit_status = "exit_coverage_gap"
                elif math.floor(entry["source"]/3600) != math.floor(exit_book["observed"]/3600):
                    exit_status = "funding_unknown"
            base.update(exit_poll=exit_book["poll_sequence"] if exit_book else None,
                        exit_source_epoch=exit_book["source"] if exit_book else None,
                        exit_observed_epoch=exit_book["observed"] if exit_book else None)
            for scenario in METHOD["scenarios"]:
                row = dict(base, scenario=scenario)
                direction = None
                if not decision_status:
                    direction = (1 if scenario == "always_long" else -1 if scenario == "always_short"
                                 else sign(decision["values"][scenario.removesuffix("_sign")]))
                row["direction"] = direction
                if decision_status:
                    row["status"] = decision_status
                elif direction == 0:
                    row["status"] = "zero_imbalance_no_signal"
                elif entry_status is None and D("100") / (entry["values"]["ask"] if direction == 1 else entry["values"]["bid"]) > (entry["values"]["ask_q"] if direction == 1 else entry["values"]["bid_q"]):
                    # Entry infeasibility is knowable before any exit data. It
                    # must not be disguised as a later missing endpoint.
                    row["status"] = "entry_best_level_capacity_insufficient"
                elif exit_status:
                    row["status"] = exit_status
                else:
                    row.update(quoted_return(entry, exit_book, direction))
                rows.append(row)
    return rows


def analyze(capture):
    rows = benchmark(capture)
    valid = [book for book in capture["books"] if book["valid"]]
    summary = []
    for scenario in METHOD["scenarios"]:
        for horizon in METHOD["horizons_seconds"]:
            selected = [row for row in rows if row["scenario"] == scenario and row["horizon_seconds"] == horizon]
            labeled = [row for row in selected if row["status"] == "labeled"]
            summary.append(dict(scenario=scenario, horizon_seconds=horizon,
                                scheduled=len(selected), statuses=dict(Counter(row["status"] for row in selected)),
                                net_quoted_return_bps=distribution(row["net_quoted_return_bps"] for row in labeled),
                                gross_quoted_return_bps=distribution(row["gross_quoted_return_bps"] for row in labeled),
                                positive_quoted_return_count=sum(row["net_quoted_return_bps"] > 0 for row in labeled)))
    return dict(method=METHOD, method_sha256=hashlib.sha256(canonical(METHOD)).hexdigest(),
                analyzer_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                capture={key: value for key, value in capture.items() if key not in ("books", "quality_breaks")},
                quality=dict(distinct_books=len(capture["books"]), valid_distinct_books=len(valid),
                             spread_bps=distribution((book["values"]["ask"]-book["values"]["bid"])/book["values"]["mid"]*10000 for book in valid),
                             source_to_mirror_ms=distribution((book["receipt"]-book["source"])*1000 for book in valid),
                             source_to_collector_ms=distribution((book["observed"]-book["source"])*1000 for book in valid),
                             minimum_best_level_notional=distribution(min(book["values"]["bid_depth"], book["values"]["ask_depth"]) for book in valid)),
                summary=summary, rows=rows,
                interpretation=("Exploratory dependent quote comparisons; no actual or passive fills, portfolio return, fitted threshold, independent sample count or validated profitable strategy. "
                                "Means condition on labeled windows only; missing, insufficient-depth, funding-unknown and unavailable-tail cases are not zero returns. "
                                "A decision uses the first distinct book within1.5s of its fixed grid, but any explicit invalid/error poll between grid and that book censors that decision. "
                                "Good duplicate polls are not new decision books. No unobserved publisher updates or fills are reconstructed."))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--allow-incomplete", action="store_true", help="explicitly analyze an immutable capture prefix without a footer")
    parser.add_argument("--output", required=True, type=Path, help="new JSON output path; existing files are never overwritten")
    args = parser.parse_args(argv)
    try:
        report = analyze(load_capture(args.capture, allow_incomplete=args.allow_incomplete))
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2, allow_nan=False)
            output.write("\n")
    except (ValueError, OSError) as error:
        # Do not echo arbitrary captured payloads or endpoints.
        print(f"analysis_failed: {type(error).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(dict(output=str(args.output.resolve()), input_sha256=report["capture"]["input_sha256"],
                          method_sha256=report["method_sha256"], capture_complete=report["capture"]["capture_complete"],
                          scheduled_case_count=len(report["rows"]))))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

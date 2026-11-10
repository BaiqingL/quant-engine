"""Fixed, offline 300-second momentum / 900-second quote-return experiment.

This is an exploratory panel of overlapping alternatives, not fills, a funded
portfolio, a new live strategy or a profitable-strategy validation. It consumes
only an immutable capture accepted by the existing book loader.
"""
from __future__ import annotations

import argparse
from collections import Counter
from decimal import Decimal, localcontext
import hashlib
import json
import math
from pathlib import Path
import sys

from research.hl_book.analyzer import (canonical, distribution, first_source_after,
                                      load_capture, quoted_return)

PROPOSAL_SHA256 = "9585420ae93680d26c2a78f992252cc0ef981b07fbaa4be5efdd6d33d921b5b2"
METHOD = {'version': 'proposed-hl-cost-momentum-panel-v1',
 'status': 'Unimplemented offline exploratory proposal; no orders, account, new feed, passive '
           'fill, portfolio or profitable-strategy claim.',
 'hypothesis': 'A positive prior 300-second mid-price return at least as large as contemporaneous '
               'modeled round-trip cost identifies better subsequent 900-second long quoted '
               'returns than broad same-clock long controls. This is a hypothesis, not a forecast '
               'theorem.',
 'direction': 'Long only, preserving the existing Solana primary hypothesis. No short strategy, '
              'threshold scan, alternative lookback or alternative holding horizon.',
 'sampling': {'calendar_grid_seconds': 60,
              'anchor': 'capture_started_at_epoch',
              'first_grid_offset_seconds': 300,
              'decision': 'First distinct source book observed at or after each fixed grid, at '
                          'most1.5s late. Any explicit failed/invalid poll between grid and '
                          'decision censors the decision; valid duplicates do not create '
                          'decisions. Every grid, including unknown and nonqualifying states, is '
                          'retained.'},
 'lookback': {'seconds': 300,
              'reference': 'Latest already-observed valid source snapshot with source_time <= '
                           'current_source_time-300 and target-reference_source_time <=1.5s. No '
                           'interpolation and no younger reference. Both endpoint books must have '
                           'been fresh within1.5s of their own collector observation.',
              'actual_span_seconds': [300, 301.5],
              'return_bps': '10000 * (current_mid / reference_mid - 1)',
              'gaps': 'Ordinary missing polls/source gaps inside the lookback do not erase a valid '
                      'endpoint return. Their presence and maximum gap are reported. Instrument '
                      'identity changes or source/collector clock regression make the lookback '
                      'unknown. No claim of an uninterrupted trend or unobserved threshold '
                      'crossing.'},
 'cost_gate': {'notional_quote_currency': 100,
               'taker_fee_fraction_per_fill': 0.00045,
               'quantity': '100/current_ask; normalized hypothetical quantity, not a verified '
                           'rounded executable lot',
               'flat_cost_bps': '10000 * (1 - current_bid/current_ask + 0.00045 * (1 + '
                                'current_bid/current_ask))',
               'depth': 'Current best ask and best bid must both cover this quantity; otherwise '
                        'modeled cost/signal is unknown. No price walking or inferred fill.',
               'qualifies': 'observed_return_bps >= flat_cost_bps',
               'rationale': 'Unit threshold and300s lookback transfer the already-declared '
                            'hypothesis; past movement exceeding costs is not evidence that future '
                            'conditional expected return does.'},
 'entry': {'assumed_outbound_delay_seconds': 1,
           'deadline': 'decision_collector_time+1s',
           'expiry_seconds_after_decision': 5,
           'selection': 'First source snapshot at/after deadline, source no more than1.5s later, '
                        'received by5s expiry; never skip an invalid or insufficient-depth first '
                        'candidate for a later favorable book. Any error/clock/coverage break '
                        'after decision and before this candidate cancels entry.',
           'revalidation': 'Candidate requires known300s return still >= then-current flat cost at '
                           'this first candidate. False or unknown cancels. Broad long controls '
                           'require identical quote, depth, timing and coverage gates but no '
                           'momentum gate.',
           'price': 'Best ask;100 quote-currency units before fee; normalized size; no '
                    'acknowledgment or fill inferred.'},
 'exit': {'hold_seconds': 900,
          'intent': 'entry_collector_time+900s',
          'assumed_outbound_delay_seconds': 1,
          'selection': 'First source snapshot at/after exit_intent+1s, no more than1.5s late, '
                       'received fresh within1.5s. Invalid/missing/insufficient best bid leaves '
                       'canonical900s outcome unresolved; do not skip it for a favorable later '
                       'exit.',
          'price': 'Best bid for the original normalized quantity; fee on exit notional.',
          'holding_path': 'No stop loss, profit target, trailing stop or intraperiod liquidation '
                          'is inferred. Ordinary missing observations wholly inside the fixed '
                          'holding interval do not prevent an endpoint-only quoted-return label, '
                          'but gaps remain reported and prohibit claims about drawdown, stop fills '
                          'or uninterrupted tradability.',
          'unresolved': 'Missing exits are not zero returns or closed positions. Any later '
                        'execution/portfolio experiment must retain exposure and committed capital '
                        'until a documented exit; this panel itself does not recycle hypothetical '
                        'cash or sum overlapping cases into a portfolio.'},
 'funding': {'cross_hour': 'Any interval from entry source time through exit collector time '
                           'crossing a UTC hour is funding_unknown; price change and trading fees '
                           'may be displayed separately but total net PnL is unknown.',
             'requirement': 'Actual realized funding rate and oracle price are needed for a '
                            'complete result; no prorating by minutes and no assumption of zero.',
             'no_new_fetch': 'The proposal uses only existing capture; no funding endpoint or '
                             'subscription launched.'},
 'controls': {'all_clock_long': 'At every identical calendar grid evaluate the broad long '
                                'alternative with the same first-book clocks,1s entry/exit '
                                'delays,900s hold,fees,quantity/depth,funding and missing-data '
                                'rules. It enters regardless of momentum; its outcome is not an '
                                'optimistic instantaneous control.',
              'cash': 'Zero exposure reference only; never assign zero to missing trading '
                      'outcomes.',
              'comparison': 'Retain qualifying, nonqualifying and unknown cohorts, plus entry '
                            'revalidation cancellations. Compare on explicit common eligibility '
                            'sets and report denominators. A qualifying trade and its same-clock '
                            'always-long control have identical prices; this identity is a '
                            'correctness check, not incremental alpha. Association must be '
                            'assessed across chronological cohorts, with dependence and market '
                            'drift acknowledged.',
              'no_portfolio': 'Overlapping60s starts are alternative labeled observations, not '
                              'simultaneous trades or an independently funded portfolio.'},
 'inference': {'primary_outcome': '900s long quoted return after actual-notional fees, only where '
                                  'funding is known not crossed; all missing counts remain '
                                  'explicit.',
               'no_optimization': 'No threshold/horizon/long-short/stop/fee selection after seeing '
                                  'outcomes. Changes require a new version and fresh future data.',
               'sample_limits': 'The existing13-minute prefix cannot contain a300s warmup plus900s '
                                'held outcome. Even one hour contains at '
                                'most3nonoverlapping15-minute holds after5-minute warmup, before '
                                'execution/funding/gap exclusions. Thousands of snapshots do not '
                                'supply thousands of independent outcomes.',
               'validation': 'No power target, required duration or confidence interval is '
                             'inferred from13minutes. A later genuine evaluation needs separate '
                             'chronological sessions, enough independent market regimes, and '
                             'uncertainty estimates accounting for overlapping horizons and '
                             'session-level dependence.'},
 'permitted_initial_feasibility_analysis': {'input': 'Only immutable prefix '
                                                     'defi-hl-book-prefix-20261110T110028Z.jsonl, '
                                                     'SHAec3a76265439c23a69feb8162cd67630b43dc6995b17a8cdfa33877fa3945a46',
                                            'statistics': ['Fixed-grid endpoint-history '
                                                           'availability versus continuous-path '
                                                           'availability',
                                                           'Unconditional dispersion of300s '
                                                           'endpoint returns, not '
                                                           'thresholds/profit scans',
                                                           'Contemporaneous best-price flat-cost '
                                                           'distribution and depth availability',
                                                           'Maximum observed source gaps and '
                                                           'full900s outcome maturity count'],
                                            'prohibited': ['No qualifying-count/profit '
                                                           'maximization',
                                                           'No900s outcome analysis until full '
                                                           'horizon exists',
                                                           'No tuning to observed return sign or '
                                                           'volatile subperiod',
                                                           'No new production code, collector, '
                                                           'subscription, account or live '
                                                           'activation']}}

FAULT_REASONS = {
    "collector_clock_regressed", "collector_wall_clock_regressed", "source_clock_regressed",
    "source_time_regressed", "receipt_clock_regressed", "mirror_receipt_regressed",
    "noncausal_source_or_receipt_clock", "publisher_clock_ahead_of_mirror_receipt",
    "mirror_receipt_ahead_of_collector_clock", "invalid_book_identity",
    "invalid_book_source_identity", "invalid_source_payload", "same_source_time_changed_book",
}


def between_breaks(capture, left_poll, right_poll):
    return [item for item in capture["quality_breaks"] if left_poll < item["poll_sequence"] <= right_poll]


def faults_between(capture, left_poll, right_poll):
    return [item for item in between_breaks(capture, left_poll, right_poll)
            if FAULT_REASONS.intersection(item.get("reasons", []))]


def observed_gaps(capture, left_poll, right_poll, observed_until):
    """Describe captured book intervals; never infer publisher completeness."""
    books = [book for book in capture["books"] if left_poll <= book["poll_sequence"] <= right_poll]
    source_gaps = [right["source"]-left["source"] for left, right in zip(books, books[1:])]
    receipt_gaps = [right["observed"]-left["observed"] for left, right in zip(books, books[1:])]
    clock_fault = bool(faults_between(capture, left_poll, right_poll))
    return dict(distinct_books_observed=len(books), intervals_observed=max(0, len(books)-1),
                maximum_observed_source_gap_seconds=max(source_gaps, default=None) if not clock_fault else None,
                maximum_distinct_book_collector_gap_seconds=max(receipt_gaps, default=None) if not clock_fault else None,
                last_distinct_book_observed_epoch=books[-1]["observed"] if books else None,
                observed_until_epoch=observed_until,
                trailing_no_new_book_seconds=max(0.0, observed_until-books[-1]["observed"]) if books else None,
                clock_or_identity_fault=clock_fault,
                all_publisher_updates_observed=None,
                interpretation="Gaps between captured distinct books, not counts of dropped publisher events. Collector gaps here are between books, not between every polling attempt.")


def flat_cost(book):
    if not book["valid"]:
        return None
    values = book["values"]
    with localcontext() as context:
        context.prec = 40
        quantity = Decimal("100")/values["ask"]
        if quantity > values["ask_q"] or quantity > values["bid_q"]:
            return None
        ratio = values["bid"]/values["ask"]
        return (1-ratio+Decimal("0.00045")*(1+ratio))*10000


def features(capture, index):
    """Endpoint return needs valid endpoints, not an invented continuous path."""
    current = capture["books"][index]
    cost = flat_cost(current)
    result = dict(qualifies=None, return_bps=None,
                  flat_cost_bps=float(cost) if cost is not None else None,
                  reference_poll=None, actual_span_seconds=None,
                  intervening_quality_breaks=None, status="unknown")
    if not current["valid"]:
        result["status"] = "current_book_invalid"
        return result
    if cost is None:
        result["status"] = "current_cost_or_capacity_unknown"
        return result
    target = current["source"]-300.0
    reference = next((book for book in reversed(capture["books"][:index])
                      if book["valid"] and book["source"] <= target
                      and book["observed"] <= current["observed"]), None)
    if reference is None or target-reference["source"] > 1.5:
        result["status"] = "lookback_reference_unknown"
        return result
    result.update(reference_poll=reference["poll_sequence"],
                  actual_span_seconds=current["source"]-reference["source"],
                  intervening_quality_breaks=len(between_breaks(capture, reference["poll_sequence"], current["poll_sequence"])),
                  observed_gaps=observed_gaps(capture, reference["poll_sequence"], current["poll_sequence"], current["observed"]))
    if faults_between(capture, reference["poll_sequence"], current["poll_sequence"]):
        result["status"] = "lookback_clock_identity_or_payload_fault"
        return result
    with localcontext() as context:
        context.prec = 40
        prior_return = (current["values"]["mid"]/reference["values"]["mid"]-1)*10000
        result.update(status="known", return_bps=float(prior_return), qualifies=prior_return >= cost)
    return result


def first_decision(capture, grid):
    index = next((index for index, book in enumerate(capture["books"]) if book["observed"] >= grid), None)
    if index is None:
        return None, "decision_missing"
    book = capture["books"][index]
    if book["observed"]-grid > 1.5:
        return index, "decision_late"
    if not book["valid"]:
        return index, "decision_invalid"
    if any(grid <= item["observed"] <= book["observed"] and item["poll_sequence"] <= book["poll_sequence"]
           for item in capture["quality_breaks"]):
        return index, "decision_coverage_gap"
    if flat_cost(book) is None:
        return index, "decision_cost_or_capacity_unknown"
    return index, None


def entry_candidate(capture, decision_index):
    books = capture["books"]
    decision = books[decision_index]
    deadline, expiry = decision["observed"]+1.0, decision["observed"]+5.0
    index = first_source_after(books, decision_index+1, deadline)
    book = books[index] if index is not None else None
    observed = book["observed"] if book else capture["observed_until_epoch"]
    # Errors before the candidate/expiry are cancellation events, even if no
    # subsequent book arrives. Never wait through a failure for a better price.
    breaks = [item for item in capture["quality_breaks"] if item["poll_sequence"] > decision["poll_sequence"]
              and item["observed"] <= min(observed, expiry)
              and (book is None or item["poll_sequence"] <= book["poll_sequence"])]
    if breaks:
        return index, "entry_cancelled_coverage_or_invalid_frame"
    if book is None:
        return None, "entry_expired" if capture["observed_until_epoch"] >= expiry else "entry_pending_at_capture_end"
    if observed > expiry:
        return index, "entry_expired"
    if book["source"]-deadline > 1.5:
        return index, "entry_late"
    if not book["valid"]:
        return index, "entry_invalid"
    if flat_cost(book) is None:
        return index, "entry_capacity_unknown"
    return index, None


def endpoint_outcome(capture, entry_index):
    books = capture["books"]
    entry = books[entry_index]
    intent, deadline = entry["observed"]+900.0, entry["observed"]+901.0
    index = first_source_after(books, entry_index+1, deadline)
    book = books[index] if index is not None else None
    last_poll = book["poll_sequence"] if book else (capture["counts"].get("book_observation", 0)
                + capture["counts"].get("duplicate_book", 0)+capture["counts"].get("source_missing", 0)
                + capture["counts"].get("invalid_source_payload", 0)+capture["counts"].get("source_read_error", 0)-1)
    all_breaks = between_breaks(capture, entry["poll_sequence"], last_poll)
    with localcontext() as context:
        context.prec = 40
        quantity = Decimal("100")/entry["values"]["ask"]
    result = dict(entered_quote_benchmark=True, entry_poll=entry["poll_sequence"],
                  entry_source_epoch=entry["source"], entry_observed_epoch=entry["observed"],
                  entry_price=str(entry["values"]["ask"]), hypothetical_unrounded_quantity=str(quantity),
                  entry_notional_quote_currency="100", entry_fee_quote_currency="0.045",
                  exit_intent_epoch=intent, exit_deadline_epoch=deadline,
                  exit_poll=book["poll_sequence"] if book else None,
                  exit_source_epoch=book["source"] if book else None,
                  exit_observed_epoch=book["observed"] if book else None,
                  intervening_quality_breaks=len(all_breaks),
                  observed_gaps=observed_gaps(capture, entry["poll_sequence"], last_poll,
                                              book["observed"] if book else capture["observed_until_epoch"]),
                  exit_deadline_reached_in_capture=capture["observed_until_epoch"] >= deadline,
                  unresolved_exposure=True, status="exit_unresolved_missing")
    # Ordinary gaps wholly inside a fixed hold do not fabricate stop events or
    # erase its endpoints. Clock/identity/opaque-payload faults prevent a claim
    # that the endpoints describe one coherent instrument and time interval.
    if faults_between(capture, entry["poll_sequence"], last_poll):
        result["status"] = "exit_unresolved_clock_identity_or_payload_fault"
        return result
    if any(item["observed"] >= intent for item in all_breaks):
        result["status"] = "exit_unresolved_coverage_or_invalid_frame"
        return result
    if book is None:
        return result
    if book["source"]-deadline > 1.5:
        result["status"] = "exit_unresolved_late"
        return result
    if not book["valid"]:
        result["status"] = "exit_unresolved_invalid"
        return result
    quoted = quoted_return(entry, book, 1)
    if quoted["status"] != "labeled":
        result["status"] = "exit_unresolved_capacity"
        return result
    result.update(quoted)
    result["unresolved_exposure"] = False
    if math.floor(entry["source"]/3600) != math.floor(book["observed"]/3600):
        # Exit quote exists, but total return is unknown without actual funding.
        result["status"] = "funding_unknown"
        result.pop("net_quoted_return_bps", None)
        result.pop("net_quoted_change_per_100", None)
        result["total_net_quoted_return_bps"] = None
    return result


def evaluate(capture):
    rows = []
    start, until = capture["header"]["capture_started_at_epoch"], capture["observed_until_epoch"]
    if not math.isfinite(until) or not start <= until <= start+3605:
        raise ValueError("invalid_capture_clock_range")
    for offset in range(300, min(3600, math.floor(until-start))+1, 60):
        grid = start+offset
        index, decision_error = first_decision(capture, grid)
        decision = capture["books"][index] if index is not None else None
        signal = features(capture, index) if index is not None and decision_error is None else dict(qualifies=None, status=decision_error)
        row = dict(grid_index=offset//60, scheduled_at_epoch=grid,
                   decision_poll=decision["poll_sequence"] if decision else None,
                   decision_observed_epoch=decision["observed"] if decision else None,
                   decision_features=signal,
                   cash_control=dict(exposure=0, quoted_return_bps=0, interpretation="No trade; not an imputation for missing trading outcomes."))
        if decision_error:
            row["candidate"] = dict(status=decision_error, entered_quote_benchmark=False)
            row["broad_long_control"] = dict(status=decision_error, entered_quote_benchmark=False)
            rows.append(row)
            continue
        entry_index, entry_error = entry_candidate(capture, index)
        row["first_entry_candidate_poll"] = capture["books"][entry_index]["poll_sequence"] if entry_index is not None else None
        if entry_error:
            row["broad_long_control"] = dict(status=entry_error, entered_quote_benchmark=False)
        else:
            row["broad_long_control"] = endpoint_outcome(capture, entry_index)
        if signal["qualifies"] is not True:
            row["candidate"] = dict(status="signal_nonqualifying" if signal["qualifies"] is False else "signal_unknown",
                                    entered_quote_benchmark=False)
        elif entry_error:
            row["candidate"] = dict(status=entry_error, entered_quote_benchmark=False)
        else:
            revalidation = features(capture, entry_index)
            row["entry_revalidation_features"] = revalidation
            if revalidation["qualifies"] is not True:
                row["candidate"] = dict(status="entry_cancelled_signal_false" if revalidation["qualifies"] is False else "entry_cancelled_signal_unknown",
                                        entered_quote_benchmark=False)
            else:
                # Identity with the same-clock long control is intentional:
                # selection, not a fictional execution advantage, is tested.
                row["candidate"] = dict(row["broad_long_control"])
        rows.append(row)
    return rows


def outcome_summary(outcomes):
    labeled = [row for row in outcomes if row["status"] == "labeled"]
    return dict(cases=len(outcomes), statuses=dict(Counter(row["status"] for row in outcomes)),
                entered_quote_benchmarks=sum(row["entered_quote_benchmark"] for row in outcomes),
                unresolved_exposure_count=sum(row.get("unresolved_exposure", False) for row in outcomes),
                net_quoted_return_bps=distribution(row["net_quoted_return_bps"] for row in labeled),
                positive_labeled_count=sum(row["net_quoted_return_bps"] > 0 for row in labeled))


def paired_summary(rows):
    entered_pairs = [row for row in rows if row["candidate"]["entered_quote_benchmark"]
                     and row["broad_long_control"]["entered_quote_benchmark"]]
    common_labeled = [row for row in entered_pairs if row["candidate"]["status"] == "labeled"
                      and row["broad_long_control"]["status"] == "labeled"]
    identity_keys = ("status", "entry_poll", "entry_source_epoch", "entry_observed_epoch", "entry_price",
                     "hypothetical_unrounded_quantity", "entry_fee_quote_currency", "exit_poll", "exit_source_epoch",
                     "exit_observed_epoch", "exit_price", "gross_quoted_return_bps", "fee_bps_of_entry_notional",
                     "net_quoted_return_bps", "unresolved_exposure")
    if any(any(row["candidate"].get(key) != row["broad_long_control"].get(key) for key in identity_keys)
           for row in entered_pairs):
        raise ValueError("same_clock_candidate_control_identity_mismatch")
    return dict(candidate_entered_grid_indices=[row["grid_index"] for row in rows if row["candidate"]["entered_quote_benchmark"]],
                control_entered_grid_indices=[row["grid_index"] for row in rows if row["broad_long_control"]["entered_quote_benchmark"]],
                both_entered_count=len(entered_pairs), identity_checked_pairs=len(entered_pairs), identity_mismatch_count=0,
                common_labeled_count=len(common_labeled), common_labeled_grid_indices=[row["grid_index"] for row in common_labeled],
                control_only_entered_count=sum(row["broad_long_control"]["entered_quote_benchmark"] and not row["candidate"]["entered_quote_benchmark"] for row in rows),
                control_only_labeled_count=sum(row["broad_long_control"]["status"] == "labeled" and not row["candidate"]["entered_quote_benchmark"] for row in rows),
                candidate_only_entered_count=sum(row["candidate"]["entered_quote_benchmark"] and not row["broad_long_control"]["entered_quote_benchmark"] for row in rows),
                paired_net_quoted_return_difference_bps=distribution(row["candidate"]["net_quoted_return_bps"]-row["broad_long_control"]["net_quoted_return_bps"] for row in common_labeled),
                interpretation="Explicit common eligibility sets. Same-clock entered alternatives must have identical quotes and returns; zero paired difference is a model identity, not alpha. Control-only outcomes and candidate cancellations are not imputed as zero trading returns.")


def analyze(capture):
    rows = evaluate(capture)
    cohorts = {}
    for label, value in (("qualifying", True), ("nonqualifying", False), ("unknown", None)):
        selected = [row for row in rows if row["decision_features"]["qualifies"] is value]
        cohorts[label] = dict(scheduled=len(selected),
                             candidate=outcome_summary([row["candidate"] for row in selected]),
                             broad_long_control=outcome_summary([row["broad_long_control"] for row in selected]))
    return dict(method=METHOD, method_sha256=hashlib.sha256(canonical(METHOD)).hexdigest(),
                implementation_status="implemented_offline_only", proposal_record_retained_verbatim=True,
                proposal_sha256=PROPOSAL_SHA256,
                implementation_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
                loader_sha256=hashlib.sha256(Path(__file__).with_name("analyzer.py").read_bytes()).hexdigest(),
                capture={key: value for key, value in capture.items() if key not in ("books", "quality_breaks")},
                scheduled_grids=len(rows),
                candidate=outcome_summary([row["candidate"] for row in rows]),
                broad_long_control=outcome_summary([row["broad_long_control"] for row in rows]),
                paired_common_eligibility=paired_summary(rows),
                decision_cohorts=cohorts, rows=rows,
                implementation_clarifications=[
                    "Opaque invalid_source_payload errors are conservatively treated as possible clock/identity faults during lookback and holding periods; ordinary source_missing/read gaps may preserve endpoint returns.",
                    "Any explicit failed/invalid poll from a scheduled grid through its selected distinct book censors that decision; valid duplicate polls are not new decision books.",
                    "No source quote or later favorable frame replaces an invalid first entry/exit candidate.",
                    "Exit coverage rejects explicit error/invalid observations from exit intent onward. Ordinary earlier holding gaps allow endpoint-only comparisons, not continuous tradability.",
                ],
                interpretation=("Separate exploratory long-only300s/900s trial. Every fixed grid, unknown cohort, cancelled entry and unresolved exit is retained. "
                    "Means condition on labeled outcomes; missing coverage/depth/funding is never zero PnL. Same-clock qualifying entries and their broad long controls have identical quotes, so equality is a correctness check, not incremental alpha. "
                    "These overlapping alternatives are not fills or a portfolio, and no return sum or independent sample count is reported. Ordinary intrahold gaps permit only endpoint comparisons, never drawdown/stop/liquidation claims. "
                    "No power, validation duration or profitability conclusion follows from one captured hour."))


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("capture", type=Path)
    parser.add_argument("--allow-incomplete", action="store_true")
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        report = analyze(load_capture(args.capture, allow_incomplete=args.allow_incomplete))
        if report["method_sha256"] != PROPOSAL_SHA256:
            raise ValueError("proposal_method_changed")
        with args.output.open("x", encoding="utf-8") as output:
            json.dump(report, output, indent=2, allow_nan=False)
            output.write("\n")
    except (ValueError, OSError) as error:
        print(f"momentum_analysis_failed: {type(error).__name__}", file=sys.stderr)
        return 2
    print(json.dumps(dict(output=str(args.output.resolve()), input_sha256=report["capture"]["input_sha256"],
                          method_sha256=report["method_sha256"], scheduled_grids=report["scheduled_grids"])))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

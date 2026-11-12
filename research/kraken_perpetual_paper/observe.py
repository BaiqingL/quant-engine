"""Record a prospective fixed-unit carry cohort using public observations.

Every report rebuilds from the immutable entry and retained source captures.
Liquidation quotes are valuation observations. The cohort stays open until a
separate prospective exit policy is recorded and implemented.
"""
from __future__ import annotations

import argparse
from dataclasses import asdict, dataclass, is_dataclass
from decimal import Decimal, localcontext
import fcntl
from fractions import Fraction
import hashlib
import json
import os
from pathlib import Path
import uuid

from research.kraken_paper.lifecycle import system_clock
from research.kraken_perpetual_paper import capture, carry, paired_capture, source


DAY = 24 * source.HOUR
CORE_SOURCES = ('spot_time', 'spot_metadata', 'spot_book', 'perpetual_book', 'perpetual_ticker')


def encode(value):
    if isinstance(value, Fraction):
        with localcontext() as context:
            context.prec = 80
            return str(Decimal(value.numerator) / Decimal(value.denominator))
    if is_dataclass(value):
        return encode(asdict(value))
    if isinstance(value, dict):
        return {str(key): encode(item) for key, item in value.items()}
    if isinstance(value, (tuple, list)):
        return [encode(item) for item in value]
    return value


def pin(path):
    body = path.read_bytes()
    return {'path': str(path), 'bytes': len(body), 'sha256': hashlib.sha256(body).hexdigest()}


def publish(path, value):
    descriptor = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    temporary = '.' + path.name + '.pending-' + uuid.uuid4().hex
    try:
        result = capture._write(descriptor, temporary, capture._encode(encode(value)))
        os.link(temporary, path.name, src_dir_fd=descriptor, dst_dir_fd=descriptor,
                follow_symlinks=False)
        os.unlink(temporary, dir_fd=descriptor)
        os.fsync(descriptor)
    finally:
        os.close(descriptor)
    return {**result, 'path': path.name}


def read_capture(path):
    """Verify retained bytes and reproduce every successful source parser."""
    manifest = json.loads(path.read_text())
    window = manifest.get('mark_window') or {}
    receipts = {}
    for kind, record in manifest['sources'].items():
        for field in ('body', 'receipt'):
            reference = record[field]
            name = reference['path']
            if Path(name).name != name:
                raise ValueError('Capture reference escapes its directory')
            actual = pin(path.parent / name)
            if (actual['bytes'], actual['sha256']) != (reference['bytes'], reference['sha256']):
                raise ValueError('Capture evidence hash mismatch')
        receipt = json.loads((path.parent / record['receipt']['path']).read_text())
        receipts[kind] = receipt
        if record['parsed'] is not None:
            parsed, qualification = paired_capture._parse(
                kind, (path.parent / record['body']['path']).read_bytes(), receipt,
                window.get('from_epoch'), window.get('to_epoch_inclusive'))
            if parsed != record['parsed'] or qualification != record['qualification']:
                raise ValueError('Capture interpretation differs from retained evidence')
    try:
        pair, pair_error = paired_capture._pair_clock(receipts), None
    except (ValueError, TypeError, KeyError, OverflowError) as error:
        pair, pair_error = None, str(error)
    if pair != manifest['pair_clock'] or pair_error != manifest.get('pair_clock_error'):
        raise ValueError('Paired clock evidence mismatch')
    return manifest


def eligibility(manifest, policy):
    reasons = []
    for kind in CORE_SOURCES:
        record = manifest['sources'][kind]
        if record['qualification'] is None or not record['qualification']['server_clock_qualified']:
            reasons.append(kind + '_unqualified')
    if reasons:
        return reasons
    pair = manifest['pair_clock']
    if not pair['request_order_qualified'] or pair['book_request_span_ns'] > policy['max_book_age_ns']:
        reasons.append('paired_request_span')
    completed = manifest['completed']['wall_ns']
    for kind in ('spot_book', 'perpetual_book'):
        age = completed - pair['book_request_wall_intervals_ns'][kind][1]
        if not 0 <= age <= policy['max_book_age_ns']:
            reasons.append(kind + '_age')
    ticker_record = manifest['sources']['perpetual_ticker']
    ticker = ticker_record['parsed']
    if ticker['suspended'] or ticker['post_only']:
        reasons.append('perpetual_trading_status')
    effective = ticker_record['qualification']['current_funding_period_start_ns']
    if effective != completed // source.HOUR * source.HOUR:
        reasons.append('entry_funding_hour_ambiguous')
    rules = manifest['sources']['spot_metadata']['parsed']['rules']
    if (Fraction(rules['qty_min']) > carry.SPOT_MIN_QUANTITY
            or Fraction(rules['cost_min']) > carry.SPOT_MIN_NOTIONAL
            or carry.LOT % Fraction(rules['qty_increment'])):
        reasons.append('spot_rules_exceed_declared_model')
    return reasons


def sizeable_entry(manifest, policy):
    sources = manifest['sources']
    books = [carry.Book.from_parsed(sources[kind]['parsed'])
             for kind in ('spot_book', 'perpetual_book')]
    mark = Fraction(sources['perpetual_ticker']['parsed']['mark_price'])
    for value in policy['adverse_fractions'].values():
        ledger, _ = carry.open_carry(
            carry.CarryLedger(Fraction(5000), Fraction(5000)), *books,
            mark, manifest['completed']['wall_ns'], adverse=Fraction(value),
            spot_fee=Fraction(policy['spot_fee_fraction']),
            perpetual_fee=Fraction(policy['perpetual_fee_fraction']))
        if ledger.position is None:
            return False
    return True


def merge_observations(captures):
    """Keep every completed candle version; conflicting funding stays unknown."""
    rate_values, mark_values = {}, {}
    for _, manifest in captures:
        for kind, record in manifest['sources'].items():
            if record['qualification'] is None or not record['qualification']['server_clock_qualified']:
                continue
            parsed = record['parsed']
            if kind == 'perpetual_funding':
                for row in parsed['rows']:
                    rate_values.setdefault(row['period_start_ns'], set()).add(
                        Fraction(row['absolute_rate_usd_per_btc_hour']))
            if kind == 'perpetual_ticker':
                at = record['qualification']['current_funding_period_start_ns']
                if at is not None:
                    rate_values.setdefault(at, set()).add(
                        Fraction(parsed['current_funding']['absolute_rate_usd_per_btc_hour']))
            if kind == 'perpetual_mark':
                for row in parsed['candles']:
                    at = row['time'] * 1_000_000
                    if at + source.HOUR <= record['qualification']['server_time_ns']:
                        values = tuple(Fraction(row[key]) for key in ('open', 'high', 'low', 'close'))
                        mark_values.setdefault(at, set()).add(values)
    rates = {at: next(iter(values)) for at, values in rate_values.items() if len(values) == 1}
    marks = {}
    for at, values in mark_values.items():
        variants = tuple(dict(zip(('open', 'high', 'low', 'close'), value))
                         for value in sorted(values))
        marks[at] = variants[0] if len(variants) == 1 else {'variants': variants}
    conflicts = {
        'funding': {at: sorted(values) for at, values in rate_values.items() if len(values) > 1},
        'marks': {at: sorted(values) for at, values in mark_values.items() if len(values) > 1},
    }
    return rates, marks, conflicts


@dataclass(frozen=True)
class RevisedMarginEnvelope:
    minimum_headroom_lower: Fraction
    minimum_headroom_upper: Fraction
    opening_headroom_lower: Fraction
    opening_headroom_upper: Fraction
    closing_headroom_lower: Fraction
    closing_headroom_upper: Fraction
    variant_count: int
    status: str


def mark_envelope(ledger, bar, funding_change, maintenance_fraction, *, full_hour):
    """Union candidate bounds, conditional on one retained version being valid.

    A revised maximum HIGH supports a lower bound. It cannot establish a breach
    unless every retained candidate establishes that breach independently.
    """
    variants = bar.get('variants', (bar,))
    if not variants:
        raise ValueError('Mark has no retained versions')
    candidates = [carry.margin_envelope(
        ledger, value['open'] if full_hour else ledger.position.entry_perpetual_mark,
        value['high'], value['close'], funding_change, maintenance_fraction,
        high_attained_while_held=full_hour) for value in variants]
    if len(candidates) == 1:
        return candidates[0]
    lower = min(value.minimum_headroom_lower for value in candidates)
    upper = max(value.minimum_headroom_upper for value in candidates)
    if lower > 0:
        status = 'clear_under_mark_and_funding_assumptions'
    elif upper < 0:
        status = 'maintenance_breached_under_mark_and_funding_assumptions'
    elif upper == 0:
        status = 'maintenance_threshold_reached_or_crossed'
    else:
        status = 'unknown_intrahour_funding_high_timing_or_mark_revision'
    return RevisedMarginEnvelope(
        lower, upper, min(value.opening_headroom for value in candidates),
        max(value.opening_headroom for value in candidates),
        min(value.closing_headroom for value in candidates),
        max(value.closing_headroom for value in candidates), len(candidates), status)


def mark_endpoint_bounds(ledger, bar, funding_change, maintenance_fraction, *, full_hour):
    """Retain endpoint evidence even when a HIGH disagrees with the entry mark.

    Endpoints can prove a threshold violation. They cannot prove clearance of
    the interval between observations when the full candle is inconsistent.
    """
    variants = bar.get('variants', (bar,))
    opening = [carry.margin_headroom(
        ledger, value['open'] if full_hour else ledger.position.entry_perpetual_mark,
        maintenance_fraction) for value in variants]
    closing = [carry.margin_headroom(ledger, value['close'], maintenance_fraction) + funding_change
               for value in variants]
    return {'opening_headroom_lower': min(opening), 'opening_headroom_upper': max(opening),
            'closing_headroom_lower': min(closing), 'closing_headroom_upper': max(closing),
            'minimum_endpoint_headroom_upper': max(min(first, last)
                                                  for first, last in zip(opening, closing))}


def funding_diagnostic(rates, at_ns, policy):
    end = at_ns // DAY * DAY
    start = end - 30 * DAY
    hours = range(start, end, source.HOUR)
    missing = [at for at in hours if at not in rates]
    known = sum((rates[at] for at in hours if at in rates), Fraction(0))
    caps = policy['historical_missing_rate_caps']
    bounded = all(str(at) in caps for at in missing)
    allowance = sum((Fraction(caps[str(at)]) for at in missing), Fraction(0)) if bounded else None
    return {'start_ns': start, 'end_exclusive_ns': end, 'hours': 720,
            'known_hours': 720 - len(missing), 'missing_hours': missing,
            'known_rate_sum_usd_per_btc': known,
            'zero_missing_mean_usd_per_btc_hour': known / 720,
            'conditional_mean_lower': (known - allowance) / 720 if bounded else None,
            'conditional_mean_upper': (known + allowance) / 720 if bounded else None,
            'interpretation': 'Trailing observations provide conditional forecasts. Future funding and basis can change. Historical cap and index-envelope assumptions qualify the interval.'}


def evaluate(entry_manifest, current, rates, marks, policy, *, sampled_marks=()):
    entry_at, at = entry_manifest['completed']['wall_ns'], current['completed']['wall_ns']
    if at < entry_at:
        raise ValueError('Observation precedes the fixed entry')
    entry_sources, latest_sources = entry_manifest['sources'], current['sources']
    entry_books = [carry.Book.from_parsed(entry_sources[kind]['parsed'])
                   for kind in ('spot_book', 'perpetual_book')]
    exit_books = [carry.Book.from_parsed(latest_sources[kind]['parsed'])
                  for kind in ('spot_book', 'perpetual_book')]
    entry_mark = Fraction(entry_sources['perpetual_ticker']['parsed']['mark_price'])
    current_mark = Fraction(latest_sources['perpetual_ticker']['parsed']['mark_price'])
    diagnostic = funding_diagnostic(rates, at, policy)
    fees = {'spot_fee': Fraction(policy['spot_fee_fraction']),
            'perpetual_fee': Fraction(policy['perpetual_fee_fraction'])}
    samples = sorted((sample for sample in sampled_marks if entry_at <= sample['at_ns'] <= at),
                     key=lambda sample: sample['at_ns'])
    models = {}
    for name, fraction in policy['adverse_fractions'].items():
        adverse = Fraction(fraction)
        ledger, entry_fills = carry.open_carry(
            carry.CarryLedger(Fraction(5000), Fraction(5000)), *entry_books,
            entry_mark, entry_at, adverse=adverse, **fees)
        if ledger.position is None:
            models[name] = {'status': 'flat_below_minimum', 'net_liquidation_wealth_usd': Fraction(10000)}
            continue
        initial_cost, initial_cost_error = None, None
        try:
            initial_exit, _ = carry.close_carry(ledger, *entry_books, entry_at, adverse=adverse, **fees)
            initial_cost = Fraction(10000) - carry.equity(initial_exit)
        except ValueError as error:
            initial_cost_error = str(error)
        quantity = ledger.position.quantity
        risk, funding, missing_marks, sample_risk = [], [], [], []
        sample_index = 0
        cursor = entry_at
        while cursor < at:
            hour = cursor // source.HOUR * source.HOUR
            endpoint = min(at, hour + source.HOUR)
            if hour not in rates:
                break
            period = carry.FundingPeriod(hour, rates[hour])
            while sample_index < len(samples) and samples[sample_index]['at_ns'] <= endpoint:
                sample = samples[sample_index]
                sample_index += 1
                sampled_ledger, _ = carry.accrue_short(ledger, period, sample['at_ns'])
                sample_risk.append({**sample, 'headroom_usd': {
                    value: carry.margin_headroom(sampled_ledger, sample['mark'], Fraction(value))
                    for value in policy['maintenance_fractions']}})
            updated, change = carry.accrue_short(ledger, period, endpoint)
            funding.append({'start_ns': cursor, 'end_ns': endpoint, 'rate': rates[hour], 'cashflow_usd': change})
            if endpoint == hour + source.HOUR:
                bar = marks.get(hour)
                if bar is None:
                    missing_marks.append(hour)
                else:
                    try:
                        envelopes = {value: mark_envelope(
                            ledger, bar, change, Fraction(value), full_hour=cursor == hour)
                            for value in policy['maintenance_fractions']}
                        risk.append({'hour_ns': hour, 'envelopes': envelopes,
                                     'mark_variants': bar.get('variants', (bar,))})
                    except ValueError as error:
                        risk.append({'hour_ns': hour, 'error': str(error),
                                     'mark_variants': bar.get('variants', (bar,)),
                                     'endpoint_bounds': {value: mark_endpoint_bounds(
                                         ledger, bar, change, Fraction(value), full_hour=cursor == hour)
                                         for value in policy['maintenance_fractions']}})
            ledger, cursor = updated, endpoint
        report = {'status': 'open', 'quantity_btc': quantity, 'entry_fills': entry_fills,
                  'initial_round_trip_cost_usd': initial_cost,
                  'initial_round_trip_cost_error': initial_cost_error,
                  'funding_accrued_through_ns': cursor, 'cumulative_funding_usd': ledger.cumulative_funding,
                  'funding_ledger': funding, 'completed_hour_risk': risk,
                  'retained_sampled_margin': sample_risk,
                  'missing_completed_mark_hours': missing_marks,
                  'net_liquidation_wealth_usd': None, 'net_liquidation_pnl_usd': None,
                  'current_partial_hour_risk': 'sampled_mark_only',
                  'zero_missing_forecast_recovery_hours': None,
                  'conditional_forecast_recovery_hours_lower': None,
                  'conditional_forecast_recovery_hours_upper': None}
        current_hour = at // source.HOUR * source.HOUR
        current_rate = rates.get(current_hour)
        report['current_hour_absolute_rate_usd_per_btc'] = current_rate
        report['current_hour_remaining_funding_if_held_usd'] = (
            quantity * current_rate * Fraction(current_hour + source.HOUR - at, source.HOUR)
            if current_rate is not None else None)
        report['constant_current_rate_recovery_hours'] = (
            initial_cost / (quantity * current_rate)
            if initial_cost is not None and current_rate is not None and current_rate > 0 else None)
        mean = diagnostic['zero_missing_mean_usd_per_btc_hour']
        if initial_cost is not None and mean > 0:
            report['zero_missing_forecast_recovery_hours'] = initial_cost / (quantity * mean)
        for mean_key, result_key in (('conditional_mean_upper', 'conditional_forecast_recovery_hours_lower'),
                                     ('conditional_mean_lower', 'conditional_forecast_recovery_hours_upper')):
            estimate = diagnostic[mean_key]
            if initial_cost is not None and estimate is not None and estimate > 0:
                report[result_key] = initial_cost / (quantity * estimate)
        if cursor != at:
            report['status'] = 'open_funding_unresolved'
            report['first_missing_funding_hour_ns'] = cursor // source.HOUR * source.HOUR
        else:
            report['sampled_margin_headroom_usd'] = {
                value: carry.margin_headroom(ledger, current_mark, Fraction(value))
                for value in policy['maintenance_fractions']}
            try:
                liquidated, exit_fills = carry.close_carry(ledger, *exit_books, at, adverse=adverse, **fees)
                report['exit_quote_fills'] = exit_fills
                report['net_liquidation_wealth_usd'] = carry.equity(liquidated)
                report['net_liquidation_pnl_usd'] = carry.equity(liquidated) - 10000
            except ValueError as error:
                report['status'] = 'open_liquidation_quote_unresolved'
                report['liquidation_quote_error'] = str(error)
        qualifications = {}
        for schedule in policy['maintenance_fractions']:
            statuses = [row['envelopes'][schedule].status for row in risk if 'envelopes' in row]
            sampled = report.get('sampled_margin_headroom_usd', {}).get(schedule)
            if (any(status in ('maintenance_breached_under_mark_and_funding_assumptions',
                               'maintenance_threshold_reached',
                               'maintenance_threshold_reached_or_crossed') for status in statuses)
                    or any(sample['headroom_usd'][schedule] <= 0 for sample in sample_risk)
                    or any(row['endpoint_bounds'][schedule]['minimum_endpoint_headroom_upper'] <= 0
                           for row in risk if 'endpoint_bounds' in row)
                    or sampled is not None and sampled <= 0):
                qualifications[schedule] = 'margin_threshold_observed_liquidation_outcome_unresolved'
            elif (missing_marks or any('error' in row for row in risk)
                  or cursor != at or any(status != 'clear_under_mark_and_funding_assumptions' for status in statuses)):
                qualifications[schedule] = 'completed_margin_path_unresolved'
            else:
                qualifications[schedule] = 'completed_hours_clear_current_partial_hour_sampled'
        report['margin_qualification'] = qualifications
        primary = qualifications[policy['primary_maintenance_fraction']]
        if primary == 'margin_threshold_observed_liquidation_outcome_unresolved':
            report['status'] = 'liquidation_outcome_unresolved'
            report['hypothetical_fixed_hold_liquidation_wealth_usd'] = report['net_liquidation_wealth_usd']
            report['net_liquidation_wealth_usd'] = None
            report['net_liquidation_pnl_usd'] = None
        report['valuation_qualification'] = primary
        models[name] = report
    return {'models': models, 'funding_diagnostic': diagnostic}


def _sha256_text(value):
    return (isinstance(value, str) and len(value) == 64
            and all(character in '0123456789abcdef' for character in value))


def _verify_amendment_document(value, policy, policy_hash):
    if not isinstance(value, dict):
        raise ValueError('Implementation amendment document must be an object')
    if (value.get('schema') != 'kraken-carry-implementation-amendment-v1'
            or value.get('policy_sha256') != policy_hash):
        raise ValueError('Implementation amendment policy binding mismatch')
    if (type(value.get('created_wall_ns')) is not int
            or value['created_wall_ns'] < policy['created_wall_ns']
            or not isinstance(value.get('reason'), str) or not value['reason'].strip()):
        raise ValueError('Implementation amendment needs a valid time and reason')
    if not _sha256_text(value.get('entry_sha256')):
        raise ValueError('Implementation amendment needs a fixed entry hash')
    previous = value.get('previous_amendment_sha256')
    previous_record = value.get('previous_record_sha256')
    if ((previous is None) != (previous_record is None)
            or previous is not None and not (_sha256_text(previous) and _sha256_text(previous_record))):
        raise ValueError('Successor amendment needs both predecessor hashes')
    replacement = value.get('code_pins')
    if not isinstance(replacement, dict) or set(replacement) != set(policy['code_pins']):
        raise ValueError('Implementation amendment must retain every code pin')
    if any(not _sha256_text(digest) for digest in replacement.values()):
        raise ValueError('Implementation amendment code pins must be SHA256 hashes')
    changed = {path for path in replacement if replacement[path] != policy['code_pins'][path]}
    if changed - {'research/kraken_perpetual_paper/observe.py'}:
        raise ValueError('Implementation amendment may only correct the observer')


def verify_implementation(policy, policy_hash, amendment_path=None, amendment_hash=None):
    """Allow a pinned observer correction while retaining the economic engines."""
    if (amendment_path is None) != (amendment_hash is None):
        raise ValueError('Implementation amendment requires both path and hash')
    code_pins = policy['code_pins']
    amendment = None
    if amendment_path is not None:
        raw = Path(amendment_path).read_bytes()
        if hashlib.sha256(raw).hexdigest() != amendment_hash:
            raise ValueError('Implementation amendment hash mismatch')
        value = json.loads(raw)
        _verify_amendment_document(value, policy, policy_hash)
        code_pins = value['code_pins']
        amendment = {'sha256': amendment_hash, 'document': value,
                     'source_json': raw.decode('utf-8')}
    repository = Path(__file__).resolve().parents[2]
    for relative, expected in code_pins.items():
        if Path(relative).is_absolute() or '..' in Path(relative).parts:
            raise ValueError('Implementation pin escapes repository')
        if pin(repository / relative)['sha256'] != expected:
            raise ValueError('Frozen implementation hash mismatch')
    return amendment


def _amendment_preflight(directory, policy, policy_hash, entry, before, amendment):
    """Validate the complete append-only history without publishing any state."""
    first_path = directory / 'implementation-amendment.json'
    history = directory / 'implementation-amendments'
    paths = ([first_path] if first_path.exists() else []) + sorted(history.glob('*.json'))
    records = {}
    entry_hash = pin(directory / 'entry.json')['sha256'] if entry is not None else None
    for path in paths:
        record = json.loads(path.read_text())
        if not isinstance(record, dict):
            raise ValueError('Implementation amendment record must be an object')
        digest, document = record.get('sha256'), record.get('document')
        if not _sha256_text(digest) or not isinstance(document, dict) or digest in records:
            raise ValueError('Invalid or duplicate implementation amendment record')
        _verify_amendment_document(document, policy, policy_hash)
        if path != first_path:
            source_json = record.get('source_json')
            if (path.name != digest + '.json' or not isinstance(source_json, str)
                    or hashlib.sha256(source_json.encode('utf-8')).hexdigest() != digest
                    or json.loads(source_json.encode('utf-8')) != document):
                raise ValueError('Implementation amendment history content hash mismatch')
        if (entry is None or document['entry_sha256'] != entry_hash
                or document['created_wall_ns'] < entry['entry_at_ns']):
            raise ValueError('Recorded implementation amendment predates or changes fixed entry')
        if document['created_wall_ns'] > before['wall_ns']:
            raise ValueError('Implementation amendment is dated after this observation')
        records[digest] = (path, record)
    if records and not first_path.exists():
        raise ValueError('Implementation amendment history is missing its root')
    children = {}
    root = None
    for digest, (path, record) in records.items():
        document = record['document']
        previous = document.get('previous_amendment_sha256')
        if path == first_path:
            if previous is not None:
                raise ValueError('First implementation amendment cannot have a predecessor')
            root = digest
            continue
        if previous not in records:
            raise ValueError('Implementation amendment history skips a predecessor')
        predecessor_path, predecessor = records[previous]
        if (document['previous_record_sha256'] != pin(predecessor_path)['sha256']
                or document['created_wall_ns'] <= predecessor['document']['created_wall_ns']):
            raise ValueError('Implementation amendment predecessor hash or chronology mismatch')
        if previous in children:
            raise ValueError('Implementation amendment history forks')
        children[previous] = digest
    visited = set()
    current = root
    while current is not None:
        if current in visited:
            raise ValueError('Implementation amendment history has a cycle')
        visited.add(current)
        successor = children.get(current)
        if successor is None:
            break
        current = successor
    if len(visited) != len(records):
        raise ValueError('Implementation amendment history is disconnected')
    if amendment is None:
        if records:
            raise ValueError('Recorded implementation amendment changed or omitted')
        return None, None
    document = amendment['document']
    if (entry is None or document['entry_sha256'] != entry_hash):
        raise ValueError('Implementation amendment fixed entry binding mismatch')
    if document['created_wall_ns'] < entry['entry_at_ns']:
        raise ValueError('Implementation amendment predates the fixed entry')
    if document['created_wall_ns'] > before['wall_ns']:
        raise ValueError('Implementation amendment is dated after this observation')
    digest = amendment['sha256']
    if digest in records:
        path, recorded = records[digest]
        if digest != current or recorded['document'] != document:
            raise ValueError('Implementation amendment rollback or recorded content change')
        return path, None
    previous = document.get('previous_amendment_sha256')
    if current is None:
        if previous is not None:
            raise ValueError('Implementation amendment skips its predecessor')
        # Preserve the original record format for studies using the first amendment.
        return first_path, {'sha256': digest, 'document': document}
    previous_path, previous_record = records[current]
    if previous != current:
        raise ValueError('Successor amendment must extend the current tip without a fork or rollback')
    if document['previous_record_sha256'] != pin(previous_path)['sha256']:
        raise ValueError('Implementation amendment predecessor record hash mismatch')
    if document['created_wall_ns'] <= previous_record['document']['created_wall_ns']:
        raise ValueError('Successor amendment creation time must strictly increase')
    return history / (digest + '.json'), amendment


def run_once(directory, policy_path, expected_hash, *, collector=paired_capture.capture_paired,
             clock=system_clock, implementation_amendment=None, implementation_amendment_sha256=None):
    directory, policy_path = Path(directory), Path(policy_path)
    raw = policy_path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected_hash:
        raise ValueError('Policy hash mismatch')
    policy = json.loads(raw)
    amendment = verify_implementation(policy, expected_hash, implementation_amendment,
                                      implementation_amendment_sha256)
    entry_path = directory / 'entry.json'
    if amendment is not None and not entry_path.exists():
        raise ValueError('Implementation amendment fixed entry binding mismatch')
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = os.open(directory / '.writer.lock', os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
    try:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        before = clock()
        local_policy = directory / 'policy.json'
        if local_policy.exists() and json.loads(local_policy.read_text()) != policy:
            raise ValueError('Study policy changed')
        observations, reports = directory / 'observations', directory / 'reports'
        captures = [(path, read_capture(path))
                    for path in sorted(observations.glob('*/manifest.json'))]
        if any(manifest['completed']['wall_ns'] > before['wall_ns'] for _, manifest in captures):
            raise ValueError('Local clock precedes a retained completed capture')
        entry = json.loads(entry_path.read_text()) if entry_path.exists() else None
        if entry is not None:
            entry_capture = Path(entry['capture']['path'])
            if entry['policy_sha256'] != expected_hash or pin(entry_capture) != entry['capture']:
                raise ValueError('Fixed entry evidence changed')
            if read_capture(entry_capture)['completed']['wall_ns'] != entry['entry_at_ns']:
                raise ValueError('Fixed entry timestamp differs from its capture')
            if entry['entry_at_ns'] > before['wall_ns']:
                raise ValueError('Local clock precedes the fixed entry')
        local_amendment, pending_amendment = _amendment_preflight(
            directory, policy, expected_hash, entry, before, amendment)
        if not local_policy.exists():
            publish(local_policy, policy)
        if pending_amendment is not None:
            local_amendment.parent.mkdir(exist_ok=True)
            publish(local_amendment, pending_amendment)
        if local_amendment is not None and local_amendment.parent != directory:
            # Persist the study's link to the amendment history directory as
            # well as publish()'s fsync of the child directory and record.
            descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(descriptor)
            finally:
                os.close(descriptor)
        observations.mkdir(exist_ok=True)
        reports.mkdir(exist_ok=True)
        midnight = before['wall_ns'] // DAY * DAY
        daily_funding_present = any(
            manifest['completed']['wall_ns'] >= midnight
            and (record := manifest['sources'].get('perpetual_funding')) is not None
            and record['qualification'] is not None and record['qualification']['server_clock_qualified']
            and bool(record['parsed']['rows'])
            for _, manifest in captures)
        hour_seconds = before['wall_ns'] // source.HOUR * 3600
        prior_rates, prior_marks, _ = merge_observations(captures)
        missing_funding = False
        mark_from = hour_seconds - 48 * 3600
        if entry_path.exists():
            entry = json.loads(entry_path.read_text())
            entry_hour = entry['entry_at_ns'] // source.HOUR * source.HOUR
            completed_hours = range(entry_hour, hour_seconds * source.SECOND, source.HOUR)
            missing_funding = any(hour not in prior_rates for hour in completed_hours)
            recently_requested_missing = set()
            for _, manifest in captures:
                record = manifest['sources'].get('perpetual_mark')
                if (manifest['completed']['wall_ns'] > before['wall_ns'] - DAY and record is not None
                        and record['qualification'] is not None and record['qualification']['server_clock_qualified']):
                    recently_requested_missing.update(
                        epoch * source.SECOND for epoch in record['parsed']['missing_requested_epochs'])
                    recently_requested_missing.update(
                        row['time'] * 1_000_000 for row in record['parsed']['candles']
                        if row['time'] * 1_000_000 not in prior_marks)
            missing_marks = [hour for hour in completed_hours
                             if hour not in prior_marks and hour not in recently_requested_missing]
            if missing_marks:
                mark_from = min(mark_from, missing_marks[0] // source.SECOND)
        mark_to = min(hour_seconds - 3600, mark_from + 499 * 3600)
        destination = observations / str(before['wall_ns'])
        collector(destination, include_funding=not daily_funding_present or missing_funding,
                  mark_from_epoch=mark_from, mark_to_epoch=mark_to)
        current_path = destination / 'manifest.json'
        current = read_capture(current_path)
        captures.append((current_path, current))
        captures.sort(key=lambda item: (item[1]['completed']['wall_ns'], str(item[0])))
        if not entry_path.exists():
            eligible = [(path, manifest) for path, manifest in captures
                        if manifest['created']['wall_ns'] >= policy['created_wall_ns']
                        and not eligibility(manifest, policy) and sizeable_entry(manifest, policy)]
            if eligible:
                path, entry = eligible[0]
                publish(entry_path, {'policy_sha256': expected_hash, 'capture': pin(path),
                                     'entry_at_ns': entry['completed']['wall_ns']})
        report = {'schema': 'kraken-carry-prospective-observation-v1', 'policy_sha256': expected_hash,
                  'implementation_amendment': pin(local_amendment) if amendment is not None else None,
                  'created': clock(), 'current_capture': pin(current_path),
                  'capture_pins': [pin(path) for path, _ in captures],
                  'entry': None, 'entry_eligibility_reasons': eligibility(current, policy),
                  'status': 'awaiting_qualified_entry', 'models': {}}
        if entry_path.exists():
            entry = json.loads(entry_path.read_text())
            if entry['policy_sha256'] != expected_hash or pin(Path(entry['capture']['path'])) != entry['capture']:
                raise ValueError('Fixed entry evidence changed')
            report['entry'] = entry
            if report['entry_eligibility_reasons']:
                report['status'] = 'open_current_execution_source_unresolved'
            else:
                rates, marks, conflicts = merge_observations(captures)
                samples = []
                for path, manifest in captures:
                    record = manifest['sources']['perpetual_ticker']
                    if record['qualification'] is not None and record['qualification']['server_clock_qualified']:
                        samples.append({'at_ns': manifest['completed']['wall_ns'],
                                        'mark': Fraction(record['parsed']['mark_price']),
                                        'capture_sha256': pin(path)['sha256']})
                report.update(evaluate(read_capture(Path(entry['capture']['path'])), current, rates, marks,
                                       policy, sampled_marks=samples))
                report['source_conflicts'] = conflicts
                report['status'] = 'open_observation'
        report_path = reports / (str(before['wall_ns']) + '.json')
        publish(report_path, report)
        return report_path, report
    finally:
        os.close(lock)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Capture and value a fixed-unit public PAPER carry cohort.')
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--policy', required=True, type=Path)
    parser.add_argument('--policy-sha256', required=True)
    parser.add_argument('--implementation-amendment', type=Path)
    parser.add_argument('--implementation-amendment-sha256')
    args = parser.parse_args(argv)
    try:
        path, report = run_once(
            args.directory, args.policy, args.policy_sha256,
            implementation_amendment=args.implementation_amendment,
            implementation_amendment_sha256=args.implementation_amendment_sha256)
    except (OSError, ValueError, KeyError) as error:
        print(json.dumps({'status': 'failed', 'error': type(error).__name__, 'message': str(error)}))
        return 1
    print(json.dumps({'report': str(path), 'status': report['status'], 'models': {
        name: {key: encode(model.get(key)) for key in ('status', 'quantity_btc',
              'cumulative_funding_usd', 'net_liquidation_wealth_usd', 'net_liquidation_pnl_usd')}
        for name, model in report['models'].items()}}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

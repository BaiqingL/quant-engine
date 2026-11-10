#!/usr/bin/env python3
"""Bounded local-file recorder for an ALREADY-RUNNING Hyperliquid book mirror.

No network libraries, RPC/WebSocket connections, subscriptions, signing, account
access, or trading. The default source is read only. Output must be a NEW file.
This recorder is optional and is not started by either trading service.
"""
from __future__ import annotations
import argparse
from collections import Counter
from decimal import Decimal, InvalidOperation
import hashlib
import json
import math
import os
from pathlib import Path
import signal
import stat
import time

VERSION = 'existing-hl-book-capture-v2'
MAX_INPUT_BYTES = 256 * 1024
MAX_OUTPUT_BYTES = 64 * 1024 * 1024
FOOTER_RESERVE_BYTES = 8192


def strict_json(raw):
    def reject(_):
        raise ValueError('nonfinite_json_constant')
    def pairs(items):
        out = {}
        for key, value in items:
            if key in out:
                raise ValueError('duplicate_json_key')
            out[key] = value
        return out
    return json.loads(raw, parse_constant=reject, object_pairs_hook=pairs)


def finite(value):
    return type(value) in (int, float) and math.isfinite(value)


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(',', ':'), allow_nan=False).encode()


def decode_mirror(raw):
    if len(raw) > MAX_INPUT_BYTES:
        raise ValueError('source_file_oversized')
    obj = strict_json(raw)
    if not isinstance(obj, dict):
        raise ValueError('invalid_mirror_envelope')
    receipt = obj.get('updated_at_epoch')
    book = obj.get('books', {}).get('SOL') if isinstance(obj.get('books'), dict) else None
    if not finite(receipt) or receipt <= 0 or not isinstance(book, dict):
        raise ValueError('invalid_mirror_envelope')
    stamp, levels = book.get('time'), book.get('levels')
    if book.get('coin') != 'SOL' or not finite(stamp) or stamp <= 0:
        raise ValueError('invalid_book_source_identity')
    if not isinstance(levels, list) or len(levels) != 2:
        raise ValueError('invalid_book_sides')
    for side in levels:
        if not isinstance(side, list) or len(side) > 20:
            raise ValueError('invalid_book_depth_bound')
        for level in side:
            if not isinstance(level, dict) or type(level.get('n')) is not int or level['n'] < 0:
                raise ValueError('invalid_level_order_count')
            for key in ('px', 'sz'):
                value = level.get(key)
                if not isinstance(value, str) or not 0 < len(value) <= 80:
                    raise ValueError('invalid_level_decimal')
                try:
                    dec = Decimal(value)
                except InvalidOperation:
                    raise ValueError('invalid_level_decimal') from None
                if not dec.is_finite() or dec < 0 or (key == 'px' and dec == 0):
                    raise ValueError('invalid_level_decimal')
    # Preserve exact decimal strings and order counts; no IDs are inferred.
    safe_book = {'coin': book['coin'], 'time': stamp,
                 'levels': [[{k: level[k] for k in ('px', 'sz', 'n')} for level in side] for side in levels]}
    return receipt, safe_book


class Tracker:
    def __init__(self, interval):
        self.interval = interval
        self.last_poll_elapsed = None
        self.last_wall = None
        self.last_source = None
        self.last_receipt = None
        self.last_fingerprint = None
        self.last_good_source = None
        self.last_good_receipt = None
        self.counts = Counter()
        self.seen_fingerprints = set()
        # Bounded by maximum polls at 0.1s for one hour; hashes only, no books.

    def _poll_clock(self, wall, elapsed):
        """Observe every poll independently of whether the mirror decoded."""
        flags = []
        if self.last_wall is not None and wall < self.last_wall:
            flags.append('collector_wall_clock_regressed')
        poll_gap = elapsed - self.last_poll_elapsed if self.last_poll_elapsed is not None else None
        if poll_gap is not None and poll_gap > self.interval * 1.5:
            flags.append('collector_poll_delayed')
        self.last_poll_elapsed, self.last_wall = elapsed, wall
        return flags, poll_gap

    def observe_failure(self, category, wall, elapsed, **details):
        flags, poll_gap = self._poll_clock(wall, elapsed)
        self.counts[category] += 1
        self.counts.update(flags)
        return dict(kind=category, collector_received_at_epoch=wall,
                    elapsed_monotonic_seconds=elapsed,
                    collector_poll_gap_seconds=poll_gap, flags=flags, **details)

    def observe(self, receipt, book, wall, elapsed):
        stamp = book['time'] / 1000.0
        digest = hashlib.sha256(canonical(book)).hexdigest()
        flags, poll_gap = self._poll_clock(wall, elapsed)
        if self.last_good_source is not None and stamp < self.last_good_source:
            flags.append('source_time_regressed')
        if self.last_good_receipt is not None and receipt < self.last_good_receipt:
            flags.append('mirror_receipt_regressed')
        if self.last_source == stamp and self.last_fingerprint != digest:
            flags.append('same_source_time_changed_book')
        if stamp > receipt:
            flags.append('publisher_clock_ahead_of_mirror_receipt')
        if receipt > wall:
            flags.append('mirror_receipt_ahead_of_collector_clock')
        if any(len(side) > 5 for side in book['levels']):
            flags.append('fast_feed_depth_exceeds_five')
        if any(not side for side in book['levels']):
            flags.append('empty_book_side')
        else:
            bids, asks = [[Decimal(level['px']) for level in side] for side in book['levels']]
            if bids[0] >= asks[0]:
                flags.append('locked_or_crossed_book')
            if any(a < b for a,b in zip(bids,bids[1:])) or any(a > b for a,b in zip(asks,asks[1:])):
                flags.append('price_levels_out_of_order')
        if wall - stamp > 1.5:
            flags.append('source_age_above_1p5s_diagnostic')
        source_gap = stamp - self.last_good_source if self.last_good_source is not None and stamp > self.last_good_source else None
        if source_gap is not None and source_gap > 1.5:
            flags.append('source_observation_gap_above_1p5s_diagnostic')
        same = digest == self.last_fingerprint
        kind = 'duplicate_book' if same else 'book_observation'
        event = dict(kind=kind, collector_received_at_epoch=wall,
                     elapsed_monotonic_seconds=elapsed, mirror_received_at_epoch=receipt,
                     book_source_time_ms=book['time'], source_to_mirror_seconds=receipt-stamp,
                     mirror_to_collector_seconds=wall-receipt, source_age_seconds=wall-stamp,
                     source_gap_seconds=source_gap, collector_poll_gap_seconds=poll_gap,
                     source_sha256=digest, flags=flags)
        if not same:
            event['book'] = book
        self.counts[kind] += 1
        self.counts.update(flags)
        self.seen_fingerprints.add(digest)
        self.last_source, self.last_receipt, self.last_fingerprint = stamp, receipt, digest
        self.last_good_source = max(stamp, self.last_good_source or stamp)
        self.last_good_receipt = max(receipt, self.last_good_receipt or receipt)
        return event


class Writer:
    def __init__(self, path, limit):
        self.file = os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), 'wb')
        self.limit, self.bytes_written, self.lines = limit, 0, 0
        self.hash = hashlib.sha256()

    def emit(self, record, footer=False):
        raw = canonical(record) + b'\n'
        bound = self.limit if footer else self.limit-FOOTER_RESERVE_BYTES
        if self.bytes_written + len(raw) > bound:
            return False
        self.file.write(raw)
        self.file.flush()
        self.hash.update(raw)
        self.bytes_written += len(raw)
        self.lines += 1
        return True

    def close(self):
        self.file.flush()
        os.fsync(self.file.fileno())
        self.file.close()


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--source', type=Path, default=Path('/dev/shm/q5_live_l2_books.json'))
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--duration-seconds', type=float, default=3600.0)
    parser.add_argument('--poll-seconds', type=float, default=0.25)
    parser.add_argument('--max-output-mib', type=int, default=64)
    args = parser.parse_args(argv)
    if not (math.isfinite(args.duration_seconds) and 0 < args.duration_seconds <= 3600
            and math.isfinite(args.poll_seconds) and 0.1 <= args.poll_seconds <= 5
            and 1 <= args.max_output_mib <= 64):
        parser.error('duration must be (0,3600], polling [0.1,5], and output [1,64] MiB')
    if args.source.resolve() == args.output.resolve():
        parser.error('source and output must differ')
    # parent directory must already exist; existing outputs are never modified.
    writer = Writer(args.output, args.max_output_mib*1024*1024)
    tracker = Tracker(args.poll_seconds)
    started_wall, started_mono = time.time(), time.monotonic()
    requested_stop = []
    def stop(signum, _):
        requested_stop.append(signum)
    for signum in (signal.SIGINT, signal.SIGTERM):
        signal.signal(signum, stop)
    header = dict(kind='capture_start', version=VERSION, source_path=str(args.source),
        capture_started_at_epoch=started_wall, duration_limit_seconds=args.duration_seconds,
        poll_interval_seconds=args.poll_seconds, maximum_output_bytes=writer.limit,
        script_sha256=hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
        contract='Read existing local file only; no network or orders; original decimal levels and source/mirror/collector clocks.',
        limitations=['5-level snapshots aggregate orders; n is an order count, not a trader or queue ID.',
          'The shared-memory file overwrites older frames. Polling cannot guarantee capture of every update.',
          'Source gaps are diagnostic only: no exact number of dropped publisher updates can be inferred.',
          '1.5s age/gap flags are engineering diagnostics, not alpha or execution thresholds.',
          'No observed touch, wall disappearance, or price change is classified as a hypothetical fill.',
          'Duplicate records reference the unchanged book by hash; they preserve each collector and mirror clock.'])
    assert writer.emit(header)
    reason = 'duration_complete'
    polls = 0
    written_polls = 0
    unwritten_final_poll = None
    try:
        while True:
            elapsed = time.monotonic()-started_mono
            if elapsed >= args.duration_seconds:
                break
            if requested_stop:
                reason = 'signal_requested_stop'
                break
            try:
                source_fd = os.open(args.source, os.O_RDONLY | os.O_NONBLOCK)
                with os.fdopen(source_fd, 'rb') as source:
                    if not stat.S_ISREG(os.fstat(source.fileno()).st_mode):
                        raise ValueError('source_not_regular_file')
                    raw = source.read(MAX_INPUT_BYTES+1)
                receipt, book = decode_mirror(raw)
                record = tracker.observe(receipt, book, time.time(), time.monotonic()-started_mono)
            except FileNotFoundError:
                record = tracker.observe_failure('source_missing', time.time(), time.monotonic()-started_mono)
            except (ValueError, TypeError, KeyError, OverflowError, OSError, RecursionError) as err:
                # Never copy arbitrary input or exception text to logs.
                category = 'invalid_source_payload' if isinstance(err, (ValueError,TypeError,KeyError,OverflowError,RecursionError)) else 'source_read_error'
                controlled_reasons = {'source_file_oversized', 'source_not_regular_file',
                    'nonfinite_json_constant', 'duplicate_json_key', 'invalid_mirror_envelope',
                    'invalid_book_source_identity', 'invalid_book_sides', 'invalid_book_depth_bound',
                    'invalid_level_order_count', 'invalid_level_decimal'}
                reason_code = str(err) if str(err) in controlled_reasons else category
                record = tracker.observe_failure(category, time.time(), time.monotonic()-started_mono,
                    error_type=type(err).__name__, reason_code=reason_code)
            record['poll_sequence'] = polls
            polls += 1
            if not writer.emit(record):
                reason = 'output_size_limit'
                tracker.counts['output_record_rejected_by_size_limit'] += 1
                unwritten_final_poll = {key: record[key] for key in
                    ('kind', 'poll_sequence', 'flags', 'source_sha256') if key in record}
                break
            written_polls += 1
            # Completion-based poll with no catch-up burst; duration stays bounded.
            time.sleep(min(args.poll_seconds,max(0,args.duration_seconds-(time.monotonic()-started_mono))))
    except BaseException:
        reason = 'unexpected_failure'
        raise
    finally:
        footer = dict(kind='capture_complete', version=VERSION, stop_reason=reason,
            capture_finished_at_epoch=time.time(), elapsed_monotonic_seconds=time.monotonic()-started_mono,
            records_before_footer=writer.lines, bytes_before_footer=writer.bytes_written,
            sha256_before_footer=writer.hash.hexdigest(), counters=dict(tracker.counts),
            counters_scope='attempted_polls', written_polls=written_polls,
            unwritten_final_poll=unwritten_final_poll,
            distinct_observed_book_fingerprints=len(tracker.seen_fingerprints),
            attempted_polls=polls,
            exact_unobserved_publisher_update_count=None,
            collection_guarantees_every_publisher_update=False)
        if not writer.emit(footer,footer=True):
            raise RuntimeError('reserved_footer_capacity_exceeded')
        writer.close()
    print(json.dumps({'output':str(args.output),'stop_reason':reason,'bytes':writer.bytes_written,'counts':dict(tracker.counts)}))

if __name__ == '__main__':
    main()

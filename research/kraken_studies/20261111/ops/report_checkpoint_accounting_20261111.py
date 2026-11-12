"""Daily and fixed offline reporting checkpoints for the registered paper study."""
import argparse
from datetime import datetime, timezone
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import time

ROOT = Path(__file__).resolve().parent.parent
PYTHON = ROOT / 'runtime/bin/python'
REGISTRATION = ROOT / 'registration.json'
SOURCE = ROOT / 'source-accounting-20261111'
AMENDMENT = ROOT / 'source-amendment-accounting-20261111.json'
FORWARD_FREEZE = ROOT / 'forward-source-freeze-accounting-20261111.json'
UNIT = 'defi-kraken-sma200-20261111.service'
CHECKPOINTS = {'day30': '2026-12-11T02:00:00Z', 'final': '2027-02-09T00:00:00Z'}


def stamp_ns(iso):
    delta = datetime.fromisoformat(iso.replace('Z', '+00:00')) - datetime(1970, 1, 1, tzinfo=timezone.utc)
    return (delta.days * 86400 + delta.seconds) * 1_000_000_000


def state():
    result = subprocess.run(['systemctl', '--user', 'show', UNIT, '-p', 'ActiveState', '-p', 'SubState',
        '-p', 'MainPID', '-p', 'Result', '-p', 'ExecMainCode', '-p', 'ExecMainStatus', '-p', 'InvocationID',
        '-p', 'ExecMainPID', '-p', 'ExecMainStartTimestampMonotonic'],
        check=True, capture_output=True, text=True, timeout=30)
    return dict(line.split('=', 1) for line in result.stdout.splitlines())


def persist(path, value):
    with path.open('x') as handle:
        json.dump(value, handle, sort_keys=True, indent=2)
        handle.write('\n')
        handle.flush()
        os.fsync(handle.fileno())
    path.chmod(0o444)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def checkpoint(mode, now):
    if mode in CHECKPOINTS:
        return mode, CHECKPOINTS[mode]
    if mode != 'daily':
        raise ValueError('unknown checkpoint')
    date = datetime.fromtimestamp(now // 1_000_000_000, timezone.utc).date().isoformat()
    # Day30 has a dedicated unit. The final day's restart would discard the
    # midnight clock qualification needed for its 23:00 terminal observation.
    if not '2026-11-12' <= date < '2027-02-08' or date == '2026-12-11':
        return None
    return 'daily-' + date, date + 'T02:00:00Z'


def diagnostic_supplement(config_path, config_sha256, label, as_of_ns, original_report, original_sha256):
    from research.btc_paper.journal import _decode
    from research.kraken_source.validate import read_file

    if not isinstance(config_sha256, str) or len(config_sha256) != 64:
        raise ValueError('diagnostic configuration hash required')
    config = _decode(read_file(config_path, 1024 * 1024, config_sha256))
    if (set(config) != {'schema', 'source_directory', 'source_amendment', 'source_freeze', 'source_freeze_sha256'}
            or config['schema'] != 'kraken-paper-diagnostic-checkpoint-config-v1'):
        raise ValueError('invalid diagnostic checkpoint configuration')
    for name in ('source_directory', 'source_amendment', 'source_freeze'):
        if not isinstance(config[name], str) or not Path(config[name]).is_absolute():
            raise ValueError('diagnostic paths must be absolute')
    output = ROOT / 'reports' / (label + '-diagnostics.json')
    result = subprocess.run([str(PYTHON), '-B', '-u', '-s', '-m', 'research.kraken_paper.report_diagnostics',
        '--registration', str(REGISTRATION), '--evidence', str(ROOT / 'evidence'),
        '--collector-amendment', str(AMENDMENT), '--report-amendment', config['source_amendment'],
        '--freeze', config['source_freeze'], '--freeze-sha256', config['source_freeze_sha256'],
        '--original-report', str(original_report), '--original-report-sha256', original_sha256,
        '--as-of-ns', str(as_of_ns), '--output', str(output)],
        cwd=config['source_directory'], capture_output=True, text=True, timeout=90)
    if result.returncode != 0:
        return {'status': 'failed', 'exit_code': result.returncode, 'config_sha256': config_sha256,
                'error': result.stderr[-2048:]}
    summary = _decode(result.stdout.encode())
    if summary.get('status') != 'completed' or summary.get('original_report_sha256') != original_sha256:
        raise ValueError('invalid diagnostic export summary')
    read_file(output, 16 * 1024 * 1024, summary['output_sha256'])
    return {**summary, 'config_sha256': config_sha256, 'output_path': str(output)}


def main(mode, *, diagnostics_config=None, diagnostics_config_sha256=None):
    now = time.time_ns()
    selected = checkpoint(mode, now)
    if selected is None:
        return
    label, as_of = selected
    resume = mode != 'final'
    scheduled = stamp_ns(as_of)
    if not scheduled <= now < scheduled + 600_000_000_000:
        raise ValueError('outside fixed checkpoint launch interval; no catch-up')
    # Verify frozen runtime/source before disturbing the current process.
    sys.path.insert(0, str(SOURCE))
    from research.kraken_paper.cli import load_registration
    _, registration_sha = load_registration(REGISTRATION, source_amendment=AMENDMENT)
    output = ROOT / 'reports' / (label + '-report.json')
    receipt = ROOT / 'reports' / (label + '-receipt.json')
    attempt = ROOT / 'reports' / (label + '-attempt.json')
    if output.exists() or receipt.exists() or (ROOT / 'reports' / (label + '-forward-report.json')).exists():
        raise ValueError('checkpoint already has output; no replacement')
    before = state()
    persist(attempt, {'checkpoint': label, 'scheduled_as_of': as_of, 'started_at_ns': now,
        'registration_sha256': registration_sha,
        'source_amendment_sha256': hashlib.sha256(AMENDMENT.read_bytes()).hexdigest(),
        'pre_worker_state': before})
    if resume and (before['ActiveState'] != 'active' or before['SubState'] != 'running'
                           or int(before['MainPID']) <= 0):
        raise ValueError('planned checkpoint will not revive a previously stopped or failed worker')
    if int(before['MainPID']) > 0:
        subprocess.run(['systemctl', '--user', 'stop', UNIT], check=True, timeout=30)
    stopped = state()
    if int(stopped['MainPID']) != 0:
        raise ValueError('worker remains active or changed during stop; no report or restart')
    clean_stop = (stopped['ActiveState'] == 'inactive' and stopped['SubState'] == 'dead'
        and bool(before['InvocationID']) and stopped['InvocationID'] == before['InvocationID']
        and stopped['ExecMainPID'] == before['MainPID']
        and stopped['ExecMainStartTimestampMonotonic'] == before['ExecMainStartTimestampMonotonic']
        and stopped['Result'] == 'success'
        and (stopped['ExecMainCode'], stopped['ExecMainStatus']) in {('1', '0'), ('2', '15')})
    forward_output = ROOT / 'reports' / (label + '-forward-report.json')
    details = {'checkpoint': label, 'scheduled_as_of': as_of, 'registration_sha256': registration_sha,
        'source_amendment_sha256': hashlib.sha256(AMENDMENT.read_bytes()).hexdigest(),
        'pre_worker_state': before, 'stopped_worker_state': stopped, 'clean_planned_stop': clean_stop,
        'report_exit_code': None, 'forward_report_exit_code': None,
        'restart_requested': False, 'source_admission': False, 'live_orders': False}
    failure = None
    try:
        with output.open('xb') as handle:
            result = subprocess.run([str(PYTHON), '-B', '-u', '-s', '-m', 'research.kraken_paper.cli', 'report',
                '--registration', str(REGISTRATION), '--evidence', str(ROOT / 'evidence'),
                '--source-amendment', str(AMENDMENT), '--as-of', as_of],
                cwd=SOURCE, stdout=handle, timeout=500)
            handle.flush()
            os.fsync(handle.fileno())
        output.chmod(0o444)
        details['report_exit_code'] = result.returncode
        details['report_sha256'] = hashlib.sha256(output.read_bytes()).hexdigest()
        forward = subprocess.run([str(PYTHON), '-B', '-u', '-s', '-m',
            'research.btc_cost_band_forward.forward', '--snapshot', str(ROOT / 'evidence'),
            '--freeze', str(FORWARD_FREEZE), '--as-of-ns', str(scheduled),
            '--output', str(forward_output)], cwd=SOURCE, capture_output=True, text=True, timeout=500)
        details['forward_report_exit_code'] = forward.returncode
        if forward_output.exists():
            forward_output.chmod(0o444)
            details['forward_report_sha256'] = hashlib.sha256(forward_output.read_bytes()).hexdigest()
    except Exception as error:
        failure = error
        details['report_error_type'] = type(error).__name__
    finally:
        if diagnostics_config is not None or diagnostics_config_sha256 is not None:
            try:
                if details['report_exit_code'] == 0:
                    details['diagnostic_supplement'] = diagnostic_supplement(diagnostics_config,
                        diagnostics_config_sha256, label, scheduled, output, details['report_sha256'])
                else:
                    details['diagnostic_supplement'] = {'status': 'skipped_original_report_failed'}
            except Exception as error:
                details['diagnostic_supplement'] = {'status': 'failed', 'error_type': type(error).__name__}
        try:
            directory_fd = os.open(ROOT / 'reports', os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        except Exception as error:
            failure = failure or error
            details['report_directory_sync_error_type'] = type(error).__name__
        # Resume the same healthy invocation after the planned reporting stop,
        # including when a report fails, so future collection can continue.
        try:
            if resume and clean_stop:
                if state() != stopped:
                    details['restart_blocked_by_changed_worker_state'] = True
                else:
                    subprocess.run(['systemctl', '--user', 'start', UNIT], check=True, timeout=30)
                    details['restart_requested'] = True
                    details['post_worker_state'] = state()
                    resumed = details['post_worker_state']
                    if (resumed['ActiveState'] != 'active' or resumed['SubState'] != 'running'
                            or int(resumed['MainPID']) <= 0):
                        raise RuntimeError('collector failed to resume after planned reporting')
        except Exception as error:
            failure = failure or error
            details['restart_error_type'] = type(error).__name__
        finally:
            details['finished_at_ns'] = time.time_ns()
            persist(receipt, details)
    if (failure is not None or details['report_exit_code'] != 0
            or details['forward_report_exit_code'] != 0 or (resume and not details['restart_requested'])):
        raise RuntimeError('checkpoint report or expected collector restart failed') from failure
    print(json.dumps(details, sort_keys=True))


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('mode')
    parser.add_argument('--diagnostics-config')
    parser.add_argument('--diagnostics-config-sha256')
    args = parser.parse_args()
    main(args.mode, diagnostics_config=args.diagnostics_config,
         diagnostics_config_sha256=args.diagnostics_config_sha256)

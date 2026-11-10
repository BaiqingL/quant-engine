"""Fixed offline reporting checkpoints for the registered paper study."""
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
        handle.write('\n'); handle.flush(); os.fsync(handle.fileno())
    path.chmod(0o444)
    fd = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(fd)
    finally: os.close(fd)


def main(mode):
    if mode not in CHECKPOINTS:
        raise ValueError('unknown fixed checkpoint')
    as_of, now = CHECKPOINTS[mode], time.time_ns()
    scheduled = stamp_ns(as_of)
    if not scheduled <= now < scheduled + 600_000_000_000:
        raise ValueError('outside fixed checkpoint launch interval; no catch-up')
    # Verify frozen runtime/source before disturbing the current process.
    sys.path.insert(0, str(ROOT / 'source'))
    from research.kraken_paper.cli import load_registration
    _, registration_sha = load_registration(REGISTRATION)
    output = ROOT / 'reports' / (mode + '-report.json')
    receipt = ROOT / 'reports' / (mode + '-receipt.json')
    attempt = ROOT / 'reports' / (mode + '-attempt.json')
    if output.exists() or receipt.exists():
        raise ValueError('checkpoint already has output; no replacement')
    before = state()
    persist(attempt, {'checkpoint': mode, 'scheduled_as_of': as_of, 'started_at_ns': now,
        'registration_sha256': registration_sha, 'pre_worker_state': before})
    if mode == 'day30' and (before['ActiveState'] != 'active' or before['SubState'] != 'running'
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
    with output.open('xb') as handle:
        result = subprocess.run([str(PYTHON), '-B', '-u', '-s', '-m', 'research.kraken_paper.cli', 'report',
            '--registration', str(REGISTRATION), '--evidence', str(ROOT / 'evidence'), '--as-of', as_of],
            cwd=ROOT / 'source', stdout=handle, timeout=500)
        handle.flush(); os.fsync(handle.fileno())
    output.chmod(0o444)
    directory_fd = os.open(output.parent, os.O_RDONLY | os.O_DIRECTORY)
    try: os.fsync(directory_fd)
    finally: os.close(directory_fd)
    details = {'checkpoint': mode, 'scheduled_as_of': as_of, 'registration_sha256': registration_sha,
        'pre_worker_state': before, 'stopped_worker_state': stopped, 'clean_planned_stop': clean_stop,
        'report_exit_code': result.returncode,
        'report_sha256': hashlib.sha256(output.read_bytes()).hexdigest(),
        'restart_requested': False, 'source_admission': False, 'live_orders': False}
    if result.returncode == 0 and mode == 'day30' and clean_stop:
        if state() != stopped:
            raise ValueError('worker changed while offline report ran; no restart')
        subprocess.run(['systemctl', '--user', 'start', UNIT], check=True, timeout=30)
        details['restart_requested'] = True
        details['post_worker_state'] = state()
    details['finished_at_ns'] = time.time_ns()
    persist(receipt, details)
    if result.returncode or (mode == 'day30' and not clean_stop):
        raise RuntimeError('offline report or clean-stop check failed; worker was not restarted')
    print(json.dumps(details, sort_keys=True))


if __name__ == '__main__':
    main(sys.argv[1] if len(sys.argv) == 2 else '')

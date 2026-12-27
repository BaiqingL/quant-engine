#!/usr/bin/env bash
# Run the archived observers in a read-only, network-isolated Linux sandbox.
# The November fee study must see its original validator, including its hash.
set -euo pipefail

if [[ $# != 1 || ! -x "$1/bin/python" ]]; then
    printf 'Usage: %s /path/to/observer-venv\n' "$0" >&2
    exit 2
fi
venv=$(realpath "$1")
cd "$(dirname "${BASH_SOURCE[0]}")/.."
work=$(mktemp -d)
trap 'rm -rf -- "$work"' EXIT

validator=research/kraken_source/validate.py
fee_test=research/kraken_studies/20261111/ops/tests/test_consume_completed_fee_reports.py
revision=08c09ac4abc0213c79c744d0524c5aa9685d0b39
git show "$revision:$validator" > "$work/validate.py"
printf '%s  %s\n' e18c7d0d3f63bbef88ec7dcf2d04b00e5e7bfa89a3ac6fd1d29a48bf29f2e3c6 \
    "$work/validate.py" | sha256sum --check --status

sandbox=(
    env -i PATH=/usr/bin:/bin HOME=/tmp LANG=C.UTF-8 TZ=UTC
    bwrap --die-with-parent --unshare-net
    --ro-bind /usr /usr --symlink usr/lib /lib --symlink usr/lib64 /lib64
    --dev /dev --proc /proc --tmpfs /tmp --ro-bind "$PWD/research" /app/research
    --ro-bind "$venv" /opt/observer --chdir /app
)
runner=(/opt/observer/bin/python -B -m unittest)
mapfile -d '' -t tests < <(find research -type f -name 'test_*.py' ! -path "$fee_test" -print0 | sort -z)
((${#tests[@]} > 0))
"${sandbox[@]}" "${runner[@]}" "${tests[@]}"
"${sandbox[@]}" --ro-bind "$work/validate.py" "/app/$validator" "${runner[@]}" "$fee_test"

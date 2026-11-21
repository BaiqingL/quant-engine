"""Policy-bound provenance for prospective paper implementation updates."""
from pathlib import Path
import re
import sys

from research.hyperliquid_carry import source


SCHEMA = "hyperliquid-carry-implementation-amendment-v1"


def validate(reference, policy_pin, *, active=False):
    if source.pin(reference["path"]) != reference:
        raise ValueError("implementation_amendment_pin_mismatch")
    amendment = source.read_pin(reference)
    if amendment.get("schema") != SCHEMA:
        raise ValueError("implementation_amendment_schema")
    if amendment.get("policy") != policy_pin:
        raise ValueError("implementation_amendment_policy_mismatch")
    source.read_pin(policy_pin)
    created = source.integer(amendment["created_wall_ns"], "implementation_created_wall_ns")
    effective = source.integer(amendment["effective_at_ns"], "implementation_effective_at_ns")
    if effective < created:
        raise ValueError("implementation_amendment_must_be_prospective")
    if not isinstance(amendment.get("reason"), str) or not amendment["reason"].strip():
        raise ValueError("implementation_amendment_reason")
    if not isinstance(amendment.get("git_commit"), str) or not re.fullmatch(r"[0-9a-f]{40}", amendment["git_commit"]):
        raise ValueError("implementation_amendment_git_commit")
    root = Path(amendment["source_directory"])
    if not root.is_absolute() or str(root.resolve()) != amendment["source_directory"]:
        raise ValueError("implementation_source_directory_not_canonical")
    paths = list((root / "research").rglob("*.py"))
    if not paths or any(not path.is_file() or path.resolve() != path for path in paths):
        raise ValueError("implementation_source_tree_invalid")
    pins = amendment["code_pins"]
    if not isinstance(pins, list) or any(source.pin(item["path"]) != item for item in pins):
        raise ValueError("implementation_code_pin_mismatch")
    declared = [item["path"] for item in pins]
    if len(declared) != len(set(declared)) or set(declared) != {str(path) for path in paths}:
        raise ValueError("implementation_code_coverage_mismatch")
    if active:
        if Path(__file__).resolve().parents[2] != root:
            raise ValueError("implementation_runtime_root_mismatch")
        for name, module in list(sys.modules.items()):
            if name == "research" or name.startswith("research."):
                filename = getattr(module, "__file__", None)
                if filename is not None and str(Path(filename).resolve()) not in declared:
                    raise ValueError("implementation_imported_module_mismatch")
    return amendment


def history(records, policy_pin):
    """Validate historical provenance independently of the current runtime root."""
    latest_pin, latest = None, None
    last_wall_ns = 0
    validated = {}
    for at_ns, reference in sorted(records, key=lambda item: item[0]):
        source.integer(at_ns, "implementation_history_wall_ns")
        if reference is None:
            if latest_pin is not None:
                raise ValueError("implementation_amendment_missing_from_history")
        else:
            key = (reference["path"], reference["sha256"], reference["bytes"])
            if key not in validated:
                validated[key] = validate(reference, policy_pin)
            amendment = validated[key]
            if at_ns < amendment["effective_at_ns"]:
                raise ValueError("implementation_history_before_effective_time")
            if reference != latest_pin:
                if amendment["effective_at_ns"] <= last_wall_ns:
                    raise ValueError("implementation_amendment_chronology_rollback")
                latest_pin, latest = reference, amendment
        last_wall_ns = at_ns
    return latest_pin, latest, last_wall_ns


def require_write(active_pin, active, latest_pin, latest, last_wall_ns, at_ns):
    source.integer(at_ns, "implementation_write_wall_ns")
    if at_ns < last_wall_ns:
        raise ValueError("implementation_write_clock_regressed")
    if active_pin is None:
        if latest_pin is not None:
            raise ValueError("implementation_amendment_required_for_write")
        return
    if at_ns < active["effective_at_ns"]:
        raise ValueError("implementation_amendment_not_effective")
    if active_pin != latest_pin and active["effective_at_ns"] <= last_wall_ns:
        raise ValueError("implementation_amendment_chronology_rollback")
    if latest is not None and active_pin != latest_pin and active["effective_at_ns"] <= latest["effective_at_ns"]:
        raise ValueError("implementation_amendment_chronology_rollback")

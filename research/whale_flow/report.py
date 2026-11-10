"""Read the observer's atomic checkpoint without locking or modifying it."""
import argparse
from datetime import datetime, timezone
import json
from pathlib import Path
import time


def report(path):
    state = json.loads(path.read_text())["payload"]
    now = time.time()
    summary = state["summary"]
    return {
        "mode": state["mode"], "observer_revision": state["observer_revision"],
        "updated_at_utc": datetime.fromtimestamp(state["updated_at_epoch"], timezone.utc).isoformat(),
        "checkpoint_age_seconds": round(now - state["updated_at_epoch"], 2),
        "snapshot_age_at_checkpoint_seconds": round(state["updated_at_epoch"] - state.get("last_snapshot_received", 0), 2),
        "tracked_markets": len(state["markets"]), "pending_transactions": len(state["jobs"]),
        "coverage": state["coverage"], "collection_counts": state["counts"],
        "last_errors": state["last_errors"], "study_counters": summary["counters"],
        "pending_entries": summary["pending_entries"],
        "pending_endpoints": summary["pending_endpoints"], "policy": summary["policy"],
        "metrics": [m for m in summary["metrics"] if m.get("chronological_block_epoch") is None],
        "interpretation": summary["interpretation"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data/whale-research"))
    args = parser.parse_args()
    print(json.dumps(report(args.data_dir / "whale-checkpoint.json"), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()

"""Read the observer's atomic policy-panel checkpoint without modifying it."""
import argparse
import json
from pathlib import Path


def report(path):
    checkpoint = json.loads(Path(path).read_text())["payload"]
    summary = checkpoint.get("policy_panel_summary")
    if summary is None:
        return {"enabled": False, "reason": "policy_panel_checkpoint_unavailable"}
    return {"enabled": True, **summary}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--data-dir", type=Path, default=Path("data/whale-research"))
    args = parser.parse_args()
    print(json.dumps(report(args.data_dir / "whale-checkpoint.json"), indent=2, allow_nan=False))


if __name__ == "__main__":
    main()

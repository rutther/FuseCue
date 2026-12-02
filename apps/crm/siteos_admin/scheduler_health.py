"""Check the scheduler's last atomic heartbeat without starting Django."""
import json
import time
from pathlib import Path


def heartbeat_healthy(path):
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
        return (
            state["state"] in ("running", "paused")
            and 0 <= time.time() - state["updated_at"] < 120
        )
    except (OSError, ValueError, TypeError, KeyError):
        return False


if __name__ == "__main__":
    path = Path(__file__).resolve().parents[1] / ".runtime" / "scheduler.json"
    raise SystemExit(0 if heartbeat_healthy(path) else "Scheduler heartbeat missing, stale or stopped.")

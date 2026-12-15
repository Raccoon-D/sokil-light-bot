"""Plan serialized Actions runs and save their shared state without Telegram credentials."""

import json
import os
from pathlib import Path
import subprocess
import time


STATE_PATHS = ("state.json", "subscribers.enc")
CHECK_INTERVAL = 15 * 60
# If the next slot is close, prepare the browser and wait out the remainder.
PREPARE_AHEAD = 2 * 60


def seconds_until_check(state, now):
    if os.getenv("FORCE_CHECK") == "1":
        return 0
    last = state.get("last_check_started_at")
    return 0 if last is None else max(0, last + CHECK_INTERVAL - now)


def plan_run(state, now):
    if seconds_until_check(state, now) > PREPARE_AHEAD:
        return "commands"
    return "full"


class StateConflict(RuntimeError):
    pass


def _git(*args, check=True):
    return subprocess.run(["git", *args], check=check, text=True, stdout=subprocess.PIPE)


def publish():
    """Fast-forward only. Replay a state commit over unrelated code changes."""
    if os.getenv("BOT_SYNC_STATE") != "1":
        return
    if not all(Path(path).is_file() for path in STATE_PATHS):
        raise StateConflict("Missing bot state file")
    _git("add", "--", *STATE_PATHS)
    if _git("diff", "--cached", "--quiet", "--", *STATE_PATHS, check=False).returncode == 0:
        return
    base = _git("rev-parse", "HEAD").stdout.strip()
    _git("commit", "-m", "Save shared bot state [skip ci]", "--", *STATE_PATHS)
    for attempt in range(3):
        if _git("push", "origin", "HEAD:refs/heads/main", check=False).returncode == 0:
            return
        time.sleep(2 ** attempt)
        if _git("fetch", "--no-tags", "origin", "main", check=False).returncode:
            continue
        tip = _git("rev-parse", "FETCH_HEAD").stdout.strip()
        if tip == _git("rev-parse", "HEAD").stdout.strip():
            return  # The push worked but its acknowledgement was lost.
        if tip == base:
            continue
        if _git("diff", "--quiet", base, tip, "--", *STATE_PATHS, check=False).returncode:
            raise StateConflict("Another writer changed bot state. Refusing to overwrite it.")
        _git("rebase", "--onto", tip, base)
        base = tip
    raise StateConflict("Failed to publish the bot state after three attempts")


if __name__ == "__main__":
    state = json.loads(Path("state.json").read_text(encoding="utf-8"))
    mode = plan_run(state, int(time.time()))
    print(f"Bot run mode: {mode}")
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"mode={mode}", file=output)

"""Persistence for the two serialized Actions jobs. No Telegram credentials needed."""

import os
from pathlib import Path
import subprocess
import time


STATE_PATHS = ("state.json", "subscribers.enc")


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

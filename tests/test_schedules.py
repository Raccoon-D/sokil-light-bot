import os
from pathlib import Path
import re
import unittest
from unittest.mock import patch

from action_state import plan_run, seconds_until_check


WORKFLOWS = Path(__file__).resolve().parents[1] / ".github" / "workflows"


class ScheduleTests(unittest.TestCase):
    def test_twenty_hourly_slots_use_the_same_worker(self):
        minutes = []
        files = sorted(WORKFLOWS.glob("check_outages*.yml"))
        self.assertEqual(len(files), 20)
        for path in files:
            workflow = path.read_text(encoding="utf-8")
            cron = re.findall(r'- cron: "(\d+) \* \* \* \*"', workflow)
            self.assertEqual(len(cron), 1, path.name)
            minutes.append(int(cron[0]))
            if path.name == "check_outages.yml":
                self.assertIn("group: energy-bot-shared-state", workflow)
                self.assertIn("ref: main", workflow)
                self.assertIn("BOT_COMMANDS_ONLY=1", workflow)
            else:
                self.assertIn("uses: ./.github/workflows/check_outages.yml", workflow)
                self.assertNotIn("runs-on:", workflow)
        self.assertEqual(sorted(minutes), list(range(0, 60, 3)))

    @patch.dict(os.environ, FORCE_CHECK="0")
    def test_late_and_clustered_starts(self):
        state = {}
        self.assertEqual(plan_run(state, 10000), "full")
        state["last_check_started_at"] = 10000
        for elapsed in (1, 180, 240, 360, 600, 779):
            self.assertEqual(plan_run(state, 10000 + elapsed), "commands")
        self.assertEqual(plan_run(state, 10780), "full")
        self.assertEqual(seconds_until_check(state, 10780), 120)
        self.assertEqual(seconds_until_check(state, 10899), 1)
        self.assertEqual(seconds_until_check(state, 10900), 0)
        self.assertEqual(plan_run(state, 18000), "full")

    @patch.dict(os.environ, FORCE_CHECK="1")
    def test_explicit_manual_check_can_start_early(self):
        state = {"last_check_started_at": 10000}
        self.assertEqual(plan_run(state, 10100), "full")
        self.assertEqual(seconds_until_check(state, 10100), 0)

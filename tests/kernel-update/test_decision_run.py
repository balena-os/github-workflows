"""Tests for the decision run, through its interface.

The BitBake parse and the pin check are the two seams. The parse replays
recorded output, and the pin check writes the recipe files for real, so
only the network and BitBake itself are absent.
"""

import contextlib
import io
import json
import shutil
import subprocess
import sys
from pathlib import Path

from test_library import FIXTURES, SCRIPTS, SHA_NEW, SHA_OLD, Temp, git

import decision_run  # noqa: E402  (test_library puts the scripts on the path)
import recipe  # noqa: E402
from pin_check import Checked  # noqa: E402

FLEET = FIXTURES / "fleet/yocto-machine-meta"
RECORDS = [json.loads(line) for line in (FLEET / "bitbake.jsonl").read_text().splitlines()]
PIN_ID = "linux-yocto-6.18"
BASE_SHA = "a" * 40


def after_write(records):
    """The records BitBake gives once the recipe holds the new pin."""
    return json.loads(json.dumps(records).replace(SHA_OLD, SHA_NEW).replace("6.18.65", "6.18.66"))


def outcome_of(pin, outcome):
    return {"id": pin["id"], "outcome": outcome, "step": "step", "reason": "reason"}


class DecisionRun(Temp):
    def setUp(self):
        super().setUp()
        self.device = self.work / "device"
        shutil.copytree(FLEET / "layers", self.device / "layers")
        git(self.work, "init", "-q", str(self.device))
        git(self.device, "add", "-A")
        git(self.device, "commit", "-q", "-m", "fixture")
        self.out = self.work / "out"
        self.parses = [RECORDS, after_write(RECORDS)]
        self.parsed_machines = []

    def parse(self, device, work, machines=()):
        self.parsed_machines.append(list(machines))
        records = self.parses.pop(0)
        if isinstance(records, Exception):
            raise records
        return records

    def write(self, pin, device):
        edits = recipe.apply(device, pin, SHA_NEW, "6.18.66", pin["meta"]["sha"])
        update = {"id": pin["id"], "edits": edits}
        return Checked(outcome_of(pin, "would-update"), update, SHA_NEW)

    def decide(self, check=None):
        self.log = io.StringIO()
        with contextlib.redirect_stdout(self.log):
            decision_run.run(
                self.device, "o/r", "master", BASE_SHA, self.out, parse=self.parse, check=check or self.write
            )
        self.outcomes = [json.loads(line) for line in (self.out / "outcomes.jsonl").read_text().splitlines()]
        return json.loads((self.out / "decision.json").read_text())

    def ending(self, outcome):
        return lambda pin, device: Checked(outcome_of(pin, outcome))


class TestFinishedRun(DecisionRun):
    def test_a_verified_update_reaches_the_decision(self):
        decision = self.decide()
        updates = decision.pop("updates")
        self.assertEqual(
            decision,
            {"schema": 1, "repository": "o/r", "base_branch": "master", "base_sha": BASE_SHA, "conclusive": True},
        )
        self.assertEqual([update["id"] for update in updates], [PIN_ID])
        self.assertEqual([outcome["outcome"] for outcome in self.outcomes], ["would-update"])

    def test_the_second_parse_reads_only_the_machines_that_moved(self):
        self.decide()
        self.assertEqual(self.parsed_machines, [[], ["generic-aarch64", "generic-amd64"]])

    def test_a_pin_that_did_not_move_needs_no_second_parse(self):
        decision = self.decide(self.ending("no-change"))
        self.assertEqual((decision["conclusive"], decision["updates"]), (True, []))
        self.assertEqual(len(self.parsed_machines), 1)

    def test_an_undecided_pin_is_not_conclusive(self):
        for outcome in ("inconclusive", "failed"):
            with self.subTest(outcome):
                self.parses = [RECORDS]
                self.assertFalse(self.decide(self.ending(outcome))["conclusive"])

    def test_a_stopped_pin_stays_conclusive_and_warns(self):
        stopped = json.loads(json.dumps(RECORDS).replace(SHA_OLD, "AUTOINC"))
        self.parses = [stopped]
        decision = self.decide()
        self.assertEqual((decision["conclusive"], decision["updates"]), (True, []))
        self.assertIn("::warning::", self.log.getvalue())

    def test_a_machine_that_does_not_parse_is_not_conclusive(self):
        self.parses = [RECORDS + [{"machine": "other", "error": "ParseError: x\ny"}], after_write(RECORDS)]
        self.assertFalse(self.decide()["conclusive"])
        # A raw newline would end the annotation early.
        self.assertIn("ParseError: x%0Ay", self.log.getvalue())

    def test_no_record_at_all_is_not_conclusive(self):
        self.parses = [[]]
        self.assertFalse(self.decide()["conclusive"])

    def test_a_pin_check_that_crashes_is_a_failed_pin(self):
        def crash(pin, device):
            raise RuntimeError("boom")

        with contextlib.redirect_stderr(io.StringIO()):
            decision = self.decide(crash)
        self.assertEqual((decision["conclusive"], decision["updates"]), (False, []))
        self.assertIn("boom", self.outcomes[0]["reason"])

    def test_a_failed_outcome_is_an_error_annotation(self):
        self.decide(self.ending("failed"))
        self.assertIn(f"::error::{PIN_ID}: step: reason", self.log.getvalue())

    def test_the_summary_names_the_pin_and_the_base(self):
        self.decide()
        summary = (self.out / "summary.md").read_text()
        self.assertIn(f"| `{PIN_ID}` | would-update |", summary)
        self.assertIn(f"- base: `master` at `{BASE_SHA}`", summary)


class TestVerify(DecisionRun):
    def test_a_stale_machine_drops_the_update(self):
        stale = after_write(RECORDS)
        stale[0] = RECORDS[0]
        self.parses = [RECORDS, stale]
        decision = self.decide()
        self.assertEqual((decision["conclusive"], decision["updates"]), (False, []))
        self.assertEqual([outcome["step"] for outcome in self.outcomes if outcome["id"] == PIN_ID], ["step 7 verify"])
        self.assertIn(RECORDS[0]["machine"], self.outcomes[0]["reason"])

    def test_a_machine_that_stops_parsing_drops_the_update(self):
        broken = after_write(RECORDS)
        broken[0] = {"machine": RECORDS[0]["machine"], "error": "ParseError"}
        self.parses = [RECORDS, broken]
        decision = self.decide()
        self.assertEqual((decision["conclusive"], decision["updates"]), (False, []))

    def test_a_change_outside_the_write_targets_drops_every_update(self):
        (self.device / "README.md").write_text("one\n")
        git(self.device, "add", "README.md")
        git(self.device, "commit", "-q", "-m", "readme")

        def stray(pin, device):
            (device / "README.md").write_text("two\n")
            return self.write(pin, device)

        decision = self.decide(stray)
        self.assertEqual((decision["conclusive"], decision["updates"]), (False, []))
        self.assertIn("README.md", self.outcomes[-1]["reason"])


class TestUnfinishedRun(DecisionRun):
    """A run that does not finish has no decision, not even an old one."""

    def assert_no_decision(self):
        self.out.mkdir()
        (self.out / "decision.json").write_text("{}")
        with self.assertRaises(RuntimeError):
            self.decide()
        self.assertFalse((self.out / "decision.json").exists())

    def test_the_first_parse_crashes(self):
        self.parses = [RuntimeError("bitbake")]
        self.assert_no_decision()

    def test_the_second_parse_crashes(self):
        self.parses = [RECORDS, RuntimeError("bitbake")]
        self.assert_no_decision()

    def test_the_command_fails_without_a_decision(self):
        """The real BitBake adapter: this checkout names no machine."""
        done = subprocess.run(
            [sys.executable, SCRIPTS / "decision_run.py", self.device, "o/r", "master", BASE_SHA, self.out],
            capture_output=True,
            text=True,
        )
        self.assertNotEqual(done.returncode, 0)
        self.assertIn("no machine in", done.stderr)
        self.assertFalse((self.out / "decision.json").exists())

"""Replay recorded BitBake output of the fleet against its recipe files."""

import contextlib
import csv
import io
import json
import re
import shutil
import subprocess

from test_library import FIXTURES, Temp, git

import discover
import recipe

FLEET = FIXTURES / "fleet"
PATTERNS = sorted(path.parent.name for path in FLEET.glob("*/bitbake.jsonl"))


def json_lines(path):
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


class Fleet(Temp):
    def repo(self, pattern):
        repo = self.work / pattern
        repo.mkdir()
        if (FLEET / pattern / "layers").is_dir():
            shutil.copytree(FLEET / pattern / "layers", repo / "layers")
        git(self.work, "init", "-q", str(repo))
        self.commit(repo)
        return repo

    def commit(self, repo):
        git(repo, "add", "-A")
        git(repo, "commit", "-q", "--allow-empty", "-m", "fixture")

    def diff(self, repo, *args):
        return subprocess.run(
            ["git", "-C", repo, "diff", *args], check=True, capture_output=True, text=True
        ).stdout.splitlines()


class TestFleet(Fleet):
    def test_the_pins_and_the_stops(self):
        for pattern in PATTERNS:
            with self.subTest(pattern):
                pins, stops = discover.discover(self.repo(pattern), json_lines(FLEET / pattern / "bitbake.jsonl"))
                self.assertEqual(pins, json.loads((FLEET / pattern / "expected-pins.json").read_text()))
                self.assertEqual(stops, json_lines(FLEET / pattern / "expected-stops.jsonl"))

    def test_every_pin_writes_its_targets_and_nothing_else(self):
        replayed = 0
        for pattern in PATTERNS:
            repo = self.repo(pattern)
            for pin in json.loads((FLEET / pattern / "expected-pins.json").read_text()):
                with self.subTest(pattern, pin=pin["id"]):
                    base, sublevel = pin["version"].rsplit(".", 1)
                    with contextlib.redirect_stdout(io.StringIO()):
                        edits = recipe.apply(repo, pin, "1" * 40, f"{base}.{int(sublevel) + 1}", "2" * 40)
                    added = [line for line in self.diff(repo, "-U0") if re.match(r"\+[^+]", line)]
                    self.assertEqual(len(edits), len(added))
                    self.assertEqual(self.diff(repo, "--name-only"), recipe.pin_targets(pin))
                    git(repo, "checkout", "-q", "--", ".")
                    replayed += 1
        self.assertGreater(replayed, 0)

    def test_the_index_lists_every_fixture(self):
        with open(FLEET / "index.tsv", newline="") as index:
            rows = list(csv.DictReader(index, delimiter="\t"))
        self.assertEqual({row["pattern"] for row in rows}, {path.name for path in FLEET.glob("[!.]*") if path.is_dir()})
        for row in rows:
            # An empty path means the pin sits in a submodule.
            if row["fixture"] == "y" and row["path"]:
                self.assertTrue((FLEET / row["pattern"] / row["path"]).is_file(), row["path"])


class TestDiscoverRules(Fleet):
    """The rules no fleet pattern reaches."""

    INCLUDE = "layers/meta-balena-generic/conf/machine/include/generic.inc"

    def setUp(self):
        super().setUp()
        self.device = self.repo("yocto-machine-meta")
        # A tracked machine include, outside the write target pattern.
        include = self.device / self.INCLUDE
        include.parent.mkdir(parents=True)
        include.write_text('LINUX_VERSION:pn-linux-yocto = "6.18.65"\n')
        self.commit(self.device)
        self.records = json_lines(FLEET / "yocto-machine-meta/bitbake.jsonl")

    def reasons(self, **options):
        _, stops = discover.discover(self.device, self.records, **options)
        return " ".join(stop["reason"] for stop in stops)

    def test_a_machine_that_does_not_parse(self):
        self.records = [{"machine": "x", "error": "BBHandledException: x"}]
        self.assertIn("BitBake could not parse the machine", self.reasons())

    def test_autorev(self):
        for record in self.records:
            record["values"]["SRCREV_machine"] = "AUTOINC"
        self.assertIn("follows AUTOREV", self.reasons())

    def test_a_sha_no_file_holds(self):
        for record in self.records:
            record["holders"]["SRCREV_machine"] = []
        self.assertIn("no file holds SRCREV_machine", self.reasons())

    def test_a_holder_outside_the_write_targets(self):
        self.assertIn("outside the write target pattern", self.reasons(pattern=re.compile("^layers/other/")))

    def test_a_version_holder_outside_the_write_targets(self):
        for record in self.records:
            record["holders"]["LINUX_VERSION"] = [self.INCLUDE]
        self.assertIn("holds LINUX_VERSION but is outside the write target pattern", self.reasons())

    def test_machines_that_disagree_on_the_version(self):
        self.records[-1]["values"]["LINUX_VERSION"] = "6.18.64"
        self.assertIn("disagree on LINUX_VERSION", self.reasons())

    def test_a_pin_only_a_submodule_holds(self):
        for record in self.records:
            record["holders"]["SRCREV_machine"] = ["layers/poky/meta/recipes-kernel/linux/linux-yocto_6.18.bb"]
        _, stops = discover.discover(self.device, self.records)
        self.assertEqual({stop["outcome"] for stop in stops}, {"not-owned"})

    def test_two_pins_that_share_an_id(self):
        others = json.loads(json.dumps(self.records))
        for record in others:
            record["machine"] += "-b"
            record["values"]["SRCREV_machine"] = "3" * 40
            record["holders"]["SRCREV_machine"] = [record["recipe"]]
        self.records += others
        self.assertIn("two pins share the id linux-yocto-6.18", self.reasons())

    def test_only_the_owned_bootloader_version_moved(self):
        pattern = "srcuri-vars-sha-in-two-files"
        records = json_lines(FLEET / pattern / "bitbake.jsonl")
        for record in records:
            if record["role"] == "bootloader":
                record["values"]["LINUX_VERSION"] = "6.6.4"
        pins, stops = discover.discover(self.repo(pattern), records)
        self.assertEqual(
            [(pin["roles"], [target["version"] for target in pin["version_targets"]]) for pin in pins],
            [(["bootloader", "kernel"], ["6.6.4"])],
        )
        self.assertEqual(stops, [])

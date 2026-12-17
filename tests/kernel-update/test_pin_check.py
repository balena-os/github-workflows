"""Tests for the pin check, through its interface, with an in-memory host."""

import contextlib
import io

from test_library import GENERIC, META_NEW, PIN, RECIPE_PATH, SHA_NEW, SHA_OLD, Temp

import pin_check
import upstream

META_OLD = PIN["meta"]["sha"]


class Host:
    """Versions and ancestry by commit. An exception as a value is raised."""

    def __init__(self, versions, ancestry):
        self.versions, self.answers = versions, ancestry

    def version(self, sha):
        return self.reply(self.versions.get(sha))

    def ancestry(self, old, new):
        return self.reply(self.answers.get(old, "ok"))

    def compare_url(self, old, new):
        return f"https://compare/{old}/{new}"

    def reply(self, value):
        if isinstance(value, Exception):
            raise value
        return value


class TestPinCheck(Temp):
    def setUp(self):
        super().setUp()
        self.device = self.work / "device"
        self.recipe = self.device / RECIPE_PATH
        self.recipe.parent.mkdir(parents=True)
        self.recipe.write_bytes(GENERIC.read_bytes())
        self.versions = {SHA_OLD: "6.18.65", SHA_NEW: "6.18.66"}
        self.ancestry = {}
        self.heads = {PIN["uri"]: SHA_NEW, PIN["meta"]["uri"]: META_NEW}
        self.unknown = ()

    def check(self, pin=PIN):
        host = Host(self.versions, self.ancestry)

        def head_of(uri, branch):
            return host.reply(self.heads[uri])

        self.log = io.StringIO()
        with contextlib.redirect_stdout(self.log):
            return pin_check.check(pin, self.device, lambda uri: None if uri in self.unknown else host, head_of)

    def assert_ends(self, outcome, step, reason, pin=PIN):
        checked = self.check(pin)
        self.assertEqual((checked.outcome["outcome"], checked.outcome["step"]), (outcome, step))
        self.assertIn(reason, checked.outcome["reason"])
        self.assertEqual((checked.update, checked.new_sha), (None, None))

    def test_a_newer_head_moves_the_pin(self):
        checked = self.check()
        self.assertEqual(
            checked.outcome,
            {
                "id": PIN["id"],
                "outcome": "would-update",
                "step": "step 6 edits",
                "reason": f"would move 6.18.65 to 6.18.66 at {SHA_NEW}",
            },
        )
        edits = checked.update.pop("edits")
        self.assertEqual(
            checked.update,
            {
                "id": PIN["id"],
                "old_version": "6.18.65",
                "new_version": "6.18.66",
                "compare_url": f"https://compare/{SHA_OLD}/{SHA_NEW}",
            },
        )
        self.assertEqual({edit["kind"] for edit in edits}, {"kernel", "meta", "version"})
        self.assertEqual(checked.new_sha, SHA_NEW)
        self.assertIn(META_NEW, self.recipe.read_text())
        self.assertIn("kept qemuppc", self.log.getvalue())

    def test_a_pin_without_metadata_moves(self):
        checked = self.check({**PIN, "meta": None})
        self.assertEqual({edit["kind"] for edit in checked.update["edits"]}, {"kernel", "version"})

    def test_metadata_at_its_head_needs_no_ancestry(self):
        self.heads[PIN["meta"]["uri"]] = META_OLD
        self.ancestry = {META_OLD: "gone"}
        self.assertEqual(self.check().outcome["outcome"], "would-update")

    def test_a_host_we_do_not_know_stops_the_pin(self):
        self.unknown = (PIN["uri"],)
        self.assert_ends("stopped", "step 2 head", "no fetch strategy for this host")
        self.unknown = (PIN["meta"]["uri"],)
        self.assert_ends("stopped", "step 2 head", "no fetch strategy for the kernel metadata host")

    def test_the_head_lookup(self):
        for uri in (PIN["uri"], PIN["meta"]["uri"]):
            with self.subTest(uri):
                kept = self.heads[uri]
                self.heads[uri] = upstream.Outage("git ls-remote failed")
                self.assert_ends("inconclusive", "step 2 head", "the next run retries")
                self.heads[uri] = None
                self.assert_ends("failed", "step 2 head", "is not on")
                self.heads[uri] = kept

    def test_a_pin_at_the_head_does_not_change(self):
        self.heads = {PIN["uri"]: SHA_OLD}
        self.assert_ends("no-change", "step 2 head", "already at the head")

    def test_a_head_that_is_no_object_name(self):
        self.heads[PIN["uri"]] = "../x"
        self.assert_ends("failed", "step 3 version", "not a 40 digit object name")
        self.heads = {PIN["uri"]: SHA_NEW, PIN["meta"]["uri"]: "../x"}
        self.assert_ends("failed", "step 2 head", "not a 40 digit object name")

    def test_a_makefile_without_a_version(self):
        self.versions = {SHA_OLD: "6.18.65"}
        self.assert_ends("failed", "step 3 version", "at the head")
        self.versions = {SHA_NEW: "6.18.66"}
        self.assert_ends("failed", "step 3 version", f"at the pin {SHA_OLD}")

    def test_a_host_that_does_not_return_the_makefile(self):
        for sha in (SHA_NEW, SHA_OLD):
            with self.subTest(sha):
                kept = self.versions[sha]
                self.versions[sha] = upstream.Outage("makefile-503")
                self.assert_ends("inconclusive", "step 3 version", "the next run retries")
                self.versions[sha] = kept

    def test_the_comparison(self):
        for version, outcome, step in (
            ("6.18.65", "no-change", "step 4 comparison"),
            ("6.18.64", "failed", "step 4 comparison"),
            ("6.18.9", "failed", "step 4 comparison"),
            ("6.19.0", "failed", "step 5 base version"),
        ):
            with self.subTest(version):
                self.versions[SHA_NEW] = version
                self.assert_ends(outcome, step, version)

    def test_the_ancestry(self):
        for sha, what in ((SHA_OLD, "kernel:"), (META_OLD, "kernel metadata:")):
            for answer, outcome, reason in (
                ("gone", "failed", "not on the host any more"),
                ("rewritten", "failed", "a rebase or a force push"),
                (upstream.Outage("inconclusive-probe"), "inconclusive", "undetermined (inconclusive-probe)"),
            ):
                with self.subTest(what=what, answer=answer):
                    self.ancestry = {sha: answer}
                    self.assert_ends(outcome, "step 5 ancestry", reason)
                    self.assertIn(what, self.check().outcome["reason"])
        self.assertEqual(self.recipe.read_bytes(), GENERIC.read_bytes())

    def test_a_file_that_no_longer_holds_the_pin(self):
        self.recipe.write_text("# empty\n")
        self.assert_ends("failed", "step 6 write", "no longer holds")

    def test_a_pattern_that_fits_a_second_line(self):
        self.recipe.write_text(self.recipe.read_text() + f'SRCREV_machine ?= "{SHA_OLD}"\n')
        self.assert_ends("failed", "step 6 edits", "it must fit one")


class TestVersionKey(Temp):
    def test_the_order(self):
        key = pin_check.version_key
        for high, low in (("6.18.66", "6.18.65"), ("6.18.65", "6.18.9"), ("6.19", "6.18.65"), ("6.18.1", "6.18"), ("6.18.08", "6.18.7")):
            with self.subTest(high):
                self.assertGreater(key(high), key(low))
        self.assertEqual(key("6.18"), key("6.18.0"))

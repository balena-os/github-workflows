"""Tests for the parsers of discover.py and the writers of recipe.py."""

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
SCRIPTS = ROOT / "scripts/kernel-update"
sys.path.insert(0, str(SCRIPTS))

import discover  # noqa: E402  (the path must be set first)
import recipe  # noqa: E402

FIXTURES = HERE / "fixtures"
GENERIC = FIXTURES / "fleet/yocto-machine-meta/layers/meta-balena-generic/recipes-kernel/linux/linux-yocto_6.18.bb"
RECIPE_PATH = "layers/meta-balena-generic/recipes-kernel/linux/linux-yocto_6.18.bb"

SHA_OLD = "e280c895274949f8e71b2fb1b738158597e1bfb7"
SHA_NEW = "9f3c1d4a7b2e5086c1f4a93b7d6e5f2a8c0b1d34"
SHA_DEV = "4700e3adf3b24b39dd4929e9c6d62811ba3ccea8"
META_SHA = "b8749a29aeeda8c68874c58fbc0f2df39d8c9e98"
BASE_BRANCH = "v6.18/standard/base"

# balena-generic SRC_URI as BitBake expands it.
MACHINE_ENTRY = "git://git.yoctoproject.org/linux-yocto.git;name=machine;branch=v6.18/standard/base;protocol=https"
META_ENTRY = "git://git.yoctoproject.org/yocto-kernel-cache;type=kmeta;name=meta;branch=yocto-6.18;destsuffix=kernel-meta;protocol=https"
SRC_URI = " ".join(
    [
        MACHINE_ENTRY,
        META_ENTRY,
        "file://defconfig;sha256sum=b3bd4d2b6a45d94603890880c0941bb554a429336bf8c088993602c126c3e137",
        "file://0001-cinterion-mbim.patch;sha256sum=ed6fb66934cf9f1117efab8887ef67f0fb73286301a84430550700e9d57fd102",
    ]
)


PIN = json.loads((FIXTURES / "fleet/yocto-machine-meta/expected-pins.json").read_text())[0]
META_NEW = "2" * 40


def git(repo, *args):
    subprocess.run(
        [
            "git",
            "-c", "user.email=kernel-update@example.invalid",
            "-c", "user.name=kernel-update",
            "-c", "commit.gpgsign=false",
            "-c", "init.defaultBranch=main",
            "-c", "protocol.file.allow=always",
            "-C", str(repo),
            *args,
        ],
        check=True,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )


class Temp(unittest.TestCase):
    def setUp(self):
        self.work = Path(tempfile.mkdtemp(prefix="ku-tests."))
        self.addCleanup(subprocess.run, ["rm", "-rf", str(self.work)])

    def copy(self, source, name="x.bb"):
        target = self.work / name
        target.write_bytes(Path(source).read_bytes())
        return target

    def text(self, path):
        return Path(path).read_text()


class TestSrcUri(unittest.TestCase):
    def test_pick_finds_the_named_entries(self):
        self.assertEqual(discover.srcuri_pick(SRC_URI, "machine"), MACHINE_ENTRY)
        self.assertEqual(discover.srcuri_pick(SRC_URI, "meta"), META_ENTRY)

    def test_pick_finds_the_unnamed_git_entry(self):
        noname = (FIXTURES / "src-uri-noname.txt").read_text()
        self.assertEqual(
            discover.srcuri_pick(noname, ""),
            "git://github.com/raspberrypi/linux.git;branch=rpi-6.18.y;protocol=https",
        )

    def test_pick_refuses_an_unknown_name(self):
        self.assertIsNone(discover.srcuri_pick(SRC_URI, "nosuch"))

    def test_pick_refuses_a_uri_whose_git_entries_are_all_named(self):
        self.assertIsNone(discover.srcuri_pick(SRC_URI, ""))

    def test_uri_param_reads_a_value(self):
        self.assertEqual(discover.uri_param(MACHINE_ENTRY, "branch"), BASE_BRANCH)
        self.assertEqual(discover.uri_param(MACHINE_ENTRY, "protocol"), "https")
        self.assertEqual(discover.uri_param(META_ENTRY, "destsuffix"), "kernel-meta")

    def test_uri_param_is_empty_for_an_absent_key(self):
        self.assertEqual(discover.uri_param(MACHINE_ENTRY, "destsuffix"), "")

    def test_uri_param_does_not_match_a_key_suffix(self):
        self.assertEqual(discover.uri_param(META_ENTRY, "suffix"), "")

    def test_uri_param_keeps_a_value_with_spaces(self):
        self.assertEqual(discover.uri_param("file://x;note=two words;b=1", "note"), "two words")

    def test_git_url_honours_the_protocol_parameter(self):
        self.assertEqual(discover.git_url(MACHINE_ENTRY), "https://git.yoctoproject.org/linux-yocto.git")
        self.assertEqual(discover.git_url(META_ENTRY), "https://git.yoctoproject.org/yocto-kernel-cache")

    def test_git_url_strips_parameters_from_a_file_entry(self):
        self.assertEqual(discover.git_url("file://defconfig;sha256sum=b3bd"), "file://defconfig")

    def test_git_url_leaves_an_https_entry_alone(self):
        entry = "https://github.com/raspberrypi/linux.git;branch=rpi-6.18.y;protocol=https"
        self.assertEqual(discover.git_url(entry), "https://github.com/raspberrypi/linux.git")

    def test_git_url_keeps_git_without_a_protocol_parameter(self):
        self.assertEqual(discover.git_url("git://git.example.org/x.git;name=machine"), "git://git.example.org/x.git")


class TestOwned(Temp):
    def setUp(self):
        super().setUp()
        sub, super_ = self.work / "sub", self.work / "super"
        (super_ / RECIPE_PATH).parent.mkdir(parents=True)
        sub.mkdir()
        git(self.work, "init", "-q", str(sub))
        (sub / "sub-recipe.bb").write_text(f'SRCREV_machine ?= "{SHA_OLD}"\n')
        git(sub, "add", "sub-recipe.bb")
        git(sub, "commit", "-q", "-m", "sub recipe")
        git(self.work, "init", "-q", str(super_))
        (super_ / RECIPE_PATH).write_bytes(GENERIC.read_bytes())
        (super_ / ".gitignore").write_text("ignored.bb\n")
        for name in ("ignored.bb", "untracked.bb"):
            (super_ / name).write_text(f'SRCREV_machine ?= "{SHA_OLD}"\n')
        git(super_, "add", ".gitignore", "layers")
        git(super_, "commit", "-q", "-m", "kernel recipe")
        git(super_, "submodule", "add", "-q", str(sub), "sub")
        git(super_, "commit", "-q", "-m", "add submodule")
        self.tracked = discover.tracked_files(super_)

    def test_it_keeps_a_file_the_superproject_tracks(self):
        self.assertEqual(discover.owned(self.tracked, [RECIPE_PATH]), [RECIPE_PATH])

    def test_it_drops_a_file_inside_a_submodule(self):
        self.assertEqual(discover.owned(self.tracked, ["sub/sub-recipe.bb"]), [])

    def test_it_drops_an_untracked_file(self):
        self.assertEqual(discover.owned(self.tracked, ["untracked.bb"]), [])

    def test_it_drops_an_ignored_file(self):
        self.assertEqual(discover.owned(self.tracked, ["ignored.bb"]), [])

    def test_it_keeps_the_order_of_the_tracked_files(self):
        held = ["sub/sub-recipe.bb", RECIPE_PATH, "untracked.bb"]
        self.assertEqual(discover.owned(self.tracked, held), [RECIPE_PATH])


class TestWriteSha(Temp):
    def test_it_refuses_a_sha_the_file_does_not_hold(self):
        path = self.copy(GENERIC)
        self.assertIsNone(recipe.write_sha(path, SHA_NEW, SHA_OLD))
        self.assertEqual(self.text(path), GENERIC.read_text())

    def test_it_replaces_every_copy(self):
        path = self.copy(GENERIC)
        self.assertEqual(self.text(path).count(SHA_OLD), 8)
        self.assertEqual(recipe.write_sha(path, SHA_OLD, SHA_NEW), 8)
        written = self.text(path)
        self.assertEqual(written.count(SHA_NEW), 8)
        self.assertNotIn(SHA_OLD, written)
        self.assertIn(f'SRCREV_machine ?= "{SHA_NEW}"', written)
        self.assertIn(f'SRCREV_machine:qemux86-64 ?= "{SHA_NEW}"', written)

    def test_it_leaves_the_other_shas_alone(self):
        path = self.copy(GENERIC)
        recipe.write_sha(path, SHA_OLD, SHA_NEW)
        written = self.text(path)
        self.assertIn(f'SRCREV_machine:class-devupstream ?= "{SHA_DEV}"', written)
        self.assertIn(f'SRCREV_meta ?= "{META_SHA}"', written)
        self.assertIn('SRCREV_machine:qemuarm ?= "686646306d57bc71775d237ed8ea9b4ed83d00e9"', written)


class TestWriteSrcrev(Temp):
    def test_it_refuses_a_sha_the_file_does_not_hold(self):
        path = self.copy(GENERIC)
        self.assertIsNone(recipe.write_srcrev(path, SHA_NEW, SHA_OLD, BASE_BRANCH))
        self.assertEqual(self.text(path), GENERIC.read_text())

    def test_it_moves_only_the_pins_on_the_tested_branch(self):
        path = self.copy(GENERIC)
        replaced, skipped = recipe.write_srcrev(path, SHA_OLD, SHA_NEW, BASE_BRANCH)
        self.assertEqual(replaced, 7)
        self.assertEqual(skipped, [("qemuppc", "v6.18/standard/qemuppc")])
        written = self.text(path)
        self.assertEqual(written.count(SHA_NEW), 7)
        self.assertIn(f'SRCREV_machine:qemuppc ?= "{SHA_OLD}"', written)
        self.assertIn(f'SRCREV_machine ?= "{SHA_NEW}"', written)
        self.assertIn(f'SRCREV_machine:qemux86-64 ?= "{SHA_NEW}"', written)
        self.assertIn(f'SRCREV_meta ?= "{META_SHA}"', written)

    def test_it_moves_every_pin_when_the_file_has_no_kbranch(self):
        path = self.copy(FIXTURES / "srcrev-no-kbranch.bb")
        replaced, skipped = recipe.write_srcrev(path, SHA_OLD, SHA_NEW, BASE_BRANCH)
        self.assertEqual((replaced, skipped), (3, []))
        self.assertNotIn(SHA_OLD, self.text(path))

    def test_it_judges_each_override_by_its_own_kbranch(self):
        path = self.copy(FIXTURES / "srcrev-branches.bb")
        replaced, skipped = recipe.write_srcrev(path, SHA_OLD, SHA_NEW, BASE_BRANCH)
        self.assertEqual(replaced, 4)
        self.assertEqual(
            sorted(skipped),
            sorted(
                [
                    ("qemuppc", "v6.18/standard/qemuppc"),
                    ("qemuarm", "${KBRANCH_PREFIX}/arm-versatile-926ejs"),
                    ("class-devupstream", "v6.18/base"),
                ]
            ),
        )
        written = self.text(path)
        self.assertIn(f'SRCREV_machine:qemux86 ?= "{SHA_NEW}"', written)
        self.assertIn(f'SRCREV_meta ?= "{SHA_NEW}"', written)
        self.assertIn(f"# The pinned sha also shows up in this comment: {SHA_NEW}", written)
        self.assertIn(f'SRCREV_machine:qemuarm ?= "{SHA_OLD}"', written)
        self.assertIn(f'SRCREV_machine:class-devupstream ?= "{SHA_OLD}"', written)

    def test_it_moves_nothing_when_no_pin_tracks_the_branch(self):
        path = self.work / "only-ppc.bb"
        path.write_text(f'KBRANCH ?= "v6.18/standard/qemuppc"\nSRCREV_machine ?= "{SHA_OLD}"\n')
        replaced, skipped = recipe.write_srcrev(path, SHA_OLD, SHA_NEW, BASE_BRANCH)
        self.assertEqual(replaced, 0)
        self.assertEqual(skipped, [("(default)", "v6.18/standard/qemuppc")])
        self.assertIn(SHA_OLD, self.text(path))


class TestWriteVersion(Temp):
    def test_it_rewrites_the_assignment(self):
        path = self.copy(GENERIC)
        self.assertEqual(recipe.write_version(path, "6.18.65", "6.18.66"), 1)
        written = self.text(path)
        self.assertIn('LINUX_VERSION ?= "6.18.66"', written)
        self.assertNotIn('"6.18.65"', written)
        self.assertIn('PV = "${LINUX_VERSION}+git"', written)

    def test_it_changes_nothing_when_no_assignment_holds_the_old_version(self):
        path = self.copy(GENERIC)
        self.assertIsNone(recipe.write_version(path, "6.18.99", "6.18.67"))
        self.assertEqual(self.text(path), GENERIC.read_text())

    def test_it_rewrites_assignments_under_any_override(self):
        path = self.work / "versions.bb"
        path.write_text(
            'LINUX_VERSION:qemuppc = "6.18.10"\n'
            'LINUX_VERSION:genericx86-64 = "6.18.65"\n'
            "LINUX_VERSION := '6.18.65'\n"
            '# LINUX_VERSION = "6.18.65" in a comment stays\n'
            'MY_LINUX_VERSION = "6.18.65"\n'
        )
        self.assertEqual(recipe.write_version(path, "6.18.65", "6.18.66"), 2)
        written = self.text(path)
        self.assertIn('LINUX_VERSION:genericx86-64 = "6.18.66"', written)
        self.assertIn("LINUX_VERSION := '6.18.66'", written)
        self.assertIn('LINUX_VERSION:qemuppc = "6.18.10"', written)
        self.assertIn('# LINUX_VERSION = "6.18.65" in a comment stays', written)
        self.assertIn('MY_LINUX_VERSION = "6.18.65"', written)


class TestEdits(Temp):
    def setUp(self):
        super().setUp()
        self.old_line = f'SRCREV_machine ?= "{SHA_OLD}"'
        self.new_line = f'SRCREV_machine ?= "{SHA_NEW}"'

    def edit(self, old, new, old_line, new_line):
        return recipe.edit_line("kernel", "a.bb", old, new, old_line, new_line)

    def test_it_splits_the_line_around_the_value(self):
        self.assertEqual(
            self.edit(SHA_OLD, SHA_NEW, self.old_line, self.new_line),
            {"kind": "kernel", "file": "a.bb", "before": 'SRCREV_machine ?= "', "after": '"', "new": SHA_NEW},
        )

    def test_it_keeps_a_trailing_comment_in_after(self):
        edit = self.edit(SHA_OLD, SHA_NEW, self.old_line + " # pinned", self.new_line + " # pinned")
        self.assertEqual(edit["after"], '" # pinned')

    def test_it_refuses_a_value_the_line_does_not_hold(self):
        self.assertIsNone(self.edit(SHA_DEV, SHA_NEW, self.old_line, self.new_line))

    def test_it_refuses_a_value_that_appears_twice(self):
        old = f'A = "{SHA_OLD}" B = "{SHA_OLD}"'
        new = f'A = "{SHA_NEW}" B = "{SHA_NEW}"'
        self.assertIsNone(self.edit(SHA_OLD, SHA_NEW, old, new))

    def test_it_refuses_a_line_that_changed_elsewhere(self):
        self.assertIsNone(self.edit(SHA_OLD, SHA_NEW, self.old_line, f'SRCREV ?= "{SHA_NEW}"'))

    def write_pair(self):
        before = (
            f'KBRANCH ?= "{BASE_BRANCH}"\n'
            f'SRCREV_machine ?= "{SHA_OLD}"\n'
            f'SRCREV_meta ?= "{SHA_DEV}"\n'
            'LINUX_VERSION ?= "6.18.65"\n'
        )
        after = before.replace(SHA_OLD, SHA_NEW).replace(SHA_DEV, "1" * 40).replace("6.18.65", "6.18.66")
        pairs = [
            {"kind": "kernel", "old": SHA_OLD, "new": SHA_NEW},
            {"kind": "meta", "old": SHA_DEV, "new": "1" * 40},
            {"kind": "version", "old": "6.18.65", "new": "6.18.66"},
        ]
        return before.splitlines(), after.splitlines(), pairs

    def test_it_finds_one_edit_per_changed_line(self):
        before, after, pairs = self.write_pair()
        edits = recipe.edits_for_lines("a.bb", before, after, pairs)
        self.assertEqual(len(edits), 3)
        self.assertEqual(sorted(edit["kind"] for edit in edits), ["kernel", "meta", "version"])
        self.assertEqual([edit["new"] for edit in edits if edit["kind"] == "version"], ["6.18.66"])

    def test_it_refuses_a_file_whose_line_count_changed(self):
        before, after, pairs = self.write_pair()
        after.append('EXTRA = "1"')
        with self.assertRaises(recipe.EditError):
            recipe.edits_for_lines("a.bb", before, after, pairs)


class TestPatternCount(Temp):
    def count(self, path, before, after, kind):
        return recipe.pattern_count(path, before, after, kind)

    def test_it_finds_the_default_srcrev_machine_line_once(self):
        self.assertEqual(self.count(GENERIC, 'SRCREV_machine ?= "', '"', "kernel"), 1)

    def test_it_does_not_count_a_longer_override(self):
        self.assertEqual(self.count(GENERIC, 'SRCREV_machine:qemux86 ?= "', '"', "kernel"), 1)

    def test_it_finds_linux_version_once(self):
        self.assertEqual(self.count(GENERIC, 'LINUX_VERSION ?= "', '"', "version"), 1)

    def test_it_ignores_a_longer_variable_name(self):
        path = self.work / "count.bb"
        path.write_text('MY_LINUX_VERSION = "6.18.65"\nLINUX_VERSION = "6.18.65"\n')
        self.assertEqual(self.count(path, 'LINUX_VERSION = "', '"', "version"), 1)

    def test_it_refuses_a_value_of_the_wrong_shape(self):
        self.assertEqual(self.count(GENERIC, 'KBRANCH ?= "', '"', "kernel"), 0)


if __name__ == "__main__":
    unittest.main()

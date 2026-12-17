#!/usr/bin/env python3
"""Print the kernel pin of each machine as BitBake resolves it.

Usage: bitbake-pins.py <repository> <work directory> [machine...]

With no machine, every machine of the repository device types. The
repository needs its submodules. The parse runs on the host, with no build
container: it reads the metadata and builds nothing.

Prints one JSON line per machine and recipe: the kernel (virtual/kernel)
and, where the layers provide it, the bootloader kernel
(linux-balena-bootloader). A machine that fails to parse prints one line
with "error".

"holders" lists the files that hold each value as a literal: the recipe,
its bbappends and every file it includes. Paths are relative to the
repository. A holder that the repository does not track is in a submodule.
"""

import glob
import json
import locale
import os
import re
import sys

TARGETS = (("kernel", "virtual/kernel"), ("bootloader", "linux-balena-bootloader"))
VALUES = ("SRC_URI", "SRCREV", "SRCREV_machine", "SRCREV_meta", "KBRANCH", "LINUX_VERSION")
HELD = ("SRCREV", "SRCREV_machine", "SRCREV_meta", "LINUX_VERSION")

LOCAL_CONF = """
TMPDIR = "{work}/tmp"
DL_DIR = "{work}/downloads"
SSTATE_DIR = "{work}/sstate"
BB_DISKMON_DIRS = ""
# Sanity checks guard a build, not a parse.
INHERIT:remove = "sanity"
# Tag and AUTOREV sources run git ls-remote while parsing.
HOSTTOOLS:forcevariable = "git python3"
# docker-disk calls docker while parsing. It is no kernel.
BBMASK += "/recipes-containers/docker-disk/"
"""


def fail(message):
    sys.exit(f"bitbake-pins: {message}")


def machines(repo):
    found = set()
    for path in glob.glob(os.path.join(repo, "*.coffee")):
        with open(path) as f:
            found.update(re.findall(r"^\s*machine:\s*['\"]([^'\"]+)['\"]", f.read(), re.MULTILINE))
    return sorted(found)


def configure(repo, work):
    templates = [
        path
        for pattern in ("conf/samples", "conf/templates/default")
        for path in sorted(glob.glob(os.path.join(repo, "layers/meta-balena-*", pattern, "bblayers.conf.sample")))
    ]
    if not templates:
        fail("no bblayers.conf.sample in a meta-balena-* layer")
    conf = os.path.join(work, "conf")
    os.makedirs(conf, exist_ok=True)
    with open(templates[0]) as f:
        layers = f.read().replace("${TOPDIR}/../layers", os.path.join(repo, "layers"))
    with open(os.path.join(conf, "bblayers.conf"), "w") as f:
        f.write(layers)
    with open(os.path.join(os.path.dirname(templates[0]), "local.conf.sample")) as f:
        # A parse never runs these tools, docker among them.
        local = [line for line in f if not line.startswith("HOSTTOOLS")]
    with open(os.path.join(conf, "local.conf"), "w") as f:
        f.writelines(local)
        f.write(LOCAL_CONF.format(work=work))


def find_bitbake(repo):
    # poky holds BitBake up to scarthgap, then it stands alone.
    for path in ("layers/poky/bitbake", "layers/bitbake"):
        if os.path.isdir(os.path.join(repo, path)):
            return os.path.join(repo, path)
    fail("no BitBake in layers/poky/bitbake or layers/bitbake")


def layer_libs(repo):
    found = glob.glob(os.path.join(repo, "layers/*/lib")) + glob.glob(os.path.join(repo, "layers/*/*/lib"))
    return sorted(path for path in found if os.path.isdir(path) and "/bitbake/" not in path)


def rel(repo, path):
    path = os.path.abspath(path)
    return os.path.relpath(path, repo) if path.startswith(repo + os.sep) else path


def holders(repo, files, var, value):
    # Only a literal value can have a holder.
    if not value or "${" in value or value == "INVALID" or not re.fullmatch(r"[\w.+-]+", value):
        return []
    if var == "LINUX_VERSION":
        # Assignments only: versions also appear in branch names.
        pattern = re.compile(
            r"^[ \t]*LINUX_VERSION(:[\w.+-]+)*[ \t]*(\?\?=|\?=|:=|=)[ \t]*[\"']" + re.escape(value) + r"[\"']",
            re.MULTILINE,
        )
    else:
        pattern = re.compile(re.escape(value))
    found = []
    for path in files:
        with open(path, errors="replace") as f:
            if pattern.search(f.read()):
                found.append(rel(repo, path))
    return found


def record(repo, tinfoil, machine, role, target):
    data = tinfoil.parse_recipe(target)
    recipe = data.getVar("FILE")
    files = [recipe, *tinfoil.get_file_appends(recipe), *(data.getVar("BBINCLUDED") or "").split()]
    files = [f for f in dict.fromkeys(files) if re.search(r"\.(bb|bbappend|inc)$", f) and os.path.isfile(f)]
    values = {v: data.getVar(v) or "" for v in VALUES}
    # file:// entries are not pins.
    values["SRC_URI"] = " ".join(e for e in values["SRC_URI"].split() if not e.startswith("file://"))
    return {
        "machine": machine,
        "role": role,
        "recipe": rel(repo, recipe),
        "values": values,
        "holders": {v: holders(repo, files, v, values[v]) for v in HELD},
    }


def main():
    if len(sys.argv) < 3:
        fail("usage: bitbake-pins.py <repository> <work directory> [machine...]")
    # abspath keeps the name of a symlinked recipe.
    repo = os.path.abspath(sys.argv[1])
    work = os.path.abspath(sys.argv[2])
    targets = sys.argv[3:] or machines(repo)
    if not targets:
        fail(f"no machine in {repo}/*.coffee")
    configure(repo, work)
    bitbake = find_bitbake(repo)
    libs = layer_libs(repo)

    # BitBake and its children print to stdout. Only records go there.
    out = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)

    # Older BitBake parsers miss layer lib/, which meta-balena-rust needs.
    os.environ.update(
        PYTHONPATH=":".join(libs),
        BB_ENV_PASSTHROUGH_ADDITIONS="MACHINE PYTHONPATH",
        BBPATH=work,
        BUILDDIR=work,
        LANG="en_US.UTF-8",
        LC_ALL="en_US.UTF-8",
    )
    locale.setlocale(locale.LC_ALL, "")
    sys.path[:0] = [os.path.join(bitbake, "lib"), *libs]
    os.chdir(work)
    import bb.tinfoil

    for machine in targets:
        os.environ["MACHINE"] = machine
        try:
            with bb.tinfoil.Tinfoil() as tinfoil:
                tinfoil.logger.setLevel("ERROR")
                tinfoil.prepare(config_only=False)
                for role, target in TARGETS:
                    # Most layers have no bootloader kernel.
                    if role == "bootloader" and not tinfoil.find_best_provider(target)[3]:
                        continue
                    print(json.dumps(record(repo, tinfoil, machine, role, target)), file=out, flush=True)
        except Exception as e:  # noqa: BLE001 - a failed parse is a report, not a crash
            print(json.dumps({"machine": machine, "error": f"{type(e).__name__}: {e}"[:300]}), file=out, flush=True)


if __name__ == "__main__":
    main()

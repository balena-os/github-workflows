#!/usr/bin/env python3
"""One pass over one device repository, from discovery to the decision.

Usage: decision_run.py <device checkout> <repository> <base branch> <base sha> <out directory>

Exit 0 means that the run finished. The out directory then holds:
  decision.json    what Renovate reads
  outcomes.jsonl   one line per pin, stops included
  summary.md       the step summary

Any other exit means that the run did not finish, and decision.json does
not exist. Renovate skips a repository that has no decision.

The checkout needs its submodules, and the run writes the new pins into
it. GH_TOKEN reads the public upstream repositories.
"""

import json
import os
import subprocess
import sys
import traceback
from pathlib import Path

# No __pycache__ beside the scripts: the checkout stays clean.
sys.dont_write_bytecode = True

import discover  # noqa: E402  (the flag must be set before the import)
import pin_check  # noqa: E402

HERE = Path(__file__).resolve().parent
UNDECIDED = ("inconclusive", "failed")


def bitbake_parse(device, work, machines=()):
    """The records of MACHINES, or of every machine when there is none."""
    # The parse runs code from the device repository.
    env = {key: value for key, value in os.environ.items() if key != "GH_TOKEN"}
    out = subprocess.run(
        [HERE / "bitbake-pins.py", device, work, *machines], check=True, stdout=subprocess.PIPE, text=True, env=env
    ).stdout
    return [json.loads(line) for line in out.splitlines() if line.strip()]


def failed(ident, step, reason):
    return {"id": ident, "outcome": "failed", "step": step, "reason": reason}


def annotate(level, message):
    """One annotation. GitHub reads a raw newline as the end of it."""
    escaped = message.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::{level}::{escaped}")


def stage(name):
    # Flush, so the output of the child processes lands in its group.
    print(f"::endgroup::\n::group::{name}", flush=True)


def verify(device, work, checks, parse):
    """Parse again: every machine and role of a moved pin must build its new SHA."""
    machines = sorted({machine for pin, checked in checks if checked.new_sha for machine in pin["machines"]})
    if not machines:
        return checks
    built, stops = discover.discover(device, parse(device, work, machines))
    for stop in stops:
        print(discover.dumps(stop))

    verified = []
    for pin, checked in checks:
        # Not by id: a moved pin can join another group.
        now = [one for one in built if one["sha"] == checked.new_sha]
        stale = [
            name
            for key in ("machines", "roles")
            for name in pin[key]
            if not any(name in one[key] for one in now)
        ]
        if checked.new_sha and stale:
            reason = f"these do not build {checked.new_sha} after the write: {', '.join(stale)}"
            checked = pin_check.Checked(failed(pin["id"], "step 7 verify", reason))
        verified.append((pin, checked))
    return verified


def outside_write_targets(device):
    """The changed files Renovate must not touch. Its approval rule has no file limit."""
    changed = subprocess.run(
        ["git", "-C", device, "diff", "--name-only", "-z"], check=True, stdout=subprocess.PIPE, text=True
    ).stdout.split("\0")
    return [path for path in changed if path and not discover.WRITE_TARGET.search(path)]


def conclusive(records, outcomes):
    """True when every check gave a definite answer.

    A stopped pin keeps it true: the updater never moves such a pin, so its
    absence is normal. An outage must not read the same way, because
    Renovate closes a pull request whose update disappeared.
    """
    return (
        bool(records)
        and not any("error" in record for record in records)
        and not any(outcome["outcome"] in UNDECIDED for outcome in outcomes)
    )


def summary(decision, outcomes):
    rows = [
        "| `{}` | {} | {} | {} |".format(*(outcome.get(key, "") for key in ("id", "outcome", "step", "reason")))
        for outcome in outcomes
    ]
    return "\n".join(
        [
            "## Kernel update",
            "",
            "| Pin | Outcome | Step | Reason |",
            "|---|---|---|---|",
            *rows,
            "",
            f"- base: `{decision['base_branch']}` at `{decision['base_sha']}`",
            f"- conclusive: {str(decision['conclusive']).lower()}",
            "",
        ]
    )


def run(device, repository, base_branch, base_sha, out, parse=bitbake_parse, check=pin_check.check):
    """Leave the decision of DEVICE in OUT. An exception means there is none."""
    out = Path(out)
    work = out / "bitbake"
    work.mkdir(parents=True, exist_ok=True)
    (out / "decision.json").unlink(missing_ok=True)

    print("::group::Parse the kernel pins with BitBake", flush=True)
    records = parse(device, work)
    for record in records:
        print(discover.dumps({key: record.get(key) for key in ("machine", "role", "recipe", "error")}))

    stage("Keep the pins this repository owns")
    pins, stops = discover.discover(device, records)
    for pin in pins:
        print(discover.dumps(pin))

    checks = []
    for pin in pins:
        stage(f"Check {pin['id']}")
        try:
            checked = check(pin, device)
        except Exception as error:  # noqa: BLE001 - one bad pin must not hide the others
            traceback.print_exc()
            checked = pin_check.Checked(failed(pin["id"], "unknown", f"the pin check crashed: {error!r}"))
        print("{id}: {outcome} at {step}. {reason}".format(**checked.outcome))
        checks.append((pin, checked))

    stage("Verify the writes")
    checks = verify(device, work, checks, parse)

    outcomes = [checked.outcome for _, checked in checks] + stops
    updates = [checked.update for _, checked in checks if checked.update]
    outside = outside_write_targets(device)
    if outside:
        # The tree is not trustworthy, so no update survives.
        updates = []
        reason = f"these changed but are outside the pattern: {' '.join(outside)}"
        outcomes.append(failed("repository", "write target pattern", reason))
    print("::endgroup::")

    for outcome in outcomes:
        # not-owned stays quiet: a kernel a submodule owns is normal.
        if outcome["outcome"] == "stopped":
            annotate("warning", f"{outcome['id']} ({', '.join(outcome['machines'])}): {outcome['reason']}")
        elif outcome["outcome"] == "failed":
            annotate("error", f"{outcome['id']}: {outcome['step']}: {outcome['reason']}")

    decision = {
        "schema": 1,
        "repository": repository,
        "base_branch": base_branch,
        "base_sha": base_sha,
        "conclusive": conclusive(records, outcomes),
        "updates": updates,
    }
    print(json.dumps(decision, indent=2))
    (out / "outcomes.jsonl").write_text("".join(discover.dumps(outcome) + "\n" for outcome in outcomes))
    (out / "summary.md").write_text(summary(decision, outcomes))
    # Last, because this file says that the run finished.
    (out / "decision.json").write_text(discover.dumps(decision) + "\n")


def main():
    if len(sys.argv) != 6:
        sys.exit("decision_run: usage: decision_run.py <device checkout> <repository> <base branch> <base sha> <out directory>")
    run(*sys.argv[1:])


if __name__ == "__main__":
    main()

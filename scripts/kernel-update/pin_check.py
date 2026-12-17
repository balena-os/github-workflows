"""The check of one kernel pin: may it move, and to what?

check(pin, device) asks the upstream host, writes a pin that may move into
the device checkout, and returns what Renovate needs. One decision run
calls it once per pin. Every end leaves an outcome, the result of that
pin, and an outage is never read as an answer.
"""

import re
from typing import NamedTuple, Optional

import recipe
import upstream

SHA = re.compile(r"[0-9a-f]{40}")


class Checked(NamedTuple):
    """What one pin check leaves: new_sha and update only when the pin moved."""

    outcome: dict
    update: Optional[dict] = None
    new_sha: Optional[str] = None


class Ended(Exception):
    """The pin does not move. The arguments are the outcome, step and reason."""


def version_base(version):
    """First two components of a version."""
    return ".".join(version.split(".")[:2])


def version_key(version):
    """Orders versions. A missing component counts as 0."""
    parts = [int(re.match(r"[0-9]*", part).group(0) or 0) for part in version.split(".")]
    while parts and parts[-1] == 0:
        parts.pop()
    return parts


def read_head(head_of, uri, branch):
    try:
        head = head_of(uri, branch)
    except upstream.Outage as error:
        raise Ended("inconclusive", "step 2 head", f"{error}, the next run retries") from error
    if head is None:
        raise Ended("failed", "step 2 head", f"branch {branch} is not on {uri}")
    return head


def read_version(host, sha, where):
    try:
        version = host.version(sha)
    except upstream.Outage as error:
        raise Ended(
            "inconclusive",
            "step 3 version",
            f"the host did not return the Makefile at {where} ({error}), the next run retries",
        ) from error
    if version is None:
        raise Ended("failed", "step 3 version", f"could not read the Makefile at {where}")
    return version


def prove_ancestry(what, host, old, new):
    """The pin must be an ancestor of the head."""
    step = "step 5 ancestry"
    try:
        answer = host.ancestry(old, new)
    except upstream.Outage as error:
        raise Ended(
            "inconclusive", step, f"{what}: ancestry undetermined ({error}), the next run retries"
        ) from error
    if answer == "gone":
        raise Ended(
            "failed",
            step,
            f"{what}: the pinned commit {old} is not on the host any more, the branch was rewritten or collected",
        )
    if answer == "rewritten":
        raise Ended(
            "failed", step, f"{what}: the pin {old} is not reachable from the head {new}, a rebase or a force push"
        )
    print(f"{what}: {old} is an ancestor of {new}")


def move(pin, device, host_of, head_of):
    """(update, new sha, reason) of a pin that moved. Ended for any other."""
    uri, old = pin["uri"], pin["sha"]
    host = host_of(uri)
    if host is None:
        raise Ended("stopped", "step 2 head", f"no fetch strategy for this host: {uri}")
    new = read_head(head_of, uri, pin["branch"])
    # The kernel decides. Metadata moves only with a kernel bump.
    if new == old:
        raise Ended("no-change", "step 2 head", f"the pin is already at the head of {pin['branch']}")

    meta, meta_host, meta_head = pin["meta"], None, None
    if meta:
        meta_host = host_of(meta["uri"])
        if meta_host is None:
            raise Ended("stopped", "step 2 head", f"no fetch strategy for the kernel metadata host: {meta['uri']}")
        meta_head = read_head(head_of, meta["uri"], meta["branch"])
        if not SHA.fullmatch(meta_head):
            raise Ended(
                "failed", "step 2 head", f"the head of {meta['branch']} is not a 40 digit object name: {meta_head}"
            )

    if not SHA.fullmatch(new):
        raise Ended("failed", "step 3 version", "the pin or the head is not a 40 digit object name")
    new_version = read_version(host, new, "the head")
    old_version = read_version(host, old, f"the pin {old}")

    # Not higher is the normal result.
    if version_key(new_version) < version_key(old_version):
        raise Ended(
            "failed", "step 4 comparison", f"the head version {new_version} is lower than the pin {old_version}"
        )
    if version_key(new_version) == version_key(old_version):
        raise Ended("no-change", "step 4 comparison", f"no new version: the pin and the head are both {new_version}")
    if version_base(new_version) != version_base(old_version):
        raise Ended(
            "failed",
            "step 5 base version",
            f"the head is {new_version} and the pin is {old_version}, a different base version",
        )

    prove_ancestry("kernel", host, old, new)
    if meta and meta_head != meta["sha"]:
        prove_ancestry("kernel metadata", meta_host, meta["sha"], meta_head)

    try:
        edits = recipe.apply(device, pin, new, new_version, meta_head)
    except recipe.WriteError as error:
        raise Ended("failed", "step 6 write", f"recipe: {error}") from error
    except recipe.EditError as error:
        raise Ended("failed", "step 6 edits", f"recipe: {error}") from error
    update = {
        "id": pin["id"],
        "old_version": old_version,
        "new_version": new_version,
        "compare_url": host.compare_url(old, new),
        "edits": edits,
    }
    return update, new, f"would move {old_version} to {new_version} at {new}"


def check(pin, device, host_of=upstream.host_of, head_of=upstream.head_of):
    """The outcome of PIN, with the update when DEVICE now holds a newer one."""
    update = new = None
    try:
        update, new, reason = move(pin, device, host_of, head_of)
        outcome, step = "would-update", "step 6 edits"
    except Ended as end:
        outcome, step, reason = end.args
    return Checked({"id": pin["id"], "outcome": outcome, "step": step, "reason": reason}, update, new)

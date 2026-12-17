"""Turn the BitBake records of bitbake-pins.py into kernel pins.

BitBake says which SHA each machine builds and which files hold it. This
file decides what the repository may move: a pin on a branch, held in
files the repository tracks, inside the write target pattern. Every other
record is a stop with a reason, never a guess.
"""

import itertools
import json
import re
import subprocess

# Keep in step with WRITE_TARGET_RE in balena-os/.github
# renovate-config-kernel.mjs.
WRITE_TARGET = re.compile(r"^layers/meta-balena-[^/]+/recipes-kernel/linux[^/]*/[^/]+\.(bb|bbappend|inc)$")

SHA = re.compile(r"[0-9a-f]{40}")
STABLE = re.compile(r"[0-9]+\.[0-9]+\.[0-9]+")


def dumps(value):
    """One line, as jq -c writes it."""
    return json.dumps(value, separators=(",", ":"))


def uri_param(entry, key):
    """Value of ;KEY= in a SRC_URI entry. Empty when it is absent."""
    for part in entry.split(";"):
        name, sep, value = part.partition("=")
        if sep and name == key:
            return value
    return ""


def srcuri_pick(src_uri, name):
    """The single SRC_URI entry named NAME, or the single unnamed git entry."""
    found = []
    for entry in src_uri.split():
        if name:
            if uri_param(entry, "name") != name:
                continue
        elif not entry.startswith(("git://", "https://")) or uri_param(entry, "name"):
            continue
        found.append(entry)
    return found[0] if len(found) == 1 else None


def git_url(entry):
    """Fetchable URL of a SRC_URI entry: drop parameters, honour ;protocol=."""
    url = entry.split(";")[0]
    proto = uri_param(entry, "protocol")
    if url.startswith("git://") and proto not in ("", "git") and re.fullmatch(r"[a-z0-9+.-]+", proto):
        url = f"{proto}://{url[len('git://'):]}"
    return url


def tracked_files(repo):
    out = subprocess.run(
        ["git", "-C", repo, "ls-files", "-z"], check=True, capture_output=True, text=True
    ).stdout
    return set(out.split("\0")) - {""}


def owned(tracked, files):
    """The files the superproject tracks. A file in a submodule is not one."""
    return [f for f in files if f in tracked]


def stop(stops, record, reason, outcome="stopped"):
    stops.append(
        {
            "id": record["recipe"],
            "role": record["role"],
            "machine": record["machine"],
            "outcome": outcome,
            "step": "discover",
            "reason": reason,
        }
    )


def leg(tracked, pattern, record, stops):
    """One record to one pin leg, or None and one stop."""
    if "error" in record:
        stops.append(
            {
                "id": record["machine"],
                "machine": record["machine"],
                "outcome": "stopped",
                "step": "discover",
                "reason": "BitBake could not parse the machine: " + record["error"],
            }
        )
        return None

    values = record["values"]
    src_uri = values["SRC_URI"]
    entry = srcuri_pick(src_uri, "machine") or srcuri_pick(src_uri, "")
    if entry is None:
        stop(stops, record, "SRC_URI has no single kernel entry")
        return None

    # The fetcher reads SRCREV_<name> and falls back to SRCREV.
    var = "SRCREV"
    if uri_param(entry, "name") == "machine" and values.get("SRCREV_machine"):
        var = "SRCREV_machine"
    sha = values.get(var, "")

    tag = uri_param(entry, "tag")
    if tag:
        stop(stops, record, f"the kernel entry fetches the tag {tag}")
        return None
    if sha == "AUTOINC":
        stop(stops, record, "the kernel follows AUTOREV, so nothing pins it")
        return None
    if not SHA.fullmatch(sha):
        stop(stops, record, f"{var} is not a 40 digit object name: {sha or 'empty'}")
        return None
    if uri_param(entry, "nobranch") == "1":
        stop(stops, record, "the kernel entry fetches with nobranch=1, so it tracks no branch")
        return None
    branch = uri_param(entry, "branch")
    if not branch:
        stop(stops, record, "the kernel entry names no branch")
        return None

    held = record["holders"][var]
    if not held:
        stop(stops, record, f"no file holds {var} {sha} as a literal")
        return None
    targets = owned(tracked, held)
    if not targets:
        stop(stops, record, f"{var} is held in {' '.join(held)}, which a submodule owns", "not-owned")
        return None
    for path in targets:
        if not pattern.search(path):
            stop(stops, record, f"{path} holds the pin but is outside the write target pattern")
            return None

    version = values["LINUX_VERSION"]
    if not STABLE.match(version):
        stop(stops, record, f"LINUX_VERSION is not a stable version: {version or 'empty'}")
        return None
    # An unowned LINUX_VERSION stays as it is.
    version_targets = owned(tracked, record["holders"]["LINUX_VERSION"])
    for path in version_targets:
        if not pattern.search(path):
            stop(stops, record, f"{path} holds LINUX_VERSION but is outside the write target pattern")
            return None

    return {
        "machine": record["machine"],
        "role": record["role"],
        "recipe": record["recipe"],
        "uri": git_url(entry),
        "branch": branch,
        "sha": sha,
        "version": version,
        "write_targets": targets,
        "version_targets": [{"path": path, "version": version} for path in version_targets],
        "meta": meta(tracked, pattern, record, src_uri),
    }


def meta(tracked, pattern, record, src_uri):
    """The kernel metadata pin, or None when unowned."""
    entry = srcuri_pick(src_uri, "meta")
    if entry is None:
        return None
    sha = record["values"].get("SRCREV_meta", "")
    branch = uri_param(entry, "branch")
    held = record["holders"]["SRCREV_meta"]
    if not SHA.fullmatch(sha) or not branch or not held:
        return None
    targets = [path for path in owned(tracked, held) if pattern.search(path)]
    if not targets:
        return None
    return {"uri": git_url(entry), "branch": branch, "sha": sha, "targets": targets}


def group_key(one):
    return (re.sub(r"\.git$", "", one["uri"]), one["branch"], one["sha"])


def pin_id(group):
    lead = leading(group)
    name = re.sub(r"_[0-9].*$", "", re.sub(r"\.(bb|bbappend|inc)$", "", lead["recipe"].split("/")[-1]))
    base = ".".join(lead["version"].split(".")[:2])
    return re.sub(r"[^A-Za-z0-9._-]", "-", f"{name}-{base}")


def leading(group):
    """The leg that names the pin. The kernel outranks the bootloader."""
    return next((one for one in group if one["role"] == "kernel"), group[0])


def unique(values):
    """Distinct values, in a stable order, objects included."""
    seen = {json.dumps(value, sort_keys=True): value for value in values}
    return [seen[key] for key in sorted(seen)]


def pins_and_stops(legs):
    """Group the legs that build the same commit. A disagreement stops them."""
    groups = [list(g) for _, g in itertools.groupby(sorted(legs, key=group_key), key=group_key)]
    ids = [pin_id(group) for group in groups]
    clash = {one for one in ids if ids.count(one) > 1}

    pins, stops = [], []
    for ident, group in zip(ids, groups):
        machines = sorted({one["machine"] for one in group})
        versions = {}
        for one in group:
            versions.setdefault(one["recipe"], set()).add(one["version"])
        # Kernel and bootloader may differ. One recipe may not.
        split = sorted(recipe for recipe, seen in versions.items() if len(seen) > 1)
        metas = unique(one["meta"] for one in group)

        if ident in clash:
            reason = f"two pins share the id {ident}"
        elif split:
            reason = "the machines disagree on LINUX_VERSION of " + ", ".join(split)
        elif len(metas) > 1:
            reason = "the machines disagree on the kernel metadata pin"
        else:
            pins.append(
                {
                    "id": ident,
                    "recipes": sorted({one["recipe"] for one in group}),
                    "machines": machines,
                    "roles": sorted({one["role"] for one in group}),
                    "uri": group[0]["uri"],
                    "branch": group[0]["branch"],
                    "sha": group[0]["sha"],
                    "version": leading(group)["version"],
                    "write_targets": sorted({path for one in group for path in one["write_targets"]}),
                    "version_targets": unique(
                        target for one in group for target in one["version_targets"]
                    ),
                    "meta": metas[0],
                }
            )
            continue
        stops.append(
            {"id": ident, "machines": machines, "outcome": "stopped", "step": "discover", "reason": reason}
        )
    return pins, stops


def merge(stops):
    """One stop per recipe and reason, listing its machines."""
    def key(one):
        # A machine that does not parse has no role, and comes first.
        return (one["id"], (1, one["role"]) if "role" in one else (0, ""), one["outcome"], one["reason"])

    merged = []
    for _, same in itertools.groupby(sorted(stops, key=key), key=key):
        same = list(same)
        one = {k: v for k, v in same[0].items() if k != "machine"}
        one["machines"] = sorted({other["machine"] for other in same})
        merged.append(one)
    return merged


def discover(repo, records, pattern=WRITE_TARGET):
    """The pins REPO may move, and one stop for every other record."""
    tracked = tracked_files(repo)
    stops = []
    legs = [one for record in records if (one := leg(tracked, pattern, record, stops))]
    pins, group_stops = pins_and_stops(legs)
    return pins, merge(stops) + group_stops

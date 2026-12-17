"""Write a pin into the recipe files, and read the change back as edits.

apply is the interface. The edits are what Renovate receives: one value
replacement on one line, described as the text before the value and the
text after it.
"""

import re

SHA = re.compile(r"[0-9a-f]{40}")
VERSION = re.compile(r"[0-9]+(\.[0-9]+)*")
# ":=" is the operator, every other ":" opens an override.
OVERRIDE = r"((?::(?!=)[^:=? \t]*)*)"
OPERATOR = r"[ \t]*(\?\?=|\?=|:=|=)[ \t]*"
LINUX_VERSION = re.compile(r"[ \t]*LINUX_VERSION(:[A-Za-z0-9_.+-]+)*" + OPERATOR)


class WriteError(Exception):
    """A file does not hold what the pin says it holds."""


class EditError(Exception):
    """The writes landed, but one is not a single value replacement."""


def read_lines(path):
    with open(path, encoding="utf-8", errors="surrogateescape", newline="") as f:
        lines = f.read().split("\n")
    # The final newline terminates the last line, it does not start another.
    if lines and lines[-1] == "":
        lines.pop()
    return lines


def write_lines(path, lines):
    # Truncate in place: the file keeps its inode and its mode.
    with open(path, "w", encoding="utf-8", errors="surrogateescape", newline="") as f:
        f.writelines(line + "\n" for line in lines)


def assignment(line, var):
    """(override, value) of a "VAR[:override] <op> value" line, or None."""
    match = re.match(r"[ \t]*" + re.escape(var) + OVERRIDE + OPERATOR + r"(.*)", line)
    if not match:
        return None
    rest = match.group(3)
    if rest[:1] in ('"', "'"):
        quote = rest[0]
        end = rest.find(quote, 1)
        value = rest[1:end] if end > 0 else rest[1:]
    else:
        value = rest.strip(" \t")
    return match.group(1)[1:], value


def write_sha(path, old, new):
    """Replace every literal OLD with NEW. The line count, None without OLD."""
    lines = read_lines(path)
    if not any(old in line for line in lines):
        return None
    write_lines(path, [line.replace(old, new) for line in lines])
    return sum(1 for line in lines if old in line)


def write_srcrev(path, old, new, want):
    """Replace OLD with NEW, but only in pins that track WANT.

    A SRCREV_machine line keeps its value when its KBRANCH is another
    branch, or when that KBRANCH stays unresolved. Any other line that
    holds OLD moves.
    """
    lines = read_lines(path)
    if not any(old in line for line in lines):
        return None
    kbranch = {}
    for line in lines:
        parsed = assignment(line, "KBRANCH")
        if parsed:
            kbranch[parsed[0]] = parsed[1]

    out, skipped, replaced = [], [], 0
    for line in lines:
        if old not in line:
            out.append(line)
            continue
        parsed = assignment(line, "SRCREV_machine")
        if not parsed or not kbranch:
            out.append(line.replace(old, new))
            replaced += 1
            continue
        override = parsed[0]
        # No KBRANCH override means the unsuffixed KBRANCH applies.
        branch = kbranch.get(override, kbranch.get("", ""))
        if branch == want and "${" not in branch:
            out.append(line.replace(old, new))
            replaced += 1
        else:
            out.append(line)
            skipped.append((override or "(default)", branch or "(none)"))
    write_lines(path, out)
    return replaced, skipped


def write_version(path, old, new):
    """Replace OLD with NEW in each LINUX_VERSION assignment whose value is OLD."""
    out, replaced = [], 0
    for line in read_lines(path):
        match = LINUX_VERSION.match(line)
        if match:
            head, rest = line[: match.end()], line[match.end() :]
            quote = rest[:1]
            if quote in ('"', "'") and rest[1 : len(old) + 2] == old + quote:
                out.append(head + quote + new + quote + rest[len(old) + 2 :])
                replaced += 1
                continue
        out.append(line)
    if replaced == 0:
        return None
    write_lines(path, out)
    return replaced


def edit_line(kind, path, old, new, old_line, new_line):
    """One edit for OLD_LINE to NEW_LINE, or None.

    OLD must sit exactly once in OLD_LINE, and NEW_LINE must be OLD_LINE
    with that one occurrence replaced. Anything else is not one value
    replacement.
    """
    head, found, tail = old_line.partition(old)
    if not found or old in tail or new_line != head + new + tail:
        return None
    return {"kind": kind, "file": path, "before": head, "after": tail, "new": new}


def edits_for_lines(path, old_lines, new_lines, pairs):
    """Every edit between OLD_LINES and NEW_LINES.

    Exactly one pair must explain each changed line. The writers never add
    or drop a line, so a different line count means something else touched
    the file.
    """
    if len(old_lines) != len(new_lines):
        raise EditError(f"the writers changed the line count of {path}")
    found = []
    for number, (old_line, new_line) in enumerate(zip(old_lines, new_lines), start=1):
        if old_line == new_line:
            continue
        hits = [
            edit
            for pair in pairs
            if (edit := edit_line(pair["kind"], path, pair["old"], pair["new"], old_line, new_line))
        ]
        if len(hits) != 1:
            raise EditError(f"line {number} of {path} is not one value replacement")
        found.append(hits[0])
    return found


def pattern_count(path, before, after, kind):
    """Lines of PATH that the Renovate pattern BEFORE<value>AFTER matches.

    It mirrors the generated regex: start of line, the literal BEFORE, a
    value of the shape KIND needs, then the literal AFTER. A pattern taken
    from one changed line can also fit a line the writers left alone, and
    Renovate would then move that line too.
    """
    count = 0
    for line in read_lines(path):
        if not line.startswith(before):
            continue
        rest = line[len(before) :]
        if kind == "version":
            match = VERSION.match(rest)
            if not match:
                continue
            value = match.group(0)
        else:
            value = rest[:40]
            if not SHA.fullmatch(value):
                continue
        if rest[len(value) :].startswith(after):
            count += 1
    return count


def collect_edits(repo, targets, before, pairs):
    """Every edit of TARGETS, each checked against the Renovate pattern."""
    edits = []
    for target in targets:
        edits += edits_for_lines(target, before[target], read_lines(f"{repo}/{target}"), pairs)
    # Check the patterns only once every write has landed.
    for edit in edits:
        count = pattern_count(f"{repo}/{edit['file']}", edit["before"], edit["after"], edit["kind"])
        if count != 1:
            raise EditError(f"the pattern for {edit['file']} fits {count} lines, it must fit one")
    return edits


def meta_moved(pin, meta_head):
    """True when the kernel metadata of PIN moves to META_HEAD."""
    sha = (pin.get("meta") or {}).get("sha", "")
    return bool(sha and meta_head and sha != meta_head)


def pin_targets(pin):
    """Every file the pin reaches, kernel, version and metadata alike."""
    meta = pin.get("meta") or {}
    paths = pin["write_targets"] + [target["path"] for target in pin["version_targets"]]
    return sorted(set(paths + meta.get("targets", [])))


def pin_pairs(pin, new_sha, new_version, meta_head):
    """The old and the new value of every change this pin makes."""
    pairs = [{"kind": "kernel", "old": pin["sha"], "new": new_sha}]
    pairs += [
        {"kind": "version", "old": version, "new": new_version}
        for version in sorted({target["version"] for target in pin["version_targets"]})
    ]
    if meta_moved(pin, meta_head):
        pairs.append({"kind": "meta", "old": pin["meta"]["sha"], "new": meta_head})
    return pairs


def write_pin(repo, pin, new_sha, new_version, meta_head):
    """Every write of one pin. It prints the lines it kept."""
    moved = 0
    for target in pin["write_targets"]:
        result = write_srcrev(f"{repo}/{target}", pin["sha"], new_sha, pin["branch"])
        if result is None:
            raise WriteError(f"{target} no longer holds {pin['sha']}")
        replaced, skipped = result
        for override, branch in skipped:
            print(f"{target}: kept {override}, it tracks {branch}")
        if replaced:
            moved += 1
    # Only pins of the tested branch move.
    if moved == 0:
        raise WriteError(f"no write target held a kernel SHA on branch {pin['branch']}")
    # Each owned holder moves from the version of its own recipe.
    for target in pin["version_targets"]:
        path, version = target["path"], target["version"]
        if write_version(f"{repo}/{path}", version, new_version) is None:
            raise WriteError(f"{path} no longer sets LINUX_VERSION to {version}")
    # Fail closed: stale metadata would build without a warning.
    if meta_moved(pin, meta_head):
        meta_sha = pin["meta"]["sha"]
        for target in pin["meta"].get("targets", []):
            if write_sha(f"{repo}/{target}", meta_sha, meta_head) is None:
                raise WriteError(f"{target} no longer holds the kernel metadata SHA {meta_sha}")


def apply(repo, pin, new_sha, new_version, meta_head):
    """Move PIN in the files of REPO, and return the edits."""
    targets = pin_targets(pin)
    before = {target: read_lines(f"{repo}/{target}") for target in targets}
    write_pin(repo, pin, new_sha, new_version, meta_head)
    return collect_edits(repo, targets, before, pin_pairs(pin, new_sha, new_version, meta_head))

"""The upstream hosts of the kernels: what a pin check asks them.

host_of(uri) gives the adapter of a host that answers without a clone:
  version(sha)           the kernel version at a commit, None without one
  ancestry(old, new)     "ok", "rewritten" or "gone"
  compare_url(old, new)  the link a person follows

Each question raises Outage when the host gives no usable answer. An
outage is never read as an answer, so the next run asks again. The
caller passes full object names only, because they reach a URL.
"""

import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

CGIT_HOSTS = ("git.yoctoproject.org",)
# A query, a fragment or a traversal would reach another page.
CGIT_PATH = re.compile(r"[A-Za-z0-9._/-]+")
GITHUB_PATH = re.compile(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+")
MAKEFILE_KEY = re.compile(r"(VERSION|PATCHLEVEL|SUBLEVEL)[ \t]*=")
COMMIT_LINK = "/commit/?id="

# Seconds for one request. A peer that stalls would hold the job.
DEADLINE = 30


class Outage(Exception):
    """The host gave no usable answer. The next run asks again."""


def http_get(url, headers=None):
    """(status, body) of URL. The body of an HTTP error is empty.

    It runs curl, because git.yoctoproject.org refuses Python clients.
    """
    with tempfile.NamedTemporaryFile() as body:
        # The headers go through stdin: the process list would show a token.
        # curl drops the token on a redirect to another host.
        done = subprocess.run(
            ["curl", "-sSfL", "--proto-redir", "=https", "--retry", "3", "--max-time", str(DEADLINE)]
            + ["-H", "@-", "-o", body.name, "-w", "%{http_code}", url],
            input="".join(f"{name}: {value}\n" for name, value in (headers or {}).items()),
            capture_output=True,
            text=True,
        )
        # 22 is an HTTP error, which has a status. Anything else has no answer.
        if done.returncode not in (0, 22):
            raise Outage(f"{url}: {done.stderr.strip()}")
        content = Path(body.name).read_text(encoding="utf-8", errors="replace") if done.returncode == 0 else ""
        return int(done.stdout), content


def makefile_version(makefile):
    """VERSION.PATCHLEVEL.SUBLEVEL of a kernel Makefile. None when one is missing."""
    values = {}
    for line in makefile.split("\n")[:10]:
        key = MAKEFILE_KEY.match(line)
        if key:
            values[key.group(1)] = line.split("=", 1)[1].strip()
    parts = [values.get(key) for key in ("VERSION", "PATCHLEVEL", "SUBLEVEL")]
    return ".".join(parts) if all(parts) else None


def version_in(answer):
    """The version in the (status, body) of a Makefile request."""
    status, body = answer
    if status == 404:
        return None
    if status != 200:
        raise Outage(f"makefile-{status}")
    return makefile_version(body)


class Cgit:
    """cgit serves single files and range logs, and has no ancestry query."""

    def __init__(self, base, get=http_get):
        self.base = base
        self.get = get

    def version(self, sha):
        return version_in(self.get(f"{self.base}/plain/Makefile?id={sha}"))

    def compare_url(self, old, new):
        return f"{self.base}/log/?qt=range&q={old}..{new}"

    def ancestry(self, old, new):
        status = self.status(old, "probe")
        if status == 404:
            return "gone"
        if status != 200:
            raise Outage("inconclusive-probe")
        if self.status(new, "head") != 200:
            raise Outage("inconclusive-head")
        if self.has_commits(new, old):
            return "rewritten"
        # An unknown object also logs empty. The reverse query decides.
        if not self.has_commits(old, new):
            raise Outage("inconclusive-empty")
        return "ok"

    def status(self, sha, where):
        try:
            return self.get(f"{self.base}/tree/?id={sha}")[0]
        except Outage as error:
            raise Outage(f"inconclusive-{where}") from error

    def has_commits(self, old, new):
        try:
            status, page = self.get(self.compare_url(old, new))
        except Outage as error:
            raise Outage("inconclusive-query") from error
        if status != 200:
            raise Outage("inconclusive-query")
        return COMMIT_LINK in page


class GitHub:
    """GitHub answers ancestry in one call."""

    def __init__(self, repo, get=http_get):
        self.repo = repo
        self.get = get

    def ask(self, path, accept="application/vnd.github+json"):
        headers = {"Accept": accept, "X-GitHub-Api-Version": "2022-11-28"}
        token = os.environ.get("GH_TOKEN")
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return self.get(f"https://api.github.com/repos/{self.repo}/{path}", headers)

    def version(self, sha):
        return version_in(self.ask(f"contents/Makefile?ref={sha}", "application/vnd.github.raw"))

    def compare_url(self, old, new):
        return f"https://github.com/{self.repo}/compare/{old}...{new}"

    def ancestry(self, old, new):
        try:
            status, body = self.ask(f"compare/{old}...{new}")
            if status != 200:
                # The status does not say which name is missing, so ask for
                # the pin. 422 is an unknown object, a rate limit is neither.
                if self.ask(f"commits/{old}")[0] in (404, 422):
                    return "gone"
                raise Outage(f"compare-{status}")
            relation = json.loads(body).get("status")
        except (Outage, ValueError) as error:
            raise Outage("inconclusive-query") from error
        if relation == "identical":
            raise Outage("inconclusive-empty")
        # base...head: the pin is an ancestor when the head is ahead.
        answers = {"ahead": "ok", "behind": "rewritten", "diverged": "rewritten"}
        if relation not in answers:
            raise Outage("inconclusive-query")
        return answers[relation]


def host_of(uri, get=http_get):
    """The adapter for URI, or None when no host we know serves it."""
    scheme, _, rest = uri.partition("://")
    host, _, path = rest.partition("/")
    path = re.sub(r"\.git$", "", re.sub(r"/$", "", path))
    if ".." in path:
        return None
    # Always https, so the fetched Makefile cannot be changed in transit.
    if host in CGIT_HOSTS and scheme in ("https", "http") and CGIT_PATH.fullmatch(path):
        return Cgit(f"https://{host}/{path}", get)
    # The scheme does not matter: the name alone makes the request.
    if host == "github.com" and scheme in ("https", "http", "git") and GITHUB_PATH.fullmatch(path):
        return GitHub(path, get)
    return None


def head_of(uri, branch):
    """Head of BRANCH on URI, None when the branch is absent.

    An unreachable remote is an Outage and not a deleted branch.
    """
    try:
        out = subprocess.run(
            ["git", "ls-remote", uri, f"refs/heads/{branch}"],
            check=True,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            text=True,
            timeout=2 * DEADLINE,
        ).stdout
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired) as error:
        raise Outage(f"git ls-remote failed for {uri}") from error
    return out.split("\t")[0] or None

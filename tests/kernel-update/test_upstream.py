"""Tests for the upstream hosts. A fake GET answers for the network."""

import http.server
import json
import os
import threading
import unittest
from unittest import mock

from test_library import FIXTURES, SHA_NEW, SHA_OLD, Temp, git

import upstream

YOCTO = "https://git.yoctoproject.org/linux-yocto"
API = "https://api.github.com/repos/raspberrypi/linux"


def page(name):
    return 200, (FIXTURES / name).read_text()


NO_ROWS, ROWS = page("cgit-log-ancestor.html"), page("cgit-log-reverse.html")


class Web:
    """Answers by URL. A URL that is not listed is an outage."""

    def __init__(self, answers):
        self.answers = answers
        self.headers = {}

    def __call__(self, url, headers=None):
        self.headers[url] = headers
        if url not in self.answers:
            raise upstream.Outage(url)
        return self.answers[url]


class TestHostOf(unittest.TestCase):
    def test_the_hosts_it_knows(self):
        cases = {
            "https://git.yoctoproject.org/linux-yocto.git": YOCTO,
            "https://git.yoctoproject.org/linux-yocto": YOCTO,
            "https://git.yoctoproject.org/linux-yocto.git/": YOCTO,
            "http://git.yoctoproject.org/linux-yocto": YOCTO,
            "https://github.com/raspberrypi/linux.git": "raspberrypi/linux",
            "git://github.com/raspberrypi/linux.git": "raspberrypi/linux",
            "https://github.com/raspberrypi/linux/": "raspberrypi/linux",
        }
        for uri, handle in cases.items():
            with self.subTest(uri):
                host = upstream.host_of(uri)
                self.assertEqual(getattr(host, "base", None) or host.repo, handle)

    def test_the_uris_it_refuses(self):
        for uri in (
            "git.yoctoproject.org/linux-yocto",
            "git://git.yoctoproject.org/linux-yocto.git",
            "https://git.yoctoproject.org",
            "https://git.yoctoproject.org/linux-yocto/plain/Makefile?id=e280c895",
            "https://git.yoctoproject.org/linux-yocto#/plain/Makefile",
            "https://git.yoctoproject.org/linux yocto",
            "https://git.yoctoproject.org/linux-yocto/../other",
            "https://github.com/raspberrypi",
            "https://github.com/raspberrypi/linux/tree/master",
            "https://github.com/raspberrypi/../linux",
            "https://github.com/raspberrypi/linux?x=1",
            "https://git.kernel.org/pub/scm/linux/kernel/git/stable/linux.git",
            "ext::sh -c true",
        ):
            with self.subTest(uri):
                self.assertIsNone(upstream.host_of(uri))

    def test_the_compare_links(self):
        self.assertEqual(
            upstream.host_of(f"{YOCTO}.git").compare_url(SHA_OLD, SHA_NEW),
            f"{YOCTO}/log/?qt=range&q={SHA_OLD}..{SHA_NEW}",
        )
        self.assertEqual(
            upstream.host_of("https://github.com/raspberrypi/linux.git").compare_url(SHA_OLD, SHA_NEW),
            f"https://github.com/raspberrypi/linux/compare/{SHA_OLD}...{SHA_NEW}",
        )


class TestVersion(unittest.TestCase):
    def test_the_version_of_a_makefile(self):
        cases = {
            "makefile-6.18.65": "6.18.65",
            "makefile-6.18.66": "6.18.66",
            "makefile-6.19.0": "6.19.0",
            "makefile-late-version": "6.18.65",
            "makefile-no-sublevel": None,
        }
        for name, version in cases.items():
            with self.subTest(name):
                web = Web({f"{YOCTO}/plain/Makefile?id={SHA_OLD}": page(name)})
                self.assertEqual(upstream.Cgit(YOCTO, web).version(SHA_OLD), version)

    def test_github_serves_the_raw_file_with_the_token(self):
        url = f"{API}/contents/Makefile?ref={SHA_OLD}"
        web = Web({url: page("makefile-6.18.65")})
        with mock.patch.dict(os.environ, GH_TOKEN="secret"):
            self.assertEqual(upstream.GitHub("raspberrypi/linux", web).version(SHA_OLD), "6.18.65")
        self.assertEqual(web.headers[url]["Accept"], "application/vnd.github.raw")
        self.assertEqual(web.headers[url]["Authorization"], "Bearer secret")

    def test_a_missing_file_is_an_answer_and_an_error_is_an_outage(self):
        url = f"{YOCTO}/plain/Makefile?id={SHA_OLD}"
        self.assertIsNone(upstream.Cgit(YOCTO, Web({url: (404, "")})).version(SHA_OLD))
        with self.assertRaises(upstream.Outage):
            upstream.Cgit(YOCTO, Web({url: (503, "")})).version(SHA_OLD)


class Ancestry(unittest.TestCase):
    def assert_answer(self, host, want):
        if want.startswith("inconclusive"):
            with self.assertRaises(upstream.Outage) as caught:
                host.ancestry(SHA_OLD, SHA_NEW)
            self.assertEqual(str(caught.exception), want)
        else:
            self.assertEqual(host.ancestry(SHA_OLD, SHA_NEW), want)


class TestGitHubAncestry(Ancestry):
    def test_every_answer(self):
        for compare, commit, want in (
            ("ahead", None, "ok"),
            ("identical", None, "inconclusive-empty"),
            ("behind", None, "rewritten"),
            ("diverged", None, "rewritten"),
            ("nonsense", None, "inconclusive-query"),
            (404, 404, "gone"),
            # GitHub has no object of that name.
            (404, 422, "gone"),
            # Anything else about the pin is an outage.
            (404, 403, "inconclusive-query"),
            (404, 200, "inconclusive-query"),
            (404, None, "inconclusive-query"),
        ):
            with self.subTest(compare=compare, commit=commit):
                answer = (compare, "") if isinstance(compare, int) else (200, json.dumps({"status": compare}))
                answers = {f"{API}/compare/{SHA_OLD}...{SHA_NEW}": answer}
                if commit:
                    answers[f"{API}/commits/{SHA_OLD}"] = (commit, "")
                self.assert_answer(upstream.GitHub("raspberrypi/linux", Web(answers)), want)


class TestCgitAncestry(Ancestry):
    def test_every_answer(self):
        found, error = (200, ""), (503, "")
        for old, new, backward, forward, want in (
            (found, found, NO_ROWS, ROWS, "ok"),
            (found, found, ROWS, ROWS, "rewritten"),
            (found, found, NO_ROWS, NO_ROWS, "inconclusive-empty"),
            ((404, ""), found, NO_ROWS, ROWS, "gone"),
            (error, found, NO_ROWS, ROWS, "inconclusive-probe"),
            (None, found, NO_ROWS, ROWS, "inconclusive-probe"),
            (found, (404, ""), NO_ROWS, ROWS, "inconclusive-head"),
            (found, None, NO_ROWS, ROWS, "inconclusive-head"),
            (found, found, error, ROWS, "inconclusive-query"),
            (found, found, NO_ROWS, None, "inconclusive-query"),
        ):
            with self.subTest(want):
                answers = {
                    f"{YOCTO}/tree/?id={SHA_OLD}": old,
                    f"{YOCTO}/tree/?id={SHA_NEW}": new,
                    f"{YOCTO}/log/?qt=range&q={SHA_NEW}..{SHA_OLD}": backward,
                    f"{YOCTO}/log/?qt=range&q={SHA_OLD}..{SHA_NEW}": forward,
                }
                web = Web({url: answer for url, answer in answers.items() if answer})
                self.assert_answer(upstream.Cgit(YOCTO, web), want)

    def test_the_kernel_cache_page_has_commits(self):
        url = f"{YOCTO}/log/?qt=range&q={SHA_OLD}..{SHA_NEW}"
        host = upstream.Cgit(YOCTO, Web({url: page("cgit-log-kernel-cache.html")}))
        self.assertTrue(host.has_commits(SHA_OLD, SHA_NEW))


class TestHeadOf(Temp):
    """A local repository answers ls-remote, so this reaches no network."""

    def test_a_head_an_absent_branch_and_a_dead_remote(self):
        repo = self.work / "remote"
        git(self.work, "init", "-q", str(repo))
        git(repo, "commit", "-q", "--allow-empty", "-m", "one")
        self.assertRegex(upstream.head_of(str(repo), "main"), r"^[0-9a-f]{40}$")
        self.assertIsNone(upstream.head_of(str(repo), "nosuch"))
        with self.assertRaises(upstream.Outage):
            upstream.head_of(str(self.work / "nosuch"), "main")


class TestHttpGet(unittest.TestCase):
    """The real GET against a local server."""

    def setUp(self):
        self.script = []
        self.seen = []
        test = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                test.seen.append((self.path, self.headers.get("Authorization")))
                status, headers = test.script.pop(0)
                self.send_response(status)
                for name, value in headers.items():
                    self.send_header(name, value)
                self.end_headers()
                self.wfile.write(b"body")

            def log_message(self, *args):
                pass

        server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"

    def get(self, *script):
        self.script[:] = script
        return upstream.http_get(f"{self.url}/a", {"Authorization": "secret"})

    def test_it_retries_a_transient_status(self):
        self.assertEqual(self.get((503, {}), (200, {})), (200, "body"))

    def test_it_returns_a_404_at_once(self):
        self.assertEqual(self.get((404, {})), (404, ""))

    def test_it_sends_the_headers(self):
        self.get((200, {}))
        self.assertEqual(self.seen, [("/a", "secret")])

    def test_it_does_not_follow_a_redirect_to_plain_http(self):
        with self.assertRaises(upstream.Outage):
            self.get((302, {"Location": f"{self.url}/b"}))
        self.assertEqual([path for path, _ in self.seen], ["/a"])

    def test_a_dead_host_is_an_outage(self):
        with self.assertRaises(upstream.Outage):
            upstream.http_get("http://127.0.0.1:1/")

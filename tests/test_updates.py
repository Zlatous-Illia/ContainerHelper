"""The update check: reading GitHub's answer and deciding what to say."""

import http.client
import json
import unittest
import urllib.error
from datetime import datetime, timedelta, timezone

import containerhelper
from containerhelper import updates
from containerhelper.updates import (
    CURRENT,
    FAILED,
    NEWER,
    NONE,
    NoRelease,
    Outcome,
    Release,
    auto_due,
    check,
    parse_release,
    parse_version,
    worth_announcing,
)


def answer(tag="v0.2.0", **fields) -> bytes:
    payload = {
        "tag_name": tag,
        "html_url": f"https://github.com/{updates.REPOSITORY}/releases/tag/{tag}",
        "body": "- Faster.\n- Fewer surprises.",
        "draft": False,
        "prerelease": False,
    }
    payload.update(fields)
    return json.dumps(payload).encode()


class VersionTests(unittest.TestCase):
    def test_own_version_is_readable(self):
        self.assertIsNotNone(parse_version(containerhelper.__version__))

    def test_tag_with_and_without_v(self):
        self.assertEqual(parse_version("v0.1.0"), (0, 1, 0))
        self.assertEqual(parse_version("1.12.3"), (1, 12, 3))

    def test_numbers_compare_as_numbers(self):
        # As text, "0.10.0" < "0.9.0"; as a version it is the newer one.
        self.assertGreater(parse_version("0.10.0"), parse_version("0.9.0"))

    def test_anything_but_three_numbers_is_unreadable(self):
        for text in ("0.1", "v0.2.0-rc1", "0.2.0+build", "latest", "", "v.1.2.3"):
            with self.subTest(text=text):
                self.assertIsNone(parse_version(text))


class ReleaseTests(unittest.TestCase):
    def test_fields(self):
        release = parse_release(json.loads(answer("v0.3.1")))
        self.assertEqual(release.version, (0, 3, 1))
        self.assertEqual(release.name, "0.3.1")
        self.assertTrue(release.url.endswith("/v0.3.1"))
        self.assertIn("Faster", release.notes)

    def test_draft_and_prerelease_are_not_offered(self):
        self.assertIsNone(parse_release(json.loads(answer(draft=True))))
        self.assertIsNone(parse_release(json.loads(answer(prerelease=True))))

    def test_missing_notes_are_empty_text(self):
        self.assertEqual(parse_release(json.loads(answer(body=None))).notes, "")

    def test_a_link_off_https_goes_to_the_releases_page(self):
        release = parse_release(json.loads(answer(html_url="javascript:alert(1)")))
        self.assertEqual(release.url, updates.RELEASES_PAGE)

    def test_not_a_release(self):
        for payload in ([], "text", {"message": "Not Found"}, {"tag_name": 5}):
            with self.subTest(payload=payload):
                self.assertIsNone(parse_release(payload))


class CheckTests(unittest.TestCase):
    def test_newer(self):
        outcome = check("0.1.0", lambda _: answer("v0.2.0"))
        self.assertEqual(outcome.status, NEWER)
        self.assertEqual(outcome.release.name, "0.2.0")

    def test_same_and_older_are_current(self):
        for tag in ("v0.1.0", "v0.0.9"):
            with self.subTest(tag=tag):
                self.assertEqual(check("0.1.0", lambda _: answer(tag)).status, CURRENT)

    def test_no_release_yet(self):
        def fetch(_):
            raise NoRelease()

        self.assertEqual(check("0.1.0", fetch).status, NONE)

    def test_network_errors_do_not_escape(self):
        errors = (
            urllib.error.URLError("no route"),
            TimeoutError("timed out"),
            urllib.error.HTTPError(updates.LATEST_URL, 403, "rate limit", {}, None),
        )
        for error in errors:
            def fetch(_, error=error):
                raise error

            with self.subTest(error=type(error).__name__):
                outcome = check("0.1.0", fetch)
                self.assertEqual(outcome.status, FAILED)
                self.assertTrue(outcome.error)

    def test_a_connection_dropped_mid_answer(self):
        def fetch(_):
            raise http.client.IncompleteRead(b"{")

        self.assertEqual(check("0.1.0", fetch).status, FAILED)

    def test_a_nested_answer_does_not_overflow(self):
        self.assertEqual(check("0.1.0", lambda _: b"[" * 100_000).status, FAILED)

    def test_garbage_answer(self):
        self.assertEqual(check("0.1.0", lambda _: b"<html>").status, FAILED)
        self.assertEqual(check("0.1.0", lambda _: answer("nightly")).status, FAILED)

    def test_unreadable_own_version_asks_nothing(self):
        def fetch(_):
            raise AssertionError("must not go online")

        self.assertEqual(check("dev", fetch).status, FAILED)

    def test_the_request_names_the_program_only(self):
        sent = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, limit):
                return answer()

        def urlopen(request, timeout):
            sent.append((request, timeout))
            return Response()

        original = updates.urllib.request.urlopen
        updates.urllib.request.urlopen = urlopen
        try:
            updates.fetch_latest("0.1.0")
        finally:
            updates.urllib.request.urlopen = original
        request, timeout = sent[0]
        self.assertEqual(request.full_url, updates.LATEST_URL)
        self.assertEqual(request.get_header("User-agent"), "ContainerHelper/0.1.0")
        self.assertEqual(timeout, updates.TIMEOUT_SECONDS)

    def test_an_overlong_answer_is_not_read_whole(self):
        asked = []

        class Response:
            def __enter__(self):
                return self

            def __exit__(self, *_):
                return False

            def read(self, limit):
                asked.append(limit)
                return b"x" * limit

        original = updates.urllib.request.urlopen
        updates.urllib.request.urlopen = lambda request, timeout: Response()
        try:
            with self.assertRaises(ValueError):
                updates.fetch_latest("0.1.0")
        finally:
            updates.urllib.request.urlopen = original
        self.assertEqual(asked, [updates.MAX_ANSWER_BYTES + 1])

    def test_404_means_no_release(self):
        def urlopen(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 404, "Not Found", {}, None)

        original = updates.urllib.request.urlopen
        updates.urllib.request.urlopen = urlopen
        try:
            with self.assertRaises(NoRelease):
                updates.fetch_latest("0.1.0")
        finally:
            updates.urllib.request.urlopen = original


class ScheduleTests(unittest.TestCase):
    NOW = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

    def test_never_checked(self):
        self.assertTrue(auto_due(None, self.NOW))

    def test_once_a_day(self):
        self.assertFalse(auto_due(self.NOW - timedelta(hours=23), self.NOW))
        self.assertTrue(auto_due(self.NOW - timedelta(hours=24), self.NOW))

    def test_a_clock_set_back_does_not_silence_it(self):
        self.assertTrue(auto_due(self.NOW + timedelta(days=3), self.NOW))


class AnnounceTests(unittest.TestCase):
    def newer(self, version):
        return Outcome(NEWER, Release(version, "v", "", updates.RELEASES_PAGE))

    def test_each_version_once(self):
        self.assertTrue(worth_announcing(self.newer((0, 2, 0)), ""))
        self.assertFalse(worth_announcing(self.newer((0, 2, 0)), "0.2.0"))
        self.assertTrue(worth_announcing(self.newer((0, 3, 0)), "0.2.0"))

    def test_nothing_but_newer(self):
        for status in (CURRENT, NONE, FAILED):
            self.assertFalse(worth_announcing(Outcome(status), ""))


if __name__ == "__main__":
    unittest.main()

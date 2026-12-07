"""Checking for a newer release on GitHub.

The program only tells: the version, its notes and the link to the release
page. It downloads and replaces nothing — a portable folder is the person's
own, and an exe swapped behind their back is not what they asked for.

The source is GitHub's "latest release": the most recent published release
that is neither a draft nor a pre-release. A repository without a release
answers 404, which is not an error but "nothing to offer yet".

No Qt here: what the answer means is decided and tested without a window;
the network call is a substitutable function, and the window runs it in the
background (`ui/update_check.py`).
"""

from __future__ import annotations

import json
import re
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Callable

#: The repository whose releases are the program's versions.
REPOSITORY = "Zlatous-Illia/ContainerHelper"
LATEST_URL = f"https://api.github.com/repos/{REPOSITORY}/releases/latest"
RELEASES_PAGE = f"https://github.com/{REPOSITORY}/releases"

#: Long enough for a slow line, short enough that a check from the menu does
#: not look hung. The check runs in the background either way.
TIMEOUT_SECONDS = 10

#: GitHub's answer is a few kilobytes; anything past this is not it, and is
#: not read into memory whole.
MAX_ANSWER_BYTES = 1 << 20

#: The automatic check asks no more often than this: one request a day is
#: far below GitHub's limit for unauthenticated clients (60 an hour per
#: address), and a release a day more often is not expected.
AUTO_INTERVAL = timedelta(days=1)

#: `X.Y.Z`, with an optional leading `v` as in the tags. Anything after the
#: three numbers (`-rc1`, `+build`) makes the tag unreadable on purpose:
#: such a tag is not a release the program offers.
_VERSION = re.compile(r"v?(\d+)\.(\d+)\.(\d+)")

Version = tuple[int, int, int]

#: What the check found. Keys of the catalog are chosen from these in the
#: window, not built from them.
NEWER = "newer"
CURRENT = "current"
NONE = "none"
FAILED = "failed"


def parse_version(text: str) -> Version | None:
    """`(0, 1, 0)` from "0.1.0" or "v0.1.0"; None for anything else."""
    match = _VERSION.fullmatch(text.strip())
    if match is None:
        return None
    return tuple(int(part) for part in match.groups())  # type: ignore[return-value]


@dataclass(frozen=True)
class Release:
    version: Version
    tag: str
    #: The release text as written on GitHub, Markdown.
    notes: str
    url: str

    @property
    def name(self) -> str:
        return ".".join(str(part) for part in self.version)


@dataclass(frozen=True)
class Outcome:
    status: str
    #: The release found, for NEWER and CURRENT.
    release: Release | None = None
    #: What went wrong, for FAILED; in English, for the log and the dialog
    #: alike — it is a technical detail, not a sentence of the interface.
    error: str = ""


class NoRelease(Exception):
    """The repository has no published release."""


def parse_release(payload: object) -> Release | None:
    """A release from GitHub's answer; None if it is not one we can offer.

    A draft or a pre-release is passed over even though "latest" should not
    return them: an answer that says it is a pre-release is not offered as
    one's next version.
    """
    if not isinstance(payload, dict):
        return None
    if payload.get("draft") or payload.get("prerelease"):
        return None
    tag = payload.get("tag_name")
    if not isinstance(tag, str):
        return None
    version = parse_version(tag)
    if version is None:
        return None
    notes = payload.get("body")
    url = payload.get("html_url")
    return Release(
        version=version,
        tag=tag,
        notes=notes if isinstance(notes, str) else "",
        url=url if isinstance(url, str) and url.startswith("https://") else RELEASES_PAGE,
    )


def fetch_latest(current: str) -> bytes:
    """GitHub's answer about the latest release, as it came.

    Raises `NoRelease` on 404; anything else that went wrong on the way
    raises whatever urllib and http.client raise for it.
    """
    request = urllib.request.Request(
        LATEST_URL,
        headers={
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
            # GitHub turns away a request without one; the program's own
            # name and version, nothing about the person or the machine.
            "User-Agent": f"ContainerHelper/{current}",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=TIMEOUT_SECONDS) as response:
            body = response.read(MAX_ANSWER_BYTES + 1)
    except urllib.error.HTTPError as error:
        if error.code == 404:
            raise NoRelease() from error
        raise
    if len(body) > MAX_ANSWER_BYTES:
        raise ValueError("the answer is too long")
    return body


def check(current: str, fetch: Callable[[str], bytes] = fetch_latest) -> Outcome:
    """Compare the latest release with the running version. Never raises:
    a check that fails must not get in the way of the work."""
    mine = parse_version(current)
    if mine is None:
        return Outcome(FAILED, error=f"unreadable own version {current!r}")
    try:
        answer = fetch(current)
    except NoRelease:
        return Outcome(NONE)
    # Broad on purpose: besides OSError, a connection dropped mid-answer
    # raises http.client's own errors, and a hostile answer can make the
    # JSON parser recurse too deep. None of it may reach the window.
    except Exception as error:  # noqa: BLE001
        return Outcome(FAILED, error=str(error) or type(error).__name__)
    try:
        payload = json.loads(answer)
    except (ValueError, RecursionError):
        return Outcome(FAILED, error="the answer is not JSON")
    release = parse_release(payload)
    if release is None:
        return Outcome(FAILED, error="the answer holds no release with an X.Y.Z tag")
    if release.version > mine:
        return Outcome(NEWER, release)
    return Outcome(CURRENT, release)


def auto_due(last: datetime | None, now: datetime) -> bool:
    """Whether the automatic check should ask again.

    A last check in the future — the clock was set back — counts as due:
    otherwise the check would stay silent until the clock caught up.
    """
    if last is None or last > now:
        return True
    return now - last >= AUTO_INTERVAL


def worth_announcing(outcome: Outcome, announced: str) -> bool:
    """Whether the automatic check shows what it found.

    Only a newer release, and only once per version: the automatic check
    must not open the same window every day. The menu item always answers.
    """
    if outcome.status != NEWER or outcome.release is None:
        return False
    seen = parse_version(announced) if announced else None
    return seen is None or outcome.release.version > seen

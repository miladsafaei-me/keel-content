"""Low-level twitterapi.io client — fetch an account's recent tweets.

Per the twitterapi.io guide ("how-to-monitor-twitter-accounts-for-new-tweets-in-
real-time") the recommended pattern is advanced search with a ``from:<user>``
operator plus ``since_time``/``until_time`` unix-second bounds, paginated by
cursor. This module is HTTP-only and stores nothing — the monitor service turns
the returned tweets into ``TweetCandidate`` rows.

Set ``BLIPBIRD_API_KEY`` in the project-root ``.env`` to opt in to paid X
search. Each returned page can incur charges before candidate deduplication.
Explicit keys and ``twitterapi_API_KEY`` stay on the original service.
"""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field
from typing import Iterable

import requests

BASE_URL = "https://api.twitterapi.io"
ADVANCED_SEARCH_PATH = "/twitter/tweet/advanced_search"

# advanced_search returns ~20 tweets/page; bound total pages per account/window.
_MAX_PAGES = 25


class TwitterApiError(RuntimeError):
    """Raised when the twitterapi.io request fails after retries."""


@dataclass
class Tweet:
    """A minimal, storage-agnostic view of one tweet."""

    id: str
    text: str
    created_at: str
    url: str
    like_count: int = 0
    retweet_count: int = 0
    reply_count: int = 0
    view_count: int = 0

    @classmethod
    def from_api(cls, raw: dict, username: str) -> "Tweet":
        tweet_id = str(raw.get("id") or raw.get("id_str") or "")
        url = raw.get("url") or (
            f"https://x.com/{username}/status/{tweet_id}" if tweet_id else ""
        )
        return cls(
            id=tweet_id,
            text=raw.get("text", ""),
            created_at=raw.get("createdAt") or raw.get("created_at") or "",
            url=url,
            like_count=raw.get("likeCount", 0) or 0,
            retweet_count=raw.get("retweetCount", 0) or 0,
            reply_count=raw.get("replyCount", 0) or 0,
            view_count=raw.get("viewCount", 0) or 0,
        )


def resolve_api_key(explicit: str | None = None) -> str:
    key = (explicit or os.environ.get("twitterapi_API_KEY") or "").strip()
    if not key:
        raise TwitterApiError(
            "X search key not set. Configure BLIPBIRD_API_KEY in the project-root .env."
        )
    return key


@dataclass
class TwitterClient:
    api_key: str
    timeout: int = 20
    request_delay: float = 1.0  # seconds between paginated / per-account calls
    session: requests.Session = field(default_factory=requests.Session)
    use_blipbird: bool = False

    @classmethod
    def configured(cls, explicit: str | None = None) -> "TwitterClient":
        key = os.environ.get("BLIPBIRD_API_KEY", "").strip()
        if key and not explicit:
            return cls(api_key=key, use_blipbird=True)
        return cls(api_key=resolve_api_key(explicit))

    def __post_init__(self) -> None:
        self.session.headers.update({"X-API-Key": self.api_key})

    def fetch_recent_tweets(
        self, username: str, hours: int = 24, include_retweets: bool = False
    ) -> list[Tweet]:
        """Return tweets by ``username`` posted in the last ``hours`` hours."""
        now = int(time.time())
        since = now - hours * 3600
        username = username.lstrip("@")

        rt = "include:nativeretweets " if include_retweets else ""
        query = f"from:{username} {rt}since_time:{since} until_time:{now}".strip()

        tweets: list[Tweet] = []
        cursor: str | None = None
        seen: set[str] = set()
        for _ in range(_MAX_PAGES):
            params = {"query": query, "queryType": "Latest"}
            if cursor:
                params["cursor"] = cursor

            payload = self._get_with_retry(params)
            for raw in payload.get("tweets", []) or []:
                tweets.append(Tweet.from_api(raw, username))

            if not payload.get("has_next_page"):
                break
            cursor = payload.get("next_cursor")
            if not cursor:
                break
            if cursor in seen:
                raise TwitterApiError("Repeated X search cursor")
            seen.add(cursor)
            time.sleep(self.request_delay)

        return tweets

    def fetch_many(
        self, usernames: Iterable[str], hours: int = 24
    ) -> dict[str, list[Tweet]]:
        """Fetch recent tweets for several accounts, keyed by username."""
        out: dict[str, list[Tweet]] = {}
        for i, u in enumerate(usernames):
            if i:
                time.sleep(self.request_delay)
            out[u.lstrip("@")] = self.fetch_recent_tweets(u, hours)
        return out

    def _get_with_retry(self, params: dict, max_retries: int = 4) -> dict:
        """GET advanced_search, backing off on 429 rate-limit responses."""
        origin = "https://api.blipbird.com" if self.use_blipbird else BASE_URL
        url = f"{origin}{ADVANCED_SEARCH_PATH}"
        for attempt in range(max_retries + 1):
            resp = self.session.get(url, params=params, timeout=self.timeout, allow_redirects=False)
            if resp.status_code == 429 and attempt < max_retries:
                time.sleep(2 ** attempt)  # 1s, 2s, 4s, 8s
                continue
            if resp.status_code == 410 and not self.use_blipbird:
                raise TwitterApiError("TwitterAPI.io retired (410). Set BLIPBIRD_API_KEY.")
            if resp.status_code != 200:
                raise TwitterApiError(f"X search HTTP {resp.status_code}")
            payload = resp.json()
            if (
                not isinstance(payload, dict)
                or payload.get("status") in ("failed", "error")
                or payload.get("error")
                or not isinstance(payload.get("tweets"), list)
            ):
                raise TwitterApiError("Invalid X search response")
            return payload
        raise TwitterApiError("X search exhausted retries on 429")

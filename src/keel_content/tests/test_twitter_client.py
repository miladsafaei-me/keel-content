import os
import unittest
from unittest.mock import Mock, patch

from keel_content.twitter.client import TwitterApiError, TwitterClient


@patch.dict(os.environ, {"BLIPBIRD_API_KEY": "new", "twitterapi_API_KEY": "old"}, clear=True)
class MonitorReadTest(unittest.TestCase):
    def test_environment_reader_preserves_window_and_cursor(self):
        client = TwitterClient.configured()
        client.request_delay = 0
        first = Mock(status_code=200)
        first.json.return_value = {"tweets": [], "has_next_page": True, "next_cursor": "a+b"}
        last = Mock(status_code=200)
        last.json.return_value = {"tweets": [{"id": 42, "text": "post"}]}
        with patch.object(client.session, "get", side_effect=[first, last]) as get:
            posts = client.fetch_recent_tweets("@account")
        self.assertEqual(posts[0].id, "42")
        self.assertEqual(client.session.headers["X-API-Key"], "new")
        self.assertEqual(get.call_args.args[0], "https://api.blipbird.com/twitter/tweet/advanced_search")
        params = get.call_args.kwargs["params"]
        self.assertIn("from:account since_time:", params["query"])
        self.assertEqual(params["cursor"], "a+b")
        self.assertFalse(get.call_args.kwargs["allow_redirects"])

    def test_explicit_legacy_credential_never_changes_host(self):
        client = TwitterClient.configured("explicit")
        with patch.object(client.session, "get", return_value=Mock(status_code=410)) as get:
            with self.assertRaisesRegex(TwitterApiError, "410"):
                client.fetch_recent_tweets("account")
        get.assert_called_once()
        self.assertEqual(client.session.headers["X-API-Key"], "explicit")
        self.assertTrue(get.call_args.args[0].startswith("https://api.twitterapi.io/"))

    def test_search_failure_and_repeated_cursor_do_not_yield_candidates(self):
        client = TwitterClient.configured()
        client.request_delay = 0
        page = Mock(status_code=200)
        with patch.object(client.session, "get", return_value=page) as get:
            page.json.return_value = {"status": "error", "tweets": []}
            with self.assertRaises(TwitterApiError):
                client.fetch_recent_tweets("account")
            page.json.return_value = {"tweets": [], "has_next_page": True, "next_cursor": "same"}
            with self.assertRaisesRegex(TwitterApiError, "cursor"):
                client.fetch_recent_tweets("account")
        self.assertEqual(get.call_count, 3)

import io
import unittest
from unittest.mock import patch

from newsbot import http


class Publication(unittest.TestCase):
    def test_google_decodes_escaped_article_id(self):
        page = '<div data-n-a-id="abc" data-n-a-ts="1" data-n-a-sg="sig">'
        response = io.BytesIO(br'["garturlres","https://abcnews.com/story?id\\u003d138245320"]')
        with patch.object(http, "fetch") as fetch, patch("urllib.request.urlopen", return_value=response):
            fetch.return_value.text.return_value = page
            self.assertEqual(http.google_news_url("https://news.google.com/articles/abc"),
                             "https://abcnews.com/story?id=138245320")

    def test_private_destinations_never_requested(self):
        with patch("socket.gethostbyname", return_value="127.0.0.1"), patch("subprocess.run") as run:
            self.assertEqual(http.publisher_html("https://example.com/news"), "")
            run.assert_not_called()

    def test_related_video_does_not_date_an_undated_article(self):
        from newsbot.publication import original_date
        page = '<script type="application/ld+json">{"@type":"VideoObject","datePublished":"2026-12-19T10:00:00Z"}</script>'
        self.assertIsNone(original_date(page))

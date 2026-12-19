"""Read publication timestamps from publisher metadata, ignoring revision dates."""
import json
from datetime import datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urldefrag


class Publication(HTMLParser):
    def __init__(self, url):
        super().__init__()
        self.url = urldefrag(url).url
        self.dates = []
        self.in_body = False
        self.structured = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "script":
            self.structured = values.get("type") == "application/ld+json"
        if tag == "body":
            self.in_body = True
        if tag == "meta" and not self.in_body and values.get("property") == "article:published_time":
            self.dates.append(values.get("content"))

    def handle_endtag(self, tag):
        if tag == "script":
            self.structured = False

    def handle_data(self, data):
        if not self.structured:
            return
        try:
            root = json.loads(data)
        except (ValueError, RecursionError):
            return
        nodes = root if isinstance(root, list) else [root]
        for node in nodes:
            if isinstance(node, dict):
                if isinstance(node.get("@graph"), list):
                    nodes.extend(node["@graph"])
                kinds = node.get("@type")
                if not isinstance(kinds, list):
                    kinds = [kinds]
                if "datePublished" in node and any(
                        isinstance(kind, str) and kind.endswith(("Article", "BlogPosting"))
                        for kind in kinds):
                    page = node.get("mainEntityOfPage")
                    if isinstance(page, dict):
                        page = page.get("@id") or page.get("id")
                    link = node.get("url") or page or node.get("@id")
                    if isinstance(link, str) and urldefrag(link).url == self.url:
                        self.dates.append(node["datePublished"])


def original_date(html, url):
    parser = Publication(url)
    try:
        parser.feed(html)
        dates = [datetime.fromisoformat(value.replace("Z", "+00:00")) for value in parser.dates]
        if dates and all(date.tzinfo for date in dates):
            return min(dates).astimezone(timezone.utc).isoformat()
    except (AssertionError, AttributeError, ValueError, OverflowError):
        pass
    return None

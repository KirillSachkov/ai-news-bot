"""Read publication timestamps from publisher metadata, ignoring revision dates."""
import json
from datetime import datetime, timezone
from html.parser import HTMLParser


class Publication(HTMLParser):
    def __init__(self):
        super().__init__()
        self.dates = []
        self.structured = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "script":
            self.structured = values.get("type") == "application/ld+json"
        if tag == "meta" and (values.get("property") == "article:published_time"
                              or values.get("itemprop") == "datePublished"):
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
                    self.dates.append(node["datePublished"])


def original_date(html):
    parser = Publication()
    try:
        parser.feed(html)
        dates = [datetime.fromisoformat(value.replace("Z", "+00:00")) for value in parser.dates]
        if dates and all(date.tzinfo for date in dates):
            return min(dates).astimezone(timezone.utc).isoformat()
    except (AssertionError, AttributeError, ValueError, OverflowError):
        pass
    return None

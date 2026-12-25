"""Read publication timestamps from publisher metadata, ignoring revision dates."""
import json
from datetime import date, datetime, timezone
from html.parser import HTMLParser
from urllib.parse import urldefrag


class Publication(HTMLParser):
    def __init__(self, url):
        super().__init__()
        self.url = urldefrag(url).url
        self.dates = []
        self.paragraphs = []
        self.in_paragraph = False
        self.in_body = False
        self.structured = False

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "script":
            self.structured = values.get("type") == "application/ld+json"
        if tag == "p":
            self.in_paragraph = True
            self.paragraphs.append([])
        if tag == "body":
            self.in_body = True
        if tag == "meta" and not self.in_body and values.get("property") == "article:published_time":
            self.dates.append(values.get("content"))

    def handle_endtag(self, tag):
        if tag == "p":
            self.in_paragraph = False
        if tag == "script":
            self.structured = False

    def handle_data(self, data):
        if self.in_paragraph and not self.structured:
            self.paragraphs[-1].append(data)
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
    return article(html, url)[0]


def calendar_date(html, url):
    """The earliest day the publisher states, for pages without an exact time."""
    parser = Publication(url)
    try:
        parser.feed(html)
        return min((date.fromisoformat(value[:10]) for value in parser.dates), default=None)
    except (AssertionError, AttributeError, TypeError, ValueError):
        return None


def article(html, url):
    parser = Publication(url)
    try:
        parser.feed(html)
        dates = [datetime.fromisoformat(value.replace("Z", "+00:00")) for value in parser.dates]
        if dates and all(date.tzinfo for date in dates):
            paragraphs = ("".join(parts).strip() for parts in parser.paragraphs)
            text = "\n".join(p for p in paragraphs if len(p) > 20)
            return min(dates).astimezone(timezone.utc).isoformat(), text
    except (AssertionError, AttributeError, ValueError, OverflowError):
        pass
    return None, ""

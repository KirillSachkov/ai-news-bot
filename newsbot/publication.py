"""Read publication timestamps from publisher metadata, ignoring revision dates."""
import json
import re
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urldefrag


def same_page(link, url):
    return urldefrag(link).url.rstrip("/") == urldefrag(url).url.rstrip("/")


class Publication(HTMLParser):
    def __init__(self, url):
        super().__init__()
        self.url = url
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
                    if isinstance(link, str) and same_page(link, self.url):
                        self.dates.append(node["datePublished"])


def original_date(html, url):
    return article(html, url)[0]


def parse_stamp(value):
    """Python 3.9 reads neither compact offsets nor short fractions."""
    value = re.sub(r"(:\d\d)[.,]\d+", r"\1", value.strip().replace("Z", "+00:00"))
    return datetime.fromisoformat(re.sub(r"([+-]\d\d)(\d\d)$", r"\1:\2", value) if "T" in value else value)


def publication_dates(html, url):
    """Split stated dates into exact times and calendar days. Raise on unusable markup."""
    parser = Publication(url)
    parser.feed(html)
    times, days, unreadable = [], [], 0
    for value in parser.dates:
        try:
            stamp = parse_stamp(value)
        except (AttributeError, ValueError):
            unreadable += 1
            continue
        if stamp.tzinfo:
            times.append(stamp)
        else:
            days.append(stamp.date())
    # An older calendar day contradicts the exact time. One day is a time zone.
    if times and days and min(days) < min(times).astimezone(timezone.utc).date() - timedelta(days=1):
        times = []
    return parser, times, days, unreadable


def calendar_date(html, url):
    """The earliest stated day, None when the page states none.

    Raise ValueError for a stated but unreadable date: it is not a missing one.
    """
    try:
        _, _, days, unreadable = publication_dates(html, url)
    except (AssertionError, OverflowError) as exc:
        raise ValueError("unreadable page") from exc
    if unreadable:
        raise ValueError("unreadable publication date")
    return min(days, default=None)


def article(html, url):
    try:
        parser, times, _, _ = publication_dates(html, url)
        if times:
            paragraphs = ("".join(parts).strip() for parts in parser.paragraphs)
            text = "\n".join(p for p in paragraphs if len(p) > 20)
            return min(times).astimezone(timezone.utc).isoformat(), text
    except (AssertionError, ValueError, OverflowError):
        pass
    return None, ""

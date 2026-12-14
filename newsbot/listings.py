"""Read dated cards from public newsroom HTML without executing page scripts."""
import re
from html.parser import HTMLParser
from urllib.parse import urljoin, urlsplit

from .feeds import publication_date

_MONTHS = "Jan Feb Mar Apr May Jun Jul Aug Sep Oct Nov Dec".split()


def calendar_date(text):
    match = re.fullmatch(r"([A-Z][a-z]{2})[a-z]* (\d{1,2}), (\d{4})", text)
    if match and match[1] in _MONTHS:
        return "%s-%02d-%02d" % (match[3], _MONTHS.index(match[1]) + 1, int(match[2]))


class Listing(HTMLParser):
    def __init__(self, source):
        super().__init__()
        self.base = source["url"]
        self.host = urlsplit(self.base).hostname
        self.items = {}
        self.card = None

    def starts_card(self, tag, attrs):
        if self.host == "openai.com":
            return tag == "a" and re.fullmatch(r"/index/[\w-]+/?", attrs.get("href") or "")
        if self.host == "www.anthropic.com":
            return tag == "article" or (tag == "li" and "data-listing-row" in attrs)
        if self.host == "www.uber.com":
            return tag == "div" and attrs.get("data-testid") == "newsroom-article-feed-card"

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.starts_card(tag, attrs):
            self.card, self.depth = tag, 0
            self.anchor = self.url = self.title = self.stamp = ""
            self.heading = self.time = self.metadata = False
        if not self.card:
            return
        if tag == self.card:
            self.depth += 1
        if tag == "a":
            self.anchor = attrs.get("href") or ""
        elif self.host == "openai.com" and tag == "p":
            self.metadata = True
        elif tag in ("h2", "h3"):
            self.heading = True
            self.heading_text = ""
        elif tag == "time":
            self.time = True
            self.stamp = attrs.get("datetime") or ""

    def handle_data(self, data):
        if not self.card or self.lasttag in ("script", "style"):
            return
        if self.time or self.host == "www.uber.com":
            self.stamp = self.stamp or calendar_date(data.strip())
        if self.time or self.metadata:
            return
        if self.host == "www.anthropic.com":
            if not self.heading:
                return
            self.heading_text += data
        if not self.anchor:
            return
        url = urljoin(self.base, self.anchor)
        if urlsplit(url).netloc == self.host and url.startswith("https://") and self.url in ("", url):
            self.url = url
            if self.host != "www.anthropic.com":
                self.title += data

    def handle_endtag(self, tag):
        if not self.card:
            return
        if tag == "a":
            # Responsive layouts can repeat the same headline in a hidden detail panel.
            if self.title.strip():
                self.metadata = True
            self.anchor = ""
        elif tag in ("h2", "h3"):
            if self.host == "www.anthropic.com" and self.heading and self.url and not self.metadata:
                self.title = self.heading_text
                self.metadata = True
            self.heading = False
        elif tag == "time":
            self.time = False
        if tag == self.card:
            self.depth -= 1
            if not self.depth:
                self.card = None
                published, extra = publication_date(self.stamp)
                self.title = " ".join(self.title.split())
                if self.title and published:
                    self.items[self.url] = dict(uid=self.url, url=self.url, title=self.title,
                                                summary="", published=published, extra=extra)

    def parse(self, body):
        if self.host == "api-docs.deepseek.com":
            return DeepSeekUpdates(self.base).parse(body)
        self.feed(body.decode("utf-8"))
        self.close()
        if not self.items:
            raise ValueError("no dated articles in listing")
        return list(self.items.values())


class DeepSeekUpdates(HTMLParser):
    """The changelog groups model and unrelated API changes under each date."""

    def __init__(self, base):
        super().__init__()
        self.base = base
        self.day = None
        self.heading = None
        self.items = []

    def handle_starttag(self, tag, attrs):
        if tag in ("h2", "h3"):
            self.heading = tag
            self.text = ""
            self.anchor = False
            if tag == "h2":
                self.day = None
        elif tag == "a":
            self.anchor = True

    def handle_data(self, data):
        if self.heading and not self.anchor:
            self.text += data

    def handle_endtag(self, tag):
        if tag == "a":
            self.anchor = False
        if tag != self.heading:
            return
        data = self.text.strip()
        if self.heading == "h2":
            date = re.fullmatch(r"Date: (\d{4}-\d{2}-\d{2})", data)
            self.day = date[1] if date else None
        if self.heading == "h3" and self.day:
            model = re.fullmatch(r"(DeepSeek-[VR]\d+(?:\.\d+)*(?:-(?:Pro|Flash|\d{4}))*)(?: Update| Release)?",
                                 data, re.I)
            published, extra = publication_date(self.day)
            if model and published:
                url = f"{self.base}?model={model[1]}&date={self.day}#date-{self.day}"
                self.items.append(dict(uid=url, url=url, published=published, extra=extra,
                                       title=data, summary=""))
        self.heading = None

    def parse(self, body):
        self.feed(body.decode("utf-8"))
        self.close()
        if not self.items:
            raise ValueError("no dated DeepSeek models in changelog")
        return self.items

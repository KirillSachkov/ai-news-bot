"""Observe recurring USD subscription prices on publisher-owned pages."""
from html.parser import HTMLParser
import json
import re

from . import http
from .store import utc_now


class VisibleText(HTMLParser):
    def __init__(self):
        super().__init__()
        self.tokens = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("style", "script"):
            self.hidden += 1

    def handle_endtag(self, tag):
        if tag in ("style", "script"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden and data.strip():
            self.tokens.append(" ".join(data.split()))


def observations(source, html):
    parser = VisibleText()
    parser.feed(html)
    prices = {}
    for i, word in enumerate(parser.tokens):
        if word not in source["plans"] or word in prices:
            continue
        # Only adjacent, explicit monthly quotes. Annual prices, seat quotes
        # and missing units are not comparable.
        for j in range(i + 1, min(i + 9, len(parser.tokens) - 1)):
            token = parser.tokens[j]
            if token in source["plans"]:
                break
            if (re.fullmatch(r"\$\d+(?:\.\d+)?", token) and
                    parser.tokens[j + 1].lower() in {"/month", "per month", "if billed monthly."}):
                prices[word] = token
                break
    if set(prices) != set(source["plans"]):
        raise ValueError("incomplete monthly USD price table")
    return prices


def snapshot(source):
    result = http.fetch(source["url"], extra_headers={"Accept-Language":"en-US,en;q=0.8"})
    if not result.ok:
        raise ValueError(result.error or "pricing HTTP %s" % result.status)
    return observations(source, result.text())


def changes(store, source, observed):
    """Persist the new baseline only after all new quotes exist in the queue."""
    key = "price_snapshot:" + source["name"]
    old = json.loads(store.kv_get(key, "{}"))
    now = utc_now()
    items = []
    revision = old.get("revision", 0) + 1
    previous = old.get("prices", {})
    for plan, price in observed.items():
        if plan not in previous or price == previous[plan]:
            continue
        title = "%s %s: %s → %s в месяц" % (source["product"], plan, previous[plan], price)
        item = {"uid":"price:%s:%s:%s" % (source["name"], revision, plan),
                "source":source["name"], "source_group":"pricing", "title":title,
                "url":source["url"], "summary":"Публичный тариф в USD при помесячной оплате. "
                "Предыдущее наблюдение: %s. Изменение обнаружено: %s." % (old["at"],now),
                "published":now, "extra":{"price_change":True}}
        if not store.exists(item["uid"]):
            if store.add_item(item) is None:
                raise RuntimeError("could not persist price change")
            items.append(item)
    store.kv_set(key, json.dumps({"prices":observed, "at":now,
                                 "revision":revision if observed != previous else old["revision"]}))
    return items

"""Source adapters: feeds, official free APIs, and Telegram web previews.

Every adapter returns a list of normalized item dicts:

    {"uid", "title", "url", "summary", "published", "extra"}

`uid` must be stable across runs (it is the deduplication key), `published` is an
ISO-8601 UTC string or None, and `extra` carries adapter-specific ranking hints
(points, likes, comments) that the scorer may use.

Notes learned the hard way while testing live sources:
  * some feeds (xcancel) return valid XML preceded by whitespace, which makes a
    strict parser fail with "XML declaration not at start of entity" - so the
    payload is left-stripped (and BOM-stripped) before parsing;
  * mirrors and CDNs sometimes answer with an HTML error page and HTTP 200, so a
    non-feed body is reported as such instead of as a mysterious parse error;
  * Telegram's public preview page is HTML and is parsed by regex, because the
    widget markup is stable while its surrounding layout is not.
"""

from __future__ import annotations

import html
import json
import re
import time
import xml.etree.ElementTree as ET
from datetime import date, datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlencode

from .http import fetch, fetch_json


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #

_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\r\f\v]+")
_BLANK_RE = re.compile(r"\n{3,}")


def strip_html(value):
    if not value:
        return ""
    text = _TAG_RE.sub(" ", value)
    text = html.unescape(text)
    text = _WS_RE.sub(" ", text)
    text = _BLANK_RE.sub("\n\n", text)
    return text.strip()


def local_name(tag):
    return tag.rsplit("}", 1)[-1]


def to_iso(value):
    """Best-effort parse of RFC-822 or ISO-8601 timestamps to ISO UTC."""
    if not value:
        return None
    value = value.strip()
    try:
        parsed = parsedate_to_datetime(value)
        if parsed is not None:
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
    except (TypeError, ValueError, IndexError):
        pass
    candidate = value.replace("Z", "+00:00")
    try:
        parsed = datetime.fromisoformat(candidate)
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed.astimezone(timezone.utc).isoformat(timespec="seconds")
    except ValueError:
        return None


def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# --------------------------------------------------------------------------- #
# RSS / Atom (plain feeds, GitHub release feeds, Google News, YouTube channels,
# vendor blogs, media categories)
# --------------------------------------------------------------------------- #

def publication_date(stamp):
    stamp = (stamp or "").strip()
    if re.fullmatch(r"\d{8}", stamp):
        stamp = f"{stamp[:4]}-{stamp[4:6]}-{stamp[6:]}"
    try:
        date.fromisoformat(stamp)
        precision = {"date_precision": "day"}
    except ValueError:
        precision = {}
    return to_iso(stamp), precision


def article_context(text, limit=6000):
    """Keep short pieces intact. For long pieces select evidence in source order."""
    if len(text) <= limit:
        return text
    parts = list(dict.fromkeys(re.split(r"(?<=[.!?])\s+|\n+", text)))
    def relevance(i):
        line = parts[i]
        return (10 * bool(re.search(r"between \d+ and \d+|in any given hour|human messages|"
                                    r"roadmaps?|active subagents|per (?:day|hour)|doubling every", line, re.I))
                + 6 * bool(re.search(r"\d,\d{3}|percentile|median|\d+[-–]\d+ months|\d+%", line, re.I))
                + 6 * (i < 2) + 2 * bool(re.search(r"\d+(?:[.,-]\d+)?(?:%|x|\b)", line))
                + len(set(re.findall(r"monitor|control|agent|test|result|measur|plan|roadmap|"
                                     r"limitation|compared|month|week|evidence|instead", line.lower()))))
    chosen = {}
    remaining = limit
    for i in sorted(range(len(parts)), key=relevance, reverse=True):
        line = parts[i].strip()[:1000]
        if line and len(line) < remaining:
            chosen[i] = line
            remaining -= len(line) + 1
    return "\n".join(chosen[i] for i in sorted(chosen))


def parse_feed(payload, author=False, extended=False):
    """Parse RSS 2.0 or Atom into normalized items.

    Raises ValueError with a readable message when the body is not a feed.
    """
    raw = payload if isinstance(payload, bytes) else payload.encode("utf-8")
    raw = raw.lstrip()
    if raw.startswith(b"\xef\xbb\xbf"):
        raw = raw[3:].lstrip()
    head = raw[:400].lower()
    if head.startswith(b"<!doctype html") or head.startswith(b"<html"):
        raise ValueError("body is an HTML page, not a feed "
                         "(mirror or CDN returned an error page)")
    if not raw.startswith(b"<"):
        raise ValueError("body does not start with XML/HTML markup: %r"
                         % raw[:60])
    try:
        root = ET.fromstring(raw)
    except ET.ParseError as exc:
        raise ValueError("invalid feed XML: %s" % exc)
    if local_name(root.tag).lower() not in ("rss", "feed", "rdf"):
        raise ValueError("XML root is not RSS/Atom: %s" % local_name(root.tag))

    items = []
    for element in root.iter():
        if local_name(element.tag) not in ("item", "entry"):
            continue

        children = {}
        links = []
        for child in list(element):
            name = local_name(child.tag).lower()
            if name == "link":
                href = child.get("href")
                rel = child.get("rel") or "alternate"
                if href:
                    if rel == "alternate":
                        links.insert(0, href)
                    else:
                        links.append(href)
                elif (child.text or "").strip():
                    links.append(child.text.strip())
                continue
            if name == "category":
                continue
            value = " ".join(child.itertext()).strip()
            if name not in children and value:
                children[name] = value

        title = strip_html(children.get("title", ""))
        if not title:
            continue

        url = ""
        for candidate in links:
            if candidate.startswith("http"):
                url = candidate
                break
        if not url:
            guid = children.get("guid") or children.get("id") or ""
            if guid.startswith("http"):
                url = guid

        summary = strip_html(
            children.get("description")
            or children.get("summary")
            or children.get("content")
            or children.get("encoded")
            or next((" ".join(child.itertext()) for child in element.iter()
                     if local_name(child.tag).lower() == "description"), "")
            or ""
        )
        if author or extended:
            body = max((summary, strip_html(children.get("content")), strip_html(children.get("encoded"))), key=len)
            summary = article_context(body) if author else body[:1200]
        elif len(summary) > 600:
            summary = summary[:597].rstrip() + "..."

        stamp = (
            children.get("pubdate")
            or children.get("published")
            or children.get("updated")
            or children.get("date")
            or ""
        )

        published, precision = publication_date(stamp)
        if author and summary:
            precision.update(author_article=True, summary_truncated=len(body) > len(summary))
            if published and re.search(r"(?:T| )00:00:00", stamp):
                precision["date_precision"] = "day"
        uid = children.get("guid") or children.get("id") or url or title
        items.append({
            "uid": uid.strip(),
            "title": title,
            "url": url,
            "summary": summary,
            "published": published,
            "extra": precision,
        })
    return items


def rss(url, limit=None, etag=None, last_modified=None):
    return _read_feed(url, limit, etag, last_modified, parse_feed)


def _read_feed(url, limit, etag, last_modified, parse, **options):
    """Fetch and parse a feed, asking the server not to resend what we have.

    The validators matter more than they look: the fast lane polls a handful of
    feeds every ninety seconds, and without a conditional request that is a full
    download of every feed, every time, for everyone involved.
    """
    result = fetch(url, etag=etag, last_modified=last_modified, **options)
    if result.not_modified:
        return [], None, {"not_modified": True}
    if not result.ok:
        return [], result.error or ("HTTP %s" % result.status), {}
    try:
        items = parse(result.body)
    except ValueError as exc:
        return [], str(exc), {}
    if limit:
        try:
            items = sorted(items, key=lambda i: i.get("published") or "", reverse=True)[:int(limit)]
        except (TypeError, ValueError):
            pass
    validators = {
        "etag": result.header("ETag"),
        "last_modified": result.header("Last-Modified"),
    }
    return items, None, validators


# --------------------------------------------------------------------------- #
# Hacker News (Algolia API, free, no key)
# --------------------------------------------------------------------------- #

def _hn(tags, limit, by_date=False, query=None):
    endpoint = "search_by_date" if by_date else "search"
    url = ("https://hn.algolia.com/api/v1/%s?tags=%s&hitsPerPage=%d"
           % (endpoint, tags, limit))
    if query:
        url += "&" + urlencode({"query": query})
    data, error = fetch_json(url)
    if error:
        return [], error
    items = []
    for hit in data.get("hits") or []:
        title = hit.get("title") or hit.get("story_title") or ""
        if not title:
            continue
        object_id = hit.get("objectID") or ""
        link = hit.get("url") or "https://news.ycombinator.com/item?id=%s" % object_id
        items.append({
            "uid": "hn:%s" % object_id,
            "title": strip_html(title),
            "url": link,
            "summary": strip_html(hit.get("story_text") or "")[:600],
            "published": to_iso(hit.get("created_at")),
            "extra": {
                "points": hit.get("points") or 0,
                "comments": hit.get("num_comments") or 0,
            },
        })
    return items, None


def hn_front_page(limit=25):
    return _hn("front_page", limit)


def hn_show(limit=20):
    # by_date, because relevance sorting returns months-old Show HN posts
    return _hn("show_hn", limit, by_date=True)


# --------------------------------------------------------------------------- #
# Hugging Face (public API, no key)
# --------------------------------------------------------------------------- #

def hf_daily_papers(limit=20):
    data, error = fetch_json("https://huggingface.co/api/daily_papers?limit=%d" % limit)
    if error:
        return [], error
    if not isinstance(data, list):
        return [], "unexpected payload"
    items = []
    for entry in data:
        paper = entry.get("paper") or {}
        paper_id = paper.get("id") or entry.get("id") or ""
        title = paper.get("title") or ""
        if not paper_id or not title:
            continue
        summary = strip_html(paper.get("summary") or "")
        if len(summary) > 400:
            summary = summary[:397].rstrip() + "..."
        items.append({
            "uid": "hf-paper:%s" % paper_id,
            "title": title.strip(),
            "url": "https://huggingface.co/papers/%s" % paper_id,
            "summary": summary,
            "published": to_iso(paper.get("publishedAt") or entry.get("publishedAt")),
            "extra": {"points": paper.get("upvotes") or 0},
        })
    return items, None


def hf_trending_models(limit=15):
    url = ("https://huggingface.co/api/models?sort=trendingScore&direction=-1"
           "&limit=%d" % limit)
    data, error = fetch_json(url)
    if error:
        return [], error
    if not isinstance(data, list):
        return [], "unexpected payload"
    items = []
    for model in data:
        model_id = model.get("id") or model.get("modelId") or ""
        if not model_id:
            continue
        items.append({
            "uid": "hf-model:%s" % model_id,
            "title": "New/trending model: %s" % model_id,
            "url": "https://huggingface.co/%s" % model_id,
            "summary": ("pipeline: %s; likes: %s; downloads: %s"
                        % (model.get("pipeline_tag") or "n/a",
                           model.get("likes") or 0, model.get("downloads") or 0)),
            "published": to_iso(model.get("createdAt")),
            "extra": {"points": model.get("likes") or 0,
                      "discovery_kind": "model",
                      "downloads": model.get("downloads") or 0},
        })
    return items, None


# --------------------------------------------------------------------------- #
# Telegram public web previews: https://t.me/s/<channel>
# --------------------------------------------------------------------------- #

_MESSAGE_RE = re.compile(
    r'<div class="tgme_widget_message[^"]*"[^>]*data-post="([^"]+)"(.*?)'
    r'(?=<div class="tgme_widget_message |</section>)',
    re.S,
)
_TIME_RE = re.compile(r'<time datetime="([^"]+)"')
_TEXT_RE = re.compile(
    r'<div class="tgme_widget_message_text[^"]*"[^>]*>(.*?)</div>\s*'
    r'(?:<div class="tgme_widget_message_(?:footer|reply_markup)|\Z)',
    re.S,
)
_HREF_RE = re.compile(r'href="([^"]+)"')
_ERID_RE = re.compile(r"\berid\b|Реклама", re.I)


def telegram_web(channel, limit=20):
    result = fetch("https://t.me/s/%s" % channel.lstrip("@"))
    if not result.ok:
        return [], result.error or ("HTTP %s" % result.status)
    page = result.text()
    if "tgme_widget_message" not in page:
        return [], "no message markup on the preview page (channel private or renamed?)"
    items = []
    for match in _MESSAGE_RE.finditer(page):
        post_path = match.group(1)
        block = match.group(2)
        try:
            post_id = int(post_path.split("/")[-1])
        except (ValueError, IndexError):
            continue

        text_match = _TEXT_RE.search(block)
        raw_text = text_match.group(1) if text_match else ""
        text = strip_html(raw_text)
        if not text:
            continue

        time_match = _TIME_RE.search(block)
        published = to_iso(time_match.group(1)) if time_match else None

        title = text.split("\n", 1)[0].strip()
        if len(title) > 140:
            title = title[:137].rstrip() + "..."

        links = [href for href in _HREF_RE.findall(raw_text)
                 if href.startswith("http") and "t.me/" not in href]
        summary = " ".join(text.split())
        if len(summary) > 400:
            summary = summary[:397].rstrip() + "..."
        items.append({
            "uid": "tg:%s/%d" % (channel, post_id),
            "title": title,
            "url": "https://t.me/%s/%d" % (channel, post_id),
            "summary": summary,
            "published": published,
            "extra": {"is_ad": bool(_ERID_RE.search(text)),
                      "outbound": len(set(links)),
                      # Persisted on purpose: these channels quote primary
                      # sources, and their x.com links are the cheapest X
                      # discovery channel available (see x_sources.mine_links).
                      "links": list(dict.fromkeys(links))[:12]},
        })
    return sorted(items, key=lambda i: i.get("published") or "", reverse=True)[:limit], None


# --------------------------------------------------------------------------- #
# GitHub: new repositories gaining stars fast (official search API)
# --------------------------------------------------------------------------- #

def _curl_json(url, headers, timeout=25):
    """Fetch JSON through the curl binary. Returns (data, error).

    Only for anonymous GitHub search: from the production host GitHub turns
    away part of the stdlib requests with 403 "rate limit exceeded", while curl
    from the same host, in the same minute and against the same counter, gets
    200. Never called with a token, so nothing secret reaches argv, which
    every user of the box can read through ps.
    """
    import json
    import shutil
    import subprocess

    from .http import USER_AGENT, remaining_timeout

    curl = shutil.which("curl")
    if not curl:
        return None, "curl not found"
    try:
        timeout = remaining_timeout(timeout)
    except TimeoutError as exc:
        return None, str(exc)
    command = [curl, "-sS", "--max-time", str(timeout), "-A", USER_AGENT,
               "-w", "\n%{http_code}"]
    for key, value in headers.items():
        command += ["-H", "%s: %s" % (key, value)]
    command.append(url)
    try:
        done = subprocess.run(command, capture_output=True, text=True,
                              timeout=remaining_timeout(timeout))
    except (OSError, subprocess.SubprocessError) as exc:
        return None, "curl failed: %s" % exc
    body, _, status = done.stdout.rpartition("\n")
    status = status.strip()
    if done.returncode != 0 or status != "200":
        return None, "curl HTTP %s" % (status or "exit %s" % done.returncode)
    try:
        return json.loads(body), None
    except ValueError as exc:
        return None, "invalid JSON from curl: %s" % exc


def github_rising(days=7, min_stars=150, limit=20, token=None, topic=None):
    """Repositories created in the last `days`, most starred first.

    "A useful free tool you can take today" is the most frequent rubric of the
    reference channels, and github.com is the domain @codecamp links most (64
    of 361 posts), yet no other source brings such finds. A young repository
    entering this list is a discovery candidate. `published` stays the real
    creation date; Store records first discovery separately and only repeated
    observations can establish growth in interest.

    Anonymous search works from a laptop but not reliably from a server: from
    the production host GitHub refuses part of the stdlib requests with 403
    "rate limit exceeded" while curl on the same host goes through. Without a
    token such a refusal is retried once through curl (see _curl_json). With a
    token (GITHUB_TOKEN in .env, fine-grained, no permissions needed) requests
    are authenticated, leave the anonymous pool and never touch curl.
    `token=""` means "no token" and skips the environment.
    """
    import os

    token = os.environ.get("GITHUB_TOKEN", "") if token is None else token
    headers = {"Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    if token:
        headers["Authorization"] = "Bearer %s" % token
    since = datetime.fromtimestamp(time.time() - days * 86400, tz=timezone.utc)
    url = ("https://api.github.com/search/repositories?q=created:>%s+stars:>=%d"
           "&sort=stars&order=desc&per_page=%d"
           % (since.strftime("%Y-%m-%d"), int(min_stars), int(limit)))
    if topic:
        from urllib.parse import quote
        url = url.replace("&sort=", "+topic:%s&sort=" % quote(topic, safe=""))
    data, error = fetch_json(url, extra_headers=headers)
    if error in ("HTTP 403", "HTTP 429") and not token:
        data, curl_error = _curl_json(url, headers)
        if curl_error:
            return [], ("GitHub rate limit for this host's IP (%s, %s); set GITHUB_TOKEN in .env"
                        % (error, curl_error))
        error = None
    if error:
        return [], error
    if not isinstance(data, dict):
        return [], "unexpected payload"
    items = []
    for repo in data.get("items") or []:
        name = repo.get("full_name") or ""
        if not name or repo.get("fork") or repo.get("archived"):
            continue
        description = strip_html(repo.get("description") or "")
        stars = repo.get("stargazers_count") or 0
        title = "%s: %s" % (name, description) if description else name
        if len(title) > 140:
            title = title[:137].rstrip() + "..."
        topics = ", ".join((repo.get("topics") or [])[:8])
        summary = ("New GitHub repository, created %s, %s stars. Language: %s.%s %s"
                   % ((repo.get("created_at") or "")[:10], stars,
                      repo.get("language") or "n/a",
                      (" Topics: %s." % topics) if topics else "", description)).strip()
        items.append({
            "uid": "gh-repo:%s" % name.lower(),
            "title": title,
            "url": repo.get("html_url") or "https://github.com/%s" % name,
            "summary": summary[:600],
            "published": to_iso(repo.get("created_at")),
            "extra": {"points": stars, "discovery_kind": "project",
                      "created_at": repo.get("created_at"),
                      "language": repo.get("language")},
        })
    return items, None


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #

def public_projects(body, source):
    rows = json.loads(body)
    if not isinstance(rows, list):
        raise ValueError("expected a public project list")
    spaces = source["type"] == "hf_spaces"
    items = []
    for row in rows:
        if not isinstance(row, dict) or row.get("private") or row.get("fork") or row.get("archived"):
            continue
        name = row.get("id" if spaces else "full_name")
        stamp = row.get("createdAt" if spaces else "created_at")
        published = to_iso(stamp) if isinstance(stamp, str) else None
        if not published or not isinstance(name, str) or not re.fullmatch(r"[\w-]+/[\w.-]+", name):
            continue
        if spaces:
            url = "https://huggingface.co/spaces/" + name
            title = "Hugging Face Space: " + name
            summary = "Interactive demo (%s), %s likes" % (row.get("sdk") or "web", row.get("likes") or 0)
            uid = "hf-space:" + name
        else:
            if "/orgs/" + name.partition("/")[0].lower() + "/" not in source["url"].lower():
                continue
            url = "https://github.com/" + name
            summary = strip_html(row.get("description") or "")[:600]
            title = name + (": " + summary[:130] if summary else "")
            uid = "gh-repo:" + name.lower()
        items.append(dict(uid=uid, title=title, url=url, published=published, summary=summary, extra={}))
    return items


ADAPTERS = {
    "github_rising": lambda source: github_rising(source.get("days", 7),
                                                  source.get("min_stars", 150),
                                                  source.get("limit", 20),
                                                  topic=source.get("topic")),
    "rss": lambda source: rss(source["url"], source.get("limit")),
    "hn_front_page": lambda source: hn_front_page(source.get("limit", 25)),
    "hn_new": lambda source: _hn("story", source.get("limit", 40), by_date=True),
    "hn_topic": lambda source: _hn("story", source.get("limit", 25), by_date=True, query=source["query"]),
    "hn_show": lambda source: hn_show(source.get("limit", 20)),
    "hf_daily_papers": lambda source: hf_daily_papers(source.get("limit", 20)),
    "hf_trending_models": lambda source: hf_trending_models(source.get("limit", 15)),
    "telegram_web": lambda source: telegram_web(source["channel"], source.get("limit", 20)),
}


VALIDATED_LISTINGS = ("listing", "github_org", "hf_spaces")


def collect(source):
    """Run one source. Returns (items, error)."""
    kind = source.get("type")
    if kind in VALIDATED_LISTINGS:
        return collect_with_validators(source)[:2]
    adapter = ADAPTERS.get(kind)
    if adapter is None:
        return [], "unknown source type: %s" % kind
    return adapter(source)


def collect_with_validators(source, etag=None, last_modified=None):
    """Like collect(), but also returns HTTP cache validators when available."""
    if source.get("type") in VALIDATED_LISTINGS:
        from functools import partial
        from .listings import Listing
        from .http import request_budget
        parser = Listing(source).parse if source["type"] == "listing" else partial(public_projects, source=source)
        with request_budget(8):
            return _read_feed(source["url"], source.get("limit"), etag, last_modified,
                              parser, timeout=8, retries=0)
    if source.get("type") == "rss" and source.get("ai_only"):
        from .score import ai_subject
        def ai_posts(data):
            return [item for item in parse_feed(data, extended=True) if ai_subject(item)]
        return _read_feed(source["url"], source.get("limit"), etag, last_modified,
                          ai_posts, timeout=8, retries=0)
    if source.get("type") == "rss" and source.get("author_article"):
        from .http import request_budget
        with request_budget(8):
            return _read_feed(source["url"], source.get("limit"), etag, last_modified,
                              lambda data: parse_feed(data, author=True), timeout=8, retries=0)
    if source.get("type") == "rss":
        items, error, validators = rss(source["url"], source.get("limit"),
                                      etag=etag, last_modified=last_modified)
        if source.get("title_prefix"):
            for item in items:
                item["title"] = "%s: %s" % (source["title_prefix"], item["title"])
        return items, error, validators
    items, error = collect(source)
    return items, error, {}


def astra_examples():
    """Read one public catalogue page. Never fetch submissions or store their URLs."""
    from urllib.parse import urlsplit
    result = fetch("https://astra-games.ycombinator.com/?sort=new", timeout=4, retries=0)
    if not result.ok:
        return []
    match = re.search(r'data-page="([^"]+)"', result.text())
    if not match:
        return []
    try:
        works = json.loads(html.unescape(match[1]))["props"]["items"]
    except (ValueError, KeyError, TypeError, RecursionError):
        return []
    examples = []
    for work in works[:24] if isinstance(works, list) else ():
        if not isinstance(work, dict) or not isinstance(work.get("url"), str):
            continue
        try:
            link = urlsplit(work["url"])
            if (link.scheme != "https" or not link.hostname or link.username
                    or re.search(r"(^|\.)(x\.com|twitter\.com|t\.me|telegram\.me|xcancel\.com)$",
                                 link.hostname.rstrip("."))):
                continue
        except ValueError:
            continue
        name, description = work.get("title"), work.get("description") or ""
        if not isinstance(name, str) or not isinstance(description, str):
            continue
        # JSON may contain isolated surrogates which cannot be stored as UTF-8.
        if any(re.search(r"[\x00-\x08\x0b\x0c\x0e-\x1f\ud800-\udfff]", value)
               for value in (name, description, work["url"])):
            continue
        name = strip_html(html.unescape(name))[:70]
        description = strip_html(html.unescape(description))[:160]
        if not any(char.isalnum() for char in name):
            continue
        text = name + (" – " + description if description else "")
        if not re.search(r"https?://|[<>]", text, re.I):
            examples.append(" ".join(text.split()))
        if len(examples) == 2:
            break
    return examples

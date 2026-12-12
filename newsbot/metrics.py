"""Seven-day event-level measurements. No synthetic timestamps for legacy rows."""
from datetime import datetime, timedelta, timezone
from statistics import median


def week_start():
    return (datetime.now(timezone.utc) - timedelta(days=7)).isoformat(timespec="seconds")


def confirmed_events(store):
    # The first confirmed article can inherit an older HN discovery. A different
    # carrier may clear the gates or get delivered. Join even after stories prune.
    return store.db.execute("""
        WITH events AS (
            SELECT coalesce(i.story_id,-i.nid) event, min(c.observed) evidence,
                   c.published published, i.nid nid, i.story_id story
            FROM confirmations c JOIN items i ON i.nid=c.nid
            WHERE c.observed>=? GROUP BY event
        )
        SELECT e.event,e.published,e.evidence,min(i.discovered) discovered,
               min(CASE WHEN i.ready_at>=e.evidence THEN i.ready_at END) ready,min(i.sent_at) sent
        FROM events e JOIN items i ON i.story_id=e.story OR i.nid=e.nid
        GROUP BY e.event
    """, (week_start(),)).fetchall()


def seconds(start, end):
    if start and end:
        a, b = [datetime.fromisoformat(t.replace("Z", "+00:00")) for t in (start, end)]
        return (b - a).total_seconds() if a.tzinfo and b.tzinfo else None


def timing(store, detail=False):
    events = confirmed_events(store)
    if not events:
        return "За 7 дней пока нет замеров подтверждённых анонсов."
    now = datetime.now(timezone.utc).isoformat()
    qualified = timely = waiting = held = earlier = 0
    for event in events:
        ready, sent = event["ready"], event["sent"]
        if sent and sent < event["evidence"]:
            earlier += 1
            continue
        delay = seconds(event["evidence"], ready)
        if ready or seconds(event["evidence"], now) >= 300:
            qualified += 1
            timely += int(delay is not None and 0 <= delay <= 300)
        waiting += not ready
        held += bool(ready and not sent)
    pct = " (%d%%)" % (100 * timely / qualified) if qualified else ""
    lines = ["Подтверждённые анонсы за 7 дней · готовы за 5 мин · %d/%d%s · цель 90%%" %
             (timely, qualified, pct),
             "Без завершённого окна %d · без готовой карточки %d · готовы без доставки %d" %
             (len(events) - earlier - qualified, waiting, held),
             "Уже доставлены до подтверждения %d" % earlier]
    if detail:
        lines.append("Медианы по событиям · отсчёт от первого наблюдения официального анонса")
        for label, start, end in (
            ("публикация → подтверждение", "published", "evidence"),
            ("обнаружение → подтверждение", "discovered", "evidence"),
            ("подтверждение → готовность", "evidence", "ready"),
            ("готовность → доставка", "ready", "sent"),
            ("обнаружение → доставка", "discovered", "sent"),
            ("публикация → доставка", "published", "sent"),
        ):
            delays = [seconds(e[start], e[end]) for e in events]
            valid = [n for n in delays if n is not None and n >= 0]
            lines.append("%s %s" % (label, "%d с (n=%d)" % (median(valid), len(valid)) if valid else "· нет данных"))
    return "\n".join(lines)


def source_events(store):
    """Credit each source once for a story, even when a sibling was sent."""
    return store.db.execute("""
        WITH recent AS (
            SELECT coalesce(story_id,-nid) event, nid, source, status, feedback,
                   CASE WHEN source_group='pricing' THEN 'price:' || nid ELSE curl END curl
            FROM items WHERE discovered>=? AND status!='signal'
        ), carriers AS (
            SELECT event, source FROM recent
            UNION SELECT r.event,s.source FROM recent r JOIN sightings s ON s.nid=r.nid
        ), results AS (
            SELECT event, max(status='sent') sent, max(feedback='good') good,
                   max(feedback='known') late, max(b.id IS NOT NULL) saved
            FROM recent r LEFT JOIN bookmarks b ON b.curl=r.curl AND b.hidden=0 GROUP BY event
        )
        SELECT c.source, count(*), sum(sent), coalesce(sum(good),0), coalesce(sum(late),0), sum(saved)
        FROM carriers c JOIN results USING(event)
        GROUP BY c.source ORDER BY sum(sent) DESC,count(*) DESC,c.source
    """, (week_start(),))

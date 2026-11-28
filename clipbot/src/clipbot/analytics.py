"""Analytics: what every TikTok post and account did, from the readings clip mob
keeps (stats.record_post): each post's views, likes, comments, shares and saves
over time, and each account's followers and total likes.

"Gained" numbers count what was added inside a period, from consecutive readings
of each post; a post's first reading counts in full on the day it was posted.
"""

from __future__ import annotations

import sqlite3
import statistics
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from clipbot import db
from clipbot.stats import METRICS

RANGES = {"7": ("7 days", 7), "30": ("30 days", 30), "90": ("90 days", 90)}
# Account colours, in a fixed order (validated: dataviz validator, dark, #121815).
SERIES = ("#338ced", "#e76624", "#00a888", "#d28e05", "#e24d8b", "#0aac23", "#9887ef",
          "#eb6263")  # fmt: skip
INTERACTIONS = ("likes", "comments", "shares", "saves")


@dataclass
class Account:
    key: str  # the TikTok @username, or clip mob's account name before it is known
    label: str
    color: str
    followers: int | None = None
    hearts: int | None = None
    videos: int | None = None
    read_at: str | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _key(author: str | None, account: str | None) -> str:
    return author or account or "unknown"


def accounts(conn: sqlite3.Connection, labels: dict[str, str] | None = None) -> list[Account]:
    """Every account clip mob has read a post of, in the order first seen, each
    with a fixed colour. `labels`: clip mob's names for its accounts."""
    labels = labels or {}
    rows = conn.execute(
        "SELECT author, account, MAX(label) AS label, MIN(COALESCE(posted_at, read_at)) AS first "
        "FROM tt_posts GROUP BY COALESCE(author, account, 'unknown') ORDER BY first"
    ).fetchall()
    out: list[Account] = []
    for i, r in enumerate(rows):
        key = _key(r["author"], r["account"])
        label = (f"@{r['author']}" if r["author"] else "") or labels.get(r["account"] or "") \
            or r["label"] or "Unknown account"  # fmt: skip
        a = Account(key, label, SERIES[i % len(SERIES)])
        if r["account"] and labels.get(r["account"]) and labels[r["account"]] != label:
            a.extra["nickname"] = labels[r["account"]]
        if r["author"]:
            last = conn.execute(
                "SELECT followers, hearts, videos, ts FROM tt_account_stats WHERE author = ? "
                "ORDER BY ts DESC LIMIT 1",
                (r["author"],),
            ).fetchone()
            if last:
                a.followers, a.hearts, a.videos, a.read_at = (
                    last["followers"], last["hearts"], last["videos"], last["ts"])  # fmt: skip
        out.append(a)
    return out


def _posts(conn: sqlite3.Connection, key: str | None) -> list[sqlite3.Row]:
    rows = conn.execute(
        "SELECT p.*, c.hook, c.start_ms, c.end_ms, c.video_id AS source_video, "
        "c.submitted_at, v.title AS video_title FROM tt_posts p "
        "LEFT JOIN clips c ON c.id = p.clip_id LEFT JOIN videos v ON v.id = c.video_id"
    ).fetchall()
    return [r for r in rows if key is None or _key(r["author"], r["account"]) == key]


def _posted(r: sqlite3.Row) -> datetime | None:
    raw = r["posted_at"] or r["submitted_at"]
    return db.parse_iso(raw) if raw else None


def increments(conn: sqlite3.Connection, key: str | None = None
               ) -> list[tuple[datetime, str, dict[str, int]]]:  # fmt: skip
    """(when, post, what it gained) for every reading: the difference from the
    post's previous reading; a first reading counts in full when it was posted."""
    posts = {r["video_id"]: r for r in _posts(conn, key)}
    if not posts:
        return []
    snaps: dict[str, list[sqlite3.Row]] = defaultdict(list)
    marks = ",".join("?" * len(posts))
    for s in conn.execute(
        f"SELECT * FROM tt_post_stats WHERE video_id IN ({marks}) ORDER BY ts", list(posts)
    ):
        snaps[s["video_id"]].append(s)
    out = []
    for vid, rows in snaps.items():
        prev: dict[str, int] = dict.fromkeys(METRICS, 0)
        for i, s in enumerate(rows):
            cur = {m: (s[m] if s[m] is not None else prev[m]) for m in METRICS}
            when = db.parse_iso(s["ts"])
            if i == 0:
                when = _posted(posts[vid]) or when
            out.append((when, vid, {m: max(0, cur[m] - prev[m]) for m in METRICS}))
            prev = cur
    return out


def gained(incs: list[tuple[datetime, str, dict[str, int]]], since: datetime,
           until: datetime) -> dict[str, int]:  # fmt: skip
    total = dict.fromkeys(METRICS, 0)
    for when, _, g in incs:
        if since <= when < until:
            for m in METRICS:
                total[m] += g[m]
    return total


def days(since: datetime, until: datetime, tz: Any) -> list[date]:
    d, end = since.astimezone(tz).date(), (until - timedelta(seconds=1)).astimezone(tz).date()
    out = []
    while d <= end:
        out.append(d)
        d += timedelta(days=1)
    return out


def daily(incs: list[tuple[datetime, str, dict[str, int]]], since: datetime, until: datetime,
          tz: Any, metric: str = "views") -> list[tuple[date, int]]:  # fmt: skip
    by: dict[date, int] = defaultdict(int)
    for when, _, g in incs:
        if since <= when < until:
            by[when.astimezone(tz).date()] += g[metric]
    return [(d, by.get(d, 0)) for d in days(since, until, tz)]


def followers_series(conn: sqlite3.Connection, author: str, since: datetime, until: datetime,
                     tz: Any) -> list[tuple[date, int | None]]:  # fmt: skip
    """Followers at the end of each day (the last reading so far)."""
    rows = conn.execute(
        "SELECT ts, followers FROM tt_account_stats WHERE author = ? AND followers IS NOT NULL "
        "ORDER BY ts",
        (author,),
    ).fetchall()
    out: list[tuple[date, int | None]] = []
    last: int | None = None
    i = 0
    for d in days(since, until, tz):
        end = datetime.combine(d + timedelta(days=1), datetime.min.time(), tz)
        while i < len(rows) and db.parse_iso(rows[i]["ts"]) < end:
            last = rows[i]["followers"]
            i += 1
        out.append((d, last))
    return out


def followers_at(conn: sqlite3.Connection, author: str, when: datetime) -> int | None:
    """Followers at `when`: the last reading before it, or (for an account first
    read later) its first reading, so growth counts from when it was first seen."""
    r = conn.execute(
        "SELECT followers FROM tt_account_stats WHERE author = ? AND ts < ? ORDER BY ts DESC "
        "LIMIT 1",
        (author, db.iso(when)),
    ).fetchone()
    if r is None:
        r = conn.execute(
            "SELECT followers FROM tt_account_stats WHERE author = ? ORDER BY ts LIMIT 1",
            (author,),
        ).fetchone()
    return r["followers"] if r else None


def _rate(part: int, whole: int) -> float | None:
    return part / whole if whole else None


def _change(now: int, before: int) -> float | None:
    return (now - before) / before if before else None


def summary(conn: sqlite3.Connection, key: str | None, since: datetime, until: datetime,
            accs: list[Account]) -> dict[str, Any]:  # fmt: skip
    """The headline numbers of one account (or all, `key` None) for a period, with
    the change against the period before it."""
    span = until - since
    incs = increments(conn, key)
    now_g = gained(incs, since, until)
    prev_g = gained(incs, since - span, since)
    posts = _posts(conn, key)
    in_range = [p for p in posts if (t := _posted(p)) and since <= t < until]
    prev_range = [p for p in posts if (t := _posted(p)) and since - span <= t < since]
    inter = sum(now_g[m] for m in INTERACTIONS)
    prev_inter = sum(prev_g[m] for m in INTERACTIONS)
    scope = [a for a in accs if key is None or a.key == key]
    fol_now = [a.followers for a in scope if a.followers is not None]
    fol_then = [followers_at(conn, a.key, since) for a in scope if a.followers is not None]
    fol_gain = sum(n - (t if t is not None else n) for n, t in zip(fol_now, fol_then, strict=True))
    per_post = [p["views"] or 0 for p in in_range]
    return {
        "gained": now_g,
        "previous": prev_g,
        "change": {m: _change(now_g[m], prev_g[m]) for m in METRICS},
        "engagement": _rate(inter, now_g["views"]),
        "engagement_prev": _rate(prev_inter, prev_g["views"]),
        "shares_per_1k": (now_g["shares"] / now_g["views"] * 1000) if now_g["views"] else None,
        "posts": len(in_range),
        "posts_prev": len(prev_range),
        "median_per_post": int(statistics.median(per_post)) if per_post else None,
        "avg_per_post": round(sum(per_post) / len(per_post)) if per_post else None,
        "followers": sum(fol_now) if fol_now else None,
        "followers_gained": fol_gain if fol_now else None,
        "total_views": sum(p["views"] or 0 for p in posts),
        "total_posts": len(posts),
    }


def post_table(
    conn: sqlite3.Connection,
    key: str | None,
    since: datetime,
    until: datetime,
    accs: list[Account],
    limit: int = 10,
) -> dict[str, Any]:
    """The best and weakest posts made in the period, by views so far."""
    by_key = {a.key: a for a in accs}
    rows = [p for p in _posts(conn, key) if (t := _posted(p)) and since <= t < until]
    items = []
    for p in rows:
        views = p["views"] or 0
        inter = sum(p[m] or 0 for m in INTERACTIONS)
        acc = by_key.get(_key(p["author"], p["account"]))
        items.append({
            "video_id": p["video_id"], "clip_id": p["clip_id"], "hook": p["hook"] or "",
            "video_title": p["video_title"] or "", "posted": _posted(p),
            "account": acc.label if acc else "", "color": acc.color if acc else SERIES[0],
            "views": views, **{m: p[m] or 0 for m in INTERACTIONS},
            "engagement": _rate(inter, views),
            "length": ((p["end_ms"] or 0) - (p["start_ms"] or 0)) / 1000 if p["end_ms"] else None,
            "url": f"https://www.tiktok.com/@{p['author'] or '_'}/video/{p['video_id']}",
        })  # fmt: skip
    items.sort(key=lambda x: x["views"], reverse=True)
    # The weakest are worth reading only when they are not also the best.
    weakest = sorted(items, key=lambda x: x["views"])[: min(5, len(items) - limit)] \
        if len(items) > limit else []  # fmt: skip
    return {"best": items[:limit], "weakest": weakest, "count": len(items)}


def breakdowns(conn: sqlite3.Connection, key: str | None, since: datetime, until: datetime,
               tz: Any) -> dict[str, list[dict[str, Any]]]:  # fmt: skip
    """Median views per post by clip length, posting time and source video, for
    posts made in the period. Groups of fewer than 3 posts say nothing: left out."""
    from clipbot.traction import length_bucket

    rows = [p for p in _posts(conn, key) if (t := _posted(p)) and since <= t < until]

    def table(name_of: Any, min_n: int = 3) -> list[dict[str, Any]]:
        groups: dict[str, list[int]] = defaultdict(list)
        for p in rows:
            name = name_of(p)
            if name:
                groups[name].append(p["views"] or 0)
        out = [{"name": k, "posts": len(v), "median": int(statistics.median(v)),
                "total": sum(v)} for k, v in groups.items() if len(v) >= min_n]  # fmt: skip
        return sorted(out, key=lambda g: g["median"], reverse=True)

    def block(p: sqlite3.Row) -> str:
        t = _posted(p)
        if not t:
            return ""
        h = t.astimezone(tz).hour // 3 * 3
        return f"{h:02d}:00-{h + 3:02d}:00"

    def length(p: sqlite3.Row) -> str:
        if not p["end_ms"]:
            return ""
        return length_bucket((p["end_ms"] - p["start_ms"]) / 1000)

    weekday = lambda p: _posted(p).astimezone(tz).strftime("%A") if _posted(p) else ""  # noqa: E731
    return {
        "length": table(length),
        "time": table(block),
        "weekday": table(weekday),
        "source": sorted(
            table(lambda p: p["video_title"] or "", min_n=1), key=lambda g: g["total"], reverse=True
        )[:8],
    }


# ---------------------------------------------------------------- chart geometry


def nice_max(v: float) -> float:
    """A clean top for an axis: 1, 2, 2.5 or 5 times a power of ten."""
    if v <= 0:
        return 1
    import math

    exp = 10 ** math.floor(math.log10(v))
    for m in (1, 2, 2.5, 5, 10):
        if v <= m * exp:
            return m * exp
    return 10 * exp


def columns(series: list[tuple[str, str, list[tuple[date, int]]]], width: int = 1100,
            height: int = 260) -> dict[str, Any]:  # fmt: skip
    """Stacked columns, one per day: `series` = (key, colour, [(day, value)]).
    Returns SVG geometry: bars (with a 2px surface gap between segments), ticks."""
    if not series or not series[0][2]:
        return {"empty": True}
    n = len(series[0][2])
    totals = [sum(s[2][i][1] for s in series) for i in range(n)]
    top = nice_max(max(totals) or 1)
    left, bottom, top_pad = 44, 22, 8
    plot_w, plot_h = width - left - 8, height - bottom - top_pad
    band = plot_w / n
    bar_w = max(2.0, min(24.0, band * 0.7))
    cols = []
    for i in range(n):
        x = left + band * i + (band - bar_w) / 2
        y = top_pad + plot_h
        segs = []
        for key, color, pts in series:
            v = pts[i][1]
            if v <= 0:
                continue
            h = v / top * plot_h
            segs.append({"key": key, "color": color, "x": round(x, 2), "y": round(y - h, 2),
                         "w": round(bar_w, 2), "h": round(max(h - 2, 0.5), 2), "v": v})  # fmt: skip
            y -= h
        if segs:
            segs[-1]["cap"] = True  # rounded data-end on the top segment only
        vals = [(key, color, pts[i][1]) for key, color, pts in series]
        cols.append({"day": series[0][2][i][0], "total": totals[i], "segs": segs, "vals": vals,
                     "hx": round(left + band * i, 2), "hw": round(band, 2)})  # fmt: skip
    ticks = [{"v": top * f, "y": round(top_pad + plot_h * (1 - f), 2)} for f in (0, 0.5, 1)]
    every = max(1, n // 6)
    xlabels = [{"x": round(left + band * i + band / 2, 2), "d": series[0][2][i][0]}
               for i in range(0, n, every)]  # fmt: skip
    return {"empty": False, "width": width, "height": height, "cols": cols, "ticks": ticks,
            "xlabels": xlabels, "left": left, "base": top_pad + plot_h, "right": width - 8,
            "top": top}  # fmt: skip


def line(points: list[tuple[date, int | None]], color: str, width: int = 1100,
         height: int = 220, spark: bool = False) -> dict[str, Any]:  # fmt: skip
    """One line (2px) over days, for followers; the axis starts near the lowest
    value so growth is visible, and says so."""
    known = [v for _, v in points if v is not None]
    if len(known) < 2:
        return {"empty": True, "last": known[-1] if known else None}
    import math

    lo, hi = min(known), max(known)
    tstep = nice_max(max(hi - lo, 1) / 2)  # clean ticks: 0 / 2,500 / 5,000 ...
    lo2 = math.floor(lo / tstep) * tstep
    hi2 = lo2 + tstep * max(2, math.ceil((hi - lo2) / tstep))
    left, bottom, top_pad = (2, 2, 2) if spark else (56, 22, 10)
    plot_w, plot_h = width - left - (2 if spark else 12), height - bottom - top_pad
    n = len(points)
    step = plot_w / max(n - 1, 1)
    pts = []
    for i, (d, v) in enumerate(points):
        if v is None:
            continue
        x = left + step * i
        y = top_pad + plot_h * (1 - (v - lo2) / (hi2 - lo2 or 1))
        pts.append({"x": round(x, 2), "y": round(y, 2), "d": d, "v": v})
    path = "M" + " L".join(f"{p['x']},{p['y']}" for p in pts)
    count = round((hi2 - lo2) / tstep)
    ticks = [{"v": round(lo2 + tstep * i), "y": round(top_pad + plot_h * (1 - i / count), 2)}
             for i in range(count + 1)]  # fmt: skip
    every = max(1, n // 6)
    xlabels = [{"x": round(left + step * i, 2), "d": points[i][0]} for i in range(0, n, every)]
    return {"empty": False, "width": width, "height": height, "path": path, "pts": pts,
            "end": pts[-1], "color": color, "ticks": ticks, "xlabels": xlabels, "left": left,
            "right": width - 12, "base": top_pad + plot_h, "step": round(step, 2)}  # fmt: skip

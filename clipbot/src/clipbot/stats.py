"""Numbers for the home page: TikTok views and posting counts.

Views come from each posted clip's public TikTok page (the play count TikTok
shows to anyone), read a few clips at a time, every few hours per clip, with a
pause between requests. Every reading is kept, so "net views this month" is what
the clips gained since the month began: the latest reading minus the last one
before the 1st (zero for clips posted this month).
"""

from __future__ import annotations

import json
import re
import sqlite3
import time
from datetime import UTC, datetime, timedelta
from typing import Any

from clipbot import db
from clipbot.logging import get_logger

log = get_logger(__name__)

STALE_AFTER = timedelta(minutes=2)  # the most often a clip's views are read
TRACK_FOR = timedelta(days=90)  # stop reading clips posted longer ago
_ID = re.compile(r"tiktok\.com/.*?/video/(\d{8,})")
_DATA = re.compile(r'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>', re.S)
UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0 Safari/537.36"
)


def tiktok_video_id(url: str | None) -> str | None:
    m = _ID.search(url or "")
    return m.group(1) if m else None


METRICS = ("views", "likes", "comments", "shares", "saves")


def parse_stats(html: str) -> dict[str, Any] | None:
    """Everything a TikTok video page tells anyone: the post's views, likes,
    comments, shares and saves, when it was posted, and its account's username,
    followers, total likes and number of videos. None if the page has none."""
    m = _DATA.search(html)
    if m:
        try:
            data = json.loads(m.group(1))
            item = data["__DEFAULT_SCOPE__"]["webapp.video-detail"]["itemInfo"]["itemStruct"]
            st = item.get("statsV2") or item["stats"]
            author = item.get("author") or {}
            astats = item.get("authorStats") or {}

            def num(d: dict[str, Any], *keys: str) -> int | None:
                for k in keys:
                    v = d.get(k)
                    if v is not None and str(v).isdigit():
                        return int(v)
                return None

            out: dict[str, Any] = {
                "views": num(st, "playCount"),
                "likes": num(st, "diggCount"),
                "comments": num(st, "commentCount"),
                "shares": num(st, "shareCount"),
                "saves": num(st, "collectCount"),
                "author": str(author.get("uniqueId") or "") or None,
                "followers": num(astats, "followerCount"),
                "hearts": num(astats, "heartCount", "heart"),
                "videos": num(astats, "videoCount"),
            }
            created = num(item, "createTime")
            if created:
                out["posted_at"] = datetime.fromtimestamp(created, UTC)
            if out["views"] is not None:
                return out
        except (ValueError, KeyError, TypeError):
            pass
    m = re.search(r'"playCount":(\d+)', html)
    return {"views": int(m.group(1))} if m else None


def parse_play_count(html: str) -> int | None:
    """The play count from a TikTok video page, or None if it is not there."""
    st = parse_stats(html)
    return st["views"] if st else None


def fetch_stats(video_id: str, http: Any = None) -> dict[str, Any] | None:
    import httpx

    client = http or httpx.Client(timeout=20, follow_redirects=True, headers={"User-Agent": UA})
    try:
        r = client.get(f"https://www.tiktok.com/@_/video/{video_id}")
        r.raise_for_status()
    except httpx.HTTPError as e:
        log.warning("views_fetch_failed", video_id=video_id, error=str(e)[:200])
        return None
    return parse_stats(r.text)


def fetch_views(video_id: str, http: Any = None) -> int | None:
    st = fetch_stats(video_id, http)
    return st["views"] if st else None


def _read(fetch: Any, video_id: str) -> dict[str, Any] | None:
    """`fetch` may give a number of views (older callers, tests) or every stat."""
    got = (fetch or fetch_stats)(video_id)
    if got is None:
        return None
    return {"views": int(got)} if isinstance(got, int) else got


def clip_ids(row: Any) -> list[str]:
    """TikTok video ids of one clip: one per account it was posted to."""
    return [vid for vid, _, _ in clip_posts(row)]


def clip_posts(row: Any) -> list[tuple[str, str, str]]:
    """(TikTok post number, clip mob account, label) of every post of one clip."""
    keys = row.keys() if hasattr(row, "keys") else []
    out: list[tuple[str, str, str]] = []
    try:
        for p in json.loads(row["post_urls"] or "[]"):
            vid = tiktok_video_id(p.get("url"))
            if vid and vid not in [o[0] for o in out]:
                out.append((vid, str(p.get("account") or ""), str(p.get("label") or "")))
    except (ValueError, TypeError, AttributeError, IndexError, KeyError):
        pass
    first = tiktok_video_id(row["post_url"])
    if first and first not in [o[0] for o in out]:
        account = (row["account"] if "account" in keys else None) or ""
        out.insert(0, (first, account, ""))
    return out


def clip_views_now(row: Any, fetch: Any = None) -> int | None:
    """A clip's views summed over every account, or None if none could be read."""
    counts = [_read(fetch, v) for v in clip_ids(row)]
    known = [c["views"] for c in counts if c and c.get("views") is not None]
    return sum(known) if known else None


def read_clip(conn: sqlite3.Connection, row: Any, now: datetime, fetch: Any = None) -> int | None:
    """Read every post of one clip, keep each post's numbers (and its account's)
    for Analytics, and return the clip's views summed over its posts."""
    total: int | None = None
    for vid, account, label in clip_posts(row):
        st = _read(fetch, vid)
        if not st or st.get("views") is None:
            continue
        total = (total or 0) + st["views"]
        record_post(conn, row["id"], vid, account, label, st, now)
    return total


def record_post(conn: sqlite3.Connection, clip_id: str, video_id: str, account: str, label: str,
                st: dict[str, Any], now: datetime) -> None:  # fmt: skip
    """Keep one reading of a post (and of its account, from the same page)."""
    posted = st.get("posted_at")
    vals = [st.get(m) for m in METRICS]
    with db.tx(conn):
        conn.execute(
            "INSERT INTO tt_posts(video_id, clip_id, account, label, author, posted_at, views, "
            "likes, comments, shares, saves, read_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
            "ON CONFLICT(video_id) DO UPDATE SET clip_id = COALESCE(excluded.clip_id, clip_id), "
            "account = COALESCE(NULLIF(excluded.account, ''), account), "
            "label = COALESCE(NULLIF(excluded.label, ''), label), "
            "author = COALESCE(excluded.author, author), "
            "posted_at = COALESCE(posted_at, excluded.posted_at), views = excluded.views, "
            "likes = COALESCE(excluded.likes, likes), comments = COALESCE(excluded.comments, "
            "comments), shares = COALESCE(excluded.shares, shares), saves = COALESCE("
            "excluded.saves, saves), read_at = excluded.read_at",
            (video_id, clip_id, account or None, label or None, st.get("author"),
             db.iso(posted) if posted else None, *vals, db.iso(now)),
        )  # fmt: skip
        last = conn.execute(
            "SELECT views, likes, comments, shares, saves FROM tt_post_stats WHERE video_id = ? "
            "ORDER BY ts DESC LIMIT 1",
            (video_id,),
        ).fetchone()
        if last is None or list(last) != vals:  # unchanged readings add nothing
            conn.execute(
                "INSERT OR REPLACE INTO tt_post_stats(video_id, ts, views, likes, comments, "
                "shares, saves) VALUES (?, ?, ?, ?, ?, ?, ?)",
                (video_id, db.iso(now), *vals),
            )
        author = st.get("author")
        if author and st.get("followers") is not None:
            acc = [st.get("followers"), st.get("hearts"), st.get("videos")]
            prev = conn.execute(
                "SELECT followers, hearts, videos FROM tt_account_stats WHERE author = ? "
                "ORDER BY ts DESC LIMIT 1",
                (author,),
            ).fetchone()
            if prev is None or list(prev) != acc:
                conn.execute(
                    "INSERT OR REPLACE INTO tt_account_stats(author, ts, followers, hearts, "
                    "videos) VALUES (?, ?, ?, ?, ?)",
                    (author, db.iso(now), *acc),
                )


def stale_after(age: timedelta) -> timedelta:
    """How old a clip's view reading may get: often while it is new (posts collect
    almost all their reach in the first ten days), rarely after."""
    if age < timedelta(days=1):
        return STALE_AFTER
    if age < timedelta(days=3):
        return timedelta(minutes=15)
    if age < timedelta(days=10):
        return timedelta(hours=6)
    return timedelta(hours=24)


def refresh_views(
    conn: sqlite3.Connection,
    now: datetime,
    limit: int = 5,
    fetch: Any = None,
    pause_s: float = 2.0,
) -> int:
    """Read the views of up to `limit` posted clips whose reading is most overdue.
    Clips due for their two-day reading go first."""
    from clipbot import traction

    rows = conn.execute(
        "SELECT id, post_url, post_urls, account, views_at, views_48h, "
        "COALESCE(submitted_at, published_at) AS posted FROM clips WHERE state = 'published' "
        "AND post_url LIKE '%tiktok.com/%/video/%' AND published_at >= ? "
        "AND (views_at IS NULL OR views_at < ?)",
        (db.iso(now - TRACK_FOR), db.iso(now - STALE_AFTER)),
    ).fetchall()

    def due(r: Any) -> bool:
        if r["views_at"] is None:
            return True
        age = now - db.parse_iso(r["posted"]) if r["posted"] else timedelta(0)
        if r["views_48h"] is None and age >= timedelta(hours=48):
            return True
        return now - db.parse_iso(r["views_at"]) >= stale_after(age)

    def urgency(r: Any) -> tuple[int, str]:
        age = now - db.parse_iso(r["posted"]) if r["posted"] else timedelta(0)
        two_day = r["views_48h"] is None and age >= timedelta(hours=48)
        return (0 if two_day else 1 if r["views_at"] is None else 2, r["views_at"] or "")

    rows = sorted((r for r in rows if due(r)), key=urgency)[:limit]
    done = 0
    for i, r in enumerate(rows):
        if i:
            time.sleep(pause_s)
        views = read_clip(conn, r, now, fetch)
        with db.tx(conn):
            conn.execute(
                "UPDATE clips SET views_at = ?"
                + (", views = ?" if views is not None else "")
                + " WHERE id = ?",
                (db.iso(now), views, r["id"]) if views is not None else (db.iso(now), r["id"]),
            )
            if views is not None:
                last = conn.execute(
                    "SELECT views FROM clip_views WHERE clip_id = ? ORDER BY ts DESC LIMIT 1",
                    (r["id"],),
                ).fetchone()
                if last is None or last[0] != views:  # unchanged readings add nothing
                    conn.execute(
                        "INSERT INTO clip_views(clip_id, ts, views) VALUES (?, ?, ?)",
                        (r["id"], db.iso(now), views),
                    )
                traction.record_two_day_views(conn, r["id"], views, now)
                done += 1
    return done


def add_link(conn: sqlite3.Connection, clip_id: str, url: str, now: datetime,
             fetch: Any = None) -> int | None:  # fmt: skip
    """Attach a TikTok post link to a posted clip (for posts made before clip mob
    could read the post number, or a post on another account) and read its views
    once. Returns the clip's views now, or None if they could not be read."""
    vid = tiktok_video_id(url)
    if vid is None:
        raise ValueError(
            "That is not a TikTok video link. Open the video on TikTok and copy its address."
        )
    url = f"https://www.tiktok.com/@_/video/{vid}"
    row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
    if row is None or row["state"] != "published":
        raise ValueError("Only posted clips can get a TikTok link.")
    if vid in clip_ids(row):
        raise ValueError("This clip already has that link.")
    try:
        posts = json.loads(row["post_urls"] or "[]")
    except ValueError:
        posts = []
    if not isinstance(posts, list):
        posts = []
    posts = [p for p in posts if isinstance(p, dict) and tiktok_video_id(p.get("url"))]
    first = row["post_url"] if tiktok_video_id(row["post_url"]) else None
    if first and not posts:
        posts = [{"label": "TikTok", "url": first}]
    if first:
        posts.append({"label": f"Account {len(posts) + 1}", "url": url})
    with db.tx(conn):
        conn.execute(
            "UPDATE clips SET post_url = ?, post_urls = ?, views_at = NULL WHERE id = ?",
            (first or url, json.dumps(posts) if len(posts) > 1 else None, clip_id),
        )
    row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
    views = read_clip(conn, row, now, fetch)
    if views is not None:
        with db.tx(conn):
            conn.execute(
                "UPDATE clips SET views = ?, views_at = ? WHERE id = ?",
                (views, db.iso(now), clip_id),
            )
            conn.execute(
                "INSERT INTO clip_views(clip_id, ts, views) VALUES (?, ?, ?)",
                (clip_id, db.iso(now), views),
            )
            from clipbot import traction

            traction.record_two_day_views(conn, clip_id, views, now)
    return views


def month_start(now: datetime, tz: Any) -> datetime:
    local = now.astimezone(tz)
    return local.replace(day=1, hour=0, minute=0, second=0, microsecond=0)


def net_views(conn: sqlite3.Connection, since: datetime, until: datetime | None = None) -> int:
    """Views all clips gained between `since` and `until` (now when None)."""
    end = db.iso(until) if until else "9999"
    total = 0
    for r in conn.execute("SELECT DISTINCT clip_id FROM clip_views WHERE ts < ?", (end,)):
        last = conn.execute(
            "SELECT views FROM clip_views WHERE clip_id = ? AND ts < ? ORDER BY ts DESC LIMIT 1",
            (r["clip_id"], end),
        ).fetchone()
        before = conn.execute(
            "SELECT views FROM clip_views WHERE clip_id = ? AND ts < ? ORDER BY ts DESC LIMIT 1",
            (r["clip_id"], db.iso(since)),
        ).fetchone()
        total += max(0, last["views"] - (before["views"] if before else 0))
    return total


def home_stats(conn: sqlite3.Connection, now: datetime, tz: Any) -> dict[str, Any]:
    start = month_start(now, tz)
    prev = month_start(start - timedelta(days=1), tz)
    posted = conn.execute(
        "SELECT COUNT(*) FROM clips WHERE state = 'published' AND published_at >= ?",
        (db.iso(start),),
    ).fetchone()[0]
    posted_prev = conn.execute(
        "SELECT COUNT(*) FROM clips WHERE state = 'published' AND published_at >= ? "
        "AND published_at < ?",
        (db.iso(prev), db.iso(start)),
    ).fetchone()[0]
    untracked = conn.execute(
        "SELECT COUNT(*) FROM clips WHERE state = 'published' AND (post_url IS NULL OR "
        "post_url NOT LIKE '%tiktok.com/%/video/%')"
    ).fetchone()[0]
    tracked = conn.execute(
        "SELECT COUNT(*) FROM clips WHERE state = 'published' AND post_url LIKE "
        "'%tiktok.com/%/video/%'"
    ).fetchone()[0]
    views = net_views(conn, start)
    views_prev = net_views(conn, prev, start)
    last_read = conn.execute("SELECT MAX(views_at) FROM clips").fetchone()[0]
    return {
        "month": start.strftime("%B"),
        "views": views,
        "views_prev": views_prev,
        "posted": posted,
        "posted_prev": posted_prev,
        "per_post": round(views / posted) if posted else None,
        "tracked": tracked,
        "untracked": untracked,
        "views_read_at": db.parse_iso(last_read) if last_read else None,
    }


def compact(n: int | None) -> str:
    """1234 -> 1 234, 12345 -> 12.3K, 1250000 -> 1.25M."""
    if n is None:
        return "-"
    if n < 10_000:
        return f"{n:,}".replace(",", "\u202f")
    if n < 1_000_000:
        return f"{n / 1000:.1f}".rstrip("0").rstrip(".") + "K"
    return f"{n / 1_000_000:.2f}".rstrip("0").rstrip(".") + "M"

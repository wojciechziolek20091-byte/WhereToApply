"""Getting the most views out of every post: which clip goes next, and what the
account's own numbers say works.

Built on "What Makes a TikTok Travel" (TikTok algorithm study, 28 Nov 2026,
sections 4 and 5):

- Arrive early. The first good clip of a fresh moment has the field to itself;
  the twentieth copy competes with nineteen others. Clips from recently
  published videos post first.
- Variety. The feed avoids showing two near-identical videos in a row, so two
  clips of the same video are not posted back to back when others wait.
- Read the numbers per clip. Each clip's views two days after posting are kept
  (posts collect almost all their reach within ten days, most of it early), and
  once enough clips are measured, the lengths that travel on this account get
  priority over those that do not.
- Watch for ineligible posts. A post kept off the For You feed shows almost no
  views. Several in a row on one account is a warning sign for the whole account.
"""

from __future__ import annotations

import math
import sqlite3
import statistics
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from clipbot import db

MIN_MEASURED = 20  # clips with two-day views before the account's own rules count
LOW_REACH = 30  # views after two days at which a post was probably kept off the feed
LOW_REACH_STREAK = 3  # that many in a row on one account: warn
LENGTH_BUCKETS = ((0, 30, "under 30 s"), (30, 60, "30-60 s"), (60, 90, "60-90 s"),
                  (90, 10_000, "over 90 s"))  # fmt: skip
SAME_VIDEO_PENALTY = 12.0


def length_bucket(seconds: float) -> str:
    for lo, hi, name in LENGTH_BUCKETS:
        if lo <= seconds < hi:
            return name
    return LENGTH_BUCKETS[-1][2]


def freshness_bonus(published_at: str | None, now: datetime) -> float:
    """Clips of videos YouTube published in the last days go first: the moment
    is new, and few other accounts have clipped it yet."""
    if not published_at:
        return 0.0
    try:
        age = now - db.parse_iso(published_at)
    except ValueError:
        return 0.0
    if age < timedelta(days=2):
        return 15.0
    if age < timedelta(days=7):
        return 7.0
    return 0.0


def measured(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT c.id, c.video_id, c.account, c.start_ms, c.end_ms, c.views_48h, c.submitted_at, "
        "c.post_text, c.hook FROM clips c WHERE c.state = 'published' AND c.views_48h IS NOT NULL "
        "ORDER BY c.submitted_at"
    ).fetchall()


def length_lift(conn: sqlite3.Connection) -> dict[str, float]:
    """Per length bucket: how its clips do against the account's median, as a
    ranking bonus (-10..+10). Empty until enough clips are measured."""
    rows = measured(conn)
    if len(rows) < MIN_MEASURED:
        return {}
    overall = statistics.median(r["views_48h"] for r in rows) or 1
    by: dict[str, list[int]] = {}
    for r in rows:
        by.setdefault(length_bucket((r["end_ms"] - r["start_ms"]) / 1000), []).append(
            r["views_48h"]
        )
    out = {}
    for name, views in by.items():
        if len(views) >= 3:
            ratio = max(statistics.median(views), 1) / max(overall, 1)
            out[name] = max(-10.0, min(10.0, 10 * math.log2(ratio)))
    return out


def priority(row: Any, now: datetime, lift: dict[str, float]) -> float:
    """How likely a clip is to travel, for ordering the queue: the AI's score,
    plus freshness, plus what this account's numbers say about its length."""
    seconds = (row["end_ms"] - row["start_ms"]) / 1000
    return (
        float(row["score"] or 0)
        + freshness_bonus(row["published_at"], now)
        + lift.get(length_bucket(seconds), 0.0)
    )


def order(
    rows: Sequence[Any], now: datetime, lift: dict[str, float], last_video: str | None = None
) -> list[Any]:
    """Best first, but never two clips of the same video back to back while a
    clip of another video waits."""
    left = sorted(rows, key=lambda r: priority(r, now, lift), reverse=True)
    out: list[Any] = []
    prev = last_video
    while left:
        pick = next((r for r in left if r["video_id"] != prev), None)
        if pick is None or (
            priority(left[0], now, lift) - priority(pick, now, lift) > SAME_VIDEO_PENALTY
        ):
            pick = left[0]
        left.remove(pick)
        out.append(pick)
        prev = pick["video_id"]
    return out


def record_two_day_views(conn: sqlite3.Connection, clip_id: str, views: int,
                         now: datetime) -> None:  # fmt: skip
    """Keep the first reading taken two days or more after posting."""
    row = conn.execute(
        "SELECT submitted_at, published_at, views_48h FROM clips WHERE id = ?", (clip_id,)
    ).fetchone()
    if row is None or row["views_48h"] is not None:
        return
    posted = row["submitted_at"] or row["published_at"]
    if posted and now - db.parse_iso(posted) >= timedelta(hours=48):
        conn.execute("UPDATE clips SET views_48h = ? WHERE id = ?", (views, clip_id))


def low_reach_accounts(conn: sqlite3.Connection) -> dict[str, int]:
    """Accounts whose last few measured posts all stayed near zero: a sign TikTok
    keeps them off the For You feed. {account: how many in a row}."""
    out: dict[str, int] = {}
    by: dict[str, list[int]] = {}
    for r in measured(conn):
        by.setdefault(r["account"] or "", []).append(r["views_48h"])
    for account, views in by.items():
        streak = 0
        for v in reversed(views):
            if v >= LOW_REACH:
                break
            streak += 1
        if streak >= LOW_REACH_STREAK:
            out[account] = streak
    return out


def insights(conn: sqlite3.Connection, tz: Any, labels: dict[str, str] | None = None
             ) -> dict[str, Any]:  # fmt: skip
    """What this account's own numbers say, for the home page (study 5.11)."""
    rows = measured(conn)
    out: dict[str, Any] = {"measured": len(rows), "needed": MIN_MEASURED, "ready": False}
    if not rows:
        return out
    views = [r["views_48h"] for r in rows]
    out["median"] = int(statistics.median(views))
    out["low_reach"] = sum(1 for v in views if v < LOW_REACH)
    if len(rows) < MIN_MEASURED:
        return out
    out["ready"] = True

    def table(key: Any) -> list[dict[str, Any]]:
        groups: dict[str, list[int]] = {}
        for r in rows:
            groups.setdefault(key(r), []).append(r["views_48h"])
        return sorted(
            (
                {"name": k, "clips": len(v), "median": int(statistics.median(v))}
                for k, v in groups.items()
                if k and len(v) >= 3  # fewer says nothing
            ),
            key=lambda g: g["median"],
            reverse=True,
        )

    out["by_length"] = table(lambda r: length_bucket((r["end_ms"] - r["start_ms"]) / 1000))

    def block(r: Any) -> str:  # three-hour blocks: single hours are too thin to read
        if not r["submitted_at"]:
            return ""
        h = db.parse_iso(r["submitted_at"]).astimezone(tz).hour // 3 * 3
        return f"{h:02d}:00-{h + 3:02d}:00"

    out["by_hour"] = table(block)
    if len({r["account"] for r in rows if r["account"]}) > 1:
        names = labels or {}
        out["by_account"] = table(lambda r: names.get(r["account"] or "", r["account"] or ""))
    # Best fifth against worst fifth (study 5.11): the account's real rules.
    ranked = sorted(rows, key=lambda r: r["views_48h"])
    k = max(1, len(ranked) // 5)
    worst, best = ranked[:k], ranked[-k:]

    def avg_len(rs: Sequence[Any]) -> int:
        return round(sum((r["end_ms"] - r["start_ms"]) / 1000 for r in rs) / len(rs))

    out["best_fifth"] = {"median": int(statistics.median(r["views_48h"] for r in best)),
                         "length": avg_len(best)}  # fmt: skip
    out["worst_fifth"] = {"median": int(statistics.median(r["views_48h"] for r in worst)),
                          "length": avg_len(worst)}  # fmt: skip
    return out

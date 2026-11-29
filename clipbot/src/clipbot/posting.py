"""When a clip may post: the rules shared by the scheduler (which posts) and the
dashboard's Queue tab (which shows the order and times ahead of time).

- Posting windows: a few clips per window, many more when a lot are queued
  (`per_window`), 10 minutes apart; the first post of a window keeps the usual
  gap from the previous post.
- "Deploy all" clips skip the windows and post one at a time, the usual gap apart.
- "Send now" clips skip windows and gaps.
- An optional daily limit (`posts_per_day`); none by default.
- The autoclipper (`autoclip.clips_per_day`) sets the pace instead: the same
  number every day, split evenly over the posting windows (half in each of two),
  spaced to fit inside each window (per account when they take turns). Clips made
  beyond the day's number wait for the next days.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from clipbot.config import Settings

BURST_GAP = timedelta(minutes=10)  # between posts inside one window


def per_window(queued: int) -> int:
    """How many clips one posting window takes: one at a time while only a few
    wait; more when the queue is long."""
    if queued <= 3:
        return 1
    if queued <= 8:
        return 2
    if queued <= 15:
        return 3
    if queued <= 30:
        return 5
    return 8


def window_at(s: Settings, t: datetime) -> tuple[datetime, datetime] | None:
    """The posting window `t` falls in, as (start, end), or None."""
    local = t.astimezone(s.tz)
    for w in s.publish.windows:
        if w.contains(local.time()):
            day = local.replace(second=0, microsecond=0)
            return (
                day.replace(hour=w.start.hour, minute=w.start.minute),
                day.replace(hour=w.end.hour, minute=w.end.minute),
            )
    return None


def next_window_start(s: Settings, t: datetime) -> datetime | None:
    """The first posting-window start after `t` (within a week), or None."""
    local = t.astimezone(s.tz)
    starts = []
    for day in range(0, 8):
        base = (local + timedelta(days=day)).replace(hour=0, minute=0, second=0, microsecond=0)
        starts += [
            base.replace(hour=w.start.hour, minute=w.start.minute) for w in s.publish.windows
        ]
    later = sorted(st for st in starts if st > local)
    return later[0] if later else None


def autoclip_plan(
    s: Settings, accounts: int = 1, index: int = 0
) -> tuple[int, dict[tuple[int, int], int]] | None:
    """With the autoclipper on: (posts a day on one timeline, posts per window,
    keyed by the window's start (hour, minute)). None when it is off. `index`:
    which of the accounts this is, so their remainders fall in different windows
    and the day stays even (two accounts at 25: 13 + 12 and 12 + 13)."""
    a = s.autoclip
    if not a.enabled:
        return None
    per_day = math.ceil(a.clips_per_day / max(accounts, 1))
    if s.publish.posts_per_day:
        per_day = min(per_day, s.publish.posts_per_day)
    wins = [(w.start.hour, w.start.minute) for w in s.publish.windows]
    # An even split; the remainder goes to the earliest windows, rotated per account.
    n = max(len(wins), 1)
    base, extra = divmod(per_day, n)
    return per_day, {
        k: base + (1 if (i - index) % n < extra else 0) for i, k in enumerate(sorted(wins))
    }


def _minutes(w: Any) -> int:
    start = w.start.hour * 60 + w.start.minute
    end = w.end.hour * 60 + w.end.minute
    return (end - start) % (24 * 60) or 24 * 60


def earliest(
    s: Settings,
    t: datetime,
    posts: Sequence[datetime],
    queued: int,
    kind: str = "window",
    accounts: int = 1,
    account_index: int = 0,
) -> tuple[datetime | None, str]:
    """The earliest moment at or after `t` a clip may post, and what it waits for.

    `posts`: when earlier posts went out, oldest first. `queued`: clips waiting to
    post. `kind`: "window" (normal), "deployed" (Deploy all) or "now" (Send now).
    None when no window is ever open. `accounts`: how many accounts take turns
    (each has its own timeline), for the autoclipper's share per account."""
    plan = autoclip_plan(s, accounts, account_index)
    limit = plan[0] if plan else s.publish.posts_per_day  # None: no daily limit
    gap = timedelta(minutes=s.publish.min_gap_minutes)
    x, why = t, "next in line"
    for _ in range(100):  # move x forward until every rule allows a post
        recent = [q for q in posts if q > x - timedelta(hours=24)]
        if limit is not None and len(recent) >= limit:
            x, why = recent[-limit] + timedelta(hours=24, seconds=1), f"daily limit of {limit}"
            continue
        if kind == "now":
            break
        if kind == "deployed":
            if posts and x < posts[-1] + gap:
                x, why = posts[-1] + gap, f"{s.publish.min_gap_minutes}-minute gap between posts"
                continue
            break
        w = window_at(s, x)
        if w is None:
            nxt = next_window_start(s, x)
            if nxt is None:
                return None, "no posting windows set"
            x, why = nxt, "next posting window"
            continue
        in_window = [q for q in posts if w[0] <= q < w[1]]
        burst = BURST_GAP
        if plan:
            local = w[0].astimezone(s.tz)
            n = plan[1].get((local.hour, local.minute), 1)
            # Spaced to fit: 25 clips in a two-hour window go about 5 minutes apart.
            burst = max(timedelta(minutes=1), min(BURST_GAP, (w[1] - w[0]) / max(n, 1)))
        else:
            # Sized by the queue as it was when the window opened: posts already
            # made in this window count back in.
            n = per_window(queued + len(in_window))
        if len(in_window) >= n:
            nxt = next_window_start(s, x)
            if nxt is None:
                return None, "no posting windows set"
            x, why = nxt, (
                f"{n} in this window for {s.autoclip.clips_per_day} a day"
                if plan else f"{n} per window with {queued + len(in_window)} queued"
            )  # fmt: skip
            continue
        if in_window and x < in_window[-1] + burst:
            mins = round(burst.total_seconds() / 60)
            x, why = in_window[-1] + burst, f"{mins} minutes after the previous post"
            continue
        if not in_window and posts and x < posts[-1] + gap:
            x, why = posts[-1] + gap, f"{s.publish.min_gap_minutes}-minute gap between posts"
            continue
        break
    return x, why

"""The autoclipper: clip mob runs on its own from one channel.

The user gives a channel and a number of clips a day. Every few minutes the bot
checks whether enough clips are ready or on the way for the next day of posting;
if not, it starts the next video of the channel:

1. The channel's newest videos first (new uploads are noticed within the hour),
   then older ones, going back through the whole channel.
2. Once every video has been clipped, videos are clipped again for more,
   different moments ("rounds"), best-performing videos first.

The clips then go through the usual pipeline (cut, subtitles, checks) and post
in the posting windows, paced so the day's number goes out (posting.py), across
the connected TikTok accounts. The rights check applies as for any channel.
"""

from __future__ import annotations

import json
import math
import shutil
import sqlite3
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

from clipbot import db
from clipbot.config import MAX_CLIPS
from clipbot.logging import get_logger

log = get_logger(__name__)

CHECK_EVERY = timedelta(minutes=2)
NEWEST_EVERY = timedelta(hours=1)  # look for new uploads this often
MAX_IN_PROGRESS = 2  # videos being clipped at once (the bot runs two in parallel)
MAX_ROUNDS = 6  # times one video is clipped for more moments
# Making and posting are separate. Making: as many clips as the free AI allows,
# every request used as soon as the daily limits reset (the most clips per video,
# so the most clips per request). Posting: a fixed number a day, split evenly over
# the posting windows (posting.py); what is made beyond that waits for later days.
# Making stops only at this much stock (in days of posting), or when the disk
# gets near the bot's own safety limit.
MAX_STOCK_DAYS = 30
DISK_MARGIN_GB = 3
PENDING_VIDEO = ("discovered", "acquiring", "acquired", "acquire_failed", "transcribing",
                 "transcribed", "selecting", "selected")  # fmt: skip
CLIPS_ON_THE_WAY = ("selected", "rendering", "rendered")
CLIPS_READY = ("qa_passed", "scheduled", "awaiting_approval")
POSTED = ("publishing", "published")


@dataclass
class Step:
    action: str  # "started" | "again" | "enough" | "busy" | "used_up" | "off" | "error"
    detail: str = ""
    video_id: str | None = None


def _kv_json(conn: sqlite3.Connection, key: str, default: Any) -> Any:
    raw = db.kv_get(conn, key)
    try:
        return json.loads(raw) if raw else default
    except ValueError:
        return default


def _kv_set_json(conn: sqlite3.Connection, key: str, value: Any) -> None:
    with db.tx(conn):
        db.kv_set(conn, key, json.dumps(value))


def day_start(now: datetime, tz: Any) -> datetime:
    return now.astimezone(tz).replace(hour=0, minute=0, second=0, microsecond=0)


def supply(conn: sqlite3.Connection, source_id: str) -> dict[str, int]:
    """Clips ready to post, clips being made, and clips expected from the videos
    still being clipped (their asked-for count)."""
    marks = lambda xs: ",".join("?" * len(xs))  # noqa: E731
    ready = conn.execute(
        f"SELECT COUNT(*) FROM clips c JOIN videos v ON v.id = c.video_id WHERE "
        f"v.source_id = ? AND c.state IN ({marks(CLIPS_READY)})",
        (source_id, *CLIPS_READY),
    ).fetchone()[0]
    making = conn.execute(
        f"SELECT COUNT(*) FROM clips c JOIN videos v ON v.id = c.video_id WHERE "
        f"v.source_id = ? AND c.state IN ({marks(CLIPS_ON_THE_WAY)})",
        (source_id, *CLIPS_ON_THE_WAY),
    ).fetchone()[0]
    pending_rows = conn.execute(
        f"SELECT meta_json, state FROM videos WHERE source_id = ? AND state IN "
        f"({marks(PENDING_VIDEO)})",
        (source_id, *PENDING_VIDEO),
    ).fetchall()
    expected = 0
    for r in pending_rows:
        if r["state"] == "selected":
            continue  # its clips are counted above
        meta = json.loads(r["meta_json"] or "{}")
        expected += int(meta.get("clip_count") or 3)
    return {"ready": ready, "making": making, "expected": expected,
            "videos": len(pending_rows)}  # fmt: skip


def counts_today(
    conn: sqlite3.Connection, source_id: str, now: datetime, tz: Any
) -> dict[str, int]:
    start = db.iso(day_start(now, tz))
    made = conn.execute(
        "SELECT COUNT(*) FROM clips c JOIN videos v ON v.id = c.video_id WHERE v.source_id = ? "
        "AND c.created_at >= ? AND c.state NOT IN ('selected', 'rendering')",
        (source_id, start),
    ).fetchone()[0]
    posted = conn.execute(
        "SELECT COUNT(*) FROM clips c JOIN videos v ON v.id = c.video_id WHERE v.source_id = ? "
        "AND c.state IN ('publishing', 'published') AND c.submitted_at >= ?",
        (source_id, start),
    ).fetchone()[0]
    return {"made": made, "posted": posted}


class AutoClipper:
    """One step of the autoclipper, run by the bot every few minutes."""

    def __init__(self, pipe: Any) -> None:
        self.pipe = pipe
        self.conn: sqlite3.Connection = pipe.conn
        self.cfg = pipe.cfg

    @property
    def settings(self) -> Any:
        return self.cfg.settings.autoclip

    def _key(self, name: str) -> str:
        return f"autoclip:{self.settings.source_id}:{name}"

    # ------------------------------------------------------------------ the channel

    def _uploads(self, now: datetime) -> tuple[list[str], bool]:
        """The channel's uploads known so far (newest first), and whether there
        are older pages still to read."""
        source = self.pipe.source_by_id(self.settings.source_id)
        ids: list[str] = _kv_json(self.conn, self._key("uploads"), [])
        token = db.kv_get(self.conn, self._key("next_page"))
        checked = db.kv_get(self.conn, self._key("newest_at"))
        if not ids or not checked or now - db.parse_iso(checked) >= NEWEST_EVERY:
            first, nxt = self.pipe.yt.uploads(source.youtube_channel_id)
            fresh = [i for i in first if i not in ids]
            if not ids:
                token = nxt or ""
            ids = fresh + ids
            _kv_set_json(self.conn, self._key("uploads"), ids)
            with db.tx(self.conn):
                db.kv_set(self.conn, self._key("newest_at"), db.iso(now))
                db.kv_set(self.conn, self._key("next_page"), token or "")
        return ids, bool(token)

    def _older_page(self) -> bool:
        """Read the next page of older uploads. False at the end of the channel."""
        token = db.kv_get(self.conn, self._key("next_page"))
        if not token:
            return False
        source = self.pipe.source_by_id(self.settings.source_id)
        page, nxt = self.pipe.yt.uploads(source.youtube_channel_id, token)
        ids: list[str] = _kv_json(self.conn, self._key("uploads"), [])
        ids += [i for i in page if i not in ids]
        _kv_set_json(self.conn, self._key("uploads"), ids)
        with db.tx(self.conn):
            db.kv_set(self.conn, self._key("next_page"), nxt or "")
        return True

    # ------------------------------------------------------------------ one step

    def step(self, now: datetime) -> Step:
        s = self.settings
        if not s.enabled or not s.source_id:
            return Step("off")
        try:
            source = self.pipe.source_by_id(s.source_id)
        except KeyError:
            return Step("error", "the autoclipper's channel is no longer in your channels")
        have = supply(self.conn, source.id)
        on_hand = have["ready"] + have["making"] + have["expected"]
        target = s.clips_per_day * MAX_STOCK_DAYS
        if on_hand >= target:
            return Step("enough", f"{on_hand} clips ready or on the way")
        free_gb = shutil.disk_usage(self.pipe.paths.root).free / 1024**3
        need = self.cfg.settings.safety.min_free_disk_gb + DISK_MARGIN_GB
        if free_gb < need:  # before the bot's own disk check pauses posting too
            return Step("disk", f"{free_gb:.1f} GB free; making more clips needs {need:g} GB")
        waiting = self.conn.execute(
            "SELECT COUNT(*) FROM videos WHERE source_id = ? AND state = 'transcribed' "
            "AND next_attempt_at > ?",
            (source.id, db.iso(now)),
        ).fetchone()[0]
        if waiting:  # the AI is out for now: starting more videos would only queue them
            return Step("waiting_ai", f"{waiting} video(s) wait for the AI")
        if have["videos"] >= MAX_IN_PROGRESS:
            return Step("busy", f"{have['videos']} videos being clipped")
        count = MAX_CLIPS  # the most clips per AI request
        started = self._start_new(now, source, count)
        if started:
            return started
        again = self._clip_again(now, source, count)
        if again:
            return again
        return Step("used_up", "every video of the channel was clipped as often as it can be")

    def _start_new(self, now: datetime, source: Any, count: int) -> Step | None:
        for _ in range(40):  # pages of up to 50 videos
            ids, more = self._uploads(now)
            known = {
                r[0]
                for r in self.conn.execute(
                    f"SELECT id FROM videos WHERE id IN ({','.join('?' * len(ids))})", ids
                )
            } if ids else set()  # fmt: skip
            fresh = [i for i in ids if i not in known]
            for batch_start in range(0, len(fresh), 50):
                batch = fresh[batch_start : batch_start + 50]
                metas = self.pipe.yt.videos(batch)
                for vid in batch:  # newest first
                    meta = metas.get(vid)
                    if meta is None or meta.live_status in ("live", "upcoming"):
                        continue
                    decision = self.pipe._gate(meta, source, None)  # older videos are fine
                    reg = self.pipe.register(meta, source, decision, "autoclip", count)
                    if reg.state == "discovered":
                        log.info("autoclip_started", video_id=vid, clips=count)
                        return Step("started", f"{count} clips from “{meta.title}”", vid)
            if not (more and self._older_page()):
                return None
        return None

    def _clip_again(self, now: datetime, source: Any, count: int) -> Step | None:
        """More, different clips from a video already clipped: the one whose clips
        did best (views two days after posting), then the one clipped least."""
        rows = self.conn.execute(
            "SELECT v.*, AVG(c.views_48h) AS reach, COUNT(c.id) AS clips FROM videos v "
            "LEFT JOIN clips c ON c.video_id = v.id WHERE v.source_id = ? AND v.state = 'done' "
            "AND v.transcript_path IS NOT NULL GROUP BY v.id",
            (source.id,),
        ).fetchall()

        def rounds(r: sqlite3.Row) -> int:
            return int(json.loads(r["meta_json"] or "{}").get("round", 1))

        options = [r for r in rows if rounds(r) < MAX_ROUNDS]
        if not options:
            return None
        options.sort(key=lambda r: (rounds(r), -(r["reach"] or 0), -(r["duration_sec"] or 0)))
        row = options[0]
        reg = self.pipe._again(row["id"], row, count)
        if reg.again != "more":
            return None
        log.info("autoclip_again", video_id=row["id"], round=rounds(row) + 1)
        return Step("again", f"{count} more clips from “{row['title']}”", row["id"])


def status(conn: sqlite3.Connection, cfg: Any, now: datetime) -> dict[str, Any]:
    """What the Autoclipper tab shows."""
    s = cfg.settings.autoclip
    out: dict[str, Any] = {"enabled": s.enabled, "target": s.clips_per_day,
                           "source_id": s.source_id}  # fmt: skip
    if not s.source_id:
        return out
    source = next((x for x in cfg.sources if x.id == s.source_id), None)
    out["channel"] = source.name if source else s.source_id
    out["supply"] = supply(conn, s.source_id)
    out["today"] = counts_today(conn, s.source_id, now, cfg.settings.tz)
    out["used"] = conn.execute(
        "SELECT COUNT(*) FROM videos WHERE source_id = ? AND state = 'done'", (s.source_id,)
    ).fetchone()[0]
    ids = _kv_json(conn, f"autoclip:{s.source_id}:uploads", [])
    out["known"] = len(ids)
    out["more_pages"] = bool(db.kv_get(conn, f"autoclip:{s.source_id}:next_page"))
    last = _kv_json(conn, "autoclip:last_step", {})
    out["last"] = last
    out["progress"] = min(1.0, out["today"]["posted"] / max(s.clips_per_day, 1))
    out["per_window"] = math.ceil(s.clips_per_day / max(len(cfg.settings.publish.windows), 1))
    out["stock_days"] = round(
        (out["supply"]["ready"] + out["supply"]["making"] + out["supply"]["expected"])
        / max(s.clips_per_day, 1), 1
    )  # fmt: skip
    return out


def ai_status(conn: sqlite3.Connection, now: datetime) -> dict[str, Any]:
    """Which AI services are used up and until when, and videos waiting for AI."""
    state = _kv_json(conn, "ai:state", {})
    services = []
    for key, st in state.items():
        until = st.get("out_until")
        out = datetime.fromtimestamp(until, now.tzinfo) if until else None
        services.append({"key": key, "name": st.get("name", key),
                         "out_until": out if out and out > now else None})  # fmt: skip
    waiting = conn.execute(
        "SELECT COUNT(*) FROM videos WHERE state = 'transcribed' AND next_attempt_at > ?",
        (db.iso(now),),
    ).fetchone()[0]
    usable = [s for s in services if not s["out_until"]]
    back = min((s["out_until"] for s in services if s["out_until"]), default=None)
    return {"services": services, "waiting": waiting, "all_out": bool(services) and not usable,
            "back": back}  # fmt: skip


def record(conn: sqlite3.Connection, step: Step, now: datetime) -> None:
    _kv_set_json(conn, "autoclip:last_step",
                 {"action": step.action, "detail": step.detail, "at": db.iso(now)})  # fmt: skip

"""The autoclipper: clip a channel on its own, a number of clips a day."""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import httpx

from clipbot import autoclip, db, posting
from clipbot.pipeline import Pipeline
from clipbot.sources.youtube_api import YouTubeAPI
from tests.factories import meta
from tests.test_scheduler import DAY1, build


class Channel:
    """A fake YouTube with one channel: `pages` of uploads, newest first."""

    def __init__(self, pages: list[list[str]], short: set[str] = frozenset()) -> None:
        self.pages = pages
        self.short = set(short)
        self.calls: list[str | None] = []

    def uploads(self, channel_id: str, page_token: str | None = None):
        self.calls.append(page_token)
        i = int(page_token or 0)
        nxt = str(i + 1) if i + 1 < len(self.pages) else None
        return list(self.pages[i]), nxt

    def videos(self, ids):
        return {
            v: meta(v, title=f"Video {v}", duration_sec=60 if v in self.short else 1800)
            for v in ids
        }

    def video(self, vid):
        return self.videos([vid])[vid]


def setup(env, target: int = 6, pages=None, short=frozenset()):
    cfg, paths, conn = env
    cfg = cfg.model_copy(
        update={
            "settings": cfg.settings.model_copy(
                update={
                    "autoclip": cfg.settings.autoclip.model_copy(
                        update={"enabled": True, "source_id": "mine", "clips_per_day": target}
                    )
                }
            )
        }
    )
    yt = Channel(pages or [["vid0000000a", "vid0000000b"], ["vid0000000c"]], short)
    pipe = Pipeline(conn, cfg, paths, youtube=yt, feed_fetcher=lambda ch: [],
                    clock=lambda: DAY1)  # fmt: skip
    return autoclip.AutoClipper(pipe), pipe, yt


def finish(env, vid: str, tmp_path: Path) -> None:
    """Pretend a video was clipped: done, with a transcript, no clips left to post."""
    t = tmp_path / f"{vid}.json"
    t.write_text("{}")
    env[2].execute(
        "UPDATE videos SET state = 'done', transcript_path = ? WHERE id = ?", (str(t), vid)
    )


def test_channel_uploads_newest_first_in_pages() -> None:
    seen = {}

    def handler(req: httpx.Request) -> httpx.Response:
        seen.update(req.url.params)
        return httpx.Response(200, json={
            "items": [{"contentDetails": {"videoId": "vid0000000a"}},
                      {"contentDetails": {"videoId": "vid0000000b"}}],
            "nextPageToken": "CAIQAA"})  # fmt: skip

    yt = YouTubeAPI(
        "k", http=httpx.Client(base_url="https://x", transport=httpx.MockTransport(handler))
    )
    ids, nxt = yt.uploads("UCabcdefghijklmnopqrstuv")
    assert ids == ["vid0000000a", "vid0000000b"] and nxt == "CAIQAA"
    assert seen["playlistId"] == "UUabcdefghijklmnopqrstuv" and yt.units_used == 1


def test_newest_first_then_older_then_more_clips(env, tmp_path: Path) -> None:
    ac, _, _ = setup(env, target=5, short={"vid0000000b"})
    s = ac.step(DAY1)
    assert s.action == "started" and s.video_id == "vid0000000a"
    row = env[2].execute("SELECT * FROM videos WHERE id = 'vid0000000a'").fetchone()
    m = json.loads(row["meta_json"])
    assert m["origin"] == "autoclip" and m["clip_count"] == 10  # the most per AI request

    # It keeps making clips while the AI allows, beyond the day's 5:
    s = ac.step(DAY1)  # b is too short (skipped), so the next page's c
    assert s.action == "started" and s.video_id == "vid0000000c"
    skipped = env[2].execute("SELECT state FROM videos WHERE id = 'vid0000000b'").fetchone()
    assert skipped["state"] == "skipped"
    assert ac.step(DAY1).action == "busy"  # two at once
    finish(env, "vid0000000a", tmp_path)
    finish(env, "vid0000000c", tmp_path)

    s = ac.step(DAY1)  # the whole channel is clipped: more, different clips
    assert s.action == "again" and s.video_id in ("vid0000000a", "vid0000000c")
    finish(env, s.video_id, tmp_path)
    for vid in ("vid0000000a", "vid0000000c"):
        env[2].execute("UPDATE videos SET meta_json = json_set(meta_json, '$.round', 6) "
                       "WHERE id = ?", (vid,))  # fmt: skip
    assert ac.step(DAY1).action == "used_up"


def test_new_uploads_are_noticed_and_go_first(env, tmp_path: Path) -> None:
    ac, _, yt = setup(env, target=3)
    assert ac.step(DAY1).video_id == "vid0000000a"
    finish(env, "vid0000000a", tmp_path)
    yt.pages[0] = ["vid0000000n", *yt.pages[0]]  # a new upload
    assert ac.step(DAY1 + timedelta(minutes=5)).video_id == "vid0000000b"  # not seen yet
    finish(env, "vid0000000b", tmp_path)
    assert ac.step(DAY1 + timedelta(hours=2)).video_id == "vid0000000n"


def test_stops_making_at_a_month_of_stock_or_near_the_disk_limit(env, monkeypatch) -> None:
    import shutil
    from collections import namedtuple

    ac, _, _ = setup(env, target=1)
    monkeypatch.setattr(autoclip, "supply", lambda conn, sid: {
        "ready": 30, "making": 0, "expected": 0, "videos": 0})  # fmt: skip
    assert ac.step(DAY1).action == "enough"  # 30 days of 1 a day
    monkeypatch.setattr(autoclip, "supply", lambda conn, sid: {
        "ready": 0, "making": 0, "expected": 0, "videos": 0})  # fmt: skip
    usage = namedtuple("usage", "total used free")
    monkeypatch.setattr(shutil, "disk_usage", lambda p: usage(100 * 1024**3, 0, 6 * 1024**3))
    s = ac.step(DAY1)
    assert s.action == "disk" and "6.0 GB free" in s.detail


def test_at_most_two_videos_at_once_and_count_follows_the_gap(env) -> None:
    ac, _, _ = setup(env, target=40)
    first = ac.step(DAY1)
    assert first.action == "started" and "10 clips" in first.detail  # 10 at most per video
    assert ac.step(DAY1).action == "started"
    assert ac.step(DAY1).action == "busy"


def test_day_target_paces_the_posting_windows(env) -> None:
    cfg = env[0]
    s = cfg.settings.model_copy(update={
        "autoclip": cfg.settings.autoclip.model_copy(update={"enabled": True, "clips_per_day": 50}),
        "publish": cfg.settings.publish.model_copy(
            update={"posts_per_day": None, "min_gap_minutes": 10}),
    })  # fmt: skip
    tz = ZoneInfo("Europe/Warsaw")
    # Half in each window, every day; with two accounts the day is still 25 + 25.
    plan = [posting.autoclip_plan(s, 2, i)[1] for i in (0, 1)]
    assert [sum(p[k] for p in plan) for k in sorted(plan[0])] == [25, 25]
    assert sorted(posting.autoclip_plan(s, 1)[1].values()) == [25, 25]
    for accounts, per_account in ((1, 50), (2, 25)):
        t, posts = datetime(2026, 11, 23, tzinfo=tz), []
        for _ in range(200):
            at, _why = posting.earliest(s, t, posts, 999, accounts=accounts)
            if at.astimezone(tz).date() != t.date():
                break
            posts.append(at)
            t = at
        assert len(posts) == per_account
        for p in posts:  # all inside a posting window
            assert any(w.contains(p.astimezone(tz).time()) for w in s.publish.windows)
    plan = posting.autoclip_plan(s, 1)
    assert plan[0] == 50 and sum(plan[1].values()) >= 50


def test_bot_takes_a_step_every_couple_of_minutes(env) -> None:
    _, pipe, _ = setup(env)
    sched, _, _, _ = build(env, cfg=pipe.cfg)
    sched.pipe._yt = pipe._yt
    from clipbot.scheduler import TickReport

    r = TickReport([])
    sched.maybe_autoclip(r)
    assert any("autoclip: started" in a for a in r.actions)
    r2 = TickReport([])
    sched.maybe_autoclip(r2)
    assert r2.actions == []  # not again within two minutes
    last = json.loads(db.kv_get(env[2], "autoclip:last_step"))
    assert last["action"] == "started"


def test_autoclipper_tab(config_dir: Path, monkeypatch) -> None:
    from clipbot import accounts as acc
    from clipbot.config import load_config
    from tests.test_web import client, token

    c = client(config_dir)
    page = c.get("/upload?tab=auto").text
    assert "Start Autoclipper" in page and 'aria-current="page"' in page
    monkeypatch.setattr(acc, "resolve_channel", lambda link, yt: acc.ChannelRef(
        "UCabcdefghijklmnopqrstuv", "Mine"))  # fmt: skip
    csrf = token(c, "/upload?tab=auto")
    r = c.post("/autoclip/start", data={"csrf": csrf, "link": "https://www.youtube.com/@mine",
               "rights": "own", "clips_per_day": "50"}, follow_redirects=True)  # fmt: skip
    assert "Autoclipper on: 50 clips a day" in r.text
    s = load_config(config_dir, env_file=None).settings
    assert s.autoclip.enabled and s.autoclip.source_id == "mine" and s.autoclip.clips_per_day == 50
    assert s.review_mode == "auto"
    assert "Running" in c.get("/autoclip/panel").text
    bad = c.post("/autoclip/start", data={"csrf": csrf, "clips_per_day": "0"},
                 follow_redirects=True)  # fmt: skip
    assert "between 1 and 500" in bad.text
    r = c.post("/autoclip/stop", data={"csrf": csrf}, follow_redirects=True)
    assert "Autoclipper off" in r.text
    assert not load_config(config_dir, env_file=None).settings.autoclip.enabled


def test_waits_for_the_ai_instead_of_queueing_more(env, tmp_path: Path) -> None:
    ac, _, _ = setup(env, target=20)
    assert ac.step(DAY1).action == "started"
    env[2].execute(
        "UPDATE videos SET state = 'transcribed', next_attempt_at = ? WHERE id = 'vid0000000a'",
        (db.iso(DAY1 + timedelta(hours=5)),),
    )
    s = ac.step(DAY1)
    assert s.action == "waiting_ai" and "1 video" in s.detail


def test_ai_status_for_the_panel(env) -> None:
    now = DAY1
    db.kv_set(env[2], "ai:state", json.dumps({
        "openrouter": {"name": "OpenRouter", "out_until": (now + timedelta(hours=3)).timestamp()},
        "groq": {"name": "Groq", "out_until": None}}))  # fmt: skip
    st = autoclip.ai_status(env[2], now)
    assert not st["all_out"] and st["back"] == now + timedelta(hours=3)
    db.kv_set(
        env[2],
        "ai:state",
        json.dumps(
            {
                "openrouter": {
                    "name": "OpenRouter",
                    "out_until": (now + timedelta(hours=3)).timestamp(),
                }
            }
        ),
    )
    assert autoclip.ai_status(env[2], now)["all_out"]

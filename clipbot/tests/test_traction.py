"""Posting for reach (TikTok algorithm study): one account per clip, a queue ranked
for traction, captions packaged for search, and learning from two-day views."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

import pytest

from clipbot import db, stats, traction
from clipbot.post import autotok_poster as at
from clipbot.post.base import PostStatus, SubmitResult
from clipbot.post.text import GENERIC_TAGS, build_post_text, hashtags, strip_bait
from tests.test_scheduler import DAY1, AutoPublishPoster, build, run_for, seed_clips


def live(env, mode: str = "spread"):
    cfg = env[0]
    return cfg.model_copy(
        update={
            "settings": cfg.settings.model_copy(
                update={
                    "dry_run": False,
                    "publish": cfg.settings.publish.model_copy(update={"accounts_mode": mode}),
                }
            )
        }
    )


class TwoAccounts(AutoPublishPoster):
    """A poster with two TikTok accounts."""

    def __init__(self) -> None:
        super().__init__()
        self.to: list[tuple[str, str]] = []

    def targets(self) -> list[str]:
        return ["clipbot", "clipbot-2"]

    def submit_to(self, account, video, text, privacy, request_id):
        self.to.append((account, request_id))
        self.known.add(request_id)
        return SubmitResult(request_id)

    def status(self, request_id: str) -> PostStatus:
        acct = next((a for a, r in self.to if r == request_id), "clipbot")
        if request_id in self.known:
            return PostStatus("published", post_id="7400000000000000001",
                              raw={"posts": [{"account": acct, "label": acct,
                                              "video_id": "7400000000000000001"}]})  # fmt: skip
        return PostStatus("not_found")


# ---------------------------------------------------------------- one account per clip


def test_accounts_take_turns_each_at_its_own_pace(env) -> None:
    seed_clips(env, 10)
    sched, poster, _, clock = build(env, TwoAccounts(), cfg=live(env))
    clock[0] = DAY1.replace(hour=11, minute=55)
    run_for(sched, clock, hours=10)
    accounts = [a for a, _ in poster.to]
    assert poster.submits == []  # never "every account"
    assert len(poster.to) == len({r for _, r in poster.to})  # each clip once
    assert set(accounts) == {"clipbot", "clipbot-2"}
    assert accounts[:2] == ["clipbot", "clipbot-2"]  # both start when the window opens
    rows = env[2].execute("SELECT account FROM clips WHERE state = 'published'").fetchall()
    assert {r[0] for r in rows} == {"clipbot", "clipbot-2"}

    # The same day with one shared pace posts fewer clips.
    env[2].execute("UPDATE clips SET state = 'qa_passed', submitted_at = NULL, account = NULL")
    single, poster1, _, clock1 = build(env, cfg=live(env, "mirror"))
    clock1[0] = DAY1.replace(hour=11, minute=55)
    run_for(single, clock1, hours=10)
    assert len(poster1.submits) < len(poster.to)


def test_signed_out_account_hands_its_turn_on(tmp_path: Path) -> None:
    for n in ("clipbot", "clipbot-2"):
        (tmp_path / "accounts").mkdir(exist_ok=True)
        (tmp_path / "accounts" / f"{n}.json").write_text("{}")
    calls = []

    def up(video, caption, vis, account):
        calls.append(account)
        if account == "clipbot":
            raise type("NotLoggedInError", (Exception,), {})("signed out")
        return type("R", (), {"video_id": "7400000000000000009", "response": {}})()

    p = at.AutotokPoster(tmp_path, uploader=up)
    p.submit_to("clipbot", tmp_path / "c.mp4", "t", None, "cb-c1-1")
    assert calls == ["clipbot", "clipbot-2"]
    assert p.targets() == ["clipbot-2"]  # the signed-out one sits out
    st = p.status("cb-c1-1")
    assert st.state == "published" and st.raw["posts"][0]["account"] == "clipbot-2"
    p.submit_to("clipbot-2", tmp_path / "c.mp4", "t", None, "cb-c1-2")  # a retry: never twice
    assert calls == ["clipbot", "clipbot-2"]


# ---------------------------------------------------------------- queue order


def _row(cid, video, score, seconds=30, published=None):
    return {"id": cid, "video_id": video, "score": score, "start_ms": 0,
            "end_ms": seconds * 1000, "published_at": published}  # fmt: skip


def test_fresh_moments_first_and_no_two_of_one_video_in_a_row() -> None:
    now = DAY1
    old = db.iso(now - timedelta(days=30))
    fresh = db.iso(now - timedelta(hours=10))
    rows = [_row("a1", "A", 80, published=old), _row("a2", "A", 79, published=old),
            _row("b1", "B", 70, published=fresh), _row("c1", "C", 75, published=old)]  # fmt: skip
    ids = [r["id"] for r in traction.order(rows, now, {})]
    assert ids[0] == "b1"  # 70 + 15 for a video published today
    assert ids == ["b1", "a1", "c1", "a2"]  # a2 waits: a1 just went
    # A far better clip still goes first even if its video just posted.
    rows = [_row("a1", "A", 95), _row("b1", "B", 60)]
    assert [r["id"] for r in traction.order(rows, now, {}, last_video="A")] == ["a1", "b1"]


def test_lengths_that_travel_get_priority(env) -> None:
    conn = env[2]
    seed_clips(env, 24, state="published")
    for i, (cid,) in enumerate(conn.execute("SELECT id FROM clips ORDER BY id").fetchall()):
        long_ = i % 2 == 0
        conn.execute(
            "UPDATE clips SET end_ms = start_ms + ?, views_48h = ?, submitted_at = ? WHERE id = ?",
            (75000 if long_ else 20000, 4000 if long_ else 500,
             db.iso(DAY1 + timedelta(hours=i)), cid),
        )  # fmt: skip
    lift = traction.length_lift(conn)
    assert lift["60-90 s"] > 0 > lift["under 30 s"]
    rows = [_row("short", "A", 80, 20), _row("long", "B", 75, 75)]
    assert traction.order(rows, DAY1, lift)[0]["id"] == "long"
    ins = traction.insights(conn, DAY1.tzinfo)
    assert ins["ready"] and ins["by_length"][0]["name"] == "60-90 s"
    assert ins["best_fifth"]["length"] == 75 and ins["worst_fifth"]["length"] == 20


# ---------------------------------------------------------------- measuring


def test_two_day_views_are_kept_and_read_first(env) -> None:
    conn = env[2]
    seed_clips(env, 2, state="published")
    conn.execute(
        "UPDATE clips SET post_url = 'https://www.tiktok.com/@_/video/7400000000000000' || "
        "substr(id, 5), published_at = ?, submitted_at = ?",
        (db.iso(DAY1), db.iso(DAY1)),
    )
    stats.refresh_views(conn, DAY1 + timedelta(hours=5), fetch=lambda v: 100, pause_s=0)
    assert conn.execute("SELECT COUNT(*) FROM clips WHERE views_48h IS NULL").fetchone()[0] == 2
    seen = []
    later = DAY1 + timedelta(hours=49)
    assert stats.refresh_views(conn, later, limit=1, fetch=lambda v: seen.append(v) or 900,
                               pause_s=0) == 1  # fmt: skip
    assert conn.execute("SELECT COUNT(*) FROM clips WHERE views_48h = 900").fetchone()[0] == 1


def test_posts_kept_off_the_feed_raise_one_alert(env) -> None:
    conn = env[2]
    seed_clips(env, 4, state="published")
    for i, (cid,) in enumerate(conn.execute("SELECT id FROM clips ORDER BY id").fetchall()):
        conn.execute(
            "UPDATE clips SET account = 'clipbot', views_48h = ?, submitted_at = ? WHERE id = ?",
            (5000 if i == 0 else 3, db.iso(DAY1 + timedelta(hours=i)), cid),
        )
    assert traction.low_reach_accounts(conn) == {"clipbot": 3}
    sched, _, notifier, _ = build(env)
    from clipbot.scheduler import TickReport

    sched.warn_low_reach(TickReport([]))
    sched.warn_low_reach(TickReport([]))
    assert len(notifier.sent) == 1 and "For You" in notifier.sent[0][1]


# ---------------------------------------------------------------- captions


def test_caption_asks_for_comments_never_for_likes() -> None:
    assert strip_bait("Franiu78 to zrobił. Obserwuj po więcej! Czy miał rację?") == (
        "Franiu78 to zrobił. Czy miał rację?"
    )
    assert strip_bait("Follow for part 2. Was he right?") == "Was he right?"
    assert strip_bait("Polubił to miejsce. Zostałbyś?") == "Polubił to miejsce. Zostałbyś?"


def test_two_or_three_specific_hashtags(env) -> None:
    ps = env[0].settings.post.model_copy(update={"max_hashtags": 3, "extra_hashtags": []})
    tags = hashtags(["fyp", "Franiu78", "viral", "wyprawa", "góry", "dlaciebie", "nauka"], ps)
    assert tags == ["franiu78", "wyprawa", "góry"] and not set(tags) & GENERIC_TAGS
    mine = ps.model_copy(update={"extra_hashtags": ["fyp"]})
    assert hashtags(["franiu78"], mine)[0] == "fyp"  # your own tags are always kept


def test_a_caption_you_wrote_is_posted_as_written(env) -> None:
    src = env[0].sources[0]
    ps = env[0].settings.post
    kw = dict(model_tags=["fyp", "a"], source=src, channel_title="C", video_url=None, ps=ps)
    assert "Obserwuj" not in build_post_text(hook="Tytuł", summary="Obserwuj mnie!", **kw)
    mine = build_post_text(hook="Tytuł", summary="Obserwuj mnie!", written_by_you=True, **kw)
    assert "Obserwuj mnie!" in mine and "#fyp" in mine


# ---------------------------------------------------------------- dashboard


def test_queue_shows_which_account_each_clip_goes_to(env) -> None:
    from clipbot.web.status import posting_queue

    seed_clips(env, 4)
    q = posting_queue(env[2], live(env).settings, DAY1.replace(hour=11),
                      accounts=[("clipbot", "@main"), ("clipbot-2", "@second")])  # fmt: skip
    assert [x["account"] for x in q[:2]] == ["@main", "@second"]
    assert q[0]["eta"] == q[1]["eta"] == DAY1.replace(hour=12)  # both accounts at noon


def test_settings_choose_how_accounts_are_used(config_dir: Path) -> None:
    from clipbot.config import load_config
    from clipbot.models import DataPaths
    from clipbot.web.app import set_poster
    from tests.test_web import client, token

    set_poster(config_dir, "autotok")
    home = at.autotok_home(DataPaths(load_config(config_dir, env_file=None).settings.data_dir).root)
    at.record_consent(home)
    (home / "accounts").mkdir(parents=True)
    for n in ("clipbot", "clipbot-2"):
        (home / "accounts" / f"{n}.json").write_text("{}")
    c = client(config_dir)
    page = c.get("/settings").text
    assert "One account per clip" in page and "take turns" in page
    r = c.post("/setup/tiktok/mode", data={"csrf": token(c, "/settings"), "mode": "mirror"},
               follow_redirects=True)  # fmt: skip
    assert "Every clip now goes to every account" in r.text
    assert load_config(config_dir, env_file=None).settings.publish.accounts_mode == "mirror"


_ = pytest

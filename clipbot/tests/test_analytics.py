"""Analytics: every post's numbers over time, per account and all together."""

from __future__ import annotations

from datetime import timedelta
from pathlib import Path

from clipbot import analytics as an
from clipbot import db, stats
from tests.test_posters import T0, seed

FIXTURE = Path(__file__).parent / "fixtures" / "tiktok_video_page.html"


def test_a_tiktok_page_gives_every_number() -> None:
    st = stats.parse_stats(FIXTURE.read_text())
    assert st["views"] == 598700 and st["likes"] == 98900 and st["comments"] == 1327
    assert st["shares"] == 362 and st["saves"] == 59215
    assert st["author"] == "tiktok" and st["followers"] == 97200000 and st["videos"] == 1520
    assert st["posted_at"].year == 2022
    assert stats.parse_play_count(FIXTURE.read_text()) == 598700


def reading(views, author="main", followers=1000, posted=T0):
    return {"views": views, "likes": views // 10, "comments": views // 100,
            "shares": views // 200,
            "saves": views // 50, "author": author, "followers": followers, "hearts": 5000,
            "videos": 3, "posted_at": posted}  # fmt: skip


def two_accounts(env):
    seed(env)
    conn = env[2]
    # clip c1 on @main: posted at T0, read three times; another post on @second.
    stats.record_post(conn, "c1", "7400000000000000001", "clipbot", "", reading(100), T0)
    stats.record_post(conn, "c1", "7400000000000000001", "clipbot", "",
                      reading(300, followers=1100), T0 + timedelta(days=1))  # fmt: skip
    # Unchanged: no new reading is kept.
    stats.record_post(conn, "c1", "7400000000000000001", "clipbot", "",
                      reading(300, followers=1100), T0 + timedelta(days=2))  # fmt: skip
    stats.record_post(conn, "c1", "7400000000000000002", "clipbot-2", "",
                      reading(50, "second", 200, T0 + timedelta(days=1)),
                      T0 + timedelta(days=1, hours=2))  # fmt: skip
    return conn


def test_readings_become_gains_per_day_and_account(env) -> None:
    conn = two_accounts(env)
    assert conn.execute("SELECT COUNT(*) FROM tt_post_stats").fetchone()[0] == 3  # no repeat
    accs = an.accounts(conn, {"clipbot": "Main", "clipbot-2": "Second"})
    assert [a.label for a in accs] == ["@main", "@second"]
    assert accs[0].extra["nickname"] == "Main" and accs[0].followers == 1100
    assert accs[0].color != accs[1].color
    since, until = T0 - timedelta(days=1), T0 + timedelta(days=3)
    s = an.summary(conn, None, since, until, accs)
    assert s["gained"]["views"] == 350 and s["gained"]["likes"] == 35
    assert s["followers"] == 1300 and s["followers_gained"] == 100  # 1100 - 1000 (+0 on second)
    assert s["posts"] == 2 and s["engagement"] == (35 + 3 + 1 + 7) / 350
    one = an.summary(conn, "main", since, until, accs)
    assert one["gained"]["views"] == 300 and one["posts"] == 1
    days = an.daily(an.increments(conn, "main"), since, until, env[0].settings.tz)
    assert [v for _, v in days if v] == [100, 200]  # first reading on the day posted


def test_change_against_the_period_before(env) -> None:
    conn = two_accounts(env)
    accs = an.accounts(conn)
    later = T0 + timedelta(days=10)
    stats.record_post(conn, "c1", "7400000000000000001", "clipbot", "", reading(900), later)
    s = an.summary(conn, "main", T0 + timedelta(days=5), T0 + timedelta(days=11), accs)
    assert s["gained"]["views"] == 600 and s["previous"]["views"] == 300  # 100 + 200
    assert s["change"]["views"] == 1.0


def test_tables_and_breakdowns(env) -> None:
    conn = two_accounts(env)
    accs = an.accounts(conn)
    since, until = T0 - timedelta(days=1), T0 + timedelta(days=3)
    t = an.post_table(conn, None, since, until, accs)
    assert [p["views"] for p in t["best"]] == [300, 50] and t["best"][0]["account"] == "@main"
    assert t["best"][0]["url"].endswith("/@main/video/7400000000000000001")
    parts = an.breakdowns(conn, None, since, until, env[0].settings.tz)
    assert parts["length"] == []  # fewer than 3 posts in a group say nothing
    assert parts["source"][0]["total"] == 350


def test_chart_geometry() -> None:
    from datetime import date

    pts = [(date(2026, 11, 1) + timedelta(days=i), (i % 5) * 100) for i in range(30)]
    ch = an.columns([("a", "#338ced", pts), ("b", "#e76624", pts)])
    assert not ch["empty"] and len(ch["cols"]) == 30 and ch["top"] == 1000
    seg_widths = {g["w"] for c in ch["cols"] for g in c["segs"]}
    assert max(seg_widths) <= 24  # thin bars
    tall = max(ch["cols"], key=lambda c: c["total"])
    assert tall["segs"][-1].get("cap") and not tall["segs"][0].get("cap")
    assert tall["segs"][1]["y"] + tall["segs"][1]["h"] < tall["segs"][0]["y"]  # 2px gap
    fol = an.line([(d, 1300 + i * 200) for i, (d, _) in enumerate(pts)], "#338ced")
    assert [t["v"] for t in fol["ticks"]] == [0, 5000, 10000]
    assert an.line([(pts[0][0], 5)], "#000")["empty"]


def test_refresh_keeps_every_number(env) -> None:
    seed(env)
    conn = env[2]
    conn.execute(
        "UPDATE clips SET state = 'published', published_at = ?, submitted_at = ?, "
        "account = 'clipbot', post_url = 'https://www.tiktok.com/@_/video/7400000000000000001'",
        (db.iso(T0), db.iso(T0)),
    )
    stats.refresh_views(conn, T0 + timedelta(hours=1), fetch=lambda v: reading(4321), pause_s=0)
    p = conn.execute("SELECT * FROM tt_posts").fetchone()
    assert p["views"] == 4321 and p["likes"] == 432 and p["author"] == "main"
    assert p["account"] == "clipbot" and p["clip_id"] == "c1"
    assert conn.execute("SELECT followers FROM tt_account_stats").fetchone()[0] == 1000


def test_analytics_page(config_dir: Path) -> None:
    from clipbot.config import load_config
    from clipbot.models import DataPaths
    from tests.test_web import client

    c = client(config_dir)
    assert "Nothing to show yet" in c.get("/analytics").text
    cfg = load_config(config_dir, env_file=None)
    conn = db.connect(DataPaths(cfg.settings.data_dir).db)
    db.sync_sources(conn, cfg.sources)
    now = db.utcnow()
    two_accounts((cfg, DataPaths(cfg.settings.data_dir), conn))
    conn.execute("UPDATE tt_posts SET posted_at = ?", (db.iso(now - timedelta(days=2)),))
    shift = now - timedelta(days=1) - T0  # move every reading into this week
    for r in conn.execute("SELECT rowid, ts FROM tt_post_stats").fetchall():
        conn.execute("UPDATE tt_post_stats SET ts = ? WHERE rowid = ?",
                     (db.iso(db.parse_iso(r["ts"]) + shift), r["rowid"]))  # fmt: skip
    page = c.get("/analytics").text
    assert "Views gained" in page and "@main" in page and "@second" in page
    assert "Views per day" in page and "Show as a table" in page and "Accounts" in page
    one = c.get("/analytics?range=7&account=second").text
    assert "Followers" in one and 'aria-current="true">7 days' in one
    assert c.get("/analytics?range=nonsense").status_code == 200
    assert 'href="/analytics"' in page  # in the menu

"""The clipbot dashboard: a small web app over the same database the bot uses.

Heavy work never runs here. Pasting a link only registers the video; the running
bot downloads, transcribes, renders and posts it. Safe by default:
- it listens on 127.0.0.1 (this computer only) unless you choose otherwise, and
  refuses any other address without DASHBOARD_PASSWORD
- every form carries a per-process token and must come from the dashboard itself,
  so another website cannot press its buttons through your browser
"""

import io
import ipaddress
import json
import os
import secrets
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote, urlparse

from fastapi import Depends, FastAPI, Form, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, RedirectResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from clipbot import accounts as acc
from clipbot import db
from clipbot import stats as stats_mod
from clipbot import traction as traction_mod
from clipbot.config import (
    CAPTION_LANGUAGES,
    MAX_CLIPS,
    PRIVACY_LEVELS,
    AppConfig,
    ConfigError,
    Settings,
    load_config,
)
from clipbot.logging import get_logger
from clipbot.models import DataPaths
from clipbot.qa import SOFT_GATES
from clipbot.tools import ffmpeg_exe
from clipbot.web import status as st

log = get_logger(__name__)

HERE = Path(__file__).parent
USERNAME = "clipbot"
# Clips that were not posted but can still be (their video was made).
POST_ANYWAY_STATES = ("qa_rejected", "rejected", "skipped")


class UnsafeBind(RuntimeError):
    pass


def is_loopback(host: str) -> bool:
    if host in ("localhost", ""):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def check_bind(host: str, password: str | None) -> None:
    if not is_loopback(host) and not password:
        raise UnsafeBind(
            f"the dashboard would be open to your whole network on {host} without a "
            "password. Set DASHBOARD_PASSWORD in .env, or use web.host: 127.0.0.1"
        )


def create_app(
    config_dir: Path,
    env_file: Path | None = None,
    clock: Callable[[], datetime] = db.utcnow,
    pipeline_factory: Callable[..., Any] | None = None,
    clip_now: bool = True,
) -> FastAPI:
    """`pipeline_factory(conn, cfg, paths)` builds the Pipeline used to look up
    pasted links (tests pass a fake YouTube client through it). `clip_now`: start
    clipping a pasted video straight away in the background instead of waiting
    for the bot's next step."""
    # Keys typed into the setup wizard are saved here.
    env_path = env_file or (config_dir.parent / ".env")
    cfg0 = load_config(config_dir, env_file=env_path)
    pw = cfg0.secrets.dashboard_password
    password = pw.get_secret_value() if pw else None
    csrf = secrets.token_urlsafe(24)
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    templates.env.globals.update(
        csrf=csrf, tabs=st.CLIP_TABS, privacy_levels=PRIVACY_LEVELS, compact=stats_mod.compact
    )
    templates.env.filters["mmss"] = lambda s: f"{int(s // 60):02d}:{s % 60:04.1f}"
    templates.env.filters["dm"] = lambda d: f"{d.day} {d.strftime('%b')}"  # 28 Nov (any OS)
    templates.env.filters["pct"] = lambda x: "-" if x is None else (
        f"{x * 100:.1f}%" if abs(x) < 0.1 else f"{x * 100:.0f}%")  # fmt: skip

    app = FastAPI(title="clip mob", docs_url=None, redoc_url=None, openapi_url=None)
    app.mount("/static", StaticFiles(directory=str(HERE / "static")), name="static")

    @app.exception_handler(Exception)
    async def unexpected(request: Request, exc: Exception) -> HTMLResponse:
        """Log what broke and show a page that says what to do, instead of a bare
        "Internal Server Error"."""
        log.error(
            "dashboard_error",
            path=request.url.path,
            error=f"{type(exc).__name__}: {exc}",
            exc_info=exc,
        )
        newer = "newer than this code" in str(exc)
        if newer:
            hint = (
                "A newer clip mob has updated your data, but this window is an older "
                "clip mob. Close every clip mob window, then start the newest one."
            )
        else:
            hint = (
                "This page hit an error. Reload it in a few seconds; if it keeps "
                "happening, close clip mob and start it again."
            )
        if request.headers.get("x-csrf-token") or request.url.path.endswith(".json"):
            return JSONResponse({"ok": False, "error": "Something went wrong. Try again."}, 500)
        body = (
            "<!doctype html><meta charset=utf-8><meta name=viewport content='width=device-width'>"
            "<title>clip mob</title><body style='font:16px system-ui;max-width:34rem;"
            "margin:15vh auto;padding:0 16px;color:#222'><h1 style='font-size:1.4rem'>"
            f"Something went wrong</h1><p>{hint}</p><p style='color:#666;"
            "font-size:.9rem'>Details are saved in the log file in the <b>data/logs</b> folder: "
            f"{type(exc).__name__}.</p><p><a href='/'>Back to home</a></p></body>"
        )
        return HTMLResponse(body, 500)

    basic = HTTPBasic(auto_error=False)

    def config() -> AppConfig:
        """Re-read each request so settings edits show at once."""
        try:
            return load_config(config_dir, env_file=env_path)
        except ConfigError:
            return cfg0

    def auth(creds: Annotated[HTTPBasicCredentials | None, Depends(basic)]) -> None:
        if password is None:
            return
        ok = creds is not None and secrets.compare_digest(
            creds.password.encode(), password.encode()
        )
        if not ok:
            raise HTTPException(
                401, "password required", headers={"WWW-Authenticate": 'Basic realm="clip mob"'}
            )

    def same_origin(request: Request) -> None:
        origin = request.headers.get("origin") or request.headers.get("referer")
        if origin and urlparse(origin).netloc != request.headers.get("host"):
            raise HTTPException(403, "request did not come from the dashboard")

    async def check_csrf(request: Request) -> None:
        same_origin(request)
        sent = request.headers.get("x-csrf-token")
        if sent is None:
            form = await request.form()
            sent = str(form.get("csrf", ""))
        if not secrets.compare_digest(sent, csrf):
            raise HTTPException(403, "this page has expired; reload it and try again")

    @contextmanager
    def database(cfg: AppConfig) -> Iterator[Any]:
        paths = DataPaths(cfg.settings.data_dir)
        paths.ensure()
        conn = db.connect(paths.db)
        try:
            yield conn, paths
        finally:
            conn.close()

    def back(path: str, msg: str = "", error: bool = False) -> RedirectResponse:
        sep = "&" if "?" in path else "?"
        q = f"{sep}{'err' if error else 'msg'}={quote(msg)}" if msg else ""
        return RedirectResponse(f"{path}{q}", status_code=303)

    def page(request: Request, name: str, cfg: AppConfig, **ctx: Any) -> HTMLResponse:
        return templates.TemplateResponse(
            request,
            name,
            {
                "cfg": cfg,
                "s": cfg.settings,
                "now": clock(),
                "ago": st.ago,
                "msg": request.query_params.get("msg"),
                "err": request.query_params.get("err"),
                "soft_gates": frozenset() if cfg.settings.safety.strict_qa else SOFT_GATES,
                "languages": CAPTION_LANGUAGES,
                **ctx,
            },
        )

    deps = [Depends(auth)]
    post_deps = [Depends(auth), Depends(check_csrf)]

    # ------------------------------------------------------------------ pages

    @app.get("/", response_class=HTMLResponse, dependencies=deps)
    def home(request: Request) -> Any:
        cfg = config()
        if not is_configured(cfg):
            return RedirectResponse("/setup", status_code=303)
        now = clock()
        with database(cfg) as (conn, paths):
            bot = st.bot_state(conn, paths, now)
            nxt, why = st.next_post_time(conn, cfg.settings, now)
            counts = st.counts(conn, "clips")
            return page(
                request,
                "home.html",
                cfg,
                bot=bot,
                next_post=nxt,
                next_why=why,
                greeting=greeting(now.astimezone(cfg.settings.tz)),
                stats=stats_mod.home_stats(conn, now, cfg.settings.tz),
                traction=traction_mod.insights(
                    conn, cfg.settings.tz, {a.name: a.label for a in tiktok_accounts(cfg)}
                ),
                low_reach=traction_mod.low_reach_accounts(conn),
                account_labels={a.name: a.label for a in tiktok_accounts(cfg)},
                compact=stats_mod.compact,
                ready_count=counts.get("qa_passed", 0) + counts.get("scheduled", 0),
                review=st.clip_views(conn, ("awaiting_approval",), 6),
                recent=st.clip_views(conn, ("qa_passed", "scheduled", "published"), 6),
                working=len([j for j in st.progress(conn, now) if not j["outcome"]]),
            )

    @app.get("/views.json", dependencies=deps)
    def views_json() -> JSONResponse:
        """Views for the page to update itself every 30 seconds."""
        cfg = config()
        now = clock()
        with database(cfg) as (conn, _):
            s = stats_mod.home_stats(conn, now, cfg.settings.tz)
            clips = {
                r["id"]: stats_mod.compact(r["views"])
                for r in conn.execute(
                    "SELECT id, views FROM clips WHERE state = 'published' AND views IS NOT NULL"
                )
            }
        read = s["views_read_at"]
        return JSONResponse(
            {
                "net": s["views"],
                "net_text": stats_mod.compact(s["views"]),
                "per_post": stats_mod.compact(s["per_post"]) if s["per_post"] else None,
                "read_at": read.isoformat() if read else None,
                "clips": clips,
            },
            headers={"Cache-Control": "no-store"},
        )

    @app.get("/upload", response_class=HTMLResponse, dependencies=deps)
    def upload(request: Request) -> Any:
        cfg = config()
        if not is_configured(cfg):
            return RedirectResponse("/setup", status_code=303)
        now = clock()
        with database(cfg) as (conn, _):
            return page(
                request,
                "upload.html",
                cfg,
                events=st.recent_events(conn, 8),
                jobs=st.progress(conn, now),
                stages=st.STAGES,
                max_clips=MAX_CLIPS,
                tab="auto" if request.query_params.get("tab") == "auto" else "link",
                auto=autoclip_view(conn, cfg, now),
                rights=acc.RIGHTS_CHOICES,
                accounts=account_status(cfg),
            )

    def autoclip_view(conn: Any, cfg: AppConfig, now: datetime) -> dict[str, Any]:
        from clipbot import autoclip

        view = autoclip.status(conn, cfg, now)
        turns = turn_accounts(cfg)
        view["accounts"] = [label for _, label in turns] or [
            a.label for a in tiktok_accounts(cfg) if not a.problem
        ]
        view["ai"] = autoclip.ai_status(conn, now)
        # Each window's share of the day, over all accounts that take turns.
        from clipbot import posting

        n_acc = max(len(turns), 1) if cfg.settings.publish.accounts_mode == "spread" else 1
        totals: dict[tuple[int, int], int] = {}
        for i in range(n_acc):
            plan = posting.autoclip_plan(
                cfg.settings.model_copy(
                    update={"autoclip": cfg.settings.autoclip.model_copy(update={"enabled": True})}
                ),
                n_acc,
                i,
            )
            for k, v in (plan[1] if plan else {}).items():
                totals[k] = totals.get(k, 0) + v
        wins = sorted(cfg.settings.publish.windows, key=lambda w: (w.start.hour, w.start.minute))
        view["plan"] = [
            (f"{w.start.strftime('%H:%M')}-{w.end.strftime('%H:%M')}",
             totals.get((w.start.hour, w.start.minute), 0))
            for w in wins
        ]  # fmt: skip
        view["backups"] = sum(1 for b in backup_ai_status(cfg) if b["ready"])
        view["practice"] = cfg.settings.dry_run
        view["tiktok"] = bool(tiktok_label(cfg))
        view["mode"] = cfg.settings.publish.accounts_mode
        view["hold"] = cfg.settings.review_mode == "hold"
        nxt = st.posting_queue(conn, cfg.settings, now, accounts=turns)
        view["next_post"] = next((q for q in nxt if q["eta"]), None)
        view["per_account"] = (
            -(-cfg.settings.autoclip.clips_per_day // len(turns)) if turns else None
        )
        return view

    @app.get("/analytics", response_class=HTMLResponse, dependencies=deps)
    def analytics_page(request: Request, range: str = "30", account: str = "") -> Any:
        """Analytics from every TikTok account, and each account on its own."""
        from clipbot import analytics as an

        cfg = config()
        if not is_configured(cfg):
            return RedirectResponse("/setup", status_code=303)
        key = range if range in an.RANGES else "30"
        label, n_days = an.RANGES[key]
        now = clock()
        tz = cfg.settings.tz
        until = datetime.combine(
            now.astimezone(tz).date() + timedelta(days=1), datetime.min.time(), tz
        )
        since = until - timedelta(days=n_days)
        labels = {a.name: a.label for a in tiktok_accounts(cfg)}
        with database(cfg) as (conn, _):
            accs = an.accounts(conn, labels)
            chosen = next((a for a in accs if a.key == account), None)
            scope = chosen.key if chosen else None
            summary = an.summary(conn, scope, since, until, accs)
            shown = [chosen] if chosen else accs
            series = [
                (a.label, a.color, an.daily(an.increments(conn, a.key), since, until, tz))
                for a in shown
            ]
            rows = []
            if not chosen:
                for a in accs:
                    s_ = an.summary(conn, a.key, since, until, accs)
                    spark = an.line(
                        an.followers_series(conn, a.key, since, until, tz),
                        a.color,
                        120,
                        28,
                        spark=True,
                    )
                    rows.append({"acc": a, "s": s_, "spark": spark})
            followers = (
                an.line(an.followers_series(conn, chosen.key, since, until, tz), chosen.color)
                if chosen
                else None
            )
            return page(
                request,
                "analytics.html",
                cfg,
                ranges=an.RANGES,
                range_key=key,
                range_label=label,
                accs=accs,
                chosen=chosen,
                summary=summary,
                views_chart=an.columns(series),
                series=series,
                rows=rows,
                followers=followers,
                posts=an.post_table(conn, scope, since, until, accs),
                parts=an.breakdowns(conn, scope, since, until, tz),
                since=since,
                until=until,
                metrics=("likes", "comments", "shares", "saves"),
            )

    @app.get("/autoclip/panel", response_class=HTMLResponse, dependencies=deps)
    def autoclip_panel(request: Request) -> HTMLResponse:
        """The autoclipper's status, polled by the Upload page."""
        cfg = config()
        with database(cfg) as (conn, _):
            return page(request, "_autoclip.html", cfg, auto=autoclip_view(conn, cfg, clock()))

    @app.post("/autoclip/start", dependencies=post_deps)
    async def autoclip_start(request: Request) -> RedirectResponse:
        """Start (or change) the autoclipper: a channel, and clips a day."""
        from clipbot.scheduler import WAKE

        form = await request.form()
        to = "/upload?tab=auto"
        cfg = config()
        link = str(form.get("link", "")).strip()
        try:
            per_day = int(str(form.get("clips_per_day", "")).strip())
        except ValueError:
            return back(to, "Enter how many clips a day, for example 20.", error=True)
        if not 1 <= per_day <= 500:
            return back(to, "Choose between 1 and 500 clips a day.", error=True)
        source_id = cfg.settings.autoclip.source_id
        try:
            if link:
                ref = acc.resolve_channel(link, youtube_client(cfg))
                have = next(
                    (c for c in cfg.sources if c.youtube_channel_id == ref.channel_id), None
                )
                if have is not None and have.rights:
                    source_id = have.id
                    if not have.enabled:
                        acc.set_channel_enabled(config_dir / "sources.yaml", have.id, True)
                else:
                    if have is not None:
                        acc.remove_channel(config_dir / "sources.yaml", have.id)
                    source_id = acc.add_channel(
                        config_dir / "sources.yaml",
                        ref,
                        str(form.get("rights", "")),
                        str(form.get("permission_ref", "")),
                    )
            elif not source_id:
                return back(to, "Paste a link to your YouTube channel first.", error=True)
            changes: dict[tuple[str, ...], Any] = {
                ("autoclip", "enabled"): True,
                ("autoclip", "source_id"): source_id,
                ("autoclip", "clips_per_day"): per_day,
                ("review_mode",): "auto",  # it runs on its own: no approval step
            }
            if form.get("live") == "on":
                changes[("dry_run",)] = False
            update_settings(config_dir / "settings.yaml", changes)
        except (acc.SetupError, SettingsFormError) as e:
            return back(to, str(e), error=True)
        with database(config()) as (conn, _), db.tx(conn):
            conn.execute("DELETE FROM kv WHERE key = 'autoclip:checked_at'")
        WAKE.set()  # the bot takes its first step now
        return back(
            to, f"Autoclipper on: {per_day} clip{'' if per_day == 1 else 's'} a day. "
            "It starts with the channel's newest videos."
        )  # fmt: skip

    @app.post("/autoclip/stop", dependencies=post_deps)
    def autoclip_stop() -> RedirectResponse:
        try:
            update_settings(config_dir / "settings.yaml", {("autoclip", "enabled"): False})
        except SettingsFormError as e:
            return back("/upload?tab=auto", str(e), error=True)
        return back(
            "/upload?tab=auto",
            "Autoclipper off. Clips already made still post in your posting windows.",
        )

    @app.get("/progress", response_class=HTMLResponse, dependencies=deps)
    def progress_fragment(request: Request) -> HTMLResponse:
        """The "Clipping Now" panel's contents, polled by the overview page."""
        cfg = config()
        with database(cfg) as (conn, _):
            return page(
                request, "_progress.html", cfg, jobs=st.progress(conn, clock()), stages=st.STAGES
            )

    @app.get("/clips", response_class=HTMLResponse, dependencies=deps)
    def clips(request: Request, tab: str = "ready", video: str = "") -> HTMLResponse:
        cfg = config()
        if tab not in st.CLIP_TABS:
            tab = "ready"
        with database(cfg) as (conn, _):
            counts = st.counts(conn, "clips")
            tab_counts = {k: sum(counts.get(s, 0) for s in v[1]) for k, v in st.CLIP_TABS.items()}
            vrow = (
                conn.execute("SELECT id, title FROM videos WHERE id = ?", (video,)).fetchone()
                if video
                else None
            )
            deploy = {}
            if vrow:  # "Go to clips" from a finished video: all its clips
                states = tuple(sorted(db.CLIP_STATES))
                items = st.clip_views(conn, states, video_id=vrow["id"])
                deploy = {
                    "ready": sum(1 for c in items if c.state in ("qa_passed", "awaiting_approval")),
                    "deployed": sum(1 for c in items if c.state == "scheduled" and c.deployed),
                }
            else:
                items = st.clip_views(conn, st.CLIP_TABS[tab][1])
            queue, pause = None, None
            if tab == "ready" and not vrow:  # the Queue tab: order and times, not cards
                pause = db.get_pause(conn, clock())
                queue = st.posting_queue(
                    conn,
                    cfg.settings,
                    clock(),
                    pause.until if pause.paused else None,
                    accounts=turn_accounts(cfg),
                )
            return page(
                request,
                "clips.html",
                cfg,
                tab=tab,
                tab_counts=tab_counts,
                items=items,
                video=dict(vrow) if vrow else None,
                deploy=deploy,
                queue=queue,
                pause=pause,
            )

    @app.get("/videos", response_class=HTMLResponse, dependencies=deps)
    def videos(request: Request) -> HTMLResponse:
        cfg = config()
        with database(cfg) as (conn, _):
            return page(request, "videos.html", cfg, items=st.video_rows(conn))

    @app.get("/settings", response_class=HTMLResponse, dependencies=deps)
    def settings_page(request: Request) -> HTMLResponse:
        cfg = config()
        return page(
            request,
            "settings.html",
            cfg,
            accounts=account_status(cfg),
            channels=cfg.sources,
            rights=acc.RIGHTS_CHOICES,
        )

    @app.get("/health", response_class=HTMLResponse, dependencies=deps)
    def health(request: Request, online: bool = False) -> HTMLResponse:
        from clipbot import doctor

        cfg = config()
        results = doctor.run_checks(cfg, DataPaths(cfg.settings.data_dir), online=online)
        return page(request, "health.html", cfg, results=results, online=online)

    @app.get("/api/status", dependencies=deps)
    def api_status() -> JSONResponse:
        cfg = config()
        now = clock()
        with database(cfg) as (conn, paths):
            bot = st.bot_state(conn, paths, now)
            return JSONResponse(
                {
                    "running": bot["running"],
                    "paused": bot["paused"],
                    "pause_reason": bot["pause_reason"],
                    "dry_run": cfg.settings.dry_run,
                    "clips": st.counts(conn, "clips"),
                    "videos": st.counts(conn, "videos"),
                }
            )

    # ------------------------------------------------------------------ media

    def clip_file(clip_id: str, column: str) -> Path:
        cfg = config()
        with database(cfg) as (conn, paths):
            row = conn.execute(f"SELECT {column} FROM clips WHERE id = ?", (clip_id,)).fetchone()
        if row is None or not row[0]:
            raise HTTPException(404)
        p = Path(row[0]).resolve()
        if paths.renders.resolve() not in p.parents or not p.is_file():
            raise HTTPException(404)
        return p

    @app.get("/clips/{clip_id}/video", dependencies=deps)
    def clip_video(clip_id: str) -> FileResponse:
        return FileResponse(clip_file(clip_id, "render_path"), media_type="video/mp4")

    @app.get("/clips/{clip_id}/poster", dependencies=deps)
    def clip_poster(clip_id: str) -> FileResponse:
        """A still frame shown before playback, made once and cached."""
        import subprocess

        video = clip_file(clip_id, "render_path")
        poster = video.with_suffix(".poster.jpg")
        if not poster.is_file():
            subprocess.run(
                [
                    ffmpeg_exe(),
                    "-hide_banner",
                    "-loglevel",
                    "error",
                    "-y",
                    "-ss",
                    "1.0",
                    "-i",
                    str(video),
                    "-frames:v",
                    "1",
                    "-vf",
                    "scale=540:-2",
                    "-q:v",
                    "4",
                    str(poster),
                ],
                check=False,
                timeout=60,
            )
        if not poster.is_file():
            raise HTTPException(404)
        return FileResponse(
            poster, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"}
        )

    @app.get("/clips/{clip_id}/sheet", dependencies=deps)
    def clip_sheet(clip_id: str) -> FileResponse:
        return FileResponse(clip_file(clip_id, "contact_sheet_path"), media_type="image/jpeg")

    # ------------------------------------------------------------------ actions

    @app.post("/pause", dependencies=post_deps)
    def do_pause(
        request: Request,
        reason: Annotated[str, Form()] = "paused from the dashboard",
        hours: Annotated[str, Form()] = "",
    ) -> RedirectResponse:
        cfg = config()
        until = clock() + timedelta(hours=float(hours)) if hours.strip() else None
        with database(cfg) as (conn, _):
            db.set_pause(conn, reason.strip() or "paused from the dashboard", until)
            db.log_event(conn, "pause", f"paused: {reason}", data={"by": "dashboard"})
        return back(
            _return_to(request, "/"), "Paused. Nothing is processed or posted until you resume."
        )

    @app.post("/resume", dependencies=post_deps)
    def do_resume(request: Request) -> RedirectResponse:
        cfg = config()
        with database(cfg) as (conn, paths):
            db.clear_pause(conn)
            db.log_event(conn, "resume", "resumed", data={"by": "dashboard"})
            if paths.pause_file.exists():
                return back(
                    "/",
                    f"Resumed, but the PAUSE file ({paths.pause_file}) still "
                    "keeps the bot paused. Delete it to really resume.",
                    error=True,
                )
        return back(_return_to(request, "/"), "Resumed.")

    @app.post("/clip", dependencies=post_deps)
    def do_clip(
        url: Annotated[str, Form()], count: Annotated[int | None, Form()] = None
    ) -> RedirectResponse:
        from clipbot.pipeline import Pipeline
        from clipbot.sources.youtube_api import BadVideoURL, YouTubeError

        cfg = config()
        with database(cfg) as (conn, paths):
            db.sync_sources(conn, cfg.sources)
            make = pipeline_factory or Pipeline
            pipe = make(conn, cfg, paths)
            try:
                n = min(max(count, 1), MAX_CLIPS) if count else None
                reg = pipe.ingest_url(url.strip(), clip_count=n)
            except BadVideoURL:
                return back("/upload", "That is not a YouTube video link.", error=True)
            except (LookupError, YouTubeError) as e:
                return back("/upload", f"Could not look up the video: {e}", error=True)
        label = f"“{reg.title}” by {reg.channel}" if reg.title else reg.video_id
        if reg.state == "skipped":
            return back("/upload", f"Refused {label}: {reg.reason}", error=True)
        if clip_now:
            start_clipping(cfg, reg.video_id)  # also restarts anything that was stuck
        if reg.again == "more":
            return back(
                "/upload", f"Making more clips from {label}, different moments from last time."
            )
        if reg.again == "retry":
            return back("/upload", f"Trying {label} again now.")
        if reg.again == "busy":
            return back(
                "/upload", f"{label} is being clipped right now. Follow it under Clipping Now."
            )
        return back("/upload", f"Accepted {label}. Follow it under Clipping Now.")

    def start_clipping(cfg: AppConfig, video_id: str) -> None:
        """Run the pasted video from link to clips in a background thread, unless
        the bot is paused (then it waits for Resume like everything else)."""
        from clipbot import runner

        runner.start(cfg, video_id, factory=pipeline_factory)

    @app.post("/videos/{video_id}/deploy", dependencies=post_deps)
    def deploy_video(video_id: str) -> RedirectResponse:
        from clipbot.publish import deploy

        cfg = config()
        with database(cfg) as (conn, _):
            n = deploy(conn, video_id, clock())
        if not n:
            return back("/upload", "Nothing to deploy: these clips are already queued or posted.")
        p = cfg.settings.publish
        how = (
            "Practice mode is on, so they are saved as practice posts, not sent to TikTok."
            if cfg.settings.dry_run
            else f"They post one at a time, at least {p.min_gap_minutes} min apart"
            + (f", at most {p.posts_per_day} a day." if p.posts_per_day else ".")
        )
        return back("/upload", f"Deployed {n} clip{'' if n == 1 else 's'}. {how}")

    # ------------------------------------------------------------------ editor

    def clip_row(conn: Any, clip_id: str) -> Any:
        row = conn.execute("SELECT * FROM clips WHERE id = ?", (clip_id,)).fetchone()
        if row is None:
            raise HTTPException(404, "no such clip")
        return row

    def editor_pipeline(conn: Any, cfg: AppConfig, paths: DataPaths) -> Any:
        from clipbot.pipeline import Pipeline

        return (pipeline_factory or Pipeline)(conn, cfg, paths)

    @app.get("/clips/{clip_id}/edit", response_class=HTMLResponse, dependencies=deps)
    def edit_page(request: Request, clip_id: str) -> HTMLResponse:
        cfg = config()
        with database(cfg) as (conn, _):
            c = clip_row(conn, clip_id)
            v = conn.execute("SELECT title FROM videos WHERE id = ?", (c["video_id"],)).fetchone()
            return page(
                request,
                "editor.html",
                cfg,
                clip=dict(c),
                video_title=v["title"] if v else c["video_id"],
                locked=c["state"] in ("publishing", "published", "rendering"),
            )

    @app.get("/clips/{clip_id}/editor.json", dependencies=deps)
    def editor_data(clip_id: str) -> JSONResponse:
        """Everything the editor needs: the clip, a playable stretch of the source
        around it, its subtitle lines and caption."""
        from clipbot.transcribe import Transcript

        cfg = config()
        with database(cfg) as (conn, paths):
            c = clip_row(conn, clip_id)
            pipe = editor_pipeline(conn, cfg, paths)
            v = pipe._row(c["video_id"])
            tr = Transcript.from_json(Path(v["transcript_path"]).read_text(encoding="utf-8"))
            try:
                _, offset, dur = pipe.preview_source(c)
            except Exception as e:  # shown in the editor
                raise HTTPException(502, f"could not load the video for editing: {e}") from None
            cap = pipe.caption(c, v)
            edit = json.loads(c["edit_json"] or "{}")
            lim, capset = cfg.settings.clips, cfg.settings.captions
            return JSONResponse(
                {
                    "clip": {
                        "id": c["id"],
                        "start": c["start_ms"] / 1000,
                        "end": c["end_ms"] / 1000,
                        "hook": c["hook"],
                        "state": c["state"],
                    },
                    "edit": {
                        "hook_seconds": edit.get("hook_seconds", capset.hook_seconds),
                        "framing": edit.get("framing", "auto"),
                        "crop_x": edit.get("crop_x", 0.5),
                    },
                    "source": {"offset": offset, "duration": dur, "video_duration": tr.duration},
                    "limits": {"min": lim.min_seconds, "max": lim.max_seconds},
                    "lines": pipe.clip_lines(
                        {
                            "id": c["id"],
                            "video_id": c["video_id"],
                            "start_ms": max(0, round(offset * 1000)),
                            "end_ms": round((offset + dur) * 1000),
                        },
                        tr,
                    ),
                    "caption": {
                        "title": cap.hook if cap else "",
                        "text": cap.summary if cap else "",
                        "hashtags": list(cap.hashtags) if cap else [],
                    },
                    "language": CAPTION_LANGUAGES.get(cfg.settings.post.language, ""),
                }
            )

    @app.get("/clips/{clip_id}/preview.mp4", dependencies=deps)
    def editor_preview(clip_id: str) -> FileResponse:
        cfg = config()
        with database(cfg) as (conn, paths):
            c = clip_row(conn, clip_id)
            path, _, _ = editor_pipeline(conn, cfg, paths).preview_source(c)
        return FileResponse(path, media_type="video/mp4")

    @app.get("/clips/{clip_id}/filmstrip.jpg", dependencies=deps)
    def editor_filmstrip(clip_id: str) -> FileResponse:
        """A strip of 20 frames across the editor's stretch of video."""
        import subprocess

        cfg = config()
        with database(cfg) as (conn, paths):
            c = clip_row(conn, clip_id)
            path, _, dur = editor_pipeline(conn, cfg, paths).preview_source(c)
            out = paths.work_dir(c["video_id"]) / "render" / clip_id / "filmstrip.jpg"
        if not out.is_file() or out.stat().st_mtime < path.stat().st_mtime:
            n = 20
            subprocess.run(
                [
                    ffmpeg_exe(), "-hide_banner", "-loglevel", "error", "-y",
                    "-skip_frame", "nokey", "-i", str(path),
                    "-vf", f"fps={n / max(dur, 1):.5f},scale=-2:96,tile={n}x1",
                    "-frames:v", "1", "-q:v", "5", str(out),
                ],
                capture_output=True, timeout=120, check=False,
            )  # fmt: skip
        if not out.is_file():
            raise HTTPException(404)
        return FileResponse(out, media_type="image/jpeg")

    @app.post("/clips/{clip_id}/edit", dependencies=post_deps)
    async def save_edit(request: Request, clip_id: str) -> JSONResponse:
        from clipbot import runner
        from clipbot.pipeline import EditError

        cfg = config()
        data = await request.json()
        with database(cfg) as (conn, paths):
            pipe = editor_pipeline(conn, cfg, paths)
            try:
                pipe.apply_edit(clip_id, data)
            except EditError as e:
                return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
            vid = clip_row(conn, clip_id)["video_id"]
        if clip_now:
            runner.start(cfg, vid, factory=pipeline_factory)
        msg = quote(
            "Saved. The clip is being made again with your changes; "
            "it is checked again before it can post."
        )
        return JSONResponse({"ok": True, "redirect": f"/clips?video={vid}&msg={msg}"})

    def clip_action(clip_id: str, expect: set[str], to: str, reason: str) -> None:
        cfg = config()
        with database(cfg) as (conn, _), db.tx(conn):
            try:
                db.transition(
                    conn, "clips", clip_id, expect=expect, to=to, reason=reason, now=clock()
                )
            except db.StateConflict:
                raise HTTPException(
                    409, "this clip has already moved on; reload the page"
                ) from None
            db.log_event(conn, "review", reason, clip_id=clip_id, data={"by": "dashboard"})

    @app.post("/clips/{clip_id}/approve", dependencies=post_deps)
    def approve(clip_id: str, request: Request) -> RedirectResponse:
        clip_action(clip_id, {"awaiting_approval"}, "scheduled", "approved")
        return back(
            _return_to(request, "/clips?tab=review"), "Approved. It posts in the next open window."
        )

    @app.post("/clips/{clip_id}/reject", dependencies=post_deps)
    def reject(clip_id: str, request: Request) -> RedirectResponse:
        clip_action(
            clip_id, {"awaiting_approval", "qa_passed", "scheduled"}, "rejected", "removed by you"
        )
        return back(
            _return_to(request, "/clips"),
            "Moved to Not posted. Changed your mind? Post it from there with Post Anyway.",
        )

    @app.post("/clips/{clip_id}/tiktok-link", dependencies=post_deps)
    async def add_tiktok_link(clip_id: str, request: Request) -> RedirectResponse:
        """Paste the TikTok link of a posted clip, so its views are counted."""
        form = await request.form()
        to = _return_to(request, "/clips?tab=posted")
        cfg = config()
        with database(cfg) as (conn, _):
            try:
                views = stats_mod.add_link(conn, clip_id, str(form.get("url", "")), clock())
            except ValueError as e:
                return back(to, str(e), error=True)
        if views is None:
            return back(to, "Link saved. Its views are read within the next hour.")
        return back(to, f"Link saved: {views:,} views so far, counted in Home.")

    @app.post("/clips/{clip_id}/send-now", dependencies=post_deps)
    def send_clip_now(clip_id: str, request: Request) -> RedirectResponse:
        """Post this clip at the bot's next step, ahead of everything else."""
        from clipbot.publish import send_now
        from clipbot.scheduler import WAKE

        cfg = config()
        to = _return_to(request, "/clips")
        with database(cfg) as (conn, _):
            row = conn.execute(
                "SELECT render_path, post_text FROM clips WHERE id = ?", (clip_id,)
            ).fetchone()
            if row is None:
                raise HTTPException(404, "no such clip")
            if not row["render_path"] or not Path(row["render_path"]).is_file():
                return back(to, "This clip's video is missing. Open Edit and save it.", error=True)
            if not (row["post_text"] or "").strip():
                return back(to, "This clip has no caption yet. Open Edit, write one and save.",
                            error=True)  # fmt: skip
            if not send_now(conn, clip_id, clock()):
                return back(to, "This clip is already posting or posted.", error=True)
        WAKE.set()
        limit = cfg.settings.publish.posts_per_day
        how = (
            "It is saved as a practice post (practice mode is on)"
            if cfg.settings.dry_run
            else "It goes to TikTok within a few seconds"
        )
        return back(
            to,
            f"Sending now. {how}"
            + (f", unless your daily limit of {limit} is reached." if limit else "."),
        )

    @app.post("/videos/{video_id}/undeploy", dependencies=post_deps)
    def undeploy_video(video_id: str, request: Request) -> RedirectResponse:
        from clipbot.publish import undeploy

        cfg = config()
        with database(cfg) as (conn, _):
            n = undeploy(conn, clock(), video_id)
        return back(_return_to(request, "/upload"), _undeploy_msg(n))

    @app.post("/queue/undeploy", dependencies=post_deps)
    def undeploy_all(request: Request) -> RedirectResponse:
        from clipbot.publish import undeploy

        cfg = config()
        with database(cfg) as (conn, _):
            n = undeploy(conn, clock())
        return back(_return_to(request, "/clips?tab=ready"), _undeploy_msg(n))

    @app.post("/clips/{clip_id}/post-anyway", dependencies=post_deps)
    def post_anyway(clip_id: str, request: Request) -> RedirectResponse:
        """A clip that was not posted (removed by you, failed a check, approval
        expired) goes into the posting queue after all, like an approved clip."""
        cfg = config()
        with database(cfg) as (conn, _):
            row = conn.execute(
                "SELECT render_path, post_text FROM clips WHERE id = ?", (clip_id,)
            ).fetchone()
        if row is None:
            raise HTTPException(404, "no such clip")
        if not row["render_path"] or not Path(row["render_path"]).is_file():
            return back(
                _return_to(request, "/clips?tab=rejected"),
                "This clip's video file is gone. Open Edit and save it to make it again.",
                error=True,
            )
        if not (row["post_text"] or "").strip():
            return back(
                _return_to(request, "/clips?tab=rejected"),
                "This clip has no caption yet. Open Edit, write one and save.",
                error=True,
            )
        clip_action(clip_id, set(POST_ANYWAY_STATES), "scheduled", "posted anyway by you")
        when = (
            "as a practice post (practice mode is on)"
            if cfg.settings.dry_run
            else ("in the next open posting window")
        )
        return back(_return_to(request, "/clips?tab=rejected"), f"Queued. It posts {when}.")

    @app.post("/settings", dependencies=post_deps)
    async def save_settings(request: Request) -> RedirectResponse:
        form = await request.form()
        try:
            changed = save_settings_form(config_dir / "settings.yaml", dict(form))
        except SettingsFormError as e:
            return back("/settings", str(e), error=True)
        if not changed:
            return back("/settings", "Nothing changed.")
        return back("/settings", "Saved. The running bot picks this up within a minute.")

    # ------------------------------------------------------------------ setup

    all_steps = [
        ("ai", "AI"),
        ("youtube", "YouTube"),
        ("channels", "Channels"),
        ("tiktok", "TikTok"),
    ]

    def steps_for(cfg: AppConfig) -> list[tuple[str, str]]:
        """No AI step when this copy of clipbot came with a shared AI key."""
        if ai_source(cfg) == "shared":
            return [s for s in all_steps if s[0] != "ai"]
        return all_steps

    def youtube_client(cfg: AppConfig) -> Any:
        if pipeline_factory is not None:  # tests
            with database(cfg) as (conn, paths):
                return pipeline_factory(conn, cfg, paths).yt
        from clipbot.sources.youtube_api import YouTubeAPI

        key = cfg.secrets.youtube_api_key
        return YouTubeAPI(key.get_secret_value() if key else "")

    @app.get("/setup", response_class=HTMLResponse, dependencies=deps)
    def setup_start(request: Request) -> HTMLResponse:
        cfg = config()
        steps = steps_for(cfg)
        return page(
            request,
            "setup.html",
            cfg,
            step="welcome",
            steps=steps,
            first_step=steps[0][0],
            accounts=account_status(cfg),
        )

    @app.get("/setup/{step}", response_class=HTMLResponse, dependencies=deps)
    def setup_step(request: Request, step: str) -> HTMLResponse:
        if step not in {k for k, _ in all_steps} | {"done"}:
            raise HTTPException(404)
        cfg = config()
        steps = steps_for(cfg)
        order = [k for k, _ in steps]
        return page(
            request,
            "setup.html",
            cfg,
            step=step,
            steps=steps,
            in_steps=step in order,
            login=_login_view() if step == "tiktok" else None,
            adding=request.query_params.get("add") == "1",
            accounts=account_status(cfg),
            channels=cfg.sources,
            rights=acc.RIGHTS_CHOICES,
            returning=request.query_params.get("from") == "settings",
        )

    def next_url(request_form: Any, current: str) -> str:
        if request_form.get("from") == "settings":
            return "/settings"
        order = [k for k, _ in steps_for(config())] + ["done"]
        if current not in order:
            return f"/setup/{order[0]}"
        return f"/setup/{order[order.index(current) + 1]}"

    @app.post("/setup/name", dependencies=post_deps)
    async def setup_name(request: Request) -> RedirectResponse:
        """The welcome step: the name the home page greets the user by."""
        form = await request.form()
        name = " ".join(str(form.get("name", "")).split())[:40]
        if name:
            from ruamel.yaml import YAML

            path = config_dir / "settings.yaml"
            yaml = YAML()
            yaml.preserve_quotes = True
            doc = yaml.load(path.read_text(encoding="utf-8")) or {}
            if _set(doc, ["web", "name"], name):
                buf = io.StringIO()
                yaml.dump(doc, buf)
                path.write_text(buf.getvalue(), encoding="utf-8")
        return RedirectResponse(f"/setup/{form.get('next') or 'ai'}", status_code=303)

    @app.post("/setup/ai", dependencies=post_deps)
    async def setup_ai(request: Request) -> RedirectResponse:
        form = await request.form()
        try:
            msg = acc.check_openrouter(str(form.get("key", "")))
            acc.write_env(env_path, {"OPENROUTER_API_KEY": str(form["key"]).strip()})
        except acc.SetupError as e:
            return back("/setup/ai" + _from(form), str(e), error=True)
        return back(next_url(form, "ai"), f"AI key saved. {msg}")

    @app.post("/setup/ai-backup", dependencies=post_deps)
    async def setup_ai_backup(request: Request) -> RedirectResponse:
        """Save (or remove) a free backup AI service's key."""
        from clipbot.select.backups import SERVICES

        form = await request.form()
        service = str(form.get("service", ""))
        svc = SERVICES.get(service)
        if svc is None or svc.env is None:
            return back("/settings", "Unknown AI service.", error=True)
        if form.get("remove") == "1":
            acc.write_env(env_path, {svc.env: None})
            return back("/settings", f"{svc.name} removed.")
        try:
            msg = acc.check_backup_ai(service, str(form.get("key", "")))
            acc.write_env(env_path, {svc.env: str(form["key"]).strip()})
        except acc.SetupError as e:
            return back("/settings", str(e), error=True)
        return back(
            "/settings",
            f"{svc.name} saved. {msg} It takes over when the free OpenRouter requests run out.",
        )

    @app.post("/setup/youtube", dependencies=post_deps)
    async def setup_youtube(request: Request) -> RedirectResponse:
        form = await request.form()
        try:
            msg = acc.check_youtube(str(form.get("key", "")))
            acc.write_env(env_path, {"YOUTUBE_API_KEY": str(form["key"]).strip()})
        except acc.SetupError as e:
            return back("/setup/youtube" + _from(form), str(e), error=True)
        return back(next_url(form, "youtube"), f"YouTube key saved. {msg}")

    @app.post("/channels/add", dependencies=post_deps)
    async def channel_add(request: Request) -> RedirectResponse:
        form = await request.form()
        where = "/settings" if form.get("from") == "settings" else "/setup/channels"
        cfg = config()
        if cfg.secrets.youtube_api_key is None:
            return back("/setup/youtube", "Add your YouTube key first.", error=True)
        try:
            ref = acc.resolve_channel(str(form.get("link", "")), youtube_client(cfg))
            acc.add_channel(
                config_dir / "sources.yaml",
                ref,
                str(form.get("rights", "")),
                str(form.get("permission_ref", "")),
                str(form.get("about", "")),
            )
        except acc.SetupError as e:
            return back(where, str(e), error=True)
        return back(where, f"Added {ref.name}. New videos from it will be clipped.")

    @app.post("/channels/{source_id}/toggle", dependencies=post_deps)
    async def channel_toggle(source_id: str, request: Request) -> RedirectResponse:
        form = await request.form()
        try:
            acc.set_channel_enabled(
                config_dir / "sources.yaml", source_id, form.get("enabled") == "1"
            )
        except acc.SetupError as e:
            return back("/settings", str(e), error=True)
        return back("/settings", "Channel updated.")

    @app.post("/channels/{source_id}/remove", dependencies=post_deps)
    async def channel_remove(source_id: str, request: Request) -> RedirectResponse:
        form = await request.form()
        where = "/settings" if form.get("from") == "settings" else "/setup/channels"
        try:
            acc.remove_channel(config_dir / "sources.yaml", source_id)
        except acc.SetupError as e:
            return back(where, str(e), error=True)
        return back(where, "Channel removed.")

    @app.post("/setup/tiktok", dependencies=post_deps)
    async def setup_tiktok(request: Request) -> RedirectResponse:
        form = await request.form()
        key, profile = str(form.get("key", "")), str(form.get("profile", ""))
        try:
            msg = acc.check_uploadpost(key, profile)
            acc.write_env(
                env_path,
                {"UPLOAD_POST_API_KEY": key.strip(), "UPLOAD_POST_PROFILE": profile.strip()},
            )
            set_poster(config_dir, "uploadpost")
        except acc.SetupError as e:
            return back("/setup/tiktok" + _from(form), str(e), error=True)
        return back(next_url(form, "tiktok"), f"TikTok connected. {msg}")

    @app.post("/setup/tiktok/login", dependencies=post_deps)
    async def tiktok_login(request: Request) -> RedirectResponse:
        """Log in to TikTok: the first account, one more account (`add`), or an
        existing account again (`account`)."""
        from clipbot.post import autotok_poster as at

        form = await request.form()
        home = at.autotok_home(DataPaths(config().settings.data_dir).root)
        existing = {a.name for a in at.accounts(home)}
        again = str(form.get("account", ""))
        adding = form.get("add") == "1"
        if again and again not in existing:
            return back("/settings", "That TikTok account is no longer connected.", error=True)
        if form.get("consent") != "on" and not (again and at.consented(home)):
            return back(
                "/setup/tiktok" + _from(form) + ("&add=1" if adding and _from(form) else
                                                 "?add=1" if adding else ""),
                "Tick the box to confirm you understand the risk first.",
                error=True,
            )  # fmt: skip
        name = again or (at.new_account_name(home) if adding else at.ACCOUNT)
        at.record_consent(home)
        set_poster(config_dir, "autotok")
        if not at.start_login(home, account=name, label=str(form.get("label", ""))[:60]):
            return back(
                "/setup/tiktok?waiting=1" + ("&from=settings" if form.get("from") else ""),
                "A TikTok login is already open. Finish that one first.",
                error=True,
            )
        return RedirectResponse(
            "/setup/tiktok?waiting=1"
            + ("&from=settings" if form.get("from") == "settings" else ""),
            status_code=303,
        )

    @app.post("/setup/tiktok/mode", dependencies=post_deps)
    async def tiktok_mode(request: Request) -> RedirectResponse:
        """How clips use several TikTok accounts: spread (each clip to one account,
        taking turns) or mirror (every clip to every account)."""
        form = await request.form()
        mode = "mirror" if form.get("mode") == "mirror" else "spread"
        set_publish_option(config_dir, "accounts_mode", mode)
        return back(
            "/settings",
            "Each clip now goes to one account; the accounts take turns."
            if mode == "spread"
            else "Every clip now goes to every account.",
        )

    @app.post("/setup/tiktok/disconnect", dependencies=post_deps)
    async def tiktok_disconnect(request: Request) -> RedirectResponse:
        from clipbot.post import autotok_poster as at

        form = await request.form()
        home = at.autotok_home(DataPaths(config().settings.data_dir).root)
        name = str(form.get("account", "")) or None
        if name and not at.valid_account_name(name):
            raise HTTPException(400, "bad account")
        at.disconnect(home, name)
        left = len(at.accounts(home))
        if left:
            return back(
                "/settings",
                f"Account removed. Clips keep posting to the other "
                f"{'account' if left == 1 else f'{left} accounts'}.",
            )
        return back("/settings", "TikTok disconnected. Clips are made but not posted.")

    @app.post("/setup/notify", dependencies=post_deps)
    async def setup_notify(request: Request) -> RedirectResponse:
        form = await request.form()
        url = str(form.get("url", "")).strip()
        if url and not url.startswith("https://"):
            return back("/settings", "The alert address must start with https://", error=True)
        acc.write_env(env_path, {"NOTIFY_URL": url or None})
        return back("/settings", "Phone alerts saved." if url else "Phone alerts turned off.")

    @app.post("/share", dependencies=post_deps)
    async def make_share_copy(request: Request) -> RedirectResponse:
        from clipbot.assets import PACKAGE_ROOT
        from clipbot.share import app_version, build_zip, downloads_dir

        form = await request.form()
        cfg = config()
        key = cfg.secrets.openrouter_api_key
        include_key = form.get("include_ai_key") == "on"
        if include_key and (key is None or not key.get_secret_value()):
            return back("/settings", "Connect the AI first, then make the copy.", error=True)
        out = downloads_dir() / f"clipbot-{app_version(PACKAGE_ROOT)}-share.zip"
        try:
            build_zip(PACKAGE_ROOT, out, key.get_secret_value() if include_key and key else None)
        except (OSError, ValueError) as e:
            return back("/settings", f"Could not make the copy: {e}", error=True)
        return back(
            "/settings",
            f"Saved {out.name} in {out.parent}. Send that file; "
            "it contains no other keys, channels or clips.",
        )

    return app


def tiktok_label(cfg: AppConfig) -> str:
    """How clipbot posts to TikTok right now, or '' when it cannot post yet."""
    from clipbot.post.autotok_poster import autotok_home, connected, consented

    if cfg.settings.publish.poster == "autotok":
        from clipbot.post.autotok_poster import accounts

        home = autotok_home(DataPaths(cfg.settings.data_dir).root)
        if not (consented(home) and connected(home)):
            return ""
        n = len(accounts(home))
        return "your TikTok login" if n == 1 else f"{n} TikTok accounts"
    key = cfg.secrets.upload_post_api_key
    if cfg.settings.publish.poster == "uploadpost" and key and key.get_secret_value():
        return f"Upload-Post profile {cfg.secrets.upload_post_profile}"
    return ""


def tiktok_accounts(cfg: AppConfig) -> list[Any]:
    """The TikTok accounts clips post to (posting with your own login)."""
    from clipbot.post.autotok_poster import accounts, autotok_home

    if cfg.settings.publish.poster != "autotok":
        return []
    return accounts(autotok_home(DataPaths(cfg.settings.data_dir).root))


def turn_accounts(cfg: AppConfig) -> list[tuple[str, str]]:
    """(name, label) of the TikTok accounts that take turns posting ("spread"
    with two or more connected), else empty: every post shares one pace."""
    if cfg.settings.dry_run or cfg.settings.publish.accounts_mode != "spread":
        return []
    found = [(a.name, a.label) for a in tiktok_accounts(cfg) if not a.problem]
    return found if len(found) > 1 else []


def backup_ai_status(cfg: AppConfig) -> list[dict[str, Any]]:
    """The free backup AI services: whether each is set up (Ollama: running here)."""
    from clipbot.select.backups import ORDER, SERVICES

    out = []
    for key in ORDER:
        svc = SERVICES[key]
        if svc.env is None:
            from clipbot.select.backups import ollama_running

            ready = cfg.settings.llm.use_ollama and ollama_running()
        else:
            v = getattr(cfg.secrets, f"{key}_api_key", None)
            ready = bool(v and v.get_secret_value())
        out.append({"key": key, "name": svc.name, "ready": ready, "signup": svc.signup,
                    "needs_key": svc.env is not None})  # fmt: skip
    return out


def set_poster(config_dir: Path, poster: str) -> None:
    """Switch how clipbot posts, keeping settings.yaml comments."""
    set_publish_option(config_dir, "poster", poster)


def set_publish_option(config_dir: Path, key: str, value: str) -> None:
    """Set one `publish:` setting, keeping settings.yaml comments."""
    from ruamel.yaml import YAML

    y = YAML()
    y.preserve_quotes = True
    path = config_dir / "settings.yaml"
    doc = y.load(path.read_text(encoding="utf-8")) or {}
    doc.setdefault("publish", {})[key] = value
    buf = io.StringIO()
    y.dump(doc, buf)
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(buf.getvalue(), encoding="utf-8")
    os.replace(tmp, path)


def ai_source(cfg: AppConfig) -> str:
    """'own', 'shared' (came with this copy of clipbot) or '' (none)."""
    from clipbot.assets import PACKAGE_ROOT

    key = cfg.secrets.openrouter_api_key
    value = key.get_secret_value() if key else ""
    if not value:
        return ""
    shared = acc.read_env(PACKAGE_ROOT / "shared.env").get("OPENROUTER_API_KEY")
    return "shared" if shared and shared == value else "own"


def _login_view() -> dict[str, str]:
    from clipbot.post.autotok_poster import login_state

    st_ = login_state()
    return {"state": st_.state, "message": st_.message, "account": st_.account}


def _from(form: Any) -> str:
    return "?from=settings" if form.get("from") == "settings" else ""


def is_configured(cfg: AppConfig) -> bool:
    """The two keys clipbot cannot work without."""
    s = cfg.secrets
    return bool(
        s.openrouter_api_key
        and s.openrouter_api_key.get_secret_value()
        and s.youtube_api_key
        and s.youtube_api_key.get_secret_value()
    )


def account_status(cfg: AppConfig) -> dict[str, Any]:
    s = cfg.secrets

    def val(v: Any) -> str | None:
        if v is None:
            return None
        return v.get_secret_value() if hasattr(v, "get_secret_value") else str(v)

    return {
        "ai": acc.mask(val(s.openrouter_api_key)),
        "backup_ai": backup_ai_status(cfg),
        "ai_source": ai_source(cfg),
        "youtube": acc.mask(val(s.youtube_api_key)),
        "tiktok": tiktok_label(cfg),
        "tiktok_method": cfg.settings.publish.poster,
        "tiktok_accounts": tiktok_accounts(cfg),
        "accounts_mode": cfg.settings.publish.accounts_mode,
        "notify": bool(val(s.notify_url)),
        "channels": sum(1 for c in cfg.sources if c.enabled),
        "ready": is_configured(cfg),
    }


def _undeploy_msg(n: int) -> str:
    if not n:
        return "Nothing was deployed."
    return (
        f"Deploy turned off for {n} clip{'' if n == 1 else 's'}. "
        "They wait for the posting windows again."
    )


def greeting(local: datetime) -> str:
    h = local.hour
    return "Good morning" if 5 <= h < 12 else "Good afternoon" if 12 <= h < 18 else "Good evening"


def _return_to(request: Request, default: str) -> str:
    ref = request.headers.get("referer") or ""
    u = urlparse(ref)
    if u.path.startswith("/") and u.netloc == request.headers.get("host"):
        return u.path + (
            f"?{u.query}" if u.query and "msg=" not in u.query and "err=" not in u.query else ""
        )
    return default


# --------------------------------------------------------------------------- settings


class SettingsFormError(ValueError):
    pass


def _set(doc: Any, path: list[str], value: Any) -> bool:
    node = doc
    for k in path[:-1]:
        if k not in node or node[k] is None:
            node[k] = {}
        node = node[k]
    if node.get(path[-1]) == value:
        return False
    node[path[-1]] = value
    return True


def update_settings(path: Path, changes: dict[tuple[str, ...], Any]) -> None:
    """Set a few values in settings.yaml, keeping its comments. Validates before
    writing; an invalid change raises SettingsFormError and changes nothing."""
    import yaml as pyyaml
    from ruamel.yaml import YAML

    y = YAML()
    y.preserve_quotes = True
    doc = y.load(path.read_text(encoding="utf-8")) or {}
    for keys, value in changes.items():
        _set(doc, list(keys), value)
    buf = io.StringIO()
    y.dump(doc, buf)
    text = buf.getvalue()
    try:
        Settings.model_validate(pyyaml.safe_load(text))
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        raise SettingsFormError(f"{where}: {first['msg'].removeprefix('Value error, ')}") from None
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def save_settings_form(path: Path, form: dict[str, Any]) -> bool:
    """Apply the dashboard's settings form to settings.yaml, keeping its comments.
    Validates the result before writing; an invalid form changes nothing."""
    from ruamel.yaml import YAML
    from ruamel.yaml.comments import CommentedSeq

    yaml = YAML()
    yaml.preserve_quotes = True
    doc = yaml.load(path.read_text(encoding="utf-8")) or {}

    def num(name: str, kind: type = int) -> Any:
        raw = str(form.get(name, "")).strip()
        try:
            return kind(raw)
        except ValueError:
            raise SettingsFormError(f"{name.replace('_', ' ')} must be a number") from None

    def flow(items: list[Any]) -> CommentedSeq:
        seq = CommentedSeq(items)
        seq.fa.set_flow_style()
        return seq

    windows = [
        w.strip() for w in str(form.get("windows", "")).replace(";", ",").split(",") if w.strip()
    ]
    tags = [
        t.strip().lstrip("#")
        for t in str(form.get("extra_hashtags", "")).replace(",", " ").split()
        if t.strip()
    ]
    changes = {
        ("dry_run",): form.get("dry_run") == "on",
        ("review_mode",): "hold" if form.get("review_mode") == "hold" else "auto",
        ("publish", "posts_per_day"): (
            num("posts_per_day") if str(form.get("posts_per_day", "")).strip() else None
        ),
        ("publish", "min_gap_minutes"): num("min_gap_minutes"),
        ("publish", "privacy"): str(form.get("privacy", "account_default")),
        ("publish", "windows"): flow(windows),
        ("post", "extra_hashtags"): flow(tags),
        ("post", "language"): str(form.get("language") or "pl"),
        ("safety", "strict_qa"): form.get("strict_qa") == "on",
        ("clips", "per_video"): num("per_video"),
        ("clips", "min_score"): num("min_score"),
        ("clips", "min_seconds"): num("min_seconds", float),
        ("clips", "max_seconds"): num("max_seconds", float),
        ("captions", "hook_seconds"): num("hook_seconds", float),
    }
    if "end_card_channel" in form:  # the settings page sends both together
        changes[("end_card", "enabled")] = form.get("end_card") == "on"
        changes[("end_card", "channel")] = str(form["end_card_channel"]).strip().lstrip("@")
    if form.get("name") is not None and str(form.get("name")).strip():
        changes[("web", "name")] = " ".join(str(form["name"]).split())[:40]
    changed = False
    for keys, value in changes.items():
        changed |= _set(doc, list(keys), value)
    if not changed:
        return False

    buf = io.StringIO()
    yaml.dump(doc, buf)
    text = buf.getvalue()
    import yaml as pyyaml

    try:
        Settings.model_validate(pyyaml.safe_load(text))
    except ValidationError as e:
        first = e.errors()[0]
        where = ".".join(str(p) for p in first["loc"])
        raise SettingsFormError(f"{where}: {first['msg'].removeprefix('Value error, ')}") from None
    tmp = path.with_suffix(".yaml.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)
    return True


# --------------------------------------------------------------------------- serving


def lan_addresses() -> list[str]:
    import socket

    out = []
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(("192.0.2.1", 80))  # no packet is sent; picks the outgoing interface
        out.append(s.getsockname()[0])
        s.close()
    except OSError:
        pass
    return out


def urls_for(host: str, port: int) -> list[str]:
    if is_loopback(host):
        return [f"http://127.0.0.1:{port}"]
    if host in ("0.0.0.0", "::"):  # noqa: S104
        return [f"http://127.0.0.1:{port}"] + [f"http://{a}:{port}" for a in lan_addresses()]
    return [f"http://{host}:{port}"]


def serve_in_thread(app: FastAPI, host: str, port: int) -> Any:
    """Run the dashboard next to the bot loop (which keeps the main thread)."""

    import uvicorn

    class _Server(uvicorn.Server):
        def install_signal_handlers(self) -> None:  # the bot loop owns the signals
            pass

    server = _Server(
        uvicorn.Config(app, host=host, port=port, log_level="warning", access_log=False)
    )
    t = threading.Thread(target=server.run, name="dashboard", daemon=True)
    t.start()
    return server

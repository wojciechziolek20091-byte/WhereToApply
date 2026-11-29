"""Free backup AI services, used when OpenRouter's free requests run out."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import pytest

from clipbot.select.backups import SERVICES, BackupService, ChainRouter
from clipbot.select.llm import Attempt, DailyLimitReached, LLMResult, NoFreeModelAvailable

ANSWER = {"clips": [{"start": 1, "end": 30}]}


def service(handler, key="groq") -> BackupService:
    http = httpx.Client(base_url=SERVICES[key].base_url, transport=httpx.MockTransport(handler))
    return BackupService(SERVICES[key], "k", http=http, wall=lambda: 1_000_000.0)


def models(*ids):
    return httpx.Response(200, json={"data": [{"id": i} for i in ids]})


def ok(content):
    body = {"choices": [{"message": {"content": json.dumps(content)}}],
            "usage": {"prompt_tokens": 5, "completion_tokens": 3}}  # fmt: skip
    return httpx.Response(200, json=body)


def ask(svc):
    return svc.complete_json(purpose="select", messages=[{"role": "user", "content": "x"}],
                             validate=lambda v: v["clips"])  # fmt: skip


def test_best_free_model_first_with_json_mode() -> None:
    sent = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/models"):
            return models("whisper-large-v3", "llama-3.1-8b-instant", "llama-3.3-70b-versatile")
        sent.append(json.loads(req.content))
        assert req.headers["authorization"] == "Bearer k"
        return ok(ANSWER)

    res = ask(service(handler))
    assert res.value == ANSWER["clips"] and res.model == "groq:llama-3.3-70b-versatile"
    assert sent[0]["response_format"] == {"type": "json_object"} and res.cost_usd == 0


def test_daily_limit_puts_the_service_aside_until_tomorrow() -> None:
    calls = []

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/models"):
            return models("llama-3.3-70b-versatile", "llama-3.1-8b-instant")
        calls.append(1)
        return httpx.Response(429, text="Rate limit reached on tokens per day (TPD): Limit 100000")

    svc = service(handler)
    with pytest.raises(DailyLimitReached) as e:
        ask(svc)
    assert e.value.reset_at == 1_036_800  # next midnight UTC
    assert not svc.available() and len(calls) == 1
    with pytest.raises(DailyLimitReached):
        ask(svc)
    assert len(calls) == 1  # not asked again today


def test_per_minute_limits_and_bad_answers_move_on() -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path.endswith("/models"):
            return models("gemini-2.5-flash-lite", "gemini-2.5-flash")
        model = json.loads(req.content)["model"]
        if model == "gemini-2.5-flash-lite":
            return httpx.Response(429, headers={"retry-after": "30"}, text="per minute")
        return ok({"nope": 1})

    svc = service(handler, "gemini")
    with pytest.raises(NoFreeModelAvailable) as e:
        ask(svc)
    assert [a.outcome for a in e.value.attempts] == ["rate_limited", "invalid_output"]
    assert svc.available()  # only a minute's limit: still usable today


class Primary:
    def __init__(self, error: Exception | None = None) -> None:
        self.error = error
        self.calls = 0

    def complete_json(self, **kw):
        self.calls += 1
        if self.error:
            raise self.error
        return LLMResult({"from": "openrouter"}, "m", "", 1, 1, 0.0)


class Backup:
    def __init__(self, key: str, out: bool = False) -> None:
        self.svc = SERVICES[key]
        self.name = self.svc.name
        self.out = out
        self.out_until = 2_000_000.0 if out else None
        self.calls = 0

    def available(self) -> bool:
        return not self.out

    def complete_json(self, **kw):
        self.calls += 1
        if self.out:
            raise DailyLimitReached("x", [], self.out_until)
        return LLMResult({"from": self.svc.key}, self.svc.key, "", 1, 1, 0.0)


def test_chain_moves_on_when_openrouter_is_used_up() -> None:
    states = []
    primary = Primary(DailyLimitReached("select", [Attempt("m", "daily_limit", 0)], 1_500_000))
    groq, gemini = Backup("groq", out=True), Backup("gemini")
    chain = ChainRouter(primary, [groq, gemini], on_state=states.append, wall=lambda: 1_000_000.0)
    res = chain.complete_json(purpose="select", messages=[], validate=lambda v: v)
    assert res.value == {"from": "gemini"} and groq.calls == 0  # used up: not even asked
    chain.complete_json(purpose="select", messages=[], validate=lambda v: v)
    assert primary.calls == 1  # OpenRouter not asked again before its reset
    assert states[-1]["openrouter"]["out_until"] == 1_500_000


def test_everything_used_up_says_when_it_comes_back() -> None:
    primary = Primary(DailyLimitReached("select", [], 1_500_000))
    chain = ChainRouter(primary, [Backup("groq", out=True)], wall=lambda: 1_000_000.0)
    with pytest.raises(DailyLimitReached) as e:
        chain.complete_json(purpose="select", messages=[], validate=lambda v: v)
    assert e.value.reset_at == 1_500_000


def test_no_backups_behaves_as_before() -> None:
    res = ChainRouter(Primary()).complete_json(purpose="x", messages=[], validate=lambda v: v)
    assert res.value == {"from": "openrouter"}
    with pytest.raises(NoFreeModelAvailable):
        ChainRouter(Primary(NoFreeModelAvailable("x", []))).complete_json(
            purpose="x", messages=[], validate=lambda v: v)  # fmt: skip


def test_key_check_and_settings(config_dir: Path, monkeypatch) -> None:
    from clipbot import accounts as acc
    from clipbot.config import load_config
    from tests.test_web import client, token

    good = httpx.Client(base_url="https://x", transport=httpx.MockTransport(lambda r: models("m")))
    bad = httpx.Client(base_url="https://x",
                       transport=httpx.MockTransport(lambda r: httpx.Response(401)))  # fmt: skip
    assert acc.check_backup_ai("groq", "gsk_abc", http=good) == "Key works."
    with pytest.raises(acc.SetupError, match="did not accept"):
        acc.check_backup_ai("groq", "gsk_abc", http=bad)

    monkeypatch.setattr("clipbot.select.backups.ollama_running", lambda http=None: False)
    c = client(config_dir)
    page = c.get("/settings").text
    assert "Backup AI" in page and "console.groq.com/keys" in page
    monkeypatch.setattr(acc, "check_backup_ai", lambda s, k, http=None: "Key works.")
    form = {"csrf": token(c, "/settings"), "service": "groq", "key": "gsk_test123456"}
    r = c.post("/setup/ai-backup", data=form, follow_redirects=True)
    assert "Groq saved" in r.text
    cfg = load_config(config_dir, env_file=config_dir.parent / ".env")
    assert cfg.secrets.groq_api_key.get_secret_value() == "gsk_test123456"

    from clipbot.select.llm import router_from_config

    router = router_from_config(cfg.model_copy(update={"secrets": cfg.secrets.model_copy(
        update={"openrouter_api_key": cfg.secrets.groq_api_key})}))  # fmt: skip
    assert [b.svc.key for b in router.backups] == ["groq"]


def test_daily_and_per_minute_wording() -> None:
    from clipbot.select.backups import is_daily_limit

    assert is_daily_limit("Rate limit reached for model on requests per day (RPD)")
    assert is_daily_limit("Quota exceeded for metric: ..._free_tier_requests, limit: 20, PerDay")
    assert not is_daily_limit("Quota exceeded for metric: ..._requests, limit: 5, PerMinute")
    assert not is_daily_limit("Rate limit reached on tokens per minute (TPM)")
    assert is_daily_limit("You exceeded your current quota")

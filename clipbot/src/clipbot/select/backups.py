"""Free backup AI services, used when OpenRouter's free requests for the day run
out (50 a day without credits), so clipping does not stop.

Each one is free to use with its own free key (Groq, Google AI Studio, Cerebras)
or runs on this computer with no key at all (Ollama). They all speak the same
"OpenAI-style" chat API, so one class serves them. Their free allowances change
often, so none is hard-coded: a "daily limit" answer puts the service aside
until the next day, a "per minute" answer just moves on to the next model.

`ChainRouter` puts OpenRouter first and these after it, in a fixed order.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

import httpx

from clipbot.logging import get_logger
from clipbot.select.llm import (
    Attempt,
    DailyLimitReached,
    InvalidOutput,
    LLMAuthError,
    LLMResult,
    NoFreeModelAvailable,
    extract_json,
)

log = get_logger(__name__)

DAY = 24 * 3600


@dataclass(frozen=True)
class Service:
    key: str  # "groq", ...
    name: str  # shown to the user
    base_url: str
    env: str | None  # the .env name of its key; None: no key needed
    prefer: tuple[str, ...]  # model id fragments, best first
    signup: str = ""  # where to get a free key
    timeout_s: float = 120


SERVICES: dict[str, Service] = {
    "groq": Service(
        "groq", "Groq", "https://api.groq.com/openai/v1", "GROQ_API_KEY",
        ("llama-3.3-70b", "gpt-oss-120b", "qwen3-32b", "llama-4", "gpt-oss-20b", "llama-3.1-8b"),
        "console.groq.com/keys",
    ),
    "gemini": Service(
        "gemini", "Google Gemini", "https://generativelanguage.googleapis.com/v1beta/openai",
        "GEMINI_API_KEY", ("flash-lite", "flash"), "aistudio.google.com/apikey",
    ),
    "cerebras": Service(
        "cerebras", "Cerebras", "https://api.cerebras.ai/v1", "CEREBRAS_API_KEY",
        ("gpt-oss-120b", "llama-3.3-70b", "qwen-3", "llama"), "cloud.cerebras.ai",
    ),
    "ollama": Service(
        "ollama", "Ollama (on this computer)", "http://127.0.0.1:11434/v1", None,
        ("qwen", "llama", "gemma", "mistral"), "ollama.com/download", timeout_s=900,
    ),
}  # fmt: skip
ORDER = ("groq", "gemini", "cerebras", "ollama")

_DAILY = ("per day", "per-day", "perday", "daily", "rpd", "tpd", "tokens per day",
          "requests per day", "quota")  # fmt: skip
_MINUTE = ("per minute", "perminute", "per-minute", "rpm", "tpm")


def is_daily_limit(text: str) -> bool:
    """A 429's wording: per-minute limits pass in a minute; daily ones (and
    Google's plain "quota exceeded") last until the next day."""
    text = text.lower()
    if any(w in text for w in ("per day", "perday", "per-day", "rpd", "tpd", "daily")):
        return True
    if any(w in text for w in _MINUTE):
        return False
    return "quota" in text


def _next_utc_midnight(now: float) -> float:
    return (now // DAY + 1) * DAY


class BackupService:
    """One free OpenAI-style service. `complete_json` has the same contract as
    FreeModelRouter's."""

    def __init__(self, svc: Service, api_key: str | None, http: httpx.Client | None = None,
                 wall: Callable[[], float] = time.time, max_models: int = 2) -> None:  # fmt: skip
        self.svc = svc
        self.name = svc.name
        self._key = api_key
        self._http = http or httpx.Client(base_url=svc.base_url, timeout=svc.timeout_s)
        self._wall = wall
        self.max_models = max_models
        self.out_until: float | None = None  # daily allowance used up until then
        self._models: list[str] | None = None
        self._models_at = 0.0
        self._cool: dict[str, float] = {}

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._key}"} if self._key else {}

    def available(self) -> bool:
        return self.out_until is None or self._wall() >= self.out_until

    def models(self) -> list[str]:
        """The service's models we would use, best first (listed once an hour)."""
        now = self._wall()
        if self._models is not None and now - self._models_at < 3600:
            return self._models
        try:
            r = self._http.get("/models", headers=self.headers, timeout=10)
        except httpx.HTTPError:
            self._models, self._models_at = [], now - 3000  # look again in 10 minutes
            return []
        if r.status_code in (401, 403):
            raise LLMAuthError(f"{self.name} refused the key ({r.status_code})")
        if r.status_code >= 400:
            self._models, self._models_at = [], now - 3000
            return []
        ids = [str(m.get("id", "")).removeprefix("models/")  # Google lists "models/gemini-…"
               for m in (r.json().get("data") or []) if m.get("id")]  # fmt: skip
        skip = ("embed", "whisper", "tts", "guard", "image", "vision-only", "aqa")
        ids = [i for i in ids if not any(x in i for x in skip)]
        ranked = []
        for frag in self.svc.prefer:
            ranked += [i for i in sorted(ids) if frag in i and i not in ranked]
        if self.svc.key == "ollama":  # whatever is installed, preferred families first
            ranked += [i for i in ids if i not in ranked]
        self._models, self._models_at = ranked, now
        return ranked

    def complete_json[T](
        self,
        *,
        purpose: str,
        messages: list[dict[str, str]],
        validate: Callable[[Any], T],
        schema: dict[str, Any] | None = None,
        schema_name: str = "result",
        max_tokens: int = 4096,
        min_context: int | None = None,
    ) -> LLMResult[T]:
        attempts: list[Attempt] = []
        if not self.available():
            raise DailyLimitReached(purpose, attempts, self.out_until)
        now = self._wall()
        queue = [m for m in self.models() if self._cool.get(m, 0) <= now][: self.max_models]
        for model in queue:
            t0 = self._wall()
            outcome, result = self._try(model, messages, validate, max_tokens)
            attempts.append(
                Attempt(f"{self.svc.key}:{model}", outcome, round(self._wall() - t0, 2))
            )
            log.info("llm_attempt", purpose=purpose, model=f"{self.svc.key}:{model}",
                     outcome=outcome)  # fmt: skip
            if outcome == "daily_limit":
                raise DailyLimitReached(purpose, attempts, self.out_until)
            if result is not None:
                result.attempts = attempts
                return result
        raise NoFreeModelAvailable(purpose, attempts)

    def _try[T](self, model: str, messages: list[dict[str, str]], validate: Callable[[Any], T],
                max_tokens: int) -> tuple[str, LLMResult[T] | None]:  # fmt: skip
        body: dict[str, Any] = {
            "model": model,
            "messages": messages,
            "max_tokens": max_tokens,
            "temperature": 0.4,
            "response_format": {"type": "json_object"},
        }
        try:
            r = self._http.post("/chat/completions", headers=self.headers, json=body)
        except httpx.TimeoutException:
            self._cool[model] = self._wall() + 300
            return "timeout", None
        except httpx.HTTPError as e:
            self._cool[model] = self._wall() + 300
            return f"network_error:{type(e).__name__}", None
        text = r.text.lower()
        if r.status_code in (401, 403) and "quota" not in text:
            raise LLMAuthError(f"{self.name} refused the key ({r.status_code})")
        if r.status_code == 429 or (r.status_code == 403 and "quota" in text):
            if is_daily_limit(text):
                self.out_until = _next_utc_midnight(self._wall())
                log.warning("backup_ai_daily_limit", service=self.svc.key)
                return "daily_limit", None
            retry = r.headers.get("retry-after")
            wait = float(retry) if retry and retry.replace(".", "", 1).isdigit() else 60
            self._cool[model] = self._wall() + max(wait, 20)
            return "rate_limited", None
        if r.status_code == 400 and "response_format" in text:
            body.pop("response_format")  # this model has no JSON mode: ask plainly
            try:
                r = self._http.post("/chat/completions", headers=self.headers, json=body)
            except httpx.HTTPError:
                return "network_error", None
        if r.status_code >= 400:
            self._cool[model] = self._wall() + 1800
            return f"http_{r.status_code}", None
        try:
            data = r.json()
            text_out = data["choices"][0]["message"].get("content")
        except (ValueError, KeyError, IndexError, TypeError):
            return "bad_response", None
        try:
            value = validate(extract_json(text_out))
        except (InvalidOutput, ValueError, KeyError, TypeError, IndexError):
            self._cool[model] = self._wall() + 1800  # answers badly: not again soon
            return "invalid_output", None
        usage = data.get("usage") or {}
        return "ok", LLMResult(
            value=value,
            model=f"{self.svc.key}:{model}",
            raw_text=text_out or "",
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
            cost_usd=0.0,
        )


@dataclass
class ChainRouter:
    """OpenRouter first; when its free requests for the day are used up (or no
    free model answers), the free backup services in order. `on_state` gets each
    service's state when it changes, so the dashboard can show it."""

    primary: Any
    backups: list[BackupService] = field(default_factory=list)
    on_state: Callable[[dict[str, Any]], None] | None = None
    wall: Callable[[], float] = time.time
    primary_out_until: float | None = None

    def __getattr__(self, name: str) -> Any:  # free_models, candidates, ...: OpenRouter's
        if name in ("primary", "backups", "__setstate__"):
            raise AttributeError(name)
        return getattr(self.primary, name)

    def state(self) -> dict[str, Any]:
        now = self.wall()
        out = {"openrouter": {"name": "OpenRouter",
                              "out_until": self.primary_out_until
                              if self.primary_out_until and self.primary_out_until > now
                              else None}}  # fmt: skip
        for b in self.backups:
            out[b.svc.key] = {"name": b.name,
                              "out_until": b.out_until if not b.available() else None}  # fmt: skip
        return out

    def _report(self) -> None:
        if self.on_state:
            try:
                self.on_state(self.state())
            except Exception:
                log.warning("ai_state_report_failed")

    def complete_json(self, **kw: Any) -> LLMResult[Any]:
        attempts: list[Attempt] = []
        last: Exception | None = None
        resets: list[float] = []
        now = self.wall()
        if self.primary is not None and not (
            self.primary_out_until and now < self.primary_out_until
        ):
            try:
                return self.primary.complete_json(**kw)
            except DailyLimitReached as e:
                self.primary_out_until = e.reset_at or _next_utc_midnight(now)
                attempts += e.attempts
                last = e
                self._report()
            except NoFreeModelAvailable as e:
                attempts += e.attempts
                last = e
        if self.primary_out_until:
            resets.append(self.primary_out_until)
        for b in self.backups:
            if not b.available():
                resets.append(b.out_until or now + DAY)
                continue
            try:
                res = b.complete_json(**kw)
                res.attempts = attempts + res.attempts
                return res
            except DailyLimitReached as e:
                attempts += e.attempts
                resets.append(b.out_until or now + DAY)
                last = e
                self._report()
            except NoFreeModelAvailable as e:
                attempts += e.attempts
                last = e
            except LLMAuthError as e:  # a bad backup key never stops the others
                log.warning("backup_ai_key_refused", service=b.svc.key, error=str(e))
                attempts.append(Attempt(b.svc.key, "key_refused", 0))
        purpose = kw.get("purpose", "ai")
        everything_out = (self.primary is None or self.primary_out_until is not None) and all(
            not b.available() for b in self.backups
        )
        if everything_out:
            raise DailyLimitReached(purpose, attempts, min(resets) if resets else None)
        if isinstance(last, NoFreeModelAvailable) and not attempts:
            raise last
        raise NoFreeModelAvailable(purpose, attempts)


def ollama_running(http: httpx.Client | None = None) -> bool:
    """Whether Ollama is installed and running here with at least one model."""
    try:
        client = http or httpx.Client(base_url=SERVICES["ollama"].base_url, timeout=1.5)
        r = client.get("/models")
        return r.status_code == 200 and bool(r.json().get("data"))
    except (httpx.HTTPError, ValueError):
        return False


def backups_from_config(cfg: Any) -> list[BackupService]:
    out = []
    for key in ORDER:
        svc = SERVICES[key]
        if key == "ollama":
            if cfg.settings.llm.use_ollama and ollama_running():
                out.append(BackupService(svc, None, max_models=1))
            continue
        val = getattr(cfg.secrets, f"{key}_api_key", None)
        if val is not None and val.get_secret_value():
            out.append(BackupService(svc, val.get_secret_value()))
    return out

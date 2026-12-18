"""Abstract screening with an LLM.

Each record is judged from its title and abstract with the prompt selected by
SCREEN_PROMPT_VERSION (see prompts.py). All versions share the Q0-Q4 decision
tree; they differ in material guidance, boundary cases, and output detail.

Tier -> label:  include -> relevant (kept, downloaded first)
                gray    -> gray     (kept, reviewed later)
                exclude -> exclude (dropped)

Configuration from the project .env: DF_API_KEY, DF_MODEL_ID, DF_BASE_URL.
Request settings are fixed below.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
import time
from typing import Any
from urllib.parse import urlsplit
import weakref

import requests
from urllib3.exceptions import ReadTimeoutError

from . import prompts
from .base import Classifier, ClassificationError, Verdict

MAX_TOKENS = 6000
TEMPERATURE = 0.0
RESPONSE_VERSION = 3
TIER_TO_LABEL = {"include": "relevant", "gray": "gray", "exclude": "exclude"}

_FATAL_HTTP_STATUSES = {400, 401, 403, 404, 422}
_TRANSIENT_HTTP_STATUSES = {408, 425, 429}


class FatalClassificationError(ClassificationError):
    """A rejected request indicating the batch cannot continue as configured."""


class TerminalClassificationTimeout(ClassificationError):
    """The final HTTP request attempt raised a transport timeout."""


def render_prompt(record: dict[str, Any], rubric: str) -> str:
    """Substitute once: metadata must not expand placeholders inside itself."""
    return re.sub(r"\{(title|abstract)\}",
                  lambda m: str(record.get(m[1]) or "").strip(), rubric)


def build_prompt(record: dict[str, Any]) -> str:
    return render_prompt(record, prompts.RUBRIC)


def _parse_json(content: str) -> Any:
    text = re.sub(r"^```(?:json)?|```$", "", (content or "").strip(), flags=re.M).strip()
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        match = re.search(r"\{.*\}", text, re.S)
        if not match:
            raise
        return json.loads(match.group(0))


def _validated_answer(content: str) -> dict[str, Any]:
    data = _parse_json(content)
    if not isinstance(data, dict):
        raise ClassificationError("model response is not a JSON object")
    tier = data.get("tier")
    if not isinstance(tier, str) or tier.strip().lower() not in TIER_TO_LABEL:
        raise ClassificationError("model response has an invalid tier")
    reason = data.get("reason")
    if not isinstance(reason, str) or not reason.strip():
        raise ClassificationError("model response has no valid reason")
    if "evidence" in data and not isinstance(data["evidence"], str):
        raise ClassificationError("model response has invalid evidence")
    return data


def _chat_endpoint(base_url: str) -> str:
    return base_url if base_url.endswith("/chat/completions") else f"{base_url}/chat/completions"


def _tags(value: Any, limit: int = 5, max_words: int = 4) -> list[str]:
    """Short tags: unique, at most `limit`, each at most `max_words` words; others dropped."""
    if not isinstance(value, list):
        return []
    tags: dict[str, None] = {}
    for item in value:
        if isinstance(item, str) and (tag := " ".join(item.split())) and len(tag.split()) <= max_words:
            tags.setdefault(tag, None)
    return list(tags)[:limit]


def _llm_identity(model: str, endpoint: str) -> dict[str, Any]:
    """Everything that can change a judgment; no credentials or raw endpoint."""
    url = urlsplit(endpoint)
    service = hashlib.sha256(f"{url.scheme}://{url.hostname}:{url.port}{url.path}".encode()).hexdigest()
    return {"model": model, "service": service, "prompt_version": prompts.PROMPT_VERSION,
            "system": prompts.SYSTEM, "rubric": prompts.RUBRIC, "response_version": RESPONSE_VERSION,
            "max_tokens": MAX_TOKENS, "temperature": TEMPERATURE}


class LLMClassifier(Classifier):
    """``retries`` is the total attempt limit; each request uses ``timeout``.
    Only transient transport/HTTP errors are retried; invalid answers fail at once.
    """

    name = "llm-abstract"

    def __init__(self, api_key: str | None = None, model: str | None = None,
                 base_url: str | None = None, session: requests.Session | None = None,
                 retries: int = 3, timeout: float = 120.0) -> None:
        if isinstance(retries, bool) or not isinstance(retries, int) or retries < 1:
            raise ValueError("retries must be a positive integer")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not math.isfinite(timeout) or timeout <= 0):
            raise ValueError("timeout must be a finite positive number")

        from src.common import config  # loads .env once

        self.api_key = api_key or config.DF_API_KEY
        self.model = model or config.DF_MODEL_ID
        self.base_url = (base_url or config.DF_BASE_URL).rstrip("/")
        if not (self.api_key and self.model and self.base_url):
            raise RuntimeError("LLM not configured: set DF_API_KEY, DF_MODEL_ID and DF_BASE_URL")
        self.uses_custom_session = session is not None
        if session is None:
            session = requests.Session()
            # An owned session closes once this classifier is garbage-collected (e.g. a worker's clone).
            weakref.finalize(self, session.close).atexit = False
        self._session = session
        self._retries = retries
        self._timeout = timeout

    def clone(self) -> LLMClassifier:
        """The same configuration with an independent HTTP session, for use by one worker thread."""
        if self.uses_custom_session:
            raise ValueError("an LLMClassifier with an injected session cannot be cloned for parallel workers")
        return LLMClassifier(self.api_key, self.model, self.base_url, retries=self._retries, timeout=self._timeout)

    @classmethod
    def identity_for(cls, model: str, base_url: str) -> dict[str, Any]:
        """Profile fingerprint for this configuration, without credentials."""
        return {"classifier": f"{cls.__module__}.{cls.__qualname__}", "name": cls.name,
                "version": cls.cache_version, **_llm_identity(model, _chat_endpoint(base_url.rstrip("/")))}

    def cache_identity(self) -> dict[str, Any]:
        return self.identity_for(self.model, self.base_url)

    def cache_input(self, record: dict[str, Any]) -> dict[str, str]:
        return {"prompt": build_prompt(record)}

    def _call(self, prompt: str) -> dict[str, Any]:
        payload = {"model": self.model, "stream": False, "max_tokens": MAX_TOKENS, "temperature": TEMPERATURE,
                   "messages": [{"role": "system", "content": prompts.SYSTEM},
                                {"role": "user", "content": prompt}]}
        headers = {"Authorization": f"Bearer {self.api_key}", "Content-Type": "application/json"}
        for attempt in range(1, self._retries + 1):
            transient = None
            timed_out = False
            try:
                resp = self._session.post(_chat_endpoint(self.base_url), headers=headers, json=payload, timeout=self._timeout)
            except (requests.Timeout, requests.ConnectionError) as exc:
                transient = type(exc).__name__
                # requests wraps a read timeout during body download as ConnectionError.
                timed_out = isinstance(exc, requests.Timeout) or (
                    bool(exc.args) and isinstance(exc.args[0], ReadTimeoutError))
            except requests.HTTPError as exc:
                resp = exc.response  # an injected session may call raise_for_status()
            except Exception as exc:
                # Library exceptions can include credentials or server response bodies.
                raise ClassificationError(f"LLM call failed: {type(exc).__name__}") from None

            if transient is None:
                status = getattr(resp, "status_code", None)
                if not isinstance(status, int):
                    raise ClassificationError("LLM call failed: missing HTTP status")
                if status == 200:
                    return self._answer(resp)
                if status in _FATAL_HTTP_STATUSES:
                    raise FatalClassificationError(f"HTTP {status}")
                if status not in _TRANSIENT_HTTP_STATUSES and not 500 <= status <= 599:
                    raise ClassificationError(f"HTTP {status}")
                transient = f"HTTP {status}"

            if attempt == self._retries:
                error = TerminalClassificationTimeout if timed_out else ClassificationError
                raise error(f"LLM call failed after {attempt} attempts: {transient}")
            time.sleep(1.5 * attempt)

    @staticmethod
    def _answer(resp: requests.Response) -> dict[str, Any]:
        try:
            choice = resp.json()["choices"][0]
            content = choice["message"]["content"]
        except Exception:
            raise ClassificationError("invalid model response envelope") from None
        if isinstance(choice, dict) and choice.get("finish_reason") == "length":
            raise ClassificationError("model output truncated at the token limit")
        if not isinstance(content, str):
            raise ClassificationError("model response content is not text")
        try:
            return _validated_answer(content)
        except (ValueError, RecursionError):
            raise ClassificationError("model response is not valid JSON") from None

    def classify(self, record: dict[str, Any]) -> Verdict:
        data = self._call(build_prompt(record))
        reason = data["reason"].strip()
        evidence = data.get("evidence", "").strip()
        if evidence:
            reason = f"{reason} [evidence: {evidence}]"
        facets = {key: data[key] for key in prompts.FACET_KEYS
                  if key in data and key not in prompts.TAG_FACET_KEYS}
        for key in prompts.TAG_FACET_KEYS:
            if key in data:
                facets[key] = _tags(data[key])
        return Verdict(label=TIER_TO_LABEL[data["tier"].strip().lower()], reason=reason,
                       method=f"llm:{self.model}@{prompts.PROMPT_VERSION}", facets=facets or None)

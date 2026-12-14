"""Public Markdown-to-structured-alloy extraction API."""

import hashlib
import json
from importlib.resources import files

from . import normalize, prompts
from .llm import AlloyExtractionError, ChatClient


class AlloyExtractor:
    """Extract V2 data for one paper from Markdown via an OpenAI-compatible API."""

    def __init__(self, api_key, model, base_url, *, timeout=120, session=None):
        self._client = ChatClient(api_key, model, base_url, timeout, session)
        schema = files("alloy_data_extraction").joinpath("schema", "ni_superalloy_fields_v2.json").read_bytes()
        identity = {
            "schema": hashlib.sha256(schema).hexdigest(),
            "prompt_version": prompts.PROMPT_VERSION,
            "system_prompt": prompts.SYSTEM_PROMPT,
            "user_prompt": prompts.USER_PROMPT,
            "excerpt_limit": prompts.EXCERPT_LIMIT,
            "normalization_version": normalize.NORMALIZATION_VERSION,
            "model": self._client.model,
            "service": self._client.service_identity,
        }
        self._fingerprint = hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        self._client.close()

    @property
    def fingerprint(self) -> str:
        """Cache identity; credentials and URL query parameters are not included."""
        return self._fingerprint

    def extract(self, markdown: str) -> dict:
        """Return paper, properties, creep and processing without making page claims."""
        if not isinstance(markdown, str) or not markdown.strip():
            raise AlloyExtractionError("Extraction requires non-empty Markdown.")
        excerpt = prompts.build_excerpt(markdown)
        return normalize.normalize(self._client.complete(excerpt), excerpt)

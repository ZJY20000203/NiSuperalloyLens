"""Small OpenAI-compatible transport; no provider payloads in errors."""

import json
import math
import re
from urllib.parse import urlsplit, urlunsplit

import requests

from . import prompts


class AlloyExtractionError(RuntimeError):
    """A configuration, input, transport, or response error safe to display."""


def _endpoint(base_url):
    try:
        url = urlsplit(base_url.strip())
        port = url.port
        if url.scheme not in {"http", "https"} or not url.hostname or url.fragment:
            raise ValueError
        if url.username is not None or url.password is not None:
            raise ValueError
        if any(char.isspace() for char in url.netloc):
            raise ValueError
    except (ValueError, AttributeError, TypeError):
        pass
    else:
        path = url.path.rstrip("/")
        if not path.endswith("/chat/completions"):
            path = f"{path or '/v1'}/chat/completions"
        host = url.hostname.lower()
        if ":" in host:
            host = f"[{host}]"
        if port is not None and (url.scheme, port) not in {("http", 80), ("https", 443)}:
            host = f"{host}:{port}"
        identity = urlunsplit((url.scheme, host, path, "", ""))
        return urlunsplit((url.scheme, host, path, url.query, "")), identity
    raise AlloyExtractionError("Invalid extraction API base URL.")


def _reject_constant(_):
    raise ValueError


def _decode(response):
    choice = response.json()["choices"][0]
    if choice.get("finish_reason") in {"length", "content_filter", "tool_calls", "function_call"}:
        raise ValueError
    content = choice["message"]["content"].strip()
    fenced = re.fullmatch(r"```(?:json)?\s*(.*?)\s*```", content, re.I | re.S)
    data = json.loads(fenced[1] if fenced else content, parse_constant=_reject_constant)
    if not isinstance(data, dict) or not all(isinstance(data.get(group), list)
            for group in ("composition", "properties", "creep", "processing")):
        raise ValueError
    return data


class ChatClient:
    def __init__(self, api_key, model, base_url, timeout, session):
        if not all(isinstance(value, str) and value.strip() for value in (api_key, model)):
            raise AlloyExtractionError("Extraction API key and model are required.")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or timeout <= 0 or timeout >= math.inf or timeout != timeout):
            raise AlloyExtractionError("Extraction timeout must be a positive finite number.")
        self.endpoint, self.service_identity = _endpoint(base_url)
        self.model = model.strip()
        self._api_key = api_key.strip()
        self._timeout = timeout
        self._owns_session = session is None
        self._session = requests.Session() if self._owns_session else session

    def close(self):
        if self._owns_session:
            self._session.close()

    def complete(self, excerpt):
        payload = {
            "model": self.model,
            "messages": [
                {"role": "system", "content": prompts.SYSTEM_PROMPT},
                {"role": "user", "content": prompts.USER_PROMPT + excerpt},
            ],
            "temperature": 0.0,
            "stream": False,
        }
        headers = {"Authorization": f"Bearer {self._api_key}", "Content-Type": "application/json"}
        try:
            response = self._session.post(self.endpoint, headers=headers, json=payload, timeout=self._timeout,
                                          allow_redirects=False)
            status = response.status_code
        except requests.Timeout:
            failure = "Extraction API request timed out."
        except Exception:
            failure = "Extraction API request failed."
        else:
            if type(status) is int and 100 <= status <= 599 and status != 200:
                failure = f"Extraction API returned HTTP {status}."
            elif type(status) is not int or status != 200:
                failure = "Extraction API returned an invalid HTTP status."
            else:
                try:
                    return _decode(response)
                except Exception:
                    failure = "Extraction API returned an invalid response."
        # Raise outside the handlers so upstream exceptions cannot leak via __context__.
        raise AlloyExtractionError(failure)

"""Minimal MinerU v4 client for uploads of local files only."""

from __future__ import annotations

import json
import math
import os
import re
import stat
from contextlib import contextmanager
from urllib.parse import urlsplit

import requests

_API = "https://mineru.net/api/v4"
_BATCH_ID = re.compile(r"[A-Za-z0-9_-]{1,128}")
_DATA_ID = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9.-]*[A-Za-z0-9])?")
MAX_BATCH_FILES = 50
_MAX_UPLOAD_BYTES = 200 * 1024 * 1024
_MAX_JSON_BYTES = 8 * 1024 * 1024
_MAX_ZIP_BYTES = 256 * 1024 * 1024
_CHUNK_BYTES = 64 * 1024


class MinerUError(RuntimeError):
    """A safe error with a stable code and explicit retry guidance.

    retryable marks a transient non-POST failure, not an instruction to
    retry indefinitely. ambiguous means a POST may have created a batch
    even though no usable batch ID/URL set was received. Never blindly replay
    such a POST. This client does not perform retries.
    """

    def __init__(self, code: str, message: str, *, retryable: bool = False,
                 ambiguous: bool = False) -> None:
        super().__init__(message)
        self.code = code
        self.retryable = retryable
        self.ambiguous = ambiguous


def _valid_https(url: object) -> bool:
    if not isinstance(url, str) or not url or "\\" in url or "#" in url:
        return False
    if any(not 33 <= ord(char) <= 126 for char in url):
        return False
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and "@" not in parsed.netloc
                and (parsed.port is None or parsed.port == 443)
                and parsed.hostname is not None
                and _HOST.fullmatch(parsed.hostname) is not None
                and not parsed.netloc.endswith(":"))
    except ValueError:
        return False


def _bad_response(post: bool) -> MinerUError:
    return MinerUError("invalid_response", "MinerU returned an invalid API response.",
                       ambiguous=post)


def _read_bounded(response: requests.Response, maximum: int, *, zip_body: bool = False,
                  post: bool = False) -> bytes:
    too_large = MinerUError(
        "download_too_large" if zip_body else "response_too_large",
        "MinerU ZIP download exceeds the size limit." if zip_body
        else "MinerU API response exceeds the size limit.", ambiguous=post,
    )
    # Disallow on-the-fly decompression of untrusted HTTP bodies; ZIP
    # decompression is separately bounded by the archive validator.
    if response.headers.get("Content-Encoding", "identity").lower() != "identity":
        raise _bad_response(post)
    length = response.headers.get("Content-Length")
    if length is not None:
        if not re.fullmatch(r"[0-9]{1,20}", length):
            raise _bad_response(post)
        if int(length) > maximum:
            raise too_large
    result = bytearray()
    for chunk in response.iter_content(chunk_size=_CHUNK_BYTES):
        if len(chunk) > maximum - len(result):
            raise too_large
        result.extend(chunk)
    if length is not None and len(result) != int(length):
        raise MinerUError("transport_error", "MinerU returned an incomplete response.",
                          retryable=not post, ambiguous=post)
    return bytes(result)


class MinerUClient:
    """Perform one request per call; poll and manage retries in the caller.

    An injected requests.Session supplies its HTTP adapter only. Session auth,
    cookies, headers, hooks, proxies, and redirects are intentionally bypassed.
    The caller owns an injected session; this client closes a session it creates.
    """

    def __init__(self, api_key, *, model_version='vlm', timeout=60, session=None):
        if not isinstance(api_key, str) or not api_key or any(
            not 33 <= ord(char) <= 126 for char in api_key
        ):
            raise MinerUError("invalid_api_key", "Configure a valid MinerU API key.")
        if not isinstance(model_version, str) or not model_version.strip():
            raise MinerUError("invalid_model", "Configure a MinerU model version.")
        if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                or not 0 < timeout < math.inf):
            raise MinerUError("invalid_timeout", "MinerU timeout must be positive and finite.")
        self._api_key = api_key
        self._model_version = model_version
        self._timeout = timeout
        self._owns_session = session is None
        self._session = requests.Session() if session is None else session

    def __enter__(self) -> MinerUClient:
        return self

    def __exit__(self, exc_type, exc_value, traceback) -> None:
        self.close()

    def close(self) -> None:
        if self._owns_session:
            self._session.close()

    @contextmanager
    def _request(self, method, url, *, api=False, payload=None, data=None, length=None):
        post = method == "POST"
        if not _valid_https(url):
            raise MinerUError("invalid_url", "MinerU requires a valid HTTPS URL.")
        headers = {"Accept-Encoding": "identity"}
        if api:
            headers.update(Authorization=f"Bearer {self._api_key}", Accept="application/json")
        if length is not None:
            headers["Content-Length"] = str(length)
        try:
            prepared = requests.Request(method, url, headers=headers, json=payload, data=data).prepare()
        except (requests.RequestException, ValueError):
            raise MinerUError("invalid_request", "Could not prepare the MinerU request.") from None
        try:
            adapter = self._session.get_adapter(prepared.url)
            # requests' default adapter has zero retries. Reject retry-enabled
            # adapters rather than risking replay of an already accepted POST.
            if adapter.max_retries.total not in (False, 0):
                raise MinerUError("unsafe_transport", "MinerU requires an adapter with retries disabled.")
            response = adapter.send(prepared, timeout=self._timeout, stream=True,
                                    verify=True, proxies={})
            try:
                yield response
            finally:
                response.close()
        except requests.exceptions.SSLError:
            raise MinerUError("tls_error", "MinerU HTTPS certificate or TLS validation failed.",
                              ambiguous=post) from None
        except (requests.RequestException, OSError):
            raise MinerUError("transport_error", "MinerU HTTPS request failed.",
                              retryable=not post, ambiguous=post) from None

    @staticmethod
    def _check_status(response, *, post=False, expected=range(200, 300)) -> None:
        status = response.status_code
        if status in expected:
            return
        if 300 <= status < 400:
            raise MinerUError("redirect", "MinerU redirects are not allowed.", ambiguous=post)
        if status in (401, 403):
            raise MinerUError("access_denied", f"MinerU access denied (HTTP {status}).")
        transient = status in (408, 425, 429) or 500 <= status < 600
        ambiguous = post and (status == 408 or 500 <= status < 600)
        code = "rate_limited" if status == 429 else "http_error"
        raise MinerUError(code, f"MinerU request failed (HTTP {status}).",
                          retryable=transient and not post, ambiguous=ambiguous)

    def _api_data(self, method, path, *, payload=None) -> dict:
        post = method == "POST"
        with self._request(method, _API + path, api=True, payload=payload) as response:
            self._check_status(response, post=post)
            raw = _read_bounded(response, _MAX_JSON_BYTES, post=post)
        try:
            body = json.loads(raw)
        except (ValueError, RecursionError):
            raise _bad_response(post) from None
        if not isinstance(body, dict):
            raise _bad_response(post)
        code = body.get("code")
        if type(code) not in (int, str) or code == "":
            raise _bad_response(post)
        if code not in (0, "0"):
            if code in ("A0202", "A0211"):
                raise MinerUError("access_denied", "MinerU rejected the API key.")
            # Known service errors may allow another status lookup, but never
            # imply safe replay of a POST whose outcome is not clear.
            transient = code in (-10001, "-10001", -60007, "-60007", -60009, "-60009")
            raise MinerUError("api_error", "MinerU returned an API error.",
                              retryable=transient and not post, ambiguous=transient and post)
        data = body.get("data")
        if not isinstance(data, dict):
            raise _bad_response(post)
        return data

    def create_batch(self, files: list[dict]) -> tuple[str, list[str]]:
        """Request signed upload URLs in the same order as the submitted files."""
        if not isinstance(files, list) or not 1 <= len(files) <= MAX_BATCH_FILES:
            raise MinerUError("invalid_files", "A MinerU batch requires 1 to 50 local files.")
        submitted = []
        seen_ids = set()
        for item in files:
            if not isinstance(item, dict):
                raise MinerUError("invalid_files", "Invalid MinerU file descriptor.")
            name, data_id = item.get("name"), item.get("data_id")
            if (not isinstance(name, str) or not name.strip() or name in (".", "..")
                    or any(c in '/\\:' or ord(c) < 32 or ord(c) == 127 for c in name)
                    or not isinstance(data_id, str) or not _DATA_ID.fullmatch(data_id)
                    or data_id in seen_ids):
                raise MinerUError("invalid_files", "Invalid MinerU file name or duplicate/invalid data ID.")
            seen_ids.add(data_id)
            submitted.append({"name": name, "data_id": data_id})
        data = self._api_data("POST", "/file-urls/batch",
                              payload={"model_version": self._model_version, "files": submitted})
        batch_id, urls = data.get("batch_id"), data.get("file_urls")
        if (not isinstance(batch_id, str) or not _BATCH_ID.fullmatch(batch_id)
                or not isinstance(urls, list) or len(urls) != len(submitted)):
            raise _bad_response(True)
        if not all(_valid_https(url) for url in urls):
            raise MinerUError("invalid_url", "MinerU returned an invalid HTTPS upload URL.", ambiguous=True)
        if len(set(urls)) != len(urls):
            raise _bad_response(True)
        return batch_id, urls

    def upload(self, url, path) -> None:
        """Stream a local file to its signed URL without API authentication."""
        if not _valid_https(url):
            raise MinerUError("invalid_url", "MinerU requires a valid HTTPS upload URL.")
        try:
            if not stat.S_ISREG(os.stat(path).st_mode):
                raise MinerUError("invalid_file", "MinerU upload requires a regular local file.")
            with open(path, "rb") as file:
                info = os.fstat(file.fileno())
                if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_UPLOAD_BYTES:
                    raise MinerUError("invalid_file", "MinerU upload requires a nonempty file within the size limit.")
                with self._request("PUT", url, data=file, length=info.st_size) as response:
                    self._check_status(response, expected=(200, 201, 204))
        except (OSError, ValueError, TypeError):
            raise MinerUError("invalid_file", "Could not read the local MinerU upload file.") from None

    def batch_results(self, batch_id) -> list[dict]:
        """Read v4 result rows, without polling, rewriting, or logging them."""
        if not isinstance(batch_id, str) or not _BATCH_ID.fullmatch(batch_id):
            raise MinerUError("invalid_batch_id", "Invalid MinerU batch ID.")
        data = self._api_data("GET", f"/extract-results/batch/{batch_id}")
        rows = data.get("extract_result")
        if not isinstance(rows, list) or len(rows) > MAX_BATCH_FILES or any(
            not isinstance(row, dict)
            or not isinstance(row.get("file_name"), str) or not row["file_name"]
            or not isinstance(row.get("state"), str) or not row["state"]
            or (row.get("data_id") is not None and not isinstance(row["data_id"], str))
            or (row.get("full_zip_url") is not None and not isinstance(row["full_zip_url"], str))
            for row in rows
        ):
            raise _bad_response(False)
        identifiers = [row["data_id"] for row in rows if row.get("data_id")]
        if (data.get("batch_id", batch_id) != batch_id
                or len(identifiers) != len(set(identifiers))):
            raise _bad_response(False)
        return rows

    def download_zip(self, url) -> bytes:
        """Download bounded result bytes without API authentication."""
        with self._request("GET", url) as response:
            self._check_status(response, expected=(200,))
            return _read_bounded(response, _MAX_ZIP_BYTES, zip_body=True)

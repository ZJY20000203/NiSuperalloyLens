"""Validate and extract the useful subset of a MinerU result archive."""

from __future__ import annotations

import io
import json
import re
import stat
import struct
import unicodedata
import zipfile
import zlib
from pathlib import Path

from .mineru import MinerUError, _MAX_ZIP_BYTES

_MAX_MEMBERS = 10_000
_MAX_DIRECTORY_BYTES = 8 * 1024 * 1024
_MAX_TOTAL_BYTES = 512 * 1024 * 1024
_MAX_MEMBER_BYTES = 128 * 1024 * 1024
_MAX_TEXT_BYTES = 32 * 1024 * 1024
_COPY_CHUNK = 64 * 1024
_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp", ".gif", ".bmp", ".tif", ".tiff"}
_DEVICE = re.compile(r"CON|PRN|AUX|NUL|COM[0-9¹²³]|LPT[0-9¹²³]|CONIN\$|CONOUT\$", re.I)


def _error(code: str, message: str) -> MinerUError:
    return MinerUError(code, message)


def _bad_path() -> MinerUError:
    return _error("unsafe_archive", "MinerU ZIP contains an unsafe or conflicting path.")


def _path(info: zipfile.ZipInfo) -> tuple[str, ...]:
    name = info.orig_filename
    parts = tuple((name[:-1] if info.is_dir() else name).split("/"))
    if len(name) > 1024 or len(parts) > 32 or any(
        not part or part in (".", "..") or part[-1] in ". "
        or len(part.encode("utf-8")) > 255
        or any(c in '\\:<>|?*"' or ord(c) < 32 or ord(c) == 127 for c in part)
        or _DEVICE.fullmatch(part.split(".", 1)[0].rstrip(" "))
        for part in parts
    ):
        raise _bad_path()
    return parts


def _check_central_directory(buffer: io.BytesIO) -> None:
    # zipfile materializes all central-directory entries in its constructor.
    # Use its own EOCD reader (including ZIP64) to bound that allocation first.
    end = zipfile._EndRecData(buffer)
    if not end:
        raise zipfile.BadZipFile("missing ZIP end record")
    if (end[zipfile._ECD_SIZE] > _MAX_DIRECTORY_BYTES
            or end[zipfile._ECD_ENTRIES_TOTAL] > _MAX_MEMBERS):
        raise _error("archive_too_large", "MinerU ZIP central directory exceeds size limits.")
    if end[zipfile._ECD_DISK_NUMBER] or end[zipfile._ECD_DISK_START]:
        raise zipfile.BadZipFile("multi-disk ZIP is not supported")


def _manifest(archive: zipfile.ZipFile) -> dict[tuple[str, ...], zipfile.ZipInfo]:
    infos = archive.infolist()
    if len(infos) > _MAX_MEMBERS:
        raise _error("archive_too_large", "MinerU ZIP contains too many entries.")
    files = {}
    prefixes: dict[tuple[str, ...], tuple[tuple[str, ...], bool]] = {}
    seen = set()
    total = 0
    for info in infos:
        parts = _path(info)
        is_dir = info.is_dir()
        kind = stat.S_IFMT(info.external_attr >> 16)
        if kind not in (0, stat.S_IFDIR if is_dir else stat.S_IFREG):
            raise _bad_path()
        if (info.external_attr & 0x10 and not is_dir) or (is_dir and info.file_size):
            raise _bad_path()
        if info.flag_bits & 0x1 or info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED):
            raise _error("invalid_archive", "MinerU ZIP uses unsupported encryption or compression.")
        total += info.file_size
        if info.file_size > _MAX_MEMBER_BYTES or total > _MAX_TOTAL_BYTES:
            raise _error("archive_too_large", "MinerU ZIP exceeds extraction size limits.")

        normalized = tuple(unicodedata.normalize("NFC", part.casefold()) for part in parts)
        if normalized in seen:
            raise _bad_path()
        seen.add(normalized)
        for index in range(1, len(parts) + 1):
            key = normalized[:index]
            current = (parts[:index], index < len(parts) or is_dir)
            if prefixes.setdefault(key, current) != current:
                raise _bad_path()
        if not is_dir:
            files[parts] = info
    return files


def _read_text(archive: zipfile.ZipFile, member: zipfile.ZipInfo) -> bytes:
    if member.file_size > _MAX_TEXT_BYTES:
        raise _error("archive_too_large", "MinerU ZIP contains oversized text output.")
    with archive.open(member) as source:
        raw = source.read(_MAX_TEXT_BYTES + 1)
    if len(raw) > _MAX_TEXT_BYTES or len(raw) != member.file_size:
        raise _error("invalid_archive", "MinerU ZIP contains invalid text output.")
    return raw


def _write_bytes(path: Path, raw: bytes) -> None:
    with path.open("xb") as out:
        out.write(raw)


def _copy_image(archive: zipfile.ZipFile, member: zipfile.ZipInfo, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    remaining = member.file_size
    with archive.open(member) as source, path.open("xb") as out:
        while chunk := source.read(_COPY_CHUNK):
            remaining -= len(chunk)
            if remaining < 0:
                raise _error("invalid_archive", "MinerU ZIP contains an invalid image entry.")
            out.write(chunk)
    if remaining:
        raise _error("invalid_archive", "MinerU ZIP contains an incomplete image entry.")


def write_result(zip_bytes: bytes, target_dir: str | Path) -> None:
    """Write canonical full.md, optional content_list.json, and sibling images/.

    The caller supplies an existing, empty, private staging directory and must
    discard it on failure before publishing anything. We never overwrite files.
    A single enclosing ZIP directory (or nested wrapper) is normalized away.
    """
    if not isinstance(zip_bytes, bytes):
        raise _error("invalid_archive", "MinerU result must contain ZIP bytes.")
    if len(zip_bytes) > _MAX_ZIP_BYTES:
        raise _error("archive_too_large", "MinerU ZIP exceeds the archive size limit.")
    try:
        target = Path(target_dir)
        info = target.lstat()
        if (not stat.S_ISDIR(info.st_mode)
                or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
                or any(target.iterdir())):
            raise _error("invalid_target", "MinerU output requires an empty, real staging directory.")
    except (OSError, TypeError, ValueError):
        raise _error("invalid_target", "MinerU output requires an empty, real staging directory.") from None

    try:
        with io.BytesIO(zip_bytes) as buffer:
            _check_central_directory(buffer)
            _extract(buffer, target)
    except (zipfile.BadZipFile, NotImplementedError, EOFError, ValueError,
            RecursionError, struct.error, zlib.error):
        raise _error("invalid_archive", "MinerU result ZIP is invalid or corrupt.") from None
    except OSError:
        raise _error("archive_io_error", "Could not write MinerU result to its staging directory.") from None


def _extract(buffer: io.BytesIO, target: Path) -> None:
    with zipfile.ZipFile(buffer) as archive:
        files = _manifest(archive)
        markdown = [parts for parts in files if parts[-1].casefold() == "full.md"]
        if len(markdown) != 1:
            raise _error("invalid_archive", "MinerU ZIP must contain exactly one full.md.")
        markdown_path = markdown[0]
        root = markdown_path[:-1]
        content_lists = [
            member for parts, member in files.items()
            if parts[:-1] == root and (parts[-1].casefold() == "content_list.json"
                                       or parts[-1].casefold().endswith("_content_list.json"))
        ]
        if len(content_lists) > 1:
            raise _error("invalid_archive", "MinerU ZIP contains multiple content lists.")
        md = _read_text(archive, files[markdown_path])
        if not md.decode("utf-8-sig").strip():
            raise _error("invalid_archive", "MinerU Markdown is empty.")
        content = None
        if content_lists:
            content = _read_text(archive, content_lists[0])
            if not isinstance(json.loads(content.decode("utf-8-sig")), list):
                raise _error("invalid_archive", "MinerU content list must be a JSON array.")

        _write_bytes(target / "full.md", md)
        if content is not None:
            _write_bytes(target / "content_list.json", content)
        for parts, member in files.items():
            relative = parts[len(root):]
            if (parts[:len(root)] == root and len(relative) > 1 and relative[0] == "images"
                    and Path(relative[-1]).suffix.casefold() in _IMAGE_SUFFIXES):
                _copy_image(archive, member, target.joinpath(*relative))


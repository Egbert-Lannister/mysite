"""
Business-logic helpers extracted from views.py / admin.py.

- parse_upload_file():  Parse an uploaded .md or .zip, return structured metadata.
- process_markdown_content():  Create / update a Post from parsed data.
- rewrite_image_paths():  Copy referenced images to public/draft media and fix Markdown references.
- generate_summary():  Ask DeepSeek for a ~30-word English summary when description is empty.
"""

from __future__ import annotations

import html as html_lib
import json
import logging
import os
import posixpath
import re
import shutil
import stat
import urllib.request
import uuid
import warnings as python_warnings
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, unquote, urlsplit

import yaml
from PIL import Image, UnidentifiedImageError
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from django.utils.text import slugify
from taggit.utils import parse_tags

from .models import Post, Series, compute_content_hash, generate_series_slug, generate_unique_slug, validate_http_url
from .storage import DRAFT_PREFIX, draft_media_url, get_private_media_root

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
ALLOWED_IMAGE_EXTENSIONS: set[str] = getattr(
    settings,
    "UPLOAD_ALLOWED_IMAGE_EXTENSIONS",
    {"png", "jpg", "jpeg", "gif", "webp", "svg"},
)
ALLOWED_VIDEO_EXTENSIONS: set[str] = getattr(
    settings, "UPLOAD_ALLOWED_VIDEO_EXTENSIONS", {"mp4", "webm"},
)
MAX_FILE_SIZE: int = getattr(settings, "UPLOAD_MAX_FILE_SIZE", 10 * 1024 * 1024)
MAX_VIDEO_SIZE: int = getattr(settings, "UPLOAD_MAX_VIDEO_SIZE", 50 * 1024 * 1024)
MAX_ZIP_SIZE: int = getattr(settings, "UPLOAD_MAX_ZIP_SIZE", 50 * 1024 * 1024)
MAX_ZIP_UNCOMPRESSED_SIZE: int = getattr(settings, "UPLOAD_MAX_ZIP_UNCOMPRESSED_SIZE", 150 * 1024 * 1024)
MAX_ZIP_ENTRIES: int = getattr(settings, "UPLOAD_MAX_ZIP_ENTRIES", 200)
MAX_NESTED_ARCHIVES: int = getattr(settings, "UPLOAD_MAX_NESTED_ARCHIVES", 8)
AI_REQUEST_TIMEOUT: float = max(
    1.0,
    min(float(getattr(settings, "AI_REQUEST_TIMEOUT", 8)), 20.0),
)

FRONT_MATTER_RE = re.compile(r"^---\n(.*?)\n---\n(.*)$", re.DOTALL)
_CODE_SPAN_RE = re.compile(r"(```[\s\S]*?```|~~~[\s\S]*?~~~|`[^`\n]*`)")
_RAW_IMG_TAG_RE = re.compile(r"<img\b[^>]*>", re.IGNORECASE | re.DOTALL)
_RAW_IMG_SRC_RE = re.compile(
    r"(?P<prefix>(?<![\w-])src\s*=\s*)(?:(?P<quote>[\"'])(?P<quoted>.*?)(?P=quote)|(?P<bare>[^\s>]+))",
    re.IGNORECASE | re.DOTALL,
)
_EXTRACTED_CONTENT_PREFIX_RE = re.compile(r"^content(?:-[0-9a-f]{8})?/")
_MACOS_METADATA_NAMES = {".DS_Store", "Thumbs.db"}
_UPLOAD_IMAGE_FORMATS = {
    "png": "PNG",
    "jpg": "JPEG",
    "jpeg": "JPEG",
    "gif": "GIF",
    "webp": "WEBP",
}
_MIME_TO_IMAGE_EXTENSION = {
    "image/png": "png",
    "image/jpeg": "jpg",
    "image/jpg": "jpg",
    "image/gif": "gif",
    "image/webp": "webp",
}


# ---------------------------------------------------------------------------
# Low-level helpers
# ---------------------------------------------------------------------------
def is_safe_path(base_path: Path, target_path: Path) -> bool:
    """Guard against zip-slip: ensure *target_path* stays inside *base_path*."""
    try:
        target_path.resolve().relative_to(base_path.resolve())
        return True
    except ValueError:
        return False


def extract_title_from_markdown(text: str) -> str:
    """Return the first ``# heading`` found in *text*, or ``""``."""
    for line in text.split("\n"):
        line = line.strip()
        if line.startswith("# ") and not line.startswith("## "):
            return line.lstrip("# ").strip()
    return ""


def clean_notion_filename(filename: str) -> str:
    """Strip Notion's 32-char hex UUID suffix from export filenames."""
    stem = Path(filename).stem
    cleaned = re.sub(r"\s+[0-9a-f]{32}$", "", stem)
    return cleaned.strip() if cleaned.strip() else stem


def normalize_markdown_text(text: str) -> str:
    """Normalize BOM and line endings before front matter or content parsing."""
    if not isinstance(text, str):
        raise TypeError("Markdown 内容必须是字符串")
    if text.startswith("\ufeff"):
        text = text.lstrip("\ufeff")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _split_front_matter(text: str) -> tuple[dict[str, Any], str, bool]:
    """Return ``(metadata, body, has_front_matter)`` with friendly YAML errors."""
    match = FRONT_MATTER_RE.match(text)
    if not match:
        return {}, text, False
    fm_raw, body = match.groups()
    try:
        meta = yaml.safe_load(fm_raw) or {}
    except yaml.YAMLError as exc:
        raise ValueError("YAML front matter 格式无效，请检查 --- 之间的 YAML") from exc
    if not isinstance(meta, dict):
        raise ValueError("YAML front matter 必须是键值对")
    return meta, body, True


def _is_macos_metadata_path(filename: str) -> bool:
    parts = [part for part in filename.replace("\\", "/").split("/") if part]
    if "__MACOSX" in parts:
        return True
    if not parts:
        return False
    return parts[-1].startswith("._") or parts[-1] in _MACOS_METADATA_NAMES


def _verify_upload_image(path: Path, extension: str) -> None:
    """Validate Markdown/ZIP upload images the same way the HTML importer does."""
    expected = _UPLOAD_IMAGE_FORMATS.get(extension.lower())
    if expected is None:
        raise ValueError(f"图片格式不受支持，已跳过: {path.name}")
    try:
        with python_warnings.catch_warnings():
            python_warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(path) as image:
                actual = (image.format or "").upper()
                if actual != expected:
                    raise ValueError(f"图片扩展名与内容不符，已跳过: {path.name}")
                image.verify()
    except (
        UnidentifiedImageError, OSError, SyntaxError,
        Image.DecompressionBombWarning, Image.DecompressionBombError,
    ) as exc:
        raise ValueError(f"图片校验失败，已跳过: {path.name}") from exc


def validate_uploaded_image(
    upload: Any,
    *,
    max_size: int | None = None,
    allow_content_type_extension: bool = False,
) -> str:
    """Validate an uploaded image stream (extension, size, format match, bomb guard)."""
    if upload is None:
        raise ValueError("请选择要上传的图片。")
    raw_name = str(getattr(upload, "name", "") or "")
    extension = Path(raw_name).suffix.lower().lstrip(".")
    if not extension and allow_content_type_extension:
        content_type = str(getattr(upload, "content_type", "") or "").split(";", 1)[0].strip().lower()
        extension = _MIME_TO_IMAGE_EXTENSION.get(content_type, "")
    configured_allowed = getattr(settings, "UPLOAD_ALLOWED_IMAGE_EXTENSIONS", ALLOWED_IMAGE_EXTENSIONS)
    allowed = {str(ext).lower().lstrip(".") for ext in configured_allowed} & set(_UPLOAD_IMAGE_FORMATS)
    if extension not in allowed:
        raise ValueError(f"不支持的图片格式: .{extension or '未知'}")
    limit = int(
        max_size
        if max_size is not None
        else getattr(settings, "UPLOAD_MAX_FILE_SIZE", MAX_FILE_SIZE)
    )
    size = getattr(upload, "size", 0) or 0
    if size > limit:
        raise ValueError(f"图片文件过大，最大允许 {max(1, limit // (1024 * 1024))} MB")
    expected = _UPLOAD_IMAGE_FORMATS[extension]
    try:
        if hasattr(upload, "seek"):
            upload.seek(0)
        with python_warnings.catch_warnings():
            python_warnings.simplefilter("error", Image.DecompressionBombWarning)
            with Image.open(upload) as image:
                actual = (image.format or "").upper()
                width, height = image.size
                if actual != expected:
                    raise ValueError("图片扩展名与文件内容不一致。")
                image.verify()
        if width < 1 or height < 1:
            raise ValueError("图片尺寸无效。")
    except ValueError:
        raise
    except (
        UnidentifiedImageError, OSError, SyntaxError,
        Image.DecompressionBombWarning, Image.DecompressionBombError,
    ) as exc:
        raise ValueError("不是有效的图片文件。") from exc
    finally:
        if hasattr(upload, "seek"):
            try:
                upload.seek(0)
            except Exception:
                pass
    return extension


# ---------------------------------------------------------------------------
# Image path rewriting
# ---------------------------------------------------------------------------
@dataclass
class _MarkdownImageEntry:
    path: Path
    relative: str


@dataclass
class _MarkdownImageMatch:
    start: int
    end: int
    destination_start: int
    destination_end: int
    destination: str


def _image_path_variants(raw_path: str) -> set[str]:
    """Return local relative-path spellings for a Markdown image destination.

    External URLs, root-absolute paths and active URL schemes return an empty
    set, so they are never treated as missing local assets.
    """
    if not isinstance(raw_path, str):
        return set()
    value = html_lib.unescape(raw_path).strip()
    if not value:
        return set()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1].strip()
    if not value:
        return set()
    value = value.replace("\\", "/")
    if value.startswith("/"):
        return set()
    try:
        parsed = urlsplit(value)
    except ValueError:
        return set()
    if parsed.scheme or parsed.netloc:
        return set()

    variants: set[str] = set()
    current = value
    for _ in range(3):
        while current.startswith("./"):
            current = current[2:]
        if not current:
            break
        variants.add(current)
        decoded = unquote(current)
        if decoded == current:
            break
        current = decoded
    for candidate in list(variants):
        normalized = posixpath.normpath(candidate)
        if normalized not in {"", ".", ".."} and not normalized.startswith("../"):
            variants.add(normalized)
    variants.discard("")
    return variants


class _MarkdownImageResolver:
    """Resolve image references by exact relative path, then unique basename."""

    def __init__(self, temp_dir: Path | None, images: list[Path], md_path: str = "") -> None:
        self.entries: list[_MarkdownImageEntry] = []
        self.exact: dict[str, set[int]] = {}
        self.literal: dict[str, set[int]] = {}
        self.basenames: dict[str, set[int]] = {}
        seen: set[str] = set()
        normalized_md_path = str(md_path or "").replace("\\", "/")
        md_dir = posixpath.dirname(normalized_md_path) if normalized_md_path else ""

        for image in images:
            try:
                dedupe_key = str(image.resolve())
            except OSError:
                dedupe_key = str(image)
            if dedupe_key in seen:
                continue
            seen.add(dedupe_key)

            relative = image.name
            if temp_dir is not None:
                try:
                    relative = image.relative_to(temp_dir).as_posix()
                except ValueError:
                    relative = image.name
            index = len(self.entries)
            self.entries.append(_MarkdownImageEntry(path=image, relative=relative))

            raw_candidates = [relative]
            if md_dir:
                raw_candidates.append(posixpath.relpath(relative, md_dir))
            stripped = _EXTRACTED_CONTENT_PREFIX_RE.sub("", relative, count=1)
            raw_candidates.append(stripped)

            image_keys: set[str] = set()
            for raw in raw_candidates:
                self.literal.setdefault(raw, set()).add(index)
                image_keys.update(_image_path_variants(raw))
            for key in image_keys:
                self.exact.setdefault(key, set()).add(index)
                basename = posixpath.basename(key)
                if basename:
                    self.basenames.setdefault(basename, set()).add(index)

    def resolve(self, raw_path: str) -> _MarkdownImageEntry | None:
        variants = _image_path_variants(raw_path)
        if not variants:
            return None
        ids: set[int] = set()
        for variant in variants:
            ids.update(self.exact.get(variant, ()))
        if len(ids) > 1:
            # Compatibility aliases can conflate an encoded space with the
            # literal characters "%20". A Markdown URL is encoded once.
            literal = unquote(raw_path.removeprefix("./"))
            ids = self.literal.get(literal, set())
            return self.entries[next(iter(ids))] if len(ids) == 1 else None
        if len(ids) == 1:
            return self.entries[next(iter(ids))]

        # Compatibility fallback for exports that flatten paths: only accept a
        # basename when it identifies exactly one image in the package.
        basename_ids: set[int] = set()
        for variant in variants:
            basename_ids.update(self.basenames.get(posixpath.basename(variant), ()))
        if len(basename_ids) == 1:
            return self.entries[next(iter(basename_ids))]
        return None


def _find_markdown_image_match(text: str, start: int) -> _MarkdownImageMatch | None:
    """Parse one inline Markdown image starting at ``text[start:start+2] == '!['``."""
    i = start + 2
    depth = 0
    while i < len(text):
        char = text[i]
        if char == "\\":
            i += 2
            continue
        if char == "[":
            depth += 1
        elif char == "]":
            if depth == 0:
                break
            depth -= 1
        i += 1
    if i >= len(text) or i + 1 >= len(text) or text[i + 1] != "(":
        return None

    p = i + 2
    while p < len(text) and text[p] in " \t\n":
        p += 1
    destination_start = p

    if p < len(text) and text[p] == "<":
        q = p + 1
        while q < len(text):
            char = text[q]
            if char == "\\":
                q += 2
                continue
            if char == ">":
                break
            if char == "\n":
                return None
            q += 1
        if q >= len(text) or text[q] != ">":
            return None
        destination = text[p + 1:q]
        destination_start = p + 1
        destination_end = q
        q += 1
    else:
        q = p
        depth = 0
        while q < len(text):
            char = text[q]
            if char == "\\":
                q += 2
                continue
            if char == "(":
                depth += 1
            elif char == ")":
                if depth == 0:
                    break
                depth -= 1
            elif char in " \t\n" and depth == 0:
                break
            q += 1
        if q >= len(text):
            return None
        destination = text[p:q]
        destination_end = q

    while q < len(text) and text[q] in " \t\n":
        q += 1
    if q < len(text) and text[q] in "\"'(":
        closer = ")" if text[q] == "(" else text[q]
        q += 1
        while q < len(text):
            if text[q] == "\\":
                q += 2
                continue
            if text[q] == closer:
                break
            q += 1
        if q >= len(text):
            return None
        q += 1
        while q < len(text) and text[q] in " \t\n":
            q += 1
    if q >= len(text) or text[q] != ")":
        return None
    return _MarkdownImageMatch(
        start=start,
        end=q + 1,
        destination_start=destination_start,
        destination_end=destination_end,
        destination=destination,
    )


def _rewrite_raw_html_images(segment: str, transform: Callable[[str], str | None]) -> str:
    def replace_tag(tag_match: re.Match) -> str:
        def replace_src(src_match: re.Match) -> str:
            value = src_match.group("quoted") if src_match.group("quoted") is not None else src_match.group("bare")
            replacement = transform(value)
            if replacement is None:
                return src_match.group(0)
            escaped = html_lib.escape(replacement, quote=True)
            quote_char = src_match.group("quote")
            if quote_char:
                return f"{src_match.group('prefix')}{quote_char}{escaped}{quote_char}"
            return f"{src_match.group('prefix')}{escaped}"

        return _RAW_IMG_SRC_RE.sub(replace_src, tag_match.group(0))

    return _RAW_IMG_TAG_RE.sub(replace_tag, segment)


def _rewrite_markdown_segment(segment: str, transform: Callable[[str], str | None]) -> str:
    parts: list[str] = []
    cursor = 0
    search_from = 0
    while True:
        start = segment.find("![", search_from)
        if start < 0:
            parts.append(segment[cursor:])
            break
        backslashes = 0
        probe = start - 1
        while probe >= 0 and segment[probe] == "\\":
            backslashes += 1
            probe -= 1
        if backslashes % 2:
            search_from = start + 2
            continue
        match = _find_markdown_image_match(segment, start)
        if match is None:
            search_from = start + 2
            continue
        replacement = transform(match.destination)
        if replacement is None:
            search_from = match.end
            continue
        parts.append(segment[cursor:match.destination_start])
        parts.append(replacement)
        cursor = match.destination_end
        search_from = match.end
    result = "".join(parts)
    return _rewrite_raw_html_images(result, transform)


def _rewrite_reference_images(content: str, transform: Callable[[str], str | None]) -> str:
    """Rewrite only definitions which Python-Markdown actually uses for images."""
    if "![" not in content or "]:" not in content:
        return content
    from markdown import markdown
    from markdown.blockprocessors import ReferenceProcessor

    # Probe a copy with a unique URL per definition. The parser resolves
    # labels, code examples and duplicate definitions just as it does on site.
    prefix = uuid.uuid4().hex
    slots = {}

    def mark(match):
        start, end = match.span(2)
        if match[2].startswith("<") and match[2].endswith(">"):
            start, end = start + 1, end - 1
        marker = f"{prefix}{start}"
        slots[marker] = (start, end)
        return content[match.start():start] + marker + content[end:match.end()]

    probe = ReferenceProcessor.RE.sub(mark, content)
    if not slots:
        return content
    html = markdown(probe, extensions=["fenced_code", "tables"])
    used = set(re.findall(rf'<img\b[^>]*\bsrc="({prefix}\d+)"', html))
    parts = []
    cursor = 0
    for marker, (start, end) in slots.items():
        if marker in used:
            url = transform(content[start:end])
            if url is not None:
                parts.extend((content[cursor:start], url))
                cursor = end
    parts.append(content[cursor:])
    return "".join(parts)


def _rewrite_markdown_images(content: str, transform: Callable[[str], str | None]) -> str:
    content = _rewrite_reference_images(content, transform)
    parts = _CODE_SPAN_RE.split(content)
    return "".join(
        part if index % 2 else _rewrite_markdown_segment(part, transform)
        for index, part in enumerate(parts)
    )


def _rewrite_image_references(
    content: str,
    resolver: _MarkdownImageResolver,
    url_for: Callable[[_MarkdownImageEntry], str],
) -> tuple[str, list[str]]:
    missing: list[str] = []

    def transform(raw_path: str) -> str | None:
        entry = resolver.resolve(raw_path)
        if entry is not None:
            return url_for(entry)
        if _image_path_variants(raw_path):
            missing.append(raw_path.strip())
        return None

    rewritten = _rewrite_markdown_images(content, transform)
    return rewritten, list(dict.fromkeys(missing))


def rewrite_markdown_media_urls(
    content: str,
    temp_dir: Path | None,
    images: list[Path],
    url_for: Callable[[Path], str],
    *,
    md_path: str = "",
) -> tuple[str, list[str]]:
    """Rewrite local image refs to caller-supplied URLs without copying files."""
    resolver = _MarkdownImageResolver(temp_dir, images, md_path)
    return _rewrite_image_references(content, resolver, lambda entry: url_for(entry.path))


def _make_image_copier(
    slug: str,
    copied_files: list[Path] | None = None,
    *,
    private: bool = False,
) -> Callable[[_MarkdownImageEntry], str]:
    """Build a lazy, concurrency-safe copier shared by one or more fields."""
    if private:
        media_dir = get_private_media_root() / "posts" / slug
    else:
        media_dir = Path(settings.MEDIA_ROOT) / "posts" / slug
    url_cache: dict[str, str] = {}

    def copy_and_url(entry: _MarkdownImageEntry) -> str:
        cache_key = str(entry.path)
        if cache_key in url_cache:
            return url_cache[cache_key]
        img_path = entry.path
        decoded_name = unquote(img_path.name)
        # URL-encoded ZIP names may decode to path separators. Only a basename
        # may ever be used below the per-post media directory.
        decoded_basename = Path(decoded_name.replace("\\", "/")).name
        safe_name = decoded_basename.replace(" ", "_") or "image.png"
        base_stem = Path(safe_name).stem
        base_suffix = Path(safe_name).suffix
        counter = 1
        copied_target: Path | None = None
        try:
            media_dir.mkdir(parents=True, exist_ok=True)
        except FileExistsError:
            # A concurrent request created the same directory between the
            # exists check and mkdir on platforms where that race is visible.
            pass

        while copied_target is None:
            candidate_name = safe_name if counter == 1 else f"{base_stem}_{counter - 1}{base_suffix}"
            target_path = media_dir / candidate_name
            try:
                # Reserve the final name atomically. A concurrent request for
                # the same slug must never share a cleanup-able destination.
                destination = target_path.open("xb")
            except FileExistsError:
                counter += 1
                continue

            if copied_files is not None:
                # Track the destination before writing so a partial copy is
                # also removed if validation/storage/DB later fails.
                copied_files.append(target_path)
            try:
                with destination, img_path.open("rb") as source:
                    shutil.copyfileobj(source, destination, length=1024 * 1024)
                try:
                    shutil.copystat(img_path, target_path)
                except OSError:
                    pass
            except Exception:
                target_path.unlink(missing_ok=True)
                if copied_files is not None and target_path in copied_files:
                    copied_files.remove(target_path)
                raise
            copied_target = target_path
            safe_name = candidate_name

        if private:
            media_url = draft_media_url(f"{DRAFT_PREFIX}posts/{slug}/{safe_name}")
        else:
            media_url = f"{settings.MEDIA_URL}posts/{slug}/{quote(safe_name)}"
        url_cache[cache_key] = media_url
        return media_url

    return copy_and_url


def rewrite_image_paths(
    content: str,
    slug: str,
    temp_dir: Path | None,
    images: list[Path],
    copied_files: list[Path] | None = None,
    *,
    md_path: str = "",
    private: bool = False,
) -> tuple[str, list[str]]:
    """Copy only referenced images into posts/<slug>/ (public or private) and rewrite refs."""
    resolver = _MarkdownImageResolver(temp_dir, images, md_path)
    copier = _make_image_copier(slug, copied_files, private=private)
    return _rewrite_image_references(content, resolver, copier)


def rewrite_markdown_fields(
    fields: dict[str, str],
    slug: str,
    temp_dir: Path | None,
    images: list[Path],
    copied_files: list[Path] | None = None,
    *,
    md_path: str = "",
    private: bool = False,
) -> tuple[dict[str, str], list[str]]:
    """Rewrite image refs across several Markdown fields with one copy cache."""
    resolver = _MarkdownImageResolver(temp_dir, images, md_path)
    copier = _make_image_copier(slug, copied_files, private=private)
    rewritten: dict[str, str] = {}
    missing: list[str] = []
    for name, text in fields.items():
        new_text, field_missing = _rewrite_image_references(text or "", resolver, copier)
        rewritten[name] = new_text
        missing.extend(field_missing)
    return rewritten, list(dict.fromkeys(missing))


# ---------------------------------------------------------------------------
# ZIP extraction
# ---------------------------------------------------------------------------
@dataclass
class ZipBudget:
    remaining_bytes: int = field(default_factory=lambda: MAX_ZIP_UNCOMPRESSED_SIZE)
    remaining_entries: int = field(default_factory=lambda: MAX_ZIP_ENTRIES)
    nested_archives: int = 0


def _consume_zip_budget(zf: zipfile.ZipFile, budget: ZipBudget) -> None:
    infos = zf.infolist()
    total_size = sum(max(0, info.file_size) for info in infos)
    if len(infos) > budget.remaining_entries:
        raise ValueError(f"ZIP 条目过多，最多允许 {MAX_ZIP_ENTRIES} 个（含嵌套包）")
    if total_size > budget.remaining_bytes:
        raise ValueError("ZIP 嵌套解压后的累计大小超过限制")
    budget.remaining_entries -= len(infos)
    budget.remaining_bytes -= total_size


def _extract_member(zf: zipfile.ZipFile, info: zipfile.ZipInfo, target: Path) -> None:
    mode = (info.external_attr >> 16) & 0o170000
    if mode == stat.S_IFLNK:
        raise ValueError(f"ZIP 不支持符号链接: {info.filename}")
    if info.flag_bits & 0x1:
        raise ValueError(f"ZIP 不支持加密文件: {info.filename}")
    target.parent.mkdir(parents=True, exist_ok=True)
    written = 0
    with zf.open(info, "r") as source, target.open("xb") as destination:
        while chunk := source.read(1024 * 1024):
            written += len(chunk)
            if written > info.file_size or written > MAX_VIDEO_SIZE:
                raise ValueError(f"ZIP 文件实际大小异常: {info.filename}")
            destination.write(chunk)


def extract_zip_safely(
    zip_file,
    extract_dir: Path,
    *,
    allow_videos: bool = False,
) -> tuple[Path | None, list[Path], list[str]]:
    """Extract one Markdown file and allow-listed media with a global ZIP budget."""
    md_file: Path | None = None
    images: list[Path] = []
    warnings: list[str] = []
    extract_dir.mkdir(parents=True, exist_ok=True)

    with zipfile.ZipFile(zip_file, "r") as zf:
        _consume_zip_budget(zf, ZipBudget())
        for info in zf.infolist():
            if info.is_dir():
                continue
            if _is_macos_metadata_path(info.filename):
                continue
            target_path = extract_dir / info.filename
            if not is_safe_path(extract_dir, target_path):
                warnings.append(f"跳过危险路径: {info.filename}")
                continue
            ext = Path(info.filename).suffix.lower().lstrip(".")
            allowed_media = ALLOWED_IMAGE_EXTENSIONS | (ALLOWED_VIDEO_EXTENSIONS if allow_videos else set())
            if ext not in {"md", *allowed_media}:
                warnings.append(f"不支持的文件类型已跳过: {info.filename}")
                continue
            limit = MAX_VIDEO_SIZE if ext in ALLOWED_VIDEO_EXTENSIONS else MAX_FILE_SIZE
            if info.file_size > limit:
                warnings.append(f"文件过大已跳过: {info.filename}")
                continue
            if ext == "md" and md_file is not None:
                warnings.append(f"多个 MD 文件，仅使用第一个: {info.filename}")
                continue
            _extract_member(zf, info, target_path)
            if ext == "md":
                md_file = target_path
            else:
                images.append(target_path)
    return md_file, images, warnings


# ---------------------------------------------------------------------------
# Upload file parsing (step 1 — metadata extraction)
# ---------------------------------------------------------------------------
def _extract_zip_into(
    zip_path: Path,
    dest: Path,
    warnings: list[str],
    *,
    allow_videos: bool,
    budget: ZipBudget,
) -> tuple[Path | None, list[Path]]:
    """Extract one archive while sharing entry/byte limits across nested ZIPs."""
    md_path: Path | None = None
    media: list[Path] = []
    dest.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(zip_path, "r") as zf:
        _consume_zip_budget(zf, budget)
        for info in zf.infolist():
            if info.is_dir():
                continue
            if _is_macos_metadata_path(info.filename):
                continue
            target_path = dest / info.filename
            if not is_safe_path(dest, target_path):
                warnings.append(f"跳过危险路径: {info.filename}")
                continue
            ext = Path(info.filename).suffix.lower().lstrip(".")
            allowed_media = ALLOWED_IMAGE_EXTENSIONS | (ALLOWED_VIDEO_EXTENSIONS if allow_videos else set())
            if ext not in {"md", *allowed_media}:
                if ext != "zip":
                    warnings.append(f"不支持的文件类型已跳过: {info.filename}")
                continue
            limit = MAX_VIDEO_SIZE if ext in ALLOWED_VIDEO_EXTENSIONS else MAX_FILE_SIZE
            if info.file_size > limit:
                warnings.append(f"文件过大已跳过: {info.filename}")
                continue
            if ext == "md" and md_path is not None:
                warnings.append(f"多个 MD 文件，仅使用第一个: {info.filename}")
                continue
            _extract_member(zf, info, target_path)
            if ext == "md":
                md_path = target_path
            else:
                media.append(target_path)
    return md_path, media


def _find_inner_zips(zip_path: Path) -> list[str]:
    """Return relative paths of .zip entries inside *zip_path* (Notion double-wrap)."""
    with zipfile.ZipFile(zip_path, "r") as zf:
        return [
            info.filename for info in zf.infolist()
            if not info.is_dir() and info.filename.lower().endswith(".zip")
        ]


def detect_project_upload_mode(uploaded_file) -> str:
    """Inspect the outer directory only. The selected importer validates and extracts once."""
    if not uploaded_file.name.lower().endswith(".zip"):
        return "markdown"  # The Markdown importer also rejects unsupported extensions.
    maximum = getattr(settings, "UPLOAD_MAX_ZIP_SIZE", MAX_ZIP_SIZE)
    if uploaded_file.size > maximum:
        raise ValueError(f"ZIP 文件过大，最多 {maximum // 1024 // 1024}MB")

    try:
        with zipfile.ZipFile(uploaded_file) as bundle:
            _consume_zip_budget(bundle, ZipBudget())
            extensions = {
                Path(info.filename).suffix.lower()
                for info in bundle.infolist()
                if not info.is_dir() and not _is_macos_metadata_path(info.filename)
            }
    except (zipfile.BadZipFile, zipfile.LargeZipFile, NotImplementedError, EOFError) as exc:
        raise ValueError("无效、损坏或不受支持的 ZIP 文件") from exc
    finally:
        uploaded_file.seek(0)

    if extensions & {".html", ".htm"}:
        if ".md" in extensions:
            raise ValueError("ZIP 同时包含 HTML 和 Markdown，请只保留一种正文格式后重新上传。")
        return "html"
    if extensions & {".md", ".zip"}:
        return "markdown"  # Includes existing nested Notion exports.
    raise ValueError("ZIP 中未找到项目正文，请加入 index.html 或 .md 文件。")


def parse_upload_file(uploaded_file, *, allow_videos: bool = False) -> dict[str, Any]:
    """Stage Markdown/ZIP with shared nested-archive limits and safe asset paths."""
    import tempfile

    filename = uploaded_file.name.lower()
    result: dict[str, Any] = {
        "warnings": [], "image_count": 0, "md_filename": "", "md_rel_path": "",
        "assets": [], "meta_series": "", "meta_series_order": "",
    }
    staging_dir: Path | None = None
    media: list[Path] = []

    try:
        if filename.endswith(".zip"):
            if uploaded_file.size > MAX_ZIP_SIZE:
                raise ValueError(f"ZIP 文件过大，最多 {MAX_ZIP_SIZE // 1024 // 1024}MB")
            staging_dir = Path(tempfile.mkdtemp(prefix="upload_"))
            source_dir = staging_dir / "_source"
            source_dir.mkdir()
            outer_zip = source_dir / "upload.zip"
            with outer_zip.open("xb") as stream:
                for chunk in uploaded_file.chunks():
                    stream.write(chunk)

            budget = ZipBudget()
            queue: list[tuple[Path, int]] = [(outer_zip, 0)]
            md_path = None
            nested_found = False
            while queue and md_path is None:
                zip_path, depth = queue.pop(0)
                dest = staging_dir / ("content" if depth == 0 else f"content-{uuid.uuid4().hex[:8]}")
                md_path, more_media = _extract_zip_into(
                    zip_path, dest, result["warnings"], allow_videos=allow_videos, budget=budget,
                )
                media.extend(more_media)
                if md_path is None and depth < 3:
                    with zipfile.ZipFile(zip_path, "r") as zf:
                        inner_infos = [
                            info for info in zf.infolist()
                            if not info.is_dir()
                            and info.filename.lower().endswith(".zip")
                            and not _is_macos_metadata_path(info.filename)
                        ]
                        for info in inner_infos:
                            if budget.nested_archives >= MAX_NESTED_ARCHIVES:
                                result["warnings"].append("嵌套 ZIP 数量超过限制，剩余压缩包未展开")
                                break
                            if info.file_size > MAX_ZIP_SIZE:
                                result["warnings"].append(f"嵌套 ZIP 过大已跳过: {info.filename}")
                                continue
                            nested_dir = staging_dir / "_nested"
                            nested_dir.mkdir(exist_ok=True)
                            inner_target = nested_dir / f"{uuid.uuid4().hex[:8]}-{Path(info.filename).name}"
                            with zf.open(info) as src, inner_target.open("xb") as dst:
                                remaining = MAX_ZIP_SIZE
                                while chunk := src.read(1024 * 1024):
                                    remaining -= len(chunk)
                                    if remaining < 0:
                                        raise ValueError(f"嵌套 ZIP 实际大小超过限制: {info.filename}")
                                    dst.write(chunk)
                            budget.nested_archives += 1
                            nested_found = True
                            queue.append((inner_target, depth + 1))

            if not md_path:
                raise ValueError("ZIP 文件中未找到 .md 文件")
            if nested_found:
                result["warnings"].append("检测到 Notion 多层嵌套 ZIP，已自动解开内层压缩包")
            text = normalize_markdown_text(md_path.read_text(encoding="utf-8"))
            result["md_filename"] = md_path.name
            result["md_rel_path"] = md_path.relative_to(staging_dir).as_posix()

        elif filename.endswith(".md"):
            if uploaded_file.size > MAX_FILE_SIZE:
                raise ValueError("Markdown 文件不能超过 10MB")
            text = normalize_markdown_text(uploaded_file.read().decode("utf-8"))
            result["md_filename"] = Path(uploaded_file.name).name
        else:
            raise ValueError("不支持的文件格式，请上传 .md 或 .zip 文件")

        if staging_dir:
            valid_media: list[Path] = []
            for asset in media:
                extension = asset.suffix.lower().lstrip(".")
                if extension in ALLOWED_IMAGE_EXTENSIONS:
                    try:
                        _verify_upload_image(asset, extension)
                    except ValueError as exc:
                        result["warnings"].append(str(exc))
                        asset.unlink(missing_ok=True)
                        continue
                valid_media.append(asset)
            media = valid_media

        result["staging_dir"] = str(staging_dir) if staging_dir else ""
        if staging_dir:
            for asset in media:
                extension = asset.suffix.lower().lstrip(".")
                kind = "video" if extension in ALLOWED_VIDEO_EXTENSIONS else "image"
                result["assets"].append({
                    "path": asset.relative_to(staging_dir).as_posix(),
                    "filename": asset.name,
                    "kind": kind,
                })
            result["image_count"] = sum(a["kind"] == "image" for a in result["assets"])

        meta, body, has_frontmatter = _split_front_matter(text)
        result["has_frontmatter"] = has_frontmatter
        if not has_frontmatter:
            result["warnings"].append("未检测到 YAML front matter")

        title = meta.get("title") or extract_title_from_markdown(body) or ""
        if not title and result["md_filename"]:
            title = clean_notion_filename(result["md_filename"])
        raw_category = str(meta.get("category") or "")
        category = {"tech": "engineering", "paper": "research"}.get(raw_category, raw_category)
        tags = meta.get("tags", [])
        tags_str = ", ".join(str(t) for t in tags) if isinstance(tags, list) else str(tags or "")
        result.update({
            "title": str(title or "Untitled"),
            "slug": str(meta.get("slug") or ""),
            "description": str(meta.get("description") or ""),
            "category": category,
            "tags": tags_str,
            "date": str(meta.get("date") or ""),
            "content": body.strip(),
            "project_status": str(meta.get("project_status") or "active"),
            "project_tech_stack": str(meta.get("project_tech_stack") or ""),
            "project_method": str(meta.get("project_method") or ""),
            "project_experiments": str(meta.get("project_experiments") or ""),
            "project_conclusion": str(meta.get("project_conclusion") or ""),
            "github_url": str(meta.get("github_url") or ""),
            "demo_url": str(meta.get("demo_url") or ""),
            "paper_url": str(meta.get("paper_url") or ""),
            "project_featured": str(meta.get("project_featured", "")).lower() in {"1", "true", "yes", "on"},
            "meta_series": str(meta.get("series") or "").strip(),
            "meta_series_order": str(meta.get("series_order") or "").strip(),
        })
        return result
    except ValueError:
        if staging_dir:
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise
    except (
        zipfile.BadZipFile, zipfile.LargeZipFile,
        NotImplementedError, RuntimeError, EOFError, zlib.error,
    ) as exc:
        if staging_dir:
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise ValueError("无效、损坏或不受支持的 ZIP 文件") from exc
    except Exception:
        if staging_dir:
            shutil.rmtree(staging_dir, ignore_errors=True)
        raise


# ---------------------------------------------------------------------------
# Post creation / update (step 2 — publish)
# ---------------------------------------------------------------------------
class ContentProcessError(ValueError):
    def __init__(self, message: str, field: str | None = None):
        super().__init__(message)
        self.field = field


def process_markdown_content(
    text: str,
    images: list[Path],
    temp_dir: Path | None,
    *,
    md_filename: str = "",
    md_path: str = "",
    front_matter_parsed: bool = False,
    overrides: dict[str, Any] | None = None,
    update_existing: bool = False,
    copied_files: list[Path] | None = None,
    private: bool | None = None,
) -> tuple[Post, bool, list[str]]:
    """Validate and save content without silently overwriting an existing slug.

    ``update_existing`` is explicit for import tools. Custom create workflows leave
    it false. File copies are tracked and removed if validation or the DB fails.
    """
    warnings: list[str] = []
    overrides = overrides or {}
    copied = copied_files if copied_files is not None else []
    copied_start = len(copied)

    def value(key, fallback=None):
        return overrides[key] if key in overrides else fallback

    try:
        text = normalize_markdown_text(text)
        if front_matter_parsed:
            # The upload form contains only the body. Leading horizontal
            # rules in it must not be interpreted as a second YAML header.
            meta, body = {}, text
        else:
            try:
                meta, body, has_frontmatter = _split_front_matter(text)
            except ValueError as exc:
                raise ContentProcessError(str(exc), "content") from exc
            if not has_frontmatter:
                warnings.append("未检测到 YAML front matter，已使用手动填写的元数据")

        title = str(value("title", meta.get("title")) or "").strip()
        if not title:
            title = extract_title_from_markdown(body)
        if not title and md_filename:
            title = clean_notion_filename(md_filename)
        if not title:
            raise ContentProcessError("标题不能为空", "title")

        raw_date = value("date", meta.get("date"))
        if isinstance(raw_date, datetime):
            date = raw_date
        elif raw_date:
            try:
                date = datetime.fromisoformat(str(raw_date))
            except (TypeError, ValueError) as exc:
                raise ContentProcessError("发布日期格式无效", "date") from exc
        else:
            date = timezone.now()
        if timezone.is_naive(date):
            date = timezone.make_aware(date)

        tags_value = value("tags", meta.get("tags", []))
        if isinstance(tags_value, list):
            tags_str = ", ".join(str(tag) for tag in tags_value)
        else:
            tags_str = str(tags_value or "").strip()
        raw_category = str(value("category", meta.get("category")) or "engineering")
        category = {"tech": "engineering", "paper": "research"}.get(raw_category, raw_category)
        if category not in dict(Post.CATEGORY_CHOICES):
            raise ContentProcessError("分类无效", "category")
        description = str(value("description", meta.get("description")) or "").strip()
        published = bool(value("published", True))
        use_private_media = (not published) if private is None else bool(private)

        project_values = {}
        if category == "projects":
            project_status = str(value("project_status", meta.get("project_status")) or "active")
            if project_status not in dict(Post.PROJECT_STATUS_CHOICES):
                raise ContentProcessError("项目状态无效", "project_status")
            project_values["project_status"] = project_status
            content_mode = str(value("project_content_mode", meta.get("project_content_mode")) or "structured")
            if content_mode not in dict(Post.PROJECT_CONTENT_MODE_CHOICES):
                raise ContentProcessError("项目正文模式无效", "content")
            project_values["project_content_mode"] = content_mode
            project_values["project_tech_stack"] = str(value("project_tech_stack", meta.get("project_tech_stack")) or "").strip()
            for field in ("project_method", "project_experiments", "project_conclusion"):
                project_values[field] = str(value(field, meta.get(field)) or "").strip()
            for field in ("github_url", "demo_url", "paper_url"):
                url = str(value(field, meta.get(field)) or "").strip()
                if url:
                    try:
                        validate_http_url(url)
                    except ValidationError as exc:
                        raise ContentProcessError("仅允许有效的 HTTP/HTTPS 地址", field) from exc
                    if field == "paper_url" and (url.rstrip("/") in {"https://arxiv.org", "http://arxiv.org"} or "your-paper-id" in url):
                        raise ContentProcessError("请填写具体论文地址，或留空", field)
                project_values[field] = url
            featured_value = value("project_featured", meta.get("project_featured", False))
            project_values["project_featured"] = featured_value if isinstance(featured_value, bool) else str(featured_value).lower() in {"1", "true", "yes", "on"}

        raw_slug = str(value("slug", meta.get("slug")) or "").strip()
        slug = slugify(raw_slug) if raw_slug else generate_unique_slug(title)
        if not slug:
            raise ContentProcessError("slug 需包含英文字母、数字或连字符", "slug")
        existing = Post.objects.filter(slug=slug).first()
        if existing and not update_existing:
            raise ContentProcessError(f"slug「{slug}」已被「{existing.title}」使用，请修改后再保存；不会覆盖已有内容", "slug")
        if existing and update_existing:
            was_project = existing.category == "projects"
            if was_project != (category == "projects"):
                raise ContentProcessError("文章与项目不能在导入更新时互相转换，请使用对应的新建流程。", "category")

        content = body.strip()
        if not content:
            raise ContentProcessError("正文不能为空", "content")
        content, missing = rewrite_image_paths(
            content, slug, temp_dir, images, copied, md_path=md_path, private=use_private_media,
        )
        if missing:
            warnings.append(f"以下图片引用未找到: {', '.join(missing)}")

        existing_by_hash = Post.objects.filter(content_hash=compute_content_hash(content)).exclude(slug=slug).first()
        if existing_by_hash:
            warnings.append(f"警告: 发现内容相同的文章「{existing_by_hash.title}」")

        with transaction.atomic():
            series_instance = None
            series_order = value("series_order", None)
            if "series" in overrides:
                series_instance = overrides["series"]
            elif "series_id" in overrides:
                series_id = str(overrides["series_id"] or "").strip()
                if series_id:
                    try:
                        series_instance = Series.objects.get(pk=int(series_id))
                    except (ValueError, Series.DoesNotExist) as exc:
                        raise ContentProcessError("所选系列不存在", "series_id") from exc
            elif meta.get("series"):
                series_name = str(meta["series"]).strip()
                series_slug = slugify(series_name) or generate_series_slug(series_name)
                series_instance, series_created = Series.objects.get_or_create(
                    slug=series_slug,
                    defaults={"title": series_name, "description": f"自动创建的系列：{series_name}"},
                )
                if series_created:
                    warnings.append(f"已自动创建系列「{series_name}」")
            if series_order in ("", None) and series_instance is not None and "series_order" not in overrides:
                series_order = meta.get("series_order")
            if series_order in ("", None):
                series_order = None
            else:
                try:
                    series_order = int(series_order)
                    if series_order < 1:
                        raise ValueError
                except (TypeError, ValueError) as exc:
                    raise ContentProcessError("系列内排序必须是大于 0 的整数", "series_order") from exc

            post = existing or Post(slug=slug)
            created = existing is None
            common_values = {
                "title": title, "description": description, "content": content,
                "date": date, "category": category, "published": published,
                "series": series_instance, "series_order": series_order,
            }
            # Consent to send text externally must come from the editor, never YAML.
            for key in ("source_language", "auto_translate"):
                if key in overrides:
                    common_values[key] = overrides[key]
            for field, field_value in common_values.items():
                setattr(post, field, field_value)
            # Non-project imports never erase project metadata during an explicit update.
            if category == "projects":
                for field, field_value in project_values.items():
                    setattr(post, field, field_value)
            try:
                post.full_clean()
                post.save()
                post.tags.set(parse_tags(tags_str))
            except ValidationError as exc:
                field = next(iter(exc.error_dict), None) if hasattr(exc, "error_dict") else None
                messages = exc.message_dict.get(field, []) if field else exc.messages
                raise ContentProcessError("；".join(messages) or "内容校验失败", field) from exc
            except IntegrityError as exc:
                field = "series_order" if "unique_series_order" in str(exc) else "slug"
                message = "该系列内排序已被占用" if field == "series_order" else "slug 已存在，请换一个"
                raise ContentProcessError(message, field) from exc
        return post, created, warnings
    except Exception:
        for path in copied[copied_start:]:
            try:
                path.unlink(missing_ok=True)
            except OSError:
                logger.warning("Could not clean copied upload file: %s", path)
        del copied[copied_start:]
        raise


# ---------------------------------------------------------------------------
# AI-assisted summary (DeepSeek, OpenAI-compatible API)
# ---------------------------------------------------------------------------
def _strip_markdown(text: str, max_chars: int = 6000) -> str:
    """Quick best-effort plaintext extraction, capped at *max_chars*."""
    t = re.sub(r"```[\s\S]*?```", " ", text)            # fenced code
    t = re.sub(r"!\[[^\]]*\]\([^)]+\)", " ", t)         # images
    t = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", t)      # links
    t = re.sub(r"`[^`]+`", " ", t)                       # inline code
    t = re.sub(r"^#{1,6}\s+", "", t, flags=re.MULTILINE) # heading markers
    t = re.sub(r"^\s*[-*+]\s+", "", t, flags=re.MULTILINE)  # bullets
    t = re.sub(r"[*_>#~]+", "", t)
    t = re.sub(r"\n{2,}", "\n\n", t).strip()
    if len(t) > max_chars:
        t = t[:max_chars]
    return t


def generate_summary(title: str, body: str, *, max_words: int = 30) -> str:
    """Generate ~``max_words`` English summary via DeepSeek chat API.

    Returns empty string if the API key is missing or the request fails.
    Honors ``DEEPSEEK_API_KEY`` / optional ``DEEPSEEK_API_BASE`` / ``DEEPSEEK_MODEL``.
    """
    api_key = (
        getattr(settings, "DEEPSEEK_API_KEY", None)
        or os.environ.get("DEEPSEEK_API_KEY")
        or ""
    ).strip()
    if not api_key:
        return ""

    api_base = (
        getattr(settings, "DEEPSEEK_API_BASE", None)
        or os.environ.get("DEEPSEEK_API_BASE")
        or "https://api.deepseek.com/v1"
    ).rstrip("/")
    model = (
        getattr(settings, "DEEPSEEK_MODEL", None)
        or os.environ.get("DEEPSEEK_MODEL")
        or "deepseek-chat"
    )

    plain = _strip_markdown(body)
    if not plain.strip():
        return ""

    system_prompt = (
        "You write concise, neutral English summaries for technical blog posts. "
        f"Reply with ONE single sentence of about {max_words} words. "
        "No quotes, no markdown, no leading 'This article' / 'In this post'. "
        "Just the summary itself."
    )
    user_prompt = f"Title: {title}\n\nContent:\n{plain}\n\nWrite the summary now."

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.4,
        "max_tokens": 160,
        "stream": False,
    }

    req = urllib.request.Request(
        f"{api_base}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=AI_REQUEST_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        logger.warning("DeepSeek summary call failed: %s", exc)
        return ""

    try:
        text = (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError):
        return ""
    # tidy up: drop wrapping quotes / trailing whitespace
    text = text.strip().strip('"').strip("'").strip()
    text = re.sub(r"\s+", " ", text)
    return text


def generate_tags(title: str, body: str, *, count: int = 3) -> list[str]:
    """Generate ~``count`` keyword tags via DeepSeek chat API.

    Returns a list of short, lowercase, hyphen-friendly tag strings. Empty list
    if the API key is missing, the request fails, or the model returns nothing
    usable. Honors the same env vars as :func:`generate_summary`.
    """
    api_key = (
        getattr(settings, "DEEPSEEK_API_KEY", None)
        or os.environ.get("DEEPSEEK_API_KEY")
        or ""
    ).strip()
    if not api_key:
        return []

    api_base = (
        getattr(settings, "DEEPSEEK_API_BASE", None)
        or os.environ.get("DEEPSEEK_API_BASE")
        or "https://api.deepseek.com/v1"
    ).rstrip("/")
    model = (
        getattr(settings, "DEEPSEEK_MODEL", None)
        or os.environ.get("DEEPSEEK_MODEL")
        or "deepseek-chat"
    )

    plain = _strip_markdown(body)
    if not plain.strip():
        return []

    system_prompt = (
        "You extract concise topical tags for technical blog posts. "
        f"Return EXACTLY {count} tags as a comma-separated list, no numbering, "
        "no explanations, no quotes. Each tag must be 1-3 lowercase words "
        "(letters, digits, hyphens or single spaces only — no punctuation). "
        "Prefer well-known technical keywords readers might search for."
    )
    user_prompt = (
        f"Title: {title}\n\nContent:\n{plain}\n\n"
        f"Output exactly {count} comma-separated tags now."
    )

    payload = {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_prompt},
        ],
        "temperature": 0.3,
        "max_tokens": 60,
        "stream": False,
    }

    req = urllib.request.Request(
        f"{api_base}/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=AI_REQUEST_TIMEOUT) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except Exception as exc:
        logger.warning("DeepSeek tag call failed: %s", exc)
        return []

    try:
        raw = (data["choices"][0]["message"]["content"] or "").strip()
    except (KeyError, IndexError, TypeError):
        return []

    parts = re.split(r"[,\n;]+", raw)
    tags: list[str] = []
    seen: set[str] = set()
    for raw_tag in parts:
        # Strip enumerators like "1.", "1)", "-", surrounding quotes/brackets.
        t = re.sub(r"^\s*(?:\d+[\.\)]\s*|[-*•·]\s*)", "", raw_tag).strip()
        t = t.strip(' "\'`*_[](){}<>—–')
        t = re.sub(r"\s+", " ", t).lower()
        # Allow only letters, digits, single hyphens/spaces.
        t = re.sub(r"[^a-z0-9\u4e00-\u9fff\- ]+", "", t).strip()
        if not t or len(t) > 32:
            continue
        if t in seen:
            continue
        seen.add(t)
        tags.append(t)
        if len(tags) >= count:
            break
    return tags

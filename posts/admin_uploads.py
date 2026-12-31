from __future__ import annotations

import json
import mimetypes
import os
import re
import shutil
import tempfile
import time
import uuid
from datetime import timedelta
from pathlib import Path
from urllib.parse import quote, unquote, urlencode, urlsplit

from django.conf import settings
from django.contrib import admin as django_admin
from django.contrib import messages
from django.core.exceptions import PermissionDenied, ValidationError
from django.core.files import File
from django.db import IntegrityError, connections, transaction
from django.db.models import Func, TextField, Value
from django.db.models.fields.json import KT
from django.http import FileResponse, Http404, HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import redirect, render
from django.urls import reverse
from django.utils import timezone
from django.utils.text import slugify
from PIL import Image
from taggit.utils import parse_tags

from .forms import ArticleEditorForm, HtmlProjectEditorForm, MarkdownProjectEditorForm, ProjectEditorForm
from .translation_jobs import on_publication
from .html_import import parse_html_project_upload, rewrite_html_asset_urls, sanitize_project_html
from .models import (
    Post,
    ProjectMedia,
    Series,
    UploadDraft,
    compute_content_hash,
    generate_series_slug,
    generate_unique_slug,
)
from .services import (
    ALLOWED_IMAGE_EXTENSIONS,
    ALLOWED_VIDEO_EXTENSIONS,
    ContentProcessError,
    _CODE_SPAN_RE as _MARKDOWN_CODE_RE,
    _MarkdownImageResolver,
    detect_project_upload_mode,
    is_safe_path,
    parse_upload_file,
    process_markdown_content,
    rewrite_image_paths,
    rewrite_markdown_fields,
    rewrite_markdown_media_urls,
    validate_uploaded_image,
)
from .storage import media_storage
from .utils import render_markdown_with_toc


ARTICLE_SESSION_KEY = "upload_preview"
PROJECT_SESSION_KEY = "project_upload_preview"

_ARTICLE_ASSET_ROUTE = "admin_upload_asset"
_PROJECT_ASSET_ROUTE = "admin_project_upload_asset"
_STAGING_PREFIXES = ("upload_", "project_")
_PREVIEW_MAX_CHARS = 100_000
_RAW_HTML_HREF_RE = re.compile(
    r'(?P<prefix>\bhref\s*=\s*)(?P<quote>["\'])(?P<dest>.*?)(?P=quote)',
    re.IGNORECASE | re.DOTALL,
)
_MARKDOWN_REFERENCE_RE = re.compile(
    r'(?m)^(?P<prefix>[ \t]{0,3}\[[^\]\n]+\]:[ \t]*)(?P<dest><[^>\n]+>|[^\s]+)'
)


def _require(request, permission):
    if not request.user.has_perm(permission):
        raise PermissionDenied


def _require_any_permission(request, *permissions):
    if not any(request.user.has_perm(permission) for permission in permissions):
        raise PermissionDenied


def _staging_dir(data, *, create=False, project=False):
    value = data.get("staging_dir", "")
    if value:
        path = Path(value).resolve()
        expected_parent = Path(tempfile.gettempdir()).resolve()
        if path.parent != expected_parent or not path.name.startswith(("upload_", "project_")):
            raise ValueError("暂存目录无效，请重新上传文件")
        if path.is_dir():
            return path
        if not create:
            return None
    if not create:
        return None
    path = Path(tempfile.mkdtemp(prefix="project_" if project else "upload_"))
    data["staging_dir"] = str(path)
    return path


def _temp_root() -> Path:
    return Path(tempfile.gettempdir()).resolve()


def _remove_staging_dir(value) -> None:
    """Delete one managed staging directory after validating its location."""
    if not value:
        return
    raw = Path(str(value))
    if raw.is_symlink():
        return
    try:
        path = raw.resolve()
    except OSError:
        return
    if (
        path.parent != _temp_root()
        or not path.name.startswith(_STAGING_PREFIXES)
        or not path.is_dir()
    ):
        return
    shutil.rmtree(path, ignore_errors=True)


def _touch_staging(data) -> None:
    """Refresh a draft's staging directory mtime so TTL cleanup leaves it alone."""
    if not isinstance(data, dict):
        return
    value = data.get("staging_dir", "")
    if not value:
        return
    path = Path(str(value))
    if path.is_symlink():
        return
    try:
        if path.is_dir():
            os.utime(path, None)
    except OSError:
        pass


def cleanup_upload_staging(*, ttl_hours=None, dry_run=False, base_dir=None, now=None):
    """Return (and unless dry-run, remove) expired ``upload_*``/``project_*`` dirs.

    TTL defaults to ``settings.UPLOAD_STAGING_TTL_HOURS`` (72h). ``base_dir`` and
    ``now`` exist so tests and maintenance commands can isolate the sweep.
    """
    if ttl_hours is None:
        ttl_hours = getattr(settings, "UPLOAD_STAGING_TTL_HOURS", 72)
    try:
        ttl_seconds = max(0.0, float(ttl_hours) * 3600)
    except (TypeError, ValueError):
        ttl_seconds = 72 * 3600
    reference = time.time() if now is None else float(now)
    root = Path(base_dir).resolve() if base_dir is not None else _temp_root()
    protected: set[Path] = set()
    for data in UploadDraft.objects.values_list("data", flat=True):
        if not isinstance(data, dict):
            continue
        value = data.get("staging_dir", "")
        if value:
            try:
                protected.add(Path(value).resolve())
            except OSError:
                continue
    try:
        entries = list(root.iterdir())
    except OSError:
        return []
    expired = []
    for entry in entries:
        if entry.is_symlink() or not entry.is_dir():
            continue
        if not entry.name.startswith(_STAGING_PREFIXES):
            continue
        try:
            if entry.resolve() in protected:
                continue
        except OSError:
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if mtime <= reference - ttl_seconds:
            expired.append(entry)
    expired.sort(key=lambda item: item.name)
    if dry_run:
        return expired
    removed = []
    for entry in expired:
        try:
            shutil.rmtree(entry)
        except OSError:
            continue
        removed.append(entry)
    return removed


def _project_media_limit() -> int:
    try:
        value = int(getattr(settings, "UPLOAD_MAX_PROJECT_MEDIA", 50))
    except (TypeError, ValueError):
        value = 50
    return max(1, value)


def _max_session_drafts() -> int:
    try:
        return max(1, int(getattr(settings, "UPLOAD_MAX_SESSION_DRAFTS", 8)))
    except (TypeError, ValueError):
        return 8


_DRAFT_KINDS = {
    ARTICLE_SESSION_KEY: UploadDraft.KIND_ARTICLE,
    PROJECT_SESSION_KEY: UploadDraft.KIND_PROJECT,
}


def _draft_kind(key):
    return _DRAFT_KINDS.get(key, UploadDraft.KIND_ARTICLE)


def _draft_title(data, key):
    title = str((data or {}).get("title") or "").strip()
    if not title:
        title = "空白项目" if key == PROJECT_SESSION_KEY else "空白文章"
    return title[:255]


def _persisted_tokens(request, key):
    values = request.session.get(key + "_persisted")
    return list(values) if isinstance(values, list) else []


def _remember_persisted_token(request, key, token):
    if not token:
        return
    values = _persisted_tokens(request, key)
    if token not in values:
        values.append(token)
        request.session[key + "_persisted"] = values
        request.session.modified = True


def _forget_persisted_token(request, key, token):
    values = _persisted_tokens(request, key)
    if token in values:
        values.remove(token)
        if values:
            request.session[key + "_persisted"] = values
        else:
            request.session.pop(key + "_persisted", None)
        request.session.modified = True


def _upload_draft_queryset(request, key):
    if not request.user.is_authenticated:
        return UploadDraft.objects.none()
    return UploadDraft.objects.filter(owner_id=request.user.pk, kind=_draft_kind(key))


def _data_from_upload_draft(row):
    data = dict(row.data) if isinstance(row.data, dict) else {}
    data["editor_token"] = row.token
    return data


def _ensure_upload_draft(request, key, data):
    """Ensure a DB row exists for a session draft (legacy compatibility)."""
    if not isinstance(data, dict) or not request.user.is_authenticated:
        return None
    token = str(data.get("editor_token") or "")
    if not token:
        return None
    kind = _draft_kind(key)
    existing = UploadDraft.objects.filter(token=token).first()
    if existing is not None:
        if existing.owner_id == request.user.pk and existing.kind == kind:
            _remember_persisted_token(request, key, token)
            return existing
        return None
    # A token that was persisted before but whose row is now gone was deleted
    # elsewhere: never resurrect it. Only truly legacy session-only drafts are
    # migrated lazily into the DB.
    if token in _persisted_tokens(request, key):
        return None
    try:
        row = UploadDraft.objects.create(
            token=token,
            owner_id=request.user.pk,
            kind=kind,
            title=_draft_title(data, key),
            data=data,
        )
    except IntegrityError:
        row = UploadDraft.objects.filter(
            token=token, owner_id=request.user.pk, kind=kind,
        ).first()
    if row is not None:
        _remember_persisted_token(request, key, token)
    return row


def _next_draft_revision(previous):
    # Consecutive saves can observe the same wall-clock tick. The conditional
    # UPDATE must always invalidate the version read by competing writers.
    return max(timezone.now(), previous + timedelta(microseconds=1))


def _persist_upload_draft(request, key, data, *, expected, updated_at):
    """Update an existing owner draft row; never recreate a saved/deleted draft."""
    if not isinstance(data, dict) or not request.user.is_authenticated:
        return 0
    token = str(data.get("editor_token") or "")
    if not token:
        return 0
    return _upload_draft_queryset(request, key).filter(
        token=token, updated_at=expected,
    ).update(
        title=_draft_title(data, key),
        data=data,
        updated_at=updated_at,
    )


def _renew_draft_session(request):
    # Keep long editing sessions alive, without serializing the full session
    # for every image and every live preview. Normal saves still renew it.
    now = int(time.time())
    interval = min(300, request.session.get_expiry_age() // 4)
    if request.session.modified or now - request.session.get("_draft_activity", 0) >= interval:
        request.session["_draft_activity"] = now


def _put_draft_in_session(request, key, data, *, make_current=False):
    token = str(data.get("editor_token") or "")
    if not token:
        return
    drafts = request.session.get(key + "_drafts")
    if not isinstance(drafts, dict):
        drafts = {}
    drafts.pop(token, None)
    drafts[token] = data
    request.session[key + "_drafts"] = drafts
    current = request.session.get(key)
    if make_current or not current or current.get("editor_token") == token:
        request.session[key] = data
    _renew_draft_session(request)


def _drafts(request, key):
    drafts = request.session.setdefault(key + "_drafts", {})
    current = request.session.get(key)
    if current:
        current.setdefault("editor_token", uuid.uuid4().hex)
        drafts[current["editor_token"]] = current
    return drafts


def _draft_row(request, key, token):
    """Use the owner's latest row even when a tab has a stale session copy."""
    if not token:
        return None
    if token not in _persisted_tokens(request, key):
        drafts = request.session.get(key + "_drafts")
        data = drafts.get(token) if isinstance(drafts, dict) else None
        if isinstance(data, dict) and not data.get("editor_token"):
            data = {**data, "editor_token": token}
        if not data:
            data = request.session.get(key)
        if isinstance(data, dict) and data.get("editor_token") == token:
            return _ensure_upload_draft(request, key, data)
    return _upload_draft_queryset(request, key).filter(token=token).first()


def _draft_for_token(request, key, token):
    row = _draft_row(request, key, token)
    if row is None:
        return None
    data = _data_from_upload_draft(row)
    if token not in _persisted_tokens(request, key):
        _remember_persisted_token(request, key, token)
        _put_draft_in_session(request, key, data)
    else:
        _renew_draft_session(request)
    return data


def draft_for_preview_token(request, token):
    """Resolve an AJAX preview token without changing the selected draft."""
    for key in (ARTICLE_SESSION_KEY, PROJECT_SESSION_KEY):
        data = _draft_for_token(request, key, token)
        if data is not None:
            _touch_staging(data)
            return key, data
    return None, None


def _new_draft(request, key, data):
    drafts = _drafts(request, key)
    token = data["editor_token"]
    drafts[token] = data
    request.session[key] = data
    request.session.modified = True
    _ensure_upload_draft(request, key, data)
    _renew_draft_session(request)
    _enforce_draft_limit(request, key, keep_tokens={token})
    _touch_staging(data)


def _load_draft(request, key):
    token = request.POST.get("editor_token") if request.method == "POST" else request.GET.get("draft")
    if request.method == "POST" and not token:
        return None
    # The form and URL must identify the same draft.
    if token and request.GET.get("draft") and request.GET["draft"] != token:
        return None
    current = request.session.get(key)
    if current and not current.get("editor_token"):
        current["editor_token"] = uuid.uuid4().hex
    if token:
        row = _draft_row(request, key, token)
    elif current:
        row = _draft_row(request, key, current["editor_token"])
    else:
        row = _upload_draft_queryset(request, key).order_by("-updated_at", "-id").first()
    if row is None:
        return None
    data = _data_from_upload_draft(row)
    _remember_persisted_token(request, key, row.token)
    drafts = request.session.get(key + "_drafts") or {}
    if request.method == "POST" or current != data or drafts.get(row.token) != data:
        _put_draft_in_session(request, key, data, make_current=True)
    else:
        _renew_draft_session(request)
    _touch_staging(data)
    # Opening another tab must not invalidate an unload save from this one.
    return data, row.updated_at


def _draft_url(route, data):
    return reverse(route) + "?" + urlencode({"draft": data["editor_token"]})


def _draft_redirect(route, data):
    return redirect(_draft_url(route, data))


def _saved_redirect(request, post, route, permissions):
    pk = post.pk
    if request.POST.get("action") == "translate" and request.user.has_perm(permissions[1]):
        if on_publication(post, translate_draft=True, request=request):
            return redirect("admin_post_translation", pk)
    if post.auto_translate and post.published:
        on_publication(post, request=request)
    if any(request.user.has_perm(permission) for permission in permissions):
        return redirect(route, pk)
    return redirect("admin:index")


def _expired_draft():
    return HttpResponse("此编辑页面已失效，未保存任何更改。请返回上传页面继续当前草稿；旧页面中的文字可先复制保留。", status=409)


def _discard_draft(request, key, token):
    if not token:
        return False
    drafts = request.session.get(key + "_drafts")
    if not isinstance(drafts, dict):
        drafts = {}
    current = request.session.get(key)
    data = None
    if token in drafts:
        data = drafts.get(token)
    elif isinstance(current, dict) and current.get("editor_token") == token:
        data = current
    row = _upload_draft_queryset(request, key).filter(token=token).first()
    if data is None and row is not None:
        data = _data_from_upload_draft(row)
    if data is None and row is None:
        return False
    staging = ""
    if isinstance(data, dict):
        staging = data.get("staging_dir", "")
    if not staging and row is not None and isinstance(row.data, dict):
        staging = row.data.get("staging_dir", "")
    if row is not None:
        row.delete()
    _remove_staging_dir(staging)
    drafts.pop(token, None)
    if (request.session.get(key) or {}).get("editor_token") == token:
        request.session.pop(key, None)
        if drafts:
            request.session[key] = next(reversed(drafts.values()))
    if drafts:
        request.session[key + "_drafts"] = drafts
    else:
        request.session.pop(key + "_drafts", None)
    _forget_persisted_token(request, key, token)
    request.session.modified = True
    return True


def _cleanup_session(request, key):
    # Only the draft selected by this request may be removed.
    _discard_draft(request, key, request.POST.get("editor_token", ""))


def _draft_summary_field(queryset, name):
    # SQLite's KT turns JSON null into the string "null". Extract these scalar
    # keys directly so a missing title falls back but a literal "null" survives.
    if connections[queryset.db].vendor == "sqlite":
        return Func("data", Value(f"$.{name}"), function="JSON_EXTRACT", output_field=TextField())
    return KT(f"data__{name}")


def _draft_summaries(request, key):
    if not request.user.is_authenticated:
        return []
    drafts = request.session.get(key + "_drafts")
    current = (request.session.get(key) or {}).get("editor_token")
    keep_tokens = set(drafts.keys()) if isinstance(drafts, dict) else set()
    if current:
        keep_tokens.add(current)
    # Project only display fields from the JSON payload, which can include the
    # entire article, HTML and media manifest. Reuse this ordered snapshot for eviction.
    queryset = _upload_draft_queryset(request, key)
    rows = list(
        queryset.only("token", "title", "updated_at")
        .annotate(
            draft_title=_draft_summary_field(queryset, "title"),
            draft_mode=_draft_summary_field(queryset, "mode"),
        )
        .order_by("-updated_at", "-id")
    )
    evicted = _enforce_draft_limit(request, key, keep_tokens=keep_tokens, rows=rows)
    current = (request.session.get(key) or {}).get("editor_token")
    route = "admin_upload_preview" if key == ARTICLE_SESSION_KEY else "admin_project_upload_preview"
    url = reverse(route)
    summaries = []
    for row in rows:
        if row.token in evicted:
            continue
        title = str(row.draft_title or "").strip() or row.title or _draft_title({}, key)
        summaries.append({
            "token": row.token,
            "title": title[:255],
            "url": url + "?" + urlencode({"draft": row.token}),
            "is_current": row.token == current,
            "mode": row.draft_mode or "",
            "updated_at": row.updated_at,
        })
    return summaries


def _enforce_draft_limit(request, key, keep_tokens=None, *, rows=None):
    """Delete the oldest DB drafts beyond the per-user/per-kind limit and clean staging."""
    if not request.user.is_authenticated:
        return set()
    limit = _max_session_drafts()
    if rows is None:
        rows = list(
            _upload_draft_queryset(request, key).only("token").order_by("-updated_at", "-id")
        )
    if len(rows) <= limit:
        return set()
    keep = {token for token in (keep_tokens or ()) if token}
    kept_tokens = set()
    for row in rows:
        if row.token in keep and len(kept_tokens) < limit:
            kept_tokens.add(row.token)
    for row in rows:
        if len(kept_tokens) >= limit:
            break
        kept_tokens.add(row.token)
    evicted = [row for row in rows if row.token not in kept_tokens]
    staging_values = []
    drafts = request.session.get(key + "_drafts")
    if not isinstance(drafts, dict):
        drafts = {}
    evicted_tokens = {row.token for row in evicted}
    # UploadDraft's post_delete receiver cleans the persisted staging directory.
    # The session may still reference a different one.
    for token in evicted_tokens:
        session_data = drafts.pop(token, None)
        if isinstance(session_data, dict) and session_data.get("staging_dir"):
            staging_values.append(session_data["staging_dir"])
    _upload_draft_queryset(request, key).filter(pk__in=[row.pk for row in evicted]).delete()

    if drafts:
        request.session[key + "_drafts"] = drafts
    else:
        request.session.pop(key + "_drafts", None)
    for token in evicted_tokens:
        _forget_persisted_token(request, key, token)
    current = request.session.get(key)
    if isinstance(current, dict) and current.get("editor_token") in evicted_tokens:
        request.session.pop(key, None)
        remaining = request.session.get(key + "_drafts") or {}
        if remaining:
            request.session[key] = next(reversed(remaining.values()))
    request.session.modified = True
    for value in dict.fromkeys(staging_values):
        _remove_staging_dir(value)
    return evicted_tokens


def _asset_path(data, relative_path):
    staging = _staging_dir(data)
    if not staging or not relative_path:
        raise ValueError("暂存素材不存在，请重新上传")
    path = staging / relative_path
    if not is_safe_path(staging, path) or not path.is_file():
        raise ValueError("暂存素材不存在，请重新上传")
    return path


def _draft_media_items(data):
    """Return deduplicated draft assets from both the import pool and media list."""
    entries = []
    seen: set[str] = set()
    for collection in ("assets", "project_media"):
        for item in data.get(collection) or []:
            if not isinstance(item, dict):
                continue
            relative = item.get("path")
            if not relative:
                continue
            try:
                absolute = _asset_path(data, relative)
            except (KeyError, ValueError, OSError):
                continue
            key = str(absolute)
            if key in seen:
                continue
            seen.add(key)
            kind = item.get("kind")
            if kind not in {"image", "video"}:
                suffix = Path(str(item.get("filename") or relative)).suffix.lower().lstrip(".")
                kind = "video" if suffix in ALLOWED_VIDEO_EXTENSIONS else "image"
            entries.append({"path": relative, "absolute": absolute, "kind": kind})
    return entries


def _content_images(data):
    return [entry["absolute"] for entry in _draft_media_items(data) if entry["kind"] == "image"]


def _asset_preview_url(key, token, relative_path):
    route = _ARTICLE_ASSET_ROUTE if key == ARTICLE_SESSION_KEY else _PROJECT_ASSET_ROUTE
    url = reverse(route, kwargs={"token": token, "asset_path": relative_path})
    # Django escapes URL paths, but leaves Markdown delimiters like ')' intact.
    return quote(url, safe="/%")


def _preview_media_context(data, key):
    """Return preview-only URLs for every image/video still present in a draft."""
    token = str(data.get("editor_token") or "")
    staging = _staging_dir(data)
    entries = _draft_media_items(data) if token else []
    url_by_abs = {}
    if staging and token:
        for entry in entries:
            url_by_abs[str(entry["absolute"])] = _asset_preview_url(key, token, entry["path"])
    images = [entry["absolute"] for entry in entries if entry["kind"] == "image"]
    videos = [entry["absolute"] for entry in entries if entry["kind"] == "video"]
    return staging, images, videos, url_by_abs


def _atomic_editor_config(data, key, sources):
    """Initial display sources + reverse URL map for the in-browser editor.

    The browser loads draft-relative images from the protected preview asset
    endpoint while the hidden textarea (and autosave payload) must keep the
    original relative Markdown paths. ``sources`` maps field names to raw
    Markdown; ``urlToPath`` lets the frontend reverse preview URLs on input.
    Fields whose display differs from their raw source are included.
    """
    _staging, _images, _videos, url_by_abs = _preview_media_context(data, key)
    url_to_path = {}
    for collection in ("assets", "project_media"):
        for item in data.get(collection) or []:
            if not isinstance(item, dict):
                continue
            path = str(item.get("path") or "")
            if not path:
                continue
            try:
                absolute = _asset_path(data, path)
            except (KeyError, ValueError, OSError):
                continue
            url = url_by_abs.get(str(absolute))
            if url:
                # This value goes back into a Markdown destination on every edit.
                url_to_path[url] = quote(path)
    display_sources = {}
    for name, text in (sources or {}).items():
        raw = str(text or "")
        display = _preview_markdown_content(raw, data, key)
        if display != raw:
            display_sources[name] = display
    return {"sources": display_sources, "urlToPath": url_to_path}


def _html_preview_url_map(data, key=PROJECT_SESSION_KEY):
    token = str(data.get("editor_token") or "")
    if not token:
        return {}
    urls_by_path = {}
    for entry in _draft_media_items(data):
        urls_by_path[entry["path"]] = _asset_preview_url(key, token, entry["path"])
    mapping = {}
    for collection in ("assets", "project_media"):
        for item in data.get(collection) or []:
            if not isinstance(item, dict):
                continue
            path = item.get("path")
            url = urls_by_path.get(path)
            if not url:
                continue
            mapping[path] = url
            src = item.get("src")
            if src:
                mapping[src] = url
    return mapping


def _looks_like_local_video_reference(raw_path):
    value = unquote(str(raw_path or "")).strip()
    if value.startswith("<") and value.endswith(">"):
        value = value[1:-1].strip()
    if not value or value.startswith("/") or "\\" in value:
        return False
    try:
        parsed = urlsplit(value)
    except ValueError:
        return False
    if parsed.scheme or parsed.netloc:
        return False
    return Path(parsed.path).suffix.lower().lstrip(".") in ALLOWED_VIDEO_EXTENSIONS


def _parse_markdown_link_destination(text, start):
    """Parse the destination in ``](...)``; return ``(start, end, raw)`` or None."""
    length = len(text)
    index = start
    while index < length and text[index] in " \t\n":
        index += 1
    if index >= length:
        return None
    if text[index] == "<":
        cursor = index + 1
        while cursor < length:
            char = text[cursor]
            if char == "\\":
                cursor += 2
                continue
            if char == ">":
                break
            if char == "\n":
                return None
            cursor += 1
        if cursor >= length or text[cursor] != ">":
            return None
        dest_start, dest_end = index + 1, cursor
        after = cursor + 1
    else:
        cursor = index
        depth = 0
        while cursor < length:
            char = text[cursor]
            if char == "\\":
                cursor += 2
                continue
            if char == "(":
                depth += 1
            elif char == ")":
                if depth == 0:
                    break
                depth -= 1
            elif char in " \t\n" and depth == 0:
                break
            cursor += 1
        if cursor <= index:
            return None
        dest_start, dest_end = index, cursor
        after = cursor
    tail = after
    while tail < length and text[tail] in " \t\n":
        tail += 1
    if tail < length and text[tail] in "\"'(":
        opener = text[tail]
        closer = {"\"": "\"", "'": "'", "(": ")"}[opener]
        tail += 1
        while tail < length:
            char = text[tail]
            if char == "\\":
                tail += 2
                continue
            if char == closer:
                tail += 1
                break
            tail += 1
        while tail < length and text[tail] in " \t\n":
            tail += 1
    if tail >= length or text[tail] != ")":
        return None
    return dest_start, dest_end, text[dest_start:dest_end]


def _rewrite_links_segment(segment, resolver, get_url, missing):
    replacements = []

    def collect(start, end, raw):
        entry = resolver.resolve(raw)
        url = get_url(str(entry.path)) if entry is not None else None
        if url is not None:
            replacements.append((start, end, url))
        elif missing is not None and _looks_like_local_video_reference(raw):
            missing.append(raw.strip())

    search = 0
    while True:
        index = segment.find("](", search)
        if index < 0:
            break
        parsed = _parse_markdown_link_destination(segment, index + 2)
        if parsed is None:
            search = index + 2
            continue
        dest_start, dest_end, raw = parsed
        collect(dest_start, dest_end, raw)
        search = dest_end + 1

    for match in _RAW_HTML_HREF_RE.finditer(segment):
        collect(match.start("dest"), match.end("dest"), match.group("dest"))

    for match in _MARKDOWN_REFERENCE_RE.finditer(segment):
        raw = match.group("dest")
        start, end = match.span("dest")
        if raw.startswith("<") and raw.endswith(">"):
            raw = raw[1:-1]
            start += 1
            end -= 1
        collect(start, end, raw)

    if not replacements:
        return segment
    replacements.sort(key=lambda item: item[0])
    parts = []
    cursor = 0
    for start, end, url in replacements:
        if start < cursor:
            continue
        parts.append(segment[cursor:start])
        parts.append(url)
        cursor = end
    parts.append(segment[cursor:])
    return "".join(parts)


def _rewrite_asset_links(content, resolver, get_url, missing=None):
    """Rewrite Markdown link/HTML href destinations found by an asset resolver."""
    if not content:
        return content
    parts = _MARKDOWN_CODE_RE.split(content)
    return "".join(
        part if index % 2 else _rewrite_links_segment(part, resolver, get_url, missing)
        for index, part in enumerate(parts)
    )


def _preview_markdown_content(content, data, key):
    """Map draft-local image refs and video links to session-protected asset URLs."""
    text = content or ""
    if not text or not data:
        return text
    staging, images, videos, url_by_abs = _preview_media_context(data, key)
    if not staging or not url_by_abs:
        return text
    md_path = str(data.get("md_rel_path") or "")
    if images:
        text, _ = rewrite_markdown_media_urls(
            text, staging, images,
            lambda path: url_by_abs[str(path)],
            md_path=md_path,
        )
    if videos:
        resolver = _MarkdownImageResolver(staging, videos, md_path)
        text = _rewrite_asset_links(text, resolver, url_by_abs.get)
    return text


def rewrite_preview_markdown(content, key, data):
    """Public wrapper used by the AJAX Markdown preview endpoint."""
    return _preview_markdown_content(content, data, key)


def _draft_asset_allowed_paths(data):
    allowed = set()
    for collection in ("assets", "project_media"):
        for item in data.get(collection) or []:
            if isinstance(item, dict) and item.get("path"):
                allowed.add(item["path"])
    cover = data.get("project_cover")
    if isinstance(cover, dict) and cover.get("path"):
        allowed.add(cover["path"])
    return allowed


def _normalize_draft_asset_urls(text, key, token):
    """Rewrite a draft's own preview asset URLs back to staging-relative paths.

    Protects against cross-editor copy/paste (e.g. copying an inline image from
    Overview into Method) where the destination editor does not hold the source
    preview_url -> path mapping.
    """
    value = str(text or "")
    if not value or not token:
        return value
    route = _ARTICLE_ASSET_ROUTE if key == ARTICLE_SESSION_KEY else _PROJECT_ASSET_ROUTE
    marker = "__ASSET_MARKER__"
    prefix = reverse(route, kwargs={"token": token, "asset_path": marker}).split(marker, 1)[0]
    if prefix not in value:
        return value
    pattern = re.compile(re.escape(prefix) + r'([^\s"\'<>()]+)')
    return pattern.sub(lambda match: match.group(1), value)


def _serve_draft_asset(request, key, token, asset_path):
    data = _draft_for_token(request, key, token)
    if data is None:
        raise Http404
    allowed = _draft_asset_allowed_paths(data)
    # Django already decoded the URL once. Prefer the literal ZIP entry if
    # both "a b.png" and "a%20b.png" exist.
    relative = asset_path if asset_path in allowed else unquote(asset_path)
    if relative not in allowed:
        raise Http404
    try:
        file_path = _asset_path(data, relative)
    except (KeyError, ValueError, OSError) as exc:
        raise Http404 from exc
    _touch_staging(data)
    content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
    response = FileResponse(file_path.open("rb"), content_type=content_type)
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


def admin_upload_asset(request, token, asset_path):
    _require(request, "posts.add_post")
    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(["GET", "HEAD"])
    return _serve_draft_asset(request, ARTICLE_SESSION_KEY, token, asset_path)


def admin_project_upload_asset(request, token, asset_path):
    _require(request, "posts.add_project")
    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(["GET", "HEAD"])
    return _serve_draft_asset(request, PROJECT_SESSION_KEY, token, asset_path)


def _write_upload(data, upload, folder, *, project=True):
    staging = _staging_dir(data, create=True, project=project)
    directory = staging / folder / uuid.uuid4().hex
    directory.mkdir(parents=True, exist_ok=True)
    filename = Path(upload.name).name
    target = directory / filename
    try:
        with target.open("xb") as stream:
            for chunk in upload.chunks():
                stream.write(chunk)
    except Exception:
        target.unlink(missing_ok=True)
        raise
    return target.relative_to(staging).as_posix(), filename


def _inline_image_alt(original_name):
    """A short safe alt text for an image inserted by the inline uploader."""
    stem = Path(str(original_name or "")).stem
    stem = re.sub(r"[\[\]\\|\r\n]+", " ", stem)
    stem = re.sub(r"\s+", " ", stem).strip()
    return (stem or "图片")[:120]


def _safe_inline_image_name(original_name, extension=""):
    """Collision-free enough display filename; the uuid folder is the real key."""
    path = Path(str(original_name or ""))
    resolved_ext = path.suffix.lower().lstrip(".") or str(extension or "").lower().lstrip(".")
    stem = slugify(path.stem)[:60].strip("-") or "image"
    return f"{stem}.{resolved_ext}" if resolved_ext else stem


def _validate_inline_image_upload(upload):
    """Validate a drag/paste image before it is written into a draft or media."""
    return validate_uploaded_image(upload, allow_content_type_extension=True)


def _inline_image_json(relative, original_name):
    return {
        "ok": True,
        "path": relative,
        "markdown": f"![{_inline_image_alt(original_name)}]({relative})",
        "filename": Path(str(original_name or "")).name,
    }


def _draft_inline_image_upload(request, key):
    """Store an uploaded image in a draft's staging assets and persist the draft."""
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "仅支持 POST 上传图片"}, status=405)
    token = str(request.POST.get("editor_token") or "").strip()
    row = _draft_row(request, key, token)
    if row is None:
        return JsonResponse({"ok": False, "error": "草稿不存在或已失效"}, status=404)
    data = _data_from_upload_draft(row)
    if key == PROJECT_SESSION_KEY and data.get("mode") == "project_html":
        return JsonResponse(
            {"ok": False, "error": "HTML 项目不支持插入 Markdown 图片"}, status=400,
        )
    upload = request.FILES.get("image")
    try:
        extension = _validate_inline_image_upload(upload)
        original_name = Path(str(upload.name or "")).name
        upload.name = _safe_inline_image_name(original_name, extension)
        relative, filename = _write_upload(
            data, upload, "inline", project=(key == PROJECT_SESSION_KEY),
        )
        staging = data["staging_dir"]
        saved = False
        for attempt in range(2):
            if attempt:
                # An autosave may have landed while the file was being written.
                # Append only our new asset to the latest draft in the same directory.
                row = _draft_row(request, key, token)
                if row is None or row.data.get("staging_dir") not in ("", None, staging):
                    break
                data = _data_from_upload_draft(row)
                data["staging_dir"] = staging
            data.setdefault("assets", []).append({
                "path": relative, "filename": filename, "kind": "image",
            })
            data["image_count"] = sum(
                1 for asset in data["assets"]
                if isinstance(asset, dict) and asset.get("kind") == "image"
            )
            revision = _next_draft_revision(row.updated_at)
            saved = _persist_upload_draft(request, key, data, expected=row.updated_at, updated_at=revision)
            if saved:
                break
        if not saved:
            _remove_draft_asset(data, relative)
            return JsonResponse(
                {"ok": False, "error": "草稿已更新或失效，请重试上传"}, status=409,
            )
        _remember_persisted_token(request, key, token)
        _put_draft_in_session(request, key, data)
        _touch_staging(data)
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    except OSError as exc:
        return JsonResponse({"ok": False, "error": f"图片保存失败: {exc}"}, status=500)
    payload = _inline_image_json(relative, original_name)
    preview_url = _asset_preview_url(key, str(data.get("editor_token") or ""), relative)
    preview_alt = _inline_image_alt(original_name)
    payload.update({
        "preview_url": preview_url,
        "preview_markdown": f"![{preview_alt}]({preview_url})",
        "previous_revision": row.updated_at.isoformat(),
        "updated_at": revision.isoformat(),
    })
    return JsonResponse(payload)


def _staged_media_metadata(data, relative_path, kind):
    """Read width, height, and file_size for a staged asset when available."""
    meta = {"width": 0, "height": 0, "file_size": 0}
    try:
        path = _asset_path(data, relative_path)
    except (KeyError, ValueError, OSError):
        return meta
    try:
        meta["file_size"] = int(path.stat().st_size)
    except OSError:
        pass
    if kind == "image":
        try:
            with Image.open(path) as image:
                meta["width"], meta["height"] = (int(v) for v in image.size)
        except Exception:
            pass
    return meta


def _media_item(
    relative_path,
    filename,
    kind,
    *,
    section=None,
    group="",
    include=True,
    order=0,
    width=0,
    height=0,
    file_size=0,
):
    return {
        "id": uuid.uuid4().hex,
        "path": relative_path,
        "filename": filename,
        "kind": kind,
        "section": section or ("results" if kind == "video" else "gallery"),
        "title": Path(filename).stem.replace("_", " ").strip() or "Project media",
        "description": "",
        "group_name": group,
        "order": order,
        "include": include,
        "width": int(width or 0),
        "height": int(height or 0),
        "file_size": int(file_size or 0),
        "errors": [],
    }


def _check_imported_project_media(parsed):
    limit = _project_media_limit()
    count = max(len(parsed.get("assets") or []), len(parsed.get("project_media") or []))
    if count > limit:
        _remove_staging_dir(parsed.get("staging_dir", ""))
        raise ValueError(f"媒体文件过多，最多允许 {limit} 个")


def _base_context(request, title):
    context = django_admin.site.each_context(request)
    context.update({"title": title, "content_title": title})
    return context


def _sync_fields(data, fields, request):
    for field in fields:
        data[field] = request.POST.get(field, "").strip()
    data["project_featured"] = "project_featured" in request.POST
    data["source_language"] = request.POST.get("source_language", "")
    data["auto_translate"] = "auto_translate" in request.POST
    request.session.modified = True


def _sync_project_series(data, request):
    if "meta_series" in request.POST:
        data["meta_series"] = request.POST.get("meta_series", "").strip()
    if "meta_series_order" in request.POST:
        data["meta_series_order"] = request.POST.get("meta_series_order", "").strip()
    data.setdefault("meta_series", "")
    data.setdefault("meta_series_order", "")
    request.session.modified = True


def _sync_media(data, request):
    for item in data.get("project_media", []):
        prefix = f"media_{item['id']}_"
        for field in ("title", "description", "group_name", "section", "order"):
            if prefix + field in request.POST:
                item[field] = request.POST[prefix + field].strip()
        item["include"] = prefix + "include" in request.POST
        item["errors"] = []
    request.session.modified = True


def _validate_media(data):
    valid = True
    sections = dict(ProjectMedia.SECTION_CHOICES)
    for item in data.get("project_media", []):
        errors = []
        if item.get("include"):
            if not item.get("title"):
                errors.append("素材标题不能为空。")
            if len(item.get("title", "")) > 200:
                errors.append("素材标题不能超过 200 字符。")
            if item.get("section") not in sections:
                errors.append("展示分组无效。")
            if item.get("section") in {"method", "framework"} and item.get("kind") != "image":
                errors.append("方法图与框架图只能使用图片。")
            if len(item.get("group_name", "")) > 120:
                errors.append("数据集 / 实验组不能超过 120 字符。")
            if len(item.get("description", "")) > 2000:
                errors.append("补充说明不能超过 2000 字符。")
            try:
                item["order"] = int(item.get("order") or 0)
                if item["order"] < 0 or item["order"] > 999999:
                    raise ValueError
            except (TypeError, ValueError):
                errors.append("排序必须是 0–999999 的整数。")
        item["errors"] = errors
        valid = valid and not errors
    return valid


_AUTOSAVE_ARTICLE_FIELDS = (
    "title", "slug", "description", "category", "tags", "date", "content", "series_order",
)
_AUTOSAVE_HTML_FIELDS = (
    "title", "slug", "description", "tags", "date", "project_status",
    "project_tech_stack", "github_url", "demo_url", "paper_url",
)
_AUTOSAVE_MARKDOWN_PROJECT_FIELDS = (*_AUTOSAVE_HTML_FIELDS, "content", "series_order")
_AUTOSAVE_STRUCTURED_FIELDS = (
    "title", "slug", "description", "tags", "date", "content", "project_method",
    "project_experiments", "project_conclusion", "project_status",
    "project_tech_stack", "github_url", "demo_url", "paper_url",
)


_MEDIA_FIELDS = ("title", "description", "group_name", "section", "order", "include")
_CHECKBOX_FIELDS = ("project_featured", "include", "auto_translate")
_MARKDOWN_FIELDS = ("content", "project_method", "project_experiments", "project_conclusion")


def _draft_fields(data, key):
    if key == ARTICLE_SESSION_KEY:
        return _AUTOSAVE_ARTICLE_FIELDS
    if data.get("mode") == "project_html":
        return _AUTOSAVE_HTML_FIELDS
    if data.get("project_content_mode") == "markdown":
        return _AUTOSAVE_MARKDOWN_PROJECT_FIELDS
    return _AUTOSAVE_STRUCTURED_FIELDS


def _autosave_targets(data, key, *, include_media=True):
    """Map editable form names to their locations in the current draft only."""
    fields = _draft_fields(data, key)
    targets = {field: (data, field) for field in (*fields, "source_language", "auto_translate")}
    if key == PROJECT_SESSION_KEY:
        targets["project_featured"] = (data, "project_featured")
    if fields in (_AUTOSAVE_ARTICLE_FIELDS, _AUTOSAVE_MARKDOWN_PROJECT_FIELDS):
        targets["series"] = (data, "series")
    if fields == _AUTOSAVE_STRUCTURED_FIELDS:
        targets.update({name: (data, name) for name in ("meta_series", "meta_series_order")})
    if include_media and fields == _AUTOSAVE_STRUCTURED_FIELDS:
        for item in data.get("project_media", []):
            for field in _MEDIA_FIELDS:
                targets[f"media_{item['id']}_{field}"] = (item, field)
    return targets


def _autosave_value(container, field):
    value = container.get(field)
    if field in _CHECKBOX_FIELDS:
        return "1" if value else "0"
    return "" if value is None else str(value).strip().replace("\r\n", "\n").replace("\r", "\n")


def _autosave_patch(request, key, row, data, media_names):
    """Check the submitted revision before applying a sparse, explicit patch."""
    targets = _autosave_targets(data, key, include_media=bool(media_names))
    names = targets.keys() & request.POST.keys()
    # Removed media cannot be silently acknowledged as saved.
    if media_names - targets.keys():
        return JsonResponse({"ok": False, "error": "暂存素材已变更，请核对草稿"}, status=409)
    if request.POST["_autosave_revision"] != row.updated_at.isoformat():
        # Only expose fields involved in this edit, never the staging path,
        # other metadata or the full Markdown for a title-only change.
        current = {name: _autosave_value(*targets[name]) for name in names}
        # An unload beacon cannot negotiate a retry. If a pending request
        # landed first, its exact field values can serve as the new baseline.
        try:
            previous = json.loads(request.POST.get("_autosave_previous", "null"))
        except ValueError:
            previous = None
        if not isinstance(previous, dict) or previous != current:
            return JsonResponse({
                "ok": False, "updated_at": row.updated_at.isoformat(), "values": current,
                "error": "草稿已更新，请核对更改",
            }, status=409)

    for name in names:
        container, field = targets[name]
        value = request.POST[name].strip()
        if field in _CHECKBOX_FIELDS:
            value = value != "0"
        elif field in _MARKDOWN_FIELDS:
            value = _normalize_draft_asset_urls(value, key, row.token)
        container[field] = value
        if container is not data:
            container["errors"] = []
    return None


def _legacy_autosave(request, key, data):
    # Older pages send successful controls only. Missing checkboxes mean
    # "off" for a full form, but "leave untouched" for a partial request.
    fields = _draft_fields(data, key)
    full = request.POST.get("_autosave_full") == "1" or all(name in request.POST for name in fields)
    for name, (container, field) in _autosave_targets(data, key).items():
        if field in _CHECKBOX_FIELDS:
            if full or name in request.POST or name + "_present" in request.POST:
                container[field] = name in request.POST
        elif name in request.POST or (full and name in fields):
            value = request.POST.get(name, "")
            if field != "series":
                value = value.strip()
            if field in _MARKDOWN_FIELDS:
                value = _normalize_draft_asset_urls(value, key, data["editor_token"])
            container[field] = value
    if fields == _AUTOSAVE_STRUCTURED_FIELDS:
        for item in data.get("project_media", []):
            item["errors"] = []


def _autosave_json(data, key, now, *, rebased):
    return JsonResponse({
        "ok": True,
        "saved_at": timezone.localtime(now).strftime("%H:%M:%S"),
        "updated_at": now.isoformat(),
        "rebased": rebased,
        "title": _draft_title(data, key),
        "editor_token": data.get("editor_token", ""),
    })


def _find_project_series(name):
    name = str(name or "").strip()
    if not name:
        return None
    existing = Series.objects.filter(title=name).order_by("pk").first()
    if existing is not None:
        return existing
    base = slugify(name)
    if base:
        base = base[:50].rstrip("-")
        if base:
            existing = Series.objects.filter(slug=base).first()
            if existing is not None:
                return existing
    return None


def _resolve_project_series(name):
    existing = _find_project_series(name)
    if existing is not None:
        return existing, False
    base = slugify(name)
    candidate = base[:50].rstrip("-") if base else ""
    if not candidate:
        candidate = generate_series_slug(name)
    return Series.objects.get_or_create(
        slug=candidate,
        defaults={
            "title": str(name).strip(),
            "description": f"自动创建的系列：{str(name).strip()}",
        },
    )


def _clean_project_series_fields(data):
    name = str(data.get("meta_series") or "").strip()
    raw_order = str(data.get("meta_series_order") or "").strip()
    if raw_order and not name:
        return "", None, "设置系列内排序前，请先填写系列名称。"
    if not name:
        return "", None, None
    if not raw_order:
        return name, None, None
    try:
        order = int(raw_order)
        if order < 1:
            raise ValueError
    except (TypeError, ValueError):
        return "", None, "系列内排序必须是大于 0 的整数。"
    return name, order, None


def _describe_project_series(data):
    name = str(data.get("meta_series") or "").strip()
    if not name:
        return None
    order_raw = str(data.get("meta_series_order") or "").strip()
    existing = _find_project_series(name)
    order_taken = False
    if existing is not None and order_raw:
        try:
            order_value = int(order_raw)
        except (TypeError, ValueError):
            order_value = 0
        if order_value > 0:
            order_taken = Post.objects.filter(series=existing, series_order=order_value).exists()
    return {
        "name": name,
        "order": order_raw,
        "existing": existing,
        "order_taken": order_taken,
    }


def _remove_draft_asset(data, path):
    try:
        _asset_path(data, path).unlink(missing_ok=True)
    except (KeyError, ValueError, OSError):
        pass


def _stage_cover(data, upload, removed_paths=None):
    relative, filename = _write_upload(data, upload, "project_cover")
    previous = data.get("project_cover")
    data["project_cover"] = {"path": relative, "filename": filename}
    referenced = {item.get("path") for item in data.get("project_media", [])}
    referenced.update(item.get("path") for item in data.get("assets", []))
    if previous and previous.get("path") != relative and previous.get("path") not in referenced:
        if removed_paths is None:
            _remove_draft_asset(data, previous["path"])
        else:
            removed_paths.append(previous["path"])


def _stage_new_media(data, uploads, section, group):
    limit = _project_media_limit()
    if len(data.get("project_media", [])) + len(uploads) > limit:
        raise ValueError(f"每个项目最多暂存 {limit} 个媒体文件")
    new_items = []
    try:
        for upload in uploads:
            relative, filename = _write_upload(data, upload, "project_media")
            extension = Path(filename).suffix.lower().lstrip(".")
            kind = "video" if extension in ALLOWED_VIDEO_EXTENSIONS else "image"
            meta = _staged_media_metadata(data, relative, kind)
            item = _media_item(
                relative, filename, kind,
                section=section or None, group=group,
                order=len(data["project_media"]) + len(new_items) + 1,
                **meta,
            )
            data["project_media"].append(item)
            new_items.append(item)
    except Exception:
        for item in new_items:
            data["project_media"].remove(item)
            try:
                _asset_path(data, item["path"]).unlink(missing_ok=True)
            except (ValueError, OSError):
                pass
        raise


def _persist_media(data, item, post, storage_names):
    with _asset_path(data, item["path"]).open("rb") as stream:
        media = ProjectMedia(
            project=post, file=File(stream, name=item["filename"]), kind=item["kind"],
            section=item["section"], title=item["title"], description=item.get("description", ""),
            group_name=item.get("group_name", ""), order=item.get("order") or 0,
            width=item.get("width") or 0, height=item.get("height") or 0,
            file_size=item.get("file_size") or 0,
        )
        media.full_clean()
        # Persist the exact file first so a later DB failure can remove it.
        media.file.save(Path(item["filename"]).name, media.file.file, save=False)
        storage_names.append(media.file.name)
        media.save()
        return media


def _render_project_editor(request, data, form, *, status=200):
    context = _base_context(request, "HTML 项目预览" if data.get("mode") == "project_html" else "项目预览与编辑")
    context["can_translate"] = request.user.has_perm("posts.change_project")
    token = str(data.get("editor_token") or "")
    media_items = []
    for item in data.get("project_media", []):
        entry = dict(item)
        if not entry.get("file_size") or (entry.get("kind") == "image" and not entry.get("width")):
            meta = _staged_media_metadata(data, entry.get("path", ""), entry.get("kind", "image"))
            if meta["file_size"]:
                entry["file_size"] = meta["file_size"]
            if meta["width"] and meta["height"]:
                entry["width"] = meta["width"]
                entry["height"] = meta["height"]
        if token and entry.get("path"):
            try:
                _asset_path(data, entry["path"])
                entry["preview_url"] = _asset_preview_url(PROJECT_SESSION_KEY, token, entry["path"])
            except (KeyError, ValueError, OSError):
                entry["preview_url"] = ""
        else:
            entry["preview_url"] = ""
        media_items.append(entry)
    cover_preview_url = ""
    cover_data = data.get("project_cover")
    if token and isinstance(cover_data, dict) and cover_data.get("path"):
        try:
            _asset_path(data, cover_data["path"])
            cover_preview_url = _asset_preview_url(PROJECT_SESSION_KEY, token, cover_data["path"])
        except (KeyError, ValueError, OSError):
            cover_preview_url = ""
    context.update({
        "data": data,
        "form": form,
        "media_items": media_items,
        "cover_preview_url": cover_preview_url,
        "is_blank_mode": data.get("mode") == "project_blank",
        "status_choices": Post.PROJECT_STATUS_CHOICES,
    })
    if data.get("mode") == "project_html":
        context["html_preview"] = rewrite_html_asset_urls(
            data.get("content", ""), _html_preview_url_map(data),
        )
        return render(request, "admin/project_html_preview.html", context, status=status)

    context["series_plan"] = _describe_project_series(data)

    def field_text(name):
        return ((form[name].value() or "") if form.is_bound else data.get(name, ""))[:100_000]

    for field, key in (("content", "preview_html"), ("project_method", "method_preview_html"), ("project_experiments", "experiments_preview_html"), ("project_conclusion", "conclusion_preview_html")):
        context[key] = render_markdown_with_toc(
            _preview_markdown_content(field_text(field), data, PROJECT_SESSION_KEY)
        )[0]
    editor_sources = {
        field: ((form[field].value() or "") if form.is_bound else data.get(field, ""))
        for field in (
            "content", "project_method", "project_experiments", "project_conclusion",
        )
    }
    context["atomic_editor_config"] = _atomic_editor_config(
        data, PROJECT_SESSION_KEY, editor_sources,
    )
    return render(request, "admin/project_upload_preview.html", context, status=status)


def _init_markdown_series(parsed):
    """Both Markdown editors select a series by id, while YAML supplies a title."""
    parsed.update({"series": None, "series_order": ""})
    name = str(parsed.get("meta_series") or "").strip()
    if name:
        series, _ = _resolve_project_series(name)
        parsed["series"] = series.pk
        parsed["series_order"] = str(parsed.get("meta_series_order") or "").strip()


def admin_upload(request):
    _require(request, "posts.add_post")
    error = None
    if request.method == "POST" and request.POST.get("action") == "delete_draft":
        if _discard_draft(request, ARTICLE_SESSION_KEY, request.POST.get("editor_token", "")):
            messages.success(request, "已删除该草稿及其暂存文件。")
        else:
            messages.info(request, "该草稿已不存在。")
        return redirect("admin_upload")
    if request.method == "POST":
        uploaded = request.FILES.get("upload_file")
        if not uploaded:
            error = "请选择要上传的 Markdown 或 ZIP 文件。"
        else:
            try:
                parsed = parse_upload_file(uploaded)
                parsed.update({"mode": "upload", "editor_token": uuid.uuid4().hex})
                _init_markdown_series(parsed)
                _new_draft(request, ARTICLE_SESSION_KEY, parsed)
                return _draft_redirect("admin_upload_preview", parsed)
            except (ValueError, OSError, UnicodeError) as exc:
                error = f"处理文件失败：{exc}"
    session_drafts = _draft_summaries(request, ARTICLE_SESSION_KEY)
    context = _base_context(request, "上传文章")
    context.update({
        "error": error,
        "session_drafts": session_drafts,
    })
    return render(request, "admin/upload.html", context, status=400 if error else 200)


def admin_upload_blank(request):
    _require(request, "posts.add_post")
    data = {
        "title": "", "slug": "", "description": "", "category": "engineering",
        "tags": "", "date": "", "content": "", "image_count": 0, "assets": [],
        "staging_dir": "", "md_filename": "", "has_frontmatter": False,
        "warnings": [], "series": None, "series_order": "", "mode": "blank",
        "editor_token": uuid.uuid4().hex,
    }
    _new_draft(request, ARTICLE_SESSION_KEY, data)
    return _draft_redirect("admin_upload_preview", data)


def _draft_conflict(request, key, data):
    # A normal form submission navigates away from the editor. Keep the user's
    # text available for recovery without rendering any submitted HTML.
    parts = ["草稿已在其他页面更新，本次操作未执行。请先复制需要保留的内容，再重新打开草稿核对。"]
    for name in _autosave_targets(data, key):
        if name in request.POST:
            parts.append(f"{name}\n{request.POST[name]}")
    return HttpResponse("\n\n".join(parts), content_type="text/plain; charset=utf-8", status=409)


def _edit_draft(request, key, editor):
    loaded = _load_draft(request, key)
    if loaded is None:
        if request.method == "POST" or request.GET.get("draft"):
            return _expired_draft()
        return editor(request, None)
    data, expected = loaded
    request.autosave_revision = expected.isoformat()
    if request.method != "POST":
        return editor(request, data)

    # Older forms predate the hidden revision. Always guard the interval
    # between loading the row and publishing, including for those forms.
    if request.POST.get("_draft_revision", request.autosave_revision) != request.autosave_revision:
        return _draft_conflict(request, key, data)
    token = data["editor_token"]
    revision = _next_draft_revision(expected)
    request._removed_draft_assets = []
    with transaction.atomic():
        # Claim the exact snapshot before changing media or creating a Post.
        # Successful publication deletes the draft instead of writing it back.
        snapshot = _upload_draft_queryset(request, key).filter(token=token, updated_at=expected)
        if not snapshot.update(updated_at=revision):
            return _draft_conflict(request, key, data)
        request.autosave_revision = revision.isoformat()
        response = editor(request, data)
        if token in (request.session.get(key + "_drafts") or {}):
            _persist_upload_draft(request, key, data, expected=revision, updated_at=revision)
    for path in request._removed_draft_assets:
        _remove_draft_asset(data, path)
    return response


def admin_upload_preview(request):
    _require(request, "posts.add_post")
    return _edit_draft(request, ARTICLE_SESSION_KEY, _markdown_editor)


def _save_markdown_body(data, overrides, *, project):
    """Use the article pipeline for both editors, including private draft media."""
    staging = _staging_dir(data)
    md_path = data.get("md_rel_path", "")
    videos = {}
    if project:
        overrides.update(category="projects", project_content_mode="markdown",
                         project_method="", project_experiments="", project_conclusion="")
        videos = {
            str(_asset_path(data, asset["path"])): asset
            for asset in data.get("assets", []) if asset["kind"] == "video"
        }

    copied_files = []
    storage_names = []
    try:
        with transaction.atomic():
            post, _, warnings = process_markdown_content(
                overrides["content"], _content_images(data), staging,
                md_filename=data.get("md_filename", ""), md_path=md_path,
                front_matter_parsed=data.get("has_frontmatter", False),
                overrides=overrides, private=not overrides["published"], copied_files=copied_files,
            )
            if videos:
                # Like images, copy only assets actually referenced outside code blocks.
                resolver = _MarkdownImageResolver(staging, [Path(path) for path in videos], md_path)
                urls = {}

                def video_url(path):
                    if path not in urls:
                        asset = videos[path]
                        item = _media_item(asset["path"], asset["filename"], "video", order=len(urls) + 1)
                        urls[path] = _persist_media(data, item, post, storage_names).file.url
                    return urls[path]

                missing = []
                rewritten = _rewrite_asset_links(post.content, resolver, video_url, missing)
                if rewritten != post.content:
                    post.content = rewritten
                    post.save(update_fields=["content", "content_hash", "updated_at"])
                if missing:
                    warnings.append("以下视频引用未找到: " + ", ".join(dict.fromkeys(missing)))
            return post, warnings
    except Exception:
        for name in storage_names:
            media_storage.delete(name)
        for path in copied_files:
            path.unlink(missing_ok=True)
        raise


def _markdown_editor(request, data, key=ARTICLE_SESSION_KEY):
    if not data:
        messages.error(request, "没有待预览的文章，请先上传文件或新建空白文章。")
        return redirect("admin_upload")

    project = key == PROJECT_SESSION_KEY
    form_class = MarkdownProjectEditorForm if project else ArticleEditorForm
    fields = _draft_fields(data, key)
    if request.method == "POST":
        form = form_class(request.POST)
        _sync_fields(data, fields, request)
        token = str(data.get("editor_token") or "")
        data["content"] = _normalize_draft_asset_urls(data.get("content", ""), key, token)
        data["series"] = request.POST.get("series", "")
        action = request.POST.get("action", "draft")
        if action not in {"draft", "publish", "translate"}:
            form.add_error(None, "保存操作无效。")
        if form.is_valid() and not form.errors:
            overrides = dict(form.cleaned_data)
            overrides["content"] = data["content"]
            overrides["published"] = action == "publish"
            try:
                post, warnings = _save_markdown_body(data, overrides, project=project)
            except ContentProcessError as exc:
                form.add_error(exc.field if exc.field in form.fields else None, str(exc))
            except (ValidationError, ValueError, OSError, IntegrityError) as exc:
                form.add_error(None, f"保存失败，已保留填写内容与素材：{exc}")
            else:
                for warning in warnings:
                    messages.warning(request, warning)
                messages.success(request, f"已{'发布' if post.published else '保存草稿'}：{post.title}")
                _cleanup_session(request, key)
                model = "project" if project else "post"
                return _saved_redirect(
                    request, post, f"admin:posts_{model}_change",
                    (f"posts.view_{model}", f"posts.change_{model}"),
                )
    else:
        initial = dict(data)
        if initial.get("date") is None:
            initial["date"] = timezone.now()
        form = form_class(initial=initial)

    content = form["content"].value() or ""
    preview_html, _ = render_markdown_with_toc(
        _preview_markdown_content(content[:_PREVIEW_MAX_CHARS], data, key)
    )
    blank = data.get("mode") in ("blank", "project_blank")
    kind = "项目" if project else "文章"
    context = _base_context(request, f"新建{kind}" if blank else f"{kind}预览与编辑")
    upload_route = "admin_project_upload" if project else "admin_upload"
    context.update({
        "data": data, "form": form, "preview_html": preview_html,
        "is_blank_mode": blank, "is_project": project, "kind": kind,
        "can_translate": request.user.has_perm("posts.change_project" if project else "posts.change_post"),
        "upload_url": reverse(upload_route),
        "autosave_url": reverse(upload_route + "_autosave"),
        "inline_upload_url": reverse(upload_route + "_inline_image"),
        "list_url": reverse("admin:posts_project_changelist" if project else "admin:posts_post_changelist"),
        "atomic_editor_config": _atomic_editor_config(
            data, key, {"content": content},
        ),
    })
    return render(request, "admin/upload_preview.html", context, status=400 if form.errors else 200)


def admin_project_upload(request):
    _require(request, "posts.add_project")
    error = None
    if request.method == "POST" and request.POST.get("action") == "delete_draft":
        if _discard_draft(request, PROJECT_SESSION_KEY, request.POST.get("editor_token", "")):
            messages.success(request, "已删除该草稿及其暂存文件。")
        else:
            messages.info(request, "该草稿已不存在。")
        return redirect("admin_project_upload")
    if request.method == "POST":
        uploaded = request.FILES.get("upload_file")
        import_mode = request.POST.get("import_mode") or "auto"
        if not uploaded:
            error = "请选择要上传的 ZIP 文件。" if import_mode == "html" else "请选择项目 ZIP 或 Markdown 文件。"
        else:
            try:
                if import_mode == "auto":
                    import_mode = detect_project_upload_mode(uploaded)
                if import_mode == "html":
                    parsed = parse_html_project_upload(uploaded)
                    parsed.update({
                        "project_status": "active", "project_tech_stack": "", "github_url": "",
                        "demo_url": "", "paper_url": "", "project_featured": False,
                    })
                elif import_mode == "markdown":
                    parsed = parse_upload_file(uploaded, allow_videos=True)
                else:
                    raise ValueError("未知的项目导入方式。")
                _check_imported_project_media(parsed)
                if import_mode == "markdown":
                    _init_markdown_series(parsed)
                    # Keep text from older exports editable in the same body.
                    for field, heading in (("project_method", "Method"), ("project_experiments", "Experiments"),
                                           ("project_conclusion", "Conclusion")):
                        section = parsed.pop(field, "").strip()
                        if section:
                            parsed["content"] += f"\n\n## {heading}\n\n{section}"
                    parsed.update(mode="project_upload", project_content_mode="markdown", project_media=[])
                parsed.update({"category": "projects", "project_cover": None, "editor_token": uuid.uuid4().hex})
                _new_draft(request, PROJECT_SESSION_KEY, parsed)
                return _draft_redirect("admin_project_upload_preview", parsed)
            except (ValueError, OSError, UnicodeError) as exc:
                error = f"处理项目文件失败：{exc}"
    session_drafts = _draft_summaries(request, PROJECT_SESSION_KEY)
    context = _base_context(request, "上传项目")
    context.update({
        "error": error,
        "session_drafts": session_drafts,
    })
    return render(request, "admin/project_upload.html", context, status=400 if error else 200)


def admin_project_upload_blank(request):
    _require(request, "posts.add_project")
    data = {
        "title": "", "slug": "", "description": "", "category": "projects",
        "tags": "", "date": "", "content": "", "image_count": 0, "assets": [],
        "staging_dir": "", "md_filename": "", "has_frontmatter": False,
        "warnings": [], "mode": "project_blank", "project_status": "active",
        "project_tech_stack": "", "github_url": "", "demo_url": "", "paper_url": "",
        "project_featured": False, "project_media": [], "project_cover": None,
        "series": None, "series_order": "", "md_rel_path": "", "project_content_mode": "markdown",
        "editor_token": uuid.uuid4().hex,
    }
    _new_draft(request, PROJECT_SESSION_KEY, data)
    return _draft_redirect("admin_project_upload_preview", data)


def _admin_html_project_preview(request, data):
    fields = _AUTOSAVE_HTML_FIELDS
    if request.method == "POST":
        form = HtmlProjectEditorForm(request.POST)
        _sync_fields(data, fields, request)
        action = request.POST.get("action", "draft")
        if action not in {"draft", "publish", "translate"}:
            form.add_error(None, "保存操作无效。")
        if form.is_valid() and not form.errors:
            storage_names = []
            try:
                with transaction.atomic():
                    title = form.cleaned_data["title"].strip()
                    slug = form.cleaned_data.get("slug") or generate_unique_slug(title)
                    post = Post(
                        title=title, slug=slug, description=form.cleaned_data.get("description", ""),
                        content=data["content"], content_hash=compute_content_hash(data["content"]),
                        date=form.cleaned_data.get("date") or timezone.now(), category="projects",
                        published=action == "publish", project_status=form.cleaned_data["project_status"],
                        project_tech_stack=form.cleaned_data.get("project_tech_stack", ""),
                        github_url=form.cleaned_data.get("github_url", ""), paper_url=form.cleaned_data.get("paper_url", ""),
                        demo_url=form.cleaned_data.get("demo_url", ""), project_featured=bool(form.cleaned_data.get("project_featured")),
                        project_content_mode="html",
                        source_language=form.cleaned_data["source_language"],
                        auto_translate=form.cleaned_data["auto_translate"],
                    )
                    post.full_clean()
                    post.save()
                    post.tags.set(parse_tags(form.cleaned_data.get("tags", "")))
                    url_map = {}
                    for item in data.get("project_media", []):
                        if not item.get("include"):
                            continue
                        media = _persist_media(data, item, post, storage_names)
                        url_map[item["src"]] = media.file.url
                    post.content = sanitize_project_html(rewrite_html_asset_urls(data["content"], url_map))
                    post.content_hash = compute_content_hash(post.content)
                    post.save(update_fields=["content", "content_hash", "updated_at"])
            except (ValidationError, ValueError, OSError) as exc:
                form.add_error(None, f"保存失败，已保留 HTML 与媒体：{exc}")
            except Exception:
                form.add_error(None, "保存失败，数据库已回滚；请检查 HTML 包后重试。")
            else:
                messages.success(request, f"已{'发布' if post.published else '保存项目草稿'}：{post.title}。HTML 已在公开前清理。")
                _cleanup_session(request, PROJECT_SESSION_KEY)
                return _saved_redirect(
                    request, post, "admin:posts_project_change",
                    ("posts.view_project", "posts.change_project"),
                )
            for name in storage_names:
                media_storage.delete(name)
    else:
        initial = dict(data)
        if not initial.get("date"):
            initial["date"] = timezone.now()
        form = HtmlProjectEditorForm(initial=initial)
    return _render_project_editor(request, data, form, status=400 if form.errors else 200)


def admin_project_upload_preview(request):
    _require(request, "posts.add_project")
    return _edit_draft(request, PROJECT_SESSION_KEY, _project_editor)


def _project_editor(request, data):
    if not data:
        messages.error(request, "没有待预览的项目，请先上传项目文件或新建空白项目。")
        return redirect("admin_project_upload")
    if data.get("mode") == "project_html":
        return _admin_html_project_preview(request, data)
    if data.get("project_content_mode") == "markdown":
        return _markdown_editor(request, data, PROJECT_SESSION_KEY)
    # Previously staged structured drafts still own separate sections and media.
    return _legacy_project_editor(request, data)


def _legacy_project_editor(request, data):
    data.setdefault("project_media", [])
    data.setdefault("project_cover", None)
    fields = (
        "title", "slug", "description", "tags", "date", "content", "project_method", "project_experiments", "project_conclusion", "project_status",
        "project_tech_stack", "github_url", "demo_url", "paper_url",
    )

    if request.method == "POST":
        form = ProjectEditorForm(request.POST, request.FILES)
        _sync_fields(data, fields, request)
        token = str(data.get("editor_token") or "")
        for md_field in ("content", "project_method", "project_experiments", "project_conclusion"):
            data[md_field] = _normalize_draft_asset_urls(data.get(md_field, ""), PROJECT_SESSION_KEY, token)
        _sync_media(data, request)
        _sync_project_series(data, request)
        action = request.POST.get("action", "draft")
        form_valid = form.is_valid()

        # A valid newly selected cover is staged even when another field fails.
        cover = form.cleaned_data.get("project_cover")
        if cover:
            try:
                _stage_cover(data, cover, request._removed_draft_assets)
            except (ValueError, OSError) as exc:
                form.add_error("project_cover", f"封面暂存失败：{exc}")
                form_valid = False

        if action.startswith("remove_media:"):
            media_id = action.split(":", 1)[1]
            removed = [item for item in data["project_media"] if item["id"] == media_id]
            data["project_media"] = [item for item in data["project_media"] if item["id"] != media_id]
            still_referenced = {item.get("path") for item in data.get("project_media", [])}
            still_referenced.update(item.get("path") for item in data.get("assets", []))
            if isinstance(data.get("project_cover"), dict) and data["project_cover"].get("path"):
                still_referenced.add(data["project_cover"]["path"])
            for item in removed:
                path = item.get("path")
                if path and path not in still_referenced:
                    request._removed_draft_assets.append(path)
            request.session.modified = True
            return _draft_redirect("admin_project_upload_preview", data)
        if action.startswith("cover_media:"):
            media_id = action.split(":", 1)[1]
            item = next((item for item in data["project_media"] if item["id"] == media_id), None)
            if not item or item["kind"] != "image":
                form.add_error(None, "只有已暂存的图片可以设为封面。")
            else:
                try:
                    path = _asset_path(data, item["path"])
                    with Image.open(path) as image:
                        image.verify()
                    data["project_cover"] = {"path": item["path"], "filename": item["filename"]}
                    return _draft_redirect("admin_project_upload_preview", data)
                except (ValueError, OSError) as exc:
                    form.add_error(None, f"无法使用该封面图片：{exc}")
        if action == "clear_cover":
            data["project_cover"] = None
            request.session.modified = True
            return _draft_redirect("admin_project_upload_preview", data)

        new_files = form.cleaned_data.get("new_media_files") or []
        if action in {"add_media", "draft", "publish", "translate"} and new_files:
            try:
                _stage_new_media(data, new_files, form.cleaned_data.get("new_media_section"), form.cleaned_data.get("new_media_group", ""))
                request.session.modified = True
            except (ValueError, OSError) as exc:
                form.add_error("new_media_files", str(exc))
                form_valid = False
        if action == "add_media":
            if not new_files and not cover and "new_media_files" not in form.errors:
                form.add_error("new_media_files", "请选择要添加的图片或视频。")
            elif "new_media_files" not in form.errors:
                return _draft_redirect("admin_project_upload_preview", data)

        if action in {"draft", "publish", "translate"} and form_valid and not form.errors:
            series_name, series_order, series_error = _clean_project_series_fields(data)
            if series_error:
                form.add_error(None, series_error)
            elif not _validate_media(data):
                form.add_error(None, "请修正素材列表中的错误后再保存。")
            else:
                copied_files = []
                storage_names = []
                try:
                    staging = _staging_dir(data)
                    images = _content_images(data)
                    md_path = data.get("md_rel_path", "")
                    dirty_fields = []
                    with transaction.atomic():
                        project_series = None
                        series_warning = None
                        if series_name:
                            project_series, series_created = _resolve_project_series(series_name)
                            if series_created:
                                series_warning = f"已自动创建系列「{series_name}」"
                            if series_order is not None and Post.objects.filter(
                                series=project_series, series_order=series_order
                            ).exists():
                                raise ContentProcessError("该系列内排序已被使用", "series_order")
                        overrides = dict(form.cleaned_data)
                        for md_field in ("content", "project_method", "project_experiments", "project_conclusion"):
                            overrides[md_field] = _normalize_draft_asset_urls(
                                overrides.get(md_field, ""), PROJECT_SESSION_KEY, token,
                            )
                        overrides.update({
                            "category": "projects",
                            "project_content_mode": "structured",
                            "published": action == "publish",
                            "series": project_series,
                            "series_order": series_order,
                        })
                        post, created, warnings = process_markdown_content(
                            overrides["content"], images, staging,
                            md_filename=data.get("md_filename", ""),
                            md_path=md_path,
                            front_matter_parsed=data.get("has_frontmatter", False),
                            overrides=overrides,
                            copied_files=copied_files,
                            private=(action != "publish"),
                        )
                        # The other Markdown sections share one resolver/copy cache.
                        section_fields = {
                            "project_method": post.project_method or "",
                            "project_experiments": post.project_experiments or "",
                            "project_conclusion": post.project_conclusion or "",
                        }
                        if any(section_fields.values()):
                            rewritten_sections, missing_images = rewrite_markdown_fields(
                                section_fields, post.slug, staging, images,
                                copied_files, md_path=md_path,
                                private=(action != "publish"),
                            )
                            for field_name, value in rewritten_sections.items():
                                if value != (getattr(post, field_name) or ""):
                                    setattr(post, field_name, value)
                                    dirty_fields.append(field_name)
                            if missing_images:
                                warnings.append(
                                    "项目 Markdown 中以下图片引用未找到: " + ", ".join(missing_images)
                                )
                        if data.get("project_cover"):
                            cover_data = data["project_cover"]
                            with _asset_path(data, cover_data["path"]).open("rb") as stream:
                                post.project_cover.save(Path(cover_data["filename"]).name, File(stream), save=False)
                            storage_names.append(post.project_cover.name)
                            post.save(update_fields=["project_cover", "updated_at"])
                        persisted_video_paths = []
                        video_url_by_path = {}
                        for item in data["project_media"]:
                            if item.get("include"):
                                media = _persist_media(data, item, post, storage_names)
                                if item.get("kind") == "video":
                                    try:
                                        absolute = _asset_path(data, item["path"])
                                    except (KeyError, ValueError, OSError):
                                        continue
                                    video_url_by_path[str(absolute)] = media.file.url
                                    if absolute not in persisted_video_paths:
                                        persisted_video_paths.append(absolute)
                        if persisted_video_paths:
                            video_resolver = _MarkdownImageResolver(
                                staging, persisted_video_paths, md_path,
                            )
                            video_missing = []
                            for field_name in (
                                "content", "project_method", "project_experiments", "project_conclusion",
                            ):
                                original = getattr(post, field_name) or ""
                                updated = _rewrite_asset_links(
                                    original, video_resolver, video_url_by_path.get, video_missing,
                                )
                                if updated != original:
                                    setattr(post, field_name, updated)
                                    if field_name not in dirty_fields:
                                        dirty_fields.append(field_name)
                            if video_missing:
                                warnings.append(
                                    "以下视频链接未找到对应媒体（可能未导入或未勾选展示）: "
                                    + ", ".join(dict.fromkeys(video_missing))
                                )
                        if dirty_fields:
                            update_fields = dirty_fields + ["updated_at"]
                            if "content" in dirty_fields:
                                post.content_hash = compute_content_hash(post.content)
                                update_fields.append("content_hash")
                            post.save(update_fields=update_fields)
                        if series_warning:
                            warnings.insert(0, series_warning)
                except ContentProcessError as exc:
                    form.add_error(exc.field if exc.field in form.fields else None, str(exc))
                except (ValidationError, ValueError, OSError) as exc:
                    form.add_error(None, f"保存失败，已保留填写内容与上传素材：{exc}")
                except Exception as exc:
                    form.add_error(None, f"保存失败，数据库已回滚；请检查文件后重试。{exc}")
                else:
                    for warning in warnings:
                        messages.warning(request, warning)
                    messages.success(request, f"已{'发布' if post.published else '保存项目草稿'}：{post.title}。可继续编辑媒体或查看前台。")
                    _cleanup_session(request, PROJECT_SESSION_KEY)
                    return _saved_redirect(
                        request, post, "admin:posts_project_change",
                        ("posts.view_project", "posts.change_project"),
                    )
                # File storage is not transactional; only remove files written by this failed attempt.
                for name in storage_names:
                    media_storage.delete(name)
                for path in copied_files:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        pass
        elif action not in {"draft", "publish", "translate", "add_media"} and not action.startswith(("remove_media:", "cover_media:")) and action != "clear_cover":
            form.add_error(None, "保存操作无效。")
    else:
        form = ProjectEditorForm(initial=data)

    return _render_project_editor(request, data, form, status=400 if form.errors else 200)


def _autosave(request, key):
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "仅支持 POST 自动保存"}, status=405)
    token = request.POST.get("editor_token", "").strip()
    versioned = "_autosave_revision" in request.POST
    media_names = {name for name in request.POST if name.startswith("media_")}
    for _ in range(2):
        row = _draft_row(request, key, token)
        if row is None:
            return JsonResponse({"ok": False, "error": "草稿不存在或已失效"}, status=404)
        data = _data_from_upload_draft(row)
        if (media_names or not versioned) and "project_media" in data and data.get("mode") != "project_html":
            # Keep the original row intact for the no-change check.
            data["project_media"] = [dict(item) for item in data["project_media"]]
        if versioned:
            conflict = _autosave_patch(request, key, row, data, media_names)
            if conflict is not None:
                return conflict
        else:
            _legacy_autosave(request, key, data)

        changed = data != row.data
        revision = row.updated_at
        if changed:
            revision = _next_draft_revision(row.updated_at)
            if not _persist_upload_draft(request, key, data, expected=row.updated_at, updated_at=revision):
                # Concurrent write or deletion between SELECT and UPDATE.
                continue
        elif "_autosave_previous" in request.POST:
            # A revert during an in-flight save must invalidate the older
            # request even if the revert arrives before it.
            revision = _next_draft_revision(row.updated_at)
            snapshot = _upload_draft_queryset(request, key).filter(pk=row.pk, updated_at=row.updated_at)
            if not snapshot.update(updated_at=revision):
                continue
        _remember_persisted_token(request, key, token)
        drafts = request.session.get(key + "_drafts") or {}
        if changed or drafts.get(token) != data:
            _put_draft_in_session(request, key, data)
        else:
            _renew_draft_session(request)
        _touch_staging(data)
        rebased = versioned and request.POST["_autosave_revision"] != row.updated_at.isoformat()
        return _autosave_json(data, key, revision, rebased=rebased)
    return JsonResponse({"ok": False, "error": "草稿正在更新，请稍后重试"}, status=503)


def admin_upload_autosave(request):
    _require(request, "posts.add_post")
    return _autosave(request, ARTICLE_SESSION_KEY)


def admin_project_upload_autosave(request):
    _require(request, "posts.add_project")
    return _autosave(request, PROJECT_SESSION_KEY)


def admin_upload_inline_image(request):
    """Upload an image dragged/pasted into an article upload draft editor."""
    _require(request, "posts.add_post")
    return _draft_inline_image_upload(request, ARTICLE_SESSION_KEY)


def admin_project_upload_inline_image(request):
    """Upload an image dragged/pasted into a Markdown project draft."""
    _require(request, "posts.add_project")
    return _draft_inline_image_upload(request, PROJECT_SESSION_KEY)


def admin_post_inline_image(request):
    """Upload a dragged/pasted image while editing an existing standard-admin post.

    Files for published posts go to public ``media/``; draft media stays in
    private storage (``drafts/...``) and is migrated on publish by the existing
    draft-media pipeline. The add view redirects to the upload workflow, so a
    post id always exists here.
    """
    _require_any_permission(request, "posts.change_post", "posts.change_project")
    if request.method != "POST":
        return JsonResponse({"ok": False, "error": "仅支持 POST 上传图片"}, status=405)
    raw_post_id = str(request.POST.get("post_id") or "").strip()
    try:
        post_id = int(raw_post_id)
    except (TypeError, ValueError):
        return JsonResponse({"ok": False, "error": "缺少文章 ID"}, status=400)
    post = Post.objects.filter(pk=post_id).first()
    if post is None:
        return JsonResponse({"ok": False, "error": "文章不存在"}, status=404)
    required_permission = (
        "posts.change_project" if post.category == "projects" else "posts.change_post"
    )
    _require(request, required_permission)
    upload = request.FILES.get("image")
    try:
        extension = _validate_inline_image_upload(upload)
        original_name = Path(str(upload.name or "")).name
        upload.name = _safe_inline_image_name(original_name, extension)
        folder = "projects" if post.category == "projects" else "posts"
        slug = post.slug or f"post-{post.pk}"
        prefix = "" if post.published else "drafts/"
        name = f"{prefix}{folder}/{slug}/inline/{uuid.uuid4().hex}/{upload.name}"
        saved = media_storage.save(name, upload)
        url = media_storage.url(saved)
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)
    except OSError as exc:
        return JsonResponse({"ok": False, "error": f"图片保存失败: {exc}"}, status=500)
    return JsonResponse({
        "ok": True,
        "url": url,
        "markdown": f"![{_inline_image_alt(original_name)}]({url})",
        "filename": Path(str(original_name or "")).name,
    })

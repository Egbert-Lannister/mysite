"""Draft-aware media storage and draft/publish media migration helpers.

Unpublished drafts keep their media outside the publicly served ``MEDIA_ROOT``
(``MEDIA_ROOT.parent / "private_media"`` by default). Storage names beginning
with ``drafts/`` route to that private root and resolve to a staff-only URL
under ``/admin/draft-media/``. Publishing moves files back into ``MEDIA_ROOT``
and rewrites stored URLs; withdrawing does the reverse.
"""

from __future__ import annotations

import os
import re
import shutil
from itertools import islice
from pathlib import Path
from urllib.parse import quote, unquote

from django.conf import settings
from django.core.files.storage import FileSystemStorage
from django.db.models import Count, Q

DRAFT_PREFIX = "drafts/"
DRAFT_MEDIA_URL_PREFIX = "/admin/draft-media/"
_DRAFT_MEDIA_DIRS = ("posts", "projects", "project_covers")
_MEDIA_FIELDS = ("content", "project_method", "project_experiments", "project_conclusion")
_DRAFT_URL_RE = re.compile(re.escape(DRAFT_MEDIA_URL_PREFIX) + r'([^\s"\'<>()]+)')


def get_private_media_root() -> Path:
    """Return the private media root, isolated alongside the current MEDIA_ROOT."""
    configured = getattr(settings, "PRIVATE_MEDIA_ROOT", None)
    if configured is not None and str(configured).strip():
        return Path(configured).resolve()
    return (Path(settings.MEDIA_ROOT).resolve().parent / "private_media").resolve()


def normalize_media_name(name: str) -> str:
    return str(name or "").replace("\\", "/").lstrip("/")


def is_draft_name(name: str) -> bool:
    return normalize_media_name(name).startswith(DRAFT_PREFIX)


def to_draft_name(name: str) -> str:
    value = normalize_media_name(name)
    return value if value.startswith(DRAFT_PREFIX) else DRAFT_PREFIX + value


def to_public_name(name: str) -> str:
    value = normalize_media_name(name)
    return value[len(DRAFT_PREFIX):] if value.startswith(DRAFT_PREFIX) else value


def draft_media_url(name: str) -> str:
    """Protected URL for a storage name (with or without the ``drafts/`` prefix)."""
    relative = to_public_name(name)
    return DRAFT_MEDIA_URL_PREFIX + quote(relative, safe="/")


def _public_storage() -> FileSystemStorage:
    return FileSystemStorage(
        location=str(Path(settings.MEDIA_ROOT)),
        base_url=getattr(settings, "MEDIA_URL", "/media/"),
    )


def _private_storage() -> FileSystemStorage:
    return FileSystemStorage(location=str(get_private_media_root()))


class DraftAwareFileSystemStorage(FileSystemStorage):
    """Route ``drafts/`` names to private storage; everything else stays public."""

    def path(self, name):
        value = normalize_media_name(name)
        if value.startswith(DRAFT_PREFIX):
            return _private_storage().path(value[len(DRAFT_PREFIX):])
        return _public_storage().path(value)

    def url(self, name):
        if not name:
            return _public_storage().url("")
        value = normalize_media_name(name)
        if value.startswith(DRAFT_PREFIX):
            return draft_media_url(value)
        return _public_storage().url(value)

    def save(self, name, content, max_length=None):
        if name is None:
            name = content.name
        value = normalize_media_name(name)
        if value.startswith(DRAFT_PREFIX):
            saved = _private_storage().save(
                value[len(DRAFT_PREFIX):], content, max_length=max_length,
            )
            return DRAFT_PREFIX + normalize_media_name(saved)
        saved = _public_storage().save(value, content, max_length=max_length)
        return normalize_media_name(saved)

    def get_available_name(self, name, max_length=None):
        value = normalize_media_name(name)
        if value.startswith(DRAFT_PREFIX):
            available = _private_storage().get_available_name(
                value[len(DRAFT_PREFIX):], max_length=max_length,
            )
            return DRAFT_PREFIX + normalize_media_name(available)
        return normalize_media_name(_public_storage().get_available_name(value, max_length=max_length))


# Shared instance for code that cannot rely on ``default_storage`` (for example
# when a test settings module overrides STORAGES.default).
media_storage = DraftAwareFileSystemStorage()


# ---------------------------------------------------------------------------
# Draft <-> public file moves
# ---------------------------------------------------------------------------
def _safe_media_relative(relative: str) -> bool:
    value = normalize_media_name(relative)
    if not value or "\\" in value or any(ord(char) < 32 for char in value):
        return False
    parts = value.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        return False
    return parts[0] in _DRAFT_MEDIA_DIRS and len(parts) >= 2


def _prune_empty_dirs(directory: Path, root: Path) -> None:
    try:
        directory = directory.resolve()
        root = root.resolve()
    except OSError:
        return
    while directory != root and root in directory.parents:
        try:
            directory.rmdir()
        except OSError:
            break
        directory = directory.parent


def move_storage_name(name: str, *, to_public: bool) -> str:
    """Move one file between public and private roots; return its resulting name.

    Missing files are left unchanged (the caller should not rewrite URLs for
    them). Destination names never overwrite an existing file.
    """
    value = normalize_media_name(name)
    if not value:
        return value
    already_target = (not value.startswith(DRAFT_PREFIX)) if to_public else value.startswith(DRAFT_PREFIX)
    if already_target:
        return value
    source_path = Path(media_storage.path(value))
    if not source_path.is_file():
        return value
    relative = to_public_name(value)
    if to_public:
        target_name = normalize_media_name(_public_storage().get_available_name(relative))
        source_root = get_private_media_root()
    else:
        available = _private_storage().get_available_name(relative)
        target_name = DRAFT_PREFIX + normalize_media_name(available)
        source_root = Path(settings.MEDIA_ROOT)
    target_path = Path(media_storage.path(target_name))
    target_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(source_path, target_path)
    except OSError:
        shutil.move(str(source_path), str(target_path))
    _prune_empty_dirs(source_path.parent, source_root)
    return target_name


def _url_for_storage_name(name: str) -> str:
    value = normalize_media_name(name)
    if value.startswith(DRAFT_PREFIX):
        return draft_media_url(value)
    return _public_storage().url(value)


def _draft_urls_in_text(text: str):
    for match in _DRAFT_URL_RE.finditer(text or ""):
        literal = match.group(0)
        relative = unquote(match.group(1))
        if _safe_media_relative(relative):
            yield literal, relative


def _public_urls_in_text(text: str):
    media_url = str(getattr(settings, "MEDIA_URL", "/media/") or "/media/")
    pattern = re.compile(re.escape(media_url) + r'([^\s"\'<>()]+)')
    for match in pattern.finditer(text or ""):
        literal = match.group(0)
        relative = unquote(match.group(1))
        if _safe_media_relative(relative):
            yield literal, relative


def _rewrite_text_urls(text: str, mapping: dict[str, str]) -> str:
    if not text or not mapping:
        return text
    for old in sorted(mapping, key=len, reverse=True):
        if old in text:
            text = text.replace(old, mapping[old])
    return text


def _matching_names(queryset, predicates: dict[str, Q]) -> set[str]:
    """Evaluate the database's own equality and substring rules without fetching bodies."""
    if len(predicates) == 1:
        name, condition = next(iter(predicates.items()))
        return {name} if queryset.filter(condition).exists() else set()
    counts = queryset.aggregate(**{
        f"match_{i}": Count("pk", filter=condition)
        for i, condition in enumerate(predicates.values())
    })
    return {name for i, name in enumerate(predicates) if counts[f"match_{i}"]}


def _shared_inline_names(post_pk: int, candidates: set[str], literals_by_name: dict[str, set[str]]) -> set[str]:
    """Resolve all public references before moving any files."""
    from .models import Post, ProjectMedia

    others = Post.objects.filter(published=True).exclude(pk=post_pk)
    media = ProjectMedia.objects.filter(project__published=True).exclude(project_id=post_pk)
    urls = (
        (name, literal)
        for name in candidates
        for literal in literals_by_name.get(name, set()) | {_url_for_storage_name(name)}
    )
    shared = set()
    # Limit URL variants, not just filenames. Each literal needs four LIKE
    # parameters and at most one cover, below SQLite's 999-parameter limit
    # even if a single path appears with many different encodings.
    while batch := list(islice(urls, 100)):
        predicates = {}
        for name, literal in batch:
            if name in shared:
                continue
            if name not in predicates:
                predicates[name] = Q(project_cover=name)
            for field in _MEDIA_FIELDS:
                predicates[name] |= Q(**{f"{field}__contains": literal})
        if not predicates:
            continue
        shared.update(_matching_names(others, predicates))
        remaining = predicates.keys() - shared
        if remaining:
            shared.update(_matching_names(
                media.filter(file__in=remaining), {name: Q(file=name) for name in remaining},
            ))
    return shared


def publish_post_media(post) -> bool:
    """Move a published post's draft media into public storage and rewrite URLs.

    Safe to call repeatedly: already-public media and URLs are left alone.
    Returns True when at least one file or field changed.
    """
    from .models import Post, ProjectMedia

    fields = {name: getattr(post, name) or "" for name in _MEDIA_FIELDS}
    moved: dict[str, str] = {}
    url_map: dict[str, str] = {}
    changed = False

    def move_name(name: str) -> str:
        nonlocal changed
        value = normalize_media_name(name)
        if not value:
            return value
        if value in moved:
            return moved[value]
        new_name = move_storage_name(value, to_public=True)
        moved[value] = new_name
        if new_name != value:
            url_map[_url_for_storage_name(value)] = _url_for_storage_name(new_name)
            changed = True
        return new_name

    # Inline images / videos and HTML media URLs first, so ProjectMedia/cover
    # moves can reuse the same cache.
    for text in fields.values():
        for _literal, relative in _draft_urls_in_text(text):
            move_name(DRAFT_PREFIX + relative)

    media_rows = ProjectMedia.objects.filter(project_id=post.pk).only("file")
    for row in media_rows:
        old_name = normalize_media_name(row.file.name)
        new_name = move_name(old_name)
        if new_name and new_name != old_name:
            ProjectMedia.objects.filter(pk=row.pk).update(file=new_name)
            row.file.name = new_name

    cover_name = normalize_media_name(post.project_cover.name) if post.project_cover else ""
    new_cover = move_name(cover_name) if cover_name else ""
    cover_changed = bool(new_cover and new_cover != cover_name)
    if cover_changed:
        post.project_cover.name = new_cover

    changed_fields = []
    for name, text in fields.items():
        new_text = _rewrite_text_urls(text, url_map)
        if new_text != text:
            setattr(post, name, new_text)
            changed_fields.append(name)

    update_fields = list(changed_fields)
    if cover_changed:
        update_fields.append("project_cover")
    if update_fields:
        if "content" in changed_fields:
            update_fields.append("content_hash")
        update_fields.append("updated_at")
        post.save(update_fields=update_fields)
        changed = True
    return changed


def privatize_post_media(post) -> bool:
    """Move a withdrawn draft's public media back to private storage and rewrite URLs.

    Own ProjectMedia/cover files always move. Inline ``posts/`` media referenced
    by this post moves unless another published post still references the same
    public URL.
    """
    from .models import ProjectMedia

    fields = {name: getattr(post, name) or "" for name in _MEDIA_FIELDS}
    media_rows = list(ProjectMedia.objects.filter(project_id=post.pk).only("file"))
    known: set[str] = set()
    for row in media_rows:
        if row.file and row.file.name:
            known.add(normalize_media_name(row.file.name))
    cover_name = normalize_media_name(post.project_cover.name) if post.project_cover else ""
    if cover_name:
        known.add(cover_name)

    literals_by_name: dict[str, set[str]] = {}
    for text in fields.values():
        for literal, relative in _public_urls_in_text(text):
            literals_by_name.setdefault(normalize_media_name(relative), set()).add(literal)

    public = _public_storage()
    to_move: set[str] = set()
    for name in literals_by_name:
        if name in known:
            continue
        is_inline_asset = name.startswith("posts/") or (
            name.startswith("projects/") and "/inline/" in name
        )
        if not is_inline_asset:
            continue
        if not public.exists(name):
            continue
        to_move.add(name)

    # Also private-ize leftover inline files under the post's own slug directory
    # (for example, an image removed from the body before withdrawing), including
    # nested ``inline/<uuid>/`` uploads for both articles and projects.
    leftover_roots: list[tuple[Path, str]] = []
    if post.slug:
        leftover_roots.append((Path(settings.MEDIA_ROOT) / "posts" / str(post.slug), f"posts/{post.slug}"))
        if post.category == "projects":
            leftover_roots.append((
                Path(settings.MEDIA_ROOT) / "projects" / str(post.slug) / "inline",
                f"projects/{post.slug}/inline",
            ))
    for base_dir, prefix in leftover_roots:
        if not base_dir.is_dir():
            continue
        for path in base_dir.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            rel_part = path.relative_to(base_dir).as_posix()
            name = f"{prefix}/{rel_part}"
            if name not in known:
                to_move.add(name)

    if to_move:
        to_move.difference_update(_shared_inline_names(post.pk, to_move, literals_by_name))
    # Owned media and covers retain their existing unconditional move policy.
    to_move.update(name for name in known if not name.startswith(DRAFT_PREFIX))

    moved: dict[str, str] = {}
    url_map: dict[str, str] = {}
    changed = False

    def move_name(name: str) -> str:
        nonlocal changed
        value = normalize_media_name(name)
        if not value or value.startswith(DRAFT_PREFIX):
            return value
        if value in moved:
            return moved[value]
        new_name = move_storage_name(value, to_public=False)
        moved[value] = new_name
        if new_name != value:
            for literal in literals_by_name.get(value, set()):
                url_map[literal] = _url_for_storage_name(new_name)
            url_map.setdefault(_url_for_storage_name(value), _url_for_storage_name(new_name))
            changed = True
        return new_name

    for name in sorted(to_move):
        move_name(name)

    for row in media_rows:
        old_name = normalize_media_name(row.file.name)
        new_name = moved.get(old_name, old_name)
        if new_name and new_name != old_name:
            ProjectMedia.objects.filter(pk=row.pk).update(file=new_name)
            row.file.name = new_name

    new_cover = moved.get(cover_name, cover_name) if cover_name else ""
    cover_changed = bool(new_cover and new_cover != cover_name)
    if cover_changed:
        post.project_cover.name = new_cover

    changed_fields = []
    for name, text in fields.items():
        new_text = _rewrite_text_urls(text, url_map)
        if new_text != text:
            setattr(post, name, new_text)
            changed_fields.append(name)

    update_fields = list(changed_fields)
    if cover_changed:
        update_fields.append("project_cover")
    if update_fields:
        if "content" in changed_fields:
            update_fields.append("content_hash")
        update_fields.append("updated_at")
        post.save(update_fields=update_fields)
        changed = True
    return changed

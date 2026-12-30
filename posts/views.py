from __future__ import annotations

import mimetypes
import uuid
from collections import defaultdict
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Exists, Max, OuterRef, Prefetch, Q
from django.http import FileResponse, Http404, HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext
from django.views.decorators.http import require_POST
from taggit.models import TaggedItem

from .admin_uploads import draft_for_preview_token, rewrite_preview_markdown
from .html_import import sanitize_project_html
from .models import Post, PostTranslation, ProjectMedia, Series
from .project_layout import build_media_sections, layout_media_group
from .public_queries import PROJECT_ORDER, latest_published, published_page, selected_projects
from .services import (
    generate_summary,
    generate_tags,
    validate_uploaded_image,
)
from .storage import get_private_media_root
from .translations import localize_cards, localized_detail
from .utils import needs_katex, render_markdown_with_toc


# ---------------------------------------------------------------------------
# Public views
# ---------------------------------------------------------------------------
def _require_any_permission(request, *permissions):
    if not any(request.user.has_perm(permission) for permission in permissions):
        raise PermissionDenied


_ARTICLE_DRAFT_MEDIA_PERMS = ("posts.view_post", "posts.change_post")
_PROJECT_DRAFT_MEDIA_PERMS = ("posts.view_project", "posts.change_project")
_ANY_DRAFT_MEDIA_PERMS = _ARTICLE_DRAFT_MEDIA_PERMS + _PROJECT_DRAFT_MEDIA_PERMS
_DRAFT_MEDIA_DIRS = {"posts", "projects", "project_covers"}


def _draft_media_permissions(relative_path):
    """Pick the content permission family for a private draft media path."""
    parts = relative_path.split("/")
    slug = parts[1] if len(parts) >= 3 else ""
    post = Post.objects.filter(slug=slug).only("category").first() if slug else None
    if parts[0] in {"projects", "project_covers"}:
        return _PROJECT_DRAFT_MEDIA_PERMS
    if post is not None:
        if post.category == "projects":
            return _PROJECT_DRAFT_MEDIA_PERMS
        return _ARTICLE_DRAFT_MEDIA_PERMS
    # The post slug may have changed after the media was stored; any content
    # read permission is enough to preview it.
    return _ANY_DRAFT_MEDIA_PERMS


def draft_media(request, media_path):
    """Serve private draft media to staff with the relevant content permission."""
    if request.method not in {"GET", "HEAD"}:
        return HttpResponseNotAllowed(["GET", "HEAD"])
    relative = str(media_path or "").replace("\\", "/").lstrip("/")
    parts = relative.split("/")
    if (
        not relative
        or any(part in {"", ".", ".."} for part in parts)
        or parts[0] not in _DRAFT_MEDIA_DIRS
        or len(parts) < 3
    ):
        raise Http404
    if not any(request.user.has_perm(permission) for permission in _draft_media_permissions(relative)):
        raise PermissionDenied
    private_root = get_private_media_root()
    try:
        candidate = (private_root / relative).resolve()
        candidate.relative_to(private_root.resolve())
    except (OSError, ValueError) as exc:
        raise Http404 from exc
    if not candidate.is_file():
        raise Http404
    content_type = mimetypes.guess_type(candidate.name)[0] or "application/octet-stream"
    response = FileResponse(candidate.open("rb"), content_type=content_type)
    response["Cache-Control"] = "no-store"
    response["X-Content-Type-Options"] = "nosniff"
    return response


PROJECT_CARD_MEDIA_PRIORITY = {"framework": 0, "method": 1, "results": 2, "comparison": 3, "gallery": 4}
_CARD_FIELDS = ("title", "slug", "category", "description", "date")
_PROJECT_CARD_FIELDS = ("project_status", "project_featured", "project_tech_stack", "project_cover")


def _cards(posts, *, articles_only=False, projects_only=False):
    fields = _CARD_FIELDS
    if not articles_only:
        fields += _PROJECT_CARD_FIELDS
    if not projects_only:
        fields += ("series_id", "series__title", "series__slug")
        posts = posts.select_related("series")
    return posts.only(*fields).prefetch_related(Prefetch("tags", to_attr="card_tags"))


def _project_card_prefetch():
    # The card picker applies the complete priority and tie-break order.
    return Prefetch(
        "project_media",
        queryset=(
            ProjectMedia.objects.filter(kind="image")
            .only("project_id", "file", "section", "order")
            .order_by()
        ),
        to_attr="card_images",
    )


def _assign_project_card_images(projects):
    for project in projects:
        project.card_image = min(
            project.card_images,
            key=lambda item: (PROJECT_CARD_MEDIA_PRIORITY.get(item.section, 5), item.order, item.pk),
            default=None,
        )


def _annotated_series_queryset():
    published_articles = Q(posts__published=True) & ~Q(posts__category="projects")
    return Series.objects.annotate(
        _post_count=Count("posts", filter=published_articles, distinct=True),
        _latest_post_date=Max("posts__date", filter=published_articles),
    )


def index(request):
    # Keep the lead article independent of project activity. Only the lead
    # itself is omitted from the chronological list below the selected work.
    lead_post = (
        latest_published(Post.objects.exclude(category="projects"), 1)
        .select_related("series")
        .only(*_CARD_FIELDS, "series_id", "series__title", "series__slug")
        .first()
    )
    recent = Post.objects.all()
    if lead_post:
        recent = recent.exclude(pk=lead_post.pk)
    post_list = list(_cards(latest_published(recent, 6)))
    projects = list(
        selected_projects(3)
        .only(*_CARD_FIELDS, *_PROJECT_CARD_FIELDS)
        .prefetch_related(_project_card_prefetch())
    )
    _assign_project_card_images(projects)
    localize_cards([lead_post, *post_list, *projects], request.LANGUAGE_CODE)
    featured_series = _annotated_series_queryset().filter(is_featured=True).order_by("order")[:3]

    return render(request, "index.html", {
        "lead_post": lead_post,
        "posts": post_list,
        "projects": projects,
        "featured_series": featured_series,
    })


CATEGORY_META = {
    "engineering": {"label": "Engineering", "desc": "Explorations in Hands-on Engineering."},
    "research":    {"label": "Research",    "desc": "Academic papers and research explorations"},
    "notes":       {"label": "Notes",       "desc": "Learning notes, reading summaries, and quick references"},
    "projects":    {"label": "Projects",    "desc": "Project showcases, demos, and build logs"},
}


def category_list(request, category: str):
    scope = Post.objects.filter(category=category)
    number = request.GET.get("page")
    if category == "projects":
        posts = published_page(scope, number, ordering=PROJECT_ORDER)
        cards = _cards(posts.object_list, projects_only=True)
        posts.object_list = cards.prefetch_related(_project_card_prefetch())
        _assign_project_card_images(posts.object_list)
    else:
        posts = published_page(scope, number, indexed_category=True)
        posts.object_list = _cards(posts.object_list, articles_only=True)
    localize_cards(posts.object_list, request.LANGUAGE_CODE)
    meta = CATEGORY_META.get(category, {"label": category.title(), "desc": ""})
    return render(request, "category.html", {
        "posts": posts,
        "category": category,
        "category_label": meta["label"],
        "category_desc": meta["desc"],
    })


def tag_list(request, tag: str):
    qs = _cards(Post.objects.filter(published=True, tags__name__in=[tag])).order_by("-date").distinct()
    paginator = Paginator(qs, 10)
    posts = paginator.get_page(request.GET.get("page"))
    localize_cards(posts.object_list, request.LANGUAGE_CODE)
    return render(request, "tag.html", {"posts": posts, "tag": tag})


def search(request):
    from django.db import connection

    query = request.GET.get("q", "").strip()
    matches = Post.objects.none()
    ordering = ("-date",)
    if query:
        # Keep one result per post even when both versions match. Private,
        # incomplete and superseded translations cannot contribute matches.
        translated_match = Exists(
            PostTranslation.objects.filter(
                Q(title__icontains=query) | Q(description__icontains=query),
                post_id=OuterRef("pk"),
                source_hash=OuterRef("translation_hash"),
                status__in=PostTranslation.PUBLIC,
            ).exclude(language=OuterRef("source_language"))
        )
        if connection.vendor == "postgresql":
            from django.contrib.postgres.search import SearchQuery, SearchRank, SearchVector
            vector = (
                SearchVector("title", weight="A")
                + SearchVector("description", "project_tech_stack", weight="B")
                + SearchVector(
                    "content",
                    "project_method",
                    "project_experiments",
                    "project_conclusion",
                    weight="C",
                )
            )
            sq = SearchQuery(query)
            matches = Post.objects.annotate(rank=SearchRank(vector, sq)).filter(
                Q(rank__gte=0.05) | translated_match
            )
            ordering = ("-rank", "-date")
        else:
            matches = Post.objects.filter(
                Q(title__icontains=query)
                | Q(description__icontains=query)
                | Q(content__icontains=query)
                | Q(project_tech_stack__icontains=query)
                | Q(project_method__icontains=query)
                | Q(project_experiments__icontains=query)
                | Q(project_conclusion__icontains=query)
                | translated_match,
            )
    posts = published_page(matches, request.GET.get("page"), ordering=ordering)
    posts.object_list = _cards(posts.object_list)
    localize_cards(posts.object_list, request.LANGUAGE_CODE)
    return render(request, "search.html", {"posts": posts, "query": query})


def series_list(request):
    series = _annotated_series_queryset().order_by("order", "-created_at")
    return render(request, "series_list.html", {"series_list": series})


def robots_txt(request):
    sitemap_url = f"{request.scheme}://{request.get_host()}/sitemap.xml"
    lines = [
        "User-agent: *",
        "Allow: /techblog/",
        "Allow: /rss.xml",
        "Disallow: /admin/",
        f"Sitemap: {sitemap_url}",
    ]
    return HttpResponse("\n".join(lines) + "\n", content_type="text/plain; charset=utf-8")


def _series_cards(series):
    articles = series.get_posts()
    posts = list(articles.only("series_id", "category", "slug", "title", "date", "description"))
    if not posts:
        return posts

    # Match instance.tags.all() insertion order. Taggit's normal bulk prefetch
    # omits this ordering. A subquery also avoids one SQL parameter per article.
    links = (
        TaggedItem.objects.filter(
            content_type__app_label=Post._meta.app_label,
            content_type__model=Post._meta.model_name,
            object_id__in=articles.values("pk"),
        )
        .select_related("tag")
        .order_by("pk")
    )
    tags_by_post = defaultdict(list)
    for link in links.iterator():
        tags_by_post[link.object_id].append(link.tag)
    for post in posts:
        post.card_tags = tags_by_post[post.pk]
    return posts


def series_detail(request, slug: str):
    series = get_object_or_404(Series, slug=slug)
    posts = _series_cards(series)
    localize_cards(posts, request.LANGUAGE_CODE)
    return render(request, "series_detail.html", {
        "series": series,
        "posts": posts,
        "post_count": len(posts),
    })


def _reader_detail(request, post, media=None):
    detail = localized_detail(post, request.LANGUAGE_CODE, media=media)
    detail["translation_unavailable"] = detail["body_language"] != request.LANGUAGE_CODE
    return detail


def post_detail(request, slug: str):
    post = get_object_or_404(Post.objects.select_related("series"), slug=slug, published=True)
    if post.category == "projects":
        return redirect(post.get_absolute_url() + ("?" + request.GET.urlencode() if request.GET else ""))
    detail = _reader_detail(request, post)

    giscus_config = {
        "repo": getattr(settings, "GISCUS_REPO", ""),
        "repo_id": getattr(settings, "GISCUS_REPO_ID", ""),
        "category": getattr(settings, "GISCUS_CATEGORY", ""),
        "category_id": getattr(settings, "GISCUS_CATEGORY_ID", ""),
        "mapping": getattr(settings, "GISCUS_MAPPING", "pathname"),
        "reactions_enabled": getattr(settings, "GISCUS_REACTIONS_ENABLED", "1"),
        "emit_metadata": getattr(settings, "GISCUS_EMIT_METADATA", "0"),
        "input_position": getattr(settings, "GISCUS_INPUT_POSITION", "top"),
        "lang": getattr(settings, "GISCUS_LANG", "zh-CN"),
    }
    giscus_enabled = bool(giscus_config["repo"] and giscus_config["repo_id"])

    series_context = None
    if post.series:
        series_posts = list(
            post.series.get_posts().only("series_id", "series_order", "category", "slug", "title")
        )
        localize_cards(series_posts, request.LANGUAGE_CODE)
        total_posts = len(series_posts)
        current_index = None
        for idx, p in enumerate(series_posts, 1):
            if p.pk == post.pk:
                current_index = idx
                break

        series_context = {
            "series": post.series,
            "posts": series_posts,
            "total": total_posts,
            "current_index": current_index,
            "prev_post": series_posts[current_index - 2] if current_index and current_index > 1 else None,
            "next_post": series_posts[current_index] if current_index and current_index < total_posts else None,
        }

    return render(request, "detail.html", {
        "post": post,
        "category_url_name": f"posts:{post.category}_list",
        **detail,
        "needs_katex": needs_katex(detail["html"]),
        "giscus": giscus_config,
        "giscus_enabled": giscus_enabled,
        "series_context": series_context,
    })


def project_detail(request, slug: str):
    project = get_object_or_404(Post, slug=slug, category="projects", published=True)
    is_html_project = project.project_content_mode == "html"
    is_structured_project = project.project_content_mode == "structured"
    method_media = []
    framework_media = []
    media = list(project.project_media.all()) if is_structured_project else None
    # Preserve the author's grouping even if two group names translate alike.
    sections = build_media_sections(media) if media else []
    detail = _reader_detail(request, project, media)
    for section in sections:
        for group in section["groups"]:
            group["title"] = group["items"][0].group_name or group["title"]
    hero_media = None
    if project.project_cover:
        hero_media = {"url": project.project_cover.url, "title": gettext("Cover: %(title)s") % {"title": project.title}, "description": project.description}
    if is_structured_project:
        method_media = [item for item in media if item.section == "method"]
        framework_media = [item for item in media if item.section == "framework"]
        if not hero_media:
            candidates = framework_media or method_media
            if candidates:
                item = candidates.pop(0)
                hero_media = {"url": item.file.url, "title": item.title, "description": item.description}

    citation_url = project.paper_url or project.demo_url or project.github_url
    citation = None
    if citation_url:
        safe_title = project.title.replace("{", "").replace("}", "")
        citation = f"@misc{{{project.slug},\n  title = {{{safe_title}}},\n  year = {{{project.date.year}}},\n  url = {{{citation_url}}}\n}}"
    return render(request, "project_detail.html", {
        "project": project,
        **detail,
        "needs_katex": needs_katex(
            detail["html"], detail["method_html"], detail["experiments_html"], detail["conclusion_html"],
        ),
        "is_html_project": is_html_project,
        "is_structured_project": is_structured_project,
        "hero_media": hero_media,
        "method_media_rows": layout_media_group(method_media),
        "framework_media_rows": layout_media_group(framework_media),
        "media_sections": sections,
        "citation": citation,
    })


@require_POST
def admin_preview_markdown(request):
    """Render sanitized Markdown/HTML previews for content editors."""
    _require_any_permission(request, "posts.add_post", "posts.change_post", "posts.add_project", "posts.change_project")
    content = request.POST.get("content", "")
    markdown_max = int(getattr(settings, "MARKDOWN_PREVIEW_MAX_CHARS", 100_000))
    mode = request.POST.get("mode", "markdown")
    if mode == "html":
        html_max = max(
            markdown_max,
            int(getattr(settings, "UPLOAD_MAX_FILE_SIZE", 10 * 1024 * 1024)) + 1_000_000,
        )
        if len(content) > html_max:
            return JsonResponse(
                {
                    "ok": False,
                    "html": "",
                    "error": f"HTML 内容过长，预览上限为 {html_max} 字符",
                },
                status=413,
            )
        try:
            html = sanitize_project_html(content)
        except Exception as exc:
            return JsonResponse({"ok": False, "html": "", "error": str(exc)}, status=400)
        return JsonResponse({"ok": True, "html": html, "error": None})

    if len(content) > markdown_max:
        return JsonResponse(
            {
                "ok": False,
                "html": "",
                "error": f"正文过长，预览上限为 {markdown_max} 字符",
            },
            status=413,
        )
    token = request.POST.get("editor_token", "")
    key, draft = draft_for_preview_token(request, token)
    try:
        if draft is not None:
            content = rewrite_preview_markdown(content, key, draft)
        html, _ = render_markdown_with_toc(content)
    except Exception as exc:
        return JsonResponse({"ok": False, "html": "", "error": str(exc)}, status=400)
    return JsonResponse({"ok": True, "html": html, "error": None})


@require_POST
def admin_generate_tags(request):
    """Staff-only: ask DeepSeek for 3 topical tags based on title + content."""
    _require_any_permission(request, "posts.add_post", "posts.change_post", "posts.add_project", "posts.change_project")
    title = request.POST.get("title", "").strip()
    content = request.POST.get("content", "").strip()
    try:
        count = int(request.POST.get("count", "3"))
    except (TypeError, ValueError):
        count = 3
    count = max(1, min(count, 8))

    if not content:
        return JsonResponse(
            {"ok": False, "tags": [], "error": "正文为空，无法生成标签"},
            status=400,
        )

    try:
        tags = generate_tags(title, content, count=count)
    except Exception as exc:
        return JsonResponse(
            {"ok": False, "tags": [], "error": f"调用 DeepSeek 失败: {exc}"},
            status=502,
        )

    if not tags:
        return JsonResponse(
            {
                "ok": False,
                "tags": [],
                "error": "未能从 DeepSeek 获取到标签（可能未配置 DEEPSEEK_API_KEY，或请求失败）",
            },
            status=502,
        )

    return JsonResponse({"ok": True, "tags": tags, "error": None})


@require_POST
def admin_generate_summary(request):
    """Staff-only: generate an optional summary without blocking publication."""
    _require_any_permission(request, "posts.add_post", "posts.change_post", "posts.add_project", "posts.change_project")
    title = request.POST.get("title", "").strip()
    content = request.POST.get("content", "").strip()

    if not content:
        return JsonResponse(
            {"ok": False, "summary": "", "error": "正文为空，无法生成摘要"},
            status=400,
        )

    summary = generate_summary(title, content)
    if not summary:
        return JsonResponse(
            {
                "ok": False,
                "summary": "",
                "error": "未能生成摘要，请稍后重试或手动填写",
            },
            status=502,
        )

    return JsonResponse({"ok": True, "summary": summary, "error": None})


# ---------------------------------------------------------------------------
# Cover image upload endpoint (AJAX, used by admin paste-upload)
# ---------------------------------------------------------------------------
@require_POST
def upload_cover_image(request):
    """Accept a verified image only with series add/change permission."""
    _require_any_permission(request, "posts.add_series", "posts.change_series")
    image = request.FILES.get("image")
    if not image:
        return JsonResponse({"ok": False, "error": "No image provided"}, status=400)

    try:
        extension = validate_uploaded_image(image, allow_content_type_extension=True)
    except ValueError as exc:
        return JsonResponse({"ok": False, "error": str(exc)}, status=400)

    from django.core.files.storage import default_storage
    from django.utils.text import slugify

    raw_path = Path(str(image.name or ""))
    stem = slugify(raw_path.stem)[:60].strip("-") or "cover"
    safe_name = f"{stem}.{extension}"
    path = default_storage.save(f"series_covers/uploads/{uuid.uuid4().hex}/{safe_name}", image)
    url = default_storage.url(path)
    return JsonResponse({"ok": True, "url": url, "path": path})

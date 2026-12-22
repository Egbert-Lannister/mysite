from __future__ import annotations

import mimetypes
import uuid
from pathlib import Path

from django.conf import settings
from django.core.exceptions import PermissionDenied
from django.core.paginator import Paginator
from django.db.models import Count, Max, Prefetch, Q
from django.http import FileResponse, Http404, HttpResponse, HttpResponseNotAllowed, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.utils.translation import gettext
from django.views.decorators.http import require_POST

from .admin_uploads import draft_for_preview_token, rewrite_preview_markdown
from .html_import import sanitize_project_html
from .models import Post, ProjectMedia, Series
from .project_layout import build_media_sections, layout_media_group
from .services import (
    generate_summary,
    generate_tags,
    validate_uploaded_image,
)
from .storage import get_private_media_root
from .utils import render_markdown_with_toc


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


def _project_card_prefetch():
    return Prefetch(
        "project_media",
        queryset=ProjectMedia.objects.filter(kind="image").order_by("order", "id"),
        to_attr="card_images",
    )


def _assign_project_card_images(projects):
    for project in projects:
        images = sorted(project.card_images, key=lambda item: (PROJECT_CARD_MEDIA_PRIORITY.get(item.section, 5), item.order, item.pk))
        project.card_image = images[0] if images else None


def _annotated_series_queryset():
    published_articles = Q(posts__published=True) & ~Q(posts__category="projects")
    return Series.objects.annotate(
        _post_count=Count("posts", filter=published_articles, distinct=True),
        _latest_post_date=Max("posts__date", filter=published_articles),
    )


def index(request):
    published = Post.objects.filter(published=True).select_related("series").prefetch_related("tags")
    post_list = list(published.exclude(category="projects").order_by("-date")[:7])
    projects = list(
        published.filter(category="projects")
        .prefetch_related(_project_card_prefetch())
        .order_by("-project_featured", "-date")[:3]
    )
    _assign_project_card_images(projects)
    featured_series = _annotated_series_queryset().filter(is_featured=True).order_by("order")[:3]

    return render(request, "index.html", {
        "lead_post": post_list[0] if post_list else None,
        "posts": post_list[1:],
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
    qs = Post.objects.filter(published=True, category=category).select_related("series").prefetch_related("tags")
    if category == "projects":
        qs = qs.prefetch_related(_project_card_prefetch())
    ordering = ("-project_featured", "-date") if category == "projects" else ("-date",)
    qs = qs.order_by(*ordering)
    paginator = Paginator(qs, 10)
    posts = paginator.get_page(request.GET.get("page"))
    if category == "projects":
        _assign_project_card_images(posts.object_list)
    meta = CATEGORY_META.get(category, {"label": category.title(), "desc": ""})
    return render(request, "category.html", {
        "posts": posts,
        "category": category,
        "category_label": meta["label"],
        "category_desc": meta["desc"],
    })


def tag_list(request, tag: str):
    qs = Post.objects.filter(published=True, tags__name__in=[tag]).select_related("series").prefetch_related("tags").order_by("-date").distinct()
    paginator = Paginator(qs, 10)
    posts = paginator.get_page(request.GET.get("page"))
    return render(request, "tag.html", {"posts": posts, "tag": tag})


def search(request):
    from django.db import connection

    query = request.GET.get("q", "").strip()
    posts = Post.objects.none()
    if query:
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
            posts = (
                Post.objects.filter(published=True)
                .annotate(rank=SearchRank(vector, sq))
                .filter(rank__gte=0.05)
                .order_by("-rank", "-date")
            )
        else:
            posts = Post.objects.filter(
                Q(title__icontains=query)
                | Q(description__icontains=query)
                | Q(content__icontains=query)
                | Q(project_tech_stack__icontains=query)
                | Q(project_method__icontains=query)
                | Q(project_experiments__icontains=query)
                | Q(project_conclusion__icontains=query),
                published=True,
            ).order_by("-date")
    if query:
        posts = posts.select_related("series").prefetch_related("tags")
    posts = Paginator(posts, 10).get_page(request.GET.get("page"))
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


def series_detail(request, slug: str):
    series = get_object_or_404(Series, slug=slug)
    posts = series.get_posts()
    return render(request, "series_detail.html", {
        "series": series,
        "posts": posts,
        "post_count": posts.count(),
    })


def post_detail(request, slug: str):
    post = get_object_or_404(Post, slug=slug, published=True)
    if post.category == "projects":
        return redirect("posts:project_detail", slug=post.slug)
    html, toc_items = render_markdown_with_toc(post.content)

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
        series_posts = list(post.series.get_posts())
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
        "html": html,
        "toc_items": toc_items,
        "giscus": giscus_config,
        "giscus_enabled": giscus_enabled,
        "series_context": series_context,
    })


def project_detail(request, slug: str):
    project = get_object_or_404(Post, slug=slug, category="projects", published=True)
    is_html_project = project.project_content_mode == "html"
    media = list(project.project_media.all())
    method_media = []
    framework_media = []
    sections = []
    method_html = experiments_html = conclusion_html = ""
    toc_items = []

    if is_html_project:
        from .html_import import sanitize_project_html
        html = sanitize_project_html(project.content)
        hero_media = None
        if project.project_cover:
            hero_media = {"url": project.project_cover.url, "title": gettext("Cover: %(title)s") % {"title": project.title}, "description": project.description}
    else:
        html, toc_items = render_markdown_with_toc(project.content)
        method_html = render_markdown_with_toc(project.project_method)[0] if project.project_method.strip() else ""
        experiments_html = render_markdown_with_toc(project.project_experiments)[0] if project.project_experiments.strip() else ""
        conclusion_html = render_markdown_with_toc(project.project_conclusion)[0] if project.project_conclusion.strip() else ""
        method_media = [item for item in media if item.section == "method"]
        framework_media = [item for item in media if item.section == "framework"]
        sections = build_media_sections(media)
        hero_media = None
        if project.project_cover:
            hero_media = {"url": project.project_cover.url, "title": gettext("Cover: %(title)s") % {"title": project.title}, "description": project.description}
        else:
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
        "html": html,
        "toc_items": toc_items,
        "is_html_project": is_html_project,
        "hero_media": hero_media,
        "method_html": method_html,
        "experiments_html": experiments_html,
        "conclusion_html": conclusion_html,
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

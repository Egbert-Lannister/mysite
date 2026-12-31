"""Staff-only comparison and correction of a saved article or project."""
import json
from collections import Counter

from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import HttpResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.urls import reverse
from django.utils import timezone
from django.views.decorators.http import require_http_methods

from .models import Post
from .translation_jobs import LEASE, PENDING, enqueue
from .translation_provider import is_configured
from .translations import TranslationDocument, save_manual


def _prefill(doc, row):
    if not row:
        return [""] * len(doc.texts)
    if row.originals == doc.texts and len(row.segments) == len(doc.texts):
        return row.segments
    # Never silently apply a changed paragraph's old translation by index.
    counts = Counter(row.originals)
    unchanged = {old: text for old, text in zip(row.originals, row.segments) if counts[old] == 1}
    return [unchanged.get(text, "") for text in doc.texts]


@require_http_methods(["GET", "POST"])
def translation_editor(request, pk):
    post = get_object_or_404(Post, pk=pk)
    model = "project" if post.category == "projects" else "post"
    if not request.user.has_perm("posts.change_" + model):
        raise PermissionDenied
    doc = TranslationDocument(post)
    row = post.translations.filter(language=doc.target).first()
    revision = row.updated_at.isoformat() if row else ""
    status = row.status if row else ""
    if row and (row.source_hash != doc.source_hash or (status in row.PUBLIC and row.originals != doc.texts)):
        status = "stale"
    if status == "running" and row.updated_at <= timezone.now() - LEASE:
        status = "interrupted"
    texts = _prefill(doc, row)
    error = ""
    preview = {}
    if request.method == "POST":
        action = request.POST.get("action")
        if request.POST.get("source_hash") != doc.source_hash or (
            action != "cancel" and request.POST.get("revision") != revision
        ):
            return HttpResponse(
                "原文或译文已更新，请保留本页修改并刷新。\n" + request.POST.get("texts", ""),
                status=409, content_type="text/plain; charset=utf-8",
            )
        try:
            if action == "generate":
                enqueue(post, allow_draft=not post.published, source_hash=doc.source_hash)
                return redirect("admin_post_translation", pk)
            if action == "cancel" and row and row.status in PENDING:
                # Heartbeats change updated_at while the stop button is visible.
                post.translations.filter(pk=row.pk, status__in=PENDING, source_hash=doc.source_hash).update(
                    status="stale", updated_at=timezone.now(),
                )
                return redirect("admin_post_translation", pk)
            if action not in ("save", "preview"):
                raise ValueError("操作无效。")
            values = json.loads(request.POST.get("texts", "[]"))
            if not isinstance(values, list) or len(values) != len(doc.texts) or not all(isinstance(t, str) for t in values):
                raise ValueError("译文段落不完整，请重新核对。")
            texts = [value.strip() for value in values]
            if action == "save":
                save_manual(post, texts, doc.source_hash, revision=revision)
                messages.success(request, "人工译文已保存，自动翻译不会覆盖本次校对。")
                return redirect("admin_post_translation", pk)
            preview = doc.render(texts)
        except (ValueError, RecursionError) as exc:
            error = str(exc) if not isinstance(exc, (json.JSONDecodeError, RecursionError)) else "译文数据格式有误。"
    elif status in ("ready", "manual"):
        try:
            preview = doc.render(texts)
        except ValueError:
            status = "stale"

    labels = dict(Post.LANGUAGE_CHOICES)
    return render(request, "admin/translation_editor.html", {
        **admin.site.each_context(request),
        "title": "双语对照与校对", "post": post, "row": row,
        "change_url": reverse("admin:posts_" + model + "_change", args=[pk]),
        "source": labels[doc.source], "target": labels[doc.target], "target_code": doc.target,
        "source_hash": doc.source_hash, "revision": revision, "configured": is_configured(),
        "pending": status in PENDING, "status": status,
        "can_generate": not (row and row.is_manual) and status not in (*PENDING, "ready"),
        "error": error, "rows": zip(doc.labels, doc.texts, texts),
        "previous": zip(row.originals, row.segments) if row and status == "stale" else None,
        "preview": preview, "show_preview": bool(preview) and request.method == "POST",
    }, status=400 if error else 200)

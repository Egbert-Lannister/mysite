"""Bilingual content uses the original renderer and replaces only its text slots."""
import re
from html import unescape

from django.db import transaction
from django.db.models import F
from django.utils.html import strip_tags

from .html_import import render_public_project_html
from .models import Post, PostTranslation
from .utils import render_markdown_with_toc


def detect_language(text):
    # Ignore markup, including highlighted code. Weigh Chinese characters
    # against words, so names such as DeepSeek don't dominate Chinese prose.
    sample = re.sub(r"<(pre|code)\b[^>]*>.*?</\1>", " ", text[:100000], flags=re.I | re.S)
    sample = re.sub(r"https?://\S+|<[^>]*>", " ", sample)
    chinese = len(re.findall(r"[\u3400-\u9fff]", sample))
    english = len(re.findall("[a-zA-Z]+", sample))
    return "zh-hans" if chinese and chinese >= english else "en"


def _render_source(post):
    project = post.category == "projects"
    if project and post.project_content_mode == "html":
        html, toc = render_public_project_html(post.content), []
    else:
        html, toc = render_markdown_with_toc(post.content)
    result = {"html": html, "toc_items": toc}
    for section in ("method", "experiments", "conclusion"):
        raw = getattr(post, "project_" + section) if project and post.project_content_mode == "structured" else ""
        result[section + "_html"] = render_markdown_with_toc(raw)[0] if raw.strip() else ""
    source = post.source_language or detect_language(post.title + "\n" + html)
    result.update(source_language=source, body_language=source)
    return result


class TranslationDocument:
    """Capture text order as well as values to reject stale or shifted translations."""

    def __init__(self, post, *, rendered=None, media=None):
        from .translation_segments import HtmlText

        if media is None and post.category == "projects" and post.project_content_mode == "structured":
            media = list(post.project_media.all())
        self.source_hash = post.translation_fingerprint(media)
        self.rendered = rendered or _render_source(post)
        self.source = self.rendered["source_language"]
        self.target = "en" if self.source == "zh-hans" else "zh-hans"
        self.texts = []
        self.labels = []
        self.headers = {}
        self.parts = {}
        self.captions = []
        for field, label in (("title", "标题"), ("description", "摘要")):
            value = getattr(post, field)
            if value.strip():
                self.headers[field] = len(self.texts)
                self.texts.append(value)
                self.labels.append(label)
        for key, label in (("html", "正文"), ("method_html", "方法"),
                           ("experiments_html", "实验"), ("conclusion_html", "结论")):
            if self.rendered[key]:
                part = HtmlText(self.rendered[key])
                self.parts[key] = (part, slice(len(self.texts), len(self.texts) + len(part.texts)))
                self.texts.extend(part.texts)
                self.labels.extend([label] * len(part.texts))
        if media:
            groups = {}
            for item in sorted(media, key=lambda obj: obj.pk):
                for field, label in (("title", "图注"), ("description", "素材说明"), ("group_name", "素材组")):
                    value = getattr(item, field)
                    if not value.strip():
                        continue
                    index = groups.get(value) if field == "group_name" else None
                    if index is None:
                        index = len(self.texts)
                        self.texts.append(value)
                        self.labels.append(label)
                        if field == "group_name":
                            groups[value] = index
                    self.captions.append((item, field, index))

    def render(self, texts):
        if not isinstance(texts, list) or len(texts) != len(self.texts):
            raise ValueError("译文段落数与原文不符。")
        if any(not isinstance(t, str) or not t.strip() or "\0" in t for t in texts):
            raise ValueError("译文不能包含空段或无效字符。")
        try:
            translated = {key: part.render(texts[span]) for key, (part, span) in self.parts.items()}
        except ValueError as exc:
            raise ValueError("正文格式校验失败，请仅填写文字，并保持换行、公式和标记不变。") from exc
        return translated

    def values(self, texts, *, manual):
        self.render(texts)
        return {
            "title": texts[self.headers["title"]] if "title" in self.headers else "",
            "description": texts[self.headers["description"]] if "description" in self.headers else "",
            "source_hash": self.source_hash, "originals": self.texts, "segments": texts,
            "status": "manual" if manual else "ready", "is_manual": manual, "error": "",
        }


def _translated_toc(toc, html):
    headings = {
        anchor: unescape(strip_tags(title))
        for anchor, title in re.findall(r'<h[1-4] id="([^"]+)">(.*?)</h[1-4]>', html, flags=re.S)
    }
    return [dict(item, title=headings.get(item["anchor"], item["title"])) for item in toc]


def localized_detail(post, language, media=None):
    rendered = _render_source(post)
    source = rendered["source_language"]
    if language == source or not post.translation_hash:
        return rendered
    row = post.translations.filter(
        language=language, status__in=PostTranslation.PUBLIC, source_hash=post.translation_hash,
    ).first()
    if row is None:
        return rendered
    doc = TranslationDocument(post, rendered=rendered, media=media)
    if doc.source_hash != row.source_hash or doc.texts != row.originals:
        return rendered
    try:
        translated = doc.render(row.segments)
    except ValueError:
        return rendered
    rendered.update(translated, body_language=row.language)
    rendered["toc_items"] = _translated_toc(rendered["toc_items"], rendered["html"])
    post.title, post.description = row.title, row.description
    for item, field, index in doc.captions:
        setattr(item, field, row.segments[index])
    return rendered


def localize_cards(posts, language):
    posts = [post for post in posts if post is not None]
    if not posts:
        return
    rows = PostTranslation.objects.filter(
        post_id__in={post.pk for post in posts}, language=language, status__in=PostTranslation.PUBLIC,
        source_hash=F("post__translation_hash"), post__published=True,
    ).values_list("post_id", "title", "description")
    translations = {pk: (title, summary) for pk, title, summary in rows}
    for post in posts:
        if post.pk in translations:
            post.title, post.description = translations[post.pk]


def translation_status(post):
    row = post.translations.only("source_hash", "status").order_by("-updated_at").first()
    if not row:
        return "尚未翻译"
    return row.get_status_display() if row.source_hash == post.translation_hash else "待更新"


def ensure_fingerprint(post, source_hash):
    # Pre-migration posts are indexed lazily at their first translation.
    if post.translation_hash != source_hash:
        Post.objects.filter(pk=post.pk).update(translation_hash=source_hash)
        post.translation_hash = source_hash


@transaction.atomic
def save_manual(post, texts, source_hash, *, revision=None):
    current = Post.objects.select_for_update().get(pk=post.pk)
    doc = TranslationDocument(current)
    if doc.source_hash != source_hash:
        raise ValueError("原文已更新，请刷新后再校对。")
    row = current.translations.select_for_update().filter(language=doc.target).first()
    if revision is not None and revision != (row.updated_at.isoformat() if row else ""):
        raise ValueError("译文已在其他页面更新，请刷新后再校对。")
    values = doc.values(texts, manual=True)
    ensure_fingerprint(current, source_hash)
    post.translation_hash = source_hash
    return PostTranslation.objects.update_or_create(
        post=current, language=doc.target, defaults={**values, "automatic": False},
    )[0]

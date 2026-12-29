from __future__ import annotations

import io
import shutil
import tempfile
import zipfile
from datetime import datetime, timezone as datetime_timezone
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.templatetags.static import static
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone, translation
from PIL import Image

from .admin_uploads import PROJECT_SESSION_KEY
from .legacy_project_fixtures import create_legacy_project_draft
from .models import Post, ProjectMedia
from .project_layout import build_media_sections, layout_media_group
from .templatetags.english_dates import english_date


def png_bytes(size=(8, 6)):
    stream = io.BytesIO()
    Image.new("RGB", size, "#2a9d66").save(stream, "PNG")
    return stream.getvalue()


def project_zip(files):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as bundle:
        for path, content in files.items():
            bundle.writestr(path, content)
    return SimpleUploadedFile("project.zip", stream.getvalue(), content_type="application/zip")


def html_zip():
    html = b'''<!doctype html><html lang="en"><head><title>Safe HTML project</title>
<meta name="description" content="A safely imported research demo"></head><body><main>
<section class="project-html-section"><h1>Safe project</h1><p>Overview text.</p>
<script>alert(1)</script><figure data-section="results" data-group="Demo experiment">
<img src="assets/demo.png" alt="Demo" onerror="alert(2)"><figcaption>Demo evidence</figcaption>
</figure></section></main></body></html>'''
    return project_zip({"index.html": html, "assets/demo.png": png_bytes((11, 7))})


def layout_item(orientation="standard", *, video=False, section="results", group="Experiment"):
    return SimpleNamespace(is_video=video, orientation=orientation, section=section, group_name=group)


class ResearchLayoutAndDateTests(TestCase):
    def test_english_dates_ignore_active_locale(self):
        value = datetime(2026, 10, 24, 12, 0, tzinfo=datetime_timezone.utc)
        with translation.override("zh-hans"):
            self.assertEqual(english_date(value), "October 24, 2026")
            self.assertEqual(english_date(value, "short"), "Oct 24, 2026")
            self.assertEqual(english_date(value, "month_year"), "Oct 2026")

    def test_rows_keep_items_and_balance_four_five_and_nine(self):
        for count, expected in ((1, [1]), (2, [2]), (3, [3]), (4, [2, 2]), (5, [3, 2]), (9, [3, 3, 3])):
            with self.subTest(count=count):
                rows = layout_media_group([layout_item() for _ in range(count)])
                self.assertEqual([row["count"] for row in rows], expected)
                self.assertEqual([len(row["items"]) for row in rows], expected)
                self.assertEqual(sum(len(row["items"]) for row in rows), count)

    def test_orientation_and_logical_groups_control_layout(self):
        rows = layout_media_group([layout_item("wide"), layout_item(), layout_item()])
        self.assertEqual([(row["frame"], row["count"]) for row in rows], [("wide", 1), ("standard", 2)])
        portraits = layout_media_group([layout_item("portrait"), layout_item("portrait")])
        self.assertEqual(portraits[0]["frame"], "portrait")
        sections = build_media_sections([layout_item(group="Bridge"), layout_item(section="comparison", group="VLM"), layout_item(section="comparison", group="VLM")])
        self.assertEqual([section["key"] for section in sections], ["results", "comparison"])
        self.assertEqual(sections[0]["groups"][0]["title"], "Bridge")
        self.assertEqual(len(sections[1]["groups"][0]["rows"][0]["items"]), 2)


class ResearchWorkflowTests(TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="research_workflow_")
        self.addCleanup(self.temporary.cleanup)
        self.media_root = Path(self.temporary.name) / "media"
        self.media_root.mkdir()
        self.settings_override = override_settings(MEDIA_ROOT=str(self.media_root))
        self.settings_override.enable()
        self.addCleanup(self.settings_override.disable)
        self.user = get_user_model().objects.create_superuser("research-admin", "research@example.com", "strong-test-password")
        self.client.force_login(self.user)

    def payload(self, slug="structured-project", title="Structured project"):
        return {
            "editor_token": self.client.session[PROJECT_SESSION_KEY]["editor_token"],
            "title": title, "slug": slug, "description": "A concise summary", "tags": "robotics, evaluation", "date": "",
            "content": "The overview states the problem.", "project_method": "The method uses a controlled pipeline.",
            "project_experiments": "Experiments compare two settings.", "project_conclusion": "The conclusion states the verified scope.",
            "project_status": "active", "project_tech_stack": "Python, Django", "github_url": "", "paper_url": "", "demo_url": "",
            "new_media_section": "results", "new_media_group": "",
        }

    def upload_html_draft(self):
        response = self.client.post(reverse("admin_project_upload"), {"import_mode": "html", "upload_file": html_zip()})
        self.assertEqual(response.status_code, 302)
        data = self.client.session.get(PROJECT_SESSION_KEY)
        self.assertIsNotNone(data)
        self.addCleanup(shutil.rmtree, data.get("staging_dir", ""), ignore_errors=True)
        return data

    def test_media_metadata_is_read_from_real_files(self):
        project = Post.objects.create(title="Metadata", slug="metadata-project", category="projects", content="body", date=timezone.now())
        image = ProjectMedia(project=project, file=ContentFile(png_bytes((13, 9)), name="figure.png"), kind="image", title="Figure")
        image.save()
        self.assertEqual((image.width, image.height), (13, 9))
        self.assertGreater(image.file_size, 0)
        video = ProjectMedia(project=project, file=ContentFile(b"demo-video", name="rollout.mp4"), kind="video", title="Rollout")
        video.save()
        self.assertEqual((video.width, video.height), (0, 0))
        self.assertEqual(video.file_size, len(b"demo-video"))

    def test_structured_page_renders_paper_sections_and_media(self):
        project = Post.objects.create(
            title="Research", slug="research-page", category="projects", content="Overview", published=True,
            project_method="Method", project_experiments="Evidence", project_conclusion="Conclusion", date=timezone.now(),
        )
        for index, title in enumerate(("Rollout A", "Rollout B"), 1):
            ProjectMedia.objects.create(project=project, file=ContentFile(b"video", name=f"rollout-{index}.mp4"), kind="video", section="results", group_name="Bridge · Seen tasks", title=title, order=index)
        response = self.client.get(reverse("posts:project_detail", args=[project.slug]))
        for text in ("01 / Overview", "02 / Approach", "03 / Evidence", "04 / Conclusion", "Experiment 01", "Bridge · Seen tasks", "Rollout A", "Rollout B"):
            self.assertContains(response, text)
        self.assertContains(response, "project-media-row-2")
        self.assertContains(response, 'playsinline preload="metadata"')

    def test_html_mode_is_sanitized_again_at_public_render(self):
        project = Post.objects.create(
            title="HTML", slug="html-render", category="projects", published=True, project_content_mode="html",
            content='<section class="project-html-section"><h2>Safe</h2><script>alert(9)</script><img src="/media/example.png" onerror="alert(8)"></section>', date=timezone.now(),
        )
        response = self.client.get(reverse("posts:project_detail", args=[project.slug]))
        self.assertContains(response, "HTML package")
        self.assertContains(response, "<h2>Safe</h2>", html=True)
        self.assertNotContains(response, "alert(9)")
        self.assertNotContains(response, "onerror=")

    def test_existing_structured_draft_keeps_its_sections(self):
        editor = self.client.get(create_legacy_project_draft(self))
        for field in ("id_content", "id_project_method", "id_project_experiments", "id_project_conclusion"):
            self.assertContains(editor, field)
        for text in ("01 · 基本信息", "05 · 媒体与自动布局", "06 · Overview", "07 · Method", "08 · Experiments", "由 Overview 生成摘要"):
            self.assertContains(editor, text)
        response = self.client.post(reverse("admin_project_upload_preview"), {**self.payload(), "action": "draft"})
        self.assertEqual(response.status_code, 302)
        project = Post.objects.get(slug="structured-project")
        self.assertEqual(project.category, "projects")
        self.assertFalse(project.published)
        self.assertEqual(project.project_content_mode, "structured")
        self.assertEqual(project.project_method, "The method uses a controlled pipeline.")
        self.assertEqual(project.project_conclusion, "The conclusion states the verified scope.")

    def test_html_upload_preview_publish_and_public_delivery(self):
        self.upload_html_draft()
        preview = self.client.get(reverse("admin_project_upload_preview"))
        self.assertContains(preview, "已清理的页面")
        self.assertNotContains(preview, "alert(1)")
        response = self.client.post(reverse("admin_project_upload_preview"), {**self.payload("safe-html-project", "Safe HTML project"), "action": "publish"})
        self.assertEqual(response.status_code, 302)
        project = Post.objects.get(slug="safe-html-project")
        self.assertTrue(project.published)
        self.assertEqual(project.project_content_mode, "html")
        self.assertEqual(project.project_media.count(), 1)
        media = project.project_media.get()
        self.assertEqual((media.width, media.height), (11, 7))
        self.assertIn(media.file.url, project.content)
        public = self.client.get(reverse("posts:project_detail", args=[project.slug]))
        self.assertContains(public, media.file.url)
        self.assertContains(public, "Demo evidence")
        self.assertNotContains(public, "alert(1)")
        self.assertNotContains(public, "onerror=")
        self.assertNotIn(PROJECT_SESSION_KEY, self.client.session)

    def test_project_add_shows_one_upload_control_and_manual_editor(self):
        page = self.client.get(reverse("admin:posts_project_add"), follow=True)
        self.assertRedirects(page, reverse("admin_project_upload"))
        self.assertContains(page, 'name="upload_file"', count=1)
        self.assertContains(page, 'accept=".zip,.md"')
        self.assertContains(page, reverse("admin_project_upload_blank"))
        self.assertContains(page, "从空白项目开始")
        self.assertNotContains(page, "手动结构化创建")
        self.assertNotIn(PROJECT_SESSION_KEY, self.client.session)

    @override_settings(FILE_UPLOAD_MAX_MEMORY_SIZE=1)
    def test_direct_html_zip_preserves_layout_and_animation_through_publish(self):
        gif = io.BytesIO()
        Image.new("RGB", (12, 8), "red").save(
            gif, "GIF", save_all=True, append_images=[Image.new("RGB", (12, 8), "blue")], loop=0,
        )
        body = (
            '<section class="project-html-section"><h2>研究与验证</h2>'
            '<div class="project-html-grid"><figure class="project-html-media">'
            '<img src="assets/demo.gif" width="520" loading="eager" alt="研究动画">'
            '<figcaption class="project-html-caption">图 1　研究进程</figcaption></figure>'
            '<div><p><em>反馈</em><br><strong>下一步</strong></p>'
            '<ol><li>研究</li><li>验证</li></ol></div></div></section>'
        )
        html = (
            '<!doctype html><html lang="zh-CN"><head><title>Demo</title>'
            '<meta name="description" content="项目摘要"></head><body>'
            + body + '<script>badScript()</script></body></html>'
        )
        upload = self.client.post(reverse("admin_project_upload"), {
            "upload_file": project_zip({"index.html": html, "assets/demo.gif": gif.getvalue()}),
        })
        self.assertEqual(upload.status_code, 302)
        data = self.client.session[PROJECT_SESSION_KEY]
        self.addCleanup(shutil.rmtree, data["staging_dir"], ignore_errors=True)
        self.assertEqual((data["title"], data["description"]), ("Demo", "项目摘要"))
        self.assertEqual(data["content"], body)
        preview = self.client.get(upload.url)
        asset_url = preview.context["media_items"][0]["preview_url"]
        self.assertContains(preview, body.replace("assets/demo.gif", asset_url))
        self.assertEqual(b"".join(self.client.get(asset_url).streaming_content), gif.getvalue())
        save = self.client.post(upload.url, {
            "editor_token": data["editor_token"], "_draft_revision": preview.wsgi_request.autosave_revision,
            "title": data["title"], "description": data["description"], "project_status": "active",
            "action": "publish",
        })
        self.assertEqual(save.status_code, 302)
        project = Post.objects.get(title="Demo")
        self.assertEqual(project.project_content_mode, "html")
        media = project.project_media.get()
        with media.file.open("rb") as stream:
            self.assertEqual(stream.read(), gif.getvalue())
        self.assertEqual(project.content, body.replace("assets/demo.gif", media.file.url))
        public = self.client.get(project.get_absolute_url())
        self.assertContains(public, project.content)
        for page in (preview, self.client.get(save.url), public):
            self.assertContains(page, static("css/project-html.css"))
            self.assertNotContains(page, "badScript()")

    def test_auto_detects_wrapped_html_with_system_metadata(self):
        upload = self.client.post(reverse("admin_project_upload"), {
            "import_mode": "auto", "upload_file": project_zip({
                "__MACOSX/demo/._index.html": b"metadata", ".DS_Store": b"", "Thumbs.db": b"",
                "demo/index.html": '<p>Body</p><img src="assets/demo.png">',
                "demo/assets/demo.png": png_bytes(),
            }),
        })
        self.assertEqual(upload.status_code, 302)
        data = self.client.session[PROJECT_SESSION_KEY]
        self.addCleanup(shutil.rmtree, data["staging_dir"], ignore_errors=True)
        self.assertEqual(data["mode"], "project_html")
        self.assertEqual(len(data["project_media"]), 1)
        self.assertFalse((Path(data["staging_dir"]) / "content" / "__MACOSX").exists())

    def test_default_upload_keeps_markdown_and_nested_zip_support(self):
        md = b"# Markdown project\n\nBody"
        for file in (
            SimpleUploadedFile("project.md", md),
            project_zip({"demo/project.md": md}),
            project_zip({"export.zip": project_zip({"project.md": md}).read()}),
        ):
            with self.subTest(name=file.name):
                upload = self.client.post(reverse("admin_project_upload"), {"upload_file": file})
                self.assertEqual(upload.status_code, 302)
                data = self.client.session[PROJECT_SESSION_KEY]
                if data["staging_dir"]:
                    self.addCleanup(shutil.rmtree, data["staging_dir"], ignore_errors=True)
                self.assertEqual(data["mode"], "project_upload")
                self.assertEqual(data["project_content_mode"], "markdown")
                self.assertIn("Body", data["content"])

    def assert_single_editor(self, page):
        self.assertTemplateUsed(page, "admin/upload_preview.html")
        self.assertContains(page, 'id="id_content"', count=1)
        self.assertContains(page, reverse("admin_project_upload_inline_image"))
        self.assertContains(page, reverse("admin_project_upload_autosave"))
        for text in ("data-atomic-editor-form", "实时预览", "标签页全屏", "生成摘要建议",
                     "id_github_url", "id_project_status", "id_series", "发布项目"):
            self.assertContains(page, text)
        for text in ("id_project_method", "id_project_experiments", "id_new_media_files",
                     "媒体与自动布局", "id_category", "06 · Overview"):
            self.assertNotContains(page, text)

    def test_blank_project_uses_article_editor_and_project_autosave(self):
        url = self.client.get(reverse("admin_project_upload_blank")).url
        page = self.client.get(url)
        self.assert_single_editor(page)
        token = page.context["data"]["editor_token"]
        fields = {
            "editor_token": token, "title": "Online project", "project_status": "active",
            "content": "## 自定义章节\n\n**重点**", "github_url": "https://github.com/example/repo",
            "project_tech_stack": "Python, Django", "project_featured": "1",
        }
        autosave = self.client.post(reverse("admin_project_upload_autosave"), {
            **fields, "_autosave_revision": page.wsgi_request.autosave_revision,
        })
        self.assertTrue(autosave.json()["ok"])
        reopened = self.client.get(url)
        self.assertContains(reopened, "<strong>重点</strong>")
        self.assertContains(reopened, fields["github_url"])
        save = self.client.post(url, {
            **fields, "action": "publish", "_draft_revision": autosave.json()["updated_at"],
            "category": "notes", "project_method": "Ignored",
        })
        project = Post.objects.get(title=fields["title"])
        self.assertEqual(project.category, "projects")
        self.assertEqual(project.project_content_mode, "markdown")
        self.assertEqual(project.project_method, "")
        self.assertTrue(project.project_featured)
        self.assertEqual(project.github_url, fields["github_url"])
        self.assertEqual(project.content, fields["content"])
        self.assertRedirects(save, reverse("admin:posts_project_change", args=[project.pk]))
        edit = self.client.get(save.url)
        self.assertContains(edit, "Markdown 正文")
        self.assertNotContains(edit, "id_project_method")
        public = self.client.get(project.get_absolute_url())
        self.assertContains(public, "<strong>重点</strong>")
        self.assertContains(public, fields["github_url"])
        self.assertNotContains(public, "01 / Overview")
        self.assertNotContains(public, "project-paper-nav")
        self.assertIn(project, self.client.get(reverse("posts:index")).context["posts"])

    def test_project_zip_inline_media_follow_edited_body_and_stay_private_in_drafts(self):
        md = (
            "---\ntitle: My project\nseries: Guides\nseries_order: 2\n"
            "project_method: More details\n---\n"
            "![shot](assets/shot.png)\n\n[demo](assets/demo.mp4)\n\n[old](old.mp4)"
        )
        upload = self.client.post(reverse("admin_project_upload"), {
            "import_mode": "markdown",
            "upload_file": project_zip({
                "sample/project.md": md, "sample/assets/shot.png": png_bytes(),
                "sample/assets/demo.mp4": b"demo", "sample/old.mp4": b"old",
            }),
        })
        self.assertEqual(upload.status_code, 302)
        data = self.client.session[PROJECT_SESSION_KEY]
        self.addCleanup(shutil.rmtree, data["staging_dir"], ignore_errors=True)
        page = self.client.get(upload.url)
        self.assert_single_editor(page)
        self.assertContains(page, "More details")
        self.assertIn("/admin/project-upload/asset/", page.context["preview_html"])
        changed = data["content"].replace("[old](old.mp4)", "[again](assets/demo.mp4)")
        save = self.client.post(upload.url, {
            "title": data["title"], "editor_token": data["editor_token"], "action": "draft",
            "content": changed, "project_status": "active", "series": data["series"],
            "series_order": data["series_order"],
        })
        self.assertEqual(save.status_code, 302)
        project = Post.objects.get(title=data["title"])
        self.assertFalse(project.published)
        self.assertEqual(project.series.title, "Guides")
        self.assertEqual(project.series_order, 2)
        self.assertIn("## Method\n\nMore details", project.content)
        self.assertNotIn("/admin/project-upload/asset/", project.content)
        self.assertIn("/admin/draft-media/posts/", project.content)
        video = project.project_media.get()
        self.assertEqual(video.kind, "video")
        self.assertIn("/admin/draft-media/projects/", video.file.url)
        self.assertEqual(project.content.count(video.file.url), 2)
        self.assertFalse(any(self.media_root.rglob("*.mp4")))
        self.assertNotContains(self.client.get(reverse("posts:index")), data["title"])

    def test_auto_rejects_ambiguous_broken_and_incomplete_packages_without_a_draft(self):
        for file, error in (
            (project_zip({"index.html": "<p>Hi</p>", "project.md": "# Hi"}), "只保留一种正文格式"),
            (project_zip({"image.png": png_bytes()}), "index.html 或 .md"),
            (project_zip({"index.html": '<img src="missing.webp">'}), "missing.webp"),
            (project_zip({"index.html": "<p>Hi</p>", "main.js": "bad()"}), "不支持的文件"),
            (SimpleUploadedFile("broken.zip", b"broken"), "无效、损坏或不受支持的 ZIP"),
        ):
            with self.subTest(error=error):
                response = self.client.post(reverse("admin_project_upload"), {"upload_file": file})
                self.assertContains(response, error, status_code=400)
                self.assertNotIn(PROJECT_SESSION_KEY, self.client.session)

    def test_html_save_failure_rolls_back_database_and_storage(self):
        self.upload_html_draft()
        with patch("posts.admin_uploads.ProjectMedia.save", side_effect=RuntimeError("simulated failure")):
            response = self.client.post(reverse("admin_project_upload_preview"), {**self.payload("html-rollback", "HTML rollback"), "action": "publish"})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Post.objects.filter(slug="html-rollback").exists())
        self.assertEqual(list(self.media_root.rglob("*.png")), [])
        self.assertIn(PROJECT_SESSION_KEY, self.client.session)

    def test_html_duplicate_slug_never_overwrites_existing_project(self):
        existing = Post.objects.create(title="Existing", slug="existing-project", category="projects", content="Keep me", date=timezone.now())
        self.upload_html_draft()
        response = self.client.post(reverse("admin_project_upload_preview"), {**self.payload(existing.slug, "Replacement"), "action": "publish"})
        self.assertEqual(response.status_code, 400)
        existing.refresh_from_db()
        self.assertEqual(existing.content, "Keep me")
        self.assertEqual(Post.objects.filter(slug=existing.slug).count(), 1)

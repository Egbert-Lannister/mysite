"""Regression tests for legacy admin upload cleanup and HTML save sanitizing."""

from __future__ import annotations

import io
import tempfile
from pathlib import Path

from django.contrib import admin
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.utils import timezone

from .admin import PostAdminForm, ProjectAdmin
from .models import Post, Project, Series


class LegacyUploadFieldRemovalTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_user(
            "legacy-change-only", "legacy@example.invalid", "password", is_staff=True,
        )
        self.user.user_permissions.add(Permission.objects.get(codename="change_post"))
        self.article = Post.objects.create(
            title="Original article", slug="original-article", content="Original body",
            category="engineering", date=timezone.now(), published=True,
        )
        self.client = Client()
        self.client.force_login(self.user)

    def test_upload_field_is_no_longer_part_of_the_admin_form(self):
        self.assertNotIn("upload_file", PostAdminForm.base_fields)
        page = self.client.get(f"/admin/posts/post/{self.article.pk}/change/")
        self.assertNotIn('name="upload_file"', page.content.decode("utf-8"))

    def test_change_only_user_cannot_use_upload_file_to_create_a_project(self):
        upload = SimpleUploadedFile(
            "project.md",
            b"---\ntitle: Converted project\nslug: converted-project\ncategory: projects\n---\n\nProject body",
        )
        response = self.client.post(
            f"/admin/posts/post/{self.article.pk}/change/",
            {
                "title": "Original article",
                "slug": "original-article",
                "description": "",
                "content": "Original body",
                "date_0": self.article.date.strftime("%Y-%m-%d"),
                "date_1": self.article.date.strftime("%H:%M:%S"),
                "category": "engineering",
                "tags": "",
                "published": "on",
                "series": "",
                "series_order": "",
                "upload_file": upload,
            },
        )
        self.assertEqual(response.status_code, 302)
        self.article.refresh_from_db()
        self.assertEqual(self.article.category, "engineering")
        self.assertEqual(self.article.title, "Original article")
        self.assertFalse(Post.objects.filter(slug="converted-project").exists())
        self.assertFalse(self.user.has_perm("posts.add_project"))


class HtmlProjectAdminSaveTests(TestCase):
    def test_project_admin_sanitizes_stored_html_before_saving(self):
        project = Project(
            title="HTML project", slug="html-project",
            content='<section class="project-html-section"><h2>Safe</h2><script>alert(1)</script>'
                    '<img src="/media/example.png" onerror="alert(2)"></section>',
            category="projects", project_content_mode="html", date=timezone.now(),
        )
        model_admin = ProjectAdmin(Project, admin.site)
        model_admin.save_model(None, project, None, False)
        project.refresh_from_db()
        self.assertEqual(project.category, "projects")
        self.assertEqual(project.project_content_mode, "html")
        self.assertIn("<h2>Safe</h2>", project.content)
        self.assertNotIn("<script", project.content)
        self.assertNotIn("onerror", project.content)


class ArticleFrontMatterSeriesTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            "series-uploader", "series-uploader@example.invalid", "password",
        )
        self.client = Client()
        self.client.force_login(self.user)

    def test_article_front_matter_series_is_selected_and_saved(self):
        markdown = (
            "---\n"
            "title: Series Article\n"
            "category: notes\n"
            "series: Imported Series\n"
            "series_order: 2\n"
            "---\n\nBody"
        )
        response = self.client.post(
            "/admin/upload/",
            {"upload_file": SimpleUploadedFile("series.md", markdown.encode("utf-8"))},
        )
        self.assertEqual(response.status_code, 302)
        draft = self.client.session["upload_preview"]
        series = Series.objects.get(title="Imported Series")
        self.assertEqual(draft["series"], series.pk)
        self.assertEqual(draft["series_order"], "2")

        save = self.client.post(
            "/admin/upload/preview/",
            {
                "editor_token": draft["editor_token"],
                "title": draft["title"],
                "slug": "series-article",
                "description": "",
                "category": "notes",
                "tags": "",
                "date": "",
                "content": draft["content"],
                "series": str(series.pk),
                "series_order": "2",
                "action": "publish",
            },
        )
        self.assertEqual(save.status_code, 302)
        post = Post.objects.get(slug="series-article")
        self.assertEqual(post.series, series)
        self.assertEqual(post.series_order, 2)


class UploadErrorHandlingTests(TestCase):
    def setUp(self):
        self.user = get_user_model().objects.create_superuser(
            "upload-errors", "upload-errors@example.invalid", "password",
        )
        self.client = Client()
        self.client.force_login(self.user)

    def test_corrupt_zip_and_malformed_yaml_return_form_errors_not_500(self):
        cases = [
            ("/admin/upload/", {"upload_file": SimpleUploadedFile("broken.zip", b"not a zip")}, "无效、损坏或不受支持的 ZIP"),
            (
                "/admin/upload/",
                {"upload_file": SimpleUploadedFile("bad.md", b"---\ntitle: [unterminated\n---\nBody")},
                "YAML front matter 格式无效",
            ),
            (
                "/admin/project-upload/",
                {
                    "import_mode": "markdown",
                    "upload_file": SimpleUploadedFile("broken.zip", b"not a zip"),
                },
                "无效、损坏或不受支持的 ZIP",
            ),
            (
                "/admin/project-upload/",
                {
                    "import_mode": "markdown",
                    "upload_file": SimpleUploadedFile("bad.md", b"---\ntitle: [unterminated\n---\nBody"),
                },
                "YAML front matter 格式无效",
            ),
        ]
        for url, payload, message in cases:
            with self.subTest(url=url, message=message):
                response = self.client.post(url, payload)
                self.assertEqual(response.status_code, 400)
                self.assertContains(response, message, status_code=400)
                self.assertNotIn("upload_preview", self.client.session)
                self.assertNotIn("project_upload_preview", self.client.session)


class PrivatizeDraftMediaCommandTests(TestCase):
    def test_existing_public_draft_media_is_migrated_to_private_storage(self):
        with tempfile.TemporaryDirectory(prefix="privatize_draft_") as root:
            root = Path(root)
            media_root = root / "media"
            public_dir = media_root / "posts" / "legacy-draft"
            public_dir.mkdir(parents=True)
            (public_dir / "figure.png").write_bytes(b"already-public-before-fix")
            with override_settings(MEDIA_ROOT=media_root):
                post = Post.objects.create(
                    title="Legacy draft", slug="legacy-draft", category="notes",
                    content="![figure](/media/posts/legacy-draft/figure.png)",
                    date=timezone.now(), published=False,
                )
                call_command("privatize_draft_media", slug=["legacy-draft"], stdout=io.StringIO())
                post.refresh_from_db()
                private_file = root / "private_media" / "posts" / "legacy-draft" / "figure.png"
                self.assertTrue(private_file.is_file())
                self.assertFalse((public_dir / "figure.png").exists())
                self.assertIn("/admin/draft-media/posts/legacy-draft/figure.png", post.content)

    def test_dry_run_lists_posts_without_moving_anything(self):
        with tempfile.TemporaryDirectory(prefix="privatize_dry_") as root:
            root = Path(root)
            media_root = root / "media"
            public_dir = media_root / "posts" / "dry-draft"
            public_dir.mkdir(parents=True)
            public_file = public_dir / "figure.png"
            public_file.write_bytes(b"public")
            with override_settings(MEDIA_ROOT=media_root):
                Post.objects.create(
                    title="Dry draft", slug="dry-draft", category="notes",
                    content="![figure](/media/posts/dry-draft/figure.png)",
                    date=timezone.now(), published=False,
                )
                output = io.StringIO()
                call_command("privatize_draft_media", "--dry-run", stdout=output)
                self.assertIn("Would privatize", output.getvalue())
                self.assertTrue(public_file.exists())
                self.assertFalse((root / "private_media" / "posts" / "dry-draft" / "figure.png").exists())

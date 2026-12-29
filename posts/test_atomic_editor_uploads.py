"""Tests for the Atomic Editor drag/paste image upload endpoints and mounts."""

from __future__ import annotations

import io
import shutil
import tempfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.templatetags.static import static
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .admin_uploads import (
    ARTICLE_SESSION_KEY,
    PROJECT_SESSION_KEY,
)
from .legacy_project_fixtures import create_legacy_project_draft
from .models import Post, UploadDraft
from .storage import media_storage, privatize_post_media, publish_post_media
from .test_upload_draft_persistence import project_payload
from .utils import render_markdown_with_toc


def png_bytes(color="navy"):
    stream = io.BytesIO()
    Image.new("RGB", (8, 5), color).save(stream, "PNG")
    return stream.getvalue()


def image_upload(name="dropped.png", color="red"):
    return SimpleUploadedFile(name, png_bytes(color), content_type="image/png")


class AtomicEditorUploadBase(TestCase):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_superuser(
            "atomic-admin", "atomic-admin@example.invalid", "pw"
        )
        self.client.force_login(self.user)
        self.temporary = tempfile.TemporaryDirectory(prefix="atomic_editor_")
        self.addCleanup(self.temporary.cleanup)
        self.media_root = Path(self.temporary.name) / "media"
        self.private_root = Path(self.temporary.name) / "private_media"
        self.media_override = override_settings(
            MEDIA_ROOT=self.media_root,
            PRIVATE_MEDIA_ROOT=self.private_root,
        )
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.staging_paths = []
        self.addCleanup(self._cleanup_staging)

    def _cleanup_staging(self):
        for value in self.staging_paths:
            shutil.rmtree(value, ignore_errors=True)

    def tearDown(self):
        # Collect paths before TestCase rolls the database back in _post_teardown.
        for data in UploadDraft.objects.values_list("data", flat=True):
            if isinstance(data, dict) and data.get("staging_dir"):
                self.staging_paths.append(data["staging_dir"])
        super().tearDown()

    def remember_staging(self, token):
        row = UploadDraft.objects.filter(token=token).first()
        if row and isinstance(row.data, dict):
            value = row.data.get("staging_dir", "")
            if value:
                self.staging_paths.append(value)

    def blank_article(self):
        response = self.client.get(reverse("admin_upload_blank"))
        self.assertEqual(response.status_code, 302)
        data = self.client.session[ARTICLE_SESSION_KEY]
        self.remember_staging(data["editor_token"])
        return data

    def blank_project(self):
        response = self.client.get(reverse("admin_project_upload_blank"))
        self.assertEqual(response.status_code, 302)
        data = self.client.session[PROJECT_SESSION_KEY]
        self.remember_staging(data["editor_token"])
        return data


class DraftInlineImageTests(AtomicEditorUploadBase):
    def test_article_drag_upload_adds_staging_asset_and_preview_rewrites_it(self):
        data = self.blank_article()
        token = data["editor_token"]
        response = self.client.post(
            reverse("admin_upload_inline_image"),
            {"editor_token": token, "image": image_upload("My Photo.png")},
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertRegex(payload["path"], r"^inline/[0-9a-f]{32}/my-photo\.png$")
        self.assertIn("![My Photo](", payload["markdown"])
        self.assertTrue(
            payload["preview_url"].startswith(f"/admin/upload/asset/{token}/")
        )
        self.assertIn(payload["preview_url"], payload["preview_markdown"])

        row = UploadDraft.objects.get(token=token)
        self.assertIn(payload["path"], [item["path"] for item in row.data["assets"]])
        staging = Path(row.data["staging_dir"])
        self.assertTrue((staging / payload["path"]).is_file())
        self.assertTrue((staging / payload["path"]).is_relative_to(staging))
        self.assertEqual(list(Path(self.media_root).glob("**/*")), [])
        self.assertFalse(Post.objects.filter(title__contains="My Photo").exists())

        preview = self.client.post(
            reverse("admin_post_preview_markdown"),
            {"editor_token": token, "content": payload["markdown"]},
        )
        self.assertEqual(preview.status_code, 200)
        html = preview.json()["html"]
        self.assertIn(f"/admin/upload/asset/{token}/{payload['path']}", html)
        self.assertIn("My Photo", html)

    def test_project_drag_upload_uses_inline_asset_not_project_gallery(self):
        data = self.blank_project()
        token = data["editor_token"]
        response = self.client.post(
            reverse("admin_project_upload_inline_image"),
            {
                "editor_token": token,
                "image": image_upload("架构 图.png"),
            },
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertTrue(
            payload["preview_url"].startswith(f"/admin/project-upload/asset/{token}/")
        )
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.data["project_media"], [])
        self.assertEqual(len(row.data["assets"]), 1)
        self.assertEqual(row.data["assets"][0]["path"], payload["path"])
        self.assertIn("架构 图", payload["markdown"])

        preview = self.client.post(
            reverse("admin_post_preview_markdown"),
            {"editor_token": token, "content": payload["markdown"]},
        )
        self.assertEqual(preview.status_code, 200)
        self.assertIn(
            f"/admin/project-upload/asset/{token}/{payload['path']}",
            preview.json()["html"],
        )

    def test_unknown_foreign_token_is_rejected_without_leaking(self):
        data = self.blank_article()
        token = data["editor_token"]
        other = get_user_model().objects.create_superuser(
            "atomic-other", "atomic-other@example.invalid", "pw"
        )
        other_client = Client()
        other_client.force_login(other)
        response = other_client.post(
            reverse("admin_upload_inline_image"),
            {"editor_token": token, "image": image_upload()},
        )
        self.assertEqual(response.status_code, 404)
        self.assertFalse(response.json()["ok"])
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.data["assets"], [])

        unknown = self.client.post(
            reverse("admin_upload_inline_image"),
            {"editor_token": "f" * 32, "image": image_upload()},
        )
        self.assertEqual(unknown.status_code, 404)
        self.assertFalse(unknown.json()["ok"])

    def test_upload_requires_csrf_post_and_a_valid_image(self):
        data = self.blank_article()
        token = data["editor_token"]
        get_response = self.client.get(reverse("admin_upload_inline_image"))
        self.assertEqual(get_response.status_code, 405)

        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        no_csrf = csrf_client.post(
            reverse("admin_upload_inline_image"),
            {"editor_token": token, "image": image_upload()},
        )
        self.assertEqual(no_csrf.status_code, 403)

        not_image = self.client.post(
            reverse("admin_upload_inline_image"),
            {
                "editor_token": token,
                "image": SimpleUploadedFile("note.txt", b"plain text", content_type="text/plain"),
            },
        )
        self.assertEqual(not_image.status_code, 400)
        self.assertIn("不支持", not_image.json()["error"])

        fake_png = self.client.post(
            reverse("admin_upload_inline_image"),
            {
                "editor_token": token,
                "image": SimpleUploadedFile("fake.png", b"not an image", content_type="image/png"),
            },
        )
        self.assertEqual(fake_png.status_code, 400)
        self.assertFalse(fake_png.json()["ok"])
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.data.get("assets", []), [])

    def test_upload_rejects_content_over_the_size_limit(self):
        data = self.blank_article()
        with override_settings(UPLOAD_MAX_FILE_SIZE=10):
            response = self.client.post(
                reverse("admin_upload_inline_image"),
                {"editor_token": data["editor_token"], "image": image_upload()},
            )
        self.assertEqual(response.status_code, 400)
        self.assertIn("过大", response.json()["error"])

    def test_project_save_rewrites_dragged_inline_asset_to_private_media(self):
        data = self.blank_project()
        token = data["editor_token"]
        upload = self.client.post(
            reverse("admin_project_upload_inline_image"),
            {"editor_token": token, "image": image_upload("Project inline.png")},
        )
        self.assertEqual(upload.status_code, 200, upload.content)
        markdown = upload.json()["markdown"]
        payload = project_payload(
            data,
            title="Atomic Inline Project",
            slug="atomic-inline-project",
            content=markdown,
            action="draft",
        )
        saved = self.client.post(reverse("admin_project_upload_preview"), payload)
        self.assertEqual(saved.status_code, 302, saved.content)
        post = Post.objects.get(slug="atomic-inline-project")
        self.assertIn("/admin/draft-media/posts/atomic-inline-project/", post.content)
        self.assertIn("project-inline", post.content)
        self.assertEqual(post.project_media.count(), 0)


class StandardAdminInlineImageTests(AtomicEditorUploadBase):
    def make_post(self, published):
        return Post.objects.create(
            title="Atomic upload test",
            slug="atomic-upload-test",
            category="notes",
            content="",
            description="",
            published=published,
            date=timezone.now(),
        )

    def test_upload_to_existing_draft_stays_private_and_migrates_on_publish(self):
        post = self.make_post(published=False)
        response = self.client.post(
            reverse("admin_post_inline_image"),
            {"post_id": str(post.pk), "image": image_upload("Draft Shot.png")},
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["url"].startswith("/admin/draft-media/posts/atomic-upload-test/inline/"))
        relative = payload["url"].removeprefix("/admin/draft-media/")
        self.assertTrue((self.private_root / relative).is_file())
        self.assertFalse((self.media_root / relative).exists())
        preview_response = self.client.get(payload["url"])
        self.assertEqual(preview_response.status_code, 200)
        # Consume and close the FileResponse before Windows tries to move the
        # still-open file when the draft is published.
        b"".join(preview_response.streaming_content)
        preview_response.close()
        self.assertIn(f"![Draft Shot]({payload['url']})", payload["markdown"])

        post.content = payload["markdown"]
        post.save(update_fields=["content", "updated_at"])
        self.assertTrue(publish_post_media(post))
        post.refresh_from_db()
        public_url = "/media/" + relative
        self.assertIn(public_url, post.content)
        self.assertTrue((self.media_root / relative).is_file())
        self.assertFalse((self.private_root / relative).exists())

    def test_upload_to_published_post_writes_public_media(self):
        post = self.make_post(published=True)
        response = self.client.post(
            reverse("admin_post_inline_image"),
            {"post_id": str(post.pk), "image": image_upload("Public Shot.png")},
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertTrue(payload["url"].startswith("/media/posts/atomic-upload-test/inline/"))
        relative = payload["url"].removeprefix("/media/")
        self.assertTrue((self.media_root / relative).is_file())
        self.assertFalse((self.private_root / relative).exists())

    def test_upload_permissions_errors_and_missing_post(self):
        post = self.make_post(published=True)
        staff = get_user_model().objects.create_user(
            "atomic-no-perms", "atomic-no-perms@example.invalid", "pw", is_staff=True
        )
        no_perm_client = Client()
        no_perm_client.force_login(staff)
        forbidden = no_perm_client.post(
            reverse("admin_post_inline_image"),
            {"post_id": str(post.pk), "image": image_upload()},
        )
        self.assertEqual(forbidden.status_code, 403)

        missing = self.client.post(
            reverse("admin_post_inline_image"),
            {"post_id": "999999", "image": image_upload()},
        )
        self.assertEqual(missing.status_code, 404)
        invalid_id = self.client.post(
            reverse("admin_post_inline_image"),
            {"image": image_upload()},
        )
        self.assertEqual(invalid_id.status_code, 400)
        bad_file = self.client.post(
            reverse("admin_post_inline_image"),
            {
                "post_id": str(post.pk),
                "image": SimpleUploadedFile("bad.png", b"bad", content_type="image/png"),
            },
        )
        self.assertEqual(bad_file.status_code, 400)


class AtomicEditorMountTests(AtomicEditorUploadBase):
    def test_preview_pages_load_bundle_and_expose_upload_endpoints(self):
        article_token = self.blank_article()["editor_token"]
        article_page = self.client.get(
            reverse("admin_upload_preview") + f"?draft={article_token}"
        )
        self.assertEqual(article_page.status_code, 200)
        self.assertContains(article_page, static("admin/atomic-editor/atomic-editor.js"))
        self.assertContains(article_page, 'data-atomic-editor-form')
        self.assertContains(article_page, reverse("admin_upload_inline_image"))

        project_token = self.blank_project()["editor_token"]
        project_page = self.client.get(
            reverse("admin_project_upload_preview") + f"?draft={project_token}"
        )
        self.assertEqual(project_page.status_code, 200)
        self.assertContains(project_page, static("admin/atomic-editor/atomic-editor.js"))
        self.assertContains(project_page, reverse("admin_project_upload_inline_image"))
        self.assertContains(project_page, 'data-atomic-editor-form')

    def test_standard_admin_change_form_loads_bundle_and_upload_metadata(self):
        post = Post.objects.create(
            title="Admin mount",
            slug="admin-mount",
            category="notes",
            content="# Body",
            description="",
            published=True,
            date=timezone.now(),
        )
        page = self.client.get(reverse("admin:posts_post_change", args=[post.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, static("admin/atomic-editor/atomic-editor.js"))
        self.assertContains(page, reverse("admin_post_inline_image"))
        self.assertContains(page, f'name="atomic-post-id" content="{post.pk}"')


class ImageGridMarkdownTests(TestCase):
    def test_image_only_table_gets_gallery_class_and_drops_empty_body_rows(self):
        markdown = (
            "| ![a](https://example.invalid/a.png) | ![b](https://example.invalid/b.png) |\n"
            "| --- | --- |\n"
        )
        html, _ = render_markdown_with_toc(markdown)
        self.assertIn('class="image-grid-table"', html)
        self.assertEqual(html.count("<img"), 2)
        # Python-Markdown adds an empty body row to a header-only table; the
        # gallery marker removes it so CSS has no phantom row.
        self.assertNotIn("<td></td>", html)

    def test_six_image_table_is_marked_as_gallery(self):
        cells = " | ".join(
            f"![i{index}](https://example.invalid/{index}.png)" for index in range(3)
        )
        markdown = f"| {cells} |\n| --- | --- | --- |\n| {cells} |\n"
        html, _ = render_markdown_with_toc(markdown)
        self.assertIn('class="image-grid-table"', html)
        self.assertEqual(html.count("<img"), 6)
        self.assertEqual(html.count("<tr>"), 2)

    def test_table_mixing_images_and_text_is_not_turned_into_a_gallery(self):
        markdown = (
            "| ![a](https://example.invalid/a.png) | caption |\n"
            "| --- | --- |\n"
            "| text | ![b](https://example.invalid/b.png) |\n"
        )
        html, _ = render_markdown_with_toc(markdown)
        self.assertNotIn("image-grid-table", html)


class CustomGalleryMarkdownTests(TestCase):
    def test_comment_fenced_gallery_renders_as_semantic_grid(self):
        markdown = (
            "<!-- atomic-gallery:start cols=3 -->\n"
            "<!-- ![Photo 1](/media/a.png) -->\n"
            "<!-- ![Photo 2](/media/b.png) {span=2} -->\n"
            "<!-- ![Photo 3](/media/c.png) -->\n"
            "<!-- atomic-gallery:end -->\n"
        )
        html, _ = render_markdown_with_toc(markdown)
        self.assertNotIn("<table", html)
        self.assertNotIn("<!--", html)
        self.assertIn('class="atomic-gallery cols-3"', html)
        self.assertIn('class="atomic-gallery-item span-2"', html)
        self.assertEqual(html.count("<img"), 3)
        self.assertIn('class="atomic-gallery-caption">Photo 2</span>', html)

    def test_gallery_alt_and_url_are_sanitized(self):
        markdown = (
            "<!-- atomic-gallery:start cols=2 -->\n"
            '<!-- ![<script>alert(1)</script>](/media/a.png) -->\n'
            "<!-- ![ok](javascript:alert) -->\n"
            "<!-- atomic-gallery:end -->\n"
        )
        html, _ = render_markdown_with_toc(markdown)
        self.assertNotIn("<script", html)
        self.assertNotIn("javascript:", html)
        self.assertIn("&lt;script&gt;", html)

    def test_unfinished_gallery_fences_do_not_break_rendering(self):
        html, _ = render_markdown_with_toc(
            "<!-- atomic-gallery:start cols=3 -->\n\nNormal text."
        )
        self.assertIn("Normal text.", html)
        self.assertNotIn("atomic-gallery", html)


class ImageUploadHardeningAndFullscreenTests(AtomicEditorUploadBase):
    def test_clipboard_blob_without_extension_uses_content_type(self):
        data = self.blank_article()
        token = data["editor_token"]
        blob = SimpleUploadedFile("blob", png_bytes("teal"), content_type="image/png")
        response = self.client.post(
            reverse("admin_upload_inline_image"),
            {"editor_token": token, "image": blob},
        )
        self.assertEqual(response.status_code, 200, response.content)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertTrue(payload["path"].endswith(".png"), payload["path"])
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.data["image_count"], 1)

    def test_cross_editor_preview_url_is_normalized_on_project_publish(self):
        create_legacy_project_draft(self)
        data = self.client.session[PROJECT_SESSION_KEY]
        token = data["editor_token"]
        upload = self.client.post(
            reverse("admin_project_upload_inline_image"),
            {"editor_token": token, "image": image_upload("Cross Field.png")},
        )
        self.assertEqual(upload.status_code, 200, upload.content)
        preview_md = upload.json()["preview_markdown"]
        payload = project_payload(
            data,
            title="Cross Field Project",
            slug="cross-field-project",
            content="Overview body",
            project_method=preview_md,
            action="publish",
        )
        saved = self.client.post(reverse("admin_project_upload_preview"), payload)
        self.assertEqual(saved.status_code, 302, saved.content)
        post = Post.objects.get(slug="cross-field-project")
        self.assertIn("/media/posts/cross-field-project/", post.project_method)
        self.assertNotIn("/admin/project-upload/asset/", post.project_method)

    def test_project_inline_image_is_privatized_when_withdrawn_to_draft(self):
        project = Post.objects.create(
            title="Published Project",
            slug="published-project",
            category="projects",
            content="Overview",
            project_method="",
            description="",
            published=True,
            date=timezone.now(),
        )
        upload = self.client.post(
            reverse("admin_post_inline_image"),
            {"post_id": str(project.pk), "image": image_upload("Method Shot.png")},
        )
        self.assertEqual(upload.status_code, 200, upload.content)
        payload = upload.json()
        self.assertTrue(payload["url"].startswith("/media/projects/published-project/inline/"))
        relative = payload["url"].removeprefix("/media/")
        self.assertTrue((self.media_root / relative).is_file())

        project.project_method = payload["markdown"]
        project.published = False
        project.save(update_fields=["project_method", "published", "updated_at"])
        self.assertTrue(privatize_post_media(project))
        project.refresh_from_db()
        self.assertIn(f"/admin/draft-media/{relative}", project.project_method)
        self.assertTrue((self.private_root / relative).is_file())
        self.assertFalse((self.media_root / relative).exists())

    def test_project_preview_renders_thumbnails_metadata_and_fullscreen_controls(self):
        create_legacy_project_draft(self)
        data = self.client.session[PROJECT_SESSION_KEY]
        token = data["editor_token"]
        payload = project_payload(
            data,
            action="add_media",
            new_media_files=[image_upload("Result Plot.png", "green")],
            project_cover=image_upload("Cover Shot.png", "blue"),
        )
        added = self.client.post(reverse("admin_project_upload_preview"), payload)
        self.assertEqual(added.status_code, 302, added.content)

        page = self.client.get(reverse("admin_project_upload_preview") + f"?draft={token}")
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "media-thumb-cover")
        self.assertContains(page, "8×5")
        self.assertContains(page, "data-tab-fullscreen-scope")
        self.assertContains(page, "data-tab-fullscreen-toggle")

        cover_url = page.context["cover_preview_url"]
        self.assertTrue(cover_url.startswith(f"/admin/project-upload/asset/{token}/"))
        cover_resp = self.client.get(cover_url)
        self.assertEqual(cover_resp.status_code, 200)
        b"".join(cover_resp.streaming_content)
        cover_resp.close()

    def test_article_preview_and_change_form_expose_tab_fullscreen_controls(self):
        article_token = self.blank_article()["editor_token"]
        article_page = self.client.get(
            reverse("admin_upload_preview") + f"?draft={article_token}"
        )
        self.assertEqual(article_page.status_code, 200)
        self.assertContains(article_page, "data-tab-fullscreen-scope")
        self.assertContains(article_page, "data-tab-fullscreen-toggle")
        self.assertContains(article_page, 'data-fs-mode="editor"')

        post = Post.objects.create(
            title="Fullscreen Post",
            slug="fullscreen-post",
            category="notes",
            content="# Hello",
            description="",
            published=True,
            date=timezone.now(),
        )
        change_page = self.client.get(reverse("admin:posts_post_change", args=[post.pk]))
        self.assertEqual(change_page.status_code, 200)
        self.assertContains(change_page, "data-tab-fullscreen-toggle")
        self.assertContains(change_page, static("admin/workflow.css"))

    def test_series_cover_endpoint_rejects_mismatched_extension(self):
        jpeg_stream = io.BytesIO()
        Image.new("RGB", (6, 6), "orange").save(jpeg_stream, "JPEG")
        fake_png = SimpleUploadedFile("fake.png", jpeg_stream.getvalue(), content_type="image/png")
        response = self.client.post(reverse("admin_upload_cover_image"), {"image": fake_png})
        self.assertEqual(response.status_code, 400)
        self.assertFalse(response.json()["ok"])

    def test_admin_header_renders_light_dark_theme_toggle(self):
        for url in (
            reverse("admin:index"),
            reverse("admin:posts_post_changelist"),
            reverse("admin_upload"),
        ):
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertContains(response, static("admin/theme-preference.js"))
            self.assertContains(response, "data-admin-theme-toggle", count=1)
            # Unfold's sidebar has separate theme controls. Check the header itself.
            header = response.content.decode().split("data-admin-theme-toggle", 1)[1]
            toggle = header.split("</div>", 1)[0]
            for mode in ("light", "dark"):
                handler = f"adminTheme = '{mode}'"
                self.assertIn(f'x-on:click="{handler}"', toggle)

"""Regression tests for the admin upload workflow (drafts, previews, media, cleanup)."""

from __future__ import annotations

import io
import os
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from unittest.mock import patch
from urllib.parse import quote, unquote

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .admin_uploads import (
    ARTICLE_SESSION_KEY,
    PROJECT_SESSION_KEY,
    cleanup_upload_staging,
)
from .legacy_project_fixtures import create_legacy_project_draft
from .models import Post, ProjectMedia, Series


def png_bytes(color="navy"):
    stream = io.BytesIO()
    Image.new("RGB", (4, 4), color).save(stream, "PNG")
    return stream.getvalue()


def zip_bytes(entries):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, value in entries:
            if isinstance(value, str):
                value = value.encode("utf-8")
            archive.writestr(name, value)
    return stream.getvalue()


def article_payload(data, **overrides):
    payload = {
        "editor_token": data["editor_token"],
        "title": data.get("title") or "Workflow article",
        "slug": "workflow-article",
        "description": data.get("description", ""),
        "category": data.get("category") or "engineering",
        "tags": data.get("tags", ""),
        "date": data.get("date", ""),
        "content": data.get("content") or "Body",
        "series": "",
        "series_order": "",
        "action": "publish",
    }
    if payload["category"] == "projects":
        payload["category"] = "notes"
    payload.update(overrides)
    return payload


def project_payload(data, **overrides):
    payload = {
        "editor_token": data["editor_token"],
        "title": data.get("title") or "Workflow project",
        "slug": "workflow-project",
        "description": data.get("description", ""),
        "tags": data.get("tags", ""),
        "date": data.get("date", ""),
        "content": data.get("content") or "Project body",
        "project_method": data.get("project_method", ""),
        "project_experiments": data.get("project_experiments", ""),
        "project_conclusion": data.get("project_conclusion", ""),
        "project_status": data.get("project_status") or "active",
        "project_tech_stack": data.get("project_tech_stack", ""),
        "github_url": data.get("github_url", ""),
        "demo_url": data.get("demo_url", ""),
        "paper_url": data.get("paper_url", ""),
        "new_media_section": "results",
        "new_media_group": "",
        "action": "publish",
    }
    payload.update(overrides)
    return payload


class WorkflowFixTestCase(TestCase):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_superuser(
            "workflow-fix-admin", "workflow-fix@example.invalid", "pw"
        )
        self.client.force_login(self.user)
        self.temporary = tempfile.TemporaryDirectory(prefix="workflow_fix_media_")
        self.addCleanup(self.temporary.cleanup)
        self.media_root = Path(self.temporary.name) / "media"
        self.media_override = override_settings(MEDIA_ROOT=self.media_root)
        self.media_override.enable()
        self.addCleanup(self.media_override.disable)
        self.staging = []
        self.addCleanup(self._cleanup_staging)

    def _cleanup_staging(self):
        for value in self.staging:
            shutil.rmtree(value, ignore_errors=True)

    def remember_staging(self, key):
        session = self.client.session
        candidates = list((session.get(key + "_drafts") or {}).values())
        current = session.get(key)
        if current:
            candidates.append(current)
        for data in candidates:
            value = data.get("staging_dir") if isinstance(data, dict) else ""
            if value and value not in self.staging:
                self.staging.append(value)

    def upload_article_zip(self, md, assets=()):
        archive = zip_bytes([("article.md", md), *assets])
        response = self.client.post(reverse("admin_upload"), {
            "upload_file": SimpleUploadedFile("article.zip", archive, content_type="application/zip"),
        })
        self.remember_staging(ARTICLE_SESSION_KEY)
        return response

    def upload_project_zip(self, md, assets=()):
        archive = zip_bytes([("project.md", md), *assets])
        response = self.client.post(reverse("admin_project_upload"), {
            "import_mode": "markdown",
            "upload_file": SimpleUploadedFile("project.zip", archive, content_type="application/zip"),
        })
        self.remember_staging(PROJECT_SESSION_KEY)
        return response

    def upload_html_zip(self, html, assets=()):
        archive = zip_bytes([("index.html", html), *assets])
        response = self.client.post(reverse("admin_project_upload"), {
            "import_mode": "html",
            "upload_file": SimpleUploadedFile("project.zip", archive, content_type="application/zip"),
        })
        self.remember_staging(PROJECT_SESSION_KEY)
        return response

    def make_staff(self, *codenames):
        user = get_user_model().objects.create_user(
            f"staff-{'-'.join(codenames) or 'none'}", "staff@example.invalid", "pw", is_staff=True
        )
        for codename in codenames:
            user.user_permissions.add(Permission.objects.get(codename=codename))
        client = self.client_class()
        client.force_login(user)
        return user, client


class LegacyViewsCleanupTests(TestCase):
    def test_unrouted_legacy_upload_views_are_removed(self):
        from posts import views

        for name in (
            "admin_upload", "admin_project_upload", "admin_upload_blank",
            "admin_project_upload_blank", "admin_upload_preview",
            "admin_project_upload_preview",
        ):
            self.assertFalse(hasattr(views, name), name)
        self.assertTrue(callable(views.index))
        self.assertTrue(callable(views.admin_preview_markdown))


class MarkdownEditorRoundTripTests(WorkflowFixTestCase):
    def test_shared_image_and_download_reference_survives_preview_and_publish(self):
        image = png_bytes("red")
        response = self.upload_article_zip(
            "![图][chart] [下载原图][chart]\n\n[chart]: assets/figure.png",
            [("assets/figure.png", image)],
        )
        page = self.client.get(response.url)
        config = page.context["atomic_editor_config"]
        url, path = next(iter(config["urlToPath"].items()))
        self.assertIn(f'src="{url}"', page.context["preview_html"])
        self.assertIn(f'href="{url}"', page.context["preview_html"])
        edited = config["sources"]["content"].replace(url, path) + "\n\n修改正文"
        saved = self.client.post(response.url, article_payload(
            self.client.session[ARTICLE_SESSION_KEY], content=edited, _draft_revision=page.wsgi_request.autosave_revision,
        ))
        self.assertEqual(saved.status_code, 302)
        post = Post.objects.get()
        path = f"posts/{post.slug}/figure.png"
        self.assertEqual((self.media_root / path).read_bytes(), image)
        page = self.client.get(post.get_absolute_url())
        self.assertContains(page, f'src="/media/{path}"')
        self.assertContains(page, f'href="/media/{path}"')

    def test_editor_round_trip_preserves_encoded_zip_image_paths(self):
        images = [
            ("assets/figure map.png", png_bytes("red")),
            ("assets/figure%20map.png", png_bytes("blue")),
            ("图片/模型 2)#.png", png_bytes("green")),
        ]
        markdown = "\n\n".join(f"![图]({quote(path)})" for path, _ in images)
        for upload, key, payload in (
            (self.upload_article_zip, ARTICLE_SESSION_KEY, article_payload),
            (self.upload_project_zip, PROJECT_SESSION_KEY, project_payload),
        ):
            with self.subTest(key=key):
                response = upload(markdown, images)
                page = self.client.get(response.url)
                config = page.context["atomic_editor_config"]
                # Atomic Editor replaces preview URLs when the body is edited.
                edited = config["sources"]["content"] + "\n\n修改正文"
                by_path = {path: url for url, path in config["urlToPath"].items()}
                for path, image in images:
                    relative = quote("content/" + path)
                    url = by_path[relative]
                    self.assertIn(f"![图]({url})", edited)
                    self.assertEqual(b"".join(self.client.get(url).streaming_content), image)
                    edited = edited.replace(url, relative)
                saved = self.client.post(response.url, payload(
                    self.client.session[key], content=edited, _draft_revision=page.wsgi_request.autosave_revision,
                ))
                self.assertEqual(saved.status_code, 302)
                post = Post.objects.latest("pk")
                urls = re.findall(r"!\[图\]\(/media/([^)]+)\)", post.content)
                self.assertEqual(
                    [(self.media_root / unquote(url)).read_bytes() for url in urls],
                    [image for _, image in images],
                )

    def test_uploaded_body_starting_with_horizontal_rules_is_not_reparsed_as_yaml(self):
        for upload, key, payload, heading in (
            (self.upload_article_zip, ARTICLE_SESSION_KEY, article_payload, "# 章节标题"),
            (self.upload_project_zip, PROJECT_SESSION_KEY, project_payload, "项目概览"),
        ):
            with self.subTest(key=key):
                body = f"---\n{heading}\n---\n正文继续"
                response = upload("---\ntitle: 示例\ncategory: notes\n---\n\n" + body)
                page = self.client.get(response.url)
                self.assertEqual(page.context["form"]["content"].value(), body)
                saved = self.client.post(response.url, payload(
                    self.client.session[key], _draft_revision=page.wsgi_request.autosave_revision,
                ))
                self.assertEqual(saved.status_code, 302)
                self.assertEqual(Post.objects.latest("pk").content, body)

    def test_blank_editor_still_validates_and_removes_pasted_front_matter(self):
        url = self.client.get(reverse("admin_upload_blank")).url
        draft = self.client.session[ARTICLE_SESSION_KEY]
        invalid = self.client.post(url, article_payload(draft, content="---\ntitle: [\n---\n正文"))
        self.assertContains(invalid, "YAML front matter 格式无效", status_code=400)
        saved = self.client.post(url, article_payload(
            draft, content="---\ntitle: Example\n---\n正文", _draft_revision=invalid.wsgi_request.autosave_revision,
        ))
        self.assertEqual(saved.status_code, 302)
        self.assertEqual(Post.objects.get().content, "正文")


class AssetPreviewMappingTests(WorkflowFixTestCase):
    def test_article_preview_and_asset_endpoint_map_images(self):
        md = (
            "---\ntitle: Asset Article\ncategory: notes\n---\n"
            "# Body\n\n![figure](figure%20one.png)\n"
        )
        response = self.upload_article_zip(md, [("figure one.png", png_bytes("red"))])
        self.assertEqual(response.status_code, 302)
        data = self.client.session[ARTICLE_SESSION_KEY]
        token = data["editor_token"]
        asset_url = reverse("admin_upload_asset", kwargs={
            "token": token, "asset_path": "content/figure one.png",
        })

        page = self.client.get(response.url)
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, asset_url)
        self.assertNotContains(page, 'src="figure%20one.png"')

        asset = self.client.get(asset_url)
        self.assertEqual(asset.status_code, 200)
        self.assertIn("no-store", asset["Cache-Control"])
        self.assertEqual(asset["Content-Type"], "image/png")
        self.assertEqual(b"".join(asset.streaming_content), png_bytes("red"))

    def test_asset_endpoint_rejects_foreign_tokens_disallowed_paths_and_wrong_method(self):
        md = "---\ntitle: Asset Article\ncategory: notes\n---\n# Body\n\n![figure](figure.png)\n"
        response = self.upload_article_zip(md, [("figure.png", png_bytes())])
        self.assertEqual(response.status_code, 302)
        token = self.client.session[ARTICLE_SESSION_KEY]["editor_token"]
        asset_url = reverse("admin_upload_asset", kwargs={"token": token, "asset_path": "content/figure.png"})
        self.assertEqual(self.client.get(asset_url).status_code, 200)

        # Other sessions cannot use the token even with the right permissions.
        other = get_user_model().objects.create_superuser("other-admin", "other@example.invalid", "pw")
        other_client = Client()
        other_client.force_login(other)
        self.assertEqual(other_client.get(asset_url).status_code, 404)

        # Only paths declared by this draft's assets/project_media may be served.
        disallowed = reverse("admin_upload_asset", kwargs={
            "token": token, "asset_path": "content/_source/upload.zip",
        })
        self.assertEqual(self.client.get(disallowed).status_code, 404)
        unknown = reverse("admin_upload_asset", kwargs={"token": "f" * 32, "asset_path": "content/figure.png"})
        self.assertEqual(self.client.get(unknown).status_code, 404)
        self.assertEqual(self.client.post(asset_url, {}).status_code, 405)

        # Staff without the matching add permission gets 403; anonymous is redirected.
        _, staff_client = self.make_staff()
        self.assertEqual(staff_client.get(asset_url).status_code, 403)
        anonymous = Client()
        self.assertEqual(anonymous.get(asset_url).status_code, 302)

        # A staff user with add_post can read assets from their own session.
        _, add_client = self.make_staff("add_post")
        own = add_client.post(reverse("admin_upload"), {
            "upload_file": SimpleUploadedFile(
                "article.zip",
                zip_bytes([("article.md", md), ("figure.png", png_bytes())]),
                content_type="application/zip",
            ),
        })
        self.assertEqual(own.status_code, 302)
        own_data = add_client.session[ARTICLE_SESSION_KEY]
        self.staging.append(own_data["staging_dir"])
        own_url = reverse("admin_upload_asset", kwargs={
            "token": own_data["editor_token"], "asset_path": "content/figure.png",
        })
        self.assertEqual(add_client.get(own_url).status_code, 200)

    def test_project_four_markdown_fields_preview_map_images_and_video_links(self):
        md = (
            "---\n"
            "title: Legacy Project\n"
            "category: projects\n"
            "project_method: |\n"
            "  ![method](method.png)\n"
            "project_experiments: |\n"
            "  [demo video](videos/rt1.mp4)\n"
            "project_conclusion: |\n"
            "  ![conclusion](conclusion.png)\n"
            "---\n"
            "# Overview\n\n![overview](overview.png)\n"
        )
        url = create_legacy_project_draft(self, md, [
            ("overview.png", png_bytes("red")),
            ("method.png", png_bytes("green")),
            ("conclusion.png", png_bytes("blue")),
            ("videos/rt1.mp4", b"fake-video-bytes"),
        ])
        data = self.client.session[PROJECT_SESSION_KEY]
        token = data["editor_token"]
        page = self.client.get(url)
        self.assertEqual(page.status_code, 200)
        for relative in (
            "content/overview.png", "content/method.png",
            "content/conclusion.png", "content/videos/rt1.mp4",
        ):
            url = reverse("admin_project_upload_asset", kwargs={"token": token, "asset_path": relative})
            self.assertContains(page, url, msg_prefix=relative)
        video_url = reverse("admin_project_upload_asset", kwargs={
            "token": token, "asset_path": "content/videos/rt1.mp4",
        })
        self.assertContains(page, f'href="{video_url}"')

        # Project asset endpoint permission boundary.
        _, staff_client = self.make_staff("add_post")
        self.assertEqual(staff_client.get(video_url).status_code, 403)
        self.assertEqual(self.client.get(video_url).status_code, 200)

    def test_html_project_preview_maps_local_image_and_video_sources(self):
        html = (
            "<html><head><title>HTML Asset Preview</title></head><body>"
            "<figure><img src='figure.png' alt='Figure'><figcaption>Cap</figcaption></figure>"
            "<video controls><source src='demo.mp4' type='video/mp4'></video>"
            "</body></html>"
        )
        response = self.upload_html_zip(html, [
            ("figure.png", png_bytes("green")),
            ("demo.mp4", b"fake-video-bytes"),
        ])
        self.assertEqual(response.status_code, 302)
        data = self.client.session[PROJECT_SESSION_KEY]
        token = data["editor_token"]
        page = self.client.get(response.url)
        self.assertEqual(page.status_code, 200)
        image_url = reverse("admin_project_upload_asset", kwargs={
            "token": token, "asset_path": "content/figure.png",
        })
        video_url = reverse("admin_project_upload_asset", kwargs={
            "token": token, "asset_path": "content/demo.mp4",
        })
        self.assertContains(page, image_url)
        self.assertContains(page, video_url)
        self.assertNotContains(page, 'src="figure.png"')
        self.assertNotContains(page, 'src="demo.mp4"')
        self.assertEqual(self.client.get(image_url).status_code, 200)
        self.assertEqual(self.client.get(video_url).status_code, 200)

    def test_ajax_markdown_preview_maps_draft_media_with_editor_token(self):
        md = "---\ntitle: AJAX Article\ncategory: notes\n---\n# Body\n\n![figure](figure.png)\n"
        response = self.upload_article_zip(md, [("figure.png", png_bytes())])
        self.assertEqual(response.status_code, 302)
        token = self.client.session[ARTICLE_SESSION_KEY]["editor_token"]
        asset_url = reverse("admin_upload_asset", kwargs={"token": token, "asset_path": "content/figure.png"})

        mapped = self.client.post(reverse("admin_post_preview_markdown"), {
            "content": "![figure](figure.png)", "editor_token": token,
        })
        self.assertEqual(mapped.status_code, 200)
        payload = mapped.json()
        self.assertTrue(payload["ok"])
        self.assertIn(asset_url, payload["html"])

        # Historical callers without a token still get a preview, just no draft mapping.
        unmapped = self.client.post(reverse("admin_post_preview_markdown"), {
            "content": "![figure](figure.png)",
        })
        self.assertEqual(unmapped.status_code, 200)
        self.assertNotIn(asset_url, unmapped.json()["html"])

        # An article token belonging to another session must not leak media URLs.
        other = get_user_model().objects.create_superuser("ajax-other", "ajax-other@example.invalid", "pw")
        other_client = Client()
        other_client.force_login(other)
        foreign = other_client.post(reverse("admin_post_preview_markdown"), {
            "content": "![figure](figure.png)", "editor_token": token,
        })
        self.assertEqual(foreign.status_code, 200)
        self.assertNotIn(asset_url, foreign.json()["html"])

    def test_ajax_markdown_preview_maps_project_video_links(self):
        md = "---\ntitle: Video Project\ncategory: projects\n---\n# Overview\n\nNo inline images."
        response = self.upload_project_zip(md, [("videos/rt1.mp4", b"fake-video-bytes")])
        self.assertEqual(response.status_code, 302)
        data = self.client.session[PROJECT_SESSION_KEY]
        token = data["editor_token"]
        video_url = reverse("admin_project_upload_asset", kwargs={
            "token": token, "asset_path": "content/videos/rt1.mp4",
        })
        mapped = self.client.post(reverse("admin_post_preview_markdown"), {
            "content": "[demo](videos/rt1.mp4)", "editor_token": token,
        })
        self.assertEqual(mapped.status_code, 200)
        self.assertIn(video_url, mapped.json()["html"])


class EnterSubmitTests(WorkflowFixTestCase):
    @staticmethod
    def _form_and_buttons(html):
        match = re.search(
            r'<form\b[^>]*data-workflow-form[^>]*>.*?</form>',
            html, re.S,
        )
        assert match is not None
        form_html = match.group(0)
        buttons = []
        for tag in re.findall(r"<button\b[^>]*>", form_html):
            if 'type="submit"' not in tag:
                continue
            value = re.search(r'value="([^"]*)"', tag)
            buttons.append((value.group(1) if value else "", tag))
        return form_html, buttons

    def test_first_submit_button_is_hidden_draft_save_with_and_without_media_or_cover(self):
        create_legacy_project_draft(self)
        data = self.client.session[PROJECT_SESSION_KEY]
        page = self.client.get(reverse("admin_project_upload_preview"))
        form_html, buttons = self._form_and_buttons(page.content.decode("utf-8"))
        self.assertEqual(buttons[0][0], "draft", [value for value, _ in buttons])
        self.assertIn('tabindex="-1"', buttons[0][1])
        self.assertIn('aria-hidden="true"', buttons[0][1])
        self.assertLess(
            form_html.index('data-action-value="true"'),
            form_html.index('name="action" value="draft" tabindex="-1"'),
        )
        hidden_index = form_html.index('name="action" value="draft" tabindex="-1"')
        self.assertLess(hidden_index, form_html.index('value="add_media"'))
        self.assertLess(form_html.index('value="add_media"'), form_html.index('value="publish"'))

        # Add an image: the earlier cover/media action buttons must stay after the default.
        image = SimpleUploadedFile("diagram.png", png_bytes(), content_type="image/png")
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Order", slug="order", content="Body", action="add_media",
            new_media_files=image, new_media_section="results", new_media_group="",
        ))
        self.assertEqual(response.status_code, 302)
        self.remember_staging(PROJECT_SESSION_KEY)
        data = self.client.session[PROJECT_SESSION_KEY]
        item = data["project_media"][0]
        page = self.client.get(reverse("admin_project_upload_preview"))
        _, buttons = self._form_and_buttons(page.content.decode("utf-8"))
        values = [value for value, _ in buttons]
        self.assertEqual(values[0], "draft")
        self.assertIn(f"cover_media:{item['id']}", values)
        self.assertIn(f"remove_media:{item['id']}", values)
        self.assertLess(values.index("draft"), values.index(f"cover_media:{item['id']}"))

        # Set a cover so clear_cover also renders before the visible save buttons.
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Order", slug="order", content="Body",
            action=f"cover_media:{item['id']}",
        ))
        self.assertEqual(response.status_code, 302)
        data = self.client.session[PROJECT_SESSION_KEY]
        self.assertTrue(data["project_cover"])
        page = self.client.get(reverse("admin_project_upload_preview"))
        _, buttons = self._form_and_buttons(page.content.decode("utf-8"))
        values = [value for value, _ in buttons]
        self.assertEqual(values[0], "draft")
        self.assertIn("clear_cover", values)
        self.assertLess(values.index("draft"), values.index("clear_cover"))


class AddOnlyRedirectTests(WorkflowFixTestCase):
    def test_add_only_article_staff_lands_on_admin_index_not_403(self):
        _, client = self.make_staff("add_post")
        self.assertEqual(client.get(reverse("admin_upload_blank")).status_code, 302)
        data = client.session[ARTICLE_SESSION_KEY]
        response = client.post(reverse("admin_upload_preview"), article_payload(
            data, title="Add Only Article", slug="add-only-article", content="Body",
        ))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("admin:index"))
        self.assertTrue(Post.objects.filter(slug="add-only-article").exists())
        self.assertEqual(client.get(response["Location"]).status_code, 200)

    def test_staff_with_change_permission_still_lands_on_change_page(self):
        _, client = self.make_staff("add_post", "change_post")
        client.get(reverse("admin_upload_blank"))
        data = client.session[ARTICLE_SESSION_KEY]
        response = client.post(reverse("admin_upload_preview"), article_payload(
            data, title="Change Article", slug="change-article", content="Body",
        ))
        post = Post.objects.get(slug="change-article")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("admin:posts_post_change", args=[post.pk]))

    def test_add_only_project_staff_lands_on_admin_index(self):
        _, client = self.make_staff("add_project")
        client.get(reverse("admin_project_upload_blank"))
        data = client.session[PROJECT_SESSION_KEY]
        response = client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Add Only Project", slug="add-only-project", content="Project body",
        ))
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("admin:index"))
        self.assertTrue(Post.objects.filter(slug="add-only-project", category="projects").exists())
        self.assertEqual(client.get(response["Location"]).status_code, 200)

    def test_add_only_html_project_staff_lands_on_admin_index(self):
        _, client = self.make_staff("add_project")
        html = "<html><head><title>HTML Add Only</title></head><body><p>Safe body</p></body></html>"
        upload = client.post(reverse("admin_project_upload"), {
            "import_mode": "html",
            "upload_file": SimpleUploadedFile(
                "project.zip", zip_bytes([("index.html", html)]), content_type="application/zip"
            ),
        })
        self.assertEqual(upload.status_code, 302)
        data = client.session[PROJECT_SESSION_KEY]
        self.staging.append(data["staging_dir"])
        response = client.post(reverse("admin_project_upload_preview"), {
            "editor_token": data["editor_token"], "title": "HTML Add Only",
            "slug": "html-add-only", "description": "", "tags": "", "date": "",
            "project_status": "active", "project_tech_stack": "", "github_url": "",
            "demo_url": "", "paper_url": "", "action": "publish",
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("admin:index"))
        self.assertTrue(Post.objects.filter(slug="html-add-only", project_content_mode="html").exists())

    def test_add_project_and_change_project_staff_still_lands_on_change_page(self):
        _, client = self.make_staff("add_project", "change_project", "view_project")
        client.get(reverse("admin_project_upload_blank"))
        data = client.session[PROJECT_SESSION_KEY]
        response = client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Change Project", slug="change-project", content="Project body",
        ))
        post = Post.objects.get(slug="change-project")
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("admin:posts_project_change", args=[post.pk]))


class ProjectMediaLimitTests(WorkflowFixTestCase):
    @override_settings(UPLOAD_MAX_PROJECT_MEDIA=1)
    def test_markdown_project_import_rejects_more_media_than_limit_and_cleans_staging(self):
        md = "---\ntitle: Too Many\ncategory: projects\n---\n# Overview\n\nBody"
        created_dirs = []
        real_mkdtemp = tempfile.mkdtemp

        def tracking_mkdtemp(prefix=None, dir=None):
            path = real_mkdtemp(prefix=prefix, dir=dir)
            created_dirs.append(Path(path))
            return path

        with patch("tempfile.mkdtemp", side_effect=tracking_mkdtemp):
            response = self.client.post(reverse("admin_project_upload"), {
                "import_mode": "markdown",
                "upload_file": SimpleUploadedFile(
                    "project.zip",
                    zip_bytes([
                        ("project.md", md),
                        ("one.png", png_bytes("red")),
                        ("two.png", png_bytes("blue")),
                    ]),
                    content_type="application/zip",
                ),
            })
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "最多允许 1 个", status_code=400)
        self.assertNotIn(PROJECT_SESSION_KEY, self.client.session)
        self.assertTrue(created_dirs)
        self.assertTrue(all(not path.exists() for path in created_dirs), created_dirs)

    @override_settings(UPLOAD_MAX_PROJECT_MEDIA=1)
    def test_markdown_project_import_at_limit_is_accepted(self):
        md = "---\ntitle: One Media\ncategory: projects\n---\n# Overview\n\nBody"
        response = self.upload_project_zip(md, [("one.png", png_bytes())])
        self.assertEqual(response.status_code, 302)
        data = self.client.session[PROJECT_SESSION_KEY]
        self.assertEqual(len(data["assets"]), 1)
        self.assertEqual(data["project_media"], [])

    @override_settings(UPLOAD_MAX_PROJECT_MEDIA=1)
    def test_html_project_import_uses_the_same_media_limit(self):
        html = (
            "<html><head><title>Too Many HTML</title></head><body>"
            "<img src='one.png'><img src='two.png'></body></html>"
        )
        response = self.upload_html_zip(html, [
            ("one.png", png_bytes("red")), ("two.png", png_bytes("blue")),
        ])
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "最多允许 1 个", status_code=400)
        self.assertNotIn(PROJECT_SESSION_KEY, self.client.session)

    @override_settings(UPLOAD_MAX_PROJECT_MEDIA=1)
    def test_manual_add_media_uses_configured_limit(self):
        create_legacy_project_draft(self)
        data = self.client.session[PROJECT_SESSION_KEY]
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Limit", slug="limit", content="Body", action="add_media",
            new_media_files=[
                SimpleUploadedFile("one.png", png_bytes("red"), content_type="image/png"),
                SimpleUploadedFile("two.png", png_bytes("blue"), content_type="image/png"),
            ],
            new_media_section="results", new_media_group="",
        ))
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "最多暂存 1 个", status_code=400)
        self.assertEqual(self.client.session[PROJECT_SESSION_KEY]["project_media"], [])

    def test_project_media_limit_setting_defaults_to_50(self):
        self.assertEqual(settings.UPLOAD_MAX_PROJECT_MEDIA, 50)


class StagingLifecycleTests(WorkflowFixTestCase):
    def _make_dir(self, base, prefix, age_hours, now):
        path = Path(tempfile.mkdtemp(prefix=prefix, dir=base))
        stamp = now - age_hours * 3600
        os.utime(path, (stamp, stamp))
        return path

    def test_cleanup_function_respects_ttl_prefixes_dry_run_and_base_dir(self):
        base = Path(tempfile.mkdtemp(prefix="staging_cleanup_test_"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        now = time.time()
        old_upload = self._make_dir(base, "upload_", 80, now)
        old_project = self._make_dir(base, "project_", 80, now)
        fresh_upload = self._make_dir(base, "upload_", 1, now)
        unrelated = self._make_dir(base, "other_", 80, now)
        plain_file = Path(tempfile.mkstemp(prefix="upload_", dir=base)[1])
        plain_file.write_text("not a directory", encoding="utf-8")

        planned = cleanup_upload_staging(ttl_hours=72, dry_run=True, base_dir=base, now=now)
        self.assertEqual({path.name for path in planned}, {old_upload.name, old_project.name})
        self.assertTrue(old_upload.is_dir() and old_project.is_dir())

        removed = cleanup_upload_staging(ttl_hours=72, dry_run=False, base_dir=base, now=now)
        self.assertEqual({path.name for path in removed}, {old_upload.name, old_project.name})
        self.assertFalse(old_upload.exists())
        self.assertFalse(old_project.exists())
        self.assertTrue(fresh_upload.is_dir())
        self.assertTrue(unrelated.is_dir())
        self.assertTrue(plain_file.is_file())

    @override_settings(UPLOAD_STAGING_TTL_HOURS=2)
    def test_cleanup_function_default_ttl_reads_settings(self):
        base = Path(tempfile.mkdtemp(prefix="staging_cleanup_default_"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        now = time.time()
        old = self._make_dir(base, "upload_", 3, now)
        fresh = self._make_dir(base, "project_", 1, now)
        removed = cleanup_upload_staging(base_dir=base, now=now)
        self.assertEqual([path.name for path in removed], [old.name])
        self.assertFalse(old.exists())
        self.assertTrue(fresh.is_dir())

    def test_management_command_dry_run_then_delete(self):
        base = Path(tempfile.mkdtemp(prefix="staging_command_test_"))
        self.addCleanup(shutil.rmtree, base, ignore_errors=True)
        now = time.time()
        old = self._make_dir(base, "upload_", 4, now)
        fresh = self._make_dir(base, "project_", 1, now)
        out = io.StringIO()
        call_command(
            "cleanup_upload_staging", "--ttl-hours", "2", "--dry-run",
            "--base-dir", str(base), stdout=out,
        )
        self.assertIn("Would remove", out.getvalue())
        self.assertIn(old.name, out.getvalue())
        self.assertTrue(old.is_dir())
        self.assertTrue(fresh.is_dir())

        out = io.StringIO()
        call_command(
            "cleanup_upload_staging", "--ttl-hours", "2",
            "--base-dir", str(base), stdout=out,
        )
        self.assertIn("Removed", out.getvalue())
        self.assertFalse(old.exists())
        self.assertTrue(fresh.is_dir())

    def test_loading_a_draft_and_reading_an_asset_touch_its_staging_dir(self):
        md = "---\ntitle: Touch\ncategory: notes\n---\n# Body\n\n![figure](figure.png)\n"
        response = self.upload_article_zip(md, [("figure.png", png_bytes())])
        self.assertEqual(response.status_code, 302)
        data = self.client.session[ARTICLE_SESSION_KEY]
        token = data["editor_token"]
        staging = Path(data["staging_dir"])
        old = time.time() - 100 * 3600
        os.utime(staging, (old, old))
        page = self.client.get(response.url)
        self.assertEqual(page.status_code, 200)
        self.assertGreater(staging.stat().st_mtime, old + 3600)

        os.utime(staging, (old, old))
        asset_url = reverse("admin_upload_asset", kwargs={"token": token, "asset_path": "content/figure.png"})
        self.assertEqual(self.client.get(asset_url).status_code, 200)
        self.assertGreater(staging.stat().st_mtime, old + 3600)

        os.utime(staging, (old, old))
        preview = self.client.post(reverse("admin_post_preview_markdown"), {
            "content": "![figure](figure.png)", "editor_token": token,
        })
        self.assertEqual(preview.status_code, 200)
        self.assertGreater(staging.stat().st_mtime, old + 3600)

    @override_settings(UPLOAD_MAX_SESSION_DRAFTS=2)
    def test_session_draft_limit_evicts_oldest_draft_and_its_staging(self):
        first = self.upload_article_zip(
            "---\ntitle: First Draft\ncategory: notes\n---\n# First\n\nBody",
            [("first.png", png_bytes("red"))],
        )
        first_token = self.client.session[ARTICLE_SESSION_KEY]["editor_token"]
        first_staging = Path(self.client.session[ARTICLE_SESSION_KEY]["staging_dir"])
        self.assertEqual(first.status_code, 302)

        self.upload_article_zip(
            "---\ntitle: Second Draft\ncategory: notes\n---\n# Second\n\nBody",
            [("second.png", png_bytes("green"))],
        )
        second_token = self.client.session[ARTICLE_SESSION_KEY]["editor_token"]
        self.upload_article_zip(
            "---\ntitle: Third Draft\ncategory: notes\n---\n# Third\n\nBody",
            [("third.png", png_bytes("blue"))],
        )
        session = self.client.session
        drafts = session[ARTICLE_SESSION_KEY + "_drafts"]
        self.assertEqual(len(drafts), 2)
        self.assertNotIn(first_token, drafts)
        self.assertIn(second_token, drafts)
        self.assertEqual(session[ARTICLE_SESSION_KEY]["editor_token"], drafts and next(reversed(drafts)))
        self.assertFalse(first_staging.exists())
        self.assertTrue(all(Path(data["staging_dir"]).is_dir() for data in drafts.values()))

        # An evicted token behaves like an expired draft; the remaining drafts still work.
        self.assertEqual(self.client.get(reverse("admin_upload_preview") + "?draft=" + first_token).status_code, 409)
        stale = self.client.post(reverse("admin_upload_preview"), article_payload(
            {"editor_token": first_token}, title="Stale", slug="stale",
        ))
        self.assertEqual(stale.status_code, 409)
        self.assertFalse(Post.objects.filter(slug="stale").exists())

    def test_upload_page_lists_session_drafts_and_delete_action_removes_one(self):
        self.upload_article_zip(
            "---\ntitle: Draft One\ncategory: notes\n---\n# One\n\nBody",
            [("one.png", png_bytes("red"))],
        )
        first_token = self.client.session[ARTICLE_SESSION_KEY]["editor_token"]
        first_staging = Path(self.client.session[ARTICLE_SESSION_KEY]["staging_dir"])
        self.upload_article_zip(
            "---\ntitle: Draft Two\ncategory: notes\n---\n# Two\n\nBody",
            [("two.png", png_bytes("green"))],
        )
        second_token = self.client.session[ARTICLE_SESSION_KEY]["editor_token"]
        second_staging = Path(self.client.session[ARTICLE_SESSION_KEY]["staging_dir"])

        page = self.client.get(reverse("admin_upload"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Draft One")
        self.assertContains(page, "Draft Two")
        self.assertContains(page, f"?draft={first_token}")
        self.assertContains(page, f"?draft={second_token}")
        self.assertContains(page, "删除草稿")

        response = self.client.post(reverse("admin_upload"), {
            "action": "delete_draft", "editor_token": first_token,
        })
        self.assertEqual(response.status_code, 302)
        self.assertEqual(response["Location"], reverse("admin_upload"))
        session = self.client.session
        self.assertNotIn(first_token, session[ARTICLE_SESSION_KEY + "_drafts"])
        self.assertIn(second_token, session[ARTICLE_SESSION_KEY + "_drafts"])
        self.assertEqual(session[ARTICLE_SESSION_KEY]["editor_token"], second_token)
        self.assertFalse(first_staging.exists())
        self.assertTrue(second_staging.is_dir())

        response = self.client.post(reverse("admin_upload"), {
            "action": "delete_draft", "editor_token": second_token,
        })
        self.assertEqual(response.status_code, 302)
        self.assertNotIn(ARTICLE_SESSION_KEY, self.client.session)
        self.assertNotIn(ARTICLE_SESSION_KEY + "_drafts", self.client.session)
        self.assertFalse(second_staging.exists())
        page = self.client.get(reverse("admin_upload"))
        self.assertNotContains(page, "Draft Two")

    def test_delete_draft_requires_csrf(self):
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        client.get(reverse("admin_upload"))
        csrf_token = client.cookies["csrftoken"].value
        upload = client.post(reverse("admin_upload"), {
            "csrfmiddlewaretoken": csrf_token,
            "upload_file": SimpleUploadedFile(
                "article.zip",
                zip_bytes([
                    ("article.md", "---\ntitle: CSRF Draft\ncategory: notes\n---\nBody"),
                    ("figure.png", png_bytes()),
                ]),
                content_type="application/zip",
            ),
        })
        self.assertEqual(upload.status_code, 302)
        token = client.session[ARTICLE_SESSION_KEY]["editor_token"]
        self.staging.append(client.session[ARTICLE_SESSION_KEY]["staging_dir"])
        response = client.post(reverse("admin_upload"), {"action": "delete_draft", "editor_token": token})
        self.assertEqual(response.status_code, 403)
        self.assertIn(token, client.session[ARTICLE_SESSION_KEY + "_drafts"])

    def test_project_upload_page_lists_and_deletes_project_drafts(self):
        self.client.get(reverse("admin_project_upload_blank"))
        first_token = self.client.session[PROJECT_SESSION_KEY]["editor_token"]
        self.client.get(reverse("admin_project_upload_blank"))
        second_token = self.client.session[PROJECT_SESSION_KEY]["editor_token"]
        page = self.client.get(reverse("admin_project_upload"))
        self.assertContains(page, f"?draft={first_token}")
        self.assertContains(page, f"?draft={second_token}")
        response = self.client.post(reverse("admin_project_upload"), {
            "action": "delete_draft", "editor_token": first_token,
        })
        self.assertEqual(response.status_code, 302)
        drafts = self.client.session[PROJECT_SESSION_KEY + "_drafts"]
        self.assertNotIn(first_token, drafts)
        self.assertIn(second_token, drafts)


class LegacyProjectSeriesTests(WorkflowFixTestCase):
    def _md(self, title, *, series=None, order=None):
        lines = ["---", f"title: {title}", "category: projects"]
        if series is not None:
            lines.append(f'series: "{series}"')
        if order is not None:
            lines.append(f"series_order: {order}")
        lines.extend(["---", "# Overview", "", "Project body."])
        return "\n".join(lines) + "\n"

    def test_front_matter_series_is_shown_and_created_on_save(self):
        url = create_legacy_project_draft(self, self._md("Legacy Series Project", series="Legacy Series", order=2))
        data = self.client.session[PROJECT_SESSION_KEY]
        self.assertEqual(data["meta_series"], "Legacy Series")
        self.assertEqual(data["meta_series_order"], "2")
        page = self.client.get(url)
        self.assertContains(page, "Legacy Series")
        self.assertContains(page, 'name="meta_series"')
        self.assertContains(page, "保存时将自动创建系列")

        # A browser sends the new meta inputs; explicit assertions cover both values.
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Legacy Series Project", slug="legacy-series-project",
            meta_series="Legacy Series", meta_series_order="2",
        ))
        self.assertEqual(response.status_code, 302)
        series = Series.objects.get(title="Legacy Series")
        post = Post.objects.get(slug="legacy-series-project")
        self.assertEqual(post.series_id, series.pk)
        self.assertEqual(post.series_order, 2)

    def test_front_matter_series_is_not_lost_when_old_payload_omits_meta_fields(self):
        create_legacy_project_draft(self, self._md("Omitted Fields", series="Carried Series", order=3))
        data = self.client.session[PROJECT_SESSION_KEY]
        # project_payload intentionally omits meta_series/meta_series_order, like old clients.
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Omitted Fields", slug="omitted-fields",
        ))
        self.assertEqual(response.status_code, 302)
        series = Series.objects.get(title="Carried Series")
        post = Post.objects.get(slug="omitted-fields")
        self.assertEqual(post.series_id, series.pk)
        self.assertEqual(post.series_order, 3)

    def test_existing_series_is_reused_and_order_can_be_cleared(self):
        series = Series.objects.create(title="Existing Series", slug="existing-series")
        url = create_legacy_project_draft(self, self._md("Existing Series Project", series="Existing Series", order=1))
        data = self.client.session[PROJECT_SESSION_KEY]
        page = self.client.get(url)
        self.assertContains(page, "将关联已有系列")
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Existing Series Project", slug="existing-series-project",
            meta_series="Existing Series", meta_series_order="1",
        ))
        self.assertEqual(response.status_code, 302)
        post = Post.objects.get(slug="existing-series-project")
        self.assertEqual(post.series_id, series.pk)
        self.assertEqual(post.series_order, 1)
        self.assertEqual(Series.objects.filter(title="Existing Series").count(), 1)

        # Clearing the inputs must not silently re-use the front matter values.
        create_legacy_project_draft(self, self._md("Cleared Series", series="Existing Series", order=5))
        data = self.client.session[PROJECT_SESSION_KEY]
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Cleared Series", slug="cleared-series",
            meta_series="", meta_series_order="",
        ))
        self.assertEqual(response.status_code, 302)
        cleared = Post.objects.get(slug="cleared-series")
        self.assertIsNone(cleared.series_id)
        self.assertIsNone(cleared.series_order)

    def test_duplicate_series_order_is_reported_without_creating_post(self):
        series = Series.objects.create(title="Taken Series", slug="taken-series")
        Post.objects.create(
            title="Existing", slug="existing-in-series", content="Body",
            category="projects", date=timezone.now(), series=series, series_order=2,
        )
        create_legacy_project_draft(self, self._md("Duplicate Order", series="Taken Series", order=2))
        data = self.client.session[PROJECT_SESSION_KEY]
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Duplicate Order", slug="duplicate-order",
            meta_series="Taken Series", meta_series_order="2",
        ))
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "已被使用", status_code=400)
        self.assertFalse(Post.objects.filter(slug="duplicate-order").exists())
        self.assertEqual(self.client.session[PROJECT_SESSION_KEY]["meta_series"], "Taken Series")
        self.assertEqual(self.client.session[PROJECT_SESSION_KEY]["meta_series_order"], "2")

    def test_invalid_series_order_and_orphan_order_are_rejected(self):
        create_legacy_project_draft(self, self._md("Bad Order", series="Bad Order Series", order="abc"))
        data = self.client.session[PROJECT_SESSION_KEY]
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Bad Order", slug="bad-order",
            meta_series="Bad Order Series", meta_series_order="abc",
        ))
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "大于 0 的整数", status_code=400)
        self.assertFalse(Post.objects.filter(slug="bad-order").exists())
        self.assertFalse(Series.objects.filter(title="Bad Order Series").exists())

        create_legacy_project_draft(self, self._md("Orphan Order", order=2))
        data = self.client.session[PROJECT_SESSION_KEY]
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Orphan Order", slug="orphan-order", meta_series="", meta_series_order="2",
        ))
        self.assertEqual(response.status_code, 400)
        self.assertContains(response, "请先填写系列名称", status_code=400)
        self.assertFalse(Post.objects.filter(slug="orphan-order").exists())

    def test_article_editor_series_fields_keep_working(self):
        series = Series.objects.create(title="Article Series", slug="article-series")
        self.client.get(reverse("admin_upload_blank"))
        data = self.client.session[ARTICLE_SESSION_KEY]
        response = self.client.post(reverse("admin_upload_preview"), article_payload(
            data, title="Series Article", slug="series-article", content="Body",
            series=str(series.pk), series_order="4",
        ))
        self.assertEqual(response.status_code, 302)
        post = Post.objects.get(slug="series-article")
        self.assertEqual(post.series_id, series.pk)
        self.assertEqual(post.series_order, 4)


class ProjectMarkdownSaveTests(WorkflowFixTestCase):
    def test_four_markdown_fields_copy_images_and_map_inline_video_links(self):
        md = (
            "---\n"
            "title: Legacy Media Project\n"
            "category: projects\n"
            "project_method: |\n"
            "  ![method](method.png)\n"
            "project_experiments: |\n"
            "  [rollout video](videos/rt1.mp4)\n\n"
            "  ![shared](shared.png)\n"
            "project_conclusion: |\n"
            "  ![shared again](shared.png)\n"
            "---\n"
            "# Overview\n\n"
            "[overview video](videos/rt1.mp4)\n"
        )
        create_legacy_project_draft(self, md, [
            ("method.png", png_bytes("green")),
            ("shared.png", png_bytes("blue")),
            ("videos/rt1.mp4", b"fake-video-bytes"),
        ])
        data = self.client.session[PROJECT_SESSION_KEY]
        media_overrides = {}
        for item in data["project_media"]:
            if item["kind"] == "video":
                media_overrides.update({
                    f"media_{item['id']}_include": "1",
                    f"media_{item['id']}_title": "Rollout video",
                    f"media_{item['id']}_section": "results",
                    f"media_{item['id']}_group_name": "",
                    f"media_{item['id']}_order": "1",
                    f"media_{item['id']}_description": "",
                })
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Legacy Media Project", slug="legacy-media-project", **media_overrides,
        ))
        self.assertEqual(response.status_code, 302)
        post = Post.objects.get(slug="legacy-media-project")
        prefix = "/media/posts/legacy-media-project/"
        self.assertIn(prefix + "method.png", post.project_method)
        self.assertIn(prefix + "shared.png", post.project_conclusion)
        self.assertIn(prefix + "shared.png", post.project_experiments)
        self.assertNotIn("![shared](shared.png)", post.project_experiments)
        self.assertTrue((self.media_root / "posts" / "legacy-media-project" / "method.png").is_file())
        shared_url = prefix + "shared.png"
        self.assertEqual(post.project_experiments.count(shared_url), 1)
        self.assertEqual(post.project_conclusion.count(shared_url), 1)
        # Shared image is copied once and both sections use the same URL.
        shared_files = list((self.media_root / "posts" / "legacy-media-project").glob("shared*.png"))
        self.assertEqual([path.name for path in shared_files], ["shared.png"])

        video = ProjectMedia.objects.get(project=post, kind="video")
        video_url = video.file.url
        self.assertIn(video_url, post.content)
        self.assertIn(video_url, post.project_experiments)
        self.assertNotIn("videos/rt1.mp4", post.content)
        self.assertNotIn("videos/rt1.mp4", post.project_experiments)

    def test_method_only_image_is_not_dropped_when_overview_has_no_images(self):
        md = (
            "---\n"
            "title: Method Image Only\n"
            "category: projects\n"
            "project_method: |\n"
            "  ![method](method.png)\n"
            "---\n"
            "# Overview\n\nText only.\n"
        )
        create_legacy_project_draft(self, md, [("method.png", png_bytes("green"))])
        data = self.client.session[PROJECT_SESSION_KEY]
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Method Image Only", slug="method-image-only",
        ))
        self.assertEqual(response.status_code, 302)
        post = Post.objects.get(slug="method-image-only")
        self.assertIn("/media/posts/method-image-only/method.png", post.project_method)
        self.assertNotIn("![method](method.png)", post.project_method)
        self.assertTrue((self.media_root / "posts" / "method-image-only" / "method.png").is_file())

    def test_excluded_or_unreferenced_legacy_images_are_not_copied(self):
        md = (
            "---\n"
            "title: Referenced Only\n"
            "category: projects\n"
            "project_method: |\n"
            "  ![used](used.png)\n"
            "---\n"
            "# Overview\n\nNo images here.\n"
        )
        create_legacy_project_draft(self, md, [
            ("used.png", png_bytes("green")),
            ("unused.png", png_bytes("red")),
        ])
        data = self.client.session[PROJECT_SESSION_KEY]
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Referenced Only", slug="referenced-only",
        ))
        self.assertEqual(response.status_code, 302)
        media_dir = self.media_root / "posts" / "referenced-only"
        self.assertTrue((media_dir / "used.png").is_file())
        self.assertFalse((media_dir / "unused.png").exists())

    def test_video_link_rewrite_skips_code_spans(self):
        md = "---\ntitle: Code Video\ncategory: projects\n---\n# Overview\n\nProject body."
        create_legacy_project_draft(self, md, [("videos/rt1.mp4", b"fake-video-bytes")])
        data = self.client.session[PROJECT_SESSION_KEY]
        video = data["project_media"][0]
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Code Video", slug="code-video",
            content=(
                "Real link: [demo](videos/rt1.mp4)\n\n"
                "Inline code: `[demo](videos/rt1.mp4)`\n\n"
                "```\n[demo](videos/rt1.mp4)\n```\n"
            ),
            **{
                f"media_{video['id']}_include": "1",
                f"media_{video['id']}_title": "Video",
                f"media_{video['id']}_section": "results",
                f"media_{video['id']}_group_name": "",
                f"media_{video['id']}_order": "1",
                f"media_{video['id']}_description": "",
            },
        ))
        self.assertEqual(response.status_code, 302)
        post = Post.objects.get(slug="code-video")
        media = ProjectMedia.objects.get(project=post, kind="video")
        self.assertIn(f"[demo]({media.file.url})", post.content)
        self.assertIn("`[demo](videos/rt1.mp4)`", post.content)
        self.assertIn("```\n[demo](videos/rt1.mp4)\n```", post.content)


class HtmlAdminPreviewTests(WorkflowFixTestCase):
    def test_html_preview_mode_sanitizes_html_without_stripping_figure_or_video(self):
        content = (
            "<figure><img src='/media/projects/demo/figure.png' alt='Figure'>"
            "<figcaption>Caption</figcaption></figure>"
            "<video controls><source src='/media/projects/demo/demo.mp4' type='video/mp4'></video>"
            "<script>alert(1)</script><img src='https://evil.invalid/x.png' onerror='alert(2)'>"
        )
        response = self.client.post(reverse("admin_post_preview_markdown"), {
            "content": content, "mode": "html",
        })
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        html = payload["html"]
        self.assertIn("<figure>", html)
        self.assertIn("<figcaption>Caption</figcaption>", html)
        self.assertIn("<video", html)
        self.assertIn("<source", html)
        self.assertIn("controls", html)
        self.assertNotIn("<script", html)
        self.assertNotIn("alert(1)", html)
        self.assertNotIn("onerror", html)
        self.assertNotIn("evil.invalid", html)

    def test_html_preview_mode_accepts_longer_content_than_markdown_limit(self):
        long_html = "<p>" + "a" * 120_000 + "</p>"
        html_response = self.client.post(reverse("admin_post_preview_markdown"), {
            "content": long_html, "mode": "html",
        })
        self.assertEqual(html_response.status_code, 200)
        self.assertTrue(html_response.json()["ok"])
        markdown_response = self.client.post(reverse("admin_post_preview_markdown"), {
            "content": long_html,
        })
        self.assertEqual(markdown_response.status_code, 413)

    def test_admin_change_form_switches_html_projects_to_html_preview_mode(self):
        html_project = Post.objects.create(
            title="HTML Project", slug="html-project", content="<p>Safe</p>",
            category="projects", date=timezone.now(), project_content_mode="html",
        )
        structured = Post.objects.create(
            title="Structured Project", slug="structured-project", content="Body",
            category="projects", date=timezone.now(), project_content_mode="structured",
        )
        html_page = self.client.get(reverse("admin:posts_project_change", args=[html_project.pk]))
        self.assertEqual(html_page.status_code, 200)
        self.assertContains(html_page, "const isHtmlMode = true;")
        self.assertContains(html_page, "正文 HTML")
        structured_page = self.client.get(reverse("admin:posts_project_change", args=[structured.pk]))
        self.assertEqual(structured_page.status_code, 200)
        self.assertContains(structured_page, "const isHtmlMode = false;")

    def test_request_memory_setting_allows_multi_megabyte_html_preview(self):
        self.assertGreaterEqual(settings.DATA_UPLOAD_MAX_MEMORY_SIZE, 16 * 1024 * 1024)
        content = "<p>" + "x" * 3_000_000 + "</p>"
        response = self.client.post(reverse("admin_post_preview_markdown"), {
            "content": content, "mode": "html",
        })
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertIn("x" * 100, payload["html"])

    def test_admin_can_save_multi_megabyte_html_project_and_it_is_sanitized(self):
        project = Post.objects.create(
            title="HTML Large", slug="html-large", content="<p>Safe</p>",
            category="projects", date=timezone.now(), project_content_mode="html",
        )
        body = (
            "<section class='project-html-section'><p>" + "x" * 3_000_000 + "</p>"
            "<script>alert(1)</script></section>"
        )
        response = self.client.post(
            reverse("admin:posts_project_change", args=[project.pk]),
            {
                "title": "HTML Large", "slug": "html-large", "description": "",
                "project_status": "active", "project_tech_stack": "", "tags": "",
                "github_url": "", "paper_url": "", "demo_url": "", "content": body,
                "date_0": "2026-01-01", "date_1": "00:00:00", "published": "on",
                "project_featured": "",
                "project_media-TOTAL_FORMS": "0", "project_media-INITIAL_FORMS": "0",
                "project_media-MIN_NUM_FORMS": "0", "project_media-MAX_NUM_FORMS": "1000",
                "_save": "Save",
            },
        )
        self.assertEqual(response.status_code, 302)
        project.refresh_from_db()
        self.assertGreater(len(project.content), 2_900_000)
        self.assertIn("x" * 100, project.content)
        self.assertNotIn("<script", project.content)
        self.assertNotIn("alert(1)", project.content)

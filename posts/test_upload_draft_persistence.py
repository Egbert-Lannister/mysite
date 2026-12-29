"""Persistent upload drafts: DB autosave, cross-login recovery, autosave endpoint."""

from __future__ import annotations

import io
import json
import os
import re
import shutil
import tempfile
import time
import zipfile
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from . import admin_uploads
from .admin_uploads import ARTICLE_SESSION_KEY, PROJECT_SESSION_KEY, cleanup_upload_staging
from .legacy_project_fixtures import create_legacy_project_draft
from .models import Post, UploadDraft


def png_bytes(color="navy"):
    stream = io.BytesIO()
    Image.new("RGB", (5, 5), color).save(stream, "PNG")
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
        "title": data.get("title") or "Persistent Article",
        "slug": "persistent-article",
        "description": data.get("description", ""),
        "category": data.get("category") or "notes",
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
        "title": data.get("title") or "Persistent Project",
        "slug": "persistent-project",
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
        "meta_series": data.get("meta_series", ""),
        "meta_series_order": data.get("meta_series_order", ""),
        "new_media_section": "results",
        "new_media_group": "",
        "action": "publish",
    }
    payload.update(overrides)
    return payload


def html_payload(data, **overrides):
    payload = {
        "editor_token": data["editor_token"],
        "title": "Persistent HTML",
        "slug": "persistent-html",
        "description": "",
        "tags": "",
        "date": "",
        "project_status": "active",
        "project_tech_stack": "",
        "github_url": "",
        "demo_url": "",
        "paper_url": "",
        "action": "publish",
    }
    payload.update(overrides)
    return payload


class UploadDraftPersistenceBase(TestCase):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_superuser(
            "draft-admin", "draft-admin@example.invalid", "pw"
        )
        self.client.force_login(self.user)
        self.temporary = tempfile.TemporaryDirectory(prefix="draft_persistence_")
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

    def remember_staging(self, token):
        row = UploadDraft.objects.filter(token=token).first()
        if row and isinstance(row.data, dict):
            value = row.data.get("staging_dir", "")
            if value and value not in self.staging:
                self.staging.append(value)
        for key in (ARTICLE_SESSION_KEY, PROJECT_SESSION_KEY):
            session = self.client.session
            for data in list((session.get(key + "_drafts") or {}).values()) + [session.get(key)]:
                if isinstance(data, dict) and data.get("editor_token") == token:
                    value = data.get("staging_dir", "")
                    if value and value not in self.staging:
                        self.staging.append(value)

    def upload_article_zip(self, md, assets=()):
        response = self.client.post(reverse("admin_upload"), {
            "upload_file": SimpleUploadedFile(
                "article.zip", zip_bytes([("article.md", md), *assets]), content_type="application/zip",
            ),
        })
        token = (self.client.session.get(ARTICLE_SESSION_KEY) or {}).get("editor_token")
        if token:
            self.remember_staging(token)
        return response

    def upload_project_zip(self, md, assets=()):
        response = self.client.post(reverse("admin_project_upload"), {
            "import_mode": "markdown",
            "upload_file": SimpleUploadedFile(
                "project.zip", zip_bytes([("project.md", md), *assets]), content_type="application/zip",
            ),
        })
        token = (self.client.session.get(PROJECT_SESSION_KEY) or {}).get("editor_token")
        if token:
            self.remember_staging(token)
        return response

    def upload_html_zip(self, html, assets=()):
        response = self.client.post(reverse("admin_project_upload"), {
            "import_mode": "html",
            "upload_file": SimpleUploadedFile(
                "project.zip", zip_bytes([("index.html", html), *assets]), content_type="application/zip",
            ),
        })
        token = (self.client.session.get(PROJECT_SESSION_KEY) or {}).get("editor_token")
        if token:
            self.remember_staging(token)
        return response

    def make_staff(self, *codenames):
        user = get_user_model().objects.create_user(
            f"draft-staff-{'-'.join(codenames) or 'none'}",
            "draft-staff@example.invalid", "pw", is_staff=True,
        )
        for codename in codenames:
            user.user_permissions.add(Permission.objects.get(codename=codename))
        client = self.client_class()
        client.force_login(user)
        return user, client

    def get_media(self, client, url):
        response = client.get(url)
        if getattr(response, "streaming", False):
            response.media_body = b"".join(response.streaming_content)
        return response


class DraftStagingLifecycleTests(UploadDraftPersistenceBase):
    def test_cleanup_skips_staging_owned_by_a_persisted_draft(self):
        staging = Path(self.temporary.name) / "upload_active_draft"
        staging.mkdir()
        orphan = Path(self.temporary.name) / "upload_orphan"
        orphan.mkdir()
        old = time.time() - 100 * 3600
        os.utime(staging, (old, old))
        os.utime(orphan, (old, old))
        UploadDraft.objects.create(
            token="a" * 32, owner=self.user, kind=UploadDraft.KIND_ARTICLE,
            title="Active", data={"editor_token": "a" * 32, "staging_dir": str(staging)},
        )
        removed = cleanup_upload_staging(
            ttl_hours=72, base_dir=self.temporary.name, now=time.time(),
        )
        self.assertEqual([path.name for path in removed], ["upload_orphan"])
        self.assertTrue(staging.is_dir())
        self.assertFalse(orphan.exists())

    def test_deleting_a_persisted_draft_row_removes_its_staging(self):
        staging = Path(tempfile.mkdtemp(prefix="upload_deleted_draft_"))
        self.addCleanup(shutil.rmtree, staging, ignore_errors=True)
        (staging / "figure.png").write_bytes(b"x")
        row = UploadDraft.objects.create(
            token="b" * 32, owner=self.user, kind=UploadDraft.KIND_ARTICLE,
            title="Delete", data={"editor_token": "b" * 32, "staging_dir": str(staging)},
        )
        row.delete()
        self.assertFalse(staging.exists())


class UploadDraftCreationTests(UploadDraftPersistenceBase):
    def test_uploading_article_and_project_writes_upload_draft_rows_immediately(self):
        md = "---\ntitle: Persisted Article\ncategory: notes\n---\n# Body\n\n![figure](figure.png)\n"
        response = self.upload_article_zip(md, [("figure.png", png_bytes("red"))])
        self.assertEqual(response.status_code, 302)
        data = self.client.session[ARTICLE_SESSION_KEY]
        row = UploadDraft.objects.get(token=data["editor_token"])
        self.assertEqual(row.owner_id, self.user.pk)
        self.assertEqual(row.kind, UploadDraft.KIND_ARTICLE)
        self.assertEqual(row.title, "Persisted Article")
        self.assertEqual(row.data["editor_token"], data["editor_token"])
        self.assertEqual(row.data["staging_dir"], data["staging_dir"])
        self.assertEqual(row.data["assets"][0]["path"], "content/figure.png")
        self.assertTrue(Path(row.data["staging_dir"]).is_dir())

        project_md = (
            "---\ntitle: Persisted Project\ncategory: projects\n---\n"
            "# Overview\n\n![figure](figure.png)\n"
        )
        response = self.upload_project_zip(project_md, [("figure.png", png_bytes("green"))])
        self.assertEqual(response.status_code, 302)
        project_data = self.client.session[PROJECT_SESSION_KEY]
        project_row = UploadDraft.objects.get(token=project_data["editor_token"])
        self.assertEqual(project_row.owner_id, self.user.pk)
        self.assertEqual(project_row.kind, UploadDraft.KIND_PROJECT)
        self.assertEqual(project_row.title, "Persisted Project")
        self.assertEqual(project_row.data["assets"][0]["path"], "content/figure.png")
        self.assertEqual(project_row.data["project_media"], [])
        self.assertEqual(project_row.data["project_content_mode"], "markdown")

    def test_blank_article_and_project_and_html_upload_also_persist(self):
        self.client.get(reverse("admin_upload_blank"))
        article = self.client.session[ARTICLE_SESSION_KEY]
        self.remember_staging(article["editor_token"])
        row = UploadDraft.objects.get(token=article["editor_token"])
        self.assertEqual(row.kind, UploadDraft.KIND_ARTICLE)
        self.assertEqual(row.title, "空白文章")
        self.assertEqual(row.data["mode"], "blank")

        self.client.get(reverse("admin_project_upload_blank"))
        blank_project = self.client.session[PROJECT_SESSION_KEY]
        self.remember_staging(blank_project["editor_token"])
        row = UploadDraft.objects.get(token=blank_project["editor_token"])
        self.assertEqual(row.kind, UploadDraft.KIND_PROJECT)
        self.assertEqual(row.title, "空白项目")

        html = (
            "<html><head><title>HTML Draft Title</title></head><body>"
            "<img src='figure.png'><p>Hello</p></body></html>"
        )
        response = self.upload_html_zip(html, [("figure.png", png_bytes("blue"))])
        self.assertEqual(response.status_code, 302)
        html_data = self.client.session[PROJECT_SESSION_KEY]
        row = UploadDraft.objects.get(token=html_data["editor_token"])
        self.assertEqual(row.kind, UploadDraft.KIND_PROJECT)
        self.assertEqual(row.title, "HTML Draft Title")
        self.assertEqual(row.data["mode"], "project_html")
        self.assertEqual(len(row.data["project_media"]), 1)
        self.assertEqual(row.data["editor_token"], html_data["editor_token"])


class PreviewPersistenceTests(UploadDraftPersistenceBase):
    def test_invalid_article_submit_saves_fields_to_db_without_creating_a_post(self):
        md = "---\ntitle: Original\ncategory: notes\n---\n# Original\n\nOriginal body"
        self.upload_article_zip(md)
        data = self.client.session[ARTICLE_SESSION_KEY]
        token = data["editor_token"]
        response = self.client.post(reverse("admin_upload_preview"), article_payload(
            data, title="Edited Title", slug="edited-slug", description="Edited summary",
            content="Edited body", category="engineering", tags="one, two", action="invalid",
        ))
        self.assertEqual(response.status_code, 400)
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.title, "Edited Title")
        self.assertEqual(row.data["title"], "Edited Title")
        self.assertEqual(row.data["slug"], "edited-slug")
        self.assertEqual(row.data["description"], "Edited summary")
        self.assertEqual(row.data["content"], "Edited body")
        self.assertEqual(row.data["category"], "engineering")
        self.assertEqual(row.data["tags"], "one, two")
        self.assertFalse(Post.objects.filter(slug="edited-slug").exists())
        self.assertTrue(Path(row.data["staging_dir"]).is_dir())

    def test_project_media_cover_and_series_actions_persist_to_db(self):
        md = (
            "---\ntitle: Original Project\ncategory: projects\n---\n"
            "# Overview\n\n![overview](overview.png)\n"
        )
        create_legacy_project_draft(self, md, [
            ("overview.png", png_bytes("red")),
            ("method.png", png_bytes("green")),
        ])
        data = self.client.session[PROJECT_SESSION_KEY]
        token = data["editor_token"]
        items = {item["filename"]: item for item in data["project_media"]}

        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Original Project", slug="original-project",
            action=f"cover_media:{items['overview.png']['id']}",
        ))
        self.assertEqual(response.status_code, 302)
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.data["project_cover"]["path"], items["overview.png"]["path"])

        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Original Project", slug="original-project",
            action=f"remove_media:{items['method.png']['id']}",
        ))
        self.assertEqual(response.status_code, 302)
        row = UploadDraft.objects.get(token=token)
        self.assertEqual([item["filename"] for item in row.data["project_media"]], ["overview.png"])

        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Edited Project", slug="edited-project", content="Edited overview",
            project_method="Edited method", meta_series="DB Series", meta_series_order="3",
            action="invalid",
        ))
        self.assertEqual(response.status_code, 400)
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.title, "Edited Project")
        self.assertEqual(row.data["title"], "Edited Project")
        self.assertEqual(row.data["content"], "Edited overview")
        self.assertEqual(row.data["project_method"], "Edited method")
        self.assertEqual(row.data["meta_series"], "DB Series")
        self.assertEqual(row.data["meta_series_order"], "3")
        self.assertFalse(Post.objects.filter(slug="edited-project").exists())

    def test_html_project_metadata_edit_persists_to_db(self):
        html = (
            "<html><head><title>HTML Original</title></head><body>"
            "<img src='figure.png'><p>Original body</p></body></html>"
        )
        self.upload_html_zip(html, [("figure.png", png_bytes("green"))])
        data = self.client.session[PROJECT_SESSION_KEY]
        token = data["editor_token"]
        original_content = data["content"]
        response = self.client.post(reverse("admin_project_upload_preview"), html_payload(
            data, title="HTML Edited", slug="html-edited", description="HTML summary",
            project_tech_stack="Python", action="invalid",
        ))
        self.assertEqual(response.status_code, 400)
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.title, "HTML Edited")
        self.assertEqual(row.data["title"], "HTML Edited")
        self.assertEqual(row.data["slug"], "html-edited")
        self.assertEqual(row.data["description"], "HTML summary")
        self.assertEqual(row.data["project_tech_stack"], "Python")
        self.assertEqual(row.data["content"], original_content)
        self.assertEqual(len(row.data["project_media"]), 1)
        self.assertFalse(Post.objects.filter(slug="html-edited").exists())

    def test_legacy_session_only_draft_is_persisted_when_accessed(self):
        md = "---\ntitle: Legacy Session\ncategory: notes\n---\n# Body\n\nBody"
        self.upload_article_zip(md)
        data = self.client.session[ARTICLE_SESSION_KEY]
        token = data["editor_token"]
        UploadDraft.objects.filter(token=token).delete()
        # ``Client.session`` returns a fresh store on every access; keep one
        # reference so the removals are actually saved with the session.
        session = self.client.session
        session.pop(ARTICLE_SESSION_KEY + "_drafts", None)
        session.pop(ARTICLE_SESSION_KEY + "_persisted", None)
        session[ARTICLE_SESSION_KEY] = data
        session.save()
        page = self.client.get(reverse("admin_upload_preview"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "Legacy Session")
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.data["title"], "Legacy Session")
        self.assertEqual(row.owner_id, self.user.pk)


class CrossSessionPersistenceTests(UploadDraftPersistenceBase):
    def _new_client(self):
        client = Client()
        client.force_login(self.user)
        return client

    def test_article_draft_survives_logout_and_can_be_previewed_assets_and_published(self):
        md = (
            "---\ntitle: Before Logout\ncategory: notes\n---\n"
            "# Body\n\n![figure](figure.png)\n"
        )
        self.upload_article_zip(md, [("figure.png", png_bytes("red"))])
        data = self.client.session[ARTICLE_SESSION_KEY]
        token = data["editor_token"]
        staging = Path(data["staging_dir"])
        asset_url = reverse("admin_upload_asset", kwargs={
            "token": token, "asset_path": "content/figure.png",
        })
        draft_url = "/admin/draft-media/posts/persistent-article/figure.png"

        autosave = self.client.post(reverse("admin_upload_autosave"), {
            "editor_token": token, "title": "Edited Before Logout",
            "content": "![figure](figure.png)\n\nEdited body",
        })
        self.assertEqual(autosave.status_code, 200)
        self.client.logout()

        client = self._new_client()
        upload_page = client.get(reverse("admin_upload"))
        self.assertEqual(upload_page.status_code, 200)
        self.assertContains(upload_page, "Edited Before Logout")
        self.assertContains(upload_page, f"?draft={token}")

        # "继续编辑" without a token also recovers the latest DB draft.
        preview = client.get(reverse("admin_upload_preview"))
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "Edited Before Logout")
        self.assertContains(preview, "Edited body")
        self.assertContains(preview, asset_url)
        asset = self.get_media(client, asset_url)
        self.assertEqual(asset.status_code, 200)
        self.assertEqual(asset.media_body, png_bytes("red"))

        # The new browser session can continue editing and publish the draft.
        autosave = client.post(reverse("admin_upload_autosave"), {
            "editor_token": token, "title": "Published From New Session",
            "content": "![figure](figure.png)\n\nFinal body",
        })
        self.assertEqual(autosave.status_code, 200)
        data = client.session[ARTICLE_SESSION_KEY]
        response = client.post(
            reverse("admin_upload_preview") + f"?draft={token}",
            article_payload(
                data, title="Published From New Session", slug="persistent-article",
                content=data["content"], action="publish",
            ),
        )
        self.assertEqual(response.status_code, 302)
        post = Post.objects.get(slug="persistent-article")
        self.assertTrue(post.published)
        self.assertIn("/media/posts/persistent-article/figure.png", post.content)
        self.assertNotIn("/admin/draft-media/", post.content)
        self.assertTrue((self.media_root / "posts" / "persistent-article" / "figure.png").is_file())
        self.assertFalse(UploadDraft.objects.filter(token=token).exists())
        self.assertFalse(staging.exists())
        public_page = client.get(post.get_absolute_url())
        self.assertEqual(public_page.status_code, 200)
        self.assertContains(public_page, "/media/posts/persistent-article/figure.png")

    def test_structured_project_draft_survives_new_client_with_cover_media_and_asset(self):
        md = (
            "---\ntitle: Cross Session Project\ncategory: projects\n"
            "project_method: |\n  ![method](method.png)\n---\n"
            "# Overview\n\n![overview](overview.png)\n"
        )
        create_legacy_project_draft(self, md, [
            ("overview.png", png_bytes("red")),
            ("method.png", png_bytes("green")),
        ])
        data = self.client.session[PROJECT_SESSION_KEY]
        token = data["editor_token"]
        items = {item["filename"]: item for item in data["project_media"]}
        response = self.client.post(reverse("admin_project_upload_preview"), project_payload(
            data, title="Cross Session Project", slug="cross-session-project",
            action=f"cover_media:{items['overview.png']['id']}",
        ))
        self.assertEqual(response.status_code, 302)
        staging = Path(self.client.session[PROJECT_SESSION_KEY]["staging_dir"])
        self.client.logout()

        client = self._new_client()
        upload_page = client.get(reverse("admin_project_upload"))
        self.assertContains(upload_page, "Cross Session Project")
        self.assertContains(upload_page, f"?draft={token}")
        preview = client.get(reverse("admin_project_upload_preview") + f"?draft={token}")
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "Cross Session Project")
        self.assertContains(preview, "当前暂存封面")
        asset_url = reverse("admin_project_upload_asset", kwargs={
            "token": token, "asset_path": "content/overview.png",
        })
        self.assertContains(preview, asset_url)
        asset = self.get_media(client, asset_url)
        self.assertEqual(asset.status_code, 200)
        self.assertEqual(asset.media_body, png_bytes("red"))

        # Autosave from the new session then publish with the recovered draft.
        autosave = client.post(reverse("admin_project_upload_autosave"), {
            "editor_token": token, "title": "Cross Session Project Edited",
            "content": data["content"], "project_method": data["project_method"],
        })
        self.assertEqual(autosave.status_code, 200)
        data = client.session[PROJECT_SESSION_KEY]
        response = client.post(
            reverse("admin_project_upload_preview") + f"?draft={token}",
            project_payload(
                data, title="Cross Session Project Edited", slug="cross-session-project",
                content=data["content"], project_method=data["project_method"], action="publish",
            ),
        )
        self.assertEqual(response.status_code, 302)
        post = Post.objects.get(slug="cross-session-project")
        self.assertTrue(post.published)
        self.assertIn("/media/posts/cross-session-project/overview.png", post.content)
        self.assertIn("/media/posts/cross-session-project/method.png", post.project_method)
        self.assertFalse(post.project_cover.name.startswith("drafts/"))
        self.assertTrue((self.media_root / post.project_cover.name).is_file())
        self.assertFalse(UploadDraft.objects.filter(token=token).exists())
        self.assertFalse(staging.exists())

    def test_html_project_draft_survives_new_client_and_asset_preview(self):
        html = (
            "<html><head><title>Cross HTML</title></head><body>"
            "<img src='figure.png'><p>HTML body</p></body></html>"
        )
        self.upload_html_zip(html, [("figure.png", png_bytes("blue"))])
        data = self.client.session[PROJECT_SESSION_KEY]
        token = data["editor_token"]
        self.client.logout()
        client = self._new_client()
        preview = client.get(reverse("admin_project_upload_preview") + f"?draft={token}")
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "Cross HTML")
        asset_url = reverse("admin_project_upload_asset", kwargs={
            "token": token, "asset_path": "content/figure.png",
        })
        self.assertContains(preview, asset_url)
        self.assertEqual(self.get_media(client, asset_url).status_code, 200)

    def test_other_user_cannot_list_preview_read_assets_autosave_or_delete_draft(self):
        md = "---\ntitle: Private Draft\ncategory: notes\n---\n# Body\n\n![figure](figure.png)\n"
        self.upload_article_zip(md, [("figure.png", png_bytes("red"))])
        data = self.client.session[ARTICLE_SESSION_KEY]
        token = data["editor_token"]
        staging = Path(data["staging_dir"])
        original_title = UploadDraft.objects.get(token=token).title
        asset_url = reverse("admin_upload_asset", kwargs={
            "token": token, "asset_path": "content/figure.png",
        })

        other = get_user_model().objects.create_superuser(
            "other-draft-admin", "other-draft@example.invalid", "pw"
        )
        other_client = Client()
        other_client.force_login(other)
        self.assertNotContains(other_client.get(reverse("admin_upload")), "Private Draft")
        self.assertEqual(other_client.get(reverse("admin_upload_preview") + f"?draft={token}").status_code, 409)
        self.assertEqual(other_client.post(reverse("admin_upload_preview"), article_payload(
            data, title="Hijacked", slug="hijacked", action="invalid",
        )).status_code, 409)
        self.assertEqual(other_client.get(asset_url).status_code, 404)
        autosave = other_client.post(reverse("admin_upload_autosave"), {
            "editor_token": token, "title": "Hijacked", "content": "Hijacked body",
        })
        self.assertEqual(autosave.status_code, 404)
        self.assertFalse(autosave.json()["ok"])
        delete = other_client.post(reverse("admin_upload"), {
            "action": "delete_draft", "editor_token": token,
        })
        self.assertEqual(delete.status_code, 302)
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.title, original_title)
        self.assertEqual(row.data["title"], original_title)
        self.assertTrue(staging.is_dir())
        self.assertEqual(self.get_media(self.client, asset_url).status_code, 200)

    def test_cross_session_upload_page_lists_db_drafts_and_delete_removes_db_and_staging(self):
        self.upload_article_zip(
            "---\ntitle: First DB Draft\ncategory: notes\n---\n# One\n\nBody",
            [("one.png", png_bytes("red"))],
        )
        first_data = self.client.session[ARTICLE_SESSION_KEY]
        first_token = first_data["editor_token"]
        first_staging = Path(first_data["staging_dir"])
        self.upload_article_zip(
            "---\ntitle: Second DB Draft\ncategory: notes\n---\n# Two\n\nBody",
            [("two.png", png_bytes("green"))],
        )
        second_data = self.client.session[ARTICLE_SESSION_KEY]
        second_token = second_data["editor_token"]
        second_staging = Path(second_data["staging_dir"])
        # Keep the original client logged in: its stale session still contains
        # first_token and must not resurrect the draft deleted by another session.
        client = self._new_client()
        page = client.get(reverse("admin_upload"))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "我的草稿")
        self.assertContains(page, "First DB Draft")
        self.assertContains(page, "Second DB Draft")
        self.assertContains(page, f"?draft={first_token}")

        response = client.post(reverse("admin_upload"), {
            "action": "delete_draft", "editor_token": first_token,
        })
        self.assertEqual(response.status_code, 302)
        self.assertFalse(UploadDraft.objects.filter(token=first_token).exists())
        self.assertFalse(first_staging.exists())
        self.assertTrue(UploadDraft.objects.filter(token=second_token).exists())
        self.assertTrue(second_staging.is_dir())
        # The old session must not resurrect a draft deleted from another session.
        self.assertEqual(
            self.client.get(reverse("admin_upload_preview") + f"?draft={first_token}").status_code,
            409,
        )
        self.assertFalse(UploadDraft.objects.filter(token=first_token).exists())
        page = client.get(reverse("admin_upload"))
        self.assertNotContains(page, "First DB Draft")
        self.assertContains(page, "Second DB Draft")

    @override_settings(UPLOAD_MAX_SESSION_DRAFTS=2)
    def test_db_draft_limit_evicts_oldest_across_sessions_and_cleans_staging(self):
        tokens = []
        stagings = []
        for index, title in enumerate(("Limit One", "Limit Two")):
            self.upload_article_zip(
                f"---\ntitle: {title}\ncategory: notes\n---\n# {title}\n\nBody",
                [(f"img{index}.png", png_bytes("red"))],
            )
            data = self.client.session[ARTICLE_SESSION_KEY]
            tokens.append(data["editor_token"])
            stagings.append(Path(data["staging_dir"]))
        self.client.logout()

        client = self._new_client()
        client.post(reverse("admin_upload"), {
            "upload_file": SimpleUploadedFile(
                "third.zip",
                zip_bytes([
                    ("article.md", "---\ntitle: Limit Three\ncategory: notes\n---\n# Three\n\nBody"),
                    ("img2.png", png_bytes("blue")),
                ]),
                content_type="application/zip",
            ),
        })
        third_data = client.session[ARTICLE_SESSION_KEY]
        third_token = third_data["editor_token"]
        self.remember_staging(third_token)
        self.assertEqual(
            set(UploadDraft.objects.filter(owner=self.user, kind=UploadDraft.KIND_ARTICLE).values_list("token", flat=True)),
            {tokens[1], third_token},
        )
        self.assertFalse(UploadDraft.objects.filter(token=tokens[0]).exists())
        self.assertFalse(stagings[0].exists())
        self.assertTrue(stagings[1].is_dir())
        self.assertTrue(Path(third_data["staging_dir"]).is_dir())
        self.assertEqual(client.get(reverse("admin_upload_preview") + f"?draft={tokens[0]}").status_code, 409)
        self.assertEqual(client.get(reverse("admin_upload_preview") + f"?draft={tokens[1]}").status_code, 200)

    @override_settings(UPLOAD_MAX_SESSION_DRAFTS=1)
    def test_db_draft_limit_is_per_kind(self):
        self.upload_article_zip("---\ntitle: Only Article\ncategory: notes\n---\n# A\n\nBody")
        article_token = self.client.session[ARTICLE_SESSION_KEY]["editor_token"]
        self.client.get(reverse("admin_project_upload_blank"))
        project_token = self.client.session[PROJECT_SESSION_KEY]["editor_token"]
        self.assertTrue(UploadDraft.objects.filter(token=article_token).exists())
        self.assertTrue(UploadDraft.objects.filter(token=project_token).exists())
        self.assertEqual(
            UploadDraft.objects.filter(owner=self.user, kind=UploadDraft.KIND_ARTICLE).count(), 1,
        )
        self.assertEqual(
            UploadDraft.objects.filter(owner=self.user, kind=UploadDraft.KIND_PROJECT).count(), 1,
        )


class AutosaveEndpointTests(UploadDraftPersistenceBase):
    def test_inline_image_racing_an_autosave_preserves_both_changes(self):
        self.upload_article_zip("---\ntitle: Initial\n---\n# Article")
        row = UploadDraft.objects.get(owner=self.user)
        write_upload = admin_uploads._write_upload
        other = Client()
        other.force_login(self.user)

        def autosave_during_upload(*args, **kwargs):
            result = write_upload(*args, **kwargs)
            saved = other.post(reverse("admin_upload_autosave"), {
                "editor_token": row.token, "_autosave_revision": row.updated_at.isoformat(),
                "title": "Concurrent title",
            })
            self.assertEqual(saved.status_code, 200)
            row.refresh_from_db()
            return result

        # Both writers see the same wall-clock tick, including the original creation.
        with (
            patch.object(admin_uploads, "_write_upload", side_effect=autosave_during_upload),
            patch.object(timezone, "now", return_value=row.updated_at),
        ):
            response = self.client.post(reverse("admin_upload_inline_image"), {
                "editor_token": row.token,
                "image": SimpleUploadedFile("photo.png", png_bytes(), content_type="image/png"),
            })
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["previous_revision"], row.updated_at.isoformat())
        row.refresh_from_db()
        self.assertEqual(response.json()["updated_at"], row.updated_at.isoformat())
        self.assertEqual(row.title, "Concurrent title")
        self.assertEqual(row.data["image_count"], 1)
        self.assertEqual(row.data["assets"][0]["path"], response.json()["path"])

    def test_live_preview_keeps_staging_active_and_renews_session_periodically(self):
        self.upload_article_zip("---\ntitle: Preview\n---\n# Draft")
        data = self.client.session[ARTICLE_SESSION_KEY]
        staging = Path(data["staging_dir"])
        os.utime(staging, (1_000_000, 1_000_000))
        url = reverse("admin_post_preview_markdown")
        fields = {"editor_token": data["editor_token"], "content": "Edit"}
        preview = self.client.post(url, fields)
        self.assertEqual(preview.status_code, 200)
        self.assertFalse(preview.wsgi_request.session.modified)
        self.assertGreater(staging.stat().st_mtime, 1_000_000)
        session = self.client.session
        session["_draft_activity"] = 0
        session.save()
        self.assertTrue(self.client.post(url, fields).wsgi_request.session.modified)

    def test_versioned_edit_uses_database_state_and_reports_only_conflicting_fields(self):
        self.upload_article_zip("---\ntitle: Original\n---\n# Body\n\nKeep this text")
        token = self.client.session[ARTICLE_SESSION_KEY]["editor_token"]
        page = self.client.get(reverse("admin_upload_preview"), {"draft": token})
        row = UploadDraft.objects.get(token=token)
        original = row.updated_at.isoformat()
        self.assertContains(page, f'data-autosave-revision="{original}"')
        url = reverse("admin_upload_autosave")
        other = Client()
        other.force_login(self.user)
        saved = other.post(url, {
            "editor_token": token, "_autosave_revision": original, "content": "Other tab",
        }).json()
        stale = self.client.post(url, {
            "editor_token": token, "_autosave_revision": original, "title": "New title",
        })
        self.assertEqual(stale.status_code, 409)
        self.assertEqual(stale.json()["values"], {"title": "Original"})
        self.assertEqual(stale.json()["updated_at"], saved["updated_at"])
        with patch("posts.admin_uploads._normalize_draft_asset_urls") as normalize:
            result = self.client.post(url, {
                "editor_token": token, "_autosave_revision": saved["updated_at"], "title": "New title",
            })
            normalize.assert_not_called()
        row.refresh_from_db()
        self.assertEqual(result.json()["updated_at"], row.updated_at.isoformat())
        self.assertEqual(row.data["content"], "Other tab")
        self.assertEqual(row.title, "New title")
        self.assertEqual(self.client.session[ARTICLE_SESSION_KEY]["content"], "Other tab")
        # A stale session cannot overwrite the new title just by opening the editor.
        self.assertContains(other.get(reverse("admin_upload_preview")), "New title")
        row.refresh_from_db()
        self.assertEqual(row.title, "New title")
        row.delete()
        self.assertEqual(self.client.post(url, {
            "editor_token": token, "_autosave_revision": original, "title": "Deleted",
        }).status_code, 404)
        self.assertFalse(UploadDraft.objects.filter(token=token).exists())

    def test_reverting_an_unacknowledged_save_handles_either_arrival_order(self):
        self.client.get(reverse("admin_upload_blank"))
        row = UploadDraft.objects.get(owner=self.user)
        url = reverse("admin_upload_autosave")
        for earlier_arrives_first in (False, True):
            with (
                self.subTest(earlier_arrives_first=earlier_arrives_first),
                patch.object(timezone, "now", return_value=row.updated_at),
            ):
                params = {"editor_token": row.token, "_autosave_revision": row.updated_at.isoformat()}
                earlier = {**params, "title": "Pending"}
                if earlier_arrives_first:
                    self.assertEqual(self.client.post(url, earlier).status_code, 200)
                undo = self.client.post(url, {
                    **params, "title": "", "_autosave_previous": json.dumps({"title": "Pending"}),
                })
                self.assertEqual(undo.status_code, 200)
                self.assertEqual(undo.json()["rebased"], earlier_arrives_first)
                self.assertEqual(self.client.post(url, earlier).status_code, 409)
                row.refresh_from_db()
                self.assertEqual(row.data["title"], "")

    def test_versioned_project_unchecks_media_and_preserves_omitted_fields(self):
        create_legacy_project_draft(
            self,
            "---\ntitle: Study\ncategory: projects\n---\n# Study\n\nOverview",
            [("first.png", png_bytes()), ("second.png", png_bytes("red"))],
        )
        row = UploadDraft.objects.get(owner=self.user)
        row.data.update(project_featured=True, meta_series="Series", project_method="Details")
        row.save()
        first, second = row.data["project_media"]
        url = reverse("admin_project_upload_autosave")
        response = self.client.post(url, {
            "editor_token": row.token, "_autosave_revision": row.updated_at.isoformat(),
            "project_featured": "0", f"media_{first['id']}_include": "0",
            "project_method": "", "meta_series_order": "3",
        })
        self.assertEqual(response.status_code, 200)
        row.refresh_from_db()
        self.assertFalse(row.data["project_featured"])
        self.assertFalse(row.data["project_media"][0]["include"])
        self.assertEqual(row.data["project_media"][1], second)
        self.assertEqual(row.data["project_method"], "")
        self.assertEqual(row.data["meta_series"], "Series")
        self.assertEqual(row.data["meta_series_order"], "3")
        removed = self.client.post(url, {
            "editor_token": row.token, "_autosave_revision": row.updated_at.isoformat(),
            "media_missing_include": "1", "title": "Do not save",
        })
        self.assertEqual(removed.status_code, 409)
        row.refresh_from_db()
        self.assertEqual(row.title, "Study")

    def test_versioned_html_only_accepts_metadata_and_no_op_does_not_rewrite(self):
        self.upload_html_zip("<html><head><title>HTML</title></head><body>Keep this</body></html>")
        row = UploadDraft.objects.get(owner=self.user)
        content = row.data["content"]
        url = reverse("admin_project_upload_autosave")
        response = self.client.post(url, {
            "editor_token": row.token, "_autosave_revision": row.updated_at.isoformat(),
            "title": "Renamed", "content": "Not editable", "staging_dir": "Not editable",
        })
        self.assertEqual(response.status_code, 200)
        row.refresh_from_db()
        self.assertEqual(row.title, "Renamed")
        self.assertEqual(row.data["content"], content)
        self.assertNotEqual(row.data["staging_dir"], "Not editable")
        repeated = self.client.post(url, {
            "editor_token": row.token, "_autosave_revision": row.updated_at.isoformat(),
            "title": "Renamed",
        })
        self.assertEqual(repeated.json()["updated_at"], row.updated_at.isoformat())
        self.assertFalse(repeated.wsgi_request.session.modified)

    def test_article_autosave_updates_fields_partial_and_full_without_publishing(self):
        md = "---\ntitle: Autosave Article\ncategory: notes\n---\n# Body\n\nBody"
        self.upload_article_zip(md)
        data = self.client.session[ARTICLE_SESSION_KEY]
        token = data["editor_token"]
        staging = Path(data["staging_dir"])
        old = 1_000_000
        import os
        os.utime(staging, (old, old))

        # A partial payload updates only the fields it carries.
        response = self.client.post(reverse("admin_upload_autosave"), {
            "editor_token": token, "title": "Autosaved Title", "content": "Autosaved body",
        })
        self.assertEqual(response.status_code, 200)
        payload = response.json()
        self.assertTrue(payload["ok"])
        self.assertEqual(payload["title"], "Autosaved Title")
        self.assertRegex(payload["saved_at"], r"^\d{2}:\d{2}:\d{2}$")
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.title, "Autosaved Title")
        self.assertEqual(row.data["title"], "Autosaved Title")
        self.assertEqual(row.data["content"], "Autosaved body")
        self.assertEqual(row.data["slug"], "")
        self.assertEqual(row.data["category"], "notes")
        self.assertGreater(staging.stat().st_mtime, old + 60)
        self.assertFalse(Post.objects.exists())

        # A full browser-style payload updates selections/options too.
        response = self.client.post(reverse("admin_upload_autosave"), {
            "_autosave_full": "1", "editor_token": token, "title": "Full Title",
            "slug": "full-title", "description": "Full description", "category": "engineering",
            "tags": "a, b", "date": "2026-05-29 12:00:00", "content": "Full body",
            "series": "", "series_order": "",
        })
        self.assertEqual(response.status_code, 200)
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.data["title"], "Full Title")
        self.assertEqual(row.data["slug"], "full-title")
        self.assertEqual(row.data["description"], "Full description")
        self.assertEqual(row.data["category"], "engineering")
        self.assertEqual(row.data["tags"], "a, b")
        self.assertEqual(row.data["date"], "2026-05-29 12:00:00")
        self.assertEqual(row.data["content"], "Full body")
        self.assertFalse(Post.objects.exists())

    def test_autosave_does_not_validate_invalid_values(self):
        self.upload_article_zip("---\ntitle: Invalid Autosave\ncategory: notes\n---\n# Body\n\nBody")
        data = self.client.session[ARTICLE_SESSION_KEY]
        token = data["editor_token"]
        response = self.client.post(reverse("admin_upload_autosave"), {
            "editor_token": token, "title": "Kept", "content": "Kept body",
            "category": "not-a-category", "date": "not-a-date",
        })
        self.assertEqual(response.status_code, 200)
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.data["category"], "not-a-category")
        self.assertEqual(row.data["date"], "not-a-date")
        self.assertFalse(Post.objects.exists())

    def test_structured_project_autosave_syncs_fields_media_series_and_featured(self):
        md = (
            "---\ntitle: Autosave Project\ncategory: projects\n---\n"
            "# Overview\n\n![figure](figure.png)\n"
        )
        create_legacy_project_draft(self, md, [("figure.png", png_bytes("green")), ("other.png", png_bytes("red"))])
        data = self.client.session[PROJECT_SESSION_KEY]
        token = data["editor_token"]
        items = data["project_media"]
        first, second = items[0], items[1]

        # Full browser payload with one media item checked, edited and reordered.
        response = self.client.post(reverse("admin_project_upload_autosave"), {
            "_autosave_full": "1", "editor_token": token,
            "title": "Autosaved Project", "slug": "autosaved-project",
            "description": "Summary", "tags": "robotics", "date": "",
            "content": "Overview text", "project_method": "Method text",
            "project_experiments": "Experiments text", "project_conclusion": "Conclusion text",
            "project_status": "completed", "project_tech_stack": "Django",
            "github_url": "https://github.com/example/repo", "demo_url": "", "paper_url": "",
            "project_featured": "1", "project_featured_present": "1",
            "meta_series": "Autosave Series", "meta_series_order": "2",
            f"media_{first['id']}_include": "1",
            f"media_{first['id']}_title": "Edited media title",
            f"media_{first['id']}_section": "method",
            f"media_{first['id']}_group_name": "Group A",
            f"media_{first['id']}_order": "5",
            f"media_{first['id']}_description": "Edited description",
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.title, "Autosaved Project")
        self.assertEqual(row.data["title"], "Autosaved Project")
        self.assertEqual(row.data["project_status"], "completed")
        self.assertEqual(row.data["project_tech_stack"], "Django")
        self.assertTrue(row.data["project_featured"])
        self.assertEqual(row.data["meta_series"], "Autosave Series")
        self.assertEqual(row.data["meta_series_order"], "2")
        by_id = {item["id"]: item for item in row.data["project_media"]}
        self.assertTrue(by_id[first["id"]]["include"])
        self.assertFalse(by_id[second["id"]]["include"])
        self.assertEqual(by_id[first["id"]]["title"], "Edited media title")
        self.assertEqual(by_id[first["id"]]["section"], "method")
        self.assertEqual(by_id[first["id"]]["group_name"], "Group A")
        self.assertEqual(by_id[first["id"]]["order"], "5")
        self.assertFalse(Post.objects.exists())

        # Partial media update only changes the named field, without unchecking items.
        response = self.client.post(reverse("admin_project_upload_autosave"), {
            "editor_token": token, f"media_{first['id']}_title": "Partial title",
        })
        self.assertEqual(response.status_code, 200)
        row = UploadDraft.objects.get(token=token)
        by_id = {item["id"]: item for item in row.data["project_media"]}
        self.assertEqual(by_id[first["id"]]["title"], "Partial title")
        self.assertTrue(by_id[first["id"]]["include"])
        self.assertEqual(row.data["title"], "Autosaved Project")

        # The sentinel represents an unchecked project_featured checkbox.
        response = self.client.post(reverse("admin_project_upload_autosave"), {
            "editor_token": token, "title": "Still Autosaved", "project_featured_present": "1",
        })
        self.assertEqual(response.status_code, 200)
        row = UploadDraft.objects.get(token=token)
        self.assertFalse(row.data["project_featured"])
        self.assertEqual(row.data["title"], "Still Autosaved")

    def test_html_project_autosave_updates_metadata_only(self):
        html = (
            "<html><head><title>HTML Autosave</title></head><body>"
            "<figure><img src='figure.png'><figcaption>Cap</figcaption></figure><p>Body</p></body></html>"
        )
        self.upload_html_zip(html, [("figure.png", png_bytes("green"))])
        data = self.client.session[PROJECT_SESSION_KEY]
        token = data["editor_token"]
        original_content = data["content"]
        response = self.client.post(reverse("admin_project_upload_autosave"), {
            "editor_token": token, "title": "HTML Autosaved", "slug": "html-autosaved",
            "description": "HTML description", "project_status": "archived",
            "project_tech_stack": "Python", "project_featured_present": "1",
        })
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.json()["ok"])
        row = UploadDraft.objects.get(token=token)
        self.assertEqual(row.title, "HTML Autosaved")
        self.assertEqual(row.data["title"], "HTML Autosaved")
        self.assertEqual(row.data["slug"], "html-autosaved")
        self.assertEqual(row.data["description"], "HTML description")
        self.assertEqual(row.data["project_status"], "archived")
        self.assertEqual(row.data["project_tech_stack"], "Python")
        self.assertFalse(row.data["project_featured"])
        self.assertEqual(row.data["content"], original_content)
        self.assertEqual(len(row.data["project_media"]), 1)
        self.assertFalse(Post.objects.exists())
        # Autosave preserves the existing project HTML preview content.
        preview = self.client.get(reverse("admin_project_upload_preview") + f"?draft={token}")
        self.assertEqual(preview.status_code, 200)
        self.assertContains(preview, "HTML Autosaved")
        self.assertContains(preview, "Cap")

    def test_autosave_rejects_unknown_foreign_and_non_post_requests_with_json(self):
        md = "---\ntitle: Own Draft\ncategory: notes\n---\n# Body\n\nBody"
        self.upload_article_zip(md)
        data = self.client.session[ARTICLE_SESSION_KEY]
        token = data["editor_token"]
        get_response = self.client.get(reverse("admin_upload_autosave"))
        self.assertEqual(get_response.status_code, 405)
        self.assertFalse(get_response.json()["ok"])

        unknown = self.client.post(reverse("admin_upload_autosave"), {
            "editor_token": "missing-token", "title": "Nope",
        })
        self.assertEqual(unknown.status_code, 404)
        self.assertFalse(unknown.json()["ok"])
        missing = self.client.post(reverse("admin_upload_autosave"), {"title": "Nope"})
        self.assertEqual(missing.status_code, 404)
        self.assertFalse(missing.json()["ok"])

        other = get_user_model().objects.create_superuser("autosave-other", "autosave-other@example.invalid", "pw")
        other_client = Client()
        other_client.force_login(other)
        foreign = other_client.post(reverse("admin_upload_autosave"), {
            "editor_token": token, "title": "Hijacked",
        })
        self.assertEqual(foreign.status_code, 404)
        self.assertFalse(foreign.json()["ok"])
        self.assertEqual(UploadDraft.objects.get(token=token).title, "Own Draft")

    def test_autosave_requires_content_permission_and_csrf(self):
        _, no_perm = self.make_staff()
        self.assertEqual(no_perm.post(reverse("admin_upload_autosave"), {
            "editor_token": "x", "title": "Nope",
        }).status_code, 403)
        self.assertEqual(no_perm.post(reverse("admin_project_upload_autosave"), {
            "editor_token": "x", "title": "Nope",
        }).status_code, 403)
        _, project_only = self.make_staff("add_project")
        self.assertEqual(project_only.post(reverse("admin_upload_autosave"), {
            "editor_token": "x", "title": "Nope",
        }).status_code, 403)

        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.user)
        page = csrf_client.get(reverse("admin_upload_blank"), follow=True)
        self.assertEqual(page.status_code, 200)
        data = csrf_client.session[ARTICLE_SESSION_KEY]
        token = data["editor_token"]
        self.remember_staging(token)
        url = reverse("admin_upload_autosave")
        forbidden = csrf_client.post(url, {"editor_token": token, "title": "No CSRF"})
        self.assertEqual(forbidden.status_code, 403)
        self.assertEqual(UploadDraft.objects.get(token=token).data["title"], "")
        csrf_value = csrf_client.cookies["csrftoken"].value
        allowed = csrf_client.post(
            url,
            {"editor_token": token, "title": "With CSRF", "content": "With CSRF body"},
            HTTP_X_CSRFTOKEN=csrf_value,
        )
        self.assertEqual(allowed.status_code, 200)
        self.assertTrue(allowed.json()["ok"])
        self.assertEqual(UploadDraft.objects.get(token=token).data["title"], "With CSRF")

    def test_preview_forms_expose_autosave_urls_status_and_sentinel(self):
        self.upload_article_zip("---\ntitle: Form Article\ncategory: notes\n---\n# Body\n\nBody")
        article = self.client.get(reverse("admin_upload_preview")).content.decode("utf-8")
        self.assertIn(f'data-autosave-url="{reverse("admin_upload_autosave")}"', article)
        self.assertIn("data-autosave-status", article)
        self.assertNotIn('name="project_featured_present"', article)

        self.client.get(reverse("admin_project_upload_blank"))
        project = self.client.get(reverse("admin_project_upload_preview")).content.decode("utf-8")
        self.assertIn(f'data-autosave-url="{reverse("admin_project_upload_autosave")}"', project)
        self.assertIn("data-autosave-status", project)
        self.assertIn('name="project_featured_present"', project)

        html = "<html><head><title>Form HTML</title></head><body><p>Body</p></body></html>"
        self.upload_html_zip(html)
        html_page = self.client.get(reverse("admin_project_upload_preview")).content.decode("utf-8")
        self.assertIn(f'data-autosave-url="{reverse("admin_project_upload_autosave")}"', html_page)
        self.assertIn("data-autosave-status", html_page)
        self.assertIn('name="project_featured_present"', html_page)

        script = (Path(__file__).resolve().parent.parent / "static" / "admin" / "workflow.js").read_text(encoding="utf-8")
        self.assertIn("data-autosave-url", script)
        self.assertIn("已自动保存", script)
        self.assertIn("AUTOSAVE_DELAY = 1600", script)

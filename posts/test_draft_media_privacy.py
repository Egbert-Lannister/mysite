"""Draft media privacy: private storage, protected access, and publish/withdraw migration."""

from __future__ import annotations

import io
import shutil
import tempfile
import zipfile
from pathlib import Path

from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import Client, TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from PIL import Image

from .admin_uploads import ARTICLE_SESSION_KEY, PROJECT_SESSION_KEY
from .models import Post, ProjectMedia, compute_content_hash
from .services import process_markdown_content
from .storage import (
    DRAFT_MEDIA_URL_PREFIX,
    DRAFT_PREFIX,
    draft_media_url,
    get_private_media_root,
)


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
        "title": data.get("title") or "Draft Article",
        "slug": "draft-article",
        "description": data.get("description", ""),
        "category": data.get("category") or "notes",
        "tags": data.get("tags", ""),
        "date": data.get("date", ""),
        "content": data.get("content") or "Body",
        "series": "",
        "series_order": "",
        "action": "draft",
    }
    if payload["category"] == "projects":
        payload["category"] = "notes"
    payload.update(overrides)
    return payload


def structured_payload(data, **overrides):
    payload = {
        "editor_token": data["editor_token"],
        "title": data.get("title") or "Draft Project",
        "slug": "draft-project",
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
        "action": "draft",
    }
    payload.update(overrides)
    return payload


def html_payload(data, **overrides):
    payload = {
        "editor_token": data["editor_token"],
        "title": "HTML Draft",
        "slug": "html-draft",
        "description": "",
        "tags": "",
        "date": "",
        "project_status": "active",
        "project_tech_stack": "",
        "github_url": "",
        "demo_url": "",
        "paper_url": "",
        "action": "draft",
    }
    payload.update(overrides)
    return payload


class DraftMediaPrivacyBase(TestCase):
    def setUp(self):
        super().setUp()
        self.user = get_user_model().objects.create_superuser(
            "privacy-admin", "privacy-admin@example.invalid", "pw"
        )
        self.client.force_login(self.user)
        self.temporary = tempfile.TemporaryDirectory(prefix="draft_privacy_")
        self.addCleanup(self.temporary.cleanup)
        self.media_root = Path(self.temporary.name) / "media"
        self.private_root = Path(self.temporary.name) / "private_media"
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
        for data in list((session.get(key + "_drafts") or {}).values()) + [session.get(key)]:
            if isinstance(data, dict) and data.get("staging_dir"):
                if data["staging_dir"] not in self.staging:
                    self.staging.append(data["staging_dir"])

    def upload_article_zip(self, md, assets=()):
        response = self.client.post(reverse("admin_upload"), {
            "upload_file": SimpleUploadedFile(
                "article.zip", zip_bytes([("article.md", md), *assets]), content_type="application/zip",
            ),
        })
        self.remember_staging(ARTICLE_SESSION_KEY)
        return response

    def upload_project_zip(self, md, assets=()):
        response = self.client.post(reverse("admin_project_upload"), {
            "import_mode": "markdown",
            "upload_file": SimpleUploadedFile(
                "project.zip", zip_bytes([("project.md", md), *assets]), content_type="application/zip",
            ),
        })
        self.remember_staging(PROJECT_SESSION_KEY)
        return response

    def upload_html_zip(self, html, assets=()):
        response = self.client.post(reverse("admin_project_upload"), {
            "import_mode": "html",
            "upload_file": SimpleUploadedFile(
                "project.zip", zip_bytes([("index.html", html), *assets]), content_type="application/zip",
            ),
        })
        self.remember_staging(PROJECT_SESSION_KEY)
        return response

    def make_staff(self, *codenames):
        user = get_user_model().objects.create_user(
            f"privacy-staff-{'-'.join(codenames) or 'none'}",
            "privacy-staff@example.invalid", "pw", is_staff=True,
        )
        for codename in codenames:
            user.user_permissions.add(Permission.objects.get(codename=codename))
        client = self.client_class()
        client.force_login(user)
        return user, client

    def assert_private_media(self, storage_name, *, public_relative=None):
        self.assertTrue(storage_name.startswith(DRAFT_PREFIX), storage_name)
        public_relative = public_relative or storage_name[len(DRAFT_PREFIX):]
        self.assertTrue((self.private_root / public_relative).is_file(), public_relative)
        self.assertFalse((self.media_root / public_relative).exists(), public_relative)

    def assert_public_media(self, storage_name, *, public_relative=None):
        self.assertFalse(storage_name.startswith(DRAFT_PREFIX), storage_name)
        public_relative = public_relative or storage_name
        self.assertTrue((self.media_root / public_relative).is_file(), public_relative)
        self.assertFalse((self.private_root / public_relative).exists(), public_relative)

    def protected_url(self, storage_name):
        return draft_media_url(storage_name)

    def get_media(self, client, url):
        response = client.get(url)
        if getattr(response, "streaming", False):
            b"".join(response.streaming_content)
        return response

    def _article_admin_payload(self, post, *, publish=True, **overrides):
        local_date = timezone.localtime(post.date)
        payload = {
            "title": post.title,
            "slug": post.slug,
            "description": post.description or "",
            "content": post.content,
            "category": post.category if post.category != "projects" else "notes",
            "tags": "",
            "date_0": local_date.strftime("%Y-%m-%d"),
            "date_1": local_date.strftime("%H:%M:%S"),
            "series": str(post.series_id or ""),
            "series_order": str(post.series_order or ""),
        }
        if publish:
            payload["published"] = "on"
        payload.update(overrides)
        return payload

    def _project_admin_payload(self, post, *, publish, extra_media=(), cover=None, **overrides):
        local_date = timezone.localtime(post.date)
        payload = {
            "title": post.title,
            "slug": post.slug,
            "description": post.description or "",
            "project_status": post.project_status,
            "project_tech_stack": post.project_tech_stack or "",
            "tags": "",
            "github_url": post.github_url or "",
            "paper_url": post.paper_url or "",
            "demo_url": post.demo_url or "",
            "content": post.content or "",
            "date_0": local_date.strftime("%Y-%m-%d"),
            "date_1": local_date.strftime("%H:%M:%S"),
        }
        if post.project_content_mode != "html":
            payload["project_method"] = post.project_method or ""
            payload["project_experiments"] = post.project_experiments or ""
            payload["project_conclusion"] = post.project_conclusion or ""
        if publish:
            payload["published"] = "on"
        if post.project_featured:
            payload["project_featured"] = "on"
        if cover is not None:
            payload["project_cover"] = cover
        existing = list(post.project_media.order_by("pk"))
        for index, media in enumerate(existing):
            payload.update({
                f"project_media-{index}-id": str(media.pk),
                f"project_media-{index}-project": str(post.pk),
                f"project_media-{index}-kind": media.kind,
                f"project_media-{index}-section": media.section,
                f"project_media-{index}-title": media.title or "Media",
                f"project_media-{index}-group_name": media.group_name or "",
                f"project_media-{index}-description": media.description or "",
                f"project_media-{index}-order": str(media.order or 0),
            })
        total = len(existing) + len(extra_media)
        for offset, media in enumerate(extra_media):
            index = len(existing) + offset
            payload.update({
                f"project_media-{index}-project": str(post.pk),
                f"project_media-{index}-file": media["file"],
                f"project_media-{index}-kind": media.get("kind", "image"),
                f"project_media-{index}-section": media.get("section", "results"),
                f"project_media-{index}-title": media.get("title", "Uploaded media"),
                f"project_media-{index}-group_name": media.get("group_name", ""),
                f"project_media-{index}-description": media.get("description", ""),
                f"project_media-{index}-order": str(media.get("order", index + 1)),
            })
        payload.update({
            "project_media-TOTAL_FORMS": str(total),
            "project_media-INITIAL_FORMS": str(len(existing)),
            "project_media-MIN_NUM_FORMS": "0",
            "project_media-MAX_NUM_FORMS": "1000",
            "_save": "Save",
        })
        payload.update(overrides)
        return payload


class DraftStorageTests(DraftMediaPrivacyBase):
    def test_storage_routes_drafts_to_private_root_and_others_to_media_root(self):
        self.assertEqual(get_private_media_root(), self.private_root.resolve())
        saved = default_storage.save("drafts/posts/demo/file one.png", ContentFile(png_bytes()))
        self.assertEqual(saved, "drafts/posts/demo/file one.png")
        self.assertTrue((self.private_root / "posts" / "demo" / "file one.png").is_file())
        self.assertFalse((self.media_root / "posts" / "demo" / "file one.png").exists())
        self.assertEqual(
            default_storage.url(saved),
            DRAFT_MEDIA_URL_PREFIX + "posts/demo/file%20one.png",
        )
        self.assertEqual(default_storage.path(saved), str(self.private_root / "posts" / "demo" / "file one.png"))
        self.assertTrue(default_storage.exists(saved))
        self.assertEqual(default_storage.size(saved), len(png_bytes()))
        self.assertEqual(b"".join(default_storage.open(saved).chunks()), png_bytes())

        public = default_storage.save("posts/demo/public.png", ContentFile(png_bytes("red")))
        self.assertEqual(public, "posts/demo/public.png")
        self.assertTrue((self.media_root / "posts" / "demo" / "public.png").is_file())
        self.assertFalse((self.private_root / "posts" / "demo" / "public.png").exists())
        self.assertEqual(default_storage.url(public), "/media/posts/demo/public.png")

        default_storage.delete(saved)
        self.assertFalse((self.private_root / "posts" / "demo" / "file one.png").exists())
        default_storage.delete(public)
        self.assertFalse((self.media_root / "posts" / "demo" / "public.png").exists())

    def test_private_root_tracks_media_root_override(self):
        self.assertEqual(get_private_media_root(), self.private_root.resolve())
        with tempfile.TemporaryDirectory(prefix="other_media_") as other:
            other_root = Path(other) / "media"
            with override_settings(MEDIA_ROOT=other_root):
                self.assertEqual(get_private_media_root(), (Path(other) / "private_media").resolve())
                self.assertEqual(get_private_media_root().parent, other_root.parent.resolve())

    def test_process_markdown_content_auto_uses_private_media_for_unpublished_posts(self):
        source = Path(self.temporary.name) / "source"
        source.mkdir()
        image = source / "figure.png"
        image.write_bytes(png_bytes("red"))
        post, created, _ = process_markdown_content(
            "![figure](figure.png)", [image], source,
            overrides={
                "title": "Auto Private", "slug": "auto-private",
                "category": "notes", "published": False,
            },
        )
        self.assertTrue(created)
        self.assertFalse(post.published)
        self.assertIn("/admin/draft-media/posts/auto-private/figure.png", post.content)
        self.assert_private_media("drafts/posts/auto-private/figure.png")


class ArticleDraftMediaTests(DraftMediaPrivacyBase):
    def test_upload_draft_media_is_private_and_protected_by_content_permission(self):
        md = "---\ntitle: Private Article\ncategory: notes\n---\n# Body\n\n![figure](figure.png)\n"
        response = self.upload_article_zip(md, [("figure.png", png_bytes("red"))])
        self.assertEqual(response.status_code, 302)
        data = self.client.session[ARTICLE_SESSION_KEY]
        response = self.client.post(reverse("admin_upload_preview"), article_payload(
            data, title="Private Article", slug="private-article", content=data["content"],
        ))
        self.assertEqual(response.status_code, 302)
        post = Post.objects.get(slug="private-article")
        self.assertFalse(post.published)
        draft_url = "/admin/draft-media/posts/private-article/figure.png"
        self.assertIn(draft_url, post.content)
        self.assertNotIn("/media/posts/private-article/", post.content)
        self.assert_private_media("drafts/posts/private-article/figure.png")
        self.assertFalse((self.media_root / "posts" / "private-article").exists())

        # Unknown/no-permission users must not read the protected URL.
        anonymous = Client()
        self.assertNotEqual(anonymous.get(draft_url).status_code, 200)
        ordinary = get_user_model().objects.create_user("ordinary", "ordinary@example.invalid", "pw")
        ordinary_client = Client()
        ordinary_client.force_login(ordinary)
        self.assertIn(ordinary_client.get(draft_url).status_code, (302, 403))
        _, staff_none = self.make_staff()
        self.assertEqual(staff_none.get(draft_url).status_code, 403)
        _, staff_wrong = self.make_staff("add_project")
        self.assertEqual(staff_wrong.get(draft_url).status_code, 403)
        _, viewer = self.make_staff("view_post")
        asset = viewer.get(draft_url)
        self.assertEqual(asset.status_code, 200)
        self.assertEqual(b"".join(asset.streaming_content), png_bytes("red"))
        self.assertIn("no-store", asset["Cache-Control"])
        _, changer = self.make_staff("change_post")
        self.assertEqual(self.get_media(changer, draft_url).status_code, 200)
        self.assertEqual(self.get_media(self.client, draft_url).status_code, 200)

        # Draft is not public and its admin change page still works.
        self.assertEqual(self.client.get(post.get_absolute_url()).status_code, 404)
        change_page = self.client.get(reverse("admin:posts_post_change", args=[post.pk]))
        self.assertEqual(change_page.status_code, 200)
        self.assertContains(change_page, draft_url)

    def test_standard_admin_publish_migrates_inline_media_and_updates_urls(self):
        md = (
            "---\ntitle: Admin Publish Article\ncategory: notes\n---\n"
            "# Body\n\n![figure](figure.png)\n"
        )
        self.upload_article_zip(md, [("figure.png", png_bytes("red"))])
        data = self.client.session[ARTICLE_SESSION_KEY]
        self.client.post(reverse("admin_upload_preview"), article_payload(
            data, title="Admin Publish Article", slug="admin-publish-article", content=data["content"],
        ))
        post = Post.objects.get(slug="admin-publish-article")
        draft_url = "/admin/draft-media/posts/admin-publish-article/figure.png"
        self.assertIn(draft_url, post.content)

        response = self.client.post(
            reverse("admin:posts_post_change", args=[post.pk]),
            self._article_admin_payload(post, publish=True, content=post.content),
        )
        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        public_url = "/media/posts/admin-publish-article/figure.png"
        self.assertTrue(post.published)
        self.assertIn(public_url, post.content)
        self.assertNotIn("/admin/draft-media/", post.content)
        self.assert_public_media("posts/admin-publish-article/figure.png")
        self.assertEqual(self.client.get(draft_url).status_code, 404)
        public_page = self.client.get(post.get_absolute_url())
        self.assertEqual(public_page.status_code, 200)
        self.assertContains(public_page, public_url)
        self.assertNotContains(public_page, "/admin/draft-media/")

    def test_standard_admin_withdraw_and_republish_moves_inline_media(self):
        md = "---\ntitle: Admin Withdraw\ncategory: notes\n---\n# Body\n\n![figure](figure.png)\n"
        self.upload_article_zip(md, [("figure.png", png_bytes("green"))])
        data = self.client.session[ARTICLE_SESSION_KEY]
        self.client.post(reverse("admin_upload_preview"), article_payload(
            data, title="Admin Withdraw", slug="admin-withdraw", content=data["content"], action="publish",
        ))
        post = Post.objects.get(slug="admin-withdraw")
        public_url = "/media/posts/admin-withdraw/figure.png"
        draft_url = "/admin/draft-media/posts/admin-withdraw/figure.png"

        response = self.client.post(
            reverse("admin:posts_post_change", args=[post.pk]),
            self._article_admin_payload(post, publish=False),
        )
        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        self.assertFalse(post.published)
        self.assertIn(draft_url, post.content)
        self.assertNotIn(public_url, post.content)
        self.assert_private_media("drafts/posts/admin-withdraw/figure.png")
        self.assertFalse((self.media_root / "posts" / "admin-withdraw" / "figure.png").exists())
        self.assertEqual(self.client.get(public_url).status_code, 404)
        _, viewer = self.make_staff("view_post")
        self.assertEqual(self.get_media(viewer, draft_url).status_code, 200)

        response = self.client.post(
            reverse("admin:posts_post_change", args=[post.pk]),
            self._article_admin_payload(post, publish=True),
        )
        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        self.assertTrue(post.published)
        self.assertIn(public_url, post.content)
        self.assert_public_media("posts/admin-withdraw/figure.png")

    def test_draft_inline_media_with_parentheses_is_served_from_protected_url(self):
        md = (
            "---\ntitle: Spaced Draft\ncategory: notes\n---\n"
            "# Body\n\n![figure](figure%281%29.png)\n"
        )
        self.upload_article_zip(md, [("figure(1).png", png_bytes("blue"))])
        data = self.client.session[ARTICLE_SESSION_KEY]
        self.client.post(reverse("admin_upload_preview"), article_payload(
            data, title="Spaced Draft", slug="spaced-draft", content=data["content"], action="draft",
        ))
        post = Post.objects.get(slug="spaced-draft")
        draft_url = "/admin/draft-media/posts/spaced-draft/figure%281%29.png"
        self.assertIn(draft_url, post.content)
        self.assert_private_media("drafts/posts/spaced-draft/figure(1).png")
        asset = self.get_media(self.client, draft_url)
        self.assertEqual(asset.status_code, 200)
        self.assertEqual(asset["Content-Type"], "image/png")

    def test_make_unpublished_then_make_published_roundtrip(self):
        md = "---\ntitle: Roundtrip\ncategory: notes\n---\n# Body\n\n![figure](figure.png)\n"
        self.upload_article_zip(md, [("figure.png", png_bytes("blue"))])
        data = self.client.session[ARTICLE_SESSION_KEY]
        self.client.post(reverse("admin_upload_preview"), article_payload(
            data, title="Roundtrip", slug="roundtrip", content=data["content"], action="publish",
        ))
        post = Post.objects.get(slug="roundtrip")
        public_url = "/media/posts/roundtrip/figure.png"
        self.assertIn(public_url, post.content)
        self.assert_public_media("posts/roundtrip/figure.png")
        orphan = self.media_root / "posts" / "roundtrip" / "orphan.png"
        orphan.write_bytes(png_bytes("green"))

        # Withdraw through the admin action.
        response = self.client.post(reverse("admin:posts_post_changelist"), {
            "action": "make_unpublished",
            "_selected_action": [str(post.pk)],
            "select_across": "0",
            "index": "0",
        })
        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        draft_url = "/admin/draft-media/posts/roundtrip/figure.png"
        self.assertFalse(post.published)
        self.assertIn(draft_url, post.content)
        self.assertNotIn(public_url, post.content)
        self.assert_private_media("drafts/posts/roundtrip/figure.png")
        self.assertFalse((self.media_root / "posts" / "roundtrip" / "figure.png").exists())
        self.assertFalse(orphan.exists())
        self.assertTrue((self.private_root / "posts" / "roundtrip" / "orphan.png").is_file())
        _, viewer = self.make_staff("view_post")
        self.assertEqual(self.get_media(viewer, draft_url).status_code, 200)
        self.assertEqual(self.client.get(public_url).status_code, 404)

        # Republish through the admin action.
        response = self.client.post(reverse("admin:posts_post_changelist"), {
            "action": "make_published",
            "_selected_action": [str(post.pk)],
            "select_across": "0",
            "index": "0",
        })
        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        self.assertTrue(post.published)
        self.assertIn(public_url, post.content)
        self.assertNotIn("/admin/draft-media/", post.content)
        self.assert_public_media("posts/roundtrip/figure.png")
        self.assertEqual(self.client.get(draft_url).status_code, 404)

    def test_withdrawing_does_not_move_inline_media_still_used_by_another_published_post(self):
        shared_url = "/media/posts/shared-source/fig.png"
        shared_path = self.media_root / "posts" / "shared-source" / "fig.png"
        shared_path.parent.mkdir(parents=True, exist_ok=True)
        shared_path.write_bytes(png_bytes("green"))
        other = Post.objects.create(
            title="Other published", slug="other-published", content=f"![shared]({shared_url})",
            category="notes", date=timezone.now(), published=True,
        )
        post = Post.objects.create(
            title="Withdrawing", slug="withdrawing", content=f"![shared]({shared_url})",
            category="notes", date=timezone.now(), published=True,
        )
        unpublished = self.client.post(reverse("admin:posts_post_changelist"), {
            "action": "make_unpublished",
            "_selected_action": [str(post.pk)],
            "select_across": "0",
            "index": "0",
        })
        self.assertEqual(unpublished.status_code, 302)
        post.refresh_from_db()
        other.refresh_from_db()
        # The shared file stays public while another published post still references it.
        self.assertTrue(shared_path.is_file())
        self.assertIn(shared_url, other.content)
        self.assertIn(shared_url, post.content)


class StructuredProjectDraftMediaTests(DraftMediaPrivacyBase):
    def _create_draft(self):
        md = (
            "---\n"
            "title: Private Project\n"
            "category: projects\n"
            "project_method: |\n"
            "  ![method](method.png)\n"
            "project_experiments: |\n"
            "  [rollout](videos/demo.mp4)\n"
            "---\n"
            "# Overview\n\n"
            "![overview](overview.png)\n"
        )
        response = self.upload_project_zip(md, [
            ("overview.png", png_bytes("red")),
            ("method.png", png_bytes("green")),
            ("videos/demo.mp4", b"fake-video-bytes"),
        ])
        self.assertEqual(response.status_code, 302)
        data = self.client.session[PROJECT_SESSION_KEY]
        items = {item["filename"]: item for item in data["project_media"]}
        # Set the overview image as cover (it is not included as ProjectMedia).
        response = self.client.post(reverse("admin_project_upload_preview"), structured_payload(
            data, title="Private Project", slug="private-project",
            action=f"cover_media:{items['overview.png']['id']}",
        ))
        self.assertEqual(response.status_code, 302)
        data = self.client.session[PROJECT_SESSION_KEY]
        include = {}
        for filename in ("method.png", "demo.mp4"):
            item = items[filename]
            include.update({
                f"media_{item['id']}_include": "1",
                f"media_{item['id']}_title": filename,
                f"media_{item['id']}_section": "results",
                f"media_{item['id']}_group_name": "",
                f"media_{item['id']}_order": "1",
                f"media_{item['id']}_description": "",
            })
        response = self.client.post(reverse("admin_project_upload_preview"), structured_payload(
            data, title="Private Project", slug="private-project", action="draft", **include,
        ))
        self.assertEqual(response.status_code, 302)
        return Post.objects.get(slug="private-project")

    def test_project_draft_inline_media_cover_are_private_and_publish_action_migrates(self):
        post = self._create_draft()
        self.assertFalse(post.published)
        slug = post.slug
        self.assertIn(f"/admin/draft-media/posts/{slug}/overview.png", post.content)
        self.assertIn(f"/admin/draft-media/posts/{slug}/method.png", post.project_method)
        video = ProjectMedia.objects.get(project=post, kind="video")
        image = ProjectMedia.objects.get(project=post, kind="image")
        self.assertIn(video.file.url, post.project_experiments)
        self.assertNotIn("/media/", post.content + post.project_method + post.project_experiments)

        self.assert_private_media(f"drafts/posts/{slug}/overview.png")
        self.assert_private_media(f"drafts/posts/{slug}/method.png")
        self.assert_private_media(video.file.name)
        self.assert_private_media(image.file.name)
        self.assert_private_media(post.project_cover.name)
        self.assertFalse((self.media_root / "posts" / slug).exists())
        self.assertFalse((self.media_root / "projects" / slug).exists())
        self.assertFalse((self.media_root / "project_covers" / slug).exists())
        for url in (
            f"/admin/draft-media/posts/{slug}/overview.png",
            f"/admin/draft-media/posts/{slug}/method.png",
            video.file.url,
            image.file.url,
            post.project_cover.url,
        ):
            self.assertTrue(url.startswith(DRAFT_MEDIA_URL_PREFIX), url)

        # Protected permissions for project media.
        _, viewer = self.make_staff("view_project")
        _, changer = self.make_staff("change_project")
        _, article_only = self.make_staff("change_post")
        for url in (f"/admin/draft-media/posts/{slug}/method.png", video.file.url, post.project_cover.url):
            self.assertEqual(self.get_media(viewer, url).status_code, 200, url)
            self.assertEqual(self.get_media(changer, url).status_code, 200, url)
            self.assertEqual(article_only.get(url).status_code, 403, url)
        self.assertNotEqual(Client().get(video.file.url).status_code, 200)

        # Admin change page for the draft still renders the inline preview and media links.
        admin_page = self.client.get(reverse("admin:posts_project_change", args=[post.pk]))
        self.assertEqual(admin_page.status_code, 200)
        self.assertContains(admin_page, video.file.url)
        self.assertEqual(self.client.get(post.get_absolute_url()).status_code, 404)

        # Publish through the bulk admin action.
        response = self.client.post(reverse("admin:posts_project_changelist"), {
            "action": "make_published",
            "_selected_action": [str(post.pk)],
            "select_across": "0",
            "index": "0",
        })
        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        video.refresh_from_db()
        image.refresh_from_db()
        self.assertTrue(post.published)
        for value in (post.content, post.project_method, post.project_experiments, post.project_conclusion):
            self.assertNotIn("/admin/draft-media/", value or "")
        for storage_name in (f"posts/{slug}/overview.png", f"posts/{slug}/method.png", f"projects/{slug}/" + video.file.name.split("/")[-1]):
            self.assertTrue((self.media_root / storage_name).is_file(), storage_name)
            self.assertFalse((self.private_root / storage_name).exists(), storage_name)
        self.assertFalse(video.file.name.startswith(DRAFT_PREFIX))
        self.assertFalse(image.file.name.startswith(DRAFT_PREFIX))
        self.assertFalse(post.project_cover.name.startswith(DRAFT_PREFIX))
        self.assertTrue((self.media_root / video.file.name).is_file())
        self.assertTrue((self.media_root / post.project_cover.name).is_file())
        self.assertFalse((self.private_root / video.file.name).exists())
        self.assertFalse((self.private_root / post.project_cover.name).exists())
        self.assertIn("/media/posts/" + slug + "/overview.png", post.content)
        self.assertIn("/media/posts/" + slug + "/method.png", post.project_method)
        self.assertIn("/media/" + video.file.name, post.project_experiments)
        self.assertNotIn("videos/demo.mp4", post.project_experiments)
        self.assertNotIn("/admin/draft-media/", post.content + post.project_method + post.project_experiments)
        self.assertEqual(post.content_hash, compute_content_hash(post.content))
        page = self.client.get(post.get_absolute_url())
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "/media/posts/" + slug + "/overview.png")
        self.assertContains(page, video.file.url)
        self.assertNotContains(page, "/admin/draft-media/")
        self.assertEqual(self.client.get(f"/admin/draft-media/posts/{slug}/overview.png").status_code, 404)

        # Withdraw again: own media goes back to private and old public URLs disappear.
        response = self.client.post(reverse("admin:posts_project_changelist"), {
            "action": "make_unpublished",
            "_selected_action": [str(post.pk)],
            "select_across": "0",
            "index": "0",
        })
        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        video.refresh_from_db()
        image.refresh_from_db()
        self.assertFalse(post.published)
        self.assertIn(f"/admin/draft-media/posts/{slug}/overview.png", post.content)
        self.assertIn(f"/admin/draft-media/posts/{slug}/method.png", post.project_method)
        self.assertTrue(video.file.name.startswith(DRAFT_PREFIX + "projects/" + slug + "/"))
        self.assertTrue(post.project_cover.name.startswith(DRAFT_PREFIX + "project_covers/" + slug + "/"))
        self.assertFalse((self.media_root / "posts" / slug).exists())
        self.assertFalse((self.media_root / video.file.name[len(DRAFT_PREFIX):]).exists())
        self.assertFalse((self.media_root / post.project_cover.name[len(DRAFT_PREFIX):]).exists())
        self.assertTrue((self.private_root / video.file.name[len(DRAFT_PREFIX):]).is_file())
        self.assertTrue((self.private_root / post.project_cover.name[len(DRAFT_PREFIX):]).is_file())

        # Republish once more: roundtrip stays consistent.
        response = self.client.post(reverse("admin:posts_project_changelist"), {
            "action": "make_published",
            "_selected_action": [str(post.pk)],
            "select_across": "0",
            "index": "0",
        })
        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        video.refresh_from_db()
        self.assertTrue(post.published)
        self.assertFalse(video.file.name.startswith(DRAFT_PREFIX))
        self.assertTrue((self.media_root / video.file.name).is_file())
        self.assertIn("/media/" + video.file.name, post.project_experiments)

    def test_standard_admin_adds_cover_and_media_to_draft_as_private_files(self):
        self.client.get(reverse("admin_project_upload_blank"))
        data = self.client.session[PROJECT_SESSION_KEY]
        response = self.client.post(reverse("admin_project_upload_preview"), structured_payload(
            data, title="Admin Draft", slug="admin-draft", content="Draft overview", action="draft",
        ))
        self.assertEqual(response.status_code, 302)
        post = Post.objects.get(slug="admin-draft")
        self.assertFalse(post.published)

        response = self.client.post(
            reverse("admin:posts_project_change", args=[post.pk]),
            self._project_admin_payload(
                post, publish=False,
                cover=SimpleUploadedFile("cover.png", png_bytes("blue"), content_type="image/png"),
                extra_media=[{
                    "file": SimpleUploadedFile("diagram one.png", png_bytes("green"), content_type="image/png"),
                    "kind": "image", "section": "method", "title": "Draft diagram", "order": 1,
                }],
            ),
        )
        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        self.assertFalse(post.published)
        self.assertTrue(post.project_cover.name.startswith(f"{DRAFT_PREFIX}project_covers/admin-draft/"))
        self.assert_private_media(post.project_cover.name)
        media = ProjectMedia.objects.get(project=post)
        self.assertTrue(media.file.name.startswith(f"{DRAFT_PREFIX}projects/admin-draft/"))
        self.assert_private_media(media.file.name)
        self.assertFalse((self.media_root / "project_covers" / "admin-draft").exists())
        self.assertFalse((self.media_root / "projects" / "admin-draft").exists())
        self.assertTrue(post.project_cover.url.startswith(DRAFT_MEDIA_URL_PREFIX))
        self.assertTrue(media.file.url.startswith(DRAFT_MEDIA_URL_PREFIX))
        _, viewer = self.make_staff("view_project")
        self.assertEqual(self.get_media(viewer, media.file.url).status_code, 200)
        self.assertEqual(self.get_media(viewer, post.project_cover.url).status_code, 200)

    def test_standard_admin_publish_migrates_existing_project_media_cover_and_inline(self):
        post = self._create_draft()
        slug = post.slug
        response = self.client.post(
            reverse("admin:posts_project_change", args=[post.pk]),
            self._project_admin_payload(post, publish=True),
        )
        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        self.assertTrue(post.published)
        self.assertNotIn("/admin/draft-media/", post.content + post.project_method + post.project_experiments)
        self.assertIn(f"/media/posts/{slug}/overview.png", post.content)
        self.assertIn(f"/media/posts/{slug}/method.png", post.project_method)
        self.assertFalse(post.project_cover.name.startswith(DRAFT_PREFIX))
        self.assertTrue((self.media_root / post.project_cover.name).is_file())
        self.assertTrue((self.media_root / "posts" / slug / "overview.png").is_file())
        self.assertTrue((self.media_root / "posts" / slug / "method.png").is_file())
        for media in post.project_media.all():
            self.assertFalse(media.file.name.startswith(DRAFT_PREFIX))
            self.assertTrue((self.media_root / media.file.name).is_file())
            self.assertFalse((self.private_root / media.file.name).exists())
        page = self.client.get(post.get_absolute_url())
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, f"/media/posts/{slug}/overview.png")

    def test_protected_media_rejects_unknown_and_traversal_paths(self):
        for url in (
            "/admin/draft-media/other/path/file.png",
            "/admin/draft-media/posts/unknown-slug/missing.png",
            "/admin/draft-media/posts/%2e%2e/projects/x.png",
            "/admin/draft-media/posts/onlytwo",
        ):
            self.assertEqual(self.client.get(url).status_code, 404, url)
        generated = default_storage.save("drafts/posts/slug/a.png", ContentFile(png_bytes()))
        url = default_storage.url(generated)
        self.assertEqual(self.client.post(url, {}).status_code, 405)


class HtmlProjectDraftMediaTests(DraftMediaPrivacyBase):
    def _create_html_draft(self):
        html = (
            "<html><head><title>Private HTML</title></head><body>"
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
        response = self.client.post(reverse("admin_project_upload_preview"), html_payload(
            data, title="Private HTML", slug="private-html", action="draft",
        ))
        self.assertEqual(response.status_code, 302)
        return Post.objects.get(slug="private-html")

    def test_html_draft_media_private_preview_and_standard_admin_publish(self):
        post = self._create_html_draft()
        self.assertFalse(post.published)
        self.assertNotIn("/media/projects/", post.content)
        self.assertIn(f"{DRAFT_MEDIA_URL_PREFIX}projects/private-html/", post.content)
        media_rows = list(post.project_media.order_by("pk"))
        self.assertEqual(len(media_rows), 2)
        for media in media_rows:
            self.assertTrue(media.file.name.startswith(f"{DRAFT_PREFIX}projects/private-html/"))
            self.assert_private_media(media.file.name)
            self.assertIn(media.file.url, post.content)
        self.assertFalse((self.media_root / "projects" / "private-html").exists())

        _, viewer = self.make_staff("view_project")
        _, article_only = self.make_staff("change_post")
        for media in media_rows:
            self.assertEqual(self.get_media(viewer, media.file.url).status_code, 200)
            self.assertEqual(article_only.get(media.file.url).status_code, 403)
            self.assertNotEqual(Client().get(media.file.url).status_code, 200)

        # HTML project change form still uses the HTML sanitizing preview for drafts.
        page = self.client.get(reverse("admin:posts_project_change", args=[post.pk]))
        self.assertEqual(page.status_code, 200)
        self.assertContains(page, "const isHtmlMode = true;")
        self.assertContains(page, media_rows[1].file.url)
        preview = self.client.post(reverse("admin_post_preview_markdown"), {
            "content": post.content, "mode": "html",
        })
        self.assertEqual(preview.status_code, 200)
        self.assertIn(media_rows[0].file.url, preview.json()["html"])
        self.assertIn("<figure>", preview.json()["html"])

        # Publish via the standard admin change form.
        response = self.client.post(
            reverse("admin:posts_project_change", args=[post.pk]),
            self._project_admin_payload(post, publish=True),
        )
        self.assertEqual(response.status_code, 302)
        post.refresh_from_db()
        self.assertTrue(post.published)
        self.assertNotIn("/admin/draft-media/", post.content)
        for media in post.project_media.all():
            media.refresh_from_db()
            self.assertFalse(media.file.name.startswith(DRAFT_PREFIX))
            self.assertTrue((self.media_root / media.file.name).is_file())
            self.assertFalse((self.private_root / media.file.name).exists())
            self.assertIn("/media/" + media.file.name, post.content)
        page = self.client.get(post.get_absolute_url())
        self.assertEqual(page.status_code, 200)
        for media in post.project_media.all():
            self.assertContains(page, "/media/" + media.file.name)
        self.assertNotContains(page, "/admin/draft-media/")

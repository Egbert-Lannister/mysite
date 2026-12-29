"""Full editor submissions must not overwrite a newer autosave."""

from datetime import timedelta
from unittest.mock import patch

from django.test import Client
from django.urls import reverse

from .legacy_project_fixtures import create_legacy_project_draft
from .models import Post, UploadDraft
from .test_upload_draft_persistence import (
    UploadDraftPersistenceBase,
    article_payload,
    html_payload,
    png_bytes,
    project_payload,
)


class DraftFormConflictTests(UploadDraftPersistenceBase):
    def setUp(self):
        super().setUp()
        self.other = Client()
        self.other.force_login(self.user)

    def open_editor(self, client, url):
        page = client.get(url)
        self.assertEqual(page.status_code, 200)
        revision = page.wsgi_request.autosave_revision
        self.assertTrue(revision)
        self.assertContains(page, f'data-autosave-revision="{revision}"')
        self.assertContains(
            page, f'<input type="hidden" name="_draft_revision" value="{revision}">',
            count=1, html=True,
        )
        return page.context["data"], revision

    def assert_stale_submission_rejected(self, url, autosave, payload, **changes):
        data, revision = self.open_editor(self.client, url)
        _, newer = self.open_editor(self.other, url)
        token = data["editor_token"]
        saved = self.other.post(reverse(autosave), {
            "editor_token": token, "_autosave_revision": newer, **changes,
        })
        self.assertEqual(saved.status_code, 200)
        row = UploadDraft.objects.get(token=token)
        for field, value in changes.items():
            self.assertEqual(row.data[field], value)
        snapshot = row.data
        response = self.client.post(url, payload(data, _draft_revision=revision))
        self.assertEqual(response.status_code, 409)
        self.assertEqual(response["Content-Type"], "text/plain; charset=utf-8")
        self.assertContains(response, payload(data)["title"], status_code=409)
        self.assertNotContains(response, token, status_code=409)
        row.refresh_from_db()
        self.assertEqual(row.data, snapshot)
        self.assertEqual(row.updated_at.isoformat(), saved.json()["updated_at"])
        self.assertFalse(Post.objects.exists())

    def test_stale_article_cannot_publish(self):
        url = self.client.get(reverse("admin_upload_blank")).url
        self.assert_stale_submission_rejected(
            url, "admin_upload_autosave", article_payload, content="Newer article body",
        )

    def test_validation_error_renders_the_version_for_the_corrected_form(self):
        url = self.client.get(reverse("admin_upload_blank")).url
        data, revision = self.open_editor(self.client, url)
        invalid = self.client.post(url, article_payload(data, title="", _draft_revision=revision))
        self.assertEqual(invalid.status_code, 400)
        row = UploadDraft.objects.get(token=data["editor_token"])
        current = row.updated_at.isoformat()
        self.assertNotEqual(current, revision)
        self.assertContains(invalid, f'name="_draft_revision" value="{current}"', status_code=400)
        corrected = self.client.post(url, article_payload(row.data, title="Corrected", _draft_revision=current))
        self.assertEqual(corrected.status_code, 302)
        self.assertTrue(Post.objects.filter(title="Corrected", published=True).exists())

    def test_autosave_between_revision_check_and_publish_wins(self):
        url = self.client.get(reverse("admin_upload_blank")).url
        data, revision = self.open_editor(self.client, url)
        row = UploadDraft.objects.get(token=data["editor_token"])
        newer = row.updated_at + timedelta(seconds=1)

        def concurrent_save(previous):
            UploadDraft.objects.filter(pk=row.pk).update(
                updated_at=newer, data={**row.data, "content": "Concurrent edit"},
            )
            return previous + timedelta(microseconds=1)

        with patch("posts.admin_uploads._next_draft_revision", side_effect=concurrent_save):
            response = self.client.post(url, article_payload(data, _draft_revision=revision))
        self.assertEqual(response.status_code, 409)
        self.assertFalse(Post.objects.exists())
        row.refresh_from_db()
        self.assertEqual(row.updated_at, newer)
        self.assertEqual(row.data["content"], "Concurrent edit")

    def test_stale_html_project_cannot_publish(self):
        url = self.upload_html_zip(
            "<html><head><title>Report</title></head><body><p>Results</p></body></html>"
        ).url
        self.assert_stale_submission_rejected(
            url, "admin_project_upload_autosave", html_payload, description="Newer metadata",
        )

    def test_stale_media_action_preserves_cover_and_newer_body(self):
        url = create_legacy_project_draft(
            self,
            "---\ntitle: Report\ncategory: projects\n---\n# Overview\n\nInitial body",
            [("cover.png", png_bytes())],
        )
        data, revision = self.open_editor(self.client, url)
        media = data["project_media"][0]
        cover = self.client.post(url, project_payload(
            data, action=f"cover_media:{media['id']}", _draft_revision=revision,
        ))
        self.assertEqual(cover.status_code, 302)
        row = UploadDraft.objects.get(token=data["editor_token"])
        self.assertEqual(row.data["project_cover"]["path"], media["path"])
        self.assert_stale_submission_rejected(
            url, "admin_project_upload_autosave",
            lambda draft, **fields: project_payload(draft, action="clear_cover", **fields),
            content="Newer project body",
        )

    def test_second_open_does_not_invalidate_beacon_and_latest_form_can_publish(self):
        url = self.client.get(reverse("admin_upload_blank")).url
        data, revision = self.open_editor(self.client, url)
        self.open_editor(self.other, url)
        saved = self.client.post(reverse("admin_upload_autosave"), {
            "editor_token": data["editor_token"], "_autosave_revision": revision,
            "title": "Saved on exit",
        })
        self.assertEqual(saved.status_code, 200)
        row = UploadDraft.objects.get(token=data["editor_token"])
        self.assertEqual(row.title, "Saved on exit")
        published = self.client.post(url, article_payload(
            row.data, _draft_revision=saved.json()["updated_at"],
        ))
        self.assertEqual(published.status_code, 302)
        self.assertTrue(Post.objects.filter(title="Saved on exit", published=True).exists())
        self.assertFalse(UploadDraft.objects.filter(pk=row.pk).exists())

"""Editing project metadata must not require a new gallery item."""

from django.core.files.uploadedfile import SimpleUploadedFile
from django.urls import reverse
from django.utils import timezone

from .admin_uploads import PROJECT_SESSION_KEY
from .models import Project
from .test_draft_media_privacy import DraftMediaPrivacyBase, html_payload, png_bytes


class ProjectAdminMediaTests(DraftMediaPrivacyBase):
    github = "https://github.com/example/demo"

    def change_github(self, project):
        url = reverse("admin:posts_project_change", args=[project.pk])
        page = self.client.get(url)
        self.assertNotContains(page, "project_media-TOTAL_FORMS")
        self.assertNotContains(page, "媒体类型")
        payload = self._project_admin_payload(project, publish=project.published, github_url=self.github)
        response = self.client.post(url, {
            k: v for k, v in payload.items() if not k.startswith("project_media-")
        })
        self.assertEqual(response.status_code, 302)
        project.refresh_from_db()
        self.assertEqual(project.github_url, self.github)

    def test_html_and_markdown_projects_without_media(self):
        for mode, content in (("html", "<p>Example</p>"), ("markdown", "# Example")):
            with self.subTest(mode=mode):
                project = Project.objects.create(
                    title="Demo", slug=mode, date=timezone.now(), published=True,
                    project_content_mode=mode, content=content,
                )
                self.change_github(project)
                self.assertEqual(project.content, content)
                self.assertFalse(project.project_media.exists())

    def test_github_only_edit_preserves_imported_html_image(self):
        image = png_bytes()
        upload = self.upload_html_zip('<img src="assets/demo.png">', [("assets/demo.png", image)])
        self.assertEqual(upload.status_code, 302)
        save = self.client.post(upload.url, html_payload(
            self.client.session[PROJECT_SESSION_KEY], action="publish",
        ))
        self.assertEqual(save.status_code, 302)
        project = Project.objects.get(slug="html-draft")
        media = project.project_media.get()
        self.change_github(project)
        self.assertEqual(project.project_media.get().pk, media.pk)
        self.assertEqual(project.content, f'<img src="{media.file.url}">')
        with media.file.open("rb") as stream:
            self.assertEqual(stream.read(), image)

    def test_legacy_extra_row_stays_optional_but_real_upload_needs_a_title(self):
        project = Project.objects.create(
            title="Legacy", slug="legacy", content="Body", date=timezone.now(),
            project_content_mode="structured",
        )
        url = reverse("admin:posts_project_change", args=[project.pk])
        page = self.client.get(url)
        self.assertContains(page, 'name="project_media-TOTAL_FORMS" value="0"')
        # A tab opened before the fix submits the browser's default choices.
        payload = self._project_admin_payload(project, publish=False, github_url=self.github)
        payload.update({
            "project_media-TOTAL_FORMS": "1", "project_media-0-project": str(project.pk),
            "project_media-0-kind": "image", "project_media-0-section": "results",
            "project_media-0-order": "0", "project_media-0-title": "",
        })
        self.assertEqual(self.client.post(url, payload).status_code, 302)
        project.refresh_from_db()
        self.assertEqual(project.github_url, self.github)
        self.assertFalse(project.project_media.exists())

        payload["project_media-0-file"] = SimpleUploadedFile("demo.png", png_bytes(), "image/png")
        response = self.client.post(url, payload)
        self.assertEqual(response.status_code, 200)
        self.assertIn("title", response.context["inline_admin_formsets"][0].formset.errors[0])
        self.assertFalse(project.project_media.exists())

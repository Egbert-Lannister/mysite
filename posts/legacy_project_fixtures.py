"""Seed a structured project draft as it existed before the single-body editor."""

import io
import shutil
import uuid
import zipfile

from django.contrib.auth import get_user
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import RequestFactory

from .admin_uploads import PROJECT_SESSION_KEY, _draft_url, _media_item, _new_draft, _staged_media_metadata
from .services import parse_upload_file


def create_legacy_project_draft(test_case, markdown=None, assets=()):
    """Return the URL to resume an existing draft, bypassing the new upload UI."""
    if markdown is None:
        data = {
            "mode": "project_blank", "title": "", "slug": "", "description": "",
            "tags": "", "date": "", "content": "", "project_method": "",
            "project_experiments": "", "project_conclusion": "", "image_count": 0,
            "assets": [], "staging_dir": "", "md_filename": "", "has_frontmatter": False,
            "warnings": [], "project_status": "active", "project_tech_stack": "",
            "github_url": "", "demo_url": "", "paper_url": "", "project_featured": False,
            "meta_series": "", "meta_series_order": "", "md_rel_path": "",
        }
    else:
        if assets:
            stream = io.BytesIO()
            with zipfile.ZipFile(stream, "w") as archive:
                archive.writestr("project.md", markdown)
                for name, content in assets:
                    archive.writestr(name, content)
            upload = SimpleUploadedFile("project.zip", stream.getvalue(), "application/zip")
        else:
            upload = SimpleUploadedFile("project.md", markdown.encode("utf-8"), "text/markdown")
        data = parse_upload_file(upload, allow_videos=True)
        if data["staging_dir"]:
            test_case.addCleanup(shutil.rmtree, data["staging_dir"], ignore_errors=True)
        data["mode"] = "project_upload"

    data.update(category="projects", editor_token=uuid.uuid4().hex, project_cover=None, project_media=[])
    for order, asset in enumerate(data["assets"], 1):
        kind = asset["kind"]
        data["project_media"].append(_media_item(
            asset["path"], asset["filename"], kind, include=kind == "video", order=order,
            **_staged_media_metadata(data, asset["path"], kind),
        ))
    request = RequestFactory().get("/")
    request.session = test_case.client.session
    request.user = get_user(request)
    _new_draft(request, PROJECT_SESSION_KEY, data)
    request.session.save()
    return _draft_url("admin_project_upload_preview", data)

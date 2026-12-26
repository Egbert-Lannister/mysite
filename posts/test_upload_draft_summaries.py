from types import SimpleNamespace
from unittest.mock import call, patch

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone

from .admin_uploads import PROJECT_SESSION_KEY, _draft_summaries
from .models import UploadDraft


@override_settings(UPLOAD_MAX_SESSION_DRAFTS=2)
class UploadDraftSummaryTests(TestCase):
    def setUp(self):
        self.request = SimpleNamespace(
            user=get_user_model().objects.create_user(username="draft-owner"),
            session=self.client.session,
        )

    def draft(self, token, stored_title="", **data):
        UploadDraft.objects.create(
            owner=self.request.user, kind=UploadDraft.KIND_PROJECT,
            token=token, title=stored_title, data=data,
        )

    def test_session_and_current_tokens_take_priority_over_newer_drafts(self):
        self.draft("current", "Stored title", title=None, mode="html")
        self.draft("pinned", "Fallback", title="null")
        self.draft("newer")
        UploadDraft.objects.update(updated_at=timezone.now())
        self.request.session[PROJECT_SESSION_KEY] = {"editor_token": "current"}
        self.request.session[PROJECT_SESSION_KEY + "_drafts"] = {"pinned": {"editor_token": "pinned"}}

        summaries = _draft_summaries(self.request, PROJECT_SESSION_KEY)

        self.assertEqual(
            [(row["token"], row["title"], row["mode"], row["is_current"]) for row in summaries],
            [("pinned", "null", "", False), ("current", "Stored title", "html", True)],
        )
        self.assertFalse(UploadDraft.objects.filter(token="newer").exists())

    @patch("posts.admin_uploads._remove_staging_dir")
    def test_evicted_current_draft_releases_both_staging_dirs_and_selects_next(self, remove):
        self.draft("old", staging_dir="stored")
        self.draft("second")
        self.draft("last")
        key = PROJECT_SESSION_KEY
        session = self.request.session
        drafts = {token: {"editor_token": token} for token in ("old", "second", "last")}
        drafts["old"]["staging_dir"] = "session"
        session[key] = drafts["old"]
        session[key + "_drafts"] = drafts
        session[key + "_persisted"] = list(drafts)

        summaries = _draft_summaries(self.request, key)

        self.assertEqual([row["token"] for row in summaries], ["last", "second"])
        self.assertTrue(summaries[0]["is_current"])
        self.assertEqual(summaries[0]["title"], "空白项目")
        self.assertEqual(session[key]["editor_token"], "last")
        self.assertEqual(list(session[key + "_drafts"]), ["second", "last"])
        self.assertEqual(session[key + "_persisted"], ["second", "last"])
        remove.assert_has_calls([call("stored"), call("session")], any_order=True)

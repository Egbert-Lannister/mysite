"""Exercise publication, background work, and editorial permissions without network calls."""
import json
import sqlite3
from datetime import timedelta
from unittest.mock import patch

from django.contrib import messages
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.db import OperationalError, transaction
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone

from . import translation_jobs as jobs
from . import translation_provider as provider
from .admin_uploads import ARTICLE_SESSION_KEY, PROJECT_SESSION_KEY
from .models import Post, PostTranslation, ProjectMedia
from .test_draft_media_privacy import DraftMediaPrivacyBase, article_payload, html_payload, png_bytes
from .translations import TranslationDocument, save_manual, translation_status


def translate(texts, source, target, *, before_batch):
    before_batch()
    return ["EN " + text for text in texts]


@override_settings(DEEPSEEK_API_KEY="dummy", TRANSLATION_BACKGROUND_THREAD=False)
class TranslationJobTests(TestCase):
    def setUp(self):
        self.post = Post.objects.create(
            title="原文", category="projects", project_content_mode="markdown", date=timezone.now(),
            content="## 题目\n\n**你好** $x + y$ [链接](/a)\n\n~~~python\nprint('test')\n~~~",
            auto_translate=True,
        )
        mock = patch.object(provider, "translate_texts", side_effect=translate)
        self.translator = mock.start()
        self.addCleanup(mock.stop)

    def test_single_async_job_no_translation_on_read_or_metadata_edit(self):
        with self.captureOnCommitCallbacks(execute=True) as callbacks:
            jobs.on_publication(self.post)
            jobs.on_publication(self.post)
        self.assertEqual(len(callbacks), 1)
        row = self.post.translations.get()
        self.assertEqual(row.language, "en")
        self.assertEqual(row.status, "queued")
        self.assertContains(self.client.get(self.post.get_absolute_url()), "原文")
        self.translator.assert_not_called()
        call_command("process_translations")
        row.refresh_from_db()
        self.assertEqual(row.status, "ready")
        self.assertNotIn("print", str(row.originals))
        self.assertNotIn("x + y", str(row.originals))
        page = self.client.get(self.post.get_absolute_url())
        self.assertContains(page, '<h2 id="题目">EN 题目</h2>')
        self.assertContains(page, '<strong>EN 你好</strong> $x + y$ <a href="/a">EN 链接</a>')
        self.assertContains(self.client.get(self.post.get_absolute_url(), {"lang": "zh-hans"}), "题目")
        self.post.github_url = "https://github.com/example/project"
        self.post.save()
        jobs.on_publication(self.post)
        self.assertFalse(jobs.process_one())
        self.translator.assert_called_once()
        self.post.description = "修订摘要"
        self.post.save(update_fields=["description"])
        self.assertEqual(translation_status(self.post), "待更新")
        jobs.on_publication(self.post)
        self.assertTrue(jobs.process_one())
        self.assertEqual(self.post.translations.get().description, "EN 修订摘要")

    def test_cancel_automatic_when_withdrawn_or_disabled(self):
        for field in ("published", "auto_translate"):
            self.assertTrue(jobs.enqueue(self.post, automatic=True))
            setattr(self.post, field, False)
            self.post.save()
            jobs.on_publication(self.post)
            self.assertFalse(jobs.process_one())
            setattr(self.post, field, True)
            self.post.save()
        self.translator.assert_not_called()

    def test_change_in_legacy_captions_invalidates_pending_and_manual_review(self):
        self.post.project_content_mode = "structured"
        self.post.save()
        item = ProjectMedia.objects.create(project=self.post, file="projects/test/demo.mp4",
                                           title="旧图注", kind="video")
        doc = TranslationDocument(self.post)
        jobs.enqueue(self.post)
        item.title = "新图注"
        item.save()
        jobs.process_one()
        self.translator.assert_not_called()
        with self.assertRaises(ValueError):
            save_manual(self.post, doc.texts, doc.source_hash)
        self.assertEqual(self.post.translations.get().status, "stale")

    def test_withdrawal_prevents_bulk_translation_of_newly_private_text(self):
        self.assertTrue(jobs.enqueue(self.post))
        self.post.published = False
        self.post.save()
        jobs.process_one()
        self.translator.assert_not_called()
        self.assertFalse(jobs.enqueue(self.post))
        self.assertTrue(jobs.enqueue(self.post, allow_draft=True))
        jobs.process_one()
        self.translator.assert_called_once()

    def test_wrong_count_or_injected_markup_cannot_be_published(self):
        for values in (["one"], ["New"] * 3 + ["<script>bad()</script>"]):
            self.translator.side_effect = lambda *args, **kwargs: values
            self.assertTrue(jobs.enqueue(self.post))
            jobs.process_one()
            row = self.post.translations.get()
            self.assertEqual(row.status, "failed")
            self.assertEqual(row.segments, [])
            self.assertNotContains(self.client.get(self.post.get_absolute_url()), "bad()")
        self.translator.side_effect = translate
        self.assertTrue(jobs.enqueue(self.post))
        jobs.process_one()
        self.assertEqual(self.post.translations.get().status, "ready")

    def test_source_change_stops_paid_work_and_cannot_publish_old_result(self):
        def change(texts, source, target, *, before_batch):
            self.post.content = "新原文"
            self.post.save()
            before_batch()
            self.fail("should have cancelled")

        self.translator.side_effect = change
        jobs.enqueue(self.post)
        jobs.process_one()
        self.assertEqual(self.post.translations.get().status, "stale")
        self.assertContains(self.client.get(self.post.get_absolute_url()), "新原文")

    def test_human_review_wins_against_worker_and_subsequent_automatic_updates(self):
        def review(texts, source, target, *, before_batch):
            doc = TranslationDocument(self.post)
            save_manual(self.post, ["Reviewed"] * len(texts), doc.source_hash)
            return ["Generated"] * len(texts)

        self.translator.side_effect = review
        jobs.enqueue(self.post)
        jobs.process_one()
        self.assertEqual(self.post.translations.get().title, "Reviewed")
        self.post.title = "已更新"
        self.post.save()
        jobs.on_publication(self.post)
        self.assertFalse(jobs.enqueue(self.post))
        self.assertFalse(jobs.process_one())
        self.assertNotContains(self.client.get(self.post.get_absolute_url()), "Reviewed")
        self.assertEqual(self.post.translations.get().title, "Reviewed")

    @override_settings(DEEPSEEK_API_KEY="")
    def test_unconfigured_key_and_orphaned_lease_are_recoverable(self):
        self.assertFalse(jobs.enqueue(self.post))
        row = self.post.translations.get()
        self.assertEqual(row.status, "failed")
        self.assertIn("DEEPSEEK_API_KEY", row.error)
        self.post.translations.update(status="running", updated_at=timezone.now() - timedelta(hours=1))
        jobs.drain()
        self.assertIn("中断", self.post.translations.get().error)
        self.translator.assert_not_called()


@override_settings(DEEPSEEK_API_KEY="dummy", TRANSLATION_BACKGROUND_THREAD=False)
class TranslationAdminTests(DraftMediaPrivacyBase):
    def setUp(self):
        super().setUp()
        mock = patch.object(provider, "translate_texts", side_effect=translate)
        self.translator = mock.start()
        self.addCleanup(mock.stop)

    def test_upload_opt_in_is_autosaved_and_published_for_article_and_project(self):
        for is_project in (True, False):
            route = "admin_project_upload" if is_project else "admin_upload"
            url = self.client.get(reverse(route + "_blank")).url
            editor = self.client.get(url)
            self.assertContains(editor, 'name="auto_translate"')
            self.assertContains(editor, "保存草稿并用 DeepSeek 翻译")
            fields = {
                "editor_token": editor.context["data"]["editor_token"],
                "title": "示例", "slug": route.replace("_", "-"), "content": "测试内容",
                "source_language": "zh-hans", "auto_translate": "1",
                "project_status": "active", "category": "notes",
            }
            autosave = self.client.post(reverse(route + "_autosave"), {
                **fields, "_autosave_revision": editor.wsgi_request.autosave_revision,
            })
            self.assertTrue(autosave.json()["ok"])
            self.assertTrue(self.client.get(url).context["form"]["auto_translate"].value())
            saved = self.client.post(url, {
                **fields, "action": "publish", "_draft_revision": autosave.json()["updated_at"],
            })
            self.assertEqual(saved.status_code, 302)
            post = Post.objects.get(slug=fields["slug"])
            self.assertTrue(post.auto_translate)
            self.assertEqual(post.source_language, "zh-hans")
            self.assertEqual(post.translations.get().status, "queued")
            self.assertContains(self.client.get(saved.url), reverse("admin_post_translation", args=[post.pk]))
            jobs.process_one()
            self.assertContains(self.client.get(post.get_absolute_url()), "EN 测试内容")

    def test_draft_consent_and_frontmatter_never_trigger_translation(self):
        for action in ("draft", "publish"):
            url = self.client.get(reverse("admin_upload_blank")).url
            result = self.client.post(url, article_payload(
                self.client.session[ARTICLE_SESSION_KEY], slug=action, action=action,
                content="---\nauto_translate: true\n---\n\n正文",
                **({"auto_translate": "on"} if action == "draft" else {}),
            ))
            self.assertEqual(result.status_code, 302)
            self.assertEqual(Post.objects.get(slug=action).auto_translate, action == "draft")
        self.assertFalse(PostTranslation.objects.exists())
        self.translator.assert_not_called()

    def test_queue_setup_failure_does_not_rollback_new_article(self):
        url = self.client.get(reverse("admin_upload_blank")).url
        with patch.object(jobs, "TranslationDocument", side_effect=ValueError), self.assertLogs(jobs.logger):
            response = self.client.post(url, article_payload(
                self.client.session[ARTICLE_SESSION_KEY], action="publish", auto_translate="on",
            ))
        self.assertEqual(response.status_code, 302)
        self.assertTrue(Post.objects.get().published)
        self.assertFalse(PostTranslation.objects.exists())

    def test_html_zip_explicit_translate_draft_then_publish_with_same_image(self):
        upload = self.upload_html_zip(
            '<div class="project-html-grid"><p>测试</p><img src="assets/a.png" alt="示例"></div>',
            [("assets/a.png", png_bytes())],
        )
        saved = self.client.post(upload.url, html_payload(
            self.client.session[PROJECT_SESSION_KEY], action="translate", source_language="zh-hans",
        ))
        post = Post.objects.get(slug="html-draft")
        self.assertFalse(post.published)
        self.assertRedirects(saved, reverse("admin_post_translation", args=[post.pk]))
        self.assertContains(self.client.get(saved.url), "等待翻译")
        self.assertEqual(self.client.get(post.get_absolute_url()).status_code, 404)
        jobs.process_one()
        self.assertContains(self.client.get(saved.url), 'alt="EN 示例"')
        self.assertIn("/admin/draft-media/", post.content)
        change = reverse("admin:posts_project_change", args=[post.pk])
        self.assertEqual(self.client.post(change, self._project_admin_payload(
            post, publish=True, source_language="zh-hans",
        )).status_code, 302)
        post.refresh_from_db()
        self.assertNotIn("/admin/draft-media/", post.content)
        page = self.client.get(post.get_absolute_url())
        self.assertContains(page, '<div class="project-html-grid"><p>EN 测试</p>')
        self.assertContains(page, 'alt="EN 示例"')
        self.assertContains(page, post.project_media.get().file.url)
        self.translator.assert_called_once()

    def test_manual_editor_preview_validation_and_optimistic_conflict(self):
        article = Post.objects.create(
            title="标题", date=timezone.now(), category="notes", content="## 方法\n\n正文",
        )
        url = reverse("admin_post_translation", args=[article.pk])
        page = self.client.get(url)
        self.assertContains(page, "尚未翻译")
        form = {"source_hash": page.context["source_hash"], "revision": "", "texts": json.dumps(["Title", "Method", "Body"])}
        preview = self.client.post(url, {**form, "action": "preview"})
        self.assertContains(preview, '<h2 id="方法">Method</h2>')
        self.assertFalse(article.translations.exists())
        bad = self.client.post(url, {**form, "action": "save", "texts": json.dumps(["T", "H", "<img src=x>"])})
        self.assertEqual(bad.status_code, 400)
        self.assertFalse(article.translations.exists())
        save = self.client.post(url, {**form, "action": "save"})
        self.assertRedirects(save, url)
        self.assertEqual(article.translations.get().status, "manual")
        self.assertContains(self.client.get(article.get_absolute_url()), "Body")
        self.assertEqual(self.client.post(url, {**form, "action": "save"}).status_code, 409)
        self.translator.assert_not_called()

    def test_bulk_translation_menu_requires_change_permission_for_each_list(self):
        option = '<option value="translate_selected">用 DeepSeek 补译选中且已发布的内容</option>'
        for model, category in (("post", "notes"), ("project", "projects")):
            with self.subTest(model=model):
                Post.objects.create(title=model, content="正文", category=category, date=timezone.now())
                url = reverse(f"admin:posts_{model}_changelist")
                _, editor = self.make_staff(f"change_{model}")
                _, viewer = self.make_staff(f"view_{model}")
                page = editor.get(url)
                self.assertContains(page, 'name="_selected_action"')
                self.assertContains(page, option, html=True)
                self.assertNotContains(viewer.get(url), "translate_selected")
        self.assertFalse(PostTranslation.objects.exists())
        self.translator.assert_not_called()

    def test_long_queue_wait_preserves_position_and_stop_button(self):
        post = Post.objects.create(title="排队", content="正文", category="notes", date=timezone.now())
        jobs.enqueue(post)
        waiting_since = timezone.now() - timedelta(hours=1)
        post.translations.update(updated_at=waiting_since)
        self.assertFalse(jobs.enqueue(post))
        self.assertEqual(post.translations.get().updated_at, waiting_since)
        url = reverse("admin_post_translation", args=[post.pk])
        page = self.client.get(url)
        self.assertContains(page, "等待翻译")
        self.assertContains(page, "停止翻译")
        self.client.post(url, {"action": "cancel", "source_hash": page.context["source_hash"]})
        self.assertFalse(jobs.process_one())
        self.translator.assert_not_called()

    def test_admin_post_only_generation_csrf_and_separate_project_permission(self):
        project = Post.objects.create(title="示例", content="项目", category="projects", date=timezone.now())
        url = reverse("admin_post_translation", args=[project.pk])
        client = Client(enforce_csrf_checks=True)
        client.force_login(self.user)
        page = client.get(url)
        data = {"source_hash": page.context["source_hash"], "revision": "", "action": "generate"}
        self.assertEqual(client.post(url, data).status_code, 403)
        self.assertFalse(project.translations.exists())
        user = get_user_model().objects.create_user("article-only", is_staff=True)
        user.user_permissions.add(Permission.objects.get(codename="change_post"))
        self.client.force_login(user)
        self.assertEqual(self.client.get(url).status_code, 403)
        self.assertEqual(self.client.post(url, data).status_code, 403)
        self.assertFalse(project.translations.exists())
        data["csrfmiddlewaretoken"] = client.cookies["csrftoken"].value
        self.assertRedirects(client.post(url, data), url)
        row = project.translations.get()
        self.assertEqual(row.status, "queued")
        self.assertRedirects(client.post(url, {**data, "action": "cancel", "revision": row.updated_at.isoformat()}), url)
        self.assertFalse(jobs.process_one())
        self.translator.assert_not_called()


@override_settings(DEEPSEEK_API_KEY="dummy", TRANSLATION_BACKGROUND_THREAD=True)
class BulkTranslationTests(TransactionTestCase):
    def setUp(self):
        self.client.force_login(get_user_model().objects.create_superuser("editor"))

    @staticmethod
    def busy_error():
        cause = sqlite3.OperationalError("database is locked")
        cause.sqlite_errorname = "SQLITE_BUSY"
        error = OperationalError(str(cause))
        error.__cause__ = cause
        return error

    def test_admin_wakes_worker_once_after_the_whole_batch_commits(self):
        for model, category in (("post", "notes"), ("project", "projects")):
            with self.subTest(model=model):
                def create_post(title, *, published=True):
                    return Post.objects.create(
                        title=title, category=category, content="正文", date=timezone.now(), published=published,
                    )

                first, second = create_post("甲"), create_post("乙")
                draft = create_post("草稿", published=False)
                reviewed = create_post("人工校对")
                doc = TranslationDocument(reviewed)
                save_manual(reviewed, ["Reviewed"] * len(doc.texts), doc.source_hash)
                url = reverse(f"admin:posts_{model}_changelist")
                data = {
                    "action": "translate_selected",
                    "_selected_action": [first.pk, second.pk, draft.pk, reviewed.pk],
                }
                wakeups = []

                def record_wakeup():
                    queued = PostTranslation.objects.filter(post__category=category, status="queued")
                    wakeups.append((transaction.get_autocommit(), set(queued.values_list("post_id", flat=True))))

                with patch.object(jobs, "wake_worker", side_effect=record_wakeup):
                    for _ in range(2):  # Repeating the action must not wake the worker again.
                        response = self.client.post(url, data, secure=True)
                        self.assertRedirects(response, url, fetch_redirect_response=False)
                        self.assertEqual(wakeups, [(True, {first.pk, second.pk})])
                self.assertFalse(draft.translations.exists())
                self.assertEqual(reviewed.translations.get().status, "manual")

    @override_settings(TRANSLATION_BACKGROUND_THREAD=False)
    def test_transient_locks_retry_db_writes_without_repeating_translation(self):
        post = Post.objects.create(title="测试", content="正文", category="notes", date=timezone.now())
        with patch.object(jobs, "ensure_fingerprint", side_effect=[self.busy_error(), None]):
            self.assertEqual(jobs.enqueue_many([post]), (1, False))
        with (
            patch.object(provider, "translate_texts", side_effect=translate) as translator,
            patch.object(Post.objects, "select_for_update", side_effect=[
                self.busy_error(), Post.objects.select_for_update(),
            ]),
        ):
            jobs.process_one()
        self.assertEqual(post.translations.get().status, "ready")
        translator.assert_called_once()

    def test_persistent_lock_reports_partial_success_and_wakes_accepted_jobs(self):
        posts = [Post.objects.create(title=t, content="正文", category="notes", date=timezone.now())
                 for t in ("甲", "乙", "丙")]
        url = reverse("admin:posts_post_changelist")
        data = {"action": "translate_selected", "_selected_action": [p.pk for p in posts]}
        with (
            patch.object(jobs, "wake_worker") as wake,
            patch.object(jobs, "ensure_fingerprint", side_effect=[None] + [self.busy_error()] * 5),
            patch("posts.translation_jobs.time.sleep"),
            self.assertLogs(jobs.logger, level="WARNING"),
        ):
            response = self.client.post(url, data, secure=True)
        self.assertRedirects(response, url, fetch_redirect_response=False)
        notices = list(messages.get_messages(response.wsgi_request))
        self.assertTrue(any("数据库繁忙，已提交 1 项翻译" in str(msg) for msg in notices))
        self.assertEqual(PostTranslation.objects.filter(status="queued").count(), 1)
        wake.assert_called_once()

    @override_settings(DEEPSEEK_API_KEY="")
    def test_missing_key_reports_configuration_error_without_scheduling(self):
        post = Post.objects.create(title="测试", content="正文", category="notes", date=timezone.now())
        response = self.client.post(reverse("admin:posts_post_changelist"), {
            "action": "translate_selected", "_selected_action": [post.pk],
        }, secure=True)
        self.assertTrue(any("DEEPSEEK_API_KEY" in str(msg) for msg in messages.get_messages(response.wsgi_request)))
        self.assertFalse(PostTranslation.objects.exists())

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from unittest.mock import patch

from django.core.cache import caches
from django.test import TestCase, override_settings
from django.utils import timezone

from . import html_import
from .html_import import render_public_project_html, sanitize_project_html
from .models import Post


@override_settings(
    PROJECT_HTML_CACHE_BYTES=1024 * 1024,
    CACHES={"default": {
        "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
        "LOCATION": "public-html-tests",
    }},
)
class PublicHtmlTests(TestCase):
    source = '<p>Overview</p><script>unsafe()</script><img src="/media/one.png" onerror="unsafe()">'

    def setUp(self):
        self.cache = caches["default"]
        self.addCleanup(self.cache.clear)

    def test_reuse_keeps_publication_request_and_current_bytes_authoritative(self):
        project = Post.objects.create(
            title="First title", slug="report", category="projects", date=timezone.now(),
            project_content_mode="html", content=self.source,
        )
        url = project.get_absolute_url()
        with patch.object(html_import, "sanitize_project_html", wraps=sanitize_project_html) as clean:
            first = self.client.get(url)
            self.assertContains(first, "/media/one.png")
            self.assertNotContains(first, "unsafe()")
            rows = Post.objects.filter(pk=project.pk)
            rows.update(title="Revised title")
            second = self.client.get(url, {"lang": "zh-hans"})
            self.assertContains(second, "Revised title")
            self.assertNotContains(second, "unsafe()")
            clean.assert_called_once_with(self.source)

            rows.update(published=False)
            self.assertEqual(self.client.get(url).status_code, 404)
            # QuerySet.update() bypasses save(), leaving content_hash unchanged.
            rows.update(published=True, content=self.source.replace("one.png", "two.png"))
            current = self.client.get(url)
            self.assertContains(current, "/media/two.png")
            self.assertNotContains(current, "/media/one.png")
            self.assertNotContains(current, "unsafe()")
            self.assertEqual(clean.call_count, 2)
            rows.update(project_content_mode="structured", content="**New method**")
            self.assertContains(self.client.get(url), "<strong>New method</strong>")
            self.assertEqual(clean.call_count, 2)

    def test_slot_collisions_and_policy_versions_cannot_reuse_another_result(self):
        with (
            patch.object(html_import, "_HTML_SLOT_LOCKS", (Lock(),)),
            patch.object(html_import, "sanitize_project_html", wraps=sanitize_project_html) as clean,
        ):
            self.assertEqual(render_public_project_html("<p>A</p>"), "<p>A</p>")
            self.assertEqual(render_public_project_html("<p>B</p>"), "<p>B</p>")
            self.assertEqual(render_public_project_html("<p>A</p>"), "<p>A</p>")
            with patch.object(html_import, "_HTML_POLICY_VERSION", "next"):
                render_public_project_html("<p>A</p>")
            self.assertEqual(clean.call_count, 4)

    def test_oversized_input_or_expanded_output_skips_cache_storage(self):
        with (
            self.settings(PROJECT_HTML_CACHE_BYTES=48),
            patch.object(self.cache, "set") as store,
        ):
            self.assertEqual(render_public_project_html("中文项目页"), "中文项目页")
            self.assertIn('preload="metadata"', render_public_project_html("<video>"))
            store.assert_not_called()

    @override_settings(PROJECT_HTML_CACHE_BYTES=0)
    def test_zero_budget_skips_cache_and_still_cleans_html(self):
        with patch.object(self.cache, "get") as fetch, patch.object(self.cache, "set") as store:
            self.assertNotIn("unsafe()", render_public_project_html(self.source))
            fetch.assert_not_called()
            store.assert_not_called()

    def test_cache_failures_fall_back_to_sanitization_and_never_mask_its_errors(self):
        for operation in ("get", "set"):
            with self.subTest(operation=operation), patch.object(self.cache, operation, side_effect=OSError):
                cleaned = render_public_project_html(self.source)
                self.assertIn("<p>Overview</p>", cleaned)
                self.assertNotIn("unsafe()", cleaned)
        with patch.object(html_import, "sanitize_project_html", side_effect=ValueError):
            with self.assertRaises(ValueError):
                render_public_project_html(self.source)

    def test_concurrent_first_read_shares_only_clean_output(self):
        start = Barrier(2, timeout=10)

        def read(_):
            start.wait()
            return render_public_project_html(self.source)

        with (
            patch.object(html_import, "sanitize_project_html", wraps=sanitize_project_html) as clean,
            ThreadPoolExecutor(max_workers=2) as workers,
        ):
            for result in workers.map(read, range(2)):
                self.assertIn("<p>Overview</p>", result)
                self.assertNotIn("unsafe()", result)
            clean.assert_called_once_with(self.source)

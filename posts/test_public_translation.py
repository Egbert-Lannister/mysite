"""Read saved translations through the same URLs, cards and source layouts."""

from django.conf import settings
from django.db import connection
from django.test import TestCase
from django.test.utils import CaptureQueriesContext
from django.urls import reverse
from django.utils import timezone

from .models import Post, ProjectMedia, Series
from .translations import TranslationDocument, save_manual


class PublicTranslationTests(TestCase):
    def post(self, slug, **kwargs):
        fields = dict(
            date=timezone.now(), title="测试标题", description="测试摘要", content="正文",
            category="notes", source_language="zh-hans",
        )
        return Post.objects.create(slug=slug, **{**fields, **kwargs})

    def translate(self, post, replacements=None):
        doc = TranslationDocument(post)
        words = {"测试标题": "Translated title", "测试摘要": "Test summary", "正文": "Body"}
        words.update(replacements or {})
        return save_manual(post, [words.get(text, text) for text in doc.texts], doc.source_hash)

    def assert_single_switch(self, page):
        self.assertContains(page, 'class="language-toggle"', count=1)
        self.assertNotContains(page, 'class="body-language"')
        self.assertNotContains(page, 'href="?lang=')

    def test_language_link_aligns_header_and_article_without_changing_cookie(self):
        article = self.post(
            "example", content="## 实验\n\n**结果** $x^2$ `print(1)`\n\n[数据](/files/data.txt)",
        )
        self.translate(article, {"实验": "Experiment", "结果": "Results", "数据": "Data"})
        url = article.get_absolute_url()
        page = self.client.get(url)
        self.assertContains(page, '<h1 lang="en">Translated title</h1>')
        self.assertContains(page, '<meta name="description" content="Test summary">')
        self.assertContains(page, '<h2 id="实验">Experiment</h2>')
        self.assertContains(page, '<strong>Results</strong>')
        self.assertContains(page, '<code>print(1)</code>')
        self.assertContains(page, '<a href="/files/data.txt">Data</a>')
        self.assertTrue(page.context["needs_katex"])
        self.assertEqual(page.context["toc_items"][0]["title"], "Experiment")
        self.assert_single_switch(page)

        original = self.client.get(url, {"lang": "zh-hans", "ref": "library"})
        self.assertContains(original, '<html lang="zh-hans">')
        self.assertEqual(original.headers["Content-Language"], "zh-hans")
        self.assertContains(original, 'value="en" aria-label="Switch to English"')
        self.assertContains(original, '<h2 id="实验">实验</h2>')
        self.assertContains(original, 'name="next" value="' + url + '?ref=library"')
        self.assert_single_switch(original)
        self.assertNotIn(settings.LANGUAGE_COOKIE_NAME, original.cookies)
        self.assertContains(self.client.get(url, {"lang": "unknown"}), "Translated title")
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "zh-hans"
        self.assertContains(self.client.get(url), '<h1 lang="zh-hans">测试标题</h1>')
        self.assertContains(self.client.get(url, {"lang": "en"}), "Translated title")

    def test_markdown_and_html_projects_share_controls_and_keep_links_and_media(self):
        for mode, body in (
            ("markdown", "## 正文\n\n![图片](/media/one.png)"),
            ("html", '<div class="project-html-grid"><h2>正文</h2>'
                     '<img src="/media/one.png" alt="图片"></div>'),
        ):
            with self.subTest(mode=mode):
                project = self.post(
                    mode, category="projects", project_content_mode=mode, content=body,
                    github_url="https://github.com/example/demo",
                )
                self.translate(project, {"图片": "Diagram"})
                url = project.get_absolute_url()
                page = self.client.get(url)
                self.assertContains(page, "Translated title")
                self.assert_single_switch(page)
                self.assertContains(page, 'href="https://github.com/example/demo"')
                self.assertIn('src="/media/one.png"', page.context["html"])
                self.assertIn('alt="Diagram"', page.context["html"])
                self.assertIn(">Body</h2>", page.context["html"])
                if mode == "html":
                    self.assertIn('class="project-html-grid"', page.context["html"])
                original = self.client.get(url, {"lang": "zh-hans"})
                self.assertIn('alt="图片"', original.context["html"])
                self.assertRedirects(
                    self.client.get(reverse("posts:post_detail", args=[mode]), {"lang": "en"}),
                    url + "?lang=en",
                )

    def test_header_switch_changes_content_and_navigation_for_every_format(self):
        for mode in ("article", "markdown", "html", "structured"):
            with self.subTest(mode=mode):
                fields = {} if mode == "article" else {"category": "projects", "project_content_mode": mode}
                post = self.post(mode, **fields)
                self.translate(post)
                url = post.get_absolute_url()
                shared = self.client.get(url, {"lang": "en", "ref": "home"})
                self.assertContains(shared, 'value="zh-hans" aria-label="切换为中文"')
                self.assertContains(shared, "Translated title")
                page = self.client.post(reverse("set_language"), {
                    "language": "zh-hans", "next": shared.context["language_switch_next"],
                }, follow=True)
                self.assertRedirects(page, url + "?ref=home")
                self.assert_single_switch(page)
                self.assertContains(page, '<html lang="zh-hans">')
                self.assertContains(page, '<h1 lang="zh-hans">测试标题</h1>')
                self.assertNotContains(page, "Translated title")
                page = self.client.post(reverse("set_language"), {"language": "en", "next": url}, follow=True)
                self.assert_single_switch(page)
                self.assertContains(page, '<html lang="en">')
                self.assertContains(page, '<h1 lang="en">Translated title</h1>')

    def test_structured_project_translates_captions_without_regrouping_the_layout(self):
        project = self.post("study", category="projects", project_method="第一步")
        for index, group in enumerate(("一组", "二组")):
            ProjectMedia.objects.create(
                project=project, kind="video", file=f"projects/study/{index}.mp4",
                title="演示", description="步骤", group_name=group,
            )
        self.translate(project, {
            "第一步": "First step", "演示": "Demo clip", "步骤": "Steps",
            "一组": "Group", "二组": "Group",
        })
        page = self.client.get(project.get_absolute_url())
        self.assertContains(page, "<p>First step</p>")
        self.assertContains(page, "<strong>Demo clip</strong>", count=2)
        self.assertContains(page, "<h3>Group</h3>", count=2)
        self.assertContains(page, "project-media-row-1", count=2)

    def test_home_categories_tags_series_and_search_localize_without_duplicate_posts(self):
        series = Series.objects.create(title="Design", slug="design")
        first = self.post("first", series=series, series_order=1)
        first.tags.add("topic")
        self.translate(first, {"测试标题": "First entry"})
        lead = self.post("lead", series=series, series_order=2)
        self.translate(lead, {"测试标题": "Second entry"})
        project = self.post("project", category="projects", project_content_mode="markdown")
        self.translate(project, {"测试标题": "Demo project"})
        home = self.client.get(reverse("posts:index"))
        self.assertEqual(home.context["lead_post"].title, "Second entry")
        self.assertEqual(home.context["projects"][0].title, "Demo project")
        self.assertEqual({p.title for p in home.context["posts"]}, {"First entry", "Demo project"})
        self.assertNotContains(home, "测试摘要")
        for url in (
            reverse("posts:notes_list"), reverse("posts:tag_list", args=["topic"]),
            series.get_absolute_url(), lead.get_absolute_url(),
        ):
            self.assertContains(self.client.get(url), "First entry")
        self.assertContains(self.client.get(reverse("posts:projects_list")), "Demo project")
        self.assertContains(self.client.get(first.get_absolute_url()), "Second entry")
        for term, size in (("Test summary", 3), ("First entry", 1), ("测试标题", 3)):
            results = self.client.get(reverse("posts:search"), {"q": term}).context["posts"]
            self.assertEqual(results.paginator.count, size)
            self.assertEqual(len(set(results)), size)
            self.assertIn("content", results[0].get_deferred_fields())
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "zh-hans"
        self.assertNotContains(self.client.get(reverse("posts:index")), "Demo project")

    def test_missing_failed_stale_and_private_translations_do_not_surface(self):
        article = self.post("original")
        url = article.get_absolute_url()
        self.assertContains(self.client.get(url), "Showing the Chinese original")
        row = self.translate(article)
        for state in ("queued", "running", "failed", "stale"):
            row.status = state
            row.save()
            self.assertContains(self.client.get(url), "Showing the Chinese original")
            self.assertNotContains(self.client.get(reverse("posts:index")), "Translated title")
        self.translate(article)
        article.title = "更新后的标题"
        article.save(update_fields=["title"])
        self.assertContains(self.client.get(url), "更新后的标题")
        draft = self.post("private", published=False)
        self.translate(draft)
        self.assertEqual(self.client.get(draft.get_absolute_url()).status_code, 404)
        search = self.client.get(reverse("posts:search"), {"q": "Translated title"})
        self.assertEqual(search.context["posts"].paginator.count, 0)

    def test_listing_fetches_only_one_batch_of_translation_metadata(self):
        for n in range(10):
            self.translate(self.post(f"entry-{n}"))
        with CaptureQueriesContext(connection) as queries:
            listing = self.client.get(reverse("posts:notes_list"))
        self.assertContains(listing, "Translated title", count=10)
        translations = [row["sql"] for row in queries if "posts_posttranslation" in row["sql"]]
        self.assertEqual(len(translations), 1)
        self.assertNotIn("segments", translations[0])
        self.assertNotIn("originals", translations[0])

    def test_english_original_can_be_read_in_chinese(self):
        article = self.post("english", title="An essay", description="", content="Hello", source_language="en")
        self.translate(article, {"An essay": "文章", "Hello": "你好"})
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "zh-hans"
        page = self.client.get(article.get_absolute_url())
        self.assertContains(page, '<h1 lang="zh-hans">文章</h1>')
        self.assertContains(page, "<p>你好</p>")
        self.assert_single_switch(page)

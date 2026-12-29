from datetime import timedelta

from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .models import Post


class HomeRecentTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.url = reverse("posts:index")

    def entry(self, slug, hours_ago, *, category="projects", **kwargs):
        return Post.objects.create(
            title=slug, slug=slug, content="Body", category=category,
            date=self.now - timedelta(hours=hours_ago), **kwargs,
        )

    def test_recent_projects_and_articles_share_date_order_regardless_of_featured_rank(self):
        featured = [
            self.entry(f"featured-{n}", 20 + n, project_featured=True) for n in range(3)
        ]
        article = self.entry("older-article", 4, category="engineering")
        project = self.entry("older-project", 3)
        lead = self.entry("lead-article", 2, category="notes")
        newest = self.entry("new-project", 1, project_content_mode="html", project_tech_stack="Django")
        newest.tags.add("showcase")
        draft = self.entry("private-draft", 0, published=False)

        page = self.client.get(self.url)
        self.assertEqual(page.context["lead_post"], lead)
        self.assertEqual(page.context["projects"], featured)
        self.assertEqual(page.context["posts"], [newest, project, article, *featured])
        self.assertContains(page, "Recently published")
        self.assertContains(page, f'href="{reverse("posts:project_detail", args=[newest.slug])}"')
        self.assertContains(page, "Django")
        self.assertContains(page, "#showcase")
        self.assertNotContains(page, draft.title)
        self.assertIn("content", page.context["posts"][0].get_deferred_fields())

    def test_project_only_homepage_reflects_publication_and_withdrawal(self):
        self.client.cookies[settings.LANGUAGE_COOKIE_NAME] = "zh-hans"
        project = self.entry("project-only", 0, published=False)
        self.assertNotContains(self.client.get(self.url), project.title)
        project.published = True
        project.save(update_fields=["published"])
        page = self.client.get(self.url)
        self.assertIsNone(page.context["lead_post"])
        self.assertEqual(page.context["posts"], [project])
        self.assertContains(page, "最新发布")
        self.assertContains(page, "查看项目")
        self.assertNotContains(page, "暂无文章")
        project.published = False
        project.save(update_fields=["published"])
        self.assertNotContains(self.client.get(self.url), project.title)

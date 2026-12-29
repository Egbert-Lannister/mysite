from datetime import timedelta
from unittest import skipUnless

from django.db import connection
from django.test import TestCase
from django.urls import reverse
from django.utils import timezone

from .feeds import LatestPostsFeed
from .models import Post, Series


@skipUnless(connection.vendor == "sqlite", "SQLite listing and substring search")
class PublicQueryTests(TestCase):
    def setUp(self):
        self.date = timezone.now()

    def post(self, slug, **fields):
        defaults = {"category": "notes", "date": self.date, "title": slug, "content": "Text"}
        return Post.objects.create(slug=slug, **{**defaults, **fields})

    def test_first_page_cutoffs_include_the_lowest_ids_at_the_last_timestamp(self):
        self.post("hidden", published=False)
        project = self.post("project", category="projects")
        tied = [self.post(f"same-{i}") for i in range(35)]
        latest = self.post("latest", date=self.date + timedelta(days=1))
        self.post("older", date=self.date - timedelta(days=1))
        self.post("new-draft", published=False, date=self.date + timedelta(days=2))

        home = self.client.get(reverse("posts:index"))
        self.assertEqual(home.context["lead_post"], latest)
        self.assertEqual(home.context["posts"], [project, *tied[:5]])
        self.assertEqual(list(LatestPostsFeed().items()), [latest, project, *tied[:28]])
        url = reverse("posts:notes_list")
        first = self.client.get(url, {"page": "invalid"}).context["posts"]
        self.assertEqual(first.paginator.count, 37)
        self.assertEqual(list(first), [latest, *tied[:9]])
        self.assertEqual(list(self.client.get(url, {"page": 2}).context["posts"]), tied[9:19])
        last = self.client.get(url, {"page": 999}).context["posts"]
        self.assertEqual(last.number, 4)
        self.assertEqual(list(last)[:6], tied[29:])

        # A date edit can move an existing row across both limits.
        Post.objects.filter(pk=tied[-1].pk).update(date=self.date + timedelta(days=3))
        self.assertEqual(self.client.get(reverse("posts:index")).context["lead_post"], tied[-1])
        self.assertEqual(LatestPostsFeed().items()[0], tied[-1])

    def test_fewer_than_limit_and_no_articles(self):
        self.post("draft", published=False)
        self.assertEqual(list(LatestPostsFeed().items()), [])
        project = self.post("only-project", category="projects")
        self.assertIsNone(self.client.get(reverse("posts:index")).context["lead_post"])
        self.assertEqual(list(LatestPostsFeed().items()), [project])
        article = self.post("only-article")
        self.assertEqual(self.client.get(reverse("posts:index")).context["lead_post"], article)

    def test_search_keeps_literal_substrings_all_fields_and_exact_pages(self):
        url = reverse("posts:search")
        term = "中文_50%\\Note"
        series = Series.objects.create(title="Reading path", slug="reading")
        matches = []
        for field in (
            "title", "description", "content", "project_tech_stack", "project_method",
            "project_experiments", "project_conclusion",
        ):
            matches.append(self.post(field, **{field: f"prefix {term} suffix"}))
        matches[0].series = series
        matches[0].save()
        matches[0].tags.add("tagged")
        matches.extend(self.post(f"more-{i}", content=term) for i in range(15))
        self.post("draft", title=term, published=False)
        self.post("wildcards", title="中文X50anything\\Note")
        first = self.client.get(url, {"q": f" {term.lower()} "})
        self.assertContains(first, "#tagged")
        self.assertContains(first, series.title)
        posts = first.context["posts"]
        self.assertEqual(posts.paginator.count, 22)
        self.assertEqual(list(posts), matches[:10])
        self.assertIn("content", posts[0].get_deferred_fields())
        self.assertIn("project_method", posts[0].get_deferred_fields())
        second = self.client.get(url, {"q": term, "page": 2}).context["posts"]
        self.assertEqual(list(second), matches[10:20])
        last = self.client.get(url, {"q": term, "page": 99}).context["posts"]
        self.assertEqual(list(last), matches[20:])
        for query in ("missing", "   "):
            self.assertEqual(self.client.get(url, {"q": query}).context["posts"].paginator.count, 0)

    def test_project_cards_keep_featured_order_across_pages(self):
        regular = [self.post(f"project-{n}", category="projects") for n in range(12)]
        featured = self.post("featured", category="projects", project_featured=True)
        self.post("private", category="projects", project_featured=True, published=False)
        home = self.client.get(reverse("posts:index"))
        self.assertEqual(home.context["projects"], [featured, *regular[:2]])
        url = reverse("posts:projects_list")
        self.assertEqual(list(self.client.get(url).context["posts"]), [featured, *regular[:9]])
        self.assertEqual(list(self.client.get(url, {"page": 2}).context["posts"]), regular[9:])

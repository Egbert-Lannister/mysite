"""Public links should round-trip to the intended content."""
import re
from datetime import timedelta
from html import unescape
from urllib.parse import parse_qs, urlsplit

from django.test import TestCase
from django.urls import resolve, reverse
from django.utils import timezone

from .models import Post


class PublicRouteTests(TestCase):
    def post(self, title, **fields):
        values = {"title": title, "date": timezone.now(), "category": "notes", "content": "Article text"}
        return Post.objects.create(**{**values, **fields})

    def test_slashes_in_tag_names_work_on_detail_cards_and_tag_pages(self):
        article = self.post("Deployment")
        article.tags.add("CI/CD", "TCP/IP", "network")
        self.post("Newer", date=article.date + timedelta(days=1))  # Keep the tagged post in the home cards.
        for tag in ("CI/CD", "TCP/IP", "network"):
            with self.subTest(tag=tag):
                url = reverse("posts:tag_list", args=[tag])
                self.assertEqual(url, f"/techblog/tags/{tag}/")
                self.assertContains(self.client.get(article.get_absolute_url()), f'href="{url}"')
                self.assertContains(self.client.get(reverse("posts:index")), f'href="{url}"')
                self.assertEqual(list(self.client.get(url).context["posts"]), [article])

    def test_reserved_article_slugs_leave_fixed_routes_intact(self):
        for slug in ("language", "search", "series", "engineering", "research", "notes", "projects", "tech", "paper"):
            with self.subTest(slug=slug):
                article = self.post(slug.title())
                url = f"/techblog/articles/{slug}/"
                self.assertEqual(article.get_absolute_url(), url)
                self.assertEqual(reverse("posts:post_detail", kwargs={"slug": slug}), url)
                self.assertNotEqual(resolve(f"/techblog/{slug}/").view_name, "posts:post_detail")
                self.assertEqual(self.client.get(url).context["post"], article)

    def test_cards_sitemap_and_feed_publish_the_same_detail_links(self):
        article = self.post("Language")
        regular = self.post("Language Guide")
        project = self.post("Search", category="projects")
        self.assertEqual(regular.get_absolute_url(), "/techblog/language-guide/")
        self.assertEqual(project.get_absolute_url(), "/techblog/projects/search/")
        home = self.client.get(reverse("posts:index"))
        sitemap = self.client.get(reverse("sitemap"))
        feed = self.client.get(reverse("rss"))
        for post in (article, regular, project):
            url = post.get_absolute_url()
            self.assertContains(home, f'href="{url}"')
            self.assertContains(sitemap, f"{url}</loc>")
            self.assertContains(feed, f"{url}</link>")

    def test_search_pagination_preserves_language_query_and_repeated_parameters(self):
        for number in range(11):
            self.post(f"Network protocol {number}")
        url = reverse("posts:search")
        params = {"q": "Network protocol", "lang": "zh-hans", "ref": ["a&b", "c"]}
        response = self.client.get(url, params)
        for direction, page in (("next", 2), ("prev", 1)):
            link = re.search(r'<a href="([^"]+)"[^>]* rel="' + direction + '"', response.content.decode())
            self.assertIsNotNone(link)
            href = unescape(link[1])
            query = parse_qs(urlsplit(href).query)
            self.assertEqual(query["ref"], params["ref"])
            self.assertEqual(query["page"], [str(page)])
            response = self.client.get(url + href)
            self.assertEqual(response.headers["Content-Language"], "zh-hans")
            self.assertEqual(response.context["query"], params["q"])
            self.assertEqual(response.context["posts"].number, page)

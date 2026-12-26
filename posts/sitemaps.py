from __future__ import annotations

from django.contrib.sitemaps import Sitemap
from django.urls import reverse

from .models import Post, Series


class StaticSectionSitemap(Sitemap):
    changefreq = "weekly"
    priority = 0.8

    def items(self):
        return [
            "posts:index",
            "posts:engineering_list",
            "posts:research_list",
            "posts:notes_list",
            "posts:projects_list",
            "posts:series_list",
        ]

    def location(self, item: str) -> str:
        return reverse(item)


class ArticleSitemap(Sitemap):
    changefreq = "weekly"
    priority = 0.9

    def items(self):
        return (
            Post.objects.filter(published=True)
            .exclude(category="projects")
            .only("category", "slug", "updated_at")
            .order_by("-date")
        )

    def lastmod(self, obj: Post):
        return obj.updated_at


class ProjectSitemap(Sitemap):
    changefreq = "monthly"
    priority = 0.85

    def items(self):
        return (
            Post.objects.filter(published=True, category="projects")
            .only("category", "slug", "updated_at")
            .order_by("-date")
        )

    def lastmod(self, obj: Post):
        return obj.updated_at


class SeriesSitemap(Sitemap):
    changefreq = "weekly"
    priority = 0.75

    def items(self):
        return Series.objects.only("slug", "updated_at").order_by("order", "-created_at")

    def lastmod(self, obj: Series):
        return obj.updated_at


SITEMAPS = {
    "sections": StaticSectionSitemap,
    "articles": ArticleSitemap,
    "projects": ProjectSitemap,
    "series": SeriesSitemap,
}

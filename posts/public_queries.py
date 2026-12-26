"""Bound the work done before loading public cards and feed items."""

from django.core.paginator import Paginator
from django.db import connections
from django.db.models import Q, Subquery

from .models import Post

PROJECT_ORDER = ("-project_featured", "-date")


def latest_published(posts, limit):
    """First page of a date-ordered listing, with the scope in both ID queries."""
    if connections[posts.db].vendor != "sqlite":
        return posts.filter(published=True).order_by("-date")[:limit]

    # A single-value IN gives SQLite an equality constraint on the existing
    # (published, date) or (category, published, date) index. Reading it
    # backwards also reverses rowid, which is wrong for a tie at the cutoff.
    published = posts.filter(published__in=[True])
    newest = published.order_by("-date")
    cutoff = Subquery(newest.values("date")[limit - 1:limit])
    tied = published.filter(date=cutoff).order_by("pk")
    # Every newer group is complete. Supplement only the last group with
    # its lowest IDs, then sort at most 2 * limit rows in the same statement.
    # With fewer than limit matches the cutoff is NULL and newest suffices.
    candidates = Q(pk__in=newest.values("pk")[:limit]) | Q(pk__in=tied.values("pk")[:limit])
    return Post.objects.using(posts.db).filter(candidates).order_by("-date", "pk")[:limit]


def _rows_by_id(rows, ordering):
    """Keep SQLite's sort and offset on keys only, before the series join."""
    return (
        Post.objects.using(rows.db)
        .filter(pk__in=rows.values("pk"))
        .order_by(*ordering)
    )


def selected_projects(limit):
    projects = Post.objects.filter(category="projects", published=True)
    if connections[projects.db].vendor != "sqlite":
        return projects.order_by(*PROJECT_ORDER)[:limit]
    ordering = (*PROJECT_ORDER, "pk")
    return _rows_by_id(projects.order_by(*ordering)[:limit], ordering)


def published_page(scope, number, *, ordering=("-date",), indexed_category=False):
    """Preserve Django's exact count and page normalization on the original filters."""
    sqlite = connections[scope.db].vendor == "sqlite"
    if sqlite:
        ordering = (*ordering, "pk")
    rows = scope.filter(published=True).order_by(*ordering)
    paginator = Paginator(rows, 10)
    page = paginator.get_page(number)
    if sqlite and paginator.num_pages > 1:
        if indexed_category and page.number == 1:
            page.object_list = latest_published(scope, paginator.per_page)
        else:
            # Avoid repeating a substring search or growing a candidate list
            # with the page offset. Only the requested IDs reach the outer query.
            page.object_list = _rows_by_id(page.object_list, ordering)
    return page

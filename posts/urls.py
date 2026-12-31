from django.urls import path, re_path
from django.views.generic import RedirectView
from . import views

app_name = "posts"

urlpatterns = [
    path("", views.index, name="index"),
    # Category list pages
    path("engineering/", views.category_list, {"category": "engineering"}, name="engineering_list"),
    path("research/", views.category_list, {"category": "research"}, name="research_list"),
    path("notes/", views.category_list, {"category": "notes"}, name="notes_list"),
    path("projects/", views.category_list, {"category": "projects"}, name="projects_list"),
    path("projects/<slug:slug>/", views.project_detail, name="project_detail"),
    # 301 redirects for legacy URLs (SEO-safe)
    path("tech/", RedirectView.as_view(url="/techblog/engineering/", permanent=True), name="tech_list"),
    path("paper/", RedirectView.as_view(url="/techblog/research/", permanent=True), name="paper_list"),
    # Tags & Search
    path("tags/<path:tag>/", views.tag_list, name="tag_list"),
    path("search/", views.search, name="search"),
    # Series URLs
    path("series/", views.series_list, name="series_list"),
    path("series/<slug:slug>/", views.series_detail, name="series_detail"),
    # Keep single-segment articles after all fixed routes.
    path("<slug:slug>/", views.post_detail, name="post_detail"),
    # reverse() tries the last matching name first. Use the longer URL only
    # for slugs owned by a fixed route above or by the site's language switch.
    re_path(
        r"^articles/(?P<slug>engineering|research|notes|projects|tech|paper|search|series|language)/\Z",
        views.post_detail,
        name="post_detail",
    ),
]

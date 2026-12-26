from django.contrib.syndication.views import Feed

from .models import Post
from .public_queries import latest_published


class LatestPostsFeed(Feed):
    title = "Egbert's TechBlog"
    link = "/techblog/"
    description = "A space for ideas, words, and wonder."

    def items(self):
        return latest_published(Post.objects.all(), 30).only("title", "description", "category", "slug")

    def item_title(self, item: Post):
        return item.title

    def item_description(self, item: Post):
        return item.description or item.title

    def item_link(self, item: Post):
        return item.get_absolute_url()

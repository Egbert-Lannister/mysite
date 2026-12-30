"""
URL configuration for mysite project.
"""
from django.conf import settings
from django.conf.urls.static import static
from django.contrib import admin
from django.contrib.sitemaps.views import sitemap
from django.urls import path, include
from django.views.generic import RedirectView
from django.views.i18n import set_language
from django.views.decorators.http import require_POST
from posts.feeds import LatestPostsFeed
from posts.sitemaps import SITEMAPS
from posts import views as posts_views
from posts import admin_uploads
from posts.translation_admin import translation_editor

urlpatterns = [
    path("admin/translations/<int:pk>/", admin.site.admin_view(translation_editor), name="admin_post_translation"),
    # Upload routes under /admin/ — wrapped with admin_view for full Unfold context
    path('admin/upload/', admin.site.admin_view(admin_uploads.admin_upload), name='admin_upload'),
    path('admin/upload/autosave/', admin.site.admin_view(admin_uploads.admin_upload_autosave), name='admin_upload_autosave'),
    path('admin/upload/inline-image/', admin.site.admin_view(admin_uploads.admin_upload_inline_image), name='admin_upload_inline_image'),
    path('admin/upload/asset/<str:token>/<path:asset_path>', admin.site.admin_view(admin_uploads.admin_upload_asset), name='admin_upload_asset'),
    path('admin/project-upload/', admin.site.admin_view(admin_uploads.admin_project_upload), name='admin_project_upload'),
    path('admin/project-upload/autosave/', admin.site.admin_view(admin_uploads.admin_project_upload_autosave), name='admin_project_upload_autosave'),
    path('admin/project-upload/inline-image/', admin.site.admin_view(admin_uploads.admin_project_upload_inline_image), name='admin_project_upload_inline_image'),
    path('admin/project-upload/asset/<str:token>/<path:asset_path>', admin.site.admin_view(admin_uploads.admin_project_upload_asset), name='admin_project_upload_asset'),
    path('admin/project-upload/blank/', admin.site.admin_view(admin_uploads.admin_project_upload_blank), name='admin_project_upload_blank'),
    path('admin/project-upload/preview/', admin.site.admin_view(admin_uploads.admin_project_upload_preview), name='admin_project_upload_preview'),
    path('admin/upload/blank/', admin.site.admin_view(admin_uploads.admin_upload_blank), name='admin_upload_blank'),
    path('admin/upload/preview/', admin.site.admin_view(admin_uploads.admin_upload_preview), name='admin_upload_preview'),
    path(
        'admin/posts/preview-markdown/',
        admin.site.admin_view(posts_views.admin_preview_markdown),
        name='admin_post_preview_markdown',
    ),
    path(
        'admin/posts/generate-tags/',
        admin.site.admin_view(posts_views.admin_generate_tags),
        name='admin_post_generate_tags',
    ),
    path(
        'admin/posts/generate-summary/',
        admin.site.admin_view(posts_views.admin_generate_summary),
        name='admin_post_generate_summary',
    ),
    path(
        'admin/upload-cover-image/',
        admin.site.admin_view(posts_views.upload_cover_image),
        name='admin_upload_cover_image',
    ),
    path(
        'admin/posts/inline-image/',
        admin.site.admin_view(admin_uploads.admin_post_inline_image),
        name='admin_post_inline_image',
    ),
    path(
        'admin/draft-media/<path:media_path>',
        admin.site.admin_view(posts_views.draft_media),
        name='admin_draft_media',
    ),
    # Django admin
    path('admin/', admin.site.urls),
    # Public site
    path('techblog/language/', require_POST(set_language), name='set_language'),
    path('rss.xml', LatestPostsFeed(), name='rss'),
    path('sitemap.xml', sitemap, {'sitemaps': SITEMAPS}, name='sitemap'),
    path('robots.txt', posts_views.robots_txt, name='robots_txt'),
    path('techblog/', include('posts.urls')),
    path('', RedirectView.as_view(url='/techblog/', permanent=True)),
]

if settings.DEBUG:
    urlpatterns += static(settings.MEDIA_URL, document_root=settings.MEDIA_ROOT)
    urlpatterns.insert(0, path('__reload__/', include('django_browser_reload.urls')))

"""
Django settings for mysite project.
"""
from pathlib import Path
import os
import dj_database_url
from django.templatetags.static import static

BASE_DIR = Path(__file__).resolve().parent.parent

SECRET_KEY = os.environ['SECRET_KEY']  # No fallback — crash loud if missing

DEBUG = os.environ.get('DEBUG', 'False').lower() == 'true'

ALLOWED_HOSTS = [
    'egbertlannister.com',
    'www.egbertlannister.com',
    'egbert-lannister.com',
    'www.egbert-lannister.com',
    'localhost',
    '127.0.0.1',
]

CSRF_TRUSTED_ORIGINS = [
    'https://egbertlannister.com',
    'https://www.egbertlannister.com',
    'https://egbert-lannister.com',
    'https://www.egbert-lannister.com',
]

SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
SECURE_SSL_REDIRECT = not DEBUG
SESSION_COOKIE_SECURE = not DEBUG
CSRF_COOKIE_SECURE = not DEBUG
SECURE_HSTS_SECONDS = 31536000 if not DEBUG else 0
SECURE_HSTS_INCLUDE_SUBDOMAINS = not DEBUG
SECURE_HSTS_PRELOAD = not DEBUG
SECURE_CONTENT_TYPE_NOSNIFF = True

INSTALLED_APPS = [
    'unfold',
    'unfold.contrib.filters',
    'unfold.contrib.forms',
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.sites',
    'django.contrib.sitemaps',
    'django.contrib.syndication',
    'taggit',
    'posts',
]

if DEBUG:
    INSTALLED_APPS.append('django_browser_reload')

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'posts.public_language.PublicLanguageMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

if DEBUG:
    MIDDLEWARE.append('django_browser_reload.middleware.BrowserReloadMiddleware')

ROOT_URLCONF = 'mysite.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [BASE_DIR / 'templates'],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.template.context_processors.i18n',
                'posts.public_language.public_language',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
            ],
        },
    },
]

WSGI_APPLICATION = 'mysite.wsgi.application'

DATABASES = {
    'default': dj_database_url.parse(
        os.environ.get('DATABASE_URL', f"sqlite:///{BASE_DIR / 'db.sqlite3'}"),
        conn_max_age=600,
        ssl_require=False,
    )
}
if DATABASES["default"]["ENGINE"] == "django.db.backends.sqlite3":
    DATABASES["default"].setdefault("OPTIONS", {})["timeout"] = 20

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'zh-hans'
LANGUAGES = [('en', 'English'), ('zh-hans', '简体中文')]
LOCALE_PATHS = [BASE_DIR / 'locale']
LANGUAGE_COOKIE_PATH = '/techblog/'
LANGUAGE_COOKIE_AGE = 60 * 60 * 24 * 365
LANGUAGE_COOKIE_SAMESITE = 'Lax'
LANGUAGE_COOKIE_SECURE = not DEBUG
TIME_ZONE = 'Asia/Shanghai'
USE_I18N = True
USE_TZ = True

# Static files
STATIC_URL = '/static/'
STATICFILES_DIRS = [BASE_DIR / 'static']
STATIC_ROOT = BASE_DIR / 'staticfiles'

# Media files (for uploaded images)
MEDIA_URL = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'
# Draft media is stored outside MEDIA_ROOT. Leave None to derive the sibling
# ``private_media`` directory from the active MEDIA_ROOT (keeps test overrides
# isolated); set an absolute path to place it elsewhere.
PRIVATE_MEDIA_ROOT = None

STORAGES = {
    'default': {'BACKEND': 'posts.storage.DraftAwareFileSystemStorage'},
    'staticfiles': {
        'BACKEND': 'django.contrib.staticfiles.storage.ManifestStaticFilesStorage',
    },
}

SITE_ID = 1
INTERNAL_IPS = ['127.0.0.1', 'localhost']
LOGIN_REDIRECT_URL = '/admin/'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# django-taggit: allow spaces inside a single tag; use commas to separate tags
TAGGIT_TAGS_FROM_STRING = 'posts.taggit_helpers.parse_tags_allow_spaces'

# =============================================================================
# Upload Settings
# =============================================================================
UPLOAD_MAX_FILE_SIZE = 10 * 1024 * 1024  # Markdown / image, 10MB per file
UPLOAD_MAX_VIDEO_SIZE = 50 * 1024 * 1024  # Video, 50MB per file
UPLOAD_MAX_ZIP_SIZE = 50 * 1024 * 1024   # Compressed upload, 50MB
UPLOAD_MAX_ZIP_UNCOMPRESSED_SIZE = 150 * 1024 * 1024
UPLOAD_MAX_ZIP_ENTRIES = 200
UPLOAD_MAX_NESTED_ARCHIVES = 8
UPLOAD_MAX_PROJECT_MEDIA = 50  # Shared by legacy import, HTML import and manual media add.
UPLOAD_MAX_SESSION_DRAFTS = 8  # Older upload drafts are evicted (and their staging removed).
UPLOAD_STAGING_TTL_HOURS = 72  # Used by cleanup_upload_staging / draft touch logic.
UPLOAD_ALLOWED_IMAGE_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif', 'webp'}
UPLOAD_ALLOWED_VIDEO_EXTENSIONS = {'mp4', 'webm'}
MARKDOWN_PREVIEW_MAX_CHARS = 100_000
# Reuse slots in the existing local cache. This is a per-worker payload cap,
# not a separate cache allocation. Set to 0 to disable fragment reuse.
PROJECT_HTML_CACHE_BYTES = int(os.environ.get("PROJECT_HTML_CACHE_BYTES", 1024 * 1024))
# HTML project bodies may be up to UPLOAD_MAX_FILE_SIZE; admin saves/previews POST
# that content as a form field, so the default 2.5MB request cap is too small.
DATA_UPLOAD_MAX_MEMORY_SIZE = 32 * 1024 * 1024

# =============================================================================
# Giscus Comments Configuration
# =============================================================================
GISCUS_REPO = os.environ.get('GISCUS_REPO', '')
GISCUS_REPO_ID = os.environ.get('GISCUS_REPO_ID', '')
GISCUS_CATEGORY = os.environ.get('GISCUS_CATEGORY', '')
GISCUS_CATEGORY_ID = os.environ.get('GISCUS_CATEGORY_ID', '')
GISCUS_MAPPING = 'pathname'
GISCUS_REACTIONS_ENABLED = '1'
GISCUS_EMIT_METADATA = '0'
GISCUS_INPUT_POSITION = 'bottom'
GISCUS_LANG = 'zh-CN'

# External AI calls are optional admin helpers and must never hold a worker for long.
AI_REQUEST_TIMEOUT = float(os.environ.get("AI_REQUEST_TIMEOUT", "8"))
TRANSLATION_BACKGROUND_THREAD = os.environ.get("TRANSLATION_BACKGROUND_THREAD", "true").lower() == "true"

# =============================================================================
# Django Unfold Admin Configuration
# =============================================================================
UNFOLD = {
    "SITE_TITLE": "Egbert's Blog 管理后台",
    "SITE_HEADER": "Egbert's Blog",
    "SITE_SUBHEADER": "内容管理系统",
    "SITE_DROPDOWN": [
        {"icon": "public", "title": "访问网站", "link": "/techblog/"},
    ],
    "SITE_LOGO": None,
    "SITE_FAVICONS": [
        {"rel": "icon", "type": "image/svg+xml", "href": lambda request: static("images/favicon.svg") + "?v=20261222-egbert"},
        {"rel": "icon", "type": "image/png", "sizes": "32x32", "href": lambda request: static("images/favicon-32.png") + "?v=20261222-egbert"},
        {"rel": "apple-touch-icon", "type": "image/png", "sizes": "180x180", "href": lambda request: static("images/apple-touch-icon.png") + "?v=20261222-egbert"},
    ],
    "SITE_SYMBOL": "article",
    "STYLES": [
        # Refresh the local icon subset even when Unfold's default URL is cached.
        lambda request: static("unfold/fonts/material-symbols/styles.css") + "?v=20261226-icons4",
        lambda request: static("css/chinese-font.css"),
        lambda request: static("admin/theme.css") + "?v=20261226-hints",
    ],
    "SCRIPTS": [
        lambda request: static("admin/theme-preference.js"),
    ],
    "DASHBOARD_CALLBACK": "mysite.admin_config.dashboard_callback",
    "BORDER_RADIUS": "8px",
    "SHOW_HISTORY": True,
    "SHOW_VIEW_ON_SITE": True,
    "ENVIRONMENT": "mysite.admin_config.environment_callback",
    "COLORS": {
        # Crisp Zinc neutrals paired with a precision Indigo accent (Linear / Vercel aesthetic).
        "base": {
            "50": "250 250 250", "100": "244 244 245", "200": "228 228 231",
            "300": "212 212 216", "400": "161 161 170", "500": "113 113 122",
            "600": "82 82 91", "700": "63 63 70", "800": "39 39 42",
            "900": "24 24 27", "950": "9 9 11",
        },
        "primary": {
            "50": "238 242 255", "100": "224 231 255", "200": "199 210 254",
            "300": "165 180 252", "400": "129 140 248", "500": "99 102 241",
            "600": "79 70 229", "700": "67 56 202", "800": "55 48 163",
            "900": "49 46 129", "950": "30 27 75",
        },
    },
    "SIDEBAR": {
        "show_search": True,
        "show_all_applications": False,
        "navigation": [
            {
                "title": "内容管理",
                "separator": True,
                "collapsible": False,
                "items": [
                    {"title": "文章管理", "icon": "article", "link": "/admin/posts/post/",
                     "badge": "mysite.admin_config.post_count_callback"},
                    {"title": "项目管理", "icon": "collections_bookmark", "link": "/admin/posts/project/"},
                    {"title": "系列管理", "icon": "collections_bookmark", "link": "/admin/posts/series/"},
                    {"title": "标签管理", "icon": "label", "link": "/admin/taggit/tag/"},
                ],
            },
            {
                "title": "快捷操作",
                "separator": True,
                "collapsible": False,
                "items": [
                    {"title": "上传文章", "icon": "upload_file", "link": "/admin/upload/"},
                    {"title": "新建文章", "icon": "edit_note", "link": "/admin/upload/blank/"},
                    {"title": "上传项目", "icon": "upload_file", "link": "/admin/project-upload/"},
                    {"title": "新建项目", "icon": "edit_note", "link": "/admin/project-upload/blank/"},
                    {"title": "访问站点", "icon": "open_in_new", "link": "/techblog/"},
                ],
            },
            {
                "title": "系统设置",
                "separator": True,
                "collapsible": True,
                "items": [
                    {"title": "用户管理", "icon": "person", "link": "/admin/auth/user/"},
                ],
            },
        ],
    },
}

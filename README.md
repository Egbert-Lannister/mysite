# Egbert's TechBlog

[中文阅读](./README_zh.md)

A modern Django-powered technical blog with Markdown support, dark mode, and a beautiful UI.

## Features

- **Markdown + YAML Front Matter**: Write posts in Markdown with metadata support
- **ZIP Upload**: Upload articles with images as a ZIP package
- **Content Deduplication**: Automatic detection of duplicate content via SHA256 hash
- **Dark/Light Mode**: System-aware theme with manual toggle
- **Giscus Comments**: GitHub Discussions-based commenting system
- **Code Highlighting**: Syntax highlighting with one-click copy
- **Auto TOC**: Automatic table of contents for long articles
- **Social Sharing**: Copy link, WeChat QR code, Twitter/X sharing
- **RSS Feed**: Full RSS support for feed readers
- **Full-text Search**: PostgreSQL-powered search (with SQLite fallback)
- **Modern Admin**: Django Unfold admin interface

## Tech Stack

| Component | Technology |
|-----------|------------|
| Backend | Django 5.2 |
| Frontend | Tailwind CSS (CDN) |
| Database | PostgreSQL / SQLite |
| Admin UI | django-unfold |
| Tags | django-taggit |
| Static Files | WhiteNoise |
| Server | Gunicorn + Nginx |
| SSL | Let's Encrypt |

## Quick Start

### Prerequisites

- Python 3.11+
- PostgreSQL (optional, SQLite works for development)

### Installation

```bash
# Clone the repository
git clone https://github.com/Egbert-Lannister/mysite.git
cd mysite

# Create virtual environment
python -m venv venv
source venv/bin/activate  # On Windows: venv\Scripts\activate

# Install dependencies
pip install -r requirements.txt

# Run migrations
python manage.py migrate

# Create superuser
python manage.py createsuperuser

# Start development server
python manage.py runserver
```

### Production Deployment

```bash
# Collect static files
python manage.py collectstatic --noinput

# Start with Gunicorn
gunicorn mysite.wsgi --bind 127.0.0.1:8000 --workers 3 --timeout 60
```

### Gunicorn service management (systemd)

If you use the provided `gunicorn.service` file under systemd, these commands are useful:

```bash
# Check status
sudo systemctl status gunicorn

# Restart after code changes
sudo systemctl restart gunicorn

# Stop the service
sudo systemctl stop gunicorn

# Enable/disable auto start on boot
sudo systemctl enable gunicorn
sudo systemctl disable gunicorn

# Tail logs
sudo tail -f /var/log/gunicorn-error.log
sudo tail -f /var/log/gunicorn-access.log
```

## Project Structure

```
mysite/
├── mysite/              # Django project settings
│   ├── settings.py      # Main configuration
│   ├── urls.py          # URL routing
│   └── admin_config.py  # Unfold admin callbacks
├── posts/               # Blog app
│   ├── models.py        # Post model with content_hash
│   ├── views.py         # Views including upload logic
│   ├── admin.py         # Admin with ZIP upload support
│   ├── feeds.py         # RSS feed
│   └── utils.py         # Markdown rendering, TOC generation
├── templates/           # HTML templates
│   ├── base.html        # Base layout with dark mode
│   ├── detail.html      # Article page with TOC, Giscus
│   └── admin/           # Custom admin templates
├── content/             # Sample markdown posts
├── media/               # Public media for published content
├── private_media/       # Draft-only media (not publicly served)
└── staticfiles/         # Collected static files
```

## Markdown Format

```markdown
---
title: "Article Title"
date: 2024-01-15
tags: ["python", "django", "tutorial"]
category: tech
description: "A brief description of the article"
slug: custom-url-slug
---

Your markdown content here...

## Heading 2

### Heading 3

![Image](./assets/image.png)
```

## Environment Variables

| Variable | Description | Default |
|----------|-------------|---------|
| `SECRET_KEY` | Django secret key | (dev key) |
| `DEBUG` | Debug mode | `False` |
| `DATABASE_URL` | Database connection URL | SQLite |
| `PROJECT_HTML_CACHE_BYTES` | Per-worker cap for sanitized public HTML in the existing local cache. Set to 0 to disable reuse. | `1048576` |
| `GISCUS_REPO` | GitHub repo for comments | - |
| `GISCUS_REPO_ID` | Giscus repo ID | - |
| `GISCUS_CATEGORY_ID` | Giscus category ID | - |

Each HTML project request checks publication in the database. The local cache holds only sanitized fragments in four slots, up to 256 KiB each. The cap covers UTF-8 payloads and excludes cache metadata. Updates to the HTML sanitizer must bump `_HTML_POLICY_VERSION` in `posts/html_import.py`. Previews and imports always run the sanitizer.

## API Endpoints

| Endpoint | Description |
|----------|-------------|
| `/techblog/` | Homepage with article list |
| `/techblog/<slug>/` | Article detail page |
| `/techblog/tech/` | Tech category articles |
| `/techblog/paper/` | Paper category articles |
| `/techblog/tags/<tag>/` | Articles by tag |
| `/techblog/search/?q=` | Search results |
| `/rss.xml` | RSS feed |
| `/admin/` | Django admin |

## Upload Workflow and Staging Cleanup

Use the project upload page or **Add project** in the project list. Start from a blank page or drop in a single `.md` file, a Markdown ZIP, or an HTML ZIP. The importer detects the format automatically.

Blank and Markdown projects use the article editor for the entire body, including pasted images, live preview, and draft autosave. Projects also have optional GitHub, demo, and paper links. Editing a link requires no image or media type. Existing structured projects and drafts keep their section editors.

The homepage lists the six most recent published articles and projects by publication date, excluding the separate lead article. Projects appear even when they are not featured. Drafts stay private.

For an [HTML project](static/examples/project-html-README.md), package one UTF-8 `index.html` and its local media at the archive root or inside a single top-level folder. Keep Markdown documents, scripts and stylesheets outside the ZIP. The upload preview, editor preview and public page share responsive styles for the template's layout classes. HTML imports keep only allow-listed markup. The public page renders figures and captions in place, with `data-title`, `data-description`, `data-group` and `data-section` stored as admin-only `ProjectMedia` metadata.

Draft uploads that have not been saved as a Post are persisted automatically in the database (`UploadDraft`), isolated by the logged-in account. Uploading a ZIP, opening a blank editor, or changing media/cover immediately writes the draft; field edits in the preview editor are debounced and autosaved after about 1.6 seconds. After logging out, switching browsers, or logging back in later, the same account can find the draft under “我的草稿” on the upload article/project pages, then continue editing or delete it. Each account keeps at most 8 drafts per type (`UPLOAD_MAX_SESSION_DRAFTS`); older drafts and their staging files are evicted automatically.

Autosave sends fields changed since the last confirmed save. Edits to different fields can merge across tabs. If edits to the same field conflict, copy your changes before reopening the draft. “稍后继续” waits for confirmation. Closing the tab directly only allows a best-effort save.

Opening a draft leaves its revision and update time unchanged. Saving a draft, publishing, and changing media check the full form's revision. If another tab has saved a newer revision, the server rejects the stale submission and displays the submitted text for recovery. Editors opened before this upgrade lack the revision field. Copy any unsaved text and reopen those drafts after deployment.

Uploaded images/videos are still staged under the system temp directory (or `TMPDIR`/`TEMP`) as `upload_*` / `project_*` directories; the autosaved draft stores the content, metadata, asset list, and staging path. Successful save/publish, explicit deletion, or limit eviction removes the staging directory immediately. `cleanup_upload_staging` remains an optional manual command for old/orphaned temp directories (TTL default 72 hours); it is not scheduled by cron or any scheduler. Run a dry-run first:

```bash
python manage.py cleanup_upload_staging --dry-run
python manage.py cleanup_upload_staging --ttl-hours 72
```

No cron job or scheduler is installed for this command. The limits are configurable through `UPLOAD_STAGING_TTL_HOURS`, `UPLOAD_MAX_SESSION_DRAFTS`, and `UPLOAD_MAX_PROJECT_MEDIA`.

### Bilingual articles and projects

The upload editor can translate a saved draft or opt into translation on publication. Existing posts support side-by-side review, manual translation and a bulk action for published items. Select rows in the article or project list to show the action bar. The header switch controls the interface, listings and body together. Shared links with `?lang=en` or `?lang=zh-hans` set the language for that page without changing the reader's preference. Public requests only read saved translations.

Run migrations and collect static assets. AI translation uses the existing `DEEPSEEK_API_KEY`, `DEEPSEEK_API_BASE` and `DEEPSEEK_MODEL` settings. Each batch has a separate `TRANSLATION_TIMEOUT` (60 seconds by default). Jobs run in a background thread after commit. For a dedicated worker, set `TRANSLATION_BACKGROUND_THREAD=False` on the web service and run `python manage.py process_translations --watch` with the same database and provider settings. See the [translation guide](docs/public-language.md).

### Admin Markdown Editor (Atomic Editor)

Articles and Markdown projects share [Atomic Editor](https://github.com/kenforthewin/atomic-editor) (`0.6.2`, MIT). Legacy structured projects also support it. It is built on CodeMirror 6 and provides Obsidian-style inline live preview while keeping raw Markdown as the single source of truth. The server-side Markdown + bleach preview remains beside or below the editor as the final rendering reference. The editor synchronizes the hidden textarea and dispatches `input` events to trigger upload draft autosave.

Images can be added by dragging PNG/JPG/JPEG/GIF/WebP files into the editor, pasting an image from the clipboard, or clicking “插入图片” in the editor toolbar:

- In upload drafts (article/project preview), uploads are stored under the draft's staging directory as `inline/<uuid>/...`, added to the draft's `assets`, and inserted as relative-path Markdown. Saving/publishing migrates them through the existing draft-private/public media pipeline.
- In the standard admin for an existing article/project, files are written directly to the media library: published posts use public `media/posts|projects/<slug>/inline/...`; unpublished drafts use private `drafts/...`, which the existing draft-media publish logic moves to public URLs.

Upload endpoints require a staff account, the matching content add/change permission, and CSRF; upload-draft endpoints also verify draft ownership. Files must have an allowed image extension and pass Pillow validation, are limited by `UPLOAD_MAX_FILE_SIZE` (10MB default), and the frontend accepts at most 20 images per drop. **Dropping/selecting two or more images at once creates a first-class Gallery block (not a table)**: images are laid out in two columns (2 or 4 images) or three columns (3 or 5+ images; six images become 3×2), wrapping onto equal-width rows. A single image remains a normal Markdown image block.

The Gallery block in Atomic Editor supports: drag the top-left handle to reorder; drag the bottom-right handle to resize an image's column span (1 through the current column count, stored as `{span=N}`); edit captions inline below each image (stored in the Markdown alt); remove with the top-right `×`; choose 2/3/4 columns from the toolbar; and drop more images directly onto the gallery to append them. The public renderer converts it into semantic `div`/`span` markup (no `table`) with borderless equal 16:10 cells (`object-fit: contain`) and captions. Earlier table-based image grids still render through the `.image-grid-table` compatibility path; ordinary tables mixing text and images are unaffected.

The gallery is stored as hidden comment fences around ordinary Markdown image lines, e.g. `<!-- atomic-gallery:start cols=3 -->`, `<!-- ![caption](url) {span=2} -->`, `<!-- atomic-gallery:end -->`. This keeps the existing upload, copy/rewrite, private draft media, and publish migration pipeline working. Editor resizing means column-span width, not free pixel-level resizing; absolute positioning and alignment controls are not implemented (those would require a different layout model).

Frontend source lives in `frontend/atomic-editor/`; built assets are committed under `static/admin/atomic-editor/`, so Node is not needed at runtime. Rebuild after frontend changes:

```bash
pnpm install --frozen-lockfile
pnpm run build:editor
```

Building requires Node.js 20+ and pnpm. If JavaScript fails to load, the original textarea remains visible and usable.

### Draft Media Privacy

Saving an article or project draft keeps its inline images/videos, `ProjectMedia` files, and project cover out of `MEDIA_ROOT`. Draft files are stored under `private_media/` (a sibling of `MEDIA_ROOT` by default, configurable with `PRIVATE_MEDIA_ROOT`) with storage names prefixed by `drafts/`. Stored URLs point at the staff-only `/admin/draft-media/...` view, which requires an active staff account plus `view`/`change` permission for the matching content type. Anonymous users and ordinary accounts cannot read these files, and the same files do not exist under `/media/...`.

Publishing moves the post's draft media into the public `MEDIA_ROOT` paths and rewrites Markdown/HTML URLs, project covers, and `ProjectMedia` database names back to `/media/...`. This happens when an upload workflow publishes, when the standard admin changes a draft to published, and through the `make_published` admin action. Drafts created in the standard admin (including newly uploaded inline media and covers) and media uploaded to an existing draft also stay private. Withdrawing a post through the admin change form or `make_unpublished` moves its own media back to private storage; an inline public file that is still referenced by another published post is left public so that post does not break.

For unpublished posts created before this change, run the one-time migration once (a normal admin save of each draft also triggers it):

```bash
python manage.py privatize_draft_media --dry-run
python manage.py privatize_draft_media
```

Deployment note: serve `/media/` from `MEDIA_ROOT` only. `private_media/` must not be mapped to a public static path; `/admin/draft-media/...` is authenticated by Django and is the only supported way to preview draft media.

## License

MIT License

## Author

Egbert Lannister

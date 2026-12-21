# HTML project page template

`project-page-template.html` is a semantic, English-language starting point for a project ZIP import. Rename it to **`index.html`**, replace the example writing with your own, and provide every referenced file under `assets/` with a supported format. The sample media names are intentional placeholders, not files shipped with this template.

The template contains no JavaScript, external stylesheet, inline CSS, or autoplay behavior. **The website's own CSS takes over presentation after import.** Its small set of `project-html-*` classes provides stable layout hooks rather than author-supplied styling.

## Package layout

Use either a root-level document:

```text
index.html
assets/
  method-overview.png
  experiment-results.png
  ablation-results.webp
  rollout-demo.mp4
```

or the same files inside one shared top-level directory:

```text
my-project/
  index.html
  assets/
    method-overview.png
    experiment-results.png
    ablation-results.webp
    rollout-demo.mp4
```

The ZIP must contain exactly one HTML file, named `index.html`. Do not add JavaScript, CSS, nested ZIPs, extra HTML documents, or other unsupported files to the import archive. Keep notes and documentation outside the ZIP.

All media references must be relative to `index.html`, and every referenced file must exist with the matching media kind. External URLs, absolute paths, `data:`, `blob:`, `file:`, `javascript:`, `srcset`, and path traversal are not accepted for media. Supported images are PNG, JPEG, GIF, and WebP; supported videos are MP4 and WebM, subject to the site's configured upload count and size limits. Images are verified with Pillow and their dimensions and byte size are recorded.

Only referenced media are staged for import. Unreferenced media produce warnings and are excluded. Remove unused files from the archive when possible.

References inside elements that are removed together with their contents (`script`, `style`, `iframe`, `object`, `template`, `noscript`, and `title`) are ignored: they neither require a file to exist nor import media. Standard HTML5 shortcuts are accepted, including omitting the closing `</head>` tag before body markup.

## Document and figure metadata

The imported body is published inline. The `<figcaption>` you write is the visible caption on the public page. `data-*` attributes on figures are optional metadata for the project's media records in the admin only: they never replace, reorder, or add visible content to the inline HTML, and they are removed from the published page.

- `<title>` supplies the project title. A first `<h1>` is the fallback.
- `<meta name="description" content="...">` supplies the project summary. The meta element is parsed for metadata and is not emitted into public project HTML.
- A figure can declare `data-section`, `data-group`, `data-title`, and `data-description`. They populate the matching admin `ProjectMedia` fields (`section`, `group_name`, `title`, `description`); they are not rendered into the public HTML.
- Recognised `data-section` values are `method`, `framework`, `results`, `comparison`, and `gallery` (`experiment`/`experiments` alias `results`; `overview`/`conclusion` alias `gallery`). Media sections are admin metadata only, so unsupported values never reject the package: they fall back to `gallery` for images and `results` for videos. Likewise, `method`/`framework` on a video or other non-image falls back to `results` so the inline video stays valid.
- `data-group` becomes the admin media record's experiment, dataset, or comparison group. It is not shown on the public page.
- `data-title` becomes the admin media record's title, with the figcaption as the next fallback and the filename stem as the final fallback. It does not replace the inline `<figcaption>` in the published page.
- All `data-*` attributes are removed from sanitized public HTML.

The example demonstrates Overview (the opening section), Method, Experiments, and Conclusion. Tables, lists, blockquotes, preformatted code, figures, captions, images, videos, and ordinary HTTP/HTTPS links can be used without adding active content.

## Sanitization and playback

The importer removes scripts, styles, frames, embeds, loading elements, event handlers, arbitrary classes, and unsupported attributes. Only these layout classes survive:

- `project-html-section`
- `project-html-grid`
- `project-html-media`
- `project-html-wide`
- `project-html-caption`

Videos are always emitted with `controls playsinline preload="metadata"`; autoplay, loops, posters, and other playback attributes are discarded. Links using `target="_blank"` receive `rel="noopener noreferrer"`.

Sanitization is intentionally repeatable. After the files are saved through the normal project-media workflow, package-relative media references can be replaced with their final local `MEDIA_URL` values without retaining upload-time metadata or active HTML.

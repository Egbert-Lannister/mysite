"""Regression tests for shared Markdown/ZIP upload services."""

from __future__ import annotations

import io
import shutil
import tempfile
import threading
import zipfile
from pathlib import Path
from unittest.mock import patch

from django.core.files.base import ContentFile
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.test import SimpleTestCase, TestCase, override_settings
from django.utils import timezone
from PIL import Image

from .models import Post, Project, ProjectMedia, Series, generate_unique_slug
from .services import (
    ContentProcessError,
    parse_upload_file,
    process_markdown_content,
    rewrite_image_paths,
    rewrite_markdown_fields,
)


def png_bytes(color):
    stream = io.BytesIO()
    Image.new("RGB", (3, 3), color).save(stream, "PNG")
    return stream.getvalue()


def zip_bytes(entries):
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        for name, value in entries:
            archive.writestr(name, value)
    return stream.getvalue()


class TemporaryMediaMixin:
    def setUp(self):
        super().setUp()
        self.temporary = tempfile.TemporaryDirectory(prefix="service_fix_")
        self.addCleanup(self.temporary.cleanup)
        self.media_root = Path(self.temporary.name) / "media"
        self.override = override_settings(MEDIA_ROOT=self.media_root)
        self.override.enable()
        self.addCleanup(self.override.disable)


class MarkdownTextParsingTests(SimpleTestCase):
    def test_crlf_and_bom_front_matter_are_normalized(self):
        for label, raw in {
            "crlf": b"---\r\ntitle: CRLF Title\r\ntags: [alpha, beta]\r\ncategory: notes\r\ndescription: CRLF summary\r\n---\r\n# Heading\r\nBody",
            "bom": "\ufeff---\ntitle: BOM Title\ntags: [alpha, beta]\ncategory: notes\ndescription: BOM summary\n---\n# Heading\nBody".encode("utf-8"),
        }.items():
            with self.subTest(label=label):
                parsed = parse_upload_file(SimpleUploadedFile("article.md", raw))
                self.assertTrue(parsed["has_frontmatter"])
                self.assertEqual(parsed["title"], "CRLF Title" if label == "crlf" else "BOM Title")
                self.assertEqual(parsed["tags"], "alpha, beta")
                self.assertEqual(parsed["category"], "notes")
                self.assertEqual(parsed["description"], "CRLF summary" if label == "crlf" else "BOM summary")
                self.assertNotIn("\r", parsed["content"])
                self.assertTrue(parsed["content"].startswith("# Heading\nBody"))

    def test_invalid_yaml_and_corrupt_zip_raise_value_error(self):
        with self.assertRaisesMessage(ValueError, "YAML front matter 格式无效"):
            parse_upload_file(SimpleUploadedFile("bad.md", b"---\ntitle: [unterminated\n---\nBody"))
        with self.assertRaisesMessage(ValueError, "无效、损坏或不受支持的 ZIP"):
            parse_upload_file(SimpleUploadedFile("broken.zip", b"not a zip archive"))

    def test_macos_resource_fork_entries_are_ignored(self):
        archive = zip_bytes(
            [
                ("__MACOSX/._article.md", b"\x00\x05\x16\x07not markdown"),
                ("article.md", b"---\ntitle: Real Article\ncategory: notes\n---\n\nBody"),
                ("__MACOSX/._figure.png", b"resource fork"),
                ("figure.png", png_bytes("red")),
            ]
        )
        parsed = parse_upload_file(SimpleUploadedFile("mac.zip", archive))
        self.addCleanup(shutil.rmtree, parsed["staging_dir"], ignore_errors=True)
        self.assertEqual(parsed["title"], "Real Article")
        self.assertEqual(parsed["image_count"], 1)
        self.assertEqual([asset["filename"] for asset in parsed["assets"]], ["figure.png"])

    def test_invalid_images_are_skipped_with_a_warning(self):
        archive = zip_bytes(
            [
                ("article.md", b"---\ntitle: Image Check\ncategory: notes\n---\n\n![fake](fake.png)"),
                ("fake.png", b"this is not an image"),
                ("valid.png", png_bytes("red")),
            ]
        )
        parsed = parse_upload_file(SimpleUploadedFile("images.zip", archive))
        self.addCleanup(shutil.rmtree, parsed["staging_dir"], ignore_errors=True)
        self.assertEqual([asset["filename"] for asset in parsed["assets"]], ["valid.png"])
        self.assertEqual(parsed["image_count"], 1)
        self.assertTrue(any("图片校验失败" in warning for warning in parsed["warnings"]))
        staging = Path(parsed["staging_dir"])
        self.assertFalse(any(path.name == "fake.png" and path.is_file() for path in staging.rglob("fake.png")))


class ImageReferenceRewriteTests(TemporaryMediaMixin, TestCase):
    def test_image_definitions_follow_markdown_reference_usage(self):
        source = Path(self.temporary.name) / "images"
        source.mkdir()
        files = [source / name for name in ("chart.png", "logo.png", "example.png")]
        for path in files:
            path.write_bytes(png_bytes("red"))
        content = (
            "![图][Chart] [下载][chart] ![Logo][] [普通链接][link]\n\n"
            "![远程][remote] `![行内示例][example]`\n\n"
            "    ![缩进示例][example]\n\n"
            "```markdown\n![代码示例][example]\n[chart]: example.png\n```\n\n"
            "[chart]: <chart.png> \"图表标题\"\n"
            "[logo]: logo.png\n"
            "[link]: example.png\n"
            "[example]: example.png\n"
            "[remote]: https://example.org/chart.png\n"
        )
        rewritten, missing = rewrite_image_paths(content, "refs", source, files)
        self.assertEqual(missing, [])
        self.assertEqual(
            rewritten,
            content.replace("<chart.png>", "</media/posts/refs/chart.png>")
                   .replace("[logo]: logo.png", "[logo]: /media/posts/refs/logo.png"),
        )
        copied = self.media_root / "posts" / "refs"
        self.assertEqual({p.name for p in copied.iterdir()}, {"chart.png", "logo.png"})

    def test_same_basename_images_use_exact_paths_not_last_image(self):
        source = Path(self.temporary.name) / "source"
        (source / "assets").mkdir(parents=True)
        (source / "archive").mkdir()
        red = source / "assets" / "figure.png"
        blue = source / "archive" / "figure.png"
        red.write_bytes(png_bytes("red"))
        blue.write_bytes(png_bytes("blue"))

        rewritten, missing = rewrite_image_paths(
            "![correct](assets/figure.png)", "demo", source, [red, blue],
        )
        self.assertEqual(missing, [])
        self.assertIn("/media/posts/demo/figure.png", rewritten)
        self.assertNotIn("figure_1.png", rewritten)
        target = self.media_root / "posts" / "demo" / "figure.png"
        self.assertEqual(target.read_bytes(), red.read_bytes())
        self.assertFalse((self.media_root / "posts" / "demo" / "figure_1.png").exists())

    def test_notion_multi_page_zip_keeps_the_selected_pages_image(self):
        red = png_bytes("red")
        blue = png_bytes("blue")
        archive = zip_bytes(
            [
                (
                    "Export/PageA aaa.md",
                    "---\ntitle: Page A\ncategory: notes\n---\n\n![figure](PageA%20aaa/image.png)\n",
                ),
                ("Export/PageA aaa/image.png", red),
                (
                    "Export/PageB bbb.md",
                    "---\ntitle: Page B\ncategory: notes\n---\n\n![figure](PageB%20bbb/image.png)\n",
                ),
                ("Export/PageB bbb/image.png", blue),
            ]
        )
        parsed = parse_upload_file(SimpleUploadedFile("notion.zip", archive))
        staging = Path(parsed["staging_dir"])
        self.addCleanup(shutil.rmtree, staging, ignore_errors=True)
        images = [staging / asset["path"] for asset in parsed["assets"] if asset["kind"] == "image"]
        from .models import Post

        post, _, _ = process_markdown_content(
            parsed["content"], images, staging,
            md_filename=parsed["md_filename"], md_path=parsed["md_rel_path"],
            overrides={"title": "Page A", "slug": "page-a", "category": "notes"},
        )
        self.assertIn("/media/posts/page-a/image.png", post.content)
        self.assertEqual(
            (self.media_root / "posts" / "page-a" / "image.png").read_bytes(),
            red,
        )
        self.assertFalse((self.media_root / "posts" / "page-a" / "image_1.png").exists())

    def test_external_images_are_not_rewritten_and_are_not_missing(self):
        source = Path(self.temporary.name) / "source"
        source.mkdir()
        red = source / "figure.png"
        red.write_bytes(png_bytes("red"))
        content = (
            "![remote](https://cdn.example.com/figure.png)\n"
            "![local](figure.png \"A title\")\n"
            '<img src="figure.png" alt="raw">\n'
        )
        rewritten, missing = rewrite_image_paths(content, "external", source, [red])
        self.assertEqual(missing, [])
        self.assertIn("https://cdn.example.com/figure.png", rewritten)
        self.assertIn("/media/posts/external/figure.png \"A title\")", rewritten)
        self.assertIn('<img src="/media/posts/external/figure.png" alt="raw">', rewritten)

    def test_parentheses_angles_and_only_referenced_images(self):
        source = Path(self.temporary.name) / "source"
        source.mkdir()
        paren = source / "figure(1).png"
        paren.write_bytes(png_bytes("red"))
        unused = source / "unused.png"
        unused.write_bytes(png_bytes("blue"))
        content = "![paren](figure(1).png)\n![angle](<figure(1).png>)\n"
        rewritten, missing = rewrite_image_paths(content, "syntax", source, [paren, unused])
        self.assertEqual(missing, [])
        self.assertIn("/media/posts/syntax/figure%281%29.png", rewritten)
        self.assertEqual(rewritten.count("/media/posts/syntax/figure%281%29.png"), 2)
        self.assertFalse((self.media_root / "posts" / "syntax" / "unused.png").exists())

    def test_unresolved_local_reference_is_reported(self):
        source = Path(self.temporary.name) / "source"
        source.mkdir()
        red = source / "figure.png"
        red.write_bytes(png_bytes("red"))
        rewritten, missing = rewrite_image_paths("![missing](other.png)", "missing", source, [red])
        self.assertEqual(rewritten, "![missing](other.png)")
        self.assertEqual(missing, ["other.png"])
        self.assertFalse((self.media_root / "posts" / "missing").exists())

    def test_multiple_markdown_fields_share_one_copied_image(self):
        source = Path(self.temporary.name) / "source"
        source.mkdir()
        figure = source / "figure.png"
        figure.write_bytes(png_bytes("red"))
        copied: list[Path] = []
        rewritten, missing = rewrite_markdown_fields(
            {
                "content": "![overview](figure.png)",
                "project_method": "![method](figure.png)",
            },
            "shared-fields", source, [figure], copied_files=copied,
        )
        self.assertEqual(missing, [])
        expected = "/media/posts/shared-fields/figure.png"
        self.assertIn(expected, rewritten["content"])
        self.assertIn(expected, rewritten["project_method"])
        self.assertEqual([path.name for path in copied], ["figure.png"])
        self.assertEqual(
            len(list((self.media_root / "posts" / "shared-fields").glob("*.png"))), 1,
        )

    def test_concurrent_same_slug_attempts_do_not_share_target_file(self):
        sources = []
        for index in range(2):
            directory = Path(self.temporary.name) / f"thread-{index}"
            directory.mkdir()
            image = directory / "figure.png"
            image.write_bytes(png_bytes("red" if index == 0 else "blue"))
            sources.append(directory)

        barrier = threading.Barrier(2, timeout=5)
        real_copy = shutil.copyfileobj

        def slow_copy(src, dst, length=0):
            barrier.wait()
            return real_copy(src, dst, length)

        results: list[tuple[str, list[str]]] = []
        errors: list[BaseException] = []

        def worker(index: int) -> None:
            try:
                copied: list[Path] = []
                rewritten, _ = rewrite_image_paths(
                    "![figure](figure.png)", "race", sources[index], [sources[index] / "figure.png"],
                    copied_files=copied,
                )
                results.append((rewritten, [path.name for path in copied]))
            except BaseException as exc:  # pragma: no cover - assertion below reports it
                errors.append(exc)

        with patch("posts.services.shutil.copyfileobj", side_effect=slow_copy):
            threads = [threading.Thread(target=worker, args=(index,)) for index in range(2)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=10)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), 2)
        names = {name for _, files in results for name in files}
        self.assertEqual(names, {"figure.png", "figure_1.png"}, results)
        media_dir = self.media_root / "posts" / "race"
        self.assertTrue((media_dir / "figure.png").is_file())
        self.assertTrue((media_dir / "figure_1.png").is_file())


class SlugAndMarkdownProcessTests(TemporaryMediaMixin, TestCase):
    def test_long_title_generates_a_valid_unique_slug(self):
        title = "A Very Long Article Title That Exceeds Fifty Characters In Total Length"
        slug = generate_unique_slug(title)
        self.assertLessEqual(len(slug), 50)
        post = Post.objects.create(
            title=title, slug=slug, content="Body", category="engineering", date=timezone.now(),
        )
        self.assertEqual(post.slug, slug)
        second = generate_unique_slug(title)
        self.assertNotEqual(second, slug)
        self.assertLessEqual(len(second), 50)

    def test_long_title_upload_succeeds_with_blank_slug(self):
        title = "A Very Long Article Title That Exceeds Fifty Characters In Total Length"
        post, created, _ = process_markdown_content(
            "Body text.", [], None,
            overrides={"title": title, "slug": "", "category": "engineering"},
        )
        self.assertTrue(created)
        self.assertLessEqual(len(post.slug), 50)

    def test_crlf_and_bom_work_in_process_markdown_content(self):
        text = "\ufeff---\r\ntitle: Normalized\r\ntags: [one, two]\r\ncategory: notes\r\n---\r\n\r\nBody"
        post, created, _ = process_markdown_content(text, [], None)
        self.assertTrue(created)
        self.assertEqual(post.title, "Normalized")
        self.assertEqual(post.content, "Body")
        self.assertEqual(sorted(tag.name for tag in post.tags.all()), ["one", "two"])

    def test_invalid_yaml_in_editor_becomes_form_error(self):
        with self.assertRaises(ContentProcessError) as caught:
            process_markdown_content(
                "---\ntitle: [unterminated\n---\nBody", [], None,
                overrides={"title": "Fallback", "slug": "bad-yaml", "category": "notes"},
            )
        self.assertEqual(caught.exception.field, "content")

    def test_invalid_series_order_rolls_back_auto_created_series(self):
        with self.assertRaises(ContentProcessError):
            process_markdown_content(
                "---\ntitle: Orphan Series Post\nseries: Never Leave Orphans\nseries_order: 0\n---\nBody",
                [], None, overrides={"category": "notes"},
            )
        self.assertFalse(Series.objects.filter(title="Never Leave Orphans").exists())

    def test_loadmd_normalizes_and_refuses_article_project_conversion(self):
        project = Post.objects.create(
            title="Keep project", slug="keep-project", content="Keep",
            category="projects", date=timezone.now(),
        )
        with tempfile.TemporaryDirectory() as root:
            source = Path(root) / "article.md"
            source.write_bytes(
                b"---\r\ntitle: Converted?\r\nslug: keep-project\r\ncategory: notes\r\n---\r\nBody"
            )
            call_command("loadmd", root, stdout=io.StringIO(), stderr=io.StringIO())
        project.refresh_from_db()
        self.assertEqual(project.category, "projects")
        self.assertEqual(project.title, "Keep project")


class UploadedFileCleanupTests(TemporaryMediaMixin, TestCase):
    def test_deleting_or_replacing_project_media_removes_the_old_file(self):
        project = Project.objects.create(
            title="Cleanup", slug="cleanup", content="Body", date=timezone.now(),
        )
        media = ProjectMedia.objects.create(
            project=project,
            file=ContentFile(png_bytes("red"), name="figure.png"),
            kind="image", section="results", title="Figure",
        )
        old_path = Path(media.file.path)
        self.assertTrue(old_path.is_file())

        with self.captureOnCommitCallbacks(execute=True):
            media.file = ContentFile(png_bytes("blue"), name="replacement.png")
            media.save()
        new_path = Path(media.file.path)
        self.assertFalse(old_path.exists())
        self.assertTrue(new_path.is_file())

        with self.captureOnCommitCallbacks(execute=True):
            media.delete()
        self.assertFalse(new_path.exists())

    def test_replacing_or_deleting_project_cover_removes_the_old_file(self):
        project = Project.objects.create(
            title="Cover cleanup", slug="cover-cleanup", content="Body", date=timezone.now(),
        )
        project.project_cover = ContentFile(png_bytes("red"), name="cover.png")
        project.save()
        old_path = Path(project.project_cover.path)
        self.assertTrue(old_path.is_file())

        with self.captureOnCommitCallbacks(execute=True):
            project.project_cover = ContentFile(png_bytes("blue"), name="cover-2.png")
            project.save()
        new_path = Path(project.project_cover.path)
        self.assertFalse(old_path.exists())
        self.assertTrue(new_path.is_file())

        with self.captureOnCommitCallbacks(execute=True):
            project.delete()
        self.assertFalse(new_path.exists())

"""Shared inline media must stay public during a draft withdrawal."""

import tempfile
from pathlib import Path
from unittest.mock import patch

from django.db import DatabaseError
from django.test import TestCase
from django.utils import timezone

from .models import Post, ProjectMedia
from .storage import _shared_inline_names, draft_media_url, media_storage, privatize_post_media


class BulkMediaReferenceTests(TestCase):
    def post(self, slug, **kwargs):
        return Post.objects.create(
            slug=slug, title=slug, date=timezone.now(), category="projects", **kwargs,
        )

    def test_withdrawal_checks_all_sources_and_moves_only_unshared_files(self):
        with tempfile.TemporaryDirectory() as root, self.settings(
            MEDIA_ROOT=Path(root) / "public", PRIVATE_MEDIA_ROOT=Path(root) / "private",
            MEDIA_URL="/files/",
        ):
            prefix = "posts/source/"
            shared = {
                prefix + "body.png", prefix + "figure_1.png", prefix + "图.png",
                prefix + "old.png", prefix + "cover.png", prefix + "clip.mp4",
            }
            moved = {prefix + "local_a.png", prefix + "draft.png", "projects/source/inline/old.png"}
            for name in shared | moved:
                path = Path(media_storage.path(name))
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"test media")

            # Check both the exact spelling in the withdrawing post and the
            # storage URL. The removed old.png is only found on disk.
            source = self.post(
                "source", published=False,
                content="/files/posts/source/body.png /files/posts/source/figure%5F1.png /files/posts/source/图.png",
                project_method="/files/posts/source/local_a.png /files/posts/source/draft.png",
            )
            other = self.post(
                "other", content="/files/posts/source/body.png /files/posts/source/localXa.png",
                project_method="/files/posts/source/figure%5F1.png",
                project_experiments=media_storage.url(prefix + "图.png"),
                project_conclusion="/files/posts/source/old.png?v=2",
                project_cover=prefix + "cover.png",
            )
            ProjectMedia.objects.create(project=other, file=prefix + "clip.mp4", kind="video", title="clip")
            self.post("draft", published=False, content="/files/posts/source/draft.png")

            self.assertTrue(privatize_post_media(source))
            source.refresh_from_db()
            self.assertIn("/files/posts/source/figure%5F1.png", source.content)
            self.assertIn(draft_media_url(prefix + "local_a.png"), source.project_method)
            self.assertIn(draft_media_url(prefix + "draft.png"), source.project_method)
            for name in shared | moved:
                self.assertEqual(media_storage.exists(name), name in shared, name)
                self.assertEqual(media_storage.exists("drafts/" + name), name in moved, name)

    def test_many_names_and_many_encodings_for_one_name_cross_batch_boundaries(self):
        name = "posts/source/aaaaaaaa.png"
        variants = {
            "/media/posts/source/" + "".join("%61" if bit == "1" else "a" for bit in f"{i:08b}") + ".png"
            for i in range(256)
        }
        candidates = {f"posts/source/{n}.png" for n in range(240)} | {name}
        source = self.post("source", content="/media/posts/source/1.png")
        self.post("other", content="/media/posts/source/%61%61a%61a%61aa.png /media/posts/source/239.png")
        self.assertEqual(
            _shared_inline_names(source.pk, candidates, {name: variants}),
            {name, "posts/source/239.png"},
        )

    def test_reference_query_failure_precedes_any_file_move(self):
        with tempfile.TemporaryDirectory() as root, self.settings(MEDIA_ROOT=Path(root)):
            path = Path(root) / "posts/source/leftover.png"
            path.parent.mkdir(parents=True)
            path.write_bytes(b"still here")
            post = self.post("source", published=False)
            with (
                patch("posts.storage._matching_names", side_effect=[set(), DatabaseError("unavailable")]),
                self.assertRaises(DatabaseError),
            ):
                privatize_post_media(post)
            self.assertEqual(path.read_bytes(), b"still here")

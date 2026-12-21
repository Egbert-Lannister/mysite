"""One-time migration: move existing unpublished posts' public media into private storage."""

from __future__ import annotations

from django.core.management.base import BaseCommand
from django.db import transaction

from posts.models import Post
from posts.storage import privatize_post_media


class Command(BaseCommand):
    help = (
        "Move media referenced by existing unpublished posts from MEDIA_ROOT to private "
        "storage. New drafts are already private; use this once after enabling private "
        "draft media to migrate historical draft posts as well."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--slug",
            action="append",
            dest="slugs",
            help="Limit migration to one slug (repeatable).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List the unpublished posts that would be processed without moving files.",
        )

    def handle(self, *args, **options):
        queryset = Post.objects.filter(published=False).order_by("pk")
        slugs = options.get("slugs") or []
        if slugs:
            queryset = queryset.filter(slug__in=slugs)
        posts = list(queryset)

        if options.get("dry_run"):
            for post in posts:
                self.stdout.write(f"Would privatize: {post.pk} {post.slug}")
            self.stdout.write(self.style.SUCCESS(
                f"Dry run: {len(posts)} unpublished post(s) would be processed."
            ))
            return

        changed = 0
        failures = 0
        for post in posts:
            try:
                with transaction.atomic():
                    if privatize_post_media(post):
                        changed += 1
                        self.stdout.write(f"Privatized: {post.pk} {post.slug}")
            except Exception as exc:  # keep going so one broken draft doesn't block the rest
                failures += 1
                self.stderr.write(self.style.ERROR(f"Failed: {post.pk} {post.slug}: {exc}"))

        self.stdout.write(self.style.SUCCESS(
            f"Processed {len(posts)} unpublished post(s); changed {changed}; failures {failures}."
        ))

"""Sweep abandoned upload preview staging directories by age."""

from __future__ import annotations

from django.core.management.base import BaseCommand

from posts.admin_uploads import cleanup_upload_staging


class Command(BaseCommand):
    help = (
        "Remove abandoned upload_*/project_* staging directories whose mtime is older "
        "than UPLOAD_STAGING_TTL_HOURS (default 72h). Use --dry-run to only list them."
    )

    def add_arguments(self, parser):
        parser.add_argument(
            "--ttl-hours",
            type=float,
            default=None,
            help="Override UPLOAD_STAGING_TTL_HOURS (default: 72).",
        )
        parser.add_argument(
            "--dry-run",
            action="store_true",
            help="List expired directories without deleting them.",
        )
        parser.add_argument(
            "--base-dir",
            default=None,
            help="Optional directory to scan instead of the system temp directory.",
        )

    def handle(self, *args, **options):
        dry_run = bool(options.get("dry_run"))
        paths = cleanup_upload_staging(
            ttl_hours=options.get("ttl_hours"),
            dry_run=dry_run,
            base_dir=options.get("base_dir"),
        )
        for path in paths:
            self.stdout.write(f"{'Would remove' if dry_run else 'Removed'}: {path}")
        if dry_run:
            self.stdout.write(
                self.style.SUCCESS(f"Dry run: {len(paths)} staging director{'y' if len(paths) == 1 else 'ies'} would be removed.")
            )
        else:
            self.stdout.write(
                self.style.SUCCESS(f"Removed {len(paths)} staging director{'y' if len(paths) == 1 else 'ies'}.")
            )

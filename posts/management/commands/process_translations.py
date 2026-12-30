import time

from django.core.management.base import BaseCommand
from django.db import close_old_connections

from posts.translation_jobs import drain


class Command(BaseCommand):
    help = "Process queued article and project translations."

    def add_arguments(self, parser):
        parser.add_argument("--watch", action="store_true", help="Poll the queue until stopped.")

    def handle(self, *args, **options):
        while True:
            close_old_connections()
            drain()
            if not options["watch"]:
                return
            time.sleep(3)

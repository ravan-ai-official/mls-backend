from django.core.management.base import BaseCommand

from mls.services.board_status import sync_board_statuses


class Command(BaseCommand):
    help = (
        "Bring listings level with TRREB: status, sale/lease and price, and "
        "import live listings we do not have."
    )

    def add_arguments(self, parser):
        parser.add_argument("--full", action="store_true", help="Every listed MLS number, and clear stale values.")
        parser.add_argument("--hours", type=int, default=3, help="Without --full: changes in the last N hours.")
        parser.add_argument("--dry-run", action="store_true", help="Only count what would change.")
        parser.add_argument("--limit", type=int, default=0, help="Fetch at most N listings in full (0: no limit).")

    def handle(self, *args, **options):
        result = sync_board_statuses(
            full=options["full"], since_hours=options["hours"],
            limit=options["limit"] or None,
            dry_run=options["dry_run"],
        )
        self.stdout.write(self.style.SUCCESS(str(result)))

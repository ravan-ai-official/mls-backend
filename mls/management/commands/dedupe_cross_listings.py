"""Hide the extra copies of homes listed on more than one board.

Dry run by default: prints how many homes are listed twice and a sample of
the pairs it would merge. Pass --apply to mark the copies "Duplicate" (hidden
from search) and keep one row per home. See mls/services/cross_listings.py.
"""
from django.core.management.base import BaseCommand

from mls.services.cross_listings import apply_cross_listings, find_cross_listings


class Command(BaseCommand):
    help = "Hide copies of homes listed on more than one board (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the changes.")
        parser.add_argument("--sample", type=int, default=25, help="Pairs to print.")

    def handle(self, *args, **options):
        apply = bool(options["apply"])
        groups, stats = find_cross_listings()
        self.stdout.write(
            f"Rows checked: {stats['rows']:,} "
            f"(no usable address: {stats['no_address']:,}, no postal code: {stats['no_area']:,})."
        )
        self.stdout.write(
            f"Homes listed more than once: {len(groups):,}; "
            f"skipped because the prices differ: {stats['price_mismatch']:,}."
        )

        for group in groups[: max(0, options["sample"])]:
            keeper, *copies = group
            self.stdout.write(
                f"  keep {keeper['listing_id']} | {keeper['unparsed_address']} | "
                f"{keeper['list_price']}"
            )
            for row in copies:
                self.stdout.write(
                    f"    hide {row['listing_id']} | {row['unparsed_address']} | "
                    f"{row['list_price']}"
                )

        outcome = apply_cross_listings(groups, apply=apply)
        self.stdout.write(
            ("Applied" if apply else "Dry run")
            + f": {outcome['hidden_total']:,} copies hidden "
            f"({outcome['newly_hidden']:,} new), {outcome['restored']:,} restored to Active."
        )

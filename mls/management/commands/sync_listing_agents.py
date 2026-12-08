"""Fetch agent names from DDF for the agent keys on active listings.

The Studio's Sponsored listings agent search looks names up here. Agents
found by brokerage are looked up on demand too; this fills the rest.

    python manage.py sync_listing_agents            # keys with no name yet
    python manage.py sync_listing_agents --limit 500
"""

from django.core.management.base import BaseCommand

from homepage.services.sponsored import active_listings, fetch_and_store_members
from mls.models import DdfMember


class Command(BaseCommand):
    help = "Cache DDF agent names for agent keys on active listings."

    def add_arguments(self, parser):
        parser.add_argument("--limit", type=int, default=0, help="Stop after this many keys (0 = all).")
        parser.add_argument("--retry-missing", action="store_true", help="Ask DDF again for keys it didn't know.")

    def handle(self, *args, **options):
        keys = set(
            active_listings()
            .exclude(list_agent_key__isnull=True)
            .exclude(list_agent_key="")
            .values_list("list_agent_key", flat=True)
            .distinct()
        )
        done = DdfMember.objects.exclude(full_name="")
        if not options["retry_missing"]:
            done = DdfMember.objects.exclude(full_name="", missing=False)
        keys -= set(done.values_list("member_key", flat=True))
        todo = sorted(keys)
        if options["limit"]:
            todo = todo[: options["limit"]]
        self.stdout.write(f"Looking up {len(todo):,} agents in DDF...")
        named = 0
        for start in range(0, len(todo), 100):
            named += fetch_and_store_members(todo[start:start + 100])
            self.stdout.write(f"  {min(start + 100, len(todo)):,}/{len(todo):,} done, {named:,} names")
        self.stdout.write(self.style.SUCCESS(f"Saved {named:,} agent names."))

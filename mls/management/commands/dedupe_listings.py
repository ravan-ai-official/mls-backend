"""
Merge Property rows that are the same listing stored twice.

Before the DDF sync matched on the board MLS number, a listing could exist
once under DDF's numeric ListingKey (e.g. 30572504) and once under its MLS
number (W14235618) when AMPRE wrote it first. Both showed up in search,
cards and comparables.

For each listing_id with more than one row this command keeps one row and
folds the others into it:

* Keeper: the row stored under DDF's numeric key when there is one, so both
  old URLs keep working (/property/W14235618 still resolves through the
  listing_id fallback in the detail view). Ties go to the newest row.
* Empty keeper fields are filled from the duplicates; the newest row's
  status, price and timestamps win.
* Everything that points at a duplicate moves to the keeper: foreign keys
  (photos/rooms only when the keeper has none, open houses, inquiries, ...)
  and string references (favorites, history, snapshots, notes, rail pins).
  A reference that would collide with one the keeper already has is a
  redundant copy and is dropped.
* The duplicate row is then deleted.

Dry run by default; pass --apply to write.
"""
from __future__ import annotations

from django.apps import apps
from django.core.management.base import BaseCommand
from django.db import IntegrityError, transaction
from django.db.models import Count, Q

from mls.models import Property
from mls.services.listing_merge import AMPRE_PREFERRED, apply_supplement

STATUS_FIELDS = (
    "standard_status",
    "list_price",
    "close_price",
    "close_date",
    "previous_list_price",
    "price_change_timestamp",
    "modification_timestamp",
    "status_change_timestamp",
)
CHILD_REPLACE = {"media", "rooms"}
KEY_FIELD_NAMES = ("listing_key", "property_key")


def _string_key_fields():
    """(model, field_name) for every model that references a listing by key."""
    out = []
    for model in apps.get_models():
        # Unmanaged / proxy models are views or other systems' tables.
        if model is Property or not model._meta.managed or model._meta.proxy:
            continue
        for name in KEY_FIELD_NAMES:
            try:
                field = model._meta.get_field(name)
            except Exception:
                continue
            if field.get_internal_type() in {"CharField", "TextField"}:
                out.append((model, name))
    return out


def _pick_keeper(rows):
    def rank(prop):
        numeric_key = prop.listing_key != (prop.listing_id or "")
        ts = prop.modification_timestamp
        return (numeric_key, ts.timestamp() if ts else 0, prop.id)

    return max(rows, key=rank)


class Command(BaseCommand):
    help = "Merge duplicate Property rows that share a listing_id (dry run unless --apply)."

    def add_arguments(self, parser):
        parser.add_argument("--apply", action="store_true", help="Write the merge.")
        parser.add_argument("--limit", type=int, default=0, help="Stop after N groups.")

    def handle(self, *args, **options):
        apply = bool(options["apply"])
        limit = int(options["limit"] or 0)

        groups = (
            Property.objects.exclude(Q(listing_id__isnull=True) | Q(listing_id=""))
            .filter(category_type=Property.DDF)
            .values("listing_id")
            .annotate(n=Count("id"))
            .filter(n__gt=1)
            .order_by("listing_id")
        )
        total = groups.count()
        self.stdout.write(f"Listings stored more than once: {total:,}")
        if not total:
            return

        key_fields = _string_key_fields()
        merged = failed = 0
        for index, group in enumerate(groups.iterator()):
            if limit and index >= limit:
                break
            rows = list(
                Property.objects.filter(
                    listing_id=group["listing_id"], category_type=Property.DDF
                )
            )
            keeper = _pick_keeper(rows)
            dups = [r for r in rows if r.id != keeper.id]
            self.stdout.write(
                f"{group['listing_id']}: keep {keeper.listing_key} (id {keeper.id}), "
                f"merge {[d.listing_key for d in dups]}"
            )
            if not apply:
                continue
            try:
                with transaction.atomic():
                    for dup in dups:
                        self._merge(keeper, dup, key_fields)
                merged += 1
            except Exception as exc:
                failed += 1
                self.stderr.write(
                    self.style.WARNING(f"  skipped {group['listing_id']}: {exc}")
                )

        if apply:
            self.stdout.write(
                self.style.SUCCESS(f"Merged {merged:,} listings; {failed:,} skipped.")
            )
        else:
            self.stdout.write("Dry run: nothing written. Re-run with --apply.")

    def _merge(self, keeper, dup, key_fields):
        concrete = [
            f.name
            for f in Property._meta.concrete_fields
            if f.name not in {"id", "listing_key"}
        ]
        dup_values = {name: getattr(dup, name) for name in concrete}

        # AMPRE-written rows are stored under the MLS number; their TRREB-only
        # facts are the better ones.
        preferred = AMPRE_PREFERRED if dup.listing_key == dup.listing_id else ()
        changed = set(apply_supplement(keeper, dup_values, preferred=preferred, skip=()))
        dup_ts, keep_ts = dup.modification_timestamp, keeper.modification_timestamp
        if dup_ts and (keep_ts is None or dup_ts > keep_ts):
            for name in STATUS_FIELDS:
                value = getattr(dup, name)
                if value is not None and getattr(keeper, name) != value:
                    setattr(keeper, name, value)
                    changed.add(name)
        if changed:
            keeper.save(update_fields=sorted(changed))

        for rel in Property._meta.related_objects:
            if not (rel.one_to_many or rel.one_to_one):
                continue
            model, fk = rel.related_model, rel.field.name
            moved = model.objects.filter(**{fk: dup})
            if rel.get_accessor_name() in CHILD_REPLACE:
                if model.objects.filter(**{fk: keeper}).exists():
                    moved.delete()
                    continue
            try:
                with transaction.atomic():
                    moved.update(**{fk: keeper})
            except IntegrityError:
                for obj in moved:
                    try:
                        with transaction.atomic():
                            setattr(obj, fk, keeper)
                            obj.save(update_fields=[fk])
                    except IntegrityError:
                        obj.delete()

        old_key, new_key = dup.listing_key, keeper.listing_key
        for model, name in key_fields:
            rows = model.objects.filter(**{name: old_key})
            try:
                with transaction.atomic():
                    rows.update(**{name: new_key})
            except IntegrityError:
                for obj in rows:
                    try:
                        with transaction.atomic():
                            setattr(obj, name, new_key)
                            obj.save(update_fields=[name])
                    except IntegrityError:
                        obj.delete()

        dup.delete()

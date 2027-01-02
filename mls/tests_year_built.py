from datetime import date
from io import StringIO
from unittest.mock import Mock, patch

from django.core.management import call_command
from django.test import TestCase

from mls.models import Property


class VerifyYearBuiltTests(TestCase):
    def test_only_published_years_stay(self):
        year = date.today().year
        for key, stored, remarks in (
            ("1", year, "A new deck built in 2026"),
            ("2", 1987, ""),
            ("3", 2000, ""),
            ("4", 2021, "Shop built in 2021"),
            ("5", 1950, "Roof 2020"),
            ("6", year - 4, "4-year-new home"),
        ):
            Property.objects.create(listing_key=key, year_built=stored, public_remarks=remarks)
        page = Mock()
        # 4, 5 and 6 are no longer on DDF.
        page.json.return_value = {
            "value": [
                {"ListingKey": "1", "YearBuilt": None},
                {"ListingKey": "2", "YearBuilt": 1987},
                {"ListingKey": "3", "YearBuilt": 1999},
            ]
        }

        def years():
            return dict(Property.objects.values_list("listing_key", "year_built"))

        before = years()
        with (
            patch("mls.helpers.get_access_token", return_value="t"),
            patch("mls.services.ddf.client.get_page_with_retries", return_value=page),
        ):
            call_command("verify_year_built", stdout=StringIO())
            self.assertEqual(years(), before)
            call_command("verify_year_built", "--apply", stdout=StringIO())
        self.assertEqual(years(), {"1": None, "2": 1987, "3": 1999, "4": None, "5": 1950, "6": None})

    def test_a_failed_check_changes_nothing(self):
        Property.objects.create(listing_key="1", year_built=2026, public_remarks="deck built in 2026")
        with (
            patch("mls.helpers.get_access_token", return_value="t"),
            patch("mls.services.ddf.client.get_page_with_retries", side_effect=OSError("down")),
        ):
            call_command("verify_year_built", "--apply", stdout=StringIO(), stderr=StringIO())
        self.assertEqual(Property.objects.get().year_built, 2026)

"""Terms of Use, 90-day confirmation and the access record for sold data."""
import csv
import io
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.core import mail
from django.core.cache import cache
from django.core.management import call_command
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from accounts import vow
from accounts.models import VowAccessLog
from mls.models import Property

SOLD = "/api/mls/properties/filter/?status_group=sold"


@override_settings(VOW_TERMS_REQUIRED=True)
class VowAccessTests(TestCase):
    def setUp(self):
        cache.clear()
        self.user = get_user_model().objects.create_user(email="v@example.com", password="pw-12345-x", first_name="Vee")
        self.client = APIClient()
        self.client.force_authenticate(self.user)
        Property.objects.create(
            listing_key="C1", standard_status="Closed", txn_type="sale", list_price=800000, close_price=790000,
            unparsed_address="3 Queen St", city="Toronto", modification_timestamp=timezone.now(),
        )

    def _price(self):
        cache.clear()
        self.client.force_authenticate(get_user_model().objects.get(pk=self.user.pk))
        return self.client.get(SOLD).data["results"][0]["close_price"]

    def _accept(self, **body):
        return self.client.post("/api/auth/terms/accept/", {"agree": True, "bona_fide": True, **body}, format="json")

    def test_sold_prices_wait_for_the_terms(self):
        self.assertIsNone(self._price())
        self.assertEqual(self._accept(bona_fide=False).status_code, 400)
        self.assertIsNone(self._price())
        with patch("mls.services.background.run_in_background", lambda job, *a, **k: job(*a)):
            response = self._accept()
        self.assertEqual(response.data["user"]["sold_access"], "ok")
        self.assertIn("Terms of Use", mail.outbox[0].body)
        self.assertIsNotNone(self._price())

    def test_interest_is_confirmed_every_90_days(self):
        self._accept()
        old = timezone.now() - timedelta(days=91)
        get_user_model().objects.filter(pk=self.user.pk).update(terms_accepted_at=old, vow_confirmed_at=old)
        self.assertIsNone(self._price())
        user = get_user_model().objects.get(pk=self.user.pk)
        self.assertEqual(vow.access_state(user), "reconfirm")
        vow.renew_with_password(user)
        self.assertIsNotNone(self._price())

    def test_new_terms_are_asked_for_again(self):
        self._accept()
        with patch.object(vow, "TERMS_VERSION", "2099-01"):
            self.assertIsNone(self._price())

    def test_each_access_is_recorded_and_outlives_the_account(self):
        self._price()
        self.assertFalse(VowAccessLog.objects.filter(action="view").exists())
        self._accept()
        self._price()
        entry = VowAccessLog.objects.get(action="view")
        self.assertEqual((entry.email, entry.detail), ("v@example.com", SOLD))
        out = io.StringIO()
        call_command("export_vow_access", stdout=out)
        self.assertEqual([r[3] for r in csv.reader(io.StringIO(out.getvalue()))][1:], ["terms_accepted", "view"])
        get_user_model().objects.get(pk=self.user.pk).delete()
        self.assertEqual(VowAccessLog.objects.filter(email="v@example.com").count(), 2)

    def test_copying_scripts_are_paused(self):
        self._accept()
        with patch.object(vow, "MAX_VIEWS_PER_HOUR", 2):
            for page in range(2):
                self.client.get(f"{SOLD}&offset={page}")
        self.client.force_authenticate(get_user_model().objects.get(pk=self.user.pk))
        self.assertEqual(self.client.get(SOLD).status_code, 429)
        self.assertTrue(VowAccessLog.objects.filter(action="blocked").exists())

    def test_old_records_are_removed(self):
        vow.log(self.user, "view")
        VowAccessLog.objects.update(at=timezone.now() - timedelta(days=401))
        vow.log(self.user, "view")
        self.assertEqual(vow.purge_old_logs(), 1)

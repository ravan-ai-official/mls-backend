"""What GoHighLevel receives: a heading per form, one clean note, a notification."""
from unittest import mock

from django.test import SimpleTestCase, TestCase, override_settings

from accounts.services import describe_ghl_lead
from mls.models import Property, PropertyInquiry
from mls.services.inquiry_ghl import _format_inquiry_note, _lead_heading, _lead_source


def inquiry(**kwargs):
    return PropertyInquiry(**{"first_name": "Ada", "last_name": "Lovelace", "email": "a@example.com", "message": "Hello there", **kwargs})


class HeadingTests(SimpleTestCase):
    def test_each_form_has_its_own_heading(self):
        cases = [
            ({"intent": "buy", "metadata_json": {"source": "contact_page"}}, "Contact form enquiry"),
            ({"intent": "sell", "metadata_json": {"source": "contact_page"}}, "Contact form enquiry"),
            ({"intent": "buy", "metadata_json": {"source": "footer_buyer_enquiry"}}, "Buyer enquiry"),
            ({"intent": "buy", "listing_key": "precon-42"}, "Pre-construction interest"),
            ({"intent": "buy", "listing_key": "ASSIGNMENT-4"}, "Assignment enquiry"),
            ({"intent": "showing", "listing_key": "W1"}, "Schedule viewing"),
            ({"intent": "sell_valuation", "metadata_json": {"listing_type": "rent"}}, "Rental market analysis request"),
            ({"intent": "sell_valuation", "metadata_json": {"listing_type": "sale"}}, "Market analysis request"),
            ({"intent": "sell_valuation"}, "Home valuation request"),
            ({"intent": "sell_assignment"}, "Sell an assignment enquiry"),
        ]
        for fields, heading in cases:
            with self.subTest(heading=heading):
                self.assertEqual(_lead_heading(inquiry(**fields)), heading)

    def test_note_never_repeats_the_heading_or_intent(self):
        lead = inquiry(
            intent="buy",
            phone="416 555 0100",
            message="Homepage buyer enquiry\n\nBedrooms: 3\n\n[Listing: MLS® 123]",
            metadata_json={"source": "footer_buyer_enquiry"},
        )
        note = _format_inquiry_note(lead)
        self.assertEqual(
            note,
            "CONTACT\nName: Ada Lovelace\nEmail: a@example.com\nPhone: 416 555 0100\n\nREQUEST\nBedrooms: 3",
        )
        self.assertEqual(_lead_source(lead), "Buyer enquiry: Bedrooms: 3")

    def test_own_listings_show_their_ha_number(self):
        self.assertIn("Listing: Pre-construction project HA142", _format_inquiry_note(inquiry(listing_key="precon-42")))
        self.assertIn("Listing: Assignment HAA104", _format_inquiry_note(inquiry(listing_key="ASSIGNMENT-4")))


class ListingLabelTests(TestCase):
    def test_mls_listing_shows_address_and_board_number(self):
        Property.objects.create(listing_key="30424457", listing_id="W14099282", unparsed_address="30 Spinland Street")
        note = _format_inquiry_note(inquiry(intent="showing", listing_key="30424457"))
        self.assertIn("Listing: 30 Spinland Street (MLS® W14099282)", note)


@override_settings(GHL_API_KEY="test-key", GHL_LOCATION_ID="loc", GHL_USER_ID="user-1, user-2", GHL_WORKFLOW_ID="")
@mock.patch("accounts.services._lead_details_field_id", return_value="")
@mock.patch("accounts.services.requests.put")
@mock.patch("accounts.services.requests.post")
class NotificationTests(SimpleTestCase):
    def send(self, post, put, comment_status=201):
        def side(url, **kwargs):
            return mock.Mock(status_code=comment_status if "/conversations/" in url else 201, text="")

        post.side_effect = side
        put.return_value = mock.Mock(status_code=200, text="")
        describe_ghl_lead("c1", title="Contact form enquiry", body="REQUEST\nHi")
        return {call.args[0].rsplit("/", 1)[-1]: call.kwargs["json"] for call in post.call_args_list}

    def test_comment_mentions_the_team(self, post, put, _field):
        sent = self.send(post, put)
        comment = sent["messages"]
        self.assertEqual(comment["mentions"], ["user-1", "user-2"])
        self.assertNotIn("userId", comment)
        self.assertTrue(comment["message"].startswith("New lead from HomeAtlas.ca: Contact form enquiry"))
        self.assertTrue(comment["message"].endswith("@HomeAtlas<userId>user-1</userId> @Team<userId>user-2</userId>"))
        self.assertNotIn("status", comment)
        self.assertEqual(comment["message"].count("Contact form enquiry"), 1)
        self.assertNotIn("tasks", sent)

    def test_a_sender_is_named_only_when_required(self, post, put, _field):
        sent = []

        def side(url, **kwargs):
            if "/conversations/" not in url:
                return mock.Mock(status_code=201, text="")
            sent.append(kwargs["json"])
            return mock.Mock(status_code=201 if "userId" in kwargs["json"] else 422, text="")

        post.side_effect = side
        put.return_value = mock.Mock(status_code=200, text="")
        describe_ghl_lead("c1", title="Contact form enquiry", body="Hi")
        self.assertEqual([item.get("userId") for item in sent], [None, "user-1"])

    def test_the_workflow_alerts_and_the_comment_is_silent(self, post, put, _field):
        order = mock.Mock()
        order.attach_mock(post, "post")
        order.attach_mock(put, "put")
        for saved in ("wf-1", "https://app.gohighlevel.com/location/loc/workflow/wf-1/advanced-canvas"):
            with self.subTest(saved=saved), override_settings(GHL_WORKFLOW_ID=saved):
                order.reset_mock()
                sent = self.send(post, put)
                urls = [call.args[0] for call in order.mock_calls if call.args]
                self.assertTrue(urls[-2].endswith("/contacts/c1/workflow/wf-1"))
                self.assertTrue(urls[-1].endswith("/conversations/messages"))
                self.assertEqual(sent["messages"]["mentions"], [])
                self.assertEqual(sent["messages"]["message"], "New lead from HomeAtlas.ca: Contact form enquiry\n\nREQUEST\nHi")

    @override_settings(GHL_WORKFLOW_ID="wf-gone")
    def test_a_failing_workflow_falls_back_to_the_mention(self, post, put, _field):
        sent = []

        def side(url, **kwargs):
            sent.append(url)
            return mock.Mock(status_code=404 if "/workflow/" in url else 201, text="")

        post.side_effect = side
        put.return_value = mock.Mock(status_code=200, text="")
        describe_ghl_lead("c1", title="Contact form enquiry", body="Hi")
        self.assertTrue(sent[-1].endswith("/conversations/messages"))

    def test_a_rejected_comment_becomes_an_assigned_task(self, post, put, _field):
        sent = self.send(post, put, comment_status=422)
        self.assertEqual(sent["tasks"]["title"], "Follow up: Contact form enquiry")
        self.assertEqual(sent["tasks"]["assignedTo"], "user-2")
        self.assertFalse(sent["tasks"]["completed"])


@override_settings(GHL_API_KEY="test-key", GHL_LOCATION_ID="loc", GHL_USER_ID="user-1", GHL_WORKFLOW_ID="wf-1")
@mock.patch("accounts.services._lead_details_saved_id", "")
@mock.patch("accounts.services.requests.get")
@mock.patch("accounts.services.requests.put")
@mock.patch("accounts.services.requests.post")
class EveryLeadAlertsTests(SimpleTestCase):
    def alerts(self, post):
        return [call for call in post.call_args_list if call.args[0].endswith("/workflow/wf-1")]

    def test_every_lead_saves_its_details_and_alerts(self, post, put, get):
        post.return_value = mock.Mock(status_code=201, text="")
        put.return_value = mock.Mock(status_code=200, text="")
        found = mock.Mock(status_code=200)
        found.json.return_value = {"customFields": [{"id": "f1", "name": "Lead details"}]}
        get.side_effect = [mock.Mock(status_code=500, text=""), found]
        describe_ghl_lead("c1", title="Contact form enquiry", body="lookup down")
        post.reset_mock()
        put.reset_mock()
        for name in ("first", "second", "third"):
            describe_ghl_lead("c1", title="Contact form enquiry", body=name)
        saved = [call.kwargs["json"]["customFields"][0]["fieldValue"] for call in put.call_args_list]
        self.assertEqual([value.split()[-1] for value in saved], ["first", "second", "third"])
        self.assertEqual(len(self.alerts(post)), 3)

    def test_a_broken_step_never_stops_the_alert(self, post, put, get):
        post.return_value = mock.Mock(status_code=201, text="")
        with mock.patch("accounts.services._lead_details_field_id", side_effect=TypeError), self.assertLogs("accounts.services", "ERROR"):
            self.assertTrue(describe_ghl_lead("c1", title="Contact form enquiry", body="Hi"))
        self.assertEqual(len(self.alerts(post)), 1)

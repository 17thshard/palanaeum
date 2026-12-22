from datetime import date
from pathlib import Path

from django.conf import settings
from django.test import TestCase
from django.urls import reverse
from django.utils.text import slugify

from palanaeum.configuration import get_config
from palanaeum.models import Event, Entry
from palanaeum.tests.factories import (
    EntryFactory,
    EntryLineFactory,
    EntryVersionFactory,
    EventFactory,
    StaffUserFactory,
    UserFactory,
    UserSettingsFactory,
)


class EventTests(TestCase):
    def setUp(self):
        self.event1 = EventFactory(date=date(2028, 2, 3))
        self.event2 = EventFactory(date=date(2028, 2, 2))
        self.event3 = EventFactory(date=date(2028, 2, 1))
        # Make events visible
        EntryFactory(event=self.event1)
        EntryFactory(event=self.event2)
        EntryFactory(event=self.event3)

    def tearDown(self) -> None:
        Entry.objects.all().delete()
        Event.objects.all().delete()

    def test_event_page(self):
        self.event1.name = "Test event 1"
        self.event1.date = date(2018, 2, 3)
        self.event1.location = 'Warsaw'
        self.event1.tour = 'Test tour'
        self.event1.bookstore = 'Empik'
        self.event1.meta = 'Meta comment'
        self.event1.review_state = Event.REVIEW_APPROVED
        self.event1.save()

        response = self.client.get('/events/{}/'.format(self.event1.id), follow=True)
        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertInHTML('Warsaw', body)
        self.assertInHTML('Test tour', body)
        self.assertInHTML('Empik', body)
        self.assertNotIn('Meta comment', body)
        self.assertInHTML(get_config('review_reviewed_explanation'), body)

        self.event1.review_state = Event.REVIEW_PENDING
        self.event1.save()

        response = self.client.get('/events/{}/'.format(self.event1.id), follow=True)
        body = response.content.decode()
        self.assertEqual(response.status_code, 200)
        self.assertInHTML(get_config('review_pending_explanation'), body)

        self.event1.review_state = Event.REVIEW_NA
        self.event1.save()

        response = self.client.get('/events/{}/'.format(self.event1.id), follow=True)
        body = response.content.decode()
        self.assertEqual(response.status_code, 200)

    def test_events_list(self):
        Entry.objects.all().delete()
        Event.objects.all().delete()
        events = [EventFactory(date=date(2018, 5, x+1)) for x in range(30)]

        response = self.client.get('/events/',)
        body1 = response.content.decode()

        response = self.client.get('/events/', data={'page': '2'})
        body2 = response.content.decode()

        response = self.client.get('/events/', data={'page': '200'})
        body200 = response.content.decode()

        response = self.client.get('/events/', data={'page': 'bad'})
        body_bad = response.content.decode()

        response = self.client.get('/events/', data={'page': '1', 'sort_ord': '', 'sort_by': 'date'})
        body_sort = response.content.decode()

        for event in events[10:30]:
            self.assertIn(event.name, body1)
            self.assertNotIn(event.name, body2)
            self.assertNotIn(event.name, body200)
            self.assertIn(event.name, body_bad)

        for event in events[:20]:
            self.assertIn(event.name, body_sort)

        for event in events[:10]:
            self.assertNotIn(event.name, body1)
            self.assertIn(event.name, body2)
            self.assertIn(event.name, body200)
            self.assertNotIn(event.name, body_bad)

        for event in events[20:30]:
            self.assertNotIn(event.name, body_sort)

    def test_prev_url(self):
        self.assertEqual(
            self.event3.get_prev_url(),
            None
        )

        self.assertEqual(
            self.event2.get_prev_url(),
            reverse('view_event', args=(self.event3.pk, slugify(self.event3.name)))
        )

    def test_next_url(self):
        self.assertEqual(
            self.event1.get_next_url(),
            None
        )

        self.assertEqual(
            self.event2.get_next_url(),
            reverse('view_event', args=(self.event1.pk, slugify(self.event1.name)))
        )

    def test_event_view_no_slug(self):
        ret = self.client.get('/events/{}/'.format(self.event1.id), follow=True)
        self.assertEqual(ret.status_code, 200)
        self.assertEqual(ret.redirect_chain[0],
                         ('/events/{}-{}/'.format(self.event1.id, slugify(self.event1.name)), 302))

    def test_view_entry(self):
        entry = EntryFactory(event=self.event1)
        ret = self.client.get('/entry/{}/'.format(entry.id), follow=True)
        self.assertEqual(ret.status_code, 200)
        self.assertEqual(
            ret.redirect_chain[0],
            ('/events/{}-{}/#e{}'.format(self.event1.id, slugify(self.event1.name), entry.id), 302))

    def test_view_event_invisible(self):
        self.event1.is_visible = False
        self.event1.save()
        ret = self.client.get('/events/{}/'.format(self.event1.id), follow=True)
        self.assertEqual(ret.status_code, 403)

    def test_readings_tab_hidden_when_event_has_no_readings(self):
        entry = EntryFactory(event=self.event1, reading=False, is_approved=True)
        ver = EntryVersionFactory(entry=entry, is_approved=True)
        EntryLineFactory(entry_version=ver, speaker="Brandon", text="Regular entry text")

        resp = self.client.get(f"/events/{self.event1.id}/", follow=True)
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn('data-tab-name="entries"', body)
        self.assertIn('data-tab-name="sources"', body)
        self.assertNotIn('data-tab-name="readings"', body)
        self.assertNotIn('id="readings"', body)
        self.assertIn("Regular entry text", body)

    def test_readings_tab_visible_and_separates_reading_entries(self):
        event = EventFactory(name="Readings Event", date=date(2025, 1, 1))
        e1 = EntryFactory(event=event, order=0, reading=False, is_approved=True)
        EntryLineFactory(entry_version=EntryVersionFactory(entry=e1, is_approved=True), text="Regular One")
        r1 = EntryFactory(event=event, order=1, reading=True, is_approved=True)
        EntryLineFactory(entry_version=EntryVersionFactory(entry=r1, is_approved=True), text="Reading One")
        e2 = EntryFactory(event=event, order=2, reading=False, is_approved=True)
        EntryLineFactory(entry_version=EntryVersionFactory(entry=e2, is_approved=True), text="Regular Two")
        r2 = EntryFactory(event=event, order=3, reading=True, is_approved=True)
        EntryLineFactory(entry_version=EntryVersionFactory(entry=r2, is_approved=True), text="Reading Two")

        resp = self.client.get(f"/events/{event.id}/", follow=True)
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()

        # Tab order: Entries, Readings, Sources
        entries_tab_pos = body.index('data-tab-name="entries"')
        readings_tab_pos = body.index('data-tab-name="readings"')
        sources_tab_pos = body.index('data-tab-name="sources"')
        self.assertLess(entries_tab_pos, readings_tab_pos)
        self.assertLess(readings_tab_pos, sources_tab_pos)

        entries_start = body.index('<section id="entries"')
        readings_start = body.index('<section id="readings"')
        sources_start = body.index('<section id="sources"')
        entries_section = body[entries_start:readings_start]
        readings_section = body[readings_start:sources_start]

        self.assertIn("Regular One", entries_section)
        self.assertIn("Regular Two", entries_section)
        self.assertNotIn("Reading One", entries_section)
        self.assertNotIn("Reading Two", entries_section)
        self.assertLess(entries_section.index("Regular One"), entries_section.index("Regular Two"))

        self.assertIn("Reading One", readings_section)
        self.assertIn("Reading Two", readings_section)
        self.assertNotIn("Regular One", readings_section)
        self.assertNotIn("Regular Two", readings_section)
        self.assertLess(readings_section.index("Reading One"), readings_section.index("Reading Two"))

        # Each tab numbers its entries independently starting from #1
        self.assertIn("#1", entries_section)
        self.assertIn("#2", entries_section)
        self.assertNotIn("#3", entries_section)
        self.assertIn("#1", readings_section)
        self.assertIn("#2", readings_section)
        self.assertNotIn("#3", readings_section)

    def test_readings_tab_only_readings_event(self):
        event = EventFactory(name="Reading Only Event", date=date(2025, 2, 1))
        reading = EntryFactory(event=event, order=0, reading=True, is_approved=True)
        EntryLineFactory(entry_version=EntryVersionFactory(entry=reading, is_approved=True), text="Chapter Excerpt")

        resp = self.client.get(f"/events/{event.id}/", follow=True)
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode()
        self.assertIn('data-tab-name="readings"', body)
        self.assertIn("There are no entries added to this event yet.", body)
        readings_start = body.index('<section id="readings"')
        sources_start = body.index('<section id="sources"')
        self.assertIn("Chapter Excerpt", body[readings_start:sources_start])

    def test_readings_tab_respects_entry_visibility_and_approval(self):
        user = UserFactory(username="reader_contrib")
        staff = StaffUserFactory(username="reader_staff")
        UserSettingsFactory(user=user)
        UserSettingsFactory(user=staff)

        event = EventFactory(name="Visibility Readings Event", date=date(2025, 3, 1))
        reg = EntryFactory(event=event, reading=False, is_visible=True, is_approved=True)
        EntryLineFactory(entry_version=EntryVersionFactory(entry=reg, is_approved=True), text="Public Entry")

        hidden_reading = EntryFactory(event=event, reading=True, is_visible=False, is_approved=True)
        EntryLineFactory(entry_version=EntryVersionFactory(entry=hidden_reading, is_approved=True), text="Hidden Reading")

        # Anonymous and non-staff cannot see hidden reading -> Readings tab hidden
        anon_body = self.client.get(f"/events/{event.id}/", follow=True).content.decode()
        self.assertNotIn('data-tab-name="readings"', anon_body)
        self.assertNotIn("Hidden Reading", anon_body)

        self.client.force_login(user)
        user_body = self.client.get(f"/events/{event.id}/", follow=True).content.decode()
        self.assertNotIn('data-tab-name="readings"', user_body)

        # Staff sees hidden reading -> Readings tab visible
        self.client.force_login(staff)
        staff_body = self.client.get(f"/events/{event.id}/", follow=True).content.decode()
        self.assertIn('data-tab-name="readings"', staff_body)
        self.assertIn("Hidden Reading", staff_body)

        # Unapproved visible reading: hidden from anon, visible to logged-in contributor
        unapp_reading = EntryFactory(event=event, reading=True, is_visible=True, is_approved=False)
        EntryLineFactory(entry_version=EntryVersionFactory(entry=unapp_reading, is_approved=False), text="Pending Reading")

        self.client.logout()
        anon_body2 = self.client.get(f"/events/{event.id}/", follow=True).content.decode()
        self.assertNotIn('data-tab-name="readings"', anon_body2)

        self.client.force_login(user)
        user_body2 = self.client.get(f"/events/{event.id}/", follow=True).content.decode()
        self.assertIn('data-tab-name="readings"', user_body2)
        self.assertIn("Pending Reading", user_body2)

    def test_readings_anchor_styles_compiled_for_all_themes(self):
        css_root = Path(settings.BASE_DIR) / "palanaeum" / "static" / "palanaeum" / "css"
        for theme in ("blue", "green", "pink"):
            css = (css_root / theme / "palanaeum.css").read_text()
            self.assertIn("#readings .entry-anchor", css, theme)


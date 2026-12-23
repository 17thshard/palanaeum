from datetime import date, timedelta
from html.parser import HTMLParser
import io
import json
import os
from pathlib import Path
from unittest import mock

from django.conf import settings
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from django.utils.html import escapejs
from django.utils.text import slugify
from PIL import Image

from palanaeum.configuration import set_config, set_config_file
from palanaeum.models import Entry, EntryLine, EntrySearchVector, Event
from palanaeum.previews import (
    DISCORD_COMPONENT_EMBED_MAX_BYTES,
    DiscordComponentType,
    DiscordSeparatorSpacing,
    OG_DESCRIPTION_MAX_BYTES,
    OG_DESCRIPTION_MAX_LINES,
    PreviewImage,
    THEME_COLORS,
    build_discord_component_embed_script,
    html_to_discord_markdown,
    html_to_plain_text,
    is_preview_bot,
    truncate_utf8,
)
from palanaeum.tests.factories import (
    AudioSourceFactory,
    EntryFactory,
    EntryLineFactory,
    EntryVersionFactory,
    EventFactory,
    ImageSourceFactory,
    SnippetFactory,
    StaffUserFactory,
    UserFactory,
    UserSettingsFactory,
    UsersEntryCollectionFactory,
)

DISCORD_UA = "Mozilla/5.0 (compatible; Discordbot/2.0; +https://discordapp.com)"
CHROME_UA = (
    "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)


class _HeadMetaParser(HTMLParser):
    """Minimal HTML parser extracting head meta/link tags and the component embed script."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.in_head = False
        self.in_component_script = False
        self.meta_property: dict[str, list[str]] = {}
        self.meta_name: dict[str, list[str]] = {}
        self.links: list[dict[str, str | None]] = []
        self.component_script_in_head = False
        self.component_script_type: str | None = None
        self.component_script_chunks: list[str] = []
        self.body_anchors: list[str | None] = []

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attr_map = dict(attrs)
        if tag == "head":
            self.in_head = True
        elif tag == "meta" and self.in_head:
            content = attr_map.get("content", "")
            if "property" in attr_map and attr_map["property"]:
                self.meta_property.setdefault(attr_map["property"], []).append(content)
            if "name" in attr_map and attr_map["name"]:
                self.meta_name.setdefault(attr_map["name"], []).append(content)
        elif tag == "link" and self.in_head:
            self.links.append(attr_map)
        elif tag == "script" and attr_map.get("id") == "discord:component-embed":
            self.in_component_script = True
            self.component_script_in_head = self.in_head
            self.component_script_type = attr_map.get("type")
        elif tag == "a" and not self.in_head:
            self.body_anchors.append(attr_map.get("href"))

    def handle_endtag(self, tag):
        tag = tag.lower()
        if tag == "head":
            self.in_head = False
        elif tag == "script" and self.in_component_script:
            self.in_component_script = False

    def handle_data(self, data):
        if self.in_component_script:
            self.component_script_chunks.append(data)

    @property
    def component_script_raw(self) -> str | None:
        if not self.component_script_type and not self.component_script_chunks:
            return None
        return "".join(self.component_script_chunks)


def _parse_preview_html(content: bytes) -> _HeadMetaParser:
    parser = _HeadMetaParser()
    parser.feed(content.decode("utf-8"))
    parser.close()
    return parser


def _count_components(node: dict) -> int:
    total = 1
    for child in node.get("components", []):
        total += _count_components(child)
    if "accessory" in node:
        total += _count_components(node["accessory"])
    return total


def _make_image_upload(name: str, size: tuple[int, int], fmt: str = "PNG") -> SimpleUploadedFile:
    buf = io.BytesIO()
    Image.new("RGB", size, (120, 40, 80)).save(buf, format=fmt)
    return SimpleUploadedFile(name, buf.getvalue(), content_type=f"image/{fmt.lower()}")


class PreviewHelpersTests(TestCase):
    def test_is_preview_bot_matches_known_unfurlers_only(self):
        bots = [
            DISCORD_UA,
            "Discordbot/2.0",
            "Slackbot-LinkExpanding 1.0 (+https://api.slack.com/robots)",
            "TelegramBot (like TwitterBot)",
            "Twitterbot/1.0",
            "Mozilla/5.0 (compatible; Bluesky Cardyb/1.1; +mailto:support@bsky.app)",
            "Cardyb/1.0",
            "http.rb/5.1.1 (Mastodon/4.2.0; +https://mastodon.social/)",
            "Mozilla/5.0 (compatible; redditbot/1.0; +http://www.reddit.com/feedback)",
            "WhatsApp/2.23.20.0",
            "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)",
            "Facebot",
            "LinkedInBot/1.0 (compatible; Mozilla/5.0; Apache-HttpClient +http://www.linkedin.com)",
        ]
        for ua in bots:
            self.assertTrue(is_preview_bot(ua), ua)

        non_bots = [
            "",
            None,
            CHROME_UA,
            "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/605.1.15 Safari/605.1.15",
            "Mozilla/5.0 (X11; Linux x86_64; rv:132.0) Gecko/20100101 Firefox/132.0",
            "curl/8.5.0",
            "Mozilla/5.0 (compatible; Googlebot/2.1; +http://www.google.com/bot.html)",
            "Mozilla/5.0 (compatible; bingbot/2.0; +http://www.bing.com/bingbot.htm)",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) [FBAN/FBIOS;FBAV/440.0]",
            "Mozilla/5.0 (iPhone; CPU iPhone OS 17_0 like Mac OS X) LinkedInApp",
        ]
        for ua in non_bots:
            self.assertFalse(is_preview_bot(ua), ua)

    def test_html_to_plain_text_and_markdown_conversion(self):
        fragment = (
            "<p>It&rsquo;s <em> really </em> <strong>true</strong> &amp; "
            "<code>a*b</code> and *literal* _text_ ||nope||.</p>"
            "<p>See <a href=\"https://coppermind.net/wiki/Hoid_(person)\">Hoid [wiki]</a> "
            "and <a href=\"mailto:test@example.com\">email</a>.</p>"
            "<blockquote><p>Quoted line</p></blockquote>"
            "<ul><li>First</li><li>Second</li></ul>"
            "<ol><li>One</li><li>Two</li></ol>"
            "<p># Not a heading</p>"
            "<p><em>   </em></p>"
        )
        plain = html_to_plain_text(fragment)
        self.assertIn("It\u2019s really true & a*b and *literal* _text_ ||nope||.", plain)
        self.assertIn("See Hoid [wiki] and email.", plain)
        self.assertIn("Quoted line", plain)
        self.assertIn("- First\n- Second", plain)
        self.assertIn("1. One\n2. Two", plain)
        self.assertNotIn("&rsquo;", plain)
        self.assertNotIn("&amp;", plain)

        md = html_to_discord_markdown(fragment)
        self.assertIn(
            "It\u2019s *really* **true** \\& `a*b` and \\*literal\\* \\_text\\_ \\|\\|nope\\|\\|.",
            md,
        )
        self.assertIn("[Hoid \\[wiki\\]](https://coppermind.net/wiki/Hoid_%28person%29)", md)
        self.assertIn("and email.", md)
        self.assertNotIn("mailto:", md)
        self.assertIn("> Quoted line", md)
        self.assertIn("- First\n- Second", md)
        self.assertIn("1. One\n2. Two", md)
        self.assertIn("\\# Not a heading", md)

    def test_truncate_utf8_respects_bytes_lines_and_multibyte_chars(self):
        text = "Łódź " * 100
        truncated = truncate_utf8(text, 50)
        self.assertLessEqual(len(truncated.encode("utf-8")), 50)
        self.assertTrue(truncated.endswith("…"))

        many_lines = "\n".join(f"L{i}" for i in range(30))
        line_truncated = truncate_utf8(many_lines, 350, max_lines=20)
        self.assertLessEqual(len(line_truncated.split("\n")), 20)
        self.assertTrue(line_truncated.endswith("…"))

    def test_audio_preview_icons_exist_and_are_200x200_pngs(self):
        img_dir = Path(settings.BASE_DIR) / "palanaeum" / "static" / "palanaeum" / "img"
        for style in THEME_COLORS:
            icon_path = img_dir / f"audio_preview_{style}.png"
            self.assertTrue(icon_path.is_file(), str(icon_path))
            with Image.open(icon_path) as im:
                self.assertEqual(im.format, "PNG")
                self.assertEqual(im.size, (200, 200))


class EntryPreviewViewTests(TestCase):
    def setUp(self):
        set_config("page_title", "Arcanum")
        self.event = EventFactory(
            name="Dragonsteel Nexus 2024",
            date=date(2024, 12, 5),
            location="Salt Lake City, UT",
            is_visible=True,
            is_approved=True,
            review_state=Event.REVIEW_APPROVED,
        )
        self.entry = EntryFactory(event=self.event, is_visible=True, is_approved=True)
        self.version = EntryVersionFactory(
            entry=self.entry,
            entry_date=date(2024, 12, 6),
            is_approved=True,
            note="Recorded during the <em>signing</em> line.",
        )
        EntryLineFactory(
            entry_version=self.version,
            order=0,
            speaker="Questioner",
            text="<p>Is Hoid&rsquo;s story &amp; &ldquo;plan&rdquo; connected?</p>",
        )
        EntryLineFactory(
            entry_version=self.version,
            order=1,
            speaker="Brandon Sanderson",
            text="<p>Yes, <em>very</em> much so.</p><p><strong>RAFO</strong> on the details.</p>",
        )
        self.entry_path = reverse("view_entry", args=(self.entry.id,))
        self.expected_target = (
            f"/events/{self.event.id}-{slugify(self.event.name)}/#e{self.entry.id}"
        )

    def test_regular_users_and_search_bots_get_redirect_with_cache_headers(self):
        for ua in (CHROME_UA, "", "Mozilla/5.0 (compatible; Googlebot/2.1)"):
            resp = self.client.get(self.entry_path, HTTP_USER_AGENT=ua)
            self.assertEqual(resp.status_code, 302, ua)
            self.assertEqual(resp["Location"], self.expected_target)
            self.assertIn("User-Agent", resp.get("Vary", ""))
            cache_control = resp.get("Cache-Control", "")
            self.assertIn("private", cache_control)
            self.assertIn("no-cache", cache_control)

    @override_settings(
        PALANAEUM_STYLE="blue",
        ALLOWED_HOSTS=["wob.coppermind.net", "testserver"],
    )
    def test_discordbot_receives_og_and_component_embed(self):
        resp = self.client.get(
            self.entry_path,
            HTTP_USER_AGENT=DISCORD_UA,
            HTTP_X_FORWARDED_PROTO="https",
            HTTP_HOST="wob.coppermind.net",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertTrue(resp["Content-Type"].startswith("text/html"))
        self.assertNotIn("attachment", resp.get("Content-Disposition", ""))
        self.assertIn("User-Agent", resp.get("Vary", ""))
        self.assertIn("private", resp.get("Cache-Control", ""))
        self.assertIn("no-cache", resp.get("Cache-Control", ""))

        raw_html = resp.content.decode("utf-8")
        self.assertNotIn("&amp;rsquo;", raw_html)
        self.assertNotIn("&amp;amp;", raw_html)
        self.assertIn(
            f'window.location.replace("{escapejs(self.expected_target)}")',
            raw_html,
        )

        parsed = _parse_preview_html(resp.content)
        expected_entry_url = f"https://wob.coppermind.net/entry/{self.entry.id}/"

        self.assertEqual(parsed.meta_name["robots"], ["noindex"])
        self.assertEqual(parsed.meta_name["theme-color"], ["#003A52"])
        self.assertEqual(parsed.meta_name["twitter:card"], ["summary"])
        self.assertFalse(any(link.get("rel") == "canonical" for link in parsed.links))

        self.assertEqual(parsed.meta_property["og:type"], ["article"])
        self.assertEqual(parsed.meta_property["og:site_name"], ["Arcanum"])
        # Uses version.entry_date (Dec. 6) rather than event.date (Dec. 5).
        self.assertEqual(
            parsed.meta_property["og:title"],
            ["Dragonsteel Nexus 2024 (Dec. 6, 2024)"],
        )
        self.assertEqual(parsed.meta_property["og:url"], [expected_entry_url])
        self.assertEqual(len(parsed.meta_property["og:image"]), 1)
        self.assertNotIn("twitter:image", parsed.meta_name)

        og_desc = parsed.meta_property["og:description"][0]
        self.assertIn("Questioner: Is Hoid\u2019s story & \u201cplan\u201d connected?", og_desc)
        self.assertIn("Brandon Sanderson: Yes, very much so.", og_desc)
        self.assertIn("RAFO on the details.", og_desc)
        self.assertIn("Footnote: Recorded during the signing line.", og_desc)
        self.assertNotIn("PENDING REVIEW", og_desc)
        self.assertNotIn("paraphrased", og_desc)

        # Fallback link goes straight to the event anchor, never back to /entry/<id>/.
        self.assertEqual(parsed.body_anchors, [self.expected_target])

        # Validate Discord Component Embed payload.
        self.assertTrue(parsed.component_script_in_head)
        self.assertEqual(parsed.component_script_type, "application/json")
        raw_json = parsed.component_script_raw
        self.assertIsNotNone(raw_json)
        self.assertLessEqual(len(raw_json.encode("utf-8")), DISCORD_COMPONENT_EMBED_MAX_BYTES)
        # Compact UTF-8 output (not ASCII-escaped or pretty-printed) maximizes Discord's 3,000-byte budget.
        self.assertIn('{"component":{"type":17,', raw_json)
        self.assertIn("·", raw_json)
        self.assertNotIn("\\u00b7", raw_json.lower())
        self.assertNotIn("<", raw_json)
        self.assertNotIn(">", raw_json)
        self.assertNotIn("&", raw_json)

        payload = json.loads(raw_json)
        self.assertEqual(list(payload.keys()), ["component"])
        container = payload["component"]
        self.assertEqual(container["type"], DiscordComponentType.CONTAINER)
        self.assertEqual(container["accent_color"], 0x003A52)
        self.assertLessEqual(_count_components(container), 40)

        section, separator, body = container["components"]
        self.assertEqual(section["type"], DiscordComponentType.SECTION)
        self.assertEqual(len(section["components"]), 1)
        header_content = section["components"][0]["content"]
        self.assertIn("-# Arcanum", header_content)
        self.assertIn(f"### [Dragonsteel Nexus 2024]({expected_entry_url})", header_content)
        self.assertIn("-# Dec. 6, 2024 · Salt Lake City, UT", header_content)
        self.assertEqual(section["accessory"]["type"], DiscordComponentType.THUMBNAIL)
        self.assertEqual(
            section["accessory"]["media"]["url"],
            parsed.meta_property["og:image"][0],
        )

        self.assertEqual(
            separator,
            {
                "type": DiscordComponentType.SEPARATOR,
                "divider": True,
                "spacing": DiscordSeparatorSpacing.SMALL,
            },
        )
        self.assertEqual(body["type"], DiscordComponentType.TEXT_DISPLAY)
        self.assertIn("**Questioner**\nIs Hoid\u2019s story \\& \u201cplan\u201d connected?", body["content"])
        self.assertIn(
            "**Brandon Sanderson**\nYes, *very* much so.\n\n**RAFO** on the details.",
            body["content"],
        )
        self.assertIn("-# Footnote: Recorded during the *signing* line.", body["content"])

    def test_other_preview_bot_and_no_trailing_slash_redirect(self):
        resp = self.client.get(
            f"/entry/{self.entry.id}",
            HTTP_USER_AGENT="Slackbot-LinkExpanding 1.0",
            follow=True,
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.redirect_chain, [(self.entry_path, 301)])
        parsed = _parse_preview_html(resp.content)
        self.assertEqual(parsed.meta_property["og:site_name"], ["Arcanum"])

    def test_status_markers_and_bracketed_event_name(self):
        self.event.name = "Q&A [Spoiler] *Session*"
        self.event.review_state = Event.REVIEW_PENDING
        self.event.save()
        self.version.paraphrased = True
        self.version.save()

        resp = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        self.assertEqual(resp.status_code, 200)
        parsed = _parse_preview_html(resp.content)

        og_desc = parsed.meta_property["og:description"][0]
        self.assertTrue(og_desc.startswith("[PENDING REVIEW] (paraphrased)\n"))

        payload = json.loads(parsed.component_script_raw)
        header = payload["component"]["components"][0]["components"][0]["content"]
        self.assertIn(r"### [Q\&A \[Spoiler\] \*Session\*](", header)
        self.assertIn("[PENDING REVIEW]", header)
        self.assertIn("(paraphrased)", header)

    def test_script_breakout_characters_are_escaped_in_component_embed(self):
        EntryLine.objects.filter(entry_version=self.version, order=0).update(
            text="<p>Before &lt;/script&gt;&lt;script&gt;alert(1)&lt;/script&gt; &amp; after</p>"
        )
        resp = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        self.assertEqual(resp.status_code, 200)
        raw_html = resp.content.decode("utf-8")
        self.assertNotIn("<script>alert(1)</script>", raw_html)

        parsed = _parse_preview_html(resp.content)
        raw_json = parsed.component_script_raw
        self.assertNotIn("<", raw_json)
        self.assertNotIn(">", raw_json)
        self.assertNotIn("&", raw_json)
        self.assertIn("\\u003C", raw_json)
        self.assertIn("\\u003E", raw_json)
        self.assertIn("\\u0026", raw_json)
        payload = json.loads(raw_json)
        body_content = payload["component"]["components"][2]["content"]
        self.assertIn(r"\</script\>\<script\>alert(1)\</script\> \& after", body_content)

    def test_long_entry_truncation_respects_escaped_byte_and_line_limits(self):
        # Mix of 6-byte escaped characters (<, >, &), multi-byte Unicode, and open formatting.
        heavy = "<em>" + ("A &lt; B &amp; C &gt; D — Łódź " * 300) + "</em>"
        EntryLineFactory(
            entry_version=self.version,
            order=2,
            speaker="Brandon Sanderson",
            text=f"<p>{heavy}</p>",
        )
        resp = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        self.assertEqual(resp.status_code, 200)
        parsed = _parse_preview_html(resp.content)

        og_desc = parsed.meta_property["og:description"][0]
        self.assertLessEqual(len(og_desc.encode("utf-8")), OG_DESCRIPTION_MAX_BYTES)
        self.assertLessEqual(len(og_desc.split("\n")), OG_DESCRIPTION_MAX_LINES)
        self.assertTrue(og_desc.endswith("…"))

        raw_json = parsed.component_script_raw
        self.assertLessEqual(len(raw_json.encode("utf-8")), DISCORD_COMPONENT_EMBED_MAX_BYTES)
        payload = json.loads(raw_json)
        body_content = payload["component"]["components"][2]["content"]
        self.assertIn("Read full entry", body_content)
        # Italic span cut by truncation is closed before the ellipsis.
        self.assertIn("*…\n\n-# [Read full entry](", body_content)

    def test_truncation_keeps_links_valid_handles_spaceless_text_and_tiny_budget(self):
        entry_url = f"https://wob.coppermind.net/entry/{self.entry.id}/"
        self.version.lines.all().delete()
        self.version.note = ""
        self.version.save()
        filler = "word " * 80
        line = EntryLineFactory(
            entry_version=self.version,
            order=0,
            speaker="Brandon",
            text=(
                f"<p>{filler}"
                '<a href="https://coppermind.net/wiki/Very_Long_Article_Name_For_Testing_Truncation">'
                "click here</a></p>"
            ),
        )
        image = PreviewImage(
            url="https://wob.coppermind.net/collected-statics/palanaeum/img/favicon180.png",
            width=180,
            height=180,
            alt="Arcanum",
        )
        full_script = build_discord_component_embed_script(
            site_name="Arcanum",
            event=self.event,
            version=self.version,
            lines=[line],
            date_str="Dec. 6, 2024",
            entry_url=entry_url,
            theme_color="#003A52",
            image=image,
        )
        full = _parse_preview_html(f"<head>{full_script}</head>".encode("utf-8")).component_script_raw
        # Across tight budgets around the link, any included link must be complete and closed
        # (never sliced mid-URL); tighter budgets drop the link cleanly.
        saw_link_dropped = False
        for delta in range(1, 160, 5):
            budget = len(full.encode("utf-8")) - delta
            script_html = build_discord_component_embed_script(
                site_name="Arcanum",
                event=self.event,
                version=self.version,
                lines=[line],
                date_str="Dec. 6, 2024",
                entry_url=entry_url,
                theme_color="#003A52",
                image=image,
                max_bytes=budget,
            )
            self.assertIsNotNone(script_html)
            raw = _parse_preview_html(
                f"<head>{script_html}</head>".encode("utf-8")
            ).component_script_raw
            self.assertLessEqual(len(raw.encode("utf-8")), budget)
            body = json.loads(raw)["component"]["components"][2]["content"]
            prefix = body.split("…\n\n-# [Read full entry]")[0]
            if "](https://coppermind.net" in prefix:
                self.assertIn(
                    "](https://coppermind.net/wiki/Very_Long_Article_Name_For_Testing_Truncation)",
                    prefix,
                )
            else:
                saw_link_dropped = True
        self.assertTrue(saw_link_dropped)

        # Single spaceless word exceeding the budget falls back cleanly to char truncation.
        spaceless = EntryLineFactory(
            entry_version=self.version,
            order=1,
            speaker="Brandon",
            text=f"<p><em>{'x' * 4000}</em></p>",
        )
        spaceless_script = build_discord_component_embed_script(
            site_name="Arcanum",
            event=self.event,
            version=self.version,
            lines=[spaceless],
            date_str="Dec. 6, 2024",
            entry_url=entry_url,
            theme_color="#003A52",
            image=image,
        )
        self.assertIsNotNone(spaceless_script)
        spaceless_raw = _parse_preview_html(
            f"<head>{spaceless_script}</head>".encode("utf-8")
        ).component_script_raw
        self.assertLessEqual(len(spaceless_raw.encode("utf-8")), DISCORD_COMPONENT_EMBED_MAX_BYTES)
        spaceless_body = json.loads(spaceless_raw)["component"]["components"][2]["content"]
        self.assertIn("*…\n\n-# [Read full entry](", spaceless_body)

        # Impossible budget returns None so the template falls back cleanly to OG.
        self.assertIsNone(
            build_discord_component_embed_script(
                site_name="Arcanum",
                event=self.event,
                version=self.version,
                lines=[line],
                date_str="Dec. 6, 2024",
                entry_url=entry_url,
                theme_color="#003A52",
                image=image,
                max_bytes=50,
            )
        )

    def test_site_name_capped_at_discord_limit(self):
        set_config("page_title", "A" * 400)
        resp = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        self.assertEqual(resp.status_code, 200)
        parsed = _parse_preview_html(resp.content)
        self.assertEqual(len(parsed.meta_property["og:site_name"][0]), 256)

    def test_default_logo_uses_favicon200_when_configured_else_favicon180(self):
        # Unconfigured favicon200 falls back to existing favicon180.png (not missing favicon200.png).
        resp = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        parsed = _parse_preview_html(resp.content)
        self.assertIn("palanaeum/img/favicon180.png", parsed.meta_property["og:image"][0])
        self.assertEqual(parsed.meta_property["og:image:width"], ["180"])
        self.assertEqual(parsed.meta_property["og:image:height"], ["180"])

        # Configured favicon200 is used when uploaded.
        set_config_file("favicon200", _make_image_upload("arcanum200.png", (200, 200)))
        resp2 = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        parsed2 = _parse_preview_html(resp2.content)
        self.assertIn("/media/config/arcanum200.png", parsed2.meta_property["og:image"][0])
        self.assertEqual(parsed2.meta_property["og:image:width"], ["200"])
        self.assertEqual(parsed2.meta_property["og:image:height"], ["200"])

    def test_snippet_uses_theme_audio_icon_and_ignores_hidden_unapproved_or_muted(self):
        public_audio = AudioSourceFactory(event=self.event, is_visible=True, is_approved=True)
        hidden_audio = AudioSourceFactory(event=self.event, is_visible=False, is_approved=True)
        unapp_audio = AudioSourceFactory(event=self.event, is_visible=True, is_approved=False)

        # None of these should trigger the audio icon.
        SnippetFactory(source=public_audio, entry=self.entry, is_visible=False, is_approved=True)
        SnippetFactory(source=public_audio, entry=self.entry, is_visible=True, is_approved=False)
        SnippetFactory(source=public_audio, entry=self.entry, is_visible=True, is_approved=True, muted=True)
        SnippetFactory(source=hidden_audio, entry=self.entry, is_visible=True, is_approved=True)
        SnippetFactory(source=unapp_audio, entry=self.entry, is_visible=True, is_approved=True)

        resp = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        parsed = _parse_preview_html(resp.content)
        self.assertIn("favicon180.png", parsed.meta_property["og:image"][0])

        # Adding a public, non-muted snippet switches to the theme-matched speaker PNG.
        SnippetFactory(source=public_audio, entry=self.entry, is_visible=True, is_approved=True, muted=False)
        for style, expected_hex in THEME_COLORS.items():
            with override_settings(PALANAEUM_STYLE=style):
                resp = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
                parsed = _parse_preview_html(resp.content)
                self.assertIn(
                    f"palanaeum/img/audio_preview_{style}.png",
                    parsed.meta_property["og:image"][0],
                )
                self.assertEqual(parsed.meta_property["og:image:width"], ["200"])
                self.assertEqual(parsed.meta_property["og:image:height"], ["200"])
                self.assertEqual(parsed.meta_name["theme-color"], [expected_hex])
                payload = json.loads(parsed.component_script_raw)
                self.assertEqual(
                    payload["component"]["accent_color"],
                    int(expected_hex.lstrip("#"), 16),
                )

    def test_image_source_resized_and_takes_priority_over_snippet(self):
        audio = AudioSourceFactory(event=self.event, is_visible=True, is_approved=True)
        SnippetFactory(source=audio, entry=self.entry, is_visible=True, is_approved=True)

        # Hidden and unapproved images must be ignored (snippet icon still wins).
        ImageSourceFactory(
            event=self.event,
            entry=self.entry,
            name="01-hidden",
            is_visible=False,
            is_approved=True,
        )
        ImageSourceFactory(
            event=self.event,
            entry=self.entry,
            name="02-unapproved",
            is_visible=True,
            is_approved=False,
        )
        resp = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        parsed = _parse_preview_html(resp.content)
        self.assertIn("audio_preview_", parsed.meta_property["og:image"][0])

        # Visible, approved 1000x800 image is resized to 400x320 and beats the snippet icon.
        ImageSourceFactory(
            event=self.event,
            entry=self.entry,
            name="Signed title page",
            file=_make_image_upload("signing.png", (1000, 800)),
            is_visible=True,
            is_approved=True,
        )
        resp2 = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        self.assertEqual(resp2.status_code, 200)
        parsed2 = _parse_preview_html(resp2.content)
        img_url = parsed2.meta_property["og:image"][0]
        self.assertIn("/media/cache/", img_url)
        self.assertEqual(parsed2.meta_property["og:image:width"], ["400"])
        self.assertEqual(parsed2.meta_property["og:image:height"], ["320"])
        self.assertEqual(parsed2.meta_property["og:image:alt"], ["Signed title page"])
        self.assertEqual(parsed2.meta_name["twitter:card"], ["summary"])

        payload = json.loads(parsed2.component_script_raw)
        thumb = payload["component"]["components"][0]["accessory"]
        self.assertEqual(thumb["media"]["url"], img_url)
        self.assertEqual(thumb["description"], "Signed title page")

    def test_image_source_missing_file_and_thumbnail_error_fallback(self):
        missing = ImageSourceFactory(
            event=self.event,
            entry=self.entry,
            name="01-missing",
            file=_make_image_upload("missing.png", (100, 100)),
            is_visible=True,
            is_approved=True,
        )
        os.unlink(missing.file.path)

        # Missing file does not 500 and falls back to default logo.
        with self.assertLogs("palanaeum.previews", level="WARNING"):
            resp = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        self.assertEqual(resp.status_code, 200)
        parsed = _parse_preview_html(resp.content)
        self.assertIn("favicon180.png", parsed.meta_property["og:image"][0])

        # Existing file when sorl raises (e.g. transient KV store error) falls back to raw file URL.
        valid = ImageSourceFactory(
            event=self.event,
            entry=self.entry,
            name="02-valid",
            file=_make_image_upload("valid.png", (300, 200)),
            is_visible=True,
            is_approved=True,
        )
        with mock.patch("palanaeum.previews.get_thumbnail", side_effect=RuntimeError("redis down")):
            with self.assertLogs("palanaeum.previews", level="WARNING"):
                resp2 = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        self.assertEqual(resp2.status_code, 200)
        parsed2 = _parse_preview_html(resp2.content)
        self.assertTrue(parsed2.meta_property["og:image"][0].endswith(valid.file.url))
        self.assertNotIn("og:image:width", parsed2.meta_property)

    def test_unsupported_image_extension_converted_to_png(self):
        ImageSourceFactory(
            event=self.event,
            entry=self.entry,
            name="Bitmap scan",
            file=_make_image_upload("scan.bmp", (200, 100), fmt="BMP"),
            is_visible=True,
            is_approved=True,
        )
        resp = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        self.assertEqual(resp.status_code, 200)
        parsed = _parse_preview_html(resp.content)
        self.assertTrue(parsed.meta_property["og:image"][0].endswith(".png"))

    def test_visibility_and_approval_enforced_for_preview_bots(self):
        self.assertEqual(
            self.client.get("/entry/999999/", HTTP_USER_AGENT=DISCORD_UA).status_code,
            404,
        )

        # Hidden entry, unapproved entry, hidden event, unapproved event, versionless, unapproved-only version
        hidden_entry = EntryFactory(event=self.event, is_visible=False, is_approved=True)
        EntryLineFactory(
            entry_version=EntryVersionFactory(entry=hidden_entry, is_approved=True),
            text="SECRET_HIDDEN_ENTRY",
        )

        unapp_entry = EntryFactory(event=self.event, is_visible=True, is_approved=False)
        EntryLineFactory(
            entry_version=EntryVersionFactory(entry=unapp_entry, is_approved=False),
            text="SECRET_UNAPP_ENTRY",
        )

        hidden_event = EventFactory(is_visible=False, is_approved=True)
        entry_in_hidden_event = EntryFactory(event=hidden_event, is_visible=True, is_approved=True)
        EntryLineFactory(
            entry_version=EntryVersionFactory(entry=entry_in_hidden_event, is_approved=True),
            text="SECRET_HIDDEN_EVENT",
        )

        unapp_event = EventFactory(is_visible=True, is_approved=False)
        entry_in_unapp_event = EntryFactory(event=unapp_event, is_visible=True, is_approved=True)
        EntryLineFactory(
            entry_version=EntryVersionFactory(entry=entry_in_unapp_event, is_approved=True),
            text="SECRET_UNAPP_EVENT",
        )

        versionless = EntryFactory(event=self.event, is_visible=True, is_approved=True)

        only_unapp_version = EntryFactory(event=self.event, is_visible=True, is_approved=True)
        EntryLineFactory(
            entry_version=EntryVersionFactory(entry=only_unapp_version, is_approved=False),
            text="SECRET_UNAPP_VERSION",
        )

        for blocked in (
            hidden_entry,
            unapp_entry,
            entry_in_hidden_event,
            entry_in_unapp_event,
            versionless,
            only_unapp_version,
        ):
            resp = self.client.get(f"/entry/{blocked.id}/", HTTP_USER_AGENT=DISCORD_UA)
            self.assertEqual(resp.status_code, 403, blocked.id)
            self.assertNotIn("SECRET_", resp.content.decode("utf-8"))
            self.assertIn("User-Agent", resp.get("Vary", ""))
            self.assertIn("private", resp.get("Cache-Control", ""))

        # Even a logged-in staff user with Discordbot UA gets 403 for hidden entries,
        # while a normal browser still gets the 302 redirect.
        staff = StaffUserFactory()
        UserSettingsFactory(user=staff)
        self.client.force_login(staff)
        self.assertEqual(
            self.client.get(f"/entry/{hidden_entry.id}/", HTTP_USER_AGENT=DISCORD_UA).status_code,
            403,
        )
        self.assertEqual(
            self.client.get(f"/entry/{hidden_entry.id}/", HTTP_USER_AGENT=CHROME_UA).status_code,
            302,
        )

        # Orphan entry with event=None returns 404.
        orphan = EntryFactory(event=self.event)
        Entry.objects.filter(pk=orphan.pk).update(event=None)
        self.assertEqual(
            self.client.get(f"/entry/{orphan.id}/", HTTP_USER_AGENT=DISCORD_UA).status_code,
            404,
        )

    def test_pending_edit_suggestion_never_leaks_even_when_approved_version_is_empty(self):
        # Approved entry with newer unapproved suggestion.
        self.version.date = timezone.now() - timedelta(minutes=10)
        self.version.save()
        suggestion = EntryVersionFactory(
            entry=self.entry,
            is_approved=False,
            date=timezone.now(),
            note="SECRET_SUGGESTION_NOTE",
        )
        EntryLineFactory(entry_version=suggestion, text="SECRET_SUGGESTION_TEXT")

        resp = self.client.get(self.entry_path, HTTP_USER_AGENT=DISCORD_UA)
        self.assertEqual(resp.status_code, 200)
        body = resp.content.decode("utf-8")
        self.assertNotIn("SECRET_SUGGESTION", body)
        self.assertIn("RAFO", body)

        # Approved version with 0 lines + newer unapproved version with lines:
        # must NOT fall back to Entry.lines -> self.versions.last(), and must omit empty body.
        empty_entry = EntryFactory(event=self.event, is_visible=True, is_approved=True)
        EntryVersionFactory(
            entry=empty_entry,
            is_approved=True,
            date=timezone.now() - timedelta(minutes=10),
            entry_date=date(2024, 12, 6),
            note="",
        )
        unapp_v = EntryVersionFactory(entry=empty_entry, is_approved=False, date=timezone.now())
        EntryLineFactory(entry_version=unapp_v, text="SECRET_EMPTY_FALLBACK")

        resp2 = self.client.get(f"/entry/{empty_entry.id}/", HTTP_USER_AGENT=DISCORD_UA)
        self.assertEqual(resp2.status_code, 200)
        self.assertNotIn("SECRET_EMPTY_FALLBACK", resp2.content.decode("utf-8"))
        parsed2 = _parse_preview_html(resp2.content)
        self.assertEqual(
            parsed2.meta_property["og:description"],
            ["Dec. 6, 2024, Salt Lake City, UT"],
        )
        payload2 = json.loads(parsed2.component_script_raw)
        # Only the header Section, no Separator or empty Text Display.
        self.assertEqual(len(payload2["component"]["components"]), 1)

    def test_share_button_uses_entry_url_while_other_entry_links_stay_event_anchors(self):
        EntrySearchVector(entry=self.entry).update()
        owner = UserFactory()
        UserSettingsFactory(user=owner)
        collection = UsersEntryCollectionFactory(user=owner, public=True)
        collection.entries.add(self.entry)

        expected_share = f'<a href="{self.entry_path}" class="optionelement faded share-btn">'
        legacy_anchor = f'{reverse("view_event_no_title", args=(self.event.id,))}#e{self.entry.id}'

        for page_url in (
            f"/events/{self.event.id}-{slugify(self.event.name)}/",
            "/recent/",
            "/adv_search/?query=Hoid",
            f"/collections/{collection.id}/",
        ):
            resp = self.client.get(page_url)
            self.assertEqual(resp.status_code, 200, page_url)
            html = resp.content.decode("utf-8")
            self.assertIn(expected_share, html, page_url)
            self.assertIn(f'href="{legacy_anchor}"', html, page_url)

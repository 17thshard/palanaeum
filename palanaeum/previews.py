"""
Link-preview metadata (Open Graph + Discord Component Embeds) for entries.

Used by ``views.view_entry`` when a known link-preview crawler (such as
``Discordbot``) fetches ``/entry/<entry_id>/`` instead of a regular browser.
"""

from dataclasses import dataclass
from enum import IntEnum
import logging
from pathlib import PurePosixPath
import re
from urllib.parse import urlparse

from django.apps import apps
from django.conf import settings
from django.core.serializers.json import DjangoJSONEncoder
from django.http import HttpRequest
from django.templatetags.static import static
from django.utils.formats import date_format
from django.utils.html import json_script
from django.utils.safestring import SafeString
from django.utils.text import Truncator
from markdownify import ASTERISK, ATX, MarkdownConverter, chomp
from sorl.thumbnail import get_thumbnail

from palanaeum.configuration import get_config
from palanaeum.models import Entry, EntryVersion, Event, ImageSource, Snippet

logger = logging.getLogger("palanaeum.previews")

# Matches the <meta name="theme-color"> values in base_layout.html.
THEME_COLORS = {
    "blue": "#003A52",
    "green": "#00473F",
    "pink": "#ff5cc3",
}

# Case-insensitive User-Agent substrings for link-preview unfurlers.
# Search engine crawlers are intentionally excluded so they follow the 302
# redirect to the canonical event page.
PREVIEW_BOT_USER_AGENT_TOKENS = (
    "discordbot",
    "slackbot",
    "telegrambot",
    "twitterbot",
    "bluesky",
    "cardyb",
    "mastodon",
    "redditbot",
    "whatsapp",
    "facebookexternalhit",
    "facebot",
    "linkedinbot",
)


class DiscordComponentType(IntEnum):
    """
    Discord Message Component ``type`` IDs used in Link Preview Component Embeds.

    Sources:
    - Component types reference:
      https://docs.discord.com/developers/components/reference#component-object-component-types
    - Compatible subset for Link Preview Component Embeds:
      https://docs.discord.com/developers/link-previews/component-embeds
    """

    SECTION = 9
    TEXT_DISPLAY = 10
    THUMBNAIL = 11
    SEPARATOR = 14
    CONTAINER = 17


class DiscordSeparatorSpacing(IntEnum):
    """
    Discord Separator component ``spacing`` values.

    Source:
    - https://docs.discord.com/developers/components/reference#separator-separator-structure
    """

    SMALL = 1
    LARGE = 2


# Discord Link Previews limits (https://docs.discord.com/developers/link-previews/overview).
DISCORD_COMPONENT_EMBED_SCRIPT_ID = "discord:component-embed"
DISCORD_COMPONENT_EMBED_MAX_BYTES = 3000
DISCORD_MAX_URL_LENGTH = 2048
DISCORD_MAX_SITE_NAME_LENGTH = 256
DISCORD_MAX_IMAGE_ALT_LENGTH = 4096
DISCORD_MAX_THUMBNAIL_DESC_LENGTH = 200  # Spec allows 1024; kept concise for byte budget.
OG_DESCRIPTION_MAX_BYTES = 350
OG_DESCRIPTION_MAX_LINES = 20
HEADER_LOCATION_MAX_CHARS = 80

PREVIEW_THUMBNAIL_GEOMETRY = "400x400"
SUPPORTED_IMAGE_EXTENSIONS = frozenset({".png", ".jpg", ".jpeg", ".gif", ".webp", ".avif"})

_COMPONENT_EMBED_WRAPPER_BYTES = len(
    f'<script id="{DISCORD_COMPONENT_EMBED_SCRIPT_ID}" type="application/json"></script>'.encode(
        "utf-8"
    )
)
_WHITESPACE_RE = re.compile(r"[ \t\n]+")


class _CompactJSONEncoder(DjangoJSONEncoder):
    """Compact UTF-8 JSON encoder for fitting within Discord's 3,000-byte payload cap."""

    def __init__(self, *args, **kwargs):
        kwargs["ensure_ascii"] = False
        kwargs["separators"] = (",", ":")
        super().__init__(*args, **kwargs)


@dataclass(frozen=True)
class PreviewImage:
    url: str
    width: int | None
    height: int | None
    alt: str


@dataclass(frozen=True)
class _EntryBlock:
    """Single entry line or footnote block rendered to Discord Markdown."""

    speaker_md: str
    html: str
    is_note: bool = False

    def render(self, html_override: str | None = None) -> str:
        source_html = self.html if html_override is None else html_override
        body_md = html_to_discord_markdown(source_html)
        if self.is_note:
            note_lines = [ln for ln in body_md.split("\n") if ln.strip()]
            if not note_lines:
                return ""
            formatted = [f"-# Footnote: {note_lines[0]}"]
            formatted.extend(f"-# {ln}" for ln in note_lines[1:])
            return "\n".join(formatted)
        if self.speaker_md and body_md:
            return f"**{self.speaker_md}**\n{body_md}"
        if body_md:
            return body_md
        if self.speaker_md and html_override is None:
            return f"**{self.speaker_md}**"
        return ""


def is_preview_bot(user_agent: str | None) -> bool:
    """Return True if ``user_agent`` belongs to a known link-preview crawler."""
    if not user_agent:
        return False
    lowered = user_agent.lower()
    return any(token in lowered for token in PREVIEW_BOT_USER_AGENT_TOKENS)


def is_entry_publicly_visible(entry: Entry) -> bool:
    """
    Return True only when both the entry and its parent event are publicly
    visible and approved. Never trusts request.user because User-Agent is
    trivially spoofable and previews represent public content.
    """
    event = entry.event
    return bool(
        event is not None
        and entry.is_visible
        and entry.is_approved
        and event.is_visible
        and event.is_approved
    )


def get_latest_approved_version(entry: Entry) -> EntryVersion | None:
    """
    Return the newest approved EntryVersion for ``entry``, matching the
    ordering used by ``Entry.prefetch_entries`` and ``NewestEntryVersionManager``.
    """
    return (
        EntryVersion.objects.filter(entry=entry, is_approved=True)
        .order_by("-date", "id")
        .first()
    )


def _is_safe_http_url(url: str) -> bool:
    if not url or len(url) > DISCORD_MAX_URL_LENGTH:
        return False
    if any(ch in url for ch in ("\r", "\n", "\t")):
        return False
    try:
        parsed = urlparse(url)
    except ValueError:
        return False
    return parsed.scheme in ("http", "https") and bool(parsed.netloc)


class _DiscordMarkdownConverter(MarkdownConverter):
    """``markdownify`` converter configured for Discord's Markdown subset."""

    class Options(MarkdownConverter.DefaultOptions):
        autolinks = False
        bullets = "-"
        escape_asterisks = True
        escape_underscores = True
        escape_misc = True
        heading_style = ATX
        strong_em_symbol = ASTERISK

    def convert_a(self, el, text, parent_tags):
        if "_noformat" in parent_tags:
            return text
        prefix, suffix, label = chomp(text)
        if not label:
            return ""
        href = (el.get("href") or "").strip()
        if not _is_safe_http_url(href):
            return text
        safe_href = href.replace(" ", "%20").replace("(", "%28").replace(")", "%29")
        if len(safe_href) > DISCORD_MAX_URL_LENGTH:
            return text
        return f"{prefix}[{label.replace(chr(10), ' ')}]({safe_href}){suffix}"

    def convert_br(self, el, text, parent_tags):
        if "_inline" in parent_tags:
            return text + " " if text else " "
        return "\n" + text


_DISCORD_MARKDOWN_CONVERTER = _DiscordMarkdownConverter()
_PLAIN_TEXT_CONVERTER = MarkdownConverter(
    convert=["[document]", "p", "div", "br", "ul", "ol", "li"],
    bullets="-",
    escape_asterisks=False,
    escape_underscores=False,
    escape_misc=False,
)


def _escape_markdown(text: str) -> str:
    """Escape plain text for Discord Markdown via ``markdownify``'s escaper."""
    return _DISCORD_MARKDOWN_CONVERTER.escape(text, set())


def _normalize_lines(text: str, *, allow_blank_lines: bool) -> str:
    """
    Clean up whitespace produced by HTML conversion: replace non-breaking
    spaces with regular spaces, collapse runs of horizontal whitespace on each
    line (preserving leading indentation on nested Markdown list items), strip
    trailing spaces, and collapse excess blank lines.

    When ``allow_blank_lines`` is True (Discord Markdown), consecutive blank
    lines are collapsed to a single blank line; when False (Open Graph plain
    text), blank lines are removed so more content fits within Discord's
    20-line description limit.
    """
    text = text.replace("\xa0", " ").replace("\r\n", "\n").replace("\r", "\n")
    lines = []
    for raw_line in text.split("\n"):
        stripped_right = raw_line.rstrip(" \t")
        if allow_blank_lines and re.match(r"^ +(?:-|\d+\.) ", stripped_right):
            leading = len(stripped_right) - len(stripped_right.lstrip(" "))
            rest = re.sub(r"[ \t]+", " ", stripped_right[leading:])
            lines.append((" " * leading) + rest)
        else:
            lines.append(re.sub(r"[ \t]+", " ", stripped_right.strip(" \t")))
    joined = "\n".join(lines)
    if allow_blank_lines:
        joined = re.sub(r"\n{3,}", "\n\n", joined)
    else:
        joined = re.sub(r"\n{2,}", "\n", joined)
    return joined.strip()


def html_to_plain_text(fragment: str) -> str:
    """Convert an HTML fragment into clean, unescaped plain text."""
    if not fragment:
        return ""
    return _normalize_lines(_PLAIN_TEXT_CONVERTER.convert(fragment), allow_blank_lines=False)


def html_to_discord_markdown(fragment: str) -> str:
    """Convert an HTML fragment into Discord Markdown."""
    if not fragment:
        return ""
    return _normalize_lines(_DISCORD_MARKDOWN_CONVERTER.convert(fragment), allow_blank_lines=True)


def truncate_utf8(text: str, max_bytes: int, *, max_lines: int | None = None) -> str:
    """
    Truncate ``text`` so it fits within ``max_bytes`` UTF-8 bytes (and optional
    ``max_lines`` lines), snapping to a nearby whitespace boundary when cut.
    """
    truncated = False
    if max_lines is not None:
        lines = text.split("\n")
        if len(lines) > max_lines:
            text = "\n".join(lines[:max_lines]).rstrip()
            truncated = True

    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes and not truncated:
        return text

    ellipsis = "…"
    ellipsis_bytes = len(ellipsis.encode("utf-8"))
    if max_bytes <= ellipsis_bytes:
        return ellipsis.encode("utf-8")[:max_bytes].decode("utf-8", errors="ignore")

    budget = max_bytes - ellipsis_bytes
    if len(encoded) > budget:
        candidate = encoded[:budget].decode("utf-8", errors="ignore")
        # Snap back to a nearby whitespace boundary to avoid chopping mid-word.
        search_from = max(0, len(candidate) - 40)
        break_pos = max(candidate.rfind(" ", search_from), candidate.rfind("\n", search_from))
        if break_pos > 0:
            candidate = candidate[:break_pos]
    else:
        candidate = text

    return candidate.rstrip() + ellipsis


def _render_component_embed_script(payload: dict) -> tuple[SafeString, int]:
    """
    Serialize ``payload`` into a safe inline ``<script>`` tag using Django's
    ``json_script`` and return ``(script_html, json_payload_byte_length)``.
    """
    script_html = json_script(
        payload,
        element_id=DISCORD_COMPONENT_EMBED_SCRIPT_ID,
        encoder=_CompactJSONEncoder,
    )
    json_bytes = len(script_html.encode("utf-8")) - _COMPONENT_EMBED_WRAPPER_BYTES
    return script_html, json_bytes


def _status_markers(event: Event, version: EntryVersion) -> list[str]:
    markers = []
    if event.review_state == Event.REVIEW_PENDING:
        markers.append("[PENDING REVIEW]")
    if version.paraphrased:
        markers.append("(paraphrased)")
    return markers


def _format_plain_description(
    event: Event,
    version: EntryVersion,
    lines: list,
    date_str: str,
) -> str:
    parts = []
    markers = _status_markers(event, version)
    if markers:
        parts.append(" ".join(markers))

    for line in lines:
        speaker = html_to_plain_text(line.speaker).replace("\n", " ").strip()
        text = html_to_plain_text(line.text)
        if speaker and text:
            parts.append(f"{speaker}: {text}")
        elif text:
            parts.append(text)
        elif speaker:
            parts.append(speaker)

    note = html_to_plain_text(version.note)
    if note:
        parts.append(f"Footnote: {note}")

    if not parts:
        fallback = [item for item in (date_str, event.location.strip()) if item]
        parts.extend([", ".join(fallback)] if fallback else [])

    if not parts:
        return ""
    return truncate_utf8(
        "\n".join(parts),
        OG_DESCRIPTION_MAX_BYTES,
        max_lines=OG_DESCRIPTION_MAX_LINES,
    )


def _collect_entry_blocks(version: EntryVersion, lines: list) -> list[_EntryBlock]:
    blocks = []
    for line in lines:
        speaker_plain = html_to_plain_text(line.speaker).replace("\n", " ").strip()
        speaker_md = _escape_markdown(speaker_plain) if speaker_plain else ""
        if speaker_md or line.text:
            blocks.append(_EntryBlock(speaker_md=speaker_md, html=line.text or ""))
    if version.note:
        blocks.append(_EntryBlock(speaker_md="", html=version.note, is_note=True))
    return blocks


def _truncate_block_to_fit(
    block: _EntryBlock,
    accepted: list[str],
    suffix: str,
    max_bytes: int,
    render_script,
    *,
    allow_char_fallback: bool,
) -> SafeString | None:
    """
    Truncate ``block.html`` using Django's HTML-aware ``Truncator`` before
    converting to Markdown via ``markdownify``. Because ``Truncator`` closes
    open HTML tags automatically, the resulting Markdown stays balanced
    (no unclosed emphasis, inline code, or half-written links) while fitting
    within ``max_bytes``.
    """
    if not block.html:
        return None

    truncator = Truncator(block.html)

    def search(mode: str, upper_bound: int) -> SafeString | None:
        best_script: SafeString | None = None
        lo, hi = 1, upper_bound
        while lo <= hi:
            mid = (lo + hi) // 2
            truncated_html = getattr(truncator, mode)(mid, truncate="", html=True)
            block_md = block.render(truncated_html)
            if not block_md:
                lo = mid + 1
                continue
            candidate = "\n\n".join([*accepted, block_md]) + suffix
            script_html, json_bytes = render_script(candidate)
            if json_bytes <= max_bytes:
                best_script = script_html
                lo = mid + 1
            else:
                hi = mid - 1
        return best_script

    word_upper = len(block.html.split()) + block.html.count("<") + 1
    result = search("words", word_upper)
    if result is not None or not allow_char_fallback:
        return result
    return search("chars", len(block.html))


def _build_component_payload(
    *,
    accent_color: int,
    header_md: str,
    body_md: str,
    image: PreviewImage | None,
    include_image_desc: bool,
) -> dict:
    header_text = {"type": DiscordComponentType.TEXT_DISPLAY, "content": header_md}
    if image is not None:
        thumbnail: dict = {
            "type": DiscordComponentType.THUMBNAIL,
            "media": {"url": image.url},
        }
        if include_image_desc and image.alt:
            thumbnail["description"] = image.alt[:DISCORD_MAX_THUMBNAIL_DESC_LENGTH]
        top_component: dict = {
            "type": DiscordComponentType.SECTION,
            "components": [header_text],
            "accessory": thumbnail,
        }
    else:
        top_component = header_text

    components = [top_component]
    if body_md:
        components.append(
            {
                "type": DiscordComponentType.SEPARATOR,
                "divider": True,
                "spacing": DiscordSeparatorSpacing.SMALL,
            }
        )
        components.append({"type": DiscordComponentType.TEXT_DISPLAY, "content": body_md})

    return {
        "component": {
            "type": DiscordComponentType.CONTAINER,
            "accent_color": accent_color,
            "components": components,
        }
    }


def build_discord_component_embed_script(
    *,
    site_name: str,
    event: Event,
    version: EntryVersion,
    lines: list,
    date_str: str,
    entry_url: str,
    theme_color: str,
    image: PreviewImage | None,
    max_bytes: int = DISCORD_COMPONENT_EMBED_MAX_BYTES,
) -> SafeString | None:
    """
    Build a ``<script id="discord:component-embed" type="application/json">``
    element via ``django.utils.html.json_script`` whose inner JSON payload is
    strictly bounded to ``max_bytes`` UTF-8 bytes (counting escape sequences at
    full length).

    Returns ``None`` if even a minimal header cannot fit within ``max_bytes``
    so callers cleanly fall back to Open Graph metadata.
    """
    accent_color = int(theme_color.lstrip("#"), 16)

    safe_site = _escape_markdown(_WHITESPACE_RE.sub(" ", site_name).strip())
    clean_event = _WHITESPACE_RE.sub(" ", event.name or "").strip()
    safe_event_name = _escape_markdown(clean_event) if clean_event else f"Entry #{version.entry_id}"
    header_lines = [
        f"-# {safe_site}",
        f"### [{safe_event_name}]({entry_url})",
    ]

    meta_items = []
    if date_str:
        meta_items.append(_escape_markdown(date_str))
    location = _WHITESPACE_RE.sub(" ", event.location or "").strip()
    if location:
        if len(location) > HEADER_LOCATION_MAX_CHARS:
            location = location[: HEADER_LOCATION_MAX_CHARS - 1].rstrip() + "…"
        meta_items.append(_escape_markdown(location))
    meta_items.extend(_status_markers(event, version))
    if meta_items:
        header_lines.append("-# " + " · ".join(meta_items))

    header_md = "\n".join(header_lines)
    blocks = _collect_entry_blocks(version, lines)
    rendered_blocks = [(block, md) for block in blocks if (md := block.render())]
    full_body_md = "\n\n".join(md for _, md in rendered_blocks)
    suffix = f"…\n\n-# [Read full entry]({entry_url})"

    # Try full thumbnail metadata first, then drop description, then drop thumbnail
    # only if an unusually long image URL leaves no room for the payload.
    variants: list[tuple[PreviewImage | None, bool]] = []
    if image is not None:
        variants.append((image, True))
        if image.alt:
            variants.append((image, False))
    variants.append((None, False))

    for variant_image, include_desc in variants:
        def render_script(candidate_body: str) -> tuple[SafeString, int]:
            return _render_component_embed_script(
                _build_component_payload(
                    accent_color=accent_color,
                    header_md=header_md,
                    body_md=candidate_body,
                    image=variant_image,
                    include_image_desc=include_desc,
                )
            )

        script_html, json_bytes = render_script(full_body_md)
        if json_bytes <= max_bytes:
            return script_html

        if not rendered_blocks:
            continue

        # Ensure there is enough room for the header plus the truncation suffix.
        _, suffix_bytes = render_script(suffix)
        if suffix_bytes > max_bytes:
            continue

        accepted: list[str] = []
        for block, block_md in rendered_blocks:
            candidate = "\n\n".join([*accepted, block_md]) + suffix
            _, candidate_bytes = render_script(candidate)
            if candidate_bytes <= max_bytes:
                accepted.append(block_md)
                continue

            truncated = _truncate_block_to_fit(
                block,
                accepted,
                suffix,
                max_bytes,
                render_script,
                allow_char_fallback=not accepted,
            )
            if truncated is not None:
                return truncated
            break

        if accepted:
            script_html, json_bytes = render_script("\n\n".join(accepted) + suffix)
            if json_bytes <= max_bytes:
                return script_html

        script_html, json_bytes = render_script("")
        if json_bytes <= max_bytes:
            return script_html

    return None


def _has_public_snippet(entry: Entry) -> bool:
    return Snippet.objects.filter(
        entry=entry,
        is_visible=True,
        is_approved=True,
        muted=False,
        source__is_visible=True,
        source__is_approved=True,
        source__event__is_visible=True,
        source__event__is_approved=True,
    ).exists()


def _select_image_source_preview(
    request: HttpRequest,
    entry: Entry,
) -> PreviewImage | None:
    image_sources = ImageSource.objects.filter(
        entry=entry,
        is_visible=True,
        is_approved=True,
        event__is_visible=True,
        event__is_approved=True,
    ).order_by("name", "pk")

    for source in image_sources:
        if not source.file:
            continue
        ext = PurePosixPath(source.file.name).suffix.lower()
        thumb_kwargs = {"quality": 85}
        if ext not in SUPPORTED_IMAGE_EXTENSIONS:
            thumb_kwargs["format"] = "PNG"

        alt = (source.name or entry.event.name or "").strip()[:DISCORD_MAX_IMAGE_ALT_LENGTH]
        try:
            thumb = get_thumbnail(source.file, PREVIEW_THUMBNAIL_GEOMETRY, **thumb_kwargs)
            url = request.build_absolute_uri(thumb.url)
            if len(url) <= DISCORD_MAX_URL_LENGTH:
                return PreviewImage(url=url, width=thumb.width, height=thumb.height, alt=alt)
        except Exception:
            logger.warning(
                "Failed to build preview thumbnail for ImageSource %s (entry %s).",
                source.pk,
                entry.pk,
                exc_info=True,
            )
            try:
                exists = source.file.storage.exists(source.file.name)
            except Exception:
                exists = False
            if exists and ext in SUPPORTED_IMAGE_EXTENSIONS:
                url = request.build_absolute_uri(source.file.url)
                if len(url) <= DISCORD_MAX_URL_LENGTH:
                    return PreviewImage(url=url, width=None, height=None, alt=alt)
    return None


def select_preview_image(
    request: HttpRequest,
    entry: Entry,
    *,
    site_name: str,
    style: str,
    version_tag: str,
) -> PreviewImage | None:
    """
    Pick the preview thumbnail for ``entry`` in priority order:
    1. First publicly visible, approved ``ImageSource`` (resized via sorl-thumbnail).
    2. Theme-matched audio-speaker PNG when a visible, approved, non-muted ``Snippet`` exists.
    3. Configured ``favicon200`` site logo (falling back to ``favicon180`` when unset,
       since the repo does not ship a default ``favicon200.png``).
    """
    image = _select_image_source_preview(request, entry)
    if image is not None:
        return image

    if _has_public_snippet(entry):
        icon_path = static(f"palanaeum/img/audio_preview_{style}.png")
        url = f"{request.build_absolute_uri(icon_path)}?v={version_tag}"
        if len(url) <= DISCORD_MAX_URL_LENGTH:
            return PreviewImage(
                url=url,
                width=200,
                height=200,
                alt="Audio snippet available",
            )

    configured_200 = get_config("favicon200")
    if configured_200:
        logo_path = configured_200
        size = 200
    else:
        logo_path = get_config("favicon180") or static("palanaeum/img/favicon180.png")
        size = 180

    url = f"{request.build_absolute_uri(logo_path)}?v={version_tag}"
    if len(url) <= DISCORD_MAX_URL_LENGTH:
        return PreviewImage(
            url=url,
            width=size,
            height=size,
            alt=site_name[:DISCORD_MAX_IMAGE_ALT_LENGTH],
        )
    return None


def build_entry_preview_context(
    request: HttpRequest,
    entry: Entry,
    version: EntryVersion,
    target_url: str,
) -> dict:
    """Build template context for ``palanaeum/entry_preview.html``."""
    event = entry.event
    style = settings.PALANAEUM_STYLE if settings.PALANAEUM_STYLE in THEME_COLORS else "blue"
    theme_color = THEME_COLORS[style]
    version_tag = apps.get_app_config("palanaeum").version

    site_name = (get_config("page_title") or "Palanaeum").strip()
    site_name = site_name[:DISCORD_MAX_SITE_NAME_LENGTH] or "Palanaeum"

    entry_date = version.entry_date or event.date
    date_str = date_format(entry_date) if entry_date else ""
    clean_event_name = _WHITESPACE_RE.sub(" ", event.name or "").strip() or f"Entry #{entry.id}"
    og_title = f"{clean_event_name} ({date_str})" if date_str else clean_event_name

    entry_url = request.build_absolute_uri(entry.get_absolute_url())
    lines = list(version.lines.order_by("order"))

    og_description = _format_plain_description(event, version, lines, date_str)
    image = select_preview_image(
        request,
        entry,
        site_name=site_name,
        style=style,
        version_tag=version_tag,
    )
    component_embed_script = build_discord_component_embed_script(
        site_name=site_name,
        event=event,
        version=version,
        lines=lines,
        date_str=date_str,
        entry_url=entry_url,
        theme_color=theme_color,
        image=image,
    )

    return {
        "site_name": site_name,
        "og_title": og_title,
        "og_description": og_description,
        "entry_url": entry_url,
        "target_url": target_url,
        "theme_color": theme_color,
        "image": image,
        "component_embed_script": component_embed_script,
    }

import datetime
import json
import logging
import os
import tempfile
from urllib.parse import urlparse

from dateutil import tz
from flask import current_app, has_app_context
from google import genai

from .signboard import get_calendar_events, get_eventbrite_events

logger = logging.getLogger(__name__)

DEFAULT_FALLBACK_URL = "https://www.makeitlabs.com/event-calendar"
DEFAULT_MAX_EVENTS = 10
DEFAULT_LOOKAHEAD_DAYS = 8
DEFAULT_CACHE_FILENAME = "banner_events_cache.json"
LOCAL_TZ = tz.gettz("America/New_York")


def get_banner_cache_path():
    """Return the persistent path for the cached banner events JSON file."""
    if has_app_context() and "globalConfig" in current_app.config:
        cfg = current_app.config["globalConfig"].Config
        configured = cfg.get("Signboard", "banner_cache_file", fallback="").strip()
        if configured:
            return configured

    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(repo_root, DEFAULT_CACHE_FILENAME)


def _normalize_dt(dt):
    """Normalize a datetime to America/New_York timezone for consistent comparison."""
    if not isinstance(dt, datetime.datetime):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=LOCAL_TZ)
    return dt.astimezone(LOCAL_TZ)


def _format_banner_date(dt, now):
    """Format a datetime concisely for the banner (e.g. 'Thu 6:30p' or 'May 14 6:30p')."""
    if not dt:
        return ""
    local_dt = _normalize_dt(dt)
    local_now = _normalize_dt(now) or datetime.datetime.now(LOCAL_TZ)

    hour_min = local_dt.strftime("%I:%M").lstrip("0")
    ampm = "a" if local_dt.hour < 12 else "p"
    time_part = f"{hour_min}{ampm}"

    diff_days = (local_dt.date() - local_now.date()).days
    if 0 <= diff_days < 7:
        day_part = local_dt.strftime("%a")
    else:
        day_part = f"{local_dt.strftime('%b')} {local_dt.day}"

    return f"{day_part} {time_part}"


def _sanitize_url(url):
    """Validate URL is http(s); otherwise return the generic calendar fallback URL."""
    if not isinstance(url, str):
        return DEFAULT_FALLBACK_URL
    cleaned = url.strip()
    if not cleaned:
        return DEFAULT_FALLBACK_URL
    parsed = urlparse(cleaned)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return cleaned
    return DEFAULT_FALLBACK_URL


def _sanitize_banner_events(raw_events, max_events=DEFAULT_MAX_EVENTS):
    """Validate and normalize banner event objects into the expected public JSON schema."""
    if not isinstance(raw_events, list):
        return []

    sanitized = []
    for item in raw_events:
        if not isinstance(item, dict):
            continue
        date_str = str(item.get("date", "")).strip()[:40]
        title_str = str(item.get("title", "")).strip()[:120]
        if not date_str or not title_str:
            continue

        entry = {
            "date": date_str,
            "title": title_str,
            "url": _sanitize_url(item.get("url")),
        }
        if item.get("highlight") is True:
            entry["highlight"] = True

        sanitized.append(entry)
        if len(sanitized) >= max_events:
            break

    return sanitized


def _sort_upcoming_events(all_events, now):
    """Filter out past events and sort remaining events chronologically."""
    local_now = _normalize_dt(now) or datetime.datetime.now(LOCAL_TZ)
    upcoming = []
    for event in all_events:
        start_dt = _normalize_dt(event.get("start_dt"))
        if start_dt and start_dt < local_now:
            continue
        upcoming.append((start_dt or datetime.datetime.max.replace(tzinfo=LOCAL_TZ), event))

    upcoming.sort(key=lambda pair: pair[0])
    return [pair[1] for pair in upcoming]


def _fallback_banner_events(all_events, max_events=DEFAULT_MAX_EVENTS, now=None):
    """Deterministic fallback if AI curation is unavailable or fails."""
    local_now = _normalize_dt(now) or datetime.datetime.now(LOCAL_TZ)
    ordered = _sort_upcoming_events(all_events, local_now)

    # Prefer Eventbrite events first (public classes/events with direct links),
    # then fill with calendar events, deduplicating by lowercase title + date.
    prioritized = sorted(
        ordered,
        key=lambda e: (0 if e.get("source") == "eventbrite" else 1,
                       _normalize_dt(e.get("start_dt")) or datetime.datetime.max.replace(tzinfo=LOCAL_TZ))
    )

    seen = set()
    selected = []
    for event in prioritized:
        title = str(event.get("what", "")).strip()
        if not title:
            continue
        start_dt = _normalize_dt(event.get("start_dt"))
        dedup_key = (title.lower(), start_dt.date() if start_dt else None)
        if dedup_key in seen:
            continue
        seen.add(dedup_key)

        date_str = _format_banner_date(start_dt, local_now) or str(event.get("when", "")).strip()
        if not date_str:
            continue

        selected.append((
            start_dt or datetime.datetime.max.replace(tzinfo=LOCAL_TZ),
            {
                "date": date_str,
                "title": title,
                "url": _sanitize_url(event.get("url")),
            },
        ))
        if len(selected) >= max_events:
            break

    # Re-sort final selection chronologically
    selected.sort(key=lambda pair: pair[0])
    return _sanitize_banner_events([pair[1] for pair in selected], max_events=max_events)


def ai_curate_banner_events(all_events, max_events=DEFAULT_MAX_EVENTS, now=None):
    """Use Google AI to curate upcoming events for the main website scrolling banner."""
    if not all_events:
        return []

    local_now = _normalize_dt(now) or datetime.datetime.now(LOCAL_TZ)
    ordered_events = _sort_upcoming_events(all_events, local_now)
    if not ordered_events:
        return []

    api_key = ""
    if has_app_context() and "globalConfig" in current_app.config:
        api_key = current_app.config["globalConfig"].Config.get("GoogleAI", "token", fallback="")

    if not api_key:
        logger.warning("GoogleAI token not configured; using fallback banner curation")
        return _fallback_banner_events(ordered_events, max_events=max_events, now=local_now)

    events_text = ""
    for i, event in enumerate(ordered_events[:30], 1):
        start_dt = _normalize_dt(event.get("start_dt"))
        formatted_date = _format_banner_date(start_dt, local_now) or event.get("when", "N/A")
        events_text += f"\nEvent {i}:\n"
        events_text += f"  Title: {event.get('what', 'N/A')}\n"
        events_text += f"  DateHint: {formatted_date}\n"
        events_text += f"  WhenRaw: {event.get('when', 'N/A')}\n"
        events_text += f"  Detail: {event.get('detail', 'N/A')}\n"
        events_text += f"  Source: {event.get('source', 'N/A')}\n"
        events_text += f"  URL: {event.get('url', '')}\n"

    system = f"""
You are curating a short scrolling announcement banner for the top of the MakeIt Labs public website (makeitlabs.com).

IMPORTANT: Events come from MULTIPLE SOURCES (Google Calendar and Eventbrite). The same event often appears in both. You MUST identify and merge duplicate events before selecting, always keeping the Eventbrite URL when merging.

SELECTION RULES:
- Select up to {max_events} upcoming events, ordered chronologically (soonest first).
- Omit any events that have already happened.
- Filter OUT individual member tool reservations, private/internal committee meetings, or maintenance blocks.
- Focus on public-facing events: Open House / Tours, classes, workshops, community nights, and special events.
- Prefer a diverse, appealing mix of upcoming events (don't fill all slots with repetitive identical items if other interesting classes exist).
- Mark 1 to 2 standout public events (such as Open House Tour or flagship/special community events) with "highlight": true. Omit the "highlight" key on all other events.

FORMATTING RULES:
- "date": Short compact date/time matching the DateHint style, e.g. "Thu 6:30p", "Sat 10:00a", or "May 14 6:30p" if 7 or more days away.
- "title": Short, clean, punchy title suitable for a scrolling website ticker. Remove redundant phrases like "MakeIt Labs".
- "url": Use the Eventbrite URL if available. If the event only came from the calendar and has no URL, use "{DEFAULT_FALLBACK_URL}".

RESPONSE FORMAT:
Return ONLY a raw JSON array of objects (no markdown fences, no commentary). Each object has:
- "date": string (required)
- "title": string (required)
- "url": string (required)
- "highlight": true (optional, include ONLY for highlighted events)

Example:
[
  {{"date": "Thu 6:30p", "title": "Open House Tour", "url": "https://www.eventbrite.com/...", "highlight": true}},
  {{"date": "Sat 10:00a", "title": "Epilog Laser 101", "url": "https://www.eventbrite.com/..."}}
]
"""

    prompt = (
        f"Current local datetime is {local_now.strftime('%Y-%m-%d %H:%M %Z')}.\n"
        f"Here are the upcoming events:\n{events_text}\n\n"
        f"Select and format up to {max_events} events for the website scrolling banner."
    )

    try:
        client = genai.Client(api_key=api_key)
        response = client.models.generate_content(
            model="gemini-3.5-flash",
            config=genai.types.GenerateContentConfig(system_instruction=system),
            contents=prompt,
        )
        response_text = (response.text or "").strip()
        if response_text.startswith("```json"):
            response_text = response_text[7:]
            if response_text.endswith("```"):
                response_text = response_text[:-3]
            response_text = response_text.strip()
        elif response_text.startswith("```"):
            response_text = response_text[3:]
            if response_text.endswith("```"):
                response_text = response_text[:-3]
            response_text = response_text.strip()

        parsed = json.loads(response_text)
        curated = _sanitize_banner_events(parsed, max_events=max_events)
        if curated:
            return curated
        logger.warning("AI banner curation returned empty/invalid list; falling back")
    except Exception as exc:
        logger.error("AI banner curation failed: %s", exc)

    return _fallback_banner_events(ordered_events, max_events=max_events, now=local_now)


def write_banner_cache(events, cache_path=None):
    """Atomically write curated banner events JSON to disk."""
    target_path = cache_path or get_banner_cache_path()
    parent_dir = os.path.dirname(os.path.abspath(target_path))
    os.makedirs(parent_dir, exist_ok=True)

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent_dir,
            prefix=".banner_events_",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = tf.name
            json.dump(events, tf, indent=2)
            tf.write("\n")
            tf.flush()
            os.fsync(tf.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path and os.path.exists(tmp_path):
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        raise

    return target_path


def read_banner_cache(cache_path=None):
    """Read cached banner events JSON from disk; returns [] on cold or unreadable cache."""
    target_path = cache_path or get_banner_cache_path()
    if not os.path.exists(target_path):
        return []
    try:
        with open(target_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, list):
            return data
        logger.warning("Banner cache file did not contain a JSON list: %s", target_path)
        return []
    except Exception as exc:
        logger.warning("Failed to read banner cache %s: %s", target_path, exc)
        return []


def refresh_banner_events(days=DEFAULT_LOOKAHEAD_DAYS, max_events=DEFAULT_MAX_EVENTS, cache_path=None):
    """Fetch events, curate via AI, and atomically update the local banner cache file."""
    cal_events = get_calendar_events(days=days)
    eb_events = get_eventbrite_events(days=days)
    all_events = cal_events + eb_events

    curated = ai_curate_banner_events(all_events, max_events=max_events)
    written_path = write_banner_cache(curated, cache_path=cache_path)
    return curated, written_path

from concurrent.futures import ThreadPoolExecutor, as_completed
import datetime
import json
import logging
import os
import tempfile
from urllib.parse import urlparse

import requests
from dateutil import tz
from flask import current_app, has_app_context
from google import genai

from .signboard import get_calendar_events

logger = logging.getLogger(__name__)

DEFAULT_CACHE_FILENAME = "public_calendar_cache.json"
WEEKS_TO_SHOW = 5  # Current week + next 4 weeks
LOCAL_TZ = tz.gettz("America/New_York")
ALLOWED_CATEGORIES = {"open_house", "class", "community", "other"}


def get_public_calendar_cache_path():
    """Return the persistent path for the cached public calendar JSON file."""
    if has_app_context() and "globalConfig" in current_app.config:
        cfg = current_app.config["globalConfig"].Config
        configured = cfg.get("Signboard", "public_calendar_cache_file", fallback="").strip()
        if configured:
            return configured

    repo_root = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    return os.path.join(repo_root, DEFAULT_CACHE_FILENAME)


def _normalize_dt(dt):
    """Normalize a datetime to America/New_York timezone."""
    if not isinstance(dt, datetime.datetime):
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=LOCAL_TZ)
    return dt.astimezone(LOCAL_TZ)


def get_calendar_window(now=None, weeks=WEEKS_TO_SHOW):
    """Return (window_start, window_end) covering Sun of current week through Sat of week +(weeks-1).

    window_start is Sunday 00:00:00 local time.
    window_end is exclusive (Sunday 00:00:00 after the final Saturday).
    """
    local_now = _normalize_dt(now) or datetime.datetime.now(LOCAL_TZ)
    days_since_sunday = (local_now.weekday() + 1) % 7
    sunday_date = local_now.date() - datetime.timedelta(days=days_since_sunday)
    window_start = datetime.datetime.combine(sunday_date, datetime.time(0, 0, 0), tzinfo=LOCAL_TZ)
    window_end = window_start + datetime.timedelta(days=7 * weeks)
    return window_start, window_end


def _format_time_compact(dt):
    """Format a datetime's time compactly (e.g. '6:30p', '10:00a')."""
    if not dt:
        return ""
    local_dt = _normalize_dt(dt)
    hour_min = local_dt.strftime("%I:%M").lstrip("0")
    ampm = "a" if local_dt.hour < 12 else "p"
    return f"{hour_min}{ampm}"


def _format_time_range(start_dt, end_dt):
    """Format a start/end datetime pair as a compact time label."""
    if not start_dt:
        return ""
    s = _normalize_dt(start_dt)
    e = _normalize_dt(end_dt) if end_dt else None
    if s.hour == 0 and s.minute == 0 and (e is None or (e.hour == 23 and e.minute == 59)):
        return "All Day"
    start_str = _format_time_compact(s)
    if e and e > s and e.date() == s.date():
        return f"{start_str} – {_format_time_compact(e)}"
    return start_str


def _sanitize_optional_url(url):
    """Validate URL is http(s); return empty string if missing or invalid."""
    if not isinstance(url, str):
        return ""
    cleaned = url.strip()
    if not cleaned:
        return ""
    parsed = urlparse(cleaned)
    if parsed.scheme in ("http", "https") and parsed.netloc:
        return cleaned
    return ""


def get_eventbrite_events_paginated(start_dt, end_dt):
    """Fetch all live Eventbrite events in [start_dt, end_dt), following pagination."""
    events = []
    if not (has_app_context() and "globalConfig" in current_app.config):
        return events

    cfg = current_app.config["globalConfig"].Config
    org_id = cfg.get("Eventbrite", "org_id", fallback="").strip()
    token = cfg.get("Eventbrite", "token", fallback="").strip()
    if not org_id or not token:
        return events

    local_start = _normalize_dt(start_dt)
    local_end = _normalize_dt(end_dt)

    url = (
        f"https://www.eventbriteapi.com/v3/organizations/{org_id}/events/"
        f"?status=live&expand=ticket_availability&token={token}"
    )
    try:
        while url:
            resp = requests.get(url, timeout=15)
            if resp.status_code < 200 or resp.status_code > 299:
                logger.warning("Eventbrite API returned %s while fetching public calendar", resp.status_code)
                break
            data = resp.json()
            for item in data.get("events", []):
                start_str = (item.get("start") or {}).get("local")
                if not start_str:
                    continue
                ev_start = datetime.datetime.strptime(start_str, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=LOCAL_TZ)
                if not (local_start <= ev_start < local_end):
                    continue

                end_str = (item.get("end") or {}).get("local")
                ev_end = (
                    datetime.datetime.strptime(end_str, "%Y-%m-%dT%H:%M:%S").replace(tzinfo=LOCAL_TZ)
                    if end_str
                    else None
                )
                ta = item.get("ticket_availability") or {}
                sold_out = bool(ta.get("is_sold_out", False))
                title = ((item.get("name") or {}).get("text") or "").strip()
                desc = ((item.get("description") or {}).get("text") or "").replace("\"", "'").strip()
                if len(desc) > 350:
                    desc = desc[:347].rstrip() + "..."

                events.append({
                    "what": title,
                    "when": ev_start.strftime("%A, %B %d, %I:%M %p"),
                    "start_dt": ev_start,
                    "end_dt": ev_end,
                    "where": "",
                    "detail": desc,
                    "url": item.get("url", ""),
                    "source": "eventbrite",
                    "sold_out": sold_out,
                })

            pagination = data.get("pagination") or {}
            if pagination.get("has_more_items"):
                next_page = pagination.get("page_number", 1) + 1
                url = (
                    f"https://www.eventbriteapi.com/v3/organizations/{org_id}/events/"
                    f"?status=live&expand=ticket_availability&token={token}&page={next_page}"
                )
            else:
                url = None
    except Exception as exc:
        logger.error("Error fetching paginated Eventbrite events: %s", exc)

    return events


def _sanitize_calendar_events(raw_events, window_start, window_end):
    """Validate and normalize curated calendar event objects."""
    if not isinstance(raw_events, list):
        return []

    start_date = _normalize_dt(window_start).date()
    end_date = _normalize_dt(window_end).date()

    sanitized = []
    for item in raw_events:
        if not isinstance(item, dict):
            continue

        title = str(item.get("title", "")).strip()[:140]
        date_str = str(item.get("date", "")).strip()[:10]
        if not title or not date_str:
            continue

        try:
            parsed_date = datetime.date.fromisoformat(date_str)
        except ValueError:
            continue
        if not (start_date <= parsed_date < end_date):
            continue

        start_val = str(item.get("start", "")).strip()[:16]
        end_val = str(item.get("end", "")).strip()[:16]
        time_label = str(item.get("time_label", "")).strip()[:40]
        description = str(item.get("description", "")).strip()[:500]
        location = str(item.get("location", "")).strip()[:100]
        url = _sanitize_optional_url(item.get("url"))

        category = str(item.get("category", "other")).strip().lower()
        if category not in ALLOWED_CATEGORIES:
            category = "other"

        sold_out = bool(item.get("sold_out", False))

        entry = {
            "date": date_str,
            "start": start_val,
            "end": end_val,
            "time_label": time_label,
            "title": title,
            "description": description,
            "location": location,
            "url": url,
            "category": category,
            "sold_out": sold_out,
        }
        sanitized.append(entry)

    sanitized.sort(key=lambda e: (e["date"], e["start"] or "99:99", e["title"].lower()))
    return sanitized


def _guess_category(title, source):
    """Heuristic category classification for deterministic fallback."""
    t = title.lower()
    if "open house" in t or "tour" in t:
        return "open_house"
    if any(k in t for k in ("101", "class", "workshop", "intro", "training", "cert", "basics", "learn")):
        return "class"
    if source == "eventbrite":
        return "class"
    if any(k in t for k in ("night", "nite", "meetup", "social", "club", "jam", "community", "repair")):
        return "community"
    return "other"


def _fallback_curate_week(week_events, window_start, window_end):
    """Deterministic fallback if AI curation is unavailable or fails for a week."""
    # Prefer Eventbrite over Calendar when deduplicating same (title, date)
    ordered = sorted(
        week_events,
        key=lambda e: (
            0 if e.get("source") == "eventbrite" else 1,
            _normalize_dt(e.get("start_dt")) or datetime.datetime.max.replace(tzinfo=LOCAL_TZ),
        ),
    )

    seen = set()
    raw = []
    for ev in ordered:
        title = str(ev.get("what", "")).strip()
        start_dt = _normalize_dt(ev.get("start_dt"))
        end_dt = _normalize_dt(ev.get("end_dt"))
        if not title or not start_dt:
            continue

        key = (title.lower(), start_dt.date().isoformat())
        if key in seen:
            continue
        seen.add(key)

        raw.append({
            "date": start_dt.date().isoformat(),
            "start": start_dt.strftime("%Y-%m-%dT%H:%M"),
            "end": end_dt.strftime("%Y-%m-%dT%H:%M") if end_dt else "",
            "time_label": _format_time_range(start_dt, end_dt),
            "title": title,
            "description": str(ev.get("detail", "")).strip(),
            "location": str(ev.get("where", "")).strip(),
            "url": ev.get("url", ""),
            "category": _guess_category(title, ev.get("source", "")),
            "sold_out": bool(ev.get("sold_out", False)),
        })

    return _sanitize_calendar_events(raw, window_start, window_end)


def _curate_week_with_ai(client, week_events, window_start, window_end):
    """Run Gemini curation on a single week's events to prevent truncation and keep accuracy high."""
    if not week_events:
        return []

    events_text = ""
    for i, ev in enumerate(week_events, 1):
        start_dt = _normalize_dt(ev.get("start_dt"))
        end_dt = _normalize_dt(ev.get("end_dt"))
        date_iso = start_dt.date().isoformat() if start_dt else ""
        start_iso = start_dt.strftime("%Y-%m-%dT%H:%M") if start_dt else ""
        end_iso = end_dt.strftime("%Y-%m-%dT%H:%M") if end_dt else ""
        time_lbl = _format_time_range(start_dt, end_dt)

        events_text += f"\nEvent {i}:\n"
        events_text += f"  Title: {ev.get('what', '')}\n"
        events_text += f"  Date: {date_iso}\n"
        events_text += f"  Start: {start_iso}\n"
        events_text += f"  End: {end_iso}\n"
        events_text += f"  TimeLabel: {time_lbl}\n"
        events_text += f"  Location: {ev.get('where', '')}\n"
        events_text += f"  Detail: {ev.get('detail', '')}\n"
        events_text += f"  Source: {ev.get('source', '')}\n"
        events_text += f"  URL: {ev.get('url', '')}\n"
        events_text += f"  SoldOut: {bool(ev.get('sold_out', False))}\n"

    system = """
You are curating the public events calendar for MakeIt Labs (makeitlabs.com), a community makerspace.

IMPORTANT:
- Events come from MULTIPLE SOURCES (Google Public Calendar and Eventbrite). The same event often appears in both.
- You MUST merge duplicate events into a single entry, always keeping the Eventbrite URL, Eventbrite SoldOut status, and best description.
- There is NO limit on how many public events to include: KEEP ALL legitimate public events, classes, workshops, open houses, tours, and community gatherings.
- WEED OUT items that should NOT be on the public website calendar:
  - Individual member tool reservations or personal bookings (e.g. a member reserving a laser, mill, lift, or printer for personal work)
  - Internal-only maintenance blocks, private/staff/board-only or accidental calendar entries, or test entries
- KEEP sold-out Eventbrite classes (preserve "sold_out": true so visitors can still see what MakeIt Labs offers).

FORMATTING RULES:
- "date": exact "YYYY-MM-DD" from input
- "start": exact "YYYY-MM-DDTHH:MM" from input (or "" if all-day)
- "end": exact "YYYY-MM-DDTHH:MM" from input (or "")
- "time_label": compact display time like "6:30p", "10:00a – 1:00p", or "All Day"
- "title": clean, concise public title (remove redundant "MakeIt Labs" wording)
- "description": 1-2 sentence public-friendly summary (NO HTML tags, NO Google Meet links, NO raw URLs or phone numbers; "" if none)
- "location": short room/area if known (e.g. "Wood Shop", "Laser Room", "Pottery Studio"), else ""
- "url": Eventbrite URL if available, else "" (do NOT invent URLs)
- "category": one of "open_house", "class", "community", "other"
- "sold_out": boolean (true if Eventbrite SoldOut is true, otherwise false)

RESPONSE FORMAT:
Return ONLY a raw JSON array of objects (no markdown code fences, no commentary). Return [] if no public events remain.
"""

    prompt = (
        f"Curate and deduplicate all legitimate public events from the following list:\n"
        f"{events_text}\n\n"
        f"Return the JSON array of public calendar events."
    )

    try:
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
        if isinstance(parsed, list):
            return _sanitize_calendar_events(parsed, window_start, window_end)
        logger.warning("AI public calendar curation returned non-list; using fallback for week")
    except Exception as exc:
        logger.error("AI public calendar curation failed for week: %s", exc)

    return _fallback_curate_week(week_events, window_start, window_end)


def ai_curate_calendar_events(all_events, window_start, window_end):
    """Curate all public events across the 5-week window, batched by week."""
    if not all_events:
        return []

    local_start = _normalize_dt(window_start)
    local_end = _normalize_dt(window_end)

    # Bucket events into weekly slices so large 5-week feeds never truncate
    week_buckets = {}
    for ev in all_events:
        ev_dt = _normalize_dt(ev.get("start_dt"))
        if not ev_dt or not (local_start <= ev_dt < local_end):
            continue
        week_idx = (ev_dt.date() - local_start.date()).days // 7
        week_buckets.setdefault(week_idx, []).append(ev)

    api_key = ""
    if has_app_context() and "globalConfig" in current_app.config:
        api_key = current_app.config["globalConfig"].Config.get("GoogleAI", "token", fallback="")

    if not api_key:
        logger.warning("GoogleAI token not configured; using fallback public calendar curation")
        curated = []
        for week_idx in sorted(week_buckets.keys()):
            curated.extend(_fallback_curate_week(week_buckets[week_idx], local_start, local_end))
        curated.sort(key=lambda e: (e["date"], e["start"] or "99:99", e["title"].lower()))
        return curated

    def _run_week(bucket):
        week_client = genai.Client(api_key=api_key)
        return _curate_week_with_ai(week_client, bucket, local_start, local_end)

    curated = []
    max_workers = min(len(week_buckets), 5)
    with ThreadPoolExecutor(max_workers=max_workers) as executor:
        futures = {
            executor.submit(_run_week, week_buckets[week_idx]): week_idx
            for week_idx in sorted(week_buckets.keys())
        }
        for future in as_completed(futures):
            week_idx = futures[future]
            try:
                curated.extend(future.result())
            except Exception as exc:
                logger.error("Weekly AI curation worker failed for week %s: %s", week_idx, exc)
                curated.extend(_fallback_curate_week(week_buckets[week_idx], local_start, local_end))

    curated.sort(key=lambda e: (e["date"], e["start"] or "99:99", e["title"].lower()))
    return curated


def build_empty_payload(now=None):
    """Return a valid empty payload for the current 5-week window."""
    window_start, window_end = get_calendar_window(now=now)
    last_day = (window_end - datetime.timedelta(days=1)).date()
    return {
        "week_start": window_start.date().isoformat(),
        "week_end": last_day.isoformat(),
        "updated_at": None,
        "events": [],
    }


def write_public_calendar_cache(payload, cache_path=None):
    """Atomically write the public calendar payload JSON to disk."""
    target_path = cache_path or get_public_calendar_cache_path()
    parent_dir = os.path.dirname(os.path.abspath(target_path))
    os.makedirs(parent_dir, exist_ok=True)

    tmp_path = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent_dir,
            prefix=".public_calendar_",
            suffix=".tmp",
            delete=False,
        ) as tf:
            tmp_path = tf.name
            json.dump(payload, tf, indent=2)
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


def read_public_calendar_cache(cache_path=None):
    """Read cached public calendar payload from disk; returns empty payload on cold cache."""
    target_path = cache_path or get_public_calendar_cache_path()
    if not os.path.exists(target_path):
        return build_empty_payload()
    try:
        with open(target_path, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if isinstance(data, dict) and isinstance(data.get("events"), list):
            return data
        logger.warning("Public calendar cache malformed: %s", target_path)
        return build_empty_payload()
    except Exception as exc:
        logger.warning("Failed to read public calendar cache %s: %s", target_path, exc)
        return build_empty_payload()


def refresh_public_calendar(weeks=WEEKS_TO_SHOW, cache_path=None, now=None):
    """Fetch 5 weeks of events, curate with AI, and atomically update the local cache."""
    window_start, window_end = get_calendar_window(now=now, weeks=weeks)
    days = (window_end - window_start).days

    cal_events = get_calendar_events(days=days, start_date=window_start)
    eb_events = get_eventbrite_events_paginated(window_start, window_end)
    all_events = cal_events + eb_events

    curated = ai_curate_calendar_events(all_events, window_start, window_end)
    last_day = (window_end - datetime.timedelta(days=1)).date()
    payload = {
        "week_start": window_start.date().isoformat(),
        "week_end": last_day.isoformat(),
        "updated_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
        "events": curated,
    }
    written_path = write_public_calendar_cache(payload, cache_path=cache_path)
    return payload, written_path

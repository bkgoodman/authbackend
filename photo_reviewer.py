#!/usr/bin/env python3
"""
Standalone Python web server for rapid photo viewing and starring.

Designed to work directly with the SQLite database (`photos.db`) and
400x400 thumbnails created by `sftp_photo_sync.py`.

Features:
- Zero external dependencies (Python 3 standard library only)
- Default view shows unreviewed photos (0 stars)
- Click any photo card to increment its star count (+1) immediately
- Shift+click (or -1 button) to decrement if clicked by mistake
- Cursor-based pagination so Next never skips or repeats items
- Automatic background prefetching of the next page's metadata and thumbnails
"""

import argparse
import html
import json
import mimetypes
import os
import sqlite3
import sys
import urllib.parse
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple


DEFAULT_DB_PATH = "./makerspace_photos/photos.db"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8686
DEFAULT_PAGE_SIZE = 20


HTML_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Photo Reviewer</title>
  <style>
    :root {
      --bg: #111317;
      --panel: #1a1e24;
      --card: #20252d;
      --card-hover: #282e38;
      --text: #e8ecf1;
      --muted: #98a2b3;
      --accent: #f5b942;
      --accent-glow: rgba(245, 185, 66, 0.28);
      --blue: #4c8dff;
      --border: #2d3440;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
      user-select: none;
    }
    header {
      position: sticky;
      top: 0;
      z-index: 20;
      background: var(--panel);
      border-bottom: 1px solid var(--border);
      padding: 10px 18px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 12px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 12px;
      font-weight: 600;
      font-size: 15px;
    }
    .stats {
      font-size: 13px;
      color: var(--muted);
      font-weight: 400;
    }
    .controls {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    select, button, input[type="number"] {
      background: var(--card);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 6px 11px;
      font-size: 13px;
    }
    select, button {
      cursor: pointer;
    }
    input[type="number"] {
      width: 82px;
      padding: 6px 8px;
    }
    .goto-wrap {
      display: inline-flex;
      align-items: center;
      gap: 4px;
    }
    .pos-badge {
      font-size: 13px;
      font-weight: 600;
      color: var(--text);
      padding: 4px 10px;
      border-radius: 6px;
      background: rgba(255,255,255,0.06);
      border: 1px solid var(--border);
    }
    button:hover:not(:disabled) {
      background: var(--card-hover);
      border-color: #455063;
    }
    button:disabled {
      opacity: 0.45;
      cursor: default;
    }
    button.primary {
      background: var(--blue);
      border-color: var(--blue);
      color: #fff;
      font-weight: 600;
      padding: 7px 16px;
    }
    button.primary:hover:not(:disabled) {
      filter: brightness(1.1);
    }
    .prefetch-badge {
      font-size: 12px;
      color: var(--muted);
      padding: 4px 8px;
      border-radius: 999px;
      background: rgba(255,255,255,0.04);
      border: 1px solid var(--border);
    }
    .prefetch-badge.ready {
      color: #7ee787;
      border-color: rgba(126, 231, 135, 0.35);
    }
    main {
      padding: 14px 18px 28px;
    }
    .grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(220px, 1fr));
      gap: 12px;
    }
    .card {
      background: var(--card);
      border: 2px solid var(--border);
      border-radius: 8px;
      overflow: hidden;
      cursor: pointer;
      display: flex;
      flex-direction: column;
      transition: transform 0.06s ease, border-color 0.1s ease, box-shadow 0.1s ease;
    }
    .card:hover {
      background: var(--card-hover);
      border-color: #4b5568;
    }
    .card:active {
      transform: scale(0.985);
    }
    .card.starred {
      border-color: var(--accent);
      box-shadow: 0 0 0 1px var(--accent-glow), 0 4px 14px var(--accent-glow);
    }
    .card.rejected {
      border-color: #b44b4b;
      opacity: 0.65;
    }
    .card.rejected .star-pill {
      color: #ff8a8a;
      border-color: #b44b4b;
    }
    .thumb-wrap {
      width: 100%;
      aspect-ratio: 1 / 1;
      background: #0b0d10;
      display: flex;
      align-items: center;
      justify-content: center;
      overflow: hidden;
      position: relative;
    }
    .thumb-wrap img {
      max-width: 100%;
      max-height: 100%;
      object-fit: contain;
      display: block;
    }
    .star-pill {
      position: absolute;
      top: 8px;
      right: 8px;
      background: rgba(17, 19, 23, 0.85);
      border: 1px solid var(--border);
      border-radius: 999px;
      padding: 3px 9px;
      font-size: 13px;
      font-weight: 700;
      color: var(--muted);
      display: flex;
      align-items: center;
      gap: 4px;
    }
    .card.starred .star-pill {
      color: var(--accent);
      border-color: var(--accent);
      background: rgba(20, 17, 10, 0.92);
    }
    .meta {
      padding: 8px 10px;
      display: flex;
      flex-direction: column;
      gap: 3px;
    }
    .name {
      font-size: 13px;
      font-weight: 600;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .subrow {
      display: flex;
      justify-content: space-between;
      align-items: center;
      font-size: 11.5px;
      color: var(--muted);
      gap: 6px;
    }
    .folder {
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
      max-width: 55%;
    }
    .unstar-btn {
      padding: 1px 6px;
      font-size: 11px;
      border-radius: 4px;
      background: transparent;
      color: var(--muted);
      border: 1px solid transparent;
    }
    .unstar-btn:hover {
      border-color: var(--border);
      color: var(--text);
    }
    .empty {
      text-align: center;
      padding: 60px 20px;
      color: var(--muted);
    }
    .hint {
      font-size: 12px;
      color: var(--muted);
      margin-top: 12px;
      text-align: center;
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <span>Photo Reviewer</span>
      <span class="pos-badge" id="positionText">Images —</span>
      <span class="stats" id="statsText">Loading...</span>
    </div>
    <div class="controls">
      <label class="stats">
        Filter:
        <select id="filterSelect">
          <option value="zero" selected>0 Stars (Unreviewed)</option>
          <option value="starred">1+ Stars</option>
          <option value="two_plus">2+ Stars</option>
          <option value="rejected">-1 (Rejected)</option>
          <option value="all">All Photos</option>
        </select>
      </label>
      <label class="stats">
        Per page:
        <select id="pageSizeSelect">
          <option value="12">12</option>
          <option value="20" selected>20</option>
          <option value="24">24</option>
          <option value="36">36</option>
          <option value="48">48</option>
        </select>
      </label>
      <form class="goto-wrap" id="gotoForm">
        <input type="number" id="gotoInput" min="1" placeholder="Go to #" title="Jump to image number">
        <button type="submit">Go</button>
      </form>
      <span class="prefetch-badge" id="prefetchBadge">Prefetch: idle</span>
      <button id="restartBtn" title="Back to start of current filter">Restart</button>
      <button id="prevBtn" disabled>← Prev</button>
      <button id="nextBtn" class="primary" disabled>Next →</button>
    </div>
  </header>

  <main>
    <div id="grid" class="grid"></div>
    <div id="emptyState" class="empty" style="display:none;"></div>
    <div class="hint">
      Click any photo to add a star (+1). Shift+click (or click -1) to remove a star.
      Press <strong>Space</strong> or <strong>→</strong> for Next page.
    </div>
  </main>

  <script>
    const state = {
      filter: "zero",
      pageSize: 20,
      historyStack: [0], // stack of after_id cursors for Prev
      currentAfterId: 0,
      currentPage: null,
      prefetched: null, // { afterId, filter, pageSize, data, imagesReady, totalImages }
      prefetchInFlight: null,
    };

    const gridEl = document.getElementById("grid");
    const emptyEl = document.getElementById("emptyState");
    const positionEl = document.getElementById("positionText");
    const statsEl = document.getElementById("statsText");
    const prefetchBadge = document.getElementById("prefetchBadge");
    const prevBtn = document.getElementById("prevBtn");
    const nextBtn = document.getElementById("nextBtn");
    const restartBtn = document.getElementById("restartBtn");
    const filterSelect = document.getElementById("filterSelect");
    const pageSizeSelect = document.getElementById("pageSizeSelect");
    const gotoForm = document.getElementById("gotoForm");
    const gotoInput = document.getElementById("gotoInput");

    function buildQuery(afterId, index = null) {
      const params = new URLSearchParams({
        filter: state.filter,
        limit: String(state.pageSize),
      });
      if (index !== null && index >= 1) {
        params.set("index", String(index));
      } else {
        params.set("after_id", String(afterId));
      }
      return "/api/photos?" + params.toString();
    }

    async function fetchPageData(afterId, index = null) {
      const res = await fetch(buildQuery(afterId, index));
      if (!res.ok) throw new Error("Failed to fetch photos");
      return await res.json();
    }

    function updateStats(stats) {
      if (!stats) return;
      statsEl.textContent =
        `${stats.zero_stars} unreviewed · ${stats.starred} starred · ${stats.total_images} total`;
    }

    function updatePrefetchBadge() {
      const p = state.prefetched;
      if (!p) {
        prefetchBadge.textContent = "Prefetch: idle";
        prefetchBadge.classList.remove("ready");
        return;
      }
      if (p.data.items.length === 0) {
        prefetchBadge.textContent = "Prefetch: end of list";
        prefetchBadge.classList.add("ready");
        return;
      }
      if (p.imagesReady >= p.totalImages) {
        prefetchBadge.textContent = `Next ready (${p.imagesReady}/${p.totalImages})`;
        prefetchBadge.classList.add("ready");
      } else {
        prefetchBadge.textContent = `Prefetching ${p.imagesReady}/${p.totalImages}...`;
        prefetchBadge.classList.remove("ready");
      }
    }

    function startPrefetch(nextAfterId) {
      if (!nextAfterId) {
        state.prefetched = null;
        updatePrefetchBadge();
        return;
      }

      const targetFilter = state.filter;
      const targetSize = state.pageSize;
      prefetchBadge.textContent = "Prefetching list...";
      prefetchBadge.classList.remove("ready");

      const token = Symbol("prefetch");
      state.prefetchInFlight = token;

      fetchPageData(nextAfterId).then((data) => {
        if (state.prefetchInFlight !== token) return;
        const entry = {
          afterId: nextAfterId,
          filter: targetFilter,
          pageSize: targetSize,
          data,
          imagesReady: 0,
          totalImages: data.items.length,
        };
        state.prefetched = entry;
        updatePrefetchBadge();

        data.items.forEach((item) => {
          const img = new Image();
          const done = () => {
            if (state.prefetched !== entry) return;
            entry.imagesReady += 1;
            updatePrefetchBadge();
          };
          img.onload = () => {
            if (typeof img.decode === "function") {
              img.decode().catch(() => {}).finally(done);
            } else {
              done();
            }
          };
          img.onerror = done;
          img.src = item.thumb_url;
        });
      }).catch(() => {
        if (state.prefetchInFlight === token) {
          prefetchBadge.textContent = "Prefetch: error";
        }
      });
    }

    function applyStarVisual(cardEl, pillEl, stars) {
      cardEl.dataset.stars = String(stars);
      pillEl.textContent = stars < 0 ? `✕ ${stars}` : `★ ${stars}`;
      cardEl.classList.toggle("starred", stars > 0);
      cardEl.classList.toggle("rejected", stars < 0);
    }

    async function mutateStar(photoId, delta, cardEl, pillEl) {
      // Optimistic update: +1 wraps 5 -> -1; -1 clamps at -1
      const current = Number(cardEl.dataset.stars || "0");
      const optimistic = delta > 0
        ? (current >= 5 ? -1 : current + 1)
        : Math.max(-1, current - 1);
      applyStarVisual(cardEl, pillEl, optimistic);

      try {
        const res = await fetch(`/api/photo/${photoId}/star`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ delta }),
        });
        if (!res.ok) throw new Error("Star update failed");
        const out = await res.json();
        applyStarVisual(cardEl, pillEl, out.starred);
        if (out.stats) updateStats(out.stats);
      } catch (err) {
        // Revert on failure
        applyStarVisual(cardEl, pillEl, current);
      }
    }

    function renderPage(data) {
      state.currentPage = data;
      updateStats(data.stats);
      if (data.items && data.items.length > 0 && data.total_matching > 0) {
        positionEl.textContent = `Images ${data.start_index}–${data.end_index} of ${data.total_matching}`;
      } else {
        positionEl.textContent = `Images 0 of ${data.total_matching || 0}`;
      }
      gridEl.replaceChildren();

      if (!data.items || data.items.length === 0) {
        emptyEl.style.display = "block";
        emptyEl.textContent = "No photos match this filter (or you reached the end). Click Restart to return to the start.";
        nextBtn.disabled = true;
        prevBtn.disabled = state.historyStack.length <= 1;
        state.prefetched = null;
        updatePrefetchBadge();
        return;
      }

      emptyEl.style.display = "none";

      for (const item of data.items) {
        const card = document.createElement("div");
        card.className = "card";
        card.title = item.folder_name ? `${item.folder_name}/${item.file_name}` : item.file_name;

        const thumbWrap = document.createElement("div");
        thumbWrap.className = "thumb-wrap";

        const img = document.createElement("img");
        img.src = item.thumb_url;
        img.alt = item.file_name;
        img.decoding = "async";

        const pill = document.createElement("div");
        pill.className = "star-pill";
        applyStarVisual(card, pill, item.starred);

        thumbWrap.appendChild(img);
        thumbWrap.appendChild(pill);

        const meta = document.createElement("div");
        meta.className = "meta";

        const nameEl = document.createElement("div");
        nameEl.className = "name";
        nameEl.textContent = item.file_name;

        const subrow = document.createElement("div");
        subrow.className = "subrow";

        const sizeText = item.size_human + (item.resolution ? ` · ${item.resolution}` : "");
        const sizeEl = document.createElement("span");
        sizeEl.textContent = sizeText;

        const unstarBtn = document.createElement("button");
        unstarBtn.className = "unstar-btn";
        unstarBtn.type = "button";
        unstarBtn.textContent = "-1";
        unstarBtn.title = "Remove 1 star";
        unstarBtn.addEventListener("click", (e) => {
          e.stopPropagation();
          mutateStar(item.id, -1, card, pill);
        });

        subrow.appendChild(sizeEl);
        subrow.appendChild(unstarBtn);

        meta.appendChild(nameEl);
        meta.appendChild(subrow);

        card.appendChild(thumbWrap);
        card.appendChild(meta);

        card.addEventListener("click", (e) => {
          const delta = e.shiftKey ? -1 : 1;
          mutateStar(item.id, delta, card, pill);
        });

        gridEl.appendChild(card);
      }

      prevBtn.disabled = state.historyStack.length <= 1;
      nextBtn.disabled = !data.has_more;

      if (data.has_more && data.next_after_id) {
        startPrefetch(data.next_after_id);
      } else {
        state.prefetched = null;
        updatePrefetchBadge();
      }

      window.scrollTo({ top: 0, behavior: "instant" });
    }

    function saveState() {
      fetch("/api/state", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          filter: state.filter,
          page_size: state.pageSize,
          after_id: state.currentAfterId,
          history_stack: state.historyStack,
        }),
      }).catch(() => {});
    }

    async function loadPage(afterId, persist = true) {
      if (persist) saveState();
      const p = state.prefetched;
      if (
        p &&
        p.afterId === afterId &&
        p.filter === state.filter &&
        p.pageSize === state.pageSize
      ) {
        const cachedData = p.data;
        state.prefetched = null;
        renderPage(cachedData);
        return;
      }

      state.prefetched = null;
      const data = await fetchPageData(afterId);
      renderPage(data);
    }

    function goNext() {
      if (!state.currentPage || !state.currentPage.has_more) return;
      const nextAfterId = state.currentPage.next_after_id;
      state.historyStack.push(nextAfterId);
      state.currentAfterId = nextAfterId;
      loadPage(nextAfterId, true);
    }

    function goPrev() {
      if (state.historyStack.length <= 1) return;
      state.historyStack.pop();
      const prevAfterId = state.historyStack[state.historyStack.length - 1];
      state.currentAfterId = prevAfterId;
      loadPage(prevAfterId, true);
    }

    function restart() {
      state.historyStack = [0];
      state.currentAfterId = 0;
      state.prefetched = null;
      loadPage(0, true);
    }

    gotoForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const idx = Number(gotoInput.value);
      if (!Number.isFinite(idx) || idx < 1) return;
      state.prefetched = null;
      const data = await fetchPageData(0, Math.floor(idx));
      const newAfterId = data.current_after_id || 0;
      state.currentAfterId = newAfterId;
      state.historyStack = newAfterId > 0 ? [0, newAfterId] : [0];
      saveState();
      renderPage(data);
    });

    nextBtn.addEventListener("click", goNext);
    prevBtn.addEventListener("click", goPrev);
    restartBtn.addEventListener("click", restart);

    filterSelect.addEventListener("change", () => {
      state.filter = filterSelect.value;
      restart();
    });

    pageSizeSelect.addEventListener("change", () => {
      state.pageSize = Number(pageSizeSelect.value);
      restart();
    });

    document.addEventListener("keydown", (e) => {
      if (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA") return;
      if (e.key === "ArrowRight" || e.key === " ") {
        e.preventDefault();
        goNext();
      } else if (e.key === "ArrowLeft") {
        e.preventDefault();
        goPrev();
      }
    });

    async function init() {
      try {
        const res = await fetch("/api/state");
        if (res.ok) {
          const saved = await res.json();
          if (saved.filter) {
            state.filter = saved.filter;
            filterSelect.value = saved.filter;
          }
          if (saved.page_size) {
            state.pageSize = Number(saved.page_size);
            pageSizeSelect.value = String(saved.page_size);
          }
          if (Array.isArray(saved.history_stack) && saved.history_stack.length > 0) {
            state.historyStack = saved.history_stack.map(Number);
          }
          if (typeof saved.after_id === "number") {
            state.currentAfterId = saved.after_id;
          }
        }
      } catch (e) {}
      loadPage(state.currentAfterId, false);
    }

    init();
  </script>
</body>
</html>
"""


def format_bytes(num_bytes: Optional[int]) -> str:
    if num_bytes is None:
        return "—"
    value = float(num_bytes)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024.0 or unit == "TB":
            return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
        value /= 1024.0
    return f"{num_bytes} B"


def open_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), timeout=30.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS sync_state (key TEXT PRIMARY KEY, value TEXT)"
    )
    return conn


def get_reviewer_state(conn: sqlite3.Connection) -> Dict[str, Any]:
    row = conn.execute(
        "SELECT value FROM sync_state WHERE key = 'reviewer_state'"
    ).fetchone()
    default_state = {
        "filter": "zero",
        "page_size": DEFAULT_PAGE_SIZE,
        "after_id": 0,
        "history_stack": [0],
    }
    if not row or not row["value"]:
        return default_state
    try:
        loaded = json.loads(row["value"])
        if isinstance(loaded, dict):
            return {**default_state, **loaded}
    except Exception:
        pass
    return default_state


def save_reviewer_state(conn: sqlite3.Connection, state_obj: Dict[str, Any]) -> None:
    clean = {
        "filter": str(state_obj.get("filter", "zero")),
        "page_size": int(state_obj.get("page_size", DEFAULT_PAGE_SIZE)),
        "after_id": max(0, int(state_obj.get("after_id", 0))),
        "history_stack": [max(0, int(x)) for x in state_obj.get("history_stack", [0])][:500] or [0],
    }
    conn.execute(
        """
        INSERT INTO sync_state (key, value) VALUES ('reviewer_state', ?)
        ON CONFLICT(key) DO UPDATE SET value = excluded.value
        """,
        (json.dumps(clean),),
    )
    conn.commit()


def query_stats(conn: sqlite3.Connection) -> Dict[str, int]:
    row = conn.execute(
        """
        SELECT
            COUNT(*) AS total_images,
            COALESCE(SUM(CASE WHEN starred = 0 THEN 1 ELSE 0 END), 0) AS zero_stars,
            COALESCE(SUM(CASE WHEN starred > 0 THEN 1 ELSE 0 END), 0) AS starred
        FROM photos
        WHERE is_image = 1 AND status = 'done'
        """
    ).fetchone()
    return {
        "total_images": row["total_images"],
        "zero_stars": row["zero_stars"],
        "starred": row["starred"],
    }


def query_photos(
    conn: sqlite3.Connection,
    filter_mode: str,
    after_id: int,
    limit: int,
    index: Optional[int] = None,
) -> Dict[str, Any]:
    base_clauses = ["is_image = 1", "status = 'done'"]

    if filter_mode == "zero":
        base_clauses.append("starred = 0")
    elif filter_mode == "starred":
        base_clauses.append("starred >= 1")
    elif filter_mode == "two_plus":
        base_clauses.append("starred >= 2")
    elif filter_mode == "rejected":
        base_clauses.append("starred < 0")

    base_where = " AND ".join(base_clauses)
    total_matching = conn.execute(
        f"SELECT COUNT(*) AS c FROM photos WHERE {base_where}"
    ).fetchone()["c"]

    if index is not None:
        if index <= 1 or total_matching == 0:
            after_id = 0
        else:
            target_idx = min(index, total_matching)
            if target_idx <= 1:
                after_id = 0
            else:
                prev_row = conn.execute(
                    f"SELECT id FROM photos WHERE {base_where} ORDER BY id ASC LIMIT 1 OFFSET ?",
                    (target_idx - 2,),
                ).fetchone()
                after_id = prev_row["id"] if prev_row else 0

    offset_before = conn.execute(
        f"SELECT COUNT(*) AS c FROM photos WHERE {base_where} AND id <= ?",
        (after_id,),
    ).fetchone()["c"]

    rows = conn.execute(
        f"""
        SELECT id, folder_name, file_name, file_size, resolution, starred
        FROM photos
        WHERE {base_where} AND id > ?
        ORDER BY id ASC
        LIMIT ?
        """,
        (after_id, limit + 1),
    ).fetchall()

    has_more = len(rows) > limit
    page_rows = rows[:limit]
    items = [
        {
            "id": r["id"],
            "folder_name": r["folder_name"],
            "file_name": r["file_name"],
            "file_size": r["file_size"],
            "size_human": format_bytes(r["file_size"]),
            "resolution": r["resolution"],
            "starred": r["starred"],
            "thumb_url": f"/thumb/{r['id']}",
        }
        for r in page_rows
    ]
    next_after_id = page_rows[-1]["id"] if page_rows else None
    start_index = (offset_before + 1) if items else 0
    end_index = (offset_before + len(items)) if items else 0

    return {
        "items": items,
        "has_more": has_more,
        "current_after_id": after_id,
        "next_after_id": next_after_id,
        "start_index": start_index,
        "end_index": end_index,
        "total_matching": total_matching,
        "stats": query_stats(conn),
    }


class PhotoReviewerHandler(BaseHTTPRequestHandler):
    db_path: Path
    thumb_root: Optional[Path]

    def log_message(self, format: str, *args: Any) -> None:
        # Keep console output quiet for rapid image requests
        pass

    def send_json(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "/index.html":
            body = HTML_PAGE.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return

        if path == "/api/state":
            conn = open_db(self.db_path)
            try:
                data = get_reviewer_state(conn)
            finally:
                conn.close()
            self.send_json(HTTPStatus.OK, data)
            return

        if path == "/api/photos":
            qs = urllib.parse.parse_qs(parsed.query)
            filter_mode = qs.get("filter", ["zero"])[0]
            try:
                after_id = max(0, int(qs.get("after_id", ["0"])[0]))
                limit = min(100, max(1, int(qs.get("limit", [str(DEFAULT_PAGE_SIZE)])[0])))
                index_raw = qs.get("index", [None])[0]
                index = max(1, int(index_raw)) if index_raw is not None else None
            except ValueError:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid query parameter"})
                return

            conn = open_db(self.db_path)
            try:
                data = query_photos(conn, filter_mode, after_id, limit, index=index)
            finally:
                conn.close()
            self.send_json(HTTPStatus.OK, data)
            return

        if path.startswith("/thumb/"):
            id_str = path[len("/thumb/"):].strip("/")
            if not id_str.isdigit():
                self.send_error(HTTPStatus.BAD_REQUEST, "Invalid photo ID")
                return
            photo_id = int(id_str)

            conn = open_db(self.db_path)
            try:
                row = conn.execute(
                    "SELECT thumb_path FROM photos WHERE id = ?",
                    (photo_id,),
                ).fetchone()
            finally:
                conn.close()

            if not row or not row["thumb_path"]:
                self.send_error(HTTPStatus.NOT_FOUND, "Thumbnail not found")
                return

            thumb_path = Path(row["thumb_path"]).resolve()
            if self.thumb_root is not None:
                try:
                    thumb_path.relative_to(self.thumb_root.resolve())
                except ValueError:
                    self.send_error(HTTPStatus.FORBIDDEN, "Invalid thumbnail path")
                    return

            if not thumb_path.is_file():
                self.send_error(HTTPStatus.NOT_FOUND, "Thumbnail file missing on disk")
                return

            ctype, _ = mimetypes.guess_type(str(thumb_path))
            data = thumb_path.read_bytes()
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", ctype or "image/jpeg")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            self.wfile.write(data)
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")

    def do_POST(self) -> None:
        parsed = urllib.parse.urlparse(self.path)
        parts = [p for p in parsed.path.split("/") if p]

        # POST /api/state
        if parts == ["api", "state"]:
            length = int(self.headers.get("Content-Length", "0") or 0)
            raw = self.rfile.read(min(length, 16384)) if length > 0 else b"{}"
            try:
                payload = json.loads(raw.decode("utf-8"))
            except Exception:
                self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
                return
            conn = open_db(self.db_path)
            try:
                save_reviewer_state(conn, payload)
            finally:
                conn.close()
            self.send_json(HTTPStatus.OK, {"ok": True})
            return

        # POST /api/photo/<id>/star
        if len(parts) == 4 and parts[0] == "api" and parts[1] == "photo" and parts[3] == "star" and parts[2].isdigit():
            photo_id = int(parts[2])
            length = int(self.headers.get("Content-Length", "0") or 0)
            delta = 1
            if length > 0:
                raw = self.rfile.read(min(length, 4096))
                try:
                    payload = json.loads(raw.decode("utf-8"))
                    delta = int(payload.get("delta", 1))
                except Exception:
                    self.send_json(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
                    return

            conn = open_db(self.db_path)
            try:
                if delta > 0:
                    cur = conn.execute(
                        """
                        UPDATE photos
                        SET starred = CASE
                            WHEN COALESCE(starred, 0) >= 5 THEN -1
                            ELSE COALESCE(starred, 0) + ?
                        END
                        WHERE id = ?
                        """,
                        (delta, photo_id),
                    )
                else:
                    cur = conn.execute(
                        """
                        UPDATE photos
                        SET starred = MAX(-1, COALESCE(starred, 0) + ?)
                        WHERE id = ?
                        """,
                        (delta, photo_id),
                    )
                if cur.rowcount == 0:
                    self.send_json(HTTPStatus.NOT_FOUND, {"error": "Photo not found"})
                    return
                conn.commit()
                row = conn.execute("SELECT starred FROM photos WHERE id = ?", (photo_id,)).fetchone()
                stats = query_stats(conn)
            finally:
                conn.close()

            self.send_json(HTTPStatus.OK, {"id": photo_id, "starred": row["starred"], "stats": stats})
            return

        self.send_error(HTTPStatus.NOT_FOUND, "Not found")


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Standalone web server for rapid photo viewing and starring.")
    parser.add_argument("--db", default=DEFAULT_DB_PATH, help=f"Path to photos.db (default: {DEFAULT_DB_PATH})")
    parser.add_argument(
        "--thumb-root",
        default=None,
        help="Optional root directory to restrict thumbnail serving (default: <db-dir>/thumbnails)",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"HTTP port (default: {DEFAULT_PORT})")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    args = parse_args(argv)
    db_path = Path(args.db).resolve()
    if not db_path.is_file():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 1

    thumb_root = Path(args.thumb_root).resolve() if args.thumb_root else (db_path.parent / "thumbnails").resolve()

    class BoundHandler(PhotoReviewerHandler):
        pass

    BoundHandler.db_path = db_path
    BoundHandler.thumb_root = thumb_root if thumb_root.exists() else None

    server = ThreadingHTTPServer((args.host, args.port), BoundHandler)
    print(f"Photo Reviewer running at http://{args.host}:{args.port}/")
    print(f"Using database: {db_path}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nShutting down.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())

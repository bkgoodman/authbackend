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
import io
import json
import mimetypes
import os
import random
import re
import sqlite3
import sys
import urllib.parse
import zipfile
from http import HTTPStatus
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

try:
    from PIL import Image, ImageOps
except ImportError:
    Image = None
    ImageOps = None


DEFAULT_DB_PATH = "/var/www/makerspace_photos/photos.db"
DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8686
DEFAULT_PAGE_SIZE = 20
COOKIE_NAME = "pr_state"
CAT_COOKIE_NAME = "pr_cat_state"
GUI_VERSION = "v1.18"

DEFAULT_CATEGORIES = [
    "Automotive",
    "Metal Fabrication",
    "Welding",
    "Plasma Cutting",
    "Laser Lab",
    "Woodworking",
    "Machine Shop",
    "Kitchen",
    "Science and Biology Lab",
    "Jewelry and Soft Metal Studio",
    "Shopbot Wood CNC Router",
    "Lapidary",
    "Pottery Studio",
    "Stained Glass Studio",
    "Kilnformed Glass Studio",
    "Kiln Room",
    "Darkroom",
    "Leatherwork",
    "Art Room",
    "Digital and Visual Arts",
    "Conference Room",
    "Textiles",
    "Audio/Visual Studio",
    "Classroom and Training Area",
    "Ham Radio Shack",
    "FIRST Robotics Area",
    "Large Project Workspace",
    "Painting, Powdercoating and Finishing Area",
    "Electronics and Computing",
    "3D Printing",
    "MakeIt Fest",
    "Community Events",
    "Riverwalk",
    "Blacksmithing",
]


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
      <span class="stats" style="font-size:11px;opacity:0.7;">__GUI_VERSION__</span>
      <span class="pos-badge" id="positionText">Images —</span>
      <span class="stats" id="statsText">Loading...</span>
    </div>
    <div class="controls">
      <label class="stats">
        Filter:
        <select id="filterSelect">
          <option value="zero" selected>0 Stars (Unreviewed)</option>
          <option value="one_star">1 Star Only (Curate)</option>
          <option value="starred">1+ Stars</option>
          <option value="two_plus">2+ Stars</option>
          <option value="rejected">-1 (Rejected)</option>
          <option value="all">All Photos</option>
        </select>
      </label>
      <label style="display:inline-flex; align-items:center; gap:5px; font-size:12.5px; color:var(--muted); cursor:pointer;" title="Show only photos without a category">
        <input type="checkbox" id="uncatOnlyChk">
        Uncategorized only
      </label>
      <form class="goto-wrap" id="searchForm">
        <input type="text" id="searchInput" placeholder="Search name/path..." title="Filter by filename or folder path" style="width:155px;background:var(--card);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:6px 8px;font-size:13px;">
        <button type="submit">Find</button>
        <button type="button" id="searchClearBtn" title="Clear search">✕</button>
      </form>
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
      <button id="markReviewedBtn" title="Demote all 0-star photos to -1 so future imports stand out at 0 stars">Mark All 0★ → -1</button>
      <button id="promoteAllBtn" title="Promote all 1-star photos to 2 stars">Promote All 1★ → 2★</button>
      <a href="/categorize" style="text-decoration:none;"><button type="button" title="Categorize starred photos">Categorize Starred →</button></a>
      <a href="/rank" style="text-decoration:none;"><button type="button" title="Rank photos within categories">Rank Categories →</button></a>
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
      uncatOnly: false,
      search: "",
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
    const markReviewedBtn = document.getElementById("markReviewedBtn");
    const promoteAllBtn = document.getElementById("promoteAllBtn");
    const filterSelect = document.getElementById("filterSelect");
    const uncatOnlyChk = document.getElementById("uncatOnlyChk");
    const searchForm = document.getElementById("searchForm");
    const searchInput = document.getElementById("searchInput");
    const searchClearBtn = document.getElementById("searchClearBtn");
    const pageSizeSelect = document.getElementById("pageSizeSelect");
    const gotoForm = document.getElementById("gotoForm");
    const gotoInput = document.getElementById("gotoInput");

    function buildQuery(afterId, index = null) {
      const params = new URLSearchParams({
        filter: state.filter,
        limit: String(state.pageSize),
      });
      if (state.uncatOnly) params.set("uncat", "1");
      if (state.search) params.set("q", state.search);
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
        emptyEl.textContent = state.uncatOnly
          ? "That's all! All matching photos are already categorized."
          : "No photos match this filter (or you reached the end). Click Restart to return to the start.";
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
      const payload = {
        filter: state.filter,
        uncat_only: state.uncatOnly,
        search: state.search,
        page_size: state.pageSize,
        after_id: state.currentAfterId,
        history_stack: state.historyStack.slice(-50),
      };
      const encoded = encodeURIComponent(JSON.stringify(payload));
      document.cookie = `${"pr_state"}=${encoded}; Path=/; Max-Age=31536000; SameSite=Lax`;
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

    markReviewedBtn.addEventListener("click", async () => {
      const zeroCount = state.currentPage && state.currentPage.stats ? state.currentPage.stats.zero_stars : "?";
      if (!confirm(`Demote all ${zeroCount} unreviewed (0★) photos to -1?\n\nNew future imports will start at 0★ so you can easily filter only new photos.`)) {
        return;
      }
      const res = await fetch("/api/mark_all_reviewed", { method: "POST" });
      if (res.ok) {
        const out = await res.json();
        alert(`Marked ${out.updated} photos as -1 (reviewed).`);
        restart();
      }
    });

    promoteAllBtn.addEventListener("click", async () => {
      if (!confirm("Promote all current 1-star photos to 2-star?")) {
        return;
      }
      const res = await fetch("/api/promote_1_to_2", { method: "POST" });
      if (res.ok) {
        const out = await res.json();
        alert(`Promoted ${out.updated} photos from 1★ to 2★.`);
        restart();
      }
    });

    filterSelect.addEventListener("change", () => {
      state.filter = filterSelect.value;
      restart();
    });

    uncatOnlyChk.addEventListener("change", () => {
      state.uncatOnly = uncatOnlyChk.checked;
      restart();
    });

    searchForm.addEventListener("submit", (e) => {
      e.preventDefault();
      state.search = searchInput.value.trim();
      restart();
    });

    searchClearBtn.addEventListener("click", () => {
      searchInput.value = "";
      if (state.search !== "") {
        state.search = "";
        restart();
      }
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
          if (typeof saved.uncat_only === "boolean") {
            state.uncatOnly = saved.uncat_only;
            uncatOnlyChk.checked = saved.uncat_only;
          }
          if (typeof saved.search === "string") {
            state.search = saved.search;
            searchInput.value = saved.search;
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


CATEGORIZE_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Categorize Starred Photos</title>
  <style>
    :root {
      --bg: #111317;
      --panel: #1a1e24;
      --card: #20252d;
      --card-hover: #282e38;
      --text: #e8ecf1;
      --muted: #98a2b3;
      --accent: #f5b942;
      --green: #3fb950;
      --green-bg: rgba(63, 185, 80, 0.16);
      --blue: #4c8dff;
      --border: #2d3440;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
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
      gap: 10px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 600;
      font-size: 15px;
    }
    .pos-badge {
      font-size: 13px;
      font-weight: 600;
      padding: 4px 10px;
      border-radius: 6px;
      background: rgba(255,255,255,0.06);
      border: 1px solid var(--border);
    }
    .controls {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      gap: 8px;
    }
    select, button, input[type="number"], input[type="text"] {
      background: var(--card);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 6px 10px;
      font-size: 13px;
    }
    select, button { cursor: pointer; }
    input[type="number"] { width: 80px; }
    button:hover:not(:disabled) {
      background: var(--card-hover);
      border-color: #455063;
    }
    button:disabled { opacity: 0.45; cursor: default; }
    button.primary {
      background: var(--blue);
      border-color: var(--blue);
      color: #fff;
      font-weight: 600;
      padding: 7px 16px;
    }
    .goto-wrap { display: inline-flex; align-items: center; gap: 4px; }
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
      display: grid;
      grid-template-columns: minmax(320px, 1fr) 520px;
      gap: 16px;
      padding: 14px 18px;
      height: calc(100vh - 58px);
    }
    @media (max-width: 1000px) {
      main { grid-template-columns: 1fr; height: auto; }
    }
    .preview-pane {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px;
      display: flex;
      flex-direction: column;
      align-items: center;
      justify-content: space-between;
      min-height: 0;
    }
    .img-box {
      flex: 1;
      width: 100%;
      min-height: 0;
      display: flex;
      align-items: center;
      justify-content: center;
      background: #0b0d10;
      border-radius: 8px;
      overflow: hidden;
    }
    .img-box img {
      max-width: 100%;
      max-height: 100%;
      object-fit: contain;
    }
    .photo-info {
      width: 100%;
      margin-top: 10px;
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      font-size: 13px;
    }
    .photo-meta {
      color: var(--muted);
      font-size: 12px;
    }
    .cat-pill {
      padding: 4px 10px;
      border-radius: 999px;
      font-weight: 600;
      font-size: 13px;
      border: 1px solid var(--border);
      background: var(--card);
      color: var(--muted);
    }
    .cat-pill.assigned {
      color: #7ee787;
      border-color: var(--green);
      background: var(--green-bg);
    }
    .cat-pane {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 12px;
      display: flex;
      flex-direction: column;
      gap: 10px;
      min-height: 0;
    }
    .cat-tools {
      display: flex;
      gap: 8px;
      align-items: center;
    }
    .recent-section {
      display: flex;
      flex-direction: column;
      gap: 6px;
      padding-bottom: 8px;
      border-bottom: 1px solid var(--border);
    }
    .section-label {
      font-size: 11px;
      font-weight: 600;
      text-transform: uppercase;
      letter-spacing: 0.04em;
      color: var(--muted);
    }
    .recent-grid {
      flex: 0 0 auto;
      overflow: visible;
    }
    .cat-tools input[type="text"] {
      flex: 1;
    }
    .key-buffer {
      font-family: monospace;
      font-size: 12px;
      padding: 4px 8px;
      border-radius: 6px;
      background: var(--card);
      border: 1px solid var(--border);
      color: var(--accent);
      min-width: 78px;
      text-align: center;
    }
    .cat-grid {
      flex: 1;
      overflow-y: auto;
      display: grid;
      grid-template-columns: repeat(2, minmax(0, 1fr));
      gap: 6px;
      align-content: start;
      padding-right: 4px;
    }
    .cat-btn {
      display: flex;
      align-items: center;
      gap: 8px;
      text-align: left;
      padding: 7px 9px;
      border-radius: 6px;
      background: var(--card);
      border: 1px solid var(--border);
      color: var(--text);
      font-size: 12.5px;
      line-height: 1.25;
    }
    .cat-btn:hover {
      background: var(--card-hover);
      border-color: #4b5568;
    }
    .cat-btn.active {
      background: var(--green-bg);
      border-color: var(--green);
      color: #fff;
      font-weight: 600;
    }
    .cat-num {
      font-family: monospace;
      font-size: 11.5px;
      font-weight: 700;
      color: var(--accent);
      background: rgba(0,0,0,0.3);
      padding: 2px 5px;
      border-radius: 4px;
      flex-shrink: 0;
    }
    .new-cat-form {
      display: flex;
      gap: 6px;
      border-top: 1px solid var(--border);
      padding-top: 10px;
    }
    .new-cat-form input { flex: 1; }
    .hint {
      font-size: 11.5px;
      color: var(--muted);
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <a href="/" style="text-decoration:none;"><button type="button">← Reviewer</button></a>
      <span>Categorize Starred</span>
      <span style="font-size:11px;color:var(--muted);opacity:0.7;">__GUI_VERSION__</span>
      <span class="pos-badge" id="positionText">Photo —</span>
    </div>
    <div class="controls">
      <select id="filterSelect">
        <option value="starred" selected>All Starred</option>
        <option value="starred_uncat">Uncategorized Starred</option>
      </select>
      <form class="goto-wrap" id="gotoForm">
        <input type="number" id="gotoInput" min="1" placeholder="Go to #">
        <button type="submit">Go</button>
      </form>
      <label style="display:inline-flex; align-items:center; gap:5px; font-size:12.5px; color:var(--muted); cursor:pointer;" title="Automatically advance to Next photo when clicking a category button">
        <input type="checkbox" id="autoNextChk" checked>
        Auto-next on click
      </label>
      <span class="prefetch-badge" id="prefetchBadge">Prefetch: idle</span>
      <a href="/rank" style="text-decoration:none;"><button type="button">Rank Categories →</button></a>
      <button id="restartBtn">Restart</button>
      <button id="prevBtn" disabled>← Prev</button>
      <button id="nextBtn" class="primary" disabled>Next →</button>
    </div>
  </header>

  <main>
    <section class="preview-pane">
      <div class="img-box" id="imgBox">
        <span style="color:var(--muted);">Loading...</span>
      </div>
      <div class="photo-info">
        <div>
          <div id="photoTitle" style="font-weight:600;">—</div>
          <div id="photoMeta" class="photo-meta">—</div>
        </div>
        <div style="display:flex; align-items:center; gap:8px;">
          <span class="cat-pill" id="currentCatPill">Uncategorized</span>
          <button type="button" id="clearCatBtn" title="Clear category (Backspace)">Clear</button>
        </div>
      </div>
    </section>

    <section class="cat-pane">
      <div class="cat-tools">
        <input type="text" id="catSearch" placeholder="Type / to filter categories...">
        <span class="key-buffer" id="keyBuffer">Keys: __</span>
      </div>
      <div class="recent-section" id="recentSection" style="display:none;">
        <div class="section-label">Recently Used</div>
        <div class="cat-grid recent-grid" id="recentBar"></div>
      </div>
      <div class="section-label">All Categories</div>
      <div class="cat-grid" id="catGrid"></div>
      <form class="new-cat-form" id="newCatForm">
        <input type="text" id="newCatInput" placeholder="New category name...">
        <button type="submit">+ Add &amp; Assign</button>
      </form>
      <div class="hint">
        Type <strong>2 digits</strong> (e.g. <code>06</code>) or click a category to assign.
        Press <strong>Enter</strong> or <strong>→</strong> for Next. Press <strong>/</strong> to search categories.
      </div>
    </section>
  </main>

  <script>
    const state = {
      filter: "starred",
      historyStack: [0],
      currentAfterId: 0,
      currentItem: null,
      hasMore: false,
      nextAfterId: null,
      categories: [],
      recentCats: JSON.parse(localStorage.getItem("pr_recent_cats") || "[]"),
      justAssigned: false,
      prefetched: null,
      prefetchInFlight: null,
      digitBuffer: "",
      digitTimer: null,
    };

    const positionEl = document.getElementById("positionText");
    const filterSelect = document.getElementById("filterSelect");
    const gotoForm = document.getElementById("gotoForm");
    const gotoInput = document.getElementById("gotoInput");
    const prefetchBadge = document.getElementById("prefetchBadge");
    const restartBtn = document.getElementById("restartBtn");
    const prevBtn = document.getElementById("prevBtn");
    const nextBtn = document.getElementById("nextBtn");
    const imgBox = document.getElementById("imgBox");
    const photoTitle = document.getElementById("photoTitle");
    const photoMeta = document.getElementById("photoMeta");
    const currentCatPill = document.getElementById("currentCatPill");
    const clearCatBtn = document.getElementById("clearCatBtn");
    const catSearch = document.getElementById("catSearch");
    const recentSection = document.getElementById("recentSection");
    const recentBar = document.getElementById("recentBar");
    const keyBufferEl = document.getElementById("keyBuffer");
    const autoNextChk = document.getElementById("autoNextChk");

    try {
      const savedAutoNext = localStorage.getItem("pr_auto_next");
      if (savedAutoNext !== null) autoNextChk.checked = savedAutoNext === "1";
    } catch (e) {}
    autoNextChk.addEventListener("change", () => {
      try {
        localStorage.setItem("pr_auto_next", autoNextChk.checked ? "1" : "0");
      } catch (e) {}
    });
    const catGrid = document.getElementById("catGrid");
    const newCatForm = document.getElementById("newCatForm");
    const newCatInput = document.getElementById("newCatInput");

    function saveCatCookie() {
      const payload = {
        filter: state.filter,
        after_id: state.currentAfterId,
        history_stack: state.historyStack.slice(-50),
      };
      document.cookie = `pr_cat_state=${encodeURIComponent(JSON.stringify(payload))}; Path=/; Max-Age=31536000; SameSite=Lax`;
    }

    function buildQuery(afterId, index = null) {
      const params = new URLSearchParams({ filter: state.filter, limit: "1" });
      if (index !== null && index >= 1) {
        params.set("index", String(index));
      } else {
        params.set("after_id", String(afterId));
      }
      return "/api/photos?" + params.toString();
    }

    async function fetchSingle(afterId, index = null) {
      const res = await fetch(buildQuery(afterId, index));
      if (!res.ok) throw new Error("Fetch failed");
      return await res.json();
    }

    function startPrefetch(nextAfterId) {
      if (!nextAfterId) {
        state.prefetched = null;
        prefetchBadge.textContent = "Prefetch: end";
        prefetchBadge.classList.add("ready");
        return;
      }
      const token = Symbol("cat_prefetch");
      state.prefetchInFlight = token;
      const targetFilter = state.filter;
      prefetchBadge.textContent = "Prefetching...";
      prefetchBadge.classList.remove("ready");

      fetchSingle(nextAfterId).then((data) => {
        if (state.prefetchInFlight !== token) return;
        const entry = { afterId: nextAfterId, filter: targetFilter, data, ready: false };
        state.prefetched = entry;
        if (data.items && data.items[0]) {
          const img = new Image();
          const done = () => {
            if (state.prefetched !== entry) return;
            entry.ready = true;
            prefetchBadge.textContent = "Next ready";
            prefetchBadge.classList.add("ready");
          };
          img.onload = () => (img.decode ? img.decode().catch(() => {}).finally(done) : done());
          img.onerror = done;
          img.src = data.items[0].thumb_url;
        } else {
          entry.ready = true;
          prefetchBadge.textContent = "Prefetch: end";
          prefetchBadge.classList.add("ready");
        }
      }).catch(() => {
        if (state.prefetchInFlight === token) prefetchBadge.textContent = "Prefetch: err";
      });
    }

    function buildCatButton(cat, idx, activeCat) {
      const num = String(idx + 1).padStart(2, "0");
      const btn = document.createElement("button");
      btn.type = "button";
      btn.className = "cat-btn" + (activeCat === cat.name ? " active" : "");

      const numSpan = document.createElement("span");
      numSpan.className = "cat-num";
      numSpan.textContent = num;

      const nameSpan = document.createElement("span");
      nameSpan.textContent = cat.name;

      btn.appendChild(numSpan);
      btn.appendChild(nameSpan);
      btn.addEventListener("click", () => assignCategory(cat.name, autoNextChk.checked));
      return btn;
    }

    function renderCategories() {
      const q = catSearch.value.trim().toLowerCase();
      const activeCat = state.currentItem ? state.currentItem.category : null;
      catGrid.replaceChildren();

      state.categories.forEach((cat, idx) => {
        if (q && !cat.name.toLowerCase().includes(q)) return;
        catGrid.appendChild(buildCatButton(cat, idx, activeCat));
      });
    }

    function renderRecent() {
      const activeCat = state.currentItem ? state.currentItem.category : null;
      recentBar.replaceChildren();

      const recentSet = new Set(state.recentCats);
      const ordered = [];
      state.categories.forEach((cat, idx) => {
        if (recentSet.has(cat.name)) ordered.push({ cat, idx });
      });

      if (!ordered.length) {
        recentSection.style.display = "none";
        return;
      }

      recentSection.style.display = "flex";
      for (const { cat, idx } of ordered) {
        recentBar.appendChild(buildCatButton(cat, idx, activeCat));
      }
    }

    function recordRecent(catName) {
      if (!catName) return;
      state.recentCats = [catName, ...state.recentCats.filter((c) => c !== catName)].slice(0, 6);
      try {
        localStorage.setItem("pr_recent_cats", JSON.stringify(state.recentCats));
      } catch (e) {}
      renderRecent();
    }

    function updateCategoryDisplay(catName) {
      if (state.currentItem) state.currentItem.category = catName;
      if (catName) {
        currentCatPill.textContent = catName;
        currentCatPill.classList.add("assigned");
      } else {
        currentCatPill.textContent = "Uncategorized";
        currentCatPill.classList.remove("assigned");
      }
      renderCategories();
      renderRecent();
    }

    async function assignCategory(catName, advanceAfter = false) {
      if (!state.currentItem) return;
      const prev = state.currentItem.category;
      state.justAssigned = Boolean(catName);
      if (catName) recordRecent(catName);
      updateCategoryDisplay(catName);
      try {
        const res = await fetch(`/api/photo/${state.currentItem.id}/category`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({ category: catName }),
        });
        if (!res.ok) throw new Error("Save failed");
        const out = await res.json();
        updateCategoryDisplay(out.category);
        if (advanceAfter && state.hasMore) {
          goNext();
        }
      } catch (e) {
        updateCategoryDisplay(prev);
      }
    }

    function renderPhoto(data) {
      state.hasMore = Boolean(data.has_more);
      state.nextAfterId = data.next_after_id;
      prevBtn.disabled = state.historyStack.length <= 1;
      nextBtn.disabled = !state.hasMore;

      if (!data.items || data.items.length === 0) {
        state.currentItem = null;
        positionEl.textContent = `Photo 0 of ${data.total_matching || 0}`;
        const emptyMsg = state.filter === "starred_uncat"
          ? "That's all! All starred photos are already categorized."
          : "No starred photos match this filter.";
        imgBox.innerHTML = `<span style="color:var(--muted);">${emptyMsg}</span>`;
        photoTitle.textContent = "—";
        photoMeta.textContent = "—";
        updateCategoryDisplay(null);
        state.prefetched = null;
        return;
      }

      const item = data.items[0];
      state.currentItem = item;
      positionEl.textContent = `Photo ${data.start_index} of ${data.total_matching}`;

      const img = document.createElement("img");
      img.src = item.thumb_url;
      img.alt = item.file_name;
      imgBox.replaceChildren(img);

      photoTitle.textContent = item.folder_name ? `${item.folder_name}/${item.file_name}` : item.file_name;
      photoMeta.textContent = `★ ${item.starred} · ${item.size_human}` + (item.resolution ? ` · ${item.resolution}` : "");
      updateCategoryDisplay(item.category || null);

      if (data.has_more && data.next_after_id) {
        startPrefetch(data.next_after_id);
      } else {
        state.prefetched = null;
        prefetchBadge.textContent = "Prefetch: end";
        prefetchBadge.classList.add("ready");
      }

      state.justAssigned = false;
      state.digitBuffer = "";
      keyBufferEl.textContent = "Keys: __";
      catSearch.focus();
      catSearch.select();
    }

    async function loadPhoto(afterId, persist = true) {
      if (persist) saveCatCookie();
      const p = state.prefetched;
      if (p && p.afterId === afterId && p.filter === state.filter) {
        const cached = p.data;
        state.prefetched = null;
        renderPhoto(cached);
        return;
      }
      state.prefetched = null;
      const data = await fetchSingle(afterId);
      renderPhoto(data);
    }

    function goNext() {
      if (!state.hasMore || !state.nextAfterId) return;
      state.historyStack.push(state.nextAfterId);
      state.currentAfterId = state.nextAfterId;
      loadPhoto(state.nextAfterId, true);
    }

    function goPrev() {
      if (state.historyStack.length <= 1) return;
      state.historyStack.pop();
      const prevId = state.historyStack[state.historyStack.length - 1];
      state.currentAfterId = prevId;
      loadPhoto(prevId, true);
    }

    function restart() {
      state.historyStack = [0];
      state.currentAfterId = 0;
      state.prefetched = null;
      loadPhoto(0, true);
    }

    gotoForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const idx = Number(gotoInput.value);
      if (!Number.isFinite(idx) || idx < 1) return;
      state.prefetched = null;
      const data = await fetchSingle(0, Math.floor(idx));
      const newAfterId = data.current_after_id || 0;
      state.currentAfterId = newAfterId;
      state.historyStack = newAfterId > 0 ? [0, newAfterId] : [0];
      saveCatCookie();
      renderPhoto(data);
    });

    newCatForm.addEventListener("submit", async (e) => {
      e.preventDefault();
      const name = newCatInput.value.trim();
      if (!name) return;
      const res = await fetch("/api/categories", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ name }),
      });
      if (res.ok) {
        const out = await res.json();
        state.categories = out.categories;
        newCatInput.value = "";
        await assignCategory(out.name);
      }
    });

    function handleDigitKey(digit) {
      if (state.digitTimer) clearTimeout(state.digitTimer);
      state.digitBuffer += digit;
      keyBufferEl.textContent = `Keys: ${state.digitBuffer.padEnd(2, "_")}`;
      if (state.digitBuffer.length >= 2) {
        const num = parseInt(state.digitBuffer.slice(0, 2), 10);
        state.digitBuffer = "";
        setTimeout(() => { keyBufferEl.textContent = "Keys: __"; }, 350);
        if (num === 0) {
          assignCategory(null);
        } else if (num >= 1 && num <= state.categories.length) {
          assignCategory(state.categories[num - 1].name);
        }
        catSearch.value = "";
        renderCategories();
        return true;
      } else {
        state.digitTimer = setTimeout(() => {
          state.digitBuffer = "";
          keyBufferEl.textContent = "Keys: __";
        }, 1200);
        return false;
      }
    }

    catSearch.addEventListener("input", () => {
      state.justAssigned = false;
      if (!/^[0-9]*$/.test(catSearch.value)) {
        state.digitBuffer = "";
        keyBufferEl.textContent = "Keys: __";
      }
      renderCategories();
    });
    catSearch.addEventListener("keydown", (e) => {
      if (e.key === "Enter") {
        e.preventDefault();
        const q = catSearch.value.trim().toLowerCase();
        if (!q || state.justAssigned) {
          goNext();
          return;
        }
        const match = state.categories.find((c) => c.name.toLowerCase().includes(q));
        if (match) {
          assignCategory(match.name);
          state.digitBuffer = "";
          keyBufferEl.textContent = "Keys: __";
          catSearch.focus();
          catSearch.select();
        }
      } else if (e.key === "Escape") {
        catSearch.value = "";
        state.justAssigned = false;
        state.digitBuffer = "";
        keyBufferEl.textContent = "Keys: __";
        renderCategories();
      } else if (e.key === "ArrowRight" && catSearch.value === "") {
        e.preventDefault();
        goNext();
      } else if (e.key === "ArrowLeft" && catSearch.value === "") {
        e.preventDefault();
        goPrev();
      } else if (/^[0-9]$/.test(e.key)) {
        const allSelected =
          catSearch.selectionStart === 0 &&
          catSearch.selectionEnd === catSearch.value.length &&
          catSearch.value.length > 0;
        const effectiveVal = allSelected ? "" : catSearch.value;
        if (/^[0-9]?$/.test(effectiveVal)) {
          if (allSelected) catSearch.value = "";
          const completed = handleDigitKey(e.key);
          if (completed) {
            e.preventDefault();
          }
        }
      }
    });

    document.addEventListener("keydown", (e) => {
      if (e.target.tagName === "INPUT" || e.target.tagName === "TEXTAREA" || e.target.tagName === "SELECT") {
        return;
      }
      if (e.key === "/") {
        e.preventDefault();
        catSearch.focus();
        return;
      }
      if (e.key === "Enter" || e.key === "ArrowRight") {
        e.preventDefault();
        goNext();
        return;
      }
      if (e.key === "ArrowLeft") {
        e.preventDefault();
        goPrev();
        return;
      }
      if (e.key === "Backspace" || e.key === "Delete") {
        e.preventDefault();
        assignCategory(null);
        return;
      }
      if (/^[0-9]$/.test(e.key)) {
        e.preventDefault();
        handleDigitKey(e.key);
      }
    });

    nextBtn.addEventListener("click", goNext);
    prevBtn.addEventListener("click", goPrev);
    restartBtn.addEventListener("click", restart);
    clearCatBtn.addEventListener("click", () => assignCategory(null));
    filterSelect.addEventListener("change", () => {
      state.filter = filterSelect.value;
      restart();
    });

    uncatOnlyChk.addEventListener("change", () => {
      state.uncatOnly = uncatOnlyChk.checked;
      restart();
    });

    searchForm.addEventListener("submit", (e) => {
      e.preventDefault();
      state.search = searchInput.value.trim();
      restart();
    });

    searchClearBtn.addEventListener("click", () => {
      searchInput.value = "";
      if (state.search !== "") {
        state.search = "";
        restart();
      }
    });

    async function init() {
      const [catRes, stateRes] = await Promise.all([
        fetch("/api/categories"),
        fetch("/api/cat_state"),
      ]);
      if (catRes.ok) {
        const catData = await catRes.json();
        state.categories = catData.categories || [];
      }
      if (stateRes.ok) {
        const saved = await stateRes.json();
        if (saved.filter) {
          state.filter = saved.filter;
          filterSelect.value = saved.filter;
        }
        if (Array.isArray(saved.history_stack) && saved.history_stack.length > 0) {
          state.historyStack = saved.history_stack.map(Number);
        }
        if (typeof saved.after_id === "number") {
          state.currentAfterId = saved.after_id;
        }
      }
      renderCategories();
      loadPhoto(state.currentAfterId, false);
    }

    init();
  </script>
</body>
</html>
"""


RANK_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>Rank Photos by Category</title>
  <style>
    :root {
      --bg: #111317;
      --panel: #1a1e24;
      --card: #20252d;
      --card-hover: #282e38;
      --text: #e8ecf1;
      --muted: #98a2b3;
      --accent: #f5b942;
      --blue: #4c8dff;
      --border: #2d3440;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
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
      gap: 10px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 600;
      font-size: 15px;
    }
    button {
      background: var(--card);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 6px 10px;
      font-size: 12.5px;
      cursor: pointer;
    }
    button:hover:not(:disabled) {
      background: var(--card-hover);
      border-color: #4b5568;
    }
    button:disabled { opacity: 0.4; cursor: default; }
    main {
      display: grid;
      grid-template-columns: 300px 1fr;
      gap: 14px;
      padding: 14px 18px;
      height: calc(100vh - 58px);
    }
    @media (max-width: 900px) {
      main { grid-template-columns: 1fr; height: auto; }
    }
    .sidebar {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .cat-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 7px 10px;
      border-radius: 6px;
      background: transparent;
      border: 1px solid transparent;
      color: var(--text);
      text-align: left;
      font-size: 13px;
      flex-shrink: 0;
    }
    .cat-row:hover {
      background: var(--card);
    }
    .cat-row.active {
      background: rgba(76, 141, 255, 0.16);
      border-color: var(--blue);
      font-weight: 600;
    }
    .cat-row.empty {
      color: var(--muted);
      opacity: 0.6;
    }
    .count-badge {
      font-size: 11.5px;
      padding: 2px 7px;
      border-radius: 999px;
      background: var(--card);
      border: 1px solid var(--border);
      color: var(--muted);
    }
    .cat-row.active .count-badge {
      color: #fff;
      border-color: var(--blue);
    }
    .content {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .content-header {
      display: flex;
      flex-wrap: wrap;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      border-bottom: 1px solid var(--border);
      padding-bottom: 10px;
    }
    .rank-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(230px, 1fr));
      gap: 12px;
    }
    .rank-card {
      background: var(--card);
      border: 2px solid var(--border);
      border-radius: 8px;
      overflow: hidden;
      display: flex;
      flex-direction: column;
      cursor: grab;
    }
    .rank-card.drag-over {
      border-color: var(--blue);
      box-shadow: 0 0 0 2px rgba(76, 141, 255, 0.35);
    }
    .thumb-wrap {
      width: 100%;
      aspect-ratio: 1 / 1;
      background: #0b0d10;
      display: flex;
      align-items: center;
      justify-content: center;
      position: relative;
    }
    .thumb-wrap img {
      max-width: 100%;
      max-height: 100%;
      object-fit: contain;
      pointer-events: none;
    }
    .rank-badge {
      position: absolute;
      top: 8px;
      left: 8px;
      background: rgba(17, 19, 23, 0.9);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 2px 8px;
      font-size: 12px;
      font-weight: 700;
      color: var(--accent);
    }
    .star-badge {
      position: absolute;
      top: 8px;
      right: 8px;
      background: rgba(17, 19, 23, 0.9);
      border: 1px solid var(--accent);
      border-radius: 999px;
      padding: 2px 8px;
      font-size: 12px;
      font-weight: 700;
      color: var(--accent);
    }
    .card-body {
      padding: 8px 10px;
      display: flex;
      flex-direction: column;
      gap: 6px;
    }
    .card-name {
      font-size: 12.5px;
      font-weight: 600;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .card-actions {
      display: flex;
      flex-wrap: wrap;
      gap: 4px;
    }
    .card-actions button {
      padding: 3px 7px;
      font-size: 11.5px;
    }
    .card-actions button.danger {
      color: #ff8a8a;
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <a href="/" style="text-decoration:none;"><button type="button">← Reviewer</button></a>
      <a href="/categorize" style="text-decoration:none;"><button type="button">← Categorize</button></a>
      <span>Rank by Category</span>
      <span style="font-size:11px;color:var(--muted);opacity:0.7;">__GUI_VERSION__</span>
    </div>
    <div style="display:flex;align-items:center;gap:12px;font-size:12.5px;color:var(--muted);">
      <span>Drag cards to reorder, or use <strong>⤒ Top</strong> / <strong>↑</strong> / <strong>↓</strong> / <strong>⤓ Bot</strong>. Changes save automatically.</span>
      <button type="button" id="exportBtn">Export Counts (Text)</button>
    </div>
  </header>

  <main>
    <aside class="sidebar" id="catList"></aside>
    <section class="content">
      <div class="content-header">
        <div>
          <strong id="selectedCatTitle">Select a category</strong>
          <span id="selectedCatCount" style="color:var(--muted);font-size:13px;margin-left:8px;"></span>
        </div>
        <div style="display:flex;align-items:center;gap:10px;">
          <a id="downloadZipLink" href="#" style="text-decoration:none;display:none;"><button type="button">Download Zip</button></a>
          <span id="saveStatus" style="font-size:12px;color:var(--muted);"></span>
        </div>
      </div>
      <div class="rank-grid" id="rankGrid"></div>
    </section>
  </main>

  <div id="exportModal" style="display:none; position:fixed; inset:0; z-index:50; background:rgba(0,0,0,0.7); align-items:center; justify-content:center; padding:20px;">
    <div style="background:var(--panel); border:1px solid var(--border); border-radius:10px; width:min(560px, 100%); padding:16px; display:flex; flex-direction:column; gap:10px;">
      <div style="display:flex; justify-content:space-between; align-items:center;">
        <strong>Category Counts</strong>
        <label style="font-size:12.5px; color:var(--muted); display:inline-flex; align-items:center; gap:5px; cursor:pointer;">
          <input type="checkbox" id="exportIncludeZero" checked>
          Include 0-count
        </label>
      </div>
      <textarea id="exportText" readonly rows="16" style="width:100%; background:#0b0d10; color:var(--text); border:1px solid var(--border); border-radius:6px; padding:10px; font-family:monospace; font-size:12.5px; resize:vertical;"></textarea>
      <div style="display:flex; justify-content:flex-end; gap:8px;">
        <button type="button" id="copyExportBtn">Copy</button>
        <button type="button" id="closeExportBtn">Close</button>
      </div>
    </div>
  </div>

  <div id="cropModal" style="display:none; position:fixed; inset:0; z-index:60; background:rgba(0,0,0,0.82); align-items:center; justify-content:center; padding:18px;">
    <div style="background:var(--panel); border:1px solid var(--border); border-radius:10px; max-width:92vw; max-height:92vh; padding:14px; display:flex; flex-direction:column; gap:10px;">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:12px; flex-wrap:wrap;">
        <strong id="cropTitle">Crop Photo</strong>
        <div style="display:flex; align-items:center; gap:8px; font-size:12.5px; color:var(--muted);">
          <label>Aspect:
            <select id="cropAspect" style="background:var(--card); color:var(--text); border:1px solid var(--border); border-radius:4px; padding:3px 6px;">
              <option value="free" selected>Free</option>
              <option value="1.7778">16:9 (Carousel)</option>
              <option value="1.3333">4:3</option>
              <option value="1">1:1 (Square)</option>
            </select>
          </label>
          <span id="cropDims">Drag on image to select crop</span>
        </div>
      </div>
      <div id="cropStage" style="position:relative; display:inline-block; align-self:center; max-width:86vw; max-height:72vh; overflow:hidden; background:#0b0d10; border-radius:6px; user-select:none; cursor:crosshair;">
        <img id="cropImg" draggable="false" style="display:block; max-width:86vw; max-height:72vh; object-fit:contain;">
        <div id="cropBox" style="display:none; position:absolute; border:2px solid var(--accent); box-shadow:0 0 0 9999px rgba(0,0,0,0.55); pointer-events:none;"></div>
      </div>
      <div style="display:flex; justify-content:space-between; align-items:center; gap:8px;">
        <span id="cropStatus" style="font-size:12px; color:var(--muted);"></span>
        <div style="display:flex; gap:8px;">
          <button type="button" id="cropResetBtn">Reset Selection</button>
          <button type="button" id="cropCancelBtn">Cancel</button>
          <button type="button" id="cropApplyBtn" style="background:var(--blue); border-color:var(--blue); color:#fff; font-weight:600;" disabled>Apply Crop</button>
        </div>
      </div>
    </div>
  </div>

  <script>
    const state = {
      categories: [],
      selectedCategory: null,
      photos: [],
      dragIndex: null,
    };

    const catListEl = document.getElementById("catList");
    const rankGridEl = document.getElementById("rankGrid");
    const selectedTitleEl = document.getElementById("selectedCatTitle");
    const selectedCountEl = document.getElementById("selectedCatCount");
    const saveStatusEl = document.getElementById("saveStatus");
    const downloadZipLink = document.getElementById("downloadZipLink");

    async function loadCategoryCounts(selectFirst = false) {
      try {
        const res = await fetch("/api/category_counts");
        if (!res.ok) {
          saveStatusEl.textContent = `Error loading categories (HTTP ${res.status})`;
          return;
        }
        const data = await res.json();
        state.categories = data.categories || [];
        renderSidebar();

        if (!state.categories.length) {
          catListEl.textContent = "No categories found in DB.";
          return;
        }

        if (selectFirst && !state.selectedCategory) {
          const firstNonEmpty = state.categories.find((c) => c.count > 0) || state.categories[0];
          if (firstNonEmpty) selectCategory(firstNonEmpty.name);
        }
      } catch (err) {
        saveStatusEl.textContent = "Error loading categories: " + err.message;
      }
    }

    function renderSidebar() {
      catListEl.replaceChildren();
      for (const c of state.categories) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "cat-row" +
          (state.selectedCategory === c.name ? " active" : "") +
          (c.count === 0 ? " empty" : "");

        const nameSpan = document.createElement("span");
        nameSpan.textContent = c.name;

        const badge = document.createElement("span");
        badge.className = "count-badge";
        badge.textContent = String(c.count);

        btn.appendChild(nameSpan);
        btn.appendChild(badge);
        btn.addEventListener("click", () => selectCategory(c.name));
        catListEl.appendChild(btn);
      }
    }

    async function selectCategory(catName) {
      state.selectedCategory = catName;
      renderSidebar();
      selectedTitleEl.textContent = catName;
      saveStatusEl.textContent = "Loading...";
      const params = new URLSearchParams({ category: catName });
      const res = await fetch("/api/category_photos?" + params.toString());
      if (!res.ok) return;
      const data = await res.json();
      state.photos = data.items || [];
      selectedCountEl.textContent = `(${state.photos.length} starred photos)`;
      saveStatusEl.textContent = "";
      if (state.photos.length > 0) {
        downloadZipLink.href = "/api/category_zip?" + new URLSearchParams({ category: catName }).toString();
        downloadZipLink.style.display = "inline-block";
      } else {
        downloadZipLink.style.display = "none";
      }
      renderGrid();
    }

    async function saveOrder() {
      if (!state.selectedCategory) return;
      saveStatusEl.textContent = "Saving order...";
      const res = await fetch("/api/category/reorder", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({
          category: state.selectedCategory,
          photo_ids: state.photos.map((p) => p.id),
        }),
      });
      saveStatusEl.textContent = res.ok ? "Saved" : "Error saving";
    }

    function moveItem(fromIdx, toIdx) {
      if (fromIdx === toIdx || fromIdx < 0 || toIdx < 0 || fromIdx >= state.photos.length || toIdx >= state.photos.length) {
        return;
      }
      const [item] = state.photos.splice(fromIdx, 1);
      state.photos.splice(toIdx, 0, item);
      renderGrid();
      saveOrder();
    }

    async function unstarPhoto(photoId, idx) {
      const res = await fetch(`/api/photo/${photoId}/star`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ set: 0 }),
      });
      if (res.ok) {
        state.photos.splice(idx, 1);
        selectedCountEl.textContent = `(${state.photos.length} starred photos)`;
        renderGrid();
        loadCategoryCounts(false);
      }
    }

    async function removeCategory(photoId, idx) {
      const res = await fetch(`/api/photo/${photoId}/category`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ category: null }),
      });
      if (res.ok) {
        state.photos.splice(idx, 1);
        selectedCountEl.textContent = `(${state.photos.length} starred photos)`;
        renderGrid();
        loadCategoryCounts(false);
      }
    }

    async function recategorizePhoto(photoId, newCat, idx) {
      if (!newCat || newCat === state.selectedCategory) return;
      const res = await fetch(`/api/photo/${photoId}/category`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ category: newCat }),
      });
      if (res.ok) {
        state.photos.splice(idx, 1);
        selectedCountEl.textContent = `(${state.photos.length} starred photos)`;
        renderGrid();
        loadCategoryCounts(false);
      }
    }

    function renderGrid() {
      rankGridEl.replaceChildren();
      if (!state.photos.length) {
        const empty = document.createElement("div");
        empty.style.color = "var(--muted)";
        empty.style.padding = "24px";
        empty.textContent = "No starred photos in this category yet.";
        rankGridEl.appendChild(empty);
        return;
      }

      state.photos.forEach((item, idx) => {
        const card = document.createElement("div");
        card.className = "rank-card";
        card.draggable = true;
        card.title = item.folder_name ? `${item.folder_name}/${item.file_name}` : item.file_name;

        card.addEventListener("dragstart", (e) => {
          state.dragIndex = idx;
          e.dataTransfer.effectAllowed = "move";
        });
        card.addEventListener("dragover", (e) => {
          e.preventDefault();
          card.classList.add("drag-over");
        });
        card.addEventListener("dragleave", () => card.classList.remove("drag-over"));
        card.addEventListener("drop", (e) => {
          e.preventDefault();
          card.classList.remove("drag-over");
          if (state.dragIndex !== null && state.dragIndex !== idx) {
            moveItem(state.dragIndex, idx);
          }
          state.dragIndex = null;
        });

        const wrap = document.createElement("div");
        wrap.className = "thumb-wrap";

        const img = document.createElement("img");
        img.src = item.thumb_url;
        img.alt = item.file_name;

        const rBadge = document.createElement("div");
        rBadge.className = "rank-badge";
        rBadge.textContent = `#${idx + 1}`;

        const sBadge = document.createElement("div");
        sBadge.className = "star-badge";
        sBadge.textContent = `★ ${item.starred}`;

        wrap.appendChild(img);
        wrap.appendChild(rBadge);
        wrap.appendChild(sBadge);

        const body = document.createElement("div");
        body.className = "card-body";

        const nameEl = document.createElement("div");
        nameEl.className = "card-name";
        nameEl.textContent = item.file_name;

        const actions = document.createElement("div");
        actions.className = "card-actions";

        const mkBtn = (label, title, onClick, disabled = false, cls = "") => {
          const b = document.createElement("button");
          b.type = "button";
          b.textContent = label;
          b.title = title;
          b.disabled = disabled;
          if (cls) b.className = cls;
          b.addEventListener("click", onClick);
          return b;
        };

        actions.appendChild(mkBtn("⤒ Top", "Move to #1", () => moveItem(idx, 0), idx === 0));
        actions.appendChild(mkBtn("↑", "Move up", () => moveItem(idx, idx - 1), idx === 0));
        actions.appendChild(mkBtn("↓", "Move down", () => moveItem(idx, idx + 1), idx === state.photos.length - 1));
        actions.appendChild(mkBtn("⤓ Bot", "Move to bottom", () => moveItem(idx, state.photos.length - 1), idx === state.photos.length - 1));
        actions.appendChild(mkBtn("Unstar", "Reset stars to 0", () => unstarPhoto(item.id, idx), false, "danger"));
        actions.appendChild(mkBtn("✕ Cat", "Remove from this category", () => removeCategory(item.id, idx), false, "danger"));

        const dlLink = document.createElement("a");
        dlLink.href = `/download/${item.id}`;
        dlLink.style.textDecoration = "none";
        const dlBtn = mkBtn("Download", "Download full-size original", () => {});
        dlLink.appendChild(dlBtn);
        actions.appendChild(dlLink);

        actions.appendChild(mkBtn("Crop", "Crop image", () => openCropModal(item, img)));

        const catSelect = document.createElement("select");
        catSelect.title = "Move photo to another category";
        catSelect.style.cssText = "width:100%; background:var(--panel); color:var(--text); border:1px solid var(--border); border-radius:4px; padding:3px 6px; font-size:11.5px;";
        for (const c of state.categories) {
          const opt = document.createElement("option");
          opt.value = c.name;
          opt.textContent = c.name;
          if (c.name === state.selectedCategory) opt.selected = true;
          catSelect.appendChild(opt);
        }
        catSelect.addEventListener("change", () => recategorizePhoto(item.id, catSelect.value, idx));

        body.appendChild(nameEl);
        body.appendChild(actions);
        body.appendChild(catSelect);

        card.appendChild(wrap);
        card.appendChild(body);
        rankGridEl.appendChild(card);
      });
    }

    function buildExportText() {
      const includeZero = exportIncludeZero.checked;
      const rows = state.categories.filter((c) => includeZero || c.count > 0);
      const total = rows.reduce((sum, c) => sum + c.count, 0);
      const lines = rows.map((c) => `${c.name}: ${c.count}`);
      lines.push(`---`);
      lines.push(`Total: ${total}`);
      exportText.value = lines.join("\\n");
    }

    const exportBtn = document.getElementById("exportBtn");
    const exportModal = document.getElementById("exportModal");
    const exportText = document.getElementById("exportText");
    const exportIncludeZero = document.getElementById("exportIncludeZero");
    const copyExportBtn = document.getElementById("copyExportBtn");
    const closeExportBtn = document.getElementById("closeExportBtn");

    exportBtn.addEventListener("click", () => {
      buildExportText();
      exportModal.style.display = "flex";
      exportText.focus();
      exportText.select();
    });
    exportIncludeZero.addEventListener("change", () => {
      buildExportText();
      exportText.focus();
      exportText.select();
    });
    copyExportBtn.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(exportText.value);
        copyExportBtn.textContent = "Copied!";
        setTimeout(() => { copyExportBtn.textContent = "Copy"; }, 1200);
      } catch (e) {
        exportText.select();
        document.execCommand("copy");
      }
    });
    closeExportBtn.addEventListener("click", () => { exportModal.style.display = "none"; });
    exportModal.addEventListener("click", (e) => {
      if (e.target === exportModal) exportModal.style.display = "none";
    });

    const cropModal = document.getElementById("cropModal");
    const cropTitle = document.getElementById("cropTitle");
    const cropAspect = document.getElementById("cropAspect");
    const cropDims = document.getElementById("cropDims");
    const cropStage = document.getElementById("cropStage");
    const cropImg = document.getElementById("cropImg");
    const cropBox = document.getElementById("cropBox");
    const cropStatus = document.getElementById("cropStatus");
    const cropResetBtn = document.getElementById("cropResetBtn");
    const cropCancelBtn = document.getElementById("cropCancelBtn");
    const cropApplyBtn = document.getElementById("cropApplyBtn");

    let cropState = { item: null, cardImg: null, startX: 0, startY: 0, dragging: false, rect: null };

    function updateCropBoxVisual() {
      const r = cropState.rect;
      if (!r || r.w < 4 || r.h < 4) {
        cropBox.style.display = "none";
        cropApplyBtn.disabled = true;
        cropDims.textContent = "Drag on image to select crop";
        return;
      }
      cropBox.style.display = "block";
      cropBox.style.left = r.x + "px";
      cropBox.style.top = r.y + "px";
      cropBox.style.width = r.w + "px";
      cropBox.style.height = r.h + "px";
      cropApplyBtn.disabled = false;
      const iw = cropImg.clientWidth || 1;
      const ih = cropImg.clientHeight || 1;
      const natW = cropImg.naturalWidth || iw;
      const natH = cropImg.naturalHeight || ih;
      const pxW = Math.round((r.w / iw) * natW);
      const pxH = Math.round((r.h / ih) * natH);
      cropDims.textContent = `${pxW} × ${pxH} px`;
    }

    function openCropModal(item, cardImg) {
      cropState = { item, cardImg, startX: 0, startY: 0, dragging: false, rect: null };
      cropTitle.textContent = `Crop: ${item.file_name}`;
      cropStatus.textContent = "";
      updateCropBoxVisual();
      cropImg.onerror = () => {
        if (!cropImg.src.includes("/thumb/")) {
          cropImg.src = item.thumb_url;
        }
      };
      cropImg.src = `/download/${item.id}?inline=1&t=${Date.now()}`;
      cropModal.style.display = "flex";
    }

    cropStage.addEventListener("mousedown", (e) => {
      const bounds = cropImg.getBoundingClientRect();
      const x = Math.max(0, Math.min(bounds.width, e.clientX - bounds.left));
      const y = Math.max(0, Math.min(bounds.height, e.clientY - bounds.top));
      cropState.dragging = true;
      cropState.startX = x;
      cropState.startY = y;
      cropState.rect = { x, y, w: 0, h: 0 };
      updateCropBoxVisual();
    });

    window.addEventListener("mousemove", (e) => {
      if (!cropState.dragging) return;
      const bounds = cropImg.getBoundingClientRect();
      const curX = Math.max(0, Math.min(bounds.width, e.clientX - bounds.left));
      const curY = Math.max(0, Math.min(bounds.height, e.clientY - bounds.top));
      let dx = curX - cropState.startX;
      let dy = curY - cropState.startY;
      const aspectVal = cropAspect.value === "free" ? 0 : parseFloat(cropAspect.value);
      if (aspectVal > 0) {
        const signY = dy >= 0 ? 1 : -1;
        const targetH = Math.abs(dx) / aspectVal;
        dy = signY * targetH;
      }
      const x = dx >= 0 ? cropState.startX : Math.max(0, cropState.startX + dx);
      const y = dy >= 0 ? cropState.startY : Math.max(0, cropState.startY + dy);
      const w = Math.min(bounds.width - x, Math.abs(dx));
      const h = Math.min(bounds.height - y, Math.abs(dy));
      cropState.rect = { x, y, w, h };
      updateCropBoxVisual();
    });

    window.addEventListener("mouseup", () => {
      cropState.dragging = false;
    });

    cropResetBtn.addEventListener("click", () => {
      cropState.rect = null;
      updateCropBoxVisual();
    });

    cropCancelBtn.addEventListener("click", () => {
      cropModal.style.display = "none";
    });

    cropApplyBtn.addEventListener("click", async () => {
      const r = cropState.rect;
      const item = cropState.item;
      if (!r || !item) return;
      const iw = cropImg.clientWidth || 1;
      const ih = cropImg.clientHeight || 1;
      cropStatus.textContent = "Cropping...";
      cropApplyBtn.disabled = true;
      try {
        const res = await fetch(`/api/photo/${item.id}/crop`, {
          method: "POST",
          headers: { "Content-Type": "application/json" },
          body: JSON.stringify({
            x: r.x / iw,
            y: r.y / ih,
            w: r.w / iw,
            h: r.h / ih,
          }),
        });
        const out = await res.json();
        if (!res.ok) {
          cropStatus.textContent = out.error || "Crop failed";
          cropApplyBtn.disabled = false;
          return;
        }
        if (cropState.cardImg) {
          const baseSrc = cropState.cardImg.src.split("?")[0];
          cropState.cardImg.src = `${baseSrc}?t=${Date.now()}`;
        }
        cropModal.style.display = "none";
      } catch (err) {
        cropStatus.textContent = "Error: " + err.message;
        cropApplyBtn.disabled = false;
      }
    });

    loadCategoryCounts(true);
  </script>
</body>
</html>
"""


VIEWRANK_PAGE = """<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>View Ranked Photos</title>
  <style>
    :root {
      --bg: #111317;
      --panel: #1a1e24;
      --card: #20252d;
      --card-hover: #282e38;
      --text: #e8ecf1;
      --muted: #98a2b3;
      --accent: #f5b942;
      --blue: #4c8dff;
      --border: #2d3440;
    }
    * { box-sizing: border-box; }
    body {
      margin: 0;
      font-family: system-ui, -apple-system, Segoe UI, Roboto, sans-serif;
      background: var(--bg);
      color: var(--text);
    }
    header {
      position: sticky;
      top: 0;
      z-index: 20;
      background: var(--panel);
      border-bottom: 1px solid var(--border);
      padding: 10px 18px;
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
    }
    .brand {
      display: flex;
      align-items: center;
      gap: 10px;
      font-weight: 600;
      font-size: 15px;
    }
    main {
      display: grid;
      grid-template-columns: 300px 1fr;
      gap: 14px;
      padding: 14px 18px;
      height: calc(100vh - 58px);
    }
    @media (max-width: 900px) {
      main { grid-template-columns: 1fr; height: auto; }
    }
    .sidebar {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 10px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 4px;
    }
    .cat-row {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 8px;
      padding: 7px 10px;
      border-radius: 6px;
      background: transparent;
      border: 1px solid transparent;
      color: var(--text);
      text-align: left;
      font-size: 13px;
      cursor: pointer;
      flex-shrink: 0;
    }
    .cat-row:hover { background: var(--card); }
    .cat-row.active {
      background: rgba(76, 141, 255, 0.16);
      border-color: var(--blue);
      font-weight: 600;
    }
    .cat-row.empty { color: var(--muted); opacity: 0.6; }
    .count-badge {
      font-size: 11.5px;
      padding: 2px 7px;
      border-radius: 999px;
      background: var(--card);
      border: 1px solid var(--border);
      color: var(--muted);
    }
    .cat-row.active .count-badge { color: #fff; border-color: var(--blue); }
    .content {
      background: var(--panel);
      border: 1px solid var(--border);
      border-radius: 10px;
      padding: 14px;
      overflow-y: auto;
      display: flex;
      flex-direction: column;
      gap: 12px;
    }
    .content-header {
      display: flex;
      align-items: center;
      justify-content: space-between;
      gap: 10px;
      border-bottom: 1px solid var(--border);
      padding-bottom: 10px;
    }
    .rank-grid {
      display: grid;
      grid-template-columns: repeat(auto-fill, minmax(230px, 1fr));
      gap: 12px;
    }
    .rank-card {
      background: var(--card);
      border: 1px solid var(--border);
      border-radius: 8px;
      overflow: hidden;
      display: flex;
      flex-direction: column;
    }
    .thumb-wrap {
      width: 100%;
      aspect-ratio: 1 / 1;
      background: #0b0d10;
      display: flex;
      align-items: center;
      justify-content: center;
      position: relative;
    }
    .thumb-wrap img {
      max-width: 100%;
      max-height: 100%;
      object-fit: contain;
    }
    .rank-badge {
      position: absolute;
      top: 8px;
      left: 8px;
      background: rgba(17, 19, 23, 0.9);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 2px 8px;
      font-size: 12px;
      font-weight: 700;
      color: var(--accent);
    }
    .star-badge {
      position: absolute;
      top: 8px;
      right: 8px;
      background: rgba(17, 19, 23, 0.9);
      border: 1px solid var(--accent);
      border-radius: 999px;
      padding: 2px 8px;
      font-size: 12px;
      font-weight: 700;
      color: var(--accent);
    }
    .card-body {
      padding: 8px 10px;
      display: flex;
      flex-direction: column;
      gap: 3px;
    }
    .card-name {
      font-size: 12.5px;
      font-weight: 600;
      white-space: nowrap;
      overflow: hidden;
      text-overflow: ellipsis;
    }
    .card-meta {
      font-size: 11.5px;
      color: var(--muted);
    }
    .mode-btn {
      background: var(--card);
      color: var(--text);
      border: 1px solid var(--border);
      border-radius: 6px;
      padding: 6px 12px;
      font-size: 13px;
      cursor: pointer;
    }
    .mode-btn.active {
      background: var(--blue);
      border-color: var(--blue);
      color: #fff;
      font-weight: 600;
    }
    .rank-card.clickable {
      cursor: pointer;
      border-width: 2px;
    }
    .rank-card.picked {
      border-color: var(--accent);
    }
    .rank-card.rejected {
      border-color: #b44b4b;
      opacity: 0.6;
    }
    .cat-pick-btn {
      display: flex;
      align-items: center;
      gap: 6px;
      text-align: left;
      padding: 6px 8px;
      border-radius: 6px;
      background: var(--card);
      border: 1px solid var(--border);
      color: var(--text);
      font-size: 12px;
      cursor: pointer;
    }
    .cat-pick-btn:hover { background: var(--card-hover); }
    .cat-pick-btn.active {
      border-color: #3fb950;
      background: rgba(63, 185, 80, 0.16);
      font-weight: 600;
    }
  </style>
</head>
<body>
  <header>
    <div class="brand">
      <span>Photos by Category</span>
      <span style="font-size:11px;color:var(--muted);opacity:0.7;">__GUI_VERSION__</span>
    </div>
    <div style="display:flex;align-items:center;gap:8px;flex-wrap:wrap;">
      <button type="button" class="mode-btn active" id="modeByCatBtn">By Category</button>
      <button type="button" class="mode-btn" id="modeReviewBtn">Review New (0★)</button>
      <button type="button" class="mode-btn" id="modeCat1Btn">Categorize (1★)</button>
    </div>
  </header>

  <main id="mainLayout">
    <aside class="sidebar" id="catList"></aside>
    <section class="content">
      <div class="content-header">
        <div>
          <strong id="selectedCatTitle">Select a category</strong>
          <span id="selectedCatCount" style="color:var(--muted);font-size:13px;margin-left:8px;"></span>
        </div>
        <div style="display:flex;align-items:center;gap:10px;flex-wrap:wrap;">
          <label id="uncat1Wrap" style="display:none;align-items:center;gap:5px;font-size:12.5px;color:var(--muted);cursor:pointer;">
            <input type="checkbox" id="uncat1Chk" checked>
            Uncategorized only
          </label>
          <button type="button" id="pagePrevBtn" style="display:none;" class="mode-btn">← Prev</button>
          <button type="button" id="pageNextBtn" style="display:none;" class="mode-btn">Next →</button>
          <a id="downloadZipLink" href="#" style="text-decoration:none;display:none;"><button type="button" style="background:var(--card);color:var(--text);border:1px solid var(--border);border-radius:6px;padding:5px 10px;font-size:12.5px;cursor:pointer;">Download Zip</button></a>
          <span id="statusText" style="font-size:12px;color:var(--muted);"></span>
        </div>
      </div>
      <div class="rank-grid" id="rankGrid"></div>
    </section>
  </main>

  <div id="catModal" style="display:none; position:fixed; inset:0; z-index:60; background:rgba(0,0,0,0.78); align-items:center; justify-content:center; padding:18px;">
    <div style="background:var(--panel); border:1px solid var(--border); border-radius:10px; width:min(640px, 95vw); max-height:88vh; padding:14px; display:flex; flex-direction:column; gap:10px;">
      <div style="display:flex; justify-content:space-between; align-items:center; gap:10px;">
        <strong id="catModalTitle">Categorize Photo</strong>
        <button type="button" id="catModalCloseBtn" class="mode-btn">Close</button>
      </div>
      <div style="display:flex; gap:10px; align-items:center;">
        <img id="catModalImg" style="width:96px; height:96px; object-fit:contain; background:#0b0d10; border-radius:6px; border:1px solid var(--border);">
        <div style="flex:1; display:flex; flex-direction:column; gap:6px;">
          <input type="text" id="catModalSearch" placeholder="Filter categories..." style="background:var(--card); color:var(--text); border:1px solid var(--border); border-radius:6px; padding:6px 10px; font-size:13px;">
          <div style="display:flex; gap:6px; flex-wrap:wrap;">
            <button type="button" id="catModalDemote0Btn" class="mode-btn" style="font-size:12px;padding:4px 8px;">Set 0★</button>
            <button type="button" id="catModalDemoteNegBtn" class="mode-btn" style="font-size:12px;padding:4px 8px;color:#ff8a8a;">Reject (-1★)</button>
            <button type="button" id="catModalClearBtn" class="mode-btn" style="font-size:12px;padding:4px 8px;">Clear Category</button>
          </div>
        </div>
      </div>
      <div id="catModalGrid" style="overflow-y:auto; display:grid; grid-template-columns:repeat(2, minmax(0, 1fr)); gap:6px;"></div>
    </div>
  </div>

  <script>
    const state = {
      mode: "by_cat", // "by_cat" | "review_new" | "cat_1star"
      categories: [],
      selectedCategory: null,
      photos: [],
      historyStack: [0],
      currentAfterId: 0,
      hasMore: false,
      nextAfterId: null,
      modalItem: null,
    };
    const mainLayoutEl = document.getElementById("mainLayout");
    const catListEl = document.getElementById("catList");
    const rankGridEl = document.getElementById("rankGrid");
    const selectedTitleEl = document.getElementById("selectedCatTitle");
    const selectedCountEl = document.getElementById("selectedCatCount");
    const statusTextEl = document.getElementById("statusText");
    const downloadZipLink = document.getElementById("downloadZipLink");
    const modeByCatBtn = document.getElementById("modeByCatBtn");
    const modeReviewBtn = document.getElementById("modeReviewBtn");
    const modeCat1Btn = document.getElementById("modeCat1Btn");
    const uncat1Wrap = document.getElementById("uncat1Wrap");
    const uncat1Chk = document.getElementById("uncat1Chk");
    const pagePrevBtn = document.getElementById("pagePrevBtn");
    const pageNextBtn = document.getElementById("pageNextBtn");

    const catModal = document.getElementById("catModal");
    const catModalTitle = document.getElementById("catModalTitle");
    const catModalImg = document.getElementById("catModalImg");
    const catModalSearch = document.getElementById("catModalSearch");
    const catModalGrid = document.getElementById("catModalGrid");
    const catModalCloseBtn = document.getElementById("catModalCloseBtn");
    const catModalDemote0Btn = document.getElementById("catModalDemote0Btn");
    const catModalDemoteNegBtn = document.getElementById("catModalDemoteNegBtn");
    const catModalClearBtn = document.getElementById("catModalClearBtn");

    function setMode(newMode) {
      state.mode = newMode;
      modeByCatBtn.classList.toggle("active", newMode === "by_cat");
      modeReviewBtn.classList.toggle("active", newMode === "review_new");
      modeCat1Btn.classList.toggle("active", newMode === "cat_1star");

      const isCatMode = newMode === "by_cat";
      catListEl.style.display = isCatMode ? "flex" : "none";
      mainLayoutEl.style.gridTemplateColumns = isCatMode ? "300px 1fr" : "1fr";
      pagePrevBtn.style.display = isCatMode ? "none" : "inline-block";
      pageNextBtn.style.display = isCatMode ? "none" : "inline-block";
      uncat1Wrap.style.display = newMode === "cat_1star" ? "inline-flex" : "none";
      downloadZipLink.style.display = "none";

      if (isCatMode) {
        loadCategoryCounts();
      } else {
        state.historyStack = [0];
        state.currentAfterId = 0;
        loadPagedPhotos(0);
      }
    }

    async function loadPagedPhotos(afterId) {
      statusTextEl.textContent = "Loading...";
      const filter = state.mode === "review_new" ? "zero" : "one_star";
      const params = new URLSearchParams({
        filter,
        limit: "20",
        after_id: String(afterId),
      });
      if (state.mode === "cat_1star" && uncat1Chk.checked) {
        params.set("uncat", "1");
      }
      const res = await fetch("/api/photos?" + params.toString());
      if (!res.ok) {
        statusTextEl.textContent = `Error (HTTP ${res.status})`;
        return;
      }
      const data = await res.json();
      state.photos = data.items || [];
      state.hasMore = Boolean(data.has_more);
      state.nextAfterId = data.next_after_id;
      pagePrevBtn.disabled = state.historyStack.length <= 1;
      pageNextBtn.disabled = !state.hasMore;

      if (state.mode === "review_new") {
        selectedTitleEl.textContent = "Review New Photos (Click: 0 → ★1 → ✕-1)";
      } else {
        selectedTitleEl.textContent = "Categorize 1★ Photos";
      }
      selectedCountEl.textContent = data.total_matching > 0
        ? `(${data.start_index}–${data.end_index} of ${data.total_matching})`
        : "(0)";
      statusTextEl.textContent = "";
      renderPagedGrid();
    }

    async function cyclePhotographerStar(item, card, sBadge) {
      const res = await fetch(`/api/photo/${item.id}/photographer_star`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ cycle: true }),
      });
      if (!res.ok) return;
      const out = await res.json();
      item.starred = out.starred;
      sBadge.textContent = item.starred < 0 ? `✕ ${item.starred}` : `★ ${item.starred}`;
      card.classList.toggle("picked", item.starred === 1);
      card.classList.toggle("rejected", item.starred < 0);
    }

    function renderModalCategories() {
      const q = catModalSearch.value.trim().toLowerCase();
      const active = state.modalItem ? state.modalItem.category : null;
      catModalGrid.replaceChildren();
      state.categories.forEach((c) => {
        if (q && !c.name.toLowerCase().includes(q)) return;
        const b = document.createElement("button");
        b.type = "button";
        b.className = "cat-pick-btn" + (active === c.name ? " active" : "");
        b.textContent = c.name;
        b.addEventListener("click", () => assignModalCategory(c.name));
        catModalGrid.appendChild(b);
      });
    }

    function openCatModal(item) {
      state.modalItem = item;
      catModalTitle.textContent = `Categorize: ${item.file_name}`;
      catModalImg.src = item.thumb_url;
      catModalSearch.value = "";
      renderModalCategories();
      catModal.style.display = "flex";
      catModalSearch.focus();
    }

    async function assignModalCategory(catName) {
      const item = state.modalItem;
      if (!item) return;
      const res = await fetch(`/api/photo/${item.id}/category`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ category: catName }),
      });
      if (res.ok) {
        item.category = catName;
        catModal.style.display = "none";
        renderPagedGrid();
      }
    }

    async function demoteModalStar(val) {
      const item = state.modalItem;
      if (!item) return;
      const res = await fetch(`/api/photo/${item.id}/photographer_star`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ value: val }),
      });
      if (res.ok) {
        state.photos = state.photos.filter((p) => p.id !== item.id);
        catModal.style.display = "none";
        renderPagedGrid();
      }
    }

    function renderPagedGrid() {
      rankGridEl.replaceChildren();
      if (!state.photos.length) {
        const empty = document.createElement("div");
        empty.style.color = "var(--muted)";
        empty.style.padding = "24px";
        empty.textContent = state.mode === "cat_1star" && uncat1Chk.checked
          ? "That's all! All 1★ photos are already categorized."
          : "No photos match this view.";
        rankGridEl.appendChild(empty);
        return;
      }

      state.photos.forEach((item) => {
        const card = document.createElement("div");
        card.className = "rank-card clickable" +
          (item.starred === 1 ? " picked" : "") +
          (item.starred < 0 ? " rejected" : "");
        card.title = item.folder_name ? `${item.folder_name}/${item.file_name}` : item.file_name;

        const wrap = document.createElement("div");
        wrap.className = "thumb-wrap";
        const img = document.createElement("img");
        img.src = item.thumb_url;
        img.alt = item.file_name;

        const sBadge = document.createElement("div");
        sBadge.className = "star-badge";
        sBadge.textContent = item.starred < 0 ? `✕ ${item.starred}` : `★ ${item.starred}`;

        wrap.appendChild(img);
        wrap.appendChild(sBadge);

        const body = document.createElement("div");
        body.className = "card-body";
        const nameEl = document.createElement("div");
        nameEl.className = "card-name";
        nameEl.textContent = item.file_name;

        const metaEl = document.createElement("div");
        metaEl.className = "card-meta";
        metaEl.textContent = (item.category ? `[${item.category}] · ` : "") + item.size_human;

        body.appendChild(nameEl);
        body.appendChild(metaEl);
        card.appendChild(wrap);
        card.appendChild(body);

        card.addEventListener("click", () => {
          if (state.mode === "review_new") {
            cyclePhotographerStar(item, card, sBadge);
          } else {
            openCatModal(item);
          }
        });
        rankGridEl.appendChild(card);
      });
    }

    modeByCatBtn.addEventListener("click", () => setMode("by_cat"));
    modeReviewBtn.addEventListener("click", () => setMode("review_new"));
    modeCat1Btn.addEventListener("click", () => setMode("cat_1star"));
    uncat1Chk.addEventListener("change", () => {
      state.historyStack = [0];
      state.currentAfterId = 0;
      loadPagedPhotos(0);
    });
    pageNextBtn.addEventListener("click", () => {
      if (!state.hasMore || !state.nextAfterId) return;
      state.historyStack.push(state.nextAfterId);
      state.currentAfterId = state.nextAfterId;
      loadPagedPhotos(state.nextAfterId);
    });
    pagePrevBtn.addEventListener("click", () => {
      if (state.historyStack.length <= 1) return;
      state.historyStack.pop();
      const prevId = state.historyStack[state.historyStack.length - 1];
      state.currentAfterId = prevId;
      loadPagedPhotos(prevId);
    });
    catModalSearch.addEventListener("input", renderModalCategories);
    catModalCloseBtn.addEventListener("click", () => { catModal.style.display = "none"; });
    catModalDemote0Btn.addEventListener("click", () => demoteModalStar(0));
    catModalDemoteNegBtn.addEventListener("click", () => demoteModalStar(-1));
    catModalClearBtn.addEventListener("click", () => assignModalCategory(null));

    async function loadCategoryCounts() {
      try {
        const res = await fetch("/api/category_counts");
        if (!res.ok) {
          statusTextEl.textContent = `Error loading categories (HTTP ${res.status})`;
          return;
        }
        const data = await res.json();
        state.categories = data.categories || [];
        renderSidebar();
        const firstNonEmpty = state.categories.find((c) => c.count > 0) || state.categories[0];
        if (firstNonEmpty) selectCategory(firstNonEmpty.name);
      } catch (err) {
        statusTextEl.textContent = "Error loading categories: " + err.message;
      }
    }

    function renderSidebar() {
      catListEl.replaceChildren();
      for (const c of state.categories) {
        const btn = document.createElement("button");
        btn.type = "button";
        btn.className = "cat-row" +
          (state.selectedCategory === c.name ? " active" : "") +
          (c.count === 0 ? " empty" : "");

        const nameSpan = document.createElement("span");
        nameSpan.textContent = c.name;

        const badge = document.createElement("span");
        badge.className = "count-badge";
        badge.textContent = String(c.count);

        btn.appendChild(nameSpan);
        btn.appendChild(badge);
        btn.addEventListener("click", () => selectCategory(c.name));
        catListEl.appendChild(btn);
      }
    }

    async function selectCategory(catName) {
      state.selectedCategory = catName;
      renderSidebar();
      selectedTitleEl.textContent = catName;
      statusTextEl.textContent = "Loading...";
      const params = new URLSearchParams({ category: catName });
      const res = await fetch("/api/category_photos?" + params.toString());
      if (!res.ok) {
        statusTextEl.textContent = `Error loading photos (HTTP ${res.status})`;
        return;
      }
      const data = await res.json();
      state.photos = data.items || [];
      selectedCountEl.textContent = `(${state.photos.length} photos)`;
      statusTextEl.textContent = "";
      if (state.photos.length > 0) {
        downloadZipLink.href = "/api/category_zip?" + new URLSearchParams({ category: catName }).toString();
        downloadZipLink.style.display = "inline-block";
      } else {
        downloadZipLink.style.display = "none";
      }
      renderGrid();
    }

    function renderGrid() {
      rankGridEl.replaceChildren();
      if (!state.photos.length) {
        const empty = document.createElement("div");
        empty.style.color = "var(--muted)";
        empty.style.padding = "24px";
        empty.textContent = "No photos in this category yet.";
        rankGridEl.appendChild(empty);
        return;
      }

      state.photos.forEach((item, idx) => {
        const card = document.createElement("div");
        card.className = "rank-card";
        card.title = item.folder_name ? `${item.folder_name}/${item.file_name}` : item.file_name;

        const wrap = document.createElement("div");
        wrap.className = "thumb-wrap";

        const img = document.createElement("img");
        img.src = item.thumb_url;
        img.alt = item.file_name;

        const rBadge = document.createElement("div");
        rBadge.className = "rank-badge";
        rBadge.textContent = `#${idx + 1}`;

        const sBadge = document.createElement("div");
        sBadge.className = "star-badge";
        sBadge.textContent = `★ ${item.starred}`;

        wrap.appendChild(img);
        wrap.appendChild(rBadge);
        wrap.appendChild(sBadge);

        const body = document.createElement("div");
        body.className = "card-body";

        const nameEl = document.createElement("div");
        nameEl.className = "card-name";
        nameEl.textContent = item.file_name;

        const metaRow = document.createElement("div");
        metaRow.style.cssText = "display:flex;justify-content:space-between;align-items:center;gap:6px;";
        const metaEl = document.createElement("div");
        metaEl.className = "card-meta";
        metaEl.textContent = item.size_human + (item.resolution ? ` · ${item.resolution}` : "");

        const dlLink = document.createElement("a");
        dlLink.href = `/download/${item.id}`;
        dlLink.style.cssText = "font-size:11.5px;color:var(--blue);text-decoration:none;flex-shrink:0;";
        dlLink.textContent = "Download";

        metaRow.appendChild(metaEl);
        metaRow.appendChild(dlLink);

        body.appendChild(nameEl);
        body.appendChild(metaRow);

        card.appendChild(wrap);
        card.appendChild(body);
        rankGridEl.appendChild(card);
      });
    }

    loadCategoryCounts();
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
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS categories (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            name TEXT NOT NULL UNIQUE
        )
        """
    )
    cnt = conn.execute("SELECT COUNT(*) AS c FROM categories").fetchone()["c"]
    if cnt == 0:
        conn.executemany(
            "INSERT OR IGNORE INTO categories (name) VALUES (?)",
            [(c,) for c in DEFAULT_CATEGORIES],
        )
        conn.commit()
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
    if cols and "rank_order" not in cols:
        conn.execute("ALTER TABLE photos ADD COLUMN rank_order INTEGER")
        conn.commit()
    return conn


def list_categories(conn: sqlite3.Connection) -> List[Dict[str, Any]]:
    rows = conn.execute("SELECT id, name FROM categories ORDER BY id ASC").fetchall()
    return [{"id": r["id"], "name": r["name"]} for r in rows]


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


def render_html(template: str, base_path: str = "") -> bytes:
    cookie_path = base_path or "/"
    out = template.replace("__GUI_VERSION__", GUI_VERSION)
    if base_path:
        out = (
            out.replace('href="/', f'href="{base_path}/')
            .replace('fetch("/api/', f'fetch("{base_path}/api/')
            .replace('fetch(`/api/', f'fetch(`{base_path}/api/')
            .replace('"/api/photos?"', f'"{base_path}/api/photos?"')
            .replace('"/api/category_zip?"', f'"{base_path}/api/category_zip?"')
            .replace("`/download/${", f"`{base_path}/download/${{")
            .replace("Path=/;", f"Path={cookie_path};")
        )
    return out.encode("utf-8")


def resolve_rel_thumb(thumb_path_str: Optional[str], thumb_root: Optional[Path]) -> Optional[str]:
    if not thumb_path_str:
        return None
    if thumb_root is not None:
        try:
            return Path(thumb_path_str).resolve().relative_to(thumb_root.resolve()).as_posix()
        except Exception:
            pass
    norm = thumb_path_str.replace("\\", "/")
    marker = "/thumbnails/"
    if marker in norm:
        rel = norm.split(marker, 1)[1].lstrip("/")
        if ".." not in Path(rel).parts:
            return rel
    return None


def build_thumb_url(
    photo_id: int,
    thumb_path_str: Optional[str],
    thumb_root: Optional[Path],
    base_path: str = "",
    thumb_url_prefix: str = "",
) -> str:
    if thumb_url_prefix:
        rel = resolve_rel_thumb(thumb_path_str, thumb_root)
        if rel:
            encoded = urllib.parse.quote(rel, safe="/")
            return f"{thumb_url_prefix.rstrip('/')}/{encoded}"
    return f"{base_path}/thumb/{photo_id}"


def query_photos(
    conn: sqlite3.Connection,
    filter_mode: str,
    after_id: int,
    limit: int,
    index: Optional[int] = None,
    base_path: str = "",
    thumb_root: Optional[Path] = None,
    thumb_url_prefix: str = "",
    uncat_only: bool = False,
    search_query: str = "",
) -> Dict[str, Any]:
    base_clauses = ["is_image = 1", "status = 'done'"]
    base_params: List[Any] = []

    if filter_mode == "zero":
        base_clauses.append("starred = 0")
    elif filter_mode == "one_star":
        base_clauses.append("starred = 1")
    elif filter_mode == "starred":
        base_clauses.append("starred >= 1")
    elif filter_mode == "starred_uncat":
        base_clauses.append("starred >= 1 AND (category IS NULL OR category = '')")
    elif filter_mode == "two_plus":
        base_clauses.append("starred >= 2")
    elif filter_mode == "rejected":
        base_clauses.append("starred < 0")

    if uncat_only:
        base_clauses.append("(category IS NULL OR category = '')")

    q = (search_query or "").strip()
    if q:
        like_pat = f"%{q}%"
        base_clauses.append("(file_name LIKE ? OR folder_name LIKE ? OR remote_path LIKE ?)")
        base_params.extend([like_pat, like_pat, like_pat])

    base_where = " AND ".join(base_clauses)
    total_matching = conn.execute(
        f"SELECT COUNT(*) AS c FROM photos WHERE {base_where}",
        base_params,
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
                    (*base_params, target_idx - 2),
                ).fetchone()
                after_id = prev_row["id"] if prev_row else 0

    offset_before = conn.execute(
        f"SELECT COUNT(*) AS c FROM photos WHERE {base_where} AND id <= ?",
        (*base_params, after_id),
    ).fetchone()["c"]

    rows = conn.execute(
        f"""
        SELECT id, folder_name, file_name, file_size, resolution, starred, category, thumb_path
        FROM photos
        WHERE {base_where} AND id > ?
        ORDER BY id ASC
        LIMIT ?
        """,
        (*base_params, after_id, limit + 1),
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
            "category": r["category"],
            "thumb_url": build_thumb_url(r["id"], r["thumb_path"], thumb_root, base_path, thumb_url_prefix),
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


def read_cookie_state(raw_cookie: str, cookie_name: str = COOKIE_NAME, default_filter: str = "zero") -> Optional[Dict[str, Any]]:
    if not raw_cookie:
        return None
    c = SimpleCookie()
    try:
        c.load(raw_cookie)
        if cookie_name not in c:
            return None
        decoded = urllib.parse.unquote(c[cookie_name].value)
        obj = json.loads(decoded)
        if isinstance(obj, dict):
            return {
                "filter": str(obj.get("filter", default_filter)),
                "uncat_only": bool(obj.get("uncat_only", False)),
                "search": str(obj.get("search", "")),
                "page_size": max(1, min(100, int(obj.get("page_size", DEFAULT_PAGE_SIZE)))),
                "after_id": max(0, int(obj.get("after_id", 0))),
                "history_stack": [max(0, int(x)) for x in obj.get("history_stack", [0])][-50:] or [0],
            }
    except Exception:
        return None
    return None


def make_set_cookie_header(state_obj: Dict[str, Any], base_path: str = "") -> Tuple[str, str]:
    encoded = urllib.parse.quote(json.dumps(state_obj, separators=(",", ":")))
    cookie_path = base_path or "/"
    return ("Set-Cookie", f"{COOKIE_NAME}={encoded}; Path={cookie_path}; Max-Age=31536000; SameSite=Lax")


def json_response(status: int, payload: Dict[str, Any], extra_headers: Optional[List[Tuple[str, str]]] = None) -> Tuple[int, List[Tuple[str, str]], bytes]:
    body = json.dumps(payload).encode("utf-8")
    headers = [
        ("Content-Type", "application/json; charset=utf-8"),
        ("Content-Length", str(len(body))),
        ("Cache-Control", "no-store"),
    ]
    if extra_headers:
        headers.extend(extra_headers)
    return status, headers, body


def text_error(status: int, message: str) -> Tuple[int, List[Tuple[str, str]], bytes]:
    body = message.encode("utf-8")
    return status, [("Content-Type", "text/plain; charset=utf-8"), ("Content-Length", str(len(body)))], body


def resolve_original_file(row: sqlite3.Row, originals_root: Optional[Path]) -> Optional[Path]:
    cols = row.keys()
    orig_str = row["original_path"] if "original_path" in cols else None
    if orig_str:
        p = Path(orig_str).resolve()
        if p.is_file():
            if originals_root is None:
                return p
            try:
                p.relative_to(originals_root.resolve())
                return p
            except ValueError:
                pass
        norm = orig_str.replace("\\", "/")
        if "/originals/" in norm and originals_root is not None:
            rel = norm.split("/originals/", 1)[1].lstrip("/")
            if ".." not in Path(rel).parts:
                cand = (originals_root / rel).resolve()
                if cand.is_file():
                    return cand

    if originals_root is not None:
        folder = (row["folder_name"] or "").strip("/")
        fname = row["file_name"]
        parts = [p for p in folder.split("/") if p not in ("", ".", "..")] if folder else []
        cand = (originals_root.joinpath(*parts, fname)).resolve()
        try:
            cand.relative_to(originals_root.resolve())
            if cand.is_file():
                return cand
            jpg_cand = cand.with_suffix(".jpg")
            if jpg_cand.is_file():
                return jpg_cand
        except ValueError:
            pass
    return None


def dispatch_request(
    method: str,
    path: str,
    query: str,
    raw_cookie: str,
    body_bytes: bytes,
    db_path: Path,
    thumb_root: Optional[Path],
    base_path: str = "",
    thumb_url_prefix: str = "",
    originals_root: Optional[Path] = None,
) -> Tuple[int, List[Tuple[str, str]], bytes]:
    if not path:
        path = "/"

    if method == "GET":
        if path == "/" or path == "/index.html":
            body = render_html(HTML_PAGE, base_path)
            return HTTPStatus.OK, [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store")], body

        if path == "/categorize":
            body = render_html(CATEGORIZE_PAGE, base_path)
            return HTTPStatus.OK, [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store")], body

        if path == "/rank":
            body = render_html(RANK_PAGE, base_path)
            return HTTPStatus.OK, [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store")], body

        if path == "/viewrank":
            body = render_html(VIEWRANK_PAGE, base_path)
            return HTTPStatus.OK, [("Content-Type", "text/html; charset=utf-8"), ("Content-Length", str(len(body))), ("Cache-Control", "no-store")], body

        if path == "/api/category_counts":
            conn = open_db(db_path)
            try:
                cats = list_categories(conn)
                rows = conn.execute(
                    """
                    SELECT category, COUNT(*) AS cnt
                    FROM photos
                    WHERE is_image = 1 AND status = 'done' AND starred >= 1 AND category IS NOT NULL AND category != ''
                    GROUP BY category
                    """
                ).fetchall()
                counts = {r["category"]: r["cnt"] for r in rows}
                result = [{"id": c["id"], "name": c["name"], "count": counts.get(c["name"], 0)} for c in cats]
            finally:
                conn.close()
            return json_response(HTTPStatus.OK, {"categories": result})

        if path == "/api/category_photos":
            qs = urllib.parse.parse_qs(query)
            cat_name = qs.get("category", [""])[0].strip()
            conn = open_db(db_path)
            try:
                rows = conn.execute(
                    """
                    SELECT id, folder_name, file_name, file_size, resolution, starred, category, rank_order, thumb_path
                    FROM photos
                    WHERE is_image = 1 AND status = 'done' AND starred >= 1 AND category = ?
                    ORDER BY COALESCE(rank_order, 999999999) ASC, starred DESC, id ASC
                    """,
                    (cat_name,),
                ).fetchall()
                items = [
                    {
                        "id": r["id"],
                        "folder_name": r["folder_name"],
                        "file_name": r["file_name"],
                        "size_human": format_bytes(r["file_size"]),
                        "resolution": r["resolution"],
                        "starred": r["starred"],
                        "category": r["category"],
                        "rank_order": r["rank_order"],
                        "thumb_url": build_thumb_url(r["id"], r["thumb_path"], thumb_root, base_path, thumb_url_prefix),
                    }
                    for r in rows
                ]
            finally:
                conn.close()
            return json_response(HTTPStatus.OK, {"items": items})

        if path == "/api/categories":
            conn = open_db(db_path)
            try:
                cats = list_categories(conn)
            finally:
                conn.close()
            return json_response(HTTPStatus.OK, {"categories": cats})

        if path == "/api/cat_state":
            cookie_state = read_cookie_state(raw_cookie, CAT_COOKIE_NAME, default_filter="starred")
            if cookie_state is not None:
                return json_response(HTTPStatus.OK, cookie_state)
            return json_response(HTTPStatus.OK, {"filter": "starred", "after_id": 0, "history_stack": [0]})

        if path == "/api/state":
            cookie_state = read_cookie_state(raw_cookie)
            if cookie_state is not None:
                return json_response(HTTPStatus.OK, cookie_state)

            conn = open_db(db_path)
            try:
                total_zero = conn.execute(
                    "SELECT COUNT(*) AS c FROM photos WHERE is_image = 1 AND status = 'done' AND starred = 0"
                ).fetchone()["c"]
                after_id = 0
                if total_zero > 1:
                    rand_idx = random.randint(1, total_zero)
                    page_info = query_photos(conn, "zero", 0, DEFAULT_PAGE_SIZE, index=rand_idx, base_path=base_path)
                    after_id = page_info["current_after_id"]
            finally:
                conn.close()

            new_state = {
                "filter": "zero",
                "page_size": DEFAULT_PAGE_SIZE,
                "after_id": after_id,
                "history_stack": [0, after_id] if after_id > 0 else [0],
            }
            return json_response(HTTPStatus.OK, new_state, extra_headers=[make_set_cookie_header(new_state, base_path)])

        if path == "/api/photos":
            qs = urllib.parse.parse_qs(query)
            filter_mode = qs.get("filter", ["zero"])[0]
            uncat_only = qs.get("uncat", ["0"])[0] == "1"
            search_query = qs.get("q", [""])[0]
            try:
                after_id = max(0, int(qs.get("after_id", ["0"])[0]))
                limit = min(100, max(1, int(qs.get("limit", [str(DEFAULT_PAGE_SIZE)])[0])))
                index_raw = qs.get("index", [None])[0]
                index = max(1, int(index_raw)) if index_raw is not None else None
            except ValueError:
                return json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid query parameter"})

            conn = open_db(db_path)
            try:
                data = query_photos(
                    conn,
                    filter_mode,
                    after_id,
                    limit,
                    index=index,
                    base_path=base_path,
                    thumb_root=thumb_root,
                    thumb_url_prefix=thumb_url_prefix,
                    uncat_only=uncat_only,
                    search_query=search_query,
                )
            finally:
                conn.close()
            return json_response(HTTPStatus.OK, data)

        if path == "/api/category_zip":
            qs = urllib.parse.parse_qs(query)
            cat_name = qs.get("category", [""])[0].strip()
            if not cat_name:
                return text_error(HTTPStatus.BAD_REQUEST, "category parameter required")
            conn = open_db(db_path)
            try:
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
                orig_col = ", original_path" if "original_path" in cols else ""
                rows = conn.execute(
                    f"""
                    SELECT id, folder_name, file_name{orig_col}
                    FROM photos
                    WHERE is_image = 1 AND status = 'done' AND starred >= 1 AND category = ?
                    ORDER BY COALESCE(rank_order, 999999999) ASC, starred DESC, id ASC
                    """,
                    (cat_name,),
                ).fetchall()
            finally:
                conn.close()

            buf = io.BytesIO()
            added = 0
            with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_STORED) as zf:
                for idx, r in enumerate(rows, start=1):
                    orig_file = resolve_original_file(r, originals_root)
                    if orig_file is not None:
                        arcname = f"{idx:02d}_{r['file_name']}"
                        zf.write(orig_file, arcname=arcname)
                        added += 1

            if added == 0:
                return text_error(
                    HTTPStatus.NOT_FOUND,
                    "No full-size originals found on disk for this category. Run sftp_download_originals.py first.",
                )

            data = buf.getvalue()
            safe_cat = re.sub(r"[^A-Za-z0-9._-]+", "_", cat_name).strip("_") or "photos"
            return HTTPStatus.OK, [
                ("Content-Type", "application/zip"),
                ("Content-Disposition", f'attachment; filename="{safe_cat}_photos.zip"'),
                ("Content-Length", str(len(data))),
            ], data

        if path.startswith("/download/"):
            id_str = path[len("/download/"):].strip("/")
            if not id_str.isdigit():
                return text_error(HTTPStatus.BAD_REQUEST, "Invalid photo ID")
            photo_id = int(id_str)
            conn = open_db(db_path)
            try:
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
                orig_col = ", original_path" if "original_path" in cols else ""
                row = conn.execute(
                    f"SELECT id, folder_name, file_name{orig_col} FROM photos WHERE id = ?",
                    (photo_id,),
                ).fetchone()
            finally:
                conn.close()
            if not row:
                return text_error(HTTPStatus.NOT_FOUND, "Photo not found")
            orig_file = resolve_original_file(row, originals_root)
            if orig_file is None:
                return text_error(
                    HTTPStatus.NOT_FOUND,
                    "Original file not synced locally yet. Run sftp_download_originals.py first.",
                )
            ctype, _ = mimetypes.guess_type(str(orig_file))
            data = orig_file.read_bytes()
            safe_name = re.sub(r'["\\\r\n]+', "_", row["file_name"])
            qs = urllib.parse.parse_qs(query)
            disp = "inline" if qs.get("inline", ["0"])[0] == "1" else "attachment"
            return HTTPStatus.OK, [
                ("Content-Type", ctype or "application/octet-stream"),
                ("Content-Disposition", f'{disp}; filename="{safe_name}"'),
                ("Content-Length", str(len(data))),
            ], data

        if path.startswith("/thumb/"):
            id_str = path[len("/thumb/"):].strip("/")
            if not id_str.isdigit():
                return text_error(HTTPStatus.BAD_REQUEST, "Invalid photo ID")
            photo_id = int(id_str)

            conn = open_db(db_path)
            try:
                row = conn.execute(
                    "SELECT thumb_path FROM photos WHERE id = ?",
                    (photo_id,),
                ).fetchone()
            finally:
                conn.close()

            if not row or not row["thumb_path"]:
                return text_error(HTTPStatus.NOT_FOUND, "Thumbnail not found")

            thumb_path = Path(row["thumb_path"]).resolve()
            if thumb_root is not None:
                try:
                    thumb_path.relative_to(thumb_root.resolve())
                except ValueError:
                    rel = resolve_rel_thumb(row["thumb_path"], thumb_root)
                    if not rel:
                        return text_error(HTTPStatus.FORBIDDEN, "Invalid thumbnail path")
                    thumb_path = (thumb_root / rel).resolve()
                    try:
                        thumb_path.relative_to(thumb_root.resolve())
                    except ValueError:
                        return text_error(HTTPStatus.FORBIDDEN, "Invalid thumbnail path")

            if not thumb_path.is_file():
                return text_error(HTTPStatus.NOT_FOUND, "Thumbnail file missing on disk")

            ctype, _ = mimetypes.guess_type(str(thumb_path))
            data = thumb_path.read_bytes()
            return HTTPStatus.OK, [
                ("Content-Type", ctype or "image/jpeg"),
                ("Content-Length", str(len(data))),
                ("Cache-Control", "public, max-age=86400"),
            ], data

        return text_error(HTTPStatus.NOT_FOUND, "Not found")

    if method == "POST":
        parts = [p for p in path.split("/") if p]

        if parts == ["api", "promote_1_to_2"]:
            conn = open_db(db_path)
            try:
                cur = conn.execute(
                    """
                    UPDATE photos
                    SET starred = 2
                    WHERE is_image = 1 AND status = 'done' AND starred = 1
                    """
                )
                updated = cur.rowcount
                conn.commit()
                stats = query_stats(conn)
            finally:
                conn.close()
            return json_response(HTTPStatus.OK, {"updated": updated, "stats": stats})

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "photo" and parts[3] == "photographer_star" and parts[2].isdigit():
            photo_id = int(parts[2])
            try:
                payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            except Exception:
                return json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})

            conn = open_db(db_path)
            try:
                row = conn.execute("SELECT starred FROM photos WHERE id = ?", (photo_id,)).fetchone()
                if not row:
                    return json_response(HTTPStatus.NOT_FOUND, {"error": "Photo not found"})
                cur_star = row["starred"] or 0
                if cur_star >= 2:
                    return json_response(HTTPStatus.FORBIDDEN, {"error": "Editor-approved (2+ stars) photos cannot be changed here"})

                if payload.get("cycle"):
                    new_star = 1 if cur_star == 0 else (-1 if cur_star == 1 else 0)
                else:
                    val = int(payload.get("value", 0))
                    if val not in (-1, 0, 1):
                        return json_response(HTTPStatus.BAD_REQUEST, {"error": "Photographer star must be -1, 0, or 1"})
                    new_star = val

                conn.execute("UPDATE photos SET starred = ? WHERE id = ?", (new_star, photo_id))
                conn.commit()
            finally:
                conn.close()
            return json_response(HTTPStatus.OK, {"id": photo_id, "starred": new_star})

        if parts == ["api", "mark_all_reviewed"]:
            conn = open_db(db_path)
            try:
                cur = conn.execute(
                    """
                    UPDATE photos
                    SET starred = -1
                    WHERE is_image = 1 AND status = 'done' AND COALESCE(starred, 0) = 0
                    """
                )
                updated = cur.rowcount
                conn.commit()
                stats = query_stats(conn)
            finally:
                conn.close()
            return json_response(HTTPStatus.OK, {"updated": updated, "stats": stats})

        if parts == ["api", "category", "reorder"]:
            try:
                payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
                cat_name = str(payload.get("category", "")).strip()
                photo_ids = [int(x) for x in payload.get("photo_ids", [])]
            except Exception:
                return json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
            conn = open_db(db_path)
            try:
                for pos, pid in enumerate(photo_ids, start=1):
                    conn.execute(
                        "UPDATE photos SET rank_order = ? WHERE id = ? AND category = ?",
                        (pos, pid, cat_name),
                    )
                conn.commit()
            finally:
                conn.close()
            return json_response(HTTPStatus.OK, {"ok": True})

        if parts == ["api", "state"]:
            try:
                payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
            except Exception:
                return json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
            conn = open_db(db_path)
            try:
                save_reviewer_state(conn, payload)
            finally:
                conn.close()
            return json_response(HTTPStatus.OK, {"ok": True})

        if parts == ["api", "categories"]:
            try:
                payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
                name = str(payload.get("name", "")).strip()
            except Exception:
                return json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
            if not name:
                return json_response(HTTPStatus.BAD_REQUEST, {"error": "Category name required"})
            conn = open_db(db_path)
            try:
                conn.execute("INSERT OR IGNORE INTO categories (name) VALUES (?)", (name,))
                conn.commit()
                cats = list_categories(conn)
            finally:
                conn.close()
            return json_response(HTTPStatus.OK, {"name": name, "categories": cats})

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "photo" and parts[3] == "crop" and parts[2].isdigit():
            if Image is None:
                return json_response(HTTPStatus.INTERNAL_SERVER_ERROR, {"error": "Pillow (PIL) is required on server for cropping"})
            photo_id = int(parts[2])
            try:
                payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
                fx = max(0.0, min(1.0, float(payload["x"])))
                fy = max(0.0, min(1.0, float(payload["y"])))
                fw = max(0.01, min(1.0 - fx, float(payload["w"])))
                fh = max(0.01, min(1.0 - fy, float(payload["h"])))
            except Exception:
                return json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid crop coordinates"})

            conn = open_db(db_path)
            try:
                cols = {r["name"] for r in conn.execute("PRAGMA table_info(photos)").fetchall()}
                orig_col = ", original_path" if "original_path" in cols else ""
                row = conn.execute(
                    f"SELECT id, folder_name, file_name, thumb_path{orig_col} FROM photos WHERE id = ?",
                    (photo_id,),
                ).fetchone()
                if not row:
                    return json_response(HTTPStatus.NOT_FOUND, {"error": "Photo not found"})

                target_file = resolve_original_file(row, originals_root)
                thumb_file: Optional[Path] = None
                if row["thumb_path"]:
                    rel_t = resolve_rel_thumb(row["thumb_path"], thumb_root)
                    if rel_t and thumb_root is not None:
                        cand_t = (thumb_root / rel_t).resolve()
                        if cand_t.is_file():
                            thumb_file = cand_t
                    elif Path(row["thumb_path"]).is_file():
                        thumb_file = Path(row["thumb_path"]).resolve()

                src_file = target_file or thumb_file
                if src_file is None or not src_file.is_file():
                    return json_response(HTTPStatus.NOT_FOUND, {"error": "Image file not found on disk"})

                with Image.open(src_file) as im:
                    im = ImageOps.exif_transpose(im)
                    w_px, h_px = im.size
                    left = max(0, min(w_px - 1, int(round(fx * w_px))))
                    top = max(0, min(h_px - 1, int(round(fy * h_px))))
                    right = max(left + 1, min(w_px, int(round((fx + fw) * w_px))))
                    bottom = max(top + 1, min(h_px, int(round((fy + fh) * h_px))))
                    cropped = im.crop((left, top, right, bottom))
                    if cropped.mode not in ("RGB", "L"):
                        cropped = cropped.convert("RGB")
                    elif cropped.mode == "L":
                        cropped = cropped.convert("RGB")
                    new_w, new_h = cropped.size
                    tmp_out = src_file.with_suffix(".crop.tmp.jpg")
                    cropped.save(tmp_out, format="JPEG", quality=90, optimize=True)
                    os.replace(tmp_out, src_file)

                    if thumb_file is not None and thumb_file != src_file:
                        th = cropped.copy()
                        resampling = getattr(getattr(Image, "Resampling", Image), "LANCZOS", Image.LANCZOS)
                        th.thumbnail((400, 400), resampling)
                        tmp_th = thumb_file.with_suffix(".crop.tmp.jpg")
                        th.save(tmp_th, format="JPEG", quality=85, optimize=True)
                        os.replace(tmp_th, thumb_file)

                res_str = f"{new_w}x{new_h}"
                conn.execute(
                    "UPDATE photos SET width = ?, height = ?, resolution = ? WHERE id = ?",
                    (new_w, new_h, res_str, photo_id),
                )
                conn.commit()
            finally:
                conn.close()

            return json_response(HTTPStatus.OK, {"ok": True, "width": new_w, "height": new_h, "resolution": res_str})

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "photo" and parts[3] == "category" and parts[2].isdigit():
            photo_id = int(parts[2])
            try:
                payload = json.loads(body_bytes.decode("utf-8")) if body_bytes else {}
                cat = payload.get("category")
                cat_val = str(cat).strip() if cat is not None and str(cat).strip() else None
            except Exception:
                return json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})
            conn = open_db(db_path)
            try:
                cur = conn.execute(
                    "UPDATE photos SET category = ? WHERE id = ?",
                    (cat_val, photo_id),
                )
                if cur.rowcount == 0:
                    return json_response(HTTPStatus.NOT_FOUND, {"error": "Photo not found"})
                conn.commit()
            finally:
                conn.close()
            return json_response(HTTPStatus.OK, {"id": photo_id, "category": cat_val})

        if len(parts) == 4 and parts[0] == "api" and parts[1] == "photo" and parts[3] == "star" and parts[2].isdigit():
            photo_id = int(parts[2])
            delta = 1
            set_val: Optional[int] = None
            if body_bytes:
                try:
                    payload = json.loads(body_bytes.decode("utf-8"))
                    if "set" in payload and payload["set"] is not None:
                        set_val = int(payload["set"])
                    else:
                        delta = int(payload.get("delta", 1))
                except Exception:
                    return json_response(HTTPStatus.BAD_REQUEST, {"error": "Invalid JSON"})

            conn = open_db(db_path)
            try:
                if set_val is not None:
                    cur = conn.execute(
                        "UPDATE photos SET starred = ? WHERE id = ?",
                        (set_val, photo_id),
                    )
                elif delta > 0:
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
                    return json_response(HTTPStatus.NOT_FOUND, {"error": "Photo not found"})
                conn.commit()
                row = conn.execute("SELECT starred FROM photos WHERE id = ?", (photo_id,)).fetchone()
                stats = query_stats(conn)
            finally:
                conn.close()

            return json_response(HTTPStatus.OK, {"id": photo_id, "starred": row["starred"], "stats": stats})

        return text_error(HTTPStatus.NOT_FOUND, "Not found")

    return text_error(HTTPStatus.METHOD_NOT_ALLOWED, "Method not allowed")


class PhotoReviewerHandler(BaseHTTPRequestHandler):
    db_path: Path
    thumb_root: Optional[Path]
    thumb_url_prefix: str = ""
    originals_root: Optional[Path] = None

    def log_message(self, format: str, *args: Any) -> None:
        pass

    def _handle(self, method: str) -> None:
        parsed = urllib.parse.urlparse(self.path)
        length = int(self.headers.get("Content-Length", "0") or 0)
        body_bytes = self.rfile.read(min(length, 65536)) if length > 0 and method == "POST" else b""
        status, headers, body = dispatch_request(
            method=method,
            path=parsed.path,
            query=parsed.query,
            raw_cookie=self.headers.get("Cookie", ""),
            body_bytes=body_bytes,
            db_path=self.db_path,
            thumb_root=self.thumb_root,
            base_path="",
            thumb_url_prefix=self.thumb_url_prefix,
            originals_root=self.originals_root,
        )
        self.send_response(status)
        for k, v in headers:
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self) -> None:
        self._handle("GET")

    def do_POST(self) -> None:
        self._handle("POST")


def resolve_db_and_thumbs(
    db_arg: Optional[str] = None,
    thumb_arg: Optional[str] = None,
    originals_arg: Optional[str] = None,
) -> Tuple[Path, Optional[Path], Optional[Path]]:
    env_db = os.environ.get("PHOTO_DB_PATH") or os.environ.get("PHOTOS_DB")
    if db_arg:
        db_path = Path(db_arg).resolve()
    elif env_db:
        db_path = Path(env_db).resolve()
    else:
        cwd_db = Path(DEFAULT_DB_PATH).resolve()
        script_db = (Path(__file__).resolve().parent / "makerspace_photos" / "photos.db").resolve()
        db_path = cwd_db if cwd_db.is_file() else script_db

    env_thumb = os.environ.get("PHOTO_THUMB_ROOT")
    if thumb_arg:
        thumb_root = Path(thumb_arg).resolve()
    elif env_thumb:
        thumb_root = Path(env_thumb).resolve()
    else:
        thumb_root = (db_path.parent / "thumbnails").resolve()

    env_orig = os.environ.get("PHOTO_ORIGINALS_ROOT")
    if originals_arg:
        orig_root = Path(originals_arg).resolve()
    elif env_orig:
        orig_root = Path(env_orig).resolve()
    else:
        orig_root = (db_path.parent / "originals").resolve()

    return (
        db_path,
        (thumb_root if thumb_root.exists() else None),
        (orig_root if orig_root.exists() else None),
    )


def run_cgi() -> int:
    db_path, thumb_root, originals_root = resolve_db_and_thumbs()
    if not db_path.is_file():
        status, headers, body = text_error(HTTPStatus.INTERNAL_SERVER_ERROR, f"Database not found: {db_path}")
    else:
        method = os.environ.get("REQUEST_METHOD", "GET").upper()
        path = os.environ.get("PATH_INFO", "/") or "/"
        query = os.environ.get("QUERY_STRING", "")
        raw_cookie = os.environ.get("HTTP_COOKIE", "")
        base_path = os.environ.get("SCRIPT_NAME", "").rstrip("/")
        thumb_url_prefix = os.environ.get("PHOTO_THUMB_URL_PREFIX", "").strip()
        length = int(os.environ.get("CONTENT_LENGTH", "0") or 0)
        body_bytes = sys.stdin.buffer.read(min(length, 65536)) if length > 0 and method == "POST" else b""
        status, headers, body = dispatch_request(
            method=method,
            path=path,
            query=query,
            raw_cookie=raw_cookie,
            body_bytes=body_bytes,
            db_path=db_path,
            thumb_root=thumb_root,
            base_path=base_path,
            thumb_url_prefix=thumb_url_prefix,
            originals_root=originals_root,
        )

    reason = HTTPStatus(status).phrase if isinstance(status, int) else "OK"
    out = sys.stdout.buffer
    out.write(f"Status: {int(status)} {reason}\r\n".encode("ascii"))
    for k, v in headers:
        out.write(f"{k}: {v}\r\n".encode("latin-1"))
    out.write(b"\r\n")
    out.write(body)
    out.flush()
    return 0


def parse_args(argv=None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Standalone web server or Apache CGI script for photo reviewing.")
    parser.add_argument("--db", default=None, help=f"Path to photos.db (default: {DEFAULT_DB_PATH})")
    parser.add_argument(
        "--thumb-root",
        default=None,
        help="Optional root directory to restrict thumbnail serving (default: <db-dir>/thumbnails)",
    )
    parser.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default: {DEFAULT_HOST})")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"HTTP port (default: {DEFAULT_PORT})")
    parser.add_argument("--thumb-url-prefix", default=None, help="Optional static URL prefix for thumbnails (e.g. /photos)")
    parser.add_argument("--originals-root", default=None, help="Optional root directory for full-size originals (default: <db-dir>/originals)")
    parser.add_argument("--cgi", action="store_true", help="Run as a single-request CGI script")
    return parser.parse_args(argv)


def main(argv=None) -> int:
    if os.environ.get("GATEWAY_INTERFACE"):
        return run_cgi()

    args = parse_args(argv)
    if args.cgi:
        return run_cgi()

    db_path, thumb_root, originals_root = resolve_db_and_thumbs(args.db, args.thumb_root, args.originals_root)
    if not db_path.is_file():
        print(f"Database not found: {db_path}", file=sys.stderr)
        return 1

    class BoundHandler(PhotoReviewerHandler):
        pass

    BoundHandler.db_path = db_path
    BoundHandler.thumb_root = thumb_root
    BoundHandler.originals_root = originals_root
    BoundHandler.thumb_url_prefix = (
        args.thumb_url_prefix or os.environ.get("PHOTO_THUMB_URL_PREFIX", "")
    ).strip()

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

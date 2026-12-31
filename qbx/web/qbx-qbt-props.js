/**
 * Live qbx overlays for the vendored WebUI property tabs (HTTP Sources + Content).
 * Loaded after qbx-inject.js. Never paints static/fake status — every mark is
 * from a live probe or the current file catalog.
 *
 * The WebUI uses a *fixed-header* table plus a *body* table, and virtual
 * scrolling. Never insert extra <td>/<tr> into those tables: that shifts
 * DynamicTable columns and breaks the Content tab's firstElementChild
 * contract. Marks live inside existing cells; other-locations live in a
 * panel under the files table.
 */
(function () {
  "use strict";

  function host() {
    return window.qbxHost || null;
  }

  function api(path, opts) {
    if (host() && typeof host().api === "function") return host().api(path, opts);
    const headers = { "Content-Type": "application/json" };
    try {
      const t = localStorage.getItem("qbx_token") || "";
      if (t) headers["X-API-Token"] = t;
    } catch (_) {}
    return fetch(path, Object.assign({ headers: headers }, opts || {})).then(function (res) {
      if (!res.ok) throw new Error(res.statusText || "request failed");
      return res.status === 204 ? null : res.json();
    });
  }

  function currentHash() {
    try {
      if (window.torrentsTable && typeof window.torrentsTable.getCurrentTorrentID === "function") {
        return window.torrentsTable.getCurrentTorrentID() || "";
      }
    } catch (_) {}
    return (host() && host().firstHash && host().firstHash()) || "";
  }

  function tabVisible(id) {
    const el = document.getElementById(id);
    if (!el) return false;
    if (el.classList.contains("invisible")) return false;
    const toggle = document.getElementById("propertiesPanel_collapseToggle");
    if (toggle && toggle.classList.contains("panel-expand")) return false;
    return true;
  }

  /** Body table only — the first table under these divs is the frozen header. */
  function bodyTable(divId) {
    return document.querySelector("#" + divId + " > table.dynamicTable");
  }

  function bodyRows(divId) {
    const table = bodyTable(divId);
    if (!table) return [];
    return Array.prototype.slice.call(table.querySelectorAll("tbody tr"));
  }

  function rowId(tr) {
    return (tr.dataset && tr.dataset.rowId) || tr.getAttribute("data-row-id") || "";
  }

  function mark(el, kind, title) {
    el.className = "qbxHealthMark qbxHealthMark--" + kind;
    el.title = title || kind;
    el.textContent = kind === "ok" ? "✓" : kind === "dead" ? "✗" : kind === "checking" ? "…" : "?";
  }

  function applyCachedMark(span, url) {
    const cached = webseedCache[url];
    if (!cached) mark(span, "checking", "Checking…");
    else if (cached.ok) {
      mark(
        span,
        "ok",
        "HTTP " + cached.status_code + " · " + cached.latency_ms + " ms · " + (cached.method || "HEAD"),
      );
    } else if (cached.dead) {
      mark(span, "dead", "HTTP " + cached.status_code + " — not a valid source");
    } else {
      mark(span, "unknown", cached.error || "Unreachable — not treated as dead");
    }
  }

  // --- HTTP Sources -------------------------------------------------------

  let webseedTimer = 0;
  let webseedHash = "";
  const webseedCache = {}; // url -> probe row

  function ensureWebseedMarks() {
    bodyRows("torrentWebseedsTableDiv").forEach(function (tr) {
      const url = rowId(tr);
      if (!url) return;
      const td = tr.querySelector("td");
      if (!td) return;
      let span = td.querySelector(":scope > .qbxHealthMark");
      if (!span) {
        span = document.createElement("span");
        td.insertBefore(span, td.firstChild);
      }
      applyCachedMark(span, url);
    });
  }

  function applyWebseedMarks(sources) {
    (sources || []).forEach(function (row) {
      if (row && row.url) webseedCache[row.url] = row;
    });
    ensureWebseedMarks();
  }

  let webseedInflight = false;
  async function refreshWebseeds() {
    if (!tabVisible("propWebSeeds")) return;
    const hash = currentHash();
    if (!hash) return;
    if (webseedInflight) return;
    if (hash !== webseedHash) {
      webseedHash = hash;
      Object.keys(webseedCache).forEach(function (k) {
        delete webseedCache[k];
      });
    }
    ensureWebseedMarks();
    webseedInflight = true;
    try {
      const data = await api("/api/torrents/" + encodeURIComponent(hash) + "/webseeds/health");
      applyWebseedMarks(data && data.sources);
    } catch (err) {
      console.warn("[qbx] webseed health", err);
    } finally {
      webseedInflight = false;
    }
  }

  function scheduleWebseeds() {
    clearTimeout(webseedTimer);
    webseedTimer = setTimeout(function () {
      void refreshWebseeds();
    }, 200);
  }

  // --- Content tab --------------------------------------------------------

  let filesTimer = 0;
  let filesHash = "";
  let filesByIndex = {};
  let filesByName = {};
  let openFileKey = "";

  function lookupFile(tr) {
    const fileEl = tr.querySelector("[data-file-id]");
    if (fileEl) {
      const idx = Number(fileEl.getAttribute("data-file-id"));
      if (!Number.isNaN(idx) && idx >= 0 && filesByIndex[idx]) return filesByIndex[idx];
    }
    const span = tr.querySelector("span[id^='filesTablefileName']");
    if (!span) return null;
    const name = span.textContent || "";
    if (filesByName[name]) return filesByName[name];
    for (const key in filesByName) {
      if (key === name || key.endsWith("/" + name) || key.endsWith("\\" + name)) return filesByName[key];
    }
    return null;
  }

  function paintCrossProgress(tr, file) {
    const bar = tr.querySelector("progress-bar");
    if (!bar) return;
    const td = bar.parentElement;
    if (!td) return;
    td.classList.add("qbxProgressTd");
    let overlay = td.querySelector(":scope > .qbxCrossFill");
    if (!file) {
      if (overlay) overlay.style.display = "none";
      return;
    }
    if (!overlay) {
      overlay = document.createElement("div");
      overlay.className = "qbxCrossFill";
      td.appendChild(overlay);
    }
    const own = Math.max(0, Math.min(100, Number(file.progress || 0) * 100));
    const cross = Math.max(0, Math.min(100, Number(file.cross_progress || 0) * 100));
    overlay.style.left = own + "%";
    overlay.style.width = Math.max(0, cross - own) + "%";
    overlay.title = file.complete_elsewhere
      ? "Complete copy exists in another torrent"
      : cross > own
        ? Math.round(cross - own) + "% already present in another torrent"
        : "No extra bytes found in another torrent";
    overlay.style.display = cross > own + 0.5 ? "block" : "none";
  }

  function fileLocPanel() {
    let el = document.getElementById("qbxFileLocPanel");
    if (el) return el;
    const hostEl = document.getElementById("propFiles") || document.getElementById("torrentFiles");
    if (!hostEl) return null;
    el = document.createElement("div");
    el.id = "qbxFileLocPanel";
    el.className = "qbxFileLocPanel";
    const title = document.createElement("div");
    title.className = "qbxFileLocTitle";
    title.textContent = "Other locations";
    const body = document.createElement("div");
    body.className = "qbxFileLocBody";
    body.id = "qbxFileLocBody";
    body.textContent = "Select a file and click ▸ to see other torrents that hold the same content. Empty until qbx has catalogued files.";
    el.appendChild(title);
    el.appendChild(body);
    hostEl.appendChild(el);
    return el;
  }

  function showOccurrences(file) {
    fileLocPanel();
    const body = document.getElementById("qbxFileLocBody");
    if (!body) return;
    body.textContent = "";
    if (!file) {
      body.textContent = "No file metadata for this row yet.";
      return;
    }
    const head = document.createElement("div");
    head.className = "qbxFileLocCurrent";
    head.textContent = file.name || "(unnamed file)";
    body.appendChild(head);
    body.appendChild(renderOccurrencePanel(file));
  }

  function renderOccurrencePanel(file) {
    const box = document.createElement("div");
    box.className = "qbxFileOcc";
    if (!file.occurrences || !file.occurrences.length) {
      const empty = document.createElement("div");
      empty.className = "qbxFileOccEmpty";
      empty.textContent = "No other torrent in the catalog currently holds this file.";
      box.appendChild(empty);
      return box;
    }
    file.occurrences.forEach(function (occ) {
      const row = document.createElement("div");
      row.className = "qbxFileOccRow";
      const pct = Math.round(Number(occ.progress || 0) * 1000) / 10;
      const hash = occ.hash || "";
      const name = occ.torrent_name || hash.slice(0, 10) || "(torrent)";
      const path = occ.path || occ.name || "";
      const pctEl = document.createElement("span");
      pctEl.className = "qbxFileOccPct";
      pctEl.textContent = occ.complete ? "✓" : pct + "%";
      const nameEl = document.createElement("span");
      nameEl.className = "qbxFileOccName";
      nameEl.textContent = name;
      const pathEl = document.createElement("span");
      pathEl.className = "qbxFileOccPath";
      pathEl.textContent = path;
      row.appendChild(pctEl);
      row.appendChild(nameEl);
      row.appendChild(pathEl);
      row.title = hash + "\n" + path;
      row.addEventListener("click", function (ev) {
        ev.stopPropagation();
        if (host() && host().selectHash) host().selectHash(hash);
      });
      box.appendChild(row);
    });
    return box;
  }

  function enhanceFileRow(tr) {
    const collapse = tr.querySelector(".filesTableCollapseIcon");
    const isFolder = collapse && collapse.style.display !== "none";
    if (isFolder) {
      const stale = tr.querySelector(".qbxFileExpand");
      if (stale) stale.remove();
      return;
    }
    const file = lookupFile(tr);
    paintCrossProgress(tr, file);
    const occCount = file && file.occurrences ? file.occurrences.length : 0;
    const nameTd = tr.querySelector("td.column_name") || tr.querySelector("td:nth-child(2)") || tr.querySelector("td");
    if (!nameTd) return;
    let btn = nameTd.querySelector(":scope > .qbxFileExpand");
    const key = rowId(tr);
    if (!btn) {
      btn = document.createElement("button");
      btn.type = "button";
      btn.className = "qbxFileExpand";
      btn.title = "Show paths in other torrents";
      // Append — never insertBefore(firstChild). The WebUI's name cell
      // indexes children[0]=collapse, [1]=folder icon, [2]=filename.
      nameTd.appendChild(btn);
      btn.addEventListener("click", function (ev) {
        ev.stopPropagation();
        const current = lookupFile(tr);
        const thisKey = rowId(tr);
        const opening = openFileKey !== thisKey;
        bodyRows("torrentFilesTableDiv").forEach(function (other) {
          other.classList.remove("qbxFileOpen");
        });
        if (opening) {
          openFileKey = thisKey;
          tr.classList.add("qbxFileOpen");
          showOccurrences(current);
        } else {
          openFileKey = "";
          const body = document.getElementById("qbxFileLocBody");
          if (body) {
            body.textContent = "Select a file and click ▸ to see other torrents that hold the same content.";
          }
        }
        enhanceFilesTable();
      });
    }
    const open = openFileKey && openFileKey === key;
    tr.classList.toggle("qbxFileOpen", Boolean(open));
    btn.textContent = (open ? "▾ " : "▸ ") + (occCount || "");
    if (open) showOccurrences(file);
  }

  function enhanceFilesTable() {
    fileLocPanel();
    bodyRows("torrentFilesTableDiv").forEach(enhanceFileRow);
  }

  let filesInflight = false;
  async function refreshFiles() {
    if (!tabVisible("propFiles")) return;
    const hash = currentHash();
    if (!hash) return;
    if (filesInflight) return;
    if (hash !== filesHash) {
      filesHash = hash;
      filesByIndex = {};
      filesByName = {};
      openFileKey = "";
    }
    filesInflight = true;
    try {
      const data = await api("/api/torrents/" + encodeURIComponent(hash) + "/file-locations");
      filesByIndex = {};
      filesByName = {};
      (data.files || []).forEach(function (f) {
        filesByIndex[f.index] = f;
        filesByName[f.name] = f;
      });
      enhanceFilesTable();
    } catch (err) {
      console.warn("[qbx] file locations", err);
    } finally {
      filesInflight = false;
    }
  }

  function scheduleFiles() {
    clearTimeout(filesTimer);
    filesTimer = setTimeout(function () {
      void refreshFiles();
    }, 250);
  }

  // --- observers ----------------------------------------------------------

  function watch() {
    const props = document.getElementById("propertiesPanel") || document.body;
    const obs = new MutationObserver(function () {
      if (tabVisible("propWebSeeds")) {
        ensureWebseedMarks();
        scheduleWebseeds();
      }
      if (tabVisible("propFiles")) {
        enhanceFilesTable();
        scheduleFiles();
      }
    });
    obs.observe(props, { childList: true, subtree: true, attributes: true, attributeFilter: ["class"] });

    document.addEventListener("click", function (ev) {
      const id = ev.target && ev.target.id;
      if (id === "propWebSeedsLink" || (ev.target.closest && ev.target.closest("#propWebSeedsLink"))) {
        scheduleWebseeds();
      }
      if (id === "propFilesLink" || (ev.target.closest && ev.target.closest("#propFilesLink"))) {
        scheduleFiles();
      }
    });

    setInterval(function () {
      if (tabVisible("propWebSeeds")) void refreshWebseeds();
      if (tabVisible("propFiles")) void refreshFiles();
    }, 8000);
  }

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", watch);
  } else {
    watch();
  }
})();

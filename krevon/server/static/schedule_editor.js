/* ============================================================
 * schedule_editor.js — weekly slot grid editor
 *
 * Studio-style two-pane editor: tag sidebar (left) + 7×24 grid (right).
 *
 * Interaction modes:
 *   - Drag a chip from the sidebar onto a cell to assign.
 *   - Click a chip to "arm the cursor"; subsequent cell clicks paint.
 *     ESC unloads the cursor.
 *   - Drop a SECOND tag onto a cell that already has one → splits into
 *     half-hour primary+secondary. (Cell already split → drop is a no-op.
 *     Clear via the modal to reset.)
 *   - Click a cell (no cursor armed) → opens the per-slot modal:
 *     Tag / Event / Empty toggle, with Advanced collapse for tag mode.
 *
 * DOM ids it owns (defined in schedule.html):
 *   #schedule-editor-shell        wrapper around sidebar + grid
 *   #sidebar-cursor               armed-tag banner inside sidebar
 *   #sidebar-genre-filter         genre dropdown
 *   #sidebar-text-filter          text filter input
 *   #sidebar-chips                chip list container
 *   #week-grid                    grid host
 *   #cell-edit-modal              slot edit popup
 *   #selection-toolbar            multi-select status row
 *
 * Public API (window.ScheduleEditor):
 *   .load(stationName)              fetch + render the grid for a station
 *   .save()                         PUT working config back to master
 *   .getWorkingConfig()             current in-memory copy
 *   .clearSelection()
 *   .editCurrentSelection()
 *   .applyCellEdit()                Apply button → write modal back to slot
 *   .closeCellEditModal()
 *
 * State is module-private so re-loading a different station doesn't leak.
 * ============================================================ */

(function () {
    const DAYS = ['monday','tuesday','wednesday','thursday','friday','saturday','sunday'];
    const DAY_SHORT = {monday:'Mon',tuesday:'Tue',wednesday:'Wed',thursday:'Thu',friday:'Fri',saturday:'Sat',sunday:'Sun'};
    const DAY_LONG  = {monday:'Monday',tuesday:'Tuesday',wednesday:'Wednesday',thursday:'Thursday',friday:'Friday',saturday:'Saturday',sunday:'Sunday'};

    // Cell tinting (must match player guides + Mac Tk).
    const GRID_CELL_BG = [0x0d, 0x11, 0x17];
    const GRID_TINT_ALPHA = 0.70;
    const CHIP_BG = [0x1a, 0x1a, 0x1a];
    const CHIP_TINT_ALPHA = 0.55;

    // Module-private state. Reset on every load() call.
    let stationName = null;
    let workingConfig = null;        // { station_conf: {...} } working copy
    let availableTags = new Set();   // tags from library + this station's catalog
    // Phase 3.5 followup: map global_tags UUID → human-readable
    // name. Populated in initializeStationView() from /tags. Used by
    // renderChipHtml() so the SHOWS sidebar shows "Cheers" instead
    // of "78ce9ae9-84ee-4...". data-tag stays the UUID so drag-drop
    // wires the right value into day_block cells.
    let tagNameByUuid = {};
    // Custom tags (operator-curated pools authored on /static/tags.html).
    // List of {id, name, color, ...} pulled from /tags filtered to
    // is_genre=false && is_system=false. Rendered as the TAGS
    // section in the sidebar; drag-drop writes the tag's UUID
    // into day_block cells. 2026-05-10.
    let customTagsList = [];
    // Sidebar scope filter — 'all' | 'genres' | 'tags' | 'shows'.
    // Default 'all' shows every section (current behavior pre-pills).
    // Driven by .sidebar-scope-pill clicks. Sequences section is
    // always visible regardless of scope.
    let sidebarScope = 'all';
    let availableSequences = new Set();
    let genresData = {};             // raw /system/genres response
    let genreColorByTag = {};        // tag -> blended hex (for grid tinting)
    let chipColorByTag  = {};        // tag -> blended hex (for chip tinting)
    let genreOfTag = {};             // tag -> genre name (for filter)
    let selectedCells = [];
    let anchorCell = null;
    let pendingEditCells = [];
    let isDirty = false;
    let armedTag = null;             // currently "loaded cursor" tag (or null)
    let armedSeq = null;             // currently "loaded cursor" sequence {seq, tag} (or null)
    let dragTag = null;              // tag currently being dragged
    let modalMode = 'tag';           // 'tag' | 'event' | 'empty'
    let seqWarningAcked = false;     // user clicked "Use anyway" on the
                                     // sequence-conflict warning for the
                                     // currently-open modal session
    let undoStack = [];              // ring-buffer of station_conf snapshots
    let redoStack = [];              // populated when undo() pops
    const UNDO_LIMIT = 50;           // bound memory; ~50 edits feels like
                                     // "deep enough to forgive everything
                                     // I just did" without bloating
    let copiedSlot = null;           // last "Copy Slot" payload (full slot dict)
    let copiedDay  = null;           // last "Copy Day" payload (hours dict)
    // §17/Phase 11D: single-cell keyboard clipboard. Populated by
    // Cmd/Ctrl+C on the active selection's first cell, consumed by
    // Cmd/Ctrl+V at any selected cell. Stores a deep-cloned head
    // dict (e.g. {tags: 'X', sequence: 'Y'} or {event: 'signoff'}).
    let cellClipboard = null;

    // ----------------------------------------------------------
    // Phase 11C / §17: cell-keyed authoring schema layer
    //
    // The on-disk JSON shape is now cell-keyed: every 30-min cell
    // from "00:00" to "23:30" is its own key in the day block. The
    // migration tool (tools/migrate_to_cell_keyed.py) converts
    // legacy hour-keyed configs in place. This editor's working_config
    // is ALWAYS cell-keyed in memory after load.
    //
    // 11C.1 ships the data layer:
    //   - tagDurationsByTag      lookup populated from /tags/metadata
    //   - normalizeToCellKeyed   convert any incoming station_conf
    //                              (hour-keyed legacy or cell-keyed
    //                              modern) into a uniform cell-keyed
    //                              shape
    //   - hourCell(dayObj, hour) read the HEAD cell at "HH:00" with
    //                              fallback to legacy hour key. Used
    //                              by every render/edit site that
    //                              previously did `dayObj[String(h)]`,
    //                              so the existing hour-grid UI keeps
    //                              working against cell-keyed data.
    //
    // 11C.2+ rebuilds the grid render to be 30-min native (every
    // 30-min cell is its own row, with explicit head/continued/
    // signoff/offair visuals). For 11C.1 we keep the existing hour
    // grid working as a back-compat surface.
    // ----------------------------------------------------------
    let tagDurationsByTag = {};

    async function loadTagDurations() {
        try {
            const r = await window.krevonApi.get('tags/metadata');
            const out = {};
            const items = (r && (r.tags || r.items)) || [];
            for (const it of items) {
                const t = it && it.tag;
                const nd = it && it.normal_duration_minutes;
                if (t && nd) out[t] = parseInt(nd, 10);
            }
            return out;
        } catch (e) {
            return {};
        }
    }

    function _hourValueToCells(value, hour, tagDurations) {
        // Mirror tools/migrate_to_cell_keyed.py per-hour logic.
        // Returns array of [offset_minutes_in_hour, cell_dict].
        if (value === null || value === undefined) {
            return [[0, {event: 'offair'}], [30, {event: 'offair'}]];
        }
        if (typeof value !== 'object') return [];
        const ev = value.event;
        if (ev === 'signoff') {
            return [[0, {event: 'signoff'}], [30, {event: 'signoff'}]];
        }
        if (ev === 'offair' || ev === 'continued') {
            return [[0, {event: ev}], [30, {event: ev}]];
        }
        const tags = value.tags;
        if (tags == null) {
            return [[0, {event: 'offair'}], [30, {event: 'offair'}]];
        }
        if (typeof tags === 'string') {
            return _stringTagToCells(tags, value, tagDurations);
        }
        if (Array.isArray(tags)) {
            if (!tags.length) return [];
            if (tags.length === 1) {
                return _stringTagToCells(tags[0], value, tagDurations);
            }
            if (tags.length > 2) {
                // 4×15-min model removed in §17 — fall back to offair
                // pair so the operator at least sees something. The
                // migration tool's stricter rejection runs server-side.
                return [[0, {event: 'offair'}], [30, {event: 'offair'}]];
            }
            const a = tags[0], b = tags[1];
            if (a === b) return _stringTagToCells(a, value, tagDurations);
            const seq = value.sequence;
            const pass = {};
            for (const k of ['start_bump', 'end_bump', 'bump_dir',
                             'commercial_dir', 'schedule_increment']) {
                if (k in value) pass[k] = value[k];
            }
            const cellA = Object.assign({tags: a},
                seq ? {sequence: seq} : {}, pass);
            const cellB = Object.assign({tags: b},
                seq ? {sequence: seq} : {}, pass);
            return [[0, cellA], [30, cellB]];
        }
        return [];
    }

    function _stringTagToCells(tag, hourValue, tagDurations) {
        const nd = tagDurations[tag];
        const head = {tags: tag};
        if (hourValue.sequence != null) head.sequence = hourValue.sequence;
        for (const k of ['start_bump', 'end_bump', 'bump_dir',
                         'commercial_dir', 'schedule_increment']) {
            if (k in hourValue) head[k] = hourValue[k];
        }
        if (!nd || nd <= 0) {
            // No metadata: place head + offair filler so we don't
            // produce an empty hour. Operator should fix metadata.
            return [[0, head], [30, {event: 'offair'}]];
        }
        if (nd === 30) {
            return [[0, Object.assign({}, head)],
                    [30, Object.assign({}, head)]];
        }
        const out = [[0, head]];
        const nCont = Math.floor(nd / 30) - 1;
        for (let i = 0; i < nCont; i++) {
            out.push([(i + 1) * 30, {event: 'continued'}]);
        }
        return out;
    }

    function _expandHourKeyedDay(hourBlock, tagDurations) {
        // Walk hours 0..23 → 48-cell flat dict.
        const cells = {};  // minutes-from-midnight → cell dict
        for (let h = 0; h < 24; h++) {
            const v = hourBlock[String(h)];
            const produced = _hourValueToCells(v, h, tagDurations);
            for (const [offset, cell] of produced) {
                const cm = h * 60 + offset;
                if (cm >= 1440) continue;
                // Continuation chains can collide here — first-write
                // wins. The migration tool errors on conflicts; UI
                // is more permissive (the user is editing).
                if (cells[cm] === undefined) cells[cm] = cell;
            }
        }
        // Fill any missing cells with offair (every cell explicit per §17.2.1)
        for (let h = 0; h < 24; h++) {
            for (const m of [0, 30]) {
                const cm = h * 60 + m;
                if (cells[cm] === undefined) {
                    cells[cm] = {event: 'offair'};
                }
            }
        }
        const out = {};
        const sortedMins = Object.keys(cells).map(Number)
            .sort((a, b) => a - b);
        for (const cm of sortedMins) {
            const hh = String(Math.floor(cm / 60)).padStart(2, '0');
            const mm = String(cm % 60).padStart(2, '0');
            out[`${hh}:${mm}`] = cells[cm];
        }
        return out;
    }

    function normalizeToCellKeyed(stationConf, tagDurations) {
        // Returns a deep-copied station_conf in cell-keyed shape.
        // Already-cell-keyed days are passed through unchanged; pure
        // hour-keyed days get expanded.
        const out = JSON.parse(JSON.stringify(stationConf || {}));
        for (const day of DAYS) {
            const block = out[day];
            if (!block || typeof block !== 'object') continue;
            const keys = Object.keys(block);
            const hasCellKeyed = keys.some(k => /^\d{1,2}:\d{2}$/.test(k));
            const hasHourKeyed = keys.some(k => /^\d+$/.test(k));
            if (hasCellKeyed && !hasHourKeyed) continue;  // already §17
            if (hasCellKeyed && hasHourKeyed) {
                // Mixed shape (e.g. partial hand-edit). Cell-keyed
                // wins per §17.2.1; strip hour-keyed remnants.
                const cleaned = {};
                for (const k of keys) {
                    if (/^\d{1,2}:\d{2}$/.test(k)) cleaned[k] = block[k];
                }
                out[day] = cleaned;
                continue;
            }
            // Pure hour-keyed legacy → expand
            out[day] = _expandHourKeyedDay(block, tagDurations);
        }
        return out;
    }

    function hourCell(dayObj, hour) {
        // Back-compat helper: existing hour-grid render reads via
        // `dayObj[String(h)]`. Replace with hourCell(dayObj, h) so
        // it works against cell-keyed shape too. Returns the HEAD
        // cell at HH:00 (cell-keyed) or the hour-keyed legacy value
        // if cell-keyed missing.
        if (!dayObj) return undefined;
        const padded = `${String(hour).padStart(2, '0')}:00`;
        const unpadded = `${hour}:00`;
        if (padded in dayObj) return dayObj[padded];
        if (unpadded in dayObj) return dayObj[unpadded];
        return dayObj[String(hour)];
    }

    function setHourCell(dayObj, hour, value) {
        // Mirror of hourCell for writes. Writes the HEAD cell at HH:00
        // and clears any HH:30 continuation if the new value is a
        // simple 30-min author (so we don't leave orphans). Multi-cell
        // continuation writes happen via writeChain() in 11C.3+.
        if (!dayObj) return;
        const padded = `${String(hour).padStart(2, '0')}:00`;
        const half = `${String(hour).padStart(2, '0')}:30`;
        if (value === undefined) {
            delete dayObj[padded];
            delete dayObj[half];
            // Strip legacy hour key too in case migration hasn't run
            delete dayObj[String(hour)];
            return;
        }
        dayObj[padded] = value;
        // For 11C.1 transition: keep HH:30 in sync with the head's
        // tag so the existing hour-grid UI's view (one cell per
        // hour) maps to V2's two-cell hour. 11C.2 replaces this
        // with proper 30-min row authoring.
        if (value && typeof value === 'object') {
            const ev = value.event;
            if (ev === 'signoff' || ev === 'offair') {
                dayObj[half] = {event: ev};
            } else if (value.tags) {
                const nd = tagDurationsByTag[
                    Array.isArray(value.tags) ? value.tags[0] : value.tags
                ];
                if (nd && nd >= 60) {
                    dayObj[half] = {event: 'continued'};
                } else {
                    // Default: same content in both 30-min cells (V1 semantics)
                    dayObj[half] = JSON.parse(JSON.stringify(value));
                }
            }
        }
        delete dayObj[String(hour)];
    }

    // ----------------------------------------------------------
    // Helpers
    // ----------------------------------------------------------
    function setDirty(v) {
        isDirty = !!v;
        const btn = document.getElementById('schedule-save-btn');
        if (btn) {
            btn.disabled = !isDirty;
            btn.textContent = isDirty ? 'Save Schedule' : 'Saved';
        }
        const pill = document.getElementById('schedule-dirty-pill');
        if (pill) pill.style.display = isDirty ? '' : 'none';
        const cancel = document.getElementById('schedule-cancel-btn');
        if (cancel) cancel.style.display = isDirty ? '' : 'none';
    }

    /**
     * Discard all unsaved changes by re-fetching the station config
     * from the server. Confirmation required since it's destructive
     * to the in-memory edits.
     */
    async function discardChanges() {
        if (!isDirty || !stationName) return;
        const ok = window.confirm(
            `Discard all unsaved changes to "${stationName}"?\n\n`
            + `The schedule will reload from the server. This can't be undone.`
        );
        if (!ok) return;
        await load(stationName);
        const note = document.getElementById('schedule-save-note');
        if (note) {
            note.textContent = 'Reverted to last saved state.';
            note.style.color = '#8b949e';
            setTimeout(() => { if (note) note.textContent = ''; }, 4000);
        }
    }

    /**
     * Wipe every slot on the current station back to off-air.
     * Confirmation required — destructive across all 7×24=168 slots.
     */
    function clearAll() {
        if (!workingConfig || !workingConfig.station_conf) return;
        const ok = window.confirm(
            `Clear every slot on "${stationName}" back to off-air?\n\n`
            + `The next Generate Schedule run will start from a blank week. `
            + `Already-generated on-air blocks stay until you wipe them.\n\n`
            + `Cmd/Ctrl+Z undoes this.`
        );
        if (!ok) return;
        pushUndo();
        const conf = workingConfig.station_conf;
        for (const day of DAYS) {
            if (conf[day]) conf[day] = {};
        }
        clearSelection();
        renderWeekGrid();
        setDirty(true);
    }

    // ----------------------------------------------------------
    // Undo / redo — ring-buffered snapshots of station_conf
    // ----------------------------------------------------------

    function snapshotConf() {
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf) return null;
        // structuredClone is fine here — the slot config is plain JSON
        // (no functions, no DOM refs, no Dates).
        return structuredClone(conf);
    }

    /**
     * Push the CURRENT state onto the undo stack BEFORE mutating.
     * Call this at the top of every mutation site (paint, apply, clear).
     * Clears the redo stack — once you make a new edit, the redo branch
     * is no longer reachable (standard text-editor semantics).
     */
    function pushUndo() {
        const snap = snapshotConf();
        if (!snap) return;
        undoStack.push(snap);
        if (undoStack.length > UNDO_LIMIT) undoStack.shift();
        redoStack = [];
    }

    // Called when a just-pushed undo frame turned out to be a no-op
    // (e.g. a drag-drop rejected because the slot was at its tag cap).
    // Keeps the undo stack clean — without this, a rejected drop would
    // still eat a slot in the user's undo history.
    function popUndoIfUnchanged() {
        if (!undoStack.length) return;
        const top = undoStack[undoStack.length - 1];
        const cur = snapshotConf();
        if (top === cur || JSON.stringify(top) === JSON.stringify(cur)) {
            undoStack.pop();
        }
    }

    function undo() {
        if (!undoStack.length) return;
        const cur = snapshotConf();
        const prev = undoStack.pop();
        if (cur) redoStack.push(cur);
        workingConfig.station_conf = prev;
        clearSelection();
        renderWeekGrid();
        renderSequencesPanel();
        setDirty(true);
    }
    function redo() {
        if (!redoStack.length) return;
        const cur = snapshotConf();
        const next = redoStack.pop();
        if (cur) undoStack.push(cur);
        workingConfig.station_conf = next;
        clearSelection();
        renderWeekGrid();
        renderSequencesPanel();
        setDirty(true);
    }

    function blendHexWithBg(hex, bg, alpha) {
        if (typeof hex !== 'string' || hex[0] !== '#') return null;
        let s = hex.slice(1);
        if (s.length === 3) s = s.split('').map(c => c + c).join('');
        if (s.length !== 6 && s.length !== 8) return null;
        const v = parseInt(s.slice(0, 6), 16);
        if (Number.isNaN(v)) return null;
        const fr = (v >> 16) & 0xff;
        const fg = (v >>  8) & 0xff;
        const fb =  v        & 0xff;
        const r = Math.round(fr * alpha + bg[0] * (1 - alpha));
        const g = Math.round(fg * alpha + bg[1] * (1 - alpha));
        const b = Math.round(fb * alpha + bg[2] * (1 - alpha));
        const h2 = (n) => n.toString(16).padStart(2, '0');
        return `#${h2(r)}${h2(g)}${h2(b)}`;
    }

    function fmtHour12(h) {
        if (h === 0) return '12am';
        if (h < 12) return `${h}am`;
        if (h === 12) return '12pm';
        return `${h - 12}pm`;
    }

    function fmtTime12(h, m) {
        // Phase 11C.2 / §17: half-hour-aware time label.
        // ":00" rows show the bold hour anchor ("12am", "1am"); ":30"
        // rows show the half-hour relative to the same anchor in
        // smaller numeric form (":30" — the period is implicit from
        // the row above so we don't repeat 1am/1:30am pair).
        if (m === 30) return ':30';
        return fmtHour12(h);
    }

    function cellAt(dayObj, hour, minute) {
        // §17 cell-keyed read at exactly HH:MM. Falls back to the
        // hour-keyed legacy value if cell-keyed missing AND minute=0
        // (legacy authoring is per-hour; the 30-min cell within a
        // legacy hour inherits the hour value at minute=0 only,
        // since normalizeToCellKeyed expands legacy on load).
        if (!dayObj) return undefined;
        const padded = `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`;
        if (padded in dayObj) return dayObj[padded];
        if (minute === 0) {
            const unpadded = `${hour}:00`;
            if (unpadded in dayObj) return dayObj[unpadded];
            return dayObj[String(hour)];
        }
        return undefined;
    }

    function setCellAt(dayObj, hour, minute, value) {
        // §17 cell-keyed write at exactly HH:MM. No splash to the
        // sibling cell — caller is responsible for writing each cell
        // it intends to author. Used by the 30-min row-aware
        // edit/drop paths in 11C.3+.
        if (!dayObj) return;
        const padded = `${String(hour).padStart(2, '0')}:${String(minute).padStart(2, '0')}`;
        if (value === undefined) {
            delete dayObj[padded];
        } else {
            dayObj[padded] = value;
        }
        // If the value clears or replaces a HEAD that had hour-keyed
        // legacy storage, remove the legacy key so the next save
        // doesn't double-write.
        if (minute === 0) {
            delete dayObj[String(hour)];
        }
    }

    function _stepCell(day, hour, minute) {
        // Advance to the next 30-min cell. Wraps day if hour rolls.
        // Returns {day, hour, minute, dayChanged}.
        let nm = minute + 30;
        let nh = hour;
        let nd = day;
        let dayChanged = false;
        if (nm >= 60) { nm = 0; nh += 1; }
        if (nh >= 24) {
            nh = 0;
            const idx = DAYS.indexOf(day);
            nd = DAYS[(idx + 1) % 7];
            dayChanged = true;
        }
        return { day: nd, hour: nh, minute: nm, dayChanged };
    }

    function _stepCellBackward(day, hour, minute) {
        let pm = minute - 30;
        let ph = hour;
        let pd = day;
        if (pm < 0) { pm = 30; ph -= 1; }
        if (ph < 0) {
            ph = 23;
            const idx = DAYS.indexOf(day);
            pd = DAYS[(idx + 6) % 7];
        }
        return { day: pd, hour: ph, minute: pm };
    }

    function findChainOwnerCell(conf, day, hour, minute) {
        // Walk backward from (day,hour,minute) through `continued`
        // cells; return the cell {day, hour, minute, slot, headTag}
        // of the head that owns this position. If the position
        // ITSELF is a head, return it. If it's not part of any
        // chain (signoff/offair/empty), return null.
        let cur = { day, hour, minute };
        // Bounded walk: cap at 48 cells = one full day. Old cap of 8
        // came from the legacy "spans ≤ 240 min" assumption; with
        // operator-authored span_cells (KREVON_SPAN_CELLS.md) a chain
        // can claim any number of cells up to end-of-day.
        for (let i = 0; i < 49; i++) {
            const slot = cellAt(conf[cur.day] || {}, cur.hour, cur.minute);
            if (!slot) return null;
            const ev = slot.event;
            if (ev === 'signoff' || ev === 'offair') return null;
            if (ev === 'continued' || slot.continued) {
                cur = _stepCellBackward(cur.day, cur.hour, cur.minute);
                continue;
            }
            // It's a head
            if (slot.tags !== undefined) {
                const tag = Array.isArray(slot.tags) ? slot.tags[0] : slot.tags;
                return {
                    day: cur.day, hour: cur.hour, minute: cur.minute,
                    slot, headTag: tag,
                };
            }
            return null;
        }
        return null;
    }

    // §17/Phase 11D: collect every cell of the chain that contains
    // (day, hour, minute) — head + all continuation cells. Used by
    // the on-hover highlight so operators can see at a glance how a
    // chain spans multiple 30-min slots (and crosses day boundaries).
    function collectChainCells(conf, day, hour, minute) {
        const owner = findChainOwnerCell(conf, day, hour, minute);
        if (!owner) return [];
        const cells = [{ day: owner.day, hour: owner.hour, minute: owner.minute }];
        let cur = _stepCell(owner.day, owner.hour, owner.minute);
        // Bounded walk — never spin if the data is malformed.
        for (let i = 0; i < 16; i++) {
            const slot = cellAt(conf[cur.day] || {}, cur.hour, cur.minute);
            if (!slot) break;
            if (slot.event === 'continued' || slot.continued) {
                cells.push({ day: cur.day, hour: cur.hour, minute: cur.minute });
                cur = _stepCell(cur.day, cur.hour, cur.minute);
                continue;
            }
            break;
        }
        return cells;
    }

    function chainCellsForTag(tag, tagDurations) {
        // How many 30-min cells the tag claims. Default 1 if no
        // metadata (operator should fix metadata; we still author
        // a single-cell head as the most graceful fallback).
        const nd = tagDurations && tagDurations[tag];
        if (!nd || nd <= 0) return 1;
        return Math.max(1, Math.floor(nd / 30));
    }

    function clearChainAt(conf, day, hour, minute) {
        // Clear the chain owned by (day,hour,minute) — assumed to be
        // a head cell. Removes the head itself and walks forward
        // through any consecutive `continued` cells, deleting them
        // (so the cell falls back to whatever default the renderer
        // shows; caller can then write a new chain in their place).
        const dayObj = conf[day];
        if (!dayObj) return;
        setCellAt(dayObj, hour, minute, undefined);
        let cur = _stepCell(day, hour, minute);
        // Cap at 48 cells = one day. Old cap of 8 came from the
        // legacy "spans ≤ 240 min" assumption; KREVON_SPAN_CELLS.md
        // allows authored spans up to end-of-day.
        for (let i = 0; i < 48; i++) {
            const obj = conf[cur.day];
            if (!obj) break;
            const slot = cellAt(obj, cur.hour, cur.minute);
            if (!slot) break;
            const ev = slot.event;
            if (ev !== 'continued' && !slot.continued) break;
            setCellAt(obj, cur.hour, cur.minute, undefined);
            cur = _stepCell(cur.day, cur.hour, cur.minute);
        }
    }

    function checkChainPlacement(conf, day, hour, minute, nCells) {
        // Walk N cells starting at (day,hour,minute). Each cell must
        // be either empty, offair, signoff, OR part of the same chain
        // we're about to overwrite (so dropping on a head replaces
        // its own chain cleanly). Returns {ok, conflict?} where
        // conflict is the first foreign-content cell.
        // The OWNER chain that this drop position is currently
        // inside (if any) is allowed-to-overwrite — caller calls
        // clearChainAt before writing.
        const owner = findChainOwnerCell(conf, day, hour, minute);
        const ownerKey = owner
            ? `${owner.day}|${owner.hour}|${owner.minute}`
            : null;
        let cur = { day, hour, minute };
        for (let i = 0; i < nCells; i++) {
            const obj = conf[cur.day];
            const slot = obj ? cellAt(obj, cur.hour, cur.minute) : undefined;
            if (!slot) {
                cur = _stepCell(cur.day, cur.hour, cur.minute);
                continue;
            }
            const ev = slot.event;
            if (ev === 'signoff' || ev === 'offair') {
                cur = _stepCell(cur.day, cur.hour, cur.minute);
                continue;
            }
            if (ev === 'continued' || slot.continued) {
                // Find this position's chain owner. If it's the same
                // as our drop owner, fine — we'll clear together.
                const here = findChainOwnerCell(conf, cur.day, cur.hour, cur.minute);
                if (here && ownerKey
                    && `${here.day}|${here.hour}|${here.minute}` === ownerKey) {
                    cur = _stepCell(cur.day, cur.hour, cur.minute);
                    continue;
                }
                return {
                    ok: false,
                    conflict: { day: cur.day, hour: cur.hour, minute: cur.minute },
                    reason: `${cur.day} ${String(cur.hour).padStart(2,'0')}:${String(cur.minute).padStart(2,'0')} is part of another show's span`,
                };
            }
            // Head with content — overwriting only OK if it's the
            // owner of our drop position
            if (slot.tags !== undefined) {
                const here = findChainOwnerCell(conf, cur.day, cur.hour, cur.minute);
                if (here && ownerKey
                    && `${here.day}|${here.hour}|${here.minute}` === ownerKey) {
                    cur = _stepCell(cur.day, cur.hour, cur.minute);
                    continue;
                }
                return {
                    ok: false,
                    conflict: { day: cur.day, hour: cur.hour, minute: cur.minute },
                    reason: `${cur.day} ${String(cur.hour).padStart(2,'0')}:${String(cur.minute).padStart(2,'0')} already has content`,
                };
            }
            cur = _stepCell(cur.day, cur.hour, cur.minute);
        }
        return { ok: true, owner };
    }

    function writeChainAtCell(conf, day, hour, minute, headValue, nCells,
                              opts) {
        // Author a head + (nCells - 1) continuation cells starting
        // at (day,hour,minute). Caller has already validated via
        // checkChainPlacement and cleared any owner chain via
        // clearChainAt. Writes are atomic-per-cell via setCellAt.
        //
        // opts.authoredSpan === true → stamp `span_cells: nCells` on
        // the head value so the generator's _resolve_span_cells uses
        // it directly (KREVON_SPAN_CELLS.md). Use this when the span
        // came from operator authoring (drag handle) rather than
        // from tag metadata.
        if (!conf[day]) conf[day] = {};
        const head = Object.assign({}, headValue);
        if (opts && opts.authoredSpan && nCells >= 2) {
            head.span_cells = nCells;
        } else if (head.span_cells !== undefined && nCells <= 1) {
            // Defensive: drop a stale span_cells when collapsing to 1.
            delete head.span_cells;
        }
        setCellAt(conf[day], hour, minute, head);
        let cur = _stepCell(day, hour, minute);
        for (let i = 1; i < nCells; i++) {
            if (!conf[cur.day]) conf[cur.day] = {};
            setCellAt(conf[cur.day], cur.hour, cur.minute,
                      { event: 'continued' });
            cur = _stepCell(cur.day, cur.hour, cur.minute);
        }
    }

    function resizeChainAt(conf, day, hour, minute, newN) {
        // Drag-handle resize entry point. Reads the current head cell
        // at (day,hour,minute), clamps newN to safe bounds, validates
        // the new span doesn't collide with downstream content, and
        // rewrites the chain with `span_cells: newN` on the head
        // (when newN > 1) so the generator honors the authored span.
        //
        // Returns { ok: true } on success, or { ok: false, reason }
        // when the placement check fails. Caller is responsible for
        // showing a toast / re-rendering / pushUndo.
        if (!conf[day]) return { ok: false, reason: 'no day' };
        const head = cellAt(conf[day], hour, minute);
        if (!head || head.tags === undefined) {
            return { ok: false, reason: 'not a tag head cell' };
        }
        if (head.event === 'continued' || head.continued) {
            return { ok: false, reason: 'cell is a continuation, not a head' };
        }
        let target = Math.max(1, Math.floor(newN));
        // Clear the current chain first so checkChainPlacement doesn't
        // false-positive against our own continuation cells.
        clearChainAt(conf, day, hour, minute);
        // Validate the new span against everything else.
        const placement = checkChainPlacement(conf, day, hour, minute, target);
        if (!placement.ok) {
            // Restore: write back the head as a single-cell at minimum
            // (we already cleared the old chain). The caller's pushUndo
            // captured the pre-resize state, so a re-render reflects
            // the cleared state until undo. To avoid that surprise, write
            // a single-cell head back so visually nothing changed.
            const restored = Object.assign({}, head);
            delete restored.span_cells;
            setCellAt(conf[day], hour, minute, restored);
            return { ok: false, reason: placement.reason };
        }
        // Write the new chain. authoredSpan stamps span_cells on the
        // head iff target > 1.
        const newHead = Object.assign({}, head);
        delete newHead.span_cells;  // writeChainAtCell will re-stamp
        writeChainAtCell(conf, day, hour, minute, newHead, target,
                         { authoredSpan: true });
        return { ok: true, newN: target };
    }

    // ----------------------------------------------------------
    // Tag + sequence + genre data loaders
    // ----------------------------------------------------------

    // Phase 11D: process already-fetched library_shows + catalog +
    // sequences responses. Called from load() which fired the three
    // requests in parallel up front. Each response can be a
    // success object OR `{__err: ...}` if its fetch failed — we
    // degrade gracefully and surface the failures in the save note.
    function _applyTagsAndSequencesResponses(libShowsRes, catRes, seqRes) {
        const failures = [];
        const libraryShowTags = new Set();
        if (libShowsRes && !libShowsRes.__err) {
            for (const s of (libShowsRes.shows || [])) {
                if (s.tag) libraryShowTags.add(s.tag);
            }
        } else {
            failures.push('library shows');
        }
        if (catRes && !catRes.__err) {
            const entries = (catRes && catRes.catalog_entries) || [];
            const allowAll = libraryShowTags.size === 0;
            availableTags = new Set();
            for (const e of entries) {
                if ((e.content_type || 'feature') !== 'feature') continue;
                const t = e.tag;
                if (!t) continue;
                if (allowAll || libraryShowTags.has(t)) {
                    availableTags.add(t);
                }
            }
        } else {
            availableTags = new Set();
            failures.push('catalog tags');
        }
        for (const t of libraryShowTags) availableTags.add(t);
        if (seqRes && !seqRes.__err) {
            const seqs = (seqRes && seqRes.sequences) || [];
            availableSequences = new Set(seqs.map(s => s.sequence_name).filter(Boolean));
        } else {
            availableSequences = new Set();
            failures.push('sequences');
        }
        if (failures.length) {
            const note = document.getElementById('schedule-save-note');
            if (note) {
                note.textContent = `Couldn't load: ${failures.join(', ')}. Sidebar may be incomplete — refresh to retry.`;
                note.style.color = '#ff9357';
            }
        }
    }

    // Phase 11D: process already-fetched system/genres response.
    // Builds genreColorByTag (grid tints), chipColorByTag (chip
    // tints), and genreOfTag (filter mapping). Same logic as the
    // old loadGenres() but takes the response inline.
    function _applyGenresResponse(genresRes) {
        genresData = (genresRes && !genresRes.__err) ? (genresRes || {}) : {};
        const gridMap = {};
        const chipMap = {};
        const genreFor = {};
        const claimed = {};
        const names = Object.keys(genresData).sort();
        for (const name of names) {
            const spec = genresData[name] || {};
            const hex = spec.color;
            if (!hex) continue;
            const gridBlended = blendHexWithBg(hex, GRID_CELL_BG, GRID_TINT_ALPHA);
            const chipBlended = blendHexWithBg(hex, CHIP_BG, CHIP_TINT_ALPHA);
            if (gridBlended) gridMap[name] = gridBlended;
            if (chipBlended) chipMap[name] = chipBlended;
            const shows = Array.isArray(spec.shows) ? spec.shows : [];
            for (const show of shows) {
                if (!show) continue;
                if (claimed[show]) continue;
                if (gridBlended) gridMap[show] = gridBlended;
                if (chipBlended) chipMap[show] = chipBlended;
                genreFor[show] = name;
                claimed[show] = name;
            }
        }
        genreColorByTag = gridMap;
        chipColorByTag  = chipMap;
        genreOfTag = genreFor;
    }

    function _isAuthorContent(slot) {
        // §17 / 11C.1: skip cells that aren't a head with content.
        // continued/signoff/offair cells don't carry their own tag.
        // The legacy `slot.continued` boolean flag is the same intent
        // for pre-§17 inline markers.
        if (!slot || slot.continued) return false;
        const ev = slot.event;
        if (ev === 'continued' || ev === 'signoff' || ev === 'offair') {
            return false;
        }
        return slot.tags !== undefined;
    }

    function collectConfigTags(conf) {
        const out = new Set();
        if (!conf) return out;
        for (const day of DAYS) {
            const dayObj = conf[day];
            if (!dayObj) continue;
            for (const hourKey of Object.keys(dayObj)) {
                const slot = dayObj[hourKey];
                if (!_isAuthorContent(slot)) continue;
                const tags = Array.isArray(slot.tags) ? slot.tags : [slot.tags];
                for (const t of tags) if (t) out.add(String(t));
            }
        }
        return out;
    }

    function collectConfigSequences(conf) {
        const out = new Set();
        if (!conf) return out;
        for (const day of DAYS) {
            const dayObj = conf[day];
            if (!dayObj) continue;
            for (const hourKey of Object.keys(dayObj)) {
                const slot = dayObj[hourKey];
                if (!slot || slot.continued) continue;
                const ev = slot.event;
                if (ev === 'continued' || ev === 'signoff' || ev === 'offair') {
                    continue;
                }
                if (slot.sequence) out.add(String(slot.sequence));
            }
        }
        return out;
    }

    /**
     * Walk the working config and group slots by (sequence_name, primary_tag).
     * Returns: Map<key, { seq, tag, cells: [{day,hour}] }> where key = `${seq}||${tag}`.
     * Only counts tag-mode slots that have a sequence set; the primary tag
     * is what the (station, sequence_name, tag_path) DB row keys against.
     */
    function collectSequencesInGrid(conf) {
        const out = new Map();
        if (!conf) return out;
        // §17 / 11C.1: dedupe by hour because cell-keyed shape has
        // both "21:00" and "21:30" potentially carrying the same
        // sequence — the existing hour-grid UI only cares about
        // hour positions. Use the head cell at HH:00 as the
        // canonical entry. Continued/event cells skipped.
        for (const day of DAYS) {
            const dayObj = conf[day];
            if (!dayObj) continue;
            for (let hour = 0; hour < 24; hour++) {
                const slot = hourCell(dayObj, hour);
                if (!slot || slot.continued) continue;
                if (slot.event) continue;
                const seq = slot.sequence;
                if (!seq) continue;
                if (slot.tags === undefined) continue;
                const tags = Array.isArray(slot.tags) ? slot.tags : [slot.tags];
                const primary = tags[0];
                if (!primary) continue;
                const key = `${seq}||${primary}`;
                if (!out.has(key)) out.set(key, { seq, tag: primary, cells: [] });
                out.get(key).cells.push({ day, hour });
            }
        }
        return out;
    }

    function renderSequencesPanel() {
        const wrap = document.getElementById('sidebar-sequences');
        if (!wrap) return;
        const conf = (workingConfig && workingConfig.station_conf) || null;
        const groups = collectSequencesInGrid(conf);
        if (!groups.size) {
            wrap.innerHTML = `<div class="sidebar-section-label">SEQUENCES</div>`
                + `<div class="sidebar-empty" style="font-size:0.78em;">None on this grid yet</div>`;
            return;
        }
        // Sort by sequence name, then tag
        const entries = Array.from(groups.values()).sort((a, b) => {
            const s = a.seq.localeCompare(b.seq);
            if (s !== 0) return s;
            return a.tag.localeCompare(b.tag);
        });
        let html = `<div class="sidebar-section-label">SEQUENCES</div>`;
        for (const e of entries) {
            const color = chipColorByTag[e.tag] || '#2a2a2a';
            const key = `${e.seq}||${e.tag}`;
            // Phase 3.5 followup — sequence rows show the
            // associated tag's friendly name; data-seq-tag stays
            // the original wire form (UUID for migrated stations,
            // name for legacy) so drag-drop preserves the conf's
            // current format.
            const tagLabel = _displayLabelFor(e.tag);
            html += `<div class="seq-entry" data-seq-key="${escapeHtml(key)}" data-seq-name="${escapeHtml(e.seq)}" data-seq-tag="${escapeHtml(e.tag)}" draggable="true" title="Click to highlight ${e.cells.length} slot${e.cells.length > 1 ? 's' : ''} · drag to paint this sequence onto other cells">`
                + `<span class="seq-tag-dot" style="background:${color};"></span>`
                + `<span class="seq-entry-name"><strong>${escapeHtml(e.seq)}</strong> · ${escapeHtml(tagLabel)}</span>`
                + `<span class="seq-entry-count">${e.cells.length}</span>`
                + `</div>`;
        }
        wrap.innerHTML = html;
        wrap.querySelectorAll('.seq-entry').forEach(el => {
            el.addEventListener('click', (e) => {
                const seq = el.getAttribute('data-seq-name');
                const tag = el.getAttribute('data-seq-tag');
                if (!seq || !tag) return;
                // Shift-click still highlights the existing cells (the
                // pre-draggable behavior) so users can find "where does
                // this sequence already play?" without losing the new
                // click-to-arm affordance.
                if (e.shiftKey) {
                    const key = el.getAttribute('data-seq-key');
                    const grp = groups.get(key);
                    if (!grp) return;
                    anchorCell = grp.cells[0] || null;
                    setSelection(grp.cells.slice());
                    return;
                }
                // Toggle-arm: click same entry again to disarm.
                if (armedSeq && armedSeq.seq === seq && armedSeq.tag === tag) {
                    clearArmed();
                } else {
                    armedSeq = { seq, tag };
                    armedTag = null;
                    renderChips();
                    renderSequencesPanel();
                    renderArmedBanner();
                    updateGridArmedClass(true);
                }
            });
            el.addEventListener('dragstart', onSeqDragStart);
            el.addEventListener('dragend', onSeqDragEnd);
            // Show the armed state visually when this entry is loaded.
            if (armedSeq && armedSeq.seq === el.getAttribute('data-seq-name')
                         && armedSeq.tag === el.getAttribute('data-seq-tag')) {
                el.classList.add('armed');
            }
        });
    }

    // Sequence drag-drop. Keeps the tag-drag and sequence-drag surfaces
    // separate via a prefixed dataTransfer payload so the existing
    // cell/header drop handlers can tell them apart without duplicating
    // all their logic.
    let dragSeq = null;  // { seq, tag } when a sequence is being dragged
    function onSeqDragStart(e) {
        const seq = e.currentTarget.getAttribute('data-seq-name');
        const tag = e.currentTarget.getAttribute('data-seq-tag');
        if (!seq || !tag) return;
        dragSeq = { seq, tag };
        try {
            e.dataTransfer.setData('text/plain', `seq:${seq}|${tag}`);
            e.dataTransfer.effectAllowed = 'copy';
        } catch (_) {}
        e.currentTarget.classList.add('dragging');
        document.body.classList.add('chip-dragging');
    }
    function onSeqDragEnd(e) {
        e.currentTarget.classList.remove('dragging');
        document.body.classList.remove('chip-dragging');
        document.querySelectorAll('#week-grid td.grid-cell.drag-over, #week-grid th.drag-over').forEach(td => td.classList.remove('drag-over'));
        dragSeq = null;
    }

    // Parse a dataTransfer text/plain payload. Returns either
    // {kind: 'tag', tag} or {kind: 'seq', seq, tag}.
    function parseDragPayload(raw) {
        if (!raw) return null;
        if (raw.startsWith('seq:')) {
            const rest = raw.slice(4);
            const pipe = rest.indexOf('|');
            if (pipe < 0) return null;
            return { kind: 'seq', seq: rest.slice(0, pipe), tag: rest.slice(pipe + 1) };
        }
        return { kind: 'tag', tag: raw };
    }

    /**
     * Find slots elsewhere on the grid that already use the same
     * (sequence_name, primary_tag) pair. Used by the modal Apply-time
     * warning so the user catches accidental shared-advance bugs.
     * Returns array of {day,hour} EXCLUDING the cells currently being edited.
     */
    function findSequenceConflicts(seq, primaryTag) {
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf || !seq || !primaryTag) return [];
        const editingKeys = new Set(pendingEditCells.map(c => `${c.day}|${c.hour}`));
        const hits = [];
        for (const day of DAYS) {
            const dayObj = conf[day];
            if (!dayObj) continue;
            for (const hourKey of Object.keys(dayObj)) {
                const slot = dayObj[hourKey];
                if (!slot || slot.continued || slot.event) continue;
                if (slot.sequence !== seq) continue;
                if (slot.tags === undefined) continue;
                const tags = Array.isArray(slot.tags) ? slot.tags : [slot.tags];
                if (tags[0] !== primaryTag) continue;
                const h = parseInt(hourKey, 10);
                if (editingKeys.has(`${day}|${h}`)) continue;
                hits.push({ day, hour: h });
            }
        }
        return hits;
    }

    // Validity sets — what the user is allowed to type into the modal.
    // Tags must be a known library show OR a defined genre name.
    // Sequences must exist in the station's sequences config.
    function knownTagSet() {
        const s = new Set(availableTags);
        for (const g of Object.keys(genresData)) s.add(g);
        return s;
    }
    function knownSeqSet() {
        return new Set(availableSequences);
    }

    /**
     * Build the option HTML for the primary/secondary tag selects.
     * Two optgroups: Genres (from /system/genres) then Shows (from
     * /library/shows + this station's catalog), both alphabetical.
     *
     * Includes a "(none)" leading option only for secondary.
     *
     * If currentValue is set and isn't in the known options, prepend
     * an "(unknown) X" option so prefilled stale data stays visible
     * to the user (and remains rejected by validation if Applied).
     */
    function buildTagSelectHtml(currentValue, includeNone) {
        const genreNames = Object.keys(genresData).sort((a, b) =>
            a.localeCompare(b, undefined, { sensitivity: 'base' }));
        const showTags = Array.from(availableTags)
            .filter(t => !genresData[t])
            .sort((a, b) => a.localeCompare(b, undefined, { sensitivity: 'base' }));
        const allKnown = new Set([...genreNames, ...showTags]);
        let html = '';
        if (includeNone) {
            html += `<option value="">(none — single 60-min show)</option>`;
        } else {
            html += `<option value="">— pick a tag —</option>`;
        }
        if (currentValue && !allKnown.has(currentValue)) {
            // UUID-stored values (post Phase 3.5) won't match
            // availableTags / genresData which are NAME-keyed. Try
            // resolving via tagNameByUuid before falling back to the
            // "(unknown) <raw>" display.
            if (_isUuid(currentValue) && tagNameByUuid[currentValue]) {
                const friendlyName = tagNameByUuid[currentValue];
                html += `<option value="${escapeHtml(currentValue)}" selected>${escapeHtml(friendlyName)}</option>`;
            } else {
                html += `<option value="${escapeHtml(currentValue)}" selected>(unknown) ${escapeHtml(currentValue)}</option>`;
            }
        }
        if (genreNames.length) {
            html += `<optgroup label="Genres">`;
            for (const g of genreNames) {
                html += `<option value="${escapeHtml(g)}">${escapeHtml(g)}</option>`;
            }
            html += `</optgroup>`;
        }
        if (showTags.length) {
            html += `<optgroup label="Shows">`;
            for (const s of showTags) {
                html += `<option value="${escapeHtml(s)}">${escapeHtml(s)}</option>`;
            }
            html += `</optgroup>`;
        }
        return html;
    }

    // §17: each cell holds exactly ONE primary tag + optional sequence.
    // Multi-tag-per-cell authoring (V1's "Tag 1 / Tag 2 / Tag 3 / Tag 4"
    // for 60→30→20→15-min sub-slots) is gone — sub-cell content is now
    // expressed via 30-min cell-keyed authoring + continuation chains.
    // The `populateTagSelects` API is preserved (still takes varargs)
    // but only the FIRST value is used.
    function populateTagSelects(...values) {
        const wrap = document.getElementById('cell-tag-fields');
        if (!wrap) return;
        const initial = values[0] || '';
        wrap.innerHTML = `
            <div class="field" data-tag-index="0" style="margin-bottom:0.55em;">
                <select id="cell-tag-input-0" data-tag-select="0"></select>
            </div>`;
        const sel = document.getElementById('cell-tag-input-0');
        if (sel) {
            sel.innerHTML = buildTagSelectHtml(initial, false);
            if (initial) sel.value = initial;
        }
        const helpEl = document.getElementById('cell-tags-help');
        if (helpEl) helpEl.textContent = '(plays this 30-minute cell)';
    }

    // Collect every tag value currently in the modal, in order. Empty
    // entries are omitted — only the occupied slots are packed into
    // the saved tags array.
    function collectTagValues() {
        const selects = document.querySelectorAll('#cell-tag-fields [data-tag-select]');
        const out = [];
        selects.forEach(sel => {
            const v = (sel.value || '').trim();
            if (v) out.push(v);
        });
        return out;
    }

    function populateDatalists() {
        const conf = (workingConfig && workingConfig.station_conf) || null;
        const mergedSeqs = new Set([...availableSequences, ...collectConfigSequences(conf)]);
        // Sequence input still uses a datalist (free-text + suggestions
        // since sequences are authored here, not pre-required).
        const seqList = document.getElementById('cell-sequence-options');
        if (seqList) {
            seqList.innerHTML = Array.from(mergedSeqs).sort()
                .map(s => `<option value="${escapeHtml(s)}"></option>`).join('');
        }
    }

    // ----------------------------------------------------------
    // Sidebar render + behavior
    // ----------------------------------------------------------

    function renderSidebar() {
        // Genre filter dropdown
        const genreSel = document.getElementById('sidebar-genre-filter');
        if (genreSel) {
            const names = Object.keys(genresData).sort();
            const cur = genreSel.value || '';
            genreSel.innerHTML = `<option value="">All Genres</option>`
                + names.map(n => `<option value="${escapeHtml(n)}">${escapeHtml(n)}</option>`).join('');
            genreSel.value = cur;
            genreSel.onchange = renderChips;
        }
        const txt = document.getElementById('sidebar-text-filter');
        if (txt) {
            txt.oninput = renderChips;
        }
        // Scope pills (2026-05-10) — wire click handlers + maintain
        // the .active class. Idempotent in case renderSidebar runs
        // multiple times across station loads.
        const pillBar = document.getElementById('sidebar-scope-pills');
        if (pillBar) {
            pillBar.querySelectorAll('.sidebar-scope-pill').forEach(p => {
                p.classList.toggle('active', p.dataset.scope === sidebarScope);
                p.onclick = () => {
                    sidebarScope = p.dataset.scope || 'all';
                    pillBar.querySelectorAll('.sidebar-scope-pill').forEach(x => {
                        x.classList.toggle('active', x.dataset.scope === sidebarScope);
                    });
                    // Hide the genre filter dropdown when scope is
                    // not All / Shows — it doesn't apply to the
                    // GENRES list directly or to TAGS.
                    const gsel = document.getElementById('sidebar-genre-filter');
                    if (gsel) {
                        gsel.style.display =
                            (sidebarScope === 'all' || sidebarScope === 'shows')
                                ? '' : 'none';
                    }
                    renderChips();
                };
            });
        }
        renderChips();
        renderArmedBanner();
        renderSequencesPanel();
    }

    function renderChips() {
        const wrap = document.getElementById('sidebar-chips');
        if (!wrap) return;
        const genreFilter = (document.getElementById('sidebar-genre-filter') || {}).value || '';
        const filterTxt = ((document.getElementById('sidebar-text-filter') || {}).value || '').trim().toLowerCase();
        const conf = (workingConfig && workingConfig.station_conf) || null;
        const allTags = new Set([...availableTags, ...collectConfigTags(conf)]);

        // Scope-pill filter — 'all' shows every section; otherwise
        // only the matching section renders (sequences panel below
        // is unaffected and always renders separately).
        const showGenres = (sidebarScope === 'all' || sidebarScope === 'genres');
        const showTags   = (sidebarScope === 'all' || sidebarScope === 'tags');
        const showShows  = (sidebarScope === 'all' || sidebarScope === 'shows');

        const genreNames = Object.keys(genresData).sort();
        let html = '';

        // GENRES section
        if (showGenres) {
            const visibleGenres = genreNames.filter(n => !filterTxt || n.toLowerCase().includes(filterTxt));
            if (visibleGenres.length && !genreFilter) {
                html += `<div class="sidebar-section-label">GENRES</div>`;
                for (const g of visibleGenres) {
                    html += renderChipHtml(g, true);
                }
            } else if (visibleGenres.length && genreFilter) {
                const filtered = visibleGenres.filter(n => n === genreFilter);
                if (filtered.length) {
                    html += `<div class="sidebar-section-label">GENRES</div>`;
                    for (const g of filtered) html += renderChipHtml(g, true);
                }
            }
        }

        // TAGS section — operator-curated custom global_tags
        // (is_genre=false, is_system=false). Source: /tags fetch
        // in initializeStationView. data-tag is the tag's UUID;
        // drag-drop writes that into day_block cells unchanged.
        if (showTags) {
            const visibleTags = customTagsList.filter(t => {
                if (!filterTxt) return true;
                return (t.name || '').toLowerCase().includes(filterTxt);
            });
            if (visibleTags.length) {
                html += `<div class="sidebar-section-label">TAGS</div>`;
                for (const t of visibleTags) {
                    html += renderCustomTagChipHtml(t);
                }
            } else if (filterTxt && sidebarScope === 'tags') {
                html += `<div class="sidebar-empty">No matching tags</div>`;
            } else if (sidebarScope === 'tags' && !customTagsList.length) {
                html += `<div class="sidebar-empty">No custom tags yet. Create one on the <a href="/static/tags.html">Tags page</a>.</div>`;
            }
        }

        // SHOWS section — alphabetical, filtered by genre + text.
        // Exclude any name that's also defined as a genre — those already
        // render in the GENRES section and would otherwise appear twice.
        // Also exclude custom-tag UUIDs (rendered in the TAGS section).
        //
        // Phase 3.5 followup dedup: post-migration, the same show can
        // appear as both its NAME (from availableTags via library) and
        // its UUID (from collectConfigTags via day_block). Display-wise
        // both resolve to the friendly name — so we'd render two
        // identical "Cheers" chips. Build a reverse lookup
        // (name → uuid) and prefer the UUID form when both exist
        // (UUID is the post-Phase-3.5 wire format; the chip's
        // data-tag drives drag-drop into day_block cells).
        if (showShows) {
            const _nameToUuid = {};
            for (const [uuid, name] of Object.entries(tagNameByUuid)) {
                if (name && uuid) _nameToUuid[name] = uuid;
            }
            const _filterDup = new Set();  // names we've already accounted for
            const _tagsRaw = Array.from(allTags);
            // First pass: register every UUID's name as "claimed."
            for (const t of _tagsRaw) {
                if (_isUuid(t) && tagNameByUuid[t]) {
                    _filterDup.add(tagNameByUuid[t]);
                }
            }
            // Custom-tag UUIDs are already rendered in the TAGS
            // section; skip them here so they don't double up.
            const _customTagIds = new Set(customTagsList.map(t => t.id));
            const tagList = _tagsRaw.filter(t => {
                if (genresData[t]) return false;
                if (_customTagIds.has(t)) return false;
                if (!_isUuid(t) && _filterDup.has(t)) return false;
                const label = _displayLabelFor(t);
                if (filterTxt && !label.toLowerCase().includes(filterTxt)) return false;
                if (genreFilter) return genreOfTag[t] === genreFilter
                                     || genreOfTag[label] === genreFilter;
                return true;
            }).sort((a, b) => {
                return _displayLabelFor(a).localeCompare(
                    _displayLabelFor(b),
                    undefined, { sensitivity: 'base' },
                );
            });

            if (tagList.length) {
                html += `<div class="sidebar-section-label">SHOWS</div>`;
                for (const t of tagList) {
                    html += renderChipHtml(t, false);
                }
            } else if (filterTxt || genreFilter) {
                html += `<div class="sidebar-empty">No matching shows</div>`;
            }
        }

        wrap.innerHTML = html;

        wrap.querySelectorAll('.tag-chip').forEach(el => {
            el.addEventListener('click', onChipClick);
            el.addEventListener('dragstart', onChipDragStart);
            el.addEventListener('dragend', onChipDragEnd);
        });
    }

    // Phase 3.5 followup — UUID detector. Day_block cells store
    // global_tags UUIDs (post --commit-phase35). The sidebar's
    // chip list mixes show-name strings (from library/catalog)
    // with day_block values (which can be either UUIDs or, for
    // legacy stations not yet migrated, names). Anything matching
    // the 8-4-4-4-12 hex pattern is treated as a UUID and resolved
    // to its friendly name via tagNameByUuid before display.
    const _UUID_RE = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/i;
    function _isUuid(s) {
        return typeof s === 'string' && _UUID_RE.test(s);
    }
    function _displayLabelFor(tag) {
        if (_isUuid(tag) && tagNameByUuid[tag]) {
            return tagNameByUuid[tag];
        }
        return tag;
    }

    // Custom-tag chip — Phase 6a / 2026-05-10. Renders one row in
    // the new TAGS sidebar section. data-tag = the tag's UUID;
    // drag-drop writes that into day_block cells unchanged. Visual
    // pattern matches the show/genre chip but uses 🏷 to signal
    // "custom pool" and the tag's color from /tags as the dot.
    function renderCustomTagChipHtml(tag) {
        if (!tag || !tag.id) return '';
        const color = tag.color || 'var(--p-text-muted)';
        const armed = armedTag === tag.id ? ' armed' : '';
        const label = tag.name || tag.id;
        return `<div class="tag-chip${armed}" draggable="true" data-tag="${escapeHtml(tag.id)}" title="Custom tag — drag onto a cell to author it">`
            + `<span class="chip-dot" style="background:${escapeHtml(color)};"></span>`
            + `<span class="chip-icon">🏷</span>`
            + `<span class="chip-label">${escapeHtml(label)}</span>`
            + `</div>`;
    }

    function renderChipHtml(tag, isGenre) {
        // portal v2 chip: colored dot + label (mockup style) instead
        // of a solid-filled pill. Background lives on .chip-dot; the
        // row itself stays neutral so long labels read cleanly.
        //
        // data-tag MUST be the original `tag` value (UUID for
        // Phase-3.5-migrated day_blocks, name for unmigrated). The
        // drop-onto-cell handler reads data-tag and writes it into
        // the day_block cell verbatim — keeping the wire format
        // intact preserves whatever migration state the conf is in.
        // Only the visible label gets the UUID→name resolution.
        const label = _displayLabelFor(tag);
        const color = chipColorByTag[tag] || chipColorByTag[label] || 'var(--p-text-muted)';
        const armed = armedTag === tag ? ' armed' : '';
        const icon = isGenre ? '<span class="chip-icon">🎨</span>' : '';
        return `<div class="tag-chip${armed}" draggable="true" data-tag="${escapeHtml(tag)}" title="${escapeHtml(label)}">`
            + `<span class="chip-dot" style="background:${color};"></span>`
            + `${icon}<span class="chip-label">${escapeHtml(label)}</span>`
            + `</div>`;
    }

    function renderArmedBanner() {
        const wrap = document.getElementById('sidebar-cursor');
        if (!wrap) return;
        if (!armedTag && !armedSeq) {
            wrap.style.display = 'none';
            wrap.innerHTML = '';
            return;
        }
        wrap.style.display = 'flex';
        if (armedSeq) {
            const color = chipColorByTag[armedSeq.tag] || 'var(--p-accent)';
            // Phase 3.5 followup — armedSeq.tag is the day_block
            // wire form (UUID for migrated stations); display via
            // friendly name resolution.
            const seqTagLbl = _displayLabelFor(armedSeq.tag);
            wrap.innerHTML = `
                <span class="cursor-label">Cursor:</span>
                <span class="tag-chip armed" title="Sequence">
                    <span class="chip-dot" style="background:${color};"></span>
                    <span class="chip-label"><strong>${escapeHtml(armedSeq.seq)}</strong> · ${escapeHtml(seqTagLbl)}</span>
                </span>
                <button type="button" class="cursor-clear" title="Unload (Esc)">×</button>
                <span class="cursor-hint">Click cells to paint this sequence · Esc to unload</span>
            `;
        } else {
            const color = chipColorByTag[armedTag] || 'var(--p-accent)';
            const armedLbl = _displayLabelFor(armedTag);
            wrap.innerHTML = `
                <span class="cursor-label">Cursor:</span>
                <span class="tag-chip armed">
                    <span class="chip-dot" style="background:${color};"></span>
                    <span class="chip-label">${escapeHtml(armedLbl)}</span>
                </span>
                <button type="button" class="cursor-clear" title="Unload (Esc)">×</button>
                <span class="cursor-hint">Click cells to paint · Esc to unload</span>
            `;
        }
        wrap.querySelector('.cursor-clear').addEventListener('click', clearArmed);
    }

    function onChipClick(e) {
        const tag = e.currentTarget.getAttribute('data-tag');
        if (!tag) return;
        if (armedTag === tag) {
            clearArmed();
        } else {
            armedTag = tag;
            armedSeq = null;  // arming a tag clears any armed sequence
            renderChips();
            renderSequencesPanel();
            renderArmedBanner();
            updateGridArmedClass(true);
        }
    }

    function onChipDragStart(e) {
        const tag = e.currentTarget.getAttribute('data-tag');
        if (!tag) return;
        dragTag = tag;
        try {
            e.dataTransfer.setData('text/plain', tag);
            e.dataTransfer.effectAllowed = 'copy';
        } catch (_) {}
        e.currentTarget.classList.add('dragging');
        document.body.classList.add('chip-dragging');
    }

    function onChipDragEnd(e) {
        e.currentTarget.classList.remove('dragging');
        document.body.classList.remove('chip-dragging');
        document.querySelectorAll('#week-grid td.grid-cell.drag-over').forEach(td => td.classList.remove('drag-over'));
        dragTag = null;
    }

    function clearArmed() {
        armedTag = null;
        armedSeq = null;
        renderChips();
        renderSequencesPanel();
        renderArmedBanner();
        updateGridArmedClass(false);
    }

    function updateGridArmedClass(on) {
        const grid = document.getElementById('week-grid');
        if (!grid) return;
        if (on) grid.classList.add('cursor-armed');
        else grid.classList.remove('cursor-armed');
    }

    // ----------------------------------------------------------
    // Grid rendering
    // ----------------------------------------------------------

    function renderWeekGrid() {
        // Always refresh the sequences sidebar when the grid changes —
        // adds/removes/edits in the modal change which sequences exist.
        renderSequencesPanel();
        const conf = (workingConfig && workingConfig.station_conf) || {};
        // <colgroup> drives the fixed-layout column widths in
        // schedule.html — first col is the hour labels, then 7 equal
        // day columns. Without this every column would auto-size from
        // row content, so a "Golden_Girls late_night" cell could make
        // one day wider than its neighbors. Matches the mockup feel.
        let html = '<table class="week-grid">'
            + '<colgroup>'
            + '<col class="hour-col">'
            + DAYS.map(() => '<col class="day-col">').join('')
            + '</colgroup>'
            + '<thead><tr><th class="corner-cell"></th>';
        for (const day of DAYS) {
            html += `<th class="day-header" data-day="${day}" title="Click to select all of ${DAY_SHORT[day]} · drag a chip to fill the day">${DAY_SHORT[day]}</th>`;
        }
        html += '</tr></thead><tbody>';
        // Phase 11C.2 / §17: 48 rows per day, one per atomic 30-min
        // cell. Each row is `data-hour` + `data-minute`. The :00 row
        // gets a bold hour label; the :30 row gets a thinner ":30"
        // label so the time column stays scannable.
        for (let h = 0; h < 24; h++) {
            for (const m of [0, 30]) {
                const isHalf = m === 30;
                const headerCls = isHalf ? 'hour-header half-hour' : 'hour-header';
                const tip = isHalf
                    ? `Click to select this 30-min row across all 7 days`
                    : `Click to select this hour across all 7 days · drag a chip to fill the hour`;
                html += `<tr class="cell-row${isHalf ? ' half-row' : ''}"><th class="${headerCls}" data-hour="${h}" data-minute="${m}" title="${tip}">${fmtTime12(h, m)}</th>`;
                for (const day of DAYS) {
                    const dayObj = conf[day] || {};
                    const slot = cellAt(dayObj, h, m);
                    html += renderCellHtml(day, h, m, slot, dayObj, conf);
                }
                html += '</tr>';
            }
        }
        html += '</tbody></table>';
        const wrap = document.getElementById('week-grid');
        if (!wrap) return;
        wrap.innerHTML = html;
        if (armedTag) wrap.classList.add('cursor-armed'); else wrap.classList.remove('cursor-armed');
        document.querySelectorAll('#week-grid td.grid-cell').forEach(td => {
            td.addEventListener('click', onCellClick);
            td.addEventListener('dblclick', onCellDblClick);
            td.addEventListener('mouseenter', onCellMouseEnter);
            td.addEventListener('mouseleave', onCellMouseLeave);
            td.addEventListener('dragover', onCellDragOver);
            td.addEventListener('dragleave', onCellDragLeave);
            td.addEventListener('drop', onCellDrop);
            td.addEventListener('contextmenu', onCellContextMenu);
        });
        // Phase B: drag handles on tag head cells (KREVON_SPAN_CELLS.md).
        // Stop click + drag-and-drop bubbling so the handle's mousedown
        // doesn't also fire the cell click / native drag pathways.
        document.querySelectorAll('#week-grid .cell-resize-handle').forEach(h => {
            h.addEventListener('mousedown', onResizeHandleMouseDown);
            h.addEventListener('click', (e) => { e.stopPropagation(); });
        });
        // Day-column headers: click → select column, drop chip → fill column
        document.querySelectorAll('#week-grid th.day-header').forEach(th => {
            th.addEventListener('click', onDayHeaderClick);
            th.addEventListener('dragover', onHeaderDragOver);
            th.addEventListener('dragleave', onHeaderDragLeave);
            th.addEventListener('drop', onDayHeaderDrop);
            th.addEventListener('contextmenu', onDayHeaderContextMenu);
        });
        // Hour-row headers: click → select row, drop chip → fill row
        document.querySelectorAll('#week-grid th.hour-header').forEach(th => {
            th.addEventListener('click', onHourHeaderClick);
            th.addEventListener('dragover', onHeaderDragOver);
            th.addEventListener('dragleave', onHeaderDragLeave);
            th.addEventListener('drop', onHourHeaderDrop);
        });
    }

    function onDayHeaderClick(e) {
        const day = e.currentTarget.getAttribute('data-day');
        if (!day) return;
        // §17 / 11C.7: select all 48 cells of the day, not 24 hours.
        const cells = [];
        for (let h = 0; h < 24; h++) {
            cells.push({ day, hour: h, minute: 0 });
            cells.push({ day, hour: h, minute: 30 });
        }
        anchorCell = cells[0];
        setSelection(cells);
    }
    function onHourHeaderClick(e) {
        const hour = parseInt(e.currentTarget.getAttribute('data-hour'), 10);
        const minuteAttr = e.currentTarget.getAttribute('data-minute');
        const minute = (minuteAttr === null || minuteAttr === undefined)
            ? 0 : parseInt(minuteAttr, 10);
        if (isNaN(hour)) return;
        // §17 / 11C.7: row header click selects ONE row across 7 days
        // — that's the 30-min cell at this hour:minute, not the whole
        // hour. Operator can shift-click to extend.
        const cells = [];
        for (const day of DAYS) cells.push({ day, hour, minute });
        anchorCell = cells[0];
        setSelection(cells);
    }
    function onHeaderDragOver(e) {
        if (!dragTag && !dragSeq) return;
        e.preventDefault();
        try { e.dataTransfer.dropEffect = 'copy'; } catch (_) {}
        e.currentTarget.classList.add('drag-over');
    }
    function onHeaderDragLeave(e) {
        e.currentTarget.classList.remove('drag-over');
    }
    function dispatchAcross(cells, e) {
        // §17 / 11C.7: route bulk drops through the chain-aware
        // dropTagAtCell so each target cell gets the multi-cell
        // write semantics. Per-cell refusals are silently skipped
        // for bulk drops (we don't want a 24-cell drop to fail
        // because cell 7 conflicted) — just author what we can.
        const tagFromDrag = dragTag;
        const seqFromDrag = dragSeq;
        const raw = (e.dataTransfer && e.dataTransfer.getData('text/plain')) || '';
        const parsed = parseDragPayload(raw);
        let tag = null, seqName = null;
        if (seqFromDrag) { tag = seqFromDrag.tag; seqName = seqFromDrag.seq; }
        else if (parsed && parsed.kind === 'seq') { tag = parsed.tag; seqName = parsed.seq; }
        else if (tagFromDrag) tag = tagFromDrag;
        else if (parsed && parsed.kind === 'tag') tag = parsed.tag;
        if (!tag) return;
        bulkDropTagAcross(cells, tag, seqName);
    }

    function bulkDropTagAcross(cells, tag, seqName) {
        // §17 / 11C.7: drop tag across many cells. Skip cells that
        // can't accept (continuation cells; or chains that would
        // conflict with adjacent occupied cells). One pushUndo
        // upfront so the bulk drop is undoable as a single unit.
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf || !tag) return;
        const nCells = chainCellsForTag(tag, tagDurationsByTag);
        let written = 0;
        let skipped = 0;
        pushUndo();
        for (const c of cells) {
            const m = c.minute || 0;
            if (!conf[c.day]) conf[c.day] = {};
            const here = cellAt(conf[c.day], c.hour, m);
            // Skip continuation cells (the head's chain owns them).
            if (here && (here.event === 'continued' || here.continued)) {
                skipped++;
                continue;
            }
            const placement = checkChainPlacement(conf, c.day, c.hour, m, nCells);
            if (!placement.ok) { skipped++; continue; }
            if (placement.owner) {
                clearChainAt(conf, placement.owner.day,
                             placement.owner.hour, placement.owner.minute);
            } else if (here) {
                setCellAt(conf[c.day], c.hour, m, undefined);
            }
            const head = { tags: tag };
            if (seqName) head.sequence = seqName;
            writeChainAtCell(conf, c.day, c.hour, m, head, nCells);
            written++;
        }
        if (!written) {
            popUndoIfUnchanged();
            showSlotToast(`Couldn't place ${tag} on any of the ${cells.length} target cells (all conflict with existing chains).`);
            return;
        }
        renderWeekGrid();
        renderSequencesPanel();
        setDirty(true);
        if (skipped) {
            showSlotToast(`Placed ${tag} on ${written} of ${cells.length} cells (${skipped} skipped due to chain conflicts).`);
        }
    }

    function onDayHeaderDrop(e) {
        e.preventDefault();
        e.currentTarget.classList.remove('drag-over');
        const day = e.currentTarget.getAttribute('data-day');
        if (!day) return;
        // §17 / 11C.7: 48 cells per day, not 24.
        const cells = [];
        for (let h = 0; h < 24; h++) {
            cells.push({ day, hour: h, minute: 0 });
            cells.push({ day, hour: h, minute: 30 });
        }
        dispatchAcross(cells, e);
    }
    function onHourHeaderDrop(e) {
        e.preventDefault();
        e.currentTarget.classList.remove('drag-over');
        const hour = parseInt(e.currentTarget.getAttribute('data-hour'), 10);
        const minuteAttr = e.currentTarget.getAttribute('data-minute');
        const minute = (minuteAttr === null || minuteAttr === undefined)
            ? 0 : parseInt(minuteAttr, 10);
        if (isNaN(hour)) return;
        // §17 / 11C.7: drop on a 30-min row header fills exactly
        // that row across 7 days. Operator selects the matching
        // :30 or :00 row by the label they targeted.
        dispatchAcross(DAYS.map(day => ({ day, hour, minute })), e);
    }

    /**
     * Apply a tag to many cells in one motion (header drop).
     * Same per-cell semantics as paintTagToCell: empty → primary,
     * single → split, both filled → no-op for that cell.
     * One undo snapshot for the whole batch (so Cmd+Z reverts the
     * entire fill, not 24 individual cells).
     */
    // ----------------------------------------------------------
    // Right-click context menu — copy/paste slot + day
    // ----------------------------------------------------------

    function getOrCreateContextMenu() {
        let m = document.getElementById('schedule-context-menu');
        if (!m) {
            m = document.createElement('div');
            m.id = 'schedule-context-menu';
            document.body.appendChild(m);
            // Close on any document click (including selecting an item — we
            // hide before invoking the action so the click bubbles cleanly).
            document.addEventListener('click', () => { m.style.display = 'none'; });
            // Close on contextmenu OUTSIDE the menu, but skip events whose
            // default was prevented — those are the cell/header right-clicks
            // that just OPENED the menu (same event bubbling up).
            document.addEventListener('contextmenu', (e) => {
                if (e.defaultPrevented) return;
                if (!m.contains(e.target)) m.style.display = 'none';
            });
            window.addEventListener('blur', () => { m.style.display = 'none'; });
            window.addEventListener('scroll', () => { m.style.display = 'none'; }, true);
        }
        return m;
    }

    function showContextMenu(x, y, items) {
        const m = getOrCreateContextMenu();
        m.innerHTML = items.map(it => {
            if (it.divider) return '<div class="ctx-divider"></div>';
            const dis = it.disabled ? ' disabled' : '';
            return `<div class="ctx-item${dis}" data-key="${escapeHtml(it.key)}">${escapeHtml(it.label)}</div>`;
        }).join('');
        m.querySelectorAll('.ctx-item').forEach(el => {
            if (el.classList.contains('disabled')) return;
            el.addEventListener('click', (e) => {
                e.stopPropagation();
                m.style.display = 'none';
                const key = el.getAttribute('data-key');
                const it = items.find(x => x.key === key);
                if (it && typeof it.onClick === 'function') it.onClick();
            });
        });
        // Position then show — clamp to viewport
        m.style.display = 'block';
        const rect = m.getBoundingClientRect();
        const maxX = window.innerWidth - rect.width - 4;
        const maxY = window.innerHeight - rect.height - 4;
        m.style.left = `${Math.max(4, Math.min(x, maxX))}px`;
        m.style.top  = `${Math.max(4, Math.min(y, maxY))}px`;
    }

    function onCellContextMenu(e) {
        e.preventDefault();
        const td = e.currentTarget;
        const day = td.getAttribute('data-day');
        const hour = parseInt(td.getAttribute('data-hour'), 10);
        const conf = workingConfig && workingConfig.station_conf;
        const slot = (conf && conf[day] && hourCell(conf[day], hour)) || null;
        const hasSlot = !!slot;
        // Multi-cell paste target = the current selection if this cell is
        // part of it; otherwise just this one cell.
        const inSelection = selectedCells.some(c => c.day === day && c.hour === hour);
        const targets = inSelection && selectedCells.length > 1
            ? selectedCells.slice()
            : [{ day, hour }];
        const targetLabel = targets.length > 1 ? `${targets.length} slots` : 'slot';
        const items = [
            { key: 'edit', label: 'Edit…', onClick: () => openCellEditModal(targets) },
            { divider: true },
            { key: 'copy', label: 'Copy Slot', disabled: !hasSlot, onClick: () => {
                copiedSlot = structuredClone(slot);
            }},
            { key: 'paste', label: `Paste Slot to ${targetLabel}`, disabled: !copiedSlot, onClick: () => {
                if (!copiedSlot) return;
                pushUndo();
                for (const c of targets) {
                    if (!conf[c.day]) conf[c.day] = {};
                    setHourCell(conf[c.day], c.hour, structuredClone(copiedSlot));
                }
                renderWeekGrid();
                setDirty(true);
            }},
            { divider: true },
            { key: 'clear', label: `Clear ${targetLabel} (off-air)`, disabled: !targets.length, onClick: () => {
                pushUndo();
                for (const c of targets) {
                    if (!conf[c.day]) continue;
                    setHourCell(conf[c.day], c.hour, undefined);
                }
                renderWeekGrid();
                setDirty(true);
            }},
        ];
        showContextMenu(e.clientX, e.clientY, items);
    }

    function onDayHeaderContextMenu(e) {
        e.preventDefault();
        const day = e.currentTarget.getAttribute('data-day');
        if (!day) return;
        const conf = workingConfig && workingConfig.station_conf;
        const hasDay = !!(conf && conf[day] && Object.keys(conf[day]).length);
        const items = [
            { key: 'select', label: `Select ${DAY_LONG[day]}`, onClick: () => {
                const cells = [];
                for (let h = 0; h < 24; h++) cells.push({ day, hour: h });
                anchorCell = cells[0];
                setSelection(cells);
            }},
            { divider: true },
            { key: 'copy', label: `Copy ${DAY_LONG[day]}`, disabled: !hasDay, onClick: () => {
                copiedDay = structuredClone(conf[day] || {});
            }},
            { key: 'paste', label: `Paste to ${DAY_LONG[day]}`, disabled: !copiedDay, onClick: () => {
                if (!copiedDay) return;
                pushUndo();
                conf[day] = structuredClone(copiedDay);
                renderWeekGrid();
                setDirty(true);
            }},
            { key: 'paste-weekdays', label: 'Paste to Mon–Fri', disabled: !copiedDay, onClick: () => {
                if (!copiedDay) return;
                pushUndo();
                for (const d of ['monday','tuesday','wednesday','thursday','friday']) {
                    conf[d] = structuredClone(copiedDay);
                }
                renderWeekGrid();
                setDirty(true);
            }},
            { key: 'paste-weekend', label: 'Paste to Sat–Sun', disabled: !copiedDay, onClick: () => {
                if (!copiedDay) return;
                pushUndo();
                for (const d of ['saturday','sunday']) {
                    conf[d] = structuredClone(copiedDay);
                }
                renderWeekGrid();
                setDirty(true);
            }},
            { key: 'paste-all', label: 'Paste to all 7 days', disabled: !copiedDay, onClick: () => {
                if (!copiedDay) return;
                pushUndo();
                for (const d of DAYS) conf[d] = structuredClone(copiedDay);
                renderWeekGrid();
                setDirty(true);
            }},
            { divider: true },
            { key: 'clear', label: `Clear ${DAY_LONG[day]} (off-air)`, disabled: !hasDay, onClick: () => {
                pushUndo();
                conf[day] = {};
                renderWeekGrid();
                setDirty(true);
            }},
        ];
        showContextMenu(e.clientX, e.clientY, items);
    }

    // §17: paintTagAcross removed. Bulk drops route through
    // bulkDropTagAcross (chain-aware multi-cell write). The legacy
    // tag-cap accumulation logic was a V1 multi-tag-per-hour
    // mechanism that's gone under cell-keyed authoring.

    function _findHeadOfContinuationCrossDay(conf, day, hour, minute) {
        // §17 / 11C.6: cross-day-aware head walker. Walks backward
        // through 30-min cells, crossing day boundaries, until it
        // finds the head whose chain owns this continuation cell.
        // Returns {day, hour, minute, tag, sequence} or null.
        if (!conf) return null;
        let cur = { day, hour, minute };
        // Cap at 48 cells back = one day. Old 8-cell cap came from
        // legacy "spans ≤ 240 min" assumption; with operator-authored
        // span_cells (KREVON_SPAN_CELLS.md) chains run up to a full day.
        for (let i = 0; i < 49; i++) {
            cur = _stepCellBackward(cur.day, cur.hour, cur.minute);
            const c = cellAt(conf[cur.day] || {}, cur.hour, cur.minute);
            if (!c) return null;
            const ev = c.event;
            if (ev === 'continued') continue;
            if (ev === 'signoff' || ev === 'offair') return null;
            if (c.tags !== undefined) {
                const tag = Array.isArray(c.tags) ? c.tags[0] : c.tags;
                return {
                    day: cur.day, hour: cur.hour, minute: cur.minute,
                    tag, sequence: c.sequence,
                };
            }
            return null;
        }
        return null;
    }

    function _isHeadChainCrossingMidnight(conf, day, hour, minute, tag) {
        // §17 / 11C.6: returns true if this head's chain extends
        // past midnight into the next day. Used by the head's render
        // to add a "wraps to <next_day>" indicator.
        // KREVON_SPAN_CELLS.md: prefer the cell's authored span_cells
        // over tag metadata when present.
        const headCell = cellAt((conf && conf[day]) || {}, hour, minute) || {};
        const authoredN = (typeof headCell.span_cells === 'number'
                           && headCell.span_cells > 1) ? headCell.span_cells : null;
        const nCells = authoredN || chainCellsForTag(tag, tagDurationsByTag);
        if (nCells <= 1) return false;
        const lastIdx = nCells - 1;
        // Walk forward (lastIdx) cells from the head; if the day
        // changes anywhere along the chain, we're crossing midnight.
        let cur = { day, hour, minute };
        for (let i = 0; i < lastIdx; i++) {
            const next = _stepCell(cur.day, cur.hour, cur.minute);
            if (next.dayChanged) return true;
            cur = next;
        }
        return false;
    }

    function renderCellHtml(day, hour, minute, slot, dayObj, conf) {
        const classes = ['grid-cell'];
        let inner = '';
        let unknownMarker = false;
        let style = '';
        const cellKey = `${String(hour).padStart(2,'0')}:${String(minute).padStart(2,'0')}`;
        if (minute === 30) classes.push('half-cell');

        if (!slot) {
            classes.push('off-air');
            inner = '<span class="cell-empty">·</span>';
        } else if (slot.event === 'continued' || slot.continued) {
            // §17: this cell is part of the previous head's span.
            classes.push('continued');
            // §17 / 11C.6: cross-day-aware head walker so a Tue 00:00
            // continued cell finds its Mon 23:30 head.
            const head = _findHeadOfContinuationCrossDay(conf, day, hour, minute);
            if (head && head.tag) {
                const color = genreColorByTag[head.tag];
                if (color) style = ` style="--cell-tag-color:${color};"`;
                classes.push('has-tag');
                const isCrossDay = head.day !== day;
                if (isCrossDay) classes.push('cross-day-cont');
                const headLabel = isCrossDay
                    ? `${DAY_SHORT[head.day]} ${String(head.hour).padStart(2,'0')}:${String(head.minute).padStart(2,'0')}`
                    : `${String(head.hour).padStart(2,'0')}:${String(head.minute).padStart(2,'0')}`;
                const arrow = isCrossDay ? '⤴' : '↑';
                // Phase 3.5 followup — head.tag may be a UUID (post
                // --commit-phase35); display the friendly name when
                // we know it.
                const headLbl = _displayLabelFor(head.tag);
                inner = `<span class="cell-cont-arrow" title="Continuation of ${escapeHtml(headLbl)} (head at ${headLabel})">${arrow} ${escapeHtml(headLbl)}${isCrossDay ? ` <small style="opacity:0.7;">(from ${DAY_SHORT[head.day]})</small>` : ''}</span>`;
                // KREVON_SPAN_CELLS.md Phase B: drag handle on the
                // LAST continuation cell of the chain. Detection:
                // peek at the next cell — if it's NOT a continuation,
                // we're at the tail. Handle stores the head's coords
                // as data attrs so the mousedown handler can find it
                // without re-walking.
                const nextStep = _stepCell(day, hour, minute);
                const nextObj = conf && conf[nextStep.day];
                const nextSlot = nextObj
                    ? cellAt(nextObj, nextStep.hour, nextStep.minute)
                    : null;
                const nextIsContinuation = nextSlot
                    && (nextSlot.event === 'continued' || nextSlot.continued);
                if (!nextIsContinuation) {
                    classes.push('chain-tail');
                    inner += '<div class="cell-resize-handle"'
                        + ` data-head-day="${head.day}"`
                        + ` data-head-hour="${head.hour}"`
                        + ` data-head-minute="${head.minute}"`
                        + ' title="Drag down to extend, up to shrink"></div>';
                }
            } else {
                inner = `<span class="cell-cont-arrow" title="Orphan continuation marker">↑ continued</span>`;
            }
        } else if (slot.event === 'signoff') {
            classes.push('signoff');
            inner = '<span class="cell-event-label">📺 sign-off</span>';
        } else if (slot.event === 'offair') {
            classes.push('off-air', 'explicit-offair');
            inner = '<span class="cell-event-label">— off-air —</span>';
        } else if (slot.tags !== undefined) {
            const tags = (Array.isArray(slot.tags) ? slot.tags : [slot.tags]).filter(t => t);
            const primary = tags[0];
            // Phase 3.5 followup — day_block cells store global_tag
            // UUIDs post --commit-phase35. A tag is "known" if it's
            // in availableTags / genresData OR if it resolves to a
            // friendly name via the UUID map (in which case it's a
            // legitimate global_tag that just isn't in the per-
            // station catalog yet).
            const isKnown = (t) => availableTags.has(t) || !!genresData[t]
                                   || (_isUuid(t) && !!tagNameByUuid[t]);
            if (tags.length >= 2) {
                const halves = tags.map((t, i) => {
                    const c = genreColorByTag[t] || 'var(--p-accent)';
                    const cls = i === 0 ? 'cell-tag-primary' : 'cell-tag-secondary';
                    if (!isKnown(t)) unknownMarker = true;
                    const lbl = _displayLabelFor(t);
                    return `<div class="split-half" style="--half-color:${c};"><span class="${cls}">${escapeHtml(String(lbl))}</span></div>`;
                }).join('');
                inner = `<div class="split-cell split-${tags.length}">${halves}</div>`;
                classes.push('split', 'has-tag');
                const pColor = genreColorByTag[primary] || 'var(--p-accent)';
                style = ` style="--cell-tag-color:${pColor};"`;
            } else if (primary) {
                const primaryLbl = _displayLabelFor(primary);
                inner = `<span class="cell-tag-primary">${escapeHtml(String(primaryLbl))}</span>`;
                if (!isKnown(primary)) unknownMarker = true;
                const color = genreColorByTag[primary];
                classes.push('has-tag');
                if (color) style = ` style="--cell-tag-color:${color};"`;
            }
            if (slot.sequence) {
                inner += `<span class="cell-seq-chip" title="Sequence: ${escapeHtml(slot.sequence)}">${escapeHtml(slot.sequence)}</span>`;
            }
            // Annotate spanning heads with a small "↓ Nm" badge so
            // the operator sees at a glance that this content claims
            // multiple cells. Span source precedence (matches the
            // generator's _resolve_span_cells):
            //   1. operator-authored slot.span_cells (drag-handle authored)
            //   2. tag normal_duration from tag_metadata
            const ndPrimary = tagDurationsByTag[primary];
            const authoredN = (typeof slot.span_cells === 'number'
                               && slot.span_cells > 1) ? slot.span_cells : null;
            const ndFromMeta = (ndPrimary && ndPrimary > 30)
                ? Math.max(1, Math.floor(ndPrimary / 30)) : 1;
            const effectiveN = authoredN || ndFromMeta;
            if (effectiveN > 1) {
                const primaryLbl2 = _displayLabelFor(primary);
                const minutes = effectiveN * 30;
                const source = authoredN ? ' (authored)' : '';
                inner += `<span class="cell-span-badge" title="${escapeHtml(String(primaryLbl2))} spans ${minutes}m${source}">↓ ${minutes}m</span>`;
                // §17 / 11C.6: cross-midnight indicator. Compute
                // whether this head's chain extends past midnight.
                if (conf && _isHeadChainCrossingMidnight(conf, day, hour, minute, primary)) {
                    const idx = DAYS.indexOf(day);
                    const nextDay = DAYS[(idx + 1) % 7];
                    inner += `<span class="cell-crossday-badge" title="${escapeHtml(String(primaryLbl2))}'s span continues into ${DAY_LONG[nextDay]}">⤵ ${DAY_SHORT[nextDay]}</span>`;
                    classes.push('cross-day-head');
                }
            }
            // Phase B (KREVON_SPAN_CELLS.md): bottom-edge drag handle.
            // Single-cell heads get it directly. For multi-cell chains
            // we attach the handle to the LAST continuation cell
            // instead (rendered in the `continued` branch below) so
            // the operator grabs the visual bottom of the spanned
            // block rather than the head's mid-block bottom edge.
            const headChainLen = _currentChainLengthAt(conf, day, hour, minute);
            if (headChainLen <= 1) {
                inner += '<div class="cell-resize-handle"' +
                    ' title="Drag down to extend"></div>';
            }
        } else if (slot.event) {
            inner = `<em style="color:#ff9357;">${escapeHtml(slot.event)}</em>`;
        }
        const marker = unknownMarker ? '<span class="cell-unknown-marker" title="Unknown tag or sequence"></span>' : '';
        return `<td class="${classes.join(' ')}" data-day="${day}" data-hour="${hour}" data-minute="${minute}" data-cell-key="${cellKey}"${style}>${marker}${inner}</td>`;
    }

    // ----------------------------------------------------------
    // Cell click (paint OR open modal) + drag-and-drop
    // ----------------------------------------------------------

    function onCellClick(e) {
        const td = e.currentTarget;
        const day = td.getAttribute('data-day');
        const hour = parseInt(td.getAttribute('data-hour'), 10);
        const minuteAttr = td.getAttribute('data-minute');
        const minute = (minuteAttr === null || minuteAttr === undefined)
            ? 0 : parseInt(minuteAttr, 10);
        const additive = e.metaKey || e.ctrlKey;

        // §17 / 11C.3: refuse paint/cursor-arm clicks on continued
        // cells — operator must edit the head to change the chain.
        const conf = workingConfig && workingConfig.station_conf;
        const targetSlot = conf && cellAt(conf[day] || {}, hour, minute);
        const isContinuationCell = targetSlot
            && (targetSlot.event === 'continued' || targetSlot.continued);

        // Cursor-armed paint mode: assign and move on, no modal.
        // Shift / Cmd-Ctrl falls through to selection logic instead.
        if (armedSeq && !e.shiftKey && !additive) {
            if (isContinuationCell) {
                const owner = findChainOwnerCell(conf, day, hour, minute);
                showSlotToast(
                    owner
                        ? `This cell is part of ${owner.headTag}'s span at ${owner.day} ${String(owner.hour).padStart(2,'0')}:${String(owner.minute).padStart(2,'0')}. Edit there to change.`
                        : `This is a continuation cell — edit the head cell instead.`
                );
                return;
            }
            dropTagAtCell(day, hour, minute, armedSeq.tag, armedSeq.seq);
            return;
        }
        if (armedTag && !e.shiftKey && !additive) {
            if (isContinuationCell) {
                const owner = findChainOwnerCell(conf, day, hour, minute);
                showSlotToast(
                    owner
                        ? `This cell is part of ${owner.headTag}'s span at ${owner.day} ${String(owner.hour).padStart(2,'0')}:${String(owner.minute).padStart(2,'0')}. Edit there to change.`
                        : `This is a continuation cell — edit the head cell instead.`
                );
                return;
            }
            dropTagAtCell(day, hour, minute, armedTag, null);
            return;
        }
        if (additive) {
            const key = `${day}|${hour}|${minute}`;
            const idx = selectedCells.findIndex(c =>
                `${c.day}|${c.hour}|${c.minute || 0}` === key);
            const next = selectedCells.slice();
            if (idx >= 0) next.splice(idx, 1);
            else next.push({ day, hour, minute });
            anchorCell = { day, hour, minute };
            setSelection(next);
            return;
        }
        if (e.shiftKey && anchorCell) {
            const cells = computeRectangle(anchorCell, { day, hour, minute });
            setSelection(cells);
        } else {
            // §17/Phase 11D: single click ONLY selects (no modal).
            // Double click opens the edit modal — see onCellDblClick.
            anchorCell = { day, hour, minute };
            setSelection([{ day, hour, minute }]);
        }
    }

    function onCellDblClick(e) {
        // §17/Phase 11D: double-click opens the edit modal.
        // (Replaces the legacy single-click-opens-modal behavior so
        // single-click is reserved for selection + keyboard ops.)
        const td = e.currentTarget;
        const day = td.getAttribute('data-day');
        const hour = parseInt(td.getAttribute('data-hour'), 10);
        const minuteAttr = td.getAttribute('data-minute');
        const minute = (minuteAttr === null || minuteAttr === undefined)
            ? 0 : parseInt(minuteAttr, 10);
        // If a chip cursor is armed, dblclick falls through to the
        // arm-paint path (same as a single click) — operator
        // probably intends to paint twice.
        if (armedSeq || armedTag) return;
        anchorCell = { day, hour, minute };
        setSelection([{ day, hour, minute }]);
        openCellEditModal([{ day, hour, minute }]);
    }

    // §17/Phase 11D: chain-on-hover highlight. Hovering ANY cell in
    // a chain (head or continuation) adds `.chain-hover` to all its
    // sibling cells in the same chain. This is purely visual; click
    // / drag / select behavior is unchanged.
    function onCellMouseEnter(e) {
        const td = e.currentTarget;
        const day = td.getAttribute('data-day');
        const hour = parseInt(td.getAttribute('data-hour'), 10);
        const minuteAttr = td.getAttribute('data-minute');
        const minute = (minuteAttr === null || minuteAttr === undefined)
            ? 0 : parseInt(minuteAttr, 10);
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf) return;
        const chain = collectChainCells(conf, day, hour, minute);
        if (chain.length <= 1) return; // no chain to highlight
        for (const c of chain) {
            const el = document.querySelector(
                `#week-grid td[data-day="${c.day}"][data-hour="${c.hour}"][data-minute="${c.minute}"]`
            );
            if (el) el.classList.add('chain-hover');
        }
    }
    function onCellMouseLeave(e) {
        // Cheap: just clear all chain-hover marks. Avoids needing
        // to recompute the chain on leave.
        document.querySelectorAll('#week-grid td.chain-hover').forEach(td =>
            td.classList.remove('chain-hover'));
    }

    function onCellDragOver(e) {
        if (!dragTag && !dragSeq) return;
        e.preventDefault();
        try { e.dataTransfer.dropEffect = 'copy'; } catch (_) {}
        e.currentTarget.classList.add('drag-over');
    }
    function onCellDragLeave(e) {
        e.currentTarget.classList.remove('drag-over');
    }
    function onCellDrop(e) {
        e.preventDefault();
        e.currentTarget.classList.remove('drag-over');
        const day = e.currentTarget.getAttribute('data-day');
        const hour = parseInt(e.currentTarget.getAttribute('data-hour'), 10);
        const minuteAttr = e.currentTarget.getAttribute('data-minute');
        const minute = (minuteAttr === null || minuteAttr === undefined)
            ? 0 : parseInt(minuteAttr, 10);
        // Sequence drop takes priority — if dragSeq is set OR the
        // dataTransfer payload starts with "seq:", apply as sequence.
        if (dragSeq) {
            dropTagAtCell(day, hour, minute, dragSeq.tag, dragSeq.seq);
            return;
        }
        const raw = (e.dataTransfer && e.dataTransfer.getData('text/plain')) || '';
        const parsed = parseDragPayload(raw);
        if (parsed && parsed.kind === 'seq') {
            dropTagAtCell(day, hour, minute, parsed.tag, parsed.seq);
            return;
        }
        const tag = (dragTag) || (parsed && parsed.kind === 'tag' ? parsed.tag : null);
        if (!tag) return;
        dropTagAtCell(day, hour, minute, tag, null);
    }

    /**
     * §17 / 11C.3 — per-cell drop with normal_duration-aware
     * multi-cell write.
     *
     *   1. Look up the tag's normal_duration (defaults to 30)
     *   2. Compute target N = nd / 30 cells starting at (day, h, m)
     *   3. checkChainPlacement: every target cell must be empty/
     *      offair/signoff OR part of the chain we're already
     *      replacing. Foreign content → REFUSE with toast.
     *   4. clearChainAt the owner (if any) so we don't leak old
     *      continuation cells.
     *   5. writeChainAtCell with head value + (N-1) continued cells.
     *   6. Re-render + setDirty.
     */
    function dropTagAtCell(day, hour, minute, tag, sequenceName) {
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf || !tag) return;
        const nd = tagDurationsByTag[tag];
        const nCells = chainCellsForTag(tag, tagDurationsByTag);

        // Refuse drops on continued cells OUTRIGHT — operator must
        // edit the head to change its content. (Same for orphan
        // continued markers.)
        const targetSlot = cellAt(conf[day] || {}, hour, minute);
        if (targetSlot && (targetSlot.event === 'continued' || targetSlot.continued)) {
            const owner = findChainOwnerCell(conf, day, hour, minute);
            const ownerWhere = owner
                ? ` (head at ${owner.day} ${String(owner.hour).padStart(2,'0')}:${String(owner.minute).padStart(2,'0')})`
                : '';
            showSlotToast(`Can't drop here — this cell is a continuation of another show's span${ownerWhere}. Drop on the head cell to replace it.`);
            return;
        }

        const placement = checkChainPlacement(conf, day, hour, minute, nCells);
        if (!placement.ok) {
            showSlotToast(
                `Can't fit ${tag} (${nd ? nd + 'm' : '30m'}) here — ${placement.reason}.`
            );
            return;
        }

        pushUndo();
        // Clear any chain we're replacing (the owner of THIS cell, if any)
        if (placement.owner) {
            clearChainAt(conf, placement.owner.day,
                         placement.owner.hour, placement.owner.minute);
        } else {
            // Even with no chain to clear, drop position itself might
            // have a single-cell head — clear it before writing.
            const obj = conf[day];
            if (obj) {
                const here = cellAt(obj, hour, minute);
                if (here) setCellAt(obj, hour, minute, undefined);
            }
        }

        const head = { tags: tag };
        if (sequenceName) head.sequence = sequenceName;
        writeChainAtCell(conf, day, hour, minute, head, nCells);

        renderWeekGrid();
        renderSequencesPanel();
        setDirty(true);
        if (nCells > 1) {
            showSlotToast(`Dropped ${tag} (${nd}m) — head at ${String(hour).padStart(2,'0')}:${String(minute).padStart(2,'0')}, span ${nCells} cells.`);
        }
    }

    // ----------------------------------------------------------
    // Phase B drag handle — resize an authored chain in-place.
    // KREVON_SPAN_CELLS.md. The handle lives at the bottom edge of
    // every tag head cell. Click+drag down: extend the span by one
    // 30-min cell per row crossed. Drag up: shrink. Snap-to-row,
    // intra-day only (vertical drag, can't cross days).
    // ----------------------------------------------------------

    let _resizeState = null;  // { headTd, day, hour, minute, startY,
                              //   rowHeight, originalN, currentN,
                              //   tooltip }

    function _currentChainLengthAt(conf, day, hour, minute) {
        // Count head + consecutive `continued` cells. Mirrors the
        // generator's view: the operator-authored span IS the number
        // of cells the head claims today.
        const obj = conf && conf[day];
        if (!obj) return 1;
        const head = cellAt(obj, hour, minute);
        if (!head || head.tags === undefined) return 1;
        let n = 1;
        let cur = _stepCell(day, hour, minute);
        for (let i = 0; i < 48; i++) {
            const o = conf[cur.day];
            if (!o) break;
            const slot = cellAt(o, cur.hour, cur.minute);
            if (!slot) break;
            const ev = slot.event;
            if (ev !== 'continued' && !slot.continued) break;
            n += 1;
            cur = _stepCell(cur.day, cur.hour, cur.minute);
        }
        return n;
    }

    function _cellsRemainingInDay(day, hour, minute) {
        // How many 30-min cells from (hour:minute) to end of day,
        // inclusive of the head cell. Caps the drag handle at the
        // last cell of the day (no cross-day spans this phase).
        const cellsLeft = (24 * 60 - (hour * 60 + minute)) / 30;
        return Math.max(1, Math.floor(cellsLeft));
    }

    function _collectDayCellTds(day) {
        // Ordered list of every grid-cell td in a day, sorted by
        // (hour, minute). Used by the resize drag to apply visual
        // outline classes to the range cells [headIdx ... headIdx + N - 1].
        const tds = Array.from(document.querySelectorAll(
            `#week-grid td.grid-cell[data-day="${day}"]`
        ));
        tds.sort((a, b) => {
            const ah = +a.getAttribute('data-hour');
            const am = +a.getAttribute('data-minute');
            const bh = +b.getAttribute('data-hour');
            const bm = +b.getAttribute('data-minute');
            return (ah * 60 + am) - (bh * 60 + bm);
        });
        return tds;
    }

    function _paintRangeHighlight(dayTds, headIdx, n) {
        // Clear any existing highlight, then outline cells
        // [headIdx ... headIdx + n - 1]. Cheap on a 48-cell column.
        for (const td of dayTds) {
            td.classList.remove('drag-target', 'drag-target-head');
        }
        for (let i = 0; i < n; i++) {
            const td = dayTds[headIdx + i];
            if (!td) break;
            td.classList.add('drag-target');
            if (i === 0) td.classList.add('drag-target-head');
        }
    }

    function _clearRangeHighlight(dayTds) {
        for (const td of dayTds) {
            td.classList.remove('drag-target', 'drag-target-head');
        }
    }

    function onResizeHandleMouseDown(e) {
        // Only left-button. Stop propagation so the cell click handler
        // doesn't fire (it would open the cell modal).
        if (e.button !== 0) return;
        e.preventDefault();
        e.stopPropagation();
        const handleEl = e.target.closest('.cell-resize-handle');
        const td = e.target.closest('td.grid-cell');
        if (!td || !handleEl) return;
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf) return;
        // The handle may be on the head cell (single-cell chain) OR
        // on the chain-tail continuation cell (multi-cell). When it's
        // on the tail, data-head-* attributes point back at the head.
        let headDay, headHour, headMinute;
        const dh = handleEl.getAttribute('data-head-day');
        if (dh) {
            headDay = dh;
            headHour = parseInt(handleEl.getAttribute('data-head-hour'), 10);
            headMinute = parseInt(handleEl.getAttribute('data-head-minute'), 10);
        } else {
            headDay = td.getAttribute('data-day');
            headHour = parseInt(td.getAttribute('data-hour'), 10);
            headMinute = parseInt(td.getAttribute('data-minute'), 10);
        }
        if (!headDay || isNaN(headHour) || isNaN(headMinute)) return;
        const rect = td.getBoundingClientRect();
        const rowHeight = rect.height;
        if (rowHeight <= 0) return;
        const originalN = _currentChainLengthAt(conf, headDay, headHour, headMinute);
        const dayTds = _collectDayCellTds(headDay);
        const headIdx = dayTds.findIndex(t =>
            +t.getAttribute('data-hour') === headHour
            && +t.getAttribute('data-minute') === headMinute
        );
        if (headIdx < 0) return;
        const tip = document.createElement('div');
        tip.className = 'resize-drag-tooltip';
        tip.style.position = 'fixed';
        tip.style.left = (e.clientX + 12) + 'px';
        tip.style.top = (e.clientY + 8) + 'px';
        tip.textContent = `${originalN} cell${originalN === 1 ? '' : 's'} · ${originalN * 30} min`;
        document.body.appendChild(tip);
        _resizeState = {
            headTd: dayTds[headIdx],
            day: headDay, hour: headHour, minute: headMinute,
            startY: e.clientY, rowHeight,
            originalN, currentN: originalN,
            tooltip: tip,
            dayTds, headIdx,
            maxN: _cellsRemainingInDay(headDay, headHour, headMinute),
        };
        _paintRangeHighlight(dayTds, headIdx, originalN);
        document.body.classList.add('resizing-chain');
        window.addEventListener('mousemove', onResizeMouseMove);
        window.addEventListener('mouseup', onResizeMouseUp);
    }

    function onResizeMouseMove(e) {
        if (!_resizeState) return;
        const s = _resizeState;
        const dy = e.clientY - s.startY;
        // 1 cell per rowHeight pixels of drag, rounded so the tooltip
        // snaps at the midpoint of a row crossing.
        const cellsDelta = Math.round(dy / s.rowHeight);
        const newN = Math.max(1, Math.min(s.maxN, s.originalN + cellsDelta));
        if (newN !== s.currentN) {
            s.currentN = newN;
            _paintRangeHighlight(s.dayTds, s.headIdx, newN);
        }
        s.tooltip.style.left = (e.clientX + 12) + 'px';
        s.tooltip.style.top = (e.clientY + 8) + 'px';
        s.tooltip.textContent =
            `${newN} cell${newN === 1 ? '' : 's'} · ${newN * 30} min` +
            (newN === s.maxN && s.originalN + cellsDelta > s.maxN
                ? ' (end of day)' : '');
    }

    function onResizeMouseUp(e) {
        const s = _resizeState;
        window.removeEventListener('mousemove', onResizeMouseMove);
        window.removeEventListener('mouseup', onResizeMouseUp);
        document.body.classList.remove('resizing-chain');
        if (s && s.tooltip && s.tooltip.parentNode) {
            s.tooltip.parentNode.removeChild(s.tooltip);
        }
        if (s && s.dayTds) _clearRangeHighlight(s.dayTds);
        _resizeState = null;
        if (!s) return;
        // No-op when the drag didn't change the span.
        if (s.currentN === s.originalN) return;
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf) return;
        pushUndo();
        const result = resizeChainAt(conf, s.day, s.hour, s.minute, s.currentN);
        if (!result.ok) {
            showSlotToast(`Can't resize — ${result.reason}.`);
            // Re-render to reflect any defensive single-cell restore
            // resizeChainAt did when validation failed.
            renderWeekGrid();
            return;
        }
        renderWeekGrid();
        renderSequencesPanel();
        setDirty(true);
        showSlotToast(
            `Resized to ${result.newN} cell${result.newN === 1 ? '' : 's'} · ${result.newN * 30} min.`
        );
    }

    // §17: slotTagCap removed — every cell holds exactly one tag,
    // multi-cell content is expressed via continuation chains.
    // (Was used by paintTagToCell / paintTagAcross / applyCellEdit
    // to gate accumulation of additional tags into an hour slot.)

    /**
     * Brief floating toast for drag-drop feedback. Non-blocking, self-
     * dismissing after 2.5s, stacks if multiple fire in quick succession.
     */
    function showSlotToast(msg) {
        let host = document.getElementById('schedule-toast-host');
        if (!host) {
            host = document.createElement('div');
            host.id = 'schedule-toast-host';
            host.style.cssText = 'position:fixed; right:1em; bottom:1em; z-index:99999; display:flex; flex-direction:column; gap:0.4em; pointer-events:none;';
            document.body.appendChild(host);
        }
        const toast = document.createElement('div');
        toast.textContent = msg;
        // SOLID popover background — not --p-surface-2 which is a
        // translucent glassmorphism var (per portal.css comment:
        // "Always opaque — never use --p-surface for elevated UI").
        toast.style.cssText = 'background:var(--p-popover,#1a2238); color:var(--p-text,#e6e6e6); border:1px solid var(--p-border-strong,#3a4157); border-left:3px solid var(--p-warning,#ff9357); border-radius:var(--p-radius,4px); padding:0.6em 0.9em; font-size:0.88em; max-width:22em; box-shadow:0 4px 12px rgba(0,0,0,0.35); opacity:0; transition:opacity 0.15s;';
        host.appendChild(toast);
        requestAnimationFrame(() => { toast.style.opacity = '1'; });
        setTimeout(() => {
            toast.style.opacity = '0';
            setTimeout(() => toast.remove(), 200);
        }, 2500);
    }

    /**
     * Paint a tag onto a cell. If empty/event → set as primary.
     * If already has tag(s) and room for another → append (promote
     * to array). If already at cap → toast explaining why.
     * Cap is driven by slot.schedule_increment (15→4, 20→3,
     * 30→2, 60→1, default→2).
     */
    /**
     * Apply a sequence to a single cell. Sets slot.sequence = seqName
     * and slot.tags primary = seqTag (preserving any existing extra
     * tags in slots 2+). If the cell is currently at its tag cap, the
     * primary slot still gets swapped (sequences define the primary
     * tag authoritatively). Used by both click-to-arm + drag-drop.
     */
    function applySequenceToCell(day, hour, seqName, seqTag) {
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf || !seqName || !seqTag) return;
        pushUndo();
        if (!conf[day]) conf[day] = {};
        // §17 / 11C.1: read head via hourCell, write via setHourCell
        // so cell-keyed pairs stay in sync.
        const existing = hourCell(conf[day], hour);
        let newSlot;
        if (!existing || existing.event || existing.continued) {
            newSlot = { tags: seqTag, sequence: seqName };
        } else {
            const prevTags = existing.tags === undefined
                ? []
                : (Array.isArray(existing.tags) ? existing.tags.slice() : [existing.tags]);
            // Replace primary with the sequence's tag; keep any extras
            // the user already had beyond the primary.
            const newTags = [seqTag, ...prevTags.slice(1)];
            newSlot = {
                ...existing,
                sequence: seqName,
                tags: newTags.length > 1 ? newTags : newTags[0],
            };
            delete newSlot.event;
            delete newSlot.continued;
        }
        setHourCell(conf[day], hour, newSlot);
        // §17 / 11C.2: setHourCell mutates BOTH HH:00 + HH:30 cells
        // (sync per tag's normal_duration), so the cheap "in-place
        // re-render of this cell" pattern would leave the sibling
        // stale. A full re-render is fast enough at 336 cells and
        // keeps things consistent.
        renderWeekGrid();
        setDirty(true);
        renderSequencesPanel();
    }

    function paintTagToCell(day, hour, tag) {
        // §17 / 11C: legacy "click-to-paint" path. Each cell holds
        // exactly one tag — replace whatever's there. Multi-tag
        // accumulation is gone (used to allow up to 4 tags per
        // hour cell when schedule_increment was 15min). Real
        // chain-aware drag-drop goes through dropTagAtCell;
        // this path is for simple paint-replace operations.
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf) return;
        if (!conf[day]) conf[day] = {};
        pushUndo();
        const existing = hourCell(conf[day], hour);
        const newSlot = { tags: tag };
        // Preserve sequence ONLY if existing slot already had one
        // for the SAME tag (operator paint over same show usually
        // means keep the sequence). Otherwise drop sequence — the
        // operator should re-pick it via the modal if needed.
        if (existing && !existing.event && !existing.continued
            && existing.sequence) {
            const prevTag = Array.isArray(existing.tags) ? existing.tags[0] : existing.tags;
            if (prevTag === tag) newSlot.sequence = existing.sequence;
        }
        setHourCell(conf[day], hour, newSlot);
        renderWeekGrid();
        renderSequencesPanel();
        setDirty(true);
    }

    function editCurrentSelection() {
        if (!selectedCells.length) return;
        openCellEditModal(selectedCells.slice());
    }

    function clearSelection() {
        setSelection([]);
        anchorCell = null;
    }

    // §17/Phase 11D: keyboard cell ops on the active selection.
    // Copy → snapshot the head dict; Paste → write head + chain
    // continuation cells (or write event for {event:...} heads);
    // Delete → clear chains under selection; Arrow → move
    // selection by one cell within the grid.

    function copySelectedCell() {
        if (selectedCells.length !== 1) return false;
        const c = selectedCells[0];
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf) return false;
        const dayObj = conf[c.day] || {};
        const slot = cellAt(dayObj, c.hour, c.minute);
        if (!slot) {
            // empty cell — store explicit empty marker so paste
            // makes the target empty (signoff equivalent if you
            // want — but here we just refuse copy on empty).
            showSlotToast('Nothing to copy — cell is empty.');
            return false;
        }
        if (slot.event === 'continued' || slot.continued) {
            const owner = findChainOwnerCell(conf, c.day, c.hour, c.minute);
            showSlotToast(
                owner
                    ? `Copying head of this chain (${owner.headTag} at ${String(owner.hour).padStart(2,'0')}:${String(owner.minute).padStart(2,'0')}).`
                    : 'Continuation cell — copying anyway.'
            );
            // Resolve to the head and copy that.
            if (owner) {
                const headSlot = cellAt(conf[owner.day] || {}, owner.hour, owner.minute);
                if (headSlot) {
                    cellClipboard = JSON.parse(JSON.stringify(headSlot));
                    return true;
                }
            }
        }
        cellClipboard = JSON.parse(JSON.stringify(slot));
        const label = cellClipboard.event
            ? `event: ${cellClipboard.event}`
            : (cellClipboard.tags || '?');
        showSlotToast(`Copied ${label}.`);
        return true;
    }

    function pasteAtSelection() {
        if (!cellClipboard) {
            showSlotToast('Clipboard empty — copy a cell with ⌘C first.');
            return false;
        }
        if (selectedCells.length === 0) {
            showSlotToast('Select a target cell, then paste.');
            return false;
        }
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf) return false;
        const head = cellClipboard;
        // Tag head → use dropTagAtCell so chain placement +
        // continuation writes happen exactly like a drag-drop.
        if (head.tags) {
            // dropTagAtCell handles its own pushUndo + dirty +
            // toast. Apply once per selected cell.
            for (const c of selectedCells) {
                dropTagAtCell(c.day, c.hour, c.minute,
                    head.tags, head.sequence || null);
            }
            return true;
        }
        // Event head (signoff/offair/movie/news/...). Write the
        // event as a single-cell head; clear any chain under each
        // target first so we don't dangle continuations.
        pushUndo();
        for (const c of selectedCells) {
            const dayObj = conf[c.day];
            if (!dayObj) continue;
            const targetSlot = cellAt(dayObj, c.hour, c.minute);
            if (targetSlot && (targetSlot.event === 'continued' || targetSlot.continued)) {
                // Skip continuation cells — same rule as paint.
                continue;
            }
            // If a chain head occupies this cell, clear it first.
            if (targetSlot && targetSlot.tags) {
                clearChainAt(conf, c.day, c.hour, c.minute);
            }
            setCellAt(dayObj, c.hour, c.minute,
                JSON.parse(JSON.stringify(head)));
        }
        renderWeekGrid();
        renderSequencesPanel();
        setDirty(true);
        return true;
    }

    function deleteAtSelection() {
        if (selectedCells.length === 0) return false;
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf) return false;
        let any = false;
        pushUndo();
        for (const c of selectedCells) {
            const dayObj = conf[c.day];
            if (!dayObj) continue;
            const slot = cellAt(dayObj, c.hour, c.minute);
            if (!slot) continue;
            if (slot.event === 'continued' || slot.continued) {
                // Clear the WHOLE chain when operator hits delete
                // on a continuation cell — easier than refusing.
                const owner = findChainOwnerCell(conf, c.day, c.hour, c.minute);
                if (owner) {
                    clearChainAt(conf, owner.day, owner.hour, owner.minute);
                    any = true;
                }
                continue;
            }
            if (slot.tags) {
                clearChainAt(conf, c.day, c.hour, c.minute);
            } else {
                setCellAt(dayObj, c.hour, c.minute, undefined);
            }
            any = true;
        }
        if (any) {
            renderWeekGrid();
            renderSequencesPanel();
            setDirty(true);
        }
        return any;
    }

    function moveSelectionByArrow(dDay, dCellIdx) {
        // dCellIdx in 30-min units (1 = next half hour, -1 = prev).
        if (selectedCells.length === 0) return false;
        const c = selectedCells[selectedCells.length - 1];
        const dayIdx = DAYS.indexOf(c.day);
        const cellIdx = c.hour * 2 + ((c.minute || 0) === 30 ? 1 : 0);
        let nDay = dayIdx + dDay;
        let nCell = cellIdx + dCellIdx;
        // Clamp inside grid (don't wrap — operator probably hit
        // arrow at edge by accident).
        if (nDay < 0 || nDay >= DAYS.length) return false;
        if (nCell < 0 || nCell >= 48) return false;
        const newDay = DAYS[nDay];
        const newHour = Math.floor(nCell / 2);
        const newMinute = (nCell % 2) * 30;
        anchorCell = { day: newDay, hour: newHour, minute: newMinute };
        setSelection([{ day: newDay, hour: newHour, minute: newMinute }]);
        // Scroll into view if needed.
        const td = document.querySelector(
            `#week-grid td[data-day="${newDay}"][data-hour="${newHour}"][data-minute="${newMinute}"]`
        );
        if (td && td.scrollIntoView) {
            td.scrollIntoView({ block: 'nearest', inline: 'nearest' });
        }
        return true;
    }

    function computeRectangle(a, b) {
        // §17 / 11C.4: selection rectangles span 30-min cells.
        // Convert each endpoint to a "cell index" (h*2 + minute/30)
        // so the bounding box covers half-hour rows correctly.
        const aDay = DAYS.indexOf(a.day);
        const bDay = DAYS.indexOf(b.day);
        const d1 = Math.min(aDay, bDay);
        const d2 = Math.max(aDay, bDay);
        const aIdx = a.hour * 2 + ((a.minute || 0) === 30 ? 1 : 0);
        const bIdx = b.hour * 2 + ((b.minute || 0) === 30 ? 1 : 0);
        const i1 = Math.min(aIdx, bIdx);
        const i2 = Math.max(aIdx, bIdx);
        const cells = [];
        for (let d = d1; d <= d2; d++) {
            for (let i = i1; i <= i2; i++) {
                const hour = Math.floor(i / 2);
                const minute = (i % 2) * 30;
                cells.push({ day: DAYS[d], hour, minute });
            }
        }
        return cells;
    }

    function setSelection(cells) {
        // §17 / 11C.4: selection cells carry {day, hour, minute}.
        // Legacy callers that pass {day, hour} default to minute=0
        // — we coerce on entry so downstream code can rely on the
        // tuple being complete.
        selectedCells = cells.map(c => ({
            day: c.day,
            hour: c.hour,
            minute: (c.minute === undefined || c.minute === null) ? 0 : c.minute,
        }));
        document.querySelectorAll('#week-grid td.grid-cell').forEach(td => td.classList.remove('selected'));
        for (const c of selectedCells) {
            const td = document.querySelector(
                `#week-grid td[data-day="${c.day}"][data-hour="${c.hour}"][data-minute="${c.minute}"]`
            );
            if (td) td.classList.add('selected');
        }
        // Grid footer (#selection-toolbar in the portal-v2 template)
        // swaps between "hint" mode and "N cells selected" mode. The
        // Edit Selected / Clear buttons only show when there's an
        // active multi-select.
        const hint = document.getElementById('grid-footer-hint');
        const singleBlock = document.getElementById('grid-footer-single');
        const selBlock = document.getElementById('grid-footer-selection');
        const countEl = document.getElementById('selection-count');
        const editBtn = document.getElementById('grid-footer-edit-btn');
        const clearBtn = document.getElementById('grid-footer-clear-btn');
        if (cells.length > 1) {
            if (hint) hint.style.display = 'none';
            if (singleBlock) singleBlock.style.display = 'none';
            if (selBlock) selBlock.style.display = 'flex';
            if (countEl) countEl.textContent = `${cells.length} cells selected`;
            if (editBtn) editBtn.style.display = '';
            if (clearBtn) clearBtn.style.display = '';
        } else if (cells.length === 1) {
            if (hint) hint.style.display = 'none';
            if (singleBlock) singleBlock.style.display = 'flex';
            if (selBlock) selBlock.style.display = 'none';
            if (editBtn) editBtn.style.display = 'none';
            if (clearBtn) clearBtn.style.display = 'none';
        } else {
            if (hint) hint.style.display = '';
            if (singleBlock) singleBlock.style.display = 'none';
            if (selBlock) selBlock.style.display = 'none';
            if (editBtn) editBtn.style.display = 'none';
            if (clearBtn) clearBtn.style.display = 'none';
        }
    }

    // ----------------------------------------------------------
    // Slot edit modal — Studio-style (Tag / Event / Empty)
    // ----------------------------------------------------------

    function setModalMode(mode) {
        modalMode = mode;
        document.querySelectorAll('#cell-edit-modal .mode-btn').forEach(b => {
            b.classList.toggle('active', b.getAttribute('data-mode') === mode);
        });
        const tagPanel = document.getElementById('mode-panel-tag');
        const eventPanel = document.getElementById('mode-panel-event');
        const emptyPanel = document.getElementById('mode-panel-empty');
        if (tagPanel) tagPanel.style.display = mode === 'tag' ? 'block' : 'none';
        if (eventPanel) eventPanel.style.display = mode === 'event' ? 'block' : 'none';
        if (emptyPanel) emptyPanel.style.display = mode === 'empty' ? 'block' : 'none';
    }

    function openCellEditModal(cells) {
        pendingEditCells = cells.slice();
        wireModalControls();   // idempotent — covers the case where the
                               // modal markup was injected after the
                               // initial DOMContentLoaded fire.
        populateDatalists();
        const modal = document.getElementById('cell-edit-modal');
        const title = document.getElementById('cell-edit-title');
        const conf = workingConfig && workingConfig.station_conf;

        // §17 / 11C.4: refuse to open the modal for editing on a
        // continuation cell. Toast the operator at the head's
        // location instead. Single-cell only — multi-select can
        // include continuations as long as we ALSO have at least
        // one head (modal will operate on heads only).
        if (cells.length === 1) {
            const c = cells[0];
            const minute = c.minute || 0;
            const slot = conf && cellAt(conf[c.day] || {}, c.hour, minute);
            if (slot && (slot.event === 'continued' || slot.continued)) {
                const owner = findChainOwnerCell(conf, c.day, c.hour, minute);
                showSlotToast(
                    owner
                        ? `Can't edit this cell directly — it's part of ${owner.headTag}'s span starting at ${owner.day} ${String(owner.hour).padStart(2,'0')}:${String(owner.minute).padStart(2,'0')}. Edit there to change.`
                        : `This is a continuation cell — edit the head cell instead.`
                );
                return;
            }
        }

        // Title — single cell shows "Wednesday 7pm"; multi shows count
        if (cells.length === 1) {
            const c = cells[0];
            const minute = c.minute || 0;
            const cellLabel = minute === 30
                ? `${fmtHour12(c.hour)}:30`
                : fmtHour12(c.hour);
            title.textContent = `${DAY_LONG[c.day]} ${cellLabel}`;
            const slot = conf && cellAt(conf[c.day] || {}, c.hour, minute);
            prefillModal(slot);
        } else {
            title.textContent = `Edit ${cells.length} Slots`;
            clearModalInputs();
            populateTagSelects('', '');
            setModalMode('tag');
        }
        modal.classList.add('visible');
        clearModalError();
        clearModalWarning();
        validateLive();
        setTimeout(() => {
            const el = document.getElementById('cell-tag-input-0');
            if (el && modalMode === 'tag') el.focus();
        }, 0);
    }

    function prefillModal(slot) {
        clearModalInputs();
        if (!slot || slot.continued) {
            setModalMode('empty');
            return;
        }
        if (slot.event) {
            setModalMode('event');
            const sel = document.getElementById('cell-event-select');
            if (sel) sel.value = slot.event;
            return;
        }
        if (slot.tags === undefined) {
            // Slot has misc fields but no tags? Treat as empty.
            setModalMode('empty');
            return;
        }
        setModalMode('tag');
        const tags = Array.isArray(slot.tags) ? slot.tags : [slot.tags];
        // §17: each cell holds exactly one tag. populateTagSelects
        // ignores values past the first.
        populateTagSelects(...tags);
        if (slot.sequence) document.getElementById('cell-sequence-input').value = slot.sequence;
        if (slot.sequence_start !== undefined) document.getElementById('cell-sequence-start').value = String(slot.sequence_start);
        if (slot.sequence_end !== undefined) document.getElementById('cell-sequence-end').value = String(slot.sequence_end);
        if (slot.start_bump) document.getElementById('cell-start-bump').value = slot.start_bump;
        if (slot.end_bump) document.getElementById('cell-end-bump').value = slot.end_bump;
        if (slot.bump_dir) document.getElementById('cell-bump-dir').value = slot.bump_dir;
        if (slot.commercial_dir) document.getElementById('cell-commercial-dir').value = slot.commercial_dir;
        if (slot.break_strategy) document.getElementById('cell-break-strategy').value = slot.break_strategy;
        // schedule_increment is applied earlier, before populateTagSelects,
        // so the correct number of tag fields renders with the slot's values.
        if (slot.marathon && typeof slot.marathon === 'object') {
            if (slot.marathon.chance !== undefined) document.getElementById('cell-marathon-chance').value = String(slot.marathon.chance);
            if (slot.marathon.count  !== undefined) document.getElementById('cell-marathon-count').value  = String(slot.marathon.count);
        }
        if (slot.video_scramble_fx !== undefined) document.getElementById('cell-scramble').value = String(slot.video_scramble_fx);
    }

    function clearModalInputs() {
        const ids = [
            'cell-sequence-input',
            'cell-sequence-start','cell-sequence-end',
            'cell-start-bump','cell-end-bump','cell-bump-dir','cell-commercial-dir',
            'cell-break-strategy',
            'cell-marathon-chance','cell-marathon-count','cell-scramble'
        ];
        for (const id of ids) {
            const el = document.getElementById(id);
            if (el) el.value = '';
        }
        // §17: single tag field, reset to empty.
        populateTagSelects();
        const evt = document.getElementById('cell-event-select');
        if (evt) evt.value = 'signoff';
        // Collapse Advanced
        const adv = document.getElementById('cell-advanced-details');
        if (adv) adv.open = false;
    }

    function closeCellEditModal() {
        document.getElementById('cell-edit-modal').classList.remove('visible');
        pendingEditCells = [];
        clearModalError();
    }

    function showModalError(msg) {
        const el = document.getElementById('cell-edit-error');
        if (el) {
            el.textContent = msg;
            el.style.display = 'block';
        }
    }
    function clearModalError() {
        const el = document.getElementById('cell-edit-error');
        if (el) {
            el.textContent = '';
            el.style.display = 'none';
        }
    }
    function showModalWarning(html) {
        const el = document.getElementById('cell-edit-warning');
        if (el) {
            el.innerHTML = html;
            el.style.display = 'block';
        }
    }
    function clearModalWarning() {
        const el = document.getElementById('cell-edit-warning');
        if (el) {
            el.innerHTML = '';
            el.style.display = 'none';
        }
        seqWarningAcked = false;
    }

    /**
     * Live validation — toggle .invalid class on tag/sequence inputs as
     * the user types, so they see red before they hit Apply. Empty values
     * are not invalid (secondary + sequence are optional; an empty primary
     * just gets the "required" error on apply).
     */
    function validateLive() {
        // Tag inputs are now <select>s populated only with known options
        // (plus a labeled "(unknown)" entry for legacy values), so live
        // validation isn't useful — the only invalid pick is the
        // explicit "(unknown)" one and that's caught at Apply time.
        // Kept as a no-op so existing call sites don't have to change.
    }

    /**
     * "Clear" button in the modal — wipes the slot back to off-air.
     * (Equivalent to picking Empty mode + Apply, but one click.)
     */
    function clearSlotsAndClose() {
        if (!pendingEditCells.length) return;
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf) return;
        pushUndo();
        for (const c of pendingEditCells) {
            if (!conf[c.day]) continue;
            const m = c.minute || 0;
            // §17 / 11C.4: clearing the head also clears its
            // continuation chain (so we don't leave orphans).
            const here = cellAt(conf[c.day], c.hour, m);
            if (here && here.tags !== undefined) {
                clearChainAt(conf, c.day, c.hour, m);
            } else {
                setCellAt(conf[c.day], c.hour, m, { event: 'offair' });
            }
        }
        renderWeekGrid();
        setSelection(pendingEditCells);
        closeCellEditModal();
        setDirty(true);
    }

    function applyCellEdit() {
        if (!pendingEditCells.length) return;
        const conf = workingConfig && workingConfig.station_conf;
        if (!conf) return;

        // Snapshot before mutating. Note: we also push if the mutation
        // ends up rejected (validation/seq-warning) — we'll over-pop in
        // those branches by popping once. Cleanest is to defer pushUndo
        // until we KNOW we're going to mutate.

        if (modalMode === 'empty') {
            pushUndo();
            for (const c of pendingEditCells) {
                if (!conf[c.day]) conf[c.day] = {};
                const m = c.minute || 0;
                // §17.2.1: every cell explicit. "Empty" means
                // off-air, not omitted. Also clear any chain we'd
                // be orphaning.
                const here = cellAt(conf[c.day], c.hour, m);
                if (here && here.tags !== undefined) {
                    clearChainAt(conf, c.day, c.hour, m);
                }
                setCellAt(conf[c.day], c.hour, m, { event: 'offair' });
            }
        } else if (modalMode === 'event') {
            pushUndo();
            const ev = document.getElementById('cell-event-select').value || 'signoff';
            for (const c of pendingEditCells) {
                if (!conf[c.day]) conf[c.day] = {};
                const m = c.minute || 0;
                const here = cellAt(conf[c.day], c.hour, m);
                if (here && here.tags !== undefined) {
                    clearChainAt(conf, c.day, c.hour, m);
                }
                setCellAt(conf[c.day], c.hour, m, { event: ev });
            }
        } else {
            // tag mode
            const slotTags = collectTagValues();
            const primary = slotTags[0] || '';
            const sequence = document.getElementById('cell-sequence-input').value.trim();
            if (!primary) {
                showModalError('At least one tag is required. Switch to Empty if you want to clear the slot.');
                return;
            }
            // Reject unknown tags / sequences — must match a library show,
            // a defined genre, or an existing sequence. Drag/cursor-paint
            // already only uses known tags; this catches free-text drift
            // (deleted genres, typos, etc).
            const tags = knownTagSet();
            const bad = [];
            slotTags.forEach((t, i) => {
                if (!tags.has(t)) bad.push(`tag ${i + 1} "${t}"`);
            });
            if (bad.length) {
                showModalError(`Unknown ${bad.join(', ')}. Use a tag from the sidebar (a library show or a defined genre) or define one first.`);
                return;
            }
            clearModalError();

            // Sequence-conflict warning. If the user is setting (sequence, primary)
            // and that pair is already in use elsewhere on this channel, warn
            // before save — they share the same advance pointer in the DB.
            if (sequence && !seqWarningAcked) {
                const conflicts = findSequenceConflicts(sequence, primary);
                if (conflicts.length) {
                    const where = conflicts.slice(0, 4).map(c => `${DAY_SHORT[c.day]} ${fmtHour12(c.hour)}`).join(', ');
                    const more = conflicts.length > 4 ? `, +${conflicts.length - 4} more` : '';
                    showModalWarning(
                        `<div style="margin-bottom:0.4em;"><strong>⚠ Sequence "${escapeHtml(sequence)}" is already linked to "${escapeHtml(primary)}" in ${conflicts.length} other slot${conflicts.length > 1 ? 's' : ''}</strong> (${escapeHtml(where)}${escapeHtml(more)}).</div>`
                        + `<div style="margin-bottom:0.5em;font-size:0.85em;">Saving will make all of them advance together (they share the same DB pointer). If that's intentional, click Apply again to confirm.</div>`
                    );
                    seqWarningAcked = true;
                    return;
                }
            }
            clearModalWarning();

            // §17 / 11C.4: validate the multi-cell chain placement
            // before mutating, so we can refuse cleanly if the
            // operator picked a tag whose span would conflict with
            // adjacent occupied cells.
            const nCells = chainCellsForTag(primary, tagDurationsByTag);
            const conflicts = [];
            for (const c of pendingEditCells) {
                if (!conf[c.day]) conf[c.day] = {};
                const m = c.minute || 0;
                const placement = checkChainPlacement(conf, c.day, c.hour, m, nCells);
                if (!placement.ok) conflicts.push({ ...c, minute: m, reason: placement.reason });
            }
            if (conflicts.length) {
                const first = conflicts[0];
                showModalError(
                    `Can't fit ${primary} (${tagDurationsByTag[primary] || 30}m) at ${first.day} ${String(first.hour).padStart(2,'0')}:${String(first.minute).padStart(2,'0')} — ${first.reason}.`
                );
                return;
            }

            pushUndo();
            // Build the head value once — the per-cell write copies
            // it verbatim. Continuation cells get { event: 'continued' }
            // via writeChainAtCell.
            //
            // §17: head.tags is always a single string. The legacy
            // multi-tag-array shape (head.tags = ['X','Y']) is gone
            // — that was V1's per-sub-slot authoring within an hour
            // and is replaced by cell-keyed authoring where each
            // 30-min cell has its own head.
            const head = { tags: slotTags[0] };
            if (sequence) head.sequence = sequence;

            const stringFields = {
                sequence_start:    'cell-sequence-start',
                sequence_end:      'cell-sequence-end',
                start_bump:        'cell-start-bump',
                end_bump:          'cell-end-bump',
                bump_dir:          'cell-bump-dir',
                commercial_dir:    'cell-commercial-dir',
                break_strategy:    'cell-break-strategy',
            };
            const numericKeys = new Set(['sequence_start','sequence_end']);
            for (const [key, id] of Object.entries(stringFields)) {
                const el = document.getElementById(id);
                const raw = ((el && el.value) || '').trim();
                if (!raw) continue;
                if (numericKeys.has(key)) {
                    const n = parseFloat(raw);
                    if (!isNaN(n)) head[key] = n;
                } else {
                    head[key] = raw;
                }
            }

            const mChance = (document.getElementById('cell-marathon-chance').value || '').trim();
            const mCount  = (document.getElementById('cell-marathon-count').value  || '').trim();
            if (mChance || mCount) {
                const m = {};
                const ch = parseFloat(mChance);
                const co = parseInt(mCount, 10);
                if (!isNaN(ch)) m.chance = ch;
                if (!isNaN(co)) m.count  = co;
                if (Object.keys(m).length) head.marathon = m;
            }

            const scramble = (document.getElementById('cell-scramble').value || '').trim();
            if (scramble === 'false') head.video_scramble_fx = false;
            else if (scramble) head.video_scramble_fx = scramble;

            for (const c of pendingEditCells) {
                if (!conf[c.day]) conf[c.day] = {};
                const m = c.minute || 0;
                // Clear any chain we're replacing first (Q: do we
                // have to? checkChainPlacement above passed, so the
                // owner — if any — was deemed clearable.)
                const placement = checkChainPlacement(conf, c.day, c.hour, m, nCells);
                if (placement.owner) {
                    clearChainAt(conf, placement.owner.day,
                                 placement.owner.hour, placement.owner.minute);
                } else {
                    const here = cellAt(conf[c.day], c.hour, m);
                    if (here) setCellAt(conf[c.day], c.hour, m, undefined);
                }
                writeChainAtCell(conf, c.day, c.hour, m,
                                 JSON.parse(JSON.stringify(head)),
                                 nCells);
            }
        }
        renderWeekGrid();
        setSelection(pendingEditCells);
        closeCellEditModal();
        setDirty(true);
    }

    // ----------------------------------------------------------
    // Public API
    // ----------------------------------------------------------

    async function load(name) {
        stationName = name;
        workingConfig = null;
        availableTags = new Set();
        availableSequences = new Set();
        genresData = {};
        genreColorByTag = {};
        chipColorByTag = {};
        genreOfTag = {};
        selectedCells = [];
        anchorCell = null;
        pendingEditCells = [];
        armedTag = null;
        armedSeq = null;
        undoStack = [];
        redoStack = [];
        copiedSlot = null;
        copiedDay  = null;

        // RESET non-standard layout state. If the previous station
        // selection was playlist (or any non-standard type), the
        // week-grid div was filled with a placeholder message and
        // the editor shell got the .non-standard class (which hides
        // the SHOWS sidebar via CSS). Without this reset, switching
        // back to a standard station leaves the page in the broken
        // non-standard state — 2026-05-04. Strip the class
        // and clear the grid container; renderWeekGrid below
        // rebuilds the table inside.
        const _shell = document.getElementById('schedule-editor-shell');
        if (_shell) _shell.classList.remove('non-standard');
        const _wrap = document.getElementById('week-grid');
        if (_wrap) _wrap.innerHTML = '';

        // Phase 11D: parallelize all 6 backend fetches. Was 4.2s
        // serial; now bounded by max(catalogs, sequences) ≈ 1.9s.
        // catalogs+sequences depend on stationName but are
        // independent of each other and of stations/{name},
        // tags/metadata, library/shows, system/genres.
        const api = window.krevonApi;
        const enc = encodeURIComponent(name);
        const [
            stationRes, tagDurRes, libShowsRes,
            catRes, seqRes, genresRes, tagsRes,
        ] = await Promise.all([
            api.get(`stations/${enc}`).catch(e => ({ __err: e })),
            api.get('tags/metadata').catch(e => ({ __err: e })),
            api.get('library/shows?category=shows').catch(e => ({ __err: e })),
            api.get(`catalogs/${enc}`).catch(e => ({ __err: e })),
            api.get(`sequences/${enc}`).catch(e => ({ __err: e })),
            api.get('system/genres').catch(e => ({ __err: e })),
            // Phase 3.5 followup — global_tags UUIDs end up in
            // day_block cells (post --commit-phase35). The sidebar
            // chip render needs to resolve those UUIDs to friendly
            // names so operators don't see raw 8-4-4-4-12 hex
            // strings in the SHOWS list.
            api.get('tags').catch(e => ({ __err: e })),
        ]);

        // Build the UUID → name map. Used by renderChipHtml + any
        // other render path that needs to display a tag value
        // operator-side. Keys are stored without normalization
        // (lowercase by convention from /tags); lookups should also
        // pass the original string. _isUuid below is the gate.
        //
        // Same pass: extract the custom-tags list (is_genre=false +
        // is_system=false) for the new TAGS sidebar section.
        // System-generated tags (per-show auto-tags from the library
        // scanner) are excluded — they'd flood the list with one
        // entry per library_shows row, but the SHOWS section already
        // covers those.
        tagNameByUuid = {};
        customTagsList = [];
        if (tagsRes && !tagsRes.__err) {
            for (const t of (tagsRes.tags || [])) {
                if (t && t.id && t.name) {
                    tagNameByUuid[t.id] = t.name;
                    if (!t.is_genre && !t.is_system) {
                        customTagsList.push(t);
                    }
                }
            }
            customTagsList.sort((a, b) =>
                (a.name || '').localeCompare(
                    b.name || '',
                    undefined, { sensitivity: 'base' },
                )
            );
        }

        if (stationRes.__err) {
            const wrap = document.getElementById('week-grid');
            const e = stationRes.__err;
            if (wrap) wrap.innerHTML = `<div style="padding:1em; color:#ff7b72;">Failed to load station: ${escapeHtml(e.message || e)}</div>`;
            return;
        }
        workingConfig = stationRes.station_config;

        // tagDurations: build the lookup from tags/metadata. The
        // /tags/metadata endpoint returns rows keyed by tag NAME
        // (legacy). Day_block cells post-Phase-3.5 store global_tag
        // UUIDs — so a straight name-keyed map fails every lookup
        // from a fresh drop (chip.dataset.tag is a UUID).
        //
        // Solution: dual-key. First populate by name, then mirror
        // each row to its UUID via tagNameByUuid (built above from
        // /tags). chainCellsForTag + the renderer's span badge both
        // hit this map and now resolve correctly for UUID drops.
        tagDurationsByTag = (() => {
            const out = {};
            if (tagDurRes.__err) return out;
            const items = (tagDurRes && (tagDurRes.tags || tagDurRes.items)) || [];
            for (const it of items) {
                const t = it && it.tag;
                const nd = it && it.normal_duration_minutes;
                if (t && typeof nd === 'number' && nd > 0) out[t] = nd;
            }
            // Mirror name → UUID using the uuid map built earlier in
            // this load() pass. Walk uuid map (not duration map) so
            // the loop is O(n_tags) regardless of metadata coverage.
            for (const [uuid, name] of Object.entries(tagNameByUuid)) {
                if (out[name] && !out[uuid]) {
                    out[uuid] = out[name];
                }
            }
            return out;
        })();

        // Phase 11C.1 / §17: normalize incoming station_conf into
        // cell-keyed shape (no-op for migrated stations).
        if (workingConfig && workingConfig.station_conf) {
            workingConfig.station_conf = normalizeToCellKeyed(
                workingConfig.station_conf, tagDurationsByTag,
            );
        }

        const conf = workingConfig && workingConfig.station_conf;
        const networkType = (conf && conf.network_type) || 'standard';
        if (networkType !== 'standard') {
            const wrap = document.getElementById('week-grid');
            const playlistHint = networkType === 'playlist'
                ? '<br><br>Playlist channels rotate automatically — no schedule grid to edit. Configure the folder + bumps in <a href="/static/stations.html" style="color:var(--p-accent);">Channel config</a>.'
                : ' Edit via Stations → JSON.';
            if (wrap) wrap.innerHTML = `<div style="padding:1em; color:#8b949e;">Visual schedule editor only supports standard stations (this is "${escapeHtml(networkType)}").${playlistHint}</div>`;
            const sb = document.getElementById('schedule-editor-shell');
            if (sb) sb.classList.add('non-standard');
            return;
        }

        // Process tags + sequences from already-fetched responses.
        _applyTagsAndSequencesResponses(libShowsRes, catRes, seqRes);
        // Process genres + build chipColorByTag / genreColorByTag.
        _applyGenresResponse(genresRes);

        populateDatalists();
        renderSidebar();
        renderWeekGrid();
        setDirty(false);
    }

    async function save() {
        if (!stationName || !workingConfig) return;
        // Disable the save button during the in-flight request — without
        // this, a double-click sends two PUTs + two sequence scans.
        // setDirty(false) at the end re-enables it via its normal path.
        const btn = document.getElementById('schedule-save-btn');
        if (btn && btn.disabled) return;  // already in flight
        if (btn) { btn.disabled = true; btn.textContent = 'Saving…'; }
        try {
            await window.krevonApi.put(`stations/${encodeURIComponent(stationName)}`, workingConfig);
            setDirty(false);
            const note = document.getElementById('schedule-save-note');
            if (note) {
                note.textContent = 'Saved. To regenerate the on-air schedule, use the Generate / Wipe Schedule buttons above.';
                note.style.color = '#7ee787';
                setTimeout(() => { if (note) note.textContent = ''; }, 5000);
            }
            // Materialize any new (sequence_name, tag) pairings into the
            // named_sequence DB so they show up in the Sequence Manager
            // immediately. Idempotent — existing sequences are not modified.
            // Fire-and-log on failure; save success isn't blocked by this.
            try {
                await window.krevonApi.post(`sequences/${encodeURIComponent(stationName)}/scan`, {});
            } catch (scanErr) {
                console.warn('Sequence scan after save failed (non-fatal):', scanErr);
            }
        } catch (e) {
            const note = document.getElementById('schedule-save-note');
            if (note) {
                note.textContent = `Save failed: ${e.detail || e.message || e}`;
                note.style.color = '#ff7b72';
            }
            // Re-enable the button on failure (setDirty(false) on
            // success path already handled the success case).
            if (btn) { btn.disabled = false; btn.textContent = 'Save Schedule'; }
        }
    }

    function getWorkingConfig() { return workingConfig; }
    function isDirtyFlag() { return isDirty; }

    // Keyboard shortcuts (only when not typing in an input)
    // Unsaved-changes guard — without this, a misclicked nav link
    // silently discards whatever the user painted into the week grid.
    // Only fires when the editor is actually dirty; station switches +
    // save ack + Cancel Changes all clear isDirty first.
    window.addEventListener('beforeunload', (e) => {
        if (isDirty) {
            e.preventDefault();
            // Older browsers need returnValue set explicitly to show
            // the prompt. Newer ones ignore the string but require
            // preventDefault() + some returnValue.
            e.returnValue = '';
            return '';
        }
    });

    document.addEventListener('keydown', (e) => {
        const tag = (e.target && e.target.tagName) || '';
        if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT') return;
        const modal = document.getElementById('cell-edit-modal');
        const modalOpen = modal && modal.classList.contains('visible');
        // Only fire undo/redo when this editor is on-screen (workingConfig
        // is loaded). Don't steal Cmd+Z from other pages or browser.
        const editorActive = !!workingConfig;
        const cmd = e.metaKey || e.ctrlKey;
        if (editorActive && cmd && (e.key === 'z' || e.key === 'Z') && !e.shiftKey) {
            e.preventDefault();
            undo();
            return;
        }
        if (editorActive && cmd && ((e.key === 'z' || e.key === 'Z') && e.shiftKey || e.key === 'y' || e.key === 'Y')) {
            e.preventDefault();
            redo();
            return;
        }
        // §17/Phase 11D: keyboard cell ops on the active selection.
        // Skip if a modal is open — modal owns the keyboard then.
        if (editorActive && !modalOpen && cmd && (e.key === 'c' || e.key === 'C')) {
            if (selectedCells.length === 1) {
                e.preventDefault();
                copySelectedCell();
                return;
            }
        }
        if (editorActive && !modalOpen && cmd && (e.key === 'v' || e.key === 'V')) {
            if (selectedCells.length >= 1) {
                e.preventDefault();
                pasteAtSelection();
                return;
            }
        }
        if (editorActive && !modalOpen && (e.key === 'Backspace' || e.key === 'Delete')) {
            if (selectedCells.length >= 1) {
                e.preventDefault();
                deleteAtSelection();
                return;
            }
        }
        if (editorActive && !modalOpen && selectedCells.length >= 1 &&
            (e.key === 'ArrowUp' || e.key === 'ArrowDown' ||
             e.key === 'ArrowLeft' || e.key === 'ArrowRight')) {
            e.preventDefault();
            const dDay = e.key === 'ArrowLeft' ? -1
                       : e.key === 'ArrowRight' ? 1 : 0;
            const dCell = e.key === 'ArrowUp' ? -1
                        : e.key === 'ArrowDown' ? 1 : 0;
            moveSelectionByArrow(dDay, dCell);
            return;
        }
        if (e.key === 'Enter' && selectedCells.length >= 1 && !modalOpen) {
            e.preventDefault();
            if (selectedCells.length === 1) {
                openCellEditModal(selectedCells.slice());
            } else {
                editCurrentSelection();
            }
        } else if (e.key === 'Escape') {
            if (modalOpen) closeCellEditModal();
            else if (armedTag || armedSeq) clearArmed();
            else clearSelection();
        }
    });

    // Wire mode pill + clear button on first init (idempotent — only
    // attaches if the buttons are present and not already wired).
    function wireModalControls() {
        document.querySelectorAll('#cell-edit-modal .mode-btn').forEach(b => {
            if (b.dataset.wired === '1') return;
            b.dataset.wired = '1';
            b.addEventListener('click', () => setModalMode(b.getAttribute('data-mode')));
        });
        const clearBtn = document.getElementById('cell-clear-btn');
        if (clearBtn && clearBtn.dataset.wired !== '1') {
            clearBtn.dataset.wired = '1';
            clearBtn.addEventListener('click', clearSlotsAndClose);
        }
        // Validate live on sequence input. Tag selects are dynamic
        // (count depends on schedule_increment) so they're wired with
        // delegated listeners on #cell-tag-fields below.
        ['cell-sequence-input'].forEach(id => {
            const el = document.getElementById(id);
            if (!el || el.dataset.validateWired === '1') return;
            el.dataset.validateWired = '1';
            el.addEventListener('input', () => {
                validateLive();
                clearModalError();
                // Reset the seq-conflict ack — if the user CHANGES
                // the (sequence, primary tag) pair after acknowledging
                // a previous conflict, the next Apply should re-warn
                // about whatever the new pair conflicts with.
                seqWarningAcked = false;
                clearModalWarning();
            });
            el.addEventListener('change', validateLive);
        });

        // §17: Slot length dropdown removed (cells are 30-min fixed).
        // The previous handler re-rendered tag selects on increment
        // change; no longer needed.

        // Delegated listeners on tag fields (they're dynamically rendered
        // so we can't bind per-element in advance).
        const tagsWrap = document.getElementById('cell-tag-fields');
        if (tagsWrap && tagsWrap.dataset.wired !== '1') {
            tagsWrap.dataset.wired = '1';
            const handler = () => {
                validateLive();
                clearModalError();
                seqWarningAcked = false;
                clearModalWarning();
            };
            tagsWrap.addEventListener('input', handler);
            tagsWrap.addEventListener('change', handler);
        }
    }
    document.addEventListener('DOMContentLoaded', wireModalControls);
    // Also try once after a tick in case markup arrives later
    setTimeout(wireModalControls, 0);

    // §17/Phase 11D: splitter drag — operator picks Shows/Sequences
    // ratio. Persisted in localStorage so the choice is remembered.
    function initSidebarSplitter() {
        const splitter = document.getElementById('sidebar-splitter');
        const sidebar = document.getElementById('schedule-sidebar');
        const sequences = document.getElementById('sidebar-sequences');
        if (!splitter || !sidebar || !sequences) return false;
        if (splitter.dataset.wired === '1') return true;
        splitter.dataset.wired = '1';
        // Restore saved ratio.
        try {
            const saved = localStorage.getItem('krevon.schedule.seqHeightPx');
            if (saved) sidebar.style.setProperty('--seq-height', saved + 'px');
        } catch (_) {}
        let dragging = false;
        let startY = 0;
        let startSeqHeight = 0;
        function onMove(e) {
            if (!dragging) return;
            const dy = e.clientY - startY;
            // Dragging DOWN shrinks sequences (less height); UP grows.
            let newHeight = Math.max(60, Math.min(800, startSeqHeight - dy));
            sidebar.style.setProperty('--seq-height', newHeight + 'px');
        }
        function onUp() {
            if (!dragging) return;
            dragging = false;
            splitter.classList.remove('dragging');
            document.body.style.userSelect = '';
            document.removeEventListener('mousemove', onMove);
            document.removeEventListener('mouseup', onUp);
            try {
                const cur = sequences.getBoundingClientRect().height;
                localStorage.setItem('krevon.schedule.seqHeightPx', String(Math.round(cur)));
            } catch (_) {}
        }
        splitter.addEventListener('mousedown', (e) => {
            dragging = true;
            startY = e.clientY;
            startSeqHeight = sequences.getBoundingClientRect().height;
            splitter.classList.add('dragging');
            document.body.style.userSelect = 'none';
            document.addEventListener('mousemove', onMove);
            document.addEventListener('mouseup', onUp);
            e.preventDefault();
        });
        return true;
    }
    // Schedule.html does `document.body.innerHTML = createPageLayout(...)`
    // at its own DOMContentLoaded, which destroys any element our
    // script wired earlier. Poll briefly until the splitter exists,
    // then init. Bounded — gives up after 5s if the page never
    // renders the editor shell (non-Schedule page or error state).
    function _tryInitSplitter(attemptsLeft) {
        if (initSidebarSplitter()) return; // wired or fully no-op
        if (attemptsLeft <= 0) return;
        setTimeout(() => _tryInitSplitter(attemptsLeft - 1), 100);
    }
    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', () => _tryInitSplitter(50));
    } else {
        _tryInitSplitter(50);
    }

    window.ScheduleEditor = {
        load, save, getWorkingConfig, isDirty: isDirtyFlag,
        clearSelection, editCurrentSelection,
        applyCellEdit,
        closeCellEditModal,
        clearAll,
        discardChanges,
        undo, redo,
        // legacy export so older code that still calls applyQuickAction
        // doesn't break (now no-op; the modal carries Sign-Off directly)
        applyQuickAction: function () {},
        clearCellPopupInputs: clearModalInputs,
    };
})();

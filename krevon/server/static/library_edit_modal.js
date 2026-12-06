/* ============================================================
 * library_edit_modal.js — shared metadata edit modal
 *
 * Drop into any page that wants to edit a library_entries row
 * (universal library — TV episodes, movies, specials, commercials,
 * bumps). Same UX everywhere: title/desc/poster + per-category
 * sections + TMDB refetch + custom poster/still uploads.
 *
 * Usage:
 *   <script src="/static/library_edit_modal.js"></script>
 *   ...
 *   window.libmd.installModal({
 *       onSaved:   (updatedRow) => { ... },   // optional
 *       onCleared: (realpath) => { ... },     // optional
 *       onClosed:  () => { ... },             // optional
 *       getBanner: () => document.getElementById('mybanner'),  // optional override
 *   });
 *   window.libmd.openRow(row, { backUrl: '/static/foo.html?...' });
 *
 * Public API:
 *   installModal(opts)  inject markup + CSS, store callbacks
 *   openRow(row, opts?) open the modal for a row object
 *   openByRealpath(realpath, opts?)  fetch the row then open
 *   closeModal()
 *
 * (Plus all the button-onclick targets the modal markup uses:
 *  save, clearMetadata, refetchMovie, refetchTv, applyTmdbResult,
 *  uploadPoster, deletePoster, uploadSeasonPoster, deleteSeasonPoster,
 *  uploadEpisodeStill, deleteEpisodeStill — all on window.libmd.)
 *
 * Extracted from library_metadata.html 2026-04-23 so the TV Shows
 * page (and future Movies/Specials pages) can edit episodes inline
 * without bouncing the user away. Long-term goal: retire
 * library_metadata.html once all categories have a dedicated page.
 * ============================================================ */

(function () {
    if (window.libmd && window.libmd._installed) return; // idempotent

    let installed = false;
    let currentRow = null;
    let callbacks = {
        onSaved: null,
        onCleared: null,
        onClosed: null,
        getBanner: null,
    };

    // -----------------------------------------------------------
    // Helpers
    // -----------------------------------------------------------

    function escHtml(s) {
        if (s === null || s === undefined) return '';
        return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }

    // Track banner-clear timeouts so closeModal can cancel them —
    // otherwise a setTimeout fired after the modal closed would
    // write to an element that's been hidden or reopened for a
    // different row, flashing stale messages.
    let _bannerTimeoutId = null;

    function setBanner(msg, kind) {
        // Preferred path: delegate to the shared common.js helper so
        // the modal's banners use the same .p-alert visual style as
        // every other admin-page banner. The host page may still
        // supply a custom getBanner callback for a non-standard host
        // element, in which case we render to that directly.
        if (_bannerTimeoutId) { clearTimeout(_bannerTimeoutId); _bannerTimeoutId = null; }
        let b = null;
        if (callbacks.getBanner) {
            try { b = callbacks.getBanner(); } catch (_) {}
        }
        if (b && b.id !== 'banner') {
            // Custom host banner element — render directly so the
            // host's existing styling wins (legacy compat).
            b.textContent = msg;
            b.className = `libmd-banner ${kind || 'info'}`;
            b.style.display = msg ? 'block' : 'none';
            if (msg) _bannerTimeoutId = setTimeout(() => {
                _bannerTimeoutId = null;
                b.style.display = 'none';
            }, 5000);
            return;
        }
        // Standard path: use the shared helper, which auto-injects a
        // host element if needed and styles via .p-alert*.
        if (window.krevonCommon && window.krevonCommon.showBanner) {
            window.krevonCommon.showBanner(msg, kind || 'info');
            return;
        }
        // Fallback for very old contexts where common.js hasn't loaded
        // yet — write the in-modal error pill.
        const errEl = document.getElementById('modal-error');
        if (errEl) {
            errEl.style.color = (kind === 'error') ? '' : '#6fdb6f';
            errEl.textContent = msg;
            if (kind !== 'error') _bannerTimeoutId = setTimeout(() => {
                _bannerTimeoutId = null;
                errEl.textContent = '';
                errEl.style.color = '';
            }, 4000);
        }
    }

    function resolveSource(row) {
        if (row.metadata_source) {
            const s = String(row.metadata_source).toLowerCase();
            if (s === 'manual') return 'manual';
            if (s === 'tmdb' || s === 'enricher') return 'tmdb';
            if (s === 'nfo') return 'nfo';
            return s;
        }
        if (row.tmdb_show_id || row.episode_title) return 'tmdb';
        if (row.description) return 'tmdb';
        return 'filename';
    }

    function isTvCategory(cat) { return cat === 'shows'; }
    function isMovieCategory(cat) {
        return cat === 'movies' || cat === 'specials';
    }
    function isGameCategory(cat) { return cat === 'games'; }

    // TMDB movie genre names (mirrors krevon/tmdb_genres.MOVIE_GENRES —
    // keep in sync). Rendered as a checklist in the movie section so an
    // operator can correct what the genre backfill agent assigned.
    const MOVIE_GENRE_OPTIONS = [
        'Action', 'Adventure', 'Animation', 'Comedy', 'Crime',
        'Documentary', 'Drama', 'Family', 'Fantasy', 'History',
        'Horror', 'Music', 'Mystery', 'Romance', 'Science Fiction',
        'TV Movie', 'Thriller', 'War', 'Western',
    ];

    // Render the genre checklist + tick the boxes matching the row's
    // current genres (a JSON array string in the `genres` column).
    function renderGenreChecklist(row) {
        const wrap = document.getElementById('f-genres');
        if (!wrap) return;
        let current = [];
        try {
            const g = row && row.genres;
            current = Array.isArray(g) ? g : (g ? JSON.parse(g) : []);
        } catch (_) { current = []; }
        const set = new Set((current || []).map(String));
        // Canonical portal toggle-switch (.toggle-switch/.toggle-slider
        // in portal.css) rather than a bare checkbox. Each cell is a
        // grid item so long labels ("Science Fiction") wrap within the
        // cell instead of shoving the switch around.
        wrap.innerHTML = MOVIE_GENRE_OPTIONS.map(name => {
            const checked = set.has(name) ? ' checked' : '';
            const id = 'genre-' + name.replace(/[^a-z0-9]+/gi, '-').toLowerCase();
            return `<label for="${id}" style="display:flex; align-items:center; gap:0.55em; font-weight:normal; cursor:pointer; min-width:0;">`
                 + `<span class="toggle-switch"><input type="checkbox" id="${id}" value="${escHtml(name)}" class="f-genre-cb"${checked}><span class="toggle-slider"></span></span>`
                 + `<span style="overflow:hidden; text-overflow:ellipsis;">${escHtml(name)}</span></label>`;
        }).join('');
    }

    // Collect the checked genre names → array (for the JSON column).
    function collectGenres() {
        return Array.from(document.querySelectorAll('#f-genres .f-genre-cb:checked'))
                    .map(cb => cb.value);
    }

    // -----------------------------------------------------------
    // Install — inject CSS + modal markup the first time anyone
    // calls installModal().
    // -----------------------------------------------------------

    const MODAL_CSS = `
        .libmd-modal {
            display: none;
            position: fixed; top: 0; left: 0; right: 0; bottom: 0;
            background: rgba(0,0,0,0.65);
            z-index: 1000; align-items: flex-start; justify-content: center;
            overflow-y: auto; padding: 4em 1em 4em;
        }
        .libmd-modal.visible { display: flex; }
        .libmd-modal-card {
            background: #161b22; border: 1px solid #30363d;
            border-radius: 6px; max-width: 760px; width: 100%;
            padding: 1.4em 1.5em;
        }
        .libmd-modal-card h3 { margin-top: 0; }
        .libmd-modal .file-line {
            color: #8b949e; font-size: 0.8em; word-break: break-all;
            margin-bottom: 0.3em; font-family: ui-monospace, monospace;
        }
        .libmd-modal .source-line {
            color: #8b949e; font-size: 0.82em; margin-bottom: 1em;
        }
        .libmd-modal .field { margin-bottom: 0.7em; }
        .libmd-modal .field label {
            display: block; color: #8b949e; font-size: 0.82em; margin-bottom: 3px;
        }
        .libmd-modal .field input,
        .libmd-modal .field textarea {
            background: #0d1117; color: #c9d1d9; border: 1px solid #30363d;
            border-radius: 4px; padding: 0.45em 0.6em; font-size: 0.95em;
            width: 100%; box-sizing: border-box; font-family: inherit;
        }
        .libmd-modal .field textarea { min-height: 5em; resize: vertical; }
        .libmd-modal .field-row { display: flex; gap: 0.7em; }
        .libmd-modal .field-row .field { flex: 1; }
        .libmd-modal details.advanced summary {
            color: #8b949e; cursor: pointer; padding: 0.4em 0;
            border-top: 1px dashed #30363d;
            font-size: 0.85em; margin-top: 0.4em;
        }
        .libmd-modal details.advanced summary:hover { color: #c9d1d9; }
        .libmd-modal .refetch-bar {
            display: flex; gap: 0.5em; margin-top: 0.8em;
            padding-top: 0.8em; border-top: 1px solid #30363d;
        }
        .libmd-modal .refetch-bar button {
            background: #21262d; border: 1px solid #30363d; color: #c9d1d9;
            padding: 0.4em 0.9em; font-size: 0.88em;
            border-radius: 4px; cursor: pointer;
        }
        .libmd-modal .refetch-bar button:hover { background: #30363d; }
        .libmd-modal .refetch-bar button.danger { color: #ff6b6b; }
        .libmd-modal .refetch-bar button.danger:hover {
            background: #4a0d11; color: #ff7b72;
        }
        .libmd-modal .modal-actions {
            display: flex; justify-content: flex-end; gap: 0.5em;
            margin-top: 1em; padding-top: 0.8em; border-top: 1px solid #30363d;
        }
        .libmd-modal .modal-actions .libmd-remove {
            margin-right: auto; color: #ff7b72; border-color: #5a2a2a;
        }
        .libmd-modal .libmd-removed {
            display: none; padding: 0.8em 1em; margin-top: 0.8em; border-radius: 6px;
            background: #2a1818; border: 1px solid #5a2a2a; font-size: 0.9em; line-height: 1.5;
        }
        .libmd-modal .libmd-removed.visible { display: block; }
        .libmd-modal .modal-error {
            color: #ff7b72; font-size: 0.88em; min-height: 1.2em; padding-top: 0.4em;
        }
        .libmd-modal .poster-preview {
            width: 110px; height: 165px; object-fit: cover;
            border: 1px solid #30363d; border-radius: 3px; background: #0d1117;
            float: right; margin-left: 1em;
        }
        .libmd-modal .stale-note {
            color: #8b949e; font-size: 0.8em; margin-top: 0.6em;
            font-style: italic;
        }
        .libmd-modal .chip {
            display: inline-block; padding: 0.1em 0.5em; border-radius: 3px;
            font-size: 0.78em; line-height: 1.4; margin: 0 0.3em 0.2em 0;
        }
        .libmd-modal .chip.cat-shows    { background: rgba(88,166,255,0.18); color: #79c0ff; }
        .libmd-modal .chip.cat-movies   { background: rgba(255,143,79,0.20); color: #ff8f4f; }
        .libmd-modal .chip.cat-specials { background: rgba(255,147,87,0.22); color: #ff9357; }
        .libmd-modal .chip.cat-commercials { background: rgba(126,231,135,0.18); color: #7ee787; }
        .libmd-modal .chip.cat-bumps    { background: var(--p-accent-soft); color: var(--p-accent); }
        .libmd-modal .chip.src-tmdb     { background: rgba(126,231,135,0.18); color: #7ee787; }
        .libmd-modal .chip.src-manual   { background: rgba(124,156,255,0.3); color: var(--p-accent); }
        .libmd-modal .chip.src-nfo      { background: rgba(255,147,87,0.3); color: #ff9357; }
        .libmd-modal .chip.src-filename { background: rgba(139,148,158,0.25); color: #c9d1d9; }
        .libmd-modal .chip.src-none     { background: rgba(139,148,158,0.25); color: #c9d1d9; }

        /* macOS-style blue toggle switch (used by the Convert section's
           "Replace original" option). Same look as the global features
           page so the visual vocabulary is consistent. */
        .libmd-modal .libmd-toggle {
            position: relative; display: inline-block;
            width: 42px; height: 24px; flex: 0 0 auto;
        }
        .libmd-modal .libmd-toggle input { display: none; }
        .libmd-modal .libmd-toggle .slider {
            position: absolute; cursor: pointer; inset: 0;
            background: #3a4254;
            border-radius: 24px;
            transition: background 0.15s;
        }
        .libmd-modal .libmd-toggle .slider::before {
            content: ""; position: absolute;
            height: 18px; width: 18px; left: 3px; top: 3px;
            background: #fff; border-radius: 50%;
            transition: transform 0.15s;
            box-shadow: 0 1px 2px rgba(0,0,0,0.4);
        }
        .libmd-modal .libmd-toggle input:checked + .slider { background: #2563eb; }
        .libmd-modal .libmd-toggle input:checked + .slider::before { transform: translateX(18px); }

        /* TMDB results grid (refetch-movie multi-result picker) */
        .tmdb-results-grid {
            display: grid; grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
            gap: 0.6em; margin-top: 0.6em;
            max-height: 320px; overflow-y: auto;
            background: #0d1117; padding: 0.6em; border-radius: 4px;
            border: 1px solid #30363d;
        }
        .tmdb-result-card {
            background: #161b22; border: 1px solid #30363d; border-radius: 4px;
            padding: 0.4em; cursor: pointer; text-align: center;
        }
        .tmdb-result-card:hover { border-color: #58a6ff; }
        .tmdb-result-card img {
            width: 100%; height: 180px; object-fit: cover; border-radius: 3px;
            background: #0d1117; margin-bottom: 0.3em;
        }
        .tmdb-result-card .res-title { font-size: 0.78em; color: #c9d1d9; line-height: 1.2; }
        .tmdb-result-card .res-year  { font-size: 0.72em; color: #8b949e; }
    `;

    const MODAL_HTML = `
        <div id="edit-modal" class="libmd-modal" role="dialog" aria-modal="true">
            <div class="libmd-modal-card">
                <h3 id="modal-title">Edit entry</h3>
                <div id="modal-back-link" style="display:none; margin-bottom:0.4em;">
                    <a id="modal-back-link-anchor" href="#"
                       style="color:#58a6ff; text-decoration:none; font-size:0.88em;">← Back</a>
                </div>
                <div class="file-line" id="modal-file"></div>
                <div class="source-line" id="modal-source"></div>

                <img id="modal-poster" class="poster-preview" style="display:none;" alt="">

                <div class="field">
                    <label for="f-title">Title</label>
                    <input type="text" id="f-title">
                </div>
                <div class="field">
                    <label for="f-tag">Tag (derived from folder; editable)</label>
                    <input type="text" id="f-tag">
                </div>

                <div id="movie-section">
                    <div class="field-row">
                        <div class="field">
                            <label for="f-year">Release year</label>
                            <input type="text" id="f-year" placeholder="YYYY">
                        </div>
                        <div class="field">
                            <label for="f-image">Poster URL <span style="color:#8b949e; font-weight:normal;">(portrait, 2:3)</span></label>
                            <input type="text" id="f-image" placeholder="https://…">
                        </div>
                    </div>
                    <div class="field">
                        <label for="f-desc">Description</label>
                        <textarea id="f-desc"></textarea>
                    </div>
                    <div class="field">
                        <label>Genres <span style="color:#8b949e; font-weight:normal;">(drive the PPV + Movies genre filter)</span></label>
                        <div id="f-genres" style="display:grid; grid-template-columns:repeat(auto-fill, minmax(170px, 1fr)); gap:0.5em 1em; padding:0.3em 0;"></div>
                    </div>
                    <div class="field">
                        <label for="f-backdrop">Backdrop URL <span style="color:#8b949e; font-weight:normal;">(landscape, 16:9 — used by the on-TV guide top panel)</span></label>
                        <input type="text" id="f-backdrop" placeholder="https://image.tmdb.org/t/p/w500/…">
                        <img id="f-backdrop-preview" style="display:none; width:240px; aspect-ratio:16/9; object-fit:cover; margin-top:6px; border:1px solid #30363d; border-radius:3px;">
                    </div>
                    <div class="field">
                        <label>Upload custom backdrop (replaces the URL above)</label>
                        <div style="display:flex; gap:0.5em; align-items:center; flex-wrap:wrap;">
                            <input type="file" id="f-backdrop-file" accept=".jpg,.jpeg,.png"
                                   style="color:#c9d1d9; font-size:0.88em;">
                            <button type="button" class="p-btn p-btn-default p-btn-sm"
                                    onclick="window.libmd.uploadBackdrop()">Upload</button>
                            <button type="button" class="p-btn p-btn-danger p-btn-sm"
                                    onclick="window.libmd.deleteBackdrop()">Remove uploaded backdrop</button>
                        </div>
                        <div style="color:#8b949e; font-size:0.78em; margin-top:0.3em;">
                            JPG / JPEG / PNG, max 10 MB. Stored as <code>{filename}.backdrop.{ext}</code> next to the video; wins over the TMDB backdrop URL above.
                        </div>
                    </div>
                    <div class="field">
                        <label>Upload custom poster (replaces the current one)</label>
                        <div style="display:flex; gap:0.5em; align-items:center; flex-wrap:wrap;">
                            <input type="file" id="f-poster-file" accept=".jpg,.jpeg,.png"
                                   style="color:#c9d1d9; font-size:0.88em;">
                            <button type="button" class="p-btn p-btn-default p-btn-sm"
                                    onclick="window.libmd.uploadPoster()">Upload</button>
                            <button type="button" class="p-btn p-btn-danger p-btn-sm"
                                    onclick="window.libmd.deletePoster()">Remove uploaded poster</button>
                        </div>
                        <div style="color:#8b949e; font-size:0.78em; margin-top:0.3em;">
                            JPG / JPEG / PNG, max 10 MB. Stored next to the video file on disk; wins over the TMDB poster URL above.
                        </div>
                    </div>
                </div>

                <div id="tv-section" style="display:none;">
                    <div class="field">
                        <label for="f-show">Show title</label>
                        <input type="text" id="f-show">
                    </div>
                    <div class="field-row">
                        <div class="field">
                            <label for="f-season">Season</label>
                            <input type="number" id="f-season" min="0">
                        </div>
                        <div class="field">
                            <label for="f-episode">Episode</label>
                            <input type="number" id="f-episode" min="0">
                        </div>
                    </div>
                    <div class="field">
                        <label for="f-eptitle">Episode title</label>
                        <input type="text" id="f-eptitle">
                    </div>
                    <div class="field">
                        <label for="f-epoverview">Episode overview</label>
                        <textarea id="f-epoverview"></textarea>
                    </div>
                    <details class="advanced">
                        <summary>Advanced (TMDB show ID, air date, still path, season poster)</summary>
                        <div class="field">
                            <label for="f-showid">TMDB show ID (find at themoviedb.org/tv/NNNN-name)</label>
                            <input type="number" id="f-showid">
                        </div>
                        <div class="field">
                            <label for="f-airdate">Episode air date</label>
                            <input type="text" id="f-airdate" placeholder="YYYY-MM-DD">
                        </div>
                        <div class="field">
                            <label for="f-still">Episode still path
                                <span style="color:#8b949e; font-weight:normal;">(used by the guide's NowShowing card)</span></label>
                            <input type="text" id="f-still">
                        </div>
                        <div class="field">
                            <label>Upload custom episode still (replaces the TMDB still for this episode only)</label>
                            <div style="display:flex; gap:0.5em; align-items:center; flex-wrap:wrap;">
                                <input type="file" id="f-still-file" accept=".jpg,.jpeg,.png"
                                       style="color:#c9d1d9; font-size:0.88em;">
                                <button type="button" class="p-btn p-btn-default p-btn-sm"
                                        onclick="window.libmd.uploadEpisodeStill()">Upload</button>
                                <button type="button" class="p-btn p-btn-danger p-btn-sm"
                                        onclick="window.libmd.deleteEpisodeStill()">Remove uploaded still</button>
                                <button type="button" class="p-btn p-btn-default p-btn-sm"
                                        title="Grab a representative frame from this episode's video file (ffmpeg). Use when no provider has a still."
                                        onclick="window.libmd.generateEpisodeStill()">Generate from video</button>
                            </div>
                            <div style="color:#8b949e; font-size:0.78em; margin-top:0.3em;">
                                JPG / JPEG / PNG, max 10 MB. Stored at runtime/episode_stills/ keyed by file hash.
                                “Generate from video” pulls a frame from the file itself — 100% coverage for shows no provider has stills for.
                            </div>
                        </div>
                        <div class="field">
                            <label for="f-season-poster">Season poster URL
                                <span style="color:#8b949e; font-weight:normal;">(auto-populated by enrichment; one per show season)</span></label>
                            <input type="text" id="f-season-poster" placeholder="https://image.tmdb.org/t/p/w500/…">
                            <img id="f-season-poster-preview" style="display:none; width:90px; height:135px; object-fit:cover; margin-top:6px; border:1px solid #30363d; border-radius:3px;">
                        </div>
                        <div class="field">
                            <label>Upload custom season poster (replaces TMDB across all episodes in this season)</label>
                            <div style="display:flex; gap:0.5em; align-items:center; flex-wrap:wrap;">
                                <input type="file" id="f-season-poster-file" accept=".jpg,.jpeg,.png"
                                       style="color:#c9d1d9; font-size:0.88em;">
                                <button type="button" class="p-btn p-btn-default p-btn-sm"
                                        onclick="window.libmd.uploadSeasonPoster()">Upload</button>
                                <button type="button" class="p-btn p-btn-danger p-btn-sm"
                                        onclick="window.libmd.deleteSeasonPoster()">Remove uploaded season poster</button>
                            </div>
                            <div style="color:#8b949e; font-size:0.78em; margin-top:0.3em;">
                                JPG / JPEG / PNG, max 10 MB. Stored once at runtime/season_posters/ and referenced by every episode in this season.
                            </div>
                        </div>
                    </details>
                </div>

                <!-- Game-specific section. Visible when category=games.
                     System is read-only (derived from path on scan).
                     IGDB game ID is editable so admin can paste a
                     specific id when search returns the wrong title. -->
                <div id="game-section" style="display:none; border-top: 1px solid var(--p-border); padding-top: 0.9em; margin-top: 0.6em;">
                    <div class="field">
                        <label>System</label>
                        <input type="text" id="f-game-system" disabled
                               style="opacity:0.7; cursor:not-allowed;">
                    </div>
                    <div class="field">
                        <label for="f-igdb-game-id">IGDB game ID
                            (find at igdb.com/games/&lt;slug&gt; — number after the slug, or paste a known id)</label>
                        <input type="number" id="f-igdb-game-id">
                    </div>
                    <div class="field">
                        <label for="f-igdb-search-override">Re-search query (optional)
                            — overrides the title field for the next IGDB lookup, lets you
                            search "Mike Tyson Punch-Out" without renaming your library entry</label>
                        <input type="text" id="f-igdb-search-override"
                               placeholder="leave blank to use the title field">
                    </div>
                </div>

                <div class="refetch-bar">
                    <button type="button" id="btn-refetch-movie" onclick="window.libmd.refetchMovie(this)">
                        Re-fetch from TMDB (movie)
                    </button>
                    <button type="button" id="btn-refetch-tv" onclick="window.libmd.refetchTv(this)" style="display:none;">
                        Re-fetch from TMDB (episode)
                    </button>
                    <button type="button" id="btn-refetch-igdb" onclick="window.libmd.refetchIgdb(this)" style="display:none;">
                        Re-fetch from IGDB (game)
                    </button>
                    <button type="button" class="danger" onclick="window.libmd.clearMetadata(this)">
                        Reset to scanner-derived
                    </button>
                </div>

                <div id="tmdb-results-wrap" style="display:none; margin-top: 0.6em;"></div>

                <div id="subtitle-section" style="display:none; border-top: 1px solid var(--p-border); padding-top: 0.9em; margin-top: 0.6em;">
                    <h3 style="margin: 0 0 0.4em 0; font-size: 1em;">Subtitles</h3>
                    <div id="subtitle-status" style="font-size:0.85em; margin-bottom:0.5em; color:var(--p-text-muted);">Checking…</div>
                    <div style="display:flex; gap:0.5em; align-items:center; flex-wrap:wrap;">
                        <button type="button" class="p-btn p-btn-default p-btn-sm"
                                title="Fetch subtitles from OpenSubtitles for this file (matched by file hash + id). Saved as a sidecar named to match the video. Skipped if it already has subs unless you force it."
                                onclick="window.libmd.fetchSubtitles(false)">Fetch subtitles</button>
                        <button type="button" class="p-btn p-btn-default p-btn-sm"
                                title="Fetch even though this file already appears to have subtitles (won't overwrite an existing same-name sidecar)."
                                onclick="window.libmd.fetchSubtitles(true)">Force re-fetch</button>
                    </div>
                    <div style="color:#8b949e; font-size:0.78em; margin-top:0.3em;">
                        OpenSubtitles (set up on the API Keys page). Works for movies and episodes. Sidecar is named from the video so it always lines up; skips files that already have a sidecar/embedded sub (use Force to override).<br>Subtitles provided by <a href="https://opensubtitles.com" target="_blank" rel="noopener">OpenSubtitles.com</a>
                    </div>
                </div>

                <div id="chapter-section" style="display:none; border-top: 1px solid var(--p-border); padding-top: 0.9em; margin-top: 0.6em;">
                    <h3 style="margin: 0 0 0.4em 0; font-size: 1em;">Chapter markers</h3>
                    <p style="font-size: 0.85em; color: var(--p-text-muted); margin: 0 0 0.5em 0;">
                        These break points drive commercial placement when this file airs in a schedule.
                        <strong>Intrinsic</strong> chapters are baked into the file at encode time;
                        <strong>derived</strong> are auto-detected by signal analysis;
                        <strong>operator override</strong> means you replaced the intrinsic ones with detected break points.
                    </p>
                    <div id="chapter-status" style="font-size: 0.9em; margin-bottom: 0.5em;"></div>
                    <div id="chapter-points-list" style="font-family: monospace; font-size: 0.85em; max-height: 8em; overflow-y: auto; padding: 0.4em 0.6em; background: var(--p-bg-subtle); border: 1px solid var(--p-border); border-radius: 4px; margin-bottom: 0.5em;"></div>
                    <div>
                        <button type="button" id="btn-chapter-override" class="p-btn p-btn-default p-btn-sm" onclick="window.libmd.chapterOverride()">Override with Derived</button>
                        <button type="button" id="btn-chapter-reset" class="p-btn p-btn-outline p-btn-sm" onclick="window.libmd.chapterReset()" style="margin-left: 0.4em;">Reset to Intrinsic</button>
                        <span id="chapter-busy" style="display:none; margin-left: 0.5em; font-size:0.85em; color:var(--p-text-muted);">Working…</span>
                    </div>
                </div>

                <div id="transcode-section" style="display:none; border-top: 1px solid var(--p-border); padding-top: 0.9em; margin-top: 0.6em;">
                    <h3 style="margin: 0 0 0.4em 0; font-size: 1em;">Convert</h3>
                    <p style="font-size: 0.85em; color: var(--p-text-muted); margin: 0 0 0.5em 0;">
                        Re-encode this file to a streaming-friendly container. Useful when streaming playback stutters
                        (typically old DivX / Xvid AVIs over HTTP).
                        With <strong>"Replace original"</strong> on, the new file inherits this entry's place
                        in the library (same UUID, metadata, tag, chapter markers) and the source is moved to a
                        timestamped quarantine folder.
                    </p>
                    <div id="transcode-status" style="font-size: 0.9em; margin-bottom: 0.5em;"></div>
                    <div class="field-row" style="align-items:end; gap:0.6em;">
                        <div class="field" style="flex:0 0 130px;">
                            <label for="tx-modal-format">Format</label>
                            <select id="tx-modal-format" class="p-input">
                                <option value="mkv" selected>MKV</option>
                                <option value="mp4">MP4</option>
                            </select>
                        </div>
                        <div class="field" style="flex:0 0 200px;">
                            <label for="tx-modal-cpu">CPU usage</label>
                            <select id="tx-modal-cpu" class="p-input" title="Low/Medium/High translates to thread cap + preset; all modes run with nice 19 so the NAS stays responsive.">
                                <option value="low">Low (≈25% peak)</option>
                                <option value="medium" selected>Medium (≈50% peak)</option>
                                <option value="high">High (no cap — fastest)</option>
                            </select>
                        </div>
                        <div class="field" style="flex:1; min-width:200px;">
                            <label class="libmd-toggle-label" style="display:flex; align-items:center; gap:0.6em; cursor:pointer; user-select:none;">
                                <span class="libmd-toggle">
                                    <input type="checkbox" id="tx-modal-swap">
                                    <span class="slider"></span>
                                </span>
                                <span>Replace original after conversion (quarantine source)</span>
                            </label>
                        </div>
                    </div>
                    <div style="margin-top:0.6em;">
                        <button type="button" id="btn-transcode-start" class="p-btn p-btn-primary p-btn-sm"
                                onclick="window.libmd.startTranscode()">Convert this file</button>
                        <span id="transcode-busy" style="display:none; margin-left: 0.5em; font-size:0.85em; color:var(--p-text-muted);">Enqueuing…</span>
                    </div>
                </div>

                <div class="modal-error" id="modal-error"></div>
                <div class="stale-note" id="stale-note"></div>

                <div class="libmd-removed" id="libmd-removed"></div>

                <div class="modal-actions">
                    <button type="button" id="libmd-remove-btn" class="p-btn p-btn-outline libmd-remove"
                            title="Take this file out of the library: it moves to .Trash (with its subtitles and .nfo), leaves its sequences, and upcoming blocks that would play it are re-picked. You can undo it."
                            onclick="window.libmd.removeFromLibrary()">Remove from library…</button>
                    <button type="button" class="p-btn p-btn-outline" onclick="window.libmd.closeModal()">Cancel</button>
                    <button type="button" id="libmd-save-btn" class="p-btn p-btn-primary" onclick="window.libmd.save()">Save</button>
                </div>
            </div>
        </div>
    `;

    function installModal(opts) {
        if (installed) {
            // Re-installing is fine — just update callbacks.
            if (opts) Object.assign(callbacks, opts);
            return;
        }
        if (opts) Object.assign(callbacks, opts);

        // Inject CSS once.
        const style = document.createElement('style');
        style.id = 'libmd-shared-css';
        style.textContent = MODAL_CSS;
        document.head.appendChild(style);

        // Inject markup.
        const div = document.createElement('div');
        div.id = 'libmd-shared-modal-host';
        div.innerHTML = MODAL_HTML;
        document.body.appendChild(div);

        // Wire dismissal — click backdrop + Esc.
        document.getElementById('edit-modal').addEventListener('click', (e) => {
            if (e.target.id === 'edit-modal') closeModal();
        });
        document.addEventListener('keydown', (e) => {
            const m = document.getElementById('edit-modal');
            if (m && m.classList.contains('visible') && e.key === 'Escape') closeModal();
        });

        installed = true;
    }

    // -----------------------------------------------------------
    // Open / close
    // -----------------------------------------------------------

    function openRow(row, opts) {
        if (!installed) {
            console.error('window.libmd.openRow called before installModal');
            return;
        }
        if (!row) return;
        currentRow = row;
        const backUrl = (opts && opts.backUrl) || null;
        const removed = document.getElementById('libmd-removed');
        if (removed) { removed.classList.remove('visible'); removed.innerHTML = ''; }
        const rmBtn = document.getElementById('libmd-remove-btn');
        if (rmBtn) {
            rmBtn.disabled = false;
            // ROMs belong to rental slots — removing them is a Games-page job.
            rmBtn.style.display = isGameCategory(row.category) ? 'none' : '';
        }

        document.getElementById('modal-title').textContent =
            isTvCategory(row.category) ? 'Edit TV episode'
            : isGameCategory(row.category) ? 'Edit game'
            : 'Edit entry';
        document.getElementById('modal-file').textContent = row.path || row.realpath;
        const src = resolveSource(row);
        const fetched = row.metadata_fetched_at || '';
        document.getElementById('modal-source').innerHTML =
            `Source: <span class="chip src-${escHtml(src)}">${escHtml(src.toUpperCase())}</span>`
            + (fetched ? ` · Fetched: ${escHtml(fetched)}` : '')
            + (row.category ? ` · Category: <span class="chip cat-${escHtml(row.category)}">${escHtml(row.category)}</span>` : '');

        document.getElementById('f-title').value = row.title || '';
        document.getElementById('f-tag').value = row.derived_tag || '';

        document.getElementById('f-year').value = row.release_year || '';
        document.getElementById('f-image').value = row.image_url || '';
        document.getElementById('f-desc').value = row.description || '';
        const poster = document.getElementById('modal-poster');
        if (row.image_url) {
            poster.src = row.image_url;
            poster.style.display = 'block';
        } else {
            poster.style.display = 'none';
        }
        // Movie landscape backdrop (16:9). Used by the on-TV guide top
        // panel + anywhere else that wants a hero image instead of the
        // portrait poster.
        document.getElementById('f-backdrop').value = row.movie_backdrop_path || '';
        renderGenreChecklist(row);
        const backdropPreview = document.getElementById('f-backdrop-preview');
        if (row.movie_backdrop_path) {
            backdropPreview.src = row.movie_backdrop_path;
            backdropPreview.style.display = '';
        } else {
            backdropPreview.style.display = 'none';
        }

        document.getElementById('f-show').value = row.show_title || '';
        document.getElementById('f-season').value = row.season_number ?? '';
        document.getElementById('f-episode').value = row.episode_number ?? '';
        document.getElementById('f-eptitle').value = row.episode_title || '';
        document.getElementById('f-epoverview').value = row.episode_overview || '';
        document.getElementById('f-showid').value = row.tmdb_show_id ?? '';
        document.getElementById('f-airdate').value = row.episode_air_date || '';
        document.getElementById('f-still').value = row.episode_still_path || '';
        document.getElementById('f-season-poster').value = row.season_poster_url || '';
        const seasonPreview = document.getElementById('f-season-poster-preview');
        if (row.season_poster_url) {
            seasonPreview.src = row.season_poster_url;
            seasonPreview.style.display = '';
        } else {
            seasonPreview.style.display = 'none';
        }

        // Game-specific fields. System is read-only display; IGDB id
        // is editable so admin can paste a known-good id when search
        // returns the wrong title (or to lock a specific match).
        document.getElementById('f-game-system').value = row.system || '';
        document.getElementById('f-igdb-game-id').value = row.igdb_game_id ?? '';
        // Clear the per-open re-search override so a previous row's
        // override doesn't leak into the next edit.
        const overrideEl = document.getElementById('f-igdb-search-override');
        if (overrideEl) overrideEl.value = '';

        const tv = isTvCategory(row.category);
        const movie = isMovieCategory(row.category);
        const game = isGameCategory(row.category);
        // Toggle category-specific sections. Game category hides BOTH
        // movie + tv sections — those fields aren't relevant to a ROM.
        document.getElementById('movie-section').style.display = (tv || game) ? 'none' : '';
        document.getElementById('tv-section').style.display = tv ? '' : 'none';
        document.getElementById('game-section').style.display = game ? '' : 'none';
        document.getElementById('btn-refetch-movie').style.display = movie ? '' : 'none';
        document.getElementById('btn-refetch-tv').style.display = tv ? '' : 'none';
        document.getElementById('btn-refetch-igdb').style.display = game ? '' : 'none';

        document.getElementById('stale-note').textContent =
            'Tag changes are overwritten on the next library scan unless the file moves on disk. '
            + 'Title/description/poster/TMDB fields are preserved across scans.';

        document.getElementById('modal-error').textContent = '';
        document.getElementById('tmdb-results-wrap').style.display = 'none';
        document.getElementById('tmdb-results-wrap').innerHTML = '';

        const backWrap = document.getElementById('modal-back-link');
        const backA = document.getElementById('modal-back-link-anchor');
        if (backUrl) {
            backA.href = backUrl;
            backA.textContent = backUrl.includes('tv_show_detail.html')
                ? '← Back to TV Show'
                : '← Back';
            backWrap.style.display = '';
        } else {
            backWrap.style.display = 'none';
        }

        // Chapters section: only relevant for shows + movies (the
        // categories the scheduler actually pulls break points for).
        // Hidden for games, music, bumps, commercials.
        const chapterShow = tv || movie;
        document.getElementById('chapter-section').style.display = chapterShow ? '' : 'none';
        // Subtitles: same audience as chapters (movies + episodes).
        // Standalone section so it shows for movies, not just the
        // shows-only #tv-section it used to live in.
        document.getElementById('subtitle-section').style.display = chapterShow ? '' : 'none';
        if (chapterShow) loadSubtitleStatus(row);
        if (chapterShow) {
            loadChaptersForRow(row);
        }

        // Transcode section: shown for any video category (shows +
        // movies). Games / music never need this. Loads the current
        // job state (if any) so the operator sees in-progress jobs.
        const transcodeShow = tv || movie;
        document.getElementById('transcode-section').style.display = transcodeShow ? '' : 'none';
        if (transcodeShow) {
            loadTranscodeStateForRow(row);
        }

        document.getElementById('edit-modal').classList.add('visible');
        setTimeout(() => document.getElementById('f-title').focus(), 30);
    }

    // -----------------------------------------------------------
    // Chapters section — fetch, render, override, reset
    // -----------------------------------------------------------

    async function loadChaptersForRow(row) {
        const status = document.getElementById('chapter-status');
        const list = document.getElementById('chapter-points-list');
        const btnOverride = document.getElementById('btn-chapter-override');
        const btnReset = document.getElementById('btn-chapter-reset');
        status.textContent = 'Loading chapter info…';
        list.innerHTML = '';
        btnOverride.disabled = true;
        btnReset.disabled = true;

        try {
            const r = await fetch(
                '/library/chapters/by-realpath?realpath='
                + encodeURIComponent(row.realpath || row.path),
                {cache: 'no-store'},
            );
            if (!r.ok) throw new Error(`HTTP ${r.status}`);
            const rec = await r.json();
            renderChapterRecord(rec);
        } catch (e) {
            status.innerHTML = `<span style="color:var(--p-danger)">Couldn't load chapter info: ${escHtml(e.message)}</span>`;
        }
        btnOverride.disabled = false;
        btnReset.disabled = false;
    }

    function renderChapterRecord(rec) {
        const status = document.getElementById('chapter-status');
        const list = document.getElementById('chapter-points-list');
        const points = rec.points || [];
        const source = rec.source;

        const sourceLabels = {
            'intrinsic': 'Intrinsic (baked in)',
            'derived': 'Derived (auto-detected)',
            'manual_override': 'Operator override (detected, replacing intrinsic)',
        };
        const sourceLabel = source ? (sourceLabels[source] || source) : 'Not yet scanned';
        const lastUpdated = rec.last_updated ? ` · last updated ${escHtml(rec.last_updated)}` : '';

        if (!points.length) {
            const explainer = source
                ? '(file has no usable chapters — schedule will fall back to live break detection)'
                : '(file is queued for the next chapter-detection pass)';
            status.innerHTML = `<strong>${escHtml(sourceLabel)}</strong>${lastUpdated} ${escHtml(explainer)}`;
            list.innerHTML = '<div style="opacity:0.7;">No break points.</div>';
        } else {
            status.innerHTML = `<strong>${escHtml(sourceLabel)}</strong> · ${points.length} segment${points.length === 1 ? '' : 's'}${lastUpdated}`;
            list.innerHTML = points.map((p, i) => {
                const a = formatTs(p.chapter_start);
                const b = formatTs(p.chapter_end);
                const dur = p.segment_duration ?? ((p.chapter_end ?? 0) - (p.chapter_start ?? 0));
                return `<div>${String(i + 1).padStart(2, '0')}. ${a} → ${b}  <span style="opacity:0.6;">(${formatDur(dur)})</span></div>`;
            }).join('');
        }
    }

    function formatTs(seconds) {
        const s = Math.max(0, Math.round(Number(seconds) || 0));
        const h = Math.floor(s / 3600);
        const m = Math.floor((s % 3600) / 60);
        const sec = s % 60;
        if (h) return `${h}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`;
        return `${m}:${String(sec).padStart(2, '0')}`;
    }
    function formatDur(seconds) {
        const s = Math.max(0, Math.round(Number(seconds) || 0));
        const m = Math.floor(s / 60);
        const sec = s % 60;
        return `${m}m ${String(sec).padStart(2, '0')}s`;
    }

    async function chapterOverride() {
        if (!currentRow) return;
        if (!confirm(
            'Replace this file\'s chapters with auto-detected break points?\n\n'
            + 'This runs signal analysis (black + silence + scene detection) and '
            + 'stores the result as an operator override — future bulk re-detect '
            + 'passes won\'t touch this file.\n\n'
            + 'Hit "Reset to Intrinsic" later if you change your mind.'
        )) return;

        const busy = document.getElementById('chapter-busy');
        const btnOverride = document.getElementById('btn-chapter-override');
        const btnReset = document.getElementById('btn-chapter-reset');
        busy.style.display = '';
        btnOverride.disabled = true;
        btnReset.disabled = true;

        try {
            const r = await fetch('/library/chapters/override', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({realpath: currentRow.realpath || currentRow.path}),
            });
            if (!r.ok) throw new Error(`HTTP ${r.status}`);
            const rec = await r.json();
            renderChapterRecord(rec);
            setBanner(`Override saved: ${(rec.points || []).length} break points detected.`, 'success');
        } catch (e) {
            setBanner(`Override failed: ${e.message}`, 'error');
        }
        busy.style.display = 'none';
        btnOverride.disabled = false;
        btnReset.disabled = false;
    }

    async function chapterReset() {
        if (!currentRow) return;
        if (!confirm(
            'Reset chapters to whatever is baked into the file?\n\n'
            + 'This re-probes the file via ffprobe and overwrites the cached '
            + 'chapter record. Use this to undo a previous override.'
        )) return;

        const busy = document.getElementById('chapter-busy');
        const btnOverride = document.getElementById('btn-chapter-override');
        const btnReset = document.getElementById('btn-chapter-reset');
        busy.style.display = '';
        btnOverride.disabled = true;
        btnReset.disabled = true;

        try {
            const r = await fetch('/library/chapters/reset-intrinsic', {
                method: 'POST',
                headers: {'Content-Type': 'application/json'},
                body: JSON.stringify({realpath: currentRow.realpath || currentRow.path}),
            });
            if (!r.ok) throw new Error(`HTTP ${r.status}`);
            const rec = await r.json();
            renderChapterRecord(rec);
            const n = (rec.points || []).length;
            setBanner(
                n
                    ? `Reset to intrinsic: ${n} chapters from the file.`
                    : 'Reset to intrinsic: file has no baked-in chapters (will fall back to live detection).',
                'success',
            );
        } catch (e) {
            setBanner(`Reset failed: ${e.message}`, 'error');
        }
        busy.style.display = 'none';
        btnOverride.disabled = false;
        btnReset.disabled = false;
    }

    // -----------------------------------------------------------
    // Transcode section — load state, enqueue, refresh
    // -----------------------------------------------------------

    let _transcodePollTimer = null;
    let _transcodeLastRealpath = null;

    async function loadTranscodeStateForRow(row) {
        const status = document.getElementById('transcode-status');
        const btn = document.getElementById('btn-transcode-start');
        status.textContent = '';
        if (!row) return;
        if (_transcodePollTimer) { clearTimeout(_transcodePollTimer); _transcodePollTimer = null; }
        _transcodeLastRealpath = row.realpath || row.path || '';
        await _refreshTranscodeStatus();
    }

    async function _refreshTranscodeStatus() {
        const status = document.getElementById('transcode-status');
        const btn = document.getElementById('btn-transcode-start');
        if (!_transcodeLastRealpath) return;
        try {
            // The list endpoint returns newest-first; look for any
            // job referencing this file. Filter active first; if none,
            // fall back to the most recent terminal job for context.
            const r = await window.krevonApi.get(
                `admin/transcode/jobs?state=queued,running&limit=200`,
            );
            const jobs = (r && r.jobs) || [];
            const match = jobs.find(j => j.src_path === _transcodeLastRealpath);
            if (match) {
                const pct = (match.progress_pct || 0).toFixed(1);
                const label = match.state === 'running'
                    ? `Converting… ${pct}%${match.swap_after_done ? ' (will replace original on success)' : ''}`
                    : `Queued (will run when free)${match.swap_after_done ? ' — replaces original on success' : ''}`;
                status.innerHTML = `<span style="color:#bfe3ff;">${escHtml(label)}</span>`;
                btn.disabled = true;
                _transcodePollTimer = setTimeout(_refreshTranscodeStatus, 3000);
                return;
            }
            // No active job — show most recent terminal job as context, if any
            const all = await window.krevonApi.get('admin/transcode/jobs?limit=50');
            const recent = ((all && all.jobs) || [])
                .filter(j => j.src_path === _transcodeLastRealpath);
            if (recent.length) {
                const last = recent[0];
                if (last.state === 'done') {
                    status.innerHTML = `<span style="color:#b6e8c2;">Last conversion: done at ${escHtml(last.finished_at || '')}.</span>`;
                } else if (last.state === 'failed') {
                    status.innerHTML = `<span style="color:#f0bdbd;">Last conversion: failed — ${escHtml(last.error || '')}</span>`;
                } else {
                    status.innerHTML = `<span style="color:var(--p-text-muted);">Last conversion: ${escHtml(last.state)}.</span>`;
                }
            } else {
                status.textContent = '';
            }
            btn.disabled = false;
        } catch (e) {
            status.textContent = '';
            btn.disabled = false;
        }
    }

    function _cpuPresetToOpts(level) {
        // Translate the simple Low/Medium/High picker into ffmpeg knobs.
        // All three run nice 19 so the NAS yields to other work.
        if (level === 'low')    return { threads: 2, preset: 'slower', nice_level: 19 };
        if (level === 'high')   return { threads: 0, preset: 'medium', nice_level: 0 };
        /* medium */             return { threads: 4, preset: 'medium', nice_level: 19 };
    }

    async function startTranscode() {
        if (!currentRow) return;
        const src = currentRow.realpath || currentRow.path;
        if (!src) {
            setBanner('No file path on this row — cannot enqueue.', 'error');
            return;
        }
        const fmt  = document.getElementById('tx-modal-format').value;
        const cpu  = document.getElementById('tx-modal-cpu').value;
        const swap = document.getElementById('tx-modal-swap').checked;
        const opts = _cpuPresetToOpts(cpu);

        const busy = document.getElementById('transcode-busy');
        const btn  = document.getElementById('btn-transcode-start');
        busy.style.display = '';
        btn.disabled = true;
        try {
            await window.krevonApi.post('admin/transcode/jobs', {
                src_path: src,
                target_format: fmt,
                video_codec: 'libx264',
                audio_codec: 'aac',
                crf: 20,
                preset: opts.preset,
                threads: opts.threads,
                nice_level: opts.nice_level,
                swap_after_done: !!swap,
            });
            setBanner(
                swap
                    ? 'Conversion queued. Source will be quarantined when conversion completes.'
                    : 'Conversion queued. Output will be a sibling file (source untouched).',
                'success',
            );
            await _refreshTranscodeStatus();
        } catch (e) {
            const msg = (e && e.detail) ? e.detail : (e && e.message) || String(e);
            setBanner(`Enqueue failed: ${msg}`, 'error');
            btn.disabled = false;
        } finally {
            busy.style.display = 'none';
        }
    }

    async function openByRealpath(realpath, opts) {
        try {
            const row = await window.krevonApi.get(
                `library/entries/by-realpath?realpath=${encodeURIComponent(realpath)}`
            );
            if (row) openRow(row, opts);
        } catch (e) {
            console.warn('openByRealpath failed:', e);
        }
    }

    // -----------------------------------------------------------
    // Remove from library (krevon/library_retire.py) + undo
    // -----------------------------------------------------------

    async function removeFromLibrary() {
        const row = currentRow;
        if (!row) return;
        const name = row.episode_title || row.title || (row.realpath || '').split('/').pop();
        if (!confirm(`Remove "${name}" from the library?\n\n`
                + 'The file moves to .Trash (with its subtitles and .nfo), it leaves its '
                + 'sequences, and upcoming blocks that would play it are re-picked.\n\n'
                + 'You can undo this right after.')) return;
        const btn = document.getElementById('libmd-remove-btn');
        btn.disabled = true;
        setBanner('Removing…', 'info');
        try {
            const r = await window.krevonApi.post('library/retire', { realpath: row.realpath });
            const blocks = r.upcoming_blocks
                ? ` ${r.upcoming_blocks} upcoming block${r.upcoming_blocks === 1 ? '' : 's'} re-picked.` : '';
            const seqs = r.sequences
                ? ` Left ${r.sequences} sequence${r.sequences === 1 ? '' : 's'}.` : '';
            const box = document.getElementById('libmd-removed');
            box.innerHTML = `<strong>Removed from the library.</strong> Moved to <code>${escHtml((r.to || '').replace(/^.*\/media\//, 'media/'))}</code>.${seqs}${blocks}
                <div style="margin-top:0.6em;"><button type="button" class="p-btn p-btn-outline p-btn-sm"
                    onclick="window.libmd.undoRemove(${Number(r.retired_id)})">Undo — put it back</button></div>`;
            box.classList.add('visible');
            setBanner('', 'info');
            if (callbacks.onSaved) try { callbacks.onSaved(null); } catch (_) {}
        } catch (e) {
            btn.disabled = false;
            setBanner(`Couldn't remove it: ${(e && (e.detail || e.message)) || e}`, 'error');
        }
    }

    async function undoRemove(retiredId) {
        setBanner('Putting it back…', 'info');
        try {
            await window.krevonApi.post(`library/retired/${retiredId}/restore`, {});
            const box = document.getElementById('libmd-removed');
            box.innerHTML = '<strong>Put back.</strong> The file is in the library again and back in its sequences.';
            setBanner('', 'info');
            if (callbacks.onSaved) try { callbacks.onSaved(null); } catch (_) {}
        } catch (e) {
            setBanner(`Couldn't put it back: ${(e && (e.detail || e.message)) || e}`, 'error');
        }
    }

    function closeModal() {
        currentRow = null;
        if (_bannerTimeoutId) { clearTimeout(_bannerTimeoutId); _bannerTimeoutId = null; }
        if (_transcodePollTimer) { clearTimeout(_transcodePollTimer); _transcodePollTimer = null; }
        _transcodeLastRealpath = null;
        const m = document.getElementById('edit-modal');
        if (m) m.classList.remove('visible');
        if (callbacks.onClosed) try { callbacks.onClosed(); } catch (_) {}
    }

    // -----------------------------------------------------------
    // Field collection + Save
    // -----------------------------------------------------------

    function collectFields() {
        const cat = currentRow && currentRow.category;
        const tv = isTvCategory(cat);
        const game = isGameCategory(cat);
        const fields = {
            title: document.getElementById('f-title').value || null,
            derived_tag: document.getElementById('f-tag').value || null,
            description: document.getElementById('f-desc').value || null,
            release_year: document.getElementById('f-year').value || null,
            image_url: document.getElementById('f-image').value || null,
            movie_backdrop_path: document.getElementById('f-backdrop').value || null,
        };
        // Genre checklist — movies/specials only. Always send (even []
        // so unchecking the last box persists) as a JSON array string
        // in the `genres` column.
        if (isMovieCategory(cat)) {
            fields.genres = JSON.stringify(collectGenres());
        }
        if (tv) {
            const sNum = document.getElementById('f-season').value;
            const eNum = document.getElementById('f-episode').value;
            const showId = document.getElementById('f-showid').value;
            Object.assign(fields, {
                show_title: document.getElementById('f-show').value || null,
                season_number: sNum === '' ? null : Number(sNum),
                episode_number: eNum === '' ? null : Number(eNum),
                episode_title: document.getElementById('f-eptitle').value || null,
                episode_overview: document.getElementById('f-epoverview').value || null,
                episode_air_date: document.getElementById('f-airdate').value || null,
                episode_still_path: document.getElementById('f-still').value || null,
                tmdb_show_id: showId === '' ? null : Number(showId),
                season_poster_url: document.getElementById('f-season-poster').value || null,
            });
        }
        if (game) {
            const igdbId = document.getElementById('f-igdb-game-id').value;
            Object.assign(fields, {
                igdb_game_id: igdbId === '' ? null : Number(igdbId),
            });
        }
        return fields;
    }

    async function save() {
        // Prefer the shared guard from common.js so this Save matches
        // the rest of the portal's behavior; fall back to bare logic if
        // common.js hasn't loaded yet (very early call).
        const guarded = window.krevonCommon && window.krevonCommon.guardedSave;
        const worker = async () => {
            if (!currentRow) return;
            const errEl = document.getElementById('modal-error');
            errEl.textContent = '';
            try {
                const resp = await fetch('/library/entries/metadata', {
                    method: 'PUT',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        realpath: currentRow.realpath,
                        fields: collectFields(),
                    }),
                });
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok) {
                    errEl.textContent = data.detail || `HTTP ${resp.status}`;
                    return;
                }
                const updatedRow = data.entry || currentRow;
                closeModal();
                setBanner(`Saved (${data.affected} field${data.affected === 1 ? '' : 's'} updated).`, 'success');
                if (callbacks.onSaved) try { callbacks.onSaved(updatedRow); } catch (_) {}
            } catch (e) {
                errEl.textContent = `Request failed: ${e.message || e}`;
            }
        };
        if (guarded) await guarded('libmd-save-btn', worker);
        else await worker();
    }

    async function clearMetadata(btn) {
        if (!currentRow) return;
        if (!confirm('Reset all editable metadata for this entry?\n\nThe next library scan refills it from NFO sidecars, cache, and (if enabled) TMDB.')) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        try {
            await window.krevonCommon.withButtonBusy(btn, 'Clearing…', async () => {
                const resp = await fetch(
                    `/library/entries/metadata?realpath=${encodeURIComponent(currentRow.realpath)}`,
                    { method: 'DELETE' });
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok) {
                    throw new Error(data.detail || `HTTP ${resp.status}`);
                }
                const realpath = currentRow.realpath;
                closeModal();
                setBanner('Reset. Trigger a library rebuild to repopulate from sources.', 'info');
                if (callbacks.onCleared) try { callbacks.onCleared(realpath); } catch (_) {}
            });
        } catch (e) {
            errEl.textContent = e.message || String(e);
        }
    }

    // -----------------------------------------------------------
    // TMDB refetch
    // -----------------------------------------------------------

    async function refetchMovie(btn) {
        if (!currentRow) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        const query = document.getElementById('f-title').value.trim();
        const yearStr = document.getElementById('f-year').value.trim();
        const body = { realpath: currentRow.realpath };
        if (query) body.query = query;
        if (yearStr && /^\d{4}$/.test(yearStr)) body.year = Number(yearStr);
        try {
            await window.krevonCommon.withButtonBusy(btn, 'Searching…', async () => {
                const resp = await fetch('/library/entries/refetch-movie', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                });
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok) {
                    throw new Error(data.detail || `HTTP ${resp.status}`);
                }
                if (data.results && data.results.length) {
                    renderTmdbResults(data.results);
                    return;
                }
                if (data.preview) {
                    applyMoviePreview(data.preview);
                    errEl.style.color = '#6fdb6f';
                    errEl.textContent = 'TMDB preview applied. Review fields above and click Save.';
                    setTimeout(() => { errEl.style.color = ''; errEl.textContent = ''; }, 4000);
                } else {
                    errEl.textContent = 'TMDB returned no match for this title.';
                }
            });
            // Helper auto-restores button on success now (default).
        } catch (e) {
            errEl.textContent = e.message || String(e);
        }
    }

    function renderTmdbResults(results) {
        const wrap = document.getElementById('tmdb-results-wrap');
        wrap.style.display = 'block';
        wrap.innerHTML = `
            <div style="color:#8b949e; font-size:0.82em; margin-bottom:0.3em;">
                ${results.length} TMDB match${results.length === 1 ? '' : 'es'} —
                click one to apply it to the form (then Save):
            </div>
            <div class="tmdb-results-grid">
            ${results.map((r, i) => `
                <div class="tmdb-result-card" onclick="window.libmd.applyTmdbResult(${i})">
                    ${r.poster_url ? `<img src="${escHtml(r.poster_url)}" alt="" loading="lazy">` : `<div style="height:180px; display:flex; align-items:center; justify-content:center; color:#6e7681;">no img</div>`}
                    <div class="res-title">${escHtml(r.title || 'Untitled')}</div>
                    <div class="res-year">${escHtml((r.release_date || '').slice(0,4))}</div>
                </div>
            `).join('')}
            </div>
        `;
        window.libmd._currentResults = results;
    }
    function applyTmdbResult(idx) {
        const r = window.libmd._currentResults[idx];
        if (!r) return;
        applyMoviePreview({
            title: r.title,
            release_year: (r.release_date || '').slice(0,4),
            description: r.overview,
            image_url: r.poster_url,
            movie_backdrop_path: r.backdrop_url || null,
            genres: r.genres || null,
        });
        document.getElementById('tmdb-results-wrap').style.display = 'none';
        const errEl = document.getElementById('modal-error');
        errEl.style.color = '#6fdb6f';
        errEl.textContent = 'Match applied. Review fields above and click Save.';
        setTimeout(() => { errEl.style.color = ''; errEl.textContent = ''; }, 4000);
    }

    function applyMoviePreview(preview) {
        if (preview.title) document.getElementById('f-title').value = preview.title;
        if (preview.release_year) document.getElementById('f-year').value = preview.release_year;
        if (preview.description) document.getElementById('f-desc').value = preview.description;
        if (preview.image_url) {
            document.getElementById('f-image').value = preview.image_url;
            const poster = document.getElementById('modal-poster');
            poster.src = preview.image_url;
            poster.style.display = 'block';
        }
        // Landscape backdrop. Pulled in 2026-05-09 to fix the
        // "manual TMDB refresh wipes movie_backdrop_path" regression
        // — the preview now carries it through, save retains it.
        if (preview.movie_backdrop_path) {
            document.getElementById('f-backdrop').value = preview.movie_backdrop_path;
            const bp = document.getElementById('f-backdrop-preview');
            bp.src = preview.movie_backdrop_path;
            bp.style.display = '';
        }
        // Re-tick the genre toggles from the TMDB match so a hand-picked
        // title gets genres exactly like a filename auto-match (D.4
        // follow-up). Only when TMDB returned a genres array — a
        // genre-less response leaves whatever's already ticked alone.
        if (Array.isArray(preview.genres) && preview.genres.length) {
            renderGenreChecklist({ genres: preview.genres });
        }
    }

    async function refetchTv(btn) {
        if (!currentRow) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        const showId = document.getElementById('f-showid').value;
        const season = document.getElementById('f-season').value;
        const episode = document.getElementById('f-episode').value;
        if (!showId) {
            errEl.textContent = 'Fill in TMDB show ID (Advanced section) before re-fetching. Find it at themoviedb.org/tv/NNNN.';
            return;
        }
        if (season === '' || episode === '') {
            errEl.textContent = 'Season and episode must be filled in to re-fetch.';
            return;
        }
        try {
            await window.krevonCommon.withButtonBusy(btn, 'Searching…', async () => {
                const resp = await fetch('/library/entries/refetch-tv', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        realpath: currentRow.realpath,
                        tmdb_show_id: Number(showId),
                        season: Number(season),
                        episode: Number(episode),
                    }),
                });
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok) {
                    throw new Error(data.detail || `HTTP ${resp.status}`);
                }
                const p = data.preview;
                if (!p) {
                    errEl.textContent = 'TMDB returned no episode for this show/season/episode.';
                    return;
                }
                if (p.show_title) document.getElementById('f-show').value = p.show_title;
                if (p.episode_title) {
                    document.getElementById('f-eptitle').value = p.episode_title;
                    document.getElementById('f-title').value = p.episode_title;
                }
                if (p.episode_overview) document.getElementById('f-epoverview').value = p.episode_overview;
                if (p.episode_air_date) document.getElementById('f-airdate').value = p.episode_air_date;
                if (p.episode_still_path) document.getElementById('f-still').value = p.episode_still_path;
                if (p.season_poster_url) {
                    document.getElementById('f-season-poster').value = p.season_poster_url;
                    const sp = document.getElementById('f-season-poster-preview');
                    sp.src = p.season_poster_url;
                    sp.style.display = '';
                }
                errEl.style.color = '#6fdb6f';
                errEl.textContent = 'TMDB episode preview applied. Review fields above and click Save.';
                setTimeout(() => { errEl.style.color = ''; errEl.textContent = ''; }, 4000);
            });
        } catch (e) {
            errEl.textContent = e.message || String(e);
        }
    }

    async function refetchIgdb(btn) {
        if (!currentRow) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        // Override field wins over the live title field — lets the
        // admin search "Mike Tyson Punch-Out" while keeping their
        // library entry's title intact for save.
        const overrideEl = document.getElementById('f-igdb-search-override');
        const override = overrideEl ? overrideEl.value.trim() : '';
        const titleQuery = document.getElementById('f-title').value.trim();
        const query = override || titleQuery;
        const idStr = document.getElementById('f-igdb-game-id').value.trim();
        const sysEl = document.getElementById('f-game-system');
        const system = sysEl ? sysEl.value.trim() : '';
        const body = { realpath: currentRow.realpath };
        if (query) body.query = query;
        if (system) body.system = system;
        if (idStr && /^\d+$/.test(idStr)) body.igdb_game_id = Number(idStr);
        try {
            await window.krevonCommon.withButtonBusy(btn, 'Searching…', async () => {
                const resp = await fetch('/library/entries/refetch-igdb', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify(body),
                });
                const data = await resp.json().catch(() => ({}));
                if (!resp.ok) {
                    throw new Error(data.detail || `HTTP ${resp.status}`);
                }
                // M3 ships the wiring; M4 ships the actual fetcher. Until
                // M4 lands, the endpoint returns {detail: 'IGDB fetcher
                // not implemented yet'} so this branch surfaces the error
                // cleanly. After M4: data.results (multi-match) → render
                // picker; data.preview → apply to fields.
                if (data.results && data.results.length) {
                    renderIgdbResults(data.results);
                    return;
                }
                if (data.preview) {
                    applyIgdbPreview(data.preview);
                    errEl.style.color = '#6fdb6f';
                    errEl.textContent = 'IGDB preview applied. Review fields above and click Save.';
                    setTimeout(() => { errEl.style.color = ''; errEl.textContent = ''; }, 4000);
                } else {
                    errEl.textContent = 'IGDB returned no match for this title.';
                }
            });
        } catch (e) {
            errEl.textContent = e.message || String(e);
        }
    }

    /** Apply an IGDB preview payload to the form fields without
        committing. Same shape as applyMoviePreview but for game
        fields (title / release_year / description / image_url /
        igdb_game_id). User clicks Save to persist. */
    function applyIgdbPreview(p) {
        if (p.title) document.getElementById('f-title').value = p.title;
        if (p.release_year) document.getElementById('f-year').value = p.release_year;
        if (p.description) document.getElementById('f-desc').value = p.description;
        if (p.image_url) {
            document.getElementById('f-image').value = p.image_url;
            const poster = document.getElementById('modal-poster');
            poster.src = p.image_url;
            poster.style.display = 'block';
        }
        if (p.igdb_game_id) {
            document.getElementById('f-igdb-game-id').value = p.igdb_game_id;
        }
    }

    /** Render an IGDB multi-match picker (same UX as renderTmdbResults
        for movies). Each card click applies that result's fields to
        the form. */
    function renderIgdbResults(results) {
        const wrap = document.getElementById('tmdb-results-wrap');
        wrap.style.display = 'block';
        wrap.innerHTML = `
            <div style="color:#8b949e; font-size:0.82em; margin-bottom:0.3em;">
                ${results.length} IGDB match${results.length === 1 ? '' : 'es'} —
                click one to apply it to the form (then Save):
            </div>
            <div class="tmdb-results-grid">
            ${results.map((r, i) => `
                <div class="tmdb-result-card" onclick="window.libmd.applyIgdbResult(${i})">
                    ${r.image_url ? `<img src="${escHtml(r.image_url)}" alt="" loading="lazy">` : `<div style="height:180px; display:flex; align-items:center; justify-content:center; color:#6e7681;">no img</div>`}
                    <div class="res-title">${escHtml(r.title || 'Untitled')}</div>
                    <div class="res-year">${escHtml(r.release_year || '')}</div>
                </div>
            `).join('')}
            </div>
        `;
        // Stash for applyIgdbResult.
        window.libmd._igdbResults = results;
    }

    function applyIgdbResult(idx) {
        const results = (window.libmd && window.libmd._igdbResults) || [];
        const r = results[idx];
        if (r) applyIgdbPreview(r);
        const wrap = document.getElementById('tmdb-results-wrap');
        if (wrap) { wrap.style.display = 'none'; wrap.innerHTML = ''; }
    }

    // -----------------------------------------------------------
    // Uploads
    // -----------------------------------------------------------

    /**
     * Run an async upload while disabling the click target. Prevents
     * double-clicks from posting the same file twice. The clicked
     * button is captured from the click event via document.activeElement.
     */
    async function _withUploadGuard(fn) {
        const btn = document.activeElement;
        const wasDisabled = btn && btn.disabled;
        const wasText = btn ? btn.textContent : null;
        if (btn && btn.tagName === 'BUTTON') {
            btn.disabled = true;
            btn.textContent = 'Uploading…';
        }
        try {
            await fn();
        } finally {
            if (btn && btn.tagName === 'BUTTON') {
                btn.disabled = wasDisabled;
                if (wasText !== null) btn.textContent = wasText;
            }
        }
    }

    async function uploadPoster() {
        return _withUploadGuard(async () => {
        if (!currentRow) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        const fileInput = document.getElementById('f-poster-file');
        const file = fileInput && fileInput.files && fileInput.files[0];
        if (!file) {
            errEl.textContent = 'Pick an image file first (.jpg/.jpeg/.png, max 10 MB).';
            return;
        }
        const fd = new FormData();
        fd.append('realpath', currentRow.realpath);
        fd.append('file', file);
        try {
            const resp = await fetch('/library/entries/upload-poster', { method: 'POST', body: fd });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) { errEl.textContent = data.detail || `HTTP ${resp.status}`; return; }
            const bustUrl = data.image_url + (data.image_url.includes('?') ? '&' : '?') + '_t=' + Date.now();
            document.getElementById('f-image').value = data.image_url;
            const poster = document.getElementById('modal-poster');
            poster.src = bustUrl;
            poster.style.display = 'block';
            fileInput.value = '';
            if (currentRow) currentRow.image_url = data.image_url;
            setBanner(`Uploaded ${data.bytes} bytes. Click Save to commit other field changes; the poster is already live.`, 'success');
        } catch (e) {
            errEl.textContent = `Upload failed: ${e.message || e}`;
        }
        });
    }

    async function deletePoster() {
        if (!currentRow) return;
        if (!confirm('Remove the uploaded poster file from disk and clear image_url?\n\nThe next library scan / TMDB resync can repopulate from a TMDB CDN URL.')) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        try {
            const resp = await fetch(
                `/library/entries/poster?realpath=${encodeURIComponent(currentRow.realpath)}`,
                { method: 'DELETE' });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) { errEl.textContent = data.detail || `HTTP ${resp.status}`; return; }
            document.getElementById('f-image').value = '';
            document.getElementById('modal-poster').style.display = 'none';
            if (currentRow) currentRow.image_url = null;
            setBanner(`Removed ${data.removed.length} poster file(s) from disk.`, 'info');
        } catch (e) {
            errEl.textContent = `Delete failed: ${e.message || e}`;
        }
    }

    async function uploadBackdrop() {
        return _withUploadGuard(async () => {
        if (!currentRow) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        const fileInput = document.getElementById('f-backdrop-file');
        const file = fileInput && fileInput.files && fileInput.files[0];
        if (!file) {
            errEl.textContent = 'Pick an image file first (.jpg/.jpeg/.png, max 10 MB).';
            return;
        }
        const fd = new FormData();
        fd.append('realpath', currentRow.realpath);
        fd.append('file', file);
        try {
            const resp = await fetch('/library/entries/upload-backdrop', { method: 'POST', body: fd });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) { errEl.textContent = data.detail || `HTTP ${resp.status}`; return; }
            const url = data.movie_backdrop_path;
            const bustUrl = url + (url.includes('?') ? '&' : '?') + '_t=' + Date.now();
            document.getElementById('f-backdrop').value = url;
            const bp = document.getElementById('f-backdrop-preview');
            bp.src = bustUrl;
            bp.style.display = '';
            fileInput.value = '';
            if (currentRow) currentRow.movie_backdrop_path = url;
            setBanner(`Uploaded ${data.bytes} bytes. Backdrop is live; click Save to commit other field changes.`, 'success');
        } catch (e) {
            errEl.textContent = `Upload failed: ${e.message || e}`;
        }
        });
    }

    async function deleteBackdrop() {
        if (!currentRow) return;
        if (!confirm('Remove the uploaded backdrop file from disk and clear movie_backdrop_path?\n\nThe next library scan / TMDB resync can repopulate from a TMDB CDN URL.')) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        try {
            const resp = await fetch(
                `/library/entries/backdrop?realpath=${encodeURIComponent(currentRow.realpath)}`,
                { method: 'DELETE' });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) { errEl.textContent = data.detail || `HTTP ${resp.status}`; return; }
            document.getElementById('f-backdrop').value = '';
            document.getElementById('f-backdrop-preview').style.display = 'none';
            if (currentRow) currentRow.movie_backdrop_path = null;
            setBanner(`Removed ${data.removed.length} backdrop file(s) from disk.`, 'info');
        } catch (e) {
            errEl.textContent = `Delete failed: ${e.message || e}`;
        }
    }

    async function uploadEpisodeStill() {
        return _withUploadGuard(async () => {
        if (!currentRow) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        const fileInput = document.getElementById('f-still-file');
        const file = fileInput && fileInput.files && fileInput.files[0];
        if (!file) {
            errEl.textContent = 'Pick an image file first (.jpg/.jpeg/.png, max 10 MB).';
            return;
        }
        const fd = new FormData();
        fd.append('realpath', currentRow.realpath);
        fd.append('file', file);
        try {
            const resp = await fetch('/library/entries/upload-episode-still', { method: 'POST', body: fd });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) { errEl.textContent = data.detail || `HTTP ${resp.status}`; return; }
            document.getElementById('f-still').value = data.episode_still_path;
            fileInput.value = '';
            if (currentRow) currentRow.episode_still_path = data.episode_still_path;
            // The upload endpoint already persisted episode_still_path
            // server-side — but the host page (e.g. the TV-show detail
            // grid) won't reflect it until told. Fire onSaved so it
            // re-renders immediately, instead of looking like the
            // upload "didn't take" until a manual full reload.
            if (callbacks.onSaved) {
                try { callbacks.onSaved(currentRow); } catch (_) {}
            }
            setBanner(`Episode still updated.`, 'success');
        } catch (e) {
            errEl.textContent = `Upload failed: ${e.message || e}`;
        }
        });
    }

    async function generateEpisodeStill() {
        return _withUploadGuard(async () => {
        if (!currentRow) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        try {
            const resp = await fetch('/library/entries/generate-episode-still', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({ realpath: currentRow.realpath }),
            });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) { errEl.textContent = data.detail || `HTTP ${resp.status}`; return; }
            document.getElementById('f-still').value = data.episode_still_path;
            if (currentRow) currentRow.episode_still_path = data.episode_still_path;
            if (callbacks.onSaved) {
                try { callbacks.onSaved(currentRow); } catch (_) {}
            }
            setBanner('Generated an episode still from the video.', 'success');
        } catch (e) {
            errEl.textContent = `Generate failed: ${e.message || e}`;
        }
        });
    }

    async function loadSubtitleStatus(row) {
        const el = document.getElementById('subtitle-status');
        if (!el) return;
        el.textContent = 'Checking…';
        try {
            const d = await window.krevonApi.get(
                'library/entries/subtitle-status?realpath='
                + encodeURIComponent(row.realpath || row.path));
            const parts = [];
            if (d.sidecars && d.sidecars.length)
                parts.push(`sidecar: ${d.sidecars.length} file(s)`);
            if (d.embedded) parts.push('embedded track');
            el.innerHTML = parts.length
                ? `<span style="color:#5ad17a;">Has subtitles</span> — ${escapeHtml(parts.join(' + '))}`
                : '<span style="color:#d9a441;">No subtitles</span> — nothing on disk or embedded';
        } catch (e) {
            el.textContent = 'Subtitle status unavailable';
        }
    }

    async function fetchSubtitles(force) {
        return _withUploadGuard(async () => {
        if (!currentRow) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        try {
            const resp = await fetch('/library/entries/fetch-subtitles', {
                method: 'POST',
                headers: { 'Content-Type': 'application/json' },
                body: JSON.stringify({
                    realpath: currentRow.realpath, force: !!force }),
            });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) { errEl.textContent = data.detail || `HTTP ${resp.status}`; return; }
            if (data.skipped) {
                setBanner(`Skipped — ${data.reason || 'already has subtitles'}.`, 'info');
                return;
            }
            const res = data.results || {};
            const got = Object.entries(res)
                .filter(([, v]) => v === 'fetched').map(([k]) => k);
            const had = Object.entries(res)
                .filter(([, v]) => v === 'exists').map(([k]) => k);
            const none = Object.entries(res)
                .filter(([, v]) => v === 'not_found').map(([k]) => k);
            let msg = got.length
                ? `Fetched subtitles: ${got.join(', ')}.`
                : 'No subtitles fetched.';
            if (had.length) msg += ` Already had: ${had.join(', ')}.`;
            if (none.length) msg += ` None found: ${none.join(', ')}.`;
            if (data.fatal) msg += ` (${data.fatal})`;
            setBanner(msg, got.length ? 'success' : 'info');
            if (currentRow) loadSubtitleStatus(currentRow);
        } catch (e) {
            errEl.textContent = `Subtitle fetch failed: ${e.message || e}`;
        }
        });
    }

    async function deleteEpisodeStill() {
        if (!currentRow) return;
        if (!confirm('Remove the uploaded episode still and clear episode_still_path?\n\nThe next enrich pass can repopulate from TMDB.')) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        try {
            const resp = await fetch(
                `/library/entries/episode-still?realpath=${encodeURIComponent(currentRow.realpath)}`,
                { method: 'DELETE' });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) { errEl.textContent = data.detail || `HTTP ${resp.status}`; return; }
            document.getElementById('f-still').value = '';
            if (currentRow) currentRow.episode_still_path = null;
            // Persisted server-side already; refresh the host grid now.
            if (callbacks.onSaved) {
                try { callbacks.onSaved(currentRow); } catch (_) {}
            }
            setBanner(`Removed ${data.removed.length} still file(s).`, 'info');
        } catch (e) {
            errEl.textContent = `Delete failed: ${e.message || e}`;
        }
    }

    async function uploadSeasonPoster() {
        return _withUploadGuard(async () => {
        if (!currentRow) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        const fileInput = document.getElementById('f-season-poster-file');
        const file = fileInput && fileInput.files && fileInput.files[0];
        if (!file) {
            errEl.textContent = 'Pick an image file first (.jpg/.jpeg/.png, max 10 MB).';
            return;
        }
        const fd = new FormData();
        fd.append('file', file);
        if (currentRow.tmdb_show_id && currentRow.season_number != null) {
            fd.append('show_id', currentRow.tmdb_show_id);
            fd.append('season', currentRow.season_number);
        } else {
            fd.append('realpath', currentRow.realpath);
        }
        try {
            const resp = await fetch('/library/entries/upload-season-poster', { method: 'POST', body: fd });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) { errEl.textContent = data.detail || `HTTP ${resp.status}`; return; }
            const bustUrl = data.poster_url + (data.poster_url.includes('?') ? '&' : '?') + '_t=' + Date.now();
            document.getElementById('f-season-poster').value = data.poster_url;
            const seasonPreview = document.getElementById('f-season-poster-preview');
            seasonPreview.src = bustUrl;
            seasonPreview.style.display = '';
            fileInput.value = '';
            if (currentRow) currentRow.season_poster_url = data.poster_url;
            setBanner(`Uploaded ${data.bytes} bytes — applied to ${data.rows_updated} episode(s) in season ${data.season}.`, 'success');
        } catch (e) {
            errEl.textContent = `Upload failed: ${e.message || e}`;
        }
        });
    }

    async function deleteSeasonPoster() {
        if (!currentRow) return;
        if (!confirm('Remove the uploaded season poster and clear season_poster_url for every episode in this season?\n\nThe next enrich pass can repopulate from a TMDB CDN URL.')) return;
        const errEl = document.getElementById('modal-error');
        errEl.textContent = '';
        const params = new URLSearchParams();
        if (currentRow.tmdb_show_id && currentRow.season_number != null) {
            params.set('show_id', String(currentRow.tmdb_show_id));
            params.set('season', String(currentRow.season_number));
        } else {
            params.set('realpath', currentRow.realpath);
        }
        try {
            const resp = await fetch(`/library/entries/season-poster?${params}`, { method: 'DELETE' });
            const data = await resp.json().catch(() => ({}));
            if (!resp.ok) { errEl.textContent = data.detail || `HTTP ${resp.status}`; return; }
            document.getElementById('f-season-poster').value = '';
            document.getElementById('f-season-poster-preview').style.display = 'none';
            if (currentRow) currentRow.season_poster_url = null;
            setBanner(`Cleared season poster for ${data.rows_updated} episode(s); removed ${data.removed.length} file(s).`, 'info');
        } catch (e) {
            errEl.textContent = `Delete failed: ${e.message || e}`;
        }
    }

    // -----------------------------------------------------------
    // Public API
    // -----------------------------------------------------------

    window.libmd = {
        _installed: true,
        installModal,
        openRow,
        openByRealpath,
        closeModal,
        save, clearMetadata,
        refetchMovie, refetchTv, applyTmdbResult,
        refetchIgdb, applyIgdbResult,
        uploadPoster, deletePoster,
        uploadBackdrop, deleteBackdrop,
        uploadEpisodeStill, deleteEpisodeStill, generateEpisodeStill,
        fetchSubtitles,
        uploadSeasonPoster, deleteSeasonPoster,
        chapterOverride, chapterReset,
        startTranscode,
        removeFromLibrary, undoRemove,
    };
})();

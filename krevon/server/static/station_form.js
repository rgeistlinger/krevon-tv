/* ============================================================
 * station_form.js — friendly form-based station config editor
 *
 * Built 2026-04-22 to replace the JSON-only edit surface that was
 * left behind when the schedule grid moved to the Schedule page.
 * Most users shouldn't have to type JSON to set a channel number
 * or pick an off-air video.
 *
 * Architecture:
 *   - currentConfig is the in-memory source of truth (mirrors what
 *     would be in the JSON file)
 *   - Form fields have `data-field="key"` attrs binding them to
 *     currentConfig.station_conf[key]
 *   - On field change → patch the object → mark dirty → write back
 *     to Monaco (kept loaded but hidden behind an "Advanced" toggle)
 *   - When the user opens Advanced and edits Monaco → re-parse →
 *     re-render the form
 *   - saveStation() in station_editor.html reads from currentConfig
 *     directly, not from Monaco
 *
 * Type-awareness:
 *   - Sections have `data-types="standard,loop"` and visibility
 *     follows the current network_type. Sections relevant to all
 *     types omit the attribute.
 *
 * Public API (window.StationForm):
 *   .render(stationConfig)  — initial render from a config object
 *   .getConfig()            — current in-memory config (for save)
 *   .setConfig(obj)         — replace the config (e.g. from Monaco)
 *   .markDirty(bool)        — external dirty signal (Monaco edits)
 *   .isDirty()
 *
 * Long-tail fields the form does NOT cover (kept JSON-only via the
 * Advanced toggle): slot_overrides, tag_overrides, day_templates,
 * runtime_dir, catalog_path, schedule_path.
 *
 * Sunsetted fields the form deliberately does NOT include:
 *   station_fx       — being removed from the system
 *   active_rules     — being removed (replaced by Programming Overlay)
 *   logo_*           — being removed (unused)
 *   autobump         — retired 2026-11-28; a file that still has it
 *                      loads as before and nothing reads the block
 * ============================================================ */

(function () {
    let currentConfig = null;     // { station_conf: {...} } working copy
    let dirty = false;
    let onDirtyChange = null;     // callback that fires when dirty state flips

    // ----------------------------------------------------------
    // Helpers
    // ----------------------------------------------------------

    function escHtml(s) {
        if (s === null || s === undefined) return '';
        return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
    }

    function ensureStationConf() {
        if (!currentConfig) currentConfig = { station_conf: {} };
        if (!currentConfig.station_conf) currentConfig.station_conf = {};
        return currentConfig.station_conf;
    }

    function setDirty(v) {
        dirty = !!v;
        if (typeof onDirtyChange === 'function') onDirtyChange(dirty);
    }

    function patchValue(key, value) {
        const conf = ensureStationConf();
        // Empty string + undefined → delete the key so we don't
        // serialize empty placeholders. Booleans + 0 + false stay.
        if (value === '' || value === undefined || value === null) {
            delete conf[key];
        } else {
            conf[key] = value;
        }
        setDirty(true);
    }

    // ----------------------------------------------------------
    // Field widgets — each returns HTML for one form row
    // ----------------------------------------------------------

    function textRow(key, label, opts = {}) {
        const placeholder = opts.placeholder || '';
        const help = opts.help || '';
        // browse: true             → opens at /app/media (library default)
        // browse: '/some/path'     → opens at that path when the field is empty
        //                             or its current value 404s
        // browseFile: true         → file-mode picker (clicking a file picks
        //                             it instead of navigating into it).
        //                             Omitted = directory mode.
        // browseFileOrDir: true    → either-mode: clicking a file picks it,
        //                             clicking "Use this directory" picks the
        //                             current directory instead. Use for
        //                             fields that semantically accept both
        //                             (e.g. guide sound: a single mp3 OR a
        //                             folder of mp3s shuffled).
        // browseExtensions: 'mp4,png,...' — comma-separated extension
        //                             whitelist passed to /library/browse.
        //                             No leading dots.
        const browseDefault = (typeof opts.browse === 'string') ? opts.browse : '';
        let browseMode = 'dir';
        if (opts.browseFileOrDir) browseMode = 'file_or_dir';
        else if (opts.browseFile) browseMode = 'file';
        const browseExt = (opts.browseExtensions || '').toString();
        const browseAttrParts = [
            `data-browse-target="${key}"`,
            `data-browse-mode="${browseMode}"`,
        ];
        if (browseDefault) browseAttrParts.push(`data-browse-default="${escHtml(browseDefault)}"`);
        if (browseExt) browseAttrParts.push(`data-browse-extensions="${escHtml(browseExt)}"`);
        const browseAttr = browseAttrParts.join(' ');
        const browse = opts.browse
            ? `<button type="button" class="p-btn p-btn-outline" ${browseAttr} style="margin-left:0.4em;">Browse…</button>`
            : '';
        // upload: true — render an Upload… button next to Browse that
        // POSTs a chosen local file to /system/channel_logos/upload
        // and writes the returned master-relative path back into the
        // field. Currently scoped to channel_logo only; if a future
        // field wants its own upload target, extend with an
        // `uploadEndpoint` opt.
        const upload = opts.upload
            ? `<button type="button" class="p-btn p-btn-outline" data-upload-target="${key}" style="margin-left:0.4em;">Upload…</button>`
              + `<button type="button" class="p-btn p-btn-outline" data-delete-logo="${key}" style="margin-left:0.4em;" title="Put this uploaded logo away (runtime/channel_logos/.Trash)">Delete…</button>`
            : '';
        return `
            <div class="sf-field" data-field-row="${key}">
                <label>${escHtml(label)}</label>
                <div style="display:flex; align-items:center;">
                    <input type="text" data-field="${key}" placeholder="${escHtml(placeholder)}" style="flex:1;">
                    ${browse}
                    ${upload}
                </div>
                ${help ? `<div class="sf-help">${escHtml(help)}</div>` : ''}
            </div>`;
    }

    // Each row's <label> names its field, so a screen reader reads
    // "Network name" on the box and a click on the label focuses it
    // (first-time setup review, 2026-12-05: none were linked).
    function linkLabels(root) {
        root.querySelectorAll('.sf-field').forEach(row => {
            const label = row.querySelector(':scope > label');
            const fields = row.querySelectorAll('input:not([type=hidden]), select, textarea');
            if (!label || label.htmlFor || fields.length !== 1) return;
            const f = fields[0];
            const key = f.dataset.field || row.dataset.fieldRow || '';
            if (!f.id) f.id = 'sf-' + (key || Math.random().toString(36).slice(2)).replace(/[^\w-]/g, '-');
            label.htmlFor = f.id;
        });
    }

    function numberRow(key, label, opts = {}) {
        const min = opts.min !== undefined ? `min="${opts.min}"` : '';
        const max = opts.max !== undefined ? `max="${opts.max}"` : '';
        const step = opts.step !== undefined ? `step="${opts.step}"` : '';
        const placeholder = opts.placeholder || '';
        const help = opts.help || '';
        return `
            <div class="sf-field" data-field-row="${key}">
                <label>${escHtml(label)}</label>
                <input type="number" data-field="${key}" data-type="number" ${min} ${max} ${step} placeholder="${escHtml(placeholder)}">
                ${help ? `<div class="sf-help">${escHtml(help)}</div>` : ''}
            </div>`;
    }

    function boolRow(key, label, opts = {}) {
        const help = opts.help || '';
        const dflt = opts.defaultTrue ? ' data-default-true' : '';
        return `
            <div class="sf-field sf-field-bool" data-field-row="${key}">
                <label class="sf-ios-toggle">
                    <input type="checkbox" data-field="${key}" data-type="bool"${dflt}>
                    <span class="sf-ios-track" aria-hidden="true"></span>
                    <span class="sf-ios-label">${escHtml(label)}</span>
                </label>
                ${help ? `<div class="sf-help">${escHtml(help)}</div>` : ''}
            </div>`;
    }

    function selectRow(key, label, options, opts = {}) {
        const help = opts.help || '';
        // Each option is one of:
        //   "val"                          — value + label both = "val"
        //   ["val", "label"]               — explicit pair
        //   { value, label, disabled }     — explicit object, lets a
        //                                    specific option render as
        //                                    disabled (gray, ungettable)
        //                                    while still being a valid
        //                                    pre-existing value for an
        //                                    edited record.
        const optsHtml = options.map(o => {
            let val, lbl, dis = false;
            if (Array.isArray(o)) {
                [val, lbl] = o;
            } else if (o && typeof o === 'object') {
                val = o.value;
                lbl = o.label != null ? o.label : o.value;
                dis = !!o.disabled;
            } else {
                val = o; lbl = o;
            }
            const disAttr = dis ? ' disabled' : '';
            return `<option value="${escHtml(val)}"${disAttr}>${escHtml(lbl)}</option>`;
        }).join('');
        return `
            <div class="sf-field" data-field-row="${key}">
                <label>${escHtml(label)}</label>
                <select data-field="${key}">
                    <option value="">— Default —</option>
                    ${optsHtml}
                </select>
                ${help ? `<div class="sf-help">${escHtml(help)}</div>` : ''}
            </div>`;
    }

    function textareaRow(key, label, opts = {}) {
        const placeholder = opts.placeholder || '';
        const help = opts.help || '';
        const list = opts.list ? ' data-type="list-of-strings"' : '';
        const rows = opts.rows || 3;
        return `
            <div class="sf-field" data-field-row="${key}">
                <label>${escHtml(label)}</label>
                <textarea data-field="${key}" rows="${rows}" placeholder="${escHtml(placeholder)}"${list}></textarea>
                ${help ? `<div class="sf-help">${escHtml(help)}</div>` : ''}
            </div>`;
    }

    /**
     * fileListRow — friendly editor for an array of file paths.
     * Each entry rendered as a row with [path input] [Browse…] [×];
     * a "+ Add" button appends new rows. Browse opens the directory
     * picker in file mode (extensions whitelist applies). Used for
     * guide channel `images` (PNG/JPG list).
     */
    function fileListRow(key, label, opts = {}) {
        const help = opts.help || '';
        const browseDefault = opts.browse || '';
        const exts = (opts.extensions || []).join(',');
        const placeholder = opts.placeholder || '';
        return `
            <div class="sf-field" data-field-row="${key}" data-file-list="${key}"
                 data-browse-default="${escHtml(browseDefault)}"
                 data-browse-extensions="${escHtml(exts)}"
                 data-placeholder="${escHtml(placeholder)}">
                <label>${escHtml(label)}</label>
                <div class="sf-list-rows" data-file-list-rows="${key}"></div>
                <button type="button" class="p-btn p-btn-outline" data-file-list-add="${key}" style="font-size:0.85em; margin-top:0.4em;">+ Add</button>
                ${help ? `<div class="sf-help">${escHtml(help)}</div>` : ''}
            </div>`;
    }

    // ----------------------------------------------------------
    // Section definitions
    //
    // Each section is { id, title, types?, html() }. `types`, when
    // present, is a comma-separated list of network_type values the
    // section applies to. Omitted = all types.
    // ----------------------------------------------------------

    const SECTIONS = [
        // ---- 1. Identity ------------------------------------------
        {
            id: 'identity',
            title: 'Identity',
            html: () => `
                <div class="sf-grid-2">
                    ${textRow('network_name', 'Network name', {
                        placeholder: 'e.g. AfterHours',
                        help: 'Required. Short name shown on the channel banner. Renaming this renames the station\'s config file too.',
                    })}
                    ${numberRow('channel_number', 'Channel number', {
                        min: 1,
                        help: 'Required. Must be unique across stations.',
                    })}
                </div>
                ${selectRow('network_type', 'Channel type', [
                    ['standard', 'Standard (scheduled TV channel)'],
                    ['music', 'Music (random audio rotation with art overlay)'],
                    ['loop', 'Loop (single content folder, plays in rotation)'],
                    ['playlist', 'Playlist (folder shuffle on a real time-anchored schedule — tune-back resumes correctly)'],
                    ['web', 'Web (renders an HTML page on the TV)'],
                    ['streaming', 'Streaming (HLS/DASH stream URLs)'],
                    // Guide + emulator are auto-provisioned only — Guide on
                    // ch 1, emulator slots in the rental pool band. Options
                    // kept (disabled) so editing an existing system-station
                    // shows the right selected value; backend rejects any
                    // POST that tries to create one of these directly.
                    { value: 'guide', label: 'Guide (hardwired — reserved on channel 1)', disabled: true },
                    { value: 'emulator', label: 'Emulator (auto-provisioned by Game Rentals)', disabled: true },
                ], { help: 'Picks the kind of channel this is. The fields below change to match.' })}
                ${boolRow('hidden', 'Hide from channel guide', {
                    help: 'Channel still tunes if you go directly to its number, but it doesn\'t appear in the guide grid.',
                })}
                <div data-types="loop,playlist,web,guide,streaming,music,emulator">
                    ${textareaRow('guide_description', 'Guide description', {
                        placeholder: 'e.g. Punk and post-punk from the 80s and 90s',
                        rows: 2,
                        help: 'Free-form blurb shown on the guide row for this channel. Standard channels show their actual programming on the guide so this is hidden for that type.',
                    })}
                </div>
            `,
        },

        // ---- On-screen banner (every station type) -----------------
        // Cable-TV-style "now showing" banner that fires on tune-in.
        // Applies to every station type — guide / ppv / emulator
        // included — since each type has admin-
        // supplied fallback fields here to drive the banner text.
        // Standard stations also try live now-showing metadata first
        // and fall back to these fields between scheduled blocks.
        // Game-rental slots get their banner fields filled at slot-
        // claim time by the rental engine (console name as title,
        // game name as subtitle), so the admin doesn't fill them in
        // for those.
        {
            id: 'info_banner',
            title: 'On-screen banner',
            types: 'standard,loop,playlist,music,web,streaming,guide,emulator',
            html: () => `
                <div class="sf-help" style="margin: -0.3em 0 0.7em 0;">
                    Shown briefly when someone tunes to this channel. Modeled on a cable-TV "now showing" banner.
                    <span class="sf-types-standard">For this standard station, the title + subtitle below are used as fallback when live show metadata isn't available (e.g. between scheduled blocks).</span>
                    <span class="sf-types-loop sf-types-music sf-types-web sf-types-streaming sf-types-guide">For this station type, the title + subtitle below are always shown (this type doesn't carry per-program episode metadata).</span>
                    <span class="sf-types-emulator">Game-rental slots populate these automatically at rental time (console as title, game as subtitle); fill in here only if you want a default for an idle slot.</span>
                </div>
                ${textRow('channel_logo', 'Channel logo', {
                    placeholder: 'e.g. runtime/channel_logos/testnbc.png',
                    browse: 'runtime/channel_logos',
                    browseFile: true,
                    browseExtensions: 'png,jpg,jpeg,webp,gif',
                    upload: true,
                    help: 'Image shown on the left side of the banner. Square or 16:9 looks best — the banner crops to fit. Recommended size: 1280×720. Click Upload to drop in a new logo from your computer; it lands in runtime/channel_logos/. Delete puts an uploaded logo you no longer want away (not while another station uses it).',
                })}
                <div class="sf-grid-2">
                    ${textRow('info_banner_title', 'Banner title (fallback)', {
                        placeholder: 'Defaults to channel name',
                        help: 'Top line of the banner. Leave blank to use the channel name.',
                    })}
                    ${textRow('info_banner_subtitle', 'Banner subtitle', {
                        placeholder: 'e.g. All punk, all the time',
                        help: 'Second line. Optional.',
                    })}
                </div>
            `,
        },

        // ---- 3. Scheduling defaults (standard only) ---------------
        {
            id: 'scheduling',
            title: 'Scheduling',
            types: 'standard',
            html: () => `
                <div class="sf-help" style="margin: -0.3em 0 0.7em 0;">
                    These are defaults for every slot on this station. Individual slots on the
                    <a href="/static/schedule.html" style="color:#58a6ff;">Schedule page</a> can override any of them.
                </div>
                <div class="sf-grid-2">
                    ${numberRow('schedule_offset', 'Schedule offset (minutes)', {
                        placeholder: '0',
                        help: 'Push every slot start time later by this many minutes. Useful for staggered programming.',
                    })}
                    ${selectRow('break_strategy', 'Commercial break placement', [
                        ['standard', 'Standard (between segments)'],
                        ['end', 'End (all breaks at the end)'],
                        ['center', 'Center (all breaks in the middle)'],
                    ])}
                </div>
                <div class="sf-grid-2">
                    ${numberRow('break_duration', 'Break length (seconds)', {
                        min: 0,
                        placeholder: '120',
                        help: 'Target duration of each commercial break. Picker fits commercials to this.',
                    })}
                    ${selectRow('commercials', 'Commercials', [
                        ['classic', 'Classic breaks'],
                        ['on_grid', 'No commercials, on the grid'],
                        ['back_to_back', 'No commercials, back to back'],
                    ], {
                        help: 'Classic breaks: ad breaks, shows on the half hour (the default). No commercials, on the grid: shows still start on :00/:30 and each episode plays straight through; the rest of the slot is a few bumps, the Station ID, then the Coming Up card. No commercials, back to back: episodes play one after another off the grid with only the Coming Up card between them (standard stations); time no episode fits gets bumps, the Station ID and the Coming Up card, and a scheduled show can start at its time or around it. Takes effect at the next schedule rebuild.',
                    })}
                </div>
                <div class="sf-grid-2">
                    ${selectRow('break_mode', 'Break quality mode', [
                        ['scheduled', 'Scheduled (always fill breaks)'],
                        ['natural', 'Natural (proven break points only)'],
                        ['end', 'Commercials at the end (no mid-show breaks)'],
                    ], {
                        help: 'Natural: a mid-show break is only placed where the fingerprint intro, the LLM break judge, or a high-confidence scene cut proves a seam — otherwise the show plays uninterrupted and the commercial pod airs after it. Commercials at the end: every show on this station plays straight through and the whole pod airs at the end of its block (HBO-style). A single show can also be set this way on its own page, on any station. Takes effect on the next schedule regeneration.',
                    })}
                    ${numberRow('natural_breaks_min_confidence', 'Natural mode confidence floor', {
                        min: 0, max: 1, step: 0.05,
                        placeholder: '0.7',
                        help: 'Detector confidence a scene cut needs to qualify in Natural mode. 0.85 = very strict, 0.5 = loose. LLM act-break verdicts and fingerprint intro boundaries always qualify.',
                    })}
                    ${boolRow('coming_up_bumper', 'Coming Up Next bumper', {
                        help: 'Play a dynamic "Coming Up Next" promo (channel logo + now/next/later) at the end of each program, in place of end-of-block filler. Takes effect on the next schedule regeneration.',
                    })}
                    ${boolRow('mid_show_promo', 'Mid-show promo', {
                        help: 'Also open the last commercial break inside each show (shows with 2+ breaks) with the same Coming Up Next card, like a network\'s "stay tuned" before the final act. Needs the Coming Up Next bumper on. Takes effect on the next schedule regeneration.',
                    })}
                    ${boolRow('squeeze_credits', 'Squeeze credits', {
                        help: 'When an episode\'s end credits start, shrink them into a box and show what\'s up next around it — the cable look of the late 90s and 2000s.',
                    })}
                    ${boolRow('overrun_bleed', 'Run long and catch up', {
                        defaultTrue: true,
                        help: 'An episode a few minutes past its slot keeps it; the next show starts a little late and makes the time up out of its commercials, back on the grid by the next hour. Off: the long episode takes the next slot instead. Takes effect on the next schedule regeneration.',
                    })}
                </div>
                <!-- Phase 6a §11 LOCKED 2026-05-10. Per-station
                     override of main_config.fallback_tag_id. Picker
                     options populated async from /tags after form
                     hydration; see populateFallbackTagSelect().
                     The legacy fallback_tag text input that lived
                     here was a leftover from the original scheduler (V1
                     scheduler era); removed 2026-05-10 since Krevon
                     no longer uses that mechanism. NOTE: do NOT add
                     backticks inside this HTML comment — this string
                     is a JS template literal; backticks would
                     terminate it mid-comment and blank the form. -->
                <div class="sf-field" data-field-row="fallback_tag_id">
                    <label>Fallback content tag</label>
                    <select data-field="fallback_tag_id" data-fallback-tag-select>
                        <option value="">— Use global default —</option>
                    </select>
                    <div class="sf-help">
                        Per-station override of the global fallback set
                        on Admin → Features. The schedule generator
                        picks from this tag's pool whenever a cell
                        would otherwise emit unauthored off-air (empty
                        day_block, picker exhaustion, displaced
                        override slot). Authored off-air
                        (<code>event=offair</code> /
                        <code>event=signoff</code>) stays. Leave
                        unset to inherit the global default.
                    </div>
                </div>
            `,
        },

        // ---- Music videos (music-video-capable channel types) -----
        {
            id: 'music_video_info_section',
            title: 'Music videos',
            types: 'standard,playlist,loop,music',
            html: () => `
                <div class="sf-help" style="margin: -0.3em 0 0.7em 0;">
                    For channels that play music videos (e.g. a music-television-style
                    playlist). When on, items classified as music videos
                    show a music-television-style lower-third (song / artist / album /
                    label / director) for the first and last 15 seconds;
                    specials and interstitials show nothing. Metadata is
                    auto-fetched (IMVDb + MusicBrainz) by the background
                    music-video enricher.
                </div>
                ${boolRow('music_video_info', 'Music video info strap', {
                    help: 'Enable the music-television-style info strap for the music videos on this channel.',
                })}
                <div class="sf-field">
                    <div id="mv-enrich-status" class="sf-help"
                         style="margin-bottom:0.4em;">—</div>
                    <button type="button" id="mv-reenrich-btn"
                            class="p-btn p-btn-outline">Re-enrich music videos</button>
                    <span id="mv-reenrich-feedback" class="sf-help"
                          style="margin-left:0.6em;"></span>
                    <div class="sf-help" style="margin-top:0.3em;">
                        New videos enrich automatically. Use this to re-pull
                        videos still missing info (e.g. label/album that timed
                        out) — it re-opens them for the background enricher.
                    </div>
                </div>
            `,
        },

        // ---- Commercial pools (standard only) ---------------------
        // Lets a station opt into specific subfolders of the
        // commercials library (e.g. "80s", "kids") instead of the
        // default everything-goes-everywhere behavior. The root
        // ("default") pool is checked by default; operators can
        // opt out of it as long as at least one subfolder pool is
        // selected (and the station isn't commercial-free).
        // Loop stations are implicitly commercial-free — they
        // just play their folder.
        {
            id: 'commercial_pools',
            title: 'Commercial pools',
            types: 'standard',
            html: () => `
                <div class="sf-help" style="margin: 0 0 0.7em 0;">
                    Pools are top-level subfolders inside your commercials directory. Check the ones this station may draw from.
                    The <strong>default</strong> pool (files at the root of the commercials directory) is included by default;
                    you can uncheck it if at least one other pool is selected.
                </div>
                <div data-commercial-pools-container>
                    <div class="sf-help" style="font-style:italic;">Loading pools…</div>
                </div>
            `,
        },

        // ---- 4. Off-air & sign-off (standard only) ----------------
        // Loop stations don't sign off — they're literally a folder
        // of videos played on repeat — so this section is hidden for
        // them.
        {
            id: 'offair',
            title: 'Off-air & sign-off',
            types: 'standard',
            html: () => `
                <div class="sf-grid-2">
                    ${textRow('standby_image', 'Standby image', {
                        placeholder: 'e.g. runtime/standby.png',
                        browse: 'runtime',
                        browseFile: true,
                        browseExtensions: 'png,jpg,jpeg,webp,gif',
                        help: 'Shown briefly when tuning before content loads.',
                    })}
                    ${textRow('off_air_video', 'Off-air video', {
                        placeholder: 'e.g. runtime/off_air_pattern.mp4',
                        browse: 'runtime',
                        browseFile: true,
                        browseExtensions: 'mp4,mov,mkv,webm,avi',
                        help: 'Looped during scheduled off-air slots (test pattern, snow, etc.).',
                    })}
                </div>
                <div class="sf-grid-2">
                    ${textRow('sign_off_video', 'Sign-off video', {
                        placeholder: 'e.g. runtime/signoff.mp4',
                        browse: 'runtime',
                        browseFile: true,
                        browseExtensions: 'mp4,mov,mkv,webm,avi',
                        help: 'Plays once at the transition INTO an off-air slot. Falls back to off-air loop after.',
                    })}
                    ${textRow('be_right_back_media', '"Be Right Back" media', {
                        placeholder: 'e.g. runtime/brb.png',
                        browse: 'runtime',
                        browseFile: true,
                        browseExtensions: 'mp4,mov,mkv,webm,avi,png,jpg,jpeg,gif',
                        help: 'Fills the few seconds when a slot\'s programmes end before the slot does. By default a black frame.',
                    })}
                </div>
            `,
        },

        // ---- 5. Web channel ---------------------------------------
        {
            id: 'web',
            title: 'Web channel',
            types: 'web',
            html: () => `
                ${textRow('web_url', 'URL to display', {
                    placeholder: 'e.g. /static/weather/ or https://example.com',
                    help: 'Loaded in a webview when this channel is tuned. Paths starting with "/" are resolved against the server URL — preferred for any URL on the server itself, so it survives host/port changes.',
                })}
                ${textareaRow('web_inject_js', 'Inject JavaScript (after page load)', {
                    placeholder: '/* runs in the webview after web_inject_delay ms */\\ndocument.querySelector(\'#play\').click();',
                    rows: 5,
                    help: 'Useful for auto-clicking buttons (start a player, dismiss a banner, unmute, etc.).',
                })}
                ${numberRow('web_inject_delay', 'Inject delay (ms)', {
                    min: 0,
                    placeholder: '2000',
                    help: 'How long to wait after page load before running the injected JS.',
                })}
            `,
        },

        // ---- 7. Guide channel -------------------------------------
        {
            id: 'guide',
            title: 'Guide channel',
            types: 'guide',
            html: () => `
                <h4 style="color:#c9d1d9; margin: 0 0 0.5em; font-size: 0.95em;">Display</h4>
                <div class="sf-grid-2">
                    ${boolRow('fullscreen', 'Fullscreen', {
                        help: 'When false, width + height below set the window size.',
                    })}
                </div>
                <div class="sf-grid-3">
                    ${numberRow('width', 'Width (px, when not fullscreen)', { min: 100 })}
                    ${numberRow('height', 'Height (px, when not fullscreen)', { min: 100 })}
                    ${numberRow('scroll_speed', 'Scroll speed', { step: 0.1, placeholder: '1.0' })}
                </div>

                <h4 style="color:#c9d1d9; margin: 1.2em 0 0.5em; font-size: 0.95em;">Scaling & fonts</h4>
                <div class="sf-grid-2">
                    ${boolRow('auto_scale', 'Auto-scale UI for display size', {
                        help: 'Recommended ON for any TV display. Computes ui_scale from screen width vs a 1920px baseline so everything stays the same physical size on 4K as on 1080p.',
                    })}
                    ${numberRow('ui_scale', 'Manual UI scale', {
                        step: 0.1, min: 0.1, max: 5,
                        placeholder: '1.0',
                        help: 'Only used when auto_scale is OFF. 1.0 = 1080p baseline; 2.0 = 4K to match physical size.',
                    })}
                </div>
                <div class="sf-grid-2">
                    ${numberRow('schedule_font_size', 'Schedule font size (pt)', {
                        min: 6, max: 96,
                        placeholder: '24',
                        help: 'Base size for show titles in the bottom grid.',
                    })}
                    ${numberRow('network_font_size', 'Channel column font (pt)', {
                        min: 6, max: 96,
                        placeholder: 'follows schedule_font_size',
                        help: 'Channel name + number column. Leave blank to follow Schedule font size.',
                    })}
                </div>

                <h4 style="color:#c9d1d9; margin: 1.2em 0 0.5em; font-size: 0.95em;">Background music</h4>
                <div class="sf-grid-1">
                    ${boolRow('play_sound', 'Play background music')}
                </div>
                ${textRow('sound_to_play', 'Sound file or directory', {
                    placeholder: 'e.g. runtime/guide_audio',
                    browse: 'runtime',
                    browseFileOrDir: true,
                    browseExtensions: 'mp3,m4a,flac,ogg,opus,wav,aac',
                    help: 'A single audio file, or a folder of audio files to shuffle through while the guide is on screen.',
                })}

                <h4 style="color:#c9d1d9; margin: 1.2em 0 0.5em; font-size: 0.95em;">Fallback content</h4>
                <div class="sf-field" data-field-row="fallback_cards" data-paired-list="images,messages"
                     data-browse-default="runtime/guide_images"
                     data-browse-extensions=".png,.jpg,.jpeg,.gif,.webp">
                    <label>Fallback cards (image + text)</label>
                    <div class="sf-help" style="margin: 0 0 0.6em 0;">
                        Shown in the <strong>top half</strong> of the guide when nothing is on. Each card pairs an image with a line of text — image #1 with text #1, image #2 with text #2, and so on. Leave the images empty to show the Krevon card with your text instead. Put your own pictures in <code>runtime/guide_images/</code>. Click + Add to add a card.
                    </div>
                    <div class="sf-paired-rows" data-paired-rows="fallback_cards"></div>
                    <button type="button" class="p-btn p-btn-outline" data-paired-add="fallback_cards" style="font-size:0.85em; margin-top:0.4em;">+ Add card</button>
                </div>
            `,
        },

        // ---- 8. Streaming channel ---------------------------------
        {
            id: 'streaming',
            title: 'Streaming channel',
            types: 'streaming',
            html: () => `
                <div class="sf-field" data-stream-list="streams">
                    <label>Streams</label>
                    <div class="sf-help" style="margin: 0 0 0.6em 0;">
                        One entry per stream. The player rotates through them by <strong>duration</strong>
                        (in seconds) — e.g. 1200 for a 20-minute rotation. Check <strong>∞</strong> on a
                        never-ending livestream so it plays indefinitely instead of rotating.
                        <strong>Title</strong> is an optional admin note so you can tell streams apart
                        in this editor; it's not shown on the TV.
                    </div>
                    <div class="sf-stream-rows" data-stream-rows="streams"></div>
                    <button type="button" class="p-btn p-btn-outline" data-stream-add="streams" style="font-size:0.85em; margin-top:0.4em;">+ Add stream</button>
                </div>
            `,
        },

        // ---- 8b. Emulator channel ---------------------------------
        // Tune-in launches RetroArch fullscreen with the configured
        // core (and optional ROM). Tune-away kills RetroArch via
        // SIGTERM — retroarch's auto-save-on-exit flag preserves
        // progress for the next tune-in. Player boxes need RetroArch
        // + the chosen libretro core installed; ROM folder is synced
        // from master via the library_roots.games category.
        {
            id: 'emulator',
            title: 'Emulator channel',
            types: 'emulator',
            html: () => `
                ${selectRow('emulator_system', 'Console', [
                    ['nes', 'NES'],
                    ['snes', 'SNES — not yet implemented'],
                    ['genesis', 'Sega Genesis — not yet implemented'],
                    ['n64', 'Nintendo 64 — not yet implemented'],
                    ['ps1', 'PlayStation 1 — not yet implemented'],
                ], { help: 'Which retro system this channel plays. Only NES is supported today.' })}
                ${textRow('emulator_core', 'libretro core', {
                    placeholder: 'e.g. nestopia_libretro',
                    help: 'Which emulator core RetroArch uses. Defaults: nestopia_libretro (NES), snes9x_libretro (SNES). The core must be installed on every player.',
                })}
                ${textRow('emulator_rom_dir', 'ROM directory', {
                    placeholder: 'e.g. …/games/nes',
                    help: 'Folder of ROM files. Synced to every player. On tune-in, RetroArch\'s menu lets you pick from these.',
                })}
                ${textRow('emulator_rom', 'Single ROM (optional)', {
                    placeholder: 'e.g. Super Mario Bros.nes',
                    help: 'Set to pin this channel to one specific game — tune-in launches straight into the ROM, skipping the picker. Leave blank for pick-a-game-from-folder behavior.',
                })}
                <!-- emulator_persist_state intentionally NOT exposed.
                     Player runtime defaults it to false; tuning between
                     emulator channels always starts fresh. Saving via
                     in-game battery-backed SRAM / password systems is
                     the canonical way to preserve progress. Backlogged
                     as a possible future option — see
                     backlog/games_controllers.md. -->
            `,
        },

        // ---- 9b. Live TV (browser stream) override --------------
        // Standard + playlist channels go through the live TV HLS
        // broadcaster (see livetv/channels filter in api/livetv.py).
        // Three-state override of the global multi-aspect default
        // lets operators flip the whole fleet on, then pin specific
        // stations off (a show that is always 4:3, no benefit) — or vice
        // versa. Useful for playlist channels too: a music-television-style
        // playlist that mixes 4:3 archived clips with 16:9 modern
        // ones benefits from the same per-segment aspect routing
        // that mixed-aspect standard channels get.
        {
            id: 'livetv',
            title: 'Live TV (browser stream)',
            collapsedByDefault: true,
            types: 'standard,playlist',
            html: () => `
                <div class="sf-field" data-field-row="livetv_multi_aspect">
                    <label>Multi-aspect stream</label>
                    <select data-field="livetv_multi_aspect" data-type="tristate-bool">
                        <option value="">— Use global default —</option>
                        <option value="true">Always on (force multi-aspect)</option>
                        <option value="false">Always off (force single-aspect)</option>
                    </select>
                    <div class="sf-help">Plays 16:9 and 4:3 content without black bars between them — useful for stations that mix widescreen shows with 4:3 commercials. Doubles encoder CPU on this channel. Defaults to the global setting on the Live TV page; this overrides it for just this station.</div>
                </div>
            `,
        },

        // ---- 10. Content source (advanced-leaning) ---------------
        // Moved below Display and collapsed by default — standard
        // channels never need to touch it (they draw from library_roots)
        // and loop users who DO care can expand it on demand.
        {
            id: 'content',
            title: 'Content source',
            types: 'standard,loop,playlist,music',
            collapsedByDefault: true,
            html: () => `
                <div class="sf-types-loop sf-types-music">
                    ${textRow('content_dir', 'Content directory', {
                        placeholder: 'e.g. …/music/80s',
                        browse: true,
                        help: 'Folder the channel plays from. Every audio/video file under this path is in rotation.',
                    })}
                </div>
                <div class="sf-help sf-types-standard" style="margin: 0 0 0.9em 0;">
                    Standard channels draw from the universal library
                    (configured in <a href="/static/library.html" style="color:var(--p-accent);">Library → Roots</a>).
                    Their programmes come from the Lineup; the bump folder below picks their bumps.
                </div>
                <div class="sf-help sf-types-music" style="margin: 0 0 0.9em 0;">
                    Music channels play random audio from a subfolder of the music library
                    (<a href="/static/library.html" style="color:var(--p-accent);">Library → Roots</a>).
                    Standard layout is <code>music/&lt;Category&gt;/&lt;Artist&gt;/&lt;Album&gt;/&lt;track&gt;.mp3</code> —
                    point this at any level of that tree (the whole music library, a genre folder, one artist, one album).
                </div>
                <div class="sf-help sf-types-loop" style="margin: 0 0 0.9em 0;">
                    Loop channels play every video file in the chosen folder, repeatedly.
                    Always commercial-free, always video-only — no schedule, no bumps, no commercials.
                </div>
                <div class="sf-types-loop">
                    ${boolRow('loop_shuffle', 'Shuffle play order', {
                        help: 'When off (default), files play in alphabetical order — useful for episodic content where sequence matters. When on, the order is randomized each time the channel is tuned.',
                    })}
                </div>

                <!-- Playlist: time-anchored shuffle from a folder.
                     Different from Loop in that it generates a real
                     schedule (so tune-away/back resumes correctly)
                     and supports overrides + optional bumps. -->
                <div class="sf-types-playlist">
                    <div class="sf-help" style="margin: 0 0 0.9em 0;">
                        Playlist channels shuffle every video in the chosen folder (and all subfolders) on a real time-anchored schedule.
                        Tune away and back — you'll be where the channel actually is, not back at the start.
                        Selection prefers least-played files so everything cycles through evenly over time.
                        Variable-length blocks back-to-back; no commercials, no off-air gaps.
                        Bumps optional with a configurable cadence.
                    </div>
                    ${textRow('playlist_dir', 'Playlist folder', {
                        placeholder: 'e.g. shows/My Random Mix',
                        browse: true,
                        help: 'Path RELATIVE to a media root (configured in Library → Roots). All videos in this folder + all subfolders are eligible. Must be inside an indexed media root so the library scanner picks them up.',
                    })}
                    ${boolRow('playlist_bumps_enabled', 'Inject bumps between videos', {
                        help: 'When on, station bumps play between videos at the cadence below. Default off — pure back-to-back.',
                    })}
                    ${numberRow('playlist_bump_cadence_minutes', 'Minutes between bumps', {
                        min: 1, max: 240,
                        placeholder: '30',
                        help: 'Minimum minutes between bumps. Bumps only land between videos, never mid-video. Typical: 15, 30, 60.',
                    })}
                </div>
                <div class="sf-types-standard sf-types-playlist">
                    ${textRow('bump_dir', 'Bump folder', {
                        placeholder: 'e.g. AfterHours',
                        help: 'A folder in your bumps library: the channel plays only the bumps in it. Standard channels: leave empty to use the folder named after the channel, or every bump if there is none. Playlist channels: needed when bumps are on.',
                    })}
                </div>
            `,
        },
    ];

    // ----------------------------------------------------------
    // Render
    // ----------------------------------------------------------

    function render(stationConfig) {
        currentConfig = stationConfig || { station_conf: {} };
        const root = document.getElementById('station-form-root');
        if (!root) return;

        const html = SECTIONS.map(s => {
            const open = s.collapsedByDefault ? '' : 'open';
            const typesAttr = s.types ? ` data-types="${s.types}"` : '';
            return `
                <details class="sf-section"${typesAttr} ${open}>
                    <summary>${escHtml(s.title)}</summary>
                    <div class="sf-section-body">
                        ${s.html()}
                    </div>
                </details>`;
        }).join('');

        root.innerHTML = html;
        linkLabels(root);
        wireFieldHandlers();
        populateFields();
        applyTypeAwareVisibility();
        // Async — pools come from the API; don't block the initial paint.
        renderCommercialPools();
        // Async — Phase 6a §11 fallback content tag dropdown.
        // Populates Custom + Genres optgroups from /tags. Doesn't
        // block paint; the field stays usable with just the
        // "(default)" option until the fetch resolves.
        populateFallbackTagSelect();
        // Async — music-video enrichment status + re-enrich button (only
        // present on music-video-capable station types).
        wireMusicVideoControls();
        // Initial paint isn't a user edit
        setDirty(false);
    }

    async function wireMusicVideoControls() {
        const statusEl = document.getElementById('mv-enrich-status');
        const btn = document.getElementById('mv-reenrich-btn');
        if (!statusEl || !btn) return;   // section not rendered for this type
        const name = (currentConfig && currentConfig.station_conf
                      && currentConfig.station_conf.network_name) || '';
        async function loadStatus() {
            if (!name) {
                statusEl.textContent = 'Save the station first to see enrichment status.';
                return;
            }
            try {
                const r = await fetch('/library/music-videos/status?network_name='
                                      + encodeURIComponent(name));
                if (!r.ok) { statusEl.textContent = ''; return; }
                const s = await r.json();
                statusEl.textContent =
                    `Enriched ${s.evaluated}/${s.total} — ${s.music_videos} `
                    + `music videos, ${s.not_mv} non-music, ${s.complete} with full info.`;
            } catch (e) { statusEl.textContent = ''; }
        }
        btn.onclick = async () => {
            const fb = document.getElementById('mv-reenrich-feedback');
            if (!name) { if (fb) fb.textContent = 'Save the station first.'; return; }
            btn.disabled = true; const orig = btn.textContent;
            btn.textContent = 'Re-enriching…';
            try {
                const r = await fetch('/library/music-videos/re-enrich', {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({ network_name: name }),
                });
                const j = await r.json().catch(() => ({}));
                if (fb) fb.textContent = r.ok
                    ? `Re-opened ${j.reset} videos for the enricher.`
                    : (j.detail || 'Failed.');
            } catch (e) {
                if (fb) fb.textContent = 'Failed: ' + e;
            } finally {
                btn.disabled = false; btn.textContent = orig; loadStatus();
            }
        };
        loadStatus();
    }

    function wireFieldHandlers() {
        const root = document.getElementById('station-form-root');
        // Field change → patch config
        root.querySelectorAll('[data-field]').forEach(el => {
            const event = el.tagName === 'SELECT' || el.type === 'checkbox' ? 'change' : 'input';
            el.addEventListener(event, () => {
                const key = el.getAttribute('data-field');
                const type = el.getAttribute('data-type');
                let value;
                if (el.type === 'checkbox') {
                    value = el.checked;
                } else if (type === 'number') {
                    const raw = el.value.trim();
                    value = raw === '' ? '' : Number(raw);
                    if (raw !== '' && Number.isNaN(value)) return; // ignore garbage
                } else if (type === 'list-of-strings') {
                    const lines = el.value.split('\n').map(s => s.trim()).filter(Boolean);
                    value = lines.length ? lines : '';
                } else if (type === 'bool') {
                    value = el.checked;
                } else if (type === 'tristate-bool') {
                    // Three-option select: '' (default), 'true', 'false'.
                    // Empty string → patchValue clears the key so the
                    // station follows the global default. The other two
                    // round-trip as actual booleans, not strings, so
                    // server-side `bool(station.get(key))` works (Python
                    // bool('false') is True; we'd ship the wrong default
                    // if we left the value as a string).
                    if (el.value === 'true') value = true;
                    else if (el.value === 'false') value = false;
                    else value = '';
                } else {
                    value = el.value;
                }
                patchValue(key, value);
                // The flag the rest of Krevon reads follows the setting.
                if (key === 'commercials') {
                    patchValue('commercial_free', value === 'on_grid' || value === 'back_to_back');
                }
                if (key === 'network_type') applyTypeAwareVisibility();
                window.StationForm._mirrorToMonaco();
            });
        });
        // Browse buttons → open directory or file picker depending on
        // the button's data-browse-mode (defaults to "dir" for back-
        // compat). File mode lets the user pick a single file (e.g.
        // standby.png, off_air_pattern.mp4) instead of being limited
        // to directories — which used to force users to type filenames
        // by hand from the placeholder text and frequently mistyped.
        root.querySelectorAll('[data-browse-target]').forEach(btn => {
            btn.addEventListener('click', () => {
                const target = btn.getAttribute('data-browse-target');
                const defaultPath = btn.getAttribute('data-browse-default') || '';
                const mode = btn.getAttribute('data-browse-mode') || 'dir';
                const ext = btn.getAttribute('data-browse-extensions') || '';
                if (mode === 'file') {
                    openTextFieldFilePicker(target, defaultPath, ext);
                } else if (mode === 'file_or_dir') {
                    openTextFieldFileOrDirPicker(target, defaultPath, ext);
                } else {
                    openDirectoryPicker(target, defaultPath);
                }
            });
        });

        // Upload buttons → trigger a hidden file input, POST the
        // chosen file to /system/channel_logos/upload, write the
        // returned master-relative path back into the matching
        // text field.
        root.querySelectorAll('[data-upload-target]').forEach(btn => {
            btn.addEventListener('click', () => {
                const target = btn.getAttribute('data-upload-target');
                _triggerLogoUpload(target);
            });
        });

        // Delete buttons → put the uploaded logo in the field away
        // (runtime/channel_logos/.Trash) and clear the field.
        root.querySelectorAll('[data-delete-logo]').forEach(btn => {
            btn.addEventListener('click', () => _deleteLogo(btn.getAttribute('data-delete-logo')));
        });

        // File-list editor: delegated handlers for input edits, browse
        // (file mode), remove, and add. Delegated because rows are
        // re-rendered any time the underlying array changes.
        // Commercial-pool checkboxes + Select all/none buttons.
        // Delegated because the section is async-rendered and re-
        // renders on every toggle.
        root.addEventListener('change', (e) => {
            const poolCb = e.target.closest('[data-pool-name]');
            if (poolCb) {
                _onPoolCheckboxChange(poolCb);
            }
        });
        root.addEventListener('click', (e) => {
            if (e.target.closest('[data-pool-select-all]')) {
                e.preventDefault();
                _onPoolSelectAll();
            } else if (e.target.closest('[data-pool-select-none]')) {
                e.preventDefault();
                _onPoolSelectNone();
            }
        });

        root.addEventListener('input', (e) => {
            const flInp = e.target.closest('[data-file-list-input]');
            if (flInp) {
                const key = flInp.getAttribute('data-file-list-input');
                const index = parseInt(flInp.getAttribute('data-index'), 10);
                setFileListValue(key, index, flInp.value);
                window.StationForm._mirrorToMonaco();
                return;
            }
            const pairedImg = e.target.closest('[data-paired-img]');
            const pairedTxt = e.target.closest('[data-paired-txt]');
            if (pairedImg || pairedTxt) {
                const inp = pairedImg || pairedTxt;
                const rowKey = inp.getAttribute(pairedImg ? 'data-paired-img' : 'data-paired-txt');
                const kind = pairedImg ? 'img' : 'txt';
                const index = parseInt(inp.getAttribute('data-index'), 10);
                setPairedValue(rowKey, kind, index, inp.value);
                window.StationForm._mirrorToMonaco();
                return;
            }
            const streamInp = e.target.closest('[data-stream-field]');
            if (streamInp) {
                const key = streamInp.getAttribute('data-stream-key');
                const index = parseInt(streamInp.getAttribute('data-index'), 10);
                const field = streamInp.getAttribute('data-stream-field');
                setStreamField(key, index, field, streamInp.value);
                window.StationForm._mirrorToMonaco();
                return;
            }
        });
        root.addEventListener('click', (e) => {
            const browseBtn = e.target.closest('[data-file-list-browse]');
            const removeBtn = e.target.closest('[data-file-list-remove]');
            const addBtn = e.target.closest('[data-file-list-add]');
            if (browseBtn) {
                const key = browseBtn.getAttribute('data-file-list-browse');
                const index = parseInt(browseBtn.getAttribute('data-index'), 10);
                openFilePicker(key, index);
                return;
            }
            if (removeBtn) {
                const key = removeBtn.getAttribute('data-file-list-remove');
                const index = parseInt(removeBtn.getAttribute('data-index'), 10);
                removeFileListRow(key, index);
                return;
            }
            if (addBtn) {
                const key = addBtn.getAttribute('data-file-list-add');
                addFileListRow(key);
                return;
            }
            const pairedBrowse = e.target.closest('[data-paired-browse]');
            const pairedRemove = e.target.closest('[data-paired-remove]');
            const pairedAdd = e.target.closest('[data-paired-add]');
            if (pairedBrowse) {
                const rowKey = pairedBrowse.getAttribute('data-paired-browse');
                const index = parseInt(pairedBrowse.getAttribute('data-index'), 10);
                openPairedFilePicker(rowKey, index);
                return;
            }
            if (pairedRemove) {
                const rowKey = pairedRemove.getAttribute('data-paired-remove');
                const index = parseInt(pairedRemove.getAttribute('data-index'), 10);
                removePairedRow(rowKey, index);
                return;
            }
            if (pairedAdd) {
                const rowKey = pairedAdd.getAttribute('data-paired-add');
                addPairedRow(rowKey);
                return;
            }
            const streamAdd = e.target.closest('[data-stream-add]');
            const streamRemove = e.target.closest('[data-stream-remove]');
            if (streamAdd) {
                addStreamRow(streamAdd.getAttribute('data-stream-add'));
                return;
            }
            if (streamRemove) {
                const key = streamRemove.getAttribute('data-stream-remove');
                const index = parseInt(streamRemove.getAttribute('data-index'), 10);
                removeStreamRow(key, index);
                return;
            }
            const streamForever = e.target.closest('[data-stream-forever]');
            if (streamForever) {
                const key = streamForever.getAttribute('data-stream-forever');
                const index = parseInt(streamForever.getAttribute('data-index'), 10);
                toggleStreamForever(key, index, streamForever.checked);
                return;
            }
        });
    }

    // ----------------------------------------------------------
    // Commercial pools — async-loaded checkbox section.
    // ----------------------------------------------------------
    // Cached pool list — fetched once per render() pass; kept across
    // re-renders within the same page lifecycle so toggling network_type
    // or editing other fields doesn't re-hit the API. Cleared on
    // setConfig() so a freshly-loaded station picks up any new pools
    // added to disk between visits.
    let _poolsCache = null;

    async function loadCommercialPools(forceRefresh = false) {
        if (_poolsCache && !forceRefresh) return _poolsCache;
        try {
            const res = await fetch('/library/commercial-pools');
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const data = await res.json();
            // Hide calendar-managed pools from station-level selection
            // — those are auto-injected by Pool Calendar rules and
            // shouldn't be available for double-selection here.
            // Pool Calendar admin page sees the unfiltered list.
            const all = Array.isArray(data.pools) ? data.pools : [];
            // Occasion pools air only through Pool Calendar rules — never per station.
            _poolsCache = all.filter(p => !p.is_calendar_managed && !p.is_occasion);
        } catch (e) {
            console.error('Failed to load commercial pools:', e);
            _poolsCache = [];
        }
        return _poolsCache;
    }

    // Phase 6a §11 LOCKED 2026-05-10 — populate the per-station
    // fallback content tag dropdown from /tags. Runs after
    // populateFields() so the saved value can be selected once
    // the option exists. When the tag list fetch fails the field
    // gracefully degrades to just the "— Use global default —"
    // option (operator can clear via the global default still).
    async function populateFallbackTagSelect() {
        const sel = document.querySelector(
            '[data-fallback-tag-select]'
        );
        if (!sel) return;
        try {
            const [customRes, genreRes] = await Promise.all([
                fetch('/tags?is_genre=false&is_system=false').then(r => r.json()),
                fetch('/tags?is_genre=true').then(r => r.json()),
            ]);
            const custom = (customRes && customRes.tags) || [];
            const genres = (genreRes && genreRes.tags) || [];
            // Keep the leading "— Use global default —" option;
            // append optgroups after it.
            let html = sel.querySelector('option[value=""]').outerHTML;
            if (custom.length) {
                html += '<optgroup label="Custom tags">';
                for (const t of custom) {
                    html +=
                        `<option value="${escHtml(t.id)}">` +
                        `${escHtml(t.name || t.id)}</option>`;
                }
                html += '</optgroup>';
            }
            if (genres.length) {
                html += '<optgroup label="Genres">';
                for (const t of genres) {
                    html +=
                        `<option value="${escHtml(t.id)}">` +
                        `${escHtml(t.name || t.id)}</option>`;
                }
                html += '</optgroup>';
            }
            sel.innerHTML = html;
            // Re-apply the saved value (populateFields ran with the
            // empty option list, so the saved UUID didn't match
            // anything and the select fell back to the empty option).
            const conf = (currentConfig && currentConfig.station_conf) || {};
            const saved = conf.fallback_tag_id;
            if (saved) sel.value = String(saved);
        } catch (e) {
            // Defensive: leave the field with just "— default —"
            // if the tag list can't be loaded. Operator can still
            // edit the JSON directly via the advanced editor.
            console.warn('populateFallbackTagSelect failed:', e);
        }
    }


    async function renderCommercialPools() {
        const wrap = document.getElementById('station-form-root')
            ?.querySelector('[data-commercial-pools-container]');
        if (!wrap) return;
        const pools = await loadCommercialPools();
        const conf = ensureStationConf();

        // Selection state. Three cases:
        //   - missing key → "all" (back-compat); show every subfolder
        //                    pool as checked
        //   - empty array → "explicit none" (only root-level / default
        //                    pool); subfolder checkboxes all unchecked
        //   - non-empty array → exactly those subfolder pools
        const hasKey = Object.prototype.hasOwnProperty.call(conf, 'commercial_pools');
        const selected = Array.isArray(conf.commercial_pools) ? conf.commercial_pools : [];
        const subfolderPools = pools.filter(p => !p.is_root);

        // Surface dead pool refs (in saved config but no longer on disk).
        const knownNames = new Set(subfolderPools.map(p => p.name));
        const deadRefs = selected.filter(name => !knownNames.has(name));

        if (!pools.length) {
            wrap.innerHTML = `
                <div class="sf-help" style="font-style:italic;">
                    No commercials found in the library yet. Add some files under your commercials directory and rebuild the library.
                </div>`;
            return;
        }

        const excludeDefault = !!conf.commercial_pools_exclude_default;
        const subfolderSelectedCount = subfolderPools.filter(p =>
            !hasKey ? true : selected.includes(p.name)
        ).length;
        // The default pool can be unchecked only when at least one
        // subfolder pool is selected (and the station isn't
        // commercial-free, but that hides this section entirely).
        // Otherwise the row stays disabled to prevent zero-pool state.
        const defaultUnlockable = subfolderSelectedCount > 0;

        const isPoolChecked = (p) => {
            if (p.is_root) return !excludeDefault;
            if (!hasKey) return true;               // back-compat: all
            return selected.includes(p.name);
        };

        // Quick-pick toolbar (Select all / Select none) — only shown
        // when there are subfolder pools to act on.
        let html = '';
        if (subfolderPools.length) {
            html += `
                <div style="display:flex; gap:0.4em; margin-bottom:0.6em;">
                    <button type="button" class="p-btn p-btn-outline" data-pool-select-all
                            style="padding:0.3em 0.8em; font-size:0.9em;">Select all</button>
                    <button type="button" class="p-btn p-btn-outline" data-pool-select-none
                            style="padding:0.3em 0.8em; font-size:0.9em;">Select none</button>
                </div>
            `;
        }

        // Pool rows. The site theme sets `appearance: none` globally
        // on <input>, which strips the native checkbox UI entirely
        // (no checkmark draws even when state is correct). Force it
        // back to native + size up + accent-color so the user can
        // actually see what's checked.
        const cbStyle = 'appearance:auto !important; -webkit-appearance:auto !important; width:18px; height:18px; accent-color:#58a6ff; flex-shrink:0; margin:0;';
        for (const p of pools) {
            const checked = isPoolChecked(p);
            // Root row is locked checked when no subfolder pool is
            // selected (avoids zero-pool state). Otherwise it's
            // freely toggleable.
            const disabled = (p.is_root && !defaultUnlockable) ? 'disabled' : '';
            const lockNote = p.is_root
                ? (defaultUnlockable
                    ? `<span class="sf-help" style="margin:0; font-style:italic;">— root-level commercials (uncheck to opt out)</span>`
                    : `<span class="sf-help" style="margin:0; font-style:italic;">— always included unless another pool is selected</span>`)
                : '';
            const rowBg = checked ? 'background:rgba(88,166,255,0.08);' : '';
            html += `
                <label style="display:flex; align-items:center; gap:0.6em; padding:0.45em 0.6em; border-radius:4px; margin-bottom:0.2em; ${rowBg} ${p.is_root ? 'cursor:default;' : 'cursor:pointer;'}">
                    <input type="checkbox"
                           data-pool-name="${escHtml(p.name)}"
                           style="${cbStyle}"
                           ${checked ? 'checked' : ''}
                           ${disabled}>
                    <span style="font-weight:500;">${escHtml(p.name)}</span>
                    <span class="sf-help" style="margin:0;">(${p.count})</span>
                    ${lockNote}
                </label>
            `;
        }

        if (deadRefs.length) {
            html += `
                <div style="margin-top:0.7em; padding:0.5em 0.7em; background:#3d2c1c; border:1px solid #b58a45; border-radius:4px;">
                    <div style="color:#ffb454; font-weight:600; margin-bottom:0.3em;">⚠ Pools no longer on disk</div>
                    <div class="sf-help" style="margin:0;">
                        This station references ${deadRefs.length === 1 ? 'a pool' : 'pools'} that no longer exist:
                        <code>${deadRefs.map(escHtml).join('</code>, <code>')}</code>.
                        ${deadRefs.length === 1 ? 'It' : 'They'} will be silently skipped at schedule time.
                        Click <strong>Select all</strong> or <strong>Select none</strong> to clear ${deadRefs.length === 1 ? 'it' : 'them'}.
                    </div>
                </div>
            `;
        }
        wrap.innerHTML = html;
    }

    // Persist a new subfolder selection. We collapse "all subfolder pools
    // checked" down to "missing key" so the saved JSON is minimal AND so
    // newly-added pools (added on disk later) are auto-included — matches
    // the back-compat default behavior.
    //
    // Stale entries (pools no longer in the cache — could be deleted on
    // disk OR newly calendar-managed and filtered out of the display) get
    // dropped here on any save through the UI. Picker is tolerant of
    // either case so the user-visible difference is just "the array
    // gets cleaner over time."
    function _writeSubfolderSelection(names) {
        const conf = ensureStationConf();
        const subfolderPools = (_poolsCache || []).filter(p => !p.is_root);
        const allNames = subfolderPools.map(p => p.name);
        const validNames = names.filter(n => allNames.includes(n));
        const isAll = allNames.length > 0 && allNames.every(n => validNames.includes(n));
        if (isAll) {
            // Back to back-compat default: omit the key entirely.
            delete conf.commercial_pools;
        } else {
            // Sort for stable JSON (keeps diffs clean).
            conf.commercial_pools = validNames.slice().sort();
        }
        setDirty(true);
        renderCommercialPools();
        window.StationForm._mirrorToMonaco();
    }

    function _onPoolCheckboxChange(target) {
        if (!target.hasAttribute('data-pool-name')) return;
        const conf = ensureStationConf();
        const name = target.getAttribute('data-pool-name');

        // Root pool toggle writes the dedicated exclude flag rather
        // than mutating the subfolder array. Guard the invariant:
        // can only opt out of default when at least one subfolder
        // pool is selected (UI also disables the checkbox in that
        // case but defend against direct calls).
        const rootPool = (_poolsCache || []).find(p => p.is_root && p.name === name);
        if (rootPool) {
            const subfolderPools = (_poolsCache || []).filter(p => !p.is_root);
            const hasKey = Object.prototype.hasOwnProperty.call(conf, 'commercial_pools');
            const selectedSubfolders = hasKey
                ? (Array.isArray(conf.commercial_pools) ? conf.commercial_pools : [])
                : subfolderPools.map(p => p.name);
            if (!target.checked && selectedSubfolders.length === 0) {
                target.checked = true;
                return;
            }
            if (target.checked) {
                delete conf.commercial_pools_exclude_default;
            } else {
                conf.commercial_pools_exclude_default = true;
            }
            setDirty(true);
            renderCommercialPools();
            window.StationForm._mirrorToMonaco();
            return;
        }

        const subfolderPools = (_poolsCache || []).filter(p => !p.is_root);
        const allNames = subfolderPools.map(p => p.name);
        const hasKey = Object.prototype.hasOwnProperty.call(conf, 'commercial_pools');
        // Starting set: explicit list if present, else "all" (back-compat).
        const cur = hasKey
            ? (Array.isArray(conf.commercial_pools) ? conf.commercial_pools.slice() : [])
            : allNames.slice();
        const idx = cur.indexOf(name);
        if (target.checked && idx === -1) cur.push(name);
        if (!target.checked && idx !== -1) cur.splice(idx, 1);

        // Invariant: if unchecking the last subfolder pool would
        // leave zero pools selected (default already opted out),
        // auto-restore the default to avoid an empty-pool state.
        if (cur.length === 0 && conf.commercial_pools_exclude_default) {
            delete conf.commercial_pools_exclude_default;
        }

        _writeSubfolderSelection(cur);
    }

    function _onPoolSelectAll() {
        const subfolderPools = (_poolsCache || []).filter(p => !p.is_root);
        _writeSubfolderSelection(subfolderPools.map(p => p.name));
    }

    function _onPoolSelectNone() {
        // "Select none" clears subfolder pools. Force-restore default
        // so the station isn't left with zero pools selected.
        const conf = ensureStationConf();
        if (conf.commercial_pools_exclude_default) {
            delete conf.commercial_pools_exclude_default;
        }
        _writeSubfolderSelection([]);
    }

    function populateFields() {
        const conf = (currentConfig && currentConfig.station_conf) || {};
        const root = document.getElementById('station-form-root');
        root.querySelectorAll('[data-field]').forEach(el => {
            const key = el.getAttribute('data-field');
            const type = el.getAttribute('data-type');
            const v = conf[key];
            if (el.type === 'checkbox') {
                if (v === undefined && el.hasAttribute('data-default-true')) {
                    el.checked = true;
                } else {
                    el.checked = !!v;
                }
            } else if (type === 'list-of-strings') {
                el.value = Array.isArray(v) ? v.join('\n') : (v || '');
            } else if (v === undefined || v === null) {
                el.value = '';
            } else {
                el.value = String(v);
            }
        });
        // A file from before the Commercials setting: commercial-free
        // reads as "no commercials, on the grid".
        const commercialsEl = root.querySelector('[data-field="commercials"]');
        if (commercialsEl && conf.commercials === undefined) {
            commercialsEl.value = conf.commercial_free ? 'on_grid' : '';
        }
        // File-list editors get their own render path
        root.querySelectorAll('[data-file-list]').forEach(el => {
            renderFileListRows(el.getAttribute('data-file-list'));
        });
        // Paired-list editors (image + text fallback cards)
        root.querySelectorAll('[data-paired-list]').forEach(el => {
            renderPairedRows(el.getAttribute('data-field-row'));
        });
        // Streams editor (streaming network type)
        root.querySelectorAll('[data-stream-list]').forEach(el => {
            renderStreamRows(el.getAttribute('data-stream-list'));
        });
        // System-reserved channel lock — covers Guide (ch 1), future
        // Weather (ch 2), PPV (ch 3), Games browse (ch 4), TV Shows
        // (ch 5), and every emulator rental slot (ch 401-410+). The
        // channel_number AND network_type fields both lock when
        // editing any of those: each reserved channel has a specific
        // network_type the rest of the system depends on (guide /
        // web / emulator), and changing it would
        // break the bootstrap's idempotency check on next master
        // start AND break the page-specific UI tied to that type.
        // Other display fields stay freely editable so the operator
        // can still set logos, banner text, etc. Backend enforces the
        // same as defense-in-depth; this just keeps the form honest.
        const ntSel = root.querySelector('[data-field="network_type"]');
        const chInp = root.querySelector('[data-field="channel_number"]');
        const ntRow = root.querySelector('[data-field-row="network_type"]');
        const chRow = root.querySelector('[data-field-row="channel_number"]');
        const existingBanner = root.querySelector('[data-system-lock-banner]');
        if (existingBanner) existingBanner.remove();
        // Fetch reserved-channels registry once and apply the lock.
        // Async; the form keeps rendering and the lock pops in a tick
        // later — same UX as a network-arriving select-options refresh.
        const currentCh = parseInt(conf.channel_number, 10);
        if (Number.isFinite(currentCh)) {
            (async () => {
                try {
                    const r = await fetch('/system/reserved-channels');
                    if (!r.ok) return;
                    const j = await r.json();
                    const reserved = (j && j.reserved) || {};
                    const reason = reserved[String(currentCh)];
                    if (!reason) return;
                    if (chInp) chInp.disabled = true;
                    if (ntSel) ntSel.disabled = true;
                    const banner = document.createElement('div');
                    banner.setAttribute('data-system-lock-banner', '');
                    banner.style.cssText = 'background:rgba(108,140,255,0.12);border:1px solid rgba(108,140,255,0.4);border-radius:6px;padding:0.6em 0.8em;margin:0.2em 0 0.8em 0;font-size:0.92em;line-height:1.4';
                    banner.innerHTML = `<strong>System-reserved channel</strong> — ${escapeHtml(reason)} owns channel ${currentCh}. The channel number and channel type are locked; display settings stay freely editable.`;
                    const anchor = ntRow || chRow;
                    if (anchor && anchor.parentNode) {
                        anchor.parentNode.insertBefore(banner, anchor);
                    }
                } catch (_) { /* registry unreachable — leave form unlocked */ }
            })();
        }
    }

    // ----------------------------------------------------------
    // Streams editor — for streaming network type. conf[key] is an
    // array of {url, duration, title} objects; the player only
    // reads url + duration (and optional media_type). title is a
    // human-readable label kept across renders.
    // ----------------------------------------------------------
    // Streams flagged as "plays forever" get this large sentinel. The
    // backend treats duration as a normal integer; 31 years is
    // effectively infinite within any realistic player uptime.
    const STREAM_FOREVER_SECONDS = 999999999;

    function renderStreamRows(key) {
        const wrap = document.getElementById('station-form-root')
            .querySelector(`[data-stream-rows="${key}"]`);
        if (!wrap) return;
        const conf = ensureStationConf();
        const list = Array.isArray(conf[key]) ? conf[key] : [];
        if (!list.length) {
            wrap.innerHTML = `<div class="sf-help" style="margin:0; font-style:italic;">No streams yet — click + Add stream below to start.</div>`;
            return;
        }
        const inputCSS = 'background:#0d1117; color:#e6e6e6; border:1px solid #30363d; padding:0.4em 0.55em; border-radius:4px; font-family:inherit; min-width:0;';
        // Header grid must match the row grid exactly — including the
        // last column, which in rows holds the ✕ remove button. Using a
        // fixed width (instead of `auto`) on both keeps the fr columns
        // aligned between header and rows.
        const gridCols = 'minmax(0,2.5fr) 180px minmax(0,1.4fr) 36px';
        let html = `
            <div class="sf-stream-header" style="display:grid; grid-template-columns: ${gridCols}; gap:0.4em; margin-bottom:0.35em; font-size:0.82em; color:var(--p-text-muted); letter-spacing:0.02em;">
                <div>URL</div>
                <div>Duration (seconds)</div>
                <div>Title (optional)</div>
                <div></div>
            </div>`;
        for (let i = 0; i < list.length; i++) {
            const s = list[i] || {};
            const url = s.url || '';
            const forever = Number.isFinite(s.duration) && s.duration >= STREAM_FOREVER_SECONDS;
            const dur = forever ? '' : ((s.duration === 0 || s.duration) ? s.duration : '');
            const title = s.title || '';
            const durCSS = inputCSS + (forever ? ' opacity:0.5;' : '');
            html += `
                <div class="sf-stream-row" style="display:grid; grid-template-columns: ${gridCols}; gap:0.4em; margin-bottom:0.5em; align-items:center;">
                    <input type="text" data-stream-field="url" data-stream-key="${key}" data-index="${i}"
                           value="${escHtml(url)}" placeholder="https://.../stream.m3u8" style="${inputCSS}">
                    <div style="display:flex; gap:0.45em; align-items:center; min-width:0;">
                        <input type="number" data-stream-field="duration" data-stream-key="${key}" data-index="${i}" min="1" step="1"
                               value="${escHtml(dur)}" placeholder="${forever ? '∞' : 'e.g. 1200'}" style="${durCSS} flex:1;"
                               ${forever ? 'disabled' : ''}>
                        <label class="sf-ios-toggle" title="Plays forever (never rotates)">
                            <input type="checkbox" data-stream-forever="${key}" data-index="${i}" ${forever ? 'checked' : ''}>
                            <span class="sf-ios-track" aria-hidden="true"></span>
                            <span class="sf-ios-label">∞</span>
                        </label>
                    </div>
                    <input type="text" data-stream-field="title" data-stream-key="${key}" data-index="${i}"
                           value="${escHtml(title)}" placeholder="label" style="${inputCSS}">
                    <button type="button" class="p-btn p-btn-outline" data-stream-remove="${key}" data-index="${i}"
                            style="color:#ff7b72; padding:0.3em 0.6em;" title="Remove this stream">×</button>
                </div>`;
        }
        wrap.innerHTML = html;
    }

    function toggleStreamForever(key, index, forever) {
        const conf = ensureStationConf();
        const arr = Array.isArray(conf[key]) ? conf[key].slice() : [];
        while (arr.length <= index) arr.push({});
        const entry = { ...(arr[index] || {}) };
        if (forever) {
            entry.duration = STREAM_FOREVER_SECONDS;
        } else {
            // Reset to a sensible default when unchecking — if the
            // user previously typed something else they'll re-enter it.
            entry.duration = 1200;
        }
        arr[index] = entry;
        conf[key] = arr;
        renderStreamRows(key);
        setDirty(true);
        window.StationForm._mirrorToMonaco();
    }

    function setStreamField(key, index, field, value) {
        const conf = ensureStationConf();
        const arr = Array.isArray(conf[key]) ? conf[key].slice() : [];
        while (arr.length <= index) arr.push({});
        const entry = { ...(arr[index] || {}) };
        if (field === 'duration') {
            const n = parseInt(value, 10);
            if (Number.isFinite(n)) entry.duration = n;
            else delete entry.duration;
        } else if (value === '' || value === undefined || value === null) {
            delete entry[field];
        } else {
            entry[field] = value;
        }
        arr[index] = entry;
        conf[key] = arr;
        setDirty(true);
    }

    function addStreamRow(key) {
        const conf = ensureStationConf();
        const arr = Array.isArray(conf[key]) ? conf[key].slice() : [];
        arr.push({ url: '', duration: 1200 });
        conf[key] = arr;
        renderStreamRows(key);
        setDirty(true);
        window.StationForm._mirrorToMonaco();
    }

    function removeStreamRow(key, index) {
        const conf = ensureStationConf();
        const arr = Array.isArray(conf[key]) ? conf[key].slice() : [];
        if (index >= 0 && index < arr.length) arr.splice(index, 1);
        if (arr.length) conf[key] = arr; else delete conf[key];
        renderStreamRows(key);
        setDirty(true);
        window.StationForm._mirrorToMonaco();
    }

    /**
     * Paired list editor — for fields like the guide's fallback cards
     * where two arrays (images + messages) are used in lock-step:
     * image[i] pairs with message[i] to form one card. Renders one
     * row per card with [image input + Browse] [text input] [×].
     * + Add appends to BOTH arrays. Padding-shorter-on-load handles
     * legacy data where the two arrays got out of sync.
     */
    function _pairedListContainer(rowKey) {
        return document.getElementById('station-form-root')
            .querySelector(`[data-field-row="${rowKey}"][data-paired-list]`);
    }

    function renderPairedRows(rowKey) {
        const container = _pairedListContainer(rowKey);
        if (!container) return;
        const wrap = container.querySelector(`[data-paired-rows="${rowKey}"]`);
        const [imgKey, txtKey] = container.getAttribute('data-paired-list').split(',');
        const conf = ensureStationConf();
        const images = Array.isArray(conf[imgKey]) ? conf[imgKey] : [];
        const messages = Array.isArray(conf[txtKey]) ? conf[txtKey] : [];
        const rowCount = Math.max(images.length, messages.length);
        if (!rowCount) {
            wrap.innerHTML = `<div class="sf-help" style="margin:0; font-style:italic;">No cards yet — click + Add card below to start.</div>`;
            return;
        }
        let html = '';
        for (let i = 0; i < rowCount; i++) {
            const img = images[i] || '';
            const msg = messages[i] || '';
            html += `
                <div class="sf-paired-row" style="display:grid; grid-template-columns: minmax(0,1fr) auto minmax(0,1fr) auto; gap:0.4em; margin-bottom:0.5em; align-items:center;">
                    <input type="text" data-paired-img="${rowKey}" data-index="${i}"
                           value="${escHtml(img)}" placeholder="image path"
                           style="background:#0d1117; color:#e6e6e6; border:1px solid #30363d; padding:0.4em 0.55em; border-radius:4px; font-family:inherit; min-width:0;">
                    <button type="button" class="p-btn p-btn-outline" data-paired-browse="${rowKey}" data-index="${i}">Browse…</button>
                    <input type="text" data-paired-txt="${rowKey}" data-index="${i}"
                           value="${escHtml(msg)}" placeholder="fallback text shown with this image"
                           style="background:#0d1117; color:#e6e6e6; border:1px solid #30363d; padding:0.4em 0.55em; border-radius:4px; font-family:inherit; min-width:0;">
                    <button type="button" class="p-btn p-btn-outline" data-paired-remove="${rowKey}" data-index="${i}"
                            style="color:#ff7b72; padding:0.3em 0.6em;" title="Remove this card">×</button>
                </div>`;
        }
        wrap.innerHTML = html;
    }

    function setPairedValue(rowKey, kind, index, value) {
        const container = _pairedListContainer(rowKey);
        const [imgKey, txtKey] = container.getAttribute('data-paired-list').split(',');
        const targetKey = (kind === 'img') ? imgKey : txtKey;
        const conf = ensureStationConf();
        const arr = Array.isArray(conf[targetKey]) ? conf[targetKey].slice() : [];
        // Pad with empties up to index so index assignment doesn't
        // create a sparse array that JSON.stringify renders weirdly.
        while (arr.length <= index) arr.push('');
        arr[index] = value;
        // Don't trim trailing empties on edits — that would shorten
        // the array mid-typing if the user clears one of the pair.
        // Trim only happens on remove or save (handled separately).
        if (arr.length) conf[targetKey] = arr;
        else delete conf[targetKey];
        setDirty(true);
    }

    function addPairedRow(rowKey) {
        const container = _pairedListContainer(rowKey);
        const [imgKey, txtKey] = container.getAttribute('data-paired-list').split(',');
        const conf = ensureStationConf();
        const a = Array.isArray(conf[imgKey]) ? conf[imgKey].slice() : [];
        const b = Array.isArray(conf[txtKey]) ? conf[txtKey].slice() : [];
        // Pad shorter array up to longer's length, then push to both
        const len = Math.max(a.length, b.length);
        while (a.length < len) a.push('');
        while (b.length < len) b.push('');
        a.push('');
        b.push('');
        conf[imgKey] = a;
        conf[txtKey] = b;
        renderPairedRows(rowKey);
        setDirty(true);
        window.StationForm._mirrorToMonaco();
    }

    function removePairedRow(rowKey, index) {
        const container = _pairedListContainer(rowKey);
        const [imgKey, txtKey] = container.getAttribute('data-paired-list').split(',');
        const conf = ensureStationConf();
        const a = Array.isArray(conf[imgKey]) ? conf[imgKey].slice() : [];
        const b = Array.isArray(conf[txtKey]) ? conf[txtKey].slice() : [];
        if (index < a.length) a.splice(index, 1);
        if (index < b.length) b.splice(index, 1);
        if (a.length) conf[imgKey] = a; else delete conf[imgKey];
        if (b.length) conf[txtKey] = b; else delete conf[txtKey];
        renderPairedRows(rowKey);
        setDirty(true);
        window.StationForm._mirrorToMonaco();
    }

    function renderFileListRows(key) {
        const wrap = document.getElementById('station-form-root')
            .querySelector(`[data-file-list-rows="${key}"]`);
        if (!wrap) return;
        const conf = ensureStationConf();
        const values = Array.isArray(conf[key]) ? conf[key] : [];
        const container = wrap.closest('[data-file-list]');
        const placeholder = container.getAttribute('data-placeholder') || '';
        if (!values.length) {
            wrap.innerHTML = `<div class="sf-help" style="margin:0 0 0.4em 0; font-style:italic;">No entries yet — click + Add below to start.</div>`;
            return;
        }
        wrap.innerHTML = values.map((v, i) => `
            <div class="sf-list-row" style="display:flex; gap:0.4em; margin-bottom:0.35em; align-items:center;">
                <input type="text" data-file-list-input="${key}" data-index="${i}"
                       value="${escHtml(v)}" placeholder="${escHtml(placeholder)}"
                       style="flex:1; background:#0d1117; color:#e6e6e6; border:1px solid #30363d; padding:0.4em 0.55em; border-radius:4px; font-family:inherit;">
                <button type="button" class="p-btn p-btn-outline" data-file-list-browse="${key}" data-index="${i}">Browse…</button>
                <button type="button" class="p-btn p-btn-outline" data-file-list-remove="${key}" data-index="${i}"
                        style="color:#ff7b72; padding:0.3em 0.6em;" title="Remove">×</button>
            </div>
        `).join('');
    }

    function setFileListValue(key, index, value) {
        const conf = ensureStationConf();
        const arr = Array.isArray(conf[key]) ? conf[key].slice() : [];
        if (index >= arr.length) {
            for (let i = arr.length; i < index; i++) arr.push('');
            arr.push(value);
        } else {
            arr[index] = value;
        }
        const trimmed = arr.filter(v => v !== '' && v !== null && v !== undefined);
        if (trimmed.length) conf[key] = trimmed;
        else delete conf[key];
        setDirty(true);
    }

    function addFileListRow(key) {
        const conf = ensureStationConf();
        const arr = Array.isArray(conf[key]) ? conf[key].slice() : [];
        arr.push('');
        conf[key] = arr;
        renderFileListRows(key);
        // Focus the new input so the user can immediately type/browse
        const wrap = document.getElementById('station-form-root')
            .querySelector(`[data-file-list-rows="${key}"]`);
        const inputs = wrap.querySelectorAll('input[data-file-list-input]');
        if (inputs.length) inputs[inputs.length - 1].focus();
    }

    function removeFileListRow(key, index) {
        const conf = ensureStationConf();
        const arr = Array.isArray(conf[key]) ? conf[key].slice() : [];
        arr.splice(index, 1);
        if (arr.length) conf[key] = arr;
        else delete conf[key];
        renderFileListRows(key);
        setDirty(true);
        window.StationForm._mirrorToMonaco();
    }

    function applyTypeAwareVisibility() {
        const conf = (currentConfig && currentConfig.station_conf) || {};
        const networkType = conf.network_type || 'standard';
        const root = document.getElementById('station-form-root');
        root.querySelectorAll('[data-types]').forEach(el => {
            const types = el.getAttribute('data-types').split(',').map(s => s.trim());
            el.style.display = types.includes(networkType) ? '' : 'none';
        });
        // Sub-section visibility (e.g. bump/commercial dirs only for
        // standard+loop within Content section): we mark sub-rows
        // with `sf-types-XXX` class. Show iff current type matches.
        root.querySelectorAll('[class*="sf-types-"]').forEach(el => {
            const matches = Array.from(el.classList)
                .filter(c => c.startsWith('sf-types-'))
                .map(c => c.replace('sf-types-', ''));
            if (matches.length) {
                el.style.display = matches.includes(networkType) ? '' : 'none';
            }
        });
    }

    // ----------------------------------------------------------
    // Directory picker (reuses /library/browse)
    // ----------------------------------------------------------

    let _dirPickerTarget = null;
    let _dirPickerCurrent = null;
    let _dirPickerDefault = '';
    // File mode state — populated by openFilePicker (separate flow
    // from openDirectoryPicker). When set, the picker shows files +
    // dirs and a click on a file selects it instead of navigating.
    let _filePickerTargetKey = null;
    let _filePickerTargetIndex = null;
    let _filePickerExtensions = '';
    let _isFileMode = false;

    // When _filePickerTargetKind === 'paired', _filePickerTargetKey
    // is the row-key (e.g. "fallback_cards") and _filePickerTargetIndex
    // is the card index. pickFile() looks up the paired-list container
    // to find the actual image array key. Otherwise (kind === 'list')
    // _filePickerTargetKey is the array key directly (e.g. "images").
    let _filePickerTargetKind = 'list';

    function openFilePicker(key, index) {
        _isFileMode = true;
        _filePickerTargetKind = 'list';
        _filePickerTargetKey = key;
        _filePickerTargetIndex = index;
        const container = document.getElementById('station-form-root')
            .querySelector(`[data-file-list="${key}"]`);
        _filePickerExtensions = container.getAttribute('data-browse-extensions') || '';
        _dirPickerTarget = null;  // not in directory-target mode
        _dirPickerDefault = container.getAttribute('data-browse-default') || '';
        _ensurePickerModal();
        document.getElementById('sf-dir-modal').style.display = 'flex';
        document.getElementById('sf-dir-use-btn').style.display = 'none';
        // Start at the existing value's parent dir if it has one
        const conf = ensureStationConf();
        const arr = Array.isArray(conf[key]) ? conf[key] : [];
        const cur = arr[index] || '';
        const startPath = cur
            ? cur.substring(0, cur.lastIndexOf('/') + 1).replace(/\/$/, '')
            : (_dirPickerDefault || '');
        loadDirPicker(startPath);
    }

    function openPairedFilePicker(rowKey, index) {
        _isFileMode = true;
        _filePickerTargetKind = 'paired';
        _filePickerTargetKey = rowKey;
        _filePickerTargetIndex = index;
        const container = _pairedListContainer(rowKey);
        _filePickerExtensions = container.getAttribute('data-browse-extensions') || '';
        _dirPickerTarget = null;
        _dirPickerDefault = container.getAttribute('data-browse-default') || '';
        _ensurePickerModal();
        document.getElementById('sf-dir-modal').style.display = 'flex';
        document.getElementById('sf-dir-use-btn').style.display = 'none';
        // Start at parent of current value if any
        const conf = ensureStationConf();
        const [imgKey] = container.getAttribute('data-paired-list').split(',');
        const arr = Array.isArray(conf[imgKey]) ? conf[imgKey] : [];
        const cur = arr[index] || '';
        const startPath = cur
            ? cur.substring(0, cur.lastIndexOf('/') + 1).replace(/\/$/, '')
            : (_dirPickerDefault || '');
        loadDirPicker(startPath);
    }

    /**
     * File-mode picker for a plain textRow input (single value, no
     * array index). Distinct from openFilePicker (file-list rows)
     * and openPairedFilePicker (paired-list rows).
     *
     * targetField   — the textRow's data-field key (e.g. "standby_image")
     * defaultPath   — opening dir when the field is empty (e.g. "runtime")
     * extensions    — comma-separated whitelist (e.g. "png,jpg,jpeg")
     *                 passed through to /library/browse?extensions=
     */
    function openTextFieldFilePicker(targetField, defaultPath, extensions) {
        _isFileMode = true;
        _filePickerTargetKind = 'text';
        _filePickerTargetKey = null;
        _filePickerTargetIndex = null;
        _filePickerExtensions = extensions || '';
        _dirPickerTarget = targetField;
        _dirPickerDefault = defaultPath || '';
        _ensurePickerModal();
        document.getElementById('sf-dir-modal').style.display = 'flex';
        document.getElementById('sf-dir-use-btn').style.display = 'none';
        const conf = (currentConfig && currentConfig.station_conf) || {};
        const cur = conf[targetField] || '';
        // Start at parent of current value if any; else the configured
        // default (e.g. "runtime"); else let /library/browse pick.
        const startPath = cur
            ? cur.substring(0, cur.lastIndexOf('/') + 1).replace(/\/$/, '')
            : (_dirPickerDefault || '');
        loadDirPicker(startPath);
    }

    /**
     * Either-mode picker: shows files (clickable to pick) AND keeps
     * the "Use this directory" button visible. Reuses the same
     * machinery as openTextFieldFilePicker; the only delta is that
     * the use-dir button stays mounted so the user can choose to
     * hand back the current dir instead of a single file.
     *
     * Used for fields that semantically accept both — e.g. the
     * Guide station's sound_to_play, where the player either plays
     * the single configured mp3 or, if pointed at a folder, shuffles
     * through every mp3 inside.
     */
    function openTextFieldFileOrDirPicker(targetField, defaultPath, extensions) {
        _isFileMode = true;
        _filePickerTargetKind = 'text';
        _filePickerTargetKey = null;
        _filePickerTargetIndex = null;
        _filePickerExtensions = extensions || '';
        _dirPickerTarget = targetField;
        _dirPickerDefault = defaultPath || '';
        _ensurePickerModal();
        document.getElementById('sf-dir-modal').style.display = 'flex';
        // Keep the "Use this directory" button visible — that's the
        // distinguishing affordance versus pure file mode.
        document.getElementById('sf-dir-use-btn').style.display = '';
        const conf = (currentConfig && currentConfig.station_conf) || {};
        const cur = conf[targetField] || '';
        const startPath = cur
            ? cur.substring(0, cur.lastIndexOf('/') + 1).replace(/\/$/, '')
            : (_dirPickerDefault || '');
        loadDirPicker(startPath);
    }

    function openDirectoryPicker(targetField, defaultPath) {
        _isFileMode = false;
        _filePickerTargetKey = null;
        _filePickerTargetKind = 'list';
        _filePickerExtensions = '';
        _dirPickerTarget = targetField;
        _dirPickerDefault = defaultPath || '';
        _ensurePickerModal();
        document.getElementById('sf-dir-modal').style.display = 'flex';
        document.getElementById('sf-dir-use-btn').style.display = '';
        const conf = (currentConfig && currentConfig.station_conf) || {};
        // Prefer current field value; fall back to the field's
        // configured default (e.g. "runtime" for off-air assets);
        // empty string lets /library/browse pick its own default.
        const cur = conf[targetField] || _dirPickerDefault || '';
        loadDirPicker(cur);
    }

    function _ensurePickerModal() {
        let modal = document.getElementById('sf-dir-modal');
        if (modal) return modal;
        modal = document.createElement('div');
        modal.id = 'sf-dir-modal';
        modal.className = 'sf-dir-modal-backdrop';
        modal.innerHTML = `
            <div class="sf-dir-modal">
                <h3 style="margin-top:0;" id="sf-dir-modal-title">Pick a directory</h3>
                <div id="sf-dir-path" style="font-family: ui-monospace, monospace; color:#79c0ff; background:#0d1117; padding:0.5em; border-radius:3px; margin-bottom:0.5em; word-break:break-all;">/</div>
                <div id="sf-dir-list" style="flex:1; overflow-y:auto; border:1px solid #30363d; border-radius:3px; padding:0.25em; min-height:240px;"><div style="color:#6e7681; padding:1em; text-align:center;">Loading…</div></div>
                <div style="display:flex; gap:0.5em; justify-content:flex-end; margin-top:0.8em;">
                    <button class="p-btn p-btn-outline" onclick="window.StationForm._closeDirPicker()">Cancel</button>
                    <button id="sf-dir-use-btn" class="p-btn p-btn-primary" onclick="window.StationForm._useCurrentDir()">Use this directory</button>
                </div>
            </div>`;
        document.body.appendChild(modal);
        modal.addEventListener('click', (e) => {
            if (e.target === modal) closeDirPicker();
        });
        return modal;
    }

    async function loadDirPicker(path) {
        const list = document.getElementById('sf-dir-list');
        const pathEl = document.getElementById('sf-dir-path');
        const titleEl = document.getElementById('sf-dir-modal-title');
        if (titleEl) titleEl.textContent = _isFileMode ? 'Pick a file' : 'Pick a directory';
        list.innerHTML = '<div style="color:#6e7681; padding:1em; text-align:center;">Loading…</div>';
        // Build query — file mode adds files=1 + optional extensions filter
        const params = new URLSearchParams();
        if (path) params.set('path', path);
        if (_isFileMode) {
            params.set('files', '1');
            if (_filePickerExtensions) params.set('extensions', _filePickerExtensions);
        }
        const url = params.toString() ? `/library/browse?${params}` : '/library/browse';
        try {
            let res = await fetch(url);
            // If the requested path 404s — common when the field has a
            // relative path like `../commercials` that resolves to
            // something that doesn't exist on the container — try the
            // field's configured default first (e.g. "runtime" for
            // off-air assets), then fall back to /library/browse's
            // own default. Lets the user always land somewhere
            // navigable instead of a dead-end error.
            if (!res.ok && res.status === 404 && path) {
                const fallbackParams = new URLSearchParams();
                if (_isFileMode) {
                    fallbackParams.set('files', '1');
                    if (_filePickerExtensions) fallbackParams.set('extensions', _filePickerExtensions);
                }
                if (_dirPickerDefault && _dirPickerDefault !== path) {
                    fallbackParams.set('path', _dirPickerDefault);
                    res = await fetch(`/library/browse?${fallbackParams}`);
                }
                if (!res.ok) {
                    fallbackParams.delete('path');
                    res = await fetch(`/library/browse?${fallbackParams}`);
                }
            }
            if (!res.ok) throw new Error(`HTTP ${res.status}`);
            const body = await res.json();
            _dirPickerCurrent = body.path;
            pathEl.textContent = body.path;
            const rows = [];
            if (!body.is_root) {
                rows.push(`<div class="sf-dir-row" onclick="window.StationForm._loadDir(${escHtml(JSON.stringify(body.parent))})"><span style="color:#8b949e;">↑</span><span>..</span></div>`);
            }
            for (const e of body.entries) {
                if (e.is_dir) {
                    rows.push(`<div class="sf-dir-row" onclick="window.StationForm._loadDir(${escHtml(JSON.stringify(e.path))})"><span style="color:#58a6ff;">📁</span><span>${escHtml(e.name)}</span></div>`);
                } else {
                    // File row — click selects the file (file mode only)
                    rows.push(`<div class="sf-dir-row" onclick="window.StationForm._pickFile(${escHtml(JSON.stringify(e.path))})"><span style="color:#a6e3a1;">📄</span><span>${escHtml(e.name)}</span></div>`);
                }
            }
            const emptyMsg = _isFileMode
                ? 'No matching files in this directory.'
                : 'No subdirectories. Use this directory if it\'s the one you want.';
            list.innerHTML = rows.length ? rows.join('') : `<div style="color:#6e7681; padding:1em; text-align:center;">${emptyMsg}</div>`;
        } catch (e) {
            list.innerHTML = `<div style="color:#ff7b72; padding:1em;">Failed: ${escHtml(e.message || e)}</div>`;
        }
    }

    function pickFile(path) {
        if (!_isFileMode) return;
        // 'text' kind targets _dirPickerTarget (the field key); other
        // kinds target _filePickerTargetKey + _filePickerTargetIndex.
        const isTextKind = (_filePickerTargetKind === 'text');
        if (!isTextKind && _filePickerTargetKey === null) return;
        // Strip the container prefix so saved values look portable.
        const stored = _shortenPath(path);
        if (_filePickerTargetKind === 'paired') {
            setPairedValue(_filePickerTargetKey, 'img', _filePickerTargetIndex, stored);
            renderPairedRows(_filePickerTargetKey);
        } else if (isTextKind) {
            // Single textRow input — write to the input + update conf
            // by dispatching the standard input event the form already
            // listens for.
            const input = document.querySelector(`[data-field="${_dirPickerTarget}"]`);
            if (input) {
                input.value = stored;
                input.dispatchEvent(new Event('input', { bubbles: true }));
            }
        } else {
            setFileListValue(_filePickerTargetKey, _filePickerTargetIndex, stored);
            renderFileListRows(_filePickerTargetKey);
        }
        window.StationForm._mirrorToMonaco();
        closeDirPicker();
    }

    function _shortenPath(p) {
        // Strip the container prefix /app/ if present so saved values
        // look like "runtime/guide_images/foo.png" instead of
        // "/app/runtime/guide_images/foo.png".
        if (p.startsWith('/app/')) return p.slice(5);
        return p;
    }

    // Hidden file input lazy-mounted on first Upload click. Reused
    // across uploads — rebinds onchange each time so the closure
    // captures the right target field.
    let _uploadInput = null;

    function _triggerLogoUpload(targetField) {
        if (!_uploadInput) {
            _uploadInput = document.createElement('input');
            _uploadInput.type = 'file';
            _uploadInput.accept = 'image/png,image/jpeg,image/webp,image/gif';
            _uploadInput.style.display = 'none';
            document.body.appendChild(_uploadInput);
        }
        _uploadInput.value = '';  // allow re-uploading the same file
        _uploadInput.onchange = async (ev) => {
            const file = ev.target.files && ev.target.files[0];
            if (!file) return;
            await _doLogoUpload(targetField, file);
        };
        _uploadInput.click();
    }

    async function _doLogoUpload(targetField, file) {
        const input = document.querySelector(`[data-field="${targetField}"]`);
        const fd = new FormData();
        fd.append('file', file, file.name);
        try {
            const res = await fetch('/system/channel_logos/upload', {
                method: 'POST',
                body: fd,
            });
            const body = await res.json().catch(() => ({}));
            if (!res.ok) {
                alert('Upload failed: ' + (body.detail || ('HTTP ' + res.status)));
                return;
            }
            if (input && body.path) {
                input.value = body.path;
                input.dispatchEvent(new Event('input', { bubbles: true }));
            }
        } catch (e) {
            alert('Upload failed: ' + (e && e.message || e));
        }
    }

    async function _deleteLogo(targetField) {
        const input = document.querySelector(`[data-field="${targetField}"]`);
        const value = ((input && input.value) || '').trim().replace(/\\/g, '/');
        if (!value) { alert('No logo to delete — the field is empty.'); return; }
        if (!/(^|\/)channel_logos\/[^/]+$/.test(value)) {
            alert('Only uploaded logos (runtime/channel_logos/) can be deleted here. Built-in logos stay; clear the field to show no logo.');
            return;
        }
        const filename = value.split('/').pop();
        const nameInput = document.querySelector('[data-field="network_name"]');
        const station = (nameInput && nameInput.value || '').trim();
        if (!confirm(`Delete the logo ${filename}?\n\nIt moves to runtime/channel_logos/.Trash and this station's logo is cleared — Save to keep the change.`)) return;
        try {
            const q = station ? `?except_station=${encodeURIComponent(station)}` : '';
            const res = await fetch(`/system/channel_logos/${encodeURIComponent(filename)}${q}`, { method: 'DELETE' });
            const body = await res.json().catch(() => ({}));
            if (!res.ok) {
                const d = body.detail;
                alert('Couldn\'t delete it: ' + ((d && d.message) || d || ('HTTP ' + res.status)));
                return;
            }
            if (input) {
                input.value = '';
                input.dispatchEvent(new Event('input', { bubbles: true }));
            }
        } catch (e) {
            alert('Couldn\'t delete it: ' + (e && e.message || e));
        }
    }

    function closeDirPicker() {
        const modal = document.getElementById('sf-dir-modal');
        if (modal) modal.style.display = 'none';
        _dirPickerTarget = null;
        _dirPickerCurrent = null;
    }

    function useCurrentDir() {
        if (!_dirPickerTarget || !_dirPickerCurrent) {
            closeDirPicker();
            return;
        }
        const input = document.querySelector(`[data-field="${_dirPickerTarget}"]`);
        if (input) {
            input.value = _dirPickerCurrent;
            input.dispatchEvent(new Event('input', { bubbles: true }));
        }
        closeDirPicker();
    }

    // ----------------------------------------------------------
    // Public API
    // ----------------------------------------------------------

    window.StationForm = {
        render,
        getConfig: () => currentConfig,
        setConfig: (obj) => { currentConfig = obj; _poolsCache = null; populateFields(); applyTypeAwareVisibility(); renderCommercialPools(); },
        markDirty: setDirty,
        isDirty: () => dirty,
        onDirtyChange: (fn) => { onDirtyChange = fn; },
        // private hooks the inline picker handlers reach into
        _loadDir: loadDirPicker,
        _pickFile: pickFile,
        _closeDirPicker: closeDirPicker,
        _useCurrentDir: useCurrentDir,
        // overridden by station_editor.html to push form-side edits
        // into the Monaco buffer so the JSON view stays consistent
        _mirrorToMonaco: () => {},
    };
})();

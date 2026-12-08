/*
 * guide_channel.js — drives the on-TV cable-style guide page.
 *
 * Renders into /static/guide_channel.html. Visual target: matches the
 * Mac SwiftUI guide (KrevonPlayer/GuideView.swift +
 * NowShowingTopHalfView.swift) and the legacy Linux Tk guide
 * (krevon/guide_tk.py). There is a reference screenshot from the Mac
 * client; this file's layout / rotations / scroll loop all aim at it.
 *
 * Data sources (all over the master HTTP API):
 *   GET /system/guide-config       → colors / fonts / messages / images
 *                                    / scroll_speed / top_section_ratio
 *   GET /summary                   → stations list (name, channel #,
 *                                    network type, hidden flag)
 *   GET /schedules/{network_name}  → per-station schedule blocks for a
 *                                    given time window
 *   GET /system/genres             → tag → color mapping for cell tints
 *   GET /system/now-showing        → rich now-showing entries (rotation
 *                                    list for the top half)
 *   GET /system/runtime-assets/<p> → the Guide's own pictures
 *                                    (guide_images/*), if it has any
 *
 * Refresh model:
 *   - schedule + guide config + now-showing reload every 60s
 *   - clock cell ticks every 1s
 *   - now-showing rotation advances every 12s
 *   - legacy image+message rotation advances every guide.json's
 *     `message_rotation_rate` seconds (default 10)
 *   - bottom-half auto-scroll runs continuously via requestAnimationFrame
 *     at `scroll_speed` × 18 pixels/sec (matches the Mac LoopingChannelGrid)
 */

(function () {
    'use strict';

    // ----- Constants ---------------------------------------------------

    // Half-hour boundary anchor — the bottom-half grid always starts at
    // the most recent half-hour. Each visible time-slot column = 30min.
    // 3 columns matches Mac (`schedule_col_count: 3`); guide.json can
    // override via the same key.
    const SLOT_SECONDS = 30 * 60;
    const DEFAULT_SLOT_COUNT = 3;
    const VIEW_WINDOW_SECONDS = SLOT_SECONDS * DEFAULT_SLOT_COUNT;
    // Bottom-half data rows pre-fetch a 4th slot worth of blocks so
    // partial blocks at the right edge render their full title + the
    // trailing chevron. Mirrors guide_builder's lookahead.
    const FETCH_LOOKAHEAD_SECONDS = SLOT_SECONDS * 4;

    // Now-showing rotation interval (seconds). Matches the Mac value
    // (12s) — feels paced for "look up at the TV, see what's on each
    // channel" without being too slow.
    const NOW_SHOWING_ROTATION_SEC = 12;

    // Auto-scroll baseline. Mac uses 18 pixels/sec × scroll_speed; we
    // mirror so a guide.json with scroll_speed=1.0 scrolls at a
    // matching cadence. Setting scroll_speed=0 disables scrolling.
    const SCROLL_PIXELS_PER_SECOND_BASE = 18;

    // Refresh cadence for schedule + guide config + now-showing.
    const REFRESH_INTERVAL_MS = 60 * 1000;

    // Clock cadence for the header clock.
    const CLOCK_INTERVAL_MS = 1000;

    // TMDB still-image base — only used as a fallback. The
    // /system/now-showing endpoint pre-composes absolute URLs for
    // `episode_still_url`, but for older masters we accept relative
    // `episode_still_path` too.
    const TMDB_STILL_BASE = 'https://image.tmdb.org/t/p/w780';

    // ----- State -------------------------------------------------------

    // Static configuration loaded from guide.json (with defaults that
    // match GuideWindowConf in krevon/guide_tk.py).
    let guideConfig = defaultGuideConfig();

    // Stations to render in the bottom-half grid (sorted by channel,
    // hidden filtered out).
    let stations = [];

    // Per-station schedule blocks for the current view window.
    // { networkName: [{start_time, end_time, title, content}, ...] }
    let scheduleByStation = {};

    // tag → "#rrggbb" map from /system/genres for cell coloring.
    let genreColorByTag = {};

    // List of now-showing entries (rotation source). Empty list means
    // we fall back to the legacy image+message rotation.
    let nowShowingEntries = [];
    // Rotation cursor as INDEX into nowShowingEntries (not an id —
    // /system/now-showing entries don't carry stable ids, so an
    // id-based key always resolved to undefined and the rotation
    // got stuck on entry 0 / channel 3 forever).
    let nowShowingCursor = 0;

    // Top-half legacy rotation index (image + message advance together).
    let legacyRotationIndex = 0;

    // Track which timers we've created so reload paths (eg. scroll
    // speed change) can rebuild without leaking.
    // The half-hour the header's time slots were drawn for, and whether
    // a refresh for the next one is already on its way.
    let headerAnchorMs = null;
    let boundaryRefreshPending = false;

    let timers = {
        clock: null,
        rotation: null,        // legacy image+message rotation
        nowShowing: null,      // rich now-showing rotation
        refresh: null,         // schedule + config refresh
        scrollRAF: null,       // requestAnimationFrame handle
    };

    // Auto-scroll state. Position is fractional pixels (sub-pixel
    // accumulation between rAF ticks). `loopHeightPx` = total pixel
    // height of one copy of the rows; we wrap when y >= loopHeightPx.
    let scrollState = {
        y: 0,
        lastTickMs: 0,
        loopHeightPx: 0,
    };

    // ----- Boot --------------------------------------------------------

    document.addEventListener('DOMContentLoaded', boot);

    async function boot() {
        try {
            // First paint: parallel fetch everything we need.
            await reloadAll();
            window.krevonPageReady();
            startTimers();
        } catch (e) {
            console.error('[guide_channel] boot failed:', e);
            // Leave the "Loading guide…" message visible so somebody
            // walking up to the TV at least sees that we're alive —
            // and RETRY: startTimers() only runs after a successful
            // load, so a master flap at tune-in used to leave the
            // guide stuck on "Loading…" forever (no refresh tick
            // existed to recover it). Re-attempt every 15s until one
            // lands, then start the normal timers.
            window.krevonPageReady();
            const retry = setInterval(async () => {
                try {
                    await reloadAll();
                    clearInterval(retry);
                    startTimers();
                    console.info('[guide_channel] boot retry succeeded');
                } catch (e2) {
                    console.warn('[guide_channel] boot retry failed:', e2);
                }
            }, 15000);
        }

        // Re-anchor on viewport resize so columns + scroll height stay
        // accurate when QtWebEngine reports the actual TV size after
        // the initial paint.
        let resizeT = null;
        window.addEventListener('resize', () => {
            clearTimeout(resizeT);
            resizeT = setTimeout(() => {
                // Just rebuild the grid + recompute loop height; data
                // doesn't need to refetch.
                renderGrid();
                recomputeScrollLoop();
            }, 200);
        });
    }

    // ----- Parallel data load -----------------------------------------

    async function reloadAll() {
        const [config, stationList, genres, nowShowing] = await Promise.all([
            fetchGuideConfig(),
            fetchStations(),
            fetchGenres(),
            fetchNowShowing(),
        ]);

        guideConfig = config;
        applyConfigToCSS(guideConfig);
        applyGuideAudioConfig(guideConfig);

        stations = stationList;
        genreColorByTag = genres;
        updateNowShowing(nowShowing);

        // Schedule blocks — fan-out per station.
        scheduleByStation = await fetchAllSchedules(stations);

        renderGrid();
        renderTopHalf();
        recomputeScrollLoop();
    }

    // ----- Background guide audio ------------------------------------
    //
    // confs/guide.json's `play_sound` + `sound_to_play` keys drive an
    // HTML5 <audio> element baked into guide_channel.html so a single
    // edit on master updates the music for both the Linux Qt player
    // (QtWebEngineView) AND the Mac player (WKWebView) — both load
    // this same page in their webview.
    //
    // Why HTML5 audio not libmpv: when the legacy player drove guide
    // audio through libmpv, every consumer needed its own platform
    // code (mpv subprocess on legacy Linux, AVAudioPlayer on Mac
    // SwiftUI, mpv-via-python-mpv on Linux Qt). Baking it into the
    // page collapses three implementations into one. Mac WKWebView
    // already disables the user-gesture-required gate (WebChannelView
    // sets mediaTypesRequiringUserActionForPlayback = []); QtWebEngine
    // gets settings.playbackRequiresUserGesture: false in Player.qml.
    //
    // VOLUME: software-level scaling was removed 2026-05-01 along
    // with the now-deleted sound_volume station config field. To
    // change perceived loudness, attenuate the source mp3 directly
    // with ffmpeg "volume=-XdB" so the file plays softer than mpv
    // content at any system volume setting. Live volume keys still
    // work for free on Linux (pactl scales the OS master sink, all
    // audio including this <audio> follows); on Mac the keys hit
    // mpv's internal volume which doesn't propagate to WKWebView
    // audio, accepted regression. To swap music: replace the file
    // at runtime/guide_audio/<name>.mp3 (master serves it via
    // /system/runtime-assets/...).
    //
    // Idempotent across the 60s reloadAll(): if the same source URL
    // is already playing we leave it alone (changing src would jump
    // back to the start mid-track).

    function applyGuideAudioConfig(cfg) {
        const el = document.getElementById('guide-audio');
        if (!el) return;

        const playSound = !!(cfg && cfg.play_sound);
        const soundSrc = cfg && cfg.sound_to_play;

        // Disabled (or no source configured) → pause + clear src so
        // we don't hold a network handle on a config that says no.
        if (!playSound || !soundSrc) {
            if (!el.paused) {
                try { el.pause(); } catch (_) {}
            }
            if (el.getAttribute('src')) {
                el.removeAttribute('src');
                try { el.load(); } catch (_) {}
            }
            return;
        }

        // Multi-file (list / directory) is a v2 polish item. v1
        // accepts a single string path. Lists/directories: fall back
        // to the first usable string entry.
        let path = null;
        if (typeof soundSrc === 'string') {
            path = soundSrc;
        } else if (Array.isArray(soundSrc)) {
            for (const s of soundSrc) {
                if (typeof s === 'string' && s) { path = s; break; }
            }
        }
        if (!path) return;

        // Master serves runtime/{guide_images,guide_audio}/* via
        // GET /system/runtime-assets/{filename:path} — see
        // krevon/server/api/system_health.py:1663. The config path
        // looks like 'runtime/guide_audio/jazz0.mp3'; strip the
        // 'runtime/' prefix and prepend the runtime-assets route.
        // Falls back to the raw path for anyone who configured an
        // absolute http:// URL or a /-anchored path.
        let url;
        if (/^https?:\/\//i.test(path)) {
            url = path;
        } else if (path.startsWith('/')) {
            url = path;
        } else {
            const stripped = path.replace(/^runtime\//, '');
            url = `/system/runtime-assets/${stripped}`;
        }

        // Resolve to absolute URL for the comparison below; the
        // browser does this anyway when reading el.src, so comparing
        // strings means we don't churn src on reloadAll() ticks
        // (which would jump the track back to 0:00 every 60s).
        const absUrl = new URL(url, window.location.href).href;
        if (el.src !== absUrl) {
            el.src = url;
            try { el.load(); } catch (_) {}
        }

        // Kick playback. Modern browsers return a Promise; if it
        // rejects (autoplay policy elsewhere), log + move on — the
        // user can change channel and back if they want to retry,
        // but in the kiosk webviews we expect autoplay to succeed.
        if (el.paused) {
            const p = el.play();
            if (p && typeof p.catch === 'function') {
                p.catch(err => {
                    console.warn('[guide_channel] audio.play() rejected:', err);
                });
            }
        }
    }

    async function fetchGuideConfig() {
        try {
            // The guide's own open endpoint (the raw guide.json). NOT
            // /system/confs/guide.json — that is only for paired TVs
            // and admins, and this page has no credential.
            const resp = await fetch('/system/guide-config',
                { cache: 'no-store' });
            if (!resp.ok) throw new Error('guide.json HTTP ' + resp.status);
            const raw = await resp.json();
            // Tolerate both flat and nested-under-"station_conf" shapes
            // (matches GuideConfig.load() on the Mac).
            const body = (raw && raw.station_conf) || raw || {};
            return mergeGuideConfig(defaultGuideConfig(), body);
        } catch (e) {
            console.warn('[guide_channel] guide.json fetch failed; using defaults', e);
            return defaultGuideConfig();
        }
    }

    function defaultGuideConfig() {
        // Defaults are the mockup palette — the new on-TV cable
        // style. guide.json may still override any of these, but the
        // Linux player's guide.json doesn't set these keys so the defaults
        // win. Old Tk-style 'blue3'/'blue4'/'yellow' palette retired.
        return {
            top_bg: '#14284b',                      // top-half navy + bottom-band navy
            bottom_bg: '#14284b',
            frame_bg: '#1b3665',                    // time row + channel column
            message_fg: '#ffffff',
            schedule_highlight_fg: '#ffffff',       // labels white (was yellow)
            schedule_fg: '#ffffff',

            // None until the Guide's own config arrives: the Krevon
            // card then shows just the wordmark (release review
            // 2026-11-28).
            messages: [],
            images: [],
            message_rotation_rate: 10,

            message_font_family: 'Arial',
            message_font_size: 25,
            network_font_family: 'Arial',
            network_font_size: 12,
            schedule_font_family: 'Arial',
            schedule_font_size: 12,

            top_section_ratio: 0.5,
            network_width_divisor: 6.0,
            schedule_col_count: DEFAULT_SLOT_COUNT,
            scroll_speed: 1.0,
            normalize_titles: true,
        };
    }

    function mergeGuideConfig(base, override) {
        const out = Object.assign({}, base);
        for (const k of Object.keys(override)) {
            if (override[k] !== undefined && override[k] !== null) {
                out[k] = override[k];
            }
        }
        return out;
    }

    function applyConfigToCSS(cfg) {
        const r = document.documentElement.style;
        r.setProperty('--guide-top-bg', tkColorToHex(cfg.top_bg));
        r.setProperty('--guide-bottom-bg', tkColorToHex(cfg.bottom_bg));
        // frame_bg is the navy used for time row + channel column.
        // Defaults to '#1b3665' if guide.json doesn't override.
        r.setProperty('--guide-frame-bg',
            tkColorToHex(cfg.frame_bg || '#1b3665'));
        r.setProperty('--guide-message-fg', tkColorToHex(cfg.message_fg));
        r.setProperty('--guide-schedule-highlight-fg',
            tkColorToHex(cfg.schedule_highlight_fg));
        r.setProperty('--guide-schedule-fg', tkColorToHex(cfg.schedule_fg));

        // Match the Mac player exactly: GuideView.swift +
        // NowShowingTopHalfView.swift use config.messageFontFamily
        // (default "Arial") for everything except the NEW pill +
        // empty-state brand, which use SwiftUI's `.system(...
        // design: .monospaced)` (= SF Mono on Apple). Build font
        // stacks that resolve to the same fonts on each platform:
        //   Mac     → Arial, then Helvetica Neue / system fallback
        //   Linux   → Arial (msttcorefonts), then Liberation Sans
        //             (metric-compatible) / system sans-serif
        const sansChain = (family) =>
            `${family}, "Helvetica Neue", "Helvetica", "Liberation Sans", Arial, sans-serif`;
        r.setProperty('--guide-message-font',
            sansChain(cfg.message_font_family || 'Arial'));
        r.setProperty('--guide-schedule-font',
            sansChain(cfg.schedule_font_family || 'Arial'));
        r.setProperty('--guide-network-font',
            sansChain(cfg.network_font_family || 'Arial'));
        // Monospaced stack for the NEW pill (Mac uses .monospaced
        // SF Mono; the cross-platform equivalents below give Menlo
        // on Mac, Liberation Mono / DejaVu Sans Mono on Linux, etc).
        r.setProperty('--guide-mono-font',
            `"SF Mono", "Menlo", "Monaco", "Consolas", "Liberation Mono", "DejaVu Sans Mono", monospace`);

        // Font sizes are in pt-equivalent in guide.json; on a TV it's
        // simpler to scale them off viewport height so they read at
        // viewing distance regardless of resolution.
        //
        // Pure vh — NO px clamps. Earlier iterations used
        //   clamp(MIN px, X vh, MAX px)
        // which masked a non-proportional rendering bug: on Linux 4K
        // (innerHeight=2160 CSS px) the px ceiling kicked in and
        // capped text at the visually tuned size; on smaller
        // CSS-pixel viewports (Mac WKWebView at 1080p logical or
        // Retina-scaled) ceilings DIDN'T kick in, so the vh formula
        // alone produced text that overflowed the also-vh-scaled
        // cell rows. Symptom: grid lines much thicker on the Mac
        // and content text too big, as if the sizing rules were
        // being ignored.
        // Calibration: 4K renders at the previous clamp ceiling
        // (60px schedule, 80px message, ~3 width per scaling unit);
        // smaller viewports now scale proportionally instead of
        // hitting an absolute px ceiling.
        const messageScale = 0.13;     // 25 × 0.13 = 3.25vh = 70px on 4K
        const scheduleScale = 0.111;   // 25 × 0.111 = 2.78vh = 60px on 4K
        r.setProperty('--guide-message-size',
            `${(cfg.message_font_size * messageScale).toFixed(3)}vh`);
        // ch-name + ch-number are sized DIRECTLY in CSS off
        // var(--guide-network-size) so changing this also changes
        // the channel cell typography. ch-number = network-size × 2;
        // on 4K that's 2.78 × 2 = 5.56vh = 120px = 62% of the 9vh
        // (=194px) row.
        r.setProperty('--guide-schedule-size',
            `${(cfg.schedule_font_size * scheduleScale).toFixed(3)}vh`);
        // network_font_size, when set, controls the channel-column
        // typography independently from the schedule grid. Falls back
        // to schedule_font_size when blank — matches the admin form's
        // "Leave blank to follow Schedule font size" affordance.
        const networkPt = cfg.network_font_size || cfg.schedule_font_size;
        r.setProperty('--guide-network-size',
            `${(networkPt * scheduleScale).toFixed(3)}vh`);

        r.setProperty('--guide-top-ratio', String(cfg.top_section_ratio));

        // Network column width — spec uses width / network_width_divisor
        // (default 6.0 = ~16.7%).
        const netPct = (1 / cfg.network_width_divisor) * 100;
        r.setProperty('--network-col-width', `${netPct.toFixed(2)}vw`);
        r.setProperty('--time-col-count', String(cfg.schedule_col_count));

        // Top-half image width — the top-half image's right side
        // lines up exactly with the right-side grid line of the
        // first time slot. Image takes network-col + 1 slot.
        // Time-slot width on the bottom row = (100vw - network) /
        // time-col-count. Image total = network + 1 slot.
        const slotPct = (100 - netPct) / cfg.schedule_col_count;
        const imgTotalPct = netPct + slotPct;
        r.setProperty('--top-image-width', `${imgTotalPct.toFixed(2)}vw`);

        // Data row reverted 13vh → 9vh — the Mac fits 5 rows.
        // With 9vh on 4K (= 194px) the row hosts the network
        // name + giant channel number with ~90% vertical fill and
        // 5 rows fit under the header.
        const dataRowVh = 9;
        const headerRowVh = dataRowVh * 0.6;
        r.setProperty('--data-row-h', `${dataRowVh}vh`);
        r.setProperty('--header-row-h', `${headerRowVh}vh`);
    }

    async function fetchStations() {
        try {
            const all = await window.krevonCommon.fetchStationSummary();
            // Per-player local hide list. Loaded from the LOCAL player
            // (127.0.0.1:7979/player/disabled-channels) — different
            // players can hide different channels independently.
            // Master never sees this list — it's read by the page
            // (which runs in the player's WKWebView) and applied
            // client-side. Failure here is non-fatal: empty hide list
            // means no per-player filtering, master's hidden flag
            // still applies.
            const disabled = await fetchPlayerDisabledChannels();
            // Drop hidden stations (matches guide_frame.html behavior)
            // AND the player's local disabled list. Sort by channel
            // number for stable display. Routing into schedule-walk
            // vs placeholder is decided downstream from the actual
            // fetched-blocks list, not from network_type.
            return all
                .filter(s => !s.hidden)
                .filter(s => !disabled.has(s.channel_number))
                .sort((a, b) =>
                    (a.channel_number || 0) - (b.channel_number || 0));
        } catch (e) {
            console.warn('[guide_channel] station summary fetch failed', e);
            return [];
        }
    }

    /// Returns a Set<int> of channel numbers the LOCAL player has
    /// hidden in its Settings.disabledChannels list.
    ///
    /// Primary source: the `disabled` query param on this page's URL
    /// (e.g. ?disabled=1,5,9), set by the player when it builds the
    /// guide URL. This is the RELIABLE path — the guide is served
    /// from master's origin (its schedule data must come from
    /// master's live DB, not the player's stale local catalog), so a
    /// cross-origin fetch to the player's 127.0.0.1 endpoint is
    /// blocked by WebKit (and is mixed-content when master is HTTPS
    /// via the CF tunnel). The query param rides in the same-origin
    /// page URL so it always works. The cross-origin fetch is kept
    /// only as a legacy fallback for callers that don't pass the
    /// param. Best-effort — anything missing → empty Set.
    async function fetchPlayerDisabledChannels() {
        try {
            const params = new URLSearchParams(window.location.search);
            const raw = params.get('disabled');
            if (raw !== null) {
                return new Set(
                    raw.split(',')
                       .map(s => parseInt(s.trim(), 10))
                       .filter(n => Number.isFinite(n)));
            }
        } catch (_) { /* fall through to the legacy fetch */ }
        // No param: the players add it only when the TV hides something,
        // so nothing is hidden. The fetch below can only work when this
        // page is the player's own (loopback); from the server's address
        // the webview blocks it as cross-origin, and a Windows TV logged
        // that warning every minute (soak 2026-12-04).
        const host = window.location.hostname;
        if (host !== '127.0.0.1' && host !== 'localhost') return new Set();
        // A TV set up before December 2026 listens on 7979, a newer
        // one on 7978 (krevon/listen_port.py).
        for (const port of [7979, 7978]) {
            try {
                const r = await fetch(`http://127.0.0.1:${port}/player/disabled-channels`,
                                      {cache: 'no-store'});
                if (!r.ok) continue;
                const data = await r.json();
                return new Set(data.disabled_channels || []);
            } catch (_) { /* try the next port */ }
        }
        return new Set();
    }

    async function fetchGenres() {
        try {
            const data = await window.krevonApi.get('system/genres');
            const map = {};
            const claimedBy = {};
            // Same alphabetical-tie-break rule used by the portal guide
            // and Mac GuideView so the same show always tints to the
            // same color across clients.
            const names = Object.keys(data || {}).sort();
            for (const name of names) {
                const spec = data[name] || {};
                const hex = spec.color;
                const shows = Array.isArray(spec.shows) ? spec.shows : [];
                if (!hex || !shows.length) continue;
                for (const show of shows) {
                    if (!show || claimedBy[show]) continue;
                    map[show] = hex;
                    claimedBy[show] = name;
                }
            }
            return map;
        } catch (e) {
            console.warn('[guide_channel] genres fetch failed', e);
            return {};
        }
    }

    async function fetchNowShowing() {
        try {
            const resp = await window.krevonApi.get('system/now-showing');
            // Endpoint returns either { now: [...] } or a list — be
            // tolerant.
            const list = (resp && (resp.now || resp.entries || resp)) || [];
            return Array.isArray(list) ? list : [];
        } catch (e) {
            console.warn('[guide_channel] now-showing fetch failed', e);
            return [];
        }
    }

    async function fetchAllSchedules(stationList) {
        // Anchor at the most recent half-hour boundary. Look back 30min
        // to pick up a block already in progress (so it shows with the
        // ‹ chevron) and forward FETCH_LOOKAHEAD_SECONDS.
        const anchor = currentBoundary();
        const fromMs = anchor.getTime() - 30 * 60 * 1000;
        const toMs = anchor.getTime() + FETCH_LOOKAHEAD_SECONDS * 1000;
        const fromStr = formatDateForAPI(new Date(fromMs));
        const toStr = formatDateForAPI(new Date(toMs));

        const results = await Promise.all(stationList.map(async (s) => {
            try {
                const blocks = await window.krevonCommon.fetchSchedule(
                    s.network_name, fromStr, toStr,
                );
                return [s.network_name, blocks || []];
            } catch (e) {
                return [s.network_name, []];
            }
        }));
        const out = {};
        for (const [name, blocks] of results) out[name] = blocks;
        return out;
    }

    // ----- Top half (now-showing rich card OR legacy fallback) --------

    function renderTopHalf() {
        const top = document.getElementById('guide-top');
        if (!top) return;

        // Drop the loading splash on first render.
        const loading = document.getElementById('top-loading');
        if (loading) loading.remove();

        if (nowShowingEntries.length > 0) {
            renderNowShowingCard(top);
        } else {
            renderLegacyCard(top);
        }
        // After paint, scale the show title to fit on one line if
        // it's wider than its container. The top-half show name
        // must never wrap; it shrinks itself to fit on ONE line. Run
        // inside rAF (and a 80ms retry) so layout has settled.
        requestAnimationFrame(fitNowShowingTitle);
        setTimeout(fitNowShowingTitle, 80);
    }

    /**
     * Auto-shrink the now-showing title to fit on a single line.
     * Default font-size is set in CSS via clamp(48px, 7vh, 180px).
     * If the rendered title is wider than its container, scale it
     * down. Floor at 32px so wildly long show names don't shrink to
     * unreadable. Same pattern as fitCellText in the bottom grid.
     */
    function fitNowShowingTitle() {
        // The newest card's title: during a swap the outgoing card is
        // still in the page (removed 450 ms later) and comes first, so
        // querySelector alone fitted the old title and every rotated
        // card wrapped (fixed 2026-12-06).
        const titles = document.querySelectorAll('.now-showing-title');
        const title = titles.length ? titles[titles.length - 1] : null;
        if (!title) return;
        // Reset any prior inline override so we start from CSS default.
        title.style.removeProperty('font-size');
        // Force single-line measurement. Without nowrap the natural
        // scrollWidth equals clientWidth (text wraps within the
        // container) and we'd never detect overflow.
        title.style.whiteSpace = 'nowrap';
        const natural = title.scrollWidth;
        const visible = title.parentElement
            ? title.parentElement.clientWidth
            : title.clientWidth;
        if (visible <= 0) {
            // Container not laid out — leave nowrap so when layout
            // settles the next pass measures correctly.
            return;
        }
        if (natural <= visible) {
            // Fits at default size — keep it on one line via nowrap.
            return;
        }
        const baseSize = parseFloat(getComputedStyle(title).fontSize);
        if (!baseSize) return;
        // 0.95 = small safety margin so the shrunk text doesn't butt
        // against the container's right edge.
        const ratio = (visible / natural) * 0.95;
        const newSize = Math.max(32, Math.floor(baseSize * ratio));
        title.style.fontSize = `${newSize}px`;
    }

    function renderNowShowingCard(top) {
        const entry = currentNowShowingEntry();
        if (!entry) {
            renderLegacyCard(top);
            return;
        }

        const card = document.createElement('div');
        card.className = 'now-showing-card';

        // Image pane (left)
        const imgPane = document.createElement('div');
        imgPane.className = 'now-showing-image-pane';
        const stillUrl = resolveStillUrl(entry);
        if (stillUrl) {
            const img = document.createElement('img');
            img.src = stillUrl;
            img.alt = entry.show_title || entry.network_name || '';
            img.referrerPolicy = 'no-referrer';
            imgPane.appendChild(img);
        }

        // Text pane (right)
        const textPane = document.createElement('div');
        textPane.className = 'now-showing-text-pane';
        const inner = document.createElement('div');
        inner.className = 'now-showing-text-inner';

        const ch = entry.channel_number != null ? entry.channel_number : '?';
        const net = (entry.network_name || '').trim() || 'NETWORK';

        const header = document.createElement('div');
        header.className = 'now-showing-header';
        header.textContent = `Now on Ch ${ch} — ${net}`;

        const divider = document.createElement('div');
        divider.className = 'now-showing-divider';

        const title = document.createElement('div');
        title.className = 'now-showing-title';
        title.textContent = (entry.show_title || entry.title || 'Untitled').trim();

        inner.appendChild(header);
        inner.appendChild(divider);
        inner.appendChild(title);

        // Episode line — "S1 E21 — "Flu Attack" [NEW]"
        const epLineParts = buildEpisodeLineParts(entry);
        if (epLineParts.text || epLineParts.isNew) {
            const ep = document.createElement('div');
            ep.className = 'now-showing-episode';
            if (epLineParts.text) {
                const span = document.createElement('span');
                span.textContent = epLineParts.text;
                ep.appendChild(span);
            }
            if (epLineParts.isNew) {
                const pill = document.createElement('span');
                pill.className = 'new-pill';
                pill.textContent = 'NEW';
                ep.appendChild(pill);
            }
            inner.appendChild(ep);
        }

        if (entry.episode_overview) {
            const overview = document.createElement('div');
            overview.className = 'now-showing-overview';
            overview.textContent = entry.episode_overview;
            inner.appendChild(overview);
        }

        textPane.appendChild(inner);
        card.appendChild(imgPane);
        card.appendChild(textPane);

        // Cross-fade swap: the existing card (if any) fades out, then
        // the new one fades in. Slight overlap looks more natural than
        // a hard swap on rotation.
        swapTopHalfChild(top, card);
    }

    function buildEpisodeLineParts(entry) {
        const parts = [];
        const sn = entry.season_number;
        const en = entry.episode_number;
        if (sn != null && en != null) {
            parts.push(`S${sn} E${en}`);
        } else if (en != null) {
            parts.push(`E${en}`);
        }
        if (entry.episode_title) {
            // A movie has no numbers, just its year: "1994", without the
            // dash that joins it to an episode number (fixed 2026-12-06).
            parts.push(parts.length ? `— "${entry.episode_title}"` : `"${entry.episode_title}"`);
        }
        return {
            text: parts.join(' '),
            isNew: !!entry.is_new,
        };
    }

    function resolveStillUrl(entry) {
        // Prefer pre-composed absolute URL from the API. Fall back to
        // composing TMDB still URL from a relative path.
        if (entry.episode_still_url) return entry.episode_still_url;
        if (entry.still_url) return entry.still_url;
        const path = entry.episode_still_path || entry.still_path;
        if (path && path.startsWith('/')) {
            return TMDB_STILL_BASE + path;
        }
        if (path && (path.startsWith('http://') || path.startsWith('https://'))) {
            return path;
        }
        return null;
    }

    function renderLegacyCard(top) {
        const messages = guideConfig.messages || [];
        const images = guideConfig.images || [];

        // No pictures of the Guide's own → the Krevon card (release
        // review 2026-11-28: Krevon ships no pictures). A Guide with
        // its own pictures keeps the picture + message rotation below.
        const hasPicture = images.some(
            p => typeof p === 'string' && p.trim() !== '');
        if (!hasPicture) {
            renderKrevonCard(top, messages);
            return;
        }

        const card = document.createElement('div');
        card.className = 'legacy-card';
        // Image pane
        const imgPane = document.createElement('div');
        imgPane.className = 'legacy-image-pane';
        if (images.length) {
            const path = images[legacyRotationIndex % images.length];
            if (path) {
                const img = document.createElement('img');
                img.src = resolveRuntimeAssetUrl(path);
                img.alt = '';
                imgPane.appendChild(img);
            }
        }
        // Message pane
        const msgPane = document.createElement('div');
        msgPane.className = 'legacy-message-pane';
        if (messages.length) {
            msgPane.textContent = messages[legacyRotationIndex % messages.length];
        }
        card.appendChild(imgPane);
        card.appendChild(msgPane);

        swapTopHalfChild(top, card);
    }

    /** Today's date for the card's label: "Friday, December 4". */
    function cardDate() {
        return new Date().toLocaleDateString(undefined,
            { weekday: 'long', month: 'long', day: 'numeric' });
    }

    /**
     * The Guide's own card: today's date and the Guide's message (rotating
     * through its messages, if it has several). No Krevon name or icon on
     * a household's TV (2026-12-04). Built once and then
     * kept — a rotation tick or the 60s refresh only changes the text —
     * so the slow drift and wander run on uninterrupted instead of
     * restarting every few seconds. Look and motion live in
     * guide_channel.css (.krevon-card).
     */
    function renderKrevonCard(top, messages) {
        const lines = (messages || []).filter(
            m => typeof m === 'string' && m.trim() !== '');
        const text = lines.length
            ? lines[legacyRotationIndex % lines.length] : '';

        const live = top.querySelector('.krevon-card:not(.fading-out)');
        if (live) {
            const dateEl = live.querySelector('.kc-brand');
            if (dateEl && dateEl.textContent !== cardDate()) dateEl.textContent = cardDate();
            const msgEl = live.querySelector('.kc-message');
            if (msgEl && msgEl.dataset.text !== text) {
                msgEl.dataset.text = text;
                msgEl.classList.add('kc-swap');
                setTimeout(() => {
                    if (msgEl.dataset.text !== text) return;  // a newer swap won
                    msgEl.textContent = text;
                    live.classList.toggle('kc-no-message', !text);
                    msgEl.classList.remove('kc-swap');
                }, 500);
            }
            return;
        }

        const card = document.createElement('div');
        card.className = 'legacy-card krevon-card' + (text ? '' : ' kc-no-message');
        card.innerHTML =
            '<div class="kc-light kc-l1"></div>' +
            '<div class="kc-light kc-l2"></div>' +
            '<div class="kc-light kc-l3"></div>' +
            '<div class="kc-vignette"></div>' +
            '<div class="kc-stage"><div class="kc-panel">' +
                '<div class="kc-text">' +
                    '<div class="kc-brand"></div>' +
                    '<div class="kc-message"></div>' +
                '</div>' +
            '</div></div>';
        card.querySelector('.kc-brand').textContent = cardDate();
        const msgEl = card.querySelector('.kc-message');
        msgEl.textContent = text;      // textContent: messages are plain text
        msgEl.dataset.text = text;
        swapTopHalfChild(top, card);
    }

    function swapTopHalfChild(top, newChild) {
        // Find the prior card child (might be either type).
        const priors = Array.from(top.querySelectorAll('.now-showing-card, .legacy-card'));
        if (priors.length === 0) {
            top.appendChild(newChild);
            return;
        }
        // Fade out priors, append new child invisible, fade it in next
        // frame. Cleanup priors after fade completes.
        for (const p of priors) p.classList.add('fading-out');
        newChild.classList.add('fading-out');
        top.appendChild(newChild);
        requestAnimationFrame(() => {
            requestAnimationFrame(() => {
                newChild.classList.remove('fading-out');
            });
        });
        setTimeout(() => {
            for (const p of priors) {
                if (p.parentNode === top) p.remove();
            }
        }, 450);
    }

    function resolveRuntimeAssetUrl(masterRelative) {
        // guide.json `images` paths look like "runtime/guide_images/x.png".
        // Master serves replicable runtime files via
        // /system/runtime-assets/<path-below-runtime>. Strip a leading
        // "runtime/" if present.
        if (!masterRelative) return '';
        let p = masterRelative.replace(/^\/+/, '');
        if (p.startsWith('runtime/')) p = p.slice('runtime/'.length);
        return `/system/runtime-assets/${encodeURIComponent(p)
            .replace(/%2F/g, '/')}`;
    }

    function currentNowShowingEntry() {
        if (!nowShowingEntries.length) return null;
        if (nowShowingCursor < 0 ||
            nowShowingCursor >= nowShowingEntries.length) {
            nowShowingCursor = 0;
        }
        return nowShowingEntries[nowShowingCursor];
    }

    function updateNowShowing(entries) {
        nowShowingEntries = entries || [];
        // Clamp cursor in case the list shrank during a refresh.
        if (nowShowingCursor >= nowShowingEntries.length) {
            nowShowingCursor = 0;
        }
    }

    function advanceNowShowing() {
        if (!nowShowingEntries.length) return;
        nowShowingCursor =
            (nowShowingCursor + 1) % nowShowingEntries.length;
        renderTopHalf();
    }

    function advanceLegacy() {
        legacyRotationIndex = (legacyRotationIndex + 1) | 0;
        // Only re-render if we're currently SHOWING the legacy card.
        // The now-showing path drives its own rotation.
        if (nowShowingEntries.length === 0) {
            renderTopHalf();
        }
    }

    // ----- Bottom half (schedule grid) --------------------------------

    function renderGrid() {
        renderGridHeader();
        renderGridRows();
        // DON'T reset scroll position — every 60s refresh re-renders
        // the grid, and a hard reset would visibly jump back to
        // channel 1. Instead, recompute loopHeight (which adapts to
        // a possibly-changed station count) and modulo y by it so
        // we stay continuously scrolling. Bug: just shy of channel
        // 12 (TestCharlie) the scroll reset back to channel 1 at
        // the top.
        recomputeScrollLoop();
        if (scrollState.loopHeightPx > 0) {
            scrollState.y = scrollState.y % scrollState.loopHeightPx;
        }
        scrollState.lastTickMs = 0;     // re-anchor dt clock
        const rowsEl = document.getElementById('grid-rows');
        if (rowsEl) {
            rowsEl.style.transform = `translateY(${-scrollState.y.toFixed(2)}px)`;
        }
        // Auto-shrink any block-cell whose title would otherwise
        // overflow — it should shrink, not overflow. Run TWICE:
        // once at next rAF (layout settled after the DOM mutation)
        // and again 80ms later as a belt-and-suspenders pass for
        // any cell whose layout was delayed by webfont async-load
        // or whose clientWidth was 0 the first time. The first pass
        // also clears prior inline font-sizes so a re-render starts
        // from the CSS default.
        requestAnimationFrame(fitAllCellTexts);
        setTimeout(fitAllCellTexts, 80);
    }

    function fitAllCellTexts() {
        const cells = document.querySelectorAll('.block-cell');
        for (const cell of cells) {
            fitCellText(cell);
        }
    }

    /**
     * Shrink a single cell's font-size if its content would overflow
     * the available width. Single-pass: measure scrollWidth (natural
     * text width) vs clientWidth (cell visible width), compute the
     * needed scale ratio, apply it. Floor at 24px so a wildly long
     * title doesn't shrink to unreadable. The cell's CSS still has
     * white-space:nowrap + overflow:hidden as belt-and-suspenders.
     */
    function fitCellText(cell) {
        if (!cell) return;
        // Reset any prior inline override (use removeProperty rather
        // than = '' which doesn't always clear in every engine) so
        // the measurement below sees the CSS-default size.
        cell.style.removeProperty('font-size');
        const natural = cell.scrollWidth;
        const visible = cell.clientWidth;
        if (visible <= 0) return;          // not laid out yet, retry next pass
        if (natural <= visible) return;    // already fits
        const baseSize = parseFloat(getComputedStyle(cell).fontSize);
        if (!baseSize) return;
        // 0.80 = aggressive shrink margin so the text has visible
        // breathing room on the right of the cell; the text must
        // not touch the cell's right edge. Lower number = more
        // space between text right-edge and cell right-edge.
        const ratio = (visible / natural) * 0.80;
        const newSize = Math.max(24, Math.floor(baseSize * ratio));
        cell.style.fontSize = `${newSize}px`;
    }

    function renderGridHeader() {
        const hdr = document.getElementById('grid-header');
        if (!hdr) return;
        // Keep the static clock cell, replace any existing time cells.
        const clockCell = document.getElementById('clock-cell');
        hdr.innerHTML = '';
        if (clockCell) {
            updateClockCell();
            hdr.appendChild(clockCell);
        } else {
            // Defensive — first paint without the static element.
            const c = document.createElement('div');
            c.id = 'clock-cell';
            c.className = 'header-cell clock-cell';
            updateClockCell(c);
            hdr.appendChild(c);
        }
        const slotCount = guideConfig.schedule_col_count || DEFAULT_SLOT_COUNT;
        const anchor = currentBoundary();
        headerAnchorMs = anchor.getTime();
        for (let i = 0; i < slotCount; i++) {
            const slotTime = new Date(anchor.getTime() + i * SLOT_SECONDS * 1000);
            const cell = document.createElement('div');
            cell.className = 'header-cell time-cell';
            cell.textContent = format12h(slotTime);
            hdr.appendChild(cell);
        }
    }

    function renderGridRows() {
        const rowsEl = document.getElementById('grid-rows');
        if (!rowsEl) return;
        rowsEl.innerHTML = '';

        for (const station of stations) {
            const row = buildStationRow(station);
            rowsEl.appendChild(row);
        }

        // Append a CLONE of every row so the rAF scroll loop can wrap
        // seamlessly: when the original row scrolls off the top, the
        // clone is already in place + we reset y by the height of one
        // copy. Same trick the Mac LoopingChannelGrid uses (just in
        // CSS-translate-land instead of NSScrollView-land).
        const allRows = Array.from(rowsEl.children);
        for (const r of allRows) {
            rowsEl.appendChild(r.cloneNode(true));
        }
    }

    function buildStationRow(station) {
        const row = document.createElement('div');
        row.className = 'grid-row';
        row.dataset.station = station.network_name;

        // Channel column — name on top, big number underneath.
        const ch = document.createElement('div');
        ch.className = 'row-channel-cell';
        const chName = document.createElement('span');
        chName.className = 'ch-name';
        chName.textContent = station.network_name;
        const chNum = document.createElement('span');
        chNum.className = 'ch-number';
        chNum.textContent = (station.channel_number != null
            ? String(station.channel_number) : '?');
        ch.appendChild(chName);
        ch.appendChild(chNum);
        row.appendChild(ch);

        // Block area — position:relative container hosting absolutely-
        // positioned block cells. Each cell knows its own left + width
        // percentage so cell boundaries don't depend on sibling sums
        // (which produced sub-pixel drift between rows with different
        // block counts).
        const blocksEl = document.createElement('div');
        blocksEl.className = 'row-blocks';

        const blocks = scheduleByStation[station.network_name] || [];
        const cells = computeRowCells(station, blocks);
        for (const cell of cells) {
            blocksEl.appendChild(buildBlockCell(cell));
        }

        row.appendChild(blocksEl);
        return row;
    }

    function computeRowCells(station, blocks) {
        // Map raw schedule blocks → cells whose `widthSeconds` sums to
        // VIEW_WINDOW_SECONDS. Mirrors the Mac GuideViewBuilder.buildBlocks
        // logic: clamp to view window, fill gaps with "Off Air", emit a
        // single placeholder for non-standard channels (web/guide).
        const anchor = currentBoundary().getTime();
        const endMs = anchor + VIEW_WINDOW_SECONDS * 1000;

        // Filter out LiquidLoopBlock blocks — music channels
        // use these for their continuous playlists. Their block.title
        // is the network_name (e.g. 'Punk'), and they typically span
        // 24h with no show_title enrichment, which would mis-render
        // the row as if it were a 24-hour-long show. By design,
        // those rows should show the station's guide_description
        // instead. After filtering, a station with ONLY loop blocks
        // ends up with blocks.length === 0 → falls into the
        // placeholder branch below.
        //
        // Same treatment for `playlist` station type: the per-block
        // schedule is real (one block per video, often 3-5 min), but
        // rendering each as its own cell produces a wall of unreadable
        // micro-cards. Design decision 2026-05-04: collapse to the single
        // description placeholder, same as loop. We drop ALL blocks
        // for a playlist station so the empty-blocks gate below kicks
        // in and the placeholder branch fires.
        const stationType = (station && (station.network_type || '')).toLowerCase();
        const isPlaylist = stationType === 'playlist';
        const realBlocks = isPlaylist
            ? []
            : (blocks || []).filter(
                b => b && b.liquid_type !== 'LiquidLoopBlock'
            );

        // Rule: anything without liquidblocks shows the guide
        // description. The cleanest
        // gate is the actual fetched (real, non-loop) blocks array
        // — if it's empty, there's nothing scheduled to render, so
        // show the station's guide_description across the row.
        if (!realBlocks.length) {
            return [{
                title: placeholderTitle(station),
                leftSeconds: 0,
                widthSeconds: VIEW_WINDOW_SECONDS,
                startedEarlier: false,
                endsLater: false,
                showTitle: null,
                episodeTitle: null,
                tag: null,
                isPlaceholder: true,
            }];
        }
        // From here down work off realBlocks (loop blocks dropped).
        blocks = realBlocks;

        // Walk forward from anchor, emitting cells for blocks in
        // chronological order. Filter to only blocks that overlap
        // [anchor, endMs).
        const overlapping = [];
        for (const b of blocks) {
            const s = parseDate(b.start_time);
            const e = parseDate(b.end_time);
            if (!s || !e) continue;
            if (e.getTime() <= anchor || s.getTime() >= endMs) continue;
            overlapping.push({ block: b, s: s.getTime(), e: e.getTime() });
        }
        overlapping.sort((a, b) => a.s - b.s);

        // A back-to-back station (2026-12-07) plays several episodes of
        // one show in a row, off the half hour: one cell with the show's
        // name (the info banner still names the episode on now).
        const runs = (station && station.commercials === 'back_to_back')
            ? mergeShowRuns(overlapping) : overlapping;

        const out = [];
        let cursor = anchor;
        for (const item of runs) {
            const visStart = Math.max(item.s, anchor);
            const visEnd = Math.min(item.e, endMs);
            if (visStart > cursor) {
                // Off-Air gap fills the time before this block starts.
                out.push({
                    title: 'Off Air',
                    leftSeconds: (cursor - anchor) / 1000,
                    widthSeconds: (visStart - cursor) / 1000,
                    startedEarlier: false,
                    endsLater: false,
                    showTitle: null,
                    episodeTitle: null,
                    tag: null,
                    isOffAir: true,
                });
            }
            const span = visEnd - visStart;
            if (span > 0) {
                // V2 stacked blocks (e.g. 2-3 short eps in one slot)
                // serialize content as a LIST of catalog entries.
                // Single-content blocks remain as a plain object.
                // Normalize to "first content entry" for the per-cell
                // metadata (title, tag, show). The block's title
                // already has "(+ N more)" annotation for stacks.
                const rawContent = item.block.content;
                const content = Array.isArray(rawContent)
                    ? (rawContent[0] || {})
                    : (rawContent || {});
                out.push({
                    title: item.block.title || 'Untitled',
                    // leftSeconds derived from this block's actual
                    // visStart, NOT from cumulative sum of preceding
                    // cells. That decoupling is what avoids drift.
                    leftSeconds: (visStart - anchor) / 1000,
                    widthSeconds: span / 1000,
                    startedEarlier: item.s < anchor,
                    endsLater: item.e > endMs,
                    showTitle: content.show_title || null,
                    episodeTitle: item.merged ? null : (content.episode_title || null),
                    tag: content.tag || null,
                    startMs: item.s,
                });
            }
            cursor = visEnd;
            if (cursor >= endMs) break;
        }
        if (cursor < endMs) {
            const remaining = (endMs - cursor) / 1000;
            out.push({
                title: '(no programming)',
                leftSeconds: (cursor - anchor) / 1000,
                widthSeconds: remaining,
                startedEarlier: false,
                endsLater: false,
                showTitle: null,
                episodeTitle: null,
                tag: null,
                isPlaceholder: true,
                isNoProgramming: true,
            });
        }

        return out;
    }

    // Consecutive blocks of the same show, end to start, as one item.
    function mergeShowRuns(items) {
        const showOf = it => {
            const c = Array.isArray(it.block.content) ? (it.block.content[0] || {}) : (it.block.content || {});
            return (c.show_title || '').trim();
        };
        const out = [];
        for (const it of items) {
            const prev = out[out.length - 1];
            const show = showOf(it);
            if (prev && show && prev.show === show && Math.abs(prev.e - it.s) < 2000) {
                prev.e = it.e;
                prev.merged = true;
                continue;
            }
            out.push({block: it.block, s: it.s, e: it.e, show, merged: false});
        }
        return out;
    }

    // "7:23" — a cell that starts off the half hour shows its start.
    function offGridLabel(ms) {
        const d = new Date(ms);
        if (d.getMinutes() % 30 === 0 && d.getSeconds() === 0) return '';
        const h = d.getHours() % 12 || 12;
        return `${h}:${String(d.getMinutes()).padStart(2, '0')}`;
    }

    // Under this many seconds a cell is a sliver: no title, just its edge.
    const SLIVER_SECONDS = 6 * 60;

    function buildBlockCell(cell) {
        const el = document.createElement('div');
        el.className = 'block-cell';
        if (cell.isPlaceholder) el.classList.add('placeholder');
        if (cell.isOffAir) el.classList.add('off-air');
        if (cell.isNoProgramming) el.classList.add('no-programming');

        // Absolute-positioned within row-blocks. left + width set
        // as percentages derived from this cell's OWN time range
        // (not from cumulative-sum-of-siblings), so cell boundaries
        // land at the same percentage across rows regardless of how
        // many blocks the row has. Matches guide_frame.html's
        // approach. Eliminated the flex-grow sub-pixel drift seen
        // between Firefly (60min) and Golden Girls (30min)
        // rows.
        const leftPct = (cell.leftSeconds / VIEW_WINDOW_SECONDS) * 100;
        const widthPct = (cell.widthSeconds / VIEW_WINDOW_SECONDS) * 100;
        el.style.left = `${leftPct}%`;
        el.style.width = `${widthPct}%`;

        // Genre tint — apply when the block's tag is in our color map.
        // The tint shows AS the cell background; the bottom-half blue
        // doesn't show through. Mac uses opacity 0.55 over the panel
        // bg; we emulate by serving the genre color directly with
        // alpha so different blue panels render consistently.
        if (cell.tag && genreColorByTag[cell.tag]) {
            const hex = genreColorByTag[cell.tag];
            el.style.backgroundColor = hexWithAlpha(hex, 0.55);
        }

        // Build title text. Show name preferred over filename-derived
        // title, with leading/trailing chevrons for blocks that extend
        // past the visible window.
        let title = (cell.showTitle || cell.title || '').trim() || 'Untitled';
        const sliver = !cell.isPlaceholder && !cell.isOffAir && cell.widthSeconds < SLIVER_SECONDS;
        if (sliver) title = '';
        else if (cell.startMs && !cell.startedEarlier) {
            const at = offGridLabel(cell.startMs);
            if (at) title = `${at} ${title}`;
        }
        if (cell.startedEarlier) {
            const lead = document.createElement('span');
            lead.className = 'chevron-leading';
            lead.textContent = '‹';
            el.appendChild(lead);
            el.classList.add('has-leading-chevron');
        }
        const titleSpan = document.createElement('span');
        // Tagged so .block-cell.has-leading-chevron > .block-title CSS
        // can target this span specifically (not the chevron spans).
        titleSpan.className = 'block-title';
        titleSpan.textContent = title;
        el.appendChild(titleSpan);
        if (cell.endsLater) {
            const trail = document.createElement('span');
            trail.className = 'chevron-trailing';
            trail.textContent = '›';
            el.appendChild(trail);
            el.classList.add('has-trailing-chevron');
        }

        return el;
    }

    function placeholderTitle(station) {
        // Prefer the station's guide_description (which the user
        // sets in their station config) over any generic per-type
        // fallback. Rule: anything without liquidblocks shows the
        // guide description.
        const desc = (station.guide_description || '').trim();
        if (desc) return desc;
        return station.network_name || '';
    }

    // ----- Auto-scroll loop -------------------------------------------

    function recomputeScrollLoop() {
        const rowsEl = document.getElementById('grid-rows');
        if (!rowsEl || !stations.length) {
            scrollState.loopHeightPx = 0;
            return;
        }
        // Compute loopHeight from a single row's measured height ×
        // station count — bulletproof against the previous
        // 'totalH / 2' approach which depended on the cloned rows
        // being measured by scrollHeight at the right moment. If the
        // clones weren't yet laid out (or weren't appended for any
        // reason), totalH was N×rowH instead of 2N×rowH and the
        // /2 made loopHeight half of what it should be — the
        // scroll bounced back at row 11 (TestCharlie) instead of
        // making it through all 22 stations.
        const firstRow = rowsEl.querySelector('.grid-row');
        if (!firstRow) {
            scrollState.loopHeightPx = 0;
            return;
        }
        const rowH = firstRow.getBoundingClientRect().height;
        scrollState.loopHeightPx = Math.max(0, rowH * stations.length);
    }

    function scrollTick(nowMs) {
        timers.scrollRAF = requestAnimationFrame(scrollTick);
        if (!scrollState.lastTickMs) {
            scrollState.lastTickMs = nowMs;
            return;
        }
        const dt = (nowMs - scrollState.lastTickMs) / 1000;
        scrollState.lastTickMs = nowMs;

        const speed = guideConfig.scroll_speed || 0;
        if (speed <= 0 || scrollState.loopHeightPx <= 0) return;

        scrollState.y += dt * SCROLL_PIXELS_PER_SECOND_BASE * speed;
        // Wrap so we never hit the end of the cloned tail.
        if (scrollState.y >= scrollState.loopHeightPx) {
            scrollState.y -= scrollState.loopHeightPx;
        }
        const rowsEl = document.getElementById('grid-rows');
        if (rowsEl) {
            rowsEl.style.transform = `translateY(${-scrollState.y.toFixed(2)}px)`;
        }
    }

    // ----- Clock cell -------------------------------------------------

    function updateClockCell(cellOpt) {
        const cell = cellOpt || document.getElementById('clock-cell');
        if (!cell) return;
        // Format: "Sunday  11:32 PM" — weekday + double-space + 12-hour.
        // The double space mirrors the legacy guide_tk.py spacing
        // and the Mac reference. Fits the worst-case
        // "Wednesday  12:00 AM" (19 chars) at the 0.85× clock-cell
        // font (51px on 4K, ~92% utilization of the 624px usable
        // cell width).
        const now = new Date();
        const weekday = now.toLocaleDateString('en-US', { weekday: 'long' });
        cell.textContent = `${weekday}  ${format12h(now)}`;
        // At :00 and :30 the time slots and the grid move on with the
        // clock, instead of waiting up to a minute for the next refresh
        // (fixed 2026-12-06).
        if (!cellOpt && headerAnchorMs !== null && !boundaryRefreshPending
                && currentBoundary().getTime() !== headerAnchorMs) {
            boundaryRefreshPending = true;
            Promise.resolve(refreshTick()).finally(() => { boundaryRefreshPending = false; });
        }
    }

    // ----- Timers -----------------------------------------------------

    function startTimers() {
        stopTimers();
        timers.clock = setInterval(updateClockCell, CLOCK_INTERVAL_MS);

        const rotMs = Math.max(1, guideConfig.message_rotation_rate || 10) * 1000;
        timers.rotation = setInterval(advanceLegacy, rotMs);
        timers.nowShowing = setInterval(advanceNowShowing, NOW_SHOWING_ROTATION_SEC * 1000);

        timers.refresh = setInterval(refreshTick, REFRESH_INTERVAL_MS);

        // Kick off the rAF scroll loop.
        timers.scrollRAF = requestAnimationFrame(scrollTick);
    }

    function stopTimers() {
        if (timers.clock) clearInterval(timers.clock);
        if (timers.rotation) clearInterval(timers.rotation);
        if (timers.nowShowing) clearInterval(timers.nowShowing);
        if (timers.refresh) clearInterval(timers.refresh);
        if (timers.scrollRAF) cancelAnimationFrame(timers.scrollRAF);
        timers = { clock: null, rotation: null, nowShowing: null,
                   refresh: null, scrollRAF: null };
    }

    async function refreshTick() {
        // Refresh schedule + now-showing + guide config. Stations and
        // genres rarely change but it's cheap to refetch everything in
        // parallel.
        try {
            const [config, stationList, genres, nowShowing] = await Promise.all([
                fetchGuideConfig(),
                fetchStations(),
                fetchGenres(),
                fetchNowShowing(),
            ]);
            const prevScrollSpeed = guideConfig.scroll_speed;
            const prevTopRatio = guideConfig.top_section_ratio;
            const prevImages = JSON.stringify(guideConfig.images);
            guideConfig = config;
            applyConfigToCSS(guideConfig);
            stations = stationList;
            genreColorByTag = genres;
            updateNowShowing(nowShowing);
            scheduleByStation = await fetchAllSchedules(stations);
            renderGrid();
            renderTopHalf();
            recomputeScrollLoop();
            // If scroll_speed flipped to/from 0, restart the rAF loop
            // (it just bails when speed=0; restart is automatic).
        } catch (e) {
            console.warn('[guide_channel] refresh tick failed', e);
        }
    }

    // ----- Helpers ----------------------------------------------------

    function currentBoundary() {
        const now = new Date();
        const slot = Math.floor(now.getMinutes() / 30) * 30;
        return new Date(now.getFullYear(), now.getMonth(), now.getDate(),
                        now.getHours(), slot, 0, 0);
    }

    function format12h(date) {
        // "11:30 PM" — no leading zero on hour, uppercase AM/PM (matches
        // the Mac h:mm a format and the Tk %-I:%M %p).
        return date.toLocaleTimeString('en-US', {
            hour: 'numeric', minute: '2-digit', hour12: true,
        });
    }

    function formatDateForAPI(date) {
        const yr = date.getFullYear();
        const mo = String(date.getMonth() + 1).padStart(2, '0');
        const dy = String(date.getDate()).padStart(2, '0');
        const hr = String(date.getHours()).padStart(2, '0');
        const mn = String(date.getMinutes()).padStart(2, '0');
        const sc = String(date.getSeconds()).padStart(2, '0');
        return `${yr}-${mo}-${dy}T${hr}:${mn}:${sc}`;
    }

    function parseDate(s) {
        if (!s) return null;
        const d = new Date(s);
        if (isNaN(d.getTime())) return null;
        return d;
    }

    function hexWithAlpha(hex, alpha) {
        if (typeof hex !== 'string' || hex[0] !== '#') return hex;
        let s = hex.slice(1);
        if (s.length === 3) s = s.split('').map(c => c + c).join('');
        if (s.length !== 6 && s.length !== 8) return hex;
        const r = parseInt(s.slice(0, 2), 16);
        const g = parseInt(s.slice(2, 4), 16);
        const b = parseInt(s.slice(4, 6), 16);
        return `rgba(${r}, ${g}, ${b}, ${alpha})`;
    }

    // Tk-named color → hex. Keep the common names the Krevon community
    // uses; matches the Mac tkColor() table.
    const TK_NAMED_COLORS = {
        white:     '#ffffff',
        black:     '#000000',
        yellow:    '#ffff00',
        red:       '#ff0000',
        green:     '#00ff00',
        blue:      '#0000ff',
        blue1:     '#0000ff',
        blue2:     '#0000ee',
        blue3:     '#0000cd',
        blue4:     '#00008b',
        navy:      '#000080',
        darkblue:  '#00008b',
        lightblue: '#add8e6',
        skyblue:   '#87ceeb',
        cyan:      '#00ffff',
        magenta:   '#ff00ff',
        purple:    '#a020f0',
        orange:    '#ffa500',
        gray:      '#808080',
        grey:      '#808080',
        gray60:    '#999999',
        gray80:    '#cccccc',
    };

    function tkColorToHex(name) {
        if (!name) return '#ffffff';
        const s = String(name).trim().toLowerCase();
        if (s.startsWith('#')) return s;
        if (TK_NAMED_COLORS[s]) return TK_NAMED_COLORS[s];
        // Fallback — let the browser parse it via a temp element. Some
        // X11 names (gray45 etc.) work that way.
        try {
            const el = document.createElement('div');
            el.style.color = name;
            document.body.appendChild(el);
            const computed = getComputedStyle(el).color;
            el.remove();
            // computed is "rgb(r, g, b)" or "rgba(...)"; convert to hex.
            const m = computed.match(/^rgba?\((\d+),\s*(\d+),\s*(\d+)/);
            if (m) {
                const r = parseInt(m[1], 10);
                const g = parseInt(m[2], 10);
                const b = parseInt(m[3], 10);
                return '#' + [r, g, b].map(v => v.toString(16).padStart(2, '0')).join('');
            }
        } catch (_) { /* ignore */ }
        return '#ffffff';
    }
})();

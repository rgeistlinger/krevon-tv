// ============================================================
// Krevon Web Player — shared in-browser playback shell
// ------------------------------------------------------------
// One-call API. Consumer hands over an entry_uuid (and optional
// hooks); we fetch /library/entries/{uuid}/playable, render a
// full-viewport <video> overlay with custom Krevon-themed
// controls, post progress to /watch-progress on a throttle,
// and surface the autoplay-next slide-in near the end.
//
// Usage:
//     KrevonWebPlayer.open({
//         entryUuid: 'abc...',
//         onClose: () => navigateBackToShowDetail(),
//     });
//
// Designed to be reused for PPV / Movies / Music later — the
// only TV-specific surface is the autoplay-next overlay, and
// that no-ops when /playable returns next_episode === null.
//
// Phase A.2 of in-browser TV Shows on demand (2026-05-21).
// ============================================================

(function () {
    'use strict';

    // How often to POST /watch-progress while playing. 10s matches
    // the spec; on pause / close / seek-end we POST immediately so
    // the rail reflects reality fast.
    const PROGRESS_INTERVAL_MS = 10000;
    // Show the autoplay-next overlay when this many seconds remain.
    // The countdown shown in the card mirrors the actual remaining
    // time (Math.ceil) so it counts down naturally as the episode
    // plays out, and the automatic transition fires on the video's
    // own `ended` event — not on a fixed timer. Some shows have
    // content right up to the file's last few seconds; advancing
    // before `ended` cuts off the last beats. 2026-05-21.
    const AUTOPLAY_NEXT_THRESHOLD_S = 30;
    // Hide chrome after this many ms of idle (no mouse / no keys).
    const IDLE_HIDE_MS = 3000;
    // Resume-prompt threshold: only ask when we have ≥30s of saved
    // position (below that the user probably bumped play accidentally).
    const RESUME_PROMPT_MIN_S = 30;
    // Singleton state — one player at a time. open() while one is
    // already open closes the previous instance first.
    let activeSession = null;

    // hls.js loader — lazily injects the CDN script the first time we
    // hit an HLS variant, then caches the promise so subsequent
    // sessions just await the already-resolved module. Same CDN +
    // version as ppv_browser_player.html. Safari has native HLS and
    // never triggers this path.
    const HLS_JS_URL = '/static/vendor/hls.min.js';
    // Live cushion: buffered seconds to have before playback starts,
    // and the longest we'll wait for it (tune-in or a refill).
    const LIVE_START_CUSHION_S = 8;
    const LIVE_START_MAX_WAIT_MS = 15000;
    let _hlsJsPromise = null;
    function _ensureHlsJs() {
        if (window.Hls) return Promise.resolve(window.Hls);
        if (_hlsJsPromise) return _hlsJsPromise;
        _hlsJsPromise = new Promise((resolve, reject) => {
            const s = document.createElement('script');
            s.src = HLS_JS_URL;
            s.async = true;
            s.onload = () => resolve(window.Hls);
            s.onerror = () => { _hlsJsPromise = null; reject(new Error('hls.js failed to load')); };
            document.head.appendChild(s);
        });
        return _hlsJsPromise;
    }

    // Decide HLS vs direct-file for a given variant + URL. Variants
    // can flag themselves via `kind: 'hls'`; we also sniff the URL
    // for a `.m3u8` extension so a backend that just emits the URL
    // without the kind field still gets the right pipeline.
    function _isHlsSource(variant, url) {
        if (variant && variant.kind === 'hls') return true;
        return /\.m3u8(\?|$)/i.test(url || '');
    }

    // Detect "Safari-family without MSE workaround" — Chrome on macOS
    // advertises canPlayType('application/vnd.apple.mpegurl') but its
    // native HLS implementation is broken (MediaError code=4 on real
    // streams), so we explicitly prefer hls.js whenever MSE is
    // available and only fall back to native HLS on actual Safari/iOS.
    // Mirrors the gate in ppv_browser_player.html.
    function _preferNativeHls(video) {
        const ua = navigator.userAgent || '';
        const isAppleSafari = /Safari/.test(ua) && !/Chrome|CriOS|Edg|Android/i.test(ua);
        return isAppleSafari &&
            !!(video.canPlayType && video.canPlayType('application/vnd.apple.mpegurl'));
    }

    function fmtTime(seconds) {
        if (!isFinite(seconds) || seconds < 0) return '0:00';
        const s = Math.floor(seconds);
        const h = Math.floor(s / 3600);
        const m = Math.floor((s % 3600) / 60);
        const sec = s % 60;
        const mm = h ? String(m).padStart(2, '0') : String(m);
        const ss = String(sec).padStart(2, '0');
        return h ? `${h}:${mm}:${ss}` : `${mm}:${ss}`;
    }

    function el(tag, props = {}, ...children) {
        const e = document.createElement(tag);
        for (const [k, v] of Object.entries(props)) {
            if (k === 'class') e.className = v;
            else if (k === 'html') e.innerHTML = v;
            else if (k.startsWith('on')) e.addEventListener(k.slice(2).toLowerCase(), v);
            else if (k === 'attrs') for (const [a, b] of Object.entries(v)) e.setAttribute(a, b);
            else e[k] = v;
        }
        for (const c of children) if (c) e.appendChild(typeof c === 'string' ? document.createTextNode(c) : c);
        return e;
    }

    async function fetchJson(url, opts = {}) {
        const r = await fetch(url, Object.assign({ credentials: 'same-origin' }, opts));
        if (!r.ok) {
            const text = await r.text().catch(() => '');
            const err = new Error(`HTTP ${r.status}: ${text.slice(0, 200)}`);
            err.status = r.status;
            throw err;
        }
        return r.json();
    }

    // ---------- Session class ----------

    class PlayerSession {
        constructor(opts) {
            this.opts = opts;
            this.entryUuid = opts.entryUuid;
            this.onClose = opts.onClose || (() => {});
            this.playable = null;
            this.currentVariant = null;
            this.lastPostedAt = 0;
            this.lastPostedPos = -1;
            this.progressTimer = null;
            this.idleTimer = null;
            this.nextCancelled = false;
            this.boundOnKey = (e) => this._onKey(e);
            this.boundOnUnload = () => this._postProgressNow();
            this.destroyed = false;
            // Direct mode: caller supplies a pre-resolved playlist URL
            // (e.g. PPV's /ppv/stream/{token}/playlist.m3u8 minted by
            // the rent flow). The player skips /playable + watch-progress
            // and just plays the URL. Optional stopUrl + sessionStopUrl
            // are POSTed on destroy with the last watched_seconds so the
            // caller can finalize whatever bookkeeping it owns (PPV
            // credits, etc.). entryUuid is ignored in this mode.
            //
            // Live inline mode (Watch Live TV, 2026-06-11): opts.live +
            // opts.src (live m3u8) + opts.mount (container element).
            // Implies direct mode (no /playable, no watch-progress) and
            // additionally: mounts INTO the container instead of the
            // body overlay, no scrubber/seek (you're at the live edge),
            // Escape doesn't close, live-tuned hls.js config, and
            // onPlaying / onHlsFatal hooks so the page can drive its
            // own status chrome (tuning overlay, status dot).
            this.live = !!opts.live;
            this.mountEl = opts.mount || null;
            this.direct = !!opts.playlistUrl || this.live;
            this.directPlaylistUrl = opts.playlistUrl || opts.src || null;
            this.directStopUrl = opts.stopUrl || null;
        }

        async start() {
            this._buildShell();
            window.addEventListener('keydown', this.boundOnKey);
            window.addEventListener('beforeunload', this.boundOnUnload);
            if (this.direct) {
                // Direct mode — caller pre-resolved a playlist URL.
                // Build a synthetic `playable` so the rest of the
                // player (UI, scrubber math, variant picker no-op)
                // doesn't need to special-case anything.
                this.playable = {
                    title: this.opts.title || '',
                    show_title: this.opts.showTitle || '',
                    duration_seconds: Number(this.opts.durationSeconds || 0) || null,
                    next_episode: null,
                    resume_at_seconds: 0,
                    completed: false,
                    variants: [{
                        label: 'hls',
                        status: 'ready',
                        kind: 'hls',
                        browser_compatible: true,
                        // Already a playlist URL — _attachHls's POST
                        // step is skipped via the .m3u8 extension check.
                        url: this.directPlaylistUrl,
                    }],
                    recommended_variant: 'hls',
                };
                this._renderTitles();
                this.currentVariant = 'hls';
                this._refreshVariantPicker();
                this._loadAndPlay(0);
                return;
            }
            try {
                await this._loadPlayable();
            } catch (e) {
                this._showError('Could not load episode info.', e.message || String(e));
                return;
            }
            this._renderTitles();
            await this._mountVariant(this.playable.recommended_variant);
        }

        destroy() {
            if (this.destroyed) return;
            this.destroyed = true;
            this._postProgressNow();   // final flush
            window.removeEventListener('keydown', this.boundOnKey);
            window.removeEventListener('beforeunload', this.boundOnUnload);
            if (this.progressTimer) clearInterval(this.progressTimer);
            if (this.idleTimer) clearTimeout(this.idleTimer);
            if (this.liveGovTimer) clearInterval(this.liveGovTimer);
            if (this.liveGuardTimer) clearInterval(this.liveGuardTimer);
            if (this.hls) {
                try { this.hls.destroy(); } catch (_) {}
                this.hls = null;
            }
            // Direct-mode stop URL (PPV finalize-watch etc.). Includes
            // the final watched_seconds in the body so the caller can
            // do its own bookkeeping (credit refund grace, etc.).
            // Sent via sendBeacon so it survives a tab close.
            if (this.directStopUrl) {
                try {
                    const watched = Math.floor(this.video && this.video.currentTime || 0);
                    const blob = new Blob(
                        [JSON.stringify({ watched_seconds: watched })],
                        { type: 'application/json' },
                    );
                    if (navigator.sendBeacon) {
                        navigator.sendBeacon(this.directStopUrl, blob);
                    } else {
                        fetch(this.directStopUrl, {
                            method: 'POST',
                            credentials: 'same-origin',
                            headers: { 'Content-Type': 'application/json' },
                            body: blob,
                            keepalive: true,
                        }).catch(() => {});
                    }
                } catch (_) {}
                this.directStopUrl = null;
            }
            // Best-effort tell the server we're done so the broadcaster
            // releases its concurrency slot immediately. sendBeacon
            // survives the page lifecycle if destroy() runs as part of
            // a tab close.
            if (this.hlsStopUrl) {
                try {
                    if (navigator.sendBeacon) {
                        navigator.sendBeacon(this.hlsStopUrl, new Blob(['{}'], { type: 'application/json' }));
                    } else {
                        fetch(this.hlsStopUrl, {
                            method: 'POST',
                            credentials: 'same-origin',
                            headers: { 'Content-Type': 'application/json' },
                            keepalive: true,
                        }).catch(() => {});
                    }
                } catch (_) {}
                this.hlsStopUrl = null;
            }
            if (this.video) {
                try { this.video.pause(); } catch (_) {}
                this.video.removeAttribute('src');
                this.video.load();
            }
            if (this.overlay && this.overlay.parentNode) {
                this.overlay.parentNode.removeChild(this.overlay);
            }
            try { this.onClose(); } catch (_) {}
        }

        // ---------- DOM ----------

        _buildShell() {
            this.overlay = el('div', { class: 'kwp-overlay', attrs: { 'role': 'dialog', 'aria-label': 'Video player' } });
            this.stage = el('div', { class: 'kwp-stage' });

            this.video = el('video', {
                class: 'kwp-video',
                attrs: { playsinline: '', preload: 'metadata' },
            });
            this.video.addEventListener('click', () => this._togglePlay());
            this.video.addEventListener('timeupdate', () => this._onTimeUpdate());
            this.video.addEventListener('progress', () => this._onProgress());
            this.video.addEventListener('play', () => this._refreshPlayPause());
            this.video.addEventListener('pause', () => { this._refreshPlayPause(); this._postProgressNow(); });
            this.video.addEventListener('ended', () => { this._postProgressNow(); this._onEnded(); });
            this.video.addEventListener('error', () => this._onVideoError());

            // Top bar — close + titles.
            const closeBtn = el('button', { class: 'kwp-close', attrs: { 'aria-label': 'Close' }, onclick: () => this.destroy() }, '×');
            this.showTitleEl = el('div', { class: 'kwp-show-title' });
            this.episodeTitleEl = el('div', { class: 'kwp-episode-title' });
            const titles = el('div', { class: 'kwp-titles' }, this.showTitleEl, this.episodeTitleEl);
            this.topBar = el('div', { class: 'kwp-top-bar' }, closeBtn, titles);

            // Controls — two-row layout (2026-05-21):
            //   Row 1: time · scrubber · duration       (full width)
            //   Row 2: [mute+volume]  [⏯ ⏭]  [variant+fs]
            //   The transport-center cluster is grid-centered so it
            //   sits dead-middle regardless of side widths.
            this.timeEl = el('div', { class: 'kwp-time' }, '0:00');
            this.durationEl = el('div', { class: 'kwp-duration' }, '0:00');
            this.scrubberBuffer = el('div', { class: 'kwp-scrubber-buffer' });
            this.scrubberFill = el('div', { class: 'kwp-scrubber-fill' });
            this.scrubber = el('div', { class: 'kwp-scrubber' }, this.scrubberBuffer, this.scrubberFill);
            this.scrubber.addEventListener('click', (e) => this._onScrub(e));
            this.scrubRow = el('div', { class: 'kwp-scrub-row' },
                this.timeEl, this.scrubber, this.durationEl);

            this.muteBtn = el('button', { class: 'kwp-btn', attrs: { 'aria-label': 'Mute' }, onclick: () => this._toggleMute() }, '🔊');
            this.volumeFill = el('div', { class: 'kwp-volume-fill' });
            this.volume = el('div', { class: 'kwp-volume' }, this.volumeFill);
            this.volume.addEventListener('click', (e) => this._onVolumeClick(e));
            this.volumeWrap = el('div', { class: 'kwp-volume-wrap' }, this.muteBtn, this.volume);

            this.playPauseBtn = el('button', { class: 'kwp-btn kwp-play-pause', attrs: { 'aria-label': 'Play' }, onclick: () => this._togglePlay() }, '▶');
            this.nextEpBtn = el('button', { class: 'kwp-btn kwp-next-ep', attrs: { 'aria-label': 'Next episode', 'title': 'Next episode' }, onclick: () => this._advanceToNext() }, '⏭');
            this.nextEpBtn.style.display = 'none';   // shown after /playable load if next_episode exists

            this.variantSel = el('select', { class: 'kwp-variant', attrs: { 'aria-label': 'Variant' }, onchange: (e) => this._switchVariant(e.target.value) });
            this.variantSel.style.display = 'none';
            // Subtitle picker — hidden until a track is discovered.
            // Acts as a CC toggle when there's exactly one track
            // (showing "CC" / "Off"); becomes a language picker when
            // multiple tracks exist. Wired to hls.js's subtitleTrack
            // setter in _onSubtitleChange.
            this.subSel = el('select', { class: 'kwp-variant kwp-subs', attrs: { 'aria-label': 'Subtitles' }, onchange: (e) => this._onSubtitleChange(e.target.value) });
            this.subSel.style.display = 'none';
            // Quality picker — hidden until hls.js reports >1 variant.
            // 'Auto' = let hls.js pick based on bandwidth; otherwise
            // pinned to a specific level index. Wired to
            // hls.currentLevel in _onQualityChange.
            this.qualSel = el('select', { class: 'kwp-variant kwp-quality', attrs: { 'aria-label': 'Quality' }, onchange: (e) => this._onQualityChange(e.target.value) });
            this.qualSel.style.display = 'none';
            this.fsBtn = el('button', { class: 'kwp-btn', attrs: { 'aria-label': 'Fullscreen' }, onclick: () => this._toggleFullscreen() }, '⛶');

            this.transportLeft   = el('div', { class: 'kwp-transport-left' }, this.volumeWrap);
            this.transportCenter = el('div', { class: 'kwp-transport-center' }, this.playPauseBtn, this.nextEpBtn);
            this.transportRight  = el('div', { class: 'kwp-transport-right' }, this.subSel, this.qualSel, this.variantSel, this.fsBtn);
            this.transportRow = el('div', { class: 'kwp-transport-row' },
                this.transportLeft, this.transportCenter, this.transportRight);

            this.controls = el('div', { class: 'kwp-controls' }, this.scrubRow, this.transportRow);

            // Autoplay-next slide-in (hidden until threshold).
            this.nextLabel = el('div', { class: 'kwp-next-label' }, 'Up Next');
            this.nextTitleEl = el('div', { class: 'kwp-next-title' });
            this.nextCountdownEl = el('span', { class: 'kwp-next-countdown' }, String(AUTOPLAY_NEXT_THRESHOLD_S));
            this.nextMeta = el('div', { class: 'kwp-next-meta' }, 'Playing in ', this.nextCountdownEl, 's');
            this.nextPlayBtn = el('button', { class: 'kwp-btn-primary', onclick: () => this._advanceToNext() }, 'Play now');
            this.nextCancelBtn = el('button', { class: 'kwp-btn-secondary', onclick: () => this._cancelNext() }, 'Cancel');
            this.nextOverlay = el('div', { class: 'kwp-next-overlay' },
                this.nextLabel, this.nextTitleEl, this.nextMeta,
                el('div', { class: 'kwp-next-actions' }, this.nextPlayBtn, this.nextCancelBtn));

            // Skip Intro pill (media segments Phase 1b) — appears while
            // playback sits inside the episode's detected intro window.
            this.skipIntroBtn = el('button', { class: 'kwp-skip-intro',
                onclick: () => this._skipIntro() }, '⏭  Skip intro');
            this.skipIntroBtn.style.display = 'none';

            this.stage.appendChild(this.video);
            this.stage.appendChild(this.topBar);
            this.stage.appendChild(this.controls);
            this.stage.appendChild(this.nextOverlay);
            this.stage.appendChild(this.skipIntroBtn);
            this.overlay.appendChild(this.stage);
            if (this.live) {
                // Live chrome: no scrubber (live edge), LIVE chip on
                // the transport's left, no close button (the page's
                // channel picker owns the lifecycle).
                this.scrubRow.style.display = 'none';
                this.liveChip = el('div', { class: 'kwp-live-chip' }, 'LIVE');
                this.transportLeft.insertBefore(this.liveChip, this.volumeWrap);
                closeBtn.style.display = 'none';
                this.video.addEventListener('playing', () => {
                    try { if (this.opts.onPlaying) this.opts.onPlaying(); } catch (_) {}
                });
                // Latency governor (2026-06-11): the playback clock and
                // the encoder's -re pacing clock drift by a fraction of
                // a percent, so any fixed start cushion eventually
                // drains — and then every delivery jitter is a visible
                // stall (measured: encoder cadence rock-steady at ~2.0s,
                // client riding the edge at 0.1s buffered). When the
                // cushion runs thin, ease playback a touch slower so it
                // rebuilds; back to 1.0x once healthy. No seeks, no stalls.
                //
                // 2026-09-30: 0.97x with Chrome's pitch correction was NOT
                // inaudible — the time-stretcher made audio low, slow and
                // crackly, and since the encoder delivers at exactly 1x the
                // cushion refilled so slowly it stayed that way for minutes
                // (until a pause or reload). It kicked in at file switches,
                // where the encoder hiccups and the cushion dips. Now: 0.5%
                // slower (still outpaces the clock drift this exists for)
                // with pitch correction OFF, so audio is simply resampled —
                // ~9 cents flat, imperceptible, no stretcher artifacts.
                const GOV_RATE = 0.995;
                // Low-water guard: never let the buffer run out. Below
                // 1 s, pause until 6 s have refilled (a few seconds'
                // clean freeze — what a manual pause did in testing, which
                // always brought the audio back clean) instead of an
                // underflow Chrome's audio doesn't recover from.
                this.liveGuardTimer = setInterval(() => {
                    try {
                        const v = this.video;
                        if (!v || v.paused || this._liveRefilling
                                || !v.buffered.length) return;
                        if (this._liveAhead() >= 1.0) return;
                        this._liveRefilling = true;
                        v.pause();
                        const t0 = Date.now();
                        const wait = () => {
                            if (this.destroyed) return;
                            if (this._liveAhead() >= 6
                                    || Date.now() - t0 > LIVE_START_MAX_WAIT_MS) {
                                this._liveRefilling = false;
                                const p = v.play();
                                if (p && p.catch) p.catch(() => {});
                                return;
                            }
                            setTimeout(wait, 250);
                        };
                        wait();
                    } catch (_) {}
                }, 500);
                this.liveGovTimer = setInterval(() => {
                    try {
                        const v = this.video;
                        if (!v || v.paused || !v.buffered.length) return;
                        const ahead = v.buffered.end(v.buffered.length - 1) - v.currentTime;
                        if (ahead < 6 && v.playbackRate !== GOV_RATE) {
                            v.preservesPitch = false;
                            v.webkitPreservesPitch = false;
                            v.playbackRate = GOV_RATE;
                        } else if (ahead >= 10 && v.playbackRate !== 1.0) {
                            v.playbackRate = 1.0;
                        }
                    } catch (_) {}
                }, 2000);
            }
            if (this.mountEl) {
                this.overlay.classList.add('kwp-inline');
                this.mountEl.appendChild(this.overlay);
            } else {
                document.body.appendChild(this.overlay);
            }

            // Idle-hide chrome.
            this.overlay.addEventListener('mousemove', () => this._wake());
            this.overlay.addEventListener('mousedown', () => this._wake());
            this._wake();
        }

        _renderTitles() {
            this.showTitleEl.textContent = this.playable.show_title || '';
            this.episodeTitleEl.textContent = this.playable.title || '';
            // Show the manual Next Episode button only when there's
            // a next episode to advance to (last episode → hide).
            this.nextEpBtn.style.display = this.playable.next_episode ? '' : 'none';
        }

        _refreshPlayPause() {
            if (!this.video) return;
            this.playPauseBtn.textContent = this.video.paused ? '▶' : '❚❚';
            this.playPauseBtn.setAttribute('aria-label', this.video.paused ? 'Play' : 'Pause');
        }

        // ---------- Data load ----------

        async _loadPlayable() {
            this.playable = await fetchJson(`/library/entries/${encodeURIComponent(this.entryUuid)}/playable`);
            // Intro/credits markers (media segments) — best-effort:
            // a miss just means no Skip Intro pill and the autoplay
            // overlay keeps its fixed 30s threshold.
            this.introSeg = null;
            this.creditsSeg = null;
            this.recapSeg = null;
            try {
                const seg = await fetchJson(`/library/entries/${encodeURIComponent(this.entryUuid)}/segments`);
                for (const s of (seg && seg.segments) || []) {
                    if (s.type === 'intro') this.introSeg = s;
                    else if (s.type === 'credits') this.creditsSeg = s;
                    else if (s.type === 'recap') this.recapSeg = s;
                }
            } catch (e) { /* not scanned yet — fine */ }
        }

        _skipIntro() {
            const seg = this._activePillSeg;
            if (!seg) return;
            try { this.video.currentTime = Number(seg.end_s) || 0; } catch (e) {}
            this.skipIntroBtn.style.display = 'none';
        }

        async _mountVariant(variantLabel) {
            const variants = (this.playable && this.playable.variants) || [];
            const pick = variants.find(v => v.label === variantLabel) || variants[0];
            if (!pick) {
                this._showError('Playback unavailable.', 'No playable variant for this entry.');
                return;
            }
            this.currentVariant = pick.label;
            this._refreshVariantPicker();

            // Resume prompt — only when we have a saved position and
            // it's between RESUME_PROMPT_MIN_S and 95% of duration.
            const resumeAt = Number(this.playable.resume_at_seconds || 0);
            const total = Number(this.playable.duration_seconds || 0);
            const inRange = resumeAt >= RESUME_PROMPT_MIN_S && (total <= 0 || resumeAt < total * 0.95);
            if (inRange && !this.playable.completed) {
                this._showResumePrompt(resumeAt);
            } else {
                this._loadAndPlay(0);
            }
        }

        _refreshVariantPicker() {
            const variants = (this.playable && this.playable.variants) || [];
            const playable = variants.filter(v => v.label === 'original'
                ? v.browser_compatible
                : v.status === 'ready');
            if (playable.length <= 1) {
                this.variantSel.style.display = 'none';
                return;
            }
            this.variantSel.innerHTML = '';
            for (const v of playable) {
                const opt = document.createElement('option');
                opt.value = v.label;
                opt.textContent = (v.label === 'original' ? 'Original' : v.label.replace(/_/g, ' '));
                if (v.label === this.currentVariant) opt.selected = true;
                this.variantSel.appendChild(opt);
            }
            this.variantSel.style.display = '';
        }

        _populateSubtitlePicker() {
            // Two paths to discover available tracks:
            //   1) hls.js drives MSE playback on Chrome/Firefox/Edge.
            //      hls.subtitleTracks is the source of truth.
            //   2) Safari/iOS uses native HLS — hls.js isn't involved.
            //      The video element exposes <track> children via
            //      video.textTracks once metadata loads.
            // We always default to "Subs Off" regardless of what the
            // master playlist said; the user opts in via the picker.
            let tracks = [];
            let viaHls = false;
            if (this.hls && (this.hls.subtitleTracks || []).length) {
                tracks = this.hls.subtitleTracks.map((t, i) => ({
                    idx: i,
                    label: t.name || t.lang || `Track ${i + 1}`,
                }));
                viaHls = true;
            } else if (this.video && this.video.textTracks
                       && this.video.textTracks.length) {
                for (let i = 0; i < this.video.textTracks.length; i++) {
                    const t = this.video.textTracks[i];
                    if (t.kind === 'subtitles' || t.kind === 'captions') {
                        tracks.push({
                            idx: i,
                            label: t.label || t.language || `Track ${tracks.length + 1}`,
                        });
                    }
                }
            }
            if (!tracks.length) {
                this.subSel.style.display = 'none';
                return;
            }
            // Build "Off" + one option per track.
            this.subSel.innerHTML = '';
            const off = document.createElement('option');
            off.value = '-1';
            off.textContent = 'Subs Off';
            this.subSel.appendChild(off);
            tracks.forEach(t => {
                const opt = document.createElement('option');
                opt.value = String(t.idx);
                opt.textContent = t.label;
                this.subSel.appendChild(opt);
            });
            // Force OFF — the master playlist marks every track
            // DEFAULT=NO + AUTOSELECT=NO, but some hls.js versions /
            // Safari builds still auto-enable something. Belt+
            // suspenders: write -1 right after populating so the
            // picker UI and playback state agree.
            this.subSel.value = '-1';
            this._applySubtitleSelection(-1, viaHls);
            this.subSel.style.display = '';
        }

        _onSubtitleChange(value) {
            const idx = parseInt(value, 10);
            const viaHls = !!(this.hls && (this.hls.subtitleTracks || []).length);
            this._applySubtitleSelection(isFinite(idx) ? idx : -1, viaHls);
        }

        _applySubtitleSelection(idx, viaHls) {
            if (viaHls) {
                try {
                    this.hls.subtitleTrack = idx;
                    this.hls.subtitleDisplay = (idx >= 0);
                } catch (_) {}
                return;
            }
            // Safari native path: drive video.textTracks directly.
            if (!this.video || !this.video.textTracks) return;
            for (let i = 0; i < this.video.textTracks.length; i++) {
                const tt = this.video.textTracks[i];
                if (tt.kind !== 'subtitles' && tt.kind !== 'captions') continue;
                tt.mode = (i === idx) ? 'showing' : 'disabled';
            }
        }

        _populateQualityPicker() {
            // hls.js exposes the parsed master-playlist variants as
            // hls.levels; each has {height, bitrate, name?}. We list
            // them highest-first matching what the master playlist
            // declared, plus an 'Auto' option at the top that lets
            // hls.js's ABR logic pick based on measured bandwidth.
            const hls = this.hls;
            if (!hls || !hls.levels || hls.levels.length <= 1) {
                this.qualSel.style.display = 'none';
                return;
            }
            this.qualSel.innerHTML = '';
            const auto = document.createElement('option');
            auto.value = '-1';
            auto.textContent = 'Auto';
            this.qualSel.appendChild(auto);
            // Highest first — matches master playlist order + the
            // user expectation that "4K, 1080p, 720p…" reads top down.
            const ordered = hls.levels.map((lv, i) => ({ lv, i }))
                .sort((a, b) => (b.lv.height || 0) - (a.lv.height || 0));
            for (const { lv, i } of ordered) {
                const opt = document.createElement('option');
                opt.value = String(i);
                opt.textContent = this._qualityLabel(lv);
                this.qualSel.appendChild(opt);
            }
            // Default to Auto. hls.js's loadLevel reflects what it
            // picked; we don't need to pin a value to "current"
            // because Auto is the right starting state.
            this.qualSel.value = '-1';
            this.qualSel.style.display = '';
            this._refreshQualityPickerLabel();
        }

        _refreshQualityPickerLabel() {
            // When hls.js auto-switches the variant, update the Auto
            // option's text to show what's actually playing
            // ("Auto (720p)") so the user can read it at a glance.
            if (!this.hls || !this.qualSel || !this.qualSel.options.length) return;
            const idx = this.hls.currentLevel;
            const lv = (idx != null && idx >= 0 && this.hls.levels) ? this.hls.levels[idx] : null;
            const autoOpt = this.qualSel.options[0];
            if (!autoOpt) return;
            if (lv && this.qualSel.value === '-1') {
                autoOpt.textContent = `Auto (${this._qualityLabel(lv)})`;
            } else {
                autoOpt.textContent = 'Auto';
            }
        }

        _qualityLabel(lv) {
            // hls.js's level objects sometimes have a `name` from the
            // master playlist's NAME=… attribute; prefer that. Fall
            // back to the height when name isn't present.
            if (lv && lv.name) return String(lv.name);
            if (lv && lv.height) return `${lv.height}p`;
            if (lv && lv.bitrate) return `${Math.round(lv.bitrate / 1000)} kbps`;
            return 'Unknown';
        }

        _onQualityChange(value) {
            if (!this.hls) return;
            const idx = parseInt(value, 10);
            try {
                // -1 hands control back to hls.js's ABR logic. Any
                // non-negative index pins playback to that variant
                // until the user changes it again.
                this.hls.currentLevel = isFinite(idx) ? idx : -1;
            } catch (_) {}
            this._refreshQualityPickerLabel();
        }

        async _switchVariant(label) {
            if (label === this.currentVariant) return;
            const t = this.video ? this.video.currentTime : 0;
            this.currentVariant = label;
            this._loadAndPlay(t);
        }

        _loadAndPlay(startAt) {
            // Prefer the variant's server-provided URL (an HLS playlist
            // for the on-the-fly path, a direct stream URL for the file
            // path). Fall back to the canonical /stream URL if no
            // variant entry was found (e.g. older /playable response).
            const variant = (this.playable && this.playable.variants || [])
                .find(v => v.label === this.currentVariant);
            const url = (variant && variant.url) ||
                `/library/entries/${encodeURIComponent(this.entryUuid)}/stream?variant=${encodeURIComponent(this.currentVariant)}`;

            // Tear down any prior hls.js instance before re-attaching.
            // Required when switching variants mid-session (HLS→file
            // or file→HLS) since hls.js holds the <video> hostage.
            if (this.hls) {
                try { this.hls.destroy(); } catch (_) {}
                this.hls = null;
            }

            if (_isHlsSource(variant, url)) {
                this._attachHls(url, startAt);
            } else {
                this._attachFile(url, startAt);
            }

            // Kick off the progress poster.
            if (this.progressTimer) clearInterval(this.progressTimer);
            this.progressTimer = setInterval(() => this._postProgressMaybe(), PROGRESS_INTERVAL_MS);
        }

        _attachFile(url, startAt) {
            // Reset the pickers; we'll re-populate via the native
            // textTracks path below once metadata loads (Safari/iOS
            // HLS path) or leave them hidden for a direct file with
            // no tracks. Quality picker doesn't apply on the native
            // path — Safari's built-in HLS handles ABR internally
            // and there's no JS API for variant override.
            if (this.subSel) this.subSel.style.display = 'none';
            if (this.qualSel) this.qualSel.style.display = 'none';
            // One-shot listener — Safari populates video.textTracks
            // by the time loadedmetadata fires. If textTracks is
            // still empty (true direct-file path, no subs) the
            // populate call exits cleanly and the picker stays hidden.
            const onMeta = () => {
                this.video.removeEventListener('loadedmetadata', onMeta);
                this._populateSubtitlePicker();
            };
            this.video.addEventListener('loadedmetadata', onMeta);
            this.video.src = url;
            if (startAt > 0) {
                const setStart = () => {
                    try { this.video.currentTime = startAt; } catch (_) {}
                    this.video.removeEventListener('loadedmetadata', setStart);
                };
                this.video.addEventListener('loadedmetadata', setStart);
            }
            if (this.live) this._liveStartWhenCushioned();
            else this._tryPlay();
        }

        // Seconds of stream buffered past the playhead (live only).
        _liveAhead() {
            const v = this.video;
            if (!v || !v.buffered.length) return 0;
            const end = v.buffered.end(v.buffered.length - 1);
            return end - Math.max(v.currentTime, v.buffered.start(0));
        }

        // Live tune-in (2026-09-30): a channel's encoder is spun up on
        // demand, so its playlist holds only a few seconds when we
        // arrive and playback used to start ~1 s from the live edge.
        // The stream then arrives at exactly 1x, so that cushion never
        // grew — one late segment through the tunnel ran Chrome dry
        // (DEMUXER_UNDERFLOW) and its audio came back low-pitched and
        // crackly until a pause or reload. Hold on "Tuning…" until a
        // real cushion is buffered (the encoder's start-up burst fills
        // it fast), then play.
        _liveStartWhenCushioned() {
            const t0 = Date.now();
            const tick = () => {
                if (this.destroyed) return;
                if (this._liveAhead() >= LIVE_START_CUSHION_S
                        || Date.now() - t0 > LIVE_START_MAX_WAIT_MS) {
                    this._tryPlay();
                    return;
                }
                setTimeout(tick, 250);
            };
            tick();
        }

        async _attachHls(url, startAt) {
            // If `url` is a /hls/start endpoint (kind:'hls' variants),
            // POST it first to spin up the broadcaster and get the real
            // playlist URL back. Variants whose `url` already ends in
            // .m3u8 (direct PPV-style hand-off) skip this step.
            let playlistUrl = url;
            if (!/\.m3u8(\?|$)/i.test(url)) {
                try {
                    const r = await fetch(url, {
                        method: 'POST',
                        credentials: 'same-origin',
                        headers: { 'Content-Type': 'application/json' },
                    });
                    if (!r.ok) {
                        let detail = `HTTP ${r.status}`;
                        try { const j = await r.json(); detail = j.detail || detail; } catch (_) {}
                        this._showError("Stream failed.", `Couldn't start stream: ${detail}`);
                        return;
                    }
                    const j = await r.json();
                    if (!j || !j.stream_url) {
                        this._showError("Stream failed.", 'Server returned no stream URL.');
                        return;
                    }
                    playlistUrl = j.stream_url;
                    // Remember the token + entry uuid so destroy() can
                    // call /hls/{token}/stop and release the transcode
                    // slot promptly instead of waiting on the reaper.
                    this.hlsToken = j.token || null;
                    this.hlsStopUrl = (this.entryUuid && j.token)
                        ? `/library/entries/${encodeURIComponent(this.entryUuid)}/hls/${encodeURIComponent(j.token)}/stop`
                        : null;
                } catch (e) {
                    this._showError("Stream failed.", `Couldn't start stream: ${e && e.message || e}`);
                    return;
                }
                if (this.destroyed) return;
            }
            // Safari/iOS: native HLS path. Same as a direct file from
            // the player's POV — set src, seek on metadata, play.
            if (_preferNativeHls(this.video)) {
                this._attachFile(playlistUrl, startAt);
                return;
            }
            try {
                const Hls = await _ensureHlsJs();
                if (this.destroyed) return;
                if (!Hls.isSupported()) {
                    // No MSE — last-ditch try via direct src; will
                    // surface a MediaError quickly if unsupported.
                    this._attachFile(playlistUrl, startAt);
                    return;
                }
                // Our HLS audio is always AAC-LC (mpv/ffmpeg 'aac'). Without
                // a hint, hls.js on Chrome signals it as HE-AAC (mp4a.40.5)
                // and, when it patches a small audio gap ("Injecting N audio
                // frame ... due to 45 ms gap" — the encoder leaves those at
                // some file switches), inserts HE-AAC silent frames that
                // carry SBR data. Chrome's decoder then switches to SBR and
                // everything after plays an octave down, crackly but in sync,
                // until a pause/reload rebuilds it (reproduced 2026-09-30 on
                // Med TV's PSA -> Alice Cooper ad switch). Declaring LC makes
                // the filler frames plain AAC.
                const AUDIO_CODEC_HINT = { defaultAudioCodec: 'mp4a.40.2' };
                const hls = new Hls(this.live ? Object.assign({}, AUDIO_CODEC_HINT, {
                    // Live tuning. Cushion over latency
                    // (2026-06-11): the shell starts playback at
                    // manifest-parse, which lands closer to the live
                    // edge than the old page player did — with the
                    // old 3/8 sync window, hls.js periodically hit
                    // the max-latency bound and SEEKED to re-sync,
                    // which looks like a freeze-then-resume. Start a
                    // segment deeper, allow more drift before any
                    // forced re-sync, buffer a deeper cushion, and
                    // retry segment fetches fast (the on-demand
                    // encoder can hiccup). Costs a couple seconds of
                    // extra latency — fine for retro TV.
                    lowLatencyMode: false,
                    startPosition: -1,
                    // Seconds, not segment counts: the stitched multi-
                    // aspect playlist advertises TARGETDURATION 6 while
                    // segments are 2 s, so counts meant different
                    // latencies per channel. 16 s behind live (window is
                    // 40 s): a late segment through the tunnel no longer
                    // empties the buffer — running dry broke Chrome's
                    // audio until a pause/reload (2026-09-30).
                    liveSyncDuration: 16,
                    liveMaxLatencyDuration: 34,
                    maxBufferLength: 30,
                    manifestLoadingMaxRetry: 30,
                    manifestLoadingRetryDelay: 2000,
                    fragLoadingMaxRetry: 30,
                    fragLoadingRetryDelay: 1000,
                }) : Object.assign({}, AUDIO_CODEC_HINT, {
                    // Numbers mirror ppv_browser_player.html's VOD
                    // tuning — generous buffers and patient retries
                    // so the player rides out a slow ffmpeg ramp-up
                    // at the start of an on-the-fly transcode.
                    maxBufferLength: 60,
                    maxMaxBufferLength: 120,
                    manifestLoadingMaxRetry: 30,
                    manifestLoadingRetryDelay: 2000,
                    fragLoadingMaxRetry: 30,
                    fragLoadingRetryDelay: 2000,
                    startPosition: startAt > 0 ? startAt : -1,
                }));
                this.hls = hls;
                hls.loadSource(playlistUrl);
                hls.attachMedia(this.video);
                hls.on(Hls.Events.MANIFEST_PARSED, () => {
                    if (startAt > 0) {
                        try { this.video.currentTime = startAt; } catch (_) {}
                    }
                    // Try populating now in case tracks were attached
                    // on the manifest. If not, the
                    // SUBTITLE_TRACKS_UPDATED handler below will pick
                    // them up when they actually land.
                    this._populateSubtitlePicker();
                    this._populateQualityPicker();
                    if (this.live) this._liveStartWhenCushioned();
                    else this._tryPlay();
                });
                hls.on(Hls.Events.LEVEL_SWITCHED, () => {
                    // hls.js auto-quality may switch mid-playback as
                    // bandwidth changes — refresh the picker label so
                    // the user sees what's actually being served.
                    this._refreshQualityPickerLabel();
                });
                hls.on(Hls.Events.SUBTITLE_TRACKS_UPDATED, () => {
                    // Fired AFTER MANIFEST_PARSED with the actual
                    // subtitle group contents. This is the reliable
                    // moment to render the picker.
                    this._populateSubtitlePicker();
                });
                hls.on(Hls.Events.ERROR, (_e, data) => {
                    // Non-fatal stall breadcrumbs — cheap, and turns a
                    // "video froze for a moment" report into data.
                    if (this.live && data && !data.fatal
                            && /stall|hole|nudge/i.test(data.details || '')) {
                        console.debug('[kwp live] stall:', data.details,
                            'buffered:', this.video && this.video.buffered.length
                                ? (this.video.buffered.end(this.video.buffered.length - 1)
                                   - this.video.currentTime).toFixed(1) + 's ahead'
                                : 'none');
                    }
                    if (!data || !data.fatal) return;
                    if (this.live) {
                        // Live streams recover (encoder restarts, brief
                        // network blips): tell the page, then nudge
                        // hls.js back to life instead of showing the
                        // VOD error card.
                        try { if (this.opts.onHlsFatal) this.opts.onHlsFatal(data); } catch (_) {}
                        try {
                            if (data.type === 'mediaError') hls.recoverMediaError();
                            else setTimeout(() => { if (!this.destroyed) hls.startLoad(); }, 3000);
                        } catch (_) {}
                        return;
                    }
                    this._onVideoError();
                });
            } catch (_) {
                // CDN miss / network blocked — surface the same
                // error UX the file path uses on MediaError.
                this._onVideoError();
            }
        }

        _tryPlay() {
            const p = this.video.play();
            if (p && typeof p.catch === 'function') {
                // Some browsers reject autoplay; surface a one-tap play
                // affordance by setting up a click-anywhere handler.
                p.catch(() => { this._refreshPlayPause(); });
            }
        }

        // ---------- Controls ----------

        _togglePlay() {
            if (!this.video || !this.video.src) return;
            if (this.video.paused) this.video.play().catch(() => {});
            else this.video.pause();
        }
        _toggleMute() {
            if (!this.video) return;
            this.video.muted = !this.video.muted;
            this.muteBtn.textContent = this.video.muted ? '🔇' : '🔊';
            this.volumeFill.style.width = this.video.muted ? '0%' : `${Math.round(this.video.volume * 100)}%`;
        }
        _onVolumeClick(e) {
            if (!this.video) return;
            const r = this.volume.getBoundingClientRect();
            const v = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
            this.video.volume = v;
            this.video.muted = v === 0;
            this.volumeFill.style.width = `${Math.round(v * 100)}%`;
            this.muteBtn.textContent = this.video.muted ? '🔇' : '🔊';
        }
        _totalDuration() {
            // Authoritative total for UI math. On HLS the video
            // element's duration grows with the encoder; the library's
            // duration_seconds is the real total length.
            const playableDur = Number(this.playable && this.playable.duration_seconds || 0);
            if (playableDur > 0) return playableDur;
            const videoDur = Number(this.video && this.video.duration || 0);
            return isFinite(videoDur) && videoDur > 0 ? videoDur : 0;
        }
        _onScrub(e) {
            if (!this.video) return;
            const total = this._totalDuration();
            if (total <= 0) return;
            const r = this.scrubber.getBoundingClientRect();
            const frac = Math.max(0, Math.min(1, (e.clientX - r.left) / r.width));
            // hls.js fetches not-yet-encoded segments with our 30-retry
            // tuning, so seeking ahead of the encode head buffers
            // briefly then resumes — same pattern as PPV.
            this.video.currentTime = frac * total;
            this._postProgressNow();
        }
        _toggleFullscreen() {
            const root = this.overlay;
            if (!document.fullscreenElement) {
                (root.requestFullscreen || root.webkitRequestFullscreen).call(root).catch(() => {});
            } else {
                (document.exitFullscreen || document.webkitExitFullscreen).call(document);
            }
        }

        _onTimeUpdate() {
            const t = this.video.currentTime || 0;
            // Prefer the library entry's KNOWN full duration over
            // video.duration. On the HLS path video.duration only
            // reflects the segments the encoder has produced so far —
            // it starts at ~10s and grows as ffmpeg catches up, which
            // would make the autoplay-next overlay fire at the very
            // start of every episode. The library's duration is the
            // actual file length and is stable.
            const playableDur = Number(this.playable.duration_seconds || 0);
            const videoDur = Number(this.video.duration || 0);
            const d = playableDur > 0
                ? playableDur
                : (isFinite(videoDur) && videoDur > 0 ? videoDur : 0);
            this.timeEl.textContent = fmtTime(t);
            this.durationEl.textContent = fmtTime(d);
            this.scrubberFill.style.width = d > 0 ? `${(t / d) * 100}%` : '0%';
            // Autoplay-next overlay: surface when we're inside the
            // last AUTOPLAY_NEXT_THRESHOLD_S seconds of the episode.
            // The countdown number mirrors actual remaining time so
            // it ticks down naturally + freezes on pause + counts
            // back up if the user seeks back. Transition fires only
            // on the video's `ended` event (or Play Now) — we never
            // cut content short, since some shows play through to
            // almost the end of the file.
            if (this.playable.next_episode && !this.nextCancelled && d > 0) {
                const remaining = d - t;
                // Credits-timed when the episode has a detected
                // credits marker (the card rises the moment the
                // credits actually roll); the fixed threshold stays
                // as the fallback for unscanned episodes.
                const inWindow = this.creditsSeg
                    ? t >= Number(this.creditsSeg.start_s)
                    : remaining <= AUTOPLAY_NEXT_THRESHOLD_S;
                if (remaining > 0 && inWindow) {
                    this._showNextOverlay();
                    this.nextCountdownEl.textContent = String(Math.max(0, Math.ceil(remaining)));
                } else if (!inWindow && remaining > 0) {
                    // User seeked back out of the window — hide.
                    this._hideNextOverlay();
                }
            }
            // Skip pill — recap and intro share the one slot (they
            // can't overlap: the recap ends before the intro). 2s in
            // so it never pre-empts the scene before; pointless once
            // <3s of the window remain.
            this._activePillSeg = null;
            let pillLabel = '';
            for (const [seg, label] of [[this.recapSeg, '⏭  Skip recap'],
                                        [this.introSeg, '⏭  Skip intro']]) {
                if (!seg) continue;
                const s0 = Number(seg.start_s), s1 = Number(seg.end_s);
                if (t >= (s0 + 2) && t < (s1 - 3)) {
                    this._activePillSeg = seg;
                    pillLabel = label;
                    break;
                }
            }
            if (this._activePillSeg) {
                this.skipIntroBtn.textContent = pillLabel;
                this.skipIntroBtn.style.display = '';
            } else {
                this.skipIntroBtn.style.display = 'none';
            }
        }
        _onProgress() {
            if (!this.video.buffered) return;
            const len = this.video.buffered.length;
            if (len < 1) return;
            // Same duration logic as _onTimeUpdate — prefer the
            // library's full duration so the buffered bar on an HLS
            // stream doesn't fill to 100% just because the encoder
            // hasn't extended the playlist yet.
            const playableDur = Number(this.playable && this.playable.duration_seconds || 0);
            const videoDur = Number(this.video.duration || 0);
            const total = playableDur > 0 ? playableDur : (isFinite(videoDur) && videoDur > 0 ? videoDur : 0);
            if (total <= 0) return;
            const end = this.video.buffered.end(len - 1);
            this.scrubberBuffer.style.width = `${Math.min(100, (end / total) * 100)}%`;
        }
        _onEnded() {
            // Hand off to next if cued; else just leave the player
            // showing the credits-frozen state so the user can close.
            if (this.playable.next_episode && !this.nextCancelled) {
                this._advanceToNext();
            }
        }
        _onVideoError() {
            const code = this.video.error && this.video.error.code;
            // MEDIA_ERR_SRC_NOT_SUPPORTED == 4 — wrong codec, missing
            // file, etc. Phase C plays everything through HLS so a
            // MediaError here is genuinely fatal — surface it.
            this._showError('Playback failed.', `MediaError code=${code}`);
        }

        _onKey(e) {
            if (e.defaultPrevented) return;
            // If a modal is open, route Esc to close it / cancel; let
            // typed digits into selects pass through.
            switch (e.key) {
                case ' ': case 'k': this._togglePlay(); e.preventDefault(); break;
                // Live: no seeking (you're pinned to the live edge) and
                // Escape doesn't tear the inline player down.
                case 'ArrowLeft':   if (!this.live) { this._seekDelta(-10); e.preventDefault(); } break;
                case 'ArrowRight':  if (!this.live) { this._seekDelta(10);  e.preventDefault(); } break;
                case 'ArrowUp':     this._adjustVolume(0.05); e.preventDefault(); break;
                case 'ArrowDown':   this._adjustVolume(-0.05); e.preventDefault(); break;
                case 'f': case 'F': this._toggleFullscreen(); e.preventDefault(); break;
                case 'm': case 'M': this._toggleMute(); e.preventDefault(); break;
                case 'Escape':      if (!this.live) { this.destroy(); e.preventDefault(); } break;
                default: break;
            }
            this._wake();
        }
        _seekDelta(delta) {
            if (!this.video) return;
            const total = this._totalDuration();
            if (total <= 0) return;
            this.video.currentTime = Math.max(0, Math.min(total, this.video.currentTime + delta));
            this._postProgressNow();
        }
        _adjustVolume(delta) {
            if (!this.video) return;
            const v = Math.max(0, Math.min(1, (this.video.volume || 0) + delta));
            this.video.volume = v;
            this.video.muted = v === 0;
            this.volumeFill.style.width = `${Math.round(v * 100)}%`;
            this.muteBtn.textContent = this.video.muted ? '🔇' : '🔊';
        }

        // ---------- Idle hide ----------

        _wake() {
            if (this.idleTimer) clearTimeout(this.idleTimer);
            this.overlay.classList.remove('kwp-idle');
            this.idleTimer = setTimeout(() => {
                if (this.video && !this.video.paused) this.overlay.classList.add('kwp-idle');
            }, IDLE_HIDE_MS);
        }

        // ---------- Progress ----------

        _postProgressMaybe() {
            const now = Date.now();
            if (!this.video || this.video.paused) return;
            if (now - this.lastPostedAt < PROGRESS_INTERVAL_MS - 250) return;
            this._postProgressNow();
        }
        async _postProgressNow() {
            if (!this.video) return;
            // Direct mode (PPV, etc.) has no library entry to key
            // watch-progress against. Caller owns its own bookkeeping
            // (PPV finalize-watch via stopUrl on destroy).
            if (this.direct) return;
            const total = this._totalDuration();
            if (total <= 0) return;
            const pos = this.video.currentTime || 0;
            if (pos === this.lastPostedPos) return;
            this.lastPostedAt = Date.now();
            this.lastPostedPos = pos;
            try {
                await fetch('/watch-progress', {
                    method: 'POST',
                    credentials: 'same-origin',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        entry_uuid: this.entryUuid,
                        position_seconds: pos,
                        // Send the library's known full duration so
                        // the 95%-complete threshold uses the actual
                        // file length, not the in-progress HLS head.
                        duration_seconds: total,
                    }),
                });
            } catch (_) { /* transient; we'll retry on next tick */ }
        }

        // ---------- Resume prompt ----------

        _showResumePrompt(resumeAt) {
            const modal = el('div', { class: 'kwp-modal' });
            const card = el('div', { class: 'kwp-modal-card' });
            card.appendChild(el('div', { class: 'kwp-modal-title' }, 'Resume?'));
            card.appendChild(el('div', { class: 'kwp-modal-body' },
                `Pick up where you left off at ${fmtTime(resumeAt)}, or start over from the beginning.`));
            const actions = el('div', { class: 'kwp-modal-actions' });
            actions.appendChild(el('button', { class: 'kwp-btn-primary', onclick: () => { modal.remove(); this._loadAndPlay(resumeAt); } }, `Resume at ${fmtTime(resumeAt)}`));
            actions.appendChild(el('button', { class: 'kwp-btn-secondary', onclick: () => { modal.remove(); this._loadAndPlay(0); } }, 'Start over'));
            card.appendChild(actions);
            modal.appendChild(card);
            this.stage.appendChild(modal);
        }

        // ---------- Error modal ----------

        _showError(title, detail) {
            this._removeModals();
            const modal = el('div', { class: 'kwp-modal' });
            const card = el('div', { class: 'kwp-modal-card kwp-error-card' });
            card.appendChild(el('div', { class: 'kwp-modal-title' }, title));
            if (detail) card.appendChild(el('div', { class: 'kwp-error-text' }, detail));
            const actions = el('div', { class: 'kwp-modal-actions', style: 'margin-top:18px;' });
            actions.appendChild(el('button', { class: 'kwp-btn-secondary', onclick: () => this.destroy() }, 'Close'));
            card.appendChild(actions);
            modal.appendChild(card);
            this.stage.appendChild(modal);
        }

        _removeModals() {
            this.stage.querySelectorAll('.kwp-modal').forEach(m => m.remove());
        }

        // ---------- Autoplay-next ----------

        _showNextOverlay() {
            if (this.nextOverlay.classList.contains('kwp-next-visible')) return;
            const nxt = this.playable.next_episode;
            const sn = nxt.season_number != null && nxt.episode_number != null
                ? `S${String(nxt.season_number).padStart(2,'0')}E${String(nxt.episode_number).padStart(2,'0')}`
                : '';
            const title = nxt.episode_title || sn || 'Next episode';
            this.nextTitleEl.textContent = sn ? `${sn} — ${nxt.episode_title || ''}`.trim() : title;
            // Countdown number is set by _onTimeUpdate each tick from
            // the actual remaining time; no internal timer needed.
            this.nextOverlay.classList.add('kwp-next-visible');
        }
        _hideNextOverlay() {
            this.nextOverlay.classList.remove('kwp-next-visible');
        }
        _cancelNext() {
            this.nextCancelled = true;
            this._hideNextOverlay();
        }
        async _advanceToNext() {
            const nxt = this.playable && this.playable.next_episode;
            if (!nxt) { this.destroy(); return; }
            this._hideNextOverlay();
            // Re-open ourselves with the next entry_uuid. Tearing down +
            // re-opening keeps the state-machine simple and avoids stale
            // refs to the previous episode.
            const nextUuid = nxt.uuid;
            const onCloseHook = this.opts.onNext || this.onClose;
            this.destroy();
            // Defer so the previous overlay is fully gone before we mount
            // the next, to avoid two stages briefly coexisting.
            setTimeout(() => {
                KrevonWebPlayer.open({
                    entryUuid: nextUuid,
                    onClose: onCloseHook,
                    onNext: onCloseHook,
                });
            }, 50);
        }
    }

    // ---------- Public API ----------

    function open(opts) {
        // Three modes:
        //   1) library mode: opts.entryUuid → fetch /playable, etc.
        //   2) direct mode:  opts.playlistUrl → caller pre-resolved
        //      the HLS playlist (PPV stream-in-browser).
        //   3) live inline:  opts.live + opts.src + opts.mount →
        //      live channel embedded in the page (Watch Live TV).
        if (!opts || (!opts.entryUuid && !opts.playlistUrl && !(opts.live && opts.src))) {
            throw new Error('KrevonWebPlayer.open: entryUuid, playlistUrl, or live+src required');
        }
        if (activeSession) {
            try { activeSession.destroy(); } catch (_) {}
            activeSession = null;
        }
        activeSession = new PlayerSession(opts);
        activeSession.start();
        return activeSession;
    }

    function close() {
        if (activeSession) {
            try { activeSession.destroy(); } catch (_) {}
            activeSession = null;
        }
    }

    window.KrevonWebPlayer = { open, close, _version: 'A.2-2026-05-21' };
})();

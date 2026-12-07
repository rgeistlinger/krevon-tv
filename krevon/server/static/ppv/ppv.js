// Krevon PPV channel — the movie rental browser a TV shows on the PPV
// station (/static/ppv/ppv.html?variation=krevon; the player adds
// &channel=N).
//
// The remote drives it with keydown events on the document: real keys
// on Linux, synthetic ones from the Mac app (WebChannelController).
//   ◀ / ▶ (or PageDown / PageUp)   previous / next movie;
//                                   pressed twice quickly: previous / next letter
//   ▲ / ▼                           previous / next genre
//   Enter                           details, then rent / resume / start over
//   Escape / Backspace              close the details
//   P / Play                        search (2026-12-06; it stopped the slideshow)
//
// Server calls (all relative to the page's own host, i.e. the player):
//   GET  ppv/{channel}?variation=…  the movies
//   GET  ppv/credits/status         this week's credits (every 15 s)
//   GET  player/status              which channel, when the URL has none
//   GET  /watch-progress/{uuid}     the household's saved spot in a movie
//   POST /ppv/{channel}/play_file   rent (or replay) and play; 402 = no credits
//   GET  music_playlist.json        background music
//
// Other URL parameters: duration (ms per movie, default 10000), css (an
// extra stylesheet), bg (background picture), bg_color.
(() => {
    'use strict';

    // Set while the page is closing: a request cut off by that is no error.
    let pageLeaving = false;
    window.addEventListener('pagehide', () => { pageLeaving = true; });
    window.addEventListener('beforeunload', () => { pageLeaving = true; });
    // A page the browser keeps and shows again (back/forward cache) is not
    // leaving any more (review 2026-12-05).
    window.addEventListener('pageshow', () => { pageLeaving = false; });

    const ALL_GENRES = 'All Genres';
    // The search keyboard: the remote only has arrows and OK, so letters
    // are picked off a grid (the TV Shows page's, 2026-12-06).
    const SEARCH_KEYS = [
        ['A', 'B', 'C', 'D', 'E', 'F', 'G'],
        ['H', 'I', 'J', 'K', 'L', 'M', 'N'],
        ['O', 'P', 'Q', 'R', 'S', 'T', 'U'],
        ['V', 'W', 'X', 'Y', 'Z', '0', '1'],
        ['2', '3', '4', '5', '6', '7', '8'],
        ['9', 'SPACE', 'DEL', 'CLEAR'],
    ];
    const SEARCH_KEY_LABELS = { SPACE: 'space', DEL: '⌫', CLEAR: 'clear' };
    const TWICE_MS = 400;            // second press inside this = letter jump
    const SWAP_MS = 500;             // poster leaves, then the next one arrives
    const CREDITS_EVERY_MS = 15000;
    const REMEMBER_MS = 6 * 3600 * 1000;
    // A minute without a press (and no rent card open): the slideshow
    // goes on again, as a channel left alone should (2026-12-06; it used
    // to stay stopped for the rest of the visit after a single press).
    const IDLE_RESUME_MS = 60000;
    const MUSIC_VOLUME = 0.3;
    const BROWSING_KEYS = ['PageUp', 'PageDown', 'ArrowLeft', 'ArrowRight',
                           'ArrowUp', 'ArrowDown', 'Enter'];

    const el = (id) => document.getElementById(id);
    const api = () => window.krevonApi;
    const pageReady = () => { if (window.krevonPageReady) window.krevonPageReady(); };

    const nameOf = (movie) => (movie && ((movie.nfo && movie.nfo.title) || movie.filename)) || '';
    const initialOf = (movie) => nameOf(movie).toUpperCase().charAt(0);
    /** Lower case, no accents, letters/digits/spaces only: "Amélie: Part 2"
     *  and "amelie part 2" are the same words. */
    const folded = (text) => String(text || '').normalize('NFD')
        .replace(/[\u0300-\u036f]/g, '').toLowerCase()
        .replace(/[^a-z0-9]+/g, ' ').trim();

    function escapeHtml(text) {
        const map = { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#039;' };
        return String(text == null ? '' : text).replace(/[&<>"']/g, (ch) => map[ch]);
    }

    /** Appends <link rel=stylesheet>; calls onLoad / onFail when it settles. */
    function stylesheet(href, onLoad, onFail) {
        const sheet = Object.assign(document.createElement('link'), { rel: 'stylesheet', href });
        if (onLoad) sheet.addEventListener('load', onLoad);
        if (onFail) sheet.addEventListener('error', onFail);
        document.head.appendChild(sheet);
    }

    /** "2d 3h", "4h 10m", "12m" until the ISO time; "—" without one. */
    function untilText(iso) {
        if (!iso) return '—';
        let left = Math.max(0, Math.floor((new Date(iso).getTime() - Date.now()) / 1000));
        const d = Math.floor(left / 86400); left %= 86400;
        const h = Math.floor(left / 3600); left %= 3600;
        const m = Math.floor(left / 60);
        if (d > 0) return `${d}d ${h}h`;
        if (h > 0) return `${h}h ${m}m`;
        return `${m}m`;
    }

    /** "1:07:12" or "47:12". */
    function clockText(seconds) {
        const s = Math.max(0, Math.floor(seconds || 0));
        const two = (n) => String(n).padStart(2, '0');
        const h = Math.floor(s / 3600);
        const m = Math.floor((s % 3600) / 60);
        return h > 0 ? `${h}:${two(m)}:${two(s % 60)}` : `${m}:${two(s % 60)}`;
    }

    class PpvChannel {
        constructor(opts) {
            this.opts = opts;

            this.stage = el('stage');
            this.backdrop = el('backdrop');
            this.boot = el('boot');
            this.poster = el('poster');
            this.posterMissing = el('posterMissing');
            this.bannerTitle = el('bannerTitle');
            this.bannerMeta = el('bannerMeta');
            this.bannerPlot = el('bannerPlot');
            this.railCount = el('railCount');
            this.railGenre = el('railGenre');
            this.music = el('music');

            this.sheet = {
                root: el('sheet'), art: el('sheetArt'), title: el('sheetTitle'),
                meta: el('sheetMeta'), plot: el('sheetPlot'), price: el('sheetPrice'),
                play: el('btnPlay'), restart: el('btnRestart'), cancel: el('btnCancel'),
            };

            this.catalog = [];        // every movie on the channel
            this.view = [];           // the movies of the chosen genre
            this.genres = [ALL_GENRES];
            this.genreAt = 0;
            this.at = 0;              // position in this.view
            this.direction = 'up';    // 'up' = forwards, 'down' = backwards

            this.slideTimer = null;
            this.handsOn = false;     // someone has the remote: no slideshow for now
            this.idleTimer = null;    // the slideshow comes back after IDLE_RESUME_MS
            this.credits = null;
            this.creditsTimer = null;

            this.searchOpen = false;
            this.searchQuery = '';
            this.searchZone = 'keys';   // 'keys' | 'results'
            this.searchRow = 0;
            this.searchCol = 0;
            this.searchHits = [];       // the movies matching the query
            this.searchAt = 0;          // the focused result
            this.searchCols = 1;        // results per row, from the layout
            this.searchWords = null;    // the words of the matches on screen, if any

            this.sheetOpen = false;
            this.sheetBusy = false;
            this.sheetFocus = 'play'; // 'play' | 'restart' | 'cancel'
            this.savedAt = 0;         // seconds into the movie the sheet is for
            this.savedLength = 0;

            this.lastPress = { next: 0, prev: 0 };
            this.pressTimer = { next: null, prev: null };

            this.tracks = [];
            this.track = 0;
        }

        async start() {
            await this.useTheme(this.opts.variation);
            await this.loadCatalog();
            await this.loadPlaylist();
            document.addEventListener('keydown', (e) => this.onKey(e));
            el('searchPill').addEventListener('click', () => { this.takeRemote(); this.openSearch(); });
            this.applyLookParams();
            this.startMusic();
            this.runSlideshow();
            pageReady();
            this.watchCredits();
        }

        // ---- look ----------------------------------------------------

        /** themes/<name>.css; an unknown name falls back to krevon. */
        useTheme(name) {
            return new Promise((done) => {
                stylesheet(`themes/${name}.css?v=20261206c`, done, () => {
                    console.warn(`PPV theme "${name}" not found, falling back to krevon.`);
                    if (name === 'krevon') done();
                    else this.useTheme('krevon').then(done);
                });
            });
        }

        applyLookParams() {
            if (this.opts.bg) {
                this.backdrop.style.backgroundImage = `url(${this.opts.bg})`;
            } else if (this.opts.bgColor) {
                this.stage.style.background = this.opts.bgColor;
            }
            const extra = this.opts.css;
            if (extra) stylesheet(extra, null, () => console.warn('Failed to load CSS override:', extra));
        }

        fail(message) {
            this.boot.classList.remove('is-done');
            this.boot.innerHTML = '';
            const text = document.createElement('div');
            text.className = 'boot-text boot-error';
            text.textContent = `Error: ${message}`;
            this.boot.appendChild(text);
        }

        // ---- catalog and genres ----------------------------------------

        async loadCatalog() {
            if (!this.opts.channel) {
                this.fail('No channel number specified');
                return;
            }
            let path = `ppv/${this.opts.channel}`;
            if (this.opts.variation && this.opts.variation !== 'modern') {
                path += `?variation=${encodeURIComponent(this.opts.variation)}`;
            }
            try {
                const answer = await api().get(path);
                this.catalog = answer.contents || [];
                this.view = this.catalog;
                const found = new Set();
                this.catalog.forEach((m) => (m.genres || []).forEach((g) => { if (g) found.add(g); }));
                this.genres = [ALL_GENRES, ...[...found].sort((a, b) => a.localeCompare(b))];
                this.genreAt = 0;
                this.railGenre.textContent = ALL_GENRES;
                this.boot.classList.add('is-done');
                if (!this.view.length) {
                    this.fail('No movies to rent yet');
                    return;
                }
                const back = this.lastWatched();
                if (back >= 0) { this.handsOn = true; this.armIdle(); }
                this.show(back >= 0 ? back : 0);
            } catch (err) {
                console.error('Error loading PPV content:', err);
                this.fail(`Failed to load content: ${err.message || 'Unknown error'}`);
            }
        }

        /** ▲▼ step through the genres, both ways round; from a search's
         *  matches, either one goes back to All Genres. */
        stepGenre(step) {
            const n = this.genres.length;
            if (this.searchWords !== null) {
                this.genreAt = 0;
                this.searchWords = null;
            } else {
                if (n <= 1) return;
                this.genreAt = (((this.genreAt + step) % n) + n) % n;
            }
            const genre = this.genres[this.genreAt];
            this.view = genre === ALL_GENRES
                ? this.catalog
                : this.catalog.filter((m) => (m.genres || []).includes(genre));
            this.railGenre.textContent = genre || ALL_GENRES;
            this.stopSlideshow();
            if (this.view.length) this.show(0);
            this.runSlideshow();
        }

        // ---- the movie on screen -----------------------------------------

        current() { return this.view[this.at]; }

        paintMeta(target, info) {
            const text = String(info || '').trim();
            target.innerHTML = text ? `<span class="pill">${escapeHtml(text)}</span>` : '';
        }

        show(index) {
            if (index < 0 || index >= this.view.length) return;
            this.at = index;
            const movie = this.view[index];
            const nfo = movie.nfo || {};

            this.railCount.textContent = `${index + 1} / ${this.view.length}`;
            this.bannerTitle.textContent = nameOf(movie);
            this.paintMeta(this.bannerMeta, nfo.info);
            this.bannerPlot.textContent = nfo.description || '';

            const wide = movie.backdrop_url || movie.image_url;
            this.backdrop.style.backgroundImage = wide ? `url("${wide}")` : '';
            el('ownedTag').classList.toggle('is-shown', !!movie.rented);

            const img = this.poster;
            if (!(movie.has_image && movie.image_url)) {
                img.classList.remove('is-shown');
                img.style.display = 'none';
                this.posterMissing.classList.add('is-shown');
                return;
            }
            const forwards = this.direction === 'up';
            img.classList.add(forwards ? 'leave-up' : 'leave-down');
            setTimeout(() => {
                const arrive = forwards ? 'enter-up' : 'enter-down';
                img.classList.remove('is-shown', 'leave-up', 'leave-down', 'enter-up', 'enter-down');
                img.src = movie.image_url;
                img.classList.add(arrive);
                img.style.display = 'block';
                this.posterMissing.classList.remove('is-shown');
                void img.offsetHeight;          // let the start position paint first
                img.classList.remove(arrive);
                img.classList.add('is-shown');
                img.onerror = () => {
                    console.warn('Failed to load image:', movie.image_url);
                    img.classList.remove('is-shown');
                    img.style.display = 'none';
                    this.posterMissing.classList.add('is-shown');
                };
            }, SWAP_MS);
        }

        next() {
            if (!this.view.length) return;
            this.direction = 'up';
            this.show((this.at + 1) % this.view.length);
        }

        previous() {
            if (!this.view.length) return;
            this.direction = 'down';
            this.show((this.at - 1 + this.view.length) % this.view.length);
        }

        /** First movie after this one whose title starts with another letter. */
        nextLetter() {
            if (!this.view.length) return;
            const letter = initialOf(this.current());
            let target = 0;
            for (let i = this.at + 1; i < this.view.length; i++) {
                if (initialOf(this.view[i]) !== letter) { target = i; break; }
            }
            this.direction = 'up';
            this.show(target);
            this.runSlideshow();
        }

        /** Start of this letter; from there, start of the letter before. */
        previousLetter() {
            if (!this.view.length) return;
            const startOfRun = (i) => {
                while (i > 0 && initialOf(this.view[i - 1]) === initialOf(this.view[i])) i--;
                return i;
            };
            const runStart = startOfRun(this.at);
            const target = runStart < this.at ? runStart
                : runStart > 0 ? startOfRun(runStart - 1)
                : this.view.length - 1;
            this.direction = 'down';
            this.show(target);
            this.runSlideshow();
        }

        // ---- search --------------------------------------------------------
        // The Search pill (▲ from All Genres, then OK). Picking a movie
        // makes the matches the list ◀▶ steps through, the rail showing the
        // words searched for; ▲ or ▼ goes back to All Genres.

        openSearch() {
            this.searchOpen = true;
            this.searchQuery = '';
            this.searchZone = 'keys';
            this.searchRow = 0;
            this.searchCol = 0;
            this.stopSlideshow();
            const panel = el('search');
            // Shown before the results are drawn: the grid's columns come
            // from the layout, and a web view can skip images first laid out
            // while hidden (the TV Shows page found that).
            panel.classList.add('is-shown');
            panel.setAttribute('aria-hidden', 'false');
            this.drawSearchKeys();
            this.searchChanged();
        }

        /** Back without picking: the list as it was. */
        closeSearch() {
            const panel = el('search');
            panel.classList.remove('is-shown');
            panel.setAttribute('aria-hidden', 'true');
            this.searchOpen = false;
            this.armIdle();
        }

        drawSearchKeys() {
            const box = el('searchKb');
            box.innerHTML = SEARCH_KEYS.map((row, r) => '<div class="search-kbrow">' + row.map((key, c) => {
                const label = SEARCH_KEY_LABELS[key];
                return `<div class="search-key${label ? ' is-word' : ''}" data-r="${r}" data-c="${c}">${escapeHtml(label || key)}</div>`;
            }).join('') + '</div>').join('');
            box.querySelectorAll('.search-key').forEach((key) => key.addEventListener('click', () => {
                this.searchZone = 'keys';
                this.searchRow = Number(key.dataset.r);
                this.searchCol = Number(key.dataset.c);
                this.typeKey(SEARCH_KEYS[this.searchRow][this.searchCol]);
            }));
        }

        typeKey(key) {
            if (key === 'SPACE') this.searchQuery += ' ';
            else if (key === 'DEL') this.searchQuery = this.searchQuery.slice(0, -1);
            else if (key === 'CLEAR') this.searchQuery = '';
            else this.searchQuery += key;
            this.searchChanged();
        }

        /** The movies whose titles hold every word typed, in channel order. */
        matches(query) {
            const words = folded(query).split(' ').filter(Boolean);
            if (!words.length) return this.catalog.slice();
            return this.catalog.filter((movie) => {
                const title = ` ${folded(nameOf(movie))} `;
                return words.every((w) => title.includes(` ${w}`));
            });
        }

        searchChanged() {
            const text = el('searchText');
            text.textContent = this.searchQuery || 'Type a title…';
            text.classList.toggle('is-empty', !this.searchQuery);
            this.searchHits = this.matches(this.searchQuery);
            this.searchAt = 0;
            const n = this.searchHits.length;
            el('searchHead').textContent = this.searchQuery
                ? `${n} ${n === 1 ? 'movie' : 'movies'}`
                : `All ${n} ${n === 1 ? 'movie' : 'movies'}`;
            const grid = el('searchGrid');
            grid.innerHTML = n ? this.searchHits.map((movie, i) => {
                const art = movie.has_image && movie.image_url
                    ? `<img src="${escapeHtml(movie.image_url)}" alt="" loading="lazy">`
                    : `<span class="search-noart">${escapeHtml(initialOf(movie))}</span>`;
                return `<div class="search-hit" data-i="${i}"><div class="search-art">${art}</div>` +
                    `<div class="search-title">${escapeHtml(nameOf(movie))}</div></div>`;
            }).join('') : `<div class="search-none">No movies match “${escapeHtml(this.searchQuery)}”</div>`;
            grid.scrollTop = 0;
            const cells = [...grid.querySelectorAll('.search-hit')];
            cells.forEach((cell) => cell.addEventListener('click', () => {
                this.searchAt = Number(cell.dataset.i);
                this.pickSearchHit();
            }));
            // Results per row: the cells sharing the first one's top.
            this.searchCols = Math.max(1, cells.filter((c) => c.offsetTop === (cells[0] || c).offsetTop).length);
            if (!n && this.searchZone === 'results') this.searchZone = 'keys';
            this.paintSearch();
        }

        paintSearch() {
            el('searchKb').querySelectorAll('.search-key').forEach((key) => {
                key.classList.toggle('is-focus', this.searchZone === 'keys' &&
                    Number(key.dataset.r) === this.searchRow && Number(key.dataset.c) === this.searchCol);
            });
            const cells = el('searchGrid').querySelectorAll('.search-hit');
            cells.forEach((cell, i) => cell.classList.toggle('is-focus', this.searchZone === 'results' && i === this.searchAt));
            if (this.searchZone === 'results' && cells[this.searchAt]) {
                cells[this.searchAt].scrollIntoView({ block: 'nearest', behavior: 'smooth' });
            }
        }

        /** A movie picked: its matches become the list on screen. */
        pickSearchHit() {
            const movie = this.searchHits[this.searchAt];
            if (!movie) return;
            const query = this.searchQuery.trim();
            const panel = el('search');
            panel.classList.remove('is-shown');
            panel.setAttribute('aria-hidden', 'true');
            this.searchOpen = false;
            this.genreAt = 0;
            if (query) {
                this.view = this.searchHits;
                this.searchWords = query;
                this.railGenre.textContent = `“${query}”`;
            } else {
                this.view = this.catalog;
                this.searchWords = null;
                this.railGenre.textContent = ALL_GENRES;
            }
            this.direction = 'up';
            this.show(this.view.indexOf(movie));
            this.armIdle();
        }

        searchKey(e) {
            const typed = e.key && e.key.length === 1 && /[a-z0-9 ]/i.test(e.key) && !e.ctrlKey && !e.metaKey && !e.altKey;
            if (typed) {
                // A real keyboard types straight in.
                e.preventDefault();
                this.takeRemote();
                this.typeKey(e.key === ' ' ? 'SPACE' : e.key.toUpperCase());
                return;
            }
            const keys = this.searchZone === 'keys';
            switch (e.key) {
                case 'Escape':
                    e.preventDefault(); this.closeSearch(); return;
                case 'Backspace':
                    // A keyboard's Backspace deletes; with nothing typed (or
                    // a remote's Back) it closes.
                    e.preventDefault();
                    if (this.searchQuery) this.typeKey('DEL'); else this.closeSearch();
                    return;
                case 'Enter':
                    e.preventDefault();
                    if (keys) this.typeKey(SEARCH_KEYS[this.searchRow][this.searchCol]);
                    else this.pickSearchHit();
                    return;
                case 'ArrowUp':
                case 'ArrowDown':
                case 'ArrowLeft':
                case 'ArrowRight':
                    e.preventDefault();
                    this.moveSearch(e.key);
                    return;
                default:
                    return;   // everything else is swallowed while searching
            }
        }

        moveSearch(key) {
            if (this.searchZone === 'keys') {
                const rows = SEARCH_KEYS.length;
                if (key === 'ArrowUp') this.searchRow = Math.max(0, this.searchRow - 1);
                if (key === 'ArrowDown') this.searchRow = Math.min(rows - 1, this.searchRow + 1);
                const width = SEARCH_KEYS[this.searchRow].length;
                if (key === 'ArrowLeft') this.searchCol = Math.max(0, this.searchCol - 1);
                if (key === 'ArrowRight') {
                    if (this.searchCol >= width - 1 && this.searchHits.length) {
                        this.searchZone = 'results';
                        this.searchAt = 0;
                    } else {
                        this.searchCol = Math.min(width - 1, this.searchCol + 1);
                    }
                }
                this.searchCol = Math.min(this.searchCol, SEARCH_KEYS[this.searchRow].length - 1);
            } else {
                const cols = this.searchCols;
                const n = this.searchHits.length;
                if (key === 'ArrowLeft') {
                    if (this.searchAt % cols === 0) this.searchZone = 'keys';
                    else this.searchAt -= 1;
                }
                if (key === 'ArrowRight' && this.searchAt % cols < cols - 1 && this.searchAt + 1 < n) this.searchAt += 1;
                if (key === 'ArrowUp' && this.searchAt - cols >= 0) this.searchAt -= cols;
                if (key === 'ArrowDown' && this.searchAt + cols < n) this.searchAt += cols;
            }
            this.paintSearch();
        }

        // ---- slideshow ---------------------------------------------------

        runSlideshow() {
            this.stopSlideshow();
            if (this.handsOn) return;
            this.slideTimer = setInterval(() => this.next(), this.opts.slideMs);
        }

        stopSlideshow() {
            if (this.slideTimer) clearInterval(this.slideTimer);
            this.slideTimer = null;
        }

        takeRemote() {
            this.handsOn = true;
            this.stopSlideshow();
            this.armIdle();
        }

        /** The slideshow again after a minute without a press, unless the
         *  rent card or the search is open. */
        armIdle() {
            if (this.idleTimer) clearTimeout(this.idleTimer);
            this.idleTimer = null;
            this.idleTimer = setTimeout(() => {
                this.idleTimer = null;
                if (this.sheetOpen || this.searchOpen) { this.armIdle(); return; }
                this.handsOn = false;
                this.runSlideshow();
            }, IDLE_RESUME_MS);
        }

        // ---- back to the movie you were on --------------------------------
        // Remembered per channel when a movie starts; the channel reopens on
        // it for six hours (after the movie, or after backing out of it once
        // the rental has stuck). Backing out early refunds the credit: the
        // movie is no longer rented, and the channel forgets it (2026-12-06).

        rememberKey() { return `krevon.ppv.last.${this.opts.channel}`; }

        remember(movie) {
            try {
                localStorage.setItem(this.rememberKey(),
                    JSON.stringify({ filename: movie.filename, at: Date.now() }));
            } catch (_) { /* no storage: the channel starts at the top */ }
        }

        lastWatched() {
            try {
                const saved = JSON.parse(localStorage.getItem(this.rememberKey()) || 'null');
                if (!saved || !saved.filename) return -1;
                if (Date.now() - Number(saved.at || 0) > REMEMBER_MS) return -1;
                const at = this.view.findIndex((m) => m.filename === saved.filename);
                const creditsOff = this.credits && this.credits.enabled === false;
                if (at >= 0 && !this.view[at].rented && !creditsOff) {
                    localStorage.removeItem(this.rememberKey());
                    return -1;
                }
                return at;
            } catch (_) {
                return -1;
            }
        }

        // ---- remote --------------------------------------------------------

        /** One press: a step after TWICE_MS. Two quick presses: a letter jump. */
        pressed(which) {
            const now = Date.now();
            if (now - this.lastPress[which] < TWICE_MS) {
                clearTimeout(this.pressTimer[which]);
                this.pressTimer[which] = null;
                this.lastPress[which] = 0;
                if (which === 'next') this.nextLetter(); else this.previousLetter();
                return;
            }
            this.lastPress[which] = now;
            this.pressTimer[which] = setTimeout(() => {
                this.pressTimer[which] = null;
                if (which === 'next') this.next(); else this.previous();
                this.runSlideshow();
            }, TWICE_MS);
        }

        onKey(e) {
            if (BROWSING_KEYS.includes(e.key)) this.takeRemote();

            if (this.searchOpen) {
                this.searchKey(e);
                return;
            }

            if (this.sheetOpen) {
                const actions = {
                    ArrowLeft: () => this.moveSheetFocus(-1),
                    ArrowRight: () => this.moveSheetFocus(1),
                    Enter: () => this.pressSheetButton(),
                    Escape: () => this.closeSheet(),
                    Backspace: () => this.closeSheet(),
                };
                // Everything else is swallowed while the details are up.
                if (actions[e.key]) { e.preventDefault(); actions[e.key](); }
                return;
            }

            switch (e.key) {
                case 'PageUp':
                case 'ArrowRight':
                    e.preventDefault(); this.pressed('next'); break;
                case 'PageDown':
                case 'ArrowLeft':
                    e.preventDefault(); this.pressed('prev'); break;
                case 'ArrowUp':
                    e.preventDefault(); this.stepGenre(-1); break;
                case 'ArrowDown':
                    e.preventDefault(); this.stepGenre(1); break;
                case 'Enter':
                    e.preventDefault(); this.openSheet(); break;
                // Play/Pause (the remote's, a keyboard's P): search, from any
                // genre (2026-12-06). It used to stop the slideshow,
                // which now comes back by itself.
                case 'p':
                case 'P':
                case 'MediaPlayPause':
                    e.preventDefault(); this.takeRemote(); this.openSearch(); break;
                default:
                    break;
            }
        }

        // ---- details sheet -------------------------------------------------

        /** Saved spot in seconds, or 0 (none, finished, barely started, error). */
        async savedSpot(movie) {
            this.savedLength = 0;
            if (!movie || !movie.entry_uuid) return 0;
            const stop = new AbortController();
            const timer = setTimeout(() => stop.abort(), 2500);
            try {
                const res = await fetch(`/watch-progress/${encodeURIComponent(movie.entry_uuid)}`,
                    { credentials: 'same-origin', signal: stop.signal });
                if (!res.ok) return 0;
                const p = await res.json();
                const pos = Number(p.position_seconds || 0);
                if (p.completed_at || p.completed || pos <= 10) return 0;
                this.savedLength = Number(p.duration_seconds || 0);
                return pos;
            } catch (_) {
                return 0;
            } finally {
                clearTimeout(timer);
            }
        }

        async openSheet() {
            const movie = this.current();
            if (!movie || this.sheetBusy) return;
            this.sheetBusy = true;
            let spot = 0;
            try { spot = await this.savedSpot(movie); } finally { this.sheetBusy = false; }
            this.savedAt = spot;

            // Rented this week and nothing to resume: play straight away.
            if (movie.rented && !spot) {
                this.play(this.savedAt);
                return;
            }

            const s = this.sheet;
            const nfo = movie.nfo || {};
            s.title.textContent = nameOf(movie);
            this.paintMeta(s.meta, nfo.info);
            s.plot.textContent = nfo.description || '';
            s.art.style.backgroundImage = movie.image_url ? `url("${movie.image_url}")` : '';

            const cost = Number(movie.credits_cost || 1);
            const have = this.credits ? String(Number(this.credits.remaining)) : '?';
            const price = `Renting this title costs <strong>${cost}</strong> ` +
                `${cost === 1 ? 'credit' : 'credits'}. You have <strong>${have}</strong> remaining this week.`;
            if (spot) {
                const at = clockText(spot);
                const minsLeft = this.savedLength > spot ? Math.round((this.savedLength - spot) / 60) : 0;
                const stopped = `You stopped at <strong>${at}</strong>` + (minsLeft > 0 ? ` — ${minsLeft} min left.` : '.');
                s.price.innerHTML = movie.rented
                    ? `${stopped} Already rented this week — no charge.`
                    : `${stopped} ${price}`;
                s.play.textContent = movie.rented ? `▶ Resume ${at}` : `▶ Rent & resume ${at}`;
                s.restart.textContent = movie.rented ? '↺ Start over' : '↺ Rent & start over';
                s.restart.hidden = false;
            } else {
                s.price.innerHTML = price;
                s.play.textContent = cost === 1 ? '▶ Rent — 1 credit' : `▶ Rent — ${cost} credits`;
                s.restart.hidden = true;
            }

            this.sheetFocus = 'play';
            this.paintSheetFocus();
            this.stopSlideshow();
            s.root.classList.add('is-shown');
            s.root.setAttribute('aria-hidden', 'false');
            this.sheetOpen = true;
        }

        closeSheet() {
            if (!this.sheetOpen) return;
            this.sheet.root.classList.remove('is-shown');
            this.sheet.root.setAttribute('aria-hidden', 'true');
            this.sheetOpen = false;
            this.runSlideshow();
            if (this.handsOn) this.armIdle();   // a fresh minute after the card
        }

        sheetButtons() {
            return this.savedAt ? ['play', 'restart', 'cancel'] : ['play', 'cancel'];
        }

        moveSheetFocus(step) {
            const order = this.sheetButtons();
            const i = Math.max(0, order.indexOf(this.sheetFocus));
            this.sheetFocus = order[Math.min(order.length - 1, Math.max(0, i + step))];
            this.paintSheetFocus();
        }

        paintSheetFocus() {
            ['play', 'restart', 'cancel'].forEach((name) =>
                this.sheet[name].classList.toggle('is-focus', this.sheetFocus === name));
        }

        pressSheetButton() {
            if (this.sheetFocus === 'cancel') {
                this.closeSheet();
                return;
            }
            const from = this.sheetFocus === 'restart' ? 0 : this.savedAt;
            this.closeSheet();
            this.play(from);
        }

        // ---- renting and playing -------------------------------------------
        // (pageLeaving is set as the page goes; see the top of the file.)

        async play(fromSeconds) {
            const movie = this.current();
            if (!movie) return;
            this.remember(movie);
            this.stopSlideshow();
            try {
                // Plain fetch, not krevonApi: a 402 (no credits) must be seen here.
                const res = await fetch(`/ppv/${this.opts.channel}/play_file`, {
                    method: 'POST',
                    headers: { 'Content-Type': 'application/json' },
                    body: JSON.stringify({
                        file_path: movie.video_path,
                        entry_uuid: movie.entry_uuid || null,
                        resume_seconds: Number(fromSeconds) || 0,
                    }),
                });
                if (res.status === 402) {
                    let why = 'Credits refresh Monday';
                    try {
                        const body = await res.json();
                        if (body && body.detail) why = body.detail;
                    } catch (_) { /* keep the default text */ }
                    this.showNoCredits(why);
                    this.refreshCredits();
                    this.runSlideshow();
                    return;
                }
                if (!res.ok) throw new Error(`HTTP ${res.status}: ${await res.text()}`);
                this.refreshCredits();
            } catch (err) {
                // The TV took the rental and closed this page while the
                // answer was on its way: that cancels the request, and
                // is no error (2026-12-05, a rental on a household TV).
                if (pageLeaving) return;
                console.error('Error sending play command:', err);
                alert(`Failed to play: ${err.message}\n\nPress OK to resume slideshow.`);
                this.runSlideshow();
            }
        }

        showNoCredits(why) {
            const panel = el('broke');
            if (why) el('brokeNote').textContent = why;
            panel.classList.add('is-shown');
            setTimeout(() => panel.classList.remove('is-shown'), 4000);
        }

        // ---- credits -------------------------------------------------------

        watchCredits() {
            this.refreshCredits();
            clearInterval(this.creditsTimer);
            this.creditsTimer = setInterval(() => this.refreshCredits(), CREDITS_EVERY_MS);
        }

        async refreshCredits() {
            try {
                this.credits = await api().get('ppv/credits/status');
            } catch (err) {
                console.warn('PPV credits status failed:', err);
                return;
            }
            const c = this.credits;
            if (!c) return;
            el('walletCount').textContent = `${c.remaining} / ${c.total_allowance}`;
            const pill = el('walletPill');
            pill.classList.toggle('is-empty', c.remaining === 0);
            pill.classList.toggle('is-low', c.remaining > 0 && c.remaining <= 1);
            el('walletReset').textContent = `Resets in ${untilText(c.week_ends_at)}`;
        }

        // ---- background music ---------------------------------------------

        async loadPlaylist() {
            try {
                const res = await fetch('music_playlist.json');
                if (!res.ok) throw new Error(`HTTP ${res.status}`);
                this.tracks = (await res.json()).music_files || [];
            } catch (err) {
                console.warn('Failed to load music playlist:', err);
                this.tracks = [];
            }
        }

        startMusic() {
            if (!this.music || !this.tracks.length) return;
            this.music.volume = MUSIC_VOLUME;
            this.music.addEventListener('ended', () => this.playTrack(this.track + 1));
            this.music.addEventListener('error', () => {
                console.warn('Error loading music track:', this.tracks[this.track]);
                this.playTrack(this.track + 1);
            });
            this.playTrack(0);
        }

        playTrack(index) {
            this.track = index % this.tracks.length;
            // One track loops on its own, without the gap of loading it
            // again (the channel's music is one seamless loop since
            // 2026-11-28); several play in turn.
            this.music.loop = this.tracks.length === 1;
            this.music.src = this.tracks[this.track];
            this.music.play().catch((err) => console.warn('Background music autoplay failed:', err));
        }
    }

    async function channelFromPlayer() {
        try {
            const status = await api().get('player/status');
            return status && status.channel_number ? String(status.channel_number) : null;
        } catch (err) {
            console.warn('PPV could not auto-detect channel:', err);
            return null;
        }
    }

    async function boot() {
        const q = new URLSearchParams(location.search);
        const variation = q.get('variation') || 'krevon';
        const channel = q.get('channel') || await channelFromPlayer();
        const ppv = new PpvChannel({
            channel: channel ? parseInt(channel, 10) : null,
            variation,
            css: q.get('css') || null,
            bg: q.get('bg') || null,
            bgColor: q.get('bg_color') || null,
            slideMs: parseInt(q.get('duration'), 10) || 10000,
        });
        if (!channel) {
            await ppv.useTheme(variation);
            ppv.fail('No channel specified. Please add ?channel=XX to the URL');
            return;
        }
        await ppv.start();
    }

    document.addEventListener('DOMContentLoaded', () => {
        boot().catch((err) => console.error('PPV channel failed to start:', err)).finally(pageReady);
    });
})();

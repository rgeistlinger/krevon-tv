// Krevon First-Run Setup wizard.
//
// Mode-select wizard: the user picks Server or Player up front,
// and the rest of the steps branch from there.
//
//   Player flow:  welcome → mode → server-url → identity → options → review
//   Master flow:  welcome → mode → identity → admin → library → clock
//                 → tmdb → igdb → (adult-pin) → review
//
// This page is served by:
//   * Linux Docker master (master mode = headless server)
//   * Linux Qt player when in setup mode (player mode only)
// The Mac player ships its own copy of the wizard, so nothing here may
// describe the box as a Mac.
//
// POSTs the final payload to /system/setup/save with `mode` set so
// the backend dispatches to the right save handler.

const ALL_STEPS = {
    welcome:      { title: 'Welcome' },
    mode:         { title: 'Mode' },
    // Player branch
    'server-url': { title: 'Server' },
    identity:     { title: 'This Player' },
    options:      { title: 'Options' },
    // Master branch
    'master-identity': { title: 'This Server' },
    admin:        { title: 'Admin Account' },
    library:      { title: 'Media Library' },
    clock:        { title: 'Server Clock' },
    'tmdb':       { title: 'TMDB Key' },
    'igdb':       { title: 'IGDB' },
    'adult-pin':  { title: 'Adult PIN' },
    // Both
    review:       { title: 'Review' },
};

const PLAYER_FLOW = ['welcome', 'mode', 'server-url', 'identity', 'options', 'review'];
// adult-pin is conditionally inserted by currentFlow() below — only
// when the operator mapped a library_roots.adult path. The TMDB +
// IGDB steps are always present (skippable in-step).
const MASTER_BASE_FLOW = ['welcome', 'mode', 'master-identity', 'admin', 'library', 'clock', 'tmdb', 'igdb', 'review'];
const PRE_MODE_FLOW = ['welcome', 'mode'];  // when state.mode is unset

// One possible role (a Windows or Mac player): no "What is this box?"
// step — the role is already picked (2026-11-29).
function onlyOneRole() {
    return state.supportsMaster !== state.supportsPlayer;
}

function currentFlow() {
    return roleFlow().filter((id) => id !== 'mode' || !onlyOneRole());
}

function roleFlow() {
    if (state.mode === 'player') return PLAYER_FLOW;
    if (state.mode === 'master') {
        const flow = MASTER_BASE_FLOW.slice();
        // Insert the adult-pin step right before review iff an adult
        // library_root has been mapped. The library step's onChange
        // captures into state.libraryRoots; flow recomputes on each
        // render so picking adult mid-wizard adds the step
        // immediately, and clearing it removes the step again.
        if ((state.libraryRoots.adult || '').trim()) {
            const reviewIdx = flow.indexOf('review');
            flow.splice(reviewIdx, 0, 'adult-pin');
        }
        return flow;
    }
    return PRE_MODE_FLOW;
}

const state = {
    currentStep: 0,
    mode: null,                  // 'master' | 'player'
    // Common
    bonjourName: '',
    bonjourEnabled: true,
    serverPort: 7979,
    // The port the server is on while the wizard runs (from /status).
    // "Did the port change?" is asked against this, not against the
    // port in the browser's address bar: behind a published Docker port
    // the two differ and nothing has moved.
    initialServerPort: 7979,
    setupToken: '',
    // What capabilities does the host support? Set from /status.
    supportsMaster: true,
    supportsPlayer: true,
    // Player-only
    masterURL: '',
    masterValidated: false,
    // Master-only
    mediaRoot: '',               // /app/media (from /status)
    mediaRootExists: false,
    discoveredSubdirs: [],       // [{name, path, files, files_capped}]
    libraryRoots: {},            // {category: subdir-path or ''}
    serverClock: null,           // from /status: {zone, utc_offset_minutes}
    tmdbKey: '',                 // optional; blank → skip persistence
    igdbClientId: '',            // optional pair; both required to save
    igdbClientSecret: '',
    adultPin: '',                // 4-digit; only persisted if adult mapped
    adminUsername: '',           // the first admin account, made by the save
    adminPassword: '',
    adminExists: false,          // from /status: an admin already exists
    configError: '',             // from /status: main_config.json exists but is broken
    install: 'docker',           // from /status: docker | mac-app | windows-app
    portFor: null,               // from /status: {master, player} starting ports
    portTouched: false,          // the operator typed a port: keep it
    scanFailed: false,           // the folder list didn't come back in time
    browsingCat: null,           // the category the folder browser picks for
    browse: null,                // {path, parent, folders} the browser shows
    browseError: '',
};

// The Mac and Windows server apps: media can be in any folder on the
// computer, and there's no .env file or container (2026-11-30).
function isApp() {
    return state.install === 'mac-app' || state.install === 'windows-app';
}

// One row per library category. The server keeps the same list
// (_KNOWN_LIBRARY_CATEGORIES in api/setup.py) and saves only keys on it,
// so a row added here must be added there too — a test compares them.
const KNOWN_CATEGORIES = [
    { key: 'shows',       label: 'TV Shows',        help: 'Scheduled channels and the TV Shows channel play from here.' },
    { key: 'movies',      label: 'Movies',          help: 'Source for the PPV channel.' },
    { key: 'commercials', label: 'Commercials',     help: 'Inserted between shows on scheduled channels.' },
    { key: 'bumps',       label: 'Bumps',           help: 'Short clips between shows and commercials.' },
    { key: 'music',       label: 'Music',           help: 'Albums and tracks for the Music channel and music stations.' },
    { key: 'other',       label: 'Music Videos',    help: 'Video clips for music-video channels.' },
    { key: 'games',       label: 'Games',           help: 'ROMs for game rentals, one folder per console.' },
    { key: 'adult',       label: 'Adult',           help: 'PIN-gated channels. Skip if not using.' },
];

// Pull setup token from query string if present (Linux setup-mode
// hands one out via the QML wizard). Mac doesn't need it.
const urlParams = new URLSearchParams(window.location.search);
if (urlParams.get('token')) {
    state.setupToken = urlParams.get('token');
}

// AbortSignal.timeout() shipped in Safari 16, Firefox 100, Chrome 103.
function timeoutSignal(ms) {
    if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
        return AbortSignal.timeout(ms);
    }
    const ac = new AbortController();
    setTimeout(() => ac.abort(new DOMException('Timeout', 'TimeoutError')), ms);
    return ac.signal;
}

// Default Bonjour name. Master mode → "Krevon Server" (the canonical
// label for the household's one server box). Player mode → derive from
// the URL host so a wired-up living-room box pre-fills as e.g.
// "livingroom"; falls back to "Krevon Player" if hostname is just an IP
// (which produces nonsense like "192" on a LAN URL).
//
// Master default decided 2026-05-01 ahead of prod cutover. The wizard's
// master-identity step lets the operator override anyway; this just
// stops the input box from showing "192" as the suggestion.
function defaultBonjourName() {
    if (state.mode === 'master') return 'Krevon Server';
    try {
        const u = new URL(window.location.href);
        const host = u.hostname.split('.')[0];
        // Reject pure-numeric segments (an IP address). Fall back to a
        // sensible product default the operator can edit.
        if (!host || /^\d+$/.test(host) || host === 'localhost') return 'Krevon Player';
        return host;
    } catch { return 'Krevon Player'; }
}
// Initial default; recomputed once the operator picks a mode (so a
// fresh master install doesn't briefly show "Krevon Player").
state.bonjourName = defaultBonjourName();

// Bootstrap from /system/setup/status: figures out which modes the
// host supports + what KREVON_MEDIA_DIR resolves to. Run once before
// the first render so the welcome / mode-select steps render with
// accurate flags.
async function bootstrapStatus() {
    try {
        const r = await fetch('/system/setup/status', { signal: timeoutSignal(5000) });
        if (!r.ok) return;
        const s = await r.json();
        if (typeof s.supports_master === 'boolean') state.supportsMaster = s.supports_master;
        state.adminExists = !!s.admin_exists;
        state.configError = s.config_error || '';
        if (typeof s.supports_player === 'boolean') state.supportsPlayer = s.supports_player;
        if (typeof s.media_root === 'string') state.mediaRoot = s.media_root;
        if (typeof s.install === 'string') state.install = s.install;
        if (s.port_for && Number.isInteger(s.port_for.master)) state.portFor = s.port_for;
        if (Number.isInteger(s.server_port)) {
            state.serverPort = s.server_port;
            state.initialServerPort = s.server_port;
        }
        if (s.server_clock && typeof s.server_clock.utc_offset_minutes === 'number') {
            state.serverClock = s.server_clock;
        }
    } catch (_) { /* offline / older backend → leave defaults */ }
}

// Auto-pin the mode if the host supports only one of the two
// (Mac player → player only; Linux container with both → user picks).
function maybeAutoPickMode() {
    if (state.supportsMaster && !state.supportsPlayer) state.mode = 'master';
    else if (state.supportsPlayer && !state.supportsMaster) state.mode = 'player';
    portForMode();
    // A server-only install picks its mode here, not in pickMode: the
    // Display name must follow, or it keeps the pre-mode guess.
    refreshDefaultBonjourName();
    // ...and it never passes the mode step, where the folder scan is
    // started early for everyone else (2026-12-05, Windows app).
    if (state.mode === 'master' && !state.scanned && !state.scanning) {
        state.scanning = true;
        scanMediaRoot().catch(() => {}).finally(() => { state.scanning = false; });
    }
}

// Re-derive the Display name default for the chosen mode, unless the
// operator has typed something of their own.
function refreshDefaultBonjourName() {
    const auto = ['Krevon', 'Krevon Server', 'Krevon Player', 'localhost'];
    const cur = state.bonjourName;
    let host = '';
    try { host = new URL(window.location.href).hostname.split('.')[0]; } catch {}
    if (!cur || auto.includes(cur) || cur === host) {
        state.bonjourName = defaultBonjourName();
    }
}

// ----- Step rendering -------------------------------------------------

function renderStepIndicator() {
    const el = document.getElementById('step-indicator');
    const flow = currentFlow();
    el.innerHTML = flow.map((_, i) => {
        let cls = 'step-dot';
        if (i < state.currentStep) cls += ' done';
        else if (i === state.currentStep) cls += ' active';
        return `<div class="${cls}"></div>`;
    }).join('');
}

function renderStep() {
    const flow = currentFlow();
    // Clamp currentStep into the current flow if the mode just changed.
    if (state.currentStep >= flow.length) state.currentStep = flow.length - 1;
    const step = flow[state.currentStep];
    const container = document.getElementById('step-container');
    container.innerHTML = STEP_RENDERERS[step]();
    renderStepIndicator();
    renderHeaderSubtitle();
    updateActions();
    const firstInput = container.querySelector('input, select');
    if (firstInput) firstInput.focus();
}

// Header subtitle is mode-aware. Pre-mode-pick it stays welcoming /
// neutral; once the operator picks Server vs Player it switches to
// the role-specific tagline. Caught 2026-05-01: previously the static
// HTML hardcoded the player tagline, which leaked into the master
// flow during the prod-cutover wizard run ("Tell this player how to
// find your Krevon server" on a Server install).
function renderHeaderSubtitle() {
    const sub = document.getElementById('header-sub');
    if (!sub) return;
    if (state.mode === 'master') {
        sub.textContent = "Configure this Krevon server.";
    } else if (state.mode === 'player') {
        sub.textContent = "Tell this player how to find your Krevon server.";
    } else {
        sub.textContent = "Welcome — let's get this box on the network.";
    }
}

function updateActions() {
    const back = document.getElementById('back-btn');
    const next = document.getElementById('next-btn');
    const flow = currentFlow();
    back.style.visibility = state.currentStep === 0 ? 'hidden' : 'visible';
    if (state.currentStep === flow.length - 1) {
        next.textContent = 'Finish Setup';
    } else if (state.currentStep === 0) {
        next.textContent = 'Get Started';
    } else {
        next.textContent = 'Next';
    }
    // Disable Next on mode step until user picks a mode.
    if (flow[state.currentStep] === 'mode') {
        next.disabled = !state.mode;
    } else {
        next.disabled = false;
    }
    // A config file that exists but can't be read: nothing to set up
    // until it is fixed (see the welcome step).
    if (state.configError) {
        next.disabled = true;
    }
}

function prevStep() {
    if (state.currentStep > 0) {
        state.currentStep -= 1;
        renderStep();
    }
}

async function nextStep() {
    const flow = currentFlow();
    const stepId = flow[state.currentStep];
    if (!await validateStep(stepId)) return;
    if (state.currentStep === flow.length - 1) {
        await submitSetup();
        return;
    }
    state.currentStep += 1;
    renderStep();
}

async function validateStep(id) {
    if (id === 'mode') {
        if (!state.mode) {
            showAlert('mode-alert', 'error', 'Pick Server or Player to continue.');
            return false;
        }
        // First entry into the chosen flow — kick async fetches.
        if (state.mode === 'master' && state.discoveredSubdirs.length === 0) {
            // Don't block — fetch happens lazily when the library
            // step renders. But pre-warming here makes the UI feel
            // snappier.
            scanMediaRoot().catch(() => {});
        }
    }
    if (id === 'server-url') {
        const input = document.getElementById('master-url').value.trim();
        if (!input) {
            showAlert('master-alert', 'error', 'Server URL is required.');
            return false;
        }
        if (!input.startsWith('http://') && !input.startsWith('https://')) {
            showAlert('master-alert', 'error', 'URL must start with http:// or https://');
            return false;
        }
        state.masterURL = input.replace(/\/$/, '');
        showAlert('master-alert', 'info', 'Checking server…');
        try {
            const resp = await fetch(`${state.masterURL}/system/health`, { signal: timeoutSignal(5000) });
            if (!resp.ok) {
                showAlert('master-alert', 'error', `Server returned HTTP ${resp.status}. Check the URL.`);
                return false;
            }
            state.masterValidated = true;
            return true;
        } catch (e) {
            showAlert('master-alert', 'error', `Couldn't reach server: ${e.message || e}`);
            return false;
        }
    }
    if (id === 'identity' || id === 'master-identity') {
        const name = document.getElementById('bonjour-name').value.trim();
        if (!name) {
            showAlert(`${id}-alert`, 'error', 'Display name is required.');
            return false;
        }
        if (!/^[\x20-\x7e]+$/.test(name) || name.length > 63) {
            showAlert(`${id}-alert`, 'error', 'Use ASCII characters only, max 63 chars.');
            return false;
        }
        state.bonjourName = name;
    }
    if (id === 'admin') {
        if (state.adminExists) return true;
        const user = (document.getElementById('admin-username')?.value || '').trim();
        const pw = document.getElementById('admin-password')?.value || '';
        const pw2 = document.getElementById('admin-password2')?.value || '';
        if (!/^[A-Za-z0-9._-]{2,32}$/.test(user)) {
            showAlert('admin-alert', 'error', 'Username: 2–32 letters, digits, dot, dash or underscore.');
            return false;
        }
        if (pw.length < 8) {
            showAlert('admin-alert', 'error', 'Password must be at least 8 characters.');
            return false;
        }
        if (pw !== pw2) {
            showAlert('admin-alert', 'error', 'The two passwords don’t match.');
            return false;
        }
        state.adminUsername = user;
        state.adminPassword = pw;
    }
    if (id === 'library') {
        // Capture latest dropdown selections into state.libraryRoots.
        // Empty string = "skip / add later" — perfectly valid.
        document.querySelectorAll('select[data-library-cat]').forEach(sel => {
            const cat = sel.dataset.libraryCat;
            const path = sel.value || '';
            state.libraryRoots[cat] = path;
        });
    }
    if (id === 'tmdb') {
        const key = (document.getElementById('tmdb-key')?.value || '').trim();
        // Empty is fine (skip). If filled, sanity-check format —
        // backend re-validates but client-side feedback is faster.
        if (key && !/^[A-Za-z0-9._-]{8,256}$/.test(key)) {
            showAlert('tmdb-alert', 'error', 'TMDB key looks malformed (alphanumeric / . _ - only).');
            return false;
        }
        state.tmdbKey = key;
    }
    if (id === 'igdb') {
        const cid = (document.getElementById('igdb-client-id')?.value || '').trim();
        const sec = (document.getElementById('igdb-client-secret')?.value || '').trim();
        // Both blank → skip. One blank → error. Both filled → validate.
        if (!cid && !sec) {
            state.igdbClientId = '';
            state.igdbClientSecret = '';
        } else if (!cid || !sec) {
            showAlert('igdb-alert', 'error', 'Enter BOTH Client ID and Client Secret, or leave both blank to skip.');
            return false;
        } else {
            const pat = /^[A-Za-z0-9._-]{8,256}$/;
            if (!pat.test(cid) || !pat.test(sec)) {
                showAlert('igdb-alert', 'error', 'IGDB credentials look malformed (alphanumeric / . _ - only).');
                return false;
            }
            state.igdbClientId = cid;
            state.igdbClientSecret = sec;
        }
    }
    if (id === 'adult-pin') {
        const pin = (document.getElementById('adult-pin-input')?.value || '').trim();
        // Step is only rendered when adult is mapped, so PIN is
        // required here — the operator chose to include this category
        // so they need to gate it. (If they want adult content with
        // no PIN: unmap it on the library step.)
        if (!/^\d{4}$/.test(pin)) {
            showAlert('adult-pin-alert', 'error', 'PIN must be exactly 4 digits.');
            return false;
        }
        state.adultPin = pin;
    }
    return true;
}

function showAlert(id, kind, msg) {
    const el = document.getElementById(id);
    if (!el) return;
    el.className = `alert ${kind}`;
    el.textContent = msg;
    el.style.display = 'block';
}

// ----- Mode picker handlers ------------------------------------------

// A server starts on 7979 and a TV on 7978 (so one computer can run
// both, 2026-11-30), unless a port is configured or typed already.
function portForMode() {
    if (!state.mode || state.portTouched || !state.portFor) return;
    const p = state.portFor[state.mode];
    if (Number.isInteger(p)) state.serverPort = p;
}

function pickMode(mode) {
    state.mode = mode;
    portForMode();
    // Re-derive the Display name default for the chosen mode.
    refreshDefaultBonjourName();
    // Refresh button states (Next becomes enabled).
    updateActions();
    // Re-render so mode cards reflect the selection visually.
    renderStep();
}

// ----- Library-root scanner ------------------------------------------

async function scanMediaRoot() {
    try {
        state.scanFailed = false;
        // The server counts files for a few seconds at most; a slow share
        // still needs a while to answer.
        const r = await fetch('/system/setup/scan_media_root', { signal: timeoutSignal(20000) });
        if (!r.ok) { state.scanFailed = true; refreshLibraryStep(); return; }
        const s = await r.json();
        // Keep what the owner picked on a Library step that is already
        // showing, BEFORE the guesses below: reading the step back
        // afterwards (refreshLibraryStep) took the still-empty
        // dropdowns for choices and wiped every guess, so the Mac and
        // Windows apps never pre-filled a folder (2026-12-05).
        if (onLibraryStep()) captureLibrarySelections();
        state.mediaRoot = s.root || state.mediaRoot;
        state.mediaRootExists = !!s.exists;
        state.discoveredSubdirs = s.subdirs || [];
        // Auto-suggest mappings: any subdir whose name CONTAINS the
        // category key gets pre-selected (so 'tvshows' pre-fills the
        // shows row, 'bumpers' the bumps row, etc.). Manual user
        // selection always wins on save.
        for (const cat of KNOWN_CATEGORIES) {
            if (state.libraryRoots[cat.key]) continue;
            const guess = state.discoveredSubdirs.find(d => {
                const n = d.name.toLowerCase();
                // "Music Videos" is the Music Videos row's folder, not
                // the Music row's.
                const musicVideos = n.includes('music') && n.includes('video');
                if (cat.key === 'music' && musicVideos) return false;
                return n === cat.key
                    || n.includes(cat.key)
                    || (cat.key === 'other' && musicVideos)
                    || (cat.key === 'shows' && (n === 'tv' || n.includes('tvshow')))
                    || (cat.key === 'bumps' && n.startsWith('bump'));
            });
            if (guess) state.libraryRoots[cat.key] = guess.path;
        }
        state.scanned = true;
        if (onLibraryStep()) renderStep();
    } catch (_) {
        // Not "not mounted": it didn't answer in time (2026-11-30, a big
        // folder on a network share). Say so and offer to look again.
        state.scanFailed = true;
        refreshLibraryStep();
    }
}

// ----- Step renderers -------------------------------------------------

const STEP_RENDERERS = {
    welcome: () => state.configError ? `
        <div class="step">
            <h2>The configuration file can't be read</h2>
            <div class="alert error" style="display:block">${escapeHtml(state.configError)}</div>
            <p class="help">
                Krevon found an existing <code>main_config.json</code> but
                couldn't read it — usually a typo from editing it by hand
                (a missing comma or quote). Setup won't run over it.
            </p>
            <p class="help">
                Fix the file and restart Krevon. To start over instead, move
                the file somewhere else and restart.
            </p>
        </div>
    ` : `
        <div class="step">
            <h2>Welcome to Krevon</h2>
            <p class="help">
                This short setup gets your box configured and on the network.
                Takes about a minute.
            </p>
            <p class="help">
                Everything you set here can be changed later.
            </p>
        </div>
    `,

    mode: () => {
        const masterDisabled = !state.supportsMaster;
        const playerDisabled = !state.supportsPlayer;
        const card = (id, title, desc, picked, disabled) => `
            <div class="mode-card ${picked ? 'picked' : ''} ${disabled ? 'disabled' : ''}"
                 onclick="${disabled ? '' : `pickMode('${id}')`}"
                 role="button" tabindex="${disabled ? -1 : 0}"
                 style="border:2px solid ${picked ? 'var(--p-accent, #6c8cff)' : 'var(--p-border, #444)'};
                        border-radius:10px; padding:1em 1.2em; margin-bottom:0.8em;
                        cursor:${disabled ? 'not-allowed' : 'pointer'};
                        opacity:${disabled ? 0.4 : 1};
                        background:${picked ? 'rgba(108,140,255,0.10)' : 'transparent'};">
                <div style="font-size:1.15em; font-weight:600; margin-bottom:0.2em;">${title}</div>
                <div style="color:var(--p-text-muted); font-size:0.95em;">${desc}</div>
            </div>
        `;
        return `
            <div class="step">
                <h2>What is this box?</h2>
                <p class="help">Pick the role this Krevon install should run as.</p>
                ${card('master', 'Server',
                    'The one computer in the house that keeps your library and the schedules and plays to every TV. A household has one.',
                    state.mode === 'master', masterDisabled)}
                ${card('player', 'Player',
                    'A computer connected to a TV. It plays the channels from your Krevon server, which you pick on the next step.',
                    state.mode === 'player', playerDisabled)}
                <div id="mode-alert" style="display:none"></div>
            </div>
        `;
    },

    'server-url': () => `
        <div class="step">
            <h2>Server</h2>
            <p class="help">
                The Krevon server this TV plays from. Click <b>Browse</b> to find
                it on your network, or type its address, like
                <code>http://192.168.1.50:7979</code>.
            </p>
            <div class="field">
                <label for="master-url">Server URL</label>
                <div style="display:flex; gap:8px;">
                    <input type="url" id="master-url" placeholder="http://192.168.x.x:7979"
                        style="flex:1"
                        value="${escapeAttr(state.masterURL)}"
                        onchange="state.masterURL = this.value.trim()">
                    <button type="button" class="btn" id="browse-btn" onclick="discoverMasters()">Browse</button>
                </div>
                <div class="field-hint">Next checks that the server answers.</div>
            </div>
            <div id="discovered" class="discovered-list"></div>
            <div id="master-alert" style="display:none"></div>
        </div>
    `,

    identity: () => `
        <div class="step">
            <h2>This Player</h2>
            <p class="help">
                Give this player a name, so you can tell your TVs apart on
                the server.
            </p>
            <div class="field">
                <label for="bonjour-name">Display name</label>
                <input type="text" id="bonjour-name" placeholder="Living Room"
                    maxlength="63"
                    value="${escapeAttr(state.bonjourName)}"
                    onchange="state.bonjourName = this.value.trim()">
                <div class="field-hint">Shown on the server when this TV asks to pair, and in Bonjour broadcasts. ASCII only, max 63 characters.</div>
            </div>
            <div id="identity-alert" style="display:none"></div>
        </div>
    `,

    admin: () => state.adminExists ? `
        <div class="step">
            <h2>Admin Account</h2>
            <p class="help">
                This server already has an admin account, so there is
                nothing to do here.
            </p>
        </div>
    ` : `
        <div class="step">
            <h2>Admin Account</h2>
            <p class="help">
                Create the account you'll sign in to this server with. It
                can add other people and decide what they may change.
            </p>
            <div class="field">
                <label for="admin-username">Username</label>
                <input type="text" id="admin-username" maxlength="32"
                    autocomplete="username" autocapitalize="off" spellcheck="false"
                    value="${escapeAttr(state.adminUsername)}">
            </div>
            <div class="field">
                <label for="admin-password">Password</label>
                <input type="password" id="admin-password" autocomplete="new-password"
                    value="${escapeAttr(state.adminPassword)}">
                <div class="field-hint">At least 8 characters.</div>
            </div>
            <div class="field">
                <label for="admin-password2">Password again</label>
                <input type="password" id="admin-password2" autocomplete="new-password"
                    value="${escapeAttr(state.adminPassword)}">
            </div>
            <div id="admin-alert" style="display:none"></div>
        </div>
    `,

    'master-identity': () => `
        <div class="step">
            <h2>This Server</h2>
            <p class="help">
                Give this server a name. Players show it when they search
                the network for a server.
            </p>
            <div class="field">
                <label for="bonjour-name">Display name</label>
                <input type="text" id="bonjour-name" placeholder="Krevon"
                    maxlength="63"
                    value="${escapeAttr(state.bonjourName)}"
                    onchange="state.bonjourName = this.value.trim()">
                <div class="field-hint">ASCII only, max 63 characters.</div>
            </div>
            <details class="advanced">
                <summary>Advanced</summary>
                <div class="field">
                    <label for="server-port">HTTP port</label>
                    <input type="number" id="server-port" min="1024" max="65535"
                        value="${state.serverPort}"
                        onchange="state.serverPort = parseInt(this.value, 10) || 7979; state.portTouched = true">
                    <div class="field-hint">
                        Port the server listens on. Default 7979. Change only
                        if you have a port conflict.
                    </div>
                </div>
                <div class="toggle">
                    <div class="toggle-label">
                        Advertise on local network (Bonjour)
                        <span class="subtitle">Lets your TVs find this server by themselves.</span>
                    </div>
                    <label class="toggle-switch">
                        <input type="checkbox" id="bonjour-enabled"
                            ${state.bonjourEnabled ? 'checked' : ''}
                            onchange="state.bonjourEnabled = this.checked">
                        <span class="toggle-slider"></span>
                    </label>
                </div>
            </details>
            <div id="master-identity-alert" style="display:none"></div>
        </div>
    `,

    library: () => {
        if (!state.scanned && !state.scanFailed && !state.scanning) {
            // Trigger lazy fetch on first paint.
            state.scanning = true;
            scanMediaRoot().catch(() => {}).finally(() => { state.scanning = false; });
        }
        if (state.browsingCat) return folderBrowser();
        const subdirOpts = (selectedPath) => {
            const opts = [`<option value="">— skip / add later —</option>`];
            // A folder chosen with Browse… that isn't one of the media
            // folder's own.
            if (selectedPath && !state.discoveredSubdirs.some(d => d.path === selectedPath)) {
                opts.push(`<option value="${escapeAttr(selectedPath)}" selected>${escapeHtml(selectedPath)}</option>`);
            }
            for (const d of state.discoveredSubdirs) {
                const sel = (selectedPath === d.path) ? ' selected' : '';
                // Suffix the file count when the backend supplied one.
                // Helps the operator confidently pick "tvshows" over
                // "Other Videos" before they realize they mismapped.
                let suffix = '';
                if (typeof d.files === 'number') {
                    if (d.files_capped) {
                        suffix = ` (${d.files.toLocaleString()}+ files)`;
                    } else if (d.files === 0) {
                        suffix = ' (empty)';
                    } else if (d.files === 1) {
                        suffix = ' (1 file)';
                    } else {
                        suffix = ` (${d.files.toLocaleString()} files)`;
                    }
                }
                opts.push(`<option value="${escapeAttr(d.path)}"${sel}>${escapeHtml(d.name)}${escapeHtml(suffix)}</option>`);
            }
            return opts.join('');
        };
        const rows = KNOWN_CATEGORIES.map(cat => {
            const current = state.libraryRoots[cat.key] || '';
            return `
                <div class="field" style="display:grid; grid-template-columns: 8em 1fr; gap:0.6em; align-items:center; margin-bottom:0.6em;">
                    <label for="lib-${cat.key}" style="margin:0;">
                        <div style="font-weight:600;">${escapeHtml(cat.label)}</div>
                        <div style="font-size:0.82em; color:var(--p-text-muted);">${escapeHtml(cat.help)}</div>
                    </label>
                    <div style="display:flex; gap:0.5em; align-items:center;">
                        <select id="lib-${cat.key}" data-library-cat="${escapeAttr(cat.key)}" style="flex:1; min-width:0;">
                            ${subdirOpts(current)}
                        </select>
                        ${isApp() ? `<button type="button" class="btn" onclick="openFolderBrowser('${escapeAttr(cat.key)}')">Browse…</button>` : ''}
                    </div>
                </div>
            `;
        }).join('');
        const scanFailed = state.scanFailed ?
            `<div class="alert info" style="margin-bottom:1em;">
                The folders in <code>${escapeHtml(state.mediaRoot)}</code> didn't
                answer in time (a big folder on a network share can be slow).
                <button type="button" class="btn" style="margin-left:0.5em;" onclick="retryScan()">Look again</button>
                ${isApp() ? 'Or choose each folder with <b>Browse…</b>.' : ''}
            </div>` : '';
        const noRoot = (state.scanned && !state.mediaRootExists && isApp()) ?
            `<div class="alert info" style="margin-bottom:1em;">
                Choose the folder for each kind of media with <b>Browse…</b> —
                any folder on this computer, a second disk, a mapped drive or a
                network share.
            </div>` : (state.scanned && !state.mediaRootExists) ?
            `<div class="alert error" style="margin-bottom:1em;">
                Media library not mounted. The container expects your media at
                <code>${escapeHtml(state.mediaRoot)}</code> (set via the
                <code>KREVON_MEDIA_DIR</code> environment variable in your
                <code>.env</code> file). Edit <code>.env</code>, then run
                <code>docker compose up -d</code> and reload this page.
            </div>` : '';
        const noSubdirs = (state.mediaRootExists && state.discoveredSubdirs.length === 0 && !isApp()) ?
            `<div class="alert info" style="margin-bottom:1em;">
                The media root <code>${escapeHtml(state.mediaRoot)}</code> is
                mounted but empty. You can skip every category here and add
                content later — Krevon will still install successfully.
            </div>` : '';
        return `
            <div class="step">
                <h2>Media Library</h2>
                <p class="help">
                    ${isApp() ? `Choose the folder for each kind of media: one
                    of the folders in <code>${escapeHtml(state.mediaRoot)}</code>,
                    or any folder with <b>Browse…</b>.` : `Map each category to one
                    of the folders found inside your media library at
                    <code>${escapeHtml(state.mediaRoot || '/app/media')}</code>.`}
                    Skip any category you don't have content for — you can add
                    it later in the portal under <b>Library Admin</b>.
                </p>
                ${scanFailed}
                ${noRoot}
                ${noSubdirs}
                <div>${rows}</div>
                <div id="library-alert" style="display:none"></div>
            </div>
        `;
    },

    tmdb: () => `
        <div class="step">
            <h2>TMDB API Key <span style="font-weight:400; color:var(--p-text-muted); font-size:0.7em;">(optional)</span></h2>
            <p class="help">
                Krevon uses <a href="https://www.themoviedb.org/" target="_blank" rel="noopener">The Movie Database</a>
                to fetch posters, episode titles, and overviews for your TV
                shows and movies. If you have a free TMDB API key, paste it
                here. You can also add it later in the portal under
                <b>Server → API Keys</b>.
            </p>
            <div class="field">
                <label for="tmdb-key">API key</label>
                <input type="text" id="tmdb-key" autocomplete="off" spellcheck="false"
                    placeholder="leave blank to skip"
                    value="${escapeAttr(state.tmdbKey)}"
                    onchange="state.tmdbKey = this.value.trim()">
                <div class="field-hint">
                    Get one free at
                    <a href="https://www.themoviedb.org/settings/api" target="_blank" rel="noopener">themoviedb.org/settings/api</a>.
                    Stored readable only by the server's own account, in <code>runtime/secrets.json</code>.
                </div>
            </div>
            <div id="tmdb-alert" style="display:none"></div>
        </div>
    `,

    igdb: () => `
        <div class="step">
            <h2>IGDB Credentials <span style="font-weight:400; color:var(--p-text-muted); font-size:0.7em;">(optional)</span></h2>
            <p class="help">
                Used to enrich your <b>Games</b> rentals with cover art,
                release year, and platform metadata. IGDB requires a free
                <a href="https://dev.twitch.tv/console/apps" target="_blank" rel="noopener">Twitch developer app</a>
                — register one to get a Client ID + Client Secret. Skip if
                you're not using Game Rentals; you can add credentials
                later in the portal under <b>Server → API Keys</b>.
            </p>
            <div class="field">
                <label for="igdb-client-id">Client ID</label>
                <input type="text" id="igdb-client-id" autocomplete="off" spellcheck="false"
                    placeholder="leave blank to skip"
                    value="${escapeAttr(state.igdbClientId)}"
                    onchange="state.igdbClientId = this.value.trim()">
            </div>
            <div class="field">
                <label for="igdb-client-secret">Client Secret</label>
                <input type="text" id="igdb-client-secret" autocomplete="off" spellcheck="false"
                    placeholder="leave blank to skip"
                    value="${escapeAttr(state.igdbClientSecret)}"
                    onchange="state.igdbClientSecret = this.value.trim()">
                <div class="field-hint">
                    Both values are required together. Stored readable only by the server's own account, in
                    <code>runtime/secrets.json</code>.
                </div>
            </div>
            <div id="igdb-alert" style="display:none"></div>
        </div>
    `,

    'adult-pin': () => `
        <div class="step">
            <h2>Adult PIN</h2>
            <p class="help">
                You mapped an <b>Adult</b> library root. Channels playing
                from that folder will be locked behind a 4-digit PIN — set
                it now. You can change it later in the portal under
                <b>Curation → Adult</b>.
            </p>
            <div class="field">
                <label for="adult-pin-input">PIN (4 digits)</label>
                <input type="text" id="adult-pin-input" inputmode="numeric"
                    autocomplete="off" maxlength="4" pattern="[0-9]{4}"
                    style="letter-spacing:0.4em; font-family:monospace; font-size:1.4em; max-width:8em;"
                    value="${escapeAttr(state.adultPin)}"
                    onchange="state.adultPin = this.value.trim()">
                <div class="field-hint">
                    Required because you mapped adult content. To skip
                    PIN-gating entirely, go back and unmap the Adult row
                    on the Media Library step.
                </div>
            </div>
            <div id="adult-pin-alert" style="display:none"></div>
        </div>
    `,

    // The server's zone is the TZ environment variable, not a setting
    // this page can save: the old Time Zone step stored a choice
    // nothing read. This step shows what the server's clock says and,
    // when it differs from this device's, the line to put in .env.
    clock: () => {
        const c = state.serverClock;
        if (!c) {
            return `
                <div class="step">
                    <h2>Server Clock</h2>
                    <p class="help">
                        Schedules run on the server's clock. Its time zone is
                        the <code>TZ</code> line in your <code>.env</code>
                        file (for example <code>TZ=America/Chicago</code>);
                        without one the server runs on UTC.
                    </p>
                </div>
            `;
        }
        const fmt = (offsetMinutes) => new Date(Date.now() + offsetMinutes * 60000)
            .toLocaleString(undefined, { timeZone: 'UTC', weekday: 'long', hour: 'numeric', minute: '2-digit' });
        const hereOffset = -new Date().getTimezoneOffset();
        let hereZone = '';
        try { hereZone = Intl.DateTimeFormat().resolvedOptions().timeZone || ''; } catch (_) {}
        const same = hereOffset === c.utc_offset_minutes;
        const appVerdict = same ? `
                    <div class="alert success" style="display:block">
                        That matches this device. Nothing to change.
                    </div>` : `
                    <div class="alert info" style="display:block">
                        This device says <b>${escapeHtml(fmt(hereOffset))}</b>${hereZone ? ` (${escapeHtml(hereZone)})` : ''}.
                        The server keeps its computer's own time: if it should
                        be the same, change the time zone in that computer's
                        ${state.install === 'mac-app' ? 'System Settings' : 'Windows Settings'}
                        (Date &amp; Time) and restart Krevon Server.
                    </div>`;
        const verdict = isApp() ? appVerdict : c.unknown_zone ? `
                    <div class="alert info" style="display:block">
                        <code>TZ=${escapeHtml(c.unknown_zone)}</code> in your
                        <code>.env</code> file is not a time zone this server
                        knows, so it runs on UTC. Set
                        <code>TZ=${escapeHtml(hereZone || 'Your/Zone')}</code>
                        instead and run <code>docker compose up -d</code>.
                    </div>` : same ? `
                    <div class="alert success" style="display:block">
                        That matches this device. Nothing to change.
                    </div>` : `
                    <div class="alert info" style="display:block">
                        This device says <b>${escapeHtml(fmt(hereOffset))}</b>${hereZone ? ` (${escapeHtml(hereZone)})` : ''}.
                        If the server should keep the same time, set
                        <code>TZ=${escapeHtml(hereZone || 'Your/Zone')}</code>
                        in your <code>.env</code> file and run
                        <code>docker compose up -d</code>. You can do that
                        now and reload this page, or after setup — schedules
                        built before the change will be off by the difference.
                    </div>`;
        return `
            <div class="step">
                <h2>Server Clock</h2>
                <p class="help">
                    Schedules run on the server's clock, so it should show
                    the time where your TVs are.
                </p>
                <table class="review-table">
                    <tr><td>Server time</td><td>${escapeHtml(fmt(c.utc_offset_minutes))}</td></tr>
                    <tr><td>Server time zone</td><td>${escapeHtml(c.zone)}</td></tr>
                </table>
                ${verdict}
            </div>
        `;
    },

    options: () => `
        <div class="step">
            <h2>Options</h2>
            <p class="help">Defaults are fine for most installs.</p>

            <div class="toggle">
                <div class="toggle-label">
                    Advertise on local network (Bonjour)
                    <span class="subtitle">Lets other devices discover this player automatically.</span>
                </div>
                <label class="toggle-switch">
                    <input type="checkbox" id="bonjour-enabled"
                        ${state.bonjourEnabled ? 'checked' : ''}
                        onchange="state.bonjourEnabled = this.checked">
                    <span class="toggle-slider"></span>
                </label>
            </div>

            <details class="advanced">
                <summary>Advanced</summary>
                <div class="field">
                    <label for="server-port">HTTP port</label>
                    <input type="number" id="server-port" min="1024" max="65535"
                        value="${state.serverPort}"
                        onchange="state.serverPort = parseInt(this.value, 10) || 7979; state.portTouched = true">
                    <div class="field-hint">
                        Port this player's own web page and remote-control
                        API listen on. Default 7979. Change only if you need
                        to avoid a conflict.
                    </div>
                </div>
            </details>
        </div>
    `,

    review: () => {
        if (state.mode === 'master') {
            const libRows = KNOWN_CATEGORIES.map(cat => {
                const path = state.libraryRoots[cat.key] || '';
                const display = path ? path : '<em style="color:var(--p-text-muted)">— skip —</em>';
                return `<tr><td>${escapeHtml(cat.label)}</td><td>${path ? escapeHtml(path) : display}</td></tr>`;
            }).join('');
            const tmdbRow = state.tmdbKey
                ? `<tr><td>TMDB key</td><td>${'•'.repeat(8)} (${state.tmdbKey.length} chars)</td></tr>`
                : `<tr><td>TMDB key</td><td><em style="color:var(--p-text-muted)">— skip —</em></td></tr>`;
            const igdbRow = (state.igdbClientId && state.igdbClientSecret)
                ? `<tr><td>IGDB credentials</td><td>${'•'.repeat(8)} / ${'•'.repeat(8)}</td></tr>`
                : `<tr><td>IGDB credentials</td><td><em style="color:var(--p-text-muted)">— skip —</em></td></tr>`;
            const adultRow = state.libraryRoots.adult
                ? `<tr><td>Adult PIN</td><td>${state.adultPin ? '••••' : '<em style="color:var(--p-text-muted)">— not set —</em>'}</td></tr>`
                : '';
            return `
                <div class="step">
                    <h2>Review</h2>
                    <p class="help">
                        Confirm everything looks right. The server will save
                        and restart into normal mode. Anything you skipped
                        can be added later in the portal.
                    </p>
                    <table class="review-table">
                        <tr><td>Mode</td><td>Server</td></tr>
                        <tr><td>Display name</td><td>${escapeHtml(state.bonjourName)}</td></tr>
                        <tr><td>Admin account</td><td>${state.adminExists ? '<em style="color:var(--p-text-muted)">— already exists —</em>' : escapeHtml(state.adminUsername)}</td></tr>
                        <tr><td>HTTP port</td><td>${state.serverPort}</td></tr>
                        <tr><td>Bonjour</td><td>${state.bonjourEnabled ? 'Enabled' : 'Disabled'}</td></tr>
                        <tr><td>Server time zone</td><td>${escapeHtml(state.serverClock ? state.serverClock.zone : (isApp() ? "the computer's time zone" : 'set by TZ in .env'))}</td></tr>
                        ${tmdbRow}
                        ${igdbRow}
                        ${adultRow}
                    </table>
                    <h3 style="margin-top:1.2em;">Library Roots</h3>
                    <table class="review-table">
                        ${libRows}
                    </table>
                    <div id="submit-alert" style="display:none"></div>
                    <div id="post-submit" style="display:none; margin-top:1em;"></div>
                </div>
            `;
        }
        return `
            <div class="step">
                <h2>Review</h2>
                <p class="help">
                    Confirm everything looks right. The player will save the
                    configuration and restart into normal mode.
                </p>
                <table class="review-table">
                    <tr><td>Mode</td><td>Player</td></tr>
                    <tr><td>Server URL</td><td>${escapeHtml(state.masterURL)}</td></tr>
                    <tr><td>Display name</td><td>${escapeHtml(state.bonjourName)}</td></tr>
                    <tr><td>Bonjour</td><td>${state.bonjourEnabled ? 'Enabled' : 'Disabled'}</td></tr>
                    <tr><td>HTTP port</td><td>${state.serverPort}</td></tr>
                </table>
                <div id="submit-alert" style="display:none"></div>
                <div id="post-submit" style="display:none; margin-top:1em;"></div>
            </div>
        `;
    },
};

// ----- Bonjour discovery (player flow) -------------------------------

async function discoverMasters() {
    const btn = document.getElementById('browse-btn');
    const list = document.getElementById('discovered');
    btn.disabled = true;
    btn.textContent = 'Browsing…';
    list.innerHTML = '<div class="discovered-item" style="opacity:0.7">Looking for Krevon servers on the network…</div>';
    try {
        const resp = await fetch('/system/setup/discover', { signal: timeoutSignal(8000) });
        if (!resp.ok) {
            list.innerHTML = `<div class="alert error">Discovery failed (HTTP ${resp.status})</div>`;
            return;
        }
        const data = await resp.json();
        const masters = data.masters || [];
        if (masters.length === 0) {
            list.innerHTML = `<div class="discovered-item" style="opacity:0.7">No servers found. Make sure your server is on the same LAN, or paste its URL above.</div>`;
            return;
        }
        list.innerHTML = masters.map(m => `
            <div class="discovered-item">
                <div>
                    <div style="font-weight:600">${escapeHtml(m.name)}</div>
                    <div style="font-size:12px;color:var(--p-text-muted)">${escapeHtml(m.url)}</div>
                </div>
                <button type="button" class="btn primary use-btn" onclick="useDiscoveredMaster('${escapeAttr(m.url)}')">Use</button>
            </div>
        `).join('');
    } catch (e) {
        list.innerHTML = `<div class="alert error">Discovery error: ${escapeHtml(e.message || String(e))}</div>`;
    } finally {
        btn.disabled = false;
        btn.textContent = 'Browse';
    }
}

function useDiscoveredMaster(url) {
    state.masterURL = url;
    const input = document.getElementById('master-url');
    if (input) input.value = url;
    const alert = document.getElementById('master-alert');
    if (alert) alert.style.display = 'none';
}

// ----- Submission -----------------------------------------------------

async function submitSetup() {
    const next = document.getElementById('next-btn');
    next.disabled = true;
    next.textContent = 'Saving…';
    showAlert('submit-alert', 'info',
        state.mode === 'master'
            ? 'Writing configuration and restarting server…'
            : 'Writing configuration and restarting player…');

    let payload;
    if (state.mode === 'master') {
        payload = {
            mode: 'master',
            bonjourName: state.bonjourName,
            bonjourEnabled: state.bonjourEnabled,
            serverPort: state.serverPort,
            libraryRoots: state.libraryRoots,
        };
        if (!state.adminExists) {
            payload.adminUsername = state.adminUsername;
            payload.adminPassword = state.adminPassword;
        }
        if (state.tmdbKey) payload.tmdbKey = state.tmdbKey;
        if (state.igdbClientId && state.igdbClientSecret) {
            payload.igdbClientId = state.igdbClientId;
            payload.igdbClientSecret = state.igdbClientSecret;
        }
        if (state.libraryRoots.adult && state.adultPin) {
            payload.adultPin = state.adultPin;
        }
    } else {
        payload = {
            mode: 'player',
            masterURL: state.masterURL,
            bonjourName: state.bonjourName,
            bonjourEnabled: state.bonjourEnabled,
            serverPort: state.serverPort,
        };
    }

    try {
        const headers = { 'Content-Type': 'application/json' };
        if (state.setupToken) {
            headers['X-Krevon-Setup-Token'] = state.setupToken;
        }
        const resp = await fetch('/system/setup/save', {
            method: 'POST',
            headers,
            body: JSON.stringify(payload),
        });
        if (!resp.ok) {
            const err = await resp.json().catch(() => ({}));
            // 403 with a token-related detail → prompt for the
            // setup token inline. A TV asks for one from other devices (it
            // shows it, and its QR link carries it), and so do the Mac and
            // Windows server apps (it is in the server's log); this covers
            // opening the page by typing the URL instead.
            const isTokenErr = resp.status === 403 &&
                /token/i.test(err.detail || '');
            if (isTokenErr) {
                const where = state.mode === 'master'
                    ? 'It is the 6-digit number in the server\'s log. Or finish ' +
                      'setup on the server computer itself, where none is needed.'
                    : 'It is the 6-digit number on the TV\'s setup screen ' +
                      '(also in the player\'s log).';
                const entered = window.prompt(
                    'Setup token required.\n\n' + where + '\n\n' +
                    'Enter the 6-digit token:',
                    state.setupToken || ''
                );
                if (entered && entered.trim()) {
                    state.setupToken = entered.trim();
                    next.disabled = false;
                    next.textContent = 'Finish Setup';
                    // Retry by re-invoking submit; user clicks Finish again
                    // OR we auto-retry. Auto-retry feels less surprising:
                    setTimeout(() => submitSetup(), 50);
                    return;
                }
            }
            showAlert('submit-alert', 'error', `Setup failed: ${err.detail || resp.statusText}`);
            next.disabled = false;
            next.textContent = 'Finish Setup';
            return;
        }
        onSubmitAccepted();
    } catch (e) {
        // The box kills its own process after a successful save so the
        // supervisor can relaunch in normal mode. The resulting TCP RST
        // surfaces as a `TypeError: Failed to fetch` (or "Load failed"
        // / "NetworkError") in the browser. Treat those connection-
        // reset errors as success.
        const msg = String(e && (e.message || e.name) || e);
        const looksLikeConnectionReset =
            (e && e.name === 'TypeError') ||
            /failed to fetch|load failed|networkerror/i.test(msg);
        if (looksLikeConnectionReset) {
            onSubmitAccepted();
        } else {
            showAlert('submit-alert', 'error', `Setup failed: ${msg}`);
            next.disabled = false;
            next.textContent = 'Finish Setup';
        }
    }
}

// ----- Post-submit progress flow -------------------------------------
//
// Master mode: container restarts (~3-8s on a Synology), then comes
// back up indexing the library. We poll /system/health until 200,
// then switch to polling /library/rebuild/status to render live
// scan progress. Once the scan reports state=done (or no scan
// triggered), we offer an "Open admin portal" CTA.
//
// Player mode: just a "you're done" banner — players don't index.

function onSubmitAccepted() {
    const next = document.getElementById('next-btn');
    const back = document.getElementById('back-btn');
    if (next) next.style.display = 'none';
    if (back) back.style.display = 'none';
    const submitAlert = document.getElementById('submit-alert');
    if (submitAlert) submitAlert.style.display = 'none';
    const post = document.getElementById('post-submit');
    if (!post) {
        // Player mode — no post-submit container in the DOM. Use the
        // existing alert area to confirm.
        showAlert('submit-alert', 'success', 'Setup saved — player restarted. You can close this tab.');
        return;
    }
    if (state.mode !== 'master') {
        post.innerHTML = `<div class="alert success">Setup saved — player restarted. You can close this tab.</div>`;
        post.style.display = 'block';
        return;
    }
    // Master path: restart-watch + scan progress.
    post.style.display = 'block';
    post.innerHTML = renderProgressPanel({phase: 'waiting-restart'});
    waitForServerThenPollScan().catch(err => {
        post.innerHTML = renderProgressPanel({
            phase: 'error',
            errorMsg: String(err && err.message || err || 'unknown error'),
        });
    });
}

// Where the server answers once it has restarted. The wizard can change
// the HTTP port, and the restarted server listens on the new one — the
// page used to keep asking the old port, report "did not come back
// online", and link to an address nothing answered on.
function portalOrigin() {
    const here = window.location;
    const herePort = here.port || (here.protocol === 'https:' ? '443' : '80');
    if (state.mode !== 'master' || String(state.serverPort) === herePort) return here.origin;
    if (state.serverPort === state.initialServerPort) return here.origin;
    return `${here.protocol}//${here.hostname}:${state.serverPort}`;
}

async function waitForServerThenPollScan() {
    const post = document.getElementById('post-submit');
    const origin = portalOrigin();
    // On a new port the server is another origin to this page: all it
    // can learn is whether it answers (an opaque response), which is
    // enough to hand over to the portal there.
    const moved = origin !== window.location.origin;
    // Phase 1: poll /system/health until we get a 200. Up to 60s.
    // (Container restart on a Synology runs 3-8s typical; the cap is
    // generous so a slow box doesn't trip us into "error".)
    const deadline = Date.now() + 60_000;
    let firstFailureSeen = false;
    let healthOk = false;
    while (Date.now() < deadline) {
        try {
            const r = await fetch(`${origin}/system/health`, {
                signal: timeoutSignal(2000), cache: 'no-store',
                mode: moved ? 'no-cors' : 'same-origin',
            });
            if (r.ok || (moved && r.type === 'opaque')) { healthOk = true; break; }
        } catch (_) {
            // Connection refused while the container restarts is
            // normal; keep waiting. Track that we saw at least one
            // failure so the "still online" path doesn't lie if the
            // container never actually went down.
            firstFailureSeen = true;
        }
        await new Promise(res => setTimeout(res, 1000));
    }
    if (!healthOk) {
        throw new Error(isApp() ? 'Server did not come back online within 60s. Check Show Log in the Krevon Server menu, then reload.' : 'Server did not come back online within 60s. Check `docker logs` and reload.');
    }
    if (moved) {
        post.innerHTML = renderProgressPanel({phase: 'moved'});
        return;
    }
    // Phase 2: poll scan progress. The library_agent fires an
    // initial empty-library scan on boot (when setup_complete=true),
    // so we expect state to flip to "running" within a few seconds
    // of health being green. Allow 30s for the scan to start before
    // declaring "no scan triggered" (and offering the portal CTA).
    post.innerHTML = renderProgressPanel({phase: 'starting-scan'});
    const scanDeadline = Date.now() + 30_000;
    let sawRunning = false;
    while (Date.now() < scanDeadline) {
        const snap = await fetchScanStatus();
        if (snap && snap.state === 'running') { sawRunning = true; break; }
        if (snap && snap.state === 'done' && snap.finished_at) { sawRunning = true; break; }
        await new Promise(res => setTimeout(res, 1000));
    }
    if (!sawRunning) {
        // No scan ever fired — could be a pure config-only install
        // with empty roots. Offer the portal CTA.
        post.innerHTML = renderProgressPanel({phase: 'no-scan'});
        return;
    }
    // Phase 3: live progress. Poll every 1.5s until done/error.
    while (true) {
        const snap = await fetchScanStatus();
        if (!snap) {
            await new Promise(res => setTimeout(res, 1500));
            continue;
        }
        post.innerHTML = renderProgressPanel({phase: 'scanning', snap});
        if (snap.state === 'done' || snap.state === 'error') break;
        await new Promise(res => setTimeout(res, 1500));
    }
    const final = await fetchScanStatus();
    post.innerHTML = renderProgressPanel({
        phase: (final && final.state === 'error') ? 'error' : 'done',
        snap: final,
        errorMsg: final && final.error || '',
    });
}

async function fetchScanStatus() {
    try {
        const r = await fetch('/library/rebuild/status', { signal: timeoutSignal(3000), cache: 'no-store' });
        if (!r.ok) return null;
        return await r.json();
    } catch (_) {
        return null;
    }
}

// Render the post-submit panel. One function rather than four
// because the phases share most of the layout (header + body +
// optional CTA) — switching on phase keeps the visual rhythm.
function renderProgressPanel({phase, snap, errorMsg}) {
    const portalLink = `${portalOrigin()}/`;
    const cta = `<a href="${portalLink}" class="btn primary" style="margin-top:1em; display:inline-block;">Open admin portal →</a>`;
    if (phase === 'waiting-restart') {
        return `
            <div class="alert info" style="margin:0;">
                <div style="font-weight:600; margin-bottom:0.4em;">Restarting server…</div>
                <div style="font-size:0.92em;">
                    Saved your configuration. Waiting for the ${isApp() ? 'server' : 'container'} to come back online —
                    usually under 10 seconds.
                </div>
                <div class="spinner-line" style="margin-top:0.6em;">${spinnerDots()}</div>
            </div>
        `;
    }
    if (phase === 'starting-scan') {
        return `
            <div class="alert info" style="margin:0;">
                <div style="font-weight:600; margin-bottom:0.4em;">Server back online ✓</div>
                <div style="font-size:0.92em;">Waiting for the library scan to start…</div>
                <div class="spinner-line" style="margin-top:0.6em;">${spinnerDots()}</div>
            </div>
        `;
    }
    if (phase === 'scanning') {
        // Row + last-file rendering shared with library.html via
        // /static/progress_panel.js. Wizard keeps its own .alert info
        // chrome (the welcoming first-run look) — the shared helper
        // is just for the per-category table + last-file footer so
        // both pages stay in sync if scanner counters evolve.
        const labelMap = {};
        for (const cat of KNOWN_CATEGORIES) labelMap[cat.key] = cat.label;
        const rendered = (window.KrevonProgressPanel && window.KrevonProgressPanel.renderScanRows)
            ? window.KrevonProgressPanel.renderScanRows(snap, labelMap)
            : null;
        const total = (snap && snap.total_files) || 0;
        const lastFileHtml = rendered
            ? rendered.lastFileHtml.replace(
                'class="progress-panel-current-file"',
                'style="font-size:0.78em; color:var(--p-text-muted); font-family:monospace; white-space:nowrap; overflow:hidden; text-overflow:ellipsis;"'
              )
            : '';
        const rowsHtml = rendered ? rendered.rowsHtml : '';
        return `
            <div class="alert info" style="margin:0;">
                <div style="font-weight:600; margin-bottom:0.5em;">
                    Indexing your library…
                    <span style="color:var(--p-text-muted); font-weight:400;">
                        (${total.toLocaleString()} files so far)
                    </span>
                </div>
                <div style="width:100%; font-size:0.92em; margin-bottom:0.5em;">${rowsHtml}</div>
                ${lastFileHtml}
                <div class="spinner-line" style="margin-top:0.4em;">${spinnerDots()}</div>
                <div style="margin-top:0.8em; padding-top:0.6em; border-top:1px solid var(--p-border); font-size:0.85em; color:var(--p-text-muted);">
                    <strong>Please keep this page open</strong> until indexing finishes —
                    the server isn't fully ready until then. Schedules, station pages,
                    and the on-TV guide all depend on this scan completing.
                </div>
            </div>
        `;
    }
    if (phase === 'done') {
        const sum = snap?.summary || {};
        const totalEntries = sum.total_entries ?? snap?.total_files ?? 0;
        const added = sum.added ?? '';
        const tvEnr = (sum.tv_enrichment || {});
        const enrLine = tvEnr.enriched
            ? `<div style="font-size:0.88em; color:var(--p-text-muted); margin-top:0.2em;">+ ${tvEnr.enriched} TV episodes enriched from TMDB</div>`
            : '';
        return `
            <div class="alert success" style="margin:0;">
                <div style="font-weight:600; margin-bottom:0.4em;">Library indexed ✓</div>
                <div>${totalEntries.toLocaleString()} entries indexed${added !== '' ? ` (${added.toLocaleString()} new)` : ''}.</div>
                ${enrLine}
                <div style="margin-top:0.6em;">${cta}</div>
            </div>
        `;
    }
    if (phase === 'moved') {
        return `
            <div class="alert success" style="margin:0;">
                <div style="font-weight:600; margin-bottom:0.4em;">Setup complete ✓</div>
                <div>
                    The server restarted on port ${escapeHtml(state.serverPort)}, so its address is now
                    <code>${escapeHtml(portalLink)}</code>. It indexes your library in the
                    background; <b>Library Admin</b> in the portal shows the progress.
                </div>
                <div style="margin-top:0.6em;">${cta}</div>
            </div>
        `;
    }
    if (phase === 'no-scan') {
        return `
            <div class="alert success" style="margin:0;">
                <div style="font-weight:600; margin-bottom:0.4em;">Setup complete ✓</div>
                <div>Server restarted into normal mode. No library scan was triggered (no media mapped, or the scheduled scan hasn't started yet).</div>
                <div style="margin-top:0.6em;">${cta}</div>
            </div>
        `;
    }
    if (phase === 'error') {
        return `
            <div class="alert error" style="margin:0;">
                <div style="font-weight:600; margin-bottom:0.4em;">Setup saved — but progress check failed</div>
                <div style="font-size:0.92em;">
                    The server is configured, but we couldn't track the post-restart status:
                    <br><code style="font-size:0.85em;">${escapeHtml(errorMsg || 'unknown')}</code>
                </div>
                <div style="margin-top:0.6em;">${cta}</div>
            </div>
        `;
    }
    return '';
}

// Cheap CSS-free spinner — three dots that step every 500ms via
// <style> animations injected once. Keeping it inline avoids a
// portal.css edit just for the wizard.
function spinnerDots() {
    if (!document.getElementById('krevon-spinner-style')) {
        const s = document.createElement('style');
        s.id = 'krevon-spinner-style';
        s.textContent = `
            .spinner-line { font-family:monospace; opacity:0.7; }
            .spinner-line .d { display:inline-block; width:0.7em; opacity:0; animation: krevdot 1.4s infinite; }
            .spinner-line .d:nth-child(2) { animation-delay: 0.2s; }
            .spinner-line .d:nth-child(3) { animation-delay: 0.4s; }
            @keyframes krevdot { 0%,80%,100% { opacity:0; } 40% { opacity:1; } }
        `;
        document.head.appendChild(s);
    }
    return `<span class="d">●</span><span class="d">●</span><span class="d">●</span>`;
}

// ----- Utilities ------------------------------------------------------

function escapeHtml(s) {
    return String(s ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}
const escapeAttr = escapeHtml;

// ----- Init -----------------------------------------------------------

(async () => {
    await bootstrapStatus();
    maybeAutoPickMode();
    renderStep();
})();


// ----- Choosing a folder anywhere (the Mac and Windows server apps) -----

function onLibraryStep() {
    return currentFlow()[state.currentStep] === 'library';
}

function refreshLibraryStep() {
    if (onLibraryStep()) {
        captureLibrarySelections();
        renderStep();
    }
}

function captureLibrarySelections() {
    document.querySelectorAll('select[data-library-cat]').forEach(sel => {
        state.libraryRoots[sel.dataset.libraryCat] = sel.value || '';
    });
}

function retryScan() {
    state.scanFailed = false;
    state.scanned = false;
    refreshLibraryStep();
}

async function browseTo(path) {
    state.browseError = '';
    try {
        const r = await fetch('/system/setup/browse?path=' + encodeURIComponent(path || ''),
                              { signal: timeoutSignal(20000) });
        const body = await r.json().catch(() => ({}));
        if (!r.ok) {
            state.browseError = body.detail || `Couldn't open that folder (${r.status})`;
        } else {
            state.browse = body;
        }
    } catch (_) {
        state.browseError = "That folder didn't answer in time.";
    }
    renderStep();
}

function openFolderBrowser(cat) {
    captureLibrarySelections();
    state.browsingCat = cat;
    state.browse = null;
    const current = state.libraryRoots[cat] || '';
    browseTo(current);
    renderStep();
}

function closeFolderBrowser(useIt) {
    if (useIt && state.browse && state.browse.path) {
        state.libraryRoots[state.browsingCat] = state.browse.path;
    }
    state.browsingCat = null;
    state.browse = null;
    renderStep();
}

function folderBrowser() {
    const cat = KNOWN_CATEGORIES.find(c => c.key === state.browsingCat) || { label: '' };
    const b = state.browse;
    const list = !b ? `<p class="help">Looking…</p>` : `
        <div style="max-height:22em; overflow:auto; border:1px solid var(--p-border, #456); border-radius:6px;">
            ${b.parent !== null ? `<div class="folder-row" style="padding:0.45em 0.8em; cursor:pointer;"
                onclick="browseTo(${escapeAttr(JSON.stringify(b.parent || ''))})">⬆ ${b.parent ? 'Up' : 'Places'}</div>` : ''}
            ${b.folders.map(f => `<div class="folder-row" style="padding:0.45em 0.8em; cursor:pointer;"
                onclick="browseTo(${escapeAttr(JSON.stringify(f.path))})">📁 ${escapeHtml(f.name)}</div>`).join('')
              || '<div style="padding:0.45em 0.8em; color:var(--p-text-muted);">No folders in here.</div>'}
        </div>`;
    return `
        <div class="step">
            <h2>Choose the ${escapeHtml(cat.label)} folder</h2>
            <p class="help">
                ${b && b.path ? `<code>${escapeHtml(b.path)}</code>` : 'Pick a place to start.'}
            </p>
            ${state.browseError ? `<div class="alert error" style="display:block; margin-bottom:0.8em;">${escapeHtml(state.browseError)}</div>` : ''}
            <div class="field" style="display:flex; gap:0.5em;">
                <input type="text" id="browse-path" placeholder="${state.install === 'windows-app' ? '\\\\server\\share\\TV Shows or Z:\\TV Shows' : '/Volumes/Media/TV Shows'}"
                    style="flex:1;" onkeydown="if (event.key === 'Enter') browseTo(this.value)">
                <button type="button" class="btn" onclick="browseTo(document.getElementById('browse-path').value)">Go</button>
            </div>
            ${list}
            <div style="display:flex; gap:0.6em; margin-top:1em;">
                <button type="button" class="btn primary" ${b && b.path ? '' : 'disabled'} onclick="closeFolderBrowser(true)">Use this folder</button>
                <button type="button" class="btn" onclick="closeFolderBrowser(false)">Cancel</button>
            </div>
        </div>
    `;
}

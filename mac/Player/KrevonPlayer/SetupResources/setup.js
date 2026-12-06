// Krevon First-Run Setup wizard.
//
// Self-contained step-through: collects everything needed for
// main_config.json (Linux) or settings.json (Mac), validates the
// master URL by hitting /system/health on it, and POSTs the final
// payload to /system/setup/save (the player's setup endpoint —
// Phase 4 builds the actual handler).
//
// Same page is served by:
//   * Master (so a future headless-master install flow can use it)
//   * Linux Qt player when in setup mode
//   * Mac player when in setup mode (via Server.swift)
//
// Each player's /system/setup/save handler is responsible for
// translating this generic payload into its native config shape.

const STEPS = [
    { id: 'welcome',  title: 'Welcome' },
    { id: 'master',   title: 'Server' },
    { id: 'identity', title: 'This Player' },
    { id: 'options',  title: 'Options' },
    { id: 'review',   title: 'Review' },
];

const state = {
    currentStep: 0,
    masterURL: '',
    masterValidated: false,
    bonjourName: '',
    bonjourEnabled: true,
    kioskMode: true,
    serverPort: 7979,
    setupToken: '',  // Phase 3 will set this from URL ?token=
};

// Pull setup token from query string if present (Linux setup-mode
// hands one out via the QML wizard). Mac doesn't need it.
const urlParams = new URLSearchParams(window.location.search);
if (urlParams.get('token')) {
    state.setupToken = urlParams.get('token');
}

// AbortSignal.timeout() shipped in Safari 16, Firefox 100, Chrome 103.
// Older WebKit / older Qt WebEngine throw TypeError when we try to use
// it. Polyfill via AbortController + setTimeout so the wizard doesn't
// silently fail master-URL validation on older engines.
function timeoutSignal(ms) {
    if (typeof AbortSignal !== 'undefined' && typeof AbortSignal.timeout === 'function') {
        return AbortSignal.timeout(ms);
    }
    const ac = new AbortController();
    setTimeout(() => ac.abort(new DOMException('Timeout', 'TimeoutError')), ms);
    return ac.signal;
}

// Default the bonjour name to the URL host (so the user has a
// reasonable starting point and can edit if they want).
function defaultBonjourName() {
    try {
        const u = new URL(window.location.href);
        return u.hostname.split('.')[0] || 'Krevon Player';
    } catch { return 'Krevon Player'; }
}
state.bonjourName = defaultBonjourName();

// ----- Step rendering -------------------------------------------------

function renderStepIndicator() {
    const el = document.getElementById('step-indicator');
    el.innerHTML = STEPS.map((_, i) => {
        let cls = 'step-dot';
        if (i < state.currentStep) cls += ' done';
        else if (i === state.currentStep) cls += ' active';
        return `<div class="${cls}"></div>`;
    }).join('');
}

function renderStep() {
    const step = STEPS[state.currentStep];
    const container = document.getElementById('step-container');
    container.innerHTML = STEP_RENDERERS[step.id]();
    renderStepIndicator();
    updateActions();
    // Focus first input if any (helps keyboard-only users).
    const firstInput = container.querySelector('input, select');
    if (firstInput) firstInput.focus();
}

function updateActions() {
    const back = document.getElementById('back-btn');
    const next = document.getElementById('next-btn');
    back.style.visibility = state.currentStep === 0 ? 'hidden' : 'visible';
    if (state.currentStep === STEPS.length - 1) {
        next.textContent = 'Finish Setup';
    } else if (state.currentStep === 0) {
        next.textContent = 'Get Started';
    } else {
        next.textContent = 'Next';
    }
}

function prevStep() {
    if (state.currentStep > 0) {
        state.currentStep -= 1;
        renderStep();
    }
}

async function nextStep() {
    const step = STEPS[state.currentStep];
    if (!await validateStep(step.id)) return;
    if (state.currentStep === STEPS.length - 1) {
        await submitSetup();
        return;
    }
    state.currentStep += 1;
    renderStep();
}

async function validateStep(id) {
    if (id === 'master') {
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
        // Validate by hitting /system/health.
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
    if (id === 'identity') {
        const name = document.getElementById('bonjour-name').value.trim();
        if (!name) {
            showAlert('identity-alert', 'error', 'Display name is required.');
            return false;
        }
        if (!/^[\x20-\x7e]+$/.test(name) || name.length > 63) {
            showAlert('identity-alert', 'error', 'Use ASCII characters only, max 63 chars.');
            return false;
        }
        state.bonjourName = name;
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

// ----- Step renderers -------------------------------------------------

const STEP_RENDERERS = {
    welcome: () => `
        <div class="step">
            <h2>Welcome to Krevon</h2>
            <p class="help">
                This short setup tells the player how to find your Krevon server,
                how to access your media library, and a few preferences. Takes
                about a minute.
            </p>
            <p class="help">
                You can change any of this later from the Settings page.
            </p>
        </div>
    `,

    master: () => `
        <div class="step">
            <h2>Server</h2>
            <p class="help">
                The Krevon server that owns the catalog, schedule, and
                PPV ledger. Click <b>Browse</b> to find one on your network, or
                paste its URL manually.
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
                <div class="field-hint">Will be validated against /system/health before continuing.</div>
            </div>
            <div id="discovered" class="discovered-list"></div>
            <div id="master-alert" style="display:none"></div>
        </div>
    `,

    identity: () => `
        <div class="step">
            <h2>This Player</h2>
            <p class="help">
                Give this player a name so it's easy to find on the network and
                in the Studio admin app.
            </p>
            <div class="field">
                <label for="bonjour-name">Display name</label>
                <input type="text" id="bonjour-name" placeholder="Living Room"
                    maxlength="63"
                    value="${escapeAttr(state.bonjourName)}"
                    onchange="state.bonjourName = this.value.trim()">
                <div class="field-hint">Shown in iOS Remote, Studio's discovery list, and Bonjour broadcasts.</div>
            </div>
            <div id="identity-alert" style="display:none"></div>
        </div>
    `,

    // Media Library step retired 2026-04-29 along with NFS-mode.
    // Media now always streams from master via HTTP — no user choice.

    options: () => `
        <div class="step">
            <h2>Options</h2>
            <p class="help">Defaults are fine for most installs.</p>

            <div class="toggle">
                <div class="toggle-label">
                    Advertise on local network (Bonjour)
                    <span class="subtitle">Lets other devices discover this player automatically.</span>
                </div>
                <input type="checkbox" id="bonjour-enabled"
                    ${state.bonjourEnabled ? 'checked' : ''}
                    onchange="state.bonjourEnabled = this.checked">
            </div>

            <div class="toggle">
                <div class="toggle-label">
                    Kiosk mode + autostart
                    <span class="subtitle">Hide menu bar / cursor and auto-start at login (this Mac is a TV).</span>
                </div>
                <input type="checkbox" id="kiosk-mode"
                    ${state.kioskMode ? 'checked' : ''}
                    onchange="state.kioskMode = this.checked">
            </div>

            <details class="advanced">
                <summary>Advanced</summary>
                <div class="field">
                    <label for="server-port">HTTP port</label>
                    <input type="number" id="server-port" min="1024" max="65535"
                        value="${state.serverPort}"
                        onchange="state.serverPort = parseInt(this.value, 10) || 7979">
                    <div class="field-hint">
                        Port the player's local HTTP server listens on (for the
                        portal + iOS Remote). Default 7979 matches the server.
                        Change only if you need to avoid a conflict.
                    </div>
                </div>
            </details>
        </div>
    `,

    review: () => `
        <div class="step">
            <h2>Review</h2>
            <p class="help">
                Confirm everything looks right. The player will save the
                configuration and restart into normal mode.
            </p>
            <table class="review-table">
                <tr><td>Server URL</td><td>${escapeHtml(state.masterURL)}</td></tr>
                <tr><td>Display name</td><td>${escapeHtml(state.bonjourName)}</td></tr>
                <tr><td>Bonjour</td><td>${state.bonjourEnabled ? 'Enabled' : 'Disabled'}</td></tr>
                <tr><td>Kiosk + autostart</td><td>${state.kioskMode ? 'Enabled' : 'Disabled'}</td></tr>
                <tr><td>HTTP port</td><td>${state.serverPort}</td></tr>
            </table>
            <div id="submit-alert" style="display:none"></div>
        </div>
    `,
};

// ----- Bonjour discovery ---------------------------------------------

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
    // Clear any prior error so the user gets a clean slate.
    const alert = document.getElementById('master-alert');
    if (alert) alert.style.display = 'none';
}

// ----- Submission -----------------------------------------------------

async function submitSetup() {
    const next = document.getElementById('next-btn');
    next.disabled = true;
    next.textContent = 'Saving…';
    showAlert('submit-alert', 'info', 'Writing configuration and restarting player…');

    const payload = {
        masterURL: state.masterURL,
        bonjourName: state.bonjourName,
        bonjourEnabled: state.bonjourEnabled,
        kioskMode: state.kioskMode,
        serverPort: state.serverPort,
    };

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
            showAlert('submit-alert', 'error', `Setup failed: ${err.detail || resp.statusText}`);
            next.disabled = false;
            next.textContent = 'Finish Setup';
            return;
        }
        showAlert('submit-alert', 'success', 'Setup complete! The player is restarting. You can close this tab.');
        next.style.display = 'none';
        document.getElementById('back-btn').style.display = 'none';
    } catch (e) {
        // The player kills its own process after a successful save so
        // systemd / launchd can relaunch it in normal mode. The
        // resulting TCP RST surfaces as a `TypeError: Failed to fetch`
        // (or "Load failed" / "NetworkError") in the browser. Treat
        // those specific connection-reset errors as success; surface
        // anything else (real DNS / CORS / offline failures) as an
        // error so we don't lie to the user about what happened.
        const msg = String(e && (e.message || e.name) || e);
        const looksLikeConnectionReset =
            (e && e.name === 'TypeError') ||
            /failed to fetch|load failed|networkerror/i.test(msg);
        if (looksLikeConnectionReset) {
            showAlert('submit-alert', 'success', 'Setup saved — player restarted. You can close this tab.');
            next.style.display = 'none';
            document.getElementById('back-btn').style.display = 'none';
        } else {
            showAlert('submit-alert', 'error', `Setup failed: ${msg}`);
            next.disabled = false;
            next.textContent = 'Finish Setup';
        }
    }
}

// ----- Utilities ------------------------------------------------------

// Single escape helper for both attribute values and inner HTML.
// Order matters: & must go first or already-escaped sequences get
// double-escaped (turning a just-inserted `&quot;` into `&amp;quot;`).
// The full set covers both contexts so callers don't have to think
// about which one they're in.
function escapeHtml(s) {
    return String(s ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
}
const escapeAttr = escapeHtml;  // alias kept for call-site readability

// ----- Init -----------------------------------------------------------

renderStep();

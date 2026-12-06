/* Commercial/Bump Calendar — shared module.
 *
 * Used by the Overrides page (/static/programming.html) where the
 * calendar lives as a tab. (Was its own page until 2026-04-23, when
 * it was consolidated under Overrides.)
 *
 * Public API:
 *   window.krevonPoolCalendar.mount(targetElement|id)
 *     - Renders the calendar UI inside the given element
 *     - Loads data from the API
 *     - Wires events
 *
 *   window.pc — the live module (same shape as before): reload,
 *     loadPools, openModal, closeModal, save, deleteCurrent,
 *     toggleEnabled, _syncModeVisibility, _syncTypeVisibility.
 *
 * CSS is owned by the host page (programming.html). Class names are
 * pc-* so they don't collide with the existing Overrides styles.
 */

(function () {
    const MONTHS = ['', 'January', 'February', 'March', 'April', 'May', 'June',
                    'July', 'August', 'September', 'October', 'November', 'December'];
    const MONTH_SHORT = ['', 'Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun',
                         'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

    function _bodyHtml() {
        return `
            <div id="pc-banner" class="banner" style="display:none;"></div>

            <div class="pc-card">
                <p class="help" style="margin:0 0 0.8em 0;">
                    <strong>Holiday commercials:</strong> each holiday's ads
                    play only between its dates below. To see which ads a
                    holiday has, tag more, or change its dates in one place,
                    use <a href="/static/commercials.html#cv-holidays"
                    style="color:var(--p-accent);">Commercials → Holiday
                    commercials</a>. A count beside each holiday is how many
                    ads it has; <em>· 0</em> means none are tagged yet.
                </p>
                <p class="help" style="margin:0 0 0.8em 0;">
                    Date-bound rules that inject extra commercial pools or themed
                    bumps into every commercial-airing station. Use this for
                    holidays, seasons, or one-off events without editing each
                    station's pool selection manually. Behavior is
                    <strong>additive</strong> by default — rule pools play
                    <em>alongside</em> the station's normal pools. Bump rules
                    can opt into <strong>replace</strong> mode for themed-only
                    bump windows.
                </p>
                <p class="help" style="margin:0 0 0.8em 0;">
                    After adding or editing rules, regenerate schedules for the
                    affected window via the
                    <a href="/static/schedule.html" style="color:var(--p-accent);">Schedule page</a>
                    (Add Time / Reset Schedule). Existing schedule blocks
                    don't auto-update.
                </p>
                <button class="p-btn p-btn-primary"
                        onclick="window.pc.openModal(null)">+ Add Rule</button>
                <button class="p-btn p-btn-outline" style="margin-left:0.5em;"
                        onclick="window.pc.reload()">Reload</button>
            </div>

            <div class="pc-card">
                <h2>Calendar Rules</h2>
                <div id="pc-list" class="pc-list">
                    <div class="empty">Loading…</div>
                </div>
            </div>

            <!-- Edit modal -->
            <div id="pc-modal" class="pc-modal" role="dialog" aria-modal="true">
                <div class="pc-modal-card">
                    <h3 id="pc-modal-title">Add Rule</h3>

                    <div class="field">
                        <label for="pc-name">Name</label>
                        <input type="text" id="pc-name" placeholder="e.g. Christmas, Summer Block, Super Bowl 2026">
                    </div>

                    <div class="field">
                        <label>Type</label>
                        <div class="mode-radios">
                            <label>
                                <input type="radio" name="pc-pool-type" value="commercial" checked>
                                🎬 Commercial pools
                            </label>
                            <label>
                                <input type="radio" name="pc-pool-type" value="bump">
                                🔔 Bump theme
                            </label>
                        </div>
                    </div>

                    <div class="field">
                        <label>When</label>
                        <div class="mode-radios">
                            <label>
                                <input type="radio" name="pc-mode" value="annual" checked>
                                Annual (repeats every year)
                            </label>
                            <label>
                                <input type="radio" name="pc-mode" value="date_range">
                                Specific date range
                            </label>
                        </div>
                    </div>

                    <div class="annual-fields visible" id="pc-annual-fields">
                        <div class="md-row">
                            <div>
                                <label>Start (month / day)</label>
                                <div class="md-pair">
                                    <select id="pc-start-month"></select>
                                    <select id="pc-start-day"></select>
                                </div>
                            </div>
                            <div>
                                <label>End (month / day)</label>
                                <div class="md-pair">
                                    <select id="pc-end-month"></select>
                                    <select id="pc-end-day"></select>
                                </div>
                            </div>
                        </div>
                        <p class="help" style="margin:0.4em 0 0;">
                            Wraps midnight if end is before start (e.g. Dec 28 → Jan 3 works).
                        </p>
                    </div>

                    <div class="range-fields" id="pc-range-fields">
                        <div class="md-row">
                            <div>
                                <label for="pc-start-date">Start date</label>
                                <input type="date" id="pc-start-date">
                            </div>
                            <div>
                                <label for="pc-end-date">End date</label>
                                <input type="date" id="pc-end-date">
                            </div>
                        </div>
                    </div>

                    <div class="field commercial-fields" style="margin-top:0.9em;">
                        <label>Pools to inject (one or more)</label>
                        <div class="pool-checks" id="pc-pool-checks">
                            <div class="empty">Loading pools…</div>
                        </div>
                    </div>

                    <div class="field bump-fields" id="pc-bump-fields" style="display:none;">
                        <label for="pc-bump-theme">Bump theme — subfolder name to look for</label>
                        <input type="text" id="pc-bump-theme" placeholder="e.g. holiday, halloween">
                        <p class="help" style="margin:0.4em 0 0;">
                            At schedule-generation time, every station that has
                            <code>bumps/{StationName}/&lt;theme&gt;/</code>
                            on disk picks bumps from there during the window.
                            Stations without that subfolder are unaffected.
                        </p>
                    </div>

                    <div class="field bump-fields" id="pc-behavior-field" style="display:none;">
                        <label>Behavior</label>
                        <div class="mode-radios">
                            <label>
                                <input type="radio" name="pc-behavior" value="add" checked>
                                Add (mix themed bumps in alongside the station's regular bumps)
                            </label>
                            <label>
                                <input type="radio" name="pc-behavior" value="replace">
                                Replace (during the window, use ONLY themed bumps)
                            </label>
                        </div>
                    </div>

                    <div class="field">
                        <label for="pc-notes">Notes (optional)</label>
                        <textarea id="pc-notes" placeholder="Free-form notes for your future self"></textarea>
                    </div>

                    <div class="field">
                        <div style="display:flex; align-items:center; gap:0.6em; margin-bottom:0;">
                            <label class="toggle-switch" style="display:inline-block;min-width:0;margin:0;"><input type="checkbox" id="pc-enabled" checked><span class="toggle-slider"></span></label>
                            <span>Enabled</span>
                        </div>
                    </div>

                    <div class="modal-error" id="pc-modal-error"></div>

                    <div class="modal-actions">
                        <div class="left">
                            <button type="button" class="p-btn p-btn-danger"
                                    id="pc-delete-btn" onclick="window.pc.deleteCurrent()" style="display:none;">Delete</button>
                        </div>
                        <div class="right">
                            <button type="button" class="p-btn p-btn-outline" onclick="window.pc.closeModal()">Cancel</button>
                            <button type="button" class="p-btn p-btn-primary" onclick="window.pc.save(this)">Save</button>
                        </div>
                    </div>
                </div>
            </div>
        `;
    }

    function _populateMonthDayDropdowns() {
        for (const id of ['pc-start-month', 'pc-end-month']) {
            const sel = document.getElementById(id);
            if (!sel) continue;
            sel.innerHTML = '';
            for (let m = 1; m <= 12; m++) {
                const opt = document.createElement('option');
                opt.value = m;
                opt.textContent = MONTHS[m];
                sel.appendChild(opt);
            }
        }
        for (const id of ['pc-start-day', 'pc-end-day']) {
            const sel = document.getElementById(id);
            if (!sel) continue;
            sel.innerHTML = '';
            for (let d = 1; d <= 31; d++) {
                const opt = document.createElement('option');
                opt.value = d;
                opt.textContent = d;
                sel.appendChild(opt);
            }
        }
    }

    let MOUNTED = false;

    async function mount(target) {
        const root = (typeof target === 'string')
            ? document.getElementById(target) : target;
        if (!root) throw new Error('Pool Calendar mount target not found');
        if (MOUNTED) return;  // idempotent
        MOUNTED = true;

        root.innerHTML = _bodyHtml();
        _populateMonthDayDropdowns();
        document.getElementById('pc-modal').addEventListener('click', (e) => {
            if (e.target.id === 'pc-modal') window.pc.closeModal();
        });
        document.querySelectorAll('input[name="pc-mode"]').forEach(r => {
            r.addEventListener('change', () => window.pc._syncModeVisibility());
        });
        document.querySelectorAll('input[name="pc-pool-type"]').forEach(r => {
            r.addEventListener('change', () => window.pc._syncTypeVisibility());
        });

        // Pools must load BEFORE the rules list — poolChips() consults
        // POOLS to decide whether each rule's pool reference is missing.
        await window.pc.loadPools();
        await window.pc.reload();
    }

    window.krevonPoolCalendar = { mount, MONTHS, MONTH_SHORT };

    // ----------------------------------------------------------------
    // window.pc — the live state + actions module.
    // ----------------------------------------------------------------
    window.pc = (() => {
        let RULES = [];
        let POOLS = [];        // [{name, count, is_root}, ...]
        let ACTIVE_IDS = new Set();
        let EDITING = null;     // null = adding; rule object = editing

        function escHtml(s) {
            if (s === null || s === undefined) return '';
            return String(s).replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
        }

        function showBanner(msg, kind) {
            const b = document.getElementById('pc-banner');
            if (!b) return;
            b.textContent = msg;
            b.className = `banner ${kind || 'info'}`;
            b.style.display = 'block';
            setTimeout(() => { b.style.display = 'none'; }, 4000);
        }

        function fmtWindow(rule) {
            if (rule.mode === 'date_range') {
                return `${rule.start_date || '?'} → ${rule.end_date || '?'}`;
            }
            const sm = MONTH_SHORT[rule.start_month] || '?';
            const em = MONTH_SHORT[rule.end_month] || '?';
            return `${sm} ${rule.start_day} → ${em} ${rule.end_day}`;
        }

        function poolChips(rule) {
            if ((rule.pool_type || 'commercial') === 'bump') {
                const t = rule.bump_theme || (rule.pools && rule.pools[0]) || '';
                const beh = rule.behavior || 'add';
                const behChip = beh === 'replace'
                    ? `<span class="behavior-tag" title="During this window, ONLY use themed bumps">REPLACE</span>`
                    : '';
                return `<span class="chip" title="Looks for bumps/{StationName}/${escHtml(t)}/ on every station">${escHtml(t)}/</span>${behChip}`;
            }
            const byName = new Map(POOLS.map(p => [p.name, p]));
            return (rule.pools || []).map(p => {
                const pool = byName.get(p);
                const dead = !pool;
                const empty = !!pool && !pool.count;
                const title = dead ? ' title="Pool no longer exists in library"'
                    : empty ? ' title="No commercials tagged for this occasion yet — tag some on the Commercials page"'
                    : ` title="${pool.count} commercial${pool.count === 1 ? '' : 's'}"`;
                const label = dead ? `${escHtml(p)} ⚠` : `${escHtml(p)} · ${pool.count}`;
                const chip = `<span class="chip${dead || empty ? ' dead' : ''}"${title}>${label}</span>`;
                return pool && pool.is_occasion
                    ? `<a href="/static/commercials.html#cv-holidays" style="text-decoration:none">${chip}</a>`
                    : chip;
            }).join('');
        }

        async function reload() {
            try {
                const [data, active] = await Promise.all([
                    window.krevonApi.get('pool-calendar/rules'),
                    window.krevonApi.get('pool-calendar/rules/active').catch(() => ({rules: []})),
                ]);
                RULES = data.rules || [];
                ACTIVE_IDS = new Set((active.rules || []).map(r => r.id));
                renderList();
            } catch (e) {
                showBanner(`Failed to load rules: ${e.detail || e.message}`, 'error');
            }
        }

        async function loadPools() {
            try {
                const data = await window.krevonApi.get('library/commercial-pools');
                POOLS = (data.pools || []).filter(p => !p.is_root);
                renderPoolChecks();
            } catch (e) {
                POOLS = [];
                renderPoolChecks();
            }
        }

        function renderList() {
            const root = document.getElementById('pc-list');
            if (!root) return;
            if (!RULES.length) {
                root.innerHTML = `<div class="empty">No rules yet. Click "+ Add Rule" to create one.</div>`;
                return;
            }
            root.innerHTML = RULES.map(r => {
                const isActive = ACTIVE_IDS.has(r.id);
                const isEnabled = !!r.enabled;
                const modeClass = r.mode === 'annual' ? 'annual' : 'range';
                const modeLabel = r.mode === 'annual' ? 'Annual' : 'Range';
                const poolType = r.pool_type || 'commercial';
                const ptLabel = poolType === 'bump' ? '🔔 Bump' : '🎬 Commercial';
                return `
                    <div class="pc-row${isEnabled ? '' : ' disabled'}">
                        <button class="pc-toggle${isEnabled ? ' on' : ''}"
                                onclick="window.pc.toggleEnabled(${r.id})"
                                title="${isEnabled ? 'Disable this rule' : 'Enable this rule'}">
                            ${isEnabled ? 'ON' : 'OFF'}
                        </button>
                        <div class="name">
                            ${escHtml(r.name)}
                            ${isActive ? '<span class="active-badge">ACTIVE NOW</span>' : ''}
                        </div>
                        <div class="pool-type ${poolType}">${ptLabel}</div>
                        <div class="mode ${modeClass}">${modeLabel}</div>
                        <div class="window">${escHtml(fmtWindow(r))}</div>
                        <div class="pools">${poolChips(r) || '<span class="help">(no pools)</span>'}</div>
                        <div class="pc-actions">
                            <button class="p-btn p-btn-outline" onclick="window.pc.openModal(${r.id})">Edit</button>
                        </div>
                    </div>
                `;
            }).join('');
        }

        function renderPoolChecks() {
            const root = document.getElementById('pc-pool-checks');
            if (!root) return;
            const selected = new Set(EDITING ? (EDITING.pools || []) : []);
            const knownNames = new Set(POOLS.map(p => p.name));
            const missing = Array.from(selected).filter(n => !knownNames.has(n));
            if (!POOLS.length && !missing.length) {
                root.innerHTML = `
                    <div class="help" style="font-style:italic;">
                        No subfolder pools exist yet. Create folders under your commercials directory and rebuild the library.
                    </div>`;
                return;
            }
            const realRows = POOLS.map(p => `
                <label>
                    <input type="checkbox" data-rule-pool="${escHtml(p.name)}" ${selected.has(p.name) ? 'checked' : ''}>
                    <span>${escHtml(p.name)}</span>
                    <span class="count">(${p.count})</span>
                </label>
            `).join('');
            const missingRows = missing.map(n => `
                <label title="Pool no longer exists in library — uncheck to remove this reference">
                    <input type="checkbox" data-rule-pool="${escHtml(n)}" checked>
                    <span style="color:var(--p-warning);">${escHtml(n)} ⚠</span>
                    <span class="count">(missing)</span>
                </label>
            `).join('');
            root.innerHTML = realRows + missingRows;
        }

        function _syncModeVisibility() {
            const mode = document.querySelector('input[name="pc-mode"]:checked')?.value || 'annual';
            document.getElementById('pc-annual-fields').classList.toggle('visible', mode === 'annual');
            document.getElementById('pc-range-fields').classList.toggle('visible', mode === 'date_range');
        }

        function _syncTypeVisibility() {
            const type = document.querySelector('input[name="pc-pool-type"]:checked')?.value || 'commercial';
            document.querySelectorAll('.commercial-fields').forEach(el => {
                el.style.display = type === 'commercial' ? '' : 'none';
            });
            document.querySelectorAll('.bump-fields').forEach(el => {
                el.style.display = type === 'bump' ? '' : 'none';
            });
        }

        function openModal(ruleId) {
            EDITING = ruleId == null ? null : RULES.find(r => r.id === ruleId) || null;
            document.getElementById('pc-modal-title').textContent = EDITING ? `Edit: ${EDITING.name}` : 'Add Rule';
            document.getElementById('pc-delete-btn').style.display = EDITING ? '' : 'none';
            document.getElementById('pc-name').value = EDITING ? (EDITING.name || '') : '';
            document.getElementById('pc-notes').value = EDITING ? (EDITING.notes || '') : '';
            document.getElementById('pc-enabled').checked = EDITING ? !!EDITING.enabled : true;
            const poolType = (EDITING && EDITING.pool_type) || 'commercial';
            document.querySelectorAll('input[name="pc-pool-type"]').forEach(r => { r.checked = (r.value === poolType); });
            const mode = (EDITING && EDITING.mode) || 'annual';
            document.querySelectorAll('input[name="pc-mode"]').forEach(r => { r.checked = (r.value === mode); });
            document.getElementById('pc-start-month').value = (EDITING && EDITING.start_month) || 12;
            document.getElementById('pc-start-day').value   = (EDITING && EDITING.start_day)   || 15;
            document.getElementById('pc-end-month').value   = (EDITING && EDITING.end_month)   || 1;
            document.getElementById('pc-end-day').value     = (EDITING && EDITING.end_day)     || 5;
            document.getElementById('pc-start-date').value = (EDITING && EDITING.start_date) || '';
            document.getElementById('pc-end-date').value   = (EDITING && EDITING.end_date)   || '';
            document.getElementById('pc-bump-theme').value = (EDITING && EDITING.bump_theme) || '';
            const behavior = (EDITING && EDITING.behavior) || 'add';
            document.querySelectorAll('input[name="pc-behavior"]').forEach(r => { r.checked = (r.value === behavior); });
            document.getElementById('pc-modal-error').style.display = 'none';
            renderPoolChecks();
            _syncModeVisibility();
            _syncTypeVisibility();
            document.getElementById('pc-modal').classList.add('visible');
        }

        function closeModal() {
            document.getElementById('pc-modal').classList.remove('visible');
            EDITING = null;
        }

        function _gatherPayload() {
            const mode = document.querySelector('input[name="pc-mode"]:checked').value;
            const poolType = document.querySelector('input[name="pc-pool-type"]:checked').value;
            const payload = {
                name: document.getElementById('pc-name').value.trim(),
                pool_type: poolType,
                mode,
                enabled: document.getElementById('pc-enabled').checked,
                notes: document.getElementById('pc-notes').value.trim() || null,
            };
            if (poolType === 'commercial') {
                payload.pools = Array.from(document.querySelectorAll('#pc-pool-checks input[type="checkbox"]:checked'))
                                    .map(c => c.getAttribute('data-rule-pool'));
            } else {
                payload.bump_theme = document.getElementById('pc-bump-theme').value.trim();
                payload.behavior = document.querySelector('input[name="pc-behavior"]:checked').value;
            }
            if (mode === 'annual') {
                payload.start_month = parseInt(document.getElementById('pc-start-month').value, 10);
                payload.start_day   = parseInt(document.getElementById('pc-start-day').value, 10);
                payload.end_month   = parseInt(document.getElementById('pc-end-month').value, 10);
                payload.end_day     = parseInt(document.getElementById('pc-end-day').value, 10);
            } else {
                payload.start_date = document.getElementById('pc-start-date').value || null;
                payload.end_date   = document.getElementById('pc-end-date').value || null;
            }
            return payload;
        }

        async function save(btn) {
            const errEl = document.getElementById('pc-modal-error');
            errEl.style.display = 'none';
            const payload = _gatherPayload();
            try {
                await window.krevonCommon.withButtonBusy(btn, 'Saving…', async () => {
                    if (EDITING) {
                        await window.krevonApi.put(`pool-calendar/rules/${EDITING.id}`, payload);
                        showBanner(`Updated rule "${payload.name}"`, 'success');
                    } else {
                        await window.krevonApi.post('pool-calendar/rules', payload);
                        showBanner(`Added rule "${payload.name}"`, 'success');
                    }
                    closeModal();
                    await reload();
                });
            } catch (e) {
                errEl.textContent = e.detail || e.message || 'Save failed';
                errEl.style.display = 'block';
            }
        }

        async function deleteCurrent() {
            if (!EDITING) return;
            if (!confirm(`Delete rule "${EDITING.name}"? This cannot be undone.`)) return;
            const btn = document.getElementById('pc-delete-btn');
            try {
                await window.krevonCommon.withButtonBusy(btn, 'Deleting…', async () => {
                    await window.krevonApi.delete(`pool-calendar/rules/${EDITING.id}`);
                    showBanner(`Deleted "${EDITING.name}"`, 'success');
                    closeModal();
                    await reload();
                });
            } catch (e) {
                showBanner(`Delete failed: ${e.detail || e.message}`, 'error');
            }
        }

        async function toggleEnabled(ruleId) {
            const rule = RULES.find(r => r.id === ruleId);
            if (!rule) return;
            try {
                await fetch(`/pool-calendar/rules/${ruleId}/enabled`, {
                    method: 'PATCH',
                    headers: {'Content-Type': 'application/json'},
                    body: JSON.stringify({enabled: !rule.enabled}),
                }).then(r => { if (!r.ok) throw new Error(`HTTP ${r.status}`); });
                await reload();
            } catch (e) {
                showBanner(`Toggle failed: ${e.message}`, 'error');
            }
        }

        return {
            reload, loadPools, openModal, closeModal, save, deleteCurrent, toggleEnabled,
            _syncModeVisibility, _syncTypeVisibility,
        };
    })();
})();

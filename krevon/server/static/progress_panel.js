/*
 * Shared progress-panel chrome + scan-row body helper.
 *
 * Three places used to inline near-identical copies of this:
 *   - library.html (scan + chapter detection + metadata enrichment)
 *   - setup.js (first-run wizard's library-scan progress)
 *   - schedule editor (generate progress)
 *
 * The visual chrome (animated bar + status dot + header + body) is
 * shared. Specific renderers (renderScanPanel / renderChapterPanel /
 * renderEnrichPanel) layer their own data-shape interpretation on
 * top by feeding `{status, title, body}` into renderProgressShell().
 *
 * Status values map to CSS via `data-status` on the panel root.
 * `.progress-panel[data-status="running"|"done"|"error"|"idle"]`
 * is what themes/portal.css selectors hang off of.
 */
(function (root) {
    'use strict';

    function _esc(s) {
        return String(s == null ? '' : s)
            .replace(/&/g, '&amp;')
            .replace(/</g, '&lt;')
            .replace(/>/g, '&gt;')
            .replace(/"/g, '&quot;')
            .replace(/'/g, '&#39;');
    }

    /**
     * Build the standard progress-panel chrome. All callers that
     * want the `.progress-panel` look (animated bar + status dot +
     * header row + optional body) go through this.
     *
     * @param {object} opts
     * @param {string} opts.status   - "starting"|"running"|"done"|"error"|"idle"
     * @param {string} opts.title    - HTML allowed (caller's responsibility to escape)
     * @param {string} [opts.headerExtra] - Optional HTML in the header trailing slot (e.g. a Cancel button)
     * @param {string} [opts.body]   - Optional HTML body below the header
     */
    function renderProgressShell({status, title, headerExtra, body}) {
        return (
            '<div class="progress-panel" data-status="' + status + '">' +
                '<div class="progress-panel-bar" aria-hidden="true"><span></span></div>' +
                '<div class="progress-panel-header">' +
                    '<span class="progress-panel-status-dot" aria-hidden="true"></span>' +
                    '<h2 class="progress-panel-title">' + (title || '') + '</h2>' +
                    '<span class="progress-panel-spacer"></span>' +
                    (headerExtra || '') +
                '</div>' +
                (body ? ('<div class="progress-panel-body">' + body + '</div>') : '') +
            '</div>'
        );
    }

    /**
     * Build the per-category "rows" body from a scan_progress.py
     * snapshot. The setup wizard + the library scan card both
     * render the same shape (✓ done / … in-progress / "" queued
     * + per-category file count). The trailing "last-file" line
     * is included if `snap.last_file` is populated.
     *
     * @param {object} snap          - scan_progress snapshot
     * @param {object} [labels]      - category slug → display name
     */
    function renderScanRows(snap, labels) {
        const total = (snap && snap.total_files) || 0;
        const cur = (snap && snap.current_category) || '';
        const perCat = (snap && snap.files_per_category) || {};
        const totals = (snap && snap.categories_total) || [];
        const done = new Set((snap && snap.categories_done) || []);
        const last = (snap && snap.last_file) || '';
        const lastShort = last ? last.split('/').slice(-2).join('/') : '';
        const lbl = labels || {};

        const rows = totals.map(function (c) {
            const n = perCat[c] || 0;
            const status = done.has(c) ? '✓' : (c === cur ? '…' : '');
            return (
                '<tr>' +
                    '<td style="padding:0.15em 0.6em 0.15em 0; opacity:' +
                        (done.has(c) ? '0.7' : '1') + ';">' +
                        status + ' ' + _esc(lbl[c] || c) +
                    '</td>' +
                    '<td style="text-align:right; font-variant-numeric:tabular-nums;">' +
                        n.toLocaleString() +
                    '</td>' +
                '</tr>'
            );
        }).join('');

        return {
            total: total,
            rowsHtml: '<table>' + rows + '</table>',
            lastFileHtml: lastShort
                ? '<div class="progress-panel-current-file">…' + _esc(lastShort) + '</div>'
                : '',
        };
    }

    root.KrevonProgressPanel = {
        renderShell: renderProgressShell,
        renderScanRows: renderScanRows,
    };
    // Convenience globals for inline callers (library.html keeps its
    // existing `_scanShell` / `_chapterShell` indirection thin).
    root.renderProgressShell = renderProgressShell;
})(window);

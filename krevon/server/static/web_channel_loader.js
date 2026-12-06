/*
  Shared "fade in from black" loader for any web channel page.
  Pair with /static/web_channel_loader.css.

  HOW TO USE in a new web channel HTML page:

      <head>
        <link rel="stylesheet" href="/static/web_channel_loader.css">
        <script defer src="/static/web_channel_loader.js"></script>
        ...your page's own CSS / JS...
      </head>

  Then either:
    (a) Do nothing and let the 3s safety timeout reveal the page
        once the browser has finished its initial load. Fine for
        simple pages.
    (b) Call window.krevonPageReady() when your page has finished
        its async setup (config fetch, station list render, etc.)
        — reveals immediately, masks any data-load latency under
        the black cover.

  krevonPageReady() is idempotent. Safe to call multiple times,
  the first call wins.

  Why "fade in" rather than a player-side cover overlay: keeps
  the player dumb (Linux Qt + Mac player don't need to understand
  per-page lifecycles), works for both master-served pages and
  any future external URLs that opt in by including this script,
  and the html { background:#000 } baseline means the cover IS
  the WebView's own pixel output during the load — no cross-
  process visibility coordination required.
*/
(function () {
    'use strict';

    var ready = false;

    function markReady() {
        if (ready) return;
        ready = true;
        if (document.body) {
            document.body.classList.add('krevon-page-ready');
        }
    }

    // Public hook for pages that want to control the reveal
    // moment (after their async data loads, etc.).
    window.krevonPageReady = markReady;

    // Safety net — if the page never calls krevonPageReady() (e.g.
    // a static page with no async work, or a forgotten hook),
    // reveal automatically once the DOM is ready + a short grace.
    // Without this the page would stay black indefinitely.
    //
    // Opt-out for pages with non-trivial async work: set
    // `window.krevonAwaitPageReady = true` before this script runs
    // and the 200ms early-reveal is skipped. The page must then
    // call krevonPageReady() itself when its data is in. The 3s
    // hard ceiling still fires either way as a stall guard.
    //
    // Bug context (2026-04-30): the guide's reloadAll() takes
    // >200ms, so the safety-net was winning the race and revealing
    // the page mid-render — the guide popped in half-populated
    // before the schedule grid had data.
    function armSafetyNet() {
        if (!window.krevonAwaitPageReady) {
            // Short grace so any synchronous/render-on-DOMContentLoaded
            // logic completes before the fade kicks in.
            setTimeout(markReady, 200);
        }
        // Hard ceiling — even if something stalls (failing fetch,
        // slow DOM-blocking script), reveal after 3s. Same value
        // the legacy per-page fade snippets used.
        setTimeout(markReady, 3000);
    }

    if (document.readyState === 'loading') {
        document.addEventListener('DOMContentLoaded', armSafetyNet);
    } else {
        armSafetyNet();
    }
})();

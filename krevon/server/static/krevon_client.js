// krevon_client.js: the one way portal and TV pages talk to the Krevon server.
//
// Pages call window.krevonApi.get / post / put / delete with a path
// relative to the server root ('stations', 'system/features', …). Every
// call goes to the server that served the page. Each resolves to the
// parsed JSON body; a failed call rejects with an Error whose message
// reads "<METHOD> <path> failed: <status>", with .status set and .detail
// carrying the server's own explanation when it sent one.
//
// A 401 means the sign-in session has lapsed: the first one sends the
// browser to the sign-in page with a way back here (pollers fire in
// bursts, so later 401s are ignored; the sign-in page itself never
// redirects).
(function () {
    'use strict';

    const serverRoot = `${window.location.protocol}//${window.location.host}`;
    let signInPending = false;

    function sendToSignIn(status) {
        if (status !== 401 || signInPending) return;
        if (window.location.pathname.includes('login')) return;
        signInPending = true;
        const here = window.location.pathname + window.location.search + window.location.hash;
        window.location.href = '/static/login.html?next=' + encodeURIComponent(here);
    }

    // POST and PUT always send a JSON body (even an empty one).
    async function call(method, path, withBody, payload) {
        const init = { method };
        if (withBody) {
            init.headers = { 'Content-Type': 'application/json' };
            init.body = JSON.stringify(payload);
        }
        const res = await fetch(`${serverRoot}/${path}`, init);
        if (res.ok) return res.json();

        sendToSignIn(res.status);
        let body = {};
        try { body = await res.json(); } catch (_) { /* not JSON */ }
        const failure = new Error(`${method} ${path} failed: ${res.status}`);
        failure.status = res.status;
        failure.detail = body ? (body.detail || body.message) : undefined;
        throw failure;
    }

    window.krevonApi = {
        get: (path) => call('GET', path, false),
        post: (path, payload) => call('POST', path, true, payload),
        put: (path, payload) => call('PUT', path, true, payload),
        delete: (path) => call('DELETE', path, false),
    };
})();

"""Cross-thread bridge for driving the QML WebEngineView from the
tuner thread.

Why this exists
---------------
Qt requires that QML property writes (and QObject method calls in
general) happen on the thread that owns the object — for QML items
that's always the GUI thread. The tuner runs in a background
threading.Thread which doesn't have a Qt event loop, so direct
calls to ``webView.setProperty(...)`` get rejected with "Updates
can only be scheduled from GUI thread or from
QQuickItem::updatePaintNode()" warnings + no visible effect.

Naive fix attempt with QTimer.singleShot from the worker thread
also fails on PySide6 — singleShot's lambda runs on the GUI
thread but the captured webView reference + lambda invocation
across threads has fragile timing. We saw this go wrong on the
2026-04-26 Phase 4 deploy: the URL set happened, the visibility
toggle didn't take, screen stayed black.

The reliable Qt pattern: define signals on a QObject that lives
on the GUI thread, connect them with Qt.AutoConnection (becomes
Qt.QueuedConnection across threads), and emit from the worker.
Qt's signal-slot machinery handles cross-thread queuing natively.

WebViewBridge owns the webView reference and exposes thread-safe
signals; the tuner emits them from its own thread, the GUI thread
runs the slots that actually touch the QML item.
"""
from __future__ import annotations

import json
import logging

from PySide6.QtCore import (
    QObject, Signal, Slot, QUrl, QTimer, QMetaObject, Qt, Q_ARG,
)

_log = logging.getLogger("Krevon.qt.web_bridge")


def _invoke_run_javascript(web_view, code: str) -> bool:
    """Call the QML WebEngineView's ``runJavaScript(string)`` method.

    The bridge's ``self._web_view`` is a QQuickItem reference (from
    ``findChild(QObject, "webView")``) — the WebEngineView's Python
    type isn't visible across the QML/Python boundary, so attribute
    calls like ``web_view.page().runJavaScript(...)`` (the C++
    QWebEngineView pattern) fail with ``'QQuickItem' object has no
    attribute 'page'``. The QML WebEngineView's runJavaScript IS a
    Q_INVOKABLE method, callable via the meta-object system.

    Fire-and-forget — no result callback. The PySide6 + QML path for
    a callback (a JSValue) is brittle and the legacy WebRender's
    truthy/falsy retry pattern can be replaced cheaply by just
    re-firing the inject every poll_ms (any failed first-try gets
    a free retry on the next poll tick).
    """
    try:
        ok = QMetaObject.invokeMethod(
            web_view,
            "runJavaScript",
            Qt.AutoConnection,
            Q_ARG(str, code),
        )
        return bool(ok)
    except Exception as e:
        _log.debug("invokeMethod runJavaScript raised: %s", e)
        return False


class WebViewBridge(QObject):
    """Owns the QML WebEngineView reference + bridges cross-thread
    requests through Qt signals."""

    # Signals — emitted from tuner thread, consumed by slots below
    # on the GUI thread (Qt's Auto/Queued connection handles the
    # marshalling).
    request_load_url = Signal(QUrl)
    request_set_visible = Signal(bool)
    request_run_javascript = Signal(str)
    # web_inject_js orchestration — same shape as the legacy
    # WebRender (krevon/webrender/web_render.py) and the Mac
    # WebChannelView.Coordinator: initial delay → first inject →
    # retry-on-falsy up to 15× at 2s → on truthy, optional periodic
    # re-poll every poll_ms to handle pages that reset themselves
    # back to a splash (weather.com/retro is the canonical case).
    # Signal arg shape: (js_code, initial_delay_ms, poll_ms).
    # poll_ms <= 0 means "no recurring poll, just do the initial
    # inject + retry loop."
    request_schedule_inject = Signal(str, int, int)
    # Tuner emits this on tune-away so any pending inject / poll
    # QTimers stop firing into a webview that's about to be
    # navigated to about:blank.
    request_cancel_inject = Signal()
    # LibretroInputProvider emits this on every controller rising
    # edge — payload bridged into the page via window.krevonHandle
    # ControllerInput({action, port}). Page-side handler decides
    # whether the press maps to nav, calibration, etc. (Pages that
    # don't define the handler — e.g. about:blank when tuned to a
    # game — silently no-op.)
    # Args: (port_1based, action_name).
    request_controller_input = Signal(int, str)

    def __init__(self, web_view, parent=None) -> None:
        super().__init__(parent)
        self._web_view = web_view
        # Active inject state — only touched on the GUI thread (in
        # the slots below) so no locking needed.
        self._inject_initial_timer: QTimer | None = None
        self._inject_retry_timer: QTimer | None = None
        self._inject_poll_timer: QTimer | None = None
        self._inject_attempt: int = 0
        self._inject_max_attempts: int = 15
        # Auto connection = Direct when same thread, Queued across.
        # Since slots live on the GUI thread (where this QObject was
        # constructed) and emits come from the tuner thread, every
        # cross-thread emit becomes a posted event — the slot runs
        # on the GUI thread.
        self.request_load_url.connect(self._on_load_url)
        self.request_set_visible.connect(self._on_set_visible)
        self.request_run_javascript.connect(self._on_run_javascript)
        self.request_schedule_inject.connect(self._on_schedule_inject)
        self.request_cancel_inject.connect(self._on_cancel_inject)
        self.request_controller_input.connect(self._on_controller_input)

    @Slot(QUrl)
    def _on_load_url(self, url: QUrl) -> None:
        try:
            self._web_view.setProperty("url", url)
            _log.info("webView.url set to %s", url.toString())
        except Exception as e:
            _log.warning("webView.url set failed: %s", e)

    @Slot(bool)
    def _on_set_visible(self, visible: bool) -> None:
        try:
            self._web_view.setProperty("visible", bool(visible))
            _log.info("webView.visible set to %s", visible)
        except Exception as e:
            _log.warning("webView.visible set failed: %s", e)

    @Slot(str)
    def _on_run_javascript(self, code: str) -> None:
        # See _invoke_run_javascript above for why we route through
        # QMetaObject.invokeMethod instead of attribute access.
        _invoke_run_javascript(self._web_view, code)

    @Slot(int, str)
    def _on_controller_input(self, port: int, action: str) -> None:
        """Bridge a controller rising-edge press into the page.

        Fires `window.krevonHandleControllerInput({action, port})` if
        the page defines the handler (games_tv_browse.html does;
        about:blank during a game session does not — silent no-op
        in that case, intended).
        """
        payload = json.dumps({"action": action, "port": int(port)})
        code = (
            "(function(){"
            "if(window.krevonHandleControllerInput){"
            "try{window.krevonHandleControllerInput(" + payload + ");}"
            "catch(e){console.warn('krevonHandleControllerInput',e);}}"
            "})()"
        )
        _invoke_run_javascript(self._web_view, code)

    # -------- web_inject_js orchestration --------

    @Slot(str, int, int)
    def _on_schedule_inject(self, js: str, delay_ms: int, poll_ms: int) -> None:
        """Schedule a custom-JS injection for the current page after
        ``delay_ms`` (matches station's web_inject_delay). If the
        injection's IIFE returns truthy, optionally poll every
        ``poll_ms`` to re-inject (catches page resets — weather.com/
        retro times out and bounces back to the splash).

        Cancels any previously-scheduled inject for this bridge —
        only one station at a time.
        """
        self._cancel_all_inject_timers()
        if not js or delay_ms < 0:
            return
        self._inject_attempt = 0
        # Closure captures — one Timer per phase so we can cancel
        # selectively without losing references.
        self._inject_initial_timer = QTimer(self)
        self._inject_initial_timer.setSingleShot(True)
        self._inject_initial_timer.timeout.connect(
            lambda: self._try_initial_inject(js, poll_ms)
        )
        self._inject_initial_timer.start(max(0, int(delay_ms)))
        _log.info(
            "web_inject scheduled: %d chars, delay=%dms, poll=%dms",
            len(js), delay_ms, poll_ms,
        )

    @Slot()
    def _on_cancel_inject(self) -> None:
        """Tear down any inject/poll timers — fired on tune-away so
        a stale page-reset poll doesn't try to runJavaScript on a
        webview that's been navigated to about:blank."""
        if (self._inject_initial_timer is not None
                or self._inject_retry_timer is not None
                or self._inject_poll_timer is not None):
            _log.debug("web_inject cancel — clearing pending timers")
        self._cancel_all_inject_timers()

    def _cancel_all_inject_timers(self) -> None:
        for attr in ("_inject_initial_timer", "_inject_retry_timer",
                     "_inject_poll_timer"):
            t = getattr(self, attr, None)
            if t is not None:
                try: t.stop()
                except Exception: pass
                setattr(self, attr, None)
        self._inject_attempt = 0

    def _try_initial_inject(self, js: str, poll_ms: int) -> None:
        """First-attempt path. Wraps the user JS in an IIFE (the
        legacy / Mac convention — keeps `return true/false` working
        in user-supplied snippets even though we don't read the
        return value).

        Fire-and-forget: PySide6's QML invokeMethod path doesn't
        give us the result back. Instead we periodically re-fire the
        inject every poll_ms; any first-try miss gets a retry on
        the next tick. Most stations have the target element
        present immediately at web_inject_delay, so the simpler
        blind path matches reality.
        """
        self._inject_attempt += 1
        wrapped = "(function() { " + js + " })()"
        ok = _invoke_run_javascript(self._web_view, wrapped)
        if ok:
            _log.info("web_inject fired on attempt %d", self._inject_attempt)
        else:
            _log.warning("web_inject invokeMethod returned false on attempt %d",
                         self._inject_attempt)
        # Always (re)schedule the periodic poll if configured —
        # catches page resets (weather.com/retro times out and
        # bounces to splash; the JS finds the Start button again
        # and clicks it).
        if poll_ms > 0:
            self._schedule_poll(js, poll_ms)

    def _schedule_poll(self, js: str, poll_ms: int) -> None:
        """Recurring re-fire of the inject every poll_ms to catch
        page resets. Each tick is independent; if the page is fine
        the user JS is a no-op (the IIFE returns false but we
        ignore it)."""
        self._inject_poll_timer = QTimer(self)
        self._inject_poll_timer.setSingleShot(True)
        self._inject_poll_timer.timeout.connect(
            lambda: self._run_poll_inject(js, poll_ms)
        )
        self._inject_poll_timer.start(max(1, int(poll_ms)))

    def _run_poll_inject(self, js: str, poll_ms: int) -> None:
        # If the cancel handler fired between the previous timer's
        # `start()` and this fire (which clears _inject_poll_timer),
        # bail out instead of re-scheduling. Without this guard the
        # cancel can leave an orphaned poll cycle that keeps firing
        # JS into about:blank for the rest of the session. Caught
        # by code-review pass 2026-05-03.
        if self._inject_poll_timer is None:
            return
        wrapped = "(function() { " + js + " })()"
        _invoke_run_javascript(self._web_view, wrapped)
        if poll_ms > 0 and self._inject_poll_timer is not None:
            self._schedule_poll(js, poll_ms)

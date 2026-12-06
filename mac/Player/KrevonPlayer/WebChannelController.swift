//
//  WebChannelController.swift
//  KrevonPlayer
//
//  Bridge between the HTTP server (PPVRoutes) and the live WKWebView
//  inside WebChannelView. The Linux player ships PPV nav commands
//  ("PageUp" / "PageDown" / "Enter") into its in-process command queue,
//  which then synthesizes keypresses on the embedded browser. We're
//  not in-process across HTTP route handler ↔ WebView, so this
//  singleton holds a weak reference to whichever WKWebView is
//  currently mounted and exposes a method that route handlers can
//  call to dispatch a synthetic JS keyboard event into it.
//
//  Why weak: when the user changes channels away from a web channel,
//  WebChannelView drops out of the view hierarchy and the WKWebView
//  is deallocated. We don't want to keep it alive past its useful
//  lifetime — a stale view sitting in memory while another channel
//  plays would be a slow leak.
//

import Foundation
import WebKit

@MainActor
final class WebChannelController {
    static let shared = WebChannelController()

    /// Weak reference to the WKWebView currently mounted by
    /// WebChannelView. nil whenever no web channel is active.
    private weak var activeWebView: WKWebView?

    /// A text box (input, textarea, contenteditable) on the page has
    /// focus, as the page reports it (TextEntryWatch below). While it
    /// does, RemoteKeyHandler lets the keys through as typing.
    private(set) var textEntryFocused = false

    private init() {}

    /// Called from WebChannelView.makeNSView when a new WKWebView is
    /// created. Last-writer-wins — only one web channel is ever active
    /// at a time in our ContentView ZStack.
    func register(_ webView: WKWebView) {
        activeWebView = webView
        textEntryFocused = false
    }

    /// Watches which element has focus in a web channel's page and
    /// reports text boxes to the controller (2026-11-29, when the
    /// remote keys became always on). Added to each page, its frames
    /// included, before the page's own scripts run.
    final class TextEntryWatch: NSObject, WKScriptMessageHandler {
        static let name = "krevonTextEntry"
        static let script = WKUserScript(source: """
            (function() {
                function typing(el) {
                    if (!el) return false;
                    if (el.isContentEditable) return true;
                    if (el.tagName === 'TEXTAREA') return true;
                    if (el.tagName !== 'INPUT') return false;
                    var t = (el.type || 'text').toLowerCase();
                    return ['button','checkbox','radio','range','color','file',
                            'submit','reset','image','hidden'].indexOf(t) < 0;
                }
                // Focus inside a frame: look into it. A frame from
                // another site cannot be looked into; its own copy of
                // this script reports instead.
                function focused() {
                    var el = document.activeElement;
                    while (el && (el.tagName === 'IFRAME' || el.tagName === 'FRAME')) {
                        try { el = el.contentDocument.activeElement; }
                        catch (e) { return undefined; }
                        if (!el) return undefined;
                    }
                    return el;
                }
                function report() {
                    var el = focused();
                    if (el === undefined) return;
                    try {
                        window.webkit.messageHandlers.krevonTextEntry
                            .postMessage(typing(el));
                    } catch (e) {}
                }
                document.addEventListener('focusin', report, true);
                document.addEventListener('focusout', function() { setTimeout(report, 0); }, true);
            })();
            """, injectionTime: .atDocumentStart, forMainFrameOnly: false)

        func userContentController(_ controller: WKUserContentController,
                                   didReceive message: WKScriptMessage) {
            let focused = (message.body as? Bool) ?? false
            MainActor.assumeIsolated {
                WebChannelController.shared.textEntryFocused = focused
            }
        }
    }

    /// Dispatch a synthetic keydown event to the active WKWebView.
    /// Matches what the PPV ppv.js listens for: a `keydown` on
    /// `document` with `e.key` set to "PageUp" / "PageDown" / "Enter".
    /// No-op when there's no active web channel — the route handler
    /// will return success either way (keypresses to a non-PPV channel
    /// are conceptually meaningless but should not error out).
    func dispatchKey(_ keyName: String) {
        guard let webView = activeWebView else {
            NSLog("%@", "[WebChannelController] dispatchKey(\(keyName)) called but no active WKWebView")
            return
        }
        // Use document.dispatchEvent so the event bubbles through the
        // PPV JS's `document.addEventListener('keydown', ...)` handler.
        // bubbles:true is required for the listener to receive it on
        // document. Setting `key`, `code`, AND `keyCode` for maximum
        // compatibility (different browsers / handler styles use
        // different fields).
        let js = """
        (function() {
            var keyMap = {
                'PageUp':     { key: 'PageUp',     code: 'PageUp',     keyCode: 33 },
                'PageDown':   { key: 'PageDown',   code: 'PageDown',   keyCode: 34 },
                'Enter':      { key: 'Enter',      code: 'Enter',      keyCode: 13 },
                // Arrow keys — PPV's ppv.js treats ArrowLeft/Right as
                // prev/next slide alongside the legacy PageUp/PageDown
                // bindings. Adding them here lets any caller (iOS
                // Remote, future TV-side gestures, ad-hoc curl) drive
                // PPV nav with the same shape ppv.js already listens
                // for.
                'ArrowLeft':  { key: 'ArrowLeft',  code: 'ArrowLeft',  keyCode: 37 },
                'ArrowUp':    { key: 'ArrowUp',    code: 'ArrowUp',    keyCode: 38 },
                'ArrowRight': { key: 'ArrowRight', code: 'ArrowRight', keyCode: 39 },
                'ArrowDown':  { key: 'ArrowDown',  code: 'ArrowDown',  keyCode: 40 },
                // Back on the U2 (and on the phone remote): the pages'
                // own back step (hub detail -> hub, Guide -> grid).
                'Escape':     { key: 'Escape',     code: 'Escape',     keyCode: 27 }
            };
            var k = keyMap['\(keyName)'];
            if (!k) return false;
            var e = new KeyboardEvent('keydown', {
                key: k.key, code: k.code, keyCode: k.keyCode,
                which: k.keyCode, bubbles: true, cancelable: true
            });
            document.dispatchEvent(e);
            return true;
        })();
        """
        webView.evaluateJavaScript(js) { _, error in
            if let error {
                NSLog("%@", "[WebChannelController] dispatchKey(\(keyName)) JS error: \(error)")
            }
        }
    }

    /// Native gamepad bridge for WKWebView pages that opt in by
    /// exposing `window.krevonHandleControllerInput({port, action})`.
    ///
    /// Why bridge instead of letting the page use the W3C Gamepad
    /// API directly: WKWebView gates Gamepad API behind user
    /// activation, but the KrevonPlayer kiosk webview never receives
    /// a real click/keystroke — controllers just stay invisible to
    /// the page. The native bridge sidesteps the gate entirely:
    /// LibretroInput's IOHID layer already sees every press, with
    /// per-controller calibration applied (controllers.json), and
    /// we forward the calibrated logical action directly.
    ///
    /// Action vocabulary: "A" / "B" / "UP" / "DOWN" / "LEFT" /
    /// "RIGHT" / "START" / "SELECT" — same names libretro uses
    /// internally, lifted to strings for the JS side.
    ///
    /// No-op when no web channel is mounted (the typical case
    /// when an emulator is playing — page isn't there to receive).
    func dispatchControllerInput(port: Int, action: String) {
        guard let webView = activeWebView else { return }
        // Pass payload as a JSON object so the JS side can grow
        // without re-jiggering the bridge (e.g. add timestamp,
        // pressed/released flag, etc.).
        let js = """
        (function() {
            if (typeof window.krevonHandleControllerInput !== 'function') return false;
            try {
                window.krevonHandleControllerInput({
                    port: \(port),
                    action: \"\(action)\"
                });
                return true;
            } catch (e) {
                return false;
            }
        })();
        """
        webView.evaluateJavaScript(js, completionHandler: nil)
    }
}

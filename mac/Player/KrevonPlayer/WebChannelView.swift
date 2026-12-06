//
//  WebChannelView.swift
//  KrevonPlayer
//
//  SwiftUI wrapper around WKWebView for "web" type Krevon channels —
//  Weather (weather.com/retro), PPV (the Krevon PPV browser served by
//  our own HTTP server), and any future iframe-based channel.
//
//  When ContentView detects PlayerState.currentWebURL != nil, it
//  layers this view OVER the mpv PlayerView. The mpv playlist is
//  paused (PlaybackController.tuneAndPlay does that for web stations)
//  so we don't waste CPU rendering invisible frames.
//
//  JS injection (web_inject_js / web_inject_delay / web_inject_poll):
//   Some web channels (notably weather.com/retro) need a programmatic
//   button click to actually start playing — the page lands on a
//   "Start Retrocast" splash and stays there until clicked. Worse,
//   the page periodically times out and returns to the splash, so a
//   one-shot click isn't enough.
//
//   Mirror Linux's WebRender pattern (krevon/webrender/web_render.py):
//     1. After WKNavigation didFinish, wait `webInjectDelay` ms.
//     2. Try the inject script wrapped in `(function(){ ... })()`.
//        If it returns truthy → "did something, ready". Else retry
//        every 2s up to 15 attempts.
//     3. Once initial inject succeeds, schedule a recurring poll
//        every `webInjectPoll` ms. Each poll re-runs the script;
//        if it returns truthy that means the page reset and we
//        re-clicked the start button.
//
//   Defaults match Linux: delay=3000ms, poll=30000ms, max retries=15.
//

import SwiftUI
import WebKit
import AppKit

struct WebChannelView: NSViewRepresentable {
    let url: URL

    func makeCoordinator() -> Coordinator { Coordinator() }

    func makeNSView(context: Context) -> WKWebView {
        let config = WKWebViewConfiguration()
        // Allow autoplaying media (PPV browser previews, etc) without
        // requiring a user gesture — we ARE the kiosk app, not a
        // restricted browser context.
        config.mediaTypesRequiringUserActionForPlayback = []
        // Text boxes on the page take typing; the remote keys stand
        // aside while one has focus (RemoteKeyHandler).
        config.userContentController.addUserScript(WebChannelController.TextEntryWatch.script)
        config.userContentController.add(WebChannelController.TextEntryWatch(),
                                          name: WebChannelController.TextEntryWatch.name)

        let view = WKWebView(frame: .zero, configuration: config)
        view.setValue(false, forKey: "drawsBackground")  // transparent so kiosk black shows through
        // Identify on-TV webview requests to OUR local server so per-user
        // endpoints (watch-progress, playback-meta) resolve to the
        // household user (AuthLocal.currentUserOrPlayerLocal: loopback +
        // this UA). Mirrors the Linux QtWebEngine UA. Must be set BEFORE
        // load(). Only the LOCAL server sees it — the master-proxy paths
        // build their own URLRequests, so master interactions are
        // unaffected.
        view.customUserAgent = "Krevon-WebRender/1.0"
        view.navigationDelegate = context.coordinator
        // Bypass any HTTP / WebKit caches on first load. Master sets
        // Cache-Control: no-store on /static/* but WKWebView was
        // observed serving stale page contents across master rebuilds
        // (seen with games_tv_browse.html footer + nav
        // changes 2026-04-25). Forcing reloadIgnoringLocalCacheData
        // on every fresh view ensures the bytes match what master
        // serves right now.
        view.load(URLRequest(
            url: url,
            cachePolicy: .reloadIgnoringLocalAndRemoteCacheData,
            timeoutInterval: 60
        ))
        // Register with the controller so HTTP route handlers
        // (PPVRoutes) can dispatch synthetic keypresses (PageUp /
        // PageDown / Enter) into the PPV browser as the user clicks
        // PREV / NEXT / SELECT on the iOS Remote.
        WebChannelController.shared.register(view)
        // Inject parameters come from the currently-tuned station
        // (set by PlaybackController before this view appears). Cache
        // them on the coordinator so didFinish doesn't have to
        // re-resolve them mid-load.
        context.coordinator.captureInjectConfig(url: url)
        return view
    }

    func updateNSView(_ nsView: WKWebView, context: Context) {
        // Only re-load if the URL changed (e.g. user re-tuned to a
        // different web channel). Avoids needless reloads on SwiftUI
        // body re-evaluations.
        if nsView.url != url {
            context.coordinator.cancelInjectTimers()
            context.coordinator.captureInjectConfig(url: url)
            nsView.load(URLRequest(
                url: url,
                cachePolicy: .reloadIgnoringLocalAndRemoteCacheData,
                timeoutInterval: 60
            ))
        }
    }

    static func dismantleNSView(_ nsView: WKWebView, coordinator: Coordinator) {
        coordinator.cancelInjectTimers()
        // Stop any media (notably the guide channel's <audio>
        // background music) immediately. Seen 2026-04-27: on the Mac
        // the guide audio kept playing after changing to another
        // channel. WKWebView keeps the page alive +
        // decoding for several seconds after SwiftUI detaches the
        // NSViewRepresentable; without an explicit pause + navigate,
        // the audio bleeds into the next channel.
        //
        // pause()+muted=true defends against any stale autoplay
        // attempt; loading about:blank tears the document down so
        // the audio element is GC'd entirely. Both calls are
        // best-effort: if WKWebView is mid-teardown the JS may
        // never run, but the about:blank load forces a navigation
        // commit which by itself unloads the page.
        nsView.evaluateJavaScript(
            "document.querySelectorAll('audio,video').forEach(m => {"
            + " try { m.pause(); m.muted = true; } catch (e) {}"
            + "});",
            completionHandler: nil
        )
        nsView.stopLoading()
        if let blank = URL(string: "about:blank") {
            nsView.load(URLRequest(url: blank))
        }
    }

    /// Owns the WKNavigationDelegate callbacks + the inject retry/poll
    /// state machine. One Coordinator per WebChannelView instance —
    /// SwiftUI keeps it alive across body re-evaluations.
    @MainActor
    // Coordinator is created and used exclusively on the main thread
    // via SwiftUI's NSViewRepresentable contract. The Timer + Task
    // callbacks all hop back to @MainActor before touching mutable
    // state. @unchecked Sendable lets Swift 6 strict concurrency
    // accept the [weak self, weak webView] captures inside those
    // sendable closures.
    final class Coordinator: NSObject, WKNavigationDelegate, @unchecked Sendable {
        // The URL we're currently trying to load. Stored so navigation-
        // failure retries can re-call load() — webView.url is nil after
        // a provisional failure (load never committed).
        private var targetURL: URL?

        // Tunables loaded from the current station's config.
        private var injectJs: String?
        private var injectDelayMs: Int = 3000
        private var injectPollMs: Int = 30000

        // Initial-attempt budget — matches Linux's _inject_max.
        private let initialMaxAttempts = 15
        private var initialAttempt = 0

        // Active timers so we can cancel on URL change / dismantle.
        private var initialTimer: Timer?
        private var pollTimer: Timer?
        private var navRetryTimer: Timer?
        private var navRetryAttempt: Int = 0
        private let navRetryMaxAttempts = 12   // ~1 min @ 5s intervals

        func captureInjectConfig(url: URL) {
            targetURL = url
            navRetryAttempt = 0
            let station = PlayerState.shared.currentStation
            injectJs = station?.webInjectJs
            injectDelayMs = station?.webInjectDelay ?? 3000
            injectPollMs = station?.webInjectPoll ?? 30000
        }

        func cancelInjectTimers() {
            initialTimer?.invalidate(); initialTimer = nil
            pollTimer?.invalidate(); pollTimer = nil
            navRetryTimer?.invalidate(); navRetryTimer = nil
            initialAttempt = 0
            navRetryAttempt = 0
        }

        // MARK: - WKNavigationDelegate

        func webView(_ webView: WKWebView, didFinish navigation: WKNavigation!) {
            // Reset retry state — fresh load gets a fresh budget.
            cancelInjectTimers()
            // Drop the channel-transition black overlay — the new
            // page has finished loading, the user should see it.
            Task { @MainActor in PlayerState.shared.endChannelTransition() }
            // Force keyboard focus to the WKWebView. Without this,
            // tuning to a web channel leaves the WebView mounted but
            // unfocused, and remote / keyboard presses go to whatever
            // was focused before (typically nothing useful in kiosk).
            // The player window had to be clicked before keys would
            // register on first tune-in. Asserting first responder on
            // didFinish removes that step. Re-tunes also pass through
            // here so leaving + returning to the channel re-focuses too.
            DispatchQueue.main.async {
                webView.window?.makeFirstResponder(webView)
            }
            guard let js = injectJs, !js.isEmpty else { return }

            initialTimer = Timer.scheduledTimer(
                withTimeInterval: TimeInterval(injectDelayMs) / 1000.0,
                repeats: false
            ) { [weak self, weak webView] _ in
                guard let self, let webView else { return }
                Task { @MainActor in
                    self.tryInitialInject(webView: webView, js: js)
                }
            }
        }

        // Render/content-process death recovery. WKWebView's web
        // content process can be jettisoned on long idle / memory
        // pressure. When it dies on an ALREADY-loaded page there is
        // NO navigation-failure callback — the view just goes blank
        // (lit-black) and stays black until the channel changes and
        // the view reloads. Same symptom + same class of bug as
        // Linux Qt's WebEngineView render-process death; reload the
        // last target URL so web channels (guide / music / weather)
        // self-heal instead of needing a channel-flip. Apple's
        // documented recovery for this delegate is exactly reload().
        func webViewWebContentProcessDidTerminate(_ webView: WKWebView) {
            guard let url = targetURL else { return }
            webView.load(URLRequest(
                url: url,
                cachePolicy: .reloadIgnoringLocalAndRemoteCacheData,
                timeoutInterval: 15))
        }

        // Navigation failure handling. Cold-boot scenario on the Mac
        // mini: app auto-launches faster than the network is fully up.
        // First WKWebView load() for an external URL (weather.com/retro)
        // fails because DNS hasn't resolved yet. Without this handler
        // the WebView shows a black screen forever — only changing
        // channels rebuilds the view + retries.
        //
        // Both didFail and didFailProvisional fire for different
        // failure modes; route both through the same retry path.
        // Retry every 5s for up to ~1 min, then give up (something
        // beyond network is broken at that point).
        func webView(_ webView: WKWebView, didFailProvisionalNavigation navigation: WKNavigation!, withError error: Error) {
            scheduleNavRetry(webView: webView, error: error)
        }

        func webView(_ webView: WKWebView, didFail navigation: WKNavigation!, withError error: Error) {
            scheduleNavRetry(webView: webView, error: error)
        }

        private func scheduleNavRetry(webView: WKWebView, error: Error) {
            navRetryAttempt += 1
            guard navRetryAttempt <= navRetryMaxAttempts else {
                NSLog("%@", "[WebChannel] navigation failed permanently after \(navRetryAttempt - 1) retries: \(error.localizedDescription)")
                return
            }
            NSLog("%@", "[WebChannel] navigation failed (\(error.localizedDescription)) — retry \(navRetryAttempt)/\(navRetryMaxAttempts) in 5s")
            navRetryTimer?.invalidate()
            navRetryTimer = Timer.scheduledTimer(
                withTimeInterval: 5.0, repeats: false
            ) { [weak self, weak webView] _ in
                guard let self, let webView else { return }
                Task { @MainActor in
                    guard let url = self.targetURL else { return }
                    webView.load(URLRequest(url: url))
                }
            }
        }

        // MARK: - Inject state machine

        private func tryInitialInject(webView: WKWebView, js: String) {
            initialAttempt += 1
            let wrapped = "(function() { \(js) })()"
            webView.evaluateJavaScript(wrapped) { [weak self, weak webView] result, error in
                Task { @MainActor in
                    guard let self else { return }
                    if let error = error {
                        NSLog("%@", "[WebChannel] inject error attempt \(self.initialAttempt): \(error.localizedDescription)")
                    }
                    // Truthy result = "did something, page is ready".
                    // Falsy = retry until budget exhausted.
                    if Self.isTruthy(result) {
                        NSLog("%@", "[WebChannel] inject succeeded on attempt \(self.initialAttempt)")
                        self.initialAttempt = 0
                        self.scheduleNextPoll(webView: webView, js: js)
                    } else if self.initialAttempt < self.initialMaxAttempts {
                        self.initialTimer = Timer.scheduledTimer(
                            withTimeInterval: 2.0, repeats: false
                        ) { [weak self, weak webView] _ in
                            guard let self, let webView else { return }
                            Task { @MainActor in
                                self.tryInitialInject(webView: webView, js: js)
                            }
                        }
                    } else {
                        NSLog("%@", "[WebChannel] inject gave up after \(self.initialAttempt) attempts; will keep polling in case page state changes")
                        self.initialAttempt = 0
                        // Even if initial gave up, kick the poll —
                        // page might enter the "needs click" state later.
                        self.scheduleNextPoll(webView: webView, js: js)
                    }
                }
            }
        }

        private func scheduleNextPoll(webView: WKWebView?, js: String) {
            guard injectPollMs > 0 else { return }
            pollTimer?.invalidate()
            pollTimer = Timer.scheduledTimer(
                withTimeInterval: TimeInterval(injectPollMs) / 1000.0,
                repeats: false
            ) { [weak self, weak webView] _ in
                guard let self, let webView else { return }
                Task { @MainActor in
                    self.runPollInject(webView: webView, js: js)
                }
            }
        }

        private func runPollInject(webView: WKWebView, js: String) {
            let wrapped = "(function() { \(js) })()"
            webView.evaluateJavaScript(wrapped) { [weak self, weak webView] result, _ in
                Task { @MainActor in
                    guard let self, let webView else { return }
                    if Self.isTruthy(result) {
                        NSLog("[WebChannel] poll re-injected (page had reset)")
                    }
                    // Schedule next poll regardless of outcome.
                    self.scheduleNextPoll(webView: webView, js: js)
                }
            }
        }

        /// JS booleans / non-zero numbers / non-empty strings = truthy.
        /// nil + NSNull + 0 + "" = falsy. Mirrors what `if (result)`
        /// does in the Linux WebRender callback.
        private static func isTruthy(_ value: Any?) -> Bool {
            guard let value = value else { return false }
            if value is NSNull { return false }
            if let b = value as? Bool { return b }
            if let n = value as? NSNumber { return n.intValue != 0 }
            if let s = value as? String { return !s.isEmpty }
            return true
        }
    }
}

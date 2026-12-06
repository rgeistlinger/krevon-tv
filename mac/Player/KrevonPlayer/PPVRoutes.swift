//
//  PPVRoutes.swift
//  KrevonPlayer
//
//  PPV (Pay-Per-View) channel support, Path B from the architecture
//  discussion: most endpoints reverse-proxy straight to master, only
//  the actual play_file action and `/player/ppv/back` are handled
//  locally because they need to drive THIS box's mpv.
//
//  Why proxy instead of sync + reimplement:
//   - master is the single source of truth for the PPV catalog,
//     TMDB metadata, poster images, and the static HTML/JS UI
//   - proxying means zero drift if master changes the PPV browser
//   - zero new sync code, zero duplicated catalog/TMDB logic
//   - we already require master reachable for everything else the
//     player does, so adding PPV proxying doesn't change failure modes
//
//  Endpoints we expose (and their routing):
//   GET  /static/ppv/**              → proxy GET to master (HTML/JS/CSS)
//   GET  /ppv/{channel}              → proxy GET to master (movie list)
//   (poster images are NOT proxied — see proxyGETWithImageRewrite,
//    which rewrites image_url in /ppv/{channel} responses to point
//    directly at master so WebKit fetches them without us in the path)
//   POST /ppv/{channel}/play_file    → LOCAL: credit gate forward + local mpv play
//   POST /player/ppv/back            → LOCAL: stop mpv, re-tune the channel
//                                              so the WebView re-asserts
//

import Foundation
import Vapor

/// Hardwired PPV browse-channel number. Mirrors master's
/// `ppv_bootstrap.PPV_CHANNEL`. Sibling reserved channels: 1 (Guide),
/// 4 (Games browse). 2026-05-01: replaced per-player
/// `settings.ppvChannel` (default 299) with a fleet-wide hardwire.
let PPV_CHANNEL: Int = 3

enum PPVRoutes {

    /// Register all PPV routes on the player's Vapor app. Called once
    /// at boot from `PlayerServer.registerRoutes`.
    static func register(on app: Application) {

        // ---------------- Static HTML/JS/CSS (proxied) ---------------

        // GET /static/**
        // Catches everything under /static/, not just /static/ppv/.
        // The PPV browser's ppv.html includes ../krevon_client.js and
        // ../common.js (from /static/) — without those scripts loaded,
        // window.krevonApi is undefined and the channel auto-detect
        // fails with "No channel specified." Proxying the whole tree
        // also covers any future master UI that the player might
        // someday host (themes, music_playlist.json, etc.) without
        // needing to whitelist new paths.
        app.get("static", "**") { req async throws -> Response in
            try await proxyGET(req: req, masterPath: req.url.path, masterQuery: req.url.query)
        }

        // ---------------- Movie data (proxied + rewritten) -----------

        // GET /ppv/{channel} — list of movies with TMDB metadata.
        // Proxied to master, but we rewrite each item's `image_url`
        // from the relative form (`/ppv/image/...`) to an absolute
        // master URL so WebKit fetches posters DIRECTLY from master,
        // bypassing our proxy entirely. Why: proxying binary image
        // bodies through Vapor + URLSession.shared.data was wedging
        // WebContent on specific exchanges (Buffalo '66 reproducibly).
        // Master is always reachable on the same LAN (player can't
        // function without it), so direct access is safe — and the
        // TMDB-direct URLs already in the catalog prove the browser
        // is happy fetching posters cross-origin.
        // No /ppv/image/** route at all anymore — nothing should hit
        // it once image_url rewriting is in place.
        app.get("ppv", ":channel") { req async throws -> Response in
            try await proxyGETWithImageRewrite(req: req)
        }

        // GET /ppv/movies/all — the PPV Movies admin page's catalog.
        // Same story as /ppv/{channel}: player has no TMDB key / cache,
        // so a local scan returns all "UNMATCHED" with no posters. We
        // forward to master and rewrite image_url fields inside the
        // `movies` array so posters fetch directly from master.
        // PortalProxy's blocklist refuses all /ppv/** paths that aren't
        // registered here, so without this route the admin page hitting
        // /ppv/movies/all gets 404 and renders empty.
        app.get("ppv", "movies", "all") { req async throws -> Response in
            try await proxyGETWithImageRewrite(req: req, rewriteKey: "movies")
        }

        // GET /ppv/credits/** — credit status / rented list / history.
        // The PPV browser HUD fetches `ppv/credits/status` on load and
        // again after each purchase to refresh the "X / Y remaining"
        // display. All credit reads go to master since master owns the
        // ledger.
        app.get("ppv", "credits", "**") { req async throws -> Response in
            try await proxyGET(req: req, masterPath: req.url.path, masterQuery: req.url.query)
        }

        // POST /ppv/credits/** — admin portal's "Rent with 1 credit"
        // popup posts directly to /ppv/credits/try-purchase (bypassing
        // play_file because the user isn't tuning to the PPV channel
        // yet; they just want the credit debited and the movie queued
        // as rented). Without this route, the POST hits Vapor's default
        // 404 and the UI error-match branch ("credit" substring) flashes
        // a misleading "Out of credits" message even when the user has
        // a full week of credits. Forward straight to master — the
        // ledger lives there.
        app.post("ppv", "credits", "**") { req async throws -> Response in
            let bodyData: Data = {
                guard var buf = req.body.data,
                      let bytes = buf.readBytes(length: buf.readableBytes) else { return Data() }
                return Data(bytes)
            }()
            let json = (try? JSONSerialization.jsonObject(with: bodyData) as? [String: Any]) ?? [:]
            let (status, data) = try await proxyPOST(path: req.url.path, jsonBody: json)
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            return Response(
                status: HTTPResponseStatus(statusCode: status),
                headers: headers,
                body: .init(data: data)
            )
        }

        // ---------------- Local: play_file + back --------------------

        // POST /ppv/{channel}/play_file
        // Body: {"file_path": "..."} — master-relative content path.
        // The filename is NOT in the URL (despite the Linux master's
        // earlier route shape suggesting otherwise) — ppv.js posts to
        // exactly this two-segment path. We extract the basename from
        // file_path inside the handler for the credit-gate forward.
        // Step 1: forward credit gate to master so the credit gets
        //         debited in the master DB (single source of truth).
        // Step 2: on success, resolve the content path to a master
        //         /media/stream URL via Storage.resolveContentPath
        //         and play it via mpv.
        // 402 from master ("out of credits") is forwarded to the caller
        // unchanged so the JS UI can display the standard out-of-credits
        // message.
        app.post("ppv", ":channel", "play_file") { req async throws -> Response in
            try await handlePlayFile(req: req)
        }

        // POST /ppv/{channel}/key/{name}
        // The iOS Remote's PPV PREV / NEXT / SELECT buttons map to
        // PageDown / PageUp / Enter respectively. On Linux these go
        // through the player's command queue and synthesize real key
        // events on the embedded browser. We don't have a queue —
        // instead we evaluate JS in the active WKWebView to dispatch
        // a synthetic keydown event that the PPV ppv.js listens for.
        app.post("ppv", ":channel", "key", ":name") { req async throws -> Response in
            try await handleKey(req: req)
        }

        // POST /player/ppv/back
        // The WebView's "back" button hits this. We stop the mpv
        // playback (which is showing the rented movie) and re-tune
        // the current channel so the WebView reasserts itself in
        // ContentView's ZStack (driven by PlayerState.currentWebURL).
        app.post("player", "ppv", "back") { req async throws -> Response in
            try await handleBack(req: req)
        }

        // POST /ppv/stream/start
        // The PPV movies admin page's "Stream in browser" button posts
        // here to get a signed token + a master-absolute HLS URL. We
        // can't satisfy this locally — master holds the rental ledger,
        // the media filesystem, and the token-signing secret. Forward
        // to master and rewrite the returned stream_url to an
        // absolute master URL so the browser fetches the playlist +
        // segments from master directly (one-hop, no proxy bandwidth).
        //
        // Timeout: master blocks /stream/start for up to ~30s waiting
        // for the broadcaster to write its first HLS segment, so the
        // URL we hand back is immediately fetchable. We allow 45s to
        // outlast that window — same as the Linux Python forwarder.
        app.post("ppv", "stream", "start") { req async throws -> Response in
            guard let masterBase = SettingsStore.shared.current.masterURL,
                  !masterBase.isEmpty else {
                throw Abort(.serviceUnavailable, reason: "This is a player box but master_url is not configured.")
            }
            let bodyData: Data = {
                guard var buf = req.body.data,
                      let bytes = buf.readBytes(length: buf.readableBytes) else { return Data() }
                return Data(bytes)
            }()
            let json = (try? JSONSerialization.jsonObject(with: bodyData) as? [String: Any]) ?? [:]
            let (status, data) = try await proxyPOST(
                path: "/ppv/stream/start",
                jsonBody: json,
                timeout: 45
            )

            // On success: rewrite stream_url to an absolute master URL
            // (mirror of what krevon/server/api/ppv.py does in the
            // Python player→master forward). On error: pass the master
            // status + body through unchanged so the browser surfaces
            // the real error (rental gate, file missing, encoder
            // refused, etc.) instead of a generic 502.
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            if (200..<300).contains(status),
               var parsed = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
               let rel = parsed["stream_url"] as? String,
               rel.hasPrefix("/") {
                let trimmed = masterBase.hasSuffix("/")
                    ? String(masterBase.dropLast())
                    : masterBase
                parsed["stream_url"] = "\(trimmed)\(rel)"
                let rewritten = try JSONSerialization.data(withJSONObject: parsed)
                return Response(
                    status: HTTPResponseStatus(statusCode: status),
                    headers: headers,
                    body: .init(data: rewritten)
                )
            }
            return Response(
                status: HTTPResponseStatus(statusCode: status),
                headers: headers,
                body: .init(data: data)
            )
        }
    }

    // MARK: - Reverse-proxy helper

    /// Forward a GET request to master and stream the response body
    /// back to the original caller. Preserves the response status,
    /// content-type, and other relevant headers. Body is buffered
    /// (not streamed line-by-line) because PPV responses are small
    /// (HTML, JSON, single poster images at most a few hundred KB).
    /// File-internal so SetupRoutes can defer to it once setup is complete
    /// and bundled portal.css / setup.* should yield to master's current
    /// versions instead of staying frozen at .app build time.
    static func proxyGET(req: Request, masterPath: String, masterQuery: String?) async throws -> Response {
        guard let masterBase = SettingsStore.shared.current.masterURL,
              !masterBase.isEmpty else {
            throw Abort(.serviceUnavailable, reason: "no master_url configured — set settings.json masterURL")
        }

        // Build the master URL by passing through req.url.string — the
        // raw, percent-encoded path+query that the browser sent us.
        // We do NOT re-encode anything: an earlier attempt to call
        // addingPercentEncoding(.urlPathAllowed) on req.url.path
        // double-encoded the percent sign itself (the path was already
        // %20-encoded; the % then became %25, producing absurdities
        // like "Audreys%2520Children%25202025"). req.url.string
        // preserves byte-for-byte what came in over the wire, so the
        // upstream URL is identical to what the browser asked for.
        let raw = req.url.string
        let urlString = masterBase + raw
        guard let upstreamURL = URL(string: urlString) else {
            throw Abort(.badRequest, reason: "could not build upstream URL: \(urlString)")
        }

        // Diagnostic: keep one line per request for now so we can spot
        // any browser/master URL mismatches at a glance.
        NSLog("%@", "[PPV proxy] in=\(req.url.string) → upstream=\(upstreamURL.absoluteString)")

        var upstreamReq = URLRequest(url: upstreamURL)
        upstreamReq.httpMethod = "GET"
        upstreamReq.timeoutInterval = 10
        // Defeat URLSession's heuristic GET cache so a master redeploy
        // (new ppv.js, new poster image, etc.) reaches the user
        // immediately. Same-LAN fetch costs ~10ms.
        upstreamReq.cachePolicy = .reloadIgnoringLocalCacheData

        // Forward Accept / Accept-Language but DROP Range. The PPV
        // browser's <audio> element issues a Range: bytes=0-1 probe to
        // sniff whether the server supports byte-range seeking. Master
        // honored that with a 206 + 2 bytes, the audio element then
        // re-requested, and the cycle repeated thousands of times per
        // second — saturating the Vapor event loop and locking the app.
        // For PPV background music we don't need seeking; serving the
        // full file with 200 OK once makes the browser happy and
        // eliminates the request storm.
        for (name, value) in req.headers {
            switch name.lowercased() {
            case "accept-language":
                upstreamReq.setValue(value, forHTTPHeaderField: name)
            default:
                break
            }
        }
        // Force `accept: */*` upstream so master's auth_gate doesn't
        // see the browser's `accept: text/html` and redirect /static/*.html
        // requests to /static/login.html — same fix as in PortalProxy.
        // Without this, every /static/* page proxied via this route
        // (which catches /static/** before PortalProxy's catch-all)
        // came back as login.html and the user got bounced.
        upstreamReq.setValue("*/*", forHTTPHeaderField: "accept")

        let (data, response): (Data, URLResponse)
        do {
            // Relayed for whoever asked: the pairing token goes along
            // only where MasterPairing.relayMayCarryToken allows
            // (never /system/**, never …/setup-pin). 2026-11-28.
            (data, response) = try await URLSession.shared.masterData(
                relaying: upstreamReq, callerIsThisMac: false)
        } catch {
            // Master unreachable — return a 502-style error so the
            // PPV UI can show a clear "master is down" message.
            throw Abort(.badGateway, reason: "server unreachable: \(error.localizedDescription)")
        }

        guard let http = response as? HTTPURLResponse else {
            throw Abort(.badGateway, reason: "unexpected upstream response type")
        }
        NSLog("%@", "[PPV proxy] upstream returned \(http.statusCode) (\(data.count) bytes) for \(upstreamURL.absoluteString)")

        // Build Vapor response: same status, copy a few important headers.
        // We deliberately DO NOT forward content-length or content-encoding.
        // URLSession decompresses gzipped responses transparently and hands
        // us the decompressed bytes — but the upstream content-length is
        // still the compressed byte count. Forwarding that wrong length
        // caused WebKit to fail every poster decode with WEBP err=-50.
        // Letting Vapor compute Content-Length from the actual body fixes it.
        let status = HTTPResponseStatus(statusCode: http.statusCode)
        var headers = HTTPHeaders()
        for (name, value) in http.allHeaderFields {
            guard let n = name as? String, let v = value as? String else { continue }
            switch n.lowercased() {
            case "content-type", "cache-control", "etag", "last-modified":
                headers.add(name: n, value: v)
            default:
                break
            }
        }
        return Response(status: status, headers: headers, body: .init(data: data))
    }

    /// Variant of proxyGET that intercepts the JSON body and rewrites
    /// any relative `image_url` (`/ppv/image/...`) into an absolute
    /// master URL. Used for `/ppv/{channel}` and `/ppv/movies/all` so
    /// the PPV browser + Movies admin page fetch posters directly from
    /// master instead of through us. Eliminates the binary-body proxy
    /// path entirely for poster images.
    ///
    /// `rewriteKey` names the JSON field containing the array of items
    /// to scan. Master's `/ppv/{channel}` uses `"contents"`;
    /// `/ppv/movies/all` uses `"movies"`. Pass whichever the endpoint
    /// returns.
    private static func proxyGETWithImageRewrite(req: Request, rewriteKey: String = "contents") async throws -> Response {
        // Reuse the existing proxy to fetch + handle errors.
        let upstream = try await proxyGET(req: req, masterPath: req.url.path, masterQuery: req.url.query)

        // If master didn't return 2xx or it isn't JSON, pass through unchanged.
        let ct = upstream.headers.first(name: .contentType) ?? ""
        guard upstream.status.code >= 200, upstream.status.code < 300, ct.contains("application/json") else {
            return upstream
        }

        // Pull the body bytes; if anything fails, fall back to passthrough.
        let buf = upstream.body.buffer ?? ByteBuffer()
        guard let bytes = buf.getBytes(at: 0, length: buf.readableBytes),
              let masterBase = SettingsStore.shared.current.masterURL,
              !masterBase.isEmpty,
              var json = try? JSONSerialization.jsonObject(with: Data(bytes)) as? [String: Any],
              var items = json[rewriteKey] as? [[String: Any]] else {
            return upstream
        }

        for i in 0..<items.count {
            if let img = items[i]["image_url"] as? String,
               (img.hasPrefix("/ppv/") || img.hasPrefix("/library/")) {
                // Both URL shapes are master-relative: /ppv/image/...
                // is the legacy PPV-editor upload path, /library/poster
                // is what the universal-library editor writes when a
                // user uploads a custom movie poster (M5b 2026-04-22).
                // Either way, prepend master's base so the PPV browser
                // fetches direct from master.
                items[i]["image_url"] = masterBase + img
            }
        }
        json[rewriteKey] = items

        guard let rewritten = try? JSONSerialization.data(withJSONObject: json) else {
            return upstream
        }
        var headers = HTTPHeaders()
        headers.add(name: "content-type", value: "application/json")
        return Response(status: .ok, headers: headers, body: .init(data: rewritten))
    }

    /// Forward a POST with JSON body to master, return the parsed JSON.
    /// Used by the credit gate. Returns the raw bytes + status so the
    /// caller can inspect both (e.g. propagate 402 to the frontend).
    private static func proxyPOST(path: String, jsonBody: [String: Any], timeout: TimeInterval = 10) async throws -> (status: Int, body: Data) {
        guard let masterBase = SettingsStore.shared.current.masterURL,
              !masterBase.isEmpty else {
            throw Abort(.serviceUnavailable, reason: "no master_url configured")
        }
        guard let url = URL(string: "\(masterBase)\(path)") else {
            throw Abort(.badRequest, reason: "could not build master url for \(path)")
        }
        var upstream = URLRequest(url: url)
        upstream.httpMethod = "POST"
        upstream.setValue("application/json", forHTTPHeaderField: "Content-Type")
        upstream.timeoutInterval = timeout
        upstream.httpBody = try JSONSerialization.data(withJSONObject: jsonBody)

        // A relay too (the path can come from the caller — see the
        // /ppv/credits/** route): token only where a relay may carry it.
        let (data, response) = try await URLSession.shared.masterData(
            relaying: upstream, callerIsThisMac: false)
        guard let http = response as? HTTPURLResponse else {
            throw Abort(.badGateway, reason: "unexpected response from master")
        }
        return (http.statusCode, data)
    }

    // MARK: - play_file handler

    /// Body of the play_file request. Mirror of master's PlayFileRequest
    /// so the JS UI (which is the same code on Mac and Linux) sends an
    /// identical payload on both.
    private struct PlayFileBody: Content {
        let file_path: String
        // Resume (2026-10-10): the movie's library uuid (the watch-progress
        // key) and where to start; absent from an older page.
        let entry_uuid: String?
        let resume_seconds: Double?
    }

    private static func handlePlayFile(req: Request) async throws -> Response {
        guard let channelStr = req.parameters.get("channel"),
              let channel = Int(channelStr) else {
            throw Abort(.badRequest, reason: "channel must be an integer")
        }
        let body = try req.content.decode(PlayFileBody.self)
        let filename = (body.file_path as NSString).lastPathComponent

        NSLog("%@", "[PPV] play_file ch=\(channel) file=\(body.file_path)")

        // Step 1: credit gate via master. Forward the basename only —
        // matches what the Linux player's PPVCreditIO sends. Master
        // owns the per-week purchase ledger.
        let (gateStatus, gateBody): (Int, Data)
        do {
            (gateStatus, gateBody) = try await proxyPOST(
                path: "/ppv/credits/try-purchase",
                jsonBody: ["filename": filename]
            )
        } catch {
            NSLog("%@", "[PPV] credit gate forward failed: \(error)")
            // 503 + a user-visible message lets the UI tell the user
            // "try again in a moment" instead of failing silently.
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            return Response(
                status: .serviceUnavailable,
                headers: headers,
                body: .init(string:
                    "{\"error\":\"Cannot reach server to verify credits: \(error.localizedDescription)\"}"
                )
            )
        }

        // 402 = out of credits. Forward verbatim.
        if gateStatus == 402 {
            NSLog("%@", "[PPV] out of credits for \(filename) — forwarding 402")
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            return Response(
                status: .paymentRequired,
                headers: headers,
                body: .init(data: gateBody)
            )
        }
        // Any other non-2xx from master → bubble up.
        guard (200..<300).contains(gateStatus) else {
            NSLog("%@", "[PPV] credit gate returned \(gateStatus): \(String(data: gateBody, encoding: .utf8) ?? "")")
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "application/json")
            return Response(
                status: HTTPResponseStatus(statusCode: gateStatus),
                headers: headers,
                body: .init(data: gateBody)
            )
        }

        // Step 2: resolve master-relative path → master /media/stream
        // URL (same path Storage uses for schedule items).
        let localURL: URL
        do {
            localURL = try Storage.resolveContentPath(body.file_path)
        } catch {
            NSLog("%@", "[PPV] could not resolve content path \(body.file_path): \(error)")
            // Credit was already debited at master — auto-refund by
            // queueing a finalize-watch with watched_seconds=0. Master's
            // PPVCreditIO.finalize_watch refunds purchases under the
            // grace threshold, so 0s qualifies as long as we get the
            // call through within the same week. PendingFinalizes is the
            // right tool: it tries master immediately on next drain
            // (we kick one off here), and survives master being down by
            // persisting to disk for next-boot/next-network drain.
            // Without this, a misconfigured master URL would silently
            // burn the user's PPV credit.
            await PendingFinalizes.shared.enqueue(filename: filename, watchedSeconds: 0)
            Task { await PendingFinalizes.shared.drain() }
            throw Abort(
                .internalServerError,
                reason: "could not resolve PPV file path (credit auto-refund queued): \(error)"
            )
        }

        // Step 3: tell the local mpv to play this file. PlaybackController
        // gets a new method (playSinglePPVFile) that:
        //   - stops any current playback
        //   - clears the WebView (PlayerState.currentWebURL = nil)
        //   - loads the file via VideoPlayer.loadBlock with a single entry
        //   - on completion, re-tunes the channel so the WebView reasserts
        // Watch-progress context (household user + the movie's length),
        // the same as the TV Shows play-native path.
        let user = AuthLocal.currentUserOrPlayerLocal(req)
        var duration: Double? = nil
        if let uuid = body.entry_uuid, !uuid.isEmpty {
            duration = (try? WatchProgress.entryForPlayback(uuid: uuid))??.duration
        }
        await PlaybackController.shared.playSinglePPVFile(
            channel: channel,
            url: localURL,
            filename: filename,
            entryUUID: (body.entry_uuid?.isEmpty == false) ? body.entry_uuid : nil,
            userId: user?.id,
            resumeSeconds: max(0, body.resume_seconds ?? 0),
            durationSeconds: duration
        )

        var okHeaders = HTTPHeaders()
        okHeaders.add(name: "content-type", value: "application/json")
        return Response(
            status: .ok,
            headers: okHeaders,
            body: .init(string:
                "{\"success\":true,\"channel\":\(channel),\"file\":\"\(filename)\"}"
            )
        )
    }

    // MARK: - key handler

    /// POST /ppv/{channel}/key/{name}
    /// Dispatch a synthetic keydown event into the active WKWebView so
    /// the PPV browser's ppv.js handler picks it up. Maps the iOS
    /// Remote's PREV/NEXT/SELECT to PageDown/PageUp/Enter (the same
    /// keys ppv.js listens for on Linux when a real keyboard is wired
    /// to the X11 player).
    private static func handleKey(req: Request) async throws -> Response {
        guard let name = req.parameters.get("name") else {
            throw Abort(.badRequest, reason: "missing :name")
        }
        let allowed: Set<String> = [
            "PageUp", "PageDown", "Enter",
            "ArrowLeft", "ArrowRight", "ArrowUp", "ArrowDown",
        ]
        guard allowed.contains(name) else {
            throw Abort(.badRequest, reason: "key must be PageUp/PageDown/Enter/Arrow* (got \(name))")
        }
        NSLog("%@", "[PPV] dispatch key \(name) to active WebView")
        await MainActor.run {
            WebChannelController.shared.dispatchKey(name)
        }
        var headers = HTTPHeaders()
        headers.add(name: "content-type", value: "application/json")
        return Response(
            status: .ok,
            headers: headers,
            body: .init(string: "{\"success\":true,\"key\":\"\(name)\"}")
        )
    }

    // MARK: - back handler

    private static func handleBack(req: Request) async throws -> Response {
        // Always tune to the PPV channel. The Remote's "PPV" button
        // hits this endpoint to switch INTO the PPV browser from any
        // channel; the in-browser back button hits the same endpoint
        // to exit a playing movie back to the lobby. Both cases want
        // the same end state: mpv stopped, the configured PPV channel
        // tuned, WebChannelView reasserted in ContentView's ZStack.
        // PPV is hardwired to channel 3 across the fleet (matches
        // master's ppv_bootstrap; sibling reserved channels are 1
        // for Guide and 4 for Games browse). Was a per-player setting
        // (settings.ppvChannel, default 299) until 2026-05-01.
        let channel = PPV_CHANNEL
        NSLog("%@", "[PPV] back/tune-to-PPV → channel \(channel)")
        // Finalize first so master applies the grace-period refund rule
        // before we stop playback. No-op if nothing is actively playing
        // as PPV (e.g. user pressed PPV from a regular channel).
        await PlaybackController.shared.finalizePPVIfActive()
        await MainActor.run { VideoPlayer.shared.stop() }
        _ = try await PlaybackController.shared.tuneAndPlay(channel: channel)
        var okHeaders = HTTPHeaders()
        okHeaders.add(name: "content-type", value: "application/json")
        return Response(
            status: .ok,
            headers: okHeaders,
            body: .init(string: "{\"ok\":true}")
        )
    }
}

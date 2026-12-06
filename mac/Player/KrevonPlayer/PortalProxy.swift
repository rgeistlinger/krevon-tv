//
//  PortalProxy.swift
//  KrevonPlayer
//
//  Catch-all GET proxy that forwards anything not handled locally to
//  master. Lets the Mac player expose the same web portal master does
//  (the admin/control UI in krevon_server/static/) without us having to
//  reimplement every page.
//
//  How it interacts with everything else:
//   - Vapor matches specific routes first, so /player/*, /ppv/{ch},
//     /static/**, /system/* all win against this catch-all
//   - Anything else (/, /index.html, /catalog.html, /livetv.html,
//     /favicon.ico, /api/* reads, etc.) falls through to here and
//     gets proxied
//   - POST/PUT/DELETE are intentionally not proxied — admin writes
//     should go to master directly (via Krevon Studio)
//
//  Reuses PPVRoutes.proxyGET internals via a small helper that mirrors
//  the same passthrough behavior (req.url.string verbatim, no
//  re-encoding, no Range, no content-length forwarding).
//

import Foundation
import Vapor

enum PortalProxy {

    /// Dedicated URLSession for portal proxy fetches. Don't share
    /// `URLSession.shared` — a stuck PPV poster fetch (also on
    /// `.shared` historically) could starve the portal connection
    /// pool, and any cookie/cache state set by other subsystems
    /// would silently leak in. This session is lazy + nonisolated,
    /// so first use builds it and every subsequent call reuses.
    private static let proxySession: URLSession = {
        let config = URLSessionConfiguration.default
        config.timeoutIntervalForRequest = 10
        config.timeoutIntervalForResource = 30
        config.requestCachePolicy = .reloadIgnoringLocalCacheData
        // Disable shared cookie storage; portal proxy is M2M, no
        // cookies to forward.
        config.httpCookieStorage = nil
        config.httpShouldSetCookies = false
        return URLSession(configuration: config)
    }()

    static func register(on app: Application) {
        // GET /stations/server-info — proxy to master, then PATCH the
        // role/headless/bonjour_name/server_port fields to reflect THIS
        // box's identity. The portal's common.js applyHeadlessNavTweaks
        // reads `info.role` to hide .krevon-master-only nav items
        // (Catalog, Schedule, Stations, etc.) — without this override,
        // the proxy returns role=master and the player sees all admin
        // pages it shouldn't.
        app.get("stations", "server-info") { req async throws -> Response in
            try await proxyServerInfoWithPlayerIdentity(req: req)
        }

        // GET ** — catch-all. Vapor's path matching gives specific
        // routes priority, so this only fires for unhandled paths.
        app.get("**") { req async throws -> Response in
            try await proxyToMaster(req: req)
        }

        // GET / (root). The "**" pattern doesn't always match the
        // empty path on its own, so register an explicit root handler.
        app.get { req async throws -> Response in
            try await proxyToMaster(req: req)
        }
    }

    /// Forward to master then rewrite the role-identifying fields so
    /// the portal's nav-hiding logic sees us as a player. Falls back
    /// to the unmodified upstream response if anything fails.
    private static func proxyServerInfoWithPlayerIdentity(req: Request) async throws -> Response {
        let upstream = try await proxyToMaster(req: req)
        let ct = upstream.headers.first(name: .contentType) ?? ""
        guard upstream.status.code >= 200, upstream.status.code < 300, ct.contains("application/json") else {
            return upstream
        }
        let buf = upstream.body.buffer ?? ByteBuffer()
        guard let bytes = buf.getBytes(at: 0, length: buf.readableBytes),
              var json = try? JSONSerialization.jsonObject(with: Data(bytes)) as? [String: Any] else {
            return upstream
        }

        let settings = SettingsStore.shared.current
        json["role"] = "player"
        // headless=false → portal's .krevon-livetv-nav stays visible.
        // (We don't have LiveTV streaming yet but we will, and bedroom
        // shows it because it has a display attached.)
        json["headless"] = false
        json["bonjour_name"] = settings.bonjourName
        json["server_port"] = settings.serverPort
        // Surface OUR configured master URL so player-hosted pages can
        // rebase write requests (POST /games/rent etc) against master
        // instead of trying same-origin against the player's own Vapor
        // server (which doesn't have those routes → 404). Master's own
        // /stations/server-info returns master_url=null because master
        // IS the master; we replace that with our actual master URL
        // so games_tv_browse and similar pages know where to send
        // mutations. Without this fix, every "rent a game" attempt
        // from a Mac player came back as HTTP 404 — seen
        // on prod-test 2026-05-01.
        if let masterURL = settings.masterURL, !masterURL.isEmpty {
            json["master_url"] = masterURL
        }

        guard let rewritten = try? JSONSerialization.data(withJSONObject: json) else {
            return upstream
        }
        var headers = HTTPHeaders()
        headers.add(name: "content-type", value: "application/json")
        return Response(status: .ok, headers: headers, body: .init(data: rewritten))
    }

    /// Proxy the request to master, returning master's response
    /// verbatim (status, body, content-type, cache-control, etag,
    /// last-modified). We intentionally drop content-length (URLSession
    /// may have decompressed) and Range (HTML5 audio probe storms).
    /// Same passthrough rules as PPVRoutes.proxyGET — kept separate
    /// here so the portal proxy doesn't depend on PPV internals.
    private static func proxyToMaster(req: Request) async throws -> Response {
        guard let masterBase = SettingsStore.shared.current.masterURL,
              !masterBase.isEmpty else {
            // No master configured — return a friendly placeholder
            // instead of a 503 so the casual visitor sees something.
            var headers = HTTPHeaders()
            headers.add(name: "content-type", value: "text/html; charset=utf-8")
            return Response(
                status: .ok,
                headers: headers,
                body: .init(string: """
                    <html><body style="font-family: -apple-system, sans-serif; padding: 2em; background: #0d1117; color: #e6e6e6;">
                    <h1>Krevon Player</h1>
                    <p>The web portal proxies the master's UI, but no <code>masterURL</code> is configured in settings.json.</p>
                    <p>Edit <code>~/Library/Application Support/KrevonPlayer/settings.json</code> to add it, then restart the app.</p>
                    </body></html>
                    """)
            )
        }

        // Use req.url.string verbatim — preserves browser's percent-
        // encoding, avoids the double-encode pitfalls we hit with PPV.
        let urlString = masterBase + req.url.string
        guard let upstreamURL = URL(string: urlString) else {
            throw Abort(.badRequest, reason: "could not build upstream URL: \(urlString)")
        }

        // Defense in depth: verify the URL we're about to fetch still
        // lives on the configured master host AND that scheme + port
        // also match. URL(string:) is lenient enough that pathological
        // inputs (e.g. a request path containing "@" or bare "//")
        // could theoretically shift any of {scheme, host, port} away
        // from masterBase. Without this check we'd happily proxy
        // attacker-controlled traffic to arbitrary hosts on behalf of
        // the player. Originally only checked host; expanded 2026-04-20
        // after code-review pass.
        if let masterURL = URL(string: masterBase) {
            let mismatch =
                upstreamURL.host?.lowercased() != masterURL.host?.lowercased() ||
                upstreamURL.scheme?.lowercased() != masterURL.scheme?.lowercased() ||
                upstreamURL.port != masterURL.port
            if mismatch {
                NSLog("%@", "[PortalProxy] BLOCKED: upstream \(upstreamURL.absoluteString) does not match master base \(masterBase) (scheme/host/port)")
                throw Abort(.badRequest, reason: "upstream host/scheme/port mismatch")
            }
            // Reject userinfo on the upstream URL. `URL(string:)` will
            // happily parse `http://user@evil.com@master:7979/...` and
            // return host=master, but the actual TCP connection still
            // hits evil.com. Block any URL that carries a user/password
            // component. Caught by code-review pass 2026-05-03.
            if upstreamURL.user != nil || upstreamURL.password != nil {
                NSLog("[PortalProxy] BLOCKED: upstream URL contains userinfo (user/password)")
                throw Abort(.badRequest, reason: "userinfo not allowed in upstream URL")
            }
        }

        // Deny proxying for paths in player-namespaced prefixes. The
        // catch-all `app.get("**")` would otherwise silently forward
        // any unknown /player/*, /system/*, /stream/*, /hls/*, /ppv/*
        // path to master — caller thinks they're hitting the player
        // (they got the player's IP), gets master's response. Worst
        // case: future master endpoint exposes data the player wouldn't
        // (e.g. /system/secrets). Better to 404.
        //
        // 2026-11-28: compare the path as the SERVER will read it —
        // percent-decoded, slashes collapsed — not the raw bytes.
        // "/%73ystem/db/dump" used to walk straight past this list;
        // that mattered little while the server answered anyone, but
        // this proxy's requests now carry the TV's pairing token. A
        // path with "." / ".." segments is refused outright.
        guard let path = MasterPairing.normalizedPath(req.url.path) else {
            NSLog("%@", "[PortalProxy] refusing a path with dot segments: \(req.url.path)")
            throw Abort(.notFound, reason: "no such page")
        }
        let blockedPrefixes = ["/player/", "/system/", "/stream/", "/hls/", "/ppv/"]
        for prefix in blockedPrefixes {
            if (path + "/").hasPrefix(prefix) {
                NSLog("%@", "[PortalProxy] refusing to proxy player-namespaced path: \(path)")
                throw Abort(.notFound, reason: "no such player endpoint: \(path)")
            }
        }

        var upstreamReq = URLRequest(url: upstreamURL)
        upstreamReq.httpMethod = "GET"
        upstreamReq.timeoutInterval = 10
        // Defeat URLSession's heuristic GET cache. The portal HTML +
        // JS reflect live state (health cards, station list, etc.) —
        // serving a 5-min-old cached copy means a redeploy on master
        // doesn't reach the user without restarting the player. The
        // upstream master is on the same LAN, fetching fresh costs
        // ~10ms, well worth it.
        upstreamReq.cachePolicy = .reloadIgnoringLocalCacheData
        for (name, value) in req.headers {
            switch name.lowercased() {
            case "accept-language":
                upstreamReq.setValue(value, forHTTPHeaderField: name)
            default:
                break
            }
        }
        // Force `accept: */*` on the upstream call instead of forwarding
        // the browser's `accept: text/html`. Master's auth_gate uses
        // the accept header to decide "is this a top-level browser
        // navigation? if so, redirect unauthenticated → /static/login.html".
        // Without this override, every Mac-player portal page load
        // proxied to master triggered master's redirect (master can't
        // see our local cookie — different session store) and the
        // browser ended up back on login.html even though the user
        // was successfully signed in locally. By signaling */* the
        // proxy is treated as an API call, master returns the actual
        // HTML, and the gate is left as the player's responsibility.
        upstreamReq.setValue("*/*", forHTTPHeaderField: "accept")

        let (data, response): (Data, URLResponse)
        do {
            // Relayed for whoever asked (2026-11-28): pairing token
            // only where a relay may carry it — never to /system/**.
            (data, response) = try await proxySession.masterData(
                relaying: upstreamReq, callerIsThisMac: false)
        } catch {
            throw Abort(.badGateway, reason: "server unreachable: \(error.localizedDescription)")
        }

        guard let http = response as? HTTPURLResponse else {
            throw Abort(.badGateway, reason: "unexpected upstream response")
        }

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
}

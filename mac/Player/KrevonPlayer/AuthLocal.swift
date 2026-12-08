//
//  AuthLocal.swift
//  KrevonPlayer
//
//  Mac-player port of the master's portal-auth gate.
//
//  The master's Python `krevon/auth.py` owns user records, password
//  hashing, and capability semantics. This file is the read-only Mac
//  consumer:
//
//    - Reads the user list from `runtime/users.json`, which
//      MasterSync.syncUsers() pulls from master after every DB sync.
//    - Verifies passwords locally with PBKDF2-SHA256 (CommonCrypto).
//      Same algorithm + 600k iterations as Python's
//      hashlib.pbkdf2_hmac, so a hash written on master verifies
//      cleanly here.
//    - Holds an in-memory session table backed by `sessions.json`
//      under our Application Support root; restart-safe so users
//      don't get bumped every relaunch.
//    - Exposes /auth/* endpoints + an HTML-page gate, both wired in
//      Server.swift before PortalProxy's catch-all.
//
//  The Mac player NEVER bootstraps an admin locally — accounts
//  always originate on master, identical to the Linux player path.
//

import CommonCrypto
import Foundation
#if canImport(Vapor)
import Vapor
#endif

// MARK: - User model

struct AuthUser: Codable {
    let id: String
    let username: String
    let role: String                      // "admin" | "member"
    let capabilities: [String]
    let password_hash: String
    let created: Double
    let last_login: Double

    func hasCapability(_ cap: String) -> Bool {
        if role == "admin" { return true }
        return capabilities.contains(cap)
    }

    /// Public-safe view (no hash) for /auth/me.
    func toPublicDict() -> [String: Any] {
        [
            "id": id,
            "username": username,
            "role": role,
            "capabilities": capabilities,
            "created": created,
            "last_login": last_login,
        ]
    }
}

private struct UsersFile: Codable {
    let users: [AuthUser]
}

// MARK: - Public API

enum AuthLocal {

    static let cookieName = "krevon_session"
    static let cookieMaxAgeSeconds = 30 * 24 * 3600
    private static let pbkdf2DefaultIterations: UInt32 = 600_000

    /// `~/Library/Application Support/KrevonPlayer/runtime/users.json`
    /// — written by MasterSync after pulling /auth/users-snapshot.
    static var usersFile: URL {
        Storage.runtimeDir.appendingPathComponent("users.json", isDirectory: false)
    }

    /// `~/Library/Application Support/KrevonPlayer/runtime/sessions.json`
    /// — local session table. Tokens live here so restart doesn't log
    /// everyone out.
    static var sessionsFile: URL {
        Storage.runtimeDir.appendingPathComponent("sessions.json", isDirectory: false)
    }

    // MARK: - Read

    // mtime-cached parse so /auth/me doesn't re-read+re-decode users.json
    // on every request. Invalidates whenever the file mtime changes
    // (covers MasterSync.syncUsersJSON's atomic replace).
    private static let _usersCacheLock = NSLock()
    nonisolated(unsafe) private static var _usersCache: [AuthUser] = []
    nonisolated(unsafe) private static var _usersCacheMtime: Date = Date(timeIntervalSince1970: 0)

    static func loadUsers() -> [AuthUser] {
        let attrs = try? FileManager.default.attributesOfItem(atPath: usersFile.path)
        let mtime = (attrs?[.modificationDate] as? Date) ?? Date(timeIntervalSince1970: 0)
        _usersCacheLock.lock()
        if !_usersCache.isEmpty && mtime == _usersCacheMtime {
            let cached = _usersCache
            _usersCacheLock.unlock()
            return cached
        }
        _usersCacheLock.unlock()
        guard let data = try? Data(contentsOf: usersFile),
              let parsed = try? JSONDecoder().decode(UsersFile.self, from: data)
        else {
            _usersCacheLock.lock()
            _usersCache = []
            _usersCacheMtime = mtime
            _usersCacheLock.unlock()
            return []
        }
        _usersCacheLock.lock()
        _usersCache = parsed.users
        _usersCacheMtime = mtime
        _usersCacheLock.unlock()
        return parsed.users
    }

    static func userByUsername(_ name: String) -> AuthUser? {
        let target = name.trimmingCharacters(in: .whitespacesAndNewlines).lowercased()
        return loadUsers().first { $0.username.lowercased() == target }
    }

    static func userById(_ id: String) -> AuthUser? {
        loadUsers().first { $0.id == id }
    }

    // MARK: - Password verify

    /// Verify `plain` against a stored hash in the format
    /// `pbkdf2$<iters>$<salt_b64>$<hash_b64>`. Returns false on any
    /// parse error (constant-time compare on success).
    static func verifyPassword(_ plain: String, hash: String) -> Bool {
        let parts = hash.split(separator: "$", maxSplits: 3, omittingEmptySubsequences: false)
        guard parts.count == 4, parts[0] == "pbkdf2" else { return false }
        guard let iters = UInt32(parts[1]),
              let salt = Data(base64Encoded: String(parts[2])),
              let expected = Data(base64Encoded: String(parts[3]))
        else { return false }
        guard let derived = pbkdf2(plain: plain, salt: salt,
                                   iterations: iters, length: expected.count)
        else { return false }
        // Constant-time compare.
        if derived.count != expected.count { return false }
        var diff: UInt8 = 0
        for i in 0..<derived.count { diff |= derived[i] ^ expected[i] }
        return diff == 0
    }

    private static func pbkdf2(plain: String, salt: Data,
                               iterations: UInt32, length: Int) -> Data? {
        guard let plainData = plain.data(using: .utf8) else { return nil }
        var out = Data(count: length)
        let result = out.withUnsafeMutableBytes { outPtr in
            salt.withUnsafeBytes { saltPtr in
                plainData.withUnsafeBytes { plainPtr in
                    CCKeyDerivationPBKDF(
                        CCPBKDFAlgorithm(kCCPBKDF2),
                        plainPtr.bindMemory(to: Int8.self).baseAddress,
                        plainData.count,
                        saltPtr.bindMemory(to: UInt8.self).baseAddress,
                        salt.count,
                        CCPseudoRandomAlgorithm(kCCPRFHmacAlgSHA256),
                        iterations,
                        outPtr.bindMemory(to: UInt8.self).baseAddress,
                        length
                    )
                }
            }
        }
        return result == kCCSuccess ? out : nil
    }

    // MARK: - Session store

    // Tokens are URL-safe random; map → user_id + expiry. Sessions
    // serialize to disk on every mutation so restarts survive.
    private struct SessionMeta: Codable {
        let user_id: String
        var expires: Double
        let created: Double
        var last_seen: Double
    }
    private struct SessionsFile: Codable {
        var sessions: [String: SessionMeta]
    }

    private static let sessionsLock = NSLock()

    private static func loadSessionsRaw() -> SessionsFile {
        guard let data = try? Data(contentsOf: sessionsFile),
              let parsed = try? JSONDecoder().decode(SessionsFile.self, from: data)
        else { return SessionsFile(sessions: [:]) }
        return parsed
    }

    private static func saveSessionsRaw(_ file: SessionsFile) {
        guard let data = try? JSONEncoder().encode(file) else { return }
        try? Storage.ensureDirectories()
        try? data.write(to: sessionsFile, options: .atomic)
    }

    static func createSession(forUserId userId: String) -> String {
        let token = randomURLSafeToken(byteCount: 32)
        let now = Date().timeIntervalSince1970
        sessionsLock.lock(); defer { sessionsLock.unlock() }
        var file = purgeExpired(loadSessionsRaw())
        file.sessions[token] = SessionMeta(
            user_id: userId,
            expires: now + Double(cookieMaxAgeSeconds),
            created: now,
            last_seen: now,
        )
        saveSessionsRaw(file)
        return token
    }

    static func resolveSession(token: String?) -> AuthUser? {
        guard let token, !token.isEmpty else { return nil }
        sessionsLock.lock()
        var file = loadSessionsRaw()
        guard var meta = file.sessions[token] else {
            sessionsLock.unlock()
            return nil
        }
        let now = Date().timeIntervalSince1970
        if meta.expires <= now {
            file.sessions.removeValue(forKey: token)
            saveSessionsRaw(file)
            sessionsLock.unlock()
            return nil
        }
        // Sliding refresh — only rewrite when last_seen is stale.
        if now - meta.last_seen > 6 * 3600 {
            meta.last_seen = now
            meta.expires = now + Double(cookieMaxAgeSeconds)
            file.sessions[token] = meta
            saveSessionsRaw(file)
        }
        let userId = meta.user_id
        sessionsLock.unlock()
        return userById(userId)
    }

    static func destroySession(token: String?) {
        guard let token, !token.isEmpty else { return }
        sessionsLock.lock(); defer { sessionsLock.unlock() }
        var file = loadSessionsRaw()
        if file.sessions.removeValue(forKey: token) != nil {
            saveSessionsRaw(file)
        }
    }

    private static func purgeExpired(_ file: SessionsFile) -> SessionsFile {
        let now = Date().timeIntervalSince1970
        var out = file
        out.sessions = file.sessions.filter { $0.value.expires > now }
        return out
    }

    private static func randomURLSafeToken(byteCount: Int) -> String {
        var bytes = [UInt8](repeating: 0, count: byteCount)
        _ = SecRandomCopyBytes(kSecRandomDefault, byteCount, &bytes)
        // URL-safe base64 (mirror Python's secrets.token_urlsafe).
        let b64 = Data(bytes).base64EncodedString()
            .replacingOccurrences(of: "+", with: "-")
            .replacingOccurrences(of: "/", with: "_")
            .replacingOccurrences(of: "=", with: "")
        return b64
    }

    // MARK: - Sign-in hand-off from the server's Clients page

    /// The server's answer to "whose one-time pass is this?" (its Clients
    /// page opened this TV's portal with it), asked over this TV's paired
    /// connection; that user from this TV's copy of the accounts, or nil.
    /// The pass works once and for a minute (the server's auth_handoff.py).
    static func redeemHandoff(_ ticket: String) async -> AuthUser? {
        let ticket = ticket.trimmingCharacters(in: .whitespacesAndNewlines)
        guard !ticket.isEmpty, ticket.count <= 200,
              let master = SettingsStore.shared.current.masterURL?
                  .trimmingCharacters(in: CharacterSet(charactersIn: "/")),
              !master.isEmpty,
              let url = URL(string: master + "/auth/handoff/redeem") else { return nil }
        var request = URLRequest(url: url)
        request.httpMethod = "POST"
        request.timeoutInterval = 8
        request.setValue("application/json", forHTTPHeaderField: "Content-Type")
        let secret = SettingsStore.shared.current.cachedMediaSecret
        if !secret.isEmpty {
            request.setValue(secret, forHTTPHeaderField: "X-Krevon-Media-Auth")
        }
        request.httpBody = try? JSONSerialization.data(withJSONObject: ["ticket": ticket])
        guard let (data, response) = try? await URLSession.shared.masterData(for: request),
              (response as? HTTPURLResponse)?.statusCode == 200,
              let json = try? JSONSerialization.jsonObject(with: data) as? [String: Any],
              let id = (json["user"] as? [String: Any])?["id"] as? String else { return nil }
        return userById(id)
    }

    /// Where to land after the hand-off: a path on this TV only.
    static func handoffNext(_ raw: String?) -> String {
        let p = (raw ?? "").trimmingCharacters(in: .whitespaces)
        if !p.hasPrefix("/") || p.hasPrefix("//") || p.contains("\\") || p.contains("\n") || p.contains("\r") { return "/" }
        return p
    }

    /// The Set-Cookie value for a session (the Apple TV's service writes it).
    static func sessionCookie(_ token: String) -> String {
        let f = DateFormatter()
        f.locale = Locale(identifier: "en_US_POSIX")
        f.timeZone = TimeZone(identifier: "GMT")
        f.dateFormat = "EEE, dd MMM yyyy HH:mm:ss 'GMT'"
        let expires = f.string(from: Date(timeIntervalSinceNow: TimeInterval(cookieMaxAgeSeconds)))
        return "\(cookieName)=\(token); Expires=\(expires); Max-Age=\(cookieMaxAgeSeconds); Path=/; HttpOnly; SameSite=Lax"
    }

    #if canImport(Vapor)
    // MARK: - Vapor integration (the Mac's web server; the Apple TV's own
    // service signs in with the functions above)

    /// Resolve the current user from a Vapor request's cookies.
    static func currentUser(_ req: Request) -> AuthUser? {
        let token = req.cookies[cookieName]?.string
        return resolveSession(token: token)
    }

    // MARK: - Player-webview household trust (on-TV web channels)

    /// The on-TV web channels (TV Shows, etc.) render in the player's own
    /// WKWebView, which has no session cookie — so per-user endpoints
    /// (watch-progress, playback-meta) would 401. Those requests are
    /// identifiable: loopback + the distinctive "Krevon-WebRender" UA we
    /// set on the WKWebView (WebChannelView.makeNSView). The box is a
    /// single-household appliance, so we resolve them to the "household"
    /// user (earliest-created admin). Loopback is the security boundary —
    /// the server binds 0.0.0.0, so the UA alone is NOT enough. Mirrors
    /// Python auth.current_user_or_player_local.
    private static let playerWebviewUA = "Krevon-WebRender"

    /// The household user the on-TV webview acts as: earliest-created
    /// admin (falls back to earliest user). Mirrors player_local_user().
    static func playerLocalUser() -> AuthUser? {
        let users = loadUsers()
        if users.isEmpty { return nil }
        let admins = users.filter { $0.role == "admin" }
        let pool = (admins.isEmpty ? users : admins).sorted { $0.created < $1.created }
        return pool.first
    }

    static func requestIsPlayerWebview(_ req: Request) -> Bool {
        let host = req.remoteAddress?.ipAddress ?? ""
        guard host == "127.0.0.1" || host == "::1" || host == "localhost" else {
            return false
        }
        let ua = req.headers.first(name: .userAgent) ?? ""
        return ua.contains(playerWebviewUA)
    }

    /// Like currentUser, but for endpoints the player's own webview drives:
    /// a cookie session always wins; else if the request is the local
    /// player webview, act as the household user.
    static func currentUserOrPlayerLocal(_ req: Request) -> AuthUser? {
        if let u = currentUser(req) { return u }
        if requestIsPlayerWebview(req) { return playerLocalUser() }
        return nil
    }

    /// Register `/auth/*` routes on the Vapor app.
    static func registerRoutes(on app: Application) {

        // GET /auth/needs_setup
        // Mac player NEVER bootstraps a local admin — accounts come
        // from master. Always return false so the login page shows
        // the normal sign-in form, never the create-admin form.
        app.get("auth", "needs_setup") { _ async throws -> Response in
            return jsonResponse(["needs_setup": false])
        }

        // POST /auth/setup — refused on player.
        app.post("auth", "setup") { _ async throws -> Response in
            return jsonResponse(
                ["detail": "this box is a player — accounts are managed on master"],
                status: .conflict,
            )
        }

        // GET /auth/capabilities — return a static placeholder list.
        // The Mac player doesn't render the admin Users page (that
        // page is master-served and member capability assignment
        // happens there). We expose this so `/static/users.html` does
        // SOMETHING useful if a confused operator visits it on the
        // player — but the canonical registry is master's.
        app.get("auth", "capabilities") { _ async throws -> Response in
            // Fetch live from master if reachable so the registry stays
            // in sync; fallback to empty.
            if let masterURL = SettingsStore.shared.current.masterURL,
               let url = URL(string: masterURL + "/auth/capabilities"),
               let (data, _) = try? await URLSession.shared.masterData(from: url),
               let body = String(data: data, encoding: .utf8) {
                return rawJsonResponse(body)
            }
            return jsonResponse(["capabilities": [], "presets": [:]] as [String: Any])
        }

        // POST /auth/login {username, password} → set cookie.
        app.post("auth", "login") { req async throws -> Response in
            struct Body: Content { let username: String; let password: String }
            let body: Body
            do { body = try req.content.decode(Body.self) } catch {
                return jsonResponse(["detail": "invalid body"], status: .badRequest)
            }
            guard let user = userByUsername(body.username),
                  verifyPassword(body.password, hash: user.password_hash)
            else {
                return jsonResponse(["detail": "invalid credentials"], status: .unauthorized)
            }
            let token = createSession(forUserId: user.id)
            let resp = jsonResponse([
                "ok": true,
                "user": user.toPublicDict(),
            ])
            setCookie(on: resp, token: token)
            return resp
        }

        // GET /auth/handoff?ticket=…&next=… — the server's Clients page
        // opened this portal with a one-time pass: signed in as that user.
        app.get("auth", "handoff") { req async throws -> Response in
            let next = handoffNext(req.query[String.self, at: "next"])
            guard let user = await redeemHandoff(req.query[String.self, at: "ticket"] ?? "") else {
                let q = next.addingPercentEncoding(withAllowedCharacters: .alphanumerics) ?? "%2F"
                return req.redirect(to: "/static/login.html?next=" + q)
            }
            let resp = req.redirect(to: next)
            setCookie(on: resp, token: createSession(forUserId: user.id))
            return resp
        }

        // POST /auth/logout
        app.post("auth", "logout") { req async throws -> Response in
            let token = req.cookies[cookieName]?.string
            destroySession(token: token)
            let resp = jsonResponse(["ok": true])
            clearCookie(on: resp)
            return resp
        }

        // GET /auth/me
        app.get("auth", "me") { req async throws -> Response in
            guard let user = currentUser(req) else {
                return jsonResponse(["detail": "not logged in"], status: .unauthorized)
            }
            return jsonResponse(["user": user.toPublicDict()])
        }
    }

    // MARK: - Cookie helpers

    /// Write Set-Cookie directly as a header rather than going through
    /// Vapor's `resp.cookies[name] = value` API. The API serialization
    /// silently drops cookies in some cases we hit during initial Mac-
    /// player rollout (login response landed without Set-Cookie even
    /// though logout's worked). Writing the header by hand sidesteps
    /// any version-specific quirk and matches the format master sends.
    private static func setCookie(on resp: Response, token: String) {
        let expires = httpCookieDate(Date(timeIntervalSinceNow: TimeInterval(cookieMaxAgeSeconds)))
        let value = "\(cookieName)=\(token); Expires=\(expires); Max-Age=\(cookieMaxAgeSeconds); Path=/; HttpOnly; SameSite=Lax"
        resp.headers.add(name: "set-cookie", value: value)
    }

    private static func clearCookie(on resp: Response) {
        let value = "\(cookieName)=; Expires=Thu, 01 Jan 1970 00:00:00 GMT; Max-Age=0; Path=/; HttpOnly; SameSite=Lax"
        resp.headers.add(name: "set-cookie", value: value)
    }

    private static func httpCookieDate(_ d: Date) -> String {
        let fmt = DateFormatter()
        fmt.locale = Locale(identifier: "en_US_POSIX")
        fmt.timeZone = TimeZone(identifier: "GMT")
        fmt.dateFormat = "EEE, dd MMM yyyy HH:mm:ss 'GMT'"
        return fmt.string(from: d)
    }

    // MARK: - JSON helpers

    private static func jsonResponse(_ obj: Any, status: HTTPResponseStatus = .ok) -> Response {
        let data = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data("{}".utf8)
        let resp = Response(status: status, body: .init(data: data))
        resp.headers.replaceOrAdd(name: .contentType, value: "application/json")
        return resp
    }

    private static func rawJsonResponse(_ body: String, status: HTTPResponseStatus = .ok) -> Response {
        let resp = Response(status: status, body: .init(string: body))
        resp.headers.replaceOrAdd(name: .contentType, value: "application/json")
        return resp
    }
    #endif
}

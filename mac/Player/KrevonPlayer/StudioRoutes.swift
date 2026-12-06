//
//  StudioRoutes.swift
//  KrevonPlayer
//
//  Studio channel (ch 99) proxy — the studio_tv.html page loads from
//  THIS player's local server (web_url is origin-relative), but the
//  Studio brain lives entirely on the master: the PIN, the unlock
//  tokens, the rules, the rebuild worker. PortalProxy's catch-all
//  forwards GETs already; POSTs (setup-pin, unlock, rule toggle /
//  restart, rebuild) were falling into the 404 void — the PIN
//  couldn't be saved on a Mac player, 2026-09-25.
//
//  Forward EVERY /studio/* call to master verbatim, preserving
//  method + body + the X-Studio-Token header. Same body-preserving
//  shape as the music playlist forwards in Server.swift.
//
//  2026-11-28 — one exception. These forwards now carry this TV's
//  pairing token, and the server lets "a paired TV" choose the FIRST
//  Studio PIN. So /studio/setup-pin is relayed only for this Mac's
//  own on-screen Studio page (a direct loopback request from its
//  webview); any other device that asks gets 403 — otherwise whoever
//  reached this Mac's port first could set the household's PIN in the
//  TV's name. Same rule as the Linux player (server/api/studio.py).
//

import Foundation
import Vapor

enum StudioRoutes {

    static func register(on app: Application) {

        func jsonErr(_ msg: String, _ st: HTTPResponseStatus) -> Response {
            let d = (try? JSONSerialization.data(
                withJSONObject: ["detail": msg])) ?? Data()
            var h = HTTPHeaders()
            h.add(name: .contentType, value: "application/json")
            return Response(status: st, headers: h, body: .init(data: d))
        }

        func forward(_ req: Request, _ method: String) async -> Response {
            // The path as the server will read it. Dot segments have
            // no business in a Studio call and could be resolved into
            // a different endpoint by a tunnel in front of the server.
            guard let path = MasterPairing.normalizedPath(req.url.path) else {
                return jsonErr("Not found", .notFound)
            }
            let thisMac = RequestTrust.isLoopbackRequest(req)
                && AuthLocal.requestIsPlayerWebview(req)
            if path.hasSuffix("/setup-pin") && !thisMac {
                return jsonErr("Set the Studio PIN on the TV itself.", .forbidden)
            }
            guard let base = SettingsStore.shared.current.masterURL,
                  !base.isEmpty,
                  let url = URL(string: base + req.url.string) else {
                return jsonErr("master_url not configured", .serviceUnavailable)
            }
            var ur = URLRequest(url: url)
            ur.httpMethod = method
            // 90s, not 10: station creation validates + writes the
            // conf + reloads StationManager on the master and can
            // outlive a short timeout — the work then SUCCEEDS while
            // the couch sees "master unreachable" (2026-09-26: the new
            // station only appeared after tuning away and back).
            ur.timeoutInterval = 90
            ur.cachePolicy = .reloadIgnoringLocalCacheData
            ur.setValue("application/json", forHTTPHeaderField: "Content-Type")
            if let tok = req.headers.first(name: "X-Studio-Token") {
                ur.setValue(tok, forHTTPHeaderField: "X-Studio-Token")
            }
            if var buf = req.body.data,
               let bytes = buf.readBytes(length: buf.readableBytes) {
                ur.httpBody = Data(bytes)
            }
            do {
                let (data, resp) = try await URLSession.shared.masterData(
                    relaying: ur, callerIsThisMac: thisMac)
                let code = (resp as? HTTPURLResponse)?.statusCode ?? 502
                var h = HTTPHeaders()
                h.add(name: .contentType, value: "application/json")
                return Response(status: HTTPResponseStatus(statusCode: code),
                                headers: h, body: .init(data: data))
            } catch {
                return jsonErr("master unreachable: \(error.localizedDescription)",
                               .badGateway)
            }
        }

        app.get("studio", "**") { req async in await forward(req, "GET") }
        app.post("studio", "**") { req async in await forward(req, "POST") }
    }
}

//
//  TVShowsRoutes.swift
//  KrevonPlayer
//
//  On-TV "TV Shows" web channel — the per-user + native-playback bits the
//  Mac player serves locally. The generic catalog reads (/library/tv-shows,
//  /library/tv-shows/{tag}) and posters/stills ride PortalProxy's catch-all
//  to master (they're not per-user). The per-user endpoints below GATE on
//  the local player webview (loopback + Krevon-WebRender UA) and then FORWARD
//  to the master — watch_progress lives on the master (single source of
//  truth) so resume is shared across every TV + the browser (see
//  WatchProgress.swift). The gate matters because the server binds 0.0.0.0:
//  without it any LAN box could read the household's progress via our
//  secret-authenticated forward.
//
//   GET    /watch-progress/continue            → Continue Watching rail
//   GET    /watch-progress/{uuid}              → resume position
//   POST   /watch-progress                     → record progress
//   DELETE /watch-progress/{uuid}              → remove from Continue Watching
//   GET    /library/tv-shows/{tag}/playback-meta → per-episode badges
//   POST /library/entries/{uuid}/play-native → native mpv handoff (resume)
//

import Foundation
import Vapor

enum TVShowsRoutes {

    static func register(on app: Application) {

        // ---- watch-progress (gated → forwarded to master) ----

        app.get("watch-progress", "continue") { req async -> Response in
            guard AuthLocal.currentUserOrPlayerLocal(req) != nil else { return unauthorized() }
            let limit = (try? req.query.get(Int.self, at: "limit")) ?? 20
            if let data = await WatchProgress.continueWatching(limit: limit) {
                return json(data)
            }
            // Master unreachable → empty rail rather than erroring the page.
            return json(["items": [], "generated_at": ""])
        }

        app.get("watch-progress", ":uuid") { req async -> Response in
            guard AuthLocal.currentUserOrPlayerLocal(req) != nil else { return unauthorized() }
            let uuid = req.parameters.get("uuid") ?? ""
            if let data = await WatchProgress.progressFor(uuid: uuid) { return json(data) }
            return json(["entry_uuid": uuid, "position_seconds": 0,
                         "duration_seconds": NSNull(), "completed_at": NSNull(),
                         "updated_at": NSNull()])
        }

        app.post("watch-progress") { req async -> Response in
            guard AuthLocal.currentUserOrPlayerLocal(req) != nil else { return unauthorized() }
            struct Body: Content {
                let entry_uuid: String
                let position_seconds: Double
                let duration_seconds: Double?
            }
            guard let body = try? req.content.decode(Body.self) else {
                return json(["detail": "invalid body"], .badRequest)
            }
            await WatchProgress.recordProgress(uuid: body.entry_uuid,
                                               position: body.position_seconds,
                                               duration: body.duration_seconds)
            return json(["ok": true, "entry_uuid": body.entry_uuid,
                         "position_seconds": body.position_seconds])
        }

        // POST /watch-progress/continue/remove — take a show off Continue
        // Watching until it's watched again; works on an "Up next" card
        // too (master a089775, 2026-10-10). 2026-10-11: two shows' Up Next cards
        // couldn't be removed on the TV — this route was
        // missing, so the press went nowhere.
        app.post("watch-progress", "continue", "remove") { req async -> Response in
            guard AuthLocal.currentUserOrPlayerLocal(req) != nil else { return unauthorized() }
            struct Body: Content { let entry_uuid: String }
            guard let body = try? req.content.decode(Body.self) else {
                return json(["detail": "invalid body"], .badRequest)
            }
            if await WatchProgress.removeFromContinue(uuid: body.entry_uuid) {
                return json(["ok": true, "entry_uuid": body.entry_uuid, "forwarded": true])
            }
            return json(["ok": false, "entry_uuid": body.entry_uuid], .badGateway)
        }

        // DELETE /watch-progress/{uuid} — "remove from Continue Watching".
        // Forwards to the master (the row is shared, single source of truth);
        // a local delete would just re-sync back on the next pull.
        app.delete("watch-progress", ":uuid") { req async -> Response in
            guard AuthLocal.currentUserOrPlayerLocal(req) != nil else { return unauthorized() }
            let uuid = req.parameters.get("uuid") ?? ""
            if await WatchProgress.deleteProgress(uuid: uuid) {
                return json(["ok": true, "entry_uuid": uuid, "forwarded": true])
            }
            return json(["ok": false, "entry_uuid": uuid], .badGateway)
        }

        app.get("library", "tv-shows", ":tag", "playback-meta") { req async -> Response in
            guard AuthLocal.currentUserOrPlayerLocal(req) != nil else { return unauthorized() }
            let tag = req.parameters.get("tag")?.removingPercentEncoding ?? ""
            if let data = await WatchProgress.playbackMeta(tag: tag) { return json(data) }
            return json(["derived_tag": tag, "entries": [String: Any]()])
        }

        // ---- native mpv playback handoff ----

        // POST /library/entries/{uuid}/play-native
        // Resolve the household user + the master's saved resume position,
        // resolve the entry's master stream URL, and hand to mpv. The
        // originating channel is captured so back/stop returns there.
        app.post("library", "entries", ":uuid", "play-native") { req async throws -> Response in
            guard let uuid = req.parameters.get("uuid") else {
                throw Abort(.badRequest, reason: "missing :uuid")
            }
            let user = AuthLocal.currentUserOrPlayerLocal(req)

            // Not in this box's synced copy yet (filed since the hourly
            // sync) → the master has it.
            var found = try WatchProgress.entryForPlayback(uuid: uuid)
            if found == nil {
                found = await WatchProgress.entryFromMaster(uuid: uuid)
                if found != nil {
                    NSLog("%@", "[TV] \(uuid) not in the local library copy yet — playing from the master's entry")
                }
            }
            guard let entry = found else {
                return json(["detail": "No library entry with uuid \(uuid)."], .notFound)
            }

            // Resume from the MASTER (shared) unless completed / barely started.
            var resume = 0.0
            if user != nil {
                let r = await WatchProgress.resumeFor(uuid: uuid)
                if !r.completed, r.position > 10 { resume = r.position }
            }

            let url: URL
            do { url = try Storage.resolveContentPath(entry.wire) }
            catch {
                return json(["detail": "could not resolve media path: \(error)"], .notFound)
            }

            let channel = await MainActor.run { PlayerState.shared.currentChannel } ?? 0
            await PlaybackController.shared.playSingleTVShowFile(
                channel: channel, url: url, entryUUID: uuid,
                userId: user?.id, resumeSeconds: resume,
                durationSeconds: entry.duration
            )
            return json(["success": true, "entry_uuid": uuid, "resume_seconds": resume])
        }
    }

    // MARK: - helpers

    private static func json(_ obj: Any, _ status: HTTPResponseStatus = .ok) -> Response {
        var headers = HTTPHeaders()
        headers.add(name: .contentType, value: "application/json")
        let data = (try? JSONSerialization.data(withJSONObject: obj)) ?? Data("{}".utf8)
        return Response(status: status, headers: headers, body: .init(data: data))
    }

    private static func unauthorized() -> Response {
        json(["detail": "Sign in required to track watch progress."], .unauthorized)
    }
}

import Foundation

/// What a player is showing, as GET /player/status reports it to the
/// remotes and to the server's Home page (its "Now playing" rail and the
/// Clients health). Shared by the Mac player's web service and the Apple
/// TV's (2026-12-06: moved out of Server.swift so both answer alike).
struct PlayerStatusReport: Codable, Sendable {
    let status: String              // "playing" | "paused" | "stopped"
    let network_name: String        // empty when stopped
    let channel_number: Int         // 0 when stopped
    let timestamp: String           // ISO-8601
    let title: String               // empty when stopped
    let content_type: String        // empty when stopped; "web" / "video" / etc when playing
    /// Adult-PIN gate signals — used by remote clients (web remote,
    /// iOS remote) to switch into PIN-entry UI when the player is
    /// holding a tune behind the gate. Both fields are encoded
    /// always; older clients that don't decode them are unaffected.
    let adult_pin_prompt_active: Bool
    let adult_pin_pending_channel: Int
    let adult_unlocked: Bool
    /// The programme on now (left out when unknown): show and episode,
    /// or the movie as show_title. Same keys as the Linux player.
    var show_title: String? = nil
    var episode_title: String? = nil
    var season_number: Int? = nil
    var episode_number: Int? = nil
    /// A search or a name being typed (the Krevon keyboard), for the
    /// phone remotes' typing box; left out when none (TypingRelay).
    var typing: TypingState? = nil

    /// The tuned channel (PlayerState) with station metadata
    /// (StationsCatalog) and the current schedule slot (ScheduleReader),
    /// plus the video engine's own state. A rented movie or a TV Shows
    /// episode reports content_type ppv / tvshow, which the remotes gate
    /// their transport buttons on.
    static func current() async -> PlayerStatusReport {
        let isoFormatter = ISO8601DateFormatter()
        isoFormatter.formatOptions = [.withInternetDateTime]

        let state = PlayerState.shared
        let timestamp = isoFormatter.string(from: state.lastTunedAt)

        // Three different surfaces can be "playing" something on
        // the Mac player:
        //   - mpv loaded → video / PPV channels
        //   - WKWebView active (currentWebURL set) → web channels +
        //     PPV browser between movies
        //   - SwiftUI guide view → guide channel (no mpv, no web)
        // Without all three we under-report "stopped" on whichever
        // surface isn't covered. Affects /player/status display in
        // the Remote AND the transport-row enable gate.
        let loaded = await MainActor.run { VideoPlayer.shared.isLoaded() }
        let paused = await MainActor.run { VideoPlayer.shared.currentlyPaused() }
        let webActive = state.currentWebURL != nil
        let guideActive = state.currentStation?.networkType == .guide
        let isPlaying = loaded || webActive || guideActive
        let playStatus = !isPlaying ? "stopped" : (paused ? "paused" : "playing")

        // PPV active? Override content_type so Remote enables transport.
        let isPPVActive = await PlaybackController.shared.isPlayingPPV()
        // TV Shows native episode playback — same transport treatment.
        let isTVShowActive = await PlaybackController.shared.isPlayingTVShow()

        // No tuned channel + empty catalog → "off" placeholder.
        guard let channel = state.effectiveChannel(),
              let station = try? StationsCatalog.station(forChannel: channel) else {
            let gate = await MainActor.run { (
                AdultPinGate.shared.pinPromptActive,
                AdultPinGate.shared.pendingChannel ?? 0,
                AdultPinGate.shared.isUnlocked()
            ) }
            return PlayerStatusReport(
                status: playStatus,
                network_name: "",
                channel_number: 0,
                timestamp: timestamp,
                title: "",
                content_type: isPPVActive ? "ppv" : (isTVShowActive ? "tvshow" : ""),
                adult_pin_prompt_active: gate.0,
                adult_pin_pending_channel: gate.1,
                adult_unlocked: gate.2
            )
        }

        // Standard stations: ask the schedule reader what's on now.
        // Other station types (web, guide) don't have
        // liquid_blocks data — show the station name as the title.
        var title = station.networkName
        var contentType = ""
        // The programme, as a viewer would say it (2026-12-05: the
        // remote and the server's Home page show the show/episode or
        // movie on now — a TV Shows episode too — never a file).
        var showTitle: String? = nil
        var episodeTitle: String? = nil
        var seasonNumber: Int? = nil
        var episodeNumber: Int? = nil
        if station.hasSchedule,
           let current = try? ScheduleReader.currentItem(station: station.networkName) {
            title = current.block.title
            contentType = current.item.content_type
            if let e = try? ScheduleReader.enrichment(for: current.block),
               let show = e.showTitle, !show.isEmpty {
                showTitle = show
                episodeTitle = (e.episodeTitle?.isEmpty == false) ? e.episodeTitle : nil
                title = show
            }
        } else if station.networkType == .web {
            contentType = "web"
        } else if station.networkType == .guide {
            contentType = "guide"
        }

        // PPV overrides whatever the schedule says — if mpv is
        // playing a rented movie, that's what's actually on screen.
        if isPPVActive {
            contentType = "ppv"
            if let uuid = await PlaybackController.shared.activePPVEntryUUID(),
               let info = try? WatchProgress.episodeInfo(uuid: uuid),
               !info.showTitle.isEmpty {
                title = info.showTitle
                showTitle = info.showTitle
                episodeTitle = nil
                seasonNumber = nil
                episodeNumber = nil
            }
        } else if isTVShowActive {
            // A TV Shows episode plays over its web channel — mpv is
            // what's on screen, so report tvshow (enables transport).
            contentType = "tvshow"
            if let uuid = await PlaybackController.shared.activeTVShowEntryUUID(),
               let info = try? WatchProgress.episodeInfo(uuid: uuid),
               !info.showTitle.isEmpty {
                title = info.showTitle
                showTitle = info.showTitle
                episodeTitle = info.episodeTitle.isEmpty ? nil : info.episodeTitle
                seasonNumber = info.season > 0 ? info.season : nil
                episodeNumber = info.episode > 0 ? info.episode : nil
            }
        }

        let gate = await MainActor.run { (
            AdultPinGate.shared.pinPromptActive,
            AdultPinGate.shared.pendingChannel ?? 0,
            AdultPinGate.shared.isUnlocked()
        ) }
        return PlayerStatusReport(
            status: playStatus,
            network_name: station.networkName,
            channel_number: station.channelNumber,
            timestamp: timestamp,
            title: title,
            content_type: contentType,
            adult_pin_prompt_active: gate.0,
            adult_pin_pending_channel: gate.1,
            adult_unlocked: gate.2,
            show_title: showTitle,
            episode_title: episodeTitle,
            season_number: seasonNumber,
            episode_number: episodeNumber
        )
    }
}

/// A search or a name being typed on a TV (the Krevon keyboard), as
/// /player/status reports it to the phone remotes (TypingRelay on the Mac).
struct TypingState: Codable, Sendable, Equatable {
    let kind: String          // "search" | "name"
    let prompt: String
    let text: String          // "" for a PIN
    let secure: Bool
    let length: Int
}

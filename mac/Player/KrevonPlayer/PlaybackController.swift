//
//  PlaybackController.swift
//  KrevonPlayer
//
//  Maps schedule data → playback queue with rolling pre-fetch.
//
//  Architecture:
//   - On tune (user action), build the current block's entries and
//     hand to VideoPlayer.loadBlock() — this is the only spot that
//     accepts a visible gap (~500ms while VLC opens the first file).
//   - Immediately after, fetch the NEXT block from ScheduleReader
//     and call VideoPlayer.appendEntries() — VLC plays through the
//     concatenated list seamlessly.
//   - On every item transition (via onItemChanged callback from
//     VideoPlayer), check whether playback has crossed into the
//     last-loaded block. If yes, fetch the NEXT-NEXT block and
//     append it. Always keeps +1 block buffered ahead.
//
//  Result: within-block AND between-block transitions are seamless.
//  The only deliberate gap is when the user manually changes channel,
//  which is the TV-like behavior people expect.
//
//  Schedule regeneration on master while we're playing is sticky-by-
//  design: each block, once loaded into the playlist, plays to its
//  end without re-querying. We only consult ScheduleReader when
//  pre-fetching the NEXT block. So a mid-playback regen on master
//  affects the very next block boundary, not the currently-playing one.
//  Same eventual-consistency model as the Linux player.
//

import Combine
import Foundation

actor PlaybackController {
    static let shared = PlaybackController()

    /// Channel currently being driven. Mirrored from PlayerState for
    /// quick access when we need to refresh on item-change events.
    private var activeChannel: Int?

    /// Tracks the blocks currently buffered in the VideoPlayer's
    /// playlist, in order. firstEntryIndex/lastEntryIndex are positions
    /// in the playlist (0-based). endTime is the schedule end of the
    /// block — used to ask ScheduleReader for the block AFTER this one.
    private struct LoadedBlock {
        let blockID: Int64
        let startTime: Date
        let endTime: Date
        /// The plan_json this block was queued from — a sync that
        /// rewrote the plan (a regen, a file rename) is caught at the
        /// block boundary by comparing against the live row.
        let planJson: String
        let firstEntryIndex: Int
        let lastEntryIndex: Int
        /// Each queued entry's scheduled start, as seconds after
        /// startTime, and its planned length — the catch-up's clock.
        let entryOffsets: [TimeInterval]
        let entryLengths: [TimeInterval]
    }

    /// Scheduled offsets/lengths of `entries`, starting at `from` seconds
    /// into the block.
    private static func timing(_ entries: [PlaybackEntry],
                               from start: TimeInterval = 0) -> ([TimeInterval], [TimeInterval]) {
        var at = start
        var offsets: [TimeInterval] = []
        var lengths: [TimeInterval] = []
        for e in entries {
            let len = max(0, e.endSeconds - e.startSeconds)
            offsets.append(at)
            lengths.append(len)
            at += len
        }
        return (offsets, lengths)
    }

    /// How far a block boundary may land from its scheduled start
    /// before the boundary check re-anchors to the wall clock.
    private static let boundaryDriftTolerance: TimeInterval = 4
    /// Longest the picture is held at a boundary reached early; anything
    /// beyond it is taken up at the next boundary.
    private static let boundaryHoldMax: TimeInterval = 30
    /// Catch-up (2026-10-04): every file switch costs ~0.2 s (mpv opens
    /// the next file over HTTP and seeks to its start), so a block of
    /// 24–50 entries reached its end 7–14 s late and the boundary check
    /// re-loaded the next block that far in — every show on a Mac player lost
    /// its first seconds. Instead an entry that starts behind schedule
    /// ends early by the lag: at most catchUpMax, and at most
    /// catchUpShare of the entry. Steady state trims ~0.1–0.4 s off a
    /// file's tail; a stall is made up over a few entries.
    private static let catchUpThreshold: TimeInterval = 0.3
    private static let catchUpMax: TimeInterval = 2
    private static let catchUpShare: Double = 0.2
    private var catchUpTask: Task<Void, Never>?
    /// The entry a fresh load starts on plays from a resume offset, not
    /// its scheduled start — its "lag" is the offset. Not caught up.
    private var catchUpSkipIndex: Int?
    private var loadedBlocks: [LoadedBlock] = []
    private var totalEntriesLoaded: Int = 0
    /// Ends the off-air screen when a programme is on again (see
    /// `watchOffAir`).
    private var offAirWatchTask: Task<Void, Never>?

    /// True while a pre-fetch is in flight, to dedupe rapid item-change
    /// callbacks (otherwise we could fire 5+ overlapping prefetches as
    /// VLC quickly transitions through short bumpers near a boundary).
    private var prefetchInFlight: Bool = false

    /// Items that aren't resolvable (missing master URL, network
    /// failure, etc) get filtered out at list-build time.
    private struct UnresolvableItem {
        let path: String
        let reason: String
    }

    /// Active PPV playback state. Set when playSinglePPVFile starts,
    /// cleared when finalizePPVIfActive runs (on natural end OR user
    /// back). Lets us compute watched_seconds for the master refund
    /// logic regardless of how playback ends.
    private var activePPVFilename: String?
    private var activePPVStartedAt: Date?
    /// Watch-progress context for the active rental (2026-10-10: a
    /// paused movie, left for a channel and come back to, started
    /// over). Same recorder as TV Shows: ~10s ticks + once on exit, to
    /// the master, so the PPV channel can offer Resume / Start over.
    private var activePPVUUID: String?
    private var activePPVUserId: String?
    private var activePPVDuration: Double?
    private var ppvProgressTask: Task<Void, Never>?

    /// True when a PPV movie is currently being played (between
    /// playSinglePPVFile and finalizePPVIfActive). Lets /player/status
    /// report content_type = "ppv" so the Remote enables transport
    /// controls (-30/⏯/+30).
    func isPlayingPPV() -> Bool {
        activePPVFilename != nil
    }

    /// Active TV Shows native-playback state. Set when playSingleTVShowFile
    /// starts, cleared by finalizeTVShowIfActive (natural end OR user
    /// back/stop). Lets /player/status report content_type = "tvshow" so
    /// the Remote enables transport controls, and carries the recording
    /// context (entry + household user + duration + originating channel)
    /// so we can write the resume position back on exit. Mirrors the PPV
    /// "active" pattern + the Linux tuner's _record_tvshow_progress.
    private var activeTVShowUUID: String?
    private var activeTVShowUserId: String?
    private var activeTVShowDuration: Double?
    private var activeTVShowChannel: Int?
    /// Periodic (~10s) watch-progress recorder for the active episode.
    /// Parity with the Linux tuner's _wait_for_change_or_eof loop:
    /// keeps Continue Watching fresh across the fleet mid-episode and
    /// bounds the loss window to ~10s if the app dies without a
    /// finalize (power cut / crash). Started by playSingleTVShowFile,
    /// cancelled by finalizeTVShowIfActive.
    private var tvShowProgressTask: Task<Void, Never>?

    // MARK: Dropped streams (on-demand TV episodes + PPV movies)
    //
    // When the master goes away mid-file, mpv retries for ~10 s, plays
    // out what it buffered (minutes), then reports a plain END OF FILE.
    // Taken at its word, the episode was marked watched and the Up Next
    // card rolled in mid-episode (2026-11-21: the popup for the next
    // episode came up while the current one was still playing).
    // So an end that comes well short of the file's length is
    // a dropped stream: nothing is marked, the player waits for the
    // master and carries on from where it stopped.
    private var onDemandLastPos: Double = 0
    /// mpv's own length for the file — the fallback when the library
    /// has none.
    private var onDemandMpvDuration: Double = 0
    private var onDemandRecoveries = 0
    private var onDemandPosTask: Task<Void, Never>?
    private static let cutShortSeconds: Double = 45
    private static let maxRecoveries = 3
    /// Set just before re-tuning the TV Shows channel after an episode:
    /// the channel opens THAT show's page instead of the TV Shows start
    /// page (2026-11-21: leaving an episode should land on its show's
    /// page). Consumed by the .web tune.
    private var pendingShowPageTag: String?

    func isPlayingTVShow() -> Bool {
        activeTVShowUUID != nil
    }

    /// Follow the on-demand file's position (once a second) so its end
    /// can be told from a dropped stream.
    private func startOnDemandWatch(from resume: Double, fresh: Bool) {
        onDemandLastPos = max(0, resume)
        if fresh {
            onDemandRecoveries = 0
            onDemandMpvDuration = 0
        }
        onDemandPosTask?.cancel()
        onDemandPosTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 1_000_000_000)
                guard !Task.isCancelled, let self else { return }
                let (p, d) = await MainActor.run {
                    (VideoPlayer.shared.currentTimeSeconds() ?? 0,
                     VideoPlayer.shared.durationSeconds() ?? 0)
                }
                if p > 0 { await self.noteOnDemandPos(p, duration: d) }
            }
        }
    }

    private func noteOnDemandPos(_ p: Double, duration: Double) {
        onDemandLastPos = p
        if duration > 0 { onDemandMpvDuration = duration }
    }

    private func stopOnDemandWatch() {
        onDemandPosTask?.cancel()
        onDemandPosTask = nil
    }

    /// The file stopped well before its length — a dropped stream.
    private func endedEarly(duration: Double?) -> Bool {
        // mpv's length comes from the file itself (and survives the
        // drop); the library's can be off by a minute on some rips.
        let d = onDemandMpvDuration > 0 ? onDemandMpvDuration : (duration ?? 0)
        guard d > 0 else { return false }
        return d - onDemandLastPos > Self.cutShortSeconds
    }

    /// Wait (up to 30 min) for the master to answer again. false when it
    /// doesn't, or when `uuid` stopped being the file playing (Back,
    /// another tune).
    private func waitForMaster(tvShow uuid: String?, ppv ppvUUID: String?) async -> Bool {
        for _ in 0..<360 {
            if let u = uuid, activeTVShowUUID != u { return false }
            if let u = ppvUUID, activePPVUUID != u { return false }
            let up = await Task { @MainActor () -> Bool in
                await MasterReachability.shared.probeNow()
                return MasterReachability.shared.isReachable == true
            }.value
            if up { return true }
            try? await Task.sleep(nanoseconds: 5_000_000_000)
        }
        return false
    }

    /// "Up Next" countdown state. While `upNextTask` runs, the card is on
    /// screen counting down before the resolved next episode auto-plays;
    /// `upNextPending` carries everything needed to play it the instant
    /// the timer elapses OR the user presses OK. Both are cleared on
    /// fire / cancel. Lets Back cancel (→ hub) and OK skip the wait even
    /// though activeTVShow* was already cleared at EOF.
    private var upNextTask: Task<Void, Never>?
    /// The signed-in user on this TV, for watch progress: the Mac player's
    /// own web server's local user. The Apple TV runs no such server and
    /// has no user list; it only needs a non-nil marker here (the value
    /// gates the progress writes and is never sent: the master maps the
    /// media key to the household user). Nil skipped every write there.
    private static var localUserID: String? {
        #if os(macOS)
        return AuthLocal.playerLocalUser()?.id
        #else
        return "household"
        #endif
    }

    private struct PendingNext {
        let uuid: String
        let url: URL
        let userId: String?
        let resume: Double
        let duration: Double?
        let channel: Int
    }
    private var upNextPending: PendingNext?
    private static let upNextSeconds = 10

    /// Media segments (intro/credits) for the ACTIVE TV episode, plus
    /// the ~2Hz ticker that drives the Skip Intro pill and the
    /// credits-timed Up Next card (media segments Phase 1b).
    /// `creditsCardShown` doubles as the post-EOF fast-path flag: the
    /// card already counted the episode down while its credits rolled,
    /// so autoplayNextOrReturn fires the pre-resolved next episode
    /// instantly instead of running a second countdown.
    private var activeIntro: (start: Double, end: Double)?
    private var activeCredits: (start: Double, end: Double)?
    private var activeRecap: (start: Double, end: Double)?
    private var creditsCardShown = false
    private var segmentsTask: Task<Void, Never>?
    // Squeezed end credits on live channels (station squeeze_credits,
    // 2026-10-06). queuedEntries mirrors the mpv queue (same numbering
    // as handleItemChanged); the 2 Hz watch squeezes the picture when a
    // programme entry's file position reaches its credits_at.
    private var queuedEntries: [PlaybackEntry] = []
    private var currentQueueIndex = 0
    private var squeezeTask: Task<Void, Never>?
    private var squeezeStation: Station?
    private var squeezedIndex: Int?
    /// Bumped by every tune that goes ahead. Work that awaits (a list
    /// fetch, a lookup) checks it before touching playback, so a channel
    /// changed in the meantime is never overwritten by the old one.
    private var tuneGeneration = 0

    /// True while the Up Next countdown card is up (so the remote can
    /// route Back → cancel and OK → play-now even though no TV episode
    /// is "active" between EOF and the next play).
    func isUpNextActive() -> Bool {
        upNextTask != nil
    }

    /// The channel a TV Shows episode was launched from — used to re-tune
    /// back to its web channel on stop/back. Read BEFORE finalize (which
    /// clears it).
    func activeTVShowReturnChannel() -> Int? {
        activeTVShowChannel
    }

    /// The episode now playing — read BEFORE finalize clears it.
    func activeTVShowEntryUUID() -> String? {
        activeTVShowUUID
    }

    /// The rented movie now playing (its library uuid), if any.
    func activePPVEntryUUID() -> String? {
        activePPVUUID
    }

    /// Leave an episode for its show's page on `channel` (the TV Shows
    /// channel). Falls back to the channel's own start page when the
    /// show can't be resolved.
    func returnToShowPage(channel: Int, episodeUUID: String?) async {
        pendingShowPageTag = episodeUUID.flatMap { WatchProgress.showTag(uuid: $0) }
        _ = try? await tuneAndPlay(channel: channel)
        pendingShowPageTag = nil
    }

    /// True when the tuned channel is the on-demand music web channel
    /// (web_app == "music"). Lets the remote's Play/Pause + FF/RW
    /// drive music playback (mirrors Linux `_is_music_channel`) and
    /// gives transport endpoints a music branch — pause is real here
    /// (no schedule advancing underneath, unlike regular TV).
    func isMusicChannel() async -> Bool {
        await MainActor.run {
            PlayerState.shared.currentStation?.webApp == "music"
        }
    }

    /// Two-slot tune history powering the TV-remote dash button
    /// ("previous channel"). Lives here — not in ChannelInputBuffer
    /// — so EVERY tune path participates: digit-commit, direct
    /// /channels/{N}, channel up/down, guide, ppv, even adult-PIN
    /// resumes. Updated inside tuneAndPlay after the station is
    /// verified to exist and any PIN gate clears.
    private var lastTunedChannel: Int?
    private var previouslyTunedChannel: Int?

    /// Tune to the previously-tuned channel — TV "Last" semantics.
    /// Repeated calls toggle between the two most recent channels
    /// because tuneAndPlay rotates history on every success.
    /// Returns the channel that was tuned to, or nil if there's no
    /// history yet.
    @discardableResult
    func recallPreviousTune() async throws -> Int? {
        guard let prev = previouslyTunedChannel else { return nil }
        guard try await tuneAndPlay(channel: prev) != nil else { return nil }
        return prev
    }

    private init() {}

    /// Master came back online after being unreachable. Re-load the
    /// current block at the correct airtime so the prefetched-playlist
    /// drift doesn't leave the user watching the wrong show.
    ///
    /// The drift mechanism (verified live in prod 2026-05-05): with
    /// master down, mpv treats each "Connection refused" fetch in the
    /// pre-built playlist as EOF and advances. ~13s of master downtime
    /// burned through ~80 positions of a 150-entry playlist. When
    /// master returned, mpv landed on whatever loaded first — 4 schedule
    /// blocks past the correct airtime. Channel-flip recovered because
    /// it called `loadInitialBlock` which queries `block_at_time(now)`.
    /// This method runs that same path on its own when master returns.
    ///
    /// Only fires for schedule-driven playback (standard / loop). PPV,
    /// games, web, etc. don't use the prefetched playlist and
    /// don't drift. Posting from MasterReachability is harmless for
    /// those — we just no-op.
    ///
    /// Fired by a NotificationCenter observer wired up in AppDelegate
    /// when MasterReachability posts `.krevonMasterDidReconnect`.
    ///
    /// Spec: backlog/mac_player_master_reconnect_drift.md fix A.
    func recoverAfterMasterReconnect() async {
        // Away (the Remote tab, the background): nothing plays until the
        // screen is back, and coming back tunes the channel afresh.
        if await MainActor.run(body: { PlayerState.shared.screenAway }) {
            NSLog("[Playback] reconnect recovery: the screen is away — skipping")
            return
        }
        guard let chan = activeChannel else {
            NSLog("[Playback] reconnect recovery: no active channel — skipping")
            return
        }
        guard let station = (try? StationsCatalog.station(forChannel: chan)) else {
            NSLog("%@", "[Playback] reconnect recovery: ch \(chan) not in catalog — skipping")
            return
        }
        // Schedule-driven channels only. A loop channel has no block:
        // reloading one stopped it and left the screen black for good;
        // its playlist carries on by itself (release review 2026-12-04).
        guard station.hasSchedule else {
            NSLog("%@", "[Playback] reconnect recovery: ch \(chan) type=\(station.networkType.rawValue) "
                  + "— doesn't use prefetched playlist, skipping")
            return
        }
        // Off the air: the loop keeps playing and watchOffAir ends it when
        // a programme starts. Reloading replayed the Goodnight after
        // every server blip in the night.
        if await MainActor.run(body: { VideoPlayer.shared.isOffAirSequence }) {
            NSLog("%@", "[Playback] reconnect recovery: ch \(chan) is off the air — leaving the loop playing")
            return
        }
        // Defensive: if we're in the middle of a PPV / overlay flow
        // that has its own playback state, don't trample it.
        if isPlayingPPV() {
            NSLog("[Playback] reconnect recovery: PPV playback active — skipping")
            return
        }
        NSLog("%@", "[Playback] reconnect recovery: re-loading block for ch \(chan) "
              + "(\(station.networkName)) at current airtime")
        await loadInitialBlock(for: station)
    }

    // MARK: - Tuning

    /// Tune to a channel. Resets playlist state and rebuilds from
    /// scratch (visible ~500ms gap is acceptable on user-initiated
    /// channel change). Returns the station that was tuned to or nil
    /// if the channel doesn't exist.
    @discardableResult
    func tuneAndPlay(channel: Int) async throws -> Station? {
        guard let station = try StationsCatalog.station(forChannel: channel) else {
            return nil
        }

        // Hidden-channel hard block. Channels in the per-box hide list
        // (Settings → Channels) must be untunable by ANY path —
        // digit-buffer entry, a direct /player/channels/{N}, the
        // prev-channel recall, web remote, etc. tuneRelative
        // (channel up/down) already skips them BEFORE calling here,
        // and the guide filters them; this is the last gap (the
        // original reason the channel-lock feature exists —
        // 2026-05-15: a hidden channel was still manually tunable).
        // Treated as "no such channel on this box": return nil so the
        // caller stays on the current channel, same as an unknown
        // channel number. The hide list itself is PIN-protected in
        // the settings UI so a kid can't un-hide it.
        if SettingsStore.shared.current.disabledChannels.contains(channel) {
            NSLog("%@", "[Playback] channel \(channel) is hidden on this box — refusing tune")
            return nil
        }
        // Channels this app can't show (the Apple TV: Games),
        // however they're asked for (a number typed on a remote, the phone).
        if !Self.offeredHere(station) {
            NSLog("%@", "[Playback] channel \(channel) isn't offered on this TV — refusing tune")
            return nil
        }

        // Channel-transition black overlay. Pop a topmost black layer
        // immediately so the previous channel's last frame doesn't
        // sit frozen underneath while the new channel loads. Cleared
        // by the next channel's first-frame signal (mpv playback-
        // restart, WKWebView didFinish, libretro first retro_run) or
        // by an 8-second safety timeout in PlayerState.
        await MainActor.run { PlayerState.shared.beginChannelTransition() }
        // Never carry a squeezed picture onto another channel.
        await stopSqueezeWatch()

        // PPV refund hook: if the user is leaving an active PPV via
        // any tune path (PPV button, digit commit, page-up/down, web
        // remote, etc.), finalize first so master can apply its
        // grace-period refund. Without this, only /commands/stop and
        // /player/ppv/back triggered finalize, leaving every tune-away
        // path silently keeping the credit. Idempotent (no-op when no
        // active PPV); finalizePPVIfActive clears activePPVFilename so
        // a re-entrant call short-circuits. NOT guarded on
        // `channel != activeChannel` because the PPV button retunes
        // ch 3 while a movie is active ON ch 3, and we still want to
        // refund that exit. Caught 2026-05-01.
        await finalizePPVIfActive()

        // TV Shows exit: record the resume spot on any tune away from
        // a native TV-show episode (mirrors the PPV hook above; the
        // Linux tuner's _wait_for_change_or_eof does the same on a
        // pending tune). Without this, only Back/Stop/EOF finalized —
        // channel-changing mid-episode silently lost the position
        // (2026-07-12: coming back to the show didn't resume where
        // it was left). Must run BEFORE the new channel's loadBlock
        // replaces mpv's file, while time-pos still reads the episode.
        // Idempotent (no-op when no active TV show).
        await finalizeTVShowIfActive()

        // Adult PIN gate (v2). If this channel is in the gated-channels
        // set AND no active unlock window, hold the tune and trigger the
        // PIN overlay. AdultPinGate.resumePendingTune() will re-call
        // tuneAndPlay(channel:) on successful PIN. Until then the
        // currently-playing channel keeps playing underneath the
        // overlay — no stop.
        // SECURITY: never evaluate the gate against an unknown list.
        // No-op once the persisted cache is preloaded or a refresh
        // has succeeded; only a never-synced box waits here once.
        // Closes the window where switching to adult a few times got
        // through with no PIN before the gate engaged (2026-05-18).
        // A tune to ANY other channel dismisses a pending Studio PIN
        // prompt (HTTP tunes, guide picks, the works) — the prompt
        // must never outlive the attempt it was guarding.
        await MainActor.run {
            if StudioPinGate.shared.pinPromptActive,
               StudioPinGate.shared.pendingChannel != channel {
                StudioPinGate.shared.cancelPrompt()
            }
        }

        await AdultPinGate.shared.ensureGatedListLoaded()
        let gateDecision = await MainActor.run { AdultPinGate.shared.gate(forChannel: channel) }
        if case .needsPin = gateDecision {
            NSLog("%@", "[Playback] adult-gated channel \(channel) — holding tune for PIN")
            return station
        }

        activeChannel = channel
        tuneGeneration &+= 1
        // Rotate the dash-button "previous channel" history. Skipped
        // for re-tunes to the same channel (e.g. /commands/reload)
        // so prev doesn't degrade to "current".
        if lastTunedChannel != channel {
            previouslyTunedChannel = lastTunedChannel
            lastTunedChannel = channel
        }
        loadedBlocks = []
        catchUpTask?.cancel()
        totalEntriesLoaded = 0
        prefetchInFlight = false
        NSLog("%@", "[Playback] tuned to channel \(channel) (\(station.networkName), type=\(station.networkType.rawValue))")

        // Fire the on-screen channel info banner. Standard stations
        // try to enrich with live show metadata via the master's
        // /system/now-showing endpoint; everything else uses the
        // station's admin-defined fallback fields directly. The
        // banner's image is always the station's channel_logo (no
        // more episode stills, since 2026-05-01).
        Task { await fireInfoBanner(for: station) }

        // clearMusicOSD wipes the now-playing overlay from any
        // previous music tune; loadMusicChannel reapplies it below.
        await MainActor.run {
            VideoPlayer.shared.clearMusicOSD()
        }

        // Tune away from any active emulator channel: persists save
        // state to ~/Library/Application Support/KrevonPlayer/savestates/
        // and unloads the libretro core. Idempotent — no-op when
        // nothing's loaded, so it's safe to call on every tune.
        #if os(macOS)
        LibretroCore.shared.tuneOut()
        #endif
        // Tune away from a channel that belongs to an add-on compiled
        // into this build (AddOns.swift): whatever it was running goes
        // with it. Idempotent, like tuneOut(); nothing in a plain build.
        await MainActor.run { AddOns.channelLeft() }

        // The household's media key goes only to the server: off for a
        // streaming channel's outside hosts, on for everything else
        // (release review 2026-12-04).
        await MainActor.run { VideoPlayer.shared.setMediaAuth(station.networkType != .streaming) }

        // Branch on station type. Each type updates PlayerState with
        // appropriate context (channel + station + optional webURL)
        // so ContentView's binding picks the right view.
        switch station.networkType {
        case .standard, .playlist:
            // Schedule-driven video playback via mpv.
            //
            // .playlist shares this path because master's playlist
            // generator writes the same liquid_blocks shape standard
            // uses (each block has a single-entry plan pointing at one
            // video). All the player needs is the schedule reader;
            // both routes consume identical block_plan rows.
            await MainActor.run {
                PlayerState.shared.tune(to: channel, station: station, webURL: nil)
            }
            await loadInitialBlock(for: station)
            Task { await self.prefetchNextBlockIfNeeded() }

        case .web:
            // WKWebView channel (Weather, PPV browser). Stop mpv to
            // release decode resources; ContentView shows WebChannelView
            // because PlayerState.currentWebURL is set.
            //
            // Always stop() — it halts the previous channel's audio
            // AND bumps mpv's load generation so its rolling-prefetch
            // tasks bail (otherwise the old channel keeps playing
            // under the WebView and the music now-playing poll reports
            // IT). stop() does NOT tear down libmpv; the music page
            // then drives the same live mpv via /player/music/play.
            // (Earlier skip-stop for music was the bug:
            // prior channel audio kept playing, songs wouldn't start.)
            // Studio native PIN gate RETIRED (2026-09-26: the arrows
            // option is the only unlock) — the channel
            // tunes straight to its page and the page's own arrow-
            // driven pad is the one and only unlock. StudioPinGate
            // stays in the codebase but is never invoked, so the
            // overlay, remote-digit routing and unlock-window cache
            // are all inert. Consistency beats cleverness: two
            // prompts racing two expiry clocks was neither.
            var resolvedURL = resolveWebURL(for: station)
            // A channel that belongs to an add-on compiled into this
            // build: the add-on may give the page a few query items and
            // is told when the channel is on screen (AddOns.swift).
            // Every other web channel passes through unchanged.
            if let url = resolvedURL {
                resolvedURL = await MainActor.run {
                    AddOns.pageURL(url, for: station, channel: channel)
                }
            }
            // Back from an episode: open its show's page, not the hub.
            if let tag = pendingShowPageTag, let url = resolvedURL,
               url.lastPathComponent == "tv_shows_tv.html",
               var c = URLComponents(url: url.deletingLastPathComponent()
                    .appendingPathComponent("show_tv.html"),
                    resolvingAgainstBaseURL: false) {
                c.queryItems = [URLQueryItem(name: "show", value: tag)]
                resolvedURL = c.url ?? url
                NSLog("%@", "[Playback] back to the show page for \(tag)")
            }
            pendingShowPageTag = nil
            let pageURL = resolvedURL
            await MainActor.run {
                VideoPlayer.shared.stop()
                PlayerState.shared.tune(to: channel, station: station, webURL: pageURL)
                AddOns.channelTuned(station, channel: channel)
            }
            if resolvedURL == nil {
                NSLog("%@", "[Playback] web station \(station.networkName) has no web_url — nothing to display")
            }

        case .music:
            // Music channels: random-rotation audio playback from
            // master's music library_root (queried via /library/entries
            // by category=music, derived_tag=<station-subfolder>).
            // Scheduler is not involved; everything is a shuffled
            // looping playlist of audio files.
            await MainActor.run {
                PlayerState.shared.tune(to: channel, station: station, webURL: nil)
            }
            await loadMusicChannel(for: station)

        case .streaming:
            // Live HLS (or similar) URL stations. Config has a `streams`
            // array with one-or-more entries; we play the first usable
            // URL. mpv handles http(s)+m3u8 natively via libmpv, so the
            // code path is the same as a local file — just pass the
            // URL as the path to loadLoopingPlaylist. Linux handles
            // these through play_slot → _build_stream_point; Mac uses
            // this dedicated dispatch instead because we don't have
            // LiquidManager on this side.
            await MainActor.run {
                PlayerState.shared.tune(to: channel, station: station, webURL: nil)
            }
            await loadStreamingChannel(for: station)

        case .loop:
            // Loop channels: shuffle every video file under the
            // station's content_dir + hand to loadLoopingPlaylist
            // with loop-playlist=inf. Uses the directory-scoped
            // /library/entries/by-content-dir endpoint in HTTP mode
            // (bypasses the adult-category default-exclude — the
            // station config IS the access-control here) and a
            // local FileManager walk in NFS mode.
            await MainActor.run {
                PlayerState.shared.tune(to: channel, station: station, webURL: nil)
            }
            await loadLoopChannel(for: station)

        case .emulator:
            // Retro emulator channel — launches RetroArch.app
            // fullscreen with the configured libretro core + optional
            // ROM. Tune-away kills RetroArch (auto-save on SIGTERM
            // preserves progress). Mirrors the Linux field_player
            // StationPlayer.play_emulator flow.
            await MainActor.run {
                VideoPlayer.shared.stop()
                PlayerState.shared.tune(to: channel, station: station, webURL: nil)
            }
            // Spin up the libretro core for this station: dlopen the
            // core dylib, load the ROM, restore save state if one
            // exists, start the audio engine + 60Hz tick driver.
            // LibretroView (mounted in ContentView when network_type
            // is .emulator) renders frames the core publishes.
            // (Games are the Mac's for now: the Apple TV app has no
            // libretro core yet.)
            #if os(macOS)
            LibretroCore.shared.tuneIn(station: station)
            #endif

        case .guide:
            // The on-TV guide channel renders master's shared
            // /static/guide_channel.html in WKWebView — same page
            // the Linux Qt player uses. One visual maintained on
            // master, one shared codebase, future Windows port
            // inherits it too.
            let guideURL = guideChannelURL()
            await MainActor.run {
                VideoPlayer.shared.stop()
                PlayerState.shared.tune(to: channel, station: station, webURL: guideURL)
            }
            if guideURL == nil {
                NSLog("%@", "[Playback] guide station \(station.networkName) — master URL not configured, cannot load shared guide page")
            }

        case .unknown:
            NSLog("%@", "[Playback] unknown station type for \(station.networkName) — idle")
            await MainActor.run {
                VideoPlayer.shared.stop()
                PlayerState.shared.tune(to: channel, station: station, webURL: nil)
            }
        }

        return station
    }

    /// Tune to the next channel in catalog order (sorted by channel
    /// number). Wraps to the lowest channel after the highest.
    @discardableResult
    func tuneNext() async throws -> Station? {
        try await tuneRelative(direction: 1)
    }

    /// Tune to the previous channel in catalog order. Wraps to the
    /// highest channel before the lowest.
    @discardableResult
    func tunePrevious() async throws -> Station? {
        try await tuneRelative(direction: -1)
    }

    /// Build + show the channel-info banner for a freshly-tuned
    /// station. Standard stations try /system/now-showing for live
    /// show data; everything else uses the station's admin-defined
    /// fallback fields. Image is always the station's channel_logo,
    /// resolved against master_url so the SwiftUI AsyncImage can
    /// fetch it without needing to know about the master from
    /// inside the view.
    ///
    /// Fired automatically after each tuneAndPlay AND from the
    /// /player/info_banner HTTP route a remote's Info button hits
    /// — both paths funnel through PlayerState.showInfoBanner
    /// so the same 4s TTL + fade applies.
    func fireInfoBanner(for station: Station) async {
        // TV Shows on-demand: while a native episode plays, Info shows
        // THAT episode (show / SxxEyy / title / description) — the
        // schedule-based path below knows nothing about it. Covers the
        // remote's Info key and the HTTP info_banner route alike.
        if await fireTVShowInfoBannerIfActive() { return }
        let masterURL = await MainActor.run { SettingsStore.shared.current.masterURL }
            ?? ""
        let trimmedMaster = masterURL.trimmingCharacters(in: CharacterSet(charactersIn: "/ "))

        // Resolve the channel-logo string to a fetchable URL.
        var imageURL: URL? = nil
        if let logo = station.channelLogo?.trimmingCharacters(in: .whitespaces),
           !logo.isEmpty {
            if logo.hasPrefix("http://") || logo.hasPrefix("https://") {
                imageURL = URL(string: logo)
            } else if !trimmedMaster.isEmpty {
                let sep = logo.hasPrefix("/") ? "" : "/"
                imageURL = URL(string: "\(trimmedMaster)\(sep)\(logo)")
            }
        }

        // Standard stations: try live now-showing data.
        var showTitle = (station.infoBannerTitle?.isEmpty == false)
            ? station.infoBannerTitle!
            : station.networkName
        var seasonNumber = 0
        var episodeNumber = 0
        var episodeTitle = station.infoBannerSubtitle ?? ""
        var isNew = false

        if (station.networkType == .standard || station.networkType == .playlist),
           !trimmedMaster.isEmpty,
           let url = URL(string: "\(trimmedMaster)/system/now-showing") {
            do {
                // Bound the wait — URLSession.shared default is 60s, way
                // too long to pin a tune on a stuck master. Code review
                // 2026-05-03 flagged the missing timeout.
                var req = URLRequest(url: url)
                req.timeoutInterval = 4
                let (data, response) = try await URLSession.shared.masterData(for: req)
                if let http = response as? HTTPURLResponse, 200..<300 ~= http.statusCode {
                    struct Resp: Decodable {
                        struct Entry: Decodable {
                            let networkName: String
                            let showTitle: String?
                            let seasonNumber: Int?
                            let episodeNumber: Int?
                            let episodeTitle: String?
                            let isNew: Bool?
                            private enum CodingKeys: String, CodingKey {
                                case networkName = "network_name"
                                case showTitle = "show_title"
                                case seasonNumber = "season_number"
                                case episodeNumber = "episode_number"
                                case episodeTitle = "episode_title"
                                case isNew = "is_new"
                            }
                        }
                        let now: [Entry]
                    }
                    let decoded = try JSONDecoder().decode(Resp.self, from: data)
                    if let match = decoded.now.first(where: { $0.networkName == station.networkName }) {
                        if let t = match.showTitle, !t.isEmpty { showTitle = t }
                        seasonNumber = match.seasonNumber ?? 0
                        episodeNumber = match.episodeNumber ?? 0
                        if let t = match.episodeTitle, !t.isEmpty { episodeTitle = t }
                        isNew = match.isNew ?? false
                    }
                }
            } catch {
                // Master unreachable / parse error — fall through
                // to fallback fields. No-op.
            }
        }

        await PlayerState.shared.showInfoBanner(
            channelNumber: station.channelNumber,
            networkName: station.networkName,
            imageURL: imageURL,
            showTitle: showTitle,
            seasonNumber: seasonNumber,
            episodeNumber: episodeNumber,
            episodeTitle: episodeTitle,
            isNew: isNew
        )
    }

    /// Info banner for the ACTIVE native TV Shows episode: show title,
    /// SxxEyy, episode title, description, episode still. Returns false
    /// when no episode is active so callers fall through to the
    /// schedule-based banner. Metadata comes from the local synced
    /// catalog (WatchProgress.episodeInfo) — no master round-trip.
    func fireTVShowInfoBannerIfActive() async -> Bool {
        guard let uuid = activeTVShowUUID else { return false }
        guard let info = try? WatchProgress.episodeInfo(uuid: uuid) else {
            return false
        }
        let channel = activeTVShowChannel ?? 0
        // Badge shows the originating web channel (ch6 "TV Shows").
        var network = "TV SHOWS"
        if let stations = try? StationsCatalog.all(),
           let st = stations.first(where: { $0.channelNumber == channel }) {
            network = st.networkName
        }
        await PlayerState.shared.showInfoBanner(
            channelNumber: channel,
            networkName: network,
            imageURL: info.stillURL,
            showTitle: info.showTitle,
            seasonNumber: info.season,
            episodeNumber: info.episode,
            episodeTitle: info.episodeTitle,
            overview: info.overview,
            isNew: false
        )
        return true
    }

    /// Channels this device can offer. Everything on the Mac; on the
    /// Apple TV (and iPhone) not Games or the emulator channels (their
    /// cores would have to be built into the app, which the App Store's
    /// terms and the cores' GPL don't allow, 2026-12-06). Surfing skips
    /// them; the Apple TV's Guide leaves them out. On an iPhone, not
    /// Studio either: its screens are too small for a phone (2026-12-07;
    /// the iPad keeps it).
    nonisolated static func offeredHere(_ station: Station) -> Bool {
        #if os(macOS)
        return true
        #else
        if station.networkType == .emulator { return false }
        if hidesStudio, StudioPinGate.isStudioStation(station) { return false }
        let url = (station.webUrl ?? "").lowercased()
        return !url.contains("games_tv_browse")
        #endif
    }

    /// Set once at launch: this device is an iPhone (no Studio channel).
    nonisolated(unsafe) static var hidesStudio = false

    private func tuneRelative(direction: Int) async throws -> Station? {
        // Two filters:
        //   * `isHidden` — master-side hidden flag (stations.json or
        //     features.<name>=false). Linux field_player.py's nav loop
        //     applies the same filter.
        //   * `disabledChannels` — per-PLAYER hide list set in this
        //     box's Settings (see Tier 2 of the disable-features
        //     project). Lets a box skip a channel it doesn't want in
        //     channel-up / channel-down without touching master.
        // Both filters apply only to relative navigation; direct
        // digit tune still hits these channels (so an admin can poke
        // them without re-enabling).
        let disabled = await MainActor.run {
            Set(SettingsStore.shared.current.disabledChannels)
        }
        let catalog = (try StationsCatalog.all()).filter {
            !$0.isHidden && !disabled.contains($0.channelNumber) && Self.offeredHere($0)
        }
        guard !catalog.isEmpty else { return nil }
        let currentChan = activeChannel
            ?? PlayerState.shared.effectiveChannel()
            ?? catalog[0].channelNumber
        let currentIdx = catalog.firstIndex(where: { $0.channelNumber == currentChan }) ?? 0
        let nextIdx = ((currentIdx + direction) % catalog.count + catalog.count) % catalog.count
        let next = catalog[nextIdx]
        return try await tuneAndPlay(channel: next.channelNumber)
    }

    /// Play a single PPV movie file via mpv. Called from PPVRoutes.handlePlayFile
    /// AFTER the credit gate has succeeded against master. Stops any
    /// current playback, hides the WebView (clears PlayerState.currentWebURL
    /// momentarily), then loads the file as a one-entry "block" — so when
    /// the file ends, our normal end-of-list callback re-tunes the channel,
    /// which reasserts the WebChannelView so the user lands back on the
    /// PPV browser to pick another movie.
    ///
    /// On both natural end and user back-out, we POST to master's
    /// /ppv/credits/finalize-watch with watched_seconds. Master applies
    /// its grace-period rule (configurable, default 600s = 10 min) and
    /// refunds the credit if the user bailed early.
    func playSinglePPVFile(channel: Int, url: URL, filename: String,
                           entryUUID: String? = nil, userId: String? = nil,
                           resumeSeconds: Double = 0,
                           durationSeconds: Double? = nil) async {
        NSLog("%@", "[Playback] PPV play: ch=\(channel) resume=\(Int(resumeSeconds))s file=\(url.path)")

        // Stamp the start of this PPV so finalizePPVIfActive can compute
        // accurate watched_seconds whenever playback ends.
        activePPVFilename = filename
        activePPVStartedAt = Date()
        activePPVUUID = entryUUID
        activePPVUserId = userId
        activePPVDuration = durationSeconds
        ppvProgressTask?.cancel()
        ppvProgressTask = nil
        if entryUUID != nil, userId != nil {
            ppvProgressTask = Task { [weak self] in
                while !Task.isCancelled {
                    try? await Task.sleep(nanoseconds: 10_000_000_000)
                    guard !Task.isCancelled, let self else { return }
                    await self.recordActivePPVTick()
                }
            }
        }

        // Hide the WebView while the movie plays. ContentView watches
        // PlayerState.currentWebURL — clearing it makes the WKWebView
        // overlay drop, exposing the mpv NSOpenGLView underneath.
        await MainActor.run {
            PlayerState.shared.clearWebURL()
        }

        // Single-entry "block" — no slice limit (let mpv play the whole
        // file); resumeOffset starts it at the saved spot (0 = the top).
        // When it ends, onListEnd fires and we re-tune to the channel,
        // which puts the WebView back up. VideoPlayer.loadBlock bumps its
        // internal loadGeneration so any stale prefetch from a prior tune
        // is discarded.
        await loadPPVEntry(url: url, channel: channel,
                           resume: max(0, resumeSeconds), fresh: true)

        // Sidecar subtitles (.srt/.vtt next to the file on the master)
        // are attached by VideoPlayer when mpv has loaded the file, the
        // same way for every clip (attachSidecarsForCurrentClip).
    }

    /// POST {master}/ppv/credits/finalize-watch with the active PPV
    /// filename + watched_seconds. Master's PPVCreditIO applies its
    /// grace-period rule (default 10 min) — under threshold = full
    /// refund, over threshold = purchase stays. Idempotent: clears
    /// the active state when done so a stray second call (e.g. back
    /// then movie-end fires together) doesn't double-finalize.
    /// No-op if no PPV is active.
    func finalizePPVIfActive() async {
        // Save the spot first (Back / tune-away) — mpv still holds the
        // movie here. No-op after a natural end already latched it.
        await finalizePPVProgress(atEOF: false)
        guard let filename = activePPVFilename,
              let startedAt = activePPVStartedAt else { return }

        // Clear state FIRST so a re-entrant call short-circuits.
        activePPVFilename = nil
        activePPVStartedAt = nil

        let watchedSeconds = max(0, Date().timeIntervalSince(startedAt))
        NSLog("%@", "[Playback] finalize PPV: file=\(filename) watched=\(Int(watchedSeconds))s")

        // Enqueue durably FIRST, then let drain() do the network call.
        // This ordering means an app crash anywhere from here through the
        // URLSession round-trip can't lose the refund — worst case the
        // entry sits in pending_finalizes.json and gets replayed on next
        // launch. drain() removes successfully-posted entries so we don't
        // double-finalize. Earlier code path posted live first and only
        // enqueued on failure, which lost entries during the in-flight
        // window if the process died mid-call.
        await PendingFinalizes.shared.enqueue(filename: filename, watchedSeconds: watchedSeconds)
        await PendingFinalizes.shared.drain()
    }

    /// Record the active rental's spot and clear its progress context.
    /// `atEOF` snaps to the full length so it reads as finished (no
    /// Resume offered next time). Idempotent; no-op without a context.
    /// Hand the movie to mpv at `resume`; its end goes through
    /// ppvStreamEnded (real end vs dropped stream).
    private func loadPPVEntry(url: URL, channel: Int, resume: Double,
                              fresh: Bool) async {
        startOnDemandWatch(from: resume, fresh: fresh)
        let entry = PlaybackEntry(url: url, startSeconds: 0, endSeconds: 0)
        await MainActor.run {
            VideoPlayer.shared.loadBlock(
                entries: [entry],
                firstIndex: 0,
                resumeOffset: resume,
                onItemChanged: { _ in },
                onListEnd: {
                    Task {
                        await PlaybackController.shared.ppvStreamEnded(
                            url: url, channel: channel)
                    }
                }
            )
        }
    }

    /// mpv says the movie ended. Really ended → finalize + back to the
    /// PPV browser; stopped short → wait for the master and carry on.
    func ppvStreamEnded(url: URL, channel: Int) async {
        guard activePPVFilename != nil else { return }
        let uuid = activePPVUUID
        if endedEarly(duration: activePPVDuration),
           onDemandRecoveries < Self.maxRecoveries {
            onDemandRecoveries += 1
            let at = max(0, onDemandLastPos - 5)
            NSLog("%@", "[Playback] PPV stream dropped at \(Int(onDemandLastPos))s — waiting for the master, then resuming at \(Int(at))s")
            guard await waitForMaster(tvShow: nil, ppv: uuid),
                  activePPVFilename != nil else { return }
            await loadPPVEntry(url: url, channel: channel, resume: at, fresh: false)
            return
        }
        // Finished (or dropped too often — finalize saves the spot).
        let real = !endedEarly(duration: activePPVDuration)
        NSLog("%@", "[Playback] PPV movie ended — returning to PPV browser on channel \(channel)")
        await finalizePPVProgress(atEOF: real)
        await finalizePPVIfActive()
        _ = try? await tuneAndPlay(channel: channel)
    }

    func finalizePPVProgress(atEOF: Bool) async {
        guard let uuid = activePPVUUID else { return }
        let hadUser = activePPVUserId != nil
        let duration = activePPVDuration
        activePPVUUID = nil
        activePPVUserId = nil
        activePPVDuration = nil
        ppvProgressTask?.cancel()
        ppvProgressTask = nil
        stopOnDemandWatch()
        guard hadUser else { return }
        var pos: Double
        if atEOF, let d = duration, d > 0 {
            pos = d
        } else {
            pos = await MainActor.run { VideoPlayer.shared.currentTimeSeconds() } ?? 0
            if pos <= 0 { pos = onDemandLastPos }
        }
        guard pos > 0 else { return }
        NSLog("%@", "[Playback] finalize PPV progress: uuid=\(uuid) pos=\(Int(pos))s eof=\(atEOF)")
        await WatchProgress.recordProgress(uuid: uuid, position: pos, duration: duration)
    }

    /// One PPV recorder heartbeat (see ppvProgressTask).
    private func recordActivePPVTick() async {
        guard let uuid = activePPVUUID, activePPVUserId != nil else { return }
        let pos = await MainActor.run { VideoPlayer.shared.currentTimeSeconds() } ?? 0
        guard pos > 0 else { return }
        await WatchProgress.recordProgress(uuid: uuid, position: pos,
                                           duration: activePPVDuration)
    }

    /// Play a TV Shows episode on native mpv (the on-TV TV Shows path).
    /// Mirrors playSinglePPVFile minus the credit lifecycle, plus resume
    /// (mpv start= via resumeOffset) and watch-progress recording on
    /// exit. `resumeSeconds` is the saved position (0 to start fresh);
    /// `userId` + `durationSeconds` are the recording context written
    /// back by finalizeTVShowIfActive. `channel` is where the episode was
    /// launched from — we re-tune there on end so the WebView reasserts.
    func playSingleTVShowFile(channel: Int, url: URL, entryUUID: String,
                              userId: String?, resumeSeconds: Double,
                              durationSeconds: Double?) async {
        NSLog("%@", "[Playback] TV play: ch=\(channel) uuid=\(entryUUID) resume=\(Int(resumeSeconds))s file=\(url.path)")

        // If a previous episode is still active (e.g. the web UI starts
        // a new episode while one is playing), record ITS spot before
        // overwriting the active state — mpv still holds the old file
        // here, so time-pos reads the right position. No-op normally
        // (Back/Stop/EOF/tune-away already finalized).
        await finalizeTVShowIfActive()

        activeTVShowUUID = entryUUID
        activeTVShowUserId = userId
        activeTVShowDuration = durationSeconds
        activeTVShowChannel = channel

        // Media segments: fresh slate, async marker fetch (guarded
        // against a stale fetch landing after the next episode
        // started), and the pill/credits ticker.
        activeIntro = nil
        activeCredits = nil
        activeRecap = nil
        creditsCardShown = false
        Task { [weak self] in
            let seg = await WatchProgress.segments(uuid: entryUUID)
            await self?.adoptSegments(intro: seg.intro,
                                      credits: seg.credits,
                                      recap: seg.recap,
                                      forUuid: entryUUID)
        }
        segmentsTask?.cancel()
        segmentsTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 500_000_000)
                guard !Task.isCancelled, let self else { return }
                await self.segmentsTick()
            }
        }

        // Kick the ~10s periodic recorder (see tvShowProgressTask doc).
        tvShowProgressTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 10_000_000_000)
                guard !Task.isCancelled, let self else { return }
                await self.recordActiveTVShowTick()
            }
        }

        // Hide the WebView so the mpv layer shows (same as PPV).
        await MainActor.run {
            PlayerState.shared.clearWebURL()
        }

        // Single-entry block; resumeOffset hands mpv `start=` so it
        // begins at the saved spot. On natural EOF, finalize (latching
        // completion) + re-tune the originating channel.
        await loadTVShowEntry(url: url, uuid: entryUUID, channel: channel,
                              resume: resumeSeconds, fresh: true)

        // Sidecar subtitles (the translator's .en.srt and the rest) are
        // attached by VideoPlayer when mpv has loaded the file, as for
        // every clip, and the show's preferred subtitle language picks
        // among them (attachSidecarsForCurrentClip / reapplySubsForClip).
    }

    /// Hand the episode to mpv at `resume`; its end goes through
    /// tvShowStreamEnded (real end vs dropped stream).
    private func loadTVShowEntry(url: URL, uuid: String, channel: Int,
                                 resume: Double, fresh: Bool) async {
        startOnDemandWatch(from: resume, fresh: fresh)
        let entry = PlaybackEntry(url: url, startSeconds: 0, endSeconds: 0)
        await MainActor.run {
            VideoPlayer.shared.loadBlock(
                entries: [entry],
                firstIndex: 0,
                resumeOffset: resume,
                onItemChanged: { _ in },
                onListEnd: {
                    Task {
                        await PlaybackController.shared.tvShowStreamEnded(
                            uuid: uuid, url: url, channel: channel)
                    }
                }
            )
        }
    }

    /// mpv says the episode ended. Really ended → autoplay-next / return;
    /// stopped short (the master went away) → wait for it and carry on.
    func tvShowStreamEnded(uuid: String, url: URL, channel: Int) async {
        guard activeTVShowUUID == uuid else { return }
        let dur = activeTVShowDuration
        if endedEarly(duration: dur) {
            let at = max(0, onDemandLastPos - 5)
            guard onDemandRecoveries < Self.maxRecoveries else {
                NSLog("%@", "[Playback] TV stream dropped again at \(Int(onDemandLastPos))s — saving the spot, back to the show")
                await finalizeTVShowIfActive()
                await MainActor.run { VideoPlayer.shared.stop() }
                await returnToShowPage(channel: channel, episodeUUID: uuid)
                return
            }
            onDemandRecoveries += 1
            NSLog("%@", "[Playback] TV stream dropped at \(Int(onDemandLastPos))s of \(Int(dur ?? 0))s — waiting for the master, then resuming at \(Int(at))s")
            guard await waitForMaster(tvShow: uuid, ppv: nil),
                  activeTVShowUUID == uuid else { return }
            NSLog("%@", "[Playback] master is back — resuming \(uuid) at \(Int(at))s")
            await loadTVShowEntry(url: url, uuid: uuid, channel: channel,
                                  resume: at, fresh: false)
            return
        }
        NSLog("%@", "[Playback] TV episode ended — autoplay-next / return ch \(channel)")
        await finalizeTVShowIfActive(atEOF: true)
        await autoplayNextOrReturn(afterUuid: uuid, channel: channel)
    }

    /// Record the resume position for the active TV Shows episode and
    /// clear the active state. Idempotent (clears first so a stray second
    /// call — e.g. back then EOF firing together — doesn't double-write).
    /// `atEOF` snaps the position to the full duration so the completion
    /// threshold latches even if mpv reported time-pos slightly short.
    /// No-op if no TV episode is active. Mirrors the Linux tuner's
    /// _record_tvshow_progress — records to the MASTER (single source of
    /// truth) so resume is shared across every TV + the browser.
    func finalizeTVShowIfActive(atEOF: Bool = false) async {
        guard let uuid = activeTVShowUUID else { return }
        let hadUser = activeTVShowUserId != nil
        let duration = activeTVShowDuration

        // Clear FIRST so a re-entrant call short-circuits.
        activeTVShowUUID = nil
        activeTVShowUserId = nil
        activeTVShowDuration = nil
        activeTVShowChannel = nil
        tvShowProgressTask?.cancel()
        tvShowProgressTask = nil
        stopOnDemandWatch()
        // Segments teardown. At natural EOF the credits-card state
        // SURVIVES into autoplayNextOrReturn (that's the no-second-
        // countdown fast path); on Back / tune-away it's a full
        // cancel — a parked next episode must never fire from the hub.
        segmentsTask?.cancel()
        segmentsTask = nil
        activeIntro = nil
        activeCredits = nil
        await MainActor.run { PlayerState.shared.setSkipIntroVisible(false) }
        if !atEOF {
            creditsCardShown = false
            upNextPending = nil
            await MainActor.run { PlayerState.shared.hideUpNext() }
        }

        guard hadUser else { return }   // household resolved at play time

        var pos: Double
        if atEOF, let d = duration, d > 0 {
            pos = d
        } else {
            pos = await MainActor.run { VideoPlayer.shared.currentTimeSeconds() } ?? 0
            // Left while the stream was down: mpv has no position, the
            // watch kept the last one.
            if pos <= 0 { pos = onDemandLastPos }
        }
        guard pos > 0 else { return }
        NSLog("%@", "[Playback] finalize TV: uuid=\(uuid) pos=\(Int(pos))s eof=\(atEOF)")
        // watch_progress lives on the master — record there (shared fleet-wide).
        await WatchProgress.recordProgress(uuid: uuid, position: pos, duration: duration)
    }

    /// One periodic-recorder heartbeat: post the active episode's
    /// current position to the master. Re-checks the active state each
    /// tick (the episode may have finalized while this task slept).
    private func recordActiveTVShowTick() async {
        guard let uuid = activeTVShowUUID, activeTVShowUserId != nil else { return }
        let pos = await MainActor.run { VideoPlayer.shared.currentTimeSeconds() } ?? 0
        guard pos > 0 else { return }
        await WatchProgress.recordProgress(uuid: uuid, position: pos,
                                           duration: activeTVShowDuration)
    }

    /// Late-arriving marker adoption — ignored if the episode changed
    /// while the fetch was in flight.
    private func adoptSegments(intro: (Double, Double)?,
                               credits: (Double, Double)?,
                               recap: (Double, Double)?,
                               forUuid uuid: String) {
        guard activeTVShowUUID == uuid else { return }
        activeIntro = intro.map { (start: $0.0, end: $0.1) }
        activeCredits = credits.map { (start: $0.0, end: $0.1) }
        activeRecap = recap.map { (start: $0.0, end: $0.1) }
    }

    /// One segments-ticker beat (~2Hz while a TV episode is active):
    /// the Skip Intro pill rides the intro window (from 2s IN, so it
    /// never pre-empts the scene before the theme; moot once <3s
    /// of intro remain), and the Up Next card rises the
    /// moment the credits roll — its countdown IS the file's remaining
    /// time, re-set each beat so pausing freezes it and a seek back
    /// out of the credits retracts it.
    private func segmentsTick() async {
        guard let uuid = activeTVShowUUID else {
            await MainActor.run { PlayerState.shared.setSkipIntroVisible(false) }
            return
        }
        let pos = await MainActor.run { VideoPlayer.shared.currentTimeSeconds() } ?? 0
        // Recap and intro share the one pill slot (they can't
        // overlap — the recap ends before the intro starts).
        var pill = false
        var kind = "intro"
        if let r = activeRecap, pos >= (r.start + 2), pos < (r.end - 3) {
            pill = true
            kind = "recap"
        } else if let i = activeIntro {
            pill = pos >= (i.start + 2) && pos < (i.end - 3)
        }
        let showPill = pill
        let pillKind = kind
        await MainActor.run { PlayerState.shared.setSkipIntroVisible(showPill, kind: pillKind) }

        guard let cr = activeCredits,
              let dur = activeTVShowDuration, dur > 0 else { return }
        if pos >= cr.start {
            if creditsCardShown {
                let left = max(0, Int((dur - pos).rounded(.up)))
                await MainActor.run { PlayerState.shared.setUpNextSeconds(left) }
            } else {
                creditsCardShown = true
                await raiseCreditsCard(afterUuid: uuid,
                                       remaining: max(1, Int((dur - pos).rounded(.up))))
            }
        } else if creditsCardShown {
            creditsCardShown = false
            upNextPending = nil
            await MainActor.run { PlayerState.shared.hideUpNext() }
        }
    }

    /// Raise the credits-timed Up Next card: resolve the next episode
    /// ONCE (same resolution the post-EOF path uses) and park it in
    /// upNextPending, so OK / the natural EOF can fire it instantly.
    /// No countdown task — the segments ticker owns the number.
    private func raiseCreditsCard(afterUuid: String, remaining: Int) async {
        guard upNextTask == nil, upNextPending == nil else { return }
        guard let next = try? WatchProgress.nextEntry(afterUuid: afterUuid),
              let url = try? Storage.resolveContentPath(next.wire),
              let ch = activeTVShowChannel else {
            return   // end of show → the plain EOF return-to-hub path runs
        }
        let r = await WatchProgress.resumeFor(uuid: next.uuid)
        let resume = (!r.completed && r.position > 10) ? r.position : 0
        let uid = Self.localUserID
        upNextPending = PendingNext(uuid: next.uuid, url: url, userId: uid,
                                    resume: resume, duration: next.duration,
                                    channel: ch)
        let n = next
        let secs = remaining
        await MainActor.run {
            PlayerState.shared.showUpNext(
                showTitle: n.showTitle, seasonNumber: n.season,
                episodeNumber: n.episode, episodeTitle: n.episodeTitle,
                stillURL: n.stillURL, seconds: secs)
        }
        NSLog("%@", "[Playback] credits-timed Up Next card → \(next.uuid) (\(secs)s of credits)")
    }

    /// OK while the Skip Intro pill is up → jump to the intro's end.
    func skipIntroNow() async {
        guard activeTVShowUUID != nil else { return }
        let pos = await MainActor.run { VideoPlayer.shared.currentTimeSeconds() } ?? 0
        var seg: (start: Double, end: Double)?
        if let r = activeRecap, pos >= (r.start - 1), pos < r.end {
            seg = r
        } else if let i = activeIntro {
            seg = i
        }
        guard let i = seg else { return }
        let target = Int(i.end.rounded())
        await MainActor.run {
            VideoPlayer.shared.seekAbsolute(target)
            PlayerState.shared.setSkipIntroVisible(false)
        }
        NSLog("%@", "[Playback] skip intro → \(target)s")
    }

    /// Autoplay-next: when a TV episode ends, roll straight into the next
    /// episode of the same show (same-season next, then first of next
    /// season). At the end of the show, return to the originating web
    /// channel. Mirrors the Linux tuner's play-next path — but in-process
    /// (no HTTP), since the Mac drives mpv directly.
    func autoplayNextOrReturn(afterUuid: String, channel: Int) async {
        // Credits-timed card already counted this episode down while
        // its credits rolled — no second countdown, roll now.
        if creditsCardShown, upNextPending != nil {
            creditsCardShown = false
            NSLog("%@", "[Playback] credits card already ran — instant roll")
            await fireUpNext()
            return
        }
        guard let next = try? WatchProgress.nextEntry(afterUuid: afterUuid),
              let url = try? Storage.resolveContentPath(next.wire) else {
            NSLog("%@", "[Playback] end of show — returning to channel \(channel)")
            await returnToShowPage(channel: channel, episodeUUID: afterUuid)
            return
        }
        // Resolve resume + user up front so OK / the timer can fire the
        // next episode instantly.
        let r = await WatchProgress.resumeFor(uuid: next.uuid)
        let resume = (!r.completed && r.position > 10) ? r.position : 0
        let uid = Self.localUserID
        upNextPending = PendingNext(uuid: next.uuid, url: url, userId: uid,
                                    resume: resume, duration: next.duration,
                                    channel: channel)
        let seconds = Self.upNextSeconds
        let n = next
        await MainActor.run {
            PlayerState.shared.showUpNext(
                showTitle: n.showTitle, seasonNumber: n.season,
                episodeNumber: n.episode, episodeTitle: n.episodeTitle,
                stillURL: n.stillURL, seconds: seconds)
        }
        NSLog("%@", "[Playback] Up Next card → \(next.uuid) (\(seconds)s)")
        // Count down once per second on the card; fire when it elapses,
        // unless Back cancels or OK plays now (both cancel this task).
        upNextTask?.cancel()
        upNextTask = Task { [weak self] in
            for remaining in stride(from: seconds, through: 1, by: -1) {
                await MainActor.run { PlayerState.shared.setUpNextSeconds(remaining) }
                do { try await Task.sleep(nanoseconds: 1_000_000_000) }
                catch { return }   // cancelled (Back / OK) — don't fire here
            }
            if Task.isCancelled { return }
            await self?.fireUpNext()
        }
    }

    /// Play the queued next episode + tear the card down. Guarded by
    /// `upNextPending` so the natural-elapse path and the OK path can't
    /// double-fire.
    private func fireUpNext() async {
        guard let p = upNextPending else { return }
        upNextPending = nil
        upNextTask = nil
        await MainActor.run { PlayerState.shared.hideUpNext() }
        NSLog("%@", "[Playback] autoplay-next → \(p.uuid)")
        await playSingleTVShowFile(
            channel: p.channel, url: p.url, entryUUID: p.uuid,
            userId: p.userId, resumeSeconds: p.resume, durationSeconds: p.duration)
    }

    /// OK during the Up Next card → skip the countdown, play next now.
    /// Covers both cards: the post-EOF countdown (upNextTask) and the
    /// credits-timed card (no task — the episode is still playing, so
    /// firing also finalizes it at its current, credits-deep position).
    func playUpNextNow() async {
        if upNextTask == nil, creditsCardShown, upNextPending != nil {
            creditsCardShown = false
            NSLog("%@", "[Playback] OK during credits → next episode now")
            await fireUpNext()
            return
        }
        guard upNextTask != nil else { return }
        upNextTask?.cancel()
        upNextTask = nil
        await fireUpNext()
    }

    /// Back during the Up Next card → cancel the autoplay and return to
    /// the originating web channel (the hub), matching Back-exits-video.
    func cancelUpNextCountdown(returnToHub: Bool) async {
        guard upNextTask != nil || upNextPending != nil else { return }
        upNextTask?.cancel()
        upNextTask = nil
        let ch = upNextPending?.channel
        let nextUUID = upNextPending?.uuid
        upNextPending = nil
        await MainActor.run { PlayerState.shared.hideUpNext() }
        if returnToHub, let ch {
            NSLog("%@", "[Playback] Up Next cancelled → return to channel \(ch)")
            await returnToShowPage(channel: ch, episodeUUID: nextUUID)
        }
    }

    /// Music channels: shuffle every track from the station's
    /// derived_tag bucket on master and hand the result to
    /// VideoPlayer.loadLoopingPlaylist — loops forever, audio
    /// extensions only.
    private func loadMusicChannel(for station: Station) async {
        // Derive the station's music subfolder name (e.g. "80s") from
        // its contentDir. Used as both the local-mode path component
        // AND the HTTP-mode by-tag query (the universal-library
        // scanner sets derived_tag = subfolder).
        let subPath: String
        if let dir = station.contentDir, !dir.isEmpty {
            let marker = "/music/"
            if let r = dir.range(of: marker) {
                subPath = String(dir[r.upperBound...]).trimmingCharacters(in: CharacterSet(charactersIn: "/"))
            } else if dir.hasPrefix("/app/media/music") {
                subPath = String(dir.dropFirst("/app/media/music".count)).trimmingCharacters(in: CharacterSet(charactersIn: "/"))
            } else {
                subPath = ""
            }
        } else {
            subPath = ""
        }

        let audioExts: Set<String> = ["mp3", "m4a", "flac", "wav", "aac", "ogg", "opus", "wma"]
        // Tracks list paired with optional cover URL per file. Cover
        // comes from the library entry's image_url (master serves
        // album art at /runtime/music_art/...).
        var tracks: [(url: URL, cover: URL?)] = []

        let settings = SettingsStore.shared.current
        let gen = tuneGeneration
        let httpTracks = await Self.fetchTracksHTTP(
            forTag: subPath,
            category: "music",
            allowedExts: audioExts,
            settings: settings
        )
        // Another channel tuned while the list was fetched: leave it be.
        guard gen == tuneGeneration else {
            NSLog("%@", "[Playback] music \(station.networkName): channel changed during the track fetch — dropped")
            return
        }
        if httpTracks.isEmpty {
            NSLog("%@", "[Playback] music station \(station.networkName) has no audio files for tag '\(subPath)'")
            await MainActor.run { VideoPlayer.shared.stop() }
            return
        }
        tracks = httpTracks.map { (url: $0.url, cover: $0.coverArtURL) }
        tracks.shuffle()

        let withCover = tracks.filter { $0.cover != nil }.count
        NSLog("%@", "[Playback] loadMusicChannel \(station.networkName) — \(tracks.count) tracks (\(withCover) with explicit cover URL)")
        let entries = tracks.map {
            PlaybackEntry(url: $0.url, startSeconds: 0, endSeconds: 0, coverArtURL: $0.cover)
        }
        guard gen == tuneGeneration else { return }
        await MainActor.run {
            VideoPlayer.shared.loadLoopingPlaylist(entries: entries)
            VideoPlayer.shared.applyMusicOSD()
        }
    }

    /// Loop channels: continuous shuffled playback of every playable
    /// video file under the station's `content_dir`. Same loop-forever
    /// mechanic as music, just sourced from a directory.
    ///
    /// HTTP mode: hits /library/entries/by-content-dir?path=<dir> on
    /// master to enumerate. That endpoint deliberately bypasses the
    /// adult-category default-exclude — the path itself is the access
    /// gate (an admin-curated station config points at it).
    ///
    /// NFS mode: walks the local mount via FileManager. The station's
    /// content_dir is interpreted as a master-container path
    /// (/app/media/...) which the player rebases onto its own mount
    /// via Storage.resolveContentPath.
    private func loadLoopChannel(for station: Station) async {
        guard let contentDir = station.contentDir, !contentDir.isEmpty else {
            NSLog("%@", "[Playback] loop station \(station.networkName) has no content_dir — idling")
            await MainActor.run { VideoPlayer.shared.stop() }
            return
        }

        let videoExts: Set<String> = [
            "mp4", "m4v", "mkv", "mov", "avi", "webm", "mpg", "mpeg",
            "ts", "3gp", "wmv", "flv",
        ]
        var urls: [URL] = []

        let settings = SettingsStore.shared.current
        let gen = tuneGeneration
        // Fetch the directory listing from master. Build the master
        // URL the same way the rest of the app does (masterURL from
        // settings, fall back to localhost).
        let masterStr = (settings.masterURL ?? "").trimmingCharacters(in: .whitespacesAndNewlines)
        let base = (masterStr.isEmpty
                    ? URL(string: "http://127.0.0.1:\(settings.serverPort)")
                    : URL(string: masterStr)) ?? URL(string: "http://127.0.0.1:7979")!
        var comps = URLComponents(url: base.appendingPathComponent("library/entries/by-content-dir"),
                                   resolvingAgainstBaseURL: false)
        comps?.queryItems = [URLQueryItem(name: "path", value: contentDir)]
        guard let listURL = comps?.url else {
            NSLog("%@", "[Playback] loop \(station.networkName): could not build listing URL")
            await MainActor.run { VideoPlayer.shared.stop() }
            return
        }
        do {
            var req = URLRequest(url: listURL, timeoutInterval: 10)
            req.setValue("1", forHTTPHeaderField: "X-Krevon-API-Version")
            // Authorize the listing for adult-content_dir loop
            // stations: master's §13.7 strip empties an adult
            // playlist for callers without adult access, and the
            // player has no portal session / X-Adult-Token. The
            // media secret (already used to stream every one of
            // these files) is accepted by master as sufficient.
            let loopMediaSecret = settings.cachedMediaSecret
            if !loopMediaSecret.isEmpty {
                req.setValue(loopMediaSecret,
                             forHTTPHeaderField: "X-Krevon-Media-Auth")
            }
            let (data, resp) = try await URLSession.shared.masterData(for: req)
            // Another channel tuned while the listing was fetched: the
            // old one must neither stop nor replace it.
            guard gen == tuneGeneration else {
                NSLog("%@", "[Playback] loop \(station.networkName): channel changed during the listing fetch — dropped")
                return
            }
            guard let http = resp as? HTTPURLResponse, http.statusCode == 200 else {
                NSLog("%@", "[Playback] loop \(station.networkName): listing HTTP \((resp as? HTTPURLResponse)?.statusCode ?? -1)")
                await MainActor.run { VideoPlayer.shared.stop() }
                return
            }
            let json = try JSONSerialization.jsonObject(with: data) as? [String: Any]
            let entries = (json?["entries"] as? [[String: Any]]) ?? []
            // Build /media/stream URLs from each entry's `path`
            // (canonical form: media/<root>/<sub>) so playback goes
            // through master.
            for e in entries {
                let realpath = (e["realpath"] as? String) ?? ""
                let ext = (realpath as NSString).pathExtension.lowercased()
                guard videoExts.contains(ext) else { continue }
                let canonical = (e["path"] as? String) ?? ""
                if canonical.isEmpty { continue }
                let segments = canonical.split(separator: "/").map { String($0) }
                let escaped = segments
                    .map { $0.addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? $0 }
                    .joined(separator: "/")
                let baseStr = base.absoluteString.trimmingCharacters(in: CharacterSet(charactersIn: "/"))
                if let url = URL(string: "\(baseStr)/media/stream/\(escaped)") {
                    urls.append(url)
                }
            }
        } catch {
            NSLog("%@", "[Playback] loop \(station.networkName): listing fetch failed: \(error.localizedDescription)")
            guard gen == tuneGeneration else { return }
            await MainActor.run { VideoPlayer.shared.stop() }
            return
        }
        guard gen == tuneGeneration else { return }

        guard !urls.isEmpty else {
            NSLog("%@", "[Playback] loop station \(station.networkName) has no playable video files in \(contentDir)")
            await MainActor.run { VideoPlayer.shared.stop() }
            return
        }
        urls.shuffle()
        NSLog("%@", "[Playback] loadLoopChannel \(station.networkName) — \(urls.count) files")
        let entries = urls.map { PlaybackEntry(url: $0, startSeconds: 0, endSeconds: 0, coverArtURL: nil) }
        await MainActor.run {
            VideoPlayer.shared.loadLoopingPlaylist(entries: entries)
        }
    }


    /// Streaming (HLS / live URL) channels. Station config has a
    /// `streams` array; we play the first entry whose `url` looks
    /// usable. mpv handles HTTP(S) + m3u8 natively, so the playback
    /// code is the same as a local file — URL goes into a
    /// PlaybackEntry as its url and loadLoopingPlaylist queues it
    /// with loop-playlist=inf. For live streams the stream itself
    /// is infinite so the loop is a safety net, not a real trigger.
    private func loadStreamingChannel(for station: Station) async {
        guard let streams = station.streams, !streams.isEmpty else {
            NSLog("%@", "[Playback] streaming station \(station.networkName) has no streams[] in its config")
            await MainActor.run { VideoPlayer.shared.stop() }
            return
        }
        guard let pick = streams.first(where: { !$0.url.isEmpty }) else {
            NSLog("%@", "[Playback] streaming station \(station.networkName) has no usable stream URL")
            await MainActor.run { VideoPlayer.shared.stop() }
            return
        }
        guard let url = URL(string: pick.url) else {
            NSLog("%@", "[Playback] streaming station \(station.networkName) has malformed URL: \(pick.url)")
            await MainActor.run { VideoPlayer.shared.stop() }
            return
        }

        NSLog("%@", "[Playback] loadStreamingChannel \(station.networkName) — \(url.absoluteString)")
        let entry = PlaybackEntry(url: url, startSeconds: 0, endSeconds: 0)
        await MainActor.run {
            VideoPlayer.shared.loadLoopingPlaylist(entries: [entry])
        }
    }

    /// Compute the web URL for a web-type station, rewriting any
    /// `localhost:<other-port>` references to point at THIS player's
    /// own port. Master configs commonly hardcode bedroom's port
    /// (e.g. `http://localhost:4243/static/ppv/ppv.html`) — without
    /// rewriting we'd 404 because OUR server is on 7979 (or whatever).
    /// External URLs (weather.com etc) are returned unchanged.
    ///
    /// Also handles RELATIVE web_url values (e.g. `/static/ppv/ppv.html`,
    /// Build the URL for the shared on-TV guide page that lives on
    /// master at /static/guide_channel.html. Returns nil if the
    /// master URL isn't configured — in which case the guide branch
    /// in `tune(to:)` logs and idles instead of opening a blank
    /// WKWebView. Cache-bust string is kept in sync with the Linux
    /// Qt player's `_GUIDE_CACHE_BUST` constant in
    /// `krevon/qt/tuner.py` so both clients pick up master CSS/JS
    /// revisions on the next tune-in. Bump both together.
    private func guideChannelURL() -> URL? {
        // Loads from MASTER's origin — the guide's schedule data
        // (/summary, /schedules/*) must come from master's live DB,
        // NOT the player's local synced catalog (which is stale /
        // shaped for the player's own playback, not the guide). An
        // earlier attempt to load from the player origin so the
        // cross-origin /player/disabled-channels fetch would work
        // broke the guide outright (player served stale schedule
        // data) — reverted 2026-05-15. The per-box disabled-channel
        // filtering is instead passed via a `disabled` query param
        // (read by guide_channel.js) so the guide stays master-served
        // but still hides this box's hidden channels. See
        // backlog/per_player_channel_pin_gates.md.
        guard let masterURL = SettingsStore.shared.current.masterURL,
              !masterURL.isEmpty else {
            return nil
        }
        let trimmed = masterURL.hasSuffix("/")
            ? String(masterURL.dropLast())
            : masterURL
        var comps = URLComponents(
            string: "\(trimmed)/static/guide_channel.html")
        var items = [URLQueryItem(name: "v", value: "qtphase15")]
        let disabled = SettingsStore.shared.current.disabledChannels.sorted()
        if !disabled.isEmpty {
            items.append(URLQueryItem(
                name: "disabled",
                value: disabled.map(String.init).joined(separator: ",")))
        }
        comps?.queryItems = items
        return comps?.url
    }

    /// the canonical PPV station shape per the ppv.json template). A
    /// relative URL has no scheme/host, so WKWebView can't load it —
    /// we treat it as "served by this player" and prepend
    /// `http://127.0.0.1:<our-port>` to make it concrete.
    private func resolveWebURL(for station: Station) -> URL? {
        guard let raw = station.webUrl, !raw.isEmpty else { return nil }
        guard var components = URLComponents(string: raw) else {
            NSLog("%@", "[Playback] could not parse web_url '\(raw)'")
            return nil
        }
        let ourPort = SettingsStore.shared.current.serverPort
        // Relative URL (no scheme): assume it's served by this player.
        if components.scheme == nil {
            components.scheme = "http"
            components.host = "127.0.0.1"
            components.port = ourPort
        } else if components.host == "localhost" || components.host == "127.0.0.1" {
            // Absolute URL pointing at localhost on some other port —
            // rewrite to our port so we hit OUR server, not a sibling
            // player on the same machine.
            components.port = ourPort
        }
        return components.url
    }

    // MARK: - Initial block load

    /// Resolves the current schedule item, builds entries from its
    /// block, and hands to VideoPlayer.loadBlock. Wires up the
    /// callbacks for item transitions (drives prefetch) and list end
    /// (fallback if prefetch fell behind).
    /// `continuing` = the same channel re-loading itself (the block-
    /// boundary re-anchor), not a tune: the viewer's subtitle choice
    /// carries over.
    private func loadInitialBlock(for station: Station, continuing: Bool = false) async {
        guard let current = try? ScheduleReader.currentItem(station: station.networkName) else {
            // `currentItem` returns nil EITHER when no block covers
            // `now` (a genuine schedule gap) OR when a block does
            // exist but its plan is empty — which is how every off-
            // air slot is persisted (`_persist_offair_block` writes
            // plan_json=[]). The two cases want very different
            // rendering: a real gap → idle; an off-air block → the
            // broadcast-tradition sign-off cinematic + looped
            // pattern. Probe currentBlock separately to tell them
            // apart. (Mac parity for the Linux player's
            // `_tune_offair_fallback`, 2026-05-13.)
            // Nothing of the old queue plays on: no corner may outlive it.
            await clearComingUp()
            if (try? ScheduleReader.currentBlock(station: station.networkName)) ?? nil != nil {
                await playOffAirFallback(for: station)
                return
            }
            NSLog("%@", "[Playback] no current item for station \(station.networkName) — idle")
            let generation = await MainActor.run { () -> Int in
                VideoPlayer.shared.stop()
                return VideoPlayer.shared.currentGeneration
            }
            // Nothing scheduled yet (a new channel before its first sync,
            // a gap): look again like the off-air screen does, so the
            // channel starts by itself once a sync brings a programme.
            watchOffAir(for: station, generation: generation)
            return
        }

        // Diagnostic trail — if user reports "wrong show" or "started
        // from frame 0 when it should be mid-show" we want timestamps
        // + offsets to compare against master's truth (curl
        // /schedules/<station> on master). See
        // docs/upstream/BUG-block-boundary-tune-in.md.
        let now = Date()
        let elapsed = now.timeIntervalSince(current.block.startTime)
        NSLog("%@", "[Playback] tune diagnostic for \(station.networkName): " +
              "now=\(now) " +
              "block=\(current.block.id) (\(current.block.title)) " +
              "block_start=\(current.block.startTime) " +
              "block_end=\(current.block.endTime) " +
              "elapsed_into_block=\(String(format: "%.2f", elapsed))s " +
              "current_item.path=\(current.item.path) " +
              "current_item.duration=\(String(format: "%.2f", current.item.duration))s " +
              "resumeSeconds=\(String(format: "%.2f", current.resumeSeconds))s")

        let plan: [PlanItem]
        do {
            plan = try current.block.decodedPlan()
        } catch {
            NSLog("%@", "[Playback] could not decode plan for block \(current.block.id): \(error)")
            await clearComingUp()
            return
        }

        // Resolve entries; track which original-plan indices survived
        // so we can pick the right firstIndex even after filtering.
        let (allEntries, firstEntryIndex, idResume) = buildEntriesAndFirstIndex(
            from: plan,
            currentItem: current.item,
            stationName: station.networkName,
            offsetIntoItem: current.offsetIntoItem
        )
        guard !allEntries.isEmpty else {
            NSLog("%@", "[Playback] block \(current.block.id) has no playable items — bailing")
            await clearComingUp()
            return
        }
        // Only the entries from the current one onward are queued, and
        // the player reports positions in THAT queue. Handing over the
        // whole plan with a start index left every index here off by
        // that start after a mid-block tune: the next block's boundary
        // was never recognised, and its Nth entry was mistaken for its
        // first — a "drift" re-load a few minutes into every block
        // (1.0.95, review 2026-10-03). Keep one numbering: the queue's.
        let entries = Array(allEntries[firstEntryIndex...])
        let (allOffsets, allLengths) = Self.timing(allEntries)

        loadedBlocks = [LoadedBlock(
            blockID: current.block.id,
            startTime: current.block.startTime,
            endTime: current.block.endTime,
            planJson: current.block.planJson,
            firstEntryIndex: 0,
            lastEntryIndex: entries.count - 1,
            entryOffsets: Array(allOffsets[firstEntryIndex...]),
            entryLengths: Array(allLengths[firstEntryIndex...])
        )]
        catchUpTask?.cancel()
        catchUpSkipIndex = 0
        totalEntriesLoaded = entries.count
        queuedEntries = entries
        currentQueueIndex = 0
        await startSqueezeWatch(station)
        let firstIDResume = idResume

        // Resume offset only makes sense if the first item we'll play is
        // the actual scheduled file. If it got substituted with a fallback
        // (because the original was non-decodable, e.g. .mkv), the
        // fallback file may be SHORTER than the resume offset and seeking
        // into it would fail — AVPlayer would mark the item as failed
        // and AVQueuePlayer would skip immediately to the next item,
        // throwing off schedule alignment. Detect this and zero the
        // resume so the fallback plays from its start.
        let firstURL = entries[0].url
        let firstIsFallback = (firstURL == Self.fallbackURL())
        // A Station ID slice resumes at its point in the loop, not at
        // the filler's own position.
        let resumeOffset = firstIsFallback ? 0 : (idResume ?? current.resumeSeconds)
        if firstIsFallback {
            NSLog("[Playback] first item is fallback — overriding resumeOffset to 0 so fallback plays from start")
        }

        let stationName = station.networkName

        NSLog("%@", "[Playback] loadInitialBlock \(current.block.id) (\(current.block.title)) — \(entries.count) of \(allEntries.count) entries queued (plan entry \(firstEntryIndex) onward), resume \(resumeOffset)")

        await MainActor.run {
            VideoPlayer.shared.loadBlock(
                entries: entries,
                firstIndex: 0,
                resumeOffset: resumeOffset,
                keepSubtitleChoice: continuing,
                onItemChanged: { idx in
                    Task { await PlaybackController.shared.handleItemChanged(idx, stationName: stationName) }
                },
                onListEnd: {
                    Task { await PlaybackController.shared.handleListEnd(stationName: stationName) }
                }
            )
        }
        await updateComingUp(0, at: firstIDResume)
    }

    // MARK: - "Coming up next" over a Station ID (2026-12-04)

    /// The first queue index of the run of Station ID slices the corner
    /// is up for (nil: no corner).
    private var comingUpRunStart: Int?
    /// Bumped whenever the corner is raised or dropped (and so on every
    /// tune): a lookup that finishes under another number is stale and
    /// shows nothing. Counterpart of the Linux tuner's _coming_up_gen.
    private var comingUpGen = 0
    /// True while the corner may be on screen.
    private var comingUpShown = false
    /// Takes the corner down by itself shortly after the ID was due to
    /// end, whatever happened to the queue in the meantime.
    private var comingUpExpiry: Task<Void, Never>?
    /// A Station ID shorter than this gets no corner: it would flash.
    private static let comingUpMinSeconds = 5.0
    /// Slack past the ID's scheduled end before the corner expires.
    private static let comingUpExpirySlack = 2.0

    /// Raise the "Coming up next" corner when a Station ID starts (the
    /// programme after the gap and the time it starts, from the same
    /// lookup as the squeezed credits), keep it up across the ID's
    /// slices, and drop it when anything else plays. Mac counterpart of
    /// the Linux tuner's _coming_up_on / _coming_up_off.
    private func updateComingUp(_ idx: Int, at position: Double? = nil) async {
        guard idx >= 0, idx < queuedEntries.count, queuedEntries[idx].isStationID else {
            await clearComingUp()
            return
        }
        if let s = comingUpRunStart, s <= idx,
           queuedEntries[s...idx].allSatisfy({ $0.isStationID }) {
            return      // the next slice of the same ID: already up
        }
        await clearComingUp()
        comingUpRunStart = idx
        let gen = comingUpGen
        let tune = tuneGeneration
        var end = idx
        while end + 1 < queuedEntries.count, queuedEntries[end + 1].isStationID { end += 1 }
        let here = queuedEntries[idx]
        var left = max(0, here.endSeconds - max(position ?? here.startSeconds, here.startSeconds))
        if end > idx {
            for e in queuedEntries[(idx + 1)...end] { left += e.endSeconds - e.startSeconds }
        }
        guard left >= Self.comingUpMinSeconds else { return }
        let ends = Date().addingTimeInterval(left)
        let (info, nextIsOffAir) = await squeezeLookup(after: end)
        // A channel change, the next item or a re-load while looking it up.
        guard gen == comingUpGen, tune == tuneGeneration else { return }
        // The station signs off after the ID: nothing is coming up.
        guard !nextIsOffAir, !info.showTitle.isEmpty else { return }
        let starts = info.startsAt.isEmpty ? Self.minuteText(ends) : info.startsAt
        comingUpShown = true
        let expiresIn = max(0, ends.timeIntervalSinceNow) + Self.comingUpExpirySlack
        comingUpExpiry = Task { [weak self] in
            try? await Task.sleep(nanoseconds: UInt64(expiresIn * 1_000_000_000))
            guard !Task.isCancelled, let self else { return }
            await self.expireComingUp(gen: gen)
        }
        await MainActor.run {
            PlayerState.shared.setComingUp(.init(showTitle: info.showTitle, startsAt: starts))
        }
    }

    /// The corner's own timer ran out. The run is kept, so a late slice
    /// of the same ID does not raise it again.
    private func expireComingUp(gen: Int) async {
        guard gen == comingUpGen, comingUpShown else { return }
        comingUpGen &+= 1
        comingUpShown = false
        comingUpExpiry = nil
        await MainActor.run { PlayerState.shared.setComingUp(nil) }
    }

    private func clearComingUp() async {
        comingUpGen &+= 1
        comingUpExpiry?.cancel()
        comingUpExpiry = nil
        comingUpRunStart = nil
        guard comingUpShown else { return }
        comingUpShown = false
        await MainActor.run { PlayerState.shared.setComingUp(nil) }
    }

    /// "8:00 PM" for the moment a gap ends, to the nearest minute.
    private static func minuteText(_ d: Date) -> String {
        let t = (d.timeIntervalSinceReferenceDate / 60).rounded() * 60
        let f = DateFormatter()
        f.dateFormat = "h:mm a"
        return f.string(from: Date(timeIntervalSinceReferenceDate: t))
    }

    // MARK: - Squeezed end credits (live channels)

    private func startSqueezeWatch(_ station: Station) async {
        await stopSqueezeWatch()
        squeezeStation = station
        guard station.squeezeCredits == true else { return }
        squeezeTask = Task { [weak self] in
            while !Task.isCancelled {
                try? await Task.sleep(nanoseconds: 500_000_000)
                guard !Task.isCancelled, let self else { return }
                await self.squeezeTick()
            }
        }
    }

    /// Stop watching and put the picture back to full frame — always,
    /// even if nothing looked squeezed (cheap; a tune must never land
    /// on a shrunken picture).
    private func stopSqueezeWatch() async {
        await clearComingUp()
        squeezeTask?.cancel()
        squeezeTask = nil
        squeezedIndex = nil
        await MainActor.run {
            VideoPlayer.shared.setSqueeze(0)
            PlayerState.shared.setSqueeze(nil)
        }
    }

    private func squeezeTick() async {
        let idx = currentQueueIndex
        guard idx >= 0, idx < queuedEntries.count else {
            if squeezedIndex != nil { await unsqueeze() }
            return
        }
        let e = queuedEntries[idx]
        let pos = await MainActor.run { VideoPlayer.shared.currentTimeSeconds() } ?? -1
        // A tune (or the next item) while reading the position.
        guard !Task.isCancelled, currentQueueIndex == idx, idx < queuedEntries.count else { return }
        var want = false
        // A commercial can carry it too (credits_at = its own start): the
        // first ad after an episode whose credits have talking in them,
        // or none (master credits_cut.squeeze_on_commercials).
        if let c = e.creditsAt {
            want = pos >= c - 0.25 && (e.endSeconds <= 0 || pos < e.endSeconds)
        }
        if want, squeezedIndex != idx {
            squeezedIndex = idx
            let info = await squeezeInfo(after: idx)
            // A channel change during the lookup cancels this watch (and
            // has already put the picture back): squeezing now would
            // shrink the next channel's picture.
            guard !Task.isCancelled, currentQueueIndex == idx, idx < queuedEntries.count else {
                if squeezedIndex == idx { squeezedIndex = nil }
                return
            }
            for k in 1...10 {
                guard !Task.isCancelled, currentQueueIndex == idx, idx < queuedEntries.count else {
                    if squeezedIndex == idx { await unsqueeze() }
                    return
                }
                await MainActor.run { VideoPlayer.shared.setSqueeze(Double(k) / 10) }
                try? await Task.sleep(nanoseconds: 40_000_000)
            }
            guard !Task.isCancelled, currentQueueIndex == idx, idx < queuedEntries.count else {
                if squeezedIndex == idx { await unsqueeze() }
                return
            }
            await MainActor.run { PlayerState.shared.setSqueeze(info) }
        } else if !want, squeezedIndex != nil {
            await unsqueeze()
        }
    }

    private func unsqueeze() async {
        squeezedIndex = nil
        await MainActor.run {
            PlayerState.shared.setSqueeze(nil)
            VideoPlayer.shared.setSqueeze(0)
        }
    }

    /// What's up next after queue entry `idx`: the next programme in
    /// the queue from a different file, else the station's next block;
    /// plus the LATER list after it. Mirrors the Linux tuner's
    /// _squeeze_next_info / _squeeze_lineup.
    private func squeezeInfo(after idx: Int) async -> PlayerState.Squeeze {
        await squeezeLookup(after: idx).info
    }

    /// squeezeInfo, plus whether what follows entry `idx` is the station
    /// going off the air (no programme queued after it and the next
    /// block is an off-air one). Off-air blocks are never announced: the
    /// next programme is the first block after them.
    private func squeezeLookup(after idx: Int) async -> (info: PlayerState.Squeeze, nextIsOffAir: Bool) {
        let station = squeezeStation
        guard idx >= 0, idx < queuedEntries.count else {
            return (PlayerState.Squeeze(
                showTitle: "", episodeLine: "", stillURL: nil, startsAt: "",
                networkName: station?.networkName ?? "", channelLogoURL: nil,
                channelNumber: station?.channelNumber ?? 0, later: []), false)
        }
        var info: ScheduleReader.ShowInfo? = nil
        var fallbackTitle = ""
        var startsAt = ""
        var nextIsBlock = false
        let here = queuedEntries[idx].planPath
        let upcoming: [ScheduleBlock] = station.flatMap {
            // far enough to read past a night's sign-off
            try? ScheduleReader.upcomingBlocks(station: $0.networkName, limit: 96)
        } ?? []
        let nextBlock = upcoming.first(where: { $0.liquidType != "LiquidOffAirBlock" })
        let blockInfo = nextBlock.flatMap(Self.entryId).flatMap {
            ScheduleReader.showInfo(forEntryId: $0)
        }
        var nextIsOffAir = false
        if let next = queuedEntries[(idx + 1)...].first(where: { $0.isShow && $0.planPath != here }) {
            info = ScheduleReader.showInfo(forPath: next.planPath)
            // The queue runs a block ahead: when that show is the next
            // block's, announce it with the block's time (and keep it
            // out of LATER), as when it comes from the schedule.
            if let i = info, let b = blockInfo, i.showTitle == b.showTitle,
               i.seasonNumber == b.seasonNumber, i.episodeNumber == b.episodeNumber,
               i.episodeTitle == b.episodeTitle {
                nextIsBlock = true
            }
        } else {
            nextIsOffAir = upcoming.first?.liquidType == "LiquidOffAirBlock"
            if let blk = nextBlock {
                nextIsBlock = true
                fallbackTitle = blk.title
                info = blockInfo
            }
        }
        if nextIsBlock, let blk = nextBlock {
            let f = DateFormatter()
            f.dateFormat = "h:mm a"
            startsAt = f.string(from: blk.startTime)
        }
        let line = info.map(Self.episodeLine) ?? ""
        let later = Self.laterList(upcoming, skipFirst: nextIsBlock)
        let logo = station?.channelLogo?.trimmingCharacters(in: .whitespaces) ?? ""
        let stillPath = info?.stillPath
        let (logoURL, stillURL): (URL?, URL?) = await MainActor.run {
            var lu: URL? = nil
            if !logo.isEmpty {
                if logo.hasPrefix("http://") || logo.hasPrefix("https://") {
                    lu = URL(string: logo)
                } else {
                    let master = (SettingsStore.shared.current.masterURL ?? "")
                        .trimmingCharacters(in: CharacterSet(charactersIn: "/ "))
                    if !master.isEmpty {
                        lu = URL(string: "\(master)\(logo.hasPrefix("/") ? "" : "/")\(logo)")
                    }
                }
            }
            return (lu, WatchProgress.stillCardURL(stillPath))
        }
        return (PlayerState.Squeeze(
            showTitle: info?.showTitle ?? fallbackTitle,
            episodeLine: line,
            stillURL: stillURL,
            startsAt: startsAt,
            networkName: station?.networkName ?? "",
            channelLogoURL: logoURL,
            channelNumber: station?.channelNumber ?? 0,
            later: later), nextIsOffAir)
    }

    /// A block's catalog entry id (content_json is a bare int, or a
    /// list whose first element is).
    private static func entryId(_ blk: ScheduleBlock) -> Int64? {
        let cj = blk.contentJson.trimmingCharacters(in: .whitespacesAndNewlines)
        if let id = Int64(cj) { return id }
        if let data = cj.data(using: .utf8),
           let arr = try? JSONSerialization.jsonObject(with: data) as? [Any],
           let first = arr.first as? NSNumber {
            return first.int64Value
        }
        return nil
    }

    /// The channel's LATER programmes after the one already announced
    /// as up next (skipFirst): off-air blocks skipped, everything else
    /// listed, a repeat included (2026-10-07: the panel should always
    /// show two entries). The next two, each time over show over
    /// episode (2026-10-06) — the Linux panel and the
    /// Live TV burn-in show the same (krevon/squeeze_info.py).
    private static func laterList(_ blocks: [ScheduleBlock],
                                  skipFirst: Bool) -> [PlayerState.Squeeze.LaterItem] {
        var out: [PlayerState.Squeeze.LaterItem] = []
        var skip = skipFirst
        let f = DateFormatter()
        f.dateFormat = "h:mm a"
        for blk in blocks where blk.liquidType != "LiquidOffAirBlock" {
            var name = blk.title
            var line = ""
            if let id = entryId(blk), let i = ScheduleReader.showInfo(forEntryId: id),
               !i.showTitle.isEmpty {
                name = i.showTitle
                line = episodeLine(i)
            }
            if skip {
                skip = false        // that one is the Up Next itself
                continue
            }
            out.append(.init(time: f.string(from: blk.startTime), title: name,
                             episodeLine: line))
            if out.count >= 2 { break }
        }
        return out
    }

    /// "S8 E9 — Mrs. California" (either half may be missing).
    private static func episodeLine(_ i: ScheduleReader.ShowInfo) -> String {
        let prefix = (i.seasonNumber > 0 && i.episodeNumber > 0)
            ? "S\(i.seasonNumber) E\(i.episodeNumber)" : ""
        let t = i.episodeTitle == i.showTitle ? "" : i.episodeTitle
        return [prefix, t].filter { !$0.isEmpty }.joined(separator: " — ")
    }

    // MARK: - Rolling prefetch

    /// Called on every VLC item-transition event. If playback has
    /// entered the last buffered block, fetch+append the next one so
    /// we stay one block ahead.
    func handleItemChanged(_ index: Int, stationName: String) async {
        currentQueueIndex = index
        await updateComingUp(index)
        if await reanchorAtBlockBoundaryIfNeeded(index, stationName: stationName) {
            return
        }
        await catchUpIfBehind(index)
        guard let last = loadedBlocks.last else { return }
        // Once playback is anywhere within (or past) the last block we
        // know about, kick off a prefetch for the block after it.
        if index >= last.firstEntryIndex {
            await prefetchNextBlockIfNeeded()
        }
    }

    /// Block-boundary check (2026-10-03). The rolling playlist is queued a
    /// block ahead and then plays like a tape, so two things went wrong
    /// with nothing to catch them until a channel flip:
    ///   * DRIFT — a file a few seconds shorter than its slot starts the
    ///     next item early; overnight a Mac player ran ~2 min ahead.
    ///   * A STALE BLOCK — a block queued before a sync (a regen, a
    ///     renamed file) plays its old plan; a file that's gone stutters
    ///     ("regen while airing", 2026-05-13).
    /// Entering a queued block, check it against the schedule:
    ///   * a different block there now, or a rewritten plan → re-load at
    ///     the current airtime (the path a channel flip takes);
    ///   * entered LATE by more than boundaryDriftTolerance → the same
    ///     re-load, which lands inside this block;
    ///   * entered EARLY → hold the first frame until its real start (a
    ///     re-load would land in the previous block and bounce back).
    /// The block a fresh load starts in is never checked, so a re-load
    /// can't loop. Returns true when it re-loaded.
    private func reanchorAtBlockBoundaryIfNeeded(_ index: Int,
                                                 stationName: String) async -> Bool {
        guard let pos = loadedBlocks.firstIndex(where: { $0.firstEntryIndex == index }),
              pos > 0 else { return false }
        let entered = loadedBlocks[pos]
        guard let channel = activeChannel,
              let station = try? StationsCatalog.station(forChannel: channel),
              station.networkName == stationName,
              station.hasSchedule,
              !isPlayingPPV()
        else { return false }
        // What does the schedule hold at THIS block's own start? (Asking
        // "what's on now" half a second early would name the previous
        // block.) Compared by start and plan, not row id: a regen
        // re-inserts every row, and an identical block is not a change.
        let drift = Date().timeIntervalSince(entered.startTime)
        guard let live = try? ScheduleReader.currentBlock(
                station: stationName,
                at: entered.startTime.addingTimeInterval(1))
        else { return false }
        let reason: String
        if live.startTime != entered.startTime {
            reason = "the schedule now has block \(live.id) there, not queued block \(entered.blockID)"
        } else if live.planJson != entered.planJson {
            reason = "block \(entered.blockID)'s plan changed since it was queued"
        } else if drift > Self.boundaryDriftTolerance {
            reason = String(format: "%.1fs behind its scheduled start", drift)
        } else if drift < -Self.boundaryDriftTolerance {
            // EARLY, and the queue is right: the files before this ran
            // short. Re-loading "what's on now" would land back in the
            // previous block's tail — past the end of the short file —
            // and bounce straight back here, over and over, until the
            // clock caught up. Hold the first frame until the block's
            // real start instead; the queue stays as it is.
            let wait = min(-drift, Self.boundaryHoldMax)
            NSLog("%@", String(format: "[Playback] block boundary on %@: %.1fs ahead of its scheduled start — holding %.1fs",
                               stationName, -drift, wait))
            let gen = await MainActor.run { () -> Int in
                VideoPlayer.shared.setPaused(true)
                return VideoPlayer.shared.currentGeneration
            }
            try? await Task.sleep(nanoseconds: UInt64(wait * 1_000_000_000))
            await MainActor.run {
                // A tune during the hold loaded something else (and
                // cleared the pause itself): leave it alone.
                if VideoPlayer.shared.currentGeneration == gen {
                    VideoPlayer.shared.setPaused(false)
                }
            }
            return false
        } else {
            return false
        }
        NSLog("%@", "[Playback] block boundary on \(stationName): \(reason) — re-anchoring to the schedule")
        loadedBlocks = []
        catchUpTask?.cancel()
        totalEntriesLoaded = 0
        await loadInitialBlock(for: station, continuing: true)
        return true
    }

    /// An entry that starts behind its scheduled start ends early by the
    /// lag (capped) — see catchUpThreshold. Ahead is left alone: the
    /// block boundary holds for that.
    private func catchUpIfBehind(_ index: Int) async {
        catchUpTask?.cancel()
        catchUpTask = nil
        // mpv reports the first entry of a load twice (loadBlock's own
        // callback, then playlist-pos) — the skip lasts until another
        // entry starts.
        if let skip = catchUpSkipIndex {
            if skip == index { return }
            catchUpSkipIndex = nil
        }
        guard let block = loadedBlocks.first(where: {
                  $0.firstEntryIndex <= index && index <= $0.lastEntryIndex }),
              index - block.firstEntryIndex < block.entryOffsets.count
        else { return }
        let rel = index - block.firstEntryIndex
        let length = block.entryLengths[rel]
        let lag = Date().timeIntervalSince(
            block.startTime.addingTimeInterval(block.entryOffsets[rel]))
        guard lag > Self.catchUpThreshold, length >= 2 else { return }
        let cut = min(lag, Self.catchUpMax, length * Self.catchUpShare)
        let gen = await MainActor.run { VideoPlayer.shared.currentGeneration }
        catchUpTask = Task {
            try? await Task.sleep(nanoseconds: UInt64((length - cut) * 1_000_000_000))
            guard !Task.isCancelled else { return }
            let ended = await MainActor.run {
                VideoPlayer.shared.endEntryEarly(index: index, generation: gen)
            }
            if ended && cut >= 1 {
                NSLog("%@", String(format: "[Playback] %.1fs behind the schedule — entry %d ended %.1fs early",
                                   lag, index, cut))
            }
        }
    }

    /// Fetch the next scheduled block (the one starting after the last
    /// loaded block's endTime) and append its entries to VideoPlayer's
    /// playlist. Deduped via prefetchInFlight so rapid item-change
    /// callbacks during a fast bumper sequence don't kick off N
    /// overlapping fetches.
    private func prefetchNextBlockIfNeeded() async {
        guard !prefetchInFlight else { return }
        guard let last = loadedBlocks.last else { return }
        guard let channel = activeChannel,
              let station = try? StationsCatalog.station(forChannel: channel),
              station.hasSchedule
        else { return }

        prefetchInFlight = true
        defer { prefetchInFlight = false }

        // Ask for the schedule item one second past the end of the last
        // loaded block. That lands us in the next block.
        let probeTime = last.endTime.addingTimeInterval(1)
        guard let next = try? ScheduleReader.currentItem(station: station.networkName, at: probeTime) else {
            NSLog("%@", "[Playback] prefetch: no next block past \(last.endTime) for \(station.networkName)")
            return
        }
        // Sanity: only append if it's actually a NEW block. Could happen
        // that the schedule is empty past this point and ScheduleReader
        // returned the same block by accident.
        guard next.block.id != last.blockID else {
            NSLog("[Playback] prefetch: schedule returned same block — nothing to prefetch")
            return
        }

        let plan: [PlanItem]
        do {
            plan = try next.block.decodedPlan()
        } catch {
            NSLog("%@", "[Playback] prefetch: could not decode plan for block \(next.block.id): \(error)")
            return
        }

        // For appended blocks, we always start at item 0 with no resume
        // offset (we're entering naturally from the previous block, not
        // jumping in mid-block).
        var entries: [PlaybackEntry] = []
        var skipped = 0
        for item in plan {
            if let pieces = stationIDEntries(for: item, stationName: station.networkName) {
                entries += pieces
                continue
            }
            guard let url = resolveURL(for: item.path) else {
                skipped += 1
                continue
            }
            entries.append(PlaybackEntry(
                url: url,
                startSeconds: item.skip,
                endSeconds: item.skip + item.duration,
                creditsAt: item.credits_at,
                planPath: item.path,
                isShow: item.content_type == "feature" || item.content_type == "carryover",
                audioLang: ScheduleReader.preferredAudioLang(forPath: item.path)
            ))
        }
        if skipped > 0 {
            NSLog("%@", "[Playback] prefetch: skipped \(skipped) unresolvable items in block \(next.block.id)")
        }
        guard !entries.isEmpty else {
            NSLog("%@", "[Playback] prefetch: block \(next.block.id) had no playable items")
            return
        }

        let firstIdx = totalEntriesLoaded
        let lastIdx = totalEntriesLoaded + entries.count - 1
        let (offsets, lengths) = Self.timing(entries)
        loadedBlocks.append(LoadedBlock(
            blockID: next.block.id,
            startTime: next.block.startTime,
            endTime: next.block.endTime,
            planJson: next.block.planJson,
            firstEntryIndex: firstIdx,
            lastEntryIndex: lastIdx,
            entryOffsets: offsets,
            entryLengths: lengths
        ))
        totalEntriesLoaded += entries.count
        queuedEntries += entries

        NSLog("%@", "[Playback] prefetched block \(next.block.id) (\(next.block.title)) — \(entries.count) entries appended, list now \(totalEntriesLoaded)")

        // Snapshot to a `let` before crossing the actor boundary into
        // MainActor — Swift 6 mode flags `var` captures in concurrently-
        // executing code as an error.
        let entriesToAppend = entries
        // Capture VideoPlayer's current generation BEFORE the await
        // hop so appendEntries can detect if a tune happened mid-flight.
        // Without this, a stale prefetch from the prior channel can
        // contaminate the new channel's queue.
        let gen = await MainActor.run { VideoPlayer.shared.currentGeneration }
        await MainActor.run {
            VideoPlayer.shared.appendEntries(entriesToAppend, forGeneration: gen)
        }
    }

    /// Fallback: if rolling prefetch fell behind (slow SMB, schedule
    /// gap, anything), VideoPlayer fires onListEnd. We do a fresh
    /// loadInitialBlock to recover. This should be RARE in practice —
    /// successful prefetch keeps the list growing.
    func handleListEnd(stationName: String) async {
        // Snapshot the playback generation BEFORE any await hops. If the
        // user tunes (even back to the same station) while we're awaiting
        // station lookup or initial-block load, the generation bumps and
        // we bail — otherwise this stale list-end recovery would clobber
        // the freshly tuned channel's queue. Mirrors the appendEntries
        // gen-check pattern over in prefetchNextBlockIfNeeded.
        let entryGen = await MainActor.run { VideoPlayer.shared.currentGeneration }

        guard let channel = activeChannel,
              let station = try? StationsCatalog.station(forChannel: channel),
              station.networkName == stationName
        else {
            NSLog("%@", "[Playback] list-end for stale station \(stationName) — ignoring")
            return
        }

        // Generation could have changed during the StationsCatalog
        // lookup (cheap but not free; on cold cache it touches disk).
        let currentGen = await MainActor.run { VideoPlayer.shared.currentGeneration }
        guard currentGen == entryGen else {
            NSLog("%@", "[Playback] list-end for \(stationName) — gen bumped \(entryGen)→\(currentGen) during lookup; ignoring")
            return
        }

        NSLog("%@", "[Playback] list ended for \(stationName) (prefetch fell behind?) — reloading from scratch")
        // mpv is idle: whatever the corner announced is no longer on.
        await clearComingUp()
        loadedBlocks = []
        catchUpTask?.cancel()
        totalEntriesLoaded = 0
        await loadInitialBlock(for: station)

        // One more check before scheduling prefetch — loadInitialBlock
        // is async (network + disk). If a tune happened during it,
        // VideoPlayer.appendEntries inside loadInitialBlock will have
        // already been gen-rejected, so the real harm is the wasted
        // prefetch we'd kick off here. Skip it.
        let postLoadGen = await MainActor.run { VideoPlayer.shared.currentGeneration }
        guard postLoadGen == entryGen else {
            NSLog("%@", "[Playback] list-end for \(stationName) — gen bumped \(entryGen)→\(postLoadGen) during reload; skipping prefetch")
            return
        }
        Task { await self.prefetchNextBlockIfNeeded() }
    }

    // MARK: - Helpers

    /// Build PlaybackEntry array from a plan + figure out which entry
    /// index corresponds to the item we should start at. Filtering out
    /// unresolvable items shifts indices, so we can't just use the
    /// original plan index.
    private func buildEntriesAndFirstIndex(
        from plan: [PlanItem],
        currentItem: PlanItem,
        stationName: String,
        offsetIntoItem: Double
    ) -> (entries: [PlaybackEntry], firstIndex: Int, idResume: Double?) {
        var entries: [PlaybackEntry] = []
        var firstIndex = 0
        var skipped: [UnresolvableItem] = []
        var foundFirst = false
        var idResume: Double? = nil

        for item in plan {
            if let pieces = stationIDEntries(for: item, stationName: stationName) {
                // Tuned in part-way through the gap: start in the slice
                // that is on now, at the right point of the loop.
                if !foundFirst, item == currentItem {
                    let k = min(pieces.count - 1,
                                max(0, Int(offsetIntoItem / Screens.idSeconds)))
                    firstIndex = entries.count + k
                    idResume = max(0, offsetIntoItem - Double(k) * Screens.idSeconds)
                    foundFirst = true
                }
                entries += pieces
                continue
            }
            guard let url = resolveURL(for: item.path) else {
                skipped.append(.init(path: item.path, reason: "missing mapping or file"))
                continue
            }
            // The first time we hit the currentItem (or any item past
            // it), record this as our entry point. firstIndex is the
            // POST-FILTER index in `entries`.
            if !foundFirst, item == currentItem {
                firstIndex = entries.count
                foundFirst = true
            }
            entries.append(PlaybackEntry(
                url: url,
                startSeconds: item.skip,
                endSeconds: item.skip + item.duration,
                creditsAt: item.credits_at,
                planPath: item.path,
                isShow: item.content_type == "feature" || item.content_type == "carryover",
                audioLang: ScheduleReader.preferredAudioLang(forPath: item.path)
            ))
        }

        if !skipped.isEmpty {
            NSLog("%@", "[Playback] skipped \(skipped.count) unresolvable items: \(skipped.map { $0.path }.joined(separator: ", "))")
        }
        return (entries, firstIndex, idResume)
    }

    /// The shipped black filler that pads a short slot becomes the
    /// channel's Station ID (release review 2026-11-28): the looping
    /// clip queued in slices that add up to exactly the gap, so a 3 s
    /// and a 77 s gap both end on time. nil when the item is not that
    /// filler or the master has not rendered this channel's ID yet.
    /// Schedules are untouched — the swap happens here, at play time.
    private func stationIDEntries(for item: PlanItem, stationName: String) -> [PlaybackEntry]? {
        guard Screens.isGapFiller(item.path),
              let clip = Screens.existing(stationName, .id) else { return nil }
        let pieces = Screens.idPieces(duration: item.duration)
        guard !pieces.isEmpty else { return nil }
        return pieces.map {
            PlaybackEntry(url: clip, startSeconds: $0.0, endSeconds: $0.1, planPath: item.path,
                          isStationID: true)
        }
    }

    /// Resolve a master-relative path to a local URL the player can
    /// handle. Returns nil ONLY if no playable substitute exists.
    ///
    /// We used to also filter on file extension here (rejecting non-
    /// mp4/mov/m4v during the AVPlayer attempt). Removed once we
    /// pivoted to libmpv — mpv plays everything ffmpeg knows, so the
    /// only failure mode is missing-file, which we still substitute
    /// with the fallback to keep the schedule slot occupied.
    private func resolveURL(for masterPath: String) -> URL? {
        let url: URL
        do {
            url = try Storage.resolveContentPath(masterPath)
        } catch {
            NSLog("%@", "[Playback] resolve failed for \(masterPath): \(error)")
            return Self.fallbackURL()  // missing-mapping → fallback if available
        }

        // HTTP-mode URLs can't be checked with FileManager — they're
        // not local. Trust the URL and let mpv error if the master 404s
        // (it'll log via mpv's normal event stream + we'll see it via
        // end-file). Krevon Master-Direct Streaming, Phase 2.
        if url.scheme == "http" || url.scheme == "https" {
            return url
        }
        guard FileManager.default.fileExists(atPath: url.path) else {
            NSLog("%@", "[Playback] file missing: \(url.path) — substituting fallback")
            return Self.fallbackURL()
        }
        return url
    }

    /// Where to point at when the scheduled file can't be played.
    /// Resolution order:
    ///   1. user-provided runtime/technical_difficulties.mp4
    ///   2. synced runtime/off_air_pattern.mp4 (always available
    ///      after first sync from master)
    ///   3. nil (caller should drop the item from the queue)
    /// HTTP-mode track resolution. Queries master's
    /// /library/entries/by-tag/<tag>, filters to entries matching the
    /// requested category + extension, and constructs /media/stream/
    /// URLs from each entry's `path` (already in canonical
    /// "media/<root>/..." form). Auth header attached automatically
    /// by mpv's http-header-fields option (set at init).
    /// Krevon Master-Direct Streaming, Phase 2 (2026-04-26).
    /// Used by the music channel loader.
    /// Returned per-track from fetchTracksHTTP — primary playback URL
    /// plus optional cover-art URL for music (master's runtime/music_art
    /// path, surfaced as image_url on each library entry).
    struct HTTPTrack {
        let url: URL
        let coverArtURL: URL?
    }

    static func fetchTracksHTTP(forTag tag: String,
                                category: String,
                                allowedExts: Set<String>,
                                settings: Settings) async -> [HTTPTrack] {
        guard let masterURL = settings.masterURL,
              let baseURL = URL(string: masterURL),
              !tag.isEmpty else {
            return []
        }
        let endpoint = baseURL.appendingPathComponent("library/entries/by-tag")
            .appendingPathComponent(tag)
        do {
            // Explicit short timeout: a hung master must not stall the
            // tune path for the URLSession default (60s+).
            var treq = URLRequest(url: endpoint)
            treq.timeoutInterval = 8
            let (data, response) = try await URLSession.shared.masterData(for: treq)
            guard let http = response as? HTTPURLResponse, 200..<300 ~= http.statusCode else {
                NSLog("%@", "[Playback] HTTP track fetch: unexpected status from \(endpoint)")
                return []
            }
            struct Resp: Decodable {
                struct Entry: Decodable {
                    let path: String
                    let category: String?
                    let image_url: String?
                }
                let entries: [Entry]
            }
            let decoded = try JSONDecoder().decode(Resp.self, from: data)
            let tracks: [HTTPTrack] = decoded.entries.compactMap { entry in
                guard entry.category == category else { return nil }
                let ext = (entry.path as NSString).pathExtension.lowercased()
                guard allowedExts.contains(ext) else { return nil }
                let segs = entry.path.split(separator: "/", omittingEmptySubsequences: true).map { seg -> String in
                    String(seg).addingPercentEncoding(withAllowedCharacters: .urlPathAllowed) ?? String(seg)
                }
                guard let trackURL = URL(string: masterURL + "/media/stream/" + segs.joined(separator: "/")) else {
                    return nil
                }
                // image_url is master-relative (e.g.
                // "/runtime/music_art/<sha>.jpg") — concatenate with
                // masterURL. Some entries have no image_url; that's
                // fine, mpv falls back to embedded picture when present.
                var coverURL: URL? = nil
                if let img = entry.image_url, !img.isEmpty {
                    let prefix = img.hasPrefix("/") ? "" : "/"
                    coverURL = URL(string: masterURL + prefix + img)
                }
                return HTTPTrack(url: trackURL, coverArtURL: coverURL)
            }
            return tracks
        } catch {
            NSLog("%@", "[Playback] HTTP track fetch failed for tag '\(tag)' category '\(category)': \(error)")
            return []
        }
    }

    static func fallbackURL() -> URL? {
        let techDiff = Storage.runtimeDir.appendingPathComponent("technical_difficulties.mp4")
        if FileManager.default.fileExists(atPath: techDiff.path) {
            return techDiff
        }
        let offAir = Storage.runtimeDir.appendingPathComponent("off_air_pattern.mp4")
        if FileManager.default.fileExists(atPath: offAir.path) {
            return offAir
        }
        return nil
    }

    /// Render an off-air block as: sign-off cinematic played once,
    /// then the off-air pattern looped until tune-away. Mac parity for
    /// the Linux player's `_tune_offair_fallback`. Called from
    /// `loadInitialBlock` when the tune-in lands on a block with an
    /// empty plan (every `event=signoff` / `event=offair` cell plus
    /// gap-emitted offair blocks).
    ///
    /// Resolution order for the media:
    ///   1. the channel's own Goodnight / Off-air the master rendered
    ///      (runtime/screens/<slug>.goodnight.mp4 / .offair.mp4) — they
    ///      say when the channel is back and what is on first (release
    ///      review 2026-11-28). The master renders none for a station
    ///      that names its own sign_off_video / off_air_video.
    ///   2. `runtime/signoff.mp4` / `runtime/off_air_pattern.mp4` —
    ///      the generic versions, synced to every install.
    ///
    /// If neither file is present (operator removed both from
    /// runtime and didn't set overrides), the player goes idle as
    /// before so we don't pretend to handle an explicitly-black
    /// channel.
    private func playOffAirFallback(for station: Station) async {
        // The off-air loop unhooks the item callbacks, so nothing else
        // would ever take a "Coming up next" corner down.
        await clearComingUp()
        let fm = FileManager.default

        // Generated screen, then the station's own file, then the
        // generic one (krevon/screens.py resolve, as on Linux).
        func pick(_ kind: Screens.Kind, own: String?, generic: String) -> URL? {
            if let gen = Screens.existing(station.networkName, kind) { return gen }
            if let mine = Screens.stationFile(own, generic: "runtime/" + generic) { return mine }
            let url = Storage.runtimeDir.appendingPathComponent(generic)
            return fm.fileExists(atPath: url.path) ? url : nil
        }
        let signOffURL = pick(.goodnight, own: station.signOffVideo, generic: "signoff.mp4")
        let offAirURL = pick(.offair, own: station.offAirVideo, generic: "off_air_pattern.mp4")

        guard signOffURL != nil || offAirURL != nil else {
            NSLog("%@", "[Playback] off-air fallback for \(station.networkName): " +
                  "neither runtime/signoff.mp4 nor runtime/off_air_pattern.mp4 " +
                  "present — idling")
            await MainActor.run { VideoPlayer.shared.stop() }
            return
        }

        NSLog("%@", "[Playback] off-air fallback for \(station.networkName): " +
              "signOff=\(signOffURL?.path ?? "(none)") " +
              "offAir=\(offAirURL?.path ?? "(none)")")

        let generation = await MainActor.run { () -> Int in
            VideoPlayer.shared.playOffAirSequence(
                signOffURL: signOffURL,
                offAirURL: offAirURL,
            )
            return VideoPlayer.shared.currentGeneration
        }
        watchOffAir(for: station, generation: generation)
    }

    /// Ends the off-air screen when a programme is on again: asks the
    /// schedule just after the off-air block ends and at least every
    /// minute (OffAirWatch in PlaybackRules.swift says when and why).
    /// Stops on any tune: the channel or the player's generation changes.
    private func watchOffAir(for station: Station, generation: Int) {
        offAirWatchTask?.cancel()
        let channel = activeChannel
        let name = station.networkName
        offAirWatchTask = Task { [weak self] in
            while !Task.isCancelled {
                let block = (try? ScheduleReader.currentBlock(station: name)) ?? nil
                let wait = OffAirWatch.delay(blockEnd: block?.endTime, now: Date())
                try? await Task.sleep(nanoseconds: UInt64(wait * 1_000_000_000))
                guard !Task.isCancelled, let self else { return }
                let showing = await self.offAirStillShowing(channel: channel, generation: generation)
                let on = ((try? ScheduleReader.currentItem(station: name)) ?? nil) != nil
                switch OffAirWatch.step(stillShowing: showing, programmeOn: on) {
                case .stop:
                    return
                case .loadProgramme:
                    NSLog("%@", "[Playback] \(name): a programme is on now (was off air / idle) — loading it")
                    await self.reloadAfterOffAir(station, generation: generation)
                    return
                case .keepWaiting:
                    continue
                }
            }
        }
    }

    /// True while the off-air sequence started at `generation` is still
    /// what this channel shows.
    private func offAirStillShowing(channel: Int?, generation: Int) async -> Bool {
        guard activeChannel == channel else { return false }
        let now = await MainActor.run { VideoPlayer.shared.currentGeneration }
        return now == generation && activeChannel == channel
    }

    private func reloadAfterOffAir(_ station: Station, generation: Int) async {
        guard await offAirStillShowing(channel: activeChannel, generation: generation) else { return }
        loadedBlocks = []
        catchUpTask?.cancel()
        totalEntriesLoaded = 0
        await loadInitialBlock(for: station)
        Task { await self.prefetchNextBlockIfNeeded() }
    }
}

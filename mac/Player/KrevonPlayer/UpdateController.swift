//
//  UpdateController.swift
//  KrevonPlayer
//
//  Sparkle integration with a CUSTOM SPUUserDriver (M4b).
//
//  The whole on-TV-settings project exists to need zero keyboard/
//  mouse. Sparkle's STANDARD user driver shows AppKit dialogs
//  ("A new version is available… Install Update") that are not
//  d-pad navigable — they need a mouse, which defeats the entire
//  point. So we drive Sparkle ourselves: every step
//  (found / download progress / ready / install / relaunch) routes
//  into @Observable state that the Software Update settings section
//  renders, and the install confirmation is a focusable row the
//  remote's OK button triggers.
//
//  Updates are a plain Sparkle application update: release.sh zips
//  the notarized, stapled KrevonPlayer.app (KrevonPlayer-<v>.zip, no
//  sparkle:installationType) and Sparkle swaps the bundle in place —
//  no Installer, no admin prompt. The .pkg is only the one-time
//  bootstrap installer; its postinstall hands the bundle to the login
//  user so later updates are silent. No postinstall runs on update.
//
//  Feed URL is per-player-dynamic (derived from the configured
//  masterURL via SPUUpdaterDelegate). Updates come only from this
//  TV's own server, which relays them from Krevon's release site or
//  offers its owner's own builds, and gives them only to paired TVs:
//  Sparkle's requests carry the pairing token (decision 2026-11-28,
//  see feedURLString). Cadence: SUEnableAutomaticChecks
//  + daily interval + SUAutomaticallyUpdate=NO → daily background
//  check with an on-screen offer; the section also drives explicit
//  checks. At night (3–5 AM, the Mac's clock) the controller checks by
//  itself and installs what it finds without asking, then Krevon
//  relaunches — unless installUpdatesAtNight is off (2026-11-30: "we
//  should probably make mac install on its own at night"). CFBundleVersion is monotonic per release (release.sh)
//  so Sparkle's version comparison is meaningful.
//

import Foundation
import Sparkle

@Observable
@MainActor
final class UpdateController: NSObject {
    static let shared = UpdateController()

    // Surfaced in the Software Update settings section.
    private(set) var lastStatus: String = "Not checked this session"
    private(set) var checking: Bool = false
    private(set) var downloadProgress: Double = 0       // 0…1
    /// Non-nil when an update is waiting for the user to confirm
    /// install. The section shows a focusable "Install <version>"
    /// row whose OK calls confirmInstall().
    private(set) var pendingUpdateVersion: String?

    private var updater: SPUUpdater?
    private let driver = KrevonUpdaterDriver()

    /// The night install: a timer looks at the clock every 15 minutes;
    /// between 3 and 5 AM, once a night, it checks and installs.
    private var nightTimer: Timer?
    private var nightDone: Date?
    /// True while a night session runs: an offer it finds is installed
    /// at once, without the popup.
    private var nightSession = false
    static let nightHours = 3..<5

    // Stored Sparkle reply blocks (invoked from the section's rows).
    // Non-nil exactly while an offer is waiting for an answer; Sparkle
    // keeps its session open until this is called.
    fileprivate var updateChoiceReply: ((SPUUserUpdateChoice) -> Void)?
    /// The version that offer is for, kept beside the reply so the
    /// offer can be put back on screen without asking Sparkle again.
    private var offeredVersion: String?
    /// True while `lastStatus` describes something still under way
    /// ("Checking…", "Downloading… 40%"). A session that ends without
    /// a result of its own replaces such a status instead of leaving
    /// it on screen for good.
    private var statusInProgress = false

    private override init() {
        super.init()
        driver.owner = self
    }

    nonisolated func start() {
        Task { @MainActor in self._start() }
    }

    private func _start() {
        guard updater == nil else { return }
        let u = SPUUpdater(hostBundle: .main,
                           applicationBundle: .main,
                           userDriver: driver,
                           delegate: self)
        do {
            try u.start()
            updater = u
        } catch {
            lastStatus = "Updater failed to start: \(error.localizedDescription)"
        }
        let timer = Timer(timeInterval: 15 * 60, repeats: true) { _ in
            Task { @MainActor in UpdateController.shared.nightTick(Date()) }
        }
        RunLoop.main.add(timer, forMode: .common)
        nightTimer = timer
    }

    /// Between 3 and 5 AM, once a night: install what the server offers.
    /// An offer already waiting (from the daily check) is taken; else a
    /// check runs and what it finds is installed without the popup.
    func nightTick(_ now: Date) {
        guard SettingsStore.shared.current.installUpdatesAtNight, let updater else { return }
        let cal = Calendar.current
        guard Self.nightHours.contains(cal.component(.hour, from: now)) else { return }
        if let done = nightDone, cal.isDate(done, inSameDayAs: now) { return }
        if updateChoiceReply != nil {
            nightDone = now
            NSLog("%@", "[Update] night: installing the waiting update")
            confirmInstall()
            return
        }
        // Not now (the daily check running, say): the next tick tries
        // again. The night counted as done before this, so one busy
        // moment at 3 AM skipped the night's install (review 2026-12-04).
        guard updater.canCheckForUpdates, !updater.sessionInProgress else { return }
        nightDone = now
        NSLog("%@", "[Update] night: checking for an update to install")
        nightSession = true
        updater.checkForUpdatesInBackground()
    }

    /// "Check for updates" was pressed.
    ///
    /// 2026-11-28: on a TV the owner pressed Check several times; the
    /// offer was wiped and the row said Checking… until the app was
    /// restarted. This used to reset the state and call Sparkle on
    /// every press, but Sparkle starts nothing while a session is
    /// open — so the reset state had nothing coming to replace it and
    /// the offer's reply was never answered. Now a press only starts a
    /// check when Sparkle will really run one; otherwise what is
    /// already on screen stays:
    ///
    ///   * an offer is waiting       → show that offer again
    ///   * downloading / installing  → nothing; the progress stays
    ///   * Sparkle is otherwise busy → nothing (a check is already
    ///     running, or the last session is still closing)
    func checkForUpdates() {
        guard let updater else { lastStatus = "Updater not started"; return }
        if reshowPendingOffer() { return }
        if installing && updater.sessionInProgress { return }
        // `canCheckForUpdates` alone is not enough: because this
        // driver implements showUpdateInFocus, Sparkle reports true
        // for the whole time an update is on screen or a user check is
        // running. `sessionInProgress` is the one that says a call to
        // checkForUpdates() would start nothing.
        guard updater.canCheckForUpdates, !updater.sessionInProgress else { return }
        checking = true
        downloadProgress = 0
        pendingUpdateVersion = nil
        setInProgress("Checking…")
        updater.checkForUpdates()
    }

    /// Called by the Software Update section when the user presses OK
    /// on the "Install <version>" row — answers Sparkle's
    /// update-found prompt with .install. Subsequent ready-to-relaunch
    /// is auto-confirmed by the driver (the user already consented).
    func confirmInstall() {
        guard let reply = updateChoiceReply else { return }
        updateChoiceReply = nil
        offeredVersion = nil
        // Set here, not only by the popup: an install confirmed from
        // the Settings row must also keep the popup from coming back
        // over the picture while it downloads.
        installing = true
        downloadProgress = 0
        setInProgress("Downloading…")
        reply(.install)
    }

    func skipPending() {
        guard let reply = updateChoiceReply else { return }
        updateChoiceReply = nil
        offeredVersion = nil
        pendingUpdateVersion = nil
        popupShown = false
        checking = false
        setResult("Update skipped")
        reply(.dismiss)
    }

    var currentVersion: String {
        Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "?"
    }

    // ---- On-screen "Update available" popup state ------------------
    // Stored here (not in the extension below — Swift forbids stored
    // properties in extensions). Behaviour/methods live in the
    // popup extension. @Observable picks these up for SwiftUI.
    /// True while the popup should be on screen.
    var popupShown: Bool = false
    /// Which button is highlighted (true = Install, false = Cancel).
    var popupInstallFocused: Bool = true
    /// Install was confirmed and Sparkle is downloading / extracting /
    /// installing. Hides the popup's buttons, and makes a repeated
    /// "Check for updates" leave the progress alone. Cleared when the
    /// session ends (it used to stay set after a failed download, so
    /// the popup never came back until the app was started again).
    private var installing = false
}

extension UpdateController: SPUUpdaterDelegate {
    nonisolated func feedURLString(for updater: SPUUpdater) -> String? {
        // SettingsStore is a simple synchronized read; safe off-main.
        guard let master = SettingsStore.shared.current.masterURL,
              !master.isEmpty else {
            Self.setHeaders(nil, on: updater)
            return nil
        }
        let trimmed = master.hasSuffix("/") ? String(master.dropLast()) : master
        let feed = "\(trimmed)/updates/\(Self.feedName)"
        // The server hands updates only to its paired TVs (decision
        // 2026-11-28), so Sparkle's requests carry this TV's pairing
        // token. Sparkle asks for the feed URL at the start of every
        // check — scheduled or pressed — and reads `httpHeaders` right
        // after (SPUUpdater.m, Sparkle 2.9.1), so setting them here
        // means each check uses the token as it is at that moment:
        // a new pairing, an unpairing or a changed server all take
        // effect on the next check without a restart.
        Self.setHeaders(Self.sparkleHeaders(feedURL: URL(string: feed)), on: updater)
        return feed
    }

    /// Which feed this build reads (2026-12-02: the player ships as an
    /// Apple silicon and an Intel download). The Apple silicon build keeps
    /// appcast.xml, the feed every universal build before the split read,
    /// so those installs move onto it; its items say they need arm64, so
    /// an Intel Mac on an old universal build never installs one. The
    /// Intel build reads its own.
    nonisolated static var feedName: String {
        #if arch(x86_64)
        return "appcast-intel.xml"
        #else
        return "appcast.xml"
        #endif
    }

    /// SPUUpdater is main-thread only, and Sparkle calls its delegate
    /// there; the check keeps a surprise off-main call from touching it.
    nonisolated private static func setHeaders(_ headers: [String: String]?,
                                               on updater: SPUUpdater) {
        guard Thread.isMainThread else {
            NSLog("[Update] feed URL asked off the main thread; headers left as they were")
            return
        }
        MainActor.assumeIsolated { updater.httpHeaders = headers }
    }

    /// The headers Sparkle sends with the feed request and the
    /// download: the pairing token, decided by the same rule as every
    /// other request to the server (`MasterPairing.token(for:)` —
    /// only to the configured server, only when paired with it). The
    /// feed's download addresses are relative to the feed, so the
    /// token goes to that server and nowhere else; nil when unpaired.
    nonisolated static func sparkleHeaders(feedURL: URL?) -> [String: String]? {
        guard let token = MasterPairing.token(for: feedURL) else { return nil }
        return [MasterPairing.tokenHeader: token]
    }

    /// Sparkle's own "this session is over", sent for every check —
    /// including the daily background one, which ends without a
    /// single user-driver call when it finds nothing or fails. The
    /// last word on clearing `checking` and a leftover reply.
    nonisolated func updater(_ updater: SPUUpdater,
                             didFinishUpdateCycleFor updateCheck: SPUUpdateCheck,
                             error: (any Error)?) {
        if Thread.isMainThread {
            MainActor.assumeIsolated { self.sessionEnded() }
        } else {
            Task { @MainActor in self.sessionEnded() }
        }
    }
}

// MARK: - Custom user driver (no AppKit dialogs)

/// All SPUUserDriver callbacks arrive on the main queue (Sparkle
/// contract). Each step is translated into observable state / stored
/// replies the TV UI drives — applied right there in the callback,
/// in the order Sparkle sends them, so a late hop can never write an
/// old step's status over a newer one.
private final class KrevonUpdaterDriver: NSObject, SPUUserDriver {
    weak var owner: UpdateController?

    private func onOwner(_ body: @escaping @MainActor (UpdateController) -> Void) {
        if Thread.isMainThread {
            MainActor.assumeIsolated {
                if let owner { body(owner) }
            }
        } else {
            // Not expected (see above); kept so a surprise is a late
            // update rather than a crash.
            Task { @MainActor in
                if let owner = self.owner { body(owner) }
            }
        }
    }

    func show(_ request: SPUUpdatePermissionRequest,
              reply: @escaping (SUUpdatePermissionResponse) -> Void) {
        // We already declare cadence via Info.plist; allow automatic
        // checks, never send a system profile.
        reply(SUUpdatePermissionResponse(automaticUpdateChecks: true,
                                         sendSystemProfile: false))
    }

    func showUserInitiatedUpdateCheck(cancellation: @escaping () -> Void) {
        onOwner { $0.setChecking() }
    }

    func showUpdateFound(with appcastItem: SUAppcastItem,
                         state: SPUUserUpdateState,
                         reply: @escaping (SPUUserUpdateChoice) -> Void) {
        let v = appcastItem.displayVersionString
        onOwner { $0.presentPending(version: v, reply: reply) }
    }

    func showUpdateReleaseNotes(with downloadData: SPUDownloadData) {}
    func showUpdateReleaseNotesFailedToDownloadWithError(_ error: Error) {}

    func showUpdateNotFoundWithError(_ error: Error,
                                     acknowledgement: @escaping () -> Void) {
        onOwner { $0.sessionEnded("Up to date (\($0.currentVersion))") }
        acknowledgement()
    }

    func showUpdaterError(_ error: Error,
                          acknowledgement: @escaping () -> Void) {
        let text = Self.isSignatureError(error)
            ? "Your Krevon server needs updating before this TV can update"
            : "Update error: \(error.localizedDescription)"
        onOwner { $0.sessionEnded(text) }
        acknowledgement()
    }

    /// Sparkle refused the download's signature ("The update is
    /// improperly signed…"). The packages come from the household's own
    /// server, so this means the server still offers ones signed for an
    /// older release: updating the server fixes it, nothing on the TV.
    static func isSignatureError(_ error: Error) -> Bool {
        // SUErrors.h: SUInsufficientSigningError 2, SUSignatureError
        // 3001, SUValidationError 3002.
        let signatureCodes: Set<Int> = [2, 3001, 3002]
        var e: NSError? = error as NSError
        var depth = 0
        while let cur = e, depth < 4 {
            if cur.domain == SUSparkleErrorDomain, signatureCodes.contains(cur.code) { return true }
            let text = cur.localizedDescription.lowercased()
            if text.contains("improperly signed") || text.contains("signature") { return true }
            e = cur.userInfo[NSUnderlyingErrorKey] as? NSError
            depth += 1
        }
        return false
    }

    func showDownloadInitiated(cancellation: @escaping () -> Void) {
        onOwner { $0.setWorking("Downloading…") }
    }

    private var expectedLength: UInt64 = 0
    private var receivedLength: UInt64 = 0

    func showDownloadDidReceiveExpectedContentLength(_ expectedContentLength: UInt64) {
        expectedLength = expectedContentLength
        receivedLength = 0
    }

    func showDownloadDidReceiveData(ofLength length: UInt64) {
        receivedLength += length
        let frac = expectedLength > 0
            ? Double(receivedLength) / Double(expectedLength) : 0
        onOwner { $0.setProgress(frac) }
    }

    func showDownloadDidStartExtractingUpdate() {
        onOwner { $0.setWorking("Extracting…") }
    }

    func showExtractionReceivedProgress(_ progress: Double) {
        onOwner { $0.setProgress(progress) }
    }

    func showReady(toInstallAndRelaunch reply: @escaping (SPUUserUpdateChoice) -> Void) {
        // The user already chose to install at the found step; on a
        // TV box, relaunching is expected. Auto-confirm.
        onOwner { $0.setWorking("Installing…") }
        reply(.install)
    }

    func showInstallingUpdate(withApplicationTerminated applicationTerminated: Bool,
                              retryTerminatingApplication: @escaping () -> Void) {
        onOwner { $0.setWorking("Installing…") }
    }

    func showUpdateInstalledAndRelaunched(_ relaunched: Bool,
                                          acknowledgement: @escaping () -> Void) {
        onOwner { $0.sessionEnded("Update installed") }
        acknowledgement()
    }

    /// Sparkle is closing the session (after "not found", an error, a
    /// dismissed offer, a cancelled install…). Whatever result was
    /// already put up stays; only unfinished state is cleared.
    func dismissUpdateInstallation() {
        onOwner { $0.sessionEnded() }
    }

    /// Sparkle's answer to checkForUpdates() while an update is
    /// already on screen: it starts nothing and asks for what is
    /// showing to be brought forward.
    func showUpdateInFocus() {
        onOwner { $0.reshowPendingOffer() }
    }
}

// MARK: - MainActor state mutators used by the driver

extension UpdateController {
    /// A status for something still under way.
    private func setInProgress(_ s: String) {
        lastStatus = s
        statusInProgress = true
    }

    /// A status that is the outcome of a session; it stays.
    private func setResult(_ s: String) {
        lastStatus = s
        statusInProgress = false
    }

    fileprivate func setChecking() {
        checking = true
        setInProgress("Checking…")
    }

    /// Download / extract / install step after the offer was accepted.
    fileprivate func setWorking(_ s: String) {
        checking = false
        installing = true
        setInProgress(s)
    }

    fileprivate func setProgress(_ p: Double) {
        downloadProgress = max(0, min(1, p))
        setInProgress("Downloading… \(Int(downloadProgress * 100))%")
    }

    fileprivate func presentPending(version: String,
                                    reply: @escaping (SPUUserUpdateChoice) -> Void) {
        checking = false
        installing = false
        downloadProgress = 0
        updateChoiceReply = reply
        offeredVersion = version
        if nightSession {
            // Found by the night check: install without asking.
            nightSession = false
            NSLog("%@", "[Update] night: installing \(version)")
            confirmInstall()
            return
        }
        showOffer(version)
    }

    /// The one place the "update available" offer is put on screen:
    /// the Install / Not now rows in Settings, and the popup over the
    /// picture when Settings is closed.
    private func showOffer(_ version: String) {
        pendingUpdateVersion = version
        popupInstallFocused = true     // default highlight = Install
        popupShown = true              // (re)arm the on-screen popup
        setInProgress("Update available: \(version) — press OK to install")
    }

    /// Put a waiting offer back on screen exactly as it first
    /// appeared. False when no offer is waiting.
    @discardableResult
    fileprivate func reshowPendingOffer() -> Bool {
        guard updateChoiceReply != nil else { return false }
        checking = false
        showOffer(offeredVersion ?? pendingUpdateVersion ?? "")
        return true
    }

    /// The Sparkle session is over. Reached from every ending — not
    /// found, error, dismissed, installed, dismissUpdateInstallation,
    /// and Sparkle's own end-of-cycle notice — and safe to reach more
    /// than once. Clears everything that only means something while a
    /// session is open, so the next "Check for updates" starts clean.
    /// `result` is what to leave in the status row; without one, a
    /// result that is already there stays and a leftover "Checking…" /
    /// "Downloading…" is replaced.
    fileprivate func sessionEnded(_ result: String? = nil) {
        let wasInstalling = installing
        nightSession = false           // a night check that found nothing ends here
        checking = false
        installing = false
        downloadProgress = 0
        pendingUpdateVersion = nil
        popupShown = false
        // A reply still held here belongs to the session that just
        // closed; calling it now would do nothing useful.
        updateChoiceReply = nil
        offeredVersion = nil
        if let result {
            setResult(result)
        } else if statusInProgress {
            setResult(wasInstalling ? "Update was not installed"
                                    : "Update check ended")
        }
    }

    // ---- On-screen "Update available" popup (remote-driven) --------
    //
    // The scheduled (daily) Sparkle check calls presentPending() even
    // when nobody has the Settings overlay open. Surface it as a
    // proactive popup over live TV with Install / Cancel, navigable
    // by the remote d-pad (← → toggles, OK activates, Back cancels).
    // `popupShown` lets Cancel hide the popup without answering
    // Sparkle as "skip" — left as a not-now (re-presented next cycle).

    /// Visible when an update is pending AND not yet downloading/
    /// installing (once Install is pressed we show progress instead).
    /// (Stored state lives in the class body — extensions can't hold
    /// stored properties.)
    var popupVisible: Bool {
        popupShown && pendingUpdateVersion != nil && !installing
    }

    func togglePopupFocus() { popupInstallFocused.toggle() }

    func activatePopup() {
        if popupInstallFocused {
            confirmInstall()           // answers Sparkle .install; hides the buttons
        } else {
            cancelPopup()
        }
    }

    /// Cancel = "not now". Hides the popup and tells Sparkle to
    /// dismiss this check; the next daily scheduled check re-presents.
    func cancelPopup() {
        popupShown = false
        skipPending()                  // answers Sparkle .dismiss
    }
}

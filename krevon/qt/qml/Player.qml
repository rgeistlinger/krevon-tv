// Player.qml — root QML scene for the Krevon (Krevon Player Qt) window.
//
// Phase 4 surface: video layer (MpvItem) + web layer (WebEngineView).
// Visibility-toggled by the tuner thread when channel type changes.
// Both items live in the SAME QQuickWindow scene graph — no
// separate top-level windows for the WM to z-order. That eliminates
// the entire class of XFCE-stacking bugs we hit during the rolled-
// back SDL2 attempt earlier today.
//
// Phase 5+ adds:
//   * Game item (libretro framebuffer) — covers same area when
//     game channel is active; hidden otherwise
//   * OSD layer (already present implicitly via mpv's built-in OSD)
//   * Native QML guide (Phase 6, optional) — covers when guide
//     channel is active
import QtQuick
import QtQuick.Shapes
import QtWebEngine
import Krevon 1.0

Item {
    id: root
    anchors.fill: parent

    // First-run setup overlay properties — set from Python in
    // krevon_player_qt.py when confs/main_config.json is missing or
    // lacks the setup_complete marker. Phase 5 of First-Run Wizard
    // project, 2026-04-28.
    property bool   setupActive: false
    property string setupURL:    ""
    property string setupToken:  ""
    property string setupQrUrl: ""
    // Pairing with the master (krevon/master_pairing.py). "waiting" =
    // an admin has to approve this TV on the server's Clients page;
    // the code lets them check they are approving THIS screen.
    property string pairingStatus: ""     // "", "waiting", "denied"
    property string pairingName:   ""
    property string pairingServer: ""     // e.g. 192.168.1.68:7979
    property string pairingCode:   ""
    // First sync (status "syncing"): what it is doing and how far, from
    // krevon/sync_progress.py. Progress 0..1, or -1 for a step with no
    // numbers (the bar then moves back and forth).
    property string pairingDetail: ""
    property real   pairingProgress: -1

    // Text render type for the on-tune-in overlays (info banner +
    // channel-digit entry). Windows-only fix: QtQuick's default GPU
    // distance-field glyph atlas (Text.QtRendering) intermittently
    // sampled a NEIGHBOURING atlas cell on a COLD cache, so the first
    // banner after launch could render e.g. "DS9" as "DS(" — a glyph
    // swap, not a data bug (the string is correct end-to-end). Native
    // rasterization has no shared atlas, so it cannot cross-contaminate.
    // Gated to Windows so the Linux prod players keep the EXACT historical
    // default (Text.QtRendering) — byte-for-byte unchanged.
    readonly property int overlayTextRender:
        Qt.platform.os === "windows" ? Text.NativeRendering : Text.QtRendering

    // Windows desktop: full screen with an obvious way to a window and out
    // (krevon/qt/desktop_controls.py sets these; nothing else does, so the
    // Linux and Mac players never show any of it).
    property bool desktopFullScreen: false
    property bool desktopControlsVisible: false
    property bool desktopHintVisible: false

    // Black background underneath everything. Letterboxing + brief
    // transition gaps render as black bars, TV-style.
    Rectangle {
        anchors.fill: parent
        color: "black"
    }

    // Video / music / PPV layer. Always present. Always rendering;
    // we just have it covered by webView when a web channel is up.
    MpvItem {
        id: mpvItem
        objectName: "mpvItem"
        anchors.fill: parent
        z: 1
    }

    // Web layer. Hidden by default; tuner toggles visible + sets
    // url when entering a web channel. Z above MpvItem so when
    // visible, it covers the video frame entirely.
    WebEngineView {
        id: webView
        objectName: "webView"
        anchors.fill: parent
        z: 2
        visible: false
        // Black background so letterboxing of inner content (the
        // PPV / Games browse pages) renders as black bars instead
        // of white default.
        backgroundColor: "black"
        // Allow the guide channel's HTML5 <audio> to autoplay
        // without requiring a user gesture. Default Chromium
        // behavior is to refuse audio.play() in pages that haven't
        // had a user interaction; the kiosk webview never gets a
        // user-gesture event since the user drives via remote /
        // HTTP API. WKWebView equivalent on Mac:
        // mediaTypesRequiringUserActionForPlayback = []
        // (set in WebChannelView.swift).
        settings.playbackRequiresUserGesture: false

        // Network-failure recovery. If the page fails to load
        // (master rebuilding, brief LAN flap, master returns 5xx),
        // Chromium shows its own ugly "site can't be reached"
        // error page that doesn't auto-retry. We mask it with our
        // own overlay (webViewError below) and reload every few
        // seconds until master answers again. Faster + more
        // user-friendly than waiting for the master-down overlay's
        // ~10s consecutive-failure debounce — the WebEngineView
        // sees the failure on its own first request, no waiting.
        onLoadingChanged: function(req) {
            if (req.status === WebEngineView.LoadFailedStatus) {
                webViewError.loadFailed = true;
            } else if (req.status === WebEngineView.LoadSucceededStatus) {
                webViewError.loadFailed = false;
                // Channel-change black-flash: clear the transition
                // overlay as soon as the new web page has finished
                // loading. Idempotent on the bridge side; safe to
                // call on every load.
                if (typeof transitionBridge !== "undefined") {
                    transitionBridge.clear_on_first_frame();
                }
            }
            // LoadStartedStatus: leave overlay state alone. If
            // we're mid-retry, keep it visible. If it's a fresh
            // tune-in, the previous LoadSucceededStatus already
            // cleared it.
            // (webViewRetryTimer.running is BOUND to loadFailed
            // below; mutating it here would break the binding.)
        }

        // Render/GPU process death recovery. If Chromium's render
        // process is killed (long-run memory, GPU driver hiccup) on
        // an ALREADY-loaded page, there is NO LoadFailedStatus event
        // — the page just goes black (WebEngineView paints its black
        // backgroundColor) and stays black until the channel changes
        // and a fresh URL load happens. This is exactly the
        // "guide/web channel goes lit-black after a while, fixed by
        // channel-flip" symptom. Route it through the SAME proven
        // recovery loop as a load failure: flag failed + reload, and
        // the 3s retry timer keeps reloading until a load succeeds
        // (which flips loadFailed back to false via onLoadingChanged).
        onRenderProcessTerminated: function(terminationStatus, exitCode) {
            webViewError.loadFailed = true;
            webView.reload();
        }
    }

    // Auto-retry timer for transient web-channel load failures.
    // Reloads webView every 3s while the error overlay is up.
    // Stops the moment a load succeeds.
    Timer {
        id: webViewRetryTimer
        interval: 3000
        repeat: true
        // Bind running to the failure state so switching away from
        // the web layer mid-failure stops wasting reload() calls
        // on a hidden webView. onLoadingChanged also flips loadFailed
        // back to false on success, which stops the timer.
        running: webViewError.loadFailed && webView.visible
        onTriggered: webView.reload()
    }

    // Web-channel error overlay. Shown when WebEngineView reports
    // LoadFailedStatus; hidden when a load succeeds. Sits between
    // webView (z=2) and the master-down overlay (z=10) — covers
    // the broken page but a sustained outage will still trigger
    // the master-down overlay on top.
    Rectangle {
        id: webViewError
        objectName: "webViewError"
        anchors.fill: parent
        // State property toggled by webView.onLoadingChanged. We
        // bind `visible` rather than mutating it imperatively so
        // that switching to a non-web channel (webView.visible
        // goes false) automatically hides the error overlay too —
        // never paint the error over a video/loop/emulator channel
        // that isn't even using the webView.
        property bool loadFailed: false
        visible: loadFailed && webView.visible
        z: 5
        color: "black"
        Column {
            anchors.centerIn: parent
            spacing: parent.height * 0.025
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: "📡"
                font.pixelSize: parent.parent.height * 0.16
                color: "#888"
            }
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: "Channel temporarily unavailable"
                font.pixelSize: parent.parent.height * 0.040
                font.weight: Font.DemiBold
                color: "#ffffff"
            }
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: "Reconnecting…"
                font.pixelSize: parent.parent.height * 0.022
                color: "#bbbbbb"
            }
        }
    }

    // Game / emulator layer (Phase 5). Hidden by default; tuner
    // shows + attaches a LibretroCore when entering an emulator
    // channel. Z above webView so a game can take over the screen
    // even while a web page (e.g. Games browse) was the prior
    // channel.
    LibretroItem {
        id: libretroItem
        objectName: "libretroItem"
        anchors.fill: parent
        z: 3
        visible: false
    }

    // MTV-style music-video info strap. Server-rendered transparent PNG
    // (lower-third) composited over the video during the first/last
    // seconds of a classified music video. PreserveAspectFit centers it
    // exactly where the picture sits (4:3 pillarboxed / 16:9 full), so the
    // lower-third lines up. Driven by overlayBridge.mvStrap* (polled from
    // master's schedule clock). z:4 — above video/web/game, below the
    // transport/info/setup chrome.
    Image {
        id: mvStrap
        anchors.fill: parent
        z: 4
        fillMode: Image.PreserveAspectFit
        cache: false
        asynchronous: true
        source: (typeof overlayBridge !== "undefined" && overlayBridge.mvStrapVisible)
                ? overlayBridge.mvStrapUrl : ""
        opacity: (typeof overlayBridge !== "undefined"
                  && overlayBridge.mvStrapVisible
                  && status === Image.Ready) ? 1.0 : 0.0
        visible: opacity > 0
        Behavior on opacity { NumberAnimation { duration: 400 } }
    }

    // First-run setup overlay. Top z (above master-down) so it
    // covers everything when the player has no config yet. Big
    // friendly text + a QR code that points at /static/setup.html
    // so the user can finish setup from their phone. The 6-digit
    // token (also displayed) is required by the browser wizard's
    // POST /system/setup/save when the request comes from a
    // non-localhost browser.
    Rectangle {
        id: setupOverlay
        objectName: "setupOverlay"
        anchors.fill: parent
        color: "#0b0d12"  // matches portal v2 --p-bg
        visible: root.setupActive
        z: 20
        Column {
            anchors.centerIn: parent
            spacing: parent.height * 0.025
            // Krevon's logo, as on the portal and krevon.tv (it was a
            // "📺 Krevon" line, 2026-11-29).
            Image {
                anchors.horizontalCenter: parent.horizontalCenter
                source: "../../server/static/krevon_logo.png"
                height: parent.parent.height * 0.12
                fillMode: Image.PreserveAspectFit
                mipmap: true
                smooth: true
            }
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: "First-run setup needed"
                font.pixelSize: parent.parent.height * 0.040
                color: "#e7e9ee"  // --p-text
            }
            Item { width: 1; height: parent.height * 0.02 }
            // QR code — present only if the Python side managed to
            // generate one. The Image source uses a file URL; on
            // missing-file we leave the row empty rather than show
            // a broken-image glyph (Image.status check).
            Image {
                id: setupQr
                anchors.horizontalCenter: parent.horizontalCenter
                source: root.setupQrUrl
                visible: root.setupQrUrl !== "" && status === Image.Ready
                width: parent.parent.height * 0.36
                height: width
                fillMode: Image.PreserveAspectFit
                smooth: false  // QR codes look sharper unsmoothed
            }
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: setupQr.visible ? "Scan with your phone, or visit:" : "Open this URL on any device:"
                font.pixelSize: parent.parent.height * 0.022
                color: "#9197a5"  // --p-text-muted
            }
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: root.setupURL
                font.pixelSize: parent.parent.height * 0.030
                font.family: "Geist Mono, monospace"
                color: "#e7e9ee"
            }
            Item { width: 1; height: parent.height * 0.015 }
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: "Setup token"
                font.pixelSize: parent.parent.height * 0.020
                color: "#9197a5"
            }
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: root.setupToken
                font.pixelSize: parent.parent.height * 0.062
                font.family: "Geist Mono, monospace"
                font.weight: Font.Bold
                color: "#7c9cff"
            }
        }
    }

    // Adult PIN gate overlay. Z above master-down (which is z=10)
    // so a PIN prompt shows even if master is also unreachable —
    // unlikely but the right precedence. Below setup overlay (z=20)
    // because no point asking for a PIN before the player has any
    // config at all.
    //
    // Visibility + state come from `adultBridge` (the AdultPinBridge
    // QObject set as a context property in krevon_player_qt.py).
    // Bridge polls AdultPinGate.shared().snapshot() every 250ms and
    // emits Qt property change signals; QML re-renders automatically.
    Rectangle {
        id: adultPinOverlay
        objectName: "adultPinOverlay"
        anchors.fill: parent
        color: "#dd000000"   // semi-translucent so prior channel
                              // bleeds through faintly underneath
        visible: typeof adultBridge !== "undefined" && adultBridge.pinPromptActive
        z: 15
        focus: visible

        // 4-digit buffer — bound to adultBridge.pinEntryBuffer so
        // QML keyboard input + API-driven digit pushes share state.
        property string buffer: (typeof adultBridge !== "undefined")
                                ? adultBridge.pinEntryBuffer : ""
        property bool   busy: false

        // Focus on appear so QML keyboard input goes to this overlay.
        onVisibleChanged: {
            if (visible) {
                busy = false;
                forceActiveFocus();
            }
        }

        Connections {
            target: typeof adultBridge !== "undefined" ? adultBridge : null
            function onUnlockedChanged() {
                if (adultBridge.unlocked) {
                    adultPinOverlay.busy = false;
                }
            }
            function onErrorMessageChanged() {
                // Master rejected — bridge cleared the buffer; just
                // drop our busy flag so the user can retry.
                if (adultBridge.errorMessage !== "") {
                    adultPinOverlay.busy = false;
                }
            }
        }

        Keys.onPressed: function (event) {
            if (busy) { event.accepted = true; return; }
            // Esc cancels the prompt + reverts to previous channel.
            if (event.key === Qt.Key_Escape) {
                event.accepted = true;
                if (typeof adultBridge !== "undefined") adultBridge.cancelPrompt();
                return;
            }
            // Backspace edits.
            if (event.key === Qt.Key_Backspace || event.key === Qt.Key_Delete) {
                event.accepted = true;
                if (typeof adultBridge !== "undefined") adultBridge.popDigit();
                return;
            }
            // Digits 0-9 — route through the bridge so QML keyboard
            // input + API-driven input (TV remote / web remote)
            // share the same buffer. Bridge auto-submits at 4
            // digits.
            if (event.key >= Qt.Key_0 && event.key <= Qt.Key_9) {
                event.accepted = true;
                if (typeof adultBridge !== "undefined")
                    adultBridge.pushDigit(event.key - Qt.Key_0);
                return;
            }
        }

        Column {
            anchors.centerIn: parent
            spacing: parent.height * 0.025
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: "Enter PIN"
                font.pixelSize: parent.parent.height * 0.045
                font.weight: Font.DemiBold
                color: "#ffffff"
            }
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: (typeof adultBridge !== "undefined" && adultBridge.pendingChannel > 0)
                      ? ("Channel " + adultBridge.pendingChannel)
                      : ""
                font.pixelSize: parent.parent.height * 0.022
                color: "#9197a5"
                font.family: "Geist Mono, monospace"
            }
            // 4-dot indicator
            Row {
                anchors.horizontalCenter: parent.horizontalCenter
                spacing: parent.parent.height * 0.025
                Repeater {
                    model: 4
                    delegate: Rectangle {
                        width: adultPinOverlay.height * 0.034
                        height: width
                        radius: width / 2
                        color: index < adultPinOverlay.buffer.length ? "#ffffff" : "#1a1c22"
                        border.color: "#7c9cff"
                        border.width: 2
                    }
                }
            }
            Text {
                anchors.horizontalCenter: parent.horizontalCenter
                text: adultPinOverlay.busy
                      ? "Checking…"
                      : ((typeof adultBridge !== "undefined" && adultBridge.errorMessage !== "")
                         ? adultBridge.errorMessage
                         : "Use the remote's number keys. Esc to cancel.")
                font.pixelSize: parent.parent.height * 0.020
                color: (typeof adultBridge !== "undefined" && adultBridge.errorMessage !== "" && !adultPinOverlay.busy)
                       ? "#f56363"
                       : "#9197a5"
            }
        }
    }

    // Channel-change black-flash overlay. Raised by tuner.py the
    // instant a real channel-index change is dispatched, and
    // cleared by the first first-frame signal from mpv / libretro /
    // WebEngineView for the new layer. Without this the previous
    // channel's last frame stays frozen on screen until the new
    // layer paints — a brief but ugly stutter. z=11 puts it above
    // the master-down overlay (z=10) but BELOW the adult-PIN gate
    // (z=15) and the first-run setup overlay (z=20), so neither
    // of those gets hidden behind a tune-flash.
    Rectangle {
        id: transitionBlackOverlay
        objectName: "transitionBlackOverlay"
        anchors.fill: parent
        color: "black"
        z: 11
        // Python toggles `active` (via setProperty); `opacity` follows
        // through an animation Behavior so the show/hide is a smooth
        // fade instead of a hard cut. `visible` falls out at the end
        // of the fade so the layer doesn't sit around at opacity 0
        // intercepting paint cost forever.
        property bool active: false
        opacity: active ? 1.0 : 0.0
        visible: opacity > 0.01
        // Render the overlay into its own GPU texture so the opacity
        // animation composites as a single blend op instead of
        // forcing the whole scene (mpv FBO + WebEngineView + libretro)
        // to re-rasterize per frame. Makes a visible difference on
        // the Linux side where we run --disable-gpu on Chromium for
        // stability, which otherwise pushes a lot of compositing
        // work onto the CPU.
        // Windows: layering this overlay into its own FBO texture
        // breaks compositing over the mpv OpenGL FBO (the black never
        // paints over the video, so a channel change shows the frozen
        // previous frame). Every other overlay renders in-scene and
        // composites fine over video; do the same here. The layer was
        // only a Linux --disable-gpu CPU-compositing optimization; Linux
        // and Mac keep it as they always had it.
        layer.enabled: Qt.platform.os !== "windows"
        layer.smooth: Qt.platform.os !== "windows"
        // Fade-in fast (you want the previous frame masked the
        // instant the user presses channel-up), fade-out slower
        // (the new frame is already painting underneath so a longer
        // reveal feels softer). Mac timings are similar.
        Behavior on opacity {
            NumberAnimation {
                duration: transitionBlackOverlay.active ? 90 : 220
                easing.type: Easing.OutCubic
            }
        }
    }

    // Master-down overlay. Top z so it covers everything — video,
    // web pages, libretro frames. Toggled by master_health.py's
    // poll thread via a Qt signal/slot bridge in krevon_player_qt.py.
    // Shown after N consecutive failures pinging master's
    // /system/health, hidden again on the next successful response.
    // Standalone players (no master_url) never show it.
    // Small, unobtrusive corner chip — NO full-screen dim, the
    // playing video stays fully visible underneath. Bottom-right.
    Rectangle {
        id: masterDownOverlay
        objectName: "masterDownOverlay"
        visible: false
        z: 10
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.rightMargin: parent.width * 0.02
        anchors.bottomMargin: parent.height * 0.04
        width: mdRow.width + 28 * ovlScale.safe
        height: mdRow.height + 18 * ovlScale.safe
        radius: 12 * ovlScale.safe
        color: "#b3000000"
        border.color: "#26ffffff"
        border.width: 1
        Row {
            id: mdRow
            anchors.centerIn: parent
            spacing: 10 * ovlScale.safe
            Text {
                anchors.verticalCenter: parent.verticalCenter
                text: "📡"
                font.pixelSize: 22 * ovlScale.safe
                color: "#aaaaaa"
            }
            Column {
                anchors.verticalCenter: parent.verticalCenter
                spacing: 2 * ovlScale.safe
                Text {
                    text: "Lost connection to server"
                    font.pixelSize: 18 * ovlScale.safe
                    font.weight: Font.DemiBold
                    color: "#ffffff"
                }
                Text {
                    text: "Retrying every few seconds…"
                    font.pixelSize: 14 * ovlScale.safe
                    color: "#bbbbbb"
                }
            }
        }
    }

    // Pairing card. Shown while this TV waits for an admin to approve it
    // on the server (or was declined). Centered over a dimmed picture:
    // an unpaired TV has nothing to play from the server anyway.
    Rectangle {
        id: pairingOverlay
        objectName: "pairingOverlay"
        anchors.fill: parent
        visible: root.pairingStatus !== "" && !root.setupActive
        z: 11
        color: "#cc0b0d12"
        Rectangle {
            anchors.centerIn: parent
            width: Math.min(parent.width * 0.62, pairCol.implicitWidth + parent.width * 0.08)
            height: pairCol.implicitHeight + parent.height * 0.09
            radius: 18 * ovlScale.safe
            color: "#f2161a22"
            border.color: "#33ffffff"
            border.width: 1
            Column {
                id: pairCol
                anchors.centerIn: parent
                spacing: 14 * ovlScale.safe
                Text {
                    anchors.horizontalCenter: parent.horizontalCenter
                    text: root.pairingStatus === "denied"
                          ? "This TV was not approved"
                          : root.pairingStatus === "syncing"
                            ? "Getting your channels" : "Pair this TV"
                    font.pixelSize: 34 * ovlScale.safe
                    font.weight: Font.Bold
                    color: "#ffffff"
                }
                Text {
                    anchors.horizontalCenter: parent.horizontalCenter
                    horizontalAlignment: Text.AlignHCenter
                    width: Math.min(implicitWidth, pairingOverlay.width * 0.5)
                    wrapMode: Text.WordWrap
                    text: root.pairingStatus === "denied"
                          ? "The request was declined on your Krevon server. This TV will ask again in a few minutes."
                          : root.pairingStatus === "syncing"
                            ? "This TV is copying the channel lineup from your Krevon server for the first time. It takes a minute or two."
                            : (root.pairingServer !== ""
                               ? "On your Krevon server's page (" + root.pairingServer + "), open Server → Health and approve “"
                               : "On your Krevon server's page, open Server → Health and approve “") + root.pairingName + "”."
                    font.pixelSize: 20 * ovlScale.safe
                    color: "#c9ced9"
                }
                Text {
                    anchors.horizontalCenter: parent.horizontalCenter
                    visible: root.pairingStatus === "waiting" && root.pairingCode !== ""
                    text: root.pairingCode
                    font.pixelSize: 72 * ovlScale.safe
                    font.weight: Font.Bold
                    font.letterSpacing: 10 * ovlScale.safe
                    color: "#7c9cff"
                }
                Text {
                    anchors.horizontalCenter: parent.horizontalCenter
                    visible: root.pairingStatus === "waiting"
                    text: "Check that the server shows this same code."
                    font.pixelSize: 16 * ovlScale.safe
                    color: "#8b93a3"
                }
                // First sync: a bar and what is happening, with time left.
                Rectangle {
                    id: syncTrack
                    anchors.horizontalCenter: parent.horizontalCenter
                    visible: root.pairingStatus === "syncing"
                    width: pairingOverlay.width * 0.4
                    height: 8 * ovlScale.safe
                    radius: height / 2
                    color: "#2a2f3a"
                    clip: true
                    // How far, for a step with numbers.
                    Rectangle {
                        visible: root.pairingProgress >= 0
                        height: parent.height
                        radius: parent.radius
                        color: "#7c9cff"
                        width: parent.width * Math.max(0, root.pairingProgress)
                        Behavior on width { NumberAnimation { duration: 400 } }
                    }
                    // Still working, for a step without.
                    Rectangle {
                        id: syncBusy
                        visible: root.pairingProgress < 0
                        height: parent.height
                        radius: parent.radius
                        color: "#7c9cff"
                        width: parent.width * 0.25
                        SequentialAnimation on x {
                            running: syncBusy.visible && root.pairingStatus === "syncing"
                            loops: Animation.Infinite
                            NumberAnimation { from: 0; to: syncTrack.width * 0.75; duration: 1200; easing.type: Easing.InOutQuad }
                            NumberAnimation { from: syncTrack.width * 0.75; to: 0; duration: 1200; easing.type: Easing.InOutQuad }
                        }
                    }
                }
                Text {
                    anchors.horizontalCenter: parent.horizontalCenter
                    visible: root.pairingStatus === "syncing" && root.pairingDetail !== ""
                    horizontalAlignment: Text.AlignHCenter
                    width: Math.min(implicitWidth, pairingOverlay.width * 0.5)
                    wrapMode: Text.WordWrap
                    text: root.pairingDetail
                    font.pixelSize: 18 * ovlScale.safe
                    color: "#c9ced9"
                }
            }
        }
    }

    // ====================================================================
    // In-app overlays — driven by overlayBridge polling
    // /player/overlay/state every 250ms. All bind to Bridge properties;
    // visibility is purely state-driven (no QML-side timers).
    //
    // Sizing: viewport-proportional throughout so panels scale on 4K TVs
    // the same way they do on 1080p windows. uiScale = parent.height/1080
    // is the design baseline; everything else multiplies through it.
    // No absolute pixel caps — they pegged the panels at MacBook size
    // and looked tiny on the living-room TV.
    // ====================================================================
    QtObject {
        id: ovlScale
        // QtObject has no `parent` reference; bind to the root Item
        // id explicitly. 1.0 at 1080p, 2.0 at 4K.
        property real s: root.height / 1080.0
        // Snap to a 0.85 floor so dev-time small windows still render
        // legibly without hunting for proportional sizes.
        property real safe: Math.max(0.85, s)
    }

    // ===================================================================
    // Cross-channel severe-weather interrupt banner. Bottom strip,
    // shown over ANY channel while an NWS Severe/Extreme alert is
    // active for the configured location (driven by overlayBridge,
    // which the player API feeds from master's /weather/active-alerts
    // on a 60s throttle). Channel keeps playing. Dismissible with the
    // remote's Back/Escape (handled in tuner web_key → POSTs
    // /player/weather-alert/dismiss); re-appears for a new/escalated
    // alert. z above content/web, below settings(14)/adult(15).
    // ===================================================================
    Rectangle {
        id: wxAlertBanner
        objectName: "wxAlertBanner"
        z: 13
        visible: typeof overlayBridge !== "undefined"
                 && overlayBridge.weatherAlertVisible
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        height: parent.height * 0.092
        property bool extreme:
            (typeof overlayBridge !== "undefined")
            && overlayBridge.weatherAlertSeverity === "Extreme"
        color: extreme ? "#cc1a0000" : "#cc241400"

        Rectangle {   // severity accent bar along the top edge
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.top: parent.top
            height: Math.max(3, parent.height * 0.06)
            color: parent.extreme ? "#ff3b30" : "#ff9500"
        }

        Row {
            anchors.fill: parent
            anchors.leftMargin: parent.height * 0.34
            anchors.rightMargin: parent.height * 0.34
            spacing: parent.height * 0.28

            Text {
                anchors.verticalCenter: parent.verticalCenter
                text: "⚠"
                color: parent.parent.extreme ? "#ff6961" : "#ffb84d"
                font.pixelSize: wxAlertBanner.height * 0.42
                font.bold: true
            }
            Column {
                anchors.verticalCenter: parent.verticalCenter
                width: wxAlertBanner.width - wxAlertBanner.height * 1.6
                spacing: wxAlertBanner.height * 0.05
                Text {
                    text: (typeof overlayBridge !== "undefined")
                          ? overlayBridge.weatherAlertEvent : ""
                    color: "#ffffff"
                    font.pixelSize: wxAlertBanner.height * 0.30
                    font.bold: true
                    elide: Text.ElideRight
                    width: parent.width
                }
                Text {
                    text: (typeof overlayBridge !== "undefined")
                          ? overlayBridge.weatherAlertHeadline : ""
                    color: "#e6e6e6"
                    font.pixelSize: wxAlertBanner.height * 0.20
                    elide: Text.ElideRight
                    width: parent.width
                    visible: text !== ""
                }
            }
        }
        Text {
            anchors.right: parent.right
            anchors.bottom: parent.bottom
            anchors.rightMargin: wxAlertBanner.height * 0.20
            anchors.bottomMargin: wxAlertBanner.height * 0.10
            text: "Back to dismiss"
            color: "#80ffffff"
            font.pixelSize: wxAlertBanner.height * 0.15
        }
    }

    // Channel info banner — top of screen, modeled on the on-TV
    // guide's now-showing top-half. Fires on tune-in to a STANDARD
    // station for 4 seconds (auto-fade), and re-triggerable via the
    // remote's Info button. Replaces the small mpv corner banner
    // for standard stations only — non-standard stations still get
    // the corner banner via mpv.show_text. Quick fade by design
    // (~180ms in/out). Kept above other overlays via z=55.
    Rectangle {
        id: channelInfoBanner
        objectName: "channelInfoBanner"
        z: 55
        visible: typeof overlayBridge !== "undefined" && overlayBridge.infoBannerVisible
        anchors.left: parent.left
        anchors.right: parent.right
        anchors.top: parent.top
        anchors.leftMargin: parent.width * 0.065
        anchors.rightMargin: parent.width * 0.065
        anchors.topMargin: parent.height * 0.025
        height: parent.height * 0.20
        radius: 14 * ovlScale.safe
        color: "#dd0a1a3a"
        border.color: "#33ffffff"
        border.width: 1
        opacity: visible ? 1.0 : 0.0
        Behavior on opacity { NumberAnimation { duration: 180 } }

        // Episode still / show poster. 16:9 image area for episode
        // stills (TMDB returns w780 stills); same area happily
        // shows a w780 poster cropped if no still is available.
        Image {
            id: infoBannerImage
            anchors.left: parent.left
            anchors.top: parent.top
            anchors.bottom: parent.bottom
            anchors.margins: 24 * ovlScale.safe
            // 16:9 from height — fits an episode still naturally.
            width: height * (16/9)
            fillMode: Image.PreserveAspectCrop
            asynchronous: true
            cache: true
            source: (typeof overlayBridge !== "undefined" && overlayBridge.infoBannerVisible)
                    ? overlayBridge.infoBannerImageUrl
                    : ""
            visible: source != "" && status === Image.Ready
        }

        // Right-side text column — anchored top+bottom of the banner
        // so the Column inside has a real height to lay out within.
        // The previous version anchored only verticalCenter, which on
        // a zero-height Item caused the title to render at the
        // banner's mid-line and the episode row to fall OUTSIDE the
        // banner rectangle entirely. Fixed 2026-05-01.
        Column {
            anchors.left: infoBannerImage.visible ? infoBannerImage.right : parent.left
            anchors.leftMargin: 36 * ovlScale.safe
            // Reserve space on the right for the channel-number badge
            // overlay so the show title doesn't run under it.
            anchors.right: parent.right
            anchors.rightMargin: 36 * ovlScale.safe + channelBadge.width + 36 * ovlScale.safe
            anchors.verticalCenter: parent.verticalCenter
            spacing: 4 * ovlScale.safe

            // Big show title — "THE GOLDEN GIRLS"
            Text {
                id: infoBannerTitle
                width: parent.width
                color: "white"
                text: (typeof overlayBridge !== "undefined") ? overlayBridge.infoBannerShowTitle : ""
                font.family: "Sans"
                font.pixelSize: channelInfoBanner.height * 0.32
                font.bold: true
                renderType: root.overlayTextRender
                elide: Text.ElideRight
                visible: text != ""
            }

            // Episode line + NEW pill: "S1 E13 — A Little Romance  [NEW]"
            Row {
                id: infoBannerEpRow
                spacing: 10 * ovlScale.safe
                visible: infoBannerEpisodeLabel.text != "" || infoBannerNewPill.visible

                Text {
                    id: infoBannerEpisodeLabel
                    color: "#dde3ee"
                    text: {
                        if (typeof overlayBridge === "undefined") return ""
                        var s = overlayBridge.infoBannerSeason
                        var e = overlayBridge.infoBannerEpisode
                        var t = overlayBridge.infoBannerEpisodeTitle
                        var prefix = ""
                        if (s > 0 && e > 0) prefix = "S" + s + " E" + e
                        if (prefix && t) return prefix + " — \"" + t + "\""
                        if (prefix) return prefix
                        return t
                    }
                    font.family: "Sans"
                    font.pixelSize: channelInfoBanner.height * 0.14
                    renderType: root.overlayTextRender
                    elide: Text.ElideRight
                    width: Math.min(implicitWidth, parent.parent.width - infoBannerNewPill.width - 20 * ovlScale.safe)
                }

                // NEW pill — yellow-on-dark, monospaced, matches guide.
                Rectangle {
                    id: infoBannerNewPill
                    visible: typeof overlayBridge !== "undefined" && overlayBridge.infoBannerIsNew
                    color: "#f0b429"
                    radius: 4 * ovlScale.safe
                    anchors.verticalCenter: parent.verticalCenter
                    width: pillText.width + 14 * ovlScale.safe
                    height: pillText.height + 6 * ovlScale.safe
                    Text {
                        id: pillText
                        anchors.centerIn: parent
                        text: "NEW"
                        color: "#111"
                        font.family: "Monospace"
                        font.pixelSize: channelInfoBanner.height * 0.10
                        font.bold: true
                        font.letterSpacing: 1.6
                        renderType: root.overlayTextRender
                    }
                }
            }

            // Episode description — the bridge always carried this
            // field but nothing rendered it until the TV Shows
            // on-demand Info banner (2026-09-20). Live-TV fires leave
            // it empty, so layout there is unchanged.
            Text {
                id: infoBannerDescriptionLabel
                width: parent.width
                visible: text != ""
                color: "#b8c0d0"
                text: (typeof overlayBridge !== "undefined") ? overlayBridge.infoBannerDescription : ""
                font.family: "Sans"
                font.pixelSize: channelInfoBanner.height * 0.105
                wrapMode: Text.WordWrap
                maximumLineCount: 2
                elide: Text.ElideRight
            }
        }

        // Classic cable-TV channel-number badge — top-right corner of
        // the info banner card, layered ABOVE the banner content
        // (z=60 vs banner's 55) so it always reads regardless of
        // image background. "5 · TestNBC" shape with the channel
        // number sized large + the network name as a small caption
        // underneath. Replaces the corner mpv.show_text flash that
        // got suppressed when the info banner took over for standard
        // stations.
        Item {
            id: channelBadge
            z: 60
            anchors.top: parent.top
            anchors.right: parent.right
            anchors.topMargin: 28 * ovlScale.safe
            anchors.rightMargin: 36 * ovlScale.safe
            width: Math.max(channelBadgeNumber.width, channelBadgeName.width)
            height: channelBadgeNumber.height + channelBadgeName.height + 2 * ovlScale.safe

            Text {
                id: channelBadgeNumber
                anchors.right: parent.right
                anchors.top: parent.top
                color: "white"
                text: (typeof overlayBridge !== "undefined" && overlayBridge.infoBannerChannel)
                      ? overlayBridge.infoBannerChannel
                      : ""
                font.family: "Sans"
                font.pixelSize: channelInfoBanner.height * 0.45
                font.bold: true
                renderType: root.overlayTextRender
            }

            Text {
                id: channelBadgeName
                anchors.right: parent.right
                anchors.top: channelBadgeNumber.bottom
                anchors.topMargin: 2 * ovlScale.safe
                color: "#bcd0ff"
                text: (typeof overlayBridge !== "undefined") ? overlayBridge.infoBannerNetwork : ""
                font.family: "Sans"
                font.pixelSize: channelInfoBanner.height * 0.13
                font.letterSpacing: 1.0
                font.bold: true
                renderType: root.overlayTextRender
            }
        }
    }

    // "Skip Intro" pill — bottom-left while playback sits inside a
    // detected intro window (media_segments Phase 1b). OK (Enter)
    // jumps to the intro's end; the pill vanishes on its own when
    // the window passes. z=57: above transport, below Up Next.
    Rectangle {
        id: skipIntroPill
        objectName: "skipIntroPill"
        z: 57
        visible: typeof overlayBridge !== "undefined" && overlayBridge.skipIntroVisible
        anchors.left: parent.left
        anchors.bottom: parent.bottom
        anchors.leftMargin: parent.width * 0.05
        anchors.bottomMargin: parent.height * 0.08
        width: skipIntroRow.implicitWidth + 44 * ovlScale.safe
        height: parent.height * 0.062
        radius: height / 2
        color: "#ee0a1428"
        border.color: "#33ffffff"
        border.width: 1
        opacity: visible ? 1.0 : 0.0
        Behavior on opacity { NumberAnimation { duration: 180 } }

        Row {
            id: skipIntroRow
            anchors.centerIn: parent
            spacing: 12 * ovlScale.safe
            Text {
                text: (typeof overlayBridge !== "undefined" && overlayBridge.skipIntroKind === "recap")
                      ? "⏭  Skip recap" : "⏭  Skip intro"
                color: "white"
                font.family: "Sans"
                font.pixelSize: skipIntroPill.height * 0.42
                font.bold: true
                anchors.verticalCenter: parent.verticalCenter
            }
            Text {
                text: "OK"
                color: "#7e93b6"
                font.family: "Sans"
                font.pixelSize: skipIntroPill.height * 0.34
                font.bold: true
                anchors.verticalCenter: parent.verticalCenter
            }
        }
    }

    // "Up Next" autoplay countdown card — bottom-right, shown when a
    // TV Shows episode ends, just before the next one auto-plays.
    // Netflix-style: the next episode's still + show / SxxEyy / title +
    // a "Playing in N…" tick. OK (Enter) plays now; Back (Esc) cancels
    // back to the hub. Driven by overlayBridge.upNext* (the server's
    // overlay/state, which counts the seconds down on its own). z=58 so
    // it floats above the transport/info overlays.
    // "Coming up next" over a Station ID (2026-12-04): lower left, like a
    // broadcast lower third — a thin bar, COMING UP NEXT, the programme and
    // the time it starts. The Station ID clip itself stays the same file
    // everywhere; the corner is what changes. Driven by
    // overlayBridge.comingUp* (the tuner raises it for the ID's airtime).
    Item {
        id: comingUpCorner
        objectName: "comingUpCorner"
        z: 55
        anchors.fill: parent
        property bool on: typeof overlayBridge !== "undefined" && overlayBridge.comingUpVisible
        property real u: height / 1080
        visible: opacity > 0
        opacity: on ? 1.0 : 0.0
        Behavior on opacity { NumberAnimation { duration: 500 } }

        Rectangle {
            id: comingUpBar
            x: comingUpCorner.width * 80 / 1920
            y: comingUpCorner.height - 64 * comingUpCorner.u - height
            width: 5 * comingUpCorner.u
            height: comingUpText.height
            radius: width / 2
            color: "#9fcaff"
        }
        Column {
            id: comingUpText
            x: comingUpBar.x + 22 * comingUpCorner.u
            anchors.bottom: comingUpBar.bottom
            spacing: 6 * comingUpCorner.u
            Text {
                text: "COMING UP NEXT"
                color: "#9fcaff"; font.family: "Sans"; font.bold: true
                font.pixelSize: 17 * comingUpCorner.u
                font.letterSpacing: 4 * comingUpCorner.u
            }
            Row {
                spacing: 14 * comingUpCorner.u
                Text {
                    id: comingUpTitle
                    text: comingUpCorner.on ? overlayBridge.comingUpTitle : ""
                    color: "#ffffff"; font.family: "Sans"; font.weight: Font.DemiBold
                    font.pixelSize: 34 * comingUpCorner.u
                    elide: Text.ElideRight
                    width: Math.min(implicitWidth, comingUpCorner.width * 0.42)
                }
                Text {
                    anchors.baseline: comingUpTitle.baseline
                    visible: text !== ""
                    text: comingUpCorner.on && overlayBridge.comingUpTime
                          ? "\u00b7  " + overlayBridge.comingUpTime : ""
                    color: "#b3ffffff"; font.family: "Sans"
                    font.pixelSize: 26 * comingUpCorner.u
                }
            }
        }
    }

    // Squeezed end credits (live channels, per-station squeeze_credits,
    // 2026-10-06). The tuner shrinks the credits into a box at the upper
    // right with mpv margins (tuner._SQUEEZE_BOX = left .58, right .04,
    // top .08, bottom .54); this fills everything around it with the
    // Coming Up Next promo — next show big on the left, LATER below it,
    // the channel under the credits box (the show's credits in the
    // smaller box, the coming-up bumper in the bigger space).
    // Driven by overlayBridge.squeeze* (server overlay/state).
    Item {
        id: squeezePanel
        objectName: "squeezePanel"
        z: 56
        anchors.fill: parent
        property bool on: typeof overlayBridge !== "undefined" && overlayBridge.squeezeVisible
        // the credits box, as fractions of the screen — tuner.py
        // _SQUEEZE_BOX; the box fills the right column (split → 1.0)
        property real split: 0.53
        property real boxL: 0.53
        property real boxR: 0.0
        property real boxT: 0.08
        property real boxB: 0.45
        property color bg: "#081428"
        visible: opacity > 0
        opacity: on ? 1.0 : 0.0
        Behavior on opacity { NumberAnimation { duration: 400 } }

        // Background everywhere except the credits box: the promo's
        // gradient on the left, the plain column around the box.
        Rectangle { x: 0; y: 0; width: parent.width * squeezePanel.split; height: parent.height
                    gradient: Gradient {
                        GradientStop { position: 0.0; color: "#10234a" }
                        GradientStop { position: 1.0; color: "#060f1f" } } }
        Rectangle { x: parent.width * squeezePanel.split; y: 0
                    width: parent.width * (1 - squeezePanel.split); height: parent.height * squeezePanel.boxT
                    color: squeezePanel.bg }
        Rectangle { x: parent.width * squeezePanel.split; y: parent.height * (1 - squeezePanel.boxB)
                    width: parent.width * (1 - squeezePanel.split); height: parent.height * squeezePanel.boxB
                    color: squeezePanel.bg }
        Rectangle { x: parent.width * squeezePanel.split; y: parent.height * squeezePanel.boxT
                    width: parent.width * (squeezePanel.boxL - squeezePanel.split)
                    height: parent.height * (1 - squeezePanel.boxT - squeezePanel.boxB)
                    color: squeezePanel.bg }
        Rectangle { x: parent.width * (1 - squeezePanel.boxR); y: parent.height * squeezePanel.boxT
                    width: parent.width * squeezePanel.boxR
                    height: parent.height * (1 - squeezePanel.boxT - squeezePanel.boxB)
                    color: squeezePanel.bg }

        // The promo: left, the big space.
        Column {
            id: promoColumn
            x: parent.width * 0.05
            y: parent.height * 0.08
            width: parent.width * (squeezePanel.split - 0.09)
            spacing: parent.height * 0.022

            Row {
                spacing: squeezePanel.width * 0.012
                Rectangle {
                    width: squeezePanel.height * 0.07; height: width
                    radius: 8 * ovlScale.safe
                    color: "transparent"
                    border.color: "#3ea6ff"; border.width: 3
                    visible: squeezePanel.on && overlayBridge.squeezeChannelNumber > 0
                    Text {
                        anchors.centerIn: parent
                        text: squeezePanel.on ? overlayBridge.squeezeChannelNumber : ""
                        color: "white"; font.family: "Sans"; font.bold: true
                        font.pixelSize: squeezePanel.height * 0.040
                    }
                }
                Text {
                    anchors.verticalCenter: parent.verticalCenter
                    text: "COMING UP NEXT"
                    color: "#3ea6ff"; font.family: "Sans"; font.bold: true
                    font.pixelSize: squeezePanel.height * 0.045
                    font.letterSpacing: 2.0
                }
            }

            Row {
                spacing: squeezePanel.width * 0.02
                Rectangle {
                    id: squeezeStillBox
                    width: squeezePanel.width * 0.19
                    height: width * 9 / 16
                    radius: 8 * ovlScale.safe
                    color: "#16203a"
                    clip: true
                    visible: squeezeStill.source != ""
                    Image {
                        id: squeezeStill
                        anchors.fill: parent
                        fillMode: Image.PreserveAspectCrop
                        asynchronous: true
                        cache: true
                        source: squeezePanel.on ? overlayBridge.squeezeStillUrl : ""
                    }
                }
                Column {
                    anchors.verticalCenter: parent.verticalCenter
                    width: squeezePanel.width * (squeezePanel.split - 0.09)
                           - (squeezeStillBox.visible ? squeezeStillBox.width + squeezePanel.width * 0.02 : 0)
                    spacing: squeezePanel.height * 0.012
                    Text {
                        width: parent.width
                        text: squeezePanel.on ? overlayBridge.squeezeShowTitle : ""
                        color: "white"; font.family: "Sans"; font.bold: true
                        font.pixelSize: squeezePanel.height * 0.058
                        wrapMode: Text.WordWrap; maximumLineCount: 2; elide: Text.ElideRight
                    }
                    Text {
                        width: parent.width
                        text: squeezePanel.on ? overlayBridge.squeezeEpisodeLine : ""
                        color: "#cdd8ee"; font.family: "Sans"
                        font.pixelSize: squeezePanel.height * 0.032
                        wrapMode: Text.WordWrap; maximumLineCount: 2; elide: Text.ElideRight
                        visible: text != ""
                    }
                    Text {
                        text: (squeezePanel.on && overlayBridge.squeezeStartsAt)
                              ? overlayBridge.squeezeStartsAt : "Right after this"
                        color: "#3ea6ff"; font.family: "Sans"; font.bold: true
                        font.pixelSize: squeezePanel.height * 0.034
                    }
                }
            }

            // LATER: the next two, time over show over episode
            // (2026-10-06: fewer, and still filling the space).
            Rectangle {
                width: parent.width; height: 2
                color: "#26406e"
                visible: lineupRepeater.count > 0
            }

            Text {
                id: laterLabel
                text: "LATER"
                color: "#8fa6c8"; font.family: "Sans"; font.bold: true
                font.pixelSize: squeezePanel.height * 0.026
                font.letterSpacing: 2.5
                topPadding: squeezePanel.height * 0.008
                visible: lineupRepeater.count > 0
            }
            Repeater {
                id: lineupRepeater
                model: squeezePanel.on ? overlayBridge.squeezeLineup.slice(0, 2) : []
                Column {
                    width: squeezePanel.width * (squeezePanel.split - 0.09)
                    spacing: 0
                    bottomPadding: squeezePanel.height * 0.018
                    Text {
                        text: modelData.time
                        color: "#3ea6ff"; font.family: "Sans"; font.bold: true
                        font.pixelSize: squeezePanel.height * 0.034
                    }
                    Text {
                        width: parent.width
                        text: modelData.title
                        color: "white"; font.family: "Sans"; font.bold: true
                        font.pixelSize: squeezePanel.height * 0.054
                        elide: Text.ElideRight
                    }
                    Text {
                        width: parent.width
                        text: modelData.ep || ""
                        color: "#cdd8ee"; font.family: "Sans"
                        font.pixelSize: squeezePanel.height * 0.030
                        elide: Text.ElideRight
                        visible: text !== ""
                    }
                }
            }
        }

        // Under the credits box: the channel, as big as the space allows.
        Item {
            x: parent.width * squeezePanel.boxL
            y: parent.height * (1 - squeezePanel.boxB)
            width: parent.width * (1 - squeezePanel.boxL - squeezePanel.boxR)
            height: parent.height * squeezePanel.boxB
            Image {
                id: squeezeLogo
                anchors.centerIn: parent
                height: parent.height * 0.60
                width: parent.width * 0.80
                fillMode: Image.PreserveAspectFit
                asynchronous: true
                source: squeezePanel.on ? overlayBridge.squeezeChannelLogo : ""
                visible: source != "" && status === Image.Ready
            }
            Text {
                anchors.centerIn: parent
                text: squeezePanel.on ? overlayBridge.squeezeNetworkName : ""
                color: "white"; font.family: "Sans"; font.bold: true
                font.pixelSize: squeezePanel.height * 0.055
                visible: !squeezeLogo.visible
            }
        }
    }

    Rectangle {
        id: upNextCard
        objectName: "upNextCard"
        z: 58
        visible: typeof overlayBridge !== "undefined" && overlayBridge.upNextVisible
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.rightMargin: parent.width * 0.05
        anchors.bottomMargin: parent.height * 0.08
        // Card geometry, settled 2026-09-28 after three rounds of
        // on-TV photos: WIDTH (0.42) fixes truncation, HEIGHT
        // (0.23) lets the five-line stack sit comfortably, and the
        // FONTS are pinned to a 0.20-height base (fontBase) so
        // growing the box for clearance doesn't just grow the text
        // into the new space — height and type size are decoupled.
        // ("I want it to fit comfortably and not look forced.")
        property real fontBase: parent.height * 0.20
        width: parent.width * 0.42
        height: parent.height * 0.23
        radius: 14 * ovlScale.safe
        color: "#ee0a1428"
        border.color: "#33ffffff"
        border.width: 1
        opacity: visible ? 1.0 : 0.0
        Behavior on opacity { NumberAnimation { duration: 180 } }

        Row {
            anchors.fill: parent
            anchors.leftMargin: 22 * ovlScale.safe
            anchors.rightMargin: 22 * ovlScale.safe
            anchors.topMargin: 16 * ovlScale.safe
            anchors.bottomMargin: 16 * ovlScale.safe
            spacing: 22 * ovlScale.safe

            // Next episode's still (16:9), left.
            Rectangle {
                id: upNextStillBox
                height: parent.height
                width: height * (16 / 9)
                radius: 8 * ovlScale.safe
                color: "#16203a"
                clip: true
                Image {
                    id: upNextStill
                    anchors.fill: parent
                    fillMode: Image.PreserveAspectCrop
                    asynchronous: true
                    cache: true
                    source: (typeof overlayBridge !== "undefined" && overlayBridge.upNextVisible)
                            ? overlayBridge.upNextStillUrl : ""
                    visible: source != "" && status === Image.Ready
                }
            }

            // Text column, right.
            Column {
                width: parent.width - upNextStillBox.width - 22 * ovlScale.safe
                anchors.verticalCenter: parent.verticalCenter
                spacing: 5 * ovlScale.safe

                Text {
                    text: "UP NEXT"
                    color: "#8fa6c8"
                    font.family: "Sans"
                    font.pixelSize: upNextCard.fontBase * 0.10
                    font.bold: true
                    font.letterSpacing: 2.0
                }
                Text {
                    width: parent.width
                    text: (typeof overlayBridge !== "undefined") ? overlayBridge.upNextShowTitle : ""
                    color: "white"
                    font.family: "Sans"
                    font.pixelSize: upNextCard.fontBase * 0.20
                    font.bold: true
                    elide: Text.ElideRight
                    visible: text != ""
                }
                Text {
                    width: parent.width
                    color: "#cdd8ee"
                    text: {
                        if (typeof overlayBridge === "undefined") return ""
                        var s = overlayBridge.upNextSeason
                        var e = overlayBridge.upNextEpisode
                        var t = overlayBridge.upNextEpisodeTitle
                        var prefix = ""
                        if (s > 0 && e > 0) prefix = "S" + s + " E" + e
                        if (prefix && t) return prefix + " — " + t
                        if (prefix) return prefix
                        return t
                    }
                    font.family: "Sans"
                    font.pixelSize: upNextCard.fontBase * 0.13
                    elide: Text.ElideRight
                    visible: text != ""
                }
                Text {
                    width: parent.width
                    elide: Text.ElideRight
                    text: {
                        if (typeof overlayBridge === "undefined") return ""
                        var n = overlayBridge.upNextSeconds
                        return "Playing in " + n + (n === 1 ? " second…" : " seconds…")
                    }
                    color: "white"
                    font.family: "Sans"
                    font.pixelSize: upNextCard.fontBase * 0.15
                    font.bold: true
                    topPadding: 4 * ovlScale.safe
                }
                Text {
                    width: parent.width
                    elide: Text.ElideRight
                    text: "OK to play now · Back to cancel"
                    color: "#7e93b6"
                    font.family: "Sans"
                    font.pixelSize: upNextCard.fontBase * 0.095
                }
            }
        }
    }

    // Channel-entry digit overlay — top-right corner, classic
    // TV-remote style. Shows the live digit buffer as the user
    // types ("9", "90", "900") so they get visual feedback before
    // the channel actually changes. Cleared synchronously when
    // /channels/commit fires, so it disappears at the same moment
    // the new channel banner takes over the same corner — they
    // never visibly collide.
    Rectangle {
        id: channelDigitsOverlay
        objectName: "channelDigitsOverlay"
        z: 50
        visible: typeof overlayBridge !== "undefined" && overlayBridge.digitsVisible
        // Bottom-right corner per design decision 2026-05-01 — moved
        // from top-right to free that area for the new info banner
        // (and to keep the digit-entry feedback away from the
        // banner's channel-number badge).
        anchors.right: parent.right
        anchors.bottom: parent.bottom
        anchors.rightMargin: parent.width * 0.04
        anchors.bottomMargin: parent.height * 0.06
        color: "#cc000000"
        radius: 12 * ovlScale.safe
        border.color: "#33ffffff"
        border.width: 1
        width: digitsLabel.width + 36 * ovlScale.safe
        height: digitsLabel.height + 18 * ovlScale.safe
        opacity: visible ? 1.0 : 0.0
        Behavior on opacity { NumberAnimation { duration: 120 } }

        Text {
            id: digitsLabel
            anchors.centerIn: parent
            text: (typeof overlayBridge !== "undefined") ? overlayBridge.digitsBuffer : ""
            color: "white"
            font.family: "Sans"
            // Big, classic-TV-remote sized — proportional to player
            // height so it scales right on a 4K TV.
            font.pixelSize: parent.parent.height * 0.07
            font.bold: true
            renderType: root.overlayTextRender
        }
    }

    // CC toast — bottom-leading, brief confirmation after subtitle toggle.
    Rectangle {
        id: subtitlesToast
        objectName: "subtitlesToast"
        z: 50
        visible: typeof overlayBridge !== "undefined" && overlayBridge.subtitlesVisible
        anchors.left: parent.left
        anchors.bottom: parent.bottom
        anchors.leftMargin: parent.width * 0.04
        anchors.bottomMargin: parent.height * 0.06
        color: "#b8000000"
        radius: 14 * ovlScale.safe
        border.color: "#1fffffff"
        border.width: 1
        width: subtitlesToastRow.width + 36 * ovlScale.safe
        height: subtitlesToastRow.height + 24 * ovlScale.safe
        opacity: visible ? 1.0 : 0.0
        Behavior on opacity { NumberAnimation { duration: 180 } }

        // CC toast: text-only. The Mac player uses SF Symbol
        // captions.bubble which is a clean monochrome glyph; on
        // Linux the emoji equivalent renders as a colored box from
        // Noto Color Emoji. Cleaner to skip the icon and let the
        // "CC ON / OFF" label speak for itself, matching the Mac
        // overlay's visual weight (where the icon is small anyway).
        Text {
            id: subtitlesToastRow
            anchors.centerIn: parent
            text: {
                if (typeof overlayBridge === "undefined") return "";
                if (!overlayBridge.subtitlesOn) return "CC OFF";
                var lbl = overlayBridge.subtitlesTrackLabel;
                return lbl ? ("CC " + lbl.toUpperCase()) : "CC ON";
            }
            color: "white"
            font.pixelSize: 18 * ovlScale.safe
            font.bold: true
        }
    }

    // Volume bar — bottom-center, brief on every volume change.
    // Suppressed while the transport overlay is up so they don't
    // visually overlap (matches the Mac player's behavior).
    Rectangle {
        id: volumeOverlay
        objectName: "volumeOverlay"
        z: 50
        visible: (typeof overlayBridge !== "undefined")
                 && overlayBridge.volumeVisible
                 && !overlayBridge.transportVisible
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.bottom: parent.bottom
        anchors.bottomMargin: parent.height * 0.07
        width: parent.width * 0.40
        height: parent.height * 0.075
        color: "#b3000000"
        radius: 16 * ovlScale.safe
        border.color: "#1fffffff"
        border.width: 1
        opacity: visible ? 1.0 : 0.0
        Behavior on opacity { NumberAnimation { duration: 180 } }

        Row {
            anchors.fill: parent
            anchors.leftMargin: parent.width * 0.05
            anchors.rightMargin: parent.width * 0.05
            spacing: parent.width * 0.04
            // "VOL" label instead of a speaker emoji. Same reason as
            // the CC toast: Linux's Noto Color Emoji renders the
            // speaker with a colored background that doesn't match
            // the Mac player's monochrome SF Symbol look.
            Text {
                anchors.verticalCenter: parent.verticalCenter
                text: "VOL"
                color: "white"
                font.pixelSize: parent.parent.height * 0.30
                font.bold: true
            }
            Item {
                width: parent.width * 0.55
                height: parent.height * 0.18
                anchors.verticalCenter: parent.verticalCenter
                Rectangle {
                    anchors.fill: parent
                    color: "#2effffff"
                    radius: parent.height * 0.5
                }
                Rectangle {
                    height: parent.height
                    width: parent.width
                            * (typeof overlayBridge !== "undefined"
                                ? (overlayBridge.volumeMuted ? 0
                                    : Math.max(0, Math.min(100, overlayBridge.volumeLevel)) / 100.0)
                                : 0)
                    color: (typeof overlayBridge !== "undefined" && overlayBridge.volumeMuted)
                           ? "#59ffffff" : "white"
                    radius: parent.height * 0.5
                    Behavior on width { NumberAnimation { duration: 120 } }
                }
            }
            Text {
                anchors.verticalCenter: parent.verticalCenter
                text: (typeof overlayBridge !== "undefined" && overlayBridge.volumeMuted)
                      ? "MUTE"
                      : ((typeof overlayBridge !== "undefined")
                            ? overlayBridge.volumeLevel.toString() : "0")
                color: "white"
                font.pixelSize: parent.parent.height * 0.36
                font.bold: true
                width: parent.parent.height * 1.1
                horizontalAlignment: Text.AlignRight
            }
        }
    }

    // Transport scrubber — bottom-center during PPV playback, shown for
    // 3s after every play/pause toggle or seek. Bigger panel than the
    // volume bar; lives at z=51 so the volume bar (which is suppressed
    // anyway via its `!transportVisible` binding) couldn't draw on top.
    Rectangle {
        id: transportOverlay
        objectName: "transportOverlay"
        z: 51
        visible: typeof overlayBridge !== "undefined" && overlayBridge.transportVisible
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.bottom: parent.bottom
        anchors.bottomMargin: parent.height * 0.09
        width: parent.width * 0.55
        height: parent.height * 0.13
        color: "#b8000000"
        radius: 18 * ovlScale.safe
        border.color: "#1affffff"
        border.width: 1
        opacity: visible ? 1.0 : 0.0
        Behavior on opacity { NumberAnimation { duration: 200 } }

        // Seek-hint chip slot (top half)
        Rectangle {
            id: seekHintChip
            anchors.top: parent.top
            anchors.topMargin: parent.height * 0.10
            anchors.horizontalCenter: parent.horizontalCenter
            visible: (typeof overlayBridge !== "undefined")
                     && overlayBridge.transportSeekHint !== 0
            width: seekHintRow.width + 28 * ovlScale.safe
            height: parent.height * 0.28
            radius: height * 0.5
            color: "#2effffff"
            border.color: "#4dffffff"
            border.width: 1
            opacity: visible ? 1.0 : 0.0
            Behavior on opacity { NumberAnimation { duration: 150 } }

            Row {
                id: seekHintRow
                anchors.centerIn: parent
                spacing: 10 * ovlScale.safe
                // Font sizes tied to ovlScale (1.0 at 1080p) — the
                // earlier `parent.parent.parent.parent.height` chain
                // walked past the chip rectangle up to the player
                // root, so the font scaled with full screen height
                // and looked massive on 4K. Absolute pixel base
                // multiplied by ovlScale matches the rest of the
                // scrubber's sizing rules.
                // Two QtQuick.Shapes triangles instead of text glyphs.
                // Font-based icons either come out emoji-orange (▶)
                // or wider than the Mac SF Symbol equivalent (►).
                // Vector shapes render identically across platforms.
                //
                // Bindings reference IDs (seekArrowsItem.*) instead
                // of `parent.parent.*` because PathLine isn't a
                // real Item parent — its `parent` is the ShapePath,
                // which doesn't have width / forward properties.
                Item {
                    id: seekArrowsItem
                    width: 22 * ovlScale.safe
                    height: 14 * ovlScale.safe
                    anchors.verticalCenter: parent.verticalCenter
                    property bool forward: typeof overlayBridge !== "undefined"
                                           && overlayBridge.transportSeekHint > 0
                    Shape {
                        anchors.fill: parent
                        ShapePath {
                            strokeWidth: -1
                            fillColor: "white"
                            startX: seekArrowsItem.forward ? 0 : (seekArrowsItem.width * 0.45)
                            startY: 0
                            PathLine {
                                x: seekArrowsItem.forward ? (seekArrowsItem.width * 0.45) : 0
                                y: seekArrowsItem.height / 2
                            }
                            PathLine {
                                x: seekArrowsItem.forward ? 0 : (seekArrowsItem.width * 0.45)
                                y: seekArrowsItem.height
                            }
                            PathLine {
                                x: seekArrowsItem.forward ? 0 : (seekArrowsItem.width * 0.45)
                                y: 0
                            }
                        }
                        ShapePath {
                            strokeWidth: -1
                            fillColor: "white"
                            startX: seekArrowsItem.forward
                                ? (seekArrowsItem.width * 0.55) : seekArrowsItem.width
                            startY: 0
                            PathLine {
                                x: seekArrowsItem.forward
                                    ? seekArrowsItem.width : (seekArrowsItem.width * 0.55)
                                y: seekArrowsItem.height / 2
                            }
                            PathLine {
                                x: seekArrowsItem.forward
                                    ? (seekArrowsItem.width * 0.55) : seekArrowsItem.width
                                y: seekArrowsItem.height
                            }
                            PathLine {
                                x: seekArrowsItem.forward
                                    ? (seekArrowsItem.width * 0.55) : seekArrowsItem.width
                                y: 0
                            }
                        }
                    }
                }
                Text {
                    anchors.verticalCenter: parent.verticalCenter
                    text: {
                        if (typeof overlayBridge === "undefined") return "";
                        var s = overlayBridge.transportSeekHint;
                        if (s === 0) return "";
                        return (s > 0 ? "+" : "") + s + "s";
                    }
                    color: "white"
                    font.pixelSize: 13 * ovlScale.safe
                    font.bold: true
                }
            }
        }

        // Main scrubber row (bottom half)
        Row {
            anchors.bottom: parent.bottom
            anchors.bottomMargin: parent.height * 0.18
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.leftMargin: parent.width * 0.04
            anchors.rightMargin: parent.width * 0.04
            spacing: parent.width * 0.025
            // Play / pause icon: vector Shape triangle when playing,
            // two text bars (||) when paused. ❚❚ (U+275A) is text-
            // only across platforms so the pause case stays as Text.
            // Container Item gives the row a fixed slot regardless
            // of which child is visible. Bindings use the Shape's
            // own id rather than `parent.*` since PathLine's parent
            // chain doesn't reach the Item.
            Item {
                id: playPauseSlot
                anchors.verticalCenter: parent.verticalCenter
                width: parent.parent.height * 0.30
                height: parent.parent.height * 0.32
                property bool paused: typeof overlayBridge !== "undefined"
                                      && overlayBridge.transportPaused
                Shape {
                    id: playGlyph
                    anchors.centerIn: parent
                    width: playPauseSlot.height * 0.7
                    height: playPauseSlot.height * 0.7
                    visible: !playPauseSlot.paused
                    ShapePath {
                        strokeWidth: -1
                        fillColor: "white"
                        startX: 0; startY: 0
                        PathLine { x: playGlyph.width; y: playGlyph.height / 2 }
                        PathLine { x: 0; y: playGlyph.height }
                        PathLine { x: 0; y: 0 }
                    }
                }
                Text {
                    anchors.centerIn: parent
                    visible: playPauseSlot.paused
                    text: "❚❚"
                    color: "white"
                    font.family: "Sans"
                    font.pixelSize: playPauseSlot.height * 0.7
                    font.bold: true
                }
            }
            Text {
                id: transportElapsed
                anchors.verticalCenter: parent.verticalCenter
                text: {
                    if (typeof overlayBridge === "undefined") return "0:00";
                    var s = Math.max(0, Math.floor(overlayBridge.transportPosition));
                    var h = Math.floor(s / 3600);
                    var m = Math.floor((s % 3600) / 60);
                    var ss = s % 60;
                    var pad = function(n){ return n < 10 ? "0" + n : "" + n; };
                    return h > 0 ? (h + ":" + pad(m) + ":" + pad(ss))
                                 : (m + ":" + pad(ss));
                }
                color: "#f2ffffff"
                font.pixelSize: parent.parent.height * 0.18
                font.bold: true
                width: parent.parent.height * 0.85
            }
            Item {
                width: parent.width - parent.parent.height * 0.30
                       - parent.parent.height * 0.85 * 2
                       - parent.spacing * 3
                height: parent.parent.height * 0.07
                anchors.verticalCenter: parent.verticalCenter
                Rectangle {
                    anchors.fill: parent
                    color: "#2effffff"
                    radius: parent.height * 0.5
                }
                Rectangle {
                    height: parent.height
                    width: parent.width * (
                        typeof overlayBridge !== "undefined"
                        && overlayBridge.transportDuration > 0
                            ? Math.max(0, Math.min(1,
                                overlayBridge.transportPosition
                                    / overlayBridge.transportDuration))
                            : 0)
                    color: "white"
                    radius: parent.height * 0.5
                    Behavior on width { NumberAnimation { duration: 200 } }
                }
            }
            Text {
                id: transportRemaining
                anchors.verticalCenter: parent.verticalCenter
                text: {
                    if (typeof overlayBridge === "undefined") return "0:00";
                    var rem = Math.max(0,
                        overlayBridge.transportDuration - overlayBridge.transportPosition);
                    var s = Math.floor(rem);
                    var h = Math.floor(s / 3600);
                    var m = Math.floor((s % 3600) / 60);
                    var ss = s % 60;
                    var pad = function(n){ return n < 10 ? "0" + n : "" + n; };
                    return "-" + (h > 0 ? (h + ":" + pad(m) + ":" + pad(ss))
                                        : (m + ":" + pad(ss)));
                }
                color: "#b3ffffff"
                font.pixelSize: parent.parent.height * 0.18
                width: parent.parent.height * 0.85
                horizontalAlignment: Text.AlignRight
            }
        }
    }

    // ===================================================================
    // On-TV Settings overlay (Linux parity, L1: shell).
    //
    // Sofabaton Menu key → POST /player/settings/toggle → flips
    // SettingsState; settingsBridge.visible polls it. Right-side
    // glass card slides in over the (dimmed) playing channel — show
    // keeps playing behind it, same as the Mac overlay. z below the
    // adult-PIN gate (15) so a tune-time adult prompt still wins;
    // above content/web/transport. L1 is the shell + the section
    // rail (static placeholders); L2 wires d-pad nav, L3+ the real
    // section content. See backlog/linux_on_tv_settings.md.
    // ===================================================================
    // "Your Krevon server has an update" (2026-11-30). Shown when the
    // Guide or Settings opens, never over a show, until OK or Back
    // dismisses it (krevon/qt/server_notice.py; the tuner owns the keys
    // while it is up). Over the Settings panel when Settings is open,
    // centred on the guide otherwise. z above Settings (14) and the
    // adult gate (15).
    Rectangle {
        id: serverUpdateNotice
        objectName: "serverUpdateNotice"
        z: 16
        visible: typeof settingsBridge !== "undefined" && settingsBridge.noticeVisible
        property bool overSettings: typeof settingsBridge !== "undefined" && settingsBridge.visible
        property real panelWidth: Math.min(parent.width * 0.42, parent.height * 0.95)
        width: overSettings ? panelWidth * 0.88 : Math.min(parent.width * 0.46, parent.height * 0.9)
        height: noticeCol.implicitHeight + parent.height * 0.06
        x: overSettings ? (parent.width - panelWidth) + (panelWidth - width) / 2
                        : (parent.width - width) / 2
        y: (parent.height - height) / 2
        radius: parent.height * 0.014
        color: "#f50d1220"
        border.color: "#4a90e2"
        border.width: Math.max(2, parent.height * 0.002)

        Column {
            id: noticeCol
            anchors.left: parent.left
            anchors.right: parent.right
            anchors.verticalCenter: parent.verticalCenter
            anchors.margins: serverUpdateNotice.parent.height * 0.03
            spacing: serverUpdateNotice.parent.height * 0.016
            Text {
                width: parent.width
                text: typeof settingsBridge !== "undefined" ? settingsBridge.noticeTitle : ""
                color: "#ffffff"
                font.pixelSize: serverUpdateNotice.parent.height * 0.032
                font.bold: true
                wrapMode: Text.WordWrap
            }
            Text {
                width: parent.width
                text: typeof settingsBridge !== "undefined" ? settingsBridge.noticeText : ""
                color: "#d8ffffff"
                font.pixelSize: serverUpdateNotice.parent.height * 0.022
                lineHeight: 1.2
                wrapMode: Text.WordWrap
            }
            Text {
                width: parent.width
                text: typeof settingsBridge !== "undefined" ? settingsBridge.noticeHint : ""
                color: "#4a90e2"
                font.pixelSize: serverUpdateNotice.parent.height * 0.02
                font.family: "Geist Mono, monospace"
            }
        }
    }

    Item {
        id: settingsOverlay
        objectName: "settingsOverlay"
        anchors.fill: parent
        z: 14
        visible: typeof settingsBridge !== "undefined" && settingsBridge.visible
        focus: visible

        onVisibleChanged: if (visible) forceActiveFocus()

        // Esc / Menu-again closes (the Sofabaton Menu key also
        // toggles via the HTTP route; this handles QML focus + a
        // hardware keyboard during dev).
        Keys.onPressed: function (event) {
            if (event.key === Qt.Key_Escape) {
                event.accepted = true;
                if (typeof settingsBridge !== "undefined") settingsBridge.dismiss();
                return;
            }
            // A real keyboard types into the on-screen keyboard's box
            // (2026-12-03). Arrows still move its cursor through the
            // remote path; Enter is Done once something was typed.
            if (typeof settingsBridge !== "undefined" && settingsBridge.kbActive) {
                if (event.key === Qt.Key_Backspace) {
                    event.accepted = true;
                    settingsBridge.kbBackspace();
                } else if (event.key === Qt.Key_Return || event.key === Qt.Key_Enter) {
                    event.accepted = true;
                    settingsBridge.kbEnter();
                } else if (event.text && event.text.length > 0
                           && !(event.modifiers & (Qt.ControlModifier | Qt.AltModifier | Qt.MetaModifier))) {
                    event.accepted = true;
                    settingsBridge.kbType(event.text);
                }
            }
        }

        // Dimmed backdrop — the channel keeps playing faintly behind.
        Rectangle {
            anchors.fill: parent
            color: "#80000000"
        }

        // Right-side glass panel, slides in from the edge.
        Rectangle {
            id: settingsPanel
            width: Math.min(parent.width * 0.42, parent.height * 0.95)
            height: parent.height
            anchors.right: parent.right
            color: "#f50d1220"
            // Slide-in: off-screen right when hidden, flush when shown.
            x: settingsOverlay.visible ? (parent.width - width) : parent.width
            Behavior on x { NumberAnimation { duration: 220; easing.type: Easing.OutCubic } }

            // Section names — index order MUST match
            // settings_state.py's 8-section model + settings_bridge's
            // _build_section_rows. Software Update = disabled placeholder.
            property var sectionNames: ["This Player", "Channels",
                "Playback", "Bluetooth", "Emulator Cores", "Remote",
                "Diagnostics", "Software Update"]
            // Bind DIRECTLY off settingsBridge here (one hop) and
            // reference these in delegates. The earlier two-hop
            // indirection (panel.selIdx → delegate) wasn't tracking
            // the PySide int Property's NOTIFY for the Repeater
            // delegates even though `visible` (one hop, built-in
            // prop) did. Keeping these as panel properties but
            // making the delegate bindings read settingsBridge
            // directly (below) is the fix under test.
            readonly property int selIdx:
                (typeof settingsBridge !== "undefined")
                ? settingsBridge.selectedIndex : 0
            readonly property string zone:
                (typeof settingsBridge !== "undefined")
                ? settingsBridge.focusZone : "rail"

            Row {
                anchors.fill: parent

                // ---- Left rail ----
                Column {
                    id: railCol
                    width: settingsPanel.width * 0.46
                    height: parent.height
                    padding: settingsPanel.height * 0.045
                    spacing: settingsPanel.height * 0.006

                    Text {
                        text: "Settings"
                        color: "#ffffff"
                        font.pixelSize: settingsPanel.height * 0.036
                        font.bold: true
                        bottomPadding: settingsPanel.height * 0.004
                    }
                    Text {
                        text: "Menu to close"
                        color: "#80ffffff"
                        font.pixelSize: settingsPanel.height * 0.016
                        bottomPadding: settingsPanel.height * 0.018
                    }

                    Repeater {
                        model: settingsPanel.sectionNames
                        Rectangle {
                            // Read settingsBridge DIRECTLY in the
                            // delegate so each row tracks the PySide
                            // int Property's selectedIndexChanged
                            // NOTIFY itself (no panel-property hop).
                            property int curSel:
                                (typeof settingsBridge !== "undefined")
                                ? settingsBridge.selectedIndex : 0
                            property bool isSel: index === curSel
                            property string curZone:
                                (typeof settingsBridge !== "undefined")
                                ? settingsBridge.focusZone : "rail"
                            width: railCol.width - railCol.padding * 2
                            height: settingsPanel.height * 0.052
                            color: isSel ? "#1f4a90e2" : "transparent"
                            radius: settingsPanel.height * 0.008
                            Rectangle {
                                width: settingsPanel.height * 0.004
                                height: parent.height * 0.62
                                anchors.verticalCenter: parent.verticalCenter
                                anchors.left: parent.left
                                radius: width
                                color: "#4a90e2"
                                visible: parent.isSel
                                opacity: parent.curZone === "rail" ? 1.0 : 0.4
                            }
                            Text {
                                anchors.verticalCenter: parent.verticalCenter
                                anchors.left: parent.left
                                anchors.leftMargin: settingsPanel.height * 0.022
                                text: modelData
                                color: parent.isSel ? "#ffffff" : "#b0ffffff"
                                font.pixelSize: settingsPanel.height * 0.025
                                font.bold: parent.isSel
                            }
                        }
                    }
                }

                // ---- Right content pane (L3 fills these; L2 shows
                // the selected section name + a placeholder so the
                // rail↔content focus model is visible/testable). ----
                Rectangle {
                    id: contentPane
                    width: settingsPanel.width - railCol.width
                    height: parent.height
                    color: "#0affffff"
                    property real pad: settingsPanel.height * 0.045

                    // Part B: show the channel-lock keypad instead of
                    // the row list when Channels is selected and either
                    // still locked, or the keypad is actively driven
                    // (covers "set / change PIN" too).
                    property bool keypadShown:
                        (typeof settingsBridge !== "undefined")
                        && (settingsBridge.selectedIndex === 1)
                        && (settingsBridge.pinEntryActive
                            || (settingsBridge.channelLockRequired
                                && !settingsBridge.channelsUnlocked))

                    // L3b-2: the QWERTY keyboard is a centered modal
                    // at the settingsOverlay level (see kbModal); the
                    // rows just stay (dimmed) behind it.

                    // Fixed header (doesn't scroll).
                    Text {
                        id: contentTitle
                        x: contentPane.pad
                        y: contentPane.pad
                        text: settingsPanel.sectionNames[
                            (typeof settingsBridge !== "undefined")
                            ? settingsBridge.selectedIndex : 0]
                        color: "#ffffff"
                        font.pixelSize: settingsPanel.height * 0.034
                        font.bold: true
                    }
                    Rectangle {
                        id: contentRule
                        x: contentPane.pad
                        y: contentTitle.y + contentTitle.height
                           + settingsPanel.height * 0.014
                        width: contentPane.width - contentPane.pad * 2
                        height: 1; color: "#1affffff"
                    }

                    // Scrollable row list. ListView gives built-in
                    // scrolling + positionViewAtIndex for d-pad
                    // scroll-follow (the Mac SettingsRowList did the
                    // same with a ScrollViewReader). Channels can be
                    // longer than the screen.
                    // ---- Channel-lock keypad (Part B) ----
                    Column {
                        id: keypadView
                        visible: contentPane.keypadShown
                        x: contentPane.pad
                        y: contentRule.y + settingsPanel.height * 0.04
                        width: contentPane.width - contentPane.pad * 2
                        spacing: settingsPanel.height * 0.022

                        property bool live:
                            (typeof settingsBridge !== "undefined")
                            && settingsBridge.pinEntryActive
                        property string mode:
                            (typeof settingsBridge !== "undefined")
                            ? settingsBridge.pinMode : ""

                        Text {
                            text: keypadView.mode === "set"
                                  ? "Set channel-lock PIN"
                                  : "Enter channel-lock PIN"
                            color: "#ffffff"
                            font.pixelSize: settingsPanel.height * 0.028
                            font.bold: true
                        }
                        Text {
                            width: keypadView.width
                            wrapMode: Text.WordWrap
                            text: {
                                if (typeof settingsBridge !== "undefined"
                                    && settingsBridge.pinError)
                                    return "Wrong PIN — try again";
                                if (keypadView.mode === "set")
                                    return "Type a new PIN, then OK. "
                                         + "Empty + OK clears it.";
                                if (!keypadView.live)
                                    return "Press → or OK to enter the PIN";
                                return "Channels are locked on this player";
                            }
                            color: (typeof settingsBridge !== "undefined"
                                    && settingsBridge.pinError)
                                   ? "#ff8a80" : "#9affffff"
                            font.pixelSize: settingsPanel.height * 0.018
                        }
                        // PIN length dots
                        Row {
                            spacing: settingsPanel.height * 0.016
                            Repeater {
                                model: Math.max(4,
                                    (typeof settingsBridge !== "undefined")
                                    ? settingsBridge.pinBufferLen : 0)
                                delegate: Rectangle {
                                    width: settingsPanel.height * 0.026
                                    height: width
                                    radius: width / 2
                                    border.color: "#4a90e2"
                                    border.width: 2
                                    color: (index <
                                        ((typeof settingsBridge !== "undefined")
                                         ? settingsBridge.pinBufferLen : 0))
                                        ? "#ffffff" : "transparent"
                                }
                            }
                        }
                        // 3x4 keypad grid
                        Grid {
                            columns: 3
                            spacing: settingsPanel.height * 0.012
                            Repeater {
                                model: ["1","2","3","4","5","6",
                                        "7","8","9","⌫","0","OK"]
                                delegate: Rectangle {
                                    width: settingsPanel.height * 0.085
                                    height: settingsPanel.height * 0.062
                                    radius: settingsPanel.height * 0.008
                                    property bool focused:
                                        keypadView.live
                                        && (typeof settingsBridge !== "undefined")
                                        && settingsBridge.keypadIndex === index
                                    color: focused ? "#2f4a90e2" : "#14ffffff"
                                    border.color: focused ? "#4a90e2" : "#30ffffff"
                                    border.width: focused ? 2 : 1
                                    Text {
                                        anchors.centerIn: parent
                                        text: modelData
                                        color: "#ffffff"
                                        font.pixelSize: settingsPanel.height
                                            * (modelData === "OK" ? 0.022 : 0.028)
                                        font.bold: parent.focused
                                    }
                                }
                            }
                        }
                    }


                    ListView {
                        id: rowList
                        visible: !contentPane.keypadShown
                        x: contentPane.pad
                        y: contentRule.y + settingsPanel.height * 0.02
                        width: contentPane.width - contentPane.pad * 2
                        height: contentPane.height - y - contentPane.pad
                        clip: true
                        spacing: settingsPanel.height * 0.004
                        model: (typeof settingsBridge !== "undefined")
                               ? settingsBridge.sectionRows : []

                        // Map the focused actionable ordinal
                        // (bridge.contentIndex) → this list's model
                        // index, then keep it on screen. Bound to
                        // settingsBridge DIRECTLY (the L2 lesson).
                        function scrollToFocus() {
                            if (typeof settingsBridge === "undefined") return;
                            if (settingsBridge.focusZone !== "content") return;
                            var rows = settingsBridge.sectionRows;
                            for (var i = 0; i < rows.length; ++i) {
                                if (rows[i].actionablePos
                                    === settingsBridge.contentIndex) {
                                    positionViewAtIndex(i, ListView.Contain);
                                    return;
                                }
                            }
                        }
                        Connections {
                            target: (typeof settingsBridge !== "undefined")
                                    ? settingsBridge : null
                            function onContentIndexChanged() { rowList.scrollToFocus() }
                            function onFocusZoneChanged()    { rowList.scrollToFocus() }
                            function onSectionRowsChanged()  { rowList.positionViewAtBeginning() }
                        }

                        delegate: Rectangle {
                            property bool rowFocused:
                                (modelData.actionablePos >= 0)
                                && ((typeof settingsBridge !== "undefined")
                                    && settingsBridge.focusZone === "content")
                                && ((typeof settingsBridge !== "undefined")
                                    && settingsBridge.contentIndex
                                       === modelData.actionablePos)
                            width: rowList.width
                            height: dRowText.height + dStatusText.height
                                    + settingsPanel.height * 0.018
                            color: rowFocused ? "#1f4a90e2" : "transparent"
                            radius: settingsPanel.height * 0.008
                            Rectangle {
                                width: settingsPanel.height * 0.004
                                height: parent.height * 0.6
                                anchors.verticalCenter: parent.verticalCenter
                                anchors.left: parent.left
                                radius: width
                                color: "#4a90e2"
                                visible: parent.rowFocused
                            }
                            Column {
                                anchors.left: parent.left
                                anchors.leftMargin: settingsPanel.height * 0.018
                                anchors.verticalCenter: parent.verticalCenter
                                Text {
                                    id: dRowText
                                    text: modelData.title
                                    color: "#ffffff"
                                    font.pixelSize: settingsPanel.height * 0.022
                                    font.bold: true
                                }
                                Text {
                                    id: dStatusText
                                    text: modelData.status
                                    color: parent.parent.rowFocused
                                           ? "#d0ffffff" : "#9affffff"
                                    font.pixelSize: settingsPanel.height * 0.017
                                    wrapMode: Text.WordWrap
                                    width: rowList.width
                                           - settingsPanel.height * 0.03
                                }
                            }
                        }
                    }

                    Text {
                        visible: !contentPane.keypadShown
                                 && ((typeof settingsBridge === "undefined")
                                     || settingsBridge.sectionRows.length === 0)
                        x: contentPane.pad
                        y: rowList.y
                        width: contentPane.width - contentPane.pad * 2
                        wrapMode: Text.WordWrap
                        text: "Controls for this section arrive in a "
                              + "later L3 chunk. ↑ ↓ move the list, "
                              + "→ / OK enter, ← back."
                        color: "#80ffffff"
                        font.pixelSize: settingsPanel.height * 0.019
                    }
                }
            }
        }

        // ===================================================================
        // On-screen QWERTY keyboard — centered modal (L3b-2). Lifted
        // out of the narrow settings content pane so it's big and
        // readable like the Mac one. Grid MUST stay in sync with
        // settings_state.py's _KB_GRID. z above the panel.
        // ===================================================================
        Item {
            id: kbModal
            anchors.fill: parent
            z: 16
            visible: typeof settingsBridge !== "undefined"
                     && settingsBridge.kbActive

            Rectangle {            // dim the panel behind
                anchors.fill: parent
                color: "#cc000000"
            }

            Rectangle {
                id: kbCard
                anchors.centerIn: parent
                width: parent.width * 0.72
                height: parent.height * 0.6
                radius: parent.height * 0.018
                color: "#f50b1018"
                border.color: "#22ffffff"
                border.width: 1

                property real uh: parent.height   // unit height base
                property var kbGrid: [
                    [{k:"char",c:"1"},{k:"char",c:"2"},{k:"char",c:"3"},
                     {k:"char",c:"4"},{k:"char",c:"5"},{k:"char",c:"6"},
                     {k:"char",c:"7"},{k:"char",c:"8"},{k:"char",c:"9"},
                     {k:"char",c:"0"}],
                    [{k:"char",c:"q"},{k:"char",c:"w"},{k:"char",c:"e"},
                     {k:"char",c:"r"},{k:"char",c:"t"},{k:"char",c:"y"},
                     {k:"char",c:"u"},{k:"char",c:"i"},{k:"char",c:"o"},
                     {k:"char",c:"p"}],
                    [{k:"char",c:"a"},{k:"char",c:"s"},{k:"char",c:"d"},
                     {k:"char",c:"f"},{k:"char",c:"g"},{k:"char",c:"h"},
                     {k:"char",c:"j"},{k:"char",c:"k"},{k:"char",c:"l"}],
                    [{k:"shift",c:""},{k:"char",c:"z"},{k:"char",c:"x"},
                     {k:"char",c:"c"},{k:"char",c:"v"},{k:"char",c:"b"},
                     {k:"char",c:"n"},{k:"char",c:"m"},{k:"bs",c:""}],
                    [{k:"cancel",c:""},{k:"char",c:"."},{k:"char",c:":"},
                     {k:"char",c:"/"},{k:"char",c:"-"},{k:"space",c:""},
                     {k:"done",c:""}]
                ]
                function kw(kind) {
                    return kind === "space" ? 3
                         : (kind === "cancel" || kind === "done") ? 2
                         : (kind === "shift" || kind === "bs") ? 1.5
                         : 1;
                }
                property bool shifted:
                    typeof settingsBridge !== "undefined"
                    && settingsBridge.kbShift

                Column {
                    anchors.fill: parent
                    anchors.margins: kbCard.uh * 0.04
                    spacing: kbCard.uh * 0.022

                    Text {
                        text: typeof settingsBridge !== "undefined"
                              ? settingsBridge.kbTitle : ""
                        color: "#cfe0f5"
                        font.pixelSize: kbCard.uh * 0.026
                        font.bold: true
                    }
                    Rectangle {
                        width: parent.width
                        height: kbCard.uh * 0.062
                        radius: kbCard.uh * 0.008
                        color: "#16ffffff"
                        border.color: "#33ffffff"; border.width: 1
                        Text {
                            anchors.fill: parent
                            anchors.leftMargin: kbCard.uh * 0.016
                            verticalAlignment: Text.AlignVCenter
                            elide: Text.ElideLeft
                            text: typeof settingsBridge !== "undefined"
                                  ? settingsBridge.kbBuffer : ""
                            color: "#ffffff"
                            font.pixelSize: kbCard.uh * 0.032
                            font.bold: true
                        }
                    }
                    Text {
                        visible: typeof settingsBridge !== "undefined"
                                 && settingsBridge.kbError !== ""
                        width: parent.width
                        wrapMode: Text.WordWrap
                        text: typeof settingsBridge !== "undefined"
                              ? settingsBridge.kbError : ""
                        color: "#ff8a80"
                        font.pixelSize: kbCard.uh * 0.020
                    }

                    // key grid
                    Column {
                        id: kbRows
                        width: parent.width
                        spacing: kbCard.uh * 0.013
                        // 11 = heaviest row weight (row 4); subtract
                        // the digit row's 9 gaps so nothing overflows.
                        property real gap: kbCard.uh * 0.011
                        property real unit: (width - gap * 9) / 11

                        Repeater {
                            model: kbCard.kbGrid.length
                            delegate: Row {
                                property int rowIdx: index
                                anchors.horizontalCenter: parent.horizontalCenter
                                spacing: kbRows.gap
                                Repeater {
                                    model: kbCard.kbGrid[rowIdx]
                                    delegate: Rectangle {
                                        property var cell: modelData
                                        property bool focused:
                                            typeof settingsBridge !== "undefined"
                                            && settingsBridge.kbRow === rowIdx
                                            && settingsBridge.kbCol === index
                                        width: kbRows.unit * kbCard.kw(cell.k)
                                               + kbRows.gap
                                                 * (kbCard.kw(cell.k) - 1)
                                        height: kbCard.uh * 0.072
                                        radius: kbCard.uh * 0.008
                                        color: focused ? "#4a90e2"
                                             : (cell.k === "shift"
                                                && kbCard.shifted)
                                               ? "#3affffff" : "#16ffffff"
                                        border.color: focused
                                            ? "#9fc8f5" : "#2cffffff"
                                        border.width: 1
                                        Text {
                                            anchors.centerIn: parent
                                            text: {
                                                if (cell.k === "char")
                                                    return kbCard.shifted
                                                        ? cell.c.toUpperCase()
                                                        : cell.c;
                                                if (cell.k === "bs") return "⌫";
                                                if (cell.k === "shift") return "⇧";
                                                if (cell.k === "space") return "space";
                                                if (cell.k === "done") return "Done";
                                                if (cell.k === "cancel") return "Cancel";
                                                return "";
                                            }
                                            color: focused ? "#06121f" : "#e8eef7"
                                            font.pixelSize: kbCard.uh
                                                * ((cell.k === "char"
                                                    || cell.k === "bs"
                                                    || cell.k === "shift")
                                                   ? 0.030 : 0.022)
                                            font.bold: focused
                                        }
                                    }
                                }
                            }
                        }
                    }

                    Text {
                        anchors.horizontalCenter: parent.horizontalCenter
                        text: "↑↓←→ move · OK select · Back cancels"
                        color: "#70ffffff"
                        font.pixelSize: kbCard.uh * 0.018
                    }
                }
            }
        }
    }

    // ---- Windows desktop: Window / Quit buttons and the keys hint ------
    // Shown when the mouse moves, in full screen and in a window
    // (DesktopControls hides them again after 3 seconds still), above every
    // other layer. The first one says "Full screen" in a window.
    Row {
        id: desktopButtons
        z: 200
        anchors.top: parent.top
        anchors.right: parent.right
        anchors.margins: 18
        spacing: 10
        visible: opacity > 0
        // In a window too, so getting back to full screen needs no key
        // (2026-12-04: "shouldnt rely on function keys people will
        // forget").
        opacity: root.desktopControlsVisible ? 1 : 0
        Behavior on opacity { NumberAnimation { duration: 180 } }

        Repeater {
            model: [ { label: "Window", action: "window" },
                     { label: "Quit",   action: "quit" } ]
            delegate: Rectangle {
                height: 40
                width: buttonText.implicitWidth + 36
                radius: height / 2
                color: buttonArea.containsMouse ? "#2f6fe4" : "#e015181f"
                border.width: 1
                border.color: "#40ffffff"
                Text {
                    id: buttonText
                    anchors.centerIn: parent
                    text: modelData.action === "window"
                          ? (root.desktopFullScreen ? "Window" : "Full screen")
                          : modelData.label
                    color: "white"
                    font.pixelSize: 16
                    font.weight: Font.DemiBold
                    renderType: root.overlayTextRender
                }
                MouseArea {
                    id: buttonArea
                    anchors.fill: parent
                    hoverEnabled: true
                    cursorShape: Qt.PointingHandCursor
                    onClicked: {
                        if (modelData.action === "window")
                            desktopControls.toggleFullScreen()
                        else
                            desktopControls.quit()
                    }
                }
            }
        }
    }

    Rectangle {
        id: desktopHint
        z: 199
        anchors.top: parent.top
        anchors.horizontalCenter: parent.horizontalCenter
        anchors.topMargin: 18
        height: 40
        width: hintText.implicitWidth + 40
        radius: height / 2
        color: "#e015181f"
        border.width: 1
        border.color: "#40ffffff"
        visible: opacity > 0
        opacity: root.desktopFullScreen && root.desktopHintVisible ? 1 : 0
        Behavior on opacity { NumberAnimation { duration: 400 } }
        Text {
            id: hintText
            anchors.centerIn: parent
            text: "F11  for a window   \u00b7   Alt+F4  to quit   \u00b7   or move the mouse"
            color: "white"
            font.pixelSize: 15
            renderType: root.overlayTextRender
        }
    }
}

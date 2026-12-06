//
//  PairingOverlayView.swift
//  KrevonPlayer
//
//  "Pair this TV" card (2026-11-28). Shown while this TV waits for an
//  admin to approve it on the Krevon server, or was declined — and
//  only when the server REQUIRES pairing (PairingAgent.cardVisible).
//  Centered over a dimmed picture: an unpaired TV has nothing to play
//  from the server anyway. Mac counterpart of the Linux QML
//  `pairingOverlay` (krevon/qt/qml/Player.qml) — same wording, same
//  palette (#0b0d12 dim, #161a22 card, #7c9cff code).
//
//  Display-only: nothing is typed on the TV. The admin checks the
//  code against the server's Clients page and approves there; the
//  card goes away on the agent's next poll.
//

import SwiftUI
import AppKit  // NSFont, to measure the message line

struct PairingOverlayView: View {
    /// `.waiting` or `.denied` — the two states with a card.
    let status: PairingAgent.Status
    let name: String
    let code: String

    private var denied: Bool { status == .denied }

    private var message: String {
        denied
            ? "The request was declined on your Krevon server. This TV will ask again in a few minutes."
            : "On your Krevon server's page, open Server → Health and approve “\(name)”."
    }

    /// Width of `message` on one line. The card hugs a short message
    /// and wraps a long one at half the screen, like the Linux card
    /// (`Math.min(implicitWidth, width * 0.5)`); SwiftUI has no direct
    /// "natural width, capped" for wrapping text, so measure it.
    private func messageWidth(fontSize: CGFloat, cap: CGFloat) -> CGFloat {
        let natural = (message as NSString).size(
            withAttributes: [.font: NSFont.systemFont(ofSize: fontSize)]).width
        return min(ceil(natural) + 2, cap)
    }

    var body: some View {
        GeometryReader { geo in
            // 1.0 at 1080p, 2.0 at 4K; floored so a small dev window
            // stays legible. Same rule as the Linux card (ovlScale.safe).
            let s = max(0.85, geo.size.height / 1080)
            ZStack {
                Color(red: 0x0b / 255, green: 0x0d / 255, blue: 0x12 / 255)
                    .opacity(0.80)

                VStack(spacing: 14 * s) {
                    Text(denied ? "This TV was not approved" : "Pair this TV")
                        .font(.system(size: 34 * s, weight: .bold))
                        .foregroundStyle(.white)

                    Text(message)
                        .font(.system(size: 20 * s))
                        .foregroundStyle(Color(red: 0xc9 / 255, green: 0xce / 255, blue: 0xd9 / 255))
                        .multilineTextAlignment(.center)
                        .frame(width: messageWidth(fontSize: 20 * s,
                                                   cap: geo.size.width * 0.5))
                        .fixedSize(horizontal: false, vertical: true)

                    if !denied {
                        if !code.isEmpty {
                            Text(code)
                                .font(.system(size: 72 * s, weight: .bold))
                                .tracking(10 * s)
                                // tracking trails the last digit too;
                                // lead by the same so the code sits centered
                                .padding(.leading, 10 * s)
                                .foregroundStyle(Color(red: 0x7c / 255, green: 0x9c / 255, blue: 1.0))
                        }
                        Text("Check that the server shows this same code.")
                            .font(.system(size: 16 * s))
                            .foregroundStyle(Color(red: 0x8b / 255, green: 0x93 / 255, blue: 0xa3 / 255))
                    }
                }
                .padding(.horizontal, geo.size.width * 0.04)
                .padding(.vertical, geo.size.height * 0.045)
                .background(
                    RoundedRectangle(cornerRadius: 18 * s)
                        .fill(Color(red: 0x16 / 255, green: 0x1a / 255, blue: 0x22 / 255)
                            .opacity(0.95))
                )
                .overlay(
                    RoundedRectangle(cornerRadius: 18 * s)
                        .strokeBorder(Color.white.opacity(0.20), lineWidth: 1)
                )
            }
            .frame(width: geo.size.width, height: geo.size.height)
        }
        .ignoresSafeArea()
        // Never eats a click or a key: the setup wizard and the on-TV
        // Settings stay fully usable while this is up.
        .allowsHitTesting(false)
    }
}

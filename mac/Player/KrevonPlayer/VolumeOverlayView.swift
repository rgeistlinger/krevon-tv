//
//  VolumeOverlayView.swift
//  KrevonPlayer
//
//  Bottom-of-screen volume indicator that fades in on a volume
//  change and out 1.2s later. Driven by PlayerState.volumeOverlay
//  which the /player/volume/* HTTP routes set after each adjust.
//
//  Replaces the macOS system HUD (which we suppress for the
//  Sofabaton U2's Vol− to keep OS chrome out of the player's
//  field of view). Single source of truth = the player itself.
//
//  Sizing is viewport-proportional via `screenHeight` — derived
//  from a GeometryReader at the ContentView mount point. Same
//  formula as the Linux Qt overlays so a 4K TV gets a readable
//  panel instead of a tiny dev-MacBook-sized one.
//

import SwiftUI

struct VolumeOverlayView: View {
    let level: Int        // 0–100
    let muted: Bool
    let screenHeight: CGFloat

    /// Baseline = 1080p. Floored to keep small dev windows readable.
    private var s: CGFloat { max(0.85, screenHeight / 1080) }

    var body: some View {
        HStack(spacing: 16 * s) {
            Image(systemName: muted ? "speaker.slash.fill" : iconForLevel(level))
                .font(.system(size: 24 * s, weight: .medium))
                .foregroundStyle(.white)
                .frame(width: 30 * s)

            // Bar
            GeometryReader { geo in
                ZStack(alignment: .leading) {
                    RoundedRectangle(cornerRadius: 4 * s)
                        .fill(.white.opacity(0.18))
                    RoundedRectangle(cornerRadius: 4 * s)
                        .fill(muted ? Color.white.opacity(0.35) : .white)
                        .frame(width: geo.size.width * CGFloat(muted ? 0 : level) / 100)
                        .animation(.easeOut(duration: 0.15), value: level)
                        .animation(.easeOut(duration: 0.15), value: muted)
                }
            }
            .frame(height: 8 * s)

            // Numeric
            Text(muted ? "MUTE" : "\(level)")
                .font(.system(size: 18 * s, weight: .semibold, design: .rounded))
                .foregroundStyle(.white)
                .monospacedDigit()
                .frame(width: 60 * s, alignment: .trailing)
        }
        .padding(.horizontal, 24 * s)
        .padding(.vertical, 14 * s)
        .background(
            RoundedRectangle(cornerRadius: 14 * s)
                .fill(.black.opacity(0.7))
                .overlay(
                    RoundedRectangle(cornerRadius: 14 * s)
                        .stroke(.white.opacity(0.12), lineWidth: 1)
                )
        )
        .frame(maxWidth: 460 * s)
        .shadow(color: .black.opacity(0.4), radius: 14 * s, x: 0, y: 4 * s)
    }

    private func iconForLevel(_ level: Int) -> String {
        switch level {
        case 0:        return "speaker.fill"
        case 1...33:   return "speaker.wave.1.fill"
        case 34...66:  return "speaker.wave.2.fill"
        default:       return "speaker.wave.3.fill"
        }
    }
}

#Preview {
    ZStack {
        Color.black
        VStack(spacing: 16) {
            VolumeOverlayView(level: 0, muted: false, screenHeight: 1080)
            VolumeOverlayView(level: 25, muted: false, screenHeight: 1080)
            VolumeOverlayView(level: 50, muted: false, screenHeight: 1080)
            VolumeOverlayView(level: 80, muted: false, screenHeight: 1080)
            VolumeOverlayView(level: 50, muted: true, screenHeight: 1080)
        }
    }
    .frame(width: 1200, height: 900)
}

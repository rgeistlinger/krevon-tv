//
//  TransportOverlayView.swift
//  KrevonPlayer
//
//  Apple-TV-style scrubber overlay shown during PPV movie playback
//  whenever the user touches transport (play/pause toggle, FF/RW
//  seek). Driven by PlayerState.transportOverlay; auto-hidden by
//  PlayerState's 3s clear task. A separate seek-hint chip flashes
//  in the corner on each ±15s seek so the user feels the action
//  even when the new position is too close to the old one to be
//  visible on the bar.
//
//  Sizing scales with the player window via `screenHeight` so a 4K
//  TV gets a readable scrubber instead of a tiny bar.
//

import SwiftUI

struct TransportOverlayView: View {
    let paused: Bool
    let positionSeconds: Double
    let durationSeconds: Double
    let seekHint: PlayerState.SeekHint?
    let screenHeight: CGFloat

    private var s: CGFloat { max(0.85, screenHeight / 1080) }

    private var progress: Double {
        guard durationSeconds > 0 else { return 0 }
        return min(1, max(0, positionSeconds / durationSeconds))
    }

    var body: some View {
        VStack(spacing: 12 * s) {
            // Seek-hint chip, slot reserved so the panel doesn't
            // jump vertically when it appears/disappears.
            ZStack {
                if let hint = seekHint {
                    SeekHintChip(seconds: hint.seconds, scale: s)
                        .id(hint.id)
                        .transition(.opacity.combined(with: .scale(scale: 0.92)))
                }
            }
            .frame(height: 32 * s)

            HStack(spacing: 18 * s) {
                Image(systemName: paused ? "pause.fill" : "play.fill")
                    .font(.system(size: 22 * s, weight: .bold))
                    .foregroundStyle(.white)
                    .frame(width: 28 * s)

                Text(formatTime(positionSeconds))
                    .font(.system(size: 14 * s, weight: .medium, design: .rounded))
                    .foregroundStyle(.white.opacity(0.95))
                    .monospacedDigit()
                    .frame(width: 68 * s, alignment: .leading)

                GeometryReader { geo in
                    ZStack(alignment: .leading) {
                        Capsule()
                            .fill(.white.opacity(0.18))
                        Capsule()
                            .fill(.white)
                            .frame(width: geo.size.width * progress)
                            .animation(.easeOut(duration: 0.2), value: progress)
                        // Knob at the head of the fill
                        Circle()
                            .fill(.white)
                            .frame(width: 12 * s, height: 12 * s)
                            .offset(x: max(0, geo.size.width * progress - 6 * s))
                            .shadow(color: .black.opacity(0.4), radius: 2 * s)
                            .animation(.easeOut(duration: 0.2), value: progress)
                    }
                }
                .frame(height: 6 * s)

                Text("-" + formatTime(max(0, durationSeconds - positionSeconds)))
                    .font(.system(size: 14 * s, weight: .medium, design: .rounded))
                    .foregroundStyle(.white.opacity(0.7))
                    .monospacedDigit()
                    .frame(width: 68 * s, alignment: .trailing)
            }
        }
        .padding(.horizontal, 28 * s)
        .padding(.vertical, 18 * s)
        .background(
            RoundedRectangle(cornerRadius: 16 * s)
                .fill(.black.opacity(0.72))
                .overlay(
                    RoundedRectangle(cornerRadius: 16 * s)
                        .stroke(.white.opacity(0.10), lineWidth: 1)
                )
        )
        .frame(maxWidth: 760 * s)
        .shadow(color: .black.opacity(0.4), radius: 18 * s, x: 0, y: 6 * s)
        .animation(.easeInOut(duration: 0.2), value: seekHint?.id)
    }

    private func formatTime(_ seconds: Double) -> String {
        let total = Int(seconds.rounded())
        let h = total / 3600
        let m = (total % 3600) / 60
        let s = total % 60
        if h > 0 {
            return String(format: "%d:%02d:%02d", h, m, s)
        }
        return String(format: "%d:%02d", m, s)
    }
}

private struct SeekHintChip: View {
    let seconds: Int
    let scale: CGFloat

    private var arrows: String {
        seconds >= 0 ? "▶▶" : "◂◂"
    }

    private var label: String {
        let abs = abs(seconds)
        return seconds >= 0 ? "+\(abs)s" : "-\(abs)s"
    }

    var body: some View {
        HStack(spacing: 8 * scale) {
            Text(arrows)
                .font(.system(size: 16 * scale, weight: .bold))
            Text(label)
                .font(.system(size: 14 * scale, weight: .semibold, design: .rounded))
                .monospacedDigit()
        }
        .foregroundStyle(.white)
        .padding(.horizontal, 12 * scale)
        .padding(.vertical, 6 * scale)
        .background(
            Capsule()
                .fill(.white.opacity(0.18))
                .overlay(Capsule().stroke(.white.opacity(0.3), lineWidth: 1))
        )
    }
}

#Preview {
    ZStack {
        Color.black
        VStack(spacing: 24) {
            TransportOverlayView(
                paused: false,
                positionSeconds: 65,
                durationSeconds: 5400,
                seekHint: nil,
                screenHeight: 1080
            )
            TransportOverlayView(
                paused: true,
                positionSeconds: 1830,
                durationSeconds: 5400,
                seekHint: PlayerState.SeekHint(seconds: 15, id: UUID()),
                screenHeight: 1080
            )
            TransportOverlayView(
                paused: false,
                positionSeconds: 4200,
                durationSeconds: 5400,
                seekHint: PlayerState.SeekHint(seconds: -15, id: UUID()),
                screenHeight: 1080
            )
        }
        .padding()
    }
    .frame(width: 1280, height: 800)
}

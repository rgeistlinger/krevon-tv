//
//  SubtitlesToastView.swift
//  KrevonPlayer
//
//  Brief "CC ON / OFF" confirmation that fades in for ~1.2s after
//  every /player/subtitles/toggle. Same purpose as the volume
//  overlay: give in-app feedback for an action that has no native
//  macOS HUD when triggered from a TV-remote button. Mounted in
//  ContentView's overlay stack near the bottom-leading corner so
//  it doesn't compete with the centered transport scrubber or the
//  bottom-centered volume bar.
//
//  Sizing scales with the player window via `screenHeight` so a 4K
//  TV gets a readable toast instead of a postage stamp.
//

import SwiftUI

struct SubtitlesToastView: View {
    let on: Bool
    let trackLabel: String?
    var none = false
    let screenHeight: CGFloat

    private var s: CGFloat { max(0.85, screenHeight / 1080) }

    private var label: String {
        if none { return "NO SUBTITLES" }
        if !on { return "CC OFF" }
        if let track = trackLabel, !track.isEmpty { return "CC \(track.uppercased())" }
        return "CC ON"
    }

    var body: some View {
        HStack(spacing: 10 * s) {
            Image(systemName: on ? "captions.bubble.fill" : "captions.bubble")
                .font(.system(size: 18 * s, weight: .medium))
                .foregroundStyle(.white)
            Text(label)
                .font(.system(size: 15 * s, weight: .semibold, design: .rounded))
                .foregroundStyle(.white)
        }
        .padding(.horizontal, 16 * s)
        .padding(.vertical, 10 * s)
        .background(
            RoundedRectangle(cornerRadius: 12 * s)
                .fill(.black.opacity(0.72))
                .overlay(
                    RoundedRectangle(cornerRadius: 12 * s)
                        .stroke(.white.opacity(0.12), lineWidth: 1)
                )
        )
        .shadow(color: .black.opacity(0.4), radius: 12 * s, x: 0, y: 4 * s)
    }
}

#Preview {
    ZStack {
        Color.black
        VStack(spacing: 16) {
            SubtitlesToastView(on: true, trackLabel: nil, screenHeight: 1080)
            SubtitlesToastView(on: true, trackLabel: "english", screenHeight: 1080)
            SubtitlesToastView(on: false, trackLabel: nil, screenHeight: 1080)
        }
    }
    .frame(width: 400, height: 300)
}

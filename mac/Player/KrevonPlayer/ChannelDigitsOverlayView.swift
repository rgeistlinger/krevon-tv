//
//  ChannelDigitsOverlayView.swift
//  KrevonPlayer
//
//  Top-right "live channel-entry" indicator. As the user presses
//  digits on the TV remote we show the running buffer ("9", "90",
//  "900") so they get classic-TV-remote visual feedback before
//  the channel actually changes. ChannelInputBuffer.commit hides
//  it synchronously so it disappears the moment the new channel
//  banner takes over the same corner — no visual collision.
//

import SwiftUI

struct ChannelDigitsOverlayView: View {
    let buffer: String
    let screenHeight: CGFloat

    private var s: CGFloat { max(0.85, screenHeight / 1080) }

    var body: some View {
        Text(buffer)
            .font(.system(size: 48 * s, weight: .black, design: .rounded))
            .monospacedDigit()
            .foregroundStyle(.white)
            .padding(.horizontal, 24 * s)
            .padding(.vertical, 12 * s)
            .background(
                RoundedRectangle(cornerRadius: 14 * s)
                    .fill(.black.opacity(0.78))
                    .overlay(
                        RoundedRectangle(cornerRadius: 14 * s)
                            .stroke(.white.opacity(0.20), lineWidth: 1)
                    )
            )
            .shadow(color: .black.opacity(0.5), radius: 14 * s, x: 0, y: 4 * s)
    }
}

#Preview {
    ZStack {
        Color.black
        VStack(alignment: .trailing, spacing: 16) {
            ChannelDigitsOverlayView(buffer: "9", screenHeight: 1080)
            ChannelDigitsOverlayView(buffer: "90", screenHeight: 1080)
            ChannelDigitsOverlayView(buffer: "900", screenHeight: 1080)
            ChannelDigitsOverlayView(buffer: "1299", screenHeight: 1080)
        }
        .frame(maxWidth: .infinity, alignment: .trailing)
        .padding()
    }
    .frame(width: 1280, height: 720)
}

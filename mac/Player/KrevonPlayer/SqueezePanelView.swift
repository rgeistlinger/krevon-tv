//
//  SqueezePanelView.swift
//  KrevonPlayer
//
//  Squeezed end credits on a live channel (station squeeze_credits,
//  2026-10-06): PlaybackController moves the picture into the credits
//  box with mpv margins (VideoPlayer.squeezeBox — it fills the right
//  column, divider to screen edge) when a programme's credits roll;
//  this view is the Coming Up Next promo in the big space on the left
//  (channel badge, the next show's still / episode / time, the next
//  two LATER) and the channel logo under the box: the show's credits
//  in the smaller box, the coming-up bumper in the bigger space.
//  Mac counterpart of the Linux QML squeezePanel — same
//  geometry and colors.
//
//  Driven by PlayerState.squeeze; ContentView shows it while non-nil.
//

import SwiftUI

struct SqueezePanelView: View {
    let squeeze: PlayerState.Squeeze
    let screenHeight: CGFloat
    let screenWidth: CGFloat

    /// Where the promo ends and the credits column begins.
    private let split: CGFloat = 0.53

    private static func rgb(_ hex: UInt32) -> Color {
        Color(red: Double((hex >> 16) & 0xff) / 255,
              green: Double((hex >> 8) & 0xff) / 255,
              blue: Double(hex & 0xff) / 255)
    }
    private let accent = rgb(0x3ea6ff)
    private let columnBg = rgb(0x081428)

    var body: some View {
        let w = screenWidth, h = screenHeight
        let box = VideoPlayer.squeezeBox
        let boxX = w * box.left, boxY = h * box.top
        let boxW = w * (1 - box.left - box.right)
        let boxH = h * (1 - box.top - box.bottom)
        ZStack(alignment: .topLeading) {
            // Background everywhere except the credits box.
            LinearGradient(colors: [Self.rgb(0x10234a), Self.rgb(0x060f1f)],
                           startPoint: .top, endPoint: .bottom)
                .frame(width: w * split, height: h)
            columnBg.frame(width: w * (1 - split), height: boxY)
                .offset(x: w * split)
            columnBg.frame(width: w * (1 - split), height: h - boxY - boxH)
                .offset(x: w * split, y: boxY + boxH)
            columnBg.frame(width: max(0, boxX - w * split), height: boxH)
                .offset(x: w * split, y: boxY)
            columnBg.frame(width: max(0, w - boxX - boxW), height: boxH)
                .offset(x: boxX + boxW, y: boxY)

            promo
                .frame(width: w * (split - 0.09), height: h * 0.85, alignment: .topLeading)
                .offset(x: w * 0.05, y: h * 0.08)

            // Under the credits box: the channel, as big as the space allows.
            logo
                .frame(width: boxW * 0.80, height: (h - boxY - boxH) * 0.60)
                .frame(width: boxW, height: h - boxY - boxH)
                .offset(x: boxX, y: boxY + boxH)
        }
        .frame(width: w, height: h, alignment: .topLeading)
    }

    // MARK: - The promo (left)

    private var promo: some View {
        let w = screenWidth, h = screenHeight
        return VStack(alignment: .leading, spacing: h * 0.022) {
            HStack(spacing: w * 0.012) {
                if squeeze.channelNumber > 0 {
                    Text("\(squeeze.channelNumber)")
                        .font(.system(size: h * 0.040, weight: .bold))
                        .foregroundStyle(.white)
                        .frame(width: h * 0.07, height: h * 0.07)
                        .overlay(RoundedRectangle(cornerRadius: 8)
                            .strokeBorder(accent, lineWidth: 3))
                }
                Text("COMING UP NEXT")
                    .font(.system(size: h * 0.045, weight: .bold))
                    .tracking(2)
                    .foregroundStyle(accent)
            }

            HStack(alignment: .center, spacing: w * 0.02) {
                if let url = squeeze.stillURL {
                    AsyncImage(url: url) { phase in
                        if let img = phase.image {
                            img.resizable().aspectRatio(contentMode: .fill)
                        } else {
                            Self.rgb(0x16203a)
                        }
                    }
                    .frame(width: w * 0.19, height: w * 0.19 * 9 / 16)
                    .clipShape(RoundedRectangle(cornerRadius: 8))
                }
                VStack(alignment: .leading, spacing: h * 0.012) {
                    Text(squeeze.showTitle)
                        .font(.system(size: h * 0.058, weight: .bold))
                        .foregroundStyle(.white)
                        .lineLimit(2)
                    if !squeeze.episodeLine.isEmpty {
                        Text(squeeze.episodeLine)
                            .font(.system(size: h * 0.032))
                            .foregroundStyle(Self.rgb(0xcdd8ee))
                            .lineLimit(2)
                    }
                    Text(squeeze.startsAt.isEmpty ? "Right after this" : squeeze.startsAt)
                        .font(.system(size: h * 0.034, weight: .bold))
                        .foregroundStyle(accent)
                }
                .frame(maxWidth: .infinity, alignment: .leading)
            }

            if !squeeze.later.isEmpty {
                Rectangle().fill(Self.rgb(0x26406e)).frame(height: 2)
                Text("LATER")
                    .font(.system(size: h * 0.026, weight: .bold))
                    .tracking(2.5)
                    .foregroundStyle(Self.rgb(0x8fa6c8))
                    .padding(.top, h * 0.008)
                    .padding(.bottom, h * 0.008)
                // the next two, time over show over episode (2026-10-06)
                VStack(alignment: .leading, spacing: h * 0.04) {
                    ForEach(squeeze.later.prefix(2), id: \.self) { item in
                        VStack(alignment: .leading, spacing: 0) {
                            Text(item.time)
                                .font(.system(size: h * 0.034, weight: .bold))
                                .foregroundStyle(accent)
                            Text(item.title)
                                .font(.system(size: h * 0.054, weight: .bold))
                                .foregroundStyle(.white)
                                .lineLimit(1)
                                .truncationMode(.tail)
                            if !item.episodeLine.isEmpty {
                                Text(item.episodeLine)
                                    .font(.system(size: h * 0.030))
                                    .foregroundStyle(Self.rgb(0xcdd8ee))
                                    .lineLimit(1)
                                    .truncationMode(.tail)
                            }
                        }
                    }
                }
            }
        }
    }

    // MARK: - The channel (under the box)

    @ViewBuilder
    private var logo: some View {
        let name = Text(squeeze.networkName)
            .font(.system(size: screenHeight * 0.055, weight: .bold))
            .foregroundStyle(.white)
        if let url = squeeze.channelLogoURL {
            AsyncImage(url: url) { phase in
                if let img = phase.image {
                    img.resizable().aspectRatio(contentMode: .fit)
                } else {
                    name
                }
            }
        } else {
            name
        }
    }
}


/// "Coming up next" over a Station ID (2026-12-04): a thin bar, COMING UP
/// NEXT, the programme and the time it starts — the same corner the Linux
/// player draws (Player.qml comingUpCorner), sized for 1080p and scaled.
struct ComingUpCornerView: View {
    let comingUp: PlayerState.ComingUp
    let screenHeight: CGFloat
    let screenWidth: CGFloat

    var body: some View {
        let u = screenHeight / 1080
        let label = Color(red: 159 / 255, green: 202 / 255, blue: 1)
        VStack(alignment: .leading, spacing: 6 * u) {
            Text("COMING UP NEXT")
                .font(.system(size: 17 * u, weight: .bold))
                .tracking(4 * u)
                .foregroundColor(label)
            HStack(alignment: .firstTextBaseline, spacing: 14 * u) {
                Text(comingUp.showTitle)
                    .font(.system(size: 34 * u, weight: .semibold))
                    .foregroundColor(.white)
                    .lineLimit(1)
                    .truncationMode(.tail)
                if !comingUp.startsAt.isEmpty {
                    Text("\u{00B7}  \(comingUp.startsAt)")
                        .font(.system(size: 26 * u))
                        .foregroundColor(.white.opacity(0.7))
                        .lineLimit(1)
                        .layoutPriority(1)
                }
            }
            // A long title is cut short rather than running under the
            // channel name; the time stays right after it.
            .frame(maxWidth: screenWidth * 0.45, alignment: .leading)
        }
        .padding(.leading, 22 * u)
        .overlay(alignment: .leading) {
            RoundedRectangle(cornerRadius: 2.5 * u)
                .fill(label)
                .frame(width: 5 * u)
        }
    }
}


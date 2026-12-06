//
//  UpNextOverlayView.swift
//  KrevonPlayer
//
//  Netflix-style "Up Next" countdown card shown as a TV Shows episode
//  ends, just before the next one auto-plays. Bottom-right of the
//  screen: the next episode's still + show / S?E? / title + a
//  "Playing in N…" tick + the cancel/skip hint. Mac counterpart of the
//  Linux Qt player's upNextCard QML component, so both surfaces share
//  visual language (dark blue card, 16:9 still, S?E? line).
//
//  Driven by PlayerState.upNext; ContentView shows it while non-nil.
//  The countdown number lives in upNext.secondsRemaining, decremented
//  once per second by PlaybackController's timer task — the view's
//  identity (.id(upNext.id)) is stable across those updates so the
//  number ticks in place rather than re-fading every second.
//

import SwiftUI

struct UpNextOverlayView: View {
    let upNext: PlayerState.UpNext
    let screenHeight: CGFloat
    let screenWidth: CGFloat

    private var s: CGFloat { max(0.85, screenHeight / 1080) }
    // Card geometry, settled 2026-09-28 (matches the Linux QML card):
    // WIDTH (0.42) fixes truncation, HEIGHT (0.23) lets the five-line
    // stack sit comfortably, and the FONTS pin to a 0.20-height base
    // (fontBase) so growing the box for clearance doesn't just grow
    // the text into the new space — height and type are decoupled.
    private var cardHeight: CGFloat { screenHeight * 0.23 }
    private var cardWidth: CGFloat { screenWidth * 0.42 }
    private var fontBase: CGFloat { screenHeight * 0.20 }
    // The still fits INSIDE the card's padding — at full card height
    // it overflowed the rounded rect and stole another 32pt of width.
    private var stillHeight: CGFloat { cardHeight - 32 * s }

    var body: some View {
        HStack(spacing: 22 * s) {
            // Next episode's still (16:9), left.
            if let url = upNext.stillURL {
                AsyncImage(url: url) { phase in
                    switch phase {
                    case .success(let image):
                        image.resizable().aspectRatio(contentMode: .fill)
                    default:
                        // Loading / error: a neutral fill (#16203a).
                        Color(red: 22/255, green: 32/255, blue: 58/255)
                    }
                }
                .frame(width: stillHeight * (16.0 / 9.0), height: stillHeight)
                .clipped()
                .clipShape(RoundedRectangle(cornerRadius: 8 * s, style: .continuous))
            }

            // Text column, right.
            VStack(alignment: .leading, spacing: 5 * s) {
                Text("UP NEXT")
                    .font(.system(size: fontBase * 0.10, weight: .bold))
                    .tracking(2.0)
                    .foregroundStyle(Color(red: 0.56, green: 0.65, blue: 0.78))

                Text(upNext.showTitle)
                    .font(.system(size: fontBase * 0.20, weight: .bold))
                    .foregroundStyle(.white)
                    .lineLimit(1)
                    .truncationMode(.tail)

                if let line = episodeLine {
                    Text(line)
                        .font(.system(size: fontBase * 0.13))
                        .foregroundStyle(Color(red: 0.80, green: 0.85, blue: 0.93))
                        .lineLimit(1)
                        .truncationMode(.tail)
                }

                Text(playingInText)
                    .font(.system(size: fontBase * 0.15, weight: .bold))
                    .foregroundStyle(.white)
                    .lineLimit(1)
                    .truncationMode(.tail)
                    .padding(.top, 4 * s)

                Text("OK to play now · Back to cancel")
                    .font(.system(size: fontBase * 0.095))
                    .foregroundStyle(Color(red: 0.49, green: 0.58, blue: 0.71))
                    .lineLimit(1)
                    .truncationMode(.tail)
            }
            .frame(maxWidth: .infinity, alignment: .leading)
        }
        .padding(.horizontal, 22 * s)
        .padding(.vertical, 16 * s)
        .frame(width: cardWidth, height: cardHeight)
        .background(
            RoundedRectangle(cornerRadius: 14 * s, style: .continuous)
                .fill(Color(red: 10/255, green: 20/255, blue: 40/255).opacity(0.93))
                .overlay(
                    RoundedRectangle(cornerRadius: 14 * s, style: .continuous)
                        .stroke(Color.white.opacity(0.20), lineWidth: 1)
                )
        )
        .padding(.trailing, screenWidth * 0.05)
        .padding(.bottom, screenHeight * 0.08)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottomTrailing)
        .id(upNext.id)            // re-fires the fade only on a NEW card
        .transition(.opacity)
    }

    private var episodeLine: String? {
        let season = upNext.seasonNumber
        let episode = upNext.episodeNumber
        let t = upNext.episodeTitle.trimmingCharacters(in: .whitespaces)
        var prefix = ""
        if season > 0 && episode > 0 { prefix = "S\(season) E\(episode)" }
        if !prefix.isEmpty && !t.isEmpty { return "\(prefix) — \(t)" }
        if !prefix.isEmpty { return prefix }
        if !t.isEmpty { return t }
        return nil
    }

    private var playingInText: String {
        let n = upNext.secondsRemaining
        return "Playing in \(n) " + (n == 1 ? "second…" : "seconds…")
    }
}


/// "Skip Intro" pill — bottom-left while playback sits inside the
/// episode's detected intro window (media segments Phase 1b). OK on
/// the remote seeks past the intro; the pill vanishes on its own when
/// the window passes. Visual sibling of the Up Next card and the
/// Linux QML skipIntroPill.
struct SkipIntroPillView: View {
    let screenHeight: CGFloat
    let screenWidth: CGFloat
    var kind: String = "intro"

    private var s: CGFloat { max(0.85, screenHeight / 1080) }
    private var pillHeight: CGFloat { screenHeight * 0.062 }

    var body: some View {
        HStack(spacing: 12 * s) {
            Text(kind == "recap" ? "⏭  Skip recap" : "⏭  Skip intro")
                .font(.system(size: pillHeight * 0.42, weight: .bold))
                .foregroundStyle(.white)
            Text("OK")
                .font(.system(size: pillHeight * 0.34, weight: .bold))
                .foregroundStyle(Color(red: 0.49, green: 0.58, blue: 0.71))
        }
        .padding(.horizontal, 22 * s)
        .frame(height: pillHeight)
        .background(
            Capsule(style: .continuous)
                .fill(Color(red: 10/255, green: 20/255, blue: 40/255).opacity(0.93))
                .overlay(Capsule(style: .continuous)
                    .stroke(Color.white.opacity(0.20), lineWidth: 1))
        )
        .padding(.leading, screenWidth * 0.05)
        .padding(.bottom, screenHeight * 0.08)
    }
}

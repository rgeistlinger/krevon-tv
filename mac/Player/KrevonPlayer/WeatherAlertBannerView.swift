//
//  WeatherAlertBannerView.swift
//  KrevonPlayer
//
//  Bottom-strip severe-weather interrupt banner. Mac counterpart of
//  the Linux QML `wxAlertBanner`. Shown over ANY channel while an NWS
//  Severe/Extreme alert is active for the configured location; the
//  channel keeps playing behind it. Dismissed with the remote Back
//  (AppDelegate → PlayerState.dismissWeatherAlert).
//

import SwiftUI

struct WeatherAlertBannerView: View {
    let alert: PlayerState.WeatherAlert
    let screenHeight: CGFloat

    private var s: CGFloat { max(0.85, screenHeight / 1080) }
    private var bannerHeight: CGFloat { screenHeight * 0.092 }
    private var isExtreme: Bool { alert.severity == "Extreme" }

    // Extreme = red, Severe = amber. Matches the Linux QML palette
    // (#ff3b30 / #ff9500 accent over a dark wash).
    private var accent: Color {
        isExtreme ? Color(red: 1.0, green: 0.23, blue: 0.19)
                   : Color(red: 1.0, green: 0.58, blue: 0.0)
    }
    private var wash: Color {
        isExtreme ? Color(red: 0.10, green: 0.0, blue: 0.0).opacity(0.80)
                   : Color(red: 0.14, green: 0.08, blue: 0.0).opacity(0.80)
    }

    var body: some View {
        ZStack(alignment: .bottomTrailing) {
            wash

            VStack(spacing: 0) {
                accent.frame(height: max(3, bannerHeight * 0.06))
                Spacer(minLength: 0)
            }

            HStack(alignment: .center, spacing: bannerHeight * 0.28) {
                Text("⚠")
                    .font(.system(size: bannerHeight * 0.42, weight: .bold))
                    .foregroundStyle(isExtreme
                        ? Color(red: 1.0, green: 0.41, blue: 0.38)
                        : Color(red: 1.0, green: 0.72, blue: 0.30))

                VStack(alignment: .leading, spacing: bannerHeight * 0.05) {
                    Text(alert.event)
                        .font(.system(size: bannerHeight * 0.30, weight: .bold))
                        .foregroundStyle(.white)
                        .lineLimit(1)
                    if !alert.headline.isEmpty {
                        Text(alert.headline)
                            .font(.system(size: bannerHeight * 0.20))
                            .foregroundStyle(Color.white.opacity(0.90))
                            .lineLimit(1)
                    }
                }
                Spacer(minLength: 0)
            }
            .padding(.horizontal, bannerHeight * 0.34)

            Text("Back to dismiss")
                .font(.system(size: bannerHeight * 0.15))
                .foregroundStyle(Color.white.opacity(0.5))
                .padding(.trailing, bannerHeight * 0.20)
                .padding(.bottom, bannerHeight * 0.10)
        }
        .frame(height: bannerHeight)
        .frame(maxWidth: .infinity, maxHeight: .infinity, alignment: .bottom)
    }
}

//
//  ComingUpCornerView.swift
//  KrevonPlayer — shared with the Apple TV / iPhone app (TV/)
//
//  "Coming up next" over a Station ID: the lower-left corner names the
//  programme that follows the gap and when it starts. Mac counterpart of
//  the Linux QML comingUpCorner. The Apple TV app compiles this same file.
//

import SwiftUI

/// What the corner says.
struct ComingUpModel: Equatable {
    var showTitle: String
    var startsAt: String
}

/// "Coming up next" over a Station ID (2026-12-04): a thin bar, COMING UP
/// NEXT, the programme and the time it starts — the same corner the Linux
/// player draws (Player.qml comingUpCorner), sized for 1080p and scaled.
struct ComingUpCornerView: View {
    let comingUp: ComingUpModel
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

//
//  MusicVideoStrapView.swift
//  KrevonPlayer
//
//  Renders the server-rendered MTV-style music-video info strap (a
//  transparent lower-third PNG) over the video. The PNG is rendered at the
//  video's content aspect; .scaledToFit() inside the full-screen frame
//  centers it exactly where the broadcast frame puts the picture (4:3
//  pillarboxed / 16:9 full), so the lower-third lines up. Mac counterpart
//  of the Linux QML `mvStrap` Image overlay.
//

import SwiftUI

struct MusicVideoStrapView: View {
    let url: URL

    var body: some View {
        AsyncImage(url: url) { phase in
            switch phase {
            case .success(let image):
                image
                    .resizable()
                    .scaledToFit()
                    .frame(maxWidth: .infinity, maxHeight: .infinity)
            default:
                Color.clear
            }
        }
        .allowsHitTesting(false)
    }
}

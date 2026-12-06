// swift-tools-version: 6.0
// Krevon Server for the Mac: a menu-bar app that runs the Krevon server
// (the same Python code as the Docker image) from inside the app, keeps
// it running and lets its owner open the portal. build-app.sh puts the
// app together with its Python, the server's code and its tools.
import PackageDescription

let package = Package(
    name: "KrevonServer",
    platforms: [.macOS(.v15)],
    targets: [
        .executableTarget(
            name: "KrevonServer",
            path: "Sources/KrevonServer",
            swiftSettings: [.swiftLanguageMode(.v6)]
        ),
    ]
)

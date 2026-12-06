//
//  Places.swift
//  Krevon Server
//
//  Where everything is. Inside the app (read-only, signed): the Python
//  runtime, the server's code and its tools (ffmpeg, ffprobe, mpv).
//  Outside it: the folder the server runs in (confs/, runtime/ — its
//  database and settings), its log and Python's byte-code cache.
//
//  For trying the app before it is packaged, KREVON_SERVER_PYTHON and
//  KREVON_SERVER_CODE point it at a Python and a checkout instead.
//

import Foundation

enum Places {

    static let appName = "Krevon Server"

    /// Contents/Resources of the app.
    static var resources: URL {
        Bundle.main.resourceURL ?? URL(fileURLWithPath: Bundle.main.bundlePath)
    }

    /// The Python that runs the server.
    static var python: URL {
        if let dev = ProcessInfo.processInfo.environment["KREVON_SERVER_PYTHON"], !dev.isEmpty {
            return URL(fileURLWithPath: dev)
        }
        return resources.appendingPathComponent("python/bin/python3")
    }

    /// The server's code (headless_server.py and krevon/).
    static var code: URL {
        if let dev = ProcessInfo.processInfo.environment["KREVON_SERVER_CODE"], !dev.isEmpty {
            return URL(fileURLWithPath: dev)
        }
        return resources.appendingPathComponent("krevon")
    }

    /// ffmpeg, ffprobe, mpv and the rest (KREVON_TOOLS_DIR).
    static var tools: URL {
        resources.appendingPathComponent("tools/bin")
    }

    /// tesseract's English model (TESSDATA_PREFIX): tesseract only knows
    /// the folder it was built for, and the app can be anywhere.
    static var tessdata: URL {
        resources.appendingPathComponent("tools/share/tessdata")
    }

    /// ~/Library/Application Support/Krevon Server — confs/ and runtime/.
    static var data: URL {
        let base = FileManager.default.urls(for: .applicationSupportDirectory, in: .userDomainMask)[0]
        return base.appendingPathComponent(appName, isDirectory: true)
    }

    /// ~/Library/Logs/Krevon Server/server.log
    static var logFolder: URL {
        let lib = FileManager.default.urls(for: .libraryDirectory, in: .userDomainMask)[0]
        return lib.appendingPathComponent("Logs/\(appName)", isDirectory: true)
    }

    static var log: URL { logFolder.appendingPathComponent("server.log") }

    /// Python writes its byte-code here: the app itself is read-only.
    static var pycache: URL {
        let caches = FileManager.default.urls(for: .cachesDirectory, in: .userDomainMask)[0]
        return caches.appendingPathComponent("\(appName)/pycache", isDirectory: true)
    }

    static func makeFolders() {
        for url in [data, logFolder, pycache] {
            try? FileManager.default.createDirectory(at: url, withIntermediateDirectories: true)
        }
    }

    /// The port in confs/main_config.json, 7979 before setup.
    static func configuredPort() -> Int {
        let url = data.appendingPathComponent("confs/main_config.json")
        guard let raw = try? Data(contentsOf: url),
              let obj = try? JSONSerialization.jsonObject(with: raw) as? [String: Any],
              let port = obj["server_port"] as? Int, (1024...65535).contains(port)
        else { return 7979 }
        return port
    }
}

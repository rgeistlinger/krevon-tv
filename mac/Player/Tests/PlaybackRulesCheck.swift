// Checks for Player/KrevonPlayer/PlaybackRules.swift. Not part of the
// app: tools/test-playback-rules.sh compiles the two files together and
// runs them (the project has no test target).

import Foundation

var failures = 0
func check(_ ok: Bool, _ what: String, line: Int = #line) {
    if ok { print("ok   \(what)") } else { failures += 1; print("FAIL \(what) (line \(line))") }
}

// --- ListEndGate --------------------------------------------------------

do {
    // On-demand A -> on-demand B: the idle from stopping A arrives after
    // B's list was queued (entry ids: A was 7, B is 8).
    var g = ListEndGate()
    g.begin(firstEntryId: 8)
    check(!g.idleEndsList, "idle from the previous file's stop does not end the new list")
    g.fileStarted(entryId: 7)
    check(!g.idleEndsList, "a late start of an entry from the old list does not arm it")
    g.fileStarted(entryId: 8)
    check(g.idleEndsList, "after the new file starts, idle ends the list (real end or drop)")
}
do {
    // Block of several clips: a later entry starting also counts.
    var g = ListEndGate()
    g.begin(firstEntryId: 20)
    g.fileStarted(entryId: 23)
    check(g.idleEndsList, "any entry of the current list arms it")
    g.begin(firstEntryId: 40)
    check(!g.idleEndsList, "begin() disarms for the next list")
}
do {
    // Entry id could not be read: the first start after begin() counts.
    var g = ListEndGate()
    g.begin(firstEntryId: nil)
    check(!g.idleEndsList, "unknown id: idle before any start is ignored")
    g.fileStarted(entryId: 3)
    check(g.idleEndsList, "unknown id: a start after begin() arms it")
}

// --- MediaPaths.libraryPath ---------------------------------------------

let kitchen = "http://192.168.1.10:7979/media/stream/media/TV%20Shows/The_Kitchen/Season%201/The%20Kitchen%20-%20S01E01%20-%20Episode%201.webm"
check(MediaPaths.libraryPath(forClip: kitchen) == "media/TV Shows/The_Kitchen/Season 1/The Kitchen - S01E01 - Episode 1.webm",
      "stream URL -> library_entries.path (decoded)")
check(MediaPaths.libraryPath(forClip: "https://home.example/media/stream/media/Movies/A%20%5BYTS%5D.mkv?x=1#t=2") == "media/Movies/A [YTS].mkv",
      "https, brackets, query and fragment")
check(MediaPaths.libraryPath(forClip: "/app/media/Movies/X.mkv") == "/app/media/Movies/X.mkv",
      "an /app/ realpath is returned as is")
check(MediaPaths.libraryPath(forClip: "/Users/x/Library/Application Support/KrevonPlayer/runtime/screens/a.mp4") == "/Users/x/Library/Application Support/KrevonPlayer/runtime/screens/a.mp4",
      "a local file is returned as is")
check(MediaPaths.libraryPath(forClip: "") == nil, "empty -> nil")
check(MediaPaths.libraryPath(forClip: "http://h/media/stream/") == nil, "nothing after the marker -> nil")

// --- OffAirWatch --------------------------------------------------------

do {
    let now = Date(timeIntervalSince1970: 1_000_000)
    check(OffAirWatch.delay(blockEnd: now.addingTimeInterval(20), now: now) == 20.5,
          "off air: look again just after the block ends")
    check(OffAirWatch.delay(blockEnd: now.addingTimeInterval(2 * 3600), now: now) == OffAirWatch.recheck,
          "off air: a long block is still checked every minute (a sync can add a programme)")
    check(OffAirWatch.delay(blockEnd: now.addingTimeInterval(-30), now: now) == 1,
          "off air: a block already over is checked again at once, not in the past")
    check(OffAirWatch.delay(blockEnd: nil, now: now) == OffAirWatch.recheck,
          "off air: no block (a gap) -> the minute recheck")
    check(OffAirWatch.step(stillShowing: true, programmeOn: true) == .loadProgramme,
          "off air: a programme on -> load it")
    check(OffAirWatch.step(stillShowing: true, programmeOn: false) == .keepWaiting,
          "off air: still off air -> keep the screen, ask again")
    check(OffAirWatch.step(stillShowing: false, programmeOn: true) == .stop,
          "off air: the viewer tuned away -> the watch ends, nothing is loaded")
}

print(failures == 0 ? "all checks passed" : "\(failures) check(s) FAILED")
exit(failures == 0 ? 0 : 1)

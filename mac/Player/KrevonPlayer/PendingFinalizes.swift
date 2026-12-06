//
//  PendingFinalizes.swift
//  KrevonPlayer
//
//  Offline-safe queue for PPV finalize-watch calls. If master is
//  unreachable when a movie ends or the user backs out, we'd otherwise
//  permanently lose the refund opportunity (Mac player has no second
//  chance to apply the grace-period rule). This module persists the
//  failed call as JSON and drains the queue whenever we successfully
//  reach master again.
//
//  Linux equivalent: the `ppv_pending_finalizes` SQLite table in
//  krevon/ppv_credit_io.py. Mac doesn't have SQLite plumbed in this app
//  yet and finalize calls are rare (only on master outages), so a
//  small JSON file is the right tool — no schema, no migrations,
//  trivially inspectable in Finder for debugging.
//
//  File: ~/Library/Application Support/KrevonPlayer/pending_finalizes.json
//
//      {
//          "entries": [
//              {
//                  "filename": "Buffalo 66 (1998)...mkv",
//                  "watched_seconds": 124.7,
//                  "queued_at": "2026-04-18T18:42:11Z"
//              }
//          ]
//      }
//
//  Concurrency: this is an actor so concurrent enqueues / drains are
//  serialized. Drain is best-effort — if master is still down when
//  we try to flush, entries stay queued and we try again later.
//

import Foundation

actor PendingFinalizes {
    static let shared = PendingFinalizes()

    /// One pending finalize-watch call. `queued_at` is informational
    /// (lets you see in the JSON file how old a stuck entry is); master
    /// only consumes filename + watched_seconds.
    struct Entry: Codable {
        let filename: String
        let watched_seconds: Double
        let queued_at: Date
    }

    private struct Wrapper: Codable {
        var entries: [Entry]
    }

    private var entries: [Entry] = []

    /// Load any persisted entries synchronously at construction time.
    /// Earlier this was lazy via an `ensureLoaded` flag, but two
    /// concurrent first-touchers (e.g. enqueue and drain firing at
    /// roughly the same moment on cold start) could both observe
    /// `loaded=false`, both attempt to load, and racily set the flag.
    /// Benign in practice — same file, same bytes — but violates the
    /// actor invariant that internal state mutations are linearizable.
    /// Loading in init removes the race entirely: by the time anything
    /// can call into the actor, `entries` is already populated.
    private init() {
        guard let data = try? Data(contentsOf: Storage.pendingFinalizesFile),
              let wrapper = try? JSONDecoder().decode(Wrapper.self, from: data) else {
            return
        }
        entries = wrapper.entries
        if !entries.isEmpty {
            NSLog("%@", "[PendingFinalizes] loaded \(entries.count) pending from disk")
        }
    }

    // MARK: - Public API

    /// Append an entry and persist immediately. Called from
    /// PlaybackController.finalizePPVIfActive (durably) before the
    /// network attempt — drain() removes successful posts.
    func enqueue(filename: String, watchedSeconds: Double) {
        let entry = Entry(filename: filename, watched_seconds: watchedSeconds, queued_at: Date())
        entries.append(entry)
        persist()
        NSLog("%@", "[PendingFinalizes] enqueued: \(filename) @ \(Int(watchedSeconds))s (queue depth=\(entries.count))")
    }

    /// Try to send all queued entries to master. Removes entries that
    /// succeed (HTTP 2xx); leaves the rest for next time. Called:
    ///   - on app start (drain anything left over from a crash/outage)
    ///   - after a successful live finalize (proves master is reachable
    ///     again, so it's a good moment to flush the backlog)
    /// Best-effort: returns silently if master isn't configured or any
    /// remaining attempts fail. The next drain call picks up where we
    /// left off.
    func drain() async {
        guard !entries.isEmpty else { return }

        guard let masterBase = SettingsStore.shared.current.masterURL,
              !masterBase.isEmpty,
              let url = URL(string: "\(masterBase)/ppv/credits/finalize-watch") else {
            return
        }

        // Snapshot the entries we'll process. The for-loop awaits inside
        // postOne — at each await point, another actor-scheduled call
        // (enqueue) can run and append new entries to self.entries. If we
        // simply did `entries = remaining` at the end, those newly-enqueued
        // entries would be silently dropped (overwritten by remaining,
        // which only tracks the original snapshot's failures).
        // Fix: identify original entries by a (filename, queued_at)
        // fingerprint, and at the end keep [original failures] + [newly
        // enqueued during drain].
        let originalSnapshot = entries
        let originalFingerprints: Set<String> = Set(originalSnapshot.map { fingerprint(for: $0) })

        NSLog("%@", "[PendingFinalizes] draining queue (depth=\(originalSnapshot.count))")
        var failedOriginals: [Entry] = []
        for entry in originalSnapshot {
            let succeeded = await postOne(url: url, entry: entry)
            if !succeeded {
                failedOriginals.append(entry)
            }
        }
        // entries may now contain newly-enqueued items added during the
        // awaits above — preserve them.
        let newlyEnqueued = entries.filter { !originalFingerprints.contains(fingerprint(for: $0)) }
        entries = failedOriginals + newlyEnqueued
        persist()
        NSLog("%@", "[PendingFinalizes] drain done (depth=\(entries.count), kept \(newlyEnqueued.count) added during drain)")
    }

    /// Stable per-entry identifier used to distinguish original-snapshot
    /// entries from those enqueued mid-drain. queued_at is set with the
    /// system clock at enqueue() time, so collisions would require two
    /// enqueues for the same filename within sub-millisecond resolution
    /// — vanishingly unlikely in this app's actual usage (one finalize
    /// per movie watch).
    private func fingerprint(for entry: Entry) -> String {
        return "\(entry.filename)|\(entry.queued_at.timeIntervalSince1970)"
    }

    // MARK: - Internals

    /// POST a single entry. Returns true on HTTP 2xx so the caller can
    /// drop it from the queue. Any exception or non-2xx → false (stays
    /// queued).
    private func postOne(url: URL, entry: Entry) async -> Bool {
        var req = URLRequest(url: url)
        req.httpMethod = "POST"
        req.setValue("application/json", forHTTPHeaderField: "Content-Type")
        req.timeoutInterval = 10
        let body: [String: Any] = [
            "filename": entry.filename,
            "watched_seconds": entry.watched_seconds,
        ]
        req.httpBody = try? JSONSerialization.data(withJSONObject: body)

        do {
            let (_, response) = try await URLSession.shared.masterData(for: req)
            let status = (response as? HTTPURLResponse)?.statusCode ?? 0
            if (200..<300).contains(status) {
                NSLog("%@", "[PendingFinalizes] replayed OK: \(entry.filename) (\(Int(entry.watched_seconds))s)")
                return true
            } else {
                NSLog("%@", "[PendingFinalizes] replay rejected (\(status)): \(entry.filename)")
                return false
            }
        } catch {
            NSLog("%@", "[PendingFinalizes] replay failed: \(entry.filename) — \(error.localizedDescription)")
            return false
        }
    }

    /// Atomic write of the current queue. Called after every mutation
    /// (enqueue + drain) so we never leave a partial file.
    private func persist() {
        let wrapper = Wrapper(entries: entries)
        let encoder = JSONEncoder()
        encoder.outputFormatting = [.prettyPrinted, .sortedKeys]
        encoder.dateEncodingStrategy = .iso8601
        guard let data = try? encoder.encode(wrapper) else {
            NSLog("[PendingFinalizes] WARNING: encode failed, queue not persisted")
            return
        }
        do {
            try data.write(to: Storage.pendingFinalizesFile, options: .atomic)
        } catch {
            NSLog("%@", "[PendingFinalizes] WARNING: write failed: \(error.localizedDescription)")
        }
    }
}

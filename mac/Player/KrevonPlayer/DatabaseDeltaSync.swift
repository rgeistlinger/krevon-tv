//
//  DatabaseDeltaSync.swift
//  KrevonPlayer
//
//  Sync the database by downloading only the blocks that changed.
//
//  This Mac used to download the server's whole database on every sync
//  (hundreds of MB, every hour) to pick up a few kilobytes of real
//  change. Now:
//
//    1. The server takes a snapshot and publishes a MANIFEST: the
//       snapshot's size, a SHA-256 of the whole file and a short hash
//       of every 4 KiB block.
//    2. This Mac hashes the database file it already has, block by
//       block. Every block whose hash matches the manifest is copied
//       locally; only the rest are fetched.
//    3. The assembled file must match the manifest's SHA-256 exactly —
//       so it is byte-for-byte the server's snapshot, however it was
//       put together. If anything is off (a block request fails, the
//       snapshot expired, the checksum differs) MasterSync does the
//       full download instead.
//
//  Nothing here knows about tables or SQL: it is "rsync for one file",
//  which is why it cannot produce a wrong database — only a slower sync.
//
//  Mac counterpart of the server's krevon/db_delta.py and the Linux
//  player's _download_db_by_delta. This file is only the mechanics: the
//  two HTTP calls come in as closures (MasterClient.dbManifest /
//  dbBlocks), the result is written to a temp file, and MasterSync
//  swaps it in exactly as it does a full download. The live database is
//  only ever read here.
//
//  On APFS the new file starts as a clone of the old one and only the
//  changed blocks are written into it (`patchClone`, 2026-11-30): a sync
//  used to write the whole ~700 MB file every hour.
//
//  No WAL checkpoint first (the Linux player does one): nothing on the
//  Mac writes to its database — it is replaced as a whole file by each
//  sync — so the main file is always the complete, current content.
//

import Foundation
import CryptoKit

enum DatabaseDeltaSync {

    /// The per-block hash this Mac asks the server for: the first 8
    /// bytes of SHA-256. (The server's default is BLAKE2b, which
    /// CryptoKit does not have.) A block hash only SELECTS blocks; the
    /// whole-file SHA-256 is what proves the result.
    static let blockHash = "sha256t8"
    private static let digestSize = 8

    /// Above this share of changed blocks a delta saves little: just
    /// download. Same figure as the server's FULL_DOWNLOAD_ABOVE.
    static let fullDownloadAbove = 0.85

    /// Blocks asked for per request — 16 MiB of answer at the usual
    /// 4 KiB block, so one answer sits comfortably in memory however
    /// much of the file changed.
    static let blocksPerRequest = 4096

    /// What a finished delta cost. Encoded into the sync result with
    /// the same keys the Linux player reports under `db_delta`.
    struct Stats: Codable, Sendable, Equatable {
        var fetchedBytes: Int
        var totalBytes: Int
        var blocksFetched: Int
        var blocksTotal: Int
        /// The new file was a clone of the old one with only the changed
        /// blocks written (`patchClone`), not a whole new file.
        var patchedClone: Bool? = nil
    }

    /// Why a delta was not used. None of these is a fault to alarm
    /// anyone with — the full download covers every one of them — so
    /// the descriptions are worded for a single informational log line.
    enum Failure: Error, CustomStringConvertible, Equatable {
        case noLocalDatabase
        /// The manifest route answered 404: a server from before delta sync.
        case notOffered
        case unsupportedHash(String)
        case malformedManifest(String)
        case mostlyChanged(needed: Int, total: Int)
        /// The block route answered 410: the server no longer has the
        /// snapshot the manifest described.
        case snapshotExpired
        case wrongLength(expected: Int, got: Int)
        case blockMismatch(Int)
        case checksumMismatch
        case wrongSize(expected: Int, got: Int)

        var description: String {
            switch self {
            case .noLocalDatabase:
                return "no local database yet"
            case .notOffered:
                return "the server has no delta sync"
            case .unsupportedHash(let name):
                return "the server's block hash is \(name), not \(DatabaseDeltaSync.blockHash)"
            case .malformedManifest(let why):
                return "the manifest is malformed: \(why)"
            case .mostlyChanged(let needed, let total):
                return "\(needed) of \(total) blocks changed"
            case .snapshotExpired:
                return "the server's snapshot expired"
            case .wrongLength(let expected, let got):
                return "a block request returned \(got) bytes, expected \(expected)"
            case .blockMismatch(let index):
                return "block \(index) is not what the manifest says"
            case .checksumMismatch:
                return "the assembled file does not match the snapshot checksum"
            case .wrongSize(let expected, let got):
                return "the assembled file is \(got) bytes, expected \(expected)"
            }
        }
    }

    // MARK: - Manifest

    /// The server's description of one snapshot (GET /system/db/manifest).
    struct Manifest: Sendable {
        let id: String
        let size: Int
        let blockSize: Int
        /// Lowercase hex SHA-256 of the whole snapshot file.
        let sha256: String
        /// One per block, in file order (see `blockDigest`).
        let digests: [UInt64]

        var blockCount: Int { digests.count }

        /// Every block is `blockSize` long except possibly the last,
        /// which is whatever is left of the file.
        func length(ofBlock index: Int) -> Int {
            min(blockSize, size - index * blockSize)
        }

        /// Parses and checks the server's JSON. Anything this Mac
        /// cannot work with — above all a block hash other than the
        /// one it asked for, which is what a server that predates
        /// `?hash=` sends — is refused here, before any file is read.
        init(json: Data) throws {
            struct Wire: Decodable {
                let id: String
                let size: Int
                let block_size: Int
                let digest_size: Int?
                let hash: String?
                let sha256: String
                let hashes: String
            }
            guard let wire = try? JSONDecoder().decode(Wire.self, from: json) else {
                throw Failure.malformedManifest("not the expected JSON")
            }
            guard wire.hash == DatabaseDeltaSync.blockHash else {
                throw Failure.unsupportedHash(wire.hash ?? "not named")
            }
            let width = DatabaseDeltaSync.digestSize
            guard (wire.digest_size ?? width) == width else {
                throw Failure.malformedManifest("digest size \(wire.digest_size ?? 0)")
            }
            guard wire.size > 0, (1...(1 << 24)).contains(wire.block_size) else {
                throw Failure.malformedManifest("size \(wire.size), block size \(wire.block_size)")
            }
            guard !wire.id.isEmpty, wire.id.utf8.count <= 64, wire.sha256.count == 64 else {
                throw Failure.malformedManifest("bad snapshot id or checksum")
            }
            let count = (wire.size + wire.block_size - 1) / wire.block_size
            guard let raw = Data(base64Encoded: wire.hashes), raw.count == count * width else {
                throw Failure.malformedManifest("the hash list does not cover \(count) blocks")
            }
            id = wire.id
            size = wire.size
            blockSize = wire.block_size
            sha256 = wire.sha256.lowercased()
            digests = raw.withUnsafeBytes { bytes in
                (0..<count).map { bytes.loadUnaligned(fromByteOffset: $0 * width, as: UInt64.self) }
            }
        }
    }

    /// A block's "sha256t8" digest: the first 8 bytes of its SHA-256,
    /// held as one integer (read the same way as the manifest's, so
    /// byte order never matters).
    static func blockDigest<D: DataProtocol>(_ block: D) -> UInt64 {
        SHA256.hash(data: block).withUnsafeBytes { $0.loadUnaligned(as: UInt64.self) }
    }

    // MARK: - Planning

    /// Indexes of the snapshot's blocks the local file doesn't already
    /// have at the same position, ascending. A local file that is
    /// missing, or ends before a block does, needs those blocks; a
    /// local file longer than the snapshot is simply not read past the
    /// snapshot's end. Streams the file ~1 MiB at a time.
    static func blocksNeeded(local: URL, manifest: Manifest) throws -> [Int] {
        guard let handle = try? FileHandle(forReadingFrom: local) else {
            return Array(0..<manifest.blockCount)
        }
        defer { try? handle.close() }
        let blockSize = manifest.blockSize
        let blocksPerRead = max(1, (1 << 20) / blockSize)
        var needed: [Int] = []
        var first = 0
        while first < manifest.blockCount {
            let blocks = min(blocksPerRead, manifest.blockCount - first)
            let wanted = (blocks - 1) * blockSize + manifest.length(ofBlock: first + blocks - 1)
            try autoreleasepool {
                let chunk = try read(handle, count: wanted)
                for offset in 0..<blocks {
                    let index = first + offset
                    let start = chunk.startIndex + offset * blockSize
                    let end = start + manifest.length(ofBlock: index)
                    if end > chunk.endIndex || blockDigest(chunk[start..<end]) != manifest.digests[index] {
                        needed.append(index)
                    }
                }
            }
            first += blocks
        }
        return needed
    }

    // MARK: - Assembling

    /// Write the snapshot to `dest` from local blocks plus fetched
    /// ones, and verify it. `needed` is what `blocksNeeded` returned;
    /// `fetch(indexes)` returns the bytes of those blocks, in order, as
    /// one piece, and is called with at most `blocksPerRequest` indexes
    /// at a time. Returns the number of bytes fetched.
    ///
    /// Every block — copied or fetched — is checked against the
    /// manifest as it is written, and the finished file's size and
    /// SHA-256 must be the snapshot's. Throws `Failure` otherwise; the
    /// caller discards `dest`.
    static func assemble(local: URL, into dest: URL, manifest: Manifest, needed: [Int],
                         fetch: @Sendable ([Int]) async throws -> Data) async throws -> Int {
        let source = try? FileHandle(forReadingFrom: local)
        defer { try? source?.close() }
        guard FileManager.default.createFile(atPath: dest.path, contents: nil) else {
            throw CocoaError(.fileWriteUnknown, userInfo: [NSFilePathErrorKey: dest.path])
        }
        let out = try FileHandle(forWritingTo: dest)
        defer { try? out.close() }

        var sha = SHA256()
        var pending = Data()            // written out ~1 MiB at a time
        var batch = Data()              // the current answer from `fetch`
        var batchCursor = batch.startIndex
        var nextNeeded = 0              // position in `needed`
        var fetchedBytes = 0

        for index in 0..<manifest.blockCount {
            let length = manifest.length(ofBlock: index)
            let block: Data
            if nextNeeded < needed.count, needed[nextNeeded] == index {
                if batchCursor == batch.endIndex {
                    let asking = Array(needed[nextNeeded..<min(nextNeeded + blocksPerRequest, needed.count)])
                    let expected = asking.reduce(0) { $0 + manifest.length(ofBlock: $1) }
                    batch = try await fetch(asking)
                    guard batch.count == expected else {
                        throw Failure.wrongLength(expected: expected, got: batch.count)
                    }
                    batchCursor = batch.startIndex
                }
                block = batch.subdata(in: batchCursor..<batchCursor + length)
                batchCursor += length
                nextNeeded += 1
                fetchedBytes += length
            } else if let source {
                block = try autoreleasepool {
                    try source.seek(toOffset: UInt64(index * manifest.blockSize))
                    return try read(source, count: length)
                }
            } else {
                block = Data()
            }
            guard block.count == length, blockDigest(block) == manifest.digests[index] else {
                throw Failure.blockMismatch(index)
            }
            sha.update(data: block)
            pending.append(block)
            if pending.count >= 1 << 20 {
                try autoreleasepool { try out.write(contentsOf: pending) }
                pending.removeAll(keepingCapacity: true)
            }
        }
        try out.write(contentsOf: pending)
        try out.close()

        let hex = sha.finalize().map { String(format: "%02x", $0) }.joined()
        guard hex == manifest.sha256 else { throw Failure.checksumMismatch }
        let written = (try FileManager.default.attributesOfItem(atPath: dest.path)[.size] as? NSNumber)?.intValue ?? -1
        guard written == manifest.size else {
            throw Failure.wrongSize(expected: manifest.size, got: written)
        }
        return fetchedBytes
    }

    // MARK: - Patching a clone

    /// The same result as `assemble`, without writing the whole file
    /// (2026-11-30: a sync wrote the whole ~700 MB database every hour to
    /// apply well under 1 MB of change). `dest` starts as an APFS clone
    /// of `local` — no data is copied, the two files share every block
    /// until one of them is written — then only the needed blocks are
    /// written into it, and it is cut to the snapshot's size. The finished
    /// file is read once and its size and SHA-256 must be the snapshot's,
    /// as in `assemble`. Returns nil, having written nothing, when a clone
    /// can't be made (a volume that is not APFS): the caller assembles.
    static func patchClone(local: URL, into dest: URL, manifest: Manifest, needed: [Int],
                           fetch: @Sendable ([Int]) async throws -> Data) async throws -> Int? {
        try? FileManager.default.removeItem(at: dest)
        guard clonefile(local.path, dest.path, 0) == 0 else { return nil }
        let out = try FileHandle(forUpdating: dest)
        defer { try? out.close() }
        var fetchedBytes = 0
        var next = 0
        while next < needed.count {
            let asking = Array(needed[next..<min(next + blocksPerRequest, needed.count)])
            let expected = asking.reduce(0) { $0 + manifest.length(ofBlock: $1) }
            let batch = try await fetch(asking)
            guard batch.count == expected else {
                throw Failure.wrongLength(expected: expected, got: batch.count)
            }
            var cursor = batch.startIndex
            for index in asking {
                let length = manifest.length(ofBlock: index)
                let block = batch.subdata(in: cursor..<cursor + length)
                cursor += length
                guard blockDigest(block) == manifest.digests[index] else {
                    throw Failure.blockMismatch(index)
                }
                try out.seek(toOffset: UInt64(index * manifest.blockSize))
                try out.write(contentsOf: block)
                fetchedBytes += length
            }
            next += asking.count
        }
        try out.truncate(atOffset: UInt64(manifest.size))
        try out.close()
        try verify(dest, manifest: manifest)
        return fetchedBytes
    }

    /// The file's size and SHA-256 must be the snapshot's.
    static func verify(_ file: URL, manifest: Manifest) throws {
        let handle = try FileHandle(forReadingFrom: file)
        defer { try? handle.close() }
        var sha = SHA256()
        var size = 0
        while true {
            let done: Bool = try autoreleasepool {
                let chunk = try read(handle, count: 1 << 20)
                sha.update(data: chunk)
                size += chunk.count
                return chunk.count < 1 << 20
            }
            if done { break }
        }
        guard size == manifest.size else {
            throw Failure.wrongSize(expected: manifest.size, got: size)
        }
        let hex = sha.finalize().map { String(format: "%02x", $0) }.joined()
        guard hex == manifest.sha256 else { throw Failure.checksumMismatch }
    }

    // MARK: - The whole delta

    /// Write the server's current snapshot to `dest`, using the blocks
    /// of `local` that are unchanged. Returns what it cost; throws —
    /// leaving no `dest` behind — whenever the caller should do the
    /// full download instead (see `Failure`; errors from the two
    /// closures pass through unchanged). `local` is only read.
    ///
    /// `fetchBlocks` should throw `Failure.snapshotExpired` for a 410:
    /// the server keeps a snapshot for some minutes, and one restart
    /// forgets it. A fresh manifest names a new one, so that case is
    /// tried once more before giving up.
    static func download(local: URL, into dest: URL,
                         fetchManifest: @Sendable () async throws -> Data,
                         fetchBlocks: @Sendable (_ snapshot: String, _ indexes: [Int]) async throws -> Data
    ) async throws -> Stats {
        guard FileManager.default.fileExists(atPath: local.path) else {
            throw Failure.noLocalDatabase
        }
        do {
            do {
                return try await attempt(local: local, into: dest,
                                         fetchManifest: fetchManifest, fetchBlocks: fetchBlocks)
            } catch Failure.snapshotExpired {
                return try await attempt(local: local, into: dest,
                                         fetchManifest: fetchManifest, fetchBlocks: fetchBlocks)
            }
        } catch {
            try? FileManager.default.removeItem(at: dest)
            throw error
        }
    }

    private static func attempt(local: URL, into dest: URL,
                                fetchManifest: @Sendable () async throws -> Data,
                                fetchBlocks: @Sendable (_ snapshot: String, _ indexes: [Int]) async throws -> Data
    ) async throws -> Stats {
        let manifest = try Manifest(json: try await fetchManifest())
        let needed = try blocksNeeded(local: local, manifest: manifest)
        if Double(needed.count) > Double(manifest.blockCount) * fullDownloadAbove {
            throw Failure.mostlyChanged(needed: needed.count, total: manifest.blockCount)
        }
        let fetch: @Sendable ([Int]) async throws -> Data = { try await fetchBlocks(manifest.id, $0) }
        if let fetched = try await patchClone(local: local, into: dest, manifest: manifest,
                                              needed: needed, fetch: fetch) {
            return Stats(fetchedBytes: fetched, totalBytes: manifest.size,
                         blocksFetched: needed.count, blocksTotal: manifest.blockCount,
                         patchedClone: true)
        }
        let fetched = try await assemble(local: local, into: dest, manifest: manifest,
                                         needed: needed, fetch: fetch)
        return Stats(fetchedBytes: fetched, totalBytes: manifest.size,
                     blocksFetched: needed.count, blocksTotal: manifest.blockCount,
                     patchedClone: false)
    }

    // MARK: - File helper

    /// Up to `count` bytes from the handle's position; fewer only at
    /// the end of the file. Callers reading in a loop wrap this in an
    /// autoreleasepool: FileHandle hands back autoreleased buffers, and
    /// nothing drains them inside a long loop — without the pool a
    /// pass over the database held the whole file in memory.
    private static func read(_ handle: FileHandle, count: Int) throws -> Data {
        var data = try handle.read(upToCount: count) ?? Data()
        while data.count < count {
            guard let more = try handle.read(upToCount: count - data.count), !more.isEmpty else { break }
            data.append(more)
        }
        return data
    }
}

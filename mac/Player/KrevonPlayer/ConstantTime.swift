//
//  ConstantTime.swift
//  KrevonPlayer
//
//  Constant-time string comparison for PINs / tokens / shared
//  secrets. Swift's stdlib has no equivalent of Python's
//  hmac.compare_digest, so this is the project-wide helper.
//
//  Compares over UTF-8 bytes with no early exit so per-attempt
//  response timing can't leak a matched prefix to a remote caller
//  retrying against the embedded HTTP server. Length is allowed to
//  leak (same posture as hmac.compare_digest) — that's not the
//  brute-force lever; prefix timing is.
//

import Foundation

/// True iff `a` and `b` are byte-identical. Runs in time
/// proportional to the inputs' length, independent of WHERE the
/// first mismatch is.
func krevonConstantTimeEqual(_ a: String, _ b: String) -> Bool {
    let ab = Array(a.utf8)
    let bb = Array(b.utf8)
    // Differing lengths can't match. (Length disclosure is
    // acceptable; the protected property is the content prefix.)
    guard ab.count == bb.count else { return false }
    var diff: UInt8 = 0
    for i in 0..<ab.count {
        diff |= ab[i] ^ bb[i]
    }
    return diff == 0
}

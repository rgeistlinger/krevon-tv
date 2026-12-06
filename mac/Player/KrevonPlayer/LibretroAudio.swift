// LibretroAudio.swift
//
// M-LR-3: pipe libretro audio_sample_batch output to the speakers via
// AVAudioEngine. Cores produce signed-16-bit stereo samples at their
// native rate (NES via Nestopia: typically 48000Hz). We push them
// through a circular float32 ring buffer that an AVAudioSourceNode
// drains on the realtime audio thread.
//
// Why a ring buffer + source node: AVAudioEngine's render thread is
// real-time and pulls samples at the device's preferred rate. The
// libretro core delivers samples in irregular bursts (whatever it
// rendered for that frame). A ring buffer absorbs the rate mismatch.
// AVAudioEngine does sample-rate conversion automatically when the
// source-node's output format differs from the device format.
//
// Locking note: the audio render thread MUST NOT block. We use
// os_unfair_lock for the ring buffer — short critical sections, no
// allocation, no autorelease. NSLock would mostly work but can wake
// priority-inverted threads.

import Foundation
import AVFoundation
import os.lock

final class LibretroAudio {
    static let shared = LibretroAudio()
    private init() {}

    private let engine = AVAudioEngine()
    private var sourceNode: AVAudioSourceNode?
    private var sourceFormat: AVAudioFormat?

    // Ring buffer state — interleaved stereo float32, 2 floats per frame.
    private var ring = [Float](repeating: 0, count: 1)  // resized in start()
    private var ringMask: Int = 0    // capacity-1, wrap via &
    private var writeIdx: Int = 0
    private var readIdx: Int = 0
    private var lock = os_unfair_lock_s()

    private(set) var sampleRate: Double = 48000

    /// Configure + start the audio pipeline at the given sample rate.
    /// Idempotent: if already running at the same rate, no-op. If running
    /// at a different rate, tears down and rebuilds.
    func start(sampleRate: Double) {
        if engine.isRunning && abs(sampleRate - self.sampleRate) < 0.5 {
            return
        }
        stop()
        self.sampleRate = sampleRate

        // ~2 seconds of stereo audio. NES at 48kHz = ~192k floats.
        // Round up to next pow2 for cheap masking.
        let desired = Int(sampleRate * 2 * 2)
        var cap = 1
        while cap < desired { cap <<= 1 }
        ring = [Float](repeating: 0, count: cap)
        ringMask = cap - 1
        writeIdx = 0
        readIdx = 0

        guard let format = AVAudioFormat(
            standardFormatWithSampleRate: sampleRate,
            channels: 2)
        else {
            NSLog("%@", "[LibretroAudio] failed to build AVAudioFormat at \(sampleRate)Hz")
            return
        }
        sourceFormat = format

        let node = AVAudioSourceNode(format: format) { [weak self] _, _, frameCount, audioBufferList -> OSStatus in
            guard let self = self else { return noErr }
            return self.render(frameCount: Int(frameCount), abl: audioBufferList)
        }
        sourceNode = node

        engine.attach(node)
        engine.connect(node, to: engine.mainMixerNode, format: format)
        do {
            try engine.start()
            NSLog("%@", "[LibretroAudio] started at \(sampleRate)Hz, ring capacity=\(cap) floats")
        } catch {
            NSLog("%@", "[LibretroAudio] engine start failed: \(error)")
        }
    }

    func stop() {
        if engine.isRunning {
            engine.stop()
        }
        if let node = sourceNode {
            engine.detach(node)
            sourceNode = nil
        }
        os_unfair_lock_lock(&lock)
        writeIdx = 0
        readIdx = 0
        os_unfair_lock_unlock(&lock)
    }

    // MARK: - Producer (called from libretro core thread)

    /// Push a batch of S16 stereo samples into the ring. `frames` is the
    /// number of stereo frame pairs (so the source buffer has frames*2
    /// int16 values). Drops oldest if the ring is full — better to glitch
    /// than to block the core thread.
    func pushSamples(_ src: UnsafePointer<Int16>, frames: Int) {
        let needed = frames * 2  // stereo
        os_unfair_lock_lock(&lock)
        let available = ring.count - (writeIdx - readIdx)
        if needed > available {
            // Drop the oldest by advancing read pointer. We're glitching
            // anyway — better to keep the most recent audio than the
            // stalest.
            readIdx = writeIdx + needed - ring.count
        }
        for i in 0..<needed {
            let v = Float(src[i]) / 32768.0
            ring[(writeIdx + i) & ringMask] = v
        }
        writeIdx += needed
        os_unfair_lock_unlock(&lock)
    }

    // MARK: - Consumer (audio thread)

    private func render(frameCount: Int, abl: UnsafeMutablePointer<AudioBufferList>) -> OSStatus {
        let buffers = UnsafeMutableAudioBufferListPointer(abl)
        // Standard format = non-interleaved float32; expect 2 buffers.
        guard buffers.count >= 2,
              let lPtr = buffers[0].mData?.assumingMemoryBound(to: Float.self),
              let rPtr = buffers[1].mData?.assumingMemoryBound(to: Float.self)
        else {
            return noErr
        }

        os_unfair_lock_lock(&lock)
        let want = frameCount * 2
        let have = writeIdx - readIdx
        let actual = min(want, have)
        for i in 0..<(actual / 2) {
            lPtr[i] = ring[(readIdx + i*2)     & ringMask]
            rPtr[i] = ring[(readIdx + i*2 + 1) & ringMask]
        }
        readIdx += actual
        os_unfair_lock_unlock(&lock)

        // Pad with silence if the ring underran.
        if actual < want {
            let silenceFrames = (want - actual) / 2
            let startFrame = actual / 2
            for i in 0..<silenceFrames {
                lPtr[startFrame + i] = 0
                rPtr[startFrame + i] = 0
            }
        }
        return noErr
    }
}

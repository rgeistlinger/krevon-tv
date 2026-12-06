//
//  AudioOutputDevices.swift
//  KrevonPlayer
//
//  Thin CoreAudio wrapper: list the Mac's output-capable audio
//  devices, read the current system default, switch it. Used by the
//  on-TV Settings → Playback section (M3d) so the viewer can pick
//  which output (HDMI / TV speakers / a BT speaker / an AVR) the
//  box plays through — from the couch, no System Settings trip.
//
//  We deliberately drive the SYSTEM default output device (not a
//  per-app/mpv route): the Mac mini is a dedicated kiosk TV box, so
//  "where does the audio go" is genuinely a machine-level choice and
//  mpv + every other sound (UI, etc.) should follow it together.
//
//  CoreAudio chosen over AppleScript here (SystemVolume uses
//  AppleScript) because device enumeration + default-device switch
//  has no reliable scripting surface across macOS versions, whereas
//  the AudioObject API is stable and synchronous.
//

import Foundation
import CoreAudio

struct AudioOutputDevice: Identifiable, Equatable {
    let id: AudioDeviceID
    let name: String
}

enum AudioOutputDevices {

    /// All output-capable devices, name-sorted. Best-effort: any
    /// CoreAudio failure yields an empty list (the section shows an
    /// info row instead of crashing).
    static func list() -> [AudioOutputDevice] {
        guard let ids = allDeviceIDs() else { return [] }
        var out: [AudioOutputDevice] = []
        for id in ids where hasOutputStreams(id) {
            if let name = deviceName(id) {
                out.append(AudioOutputDevice(id: id, name: name))
            }
        }
        return out.sorted { $0.name.localizedCaseInsensitiveCompare($1.name) == .orderedAscending }
    }

    /// The current system default output device id, or nil.
    static func currentDefault() -> AudioDeviceID? {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        var deviceID = AudioDeviceID(0)
        var size = UInt32(MemoryLayout<AudioDeviceID>.size)
        let status = AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &addr, 0, nil, &size, &deviceID)
        return status == noErr ? deviceID : nil
    }

    /// Make `id` the system default output device. Returns true on
    /// success. macOS routes all audio (mpv included) to the new
    /// device immediately — no app restart, no mpv reload.
    @discardableResult
    static func setDefault(_ id: AudioDeviceID) -> Bool {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDefaultOutputDevice,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        var deviceID = id
        let size = UInt32(MemoryLayout<AudioDeviceID>.size)
        let status = AudioObjectSetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &addr, 0, nil, size, &deviceID)
        if status != noErr {
            NSLog("%@", "[AudioOutputDevices] setDefault failed: OSStatus \(status)")
        }
        return status == noErr
    }

    // MARK: - Internals

    private static func allDeviceIDs() -> [AudioDeviceID]? {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioHardwarePropertyDevices,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        var dataSize = UInt32(0)
        var status = AudioObjectGetPropertyDataSize(
            AudioObjectID(kAudioObjectSystemObject), &addr, 0, nil, &dataSize)
        guard status == noErr, dataSize > 0 else { return nil }
        let count = Int(dataSize) / MemoryLayout<AudioDeviceID>.size
        var ids = [AudioDeviceID](repeating: 0, count: count)
        status = AudioObjectGetPropertyData(
            AudioObjectID(kAudioObjectSystemObject),
            &addr, 0, nil, &dataSize, &ids)
        return status == noErr ? ids : nil
    }

    /// A device is an "output device" if it has ≥1 output stream.
    private static func hasOutputStreams(_ id: AudioDeviceID) -> Bool {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyStreamConfiguration,
            mScope: kAudioObjectPropertyScopeOutput,
            mElement: kAudioObjectPropertyElementMain)
        var size = UInt32(0)
        guard AudioObjectGetPropertyDataSize(id, &addr, 0, nil, &size) == noErr,
              size > 0 else { return false }
        let bufList = UnsafeMutableRawPointer.allocate(
            byteCount: Int(size), alignment: MemoryLayout<AudioBufferList>.alignment)
        defer { bufList.deallocate() }
        guard AudioObjectGetPropertyData(id, &addr, 0, nil, &size, bufList) == noErr
        else { return false }
        let abl = UnsafeMutableAudioBufferListPointer(
            bufList.assumingMemoryBound(to: AudioBufferList.self))
        for buffer in abl where buffer.mNumberChannels > 0 { return true }
        return false
    }

    private static func deviceName(_ id: AudioDeviceID) -> String? {
        var addr = AudioObjectPropertyAddress(
            mSelector: kAudioDevicePropertyDeviceNameCFString,
            mScope: kAudioObjectPropertyScopeGlobal,
            mElement: kAudioObjectPropertyElementMain)
        var name: CFString = "" as CFString
        var size = UInt32(MemoryLayout<CFString>.size)
        let status = withUnsafeMutablePointer(to: &name) {
            AudioObjectGetPropertyData(id, &addr, 0, nil, &size, $0)
        }
        return status == noErr ? (name as String) : nil
    }
}

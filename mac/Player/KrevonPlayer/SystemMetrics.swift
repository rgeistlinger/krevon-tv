//
//  SystemMetrics.swift
//  KrevonPlayer
//
//  macOS-native CPU/memory/system metrics for the /player/info endpoint.
//  Mirrors the Python player's psutil-derived shape so Krevon Studio +
//  KrevonRemote consume our response with no client-side branching.
//
//  Why mach APIs instead of shelling out to vm_stat/sysctl: shelling
//  out is fragile (string parsing, locale, output format changes) and
//  spawns a subprocess on every poll. host_statistics64 is the system
//  call vm_stat itself uses; we just call it directly.
//

import Foundation
import Darwin
import Darwin.Mach

enum SystemMetrics {

    // MARK: - Memory

    /// Snapshot of physical memory state in bytes.
    struct MemorySnapshot {
        let totalBytes: UInt64
        let availableBytes: UInt64
        var usedBytes: UInt64 { totalBytes &- availableBytes }
        var usedPercent: Double {
            guard totalBytes > 0 else { return 0 }
            return Double(usedBytes) / Double(totalBytes) * 100
        }
    }

    static func memory() -> MemorySnapshot {
        let total = ProcessInfo.processInfo.physicalMemory  // total physical RAM

        // host_statistics64 → vm_statistics64 gives us page counts;
        // multiply by page size to get bytes. "Available" matches
        // Activity Monitor's "Memory used" inverse: free + inactive +
        // purgeable (the same buckets vm_stat reports as reclaimable).
        var stats = vm_statistics64_data_t()
        var count = mach_msg_type_number_t(
            MemoryLayout<vm_statistics64_data_t>.stride / MemoryLayout<integer_t>.stride
        )

        let result = withUnsafeMutablePointer(to: &stats) { ptr -> kern_return_t in
            ptr.withMemoryRebound(to: integer_t.self, capacity: Int(count)) { intPtr in
                host_statistics64(mach_host_self(), HOST_VM_INFO64, intPtr, &count)
            }
        }

        guard result == KERN_SUCCESS else {
            // Couldn't get a reading — return total only, rest zeroed.
            return MemorySnapshot(totalBytes: total, availableBytes: 0)
        }

        let pageSize = UInt64(vm_kernel_page_size)
        let free       = UInt64(stats.free_count) * pageSize
        let inactive   = UInt64(stats.inactive_count) * pageSize
        let purgeable  = UInt64(stats.purgeable_count) * pageSize
        let available = free &+ inactive &+ purgeable
        return MemorySnapshot(totalBytes: total, availableBytes: available)
    }

    // MARK: - CPU

    struct CPUSnapshot {
        let cores: Int
        let load1: Double
        let load5: Double
        let load15: Double
        /// Best-effort instantaneous load percent across all cores.
        /// Computed from load1 / cores * 100 (same crude estimate the
        /// Python player uses; good enough for a status badge).
        var loadPercent: Double {
            guard cores > 0 else { return 0 }
            return min(load1 / Double(cores) * 100, 100)
        }
    }

    static func cpu() -> CPUSnapshot {
        let cores = ProcessInfo.processInfo.processorCount

        var loads = [Double](repeating: 0, count: 3)
        let n = getloadavg(&loads, Int32(loads.count))
        let l1 = n >= 1 ? loads[0] : 0
        let l5 = n >= 2 ? loads[1] : 0
        let l15 = n >= 3 ? loads[2] : 0

        return CPUSnapshot(cores: cores, load1: l1, load5: l5, load15: l15)
    }

    // MARK: - System

    struct SystemSnapshot {
        let platform: String        // "Darwin" — matches Python platform.system()
        let architecture: String    // "arm64" / "x86_64"
        let hostname: String
    }

    static func system() -> SystemSnapshot {
        let arch = currentArchitecture()
        let host = Host.current().localizedName
            ?? ProcessInfo.processInfo.hostName
        return SystemSnapshot(platform: "Darwin", architecture: arch, hostname: host)
    }

    /// Read the running architecture via uname(3). We can't compile-time
    /// hardcode this because the same .app binary may run on Apple
    /// Silicon (arm64) or Rosetta-translated Intel (x86_64).
    private static func currentArchitecture() -> String {
        var info = utsname()
        guard uname(&info) == 0 else { return "unknown" }
        let mirror = Mirror(reflecting: info.machine)
        let chars = mirror.children.compactMap { ($0.value as? Int8).map { UInt8(bitPattern: $0) } }
        let trimmed = chars.prefix { $0 != 0 }
        return String(decoding: trimmed, as: UTF8.self)
    }
}

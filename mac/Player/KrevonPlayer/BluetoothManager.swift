//
//  BluetoothManager.swift
//  KrevonPlayer
//
//  In-app Bluetooth scan + pair for the on-TV Settings → Bluetooth
//  section (M4a). The whole point of the on-TV settings project is
//  zero keyboard/mouse + zero System Settings trips: macOS lets a
//  Developer-ID app drive Classic BT pairing entirely in-app, so a
//  guest can pair a controller / BT speaker from the couch.
//
//  Two discovery sources, unified into one device list:
//    - Classic (IOBluetooth): game controllers (Xbox/PS/8BitDo/
//      Switch Pro), most BT speakers/keyboards. PRIMARY path —
//      IOBluetoothDevice.pair() does the full handshake in-app.
//    - BLE (CoreBluetooth): newer BLE-only peripherals. Connect =
//      the pairing trigger; macOS surfaces the confirm in-context.
//
//  Reality check (2026-05-15): macOS exposes
//  pairing initiation but NOT a public un-pair API. "Forget" uses
//  the private -[IOBluetoothDevice remove] selector — acceptable
//  for a Developer-ID kiosk app (we're not App Store), guarded with
//  responds(to:) + a graceful status if the selector is gone in a
//  future macOS. BLE is system-managed; "forget" there is best-
//  effort cancelPeripheralConnection only.
//

import Foundation
import CoreBluetooth
import IOBluetooth

struct DiscoveredBTDevice: Identifiable, Equatable {
    enum Kind { case classic, ble }
    let id: String           // classic: address; ble: peripheral UUID
    var name: String
    let kind: Kind
    var paired: Bool
    var rssi: Int?
}

@Observable
final class BluetoothManager: NSObject, @unchecked Sendable {
    static let shared = BluetoothManager()

    /// Unified, name-sorted device list (scanned + known/paired).
    private(set) var devices: [DiscoveredBTDevice] = []
    private(set) var scanning: Bool = false
    /// Transient status line for the section view (e.g. "Pairing…",
    /// "Paired ✓", "Pair failed").
    private(set) var statusLine: String = ""

    // BLE
    private var central: CBCentralManager?
    private var blePeripherals: [UUID: CBPeripheral] = [:]

    // Classic
    private var inquiry: IOBluetoothDeviceInquiry?
    private var classicByAddr: [String: IOBluetoothDevice] = [:]
    /// Strong ref held during a Classic pairing handshake (the
    /// IOBluetoothDevicePair must outlive the async callback).
    private var activePair: IOBluetoothDevicePair?
    private var pairingAddr: String?

    private override init() {
        super.init()
    }

    // MARK: - Scan lifecycle

    @MainActor
    func startScan() {
        guard !scanning else { return }
        scanning = true
        statusLine = "Scanning…"
        devices.removeAll()
        blePeripherals.removeAll()
        classicByAddr.removeAll()
        seedPairedClassic()

        // BLE
        if central == nil {
            central = CBCentralManager(delegate: self, queue: .main)
        } else if central?.state == .poweredOn {
            central?.scanForPeripherals(withServices: nil,
                                        options: [CBCentralManagerScanOptionAllowDuplicatesKey: false])
        }

        // Classic
        inquiry = IOBluetoothDeviceInquiry(delegate: self)
        inquiry?.inquiryLength = 12
        inquiry?.updateNewDeviceNames = true
        _ = inquiry?.start()
    }

    @MainActor
    func stopScan() {
        scanning = false
        central?.stopScan()
        inquiry?.stop()
        if statusLine == "Scanning…" { statusLine = "" }
    }

    /// Pre-populate the list with already-paired Classic devices so
    /// the user sees what's connected before a scan completes.
    @MainActor
    private func seedPairedClassic() {
        guard let paired = IOBluetoothDevice.pairedDevices() as? [IOBluetoothDevice]
        else { return }
        for d in paired {
            guard let addr = d.addressString else { continue }
            classicByAddr[addr] = d
            upsert(DiscoveredBTDevice(
                id: addr,
                name: d.name ?? addr,
                kind: .classic,
                paired: true,
                rssi: nil))
        }
    }

    @MainActor
    private func upsert(_ dev: DiscoveredBTDevice) {
        if let i = devices.firstIndex(where: { $0.id == dev.id }) {
            // Keep a real name over a placeholder; refresh paired/rssi.
            var merged = devices[i]
            if !dev.name.isEmpty, dev.name != dev.id { merged.name = dev.name }
            merged.paired = dev.paired || merged.paired
            if let r = dev.rssi { merged.rssi = r }
            devices[i] = merged
        } else {
            devices.append(dev)
        }
        devices.sort {
            if $0.paired != $1.paired { return $0.paired && !$1.paired }
            return $0.name.localizedCaseInsensitiveCompare($1.name) == .orderedAscending
        }
    }

    // MARK: - Pair / forget

    @MainActor
    func pair(_ dev: DiscoveredBTDevice) {
        statusLine = "Pairing \(dev.name)…"
        switch dev.kind {
        case .classic:
            guard let device = classicByAddr[dev.id] else {
                statusLine = "Pair failed: device went away"
                return
            }
            // IOBluetoothDevicePair drives the handshake async +
            // surfaces PIN/numeric-confirm callbacks. Hold a strong
            // ref until devicePairingFinished fires.
            guard let pair = IOBluetoothDevicePair(device: device) else {
                statusLine = "Pair failed: couldn't start"
                return
            }
            pair.delegate = self
            activePair = pair
            pairingAddr = dev.id
            let rc = pair.start()
            if rc != kIOReturnSuccess {
                activePair = nil
                pairingAddr = nil
                statusLine = "Pair failed (\(rc)) — try again"
            }
        case .ble:
            guard let uuid = UUID(uuidString: dev.id),
                  let p = blePeripherals[uuid] else {
                statusLine = "Pair failed: device went away"
                return
            }
            central?.connect(p, options: nil)
        }
    }

    @MainActor
    func forget(_ dev: DiscoveredBTDevice) {
        switch dev.kind {
        case .classic:
            guard let device = classicByAddr[dev.id] else { return }
            // No public un-pair API. Private selector, guarded.
            let sel = NSSelectorFromString("remove")
            if device.responds(to: sel) {
                _ = device.perform(sel)
                statusLine = "Removed \(dev.name)"
                markPaired(dev.id, false)
            } else {
                statusLine = "macOS won't let apps un-pair this device"
            }
        case .ble:
            if let uuid = UUID(uuidString: dev.id),
               let p = blePeripherals[uuid] {
                central?.cancelPeripheralConnection(p)
            }
            statusLine = "BLE devices are system-managed — disconnected"
            markPaired(dev.id, false)
        }
    }

    @MainActor
    private func markPaired(_ id: String, _ paired: Bool) {
        if let i = devices.firstIndex(where: { $0.id == id }) {
            devices[i].paired = paired
        }
    }
}

// MARK: - CoreBluetooth (BLE)

extension BluetoothManager: CBCentralManagerDelegate {
    func centralManagerDidUpdateState(_ central: CBCentralManager) {
        if central.state == .poweredOn, scanning {
            central.scanForPeripherals(withServices: nil,
                                       options: [CBCentralManagerScanOptionAllowDuplicatesKey: false])
        }
    }

    func centralManager(_ central: CBCentralManager,
                        didDiscover peripheral: CBPeripheral,
                        advertisementData: [String: Any],
                        rssi RSSI: NSNumber) {
        let name = peripheral.name
            ?? (advertisementData[CBAdvertisementDataLocalNameKey] as? String)
            ?? ""
        guard !name.isEmpty else { return }   // skip nameless beacons
        blePeripherals[peripheral.identifier] = peripheral
        let dev = DiscoveredBTDevice(
            id: peripheral.identifier.uuidString,
            name: name, kind: .ble, paired: false, rssi: RSSI.intValue)
        Task { @MainActor in self.upsert(dev) }
    }

    func centralManager(_ central: CBCentralManager,
                        didConnect peripheral: CBPeripheral) {
        Task { @MainActor in
            self.statusLine = "Connected \(peripheral.name ?? "device") ✓"
            self.markPaired(peripheral.identifier.uuidString, true)
        }
    }

    func centralManager(_ central: CBCentralManager,
                        didFailToConnect peripheral: CBPeripheral,
                        error: Error?) {
        Task { @MainActor in
            self.statusLine = "Connect failed — try again"
        }
    }
}

// MARK: - IOBluetooth (Classic)

extension BluetoothManager: IOBluetoothDeviceInquiryDelegate {
    func deviceInquiryDeviceFound(_ sender: IOBluetoothDeviceInquiry!,
                                  device: IOBluetoothDevice!) {
        guard let device, let addr = device.addressString else { return }
        classicByAddr[addr] = device
        let dev = DiscoveredBTDevice(
            id: addr,
            name: device.name ?? addr,
            kind: .classic,
            paired: device.isPaired(),
            rssi: nil)
        Task { @MainActor in self.upsert(dev) }
    }

    func deviceInquiryComplete(_ sender: IOBluetoothDeviceInquiry!,
                               error: IOReturn, aborted: Bool) {
        Task { @MainActor in
            if self.scanning {
                // Loop a fresh inquiry while the section is open so
                // new devices keep appearing.
                _ = sender?.start()
            }
        }
    }

    func deviceInquiryUpdatingDeviceNamesStarted(
        _ sender: IOBluetoothDeviceInquiry!, devicesRemaining: UInt32) {}
}

// MARK: - IOBluetooth pairing (Classic handshake)

extension BluetoothManager: IOBluetoothDevicePairDelegate {
    // Signature matches IOBluetoothDevicePairDelegate's optional
    // requirement exactly (`sender: Any!`) so it's recognized as the
    // conformance, not "nearly matches". `sender` is unused — pairing
    // identity comes from `pairingAddr`. (Was IOBluetoothDevicePair!,
    // which triggered a near-match warning.)
    func devicePairingFinished(_ sender: Any!,
                               error: IOReturn) {
        let ok = (error == kIOReturnSuccess)
        let addr = pairingAddr
        Task { @MainActor in
            if ok {
                self.statusLine = "Paired ✓"
                if let a = addr { self.markPaired(a, true) }
            } else {
                self.statusLine = "Pair failed (\(error)) — try again"
            }
            self.activePair = nil
            self.pairingAddr = nil
        }
    }

    // Most TV-context devices (controllers, speakers) use "Just
    // Works" / Secure Simple Pairing — no human input. For the
    // numeric-comparison case we auto-confirm: this is the owner's
    // dedicated kiosk box, and a PIN overlay is M4a polish (the
    // pairing still completes without it for the common devices).
    // `sender: Any!` matches IOBluetoothDevicePairDelegate's optional
    // requirement exactly (was IOBluetoothDevicePair! → "nearly
    // matches" warning, same as devicePairingFinished). Cast back to
    // call the reply API — the runtime object IS an
    // IOBluetoothDevicePair so behaviour is unchanged.
    func devicePairingUserConfirmationRequest(
        _ sender: Any!,
        numericValue: BluetoothNumericValue) {
        (sender as? IOBluetoothDevicePair)?.replyUserConfirmation(true)
    }

    func devicePairingPINCodeRequest(_ sender: Any!) {
        // Legacy PIN devices: "0000" is the near-universal default
        // for BT speakers/headsets that still require one. Best-
        // effort; a proper PIN-entry overlay is future polish.
        var pin = BluetoothPINCode()
        let digits: [Int8] = [48, 48, 48, 48]   // "0000"
        withUnsafeMutableBytes(of: &pin.data) { raw in
            for (i, b) in digits.enumerated() { raw[i] = UInt8(bitPattern: b) }
        }
        (sender as? IOBluetoothDevicePair)?.replyPINCode(4, pinCode: &pin)
    }
}

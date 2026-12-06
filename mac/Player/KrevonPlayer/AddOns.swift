//
//  AddOns.swift
//  KrevonPlayer
//
//  Channel add-ons: optional channels compiled into a build of this app
//  from source that is not part of this repository.
//
//  An add-on is a class that conforms to ChannelAddOn. It owns one or
//  more web channels (it says which, from the station) and is told when
//  one of them is tuned and when the TV leaves it; it can hand the
//  channel's page a few query items. While its channel is on screen it
//  may ask the kiosk window to step aside (KioskMode.stepAside) so a
//  window of a program it started shows through.
//
//  How one gets into a build: the folder Player/KrevonPlayer/LocalAddOns/
//  is ignored by git and, like every folder of this target, compiled as
//  it is found. Put the add-on's Swift files there together with one
//  class that lists them:
//
//      @objc(KrevonLocalAddOns)
//      final class LocalAddOns: NSObject, LocalAddOnList {
//          static func addOns() -> [ChannelAddOn] { [MyAddOn()] }
//      }
//
//  The app looks that class up by name at first use. A build made from
//  this repository alone has no such class and no add-ons: every call
//  below then does nothing, and nothing is logged.
//
//  installer/local-addons.sh fills and empties the folder for a build;
//  installer/build-pkg.sh refuses to make the plain package while
//  anything is in it.
//

import Foundation

/// A channel add-on. All of it runs on the main actor.
@MainActor
protocol ChannelAddOn: AnyObject {
    /// Is this web channel the add-on's?
    func owns(_ station: Station) -> Bool

    /// Query items to add to the channel's page URL (so the page can
    /// say something about this TV). Default: none.
    func pageQueryItems(for station: Station, channel: Int) -> [URLQueryItem]

    /// The add-on's channel is on screen.
    func channelTuned(_ station: Station, channel: Int)

    /// The TV is leaving whatever it was on — called on EVERY tune and
    /// when the app quits, whether or not the add-on's channel was on.
    /// Must be safe to call at any time, any number of times.
    func channelLeft()
}

extension ChannelAddOn {
    func pageQueryItems(for station: Station, channel: Int) -> [URLQueryItem] { [] }
    func channelTuned(_ station: Station, channel: Int) {}
    func channelLeft() {}
}

/// The add-ons of a build: implemented by the one class named
/// `KrevonLocalAddOns` in Player/KrevonPlayer/LocalAddOns/, if any.
@MainActor
protocol LocalAddOnList {
    static func addOns() -> [ChannelAddOn]
}

@MainActor
enum AddOns {
    /// The add-ons compiled into this build; empty in a plain build.
    static let all: [ChannelAddOn] = {
        guard let list = NSClassFromString("KrevonLocalAddOns") as? LocalAddOnList.Type
        else { return [] }
        let found = list.addOns()
        NSLog("%@", "[AddOns] this build carries \(found.count) add-on(s)")
        return found
    }()

    private static func owner(of station: Station) -> ChannelAddOn? {
        all.first { $0.owns(station) }
    }

    /// The page URL for a web channel, with its add-on's query items
    /// added — or `url` unchanged when no add-on owns the channel.
    static func pageURL(_ url: URL, for station: Station, channel: Int) -> URL {
        guard let addOn = owner(of: station) else { return url }
        let items = addOn.pageQueryItems(for: station, channel: channel)
        guard !items.isEmpty,
              var c = URLComponents(url: url, resolvingAgainstBaseURL: false)
        else { return url }
        c.queryItems = (c.queryItems ?? []) + items
        return c.url ?? url
    }

    /// A web channel is on screen: tell the add-on that owns it, if any.
    static func channelTuned(_ station: Station, channel: Int) {
        owner(of: station)?.channelTuned(station, channel: channel)
    }

    /// A tune away from anything, or the app quitting.
    static func channelLeft() {
        for addOn in all { addOn.channelLeft() }
    }
}

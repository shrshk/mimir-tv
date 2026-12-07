// Chromecast: Google's Cast button (picks a device, and while casting offers stop and volume) and the calls that
// load a title on it. The Air gives the link (POST /api/jf/cast): one on the home network, which the Chromecast
// reaches, played by Google's standard receiver. The Mac build uses modules/apple/Cast.swift (no device).
import Foundation

import GoogleCast
import UIKit

final class Cast: ExactModule {
    private static var started = false
    private let listener = SessionListener()

    override class var views: [String: ExactNativeFactory] {
        ["cast-button": ExactNativeFactory(for: Cast.self) { cast, props, events in CastButton(cast, props, events) }]
    }

    // GCKCastContext once per process, on main, before the first button or call (it starts device discovery).
    func start() {
        guard !Cast.started else { return }
        Cast.started = true
        let criteria = GCKDiscoveryCriteria(applicationID: kGCKDefaultMediaReceiverApplicationID)
        let options = GCKCastOptions(discoveryCriteria: criteria)
        options.physicalVolumeButtonsWillControlDeviceVolume = true
        GCKCastContext.setSharedInstanceWith(options)
        listener.changed = { [weak self] in self?.context.changed("cast") }
        GCKCastContext.sharedInstance().sessionManager.add(listener)
    }

    override func call(_ request: [String: Any]) -> [String: Any] {
        if context.agent { return ["connected": false, "device": ""] }
        start()
        let session = GCKCastContext.sharedInstance().sessionManager.currentCastSession
        return ["connected": session != nil, "device": session?.device.friendlyName ?? ""]
    }

    override func later(_ request: [String: Any], reply: ExactReply) {
        guard (request["op"] as? String) == "load" else { reply.send(call(request)); return }
        start()
        guard let client = GCKCastContext.sharedInstance().sessionManager.currentCastSession?.remoteMediaClient,
              let link = request["url"] as? String, let url = URL(string: link) else {
            reply.fail("No Chromecast is connected.")
            return
        }
        let meta = GCKMediaMetadata(metadataType: (request["sub"] as? String ?? "").isEmpty ? .movie : .tvShow)
        meta.setString(request["title"] as? String ?? "", forKey: kGCKMetadataKeyTitle)
        meta.setString(request["sub"] as? String ?? "", forKey: kGCKMetadataKeySubtitle)
        if let art = (request["art"] as? String).flatMap(URL.init(string:)) {
            meta.addImage(GCKImage(url: art, width: 480, height: 720))
        }
        let info = GCKMediaInformationBuilder(contentURL: url)
        info.streamType = .buffered
        info.contentType = request["type"] as? String ?? "video/mp4"
        info.metadata = meta
        let load = GCKMediaLoadRequestDataBuilder()
        load.mediaInformation = info.build()
        load.startTime = (request["start"] as? Double) ?? 0
        load.autoplay = true
        client.loadMedia(with: load.build())
        reply.send(["ok": true])
    }
}

// ExactNativeInstance is not an NSObject, so the SDK's listener is its own object.
final class SessionListener: NSObject, GCKSessionManagerListener {
    var changed: () -> Void = {}
    func sessionManager(_ m: GCKSessionManager, didStart session: GCKSession) { changed() }
    func sessionManager(_ m: GCKSessionManager, didResumeSession session: GCKSession) { changed() }
    func sessionManager(_ m: GCKSessionManager, didEnd session: GCKSession, withError error: Error?) { changed() }
    func sessionManager(_ m: GCKSessionManager, didFailToStart session: GCKSession, withError error: Error) { changed() }
}

final class CastButton: ExactNativeInstance {
    private let button: GCKUICastButton
    init(_ cast: Cast, _ props: [String: String], _ events: ExactNativeEvents) {
        cast.start()
        button = GCKUICastButton(frame: CGRect(x: 0, y: 0, width: 44, height: 44))
        button.accessibilityLabel = "Cast to a TV"
        super.init(events: events)
        events.intrinsicSize(CGSize(width: 44, height: 44))
    }
    override var view: ExactNativeView { button }
    override func setProps(_ props: [String: String]) throws {}
}

let exactModule: ExactModule.Type = Cast.self

// Chromecast is iPhone only (ios/modules/Cast.swift, with Google's framework); here no device is ever connected.
import Foundation

final class Cast: ExactModule {
    override func call(_ request: [String: Any]) -> [String: Any] { ["connected": false, "device": ""] }
    override func later(_ request: [String: Any], reply: ExactReply) { reply.send(call(request)) }
}

let exactModule: ExactModule.Type = Cast.self

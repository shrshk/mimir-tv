// Plays a link with AVFoundation, the iPhone's own player, and says whether it played (playcheck.py).
// usage: avcheck <url> [seconds]. The last line is "result ok <seconds played>" or "result failed <why>"; the exit
// code is 0 when it played. Apple's player differs from curl: it asks over HTTP/3 and gives up on its own terms.
import AVFoundation
import Foundation

let url = URL(string: CommandLine.arguments[1])!
let wait = CommandLine.arguments.count > 2 ? Double(CommandLine.arguments[2]) ?? 15 : 15
let item = AVPlayerItem(url: url)
let player = AVPlayer(playerItem: item)
player.isMuted = true
player.play()
let start = Date()
while Date().timeIntervalSince(start) < wait && item.status != .failed {
    RunLoop.current.run(until: Date().addingTimeInterval(0.5))
}
let played = item.currentTime().seconds
if item.status == .readyToPlay && played >= 3 {
    print("result ok \(Int(played))")
    exit(0)
}
if let e = item.error as NSError? {
    print("result failed \(e.domain) \(e.code) \(e.localizedDescription)")
} else {
    print("result failed only \(Int(played.isNaN ? 0 : played)) s played in \(Int(wait)) s")
}
exit(1)

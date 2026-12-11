import CoreMotion
import Foundation

/// Streams the phone's motion to the computer, 100 samples a second: gravity (g), user acceleration (g) and
/// rotation rate (rad/s), in the phone's axes (x right, y towards the top edge, z out of the screen).
/// phone_mouse.py turns them into cursor moves (air or table mode), so the pointing can be tuned there without
/// reinstalling the app.
final class MotionStream {
    var onSample: ((String) -> Void)?
    private let manager = CMMotionManager()

    var isAvailable: Bool { manager.isDeviceMotionAvailable }

    func start() {
        guard manager.isDeviceMotionAvailable, !manager.isDeviceMotionActive else { return }
        manager.deviceMotionUpdateInterval = 1.0 / 100
        manager.startDeviceMotionUpdates(to: .main) { [weak self] data, _ in
            guard let self, let data else { return }
            let g = data.gravity, u = data.userAcceleration, r = data.rotationRate
            self.onSample?(String(format: "{\"t\":\"i\",\"s\":[%.4f,%.5f,%.5f,%.5f,%.5f,%.5f,%.5f,%.5f,%.5f,%.5f]}",
                                  data.timestamp, g.x, g.y, g.z, u.x, u.y, u.z, r.x, r.y, r.z))
        }
    }
}

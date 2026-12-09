import CoreMotion
import QuartzCore
import simd

/// Turns the gyroscope into cursor movement. The phone works like a laser pointer: the cursor follows
/// where its top edge points (held flat, like a TV remote) or where its back points (held upright).
final class Pointer {
    var speed = 1.0          // multiplier from the Speed slider
    var flipX = false
    var flipY = false
    var paused = false
    var onMove: ((Double, Double) -> Void)?

    private let motion = CMMotionManager()
    private var aimWithTop: Bool?
    private var lastTimestamp: TimeInterval?
    private var frozenUntil: CFTimeInterval = 0

    var isAvailable: Bool { motion.isDeviceMotionAvailable }

    func start() {
        guard motion.isDeviceMotionAvailable, !motion.isDeviceMotionActive else { return }
        motion.deviceMotionUpdateInterval = 1.0 / 100
        motion.startDeviceMotionUpdates(to: .main) { [weak self] data, _ in
            if let data { self?.update(data) }
        }
    }

    /// Ignore movement for a moment, e.g. the wobble caused by pressing a button.
    func freeze(for seconds: Double) {
        frozenUntil = max(frozenUntil, CACurrentMediaTime() + seconds)
    }

    /// Move again `seconds` from now, ending an open-ended freeze (used while scrolling).
    func unfreeze(after seconds: Double) {
        frozenUntil = CACurrentMediaTime() + seconds
    }

    private func update(_ data: CMDeviceMotion) {
        let dt = min(max(data.timestamp - (lastTimestamp ?? data.timestamp), 0.004), 0.1)
        lastTimestamp = data.timestamp

        // Every vector is in the phone's own axes: x to the right, y towards the top edge, z out of the screen.
        let g = data.gravity, r = data.rotationRate
        let up = simd_normalize(SIMD3<Double>(-g.x, -g.y, -g.z))   // gravity points down
        let spin = SIMD3<Double>(r.x, r.y, r.z)                     // rad/s, right-hand rule
        let top = SIMD3<Double>(0, 1, 0), back = SIMD3<Double>(0, 0, -1)

        // Aim with whichever of the top edge and the back is nearer horizontal. Only switch once the current
        // one gets steep, so it doesn't flap when the phone is held at 45 degrees.
        let steepTop = abs(simd_dot(top, up)), steepBack = abs(simd_dot(back, up))
        let topIsBest = steepTop <= steepBack
        var useTop = aimWithTop ?? topIsBest
        let steepNow = useTop ? steepTop : steepBack
        let steepBest = topIsBest ? steepTop : steepBack
        if useTop != topIsBest && steepNow > 0.8 && steepBest < steepNow - 0.1 { useTop = topIsBest }
        aimWithTop = useTop
        let aim = useTop ? top : back

        let left = simd_cross(up, aim)                     // horizontal, to the left of the aim
        let rise = up - simd_dot(up, aim) * aim            // vertical, perpendicular to the aim
        guard simd_length(left) > 0.2, simd_length(rise) > 0.2 else { return }
        let sweep = simd_cross(spin, aim)                  // how fast the aimed point moves
        let h = simd_dot(sweep, simd_normalize(left)) * 180 / Double.pi   // degrees/s, + = left
        let v = simd_dot(sweep, simd_normalize(rise)) * 180 / Double.pi   // degrees/s, + = up

        if paused || CACurrentMediaTime() < frozenUntil { return }
        let rate = (h * h + v * v).squareRoot()
        if rate < 1.5 { return }                           // hand tremor and sensor drift
        // Pixels per degree grow with speed: slow = precise, a quick flick crosses the screen.
        let k = 60 * speed * (0.25 + 0.75 * min(rate / 120, 1))
        let dx = -h * dt * k, dy = -v * dt * k
        onMove?(flipX ? -dx : dx, flipY ? -dy : dy)
    }
}

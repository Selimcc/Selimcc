import CoreMotion
import Foundation
import QuartzCore
import simd

/// Turns the gyroscope into cursor movement. The phone works like a laser pointer: the cursor follows
/// where its top edge points (held flat, like a TV remote) or where its back points (held upright).
final class Pointer {
    var speed = 1.0          // multiplier from the Speed slider
    var flipX = false
    var flipY = false
    var paused = false
    /// false: air mouse (aim the phone). true: table mouse (the phone lies flat and slides like a mouse).
    var tableMode = false {
        didSet { slide = Slide(); aimWithTop = nil; lastTimestamp = nil }
    }
    var onMove: ((Double, Double) -> Void)?

    private let motion = CMMotionManager()
    private var aimWithTop: Bool?
    private var lastTimestamp: TimeInterval?
    private var frozenUntil: CFTimeInterval = 0
    private var slide = Slide()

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
        if tableMode {
            let g = data.gravity, u = data.userAcceleration, r = data.rotationRate
            let gLength = max((g.x * g.x + g.y * g.y + g.z * g.z).squareRoot(), 1e-6)
            // CoreMotion reports acceleration the other way round (lying still, gravity reads -1 on z), so the
            // phone's real acceleration is minus userAcceleration. Converted from g to m/s2.
            let (dx, dy) = slide.update(t: data.timestamp, ax: -u.x * 9.81, ay: -u.y * 9.81, az: -u.z * 9.81,
                                        upZ: -g.z / gLength, rot: (r.x * r.x + r.y * r.y + r.z * r.z).squareRoot(),
                                        speed: speed)
            if (dx != 0 || dy != 0) && !paused && CACurrentMediaTime() >= frozenUntil {
                onMove?(flipX ? -dx : dx, flipY ? -dy : dy)
            }
            return
        }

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

/// Table mode. Unlike a mouse, a phone has no sensor that sees the table, so the slide is worked out from the
/// accelerometer: acceleration is added up into a speed while the phone slides, and the speed goes back to exactly
/// zero as soon as it rests. Lifting it (to reposition, like a mouse) or pressing the screen moves nothing; turning
/// it while it slides is fine. Thresholds follow the noise measured while the phone rests.
/// Same algorithm and numbers as the web page (tuned on simulated slides).
private struct Slide {
    static let aDead = 0.05, aStart = 0.25, aRestart = 0.9, quietA = 0.15, quietRot = 0.15
    static let quietS = 0.08, quietSFast = 0.25, blockS = 0.4, liftAz = 1.5, flat = 0.966
    static let noise0 = 0.03, dampAfter = 0.04, dampTau = 0.15

    var vx = 0.0, vy = 0.0, px = 0.0, py = 0.0
    var moving = false
    var last: Double?
    var quietSince: Double?
    var settleUntil = 0.0, blockUntil = 0.0, bx = 0.0, by = 0.0
    var noise2 = Slide.noise0 * Slide.noise0      // resting noise level (variance per axis), learnt on the fly

    mutating func stop(at t: Double? = nil) {
        let peak = (px * px + py * py).squareRoot()
        if let t, peak > 0.02 {      // a real stroke just ended: its braking must not start a move back
            bx = px / peak
            by = py / peak
            blockUntil = t + Slide.blockS
        }
        vx = 0; vy = 0; px = 0; py = 0
        moving = false
    }

    /// t in s; ax, ay, az: real acceleration in m/s2 (x right, y towards the top edge, z out of the screen);
    /// upZ: 1 when lying flat; rot: rotation speed in rad/s. Returns the cursor move in pixels.
    mutating func update(t: Double, ax: Double, ay: Double, az: Double, upZ: Double, rot: Double,
                         speed: Double) -> (Double, Double) {
        let dt = last.map { min(max(t - $0, 0.004), 0.05) } ?? 0
        last = t
        if upZ < Slide.flat || abs(az) > Slide.liftAz {                            // lifted, tilted or pressed
            stop()
            settleUntil = t + 0.15
            quietSince = nil
            return (0, 0)
        }
        if t < settleUntil { return (0, 0) }
        let a = (ax * ax + ay * ay).squareRoot()
        if !moving && a < 0.3 {                                                    // learn the resting noise
            noise2 += 0.004 * ((ax * ax + ay * ay) / 2 - noise2)
        }
        let sigma = min(noise2.squareRoot(), 0.08)          // thresholds scale with it (noisier phone/desk = higher)
        let aDead = max(Slide.aDead, 2 * sigma), aStart = max(Slide.aStart, 6 * sigma)
        let aRestart = max(Slide.aRestart, 10 * sigma), quietA = max(Slide.quietA, 4 * sigma)
        if a < quietA && rot < Slide.quietRot {
            let since = quietSince ?? t
            quietSince = since
            let calm = t - since
            if calm >= Slide.dampAfter {                                           // calm: let the speed fade
                let fade = exp(-dt / Slide.dampTau)
                vx *= fade
                vy *= fade
            }
            let wait = (vx * vx + vy * vy).squareRoot() < 0.03 ? Slide.quietS : Slide.quietSFast
            if calm >= wait {                                                      // resting: speed is exactly 0
                stop(at: t)
                return (0, 0)
            }
        } else {
            quietSince = nil
        }
        if !moving {
            let backwards = t < blockUntil && ax * bx + ay * by < 0
            if a < (backwards ? aRestart : aStart) { return (0, 0) }
            moving = true
        }
        vx += (abs(ax) > aDead ? ax : 0) * dt
        vy += (abs(ay) > aDead ? ay : 0) * dt
        if (vx * vx + vy * vy).squareRoot() > (px * px + py * py).squareRoot() {
            px = vx
            py = vy
        }
        if vx * px + vy * py < 0 {                                                 // braking overshot: stroke over
            stop(at: t)
            return (0, 0)
        }
        let mmPerS = (vx * vx + vy * vy).squareRoot() * 1000
        let k = 10 * speed * (0.6 + 0.8 * min(mmPerS / 300, 1))                    // pixels per mm, faster = farther
        return (vx * dt * 1000 * k, -vy * dt * 1000 * k)
    }
}

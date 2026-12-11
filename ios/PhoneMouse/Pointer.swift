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
                                        wz: r.z, speed: speed)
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
/// zero as soon as it rests. Tuned on a real recording (iPhone 15 without a case): the phone turns a lot while it
/// slides, so the speed is turned along with it (gyroscope z); it rocks on its camera bump, and those jolts are let
/// through instead of cutting the slide short. Lifting it (to reposition, like a mouse) or tapping the screen moves
/// nothing. Thresholds follow the noise measured while the phone rests.
/// Same algorithm and numbers as the web page.
private struct Slide {
    static let aStart = 0.25, aRestart = 0.9, quietA = 0.15, quietRot = 0.15
    static let quietS = 0.08, quietSFast = 0.25, blockS = 0.4, tapAz = 1.5, tapS = 0.15, joltS = 0.15
    static let flat = 0.966, noise0 = 0.03, dampAfter = 0.04, dampTau = 0.15, onsetTau = 0.15

    var vx = 0.0, vy = 0.0
    var ox = 0.0, oy = 0.0            // speed gathered from the onset of a push, before it was strong enough
    var peak = 0.0                    // top speed of the current stroke
    var rx = 0.0, ry = 0.0            // recent direction of travel (speed smoothed over ~0.1 s)
    var moving = false
    var last: Double?
    var quietSince: Double?
    var settleUntil = 0.0, blockUntil = 0.0, bx = 0.0, by = 0.0
    var noise2 = Slide.noise0 * Slide.noise0      // resting noise level (variance per axis), learnt on the fly
    var joltUntil = 0.0, jx = 0.0, jy = 0.0       // jolt under way, and the speed when it hit

    mutating func stop(at t: Double) {
        let recent = (rx * rx + ry * ry).squareRoot()
        if peak > 0.02 && recent > 0 {   // a real stroke just ended: its braking must not start a move back
            bx = rx / recent
            by = ry / recent
            blockUntil = t + Slide.blockS
        }
        vx = 0; vy = 0; rx = 0; ry = 0; peak = 0; ox = 0; oy = 0; joltUntil = 0
        moving = false
    }

    /// t in s; ax, ay, az: real acceleration in m/s2 (x right, y towards the top edge, z out of the screen);
    /// upZ: 1 when lying flat; rot: rotation speed in rad/s; wz: turn rate around z in rad/s (counter-clockwise
    /// seen from above). Returns the cursor move in pixels.
    mutating func update(t: Double, ax: Double, ay: Double, az: Double, upZ: Double, rot: Double, wz: Double,
                         speed: Double) -> (Double, Double) {
        let dt = last.map { min(max(t - $0, 0.004), 0.05) } ?? 0
        last = t
        if upZ < Slide.flat {                                                      // lifted or tilted
            stop(at: t)
            settleUntil = t + 0.15
            quietSince = nil
            return (0, 0)
        }
        if t < settleUntil { return (0, 0) }
        if abs(az) > Slide.tapAz {
            if !moving {                                                           // a tap while resting
                settleUntil = t + Slide.tapS
                return (0, 0)
            }
            if t >= joltUntil { jx = vx; jy = vy }                                 // a jolt while sliding
            joltUntil = t + Slide.joltS
        }
        let a = (ax * ax + ay * ay).squareRoot()
        if !moving && a < 0.3 && rot < Slide.quietRot {                            // learn the resting noise
            noise2 += 0.004 * ((ax * ax + ay * ay) / 2 - noise2)
        }
        let sigma = min(noise2.squareRoot(), 0.08)          // thresholds scale with it (noisier phone/desk = higher)
        let aStart = max(Slide.aStart, 6 * sigma), aRestart = max(Slide.aRestart, 10 * sigma)
        let quietA = max(Slide.quietA, 4 * sigma)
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
                if moving { stop(at: t) }
                return (0, 0)
            }
        } else {
            quietSince = nil
        }
        if !moving {
            // Remember the beginning of the push (it fades, so resting noise adds up to nothing).
            let fade = exp(-dt / Slide.onsetTau)
            ox = ox * fade + ax * dt
            oy = oy * fade + ay * dt
            if a < quietA { ox = 0; oy = 0 }
            let backwards = t < blockUntil && ax * bx + ay * by < 0
            if a < (backwards ? aRestart : aStart) { return (0, 0) }
            moving = true
            if ox * ax + oy * ay > 0 {                    // the slide started a little earlier: count that part
                vx = ox - ax * dt
                vy = oy - ay * dt
            }
        }
        // Speed in the phone's frame: add the push, and turn the speed the other way when the phone turns.
        let c = cos(wz * dt), s = sin(wz * dt)
        let qx = c * vx + s * vy, qy = -s * vx + c * vy
        vx = qx + ax * dt
        vy = qy + ay * dt
        let stopped: Bool
        if t < joltUntil {               // shaken: its ups and downs cancel out, so just keep adding them up
            (jx, jy) = (c * jx + s * jy, -s * jx + c * jy)
            stopped = false
        } else if joltUntil > 0 {        // shaking over: going against the speed it had before = stopped meanwhile
            stopped = vx * jx + vy * jy < 0
            joltUntil = 0
        } else {                         // the speed went through zero: braking overshot, stroke over
            stopped = vx * qx + vy * qy < 0
        }
        if stopped {
            stop(at: t)
            return (0, 0)
        }
        let mix = min(dt / 0.1, 1)
        (rx, ry) = (c * rx + s * ry, -s * rx + c * ry)
        rx += mix * (vx - rx)
        ry += mix * (vy - ry)
        peak = max(peak, (vx * vx + vy * vy).squareRoot())
        let mmPerS = (vx * vx + vy * vy).squareRoot() * 1000
        let k = 10 * speed * (0.6 + 0.8 * min(mmPerS / 300, 1))                    // pixels per mm, faster = farther
        return (vx * dt * 1000 * k, -vy * dt * 1000 * k)
    }
}

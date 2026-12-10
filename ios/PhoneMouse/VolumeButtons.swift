import AVFoundation
import MediaPlayer
import UIKit

/// Turns the volume buttons into clicks. iOS gives apps no direct access to them, so this watches the system
/// volume instead: a press nudges it, we note which way it went and put it straight back. An invisible volume view
/// stops iOS from showing its volume pop-up meanwhile. Volume up = "l" (left click), volume down = "r" (right click).
final class VolumeButtons {
    var onPress: ((String) -> Void)?

    private let audio = AVAudioSession.sharedInstance()
    private let volumeView = MPVolumeView(frame: CGRect(x: -200, y: -200, width: 20, height: 20))
    private var observation: NSKeyValueObservation?
    private var home: Float = 0.5
    private var ignoreUntil: CFTimeInterval = 0
    private var lastPress: CFTimeInterval = 0

    func install(in view: UIView) {
        volumeView.alpha = 0.01                     // present but invisible: that alone hides the volume pop-up
        view.addSubview(volumeView)
        _ = NotificationCenter.default.addObserver(forName: UIApplication.didBecomeActiveNotification,
                                                   object: nil, queue: .main) { [weak self] _ in
            self?.activate()
        }
        activate()
    }

    private func activate() {
        // An active audio session is what lets the app see volume changes. Mixing with others: music keeps playing.
        try? audio.setCategory(.playback, mode: .default, options: [.mixWithOthers])
        try? audio.setActive(true)
        // Keep the level one step inside the range, so a press always changes it, even at full or zero volume.
        let current = audio.outputVolume
        home = min(max(current, 1.0 / 16), 15.0 / 16)
        if home != current { setVolume(home) }
        observation = audio.observe(\.outputVolume, options: [.old, .new]) { [weak self] _, change in
            guard let old = change.oldValue, let new = change.newValue else { return }
            DispatchQueue.main.async { self?.changed(from: old, to: new) }
        }
    }

    private func changed(from old: Float, to new: Float) {
        let now = CACurrentMediaTime()
        if abs(new - home) < 0.001 || now < ignoreUntil { return }     // that's us putting the volume back
        let repeating = now - lastPress < 0.15                          // holding a button repeats: one click only
        lastPress = now
        setVolume(home)
        if !repeating { onPress?(new > old ? "l" : "r") }
    }

    private func setVolume(_ value: Float) {
        ignoreUntil = CACurrentMediaTime() + 0.05
        guard let slider = volumeView.subviews.compactMap({ $0 as? UISlider }).first else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.01) { slider.value = value }
    }
}

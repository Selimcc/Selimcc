import AVFoundation
import MediaPlayer
import UIKit

/// Second route for the volume buttons: watch the system volume. A press nudges it, we note which way it went and
/// put it straight back. The app plays silence (mixed with other apps, so music keeps playing): without audio
/// playing, the buttons may set the ringer instead of the volume and nothing would be seen. An invisible volume
/// view stops iOS from showing its volume pop-up. Volume up = "l" (left click), volume down = "r" (right click).
/// Everything it sees is reported through onLog (it ends up in phone_mouse.log on the computer).
final class VolumeButtons {
    var onPress: ((String) -> Void)?
    var onLog: ((String) -> Void)?

    private let audio = AVAudioSession.sharedInstance()
    private let volumeView = MPVolumeView(frame: CGRect(x: -200, y: -200, width: 20, height: 20))
    private let engine = AVAudioEngine()
    private let silence = AVAudioPlayerNode()
    private let format = AVAudioFormat(standardFormatWithSampleRate: 44_100, channels: 1)
    private var observation: NSKeyValueObservation?
    private var home: Float?
    private var ignoreUntil: CFTimeInterval = 0
    private var lastPress: CFTimeInterval = 0

    func install(in view: UIView) {
        volumeView.alpha = 0.01                     // present but invisible: that alone hides the volume pop-up
        view.addSubview(volumeView)
        engine.attach(silence)
        engine.connect(silence, to: engine.mainMixerNode, format: format)
        _ = NotificationCenter.default.addObserver(forName: UIApplication.didBecomeActiveNotification,
                                                   object: nil, queue: .main) { [weak self] _ in
            self?.activate()
        }
        _ = NotificationCenter.default.addObserver(forName: AVAudioSession.interruptionNotification,
                                                   object: nil, queue: .main) { [weak self] note in
            let kind = (note.userInfo?[AVAudioSessionInterruptionTypeKey] as? UInt).map { $0 == 1 ? "began" : "ended" }
            self?.onLog?("volume route: audio interruption \(kind ?? "?")")
        }
        activate()
    }

    private func activate() {
        do {
            try audio.setCategory(.playback, mode: .default, options: [.mixWithOthers])
            try audio.setActive(true)
        } catch {
            onLog?("volume route: audio session error \(error.localizedDescription)")
        }
        playSilence()
        // Keep the level one step inside the range, so a press always changes it. iOS 18+ can report 0 until the
        // volume first changes: in that case the first press sets the level instead.
        let current = audio.outputVolume
        if current > 0 {
            let level = min(max(current, 1.0 / 16), 15.0 / 16)
            home = level
            if level != current { setVolume(level) }
        }
        let slider = volumeView.subviews.contains { $0 is UISlider }
        onLog?("volume route: category \(audio.category.rawValue), silence playing \(engine.isRunning), "
               + "volume \(current), other audio \(audio.isOtherAudioPlaying), slider \(slider)")
        observation = audio.observe(\.outputVolume, options: [.old, .new]) { [weak self] _, change in
            guard let old = change.oldValue, let new = change.newValue else { return }
            DispatchQueue.main.async { self?.changed(from: old, to: new) }
        }
    }

    private func playSilence() {
        guard !engine.isRunning, let format,
              let buffer = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: 44_100) else { return }
        buffer.frameLength = buffer.frameCapacity
        buffer.floatChannelData?[0].initialize(repeating: 0, count: Int(buffer.frameLength))
        do {
            try engine.start()
            silence.scheduleBuffer(buffer, at: nil, options: .loops)
            silence.play()
        } catch {
            onLog?("volume route: can't play silence \(error.localizedDescription)")
        }
    }

    private func changed(from old: Float, to new: Float) {
        let now = CACurrentMediaTime()
        if let home, abs(new - home) < 0.001 {                         // that's us putting the volume back
            onLog?("volume route: volume back to \(new)")
            return
        }
        if now < ignoreUntil {
            onLog?("volume route: volume \(old) -> \(new) (ignored, just reset)")
            return
        }
        let repeating = now - lastPress < 0.15                          // holding a button repeats: one click only
        lastPress = now
        let level = home ?? min(max(old, 1.0 / 16), 15.0 / 16)
        home = level
        setVolume(level)
        onLog?("volume route: volume \(old) -> \(new)\(repeating ? " (repeat)" : "")")
        if !repeating { onPress?(new > old ? "l" : "r") }
    }

    private func setVolume(_ value: Float) {
        ignoreUntil = CACurrentMediaTime() + 0.05
        guard let slider = volumeView.subviews.compactMap({ $0 as? UISlider }).first else { return }
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.01) { slider.value = value }
    }
}

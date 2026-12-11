import AVFoundation
import AVKit
import UIKit

/// Root view that can be first responder: the camera-button events that carry the volume-button presses follow the
/// responder chain, so the view that holds their interaction has to be in it. Also reports any hardware "press"
/// it gets (for the diagnostics).
final class ResponderView: UIView {
    var onPress: ((String) -> Void)?
    override var canBecomeFirstResponder: Bool { true }

    override func pressesBegan(_ presses: Set<UIPress>, with event: UIPressesEvent?) {
        for press in presses { onPress?("press began: type \(press.type.rawValue), key \(press.key?.keyCode.rawValue ?? -1)") }
        super.pressesBegan(presses, with: event)
    }

    override func pressesEnded(_ presses: Set<UIPress>, with event: UIPressesEvent?) {
        for press in presses { onPress?("press ended: type \(press.type.rawValue)") }
        super.pressesEnded(presses, with: event)
    }
}

/// The whole app: it streams the phone's motion to the computer (which moves the cursor, see phone_mouse.py) and
/// sends the clicks: volume buttons and on-screen buttons.
final class MouseViewController: UIViewController, AVCaptureMetadataOutputObjectsDelegate {
    private let link = Link()
    private let motion = MotionStream()
    private let volumeButtons = VolumeButtons()
    private let defaults = UserDefaults.standard
    private var held = Set<String>()

    private var tableMode = false
    private var paused = false
    private var speed: Float = 1
    private var flipX = false
    private var flipY = false

    // The volume buttons can reach the app by two routes; the screen (and phone_mouse.log) shows which one works.
    private var seen: [String: Int] = [:]
    private var lastVolumePress: [String: (time: CFTimeInterval, route: String)] = [:]
    private var captureInteraction: AVCaptureEventInteraction?

    // The camera scans the QR code. It also stays on: iOS only sends volume-button presses to its camera-button
    // API while the camera is running.
    private let session = AVCaptureSession()
    private let sessionQueue = DispatchQueue(label: "camera")
    private let qrOutput = AVCaptureMetadataOutput()
    private lazy var preview: AVCaptureVideoPreviewLayer = {
        let layer = AVCaptureVideoPreviewLayer(session: self.session)
        layer.videoGravity = .resizeAspectFill
        return layer
    }()
    private var scanning = false

    private let statusDot = UIView()
    private let statusLabel = UILabel()
    private let buttonsLabel = UILabel()
    private let cameraThumb = UIView()
    private let wheel = UIView()
    private let scanner = UIView()
    private let speedSlider = UISlider()
    private lazy var leftButton = makeButton("L", size: 26, weight: .semibold)
    private lazy var rightButton = makeButton("R", size: 26, weight: .semibold)
    private lazy var pauseButton = makeButton("Pause motion")
    private lazy var modeButton = makeButton("")
    private lazy var flipXButton = makeButton("Flip ↔", size: 13)
    private lazy var flipYButton = makeButton("Flip ↕", size: 13)
    private lazy var pairButton = makeButton("Pair", size: 13)
    private lazy var cancelScanButton = makeButton("Cancel")

    override var preferredStatusBarStyle: UIStatusBarStyle { .lightContent }

    override func loadView() {
        let root = ResponderView()
        root.onPress = { [weak self] text in self?.diag(text) }
        view = root
    }

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = UIColor.pmBackground
        buildLayout()
        wireControls()

        link.onStatus = { [weak self] text, ok in self?.setStatus(text, ok) }
        link.onOpen = { [weak self] in self?.hello() }
        motion.onSample = { [weak self] text in
            guard let self, !self.paused, !self.scanning, self.link.isConnected else { return }
            self.link.sendText(text)
        }
        setUpVolumeButtons()
        diag("app started: \(UIDevice.current.model), iOS \(UIDevice.current.systemVersion)")

        if let computer = defaults.url(forKey: "computer") {
            showScanner(false)
            link.connect(to: computer)
        } else {
            showScanner(true)
            setStatus("Not paired yet", false)
        }
        startCamera()
        if motion.isAvailable { motion.start() } else { setStatus("This phone has no motion sensors", false) }

        _ = NotificationCenter.default.addObserver(forName: UIApplication.willResignActiveNotification,
                                                   object: nil, queue: .main) { [weak self] _ in
            self?.releaseAll()
        }
        _ = NotificationCenter.default.addObserver(forName: UIApplication.didBecomeActiveNotification,
                                                   object: nil, queue: .main) { [weak self] _ in
            self?.view.becomeFirstResponder()
        }
    }

    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)
        UIApplication.shared.isIdleTimerDisabled = true    // keep the screen on while it's a mouse
        view.becomeFirstResponder()                       // puts the volume-button interaction in the responder chain
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        preview.frame = preview.superlayer?.bounds ?? .zero
        CATransaction.commit()
    }

    // MARK: Talking to the computer

    /// Sent each time the link (re)opens: the computer starts afresh with this app's settings.
    private func hello() {
        let version = Bundle.main.infoDictionary?["CFBundleShortVersionString"] as? String ?? "?"
        link.send(["t": "hi", "v": version])
        sendConfig()
    }

    private func sendConfig() {
        link.send(["t": "cfg", "mode": tableMode ? "table" : "air", "paused": paused, "speed": Double(speed),
                   "fx": flipX, "fy": flipY])
    }

    /// Diagnostics: written to phone_mouse.log on the computer (kept until the link is up).
    private func diag(_ text: String) {
        link.send(["t": "log", "m": text])
    }

    // MARK: Volume buttons

    private func setUpVolumeButtons() {
        // Route 2: watching the system volume. Works without the camera, but a press is a whole click.
        volumeButtons.onPress = { [weak self] button in self?.volumeRoute(button) }
        volumeButtons.onLog = { [weak self] text in self?.diag(text) }
        volumeButtons.install(in: view)
        // What iOS itself says about the volume (logged only, to see what reaches the app).
        for name in ["SystemVolumeDidChange", "AVSystemController_SystemVolumeDidChangeNotification"] {
            _ = NotificationCenter.default.addObserver(forName: Notification.Name(name), object: nil,
                                                       queue: .main) { [weak self] note in
                self?.diag("\(name): \(note.userInfo.map { "\($0)" } ?? "")")
            }
        }
        showButtonStats()
    }

    /// Route 1: Apple's camera-button API (iOS 17.2+). It needs the camera running, this view in the responder
    /// chain, and to be enabled (it starts off). It reports press and release, so holding Vol+ drags.
    private func installCameraRoute() {
        guard captureInteraction == nil else { return }
        let interaction = AVCaptureEventInteraction(primary: { [weak self] event in
            self?.cameraRoute("r", event.phase)                // volume down
        }, secondary: { [weak self] event in
            self?.cameraRoute("l", event.phase)                // volume up
        })
        interaction.isEnabled = true
        if #available(iOS 26.0, *) { AVCaptureEventInteraction.defaultCaptureSoundDisabled = true }
        view.addInteraction(interaction)
        captureInteraction = interaction
        view.becomeFirstResponder()
        diag("camera route: interaction enabled \(interaction.isEnabled), first responder \(view.isFirstResponder), "
             + "in window \(view.window != nil)")
    }

    private func cameraRoute(_ button: String, _ phase: AVCaptureEventPhase) {
        let name = button == "l" ? "Vol+" : "Vol-"
        switch phase {
        case .began:
            seen["camera", default: 0] += 1
            lastVolumePress[button] = (CACurrentMediaTime(), "camera")
            diag("camera route: \(name) down")
            showButtonStats()
            press(button)
        case .ended:
            diag("camera route: \(name) up")
            release(button)
        default:
            diag("camera route: \(name) cancelled")
            release(button)
        }
    }

    private func volumeRoute(_ button: String) {
        seen["volume", default: 0] += 1
        showButtonStats()
        if let last = lastVolumePress[button], last.route != "volume", CACurrentMediaTime() - last.time < 0.5 {
            return                                              // already handled by the camera route
        }
        lastVolumePress[button] = (CACurrentMediaTime(), "volume")
        click(button)
    }

    private func showButtonStats(_ problem: String? = nil) {
        var text = "Volume buttons seen: \(seen["camera", default: 0]) via camera, \(seen["volume", default: 0]) via volume"
        if let problem { text += " (\(problem))" }
        buttonsLabel.text = text
    }

    // MARK: Clicks

    /// A press seen through the volume is a whole click: iOS doesn't say when the button is let go.
    private func click(_ button: String) {
        guard !held.contains(button) else { return }
        press(button)
        DispatchQueue.main.asyncAfter(deadline: .now() + 0.08) { [weak self] in self?.release(button) }
    }

    /// The computer steadies the click (puts back the wobble of the press, holds the cursor a moment).
    private func press(_ button: String) {
        guard held.insert(button).inserted else { return }
        link.send(["t": "d", "b": button])
        paint(button, pressed: true)
    }

    private func release(_ button: String) {
        guard held.remove(button) != nil else { return }
        link.send(["t": "u", "b": button])
        paint(button, pressed: false)
    }

    private func releaseAll() {
        for button in held { release(button) }
    }

    private func paint(_ button: String, pressed: Bool) {
        let target = button == "l" ? leftButton : rightButton
        target.backgroundColor = pressed ? UIColor.pmAccent : UIColor.pmPanel
    }

    @objc private func scrolled(_ pan: UIPanGestureRecognizer) {
        switch pan.state {
        case .began, .changed:
            if pan.state == .began { wheel.layer.borderColor = UIColor.pmAccent.cgColor }
            let dy = pan.translation(in: wheel).y
            pan.setTranslation(.zero, in: wheel)
            if dy != 0 { link.send(["t": "s", "n": Double(dy) / 22]) }    // finger down = page follows it
        default:
            wheel.layer.borderColor = UIColor.pmEdge.cgColor
        }
    }

    private func toggleMode() {
        tableMode.toggle()
        defaults.set(tableMode, forKey: "tableMode")
        showMode()
        sendConfig()
    }

    private func showMode() {
        let centered = NSMutableParagraphStyle()
        centered.alignment = .center
        let title = NSMutableAttributedString(string: tableMode ? "Table mouse" : "Air mouse", attributes: [
            .font: UIFont.systemFont(ofSize: 16, weight: .medium), .foregroundColor: UIColor.white,
            .paragraphStyle: centered])
        title.append(NSAttributedString(string: tableMode ? "\nslide it flat on the table" : "\naim it at the screen",
                                        attributes: [.font: UIFont.systemFont(ofSize: 12),
                                                     .foregroundColor: UIColor.pmMuted, .paragraphStyle: centered]))
        modeButton.setAttributedTitle(title, for: .normal)
        modeButton.layer.borderColor = (tableMode ? UIColor.pmAccent : UIColor.pmEdge).cgColor
    }

    private func togglePause() {
        paused.toggle()
        pauseButton.setTitle(paused ? "Resume motion" : "Pause motion", for: .normal)
        pauseButton.backgroundColor = paused ? UIColor.pmPaused : UIColor.pmPanel
        sendConfig()
    }

    // MARK: Camera (QR code, and the volume buttons' camera route)

    private func startCamera() {
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized:
            runCamera()
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .video) { granted in
                DispatchQueue.main.async {
                    if granted { self.runCamera() } else { self.cameraRefused() }
                }
            }
        default:
            cameraRefused()
        }
    }

    private func cameraRefused() {
        diag("camera: not allowed")
        showButtonStats("camera off: allow it in Settings > Phone Mouse")
    }

    private func runCamera() {
        let wantsQR = scanning
        for (name, kind) in [(AVCaptureSession.runtimeErrorNotification, "error"),
                             (AVCaptureSession.wasInterruptedNotification, "interrupted"),
                             (AVCaptureSession.interruptionEndedNotification, "back")] {
            _ = NotificationCenter.default.addObserver(forName: name, object: session, queue: .main) { [weak self] note in
                self?.diag("camera \(kind): \(note.userInfo.map { "\($0)" } ?? "")")
            }
        }
        sessionQueue.async { [self] in
            if session.inputs.isEmpty {
                session.beginConfiguration()
                session.automaticallyConfiguresApplicationAudioSession = false   // leave the silent audio alone
                if let camera = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .back),
                   let input = try? AVCaptureDeviceInput(device: camera), session.canAddInput(input) {
                    session.addInput(input)
                }
                let photo = AVCapturePhotoOutput()             // never used: makes this a regular photo session
                if session.canAddOutput(photo) { session.addOutput(photo) }
                if session.canAddOutput(qrOutput) {
                    session.addOutput(qrOutput)
                    qrOutput.setMetadataObjectsDelegate(self, queue: .main)
                }
                session.commitConfiguration()
            }
            let canScan = qrOutput.availableMetadataObjectTypes.contains(.qr)
            qrOutput.metadataObjectTypes = wantsQR && canScan ? [.qr] : []
            if !session.isRunning { session.startRunning() }
            let state = "running \(session.isRunning), inputs \(session.inputs.count), outputs \(session.outputs.count)"
            DispatchQueue.main.async {
                self.diag("camera: \(state)")
                self.installCameraRoute()
            }
        }
    }

    private func showScanner(_ on: Bool) {
        scanning = on
        scanner.isHidden = !on
        cancelScanButton.isHidden = defaults.url(forKey: "computer") == nil
        preview.removeFromSuperlayer()
        let host = on ? scanner : cameraThumb
        host.layer.insertSublayer(preview, at: 0)
        view.setNeedsLayout()
        sessionQueue.async { [self] in
            let canScan = qrOutput.availableMetadataObjectTypes.contains(.qr)
            qrOutput.metadataObjectTypes = on && canScan ? [.qr] : []
        }
    }

    func metadataOutput(_ output: AVCaptureMetadataOutput, didOutput metadataObjects: [AVMetadataObject],
                        from connection: AVCaptureConnection) {
        guard scanning else { return }
        for case let code as AVMetadataMachineReadableCodeObject in metadataObjects {
            guard let text = code.stringValue, let url = URL(string: text), url.scheme == "https",
                  url.query?.contains("k=") == true else { continue }
            defaults.set(url, forKey: "computer")
            UINotificationFeedbackGenerator().notificationOccurred(.success)
            showScanner(false)
            link.connect(to: url)
            return
        }
    }

    private func setStatus(_ text: String, _ ok: Bool) {
        statusLabel.text = text
        statusDot.backgroundColor = ok ? UIColor.systemGreen : UIColor.systemRed
    }

    // MARK: Controls and layout

    private func wireControls() {
        let up: UIControl.Event = [.touchUpInside, .touchUpOutside, .touchCancel]
        leftButton.addAction(UIAction { [weak self] _ in self?.press("l") }, for: .touchDown)
        leftButton.addAction(UIAction { [weak self] _ in self?.release("l") }, for: up)
        rightButton.addAction(UIAction { [weak self] _ in self?.press("r") }, for: .touchDown)
        rightButton.addAction(UIAction { [weak self] _ in self?.release("r") }, for: up)
        wheel.addGestureRecognizer(UIPanGestureRecognizer(target: self, action: #selector(scrolled(_:))))
        pauseButton.addAction(UIAction { [weak self] _ in self?.togglePause() }, for: .touchUpInside)
        modeButton.titleLabel?.numberOfLines = 2
        modeButton.addAction(UIAction { [weak self] _ in self?.toggleMode() }, for: .touchUpInside)
        tableMode = defaults.bool(forKey: "tableMode")
        showMode()

        speedSlider.minimumValue = 0.3
        speedSlider.maximumValue = 3
        speed = defaults.object(forKey: "speed") as? Float ?? 1
        speedSlider.value = speed
        speedSlider.minimumTrackTintColor = UIColor.pmAccent
        speedSlider.addAction(UIAction { [weak self] _ in
            guard let self else { return }
            self.speed = self.speedSlider.value
            self.defaults.set(self.speed, forKey: "speed")
            self.sendConfig()
        }, for: .valueChanged)

        flipX = defaults.bool(forKey: "flipX")
        flipY = defaults.bool(forKey: "flipY")
        paintChip(flipXButton, on: flipX)
        paintChip(flipYButton, on: flipY)
        flipXButton.addAction(UIAction { [weak self] _ in
            guard let self else { return }
            self.flipX.toggle()
            self.defaults.set(self.flipX, forKey: "flipX")
            self.paintChip(self.flipXButton, on: self.flipX)
            self.sendConfig()
        }, for: .touchUpInside)
        flipYButton.addAction(UIAction { [weak self] _ in
            guard let self else { return }
            self.flipY.toggle()
            self.defaults.set(self.flipY, forKey: "flipY")
            self.paintChip(self.flipYButton, on: self.flipY)
            self.sendConfig()
        }, for: .touchUpInside)
        pairButton.addAction(UIAction { [weak self] _ in self?.showScanner(true) }, for: .touchUpInside)
        cancelScanButton.addAction(UIAction { [weak self] _ in self?.showScanner(false) }, for: .touchUpInside)
    }

    private func makeButton(_ title: String, size: CGFloat = 17, weight: UIFont.Weight = .regular) -> UIButton {
        let button = UIButton(type: .system)
        button.setTitle(title, for: .normal)
        button.setTitleColor(UIColor.white, for: .normal)
        button.titleLabel?.font = UIFont.systemFont(ofSize: size, weight: weight)
        button.backgroundColor = UIColor.pmPanel
        button.layer.cornerRadius = 16
        button.layer.borderWidth = 1
        button.layer.borderColor = UIColor.pmEdge.cgColor
        return button
    }

    private func paintChip(_ chip: UIButton, on: Bool) {
        chip.layer.borderColor = (on ? UIColor.pmAccent : UIColor.pmEdge).cgColor
        chip.setTitleColor(on ? UIColor.white : UIColor.pmMuted, for: .normal)
    }

    private func buildLayout() {
        statusDot.backgroundColor = UIColor.systemRed
        statusDot.layer.cornerRadius = 4.5
        statusLabel.textColor = UIColor.pmMuted
        statusLabel.font = UIFont.systemFont(ofSize: 13)
        statusLabel.numberOfLines = 2
        cameraThumb.backgroundColor = UIColor.pmPanel
        cameraThumb.layer.cornerRadius = 10
        cameraThumb.clipsToBounds = true
        let statusRow = UIStackView(arrangedSubviews: [statusDot, statusLabel, cameraThumb])
        statusRow.spacing = 8
        statusRow.alignment = .center
        buttonsLabel.textColor = UIColor.pmMuted
        buttonsLabel.font = UIFont.systemFont(ofSize: 11)
        buttonsLabel.numberOfLines = 2
        let header = UIStackView(arrangedSubviews: [statusRow, buttonsLabel])
        header.axis = .vertical
        header.spacing = 4

        let wheelLabel = UILabel()
        wheelLabel.text = "SCROLL"
        wheelLabel.textColor = UIColor.pmMuted
        wheelLabel.font = UIFont.systemFont(ofSize: 11, weight: .medium)
        wheelLabel.transform = CGAffineTransform(rotationAngle: .pi / 2)
        wheel.addSubview(wheelLabel)
        wheel.layer.cornerRadius = 16
        wheel.layer.borderWidth = 1
        wheel.layer.borderColor = UIColor.pmEdge.cgColor
        let pad = UIStackView(arrangedSubviews: [leftButton, wheel, rightButton])
        pad.spacing = 8

        let speedLabel = UILabel()
        speedLabel.text = "Speed"
        speedLabel.textColor = UIColor.pmMuted
        speedLabel.font = UIFont.systemFont(ofSize: 13)
        let footer = UIStackView(arrangedSubviews: [speedLabel, speedSlider, flipXButton, flipYButton, pairButton])
        footer.spacing = 8
        footer.alignment = .center

        let row = UIStackView(arrangedSubviews: [modeButton, pauseButton])
        row.spacing = 8
        row.distribution = .fillEqually
        let column = UIStackView(arrangedSubviews: [header, pad, row, footer])
        column.axis = .vertical
        column.spacing = 10
        view.addSubview(column)

        let hint = UILabel()
        hint.text = "Scan the QR code that phone_mouse.py shows on your computer"
        hint.textColor = UIColor.white
        hint.font = UIFont.systemFont(ofSize: 17, weight: .semibold)
        hint.numberOfLines = 0
        hint.textAlignment = .center
        let scanStack = UIStackView(arrangedSubviews: [hint, cancelScanButton])
        scanStack.axis = .vertical
        scanStack.spacing = 14
        scanner.backgroundColor = UIColor.black
        scanner.addSubview(scanStack)
        view.addSubview(scanner)

        for item in [column, scanner, scanStack, wheelLabel] as [UIView] {
            item.translatesAutoresizingMaskIntoConstraints = false
        }
        let safe = view.safeAreaLayoutGuide
        NSLayoutConstraint.activate([
            column.topAnchor.constraint(equalTo: safe.topAnchor, constant: 8),
            column.bottomAnchor.constraint(equalTo: safe.bottomAnchor, constant: -8),
            column.leadingAnchor.constraint(equalTo: safe.leadingAnchor, constant: 12),
            column.trailingAnchor.constraint(equalTo: safe.trailingAnchor, constant: -12),
            statusDot.widthAnchor.constraint(equalToConstant: 9),
            statusDot.heightAnchor.constraint(equalToConstant: 9),
            cameraThumb.widthAnchor.constraint(equalToConstant: 40),
            cameraThumb.heightAnchor.constraint(equalToConstant: 40),
            wheel.widthAnchor.constraint(equalToConstant: 60),
            leftButton.widthAnchor.constraint(equalTo: rightButton.widthAnchor),
            wheelLabel.centerXAnchor.constraint(equalTo: wheel.centerXAnchor),
            wheelLabel.centerYAnchor.constraint(equalTo: wheel.centerYAnchor),
            row.heightAnchor.constraint(equalToConstant: 76),
            flipXButton.widthAnchor.constraint(equalToConstant: 64),
            flipYButton.widthAnchor.constraint(equalToConstant: 64),
            pairButton.widthAnchor.constraint(equalToConstant: 56),
            flipXButton.heightAnchor.constraint(equalToConstant: 36),
            flipYButton.heightAnchor.constraint(equalToConstant: 36),
            pairButton.heightAnchor.constraint(equalToConstant: 36),
            scanner.topAnchor.constraint(equalTo: view.topAnchor),
            scanner.bottomAnchor.constraint(equalTo: view.bottomAnchor),
            scanner.leadingAnchor.constraint(equalTo: view.leadingAnchor),
            scanner.trailingAnchor.constraint(equalTo: view.trailingAnchor),
            scanStack.leadingAnchor.constraint(equalTo: scanner.leadingAnchor, constant: 24),
            scanStack.trailingAnchor.constraint(equalTo: scanner.trailingAnchor, constant: -24),
            scanStack.bottomAnchor.constraint(equalTo: scanner.safeAreaLayoutGuide.bottomAnchor, constant: -24),
            cancelScanButton.heightAnchor.constraint(equalToConstant: 52),
        ])
        // The click buttons take all the height that's left; the slider takes the spare width.
        pad.setContentHuggingPriority(UILayoutPriority(1), for: .vertical)
        header.setContentHuggingPriority(.required, for: .vertical)
        footer.setContentHuggingPriority(.required, for: .vertical)
        speedSlider.setContentHuggingPriority(UILayoutPriority(1), for: .horizontal)
        statusLabel.setContentHuggingPriority(UILayoutPriority(1), for: .horizontal)
        statusLabel.setContentCompressionResistancePriority(.defaultLow, for: .horizontal)
    }
}

private extension UIColor {
    static let pmBackground = UIColor(red: 0.04, green: 0.06, blue: 0.12, alpha: 1)
    static let pmPanel = UIColor(red: 0.075, green: 0.106, blue: 0.192, alpha: 1)
    static let pmEdge = UIColor(red: 0.141, green: 0.192, blue: 0.31, alpha: 1)
    static let pmMuted = UIColor(red: 0.54, green: 0.584, blue: 0.714, alpha: 1)
    static let pmAccent = UIColor(red: 0.294, green: 0.525, blue: 1, alpha: 1)
    static let pmPaused = UIColor(red: 0.17, green: 0.13, blue: 0.07, alpha: 1)
}

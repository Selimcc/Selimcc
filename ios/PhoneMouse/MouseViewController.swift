import AVFoundation
import AVKit
import UIKit

/// The whole app: volume buttons = mouse buttons, gyroscope = cursor, plus on-screen controls.
final class MouseViewController: UIViewController, AVCaptureMetadataOutputObjectsDelegate {
    private let link = Link()
    private let pointer = Pointer()
    private let defaults = UserDefaults.standard
    private var held = Set<String>()
    private var recentMoves: [(t: CFTimeInterval, dx: Double, dy: Double)] = []

    // The camera scans the QR code, and has to keep running: iOS only hands the volume buttons
    // to an app that is using its camera.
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

    override func viewDidLoad() {
        super.viewDidLoad()
        view.backgroundColor = UIColor.pmBackground
        buildLayout()
        wireControls()

        link.onStatus = { [weak self] text, ok in self?.setStatus(text, ok) }
        pointer.onMove = { [weak self] dx, dy in self?.move(dx, dy) }
        setUpVolumeButtons()

        if let computer = defaults.url(forKey: "computer") {
            showScanner(false)
            link.connect(to: computer)
        } else {
            showScanner(true)
            setStatus("Not paired yet", false)
        }
        startCamera()
        if pointer.isAvailable { pointer.start() } else { setStatus("This phone has no gyroscope", false) }

        _ = NotificationCenter.default.addObserver(forName: UIApplication.willResignActiveNotification,
                                               object: nil, queue: .main) { [weak self] _ in
            self?.releaseAll()
        }
    }

    override func viewDidAppear(_ animated: Bool) {
        super.viewDidAppear(animated)
        UIApplication.shared.isIdleTimerDisabled = true    // keep the screen on while it's a mouse
    }

    override func viewDidLayoutSubviews() {
        super.viewDidLayoutSubviews()
        CATransaction.begin()
        CATransaction.setDisableActions(true)
        preview.frame = preview.superlayer?.bounds ?? .zero
        CATransaction.commit()
    }

    // MARK: Volume buttons

    private func setUpVolumeButtons() {
        // Apple's hardware-button API for camera apps (iOS 17.2+). Volume up = left click,
        // volume down = right click, holding = dragging. The volume itself no longer changes.
        let buttons = AVCaptureEventInteraction(primary: { [weak self] event in
            self?.hardwareButton("r", event.phase)             // volume down
        }, secondary: { [weak self] event in
            self?.hardwareButton("l", event.phase)             // volume up
        })
        view.addInteraction(buttons)
        if #available(iOS 26.0, *) { AVCaptureEventInteraction.defaultCaptureSoundDisabled = true }
    }

    private func hardwareButton(_ button: String, _ phase: AVCaptureEventPhase) {
        if phase == .began { press(button) } else { release(button) }    // .ended or .cancelled
    }

    // MARK: Clicks

    private func press(_ button: String) {
        guard held.insert(button).inserted else { return }
        undoWobble()
        pointer.freeze(for: 0.15)                          // pressing wobbles the phone: keep the cursor still
        link.send(["t": "d", "b": button])
        paint(button, pressed: true)
    }

    private func release(_ button: String) {
        guard held.remove(button) != nil else { return }
        pointer.freeze(for: 0.08)
        link.send(["t": "u", "b": button])
        paint(button, pressed: false)
    }

    /// Every cursor move goes through here, so a click can undo the last few pixels (see undoWobble).
    private func move(_ dx: Double, _ dy: Double) {
        let now = CACurrentMediaTime()
        recentMoves.append((t: now, dx: dx, dy: dy))
        recentMoves.removeAll { now - $0.t > 0.2 }
        link.send(["t": "m", "dx": dx, "dy": dy])
    }

    /// Pressing a button nudges the phone a split second before the press registers. If the cursor only moved a
    /// little in that moment, put it back, so the click lands where you were pointing.
    private func undoWobble() {
        let now = CACurrentMediaTime()
        var sx = 0.0, sy = 0.0
        for item in recentMoves where now - item.t <= 0.15 {
            sx += item.dx
            sy += item.dy
        }
        recentMoves.removeAll()
        if (sx != 0 || sy != 0) && (sx * sx + sy * sy).squareRoot() <= 80 {
            link.send(["t": "m", "dx": -sx, "dy": -sy])
        }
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
            if pan.state == .began {
                pointer.freeze(for: .infinity)             // keep the cursor still while scrolling
                wheel.layer.borderColor = UIColor.pmAccent.cgColor
            }
            let dy = pan.translation(in: wheel).y
            pan.setTranslation(.zero, in: wheel)
            if dy != 0 { link.send(["t": "s", "n": Double(dy) / 22]) }    // finger down = page follows it
        default:
            pointer.unfreeze(after: 0.12)
            wheel.layer.borderColor = UIColor.pmEdge.cgColor
        }
    }

    private func toggleMode() {
        pointer.tableMode.toggle()
        defaults.set(pointer.tableMode, forKey: "tableMode")
        showMode()
    }

    private func showMode() {
        let table = pointer.tableMode
        let centered = NSMutableParagraphStyle()
        centered.alignment = .center
        let title = NSMutableAttributedString(string: table ? "Table mouse" : "Air mouse", attributes: [
            .font: UIFont.systemFont(ofSize: 16, weight: .medium), .foregroundColor: UIColor.white,
            .paragraphStyle: centered])
        title.append(NSAttributedString(string: table ? "\nslide it flat on the table" : "\naim it at the screen",
                                        attributes: [.font: UIFont.systemFont(ofSize: 12),
                                                     .foregroundColor: UIColor.pmMuted, .paragraphStyle: centered]))
        modeButton.setAttributedTitle(title, for: .normal)
        modeButton.layer.borderColor = (table ? UIColor.pmAccent : UIColor.pmEdge).cgColor
    }

    private func togglePause() {
        pointer.paused.toggle()
        pauseButton.setTitle(pointer.paused ? "Resume motion" : "Pause motion", for: .normal)
        pauseButton.backgroundColor = pointer.paused ? UIColor.pmPaused : UIColor.pmPanel
    }

    // MARK: Camera (QR code, and keeping the volume buttons)

    private func startCamera() {
        switch AVCaptureDevice.authorizationStatus(for: .video) {
        case .authorized:
            configureCamera()
        case .notDetermined:
            AVCaptureDevice.requestAccess(for: .video) { granted in
                DispatchQueue.main.async {
                    if granted { self.configureCamera() } else { self.cameraRefused() }
                }
            }
        default:
            cameraRefused()
        }
    }

    private func cameraRefused() {
        setStatus("Camera is off: allow it in Settings > Phone Mouse (the volume buttons need it)", false)
    }

    private func configureCamera() {
        let wantsQR = scanning
        sessionQueue.async { [self] in
            session.beginConfiguration()
            if session.canSetSessionPreset(.vga640x480) { session.sessionPreset = .vga640x480 }
            if let camera = AVCaptureDevice.default(.builtInWideAngleCamera, for: .video, position: .back),
               let input = try? AVCaptureDeviceInput(device: camera), session.canAddInput(input) {
                session.addInput(input)
            }
            let photo = AVCapturePhotoOutput()             // never used: makes this a regular capture session
            if session.canAddOutput(photo) { session.addOutput(photo) }
            if session.canAddOutput(qrOutput) {
                session.addOutput(qrOutput)
                qrOutput.setMetadataObjectsDelegate(self, queue: .main)
                let canScan = qrOutput.availableMetadataObjectTypes.contains(.qr)
                qrOutput.metadataObjectTypes = wantsQR && canScan ? [.qr] : []
            }
            session.commitConfiguration()
            session.startRunning()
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
        pointer.tableMode = defaults.bool(forKey: "tableMode")
        showMode()

        speedSlider.minimumValue = 0.3
        speedSlider.maximumValue = 3
        speedSlider.value = defaults.object(forKey: "speed") as? Float ?? 1
        speedSlider.minimumTrackTintColor = UIColor.pmAccent
        pointer.speed = Double(speedSlider.value)
        speedSlider.addAction(UIAction { [weak self] _ in
            guard let self else { return }
            self.pointer.speed = Double(self.speedSlider.value)
            self.defaults.set(self.speedSlider.value, forKey: "speed")
        }, for: .valueChanged)

        pointer.flipX = defaults.bool(forKey: "flipX")
        pointer.flipY = defaults.bool(forKey: "flipY")
        paintChip(flipXButton, on: pointer.flipX)
        paintChip(flipYButton, on: pointer.flipY)
        flipXButton.addAction(UIAction { [weak self] _ in
            guard let self else { return }
            self.pointer.flipX.toggle()
            self.defaults.set(self.pointer.flipX, forKey: "flipX")
            self.paintChip(self.flipXButton, on: self.pointer.flipX)
        }, for: .touchUpInside)
        flipYButton.addAction(UIAction { [weak self] _ in
            guard let self else { return }
            self.pointer.flipY.toggle()
            self.defaults.set(self.pointer.flipY, forKey: "flipY")
            self.paintChip(self.flipYButton, on: self.pointer.flipY)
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
        let header = UIStackView(arrangedSubviews: [statusDot, statusLabel, cameraThumb])
        header.spacing = 8
        header.alignment = .center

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

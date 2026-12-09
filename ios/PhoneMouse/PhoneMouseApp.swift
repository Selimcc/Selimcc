import SwiftUI

@main
struct PhoneMouseApp: App {
    var body: some Scene {
        WindowGroup {
            MouseScreen()
                .ignoresSafeArea()
                .preferredColorScheme(.dark)
        }
    }
}

/// The screen itself is UIKit, because Apple's volume-button API for camera apps is a UIKit interaction.
struct MouseScreen: UIViewControllerRepresentable {
    func makeUIViewController(context: Context) -> MouseViewController { MouseViewController() }
    func updateUIViewController(_ controller: MouseViewController, context: Context) {}
}

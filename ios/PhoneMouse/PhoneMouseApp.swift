import UIKit

@main
final class AppDelegate: UIResponder, UIApplicationDelegate {}

/// One window whose root is the mouse screen. Plain UIKit (no SwiftUI wrapper): the camera-button events that
/// carry the volume-button presses follow the responder chain, so the screen's view must be in it.
final class SceneDelegate: UIResponder, UIWindowSceneDelegate {
    var window: UIWindow?

    func scene(_ scene: UIScene, willConnectTo session: UISceneSession,
               options connectionOptions: UIScene.ConnectionOptions) {
        guard let windowScene = scene as? UIWindowScene else { return }
        let window = UIWindow(windowScene: windowScene)
        window.overrideUserInterfaceStyle = .dark
        window.rootViewController = MouseViewController()
        window.makeKeyAndVisible()
        self.window = window
    }
}

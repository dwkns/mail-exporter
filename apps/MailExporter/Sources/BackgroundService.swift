import AppKit
import Foundation
import ServiceManagement

/// Keeps MailExporter running without a window, so agents (the MCP helper) can
/// always reach this app's socket. The app registers itself as a per-user
/// LaunchAgent (Contents/Library/LaunchAgents) — nothing to install by hand.
/// A clean quit (exit 0) is not restarted: stop means stop until next login.
enum BackgroundService {
    static let plistName = "com.dwkns.MailExporter.background.plist"
    private static let askedKey = "backgroundServiceRegistered"
    private static let wantedKey = "backgroundServiceWanted"

    /// True when launchd (or the MCP helper) started the app without a window.
    static let launchedInBackground = CommandLine.arguments.contains("--background")

    private static var service: SMAppService { SMAppService.agent(plistName: plistName) }

    static var status: SMAppService.Status { service.status }

    static var isEnabled: Bool { service.status == .enabled }

    /// "Needs approval" means macOS wants a tick in Login Items.
    static var statusText: String {
        switch service.status {
        case .enabled: return "On. MailExporter keeps running without a window."
        case .requiresApproval:
            return "Waiting for you to allow MailExporter in System Settings → General → Login Items & Extensions."
        case .notRegistered: return "Off. Agents can only reach MailExporter while its window is open."
        case .notFound: return "Not available in this build."
        @unknown default: return "Unknown."
        }
    }

    /// First launch turns it on; after that the user's choice sticks.
    static func registerOnFirstRun() {
        let defaults = UserDefaults.standard
        guard !defaults.bool(forKey: askedKey) else { return }
        defaults.set(true, forKey: askedKey)
        defaults.set(true, forKey: wantedKey)
        setEnabled(true)
    }

    @discardableResult
    static func setEnabled(_ on: Bool) -> String? {
        UserDefaults.standard.set(on, forKey: wantedKey)
        do {
            if on {
                if service.status != .enabled { try service.register() }
            } else if service.status != .notRegistered {
                try service.unregister()
            }
            return nil
        } catch {
            return error.localizedDescription
        }
    }

    /// Another MailExporter is already serving the socket.
    static func otherInstanceRunning() -> Bool {
        let me = ProcessInfo.processInfo.processIdentifier
        return NSRunningApplication
            .runningApplications(withBundleIdentifier: Bundle.main.bundleIdentifier ?? "com.dwkns.MailExporter")
            .contains { $0.processIdentifier != me && !$0.isTerminated }
    }
}

/// Menu bar icon: shows MailExporter is running, opens the window, quits for real.
@MainActor
final class StatusMenu: NSObject, NSMenuDelegate {
    static let shared = StatusMenu()
    private var item: NSStatusItem?
    private let background = NSMenuItem(title: "Keep Running in the Background", action: nil, keyEquivalent: "")

    func install() {
        guard item == nil else { return }
        let it = NSStatusBar.system.statusItem(withLength: NSStatusItem.squareLength)
        if let button = it.button {
            let img = NSImage(systemSymbolName: "envelope", accessibilityDescription: "MailExporter")
            img?.isTemplate = true
            button.image = img
            button.toolTip = "MailExporter"
        }
        let menu = NSMenu()
        menu.delegate = self
        let open = NSMenuItem(title: "Open MailExporter", action: #selector(openWindow), keyEquivalent: "")
        open.target = self
        menu.addItem(open)
        menu.addItem(.separator())
        background.action = #selector(toggleBackground)
        background.target = self
        menu.addItem(background)
        menu.addItem(.separator())
        let quit = NSMenuItem(title: "Quit MailExporter Completely", action: #selector(quitAll), keyEquivalent: "")
        quit.target = self
        menu.addItem(quit)
        it.menu = menu
        item = it
    }

    func menuNeedsUpdate(_ menu: NSMenu) {
        background.state = BackgroundService.isEnabled ? .on : .off
    }

    @objc private func openWindow() {
        AppDelegate.showWindow()
    }

    @objc private func toggleBackground() {
        BackgroundService.setEnabled(!BackgroundService.isEnabled)
    }

    @objc private func quitAll() {
        NSApp.terminate(nil)
    }
}

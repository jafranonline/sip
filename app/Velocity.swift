import AppKit

/// One limit as written to usage.json by usage_guard.py.
struct Limit: Decodable {
    let utilization: Double?
    let resets_at: String?
}

/// The cache file usage_guard.py refreshes on every check.
struct UsageCache: Decodable {
    let fetched_at: String?
    let session: Limit?
    let weekly: Limit?
    let error: String?
}

/// Written by usage_guard.py while Claude Code is frozen at a limit.
struct PauseState: Decodable {
    let reason: String
    let until: String
}

/// Menu bar item: session % and time to reset, red near the limit, paused state when the credit guard stops Claude Code.
@MainActor
final class Velocity: NSObject, NSApplicationDelegate, NSMenuDelegate {
    static let staleAfter: TimeInterval = 15 * 60
    static let redFromPercent = 90

    /// Velocity.app lives in <root>/build, modules sit beside it, so the app works wherever the repo is cloned.
    private let moduleDir = Bundle.main.bundleURL
        .deletingLastPathComponent().deletingLastPathComponent()
        .appendingPathComponent("claude-usage")
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let iso = ISO8601DateFormatter()
    private var cache: UsageCache?
    private var pauseState: PauseState?
    private var loadError: String?
    private var running = false
    private var timer: Timer?

    func applicationDidFinishLaunching(_ notification: Notification) {
        let menu = NSMenu()
        menu.delegate = self
        item.menu = menu
        reload()
        timer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.reload() }
        }
    }

    private func file(_ name: String) -> URL {
        moduleDir.appendingPathComponent(name)
    }

    /// Re-reads the cache and pause files; a missing or malformed cache is shown, not hidden.
    private func reload() {
        do {
            cache = try JSONDecoder().decode(UsageCache.self, from: Data(contentsOf: file("usage.json")))
            loadError = nil
        } catch {
            loadError = "Cannot read usage.json: \(error.localizedDescription)"
        }
        pauseState = (try? Data(contentsOf: file("pause.json"))).flatMap { try? JSONDecoder().decode(PauseState.self, from: $0) }
        renderTitle()
    }

    private func renderTitle() {
        var attributes: [NSAttributedString.Key: Any] = [.font: NSFont.menuBarFont(ofSize: 0)]
        if pauseState != nil || (sessionReset != nil && sessionPercent >= Self.redFromPercent) {
            attributes[.foregroundColor] = NSColor.systemRed
        }
        item.button?.attributedTitle = NSAttributedString(string: title, attributes: attributes)
    }

    func menuWillOpen(_ menu: NSMenu) {
        reload()
        menu.removeAllItems()
        var lines = [sessionLine, weeklyLine, statusLine]
        if let pauseState {
            lines.insert("Paused: \(pauseState.reason)", at: 0)
        }
        for line in lines {
            menu.addItem(NSMenuItem(title: line, action: nil, keyEquivalent: ""))
        }
        menu.addItem(.separator())
        let credits = NSMenuItem(title: "Allow usage credits", action: #selector(toggleCredits), keyEquivalent: "")
        credits.state = creditsAllowed ? .on : .off
        menu.addItem(credits)
        let refresh = NSMenuItem(title: running ? "Working…" : "Refresh now", action: #selector(refreshNow), keyEquivalent: "r")
        refresh.isEnabled = !running
        menu.addItem(refresh)
        menu.addItem(NSMenuItem(title: "Open log", action: #selector(openLog), keyEquivalent: ""))
        menu.addItem(NSMenuItem(title: "Edit settings", action: #selector(openConfig), keyEquivalent: ""))
        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "Quit Velocity", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))
        for entry in menu.items where entry.action != nil && entry.action != #selector(NSApplication.terminate(_:)) {
            entry.target = self
        }
    }

    private var config: [String: Any] {
        guard let data = try? Data(contentsOf: file("config.json")),
              let object = try? JSONSerialization.jsonObject(with: data) as? [String: Any] else { return [:] }
        return object
    }

    private var creditsAllowed: Bool {
        config["credits_allowed"] as? Bool ?? false
    }

    /// Flips credits_allowed in config.json, keeping every other key, then lets the guard act on it right away.
    @objc private func toggleCredits() {
        var updated = config
        guard !updated.isEmpty else {
            loadError = "Cannot read config.json, not changing it"
            return
        }
        updated["credits_allowed"] = !creditsAllowed
        do {
            let data = try JSONSerialization.data(withJSONObject: updated, options: [.prettyPrinted, .sortedKeys])
            try data.write(to: file("config.json"), options: .atomic)
        } catch {
            loadError = "Cannot save config.json: \(error.localizedDescription)"
            return
        }
        runGuard("refresh")
    }

    @objc private func refreshNow() {
        runGuard("refresh")
    }

    /// Runs one guard command in the background, then reloads.
    private func runGuard(_ command: String) {
        guard !running else { return }
        running = true
        let process = Process()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = [file("usage_guard.py").path, command]
        process.terminationHandler = { [weak self] _ in
            Task { @MainActor in
                self?.running = false
                self?.reload()
            }
        }
        do {
            try process.run()
        } catch {
            running = false
            loadError = "Cannot run usage_guard.py: \(error.localizedDescription)"
        }
    }

    @objc private func openLog() {
        NSWorkspace.shared.open(file("logs/guard.log"))
    }

    @objc private func openConfig() {
        NSWorkspace.shared.open(file("config.json"))
    }

    private func date(_ value: String?) -> Date? {
        value.flatMap { iso.date(from: $0) }
    }

    private var isStale: Bool {
        guard let fetched = date(cache?.fetched_at) else { return true }
        return Date().timeIntervalSince(fetched) > Self.staleAfter
    }

    /// Session reset in the future, or nil when no window is running.
    private var sessionReset: Date? {
        guard let reset = date(cache?.session?.resets_at), reset > Date() else { return nil }
        return reset
    }

    private var sessionPercent: Int {
        sessionReset == nil ? 0 : Int(cache?.session?.utilization ?? 0)
    }

    private var title: String {
        if let pauseState, let until = date(pauseState.until) {
            return "paused · \(duration(until.timeIntervalSinceNow))"
        }
        guard cache?.session != nil else { return "Claude ?" }
        let stale = isStale ? " ·?" : ""
        guard let reset = sessionReset else { return "idle\(stale)" }
        return "\(sessionPercent)% · \(duration(reset.timeIntervalSinceNow))\(stale)"
    }

    private func duration(_ seconds: TimeInterval) -> String {
        let minutes = max(0, Int(seconds / 60))
        if minutes >= 24 * 60 {
            return "\(minutes / (24 * 60))d\(minutes % (24 * 60) / 60)h"
        }
        return minutes >= 60 ? "\(minutes / 60)h\(String(format: "%02d", minutes % 60))" : "\(minutes)m"
    }

    private func clock(_ date: Date, withDay: Bool) -> String {
        let formatter = DateFormatter()
        formatter.dateFormat = withDay ? "EEE HH:mm" : "HH:mm"
        return formatter.string(from: date)
    }

    private var sessionLine: String {
        guard let reset = sessionReset else { return "Session: no active window" }
        return "Session \(sessionPercent)% · resets \(clock(reset, withDay: false)) (in \(duration(reset.timeIntervalSinceNow)))"
    }

    private var weeklyLine: String {
        guard let weekly = cache?.weekly, let reset = date(weekly.resets_at) else { return "Weekly: unknown" }
        return "Weekly \(Int(weekly.utilization ?? 0))% · resets \(clock(reset, withDay: true))"
    }

    private var statusLine: String {
        if let loadError { return loadError }
        if let error = cache?.error { return "Last check failed: \(error)" }
        guard let fetched = date(cache?.fetched_at) else { return "Not checked yet" }
        return "Updated \(duration(Date().timeIntervalSince(fetched))) ago"
    }
}

@main
enum VelocityMain {
    @MainActor
    static func main() {
        let app = NSApplication.shared
        let delegate = Velocity()
        app.delegate = delegate
        app.setActivationPolicy(.accessory)
        app.run()
    }
}

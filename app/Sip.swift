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

/// One account from config.json with the state files usage_guard.py keeps for it.
struct Account {
    let name: String
    let creditsAllowed: Bool
    var cache: UsageCache?
    var pause: PauseState?
    var cacheError: String?
}

/// Menu bar item: usage and time to reset per account, red near a limit, paused state when the credit guard stops Claude Code.
@MainActor
final class Sip: NSObject, NSApplicationDelegate, NSMenuDelegate {
    static let staleAfter: TimeInterval = 15 * 60
    static let redFromPercent = 90
    static let sessionHours = 5.0
    static let minPaceElapsed: TimeInterval = 10 * 60

    /// Sip.app lives in <root>/build, modules sit beside it, so the app works wherever the repo is cloned.
    private let moduleDir = Bundle.main.bundleURL
        .deletingLastPathComponent().deletingLastPathComponent()
        .appendingPathComponent("claude-usage")
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let iso = ISO8601DateFormatter()
    private var accounts: [Account] = []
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

    private func stateFile(_ account: String, _ name: String) -> URL {
        moduleDir.appendingPathComponent("state/\(account)/\(name)")
    }

    private func readConfig() throws -> [String: Any] {
        let data = try Data(contentsOf: file("config.json"))
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw CocoaError(.propertyListReadCorrupt)
        }
        return object
    }

    /// Re-reads config.json and every account's state files; a missing or malformed file is shown, not hidden.
    private func reload() {
        loadError = nil
        do {
            let entries = try readConfig()["accounts"] as? [[String: Any]] ?? []
            if entries.isEmpty { loadError = "config.json has no accounts, run usage_guard.py check to migrate it" }
            accounts = entries.compactMap { entry in
                guard let name = entry["name"] as? String else { return nil }
                var account = Account(name: name, creditsAllowed: entry["credits_allowed"] as? Bool ?? false)
                do {
                    account.cache = try JSONDecoder().decode(UsageCache.self, from: Data(contentsOf: stateFile(name, "usage.json")))
                } catch {
                    account.cacheError = "Cannot read usage.json: \(error.localizedDescription)"
                }
                account.pause = (try? Data(contentsOf: stateFile(name, "pause.json")))
                    .flatMap { try? JSONDecoder().decode(PauseState.self, from: $0) }
                return account
            }
        } catch {
            accounts = []
            loadError = "Cannot read config.json: \(error.localizedDescription)"
        }
        renderTitle()
    }

    private func renderTitle() {
        var attributes: [NSAttributedString.Key: Any] = [.font: NSFont.menuBarFont(ofSize: 0)]
        if accounts.contains(where: { $0.pause != nil || sessionPercent($0) >= Self.redFromPercent }) {
            attributes[.foregroundColor] = NSColor.systemRed
        }
        item.button?.attributedTitle = NSAttributedString(string: title, attributes: attributes)
    }

    func menuWillOpen(_ menu: NSMenu) {
        reload()
        menu.removeAllItems()
        if let loadError {
            menu.addItem(NSMenuItem(title: loadError, action: nil, keyEquivalent: ""))
        }
        for account in accounts {
            menu.addItem(NSMenuItem.sectionHeader(title: account.name))
            var lines = [sessionLine(account), weeklyLine(account), paceLine(account), statusLine(account)]
            if let pause = account.pause {
                lines.insert("Paused: \(pause.reason)", at: 0)
            }
            for line in lines {
                menu.addItem(NSMenuItem(title: line, action: nil, keyEquivalent: ""))
            }
            let credits = NSMenuItem(title: "Allow usage credits", action: #selector(toggleCredits(_:)), keyEquivalent: "")
            credits.representedObject = account.name
            credits.state = account.creditsAllowed ? .on : .off
            menu.addItem(credits)
            menu.addItem(.separator())
        }
        let refresh = NSMenuItem(title: running ? "Working…" : "Refresh now", action: #selector(refreshNow), keyEquivalent: "r")
        refresh.isEnabled = !running
        menu.addItem(refresh)
        let schedule = NSMenuItem(title: "Apply schedule", action: #selector(applySchedule), keyEquivalent: "")
        schedule.isEnabled = !running
        menu.addItem(schedule)
        menu.addItem(NSMenuItem(title: "Edit config", action: #selector(openConfig), keyEquivalent: ""))
        menu.addItem(NSMenuItem(title: "Open log", action: #selector(openLog), keyEquivalent: ""))
        menu.addItem(.separator())
        menu.addItem(NSMenuItem(title: "Quit Sip", action: #selector(NSApplication.terminate(_:)), keyEquivalent: "q"))
        for entry in menu.items where entry.action != nil && entry.action != #selector(NSApplication.terminate(_:)) {
            entry.target = self
        }
    }

    /// Flips one account's credits_allowed in config.json, keeping every other key, then lets the guard act on it right away.
    @objc private func toggleCredits(_ sender: NSMenuItem) {
        guard let name = sender.representedObject as? String else { return }
        do {
            var config = try readConfig()
            var entries = config["accounts"] as? [[String: Any]] ?? []
            guard let index = entries.firstIndex(where: { $0["name"] as? String == name }) else {
                loadError = "Account \(name) is no longer in config.json"
                return
            }
            entries[index]["credits_allowed"] = !(entries[index]["credits_allowed"] as? Bool ?? false)
            config["accounts"] = entries
            let data = try JSONSerialization.data(withJSONObject: config,
                                                  options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes])
            try data.write(to: file("config.json"), options: .atomic)
        } catch {
            loadError = "Cannot update config.json: \(error.localizedDescription)"
            return
        }
        runGuard("refresh")
    }

    @objc private func refreshNow() {
        runGuard("refresh")
    }

    @objc private func applySchedule() {
        runGuard("schedule")
    }

    /// Runs one guard command in the background, then reloads; a failing command is shown in the menu.
    private func runGuard(_ command: String) {
        guard !running else { return }
        running = true
        let process = Process()
        let errors = Pipe()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = [file("usage_guard.py").path, command]
        process.standardError = errors
        process.terminationHandler = { [weak self] finished in
            let stderr = String(decoding: errors.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            let status = finished.terminationStatus
            Task { @MainActor in
                self?.running = false
                self?.reload()
                if status != 0 {
                    let detail = stderr.split(separator: "\n").last.map(String.init) ?? "exit \(status)"
                    self?.loadError = "usage_guard.py \(command) failed: \(detail)"
                }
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

    private func isStale(_ account: Account) -> Bool {
        guard let fetched = date(account.cache?.fetched_at) else { return true }
        return Date().timeIntervalSince(fetched) > Self.staleAfter
    }

    /// Session reset in the future, or nil when no window is running.
    private func sessionReset(_ account: Account) -> Date? {
        guard let reset = date(account.cache?.session?.resets_at), reset > Date() else { return nil }
        return reset
    }

    private func sessionPercent(_ account: Account) -> Int {
        sessionReset(account) == nil ? 0 : Int(account.cache?.session?.utilization ?? 0)
    }

    private var title: String {
        guard !accounts.isEmpty else { return "Sip ?" }
        let parts = accounts.map { title(for: $0, labelled: accounts.count > 1) }
        return parts.joined(separator: "  ")
    }

    private func title(for account: Account, labelled: Bool) -> String {
        let label = labelled ? "\(account.name.prefix(1).uppercased()) " : ""
        if let pause = account.pause, let until = date(pause.until) {
            return label + (labelled ? "paused" : "paused · \(duration(until.timeIntervalSinceNow))")
        }
        guard account.cache?.session != nil else { return label + "?" }
        let stale = isStale(account) ? " ·?" : ""
        guard let reset = sessionReset(account) else { return "\(label)idle\(stale)" }
        return "\(label)\(sessionPercent(account))% · \(duration(reset.timeIntervalSinceNow))\(stale)"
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

    private func sessionLine(_ account: Account) -> String {
        guard let reset = sessionReset(account) else { return "Session: no active window" }
        return "Session \(sessionPercent(account))% · resets \(clock(reset, withDay: false)) (in \(duration(reset.timeIntervalSinceNow)))"
    }

    private func weeklyLine(_ account: Account) -> String {
        guard let weekly = account.cache?.weekly, let reset = date(weekly.resets_at) else { return "Weekly: unknown" }
        return "Weekly \(Int(weekly.utilization ?? 0))% · resets \(clock(reset, withDay: true))"
    }

    /// Burn rate over the current 5-hour window and when it would hit 100% at that rate.
    private func paceLine(_ account: Account) -> String {
        guard let reset = sessionReset(account) else { return "Pace: no active window" }
        let elapsed = Date().timeIntervalSince(reset.addingTimeInterval(-Self.sessionHours * 3600))
        guard elapsed >= Self.minPaceElapsed else { return "Pace: too early to tell" }
        let percent = account.cache?.session?.utilization ?? 0
        let rate = percent / (elapsed / 3600)
        guard rate > 0 else { return "Pace 0%/h · lasts to reset" }
        let limitAt = Date().addingTimeInterval((100 - percent) / rate * 3600)
        let ending = limitAt < reset ? "limit at \(clock(limitAt, withDay: false))" : "lasts to reset"
        return "Pace \(Int(rate.rounded()))%/h · \(ending)"
    }

    private func statusLine(_ account: Account) -> String {
        if let cacheError = account.cacheError { return cacheError }
        if let error = account.cache?.error { return "Last check failed: \(error)" }
        guard let fetched = date(account.cache?.fetched_at) else { return "Not checked yet" }
        return "Updated \(duration(Date().timeIntervalSince(fetched))) ago"
    }
}

@main
enum SipMain {
    @MainActor
    static func main() {
        let app = NSApplication.shared
        let delegate = Sip()
        app.delegate = delegate
        app.setActivationPolicy(.accessory)
        app.run()
    }
}

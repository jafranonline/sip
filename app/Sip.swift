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

/// The newest /clear or /compact hint context_hook.py showed, from context.json.
struct ContextTip: Decodable {
    let at: String
    let tokens: Int
    let kind: String
}

struct ContextState: Decodable {
    let last: ContextTip?
}

/// One account from config.json with the state files usage_guard.py keeps for it.
struct Account {
    let name: String
    let creditsAllowed: Bool
    let startTimes: [String]
    let schedulePaused: Bool
    var cache: UsageCache?
    var pause: PauseState?
    var cacheError: String?
    var contextTip: ContextTip?
    var contextError: String?
}

/// One start time of one account, carried by its "Remove" menu item.
struct StartTime {
    let account: String
    let time: String
}

struct GuardJob {
    let arguments: [String]
    let onSuccess: ((String) -> Void)?
}

enum ConfigEditError: LocalizedError {
    case missingAccount(String)

    var errorDescription: String? {
        switch self {
        case .missingAccount(let name): return "account \(name) is no longer in config.json"
        }
    }
}

/// Menu bar item: usage and time to reset per account, red near a limit, paused state when the credit guard stops Claude Code.
@MainActor
final class Sip: NSObject, NSApplicationDelegate, NSMenuDelegate {
    static let staleAfter: TimeInterval = 15 * 60
    static let redFromPercent = 90
    static let sessionHours = 5.0
    static let minPaceElapsed: TimeInterval = 10 * 60
    static let wakeFetchDelay: TimeInterval = 5
    static let feedbackLifetime: TimeInterval = 60
    static let watchDebounce: TimeInterval = 0.3
    static let defaultGatewayPort = 17600

    /// Sip.app lives in <root>/build, modules sit beside it, so the app works wherever the repo is cloned.
    private let moduleDir = Bundle.main.bundleURL
        .deletingLastPathComponent().deletingLastPathComponent()
        .appendingPathComponent("claude-usage")
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let menu = NSMenu()
    private let iso = ISO8601DateFormatter()
    private var accounts: [Account] = []
    private var loadError: String?
    private var gatewayPort: Int?
    private var feedback: String?
    private var feedbackTimer: Timer?
    private var menuShape = ""
    private var jobs: [GuardJob] = []
    private var currentJob: GuardJob?
    private var running = false
    private var timer: Timer?
    private var watchers: [String: DispatchSourceFileSystemObject] = [:]
    private var reloadDebounce: DispatchWorkItem?

    func applicationDidFinishLaunching(_ notification: Notification) {
        menu.delegate = self
        item.menu = menu
        reload()
        timer = Timer.scheduledTimer(withTimeInterval: 30, repeats: true) { [weak self] _ in
            MainActor.assumeIsolated { self?.reload() }
        }
        NSWorkspace.shared.notificationCenter.addObserver(
            forName: NSWorkspace.didWakeNotification, object: nil, queue: .main) { [weak self] _ in
            MainActor.assumeIsolated { self?.refreshAfterWake() }
        }
    }

    /// Network is often not back the instant the Mac wakes, so the fetch waits a few seconds.
    private func refreshAfterWake() {
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.wakeFetchDelay) { [weak self] in
            MainActor.assumeIsolated { self?.runGuard(["refresh"]) }
        }
    }

    private func file(_ name: String) -> URL {
        moduleDir.appendingPathComponent(name)
    }

    private var gatewayTokenFile: URL {
        moduleDir.deletingLastPathComponent().appendingPathComponent("gateway/state/token")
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
            let config = try readConfig()
            let gateway = config["gateway"] as? [String: Any]
            gatewayPort = gateway?["enabled"] as? Bool == true ? gateway?["port"] as? Int ?? Self.defaultGatewayPort : nil
            let entries = config["accounts"] as? [[String: Any]] ?? []
            if entries.isEmpty { loadError = "config.json has no accounts, run usage_guard.py check to migrate it" }
            accounts = entries.compactMap { entry in
                guard let name = entry["name"] as? String else { return nil }
                var account = Account(name: name,
                                      creditsAllowed: entry["credits_allowed"] as? Bool ?? false,
                                      startTimes: entry["start_times"] as? [String] ?? [],
                                      schedulePaused: entry["schedule_paused"] as? Bool ?? false)
                do {
                    account.cache = try JSONDecoder().decode(UsageCache.self, from: Data(contentsOf: stateFile(name, "usage.json")))
                } catch {
                    account.cacheError = "Cannot read usage.json: \(error.localizedDescription)"
                }
                account.pause = (try? Data(contentsOf: stateFile(name, "pause.json")))
                    .flatMap { try? JSONDecoder().decode(PauseState.self, from: $0) }
                if let data = try? Data(contentsOf: stateFile(name, "context.json")) {
                    do {
                        account.contextTip = try JSONDecoder().decode(ContextState.self, from: data).last
                    } catch {
                        account.contextError = "Cannot read context.json: \(error.localizedDescription)"
                    }
                }
                return account
            }
        } catch {
            accounts = []
            gatewayPort = nil
            loadError = "Cannot read config.json: \(error.localizedDescription)"
        }
        watchStateDirectories()
        renderTitle()
        syncMenu()
    }

    /// Redraws as soon as the guard or a hook writes a state file, so the menu never waits for the 30 s timer.
    /// Files are replaced atomically inside each account's directory, which is what the directory watch sees.
    private func watchStateDirectories() {
        let names = Set(accounts.map(\.name))
        for name in watchers.keys where !names.contains(name) {
            watchers.removeValue(forKey: name)?.cancel()
        }
        for name in names where watchers[name] == nil {
            let directory = stateFile(name, "")
            do {
                try FileManager.default.createDirectory(at: directory, withIntermediateDirectories: true)
            } catch {
                loadError = "Cannot create state/\(name): \(error.localizedDescription)"
                continue
            }
            let descriptor = open(directory.path, O_EVTONLY)
            guard descriptor >= 0 else {
                loadError = "Cannot watch state/\(name): \(String(cString: strerror(errno)))"
                continue
            }
            let source = DispatchSource.makeFileSystemObjectSource(fileDescriptor: descriptor, eventMask: .write, queue: .main)
            source.setEventHandler { [weak self] in
                MainActor.assumeIsolated { self?.scheduleReload() }
            }
            source.setCancelHandler { close(descriptor) }
            source.resume()
            watchers[name] = source
        }
    }

    private func scheduleReload() {
        reloadDebounce?.cancel()
        let work = DispatchWorkItem { [weak self] in
            MainActor.assumeIsolated { self?.reload() }
        }
        reloadDebounce = work
        DispatchQueue.main.asyncAfter(deadline: .now() + Self.watchDebounce, execute: work)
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
    }

    /// Titles of every row whose text changes with the data, keyed by menu item identifier.
    private func liveTitles() -> [String: String] {
        var titles: [String: String] = [:]
        if let loadError { titles["loadError"] = loadError }
        if let feedback { titles["feedback"] = feedback }
        for account in accounts {
            let name = account.name
            titles["\(name).header"] = "\(name) · \(updatedText(account))"
            titles["\(name).paused"] = account.pause.map { "Paused: \($0.reason)" }
            titles["\(name).error"] = failureText(account)
            titles["\(name).session"] = sessionLine(account)
            titles["\(name).weekly"] = weeklyLine(account)
            titles["\(name).pace"] = paceLine(account)
            titles["\(name).context"] = contextLine(account)
            titles["\(name).next"] = nextStartLine(account)
        }
        return titles
    }

    /// What decides which rows exist; while it is unchanged an open menu only gets new titles, so a submenu stays open.
    private func shape() -> String {
        let perAccount = accounts.map { account in
            [account.name, account.startTimes.joined(separator: ","), "\(account.schedulePaused)",
             "\(account.creditsAllowed)", "\(account.pause != nil)", "\(failureText(account) != nil)"]
                .joined(separator: "|")
        }
        return (perAccount + ["\(running)", "\(loadError != nil)", "\(feedback != nil)",
                               "\(gatewayPort.map(String.init) ?? "off")"]).joined(separator: ";")
    }

    private func syncMenu() {
        let current = shape()
        guard current == menuShape else {
            menuShape = current
            rebuildMenu()
            return
        }
        let titles = liveTitles()
        for entry in menu.items {
            if let id = entry.identifier?.rawValue, let title = titles[id], entry.title != title {
                entry.title = title
            }
        }
    }

    private func menuItem(_ title: String, _ action: Selector? = nil, key: String = "", id: String? = nil,
                          represents object: Any? = nil) -> NSMenuItem {
        let entry = NSMenuItem(title: title, action: action, keyEquivalent: key)
        if action != nil && action != #selector(NSApplication.terminate(_:)) { entry.target = self }
        entry.identifier = id.map { NSUserInterfaceItemIdentifier(rawValue: $0) }
        entry.representedObject = object
        return entry
    }

    private func rebuildMenu() {
        let titles = liveTitles()
        func live(_ id: String) -> NSMenuItem { menuItem(titles[id] ?? "", id: id) }
        menu.removeAllItems()
        if loadError != nil { menu.addItem(live("loadError")) }
        if feedback != nil { menu.addItem(live("feedback")) }
        for account in accounts {
            let name = account.name
            let header = NSMenuItem.sectionHeader(title: titles["\(name).header"] ?? name)
            header.identifier = NSUserInterfaceItemIdentifier("\(name).header")
            menu.addItem(header)
            if account.pause != nil { menu.addItem(live("\(name).paused")) }
            if failureText(account) != nil { menu.addItem(live("\(name).error")) }
            for row in ["session", "weekly", "pace", "context", "next"] { menu.addItem(live("\(name).\(row)")) }
            let schedule = menuItem("Schedule")
            schedule.submenu = scheduleMenu(account)
            menu.addItem(schedule)
            let credits = menuItem("Allow usage credits", #selector(toggleCredits(_:)), represents: name)
            credits.state = account.creditsAllowed ? .on : .off
            menu.addItem(credits)
            menu.addItem(.separator())
        }
        let refresh = menuItem(running ? "Working…" : "Refresh now", #selector(refreshNow), key: "r")
        refresh.isEnabled = !running
        menu.addItem(refresh)
        let more = menuItem("More")
        more.submenu = NSMenu()
        more.submenu?.addItem(menuItem("Edit config", #selector(openConfig)))
        more.submenu?.addItem(menuItem("Open log", #selector(openLog)))
        more.submenu?.addItem(.separator())
        let gatewayStatus = menuItem(gatewayPort.map { "Gateway on 127.0.0.1:\($0)" } ?? "Gateway off")
        gatewayStatus.isEnabled = false
        more.submenu?.addItem(gatewayStatus)
        more.submenu?.addItem(menuItem("Copy gateway token", #selector(copyGatewayToken)))
        menu.addItem(more)
        menu.addItem(.separator())
        menu.addItem(menuItem("Quit Sip", #selector(NSApplication.terminate(_:)), key: "q"))
    }

    private func scheduleMenu(_ account: Account) -> NSMenu {
        let submenu = NSMenu()
        if account.startTimes.isEmpty {
            submenu.addItem(menuItem("No start times"))
        }
        for time in account.startTimes {
            let entry = menuItem(time)
            entry.submenu = NSMenu()
            entry.submenu?.addItem(menuItem("Remove", #selector(removeStartTime(_:)),
                                            represents: StartTime(account: account.name, time: time)))
            submenu.addItem(entry)
        }
        submenu.addItem(.separator())
        submenu.addItem(menuItem("Add time…", #selector(addStartTime(_:)), represents: account.name))
        let paused = menuItem("Pause schedule", #selector(toggleSchedulePaused(_:)), represents: account.name)
        paused.state = account.schedulePaused ? .on : .off
        submenu.addItem(paused)
        submenu.addItem(menuItem("Start session now", #selector(startSessionNow(_:)), represents: account.name))
        return submenu
    }

    private func setFeedback(_ text: String?) {
        feedbackTimer?.invalidate()
        feedback = text
        if text != nil {
            feedbackTimer = Timer.scheduledTimer(withTimeInterval: Self.feedbackLifetime, repeats: false) { [weak self] _ in
                MainActor.assumeIsolated { self?.setFeedback(nil) }
            }
        }
        syncMenu()
    }

    /// Applies `change` to one account's entry in config.json, keeping every other key, and writes the file atomically.
    private func updateConfig(account name: String, _ change: (inout [String: Any]) -> Void) throws {
        var config = try readConfig()
        var entries = config["accounts"] as? [[String: Any]] ?? []
        guard let index = entries.firstIndex(where: { $0["name"] as? String == name }) else {
            throw ConfigEditError.missingAccount(name)
        }
        change(&entries[index])
        config["accounts"] = entries
        let data = try JSONSerialization.data(withJSONObject: config,
                                              options: [.prettyPrinted, .sortedKeys, .withoutEscapingSlashes])
        try data.write(to: file("config.json"), options: .atomic)
        reload()
    }

    private func editConfig(account name: String, _ change: (inout [String: Any]) -> Void) -> Bool {
        do {
            try updateConfig(account: name, change)
            return true
        } catch {
            setFeedback("Cannot update config.json: \(error.localizedDescription)")
            return false
        }
    }

    /// Flips one account's credits_allowed, then lets the guard act on it right away.
    @objc private func toggleCredits(_ sender: NSMenuItem) {
        guard let name = sender.representedObject as? String else { return }
        let allowed = accounts.first { $0.name == name }?.creditsAllowed ?? false
        guard editConfig(account: name, { $0["credits_allowed"] = !allowed }) else { return }
        runGuard(["refresh"])
    }

    @objc private func toggleSchedulePaused(_ sender: NSMenuItem) {
        guard let name = sender.representedObject as? String,
              let paused = accounts.first(where: { $0.name == name })?.schedulePaused else { return }
        if editConfig(account: name, { $0["schedule_paused"] = !paused }) {
            setFeedback(paused ? "Auto-start resumed" : "Auto-start paused")
        }
    }

    @objc private func addStartTime(_ sender: NSMenuItem) {
        guard let name = sender.representedObject as? String else { return }
        // The dialog can only take focus once menu tracking has ended.
        DispatchQueue.main.async { [weak self] in
            MainActor.assumeIsolated {
                guard let self, let time = self.promptForStartTime(account: name),
                      let account = self.accounts.first(where: { $0.name == name }) else { return }
                guard !account.startTimes.contains(time) else {
                    self.setFeedback("\(time) is already scheduled")
                    return
                }
                self.saveStartTimes(account: name, (account.startTimes + [time]).sorted())
            }
        }
    }

    @objc private func removeStartTime(_ sender: NSMenuItem) {
        guard let target = sender.representedObject as? StartTime,
              let account = accounts.first(where: { $0.name == target.account }) else { return }
        saveStartTimes(account: target.account, account.startTimes.filter { $0 != target.time })
    }

    /// Writes the times, then reloads the launchd start agents so the change takes effect without a manual step.
    private func saveStartTimes(account name: String, _ times: [String]) {
        guard editConfig(account: name, { $0["start_times"] = times }) else { return }
        let prefix = accounts.count > 1 ? " (\(name))" : ""
        let summary = times.isEmpty ? "no start times" : times.joined(separator: ", ")
        setFeedback("Applying schedule…")
        runGuard(["schedule"]) { [weak self] _ in
            self?.setFeedback("Schedule saved\(prefix): \(summary)")
        }
    }

    /// Asks for an HH:MM time until it parses or the dialog is cancelled; returns it zero-padded.
    private func promptForStartTime(account name: String) -> String? {
        let field = NSTextField(frame: NSRect(x: 0, y: 0, width: 120, height: 24))
        field.placeholderString = "06:00"
        var problem: String?
        while true {
            let alert = NSAlert()
            alert.messageText = "Add start time"
            alert.informativeText = problem ?? "24-hour time, HH:MM. Sip starts a session for \(name) then if none is running."
            alert.accessoryView = field
            alert.addButton(withTitle: "Add")
            alert.addButton(withTitle: "Cancel")
            alert.window.initialFirstResponder = field
            alert.window.level = .floating
            NSApp.activate(ignoringOtherApps: true)
            guard alert.runModal() == .alertFirstButtonReturn else { return nil }
            if let time = Self.normalizedTime(field.stringValue) { return time }
            problem = "\"\(field.stringValue)\" is not a valid time. Use HH:MM, for example 06:00."
        }
    }

    static func normalizedTime(_ text: String) -> String? {
        let parts = text.trimmingCharacters(in: .whitespaces).split(separator: ":", omittingEmptySubsequences: false)
        guard parts.count == 2, parts[1].count == 2,
              let hour = Int(parts[0]), (0..<24).contains(hour),
              let minute = Int(parts[1]), (0..<60).contains(minute) else { return nil }
        return String(format: "%02d:%02d", hour, minute)
    }

    @objc private func startSessionNow(_ sender: NSMenuItem) {
        guard let name = sender.representedObject as? String else { return }
        setFeedback("Starting session…")
        runGuard(["start", name, "--now"]) { [weak self] result in
            self?.setFeedback(result.isEmpty ? "Session start finished" : result)
        }
    }

    @objc private func refreshNow() {
        runGuard(["refresh"])
    }

    /// Queues one guard command; they run one at a time. A failing command is shown as feedback.
    private func runGuard(_ arguments: [String], onSuccess: ((String) -> Void)? = nil) {
        jobs.append(GuardJob(arguments: arguments, onSuccess: onSuccess))
        if !running { runNextJob() }
    }

    private func runNextJob() {
        guard !jobs.isEmpty else { return }
        let job = jobs.removeFirst()
        currentJob = job
        running = true
        syncMenu()
        let process = Process()
        let output = Pipe()
        let errors = Pipe()
        process.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        process.arguments = [file("usage_guard.py").path] + job.arguments
        process.standardOutput = output
        process.standardError = errors
        process.terminationHandler = { [weak self] finished in
            let stdout = String(decoding: output.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            let stderr = String(decoding: errors.fileHandleForReading.readDataToEndOfFile(), as: UTF8.self)
            let status = finished.terminationStatus
            Task { @MainActor in self?.finishJob(status: status, stdout: stdout, stderr: stderr) }
        }
        do {
            try process.run()
        } catch {
            finishJob(status: -1, stdout: "", stderr: "cannot run usage_guard.py: \(error.localizedDescription)")
        }
    }

    private func finishJob(status: Int32, stdout: String, stderr: String) {
        let job = currentJob
        currentJob = nil
        running = false
        func lastLine(_ text: String) -> String? {
            text.split(separator: "\n").last.map { $0.trimmingCharacters(in: .whitespaces) }
        }
        if status != 0 {
            let command = job?.arguments.joined(separator: " ") ?? "command"
            setFeedback("usage_guard.py \(command) failed: \(lastLine(stderr) ?? "exit \(status)")")
        } else {
            job?.onSuccess?(lastLine(stdout) ?? "")
        }
        reload()
        runNextJob()
    }

    @objc private func openLog() {
        NSWorkspace.shared.open(file("logs/guard.log"))
    }

    @objc private func copyGatewayToken() {
        guard let token = try? String(contentsOf: gatewayTokenFile, encoding: .utf8)
            .trimmingCharacters(in: .whitespacesAndNewlines), !token.isEmpty else {
            setFeedback("No gateway token yet, run gateway.py token")
            return
        }
        NSPasteboard.general.clearContents()
        NSPasteboard.general.setString(token, forType: .string)
        setFeedback("Gateway token copied")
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

    private func failureText(_ account: Account) -> String? {
        if let cacheError = account.cacheError { return cacheError }
        if let error = account.cache?.error { return "Last check failed: \(error)" }
        return account.contextError
    }

    private func updatedText(_ account: Account) -> String {
        guard let fetched = date(account.cache?.fetched_at) else { return "not checked yet" }
        return "updated \(duration(Date().timeIntervalSince(fetched))) ago"
    }

    private func contextLine(_ account: Account) -> String {
        guard let tip = account.contextTip, let at = date(tip.at) else { return "Context: no tips yet" }
        let sameDay = Calendar.current.isDateInToday(at)
        return "Context tip \(clock(at, withDay: !sameDay)): /\(tip.kind) at \(tip.tokens / 1000)k"
    }

    private func nextStartLine(_ account: Account) -> String {
        if account.schedulePaused { return "Auto-start paused" }
        let upcoming = account.startTimes.compactMap { time -> Date? in
            let parts = time.split(separator: ":").compactMap { Int($0) }
            guard parts.count == 2 else { return nil }
            return Calendar.current.nextDate(after: Date(), matching: DateComponents(hour: parts[0], minute: parts[1]),
                                             matchingPolicy: .nextTime)
        }
        guard let next = upcoming.min() else { return "No start times" }
        return "Next start \(clock(next, withDay: false)) (in \(duration(next.timeIntervalSinceNow)))"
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

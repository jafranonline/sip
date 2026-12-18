import AppKit

/// One limit as written to usage.json by sip.py.
struct Limit: Decodable {
    let utilization: Double?
    let resets_at: String?
}

/// The cache file sip.py refreshes on every check.
struct UsageCache: Decodable {
    let fetched_at: String?
    let session: Limit?
    let weekly: Limit?
    let error: String?
    let retry_at: String?
}

/// Written by sip.py while Claude Code is frozen at a limit.
struct PauseState: Decodable {
    let reason: String
    let until: String
}

/// The newest /clear or /compact hint hooks/context.py showed, from context.json.
struct ContextTip: Decodable {
    let at: String
    let tokens: Int
    let kind: String
}

struct ContextState: Decodable {
    let last: ContextTip?
}

/// One `[iso, percent]` pair from samples.json.
struct SamplePoint: Decodable {
    let at: String
    let percent: Double

    init(from decoder: Decoder) throws {
        var pair = try decoder.unkeyedContainer()
        at = try pair.decode(String.self)
        percent = try pair.decode(Double.self)
    }
}

/// Session percent over the current 5-hour window, appended by sip.py on every fetch.
struct SampleSeries: Decodable {
    let resets_at: String
    let points: [SamplePoint]
}

/// One account from config.json with the state files sip.py keeps for it.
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
    var samples: [Sample] = []
    var samplesError: String?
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
    /// A retry this far overdue means the check agent itself is not running.
    static let retryGrace: TimeInterval = 5 * 60
    /// Same order as sip.py: the /usr/bin/python3 shim stops working after an Xcode update until its license is accepted.
    static let python = ["/opt/homebrew/bin/python3", "/usr/local/bin/python3", "/usr/bin/python3"]
        .first { FileManager.default.isExecutableFile(atPath: $0) } ?? "/usr/bin/python3"
    static let redFromPercent = 90
    static let sessionHours = 5.0
    static let minPaceElapsed: TimeInterval = 10 * 60
    static let wakeFetchDelay: TimeInterval = 5
    static let feedbackLifetime: TimeInterval = 60
    static let watchDebounce: TimeInterval = 0.3
    static let infoRows: [(row: String, symbol: String, graphic: String?)] = [
        ("session", "gauge.with.dots.needle.50percent", "sessionBar"), ("weekly", "calendar", "weeklyBar"),
        ("pace", "speedometer", "paceChart"),
    ]

    /// Sip.app lives in <root>/build, so core/sip.py is found wherever the repo is cloned.
    private let guardScript = Bundle.main.bundleURL
        .deletingLastPathComponent().deletingLastPathComponent()
        .appendingPathComponent("core/sip.py")
    private let dataDir = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Application Support/Sip")
    private let logFile = FileManager.default.homeDirectoryForCurrentUser
        .appendingPathComponent("Library/Logs/Sip/sip.log")
    private let item = NSStatusBar.system.statusItem(withLength: NSStatusItem.variableLength)
    private let menu = NSMenu()
    private let iso = ISO8601DateFormatter()
    private var accounts: [Account] = []
    private var loadError: String?
    private var feedback: String?
    private var feedbackTimer: Timer?
    private var menuShape = ""
    private var jobs: [GuardJob] = []
    private var currentJob: GuardJob?
    private var running = false
    private var timer: Timer?
    private var watchers: [String: DispatchSourceFileSystemObject] = [:]
    private var reloadDebounce: DispatchWorkItem?
    private var appearanceObservation: NSKeyValueObservation?

    func applicationDidFinishLaunching(_ notification: Notification) {
        menu.delegate = self
        menu.autoenablesItems = false
        item.menu = menu
        reload()
        appearanceObservation = item.button?.observe(\.effectiveAppearance) { [weak self] _, _ in
            MainActor.assumeIsolated { self?.renderTitle() }
        }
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

    private var configFile: URL {
        dataDir.appendingPathComponent("config.json")
    }

    private func stateFile(_ account: String, _ name: String) -> URL {
        dataDir.appendingPathComponent("state/\(account)/\(name)")
    }

    private func readConfig() throws -> [String: Any] {
        let data = try Data(contentsOf: configFile)
        guard let object = try JSONSerialization.jsonObject(with: data) as? [String: Any] else {
            throw CocoaError(.propertyListReadCorrupt)
        }
        return object
    }

    /// The series of the window that resets at `window`; one left from an earlier window is empty.
    private func samples(from data: Data, window: String?) throws -> [Sample] {
        let series = try JSONDecoder().decode(SampleSeries.self, from: data)
        guard let current = date(window), date(series.resets_at) == current else { return [] }
        let samples = series.points.compactMap { point in date(point.at).map { Sample(at: $0, percent: point.percent) } }
        guard samples.count == series.points.count else { throw CocoaError(.coderReadCorrupt) }
        return samples
    }

    /// Re-reads config.json and every account's state files; a missing or malformed file is shown, not hidden.
    private func reload() {
        loadError = nil
        do {
            let entries = try readConfig()["accounts"] as? [[String: Any]] ?? []
            if entries.isEmpty { loadError = "config.json has no accounts, run sip.py check to migrate it" }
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
                if let data = try? Data(contentsOf: stateFile(name, "samples.json")) {
                    do {
                        account.samples = try samples(from: data, window: account.cache?.session?.resets_at)
                    } catch {
                        account.samplesError = "Cannot read samples.json: \(error.localizedDescription)"
                    }
                }
                return account
            }
        } catch {
            accounts = []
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

    /// A ring and muted text per account, like the battery percentage; all red near a limit or while paused.
    private func renderTitle() {
        guard let button = item.button else { return }
        let alert = accounts.contains { $0.pause != nil || sessionPercent($0) >= Self.redFromPercent }
        let font = NSFont.menuBarFont(ofSize: 0)
        // Without an explicit colour the menu bar draws the text with the same vibrant tone as the clock and battery.
        var attributes: [NSAttributedString.Key: Any] = [.font: font]
        if alert {
            attributes[.foregroundColor] = NSColor.systemRed
        }
        if accounts.count == 1, let account = accounts.first {
            button.image = RingGauge.image(fraction: sessionFraction(account), alert: alert)
            button.imagePosition = .imageLeft
            if alert {
                button.attributedTitle = NSAttributedString(string: title(for: account, compact: false),
                                                            attributes: attributes)
            } else {
                button.font = font
                button.title = title(for: account, compact: false)
            }
            return
        }
        button.image = nil
        let title = NSMutableAttributedString(string: accounts.isEmpty ? "Sip ?" : "", attributes: attributes)
        for (index, account) in accounts.enumerated() {
            let gauge = NSTextAttachment()
            gauge.image = RingGauge.image(fraction: sessionFraction(account), alert: alert)
            gauge.bounds = RingGauge.bounds(alignedTo: font)
            let ring = NSMutableAttributedString(attachment: gauge)
            ring.addAttributes(attributes, range: NSRange(location: 0, length: ring.length))
            title.append(NSAttributedString(string: (index > 0 ? "   " : "") + "\(account.name.prefix(1).uppercased()) ",
                                            attributes: attributes))
            title.append(ring)
            title.append(NSAttributedString(string: " " + self.title(for: account, compact: true), attributes: attributes))
        }
        button.attributedTitle = title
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
            titles["\(name).schedule"] = "Schedule · \(nextStartLine(account))"
        }
        return titles
    }

    /// Bars and the pace chart, keyed like `liveTitles`; the chart is absent until the window has two samples.
    private func liveGraphics() -> [String: MenuGraphic] {
        var graphics: [String: MenuGraphic] = [:]
        for account in accounts {
            let name = account.name
            graphics["\(name).sessionBar"] = .meter(sessionMeter(account))
            graphics["\(name).weeklyBar"] = .meter(weeklyMeter(account))
            graphics["\(name).paceChart"] = paceTrace(account).map(MenuGraphic.pace)
        }
        return graphics
    }

    /// What decides which rows exist; while it is unchanged an open menu only gets new titles, so a submenu stays open.
    private func shape() -> String {
        let perAccount = accounts.map { account in
            [account.name, account.startTimes.joined(separator: ","), "\(account.schedulePaused)",
             "\(account.creditsAllowed)", "\(account.pause != nil)", "\(failureText(account) != nil)",
             "\(paceTrace(account) != nil)", "\(account.contextTip != nil)"]
                .joined(separator: "|")
        }
        return (perAccount + ["\(running)", "\(loadError != nil)", "\(feedback != nil)"]).joined(separator: ";")
    }

    private func syncMenu() {
        let current = shape()
        guard current == menuShape else {
            menuShape = current
            rebuildMenu()
            return
        }
        let titles = liveTitles()
        let graphics = liveGraphics()
        for entry in menu.items {
            guard let id = entry.identifier?.rawValue else { continue }
            if let title = titles[id], entry.title != title {
                entry.title = title
            }
            switch (entry.view, graphics[id]) {
            case let (bar as UsageBar, .meter(meter)?): bar.meter = meter
            case let (chart as PaceChart, .pace(trace)?): chart.trace = trace
            default: break
            }
        }
    }

    private static func symbol(_ name: String?) -> NSImage? {
        name.flatMap { NSImage(systemSymbolName: $0, accessibilityDescription: nil) }?
            .withSymbolConfiguration(NSImage.SymbolConfiguration(pointSize: 13, weight: .regular))
    }

    /// Items without an action or submenu are information and stay disabled; the menu does not auto-enable.
    private func menuItem(_ title: String, _ action: Selector? = nil, key: String = "", id: String? = nil,
                          symbol: String? = nil, submenu: NSMenu? = nil, represents object: Any? = nil) -> NSMenuItem {
        let entry = NSMenuItem(title: title, action: action, keyEquivalent: key)
        entry.submenu = submenu
        entry.isEnabled = action != nil || submenu != nil
        if action != nil && action != #selector(NSApplication.terminate(_:)) { entry.target = self }
        entry.identifier = id.map { NSUserInterfaceItemIdentifier(rawValue: $0) }
        entry.image = Self.symbol(symbol)
        entry.representedObject = object
        return entry
    }

    private func graphicItem(_ id: String, _ graphic: MenuGraphic?) -> NSMenuItem? {
        let entry = NSMenuItem()
        entry.isEnabled = false
        switch graphic {
        case .meter(let meter)?: entry.view = UsageBar(meter: meter)
        case .pace(let trace)?: entry.view = PaceChart(trace: trace)
        case nil: return nil
        }
        entry.identifier = NSUserInterfaceItemIdentifier(id)
        return entry
    }

    private func rebuildMenu() {
        let titles = liveTitles()
        let graphics = liveGraphics()
        func live(_ id: String, symbol: String? = nil, submenu: NSMenu? = nil) -> NSMenuItem {
            menuItem(titles[id] ?? "", id: id, symbol: symbol, submenu: submenu)
        }
        menu.removeAllItems()
        if loadError != nil { menu.addItem(live("loadError")) }
        if feedback != nil { menu.addItem(live("feedback")) }
        for account in accounts {
            let name = account.name
            let header = NSMenuItem.sectionHeader(title: titles["\(name).header"] ?? name)
            header.isEnabled = false
            header.identifier = NSUserInterfaceItemIdentifier("\(name).header")
            menu.addItem(header)
            if account.pause != nil { menu.addItem(live("\(name).paused")) }
            if failureText(account) != nil { menu.addItem(live("\(name).error")) }
            for (row, symbol, graphic) in Self.infoRows {
                menu.addItem(live("\(name).\(row)", symbol: symbol))
                if let id = graphic.map({ "\(name).\($0)" }), let entry = graphicItem(id, graphics[id]) {
                    menu.addItem(entry)
                }
            }
            if account.contextTip != nil { menu.addItem(live("\(name).context", symbol: "text.bubble")) }
            menu.addItem(live("\(name).schedule", symbol: "calendar.badge.clock", submenu: scheduleMenu(account)))
            menu.addItem(.separator())
        }
        let refresh = menuItem(running ? "Working…" : "Refresh now", #selector(refreshNow), key: "r",
                               symbol: "arrow.clockwise")
        refresh.isEnabled = !running
        menu.addItem(refresh)
        menu.addItem(menuItem("Settings", symbol: "gearshape", submenu: settingsMenu()))
        menu.addItem(.separator())
        menu.addItem(menuItem("Quit Sip", #selector(NSApplication.terminate(_:)), key: "q", symbol: "power"))
    }

    private func settingsMenu() -> NSMenu {
        let submenu = NSMenu()
        submenu.autoenablesItems = false
        for account in accounts {
            let title = accounts.count == 1 ? "Allow usage credits" : "Allow usage credits for \(account.name)"
            let credits = menuItem(title, #selector(toggleCredits(_:)), symbol: "creditcard", represents: account.name)
            credits.state = account.creditsAllowed ? .on : .off
            submenu.addItem(credits)
        }
        submenu.addItem(.separator())
        submenu.addItem(menuItem("Edit config", #selector(openConfig), symbol: "slider.horizontal.3"))
        submenu.addItem(menuItem("Open log", #selector(openLog), symbol: "doc.text"))
        return submenu
    }

    private func scheduleMenu(_ account: Account) -> NSMenu {
        let submenu = NSMenu()
        submenu.autoenablesItems = false
        if account.startTimes.isEmpty {
            submenu.addItem(menuItem("No start times"))
        }
        for time in account.startTimes {
            let remove = NSMenu()
            remove.autoenablesItems = false
            remove.addItem(menuItem("Remove", #selector(removeStartTime(_:)),
                                    represents: StartTime(account: account.name, time: time)))
            submenu.addItem(menuItem(time, submenu: remove))
        }
        submenu.addItem(.separator())
        submenu.addItem(menuItem("Add time…", #selector(addStartTime(_:)), represents: account.name))
        let paused = menuItem("Pause schedule", #selector(toggleSchedulePaused(_:)), symbol: "pause.circle",
                              represents: account.name)
        paused.state = account.schedulePaused ? .on : .off
        submenu.addItem(paused)
        submenu.addItem(menuItem("Start session now", #selector(startSessionNow(_:)), symbol: "play.circle",
                                 represents: account.name))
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
        try data.write(to: configFile, options: .atomic)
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
            alert.informativeText = problem ?? "For example 6am, 6:30 pm, 18:45 or noon. Sip starts a session for \(name) then if none is running."
            alert.accessoryView = field
            alert.addButton(withTitle: "Add")
            alert.addButton(withTitle: "Cancel")
            alert.window.initialFirstResponder = field
            alert.window.level = .floating
            NSApp.activate(ignoringOtherApps: true)
            guard alert.runModal() == .alertFirstButtonReturn else { return nil }
            if let time = Self.normalizedTime(field.stringValue) { return time }
            problem = "\"\(field.stringValue)\" is not a time Sip understands. Try 6am, 6:30 pm or 18:45."
        }
    }

    /// Accepts the ways people write a time: 6, 06:00, 6.30, 0630, 6am, 6:30 pm, 18:45, noon, midnight.
    static func normalizedTime(_ text: String) -> String? {
        var value = text.lowercased().replacingOccurrences(of: ".", with: ":")
            .components(separatedBy: .whitespaces).joined()
        switch value {
        case "noon": return "12:00"
        case "midnight": return "00:00"
        default: break
        }
        var meridiem: String?
        for (suffix, mark) in [("am", "am"), ("a:m:", "am"), ("a", "am"), ("pm", "pm"), ("p:m:", "pm"), ("p", "pm")]
        where value.hasSuffix(suffix) {
            meridiem = mark
            value.removeLast(suffix.count)
            break
        }
        let hourText: Substring, minuteText: Substring
        if let colon = value.firstIndex(of: ":") {
            hourText = value[..<colon]
            minuteText = value[value.index(after: colon)...]
            guard minuteText.count == 2 else { return nil }
        } else if value.count >= 3 {
            hourText = value.dropLast(2)
            minuteText = value.suffix(2)
        } else {
            hourText = Substring(value)
            minuteText = "00"
        }
        guard (1...2).contains(hourText.count), hourText.allSatisfy(\.isNumber), minuteText.allSatisfy(\.isNumber),
              var hour = Int(hourText), let minute = Int(minuteText), (0..<60).contains(minute) else { return nil }
        if let meridiem {
            guard (1...12).contains(hour) else { return nil }
            hour = hour % 12 + (meridiem == "pm" ? 12 : 0)
        }
        guard (0..<24).contains(hour) else { return nil }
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
        process.executableURL = URL(fileURLWithPath: Self.python)
        process.arguments = [guardScript.path] + job.arguments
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
            finishJob(status: -1, stdout: "", stderr: "cannot run sip.py: \(error.localizedDescription)")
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
            setFeedback("sip.py \(command) failed: \(lastLine(stderr) ?? "exit \(status)")")
        } else {
            job?.onSuccess?(lastLine(stdout) ?? "")
        }
        reload()
        runNextJob()
    }

    @objc private func openLog() {
        NSWorkspace.shared.open(logFile)
    }

    @objc private func openConfig() {
        NSWorkspace.shared.open(configFile)
    }

    private func date(_ value: String?) -> Date? {
        value.flatMap { iso.date(from: $0) }
    }

    private func isStale(_ account: Account) -> Bool {
        guard let fetched = date(account.cache?.fetched_at) else { return true }
        return Date().timeIntervalSince(fetched) > Self.staleAfter
    }

    /// Stale data with no backoff retry still pending: nothing is going to refresh it.
    private func checkStopped(_ account: Account) -> Bool {
        guard isStale(account) else { return false }
        guard let retry = date(account.cache?.retry_at) else { return true }
        return Date().timeIntervalSince(retry) > Self.retryGrace
    }

    /// Session reset in the future, or nil when no window is running.
    private func sessionReset(_ account: Account) -> Date? {
        guard let reset = date(account.cache?.session?.resets_at), reset > Date() else { return nil }
        return reset
    }

    private func sessionPercent(_ account: Account) -> Int {
        sessionReset(account) == nil ? 0 : Int(account.cache?.session?.utilization ?? 0)
    }

    private func sessionFraction(_ account: Account) -> Double {
        sessionReset(account) == nil ? 0 : (account.cache?.session?.utilization ?? 0) / 100
    }

    /// Menu bar text for one account; `compact` drops the paused countdown when several accounts share the bar.
    private func title(for account: Account, compact: Bool) -> String {
        if let pause = account.pause, let until = date(pause.until) {
            return compact ? "paused" : "paused · \(duration(until.timeIntervalSinceNow))"
        }
        guard account.cache?.session != nil else { return "?" }
        let stale = isStale(account) ? (compact ? " ?" : " · stale") : ""
        guard let reset = sessionReset(account) else { return isStale(account) ? "?" : "idle" }
        return "\(sessionPercent(account))% · \(duration(reset.timeIntervalSinceNow))\(stale)"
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
        guard let reset = sessionReset(account) else {
            return isStale(account) ? "Session: unknown, usage data is out of date" : "Session: no active window"
        }
        return "Session \(sessionPercent(account))% · resets \(clock(reset, withDay: false)) (in \(duration(reset.timeIntervalSinceNow)))"
    }

    private func weeklyLine(_ account: Account) -> String {
        guard let weekly = account.cache?.weekly, let reset = date(weekly.resets_at) else { return "Weekly: unknown" }
        return "Weekly \(Int(weekly.utilization ?? 0))% · resets \(clock(reset, withDay: true))"
    }

    /// Percent per hour over the current 5-hour window; nil until enough of it has passed to tell.
    private func paceRate(_ account: Account, reset: Date) -> Double? {
        let elapsed = Date().timeIntervalSince(reset.addingTimeInterval(-Self.sessionHours * 3600))
        guard elapsed >= Self.minPaceElapsed else { return nil }
        return (account.cache?.session?.utilization ?? 0) / (elapsed / 3600)
    }

    /// Session bar with a tick where the current pace lands at reset.
    private func sessionMeter(_ account: Account) -> Meter {
        let fraction = sessionFraction(account)
        let marker = sessionReset(account).flatMap { reset in
            paceRate(account, reset: reset).map { min(1, fraction + $0 * reset.timeIntervalSinceNow / 3600 / 100) }
        }
        return Meter(fraction: fraction, marker: marker, alert: sessionPercent(account) >= Self.redFromPercent)
    }

    private func weeklyMeter(_ account: Account) -> Meter {
        let percent = account.cache?.weekly?.utilization ?? 0
        return Meter(fraction: percent / 100, marker: nil, alert: Int(percent) >= Self.redFromPercent)
    }

    /// The window's samples with a dashed continuation at the window's average pace, until reset or 100%.
    private func paceTrace(_ account: Account) -> PaceTrace? {
        guard let reset = sessionReset(account), account.samples.count >= 2, let last = account.samples.last else { return nil }
        let start = reset.addingTimeInterval(-Self.sessionHours * 3600)
        let projection = paceRate(account, reset: reset).map { rate -> Sample in
            let atReset = last.percent + rate * reset.timeIntervalSince(last.at) / 3600
            guard atReset > 100, rate > 0 else { return Sample(at: reset, percent: atReset) }
            return Sample(at: last.at.addingTimeInterval((100 - last.percent) / rate * 3600), percent: 100)
        }
        return PaceTrace(window: start...reset, samples: account.samples, projection: projection,
                         alert: sessionPercent(account) >= Self.redFromPercent)
    }

    /// Burn rate over the current 5-hour window and when it would hit 100% at that rate.
    private func paceLine(_ account: Account) -> String {
        guard let reset = sessionReset(account) else { return "Pace: no active window" }
        guard let rate = paceRate(account, reset: reset) else { return "Pace: too early to tell" }
        let percent = account.cache?.session?.utilization ?? 0
        guard rate > 0 else { return "Pace 0%/h · lasts to reset" }
        let limitAt = Date().addingTimeInterval((100 - percent) / rate * 3600)
        let ending = limitAt < reset ? "limit at \(clock(limitAt, withDay: false))" : "lasts to reset"
        return "Pace \(Int(rate.rounded()))%/h · \(ending)"
    }

    private func failureText(_ account: Account) -> String? {
        if let cacheError = account.cacheError { return cacheError }
        if checkStopped(account), let fetched = date(account.cache?.fetched_at) {
            return "No update for \(duration(Date().timeIntervalSince(fetched))): the background check is not running, see launchd.log"
        }
        if let error = account.cache?.error { return "Last check failed: \(error)" }
        return account.contextError ?? account.samplesError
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
        if account.schedulePaused { return "paused" }
        let upcoming = account.startTimes.compactMap { time -> Date? in
            let parts = time.split(separator: ":").compactMap { Int($0) }
            guard parts.count == 2 else { return nil }
            return Calendar.current.nextDate(after: Date(), matching: DateComponents(hour: parts[0], minute: parts[1]),
                                             matchingPolicy: .nextTime)
        }
        guard let next = upcoming.min() else { return "no start times" }
        return "next \(clock(next, withDay: false)) (in \(duration(next.timeIntervalSinceNow)))"
    }
}

struct Sample {
    let at: Date
    let percent: Double
}

struct Meter: Equatable {
    let fraction: Double
    let marker: Double?
    let alert: Bool
}

struct PaceTrace {
    let window: ClosedRange<Date>
    let samples: [Sample]
    let projection: Sample?
    let alert: Bool
}

enum MenuGraphic {
    case meter(Meter)
    case pace(PaceTrace)
}

/// Horizontal room shared by the menu graphics, so bars and chart start under the row titles.
enum GraphicInsets {
    static let leading: CGFloat = 42
    static let trailing: CGFloat = 14
    static let minimumWidth: CGFloat = 200

    static func plotWidth(in bounds: NSRect) -> CGFloat {
        bounds.width - leading - trailing
    }
}

/// Session share as a ring filling clockwise from 12 o'clock over a muted track.
/// A template image unless red, so the menu bar tints it like its other icons on any wallpaper or appearance.
enum RingGauge {
    static let size: CGFloat = 14
    static let lineWidth: CGFloat = 2.25

    static func image(fraction: Double, alert: Bool) -> NSImage {
        let image = NSImage(size: NSSize(width: size, height: size), flipped: false) { rect in
            draw(in: rect, fraction: fraction, alert: alert)
            return true
        }
        image.isTemplate = !alert
        image.accessibilityDescription = "Session \(Int((fraction * 100).rounded())) percent"
        return image
    }

    private static func draw(in rect: NSRect, fraction: Double, alert: Bool) {
        let center = NSPoint(x: rect.midX, y: rect.midY)
        let radius = (min(rect.width, rect.height) - lineWidth) / 2 - 0.5
        let track = NSBezierPath()
        track.appendArc(withCenter: center, radius: radius, startAngle: 0, endAngle: 360)
        track.lineWidth = lineWidth
        (alert ? NSColor.systemRed : NSColor.black).withAlphaComponent(0.3).setStroke()
        track.stroke()
        guard fraction > 0 else { return }
        let arc = NSBezierPath()
        arc.appendArc(withCenter: center, radius: radius, startAngle: 90,
                      endAngle: 90 - 360 * min(fraction, 1), clockwise: true)
        arc.lineWidth = lineWidth
        arc.lineCapStyle = .round
        (alert ? NSColor.systemRed : NSColor.black).setStroke()
        arc.stroke()
    }

    /// Attachment bounds that centre the ring on the text's capital height.
    static func bounds(alignedTo font: NSFont) -> NSRect {
        NSRect(x: 0, y: ((font.capHeight - size) / 2).rounded(), width: size, height: size)
    }
}

/// Thin rounded bar under a usage row; the optional tick marks where the current pace ends up at reset.
final class UsageBar: NSView {
    static let height: CGFloat = 10
    static let barHeight: CGFloat = 4
    static let tickHeight: CGFloat = 8

    var meter: Meter {
        didSet { if meter != oldValue { needsDisplay = true } }
    }

    init(meter: Meter) {
        self.meter = meter
        super.init(frame: NSRect(x: 0, y: 0, width: GraphicInsets.minimumWidth, height: Self.height))
        autoresizingMask = .width
    }

    required init?(coder: NSCoder) {
        nil
    }

    override func draw(_ dirtyRect: NSRect) {
        let track = NSRect(x: GraphicInsets.leading, y: Self.height - 1 - Self.barHeight,
                           width: GraphicInsets.plotWidth(in: bounds), height: Self.barHeight)
        guard track.width > 0 else { return }
        let radius = Self.barHeight / 2
        NSColor.quaternaryLabelColor.setFill()
        NSBezierPath(roundedRect: track, xRadius: radius, yRadius: radius).fill()
        if meter.fraction > 0 {
            var fill = track
            fill.size.width = max(track.height, track.width * min(meter.fraction, 1))
            (meter.alert ? NSColor.systemRed : NSColor.controlAccentColor).setFill()
            NSBezierPath(roundedRect: fill, xRadius: radius, yRadius: radius).fill()
        }
        if let marker = meter.marker {
            let x = track.minX + track.width * max(0, min(marker, 1))
            let tick = NSRect(x: x - 0.75, y: track.midY - Self.tickHeight / 2, width: 1.5, height: Self.tickHeight)
            NSColor.labelColor.withAlphaComponent(0.55).setFill()
            NSBezierPath(roundedRect: tick, xRadius: 0.75, yRadius: 0.75).fill()
        }
    }
}

/// Session percent across the 5-hour window, x from window start to reset and y from 0 to 100%,
/// with the projection at the current pace dashed.
final class PaceChart: NSView {
    static let height: CGFloat = 36
    static let plotHeight: CGFloat = 28

    var trace: PaceTrace {
        didSet { needsDisplay = true }
    }

    init(trace: PaceTrace) {
        self.trace = trace
        super.init(frame: NSRect(x: 0, y: 0, width: GraphicInsets.minimumWidth, height: Self.height))
        autoresizingMask = .width
    }

    required init?(coder: NSCoder) {
        nil
    }

    override func draw(_ dirtyRect: NSRect) {
        let plot = NSRect(x: GraphicInsets.leading, y: Self.height - 2 - Self.plotHeight,
                          width: GraphicInsets.plotWidth(in: bounds), height: Self.plotHeight)
        let span = trace.window.upperBound.timeIntervalSince(trace.window.lowerBound)
        guard plot.width > 0, span > 0 else { return }
        func point(_ sample: Sample) -> NSPoint {
            let x = sample.at.timeIntervalSince(trace.window.lowerBound) / span
            return NSPoint(x: plot.minX + plot.width * max(0, min(x, 1)),
                           y: plot.minY + plot.height * max(0, min(sample.percent / 100, 1)))
        }

        NSColor.separatorColor.setStroke()
        let baseline = NSBezierPath()
        baseline.move(to: NSPoint(x: plot.minX, y: plot.minY + 0.5))
        baseline.line(to: NSPoint(x: plot.maxX, y: plot.minY + 0.5))
        baseline.lineWidth = 1
        baseline.stroke()
        let ceiling = NSBezierPath()
        ceiling.move(to: NSPoint(x: plot.minX, y: plot.maxY - 0.5))
        ceiling.line(to: NSPoint(x: plot.maxX, y: plot.maxY - 0.5))
        ceiling.lineWidth = 1
        ceiling.setLineDash([1, 2], count: 2, phase: 0)
        ceiling.stroke()

        guard let last = trace.samples.last else { return }
        let accent = trace.alert ? NSColor.systemRed : NSColor.controlAccentColor
        if let projection = trace.projection {
            let dashed = NSBezierPath()
            dashed.move(to: point(last))
            dashed.line(to: point(projection))
            dashed.lineWidth = 1
            dashed.setLineDash([2, 2], count: 2, phase: 0)
            NSColor.secondaryLabelColor.setStroke()
            dashed.stroke()
        }
        let line = NSBezierPath()
        line.move(to: point(trace.samples[0]))
        for sample in trace.samples.dropFirst() { line.line(to: point(sample)) }
        line.lineWidth = 1.5
        line.lineJoinStyle = .round
        line.lineCapStyle = .round
        accent.setStroke()
        line.stroke()
        let end = point(last)
        accent.setFill()
        NSBezierPath(ovalIn: NSRect(x: end.x - 2, y: end.y - 2, width: 4, height: 4)).fill()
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

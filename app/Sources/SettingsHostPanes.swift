import AppKit
import SwiftUI

extension SettingsView {
    // MARK: Greenlight, on its host

    @ViewBuilder var automation: some View {
        let subscriptionRows: [(String, String)] = (c.usageSnapshot ?? []).flatMap { provider in
            let name = provider["name"] as? String ?? provider["id"] as? String ?? "Agent"
            return (provider["subscriptions"] as? [[String: Any]] ?? []).map { sub in
                let label = sub["label"] as? String ?? sub["id"] as? String ?? "Subscription"
                let state = sub["state"] as? String ?? "failed"
                return ("\(name) · \(label)", state == "ok" ? "Signed in" : state == "out" ? "Signed out" : "Usage unavailable")
            }
        }
        if !subscriptionRows.isEmpty {
            box("Subscriptions", aside: "Sign in with each agent's CLI") {
                ForEach(subscriptionRows.indices, id: \.self) { i in
                    row(subscriptionRows[i].0) { Text(subscriptionRows[i].1).font(ds(DS.TypeRole.label)).foregroundColor(sub) }
                }
            }
        }
        let failed = !c.greenlightEveryNote.isEmpty && !c.greenlightEveryLoading
        let intervals = [10, 15, 30, 60]
        box("Workspace scan") {
            row("Scan every", c.greenlightEveryLoading ? "Checking \(hostLabel)…" : c.greenlightEvery == 0 ? "Off: nothing scans or starts agents on a schedule."
                : "Scans every workspace on \(hostLabel), starts agents when work is waiting, and refreshes the dashboard.") {
                Picker("Scan interval", selection: Binding(get: { c.greenlightEvery }, set: c.setGreenlightEvery)) {
                    Text("Off").tag(0)
                    ForEach(intervals, id: \.self) { Text($0 == 60 ? "1 hour" : "\($0) min").tag($0) }
                    if c.greenlightEvery != 0 && !intervals.contains(c.greenlightEvery) { Text(c.greenlightEvery < 0 ? "Custom" : "\(c.greenlightEvery) min").tag(c.greenlightEvery) }
                }.labelsHidden().fixedSize().onAppear(perform: c.loadGreenlightEvery).disabled(c.greenlightEveryLoading)
            }
        }
        if failed {
            let msg = c.greenlightEveryFail == nil ? c.greenlightEveryNote : c.greenlightEveryNote + " The schedule shown may be out of date."
            banner("crashed", msg, failed: true) { Button("Retry", action: c.retryGreenlightEvery) }
                .padding(.top, -DS.Space.s16)
        }
        box("Background agents") {
            ruled(ModelSelector(c: c, title: "Workspace pages", hint: "Builds each workspace's page on the dashboard.", model: $c.designModel, effort: $c.designEffort, allowedHarnesses: writerHarnesses, fallbacks: $c.designFallbacks, tier: .fast))
            dependent(off: false) {
                row("Rebuild", c.designParallel == 0 ? "A page builds only when you open it." : "Workspaces whose state changed rebuild in the background.") {
                    Picker("Rebuild pages", selection: Binding(get: { c.designParallel > 0 }, set: { c.designParallel = $0 ? max(c.designParallel, 3) : 0 })) {
                        Text("On demand").tag(false); Text("Background").tag(true)
                    }.labelsHidden().pickerStyle(.segmented).fixedSize()
                }
                if c.designParallel > 0 {
                    row("Pages at once") { Stepper("\(c.designParallel)", value: $c.designParallel, in: 1...10).fixedSize().accessibilityLabel("Parallel builds") }
                }
            }
            ruled(ModelSelector(c: c, title: "Next-step suggestions", hint: "Suggests the next action on each hex when its state moves.", model: $c.nextModel, effort: $c.nextEffort, allowedHarnesses: writerHarnesses, fallbacks: $c.nextFallbacks, tier: .fast))
            row("Idle check-in", "When you're at your Mac but haven't done anything in Greenlight for this long, the chat suggests what to work on next.") {
                Picker("Idle check-in", selection: $c.checkInMins) { Text("Off").tag(0); Text("15 min").tag(15); Text("30 min").tag(30); Text("1 hour").tag(60) }.labelsHidden().fixedSize()
            }
            row("Watch workspaces", "When a workspace starts needing you, the chat looks into it and asks you a question if one's worth asking.") {
                Toggle("Watch workspaces", isOn: $c.watch).labelsHidden().toggleStyle(.switch)
            }
        }
        box("Full send", aside: "fullsend.py on \(hostLabel)") {
            ruled(ModelSelector(c: c, title: "Full send model", hint: "Runs the agents in the workspaces you hand to Chief and makes Chief's calls for them. Chief's chat keeps its own model.",
                                model: Binding(get: { c.fsModel }, set: { c.fullSendConfig(model: $0) }),
                                effort: Binding(get: { c.fsEffort }, set: { c.fullSendConfig(effort: $0) }), tier: .capable))
                .onAppear { c.fullSendConfig() }
            if !c.fsNote.isEmpty { ruled(note(c.fsNote).padding(DS.Space.s16)) }
        }
        box("System One", aside: "decide.py on \(hostLabel)") {
            row("Quick decisions", c.s1Provider == "local" ? "Off: greenlight's own patterns decide. On: a fast model reads what each agent's terminal shows (any harness), what your goals ask (hold, stay draft, park, revisit) and which hexes Chief's reply is about."
                : "Reads what each agent's terminal shows, what your goals ask and which hexes Chief's reply is about. Patterns still hold: a model only adds a hold, never takes one away.") {
                if c.s1Loading { ProgressView().controlSize(.small) }
                Picker("System One model", selection: Binding(get: { c.s1Provider }, set: { c.setSystemOne(provider: $0) })) {
                    Text("Off").tag("local"); Text("Jev").tag("jev"); Text("Haiku").tag("haiku")
                }.labelsHidden().pickerStyle(.segmented).fixedSize().onAppear(perform: c.loadSystemOne)
            }
            dependent(off: c.s1Provider == "local") {
                row("If it fails", "Asked when the first model errors or times out; after it, the patterns.") {
                    Picker("System One fallback", selection: Binding(get: { c.s1Fallback }, set: { c.setSystemOne(fallback: $0) })) {
                        Text("Patterns").tag("")
                        if c.s1Provider != "haiku" { Text("Haiku").tag("haiku") }
                        if c.s1Provider != "jev" { Text("Jev").tag("jev") }
                    }.labelsHidden().fixedSize()
                }
                row("TypeSafe key", c.s1Key ? "Stored on \(hostLabel), for Jev." : "Jev needs one: set it here, or TYPESAFE_API_KEY on \(hostLabel).") {
                    Button(c.s1Key ? "Change key…" : "Set key…") { actions.setTypesafeKey() }
                }
                row("Test", c.s1Test.isEmpty ? "Asks each model a question with a known answer." : c.s1Test) { Button("Test") { c.testSystemOne() } }
            }
            if !c.s1Note.isEmpty { ruled(note(c.s1Note).padding(DS.Space.s16)) }
        }
        // ponytail: auto-run is loaded per repo, so it's a link, not the design's every-repo table
        banner("bolt", "Auto-run jobs (Fix CI, Resolve threads, Fix conflicts, Verify, Review) are set per repository.") { Button("Open Repositories") { c.settingsTab = "Repositories" } }
    }

    // MARK: Autonomy (autonomy.py on the host)

    static let kindTitle = ["delete-workspace": "Delete a finished workspace", "keep-draft": "Keep a PR as a draft", "merge-held": "Merge a held PR",
                            "milestone": "Set a milestone", "agent-stuck": "Unstick an agent", "signoff": "Sign off a step"]
    static let deliveryTitle = ["review-verdict": "Review verdict", "merge-held": "Merge held", "goal": "Workspace goal",
                                "audit-blocked": "Audit blocked", "cleanup": "Cleanup", "agent-waiting": "Agent waiting",
                                "task-stalled": "Chief's TODO stalled", "watch": "Watch workspaces", "check-in": "Idle check-in"]
    func kindStats(_ k: AutonomyReport.Kind) -> String? {
        let past = k.n.map { n in "\(k.right ?? 0) of \(n) guesses matched your answer." }  // none checked yet: no hint, the section says it once
        return k.eligible ? past : "A human gate: Greenlight never answers this for you, nor preselects it."
    }
    /// §10.4 Invalid: a caption under the field in status.crashed.fg, the words carrying it
    private func fieldError(_ why: String) -> some View {
        Text(why).font(ds(DS.TypeRole.caption)).foregroundColor(Color(DS.Palette.statusCrashedFg, dark: isDark))
            .frame(width: 220, alignment: .leading).fixedSize(horizontal: false, vertical: true)
    }
    @ViewBuilder var autonomyPane: some View {
        note("Greenlight learns from past answers and asks when it’s unsure.")
        if let r = c.autonomy, let bars = r.writtenBar { fullSendBarBox(r, bars) }  // first, above The Desk: its (?) and rows are the form's first controls
        if c.bannersOff {
            banner("bell", "macOS isn't showing Greenlight's banners: they're off in System Settings.") {
                Button("Open System Settings") { NSWorkspace.shared.open(notificationSettingsURL) }
            }
        }
        box("The Desk", aside: "Between rounds, desk pings collect quietly and ones that settle on their own are counted in the round summary. Past the daily budget, non-exempt banner pings wait for the next round.") {
            row("Round times", "Local 24-hour times (HH:MM, comma-separated). Empty turns off scheduled rounds.") {
                VStack(alignment: .leading, spacing: DS.Space.s4) {
                    TextField("08:30, 12:30, 16:30, 00:30", text: $c.roundTimesDraft)
                        .textFieldStyle(DSField(invalid: c.roundTimesError != nil)).font(sys(size: DS.TypeRole.label.size, design: .monospaced)).frame(width: 220)
                        .accessibilityLabel("Round times")
                        .accessibilityValue(c.roundTimesError.map { "\(c.roundTimesDraft). Invalid: \($0)" } ?? c.roundTimesDraft)
                        .onSubmit(c.commitRoundTimes)
                    if let err = c.roundTimesError { fieldError(err) }
                }
            }
            row("Daily banner budget", "Banners allowed per day outside rounds before pings wait for the next round.") {
                Picker("Daily banner budget", selection: $c.bannerBudget) {
                    Text("Rounds only (0)").tag(0)
                    Text("1 / day").tag(1)
                    Text("2 / day").tag(2)
                    Text("3 / day").tag(3)
                    Text("5 / day").tag(5)
                    Text("10 / day").tag(10)
                    Text("Unlimited").tag(-1)
                }.labelsHidden().fixedSize()
            }
            row("Always interrupt", "Ping kinds exempt from the daily banner budget (comma-separated).") {
                VStack(alignment: .leading, spacing: DS.Space.s4) {
                    TextField("ci-outage, forge-outage, automation-failed", text: $c.alwaysInterruptDraft)
                        .textFieldStyle(DSField(invalid: c.alwaysInterruptError != nil)).font(sys(size: DS.TypeRole.label.size, design: .monospaced)).frame(width: 220)
                        .accessibilityLabel("Always interrupt kinds")
                        .accessibilityValue(c.alwaysInterruptError.map { "\(c.alwaysInterruptDraft). Invalid: \($0)" } ?? c.alwaysInterruptDraft)
                        .onSubmit(c.commitAlwaysInterrupt)
                    if let err = c.alwaysInterruptError { fieldError(err) }
                }
            }
            row("Morning brief & handoff", "Post Chief's morning brief at the first day round and end-of-day handoff at the last, in Center's chat.") {
                Toggle("Morning brief & handoff", isOn: $c.briefsEnabled).labelsHidden().toggleStyle(.switch)
            }
        }.onAppear { c.syncDeskDrafts(); c.readBannersOff() }
            .onReceive(NotificationCenter.default.publisher(for: NSApplication.didBecomeActiveNotification)) { _ in c.readBannersOff() }
            .onDisappear { c.commitRoundTimes(); c.commitAlwaysInterrupt() }
        Group {
            if let r = c.autonomy {
                ForEach(r.candidates, id: \.kind) { cand in
                    banner("graduation", "\(Self.kindTitle[cand.kind] ?? cand.kind): \(cand.right) of \(cand.n) sure guesses were right. Let Greenlight answer these itself?") {
                        Button("Turn on") { c.setAutonomy(["--auto", cand.kind, "on"]) }
                    }
                }
                box("Answered for you", aside: "At 95% sure, with the kind turned on here, it answers an inactive choice such as keep draft; you can ask it to reconsider. At 65% it preselects the answer in the bell.\(r.kinds.contains { $0.n != nil } ? "" : " No guesses checked yet.")") {
                    ForEach(r.kinds, id: \.kind) { k in
                        row(Self.kindTitle[k.kind] ?? k.kind, kindStats(k)) {
                            if k.eligible {
                                Toggle(Self.kindTitle[k.kind] ?? k.kind, isOn: Binding(get: { k.opted }, set: { c.setAutonomy(["--auto", k.kind, $0 ? "on" : "off"]) }))
                                    .labelsHidden().toggleStyle(.switch)
                            } else {
                                Label { Text("Always asks") } icon: { Image(ds: "lock") }.font(ds(DS.TypeRole.body)).foregroundColor(sub)
                            }
                        }
                    }
                }
                if let dlKinds = r.deadlineKinds, !dlKinds.isEmpty {
                    box("Defaults with a deadline", aside: "For kinds you opt in here, pings become Desk notices whose first option runs at the next round unless you pick otherwise. Undo within 24 h re-opens the question. Gates, deletes, stops, resets and merges are never eligible.\(c.roundTimes.isEmpty ? " Scheduled rounds are off — set Round times above for deadlines to run." : "")") {
                        ForEach(dlKinds, id: \.kind) { k in
                            let title = Self.kindTitle[k.kind] ?? Self.deliveryTitle[k.kind] ?? k.kind
                            row(title, k.eligible ? "Carries out the first option at the next round unless you answer first."
                                : "Never eligible: gates, deletes, stops, resets and merges always ask.") {
                                if k.eligible {
                                    Toggle("\(title) deadline default", isOn: Binding(get: { k.opted }, set: { on in
                                        var args = ["--deadline", k.kind, on ? "on" : "off"]
                                        if on { args += c.roundTimesSyncArgs() }
                                        c.setAutonomy(args)
                                    })).labelsHidden().toggleStyle(.switch)
                                } else {
                                    Label { Text("Always asks") } icon: { Image(ds: "lock") }.font(ds(DS.TypeRole.body)).foregroundColor(sub)
                                }
                            }
                        }
                    }
                }
                box("Questions nobody asked for") {
                    row("Ping gate", "Idle check-ins and the watch go out only while you act on them more often than you dismiss them (✕, or left unanswered a day).") {
                        Picker("Ping gate", selection: Binding(get: { r.gate }, set: { c.setAutonomy(["--gate", "\($0)"]) })) {
                            Text("Off").tag(0.0); Text("Lenient").tag(0.25); Text("Balanced").tag(0.35); Text("Strict").tag(0.5)
                        }.labelsHidden().fixedSize()
                    }
                }
                if let delivery = r.delivery, !delivery.isEmpty {
                    box("Ping delivery", aside: "Banner raises a notification. Desk lists it in the Decision Queue and glance count with no banner. Board shows it on the workspace's card only. Quiet silences banners; away hours hold them until they end.") {
                        ForEach(delivery, id: \.kind) { item in
                            let title = Self.deliveryTitle[item.kind] ?? Self.kindTitle[item.kind] ?? item.kind
                            row(title, item.kind) {
                                Picker("\(title) delivery", selection: Binding(
                                    get: { item.policy },
                                    set: { c.setAutonomy(["--delivery", item.kind, $0]) }
                                )) {
                                    Text("Banner").tag("banner")
                                    Text("Desk").tag("desk")
                                    Text("Board").tag("board")
                                }.labelsHidden().pickerStyle(.segmented).fixedSize()
                            }
                        }
                    }
                }
                if !r.recent.isEmpty {
                    box("Answered for you lately") {
                        ForEach(r.recent) { a in
                            ruled(AutonomyActRow(a: a, title: Self.kindTitle[a.kind] ?? Self.deliveryTitle[a.kind] ?? a.kind, fg: fg, dim: dim) { c.undoAudit(a.id) })
                        }
                    }
                }
            } else if c.autonomyNote.isEmpty {
                HStack(spacing: DS.Space.s8) { ProgressView().controlSize(.small); note("Reading \(hostLabel)…") }
            }
            if !c.autonomyNote.isEmpty {
                banner("alert", c.autonomyNote) { Button("Retry", action: c.loadAutonomy) }
            }
        }.onAppear(perform: c.loadAutonomy)
        awayHoursBox  // the app's own: shown before the host's autonomy loads, and when it can't
    }

    private func awayInterruptBinding(_ kind: String) -> Binding<Bool> {
        Binding(
            get: { c.awayInterruptKinds.contains(kind) },
            set: { on in
                var list = c.awayInterruptKinds
                if on {
                    if !list.contains(kind) { list.append(kind) }
                } else {
                    list.removeAll { $0 == kind }
                }
                c.awayInterruptKinds = list
            }
        )
    }

    @ViewBuilder var awayHoursBox: some View {
        let startStops = AwayHours.timeStops.contains(c.awayStartMinutes) ? AwayHours.timeStops : (AwayHours.timeStops + [c.awayStartMinutes]).sorted()
        let endStops = AwayHours.timeStops.contains(c.awayEndMinutes) ? AwayHours.timeStops : (AwayHours.timeStops + [c.awayEndMinutes]).sorted()
        let sameTimes = c.awayStartMinutes == c.awayEndMinutes
        let hoursHint = !c.awayHoursEnabled
            ? "Local time on this Mac."
            : sameTimes
            ? "Start and end match — no banners are held."
            : "Local time on this Mac. Held questions wait in the Decision Queue until \(AwayHours.formatMinutes(c.awayEndMinutes))."
        // Off: what happens to pending questions is said on the toggle's own row, at full contrast, not in the dimmed group below (#643)
        let toggleHint = c.awayHoursEnabled ? "Default 03:00–08:00 local time."
            : "Off — banners aren't held, and questions held overnight are shown shortly (once Quiet is off, if it's on)."
        box("Away hours", aside: "Banners are held during these hours while the backend keeps working overnight. Held questions appear when away hours end. Your iPhone and your other Macs use the same hours.") {
            toggleRow("Hold banners during away hours", toggleHint, $c.awayHoursEnabled)
            dependent(off: !c.awayHoursEnabled) {
                row("Hours", hoursHint) {
                    Picker("Away hours start", selection: $c.awayStartMinutes) {
                        ForEach(startStops, id: \.self) { Text(AwayHours.formatMinutes($0)).tag($0) }
                    }.labelsHidden().fixedSize()  // the hidden title is its one accessibility name (#643: a second label read it twice)
                    Text("to").font(ds(DS.TypeRole.label)).foregroundColor(sub)
                    Picker("Away hours end", selection: $c.awayEndMinutes) {
                        ForEach(endStops, id: \.self) { Text(AwayHours.formatMinutes($0)).tag($0) }
                    }.labelsHidden().fixedSize()
                }
                ruled(VStack(alignment: .leading, spacing: DS.Space.s2) {
                    Text("Always interrupt").font(ds(DS.TypeRole.label)).foregroundColor(sub)
                    note("These kinds still raise a banner during away hours.")
                }.padding(.horizontal, DS.Space.s16).padding(.top, DS.Space.s12).padding(.bottom, DS.Space.s4).frame(maxWidth: .infinity, alignment: .leading))
                ForEach(AwayHours.interruptChoices, id: \.kind) { choice in
                    toggleRow(choice.title, choice.hint, awayInterruptBinding(choice.kind))
                }
            }
        }
    }

    // Projects: the Basement's projects.json on this Mac ([{id, name, repos, dirs, dir?}]), saved as you change them. The one editor for them
    // (the Basement's Edit projects… and Greenlight Center's open it).
    func pid(_ p: [String: Any]) -> String { p["id"] as? String ?? "" }
    func pname(_ p: [String: Any]) -> String { p["name"] as? String ?? "Project" }
    func pstrings(_ p: [String: Any], _ k: String) -> [String] { p[k] as? [String] ?? [] }
    func projectOf(_ r: String) -> [String: Any]? { rs.projs.first { pstrings($0, "repos").contains(r) } }
    var allRepos: [String] { Array(Set(rs.repos + rs.projs.flatMap { pstrings($0, "repos") })).sorted() }

    func commitProjects(_ edit: (inout [[String: Any]]) -> Void) {
        var list = rs.projs; edit(&list)
        if actions.saveProjects(list) { rs.projs = list; rs.projNote = "" } else { rs.projNote = "Couldn't save the projects." }
    }
    /// Pure project-list update assigning `repo` to `to` (`""` unassigns from all projects),
    /// returning `nil` if `to` is non-empty and no longer exists (preserving existing assignments).
    static func assigningProject(_ repo: String, to: String, in projects: [[String: Any]]) -> [[String: Any]]? {
        guard to.isEmpty || projects.contains(where: { ($0["id"] as? String ?? "") == to }) else { return nil }
        return projects.map { p in
            var copy = p
            let repos = (p["repos"] as? [String] ?? []).filter { $0 != repo }
            copy["repos"] = repos + ((p["id"] as? String ?? "") == to ? [repo] : [])
            return copy
        }
    }
    /// A repo in one project (to: "" takes it out of every project).
    func setProject(_ r: String, _ to: String) {  // ponytail: a repo the Basement put in two projects ends up in one
        guard let next = Self.assigningProject(r, to: to, in: rs.projs) else { return }
        commitProjects { $0 = next }
    }
    @discardableResult func addProject() -> String {
        let id = "p" + String(UUID().uuidString.lowercased().filter { $0.isLetter || $0.isNumber }.prefix(12))
        commitProjects { $0.append(["id": id, "name": "New project", "repos": [String](), "dirs": [String]()]) }
        rs.proj = id
        return id
    }
    func deleteProject(_ id: String) {
        let a = NSAlert(); a.messageText = "Delete \(pname(rs.projs.first { pid($0) == id } ?? [:]))?"
        a.informativeText = "Its repositories stay; they just aren't in a project. Folders and terminals aren't touched."
        a.addButton(withTitle: "Delete"); a.addButton(withTitle: "Cancel")
        guard a.runModal() == .alertFirstButtonReturn else { return }
        commitProjects { $0.removeAll { pid($0) == id } }
        rs.proj = rs.projs.first.map(pid) ?? ""
    }
    /// Choose folder…: the system's picker, for folders on this Mac (a remote host's: type the path).
    func chooseDir() {
        if let p = pickFolder("Add folder") { rs.draftDir = p; addDir() }
    }
    private func pickFolder(_ prompt: String) -> String? {
        let p = NSOpenPanel(); p.canChooseDirectories = true; p.canChooseFiles = false; p.prompt = prompt
        return p.runModal() == .OK ? p.url?.path : nil
    }
    static func validateProjectDir(_ raw: String, local: Bool, hostLabel: String, homeDir: String = NSHomeDirectory()) -> (path: String?, error: String?) {
        var d = raw.trimmingCharacters(in: .whitespaces)
        if local && (d == "~" || d.hasPrefix("~/")) { d = homeDir + d.dropFirst() }
        while d.count > 1 && d.hasSuffix("/") { d.removeLast() }
        if hasParentTraversalSegment(d) {
            return (nil, "\(d): paths with “..” aren’t supported.")
        }
        guard isValidPosixPath(d) else {
            return (nil, "\(d) isn't a full path" + (local ? "" : " on \(hostLabel), starting with /") + " (letters, digits, spaces and . _ - @ + ~ , ( ) # = % ' & [ ] only).")
        }
        return (d, nil)
    }
    func addDir() {
        let res = Self.validateProjectDir(rs.draftDir, local: isLocalHost(host), hostLabel: hostLabel)
        guard let d = res.path else { rs.projNote = res.error ?? ""; return }
        let id = rs.proj
        commitProjects { l in if let j = l.firstIndex(where: { pid($0) == id }), !pstrings(l[j], "dirs").contains(d) { l[j]["dirs"] = pstrings(l[j], "dirs") + [d] } }
        rs.draftDir = ""
    }

    @ViewBuilder var projects: some View {
        split("Projects", "Group repositories and folders into separate Basement windows.", add: ("New project", { _ = addProject() }),
              empty: rs.projs.isEmpty ? ("folder", "No projects yet", "A project is a set of repositories and the folders they're checked out in.") : nil) {
            ForEach(rs.projs.indices, id: \.self) { i in
                let p = rs.projs[i], n = pstrings(p, "repos").count, d = pstrings(p, "dirs").count
                listItem(pname(p), "\(n) \(n == 1 ? "repo" : "repos") · \(d) \(d == 1 ? "folder" : "folders")", on: pid(p) == rs.proj, icon: "folder") { rs.proj = pid(p); rs.draftDir = ""; rs.projNote = "" }
            }
        } detail: {
            if let i = rs.projs.firstIndex(where: { pid($0) == rs.proj }) { projectDetail(i) } else { emptyDetail("folder", "No project selected", "Pick one from the list, or make a new one under it.") }
            if !rs.projNote.isEmpty { note(rs.projNote) }
        }.onAppear { if !rs.projs.contains(where: { pid($0) == rs.proj }) { rs.proj = rs.projs.first.map(pid) ?? "" } }
    }

    @ViewBuilder func projectDetail(_ i: Int) -> some View {
        let p = rs.projs[i], id = pid(p), dirs = pstrings(p, "dirs"), repos = pstrings(p, "repos"), opensIn = p["dir"] as? String ?? dirs.first
        let mutate: ((inout [String: Any]) -> Void) -> Void = { fn in
            commitProjects { l in if let idx = l.firstIndex(where: { pid($0) == id }) { fn(&l[idx]) } }
        }
        HStack(spacing: DS.Space.s12) {
            TextField("Project name", text: Binding(get: { pname(p) }, set: { v in mutate { $0["name"] = String(v.prefix(80)) } }))
                .textFieldStyle(.plain).font(sys(size: 20, weight: .bold)).foregroundColor(fg)
            Button("Delete", role: .destructive) { deleteProject(id) }
        }
        box("Terminal") {
            row("New terminals open in", "Empty: the project's first folder.") {
                Picker("New terminals open in", selection: Binding(get: { p["dir"] as? String ?? "" }, set: { v in mutate { $0["dir"] = v.isEmpty ? nil : v } })) {
                    Text("First folder").tag("")
                    ForEach(dirs, id: \.self) { Text($0).tag($0) }
                }.labelsHidden().frame(maxWidth: 260)
            }
        }
        box("Folders", aside: "Full paths on \(hostLabel)") {
            ForEach(dirs, id: \.self) { d in
                pathRow("folder", d) {
                    if d == opensIn { chip("new terminals") }
                    else { Button("Open terminals here") { mutate { $0["dir"] = d } }.buttonStyle(.borderless).font(sys(size: DS.TypeRole.label.size)) }
                    xButton("Remove \(d)") { mutate { $0["dirs"] = pstrings($0, "dirs").filter { $0 != d }; if $0["dir"] as? String == d { $0["dir"] = nil } } }
                }
            }
            ruled(HStack(spacing: 10) {
                TextField(isLocalHost(host) ? "~/src/another-repo" : "/srv/src/another-repo", text: $rs.draftDir).textFieldStyle(DSField()).font(sys(size: DS.TypeRole.label.size, design: .monospaced)).onSubmit(addDir)
                    .accessibilityLabel("New folder path")
                Button("Add folder", action: addDir).disabled(rs.draftDir.trimmingCharacters(in: .whitespaces).isEmpty)
                if host.isEmpty || host == "local" { Button("Choose folder…", action: chooseDir) }
            }.padding(.horizontal, DS.Space.s16).padding(.vertical, 10))
        }
        box("Repositories", aside: "\(repos.count) \(repos.count == 1 ? "repo" : "repos")") {
            ForEach(repos, id: \.self) { r in
                pathRow("branch", r) {
                    Button("Open") { c.settingsTab = "Repositories"; rs.adding = false; rs.open(r) }.buttonStyle(.borderless)
                    xButton("Remove \(r) from this project") { setProject(r, "") }
                }
            }
            if repos.isEmpty { ruled(note("No repositories in this project yet.").padding(DS.Space.s16).frame(maxWidth: .infinity, alignment: .leading)) }
            ruled(HStack {
                Menu("Add a repository…") {
                    ForEach(allRepos.filter { !repos.contains($0) }, id: \.self) { r in
                        Button(r + (projectOf(r).map { " (from \(pname($0)))" } ?? "")) { setProject(r, id) }
                    }
                }.fixedSize()
                Spacer()
            }.padding(.horizontal, DS.Space.s16).padding(.vertical, 10))
        }
    }

    @ViewBuilder var repositories: some View {
        split("Repositories", "Manage where agents run and how changes reach a merge.",
              add: ("Add repository", { rs.adding = true; rs.draftRepo = ""; rs.draftProj = rs.projs.first.map(pid) ?? ""; rs.projNote = "" }),
              empty: allRepos.isEmpty && !rs.adding && !rs.busy ? ("branch", "No repositories yet", rs.projNote.isEmpty ? "A repository gets its own lifecycle, rules and prompts here." : rs.projNote) : nil) {
            ForEach(allRepos, id: \.self) { r in
                let on = !rs.adding && rs.repo == r
                let hostTag = lookupRepoHost(r, in: rs.repoHosts)?.target == "mac" ? " · Mac" : ""
                listItem(r, (projectOf(r).map(pname) ?? "No project") + hostTag, on: on, tag: on && rs.source == "yours" ? "yours" : nil) { rs.adding = false; rs.projNote = ""; rs.open(r) }
            }
            if allRepos.isEmpty && rs.busy { note("Loading…").padding(DS.Space.s12) }
        } detail: {
            if rs.adding { addRepoForm } else if !rs.repo.isEmpty { repoDetail } else { emptyDetail("branch", "No repository selected", "Pick one from the list, or add one under it.") }
        }.onAppear { takeRepo() }.onChange(of: c.settingsRepo) { takeRepo() }
    }

    func takeRepo() {  // "repo", "repo/kind" (Prompts), "repo/stages|auto|rules", or "+" (Add repository)
        if c.settingsRepo == "+" {
            rs.adding = true; rs.draftRepo = ""; rs.draftProj = rs.projs.first.map(pid) ?? ""; rs.projNote = ""; c.settingsRepo = ""
            return
        }
        let p = c.settingsRepo.split(separator: "/").map(String.init); if p.isEmpty { return }
        let kind = p.count > 1 && RulesStore.kinds.contains { $0.0 == p[1] } ? p[1] : nil
        if p.count > 1 {
            if kind != nil { rs.rtab = "prompts" }
            else if ["stages", "auto", "rules", "prompts", "config"].contains(p[1]) { rs.rtab = p[1] }
        }
        rs.adding = false; rs.open(p[0], kind: kind); c.settingsRepo = ""
    }

    enum AddRepoPlan: Equatable {
        case failed(String)
        case apply(assign: [String], pick: String, note: String?)
    }

    private var hasDraftProject: Bool { !rs.draftProj.isEmpty && rs.projs.contains { pid($0) == rs.draftProj } }
    private var trimmedDraftRepo: String { rs.draftRepo.trimmingCharacters(in: .whitespacesAndNewlines) }

    /// Computes which repositories to assign, select, or report from an `import-apply` response.
    /// Already-registered repos inside a parent folder keep their existing project; only newly added repos,
    /// unassigned repos, or a single explicitly targeted repo (matched by host-resolved path) are assigned.
    static func resolveAddRepo(response j: [String: Any], typedPath path: String, hasProject: (String) -> Bool) -> AddRepoPlan {
        let validName: (String) -> Bool = { !$0.hasPrefix(".") && $0.range(of: #"^[\w.-]{1,100}$"#, options: .regularExpression) != nil }
        var seen = Set<String>()
        let strList: (String) -> [String] = { (j[$0] as? [String]) ?? [] }
        let added = strList("repos").map(repoFolderName).filter { validName($0) && seen.insert($0).inserted }
        let existingPairs: [(full: String, name: String)] = strList("existing").compactMap { full in
            let name = repoFolderName(full)
            return validName(name) && seen.insert(name).inserted ? (full, name) : nil
        }
        let rawInvalid = strList("invalid_repos")
        guard let first = added.first ?? existingPairs.first?.name else {
            let folderErr = ((j["sources"] as? [String: Any])?["folder"] as? [String: Any])?["error"] as? String
            let err = rawInvalid.count == 1 ? RulesStore.singleInvalidRepoError(rawInvalid[0])
                : RulesStore.skippedInvalidReposNote(rawInvalid)
                ?? folderErr.flatMap { $0.isEmpty ? nil : $0 }
                ?? "There’s no git repository at \(path)."
            return .failed(err)
        }
        let resolvedRoots = Set(strList("resolved_paths").map { ($0 as NSString).standardizingPath })
        let isDirect: (String) -> Bool = { full in
            let normFull = (full as NSString).standardizingPath
            if !resolvedRoots.isEmpty { return resolvedRoots.contains(normFull) }
            return path.hasPrefix("/") && normFull == (path as NSString).standardizingPath
        }
        let assignExisting = existingPairs.compactMap { pair -> String? in
            (!hasProject(pair.name) || (added.isEmpty && existingPairs.count == 1 && isDirect(pair.full))) ? pair.name : nil
        }
        let skipped = RulesStore.skippedInvalidReposNote(rawInvalid).map { [$0] } ?? []
        let notes = skipped + strList("hints")
        return .apply(assign: added + assignExisting, pick: first, note: notes.isEmpty ? nil : notes.joined(separator: "\n"))
    }

    @ViewBuilder var addRepoForm: some View {
        box("Add a repository") {
            row("Folder", "Its full path where Greenlight runs, like ~/code/repo. A folder of repositories adds each one.") {
                TextField("~/code/repo", text: $rs.draftRepo).textFieldStyle(DSField()).font(sys(size: DS.TypeRole.label.size, design: .monospaced)).frame(minWidth: 120, maxWidth: 240).onSubmit(addRepo)
                if isLocalHost(host) { Button("Choose…") { if let p = pickFolder("Choose") { rs.draftRepo = p } }.fixedSize() }
            }
            row("Project", rs.projs.isEmpty ? "Create a project to add this repository." : nil) {
                if !rs.projs.isEmpty {
                    Picker("Project", selection: $rs.draftProj) {
                        if !hasDraftProject { Text("Choose a project").tag(rs.draftProj) }
                        ForEach(rs.projs.indices, id: \.self) { j in
                            Text(Self.pickName(pname(rs.projs[j]), maxWidth: 115, middle: true)).tag(pid(rs.projs[j]))
                        }
                    }.labelsHidden().fixedSize()
                }
                Button("New project…") { rs.draftProj = addProject(); rs.proj = rs.draftProj }.fixedSize()
            }
        }.disabled(rs.busy)
        if !rs.projNote.isEmpty { note(rs.projNote) }
        HStack {
            Spacer()
            Button("Cancel") { rs.adding = false }.disabled(rs.busy)
            Button("Add repository", action: addRepo).keyboardShortcut(.defaultAction).buttonStyle(.borderedProminent)
                .disabled(rs.busy || trimmedDraftRepo.isEmpty || !hasDraftProject)
        }
    }
    /// A folder is registered (repos.json, as `greenlight.py repos add` does), or no scan would ever look in it.
    func addRepo() {
        guard !rs.busy else { return }
        let path = trimmedDraftRepo
        guard path.hasPrefix("/") || path.hasPrefix("~") else { rs.projNote = "Give the folder’s full path, starting with / or ~."; return }
        guard hasDraftProject else { rs.projNote = "Pick a project for it."; return }
        let proj = rs.draftProj
        let body = (try? JSONSerialization.data(withJSONObject: ["from": ["folder"], "paths": [path]])).flatMap { String(data: $0, encoding: .utf8) } ?? "{}"
        rs.projNote = ""
        let stillCurrent: () -> Bool = { rs.adding && trimmedDraftRepo == path && rs.draftProj == proj }
        rs.call("import-apply", "-", body, report: { if stillCurrent() { rs.projNote = $0 } }) { j in
            switch Self.resolveAddRepo(response: j, typedPath: path, hasProject: { projectOf($0) != nil }) {
            case let .failed(err):
                if stillCurrent() { rs.projNote = err }
                return
            case let .apply(assign, first, note):
                let projExists = rs.projs.contains(where: { pid($0) == proj })
                if projExists {
                    for n in assign { setProject(n, proj) }
                }
                if stillCurrent() {
                    let dropped = !assign.isEmpty && !projExists ? "That project no longer exists; the repository was added without a project." : nil
                    if let msg = [note, dropped].compactMap({ $0 }).joined(separator: " ") as String?, !msg.isEmpty { rs.projNote = msg }
                    rs.adding = false; rs.rtab = "stages"; rs.open(first)
                }
                actions.refreshTrees()
                actions.rescan()
            }
        }
    }

    func removeRepo(_ r: String) {
        let a = NSAlert(); a.messageText = "Remove \(r) from Greenlight?"
        a.informativeText = "Your git repository, branches, and files on disk aren't touched. Greenlight stops tracking it and removes its saved project assignment, lifecycle, prompts, and auto-run settings."
        a.addButton(withTitle: "Remove"); a.addButton(withTitle: "Cancel")
        guard a.runModal() == .alertFirstButtonReturn else { return }
        let forge = rs.repoPaths[r]
        rs.removeRepo(r) { note in
            let drop = Set([r] + (forge.map { [$0] } ?? []))
            commitProjects { l in for j in l.indices { l[j]["repos"] = pstrings(l[j], "repos").filter { !drop.contains($0) } } }
            if rs.repo.isEmpty, let next = allRepos.first { rs.pick(next) }
            if !note.isEmpty { rs.projNote = note }
            actions.refreshTrees()
            actions.rescan()
        }
    }

    @ViewBuilder var repoDetail: some View {
        let proj = projectOf(rs.repo), own = rs.source == "yours"
        HStack(alignment: .top, spacing: DS.Space.s12) {
            VStack(alignment: .leading, spacing: 3) {
                Text(rs.repo).font(ds(DS.TypeRole.strong)).foregroundColor(fg)  // the pane's title is the only 15
                if let subtitle = rs.repoPaths[rs.repo] ?? rs.repoCheckouts[rs.repo] ?? rs.localRepoCheckouts[rs.repo] { note(subtitle) }
            }
            Spacer(minLength: 0)
            Button(role: .destructive) { removeRepo(rs.repo) } label: {
                Image(ds: "trash", size: iconSize(DS.TypeRole.body.size)).foregroundColor(sub)
                    .frame(width: DS.Layout.controlHeightMd, height: DS.Layout.controlHeightMd).contentShape(Rectangle())
            }.buttonStyle(.plain).disabled(rs.busy).help("Remove repository")
                .accessibilityLabel("Remove \(rs.repo)")
        }
        if !rs.projNote.isEmpty { note(rs.projNote) }
        box {
            row("Project") {
                Picker("Project", selection: Binding(get: { proj.map(pid) ?? "" }, set: {
                    if $0 == "+" { setProject(rs.repo, addProject()); c.settingsTab = "Projects" } else { setProject(rs.repo, $0) }
                })) {
                    Text("No project").tag("")
                    ForEach(rs.projs.indices, id: \.self) { j in Text(Self.pickName(pname(rs.projs[j]), maxWidth: 200, middle: true)).tag(pid(rs.projs[j])) }  // as wide as its longest item
                    Divider()
                    Text("New project…").tag("+")  // "+" is no project's id
                }.labelsHidden().fixedSize()
            }
            row("Run agents on", repoHostHelp) {
                Picker("Host", selection: Binding(get: { rs.repoHostMode }, set: { rs.setHost($0) })) {
                    Text("Server").tag("server")
                    Text("Mac").tag("mac")
                    Text("Auto").tag("auto")
                }.labelsHidden().pickerStyle(.segmented).fixedSize()
            }
        }
        VStack(alignment: .leading, spacing: DS.Space.s8) {
            // Segmented tabs centred when they fit; shorter "Auto (N)" when a count would widen every segment past 820pt (#372)
            let autoFull = rs.autoOn.isEmpty ? "Auto-run" : "Auto-run (\(rs.autoOn.count))"
            let autoShort = rs.autoOn.isEmpty ? "Auto-run" : "Auto (\(rs.autoOn.count))"
            ViewThatFits(in: .horizontal) {
                Picker("Repository settings", selection: $rs.rtab) {
                    Text("Lifecycle").tag("stages"); Text(autoFull).tag("auto"); Text("Rules").tag("rules"); Text("Prompts").tag("prompts"); Text("Config").tag("config")
                }.pickerStyle(.segmented).labelsHidden().frame(maxWidth: .infinity)
                Picker("Repository settings", selection: $rs.rtab) {
                    Text("Lifecycle").tag("stages"); Text(autoShort).tag("auto"); Text("Rules").tag("rules"); Text("Prompts").tag("prompts"); Text("Config").tag("config")
                }.pickerStyle(.segmented).labelsHidden().frame(maxWidth: .infinity)
                Picker("Repository settings", selection: $rs.rtab) {
                    Text("Lifecycle").tag("stages"); Text(autoFull).tag("auto"); Text("Rules").tag("rules"); Text("Prompts").tag("prompts"); Text("Config").tag("config")
                }.labelsHidden().fixedSize()
            }
            if !rs.source.isEmpty && rs.rtab != "config" { HStack(alignment: .firstTextBaseline, spacing: DS.Space.s8) {
                Text(own ? "Your own lifecycle: \(greenlightHome)/lifecycles/\(rs.repo.replacingOccurrences(of: "/", with: "__")).md on \(hostLabel)." : "Using the \(rs.source) lifecycle. Saving makes it your own.")
                    .font(sys(size: DS.TypeRole.label.size)).foregroundColor(own ? accent : dim).fixedSize(horizontal: false, vertical: true)
                if own { Button("Use default", action: rs.reset).buttonStyle(.link).font(sys(size: DS.TypeRole.label.size)).disabled(rs.busy) }
            } }
        }
        if !rs.repoError.isEmpty && rs.repoUnloaded && rs.rtab != "config" {
            banner("alert", "Couldn't load all of \(rs.repo): \(rs.repoError)", failed: true) { Button("Retry", action: rs.retryRepo).disabled(rs.busy) }
        }
        switch rs.rtab {
        case "auto": autoRun
        case "rules":
            Group {
            editor($rs.rules, "Rules for \(rs.repo)", height: 220, title: "Rules", aside: "Markdown · every agent on \(rs.repo) follows these")
            editor($rs.checklist, "Checklist for \(rs.repo)", height: 180, title: "Reliability checklist", aside: "Diff-triggered checks · run only when matching files change",
                   placeholder: "- `app/*.html`: drive the changed dialogs with real clicks")
            }.disabled(!rs.lifecycleLoaded)
            saveRow("Save", ready: rs.lifecycleLoaded, rs.save)
        case "prompts": prompts
        case "config": repoConfig
        default: lifecycle
        }
    }

    var repoHostHelp: String {
        switch rs.repoHostMode {
        case "mac": return "Runs Chief and agents on this Mac (for local apps, Xcode, GUI tests)."
        case "auto":
            if rs.repoNeedsMac {
                return "Auto: runs on this Mac" + (rs.repoNeedsMacReason.isEmpty ? "." : " (\(rs.repoNeedsMacReason)).")
            }
            return "Auto: runs on \(hostLabel) (no Mac-only markers detected)."
        default:
            return isLocalHost(host) ? "Runs Chief and agents on this Mac (no remote server set in Hosts)." : "Runs Chief and agents on \(host) (default)."
        }
    }

    static func optBinding(_ k: String, in rs: RulesStore) -> Binding<Bool> {
        Binding(get: { rs.flagOption(k) }, set: { rs.setFlagOption(k, $0) })
    }
    func optBinding(_ k: String) -> Binding<Bool> {
        Self.optBinding(k, in: rs)
    }
    func optText(_ k: String) -> Binding<String> {
        Binding(get: { rs.options[k] ?? "" }, set: { v in
            let s = v.replacingOccurrences(of: "\n", with: "").replacingOccurrences(of: "\r", with: "")
            if s.isEmpty { rs.options[k] = nil } else { rs.options[k] = s }
        })
    }
    static func optChoice(_ k: String, in rs: RulesStore) -> Binding<String> {
        Binding(get: { rs.choiceOption(k) }, set: { rs.setChoiceOption(k, $0) })
    }
    func optChoice(_ k: String) -> Binding<String> {
        Self.optChoice(k, in: rs)
    }
    static func humanApprovalBinding(in rs: RulesStore) -> Binding<String> {
        Binding(get: { rs.humanApprovalOption() }, set: { rs.setHumanApprovalOption($0) })
    }
    var humanApprovalBinding: Binding<String> {
        Self.humanApprovalBinding(in: rs)
    }

    @ViewBuilder var lifecycle: some View {
        Group { lifecycleRows }.disabled(!rs.lifecycleLoaded)
        saveRow("Save", ready: rs.lifecycleLoaded, rs.save)
    }

    @ViewBuilder private var lifecycleRows: some View {
        box("Stages", aside: "In order. The first unmet stage is the \(rs.mrWord)'s next step.") {
            ForEach(rs.stages.indices, id: \.self) { i in stageRow(i) }
            ruled(HStack {
                Menu("Add stage…") {
                    ForEach(rs.builtins.keys.sorted().filter { k in !rs.stages.contains { $0.key == k } }, id: \.self) { k in
                        Button("\(k) (built-in)") { rs.stages.insert(Stage(key: k, req: rs.builtins[k] ?? "", done: ""), at: max(0, rs.stages.count - 1)) }
                    }
                    Divider()
                    Button("Your own (sign-off, label or check)…") { rs.addOwnStage() }
                }.fixedSize()
                Spacer()
            }.padding(.horizontal, DS.Space.s16).padding(.vertical, 10))
        }
        box("Options") {
            toggleRow("Solo", "Nobody else reviews this repo: a mergeable \(rs.mrWord) with no other approval comes to you to review and merge.", optBinding("solo"))
            toggleRow("Merge by itself", "Once every step before the merge passes (an agent's reviews and try-out, say), Greenlight merges without waiting on an approval or asking you.", optBinding("automerge"))
            toggleRow("Merge into any branch", "Greenlight may merge \(rs.mrWord)s whose target isn't the default branch.", optBinding("merge_any_base"))
            toggleRow("Auto-rebase", "Dispatch an agent to rebase when the forge reports the branch needs a rebase with no conflicts.", optBinding("auto_rebase"))
            row("Merge method", "Overrides your global config.json merge_method for this repository.") {
                Picker("Merge method", selection: optChoice("merge_method")) {
                    Text("Default").tag(""); Text("Merge").tag("merge"); Text("Squash").tag("squash"); Text("Rebase").tag("rebase")
                }.labelsHidden().frame(width: 140)
            }
            row("Human approval", "Overrides your global require_human_approval setting for this repository.") {
                Picker("Human approval", selection: humanApprovalBinding) {
                    Text("Default").tag(""); Text("Required").tag("true"); Text("Not required").tag("false")
                }.labelsHidden().frame(width: 140)
            }
            row("Review bot", "Overrides global review_bot for this repo. Set to none to disable.") {
                TextField("Global default", text: optText("review_bot")).textFieldStyle(DSField()).font(sys(size: DS.TypeRole.label.size, design: .monospaced)).frame(width: 180)
            }
            row("Milestone prefix", "Active milestone prefix for the milestone step (default Release-).") {
                TextField("Release-", text: optText("milestone")).textFieldStyle(DSField()).font(sys(size: DS.TypeRole.label.size, design: .monospaced)).frame(width: 180)
            }
        }
    }

    /// Show the order at a glance. Opening a built-in stage reveals the original
    /// key, the complete requirement and its edit actions together.
    private static let stageLabels = [
        "mr_open": ("mr", "Open"), "ci_green": ("ci", "CI checks"), "no_conflicts": ("conflict", "Resolve conflicts"),
        "verified": ("verify", "Verify"), "review_bot": ("review", "Assign review bot"), "milestone": ("flag", "Set milestone"),
        "ready": ("check", "Mark ready"), "threads": ("threads", "Resolve threads"), "approved": ("review", "Approval"),
        "merge": ("merge", "Merge"),
    ]

    @ViewBuilder private func builtinStage(_ stage: Stage, moves: some View) -> some View {
        let (icon, label) = Self.stageLabels[stage.key] ?? ("check", stage.key)
        let title = stage.key == "mr_open" ? "\(label) \(rs.mrWord)" : label
        let open = rs.openStages.contains(stage.key)
        Button { rs.openStages.formSymmetricDifference([stage.key]) } label: {
            HStack(spacing: DS.Space.s8) {
                Image(ds: icon).foregroundColor(sub)
                Text(title).font(ds(DS.TypeRole.body)).foregroundColor(fg)
                Spacer(minLength: 0)
                Image(ds: open ? "chevron-down" : "chevron-right", size: iconSize(DS.TypeRole.label.size)).foregroundColor(dim)
            }.frame(minHeight: DS.Space.s24).contentShape(Rectangle())
        }.buttonStyle(.plain).accessibilityLabel(title).accessibilityValue(open ? "Expanded" : "Collapsed")
        if open {
            HStack(spacing: DS.Space.s8) {
                Text(stage.key).font(ds(DS.TypeRole.code, mono: true)).foregroundColor(fg)
                note("Built-in")
                Spacer(minLength: 0)
                moves
            }
            Text((try? AttributedString(markdown: stage.req, options: .init(interpretedSyntax: .inlineOnlyPreservingWhitespace))) ?? AttributedString(stage.req))
                .font(ds(DS.TypeRole.caption)).foregroundColor(dim).fixedSize(horizontal: false, vertical: true)
        }
    }

    func stageRow(_ i: Int) -> some View {
        let safeStage: () -> Stage = { i < rs.stages.count ? rs.stages[i] : Stage(key: "", req: "", done: "") }
        let keyBind = Binding(get: { safeStage().key }, set: { if i < rs.stages.count { rs.stages[i].key = $0 } })
        let reqBind = Binding(get: { safeStage().req }, set: { if i < rs.stages.count { rs.stages[i].req = $0 } })
        let doneBind = Binding(get: { safeStage().done }, set: { if i < rs.stages.count { rs.stages[i].done = $0 } })
        let runBind = Binding(get: { safeStage().run }, set: { if i < rs.stages.count { rs.stages[i].run = $0 } })
        let ownerBind = Binding(get: { safeStage().owner }, set: { if i < rs.stages.count { rs.stages[i].owner = $0 } })
        let phaseBind = Binding(get: { safeStage().phase }, set: { if i < rs.stages.count { rs.stages[i].phase = $0 } })
        let cur = safeStage(), builtin = !cur.own
        let badge = cur.done.hasPrefix("label=") ? "Label" : cur.done.hasPrefix("check=") ? "CI check" : "Your sign-off"
        let moves = HStack(spacing: 0) {
            Button { if i > 0 && i < rs.stages.count { rs.stages.swapAt(i, i - 1) } } label: { Image(ds: "chevron-up").frame(width: 24, height: 24).contentShape(Rectangle()) }.disabled(i == 0).accessibilityLabel("Move stage \(i + 1) up")
            Button { if i + 1 < rs.stages.count { rs.stages.swapAt(i, i + 1) } } label: { Image(ds: "chevron-down").frame(width: 24, height: 24).contentShape(Rectangle()) }.disabled(i >= rs.stages.count - 1).accessibilityLabel("Move stage \(i + 1) down")
            Button { if i < rs.stages.count && rs.stages.count > 1 { rs.stages.remove(at: i) } } label: { Image(ds: "close").frame(width: 24, height: 24).contentShape(Rectangle()) }.disabled(rs.stages.count <= 1).padding(.leading, DS.Space.s8).accessibilityLabel("Remove stage \(i + 1)")
        }.buttonStyle(.borderless).foregroundColor(sub).frame(height: 24)
        // The fields share the row's width with nothing beside them (the buttons sit on the key's line) and give way down to a floor,
        // so a custom stage fits Repositories' detail at Settings' minimum width (#372)
        return ruled(HStack(alignment: .top, spacing: DS.Space.s12) {
            Text("\(i + 1)").font(sys(size: DS.TypeRole.label.size).monospacedDigit()).foregroundColor(dim).frame(width: 18, alignment: .trailing).padding(.top, 5)
            VStack(alignment: .leading, spacing: DS.Space.s4) {
                if builtin {
                    builtinStage(cur, moves: moves)
                } else {
                    HStack(spacing: DS.Space.s8) {
                        TextField("key", text: keyBind).textFieldStyle(DSField()).font(ds(DS.TypeRole.label, mono: true))
                            .frame(minWidth: 60, maxWidth: 180).accessibilityLabel("Stage \(i + 1) key")
                        chip(badge).fixedSize()
                        Spacer(minLength: 0)
                        moves
                    }
                    TextField("Requirement", text: reqBind).textFieldStyle(DSField()).accessibilityLabel("Stage \(i + 1) requirement")
                    HStack(spacing: DS.Space.s8) {
                        Picker("Done when", selection: Binding(
                            get: { doneBind.wrappedValue.hasPrefix("label=") ? "label" : doneBind.wrappedValue.hasPrefix("check=") ? "check" : "signoff" },
                            set: { doneBind.wrappedValue = $0 == "label" ? "label=" : $0 == "check" ? "check=" : "signoff" })) {
                            Text("You sign off").tag("signoff"); Text("It has a label").tag("label"); Text("CI check passes").tag("check")
                        }.labelsHidden().frame(width: 150)
                        if doneBind.wrappedValue.hasPrefix("label=") {
                            TextField("label", text: Binding(get: { String(doneBind.wrappedValue.dropFirst(6)) }, set: { doneBind.wrappedValue = "label=" + $0 }))
                                .textFieldStyle(DSField()).frame(minWidth: 80, maxWidth: 160).accessibilityLabel("Stage \(i + 1) label")
                        } else if doneBind.wrappedValue.hasPrefix("check=") {
                            TextField("check name", text: Binding(get: { String(doneBind.wrappedValue.dropFirst(6)) }, set: { doneBind.wrappedValue = "check=" + $0 }))
                                .textFieldStyle(DSField()).frame(minWidth: 80, maxWidth: 160).accessibilityLabel("Stage \(i + 1) check")
                        } else {
                            TextField("Run command (optional)", text: runBind).textFieldStyle(DSField()).font(sys(size: DS.TypeRole.label.size, design: .monospaced))
                                .frame(minWidth: 80, maxWidth: 200).accessibilityLabel("Stage \(i + 1) run command")
                        }
                    }
                    HStack(spacing: DS.Space.s8) {
                        Picker("Owner", selection: ownerBind) {
                            Text("Default owner").tag(""); Text("Agent").tag("agent"); Text("You").tag("me"); Text("Reviewers").tag("reviewers"); Text("CI").tag("ci")
                        }.labelsHidden().frame(minWidth: 100, maxWidth: 140)
                        Picker("Phase", selection: phaseBind) {
                            Text("Default phase").tag(""); Text("Define").tag("define"); Text("Build").tag("build"); Text("Verify").tag("verify"); Text("Review").tag("review"); Text("Land").tag("land")
                        }.labelsHidden().frame(minWidth: 100, maxWidth: 140)
                    }
                }
            }
        }.padding(.leading, DS.Space.s12).padding(.trailing, DS.Space.s12).padding(.vertical, 10))
    }

    @ViewBuilder var autoRun: some View {
        banner("bolt", "Runs in the \(rs.mrWord)'s workspace in a background tab, once per head commit, one job at a time. Never on goals marked hold, parked or automation. You're notified only if it needs you. Saved as you change it.")
        box {
            ForEach(rs.autoKinds, id: \.kind) { k in
                toggleRow(RulesStore.kinds.first { $0.0 == k.kind }?.1 ?? k.kind.capitalized, k.when, Binding(get: { rs.autoOn[k.kind] != nil }, set: { rs.setAuto(k.kind, $0 ? 0 : nil) }))
                if let g = rs.autoOn[k.kind], !k.gates.isEmpty {
                    let gateBind = Binding(get: { g }, set: { rs.setAuto(k.kind, $0) })
                    dependent(off: false) {
                        row("Then") {
                            // Segmented when wide; pop-up at Repositories' 820pt minimum width so long gate names fit (#372)
                            ViewThatFits(in: .horizontal) {
                                Picker("\(k.kind): then", selection: gateBind) { ForEach(k.gates.indices, id: \.self) { Text(k.gates[$0]).tag($0) } }
                                    .pickerStyle(.segmented).labelsHidden().fixedSize()
                                Picker("\(k.kind): then", selection: gateBind) { ForEach(k.gates.indices, id: \.self) { Text(k.gates[$0]).tag($0) } }
                                    .labelsHidden().fixedSize()
                            }
                        }
                    }
                }
            }
            if rs.autoKinds.isEmpty { note(rs.busy ? "Loading…" : "No auto-run jobs from \(hostLabel).").padding(DS.Space.s16) }
        }
        if !rs.status.isEmpty { note(rs.status) }
    }

    /// Settings › Repositories › Config: what the repo checks in (.greenlight/config.json over .greenlight.json), key by
    /// key, beside where each value comes from; an override is yours alone ($GREENLIGHT_HOME/repos/), never the repo's.
    @ViewBuilder var repoConfig: some View {
        if !rs.cfgError.isEmpty {
            banner("alert", rs.cfgError, failed: true).background(UITestTag(id: "configRefused"))
            if !rs.cfgStatus.isEmpty { note(rs.cfgStatus) }
        } else {
            let files = rs.cfgFiles.isEmpty ? "No .greenlight/config.json in \(rs.repo) yet: every value is Greenlight's or yours." : "From \(rs.cfgFiles.reversed().joined(separator: " over ")) in the main checkout."
            banner("file-text", "\(files) Your settings win: an override is yours only, in \(greenlightHome)/repos/ on \(hostLabel). Prompts, lifecycle and Auto-run from the repo apply once you approve its playbook.")
            if !rs.cfgWarnings.isEmpty { banner("alert", "Not used: " + rs.cfgWarnings.prefix(6).joined(separator: "; ") + (rs.cfgWarnings.count > 6 ? "; …" : "")) }
            if !rs.status.isEmpty { note(rs.status) }
            box {
                ForEach(rs.cfgKeys) { k in cfgRow(k) }
                if rs.cfgKeys.isEmpty { note(rs.busy ? "Loading…" : "Nothing from \(hostLabel).").padding(DS.Space.s16) }
            }
        }
    }

    static let cfgSources = ["built-in": "Greenlight's default", "repo": "from the repo",
                             "global": "yours, all repos", "lifecycle": "the lifecycle", "you (lifecycle)": "your lifecycle", "you": "yours", "unset": "not set"]

    func cfgHint(_ k: RepoConfigKey) -> String {
        var parts = [Self.cfgSources[k.source] ?? k.source]
        if let r = k.repo, k.source != "repo" { parts.append("repo: \(r.isEmpty ? "none" : Self.short(r))") }
        if k.managed.isEmpty && k.editable != k.value { parts.append("in use: \(Self.short(k.value))") }  // the field holds only your part of it
        if k.held { parts.append("waiting on your approval (trust.py)") }
        if !k.managed.isEmpty { parts.append("change it in \(k.managed)") }
        return parts.joined(separator: " · ")
    }
    static func short(_ s: String) -> String { s.count > 60 ? String(s.prefix(57)) + "…" : s }

    @ViewBuilder func cfgRow(_ k: RepoConfigKey) -> some View {
        let field = k.managed.isEmpty && k.kind != "bool" && k.kind != "enum"
        row(k.key, cfgHint(k)) {
            // A field and its buttons share one fixed width: `row` picks its layout by width, so a Save that widened the row
            // mid-word would flip it to the stacked one, a new field without the keyboard or the text.
            HStack(spacing: DS.Space.s8) {
                if !k.managed.isEmpty {
                    Text(Self.short(k.value.isEmpty ? "—" : k.value)).font(sys(size: DS.TypeRole.label.size, design: .monospaced)).foregroundColor(sub)
                } else { cfgControl(k) }
                if k.yours != nil && k.managed.isEmpty {
                    Button("Reset") { rs.setConfig(k.key, nil) }.buttonStyle(.link).font(sys(size: DS.TypeRole.label.size)).disabled(rs.busy)
                        .help(k.repo == nil ? "Drop your override" : "Use the repo's value")
                }
            }.frame(width: field ? 260 : nil)
        }
    }

    @ViewBuilder func cfgControl(_ k: RepoConfigKey) -> some View {
        switch k.kind {
        case "bool":
            Toggle(k.key, isOn: Binding(get: { k.value == "true" }, set: { rs.setConfig(k.key, $0 ? "true" : "false") })).labelsHidden().toggleStyle(.switch).disabled(rs.busy)
        case "enum":
            Picker(k.key, selection: Binding(get: { k.value }, set: { rs.setConfig(k.key, $0, raw: true) })) {
                ForEach(k.choices, id: \.self) { Text($0).tag($0) }
            }.labelsHidden().fixedSize().disabled(rs.busy)
        default:
            let draft = Binding(get: { rs.cfgDraft[k.key] ?? k.editable }, set: { rs.cfgDraft[k.key] = $0 })
            TextField(k.kind == "json" ? "JSON" : "not set", text: draft).textFieldStyle(DSField())
                .font(sys(size: DS.TypeRole.label.size, design: .monospaced))
                .onSubmit { if !rs.busy { rs.setConfig(k.key, draft.wrappedValue, raw: k.kind == "text") } }
                .accessibilityLabel(k.key)
            if let d = rs.cfgDraft[k.key], d != k.editable {
                Button("Save") { rs.setConfig(k.key, d, raw: k.kind == "text") }.disabled(rs.busy)
            }
        }
    }

    @ViewBuilder var prompts: some View {
        let kindName = RulesStore.kinds.first { $0.0 == rs.kind }?.1 ?? ""
        let kindBind = Binding(get: { rs.kind }, set: { rs.pickKind($0) })
        let ownBind = Binding(get: { rs.reviewOwn }, set: { rs.reviewOwn = $0; if $0 && rs.review.isEmpty { rs.review = "{default}\n\n" } })
        let ownPicker = Picker("Prompt", selection: ownBind) {
            Text("Your own").tag(true); Text("Default").tag(false)
        }.pickerStyle(.segmented).labelsHidden().fixedSize().disabled(!rs.promptLoaded)
        box {
            // Segmented tabs when wide; pop-up beside the own/default toggle (or stacked) at Repositories' 820pt minimum (#372)
            ViewThatFits(in: .horizontal) {
                HStack(spacing: DS.Space.s12) {
                    Picker("Button", selection: kindBind) { ForEach(RulesStore.kinds, id: \.0) { Text($0.1).tag($0.0) } }
                        .pickerStyle(.segmented).labelsHidden().fixedSize()
                    Spacer(minLength: DS.Space.s8)
                    ownPicker
                }
                HStack(spacing: DS.Space.s8) {
                    Picker("Button", selection: kindBind) { ForEach(RulesStore.kinds, id: \.0) { Text($0.1).tag($0.0) } }
                        .labelsHidden().fixedSize()
                    Spacer(minLength: DS.Space.s8)
                    ownPicker
                }
                VStack(alignment: .leading, spacing: DS.Space.s8) {
                    Picker("Button", selection: kindBind) { ForEach(RulesStore.kinds, id: \.0) { Text($0.1).tag($0.0) } }
                        .labelsHidden().fixedSize()
                    ownPicker
                }.frame(maxWidth: .infinity, alignment: .leading)
            }.padding(.horizontal, DS.Space.s12).padding(.vertical, 10)
            VStack(alignment: .leading, spacing: DS.Space.s8) {
                let promptStem = rs.repo.replacingOccurrences(of: "/", with: "__")
                note("What the \(kindName) button hands its agent. Private to you: \(greenlightHome)/prompts/\(promptStem)/\(rs.kind).md on \(hostLabel), never in the repo. Fills in \(rs.reviewVars.joined(separator: " ")); {default} pulls in the default.")
                if rs.reviewOwn { editor($rs.review, "\(kindName) prompt for \(rs.repo)", height: 240) }
                else {
                    if !rs.reviewInheritedFrom.isEmpty {
                        note("Currently using the inherited prompt from \(rs.reviewInheritedFrom). Switch to Your own to override only \(rs.repo).")
                    }
                    let shownPrompt = rs.reviewInheritedFrom.isEmpty ? rs.reviewDefault : rs.reviewInheritedText
                    ScrollView { Text(shownPrompt).font(sys(size: DS.TypeRole.label.size, design: .monospaced)).foregroundColor(sub).textSelection(.enabled).frame(maxWidth: .infinity, alignment: .leading) }
                        .padding(DS.Space.s8).frame(height: 240).background(RoundedRectangle(cornerRadius: DS.Radius.sm).fill(surface)).overlay(RoundedRectangle(cornerRadius: DS.Radius.sm).stroke(edge))
                }
            }.padding(DS.Space.s12).overlay(alignment: .top) { Rectangle().fill(line).frame(height: 1) }
            let inheritedEffortSuffix = rs.promptInheritedEffort.isEmpty ? "" : " (\(rs.promptInheritedEffort))"
            let agentHint = rs.promptModel.isEmpty && !rs.promptInheritedAgentFrom.isEmpty
                ? "Currently using \(rs.promptInheritedModel)\(inheritedEffortSuffix) inherited from \(rs.promptInheritedAgentFrom). Choose overrides only \(rs.repo)."
                : "Who runs the \(kindName) button, and on which model. Default: the agent Greenlight picks, on its own model."
            row("Agent", agentHint) {
                Picker("Agent", selection: Binding(get: { !rs.promptModel.isEmpty }, set: { on in
                    if on { rs.promptModel = c.model.isEmpty ? models[0].1 : c.model; rs.promptEffort = c.effort } else { rs.promptModel = ""; rs.promptEffort = "" }
                })) { Text("Choose").tag(true); Text("Default").tag(false) }.pickerStyle(.segmented).labelsHidden().fixedSize().disabled(!rs.promptLoaded)
            }
            if !rs.promptModel.isEmpty {
                ruled(ModelSelector(c: c, title: "\(kindName) model", hint: "Any harness: Claude Code, Codex, Antigravity, OpenCode, Pi or Gemini CLI. Save prompt keeps your choice.", model: $rs.promptModel, effort: $rs.promptEffort, tier: .capable)
                    .id(rs.repo))  // the same prompt in another repository is another setting: its picker closes
            }
        }
        saveRow("Save prompt", ready: rs.promptLoaded, rs.saveReview)
    }

    @ViewBuilder var instructions: some View {
        note("These instructions apply to chat and every run. Set repository-specific rules in Repositories › Rules.")
        if !rs.instructionsError.isEmpty {
            banner("alert", "Couldn't load your instructions: \(rs.instructionsError)", failed: true) { Button("Retry", action: rs.loadInstructions).disabled(rs.busy) }
        }
        editor($rs.instructions, "Instructions for Greenlight", height: 380, placeholder: rs.instructionsLoaded ? "Reply in short sentences.\nNever push to main without asking." : "")
            .disabled(!rs.instructionsLoaded)
        saveRow("Save instructions", ready: rs.instructionsLoaded, rs.saveInstructions) { note("Instructions.md on \(hostLabel)") }
        box("Always allowed in the chat", aside: "On \(hostLabel)") {
            if rs.chatAllow.isEmpty {
                note("None yet. When the chat asks to run a command, Always allow keeps it here, so it runs without asking again.").padding(DS.Space.s12)
            }
            ForEach(rs.chatAllow, id: \.self) { r in
                row(r.hasPrefix("Bash(") && r.hasSuffix(":*)") ? String(r.dropFirst(5).dropLast(3)) + " …" : r, "Runs without asking") {
                    Button("Remove", role: .destructive) { rs.removeChatAllow(r) }.disabled(rs.busy).accessibilityLabel("Remove \(r)")
                }
            }
        }
    }

    /// Settings → Import (#195): another ADE's repos and goals into Greenlight's own engine. Read-only on the other side,
    /// a goal you have is never overwritten, and it can run again any time.
    @ViewBuilder var importPane: some View {
        note("Bring in repositories and workspace goals. The original app and your existing goals stay unchanged.")
            .onAppear { rs.importDetect() }
        box("From", aside: "On \(hostLabel)") {
            ForEach(RulesStore.importSources, id: \.0) { s in
                let found = rs.importFound[s.0] == true
                toggleRow(s.1, found ? "Found" : "Not found", Binding(get: { rs.importOn.contains(s.0) },
                                                                    set: { on in if on { rs.importOn.insert(s.0) } else { rs.importOn.remove(s.0) }; rs.importTouched = true; rs.importPlan = nil }))
                    .disabled(!found)
            }
            row("Folders", "Git repos up to three levels down, for an app that keeps plain checkouts (Rex, a terminal). Comma-separated full paths.") {
                TextField("~/code", text: $rs.importPaths).textFieldStyle(.roundedBorder).font(sys(size: DS.TypeRole.label.size, design: .monospaced))
                    .frame(width: 240).onChange(of: rs.importPaths) { rs.importPlan = nil }.accessibilityLabel("Folders to scan")
            }
        }
        HStack(spacing: DS.Space.s8) {
            Button("Preview") { rs.importRun(apply: false) }.disabled(rs.busy)
            Button("Import") { rs.importRun(apply: true) }.buttonStyle(.borderedProminent).disabled(rs.busy || rs.importPlan == nil)
            if rs.busy { ProgressView().controlSize(.small) }
            Spacer(minLength: 0)
        }
        if let p = rs.importPlan {
            let repos = (p["repos"] as? [String]) ?? [], goals = (p["goals"] as? [String: Any]) ?? [:], kept = (p["kept"] as? [String: Any]) ?? [:]
            box("What it adds") {
                row("Repositories", repos.isEmpty ? "None new" : repos.prefix(4).map(tildePath).joined(separator: "\n") + (repos.count > 4 ? "\n…and \(repos.count - 4) more" : "")) {
                    Text("\(repos.count)").font(ds(DS.TypeRole.body).monospacedDigit()).foregroundColor(fg)
                }
                row("Goals", kept.isEmpty ? "For workspaces with none yet" : "\(kept.count) you already have stay as they are") {
                    Text("\(goals.count)").font(ds(DS.TypeRole.body).monospacedDigit()).foregroundColor(fg)
                }
            }
            let errs = ((p["sources"] as? [String: Any]) ?? [:]).compactMap { k, v in ((v as? [String: Any])?["error"] as? String).map { (k, $0) } }
            // an app: "RuntimeError: t3 server not running" → the why, not the class; folders: each one's own reason, whole
            let apps = errs.filter { $0.0 != "folder" }.map { k, e in "\(k) (\(e.split(separator: ":", maxSplits: 1).last.map { $0.trimmingCharacters(in: .whitespaces) } ?? e))" }.sorted()
            if !apps.isEmpty { note("Couldn't read " + apps.joined(separator: ", ") + ". The rest still imports.") }
            if let f = errs.first(where: { $0.0 == "folder" }) { note((f.1.contains("; ") ? "Skipped folders: " : "Skipped a folder: ") + f.1 + ".") }
            if let skipped = RulesStore.skippedRepoNamesNote(p) { note(skipped) }
        }
        if !rs.importDone.isEmpty { note(rs.importDone) }
        if !rs.status.isEmpty { note(rs.status) }
    }
    func tildePath(_ p: String) -> String { let h = NSHomeDirectory(); return p.hasPrefix(h + "/") ? "~" + p.dropFirst(h.count) : p }

    @ViewBuilder var memory: some View {
        split("Memory", "Greenlight reads these notes before every run.",
              add: ("New note", rs.newNote),
              empty: rs.notesLoaded && rs.notes.isEmpty && rs.note.isEmpty && rs.noteText.isEmpty && !rs.busy ? ("bookmark", "No notes yet", "A note is one thing Greenlight has learned. It reads them before every run.") : nil) {
            ForEach(rs.notes, id: \.name) { n in
                listItem(n.name, n.text.split(separator: "\n").first { $0.hasPrefix("description:") }.map { $0.dropFirst(12).trimmingCharacters(in: .whitespaces) } ?? "",
                         on: !rs.noteNew && rs.note == n.name) { rs.openNote(n) }
            }
            if rs.notes.isEmpty && rs.busy { note("Loading…").padding(DS.Space.s12) }
        } detail: {
            let existing = !rs.noteNew && rs.notes.contains { $0.name == rs.note }
            if !rs.notesError.isEmpty {
                banner("alert", "Couldn't load your notes: \(rs.notesError)", failed: true) { Button("Retry", action: rs.loadNotes).disabled(rs.busy) }
            }
            if rs.note.isEmpty && rs.noteText.isEmpty {
                emptyDetail("bookmark", "No note selected", "Pick one from the list, or start a new one under it.")
            } else {
            if existing { Text(rs.note + ".md").font(ds(DS.TypeRole.titleSm)).foregroundColor(fg) }
            else { TextField("my-decision", text: $rs.note).textFieldStyle(DSField()).frame(width: 260).accessibilityLabel("New note name") }
            if rs.noteTaken { note("A note named \(rs.note) already exists. Pick another name, or open that one from the list.") }
            editor($rs.noteText, "Note text", height: 340, title: "Note", aside: "Keep the frontmatter: it's the index line.")
            saveRow("Save note", ready: !rs.noteTaken && (rs.notesLoaded || !rs.noteNew), rs.saveNote) {
                Button("Delete note", role: .destructive, action: rs.deleteNote).disabled(rs.busy || !existing)
            }.disabled(rs.note.isEmpty)
            note("Notes live in greenlight's memory folder on \(hostLabel). A note deleted here can come back from this Mac's copy on the next sync.sh.")
            }
        }
    }
}

import AppKit
import Carbon
import Foundation
import Security
import SwiftUI
import WebKit

// MARK: core, config, inbox, and keychain unit tests

/// Unit tests for Chief's morning brief and end-of-day handoff (#645).
func runBriefUnitTests(check: (String, Bool) -> Void) {
    // 1. roundBriefKind classification across schedules and away hours (including start == end inactive away hours)
    let defaultAway = AwayHours(enabled: true, startMinutes: 180, endMinutes: 480, interruptKinds: [])  // 03:00-08:00
    let nineToFiveAway = AwayHours(enabled: true, startMinutes: 22 * 60, endMinutes: 7 * 60, interruptKinds: [])  // 22:00-07:00
    let noAway = AwayHours(enabled: false, startMinutes: 180, endMinutes: 480, interruptKinds: [])
    let equalAway = AwayHours(enabled: true, startMinutes: 12 * 60, endMinutes: 12 * 60, interruptKinds: [])
    check("brief: roundBriefKind picks first day round as morning and last day round as handoff, skipping mid-day and away slots",
          Core.roundBriefKind(slotLabel: "08:30", roundTimes: Core.defaultRoundTimes, away: defaultAway) == "morning"
          && Core.roundBriefKind(slotLabel: "12:30", roundTimes: Core.defaultRoundTimes, away: defaultAway) == nil
          && Core.roundBriefKind(slotLabel: "16:30", roundTimes: Core.defaultRoundTimes, away: defaultAway) == nil
          && Core.roundBriefKind(slotLabel: "00:30", roundTimes: Core.defaultRoundTimes, away: defaultAway) == "handoff"
          && Core.roundBriefKind(slotLabel: "08:30", roundTimes: ["08:30", "12:30", "17:30", "01:00"], away: nineToFiveAway) == "morning"
          && Core.roundBriefKind(slotLabel: "17:30", roundTimes: ["08:30", "12:30", "17:30", "01:00"], away: nineToFiveAway) == "handoff"
          && Core.roundBriefKind(slotLabel: "01:00", roundTimes: ["08:30", "12:30", "17:30", "01:00"], away: nineToFiveAway) == nil
          && Core.roundBriefKind(slotLabel: "04:00", roundTimes: ["04:00"], away: defaultAway) == nil
          && Core.roundBriefKind(slotLabel: "09:00", roundTimes: ["09:00"], away: defaultAway) == "morning"
          && Core.roundBriefKind(slotLabel: "06:00", roundTimes: ["06:00", "12:00", "18:00"], away: noAway) == "morning"
          && Core.roundBriefKind(slotLabel: "18:00", roundTimes: ["06:00", "12:00", "18:00"], away: noAway) == "handoff"
          && Core.roundBriefKind(slotLabel: "08:30", roundTimes: ["08:30", "17:00"], away: equalAway) == "morning"
          && Core.roundBriefKind(slotLabel: "17:00", roundTimes: ["08:30", "17:00"], away: equalAway) == "handoff")

    // Greenlight on a server, this Mac beside it: both hosts' work is in the one brief
    func half(_ who: String, empty: Bool = false) -> BriefPayload {
        BriefPayload(kind: "morning", headline: "\(who) head", markdown: "**Morning brief**\n\n### Overnight\n- \(who)", spoken: "\(who) said.", empty: empty)
    }
    let both = Core.mergeBriefs(server: half("srv"), mac: half("mac"))
    let macOnly = Core.mergeBriefs(server: half("srv", empty: true), mac: half("mac"))
    check("brief: this Mac's own workspaces join the server's brief, and a quiet or failed Mac leaves it as it was",
          both?.headline == "srv head; on this Mac: mac head"
          && both?.markdown == "**Morning brief**\n\n### Overnight\n- srv\n\n## On this Mac\n\n### Overnight\n- mac"
          && both?.spoken == "srv said. On this Mac: mac said." && both?.empty == false
          && macOnly?.headline == "mac head" && macOnly?.empty == false
          && Core.mergeBriefs(server: half("srv"), mac: half("mac", empty: true)) == half("srv")
          && Core.mergeBriefs(server: half("srv"), mac: nil) == half("srv")
          && Core.mergeBriefs(server: nil, mac: half("mac")) == nil)

    // 2. checkBrief fires morning brief even in empty state (n=0, settled=0), posts in chat with no notification, zero budget spent
    let c = Core(session: 0)
    defer { try? FileManager.default.removeItem(at: c.questionsURL); try? FileManager.default.removeItem(at: c.transcriptFile) }
    var cal = Calendar(identifier: .gregorian)
    cal.timeZone = TimeZone(secondsFromGMT: 0)!
    func utc(_ y: Int, _ m: Int, _ d: Int, _ h: Int, _ min: Int) -> Date {
        cal.date(from: DateComponents(year: y, month: m, day: d, hour: h, minute: min, second: 0))!
    }
    c.awayCalendar = cal
    c.awayHoursEnabled = true; c.awayStartMinutes = 180; c.awayEndMinutes = 480
    c.roundTimes = Core.defaultRoundTimes
    c.briefsEnabled = true; c.speakBriefs = false
    c.lastBriefSlot = ""; c.deskReady = true; c.questions = []; c.pucks = []; c.msgs = []; c.missed = 0
    c.popoverShown = { false }
    c.bannerBudget = 0; c.resetBannerBudget()

    var runnerCalls: [(String, String, String?)] = []
    c.briefRunner = { kind, slot, awayUntil, done in
        runnerCalls.append((kind, slot, awayUntil))
        if kind == "morning" {
            done(BriefPayload(kind: "morning", headline: "Nothing needs you; 4 merged overnight",
                              markdown: "**Morning brief** — Nothing needs you; 4 merged overnight.",
                              spoken: "Good morning. Nothing needs you; 4 merged overnight.", empty: true))
        } else {
            done(BriefPayload(kind: "handoff", headline: "2 running overnight · 1 held for the morning",
                              markdown: "**End-of-day handoff**\n\n### Running overnight\n- ws-1",
                              spoken: "End of day handoff. Two running overnight.", empty: false))
        }
    }

    let tMorning = utc(2026, 12, 16, 8, 30)
    c.awayClock = { tMorning }
    let firedMorning = c.checkBrief(now: tMorning, calendar: cal)
    let repeatMorning = c.checkBrief(now: utc(2026, 12, 16, 8, 35), calendar: cal)
    check("quiet: the morning brief posts no banner", firedMorning == "morning" && c.lastBanner == nil)
    // One an app from before silent news posted can still sit in Notification Center: it keeps its kind and text, opens the chat, costs no budget
    c.notify(title: "\(c.name): Morning brief", body: "Nothing needs you; 4 merged overnight", subtitle: nil, reply: false,
             id: "brief:2026-12-16 08:30", delivery: "banner", pingKind: "morning-brief", now: tMorning, calendar: cal, openChat: true)
    let morningBanner = c.lastBanner
    let morningChatOk = c.msgs.last?.text == "**Morning brief** — Nothing needs you; 4 merged overnight." && c.missed == 1
    check("brief: morning brief fires at first round even when empty, appends to chat, deduplicates; an older one's openChat banner keeps its kind and text, spends no budget",
          firedMorning == "morning" && repeatMorning == nil && runnerCalls.count == 1
          && morningChatOk
          && morningBanner?["pingKind"] as? String == "morning-brief"
          && morningBanner?["text"] as? String == "Nothing needs you; 4 merged overnight"
          && morningBanner?["openChat"] as? Bool == true
          && c.bannerBudgetUsed(on: tMorning, calendar: cal) == 0)

    // Mid-day round fires neither brief nor handoff
    c.lastBanner = nil
    let tNoon = utc(2026, 12, 16, 12, 30)
    c.awayClock = { tNoon }
    let noonBrief = c.checkBrief(now: tNoon, calendar: cal)
    check("brief: mid-day round dispatches no brief", noonBrief == nil && c.lastBanner == nil)

    // Last day round (00:30) fires handoff with awayUntil = "08:00"
    let tEod = utc(2026, 12, 17, 0, 30)
    c.awayClock = { tEod }
    let firedEod = c.checkBrief(now: tEod, calendar: cal)
    check("quiet: the end-of-day handoff counts as missed and posts no banner", firedEod == "handoff" && c.missed == 2 && c.lastBanner == nil)
    c.notify(title: "\(c.name): End-of-day handoff", body: "2 running overnight · 1 held for the morning", subtitle: nil, reply: false,
             id: "brief:2026-12-17 00:30", delivery: "banner", pingKind: "eod-handoff", now: tEod, calendar: cal, openChat: true)
    let eodBanner = c.lastBanner
    check("brief: EOD handoff fires at last day round with awayUntil, appends to chat; an older one's eod-handoff banner opens it",
          firedEod == "handoff" && runnerCalls.last?.2 == "08:00"
          && c.msgs.last?.text.contains("**End-of-day handoff**") == true
          && eodBanner?["pingKind"] as? String == "eod-handoff"
          && eodBanner?["openChat"] as? Bool == true)

    // 3. briefsEnabled = false and secondary windows suppress briefs; transient failure retries after backoff
    c.awayClock = { tMorning }
    c.briefsEnabled = false; c.lastBriefSlot = ""; c.lastBanner = nil
    let disabledBrief = c.checkBrief(now: tMorning, calendar: cal)
    c.briefsEnabled = true
    let secondary = Core(session: 1)
    defer { try? FileManager.default.removeItem(at: secondary.questionsURL); try? FileManager.default.removeItem(at: secondary.transcriptFile) }
    secondary.deskReady = true; secondary.roundTimes = Core.defaultRoundTimes; secondary.lastBriefSlot = ""
    let secondaryBrief = secondary.checkBrief(now: tMorning, calendar: cal)
    var failOnce = true
    c.briefRunner = { _, _, _, done in
        if failOnce { failOnce = false; done(nil); return }
        done(BriefPayload(kind: "morning", headline: "Recovered brief", markdown: "**Morning brief** recovered", spoken: "Recovered.", empty: false))
    }
    let firstTry = c.checkBrief(now: tMorning, calendar: cal)
    let duringBackoff = c.checkBrief(now: tMorning.addingTimeInterval(15), calendar: cal)
    let afterBackoff = c.checkBrief(now: tMorning.addingTimeInterval(65), calendar: cal)
    check("brief: briefsEnabled=false and secondary windows skip; transient failure backs off 60s then succeeds",
          disabledBrief == nil && secondaryBrief == nil
          && firstTry == "morning" && duringBackoff == nil && afterBackoff == "morning"
          && c.msgs.last?.text == "**Morning brief** recovered")

    // 4. Voice stage: spoken only when voice.on AND speakBriefs == true (and not quiet), resets chiefDrew for next watch/check-in
    let sample = BriefPayload(kind: "morning", headline: "Nothing needs you; 4 merged overnight",
                              markdown: "**Morning brief** — Nothing needs you; 4 merged overnight.",
                              spoken: "Good morning. Nothing needs you; four merged overnight.", empty: true)
    c.voice.on = true; c.voice.hush(); c.voice.lastSpoken = ""  // a reply you cut off earlier doesn't silence the brief
    c.speakBriefs = false
    c.deliverBrief(sample, now: tMorning, calendar: cal)
    let silentWhenSettingOff = c.voice.lastSpoken.isEmpty
    c.speakBriefs = true
    c.deliverBrief(sample, now: tMorning, calendar: cal)
    let spokeWhenSettingOn = c.voice.lastSpoken.contains("four merged overnight")
    let headlineLeads = c.voice.stageQueued?.contains(#""lead":"Nothing needs you; 4 merged overnight""#) == true  // no banner carries it now
    let chiefDrewReset = !c.voice.chiefDrew  // next watch/checkIn turn must still draw on stage
    // While voice holds the floor (queued speech from above), a second brief does not cut in
    c.voice.lastSpoken = ""
    c.deliverBrief(sample, now: tMorning, calendar: cal)
    let silentWhenHoldingFloor = c.voice.lastSpoken.isEmpty
    c.voice.hush()  // release floor so Quiet is tested on its own
    c.voice.lastSpoken = ""
    ud.set(true, forKey: "quiet")
    c.deliverBrief(sample, now: tMorning, calendar: cal)
    let silentWhenQuiet = c.voice.lastSpoken.isEmpty
    ud.set(false, forKey: "quiet")
    c.voice.on = false; c.voice.lastSpoken = ""
    c.deliverBrief(sample, now: tMorning, calendar: cal)
    let silentWhenVoiceOff = c.voice.lastSpoken.isEmpty
    c.speakBriefs = false
    check("brief voice: speaks on voice stage only when voice is on, speakBriefs enabled, idle, and not quiet; resets chiefDrew",
          silentWhenSettingOff && spokeWhenSettingOn && chiefDrewReset && silentWhenHoldingFloor && silentWhenQuiet && silentWhenVoiceOff)
    check("brief voice: the brief's headline leads the voice stage", headlineLeads)
    // The whole way from a due slot: the runner's own headline (nowhere else in its text) reaches the stage, for both briefs
    func scheduledLead(_ kind: String, at now: Date, headline: String) -> Bool {
        c.resetBriefRuntimeState(); c.awayClock = { now }; c.lastBanner = nil
        c.voice.on = true; c.voice.hush(); c.speakBriefs = true
        c.briefRunner = { k, _, _, done in
            done(BriefPayload(kind: k, headline: headline, markdown: "**Scheduled brief** text", spoken: "Scheduled.", empty: false))
        }
        let fired = c.checkBrief(now: now, calendar: cal)
        let lead = c.voice.stageQueued?.contains("\"lead\":\"\(headline)\"") == true
        c.voice.hush(); c.voice.on = false; c.voice.lastSpoken = ""; c.speakBriefs = false
        return fired == kind && lead && c.lastBanner == nil
    }
    let morningLead = scheduledLead("morning", at: tMorning, headline: "3 merged and 1 held")
    let handoffLead = scheduledLead("handoff", at: tEod, headline: "5 running tonight")
    c.awayClock = { tMorning }
    check("brief voice: a scheduled brief's own headline leads the voice stage, morning and end of day, with no banner", morningLead && handoffLead)

    // 4b. Stale completion & mid-flight briefsEnabled=false guard; launch catch-up survives transient failure
    c.resetBriefRuntimeState()
    var pendingDone: ((BriefPayload?) -> Void)?
    c.briefRunner = { _, _, _, done in pendingDone = done }
    let startedStale = c.checkBrief(now: tMorning, calendar: cal)
    c.briefsEnabled = false
    pendingDone?(sample)  // toggled off while in-flight -> must NOT deliver or stamp lastBriefSlot
    let droppedWhenDisabled = c.lastBriefSlot == ""
    c.briefsEnabled = true; c.resetBriefRuntimeState()
    var abaCallbacks: [(BriefPayload?) -> Void] = []
    c.briefRunner = { _, _, _, done in abaCallbacks.append(done) }
    c.awayClock = { tMorning }
    _ = c.checkBrief(now: tMorning, calendar: cal)  // request #1 for 08:30
    c.resetBriefRuntimeState()  // supersedes #1
    let startedSecond = c.checkBrief(now: tMorning, calendar: cal)  // request #2 for the SAME 08:30 slot (ABA)
    let msgsBeforeStale = c.msgs.count
    let stalePayload = BriefPayload(kind: "morning", headline: "Stale #1", markdown: "**Morning brief** STALE #1", spoken: "Stale.", empty: false)
    let freshPayload = BriefPayload(kind: "morning", headline: "Fresh #2", markdown: "**Morning brief** FRESH #2", spoken: "Fresh.", empty: false)
    abaCallbacks[0](nil)  // stale failure from #1 must not clear in-flight or poison #2
    abaCallbacks[0](stalePayload)  // stale success from #1 must not deliver or stamp lastBriefSlot
    let staleIgnored = c.msgs.count == msgsBeforeStale && c.lastBriefSlot == ""
    abaCallbacks[1](freshPayload)  // #2 must still deliver cleanly
    let secondDelivered = c.msgs.last?.text == "**Morning brief** FRESH #2" && c.lastBriefSlot == "2026-12-16 08:30"

    // Completion-time away check (doneAt): starts at 02:59 (outside away 03:00-08:00), finishes at 03:02 (inside away) -> voice stays silent & banner held
    c.roundTimes = ["02:50", "17:00"]; c.resetBriefRuntimeState()
    c.voice.on = true; c.voice.hush(); c.voice.lastSpoken = ""
    c.speakBriefs = true; c.lastBanner = nil
    var awayCrossingDone: ((BriefPayload?) -> Void)?
    c.briefRunner = { _, _, _, done in awayCrossingDone = done }
    let tPreAway = utc(2026, 12, 16, 2, 59)
    c.awayClock = { tPreAway }
    let startedPreAway = c.checkBrief(now: tPreAway, calendar: cal)
    c.awayClock = { utc(2026, 12, 16, 3, 2) }  // away hours began while brief.py was running
    let handoffPayload = BriefPayload(kind: "handoff", headline: "1 running overnight",
                                      markdown: "**End-of-day handoff** crossing away",
                                      spoken: "End of day handoff crossing into away hours.", empty: false)
    awayCrossingDone?(handoffPayload)
    let doneAtSuppressedVoice = startedPreAway == "handoff" && c.lastBriefSlot == "2026-12-16 02:50"
        && c.msgs.last?.text == "**End-of-day handoff** crossing away"
        && c.lastBanner == nil && c.voice.lastSpoken.isEmpty
    c.voice.on = false; c.speakBriefs = false
    c.awayClock = { utc(2026, 12, 16, 8, 5) }; _ = c.flushAwayHeld(); c.lastBanner = nil  // drain held banner from above

    c.roundTimes = Core.defaultRoundTimes  // saved schedule for launchCore to read at init (keeping briefCaughtUp = false)
    let launchCore = Core(session: 0)
    defer { try? FileManager.default.removeItem(at: launchCore.questionsURL); try? FileManager.default.removeItem(at: launchCore.transcriptFile) }
    launchCore.awayCalendar = cal; launchCore.awayHoursEnabled = true; launchCore.awayStartMinutes = 180; launchCore.awayEndMinutes = 480
    launchCore.briefsEnabled = true; launchCore.lastBriefSlot = ""
    launchCore.deskSince = utc(2026, 12, 16, 8, 59); launchCore.deskReady = true
    var launchFailOnce = true
    launchCore.briefRunner = { _, _, _, done in
        if launchFailOnce { launchFailOnce = false; done(nil); return }
        done(sample)
    }
    let tLaunch1 = utc(2026, 12, 16, 9, 1)  // past 08:30+30m, eligible via launchWindow
    launchCore.awayClock = { tLaunch1 }
    let launchTry1 = launchCore.checkBrief(now: tLaunch1, calendar: cal)
    let tLaunch2 = tLaunch1.addingTimeInterval(65)
    launchCore.awayClock = { tLaunch2 }
    let launchTry2 = launchCore.checkBrief(now: tLaunch2, calendar: cal)
    check("brief races: drops disabled/ABA-stale completions, suppresses voice on doneAt away crossing, preserves launch catch-up",
          startedStale == "morning" && droppedWhenDisabled && startedSecond == "morning" && staleIgnored && secondDelivered
          && doneAtSuppressedVoice && launchTry1 == "morning" && launchTry2 == "morning" && launchCore.lastBriefSlot == "2026-12-16 08:30")

    // 5. HeldBanner preserves openChat across away hours hold & replay
    let tAway = utc(2026, 12, 16, 4, 0)
    c.awayClock = { tAway }; c.lastBanner = nil
    c.notify(title: "Greenlight: Morning brief", body: "Held brief", subtitle: nil, reply: false, id: "brief:held",
             delivery: "banner", pingKind: "morning-brief", now: tAway, calendar: cal, openChat: true)
    let heldDuringAway = c.lastBanner == nil
    c.awayClock = { utc(2026, 12, 16, 8, 5) }
    let flushed = c.flushAwayHeld()
    check("brief away: HeldBanner preserves openChat across away-hours replay",
          heldDuringAway && flushed == 1 && c.lastBanner?["openChat"] as? Bool == true && c.lastBanner?["pingKind"] as? String == "morning-brief")

    // 6. Settings search finds both Autonomy (Morning brief & handoff) and Chat & voice (Speak daily briefs)
    check("brief settings: search matches Autonomy and Chat & voice",
          SettingsView.matches(SettingsView.gl, query: "morning").contains { $0.0 == "Autonomy" }
          && SettingsView.matches(SettingsView.gl, query: "handoff").contains { $0.0 == "Autonomy" }
          && SettingsView.matches(SettingsView.mac, query: "briefs").contains { $0.0 == "Chat & voice" })

    // 7. MDText parses ATX headings (#..######) cleanly for briefs and general chat markdown without leaking literal hashes
    let briefMD = """
    **Morning brief**

    ### Overnight
    1 merged, 1 moved.
    - Merged: acme/api#101 — Fix auth retry

    ### Waiting on you
    1. **acme/api#99** — Merge #99 to main now?
    2. **ws-ci** — Pause dispatches?
    """
    let briefBlocks = MDText.parseBlocks(briefMD)
    let briefHeadings = briefBlocks.filter { $0.heading > 0 }
    let edgeMD = """
    # Title
    ## Section ###
    ### C#
    ###### Deep #1
    ### Status 🟢\r
    #123 is an issue ref
    ####### seven hashes
        # indented code
    ###\u{20}\u{20}\u{20}
    ### ###
    ```python
    # comment inside fence
    ```
    """
    let edgeBlocks = MDText.parseBlocks(edgeMD)
    let edgeHeadings = edgeBlocks.filter { $0.heading > 0 }
    let edgeParas = edgeBlocks.filter { $0.heading == 0 && $0.mark == nil }.map(\.text).joined(separator: "\n")
    check("brief markdown: MDText parses ATX headings (#..######), strips closing hashes, preserves non-headings and fenced code",
          briefHeadings.map(\.heading) == [3, 3]
          && briefHeadings.map(\.text) == ["Overnight", "Waiting on you"]
          && briefBlocks.allSatisfy { !$0.text.hasPrefix("### ") }
          && briefBlocks.first(where: { $0.mark == "1." })?.gap == true
          && briefBlocks.first(where: { $0.mark == "2." })?.gap == false
          && edgeHeadings.map(\.heading) == [1, 2, 3, 6, 3]
          && edgeHeadings.map(\.text) == ["Title", "Section", "C#", "Deep #1", "Status 🟢"]
          && edgeParas.contains("#123 is an issue ref")
          && edgeParas.contains("####### seven hashes")
          && edgeParas.contains("# indented code")
          && edgeParas.contains("# comment inside fence"))
}


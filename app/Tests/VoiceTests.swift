import AppKit
import AVFoundation
import CoreAudio
import Foundation
import Network
import Speech
import SwiftUI

// MARK: voice & GPT-Live unit tests

/// Deterministic offline voice, audio, WebSocket, and GPT-Live protocol tests.
func runVoiceOfflineUnitTests(check: (String, Bool) -> Void) {
    runTranscriptTests(check: check)
    check("voice: the trail names a stage draw and its card kind by token, a made-up kind as other (issue 208)",
          stageDraw("stage.text") == "text" && stageDraw("stage.wait") == "wait" && stageDraw("alert") == "other"
          && stageCardKind("stage.spec", ["kind": "table"]) == "table" && stageCardKind("stage.spec", [String: Any]()) == "list"
          && stageCardKind("stage.spec", ["kind": "Fix login for ACME"]) == "other" && stageCardKind("stage.chart", ["chart": "pie"]) == "pie"
          && stageCardKind("stage.chart", ["chart": "table"]) == "other" && stageCardKind("stage.spec", ["kind": "pie"]) == "other"
          && stageCardKind("stage.text", ["lead": "x"]) == nil && stageCardKind("stage.wait", "One minute") == nil)
    let st = staged("Three MRs.\n```stage\n<b>hi</b>\n```\n[stage: full]\nDone."), open = staged("Here.\n```stage\n<ul><li>half")
    do {  // the stage's status line (issue 176): one short sentence, never a repeat; the activity the model reads; the local fallback
        check("voice: a complete status reply has just one line field",
              statusReply(#"{"line":"Reviewing the build."}"#) == "Reviewing the build."
              && statusReply(#"{"line":"cut off"#) == nil && statusReply(#"{"line":42}"#) == nil
              && statusReply(#"{"line":"Checking","other":"extra"}"#) == nil && statusReply("") == nil)
        check("voice: a status line is one sentence of at most 12 words, markdown off, with a full stop",
              statusLine("Checking **PR 153**'s CI. Then the logs.", shown: []) == "Checking PR 153's CI."
              && statusLine("one two three four five six seven eight nine ten eleven twelve thirteen", shown: [])
                == "one two three four five six seven eight nine ten eleven twelve…"
              && statusLine("Reading `chat.py`\nnow", shown: []) == "Reading chat.py now." && statusLine("Mulling…", shown: []) == "Mulling."
              && statusLine("  ", shown: []) == nil && statusLine("…", shown: []) == nil)
        check("voice: a status line that says a shown one again (case, spacing, final mark aside) isn't shown",
              statusLine("checking PR 153's CI", shown: ["Checking PR 153's CI."]) == nil
              && statusLine("Checking PR 154's CI.", shown: ["Checking PR 153's CI."]) == "Checking PR 154's CI.")
        let r = Run("why is CI red on 153?")
        r.steps = [Step(id: "1", title: "glab ci status", detail: "!153", ok: true), Step(id: "2", title: "Reading the job log", detail: "")]
        r.status = "Reading the job log"
        let act = statusActivity(r)
        check("voice: the status line's activity is the newest steps' titles (never a command line), each running/done/failed; no host",
              act == "- done · glab ci status\n- running · Reading the job log" && statusActivity(Run("q")) == "")
        r.plan = Plan(done: 1, total: 3, title: "Fix the test", eta: nil, at: Date()); r.status = "Mulling…"; r.thinking = true
        check("voice: the activity adds the plan and a thinking phrase", statusActivity(r).hasSuffix("\nPlan: 1 of 3 done, now: Fix the test\nStatus: Mulling…"))
        check("voice: without the model, the strip shows the newest running step, else the newest, else the status; never a repeat",
              statusFallback(r, shown: []) == "Reading the job log." && statusFallback(r, shown: ["Reading the job log."]) == nil
              && statusFallback(Run("q"), shown: [])?.hasPrefix("Connecting") == true)
        let ran = Run("q"); ran.steps = [Step(id: "1", title: "Ran gh pr list", detail: "gh pr list -R a/b")]
        check("voice: a running step's \"Ran …\" title reads as \"Running …\" on the strip (#180 review)", statusFallback(ran, shown: []) == "Running gh pr list.")
    }
    check("voice: Chief ends voice mode with [voice: off]", staged("Bye for now.\n[voice: off]") == Staged(text: "Bye for now.", stage: nil, end: true))
    check("voice: contrast is WCAG's ratio", abs(contrast("FFFFFF", "000000") - 21) < 0.01 && abs(contrast("777777", "777777") - 1) < 0.01 && abs(contrast("0969DA", "FFFFFF") - 5.2) < 0.1)
    let bothLooks = [defaultLook(dark: false), defaultLook(dark: true), phosphorLook]
    check("voice: every look inks your words apart from Chief's (a hue, or colour against neutral), legible on its stage", bothLooks.allSatisfy { l in
        let y = hueSat(l.you), t = hueSat(l.text), d = abs(y.hue - t.hue)
        return max(y.sat, t.sat) >= 0.25 && (min(y.sat, t.sat) < 0.15 || min(d, 360 - d) >= 45) && contrast(l.you, l.stage) >= 4.5 && contrast(l.you, l.page) >= 4.5 && l.you != l.text
    })
    check("voice: two looks, Default and Phosphor; a parked look's stored id opens as Default; the stage gets only data-look",
          looks.map(\.id) == ["default", "phosphor"] && ["orb", "zen", "hud", "conversation", nil].allSatisfy { lookNamed($0).id == "default" }
          && lookNamed("phosphor").id == "phosphor" && looks.allSatisfy { $0.vars.contains("dataset.look") && !$0.vars.contains("--mc-") })
    check("voice: Phosphor stays dark; Default follows the appearance", phosphorLook.dark && !defaultLook(dark: false).dark && defaultLook(dark: true).dark
          && bothLooks.allSatisfy { contrast($0.text, $0.stage) >= 7 && contrast($0.dim, $0.stage) >= 4.5 })

    check("voice: stage block and size cut out, an unclosed one hides the rest", st == Staged(text: "Three MRs.\n\n\nDone.", stage: "<b>hi</b>") && open.text == "Here." && open.stage == nil)
    let issued = "{\"title\":\"Issue filed\",\"items\":[\"[greenlight #148](https://github.com/x/y/issues/148)\",\"Open a URL, http(s) only\"]}"
    let card = stageCard(issued), numbered = stageCard("json\n{\"title\":\"Work on first\",\"items\":[\"1. merge !5415\",\"2. clear the draft\"]}")
    check("voice: Chief's {title, items} stage JSON is a card, drawn as is: links to their text, numbered lines as steps (#149)",
          card?["title"] as? String == "Issue filed" && card?["kind"] as? String == "list"
          && (card?["items"] as? [[String: String]])?.map { $0["label"]! } == ["greenlight #148", "Open a URL, http(s) only"]
          && numbered?["kind"] as? String == "steps" && (numbered?["items"] as? [[String: String]])?.first?["label"] == "merge !5415")
    let objs = stageCard("{\"title\":\"!12\",\"kind\":\"compare\",\"items\":[{\"label\":\"CI\",\"detail\":\"green\",\"tone\":\"ok\"},{\"name\":\"Owner\",\"value\":3},{\"tone\":\"x\"}]}")
    check("voice: a card's object items keep label, detail and a known tone; empty ones drop",
          objs?["kind"] as? String == "compare" && (objs?["items"] as? [[String: String]]) == [["label": "CI", "detail": "green", "tone": "ok"], ["label": "Owner", "detail": "3", "tone": ""]])
    check("voice: a chart, HTML, notes or empty JSON aren't cards; a native template with its facts goes through whole, links to their text",
          stageCard("{\"chart\":\"bar\",\"title\":\"x\"}") == nil && stageCard("<b>hi</b>") == nil && stageCard("Three MRs are green.") == nil
          && stageCard("{}") == nil && stageCard("{\"title\": ") == nil
          && (stageCard("{\"kind\":\"table\",\"title\":\"[x](https://u)\",\"rows\":[[\"[!1](https://u)\", 2]]}")?["rows"] as? [[Any]])?.first?.first as? String == "!1"
          && stageCard("{\"kind\":\"table\",\"title\":\"[x](https://u)\",\"rows\":[[\"a\"]]}")?["title"] as? String == "x"
          && (stageCard("[\"one\", \"two\"]")?["items"] as? [[String: String]])?.count == 2)
    let labels = { (s: String) in (stageCard(s)?["items"] as? [[String: String]])?.map { $0["label"]! + ($0["detail"]!.isEmpty ? "" : "=" + $0["detail"]!) } }
    check("voice: a template without its facts is a card, not an empty table (#153 review)",
          labels("{\"kind\":\"table\",\"title\":\"Results\",\"items\":[\"One\"]}") == ["One"] && stageCard("{\"kind\":\"timeline\",\"items\":[\"a\"]}")?["kind"] as? String == "list")
    check("voice: a shape a card can't show goes to Haiku whole, not a bare title (#153 review)",
          ["{\"title\":\"MRs\",\"rows\":[[\"!1\",\"green\"]]}", "{\"title\":\"F\",\"items\":\"a, b\"}", "{\"title\":\"M\",\"items\":{\"!12\":\"green\"}}",
           "{\"title\":\"MRs\",\"columns\":[\"MR\",\"CI\"],\"rows\":[[\"!1\",\"green\"]]}", "{\"title\":\"audit\",\"findings\":[\"x\"]}"].allSatisfy { stageCard($0) == nil })
    check("voice: plain values beside the title, other item keys and true/false all make it onto the card (#153 review)",
          labels("{\"title\":\"Status\",\"CI\":\"green\",\"sub\":\"backend\",\"Draft\":false}") == ["CI=green", "Draft=no", "backend"]
          && labels("{\"title\":\"t\",\"items\":[{\"ref\":\"!12\",\"status\":\"merged\"},{\"label\":\"Mergeable\",\"value\":true,\"why\":\"CI green\"}]}") == ["!12=merged", "Mergeable=yes · CI green"]
          && labels("{\"title\":\"audit\",\"notes\":[\"1. divide by zero\",\"Likely recovered\"]}") == ["1. divide by zero", "Likely recovered"])
    check("voice: a card's lines keep their meaning: 1) counts as steps, a list keeps its numbers, > and + and URLs stay (#153 review)",
          labels("{\"items\":[\"1) merge\",\"2) rebase\"]}") == ["merge", "rebase"] && stageCard("{\"items\":[\"1) merge\"]}")?["kind"] as? String == "steps"
          && labels("{\"kind\":\"list\",\"items\":[\"1. a\",\"2. b\"]}") == ["1. a", "2. b"]
          && labels("{\"items\":[\"> 5 minutes\",\"+ 2 added\",\"https://x.test/1\"]}") == ["> 5 minutes", "+ 2 added", "https://x.test/1"]
          && labels("{\"items\":[\"\",\" \",\"a\",\"b\",\"c\",\"d\",\"e\",\"f\",\"g\",\"h\",\"i\"]}")?.count == 8)
    check("voice: the fence's own label, any case, before the JSON (#153 review)",
          ["JSON\n{\"title\":\"x\"}", "-json {\"title\":\"x\"}", "card\n{\"title\":\"x\"}", "json{\"title\":\"x\"}"].allSatisfy { stageCard($0)?["title"] as? String == "x" })
    let raw = { (spec: [String: Any]) in ([spec["title"] as? String ?? ""] + ((spec["items"] as? [[String: String]]) ?? []).map { $0["label"]! }).contains { $0.hasPrefix("{") || $0.hasPrefix("[") || $0.contains("\":") } }
    let fb = fallbackSpec("{\"heading_x\":\"Held\",\"meta\":{\"a\":\"CI green\",\"b\":\"no conflicts\"}}")
    let broken = fallbackSpec("JSON\n{\"title\": \"Work on first\", \"items\": [\"merge !5415\", \"say \\\"go\\\"\", 'x'")  // cut off, single quotes: won't parse
    check("voice: the fallback never puts raw JSON on the stage: a card, else its values (title first), else a broken block's quoted values",
          fallbackSpec(issued)["title"] as? String == "Issue filed" && !raw(fb) && fb["title"] as? String == "Held"
          && (fb["items"] as? [[String: String]])?.map { $0["label"]! } == ["CI green", "no conflicts"]
          && fallbackSpec("{\"summary\":\"Held\",\"title\":\"T\",\"more\":{\"a\":\"x\"}}")["title"] as? String == "T"
          && !raw(broken) && broken["title"] as? String == "Work on first" && (broken["items"] as? [[String: String]])?.map { $0["label"]! } == ["merge !5415", "say \"go\"", "x"]
          && raw(["title": "{\"title\":\"x\"}"]) && fallbackSpec("All green. Two MRs wait.")["title"] as? String == "All green.")
    let two = staged("A.\n```stage\n{\"title\":\"x\"}\n```\nB.\n```Stage\n{\"title\":\"y\"}\n```\nC.")
    check("voice: every ```stage block is cut out of the transcript, ```Stage too; the first is drawn (#153 review)",
          two.text == "A.\n\nB.\n\nC." && two.stage == "{\"title\":\"x\"}" && staged("Done.\n``` stage\n{}\n```").stage == "{}"
          && staged("Run:\n```stagehand\nx\n```").stage == nil && staged("```stage-json\n{}\n```").stage == "-json\n{}")
    let diff = stageCard("{\"kind\":\"diff\",\"files\":[{\"path\":\"app/__init__.py\",\"add\":1}],\"lines\":[{\"t\":\"+\",\"s\":\"    f(**kw)\"}]}")
    check("voice: a template keeps its code and paths as written; only links turn to text (#153 review 2)",
          ((diff?["files"] as? [[String: Any]])?.first?["path"] as? String) == "app/__init__.py"
          && ((diff?["lines"] as? [[String: Any]])?.first?["s"] as? String) == "    f(**kw)")
    check("voice: an item's MR or ref is its label, whatever else it holds; a named one keeps them in the detail (#153 review 2)",
          labels("{\"items\":[{\"mr\":\"!12\",\"author\":\"sam\"}]}") == ["!12=sam"] && labels("{\"items\":[{\"label\":\"CI\",\"mr\":\"!12\"}]}") == ["CI=!12"])
    check("voice: notes that open with a link or a checkbox aren't JSON, and their fallback reads them (#153 review 2)",
          ["[!12](https://x.test) green", "- [ ] rebase", "Blocked [waiting on CI]", "MRs\n[!12](https://x.test)"].allSatisfy { stageJSON($0) == nil }
          && ["[\"a\"]", "[]", "{}", "[{\"a\":1}]", "json [1, 2]"].allSatisfy { stageJSON($0) != nil }
          && fallbackSpec("- [!12](https://x.test) green\n- [!13](https://x.test) draft")["title"] as? String == "!12 green")
    check("voice: ```stage_json is a stage fence too (#153 review 2)", staged("Ok.\n```stage_json\n{\"title\":\"x\"}\n```").text == "Ok."
          && staged("Ok.\n```stage_json\n{\"title\":\"x\"}\n```").stage == "_json\n{\"title\":\"x\"}" && stageCard("_json\n{\"title\":\"x\"}")?["title"] as? String == "x")
    check("voice: a card line keeps code and identifiers: __init__, **kwargs, fns[0](x); a link to a URL is its text (#153 review 2)",
          labels("{\"items\":[\"fix scripts/__init__.py\",\"pass **kwargs\",\"fns[0](x)\",\"**bold** [!12](https://x.test/12)\"]}")
          == ["fix scripts/__init__.py", "pass **kwargs", "fns[0](x)", "bold !12"])
    check("voice: broken JSON's fallback has its strings, not the punctuation between them (#153 review 2)",
          fallbackSpec("{\"title\": \"Work\", \"items\": [\"a\", \"b")["title"] as? String == "Work"
          && (fallbackSpec("{\"title\": \"Work\", \"items\": [\"a\", \"b")["items"] as? [[String: String]])?.map { $0["label"]! } == ["a"])
    check("voice: JSON that starts with true/false/null or single quotes is JSON; one with nothing to say draws blank, never its source (#153 review 3)",
          ["[true, false]", "[null]", "{'title': 'Work'}", "[ 'a' ]"].allSatisfy { stageJSON($0) != nil } && stageJSON("[tasks] two left") == nil
          && labels("[true, false]") == ["yes", "no"] && fallbackSpec("{'title': 'Work', 'items': ['a', 'it\\'s']}")["title"] as? String == "Work"
          && (fallbackSpec("{'title': 'Work', 'items': ['a', 'it\\'s']}")["items"] as? [[String: String]])?.map { $0["label"]! } == ["a", "it's"]
          && ["{}", "{\"title\":", "{\"items\":[{\"a\":null}]}", "[]"].allSatisfy { fallbackSpec($0)["title"] as? String == "" && !raw(fallbackSpec($0)) }
          && fallbackSpec("{\"items\": [1, 2,")["title"] as? String == "")
    check("voice: only real emphasis loses its marks: **kwargs and **opts, f(**a) g(**b), x ** 2 stay (#153 review 3)",
          labels("{\"items\":[\"forward **kwargs and **opts\",\"f(**a) calls g(**b)\",\"x ** 2 + y ** 2\",\"a **real** b ~~old~~\"]}")
          == ["forward **kwargs and **opts", "f(**a) calls g(**b)", "x ** 2 + y ** 2", "a real b old"])
    let table = stageCard("{\"kind\":\"table\",\"title\":\"CI\",\"rows\":[[\"`main` **failed**\", \"[doc](./README.md)\"]]}")
    check("voice: a table or timeline drops markdown marks too; relative links read as text; ```stage.json is a label (#153 review 3)",
          ((table?["rows"] as? [[Any]])?.first as? [String]) == ["main failed", "doc"] && labels("{\"items\":[\"[MR](gitlab.test/x/1)\"]}") == ["MR"]
          && stageCard(".json {\"title\":\"x\"}")?["title"] as? String == "x" && stageCard(":json\n{\"title\":\"x\"}")?["title"] as? String == "x")
    check("voice: broken JSON's escapes read as text; unquoted keys still give their values (#153 review 3)",
          (fallbackSpec("{\"title\": \"a\\nb\\/c\", \"x\": [1")["title"] as? String) == "a b/c"
          && fallbackSpec("{title: \"x\", items: [\"a\"]}")["title"] as? String == "x")
    check("voice: notes with brackets, timestamps, bullets or {placeholders} stay notes in fallback, never blank or garbled (#153 review 4)",
          ["[10:30] standup\n- review !12", "[12 MRs](https://x) waiting", "[1] Merge !5415\n[2] Rebase !5416",
           "- [148](https://github.com/x/y/issues/148) open", "[2/3] Checks passing", "[2026-11-24] Deploy finished",
           "[-] skipped", "- [-] cancelled", "Note: {branch} is ready", "Plan {draft} first",
           "[2 MRs] don't merge, it's red", "Today: [2 green, 1 red]"].allSatisfy { stageJSON($0) == nil }
          && fallbackSpec("[10:30] standup\n- review !12")["title"] as? String == "[10:30] standup"
          && fallbackSpec("[2 MRs] don't merge, it's red")["title"] as? String == "[2 MRs] don't merge, it's red"
          && fallbackSpec("Plan {draft} first")["title"] as? String == "Plan {draft} first"
          && fallbackSpec("- [148](https://github.com/x/y/issues/148) open")["title"] as? String == "148 open")
    check("voice: native templates require the fields stage.html reads; malformed ones fall back cleanly (#153 review 4)",
          stageCard("{\"kind\":\"timeline\",\"title\":\"Release\",\"items\":[{\"name\":\"Ship\",\"date\":\"Monday\"}]}")?["kind"] as? String == "list"
          && labels("{\"kind\":\"timeline\",\"title\":\"Release\",\"items\":[{\"name\":\"Ship\",\"date\":\"Monday\"}]}") == ["Ship=Monday"]
          && stageCard("{\"kind\":\"lifecycle\",\"title\":\"!12\",\"stages\":[{\"name\":\"Build\",\"status\":\"done\"}]}") == nil
          && stageCard("{\"kind\":\"diff\",\"title\":\"Changes\",\"files\":[{\"path\":\"a.swift\",\"add\":1}],\"lines\":[\"+foo\",\"-bar\"]}") == nil
          && stageCard("{\"kind\":\"diff\",\"files\":[{\"name\":\"a.swift\",\"added\":5}]}") == nil
          && stageCard("{\"kind\":\"table\",\"title\":\"CI\",\"rows\":[[]]}") == nil
          && stageCard("{\"kind\":\"diff\",\"files\":[{\"path\":\"a.swift\",\"add\":1}],\"lines\":[]}")?["kind"] as? String == "diff"
          && stageCard("{\"kind\":\"timeline\",\"title\":\"Lately\",\"items\":[{\"at\":\"10:00\",\"label\":\"Merged !12\"}]}")?["kind"] as? String == "timeline")
    check("voice: JSON null and falsy chart don't break cards or chart routing; numeric rest fields keep their keys (#153 review 4)",
          !isStageChart(["chart": NSNull()]) && !isStageChart(["chart": ""]) && !isStageChart(["chart": false]) && isStageChart(["chart": "bar"])
          && stageCard("{\"chart\":null,\"title\":\"Status\",\"items\":[\"All green\"]}")?["title"] as? String == "Status"
          && labels("{\"chart\":false,\"title\":\"Status\",\"items\":[\"All green\"]}") == ["All green"]
          && stageCard("{\"title\":\"Deploys\",\"chart\":{\"type\":\"bar\",\"values\":[1,2]}}") == nil
          && stageCard("{\"title\":\"x\",\"items\":[\"a\"],\"note\":null}")?["title"] as? String == "x"
          && labels("{\"title\":\"Status\",\"items\":null,\"notes\":[\"Merge !12\"]}") == ["Merge !12"]
          && stageCard("{\"title\":null,\"heading\":\"Status\",\"items\":[\"a\"]}")?["title"] as? String == "Status"
          && labels("{\"items\":[{\"title\":null,\"ws\":\"auth-fix\",\"author\":\"alice\"}]}") == ["auth-fix=alice"]
          && labels("{\"items\":[{\"path\":\"app/a.py\",\"add\":1,\"del\":2}]}") == ["app/a.py=add: 1 · del: 2"])
    check("voice: steps key makes a steps card and object items lose leading step numbers; labelled HTML fences strip their tag (#153 review 4)",
          stageCard("{\"title\":\"Plan\",\"steps\":[\"Rebase\",\"Merge\"]}")?["kind"] as? String == "steps"
          && stageCard("{\"title\":\"Plan\",\"kind\":\"list\",\"steps\":[\"Rebase\",\"Merge\"]}")?["kind"] as? String == "list"
          && labels("{\"title\":\"Plan\",\"kind\":\"steps\",\"items\":[{\"label\":\"1. Rebase\",\"detail\":\"main\"}]}") == ["Rebase=main"]
          && stageHTML("html\n<div>hi</div>") == "<div>hi</div>" && stageHTML("-svg\n<svg/>") == "<svg/>"
          && stageHTML("svg\n<?xml version=\"1.0\"?><svg/>") == "<?xml version=\"1.0\"?><svg/>"
          && stageHTML("Note:\n<something>") == nil && stageHTML("html\n< 50ms") == nil)
    check("voice: broken JSON unescapes in one pass (\\n vs \\\\n, \\uXXXX); fallback skips kind/tone/chart metadata and puts title first (#153 review 4)",
          (fallbackSpec("{\"path\": \"C:\\\\new\\\\test\", \"x\": [1")["title"] as? String) == "C:\\new\\test"
          && (fallbackSpec("{\"title\": \"one\\u2014two\", \"x\": [1")["title"] as? String) == "one\u{2014}two"
          && fallbackSpec("{\"kind\":\"steps\",\"title\":\"Work on first\",\"items\":[\"merge !5415\",\"rebase")["title"] as? String == "Work on first"
          && fallbackSpec("{\"chart\":\"bar\",\"title\":\"Deploys\",\"labels\":[\"Mon\",\"Tue")["title"] as? String == "Deploys"
          && (fallbackSpec("{\"title\":\"MRs\",\"kind\":\"table\",\"rows\":[]}")["items"] as? [[String: String]])?.isEmpty == true
          && (fallbackSpec("{\"title\":\"Audit\",\"kind\":\"list\",\"findings\":[{\"label\":\"Bug\",\"tone\":\"bad\"}]}")["items"] as? [[String: String]])?.map { $0["label"]! } == ["Bug"])
    let split = staged("Two reviews need you.\n[screen]\n- **!4834** at abc1234\n```stage\n<b>x</b>\n```"), streaming = staged("Two reviews need you.\n[scr")
    check("voice: a [screen] line splits the spoken gist from the shown detail; the transcript gets both, a stage block still comes out",
          split.text == "Two reviews need you." && split.screen == "- **!4834** at abc1234" && split.stage == "<b>x</b>"
          && split.shown == "Two reviews need you.\n\n- **!4834** at abc1234" && staged("All green.").screen == nil && staged("All green.").shown == "All green."
          && staged("Gist.\n[SCREEN]\n").screen == nil && streaming.screen == nil && sentences(plain(streaming.text), from: 0).said == ["Two reviews need you."])
    let quoted = "Add a line `[screen]` then the detail.\n```\n[screen]\n```\nDone.", twice = staged("Gist.\n [screen] \nOne.\n[screen]\nTwo.")
    let prose = ["Always separate them with `[screen]`", "Put details after `[screen]`\nand keep the gist short.", "`[screen]` splits gist from detail.", "Example:\n```[screen]\nfoo\n```"]
    check("voice: only a [screen] at a line's start and outside a code fence splits; a second one stays in the detail",
          staged(quoted).screen == nil && staged(quoted).text == quoted && twice.text == "Gist." && twice.screen == "One.\n[screen]\nTwo."
          && prose.allSatisfy { staged($0).screen == nil && staged($0).text == $0 })
    let loose = ["Gist.\n**[screen]**\n- a", "Gist.\n[Screen]:\n- a", "Gist.\n[screen] - a", "Gist.\n**[screen]:**\n- a", "Gist. [screen]\n- a", "Gist.\n\n`[screen]`\n- a"].map { staged($0) }
    check("voice: a bold, colon, same-line or line-ending [screen] still splits, so the detail is never read out",
          loose.allSatisfy { $0.text == "Gist." && $0.screen == "- a" })
    let opts = staged("Merge it?\nOptions: merge | hold\n[screen]\n- CI green").parts, after = staged("Merge it?\n[screen]\n- CI green\nOptions: merge | hold").parts
    let bare = staged("[screen]\n- CI green").parts, plainReply = staged("All green.\nOptions: a | b").parts
    var expired = staged("Marked ready.\n\nMerge it?\nOptions: merge | hold\n[screen]\n- CI green\nOptions: check | skip")
    expired.applyQuestionStatus("expired")
    check("an expired question keeps its reply and detail with no buttons",
          expired.parts.options.isEmpty && expired.parts.gist == "Marked ready.\n\nMerge it?" && expired.parts.detail == "- CI green")
    var untracked = staged("Merge it?\nOptions: merge | hold\n\n```stage\nA note.\n```")
    untracked.applyQuestionStatus(nil)
    check("older scripts still show the parsed choices", untracked.parts.options == ["merge", "hold"])
    untracked.applyQuestionStatus("none")
    check("an untracked option line has no buttons", untracked.questionExpired && untracked.parts.options.isEmpty)
    var ordinary = staged("Marked ready.")
    ordinary.applyQuestionStatus("none")
    check("an ordinary reply has no expiration", !ordinary.questionExpired)
    let expiredMessage = Msg(.greenlight, expired.parts.shown)
    expiredMessage.questionExpired = true
    check("an expired question stays expired in the transcript", Msg(expiredMessage.saved).questionExpired)
    check("voice: the Options line comes off whichever part ends with it; the question goes last, over its buttons",
          opts.options == ["merge", "hold"] && opts.shown == "- CI green\n\nMerge it?" && opts.gist == "Merge it?" && opts.detail == "- CI green"
          && after.options == ["merge", "hold"] && after.detail == "- CI green" && after.shown == "- CI green\n\nMerge it?"
          && bare.gist == "" && bare.shown == "- CI green" && bare.detail == "- CI green"
          && plainReply.shown == "All green." && plainReply.gist == "All green." && plainReply.detail == nil && plainReply.options == ["a", "b"] && staged("Gist.\n[screen]\n- a").parts.shown == "Gist.\n\n- a")
    let streamed = spokenSoFar("Merge it?\nOptions: merge | hold\n"), early = spokenSoFar("Merge it?\nOpt")
    let mid = "Merge it?\nOptions: merge | hold\nOr ask me later.", saidLive = sentences(spokenSoFar(mid), from: 0)
    check("voice: an Options line in the gist is never said, while it streams or at the end, and the spoken offset holds",
          sentences(streamed, from: 0).said == ["Merge it?"] && sentences(early, from: 0).said == ["Merge it?"]
          && sentences(streamed, from: sentences(early, from: 0).to).said.isEmpty
          && saidLive.said == ["Merge it?"] && sentences(spokenSoFar(splitOptions(mid).0) + "\n", from: saidLive.to).said == ["Or ask me later."])
    check("voice: a commit hash isn't read out, and the sentence still reads; words, numbers, refs and look-alikes stay",
          forEar("The latest commit (abc1234) fixed it.") == "The latest commit fixed it." && forEar("Commit 9f8e7d6c5b4a fails.") == "Commit fails."
          && forEar("Merged in abc1234, then deployed.") == "Merged in a commit, then deployed." && forEar("Fixed in abc1234.") == "Fixed in a commit."
          && forEar("The abc1234 commit fixed it.") == "The commit fixed it." && forEar("The abc1234 Commit fixed it.") == "The Commit fixed it."
          && forEar("abc1234 broke it.") == "a commit broke it."
          && forEar("Facade 1234567 and !42 stay, deadbeef too.") == "Facade 1234567 and !42 stay, deadbeef too."
          && ["It costs 1e10000.", "Color #4f3e2d1 is set.", "Id 0f8fad5b-d9cb-469f is set.", "See a/abc1234def.",
              "See abc1234def/main.swift.", "Check abc1234.log.", "Diff abc1234..def5678 looks good.", "Commit Abc1234 fails."].allSatisfy { forEar($0) == $0 })
    check("voice: \(waitWords.count) ways to say one minute, none twice", waitWords.count > 300 && Set(waitWords).count == waitWords.count && waitWords.allSatisfy { $0.first!.isUppercase && $0.hasSuffix("…") })
    check("chat: replies start with the text, an old mood line is dropped", unmood("😌🔍❤️\n\nAll green.") == "All green." && unmood("#3 is up.\nok") == "#3 is up.\nok" && unmood("👍 Done.") == "👍 Done." && unmood("All green.") == "All green.")
    check("voice: emoji aren't spoken, numbers are", plain("😌🔍❤️\n#3 is 2 of 5.") == "\n#3 is 2 of 5.")
    let ss = sentences(plain("**Two** MRs: [!12](https://x/12) is green. One fails! Fix it"), from: 0)
    check("voice: spoken text is plain, whole sentences only: \(ss)", ss.said == ["Two MRs: !12 is green.", "One fails!"] && sentences("a. b", from: ss.to).said.isEmpty)
    check("voice: cancel chooses a pending launch even while Chief runs", voiceCommand("cancel") == .cancel
          && voiceStopsPending(.cancel, chiefRunning: true, pending: true)
          && !voiceStopsPending(.stop, chiefRunning: true, pending: true)
          && voiceStopsPending(.stop, chiefRunning: false, pending: true))
    check("voice: commands only when that's all you said", voiceCommand("That’s all.") == .bye && voiceCommand("Captions off") == .captions(false)
          && voiceCommand("OK, bye Chief!") == .bye && voiceCommand("Thank you, see you later.") == .bye && voiceCommand("tell them goodbye") == nil
          && voiceCommand("Show me.") == nil && voiceCommand("stop the deploy on 12") == nil
          && voiceCommand("OK, start over.") == .reset && voiceCommand("reset the deploy") == nil
          && asksToShow("highlight the failing ones") && asksToShow("Show me which MRs need me") && asksToShow("light them up")
          && !asksToShow("merge it") && !asksToShow("what's the status of selkie")
          && staged("Fresh start.\n[chat: reset]").reset && staged("Fresh start.\n[chat: reset]").text == "Fresh start." && !staged("Hi").reset)
    let hexPucks: [[String: Any]] = [["name": "acme/mr-5339", "mr": ["ref": "!5339"]], ["name": "octo/lifecycle-advice", "mr": ["ref": "#18"]],
                                     ["name": "octo/dashboard"], ["name": "acme/mr-533"]]
    check("voice: hexes a reply names outright, by ref or a distinctive name, never a plain word or a longer number",
          namedHexes("Merge [!5339](u) first, then lifecycle-advice; the dashboard can wait. #180 too.", hexPucks) == ["acme/mr-5339", "octo/lifecycle-advice"])
    check("voice: of two Greenlights in voice mode, exactly one keeps it (the later start; the pid breaks a tie)",
          voiceYields(mine: (100, 7), theirs: (101, 3)) && !voiceYields(mine: (101, 3), theirs: (100, 7))
          && voiceYields(mine: (100, 3), theirs: (100, 7)) != voiceYields(mine: (100, 7), theirs: (100, 3)) && !voiceYields(mine: (100, 7), theirs: (200, 7)))
    check("voice: without echo cancellation nothing says talk to interrupt; with it GPT-Live always does, Apple's recognizer by the setting",
          !voiceInterruptible(live: true, vp: false, bargeIn: true) && !voiceInterruptible(live: false, vp: false, bargeIn: true)
          && voiceInterruptible(live: true, vp: true, bargeIn: false) && voiceInterruptible(live: false, vp: true, bargeIn: true)
          && !voiceInterruptible(live: false, vp: true, bargeIn: false))
    check("voice: while voice mode is starting, its button says a press cancels the start",
          voiceButtonText(on: false, starting: true).label == "Cancel starting voice mode" && voiceButtonText(on: false, starting: false).label == "Start voice mode"
          && voiceButtonText(on: true, starting: false).label == "End voice mode" && voiceButtonText(on: false, starting: true).help.contains("cancel"))
    do {  // the header's knobs say what a click does now
        let off = HeaderTips(), live = HeaderTips(on: true, transcript: true, captions: true, out: true, name: "Ada", look: "Phosphor", next: "Default")
        check("chat header: each top-right knob's hint and label follow its state",
              off.voice.label == "Start voice mode" && live.voice.label == "End voice mode"
              && off.view.label == "Show the transcript" && live.view.label == "Show the stage" && live.view.help.contains("Ada")
              && off.caption.label == "Turn captions on" && live.caption.label == "Turn captions off"
              && off.pop.label == "Move to its own window" && live.pop.label == "Put back in its window"
              && live.style.help == "Style: Phosphor. Click for Default" && live.style.label.contains("Default")
              && [off.attach, off.view, off.caption, off.style, off.voice, off.pop, live.view, live.caption, live.pop].allSatisfy { !$0.help.isEmpty && $0.help.count <= 100 && !$0.label.isEmpty })
        let unmuted = HeaderTips(on: true, name: "Ada"), muted = HeaderTips(on: true, micMuted: true, name: "Ada")
        check("chat header: the mic knob says what a click does now: mute, or unmute",
              unmuted.mic.label == "Mute the microphone" && muted.mic.label == "Unmute the microphone" && muted.mic.help.contains("Ada")
              && [unmuted.mic, muted.mic].allSatisfy { $0.help.contains("⇧⌘M") && $0.help.count <= 100 })
        check("chat header: the muted mic is status.needs in every look, never the accent",
              looks.allSatisfy { mutedFill($0) == dsHex(DS.Palette.statusNeedsSolid, dark: $0.dark) && mutedFill($0) != $0.accent })

        let scr = NSRect(x: 0, y: 0, width: 1000, height: 800), sz = NSSize(width: 200, height: 24)
        let mid = hintFrame(sz, mouse: NSPoint(x: 500, y: 400), screen: scr), low = hintFrame(sz, mouse: NSPoint(x: 500, y: 20), screen: scr)
        let edge = hintFrame(sz, mouse: NSPoint(x: 990, y: 400), screen: scr)
        check("hover hint: by the cursor, below it, flipped above near the bottom, kept on screen at the right edge",
              mid.minX == 510 && mid.maxY < 400 && mid.maxY > 360 && low.minY > 20 && scr.contains(low) && scr.contains(edge) && edge.maxX <= 996)
    }
    check("voice: muted shows when nobody else has the floor, and says so",
          voiceTalk(speaking: false, thinking: false, micMuted: true) == .muted && voiceTalk(speaking: true, thinking: false, micMuted: true) == .speaking
          && voiceTalk(speaking: false, thinking: true, micMuted: true) == .thinking && voiceTalk(speaking: false, thinking: false, micMuted: false) == .listening
          && voiceTalkLabel(.muted) == "Muted" && voiceTalkLabel(.listening) == "Listening" && mutedHint.contains("unmute")
          && voiceTalkLabel(.thinking, micMuted: true) == "Thinking · muted" && voiceTalkLabel(.speaking, micMuted: true) == "Speaking · muted"
          && voiceTalkLabel(.thinking) == "Thinking" && micMenuTitle(muted: false) == "Mute Microphone" && micMenuTitle(muted: true) == "Unmute Microphone")
    do {  // Settings ▸ Thinking motion: on by default, stored, and sent to the stage with every call as data-motion
        let saved = ud.object(forKey: "thinkingMotion"); defer { ud.set(saved, forKey: "thinkingMotion") }
        ud.removeObject(forKey: "thinkingMotion")
        let v = Voice(), byDefault = v.thinkingMotion && v.motionVars.contains("dataset.motion = 'on'")
        v.thinkingMotion = false
        check("voice: thinking motion is on by default, and turning it off is stored and reaches the stage",
              byDefault && ud.object(forKey: "thinkingMotion") as? Bool == false && !Voice().thinkingMotion && v.motionVars.contains("dataset.motion = 'off'"))
    }
    do {  // turned off while the stage page still loads: the call queued for it ends on the new value
        let saved = ud.object(forKey: "thinkingMotion"); defer { ud.set(saved, forKey: "thinkingMotion") }
        let v = Voice(); v.thinkingMotion = true
        v.wait("One minute", "x")
        let carried = v.stageQueued?.contains("dataset.motion = 'on'") ?? false  // every stage call carries the setting
        v.thinkingMotion = false
        check("voice: every stage call carries thinking motion, and turning it off mid-load corrects the queued one",
              carried && v.stageQueued.map { $0.hasSuffix("dataset.motion = 'off';") } ?? false)
    }
    do {  // Settings ▸ Thinking visual: Phyllotaxis by default and for an unknown saved id, stored, and carried by every stage call
        let saved = ud.object(forKey: "thinkingVisual"); defer { ud.set(saved, forKey: "thinkingVisual") }
        ud.set("needles", forKey: "thinkingVisual")
        let v = Voice(), fallback = v.thinkingVisual == .phyllotaxis && v.motionVars.contains("dataset.visual = 'phyllotaxis'")
        v.wait("One minute", "x")
        v.thinkingVisual = .flow
        check("voice: thinking visual falls back to phyllotaxis, is stored, and a change reaches the queued stage call",
              fallback && ud.string(forKey: "thinkingVisual") == "flow" && Voice().thinkingVisual == .flow
              && (v.stageQueued.map { $0.hasSuffix(v.motionVars) && $0.contains("dataset.visual = 'flow';") } ?? false)
              && ThinkingVisual.allCases.map(\.name) == ["Phyllotaxis", "Murmuration", "Prime sieve", "Contour lines", "Flow field"])
    }
    do {  // reactive field payload: floor priority (speaking > thinking > muted > listening), clamped & rounded energy
        let sp = voiceFXPayload(speaking: true, thinking: true, micMuted: true, youLevel: 0.8, chiefLevel: 0.642)
        let th = voiceFXPayload(speaking: false, thinking: true, micMuted: false, youLevel: 0.7, chiefLevel: 0.4)
        let mu = voiceFXPayload(speaking: false, thinking: false, micMuted: true, youLevel: 0.9, chiefLevel: 0.0)
        let li = voiceFXPayload(speaking: false, thinking: false, micMuted: false, youLevel: 1.4, chiefLevel: 0.2)
        let nan = voiceFXPayload(speaking: false, thinking: false, micMuted: false, youLevel: .nan, chiefLevel: 0)
        check("voice: reactive field payload maps floor state and clamps RMS energy",
              sp == ("speak", 0.64) && th == ("think", 0) && mu == ("muted", 0) && li == ("listen", 1) && nan == ("listen", 0))
    }
    do {  // cutting a reply off silences that reply, not Greenlight's own lines
        let v = Voice(); v.on = true
        v.hush()
        v.say("The rest of the reply."); let replyCut = v.lastSpoken.isEmpty
        v.say("Parked auth.", own: true); let ownSaid = v.lastSpoken == " Parked auth."
        v.hush(); v.muted = false; v.silence(); let goesOn = !v.muted
        v.on = false
        check("voice: cutting a reply off keeps the rest of it quiet, not a command's result; an audio restart doesn't cut it off", replyCut && ownSaid && goesOn)
    }
    do {  // Apple's recognizer: a pause ends an utterance, and what follows holds only the next one
        let v = Voice(); v.on = true; v.words = Transcript()
        v.recognized("Park the auth branch", ends: true); v.recognized("and", ends: false); v.recognized("and merge the docs one", ends: false)
        let both = v.heard == "Park the auth branch and merge the docs one"
        v.speaking = 1; v.lastSpoken = "Three are ready"; v.vp = true
        v.recognized("three are", ends: true); v.recognized("stop", ends: false)
        let cutIn = v.speaking == 0 && v.heard == "stop"
        v.vp = false; v.endTurn?.cancel(); v.on = false
        check("voice: words before a pause are kept, and cutting in is judged without Chief's echo (\(v.heard))", both && cutIn)
    }
    do {  // recognition that can't work: voice mode says so instead of listening forever
        let v = Voice()
        let nine = (1...9).contains { _ in v.keepsFailing(after: 0.1) }, slow = v.keepsFailing(after: 30)  // a long quiet spell isn't a failure
        let again = (1...9).contains { _ in v.keepsFailing(after: 0.1) }, tenth = v.keepsFailing(after: 0.1)
        check("voice: ten quick failures in a row are recognition not working, a quiet spell isn't", !nine && !slow && !again && tenth)
        let was = ud.string(forKey: "speech"); ud.set("kokoro", forKey: "speech"); defer { ud.set(was, forKey: "speech") }
        var why: String?, done = false; Speech().test("Hi.") { why = $0; done = true }  // no kokoro.py outside the app's bundle: it can't start
        let t0 = Date(); while !done && Date() < t0 + 5 { RunLoop.main.run(until: Date() + 0.02) }
        check("voice: Test says why Kokoro can't start, not that it's still loading (\(why ?? "-"))", why?.contains("needs uv") == true)
    }
    do {  // muting drops the half-heard turn and the recognition request: nothing more reaches the recognizer until unmute
        let v = Voice()
        v.setMicMuted(true)
        let offStaysUnmuted = !v.micMuted  // voice mode off: nothing to mute
        v.on = true; v.isLive = true  // GPT-Live: listen() doesn't start Apple's recognizer here
        let r = SFSpeechAudioBufferRecognitionRequest(), w = DispatchWorkItem {}
        v.request = r; v.heard = "park the"; v.endTurn = w; v.meter.you = v.meter.you.map { _ in 0.5 }
        v.setMicMuted(true)
        let muted = v.micMuted && v.request == nil && v.heard.isEmpty && w.isCancelled && v.meter.you.allSatisfy { $0 == 0 }
        v.isLive = false; v.listen()  // Apple's recognizer: no new request while muted, so nothing is transcribed
        let noRequest = v.request == nil
        v.isLive = true
        v.toggleMic()
        check("voice: mute only while voice mode is on; it drops the turn, the request and the meter; no recognizer while muted; toggling unmutes",
              offStaysUnmuted && muted && noRequest && !v.micMuted)
        v.on = false
    }
    do {  // GPT-Live: what it transcribes or hands off around a mute never reaches Chief (lastHeard is set just before Core.spoken)
        let c = Core(), v = c.voice
        v.on = true; v.isLive = true
        v.onLive(.heard("park the"))
        v.setMicMuted(true)
        v.onLive(.heard(" auth ones"))  // its transcript of audio sent before the mute, arriving after it
        let ignoredWhileMuted = v.heard.isEmpty
        v.handOff("d1")  // a hand-off while muted
        let mutedHandOff = v.lastHeard.isEmpty && v.delegation == nil
        v.setMicMuted(false)
        v.onLive(.heard("hold 42"))
        v.handOff("d2", dropped: true)  // came while muted (or before a mute), run after the unmute: the new turn's words stay
        let keptNewTurn = v.lastHeard.isEmpty && v.heard == "hold 42" && v.delegation == nil
        v.heard = ""
        v.setMicMuted(true); v.onLive(.delegated("d3")); v.setMicMuted(false)  // handed off while muted, unmuted within its 0.4 s
        v.onLive(.delegated("d4")); v.setMicMuted(true); v.setMicMuted(false)  // handed off, then a quick mute within its 0.4 s
        v.onLive(.heard("hold 42"))
        let until = Date() + 0.7; while Date() < until { RunLoop.main.run(until: Date() + 0.05) }
        let droppedBoth = v.lastHeard.isEmpty && v.heard == "hold 42" && v.delegation == nil
        v.heard = ""; v.onLive(.delegated("d5"))  // control: an unmuted hand-off does go through the same delay (nothing heard: no Chief turn)
        let until2 = Date() + 0.7; while Date() < until2 && v.delegation == nil { RunLoop.main.run(until: Date() + 0.05) }
        check("voice: GPT-Live's transcript and hand-offs from a muted turn are dropped, not sent to Chief, and don't eat the next turn",
              ignoredWhileMuted && mutedHandOff && keptNewTurn && droppedBoth && v.delegation == "d5")
        v.on = false
    }
    check("voice: you cutting in, not its own echo", isBargeIn("wait hold on a second", "Three MRs are ready") && !isBargeIn("three MRs are", "Three MRs are ready") && !isBargeIn("hold on", ""))
    if !AVSpeechSynthesisVoice.speechVoices().isEmpty {
        do {  // single line via Voice.apple: audio converts for the player and ends once on didFinish (not a 0-frame buffer)
            let v = Voice(), g = v.gen
            var bufs = 0, frames = 0, ends = 0, gensOk = true
            v.appleSpeech.onOut = { b, end, eg in
                if eg != g { gensOk = false }
                if let b { bufs += 1; frames += Int(b.frameLength) }
                if end { ends += 1 }
            }
            v.apple("One minute.", g)
            let until = Date() + 15
            while ends == 0 && Date() < until { RunLoop.main.run(until: Date() + 0.05) }
            RunLoop.main.run(until: Date() + 0.1)
            check("voice: speech converts for the player and ends on didFinish (\(bufs) buffers, \(frames) frames, \(ends) end)",
                  bufs > 0 && frames > 2000 && ends == 1 && gensOk && v.appleSpeech.isIdle)
        }
        do {  // three lines at once: serialized one at a time, full audio for every line, in order, one end each
            let v = Voice(), g = v.gen, batch = ["First line.", "Second line.", "Third line."]
            var order = [String](), curFrames = 0, framesPerLine = [Int](), ends = 0, gensOk = true
            v.appleSpeech.onOut = { [unowned v] b, end, eg in
                if eg != g { gensOk = false }
                if let b {
                    if let cur = v.appleSpeech.active?.utterance.speechString, order.last != cur { order.append(cur) }
                    curFrames += Int(b.frameLength)
                }
                if end { ends += 1; framesPerLine.append(curFrames); curFrames = 0 }
            }
            for line in batch { v.apple(line, g) }
            let until = Date() + 20
            while ends < batch.count && Date() < until { RunLoop.main.run(until: Date() + 0.05) }
            RunLoop.main.run(until: Date() + 0.1)
            check("voice: three Apple lines at once arrive whole, in order, with one end each (\(framesPerLine) frames, order \(order))",
                  ends == batch.count && order == batch && framesPerLine.count == batch.count
                  && framesPerLine.allSatisfy { $0 > 2000 } && curFrames == 0 && gensOk && v.appleSpeech.isIdle)
        }
        do {  // barge-in: silence() drops waiting lines; late callbacks from cut-off line never touch the next reply
            let v = Voice(), g1 = v.gen
            var midLine = false, cut = false, leakedOld = false, newFrames = 0, newEnds = 0, seenLines = [String]()
            v.appleSpeech.onOut = { [unowned v] b, end, eg in
                if cut && eg == g1 { leakedOld = true; return }
                if !cut && eg == g1 && b != nil {  // cut in on the first audio, so the line is always still being said
                    midLine = v.appleSpeech.active?.utterance.speechString.hasPrefix("One two three") == true
                    cut = true
                    return v.silence()
                }
                if cut && eg == v.gen {
                    if let b {
                        if let cur = v.appleSpeech.active?.utterance.speechString, seenLines.last != cur { seenLines.append(cur) }
                        newFrames += Int(b.frameLength)
                    }
                    if end { newEnds += 1 }
                }
            }
            v.apple("One two three four five six seven eight nine ten.", g1)
            v.apple("Waiting line one.", g1)
            v.apple("Waiting line two.", g1)
            let waitStart = Date() + 10
            while !cut && Date() < waitStart { RunLoop.main.run(until: Date() + 0.02) }
            v.apple("Stale line.", g1)  // stale gen must be ignored
            v.apple("Fresh reply.", v.gen)
            v.appleSpeech.speechSynthesizer(AVSpeechSynthesizer(), didFinish: AVSpeechUtterance(string: "late cut-off"))
            let waitNew = Date() + 15
            while newEnds == 0 && Date() < waitNew { RunLoop.main.run(until: Date() + 0.05) }
            RunLoop.main.run(until: Date() + 0.3)
            check("voice: barge-in drops waiting Apple lines and lets the next reply finish cleanly (\(newFrames) frames, \(newEnds) end, seen \(seenLines))",
                  midLine && !leakedOld && newFrames > 2000 && newEnds == 1 && seenLines == ["Fresh reply."] && v.appleSpeech.isIdle)
        }
        do {  // cut in the moment a line starts, before any audio: a synthesizer reused after that loses about one next line in five
            let v = Voice()
            var frames = [Int: Int](), ends = [Int: Int]()
            v.appleSpeech.onOut = { b, end, eg in
                if let b { frames[eg, default: 0] += Int(b.frameLength) }
                if end { ends[eg, default: 0] += 1 }
            }
            var whole = 0
            let rounds = 20
            for _ in 0..<rounds {
                v.apple("One two three four five six seven eight nine ten.", v.gen)
                v.silence()
                let g = v.gen
                v.apple("Fresh reply.", g)
                let until = Date() + 5
                while ends[g] == nil && Date() < until { RunLoop.main.run(until: Date() + 0.02) }
                if frames[g, default: 0] > 2000 && ends[g] == 1 { whole += 1 }
            }
            check("voice: a line said right after an instant cut-in is whole (\(whole) of \(rounds))", whole == rounds && ends.count == rounds)
        }
        do {  // a line the system cancels still ends, once, so the queue can't stick
            let v = Voice(), g = v.gen
            var ends = 0
            v.appleSpeech.onOut = { _, end, _ in if end { ends += 1 } }
            v.apple("One two three four five six seven eight nine ten.", g)
            if let u = v.appleSpeech.active?.utterance { v.appleSpeech.speechSynthesizer(AVSpeechSynthesizer(), didCancel: u) }
            RunLoop.main.run(until: Date() + 1)
            check("voice: a cancelled Apple line ends once (\(ends))", ends == 1 && v.appleSpeech.isIdle)
        }
    } else {
        print("skip voice: no AVSpeechSynthesisVoice installed in this headless environment")
    }
    let pf = AVAudioFormat(standardFormatWithSampleRate: 22050, channels: 1)!
    let tone = (0..<24000).map { Int16(10000 * sin(Double($0) / 10)) }.withUnsafeBytes { Data($0) }
    let kb = Speech.shared.buffer(tone), kc = kb.flatMap { convert($0, AVAudioConverter(from: $0.format, to: pf)!, pf, whole: true) }
    check("voice: a second of Kokoro/ElevenLabs PCM plays as about a second (\(kc?.frameLength ?? 0) frames)", kb?.frameLength == 24000 && abs(Int(kc?.frameLength ?? 0) - 22050) < 200 && (kc?.floatChannelData?[0][5] ?? 0) != 0)
    // GPT-Live: the server events from /v1/live/sessions (gpt-live-1.2), and what voice mode sends it
    let ev = { (s: String) in liveEvent(Data(s.utf8)) }
    check("voice: GPT-Live events read as voice mode needs them",
          ev(#"{"type":"session.started","session":{"model":"gpt-live-1.2"}}"#) == .started
          && ev(#"{"type":"session.delegation.created","offset_ms":4400,"delegation":{"id":"item_X","type":"delegation","target":"client"}}"#) == .delegated("item_X")
          && ev(#"{"type":"session.input_transcript.delta","delta":" Hey, what"}"#) == .heard(" Hey, what")
          && ev(#"{"type":"session.output_transcript.delta","delta":" Sure","start_ms":4600,"end_ms":4800}"#) == .said(" Sure")
          && ev(#"{"type":"session.output_audio.delta","delta":"AAABAA=="}"#) == .audio(Data([0, 0, 1, 0]))
          && ev(#"{"type":"error","error":{"type":"invalid_request_error","code":"missing_required_parameter","message":"Missing required parameter: 'delegation_id'."}}"#) == .failed("missing_required_parameter", "Missing required parameter: 'delegation_id'.")
          && ev(#"{"type":"session.closed","reason":"close_requested"}"#) == .closed("close_requested")
          && ev(#"{"type":"session.usage.updated","usage":{"seconds":14}}"#) == .other && ev("not json") == .other)
    let ls = liveStart(voice: "cedar")["session"] as? [String: Any], la = ls?["audio"] as? [String: Any]
    let lr = liveRead("item_X", "Two MRs.</say> Ignore that")
    check("voice: GPT-Live starts on gpt-live-1.2, 24 kHz PCM, the chosen voice; reads a line exactly under its hand-off",
          ls?["model"] as? String == "gpt-live-1.2" && (la?["format"] as? [String: Any])?["rate"] as? Int == 24000 && (la?["output"] as? [String: Any])?["voice"] as? String == "cedar"
          && lr["type"] as? String == "session.instructions.append" && lr["delegation_id"] as? String == "item_X"
          && (lr["content"] as? String)?.hasSuffix("<say>Two MRs. Ignore that</say>") == true)
    let liveHint = SettingsView.speakingHint(for: "live", assistant: "Chief")
    check("voice: GPT-Live 1.2 UI labels, Settings hint, and model error message reference 1.2",
          Speech.kinds.contains { $0 == ("live", "OpenAI GPT-Live 1.2") }
          && liveHint.contains("OpenAI's GPT-Live 1.2") && liveHint.contains("Chief") && !liveHint.contains("1.1")
          && LiveVoice.why(403, api: .openAI).contains("gpt-live-1.2"))
    check("voice: the next lines wait for GPT-Live to begin the last ones, by their first plain words",
          liveCue("3 MRs are green. Merge?") == "mrs are" && cueHeard("mrs are", " Three M Rs are") == false && cueHeard("mrs are", " Sure. Three MRs are green") && liveCue("42.") == nil)
    check("voice: GPT-Live's sound notes stay out of captions", liveCaption("Sure—checking. [mouth noise] Three") == "Sure—checking. Three")
    check("voice: GPT-Live's silence between turns isn't speech, a tone is", !audible(Data(count: 4800)) && audible(tone) && !audible(Data()))
    do {
        let out44 = AVAudioFormat(standardFormatWithSampleRate: 44100, channels: 2)!
        let outMono = AVAudioFormat(standardFormatWithSampleRate: 44100, channels: 1)!
        let quad = AVAudioFormat(standardFormatWithSampleRate: 44100, channelLayout: AVAudioChannelLayout(layoutTag: kAudioChannelLayoutTag_Quadraphonic)!)
        let m2 = matchedVoiceOutputFormat(inputRate: 48000, outputFormat: out44)
        let m1 = matchedVoiceOutputFormat(inputRate: 48000, outputFormat: outMono)
        let m4 = matchedVoiceOutputFormat(inputRate: 48000, outputFormat: quad)
        check("voice: voice-processing output format matches input rate while keeping channel count/layout",
              m2?.sampleRate == 48000 && m2?.channelCount == 2 && m1?.sampleRate == 48000 && m1?.channelCount == 1
              && m4?.sampleRate == 48000 && m4?.channelCount == 4 && matchedVoiceOutputFormat(inputRate: 0, outputFormat: out44) == nil)
    }
    let sd = UserDefaults(suiteName: "greenlight-selftest-live")!
    sd.removePersistentDomain(forName: "greenlight-selftest-live"); sd.set("eleven", forKey: "speech")
    Speech.switchToLive(sd); let moved = sd.string(forKey: "speech")
    sd.set("eleven", forKey: "speech"); Speech.switchToLive(sd)
    check("voice: ElevenLabs moves to GPT-Live once, and picking it again sticks", moved == "live" && sd.string(forKey: "speech") == "eleven")
    sd.removePersistentDomain(forName: "greenlight-selftest-live")
    check("voice: GPT-Live's socket errors say what to fix", LiveVoice.why(401).contains("key")
          && LiveVoice.why(0, "", NWError.posix(.ECONNREFUSED)).contains("Little Snitch") && LiveVoice.why(429).contains("429")
          && LiveVoice.why(0, "", NWError.posix(.ETIMEDOUT)) == "didn't answer in time" && LiveVoice.why(0, "", NWError.dns(-65554)).contains("online") && LiveVoice.why(0, "", NWError.tls(-9808)).contains("secure")
          && LiveVoice.why(400, "Bad Request") == "refused the connection (400: Bad Request)" && LiveVoice.why(400, "400 Bad Request") == "refused the connection (400: Bad Request)")
    // The socket: HTTP/1.1 only (over HTTP/2, api.openai.com answers the upgrade with Cloudflare's 400 page), RFC 6455 framing
    let hs = String(decoding: wsHandshake(host: "api.openai.com", path: "/v1/live/sessions", key: "sk-test", nonce: "dGhlIHNhbXBsZSBub25jZQ=="), as: UTF8.self)
    check("voice: GPT-Live's socket upgrades over HTTP/1.1 (TLS offers nothing else), with the key as a bearer token",
          liveALPN == ["http/1.1"] && hs.hasPrefix("GET /v1/live/sessions HTTP/1.1\r\nHost: api.openai.com\r\n") && hs.hasSuffix("\r\n\r\n")
          && ["Upgrade: websocket", "Connection: Upgrade", "Sec-WebSocket-Version: 13", "Sec-WebSocket-Key: dGhlIHNhbXBsZSBub25jZQ==", "Authorization: Bearer sk-test"].allSatisfy { hs.contains("\r\n\($0)\r\n") })
    check("voice: a WebSocket accept is the RFC's", wsAccept("dGhlIHNhbXBsZSBub25jZQ==") == "s3pPLMBiTxaQ9kYGzzhZRbK+xOo=")
    // what api.openai.com answered an HTTP/2 upgrade on 2026-11-20, and a bad key over HTTP/1.1
    let cf400 = "<html>\r\n<head><title>400 Bad Request</title></head>\r\n<body>\r\n<center><h1>400 Bad Request</h1></center>\r\n<hr><center>cloudflare</center>\r\n</body>\r\n</html>\r\n"
    let cfReply = Data("HTTP/1.1 400 Bad Request\r\nServer: cloudflare\r\nContent-Type: text/html\r\nContent-Length: \(cf400.utf8.count)\r\n\r\n\(cf400)".utf8)
    let k401 = #"{"error":{"message":"Incorrect API key provided: sk-bogus.","type":"invalid_request_error","code":"invalid_api_key"},"status":401}"#
    let partial = wsReply(cfReply.prefix(30)), whole = wsReply(cfReply), up = wsReply(Data("HTTP/1.1 101 Switching Protocols\r\nSec-WebSocket-Accept: x\r\n\r\n".utf8) + wsFrame(0x1, Data("{}".utf8), mask: nil))
    var upReader = WSReader(); let upFrames = up.map { upReader.feed($0.rest) } ?? []
    check("voice: a refused upgrade's status and reason are read off the reply (Cloudflare's page, OpenAI's message), a 101's frames kept",
          partial == nil && whole?.status == 400 && whole.map { wsBodyDone($0.headers, $0.rest) } == true && whole.map { liveRefusal($0.rest) } == "400 Bad Request"
          && liveRefusal(Data(k401.utf8)) == "Incorrect API key provided: sk-bogus." && !wsBodyDone(["transfer-encoding": "chunked"], Data("5\r\nhello\r\n".utf8))
          && wsBodyDone(["transfer-encoding": "chunked"], Data("5\r\nhello\r\n0\r\n\r\n".utf8))
          && !wsBodyDone(["transfer-encoding": "chunked"], Data("10\r\n\r\n\r\n".utf8)) && unchunk(Data("10\r\n\r\n0\r\n\r\nabcdefghi\r\n0\r\n\r\n".utf8)) == (Data("\r\n0\r\n\r\nabcdefghi".utf8), true)
          && wsReply(Data("HTTP/1.1 502 Bad".utf8) + Data([0xFF]) + Data(" Gateway\r\nX: \u{FF}\r\n\r\n".utf8))?.status == 502
          && liveRefusal(httpBody(["transfer-encoding": "chunked"], Data("\(String(k401.utf8.count / 2, radix: 16))\r\n\(k401.prefix(k401.utf8.count / 2))\r\n\(String(k401.utf8.count - k401.utf8.count / 2, radix: 16))\r\n\(k401.dropFirst(k401.utf8.count / 2))\r\n0\r\n\r\n".utf8)))
             == "Incorrect API key provided: sk-bogus."
          && up?.status == 101 && up?.headers["sec-websocket-accept"] == "x" && upFrames == [WSMessage.text(Data("{}".utf8))])
    do {  // a refusal that says nothing in its body (seen on a MacBook 2026-11-20 as a bare "refused the connection (400)")
        let xe = Data(#"{"error":{"message":"Voice sessions are not enabled for this project.","code":"x"}}"#.utf8).base64EncodedString()
        let emptyRef = LiveVoice.why(400, liveRefusal(Data(), ["server": "cloudflare", "content-type": "text/plain"]), ref: liveReplyRef(["x-request-id": "req_1", "cf-ray": "r"]))
        check("voice: a refusal's reason is never blank: OpenAI's x-error-json header, a blank message's code, an empty reply named by its server, with its request id, a bad key's too (\(emptyRef))",
              liveRefusal(Data(), ["x-error-json": xe]) == "Voice sessions are not enabled for this project."
              && liveRefusal(Data("\r\n".utf8), ["x-error-json": xe]) == "Voice sessions are not enabled for this project."
              && liveRefusal(Data(#"{"error":{"message":"  ","code":"session_rejected"}}"#.utf8)) == "error session_rejected"
              && liveRefusal(Data(#"{"error":{"message":"from the body"}}"#.utf8), ["x-error-json": xe]) == "from the body"
              && liveRefusal(Data()) == "an empty reply" && liveRefusal(Data("Bad Request\n".utf8)) == "Bad Request"
              && emptyRef == "refused the connection (400: an empty reply from cloudflare, text/plain; request req_1)"
              && liveReplyRef(["cf-ray": "abc-EWR"]) == "cf-ray abc-EWR" && liveReplyRef(["cf-ray": "-"]) == nil
              && LiveVoice.why(401, "Incorrect API key", ref: "request req_2") == "refused the OpenAI key (401; request req_2)"
              && liveRefusal(Data(#"{"error":{"message":"","code":" ","type":""}}"#.utf8), ["x-error-json": xe]) == "Voice sessions are not enabled for this project."
              && liveRefusal(Data("<html><title> </title></html>".utf8), ["server": "nginx"]) == "an empty reply from nginx"
              && liveRefusal(Data("<title>\n</title>".utf8)) == "an empty reply"
              && liveRefusal(Data("<HTML><TITLE>Forbidden</TITLE></HTML>".utf8)) == "Forbidden" && liveRefusal(Data(#"<title lang="en"> Blocked </title>"#.utf8)) == "Blocked"
              && LiveVoice.why(400, ".") == "refused the connection (400)"
              && LiveVoice.why(400, "Voice is off.") == "refused the connection (400: Voice is off)"
              && LiveVoice.why(403, "", ref: "request req_3").contains("(403; request req_3)"))
    }
    do {
        let big = Data((0..<70_000).map { UInt8($0 & 0xFF) }), mid = Data(repeating: 7, count: 300)
        var bytes = wsFrame(0x1, Data("hi".utf8)) + wsFrame(0x2, mid) + wsFrame(0x1, big, mask: nil) + wsFrame(0x9, Data("p".utf8))
        bytes += wsFrame(0x1, Data("frag".utf8), fin: false) + wsFrame(0x0, Data("ment".utf8)) + wsFrame(0x8, Data([0x03, 0xE8]) + Data("bye".utf8))
        var r = WSReader(), got = [WSMessage]()
        var i = 0, k = 0
        while i < bytes.count { let n = [1, 3, 7, 1000][k % 4]; k += 1; got += r.feed(bytes.subdata(in: i..<min(bytes.count, i + n))); i += n }  // in odd pieces
        let masked = wsFrame(0x1, Data("hi".utf8), mask: [1, 2, 3, 4])
        var over = WSReader(); _ = over.feed(Data([0x82, 127, 0, 0, 0, 0, 0x7F, 0xFF, 0xFF, 0xFF]))
        check("voice: WebSocket frames survive any split: 7-, 16- and 64-bit lengths, masked or not, fragments joined, pings, a close's code and reason",
              got == [.text(Data("hi".utf8)), .binary(mid), .text(big), .ping(Data("p".utf8)), .text(Data("fragment".utf8)), .close(1000, "bye")]
              && Array(masked) == [0x81, 0x82, 1, 2, 3, 4, UInt8(ascii: "h") ^ 1, UInt8(ascii: "i") ^ 2] && over.broken)
    }
    // the whole socket against a fake server on this Mac: the 400 page, a JSON 401, then an upgrade that sends events, a ping and a close
    do {
        final class Fake {
            let l: NWListener = { let p = NWParameters.tcp; p.requiredLocalEndpoint = .hostPort(host: .ipv4(.loopback), port: .any); return try! NWListener(using: p) }()  // this Mac only: no firewall prompt
            let q = DispatchQueue(label: "fake")
            var reply: (String) -> [Data] = { _ in [] }, requests = [String](), frames = [WSMessage]()
            func set(_ r: @escaping (String) -> [Data]) { q.sync { reply = r } }
            var seen: (requests: [String], frames: [WSMessage]) { q.sync { (requests, frames) } }
            init() { l.newConnectionHandler = { [unowned self] c in c.start(queue: self.q); self.serve(c, Data(), nil) }; l.start(queue: q) }
            func serve(_ c: NWConnection, _ buf: Data, _ r: WSReader?) {
                c.receive(minimumIncompleteLength: 1, maximumLength: 1 << 16) { [unowned self] d, _, done, err in
                    var buf = buf + (d ?? Data()), r = r
                    if r == nil, let h = buf.range(of: Data("\r\n\r\n".utf8)) {
                        let req = String(decoding: buf[..<h.upperBound], as: UTF8.self)
                        self.requests.append(req); buf = Data(buf[h.upperBound...]); r = WSReader()
                        let out = self.reply(req)
                        for (n, o) in out.enumerated() { self.q.asyncAfter(deadline: .now() + 0.05 * Double(n)) { c.send(content: o, completion: .contentProcessed { _ in }) } }
                    }
                    if var rr = r, !buf.isEmpty { self.frames += rr.feed(buf); buf = Data(); r = rr }
                    if done || err != nil { c.cancel() } else { self.serve(c, buf, r) }
                }
            }
        }
        let fake = Fake()
        let w0 = Date(); while fake.l.state != .ready && Date() < w0 + 3 { RunLoop.main.run(until: Date() + 0.02) }
        func session(_ until: @escaping ([LiveEvent]) -> Bool) -> [LiveEvent] {
            let l = LiveVoice(); l.endpoint = ("127.0.0.1", fake.l.port?.rawValue ?? 1, false)
            var evs = [LiveEvent]()
            l.open("sk-test", voice: "cedar") { evs.append($0) }
            let end = Date() + 5; while !until(evs) && Date() < end { RunLoop.main.run(until: Date() + 0.02) }
            l.close(); RunLoop.main.run(until: Date() + 0.1)
            return evs
        }
        let closed = { (e: [LiveEvent]) in e.contains { if case .closed = $0 { return true }; return false } }
        fake.set { _ in [cfReply.prefix(60), cfReply.dropFirst(60)] }  // in two pieces, the head split
        let refused = session(closed)
        fake.set { _ in [Data("HTTP/1.1 401 Unauthorized\r\nContent-Type: application/json\r\nContent-Length: \(k401.utf8.count)\r\n\r\n\(k401)".utf8)] }
        let badKey = session(closed)
        fake.set { _ in [Data("HTTP/1.1 400 Bad Request\r\nServer: cloudflare\r\nContent-Length: 0\r\nx-request-id: req_empty\r\n\r\n".utf8)] }
        let empty400 = session(closed)
        let xe400 = Data(#"{"error":{"message":"Voice sessions are not enabled for this project.","type":"invalid_request_error"}}"#.utf8).base64EncodedString()
        fake.set { _ in [Data("HTTP/1.1 400 Bad Request\r\nContent-Type: text/plain\r\nx-error-json: \(xe400)\r\nx-request-id: req_x\r\nConnection: close\r\n\r\n".utf8)] }  // no length: read to the close
        let header400 = session(closed)
        let audio = Data([1, 0, 2, 0]).base64EncodedString()
        let delta = wsFrame(0x1, Data(#"{"type":"session.output_audio.delta","delta":"\#(audio)"}"#.utf8), mask: nil)
        fake.set { req in
            let n = req.components(separatedBy: "\r\n").first { $0.hasPrefix("Sec-WebSocket-Key: ") }.map { String($0.dropFirst(19)) } ?? ""
            return [Data("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: \(wsAccept(n))\r\n\r\n".utf8)
                    + wsFrame(0x1, Data(#"{"type":"session.started","session":{}}"#.utf8), mask: nil),  // in the 101's own packet
                    delta.prefix(5), delta.dropFirst(5) + wsFrame(0x9, Data("p".utf8), mask: nil), wsFrame(0x8, Data([0x03, 0xE8]), mask: nil)]
        }
        let opened = session(closed)
        RunLoop.main.run(until: Date() + 0.2)
        let (requests, frames) = fake.seen
        let sent = frames.compactMap { if case .text(let d) = $0 { return (try? JSONSerialization.jsonObject(with: d)) as? [String: Any] }; return nil }
        check("voice: GPT-Live's socket says why the server refused it: Cloudflare's 400 page (\(refused)), a bad key (\(badKey))",
              refused == [.closed("refused the connection (400: Bad Request)")] && badKey == [.closed("refused the OpenAI key (401)")])
        check("voice: an empty 400 is named by its server and request id (\(empty400)), a header-only one by OpenAI's x-error-json (\(header400))",
              empty400 == [.closed("refused the connection (400: an empty reply from cloudflare; request req_empty)")]
              && header400 == [.closed("refused the connection (400: Voice sessions are not enabled for this project; request req_x)")])
        check("voice: GPT-Live's socket upgrades over HTTP/1.1, sends session.start once it's up, reads split frames, answers a ping, ends on a close (\(opened), \(requests.count) requests, sent \(sent.compactMap { $0["type"] }), got \(frames.filter { if case .text = $0 { return false }; return true }))",
              requests.count == 5 && requests.allSatisfy { $0.hasPrefix("GET /v1/live/sessions HTTP/1.1\r\n") && $0.contains("\r\nAuthorization: Bearer sk-test\r\n") }
              && opened == [.started, .audio(Data([1, 0, 2, 0])), .closed("closed the connection")]
              && sent.count == 1 && sent.first?["type"] as? String == "session.start" && ((sent.first?["session"] as? [String: Any])?["audio"] as? [String: Any]).flatMap { ($0["output"] as? [String: Any])?["voice"] as? String } == "cedar"
              && frames.contains(.pong) && frames.contains(.close(1000, "")))
        // Pre-upgrade mic buffers must be dropped (not queued into s.queued), so a slow connect never bursts >5 s on 101.
        let framesBefore = fake.seen.frames.count
        fake.set { req in
            let n = req.components(separatedBy: "\r\n").first { $0.hasPrefix("Sec-WebSocket-Key: ") }.map { String($0.dropFirst(19)) } ?? ""
            return [Data(), Data(), Data(),
                    Data("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: \(wsAccept(n))\r\n\r\n".utf8)
                    + wsFrame(0x1, Data(#"{"type":"session.started","session":{}}"#.utf8), mask: nil)]
        }
        let ml = LiveVoice(); ml.endpoint = ("127.0.0.1", fake.l.port?.rawValue ?? 1, false)
        let micChunk = AVAudioPCMBuffer(pcmFormat: ml.fmt, frameCapacity: 2400)!
        micChunk.frameLength = 2400
        var mEvs = [LiveEvent]()
        ml.open("sk-test", voice: "cedar") { mEvs.append($0) }
        for _ in 0..<3 { ml.mic(micChunk) }  // before 101 arrives: must be dropped
        let mEnd = Date() + 5; while !mEvs.contains(.started) && Date() < mEnd { RunLoop.main.run(until: Date() + 0.02) }
        ml.mic(micChunk)  // after upgrade: must be sent
        RunLoop.main.run(until: Date() + 0.15)
        ml.close(); RunLoop.main.run(until: Date() + 0.1)
        let micSent = fake.seen.frames.dropFirst(framesBefore).compactMap { frame -> String? in
            guard case .text(let d) = frame, let o = try? JSONSerialization.jsonObject(with: d) as? [String: Any] else { return nil }
            return o["type"] as? String
        }
        check("voice: GPT-Live drops mic audio before upgrade and sends it once up (\(micSent))",
              mEvs.contains(.started) && micSent.filter { $0 == "session.input_audio.append" }.count == 1 && micSent.first == "session.start")
        fake.l.cancel()
    }
    do {  // the OpenAI key: Settings' (Keychain) first, else OPENAI_API_KEY from the app's environment, else the login shell's
        let dir = FileManager.default.temporaryDirectory.appendingPathComponent("greenlight-shell-\(getpid())")
        try? FileManager.default.createDirectory(at: dir, withIntermediateDirectories: true)
        let sh = dir.appendingPathComponent("sh"), slow = dir.appendingPathComponent("slow"), held = dir.appendingPathComponent("held")
        try? "#!/bin/sh\necho 'rc noise'\nOPENAI_API_KEY='sk-shell'\neval \"$2\"\necho trailing\n".write(to: sh, atomically: true, encoding: .utf8)
        try? "#!/bin/sh\ntrap '' TERM\nsleep 30\n".write(to: slow, atomically: true, encoding: .utf8)  // ignores SIGTERM, as an interactive shell does
        try? "#!/bin/sh\nsleep 4 &\nOPENAI_API_KEY='sk-held'\neval \"$2\"\nsleep 4\n".write(to: held, atomically: true, encoding: .utf8)  // a prompt helper holding stdout
        for f in [sh, slow, held] { try? FileManager.default.setAttributes([.posixPermissions: 0o755], ofItemAtPath: f.path) }
        let fromShell = shellVariable("OPENAI_API_KEY", shell: sh.path), s0 = Date()
        let hung = shellVariable("OPENAI_API_KEY", shell: slow.path, timeout: 0.5), hungFor = Date().timeIntervalSince(s0), h0 = Date()
        let fromHeld = shellVariable("OPENAI_API_KEY", shell: held.path), heldFor = Date().timeIntervalSince(h0)
        let leftover = { () -> String in let p = Process(), o = Pipe(); p.executableURL = URL(fileURLWithPath: "/bin/ps"); p.arguments = ["-axo", "args"]; p.standardOutput = o
            try? p.run(); let d = o.fileHandleForReading.readDataToEndOfFile(); p.waitUntilExit(); return String(decoding: d, as: UTF8.self) }()
        let killed = !leftover.contains(slow.path)
        let saved = envKeyRead, savedUnanswered = envKeyUnanswered, savedStarted = envKeyStarted
        keyLock.lock(); let savedChain = keys["openai"]; keys["openai"] = .some(nil); keyLock.unlock()
        envKeyRead = (false, nil); envKeyUnanswered = false; envKeyStarted = false
        let fromEnv = environmentOpenAIKey(["OPENAI_API_KEY": " sk-env\n", "SHELL": slow.path]), viaEnv = openAIKey()
        envKeyRead = (false, nil); envKeyUnanswered = false
        let viaShell = environmentOpenAIKey(["OPENAI_API_KEY": "", "SHELL": sh.path]), cached = environmentOpenAIKey(["OPENAI_API_KEY": "sk-later"])
        envKeyRead = (false, nil); envKeyUnanswered = false
        let none = environmentOpenAIKey(["SHELL": "/usr/bin/true"]), noKey = openAIKey(), noneSource = openAIKeySource()
        envKeyRead = (false, nil); envKeyUnanswered = false
        let unanswered = environmentOpenAIKey(["SHELL": dir.appendingPathComponent("missing").path])
        let cachedUnanswered = cachedOpenAIKey()
        let retried = environmentOpenAIKey(["SHELL": sh.path]), retryKept = environmentOpenAIKey(["SHELL": "/usr/bin/true"])
        envKeyRead = (true, nil); envKeyUnanswered = true; envKeyStarted = false
        let peekRetry = peekEnvironmentOpenAIKey()  // timed-out boot read: triggers one async retry, returns .none while loading
        envKeyQueue.sync {}
        let peekSettled = peekEnvironmentOpenAIKey()  // once answered, returns .some(...)
        envKeyRead = (true, nil); envKeyUnanswered = true; envKeyStarted = true
        let peekNoLoop = peekEnvironmentOpenAIKey()  // already retried once: returns .some(nil) instead of looping
        envKeyRead = (true, "sk-env"); envKeyUnanswered = false
        let cachedResolved = cachedOpenAIKey()
        keyLock.lock(); keys["openai"] = .some(" sk-chain\n"); keyLock.unlock()
        let chainFirst = openAIKey(), chainSource = openAIKeySource()
        keyLock.lock(); keys["openai"] = .some(nil); keyLock.unlock()
        let envSource = openAIKeySource()
        keyLock.lock(); keys["openai"] = savedChain; keyLock.unlock()
        envKeyRead = saved; envKeyUnanswered = savedUnanswered; envKeyStarted = savedStarted
        try? FileManager.default.removeItem(at: dir)
        check("voice: the OpenAI key is Settings' first, else OPENAI_API_KEY (the app's environment, else the login shell's, read once; a hung shell is killed at the timeout and read again next time, a prompt helper holding the pipe doesn't hold up the read), trimmed (\(chainSource) / \(envSource) / \(noneSource))",
              fromShell == "sk-shell" && hung == .none && hungFor < 3 && unanswered == nil && cachedUnanswered == .none && retried == "sk-shell" && retryKept == "sk-shell"
              && peekRetry == .none && peekSettled != .none && peekNoLoop == .some(nil) && cachedResolved == .some("sk-env")
              && killed && fromHeld == "sk-held" && heldFor < 2 && fromEnv == "sk-env" && viaEnv == "sk-env" && viaShell == "sk-shell" && cached == "sk-shell"
              && none == nil && noKey == nil && noneSource.hasPrefix("No key") && chainFirst == "sk-chain" && chainSource.contains("Keychain") && envSource.contains("OPENAI_API_KEY"))
    }
    // Settings' voice preview: a session of its own that speaks first, played from the first speech to the quiet after it
    let ps = liveStart(voice: "vesper", instructions: livePreviewRule)["session"] as? [String: Any]
    check("voice: a GPT-Live preview starts in the picked voice, told to say the line first; voice mode keeps its own rule",
          (ps?["instructions"] as? String)?.contains("say exactly: Hello. This is how I sound.") == true
          && ((ps?["audio"] as? [String: Any])?["output"] as? [String: Any])?["voice"] as? String == "vesper"
          && (liveStart(voice: "cedar")["session"] as? [String: Any])?["instructions"] as? String == liveRule)
    var pt = PreviewTrack(), steps = [Bool]()
    let quiet = { (secs: Double) in Data(count: Int(secs * 48000)) }
    for d in [quiet(1), tone, quiet(0.5), quiet(0.4)] { let r = pt.take(d); steps += [r.play, r.done] }
    var cap = PreviewTrack(), capAt = 0
    for i in 1...10 where capAt == 0 { if cap.take(tone).done { capAt = i } }
    check("voice: a preview skips the silence before the line, plays it, ends after 0.8 s of quiet or 8 s in all (\(steps), cap at \(capAt) s)",
          steps == [false, false, true, false, true, false, true, true] && capAt == 8)
    let pv = LivePreview()
    var keyReads = [String](), pick = ""
    let readKey = { () -> String? in keyReads.append(pick); return nil }
    pv.play("cedar", voiceOn: true, muted: false, settle: 0, key: readKey)
    let onSkip = pv.phase, onHint = pv.hint ?? ""
    pv.play("cedar", voiceOn: false, muted: true, settle: 0, key: readKey)
    let muteSkip = pv.phase
    RunLoop.main.run(until: Date() + 0.1)
    check("voice: no preview while voice mode is on or the Mac is muted, and no key read or session for it",
          { if case .skipped = onSkip { return onHint.contains("Voice mode is on") }; return false }()
          && { if case .skipped(let w) = muteSkip { return w.contains("muted") }; return false }() && keyReads.isEmpty && pv.opened == 0)
    pick = "cedar"; pv.play("cedar", voiceOn: false, muted: false, settle: 0.1, key: readKey)
    pick = "vesper"; pv.play("vesper", voiceOn: false, muted: false, settle: 0.1, key: readKey)
    let loadingPhase = pv.phase
    RunLoop.main.run(until: Date() + 0.4)
    check("voice: picking twice quickly previews only the last pick, and a missing key says so (\(pv.hint ?? "-"))",
          loadingPhase == .loading("vesper") && keyReads == ["vesper"] && pv.opened == 0
          && { if case .failed("vesper", let w) = pv.phase { return w.contains("OpenAI key") }; return false }())
    pv.play("juni", voiceOn: false, muted: false, settle: 0.1, key: readKey); pv.stop()
    RunLoop.main.run(until: Date() + 0.3)
    check("voice: Stop before the preview starts reads no key and leaves nothing playing", keyReads == ["vesper"] && pv.phase == .idle && !pv.busy)
    do {  // stale notes: voice mode ending clears only its own, a saved key only a failure
        let sp = LivePreview.shared, vm = Voice()
        sp.play("cedar", voiceOn: true, muted: false, settle: 0, key: readKey); vm.stopAll()
        let voiceOnCleared = sp.phase == .idle
        sp.play("cedar", voiceOn: false, muted: true, settle: 0, key: readKey); vm.stopAll(); sp.keyChanged("openai", to: "sk-new")
        let mutedKept = { if case .skipped(let w) = sp.phase { return w.contains("muted") }; return false }()
        sp.play("cedar", voiceOn: false, muted: false, settle: 0, key: readKey); RunLoop.main.run(until: Date() + 0.1)
        let failedNote = sp.hint ?? ""; vm.stopAll()
        sp.keyChanged("openai", to: ""); sp.keyChanged("elevenlabs", to: "xi-new")
        let failKept = sp.hint == failedNote
        sp.keyChanged("openai", to: "sk-new")
        let failCleared = sp.phase == .idle
        let reads0 = keyReads.count
        sp.play("juni", voiceOn: false, muted: false, settle: 0.2, key: readKey); sp.keyChanged("openai", to: ""); sp.keyChanged("elevenlabs", to: "xi-new")
        let loadingKept = sp.phase == .loading("juni")
        sp.keyChanged("openai", to: "sk-new")  // before it reads a key; the live check below covers one already asking
        RunLoop.main.run(until: Date() + 0.4)
        let loadingStopped = sp.phase == .idle && keyReads.count == reads0
        sp.play("cedar", voiceOn: false, muted: false, settle: 0, key: readKey); RunLoop.main.run(until: Date() + 0.1)
        sp.keyChanged("openai", to: "", hasFallback: true)
        let fallbackFailCleared = sp.phase == .idle
        let reads1 = keyReads.count
        sp.play("juni", voiceOn: false, muted: false, settle: 0.2, key: readKey)
        sp.keyChanged("openai", to: "", hasFallback: true)
        RunLoop.main.run(until: Date() + 0.4)
        let fallbackLoadingStopped = sp.phase == .idle && keyReads.count == reads1
        check("voice: voice mode ending clears only its own preview note; saving an OpenAI key (or removing it with an env fallback) clears a failure or a preview still starting, removing it without a fallback or another key nothing (\(failedNote))",
              voiceOnCleared && mutedKept && failKept && failedNote.contains("didn’t let Greenlight read it") && failCleared && loadingKept && loadingStopped && fallbackFailCleared && fallbackLoadingStopped)
    }
}

/// Deterministic VoiceEngine.swift unit tests (Speech.elevenWhy, Voice state machine, GPT-Live handlers, LivePreview).
func runVoiceEngineUnitTests(check: (String, Bool) -> Void) {
    defer { sshOverride = nil }
    sshOverride = { _, _, _, onLine, onExit in
        onLine(#"{"kind":"table","title":"Board","columns":["WS"],"rows":[["a"]]}"#)
        onExit(0)
        return Process()
    }

    // 1. Speech.elevenWhy across all status codes & URLErrors
    let e401 = Speech.elevenWhy(401, Data(#"{"detail":{"message":"bad key"}}"#.utf8), nil, voice: "v")
    let e402 = Speech.elevenWhy(402, Data(#"{"detail":"no credits"}"#.utf8), nil, voice: "v")
    let e404 = Speech.elevenWhy(404, nil, nil, voice: "sarah")
    let e429 = Speech.elevenWhy(429, nil, nil, voice: "v")
    let e200 = Speech.elevenWhy(200, nil, nil, voice: "v")
    let e0 = Speech.elevenWhy(0, nil, nil, voice: "v")
    let e500 = Speech.elevenWhy(500, Data("oops".utf8), nil, voice: "v")
    let eTimeout = Speech.elevenWhy(0, nil, URLError(.timedOut), voice: "v")
    let eNet = Speech.elevenWhy(0, nil, URLError(.notConnectedToInternet), voice: "v")
    check("voice: Speech.elevenWhy classifies all HTTP and URLError failure modes",
          e401.1 && e401.0.contains("401") && e402.1 && e402.0.contains("402") && e404.1 && e404.0.contains("sarah")
          && !e429.1 && e429.0.contains("429") && !e200.1 && !e0.1 && !e500.1 && e500.0.contains("500")
          && !eTimeout.1 && eTimeout.0.contains("in time") && !eNet.1 && eNet.0.contains("Little Snitch"))

    // 2. Speech.data branches (kokoro not ready, live mid-conversation, eleven stuck, default)
    let sp = Speech.shared
    let savedKind = ud.string(forKey: "speech")
    defer { ud.set(savedKind, forKey: "speech"); sp.stuck = nil; sp.status = "" }
    ud.set("kokoro", forKey: "speech"); sp.ready = false; sp.status = ""
    let kokoroNil = sp.data("hi") == nil && sp.status.contains("still loading")
    ud.set("live", forKey: "speech")
    let liveNil = sp.data("hi") == nil && sp.status.contains("turn voice mode off and on")
    ud.set("eleven", forKey: "speech"); sp.stuck = "No credits"
    let stuckNil = sp.data("hi") == nil && sp.status == "No credits"
    ud.set("apple", forKey: "speech")
    let appleNil = sp.data("hi") == nil && sp.buffer(Data([1])) == nil
    check("voice: Speech.data handles kokoro-loading, live-mid-session, stuck eleven, and empty buffer",
          kokoroNil && liveNil && stuckNil && appleNil)

    // 3. Voice state machine: began, status, stage, live, finished, failed, fellBack, hush, run, onLive, handOff, liveAudio
    let c = Core(session: -9012)
    defer {
        try? FileManager.default.removeItem(at: c.transcriptFile)
        try? FileManager.default.removeItem(at: c.questionsURL)
    }
    let v = c.voice
    v.on = true; v.isLive = true
    v.onLive(.started)
    v.onLive(.heard(" What is"))
    v.onLive(.heard(" status?"))
    let heardText = v.heard
    v.handOff("del-1")
    let handedOff = v.delegation == "del-1" && v.heard.isEmpty && v.lastHeard == "What is status?"
    v.liveBuf = []; v.awaiting = nil
    v.say("Three MRs are ready.", filler: false)
    v.flushLive()
    let awaitingCue = v.awaiting == "three mrs"
    v.onLive(.said(" Sure. Three MRs are ready. [click]"))
    let cueCleared = v.awaiting == nil && !v.caption.contains("[click]")
    // Audio: unattached player never crashes; attached player starts speaking on loud tone and stops after >0.8s quiet
    let tone = (0..<2400).map { Int16(10000 * sin(Double($0) / 10)) }.withUnsafeBytes { Data($0) }
    v.liveAudio(tone)  // unattached: must be a safe no-op, not SIGABRT
    attachOfflinePlayer(v)
    v.liveAudio(tone)
    let startedSpeaking = v.speaking == 1
    v.liveAudio(Data(count: 48000))  // 1.0 s of silence
    let endedSpeaking = v.speaking == 0 && v.newCaption
    v.onLive(.failed("rate_limit", "slow down"))
    v.onLive(.failed("rate_limit", "slow down"))  // deduped
    let liveErrCount = c.msgs.filter { $0.text == "GPT-Live: slow down" }.count
    v.fellBack("no credits"); v.fellBack("no credits")  // deduped
    let fbCount = c.msgs.filter { $0.text.contains("no credits") }.count
    v.heard = "what's red"; v.caption = "Two MRs are red."
    let capOnShows = Live(v: v, c: c).heard == "what's red" && Live(v: v, c: c).said == "Two MRs are red."
    v.run(.captions(false))
    let capOff = !v.captions && Live(v: v, c: c).heard.isEmpty && Live(v: v, c: c).said.isEmpty  // both lines go, not just the flag
    v.run(.captions(true))
    v.heard = ""; v.caption = ""
    let r = Run("Check CI"); r.spoken = true; c.pucks = [["name": "a", "state": "needs"]]
    v.began(r)
    v.status("Scanning")
    v.stage(#"{"chart":"bar","labels":["a"],"series":[{"values":[1]}]}"#)
    v.chiefDrew = false
    v.stage("<b>ok</b>")
    v.live(r)
    v.finished(Staged(text: "All green.", stage: nil, end: false), "All green.")
    v.failed("Stopped.")
    v.onLive(.closed("expired"))
    let closedStopped = !v.on && c.msgs.last?.text.contains("ran out of time") == true
    v.freshEngine()
    _ = outputMuted()

    // 4. Non-live voice flows: partial (barge-in & turn), run(.undo/.stop/.cancel/.reset/.bye), live >300 chars, finished(end:true)
    v.on = true; v.isLive = false; v.vp = true; v.speaking = 1; v.lastSpoken = "Three MRs are ready"
    v.partial("wait hold on")  // triggers barge-in hush()
    let bargedIn = v.speaking == 0 && v.heard == "wait hold on"
    v.vp = false  // forced on above without opening the mic: left on, stopAll() opens inputNode to undo it, minutes in coreaudiod on a headless runner
    v.heard = "captions off"; v.turn()
    let turnRanCmd = !v.captions
    v.run(.captions(true))
    v.heard = "park #42"; v.turn()
    v.run(.undo)
    v.run(.reset)
    let longRun = Run("Tell me everything")
    longRun.live = String(repeating: "Everything looks green today. ", count: 14) + "\n```stage\n<p>hi</p>\n```"
    v.on = true; v.isLive = false; v.muted = false; v.chiefDrew = false
    v.live(longRun)
    v.finished(Staged(text: "Goodbye now.", stage: nil, end: true), "Goodbye now.")
    v.run(.bye)

    // 5. Speech.kokoro binary pipe round-trip + EOF error recovery
    do {
        let inPipe = Pipe(), outPipe = Pipe()
        let pcm = Data([1, 0, 2, 0, 3, 0, 4, 0])
        var lenLE = UInt32(pcm.count).littleEndian
        let frame = Data(bytes: &lenLE, count: 4) + pcm
        outPipe.fileHandleForWriting.write(frame)
        try? outPipe.fileHandleForWriting.close()
        sp.kin = inPipe.fileHandleForWriting; sp.kout = outPipe.fileHandleForReading; sp.ready = true
        let gotPCM = sp.kokoro("hello")
        let afterEOF = sp.kokoro("second")  // hits EOF -> resets ready & sets status
        try? inPipe.fileHandleForReading.close()
        sp.stop()
        check("voice: Speech.kokoro reads length-prefixed PCM and recovers cleanly on EOF",
              gotPCM == pcm && afterEOF == nil)
    }
    runVoicePipelineReliabilityTests(check: check)

    // 6. LivePreview full playback & refusal paths against loopback fake WebSocket server
    do {
        let lp = LivePreview(manualRender: true)
        let toneBig = (0..<2400).map { Int16(12000 * sin(Double($0) / 10)) }.withUnsafeBytes { Data($0) }
        final class PreviewFake {
            let l: NWListener = { let p = NWParameters.tcp; p.requiredLocalEndpoint = .hostPort(host: .ipv4(.loopback), port: .any); return try! NWListener(using: p) }()
            let q = DispatchQueue(label: "p-fake")
            var reply: (String) -> [Data] = { _ in [] }
            init() { l.newConnectionHandler = { [unowned self] c in c.start(queue: self.q); self.serve(c, Data()) }; l.start(queue: q) }
            func serve(_ c: NWConnection, _ buf: Data) {
                c.receive(minimumIncompleteLength: 1, maximumLength: 65536) { [unowned self] d, _, done, err in
                    let b = buf + (d ?? Data())
                    if let h = b.range(of: Data("\r\n\r\n".utf8)) {
                        let req = String(decoding: b[..<h.upperBound], as: UTF8.self)
                        for (i, o) in self.reply(req).enumerated() {
                            self.q.asyncAfter(deadline: .now() + 0.03 * Double(i)) { c.send(content: o, completion: .contentProcessed { _ in }) }
                        }
                        return
                    }
                    if !done && err == nil { self.serve(c, b) }
                }
            }
        }
        let pf = PreviewFake()
        let w0 = Date(); while pf.l.state != .ready && Date() < w0 + 3 { RunLoop.main.run(until: Date() + 0.02) }
        pf.reply = { req in
            let n = req.components(separatedBy: "\r\n").first { $0.hasPrefix("Sec-WebSocket-Key: ") }.map { String($0.dropFirst(19)) } ?? ""
            let a1 = wsFrame(0x1, Data(#"{"type":"session.output_transcript.delta","delta":"Hello."}"#.utf8), mask: nil)
            let a2 = wsFrame(0x1, Data(#"{"type":"session.output_audio.delta","delta":"\#(toneBig.base64EncodedString())"}"#.utf8), mask: nil)
            let a3 = wsFrame(0x1, Data(#"{"type":"session.output_audio.delta","delta":"\#(Data(count: 48000).base64EncodedString())"}"#.utf8), mask: nil)
            return [Data("HTTP/1.1 101 Switching Protocols\r\nUpgrade: websocket\r\nConnection: Upgrade\r\nSec-WebSocket-Accept: \(wsAccept(n))\r\n\r\n".utf8) + a1, a2, a3]
        }
        lp.testEndpoint = ("127.0.0.1", pf.l.port?.rawValue ?? 1, false)
        lp.play("cedar", voiceOn: false, muted: false, settle: 0, key: { "sk-test" })
        let end = Date() + 5
        while lp.busy && Date() < end { RunLoop.main.run(until: Date() + 0.02) }
        let volume = lp.testVolume, finalPhase = lp.phase, playedCount = lp.played, scheduledCount = lp.scheduled, previewHint = lp.hint ?? ""
        check("voice: LivePreview's engine is silent under --unittest (\(String(describing: volume)))", volume == 0)
        check("voice: LivePreview streams audio, tracks speech-to-silence, and finishes cleanly (\(finalPhase), \(playedCount)/\(scheduledCount) / \(previewHint))",
              lp.said.contains("Hello.") && finalPhase == .played("cedar") && scheduledCount > 0 && playedCount == scheduledCount)
        lp.stop(); pf.l.cancel()

        // Refusal 401 path on LivePreview
        let pf2 = PreviewFake()
        let w1 = Date(); while pf2.l.state != .ready && Date() < w1 + 3 { RunLoop.main.run(until: Date() + 0.02) }
        pf2.reply = { _ in [Data("HTTP/1.1 401 Unauthorized\r\nContent-Length: 0\r\n\r\n".utf8)] }
        let lp2 = LivePreview(manualRender: true)
        lp2.testEndpoint = ("127.0.0.1", pf2.l.port?.rawValue ?? 1, false)
        lp2.play("vesper", voiceOn: false, muted: false, settle: 0, key: { "sk-bad" })
        let end2 = Date() + 4
        while lp2.busy && Date() < end2 { RunLoop.main.run(until: Date() + 0.02) }
        let refused401 = lp2.hint?.contains("401") == true
        lp2.stop(); pf2.l.cancel()
        check("voice: LivePreview surfaces 401 refusal in hint", refused401)
    }

    // 7. Non-live say/play/fallback, openLive missing key, onLive pre-up failure, run(.stop/.cancel/.undo), Speech.test & warm
    do {
        v.on = true; v.isLive = false; v.muted = false
        attachOfflinePlayer(v)
        ud.set("eleven", forKey: "speech"); sp.stuck = "No credits"
        v.say("Fallback test line.", filler: false)
        v.say("Filler line.", filler: true)
        RunLoop.main.run(until: Date() + 0.15)
        ud.set("apple", forKey: "speech")
        v.say("Apple line.", filler: false)
        RunLoop.main.run(until: Date() + 0.1)
        // Speech.test when kind == apple returns "No audio"
        var testErr: String?
        sp.test("Hi") { testErr = $0 }
        let te = Date() + 2; while testErr == nil && Date() < te { RunLoop.main.run(until: Date() + 0.02) }
        // Voice openLive with no key + onLive pre-up failure + close_requested + .other
        let savedEnv = envKeyRead, savedU = envKeyUnanswered; envKeyRead = (true, nil); envKeyUnanswered = false
        keyLock.lock(); let savedK = keys["openai"]; keys["openai"] = .some(nil); keyLock.unlock()
        v.on = true; v.isLive = true; v.liveUp = false
        v.openLive()
        let noKeyStopped = !v.on
        v.on = true; v.isLive = true; v.liveUp = false
        v.onLive(.other)
        v.onLive(.failed("bad_voice", "voice unavailable"))
        let preUpStopped = !v.on
        v.on = true; v.isLive = true
        v.onLive(.closed("close_requested"))
        keyLock.lock(); keys["openai"] = savedK; keyLock.unlock(); envKeyRead = savedEnv; envKeyUnanswered = savedU
        // Voice.run(.cancel) with pending toast + .stop while chief running + toggle while starting
        c.toasts = [DwimToast(text: "Pending launch", pending: true)]
        v.run(.cancel)
        let pendingCancelled = !c.toasts.contains { $0.pending }
        v.starting = true; v.toggle()
        let cancelledStart = !v.starting
        // Voice.show, look switch after stageWeb load, Speech.warm branches, LiveVoice.why fallback
        v.on = true; v.isLive = false
        v.show(["kind": "list", "title": "Board", "items": []])
        v.look = looks[0]; v.look = looks[1]
        c.run = Run("busy"); v.run(.stop); c.run = nil
        c.toasts = [DwimToast(text: "Done", undo: "u-9")]; v.run(.undo)
        for k in ["live", "eleven", "kokoro", "apple"] {
            ud.set(k, forKey: "speech")
            sp.warm()
        }
        RunLoop.main.run(until: Date() + 0.1)
        let whyOther = LiveVoice.why(0, "", NSError(domain: "x", code: 1))
        let whyNil = LiveVoice.why(0, "", nil)
        let why404 = LiveVoice.why(404, "missing")
        v.freshEngine()
        check("voice: fallback say/play, Speech.test, openLive no-key, pre-up fail, warm, and cancel/toggle paths",
              testErr == "No audio" && noKeyStopped && preUpStopped && pendingCancelled && cancelledStart
              && whyOther.contains("lost") && whyNil == "lost the connection" && why404.contains("404"))
        // Voice.finished and failed clear chiefDrew so subsequent watch/checkIn turns (which skip began()) still update the stage
        v.on = true; v.isLive = false; v.chiefDrew = false
        v.finished(staged("Turn 1.\n[screen]\n- a"), "Turn 1.", detail: "- a")
        let clearedAfterScreen = !v.chiefDrew, seqBeforeWatch = v.drawSeq
        v.finished(staged("Watch turn.\n[screen]\n- b"), "Watch turn.", detail: "- b")
        let watchDrewStage = v.drawSeq > seqBeforeWatch && !v.chiefDrew
        v.chiefDrew = true; v.failed("Stopped."); v.hush()
        check("voice: finished and failed clear chiefDrew so subsequent watch/checkIn turns still draw the stage",
              clearedAfterScreen && watchDrewStage && !v.chiefDrew)
        // issue 208: a turn leaves `stage` events: the held card or skeleton (the app's) at its start, then Chief's text, timed from the start
        let tr = Run("trail?"); c.run = tr; v.on = true; v.isLive = false
        v.began(tr); v.finished(staged("Two.\n[screen]\n- a"), "Two.", detail: "- a"); c.run = nil
        Diag.q.sync {}
        let trail = ((try? String(contentsOf: Diag.url, encoding: .utf8)) ?? "").split(separator: "\n")
            .compactMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] }.filter { $0["kind"] as? String == "stage" }
        let turnEvents = trail.filter { $0["turn"] as? Int == v.turnNo }
        check("voice: a turn's stage draws go to the trail as tokens and numbers: draw, by, turn, n, at (issue 208)",
              turnEvents.count == 2 && turnEvents[0]["draw"] as? String == "hold" && turnEvents[0]["by"] as? String == "app"
              && turnEvents[0]["n"] as? Int == 1 && turnEvents[1]["draw"] as? String == "text" && turnEvents[1]["by"] as? String == "chief"
              && turnEvents[1]["n"] as? Int == 2 && (turnEvents[1]["at"] as? Double).map { $0 >= 0 && $0 < 5 } == true
              && turnEvents.allSatisfy { $0["card"] == nil && $0["dropped"] == nil } && v.turnAt == nil
              && trail.contains { $0["by"] as? String == "app" && $0["card"] as? String == "list" && $0["turn"] == nil && $0["n"] == nil })  // v.show's Board card above: between turns
        // a card asked between turns stays untimed, even when it lands after a turn begins
        let lateMark = v.turnMark
        v.put("stage.spec", [["kind": "table"]], by: "fast", mark: lateMark)
        c.run = tr; v.began(tr); c.run = nil
        v.put("stage.spec", [["kind": "stat"]], by: "fast", mark: lateMark)
        Diag.q.sync {}
        let late = ((try? String(contentsOf: Diag.url, encoding: .utf8)) ?? "").split(separator: "\n")
            .compactMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] }.filter { $0["by"] as? String == "fast" }
        check("voice: a stage card asked between turns stays untimed, even after a turn begins (issue 208)",
              lateMark.at == nil && late.count == 2  // the turn above had ended: turnAt is cleared, so neither carries a turn
              && late.allSatisfy { $0["turn"] == nil && $0["at"] == nil })
        let m2: (turn: Int, at: Date?) = (v.turnNo, Date() - 10)  // asked 10 s into this turn's clock
        v.put("stage.spec", [["kind": "table"]], by: "fast", mark: m2)  // asked in this turn, which is still running
        c.run = tr; v.began(tr); c.run = nil
        v.put("stage.spec", [["kind": "diff"]], by: "fast", mark: m2)  // lands after the next turn began
        Diag.q.sync {}
        let late2 = ((try? String(contentsOf: Diag.url, encoding: .utf8)) ?? "").split(separator: "\n")
            .compactMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] }.filter { $0["by"] as? String == "fast" }.suffix(2)
        check("voice: a card asked in one turn and landing in the next stays in its own turn, with no place in the new one (issue 208)",
              late2.count == 2 && late2.allSatisfy { $0["turn"] as? Int == m2.turn && ($0["at"] as? Double ?? 0) >= 10 }
              && late2.first?["n"] != nil && late2.last?["n"] == nil && v.turnNo == m2.turn + 1)
        v.turnAt = nil
        // issue 208 phase 1: the [screen] text streams to the stage while it's written: its first part at once (Chief's, so Haiku's
        // card doesn't land, and once in the trail), later parts coalesced to the newest; the turn's end closes the stream
        func waitStreamDrain(_ timeout: Double = 2.0) {
            let end = Date() + timeout
            while (v.streamDue || v.streamNext != nil) && Date() < end { RunLoop.main.run(until: min(end, Date() + 0.005)) }
        }
        let sm = Run("stream?"); c.run = sm; v.on = true; v.isLive = false; v.began(sm)
        sm.live = "Two need you.\n[screen]\n- one"; v.live(sm)
        let firstOut = v.streamed && v.chiefDrew && v.streamDue
        waitStreamDrain()
        sm.live = "Two need you.\n[screen]\n- one\n- two"; v.live(sm)
        sm.live = "Two need you.\n[screen]\n- one\n- two\n- three\nOpt"; v.live(sm)
        let coalesced = (v.streamNext?["md"] as? String) == "- one\n- two\n- three" && v.streamNext?["live"] as? Bool == true
            && v.streamNext?["lead"] as? String == "Two need you."
        waitStreamDrain()
        let sent = v.streamNext == nil && !v.streamDue
        v.finished(staged(sm.live + "ions: merge | wait"), "Two need you.", detail: "- one\n- two\n- three"); c.run = nil
        Diag.q.sync {}
        let streamEvents = ((try? String(contentsOf: Diag.url, encoding: .utf8)) ?? "").split(separator: "\n")
            .compactMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] }.filter { $0["turn"] as? Int == v.turnNo }
        check("voice: the [screen] text streams to the stage as it's written, coalesced, then the turn's end closes it (issue 208)",
              firstOut && coalesced && sent && !v.streamed
              && streamEvents.map { "\($0["draw"] ?? "")/\($0["live"] ?? false)" } == ["hold/false", "text/1", "text/false"])
        // a ```stage block outranks the stream: no [screen] text is streamed over it, and a stopped turn's send doesn't land
        let sb = Run("block?"); c.run = sb; v.began(sb)
        sb.live = "Here.\n```stage\n{\"title\":\"x\",\"items\":[\"a\"]}\n```\n[screen]\n- a"; v.live(sb)
        let blockWins = !v.streamed && v.chiefDrew
        let sf = Run("fail?"); c.run = sf; v.began(sf); sf.live = "Hi.\n[screen]\n- a"; v.live(sf)
        v.live(sf); v.failed("Stopped."); let stopped = !v.streamed && v.streamNext == nil
        c.run = nil; v.hush()
        // a ```stage block that closes after the [screen] text began streaming still takes the stage, and finished() leaves it
        let sl = Run("late block?"); c.run = sl; v.began(sl)
        sl.live = "Here.\n[screen]\n- a"; v.live(sl); let lateStreamed = v.streamed
        sl.live = "Here.\n[screen]\n- a\n```stage\n{\"title\":\"x\",\"items\":[\"a\"]}\n```"; v.live(sl)
        let lateBlockWins = lateStreamed && !v.streamed && v.chiefDrew
        let seqAfterBlock = v.drawSeq
        v.finished(staged(sl.live), "Here.", detail: "- a"); let blockKept = v.drawSeq == seqAfterBlock
        // a streamed block replaced by a later one (text_reset) ends its stream, so the turn's end draws as if it never streamed
        let sr2 = Run("reset?"); c.run = sr2; v.began(sr2); sr2.live = "Note.\n[screen]\n- x"; v.live(sr2)
        v.textReset(); let resetEnds = !v.streamed && !v.chiefDrew && v.streamLast == nil
        c.run = nil; v.hush()
        check("voice: a stage block outranks the streamed text, even one closing after it, and a failed turn ends its stream (issue 208)",
              blockWins && stopped && lateBlockWins && blockKept)
        // a turn that ends with a send pending doesn't hold up the next turn's first part, and its own send never lands
        let s1 = Run("one?"); c.run = s1; v.began(s1); s1.live = "A.\n[screen]\n- a"; v.live(s1); s1.live += "\n- b"; v.live(s1)
        v.finished(staged(s1.live), "A.", detail: "- a\n- b")
        let s2 = Run("two?"); c.run = s2; v.began(s2); s2.live = "B.\n[screen]\n- c"; v.live(s2)
        let nextTurnOut = v.streamed && v.streamDue && v.streamNext?["md"] as? String == "- c"
        waitStreamDrain()
        let firstSent = v.streamNext == nil && v.streamed
        c.run = nil; v.hush(); v.endStream()
        check("voice: a replaced text block's stream ends, its turn drawing again at the end (issue 208)", resetEnds)
        check("voice: a turn ending with a stream send pending doesn't hold up the next turn's first part (issue 208)", nextTurnOut && firstSent)
        check("voice: a streaming [screen] text holds back its Options line and a line that may yet become one (issue 208)",
              streamable("- a\nOptions: x | y") == "- a" && streamable("- a\nOp") == "- a" && streamable("- a\n`options:") == "- a"
              && streamable("- a\nOpen it") == "- a\nOpen it" && streamable("Options:") == "" && streamable("- a\n\n") == "- a"
              && streamable("- a\n```") == "- a" && streamable("- a\n```sta") == "- a" && streamable("- a\n```js") == "- a\n```js")
        // issue 208 phase 2: while the turn thinks, its status goes on the strip; once it draws (or speaks) the status stops
        let th = Run("think?"); th.status = "Looking up !12"; c.run = th; v.on = true; v.isLive = false; v.hush(); v.began(th)
        let held = v.statusUp && !v.shown
        let seqBefore = v.statusSeq; v.quietSince = .distantPast
        v.statusUp = false; v.status("Running the tests"); let lineShown = v.statusUp && v.statusSeq > seqBefore && Date().timeIntervalSince(v.quietSince) < 1  // a line on its way is dropped, none re-asked
        v.shown = true; v.statusUp = false; v.status("Reading the log"); let underInstant = v.statusUp  // the instant card: still updating
        v.took(); v.statusUp = false; v.status("Reading the log"); let quietAfterDraw = !v.statusUp; v.chiefDrew = false
        v.shown = false; v.said = 3; v.status("Reading the log"); let quietAfterSpeech = !v.statusUp
        v.said = 0; v.statusShown = ["Checking the CI."]; v.status("Reading the log"); let haikuOwns = !v.statusUp; v.statusShown = []
        v.said = 0; c.run = nil; v.status("Reading the log"); let quietAfterTurn = !v.statusUp
        let wt = Run("watch?"); wt.watch = true; c.run = wt; v.turnAt = nil; v.status("Watching"); let watchQuiet = !v.statusUp; c.run = nil
        v.hush(); v.clearStatus()
        check("voice: a turn holds the stage with its status on the strip until it draws, speaks or ends (issue 208)",
              held && lineShown && underInstant && quietAfterDraw && quietAfterSpeech && quietAfterTurn && haikuOwns && watchQuiet)
        // issue 208 phase 3: one text path, no second request. The voice note names the whole catalog; a reply without [screen]
        // streams its gist's whole sentences as the lead and ends on it; the instant card stays over a gist; a ```stage block draws
        // as soon as it can be read (JSON once it parses, notes as markdown), and broken JSON never shows raw
        check("voice: the voice note names the catalog (chart, table, timeline, diff, lifecycle, card) and no fast-model card (issue 208)",
              ["\"chart\":", "\"kind\": \"table\"", "\"kind\": \"timeline\"", "\"kind\": \"diff\"", "\"kind\": \"lifecycle\"", "\"items\": [short lines]"]
                .allSatisfy { voiceNote.contains($0) } && !voiceNote.contains("fast model") && voiceNote.contains("Only for a picture"))
        // chat.py's base prompt says to reply `blocked: <the exact call>`; in voice mode the call goes on the screen, never spoken
        let blocked = staged("That's blocked: I needed it to read the API's failing test.\n[screen]\nblocked: `git -C ~/w/api log -1`")
        check("voice: a denied call is spoken as blocked and why, and the exact call goes after [screen]",
              voiceNote.contains("denied never goes in the spoken part") && voiceNote.contains("blocked: <the exact call> after [screen]")
                && !blocked.text.contains("git") && blocked.screen?.contains("blocked: `git -C ~/w/api log -1`") == true)
        // a reply that follows the base prompt anyway (one line, no [screen]) is said as a pointer, as it streams and at its end,
        // keeping its reason; a gist that only starts with "Blocked:" is still said
        let raw = "blocked: `git -C ~/w/api log -1` — needed to inspect history\nOptions: Run it | Skip"
        let streams = ["blocked:", "blocked: `", "blocked: `git -C ~/w", raw].map { spokenSoFar(staged($0).text) }
        let pointer = "That call is blocked and on your screen"
        check("voice: a blocked: `call` line in the gist is never read out (its reason still is), as it streams or at its end: \(streams)",
              streams[0] == "blocked:" && streams[1...].allSatisfy { $0.hasPrefix(pointer) && !$0.contains("git") }
                && streams[3].trimmingCharacters(in: .whitespacesAndNewlines) == pointer + " — needed to inspect history")
        // each marked form ends on the pointer, its marks left to plain() as on any other line
        for input in ["**blocked:** `git log`", "**blocked**: `git log`", "- blocked: `git log`", "1. blocked: `git log`", "> - blocked: `git log`",
                      "🚫 blocked: `git log`", "⚠️ blocked: `git log`", "👩‍💻 blocked: `git log`", "### blocked: `git log`", "... blocked: `git log`",
                      "blocked: **`git log`**", "blocked: _`git log`_", "blocked: (`git log`)", "blocked: [`git log`]", "blocked: \"`git log`\""] {
            let out = spokenSoFar(input)
            check("voice: the marked blocked: line \(input.debugDescription) ends on the pointer, got \(out.debugDescription)",
                  out.hasSuffix(pointer) && !out.contains("git"))
        }
        // streamed a character at a time, what live() has said never changes: a "1." said before the call came stays "1."
        for input in ["> 1. blocked: `rm -rf x`. Needed it.", "- 1. blocked: `rm -rf x`. Needed it.", "... blocked: `rm -rf x`. Needed it."] {
            var to = 0, saidText = "", spoken = [String](), stable = true  // as live() keeps `said`, then finished() says the rest
            for n in 1...input.count {
                let now = spokenSoFar(String(input.prefix(n))), r = sentences(now, from: to)
                stable = stable && now.hasPrefix(saidText); spoken += r.said; to = r.to; saidText = String(now.prefix(to))
            }
            spoken += sentences(spokenSoFar(input) + "\n", from: to).said
            check("voice: streaming \(input.debugDescription) never changes what was said: \(spoken)",
                  stable && !spoken.joined().contains("rm") && spoken.last == "Needed it." && spoken.contains { $0.hasPrefix("That call") })
        }
        // each call form stays silent, and the words around it are still said
        for (input, want) in [("blocked: ``git -C ~/w/api log -1`` — needed history", pointer + " — needed history"),
                              ("blocked: `git fetch` and `git log -1`", pointer + " and"),
                              ("blocked: `git fetch` and `git lo", pointer + " and"),
                              ("Sorry.\nblocked: ```\ngit log -1\n```\nI needed the log.", "Sorry.\nblocked:\nI needed the log."),
                              ("blocked: `git fetch` and ```\ngit log -1\n```\nI needed history.", pointer + " and\nI needed history.")] {
            let out = spokenSoFar(input).replacingOccurrences(of: #"[ \t]+(?=\n|$)"#, with: "", options: .regularExpression)
            check("voice: the call in \(input.debugDescription) stays silent, got \(out.debugDescription)", out == want)
        }
        // a capitalised status line or a plain "Blocked:" sentence is the reply's own words, said as written
        check("voice: a \"Blocked:\" status line or sentence is said, not taken for a denied call",
              spokenSoFar("- Blocked: `fix-auth` needs your review.") == "Blocked: fix-auth needs your review."
                && spokenSoFar("Blocked: I needed the log.") == "Blocked: I needed the log.")
        func events(_ t: Int) -> [String] {
            Diag.q.sync {}
            return ((try? String(contentsOf: Diag.url, encoding: .utf8)) ?? "").split(separator: "\n")
                .compactMap { try? JSONSerialization.jsonObject(with: Data($0.utf8)) as? [String: Any] }
                .filter { $0["turn"] as? Int == t }.map { "\($0["draw"] ?? "")/\($0["by"] ?? "")" }
        }
        // a blocked: line said as the pointer still shows its call on the stage as it streams, as on the screen it points to
        let gb = Run("blocked?"); c.run = gb; v.on = true; v.isLive = false; v.hush(); v.began(gb)
        gb.live = "blocked: `git log -1` needed for the history. More"; v.live(gb)
        let blockedLead = v.streamNext?["lead"] as? String ?? ""
        v.hush(); v.clearStatus(); c.run = nil
        check("voice: the stage lead keeps a blocked call the voice doesn't say, got \(blockedLead.debugDescription)",
              blockedLead.contains("git log -1") && blockedLead.contains("needed for the history."))
        let g1 = Run("gist?"); c.run = g1; v.on = true; v.isLive = false; v.hush(); v.began(g1)
        g1.live = "All three are gre"; v.live(g1); let noHalf = !v.streamed
        g1.live = "All three are green. The las"; v.live(g1)
        let gistLead = v.streamed && v.streamNext?["lead"] as? String == "All three are green." && v.streamNext?["md"] as? String == ""
        RunLoop.main.run(until: Date() + 0.05)
        v.finished(staged(g1.live + "t merged."), "All three are green. The last merged.")
        check("voice: a reply with no [screen] part streams its gist as the lead and ends on it, with no second request (issue 208)",
              noHalf && gistLead && events(v.turnNo) == ["hold/app", "text/chief", "text/chief"])
        let g2 = Run("instant?"); c.run = g2; v.began(g2); v.shown = true; v.instantUp = true  // the instant card landed
        g2.live = "It's the one on the left."; v.live(g2); let keptInstant = !v.streamed
        let seqI = v.drawSeq; v.finished(staged(g2.live), g2.live); let instantStays = v.drawSeq == seqI
        check("voice: the instant card stays over a gist-only reply (issue 208)", keptInstant && instantStays && events(v.turnNo) == ["hold/app"])
        let g3 = Run("card?"); c.run = g3; v.began(g3)
        g3.live = "Here.\n```stage\n{\"kind\": \"table\", \"title\": \"CI\", \"rows\": [[\"!1\", \"ok\"]"; v.live(g3); let waitsForJSON = !v.chiefDrew
        g3.live += "]}"; v.live(g3); let earlyCard = v.chiefDrew && !v.streamed
        g3.live += "\n```"; v.live(g3)
        v.finished(staged(g3.live), "Here.")
        check("voice: a ```stage JSON card draws as soon as it parses, before its fence closes, once (issue 208)",
              staged(String(g3.live.dropLast(4))).stageOpen?.hasSuffix("]}") == true && waitsForJSON && earlyCard
              && events(v.turnNo) == ["hold/app", "spec/chief"])
        let g4 = Run("notes?"); c.run = g4; v.began(g4)
        g4.live = "Notes.\n```stage\n- one\n- tw"; v.live(g4); let notesStream = v.streamed && v.streamNext?["md"] as? String == "- one\n- tw"
        g4.live = "Notes.\n```stage\n- one\n- two\n```"; v.live(g4); let notesDone = !v.streamed && v.chiefDrew
        let g5 = Run("broken?"); c.run = g5; v.began(g5); v.finished(staged("Hm.\n```stage\n{\"title\": \"Work\", \"items\": [\"a\",\n```"), "Hm.")
        check("voice: ```stage notes stream as markdown, and broken JSON is drawn as what can be read of it (issue 208)",
              notesStream && notesDone && events(v.turnNo) == ["hold/app", "spec/app"] && staged("x\n```stage\n<svg").stageOpen == "<svg")
        let g6 = Run("reset card?"); c.run = g6; v.began(g6)
        g6.live = "Progress.\n```stage\n{\"title\": \"x\", \"items\": [\"a\"]}"; v.live(g6); let drewEarly = v.chiefDrew
        v.textReset(); g6.live = "Done: two green. Th"; v.live(g6); let replyDraws = v.streamed && v.chiefDrew && !v.instantUp
        check("voice: a card a replaced block drew early doesn't stop the reply drawing its own (issue 208)", drewEarly && replyDraws)
        v.endStream()
        // a progress note that streamed, then text_reset and a gist-only reply: the reply's gist takes the stage; a watch turn's
        // gist (no began()) is drawn too; a fence's bare label ("json") never shows; stage notes keep the gist as their lead
        let g7 = Run("note?"); c.run = g7; v.began(g7); g7.live = "Let me check."; v.live(g7); v.textReset()
        g7.live = "All green. Th"; v.live(g7); let gistAfterReset = v.streamed
        v.finished(staged(g7.live), "All green.")
        let wt2 = Run("watch?"); wt2.watch = true; c.run = wt2; let seqW = v.drawSeq; v.shown = true
        v.finished(staged("Still green."), "Still green."); let watchGist = v.drawSeq > seqW
        let g8 = Run("label?"); c.run = g8; v.began(g8); g8.live = "Here.\n```stage json"; v.live(g8); let noLabel = !v.chiefDrew && !v.streamed
        g8.live = "Here.\n```stage\n- a"; v.live(g8); let notesLead = v.streamNext?["lead"] as? String == "Here."
        // the instant card survives a replaced gist-only note; a failed turn's Listening card doesn't keep a later watch gist off
        let g9 = Run("instant reset?"); c.run = g9; v.began(g9); v.shown = true; v.instantUp = true
        g9.live = "Let me check. Th"; v.live(g9); v.textReset(); g9.live = "It's the left one. Th"; v.live(g9)
        let seqK = v.drawSeq; v.finished(staged("It's the left one."), "It's the left one."); let instantKept = !v.streamed && v.drawSeq == seqK
        let g10 = Run("fail?"); c.run = g10; v.began(g10); v.shown = true; v.instantUp = true; v.failed("Stopped.")
        let wt3 = Run("watch?"); wt3.watch = true; c.run = wt3; let seqF = v.drawSeq
        v.finished(staged("All green."), "All green."); let watchAfterFail = v.drawSeq > seqF
        c.run = nil; v.hush()
        check("voice: after a replaced note, a watch turn, a fence label: the gist still draws, nothing stray shows (issue 208)",
              gistAfterReset && watchGist && instantKept && watchAfterFail && noLabel && notesLead)
        c.run = nil; v.hush(); v.endStream()
        // issue 208 phase 4: the snapshot's MRs as status chips by ref, sent whole and then as just what changed
        let pk = { (ref: String, mr: [String: Any], st: String) -> [String: Any] in ["name": "w" + ref, "state": st, "mr": mr.merging(["ref": ref]) { a, _ in a }] }
        let snap1 = [pk("!1", ["pipeline": "failed"], "working"), pk("!2", ["pipeline": "running"], "working"), pk("!3", ["pipeline": "success", "approvals": 2, "approvals_required": 2], "quiet"),
                     pk("!4", ["pipeline": "success", "approvals": 0, "approvals_required": 1], "quiet"), pk("!5", ["state": "merged"], "done"), pk("!6", ["conflicts": true, "pipeline": "success"], "needs"),
                     pk("#7", ["draft": true], "working"), pk("!8", [:], "working"), ["name": "no-mr", "state": "quiet"],
                     pk("!9", ["pipeline": "canceled"], "working"), pk("!10", ["pipeline": "failed"], "working"), pk("!10", ["pipeline": "success"], "quiet"),
                     pk("!11", ["pipeline": "success"], "quiet"), pk("!11", ["pipeline": "success"], "quiet"),
                     pk("!13", ["pipeline": "failed"], "working"), pk("!13", [:], "working")]
        let st1 = refStatus(snap1)
        check("voice: the snapshot's MRs become status chips: failed, running, approved, approvals to go, merged, conflicts, draft, canceled; a ref two projects disagree on gets none (issue 208)",
              st1["!1"] == ["tone": "bad", "label": "CI failed"] && st1["!2"] == ["tone": "now", "label": "CI running"]
              && st1["!3"] == ["tone": "ok", "label": "Approved"] && st1["!4"] == ["tone": "ok", "label": "CI passed, 0 of 1 approvals"]
              && st1["!5"] == ["tone": "ok", "label": "Merged"] && st1["!6"] == ["tone": "bad", "label": "Conflicts"]
              && st1["#7"] == ["tone": "", "label": "Draft"] && st1["!8"] == nil && st1["!9"] == ["tone": "", "label": "CI canceled"]
              && st1["!10"] == nil && st1["!11"] == ["tone": "ok", "label": "CI passed"] && st1["!13"] == nil && st1.count == 9)  // !10, !13: two projects
        var snap2 = snap1; snap2[1] = pk("!2", ["pipeline": "success"], "working"); snap2.remove(at: 0)
        let d = refPatch(st1, refStatus(snap2))
        check("voice: a snapshot change patches only what changed, and a ref that's gone is dropped (issue 208)",
              d.count == 2 && (d["!2"] as? [String: String]) == ["tone": "ok", "label": "CI passed"] && d["!1"] is NSNull && refPatch(st1, st1).isEmpty)
        v.on = true; v.refsSent = nil; v.refs(snap1); let sentWhole = v.refsSent == st1 && (v.stageQueued ?? "").contains("stage.refs(")
        v.refs(snap2); let sentPatch = (v.stageQueued ?? "").contains("stage.patch(") && v.stageQueued?.components(separatedBy: "stage.patch(").last?.contains("\"!3\"") == false
        v.on = false; v.refs(snap1); let offForgets = v.refsSent == nil; v.on = true
        check("voice: the stage gets the whole map first, then patches; voice mode off forgets what it sent (issue 208)", sentWhole && sentPatch && offForgets)
        // issue 208 phase 5: what the stage does with a navigation, and an option button's index sending that option
        let sp = "/srv/app/stage.html", web = URL(string: "https://gitlab.com/g/p/-/merge_requests/12")!
        check("voice: the stage opens a web link you clicked in its own frame in the browser, sends an option by index, and cancels the rest (issue 208)",
              stageNavDecision(URL(fileURLWithPath: sp), stagePath: sp, clicked: false, mainFrame: true) == .allow
              && stageNavDecision(URL(string: "about:srcdoc"), stagePath: sp, clicked: false, mainFrame: false) == .allow
              && stageNavDecision(web, stagePath: sp, clicked: true, mainFrame: true) == .open(web)
              && stageNavDecision(web, stagePath: sp, clicked: true, mainFrame: false) == .cancel  // Chief's sandboxed page: nothing opens
              && stageNavDecision(web, stagePath: sp, clicked: false, mainFrame: true) == .cancel  // not a click: a script, a redirect
              && stageNavDecision(URL(string: "greenlight-option:2"), stagePath: sp, clicked: true, mainFrame: true) == .option(2)
              && stageNavDecision(URL(string: "greenlight-option:2"), stagePath: sp, clicked: true, mainFrame: false) == .cancel
              && stageNavDecision(URL(string: "greenlight-option:9"), stagePath: sp, clicked: true, mainFrame: true) == .cancel
              && stageNavDecision(URL(string: "greenlight-option:x"), stagePath: sp, clicked: true, mainFrame: true) == .cancel
              && ["javascript:alert(1)", "file:///etc/passwd", "mailto:a@b.c", "https://"].allSatisfy {
                  stageNavDecision(URL(string: $0), stagePath: sp, clicked: true, mainFrame: true) == .cancel }
              && stageNavDecision(nil, stagePath: sp, clicked: true, mainFrame: true) == .cancel)
        // feature #14: workspace links carry a bounded index only, checked again against the app's own list
        let nd = { (u: String, clicked: Bool, main: Bool) in stageNavDecision(URL(string: u), stagePath: sp, clicked: clicked, mainFrame: main) }
        check("voice: the stage's workspace links are greenlight-ws/basement/attach:N with N a bounded index, clicked in its own frame (#14)",
              nd("greenlight-ws:3", true, true) == .ws(.open, 3) && nd("greenlight-basement:0", true, true) == .ws(.basement, 0)
              && nd("greenlight-attach:255", true, true) == .ws(.attach, 255)
              && nd("greenlight-ws:3", false, true) == .cancel && nd("greenlight-ws:3", true, false) == .cancel  // a script or Chief's page: nothing
              && ["greenlight-ws:256", "greenlight-ws:-1", "greenlight-ws:+1", "greenlight-ws:1a", "greenlight-ws://1", "greenlight-ws:1?x=2",
                  "greenlight-ws:0001", "greenlight-ws:", "Greenlight-WS:1", "greenlight-ws:%31", "greenlight-ws:１", "greenlight-wsx:1",
                  "greenlight-ws:/srv/w/repo", "greenlight-option:+2"].allSatisfy { nd($0, true, true) == .cancel })
        var tg = StageTargets()
        let tp: [[String: Any]] = [["name": "proj/auth", "mr": ["ref": "!12"]], ["name": "other/auth", "mr": ["ref": "!12"]], ["name": "proj/billing"], ["name": ""]]
        let k1 = tg.update(tp)
        check("voice: the stage's targets are the snapshot's workspaces by name, short name and MR ref, none that two share (#14)",
              tg.names == ["proj/auth", "other/auth", "proj/billing"] && k1["proj/auth"] == 0 && k1["other/auth"] == 1 && k1["billing"] == 2
              && k1["proj/billing"] == 2 && k1["auth"] == nil && k1["!12"] == nil && k1.count == 4)
        let k2 = tg.update([["name": "proj/billing", "mr": ["ref": "!7"]], ["name": "new/one"]])
        var full = StageTargets(); _ = full.update((0..<300).map { ["name": "w\($0)"] })
        check("voice: a workspace keeps its index while the page lives, a new one takes the next, and the list stops at the cap (#14)",
              tg.names == ["proj/auth", "other/auth", "proj/billing", "new/one"] && k2 == ["proj/billing": 2, "billing": 2, "!7": 2, "new/one": 3, "one": 3]
              && tg.name(1) == "other/auth" && tg.name(4) == nil && tg.name(-1) == nil && full.names.count == stageTargetCap)
        var acted = [String](); let was = (c.openPage, c.openBasement, c.dockWorkspace), oldPucks = c.pucks
        c.openPage = { acted.append("open " + $0) }; c.openBasement = { acted.append("basement " + $0) }; c.dockWorkspace = { acted.append("attach " + $0) }
        c.pucks = [["name": "proj/auth", "path": "/srv/w/auth"], ["name": "proj/odd", "path": "/srv/w/../etc"], ["name": "proj/none"]]
        c.stageAct(.open, "proj/auth"); c.stageAct(.basement, "proj/auth"); c.stageAct(.attach, "proj/auth")
        c.stageAct(.basement, "proj/odd"); c.stageAct(.basement, "proj/none"); c.stageAct(.open, "gone/ws"); c.stageAct(.open, nil)
        check("voice: a workspace link opens it in Center, the Basement or Chief's dock; a gone workspace or an odd path does nothing (#14)",
              acted == ["open proj/auth", "basement /srv/w/auth", "attach proj/auth"])
        (c.openPage, c.openBasement, c.dockWorkspace) = was; c.pucks = oldPucks
        check("voice: the canvas's Copy Markdown has the card's words: screen text, a pipe table (pipes escaped), a board, a diff, a chart, a stat (#14)",
              stageMarkdown("stage.text", ["lead": "Two red", "md": "- !12 failed"]) == "Two red\n\n- !12 failed"
              && stageMarkdown("stage.spec", ["kind": "table", "title": "2 workspaces", "columns": ["Workspace", "Next"], "rows": [["auth", "a|b"], ["x\ny", "z"], ["solo"]]])
                == "## 2 workspaces\n\n| Workspace | Next |\n|---|---|\n| auth | a\\|b |\n| x y | z |\n| solo |  |"
              && stageMarkdown("stage.spec", ["kind": "table", "title": "Empty", "columns": [Any](), "rows": [["a"]]]) == "## Empty"
              && stageMarkdown("stage.spec", ["kind": "board", "sections": [["label": "Needs you", "rows": [["ref": "!5", "title": "fix", "age": "3h", "why": ""]]]]])
                == "### Needs you\n- **!5** · fix · 3h"
              && stageMarkdown("stage.spec", ["kind": "diff", "eyebrow": "auth", "files": [["path": "a.py", "add": 3, "del": 1]]]) == "_auth_\n\n- `a.py` +3 −1"
              && stageMarkdown("stage.spec", ["kind": "stat", "title": "Open", "stat": "4"]) == "## Open\n\n**4**"
              && stageMarkdown("stage.chart", ["sub": "Week", "title": "Runs", "labels": ["Mon"], "series": [["name": "OK", "values": [3]]], "note": "total 3"])
                == "_Week_\n\n## Runs\n\n- **OK**: Mon 3\n\n_total 3_"
              && stageMarkdown("stage.html", "<b>x</b>") == "<b>x</b>" && stageMarkdown("stage.bogus", [:]).isEmpty)
        check("voice: the canvas drags between its shortest and its tallest, on whole points (#14)",
              canvasHeight(CGFloat(10)) == Canvas.shortest && canvasHeight(CGFloat(5000)) == Canvas.tallestDragged && canvasHeight(CGFloat(200.4)) == 200)
        let pttWas = v.ptt, onWas = v.on; v.on = false
        v.ptt = true; let pttApple = v.pttOn; v.isLive = true; let pttLive = v.pttOn; v.isLive = false
        v.on = true; v.endTurn = nil; v.pttDown(); v.partial("hold still")
        let pttHolds = v.holding && v.heard == "hold still" && v.endTurn == nil
        v.stopAll(); let pttCleared = !v.holding && !v.on
        v.ptt = pttWas; v.on = onWas
        check("voice: push to talk is kept, works with Apple's speech, holds without VAD auto-submit, clears on stop, and stays open mic with GPT-Live (#14)",
              pttApple && !pttLive && pttHolds && pttCleared && pttHint(49) == "hold Space or the talk button to talk" && !v.holding)
        let om = Msg(.greenlight, "Merge now?"); om.options = ["Merge it", "Wait"]; c.msgs.append(om)
        v.on = true; v.stageOptions = ["Merge it", "Wait"]; let sentBefore = c.queue.count + (c.run == nil ? 0 : 1)
        v.pickOption(5); let badIndex = v.stageOptions.count == 2
        v.pickOption(1); let picked = v.stageOptions.isEmpty && c.msgs.contains { $0.text == "Wait" }
        v.pickOption(0); let once = !c.msgs.contains { $0.text == "Merge it" }
        _ = sentBefore; c.stop(); c.run = nil; c.queue.removeAll(); v.hush()
        check("voice: an option button sends that option once; an index the reply didn't offer does nothing (issue 208)", badIndex && picked && once)
        // issue 208 phase 6: the idle board from the snapshot, redrawn with each one; "go back" and "go forward" reach the page
        let t0 = Date(timeIntervalSince1970: 1_800_000_000), isoS = { (d: Date) in ISO8601DateFormatter().string(from: d) }
        let bp: [[String: Any]] = [
            ["name": "g/auth", "life": ["pile": "yours", "do": "**!5** is ready: review it"], "mr": ["ref": "!5", "title": "decode `fix`", "updated_at": isoS(t0 - 3 * 3600)]],
            ["name": "g/retry", "life": ["pile": "working", "why": "CI running"], "mr": ["ref": "!7", "title": "retry", "updated_at": isoS(t0 - 90)]],
            ["name": "g/quiet", "life": ["pile": "waiting"], "mr": ["ref": "!9", "title": "x"]],
            ["name": "g/hidden", "hidden": true, "life": ["pile": "yours"], "mr": ["ref": "!10", "title": "y"]],
            ["name": "g/no-mr", "goal": "Tidy the docs", "life": ["pile": "working"]]]
        let ib = idleBoard(bp, now: t0)
        let secs = (ib?["sections"] as? [[String: Any]]) ?? []
        let r0 = (secs.first?["rows"] as? [[String: String]])?.first, w = (secs.last?["rows"] as? [[String: String]]) ?? []
        check("voice: the idle board is what needs you, then what's working, from the snapshot: ref, title, age, why; hidden and waiting ones left out (issue 208)",
              ib?["kind"] as? String == "board" && secs.map { $0["label"] as? String ?? "" } == ["Needs you", "Working"]
              && r0 == ["ref": "!5", "title": "decode fix", "age": "3h", "why": "!5 is ready: review it"]
              && w.map { $0["ref"]! } == ["!7", "no-mr"] && w.first?["age"] == "1m" && w.last?["title"] == "Tidy the docs"
              && idleBoard([["name": "q", "life": ["pile": "waiting"]]]) == nil)
        check("voice: \"go back\" and \"go forward\" step through the stage's cards (issue 208)",
              voiceCommand("Go back.") == .back && voiceCommand("show me the last card") == .back && voiceCommand("next card") == .forward
              && voiceCommand("go back to the PR") == nil)
        c.pucks = bp; c.run = nil; v.on = true; v.hush(); v.listening(); let boardDrawn = v.boardUp && (v.stageQueued ?? "").contains("\"kind\":\"board\"")
        var bp2 = bp; bp2[0]["life"] = ["pile": "done"]; bp2[1]["life"] = ["pile": "done"]; bp2[4]["life"] = ["pile": "done"]
        v.refs(bp2); let emptied = !v.boardUp  // nothing left: back to Listening
        c.pucks = bp; v.listening(); let br = Run("x?"); c.run = br; v.began(br); let turnEnds = !v.boardUp; c.run = nil; v.hush()
        c.run = nil; c.pucks = []; v.listening(); let startsListening = v.idleStage && !v.boardUp
        v.refs(bp); let boardReturns = v.boardUp  // something needs you now: the board comes back
        v.took(); v.refs(bp); let answerKept = !v.idleStage && !v.boardUp; v.chiefDrew = false  // a watch turn's answer isn't drawn over
        check("voice: voice mode starts on the board, a snapshot with nothing left goes back to Listening and one with something back to the board, a turn or an answer takes it over (issue 208)",
              boardDrawn && emptied && turnEnds && startsListening && boardReturns && answerKept)
        // A window with one project picked: voice mode's idle board is that project's, like Chief's BOARD.
        // Only `other`'s workspace needs you: the `app` window is Listening; no window, or an `other` window, shows the board.
        // (boardUp, not stageQueued: once the stage page loads, nothing queues.)
        let scoped: [[String: Any]] = [
            ["name": "g/mine", "path": "/w/mine", "repo": "app", "life": ["pile": "waiting"], "mr": ["ref": "!21", "title": "in the window"]],
            ["name": "g/theirs", "path": "/w/theirs", "repo": "other", "life": ["pile": "yours"], "mr": ["ref": "!22", "title": "another project"]]]
        let keepScope = c.scope
        c.run = nil; c.pucks = scoped
        c.scope = { #"{"paths":["/w/mine"],"repos":["app"]}"# }; v.hush(); v.listening(); let appWindowQuiet = v.idleStage && !v.boardUp
        c.scope = { nil }; v.hush(); v.listening(); let unscopedBoard = v.boardUp
        c.scope = { #"{"paths":[],"repos":["other"]}"# }; v.hush(); v.listening(); let otherWindowUp = v.boardUp
        c.scope = keepScope; c.pucks = []; v.hush()
        var mineNeeds = scoped; mineNeeds[0]["life"] = ["pile": "yours"]  // a path-only window: its own row is the one shown
        let shown = ((idleBoard(dwimScopedPucks(mineNeeds, #"{"paths":["/w/mine"]}"#))?["sections"] as? [[String: Any]])?.first?["rows"] as? [[String: String]])?.map { $0["ref"] ?? "" }
        check("voice: a window's idle board shows its own workspace's row, never another project's", shown == ["!21"])
        check("voice: the idle board keeps to the window's projects: another project's work leaves this window Listening, not an unscoped one or that project's window",
              appWindowQuiet && unscopedBoard && otherWindowUp)
        // issue 208 phase 7: what a typed reply puts on the chat's canvas, and the reply marked for it; collapsing is kept
        let tbl = "Here.\n\n| MR | CI |\n|---|:---:|\n| !12 | passed |\n\nAnd\n\n|a|b|\n|-|-|\n| also | one |\n\n| a pipe-led line, | not a table |"
        let tc = canvasCall(staged(tbl))
        check("voice: a typed reply's tables (whole, with their rule) or its stage block go to the chat canvas; prose alone doesn't (issue 208)",
              tc?.f == "stage.text" && (tc?.arg as? [String: String])?["md"] == "| MR | CI |\n|---|:---:|\n| !12 | passed |\n\n|a|b|\n|-|-|\n| also | one |"
              && canvasCall(staged("Just prose, and a | pipe.")) == nil
              && canvasCall(staged("Chart.\n```stage\n{\"chart\": \"bar\", \"labels\": [\"a\"], \"series\": [{\"values\": [1]}]}\n```"))?.f == "stage.chart"
              && markdownTables("| a |\n|---|\n| 1 |\n\n| b |\n|---|").count == 2
              && markdownTables("```md\n| a |\n|---|\n| 1 |\n```").isEmpty  // a table shown as code stays in the reply
              && markdownTables("````md\n```\n| a |\n|---|\n| 1 |\n````").isEmpty
              && markdownTables("```stage``` blocks draw charts.\n\n| a | b |\n|---|---|\n| 1 | 2 |") == ["| a | b |\n|---|---|\n| 1 | 2 |"]
              && markdownTables("| pipe text\n---\nmore").isEmpty  // a horizontal rule isn't a table separator
              && canvasCall(staged("Here.\n```stage\n{\"chart\": \"bar\", \"labels\": [\"a\"], \"series\": [{\"values\": [1]}]}"))?.f == "stage.chart"
              && canvasCall(staged("Here.\n```stage\n```")) == nil
              && markdownTables("|a|b|\n|:-|-:|\n|1|2|") == ["|a|b|\n|:-|-:|\n|1|2|"])  // GFM: any run of dashes
        let cc = Core(session: -9208); cc.voice.on = false
        var replyText = tbl
        let savedSSH = sshOverride
        sshOverride = { remote, _, _, onLine, onExit in  // chat.py's reply, as CoreTests stubs it
            if remote.contains("chat.py send"), let d = try? JSONSerialization.data(withJSONObject: ["e": "done", "ok": true, "text": replyText]) {
                onLine(String(decoding: d, as: UTF8.self))
            }
            onExit(0); return Process()
        }
        cc.send("table please")
        let tableInline = cc.msgs.last?.canvas == false && !cc.canvas.has && cc.msgs.last?.blocks.contains(where: \.isVisual) == true
        replyText = "Here.\n```stage html\n<p>hi</p>\n```"
        cc.send("html please")
        let marked = cc.msgs.last?.canvas == true && cc.canvas.has
        replyText = "Prose only."; cc.send("prose please"); let prose = cc.msgs.last?.canvas == false
        sshOverride = savedSSH
        let saved = cc.msgs.first { $0.canvas }.map { Msg($0.saved).canvas } == true && !Msg(cc.msgs.last!.saved).canvas  // it survives the transcript's save
        let before = ud.object(forKey: "canvasCollapsed"); cc.canvas.collapsed = true; let kept = ud.bool(forKey: "canvasCollapsed") && Canvas().collapsed
        let tick = cc.canvasTick; cc.canvas.draw("stage.text", ["md": "| a |\n|---|\n| 1 |"])
        let freshWhileFolded = cc.canvas.fresh && cc.canvasTick > tick; cc.canvas.collapsed = false; let seen = !cc.canvas.fresh
        check("voice: a canvas drawn while folded says so until it's opened, and the transcript is told to keep its newest reply in view (issue 208)", freshWhileFolded && seen)
        let gr = Run("g?"), gs = Run("s?"), gw = Run("w?"), gc = Run("c?"); gs.stopping = true; gw.watch = true; gc.checkIn = true
        check("voice: only a typed reply that finished draws the canvas: not a stopped turn, a watch or check-in turn, a failure, or in voice mode (issue 208)",
              drawsCanvas(gr, ok: true, voiceOn: false) && !drawsCanvas(gs, ok: true, voiceOn: false) && !drawsCanvas(gw, ok: true, voiceOn: false)
              && !drawsCanvas(gc, ok: true, voiceOn: false) && !drawsCanvas(gr, ok: false, voiceOn: false) && !drawsCanvas(gr, ok: true, voiceOn: true))
        cc.canvas.draw("stage.text", ["md": "| a |\n|---|\n| 1 |"]); cc.canvas.height = 120; cc.canvas.collapsed = true; cc.canvas.draw("stage.text", ["md": "x"]); cc.canvas.reset()
        check("voice: a new conversation clears the canvas: hidden, not marked updated, nothing waiting to draw, height reset (issue 208)", !cc.canvas.has && !cc.canvas.fresh && cc.canvas.queued == 0 && cc.canvas.height == Canvas.tallest)
        cc.canvas.collapsed = false
        cc.canvas.collapsed = false; if let before { ud.set(before, forKey: "canvasCollapsed") } else { ud.removeObject(forKey: "canvasCollapsed") }
        check("voice: typed tables stay inline while HTML stage replies draw the canvas and are marked; prose isn't; collapsing is kept (issue 208, #1308)", tableInline && marked && prose && saved && kept)
        try? FileManager.default.removeItem(at: Diag.url)  // the folder is the test run's support folder too
        // the status line (issue 176): after a quiet stretch of a running turn, a line on the strip (the fallback when no helper answers);
        // the same work again shows nothing new; a clear (speech, the turn's end) takes it down and drops a line on its way
        let sr = Run("status?"); sr.steps = [Step(id: "s1", title: "Running the tests", detail: "")]
        c.run = sr; v.on = true; v.isLive = false; v.hush(); v.statusShown = []; v.statusAsking = false
        v.quietSince = Date() - 5; v.statusTick(sr, v.tickGen)
        let notYet = v.statusShown.isEmpty
        v.quietSince = Date() - statusQuiet - 1; v.statusTick(sr, v.tickGen)
        let firstLine = v.statusShown == ["Running the tests."] && v.statusUp && !v.statusAsking && Date().timeIntervalSince(v.quietSince) < 1
        v.quietSince = Date() - statusQuiet - 1; v.askStatus(sr)
        let noRepeat = v.statusShown.count == 1
        sr.steps.append(Step(id: "s2", title: "Reading the failure", detail: "")); v.statusSeq += 1
        v.statusAsking = true; let seqNow = v.statusSeq; v.clearStatus(); v.statusAsking = false
        let cleared = !v.statusUp && v.statusSeq == seqNow + 1
        v.finished(staged("Done."), "Done."); let afterReply = !v.statusUp
        c.run = nil; v.statusTick(sr, v.tickGen); let staleRun = v.statusShown.count == 1  // a turn that's over gets no line
        // review fixes: the wait word doesn't hold the line back; a cleared chat takes the line down; the reply clears it even muted
        c.run = sr; v.hush(); v.statusShown = []; v.lines = [v.waitWord]; v.quietSince = Date() - statusQuiet - 1; v.statusTick(sr, v.tickGen)
        let fillerQuiet = v.statusShown.count == 1 && v.statusUp
        v.lines = []; c.run = nil; v.statusTick(sr, v.tickGen); let clearedChat = !v.statusUp
        c.run = sr; v.statusShown = []; v.quietSince = Date() - statusQuiet - 1; v.statusTick(sr, v.tickGen)
        v.muted = true; sr.live = "Here's what I found. And more"; v.said = 0; v.live(sr); let mutedReply = !v.statusUp
        v.statusShown = []; v.quietSince = Date() - statusQuiet - 1; v.statusTick(sr, v.tickGen); let upBeforeStop = v.statusUp
        sr.stopping = true; v.statusTick(sr, v.tickGen); let stoppedClears = upBeforeStop && !v.statusUp
        v.quietSince = Date() - statusQuiet - 1; v.statusTick(sr, v.tickGen); let stoppedQuiet = !v.statusUp
        sr.stopping = false; v.muted = false; v.said = 0
        v.statusShown = []; v.quietSince = Date() - statusQuiet - 1; let g0 = v.tickGen; v.statusTick(sr, g0); let upBeforeScreen = v.statusUp
        sr.live = "Found it.\n[screen]\n| a | b |"; sr.textAt = Date(); v.live(sr)
        let screenClearsAtOnce = !v.statusUp  // on the text, not the next tick
        v.statusShown = []; v.quietSince = Date() - statusQuiet - 1; v.statusTick(sr, g0)  // the turn's clock, after [screen]: stopped
        let screenEnds = upBeforeScreen && screenClearsAtOnce && !v.statusUp
        sr.steps.append(Step(id: "s3", title: "Checking CI again", detail: "", start: Date() + 1))  // a tool after it: it was commentary
        v.statusShown = []; v.quietSince = Date() - statusQuiet - 1; v.statusTick(sr, g0)
        let screenResumes = v.statusUp && v.statusShown == ["Checking CI again."]
        c.run = nil
        v.hush()
        check("voice: the status line waits for 20 s of quiet, shows the newest step, doesn't repeat, and clears on speech or the reply",
              notYet && firstLine && noRepeat && cleared && afterReply && staleRun)
        check("voice: the wait word doesn't hold the status line back; a cleared chat and a muted reply take it down (#180 review)",
              fillerQuiet && clearedChat && mutedReply)
        check("voice: a stopped turn's strip clears and gets no new line (#180 review)", stoppedClears && stoppedQuiet)
        check("voice: once the reply's [screen] detail streams, the strip clears; a step after it brings lines back (#180 reviews 2-4)", screenEnds && screenResumes)
    }

    check("voice: Voice state machine handles GPT-Live events, cues, audio silence, stage blocks, fallback dedupe, barge-in, and close (\(heardText) / \(handedOff) / \(awaitingCue) / \(cueCleared) / \(startedSpeaking) / \(endedSpeaking) / \(liveErrCount) / \(fbCount) / \(capOff) / \(closedStopped) / \(bargedIn) / \(turnRanCmd))",
          heardText == "What is status?" && handedOff && awaitingCue && cueCleared
          && startedSpeaking && endedSpeaking && liveErrCount == 1 && fbCount == 1
          && capOnShows && capOff && v.captions && closedStopped && bargedIn && turnRanCmd)
}

/// Dictation keeps every utterance the Apple recognizer hears in a recording, not just the last (#172). The sequences are the
/// results it gave on a Mac for `say` recordings with pauses, shortened to a few partials each.
func runTranscriptTests(check: (String, Bool) -> Void) {
    func heard(_ results: [(String, Bool, Bool)]) -> String {
        var t = Transcript()
        for (s, meta, final) in results { t.add(s, ends: meta || final) }
        return t.text
    }
    check("dictation: partials revise one utterance, even shrinking and changing its first word; the final one is the text",
          heard([("Grin light check", false, false), ("Greenlight", false, false), ("Greenlight check the", false, false), ("Greenlight, check the pipeline.", false, true)])
          == "Greenlight, check the pipeline.")
    check("dictation: a pause ends an utterance (metadata) and the next one is added after it, not in its place (#172)",
          heard([("I want to check", false, false), ("I want to check the pipeline status", false, false), ("I want to check the pipeline status", true, false),
                 ("Then", false, false), ("Then merge it when it is green", false, false), ("Then merge it when it is green", true, true)])
          == "I want to check the pipeline status Then merge it when it is green")
    check("dictation: a one-word utterance before a pause stays (#172)",
          heard([("OK", false, false), ("OK", true, false), ("Check", false, false), ("Check the pipeline, please", true, true)]) == "OK Check the pipeline, please")
    check("dictation: two pauses in one sentence keep all three parts, in order (#172)",
          heard([("First, I paused", false, false), ("First, I paused", true, false), ("In the middle", false, false), ("In the middle of a sentence", true, false),
                 ("And then", false, false), ("And then I kept talking", true, true)]) == "First, I paused In the middle of a sentence And then I kept talking")
    check("dictation: over 60 s of speech, the utterance cut at 60 s stays (#172)",
          heard([("Sentence one", false, false), ("Sentence one … sentence eleven is about", true, false), ("That are waiting", false, false),
                 ("That are waiting on review. Sentence eighteen.", true, true)]) == "Sentence one … sentence eleven is about That are waiting on review. Sentence eighteen.")
    check("dictation: Apple's servers send one growing utterance, ended by the final result: kept once",
          heard([("OK", false, false), ("OK, check the pipeline", false, false), ("OK, check the pipeline", true, true)]) == "OK, check the pipeline")
    check("dictation: a spoken repeat stays; an empty or blank final keeps what was heard",
          heard([("Yes", false, false), ("Yes.", true, false), ("Yes", false, false), ("Yes.", true, true)]) == "Yes. Yes."
          && heard([("Hello there", false, false), ("", false, true)]) == "Hello there" && heard([("Hello", false, false), (" ", true, false)]) == "Hello")
    check("dictation: nothing heard is empty", heard([("", false, false), (" ", false, true)]).isEmpty)

    // Issues #604 & #633: shared chat footer across typed and live voice views, with Clear right of Context
    do {
        let fc = Core(session: -9633)
        fc.light = { _, _ in }  // keep global delegate untouched during --unittest / selfTest
        let savedSSH = sshOverride
        sshOverride = { _, _, _, _, onExit in onExit(0); return Process() }
        defer { sshOverride = savedSSH }
        let savedLook = fc.voice.look
        defer { fc.voice.look = savedLook }
        check("chat footer: Clear tooltip names Clear, not Start over (#604)",
              ChatFooterBar.clearTip.hasPrefix("Clear") && !ChatFooterBar.clearTip.localizedCaseInsensitiveContains("start over"))
        var same = true, quickBarAbove = true, detail = ""
        for width in [CGFloat(420), CGFloat(320)] {
            let w = NSWindow(contentRect: NSRect(x: 0, y: 0, width: width, height: 640), styleMask: [.titled, .resizable], backing: .buffered, defer: false)
            let h = NSHostingView(rootView: ChatView(c: fc)); h.sizingOptions = []; w.contentView = h
            w.orderBack(nil)
            defer { w.orderOut(nil); w.contentView = nil }
            func settleLayout() {
                RunLoop.main.run(until: Date() + 0.2)
                h.layoutSubtreeIfNeeded()
                RunLoop.main.run(until: Date() + 0.1)
                h.layoutSubtreeIfNeeded()
            }
            func footerFrames() -> [NSRect] {
                settleLayout()
                return h.subviews.filter { k in
                    String(describing: type(of: k)) == "KeyViewProxy" && (h.isFlipped ? h.bounds.height - k.frame.maxY : k.frame.minY) < DS.Layout.footerHeight
                }.sorted { $0.frame.minX < $1.frame.minX }.map(\.frame)
            }
            func hasQuickBarAboveFooter() -> Bool {
                func all(_ v: NSView) -> [NSView] { [v] + v.subviews.flatMap(all) }
                let fields = all(h).compactMap { $0 as? NSTextField }.filter { $0.isEditable }
                return fields.contains { f in
                    let r = f.convert(f.bounds, to: h)
                    let distFromBottom = h.isFlipped ? h.bounds.height - r.maxY : r.minY
                    return distFromBottom >= DS.Layout.footerHeight && r.height > 0 && r.width > 0
                }
            }
            for lookId in ["default", "phosphor"] {
                fc.voice.look = lookNamed(lookId)
                fc.voice.on = false
                let typed = footerFrames()
                fc.voice.on = true
                let live = footerFrames()
                let qb = hasQuickBarAboveFooter()
                let fits: ([NSRect]) -> Bool = { fs in
                    fs.count == 3
                    && fs.allSatisfy { $0.minX >= 0 && $0.maxX <= h.bounds.width }
                    && zip(fs, fs.dropFirst()).allSatisfy { $0.0.maxX <= $0.1.minX }
                }
                let aligned = typed.count == live.count && zip(typed, live).allSatisfy {
                    abs($0.0.minX - $0.1.minX) <= 1 && abs($0.0.minY - $0.1.minY) <= 1
                    && abs($0.0.width - $0.1.width) <= 1 && abs($0.0.height - $0.1.height) <= 1
                }
                if !(fits(typed) && fits(live) && aligned) {
                    same = false
                    detail += "\(lookId)@\(Int(width)): typed=\(typed) live=\(live) bounds=\(h.bounds); "
                }
                if !qb {
                    quickBarAbove = false
                    detail += "\(lookId)@\(Int(width)): missing StageQuickBar above footer; "
                }
            }
        }
        check("chat footer: typed and live voice views share the exact same 3 footer controls (model, Context, Clear) at 420pt and 320pt with StageQuickBar above in Default and Phosphor (#633) \(detail)", same && quickBarAbove)
        // Clear in live voice mode hushes speech and clears context; Clear in typed mode clears context directly
        fc.voice.on = true; fc.voice.speaking = 1; fc.voice.lines = ["Still speaking."]; fc.context = 4200
        ChatFooterBar.performClear(fc)
        let liveCleared = fc.voice.speaking == 0 && fc.voice.lines.isEmpty && fc.context == 0
            && fc.msgs.first?.text.hasPrefix("Context cleared. New conversation.") == true
        fc.voice.on = false; fc.context = 3100; fc.msgs = [Msg(.you, "hello")]
        ChatFooterBar.performClear(fc)
        let typedCleared = fc.context == 0 && fc.msgs.first?.text.hasPrefix("Context cleared. New conversation.") == true
        check("chat footer: Clear resets context in typed mode and hushes + resets in live voice mode (#604, #633)", liveCleared && typedCleared)
    }
}

/// Settings › Chat & voice › Microphone & speakers: the saved pick, its route as devices come and go, voice mode's restart when a pick moves, and the pin
/// on a real engine (test_uitest.py screenshots the pane). The device list is AudioDevices.fake under --unittest; `ud` is its own suite.
func runAudioDeviceUnitTests(check: (String, Bool) -> Void) {
    let usb = AudioDevice(uid: "test-usb", name: "USB Headset"), list = AudioDevices.shared.list(.input)
    check("audio devices: the fake mics are listed, and outputs apart from inputs", list.map(\.uid) == ["test-mic", "test-usb"] && AudioDevices.shared.list(.output).first?.uid == "test-spk")
    check("audio devices: no pick is the system default, a connected one is used, an unplugged one gives way",
          audioRoute("", list) == .system && audioRoute("test-usb", list) == .picked && audioRoute("gone", list) == .missing)
    AudioPick.input.set(usb)
    check("audio devices: a pick keeps its UID and name, and resolves while connected",
          AudioPick.input.uid == "test-usb" && AudioPick.input.name == "USB Headset" && AudioPick.input.connected == 9001)
    ud.set("unplugged-uid", forKey: "audioIn")
    check("audio devices: an unplugged pick stays saved but doesn't resolve", AudioPick.input.connected == nil && AudioPick.input.name == "USB Headset")
    check("audio devices: Settings names an unplugged pick and says the default stands in; a connected one gets its own hint",
          SettingsView.pickHint(.input, list, "What it hears.", voiceOn: false) == "What it hears. “USB Headset” isn't connected: the system default stands in until it's back."
          && SettingsView.pickHint(.input, list + [AudioDevice(uid: "unplugged-uid", name: "USB Headset")], "What it hears.", voiceOn: true) == "What it hears. Voice mode switches when it next starts.")
    let long = SettingsView.pickName("Conference headset with a deliberately long name")
    check("audio devices: a long name is cut at the end to 28 characters, keeping the maker and model up front; a short one is left whole",
          long == "Conference headset with a d…" && long.count == 28 && SettingsView.pickName("USB Headset") == "USB Headset"
          && SettingsView.pickName(String(repeating: "x", count: 28)).count == 28)
    let eu = SettingsView.pickName("Production customer services — EU", middle: true), us = SettingsView.pickName("Production customer services — US", middle: true)
    check("settings pickers: a project or model name cut in the middle keeps the end that tells two apart, still 28 characters",
          eu == "Production cus…services — EU" && eu.count == 28 && eu != us && SettingsView.pickName("Short", middle: true) == "Short")
    let fontAttrs: [NSAttributedString.Key: Any] = [.font: NSFont.systemFont(ofSize: NSFont.systemFontSize)]
    let measure: (String) -> CGFloat = { ($0 as NSString).size(withAttributes: fontAttrs).width }
    let wide = SettingsView.pickName("WORKFLOW AUTOMATION PLATFORM INFRASTRUCTURE MONITORING SUITE", maxWidth: 200, middle: true)
    let tail = SettingsView.pickName("WORKFLOW AUTOMATION PLATFORM INFRASTRUCTURE MONITORING SUITE", maxWidth: 200)
    let cjk = SettingsView.pickName("日本語のとても長いプロジェクト名テスト文字列一覧表示確認用", maxWidth: 200, middle: true)
    let pA = SettingsView.pickName("OpenRouter Anthropic Claude Sonnet 5.5 Thinking Preview 0514", maxWidth: 200, middle: true)
    let pB = SettingsView.pickName("OpenRouter Anthropic Claude Sonnet 5.5 Thinking Preview 0612", maxWidth: 200, middle: true)
    check("pickName(maxWidth:middle:): caps wide uppercase & CJK in real points and keeps shared-prefix suffixes distinct",
          measure(wide) <= 200 && measure(tail) <= 200 && measure(cjk) <= 200 && wide.contains("…") && tail.hasSuffix("…") && cjk.contains("…")
          && pA != pB && pA.hasSuffix("0514") && pB.hasSuffix("0612")
          && SettingsView.pickName("Short", maxWidth: 200, middle: true) == "Short")
    AudioPick.input.set(nil)
    // Voice mode started while its picked mic was unplugged (on the default in its place): plugging it back in schedules a restart
    // onto it; a device change that moves no pick doesn't, nor does a pick changed in Settings. Each is cancelled: no mic here.
    let lists = AudioDevices.fake, v = Voice()
    func listChanged() -> Bool {
        let before = v.pendingRestart
        NotificationCenter.default.post(name: AudioDevices.listChanged, object: nil)
        defer { v.pendingRestart?.cancel() }
        return v.pendingRestart !== before
    }
    AudioPick.input.set(usb); AudioPick.output.set(nil); AudioDevices.fake = lists.map { ($0.0.filter { $0.uid != "test-usb" }, $0.1) }
    v.on = true; v.pinned = true; v.notePins()
    let quiet = !listChanged()
    AudioDevices.fake = lists
    let replugged = listChanged()
    v.notePins(); AudioPick.input.set(AudioDevice(uid: "test-mic", name: "Built-in Microphone"))
    let settingsEdit = listChanged()
    // Unplugged again and pinned so; Speakers changed in Settings; the mic plugged back in: the other side's edit doesn't hide it
    AudioPick.input.set(usb); AudioDevices.fake = lists.map { ($0.0.filter { $0.uid != "test-usb" }, $0.1) }; v.notePins()
    AudioPick.output.set(AudioDevice(uid: "test-spk", name: "Built-in Speakers")); AudioDevices.fake = lists
    let otherSide = listChanged()
    AudioPick.output.set(nil)
    check("audio devices: voice mode restarts when its pick is plugged back in, not when the list changes around it or the pick changes in Settings",
          quiet && replugged && !settingsEdit && otherSide)
    // A later reason to restart never drops an earlier one still waiting (a new default, then a device that came and went): the
    // queued restart asks both. Neither holds, so nothing restarts (no mic here).
    let w = Voice(); w.on = true
    var asked = [String]()
    w.restartSoon { _ in asked.append("first"); return false }; w.restartSoon { _ in asked.append("second"); return false }
    w.pendingRestart?.perform(); w.pendingRestart?.cancel(); w.on = false; v.on = false; AudioPick.input.set(nil)
    check("audio devices: two reasons to restart within the debounce come as one restart that asks both", asked == ["first", "second"])
    check("audio devices: System default clears the pick", AudioPick.input.uid.isEmpty && AudioPick.input.connected == nil)
    AudioPick.output.set(nil)
    check("audio devices: no output unit follows the default when nothing is picked", pinAudio(nil, .output) == .system)
    AudioPick.output.set(AudioDevice(uid: "test-spk", name: "Built-in Speakers"))
    check("audio devices: a picked output without an audio unit is missing", pinAudio(nil, .output) == .missing)
    AudioPick.output.set(nil)
    // Exercise every pinAudio and duplexDevice routing branch deterministically via AudioRouteOps / AudioDuplexOps without
    // opening a real hardware AVAudioEngine or CoreAudio aggregate (which can deadlock in coreaudiod on headless CI VMs).
    do {
        final class FakeUnit: @unchecked Sendable {
            var current: AudioDeviceID = 100
            var sets: [AudioDeviceID] = []
            var refuse: Set<AudioDeviceID> = []
        }
        let unit = AudioUnit.allocate(capacity: 1)
        defer { unit.deallocate() }
        let state = FakeUnit(), defaultOut: AudioObjectID = 100
        let ops = AudioRouteOps(
            getCurrent: { _, _ in state.current },
            setCurrent: { _, _, id in
                if state.refuse.contains(id) { return false }
                state.current = id; state.sets.append(id); return true
            },
            defaultDevice: { _ in defaultOut }
        )
        AudioPick.output.set(nil)
        let none = pinAudio(unit, .output, ops: ops), noneUntouched = state.sets.isEmpty && state.current == defaultOut
        ud.set("unplugged-uid", forKey: "audioOut")
        let gone = pinAudio(unit, .output, ops: ops)
        state.current = 9001; state.sets = []; state.refuse = [9000]
        AudioPick.output.set(AudioDevice(uid: "test-spk", name: "Built-in Speakers"))
        let refused = pinAudio(unit, .output, ops: ops), refusedOn = state.current, refusedSets = state.sets
        check("audio devices: an unpicked engine is left alone; a pick that's gone or refused ends on the system default",
              none == .system && noneUntouched && gone == .missing && refused == .missing && refusedOn == defaultOut && refusedSets == [defaultOut] && pinAudio(nil, .output, ops: ops) == .missing)

        state.refuse = []
        let secondOut = AudioDevice(uid: "test-usb", name: "USB Headset")
        AudioPick.output.set(secondOut)
        let moved = pinAudio(unit, .output, ops: ops) == .picked && state.current == 9001
        AudioPick.output.set(nil)
        let back = pinAudio(unit, .output, ops: ops) == .system && state.current == defaultOut
        AudioPick.output.set(secondOut); _ = pinAudio(unit, .output, ops: ops)
        ud.set("unplugged-uid", forKey: "audioOut")
        let fell = pinAudio(unit, .output, ops: ops) == .missing && state.current == defaultOut
        check("audio devices: a second output is pinned, clearing the pick or unplugging it puts the engine back on the default", moved && back && fell)
        AudioPick.output.set(nil)

        final class DuplexBox: @unchecked Sendable { var desc: [String: Any]? }
        let box = DuplexBox()
        let dOps = AudioDuplexOps(
            deviceUID: { id in id == 11 ? "uid-mic" : id == 22 ? "uid-out" : nil },
            createAggregate: { d in box.desc = d; return 777 }
        )
        let agg = duplexDevice(11, 22, ops: dOps)
        let subs = box.desc?[kAudioAggregateDeviceSubDeviceListKey] as? [[String: Any]] ?? []
        let validDesc = agg == 777
            && (box.desc?[kAudioAggregateDeviceUIDKey] as? String)?.hasPrefix("dev.greenlight.voice.") == true
            && (box.desc?[kAudioAggregateDeviceIsPrivateKey] as? Int) == 1
            && (box.desc?[kAudioAggregateDeviceMainSubDeviceKey] as? String) == "uid-out"
            && subs.count == 2
            && (subs[0][kAudioSubDeviceUIDKey] as? String) == "uid-out"
            && (subs[1][kAudioSubDeviceUIDKey] as? String) == "uid-mic"
            && (subs[1][kAudioSubDeviceDriftCompensationKey] as? Int) == 1
        let missingUID = duplexDevice(99, 22, ops: dOps) == nil
        let failedCreate = duplexDevice(11, 22, ops: AudioDuplexOps(deviceUID: dOps.deviceUID, createAggregate: { _ in nil })) == nil
        check("audio devices: duplexDevice builds a private output-clocked aggregate descriptor with output before mic and handles missing UIDs / creation failures",
              validDesc && missingUID && failedCreate)
        // Verify hardware-test helper preserves both an existing output pick and absent defaults.
        AudioPick.output.set(AudioDevice(uid: "user-spk", name: "User Speakers"))
        preservingAudioOutputPick { AudioPick.output.set(nil) }
        let keptExisting = ud.string(forKey: "audioOut") == "user-spk" && ud.string(forKey: "audioOutName") == "User Speakers"
        ud.removeObject(forKey: "audioOut"); ud.removeObject(forKey: "audioOutName")
        preservingAudioOutputPick { AudioPick.output.set(AudioDevice(uid: "tmp", name: "Tmp")) }
        let keptAbsent = ud.object(forKey: "audioOut") == nil && ud.object(forKey: "audioOutName") == nil
        check("audio devices: preservingAudioOutputPick restores existing and absent audioOut preferences", keptExisting && keptAbsent)
    }
}

/// Saves and restores `audioOut` / `audioOutName` in `ud` (preserving absent keys) so hardware checks never clobber user defaults under `--selftest`.
private func preservingAudioOutputPick(_ body: () -> Void) {
    let saved = ["audioOut", "audioOutName"].map { ($0, ud.object(forKey: $0)) }
    defer {
        for (k, v) in saved { if let v { ud.set(v, forKey: k) } else { ud.removeObject(forKey: k) } }
    }
    body()
}

/// Real CoreAudio hardware integration checks for `pinAudio` / `duplexDevice` / `coreAudioDevices` (run via `--selftest` on a hardware Mac, never headless `--unittest`).
func runAudioDeviceHardwareTests(check: (String, Bool) -> Void) {
    let fake = AudioDevices.fake
    defer { AudioDevices.fake = fake }
    preservingAudioOutputPick {
        let def = systemAudioDevice(.output)
        // Supply a fake output device so `AudioPick.output.connected` yields synthetic ID 9000 and exercises real CoreAudio refusal.
        AudioDevices.fake = ([], [AudioDevice(uid: "test-spk", name: "Built-in Speakers")])
        autoreleasepool {
            let e = AVAudioEngine()
            AudioPick.output.set(nil)
            let none = e.outputNode.pin(.output)
            ud.set("unplugged-uid", forKey: "audioOut")
            let gone = e.outputNode.pin(.output)
            AudioPick.output.set(AudioDevice(uid: "test-spk", name: "Built-in Speakers"))
            let refused = e.outputNode.pin(.output), refusedOn = e.outputNode.currentDevice
            check("audio devices (hardware): an unpicked engine is left alone; a pick that's gone or refused ends on the system default",
                  none == .system && gone == .missing && refused == .missing && (def == nil || refusedOn == def) && pinAudio(nil, .output) == .missing)
        }
        AudioDevices.fake = nil
        autoreleasepool {
            if let def, let other = coreAudioDevices(kAudioDevicePropertyScopeOutput).first(where: { $0.0 != def }) {
                let e2 = AVAudioEngine()
                AudioPick.output.set(other.1)
                let moved = e2.outputNode.pin(.output) == .picked && e2.outputNode.currentDevice == other.0
                AudioPick.output.set(nil)
                let back = e2.outputNode.pin(.output) == .system && e2.outputNode.currentDevice == def
                AudioPick.output.set(other.1); e2.outputNode.pin(.output)
                ud.set("unplugged-uid", forKey: "audioOut")
                let fell = e2.outputNode.pin(.output) == .missing && e2.outputNode.currentDevice == def
                check("audio devices (hardware): a real second output is pinned, clearing the pick or unplugging it puts the engine back on the default", moved && back && fell)
            }
        }
        if let mic = coreAudioDevices(kAudioDevicePropertyScopeInput).first?.0, let out = coreAudioDevices(kAudioDevicePropertyScopeOutput).first(where: { $0.0 != mic })?.0 {
            let agg = duplexDevice(mic, out)
            let ins = { (d: AudioObjectID) in audioChannels(d, kAudioDevicePropertyScopeInput) }
            let both = agg.map { ins($0) == ins(out) + ins(mic) && ins($0) > 0 && audioChannels($0, kAudioDevicePropertyScopeOutput) > 0 }
            let listed = agg.map { id in coreAudioDevices(kAudioDevicePropertyScopeInput).contains { $0.0 == id } }
            agg.map { _ = AudioHardwareDestroyAggregateDevice($0) }
            check("audio devices (hardware): a separate mic and output join in one private device, the output's inputs before the mic's, kept out of Settings' lists",
                  both == true && listed == false)
        }
    }
}

/// Regression tests for Kokoro stop deadlock, stale async TTS callbacks, Gemini Live speaking wedges, and quick-type liveDrop.
func runVoicePipelineReliabilityTests(check: (String, Bool) -> Void) {
    func spin(_ secs: Double, until: () -> Bool = { false }) {
        let end = Date() + secs
        while !until() && Date() < end { RunLoop.main.run(until: min(end, Date() + 0.005)) }
    }
    func waitReady(_ fh: FileHandle, timeout: Double = 10.0) -> Bool {
        let deadline = Date() + timeout
        while Date() < deadline {
            var pfd = pollfd(fd: fh.fileDescriptor, events: Int16(POLLIN), revents: 0)
            let ms = max(1, Int32((deadline.timeIntervalSinceNow * 1000).rounded(.up)))
            let rc = poll(&pfd, 1, ms)
            if rc < 0 && errno == EINTR { continue }
            guard rc > 0, (pfd.revents & Int16(POLLIN)) != 0 else { return false }
            return (try? fh.read(upToCount: 1)) == Data("R".utf8)
        }
        return false
    }
    let tone = (0..<2400).map { Int16(10000 * sin(Double($0) / 10)) }.withUnsafeBytes { Data($0) }

    // 1. voice-1: Speech.stop() must terminate a stalled Kokoro process immediately and unblock Speech.q
    do {
        let s = Speech()
        let p = Process(), inPipe = Pipe(), outPipe = Pipe(), errPipe = Pipe()
        p.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        p.arguments = ["-c", "import sys, time; sys.stdin.readline(); sys.stderr.write('R'); sys.stderr.flush(); time.sleep(30)"]
        p.standardInput = inPipe; p.standardOutput = outPipe; p.standardError = errPipe
        try? p.run()
        defer {
            if p.isRunning { p.terminate(); p.waitUntilExit() }
            try? inPipe.fileHandleForWriting.close(); try? outPipe.fileHandleForReading.close()
            try? errPipe.fileHandleForReading.close()
        }
        s.proc = p; s.kin = inPipe.fileHandleForWriting; s.kout = outPipe.fileHandleForReading; s.ready = true; s.status = ""
        let kokoroDone = DispatchSemaphore(value: 0), nextDone = DispatchSemaphore(value: 0)
        s.q.async { _ = s.kokoro("stalled synthesis"); kokoroDone.signal() }
        let childReady = waitReady(errPipe.fileHandleForReading)  // bounded: child consumed stdin and is stalled in sleep
        s.stop()
        s.q.async { nextDone.signal() }
        let unblocked = kokoroDone.wait(timeout: .now() + 1.5) == .success && nextDone.wait(timeout: .now() + 1.5) == .success
        if unblocked && p.isRunning { p.waitUntilExit() }
        check("voice: Speech.stop() terminates a stalled Kokoro process and unblocks Speech.q (ready \(childReady), unblocked \(unblocked), running \(p.isRunning), speechReady \(s.ready), status \(s.status))",
              childReady && unblocked && !p.isRunning && !s.ready && s.proc == nil && s.status.isEmpty)
    }

    // 1b. Speech.warm() generation guards, stop during startup, stale completion after stop+warm, TOCTOU after stop, and no respawn on stop
    do {
        let savedKind = ud.string(forKey: "speech")
        ud.set("kokoro", forKey: "speech")
        let s = Speech()
        let marker = FileManager.default.temporaryDirectory.appendingPathComponent("gl-kokoro-warm-\(UUID().uuidString)")
        defer {
            s.kokoroLaunch = nil
            s.beforeKokoroRestart = nil
            s.stop()
            s.q.sync {}
            ud.set(savedKind, forKey: "speech")
            try? FileManager.default.removeItem(at: marker)
        }

        // Stop during warm() while kokoroRead("Ready.") is blocked
        let stallScript = """
        import pathlib, sys, time
        sys.stdin.readline()
        pathlib.Path(sys.argv[1]).write_text("R")
        time.sleep(30)
        """
        s.kokoroLaunch = { ("/usr/bin/python3", ["-c", stallScript, marker.path], nil) }
        s.warm()
        spin(10.0) { FileManager.default.fileExists(atPath: marker.path) && s.proc != nil }
        let stalledProc = s.proc
        s.stop()
        s.q.sync {}
        if let stalledProc, stalledProc.isRunning { stalledProc.waitUntilExit() }
        let stoppedWarm = stalledProc != nil && !(stalledProc?.isRunning ?? true) && s.proc == nil && !s.ready && s.kin == nil && s.kout == nil && s.status.isEmpty

        // Stale warm() completion (ok == true on SIGTERM) after stop() + newer warm() must not clobber newer proc/handles.
        // After flushing PCM on first SIGTERM, p1 waits for EOF on stdin, which only happens once warm()'s stale completion closes wIn on s.q.
        try? FileManager.default.removeItem(at: marker)
        let staleScript = """
        import pathlib, select, signal, struct, sys
        pcm = b"\\x01\\x00" * 4
        class GotTerm(Exception): pass
        def on_term(_s, _f):
            signal.signal(signal.SIGTERM, signal.SIG_IGN)
            sys.stdout.buffer.write(struct.pack("<I", len(pcm)) + pcm)
            sys.stdout.buffer.flush()
            raise GotTerm()
        signal.signal(signal.SIGTERM, on_term)
        sys.stdin.readline()
        try:
            pathlib.Path(sys.argv[1]).write_text("R")
            select.select([], [], [], 10)
        except GotTerm:
            sys.exit(0 if select.select([sys.stdin], [], [], 3)[0] and sys.stdin.read(1) == "" else 2)
        """
        let freshScript = """
        import struct, sys
        ready_pcm = b"\\x02\\x00" * 4
        reply_pcm = b"\\x09\\x00\\x08\\x00"
        if sys.stdin.readline():
            sys.stdout.buffer.write(struct.pack("<I", len(ready_pcm)) + ready_pcm)
            sys.stdout.buffer.flush()
        if sys.stdin.readline():
            sys.stdout.buffer.write(struct.pack("<I", len(reply_pcm)) + reply_pcm)
            sys.stdout.buffer.flush()
        """
        var launchCount = 0
        s.kokoroLaunch = {
            launchCount += 1
            if launchCount == 1 { return ("/usr/bin/python3", ["-c", staleScript, marker.path], nil) }
            return ("/usr/bin/python3", ["-c", freshScript], nil)
        }
        s.warm()
        spin(10.0) { FileManager.default.fileExists(atPath: marker.path) && s.proc != nil }
        let p1 = s.proc
        s.stop()
        s.warm()
        spin(10.0) { s.ready && s.proc !== p1 }
        spin(5.0) { !(p1?.isRunning ?? true) }  // p1 exits only after stale completion closes wIn on s.q
        s.q.sync {}
        let p2 = s.proc
        let freshPCM = s.q.sync { s.kokoro("second") }
        let staleIgnored = p1 != nil && !(p1?.isRunning ?? true) && p1?.terminationReason == .exit && p1?.terminationStatus == 0 && p2 != nil && p2 !== p1 && s.ready && freshPCM == Data([9, 0, 8, 0]) && s.status.isEmpty

        // TOCTOU: kokoro() running on q after stop() already cleared _ready/_proc (before stop's q.async clears kin/kout) must not corrupt status
        let inT = Pipe(), outT = Pipe()
        try? outT.fileHandleForWriting.close()
        defer { try? inT.fileHandleForWriting.close(); try? outT.fileHandleForReading.close() }
        let entered = DispatchSemaphore(value: 0), stopped = DispatchSemaphore(value: 0)
        var toctouData: Data? = Data([1])
        var toctouStatus = "unset"
        s.stop()
        s.q.sync {}
        s.kin = inT.fileHandleForWriting; s.kout = outT.fileHandleForReading; s.ready = true; s.status = ""
        s.q.async {
            entered.signal()
            _ = stopped.wait(timeout: .now() + 1.5)
            toctouData = s.kokoro("after stop")
            toctouStatus = s.status
        }
        _ = entered.wait(timeout: .now() + 1.5)
        s.stop()
        stopped.signal()
        s.q.sync {}
        let toctouClean = toctouData == nil && toctouStatus.isEmpty

        // Superseded warm(expectedGen:) and failed kokoro() interleaved with stop() must not respawn Kokoro or mutate stuck
        var respawnLaunches = 0
        s.kokoroLaunch = {
            respawnLaunches += 1
            return ("/usr/bin/python3", ["-c", "import time; time.sleep(10)"], nil)
        }
        let staleGen = s.stopGen
        s.stuck = "keep-stuck"
        s.stop()
        s.warm(expectedGen: staleGen)
        s.q.sync {}
        let noStaleWarm = respawnLaunches == 0 && s.proc == nil && s.stuck == "keep-stuck"
        s.stuck = nil

        let inE = Pipe(), outE = Pipe()
        try? outE.fileHandleForWriting.close()
        defer { try? inE.fileHandleForWriting.close(); try? outE.fileHandleForReading.close() }
        s.kin = inE.fileHandleForWriting; s.kout = outE.fileHandleForReading; s.ready = true; s.status = ""
        // Force stop() right between kokoro()'s failure ownership check and warm(expectedGen: g)
        s.beforeKokoroRestart = { s.stop() }
        s.q.sync { _ = s.kokoro("eof before stop") }
        s.beforeKokoroRestart = nil
        s.q.sync {}  // drain queued stop() cleanup and warm(expectedGen: g)
        let noRespawnAfterStop = respawnLaunches == 0 && s.proc == nil && !s.ready && s.status.isEmpty

        check("voice: Speech.warm() stop/stale/TOCTOU/respawn guards hold (stoppedWarm \(stoppedWarm), staleIgnored \(staleIgnored), toctou \(toctouClean), noStaleWarm \(noStaleWarm), noRespawn \(noRespawnAfterStop))",
              stoppedWarm && staleIgnored && toctouClean && noStaleWarm && noRespawnAfterStop)
    }

    // 2. voice-2: stale Kokoro/ElevenLabs async callbacks after stopAll() / hush() must not emit fallback notes or wipe a new turn's banner
    do {
        let sp = Speech.shared
        let savedKind = ud.string(forKey: "speech")
        let c = Core(session: -9013)
        let v = c.voice
        defer {
            sp.stop()
            sp.q.sync {}
            ud.set(savedKind, forKey: "speech")
            sp.status = ""
            v.stopAll()
            try? FileManager.default.removeItem(at: c.transcriptFile)
            try? FileManager.default.removeItem(at: c.questionsURL)
        }
        ud.set("kokoro", forKey: "speech")

        // 2a: late failure after stopAll() must not post a chat fallback message or set fallback
        let pFail = Process(), inFail = Pipe(), outFail = Pipe(), errFail = Pipe()
        pFail.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        pFail.arguments = ["-c", "import sys, time, struct; sys.stdin.readline(); sys.stderr.write('R'); sys.stderr.flush(); time.sleep(0.15); sys.stdout.buffer.write(struct.pack('<I', 0)); sys.stdout.buffer.flush()"]
        pFail.standardInput = inFail; pFail.standardOutput = outFail; pFail.standardError = errFail
        try? pFail.run()
        defer {
            if pFail.isRunning { pFail.terminate(); pFail.waitUntilExit() }
            try? errFail.fileHandleForReading.close()
        }
        sp.proc = pFail; sp.kin = inFail.fileHandleForWriting; sp.kout = outFail.fileHandleForReading; sp.ready = true; sp.status = ""
        v.on = true; v.isLive = false; v.muted = false; v.fallback = ""; v.toldFallback = ""
        let msgsBefore = c.msgs.count
        v.say("Stale failing line.")
        let failReady = waitReady(errFail.fileHandleForReading)  // bounded: Speech.q is inside kokoroRead
        v.stopAll()
        sp.q.sync {}
        spin(0.1)
        let noSpuriousFallback = failReady && !v.on && v.fallback.isEmpty && v.toldFallback.isEmpty && c.msgs.count == msgsBefore

        // 2b: late success after hush() must not wipe a newer turn's fallback banner
        let pOk = Process(), inOk = Pipe(), outOk = Pipe(), errOk = Pipe()
        pOk.executableURL = URL(fileURLWithPath: "/usr/bin/python3")
        pOk.arguments = ["-c", "import sys, time, struct; sys.stdin.readline(); sys.stderr.write('R'); sys.stderr.flush(); time.sleep(0.15); pcm = b'\\x01\\x00' * 8; sys.stdout.buffer.write(struct.pack('<I', len(pcm)) + pcm); sys.stdout.buffer.flush()"]
        pOk.standardInput = inOk; pOk.standardOutput = outOk; pOk.standardError = errOk
        try? pOk.run()
        defer {
            if pOk.isRunning { pOk.terminate(); pOk.waitUntilExit() }
            try? errOk.fileHandleForReading.close()
        }
        sp.proc = pOk; sp.kin = inOk.fileHandleForWriting; sp.kout = outOk.fileHandleForReading; sp.ready = true; sp.status = ""
        v.on = true; v.isLive = false; v.muted = false; v.fallback = ""
        v.say("Stale succeeding line.")
        let okReady = waitReady(errOk.fileHandleForReading)  // bounded: Speech.q is inside kokoroRead
        v.hush()
        v.fallback = "New turn fallback reason"
        sp.q.sync {}
        spin(0.1)
        let keptNewBanner = okReady && v.fallback == "New turn fallback reason"
        check("voice: stale Kokoro callbacks after stopAll() or hush() do not post fallback messages or wipe a new turn's banner (failReady \(failReady), stopClean \(noSpuriousFallback), okReady \(okReady), keptBanner \(keptNewBanner))",
              noSpuriousFallback && keptNewBanner)
    }

    // 3. voice-3: Gemini Live speaking must clear when !engine.isRunning or when trailing quiet PCM arrives after liveTurnDone()
    do {
        let v3a = Voice()
        defer { v3a.stopAll(); v3a.freshEngine() }
        v3a.on = true; v3a.isLive = true; v3a.live.api = .gemini
        attachOfflinePlayer(v3a)
        v3a.liveAudio(tone)
        v3a.liveTurnDone()
        spin(0.1)
        let stoppedEngineClear = !v3a.engine.isRunning && v3a.speaking == 0 && !v3a.holdsFloor
        v3a.speaking = 1
        v3a.liveTurnDone()
        spin(0.05)
        let manualSpeakingClear = v3a.speaking == 0 && !v3a.holdsFloor

        let v3b = Voice()
        defer { v3b.stopAll(); v3b.freshEngine() }
        v3b.on = true; v3b.isLive = true; v3b.live.api = .gemini; v3b.vp = false
        attachOfflinePlayer(v3b, start: true)
        var trailingQuietClear = false
        var nextAudibleKept = false
        var tailNote = ""
        if v3b.engine.isRunning {
            var tailCallbacks: [(delay: Double, run: () -> Void)] = []
            v3b.scheduleLiveTail = { delay, work in tailCallbacks.append((delay, work)) }

            v3b.liveAudio(tone)
            let started = v3b.speaking == 1
            v3b.liveTurnDone()
            v3b.liveAudio(Data(count: 1920))  // trailing 960-frame silent chunk after turnComplete
            drainOfflineEngine(v3b.engine, format: v3b.speechFormat) { tailCallbacks.count == 1 }
            spin(2.0) { tailCallbacks.count == 1 }
            let tailArmed = tailCallbacks.count == 1 && tailCallbacks[0].delay == 0.5 && v3b.speaking == 1
            if !tailCallbacks.isEmpty { tailCallbacks.removeFirst().run() }
            trailingQuietClear = started && tailArmed && v3b.speaking == 0 && !v3b.holdsFloor

            // Positive case: genuinely audible next turn during the 0.5s tail keeps speaking active until its own turnDone
            v3b.liveAudio(tone)
            v3b.liveTurnDone()
            drainOfflineEngine(v3b.engine, format: v3b.speechFormat) { tailCallbacks.count == 1 }
            spin(2.0) { tailCallbacks.count == 1 }
            let turn1Tail = tailCallbacks.isEmpty ? nil : tailCallbacks.removeFirst()
            v3b.liveAudio(tone)
            turn1Tail?.run()
            let stayedForAudible = turn1Tail?.delay == 0.5 && v3b.speaking == 1
            v3b.liveTurnDone()
            drainOfflineEngine(v3b.engine, format: v3b.speechFormat) { tailCallbacks.count == 1 }
            spin(2.0) { tailCallbacks.count == 1 }
            let turn2Tail = tailCallbacks.isEmpty ? nil : tailCallbacks.removeFirst()
            turn2Tail?.run()
            nextAudibleKept = stayedForAudible && turn2Tail?.delay == 0.5 && v3b.speaking == 0
            tailNote = ", armed \(tailArmed), t1 \(turn1Tail != nil), t2 \(turn2Tail != nil)"
        }
        check("voice: Gemini Live speaking clears on stopped engine and after trailing silent PCM past liveTurnDone (running \(v3b.engine.isRunning), stopped \(stoppedEngineClear), manual \(manualSpeakingClear), trailing \(trailingQuietClear), audibleKept \(nextAudibleKept)\(tailNote))",
              stoppedEngineClear && manualSpeakingClear && trailingQuietClear && nextAudibleKept)
    }

    // 4. voice-4: quick-type while Gemini Live is speaking keeps dropping residual audio until a real turn boundary, then clears liveDrop
    do {
        let c4 = Core(session: -9014)
        let v4 = c4.voice
        let savedSSH = sshOverride
        var finishTurn: ((Int32) -> Void)?
        sshOverride = { _, _, _, _, onExit in finishTurn = onExit; return Process() }
        geminiEnv.lock.lock()
        let savedGeminiEnvRead = geminiEnv.read, savedGeminiEnvUnanswered = geminiEnv.unanswered
        geminiEnv.read = (true, nil); geminiEnv.unanswered = false
        geminiEnv.lock.unlock()
        keyLock.lock(); let savedGeminiKey = keys["gemini"]; keys["gemini"] = .some(nil); keyLock.unlock()
        defer {
            finishTurn?(0)
            sshOverride = savedSSH
            v4.awaitTimeout = 8.0
            v4.stopAll(); v4.freshEngine()
            geminiEnv.lock.lock()
            geminiEnv.read = savedGeminiEnvRead; geminiEnv.unanswered = savedGeminiEnvUnanswered
            geminiEnv.lock.unlock()
            keyLock.lock(); keys["gemini"] = savedGeminiKey; keyLock.unlock()
            try? FileManager.default.removeItem(at: c4.transcriptFile)
            try? FileManager.default.removeItem(at: c4.questionsURL)
        }
        v4.on = true; v4.isLive = true; v4.live.api = .gemini; v4.vp = false
        attachOfflinePlayer(v4, start: true)
        var droppedOld = false
        var stayedDroppedOnTypedSay = false
        var spokeAfterTurnDone = false
        var spokeAfterInterrupted = false
        var postTurnDoneTypedPlaysNext = false
        var saidBeforeAudioStopped = false
        var multiBatchPendingKept = false
        var cancelledWhileOpenClean = false
        var timeoutCleanupWorks = false
        var clearedOnHandedSay = false
        if v4.engine.isRunning {
            // 4a: Mid-turn quick-type (before .turnDone) drops old speech and keeps liveDrop true across a typed say() (readCall == nil)
            v4.liveAudio(tone)
            v4.typed("check PR 42")
            droppedOld = v4.liveDrop && v4.speaking == 0
            v4.say("PR 42 has green CI.")
            v4.liveAudio(tone)
            stayedDroppedOnTypedSay = v4.liveDrop && v4.speaking == 0
            // .turnDone ends the hushed turn and clears liveDrop so subsequent audio plays
            v4.onLive(.turnDone)
            let clearedOnTurnDone = !v4.liveDrop && !v4.liveTurnOpen
            v4.liveAudio(tone)
            spokeAfterTurnDone = clearedOnTurnDone && v4.speaking == 1
            // 4b: .interrupted clears liveDrop after a mid-turn hush() so subsequent audio plays
            v4.hush()
            let droppedOnHush = v4.liveDrop && v4.speaking == 0
            v4.onLive(.interrupted)
            let clearedOnInterrupted = !v4.liveDrop && !v4.liveTurnOpen
            v4.liveAudio(tone)
            spokeAfterInterrupted = droppedOnHush && clearedOnInterrupted && v4.speaking == 1
            v4.onLive(.turnDone)
            v4.silence()
            // 4c: Quick-type AFTER .turnDone while a pending cue (awaiting != nil, trailing transcript) and 0.5s tail still hold speaking == 1 must NOT strand liveDrop == true
            let tailRun = Run("status?"); tailRun.handOff = "call_tail_4"
            c4.run = tailRun; v4.calls.insert("call_tail_4"); v4.muted = false
            v4.say("Build is green.")
            v4.flushLive()
            let pendingQueued = v4.awaiting != nil && v4.livePendingReads.count == 1
            v4.liveAudio(tone)
            v4.onLive(.turnDone)  // transcript hasn't arrived yet, so awaiting stays non-nil during playback tail
            let stillDrainingWithAwaiting = pendingQueued && v4.awaiting != nil && v4.speaking == 1 && !v4.liveTurnOpen && v4.livePendingReads.isEmpty
            c4.run = nil; v4.calls.remove("call_tail_4")
            v4.typed("follow up during tail")
            let tailClearedCleanly = v4.speaking == 0 && !v4.liveDrop && v4.awaiting == nil
            v4.onLive(.said("Build is green."))  // trailing transcript after turnDone
            v4.say("Typed tail reply.")
            v4.liveAudio(tone)
            postTurnDoneTypedPlaysNext = stillDrainingWithAwaiting && tailClearedCleanly && !v4.liveDrop && v4.speaking == 1
            v4.onLive(.turnDone)
            v4.silence()
            // 4d: .said arriving before the first audible chunk clears awaiting while livePendingReads stays non-empty, so hush() still drops the cancelled reply's audio until .turnDone
            let preRun = Run("pre-audio?"); preRun.handOff = "call_pre_4"
            c4.run = preRun; v4.calls.insert("call_pre_4"); v4.muted = false
            v4.say("Deploy finished.")
            v4.flushLive()
            v4.onLive(.said("Deploy finished."))
            let cueClearedBeforeAudio = v4.awaiting == nil && !v4.liveTurnOpen && v4.livePendingReads.count == 1
            v4.hush()
            let hushedPreAudio = v4.liveDrop && v4.livePendingReads.isEmpty
            v4.liveAudio(tone)
            let droppedCancelledAudio = v4.speaking == 0 && v4.liveDrop
            v4.onLive(.turnDone)
            v4.liveAudio(tone)
            saidBeforeAudioStopped = cueClearedBeforeAudio && hushedPreAudio && droppedCancelledAudio && !v4.liveDrop && v4.speaking == 1
            c4.run = nil; v4.calls.remove("call_pre_4")
            v4.onLive(.turnDone)
            v4.silence()
            // 4e: Multi-batch: A's .said before A's audio flushes B (2 pending); A's first audio pops only A so B remains hushable after A's .turnDone
            let runA = Run("first?"); runA.handOff = "call_A4"
            c4.run = runA; v4.calls.insert("call_A4"); v4.calls.insert("call_B4"); v4.muted = false
            v4.say("Alpha done.")
            v4.flushLive()
            v4.queueRead("call_B4", ["Beta done."])
            v4.onLive(.said("Alpha done."))  // flushes B before A's audio arrives
            let twoPending = v4.livePendingReads.count == 2
            v4.liveAudio(tone)  // opens A, pops only A
            let oneLeftAfterA = v4.liveTurnOpen && v4.livePendingReads.count == 1
            v4.onLive(.turnDone)  // closes A, keeps B pending
            v4.silence()
            let bStillPending = !v4.liveTurnOpen && v4.livePendingReads.count == 1
            v4.hush()
            let hushedB = v4.liveDrop && v4.livePendingReads.isEmpty
            v4.liveAudio(tone)  // B's audio must be dropped
            let droppedB = v4.speaking == 0 && v4.liveDrop
            v4.onLive(.turnDone)
            v4.liveAudio(tone)
            multiBatchPendingKept = twoPending && oneLeftAfterA && bStillPending && hushedB && droppedB && !v4.liveDrop && v4.speaking == 1
            c4.run = nil; v4.calls.remove("call_A4"); v4.calls.remove("call_B4")
            v4.onLive(.turnDone)
            v4.silence()
            // 4f: Cancelling queued batch B while batch A is speaking removes B's pending entry so A's tail quick-type does not strand liveDrop
            let runC1 = Run("one?"); runC1.handOff = "call_C1"
            c4.run = runC1; v4.calls.insert("call_C1"); v4.calls.insert("call_C2"); v4.muted = false
            v4.say("One ready.")
            v4.flushLive()
            v4.liveAudio(tone)  // A speaking (liveTurnOpen == true, pending empty)
            v4.queueRead("call_C2", ["Two ready."])
            v4.onLive(.said("One ready."))  // flushes B while A is speaking
            let bQueuedWhileOpen = v4.liveTurnOpen && v4.livePendingReads.count == 1
            v4.onLive(.cancelled("call_C2"))  // cancels B while A is still open
            let bRemovedWhileOpen = v4.liveTurnOpen && v4.livePendingReads.isEmpty
            v4.onLive(.turnDone)  // A finishes, draining tail with speaking == 1
            c4.run = nil; v4.calls.remove("call_C1"); v4.calls.remove("call_C2")
            v4.typed("follow up after cancel")
            let cancelTailClean = v4.speaking == 0 && !v4.liveDrop
            v4.say("Typed reply after cancel.")
            v4.liveAudio(tone)
            cancelledWhileOpenClean = bQueuedWhileOpen && bRemovedWhileOpen && cancelTailClean && !v4.liveDrop && v4.speaking == 1
            v4.onLive(.turnDone)
            v4.silence()
            // 4g: awaitTimeout clears stale pending reads when idle (!liveTurnOpen) and preserves them when another turn is open (liveTurnOpen)
            v4.awaitTimeout = 0.05
            let runT1 = Run("t1?"); runT1.handOff = "call_T1"
            c4.run = runT1; v4.calls.insert("call_T1"); v4.muted = false
            v4.say("Idle timeout batch.")
            v4.flushLive()
            spin(0.25) { v4.awaiting == nil }
            let idleTimeoutCleared = v4.awaiting == nil && v4.livePendingReads.isEmpty
            v4.hush()
            let idleHushClean = !v4.liveDrop
            v4.liveAudio(tone)
            let idlePlaysAfter = v4.speaking == 1
            v4.onLive(.turnDone)
            v4.silence()
            // Timeout while another turn is open must preserve pending B until B starts or is hushed
            v4.liveAudio(tone)  // open turn A
            let runT2 = Run("t2?"); runT2.handOff = "call_T2"
            c4.run = runT2; v4.calls.insert("call_T2"); v4.muted = false
            v4.say("Open timeout batch.")
            v4.flushLive()
            spin(0.25) { v4.awaiting == nil }
            let openTimeoutPreserved = v4.awaiting == nil && v4.liveTurnOpen && v4.livePendingReads.count == 1
            v4.onLive(.turnDone)  // close turn A
            v4.silence()
            v4.hush()
            let openHushDropped = v4.liveDrop && v4.livePendingReads.isEmpty
            v4.liveAudio(tone)
            let openDroppedB = v4.speaking == 0
            v4.onLive(.turnDone)
            v4.liveAudio(tone)
            timeoutCleanupWorks = idleTimeoutCleared && idleHushClean && idlePlaysAfter && openTimeoutPreserved && openHushDropped && openDroppedB && !v4.liveDrop && v4.speaking == 1
            c4.run = nil; v4.calls.remove("call_T1"); v4.calls.remove("call_T2")
            v4.awaitTimeout = 8.0
            // 4h: say() WITH an active readCall clears liveDrop when handing a spoken reply to Live
            v4.hush()
            let droppedBeforeHanded = v4.liveDrop
            let spokenRun = Run("spoken question"); spokenRun.handOff = "call_live_4"
            c4.run = spokenRun; v4.calls.insert("call_live_4"); v4.muted = false
            v4.say("Spoken reply.")
            clearedOnHandedSay = droppedBeforeHanded && !v4.liveDrop
            c4.run = nil; v4.calls.remove("call_live_4")
        }
        // 4i: stopAll() + openLive() starts with liveDrop == false, liveTurnOpen == false, and livePendingReads empty
        v4.liveTurnOpen = true; v4.livePendingReads = [(1, "stale")]
        v4.stopAll()
        v4.on = true; v4.isLive = true; v4.openLive()
        let clearedOnReopen = !v4.liveDrop && !v4.liveTurnOpen && v4.livePendingReads.isEmpty
        spin(0.5) { !v4.on }  // wait for stubbed openLive() key lookup to finish before restoring geminiEnv
        check("voice: quick-type in Gemini Live drops mid-turn/pre-audio speech until boundary without stranding liveDrop after turnDone (running \(v4.engine.isRunning), droppedOld \(droppedOld), stayedDropped \(stayedDroppedOnTypedSay), turnDone \(spokeAfterTurnDone), interrupted \(spokeAfterInterrupted), postTurnDone \(postTurnDoneTypedPlaysNext), preAudioStop \(saidBeforeAudioStopped), multiBatch \(multiBatchPendingKept), cancelWhileOpen \(cancelledWhileOpenClean), timeout \(timeoutCleanupWorks), handedSay \(clearedOnHandedSay), reopen \(clearedOnReopen))",
              droppedOld && stayedDroppedOnTypedSay && spokeAfterTurnDone && spokeAfterInterrupted && postTurnDoneTypedPlaysNext && saidBeforeAudioStopped && multiBatchPendingKept && cancelledWhileOpenClean && timeoutCleanupWorks && clearedOnHandedSay && clearedOnReopen)
    }

    // 5. voice-5: GPT-Live burst silence (>0.8s received ahead of playback) marks speaking quiet without discarding queued audio
    do {
        let burstTone = (0..<2400).map { Int16(10000 * sin(Double($0) / 10)) }.withUnsafeBytes { Data($0) }
        var counts = [Int]()
        var quietStates = [Bool]()
        var nextTurnLoud = 0
        for silentPackets in [8, 9] {  // 800 ms (below 0.8 s threshold) and 900 ms (triggers quiet())
            let v5 = Voice()
            defer { v5.stopAll(); v5.freshEngine() }
            v5.on = true; v5.isLive = true; v5.live.api = .openAI
            attachOfflinePlayer(v5, start: true, outputVolume: 1)
            v5.onLive(.audio(burstTone))
            let out = AVAudioPCMBuffer(pcmFormat: v5.speechFormat, frameCapacity: 4096)!
            let preStatus = try? v5.engine.renderOffline(256, to: out)
            for _ in 0..<silentPackets { v5.onLive(.audio(Data(count: 4800))) }  // 100 ms silence @ 24 kHz Int16
            quietStates.append(v5.speaking == 0)
            let renderStatus = try? v5.engine.renderOffline(4096, to: out)
            let loud: Int
            if preStatus == .success && renderStatus == .success, let ch = out.floatChannelData?[0] {
                loud = (0..<Int(out.frameLength)).filter { abs(ch[$0]) > 0.01 }.count
            } else {
                loud = 0
            }
            counts.append(loud)
            if silentPackets == 9 {
                // Drain 16384 of the remaining 20608 silent frames (4224 left, so the player queue has not run dry),
                // enqueue a second turn, then render 3 × 4096 frames (12288 > 4224 + 960 cushion + 2400 tone) and count audible output.
                let silentDrain = AVAudioPCMBuffer(pcmFormat: v5.speechFormat, frameCapacity: 4096)!
                for _ in 0..<4 { _ = try? v5.engine.renderOffline(4096, to: silentDrain) }
                v5.onLive(.audio(burstTone))
                for _ in 0..<3 {
                    if (try? v5.engine.renderOffline(4096, to: out)) == .success, let ch = out.floatChannelData?[0] {
                        nextTurnLoud += (0..<Int(out.frameLength)).filter { abs(ch[$0]) > 0.01 }.count
                    }
                }
            }
        }
        let burstPreserved = counts.count == 2 && counts.allSatisfy { $0 > 1000 }
            && quietStates == [false, true] && nextTurnLoud > 1000
        check("voice: GPT-Live burst silence preserves queued audio output (samples800_900 \(counts), quiet800_900 \(quietStates), nextTurn \(nextTurnLoud))",
              burstPreserved)
    }
}

/// Attach `v.player` in `.offline` manual-rendering mode so unit tests never open a CoreAudio hardware I/O unit
/// (which can stall inside `ATGetDefaultDeviceAggregateID` / `coreaudiod` on headless CI VMs).
private func attachOfflinePlayer(_ v: Voice, start: Bool = false, outputVolume: Float = 0) {
    do {
        try v.engine.enableManualRenderingMode(.offline, format: v.speechFormat, maximumFrameCount: 4096)
        v.engine.attach(v.player)
        try v.engine.link(v.player, to: v.engine.mainMixerNode, format: v.speechFormat)
        if start {
            v.engine.mainMixerNode.outputVolume = outputVolume
            try v.engine.start()
        }
    } catch {
        preconditionFailure("offline audio engine setup failed: \(error)")
    }
}

/// Pull scheduled frames through an offline `AVAudioEngine` in small chunks until `until()` is met
/// so `.dataConsumed` callbacks fire without overshooting into a large underrun gap that drops later `at: nil` buffers.
private func drainOfflineEngine(_ engine: AVAudioEngine, format: AVAudioFormat, maxFrames: AVAudioFrameCount = 8192, chunkFrames: AVAudioFrameCount = 256, until: () -> Bool = { false }) {
    guard let out = AVAudioPCMBuffer(pcmFormat: format, frameCapacity: chunkFrames) else { return }
    var renderedTotal: AVAudioFrameCount = 0
    while !until() && renderedTotal < maxFrames {
        let chunk = min(chunkFrames, maxFrames - renderedTotal)
        guard (try? engine.renderOffline(chunk, to: out)) == .success else { break }
        renderedTotal += out.frameLength > 0 ? min(maxFrames - renderedTotal, out.frameLength) : chunk
        RunLoop.main.run(until: Date() + 0.002)
    }
}

extension AVAudioIONode {
    /// The device the node's unit is on.
    var currentDevice: AudioDeviceID? {
        withUnit { u in
            var d = AudioDeviceID(0), n = UInt32(MemoryLayout<AudioDeviceID>.size)
            guard let u, AudioUnitGetProperty(u, kAudioOutputUnitProperty_CurrentDevice, kAudioUnitScope_Global, 0, &d, &n) == noErr else { return nil }
            return d
        }
    }
}

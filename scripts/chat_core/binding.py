"""Question-binding classifier and commit-SHA attribution helpers for Chief chat.

Stdlib-only (plus Tier-0 `_gl.harnesses_gen`): never mutates `sys.path` and never
imports top-level `scripts/*.py` modules directly.
"""
from __future__ import annotations

import re

from _gl.harnesses_gen import HARNESS_IDS

# A chat question binds to the request head only when its action is commit-specific (#477/#482, 2026-12-09: a push between
# "turn full send on for #477 and #482?" and "Both" closed it twice, though full send is meant to follow new pushes).
# Safety: an answer may only act on the commit it was asked about when the action consumes that commit, so a merge, approval,
# push, delete (and their kin below) keeps the head and target-branch check. Fail closed: a question is released from it only
# when it names a recognised commit-independent action AND no commit-bound word at all ("full send … then merge" stays bound).
# The MR, branch, goal, open/closed and done checks apply to every question.
COMMIT_ACTION_RE = re.compile(
    r"\b(merg\w*|approv\w*|lgtm|sign[- ]?off|accept\w*|land\w*|ship\w*|(force[- ]?)?push\w*|delet\w*|remov\w*|rm|prune\w*|"
    r"clean[- ]?up\w*|clos\w*|reopen\w*|archiv\w*|discard\w*|drop\w*|reset\w*|revert\w*|rebas\w*|squash\w*|cherry[- ]?pick\w*|"
    r"commit\w*|undraft\w*|draft\w*|ready|automerge\w*|release\w*|deploy\w*|tag\w*|publish\w*|finish\w*|verif\w*|"
    r"kill\w*|trash\w*|nuke\w*|wip(e|es|ed|ing)|destroy\w*|tear(s|ing)? ?down|teardown|abandon\w*|"
    r"roll\w*( (it|them|this|that|those|these))?[- ]?back|amend\w*|retarget\w*|update (the |its |their )?branch\w*)\b"
)
FREE_ACTION_RE = re.compile(
    r"\b(full[- ]?send|steward\w*|watch\w*|keep an eye|look (into|at)|investigat\w*|check on|nudg\w*|remind\w*|hold|pause\w*|"
    r"(start|spin up|open|create|make|kick off|launch)( (a|an|another|one|the))?( new)? (space|workspace|worktree|task|agent)s?)\b"
)
# What full send is ("it will drive them to merge", "auto-merges when green") follows every new push by definition, so a
# full-send question that explains itself isn't bound by those words. Only said of full send, it or Chief, and never "now":
# an offer to take something to merge ("or I can take it to merge now") still binds, as does any other commit word.
FULL_SEND_MERGE_RE = re.compile(
    r"\b(it|it'll|that|that'll|this|which|full send|chief)( will| would| lets chief| let chief| has chief)? "
    r"(drive|drives|take|takes|carry|carries)( (it|them|both|each|all))?( all the way| through)? to (a )?merge\b"
    r"(?! (now|right away|immediately|today|tonight))|"
    r"\bauto-?merg\w*( (it|them|both|each))?( once| when| as soon as) (it'?s |they'?re |it is |they are )?(green|passing)\b"
)


# Fail closed on phrasing too (verify of #492: "watch #42 and fast-forward main?", "… and request changes?" and "… and post
# the review?" named no listed word). Every clause of the ask must be filler or a target, a recognised commit-free action
# with only a target as its object (full send, steward, watch, hold, …), an agent-direction task ("have it take the change
# through review", "tell the agent to fix …"), or one that takes a description (a new space, investigate) whose description is
# a noun phrase or "to <build verb> …"; right after such a description, a short noun phrase carries it on ("start a space to
# fix the panel and the button"). Anything else (an unlisted verb, "into main", "by fast-forwarding it") binds the question,
# so an action nobody listed stays head-bound instead of needing a new word above.
_FREE_TARGET_HEAD_RE = re.compile(
    r"((turn|switch|put|set|leave|keep)( \S+)?( on| off)? |(enable|disable|start|stop|pause|resume|try|use) )?full[- ]?send|"
    r"(put|add|move|set) (#\d+|it|them|both|all|each|the \w+) (in|into|to|on) full[- ]?send|steward\w*|(keep )?watch\w*|"
    r"keep an eye( on)?|check on|nudg\w*|remind\w*|keep (#\d+|it|them|both|all) on hold|hold|pause\w*|"
    r"let (you|me) know|ping|notify|tell (you|me)"
)
_FREE_DESCRIBED_HEAD_RE = re.compile(
    r"look (into|at)|investigat\w*|"
    r"(start|spin up|open|create|make|kick off|launch)( (a|an|another|one|the))?( new)? (space|workspace|worktree|task|agent)s?"
)
_MD_LINK_RE = re.compile(r'\[([^\[\]\n]*)\]\([^()\s]*(?:\([^()\s]*\)[^()\s]*)*(?:\s+"[^"\n]*")?\)')
_AGENT_BUILD_VERBS = frozenset((
    "address", "fix", "add", "build", "implement", "write", "debug", "diagnose", "find", "design", "prototype",
    "test", "improve", "refactor", "rework", "tidy", "polish", "document", "explain", "research",
    "reproduce", "repro", "clarify", "rename", "split", "simplify",
))
_AGENT_LANDING_RE = re.compile(r"\b(?:fast[- ]?forward\w*|lifecycles?|roll[- ]?outs?)\b")
_AGENT_REF_RE = rf"(?:it|them|the agent|an agent|that agent|this agent|the worker|that worker|{'|'.join(re.escape(h) for h in sorted(HARNESS_IDS))})"
_AGENT_DIRECT_RE = rf"(?:have|tell|ask|let|get|send) {_AGENT_REF_RE}(?: to)? "
_AGENT_COMPLETE_WORK_RE = (
    r"take (?:(?:the|this|that|its|their) )?(?:change|pr|mr|work|fix|branch|feature|patch|diff|it|[#!]\d+) "
    r"through (?:review|reviews|ci|tests|testing|checks|the (?:review|checks))\b|"
    r"(?:keep|continue) working\b|look (?:into|at)\b|investigat\w*|check on\b|"
    r"run (?:the )?(?:tests?|checks?|ci|lint|linter|suite)\b"
)
_AGENT_OBJECT_WORK_RE = rf"work on\b|continue with\b|(?:{'|'.join(sorted(_AGENT_BUILD_VERBS))})\b"
_FREE_AGENT_COMPLETE_RE = re.compile(rf"{_AGENT_DIRECT_RE}(?:{_AGENT_COMPLETE_WORK_RE})")
_FREE_AGENT_OBJECT_RE = re.compile(rf"{_AGENT_DIRECT_RE}(?:{_AGENT_OBJECT_WORK_RE})")
_FREE_AGENT_HEAD_RE = re.compile(rf"{_AGENT_DIRECT_RE}(?:{_AGENT_COMPLETE_WORK_RE}|{_AGENT_OBJECT_WORK_RE})")
# Narrowing option ("Just finish this change") only stays commit-free when the ask itself directs an agent on work, never
# when paired with "watch #42", "investigate #42", or "when green" (which means merge/land when green).
_NARROW_WORK_OPT_RE = re.compile(
    r"(?:(?:yes|yeah|yep|ok|okay|sure),?\s+)?(?:just|only)\s+finish\s+(?:this|the)\s+(?:change|fix|task|work|review)"
)
_DECLINE_OPT_RE = re.compile(
    r"(?:(?:no|nope|nah),?\s*)?(?:not now|later|never mind|cancel|wait|skip|neither|none|nothing|"
    r"leave (?:it|them|both|all)(?: (?:alone|be|for now))?)|(?:no|nope|nah)"
)
# An ask with no action of its own takes it from the status prose head_bound skips ("#42 is ready to merge. Do you want to,
# or watch #42?"). These read clauses _clause_free already calls filler, so an opener or a referent needs no wording list.
_ELLIPTICAL_OPENER_RE = re.compile(
    r"(?:(?:so|or|and|just|also|then|please|you|i|we)\s+)*"
    r"(?:do|would|will|can|could|should|shall|may|might|want|wanna|like|i'd|i'll|we'd|we'll|let's|let (?:me|us))\b"
)
# "if you want (me to)" asks for nothing itself beside an action, but "I'll hold it unless you want me to" asks for the other thing.
_ASK_ASIDE_RE = re.compile(
    r",? ?\b(?:(?:if|when|whenever|where|wherever|while|once|as)\b(?P<to> )|(?:unless|until|till) )(?:you|i|we|it|they)(?:'d)?"
    r"(?: (?:want|like|can|could|would|should))+\b(?(to)(?: (?:me|us))?(?: to\b)?|(?! (?:me|us|to)\b)),?"
)
_ASK_PIECE_RE = re.compile(r"[,;|()\[\]—–&:…]+|\.{3}|\s-\s")
_ASK_CONJ_RE = re.compile(r"\b(?:and|before|after|once|when|if|unless|until|till|while)\b")
_REFERENT_WORDS = frozenset(("yes", "that", "this", "it", "them", "these", "those", "both", "all", "each", "either"))
_TARGET_SET_WORDS = frozenset(("both", "all", "each", "either", "them"))
_DECLINE_WORDS = frozenset(("not", "no", "nothing", "neither", "leave"))
_LEAD_WORDS = frozenset((
    "i", "we", "you", "me", "us", "it", "they", "them", "can", "could", "would", "will", "shall", "should", "may", "might",
    "also", "just", "only", "then", "now", "please", "want", "wanna", "like", "to", "does", "ok",
    "okay", "yes", "no", "sure", "i'd", "i'll", "we'll", "let's", "both", "either", "neither", "all", "each", "this",
    "these", "those", "so", "here", "there", "it'll", "they'll", "options", "option", "recommend", "suggest", "rather", "instead",
))
_REFERENT_FILLER = _LEAD_WORDS | frozenset(("that", "one", "what", "about", "how", "too", "right", "of", "other"))
_BENIGN_WORDS = _LEAD_WORDS | frozenset((
    "the", "a", "an", "its", "their", "one", "ones", "for", "on", "off", "in", "of", "at", "about", "pr", "prs", "mr",
    "mrs", "ci", "pipeline", "pipelines", "checks", "tests", "green", "red", "passes", "passing", "fails",
    "failing", "runs", "running", "pending", "queued", "done", "is", "are", "it's", "they're", "be", "not", "later",
    "again", "tomorrow", "today", "nothing", "leave", "rest", "other", "others", "same", "too", "as", "well", "why",
    "what", "how", "lets", "chief", "new", "comments", "updates", "activity", "right",
))
_NOUN_LEAD = frozenset((
    "the", "a", "an", "its", "their", "his", "her", "my", "our", "your",
))
_ANAPHORIC_OBJ_WORDS = _LEAD_WORDS | _NOUN_LEAD | frozenset(("one", "ones", "out", "up", "on", "of", "for", "with", "about", "at", "in"))
_BUILD_VERBS = _AGENT_BUILD_VERBS | frozenset((
    "figure", "work", "handle", "cover", "support", "track", "sort", "make", "speed",
    "fixing", "adding", "building", "implementing", "writing", "debugging", "diagnosing", "finding", "designing",
    "prototyping", "testing", "improving", "refactoring", "reworking", "documenting", "researching", "reproducing",
    "handling", "making",
))
_QUESTION_OPENER_RE = re.compile(r"^((do|would|could|can|shall|should|will) (you|i|we)( (want|like))?( me| us)?( to)?|let (me|us))\b ?")
_BASE_COMMIT_IMP_PAT = (
    r"(?:merge|approve|lgtm|sign[- ]?off|accept|land|ship|(?:force[- ]?)?push|delete|remove|rm|prune|"
    r"clean[- ]?up|close|reopen|archive|discard|drop|reset|revert|rebase|squash|cherry[- ]?pick|"
    r"undraft|draft|automerge|release|deploy|tag|publish|finish|verify|kill|trash|nuke|wipe|destroy|"
    r"tear ?down|abandon|roll(?: (?:it|them|this|that|those|these))?[- ]?back|amend|retarget|"
    r"fast[- ]?forward|update (?:the |its |their )?branch\w*|"
    r"commit (?:it|them|this|that|the|all|everything|changes?|my|our|your|[#!]\d+))\b"
)
_BASE_COMMIT_IMP_RE = re.compile(_BASE_COMMIT_IMP_PAT)
# a statement (prose the question stands on) still counts as an ask when it says what will happen: "It goes in when green."
_STATEMENT_PLAN_RE = re.compile(
    r"\b(will|'ll|would|'d|going to|gonna|about to|plan(?:ning)? to|goes|gets|can(?!'t|not)|could|should|shall|then)\b|"
    r"\b(?:plan|recommendation|suggestion|proposal|next step)s?\s+(?:is|are)\s+to\b|"
    rf"\b(?:is|are)\s+to\s+{_BASE_COMMIT_IMP_PAT}|"
    r"\b(?:on your (?:yes|say[- ]?so|ok|okay|approval|go[- ]?ahead)|(?:once|if|when) you (?:say|approve|confirm))\b"
)
_PRESENT_COMMIT_VERB_RE = re.compile(
    r"\b(merges|approves|accepts|signs[- ]?off|lands|ships|(?:force[- ]?)?pushes|deletes|removes|prunes|"
    r"cleans[- ]?up|closes|reopens|archives|discards|drops|resets|reverts|rebases|squashes|cherry[- ]?picks|"
    r"commits|undrafts|drafts|automerges|releases|deploys|tags|publishes|finishes|verifies|kills|trashes|nukes|"
    r"wipes|destroys|tears ?down|abandons|rolls(?: (?:it|them|this|that|those|these))?[- ]?back|amends|retargets|"
    r"updates (?:the |its |their )?branch\w*)\b"
)
_COUNT_NOUN_WORDS = frozenset(("commits", "pushes", "releases", "deploys", "tags", "drafts"))
_PLURAL_NOUN_PRE_RE = re.compile(
    r"(?:\b(?:the|these|those|my|your|our|their|its|his|her|no|zero|two|three|four|five|six|seven|eight|nine|ten|"
    r"both|any|some|few|many|several|more|most|other|extra|new|old|last|latest|recent|prior|previous|earlier|"
    r"open|pending|remaining|failed|failing|passing|\d+)\s+)$"
)
_NON_COUNT_NUM_RE = re.compile(r"(?:(?:pr|mr)s?\s+|[#!/_-])\d+\s+$")
_STATUS_MERGEABLE_RE = re.compile(r"\bmerges\s+(?:cleanly|without\s+(?:any\s+)?conflicts?)\b")
_FIRST_PERSON_PROG_RE = re.compile(r"\b(?:i'm|we're|i\s+am|we\s+are)\b")
_FIRST_PERSON_DONE_NEG_RE = re.compile(r"^\s*(?:not|never|done|finished)\b")
_PROG_COMMIT_GERUND_PAT = (
    r"(?:(?:force[- ]?)?pushing|merging|approving|accepting|signing[- ]?off|"
    r"landing|shipping|deleting|removing|pruning|cleaning[- ]?up|closing|reopening|archiving|discarding|dropping|"
    r"resetting|reverting|rebasing|squashing|cherry[- ]?picking|committing|undrafting|drafting|automerging|"
    r"releasing|deploying|tagging|publishing|finishing|verifying|killing|trashing|nuking|wiping|destroying|"
    r"tearing ?down|abandoning|rolling(?: (?:it|them|this|that|those|these))?[- ]?back|amending|retargeting|"
    r"fast[- ]?forwarding|updating (?:the |its |their )?branch\w*)\b"
)
_PROG_COMMIT_ACTION_RE = re.compile(rf"\b(?:to\s+{_BASE_COMMIT_IMP_PAT}|{_PROG_COMMIT_GERUND_PAT})")
_INLINE_COMMIT_LEAD_RE = re.compile(rf"(?:{_BASE_COMMIT_IMP_PAT}|{_PROG_COMMIT_GERUND_PAT})")
_NOUN_STATUS_CONT_RE = re.compile(
    r"^(?:deploy|release|push|tag|merge|drop|reset|revert|commit|draft)\s+"
    r"(?:finished|passed|succeeded|failed|completed|started|ran|landed|is|was|are|were|"
    r"notes?|builds?|jobs?|steps?|checks?|status|logs?|pipelines?)\b"
)
_IMP_LEAD_FILLER_RE = re.compile(r"^(?:(?:so|and|then|but|please|just|now|also|let's|go ahead and|go)\s+)+")
_BINDING_PREPS = frozenset(("into", "onto", "through", "toward", "towards", "in-to"))
_TARGET_RE = re.compile(r"[#!]?\d+('s)?")
_CLAUSE_SPLIT_RE = re.compile(
    r"[,;:|()\[\]{}—–&]+|\s[-+]\s|→|=>|\b(?:and|then|or|plus|also|but|after|before|once|when|whenever|if|unless|otherwise|"
    r"so|until|till|while|afterwards|next|meanwhile|with|without|via|by|which|who|that|where|because|since|although|though)\b"
)
# the sentences that ask or offer: any with a `?`, a first-person offer ("I can …", "want me to …"), an imperative opening
# ("Fast-forward main first."), or a plan ("It goes in when green."), plus anything after the ask starts.
_OFFER_RE = re.compile(
    r"\b(i|we)( (can|could|would|will|should|might|may|recommend|suggest|propose|plan|intend|want|wanna)|'d|'ll)\b(?!'t|n't| not)|"
    r"\b(want|shall|should|can) (me|i|we)\b|\b(would|do) you (like|want) me\b|\blet me\b"
)
_STATEMENT_LEAD_RE = re.compile(
    r"[\"'“]|((?:pr|mr)s?\s+[#!]?\d+\S*|"
    r"all\s+(?:of\s+)?(?:the\s+)?(?:(?:\d+|two|three|four|five|six|seven|eight|nine|ten)\s+)?"
    r"(?:checks|tests|ci|gates|jobs|pipelines|commits|prs|mrs|pushes|branches)|"
    r"green\s+(?:across|on|in)\b|"
    r"the|this|that|these|those|it|its|it's|they|they're|there|i|i'm|we|we're|you|he|she|a|an|"
    r"my|your|our|their|nothing|both|neither|still|no|ci|tests|checks|merged|pushed|landed|"
    r"(?!let's\b)[a-z0-9][a-z0-9._/-]*'s|[#!]?\d+\S*)\b"
)
_STATUS_LABEL_PREFIX_RE = re.compile(r"[a-z0-9][a-z0-9._/-]*\s*\([#!]\d+\)\s*:\s*")
_COLON_PREFIX_RE = re.compile(r"([^:\n]{1,40}):\s+")
_OPTIONS_LINE_RE = re.compile(r"(?:^|(?<=[.?!])\s+)options:\s*(.+)$")
_INLINE_ASK_SPLIT_RE = re.compile(
    r"(?:[—–;:,]|\.{3}|…)\s*(?=(?:(?:do|would|could|can|shall|should|will)\s+(?:you|i|we)\b|want\s+(?:me|us)\s+to\b))"
)
_HSPACE_RE = re.compile(r"[ \t]+")


def _plain(text):
    return re.sub(r"[`*_]", "", _MD_LINK_RE.sub(r"\1", text)).strip()


def _words(clause):
    return [w.strip("'\"“”‘") for w in re.findall(r"[^\s,.?!;:()\"“”]+", clause) if w.strip("'\"“”‘")]


def _has_concrete_object(words):
    """True when `words` names an actual work object rather than nothing, bare pronouns, or only an MR target."""
    return any(w not in _ANAPHORIC_OBJ_WORDS and not _TARGET_RE.fullmatch(w) for w in words)


def _object_ok(words, described):
    """The rest of a clause after a commit-free action: only targets and filler, or for a description a noun phrase or
    "to <build verb> …", never an -ing verb outside those or a "into/onto main" that carries a change somewhere."""
    if not described:
        return all(w in _BENIGN_WORDS or _TARGET_RE.fullmatch(w) for w in words)
    for i, w in enumerate(words):
        verb_place = i == 0 or words[i - 1] in ("to", "for", "about", "on", "at", "by")
        if w in _BINDING_PREPS or (w == "to" and (i + 1 == len(words) or words[i + 1] not in _BUILD_VERBS)) or \
                (verb_place and w.endswith("ing") and w not in _BENIGN_WORDS and w not in _BUILD_VERBS):
            return False
    return True


def _clause_free(clause, after_kind):
    """'filler', 'action', 'described' (space/investigate), 'agent' (agent work) or None (binds) for one clause."""
    words = _words(_QUESTION_OPENER_RE.sub("", (clause or "").strip()))
    rest = words[next((i for i, w in enumerate(words) if w not in _LEAD_WORDS), len(words)):]
    if all(w in _BENIGN_WORDS or _TARGET_RE.fullmatch(w) for w in rest):
        return "filler"
    joined = " ".join(rest)
    for head_re, kind, need_obj in (
        (_FREE_DESCRIBED_HEAD_RE, "described", False),
        (_FREE_AGENT_COMPLETE_RE, "agent", False),
        (_FREE_AGENT_OBJECT_RE, "agent", True),
        (_FREE_TARGET_HEAD_RE, "action", False),
    ):
        m = head_re.match(joined)
        if m and (m.end() == len(joined) or joined[m.end()] == " "):
            tail_text = joined[m.end():].strip()
            if kind == "agent" and _AGENT_LANDING_RE.search(tail_text):
                return None
            tail = tail_text.split()
            ok = _object_ok(tail, kind != "action") and (not need_obj or _has_concrete_object(tail))
            return kind if ok else None
    verbs = _AGENT_BUILD_VERBS if after_kind == "agent" else _BUILD_VERBS
    if after_kind == "agent" and _AGENT_LANDING_RE.search(joined):
        return None
    if after_kind in ("described", "agent") and (
        (rest[0] in _NOUN_LEAD and len(rest) <= 3) or (rest[0] in verbs and _has_concrete_object(rest[1:]))
    ) and _object_ok(rest[1:], True):  # "… to fix the panel and the button", "… and add a test"
        return after_kind
    return None


def _sentence_free(sentence):
    after_kind = ""
    for clause in _CLAUSE_SPLIT_RE.split(sentence):
        kind = _clause_free(clause or "", after_kind)
        if kind is None:
            return False
        after_kind = kind if kind in ("described", "agent") else (after_kind if kind == "filler" else "")
    return True


def _norm_ask_text(text):
    return _HSPACE_RE.sub(" ", _plain((text or "").lower().replace("\u2019", "'")))


def _strip_status_labels(s):
    """Iteratively peel leading workspace or short benign labels ('ws (#1): ...', '#42: ...') in O(n) without recursion."""
    pos, n = 0, len(s)
    while pos < n:
        while pos < n and s[pos].isspace():
            pos += 1
        if m := _STATUS_LABEL_PREFIX_RE.match(s, pos):
            pos = m.end()
            continue
        if _STATEMENT_LEAD_RE.match(s, pos) and (cm := _COLON_PREFIX_RE.match(s, pos)):
            head = cm.group(1)
            if len(head.split()) <= 2 and not (
                _OFFER_RE.search(head) or _STATEMENT_PLAN_RE.search(head) or COMMIT_ACTION_RE.search(head)
            ):
                pos = cm.end()
                continue
        break
    return s[pos:].strip()


def _has_present_commit_verb(s):
    cleaned = _STATUS_MERGEABLE_RE.sub(" ", s)
    for m in _PRESENT_COMMIT_VERB_RE.finditer(cleaned):
        word = m.group(0)
        before = cleaned[max(0, m.start() - 32):m.start()]
        if word in _COUNT_NOUN_WORDS and re.fullmatch(r"all\s+(?:of\s+)?(?:the\s+)?(?:\d+\s+)?", before):
            continue
        is_plural_pre = bool(_PLURAL_NOUN_PRE_RE.search(before))
        is_id_num = bool(_NON_COUNT_NUM_RE.search(before)) or (
            word not in _COUNT_NOUN_WORDS and bool(re.fullmatch(r"\d+\s+", before))
        )
        if not (is_plural_pre and not is_id_num):
            return True
    return False


def _has_first_person_commit_action(s):
    for part in re.split(r"[,;\n]|\b(?:and|but)\b", s):
        if m := _FIRST_PERSON_PROG_RE.search(part):
            tail = part[m.end():]
            if not _FIRST_PERSON_DONE_NEG_RE.match(tail) and _PROG_COMMIT_ACTION_RE.search(tail):
                return True
    return False


def _has_inline_imperative(s):
    for sub in re.split(r",\s*|\s+(?:so|and|then|but)\s+", s)[1:]:
        sub = _IMP_LEAD_FILLER_RE.sub("", sub.strip())
        if sub and _INLINE_COMMIT_LEAD_RE.match(sub) and not _NOUN_STATUS_CONT_RE.match(sub):
            return True
    return False


def _is_status_clause(clause, *, require_lead=True):
    s = _strip_status_labels(_HSPACE_RE.sub(" ", (clause or "").strip()))
    if not s or "?" in s or _OFFER_RE.search(s) or _STATEMENT_PLAN_RE.search(s):
        return False
    if _has_first_person_commit_action(s) or _has_present_commit_verb(s) or _has_inline_imperative(s):
        return False
    if require_lead:
        return bool(_STATEMENT_LEAD_RE.match(s))
    lead = _IMP_LEAD_FILLER_RE.sub("", s)
    return not (_INLINE_COMMIT_LEAD_RE.match(lead) and not _NOUN_STATUS_CONT_RE.match(lead))


def _is_status_statement(sentence):
    """True for declarative status prose before the ask (every sub-clause must be declarative with no offer/plan/action)."""
    s = _strip_status_labels(_HSPACE_RE.sub(" ", (sentence or "").strip()))
    if not s or "?" in s:
        return False
    colon_parts = [p.strip() for p in re.split(r":\s+", s) if p.strip()]
    for ci, chunk in enumerate(colon_parts):
        parts = [p.strip() for p in re.split(r"[;—–]+|\s+-\s+", chunk) if p.strip()]
        if not parts or not all(_is_status_clause(p, require_lead=(ci == 0)) for p in parts):
            return False
    return bool(colon_parts)


def _strip_status_prefix(sentence):
    """Drop a declarative status lead inside one sentence before an inline question opener ("Your push landed — should I …?")."""
    if "?" not in sentence:
        return sentence
    if m := _INLINE_ASK_SPLIT_RE.search(sentence):
        prefix, tail = sentence[:m.start()].strip(), sentence[m.end():].strip()
        if prefix and _is_status_statement(prefix):
            return tail
    return sentence


def _ask_sentences(text):
    """The question's asks and inline options, lowercased: skips declarative status prose that precedes the ask, while
    keeping every `?`, offer, imperative, stated plan, anything following the ask, and all Options."""
    asks: list[str] = []
    inline_opts: list[str] = []
    seen_ask = False
    for para in (p for p in re.split(r"\n\s*\n", _norm_ask_text(text)) if p.strip()):
        for raw_line in para.split("\n"):
            line = raw_line.strip().lstrip("-•> ").strip()
            if not line:
                continue
            if om := _OPTIONS_LINE_RE.search(line):
                inline_opts += [o.strip() for o in om.group(1).split("|") if o.strip()]
                line = line[:om.start()].strip()
                if not line:
                    continue
            for s in (part.strip() for part in re.split(r"(?<=[.?!])\s+", line) if part.strip()):
                if not seen_ask:
                    s = _strip_status_prefix(s)
                    if _is_status_statement(s):
                        continue
                    seen_ask = True
                asks.append(s)
    return asks, inline_opts


def _names_free_action(text):
    return bool(FREE_ACTION_RE.search(text) or _FREE_AGENT_HEAD_RE.search(text))


def _refers_back(piece, seen_action, names_targets):
    """True when a choice is only a word for something said earlier ("That, or …", "Yes, or …"). After a commit-free action
    on two or more named targets, "or both" means those targets."""
    words = set(_words(piece))
    if not words & _REFERENT_WORDS or not words <= _REFERENT_FILLER:
        return False
    return not (seen_action and names_targets and words & _REFERENT_WORDS <= _TARGET_SET_WORDS)


def _is_filler(piece):
    return all(_clause_free(c, "") == "filler" for c in _CLAUSE_SPLIT_RE.split(piece))


def _is_elliptical_opener(part):
    c = part.strip(" .!")
    return bool(_ELLIPTICAL_OPENER_RE.match(c)) and not _DECLINE_WORDS & set(_words(c)) and _is_filler(c)


def _drop_filler_paren(m):
    inner = m[1].strip()
    is_choice = re.search(r"\bor\b", inner) or set(_words(inner)) & _REFERENT_WORDS or _is_elliptical_opener(inner)
    return " " if _is_filler(inner) and not is_choice else m[0]


def _choice_chunks(sent):
    """The choices in one ask, each without an aside or a filler parenthetical ("(for now)") that only sits beside its action."""
    for chunk in re.split(r"\?|\bor\b", re.sub(r"\(([^()]*)\)", _drop_filler_paren, sent)):
        rest = _ASK_ASIDE_RE.sub(" ", chunk)
        yield rest if _names_free_action(rest) else chunk


def _has_elliptical_ask(ask_sents):
    """True when an ask, or one choice in it, names no action of its own ("Want me to?", "Should I just, or hold?",
    "Yes, or watch #42?"), so what it approves is in the prose before it."""
    seen_action, targets = False, 0
    joined = re.sub(r"[^\S\n]+", " ", "\n".join(ask_sents))
    ask_sents = re.sub(r"\b(to|i|we):\s", r"\1 ", joined).split("\n")  # "want me to: watch #42, or hold it?"
    for i, sent in enumerate(ask_sents):
        is_choice = bool(re.search(r"\bor\b", sent)) or (i + 1 < len(ask_sents) and ask_sents[i + 1].startswith("or "))
        targets += len(_TARGET_RE.findall(sent))
        for chunk in _choice_chunks(sent):
            pieces = [p.strip(" .!") for p in _ASK_PIECE_RE.split(chunk) if p.strip(" .!")]
            if any(_is_elliptical_opener(c) for p in pieces for c in _ASK_CONJ_RE.split(p)):
                return True
            if (is_choice or "?" in sent and not seen_action) and any(
                _refers_back(p, seen_action, targets > 1) for p in pieces
            ):
                return True
            if not all(_is_filler(p) for p in pieces):
                seen_action = True
            elif is_choice and not seen_action and pieces and not _DECLINE_WORDS & set(_words(chunk)):
                return True
    return False


def head_bound(text, options=()):
    """True when a question (or message) may act on a specific commit: anything but a recognised commit-free action, asked
    in clauses that each read as one (or as its target), with no commit-bound word anywhere in the ask or its options."""
    opts = [_norm_ask_text(str(o)).strip() for o in options or () if str(o).strip()]
    ask_sents, inline_opts = _ask_sentences(text)
    all_opts = inline_opts + opts
    if (not ask_sents and not all_opts) or _has_elliptical_ask(ask_sents):
        return True
    has_agent_ask = bool(_FREE_AGENT_HEAD_RE.search(" ".join(ask_sents)))
    has_ask_action = has_agent_ask or any(FREE_ACTION_RE.search(a) for a in ask_sents)
    checked_opts = [
        o for o in all_opts
        if not (has_agent_ask and _NARROW_WORK_OPT_RE.fullmatch(o.strip(" .!?")))
        and not _DECLINE_OPT_RE.fullmatch(o.strip(" .!?"))
    ]
    if not has_ask_action and not all(_names_free_action(o) for o in checked_opts):
        return True
    asks = ask_sents + checked_opts
    if not any(_names_free_action(a) for a in asks):
        return True
    if any(re.search(r"\bfull[- ]?send\b", a) for a in asks):
        asks = [FULL_SEND_MERGE_RE.sub(" ", a) for a in asks]
    asks_flat = " ".join(asks)
    return bool(COMMIT_ACTION_RE.search(asks_flat)) or not all(_sentence_free(a) for a in asks)


def _rec_head_bound(rec):
    return head_bound(rec.get("question") or "", rec.get("options") or [])


# ---- Commit-SHA attribution helpers


_HEX_SHA_RE = re.compile(r"(?<![0-9a-zA-Z])[0-9a-fA-F]{7,40}(?![0-9a-zA-Z])")
_OLD_SHA_PREFIX_RE = re.compile(
    r"(?:(?:\b(?:from|was|before|replaced|replaces|replacing|old|previous|previously|prior|former|base|parent|instead of|"
    r"superseding|over|on top of)"
    r"(?:\s+(?:the|its|their|a|at|to|head|commit|sha|tip|rev(?:ision)?)){0,3})|<-+|←)"
    r"[\s:(\[`'\"*_]*$",
    re.I,
)
# The left side of a move or a git range is the old commit: "bbbb999 -> aaaa111", "`bbbb999`..HEAD", "bbbb999 to aaaa111".
_SHA_MOVES_ON_RE = re.compile(
    r"[`'\"*_)\]]*\s*(?:\([^()\n]{0,30}\)\s*)?(?:"
    r"(?:[-=]+>|(?<=\s)>|[→⇒➜➔⟶])(?=\s*$|\W*(?:(?:the|a|new|latest|current)\s+)*(?:head|tip|commit)\b|.*?(?<![0-9a-z])[0-9a-f]{7})|"
    r"(?:\.{2,3}|…)(?:[`'\"*_(\[]*(?=\w)|\s*(?=head\b|[`'\"(]*[0-9a-f]{7}))|"
    r"(?:to|became|is\s+now)\s+(?:(?:at|the|its|new|head|commit)\s+){0,3}[`'\"*_(\[]*(?=[0-9a-f]{7}))",
    re.I,
)
# Words after a SHA that call it old: "bbbb999 (old)", "bbbb999 was replaced by …", never "bbbb999 (old: aaaa111)".
_SHA_CALLED_OLD_RE = re.compile(
    r"[`'\"*_)\]]*\s*(?:"
    r"\(\s*(?:the\s+)?(?:base\s*\)|(?:old|previous|prior|former|base\s+(?:head|commit|sha))\b(?![^()]*(?::|(?<![0-9a-z])[0-9a-f]{7})))|"
    r"(?:(?:is|was|got)\s+)?(?:replaced|superseded)\s+by\b|"
    r"(?:is|was)\s+(?:now\s+)?(?:the\s+)?(?:old|previous|prior|former|base|no\s+longer|outdated|superseded)\b)",
    re.I,
)
_REVIEW_NOUN_PAT = r"(?!\s+(?:threads?|comments?|issues?|findings?|blockers?|requests?|problems?)\b)"
_REVIEW_NEG_PAT = (
    r"(?:(?:have|has|had|did|do|does|was|were|is|are|could|can|wo)n'?t|cannot|not|never|nobody|no one|none|without|unable|yet to)"
)
_REVIEW_STOP_PAT = (
    r"any(?!\s+(?:time|chance))|and|but|so|or|when|while|after|during|since|because|find|found|problems?|issues?|blocked|blocking"
)
_REVIEW_GAP_PAT = (  # up to six words, never across a new clause or into "haven't seen any problems reviewing it"
    rf"(?:\s+(?!(?:{_REVIEW_STOP_PAT})\b)[\w'-]+){{0,6}}?\s+"
)
_CHECK_GAP_PAT = (  # check, read, see and test are nouns or part of other work too: "didn't fail the lint check"
    rf"(?:\s+(?!(?:{_REVIEW_STOP_PAT}|fail\w*|break\w*|broke\w*|pass\w*|touch\w*|chang\w*|affect\w*|caus\w*|need\w*|requir\w*)\b)"
    r"[\w'-]+){0,6}?\s+(?:re-?)?"
)
_UNREVIEWED_SHA_RE = re.compile(
    rf"\b{_REVIEW_NEG_PAT}{_REVIEW_GAP_PAT}(?:"
    rf"(?:re-?)?review(?:ed|ing)?\b{_REVIEW_NOUN_PAT}|(?:inspect|audit|examin|verif)(?:y|e|ed|ied|ing|ying)?\b|"
    r"look(?:ed|ing)?\s+(?:(?:closely|carefully|properly)\s+)?(?:at|over|into|through)\b)|"
    rf"\b{_REVIEW_NEG_PAT}{_CHECK_GAP_PAT}(?:"
    r"looked\b(?!\s+(?:like|right|good|bad|wrong)\b)|"
    r"(?:look|check(?:ed|ing)?|read(?:ing)?|see|seen|test(?:ed)?)(?:\s+yet)?\s*(?:$|[,.?!:)—–]|(?:and|but|so)\b)|"
    r"(?:check(?:ed|ing)?|read(?:ing)?|see|seen|test(?:ed)?)\s+[`'\"*_(\[]*"
    r"(?:(?:it|that|this|them|[0-9a-f]{7,40})\b|"
    r"the\s+(?:new|latest|updated|diff|commit|push|change|head|pr|mr|branch|code|patch)\b))|"
    r"\b(?:has|have|had|is|was|are|were)(?:n'?t|\s+not|\s+never)(?:\s+(?:yet|even|actually|fully|been))*\s+"
    r"(?:checked|read|seen|tested)\s+(?:by|since)\b|"
    rf"\b(?:no|skipped|skipping|pending|awaiting|awaits)\s+(?:(?:a|the|code|human)\s+)*review(?:ing)?\b{_REVIEW_NOUN_PAT}|"
    r"\bneeds?\s+(?:to\s+(?:be\s+)?|a\s+|another\s+|a\s+fresh\s+)?(?:re-?)?review(?:ed)?\b|"
    r"\breviewed\s+(?:only\s+)?(?:the|its|an?)\s+(?:old|older|previous|prior|earlier)\s+"
    r"(?:commit|head|push|version|diff|sha|revision|code|tip)\b(?!\W+[0-9a-f]{7})|"
    r"\bunreviewed\b",
    re.I,
)
_REVIEWED_SHA_RE = re.compile(
    r"\b(?:(?:i|we)(?:'ve|'d|\s+have|\s+had)?)(?:\s+(?:already|just|only|previously|also|fully|last))*\s+"
    r"(?:reviewed|checked|inspected|audited|verified|looked\s+at)\b|"
    r"\b(?:my|our|the)\s+review\s+(?:(?:was|is)\s+(?:of|on|for|at)|covered|covers)\b|"
    r"\b(?P<passive>was|were|been|got)\s+(?:already\s+|only\s+)?reviewed\b|^\W*reviewed\b",
    re.I,
)
_QUOTED_TITLE_RE = re.compile(r'["“][^"\n”]{1,200}["”]')
_REF_TOKEN_RE = re.compile(r"(?<![\w#!])[#!]\d+(?!\d)")
_SHA_SENT_SPLIT_RE = re.compile(r"(?<=[.?!])(?<!\s\.\.)(?<!\s\.\.\.)\s+|\n+|;")


def _plain_sha_text(text):
    """Strip markdown link destinations and emphasis, and normalize curly apostrophes, but keep `_` inside identifiers."""
    plain = _MD_LINK_RE.sub(r"\1", str(text or "").replace("\u2019", "'"))
    return re.sub(r"\*+|(?<![\w])_+(?=\w)|(?<=[^\W_])_+(?!\w)", "", plain)


def _mentions_target(seg, target_ref, target_label):
    if target_ref and re.search(rf"(?<![\w#!]){re.escape(target_ref)}(?!\d)", seg):
        return True
    return bool(len(target_label) > 3 and re.search(rf"(?<![\w/.-]){re.escape(target_label)}(?![\w/-])", seg, re.I))


def _split_target_clauses(sent):
    if len(_REF_TOKEN_RE.findall(sent)) > 1:
        return [c for c in re.split(r",\s*|\s+and\s+", sent) if c.strip()]
    return [sent]


def _sha_segments(plain):
    """Yield clause-level segments of `plain` so multi-target SHA attributions stay scoped to their own target."""
    for sent in _SHA_SENT_SPLIT_RE.split(plain):
        if sent.strip():
            yield from _split_target_clauses(sent)


def _segment_current_shas(seg, *, skip_quoted=True, skip_unreviewed=True, reviewed_from=None):
    """The SHAs `seg` cites as current. In a review claim, `reviewed_from` is where its object starts: the first SHA there is
    the one reviewed, so "the old commit aaaa111" still counts, while the old side of a reviewed range doesn't."""
    if skip_unreviewed and _UNREVIEWED_SHA_RE.search(seg):
        return []
    quoted = (
        [(qm.start(), qm.end()) for qm in _QUOTED_TITLE_RE.finditer(seg) if re.search(r"\s", qm.group(0))]
        if skip_quoted else []
    )
    qi, nq = 0, len(quoted)
    out: list[str] = []
    for m in _HEX_SHA_RE.finditer(seg):
        while qi < nq and quoted[qi][1] <= m.start():
            qi += 1
        if qi < nq and quoted[qi][0] <= m.start() and m.end() <= quoted[qi][1]:
            continue
        after = seg[m.end():m.end() + 96]
        if _SHA_MOVES_ON_RE.match(after):
            continue
        if reviewed_from is not None and m.start() >= reviewed_from:
            reviewed_from = None
        elif _SHA_CALLED_OLD_RE.match(after) or _OLD_SHA_PREFIX_RE.search(seg[max(0, m.start() - 48):m.start()]):
            continue
        out.append(m.group(0).lower())
    return out


def _targets_other_pr(seg, target_ref, target_label):
    """True when `seg` names another PR/MR ref without naming this target (only when this target is identified)."""
    if not target_ref and not target_label:
        return False
    other_refs = [r for r in _REF_TOKEN_RE.findall(seg) if r != target_ref]
    return bool(other_refs) and not _mentions_target(seg, target_ref, target_label)


def _review_object_start(seg):
    """Where a review claim's object starts: after the verb, or at the last SHA before it ("aaaa111 was reviewed", "on top of
    aaaa111, which I reviewed"). None when this clause claims no review."""
    if not (m := _REVIEWED_SHA_RE.search(seg)):
        return None
    if not m["passive"] and _HEX_SHA_RE.search(seg, m.end()):
        return m.end()
    return max((h.start() for h in _HEX_SHA_RE.finditer(seg) if h.end() <= m.start()), default=0)


def _sentence_cites_other_sha(sent, target, target_ref, target_label, *, skip_quoted=False, review_claim=False):
    claimed = False
    for seg in _split_target_clauses(sent):
        is_other = _targets_other_pr(seg, target_ref, target_label)
        start = _review_object_start(seg) if review_claim else None
        if start is None and claimed and not _REF_TOKEN_RE.search(seg):
            start = 0  # "I reviewed #42, which is stacked on #41, at the previous head aaaa111"
        claimed = claimed or (start is not None and not is_other)
        shas = _segment_current_shas(seg, skip_quoted=skip_quoted, skip_unreviewed=False, reviewed_from=start)
        if not is_other and any(not target.startswith(tok) for tok in shas):
            return True
    return False


def _ask_cites_other_sha(reply_plain, question_plain, target, target_ref, target_label):
    """True when the ask (or any 'I reviewed <sha>' claim anywhere in the reply) names a different SHA for this target."""
    for sent in _SHA_SENT_SPLIT_RE.split(question_plain):
        if not sent.strip():
            continue
        is_ask = "?" in sent or bool(_OFFER_RE.search(sent.lower())) or not _is_status_statement(_norm_ask_text(sent))
        if is_ask and _sentence_cites_other_sha(sent, target, target_ref, target_label, skip_quoted=False):
            return True
    for sent in _SHA_SENT_SPLIT_RE.split(reply_plain):
        if sent.strip() and _REVIEWED_SHA_RE.search(sent) and _sentence_cites_other_sha(
            sent, target, target_ref, target_label, skip_quoted=True, review_claim=True,
        ):
            return True
    return False


def _reply_reports_head(text, sha, *, question=None, target_ref="", target_label="", multi_target=False):
    """True when `text` visibly cites a 7-40 hex prefix of `sha` as the current/new head for this target, not only as an
    old/unreviewed/quoted-title SHA, and neither the ask nor a prior review claim cites a conflicting commit SHA."""
    if not text or not sha:
        return False
    target = str(sha).strip().lower()
    if not re.fullmatch(r"[0-9a-f]{7,40}", target):
        return False
    plain = _plain_sha_text(text)
    q_plain = _plain_sha_text(question) if question else plain
    if _ask_cites_other_sha(plain, q_plain, target, target_ref, target_label):
        return False
    segs = list(_sha_segments(plain))
    if any(_UNREVIEWED_SHA_RE.search(s) and not _targets_other_pr(s, target_ref, target_label) for s in segs):
        return False
    for seg in segs:
        shas = _segment_current_shas(seg)
        if not any(target.startswith(tok) for tok in shas):
            continue
        if multi_target:
            other_refs = [r for r in _REF_TOKEN_RE.findall(seg) if r != target_ref]
            if not _mentions_target(seg, target_ref, target_label) or other_refs:
                continue
        elif _targets_other_pr(seg, target_ref, target_label):
            continue
        return True
    return False


def _reported_new_head(fresh_id, identity, reply_text, question_text, *, multi_target=False, name=""):
    """Single source of truth: True when `fresh_id` moved to a new head SHA that `reply_text` reports for `identity`."""
    if not (isinstance(fresh_id, tuple) and isinstance(identity, tuple) and len(fresh_id) > 3 and len(identity) > 3):
        return False
    new_sha = fresh_id[3]
    if not new_sha or new_sha == identity[3]:
        return False
    label = name.split("@id-")[0] if name else ""
    return _reply_reports_head(
        reply_text, new_sha, question=question_text, target_ref=identity[2], target_label=label,
        multi_target=multi_target,
    )

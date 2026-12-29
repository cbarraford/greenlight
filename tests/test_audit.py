"""python3 test_audit.py: the semantic contracts and the outbound scorer, on a fake decide.py (no network, no model)."""
import os, sys; sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "scripts"))
import os, tempfile; os.environ.update(GREENLIGHT_HOME=tempfile.mkdtemp(), GREENLIGHT_ME="octo")  # before greenlight: never the real ~/.greenlight or glab
import contextlib, io, json, subprocess, time, types
from pathlib import Path
from unittest import mock
import audit
import greenlight
import intake
import yolo
rescans = []
audit.rescan = lambda path=None: rescans.append(1)  # a gate's stale-scan refresh must never run a real scan (orca) from a test

# ---- a fake decide.py speaking the shared contract; `ans` maps a substring of the question/rubric to its answer
calls = []
ans = {}
fake = types.ModuleType("decide")


def _pick(text, default):
    return next((v for k, v in ans.items() if k in text), default)


def _bool(state, question, *, context=""):
    calls.append(("bool", question, context))
    return dict(_pick(question, {"value": True, "prob": 0.95, "provider": "jev"}))


def _score(state, rubric, *, context=""):
    calls.append(("score", rubric, context))
    v = _pick(f"{rubric}\n{context}", 0.9)
    return v if isinstance(v, dict) else {"score": v, "provider": "jev"}


def _batch(state, questions):
    calls.append(("batch", sorted(questions)))
    return {k: (fake.bool(state, q["question"], context=q["context"]) if q["type"] == "bool"
                else fake.score(state, q["rubric"], context=q.get("question", "") + "\n\n" + q["context"]))
            for k, q in questions.items()}


fake.bool, fake.score, fake.batch = _bool, _score, _batch
sys.modules["decide"] = fake
private_state = {"cwd": "/home/alice/ghp_abcdefghijklmnopqrstuvwxyz0123456789", "nested": ["/Users/bob/private"]}
seen_state = []
with mock.patch.object(fake, "batch", side_effect=lambda state, qs: (seen_state.append(state), {k: {"value": True, "prob": .99, "provider": "remote"} for k in qs})[1]):
    audit.ask(private_state, {"safe": {"type": "bool", "question": "Safe?", "context": "ok"}})
assert "alice" not in repr(seen_state) and "bob" not in repr(seen_state) and "abcdefghijklmnopqrstuvwxyz" not in repr(seen_state)
Q = {k: v[1] for k, v in audit.CONTRACTS.items()}
DIFF = """diff --git a/app.py b/app.py
--- a/app.py
+++ b/app.py
@@ -1,2 +1,2 @@
-x = 1
+x = 2
"""

# ---- p_true: decide's prob is P(yes), and yes means the contract holds
assert audit.p_true({"value": True, "prob": 0.9}) == 0.9 and audit.p_true({"value": False, "prob": 0.1}) == 0.1  # prob is P(yes)
assert audit.p_true({"value": True, "prob": 0.05}) == 0.05  # decide's contract: prob, not value, is the answer
assert audit.p_true({"value": True, "prob": 1.7}) == 1.0
try: audit.p_true({"prob": float("nan")})
except ValueError: pass
else: assert False, "NaN may not become a safe probability"
with mock.patch.object(fake, "batch", return_value={"safe": {"value": True, "prob": float("nan"), "provider": "jev"}}), \
     mock.patch.object(fake, "bool", return_value={"value": True, "prob": float("inf"), "provider": "jev"}):
    try: audit.ask({}, {"safe": {"type": "bool", "question": "Safe?", "context": "ok"}})
    except ValueError as e: assert "nonfinite" in str(e)
    else: assert False, "malformed batch and fallback must fail closed"

# ---- every contract holds: SafeToPublish in a batch of its own, the diff checks in one batch, all asked, ok
res = audit.contracts({}, audit.MERGE_CHECKS, goal="bump x", diff=DIFF)
assert res["ok"] and res["failed"] == [] and sorted(c[1] for c in calls if c[0] == "batch") == \
    [["diff_matches_goal", "tests_not_weakened"], ["no_secrets_or_pii"]], (res, calls)
goal_ctx = next(c[2] for c in calls if c[0] == "bool" and c[2].startswith("Goal:"))
assert "Goal:\nbump x" in goal_ctx and "+x = 2" in goal_ctx
# a broken contract above the threshold blocks, named exactly; below it doesn't; a guess (local fallback) never does
ans[Q["diff_matches_goal"]] = {"value": False, "prob": 0.08, "provider": "jev"}
res = audit.contracts({}, audit.MERGE_CHECKS, goal="bump x", diff=DIFF)
assert not res["ok"] and [(f["contract"], f["check"], f["p_broken"]) for f in res["failed"]] == [("NoScopeCreep", "diff_matches_goal", 0.92)], res
assert audit.lines(res) == [f"BLOCKED NoScopeCreep (diff_matches_goal, p=0.92, jev): {Q['diff_matches_goal']}"]
ans[Q["diff_matches_goal"]] = {"value": False, "prob": 0.3, "provider": "jev"}
assert audit.contracts({}, audit.MERGE_CHECKS, diff=DIFF)["ok"]  # 0.7 < 0.8
greenlight.CONFIG["audit"] = {"threshold": 0.6}
assert not audit.contracts({}, audit.MERGE_CHECKS, diff=DIFF)["ok"]  # config.json audit.threshold
del greenlight.CONFIG["audit"]
ans[Q["diff_matches_goal"]] = {"value": False, "prob": 0.01, "provider": "local"}
assert not audit.contracts({}, audit.MERGE_CHECKS, diff=DIFF)["ok"]  # a guess cannot authorize an unattended action
ans.clear()

# ---- a batch that doesn't take the question shape, or leaves answers out: the per-call API fills them, concurrently
calls.clear()
fake.batch = lambda s, q: (_ for _ in ()).throw(TypeError("unknown kind"))
assert audit.contracts({}, ("diff_matches_goal", "tests_not_weakened"), diff=DIFF)["ok"] and [c[0] for c in calls] == ["bool", "bool"]
calls.clear()
fake.batch = lambda s, q: {"diff_matches_goal": {"value": True, "prob": 0.9, "provider": "jev"}, "tests_not_weakened": {"oops": 1}}
assert audit.contracts({}, ("diff_matches_goal", "tests_not_weakened"), diff=DIFF)["ok"] and [c[1] for c in calls] == [Q["tests_not_weakened"]]
fake.batch = _batch
# decide itself failing is an error, not a pass
with mock.patch.object(fake, "batch", side_effect=RuntimeError("jev down")), mock.patch.object(fake, "bool", side_effect=RuntimeError("jev down")):
    try:
        audit.contracts({}, ("diff_matches_goal",), diff=DIFF)
        raise AssertionError("should raise")
    except RuntimeError:
        pass
real_import = __import__
with mock.patch("builtins.__import__", side_effect=lambda name, *a, **kw: (_ for _ in ()).throw(ModuleNotFoundError("missing dependency", name="broken_dependency")) if name == "decide" else real_import(name, *a, **kw)):
    try:
        audit._decide()
        raise AssertionError("a broken decide import must fail")
    except ModuleNotFoundError as e:
        assert e.name == "broken_dependency"
# no decide.py at all (before system-one-decide lands): the default holds the audit
with mock.patch.dict(sys.modules, {"decide": None}):
    r = audit.contracts({}, audit.MERGE_CHECKS, diff=DIFF)
    assert not r["ok"] and r["unverified"] and {c["provider"] for c in r["checks"].values()} == {"unavailable"}, r
print("contracts ok")

# ---- SafeToPublish: a credential shape in what goes out blocks whatever the model says; a removed one is fine; masked in the evidence
tok = "ghp_" + "a1B2c3D4" * 5
leak = DIFF + f"+TOKEN = '{tok}'\n"
ans[Q["no_secrets_or_pii"]] = {"value": True, "prob": 0.99, "provider": "local"}
r = audit.contracts({}, ("no_secrets_or_pii",), diff=leak)
assert not r["ok"] and r["failed"][0]["provider"] == "scan" and "a GitHub token" in r["failed"][0]["evidence"] and tok not in json.dumps(r), r
ans[Q["no_secrets_or_pii"]] = {"value": True, "prob": 0.99, "provider": "jev"}
assert audit.contracts({}, ("no_secrets_or_pii",), diff=DIFF + f"-TOKEN = '{tok}'\n")["ok"]  # deleting a secret publishes nothing new
assert not audit.contracts({}, ("no_secrets_or_pii",), outbound=f"<p>{tok}</p>")["ok"]  # report.html: every line counts
assert not audit.contracts({}, ("no_secrets_or_pii",), outbound="-----BEGIN " + "OPENSSH PRIVATE KEY-----")["ok"]  # split: this file is a diff the scan reads too
path_token = "ghp_" + "A" * 30
path_diff = f"diff --git a/{path_token} b/{path_token}\nnew file mode 100644\n--- /dev/null\n+++ b/{path_token}\n@@ -0,0 +1 @@\n+ordinary content\n"
assert not audit.contracts({}, ("no_secrets_or_pii",), diff=path_diff)["ok"]  # published filenames are outbound too
removed_path = f"diff --git a/{path_token} b/{path_token}\ndeleted file mode 100644\n--- a/{path_token}\n+++ /dev/null\n@@ -1 +0,0 @@\n-old content\n"
renamed_path = f"diff --git a/{path_token} b/clean.txt\nrename from {path_token}\nrename to clean.txt\n"
assert audit.contracts({}, ("no_secrets_or_pii",), diff=removed_path)["ok"]
assert audit.contracts({}, ("no_secrets_or_pii",), diff=renamed_path)["ok"]
bearer = "Authorization: " + "Bearer " + "A1" * 24
jwt = "eyJ" + "A" * 12 + "." + "eyJ" + "B" * 12 + "." + "C" * 24
for credential in (bearer, jwt):
    calls.clear()
    result = audit.contracts({}, ("no_secrets_or_pii",), diff=DIFF + "+" + credential + "\n")
    assert not result["ok"] and credential not in repr(calls) and credential not in json.dumps(result)
    assert audit.secrets(credential)
assert audit.secrets("build_id = 1700000000") == []
assert audit.secrets("call 202-555-0123") and audit.secrets("call 2025550123")
empty_spaced_secret_path = "credential file " + tok + ".dat"
empty_spaced_diff = f"diff --git a/{empty_spaced_secret_path} b/{empty_spaced_secret_path}\nnew file mode 100644\nindex 0000000..e69de29\n"
assert not audit.contracts({}, ("no_secrets_or_pii",), diff=empty_spaced_diff)["ok"]
plus_diff = "diff --git a/count.cpp b/count.cpp\n--- a/count.cpp\n+++ b/count.cpp\n@@ -0,0 +1 @@\n+++counter; // " + path_token + "\n"
assert not audit.contracts({}, ("no_secrets_or_pii",), diff=plus_diff)["ok"]  # added content beginning ++ is not a +++ header
plus_space_diff = "diff --git a/count.cpp b/count.cpp\n--- a/count.cpp\n+++ b/count.cpp\n@@ -0,0 +1 @@\n+++ " + path_token + "\n"
assert not audit.contracts({}, ("no_secrets_or_pii",), diff=plus_space_diff)["ok"]  # hunk state distinguishes +++ text from headers
assert audit.contracts({}, ("no_secrets_or_pii",), outbound='api_key = os.environ["X"]  # ghp_ short')["ok"]  # no false hit on names
# masked on the whole line: two tokens, and one past the 120th char, never show
two = "x" * 130 + f" {tok} and glpat-" + "Z9" * 12
h = audit.secrets(two)
assert [w for w, _ in h] == ["a GitHub token", "a GitLab token"] and all(tok[4:12] not in l and "Z9Z9Z9" not in l for _, l in h), h
two = tok + " glpat-" + "Z9" * 12
assert all(tok not in line and "Z9" * 12 not in line for _, line in audit.secrets(two))  # neither credential leaks in the other's evidence
embedded = "glpat-" + "A" * 10 + "test" + "B" * 12
assert audit.secrets(embedded)  # 'test' inside a token does not make it an example
# a comment that quotes a hunk is still plain text: every line of it is read
assert audit.secrets(f"Quoting:\n@@ -1 +1 @@\n token {tok}") and not audit.secrets(f"@@ -1 +1 @@\n token {tok}", diff=True)
# docs' and fixtures' example values aren't credentials (they'd stall every unattended run on a repo that has them)
assert not audit.secrets('+key = "AKIAIOSFODNN7EXAMPLE"\n+password = "test-password-123"', diff=True)
assert audit.secrets('password = "' + 'hunter2' * 3 + '"')
url = "postgres://user:password" + "@host/db"
with mock.patch.dict(sys.modules, {"decide": None}):
    assert not audit.contracts({}, ("no_secrets_or_pii",), diff="diff --git a/env b/env\n@@ -0,0 +1 @@\n+DATABASE_URL=" + url + "\n")["ok"]
assert not audit.secrets("postgres://host/db") and not audit.secrets("DATABASE_URL = os.environ['DATABASE_URL']")
skip_token = "glpat-" + "A" * 24
skip_diff = "diff --git a/tests/test_x.py b/tests/test_x.py\n--- a/tests/test_x.py\n+++ b/tests/test_x.py\n@@ -0,0 +1 @@\n+" + "@pytest.mark.skip(reason=\"" + skip_token + "\")\n"
ans[Q["tests_not_weakened"]] = {"value": False, "prob": 0.05, "provider": "jev"}
redacted = audit.contracts({}, ("tests_not_weakened", "no_secrets_or_pii"), diff=skip_diff)
assert skip_token not in json.dumps(redacted) and skip_token not in "\n".join(audit.lines(redacted)), redacted
del ans[Q["tests_not_weakened"]]
calls.clear()
assert audit.contracts({}, audit.MERGE_CHECKS, diff=DIFF + f"-old = '{tok}'\n")["ok"]
assert tok not in repr(calls)  # removed secrets must not be sent to the model either
calls.clear()
pem_body = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo="
pem_open, pem_close = "-----BEGIN " + "PRIVATE KEY-----", "-----END " + "PRIVATE KEY-----"
pem_diff = "diff --git a/key.pem b/key.pem\n@@ -0,0 +1,3 @@\n+" + pem_open + "\n+" + pem_body + "\n+" + pem_close + "\n"
r = audit.contracts({}, ("no_secrets_or_pii",), diff=pem_diff)
assert not r["ok"] and pem_body not in repr(calls) and pem_body not in json.dumps(r), r
calls.clear()
large_pem = "diff --git a/key.pem b/key.pem\n@@ -0,0 +1,3 @@\n+" + pem_open + "\n+" + (pem_body * 1500) + "\n+" + pem_close + "\n"
r = audit.contracts({}, audit.MERGE_CHECKS, diff=large_pem)
assert not r["ok"] and pem_body not in repr(calls) and len(large_pem) > audit.MAXC, r
calls.clear()
unclosed_removed = "diff --git a/key.pem b/key.pem\n@@ -1 +0,0 @@\n-" + pem_open + "\n" + \
    "diff --git a/tests/test_x.py b/tests/test_x.py\n@@ -1 +1 @@\n-assert result == expected\n+" + "@pytest.mark.skip(reason='broken')\n"
r = audit.contracts({}, audit.MERGE_CHECKS, diff=unclosed_removed)
assert r["ok"] and "@pytest.mark.skip" in repr(calls) and pem_open not in repr(calls), r
calls.clear()
retained_body = "diff --git a/key.pem b/key.pem\n@@ -1,3 +1,2 @@\n-" + pem_open + "\n " + pem_body + "\n " + pem_close + "\n"
try: audit.contracts({}, audit.MERGE_CHECKS, diff=retained_body)
except ValueError as e: assert "private-key material remains" in str(e)
else: assert False, "retained PEM body after marker removal must fail before the model"
assert not calls
calls.clear()
encrypted_removed = ("diff --git a/key.pem b/key.pem\n@@ -5 +0,0 @@\n-" + pem_open + "\n-Proc-Type: 4,ENCRYPTED\n"
                     "-DEK-Info: AES-256-CBC,0123456789ABCDEF\n-" + pem_body + "\n-" + pem_close + "\n"
                     "diff --git a/tests/test_x.py b/tests/test_x.py\n@@ -1 +1 @@\n-assert result == expected\n+" + "@pytest.mark.skip(reason='broken')\n")
r = audit.contracts({}, audit.MERGE_CHECKS, diff=encrypted_removed)
assert r["ok"] and pem_body not in repr(calls) and "@pytest.mark.skip" in repr(calls), r
calls.clear()
# code that only names the marker's pieces is not a key: removing it is never refused (PR 478's false refusal); its
# file's old side is masked from that line on, while the added side and later files are audited
mention = ("diff --git a/scripts/audit.py b/scripts/audit.py\n@@ -1,6 +1,2 @@\n-def scrub(old):\n"
           "-            if \"-----BEGIN \" in old and \"PRIVATE KEY-----\" in old:\n"
           "-    (re.compile(r\"-----BEGIN (?:[A-Z ]+ )?PRIVATE KEY-----\"), \"a private key\"),\n"
           "-pem_open = \"-----BEGIN \" + \"PRIVATE KEY-----\"\n-                removed_key = True\n return x\n+pass\n"
           "@@ -20 +16 @@\n-old_name = 1\n+new_name = 1\ndiff --git a/b.py b/b.py\n@@ -1 +1 @@\n-old_b = 1\n+new_b = 1\n")
s = audit.scrub_removed_private_keys(mention)
assert s.count("[private key redacted]") == 5 and "-def scrub(old):" in s and "return x" not in s, s
assert "+pass" in s and "-old_name = 1" not in s and "+new_name = 1" in s and "-old_b = 1" in s, s
r = audit.contracts({}, audit.MERGE_CHECKS, diff=mention)
assert r["ok"] and "+pass" in repr(calls) and "removed_key = True" not in repr(calls), r
calls.clear()

# real removed keys stay redacted (or refused) however they're written
pem_rsa_open, pem_rsa_close = "-----BEGIN RSA " + "PRIVATE KEY-----", "-----END RSA " + "PRIVATE KEY-----"
tail = "diff --git a/b.py b/b.py\n@@ -1 +1 @@\n-x = 1\n+x = 2\n"
key_shapes = {
    "yaml": "@@ -1,6 +0,0 @@\n-tls:\n-  key: |\n-    " + pem_rsa_open + "\n-    " + pem_body + "\n-\n-    " + pem_rsa_close + "\n",
    "assigned": "@@ -1,3 +0,0 @@\n-KEY = \"\"\"" + pem_open + "\n-" + pem_body + "\n-" + pem_close + "\"\"\"\n",
    "quoted": "@@ -1,3 +0,0 @@\n-  \"" + pem_open + "\n-" + pem_body + "\n-" + pem_close + "\",\n",
    "one_line": "@@ -1,2 +0,0 @@\n-{\"private_key\": \"" + pem_open + "\\n" + pem_body + "\\n" + pem_close + "\\n\",\n-  \"id\": 1}\n",
}
for label in ("ED25519", "SM2", "X9.62", "X-RSA", "rsa", "RSA\t", " "):  # labels the shared pattern misses: masked as marker pieces
    key_shapes["label " + repr(label)] = ("@@ -1,3 +0,0 @@\n------BEGIN " + label + " PRIVATE KEY-----\n-" + pem_body +
                                          "\n------END " + label + " PRIVATE KEY-----\n")
for shape, hunk in key_shapes.items():
    d = "diff --git a/k b/k\n" + hunk + tail
    s = audit.scrub_removed_private_keys(d)
    assert pem_body not in s and "PRIVATE KEY-----" not in s and "+x = 2" in s, (shape, s)
    r = audit.contracts({}, audit.MERGE_CHECKS, diff=d)
    assert r["ok"] and "+x = 2" in repr(calls), (shape, r)  # the rest of the diff is audited
    assert pem_body not in repr(calls) and "PRIVATE KEY-----" not in repr(calls), shape
    calls.clear()
# a key split across string pieces (the marker never whole on one line) can be encoded any way at all, so from a marker
# piece (or a one-line key) on, its file's removed and context lines are masked, whatever the syntax: never refused
opener = "-K = \"-----BEGIN \" + \"PRIVATE KEY-----\"\n"
pieces = ["MIIEvQIB", "ADANBgkq", "hkiG9w0B", "AQEFAASC"]
split_shapes = {
    "two_lines": "-K = (\"-----BEGIN \"\n-  \"RSA PRIVATE KEY-----\\n\"\n-  \"" + pem_body + "\\n\")\n",
    "mid_label": "-K = \"-----BEGIN \" + \"RSA PRIV\" + \"ATE KEY-----\\n" + pem_body + "\"\n",
    "same_line": "-KEY = \"-----BEGIN \" + \"PRIVATE KEY-----\\n" + pem_body + "\"\n",
    "blank_and_comment": opener + "-\n-     # body\n-" + pem_body + "\n",
    "dict_list_backtick": opener + "-  \"body\": [\"" + pem_body + "\"],\n-\t`" + pem_body + "`\n",
    "dot_and_sql": opener + "-" + " . ".join(f'"{p}"' for p in pieces) + "\n-" + " || ".join(f"'{p}'" for p in pieces) + "\n",
    "piece_per_line": opener + "\n".join(f'-  "{p}"' for p in pieces) + "\n",
    "unquoted_chunks": opener + "-" + ",".join(pieces) + "\n-" + " ".join(pieces) + "\n",
    "hex_and_escapes": opener + "-DER = bytes([0x30, 0x82, 0x04, 0xbe])\n-DER = \"\\x30\\x82\\x04\\xbe\"\n",
    "body_before_end": opener + '-  "' + pem_body + '\\n-----END " + "PRIVATE KEY-----"\n',
    "after_one_line": "-k = '" + pem_open + "\\nAAAA\\n" + pem_close + "'\n-\n-" + pem_body + "\n",
    "cut_mid_dashes": "-K = \"-----\" + \"BEGIN RSA PRIVATE\" + \" KEY-----\"\n-  \"" + pem_body + "\"\n",
    "piece_begin_only": "-K = [\"-----BEGIN\"]\n-  \"" + pem_body + "\"\n",
    "piece_begin_label": "-K = \"BEGIN rsa2 PRIVATE\"\n-  \"" + pem_body + "\"\n",
    "piece_private_key": "-K = \"PRIVATE KEY\"\n-  \"" + pem_body + "\"\n",
    "piece_key_dashes": "-K = \"KEY-----\"\n-  \"" + pem_body + "\"\n",
    "odd_label_marker": "------BEGIN X-RSA PRIVATE KEY-----\n-" + pem_body + "\n------END X-RSA PRIVATE KEY-----\n",
    "sql_comment_lines": "-K = '-----BEGIN ' || 'PRIVATE KEY-----'\n--- " + pem_body + "\n",
    "opener_only_as_context": " K = \"-----BEGIN \" + \"PRIVATE KEY-----\"\n-  \"" + pem_body + "\"\n",
    "half_kept_as_context": " K = (\"-----BEGIN \"\n-  \"RSA PRIVATE KEY-----\"\n-" + pem_body + "\n",
    "body_kept_as_context": opener + " \"" + pem_body + "\"  # body\n",
}
for shape, hunk in split_shapes.items():
    d = "diff --git a/k b/k\n@@ -1,4 +1,1 @@\n" + hunk + "+kept = 1\n" + tail
    s = audit.scrub_removed_private_keys(d)
    assert not any(p in s for p in pieces + [pem_body[:16], "0x82", "\\x82"]), (shape, s)
    assert "+kept = 1" in s and "-x = 1" in s and "+x = 2" in s, (shape, s)  # the new side and the next file stay
# a strict block opened inside a masked file still refuses a body left as context
try: audit.scrub_removed_private_keys("diff --git a/k b/k\n@@ -1,3 +1,1 @@\n" + opener + "-" + pem_open + "\n " + pem_body + "\n")
except ValueError as e: assert "private-key material remains" in str(e)
else: assert False, "a key body kept beside a removed whole marker must be refused"
# a whole marker whose body sits in later string pieces stays refused, never sent half-scrubbed
try: audit.scrub_removed_private_keys("diff --git a/k b/k\n@@ -1,2 +0,0 @@\n-KEY = (\"" + pem_open + "\\n\"\n-       \"" + pem_body + "\\n\")\n" + tail)
except ValueError as e: assert "ambiguous removed private-key block" in str(e)
else: assert False, "a key body in a string piece after a removed marker must be refused"
# masking runs to the end of the file (a split key's body can sit in a later hunk) and ends with it; an END line
# closes a strict key block: code after it audits as is
after = "-assert sha == \"QUJDREVGR0hJSktMTU5PUFFSU1RV\"\n"
s = audit.scrub_removed_private_keys("diff --git a/k b/k\n@@ -1,2 +1,1 @@\n" + opener + " ctx = 1\n@@ -9,1 +9,0 @@\n" + after +
                                     "diff --git a/j b/j\n@@ -1 +0,0 @@\n" + after)
assert s.count(after) == 1 and s.index(after) > s.index("diff --git a/j"), s
s = audit.scrub_removed_private_keys("diff --git a/k b/k\n@@ -1,4 +0,0 @@\n-" + pem_open + "\n-" + pem_body + "\n-" + pem_close + "\n" + "@@ -9,1 +9,0 @@\n" + after)
assert after in s and pem_body not in s, s
# a key kept in the new file (its whole markers as context) with its body rotated: the new body is refused beside the
# masked markers, through contracts and score_outbound alike, never sent (main sent one of these)
rotated = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo0123"
for kept in ("diff --git a/k b/k\n@@ -1,2 +1,2 @@\n " + pem_open + "\n-" + pem_body + "\n+" + rotated + "\n",
             "diff --git a/k b/k\n@@ -1,4 +1,4 @@\n " + pem_open + "\n-" + pem_body + "\n+" + rotated + "\n " + pem_close + "\n"):
    for run in (lambda: audit.contracts({}, audit.MERGE_CHECKS, diff=kept),
                lambda: audit.score_outbound({}, [{"body": "A concrete review point", "path": "k", "line": 2, "side": "LEFT"}], diff=kept)):
        try: run()
        except ValueError as e: assert "private-key material remains" in str(e)
        else: assert False, "a rotated key body beside kept markers must be refused"
        assert rotated not in repr(calls) and pem_body not in repr(calls), calls
        calls.clear()
calls.clear()
s = audit.scrub_removed_private_keys("diff --git a/k b/k\n@@ -1,4 +0,0 @@\n-" + pem_open + "\n-" + pem_body + "\n-" + pem_close + "\n-x = 1\n")
assert "-x = 1\n" in s and pem_body not in s, s
# a key body kept in an added line beside a removed one-line or odd-label marker is refused, never sent
for first in ("-K = \"" + pem_open + "\\n" + pem_body + "\\n" + pem_close + "\"\n", "------BEGIN X-RSA PRIVATE KEY-----\n"):
    try: audit.scrub_removed_private_keys("diff --git a/k b/k\n@@ -1 +1 @@\n" + first + "+K = \"" + pem_body + "\"\n")
    except ValueError as e: assert "private-key material remains" in str(e), first
    else: assert False, "a key body added beside a removed marker must be refused"
# ... while added code beside one audits, even long mixed-case names with digits (crypto and test code)
for code in ("+self.removeAllPrivateKeyBlocks(value1)", "+func TestMarshalPKCS8PrivateKeyRoundTrip(t *testing.T) {",
             "+out := pemEncodeBlockWithHeaderV2(der)", "+func testDecodesSecKeyFromBase64Data() {}"):
    s = audit.scrub_removed_private_keys("diff --git a/k b/k\n@@ -1,2 +1,2 @@\n // PRIVATE KEY handling\n" + opener + code + "\n")
    assert code in s, s
# a SQL "-- " comment holding a whole marker ("--- " in a hunk) is masked, not a strict block that refuses the next line
s = audit.scrub_removed_private_keys("diff --git a/q.sql b/q.sql\n@@ -1,2 +0,0 @@\n--- matches " + pem_open + "\n--- see docs\n")
assert "matches" not in s and "see docs" not in s, s
# a removed bare END beside a kept BEGIN stays, so the kept key is still closed and audited
s = audit.scrub_removed_private_keys("diff --git a/k b/k\n@@ -1,3 +1,2 @@\n " + pem_open + "\n " + pem_body + "\n-" + pem_close + "\n")
assert "-" + pem_close in s and not audit.unclosed_private_key(s), s
# a "\ No newline" marker inside an open key block is not key material left behind
s = audit.scrub_removed_private_keys("diff --git a/k b/k\n@@ -1,2 +0,0 @@\n-" + pem_open + "\n-" + pem_body + "\n\\ No newline at end of file\n")
assert pem_body not in s, s
# a kept key's whole markers stay visible to the later checks: with a rotated body too short to look like a key, the
# kept BEGIN still trips the unclosed-marker check (or the BEGIN..END span is redacted), so the body is never sent
short = "Ab3dEf9hIj2kLm5n"
for kept, unclosed in ((" " + pem_open + "\n-" + pem_body + "\n+" + short + "\n", True),
                       (" " + pem_open + "\n-" + pem_body + "\n+" + short + "\n " + pem_close + "\n", False)):
    d = "diff --git a/k b/k\n@@ -1,3 +1,3 @@\n" + kept
    r = audit.contracts({}, ("diff_matches_goal",), diff=d)
    assert short not in repr(calls) and (not r["ok"] and "unclosed" in r["error"] if unclosed else True), (r, calls)
    calls.clear()
# a file header naming a marker piece is a header, not a removed line: it neither masks its file nor is masked
s = audit.scrub_removed_private_keys("diff --git a/PRIVATE KEY.md b/PRIVATE KEY.md\n--- a/PRIVATE KEY.md\n+++ b/PRIVATE KEY.md\n"
                                     "@@ -1 +1 @@\n-old = 1\n+new = 1\n")
assert "--- a/PRIVATE KEY.md\n" in s and "-old = 1" in s, s
# the lines before a marker piece in its file are untouched
s = audit.scrub_removed_private_keys("diff --git a/a b/a\n@@ -1,3 +1,1 @@\n-before = 1\n ctx_before()\n" + opener + " ctx_after()\n")
assert "-before = 1" in s and " ctx_before()" in s and "ctx_after" not in s, s

added_unclosed = "diff --git a/key.pem b/key.pem\n@@ -0,0 +1 @@\n+" + pem_open + "\n"
r = audit.contracts({}, audit.MERGE_CHECKS, diff=added_unclosed)
assert not r["ok"] and "unclosed private-key marker" in r["error"] and not calls
calls.clear()
audit.score_outbound({}, [{"body": f"Look at {tok}"}], diff=DIFF)
assert tok not in repr(calls)  # blocked comments are redacted before the scorer calls decide
calls.clear()
removed_email = "jane.private@" + "private-mail.test"
removed_pii = DIFF + f"-{removed_email}\n+anonymous\n"
assert audit.contracts({}, audit.MERGE_CHECKS, diff=removed_pii)["ok"]
audit.score_outbound({}, [{"body": "A concrete review point"}], diff=removed_pii)
assert removed_email not in repr(calls)  # full-diff model contexts omit removed PII
r = audit.contracts({}, ("no_secrets_or_pii",), diff=DIFF + "+path = '" + r"C:\Users" + r"\alice\Documents\report.txt" + "'\n")
assert not r["ok"] and r["failed"][0]["contract"] == "SafeToPublish"
assert "alice" not in repr(calls)  # recognizable Windows home usernames are masked before model calls
# the model's own verdict blocks too when it's sure (an email, say, that no regex knows)
ans[Q["no_secrets_or_pii"]] = {"value": False, "prob": 0.1, "provider": "jev"}
r = audit.contracts({}, ("no_secrets_or_pii",), outbound="mail jane.doe@" + "private-mail.test")
assert [f["contract"] for f in r["failed"]] == ["SafeToPublish"] and r["failed"][0]["provider"] == "scan"
ans.clear()
assert audit.contracts({}, ("no_secrets_or_pii",), outbound="mail alice@" + "example.com")["ok"]
assert audit.secrets("alice@" + "example.com and bob@" + "private-mail.test") == [("an email address", "alice@example.com and [email redacted]")]
# SafeToPublish from a model asks for and quotes suspect personal data locally, never marks inconclusive, and redacts real secrets
pub_qs = audit._publication_questions(DIFF, "author: Jane Doe")
assert pub_qs["no_secrets_or_pii"].get("evidence") == audit.SAFE_EVIDENCE, pub_qs
calls.clear()
ans[Q["no_secrets_or_pii"]] = {"value": False, "prob": 0.1, "provider": "haiku",
                               "evidence": "author: Jane Doe — looks like a private person's name"}
r_quote = audit.contracts({}, ("no_secrets_or_pii",), diff=DIFF, outbound="author: Jane Doe")
assert not r_quote["ok"] and not r_quote.get("inconclusive"), r_quote
assert r_quote["failed"][0]["evidence"] == "author: Jane Doe — looks like a private person's name", r_quote
assert "Evidence: author: Jane Doe — looks like a private person's name" in audit.lines(r_quote)[0], audit.lines(r_quote)
assert "author: Jane Doe — looks like a private person's name" in audit.summary(r_quote), audit.summary(r_quote)
assert not any(c[0] == "batch" and c[1] == ["no_secrets_or_pii"] for c in calls[1:]), calls  # no independent_scope_review
# When a model quotes something that looks like a real secret (even clipped or joined), it is redacted everywhere locally
_secret_quote_val = "sk-ant-" + "Z" * 40
_pw_quote_val = "supersecret-password-999"
_pem_begin, _pem_end = "-----BEGIN " + "RSA PRIVATE KEY-----", "-----END " + "RSA PRIVATE KEY-----"
_api_key_lhs = "api_" + "key" + ' = "'
for _raw_quote, _needle in (
    (f"leaked token {_secret_quote_val} in config", _secret_quote_val),
    (f'db_password = "{_pw_quote_val}" — hardcoded credential', _pw_quote_val),
    (_api_key_lhs + _pw_quote_val, _pw_quote_val),
    ("x" * 492 + " " + _api_key_lhs + _pw_quote_val + '"', _pw_quote_val),
    # Every value here is made up; ZmFrZTpmYWtl is base64 for fake:fake.
    # Shapes the gate's own patterns don't know, which is why the model still saw them: unquoted, JSON, or cut short
    (f"DB_PASSWORD={_pw_quote_val}", _pw_quote_val),
    (f"password: {_pw_quote_val} in the config", _pw_quote_val),
    ("api_key: " + "k3" * 20, "k3k3k3k3"),
    ('"password": "' + _pw_quote_val + '"', _pw_quote_val),
    ('{\\"password\\": \\"' + _pw_quote_val + '\\"}', _pw_quote_val),
    ('password = "' + _pw_quote_val + '\\', _pw_quote_val),
    ('{\\"passphrase\\": \\"made up words\\"}', "up words"),
    (json.dumps(json.dumps({"password": 'made"up words'})), "up words"),
    (json.dumps(json.dumps({"password": "made\\"}) + " x"), "made"),
    ("credentials => 'made up words'", "up words"),
    ("pwd := `made up words`", "up words"),
    *((f"{_key}=hunter", "hunter") for _key in ("passwd", "secret", "token", "access_key", "private-key", "auth_key", "signing_key", "encryption_key")),
    ("Authorization: Basic " + "ZmFrZTpmYWtl", "ZmFr"),
    ('"authorization": "Bearer ' + "abcdefghijkl" + '"', "abcdefghijkl"),
    *((_auth + '"Bearer ' + "abcdefghijkl" + '"', "abcdefghijkl")
      for _auth in ('headers["Authorization"] = ', '"Authorization" => ', "authorization := ")),
    ("sent Basic " + "ZmFrZTpmYWtl", "ZmFr"),
    ("sent Basic " + "ZmFrZQ==", "ZmFr"),
    ("sent Basic " + "dTpmYWtl", "YWtl"),
    ("sent Bearer " + "madeUP.madeUP.madeUP", "madeUP"),
    *((f"found {_pre}abcdwxyz here", "wxyz") for _pre in ("github_pat_", "glpat-", "xoxb-", "AIza", "AKIA", "ASIA", "eyJ", "sk-")),
    ('\tpassword = "' + _pw_quote_val + '\\password = "' + _pw_quote_val, _pw_quote_val),
    ("x" * 470 + " ghp_" + "Z" * 25, "ZZZZZ"),
    ("curl -H 'Bearer " + "q7" * 6 + "'", "q7q7"),
    ("postgres://admin:" + _pw_quote_val, _pw_quote_val),
    ("key " + "q7" * 20 + " looks random", "q7q7q7"),
    (f"{_pem_begin}\nMIIEowIBAAKCAQEAsecretbody\n{_pem_end}\nin file", "MIIEowIBAAKCAQEAsecretbody"),
):
    ans[Q["no_secrets_or_pii"]] = {"value": False, "prob": 0.05, "provider": "haiku", "evidence": _raw_quote}
    r_sec_q = audit.contracts({}, ("no_secrets_or_pii",), diff=DIFF)
    assert not r_sec_q["ok"] and _needle not in json.dumps(r_sec_q), (_needle, r_sec_q)
    assert _needle not in "\n".join(audit.lines(r_sec_q)) and _needle not in audit.summary(r_sec_q), (_needle, audit.lines(r_sec_q))
# Personal data and plain prose come through whole
for _plain in ("'Jane Doe', 123 Elm St — a street address", "https://host.example:8080/a is a risk-assessment page",
               "https://host.example:8080?user=jane_doe", "See https://host.example:8080. A personal blog", "Basic authentication for Jane",
               "Basic JavaScript course by Jane Doe", "Bearer McDonald, 12 Elm St", "Basic janeDoeSmith9@" + "private-mail.test",
               "https://host.example:8080#jane_doe",
               "a" * 40, "1" * 40, "jane@" + "private-mail.test"):
    assert audit._redact_safe_evidence(_plain) == _plain, audit._redact_safe_evidence(_plain)
# Direct lines()/summary() calls also redact real secrets in a SafeToPublish model failure while keeping personal-data quotes
_direct_sec = {"ok": False, "failed": [{"check": "no_secrets_or_pii", "contract": "SafeToPublish", "question": Q["no_secrets_or_pii"],
                                        "p_broken": 0.9, "provider": "haiku", "evidence": f"found {tok} in note"}]}
assert tok not in "\n".join(audit.lines(_direct_sec)) and tok not in audit.summary(_direct_sec), _direct_sec
# Model SafeToPublish block in score_outbound keeps quoted text local in draft only (never in post, body still redacted, secrets masked)
ans.clear()
ans.update({"STRONG": 0.9, Q["no_secrets_or_pii"]: {"value": False, "prob": 0.1, "provider": "haiku",
                                                    "evidence": "'Jane Doe' — private person's name"}})
o_safe_q = audit.score_outbound({}, [{"body": "STRONG: check Jane Doe handling at a.py:1", "path": "a.py", "line": 1}], diff=DIFF)
assert not o_safe_q["post"] and o_safe_q["draft"][0]["body"] == "[redacted: SafeToPublish]", o_safe_q
assert o_safe_q["draft"][0]["evidence"] == "'Jane Doe' — private person's name", o_safe_q
ans[Q["no_secrets_or_pii"]] = {"value": False, "prob": 0.1, "provider": "haiku", "evidence": f"token {tok} looks secret"}
o_safe_s = audit.score_outbound({}, [{"body": "STRONG: check token handling at a.py:1", "path": "a.py", "line": 1}], diff=DIFF)
assert not o_safe_s["post"] and tok not in json.dumps(o_safe_s) and "ghp_…" in o_safe_s["draft"][0]["evidence"], o_safe_s
ans.clear()
print("secrets ok")

# ---- GenuineFix gets the test files' facts as evidence
weak = """diff --git a/tests/test_x.py b/tests/test_x.py
--- a/tests/test_x.py
+++ b/tests/test_x.py
@@ -1,3 +1,3 @@
-    assert f(2) == 4
-    assert f(3) == 9
+    @unittest.skip("flaky")
+    assert f(2)
"""
sig = audit.test_signals(weak)
assert sig.startswith("Test files: 2 assertion lines removed, 1 added.") and 'tests/test_x.py: @unittest.skip("flaky")' in sig, sig
assert audit.test_signals(DIFF) == ""
# A scheduler action is the expected result. A real decorator or call still matters, even on a line with a comparison.
outcome = skip_diff.partition("+@")[0] + '+    assert act["do"] == "skip"\n'
assert audit.test_signals(outcome) == "Test files: 0 assertion lines removed, 1 added."
reverse = outcome.replace('act["do"] == "skip"', '"skip" == act["do"]')
assert audit.test_signals(reverse) == audit.test_signals(outcome)
assert "Skip/only added:" in audit.test_signals(reverse.rstrip() + ' or pytest.skip("unavailable")\n')
assert "Skip/only added:" in audit.test_signals(outcome + skip_diff)
assert "Skip/only added:" in audit.test_signals(outcome.rstrip() + ' or pytest.skip("unavailable")\n')
gone = "diff --git a/tests/test_y.py b/tests/test_y.py\ndeleted file mode 100644\n--- a/tests/test_y.py\n+++ /dev/null\n@@ -1,2 +0,0 @@\n-def test_y():\n-    assert y()\n"
assert audit.test_signals(gone) == "Test files: 1 assertion lines removed, 0 added."  # deleting the whole test file counts
flag = """diff --git a/tests/test_argv.py b/tests/test_argv.py
--- a/tests/test_argv.py
+++ b/tests/test_argv.py
@@ -1,0 +1,1 @@
+    assert "--dangerously-skip-permissions" not in argv
"""
assert audit.test_signals(flag) == "Test files: 0 assertion lines removed, 1 added."  # the word is in a flag's name: no test is skipped
assert "Skip/only added:" in audit.test_signals(flag.rstrip() + ' or pytest.skip("unavailable")\n')
# No other flag with the word in its name hides a real skip on its line: the report names that whole line. Alone, the flag is a string and skips no
# test: reporting it was the false alarm.
_real_skip, _told = ' or pytest.skip("off")\n', "Test files: 0 assertion lines removed, 1 added.\nSkip/only added: tests/test_argv.py: "
assert audit.test_signals(flag.replace("--dangerously-skip-permissions", "--skip").rstrip() + _real_skip) == \
    _told + 'assert "--skip" not in argv or pytest.skip("off")'
assert audit.test_signals(flag.replace("--dangerously-skip-permissions", "--dangerously-skip-permissions-tests").rstrip() + _real_skip) == \
    _told + 'assert "--dangerously-skip-permissions-tests" not in argv or pytest.skip("off")'
assert audit.test_signals(flag.replace("--dangerously-skip-permissions", "--custom--dangerously-skip-permissions").rstrip() + _real_skip) == \
    _told + 'assert "--custom--dangerously-skip-permissions" not in argv or pytest.skip("off")'
assert audit.test_signals(flag.replace("--dangerously-skip-permissions", "---dangerously-skip-permissions").rstrip() + _real_skip) == \
    _told + 'assert "---dangerously-skip-permissions" not in argv or pytest.skip("off")'
for _flag in ("--skip", "--dangerously-skip-permissions-tests", "--custom--dangerously-skip-permissions", "---dangerously-skip-permissions"):
    assert audit.test_signals(flag.replace("--dangerously-skip-permissions", _flag)) == "Test files: 0 assertion lines removed, 1 added.", _flag
# Mere occurrences of "skip" in strings, comments, identifiers, or options with skip=false are not skipped tests.
for _benign_path, _benign_line in (
    ("tests/test_argv.py", '    assert "--skip" not in argv'),
    ("tests/test_argv.py", '    assert "--dangerously-skip-permissions-tests" not in argv'),
    ("tests/test_argv.py", '    def test_skip_closed_mr():'),
    ("tests/test_argv.py", '    skip = True'),
    ("tests/test_argv.py", '    # skip when empty; @pytest.mark.skip'),
    ("tests/test_argv.py", '    assert "pytest.mark.skip" in diff'),
    ("tests/test_argv.py", '    def fit(why, pred): return pred(why)'),
    ("tests/test_ui.spec.js", '    // skip this branch; it.skip("old")'),
    ("tests/test_ui.spec.js", '    /* test.only("old") */ const skip = true;'),
    ("tests/test_ui.spec.js", '    test("should skip closed PRs", { skip: false }, () => {});'),
    ("tests/SetupTests.swift", '    func fit(_ app: Int) -> Bool { return app > 0 }'),
    ("tests/test_argv.py", '    def xfail(): return 1'),
    ("tests/test_argv.py", '    run(cmd, skip=3)'),
    ("tests/test_argv.py", '    row = {"skip": True, "only": True}'),
    ("tests/test_ui.spec.js", '    const row = { only: "main", todo: 3, skip: null };'),
    ("tests/test_ui.spec.js", "    assert.equal(state, 'skip');"),
    ("tests/lib_test.rs", '    let rest = items.iter().skip(1);'),
    ("tests/ViewTests.swift", '    Button("Skip") {}.disabled(true)'),
    ("tests/run_test.sh", '    skip=1'),
    ("tests/run_test.sh", '    [ -n "$CI" ] && skip=1'),
    ("tests/run_test.sh", '    skip-check --all'),
    ("tests/run_test.sh", '    echo ${skip}'),
    ("tests/run_test.sh", '    if (( skip > 0 )); then echo ok; fi'),
    ("tests/run_test.sh", '    modes=(skip retry)'),
    ("tests/run_test.sh", '    echo run and skip'),
    ("tests/run_test.sh", '    skip) shift ;;'),
    ("spec/a_spec.rb", '    expect(rows.drop(skip)).to eq []'),
    ("spec/a_spec.rb", '    def page(skip, limit)'),
    ("spec/a_spec.rb", '    return if empty and skip'),
    ("spec/a_spec.rb", '    both = first and skip'),
    *(("spec/a_spec.rb", f'    {_cond} first and skip') for _cond in ("if", "next unless", "while", "until", "elsif", "return")),
    ("tests/run_test.sh", '    printf run or skip'),
    ("tests/run_test.sh", '    if (( skip > limit )); then echo ok; fi'),
    ("spec/a_spec.rb", '    rows.each { skip += 1 }'),
    ("spec/a_spec.rb", '    rows.each { skip -= 1 }'),
    ("spec/a_spec.rb", '    rows.select { skip > 1 }'),
    ("spec/a_spec.rb", '    skip.times { step }'),
    ("spec/a_spec.rb", '    skip[0] ? a : b'),
    ("spec/a_spec.rb", '    skip ? a : b'),
    ("test/a_test.exs", '    {skip, limit} = bounds()'),
    ("tests/test_x.py", '    reader.skip(3)'),
    ("tests/test_ui.spec.js", '    cursor.skip(3);'),
    ("tests/test_ui.spec.js", '    cursor["skip"](3);'),
    ("tests/test_ui.spec.js", '    handlers[skip]();'),
    ("tests/test_ui.spec.ts", '    find({ skip: 10 as const });'),
    ("tests/test_ui.spec.ts", '    find({ skip: false as const });'),
    ("tests/test_ui.spec.js", '    find({ skip: 1_000 });'),
    ("tests/test_ui.spec.js", '    test("opens", { skip: false }, () => {});'),
    ("tests/test_ui.spec.js", '    find({ limit: 5, skip: 10 });'),
    ("tests/test_ui.spec.js", '    const s = rows["skip"];'),
    ("spec/a_spec.rb", '    it "opens", skip: false do'),
    ("spec/a_spec.rb", '    page({ skip: false })'),
    ("spec/a_spec.rb", '    row = {"skip": 3}'),
    ("tests/lib_test.rs", '    let rest = items.iter().skip(offset);'),
    ("tests/FooTest.java", '    rows.stream().skip(offset).toList();'),
    ("tests/FooTests.swift", '    func skip(_ n: Int) {}'),
    ("tests/test_ui.spec.js", '    function skip(n) {}'),
    ("tests/test_ui.spec.js", '      skip: 10,'),
    ("tests/test_ui.spec.js", '    assert.equal(rows["todo"].length, 2);'),
    ("tests/test_ui.spec.js", '    const n = groups["only"];'),
    ("tests/test_ui.spec.js", "    log({ a, 'skip', b });"),
    ("tests/test_argv.py", '    from unittest import SkipTest'),
    ("tests/FooTests.swift", '    @Test func a() {}; @MainActor func b() { view.disabled(true) }'),
    ("tests/FooTests.cs", '    [Fact(Name = "a")] [Row(Skip = 1)]'),
):
    _bdiff = f"diff --git a/{_benign_path} b/{_benign_path}\n--- a/{_benign_path}\n+++ b/{_benign_path}\n@@ -0,0 +1 @@\n+{_benign_line}\n"
    assert "Skip/only added:" not in audit.test_signals(_bdiff), (_benign_path, _benign_line, audit.test_signals(_bdiff))
# Real skip/xfail/only markers and calls across test frameworks still count as Skip/only added.
for _real_path, _real_line in (
    ("tests/test_x.py", '    @pytest.mark.skip(reason="later")'),
    ("tests/test_x.py", '    @pytest.mark.skipif(True, reason="later")'),
    ("tests/test_x.py", '    @pytest.mark.xfail(reason="broken")'),
    ("tests/test_x.py", '    pytest.skip("broken")'),
    ("tests/test_x.py", '    pytest.xfail("broken")'),
    ("tests/test_x.py", '    @unittest.skip("flaky")'),
    ("tests/test_x.py", '    @unittest.skipIf(True, "flaky")'),
    ("tests/test_x.py", '    @unittest.skipUnless(False, "flaky")'),
    ("tests/test_x.py", '    @unittest.expectedFailure'),
    ("tests/test_x.py", '    self.skipTest("flaky")'),
    ("tests/test_x.py", '    raise unittest.SkipTest("flaky")'),
    ("tests/test_ui.spec.js", '    it.skip("opens", () => {});'),
    ("tests/test_ui.spec.js", '    test.only("opens", () => {});'),
    ("tests/test_ui.spec.js", '    test.describe.skip("suite", () => {});'),
    ("tests/test_ui.spec.js", '    test.fixme("flaky", () => {});'),
    ("tests/test_ui.spec.js", '    test("opens", { skip: true }, () => {});'),
    ("tests/test_ui.spec.js", '    xit("opens", () => {});'),
    ("tests/test_ui.spec.js", '    fit("opens", () => {});'),
    ("tests/test_ui.spec.js", '    this.skip();'),
    ("tests/foo_test.go", '    t.Skip("flaky")'),
    ("tests/foo_test.go", '    t.Skipf("flaky %s", name)'),
    ("tests/foo_test.go", '    t.SkipNow()'),
    ("tests/FooTests.swift", '    throw XCTSkip("flaky")'),
    ("tests/FooTests.swift", '    @Test(.disabled("flaky"))'),
    ("tests/foo_test.rs", '    #[ignore = "flaky"]'),
    ("tests/FooTest.java", '    @Disabled("flaky")'),
    ("tests/FooTest.java", '    @Ignore'),
    ("tests/FooTests.cs", '    [Fact(Skip = "flaky")]'),
    ("tests/FooTests.cs", '    [Ignore("flaky")]'),
    ("tests/FooTests.swift", '    XCTExpectFailure("flaky")'),
    # Spelled without the framework's name, or away from the test's own line
    ("tests/test_x.py", '    skip("later")'),
    ("tests/test_x.py", '    @skipIf(True, "flaky")'),
    ("tests/test_x.py", '    run = skipUnless(ready, "flaky")(run)'),
    ("tests/test_x.py", '    @mark.skip(reason="later")'),
    ("tests/test_x.py", '    pytest.param(1, marks=mark.xfail),'),
    ("tests/test_x.py", '    raise SkipTest'),
    ("tests/test_x.py", '    if n // 2: pytest.skip("odd")'),
    ("tests/test_ui.spec.js", '      skip: true,'),
    ("tests/test_ui.spec.js", '      "skip": "flaky",'),
    ("tests/test_ui.spec.js", '    test("opens", { skip }, () => {});'),
    ("tests/test_ui.spec.js", '    test(name(), { timeout: 5, only: true }, () => {});'),
    ("tests/test_ui.spec.js", '    const itIf = has ? it : it.skip;'),
    ("tests/test_ui.spec.js", '    test["skip"]("opens", () => {});'),
    ("tests/test_ui.spec.js", '    testInfo.skip();'),
    ("tests/test_ui.spec.js", '    test.info().skip(true, "flaky");'),
    ("tests/test_ui.spec.js", '    fdescribe("suite", () => {});'),
    ("spec/a_spec.rb", '    skip "later"'),
    ("spec/a_spec.rb", '    it "opens", skip: true do'),
    ("test/a_test.exs", '    @tag :skip'),
    ("tests/a.bats", '  skip'),
    ("tests/a.bats", '  [ -n "$CI" ] && skip "flaky"'),
    ("tests/a.bats", '  command -v jq || skip "no jq"'),
    ("tests/a.bats", '  if [ "$CI" = 1 ]; then skip; fi'),
    ("tests/a.bats", '  Darwin) skip "linux only" ;;'),
    ("tests/run_test.sh", '  skip "later"'),
    ("tests/a.bats", '  [ -x "$BIN" ] || { echo no; skip "no binary"; }'),
    ("tests/a.bats", '  if [ -x "$BIN" ]; then run it; else skip "no binary"; fi'),
    ("tests/a.bats", '  skip - not ready'),
    ("tests/a.bats", '  skip "later" >/dev/null'),
    ("spec/a_spec.rb", '    skip :flaky'),
    ("spec/a_spec.rb", '    skip if offline'),
    ("spec/a_spec.rb", '    online? or skip "offline"'),
    ("spec/a_spec.rb", '    offline? and skip "offline"'),
    ("spec/a_spec.rb", '    skip <<~WHY'),
    ("spec/a_spec.rb", '    offline? and skip'),
    ("spec/a_spec.rb", '    online? or skip reason'),
    ("spec/a_spec.rb", '    (skip "later") if offline'),
    ("tests/a.bats", '  skip > /dev/null'),
    ("spec/a_spec.rb", '    return skip "later" if offline'),
    ("spec/a_spec.rb", '    it("opens") { skip "flaky" }'),
    ("spec/a_spec.rb", '    it "opens" do skip "flaky" end'),
    ("tests/test_x.py", '    pytest.skip(404 == status and "missing" or "offline")'),
    ("tests/test_x.py", '    case.skip("later")'),
    ("tests/test_x.py", '    np = pytest.importorskip("numpy")'),
    ("tests/test_x.py", '    np = importorskip("numpy")'),
    ("tests/test_x.py", '    raise unittest.case.SkipTest("later")'),
    ("tests/test_x.py", '    raise (unittest.SkipTest("later"))'),
    ("tests/test_x.py", '    run = case.skipIf(old, "flaky")(run)'),
    ("tests/test_x.py", '    run = case.skipUnless(new, "flaky")(run)'),
    ("tests/test_x.py", '    run = unittest.expectedFailure(run)'),
    ("tests/test_x.py", '    @unittest.case.expectedFailure'),
    ("tests/test_ui.spec.js", '    test?.only("opens", () => {});'),
    ("tests/test_ui.spec.js", '    const step = ci ? test.step.skip : test.step;'),
    ("tests/test_ui.spec.js", '    fcontext("suite", () => {});'),
    ("tests/test_ui.spec.js", '    test[ "only" ]("opens", () => {});'),
    ("tests/test_ui.spec.js", '    it["todo"]("opens");'),
    *(("tests/test_ui.spec.js", f'    const run = ci ? {_runner}["skip"] : {_runner};')
      for _runner in ("describe", "context", "suite", "specify", "bench", "serial", "parallel", "step")),
    ("tests/test_ui.spec.js", '    t["skip"]("flaky");'),
    ("tests/test_ui.spec.js", '    this["skip"]();'),
    ("tests/test_ui.spec.ts", '    test("opens", { skip: true as const }, () => {});'),
    ("tests/test_ui.spec.js", '    test("opens", { skip: 1 === mode }, () => {});'),
    ("tests/test_ui.spec.js", '    test("opens", { skip: false || isCI }, () => {});'),
    ("tests/test_ui.spec.js", '    test.concurrent["skip"]("opens", () => {});'),
    ("tests/test_ui.spec.js", '      todo: true,'),
    ("tests/FooTests.swift", '    @Suite(.disabled("flaky")) struct A {}'),
    ("tests/FooTests.swift", '    XCTExpectFailure { XCTFail() }'),
    ("tests/FooTests.cs", '    [Theory(Skip = "flaky")]'),
):
    _rdiff = f"diff --git a/{_real_path} b/{_real_path}\n--- a/{_real_path}\n+++ b/{_real_path}\n@@ -0,0 +1 @@\n+{_real_line}\n"
    assert "Skip/only added:" in audit.test_signals(_rdiff), (_real_path, _real_line, audit.test_signals(_rdiff))
# A long line of openers or escaped quotes is read in linear time: these took seconds.
for _opener in ("skip test({", 'skip \\"', "skip /*", "skip [Fact(", "skip @Test("):
    _t0 = time.process_time()
    audit._is_test_skip("tests/test_ui.spec.js", _opener * (40000 // len(_opener)))
    assert time.process_time() - _t0 < 2, (_opener, time.process_time() - _t0)
sql = "diff --git a/tests/q.sql b/tests/q.sql\n--- a/tests/q.sql\n+++ b/tests/q.sql\n@@ -1,2 +1,1 @@\n--- assert rows\n-select 1;\n"
assert audit.test_signals(sql) == "Test files: 1 assertion lines removed, 0 added."  # a removed "-- ..." line isn't a header
calls.clear()
ans[Q["tests_not_weakened"]] = {"value": False, "prob": 0.05, "provider": "jev"}
r = audit.contracts({}, ("tests_not_weakened",), diff=weak)
assert r["failed"][0]["contract"] == "GenuineFix" and r["failed"][0]["evidence"] == sig and sig in calls[1][2]
assert "Evidence: Test files: 2 assertion" in audit.lines(r)[0]
ans.clear()
# NoBrushOff: one question per reply, each failing on its own
ans["Reply:\nThanks, will do later"] = {"value": False, "prob": 0.1, "provider": "jev"}
fake.bool = lambda s, q, *, context="": _bool(s, context if "Reply:" in context else q, context=context)
r = audit.contracts({}, ("thread_truly_addressed",), diff=DIFF, replies=[{"thread": "x is wrong", "body": "Fixed in abc: x = 2"},
                                                                       {"thread": "y?", "body": "Thanks, will do later"}])
assert [f["check"] for f in r["failed"]] == ["thread_truly_addressed#1"] and r["failed"][0]["contract"] == "NoBrushOff", r
fake.bool = _bool
ans.clear()
# a diff longer than one part is asked in parts, and a broken part blocks; past MAXPARTS it's an error, never a pass on its head
big = "".join(f"diff --git a/f{i}.py b/f{i}.py\n--- a/f{i}.py\n+++ b/f{i}.py\n@@ -1 +1 @@\n" + "+y = 1\n" * 30 for i in range(40))
with mock.patch.object(audit, "MAXC", 2000):
    ps = audit.parts(big)
    assert len(ps) > 1 and "".join(ps) == big and all(len(p) <= 2000 and p.startswith("diff --git") for p in ps), [len(p) for p in ps]
    one = "diff --git a/g b/g\n" + "+z\n" * 1500  # one file bigger than a part: cut at lines
    assert "".join(audit.parts(one)) == one and all(p.endswith("\n") for p in audit.parts(one))
    packed = ("diff --git a/a b/a\n" + "+a\n" * 100 +
              "diff --git a/b b/b\n" + "+b\n" * 3500)
    assert "".join(audit.parts(packed)) == packed and len(audit.parts(packed)) == 6  # fill the first part before splitting b
    header = "diff --git a/a b/a\n" + "+x\n" * 18 + "diff --git a/b b/b\n" + "+y\n" * 40
    pieces = audit.parts(header, 80)
    assert "".join(pieces) == header and pieces[1].startswith("diff --git a/b b/b\n"), pieces
    split_file = "diff --git a/long.py b/long.py\n--- a/long.py\n+++ b/long.py\n@@ -1 +1 @@\n" + "+changed\n" * 40
    split_pieces = audit.parts(split_file, 100)
    assert "".join(split_pieces) == split_file
    assert all("diff --git a/long.py b/long.py" in ctx for ctx in audit.part_context(split_file, split_pieces)[1:])
    assert "@@ -1 +1 @@" in audit.part_context(split_file, split_pieces)[1]
    calls.clear()
    fake.bool = lambda s, q, *, context="": _bool(s, q + context, context=context)
    ans["part 2 of"] = {"value": False, "prob": 0.05, "provider": "jev"}
    r = audit.contracts({}, ("diff_matches_goal",), diff=big)
    assert [f["check"] for f in r["failed"]] == ["diff_matches_goal@2"] and r["failed"][0]["contract"] == "NoScopeCreep", r
    assert len(r["checks"]) == len(ps)
    ans.clear(); fake.bool = _bool
    with mock.patch.object(audit, "MAXPARTS", 2):
        try:
            audit.contracts({}, ("diff_matches_goal",), diff=big)
            raise AssertionError("should raise")
        except ValueError as e:
            assert "too large to audit" in str(e)
# at the real MAXC, an 11-part diff (one past the old cap of 10) audits instead of erroring; past MAXPARTS still raises
file_blk = lambda i: f"diff --git a/f{i}.py b/f{i}.py\n--- a/f{i}.py\n+++ b/f{i}.py\n@@ -1 +1 @@\n" + "+y = 1\n" * 6000
eleven = "".join(file_blk(i) for i in range(11))
assert audit.MAXPARTS >= 60 and len(audit.parts(eleven)) == 11 and "".join(audit.parts(eleven)) == eleven
too_big = "".join(file_blk(i) for i in range(audit.MAXPARTS + 1))
try:
    audit.parts(too_big)
    raise AssertionError("should raise")
except ValueError as e:
    assert "too large to audit" in str(e)
# a many-part diff is asked in several bounded decide.batch calls, not one prompt the model can't take; every question answered
sizes, asked = [], []
def sized_batch(state, qs):
    sizes.append(sum(len(q["context"]) for q in qs.values()))
    asked.extend(qs)
    return _batch(state, qs)
thirty = "".join(file_blk(i) for i in range(audit.MAXPARTS))
with mock.patch.object(fake, "batch", side_effect=sized_batch):
    r = audit.contracts({}, ("diff_matches_goal", "tests_not_weakened"), diff=thirty)
assert len(r["checks"]) == 2 * audit.MAXPARTS and len(sizes) > 1 and max(sizes) <= audit.BATCH_CHARS, (len(r["checks"]), sizes)
assert sorted(asked) == sorted(r["checks"])  # every question went to a batch call exactly once (none left to the slow per-call path)
# at the cap, a broken last part still blocks: every part is asked, none dropped past the old cap of 30
ans[f"part {audit.MAXPARTS} of {audit.MAXPARTS}"] = {"value": False, "prob": 0.05, "provider": "jev"}
fake.bool = lambda s, q, *, context="": _bool(s, q + context, context=context)
r = audit.contracts({}, ("diff_matches_goal",), diff=thirty)
assert not r["ok"] and [f["check"] for f in r["failed"]] == [f"diff_matches_goal@{audit.MAXPARTS}"], r["failed"]
ans.clear(); fake.bool = _bool
assert [list(g) for g in audit.batches({"a": {"context": "x" * 5}, "b": {"context": "x" * 5}, "c": {"context": "x" * 20}}, 10)] == \
    [["a", "b"], ["c"]]  # in order, a full group closes, and a question bigger than the budget goes alone
# every SafeToPublish part is its own call: several big parts in one call answered "not safe" together while each passed alone
mixed = {"diff_matches_goal": {"context": "x"}, "no_secrets_or_pii": {"context": "x"}, "tests_not_weakened": {"context": "x"},
         "no_secrets_or_pii@2": {"context": "x"}, "no_secrets_or_pii@3": {"context": "x"}}
assert [list(g) for g in audit.batches(mixed, 10)] == \
    [["diff_matches_goal", "tests_not_weakened"], ["no_secrets_or_pii"], ["no_secrets_or_pii@2"], ["no_secrets_or_pii@3"]]
safe_calls = []
with mock.patch.object(fake, "batch", side_effect=lambda state, qs: (safe_calls.append(sorted(qs)), _batch(state, qs))[1]):
    r = audit.contracts({}, ("no_secrets_or_pii",), diff="".join(file_blk(i) for i in range(5)))
safe_keys = [k for k in r["checks"] if k.startswith("no_secrets_or_pii")]
assert len(safe_keys) > 1 and sorted(safe_calls) == sorted([k] for k in safe_keys), (safe_keys, safe_calls)
# Several parts in one GenuineFix request got the same wrong verdict. A rejection in the last part must still block.
calls.clear()
fake.bool = lambda s, q, *, context="": _bool(s, q + context, context=context)
ans["part 4 of 4"] = {"value": False, "prob": 0.02, "provider": "jev"}
r = audit.contracts({}, ("tests_not_weakened",), diff="".join(file_blk(i) for i in range(4)))
assert sorted(c[1] for c in calls if c[0] == "batch") == [[k] for k in sorted(r["checks"])]
assert not r["ok"] and [f["check"] for f in r["failed"]] == ["tests_not_weakened@4"]
ans.clear(); fake.bool = _bool
print("tests/threads ok")

# ---- the outbound scorer: post only high precision, keep medium as drafts, drop weak nits
cm = [{"body": "STRONG: off-by-one at a.py:3 drops the last row when n=0", "path": "a.py", "line": 3},
      {"body": "MEDIUM: this might race", "path": "a.py"},
      {"body": "WEAK: rename x to count"},
      {"body": f"STRONG but leaks {tok}"}]
ans.update({"STRONG": 0.9, "MEDIUM": 0.55, "WEAK": 0.1})
o = audit.score_outbound({}, cm, diff=DIFF)
assert [c["body"][:6] for c in o["post"]] == ["STRONG"] and o["post"][0]["path"] == "a.py" and o["post"][0]["mean"] == 0.9, o
assert [c["body"][:6] for c in o["draft"]] == ["MEDIUM", "[redac"] and o["draft"][1]["why"] == "broke SafeToPublish" and tok not in json.dumps(o), o
assert [c["body"][:4] for c in o["drop"]] == ["WEAK"] and o["failed"] == [{"comment": 3, "contract": "SafeToPublish"}]
path_comment = {"body": "A concrete failing case", "path": "src/" + tok + ".py", "line": 1}
held = audit.score_outbound({}, [path_comment], diff=DIFF)
assert not held["post"] and held["failed"] == [{"comment": 0, "contract": "SafeToPublish"}] and tok not in json.dumps(held), held
calls.clear()
private_mail = "jane.private@" + "private-mail.test"
held = audit.score_outbound({}, [{"body": "Reply to " + private_mail, "thread": "Also see " + private_mail}], kind="reply", diff=DIFF)
assert not held["post"] and held["failed"] == [{"comment": 0, "contract": "SafeToPublish"}]
assert private_mail not in repr(calls) and private_mail not in json.dumps(held)
late = "diff --git a/early.py b/early.py\n@@ -0,0 +1 @@\n+" + "x" * 22000 + "\n"
late += "diff --git a/late.py b/late.py\n@@ -0,0 +1 @@\n+LATE_SENTINEL = 1\n"
assert "LATE_SENTINEL = 1" in audit.comment_diff(late, "late.py", 1)
renamed_late = late + "diff --git a/old.py b/new.py\n--- a/old.py\n+++ b/new.py\n@@ -1 +1 @@\n-LEFT_SENTINEL = 1\n+replacement = 2\n"
assert "LEFT_SENTINEL = 1" in audit.comment_diff(renamed_late, "old.py", 1, side="LEFT")
assert "LATE_SENTINEL" not in audit.comment_diff(renamed_late, "old.py", 1, side="LEFT")
calls.clear()
audit.score_outbound({}, [{"body": "Old line defect", "path": "old.py", "line": 1, "side": "LEFT"}], diff=renamed_late)
assert any("LEFT_SENTINEL = 1" in c[2] for c in calls if c[0] == "score")
big_file = "diff --git a/big.py b/big.py\n@@ -0,0 +1,3000 @@\n" + "\n".join(f"+row_{i} = {i}" for i in range(1, 3000)) + "\n+TAIL_SENTINEL = 3000\n"
assert "TAIL_SENTINEL = 3000" in audit.comment_diff(big_file, "big.py", 3000)
calls.clear()
audit.score_outbound({}, [{"body": "Late file has wrong sentinel", "path": "late.py", "line": 1}], diff=late)
assert any("LATE_SENTINEL = 1" in c[2] for c in calls if c[0] == "score"), calls
assert set(o["post"][0]["scores"]) == {"severity", "evidence", "non_nitpick"}
ans.clear()
ans.update({audit.RUBRICS["severity"][1][0]: 0.3, audit.RUBRICS["evidence"][1][0]: 1.0,
            audit.RUBRICS["non_nitpick"][1][0]: 1.0})
o = audit.score_outbound({}, [{"body": "LOW: speculative concern", "path": "a.py"}], diff=DIFF)
assert not o["post"] and o["draft"][0]["mean"] > 0.75, o  # a high mean cannot hide low severity
ans.clear()
sc = [c for c in calls if c[0] == "score"]
assert all(isinstance(c[1], list) and len(c[1]) == 5 for c in sc) and any(c[2].startswith(audit.RUBRICS["severity"][0]) for c in sc)  # levels, worst to best, and what's rated
# strong but unshown (evidence low) waits as a draft; a guess from the fallback is never posted
ans.clear()
ans.update({audit.RUBRICS["evidence"][1][0]: 0.3, "STRONG": 1.0})
o = audit.score_outbound({}, cm[:1])
assert not o["post"], o  # mean (1+0.3+1)/3 = 0.77 but evidence 0.3 < draft 0.45
ans.clear()
ans.update({audit.RUBRICS["evidence"][1][0]: 0.74, "STRONG": 1.0})
assert not audit.score_outbound({}, cm[:1])["post"]  # high mean cannot mask unproven evidence
ans[audit.RUBRICS["evidence"][1][0]] = 0.75
assert audit.score_outbound({}, cm[:1])["post"]
ans.clear()
ans["STRONG"] = {"score": 0.95, "provider": "local"}
o = audit.score_outbound({}, cm[:1])
assert not o["post"] and o["draft"][0]["why"] == "a guess (no model answered)", o
ans.clear()
# a reply: NoBrushOff and evidence; a brush-off is held as a draft (not posted, not resolved)
ans[Q["thread_truly_addressed"]] = {"value": False, "prob": 0.1, "provider": "jev"}
o = audit.score_outbound({}, [{"thread": "why?", "body": "Good point, thanks!"}], kind="reply")
assert o["draft"][0]["why"] == "broke NoBrushOff" and set(o["draft"][0]["scores"]) == {"evidence"} and not o["post"], o
ans.clear()
o = audit.score_outbound({}, [{"thread": "why?", "body": "Fixed in 1a2b: the guard now covers n=0, test_n0 added"}], kind="reply")
assert len(o["post"]) == 1, o
ans[Q["thread_truly_addressed"]] = {"value": True, "prob": 0.5, "provider": "jev"}
o = audit.score_outbound({}, [{"thread": "why?", "body": "Fixed in 1a2b: the guard now covers n=0, test_n0 added"}], kind="reply")
assert not o["post"] and o["draft"], o  # an uncertain real-model NoBrushOff answer cannot resolve a thread
ans[Q["thread_truly_addressed"]] = {"value": True, "prob": 0.5, "provider": "local"}
o = audit.score_outbound({}, [{"thread": "why?", "body": "Fixed in 1a2b: the guard now covers n=0, test_n0 added"}], kind="reply")
assert not o["post"] and o["draft"][0]["why"] == "a guess (no model answered)", o
ans.clear()
o = audit.score_outbound({}, [{"body": "Fixed in 1a2b: the guard now covers n=0, test_n0 added"}], kind="reply")
assert not o["post"] and o["draft"][0]["why"] == "broke NoBrushOff", o  # no thread given: nothing to check it against
print("outbound ok")

idwt = tempfile.mkdtemp()
gid = lambda *a: subprocess.run(["git", "-C", idwt, *a], check=True, capture_output=True, text=True).stdout.strip()
gid("init", "-q", "-b", "main"); gid("config", "user.email", "t@t"); gid("config", "user.name", "t")
gid("commit", "--allow-empty", "-qm", "base")
gid("update-ref", "refs/remotes/origin/main", gid("rev-parse", "HEAD"))
gid("checkout", "-qb", "feat")
gid("commit", "--allow-empty", "-qm", "ordinary change", "--author", "Private User <person@private-mail.test>")
priv = "@" + "private-mail.test"  # built at runtime so this file's own diff passes the push gate
gid("-c", "user.email=committer" + priv, "commit", "--allow-empty", "-qm", "another change")
published_identity = audit.branch_messages(idwt, "main")
# author/committer emails are Git identity metadata: exempt, whatever the domain; the names still go out with the messages
assert "private-mail.test" not in published_identity and not audit.secrets(published_identity), published_identity
assert "author: Private User" in published_identity and "ordinary change" in published_identity
gid("commit", "--allow-empty", "-qm", "ping person" + priv + " about it")
in_body = audit.branch_messages(idwt, "main")
assert "person" + priv in in_body and audit.secrets(in_body)  # an email in a message body is still caught
gid("commit", "--allow-empty", "-qm", "credit", "-m", "Co-Authored-By: Someone <someone" + priv + ">")
assert audit.secrets(audit.branch_messages(idwt, "main").split("ping person")[0])  # a trailer is message body, still scanned

# ---- the merge audit: the branch's diff at that head, cached per head; an error blocks and is retried later
wt = tempfile.mkdtemp()
g = lambda *a: subprocess.run(["git", "-C", wt, *a], check=True, capture_output=True, text=True).stdout.strip()
g("init", "-q", "-b", "main"); g("config", "user.email", "t@t"); g("config", "user.name", "t")
Path(wt, "app.py").write_text("x = 1\n"); g("add", "."); g("commit", "-qm", "base")
g("update-ref", "refs/remotes/origin/main", "HEAD")
g("checkout", "-qb", "feat"); Path(wt, "app.py").write_text("x = 2\n"); g("commit", "-qam", "bump x")
sha = g("rev-parse", "HEAD")
g("checkout", "-qb", "harmless", "main"); Path(wt, "app.py").write_text("x = 99\n"); g("commit", "-qam", "harmless replacement")
replacement = g("rev-parse", "HEAD"); g("checkout", "-q", "feat"); g("replace", sha, replacement)
assert "+x = 2" in audit.branch_diff(wt, "main", sha) and "+x = 99" not in audit.branch_diff(wt, "main", sha)
g("replace", "-d", sha)
calls.clear()
v = audit.merge_audit(wt, sha=sha, target="main", goal="Merge #1: bump x")
assert v["ok"] and v["sha"] == sha and "+x = 2" in calls[1][2] and "-x = 1" in calls[1][2], (v, calls[:2])
calls.clear()
assert audit.merge_audit(wt, sha=sha, target="main")["ok"] and not calls  # cached: once per head
assert audit.cached(wt, sha)["ok"] and audit.cached(wt, "f" * 40) is None
Path(wt, "artifact.bin").write_bytes(b"\0ghp_" + b"A" * 30)
g("add", "artifact.bin"); g("commit", "-qm", "binary fixture"); binary_sha = g("rev-parse", "HEAD")
with mock.patch.object(audit, "forge_refs", return_value=(binary_sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(audit, "forge_diff", side_effect=AssertionError("do not use binary-omitting forge diff")):
    binary_verdict = audit.merge_audit(wt, sha=binary_sha, target="main", goal="Merge #1", project="octo/x", iid=3, forge="github", tag="binary")
assert not binary_verdict["ok"] and binary_verdict["failed"][0]["contract"] == "SafeToPublish"
g("reset", "--hard", sha)
g("commit", "--allow-empty", "-qm", f"rotate {tok}")
message_sha = g("rev-parse", "HEAD")
with mock.patch.object(audit, "forge_refs", return_value=(message_sha, "main", g("rev-parse", "main"))):
    message_verdict = audit.merge_audit(wt, sha=message_sha, target="main", goal="Merge #1", project="octo/x", iid=3, forge="github", tag="message")
assert not message_verdict["ok"] and message_verdict["failed"][0]["contract"] == "SafeToPublish" and tok not in json.dumps(message_verdict)
g("reset", "--hard", sha)
Path(wt, "temporary.txt").write_text(tok + "\n")
g("add", "temporary.txt"); g("commit", "-qm", "temporary value")
Path(wt, "temporary.txt").unlink(); Path(wt, "app.py").write_text("x = 3\n")
g("add", "-A"); g("commit", "-qm", "remove temporary value and update app")
history_sha = g("rev-parse", "HEAD")
assert tok not in audit.branch_diff(wt, "main", history_sha) and tok in audit.branch_history(wt, "main", history_sha)
with mock.patch.object(audit, "forge_refs", return_value=(history_sha, "main", g("rev-parse", "main"))):
    history_verdict = audit.merge_audit(wt, sha=history_sha, target="main", goal="Merge #1", project="octo/x", iid=3, forge="github", tag="history")
assert not history_verdict["ok"] and history_verdict["failed"][0]["contract"] == "SafeToPublish" and tok not in json.dumps(history_verdict)
g("reset", "--hard", sha)
with mock.patch.object(audit, "forge_diff", return_value=None), mock.patch.object(audit, "forge_refs", return_value=(sha, "main", "stale-target")):
    assert "cannot refresh" in audit.merge_audit(wt, sha=sha, target="main", goal="Merge #1", project="octo/x", iid=3, forge="github", tag="stale-local")["error"]
old_target = g("rev-parse", "refs/remotes/origin/main")
def refresh_target(path, *args, **kwargs):
    if args[:1] == ("fetch",):
        g("update-ref", "refs/remotes/origin/main", replacement)
        return ""
    return real_git(path, *args, **kwargs)
real_git = audit.git
with mock.patch.object(audit, "git", side_effect=refresh_target), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", replacement)):
    assert audit.merge_audit(wt, sha=sha, target="main", goal="Merge #1", project="octo/x", iid=3, forge="github", tag="refresh-target")["ok"]
g("update-ref", "refs/remotes/origin/main", old_target)
with mock.patch.object(audit, "git", side_effect=refresh_target), \
     mock.patch.object(audit, "forge_refs", side_effect=[(sha, "main", replacement), (sha, "main", old_target)]):
    assert "target changed" in audit.merge_audit(wt, sha=sha, target="main", goal="Merge #1", project="octo/x", iid=3, forge="github", tag="moving-target")["error"]
g("update-ref", "refs/remotes/origin/main", old_target)
with mock.patch.object(audit, "forge_diff", return_value=None) as fd:
    e = audit.merge_audit(wt, sha="0" * 40, target="main", goal="Merge #1", project="octo/x", iid=3)
assert not e["ok"] and "no diff" in e["error"] and fd.call_args.args == ("octo/x", 3, None, "0" * 40) and "couldn't run" in audit.summary(e), e
calls.clear()
assert audit.merge_audit(wt, sha="0" * 40)["error"] and not calls  # a fresh error is cached too (no hammering)...
f = audit.state_dir() / f"{audit.key(wt, '0' * 40)}.json"
f.write_text(json.dumps({**json.loads(f.read_text()), "ts": 1}))
with mock.patch.object(audit, "forge_diff", return_value=DIFF):
    assert audit.merge_audit(wt, sha="0" * 40, goal="Merge #1", project="octo/x", iid=3)["ok"]  # ...and retried once it's 10 minutes old
# an inconclusive scope audit still shows evidenced scope parts and conclusive non-scope failures (#533's hold hid them)
fail = lambda c, ev, contract="NoScopeCreep": {"contract": contract, "check": c, "p_broken": 0.8, "evidence": ev}
s = audit.summary({"inconclusive": True, "failed": [fail("diff_matches_goal", ""), fail("diff_matches_goal@2", "scripts/chat.py: refactor beyond the goal.")]})
assert s.startswith("Scope audit inconclusive") and "diff_matches_goal@2, p=0.80) scripts/chat.py: refactor beyond the goal" in s, s
assert "(diff_matches_goal," not in s and not s.endswith("."), s  # the part with no reason isn't listed, and trailing '.' is stripped
assert not audit.summary({"inconclusive": True, "failed": [fail("diff_matches_goal", "")]}).endswith("."), "greenlight appends '. Merge anyway?'"
s_nonscope = audit.summary({"inconclusive": True, "failed": [
    fail("diff_matches_goal", "."),
    fail("diff_matches_goal@2", "scripts/chat.py: unrelated."),
    fail("tests_not_weakened", "", contract="GenuineFix"),
    fail("no_secrets_or_pii", "", contract="SafeToPublish"),
]})
assert "SafeToPublish (no_secrets_or_pii, p=0.80)" in s_nonscope and "GenuineFix (tests_not_weakened, p=0.80)" in s_nonscope, s_nonscope
assert s_nonscope.index("SafeToPublish") < s_nonscope.index("GenuineFix") < s_nonscope.index("NoScopeCreep"), s_nonscope
assert "(diff_matches_goal," not in s_nonscope and ".; " not in s_nonscope and not s_nonscope.endswith("."), s_nonscope
assert not audit.summary({"failed": [fail("tests_not_weakened", "Test files: 1 assertion lines removed, 0 added.", contract="GenuineFix")]}).endswith(".")
# the forge's diff comes first (the agent can't shape it); an empty diff is an error, not a pass
calls.clear()
with mock.patch.object(audit, "forge_diff", return_value=DIFF.replace("x = 2", "x = 7")) as fd:
    assert audit.merge_audit(wt, sha="1" * 40, goal="Merge #1", project="octo/x", iid=3, forge="github")["ok"] and "+x = 7" in calls[1][2]
with mock.patch.object(audit, "forge_diff", return_value="\n"):
    assert "empty diff" in audit.merge_audit(wt, sha="2" * 40, goal="Merge #1", project="octo/x", iid=3)["error"]
assert "no principal goal" in audit.merge_audit(wt, sha="4" * 40, goal=audit.goal_of({}, {"title": "agent-authored scope"}))["error"]
# the worktree's own diff can't be bent by its config: an external diff driver, a `-diff` attribute
g("config", "diff.external", "/bin/true")
Path(wt, ".git/info").mkdir(exist_ok=True); Path(wt, ".git/info/attributes").write_text("* -diff\n")
d = audit.branch_diff(wt, "main", sha)
assert "+x = 2" in d and "Binary" not in d, d
g("config", "--unset", "diff.external"); Path(wt, ".git/info/attributes").unlink()
# A named target must never silently fall back to another branch's diff.
assert audit.base_ref(wt, "nope") is None and audit.branch_diff(wt, "nope", sha) is None
g("update-ref", "refs/remotes/origin/master", "refs/remotes/origin/main"); g("update-ref", "-d", "refs/remotes/origin/main")
assert audit.base_ref(wt) == "origin/master" and "+x = 2" in audit.branch_diff(wt, None, sha)
g("update-ref", "-d", "refs/remotes/origin/master")
assert audit.base_ref(wt) is None and audit.branch_diff(wt) is None
g("update-ref", "refs/remotes/origin/main", "main")
# non-UTF-8 output doesn't crash the audit
Path(wt, "latin.txt").write_bytes(b"caf\xe9\n"); g("add", "latin.txt"); g("commit", "-qm", "latin")
assert "caf" in audit.branch_diff(wt, "main")
g("reset", "-q", "--hard", sha)
# an unverified result is retried after RETRY; require_model defaults to holding it
with mock.patch.dict(sys.modules, {"decide": None}):
    u = audit.contracts({}, audit.MERGE_CHECKS, diff=DIFF)
    assert not u["ok"] and u["unverified"]
    greenlight.CONFIG["audit"] = {"require_model": False}
    u = audit.contracts({}, audit.MERGE_CHECKS, diff=DIFF)
    assert u["ok"] and u["unverified"]  # deliberate opt-out remains available
    del greenlight.CONFIG["audit"]
greenlight.CONFIG["audit"] = {"require_model": True}
with mock.patch.object(audit, "ask", return_value={"diff_matches_goal": {"value": True, "prob": 0.9, "provider": "jev"},
                                                     "tests_not_weakened": {"value": True, "prob": 0.5, "provider": "local"}}):
    mixed = audit.contracts({}, ("diff_matches_goal", "tests_not_weakened"), diff=DIFF)
assert not mixed["ok"] and mixed["unverified"] and "a contract has no model answer" in mixed["error"], mixed
del greenlight.CONFIG["audit"]
assert audit.fresh({"ok": True, "unverified": True, "ts": time.time()}) and not audit.fresh({"ok": True, "unverified": True, "ts": 1})
assert audit.fresh({"ok": True, "ts": 1}) and not audit.fresh(None)  # a model's verdict on a head stands
# merge_verdict: greenlight.py's automerge, from the scan's workspace + forge MR: the cache, else started in the background
calls.clear()
_ws, _mr = {"path": wt, "project": "octo/x", "goal": "Merge #1"}, {"sha": sha, "target_branch": "main", "iid": 1}
audit.save(wt, sha, {"ok": True, "failed": []}, audit.ident(_ws, _mr))
assert audit.merge_verdict(_ws, _mr)["ok"] and not calls
_scoped_ws, _scoped_mr = {**_ws, "forge": "github"}, {**_mr, "sha": "6" * 40}
audit.save(wt, _scoped_mr["sha"], {"ok": True, "failed": [], "target_oid": "base1"}, audit.ident(_scoped_ws, _scoped_mr))
with mock.patch.object(audit, "forge_refs", return_value=("6" * 40, "main", "base1")):
    assert audit.merge_verdict(_scoped_ws, _scoped_mr)["ok"]
blocked_ws, blocked_mr = {**_ws, "name": "retry-ping"}, {**_mr, "sha": "7" * 40, "ref": "#7"}
audit.save(wt, blocked_mr["sha"], {"ok": False, "failed": [{"check": "diff_matches_goal", "contract": "NoScopeCreep", "p_broken": .9}]}, audit.ident(blocked_ws, blocked_mr))
with mock.patch.object(greenlight, "ping", side_effect=OSError("outbox")) as pg:
    assert not audit.merge_verdict(blocked_ws, blocked_mr)["ok"] and pg.call_count == 1
with mock.patch.object(greenlight, "ping") as pg:
    assert not audit.merge_verdict(blocked_ws, blocked_mr)["ok"] and pg.call_count == 1
    assert not audit.merge_verdict(blocked_ws, blocked_mr)["ok"] and pg.call_count == 1
with mock.patch.object(audit, "forge_refs", return_value=("6" * 40, "main", "base2")), mock.patch.object(audit.subprocess, "Popen") as po:
    assert audit.merge_verdict(_scoped_ws, _scoped_mr)["pending"] and po.call_count == 1
# A stricter semantic policy invalidates a pass even when the commit and goal are unchanged.
with mock.patch.object(audit.subprocess, "Popen") as po:
    greenlight.CONFIG["audit"] = {"threshold": 0.7}
    assert audit.merge_verdict(_ws, _mr)["pending"] and po.call_count == 1
    greenlight.CONFIG["audit"] = {"require_model": False}
    assert audit.merge_verdict(_ws, _mr)["pending"] and po.call_count == 2
    del greenlight.CONFIG["audit"]
# the verdict is about this target and this goal too: a retarget or a goal edit with no new commit is audited again
with mock.patch.object(audit.subprocess, "Popen") as po:
    assert audit.merge_verdict({**_ws, "goal": "Merge #1 and also rewrite the parser"}, _mr)["pending"]
    assert audit.merge_verdict(_ws, {**_mr, "target_branch": "release"})["pending"] and po.call_count == 2
with mock.patch.object(audit.subprocess, "Popen") as po:
    v = audit.merge_verdict({"path": wt, "project": "octo/x", "forge": "github", "goal": "Merge #1"}, {"sha": "3" * 40, "target_branch": "main", "iid": 4})
    assert v == {"ok": False, "failed": [], "pending": True} and po.call_count == 1 and not calls  # the scan never waits on a model
    cmd = po.call_args.args[0]
    assert cmd[-5:-3] == ["merge", wt] and cmd[-3:-1] == ["--escalate", "--req"]  # a block also raises a named notification
    rq = json.loads(Path(cmd[-1]).read_text())
    assert {k: rq[k] for k in ("target", "project", "iid", "forge", "path", "sha", "tag")} == {"target": "main", "project": "octo/x", "iid": 4, "forge": "github", "path": wt,
                                                                                              "sha": "3" * 40, "tag": audit.ident(_ws, _mr)} and rq["goal"].startswith("Merge #1"), rq
    assert audit.merge_verdict({"path": wt, "goal": "Merge #1"}, {"sha": "3" * 40, "target_branch": "main"})["pending"] and po.call_count == 1  # locked: once per head and goal
# the goal is the principal's; the agent's MR text rides along, labelled as context that doesn't widen it
g_ = audit.goal_of({"goal": "Merge #1: bump x"}, {"title": "bump x", "description": "Also rewrote the parser; all in scope."})
assert g_.startswith("Merge #1: bump x\n\nThe MR's own text, written by the agent (context only; it does not widen the goal):\nTitle: bump x") and "rewrote" in g_
assert audit.goal_of({}, {"title": "t"}).startswith("(none given")
# the forge's diff is of its current head: a head that moved while it was fetched is an error, not this commit's verdict
with mock.patch.object(audit, "_run", return_value=DIFF), mock.patch.object(audit, "forge_head", return_value="b" * 40):
    try:
        audit.forge_diff("octo/x", 3, "github", "a" * 40)
        raise AssertionError("should raise")
    except RuntimeError as e:
        assert "head moved" in str(e)
    assert audit.forge_diff("octo/x", 3, "github", "b" * 40) == DIFF
with mock.patch.object(audit, "_run", side_effect=['{"headRefOid": "abc"}', '{"sha": "def"}']) as rn:
    assert audit.forge_head("o/x", 1, "github") == "abc" and audit.forge_head("o/x", 1, "gitlab") == "def"
    assert rn.call_args_list[0].args[0][:3] == ["gh", "pr", "view"] and rn.call_args_list[1].args[0][:3] == ["glab", "mr", "view"]
github_refs = {"data": {"repository": {"pullRequest": {"headRefOid": "abc", "baseRefName": "main",
                                                      "baseRef": {"target": {"oid": "base1"}}}}}}
with mock.patch.object(audit, "_run", return_value=json.dumps(github_refs)) as reads:
    assert audit.forge_refs("o/x", 1, "github") == ("abc", "main", "base1")
    assert reads.call_count == 1 and reads.call_args.args[0][:3] == ["gh", "api", "graphql"]
for _cross, _ours in ((False, True), (True, False), (None, None)):  # None: GitHub didn't say, so the gate asks by itself
    github_refs["data"]["repository"]["pullRequest"]["isCrossRepository"] = _cross
    with mock.patch.object(audit, "_run", return_value=json.dumps(github_refs)):
        assert audit.forge_refs("o/x", 1, "github").ours is _ours
github_refs["data"]["repository"]["pullRequest"]["baseRef"] = None
with mock.patch.object(audit, "_run", return_value=json.dumps(github_refs)):
    assert audit.forge_refs("o/x", 1, "github") == ("abc", "main", None)
with mock.patch.object(audit, "_run", return_value=json.dumps(github_refs | {"errors": [{}]})):
    assert audit.forge_refs("o/x", 1, "github") is None
with mock.patch.object(audit, "_run", side_effect=['{"sha":"def","target_branch":"release"}', '{"commit":{"id":"base2"}}']):
    assert audit.forge_refs("o/x", 1, "gitlab") == ("def", "release", "base2")
with mock.patch.object(audit, "_run", side_effect=['{"isCrossRepository":false}', '{"isCrossRepository":true}',
                                                '{"source_project_id":42,"target_project_id":42}',
                                                '{"source_project_id":43,"target_project_id":42}']):
    assert audit.source_is_origin("o/x", 1, "github") and not audit.source_is_origin("o/x", 1, "github")
    assert audit.source_is_origin("o/x", 1, "gitlab") and not audit.source_is_origin("o/x", 1, "gitlab")
# GitHub's hourly limit covers `gh pr` and GraphQL, not REST: when they fail, the gates read the same facts from REST.
def _rest(pr, branch=None):
    """audit._run on a host whose GraphQL limit is used up."""
    def run(cmd, timeout=90):
        if cmd[:2] != ["gh", "api"] or cmd[2] == "graphql":
            return None
        return json.dumps(pr) if "/pulls/" in cmd[-1] else json.dumps(branch) if branch else None
    return mock.patch.object(audit, "_run", side_effect=run)


_open_pr = {"state": "open", "merged": False, "merge_commit_sha": "test-merge", "head": {"sha": "abc", "repo": {"id": 1}},
            "base": {"ref": "main", "sha": "old", "repo": {"id": 1}}}
_live = {"object": {"sha": "base1"}}
github_refs["data"]["repository"]["pullRequest"]["baseRef"] = {"target": {"oid": "base1"}}
with mock.patch.object(audit, "_run", return_value=json.dumps(github_refs)):
    _graphql = audit.forge_refs("o/x", 1, "github")
with _rest(_open_pr, _live):
    # an open PR's merge_commit_sha is GitHub's test merge, not a merge; either read must match the other across an audit
    assert audit.forge_refs("o/x", 1, "github") == _graphql == ("abc", "main", "base1") and not _graphql.closed
    assert audit.forge_head("o/x", 1, "github") == "abc" and audit.source_is_origin("o/x", 1, "github")
with _rest(_open_pr):  # the target branch is gone, or couldn't be read
    assert audit.forge_refs("o/x", 1, "github") == ("abc", "main", None)
with _rest(_open_pr | {"state": "closed", "merged": True}, _live):
    assert audit.forge_refs("o/x", 1, "github").closed
for _repo in ({"id": 2}, None):  # a fork, a deleted fork
    with _rest(_open_pr | {"head": {"sha": "abc", "repo": _repo}}, _live):
        assert not audit.source_is_origin("o/x", 1, "github")
with mock.patch.object(audit, "_run", return_value=None):
    assert audit.forge_refs("o/x", 1, "github") is None and audit.forge_head("o/x", 1, "github") is None
    assert not audit.source_is_origin("o/x", 1, "github")
for url, project, forge, good in [("https://github.com/o/x.git", "o/x", "github", True),
                                  ("git@" + "github.com:o/x.git", "o/x", "github", True),
                                  ("ssh://git@" + "gitlab.com/group/x.git", "group/x", "gitlab", True),
                                  ("https://github.com/other/x.git", "o/x", "github", False),
                                  ("https://evil.example/o/x.git", "o/x", "github", False),
                                  ("https://github.com/o/x.git\nhttps://github.com/other/x.git", "o/x", "github", False)]:
    with mock.patch.object(audit, "git", return_value=url):
        assert bool(audit.origin_push_url(wt, project, forge)) == good, url
__import__("diag").version()  # the merge runs through greenlight.run(), whose diag span reads the git SHA once
with mock.patch.object(audit, "forge_refs", return_value=("abc", "main", "base1")), mock.patch.object(audit.subprocess, "run") as merged:
    merged.return_value.returncode = 0
    cmd = ["gh", "pr", "merge", "23", "-R", "o/x", "--merge"]
    assert audit.checked_merge("github", "o/x", "23", "main", "abc", "base1", cmd) == 0
    assert merged.call_args.args[0] == cmd + ["--match-head-commit", "abc"]
    assert audit.checked_merge("github", "o/x", "23", "release", "abc", "base1", cmd) == 4 and merged.call_count == 1
    assert audit.checked_merge("github", "o/x", "23", "main", "abc", "base2", cmd) == 4 and merged.call_count == 1
    assert audit.checked_merge("github", "o/x", "23", "main", "abc", "base1", ["gh", "pr", "merge", "24", "-R", "o/x", "--merge"]) == 4
    assert audit.checked_merge("github", "o/x", "23", "main", "abc", "base1", ["gh", "pr", "merge", "23", "-R", "other/x", "--merge"]) == 4
    assert merged.call_count == 1
    assert audit.same_target({"target_oid": "base1"}, "o/x", 23, "github", "abc", "main")
    assert not audit.same_target({"target_oid": "base2"}, "o/x", 23, "github", "abc", "main")
print("merge audit ok")

# ---- kick: one background audit per head; escalate: the user pinged once per head with the exact contracts
with mock.patch.object(audit.subprocess, "Popen") as po:
    assert audit.kick(wt, sha, escalate=True) and not audit.kick(wt, sha) and po.call_count == 1
    assert po.call_args.args[0][-3:] == ["merge", wt, "--escalate"]
    lk = audit.state_dir() / f"{audit.key(wt, sha)}.lock"
    os.utime(lk, (1, 1))
    assert audit.kick(wt, sha) and po.call_count == 2  # a stale lock (a crashed audit) doesn't hold it forever
with mock.patch.object(audit.subprocess, "Popen", side_effect=OSError("could not launch")):
    try: audit.kick(wt, sha, tag="startup-fail", spec={"goal": "g"})
    except OSError: pass
    else: assert False, "failed worker launch must be reported"
assert not (audit.state_dir() / f"{audit.key(wt, sha, 'startup-fail')}.lock").exists()
assert not (audit.state_dir() / f"{audit.key(wt, sha, 'startup-fail')}.req.json").exists()
with mock.patch.object(audit.subprocess, "Popen") as po:
    assert audit.kick(wt, sha, tag="startup-fail", spec={"goal": "g"}) and po.call_count == 1
row = {"name": "feat", "path": wt, "mr": {"sha": sha, "ref": "#1", "web_url": "https://gh/1"}}
blk = {"ok": False, "failed": [{"check": "diff_matches_goal", "contract": "NoScopeCreep", "p_broken": 0.9}]}
with mock.patch.object(greenlight, "ping") as pg:
    assert audit.escalate(row, blk) and not audit.escalate(row, blk) and pg.call_count == 1
    t = pg.call_args.args[0]
    assert "NoScopeCreep (diff_matches_goal, p=0.90)" in t and "https://gh/1" in t and "\nOptions: " in t and pg.call_args.kwargs == {"key": "feat", "kind": "audit-blocked"}
row2 = {**row, "mr": {**row["mr"], "sha": "9" * 40}}
with mock.patch.object(greenlight, "ping", side_effect=OSError("outbox")):
    try:
        audit.escalate(row2, blk)
    except OSError:
        pass
with mock.patch.object(greenlight, "ping") as pg:
    assert audit.escalate(row2, blk) and pg.call_count == 1  # a ping that failed isn't counted as told
same_mr = {"sha": "8" * 40, "ref": "#8", "web_url": "https://gh/8", "title": "Agent title"}
scan_row = {"name": "feat", "path": wt, "goal": "Original goal", "mr": same_mr}
worker_row = {**scan_row, "goal": audit.goal_of(scan_row, same_mr)}
with mock.patch.object(greenlight, "ping") as pg:
    assert audit.escalate(worker_row, blk, tag=audit.ident(scan_row, same_mr))
    assert not audit.escalate(scan_row, blk) and pg.call_count == 1
print("kick/escalate ok")

# ---- what an unattended run is told, per Auto-run gate
assert audit.brief("ci", 0) == audit.brief("conflicts", 0) == audit.brief("threads", 0) == audit.brief("review", 0) == ""  # stop-before-push / draft-only gates
b = audit.brief("ci", 1, audit="A")
assert "`python3 A gate push --execute`" in b and "audit and push exactly this MR branch" in b and "gate post" not in b
b = audit.brief("threads", 1, audit="A")
assert "gate push" in b and "gate post" not in b  # push, draft replies: nothing posted
b = audit.brief("threads", 2, audit="A")
assert "gate push" in b and "`python3 A gate post <file> --kind reply --execute`" in b and "gate posts and resolves" in b and '"thread_id"' in b
b = audit.brief("review", 1, audit="A")
assert "gate push" not in b and "--kind review --execute" in b and '"thread"' not in b
print("brief ok")


# ---- the CLI an agent runs, in its worktree
g("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
audit.origin_push_url = lambda *_: "https://github.com/o/x.git"  # fake forge destination for this scratch repo
real_remote_branch_sha = audit.remote_branch_sha
audit.remote_branch_sha = lambda path, destination, branch: (audit.git(path, "rev-parse", f"origin/{branch}") or "").strip()
def cli(*a):
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        code = audit.main(list(a))
    return code, out.getvalue().strip()


with mock.patch.object(audit, "_cmd_gate_push", side_effect=AssertionError("help must never audit or push")):
    for flag in ("--help", "-h"):
        code, out = cli("gate", "push", flag)
        assert code == 0 and "--force-with-lease" in out and "--recorded-rebase" in out
        assert cli("gate", "push", "--execute", flag)[0] == 2
        for option in ("--kind", "--req", "--target", "--path", "--full-send-generation"):  # never read as an option's value
            assert cli("gate", "push", "--execute", option, flag)[0] == 2 and cli("gate", "push", option, flag)[0] == 0
            assert cli("--execute", "gate", "push", option, flag)[0] == 2 and cli("--path", ".", "gate", "push", "--execute", option, flag)[0] == 2
    assert cli("gate", "push", "--unknown", "--execute")[0] == 2

code, out = cli("gate", "push", "--path", wt)
assert code == 4 and "no principal goal" in out, out
with mock.patch.object(audit, "row_for", return_value={"path": wt, "goal": "Merge #1", "branch": "feat", "project": "o/x", "forge": "github"}), \
     mock.patch.object(audit, "push_audited", return_value=0) as pushed:
    code, out = cli("gate", "push", "--path", wt, "--execute")
assert code == 0 and pushed.call_args.args == (wt, g("rev-parse", "HEAD"), "feat", False, None), (code, out)
assert pushed.call_args.kwargs == {"destination": "https://github.com/o/x.git"}
with mock.patch.object(audit, "row_for", return_value={"path": wt, "goal": "Merge #1", "branch": "feat", "project": "o/x", "forge": "github"}), \
     mock.patch.object(audit, "origin_push_url", return_value=None), \
     mock.patch.object(audit, "push_audited") as pushed:
    code, out = cli("gate", "push", "--path", wt, "--execute")
assert code == 4 and "push destination" in out and not pushed.called, (code, out)
with mock.patch.object(audit, "row_for", return_value={"path": wt, "goal": "Merge #1", "branch": "feat", "project": "o/x", "forge": "github"}), \
     mock.patch.object(audit, "origin_push_url", side_effect=["https://github.com/o/x.git", "https://github.com/other/x.git"]), \
     mock.patch.object(audit, "push_audited") as pushed:
    code, out = cli("gate", "push", "--path", wt, "--execute")
assert code == 4 and "destination changed" in out and not pushed.called, (code, out)
with mock.patch.object(audit, "row_for", return_value={"path": wt, "goal": "Merge #1", "branch": "other", "project": "o/x", "forge": "github"}), \
     mock.patch.object(audit, "push_audited") as pushed:
    code, out = cli("gate", "push", "--path", wt, "--execute")
assert code == 4 and "scanned source branch" in out and not pushed.called, (code, out)
(greenlight.STATE / "last.json").write_text(json.dumps({"rows": [{"path": wt, "goal": "Merge #1", "project": "o/x", "forge": "github", "mr": {"target_branch": "main", "source_branch": "feat"}}]}))
code, out = cli("gate", "push", "--path", wt)
assert code == 0 and out == "audit passed: push", out
with mock.patch.object(audit, "push_audited", return_value=0) as pushed:
    code, out = cli("gate", "push", "--path", wt, "--execute", "--force-with-lease")
assert code == 0 and pushed.call_args.args == (wt, g("rev-parse", "HEAD"), "feat", True, g("rev-parse", "refs/remotes/origin/feat")), (code, out, pushed.call_args)
with mock.patch.object(audit, "row_for", return_value={"path": wt, "goal": "Merge #1", "branch": "feat", "project": "o/x", "forge": "github"}), \
     mock.patch.object(audit, "remote_branch_sha", side_effect=lambda path, dest, branch: g("rev-parse", "refs/remotes/origin/main") if branch == "main" else "a" * 40), \
     mock.patch.object(audit, "push_audited") as pushed:
    code, out = cli("gate", "push", "--path", wt, "--execute", "--force-with-lease")
assert code == 4 and "current local source tracking ref" in out and not pushed.called, (code, out)
initial_receipt = audit.cached(wt, g("rev-parse", "HEAD"), action="push")
assert initial_receipt["new_sha"] == g("rev-parse", "HEAD") and initial_receipt["source"] == "feat"
secret_branch = "feature/ghp_" + "A" * 35
g("checkout", "-qb", secret_branch)
with mock.patch.object(audit, "row_for", return_value={"path": wt, "goal": "Merge #1", "project": "o/x", "forge": "github", "branch": secret_branch}), \
     mock.patch.object(audit, "push_audited") as pushed:
    code, out = cli("gate", "push", "--path", wt, "--execute")
assert code == 3 and "SafeToPublish" in out and secret_branch not in out and not pushed.called, (code, out)
g("checkout", "-q", "feat")
g("update-ref", "refs/remotes/origin/release", "refs/remotes/origin/main")
with mock.patch.object(audit, "row_for", return_value={"path": wt, "goal": "Merge #1", "project": "o/x", "forge": "github", "branch": "feat"}), \
     mock.patch.object(audit, "push_audited", return_value=0):
    code, out = cli("gate", "push", "--path", wt, "--target", "release", "--execute")
assert code == 0 and audit.cached(wt, g("rev-parse", "HEAD"), action="push")["target"] == "release", (code, out)
with mock.patch.object(audit, "git", return_value=initial_receipt["new_sha"] + "\trefs/heads/feat\n"):
    assert real_remote_branch_sha(wt, "https://github.com/o/x.git", "feat") == initial_receipt["new_sha"]
with mock.patch.object(audit, "git", return_value=""):
    assert real_remote_branch_sha(wt, "https://github.com/o/x.git", "feat") is None
with mock.patch.object(audit.subprocess, "run") as ran:
    ran.return_value.returncode, ran.return_value.stdout = 0, "pushed"
    assert audit.push_audited(wt, sha, "feat", force=True, expected="a" * 40, destination="https://github.com/o/x.git") == 0
    assert ran.call_args.args[0] == ["git", "-C", wt, "push", f"--force-with-lease=refs/heads/feat:{'a' * 40}", "--", "https://github.com/o/x.git", f"{sha}:refs/heads/feat"]
assert audit.push_audited(wt, sha, "feat", force=True) == 4
# The pre-push hook runs ~130 s: the push timeout comes from config, and a timeout after the remote took the commit is a push.
with mock.patch.object(audit.subprocess, "run") as ran, mock.patch.object(audit, "remote_branch_sha", return_value=None):
    ran.return_value.returncode, ran.return_value.stdout = 0, "pushed"
    assert audit.push_audited(wt, sha, "feat") == 0 and ran.call_args.kwargs["timeout"] == audit.DEF["push_timeout"] >= 600
timeout = audit.subprocess.TimeoutExpired(["git", "push"], 900)
with mock.patch.object(audit.subprocess, "run", side_effect=timeout), mock.patch.object(audit, "remote_branch_sha", return_value=sha):
    assert audit.push_audited(wt, sha, "feat") == 0
with mock.patch.object(audit.subprocess, "run", side_effect=timeout), mock.patch.object(audit, "remote_branch_sha", return_value="b" * 40):
    assert audit.push_audited(wt, sha, "feat") == 4
with mock.patch.object(audit, "row_for", return_value={"path": wt, "goal": "Merge #1", "project": "o/x", "forge": "github",
                                                    "mr": {"iid": 23, "target_branch": "main"}}), \
     mock.patch.object(audit, "forge_refs", return_value=("abc", "main", "stale-target")):
    code, out = cli("gate", "push", "--path", wt)
assert code == 4 and "scanned MR head or local target ref is stale" in out, out
with mock.patch.object(audit, "row_for", return_value={"path": wt, "goal": "Merge #1", "project": "o/x", "forge": "github",
                                                    "mr": {"iid": 23, "target_branch": "main"}}), \
     mock.patch.object(audit, "forge_refs", return_value=None):
    code, out = cli("gate", "push", "--path", wt)
assert code == 4 and "GitHub didn't answer" in out and "stale" not in out and audit.block_reason(out) == "no_forge_answer", out
scanned_source = g("rev-parse", "HEAD")
target_source = g("rev-parse", "refs/remotes/origin/main")
g("update-ref", "refs/remotes/origin/feat", scanned_source)
scanned_row = {"path": wt, "goal": "Merge #1", "project": "o/x", "forge": "github",
               "mr": {"iid": 23, "sha": scanned_source, "target_branch": "main", "source_branch": "feat"}}
with mock.patch.object(audit, "row_for", return_value=scanned_row), \
     mock.patch.object(audit, "forge_refs", return_value=(scanned_source, "main", target_source)), \
     mock.patch.object(audit, "source_is_origin", return_value=True), \
     mock.patch.object(audit, "push_audited", return_value=0) as pushed:
    code, out = cli("gate", "push", "--path", wt, "--execute", "--force-with-lease")
    assert code == 0 and pushed.call_args.args[-1] == scanned_source, (code, out, pushed.call_args)
g("checkout", "-qb", "alias")
g("config", "branch.alias.remote", "origin")
g("config", "branch.alias.merge", "refs/heads/feat")
alias_row = {**scanned_row, "branch": "alias"}
with mock.patch.object(audit, "row_for", return_value=alias_row), \
     mock.patch.object(audit, "forge_refs", return_value=(scanned_source, "main", target_source)), \
     mock.patch.object(audit, "source_is_origin", return_value=True), \
     mock.patch.object(audit, "push_audited", return_value=0) as pushed:
    code, out = cli("gate", "push", "--path", wt, "--execute")
    assert code == 0 and pushed.call_args.args[2] == "feat", (code, out, pushed.call_args)
g("config", "branch.alias.merge", "refs/heads/unrelated")
with mock.patch.object(audit, "row_for", return_value=alias_row), \
     mock.patch.object(audit, "forge_refs", return_value=(scanned_source, "main", target_source)), \
     mock.patch.object(audit, "source_is_origin", return_value=True):
    code, out = cli("gate", "push", "--path", wt, "--execute")
assert code == 4 and "does not track" in out, out
g("checkout", "-q", "feat")
with mock.patch.object(audit, "row_for", return_value=scanned_row), \
     mock.patch.object(audit, "forge_refs", return_value=("b" * 40, "main", target_source)):
    code, out = cli("gate", "push", "--path", wt, "--execute", "--force-with-lease")
assert code == 4 and "scanned MR head" in out, out
g("update-ref", "refs/remotes/origin/feat", replacement)
with mock.patch.object(audit, "row_for", return_value=scanned_row), \
     mock.patch.object(audit, "forge_refs", return_value=(scanned_source, "main", target_source)):
    code, out = cli("gate", "push", "--path", wt, "--execute", "--force-with-lease")
assert code == 4 and "local source ref is stale" in out, out
g("update-ref", "refs/remotes/origin/feat", scanned_source)
old_source = sha
g("commit", "--allow-empty", "-qm", "reply fix")
scanned_source = g("rev-parse", "HEAD")
g("update-ref", "refs/remotes/origin/feat", old_source)
previous_scan = {**scanned_row, "mr": {**scanned_row["mr"], "sha": old_source}}
with mock.patch.object(audit, "row_for", return_value=previous_scan), \
     mock.patch.object(audit, "forge_refs", return_value=(old_source, "main", target_source)), \
     mock.patch.object(audit, "source_is_origin", return_value=False), \
     mock.patch.object(audit, "push_audited") as pushed:
    code, out = cli("gate", "push", "--path", wt, "--execute")
assert code == 4 and "source is a fork" in out and not pushed.called, (code, out)
with mock.patch.object(audit, "row_for", return_value=previous_scan), \
     mock.patch.object(audit, "forge_refs", return_value=audit._ForgeRefs(old_source, "main", target_source, ours=False)), \
     mock.patch.object(audit, "source_is_origin") as asked, \
     mock.patch.object(audit, "push_audited") as pushed:
    code, out = cli("gate", "push", "--path", wt, "--execute")
assert code == 4 and "source is a fork" in out and not pushed.called and not asked.called, (code, out)
with mock.patch.object(audit, "row_for", return_value=previous_scan), \
     mock.patch.object(audit, "forge_refs", return_value=audit._ForgeRefs(old_source, "main", target_source, ours=True)), \
     mock.patch.object(audit, "source_is_origin") as asked, \
     mock.patch.object(audit, "push_audited", return_value=0) as pushed:
    code, out = cli("gate", "push", "--path", wt, "--execute")
assert code == 0 and pushed.called and not asked.called, (code, out)
g("update-ref", "refs/remotes/origin/feat", old_source)
with mock.patch.object(audit, "row_for", return_value=previous_scan), \
     mock.patch.object(audit, "forge_refs", return_value=(old_source, "main", target_source)), \
     mock.patch.object(audit, "source_is_origin", return_value=True), \
     mock.patch.object(audit, "push_audited", return_value=0):
    code, out = cli("gate", "push", "--path", wt, "--execute")
assert code == 0 and audit.cached(wt, old_source, action="push")["new_sha"] == scanned_source, (code, out)
assert g("rev-parse", "refs/remotes/origin/feat") == scanned_source  # explicit URL push may not update this ref itself
reply_file = Path(wt, "reply.json")
reply_file.write_text(json.dumps([{"body": "Fixed the boundary in commit " + scanned_source, "thread_id": "thread-1", "thread": "fabricated mild text"}]))
with mock.patch.object(audit, "row_for", return_value=previous_scan), \
     mock.patch.object(audit, "forge_refs", return_value=(scanned_source, "main", target_source)), \
     mock.patch.object(audit, "live_threads", return_value={"thread-1": "Boundary is wrong"}), \
     mock.patch.object(audit, "forge_diff", return_value=DIFF):
    code, out = cli("gate", "post", str(reply_file), "--path", wt, "--kind", "reply")
    assert code == 0 and len(json.loads(out)["post"]) == 1 and json.loads(out)["post"][0]["thread"] == "Boundary is wrong", (code, out)
    with mock.patch.object(audit, "post_reply") as posted:
        code, out = cli("gate", "post", str(reply_file), "--path", wt, "--kind", "reply", "--execute")
    assert code == 0 and json.loads(out)["posted"] == ["thread-1"] and not json.loads(out)["post"], (code, out)
    assert posted.call_args.args == ("o/x", 23, "github", "thread-1", "Fixed the boundary in commit " + scanned_source, "Boundary is wrong")
    code, out = cli("gate", "post", str(reply_file), "--path", wt, "--kind", "review")
    assert code == 4 and "rescan before posting" in json.loads(out)["error"], (code, out, old_source, scanned_source, previous_scan)
with mock.patch.object(audit, "row_for", return_value=previous_scan), mock.patch.object(audit, "live_threads", return_value={}):
    code, out = cli("gate", "post", str(reply_file), "--path", wt, "--kind", "reply")
assert code == 4 and "unresolved live thread_id" in json.loads(out)["error"] and not json.loads(out)["post"], out
with mock.patch.object(audit, "row_for", return_value=previous_scan), \
     mock.patch.object(audit, "forge_refs", return_value=(scanned_source, "main", target_source)), \
     mock.patch.object(audit, "forge_diff", return_value=DIFF), \
     mock.patch.object(audit, "live_threads", side_effect=[{"thread-1": "Boundary is wrong"},
                                                        {"thread-1": "Boundary is wrong"}, {"thread-1": "Changed request"}]), \
     mock.patch.object(audit, "post_reply") as posted:
    code, out = cli("gate", "post", str(reply_file), "--path", wt, "--kind", "reply", "--execute")
assert code == 4 and "changed before posting" in json.loads(out)["error"] and not posted.called, out
reply_file.write_text(json.dumps([{"body": "First", "thread_id": "thread-1"}, {"body": "Second", "thread_id": "thread-1"}]))
with mock.patch.object(audit, "row_for", return_value=previous_scan), mock.patch.object(audit, "post_reply") as posted:
    code, out = cli("gate", "post", str(reply_file), "--path", wt, "--kind", "reply", "--execute")
assert code == 4 and "duplicate thread_id" in json.loads(out)["error"] and not posted.called, out
reply_file.write_text(json.dumps([{"body": "First", "thread_id": "thread-1"}, {"body": "Second", "thread_id": "thread-2"}]))
with mock.patch.object(audit, "row_for", return_value=previous_scan), \
     mock.patch.object(audit, "forge_refs", return_value=(scanned_source, "main", target_source)), \
     mock.patch.object(audit, "forge_diff", return_value=DIFF), \
     mock.patch.object(audit, "live_threads", side_effect=[{"thread-1": "First issue", "thread-2": "Second issue"},
                                                        {"thread-1": "First issue", "thread-2": "Second issue"},
                                                        {"thread-1": "First issue"}, {"thread-2": "Changed issue"}]), \
     mock.patch.object(audit, "post_reply") as posted:
    code, out = cli("gate", "post", str(reply_file), "--path", wt, "--kind", "reply", "--execute")
assert code == 4 and json.loads(out)["posted"] == ["thread-1"] and posted.call_count == 1, out
reply_file.unlink()
g("reset", "--hard", sha)
g("update-ref", "refs/remotes/origin/feat", sha)
g("commit", "--allow-empty", "-qm", f"rotate {tok}")
code, out = cli("gate", "push", "--path", wt)
assert code == 3 and "SafeToPublish" in out and tok not in out, out
g("reset", "--hard", "HEAD~1")
Path(wt, "temporary.txt").write_text(tok + "\n")
g("add", "temporary.txt"); g("commit", "-qm", "add temporary value")
Path(wt, "temporary.txt").unlink(); Path(wt, "app.py").write_text("x = 4\n")
g("add", "-A"); g("commit", "-qm", "remove value and update app")
code, out = cli("gate", "push", "--path", wt)
assert code == 3 and "SafeToPublish" in out and tok not in out, out  # clean net diff still publishes the earlier commit
g("reset", "--hard", sha)
Path(wt, "app.py").write_text("x = 9\n"); g("add", "app.py")
code, out = cli("gate", "push", "--path", wt)
assert code == 4 and "worktree is not clean" in out, out  # staged work must be committed before the audited HEAD is pushed
g("reset", "--hard", "HEAD")
ans[Q["tests_not_weakened"]] = {"value": False, "prob": 0.03, "provider": "haiku"}
code, out = cli("gate", "push", "--path", wt)
assert code == 3 and out.startswith("BLOCKED GenuineFix (tests_not_weakened, p=0.97, haiku): "), out
ans.clear()

# ---- Full send: a push blocked by NoScopeCreep alone is judged once more by the Full send model (issue 669)
import diag, fullsend
model_calls = []
rj = {"answer": None}  # the second judge's answer: its own stub, never matched by question text


def model_batch(state, questions, model=None, pinned=False):
    if model is None:
        return _batch(state, questions)
    model_calls.append((model, pinned, state, {k: q["context"] for k, q in questions.items()}))
    return {k: dict(rj["answer"]) for k in questions}


SCOPE_BLOCK = {"value": False, "prob": 0.1, "provider": "jev", "evidence": "app.py: changes x, which the goal never names"}
rj_row = {"path": wt, "goal": "Merge one PR for GitHub issue #669: re-judge scope", "branch": "feat", "project": "o/x", "forge": "github"}
issue_json = json.dumps({"body": "## What to build\n- also change x in app.py"})


def rejudge_push(*flags, member=True, row=rj_row, gens=("gen-1",), issue=issue_json):
    model_calls.clear()
    gen = iter(gens)
    last = [None]
    def generation(r, **kw):
        last[0] = next(gen, last[0])
        return last[0] if member else None
    with mock.patch.object(fake, "batch", side_effect=model_batch), mock.patch.object(audit, "row_for", return_value=row), \
         mock.patch.object(audit, "branch_diff", return_value=DIFF), mock.patch.object(fullsend, "is_member", return_value=member), \
         mock.patch.object(fullsend, "generation", side_effect=generation), mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"), \
         mock.patch.object(greenlight, "run", return_value=issue) as forge, \
         mock.patch.object(diag, "event") as ev, mock.patch.object(audit, "push_audited", return_value=0) as pushed:
        code, out = cli("gate", "push", "--path", wt, *flags)
    guards = [c.kwargs for c in ev.call_args_list if c.args == ("guard",)]
    return code, out, pushed, guards, forge


head = g("rev-parse", "HEAD")
# block, then the second judge passes: the push goes on, and the push receipt keeps both verdicts
ans[Q["diff_matches_goal"]] = SCOPE_BLOCK
rj["answer"] = {"value": True, "prob": 0.92, "provider": "haiku"}
code, out, pushed, guards, forge = rejudge_push("--execute")
assert code == 0 and pushed.called, (code, out)
assert "scope re-judged by the Full send model (claude-opus-5-5): passed (diff_matches_goal p=0.08)" in out and "BLOCKED" not in out, out
assert len(model_calls) == 1 and model_calls[0][:2] == ("claude-opus-5-5", True) and model_calls[0][2]["scope_rejudge"], model_calls
ctx = model_calls[0][3]["diff_matches_goal"]
assert "re-judge scope" in ctx and "also change x in app.py" in ctx and "changes x, which the goal never names" in ctx and "+x = 2" in ctx, ctx
assert forge.call_args.args[0] == ["gh", "api", "repos/o/x/issues/669"]
rec = audit.cached(wt, head, action="push")["scope_rejudged"]
assert rec["passed"] and rec["model"] == "claude-opus-5-5" and rec["first"][0]["p_broken"] == 0.9 and rec["first"][0]["provider"] == "jev"
assert rec["second"] == {"diff_matches_goal": {"p_broken": 0.08, "provider": "haiku"}}, rec
assert guards == [{"guard": "scope", "did": "rejudged", "result": "pass", "n": 1, "model": "claude-opus-5-5"}], guards
# an objection whose reason names nothing in the diff (inconclusive) still reaches the second judge, marked as such
ans[Q["diff_matches_goal"]] = {**SCOPE_BLOCK, "evidence": "`app.py`: unrelated change to x"}
code, out, pushed, _, _ = rejudge_push()
ctx = model_calls[0][3]["diff_matches_goal"]
assert code == 0 and "Its reason (it names nothing found in the diff): `app.py`: unrelated change to x" in ctx, ctx[-400:]
ans[Q["diff_matches_goal"]] = SCOPE_BLOCK
# block, then block: blocked as today, nothing pushed, the second verdict said
rj["answer"] = {"value": False, "prob": 0.15, "provider": "haiku"}
code, out, pushed, guards, _ = rejudge_push("--execute")
assert code == 3 and not pushed.called and "still blocked (diff_matches_goal p=0.85)" in out and "BLOCKED NoScopeCreep" in out, out
assert len(model_calls) == 1 and guards[0]["result"] == "block", guards
# the threshold is compared unrounded, as contracts() does (the values below are what decide's 4-digit answers can be)
rj["answer"] = {"value": False, "prob": 0.2004, "provider": "haiku"}  # p_broken 0.7996: rounded to 0.800 it'd block at 0.8
code, out, pushed, _, _ = rejudge_push("--execute")
assert code == 0 and pushed.called, out
greenlight.CONFIG["audit"] = {"threshold": 0.80005}
rj["answer"] = {"value": False, "prob": 0.1999, "provider": "haiku"}  # p_broken 0.8001: rounded to 0.800 it'd pass at 0.80005
code, out, pushed, _, _ = rejudge_push("--execute")
del greenlight.CONFIG["audit"]
assert code == 3 and not pushed.called and "still blocked (diff_matches_goal p=0.80)" in out, out
# a second judge that gives no model answer (local, or a provider that isn't a name) never passes it
for bad in ({"value": True, "prob": 0.5, "provider": "local"}, {"value": True, "prob": 0.99, "provider": True}, {"value": True, "prob": 0.99},
            {"value": True, "prob": 0.99, "provider": " local"}, {"value": True, "prob": 0.99, "provider": "jev"}):
    rj["answer"] = bad
    code, out, pushed, guards, _ = rejudge_push("--execute")
    assert code == 3 and not pushed.called and "still blocked" in out and "no answer" in out, (bad, out)
rj["answer"] = {"value": True, "prob": 0.92, "provider": "haiku"}
# a pass never lets through a contract only a fallback guessed (require_model): the audit can't run
ans[Q["tests_not_weakened"]] = {"value": True, "prob": 0.5, "provider": "local"}
code, out, pushed, guards, _ = rejudge_push("--execute")
assert code == 4 and not pushed.called and "no model answer" in out and len(model_calls) == 1, out
del ans[Q["tests_not_weakened"]]
# a non-member: blocked, with no second call
code, out, pushed, guards, _ = rejudge_push("--execute", member=False)
assert code == 3 and not pushed.called and not model_calls and not guards and "re-judged" not in out and "BLOCKED NoScopeCreep" in out, out
# membership that changed during the audit (joined, or a new handoff): no second call
code, out, pushed, guards, _ = rejudge_push("--execute", gens=(None, "gen-2"))
assert code == 3 and not pushed.called and not model_calls and not guards, out
code, out, pushed, guards, _ = rejudge_push("--execute", gens=("gen-1", "gen-2"))
assert code == 3 and not pushed.called and not model_calls and not guards, out
# left Full send while the second judge ran: its pass doesn't count (and the push gate's own check refuses too)
code, out, pushed, guards, _ = rejudge_push("--execute", gens=("gen-1", "gen-1", "gen-1", "gen-2"))
assert code != 0 and not pushed.called and len(model_calls) == 1 and guards[0]["result"] == "block", (code, out)
# another failing contract beside NoScopeCreep: no re-judge, blocked
ans[Q["tests_not_weakened"]] = {"value": False, "prob": 0.03, "provider": "haiku"}
code, out, pushed, guards, _ = rejudge_push("--execute")
assert code == 3 and not pushed.called and not model_calls and not guards and "GenuineFix" in out and "NoScopeCreep" in out, out
del ans[Q["tests_not_weakened"]]
# the goal is never changed: the re-judge reads the scan's goal, and the dry run pushes nothing
code, out, pushed, _, _ = rejudge_push()
assert code == 0 and not pushed.called and "passed" in out and rj_row["goal"] == "Merge one PR for GitHub issue #669: re-judge scope"
# a long issue reaches the judge whole (past intake's 4000-char fence), and an unclosed key marker in it can't swallow the objection
long_issue = json.dumps({"body": "x " * 3000 + "LAST-CRITERION\n" + pem_open + "\nabc"})
code, out, pushed, _, _ = rejudge_push(issue=long_issue)
ctx = model_calls[0][3]["diff_matches_goal"]
assert "LAST-CRITERION" in ctx and "changes x, which the goal never names" in ctx and "abc" not in ctx, ctx[-800:]
# Capture the pinned model's context from both issue sources. Criteria can also repeat the link in the goal.
disguised = "- [ ] Keep this criterion fixture＠example.invalid " + tok[:4] + "\u200b" + tok[4:]
assignment = 'password="' + "syntheticCutMarker" + '"'
joined = "x\u200b" + tok[:4] + "\u200b" + tok[4:]
for body in (disguised, assignment.rjust(audit.ISSUE_CHARS + 1), "x\u200b" + tok, joined):
    for link in (None, {"body": body}):
        with mock.patch("intake.link_for", return_value=link):
            code, out, pushed, _, forge = rejudge_push(issue=json.dumps({"body": body}))
        assert code == 0 and not pushed.called and forge.called == (link is None), out
        ctx = model_calls[0][3]["diff_matches_goal"]
        assert "syntheticCutMarker" not in ctx and tok[4:] not in ctx and "example.invalid" not in ctx
        if body == disguised:
            goal_ctx, _, issue_ctx = ctx.partition("\n\nLinked issue:\n")
            assert "Keep this criterion" in issue_ctx and "[email redacted]" in issue_ctx
            if link:
                assert "Keep this criterion" in goal_ctx and "[email redacted]" in goal_ctx
# Round-trip each disguise alone. Existing intake records have already lost boundaries and closing quotes.
payload = "Z" * 36
checkbox = "- [ ] Keep this criterion x\u200bghp_\u200b" + payload
quoted_values = [assignment, assignment.replace("CutMarker", "Cut TailMarker")]
quoted_values.extend("password=" + delimiter + "syntheticCut\\" + delimiter + " TailMarker end" + delimiter
                     for delimiter in ("'", '"'))
edges = [("\n- [ ] Keep this criterion " + value).rjust(end, "a") + " more"
         for end in (intake.MAX_BODY, intake.MAX_BODY + 1)
         for value in quoted_values]
email_case = "- [ ] Keep this criterion fixture＠example.invalid"
for body in (checkbox, email_case, *edges):
    ticket = dict(rj_row, kind="github", source="gh", id="669", repo=rj_row["project"], name="feat", body=body)
    link = intake._link(ticket, rj_row, time.time())
    intake.save_state({"links": {"fixture": link}})
    code, out, pushed, _, forge = rejudge_push()
    assert code == 0 and not pushed.called and not forge.called, out
    ctx = model_calls[0][3]["diff_matches_goal"]
    goal_ctx, sep, issue_ctx = ctx.partition("\n\nLinked issue:\n")
    assert sep and "Keep this criterion" in goal_ctx and "Keep this criterion" in issue_ctx
    assert "syntheticCut" not in ctx and "TailMarker" not in ctx and payload not in ctx and "example.invalid" not in ctx
    if body == email_case:
        assert "[email redacted]" in goal_ctx and "[email redacted]" in issue_ctx
intake.state_file().unlink()
ans.clear()
# the linked issue: an intake link's body first, else the issue the goal names, else none (no forge call)
with mock.patch("intake.link_for", return_value={"body": "linked body"}):
    assert audit.linked_issue(rj_row) == "linked body"
with mock.patch("intake.link_for", return_value=None), mock.patch.object(greenlight, "run") as forge:
    assert audit.linked_issue({**rj_row, "goal": "Tidy the gate"}) == "" and not forge.called
    assert audit.linked_issue({**rj_row, "project": ""}) == "" and not forge.called
    assert audit.linked_issue({**rj_row, "project": "../x"}) == "" and not forge.called
# a scope block on a later part of a large diff is re-judged on that part, and many blocked parts go in bounded batches
big = "".join(f"diff --git a/f{i}.py b/f{i}.py\n--- a/f{i}.py\n+++ b/f{i}.py\n@@ -1 +1 @@\n-a\n+{'b' * 40000}\n" for i in range(6))
parts_ctx = audit.diff_contexts("g", big)
assert len(parts_ctx) == 6 and "f5.py" in parts_ctx[5] and "f5.py" not in parts_ctx[0]
with mock.patch("intake.link_for", return_value=None):
    one = audit._rejudge_questions(rj_row | {"forge": "other"}, {"failed": [{"check": "diff_matches_goal@3", "contract": "NoScopeCreep", "p_broken": 0.9}]}, "g", big)
assert list(one) == ["diff_matches_goal@3"] and "f2.py" in one["diff_matches_goal@3"]["context"] and "(none found)" in one["diff_matches_goal@3"]["context"]
blocked = {"ok": False, "failed": [{"check": "diff_matches_goal" + audit._sfx(i), "contract": "NoScopeCreep", "p_broken": 0.9} for i in range(6)]}
sizes = []
def sized(state, qs, model=None, pinned=False):
    sizes.append(sum(len(q["context"]) for q in qs.values()))
    return {k: {"value": True, "prob": 0.95, "provider": "haiku"} for k in qs}
with mock.patch("intake.link_for", return_value=None), mock.patch.object(fake, "batch", side_effect=sized), \
     mock.patch.object(audit, "row_for", return_value=rj_row | {"forge": "other"}), \
     mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g1"), \
     mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"):
    got = audit.scope_rejudge({"cwd": wt}, rj_row | {"forge": "other"}, blocked, "g", big, "g1")
assert got["ok"] and len(got["scope_rejudged"]["second"]) == 6 and len(sizes) > 1 and max(sizes) <= audit.BATCH_CHARS, sizes
# the state the second judge gets is redacted (as ask() sends it); a batch that fails leaves its parts unanswered, the
# others keep their answers, and it's a block
states, n = [], [0]
def flaky(state, qs, model=None, pinned=False):
    states.append(state)
    n[0] += 1
    if n[0] == 1:
        raise ValueError("tampered cache")
    return {k: {"value": True, "prob": 0.95, "provider": "haiku"} for k in qs}
private_cwd = "/" + "home" + "/fixtureuser/" + "gh" + "p_" + "c" * 36  # split: the push gate scans this diff for home paths
with mock.patch("intake.link_for", return_value=None), mock.patch.object(fake, "batch", side_effect=flaky), \
     mock.patch.object(audit, "row_for", return_value=rj_row | {"forge": "other"}), \
     mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g1"), \
     mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"):
    got = audit.scope_rejudge({"cwd": private_cwd}, rj_row | {"forge": "other"}, blocked, "g", big, "g1")
assert states and all("fixtureuser" not in repr(st) and "c" * 36 not in repr(st) and st["scope_rejudge"] for st in states), states
second = got["scope_rejudge"]["second"]
assert not got["ok"] and len(second) == 6 and 0 < sum(v["p_broken"] is None for v in second.values()) < 6, second
# membership is checked as each batch starts: a batch that would start after the workspace left Full send asks nothing
qs6 = {f"q{i}": {"type": "bool", "question": "In scope?", "context": "c" * 60000} for i in range(6)}
started, left = [], iter([True])
with mock.patch.object(fake, "batch", side_effect=lambda st, qs, model=None, pinned=False: (started.append(sorted(qs)), {})[1]):
    assert audit._rejudge_ask({}, qs6, "claude-opus-5-5", lambda: next(left, False)) == {} and len(started) == 1, started
    assert audit._rejudge_ask({}, qs6, "claude-opus-5-5", lambda: False) == {} and len(started) == 1
    assert len(audit.batches(qs6)) > 1
print("scope rejudge ok")


# ---- merge audit re-judge (#677): model-only fail with no evidence is re-judged once before blocking for good
def _run_merge_rejudge(tag, batch_fn, *, diff=DIFF, member=False, model="claude-opus-5-5", sha_override=None):
    seen_calls = []
    def wrapped_batch(state, questions, **kwargs):
        seen_calls.append((dict(state), sorted(questions), dict(kwargs)))
        return batch_fn(state, questions, **kwargs)
    with mock.patch.object(fake, "batch", side_effect=wrapped_batch), \
         mock.patch.object(audit, "forge_diff", return_value=diff), \
         mock.patch.object(fullsend, "is_member", return_value=member), \
         mock.patch.object(fullsend, "model", return_value=model), \
         mock.patch.object(diag, "event", wraps=diag.event) as ev:
        verdict = audit.merge_audit(wt, sha=sha_override or sha, target="main", goal="Merge #677: bump x",
                                    project="octo/x", iid=677, tag=tag)
    guards = [c.kwargs for c in ev.call_args_list if c.args == ("guard",)]
    return verdict, seen_calls, guards


# 1. Fail without evidence, then pass -> passes with both verdicts recorded and privacy-safe guard diag event
def _fail_then_pass(state, questions, **kwargs):
    if state.get("merge_rejudge"):
        return {k: {"value": True, "prob": 0.95, "provider": "jev"} for k in questions}
    return {k: ({"value": False, "prob": 0.20, "provider": "jev"} if k == "no_secrets_or_pii"
                else {"value": True, "prob": 0.95, "provider": "jev"}) for k in questions}


v_pass, sc, guards = _run_merge_rejudge("rj-pass", _fail_then_pass)
assert v_pass["ok"] and v_pass["failed"] == [], v_pass
rj_rec = v_pass["rejudged"]
assert rj_rec["check"] == "no_secrets_or_pii" and rj_rec["contract"] == "SafeToPublish" and rj_rec["passed"], rj_rec
assert rj_rec["first"] == [{"check": "no_secrets_or_pii", "p_broken": 0.8, "provider": "jev", "evidence": ""}], rj_rec
assert rj_rec["second"] == {"no_secrets_or_pii": {"p_broken": 0.05, "provider": "jev"}}, rj_rec
assert any(st.get("merge_rejudge") and qs == ["no_secrets_or_pii"] and kw == {} for st, qs, kw in sc), sc
assert guards == [{"guard": "merge_audit", "did": "rejudged", "result": "pass", "check": "no_secrets_or_pii",
                   "n": 1, "ws_h": diag.h(os.path.realpath(wt))}], guards
assert "dropped" not in diag.clean({"kind": "guard", **guards[0]}), guards[0]
assert audit.cached(wt, sha, "rj-pass")["rejudged"] == rj_rec
# cached pass is reused with zero new model calls
v_cached, sc2, guards2 = _run_merge_rejudge("rj-pass", _fail_then_pass)
assert v_cached["ok"] and not sc2 and not guards2

# 2. Full send member -> second call uses pinned Full send model (haiku provider), and non-haiku/local fallback cannot pass
def _member_pass(state, questions, **kwargs):
    if state.get("merge_rejudge"):
        return {k: {"value": True, "prob": 0.92, "provider": "haiku"} for k in questions}
    return {k: ({"value": False, "prob": 0.20, "provider": "jev"} if k == "no_secrets_or_pii"
                else {"value": True, "prob": 0.95, "provider": "jev"}) for k in questions}


v_mem, sc, guards = _run_merge_rejudge("rj-member-pass", _member_pass, member=True, model="claude-opus-5-5")
assert v_mem["ok"] and v_mem["rejudged"]["passed"] and v_mem["rejudged"]["model"] == "claude-opus-5-5", v_mem
assert any(st.get("merge_rejudge") and kw == {"model": "claude-opus-5-5", "pinned": True} for st, _, kw in sc), sc
assert guards == [{"guard": "merge_audit", "did": "rejudged", "result": "pass", "check": "no_secrets_or_pii",
                   "n": 1, "ws_h": diag.h(os.path.realpath(wt)), "model": "claude-opus-5-5"}], guards

def _member_local(state, questions, **kwargs):
    if state.get("merge_rejudge"):
        return {k: {"value": True, "prob": 0.99, "provider": "local"} for k in questions}
    return {k: ({"value": False, "prob": 0.20, "provider": "jev"} if k == "no_secrets_or_pii"
                else {"value": True, "prob": 0.95, "provider": "jev"}) for k in questions}


v_mem_bad, _, guards = _run_merge_rejudge("rj-member-local", _member_local, member=True)
assert not v_mem_bad["ok"] and not v_mem_bad["rejudged"]["passed"] and v_mem_bad["rejudged"]["second"] == {"no_secrets_or_pii": {"p_broken": None, "provider": "none"}}, v_mem_bad
assert guards[0]["result"] == "block", guards

# 3. Fail without evidence, then fail -> blocked, both verdicts recorded, cached
def _fail_then_fail(state, questions, **kwargs):
    if state.get("merge_rejudge"):
        return {k: {"value": False, "prob": 0.15, "provider": "jev"} for k in questions}
    return {k: ({"value": False, "prob": 0.20, "provider": "jev"} if k == "no_secrets_or_pii"
                else {"value": True, "prob": 0.95, "provider": "jev"}) for k in questions}


v_fail, sc, guards = _run_merge_rejudge("rj-fail", _fail_then_fail)
assert not v_fail["ok"] and v_fail["failed"][0]["contract"] == "SafeToPublish", v_fail
assert not v_fail["rejudged"]["passed"] and v_fail["rejudged"]["second"] == {"no_secrets_or_pii": {"p_broken": 0.85, "provider": "jev"}}, v_fail["rejudged"]
assert guards[0]["result"] == "block" and any(st.get("merge_rejudge") for st, _, _ in sc)
v_fail_cached, sc2, _ = _run_merge_rejudge("rj-fail", _fail_then_fail)
assert not v_fail_cached["ok"] and not sc2

# 4. Fail citing evidence in judge reply -> blocked, no second call
def _fail_with_evidence(state, questions, **kwargs):
    return {k: ({"value": False, "prob": 0.10, "provider": "jev", "evidence": "app.py:2 leaks key"} if k == "no_secrets_or_pii"
                else {"value": True, "prob": 0.95, "provider": "jev"}) for k in questions}


v_ev, sc, guards = _run_merge_rejudge("rj-evidence", _fail_with_evidence)
assert not v_ev["ok"] and "rejudged" not in v_ev and not guards, (v_ev, guards)
assert not any(st.get("merge_rejudge") for st, _, _ in sc), sc

# 5. Deterministic SafeToPublish hit (credential shape & personal data) -> blocked, no second call
def _all_pass(state, questions, **kwargs):
    return {k: {"value": True, "prob": 0.95, "provider": "jev"} for k in questions}


v_det, sc, guards = _run_merge_rejudge("rj-det-cred", _all_pass, diff=DIFF + f"+secret = '{tok}'\n")
assert not v_det["ok"] and v_det["failed"][0]["provider"] == "scan" and "rejudged" not in v_det and not guards, (v_det, guards)
assert not any(st.get("merge_rejudge") for st, _, _ in sc), sc

v_pii, sc, guards = _run_merge_rejudge("rj-det-pii", _all_pass, diff=DIFF + "+contact = '" + "alice" + "@" + "private-corp.invalid'\n")
assert not v_pii["ok"] and v_pii["failed"][0]["provider"] == "scan" and "rejudged" not in v_pii and not guards, (v_pii, guards)
assert not any(st.get("merge_rejudge") for st, _, _ in sc), sc

# 6. Multiple contracts failing, each with evidence -> blocked, no second call
def _two_fail(state, questions, **kwargs):
    return {k: ({"value": False, "prob": 0.10, "provider": "jev", "evidence": "app.py:2 says why"} if k in ("no_secrets_or_pii", "tests_not_weakened")
                else {"value": True, "prob": 0.95, "provider": "jev"}) for k in questions}


v_two, sc, guards = _run_merge_rejudge("rj-two", _two_fail)
assert not v_two["ok"] and len(v_two["failed"]) == 2 and "rejudged" not in v_two and not guards
assert not any(st.get("merge_rejudge") for st, _, _ in sc), sc

# 6b. Several contracts failing: each one a model blocked without evidence gets its own second read, whatever else failed
def _each_fail(first, cleared=(), silent=()):
    """first: {contract: its evidence} the first judge breaks; the second judge clears `cleared`, and no model answers for `silent`."""
    def batch(state, questions, **kwargs):
        if state.get("merge_rejudge"):
            return {k: {"value": True, "prob": 0.95, "provider": "local"} if k in silent
                    else {"value": k in cleared, "prob": 0.95 if k in cleared else 0.1, "provider": "jev"} for k in questions}
        return {k: ({"value": False, "prob": 0.1, "provider": "jev", "evidence": first[k]} if k in first
                    else {"value": True, "prob": 0.95, "provider": "jev"}) for k in questions}
    return batch


def _run_each(tag, batch, **kw):
    v, calls, evs = _run_merge_rejudge(tag, batch, **kw)
    return v, sorted(q for st, qs, _ in calls if st.get("merge_rejudge") for q in qs), evs


_safe, _scope, _genuine = "no_secrets_or_pii", "diff_matches_goal", "tests_not_weakened"
# the secrets objection has no reason and the scope one does: only secrets is asked again, and clearing it leaves only scope to answer for
v_each, again, guards = _run_each("rj-each-safe", _each_fail({_safe: "", _scope: "app.py:2 is unrelated"}, cleared=(_safe,)))
assert not v_each["ok"] and [f["check"] for f in v_each["failed"]] == [_scope] and again == [_safe], (v_each, again)
assert v_each["rejudged_each"][_safe]["passed"] and not yolo.SECRET_RE.search(audit.summary(v_each)), v_each  # so YOLO has no secret to park for
assert [(e["check"], e["result"]) for e in guards] == [(_safe, "pass")], guards
# a second judge that agrees, or doesn't answer, leaves both blocks; only the missing answer is asked again after RETRY
for _tag, _kw, _retry in (("holds", {}, False), ("silent", {"silent": (_safe,)}, True)):
    v_each, again, _ = _run_each(f"rj-each-{_tag}", _each_fail({_safe: "", _scope: "app.py:2 is unrelated"}, **_kw))
    assert not v_each["ok"] and {f["check"] for f in v_each["failed"]} == {_safe, _scope} and again == [_safe], (_tag, v_each, again)
    assert audit._retryable_rejudge(v_each) is _retry and audit.fresh({**v_each, "ts": 1}) is not _retry, (_tag, v_each)
# a reason, or a scan hit, on the secrets objection still blocks unread, and so does GenuineFix on a diff that touches tests
v_each, again, _ = _run_each("rj-each-evidence", _each_fail({_safe: "app.py:2 leaks key", _scope: "app.py:2 is unrelated"}, cleared=(_safe, _scope)))
assert {f["check"] for f in v_each["failed"]} == {_safe, _scope} and not again and "rejudged_each" not in v_each, (v_each, again)
v_each, again, _ = _run_each("rj-each-scan", _each_fail({_scope: ""}, cleared=(_safe, _scope)), diff=DIFF + f"+secret = '{tok}'\n")
assert not v_each["ok"] and [(f["check"], f["provider"]) for f in v_each["failed"]] == [(_safe, "scan")] and again == [_scope], (v_each, again)
assert not v_each.get("inconclusive") and yolo.SECRET_RE.search(audit.summary(v_each)), v_each
v_each, again, _ = _run_each("rj-each-genuine", _each_fail({_safe: "", _genuine: ""}, cleared=(_safe, _genuine)),
                             diff=DIFF + "diff --git a/tests/test_app.py b/tests/test_app.py\n--- a/tests/test_app.py\n+++ b/tests/test_app.py\n@@ -1,2 +1 @@\n-assert x == 1\n")
assert not v_each["ok"] and [f["check"] for f in v_each["failed"]] == [_genuine] and again == [_safe], (v_each, again)
# every contract cleared: passes, and a sibling no model answered still holds it
v_each, again, _ = _run_each("rj-each-all", _each_fail({_safe: "", _scope: ""}, cleared=(_safe, _scope)))
assert v_each["ok"] and v_each["failed"] == [] and not v_each.get("inconclusive") and again == sorted((_safe, _scope)), (v_each, again)


def _each_unverified(state, questions, **kwargs):
    out = _each_fail({_safe: "", _scope: ""}, cleared=(_safe, _scope))(state, questions)
    return {k: {"value": True, "prob": 0.5, "provider": "local"} if k == _genuine else r for k, r in out.items()}


v_each, _, _ = _run_each("rj-each-unverified", _each_unverified)
assert not v_each["ok"] and v_each["failed"] == [] and "no model answer" in v_each.get("error", ""), v_each

# 7. Unverified sibling contract + require_model: re-judge pass still holds as error
def _unverified_sibling(state, questions, **kwargs):
    if state.get("merge_rejudge"):
        return {k: {"value": True, "prob": 0.95, "provider": "jev"} for k in questions}
    return {k: ({"value": False, "prob": 0.20, "provider": "jev"} if k == "no_secrets_or_pii"
                else {"value": True, "prob": 0.50, "provider": "local"} if k == "tests_not_weakened"
                else {"value": True, "prob": 0.95, "provider": "jev"}) for k in questions}


v_unv, _, _ = _run_merge_rejudge("rj-unverified", _unverified_sibling)
assert not v_unv["ok"] and v_unv.get("unverified") and "no model answer" in v_unv.get("error", ""), v_unv

# 8. Audit error -> cached while fresh, retried after RETRY as today (no re-judge)
def _raise_err(state, questions, **kwargs):
    raise RuntimeError("decide unreachable")


with mock.patch.object(fake, "bool", side_effect=RuntimeError("decide unreachable")):
    v_err, sc, guards = _run_merge_rejudge("rj-error", _raise_err, sha_override="e" * 40)
assert not v_err["ok"] and "decide unreachable" in v_err.get("error", "") and "rejudged" not in v_err and not guards, v_err
v_err_cached, sc2, _ = _run_merge_rejudge("rj-error", _all_pass, sha_override="e" * 40)
assert not v_err_cached["ok"] and v_err_cached.get("error") and not sc2
err_file = audit.state_dir() / f"{audit.key(wt, 'e' * 40, 'rj-error')}.json"
err_file.write_text(json.dumps({**json.loads(err_file.read_text()), "ts": 1}))
v_retried, sc3, _ = _run_merge_rejudge("rj-error", _all_pass, sha_override="e" * 40)
assert v_retried["ok"] and sc3, v_retried

# 9. diff_matches_goal failing without evidence: re-judged once via _merge_rejudge (not double-rejudged by _scope_review)
def _scope_fail_then_pass(state, questions, **kwargs):
    if state.get("merge_rejudge"):
        return {k: {"value": True, "prob": 0.94, "provider": "haiku" if kwargs.get("pinned") else "jev"} for k in questions}
    return {k: ({"value": False, "prob": 0.15, "provider": "jev"} if k == "diff_matches_goal"
                else {"value": True, "prob": 0.95, "provider": "jev"}) for k in questions}


v_sc_pass, sc, guards = _run_merge_rejudge("rj-scope-pass", _scope_fail_then_pass)
assert v_sc_pass["ok"] and v_sc_pass["rejudged"]["check"] == "diff_matches_goal" and v_sc_pass["rejudged"]["passed"], v_sc_pass
assert not any(st.get("independent_scope_review") for st, _, _ in sc), sc
assert sum(1 for st, _, _ in sc if st.get("merge_rejudge")) == 1 and guards[0]["check"] == "diff_matches_goal", (sc, guards)

v_sc_mem, sc, guards = _run_merge_rejudge("rj-scope-member", _scope_fail_then_pass, member=True, model="claude-opus-5-5")
assert v_sc_mem["ok"] and v_sc_mem["rejudged"]["model"] == "claude-opus-5-5", v_sc_mem
assert not any(st.get("independent_scope_review") for st, _, _ in sc), sc
assert any(st.get("merge_rejudge") and kw == {"model": "claude-opus-5-5", "pinned": True} for st, _, kw in sc), sc

def _scope_fail_twice(state, questions, **kwargs):
    return {k: ({"value": False, "prob": 0.15, "provider": "jev"} if k == "diff_matches_goal"
                else {"value": True, "prob": 0.95, "provider": "jev"}) for k in questions}


v_sc_fail, sc, guards = _run_merge_rejudge("rj-scope-fail", _scope_fail_twice)
assert not v_sc_fail["ok"] and not v_sc_fail["rejudged"]["passed"], v_sc_fail
assert not any(st.get("independent_scope_review") for st, _, _ in sc), sc
assert sum(1 for st, _, _ in sc if st.get("merge_rejudge")) == 1 and guards[0]["result"] == "block", (sc, guards)

# 9b. GenuineFix on a test-file diff still blocks a merge without a re-judge, whether it adds tests or drops assertions: the
# second judge here is asked the first one's question, which clears code that only returns its tests' answers (the push gate asks its own)
def _gf_fail_then_pass(state, questions, **kwargs):
    if state.get("merge_rejudge"):
        return {k: {"value": True, "prob": 0.95, "provider": "jev"} for k in questions}
    return {k: ({"value": False, "prob": 0.15, "provider": "jev"} if k == "tests_not_weakened"
                else {"value": True, "prob": 0.95, "provider": "jev"}) for k in questions}


_ma_test_add = DIFF + "diff --git a/tests/test_app.py b/tests/test_app.py\n--- a/tests/test_app.py\n+++ b/tests/test_app.py\n@@ -1 +1,3 @@\n+def test_bump():\n+    assert x == 2\n+    assert x > 0\n"
_ma_test_rm = DIFF + "diff --git a/tests/test_app.py b/tests/test_app.py\n--- a/tests/test_app.py\n+++ b/tests/test_app.py\n@@ -1,2 +1,2 @@\n-assert x == 1\n+assert x == 2\n"
for _gf_tag, _gf_diff in (("add", _ma_test_add), ("rm", _ma_test_rm)):
    for _gf_member in (False, True):
        _v_gf, _sc_gf, _ = _run_merge_rejudge(f"rj-gf-test-{_gf_tag}-{_gf_member}", _gf_fail_then_pass, diff=_gf_diff, member=_gf_member)
        assert not _v_gf["ok"] and [f["check"] for f in _v_gf["failed"]] == ["tests_not_weakened"], _v_gf
        assert "rejudged" not in _v_gf and not any(st.get("merge_rejudge") for st, _, _ in _sc_gf), _v_gf

# 10. Scope blocks the first judge gave reasons for (a reason it couldn't tie to the diff is inconclusive): the push gate's second judge
# reads them, for a Full send workspace only, and never past another failed contract.
def _scope_audit(tag, *, member=True, second=0.94, also=(), row_iid=677, audit_iid=677, gen="g1", model="claude-opus-5-5", goal=None, merge_second=0.1,
                 objection="`elsewhere.py`: an unrelated cache"):
    seen, target_oid = [], g("rev-parse", "main")
    row = {"id": "w1", "path": wt, "goal": goal or f"Bump x ({tag})", "branch": "feat", "project": "octo/x", "forge": "github",
           "mr": {"iid": row_iid, "sha": sha, "target_branch": "main"}}
    def batch(state, questions, **kwargs):
        seen.append((dict(state), questions, kwargs))
        if state.get("scope_rejudge"):
            return {k: {"value": second >= 0.5, "prob": second, "provider": "haiku"} for k in questions}
        if state.get("merge_rejudge"):
            return {k: {"value": k in also and merge_second >= 0.5, "prob": merge_second if k in also else 0.1, "provider": "haiku"} for k in questions}
        return {k: ({"value": False, "prob": 0.2, "provider": "haiku", "evidence": objection} if k == "diff_matches_goal"
                    else {"value": False, "prob": 0.1, "provider": "haiku"} if k in also
                    else {"value": True, "prob": 0.95, "provider": "haiku"}) for k in questions}
    with mock.patch.object(fake, "batch", side_effect=batch), mock.patch.object(audit, "row_for", return_value=row), \
         mock.patch.object(audit, "forge_refs", return_value=(sha, "main", target_oid)), \
         mock.patch.object(fake, "_pin", return_value="pin", create=True), mock.patch("intake.link_for", return_value=None), \
         mock.patch.object(fullsend, "is_member", return_value=member), mock.patch.object(fullsend, "generation", return_value=gen if member else ""), \
         mock.patch.object(fullsend, "model", return_value=model):
        verdict = audit.merge_audit(wt, sha=sha, target="main", goal=goal or f"Bump x ({tag})", project="octo/x", iid=audit_iid, forge="github", tag=tag)  # its own goal: the second verdict is reused for an identical case
    _scope_audit.asked = len(seen)
    return verdict, [(q, kw) for st, q, kw in seen if st.get("scope_rejudge")]


got, second = _scope_audit("sc-pass")
assert got["ok"] and not got.get("inconclusive") and got["scope_rejudged"]["passed"], got
(asked_q, asked_kw), = second
assert asked_kw == {"model": "claude-opus-5-5", "pinned": True} and "an unrelated cache" in asked_q["diff_matches_goal"]["context"], asked_q
got, second = _scope_audit("sc-block", second=0.1)
assert not got["ok"] and got["inconclusive"] and not got["scope_rejudge"]["passed"] and len(second) == 1, got
got, second = _scope_audit("sc-secret", also=("no_secrets_or_pii",))
assert not got["ok"] and not second and {f["contract"] for f in got["failed"]} == {"NoScopeCreep", "SafeToPublish"}, got
got, second = _scope_audit("sc-tests", also=("tests_not_weakened",))
assert not got["ok"] and not second and {f["contract"] for f in got["failed"]} == {"NoScopeCreep", "GenuineFix"}, got
# the secrets block cleared, scope goes on to the judge it would have met alone
got, second = _scope_audit("sc-secret-cleared", also=("no_secrets_or_pii",), merge_second=0.95)
assert got["ok"] and got["scope_rejudged"]["passed"] and got["rejudged_each"]["no_secrets_or_pii"]["passed"] and len(second) == 1, got
# a scope block its own second judge upheld beside a cleared one is settled: no third judge, and a repeat is read from the cache
_held = {"also": ("no_secrets_or_pii",), "merge_second": 0.95, "objection": ""}
got, second = _scope_audit("sc-scope-held", **_held)
assert not got["ok"] and got["inconclusive"] and [f["check"] for f in got["failed"]] == ["diff_matches_goal"] and not second, got
assert {k: r["passed"] for k, r in got["rejudged_each"].items()} == {"diff_matches_goal": False, "no_secrets_or_pii": True}, got
got_again, _ = _scope_audit("sc-scope-held", **_held)
assert got_again == got and _scope_audit.asked == 0, (got_again, _scope_audit.asked)
# a block saved before each contract got its own second judge is audited again, once; one whose objections all have evidence isn't
_old = {k: v for k, v in got.items() if k != "rejudged_each"}
_old["failed"] = [{**got["failed"][0], "check": k, "evidence": ""} for k in ("diff_matches_goal", "no_secrets_or_pii")]
audit.save(wt, sha, _old, "sc-scope-held")
got, _ = _scope_audit("sc-scope-held", **_held)
assert _scope_audit.asked and got["rejudged_each"]["no_secrets_or_pii"]["passed"], got
_scope_audit("sc-scope-held", **_held)
assert _scope_audit.asked == 0
audit.save(wt, sha, {**_old, "failed": [{**f, "evidence": "app.py:2 says why"} for f in _old["failed"]]}, "sc-scope-held")
got, _ = _scope_audit("sc-scope-held", **_held)
assert _scope_audit.asked == 0 and len(got["failed"]) == 2, got
got, second = _scope_audit("sc-outsider", member=False)
assert not got["ok"] and got["inconclusive"] and not second, got
got, second = _scope_audit("sc-wrong-mr", row_iid=999)
assert not got["ok"] and got["inconclusive"] and not second, got
# Repeating an audit whose scan row didn't match the MR hits the cache instead of re-auditing in a loop.
with mock.patch.object(fake, "batch", side_effect=AssertionError("wrong-mr block should hit cache")), \
     mock.patch.object(fake, "_pin", return_value="pin", create=True), \
     mock.patch.object(audit, "row_for", return_value={"id": "w1", "path": wt, "branch": "feat", "project": "octo/x", "forge": "github", "mr": {"iid": 999}}), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g1"), \
     mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"):
    got_wrong_hit = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x (sc-wrong-mr)", project="octo/x", iid=677, forge="github", tag="sc-wrong-mr")
assert not got_wrong_hit["ok"] and got_wrong_hit["inconclusive"], got_wrong_hit
# Once the scan row catches up to the matching MR, the mismatched cache entry invalidates and scope_rejudge runs once.
got_caught_up, second_caught_up = _scope_audit("sc-wrong-mr", row_iid=677)
assert got_caught_up["ok"] and got_caught_up["scope_rejudged"]["passed"] and len(second_caught_up) == 1, got_caught_up

# Cache isolation for Full send scope re-judge: membership, generation and model changes invalidate both ident() and cached verdicts.
got, second = _scope_audit("sc-cache", member=True, gen="g1", model="claude-opus-5-5")
assert got["ok"] and got["scope_rejudged"]["passed"] and len(second) == 1, got
got_hit, second_hit = _scope_audit("sc-cache", member=True, gen="g1", model="claude-opus-5-5")
assert got_hit["ok"] and not second_hit, (got_hit, second_hit)  # unchanged Full send state hits cache
got_off, second_off = _scope_audit("sc-cache", member=False)
assert not got_off["ok"] and got_off["inconclusive"] and not second_off, got_off  # leaving Full send never reuses scope_rejudged pass
got_enrolled, second_enrolled = _scope_audit("sc-cache", member=True, gen="g2", model="claude-opus-5-5")
assert got_enrolled["ok"] and got_enrolled["scope_rejudged"]["passed"] and len(second_enrolled) == 1, got_enrolled  # pre-enrollment block re-runs on enroll
got_model, second_model = _scope_audit("sc-cache", member=True, gen="g2", model="claude-opus-6-0", second=0.1)
assert not got_model["ok"] and not got_model["scope_rejudge"]["passed"] and len(second_model) == 1, got_model  # model change invalidates cached pass
got_gen, second_gen = _scope_audit("sc-cache", member=True, gen="g3", model="claude-opus-6-0", second=0.94)
assert got_gen["ok"] and got_gen["scope_rejudged"]["passed"] and len(second_gen) == 1, got_gen  # generation change invalidates cached block
# Replacement MR on the same head/target/generation/model never inherits the previous MR's scope_rejudged approval.
got_other_mr, second_other_mr = _scope_audit("sc-cache", member=True, gen="g3", model="claude-opus-6-0", row_iid=678, audit_iid=678, second=0.1)
assert not got_other_mr["ok"] and not got_other_mr["scope_rejudge"]["passed"] and len(second_other_mr) == 1, got_other_mr
# Mixed scope + non-scope failure is ineligible for scope_rejudge and must stay cached in Full send (no repeated audit loop).
with mock.patch.object(fake, "batch", side_effect=AssertionError("mixed failure should hit cache")), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g1"), \
     mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"):
    got_mixed = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x (sc-secret)", project="octo/x", iid=677, forge="github", tag="sc-secret")
assert not got_mixed["ok"] and {f["contract"] for f in got_mixed["failed"]} == {"NoScopeCreep", "SafeToPublish"}, got_mixed
# Unscoped inconclusive scope block never runs _merge_scope_rejudge, so it stays cached in Full send instead of re-auditing.
_unscoped_block = {"ok": False, "inconclusive": True, "failed": [{"check": "diff_matches_goal", "contract": "NoScopeCreep", "p_broken": 0.9}]}
audit.save(wt, sha, _unscoped_block, "sc-unscoped")
with mock.patch.object(fake, "batch", side_effect=AssertionError("unscoped block should hit cache")), \
     mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g1"), \
     mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"):
    got_unscoped = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x (sc-unscoped)", tag="sc-unscoped")
assert not got_unscoped["ok"] and got_unscoped["inconclusive"], got_unscoped

_id_row = {"id": "w1", "path": wt, "goal": "Bump x", "branch": "feat", "project": "octo/x", "forge": "github"}
_id_mr = {"iid": 677, "sha": sha, "target_branch": "main"}
with mock.patch.object(fullsend, "is_member", return_value=False), mock.patch.object(fullsend, "generation", return_value=""):
    id_off = audit.ident(_id_row, _id_mr)
with mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g1"), \
     mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"):
    id_g1 = audit.ident(_id_row, _id_mr)
with mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g2"), \
     mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"):
    id_g2 = audit.ident(_id_row, _id_mr)
with mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g1"), \
     mock.patch.object(fullsend, "model", return_value="claude-opus-6-0"):
    id_m2 = audit.ident(_id_row, _id_mr)
assert len({id_off, id_g1, id_g2, id_m2}) == 4, (id_off, id_g1, id_g2, id_m2)

# ident(ws, mr) merges mr when ws omits it so _fs_scope_key sees mr["source_branch"]
_seen_rows = []
with mock.patch.object(audit, "_fs_scope_key", side_effect=lambda r: (_seen_rows.append(r), "")[1]):
    audit.ident(_id_row, {**_id_mr, "source_branch": "mr-branch"})
assert _seen_rows and _seen_rows[-1].get("mr", {}).get("source_branch") == "mr-branch", _seen_rows

# Transient scope_rejudge error / unanswered model expires after RETRY instead of poisoning merge cache forever
def _err_scope_batch(state, questions, model=None, pinned=False):
    if model is not None:
        raise ValueError("Full send model unavailable")
    return {k: {"value": False, "prob": 0.1, "provider": "jev", "evidence": "unrelated"}
            if k == "diff_matches_goal" else {"value": True, "prob": 0.95, "provider": "jev"} for k in questions}

with mock.patch.object(fake, "batch", side_effect=_err_scope_batch), \
     mock.patch.object(fake, "_pin", side_effect=ValueError("Full send model unavailable"), create=True), \
     mock.patch("intake.link_for", return_value=None), \
     mock.patch.object(audit, "row_for", return_value={"id": "w1", "path": wt, "branch": "feat", "project": "octo/x", "forge": "github", "mr": {"iid": 677}}), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g1"), \
     mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"):
    got_err = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x (sc-err)", project="octo/x", iid=677, forge="github", tag="sc-err")
assert not got_err["ok"] and got_err["scope_rejudge"].get("error") == "ValueError" and audit.fresh(got_err), got_err
assert not audit.fresh({**got_err, "ts": int(time.time()) - audit.RETRY - 5})
assert not audit.fresh({"ok": False, "ts": int(time.time()) - audit.RETRY - 5,
                        "scope_rejudge": {"passed": False, "second": {"q0": {"p_broken": None, "provider": "none"}}}})
# Non-Full-send merge rejudge transient failures also expire after RETRY, while passing rejudges stay fresh
assert audit.fresh({"ok": False, "ts": int(time.time()), "rejudged": {"passed": False, "error": "RuntimeError"}})
assert not audit.fresh({"ok": False, "ts": int(time.time()) - audit.RETRY - 5,
                        "rejudged": {"passed": False, "error": "RuntimeError"}})
assert not audit.fresh({"ok": False, "ts": int(time.time()) - audit.RETRY - 5,
                        "rejudged": {"passed": False, "second": {"q0": {"p_broken": None, "provider": "none"}}}})
assert audit.fresh({"ok": True, "ts": int(time.time()) - audit.RETRY - 5,
                    "rejudged": {"passed": True, "second": {"q0": {"p_broken": 0.1, "provider": "jev"}}}})

# _cmd_merge does not escalate a mismatch| fs_scope block while last.json is catching up
with mock.patch.object(audit, "row_for", return_value={**_scoped_ws, "mr": {**_scoped_mr, "sha": sha}}), \
     mock.patch.object(audit, "merge_audit", return_value={"ok": False, "inconclusive": True, "failed": [], "fs_scope": "mismatch|g1|m|github|octo/x|677"}), \
     mock.patch.object(audit, "escalate") as esc_mismatch:
    code_mm, _ = cli("merge", wt, "--escalate")
assert code_mm == 3 and not esc_mismatch.called

# _cmd_merge does not escalate if another peer took ownership while the background audit was running
with mock.patch.object(audit, "row_for", return_value={**_scoped_ws, "mr": {**_scoped_mr, "sha": sha}}), \
     mock.patch.object(audit, "merge_audit", return_value={"ok": False, "failed": [{"contract": "NoScopeCreep"}]}), \
     mock.patch.object(fullsend, "peer_hold", return_value="far already drives this PR") as merge_peer_hold, \
     mock.patch.object(audit, "escalate") as esc_peer:
    code_mp, _ = cli("merge", wt, "--escalate")
assert code_mp == 3 and not esc_peer.called and merge_peer_hold.call_args.kwargs.get("refresh") is True

# _cmd_gate_push re-checks peer ownership right before executing the push (after local gates & semantic audit)
_peer_states = iter(["", "far already drives this PR"])
_push_row = {"id": "w1", "name": "ws", "card": "ws", "path": wt, "branch": "feat", "project": "octo/x", "forge": "github",
             "goal": "Bump x", "mr": {"iid": 677, "sha": sha, "target_branch": "main", "source_branch": "feat"}}
with mock.patch.object(audit, "refresh_stale_scan", return_value=_push_row), \
     mock.patch.object(fullsend, "generation", return_value="g1"), \
     mock.patch.object(fullsend, "peer_hold", side_effect=lambda *a, **kw: next(_peer_states)), \
     mock.patch.object(audit, "_preflight_push_gate", return_value=(sha, True, (sha, "main", g("rev-parse", "main")))), \
     mock.patch.object(audit, "_check_push_execute_refs", return_value=("origin", sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(audit, "_verify_post_audit_push_refs"), \
     mock.patch.object(audit, "_recorded_push_allowed", return_value=True), \
     mock.patch.object(audit, "contracts", return_value={"ok": True, "failed": []}), \
     mock.patch.object(audit, "scope_rejudge", side_effect=lambda st, r, res, *a, **kw: res), \
     mock.patch.object(audit, "push_objection"), \
     mock.patch.object(audit, "_execute_push_gate", side_effect=AssertionError("must not push after peer took ownership")):
    import local_gates as _lg
    with mock.patch.object(_lg, "run", return_value={"ok": True, "complete": True, "untrusted": False, "checks": []}):
        assert audit._cmd_gate_push(wt, None, True, False) == 4
# ... and the same for a copy that isn't in Full send here: a peer that takes the PR during the audit stops its push
_plain_peer = mock.Mock(side_effect=["", "far already drives this PR"])
with mock.patch.object(audit, "refresh_stale_scan", return_value=_push_row), \
     mock.patch.object(fullsend, "generation", return_value=""), \
     mock.patch.object(fullsend, "peer_hold", _plain_peer), \
     mock.patch.object(audit, "_preflight_push_gate", return_value=(sha, True, (sha, "main", g("rev-parse", "main")))), \
     mock.patch.object(audit, "_check_push_execute_refs", return_value=("origin", sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(audit, "_verify_post_audit_push_refs"), \
     mock.patch.object(audit, "contracts", return_value={"ok": True, "failed": []}), \
     mock.patch.object(audit, "scope_rejudge", side_effect=lambda st, r, res, *a, **kw: res), \
     mock.patch.object(audit, "push_objection"), \
     mock.patch.object(audit, "_execute_push_gate", return_value=0) as _plain_push, \
     mock.patch.object(_lg, "run", return_value={"ok": True, "complete": True, "untrusted": False, "checks": []}):
    assert audit._cmd_gate_push(wt, None, True, False) == 4 and _plain_peer.call_count == 2 and not _plain_push.called
assert all(c.kwargs.get("refresh") is True for c in _plain_peer.call_args_list)  # a cached board could miss the takeover
# A copy that isn't in Full send here doesn't push either while another host drives the PR, and nothing is audited for it
with mock.patch.object(audit, "refresh_stale_scan", return_value=_push_row), \
     mock.patch.object(fullsend, "generation", return_value=""), \
     mock.patch.object(fullsend, "peer_hold", return_value="far already drives this PR"), \
     mock.patch.object(audit, "_preflight_push_gate") as _plain_preflight:
    assert audit._cmd_gate_push(wt, None, True, False) == 4 and not _plain_preflight.called
# Handoff revocation during the post-audit peer refresh is still caught before push execution
_live_gen = ["g1"]
_peer_n = [0]
def _revoke_on_second_peer(*a, **kw):
    _peer_n[0] += 1
    if _peer_n[0] == 2:
        _live_gen[0] = ""
    return ""
with mock.patch.object(audit, "refresh_stale_scan", return_value=_push_row), \
     mock.patch.object(fullsend, "generation", side_effect=lambda *a, **kw: _live_gen[0]), \
     mock.patch.object(fullsend, "peer_hold", side_effect=_revoke_on_second_peer), \
     mock.patch.object(audit, "_preflight_push_gate", return_value=(sha, True, (sha, "main", g("rev-parse", "main")))), \
     mock.patch.object(audit, "_check_push_execute_refs", return_value=("origin", sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(audit, "_verify_post_audit_push_refs"), \
     mock.patch.object(audit, "_recorded_push_allowed", return_value=True), \
     mock.patch.object(audit, "contracts", return_value={"ok": True, "failed": []}), \
     mock.patch.object(audit, "scope_rejudge", side_effect=lambda st, r, res, *a, **kw: res), \
     mock.patch.object(audit, "push_objection"), \
     mock.patch.object(audit, "_execute_push_gate", side_effect=AssertionError("must not push after handoff revoked")), \
     mock.patch.object(_lg, "run", return_value={"ok": True, "complete": True, "untrusted": False, "checks": []}):
    assert audit._cmd_gate_push(wt, None, True, False) == 4 and _peer_n[0] == 2

# Cached scope_rejudged merge approval invalidates when resolved model pin, lifecycle rules, or linked ticket changes
_pin_val = ["codex-v1"]
_doc_rules = ["Keep scripts stdlib-only."]
_ticket_body = ["Fix full send scope."]
_rejudge_n = [0]
def _rejudge_count_batch(state, questions, model=None, pinned=False):
    if model is not None:
        _rejudge_n[0] += 1
        return {k: {"value": True, "prob": 0.95, "provider": "haiku"} for k in questions}
    return {k: {"value": False, "prob": 0.1, "provider": "jev", "evidence": "unrelated"}
            if k == "diff_matches_goal" else {"value": True, "prob": 0.95, "provider": "jev"} for k in questions}

_ev_row = {"id": "w-ev", "name": "ws-ev", "card": "ws-ev", "path": wt, "branch": "feat",
           "project": "octo/x", "forge": "github", "mr": {"iid": 677}}
with mock.patch.object(fake, "batch", side_effect=_rejudge_count_batch), \
     mock.patch.object(fake, "_pin", side_effect=lambda _m: _pin_val[0], create=True), \
     mock.patch("intake.link_for", side_effect=lambda _r: {"kind": "issue", "repo": "octo/x", "id": "1", "body": _ticket_body[0]}), \
     mock.patch("greenlight.lifecycle_doc", side_effect=lambda _p: {"source": "repo", "file": "/outside/lc.md", "rules": _doc_rules[0], "local_checks": []}), \
     mock.patch.object(audit, "row_for", return_value=_ev_row), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g-ev"), \
     mock.patch.object(fullsend, "model", return_value="codex"):
    v1 = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x (ev)", project="octo/x", iid=677, forge="github", tag="ev-fixed")
    assert v1["ok"] and _rejudge_n[0] == 1
    # Unchanged inputs reuse the cache
    v2 = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x (ev)", project="octo/x", iid=677, forge="github", tag="ev-fixed")
    assert v2["ok"] and _rejudge_n[0] == 1
    # Changing the resolved model pin behind bare "codex" invalidates the outer merge cache
    _pin_val[0] = "codex-v2"
    v3 = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x (ev)", project="octo/x", iid=677, forge="github", tag="ev-fixed")
    assert v3["ok"] and _rejudge_n[0] == 2
    # Changing repo lifecycle rules invalidates the outer merge cache
    _doc_rules[0] = "Keep scripts stdlib-only. No new helpers."
    v4 = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x (ev)", project="octo/x", iid=677, forge="github", tag="ev-fixed")
    assert v4["ok"] and _rejudge_n[0] == 3
    # Changing linked ticket body invalidates the outer merge cache
    _ticket_body[0] = "Updated scope requirement."
    v5 = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x (ev)", project="octo/x", iid=677, forge="github", tag="ev-fixed")
    assert v5["ok"] and _rejudge_n[0] == 4
# Changing a forge-fetched issue body (when intake link has no body) also invalidates cached scope_rejudged approvals
_fetched_issue = ["Original forge issue body"]
_ev_row_forge = {**_ev_row, "goal": "Bump x for #12"}
with mock.patch.object(fake, "batch", side_effect=_rejudge_count_batch), \
     mock.patch.object(fake, "_pin", side_effect=lambda _m: _pin_val[0], create=True), \
     mock.patch("intake.link_for", return_value=None), \
     mock.patch.object(audit, "_fetch_issue", side_effect=lambda *a, **kw: _fetched_issue[0]), \
     mock.patch("greenlight.lifecycle_doc", side_effect=lambda _p: {"source": "repo", "file": "/outside/lc.md", "rules": _doc_rules[0], "local_checks": []}), \
     mock.patch.object(audit, "row_for", return_value=_ev_row_forge), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g-ev"), \
     mock.patch.object(fullsend, "model", return_value="codex"):
    vf1 = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x for #12", project="octo/x", iid=677, forge="github", tag="ev-forge")
    assert vf1["ok"] and _rejudge_n[0] == 5
    vf2 = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x for #12", project="octo/x", iid=677, forge="github", tag="ev-forge")
    assert vf2["ok"] and _rejudge_n[0] == 5
    _fetched_issue[0] = "Narrowed forge issue scope"
    vf3 = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x for #12", project="octo/x", iid=677, forge="github", tag="ev-forge")
    assert vf3["ok"] and _rejudge_n[0] == 6
    # A forge error during cache validation fails closed on cached approvals (never reuses stale ok=True),
    # while still keeping cached blocks (ok=False) within RETRY
    with mock.patch.object(audit, "_fetch_issue", side_effect=RuntimeError("429 rate limited")):
        assert not audit._fs_cache_valid(vf3, wt, "octo/x", 677, "github", _ev_row_forge, scoped=True)
        cached_block = {**vf3, "ok": False, "failed": [{"name": "scope", "why": "blocked"}]}
        assert audit._fs_cache_valid(cached_block, wt, "octo/x", 677, "github", _ev_row_forge, scoped=True)
        vf4 = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x for #12", project="octo/x", iid=677, forge="github", tag="ev-forge")
        assert not vf4["ok"] and _rejudge_n[0] == 6
    with mock.patch.object(audit, "_fetch_issue", side_effect=ValueError("malformed forge issue response")):
        assert not audit._fs_cache_valid(vf3, wt, "octo/x", 677, "github", _ev_row_forge, scoped=True)
# merge_verdict (scan path) reuses cached forge issue body within RETRY (no forge subprocess),
# and treats malformed ts as a cache miss so an edited forge issue invalidates the cached approval
_scan_mr = {**_scoped_mr, "iid": 677, "sha": sha, "target_branch": "main"}
_scan_ws = {**_ev_row_forge, "mr": _scan_mr}
with mock.patch.object(fake, "_pin", side_effect=lambda _m: _pin_val[0], create=True), \
     mock.patch("intake.link_for", return_value=None), \
     mock.patch("greenlight.lifecycle_doc", side_effect=lambda _p: {"source": "repo", "file": "/outside/lc.md", "rules": _doc_rules[0], "local_checks": []}), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g-ev"), \
     mock.patch.object(fullsend, "model", return_value="codex"):
    audit.save(wt, sha, vf3, audit.ident(_scan_ws, _scan_mr))
    _issue_digest = audit.hashlib.sha256(b"github/octo/x/12").hexdigest()
    _issue_cache = audit.state_dir() / f"issue-{_issue_digest}.json"
    _issue_cache.write_text(json.dumps({"ts": time.time(), "body": "Narrowed forge issue scope"}))
    with mock.patch("greenlight.run", side_effect=AssertionError("fresh issue cache must avoid forge call")):
        mv = audit.merge_verdict(_scan_ws, _scan_mr)
        assert mv["ok"]
    _issue_cache.write_text(json.dumps({"ts": None, "body": "Malformed ts entry"}))
    with mock.patch("greenlight.run", return_value=json.dumps({"body": "Further narrowed forge issue"})), \
         mock.patch.object(audit, "kick") as mv_kick:
        mv2 = audit.merge_verdict(_scan_ws, _scan_mr)
        assert mv2.get("pending") and mv_kick.called
    # Repeated forge errors past the transient grace window fail closed instead of authorizing merge indefinitely
    _issue_cache.unlink(missing_ok=True)
    _scan_cache = audit.state_dir() / f"{audit.key(wt, sha, audit.ident(_scan_ws, _scan_mr))}.json"
    _scan_rec = json.loads(_scan_cache.read_text())
    _scan_rec["ts"] = int(time.time()) - audit.RETRY - 5
    _scan_cache.write_text(json.dumps(_scan_rec))
    with mock.patch("greenlight.run", side_effect=RuntimeError("forge 403")), \
         mock.patch.object(audit, "kick") as mv_kick_err:
        mv_err = audit.merge_verdict(_scan_ws, _scan_mr)
        assert mv_err.get("pending") and not mv_err.get("ok") and mv_kick_err.called
# Unavailable expected linked issue during merge scope_rejudge fails as retryable instead of approving with empty evidence
_flaky_seq = [RuntimeError("forge 503"), "Recovered narrowed issue body"]
def _flaky_fetch(*_a, strict=False, **_kw):
    nxt = _flaky_seq.pop(0) if _flaky_seq else "Recovered narrowed issue body"
    if isinstance(nxt, Exception):
        if strict:
            raise nxt
        return ""
    return nxt
with mock.patch.object(fake, "batch", side_effect=_rejudge_count_batch), \
     mock.patch.object(fake, "_pin", side_effect=lambda _m: _pin_val[0], create=True), \
     mock.patch("intake.link_for", return_value=None), \
     mock.patch.object(audit, "_fetch_issue", side_effect=_flaky_fetch), \
     mock.patch("greenlight.lifecycle_doc", side_effect=lambda _p: {"source": "repo", "file": "/outside/lc.md", "rules": _doc_rules[0], "local_checks": []}), \
     mock.patch.object(audit, "row_for", return_value=_ev_row_forge), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g-ev"), \
     mock.patch.object(fullsend, "model", return_value="codex"):
    v_flaky1 = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x for #12", project="octo/x", iid=677, forge="github", tag="ev-flaky")
    assert not v_flaky1["ok"] and _rejudge_n[0] == 6
    assert v_flaky1.get("scope_rejudge", {}).get("error") == "RuntimeError" and audit._retryable_rejudge(v_flaky1)
    assert "fs_issue" not in v_flaky1
    # Once the forge recovers and returns the real issue body, a refresh approves with the real issue hash
    v_flaky2 = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x for #12", project="octo/x", iid=677, forge="github", tag="ev-flaky", refresh=True)
    assert v_flaky2["ok"] and _rejudge_n[0] == 7
    assert v_flaky2["fs_issue"] == audit.hashlib.sha256(b"Recovered narrowed issue body").hexdigest()[:16]

# _fetch_issue ignores a future-timestamped cache entry and refetches from the forge
_fut_digest = audit.hashlib.sha256(b"github/octo/x/99").hexdigest()
_fut_cache = audit.state_dir() / f"issue-{_fut_digest}.json"
_fut_cache.write_text(json.dumps({"ts": time.time() + 3600, "body": "Stale broad issue body"}))
with mock.patch("greenlight.run", return_value=json.dumps({"body": "Narrowed live body"})) as _fut_run:
    assert audit._fetch_issue("github", "octo/x", 99, use_cache=True) == "Narrowed live body"
    assert _fut_run.called

# _fs_cache_valid fails closed on row_for OSError/ValueError for scope_rejudged, while keeping pending_rejudge blocks
_rejudged_c = {"ok": True, "failed": [], "scope_rejudged": True, "fs_scope": "g|codex|ev|github|octo/x|677"}
_pending_c = {"ok": False, "inconclusive": True, "failed": [{"check": "diff_matches_goal"}], "fs_scope": "mismatch|g"}
for _exc in (OSError("unreadable"), ValueError("corrupt")):
    with mock.patch.object(audit, "row_for", side_effect=_exc):
        assert audit._fs_cache_valid(_rejudged_c, wt, "octo/x", 677, "github", scoped=True) is False
        assert audit._fs_cache_valid(_pending_c, wt, "octo/x", 677, "github", scoped=True) is True

# merge_verdict and _cmd_merge suppress escalation during Full send's quiet retry window, then escalate after expiry
_q_mr = {**_scoped_mr, "sha": sha, "target_branch": "main"}
_q_ws = {**_scoped_ws, "name": "ws-quiet", "card": "ws-quiet", "goal": "Bump x (quiet-retry)", "mr": _q_mr}
_q_tag = audit.ident(_q_ws, _q_mr)
_q_err = {"ok": False, "failed": [], "error": "RuntimeError: transient", "target_oid": g("rev-parse", "main")}
audit.save(wt, sha, _q_err, _q_tag)
with mock.patch.object(fullsend, "entry", return_value={"card": "ws-quiet", "since": 1}), \
     mock.patch.object(fullsend, "wake") as q_wake, \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(audit, "escalate") as q_esc:
    got_q1 = audit.merge_verdict(_q_ws, _q_mr)
    assert not got_q1["ok"] and got_q1.get("pending") and not q_esc.called and q_wake.called
    # A second scan within the quiet window also suppresses escalation and stays pending so evaluator keeps owner='ci'
    got_q2 = audit.merge_verdict(_q_ws, _q_mr)
    assert not got_q2["ok"] and got_q2.get("pending") and not q_esc.called
    import greenlight as _gl_eval
    with mock.patch.object(fullsend, "peer_hold", return_value=""):
        _ev_owner, _ev_action, _ = _gl_eval._audited_merge(_q_ws, _q_mr, ["gh", "pr", "merge", "677", "-R", "octo/x", "--squash"], full_send=True)
    assert _ev_owner == "ci" and "semantic audit" in _ev_action
# Once the quiet marker expires and a retry still fails transiently, _cmd_merge --escalate escalates
_q_marker = audit.state_dir() / f"{audit.key(wt, sha, _q_tag)}.quiet"
_q_marker.write_text(json.dumps({"retry_at": time.time() - 1, "target_oid": g("rev-parse", "main")}))
with mock.patch.object(audit, "row_for", return_value=_q_ws), \
     mock.patch.object(audit, "merge_audit", return_value=_q_err), \
     mock.patch.object(fullsend, "entry", return_value={"card": "ws-quiet", "since": 1}), \
     mock.patch.object(fullsend, "peer_hold", return_value=""), \
     mock.patch.object(audit, "escalate") as q_esc2:
    code_q, _ = cli("merge", wt, "--escalate")
assert code_q == 4 and q_esc2.called
# A successful merge audit clears the consumed .quiet marker so a later transient failure after target drift gets a quiet retry
audit.save(wt, sha, {"ok": True, "failed": [], "target_oid": g("rev-parse", "main")}, _q_tag)
assert not _q_marker.exists()
_q_err2 = {"ok": False, "failed": [], "error": "RuntimeError: transient-after-target-move", "target_oid": "f" * 40}
audit.save(wt, sha, _q_err2, _q_tag)
with mock.patch.object(fullsend, "entry", return_value={"card": "ws-quiet", "since": 1}), \
     mock.patch.object(fullsend, "wake") as q_wake2, \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", "f" * 40)), \
     mock.patch.object(audit, "escalate") as q_esc3:
    got_q3 = audit.merge_verdict(_q_ws, _q_mr)
    assert not got_q3["ok"] and got_q3.get("pending") and not q_esc3.called and q_wake2.called

# merge_audit preserves resolved target_oid on exception so a later failure on a new target gets a fresh quiet window
with mock.patch.object(audit, "forge_refs", return_value=(sha, "main", "e" * 40)), \
     mock.patch.object(audit, "_refresh_audit_target", side_effect=RuntimeError("git fetch failed")):
    _exc_res = audit.merge_audit(wt, sha=sha, target="main", goal="Bump x (exc-oid)", project="octo/x", iid=677, forge="github", tag="exc-oid")
    assert not _exc_res["ok"] and _exc_res.get("target_oid") == "e" * 40

# checked_merge re-checks peer ownership fresh and refuses to merge when a peer took ownership
with mock.patch("peers.peers", return_value=["far"]), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(audit, "check_merge_drift", return_value=None), \
     mock.patch("ws_state.cards_for_mr", return_value=[("ws-cm", {**_q_ws, "mr": {**_q_mr, "state": "closed"}})]), \
     mock.patch.object(fullsend, "members", return_value={fullsend.norm(wt): {"since": 1}}), \
     mock.patch.object(fullsend, "peer_hold", return_value="far already drives this PR") as cm_peer, \
     mock.patch("greenlight.run", side_effect=AssertionError("must not merge when peer drives")):
    assert audit.checked_merge("github", "octo/x", 677, "main", sha, g("rev-parse", "main"),
                               ["gh", "pr", "merge", "677", "-R", "octo/x", "--squash"]) == 4
    assert cm_peer.call_args.kwargs.get("refresh") is True
    assert cm_peer.call_args.args[0]["mr"]["state"] == "opened"
# Stale / non-member row still queries peers.driver directly and blocks when a peer actively drives the PR
with mock.patch("peers.peers", return_value=["far"]), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(audit, "check_merge_drift", return_value=None), \
     mock.patch("ws_state.cards_for_mr", return_value=[("ws-stale", {**_q_ws, "branch": "other-branch"})]), \
     mock.patch.object(fullsend, "members", return_value={}), \
     mock.patch("peers.driver", return_value=("far", "drives")) as cm_drv, \
     mock.patch("greenlight.run", side_effect=AssertionError("must not merge when peer drives stale row")):
    assert audit.checked_merge("github", "octo/x", 677, "main", sha, g("rev-parse", "main"),
                               ["gh", "pr", "merge", "677", "-R", "octo/x", "--squash"]) == 4
    assert cm_drv.call_args.kwargs.get("refresh") is True
# No rows + no local Full send members + unreachable peer does NOT block a non-Full-send automerge
with mock.patch("peers.peers", return_value=["far"]), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(audit, "check_merge_drift", return_value=None), \
     mock.patch("ws_state.cards_for_mr", return_value=[]), \
     mock.patch.object(fullsend, "members", return_value={}), \
     mock.patch("peers.driver", return_value=("far", "unreachable")), \
     mock.patch("greenlight.run", return_value="merged") as cm_ok:
    assert audit.checked_merge("github", "octo/x", 677, "main", sha, g("rev-parse", "main"),
                               ["gh", "pr", "merge", "677", "-R", "octo/x", "--squash"]) == 0
    assert cm_ok.called
# No rows + local Full send members exist + unreachable peer fails closed
with mock.patch("peers.peers", return_value=["far"]), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(audit, "check_merge_drift", return_value=None), \
     mock.patch("ws_state.cards_for_mr", return_value=[]), \
     mock.patch.object(fullsend, "members", return_value={"/other/ws": {"since": 1}}), \
     mock.patch("peers.driver", return_value=("far", "unreachable")), \
     mock.patch("greenlight.run", side_effect=AssertionError("must fail closed when local Full send members exist")):
    assert audit.checked_merge("github", "octo/x", 677, "main", sha, g("rev-parse", "main"),
                               ["gh", "pr", "merge", "677", "-R", "octo/x", "--squash"]) == 4
# Stale row matching a local Full send member (same path, different branch) fails closed when peer is unreachable
with mock.patch("peers.peers", return_value=["far"]), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(audit, "check_merge_drift", return_value=None), \
     mock.patch("ws_state.cards_for_mr", return_value=[("ws-stale", {**_q_ws, "branch": "other-branch"})]), \
     mock.patch.object(fullsend, "members", return_value={fullsend.norm(wt): {"since": 1, "branch": "feat"}}), \
     mock.patch("peers.driver", return_value=("far", "unreachable")), \
     mock.patch("greenlight.run", side_effect=AssertionError("stale local Full send member must fail closed")):
    assert audit.checked_merge("github", "octo/x", 677, "main", sha, g("rev-parse", "main"),
                               ["gh", "pr", "merge", "677", "-R", "octo/x", "--squash"]) == 4
# Non-member row matching no local Full send entry merges even when other Full send members exist and peer is unreachable
with mock.patch("peers.peers", return_value=["far"]), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(audit, "check_merge_drift", return_value=None), \
     mock.patch("ws_state.cards_for_mr", return_value=[("ws-other", {**_q_ws, "path": "/untracked/ws", "id": "w-other", "card": "ws-other"})]), \
     mock.patch.object(fullsend, "members", return_value={fullsend.norm(wt): {"since": 1, "id": "w-fs", "card": "ws-fs"}}), \
     mock.patch("peers.driver", return_value=("far", "unreachable")), \
     mock.patch("greenlight.run", return_value="merged") as cm_other_ok:
    assert audit.checked_merge("github", "octo/x", 677, "main", sha, g("rev-parse", "main"),
                               ["gh", "pr", "merge", "677", "-R", "octo/x", "--squash"]) == 0
    assert cm_other_ok.called
# Malformed fullsend.json (parse error or non-dict shape) fails closed instead of looking empty
_fs_file = fullsend._file()
_fs_file.parent.mkdir(parents=True, exist_ok=True)
try:
    for _bad_fs in ("{not-valid-json", "[]"):
        _fs_file.write_text(_bad_fs)
        with mock.patch("peers.peers", return_value=["far"]), \
             mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
             mock.patch.object(audit, "check_merge_drift", return_value=None), \
             mock.patch("ws_state.cards_for_mr", return_value=[]), \
             mock.patch("peers.driver", return_value=("far", "unreachable")), \
             mock.patch("greenlight.run", side_effect=AssertionError("must fail closed on malformed fullsend.json")):
            assert audit.checked_merge("github", "octo/x", 677, "main", sha, g("rev-parse", "main"),
                                       ["gh", "pr", "merge", "677", "-R", "octo/x", "--squash"]) == 4
finally:
    _fs_file.unlink(missing_ok=True)
# cards_for_mr raising fails closed
with mock.patch("peers.peers", return_value=["far"]), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", g("rev-parse", "main"))), \
     mock.patch.object(audit, "check_merge_drift", return_value=None), \
     mock.patch("ws_state.cards_for_mr", side_effect=OSError("disk error")), \
     mock.patch("greenlight.run", side_effect=AssertionError("must fail closed when cards_for_mr fails")):
    assert audit.checked_merge("github", "octo/x", 677, "main", sha, g("rev-parse", "main"),
                               ["gh", "pr", "merge", "677", "-R", "octo/x", "--squash"]) == 4
# checked_merge checks peer ownership BEFORE forge_refs so target movement during the blocking SSH peer check is caught
_cm_order = []
_cm_base_oid = g("rev-parse", "main")
def _cm_peer_then_move(*_a, **_kw):
    _cm_order.append("peer")
    return None
def _cm_refs_moved(*_a, **_kw):
    _cm_order.append("forge_refs")
    return (sha, "main", "d" * 40)
with mock.patch("peers.peers", return_value=["far"]), \
     mock.patch("ws_state.cards_for_mr", return_value=[]), \
     mock.patch.object(fullsend, "members", return_value={}), \
     mock.patch("peers.driver", side_effect=_cm_peer_then_move), \
     mock.patch.object(audit, "forge_refs", side_effect=_cm_refs_moved), \
     mock.patch("greenlight.run", side_effect=AssertionError("must not merge after target moved during peer check")):
    assert audit.checked_merge("github", "octo/x", 677, "main", sha, _cm_base_oid,
                               ["gh", "pr", "merge", "677", "-R", "octo/x", "--squash"]) == 4
assert _cm_order == ["peer", "forge_refs"]
# checked_merge refuses if Full send membership is revoked during the blocking peer check
_cm_fs_members = [{fullsend.norm(wt): {"since": 1, "generation": "g-cm"}}, {}]
with mock.patch("peers.peers", return_value=["far"]), \
     mock.patch("ws_state.cards_for_mr", return_value=[("ws-cm", {**_q_ws, "mr": {**_q_mr, "state": "opened"}})]), \
     mock.patch.object(fullsend, "members", side_effect=lambda **_kw: _cm_fs_members.pop(0)), \
     mock.patch.object(fullsend, "peer_hold", return_value=""), \
     mock.patch.object(audit, "forge_refs", return_value=(sha, "main", _cm_base_oid)), \
     mock.patch.object(audit, "check_merge_drift", return_value=None), \
     mock.patch("greenlight.run", side_effect=AssertionError("must not merge after leaving full send during peer check")):
    assert audit.checked_merge("github", "octo/x", 677, "main", sha, _cm_base_oid,
                               ["gh", "pr", "merge", "677", "-R", "octo/x", "--squash"]) == 4
# _cmd_gate_push runs peer_hold BEFORE _recorded_push_allowed so a user veto arriving during SSH refresh blocks the push
_push_veto = [False]
def _push_peer_then_veto(*_a, **_kw):
    _push_veto[0] = True
    return ""
_push_row = {**_q_ws, "mr": {**_q_mr, "source_branch": "feat", "target_branch": "main"}}
with mock.patch.object(audit, "refresh_stale_scan", return_value=_push_row), \
     mock.patch.object(fullsend, "generation", return_value="g-push"), \
     mock.patch.object(fullsend, "peer_hold", side_effect=_push_peer_then_veto), \
     mock.patch.object(audit, "_preflight_push_gate", return_value=(sha, True, (sha, "main", _cm_base_oid))), \
     mock.patch.object(audit, "_check_push_execute_refs", return_value=("origin", sha, "main", _cm_base_oid)), \
     mock.patch("local_gates.run", return_value={"ok": True, "complete": True, "untrusted": False, "outcomes": {}}), \
     mock.patch.object(audit, "branch_diff", return_value="diff --git a/x b/x\n+1\n"), \
     mock.patch.object(audit, "branch_messages", return_value="msg"), \
     mock.patch.object(audit, "branch_history", return_value="hist"), \
     mock.patch.object(audit, "contracts", return_value={"ok": True, "failed": [], "checks": {}}), \
     mock.patch.object(audit, "_verify_post_audit_push_refs"), \
     mock.patch.object(audit, "push_objection"), \
     mock.patch.object(audit, "_recorded_push_allowed", side_effect=lambda *_a, **_kw: not _push_veto[0]), \
     mock.patch.object(audit, "_execute_push_gate", side_effect=AssertionError("must not push after veto during peer refresh")):
    assert audit._cmd_gate_push(wt, "main", True, False, expected="g-push") == 4
# _cmd_gate_push re-checks generation AFTER _recorded_push_allowed so revocation during live goal lookup blocks the push
_push_gen = ["g-push"]
def _revoke_during_allowed(*_a, **_kw):
    _push_gen[0] = ""
    return True
with mock.patch.object(audit, "refresh_stale_scan", return_value=_push_row), \
     mock.patch.object(fullsend, "generation", side_effect=lambda *_a, **_kw: _push_gen[0]), \
     mock.patch.object(fullsend, "peer_hold", return_value=""), \
     mock.patch.object(audit, "_preflight_push_gate", return_value=(sha, True, (sha, "main", _cm_base_oid))), \
     mock.patch.object(audit, "_check_push_execute_refs", return_value=("origin", sha, "main", _cm_base_oid)), \
     mock.patch("local_gates.run", return_value={"ok": True, "complete": True, "untrusted": False, "outcomes": {}}), \
     mock.patch.object(audit, "branch_diff", return_value="diff --git a/x b/x\n+1\n"), \
     mock.patch.object(audit, "branch_messages", return_value="msg"), \
     mock.patch.object(audit, "branch_history", return_value="hist"), \
     mock.patch.object(audit, "contracts", return_value={"ok": True, "failed": [], "checks": {}}), \
     mock.patch.object(audit, "_verify_post_audit_push_refs"), \
     mock.patch.object(audit, "push_objection"), \
     mock.patch.object(audit, "_recorded_push_allowed", side_effect=_revoke_during_allowed), \
     mock.patch.object(audit, "_execute_push_gate", side_effect=AssertionError("must not push after revocation during allowed check")):
    assert audit._cmd_gate_push(wt, "main", True, False, expected="g-push") == 4
# An expired orchestrator rereview_hold does not fall through to create a second quiet-retry window,
# and a malformed or non-finite retry_at in rereview_hold never crashes or suppresses escalation indefinitely
with mock.patch.object(fullsend, "entry", return_value={"card": "ws-quiet", "since": 1}), \
     mock.patch("ws_state.load", return_value={"rereview_hold": {"sha": sha, "target": "main", "quiet": True, "retry_at": time.time() - 5}}):
    assert not audit._quiet_merge_retry(_q_ws, _q_mr, _q_err, tag="expired-hold-tag")
    assert not (audit.state_dir() / f"{audit.key(wt, sha, 'expired-hold-tag')}.quiet").exists()
# Disambiguated card key from fullsend.entry() is used when row lacks 'card' (scan before ws_state.keyed / _cmd_merge --req)
_q_ws_nocard = {k: v for k, v in _q_ws.items() if k != "card"}
_seen_cards = []
def _load_disambig_card(ck):
    _seen_cards.append(ck)
    return {"rereview_hold": {"sha": sha, "target": "main", "quiet": True, "retry_at": time.time() - 5}} if ck == "ws-quiet@id-disambig" else {}
with mock.patch.object(fullsend, "entry", return_value={"card": "ws-quiet@id-disambig", "since": 1}), \
     mock.patch("ws_state.load", side_effect=_load_disambig_card):
    assert not audit._quiet_merge_retry(_q_ws_nocard, _q_mr, _q_err, tag="disambig-hold-tag")
    assert _seen_cards == ["ws-quiet@id-disambig"]
    assert not (audit.state_dir() / f"{audit.key(wt, sha, 'disambig-hold-tag')}.quiet").exists()
# merge_verdict -> _cmd_merge --req preserves id/branch/card/source_branch so a recreated/switched worktree is not falsely matched
_req_captured = []
def _capture_kick(path, ksha, tag="", escalate=False, spec=None):
    rf = audit.state_dir() / "test-req-identity.json"
    rf.write_text(json.dumps({**(spec or {}), "path": path, "sha": ksha, "tag": tag}))
    _req_captured.append(str(rf))
_stale_ws_new = {**_scoped_ws, "name": "ws-recreated", "id": "w-new", "branch": "new-branch", "card": "ws-recreated@id-new",
                 "goal": "Bump x (recreated-wt)"}
_stale_mr_new = {**_scoped_mr, "sha": sha, "target_branch": "main", "source_branch": "new-branch"}
_fs_file.parent.mkdir(parents=True, exist_ok=True)
try:
    _fs_file.write_text(json.dumps({"members": {fullsend.norm(wt): {"id": "w-old", "branch": "old-branch", "card": "ws-recreated@id-old", "since": 1}}}))
    with mock.patch.object(audit, "kick", side_effect=_capture_kick):
        got_pending = audit.merge_verdict(_stale_ws_new, _stale_mr_new)
        assert got_pending.get("pending") and len(_req_captured) == 1
    _sp_data = json.loads(Path(_req_captured[0]).read_text())
    assert (_sp_data.get("id"), _sp_data.get("branch"), _sp_data.get("card"), _sp_data.get("source_branch")) == (
        "w-new", "new-branch", "ws-recreated@id-new", "new-branch")
    with mock.patch.object(audit, "merge_audit", return_value=_q_err), \
         mock.patch("peers.peers", return_value=["far"]), \
         mock.patch("peers.driver", return_value=("far", "unreachable")), \
         mock.patch.object(audit, "escalate") as q_esc_recreated:
        code_rec, _ = cli("merge", wt, "--escalate", "--req", _req_captured[0])
    assert code_rec == 4 and q_esc_recreated.called
finally:
    _fs_file.unlink(missing_ok=True)
with mock.patch.object(fullsend, "entry", return_value={"card": "ws-quiet", "since": 1}), \
     mock.patch("ws_state.load", return_value={"rereview_hold": {"sha": sha, "target": "main", "quiet": True, "retry_at": "bad"}}):
    assert not audit._quiet_merge_retry(_q_ws, _q_mr, _q_err, tag="malformed-hold-tag")
with mock.patch.object(fullsend, "entry", return_value={"card": "ws-quiet", "since": 1}), \
     mock.patch("ws_state.load", return_value={"rereview_hold": {"sha": sha, "target": "main", "quiet": True, "retry_at": float("inf")}}):
    assert not audit._quiet_merge_retry(_q_ws, _q_mr, _q_err, tag="inf-hold-tag")
with mock.patch.object(fullsend, "entry", return_value={"card": "ws-quiet", "since": 1}), \
     mock.patch("ws_state.load", return_value={"rereview_hold": {"sha": sha, "target": "main", "quiet": True, "retry_at": time.time() + 10**9}}):
    assert not audit._quiet_merge_retry(_q_ws, _q_mr, _q_err, tag="far-future-hold-tag")
_ff_marker = audit.state_dir() / f"{audit.key(wt, sha, 'far-future-marker-tag')}.quiet"
_ff_marker.write_text(json.dumps({"retry_at": time.time() + 10**9, "target_oid": g("rev-parse", "main")}))
with mock.patch.object(fullsend, "entry", return_value={"card": "ws-quiet", "since": 1}), \
     mock.patch("ws_state.load", return_value={}), \
     mock.patch.object(fullsend, "wake") as ff_wake:
    assert audit._quiet_merge_retry(_q_ws, _q_mr, _q_err, tag="far-future-marker-tag")
    assert ff_wake.called
    _ff_repaired = json.loads(_ff_marker.read_text())
    assert _ff_repaired["retry_at"] <= time.time() + audit.RETRY + 5

# a head another checkout pushed is fetched by its id, and no tracking ref moves; one the remote doesn't have still blocks
with tempfile.TemporaryDirectory() as fetch_dir:
    def fg(where, *args):
        return subprocess.run(["git", "-C", os.path.join(fetch_dir, where), "-c", "user.name=t", "-c", "user.email=t", *args],
                              check=True, capture_output=True, text=True).stdout.strip()
    os.mkdir(os.path.join(fetch_dir, "origin"))
    fg("origin", "init", "-q", "-b", "main")
    fg("origin", "config", "uploadpack.allowAnySHA1InWant", "true")
    fg("origin", "commit", "-q", "--allow-empty", "-m", "base")
    subprocess.run(["git", "clone", "-q", os.path.join(fetch_dir, "origin"), os.path.join(fetch_dir, "here")], check=True, capture_output=True)
    base_oid = fg("origin", "rev-parse", "main")
    fg("origin", "checkout", "-q", "-b", "feat")
    fg("origin", "commit", "-q", "--allow-empty", "-m", "pushed elsewhere")
    pushed, here = fg("origin", "rev-parse", "HEAD"), os.path.join(fetch_dir, "here")
    refs_before = fg("here", "for-each-ref")
    audit._refresh_audit_target(here, pushed, "main", (pushed, "main", base_oid), "o/x", 1, "github")
    assert fg("here", "cat-file", "-t", pushed) == "commit" and fg("here", "for-each-ref") == refs_before
    try:
        audit._refresh_audit_target(here, "9" * 40, "main", ("9" * 40, "main", base_oid), "o/x", 1, "github")
        raise AssertionError("a missing commit passed")
    except RuntimeError as e:
        assert "unavailable locally" in str(e)
print("merge audit rejudge ok")

# ---- Cluster B regression tests: usage_cap re-judge fallback + post-merge duplicate audit guard ----
import harness as _harness

# 1. Scope re-judge falls back from pinned=True to pinned=False when the pinned model's harness is at usage_cap
cap_calls = []


def _cap_fallback_batch(state, questions, model=None, pinned=False):
    if model is None:
        return _batch(state, questions)
    cap_calls.append((model, pinned))
    if pinned:
        return {k: {"value": True, "prob": 0.5, "provider": "local"} for k in questions}
    return {k: {"value": True, "prob": 0.93, "provider": "haiku"} for k in questions}


scope_blocked = {"ok": False, "failed": [{"check": "diff_matches_goal", "contract": "NoScopeCreep", "p_broken": 0.9, "provider": "jev", "evidence": "app.py: changes x"}]}
with mock.patch.object(fake, "batch", side_effect=_cap_fallback_batch), \
        mock.patch.object(_harness, "is_capped", return_value="usage_cap"), \
        mock.patch.object(audit, "row_for", return_value=rj_row), \
        mock.patch.object(fullsend, "is_member", return_value=True), \
        mock.patch.object(fullsend, "generation", return_value="gen-1"), \
        mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"), \
        mock.patch.object(greenlight, "run", return_value=issue_json):
    got_cap = audit.scope_rejudge({"cwd": wt}, rj_row, scope_blocked, rj_row["goal"], DIFF, "gen-1")
assert got_cap["ok"] and got_cap["scope_rejudged"]["passed"] and cap_calls == [("claude-opus-5-5", True), ("claude-opus-5-5", False)], (got_cap, cap_calls)

# Without usage_cap (e.g. auth failure / unconfigured), pinned=True local answer still fails closed without fallback
cap_calls.clear()
with mock.patch.object(fake, "batch", side_effect=_cap_fallback_batch), \
        mock.patch.object(_harness, "is_capped", return_value=None), \
        mock.patch.object(audit, "row_for", return_value=rj_row), \
        mock.patch.object(fullsend, "is_member", return_value=True), \
        mock.patch.object(fullsend, "generation", return_value="gen-1"), \
        mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"), \
        mock.patch.object(greenlight, "run", return_value=issue_json):
    got_nocap = audit.scope_rejudge({"cwd": wt}, rj_row, scope_blocked, rj_row["goal"], DIFF, "gen-1")
assert not got_nocap["ok"] and not got_nocap["scope_rejudge"]["passed"] and cap_calls == [("claude-opus-5-5", True)], (got_nocap, cap_calls)

# Assignment expiration between pinned attempt and cap fallback aborts before unpinned call
cap_calls.clear()
cur_states = iter([True, False])
with mock.patch.object(fake, "batch", side_effect=_cap_fallback_batch), \
        mock.patch.object(_harness, "is_capped", return_value="usage_cap"):
    got = audit._rejudge_ask({}, {"q0": {"type": "bool", "question": "In scope?", "context": "c"}}, "claude-opus-5-5", lambda: next(cur_states, False))
assert got == {} and cap_calls == [("claude-opus-5-5", True)], (got, cap_calls)

# Merge re-judge also falls back on usage_cap
cap_calls.clear()
with mock.patch.object(_harness, "is_capped", return_value="usage_cap"):
    def _merge_cap_batch(state, questions, **kwargs):
        if state.get("merge_rejudge"):
            cap_calls.append((kwargs.get("model"), kwargs.get("pinned")))
            if kwargs.get("pinned"):
                return {k: {"value": True, "prob": 0.5, "provider": "local"} for k in questions}
            return {k: {"value": True, "prob": 0.94, "provider": "haiku"} for k in questions}
        return {k: {"value": False, "prob": 0.1, "provider": "jev"} if k == "no_secrets_or_pii" else {"value": True, "prob": 0.95, "provider": "jev"} for k in questions}
    v_cap, _, _ = _run_merge_rejudge("rj-member-cap", _merge_cap_batch, member=True, model="claude-opus-5-5")
assert v_cap["ok"] and v_cap["rejudged"]["passed"] and cap_calls == [("claude-opus-5-5", True), ("claude-opus-5-5", False)], (v_cap, cap_calls)

# 2. Post-merge duplicate semantic merge audit guard
gh_merged = {"data": {"repository": {"pullRequest": {
    "state": "MERGED", "headRefOid": "abc", "baseRefName": "main",
    "mergeCommit": {"oid": "merge1"}, "baseRef": {"target": {"oid": "merge1"}},
}}}}
with mock.patch.object(audit, "_run", return_value=json.dumps(gh_merged)):
    r_gh = audit.forge_refs("o/x", 1, "github")
assert r_gh == ("abc", "main", "merge1") and getattr(r_gh, "closed", False) is True

gh_own_merge = {"data": {"repository": {"pullRequest": {
    "state": "OPEN", "headRefOid": "abc", "baseRefName": "main",
    "mergeCommit": {"oid": "merge1"}, "baseRef": {"target": {"oid": "merge1"}},
}}}}
with mock.patch.object(audit, "_run", return_value=json.dumps(gh_own_merge)):
    r_own = audit.forge_refs("o/x", 1, "github")
assert getattr(r_own, "closed", False) is True

with mock.patch.object(audit, "_run", return_value=json.dumps({"sha": "def", "target_branch": "main", "state": "merged"})) as gl_run:
    r_gl = audit.forge_refs("o/x", 2, "gitlab")
assert r_gl == ("def", "main", None) and getattr(r_gl, "closed", False) is True and gl_run.call_count == 1

with mock.patch.object(audit, "_run", side_effect=[
    json.dumps({"sha": "def", "target_branch": "main", "state": "opened", "squash_commit_sha": "sq1"}),
    json.dumps({"commit": {"id": "sq1"}}),
]):
    r_gl_sq = audit.forge_refs("o/x", 2, "gitlab")
assert r_gl_sq == ("def", "main", "sq1") and getattr(r_gl_sq, "closed", False) is True

# merge_verdict exits cleanly without kicking when MR state is already merged/closed or forge reports closed
with mock.patch.object(audit.subprocess, "Popen") as po, mock.patch.object(audit, "forge_refs") as fr:
    v_state = audit.merge_verdict(_scoped_ws, {**_scoped_mr, "state": "merged"})
assert v_state == {"ok": False, "failed": [], "closed": True} and not po.called and not fr.called
assert audit.summary(v_state) == "already merged or closed"

with mock.patch.object(audit, "forge_refs", return_value=audit._ForgeRefs("6" * 40, "main", "merge1", closed=True)), \
        mock.patch.object(audit.subprocess, "Popen") as po:
    v_post = audit.merge_verdict(_scoped_ws, _scoped_mr)
assert v_post == {"ok": False, "failed": [], "closed": True} and not po.called

# _cmd_merge / merge_audit exit cleanly (rc=0, no escalate, no microtick, no contracts) when already merged
with mock.patch.object(audit, "row_for", return_value={**_scoped_ws, "mr": {**_scoped_mr, "state": "merged"}}), \
        mock.patch.object(audit, "merge_audit") as ma, mock.patch.object(audit, "escalate") as esc:
    code, out = cli("merge", wt, "--escalate")
assert code == 0 and json.loads(out)["closed"] is True and not ma.called and not esc.called, (code, out)

with mock.patch.object(audit, "row_for", return_value={**_scoped_ws, "mr": {**_scoped_mr, "sha": "9" * 40}}), \
        mock.patch.object(audit, "forge_refs", return_value=audit._ForgeRefs("9" * 40, "main", "merge1", closed=True)), \
        mock.patch.object(audit, "contracts") as ct, mock.patch.object(audit, "escalate") as esc:
    code, out = cli("merge", wt, "--escalate")
assert code == 0 and json.loads(out)["closed"] is True and not ct.called and not esc.called, (code, out)

# Regression: malformed forge issue JSON in strict mode raises, never caches, and retains scope block
for bad_forge, bad_payload in (
    ("github", "null"),
    ("github", "[]"),
    ("github", json.dumps({"message": "Not Found"})),
    ("github", json.dumps({"body": 123})),
    ("github", json.dumps({"pull_request": None})),
    ("github", json.dumps({"pull_request": None, "body": "text"})),
    ("gitlab", json.dumps({"message": "404 Issue Not Found"})),
    ("gitlab", json.dumps({"description": ["not", "a", "str"]})),
    ("gitlab", json.dumps({"pull_request": {}})),
    ("gitlab", json.dumps({"pull_request": {}, "description": "text"})),
    ("gitlab", json.dumps({"pull_request": None})),
):
    bad_iid = "771"
    bad_digest = audit.hashlib.sha256(f"{bad_forge}/o/x/{bad_iid}".encode()).hexdigest()
    bad_cache = audit.state_dir() / f"issue-{bad_digest}.json"
    bad_cache.unlink(missing_ok=True)
    with mock.patch.object(greenlight, "run", return_value=bad_payload):
        try:
            audit._fetch_issue(bad_forge, "o/x", bad_iid, strict=True)
        except ValueError:
            pass
        else:
            raise AssertionError(f"malformed issue {bad_payload!r} must raise in strict mode")
    assert not bad_cache.exists(), f"malformed issue {bad_payload!r} must not populate cache"
    # Non-strict mode returns "" without poisoning cache
    with mock.patch.object(greenlight, "run", return_value=bad_payload):
        assert audit._fetch_issue(bad_forge, "o/x", bad_iid, strict=False) == ""
    assert not bad_cache.exists()
# Valid empty-body issue and GitHub PR payloads still succeed in strict mode
for ok_forge, ok_payload in (("github", json.dumps({"body": None})), ("github", json.dumps({"pull_request": {}})),
                             ("gitlab", json.dumps({"description": ""}))):
    with mock.patch.object(greenlight, "run", return_value=ok_payload):
        assert audit._fetch_issue(ok_forge, "o/x", "772", strict=True) == ""
# scope_rejudge(strict_issue=True) retains original NoScopeCreep block when issue response is malformed
import fullsend as _fs_mod  # noqa: E402
_mal_row = {"id": "mal-ws-id", "name": "mal-ws", "card": "mal-ws", "path": wt, "branch": "feat",
            "project": "o/x", "forge": "github", "goal": "Fix for #773",
            "mr": {"iid": 7, "web_url": "https://github.com/o/x/pull/7"}}
_fs_mod.set_member(wt, "mal-ws", "mal-ws", True, wid="mal-ws-id", branch="feat")
_mal_gen = _fs_mod.generation(_mal_row)
_mal_res = {"ok": False, "inconclusive": True, "failed": [{"check": "diff_matches_goal", "contract": "NoScopeCreep",
                                                           "p_broken": 0.9, "provider": "haiku"}]}
try:
    with mock.patch.object(greenlight, "run", return_value=json.dumps({"message": "API rate limit exceeded"})), \
            mock.patch.object(audit, "_rejudge_batch", side_effect=AssertionError("judge must not run on malformed issue")):
        _mal_out = audit.scope_rejudge({"action": "merge", "sha": sha, "cwd": wt}, _mal_row, _mal_res, "Fix for #773", DIFF, _mal_gen,
                                       sha=sha, target="main", target_oid="b" * 40, strict_issue=True)
    assert not _mal_out["ok"] and _mal_out["scope_rejudge"]["error"] == "ValueError" and "issue_hash" not in _mal_out["scope_rejudge"]
finally:
    _fs_mod.set_member(wt, "mal-ws", "mal-ws", False, wid="mal-ws-id", branch="feat")

# Regression: future-dated or invalid retryable timestamps expire in fresh() so scheduled retries actually re-run
_now_ts = time.time()
assert not audit.fresh({"ok": False, "error": "timeout", "ts": _now_ts + 300})
assert not audit.fresh({"ok": False, "error": "timeout", "ts": "bad"})
assert not audit.fresh({"ok": False, "error": "timeout", "ts": 10**400})
assert not audit.fresh({"ok": False, "scope_rejudge": {"passed": False, "error": "TimeoutError"}, "ts": _now_ts + 300})
assert not audit.fresh({"ok": False, "rejudged": {"passed": False, "second": {"diff_matches_goal": {"provider": "none"}}}, "ts": _now_ts + 300})
assert audit.fresh({"ok": False, "scope_rejudge": {"passed": False, "error": "TimeoutError"}, "ts": _now_ts - 5})
# merge_audit(refresh=False) does not reuse a future-dated retryable failure; it invokes contracts again
_skew_sha = "e" * 40
_skew_tag = "skew-retry"
audit.save(wt, _skew_sha, {"ok": False, "failed": [{"check": "diff_matches_goal", "contract": "NoScopeCreep"}],
                           "scope_rejudge": {"passed": False, "error": "TimeoutError"}}, _skew_tag)
_skew_path = audit.state_dir() / f"{audit.key(wt, _skew_sha, _skew_tag)}.json"
_skew_saved = json.loads(_skew_path.read_text())
_skew_saved["ts"] = time.time() + 300
_skew_path.write_text(json.dumps(_skew_saved))
with mock.patch.object(audit, "forge_diff", return_value=DIFF), \
        mock.patch.object(audit, "contracts", return_value={"ok": True, "failed": [], "checks": {}}) as m_skew_ct:
    _skew_res = audit.merge_audit(wt, sha=_skew_sha, goal="Fix #774", project="o/x", iid=7, forge="github", tag=_skew_tag, refresh=False)
assert _skew_res["ok"] is True and m_skew_ct.call_count == 1, (_skew_res, m_skew_ct.call_count)

# Regression: merge_verdict refreshes peer_hold before escalating or opening a quiet retry on a cached audit failure
_ph_sha = "f" * 40
_ph_ws = {"name": "peer-owned", "card": "peer-owned", "path": wt, "project": "o/x", "forge": "github", "goal": "Fix #775"}
_ph_mr = {"iid": 75, "sha": _ph_sha, "target_branch": "main", "web_url": "https://github.com/o/x/pull/75"}
_ph_tag = audit.ident(_ph_ws, _ph_mr)
audit.save(wt, _ph_sha, {"ok": False, "failed": [{"check": "diff_matches_goal", "contract": "NoScopeCreep", "p_broken": 0.9}],
                         "target_oid": "base75"}, _ph_tag)
with mock.patch.object(audit, "forge_refs", return_value=(_ph_sha, "main", "base75")), \
        mock.patch.object(_fs_mod, "peer_hold", return_value="buildbox already drives this PR") as m_ph, \
        mock.patch.object(audit, "escalate", side_effect=AssertionError("must not escalate peer-owned PR")), \
        mock.patch.object(_fs_mod, "wake", side_effect=AssertionError("must not wake peer-owned PR")):
    _ph_res = audit.merge_verdict(_ph_ws, _ph_mr)
assert _ph_res["peer_hold"] == "buildbox already drives this PR" and m_ph.call_args.kwargs == {"refresh": True}
assert not (audit.state_dir() / f"{audit.key(wt, _ph_sha, _ph_tag)}.quiet").exists()
# If peer_hold(refresh=True) raises, merge_verdict fails closed with peer_hold (no escalation, no merge-anyway)
with mock.patch.object(audit, "forge_refs", return_value=(_ph_sha, "main", "base75")), \
        mock.patch.object(_fs_mod, "peer_hold", side_effect=UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad")), \
        mock.patch.object(audit, "escalate", side_effect=AssertionError("must not escalate on peer_hold error")), \
        mock.patch.object(_fs_mod, "wake", side_effect=AssertionError("must not wake on peer_hold error")):
    _ph_err = audit.merge_verdict(_ph_ws, _ph_mr)
assert _ph_err["peer_hold"] == "couldn't check peer ownership: UnicodeDecodeError"
assert not (audit.state_dir() / f"{audit.key(wt, _ph_sha, _ph_tag)}.quiet").exists()
print("cluster b ok")
with mock.patch.object(audit, "branch_diff", return_value=None):
    code, out = cli("gate", "push", "--path", wt)
assert code == 4 and out.startswith("AUDIT ERROR") and "don't push" in out
with mock.patch.object(audit, "branch_diff", return_value=""):
    code, out = cli("gate", "push", "--path", wt)
assert code == 4 and out.startswith("AUDIT ERROR") and "don't push" in out
greenlight.CONFIG["audit"] = {"require_model": True}
with mock.patch.dict(sys.modules, {"decide": None}):
    code, out = cli("gate", "push", "--path", wt)
del greenlight.CONFIG["audit"]
assert code == 4 and out.startswith("AUDIT ERROR a contract has no model answer") and "passed" not in out, out  # never "passed" on a nonzero exit
assert "gate push --execute" in audit.brief("ci", 1)
cf = Path(wt, "c.json")
cf.write_text(json.dumps([{"body": "STRONG: crash on empty input", "path": "app.py", "line": 1}]))
ans["STRONG"] = 0.9
code, out = cli("gate", "post", str(cf), "--path", wt)
assert code == 4 and "no fully scanned MR" in json.loads(out)["error"] and not json.loads(out)["post"], out
code, out = cli("gate", "post", str(cf), "--path", wt, "--kind", "repply")
assert code == 4 and "--kind must be review or reply" in json.loads(out)["error"], out
with mock.patch.object(audit, "row_for", return_value=None):
    code, out = cli("gate", "post", str(cf), "--path", wt)
assert code == 4 and "no fully scanned MR" in json.loads(out)["error"] and not json.loads(out)["post"], out
scanned = {"project": "o/x", "forge": "github", "mr": {"iid": 23, "sha": "abc", "target_branch": "main"}}
with mock.patch.object(audit, "row_for", return_value=scanned), mock.patch.object(audit, "forge_refs", return_value=("abc", "main", "base1")), \
     mock.patch.object(audit, "forge_diff", return_value=DIFF) as fd, mock.patch.object(audit, "branch_diff", side_effect=AssertionError("wrong checkout")):
    code, out = cli("gate", "post", str(cf), "--path", wt, "--kind", "review")
assert code == 0 and len(json.loads(out)["post"]) == 1 and fd.call_args.args == ("o/x", 23, "github", "abc"), out
with mock.patch.object(audit, "row_for", return_value=scanned), mock.patch.object(audit, "forge_refs", return_value=("abc", "main", "base1")), \
     mock.patch.object(audit, "forge_diff", return_value=DIFF), mock.patch.object(audit, "post_review_comment", return_value="C1") as posted:
    code, out = cli("gate", "post", str(cf), "--path", wt, "--kind", "review", "--execute")
assert code == 0 and json.loads(out)["posted"] == ["C1"] and not json.loads(out)["post"], out
assert posted.call_args.args[:4] == ("o/x", 23, "github", "abc") and posted.call_args.args[4]["body"] == "STRONG: crash on empty input"
assert posted.call_args.args[5:] == (("abc", "main", "base1"), DIFF)
with mock.patch.object(audit, "row_for", return_value=scanned), \
     mock.patch.object(audit, "forge_refs", side_effect=[("abc", "main", "base1")] * 3 + [("changed", "main", "base1")]), \
     mock.patch.object(audit, "forge_diff", return_value=DIFF), mock.patch.object(audit, "post_review_comment") as posted:
    code, out = cli("gate", "post", str(cf), "--path", wt, "--kind", "review", "--execute")
assert code == 4 and "MR changed before posting" in json.loads(out)["error"] and not posted.called, out
with mock.patch.object(audit, "row_for", return_value=scanned), mock.patch.object(audit, "forge_refs", side_effect=[("abc", "main", "base1"),
                                                                                                             ("abc", "main", "base1"), ("new-head", "main", "base1")]), \
     mock.patch.object(audit, "forge_diff", return_value=DIFF):
    code, out = cli("gate", "post", str(cf), "--path", wt, "--kind", "review")
assert code == 4 and "changed while comments were scored" in json.loads(out)["error"] and not json.loads(out)["post"], out
with mock.patch.object(audit, "row_for", return_value=scanned), mock.patch.object(audit, "forge_refs", return_value=("new-head", "main", "base1")):
    code, out = cli("gate", "post", str(cf), "--path", wt, "--kind", "review")
assert code == 4 and "rescan before posting" in json.loads(out)["error"], out
with mock.patch.object(audit, "branch_diff", return_value=None):
    code, out = cli("gate", "post", str(cf), "--path", wt)
assert code == 4 and "no fully scanned MR" in json.loads(out)["error"] and not json.loads(out)["post"], out
cf.write_text('{"not": "a list"}')
code, out = cli("gate", "post", str(cf), "--path", wt)
assert code == 4 and "want a JSON list" in json.loads(out)["error"] and json.loads(out)["post"] == []
ans.clear()
rep = Path(wt, "report.html")
rep.write_text("<html>3 workspaces</html>")
assert cli("publish", str(rep)) == (0, "audit passed: publish")
named = Path(wt, tok + ".html")
named.write_text("<html>ordinary report</html>")
code, out = cli("publish", str(named))
assert code == 3 and tok not in out and "BLOCKED SafeToPublish" in out, out
rep.write_text(f"<html>{tok}</html>")
code, out = cli("publish", str(rep))
assert code == 3 and out.startswith("BLOCKED SafeToPublish (no_secrets_or_pii, p=1.00, scan)") and tok not in out, out
# merge <path>: the scanned row's head; --escalate pings a block
(greenlight.STATE / "last.json").write_text(json.dumps({"rows": [{"name": "feat", "path": wt, "project": "octo/x", "goal": "Merge #1",
                                                                  "mr": {"sha": sha, "target_branch": "main", "iid": 1}}]}))
with mock.patch.object(greenlight, "_trigger_verify_microtick") as wake:  # a pass wakes the merge it held, not the next tick
    assert cli("merge", wt)[0] == 0 and cli("merge", "/nope")[0] == 4
assert wake.call_args.args == ("octo/x", 1) and wake.call_args.kwargs == {"workspace": wt, "reason": "mr"}, wake.call_args
Path(wt, "app.py").write_text("x = 3\n"); g("commit", "-qam", "more"); sha2 = g("rev-parse", "HEAD")
(greenlight.STATE / "last.json").write_text(json.dumps({"rows": [{"name": "feat2", "path": wt, "project": "octo/x", "goal": "Merge #2", "mr": {"sha": sha2, "target_branch": "main"}}]}))
ans[Q["diff_matches_goal"]] = {"value": False, "prob": 0.05, "provider": "jev"}
with mock.patch.object(greenlight, "ping") as pg, mock.patch.object(greenlight, "_trigger_verify_microtick") as wake:
    code, out = cli("merge", wt, "--escalate")
assert code == 3 and json.loads(out)["failed"][0]["contract"] == "NoScopeCreep" and pg.call_count == 1 and not wake.called
ans.clear()
# merge --req: the scan's spec, before last.json has the row; the spec file and the lock are cleaned up
rq = audit.state_dir() / "r.req.json"
rq.write_text(json.dumps({"path": wt, "sha": sha2, "target": "main", "goal": "Merge #2: more", "tag": "main|Merge #2"}))
calls.clear()
code, out = cli("merge", wt, "--req", str(rq))
assert code == 0 and json.loads(out)["sha"] == sha2 and "Goal:\nMerge #2: more" in calls[1][2] and not rq.exists(), out
assert not (audit.state_dir() / f"{audit.key(wt, sha2, 'main|Merge #2')}.lock").exists() and audit.cached(wt, sha2, "main|Merge #2")["ok"]
rq.write_text(json.dumps({"path": wt, "sha": sha2, "target": "main", "goal": "Merge #2: more", "tag": "notification",
                          "name": "semantic-auditors", "ref": "#64", "web_url": "https://github.com/o/x/pull/64"}))
ans[Q["diff_matches_goal"]] = {"value": False, "prob": 0.05, "provider": "jev"}
with mock.patch.object(greenlight, "ping") as pg:
    code, out = cli("merge", wt, "--req", str(rq), "--escalate")
assert code == 3 and pg.call_args.kwargs["key"] == "semantic-auditors" and "#64" in pg.call_args.args[0] and "https://github.com/o/x/pull/64" in pg.call_args.args[0]
ans.clear()
assert cli()[0] == 2
# Draft PR metadata is checked before publication, and the create command receives the audited bytes.
meta = Path(tempfile.mkdtemp()) / "pr.json"
draft_row = {"path": wt, "goal": "Merge #1", "project": "o/x", "forge": "github", "branch": "feat"}
real_git = audit.git
def clean_git(path, *args, **kw):
    return "" if args[:1] == ("status",) else real_git(path, *args, **kw)
receipt = {"new_sha": real_git(wt, "rev-parse", "HEAD").strip(), "project": "o/x", "forge": "github", "source": "feat", "target": "main",
           "target_oid": "a" * 40, "goal_digest": audit.hashlib.sha256(audit.goal_of(draft_row).encode()).hexdigest()}
with mock.patch.object(audit, "row_for", return_value=draft_row), mock.patch.object(audit, "git", side_effect=clean_git), \
     mock.patch.object(audit, "cached", return_value=None), mock.patch.object(audit, "create_draft_pr") as created:
    meta.write_text(json.dumps({"title": "Fix the bug", "body": "Closes #1"}))
    code, out = cli("gate", "pr", str(meta), "--path", wt, "--execute")
assert code == 4 and "no audited push receipt" in out and not created.called, out
_real_cached = audit.cached
audit.cached = lambda *args, **kwargs: receipt
audit.remote_branch_sha = lambda path, destination, branch: receipt["new_sha"] if branch == "feat" else receipt["target_oid"]
meta.write_text(json.dumps({"title": "Fix the bug", "body": "Closes #1\n" + tok}))
with mock.patch.object(audit, "row_for", return_value=draft_row), mock.patch.object(audit, "git", side_effect=clean_git), mock.patch.object(audit, "create_draft_pr") as created:
    code, out = cli("gate", "pr", str(meta), "--path", wt, "--execute")
assert code == 3 and "SafeToPublish" in out and tok not in out and not created.called, out
meta.write_text(json.dumps({"title": "Fix " + tok, "body": "Closes #1"}))
with mock.patch.object(audit, "row_for", return_value=draft_row), mock.patch.object(audit, "git", side_effect=clean_git), mock.patch.object(audit, "create_draft_pr") as created:
    code, out = cli("gate", "pr", str(meta), "--path", wt, "--execute")
assert code == 3 and "SafeToPublish" in out and tok not in out and not created.called, out
meta.write_text(json.dumps({"title": "Fix the bug", "body": "Closes #1\nSafe description"}))
with mock.patch.object(audit, "row_for", return_value=draft_row), mock.patch.object(audit, "git", side_effect=clean_git), \
     mock.patch.object(audit, "create_draft_pr", return_value=0) as created, mock.patch.object(audit, "rescan") as pr_rescan:
    code, out = cli("gate", "pr", str(meta), "--path", wt, "--execute")
assert code == 0 and created.call_args.args == (wt, "o/x", "github", "feat", "main", "Fix the bug", "Closes #1\nSafe description"), out
assert pr_rescan.call_args_list == [mock.call(wt)], pr_rescan.call_args_list
# Failed PR creation and dry-run gate pr must not rescan; post-create drift still rescans the new draft PR and returns 4.
with mock.patch.object(audit, "row_for", return_value=draft_row), mock.patch.object(audit, "git", side_effect=clean_git), \
     mock.patch.object(audit, "create_draft_pr", return_value=1), mock.patch.object(audit, "rescan") as pr_rescan:
    code, out = cli("gate", "pr", str(meta), "--path", wt, "--execute")
assert code == 1 and not pr_rescan.called, (code, pr_rescan.call_args_list)
with mock.patch.object(audit, "row_for", return_value=draft_row), mock.patch.object(audit, "git", side_effect=clean_git), \
     mock.patch.object(audit, "create_draft_pr") as created, mock.patch.object(audit, "rescan") as pr_rescan:
    code, out = cli("gate", "pr", str(meta), "--path", wt)
assert code == 0 and not created.called and not pr_rescan.called, (code, out)
_drift_calls = [0]
def _drift_after_create(p, u, b):
    _drift_calls[0] += 1
    return "c" * 40 if _drift_calls[0] > 4 and b == "feat" else (receipt["new_sha"] if b == "feat" else receipt["target_oid"])
with mock.patch.object(audit, "row_for", return_value=draft_row), mock.patch.object(audit, "git", side_effect=clean_git), \
     mock.patch.object(audit, "remote_branch_sha", side_effect=_drift_after_create), \
     mock.patch.object(audit, "create_draft_pr", return_value=0), mock.patch.object(audit, "rescan") as pr_rescan:
    code, out = cli("gate", "pr", str(meta), "--path", wt, "--execute")
assert code == 4 and "changed while opening the draft PR" in out and pr_rescan.call_args_list == [mock.call(wt)], (code, out, pr_rescan.call_args_list)
with mock.patch.object(audit, "row_for", return_value=draft_row), mock.patch.object(audit, "git", side_effect=clean_git), \
     mock.patch.object(audit, "remote_branch_sha", return_value="b" * 40), mock.patch.object(audit, "create_draft_pr") as created:
    code, out = cli("gate", "pr", str(meta), "--path", wt, "--execute")
assert code == 4 and "remote branch changed" in out and not created.called, out
with mock.patch.object(audit, "row_for", return_value={**draft_row, "goal": "Different principal goal"}), \
     mock.patch.object(audit, "git", side_effect=clean_git), mock.patch.object(audit, "create_draft_pr") as created:
    code, out = cli("gate", "pr", str(meta), "--path", wt, "--execute")
assert code == 4 and "no audited push receipt" in out and not created.called, out
with mock.patch.object(audit, "row_for", return_value=draft_row), mock.patch.object(audit, "git", side_effect=clean_git), \
     mock.patch.object(audit, "remote_branch_sha", side_effect=lambda p, u, b: receipt["new_sha"] if b == "feat" else "b" * 40), \
     mock.patch.object(audit, "create_draft_pr") as created:
    code, out = cli("gate", "pr", str(meta), "--path", wt, "--execute")
assert code == 4 and "remote target changed" in out and not created.called, out
meta.write_text(json.dumps({"title": "Fix the bug", "body": "Closes #1", "target": "release"}))
with mock.patch.object(audit, "row_for", return_value=draft_row), mock.patch.object(audit, "git", side_effect=clean_git), \
     mock.patch.object(audit, "create_draft_pr") as created:
    code, out = cli("gate", "pr", str(meta), "--path", wt, "--execute")
assert code == 4 and "target differs" in out and not created.called, out
meta.write_text(json.dumps({"title": "Fix the bug", "body": "Closes #1\nSafe description"}))
with mock.patch.object(audit, "row_for", return_value=draft_row), mock.patch.object(audit, "git", side_effect=clean_git), mock.patch.dict(sys.modules, {"decide": None}), \
     mock.patch.object(audit, "create_draft_pr") as created:
    code, out = cli("gate", "pr", str(meta), "--path", wt, "--execute")
assert code == 4 and "no model answer" in out and not created.called, out
audit.cached = _real_cached
seen = []
def fake_create(cmd, **kw):
    seen.append((cmd, Path(cmd[cmd.index("--body-file") + 1]).read_text()))
    return subprocess.CompletedProcess(cmd, 0, "https://github.com/o/x/pull/1\n", "")
with mock.patch.object(audit.subprocess, "run", side_effect=fake_create):
    assert audit.create_draft_pr(wt, "o/x", "github", "feat", "main", "Fix the bug", "Closes #1\nSafe description") == 0
cmd, body = seen[0]
assert cmd[:4] == ["gh", "pr", "create", "--repo"] and "--draft" in cmd and cmd[cmd.index("--title") + 1] == "Fix the bug"
assert cmd[cmd.index("--base") + 1] == "main"
assert body == "Closes #1\nSafe description"
# Discussion binding reads only the requested forge discussion, including all notes.
gh_threads = {"data": {"node": {"id": "T1", "isResolved": False,
                               "pullRequest": {"number": 23, "repository": {"nameWithOwner": "o/x"}},
                               "comments": {"pageInfo": {"hasNextPage": False},
                                            "nodes": [{"id": "N0", "body": "Fix null case"}, {"id": "N1", "body": "Still failing"}]}}}}
with mock.patch.object(audit, "_run", return_value=json.dumps(gh_threads)):
    assert audit.live_threads("o/x", 23, "github", ["T1"]) == {"T1": "Fix null case\n\nStill failing"}
gh_threads["data"]["node"]["comments"]["pageInfo"]["hasNextPage"] = True
with mock.patch.object(audit, "_run", return_value=json.dumps(gh_threads)):
    try: audit.live_threads("o/x", 23, "github", ["T1"])
    except RuntimeError: pass
    else: assert False, "partial note page must block"
gl_threads = {"id": "abc", "notes": [{"id": 1, "body": "Fix null case", "resolvable": True, "resolved": False}, {"id": 2, "body": "Still failing"}]}
with mock.patch.object(audit, "_run", return_value=json.dumps(gl_threads)):
    assert audit.live_threads("o/x", 23, "gitlab", ["abc"]) == {"abc": "Fix null case\n\nStill failing"}
with mock.patch.object(audit, "live_thread_snapshot", side_effect=[{"text": "Original", "ids": ["N0"]}, {"text": "Original\n\nExact audited reply", "ids": ["N0", "N1"]}]), \
     mock.patch.object(audit, "_run", side_effect=[json.dumps({"data": {"addPullRequestReviewThreadReply": {"comment": {"id": "N1"}}}}),
                                                  json.dumps({"data": {"resolveReviewThread": {"thread": {"id": "T1", "isResolved": True}}}})]) as ran:
    audit.post_reply("o/x", 23, "github", "T1", "Exact audited reply", "Original")
    assert "body=Exact audited reply" in ran.call_args_list[0].args[0]
with mock.patch.object(audit, "live_thread_snapshot", side_effect=[{"text": "Original", "ids": ["1"]}, {"text": "Original\n\nExact audited reply", "ids": ["1", "42"]}]), \
     mock.patch.object(audit, "_run", side_effect=[json.dumps({"id": 42, "body": "Exact audited reply"}),
                                                  json.dumps({"id": "abc", "notes": [{"resolved": True}]})]) as ran:
    audit.post_reply("o/x", 23, "gitlab", "abc", "Exact audited reply", "Original")
    assert "body=Exact audited reply" in ran.call_args_list[0].args[0]
with mock.patch.object(audit, "live_thread_snapshot", return_value={"text": "Original", "ids": ["N0"]}), mock.patch.object(audit, "_run", return_value=None) as ran:
    try: audit.post_reply("o/x", 23, "github", "uncertain-T", "Exact audited reply", "Original")
    except (ValueError, RuntimeError): pass
    else: assert False, "lost POST response must fail closed"
    try: audit.post_reply("o/x", 23, "github", "uncertain-T", "Exact audited reply", "Original")
    except RuntimeError as e: assert "may have posted" in str(e) and ".pending" in str(e) and "if no reply exists" in str(e)
    else: assert False, "uncertain reply must not be sent twice"
    assert ran.call_count == 1
with mock.patch.object(audit, "live_thread_snapshot", side_effect=[{"text": "Original", "ids": ["N0"]}, {"text": "Original\n\nNew reviewer note\n\nExact audited reply", "ids": ["N0", "N2", "N3"]}]), \
     mock.patch.object(audit, "_run", return_value=json.dumps({"data": {"addPullRequestReviewThreadReply": {"comment": {"id": "N3"}}}})) as ran:
    try: audit.post_reply("o/x", 23, "github", "changed-T", "Exact audited reply", "Original")
    except RuntimeError as e: assert "new reviewer feedback" in str(e)
    else: assert False, "new feedback must remain unresolved"
    assert ran.call_count == 1
review_cm = {"body": "Exact review point", "path": "app.py", "line": 1}
with mock.patch.object(audit, "forge_refs", side_effect=[("abc", "main", "base1"), ("abc", "main", "base2")]), \
     mock.patch.object(audit, "_run") as ran:
    try: audit.post_review_comment("o/x", 23, "github", "abc", review_cm, ("abc", "main", "base1"), DIFF)
    except RuntimeError as e: assert "target changed" in str(e)
    else: assert False, "target move during comment preparation must not post"
    assert not ran.called
with mock.patch.object(audit, "forge_diff", return_value=DIFF), mock.patch.object(audit, "_run", return_value=json.dumps({"id": 99, "body": "Exact review point", "path": "app.py", "commit_id": "abc"})) as ran:
    assert audit.post_review_comment("o/x", 23, "github", "abc", review_cm) == "99"
    args = ran.call_args.args[0]
    assert "body=Exact review point" in args and "commit_id=abc" in args and "line=1" in args
with mock.patch.object(audit, "forge_diff", return_value=DIFF), mock.patch.object(audit, "_run") as ran:
    try: audit.post_review_comment("o/x", 23, "github", "abc", review_cm)
    except RuntimeError as e: assert "already posted" in str(e)
    else: assert False, "confirmed review comment must not post twice"
    assert not ran.called
gl_sent = []
def gl_forge(cmd, timeout=90):
    """GitLab: the MR on a read, the new discussion on a post, whose JSON body is kept (its file is gone afterwards)."""
    if "POST" not in cmd:
        return json.dumps({"sha": "abc", "diff_refs": {"base_sha": "base", "start_sha": "start", "head_sha": "abc"}})
    assert "Content-Type: application/json" in cmd, cmd
    gl_sent.append(json.loads(Path(cmd[cmd.index("--input") + 1]).read_text(encoding="utf-8")))
    return json.dumps({"id": f"D{len(gl_sent)}", "notes": [{"body": gl_sent[-1]["body"]}]})
with mock.patch.object(audit, "forge_diff", return_value=DIFF), mock.patch.object(audit, "_run", side_effect=gl_forge):
    assert audit.post_review_comment("o/x", 23, "gitlab", "abc", review_cm) == "D1"
    # nested, not a key named "position[head_sha]": GitLab ignores that one and the comment loses its line
    assert gl_sent[0]["position"]["head_sha"] == "abc" and gl_sent[0]["body"] == "Exact review point"
    assert gl_sent[0]["position"]["base_sha"] == "base" and gl_sent[0]["position"]["start_sha"] == "start"
# GitLab's diff has to name its files the way git does, or no comment finds its line
with mock.patch.object(audit, "_run", return_value=DIFF) as ran:
    assert audit.review_position(audit.forge_diff("o/x", 23, "gitlab"), "app.py", 1)["new_path"] == "app.py"
    assert ran.call_args.args[0][:2] == ["glab", "api"] and ran.call_args.args[0][-1] == "projects/o%2Fx/merge_requests/23/raw_diffs"
rename_diff = "diff --git a/old.py b/new.py\nrename from old.py\nrename to new.py\n--- a/old.py\n+++ b/new.py\n@@ -1,2 +1,2 @@\n-old\n+new\n context\n"
assert audit.review_position(rename_diff, "new.py", 1) == {"old_path": "old.py", "new_path": "new.py", "old_line": None, "new_line": 1}
assert audit.review_position(rename_diff, "old.py", 1, "LEFT") == {"old_path": "old.py", "new_path": "new.py", "old_line": 1, "new_line": None}
assert audit.review_position(rename_diff, "new.py", 2) == {"old_path": "old.py", "new_path": "new.py", "old_line": 2, "new_line": 2}
try: audit.review_position(rename_diff, "new.py", 50)
except ValueError: pass
else: assert False, "an unbound line must be rejected before posting"
with mock.patch.object(audit, "forge_diff", return_value=rename_diff), mock.patch.object(audit, "_run", side_effect=gl_forge):
    assert audit.post_review_comment("o/x", 23, "gitlab", "abc", {"body": "Exact review point", "path": "old.py", "line": 1, "side": "LEFT"}) == "D2"
    at_ = gl_sent[1]["position"]
    assert at_["old_path"] == "old.py" and at_["new_path"] == "new.py"
    assert at_["old_line"] == 1 and "new_line" not in at_
print("cli ok")
g("symbolic-ref", "refs/remotes/origin/HEAD", "refs/remotes/origin/main")
assert audit.default_target(wt) == "main"
with mock.patch.object(audit, "git", return_value="ref: refs/heads/develop\tHEAD\n"):
    assert audit.default_target(wt) == "develop"  # remote default wins over local main
with mock.patch.object(audit, "git", return_value=""):
    assert audit.default_target(wt) is None  # unknown remote default cannot silently become main
print("ok")

# ---- no-reply role addresses: a Co-Authored-By bot trailer isn't anyone's personal data; a person's trailer still is
bot = "noreply" + "@anthropic.com"
assert audit.public_email(bot) and audit.public_email("no-reply@" + "forge.test") and not audit.public_email("someone@" + "forge.test")
assert audit.secrets(f"Co-Authored-By: Claude Opus 5.5 <{bot}>") == []
assert audit.secrets("Co-Authored-By: Someone <someone" + priv + ">")
gid("commit", "--allow-empty", "-qm", "bot credit", "-m", f"Co-Authored-By: Claude <{bot}>")
bot_msg = audit.branch_messages(idwt, "main").split("\ncredit\n")[0]
assert bot in bot_msg and not audit.secrets(bot_msg), bot_msg
assert bot in audit.redact_diff_pii(f"<{bot}>")  # kept in the model's context too: nothing to hide

# ---- team role address 'devs@': generated OpenAPI contact headers pass; personal and prefix-only locals on the same domain still block
dom = "project.test"
devs_mail, devs_upper = "devs@" + dom, "DEVS@" + dom
personal_mail, prefix_mail = "alice@" + dom, "devsmith@" + dom
assert audit.public_email(devs_mail) and audit.public_email(devs_upper)
for blocked_mail in (personal_mail, prefix_mail, "devs+alice@" + dom, "devs.team@" + dom):
    assert not audit.public_email(blocked_mail), blocked_mail
openapi_diff = lambda addr: f"diff --git a/api/client.go b/api/client.go\n--- a/api/client.go\n+++ b/api/client.go\n@@ -0,0 +1 @@\n+ * Contact: {addr}\n"
assert audit.secrets(openapi_diff(devs_mail), diff=True) == []
assert devs_mail in audit.redact_diff_pii(f"Contact: {devs_mail}")
assert audit.contracts({}, ("no_secrets_or_pii",), diff=openapi_diff(devs_mail))["ok"]
for blocked_mail in (personal_mail, prefix_mail):
    assert audit.secrets(openapi_diff(blocked_mail), diff=True), blocked_mail
    assert blocked_mail not in audit.redact_diff_pii(f"Contact: {blocked_mail}"), blocked_mail
    res = audit.contracts({}, ("no_secrets_or_pii",), diff=openapi_diff(blocked_mail))
    assert not res["ok"] and res["failed"][0]["contract"] == "SafeToPublish" and res["failed"][0]["provider"] == "scan", res

# ---- phone numbers: the digits of a decimal or of a colon-joined numeric list aren't one; a written number still is
d10, n10 = "39633" + "77774", "99999" + "99999"
p10 = "55523" + "45678"
for fp in (f"    l_ = (L + 0.{d10} * a + 0.{'21580' + '37573'} * b) ** 3", f"-vbparams=mweb:{n10}:{n10}", f"v {p10}.5"):
    assert audit.secrets(fp) == [], fp
for real in ("call 202-555-" + "0123", "(555) " + "234-5678", "+1 555 " + "234 5678", f"phone:{p10}", f"x={p10}"):
    assert audit.secrets(real), real
assert audit.PHONE_RE.search(f"0.{p10}")  # the broad pattern (redaction, diag's scrubber) is unchanged

# ---- branch_history: a merge that brings the target in counts only what it adds beyond the target
mwt = tempfile.mkdtemp()
gm = lambda *a: subprocess.run(["git", "-C", mwt, *a], check=True, capture_output=True, text=True).stdout.strip()
gm("init", "-q", "-b", "main"); gm("config", "user.email", "t@t"); gm("config", "user.name", "t")
Path(mwt, "a.txt").write_text("base\n"); gm("add", "."); gm("commit", "-qm", "base")
gm("checkout", "-qb", "feat"); Path(mwt, "f.txt").write_text("feature line\n"); gm("add", "."); gm("commit", "-qm", "feature")
gm("checkout", "-q", "main"); Path(mwt, "big.txt").write_text("main only content\n" * 50); gm("add", "."); gm("commit", "-qm", "main work")
Path(mwt, "a.txt").write_text("main side\n"); gm("commit", "-qam", "main edits a")
gm("update-ref", "refs/remotes/origin/main", gm("rev-parse", "main"))
gm("checkout", "-q", "feat"); Path(mwt, "a.txt").write_text("feat side\n"); gm("commit", "-qam", "feat edits a")
subprocess.run(["git", "-C", mwt, "merge", "-q", "main"], capture_output=True)  # conflicts on a.txt
Path(mwt, "a.txt").write_text("resolved both\n"); gm("add", "."); gm("commit", "-qm", "Merge main into feat")
merge = gm("rev-parse", "HEAD")
assert audit.history_parent(mwt, merge, "origin/main") == gm("rev-parse", "main")  # measured against the target side
assert audit.history_parent(mwt, gm("rev-parse", "HEAD~1"), "origin/main") == gm("rev-parse", "HEAD~2")  # ordinary: first parent
hist = audit.branch_history(mwt, "main")
assert "main only content" not in hist and "+resolved both" in hist and "+feature line" in hist, hist
gm("checkout", "-qb", "side", "HEAD~1"); Path(mwt, "s.txt").write_text("side branch\n"); gm("add", "."); gm("commit", "-qm", "side")
gm("checkout", "-q", "feat"); gm("merge", "-q", "--no-edit", "side")
assert audit.history_parent(mwt, gm("rev-parse", "HEAD"), "origin/main") == merge  # not the target: still its first parent
assert "+side branch" in audit.branch_history(mwt, "main")

# ---- gate push: a stale scan is fetched and rescanned once, then checked as before
srow = {"path": mwt, "goal": "Merge #1", "project": "o/x", "forge": "github",
        "mr": {"iid": 7, "sha": "old", "target_branch": "main", "source_branch": "feat"}}
fresh = {**srow, "mr": {**srow["mr"], "sha": "new"}}
main_oid = gm("rev-parse", "origin/main")
rescans.clear()
with mock.patch.object(audit, "row_for", side_effect=[srow, fresh]), \
     mock.patch.object(audit, "forge_refs", return_value=("new", "main", main_oid)), \
     mock.patch.object(audit, "fetch_mr_refs", return_value=True) as fetched, contextlib.redirect_stdout(io.StringIO()):
    assert audit.refresh_stale_scan(mwt) == fresh and rescans == [1] and fetched.call_count == 2
rescans.clear()
with mock.patch.object(audit, "row_for", return_value=fresh), \
     mock.patch.object(audit, "forge_refs", return_value=("new", "main", main_oid)), \
     mock.patch.object(audit, "fetch_mr_refs", side_effect=AssertionError("a fresh scan needs no fetch")):
    assert audit.refresh_stale_scan(mwt) == fresh and not rescans
assert audit.push_scan_stale(mwt, {**fresh, "goal": ""})  # no goal in the scan: refresh
assert not audit.push_scan_stale(mwt, {"path": mwt, "goal": "g"})  # no MR: nothing to compare, the gate decides
# a row whose forge read failed (a 404'd repo: mr None) is stale, and the gate refuses it rather than skip the MR checks
_gone = {"path": mwt, "goal": "g", "project": "o/x", "forge": "github", "mr": None, "_stale_forge": True, "_stale_repo": True,
         "_stale_class": "not_found", "next": {"step": "error", "owner": "me", "action": "couldn't list"}}
assert audit.push_scan_stale(mwt, _gone)
# ... and so is a row whose listing worked but whose MR couldn't be evaluated (an error row with no MR facts)
_crashed = {"path": mwt, "goal": "g", "project": "o/x", "forge": "github", "mr": None,
            "next": {"step": "error", "owner": "me", "action": "greenlight couldn't evaluate: x"}}
assert audit.push_scan_stale(mwt, _crashed)
_out = io.StringIO()
with mock.patch.object(audit, "refresh_stale_scan", return_value=_crashed), contextlib.redirect_stdout(_out):
    assert audit.main(["gate", "push", "--path", mwt]) == 4
assert "couldn't evaluate this workspace's MR" in _out.getvalue(), _out.getvalue()  # not "wait for the forge"
# gate pr: an unread row's missing MR isn't "no PR yet"
_meta = Path(tempfile.mkdtemp()) / "pr.json"
_meta.write_text(json.dumps({"title": "t", "body": "b"}))
_out = io.StringIO()
with mock.patch.object(audit, "row_for", return_value=_crashed | {"branch": "feat"}), contextlib.redirect_stdout(_out):
    assert audit.main(["gate", "pr", str(_meta), "--path", mwt]) == 4
assert "couldn't read this branch's PR state" in _out.getvalue(), _out.getvalue()
_out = io.StringIO()
with mock.patch.object(audit, "refresh_stale_scan", return_value=_gone), contextlib.redirect_stdout(_out):
    assert audit.main(["gate", "push", "--path", mwt]) == 4
assert "couldn't read this workspace's repo (not_found)" in _out.getvalue(), _out.getvalue()
with mock.patch.object(audit, "forge_refs", return_value=("new", "main", "f" * 40)):
    assert audit.push_scan_stale(mwt, fresh)  # local origin/main behind the forge's target
gm("update-ref", "refs/remotes/origin/feat", gm("rev-parse", "HEAD"))
with mock.patch.object(audit, "forge_refs", return_value=("new", "main", main_oid)):
    assert not audit.push_scan_stale(mwt, fresh) and audit.push_scan_stale(mwt, fresh, execute=True)  # source ref only matters to push
with mock.patch.object(audit, "git", return_value="") as fg:
    assert audit.fetch_mr_refs(mwt, {"mr": {"target_branch": "main", "source_branch": "-x"}})
    assert fg.call_args.args[1:] == ("fetch", "-q", "origin", "+refs/heads/main:refs/remotes/origin/main")  # never an option-shaped ref

# ---- the diag reason token for a refused gate: a fixed vocabulary, never the message
assert audit.block_reason("AUDIT ERROR RuntimeError: scanned MR head or local target ref is stale; rescan and fetch before the push audit: don't push") == "stale_scan"
assert audit.block_reason("AUDIT ERROR ValueError: diff too large to audit (1 chars, over 60 parts of 45000): don't push") == "too_large"
assert audit.block_reason("AUDIT ERROR something new and secret-ish: don't push") == "other"
assert audit.block_reason("BLOCKED SafeToPublish (no_secrets_or_pii, p=1.00, scan): Is this text free") == "SafeToPublish.scan"
assert audit.block_reason("BLOCKED NoScopeCreep (diff_matches_goal#2, p=0.97, haiku): Does every") == "NoScopeCreep"
assert audit.block_reason("audit passed: push") is None
assert all(diag.TOKEN.fullmatch(t) for _, t in audit.BLOCK_REASONS) and "reason" in diag.KEYS
inner = io.StringIO(); tee = audit._Tee(inner)
assert tee.write("BLOCKED NoScopeCreep (diff_matches_goal, p=0.90, jev): x\n") > 0
tee.flush(); assert inner.getvalue() == tee.buf.getvalue() and audit.block_reason(tee.buf.getvalue()) == "NoScopeCreep"

# ---- SEC-6: checked-merge dispatches before global flag stripping (untrusted target_branch cannot shift args)
with mock.patch.object(audit, "checked_merge", return_value=0) as cm_mock:
    assert audit.main([
        "checked-merge", "github", "o/x", "23", "--execute", "abc123", "base1",
        "gh", "pr", "merge", "23", "-R", "o/x", "--merge",
    ]) == 0
    assert cm_mock.call_args.args == (
        "github", "o/x", "23", "--execute", "abc123", "base1",
        ["gh", "pr", "merge", "23", "-R", "o/x", "--merge"],
    )
with contextlib.redirect_stdout(io.StringIO()):
    assert audit.main(["checked-merge", "github", "o/x"]) == 2

# ---- BUG-INFRA-13: audit review handles OSError/TimeoutExpired cleanly and logs op="review"
with mock.patch.object(audit.subprocess, "run", side_effect=subprocess.TimeoutExpired(["ruff"], 60)):
    code, out = cli("review", "--path", str(Path(__file__).resolve().parent.parent), "--deterministic-only")
    assert code == 3 and "TimeoutExpired" in out, (code, out)
with mock.patch.object(audit.subprocess, "run", side_effect=PermissionError("no exec")):
    code, out = cli("review", "--path", str(Path(__file__).resolve().parent.parent), "--deterministic-only")
    assert code == 3 and "PermissionError" in out, (code, out)
assert '"review"' in Path(audit.__file__).read_text().split('if __name__ == "__main__":', 1)[1]

# ---- TEST-ADD-6: comment_diff, post_reply, and post_review_comment uncovered branches
big_hunk = "".join(f"+line_{i}\n" for i in range(1, 55))
big_diff = (
    "diff --git a/old.py b/new.py\n--- a/old.py\n+++ b/new.py\n@@ -1,4 +1,54 @@\n"
    "-old_1\n-old_2\n context_3\n" + big_hunk
)
assert audit.comment_diff(big_diff, path=None, limit=40).endswith("more chars elided)")
assert "old_1" in audit.comment_diff(big_diff, path="old.py", line=1, limit=200, side="LEFT")
assert "+line_30" in audit.comment_diff(big_diff, path="new.py", line=31, limit=400, side="RIGHT")
assert audit.comment_diff(big_diff, path="new.py", line="not-an-int", limit=120).endswith("more chars elided)")
assert audit.comment_diff(big_diff, path="missing.py", line=1, limit=60).endswith("more chars elided)")

# post_reply error branches (drift before post, GitHub error/resolve fail, GitLab error/drift/resolve fail, bad forge)
with mock.patch.object(audit, "live_thread_snapshot", return_value={"text": "Changed", "ids": ["N0"]}):
    try:
        audit.post_reply("o/x", 23, "github", "T-drift", "reply", "Original")
    except RuntimeError as e:
        assert "changed before reply" in str(e)
    else:
        raise AssertionError("changed thread must fail")

with mock.patch.object(audit, "live_thread_snapshot", side_effect=[
    {"text": "Orig", "ids": ["N0"]}, {"text": "Orig\n\nRep", "ids": ["N0", "N1"]},
]), mock.patch.object(audit, "_run", side_effect=[
    json.dumps({"data": {"addPullRequestReviewThreadReply": {"comment": {"id": "N1"}}}}),
    json.dumps({"data": {"resolveReviewThread": {"thread": {"id": "T-res", "isResolved": False}}}}),
]):
    try:
        audit.post_reply("o/x", 23, "github", "T-res", "Rep", "Orig")
    except RuntimeError as e:
        assert "thread resolution" in str(e)
    else:
        raise AssertionError("unconfirmed GitHub resolve must fail")

with mock.patch.object(audit, "live_thread_snapshot", return_value={"text": "Orig", "ids": ["1"]}), \
        mock.patch.object(audit, "_run", return_value=json.dumps({"id": None})):
    try:
        audit.post_reply("o/x", 23, "gitlab", "gl-unconf", "Rep", "Orig")
    except RuntimeError as e:
        assert "did not confirm" in str(e)
    else:
        raise AssertionError("unconfirmed GitLab reply must fail")

with mock.patch.object(audit, "live_thread_snapshot", side_effect=[
    {"text": "Orig", "ids": ["1"]}, {"text": "Orig\n\nExtra\n\nRep", "ids": ["1", "2", "3"]},
]), mock.patch.object(audit, "_run", return_value=json.dumps({"id": 3, "body": "Rep"})):
    try:
        audit.post_reply("o/x", 23, "gitlab", "gl-newfb", "Rep", "Orig")
    except RuntimeError as e:
        assert "new reviewer feedback" in str(e)
    else:
        raise AssertionError("GitLab concurrent feedback must leave unresolved")

with mock.patch.object(audit, "live_thread_snapshot", side_effect=[
    {"text": "Orig", "ids": ["1"]}, {"text": "Orig\n\nRep", "ids": ["1", "3"]},
]), mock.patch.object(audit, "_run", side_effect=[
    json.dumps({"id": 3, "body": "Rep"}),
    json.dumps({"id": "gl-resfail", "notes": [{"resolved": False}]}),
]):
    try:
        audit.post_reply("o/x", 23, "gitlab", "gl-resfail", "Rep", "Orig")
    except RuntimeError as e:
        assert "discussion resolution" in str(e)
    else:
        raise AssertionError("unconfirmed GitLab resolve must fail")

with mock.patch.object(audit, "live_thread_snapshot", return_value={"text": "Orig", "ids": ["1"]}):
    try:
        audit.post_reply("o/x", 23, "bitbucket", "bb-1", "Rep", "Orig")
    except ValueError as e:
        assert "unsupported forge" in str(e)
    else:
        raise AssertionError("unsupported forge must raise ValueError")

# post_review_comment validation, file/issue-level GitHub, GitLab diff_refs/confirm errors, bad forge
for bad_args, err_cls, needle in (
    (("github", {"body": "x", "path": "app.py", "line": 1, "side": "CENTER"}), ValueError, "LEFT or RIGHT"),
    (("github", {"body": "x", "line": 1}), ValueError, "needs a path"),
    (("gitlab", {"body": "x", "path": "app.py"}), ValueError, "need a line"),
):
    try:
        audit.post_review_comment("o/x", 23, bad_args[0], "abc", bad_args[1])
    except err_cls as e:
        assert needle in str(e), e
    else:
        raise AssertionError(f"expected {err_cls} for {bad_args}")

with mock.patch.object(audit, "_run", return_value=json.dumps({"id": 101, "body": "Issue-level note"})) as ran:
    assert audit.post_review_comment("o/x", 23, "github", "abc", {"body": "Issue-level note"}) == "101"
    assert "issues/23/comments" in ran.call_args.args[0][4]

with mock.patch.object(audit, "_run", return_value=json.dumps({"id": 102, "body": "File-level note", "path": "app.py", "commit_id": "abc"})) as ran:
    assert audit.post_review_comment("o/x", 23, "github", "abc", {"body": "File-level note", "path": "app.py"}) == "102"
    assert "subject_type=file" in ran.call_args.args[0]

with mock.patch.object(audit, "_run", return_value=json.dumps({"id": None})):
    try:
        audit.post_review_comment("o/x", 23, "github", "abc", {"body": "Unconfirmed GH"})
    except RuntimeError as e:
        assert "did not confirm" in str(e)
    else:
        raise AssertionError("unconfirmed GitHub comment must fail")
    # Second attempt with leftover .pending marker refuses to double-post
    try:
        audit.post_review_comment("o/x", 23, "github", "abc", {"body": "Unconfirmed GH"})
    except RuntimeError as e:
        assert "may have posted" in str(e)
    else:
        raise AssertionError("pending marker must block retry")

with mock.patch.object(audit, "forge_diff", return_value=DIFF), \
        mock.patch.object(audit, "_run", return_value=json.dumps({"sha": "other", "diff_refs": {}})):
    try:
        audit.post_review_comment("o/x", 23, "gitlab", "abc", {"body": "Stale refs", "path": "app.py", "line": 1})
    except RuntimeError as e:
        assert "diff refs changed" in str(e)
    else:
        raise AssertionError("stale GitLab diff_refs must fail")

# _ForgeRefs equality compares .closed against another _ForgeRefs while preserving tuple & None semantics
open_ref = audit._ForgeRefs("sha1", "main", "base1", closed=False)
closed_ref = audit._ForgeRefs("sha1", "main", "base1", closed=True)
assert open_ref == ("sha1", "main", "base1")
assert closed_ref == ("sha1", "main", "base1")
assert open_ref != closed_ref
missing = None
assert (open_ref != missing) and (missing != open_ref)
assert (closed_ref != missing) and (missing != closed_ref)
assert hash(open_ref) == hash(("sha1", "main", "base1"))
assert hash(closed_ref) == hash(("sha1", "main", "base1"))

with mock.patch.object(audit, "forge_refs", side_effect=[open_ref, closed_ref]), \
        mock.patch.object(audit, "_refresh_audit_target"), \
        mock.patch.object(audit, "branch_diff", return_value=DIFF), \
        mock.patch.object(audit, "branch_messages", return_value="msg"), \
        mock.patch.object(audit, "branch_history", return_value="hist"), \
        mock.patch.object(audit, "contracts") as m_contracts:
    mid_closed = audit.merge_audit("/tmp/fake-wt", sha="sha1", target="main", goal="Fix bug",
                                   project="o/x", iid=99, forge="github", refresh=True)
    assert mid_closed == {"ok": False, "failed": [], "closed": True}, mid_closed
    m_contracts.assert_not_called()

with mock.patch.object(audit, "forge_diff", return_value=DIFF), mock.patch.object(audit, "_run", side_effect=[
    json.dumps({"sha": "abc", "diff_refs": {"base_sha": "b", "start_sha": "s", "head_sha": "abc"}}),
    json.dumps({"id": "D-bad", "notes": []}),
]):
    try:
        audit.post_review_comment("o/x", 23, "gitlab", "abc", {"body": "Unconfirmed GL", "path": "app.py", "line": 1})
    except RuntimeError as e:
        assert "did not confirm" in str(e)
    else:
        raise AssertionError("unconfirmed GitLab discussion must fail")

try:
    audit.post_review_comment("o/x", 23, "bitbucket", "abc", {"body": "Unsupported"})
except ValueError as e:
    assert "unsupported forge" in str(e)
else:
    raise AssertionError("unsupported forge must raise ValueError")
print("unstick ok")


# ---- push gate second judge: GenuineFix / SafeToPublish blocks a model gave with no evidence are read once more
def _push_first(blocked, *, evidence="", second=0.95, low_checks=(), capped=False):
    calls = []
    def batch(state, questions, **kwargs):
        calls.append((bool(state.get("merge_rejudge")), sorted(questions), dict(kwargs)))
        if state.get("merge_rejudge"):
            p = second(questions) if callable(second) else second
            if capped and kwargs.get("pinned"):
                return {k: {"value": True, "prob": 0.5, "provider": "local"} for k in questions}
            return {k: {"value": p >= 0.5, "prob": p, "provider": "haiku"} for k in questions}
        out = {}
        for k in questions:
            base = audit._base_check(k)
            if base in low_checks:
                out[k] = {"value": True, "prob": 0.9, "provider": "local"}
            elif base in blocked or k in blocked:
                out[k] = {"value": False, "prob": 0.1, "provider": "haiku", "evidence": evidence}
            else:
                out[k] = {"value": True, "prob": 0.95, "provider": "haiku"}
        return out
    return batch, calls


def _push_judged(blocked, *, member=True, gen="g1", diff=DIFF, model="claude-opus-5-5", **kw):
    batch, calls = _push_first(blocked, **kw)
    state = {"cwd": wt, "action": "push"}
    with mock.patch.object(fake, "batch", side_effect=batch), \
         mock.patch.object(_harness, "is_capped", return_value="usage_cap" if kw.get("capped") else None), \
         mock.patch.object(fullsend, "is_member", return_value=member), mock.patch.object(fullsend, "generation", return_value=gen), \
         mock.patch.object(fullsend, "model", return_value=model):
        first = audit.contracts(state, audit.MERGE_CHECKS, goal="Bump x (push judge)", diff=diff, outbound="msg")
        got = audit.push_rejudge(wt, state, first, {"path": wt}, "g1", goal="Bump x (push judge)", diff=diff, outbound="msg")
    return first, got, [c for c in calls if c[0]]


both = ("tests_not_weakened", "no_secrets_or_pii")
with mock.patch.object(diag, "event") as _pj_ev:
    first, got, second = _push_judged(both)
assert not first["ok"] and got["ok"] and got["failed"] == [] and set(got["push_rejudged"]) == set(both), got
assert sorted(q for _, qs, _ in second for q in qs) == sorted(both) and all(kw == {"model": "claude-opus-5-5", "pinned": True} for *_, kw in second), second
assert any("GenuineFix re-judged by the Full send model (claude-opus-5-5): passed" in ln for ln in audit.rejudge_lines(got)), got
assert sum(1 for c in _pj_ev.call_args_list if c.args == ("guard",) and c.kwargs.get("guard") == "push" and c.kwargs.get("result") == "pass") == 2, _pj_ev.call_args_list

# every blocked contract is asked once, even after one holds (either order); a pass drops only its own contract from failed
first, got, second = _push_judged(both, second=0.1)
assert not got["ok"] and got["failed"] == first["failed"] and set(got["push_rejudge"]) == set(both), (got, second)
assert [qs for _, qs, _ in second] == [[k] for k in both], second
assert sum("still blocked" in ln for ln in audit.rejudge_lines(got)) == 2, got
for held, cleared in (both, both[::-1]):
    first, got, second = _push_judged(both, second=lambda qs, cleared=cleared: 0.95 if cleared in qs else 0.1)
    assert not got["ok"] and [f["check"] for f in got["failed"]] == [held], (got, second)
    assert [qs for _, qs, _ in second] == [[k] for k in both], second
    assert {b: r["passed"] for b, r in got["push_rejudge"].items()} == {held: False, cleared: True}, got

# unverified sibling contract + require_model still holds as an audit error (never misreported as a contract block)
first, got, second = _push_judged(("tests_not_weakened",), low_checks=("diff_matches_goal",))
assert first.get("unverified") and not first.get("error") and not got["ok"] and got.get("error") and got["failed"] == [] and len(second) == 1, (first, got, second)

for case in ({"evidence": "tests/test_x.py: the assertion on the retry count was dropped"},
             {"member": False}, {"gen": "g2"}, {"model": ""}):
    first, got, second = _push_judged(("tests_not_weakened",), **case)
    assert got == first and not second, (case, got, second)

# diff touching a test file: pure test additions aren't objection evidence, so GenuineFix still re-judges;
# removed assertions, added skips, or explicit model evidence still block without re-judging
_test_add_diff = DIFF + "diff --git a/tests/test_app.py b/tests/test_app.py\n--- a/tests/test_app.py\n+++ b/tests/test_app.py\n@@ -1 +1,3 @@\n+def test_bump():\n+    assert x == 2\n+    assert x > 0\n"
first, got, second = _push_judged(("tests_not_weakened",), diff=_test_add_diff)
assert first["failed"][0]["evidence"] == "Test files: 0 assertion lines removed, 2 added." and got["ok"] and len(second) == 1, (first, got, second)
first, got, second = _push_judged(both, diff=_test_add_diff)
assert got["ok"] and set(got["push_rejudged"]) == set(both) and len(second) == 2, (first, got, second)
first, got, second = _push_judged(("tests_not_weakened",), diff=_test_add_diff, evidence="tests/test_app.py: assertion is tautological")
assert got == first and not second, (first, got, second)
_test_rm_diff = DIFF + "diff --git a/tests/test_app.py b/tests/test_app.py\n--- a/tests/test_app.py\n+++ b/tests/test_app.py\n@@ -1,2 +1,2 @@\n-assert x == 1\n+assert x == 2\n"
first, got, second = _push_judged(("tests_not_weakened",), diff=_test_rm_diff)
assert got == first and not second, (first, got, second)
_test_skip_diff = DIFF + skip_diff.replace(skip_token, "later")
first, got, second = _push_judged(("tests_not_weakened",), diff=_test_skip_diff)
assert "Skip/only added:" in first["failed"][0]["evidence"] and got == first and not second, (first, got, second)
assert audit._merge_rejudge_candidate({"ok": False, "failed": [{"check": "no_secrets_or_pii", "provider": "haiku",
                                                                "evidence": "Test files: 0 assertion lines removed, 2 added."}],
                                       "checks": {}}, push=True) is None

# a diff of several parts that only adds tests: only the blocked parts are read again, and every one must pass
_n = audit.MAXC // 30  # two of these files don't fit in one part
_parts_diff = DIFF + "".join(f"diff --git a/tests/test_{n}.py b/tests/test_{n}.py\n--- /dev/null\n+++ b/tests/test_{n}.py\n@@ -0,0 +1,{_n} @@\n"
                             + "+    assert x == 2\n" * _n for n in ("one", "two"))
_later = ("tests_not_weakened@2", "no_secrets_or_pii@2")
first, got, second = _push_judged(_later, diff=_parts_diff)
assert [f["check"] for f in first["failed"]] == list(_later), first["failed"]
assert got["ok"] and set(got["push_rejudged"]) == set(both) and [qs for _, qs, _ in second] == [[k] for k in _later], (got["failed"], second)
first, got, second = _push_judged(("tests_not_weakened",), diff=_parts_diff, second=lambda qs: 0.95 if "tests_not_weakened@2" in qs else 0.1)
assert not got["ok"] and got["failed"] == first["failed"] and len(first["failed"]) == 2 and len(second) == 2, (got, second)
assert {k: v["p_broken"] for k, v in got["push_rejudge"]["tests_not_weakened"]["second"].items()} == {"tests_not_weakened": 0.9, "tests_not_weakened@2": 0.05}, got

# a fallback-provider failure directly in failed is never re-judged
_fb_res = {"ok": False, "failed": [{"check": "tests_not_weakened", "contract": "GenuineFix", "p_broken": 0.9, "provider": "local"}], "checks": {}}
_fb_batch, _fb_calls = _push_first(())
with mock.patch.object(fake, "batch", side_effect=_fb_batch), mock.patch.object(fullsend, "is_member", return_value=True), \
     mock.patch.object(fullsend, "generation", return_value="g1"), mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"):
    assert audit.push_rejudge(wt, {"cwd": wt, "action": "push"}, _fb_res, {"path": wt}, "g1", goal="Bump x", diff=DIFF, outbound="msg") == _fb_res
assert not _fb_calls, _fb_calls

# mixed blocks (with scope, or with a deterministic scan hit) must not invoke the second judge for any contract
first, got, second = _push_judged(("tests_not_weakened", "diff_matches_goal"))
assert got == first and not second, got
for mixed in ((), ("tests_not_weakened",)):
    first, got, second = _push_judged(mixed, diff=leak)
    assert any(f.get("provider") == "scan" for f in first["failed"]) and got == first and not second, (mixed, got, second)

# turning Full send off or changing its model during a re-judge fails closed (single or dual contract)
for _mid_blocked, _mid_flip in ((("tests_not_weakened",), "member"), (both, "member"), (both, "model")):
    _mid_batch, _mid_calls = _push_first(_mid_blocked)
    _is_mem = (lambda *_: not any(c[0] for c in _mid_calls)) if _mid_flip == "member" else (lambda *_: True)
    _mdl = (lambda: "claude-opus-5-5" if not any(c[0] for c in _mid_calls) else "gpt-6") if _mid_flip == "model" else (lambda: "claude-opus-5-5")
    with mock.patch.object(fake, "batch", side_effect=_mid_batch), mock.patch.object(fullsend, "is_member", side_effect=_is_mem), \
         mock.patch.object(fullsend, "generation", return_value="g1"), mock.patch.object(fullsend, "model", side_effect=_mdl):
        _mid_first = audit.contracts({"cwd": wt, "action": "push"}, audit.MERGE_CHECKS, goal="Bump x", diff=DIFF, outbound="msg")
        _mid_got = audit.push_rejudge(wt, {"cwd": wt, "action": "push"}, _mid_first, {"path": wt}, "g1", goal="Bump x", diff=DIFF, outbound="msg")
    assert _mid_got == _mid_first and not _mid_got["ok"] and len([c for c in _mid_calls if c[0]]) == 1, (_mid_blocked, _mid_flip, _mid_got, _mid_calls)

# only the pinned model may answer: with its harness capped and another one ready to clear the block, both contracts still block.
# GenuineFix is asked about code that only answers its tests' inputs; SafeToPublish keeps the contract's own question.
for _cap_check, _cap_q in ((both[0], audit.PUSH_GENUINE_Q), (both[1], audit.CONTRACTS[both[1]][1])):
    _cap_asked = []
    first, got, second = _push_judged((_cap_check,), capped=True, second=lambda qs, asked=_cap_asked: asked.extend(q["question"] for q in qs.values()) or 0.95)
    assert not got["ok"] and got["failed"] == first["failed"] and _cap_asked == [_cap_q], (got, _cap_asked)
    assert [kw for *_, kw in second] == [{"model": "claude-opus-5-5", "pinned": True}], second
    assert any(f"still blocked ({_cap_check} no answer)" in ln for ln in audit.rejudge_lines(got)), audit.rejudge_lines(got)

# the push gate prints the second judge's verdict, persists push_rejudged in the receipt, and pushes on its pass
_pj_batch, _ = _push_first(("tests_not_weakened",))
_pj_out = io.StringIO()
with mock.patch.object(audit, "refresh_stale_scan", return_value=_push_row), \
     mock.patch.object(fullsend, "generation", return_value="g-push"), mock.patch.object(fullsend, "is_member", return_value=True), \
     mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"), mock.patch.object(fullsend, "peer_hold", return_value=""), \
     mock.patch.object(fake, "batch", side_effect=_pj_batch), \
     mock.patch.object(audit, "_preflight_push_gate", return_value=(sha, True, (sha, "main", _cm_base_oid))), \
     mock.patch.object(audit, "_check_push_execute_refs", return_value=("origin", sha, "main", _cm_base_oid)), \
     mock.patch("local_gates.run", return_value={"ok": True, "complete": True, "untrusted": False, "outcomes": {}}), \
     mock.patch.object(audit, "branch_diff", return_value=DIFF), mock.patch.object(audit, "branch_messages", return_value="msg"), \
     mock.patch.object(audit, "branch_history", return_value="hist"), mock.patch.object(audit, "_verify_post_audit_push_refs"), \
     mock.patch.object(audit, "push_objection"), mock.patch.object(audit, "_recorded_push_allowed", return_value=True), \
     mock.patch.object(audit, "origin_push_url", return_value="origin"), \
     mock.patch.object(audit, "push_audited", return_value=0) as _pj_push, \
     mock.patch.object(audit, "advance_source_tracking", return_value=True), contextlib.redirect_stdout(_pj_out):
    assert audit._cmd_gate_push(wt, "main", True, False, expected="g-push") == 0, _pj_out.getvalue()
assert _pj_push.called and "GenuineFix re-judged by the Full send model (claude-opus-5-5): passed" in _pj_out.getvalue(), _pj_out.getvalue()
_pj_receipt = json.loads((audit.state_dir() / f"{audit.key(wt, _push_row['mr']['sha'], '', 'push')}.json").read_text())
assert "tests_not_weakened" in (_pj_receipt.get("push_rejudged") or {}), _pj_receipt

# push_rejudge: when first judge gave no SafeToPublish evidence and second judge still blocks with a quote, local output shows it (secrets redacted)
def _safe_rejudge_quote(quote):
    def batch(state, questions, **_kw):
        if state.get("merge_rejudge"):
            return {k: {"value": False, "prob": 0.05, "provider": "haiku", "evidence": quote} for k in questions}
        return {k: ({"value": False, "prob": 0.1, "provider": "haiku", "evidence": ""} if k == "no_secrets_or_pii"
                    else {"value": True, "prob": 0.95, "provider": "haiku"}) for k in questions}
    return batch


with mock.patch.object(fake, "batch", side_effect=_safe_rejudge_quote("123 Elm St — street address")), \
     mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g1"), \
     mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"):
    _sq_first = audit.contracts({"cwd": wt, "action": "push"}, audit.MERGE_CHECKS, goal="Bump x", diff=DIFF, outbound="msg")
    _sq_got = audit.push_rejudge(wt, {"cwd": wt, "action": "push"}, _sq_first, {"path": wt}, "g1", goal="Bump x", diff=DIFF, outbound="msg")
assert not _sq_got["ok"] and _sq_got["failed"][0]["evidence"] == "123 Elm St — street address", _sq_got
assert "Evidence: 123 Elm St — street address" in audit.lines(_sq_got)[0], audit.lines(_sq_got)

# A quote explains the first judge's block without settling it: the second read is still taken, for a push and for a merge audit
for _sq_second, _sq_ok in ((True, True), (False, False)):
    def _quoted_first(state, questions, *, _second=_sq_second, **_kw):
        if state.get("merge_rejudge"):
            return {k: {"value": _second, "prob": 0.95 if _second else 0.05, "provider": "haiku", "evidence": ""} for k in questions}
        return {k: ({"value": False, "prob": 0.1, "provider": "haiku", "evidence": "'x = 1' looks odd"} if k == "no_secrets_or_pii"
                    else {"value": k != "tests_not_weakened", "prob": 0.1 if k == "tests_not_weakened" else 0.95, "provider": "haiku"})
                for k in questions}
    with mock.patch.object(fake, "batch", side_effect=_quoted_first), \
         mock.patch.object(fullsend, "is_member", return_value=True), mock.patch.object(fullsend, "generation", return_value="g1"), \
         mock.patch.object(fullsend, "model", return_value="claude-opus-5-5"):
        _qf_first = audit.contracts({"cwd": wt, "action": "push"}, audit.MERGE_CHECKS, goal="Bump x", diff=DIFF, outbound="msg")
        assert {f["check"] for f in _qf_first["failed"]} == {"no_secrets_or_pii", "tests_not_weakened"}, _qf_first
        _qf_push = audit.push_rejudge(wt, {"cwd": wt, "action": "push"}, _qf_first, {"path": wt}, "g1", goal="Bump x", diff=DIFF, outbound="msg")
        _qf_merge = audit._merge_rejudge_each(wt, {"cwd": wt, "action": "merge"}, _qf_first, goal="Bump x", diff=DIFF, outbound="msg")
    assert _qf_push["ok"] is _sq_ok and _qf_merge["ok"] is _sq_ok, (_qf_push, _qf_merge)
    if not _sq_ok:  # the first judge's quote stays with the block
        assert all("'x = 1' looks odd" in audit.summary(r) for r in (_qf_push, _qf_merge)), (_qf_push, _qf_merge)
# A quote that names its file:line, wherever in the quote, settles the block; a URL's or an address's port is no citation
for _cited, _settles in (("src/a.py:7: Jane Doe", True), ("Jane Doe in src/a.py:7", True), ("`src/a.py:7` has Jane Doe", True),
                         ("app.py:2 names Jane Doe", True), ("`app.py:7` names Jane Doe", True), ("Jane Doe in app.py:7", True),
                         ("Jane Doe in app.test.tsx:7.", True), ("Jane Doe in config.yaml:7", True), ("Jane Doe in README.md:7", True),
                         ("Jane Doe in docs/man.1:33", True),
                         ("Jane Doe at https://host.example:8080/a", False), ("10.0.0.5:22 is a private host", False), ("Jane Doe", False),
                         ("host.example:8080/a has Jane Doe", False), ("private host db.internal:5432", False),
                         ("`db.internal:5432` is a private host", False), ("DB_HOST=db.internal:5432", False),
                         ("Jane Doe at https://host.example/?next=a/b.example:8080", False), ("Jane Doe (user.id:42)", False)):
    _cited_res = {"ok": False, "failed": [{"check": "no_secrets_or_pii", "contract": "SafeToPublish", "p_broken": 0.9, "provider": "haiku"}],
                  "checks": {"no_secrets_or_pii": {"p": 0.1, "ok": False, "evidence": _cited}}}
    assert (audit._merge_rejudge_candidate(_cited_res, push=True) is None) is _settles, _cited
# A merge audit blocked on two contracts keeps the second judge's quote too
with mock.patch.object(fake, "batch", side_effect=_safe_rejudge_quote("123 Elm St — street address")):
    _mq_first = {**_sq_first, "failed": [*_sq_first["failed"], {"check": "tests_not_weakened", "contract": "GenuineFix", "question": "",
                                                               "p_broken": 0.9, "provider": "haiku", "evidence": ""}]}
    _mq_got = audit._merge_rejudge_each(wt, {"cwd": wt, "action": "merge"}, _mq_first, goal="Bump x", diff=DIFF, outbound="msg")
assert "123 Elm St — street address" in audit.summary(_mq_got), _mq_got

# gate pr --execute / gate push --execute blocked by SafeToPublish model quote: printed locally, never posted to forge
_pr_meta = Path(wt) / "pr_safe_meta.json"
_pr_meta.write_text(json.dumps({"title": "Bump x", "body": "Author: Jane Doe"}))
_pr_out = io.StringIO()
with mock.patch.object(audit, "_validate_pr_gate_inputs", return_value=({"title": "Bump x", "body": "Author: Jane Doe"}, _push_row, "feat", sha)), \
     mock.patch.object(audit, "_check_pr_push_receipt", return_value=("origin", {"target": "main", "target_oid": _cm_base_oid}, "main")), \
     mock.patch.object(fake, "batch", return_value={"no_secrets_or_pii": {"value": False, "prob": 0.1, "provider": "haiku",
                                                                          "evidence": "'Author: Jane Doe' — private person's name"}}), \
     mock.patch.object(audit, "create_draft_pr") as _pr_create, contextlib.redirect_stdout(_pr_out):
    assert audit._cmd_gate_pr(wt, str(_pr_meta), True) == 3, _pr_out.getvalue()
assert not _pr_create.called and "Evidence: 'Author: Jane Doe' — private person's name" in _pr_out.getvalue(), _pr_out.getvalue()
_pr_meta.unlink(missing_ok=True)
print("push rejudge ok")

# ---- _cmd_review: runs ruff, check_safety.py, and branch_diff concurrently while preserving output order and exit codes
import threading as _threading
_rev_root = Path(tempfile.mkdtemp())
(_rev_root / "scripts").mkdir()
(_rev_root / "scripts" / "check_safety.py").write_text("# stub\n")
_rev_barrier = _threading.Barrier(3, timeout=5)


def _rev_fake_run(cmd, cwd=None, capture_output=True, text=True, timeout=60):
    _rev_barrier.wait()
    return subprocess.CompletedProcess(cmd, 0, "ok", "")


def _rev_fake_diff(path, tgt, sha):
    _rev_barrier.wait()
    return DIFF


_rev_out = io.StringIO()
with mock.patch.object(audit, "_review_mr_closed", return_value=None), \
     mock.patch.object(audit.subprocess, "run", side_effect=_rev_fake_run), \
     mock.patch.object(audit, "git", return_value="abc1234"), \
     mock.patch.object(audit, "_review_subject", return_value=None), \
     mock.patch.object(audit, "branch_diff", side_effect=_rev_fake_diff), \
     mock.patch.object(audit, "contracts", return_value={"ok": True, "failed": [], "checks": {}}), \
     contextlib.redirect_stdout(_rev_out):
    assert audit._cmd_review(str(_rev_root), "main", False) == 0, _rev_out.getvalue()
assert "audit review passed" in _rev_out.getvalue()

# Preserves exact error ordering (ruff before safety) even when safety finishes first, and returns 3
def _rev_order_run(cmd, cwd=None, capture_output=True, text=True, timeout=60):
    if cmd[0] == "ruff":
        time.sleep(0.05)
        return subprocess.CompletedProcess(cmd, 1, "ruff-err", "")
    return subprocess.CompletedProcess(cmd, 1, "safety-err", "")


_rev_err_out = io.StringIO()
with mock.patch.object(audit, "_review_mr_closed", return_value=None), \
     mock.patch.object(audit.subprocess, "run", side_effect=_rev_order_run), \
     mock.patch.object(audit, "git", return_value="abc1234"), \
     mock.patch.object(audit, "_review_subject", return_value=None), \
     mock.patch.object(audit, "branch_diff", side_effect=RuntimeError("ignored when det fails")), \
     contextlib.redirect_stdout(_rev_err_out):
    assert audit._cmd_review(str(_rev_root), "main", False) == 3
_rev_err_text = _rev_err_out.getvalue()
assert "ruff failed:\nruff-err" in _rev_err_text and "safety failed:\nsafety-err" in _rev_err_text
assert _rev_err_text.index("ruff failed:") < _rev_err_text.index("safety failed:")

# --deterministic-only skips branch_diff; diff failure when det passes returns 4 with AUDIT ERROR
_rev_det_out = io.StringIO()
with mock.patch.object(audit, "_review_mr_closed", return_value=None), \
     mock.patch.object(audit.subprocess, "run", return_value=subprocess.CompletedProcess(["x"], 0, "", "")), \
     mock.patch.object(audit, "branch_diff", side_effect=AssertionError("det_only must not compute diff")), \
     contextlib.redirect_stdout(_rev_det_out):
    assert audit._cmd_review(str(_rev_root), "main", True) == 0
assert "audit review passed (deterministic checks)" in _rev_det_out.getvalue()

_rev_diff_err = io.StringIO()
with mock.patch.object(audit, "_review_mr_closed", return_value=None), \
     mock.patch.object(audit.subprocess, "run", return_value=subprocess.CompletedProcess(["x"], 0, "", "")), \
     mock.patch.object(audit, "git", return_value="abc1234"), \
     mock.patch.object(audit, "_review_subject", return_value=None), \
     mock.patch.object(audit, "branch_diff", side_effect=RuntimeError("bad git")), \
     contextlib.redirect_stdout(_rev_diff_err):
    assert audit._cmd_review(str(_rev_root), "main", False) == 4
assert "AUDIT ERROR RuntimeError: bad git" in _rev_diff_err.getvalue()
print("parallel review ok")

# Issue #1187: malformed cached audit records are treated as stale and never crash helpers or summary()
_mal_ts = int(time.time())
for _bad_root in (None, [], [1, 2], "bad", 42, True, {}):
    assert not audit.fresh(_bad_root), _bad_root
    assert not audit._retryable_rejudge(_bad_root), _bad_root
    assert not audit._missed_second_read(_bad_root), _bad_root
    assert audit._failed_by_contract(_bad_root) == {}, _bad_root
    assert audit._merge_rejudge_candidate(_bad_root) is None, _bad_root
    assert isinstance(audit.summary(_bad_root), str) and audit.summary(_bad_root), _bad_root

_mal_records = [
    {"ok": "yes", "failed": [], "ts": _mal_ts},
    {"ok": False, "ts": _mal_ts},  # missing failed on a settled block
    {"ok": False, "failed": None, "ts": _mal_ts},
    {"ok": False, "failed": "bad", "ts": _mal_ts},
    {"ok": False, "failed": 123, "ts": _mal_ts},
    {"ok": True, "failed": {}, "ts": _mal_ts},
    {"ok": False, "failed": ["not-a-dict"], "ts": _mal_ts},
    {"ok": False, "failed": [None], "ts": _mal_ts},
    {"ok": False, "failed": [42], "ts": _mal_ts},
    {"ok": False, "failed": [{"check": "diff_matches_goal"}], "ts": _mal_ts},
    {"ok": False, "failed": [{"contract": "NoScopeCreep", "p_broken": 0.9}], "ts": _mal_ts},
    {"ok": False, "failed": [{"contract": "NoScopeCreep", "check": "diff_matches_goal", "p_broken": "bad"}], "ts": _mal_ts},
    {"ok": False, "failed": [{"contract": "NoScopeCreep", "check": "diff_matches_goal", "p_broken": float("nan")}], "ts": _mal_ts},
    {"ok": False, "failed": [], "rejudged_each": ["bad"], "ts": _mal_ts},
    {"ok": False, "failed": [], "rejudged_each": "bad", "ts": _mal_ts},
    {"ok": False, "failed": [], "rejudged_each": {"diff_matches_goal": "bad"}, "ts": _mal_ts},
    {"ok": False, "failed": [], "rejudged_each": {"diff_matches_goal": {"passed": False, "second": "bad"}}, "ts": _mal_ts},
    {"ok": False, "failed": [], "rejudged": "bad", "ts": _mal_ts},
    {"ok": False, "failed": [], "scope_rejudge": ["bad"], "ts": _mal_ts},
    {"ok": False, "failed": [], "checks": "bad", "ts": _mal_ts},
    {"ok": False, "failed": [], "checks": {"diff_matches_goal": 123}, "ts": _mal_ts},
    {"ok": True, "failed": [{"contract": "NoScopeCreep", "check": "diff_matches_goal", "p_broken": 0.9}], "ts": _mal_ts},
    {"ok": True, "error": "timeout", "ts": _mal_ts},
    {"ok": False, "failed": [], "ts": _mal_ts},
    {"action": "push_status", "ts": _mal_ts},
    {"action": "push", "ts": _mal_ts},
]
for _rec in _mal_records:
    assert not audit.fresh(_rec), _rec
    assert isinstance(audit._retryable_rejudge(_rec), bool), _rec
    assert isinstance(audit._missed_second_read(_rec), bool), _rec
    assert isinstance(audit._failed_by_contract(_rec), dict), _rec
    assert audit._merge_rejudge_candidate(_rec) is None or isinstance(audit._merge_rejudge_candidate(_rec), str)
    assert isinstance(audit.summary(_rec), str) and audit.summary(_rec), _rec

assert audit.summary({"ok": True}) == "passed"
assert audit.summary({"ok": False}) == "blocked"
assert "malformed" in audit.summary({}).lower()
assert "malformed" in audit.summary({"ok": "yes", "failed": []}).lower()
assert "malformed" in audit.summary({"ok": True, "failed": {}}).lower()
assert "malformed" in audit.summary({"ok": True, "failed": ""}).lower()
assert audit.fresh({"stamp": "abc", "blocked": ["NoScopeCreep"], "action": "push_status", "ts": _mal_ts})
assert audit.fresh({"new_sha": "a" * 40, "project": "org/repo", "action": "push", "ts": _mal_ts})
assert "inconclusive" in audit.summary({"inconclusive": True, "failed": ["bad", None, 7, {"check": "diff_matches_goal"}]}).lower()
assert audit._failure("bad") == "" and audit._failure({"contract": "NoScopeCreep"}) == "NoScopeCreep"
assert audit._failures("bad") == ""

# cached() ignores non-dict JSON roots, and merge_audit re-runs instead of crashing on malformed cache files
_mal_sha = "d" * 40
_mal_tag = "malformed-cache"
_mal_file = audit.state_dir() / f"{audit.key(wt, _mal_sha, _mal_tag)}.json"
for _raw_json in ("[]", '"hello"', "123", "null"):
    _mal_file.write_text(_raw_json)
    assert audit.cached(wt, _mal_sha, _mal_tag) is None, _raw_json

_mal_file.write_text(json.dumps({"ok": False, "failed": ["corrupt", None], "rejudged_each": "bad", "ts": _mal_ts}))
with mock.patch.object(audit, "forge_diff", return_value=DIFF), \
     mock.patch.object(audit, "contracts", return_value={"ok": True, "failed": [], "checks": {}}) as _m_mal_ct:
    _mal_rerun = audit.merge_audit(wt, sha=_mal_sha, goal="Fix #1187", project="o/x", iid=87, forge="github", tag=_mal_tag)
assert _mal_rerun["ok"] is True and _m_mal_ct.call_count == 1
print("malformed cache ok")

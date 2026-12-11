# Workspace parity checks

Run `python3 tests/test_harness_parity.py` offline. The matrix uses a fresh repository, one instruction marker in AGENTS.md, CLAUDE.md and GEMINI.md, a file, a persisted workspace hypothesis and two indexed notes in different projects. It checks that only the in-scope note reaches the prompt. A deterministic peer reads the files, checks each CLI's resume argument and replays the native UI fixtures through Chief's stream parser and session store. Only live runs establish actual instruction discovery, model behavior and permissions.

## Check a signed-in host

Use a test account and a trusted host with clean native profiles. The live command spends provider quota. Run in this checkout locally or in a matching checkout already on the SSH target. No checkout, login or credentials need copying.

```sh
python3 tests/harness_parity.py --live
python3 tests/harness_parity.py --live --interactive
ssh -t HOST 'cd path/to/greenlight && python3 tests/harness_parity.py --live --interactive'
```

Use `--engine claude`, `--engine codex` or `--engine agy` to retry one. Each run uses temporary Greenlight state and default permissions. Native settings, hooks, session retention and sign-ins on that host still apply. The script checks sign-in and reads public project metadata via gh and glab on their respective public hosts. Those host checks are independent of the agent's sandbox and MCP. Each headless agent gets the same task and a second turn asking for the handoff from memory. Interactive mode also launches the real terminal command. Check the file read and inspect native search and plugins in its UI, exit normally, then enter the exact file=value response at the hidden prompt. Report each capability as yes (visible), no (confirmed missing), auth, quota or unknown. Visibility alone does not establish permission to use it. Never paste a credential. Use a private terminal and share only the final JSON, never a terminal recording.

## Optional GitHub MCP check

Only use an approved test account and a dedicated synthetic repository. Use an existing synthetic issue whose entire body is one random, nonsecret parity token. Use the same issue and SHA-256 of the token without a newline on every host. Keep the token out of prompts and the checkout. No issue is created by the smoke test.

Where the client and organization support OAuth, register GitHub's [read-only issues endpoint](https://github.com/github/github-mcp-server/blob/main/docs/remote-server.md) once per client on the target. Check for an existing registration first. Do not replace one or grant broader access. For example, with the server name github free in all three clients, run these commands outside the checkout.

```sh
url=https://api.githubcopilot.com/mcp/x/issues/readonly
claude mcp add --scope user --transport http github "$url"
codex mcp add github --url "$url"
agy mcp add --type http github "$url"
```

Complete each client's own OAuth flow (Claude /mcp, codex mcp login github, or the Antigravity MCP sign-in prompt where available). Verify the account and read-only issue tool in each client. If registration or login is unsupported, record unavailable or auth for that client. Never export tokens, copy another client's settings or use a shell fallback. Remove only registrations you added with the corresponding client's mcp remove command (Claude uses --scope user).

```sh
python3 tests/harness_parity.py --live --connector 'OWNER/REPO#NUMBER' --sha256 HEX_DIGEST
```

Watch each interactive tool trace. Enter the returned synthetic token only after witnessing the github MCP issue_read call against the designated issue with no alternative retrieval. The runner compares its digest locally. This check relies on the operator for tool attribution. For any blocked interactive check, exit the client and type `quota`, `auth`, or `unavailable` instead.

The final JSON reports pass, pass-witnessed (operator attestation), untested, fail (unexpected result), or blocked with a reason (missing executable, auth, quota, unavailable including timeout, or tty). Native capabilities report available-witnessed or missing when observed. Unknown or omitted checks remain untested. Any failure or block exits nonzero. A successful host read says nothing about native search, plugins or connector access.

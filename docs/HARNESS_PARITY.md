# Workspace parity checks

Run `python3 tests/test_harness_parity.py` offline. The matrix uses a fresh repository, one instruction marker in AGENTS.md, CLAUDE.md and GEMINI.md, a file, a persisted workspace hypothesis and two indexed notes in different projects. It checks that only the in-scope note reaches the prompt. A deterministic peer reads the files, checks each CLI's resume argument and replays the native UI fixtures through Chief's stream parser and session store. Only live runs establish actual instruction discovery, model behavior and permissions.

## Check a signed-in host

Use a test account and a trusted host with clean native profiles. The live command spends provider quota. Run in this checkout locally or in a matching checkout already on the SSH target. No checkout, login or credentials need copying.

```sh
python3 tests/harness_parity.py --live
python3 tests/harness_parity.py --live --interactive
```

The runner needs Python 3.12 or newer, with git, gh, glab and the agent CLIs on PATH. A command passed to ssh does not run in a login shell, so it misses any PATH set in your login profile. A Mac may then pick the system Python 3.9, which fails with a SyntaxError. Set the PATH explicitly and check it first. The check names anything missing and exits 1. This example covers Homebrew and `~/.local/bin`, so replace those directories if your CLIs live elsewhere.

```sh
ssh HOST 'PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"; rc=0; python3 -c "import sys; sys.exit(sys.version_info < (3, 12))" || { echo "needs Python 3.12+"; rc=1; }; for c in git gh glab claude codex agy; do command -v $c || { echo "missing $c"; rc=1; }; done; exit $rc'
ssh -t HOST 'PATH="$HOME/.local/bin:/opt/homebrew/bin:$PATH"; cd path/to/greenlight && python3 tests/harness_parity.py --live --interactive'
```

Use `--engine claude`, `--engine codex` or `--engine agy` to retry one. Each run uses temporary Greenlight state and default permissions. Native settings, hooks, session retention and sign-ins on that host still apply. The script checks sign-in and reads public project metadata via gh and glab on their respective public hosts. Those host checks are independent of the agent's sandbox and MCP. Each headless agent gets the same task and a second turn asking for the handoff from memory. Interactive mode also launches the real terminal command. Check the file read and inspect native search and plugins in its UI, exit normally, then enter the exact file=value response at the hidden prompt. Report each capability as yes (visible), no (confirmed missing), auth, quota or unknown. Visibility alone does not establish permission to use it. Never paste a credential. Use a private terminal and share only the final JSON, never a terminal recording.

After the temporary repository is deleted, all three clients can retain project trust on each host, even when the run was blocked. Claude records it in `~/.claude.json` by default, Codex in `$CODEX_HOME/config.toml` (default `~/.codex/config.toml`) and agy (tested with 1.5.30) under `trustedWorkspaces` in `~/.gemini/antigravity-cli/settings.json`, where it keeps deleted test repositories. Use a disposable native profile if you need to discard those entries.

## Optional GitHub MCP check

Only use an approved test account and a dedicated synthetic repository. Use an existing synthetic issue whose entire body is one random, nonsecret parity token. Use the same issue and SHA-256 of the token without a newline on every host. Keep the token out of prompts and the checkout. No issue is created by the smoke test.

GitHub's remote endpoint does not support dynamic client registration. Adding its URL alone leaves Claude and Codex unable to sign in. For **Claude, Codex and agy**, use the [official GitHub MCP server](https://github.com/github/github-mcp-server/blob/v2.3.0/docs/oauth-login.md) on the target host (tested registration with v2.3.0). Its local stdio transport handles OAuth with a built-in client for github.com. Use a clean test profile without an inherited GitHub personal access token, which would override OAuth. Check that `github` is free in each client first. Never replace an existing registration.

Use a public synthetic repository for these commands. The `public_repo` OAuth scope still permits public repository writes. The server limits the exposed tools to read-only issue operations. With the official binary on PATH, run outside the checkout for each client under test.

```sh
claude mcp add --scope user github -- github-mcp-server stdio --read-only --toolsets=issues --oauth-scopes=public_repo
codex mcp add github -- github-mcp-server stdio --read-only --toolsets=issues --oauth-scopes=public_repo
agy mcp add github github-mcp-server stdio --read-only --toolsets=issues --oauth-scopes=public_repo
```

On first use, complete the server's browser or device login for the approved account. The server keeps tokens in memory, so a new process may ask again. Check the OAuth grant separately from the read-only tool list. Decline any unapproved scopes. Verify the account and issue tool in each client. Record unavailable if the flow is unsupported or auth if sign-in fails. Never export tokens, copy another client's settings or use a shell fallback. After testing, remove only registrations you added with the corresponding client's mcp remove command (Claude uses --scope user).

### If your organization requires remote MCP

Only Claude has a remote setup procedure here. Use an approved, pre-registered OAuth app with a matching callback and the [read-only issues endpoint](https://github.com/github/github-mcp-server/blob/main/docs/remote-server.md). Set `CLAUDE_CLIENT_ID` to its public client ID. Enter the secret at Claude's prompt and sign in through `/mcp`.

```sh
url=https://api.githubcopilot.com/mcp/x/issues/readonly
claude mcp add --scope user --transport http --client-id "$CLAUDE_CLIENT_ID" --client-secret github "$url"
```

Codex exposes `codex mcp add --oauth-client-id`, but [GitHub's OAuth App exchange](https://docs.github.com/en/apps/oauth-apps/building-oauth-apps/authorizing-oauth-apps) also requires a secret. The tested Codex CLI takes that secret as a command-line argument. Keep secrets out of command lines. The tested agy CLI lacks a remote client ID option. For both, record unavailable if remote access is mandatory and no secure registration is already provisioned.

### Witness the issue read

```sh
python3 tests/harness_parity.py --live --connector 'OWNER/REPO#NUMBER' --sha256 HEX_DIGEST
```

Watch each interactive tool trace. Enter the returned synthetic token only after witnessing the github MCP issue_read call against the designated issue with no alternative retrieval. The runner compares its digest locally. It refuses the digest of an empty token, and a blank answer is always a fail, so canceling sign-in and pressing Enter never counts as a read. This check relies on the operator for tool attribution. For any blocked interactive check, exit the client and type `quota`, `auth`, or `unavailable` instead.

Ctrl-C at any phase or prompt prints the partial JSON and exits with status 130. Further presses are ignored while it does, so an extra Ctrl-C cannot cut off the report. Host checks that had not finished are omitted. Engines without completed headless results are omitted. Unanswered interactive checks stay untested.

The final JSON reports pass, pass-witnessed (operator attestation), untested, fail (unexpected result), or blocked with a reason (missing executable, auth, quota, permission for a denied agy action, unavailable including timeout, or tty). Native capabilities report available-witnessed or missing when observed. Unknown or omitted checks remain untested. Any failure or block exits nonzero. A successful host read says nothing about native search, plugins or connector access.

# Phone & web access to the terminal (read-only)

`scripts/web_terminal.py` serves Greenlight's `app/terminal.html` as a **read-only** web view over a private network (such as Tailscale) so you can check active Basement terminals and workspaces from a phone or another browser without shrinking desktop tmux panes or exposing interactive shells.

## Security guardrails

The server is opt-in and fails closed on every boundary:

1. **Off by default**: `web_terminal.py serve` refuses to start until `~/.greenlight/config.json` sets `"web_terminal": {"enabled": true}`.
2. **Never public or wildcard**: binding to `0.0.0.0`, `::`, link-local, or any public IP is unconditionally refused. Only loopback (`127.0.0.1` / `::1`) and Tailscale (`100.64.0.0/10`, `fd7a:115c:a1e0::/48`) are permitted by default; RFC 1918 / ULA private LAN addresses require explicit `"allow_private_lan": true`.
3. **Authentication required**: non-loopback binds always require a >= 24-character token (`GREENLIGHT_WEB_TERMINAL_TOKEN` or a `0600` file at `~/.greenlight/web-terminal.token`, symlinks and group/world-readable files are refused). Login issues an `HttpOnly; SameSite=Strict` HMAC-signed session cookie (with `Secure` when forwarded over HTTPS) and rate-limits failed attempts per peer IP.
4. **Peer IP & Host checks**: every request verifies that the peer IP is within the allowed private zone and validates the `Host` header against DNS rebinding (`localhost`, bound IP, hostname, `*.ts.net`, or configured `allowed_hosts`).
5. **Strictly read-only**: the server exposes zero input, resize, close, create, or mutation endpoints (`PUT`/`DELETE`/`PATCH`/other `POST` routes return `405`). It runs only read-only tmux queries (`list-panes`, `capture-pane`, `display-message`), so viewing from a 390 px phone never resizes your desktop tmux windows.

## Recommended setup: loopback + Tailscale Serve (HTTPS)

This gives you automatic HTTPS (`https://<host>.<tailnet>.ts.net`), Tailscale ACLs, and Greenlight's own token auth in depth:

1. Create a `0600` access token:
   ```bash
   python3 scripts/web_terminal.py init-token
   ```
   Read the token once when signing in from your phone (`cat ~/.greenlight/web-terminal.token`). Rotate anytime with `--rotate`.

2. Enable `web_terminal` in `~/.greenlight/config.json` (merge into existing JSON):
   ```json
   {
     "web_terminal": {
       "enabled": true,
       "bind": "127.0.0.1",
       "port": 8788,
       "require_auth": true
     }
   }
   ```

3. Verify your setup (never prints the token):
   ```bash
   python3 scripts/web_terminal.py check
   ```

4. Start the server:
   ```bash
   python3 scripts/web_terminal.py serve
   ```

5. Expose it privately to your tailnet over HTTPS:
   ```bash
   tailscale serve --https=443 http://127.0.0.1:8788
   ```
   Open `https://<your-host>.<your-tailnet>.ts.net` on your phone, paste the token once, and switch between live sessions from the Workspaces drawer.

## Alternative: bind directly to your Tailscale IP

If you don't use `tailscale serve`, bind directly to your host's Tailscale interface:

```json
{
  "web_terminal": {
    "enabled": true,
    "bind": "tailscale",
    "port": 8788,
    "require_auth": true
  }
}
```

Then run `python3 scripts/web_terminal.py serve` (or `--bind tailscale` / `--bind 100.x.y.z`). Token auth is always mandatory on non-loopback binds.

## Configuration reference (`config.json` -> `web_terminal`)

| Key | Default | Description |
|---|---|---|
| `enabled` | `false` | Required opt-in flag. |
| `bind` | `"127.0.0.1"` | `"127.0.0.1"`, `"::1"`, `"tailscale"`, a Tailscale IP, or (with `allow_private_lan: true`) a private LAN IP. |
| `port` | `8788` | Listen port (`1024`–`65535`). |
| `allow_private_lan` | `false` | Allow RFC 1918 / IPv6 ULA bind & peer IPs (leave `false` when using Tailscale or loopback). |
| `require_auth` | `true` | Require token auth. Always enforced `true` for non-loopback binds. |
| `allowed_hosts` | `[]` | Extra allowed `Host` header hostnames (for custom private reverse proxies). |
| `session_ttl_secs` | `43200` | Signed session cookie lifetime in seconds (default 12 hours). |
| `poll_ms` | `400` | Live SSE capture interval in milliseconds (backs off up to `1500` ms when idle). |
| `scrollback_lines` | `500` | Scrollback lines captured per live frame (`50`–`5000`). |

## Using on a phone

- Tap the **Workspaces** button (top left) to open the slide-over workspace & session drawer; tap any live session to switch and close the drawer automatically.
- Swipe up/down on the terminal to scroll through scrollback; if new output arrives while scrolled up, tap **New output · Jump to bottom** to return to the live tail.
- Use **Find** (`🔍`) to search the visible buffer or full tmux history (`History`), and **A−** / **A+** (or `⌘-` / `⌘=` on desktop) to adjust font size.
- Tap **Sign out** to clear the browser session cookie.

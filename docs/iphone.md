# Greenlight on your iPhone

`scripts/phone_api.py` lets a paired iPhone see a host's open questions and answer them. The app itself isn't here yet: this page
covers the host's side, which the app will use.

It is separate from the [web terminal](web-terminal.md), which stays read-only.

## Set up a host

Do this on each host you want on your phone. You need [Tailscale](https://tailscale.com) on the host and on the phone, signed in to the
same tailnet, with HTTPS certificates turned on for the tailnet.

`python3 scripts/phone_api.py check` says what's set up and the next thing to do. The steps are:

1. **Turn it on.** Add this to `~/.greenlight/config.json`:

   ```json
   "phone": {"enabled": true}
   ```

   It listens on port 8790. Add `"port": 8791` beside `enabled` to use another one.

2. **Start it** in the background, as a systemd user service or a Mac launch agent. It starts again by itself after an update:

   ```bash
   python3 scripts/phone_api.py install
   ```

3. **Give it an address on your tailnet.** Port 8443 leaves anything you already serve on 443 alone:

   ```bash
   tailscale serve --bg --https=8443 http://127.0.0.1:8790
   ```

   If your tailnet's access rules list ports, allow 8443 from your phone to this host. Never use `tailscale funnel` for it: that puts the
   address on the public internet. The server refuses Funnel requests, and `check` warns about it.

4. **Pair the phone.** This prints a link and a code that work once, for 10 minutes:

   ```bash
   python3 scripts/phone_api.py pair
   ```

## Take a phone off

```bash
python3 scripts/phone_api.py devices       # their ids, and when each was last seen
python3 scripts/phone_api.py revoke <id>   # its next request is refused
```

To turn the whole thing off, set `"enabled": false`; the server stops within a minute. `phone_api.py uninstall` removes the service, and
`tailscale serve --https=8443 off` removes the address.

## What a phone may do

- **See** the open questions on that host, and what each answer does.
- **Answer** one. An answer carries a fingerprint of the question the phone showed. If the question changed since (its words, its
  answers, or the commit it's about), the answer is refused and nothing is recorded. Sending the same answer again is safe: it runs once.
- An answer on any device closes the question on the others. The first one wins.

These stay on the Mac, and the server refuses them whatever the app asks for: merges, sign-offs, autonomy promotions, accepting a verifier's
verdict, trusting a folder, and any kind of question that isn't on the list in `scripts/phone_answers.py`. For now that includes every answer
Chief has to act on, such as one in your own words.

## How it's protected

- It listens on 127.0.0.1 only. `tailscale serve` is the way in, over HTTPS.
- Each phone has its own 256-bit token. The host keeps only its hash, in `~/.greenlight/phone.json` (mode 0600).
- There are no cookies, and requests from web pages or from Funnel are refused.
- Ten wrong pairing codes in a minute stop pairing for everyone until the minute is up.

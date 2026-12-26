# Greenlight on your iPhone

The Greenlight app for iPhone (`ios/`) shows the questions your hosts have for you and sends your answers back. It talks to
`scripts/phone_api.py` on each host over Tailscale. There is no account and nothing in between.

It is separate from the [web terminal](web-terminal.md), which stays read-only.

Set up a host first, then put the app on your phone, then pair the two.

## Set up a host

Do this on each host you want on your phone. You need [Tailscale](https://tailscale.com) on the host and on the phone, signed in to the
same tailnet as the same person, with HTTPS certificates turned on for the tailnet. The host answers only devices signed in to Tailscale as its
owner. A host with Tailscale tags has no owner, so name one in `~/.greenlight/config.json`: `"phone": {"enabled": true, "owner": "you@example.com"}`.
`"owner": "*"` lets every device your tailnet's access rules allow ask to pair.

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

## Put the app on your iPhone

You need a Mac with Xcode 27 and [XcodeGen](https://github.com/yonaskolb/XcodeGen), and an iPhone on iOS 27 or later with Tailscale
turned on.

1. In Xcode, sign in under Settings › Accounts with the Apple developer account you want to use.
2. Copy your team ID from developer.apple.com › Account › Membership details into `ios/Config/Local.xcconfig`. Git ignores that file:

   ```
   DEVELOPMENT_TEAM = ABCDE12345
   ```

   Bundle IDs are unique across Apple, so add your own if you aren't building with this project's team:
   `GL_BUNDLE_ID = com.example.greenlight`.
3. Connect the iPhone with a cable, tap Trust, and turn on Settings › Privacy & Security › Developer Mode.
4. Build and install it:

   ```bash
   (cd ios && xcodegen generate) && python3 scripts/ios.py device deploy --cwd ios
   ```

## Pair it

On the host:

```bash
python3 scripts/phone_api.py pair
```

This prints a link and a code that work once, for 10 minutes, and a QR code if `qrencode` is installed. On the phone, scan the QR code with
the camera, or open the link, or tap **Pair a host…** in Greenlight and type the address and the code. Check the address it shows, then tap
**Pair**.

The phone can do nothing yet. A Mac asks whether to allow it; click **Allow** if the name is your phone's. On a host with no screen, or if you
missed the question, `phone_api.py devices` lists the phone and `phone_api.py allow <id>` allows it. A phone nobody allows within 10 minutes is
forgotten. Do this again for each host.

## Take a phone off

```bash
python3 scripts/phone_api.py devices       # their ids, and when each was last seen
python3 scripts/phone_api.py revoke <id>   # its next request is refused
```

Or on the phone: the hosts button at the top right, then **Unpair…**.

A pairing also ends by itself 90 days after you made it, or after 30 days without use. Pair again then.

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

- Greenlight on the phone opens with Face ID, Touch ID or the passcode, and asks again after a minute away. It doesn't open on a phone without a
  passcode.
- A new phone can do nothing until you allow it on the host.
- The host checks who Tailscale says is asking, on every request, and refuses anyone but its owner.
- It listens on 127.0.0.1 only. `tailscale serve` is the way in, over HTTPS.
- Each phone has its own 256-bit token. The host keeps only its hash, in `~/.greenlight/phone.json` (mode 0600). The token stops working 90 days after
  pairing, or after 30 days without use.
- There are no cookies, and requests from web pages or from Funnel are refused.
- Ten wrong pairing codes in a minute stop pairing for everyone until the minute is up.
- The phone keeps its tokens in the Keychain, on that device only. It accepts `https://` addresses only, and follows no redirects.

## Test the app

```bash
make test-ios   # unit and UI tests in a simulator, against a real phone server with a throwaway GREENLIGHT_HOME
```

`python3 tests/ios_fixture.py --keep --shots DIR` keeps the simulator for the next run and saves the screenshots. With your own `GL_BUNDLE_ID`, `ios.py crashes` needs `--bundle-id`.

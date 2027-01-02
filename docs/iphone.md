# Greenlight on your iPhone

The Greenlight app for iPhone (`ios/`) shows the questions your hosts have for you and sends your answers back. It talks to
`scripts/phone_api.py` on each host over Tailscale. There is no account and nothing in between.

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

   The service runs from the checkout you run this in, so use one that stays where it is.

3. **Give it an address on your tailnet.** Port 8443 leaves anything you already serve on 443 alone:

   ```bash
   tailscale serve --bg --https=8443 http://127.0.0.1:8790
   ```

   If your tailnet's access rules list ports, allow 8443 from your phone to this host. Never use `tailscale funnel` for it: that puts the
   address on the public internet. The server refuses Funnel requests, and `check` warns about it.

## Put the app on your iPhone

You need a Mac with Xcode 27 and [XcodeGen](https://github.com/yonaskolb/XcodeGen), and an iPhone on iOS 27 or later with Tailscale
turned on.

1. In Xcode, sign in under Settings › Accounts with your Apple developer account. Pushes and TestFlight need a paid one; see
   [below](#with-a-free-apple-account) for a free one.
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

### With a free Apple account

A free account builds everything except pushes, so Greenlight can't tell you that a question is waiting. The build stops opening after 7 days;
install it again then.

A free account has no Membership details page, so step 2 is different. In Xcode › Settings › Accounts › Manage Certificates, add an Apple
Development certificate. Your team ID is that certificate's Organizational Unit in Keychain Access. In `ios/Config/Local.xcconfig`, use a bundle
ID you won't want later, because Apple keeps it with the free account:

```
DEVELOPMENT_TEAM = ABCDE12345
GL_BUNDLE_ID = com.example.greenlight.free
```

Do step 3. Then, in place of step 4, build with the entitlements that leave pushes out:

```bash
echo 'CODE_SIGN_ENTITLEMENTS = Notify/Notify.entitlements' > /tmp/no-push.xcconfig
(cd ios && xcodegen generate) && XCODE_XCCONFIG_FILE=/tmp/no-push.xcconfig python3 scripts/ios.py device deploy --cwd ios
```

The first time, the app installs but can't open, and the command reports that as a failure. On the iPhone, trust your account under
Settings › General › VPN & Device Management, then open the app.

### TestFlight

TestFlight installs and updates the app over the air, with no cable. Builds go to your own team only and last 90 days. Do steps 1 and 2
above, then, once:

1. Connect the iPhone with a cable and run the app on it once, as above. That registers the phone with your team, which Xcode needs to sign
   the build.
2. At [App Store Connect](https://appstoreconnect.apple.com) › Apps, make a new iOS app. Its bundle ID is the `GL_BUNDLE_ID` in
   `ios/Config/App.xcconfig`, or the one you set in `Local.xcconfig`. The name must be unused on the App Store, so add something of your own to it.
3. In that app, open TestFlight and make an internal testing group with yourself in it. Turn on automatic distribution.
4. Install TestFlight on the iPhone and sign in with the same Apple Account.

For each build, run this. It builds the app, checks it and uploads it:

```bash
scripts/ios_testflight.sh          # add --check to build and check it without uploading
```

Apple takes a few minutes to process a build, then TestFlight offers it. A TestFlight build replaces one you installed by cable and keeps its
pairings.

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

## Notifications

A phone gets a push when only you can answer a question and work is stuck behind it: another workspace waits on it, or all full-send work
has stopped. One reminder follows if more gets stuck; your away hours hold both. It also gets one when Chief, in the phone's own conversation,
can't go on until you allow something. The host sends it straight to Apple. The push says "Something needs your answer" and names the question by an id; the
phone fetches the words over Tailscale before it shows them. With Tailscale off, you see only that line.

Touch and hold a notification to answer it. The phone asks you to unlock it first, and Greenlight doesn't ask for Face ID again: anyone holding your
unlocked phone can use the buttons. A phone without a passcode can't answer this way. **Remind me in an hour** needs no unlocking.
**Reply…** sends an answer in your own words to Chief, when the question takes one.

Pushes need a key from your Apple developer account. Without the key, everything else works.

1. At developer.apple.com › Account › Keys, make a key with **Apple Push Notifications service** turned on. Download the `.p8` file (Apple
   lets you do that once) and note the key ID.
2. Copy it to each host, readable only by you:

   ```bash
   mv AuthKey_*.p8 ~/.greenlight/apns.p8 && chmod 600 ~/.greenlight/apns.p8
   ```

3. Add it to `~/.greenlight/config.json`, with the key ID and your team ID:

   ```json
   "phone": {"enabled": true, "push": {"key": "~/.greenlight/apns.p8", "key_id": "ABCDE12345", "team_id": "ABCDE12345"}}
   ```

4. Open Greenlight on the phone once and allow notifications. Then send a test, which also says what Apple answered:

   ```bash
   python3 scripts/phone_api.py push
   ```

When you answer somewhere else, the host tells the phone to take the notification down. iOS delivers that when it chooses to, so it can take a
while; opening Greenlight does it at once.

## Live Chat

Live Chat is talking with Chief. A voice service, OpenAI or Gemini, listens and reads Chief's answers aloud; Chief on your host does the
thinking, in the same conversation as the typed chat. Answers also show as text, with their choices as buttons.

It needs a key from [OpenAI](https://platform.openai.com/api-keys) or [Google AI Studio](https://aistudio.google.com/apikey), and calls cost what
that service charges.

1. Put the key in a file on the host that only you can read:

   ```bash
   (umask 077; cat > ~/.greenlight/live.key)   # paste the key, then press Return and Control-D
   ```

2. Say which service it's for in `~/.greenlight/config.json`, `"openai"` or `"gemini"`:

   ```json
   "phone": {"enabled": true, "live": {"provider": "openai", "key": "~/.greenlight/live.key"}}
   ```

3. Open the Chief tab. **Live Chat** is at the top right once the host has a key.

You can talk over an answer to cut in. **Stop** or **never mind** ends what Chief is working on. The call ends when you leave the app or lock the
phone, and after five minutes in which nobody said anything and
Chief had nothing to do. The answer to a choice you tapped or something you typed is
on the screen, and usually isn't read aloud.

## Away hours

Away hours are the same everywhere: the Mac app, every host and the phone (the hosts button at the top right). The last change wins. A host
you can't reach gets it the next time the app can. When no host can be reached, the phone says so and tries again while Greenlight is open;
closing the app before then loses the change.

## When a host can't be reached

With Tailscale off, or the host down, the app shows what each host last said and how long ago that was. You can still answer a question. The
answer waits on the phone, under "Not sent yet", and goes the next time the app reaches the host: when you open it, or when a push starts
it. It goes only if its question is still open and still says the same. Otherwise it's dropped, and the app says so. **Take it back** drops it
yourself. Messages to an agent or to Chief don't wait: the app says one didn't arrive, and you send it again.

## The widgets

**Answers needed** goes on the Lock Screen or the Home Screen, and shows how many questions are waiting and what the oldest one holds up.
Tapping any size opens that question in Greenlight, or the Loft when nothing is waiting. In the medium size on the Home Screen, it shows the
longest-waiting question and up to two answer buttons (with Chief's pick labelled); pressing one asks you to unlock the phone first, sends
the answer with the question's fingerprint so a changed or settled question is refused instead of recorded, says it was sent, and moves on to
the next question. A phone without a passcode can't answer this way. It updates with each push and each time you use the app, and otherwise
about every 15 minutes. With nothing waiting it says **Nothing needs you** and when it last checked. When a host doesn't answer it shows the
last count and when that was (and in the medium size, the last known question with its "As of" time and no working buttons). If that count
was none, it says **Can't promise quiet** and names the host, or says how many aren't answering, because a question there wouldn't reach you.
No notification comes with it. The smallest sizes show only the count or an icon, or only the first line. iOS hides what it holds up, the
question and its answers while the phone is locked if you turn that off in Settings › Face ID & Passcode.

**Runway** goes on the Home Screen (medium or large) or the Lock Screen (rectangular). It shows Runway's heading and up to three changes in
medium or five in large across the five stages (Build, Review, Check, Try it out, Merge), with a darker stretch on each track for progress
since you last used Greenlight (stored in the shared Keychain group) and a status dot (diamond when a change needs you, red dot when
off track, hollow ring when sent back, plain dot otherwise). When more changes exist than fit, those needing you or off track take priority,
followed by those closest to merging, kept in earliest-stage-first order. The large size adds each change's status and how many merged and
were fully checked since you last looked. Tapping a change opens its workspace; tapping anywhere else opens Greenlight. Change names are
marked privacy-sensitive, and an unreachable host shows its last known state with an "As of" time.

**Center** puts the board's hexes on the Home Screen or in StandBy, most urgent first, with both state colour and icon so it still reads when
tinted or in night StandBy. The small size shows up to eight hexes and opens the Center on tap; the large size shows up to fourteen named
hexes with counts by state, and tapping a hex opens its workspace. When more workspaces exist than fit, it shows how many are left out; when
nothing is going on, it shows a calm empty state; and an unreachable host shows its last known board with an "As of" time.

## Take a phone off

```bash
python3 scripts/phone_api.py devices       # their ids, and when each was last seen
python3 scripts/phone_api.py revoke <id>   # its next request is refused
```

Or on the phone: the hosts button at the top right, then **Unpair…**.

A pairing also ends by itself 90 days after you made it, or after 30 days in which the host didn't hear from the phone. The
widget asks the host by itself, so it counts. Pair again then.

To turn the whole thing off, set `"enabled": false`; the server stops within a minute. `phone_api.py uninstall` removes the service, and
`tailscale serve --https=8443 off` removes the address.

## What a phone may do

- **See** the open questions on that host, and what each answer does.
- **See** your goals there and how each stands, the questions and workspaces of each, what shipped lately, and what Chief decided in the last day.
- **See** Runway: what needs you on top, a five-stage track (Build, Review, Check, Try it out, Merge) for each change Chief is driving, and recent merges with what was checked, which you can hide or search.
- **Filter by project** across Loft, Runway and Center, picking one or more projects across all paired hosts (or **All projects**). While filtered, a banner shows how many open questions are hidden in other projects; items from an older host with no project stay visible, and Chief, notifications and widgets stay unfiltered.
- **Answer** one. An answer carries a fingerprint of the question the phone showed. If the question changed since (its words, its
  answers, or the commit it's about), the answer is refused and nothing is recorded. Sending the same answer again is safe: it runs once.
- An answer on any device closes the question on the others. The first one wins.
- **See** the board (parked workspaces stay on the Mac), each workspace's next step, its agent's last message and its terminal, which is only to read.
- **Tell** an agent something, or answer what it's asking. The words are typed into its terminal once, and only while it is asking what the phone
  showed. Nothing is typed over a draft of yours. Commands that start with `/` or `!`, orders to buy or pay for something, and a yes that covers more than this one time, stay on the Mac.
  So do words that tell an agent to merge, land or ship something, and a yes to an agent that is waiting to do that.
- **Talk to Chief.** Your phones share a conversation of their own on each host, apart from the Mac's. An answer in your own words goes there too, for
  Chief to carry out.

These stay on the Mac, and the server refuses them whatever the app asks for: merges, sign-offs, autonomy promotions, accepting a verifier's
verdict, trusting a folder, and any kind of question that isn't on the list in `scripts/phone_answers.py`.

## What Chief may do from your phone

Chief can look things up, keep your tasks, and start or message agents. Looking things up covers your workspaces, Greenlight's own files, and
`gh` and `glab` commands that only read. Anything else it wants to run shows on the phone with **Allow once** and
**Deny**. Allowing runs exactly the command shown, one time. For a page on the web, it covers the site shown until that
reply ends. There is no "always allow" on the phone.

What stays on the Mac stays there when Chief is asked too: Greenlight's own commands refuse a merge, a sign-off, a promotion or a verdict from a
phone's conversation, and Chief runs without your Claude settings, so nothing you allowed on the Mac is allowed here. An agent Chief starts or messages
for you works with that agent's usual permissions, but Chief can't tell it to merge or land something.

Chief runs on Claude or Codex here. Codex can only read: it can't ask you for a permission from the phone.

## How it's protected

- Greenlight on the phone opens with Face ID, Touch ID or the passcode, and asks again after a minute away. It doesn't open on a phone without a
  passcode.
- A new phone can do nothing until you allow it on the host.
- The host checks who Tailscale says is asking, on every request, and refuses anyone but its owner.
- It listens on 127.0.0.1 only. `tailscale serve` is the way in, over HTTPS.
- Each phone has its own 256-bit token. The host keeps only its hash, in `~/.greenlight/phone.json` (mode 0600). The token stops working 90 days after
  pairing, or after 30 days in which the host didn't hear from the phone.
- There are no cookies, and requests from web pages or from Funnel are refused.
- Ten wrong pairing codes in a minute stop pairing for everyone until the minute is up.
- A push carries no question text, no names and no paths. The push key stays on the host.
- The voice service's key stays on the host too. In Live Chat the phone talks to your host, and the host opens the connection to the service and
  adds the key. The sound of a call goes to that service; the host stores none of it. Revoking the phone ends its call within seconds.
- What a host last said is kept in the app's own files, which iOS encrypts and keeps locked until the phone's first unlock after a restart. They're
  in no backup and go when you unpair the host or it revokes the phone. They never hold a token, a terminal's text or what an agent's menu asks.
  A project you filter by goes with its host too. If nothing there named it any more, its name stays in the list until you untick it or no host is left.
- The phone keeps its tokens in the Keychain, on that device only. It accepts `https://` addresses only, and follows no redirects.

## Test the app

```bash
make test-ios   # unit and UI tests in a simulator, against a real phone server with a throwaway GREENLIGHT_HOME
```

`python3 tests/ios_fixture.py --keep --shots DIR` keeps the simulator for the next run and saves the screenshots. `--workers 2` spreads the test classes over two simulators: about a quarter faster, but it takes the whole Mac, and the first push tests can fail on a simulator that has just started. With your own `GL_BUNDLE_ID`, `ios.py crashes` needs `--bundle-id`.

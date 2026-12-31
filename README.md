# iCloud Bridge for Home Assistant

A Home Assistant app that lets Claude read your iCloud Mail and manage your iCloud Calendar. It runs on your own
hardware, costs nothing to run, and keeps your Apple password at home.

## Install

1. In Home Assistant, go to **Settings > Apps > Install app**, open the menu and choose **Repositories**.
2. Tap **Add** and paste this repository's web address.
3. Find **iCloud Bridge** and tap **Install**. Your device builds it, which can take several minutes.
4. Follow the steps on the app's [Documentation](icloud_bridge/DOCS.md) tab.

It needs Home Assistant OS on a 64-bit device.

## How it works

```
Claude ──https──> Tailscale Funnel ──> iCloud Bridge (in its own container) ──> imap.mail.me.com
                                                                          └──> caldav.icloud.com
```

- **No open ports.** The app runs its own Tailscale in userspace mode, and opens one public address that leads to this app
  only. It has no access to Home Assistant, its files or its network settings, and it runs as an ordinary user.
- **Sign-in.** Claude connects with OAuth 2.1 and PKCE. Approval takes a one-time code that is shown only inside Home
  Assistant, lasts 10 minutes and allows five tries. Only Claude's own redirect addresses are accepted.
- **Tokens.** Access tokens last an hour. Refresh tokens rotate, and a replayed one ends the connection. Only hashes are
  stored.
- **Callers.** By default, only the addresses Anthropic publishes can reach anything but the sign-in page.
- **Read-only mail.** Folders are opened read-only, and there is no code that sends, moves or deletes mail.
- **No way out.** Guests cannot be added, and events with guests cannot be changed, because Apple would mail them.

Found a security problem? Please report it privately through this repository's Security tab.

## Tests

```sh
python3 -m venv .venv && .venv/bin/pip install -r icloud_bridge/requirements.txt pytest radicale httpx2
docker run -d --name test-imap -e USER_PASSWORD=abcd-efgh-ijkl-mnop -p 127.0.0.1:31993:31993 dovecot/dovecot
.venv/bin/python -m pytest
```

To update a dependency, edit `requirements.in` and run
`pip-compile --generate-hashes --strip-extras --no-header --no-annotate -o requirements.txt requirements.in`.

MIT licence.

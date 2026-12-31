# iCloud Bridge

All of this works from a phone. Allow about 15 minutes.

## Set it up

**1. Make an Apple app password**

1. Open [account.apple.com](https://account.apple.com) and sign in.
2. Tap **Sign-In and Security**, then **App-Specific Passwords**.
3. Generate one called `iCloud Bridge` and copy it. It looks like `abcd-efgh-ijkl-mnop`.

**2. Fill in the app and start it**

1. On this app's **Configuration** tab, enter your Apple Account email and the app password. Add the calendar that new
   events should go on, spelled as in the Calendar app. Tap **Save**.
2. On the **Info** tab, turn on **Watchdog** and **Show in sidebar**, then tap **Start**.
3. Tap **Open web UI**. Step 1 there should show three green ticks.

**3. Give it a web address**

1. In step 2 of that page, tap **Sign in to Tailscale**. The free plan is enough.
2. Back on the page, tap **Allow it in Tailscale** when it appears, and approve Funnel.
3. Tap **Open Tailscale**, tap ⋯ beside **pi-bridge**, and choose **Disable key expiry**. Without this it signs out after
   about six months.

**4. Connect Claude**

1. In step 3 of the page, tap **Copy address**, then **Get a code**.
2. In your phone's browser, open [claude.ai/customize/connectors](https://claude.ai/customize/connectors). Add a custom
   connector, paste the address, and leave the sign-in settings as Claude finds them.
3. Tap **Connect** and type the code.
4. In the connector's settings, set the reading tools to **Always allow**, so scheduled checks work when you are not
   there. Leave the add, change and delete tools on asking if you want a say each time. **Write an email for approval** can
   be on either, because it sends nothing by itself.

**5. Check that it works**

Ask Claude: *Using iCloud Bridge, show my three newest iCloud emails and tomorrow's events.*

A new web address can take up to 10 minutes to work everywhere. If Claude cannot reach it at first, wait and try again.

## Approve an email

1. Ask Claude to write an email. It answers with a link, and nothing is sent.
2. Open the link. It shows the exact recipients, the subject and the whole text.
3. Tap **Send**, **Save to Drafts** or **Don't send**. To change something, ask Claude, and you get a new link.

**The first time in each browser,** the link asks for a code. In Home Assistant, open **iCloud Bridge**, tap **Trust a
browser** in step 4, and type the code on the page. This lasts 90 days. If the link opens inside the Claude app, that counts
as a browser of its own.

Mail waits for 24 hours. A restart of this app clears what is waiting. The app's page in Home Assistant lists it too. Mail
goes out from your iCloud Mail address.

**If sending fails, nothing was sent** and you can try again, unless the page says **It may have been sent**. In that case
look in your Sent folder first.

## What Claude can and cannot do

| | |
|---|---|
| Mail | List folders, search, read text, see attachment names. Reading does not mark mail as read. |
| Writing mail | Prepare plain-text emails and replies, to 20 addresses at most, that wait for your approval. |
| Calendar | List, search, add, change and delete events, including single dates of a repeating event. |
| Never | Send mail without you. Move or delete mail. Forward, or open or add attachments. Invite guests, or change events that have guests. |

So nothing Claude reads can leave through this app unless you press Send. To rule that out completely, turn off **Let Claude
write emails** on the Configuration tab and restart the app.

## The risks that remain

- **Anyone who takes over your Claude account can read your mail through it.** That includes password-reset mail. Use a
  strong sign-in for Claude.
- **Someone could write a mail meant to trick Claude.** The app labels mail as untrusted and strips hidden text, but that
  lowers the risk rather than removing it. It could lead Claude to write an email that gives away something private, or to
  change your calendar wrongly. Read the recipients and the whole text before you press Send.
- **A trusted browser can send mail as you.** Whoever uses it can press Send, and so could an AI that you let control that
  browser, such as Claude in Chrome. Trust only your own phone, and do not let an assistant open approval pages there. To
  undo it, open this app's page and tap **Stop trusting it**.
- **The app password opens all of your iCloud Mail, Calendar and Contacts** to whoever has it, and cannot be limited. It is
  stored in this app's settings, so it is also in your Home Assistant backups. Keep those encrypted.
- **The web address is public.** Public certificate records list it, so strangers will find it. They get turned away: only
  Anthropic's network can reach the data side, every request needs a token, and connecting Claude or trusting a browser
  takes a one-time code that only this app's page shows.
- **Updates run on your Pi.** Leave **Auto update** off, so nothing changes until you say so.
- **Keep Home Assistant updated.** Anyone who gets into it can get at this app too.

## Turn it off

- **Cut off Claude:** open the web UI and tap **Disconnect**. It works at once, and refuses the mail that was waiting.
- **Stop email writing:** turn off **Let Claude write emails** and restart the app.
- **Close the web address:** tap **Stop** on the Info tab.
- **Undo everything:** uninstall the app, remove **pi-bridge** in Tailscale, remove the connector in Claude, and revoke
  the app password at account.apple.com.

## When something is wrong

- **Apple refuses the sign-in:** changing your Apple password cancels every app password, so make a new one. If your iCloud
  Mail address differs from your Apple Account email, also fill in **iCloud Mail address**.
- **Sending does not work:** step 1 of the web UI shows the reason. Sending needs your full iCloud address, so fill in
  **iCloud Mail address** if your Apple Account email is another one.
- **Claude does not know how to write emails after an update:** start a new chat. If that does not help, open the connector
  in Claude's settings and refresh its tools.
- **Claude cannot connect:** open the web UI and look at step 2. If all is green, look at the **Log** tab. If it says that a
  caller at `/mcp` was turned away each time you try, Anthropic may have changed its addresses: turn off **Accept only
  Claude's servers** and try again.
- **Claude cannot reach it and the Pi is off or offline:** nothing works until it is back.

The log never holds mail, events, passwords or codes.

## License

MIT. It bundles Tailscale (BSD-3-Clause) and Python packages under their own licences.

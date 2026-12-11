# The alarm notifier

`robofast/notifier/` sends the observer console's alarms off the page:
by email, to a chat channel (a Slack-style webhook), to phones (ntfy,
Pushover, Twilio SMS), or by running a command (to page or phone the
observer on duty at the 60-inch, for example). It also carries each
recovery incident's summary (docs/recovery.md, "Escalation"): the
sequencer puts it in its status snapshot, the console shows it as an
alarm, and the notifier sends it like any other. It is its own small
process:

```
python -m robofast.notifier --config notifier.json           # run
python -m robofast.notifier --config notifier.json --check   # validate the config and secrets
python -m robofast.notifier --config notifier.json --test    # one test message to every sink
```

`deploy/robofast-notifier.service` is an example unit and
`deploy/notifier.example.json` an example config (`docs/deploy.md` covers
installing both).

## Design: poll what the console reads

The notifier does not invent alarms and the services push nothing to it. It
loads the console's own config and reuses the console's
`Aggregator` (`robofast/console/aggregate.py`), so each poll (every
`interval` seconds, 10 by default) it sees exactly the alarms the page
shows, with the same ids:

| Source | What raises an alarm |
|---|---|
| safety supervisor, `GET /status` | its own alarms (shutter not reaching the commanded state, heartbeat, ...), an enclosure fault, a quarantined lease, a revoked lease not released, the supervisor not answering (critical) |
| sequencer, its `status_file` snapshot | quarantined or needing an operator (critical), not running (snapshot stale or missing), a telescope that gave up for the night or lost frames (critical), each finished recovery incident with its summary (critical if the telescope was dropped, alarm if it recovered) |
| each guider, `GET /status` | failed, its own alarms, not answering |
| KiwiSpec, `GET /status` | its alarms, not answering |
| weather bridge, `GET /weather/status` | *would close* (shadow rain), not answering |
| the throughput monitor, its status file (`throughput` in the console's enclosure entry) | a telescope's clear-night throughput more than `alarm_drop` below its baseline (warning), a sudden step down (alarm); docs/throughput.md |
| the disk watch, its status file (`diskwatch` in the console's config) | a disk low or filling within `warn_days` (warning), nearly full (alarm), full (critical), unreadable (warning), the watch not running (alarm); docs/diskwatch.md |
| the console | its acknowledgements file (`acks` in its config) acknowledges; with `console_url`, the console not answering `/healthz` is itself an alarm |
| the notifier | a source that raises or times out (critical) |

Why polling rather than a shared alarm sink that each service writes to:

* **Nothing changes in the safety paths.** The supervisor and sequencer
  already publish their state; adding a "send an alarm" call to them would put
  a new dependency, and a new way to block or fail, into the code that closes
  the roof. Here the safety processes do not know the notifier exists, and a
  dead or wedged notifier costs only the messages.
* **One definition of an alarm.** The console and the notifier read the same
  sources through the same code, so what the observer acknowledges on the page
  is what stopped the email, with the same id.
* **Silence is detected.** A service that dies cannot push "I died"; a poll
  notices that it stopped answering.

The cost is latency (at most `interval` plus the status timeouts) and an
alarm that clears between two polls is never seen. The console's alarm ids
hash the enclosure, source and text, and some texts include the error (e.g.
`safety supervisor unreachable (ConnectError: ...)`), so a change of error
message is a new alarm; the rate limit bounds what that can cost.

The notifier needs only read access: the console's config, the enclosure
configs, the sequencer's status snapshot, the console's acknowledgements and
the services' status ports. It never writes anything but its own state file,
and it never commands anything.

## What it sends

Every notification has a *kind* and a *level*. Levels, lowest first:
`info` < `warning` < `alarm` < `critical` (the console's levels; `alarm` is
its default).

| Kind | When |
|---|---|
| `raise` | an alarm first seen, or, with `raise_after` (default 0), once it has been in every poll that long (a missed status query or one failed poll is never sent). While it stays active it is **not sent again** (deduplicated by id) |
| `escalate` | an alarm at `escalate_level` (default `critical`) or above, **not acknowledged** `escalate_after` seconds after it was raised (default: off, so no acknowledgement is ever required); again every `escalate_repeat` seconds if set. An acknowledgement on the console stops it |
| `ack` | an observer acknowledged it on the console (who, when, why) |
| `clear` | gone for `clear_after` seconds (120); a shorter gap is a flap, not a clear. If it comes back later that is a new episode, sent again |
| `digest` | once a day at `digest_at` local time (`timezone`, an IANA name; default the host's): every alarm since the last digest, whether acknowledged, escalated, cleared or still active, and each sink's delivery counts (sent, failed, suppressed, dropped) |
| `suppressed` | the rate limit held some back (below) |
| `test` | `--test` |

The digest doubles as a daily check that the notifier is alive: **no digest
means the notifier is not running**.

An acknowledgement counts for the episode it belongs to: one older than the
episode's first sighting (minus `ack_grace`, 60 s, because the console may
see an alarm and an observer acknowledge it before the notifier's next poll)
is from an earlier episode of the same alarm and does not stop escalation.

`ignore` is a list of regular expressions; an alarm whose text matches is
never notified (still shown on the console). The example ignores the
sequencer being down, which is true all day (the sequencer runs one night
per process, `deploy/robofast-sequencer@.service`); a sequencer that needs an
operator or is quarantined is a different alarm and still goes out.

With `state` set, the active alarms, the episodes for the next digest and the
digest schedule are written (atomically) after every poll and read at start,
so a restart neither re-sends active alarms nor resets their escalation
clocks nor skips a digest.

## Sinks

Each entry of `sinks` is one sink; `type` picks it, and every sink takes:

| Key | Default | Meaning |
|---|---|---|
| `min_level` | `warning` | lowest level sent (`digest`, `suppressed` and `test` always pass) |
| `on` | `["raise", "escalate", "digest"]` | kinds it takes; an escalation-only sink (the pager) is `["escalate"]` |
| `rate` | `{"max": 20, "window": 3600}` | at most `max` in any `window` seconds; the rest are counted, and when there is room again one `suppressed` message says how many, the highest level and the most recent subjects |
| `timeout` | per type | one attempt |
| `retries`, `retry_base`, `retry_max` | 3, 5 s, 300 s | retries with exponential backoff (with jitter) |
| `queue_size` | 100 | pending notifications; when full, new ones are dropped (and counted) rather than block |

**Delivery never blocks anything.** Each sink has its own asyncio task and
bounded queue; the poll only enqueues (`put_nowait`). Each attempt is bounded
(the sink's own timeout, and a backstop of that plus 10 s, `deliver_timeout`);
an exception is logged and retried with backoff, and after the last retry
the notification is counted as failed and the worker goes on to the next.
A failing or hanging sink delays only its own queue. And the notifier itself
is a separate process: nothing in observing waits on it.

### `email`

SMTP with `smtplib`, run in a thread (it blocks), `timeout` (20 s) on the
connection and every command.

```
{"type": "email", "host": "smtp.example.org", "port": 587, "tls": "starttls",
 "sender": "robofast@example.org", "to": ["observers@example.org"],
 "credentials_file": "$CREDENTIALS_DIRECTORY/smtp.json"}
```

* `tls`: `starttls` (default, port 587; refuses to continue if the server
  does not offer STARTTLS, never falls back to plain text), `ssl` (implicit
  TLS, port 465), or `none` -- only to a relay on loopback (a local
  Postfix), and never with credentials. The server's certificate is checked
  against the system's CAs.
* `credentials_file`: `{"username": ..., "password": ...}`, outside the
  repository. It is checked at start (so a mistake shows at deployment, not
  at 3 am) and re-read for each message (so rotating it needs no restart).

### `webhook`

POSTs JSON with `httpx` to a Slack-style incoming webhook (Slack, Mattermost,
a Matrix hookshot generic webhook, ...):
`{"text": "<subject>\n<body>", "robofast": {kind, level, subject, body, time, alarm}}`
plus any static `extra` fields (`username`, `channel`, ...), or with
`raw: true` the notification object alone. `timeout` 10 s; any non-2xx
answer is a failure. The URL is `url` or, since such URLs usually carry a
token, `url_file`; it must be `https` (plain `http` only to loopback).
Redirects are not followed and proxy environment variables are ignored.

### `command`

Runs a program -- `argv` is a list, `argv[0]` an absolute path; there is no
shell -- with the notification as JSON on stdin and in the environment:
`ROBOFAST_NOTIFY_KIND`, `_LEVEL`, `_SUBJECT`, `_ALARM_ID`, `_ENCLOSURE`, plus
the sink's `env` and `PATH`. Nothing else of the notifier's environment is
passed. A nonzero exit is a failure (retried); past `timeout` (30 s) the
program and its process group are killed. This is the hook for whatever
reaches a person at night: an SMS or voice gateway's client, a pager, a
script that calls the observer's phone.

```
{"type": "command", "argv": ["/usr/local/bin/page-observer", "--to", "observer-on-duty"],
 "timeout": 30, "min_level": "critical", "on": ["escalate"]}
```

### `ntfy`

Publishes to an [ntfy](https://ntfy.sh) topic -- the public server or a
self-hosted one (`server`, default `https://ntfy.sh`) -- as JSON
(`topic`, `title`, `message`, `priority`, `tags`); the phone runs the ntfy
app subscribed to the topic. Priority by level (`priorities`, default
info 2, warning 3, alarm 4, critical 5 = *urgent*, which the Android app
can let through Do Not Disturb); a digest, clear, ack, suppressed or test
message is 3. On a public server anyone who knows the topic can read it:
give it as `topic_file`, and reserve it with an access token
(`token_file`, `tk_...`, sent as a Bearer token).

```
{"type": "ntfy", "topic_file": "$CREDENTIALS_DIRECTORY/ntfy-topic",
 "token_file": "$CREDENTIALS_DIRECTORY/ntfy-token",
 "min_level": "alarm", "on": ["raise", "escalate"]}
```

### `pushover`

[Pushover](https://pushover.net)'s message API (a form POST).
`credentials_file`: `{"token": <application API token>, "user": <user or
group key>}`. Priority by level (`priorities`, default info -1, warning 0,
alarm 1, critical 2). Priority 2 is Pushover's *emergency*: repeated every
`retry` s (default 120, at least 30) until someone acknowledges it in the
app or `expire` s (default 3600, at most 10800) pass -- a real pager; the
iOS app can deliver it as a critical alert through silent mode. Message
1024 characters, title 250.

```
{"type": "pushover", "credentials_file": "$CREDENTIALS_DIRECTORY/pushover.json",
 "min_level": "critical", "on": ["raise", "escalate"], "retry": 120, "expire": 3600}
```

### `twilio`

An SMS through [Twilio](https://www.twilio.com)'s Messages API, one per
number in `to`, from `sender` (a Twilio number) or a
`messaging_service_sid`. `credentials_file`: `{"account_sid": ...,
"auth_token": ...}`. The text is the subject and the start of the body,
cut to `max_text` (600) characters (each 160-character segment costs). A
US number must be registered for application-to-person messaging (A2P
10DLC, or a verified toll-free number) before carriers deliver it.

```
{"type": "twilio", "credentials_file": "$CREDENTIALS_DIRECTORY/twilio.json",
 "sender": "+1...", "to": ["+1..."], "min_level": "critical", "on": ["escalate"]}
```

`ntfy`, `pushover` and `twilio` take `timeout` (10 s; Twilio 15 s) and,
for tests or a self-hosted server, `server` / `api_url`; like `webhook`
they need `https` (plain `http` only to loopback), follow no redirects,
ignore proxy variables, and name only the sink and the HTTP status in an
error -- never the URL, topic or credentials.

### Paging a phone

US carriers have shut their email-to-SMS gateways (AT&T and Cricket in
June 2025, T-Mobile's `tmomail.net` stopped delivering in late 2024,
Verizon's `vtext.com` is being phased out), so the `email` sink no longer
reaches a phone as a text. Practical options from a Linux host:

| Channel | Cost / account | Wakes a sleeping phone | Sink |
|---|---|---|---|
| Pushover | an account; a one-time app purchase per platform after a trial; an application token | yes: priority 2 repeats until acknowledged; critical alerts on iOS | `pushover` |
| ntfy | free (ntfy.sh) or self-hosted; an account only to reserve a topic | urgent priority (Android can bypass Do Not Disturb) | `ntfy` |
| Twilio SMS | a paid account, a number, A2P 10DLC or toll-free registration | as loud as a text | `twilio` |
| Slack / Mattermost | a workspace and an incoming webhook | only as its app's notifications | `webhook` |
| Telegram bot, Signal (`signal-cli`) | a bot token / a registered number and a Java daemon | as the app's notifications | `command` with the site's own script |

For the observer on duty: **Pushover** as the pager (critical, `on:
["raise", "escalate"]`) and **ntfy** or the chat webhook for everything
else.

### Secrets

Credentials files, `url_file`, `topic_file` and `token_file` must be regular files that neither group nor
others can read or write (mode `0600` or `0400`); anything else is refused,
at start and at each read. `$CREDENTIALS_DIRECTORY` in their paths is
expanded, so systemd's `LoadCredential=` can hand them over
(`deploy/robofast-notifier.service`): the files then live only in
`/etc/robofast/secrets/` (root-owned, `0600`) and the service sees private
copies. Nothing secret is in the config, the repository or the logs.

## Config

```
{
  "console": "/etc/robofast/console.json",   # the console's config: enclosures and acks
  "console_url": "http://127.0.0.1:8400",    # optional: alarm if the console is down
  "state": "/var/lib/robofast-notifier/state.json",
  "status_timeout": 3,                       # each status read
  "interval": 10, "poll_timeout": 20,
  "clear_after": 120, "raise_after": 120,
  "escalate_after": null,                    # no acknowledgement required
  "digest_at": "08:00", "timezone": "America/Phoenix",
  "ignore": ["^sequencer not running \\(status snapshot stale\\)$"],
  "sinks": {"email": {...}, "chat": {...}, "page-observer": {...}}
}
```

Instead of `console`, `enclosures` (in the console's form) and `acks` can be
given directly. Relative paths are relative to the config file. Unknown keys
are refused.

## Tests

`tests/core/test_notifier.py`, on a fake clock, fake sources and fake sinks:
the per-sink level filter, deduplication and clearing, the rate limit and its
summary, escalation (and its repeat) to an escalation-only sink, an
acknowledgement stopping it (and an old one not), acknowledgements read from
the console's file, the digest (once a day, across a DST change), a failing
sink and a hanging sink not delaying a good one, a full queue dropping, a
failing source becoming an alarm, state across a restart; the console's
aggregator as the source (`httpx.MockTransport`); the email sink's
STARTTLS-then-login sequence on a fake SMTP class, implicit TLS and the
loopback-only plain relay; the credentials permission check; the webhook's
payload and its https rule; the command hook's stdin and environment, its
exit status and its timeout killing it; and the config, `--check` and
`--test`. `tests/core/test_notifier_phones.py`: `ntfy`, `pushover`,
`twilio` and the generic (`raw`) webhook against a fake HTTP server on
loopback -- the payload, the priority by level, the credentials from mode
600 files, and errors that never name a secret. Nothing leaves the
machine.

## Not done yet

* An end-to-end run against the simulated night (`docs/demo.md`) with a
  local SMTP catcher.
* Acknowledging from the message itself (a reply or a link); acknowledgement
  is on the console only.
* Quiet hours or an on-call rota (who is paged depends on the night); for now
  the command hook's program decides.

## What is critical

`critical` means **a person must act now**, the roof above all (JDE
2026-12-11: "phone notifications should be reserved only when human
intervention is required ... like the dome is stuck open. Losing the night
doesn't count"). It is: the safety supervisor unreachable, its `critical`
list (an E-stop, automatic fault clearing stopped, an expired operator duty,
an enclosure found open in a watch-only mode, a close blocked by the park
interlock, and a close that has not reached CLOSED within
`close_stuck_critical`, 600 s), and a notifier source that fails. A
telescope that gave up or lost frames, a dropped-telescope incident, a
quarantined lease or sequencer and a spectrograph marked down are `alarm`:
robofast closes or carries on, and the morning report has them. Send phones
`min_level: critical` with a `raise_after` so a missed query pages nobody.

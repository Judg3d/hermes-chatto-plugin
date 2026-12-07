# Chatto plugin for Hermes Agent: user guide

This guide explains how to set up and run the Chatto platform plugin. It assumes that you already run Hermes Agent and have a self-hosted Chatto server.

## Overview and how the bot behaves

The plugin lets one Hermes profile act as one Chatto bot account. The bot:

- answers in direct messages (DMs) and in rooms;
- starts a new thread for a mention in a default room;
- shows Online while the Hermes gateway runs;
- adds a reaction while it works on a reply.

| Where you write | What the bot does |
|---|---|
| Direct message | Answers every message. Replies in the DM. Never starts a thread. |
| Default room | Answers when you mention it, or when you reply to one of its messages. A mention that is not a reply starts a new thread. A reply is answered in the room, or in its thread if the message is already in one. |
| Thread the bot joined | Answers without a mention. |
| Room in `CHATTO_NO_THREAD_CHANNELS` | Answers when mentioned. Replies in the room. |
| Room in `CHATTO_FREE_RESPONSE_CHANNELS` | Answers every message. Replies in the room. |

A reply to a message never starts a thread. The bot answers in the room, or in the thread that the message is in.

If a message mentions other users but not the bot, the bot ignores it. This is the default (`CHATTO_IGNORE_NO_MENTION=true`).

## Prerequisites on the Chatto side

You need these items before you configure Hermes:

- a bot account and its API key;
- the bot added to each room, with the right permissions;
- the room IDs and user IDs that you plan to use.

The plugin is built and tested against Chatto 0.6.1 and uses the official `@chatto/client` SDK version 0.6.1. Other Chatto versions are not tested.

### Create the bot account

1. Sign in as a user who can create bots. On a fresh Chatto install, the `admin` role has `bot.create`.
2. Open **Server Admin**, then **Bots**.
3. Select **Create bot**. Enter a username and a display name.
4. Chatto shows the bot's API key one time. Save it now. You cannot see it again after you close the dialog.

To make another key later, open the bot's detail page, select **Integrations**, and create a new API key. API keys do not expire on their own. To replace a key, create the new key, move your setup to it, and then revoke the old key.

### Add the bot to rooms and grant permissions

A new bot has no permissions. It does not inherit the `everyone` role or the permissions of its owner. A bot's grants are also limited by its owner's current permissions, so the owner must also have the permissions that you grant.

For each room the bot should use:

1. Open the bot's **Permissions** tab.
2. In the **Joined** row at the top of the matrix, select the room and confirm the change. You need authority to add the bot to the room. Archived rooms cannot be joined.
3. Grant these permissions in that room's column:

| Permission | What it allows |
|---|---|
| `message.read` | Read messages in the room. |
| `message.post` | Post new messages. Includes `message.post-in-thread`. |
| `message.post-in-thread` | Reply in threads. |
| `message.react` | Add reactions. |
| `message.attach` | Upload files. |

Without these permissions, Chatto refuses the bot's requests. For direct messages, grant the same permissions in the **Direct messages** column.

A server-wide grant applies to every room. A room-column grant applies to that room only.

### Find room IDs and user IDs

Chatto IDs are opaque strings. Copy them from the Chatto interface. Do not type them by hand.

- **Room ID:** open the context menu for the room in the room list, and select **Copy room ID**.
- **User ID:** open the user's menu and select **Copy user ID**. The menu is also available from the room sidebar's profile view. Use this for each person in `CHATTO_ALLOWED_USERS`, and for the bot in `CHATTO_ALLOWED_BOTS`.

## Install

### One profile

Run this command in a terminal:

```sh
hermes plugins install https://github.com/Judg3d/hermes-chatto-plugin.git --enable
```

The repository is private. The Hermes host must reach it, and the Hermes user needs git read access to it (stored git credentials for the `https://` URL, or an SSH URL with a key the Hermes user can use).

Hermes also accepts `file://` URLs of a git repository. A bare local path such as `~/chatto-plugin` is not a local install: Hermes reads it as a GitHub `owner/repo` name and tries to download it from github.com. Hermes installs the committed code at `HEAD`, so commit your changes first.

After the install, Hermes prints `after-install.md` from the plugin directory.

### Node dependencies

The helper needs Node dependencies. Two cases:

- **You run the command in a terminal.** Hermes asks: `Install them into the plugin's own node_modules now? [y/N]`. Answer `y`.
- **No terminal (for example, a script).** Hermes skips the question. The helper is then built when the gateway starts. Hermes logs `Platform 'Chatto' dependencies missing — attempting install...` and runs `npm ci`.

If Hermes does not allow automatic installs, the plugin logs a warning. Run `npm ci` yourself in the plugin directory. `npm ci` builds the helper too. It needs Node.js 22 or newer.

## Setup

### Setup wizard

Run:

```sh
hermes gateway setup
```

Choose **Chatto**. The wizard asks these questions in order:

1. **Reconfigure Chatto?** Asked only when a Chatto API key is already saved. The wizard prints `Chatto: already configured`. The default is no. If you answer no, the wizard stops and saves nothing.
2. **Chatto server URL.** Must be a valid `http://` or `https://` URL. Otherwise nothing is saved.
3. **Bot API key.** If a key is already saved, the prompt says `(Enter keeps the saved key)`.
4. If the URL is plain `http://` and the host is not a loopback address, the wizard warns you and asks **Continue anyway?**. The default is no.
5. If the helper is built, the wizard checks the key and prints `Credentials work: this is the bot "<login>"`. If the check fails, it asks **Save them anyway?**. The default is no. If the helper is not built, the check is skipped.
6. The wizard saves `CHATTO_URL` and `CHATTO_API_KEY` to the current profile's `.env`.
7. **Allowed Chatto user IDs (comma-separated, leave empty for none).** If IDs are already saved, the prompt is **Other allowed Chatto user IDs (comma-separated, Enter to skip)** and the saved IDs are kept.
8. If no IDs are saved and you enter none, the wizard asks **Allow all users?** The default is no. If you answer no, it removes a saved `CHATTO_ALLOW_ALL_USERS` and prints a warning about who can reach the bot.
9. **Home room ID (leave empty to skip).** See [Scheduled messages](#scheduled-messages-home-room).

Restart the gateway after you finish: `hermes gateway restart`.

### Manual configuration

You can set the values in the profile `.env` file instead:

```sh
CHATTO_URL=https://chat.example.com
CHATTO_API_KEY=your-bot-api-key
CHATTO_ALLOWED_USERS=USER_ID
```

Boolean settings accept `true`, `1`, `yes`, `false`, `0` and `no`. Any other value uses the default.

## Settings reference

All settings come from `plugin.yaml`. The default for each setting is the value the code uses when the variable is not set.

| Setting | Default | Meaning |
|---|---|---|
| `CHATTO_URL` | none (required) | Base URL of the Chatto server, for example `https://chat.example.com`. |
| `CHATTO_API_KEY` | none (required) | Bot API key. |
| `CHATTO_ALLOWED_CHANNELS` | empty: all joined rooms | Comma-separated room IDs the bot listens in. `*` means every room. |
| `CHATTO_HOME_CHANNEL` | empty | Room ID for scheduled (cron) messages. |
| `CHATTO_ALLOWED_USERS` | empty: nobody | Comma-separated user IDs allowed to talk to the bot. `*` means everyone. |
| `CHATTO_ALLOW_ALL_USERS` | `false` | Allow every sender when `CHATTO_ALLOWED_USERS` is empty. |
| `CHATTO_REQUIRE_MENTION` | `true` | In rooms, require a mention or a reply to the bot. Direct messages never need one. |
| `CHATTO_AUTO_THREAD` | `true` | Start a new thread for a mention in a default room. A reply is not threaded. |
| `CHATTO_ALLOW_BOTS` | `none` | Which bot messages reach the agent: `none`, `mentions` (only bot messages that mention this bot), or `all`. |
| `CHATTO_ALLOWED_BOTS` | empty: any bot | Comma-separated bot user IDs. When set, only these bots pass `CHATTO_ALLOW_BOTS`. |
| `CHATTO_FREE_RESPONSE_CHANNELS` | empty | Comma-separated room IDs where no mention is needed. `*` means every room. |
| `CHATTO_FREE_RESPONSE_AUTO_THREAD` | `false` | Start threads in free-response rooms too. |
| `CHATTO_NO_THREAD_CHANNELS` | empty | Comma-separated room IDs where the bot replies in the room. A mention is still needed. `*` means every room. |
| `CHATTO_SHARED_SESSION_CHANNELS` | empty | Comma-separated room IDs where every sender shares one session, so one user's or bot's `/reset` clears it for all. Applies only to messages outside threads, so it changes little in a default room. See [Rooms, threads and DMs](#rooms-threads-and-dms). Group rooms only, not direct messages. `*` is not supported. |
| `CHATTO_SHARED_SESSION_UNLABELED` | `false` | In shared-session rooms Hermes puts `[sender name]` in front of each message so the agent can tell who wrote it. `true` removes that label. The agent then cannot tell senders apart. Hermes still tells the agent that messages carry this label, so a message that starts with `[Name]` can look labelled. Access checks still use the sender ID. |
| `CHATTO_IGNORE_NO_MENTION` | `true` | Ignore room messages that mention other users but not the bot. |
| `CHATTO_REACTIONS` | `true` | Add reactions while a reply is processing. |
| `CHATTO_MISSED_MESSAGE_BACKFILL` | `false` | After a reconnect, process recent messages the bot did not answer. |
| `CHATTO_MISSED_MESSAGE_BACKFILL_CHANNELS` | the allowed rooms plus the free-response rooms | Comma-separated room IDs to scan. `*` means every known room. If it is empty, the allowed and free-response rooms are used, and if those are empty too, nothing is scanned. |
| `CHATTO_MISSED_MESSAGE_BACKFILL_WINDOW_SECONDS` | `21600` (6 hours) | How far back to scan, in seconds. Minimum `60`. |
| `CHATTO_MISSED_MESSAGE_BACKFILL_LIMIT` | `100` | Most messages read per room. Range 1 to 500. |
| `CHATTO_MISSED_MESSAGE_BACKFILL_MAX_DISPATCHES` | `10` | Most messages processed per scan. Range 1 to 100. |
| `CHATTO_MISSED_MESSAGE_BACKFILL_MAX_ATTEMPTS` | `3` | Most times one message is processed again. Range 1 to 100. |

Numbers outside a range are moved to the nearest limit. An invalid `CHATTO_ALLOW_BOTS` value means `none`.

Hermes has one more access setting, `GATEWAY_ALLOW_ALL_USERS`. The plugin honours it. `GATEWAY_ALLOWED_USERS` is not used for Chatto messages.

## Access control

The plugin checks each sender in this order. Bot accounts are not checked here; see [Other bots and webhooks](#other-bots-and-webhooks).

1. A pairing grant that you approved in Hermes.
2. If `CHATTO_ALLOWED_USERS` is set, only the listed user IDs (or `*`) pass. `CHATTO_ALLOW_ALL_USERS` is not used in this case.
3. If `CHATTO_ALLOWED_USERS` is empty, the sender passes when `CHATTO_ALLOW_ALL_USERS=true` or `GATEWAY_ALLOW_ALL_USERS=true`.
4. Otherwise the message is dropped.

Dropped messages never reach Hermes. Because of this, a sender cannot ask Chatto for a Hermes pairing code. Add the user ID to `CHATTO_ALLOWED_USERS` instead.

`CHATTO_ALLOWED_CHANNELS` limits the rooms the bot listens in. It does not give anyone access.

If no allowlist is set and allow-all is off, the log shows one warning:

```text
Chatto messages are being denied because no allowlist is configured. Set CHATTO_ALLOWED_USERS (Chatto user IDs) or CHATTO_ALLOW_ALL_USERS=true for open access.
```

## Rooms, threads and DMs

- **Threads.** Follow-up messages in a thread the bot joined do not need a mention.
- **Free-response rooms.** Set `CHATTO_FREE_RESPONSE_AUTO_THREAD=true` if you want the bot to start threads there too.
- **Shared sessions.** `CHATTO_SHARED_SESSION_CHANNELS` lists rooms where every sender shares one Hermes session. By default, each sender in a room has their own session outside threads. The setting applies only to messages outside threads. A default room starts a new thread for each mention, so it takes effect only in rooms that are also in `CHATTO_NO_THREAD_CHANNELS` or `CHATTO_FREE_RESPONSE_CHANNELS` (with `CHATTO_FREE_RESPONSE_AUTO_THREAD=false`), or when `CHATTO_AUTO_THREAD=false`. In a listed room, all senders share the conversation context, `/reset`, `/stop` and `/resume`, and approvals. Any admitted sender, including an admitted bot, can `/approve` a command that another sender triggered, unless Hermes `approvals.approvers` is restricted in `config.yaml`. In a room that needs a mention, `/approve` needs the mention first, like every command: `@bot /approve`. `/yolo` cannot be turned on in a listed room. Adding or removing a room changes that room's session key. The next message starts a fresh session and the old one is left behind. The setting needs a Hermes version from 2026-11-08 or later. An older Hermes ignores it without an error.
- **Busy mode.** If two senders post at the same time, Hermes's default busy mode (`display.busy_input_mode: interrupt`) lets the second message interrupt the first turn. Set `display.busy_input_mode: queue` to make them wait in line. This is a global Hermes setting.
- **Loops.** `/loop` started in a shared room is not supported. Its ticks run in a per-sender session (a Hermes limitation).
- **Per-room prompts and skills.** The root `chatto:` block in Hermes `config.yaml` supports `channel_prompts` (room ID to prompt, applied every turn) and `channel_skill_bindings` (a list of `{id, skills}`, loaded when a session starts, so an existing session needs `/new` or `/reset`). Both are keyed by room ID, like the Hermes Discord adapter. Threads use their room's entry.

  ```yaml
  chatto:
    channel_prompts:
      "R0123456789abcd": "Answer briefly."
    channel_skill_bindings:
      - id: "R0123456789abcd"
        skills: [my-skill]
  ```

## Commands and approvals

Chatto has no command picker. Commands are plain text.

- In direct messages, free-response rooms and threads the bot joined, send the command alone. For example: `/new` or `/compress`.
- In a room that needs a mention, put the mention first: `@bot /new`.
- When the agent asks for approval, reply with `/approve` or `/deny`.

## Files, media, streaming and reactions

**Reactions.** While the bot works on a reply, it adds the `eyes` reaction. When the reply finishes, the bot changes it to `white_check_mark` (success) or `x` (failure). Set `CHATTO_REACTIONS=false` to turn this off.

**Files you send to the bot.** Hermes receives images and files that you attach to a message. A file over the inbound size limit in [Limits](#limits), or a file that cannot be read, is skipped. Its log line is `Chatto attachment could not be cached`. The text of the message still reaches the agent.

**Files the agent sends to you.** The agent includes `MEDIA:/absolute/path/to/file` in its reply. The plugin uploads the file as an attachment. The server enforces the file size limit.

**Streaming.** Hermes sends a reply in pieces, and the plugin edits one message as the text arrives. Streaming is off by default. To turn it on:

```sh
hermes config set streaming.enabled true
```

Then restart the gateway. If a reply is longer than 10,000 bytes, the rest of the reply is posted as new messages.

**Typing.** The bot shows a typing indicator while it works.

## Scheduled messages (home room)

Set `CHATTO_HOME_CHANNEL` to a room ID. Hermes cron jobs that deliver to Chatto post their results to that room. The plugin sends text and files for these jobs.

A cron job or `hermes send` can also deliver to a specific room or thread: use `deliver: chatto:<room ID>` or `chatto:<room ID>:<root message ID>`. With a root message ID, the message lands in the thread that starts at that message. This works for channel rooms and DMs.

## Other bots and webhooks

By default, the plugin ignores messages from bot accounts. This includes Chatto incoming webhooks, because a webhook posts as its bot account.

- `CHATTO_ALLOW_BOTS=mentions`: a bot message reaches the agent only if it mentions this bot.
- `CHATTO_ALLOW_BOTS=all`: every bot message that passes the room rules reaches the agent.
- `CHATTO_ALLOWED_BOTS`: a list of bot user IDs. When it is set, only these bots pass.

Bot accounts are not checked against `CHATTO_ALLOWED_USERS`. With `CHATTO_ALLOW_BOTS` set to `mentions` or `all` and `CHATTO_ALLOWED_BOTS` empty, any bot account or incoming webhook can reach the agent, as long as the room rules pass. Set `CHATTO_ALLOWED_BOTS` whenever `CHATTO_ALLOW_BOTS` is not `none`.

A message that mentions another bot, and does not mention this bot, is dropped in rooms. This includes joined threads and free-response rooms. It is not dropped in a DM, or when it also mentions this bot. Messages from the bot account that this plugin uses are always ignored, including webhook posts that use that account.

The plugin does not create or manage webhooks. It also does not use Chatto outbound webhooks. To create an incoming webhook, use the bot's **Integrations** tab in Chatto.

## Missed-message backfill

Backfill is off by default. When it is on:

1. After the gateway reconnects to Chatto, the plugin waits at least 60 seconds since the last scan, then scans.
2. The scan reads the last `CHATTO_MISSED_MESSAGE_BACKFILL_WINDOW_SECONDS` seconds of each room in `CHATTO_MISSED_MESSAGE_BACKFILL_CHANNELS`, up to `..._LIMIT` messages per room.
3. It processes messages that the bot did not answer. It stops after `..._MAX_DISPATCHES` messages in one scan. A message is processed at most `..._MAX_ATTEMPTS` times.

If `CHATTO_MISSED_MESSAGE_BACKFILL_CHANNELS`, `CHATTO_ALLOWED_CHANNELS` and `CHATTO_FREE_RESPONSE_CHANNELS` are all empty, the scan covers no rooms and logs nothing. Set `CHATTO_MISSED_MESSAGE_BACKFILL_CHANNELS` to room IDs, or to `*` for every known room.

The plugin keeps a small local record of what it has handled. If that record cannot be read, the scan is skipped and the log shows `Chatto missed-message backfill skipped: ledger unavailable`.

## Multiple bots (profiles)

Use one Hermes profile for each Chatto bot.

1. Create the profile:

   ```sh
   hermes profile create bot2
   ```

2. Install and enable the plugin in that profile:

   ```sh
   hermes -p bot2 plugins install https://github.com/Judg3d/hermes-chatto-plugin.git --enable
   ```

3. Set `CHATTO_URL`, `CHATTO_API_KEY` and the allowlist in that profile's `.env` file. Do not expect them to be copied from another profile.
4. Restart the gateway: `hermes gateway restart`.

With two or more profiles that have the plugin enabled, one gateway process runs them all. Each profile gets its own helper and its own sessions, memory and configuration.

**Isolation warning.** Profiles are separate in chat, but they run as the same operating system user. An agent with terminal access can read the files of another profile, including its `.env` file and its API key. If two bots must not see each other's secrets, run them in separate Hermes installs or in separate containers.

## Security notes

- **Use HTTPS.** The plugin warns when the API key would be sent over plain `http://` to a host that is not a loopback address: `Chatto API key is sent over plain http to a non-loopback host`. The setup wizard asks you to confirm.
- **Protect the `.env` file.** The API key is stored in the profile's `.env` file. Limit who can read that file.
- **Limited helper environment.** The Node helper gets only a small set of environment variables. These include `PATH`, `HOME`, `LANG`, `TZ`, the proxy variables and `NODE_EXTRA_CA_CERTS`. Use `NODE_EXTRA_CA_CERTS` if your Chatto server uses a private certificate authority.
- **Strict media delivery.** On a public bot, set `HERMES_MEDIA_DELIVERY_STRICT=1` for the profile that launched the gateway (or `gateway.strict: true` in its `config.yaml`). For each other profile that the gateway serves, set `gateway.strict: true` in that profile's `config.yaml`, because Hermes ignores the variable there. Strict mode sends `MEDIA:` files only from Hermes's cache, from directories in `HERMES_MEDIA_ALLOW_DIRS` (`gateway.media_delivery_allow_dirs`), or from files modified in the last 10 minutes. This limits what a prompt can send, but it does not block every file: a fresh copy of a readable file outside the denylist still passes. To close that path, set `HERMES_MEDIA_TRUST_RECENT_FILES=0` or `gateway.trust_recent_files: false`.
- **Rotate keys.** Create a new API key, update the `.env` file, restart the gateway, and then revoke the old key in Chatto.

## Troubleshooting

Hermes writes gateway logs to `logs/gateway.log` and warnings and errors to `logs/errors.log` in the Hermes home directory.

| Symptom | Cause | Fix |
|---|---|---|
| The bot does not answer. The log shows `Chatto messages are being denied because no allowlist is configured.` | No allowlist and allow-all is off. | Set `CHATTO_ALLOWED_USERS` to the sender's user ID, or set `CHATTO_ALLOW_ALL_USERS=true`. Restart the gateway. |
| The bot does not answer, and the log has no warning. | The sender is not in `CHATTO_ALLOWED_USERS`. The drop is logged only at debug level. | Add the user ID to `CHATTO_ALLOWED_USERS`. |
| The bot does not answer in a room. | The bot is not mentioned, or the room is not in `CHATTO_ALLOWED_CHANNELS` when that list is set. | Mention the bot, or add a free-response room with `CHATTO_FREE_RESPONSE_CHANNELS`. |
| Chatto does not appear after install. The log shows `Chatto helper is not built and installs are disabled; run npm ci in the plugin directory`. | Automatic installs are disabled. | Run `npm ci` in the plugin directory. Restart the gateway. |
| The log shows `Chatto helper install failed (npm exit code N)`. | `npm ci` failed. | Check that Node.js is version 22 or newer. Run `npm ci` in the plugin directory and read the error. |
| The log shows `Chatto requires CHATTO_URL and CHATTO_API_KEY`. | One of the two required values is missing. | Set both values in the profile `.env` file. |
| The log shows `Chatto SDK connection failed; check bot key, URL and SDK build`. | Wrong URL or key, or the helper is not built. | Check `CHATTO_URL` and `CHATTO_API_KEY`. Check that `npm ci` completed. |
| Chatto returns a permission error. | The bot is not in the room, or it lacks a permission. | Add the bot to the room with the **Joined** row. Grant the five permissions in [Add the bot to rooms and grant permissions](#add-the-bot-to-rooms-and-grant-permissions). |
| Files from the agent are sent as text, not as attachments. | An older plugin version without the `MEDIA:` hint. | Update the plugin and restart the gateway. |
| Streaming edits are not visible. | `streaming.enabled` is `false`. | Run `hermes config set streaming.enabled true`. Restart the gateway. |
| `hermes plugins install` with a local path fails with `Could not download the plugin`. | Hermes reads a bare path as a GitHub `owner/repo` name. | Use a git URL, or a `file://` URL of a git repository. Commit your changes first. |
| The log shows `Chatto message dispatch failed`. | Hermes raised an error while it handled a message. | Read `logs/errors.log` in the Hermes home directory. The plugin does not log message text. |
| The log shows `Chatto API key is sent over plain http to a non-loopback host`. | The URL uses `http://`. | Use an `https://` URL. |
| The log shows `Chatto attachment could not be cached`. | The file is larger than 10 MiB or could not be read. | Send a smaller file. |
| The log shows `Chatto missed-message backfill skipped: ledger unavailable`. | The local backfill record cannot be read. | Restart the gateway. If the line returns, read `logs/errors.log`. |
| Backfill never replays old messages. | Backfill is off, the message is outside the window, or no backfill rooms are set (`CHATTO_MISSED_MESSAGE_BACKFILL_CHANNELS`, `CHATTO_ALLOWED_CHANNELS` and `CHATTO_FREE_RESPONSE_CHANNELS` are all empty). | Set `CHATTO_MISSED_MESSAGE_BACKFILL=true`. Set `CHATTO_MISSED_MESSAGE_BACKFILL_CHANNELS` to room IDs or `*`. Or raise `CHATTO_MISSED_MESSAGE_BACKFILL_WINDOW_SECONDS`. |
| A bot's messages are ignored. | `CHATTO_ALLOW_BOTS` is `none`, or the bot is not in `CHATTO_ALLOWED_BOTS`. | Set `CHATTO_ALLOW_BOTS` to `mentions` or `all`, and check the list. |

## Limits

- **Message length.** The plugin sends replies in pieces of up to 8,000 characters. Chatto's limit for a message body, on create and on edit, is 10,000 bytes, not characters. So 8,000 characters of non-Latin text can exceed it, and Chatto then refuses that piece.
- **Captions.** A file caption is cut at 10,000 bytes.
- **Inbound files.** Each file can be up to 10 MiB.
- **Outbound files.** The server enforces the file size limit.
- **Backfill mentions.** During a missed-message backfill scan, a missed room message that names more than 20 other handles (`@name`) and does not mention the bot is skipped. This does not apply to live messages or to DMs.
- **Deleting messages.** The plugin cannot delete messages.
- **Webhooks.** The plugin cannot create or manage Chatto webhooks.

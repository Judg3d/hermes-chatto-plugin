# Chatto plugin for Hermes Agent

The Chatto plugin connects one Hermes profile to one Chatto bot account on a self-hosted Chatto server. A small Node helper uses the official `@chatto/client` SDK for all Chatto traffic.

> **This project is vibe-coded.** AI coding agents wrote most of the code and documentation under human direction. It has unit tests, CI, AI-run audits and live tests against a real Hermes and Chatto setup, but no independent human code review. Read the code before you give its bot access to anything important.

## What it supports

- Direct messages and room messages, with threads
- Text, images and files, in both directions
- Reactions while a reply is processing, and streamed edits
- Scheduled (cron) delivery to a home room, or to any room or thread by ID
- Optional replay of messages the bot missed while it was disconnected

## Requirements

- Hermes Agent with plugin support (the plugin is built for the stable Hermes release 0.23.6)
- Node.js 22 or newer (see `engines` in `package.json`)
- A self-hosted Chatto server that you can reach over HTTPS (the plugin is built and tested against Chatto 0.6.1, using the `@chatto/client` SDK 0.6.1)
- A Chatto bot account and its API key

## Install

1. Install the plugin into your profile. The repository is private, so the Hermes user needs git read access to it:

   ```sh
   hermes plugins install https://github.com/Judg3d/hermes-chatto-plugin.git --enable
   ```

2. If Hermes did not build the Node helper, run `npm ci` in the plugin directory.
3. Run `hermes gateway setup` and choose Chatto. Or set the two required variables in the profile `.env` file (see below).
4. In Chatto, add the bot to each room it should use and grant it the permissions listed in [DOCS.md](DOCS.md#add-the-bot-to-rooms-and-grant-permissions).
5. Set `CHATTO_ALLOWED_USERS` to the Chatto user IDs that may talk to the bot. Then restart the gateway with `hermes gateway restart`.

Minimal `.env` for one profile:

```sh
CHATTO_URL=https://chat.example.com
CHATTO_API_KEY=your-bot-api-key
CHATTO_ALLOWED_USERS=USER_ID
```

## Room types

| Where | Mention needed | Reply goes to |
|---|---|---|
| Direct message | No | The direct message |
| Room (default) | Yes | A new thread |
| Room in `CHATTO_NO_THREAD_CHANNELS` | Yes | The room |
| Room in `CHATTO_FREE_RESPONSE_CHANNELS` | No | The room |

A message inside a thread that the bot has joined does not need a mention.

## Documentation

The full guide is in [DOCS.md](DOCS.md). It covers Chatto setup, every setting, access control, commands, files, scheduled messages, multiple bots, security and troubleshooting.

## Develop

- Python: `pip install -r requirements-dev.txt`, then `pytest`, `ruff check`, `ruff format --check`.
- Node: `npm test`.
- CI runs the same checks on every branch push and tag (jobs `ruff` and `test`).

## License

MIT. See [LICENSE](LICENSE).

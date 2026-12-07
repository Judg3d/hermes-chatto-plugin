"""Chatto setup wizard (``hermes gateway setup`` and ``hermes setup``): server URL, bot API key (checked live), access, home room."""

from __future__ import annotations

import asyncio
from urllib.parse import urlsplit


async def _bot_login(url: str, api_key: str) -> str:
    from .bridge import SDKBridge

    bridge = SDKBridge()
    try:
        result = await bridge.start(url, api_key, realtime=False)
        return result["viewer"].get("login", "")
    finally:
        await bridge.close()


def _ids(raw: str) -> list[str]:
    return list(dict.fromkeys(uid for part in raw.split(",") if (uid := part.strip())))


def interactive_setup() -> None:
    """Guide the user through Chatto setup. Hermes imports are lazy: Hermes is only present at run time."""
    from hermes_cli.cli_output import (
        print_header,
        print_info,
        print_success,
        print_warning,
        prompt,
        prompt_yes_no,
    )
    from hermes_cli.config import (
        get_env_value,
        remove_env_value,
        save_env_value,
    )
    from hermes_cli.setup_platforms import declines_reconfigure

    from .adapter import (
        UNSAFE_URL_CHARS,
        _bool,
        check_requirements,
        key_sent_in_clear,
    )
    from .bridge import BridgeError

    print_header("Chatto")
    if declines_reconfigure("Chatto", "Reconfigure Chatto?", "CHATTO_API_KEY"):
        return
    print_info("In Chatto, create a bot and copy its API key.")
    url = prompt("Chatto server URL", get_env_value("CHATTO_URL") or None) or ""
    url = url.strip().rstrip("/")
    if not url:
        print_warning("A server URL is required; nothing was saved.")
        return
    if not url.startswith(("http://", "https://")):
        print_warning("The URL must start with http:// or https://; nothing was saved.")
        return
    try:
        _ = urlsplit(url).hostname  # raises ValueError on e.g. an unclosed IPv6 bracket
        bad_url = bool(UNSAFE_URL_CHARS.search(url))
    except ValueError:
        bad_url = True
    if bad_url:
        print_warning("The URL is malformed or has spaces; nothing was saved.")
        return
    saved_key = get_env_value("CHATTO_API_KEY") or ""
    key = (
        prompt(
            "Bot API key (Enter keeps the saved key)" if saved_key else "Bot API key",
            password=True,
        )
        or ""
    ).strip() or saved_key
    if not key:
        print_warning("A bot API key is required; nothing was saved.")
        return
    if key_sent_in_clear(url):
        print_warning(
            "The bot API key would be sent over plain http to a non-loopback host."
        )
        if not prompt_yes_no("Continue anyway?", False):
            return
    if check_requirements():
        try:
            login = asyncio.run(_bot_login(url, key))
        except BridgeError as exc:  # message carries only a code, never the key
            print_warning(f"Couldn't verify the credentials ({exc}).")
            if not prompt_yes_no("Save them anyway?", False):
                return
        else:
            print_success(f'Credentials work: this is the bot "{login}"')
    else:
        print_info(
            "Credential check skipped: the Node helper isn't built. Run `npm ci` in the plugin directory."
        )
    save_env_value("CHATTO_URL", url)
    save_env_value("CHATTO_API_KEY", key)
    print_success("Chatto credentials saved")

    print()
    print_info("🔒 Security: only allowlisted Chatto users can talk to your bot.")
    saved_ids = _ids(get_env_value("CHATTO_ALLOWED_USERS") or "")
    if saved_ids:
        print_info(f"   Already allowed: {', '.join(saved_ids)}")
    raw = (
        prompt("Other allowed Chatto user IDs (comma-separated, Enter to skip)")
        if saved_ids
        else prompt("Allowed Chatto user IDs (comma-separated, leave empty for none)")
    ) or ""
    allowed = _ids(",".join([*saved_ids, raw]))
    if allowed:
        save_env_value("CHATTO_ALLOWED_USERS", ",".join(allowed))
        print_success("Chatto allowlist configured")
    elif prompt_yes_no("Allow all users?", False):
        save_env_value("CHATTO_ALLOW_ALL_USERS", "true")
    else:
        remove_env_value("CHATTO_ALLOW_ALL_USERS")
        if _bool(get_env_value("GATEWAY_ALLOW_ALL_USERS"), False):
            print_warning(
                "GATEWAY_ALLOW_ALL_USERS is set, so every Chatto user can still talk to the bot."
            )
        else:
            print_warning(
                "The bot will ignore everyone until CHATTO_ALLOWED_USERS is set."
            )

    print()
    print_info(
        "📬 Home room: where Hermes delivers cron job results and notifications."
    )
    home = (prompt("Home room ID (leave empty to skip)") or "").strip()
    if home:
        save_env_value("CHATTO_HOME_CHANNEL", home)

    print()
    print_info(
        "In Chatto, add the bot to each room and grant it message.read, message.post,"
    )
    print_info("message.post-in-thread, message.react and message.attach.")
    print_info(
        "In rooms the bot answers only when mentioned, unless the room is in CHATTO_FREE_RESPONSE_CHANNELS."
    )

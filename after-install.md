# Chatto plugin: next steps

Follow these steps to connect the bot.

1. Build the Node helper. If the install did not build it, run `npm ci` in the plugin directory. Use Node.js 22 or newer. Hermes also tries this when the gateway starts.

2. Connect the bot. Run the setup and choose Chatto:

   ```sh
   hermes gateway setup
   ```

   Enter the Chatto server URL and the bot API key. You can also set `CHATTO_URL` and `CHATTO_API_KEY` in this profile's `.env` file.

3. In Chatto, add the bot to each room it should use. Open the bot's Permissions tab and select the room in the Joined row. Then grant the bot these permissions in that room:

   - `message.read`
   - `message.post`
   - `message.post-in-thread`
   - `message.react`
   - `message.attach`

4. Set `CHATTO_ALLOWED_USERS` in this profile's `.env` file to the Chatto user IDs that may talk to the bot. Until you do, the bot ignores everyone unless `CHATTO_ALLOW_ALL_USERS` or `GATEWAY_ALLOW_ALL_USERS` is `true`.

5. Restart the gateway:

   ```sh
   hermes gateway restart
   ```

6. Test. In a room, send `@bot hi`. In a direct message, send `hi`.

The full guide is `DOCS.md` in the plugin directory. It covers the settings, room types, access control and troubleshooting.

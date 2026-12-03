# V4ltrix Deobfuscator

Discord bot for **Luraph 14.7 – 15.1**. No premium engines.

## Railway

1. Upload this folder / connect the repo.
2. Variables → add:
   ```
   DISCORD_TOKEN=your_bot_token
   ```
3. Deploy (Dockerfile). **No** custom start command needed.
4. Invite the bot with `applications.commands` + `bot` + **Message Content Intent** ON in the Discord Developer Portal.

## Commands

| Command | Action |
|---------|--------|
| `.help` / `.commands` | Help |
| `.detect` | Detect obfuscator |
| `.l` | Behaviour / env trace |
| `.l2` | Trace (longer timeout) |
| `.lph` | Full Luraph deob attempt |
| `.lph2` | Same as `.lph` (longer timeout) |
| `.protos` | Protos / constants JSON |
| `.minify` | Minify Lua |
| `.get <URL>` | Download raw file |
| `.upload` / `.up` | Deob attached file |
| `.win` | Status |

Usage: attach `.lua` / `.txt`, pass a raw URL, or reply to a file.

## Optional env

| Var | Default |
|-----|---------|
| `DISCORD_TOKEN` | **required** |
| `DEOB_TIMEOUT` | 50 |
| `MAX_INPUT_BYTES` | 3145728 |
| `NODE_BIN` | node |

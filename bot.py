"""
V4ltrix Deobfuscator — Discord bot
Commands: .l .protos .detect .lph .l2 .lph2 .help .minify .get .upload .win .commands
Railway: set DISCORD_TOKEN only.
Supports Luraph 14.x – 15.1 (no premium engines).
"""
from __future__ import annotations

import asyncio
import io
import logging
import os
import re
import shutil
import subprocess
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Optional

import discord
from discord.ext import commands

# ───────────────────────── config ─────────────────────────
TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
PREFIX = "."
ROOT = Path(__file__).resolve().parent
ENGINE = ROOT / "engine"
DEOB_JS = ENGINE / "deob.js"
LUAU = ENGINE / "bin" / "luau"
LUAU_AST = ENGINE / "bin" / "luau-ast"
NODE = os.environ.get("NODE_BIN", "node")
MAX_INPUT = int(os.environ.get("MAX_INPUT_BYTES", str(3 * 1024 * 1024)))
DEFAULT_TIMEOUT = int(os.environ.get("DEOB_TIMEOUT", "50"))
COLOR = 0x7C3AED  # violet
BOT_NAME = "V4ltrix Deobfuscator"

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("v4ltrix")

intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)

# ───────────────────────── helpers ─────────────────────────

def embed(title: str, desc: str = "", color: int = COLOR) -> discord.Embed:
    e = discord.Embed(title=title, description=desc, color=color)
    e.set_footer(text=BOT_NAME)
    return e


def detect_version(source: str) -> str:
    head = source[:5000]
    m = re.search(r"Luraph Obfuscator v(\d+\.\d+)", head, re.I)
    if m:
        return f"Luraph v{m.group(1)}"
    if re.search(r"Luraph\s+v?15", head, re.I):
        return "Luraph v15"
    if "LPH%" in head or "LPH_ENC" in head:
        return "Luraph v14.x (LPH markers)"
    if "IronBrew" in head or "IB_MAX" in head:
        return "IronBrew (not supported in this build)"
    if "return setmetatable({" in head[:800]:
        return "Likely Luraph VM (setmetatable bootstrap)"
    if len(source) > 500 and source.count("function") < 3:
        return "Unknown / heavy obfuscation"
    return "Unknown / not detected"


def simple_minify(src: str) -> str:
    """Conservative minify: strip comments and blank lines, keep strings safe-ish."""
    out = []
    i = 0
    n = len(src)
    while i < n:
        c = src[i]
        # long comment --[[ ]]
        if src.startswith("--[[", i):
            end = src.find("]]", i + 4)
            i = n if end < 0 else end + 2
            continue
        # line comment
        if src.startswith("--", i):
            while i < n and src[i] not in "\n\r":
                i += 1
            continue
        # strings
        if c in "'\"":
            q = c
            out.append(c)
            i += 1
            while i < n:
                ch = src[i]
                out.append(ch)
                if ch == "\\" and i + 1 < n:
                    out.append(src[i + 1])
                    i += 2
                    continue
                i += 1
                if ch == q:
                    break
            continue
        # long strings [[ ]]
        if src.startswith("[[", i) or src.startswith("[=[", i):
            # simplified: find matching ]
            m = re.match(r"\[(=*)\[", src[i:])
            if m:
                eq = m.group(1)
                close = f"]{eq}]"
                j = src.find(close, i + len(m.group(0)))
                if j < 0:
                    out.append(src[i:])
                    break
                out.append(src[i : j + len(close)])
                i = j + len(close)
                continue
        out.append(c)
        i += 1
    text = "".join(out)
    lines = [ln.rstrip() for ln in text.splitlines()]
    lines = [ln for ln in lines if ln.strip()]
    return "\n".join(lines) + ("\n" if lines else "")


async def fetch_url(url: str) -> str:
    import requests

    def _get():
        r = requests.get(url, timeout=30, headers={"User-Agent": "V4ltrixDeobfuscator/1.0"})
        r.raise_for_status()
        return r.content

    data = await asyncio.to_thread(_get)
    if len(data) > MAX_INPUT:
        raise ValueError(f"File too large ({len(data)} bytes, max {MAX_INPUT})")
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


async def get_source_from_message(message: discord.Message, args: str) -> tuple[str, str]:
    """Return (source, filename) from attachment, URL arg, or reply."""
    # attachment
    for att in message.attachments:
        if att.size and att.size > MAX_INPUT:
            raise ValueError(f"Attachment too large ({att.size} bytes)")
        data = await att.read()
        name = att.filename or "input.lua"
        try:
            return data.decode("utf-8"), name
        except UnicodeDecodeError:
            return data.decode("latin-1"), name

    # URL in args
    url = args.strip().split()[0] if args.strip() else ""
    if url.startswith("http://") or url.startswith("https://"):
        src = await fetch_url(url)
        return src, "download.lua"

    # reply with attachment
    if message.reference and message.reference.message_id:
        try:
            ref = await message.channel.fetch_message(message.reference.message_id)
            for att in ref.attachments:
                data = await att.read()
                name = att.filename or "input.lua"
                try:
                    return data.decode("utf-8"), name
                except UnicodeDecodeError:
                    return data.decode("latin-1"), name
            if ref.content and ("http://" in ref.content or "https://" in ref.content):
                m = re.search(r"https?://\\S+", ref.content)
                if m:
                    return await fetch_url(m.group(0).rstrip("><)")), "download.lua"
        except Exception:
            pass

    raise ValueError("Attach a `.lua` / `.txt` file, pass a raw URL, or reply to a message with a file.")


def run_deob(source: str, *, mode: str = "full", timeout: int = DEFAULT_TIMEOUT) -> dict:
    """
    mode:
      full   -> node deob.js (lift)
      trace  -> --no-devirt
      detect -> --detect
      protos -> full + collect .protos.json
    """
    if not DEOB_JS.is_file():
        return {"ok": False, "error": "Engine missing (engine/deob.js)."}
    timeout = max(15, min(int(timeout), 90))
    work = Path(tempfile.mkdtemp(prefix="v4ltrix_"))
    try:
        inp = work / "input.lua"
        out = work / "output.lua"
        inp.write_bytes(source.encode("utf-8", errors="latin-1"))

        env = os.environ.copy()
        env["PATH"] = str(ENGINE / "bin") + os.pathsep + env.get("PATH", "")

        cmd = [NODE, str(DEOB_JS), str(inp), "-o", str(out), "--timeout", str(timeout)]
        if mode == "trace":
            cmd.append("--no-devirt")
        if mode == "detect":
            cmd = [NODE, str(DEOB_JS), str(inp), "--detect"]

        t0 = time.time()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(ENGINE),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout + 25,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"Timed out after {timeout}s", "elapsed": timeout}

        elapsed = round(time.time() - t0, 2)
        log_txt = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()

        if mode == "detect":
            return {
                "ok": True,
                "detect_log": log_txt[-4000:],
                "version": detect_version(source),
                "elapsed": elapsed,
            }

        result = ""
        if out.is_file() and out.stat().st_size > 0:
            result = out.read_text(encoding="utf-8", errors="replace")

        protos = None
        for cand in work.rglob("*.protos.json"):
            try:
                protos = cand.read_text(encoding="utf-8", errors="replace")
                break
            except Exception:
                pass
        # engine may write next to output
        side = Path(str(out) + ".protos.json")
        if protos is None and side.is_file():
            protos = side.read_text(encoding="utf-8", errors="replace")

        return {
            "ok": bool(result.strip()),
            "output": result,
            "protos": protos,
            "log": log_txt[-6000:],
            "elapsed": elapsed,
            "version": detect_version(source),
            "returncode": proc.returncode,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


async def send_result(
    message: discord.Message,
    *,
    title: str,
    result: dict,
    filename: str = "deobfuscated.lua",
):
    if not result.get("ok") and not result.get("output"):
        err = result.get("error") or "No output recovered."
        log_tail = (result.get("log") or "")[-1500:]
        e = embed(f"❌ {title}", f"{err}\n\n```\n{log_tail}\n```" if log_tail else err, 0xEF4444)
        if result.get("version"):
            e.add_field(name="Detected", value=result["version"], inline=True)
        if result.get("elapsed") is not None:
            e.add_field(name="Time", value=f"{result['elapsed']}s", inline=True)
        await message.reply(embed=e, mention_author=False)
        return

    output = result.get("output") or ""
    e = embed(f"✅ {title}")
    e.add_field(name="Detected", value=result.get("version") or "?", inline=True)
    e.add_field(name="Time", value=f"{result.get('elapsed', '?')}s", inline=True)
    e.add_field(name="Size", value=f"{len(output)} bytes", inline=True)

    files = []
    if output:
        data = output.encode("utf-8", errors="replace")
        if len(data) > 7_500_000:
            # zip it
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
                z.writestr(filename, data)
            buf.seek(0)
            files.append(discord.File(buf, filename=filename.rsplit(".", 1)[0] + ".zip"))
        else:
            files.append(discord.File(io.BytesIO(data), filename=filename))

    await message.reply(embed=e, files=files, mention_author=False)


# ───────────────────────── events ─────────────────────────

@bot.event
async def on_ready():
    log.info("Logged in as %s (%s)", bot.user, bot.user.id if bot.user else "?")
    await bot.change_presence(
        activity=discord.Activity(type=discord.ActivityType.watching, name=".help | V4ltrix")
    )


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    if not message.content.startswith(PREFIX):
        return

    raw = message.content[len(PREFIX) :].strip()
    if not raw:
        return
    parts = raw.split(maxsplit=1)
    cmd = parts[0].lower()
    args = parts[1] if len(parts) > 1 else ""

    handlers = {
        "help": cmd_help,
        "commands": cmd_help,
        "detect": cmd_detect,
        "l": cmd_l,
        "l2": cmd_l2,
        "lph": cmd_lph,
        "lph2": cmd_lph2,
        "protos": cmd_protos,
        "minify": cmd_minify,
        "get": cmd_get,
        "upload": cmd_upload,
        "up": cmd_upload,
        "win": cmd_win,
    }
    fn = handlers.get(cmd)
    if not fn:
        return
    try:
        await fn(message, args)
    except Exception as exc:
        log.exception("command %s failed", cmd)
        await message.reply(
            embed=embed("❌ Error", str(exc)[:1500], 0xEF4444),
            mention_author=False,
        )


# ───────────────────────── commands ─────────────────────────

async def cmd_help(message: discord.Message, args: str):
    e = embed(
        f"📜 {BOT_NAME}",
        "Prefix **`.`** — attach a `.lua` / `.txt` or pass a raw URL.\n"
        "Luraph **14.7 – 15.1** (no premium engines).",
    )
    e.add_field(
        name="🔧 Deobfuscation",
        value=(
            "`.l` — behaviour / env trace (`--no-devirt`)\n"
            "`.l2` — same as `.l` (extended timeout)\n"
            "`.lph` — Luraph deobfuscate (full lift attempt)\n"
            "`.lph2` — same as `.lph`\n"
            "`.protos` — dump protos/constants JSON when available\n"
            "`.detect` — detect protection / version"
        ),
        inline=False,
    )
    e.add_field(
        name="🧰 Tools",
        value=(
            "`.minify` — minify Lua source\n"
            "`.get <URL>` — download raw file\n"
            "`.upload` / `.up` — process attached file (alias for deob path)\n"
            "`.win` — status\n"
            "`.help` / `.commands` — this message"
        ),
        inline=False,
    )
    e.add_field(
        name="Usage",
        value="`.lph` + attachment   ·   `.detect https://.../script.lua`",
        inline=False,
    )
    await message.reply(embed=e, mention_author=False)


async def cmd_win(message: discord.Message, args: str):
    engine_ok = DEOB_JS.is_file() and LUAU.is_file()
    e = embed(
        f"💜 {BOT_NAME}",
        "Online and ready.\n"
        f"Engine: `{'OK' if engine_ok else 'MISSING'}`\n"
        "Target: Luraph 14.x – 15.1\n"
        "No premium / no paywall.",
    )
    e.add_field(name="Latency", value=f"{round(bot.latency * 1000)} ms", inline=True)
    e.add_field(name="Guilds", value=str(len(bot.guilds)), inline=True)
    await message.reply(embed=e, mention_author=False)


async def cmd_detect(message: discord.Message, args: str):
    await message.channel.typing()
    src, name = await get_source_from_message(message, args)
    ver = detect_version(src)
    result = await asyncio.to_thread(run_deob, src, mode="detect", timeout=30)
    e = embed("🔍 Detect", f"**File:** `{name}`\n**Heuristic:** {ver}")
    if result.get("detect_log"):
        tail = result["detect_log"][-1200:]
        e.add_field(name="Engine", value=f"```\n{tail}\n```", inline=False)
    e.add_field(name="Time", value=f"{result.get('elapsed', '?')}s", inline=True)
    await message.reply(embed=e, mention_author=False)


async def cmd_l(message: discord.Message, args: str):
    await message.channel.typing()
    src, name = await get_source_from_message(message, args)
    result = await asyncio.to_thread(run_deob, src, mode="trace", timeout=DEFAULT_TIMEOUT)
    await send_result(message, title="Trace `.l`", result=result, filename="trace.lua")


async def cmd_l2(message: discord.Message, args: str):
    await message.channel.typing()
    src, name = await get_source_from_message(message, args)
    result = await asyncio.to_thread(run_deob, src, mode="trace", timeout=min(80, DEFAULT_TIMEOUT + 25))
    await send_result(message, title="Trace `.l2`", result=result, filename="trace_l2.lua")


async def cmd_lph(message: discord.Message, args: str):
    await message.channel.typing()
    src, name = await get_source_from_message(message, args)
    result = await asyncio.to_thread(run_deob, src, mode="full", timeout=DEFAULT_TIMEOUT)
    await send_result(message, title="Luraph `.lph`", result=result, filename="deobfuscated.lua")


async def cmd_lph2(message: discord.Message, args: str):
    await message.channel.typing()
    src, name = await get_source_from_message(message, args)
    result = await asyncio.to_thread(run_deob, src, mode="full", timeout=min(80, DEFAULT_TIMEOUT + 25))
    await send_result(message, title="Luraph `.lph2`", result=result, filename="deobfuscated_lph2.lua")


async def cmd_protos(message: discord.Message, args: str):
    await message.channel.typing()
    src, name = await get_source_from_message(message, args)
    result = await asyncio.to_thread(run_deob, src, mode="protos", timeout=DEFAULT_TIMEOUT)
    protos = result.get("protos")
    files = []
    e = embed("📦 Protos")
    e.add_field(name="Detected", value=result.get("version") or "?", inline=True)
    e.add_field(name="Time", value=f"{result.get('elapsed', '?')}s", inline=True)
    if protos:
        data = protos.encode("utf-8", errors="replace")
        files.append(discord.File(io.BytesIO(data), filename="protos.json"))
        e.description = f"Protos JSON extracted ({len(data)} bytes)."
    elif result.get("output"):
        data = result["output"].encode("utf-8", errors="replace")
        files.append(discord.File(io.BytesIO(data), filename="lift_partial.lua"))
        e.description = "No separate protos.json; sending partial lift output."
    else:
        e.color = 0xEF4444
        e.description = result.get("error") or "No protos recovered."
        tail = (result.get("log") or "")[-1000:]
        if tail:
            e.add_field(name="Log", value=f"```\n{tail}\n```", inline=False)
    await message.reply(embed=e, files=files, mention_author=False)


async def cmd_minify(message: discord.Message, args: str):
    await message.channel.typing()
    src, name = await get_source_from_message(message, args)
    out = simple_minify(src)
    data = out.encode("utf-8")
    e = embed("✨ Minify", f"`{name}` → {len(src)} → {len(out)} bytes")
    await message.reply(
        embed=e,
        file=discord.File(io.BytesIO(data), filename="minified.lua"),
        mention_author=False,
    )


async def cmd_get(message: discord.Message, args: str):
    url = args.strip().split()[0] if args.strip() else ""
    if not (url.startswith("http://") or url.startswith("https://")):
        await message.reply(
            embed=embed("❌ Usage", "`.get <raw URL>`", 0xEF4444),
            mention_author=False,
        )
        return
    await message.channel.typing()
    src = await fetch_url(url)
    data = src.encode("utf-8", errors="replace")
    e = embed("⬇️ Downloaded", f"{len(data)} bytes from URL")
    await message.reply(
        embed=e,
        file=discord.File(io.BytesIO(data), filename="download.lua"),
        mention_author=False,
    )


async def cmd_upload(message: discord.Message, args: str):
    """Alias: process attachment through full Luraph deob."""
    await cmd_lph(message, args)


# ───────────────────────── main ─────────────────────────

def main():
    if not TOKEN:
        raise SystemExit("Set DISCORD_TOKEN environment variable.")
    if not DEOB_JS.is_file():
        log.warning("engine/deob.js missing — deob commands will fail until engine is present")
    bot.run(TOKEN)


if __name__ == "__main__":
    main()

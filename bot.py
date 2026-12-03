"""
V4ltrix Deobfuscator — Discord bot
Commands: .l .l2 .lph .lph2 .protos .detect .minify .get .upload .wyn .ib1 .help .commands

Input resolution:
  - attachment on the command message
  - reply to a message that has attachment or URL
  - URL embedded anywhere in the text (plain or game:HttpGet("..."))

.l   = Luraph env/behaviour TRACE (primary engine, --no-devirt)
.l2  = Luraph TRACE forced to luraph_v15 plugin
.lph = Luraph FULL lift (auto)
.lph2= Luraph FULL lift forced luraph_v15
.protos = constants/protos dump when engine produces them
.upload = upload source/result to Pastefy host
.wyn = Wynfuscate best-effort dump (trace + static strings)
.ib1 = IronBrew1 deobfuscation attempt
"""
from __future__ import annotations

import asyncio
import io
import json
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
from urllib.parse import urlparse

import discord
import requests
from discord.ext import commands

TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
PREFIX = "."
ROOT = Path(__file__).resolve().parent
ENGINE = ROOT / "engine"
DEOB_JS = ENGINE / "deob.js"
LUAU = ENGINE / "bin" / "luau"
NODE = os.environ.get("NODE_BIN", "node")
MAX_INPUT = int(os.environ.get("MAX_INPUT_BYTES", str(3 * 1024 * 1024)))
DEFAULT_TIMEOUT = int(os.environ.get("DEOB_TIMEOUT", "55"))
COLOR = 0x7C3AED
BOT_NAME = "V4ltrix Deobfuscator"
PASTEFY_API = os.environ.get("PASTEFY_API", "https://pastefy.app/api/v2/paste")

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("v4ltrix")

intents = discord.Intents.default()
intents.message_content = True
intents.guilds = True
bot = commands.Bot(command_prefix=PREFIX, intents=intents, help_command=None)

# ───────────────────────── embeds ─────────────────────────

def emb(title: str, desc: str = "", color: int = COLOR) -> discord.Embed:
    e = discord.Embed(title=title, description=desc[:4000], color=color)
    e.set_footer(text=BOT_NAME)
    return e


# ───────────────────────── URL / source resolution ─────────────────────────

URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.I)
HTTPGET_RE = re.compile(
    r"""HttpGet\s*\(\s*(?:\[\s*=*\s*\[|['"])(.*?)(?:\]\s*=*\s*\]|['"])""",
    re.I | re.S,
)
HTTPGET_SIMPLE = re.compile(
    r"""HttpGet\s*\(\s*['"]([^'"]+)['"]""",
    re.I,
)


def clean_url(u: str) -> str:
    u = u.strip().rstrip("\\.,;:!?)\\]}>'\"")
    # github blob -> raw
    u = u.replace("github.com/", "raw.githubusercontent.com/").replace("/blob/", "/")
    return u


def extract_urls(text: str) -> list[str]:
    if not text:
        return []
    found: list[str] = []
    for m in HTTPGET_SIMPLE.finditer(text):
        found.append(clean_url(m.group(1)))
    for m in HTTPGET_RE.finditer(text):
        found.append(clean_url(m.group(1)))
    for m in URL_RE.finditer(text):
        found.append(clean_url(m.group(0)))
    # dedupe preserve order
    out, seen = [], set()
    for u in found:
        if u.startswith("http") and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def fetch_url_sync(url: str) -> bytes:
    r = requests.get(
        url,
        timeout=45,
        headers={"User-Agent": "V4ltrixDeobfuscator/1.0"},
        allow_redirects=True,
    )
    r.raise_for_status()
    if len(r.content) > MAX_INPUT:
        raise ValueError(f"Download too large ({len(r.content)} bytes, max {MAX_INPUT})")
    return r.content


async def fetch_url(url: str) -> str:
    data = await asyncio.to_thread(fetch_url_sync, url)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


async def read_attachment(att: discord.Attachment) -> tuple[str, str]:
    if att.size and att.size > MAX_INPUT:
        raise ValueError(f"Attachment too large ({att.size} bytes)")
    data = await att.read()
    name = att.filename or "input.lua"
    try:
        return data.decode("utf-8"), name
    except UnicodeDecodeError:
        return data.decode("latin-1"), name


async def resolve_source(message: discord.Message, args: str) -> tuple[str, str]:
    """
    Priority:
      1) attachment on this message
      2) URL in args / message content (HttpGet or plain)
      3) replied message: attachment then URL in its content
    """
    # 1) attachments on command message
    for att in message.attachments:
        return await read_attachment(att)

    blob = f"{args or ''}\n{message.content or ''}"
    urls = extract_urls(blob)
    if urls:
        src = await fetch_url(urls[0])
        return src, "download.lua"

    # 3) reply
    if message.reference and message.reference.message_id:
        try:
            ref = await message.channel.fetch_message(message.reference.message_id)
        except Exception as exc:
            raise ValueError(f"Could not fetch replied message: {exc}") from exc
        for att in ref.attachments:
            return await read_attachment(att)
        ref_urls = extract_urls(ref.content or "")
        if ref_urls:
            src = await fetch_url(ref_urls[0])
            return src, "download.lua"
        # reply text might itself be full lua source
        if ref.content and len(ref.content) > 80 and (
            "function" in ref.content or "Luraph" in ref.content or "return" in ref.content
        ):
            return ref.content, "reply.lua"

    raise ValueError(
        "No input found. Attach a `.lua`/`.txt`, put a URL / `HttpGet(\"...\")` in the message, "
        "or **reply** to a message that has a file or URL."
    )


# ───────────────────────── detect / minify ─────────────────────────

def detect_version(source: str) -> str:
    head = source[:8000]
    m = re.search(r"Luraph Obfuscator v(\d+\.\d+)", head, re.I)
    if m:
        return f"Luraph v{m.group(1)}"
    if re.search(r"Luraph", head, re.I):
        return "Luraph (version unclear)"
    if re.search(r"IronBrew|IB_MAX|Wrapped around IronBrew", head, re.I):
        return "IronBrew"
    if re.search(r"Wynfuscate|wynfuscate", head, re.I):
        return "Wynfuscate"
    if "LPH%" in head or "LPH_ENC" in head:
        return "Luraph v14.x (LPH markers)"
    if "return setmetatable({" in head[:1000]:
        return "Likely Luraph VM bootstrap"
    return "Unknown"


def simple_minify(src: str) -> str:
    out: list[str] = []
    i, n = 0, len(src)
    while i < n:
        if src.startswith("--[[", i):
            end = src.find("]]", i + 4)
            i = n if end < 0 else end + 2
            continue
        if src.startswith("--", i):
            while i < n and src[i] not in "\n\r":
                i += 1
            continue
        c = src[i]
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
        m = re.match(r"\[(=*)\[", src[i:])
        if m:
            close = f"]{m.group(1)}]"
            j = src.find(close, i + len(m.group(0)))
            if j < 0:
                out.append(src[i:])
                break
            out.append(src[i : j + len(close)])
            i = j + len(close)
            continue
        out.append(c)
        i += 1
    lines = [ln.rstrip() for ln in "".join(out).splitlines() if ln.strip()]
    return "\n".join(lines) + ("\n" if lines else "")


# ───────────────────────── engine runners ─────────────────────────

def run_luraph(
    source: str,
    *,
    mode: str = "full",
    plugin: Optional[str] = None,
    timeout: int = DEFAULT_TIMEOUT,
) -> dict:
    """
    mode: full | trace | detect
    plugin: e.g. luraph_v15, luraph_v14_9
    """
    if not DEOB_JS.is_file():
        return {"ok": False, "error": "engine/deob.js missing"}

    timeout = max(15, min(int(timeout), 90))
    work = Path(tempfile.mkdtemp(prefix="v4ltrix_"))
    try:
        inp = work / "input.lua"
        out = work / "output.lua"
        inp.write_bytes(source.encode("utf-8", errors="latin-1"))
        env = os.environ.copy()
        env["PATH"] = str(ENGINE / "bin") + os.pathsep + env.get("PATH", "")

        if mode == "detect":
            cmd = [NODE, str(DEOB_JS), str(inp), "--detect"]
        else:
            cmd = [NODE, str(DEOB_JS), str(inp), "-o", str(out), "--timeout", str(timeout)]
            if mode == "trace":
                cmd.append("--no-devirt")
            if plugin:
                cmd.extend(["--plugin", plugin])

        t0 = time.time()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(ENGINE),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout + 30,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"Timed out ({timeout}s)", "elapsed": timeout}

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
        else:
            for cand in sorted(work.glob("*.lua")):
                if cand == inp:
                    continue
                if cand.stat().st_size > 0:
                    result = cand.read_text(encoding="utf-8", errors="replace")
                    break

        protos = None
        for cand in list(work.rglob("*.protos.json")) + [Path(str(out) + ".protos.json")]:
            if cand.is_file():
                try:
                    protos = cand.read_text(encoding="utf-8", errors="replace")
                    break
                except Exception:
                    pass

        return {
            "ok": bool(result.strip()),
            "output": result,
            "protos": protos,
            "log": log_txt[-8000:],
            "elapsed": elapsed,
            "version": detect_version(source),
            "returncode": proc.returncode,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_ironbrew1(source: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """
    Best-effort IB1: try multi-deob path if present; else heuristic unpack notes.
    Full IB1 lift needs the multi-deobfuscator package; we invoke Python plugin
    when engine/extra has support, otherwise return structured failure.
    """
    work = Path(tempfile.mkdtemp(prefix="v4ltrix_ib1_"))
    try:
        inp = work / "input.lua"
        out = work / "output.lua"
        inp.write_text(source, encoding="utf-8", errors="replace")

        # Prefer multi deobfuscator CLI if shipped
        multi = ENGINE / "extra" / "multi_deob.py"
        ib_handler = ENGINE / "extra" / "ironbrew1" / "handler.py"
        t0 = time.time()

        if multi.is_file():
            cmd = [
                "python3",
                str(multi),
                str(inp),
                "-o",
                str(out),
                "--obfuscator",
                "ironbrew1",
            ]
            try:
                proc = subprocess.run(
                    cmd,
                    cwd=str(ENGINE),
                    capture_output=True,
                    text=True,
                    timeout=timeout + 20,
                )
                elapsed = round(time.time() - t0, 2)
                result = out.read_text(encoding="utf-8", errors="replace") if out.is_file() else ""
                return {
                    "ok": bool(result.strip()),
                    "output": result,
                    "log": ((proc.stdout or "") + "\n" + (proc.stderr or ""))[-6000:],
                    "elapsed": elapsed,
                    "version": "IronBrew1",
                }
            except subprocess.TimeoutExpired:
                return {"ok": False, "error": "IB1 timed out", "elapsed": timeout, "version": "IronBrew1"}

        # Lightweight static hints if full engine missing
        elapsed = round(time.time() - t0, 2)
        note = (
            "-- V4ltrix: IronBrew1 full lifter plugin is present under engine/extra/ironbrew1/\n"
            "-- but the multi-deob CLI wrapper is not wired in this build.\n"
            "-- Detected markers: "
            + (", ".join(
                m for m in ["IronBrew", "IB_MAX", "GetFEnv", "Wrap"] if m.lower() in source.lower()
            ) or "none")
            + "\n"
        )
        return {
            "ok": False,
            "error": "IronBrew1 plugin files are bundled; wire multi-deob CLI for full lift.",
            "output": note,
            "elapsed": elapsed,
            "version": detect_version(source),
            "log": f"handler exists={ib_handler.is_file()}",
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_wyn(source: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Wynfuscate: no dedicated free offline lifter — trace + string harvest."""
    # Try luraph-style trace in case it's nested; always harvest strings
    base = run_luraph(source, mode="trace", timeout=min(timeout, 40))
    strings = re.findall(r"[\"']([A-Za-z0-9_/.:?&=-]{6,})[\"']", source)
    uniq = []
    seen = set()
    for s in strings:
        if s not in seen:
            seen.add(s)
            uniq.append(s)
    harvest = "-- Wynfuscate string harvest (static)\n" + "\n".join(f"-- {s}" for s in uniq[:400])
    out = (base.get("output") or "") + ("\n\n" if base.get("output") else "") + harvest
    return {
        "ok": bool(out.strip()),
        "output": out,
        "elapsed": base.get("elapsed"),
        "version": "Wynfuscate (best-effort)",
        "log": base.get("log") or "",
    }


def upload_pastefy(content: str, filename: str = "upload.lua") -> str:
    """Upload text to Pastefy; returns URL."""
    payload = {
        "content": content,
        "title": filename,
        "visibility": "unlisted",
    }
    r = requests.post(PASTEFY_API, json=payload, timeout=30)
    r.raise_for_status()
    data = r.json() if r.content else {}
    # API shapes vary
    pid = data.get("paste", {}).get("id") or data.get("id") or data.get("pasteId")
    if not pid and isinstance(data, dict):
        # nested
        for k in ("paste", "data", "result"):
            if isinstance(data.get(k), dict) and data[k].get("id"):
                pid = data[k]["id"]
                break
    if not pid:
        raise ValueError(f"Pastefy unexpected response: {str(data)[:300]}")
    return f"https://pastefy.app/{pid}"


# ───────────────────────── Discord send helpers ─────────────────────────

async def reply_file(
    message: discord.Message,
    *,
    title: str,
    result: dict,
    filename: str = "result.lua",
):
    output = result.get("output") or ""
    ok = result.get("ok") or bool(output.strip())
    color = COLOR if ok else 0xEF4444
    e = emb(f"{'✅' if ok else '❌'} {title}")
    if result.get("version"):
        e.add_field(name="Detected", value=str(result["version"])[:100], inline=True)
    if result.get("elapsed") is not None:
        e.add_field(name="Time", value=f"{result['elapsed']}s", inline=True)
    if output:
        e.add_field(name="Size", value=f"{len(output)} bytes", inline=True)
    if not ok:
        err = result.get("error") or "No usable output"
        e.description = err[:1500]
        tail = (result.get("log") or "")[-1200:]
        if tail:
            e.add_field(name="Log", value=f"```\n{tail}\n```", inline=False)

    files = []
    if output.strip():
        data = output.encode("utf-8", errors="replace")
        if len(data) > 7_500_000:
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
    log.info("Logged in as %s", bot.user)
    await bot.change_presence(
        activity=discord.Activity(type=discord.ActivityType.watching, name=".help | V4ltrix")
    )


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot:
        return
    content = message.content or ""
    if not content.startswith(PREFIX):
        return

    body = content[len(PREFIX) :].lstrip()
    if not body:
        return
    # command is first token
    parts = body.split(maxsplit=1)
    cmd = parts[0].lower()
    args = parts[1] if len(parts) > 1 else ""

    table = {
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
        "wyn": cmd_wyn,
        "ib1": cmd_ib1,
        "win": cmd_wyn,  # autocorrect alias
    }
    fn = table.get(cmd)
    if not fn:
        return
    try:
        await fn(message, args)
    except Exception as exc:
        log.exception("cmd %s", cmd)
        await message.reply(embed=emb("❌ Error", str(exc)[:1500], 0xEF4444), mention_author=False)


# ───────────────────────── commands ─────────────────────────

async def cmd_help(message: discord.Message, args: str):
    e = emb(
        f"📜 {BOT_NAME}",
        "Prefix **`.`**\n"
        "Input: attachment · URL · `HttpGet(\"URL\")` anywhere in the message · **reply** to file/URL\n"
        "Luraph **14.7–15.1** · IronBrew1 · Wynfuscate (best-effort)",
    )
    e.add_field(
        name="Deobfuscation",
        value=(
            "`.l` — Luraph **trace** / env behaviour\n"
            "`.l2` — Luraph **trace** forced `luraph_v15`\n"
            "`.lph` — Luraph **full lift** (auto)\n"
            "`.lph2` — Luraph **full lift** forced `luraph_v15`\n"
            "`.protos` — constants / protos JSON dump\n"
            "`.ib1` — IronBrew1 attempt\n"
            "`.wyn` — Wynfuscate dump (best-effort)\n"
            "`.detect` — detect protection"
        ),
        inline=False,
    )
    e.add_field(
        name="Tools",
        value=(
            "`.minify` — minify Lua\n"
            "`.get <URL>` — download raw\n"
            "`.upload` — upload file/URL **to Pastefy host**\n"
            "`.help` / `.commands`"
        ),
        inline=False,
    )
    await message.reply(embed=e, mention_author=False)


async def cmd_detect(message: discord.Message, args: str):
    await message.channel.typing()
    src, name = await resolve_source(message, args)
    ver = detect_version(src)
    eng = await asyncio.to_thread(run_luraph, src, mode="detect", timeout=25)
    e = emb("🔍 Detect", f"**File:** `{name}`\n**Heuristic:** {ver}")
    if eng.get("detect_log"):
        e.add_field(name="Engine", value=f"```\n{eng['detect_log'][-1200:]}\n```", inline=False)
    e.add_field(name="Time", value=f"{eng.get('elapsed', '?')}s", inline=True)
    await message.reply(embed=e, mention_author=False)


async def cmd_l(message: discord.Message, args: str):
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    result = await asyncio.to_thread(run_luraph, src, mode="trace", plugin=None, timeout=DEFAULT_TIMEOUT)
    await reply_file(message, title="`.l` trace", result=result, filename="trace_l.lua")


async def cmd_l2(message: discord.Message, args: str):
    """Different from .l: force luraph_v15 plugin path."""
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    result = await asyncio.to_thread(
        run_luraph, src, mode="trace", plugin="luraph_v15", timeout=DEFAULT_TIMEOUT
    )
    await reply_file(message, title="`.l2` trace (luraph_v15)", result=result, filename="trace_l2.lua")


async def cmd_lph(message: discord.Message, args: str):
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    result = await asyncio.to_thread(run_luraph, src, mode="full", plugin=None, timeout=DEFAULT_TIMEOUT)
    await reply_file(message, title="`.lph` Luraph", result=result, filename="deob_lph.lua")


async def cmd_lph2(message: discord.Message, args: str):
    """Different from .lph: force luraph_v15 plugin."""
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    result = await asyncio.to_thread(
        run_luraph, src, mode="full", plugin="luraph_v15", timeout=DEFAULT_TIMEOUT
    )
    await reply_file(message, title="`.lph2` Luraph v15", result=result, filename="deob_lph2.lua")


async def cmd_protos(message: discord.Message, args: str):
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    result = await asyncio.to_thread(run_luraph, src, mode="full", timeout=DEFAULT_TIMEOUT)
    files = []
    e = emb("📦 Protos / constants")
    e.add_field(name="Detected", value=result.get("version") or "?", inline=True)
    e.add_field(name="Time", value=f"{result.get('elapsed', '?')}s", inline=True)
    protos = result.get("protos")
    if protos:
        files.append(discord.File(io.BytesIO(protos.encode("utf-8")), filename="protos.json"))
        e.description = f"protos.json ({len(protos)} bytes)"
    elif result.get("output"):
        # still send lift so user has something
        files.append(
            discord.File(
                io.BytesIO(result["output"].encode("utf-8", errors="replace")),
                filename="lift_partial.lua",
            )
        )
        e.description = "No separate protos.json — partial lift attached."
    else:
        e.color = 0xEF4444
        e.description = result.get("error") or "Nothing recovered"
        if result.get("log"):
            e.add_field(name="Log", value=f"```\n{result['log'][-1000:]}\n```", inline=False)
    await message.reply(embed=e, files=files, mention_author=False)


async def cmd_minify(message: discord.Message, args: str):
    await message.channel.typing()
    src, name = await resolve_source(message, args)
    out = simple_minify(src)
    e = emb("✨ Minify", f"`{name}` {len(src)} → {len(out)} bytes")
    await message.reply(
        embed=e,
        file=discord.File(io.BytesIO(out.encode("utf-8")), filename="minified.lua"),
        mention_author=False,
    )


async def cmd_get(message: discord.Message, args: str):
    urls = extract_urls(args) or extract_urls(message.content or "")
    if not urls:
        await message.reply(embed=emb("❌ Usage", "`.get <URL>` or HttpGet(\"URL\")", 0xEF4444), mention_author=False)
        return
    await message.channel.typing()
    src = await fetch_url(urls[0])
    await message.reply(
        embed=emb("⬇️ Downloaded", f"{len(src)} bytes"),
        file=discord.File(io.BytesIO(src.encode("utf-8", errors="replace")), filename="download.lua"),
        mention_author=False,
    )


async def cmd_upload(message: discord.Message, args: str):
    """Upload resolved source to Pastefy host — returns link."""
    await message.channel.typing()
    src, name = await resolve_source(message, args)
    try:
        url = await asyncio.to_thread(upload_pastefy, src, name)
    except Exception as exc:
        await message.reply(embed=emb("❌ Upload failed", str(exc)[:1000], 0xEF4444), mention_author=False)
        return
    await message.reply(
        embed=emb("☁️ Uploaded to host", f"**{name}** ({len(src)} bytes)\n{url}"),
        mention_author=False,
    )


async def cmd_wyn(message: discord.Message, args: str):
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    result = await asyncio.to_thread(run_wyn, src, DEFAULT_TIMEOUT)
    await reply_file(message, title="`.wyn` Wynfuscate", result=result, filename="wyn_dump.lua")


async def cmd_ib1(message: discord.Message, args: str):
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    result = await asyncio.to_thread(run_ironbrew1, src, DEFAULT_TIMEOUT)
    await reply_file(message, title="`.ib1` IronBrew1", result=result, filename="ib1_deob.lua")


def main():
    if not TOKEN:
        raise SystemExit("Set DISCORD_TOKEN")
    bot.run(TOKEN)


if __name__ == "__main__":
    main()

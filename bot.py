"""
V4ltrix Deobfuscator
.l .l2 .lph .lph2 .protos .detect .minify .get .upload .wyn .ib1 .help .commands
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

import discord
import requests
from discord.ext import commands

TOKEN = os.environ.get("DISCORD_TOKEN", "").strip()
PREFIX = "."
# Only respond in this channel (override with ALLOWED_CHANNEL_ID env if needed)
ALLOWED_CHANNEL_ID = int(os.environ.get("ALLOWED_CHANNEL_ID", "1577565400307204216"))
ROOT = Path(__file__).resolve().parent
ENGINE = ROOT / "engine"
DEOB_JS = ENGINE / "deob.js"
MULTI_DEOB = ENGINE / "multi" / "deob.py"

def ensure_executables():
    """Make sure luau binaries are executable (Railway/git often drops +x)."""
    candidates = [
        ENGINE / "bin" / "luau",
        ENGINE / "bin" / "luau-ast",
        ENGINE / "multi" / "bin" / "luau",
        ENGINE / "multi" / "bin" / "luau-ast",
    ]
    for p in candidates:
        try:
            if p.is_file():
                p.chmod(p.stat().st_mode | 0o111)
        except Exception as exc:
            log.warning("chmod %s failed: %s", p, exc)


def resolve_luau_bin() -> Path:
    """Prefer a working executable luau."""
    ensure_executables()
    for p in (ENGINE / "bin" / "luau", ENGINE / "multi" / "bin" / "luau"):
        if p.is_file() and os.access(p, os.X_OK):
            return p
    # last resort: whatever exists
    for p in (ENGINE / "bin" / "luau", ENGINE / "multi" / "bin" / "luau"):
        if p.is_file():
            return p
    return ENGINE / "bin" / "luau"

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


def emb(title: str, desc: str = "", color: int = COLOR) -> discord.Embed:
    e = discord.Embed(title=title, description=(desc or "")[:3500], color=color)
    e.set_footer(text=BOT_NAME)
    return e


# ─── input resolution ───────────────────────────────────────────────

URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.I)
HTTPGET_RE = re.compile(r"""HttpGet\s*\(\s*['"]([^'"]+)['"]""", re.I)


def clean_url(u: str) -> str:
    u = u.strip().rstrip("\\.,;:!?)\\]}>'\"")
    u = u.replace("github.com/", "raw.githubusercontent.com/").replace("/blob/", "/")
    return u


def extract_urls(text: str) -> list[str]:
    if not text:
        return []
    found = []
    for m in HTTPGET_RE.finditer(text):
        found.append(clean_url(m.group(1)))
    for m in URL_RE.finditer(text):
        found.append(clean_url(m.group(0)))
    out, seen = [], set()
    for u in found:
        if u.startswith("http") and u not in seen:
            seen.add(u)
            out.append(u)
    return out


def fetch_url_sync(url: str) -> bytes:
    r = requests.get(url, timeout=45, headers={"User-Agent": "V4ltrix/1.0"}, allow_redirects=True)
    r.raise_for_status()
    if len(r.content) > MAX_INPUT:
        raise ValueError(f"Too large ({len(r.content)} bytes)")
    return r.content


async def fetch_url(url: str) -> str:
    data = await asyncio.to_thread(fetch_url_sync, url)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError:
        return data.decode("latin-1")


async def read_att(att: discord.Attachment) -> tuple[str, str]:
    if att.size and att.size > MAX_INPUT:
        raise ValueError(f"Attachment too large ({att.size})")
    data = await att.read()
    name = att.filename or "input.lua"
    try:
        return data.decode("utf-8"), name
    except UnicodeDecodeError:
        return data.decode("latin-1"), name


async def resolve_source(message: discord.Message, args: str) -> tuple[str, str]:
    for att in message.attachments:
        return await read_att(att)
    blob = f"{args or ''}\n{message.content or ''}"
    urls = extract_urls(blob)
    if urls:
        return await fetch_url(urls[0]), "download.lua"
    if message.reference and message.reference.message_id:
        ref = await message.channel.fetch_message(message.reference.message_id)
        for att in ref.attachments:
            return await read_att(att)
        ref_urls = extract_urls(ref.content or "")
        if ref_urls:
            return await fetch_url(ref_urls[0]), "download.lua"
        if ref.content and len(ref.content) > 80:
            return ref.content, "reply.lua"
    raise ValueError(
        "No input. Attach a file, put a URL or HttpGet(\"...\") in the message, or reply to one."
    )


def detect_version(source: str) -> str:
    head = source[:8000]
    m = re.search(r"Luraph Obfuscator v(\d+\.\d+)", head, re.I)
    if m:
        return f"Luraph v{m.group(1)}"
    if re.search(r"IronBrew|IB_MAX", head, re.I):
        return "IronBrew"
    if re.search(r"Wynfuscate", head, re.I):
        return "Wynfuscate"
    if "LPH%" in head or "LPH_ENC" in head:
        return "Luraph v14.x"
    if "return setmetatable({" in head[:1000]:
        return "Luraph VM-like"
    return "Unknown"


def simple_minify(src: str) -> str:
    out, i, n = [], 0, len(src)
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


# ─── runners ───────────────────────────────────────────────────────

def run_luraph(source: str, *, mode: str = "full", plugin: Optional[str] = None, timeout: int = DEFAULT_TIMEOUT) -> dict:
    ensure_executables()
    if not DEOB_JS.is_file():
        return {"ok": False, "error": "engine/deob.js missing"}
    timeout = max(15, min(int(timeout), 90))
    work = Path(tempfile.mkdtemp(prefix="v4_lph_"))
    try:
        inp, out = work / "input.lua", work / "output.lua"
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
            proc = subprocess.run(cmd, cwd=str(ENGINE), env=env, capture_output=True, text=True, timeout=timeout + 30)
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"Timeout {timeout}s", "elapsed": timeout}
        elapsed = round(time.time() - t0, 2)
        log_txt = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if mode == "detect":
            return {"ok": True, "detect_log": log_txt[-4000:], "version": detect_version(source), "elapsed": elapsed}
        result = ""
        if out.is_file() and out.stat().st_size:
            result = out.read_text(encoding="utf-8", errors="replace")
        else:
            for cand in sorted(work.glob("*.lua")):
                if cand != inp and cand.stat().st_size:
                    result = cand.read_text(encoding="utf-8", errors="replace")
                    break
        protos = None
        for cand in list(work.rglob("*.protos.json")) + [Path(str(out) + ".protos.json")]:
            if cand.is_file():
                protos = cand.read_text(encoding="utf-8", errors="replace")
                break
        # also search for constants json / dumps
        constants = None
        for cand in work.rglob("*.json"):
            try:
                t = cand.read_text(encoding="utf-8", errors="replace")
                if "constants" in t.lower() or "protos" in t.lower() or '"strings"' in t:
                    if constants is None or len(t) > len(constants or ""):
                        constants = t
            except Exception:
                pass
        if protos is None and constants:
            protos = constants
        return {
            "ok": bool(result.strip() or (protos and protos.strip())),
            "output": result,
            "protos": protos,
            "log": log_txt[-8000:],
            "elapsed": elapsed,
            "version": detect_version(source),
            "returncode": proc.returncode,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def extract_constants_from_protos(protos_text: str) -> str:
    """Build a readable constants dump from protos JSON if possible."""
    if not protos_text:
        return ""
    try:
        data = json.loads(protos_text)
    except Exception:
        return protos_text  # raw
    lines = ["-- V4ltrix constants / protos dump", ""]
    # common shapes
    protos = data.get("protos") or data.get("prototypes") or data
    if isinstance(protos, dict) and "protos" not in data:
        # maybe pid map
        items = protos.items()
    elif isinstance(protos, dict):
        items = protos.items()
    elif isinstance(protos, list):
        items = enumerate(protos)
    else:
        return protos_text

    count = 0
    for key, proto in items:
        if not isinstance(proto, dict):
            continue
        consts = proto.get("constants") or proto.get("consts") or proto.get("k") or []
        if not consts and isinstance(proto.get("code"), list):
            continue
        lines.append(f"-- proto {key}")
        if isinstance(consts, list):
            for i, c in enumerate(consts):
                lines.append(f"  [{i}] {json.dumps(c, ensure_ascii=False)}")
                count += 1
        elif isinstance(consts, dict):
            for i, c in consts.items():
                lines.append(f"  [{i}] {json.dumps(c, ensure_ascii=False)}")
                count += 1
        lines.append("")
    if count == 0:
        # fallback: pretty raw
        return json.dumps(data, indent=2, ensure_ascii=False)[:500000]
    lines.insert(1, f"-- {count} constants extracted")
    return "\n".join(lines)


def run_multi(source: str, *, obfuscator: str, mode: str = "full", timeout: int = DEFAULT_TIMEOUT) -> dict:
    """Run engine/multi/deob.py (IronBrew1, luraph_v15, generic)."""
    ensure_executables()
    if not MULTI_DEOB.is_file():
        return {"ok": False, "error": "engine/multi/deob.py missing"}
    timeout = max(15, min(int(timeout), 90))
    work = Path(tempfile.mkdtemp(prefix="v4_multi_"))
    try:
        inp = work / "input.lua"
        out = work / "output.lua"
        inp.write_text(source, encoding="utf-8", errors="replace")
        env = os.environ.copy()
        # ENGINE/bin first (usually has +x after chmod); multi/bin second
        env["PATH"] = str(ENGINE / "bin") + os.pathsep + str(ENGINE / "multi" / "bin") + os.pathsep + env.get("PATH", "")
        # If multi/bin/luau is not executable, copy/symlink from ENGINE/bin
        multi_luau = ENGINE / "multi" / "bin" / "luau"
        main_luau = ENGINE / "bin" / "luau"
        try:
            multi_luau.parent.mkdir(parents=True, exist_ok=True)
            if main_luau.is_file():
                if multi_luau.exists() or multi_luau.is_symlink():
                    try:
                        multi_luau.unlink()
                    except Exception:
                        pass
                shutil.copy2(main_luau, multi_luau)
                multi_luau.chmod(multi_luau.stat().st_mode | 0o111)
            if (ENGINE / "bin" / "luau-ast").is_file():
                ma = ENGINE / "multi" / "bin" / "luau-ast"
                if ma.exists() or ma.is_symlink():
                    try:
                        ma.unlink()
                    except Exception:
                        pass
                shutil.copy2(ENGINE / "bin" / "luau-ast", ma)
                ma.chmod(ma.stat().st_mode | 0o111)
        except Exception as exc:
            log.warning("luau sync to multi/bin failed: %s", exc)
        cmd = [
            "python3",
            str(MULTI_DEOB),
            str(inp),
            "-o",
            str(out),
            "--obfuscator",
            obfuscator,
            "--timeout",
            str(timeout),
        ]
        if mode == "trace":
            cmd.append("--no-devirt")
        if mode == "detect":
            cmd = ["python3", str(MULTI_DEOB), str(inp), "--detect"]
        t0 = time.time()
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(MULTI_DEOB.parent),
                env=env,
                capture_output=True,
                text=True,
                timeout=timeout + 35,
            )
        except subprocess.TimeoutExpired:
            return {"ok": False, "error": f"Timeout {timeout}s", "elapsed": timeout, "version": obfuscator}
        elapsed = round(time.time() - t0, 2)
        log_txt = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
        if mode == "detect":
            return {"ok": True, "detect_log": log_txt[-3000:], "elapsed": elapsed, "version": log_txt.split("\n")[0][:200]}
        result = out.read_text(encoding="utf-8", errors="replace") if out.is_file() else ""
        if not result:
            # default output folder
            for cand in work.rglob("*.lua"):
                if cand == inp:
                    continue
                if cand.stat().st_size:
                    result = cand.read_text(encoding="utf-8", errors="replace")
                    break
        return {
            "ok": bool(result.strip()),
            "output": result,
            "log": log_txt[-8000:],
            "elapsed": elapsed,
            "version": obfuscator,
            "returncode": proc.returncode,
        }
    finally:
        shutil.rmtree(work, ignore_errors=True)


def run_wyn(source: str, timeout: int = DEFAULT_TIMEOUT) -> dict:
    """
    Wynfuscate dump:
    1) multi generic/trace
    2) luraph trace fallback
    3) strip harness noise, keep meaningful lines + strings
    """
    result = run_multi(source, obfuscator="generic", mode="trace", timeout=min(timeout, 50))
    if not result.get("ok"):
        result = run_luraph(source, mode="trace", timeout=min(timeout, 45))

    raw = result.get("output") or ""
    # Drop pure harness path spam
    clean_lines = []
    for ln in raw.splitlines():
        if "/tmp/" in ln and "harness" in ln:
            continue
        if ln.strip().startswith("--   /tmp/"):
            continue
        if "unknown global(s) were answered" in ln:
            continue
        clean_lines.append(ln)
    cleaned = "\n".join(clean_lines).strip()

    # Static string harvest of longer literals
    strings = re.findall(r"[\"']([^\"'\n]{4,})[\"']", source)
    interesting = []
    seen = set()
    skip = {"__index", "__newindex", "__mode", "function", "string", "table", "number"}
    for s in strings:
        if s in seen or s in skip:
            continue
        if s.isdigit() and len(s) < 8:
            continue
        seen.add(s)
        interesting.append(s)

    harvest = "\n".join(f"-- STR {s}" for s in interesting[:500])
    final = ""
    if cleaned:
        final += cleaned + "\n\n"
    final += "-- ===== Wynfuscate string dump =====\n" + harvest + "\n"
    return {
        "ok": bool(cleaned or interesting),
        "output": final,
        "elapsed": result.get("elapsed"),
        "version": "Wynfuscate",
        "log": result.get("log") or "",
    }


def upload_to_host(content: str, filename: str = "upload.lua") -> str:
    """Upload text to a public host. Pastefy first, then 0x0.st fallback."""
    errors = []

    # 1) Pastefy — visibility MUST be UNLISTED/PUBLIC/PRIVATE (uppercase)
    try:
        payload = {
            "type": "PASTE",
            "title": filename[:120] or "upload.lua",
            "content": content,
            "visibility": "UNLISTED",
            "encrypted": False,
        }
        headers = {"Content-Type": "application/json", "Accept": "application/json"}
        token = os.environ.get("PASTEFY_TOKEN", "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        r = requests.post(PASTEFY_API, json=payload, headers=headers, timeout=30)
        if r.status_code >= 400:
            errors.append(f"pastefy HTTP {r.status_code}: {r.text[:200]}")
        else:
            data = r.json() if r.content else {}
            paste = data.get("paste") if isinstance(data, dict) else None
            pid = None
            raw_url = None
            if isinstance(paste, dict):
                pid = paste.get("id")
                raw_url = paste.get("raw_url")
            pid = pid or (data.get("id") if isinstance(data, dict) else None)
            if raw_url and str(raw_url).startswith("http"):
                return str(raw_url)
            if pid:
                return f"https://pastefy.app/{pid}"
            errors.append(f"pastefy unexpected body: {str(data)[:200]}")
    except Exception as exc:
        errors.append(f"pastefy: {exc}")

    # 2) 0x0.st fallback (no account)
    try:
        bio = io.BytesIO(content.encode("utf-8", errors="replace"))
        files = {"file": (filename or "upload.lua", bio, "text/plain")}
        r = requests.post("https://0x0.st", files=files, timeout=45)
        if r.status_code < 400 and r.text.strip().startswith("http"):
            return r.text.strip()
        errors.append(f"0x0.st HTTP {r.status_code}: {r.text[:200]}")
    except Exception as exc:
        errors.append(f"0x0.st: {exc}")

    # 3) catbox fallback
    try:
        bio = io.BytesIO(content.encode("utf-8", errors="replace"))
        files = {"fileToUpload": (filename or "upload.lua", bio, "application/octet-stream")}
        data = {"reqtype": "fileupload"}
        r = requests.post("https://catbox.moe/user/api.php", data=data, files=files, timeout=45)
        if r.status_code < 400 and r.text.strip().startswith("http"):
            return r.text.strip()
        errors.append(f"catbox HTTP {r.status_code}: {r.text[:200]}")
    except Exception as exc:
        errors.append(f"catbox: {exc}")

    raise ValueError("All upload hosts failed:\n- " + "\n- ".join(errors))


async def reply_file(message: discord.Message, title: str, result: dict, filename: str = "result.lua"):
    output = result.get("output") or ""
    ok = result.get("ok") or bool(output.strip())
    e = emb(f"{'✅' if ok else '❌'} {title}", color=COLOR if ok else 0xEF4444)
    if result.get("version"):
        e.add_field(name="Detected", value=str(result["version"])[:80], inline=True)
    if result.get("elapsed") is not None:
        e.add_field(name="Time", value=f"{result['elapsed']}s", inline=True)
    if output:
        e.add_field(name="Size", value=f"{len(output)} bytes", inline=True)
    if not ok:
        e.description = (result.get("error") or "No output")[:1200]
        tail = (result.get("log") or "")[-900:]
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


# ─── events ────────────────────────────────────────────────────────

@bot.event
async def on_ready():
    ensure_executables()
    log.info("Logged in as %s", bot.user)
    await bot.change_presence(activity=discord.Activity(type=discord.ActivityType.watching, name=".help | V4ltrix"))


@bot.event
async def on_message(message: discord.Message):
    if message.author.bot or not (message.content or "").startswith(PREFIX):
        return
    # Single-channel lock
    if message.channel.id != ALLOWED_CHANNEL_ID:
        return
    body = message.content[len(PREFIX) :].lstrip()
    if not body:
        return
    parts = body.split(maxsplit=1)
    cmd, args = parts[0].lower(), (parts[1] if len(parts) > 1 else "")
    handlers = {
        "help": cmd_help, "commands": cmd_help, "detect": cmd_detect,
        "l": cmd_l, "l2": cmd_l2, "lph": cmd_lph, "lph2": cmd_lph2,
        "protos": cmd_protos, "minify": cmd_minify, "get": cmd_get,
        "upload": cmd_upload, "up": cmd_upload, "wyn": cmd_wyn, "win": cmd_wyn,
        "ib1": cmd_ib1,
    }
    fn = handlers.get(cmd)
    if not fn:
        return
    try:
        await fn(message, args)
    except Exception as exc:
        log.exception("%s", cmd)
        await message.reply(embed=emb("❌ Error", str(exc)[:1500], 0xEF4444), mention_author=False)


# ─── commands ──────────────────────────────────────────────────────

async def cmd_help(message: discord.Message, args: str):
    e = emb(
        f"📜 {BOT_NAME}",
        "Prefix **`.`** · file / URL / `HttpGet(\"URL\")` / reply\n"
        "Luraph **14.7–15.1** · IronBrew1 · Wynfuscate",
    )
    e.add_field(
        name="Deobfuscation",
        value=(
            "`.l` — Trace env log\n"
            "`.l2` — Trace env log (force v15)\n"
            "`.lph` — Luraph full lift\n"
            "`.lph2` — Luraph full lift v15\n"
            "`.protos` — constants / protos\n"
            "`.ib1` — IronBrew1\n"
            "`.wyn` — Wynfuscate dump\n"
            "`.detect` — detect protection"
        ),
        inline=False,
    )
    e.add_field(
        name="Tools",
        value=(
            "`.minify` — minify Lua\n"
            "`.get <URL>` — download\n"
            "`.upload` — upload to Pastefy host\n"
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
    multi = await asyncio.to_thread(run_multi, src, obfuscator="generic", mode="detect", timeout=20)
    e = emb("🔍 Detect", f"**File:** `{name}`\n**Heuristic:** {ver}")
    if eng.get("detect_log"):
        e.add_field(name="Luraph engine", value=f"```\n{eng['detect_log'][-800:]}\n```", inline=False)
    if multi.get("detect_log") or multi.get("version"):
        e.add_field(name="Multi engine", value=f"```\n{(multi.get('detect_log') or multi.get('version') or '')[:800]}\n```", inline=False)
    await message.reply(embed=e, mention_author=False)


async def cmd_l(message: discord.Message, args: str):
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    r = await asyncio.to_thread(run_luraph, src, mode="trace", plugin=None, timeout=DEFAULT_TIMEOUT)
    await reply_file(message, "`.l` Trace", r, "trace_l.lua")


async def cmd_l2(message: discord.Message, args: str):
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    r = await asyncio.to_thread(run_luraph, src, mode="trace", plugin="luraph_v15", timeout=DEFAULT_TIMEOUT)
    await reply_file(message, "`.l2` Trace v15", r, "trace_l2.lua")


async def cmd_lph(message: discord.Message, args: str):
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    # try node engine then multi luraph_v15
    r = await asyncio.to_thread(run_luraph, src, mode="full", plugin=None, timeout=DEFAULT_TIMEOUT)
    if not r.get("ok"):
        r2 = await asyncio.to_thread(run_multi, src, obfuscator="luraph_v15", mode="full", timeout=DEFAULT_TIMEOUT)
        if r2.get("ok") or (r2.get("output") or "").strip():
            r = r2
    await reply_file(message, "`.lph` Luraph", r, "deob_lph.lua")


async def cmd_lph2(message: discord.Message, args: str):
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    r = await asyncio.to_thread(run_luraph, src, mode="full", plugin="luraph_v15", timeout=DEFAULT_TIMEOUT)
    if not r.get("ok"):
        r2 = await asyncio.to_thread(run_multi, src, obfuscator="luraph_v15", mode="full", timeout=DEFAULT_TIMEOUT)
        if r2.get("ok") or (r2.get("output") or "").strip():
            r = r2
    await reply_file(message, "`.lph2` Luraph v15", r, "deob_lph2.lua")


async def cmd_protos(message: discord.Message, args: str):
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    r = await asyncio.to_thread(run_luraph, src, mode="full", timeout=DEFAULT_TIMEOUT)
    files = []
    e = emb("📦 Protos / constants")
    e.add_field(name="Detected", value=r.get("version") or "?", inline=True)
    e.add_field(name="Time", value=f"{r.get('elapsed', '?')}s", inline=True)
    protos = r.get("protos")
    if protos:
        readable = extract_constants_from_protos(protos)
        files.append(discord.File(io.BytesIO(readable.encode("utf-8", errors="replace")), filename="constants.lua"))
        files.append(discord.File(io.BytesIO(protos.encode("utf-8", errors="replace")), filename="protos.json"))
        e.description = f"Constants extracted ({len(readable)} bytes) + raw protos.json"
    elif r.get("output"):
        # try pull string constants from lift
        strings = re.findall(r"[\"']([^\"'\n]{3,})[\"']", r["output"])
        dump = "-- constants harvested from lift\n" + "\n".join(f"-- {s}" for s in list(dict.fromkeys(strings))[:800])
        files.append(discord.File(io.BytesIO(dump.encode("utf-8")), filename="constants_harvest.lua"))
        files.append(discord.File(io.BytesIO(r["output"].encode("utf-8", errors="replace")), filename="lift.lua"))
        e.description = "No protos.json — harvested strings from partial lift."
    else:
        e.color = 0xEF4444
        e.description = r.get("error") or "No protos/constants recovered"
        if r.get("log"):
            e.add_field(name="Log", value=f"```\n{r['log'][-800:]}\n```", inline=False)
    await message.reply(embed=e, files=files, mention_author=False)


async def cmd_minify(message: discord.Message, args: str):
    await message.channel.typing()
    src, name = await resolve_source(message, args)
    out = simple_minify(src)
    await message.reply(
        embed=emb("✨ Minify", f"`{name}` {len(src)} → {len(out)} bytes"),
        file=discord.File(io.BytesIO(out.encode("utf-8")), filename="minified.lua"),
        mention_author=False,
    )


async def cmd_get(message: discord.Message, args: str):
    urls = extract_urls(args) or extract_urls(message.content or "")
    if not urls:
        await message.reply(embed=emb("❌", "`.get <URL>`", 0xEF4444), mention_author=False)
        return
    await message.channel.typing()
    src = await fetch_url(urls[0])
    await message.reply(
        embed=emb("⬇️ Downloaded", f"{len(src)} bytes"),
        file=discord.File(io.BytesIO(src.encode("utf-8", errors="replace")), filename="download.lua"),
        mention_author=False,
    )


async def cmd_upload(message: discord.Message, args: str):
    await message.channel.typing()
    src, name = await resolve_source(message, args)
    try:
        url = await asyncio.to_thread(upload_pastefy, src, name)
    except Exception as exc:
        await message.reply(embed=emb("❌ Upload failed", str(exc)[:800], 0xEF4444), mention_author=False)
        return
    await message.reply(embed=emb("☁️ Uploaded", f"**{name}** ({len(src)} bytes)\n{url}"), mention_author=False)


async def cmd_wyn(message: discord.Message, args: str):
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    r = await asyncio.to_thread(run_wyn, src, DEFAULT_TIMEOUT)
    await reply_file(message, "`.wyn` Wynfuscate", r, "wyn_dump.lua")


async def cmd_ib1(message: discord.Message, args: str):
    await message.channel.typing()
    src, _ = await resolve_source(message, args)
    r = await asyncio.to_thread(run_multi, src, obfuscator="ironbrew1", mode="full", timeout=DEFAULT_TIMEOUT)
    if not r.get("ok"):
        # fallback trace
        r2 = await asyncio.to_thread(run_multi, src, obfuscator="ironbrew1", mode="trace", timeout=DEFAULT_TIMEOUT)
        if r2.get("output"):
            r = r2
    await reply_file(message, "`.ib1` IronBrew1", r, "ib1_deob.lua")


def main():
    if not TOKEN:
        raise SystemExit("Set DISCORD_TOKEN")
    bot.run(TOKEN)


if __name__ == "__main__":
    main()

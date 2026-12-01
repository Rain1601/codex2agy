#!/usr/bin/env python3
"""Canonical Session Intermediate Representation (Session IR) adapter for codex2agy.

Responsibilities:
1. Resolve Codex rollout paths seamlessly across `.jsonl` and Zstandard-compressed `.jsonl.zst`.
2. Decompress `.jsonl.zst` with zero mandatory third-party Python dependencies (multi-tier stdlib/ctypes/CLI/Node fallback).
3. Strip Codex harness system injections (`# AGENTS.md`, `<environment_context>`, clipboard wrapper noise)
   and extract clean human-readable titles + attachment pills.
4. Reconstruct structured multi-turn conversations (`User` -> collapsible `Tool/Progress Steps` -> `Assistant`)
   into a portable `.ir.json` format consumed by both Antigravity's `ConversationService` context handoff
   and the `codex-sessions` MCP App bubble viewer.
"""

import base64
import ctypes
import ctypes.util
import datetime
import glob
import json
import os
import re
import shutil
import subprocess
from typing import Any, Callable, Dict, List, Optional, Tuple

ZSTD_MAGIC = b"\x28\xb5\x2f\xfd"

_ZSTD_DECODER_CACHE: Optional[Callable[[str], bytes]] = None
_ZSTD_PROBED = False


def expand(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


def resolve_rollout_path(rollout_path: str, codex_home: Optional[str] = None, thread_id: Optional[str] = None) -> str:
    """Resolve actual on-disk rollout file even if Codex compressed `.jsonl` -> `.jsonl.zst` after indexing."""
    if rollout_path:
        p = expand(rollout_path)
        if os.path.isfile(p):
            return p
        if p.endswith(".jsonl") and os.path.isfile(p + ".zst"):
            return p + ".zst"
        if p.endswith(".jsonl.zst") and os.path.isfile(p[:-4]):
            return p[:-4]

    if codex_home and thread_id:
        ch = expand(codex_home)
        for sub in ("sessions", "archived_sessions"):
            base = os.path.join(ch, sub)
            if not os.path.isdir(base):
                continue
            matches = glob.glob(os.path.join(base, "**", f"*{thread_id}*.jsonl*"), recursive=True)
            for m in sorted(matches):
                if os.path.isfile(m):
                    return m
    return rollout_path or ""


def _build_ctypes_libzstd_decoder() -> Optional[Callable[[str], bytes]]:
    candidates = [
        ctypes.util.find_library("zstd"),
        "libzstd.dylib",
        "libzstd.1.dylib",
        "/opt/homebrew/lib/libzstd.dylib",
        "/usr/local/lib/libzstd.dylib",
        "libzstd.so.1",
        "libzstd.so",
        "zstd.dll",
        "libzstd.dll",
    ]

    class ZSTD_inBuffer(ctypes.Structure):
        _fields_ = [("src", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t)]

    class ZSTD_outBuffer(ctypes.Structure):
        _fields_ = [("dst", ctypes.c_void_p), ("size", ctypes.c_size_t), ("pos", ctypes.c_size_t)]

    for cand in candidates:
        if not cand:
            continue
        try:
            lib = ctypes.CDLL(cand)
            if not hasattr(lib, "ZSTD_createDStream") or not hasattr(lib, "ZSTD_decompressStream"):
                continue
            lib.ZSTD_createDStream.restype = ctypes.c_void_p
            lib.ZSTD_freeDStream.argtypes = [ctypes.c_void_p]
            lib.ZSTD_initDStream.argtypes = [ctypes.c_void_p]
            lib.ZSTD_initDStream.restype = ctypes.c_size_t
            lib.ZSTD_decompressStream.argtypes = [
                ctypes.c_void_p,
                ctypes.POINTER(ZSTD_outBuffer),
                ctypes.POINTER(ZSTD_inBuffer),
            ]
            lib.ZSTD_decompressStream.restype = ctypes.c_size_t
            lib.ZSTD_isError.argtypes = [ctypes.c_size_t]
            lib.ZSTD_isError.restype = ctypes.c_uint

            def decode_with_ctypes(file_path: str, _lib: Any = lib) -> bytes:
                with open(file_path, "rb") as f:
                    src_bytes = f.read()
                dctx = _lib.ZSTD_createDStream()
                if not dctx:
                    raise RuntimeError("ZSTD_createDStream returned NULL")
                try:
                    _lib.ZSTD_initDStream(dctx)
                    src_buf = ctypes.create_string_buffer(src_bytes, len(src_bytes))
                    in_b = ZSTD_inBuffer(ctypes.cast(src_buf, ctypes.c_void_p), len(src_bytes), 0)
                    out_chunk_size = 131072
                    out_raw = ctypes.create_string_buffer(out_chunk_size)
                    chunks: List[bytes] = []
                    while in_b.pos < in_b.size:
                        out_b = ZSTD_outBuffer(ctypes.cast(out_raw, ctypes.c_void_p), out_chunk_size, 0)
                        ret = _lib.ZSTD_decompressStream(dctx, ctypes.byref(out_b), ctypes.byref(in_b))
                        if _lib.ZSTD_isError(ret):
                            raise RuntimeError(f"ZSTD_decompressStream error code {ret}")
                        if out_b.pos > 0:
                            chunks.append(out_raw.raw[: out_b.pos])
                        if ret == 0 and in_b.pos >= in_b.size:
                            break
                    return b"".join(chunks)
                finally:
                    _lib.ZSTD_freeDStream(dctx)

            return decode_with_ctypes
        except Exception:
            continue
    return None


def _find_node_with_zstd() -> Optional[str]:
    candidates: List[str] = []
    which_node = shutil.which("node")
    if which_node:
        candidates.append(which_node)
    home = os.path.expanduser("~")
    nvm_glob = sorted(glob.glob(os.path.join(home, ".nvm", "versions", "node", "*", "bin", "node")), reverse=True)
    fnm_glob = sorted(glob.glob(os.path.join(home, ".local", "share", "fnm", "node-versions", "*", "installation", "bin", "node")), reverse=True)
    candidates.extend(nvm_glob)
    candidates.extend(fnm_glob)
    candidates.extend([
        os.path.join(home, ".volta", "bin", "node"),
        "/opt/homebrew/bin/node",
        "/usr/local/bin/node",
        "/usr/bin/node",
    ])
    seen = set()
    for node_bin in candidates:
        if not node_bin or node_bin in seen or not os.path.isfile(node_bin):
            continue
        seen.add(node_bin)
        try:
            proc = subprocess.run(
                [node_bin, "-e", "process.exit(typeof require('zlib').zstdDecompressSync === 'function' ? 0 : 1)"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3,
            )
            if proc.returncode == 0:
                return node_bin
        except Exception:
            continue
    return None


def _get_zstd_decoder() -> Optional[Callable[[str], bytes]]:
    global _ZSTD_DECODER_CACHE, _ZSTD_PROBED
    if _ZSTD_PROBED:
        return _ZSTD_DECODER_CACHE
    _ZSTD_PROBED = True

    # 1. Python 3.14+ stdlib compression.zstd
    try:
        from compression import zstd as std_zstd  # type: ignore

        def _dec_std(fp: str) -> bytes:
            with open(fp, "rb") as f:
                return std_zstd.decompress(f.read())

        _ZSTD_DECODER_CACHE = _dec_std
        return _ZSTD_DECODER_CACHE
    except Exception:
        pass

    # 2. Optional Python zstandard package
    try:
        import zstandard  # type: ignore

        def _dec_pyzstd(fp: str) -> bytes:
            dctx = zstandard.ZstdDecompressor()
            with open(fp, "rb") as fh:
                with dctx.stream_reader(fh) as reader:
                    return reader.read()

        _ZSTD_DECODER_CACHE = _dec_pyzstd
        return _ZSTD_DECODER_CACHE
    except Exception:
        pass

    # 3. Native libzstd shared library via ctypes
    ctypes_dec = _build_ctypes_libzstd_decoder()
    if ctypes_dec is not None:
        _ZSTD_DECODER_CACHE = ctypes_dec
        return _ZSTD_DECODER_CACHE

    # 4. System zstd CLI binary
    for zbin in [shutil.which("zstd"), "/opt/homebrew/bin/zstd", "/usr/local/bin/zstd", "/usr/bin/zstd"]:
        if zbin and os.path.isfile(zbin):

            def _dec_cli(fp: str, _bin: str = zbin) -> bytes:
                p = subprocess.run([_bin, "-dc", fp], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, check=True)
                return p.stdout

            _ZSTD_DECODER_CACHE = _dec_cli
            return _ZSTD_DECODER_CACHE

    # 5. Node.js >= 22.15 built-in zlib.zstdDecompressSync
    node_bin = _find_node_with_zstd()
    if node_bin:
        js = "const z=require('zlib'),fs=require('fs');process.stdout.write(z.zstdDecompressSync(fs.readFileSync(process.argv[1])));"

        def _dec_node(fp: str, _node: str = node_bin, _js: str = js) -> bytes:
            p = subprocess.run([_node, "-e", _js, fp], stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=20, check=True)
            return p.stdout

        _ZSTD_DECODER_CACHE = _dec_node
        return _ZSTD_DECODER_CACHE

    return None


def read_rollout_lines(rollout_path: str) -> List[str]:
    """Read lines from `.jsonl` or `.jsonl.zst` transparently."""
    if not rollout_path or not os.path.isfile(rollout_path):
        return []
    try:
        with open(rollout_path, "rb") as f:
            head = f.read(4)
        is_zst = rollout_path.endswith(".zst") or head == ZSTD_MAGIC
        if is_zst:
            dec = _get_zstd_decoder()
            if dec is None:
                return []
            raw = dec(rollout_path)
            return raw.decode("utf-8", errors="replace").splitlines()
        with open(rollout_path, "r", encoding="utf-8", errors="replace") as tf:
            return tf.read().splitlines()
    except Exception:
        return []


def is_harness_injected_user_message(text: str) -> bool:
    s = text.strip()
    if not s:
        return True
    prefixes = (
        "# AGENTS.md instructions for ",
        "<environment_context>",
        "<INSTRUCTIONS>",
        "<permissions instructions>",
        "<collaboration_mode>",
        "<subagent_notification>",
        "<system-reminder>",
    )
    return s.startswith(prefixes)


def _strip_ide_and_image_noise(text: str, attachments: List[Dict[str, str]]) -> str:
    """Remove Codex `<image ...>` tags and VSCode browser-sharing boilerplate from clean user text."""
    found = re.findall(r"<image\b[^>]*>", text, flags=re.IGNORECASE)
    if found and not any(a.get("kind") == "image" for a in attachments):
        attachments.append({"kind": "image", "name": "粘贴截图"})
    cleaned = re.sub(r"<image\b[^>]*>[\s\S]*?</image>", "", text, flags=re.IGNORECASE)
    cleaned = re.sub(r"<image\b[^>]*/?>", "", cleaned, flags=re.IGNORECASE)

    # Extract shared browser tab title if present before stripping boilerplate
    shared_m = re.search(
        r"The following browser pages are currently shared with you[^\n]*:\n-\s*\[[^\]]+\]\s*([^\n]+)",
        cleaned,
    )
    if shared_m:
        tab_desc = re.sub(r"\s*\(active\)\s*$", "", shared_m.group(1).strip())
        attachments.append({"kind": "browser", "name": tab_desc[:64]})

    cleaned = re.sub(
        r"\n*No browser pages are currently shared with you\.[\s\S]*$",
        "",
        cleaned,
    )
    cleaned = re.sub(
        r"\n*The following browser pages are currently shared with you and can be interacted with using the browser tools:[\s\S]*$",
        "",
        cleaned,
    )
    cleaned = re.sub(
        r"\n*\d+\s+pages?\s+(?:is|are)\s+open\s+but\s+not\s+shared\.[\s\S]*$",
        "",
        cleaned,
    )
    return cleaned.strip()


def parse_user_text_and_attachments(raw_text: str) -> Tuple[str, List[Dict[str, str]]]:
    """Strip Codex `# Files mentioned/pasted by the user:` wrappers and extract clean request + attachment pills."""
    s = raw_text.strip()
    attachments: List[Dict[str, str]] = []

    if s.startswith("# Files mentioned by the user:") or s.startswith("# Files pasted by the user:"):
        header_part = s
        req_part = ""
        marker_match = re.search(r"(?:^|\n)##\s*My request:\s*\n?", s, flags=re.IGNORECASE)
        if marker_match:
            header_part = s[: marker_match.start()]
            req_part = s[marker_match.end() :].strip()
        else:
            req_part = ""

        for m in re.finditer(r"^##\s+([^\n]+)$", header_part, flags=re.MULTILINE):
            raw_item = m.group(1).strip()
            if raw_item.lower().startswith("my request"):
                continue
            name_part = raw_item.split(":", 1)[0].strip().strip('"').strip("'")
            base = os.path.basename(name_part) or name_part[:48]
            is_img = bool(re.search(r"\.(png|jpg|jpeg|gif|webp|svg)$", base, re.IGNORECASE) or "clipboard" in base.lower())
            label = "粘贴截图" if base.startswith("codex-clipboard-") else base
            attachments.append({
                "kind": "image" if is_img else "file",
                "name": label,
            })

        req_part = _strip_ide_and_image_noise(req_part, attachments)
        if req_part:
            return req_part, attachments
        if attachments:
            names = ", ".join(a["name"] for a in attachments[:3])
            return f"[附带内容: {names}]", attachments

    s = _strip_ide_and_image_noise(s, attachments)
    return s, attachments


def clean_codex_title(raw_title: Optional[str], fallback_user_text: str = "") -> str:
    """Produce a clean, human-readable sidebar title without clipboard temp paths or Markdown clutter."""
    candidates = [raw_title or "", fallback_user_text or ""]
    for cand in candidates:
        c = cand.strip()
        if not c or is_harness_injected_user_message(c):
            continue
        cleaned, atts = parse_user_text_and_attachments(c)
        # If raw_title was truncated by Codex SQLite BEFORE `## My request:`, skip to fallback_user_text!
        if (
            (c.startswith("# Files mentioned by the user:") or c.startswith("# Files pasted by the user:"))
            and "## My request:" not in c
            and fallback_user_text
            and cand is candidates[0]
        ):
            continue
        # Strip markdown links [label](url) -> label, or bare URLs keep domain+path briefly
        cleaned = re.sub(r"\[([^\]]+)\]\(([^)]+)\)", r"\1", cleaned)
        cleaned = cleaned.replace("\\\n", " ").replace("\r", " ").replace("\n", " ")
        cleaned = re.sub(r"^#+\s*", "", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip()
        if cleaned and not cleaned.startswith("codex-clipboard-"):
            return cleaned[:80] + ("…" if len(cleaned) > 80 else "")
        if atts:
            return f"查看附件: {atts[0]['name']}"[:80]
    return "(未命名 Codex 会话)"


def summarize_codex_tool_call(payload: Dict[str, Any]) -> Dict[str, str]:
    """Summarize a Codex `function_call` / `custom_tool_call` / `local_shell_call` into a crisp UI capsule."""
    ptype = payload.get("type") or "tool"
    name = payload.get("name") or payload.get("action") or ptype
    raw_args = payload.get("arguments") or payload.get("input") or ""
    if not isinstance(raw_args, str):
        try:
            raw_args = json.dumps(raw_args, ensure_ascii=False)
        except Exception:
            raw_args = str(raw_args)

    parsed_args: Dict[str, Any] = {}
    if raw_args.strip().startswith("{"):
        try:
            obj = json.loads(raw_args)
            if isinstance(obj, dict):
                parsed_args = obj
        except Exception:
            pass

    # 1. Browser / JS tool calls with human title or completion_summary
    if parsed_args.get("title"):
        return {
            "kind": "tool",
            "category": "browser" if name == "js" else "tool",
            "label": str(parsed_args["title"])[:90],
            "detail": (str(parsed_args.get("code") or raw_args))[:400],
        }
    if parsed_args.get("completion_summary"):
        return {
            "kind": "tool",
            "category": "check",
            "label": f"完成检查: {parsed_args['completion_summary']}"[:90],
            "detail": raw_args[:400],
        }

    # 2. Shell / exec_command
    cmd = parsed_args.get("cmd") or parsed_args.get("command")
    if isinstance(cmd, list):
        cmd = " ".join(str(x) for x in cmd)
    if isinstance(cmd, str) and cmd.strip():
        one_line = re.sub(r"\s+", " ", cmd.strip())
        return {
            "kind": "tool",
            "category": "terminal",
            "label": f"终端: {one_line[:76]}" + ("…" if len(one_line) > 76 else ""),
            "detail": cmd.strip()[:500],
        }

    # 3. Codex custom_tool_call `exec` wrapping `tools.web__run`, `tools.exec_command`, `apply_patch`, etc.
    if ptype == "custom_tool_call" and name == "exec":
        if "web__run" in raw_args:
            queries = [q.replace('\\"', '"').replace("\\\\", "\\") for q in re.findall(r'(?:"q"|q)\s*:\s*"((?:\\.|[^"\\])+)"', raw_args)]
            urls = [u.replace('\\"', '"') for u in re.findall(r'(?:"ref_id"|ref_id)\s*:\s*"((?:\\.|[^"\\])+)"', raw_args)]
            if queries:
                q_preview = " / ".join(queries[:2])
                extra = f" 等 {len(queries)} 项" if len(queries) > 2 else ""
                return {
                    "kind": "tool",
                    "category": "search",
                    "label": f"网页搜索: {q_preview[:68]}{extra}",
                    "detail": raw_args[:500],
                }
            if urls:
                return {
                    "kind": "tool",
                    "category": "search",
                    "label": f"读取网页: {urls[0][:72]}",
                    "detail": raw_args[:500],
                }
        cmds = [c.replace('\\"', '"').replace("\\n", " ") for c in re.findall(r'exec_command\(\{\s*(?:"cmd"|cmd)\s*:\s*"((?:\\.|[^"\\])+)"', raw_args)]
        if cmds:
            c_preview = " ; ".join(cmds[:2])
            return {
                "kind": "tool",
                "category": "terminal",
                "label": f"执行命令: {c_preview[:72]}" + ("…" if len(c_preview) > 72 else ""),
                "detail": raw_args[:500],
            }

    # 4. apply_patch
    if name == "apply_patch" or "*** Update File:" in raw_args or "*** Add File:" in raw_args:
        files = re.findall(r"\*\*\*\s+(?:Update|Add|Delete)\s+File:\s+([^\n\r]+)", raw_args)
        if files:
            f_preview = ", ".join(os.path.basename(f.strip()) for f in files[:3])
            extra = f" (+{len(files) - 3})" if len(files) > 3 else ""
            return {
                "kind": "tool",
                "category": "edit",
                "label": f"修改文件: {f_preview}{extra}",
                "detail": raw_args[:500],
            }

    # 5. Generic fallback
    compact = re.sub(r"\s+", " ", raw_args.strip())
    label = f"{name}: {compact[:64]}" + ("…" if len(compact) > 64 else "") if compact else f"调用 {name}"
    return {
        "kind": "tool",
        "category": "tool",
        "label": label,
        "detail": raw_args[:400],
    }


def _save_data_uri_image(data_uri: str, dest_dir: str, file_stem: str) -> Optional[Tuple[str, str]]:
    """Decode `data:image/<ext>;base64,...` to `<dest_dir>/<file_stem>.<ext>` and return `(filename, mime)`."""
    m = re.match(r"^data:(image/[a-zA-Z0-9.+-]+);base64,([\s\S]+)$", data_uri.strip())
    if not m:
        return None
    mime = m.group(1).lower()
    b64_payload = m.group(2)
    ext_map = {
        "image/png": "png",
        "image/jpeg": "jpg",
        "image/jpg": "jpg",
        "image/webp": "webp",
        "image/gif": "gif",
        "image/svg+xml": "svg",
    }
    ext = ext_map.get(mime, "png")
    fname = f"{file_stem}.{ext}"
    try:
        raw = base64.b64decode(b64_payload)
        os.makedirs(dest_dir, exist_ok=True)
        full_path = os.path.join(dest_dir, fname)
        with open(full_path, "wb") as f:
            f.write(raw)
        return fname, mime
    except Exception:
        return None


def parse_codex_rollout_to_ir(
    thread: Dict[str, Any],
    agy_project_name: str = "",
    agy_project_id: str = "",
    codex_home: Optional[str] = None,
    export_dir: Optional[str] = None,
) -> Dict[str, Any]:
    """Convert a Codex rollout file (`.jsonl` or `.jsonl.zst`) into Canonical Session IR v1.2."""
    tid = thread.get("thread_id") or thread.get("id") or ""
    resolved_path = resolve_rollout_path(thread.get("rollout_path") or "", codex_home=codex_home, thread_id=tid)
    lines = read_rollout_lines(resolved_path)

    tool_call_count = 0
    message_count = 0
    image_asset_paths: List[str] = []

    raw_turns: List[Dict[str, Any]] = []
    active: Optional[Dict[str, Any]] = None

    for line in lines:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except Exception:
            continue
        if obj.get("type") != "response_item":
            continue
        ts = obj.get("timestamp") or ""
        pl = obj.get("payload")
        if not isinstance(pl, dict):
            continue
        ptype = pl.get("type") or ""

        if ptype == "message":
            role = pl.get("role")
            if role not in ("user", "assistant"):
                continue
            text_parts: List[str] = []
            image_data_uris: List[str] = []
            for c in pl.get("content") or []:
                if not isinstance(c, dict):
                    continue
                ctype = c.get("type") or ""
                if isinstance(c.get("text"), str) and c["text"]:
                    text_parts.append(c["text"])
                elif ctype == "input_image":
                    img_url = c.get("image_url") or ""
                    if isinstance(img_url, str) and img_url:
                        image_data_uris.append(img_url)
            joined = "\n".join(text_parts).strip()

            if role == "user":
                if is_harness_injected_user_message(joined) and not image_data_uris:
                    continue
                clean_text, atts = parse_user_text_and_attachments(joined)
                turn_seq = len(raw_turns) + 1

                if image_data_uris:
                    existing_img_atts = [a for a in atts if a.get("kind") == "image"]
                    for idx_img, duri in enumerate(image_data_uris):
                        if idx_img < len(existing_img_atts):
                            target_att = existing_img_atts[idx_img]
                        else:
                            target_att = {
                                "kind": "image",
                                "name": f"粘贴截图 #{idx_img + 1}" if len(image_data_uris) > 1 else "粘贴截图",
                            }
                            atts.append(target_att)
                        if export_dir and duri.startswith("data:image/"):
                            assets_dir = os.path.join(export_dir, "assets")
                            saved = _save_data_uri_image(duri, assets_dir, f"{tid}_t{turn_seq}_{idx_img + 1}")
                            if saved is not None:
                                fname, mime = saved
                                rel = f"assets/{fname}"
                                target_att["asset_relpath"] = rel
                                target_att["mime"] = mime
                                image_asset_paths.append(os.path.join(assets_dir, fname))

                if not clean_text and not atts:
                    continue
                message_count += 1
                active = {
                    "timestamp": ts,
                    "user": {
                        "text": clean_text or "[图片提问]",
                        "attachments": atts,
                    },
                    "events": [],
                }
                raw_turns.append(active)
            elif role == "assistant":
                if not joined:
                    continue
                message_count += 1
                if active is None:
                    active = {
                        "timestamp": ts,
                        "user": {"text": "(会话继续)", "attachments": []},
                        "events": [],
                    }
                    raw_turns.append(active)
                active["events"].append({"kind": "assistant_msg", "timestamp": ts, "text": joined})

        elif ptype in ("function_call", "custom_tool_call", "local_shell_call", "web_search_call"):
            if active is None:
                continue
            tool_call_count += 1
            capsule = summarize_codex_tool_call(pl)
            capsule["timestamp"] = ts
            active["events"].append(capsule)

    # Convert raw_turns -> structured turns (separating intermediate progress steps from final Assistant answer)
    structured_turns: List[Dict[str, Any]] = []
    for idx, rt in enumerate(raw_turns, 1):
        evs = rt["events"]
        last_asst_idx = -1
        for i in range(len(evs) - 1, -1, -1):
            if evs[i].get("kind") == "assistant_msg":
                last_asst_idx = i
                break

        steps: List[Dict[str, Any]] = []
        final_assistant_text = ""
        final_assistant_ts = ""

        for i, ev in enumerate(evs):
            if i == last_asst_idx:
                final_assistant_text = ev["text"]
                final_assistant_ts = ev.get("timestamp") or ""
            elif ev.get("kind") == "assistant_msg":
                steps.append({
                    "kind": "note",
                    "category": "thought",
                    "label": ev["text"][:88] + ("…" if len(ev["text"]) > 88 else ""),
                    "detail": ev["text"],
                    "timestamp": ev.get("timestamp") or "",
                })
            else:
                steps.append(ev)

        structured_turns.append({
            "turn_index": idx,
            "timestamp": rt["timestamp"],
            "user": rt["user"],
            "steps": steps,
            "assistant": {
                "timestamp": final_assistant_ts,
                "text": final_assistant_text,
            },
        })

    first_user_text = structured_turns[0]["user"]["text"] if structured_turns else ""
    clean_title = clean_codex_title(thread.get("title"), fallback_user_text=first_user_text)

    ts_num = thread.get("updated_at")
    updated_iso = str(ts_num or "")
    if isinstance(ts_num, (int, float)) and ts_num > 0:
        try:
            updated_iso = datetime.datetime.fromtimestamp(ts_num).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            pass

    return {
        "schema_version": "1.2",
        "source": "codex",
        "thread_id": tid,
        "clean_title": clean_title,
        "raw_title": thread.get("title") or "",
        "project_name": agy_project_name,
        "agy_project_id": agy_project_id,
        "cwd": thread.get("cwd") or "",
        "archived": bool(thread.get("archived", False)),
        "is_pinned": bool(thread.get("is_pinned", False)),
        "rollout_path": resolved_path,
        "updated_at": ts_num,
        "updated_iso": updated_iso,
        "image_asset_paths": image_asset_paths,
        "stats": {
            "turn_count": len(structured_turns),
            "message_count": message_count,
            "tool_call_count": tool_call_count,
            "image_count": len(image_asset_paths),
        },
        "turns": structured_turns,
    }


def format_ir_to_markdown(ir: Dict[str, Any]) -> str:
    """Render a clean human-readable Markdown archive from Session IR."""
    stats = ir.get("stats") or {}
    lines = [
        f"# {ir.get('clean_title') or '(untitled)'}",
        "",
        f"- **Source**: `OpenAI Codex` (`{ir.get('thread_id')}`)",
        f"- **Antigravity Project**: `{ir.get('project_name') or ''}`",
        f"- **Workspace CWD**: `{ir.get('cwd') or ''}`",
        f"- **Archived**: `{bool(ir.get('archived'))}`",
        f"- **Last Updated**: `{ir.get('updated_iso') or ''}`",
        f"- **Turns / Tool Steps**: `{stats.get('turn_count', 0)} turns` · `{stats.get('tool_call_count', 0)} tool calls`",
        "",
        "---",
        "",
    ]
    turns = ir.get("turns") or []
    if not turns:
        lines.append("_该会话未提取到有效对话轮次。_\n")
        return "\n".join(lines)

    for t in turns:
        idx = t.get("turn_index")
        u = t.get("user") or {}
        atts = u.get("attachments") or []
        non_img = [a for a in atts if not a.get("asset_relpath")]
        att_badge = ""
        if non_img:
            att_badge = "  \n> 📎 附件: " + ", ".join(f"`{a.get('name')}`" for a in non_img)
        lines.append(f"## Turn {idx} · User{att_badge}\n")
        for a in atts:
            if a.get("asset_relpath"):
                lines.append(f"![{a.get('name') or '粘贴截图'}](./{a['asset_relpath']})\n")
        lines.append(u.get("text") or "")
        lines.append("")

        steps = t.get("steps") or []
        if steps:
            lines.append(f"<details><summary>执行过程（{len(steps)} 步工具与中间进展）</summary>\n")
            for s in steps:
                if s.get("kind") == "note":
                    lines.append(f"- 💬 {s.get('detail')}")
                else:
                    lines.append(f"- 🔧 `{s.get('label')}`")
            lines.append("\n</details>\n")

        asst = (t.get("assistant") or {}).get("text") or ""
        if asst:
            lines.append(f"### Turn {idx} · Assistant\n")
            lines.append(asst)
            lines.append("")
        lines.append("---\n")
    return "\n".join(lines)


def build_full_context_prompt_from_ir(
    ir: Dict[str, Any],
    ir_path: str,
    md_path: str,
    use_mcp_app: bool = True,
    mcp_server_name: str = "codex-imported_codex-sessions",
    max_context_chars: int = 48000,
) -> str:
    """Build the opening handoff prompt injected into Antigravity `CreateConversation`.

    1. Embeds the FULL multi-turn conversation from Session IR (with smart middle-compaction only if >48k chars)
       so follow-up questions in this thread have complete memory of every turn, decision, and code change.
    2. Instructs the assistant to immediately invoke `render_codex_session(thread_id=...)` so the native
       MCP App left/right chat bubble UI renders inline at the top of the session (with graceful fallback
       to clean turn-by-turn recap if MCP UI isn't enabled yet).
    """
    tid = ir.get("thread_id") or ""
    title = ir.get("clean_title") or "(untitled)"
    turns = ir.get("turns") or []
    stats = ir.get("stats") or {}

    turn_blocks: List[str] = []
    for t in turns:
        idx = t.get("turn_index")
        u_text = (t.get("user") or {}).get("text") or ""
        atts = (t.get("user") or {}).get("attachments") or []
        att_str = (" [附件: " + ", ".join(a["name"] for a in atts) + "]") if atts else ""
        steps = t.get("steps") or []
        tool_labels = [s.get("label", "") for s in steps if s.get("kind") == "tool"]
        tool_line = f"\n[中间工具步骤 ({len(tool_labels)}): {' | '.join(tool_labels[:6])}]" if tool_labels else ""
        a_text = (t.get("assistant") or {}).get("text") or "(无最终文本回复)"
        turn_blocks.append(
            f"### [Turn {idx}] User{att_str}\n{u_text}{tool_line}\n\n### [Turn {idx}] Assistant\n{a_text}"
        )

    joined_turns = "\n\n---\n\n".join(turn_blocks) if turn_blocks else "(空会话)"
    if len(joined_turns) > max_context_chars and len(turn_blocks) > 4:
        head_part = "\n\n---\n\n".join(turn_blocks[:2])
        tail_part = "\n\n---\n\n".join(turn_blocks[-3:])
        omitted = len(turn_blocks) - 5
        joined_turns = (
            f"{head_part}\n\n"
            f"--- [中间省略 {omitted} 轮超长历史，完整内容已保存在 Session IR `{ir_path}`] ---\n\n"
            f"{tail_part}"
        )
    elif len(joined_turns) > max_context_chars:
        joined_turns = joined_turns[:max_context_chars] + f"\n\n...[超长截断，完整内容见 `{ir_path}`]..."

    if use_mcp_app:
        instruction = (
            "指令（静态历史会话还原）：\n"
            "1. **严禁执行任何终端命令、修改任何代码文件或调用任何其他工具**。\n"
            f"2. 请立即通过 `call_mcp_tool` 调用 `ServerName=\"{mcp_server_name}\"`, `ToolName=\"render_codex_session\"`, "
            f"`Arguments={{\"thread_id\": \"{tid}\"}}`（无需先读取 schema 文件），将完整的左右聊天气泡界面直接渲染在当前会话中；"
            "调用完成后仅回复一行简短提示：「已还原完整 Codex 历史对话，可在气泡中检索或直接在下方继续提问。」\n"
            "3. 若当前环境未启用该 MCP 服务，请直接用清晰的 Markdown 把上面每一轮的 `User` 与 `Assistant` 完整问答排布出来，方便我直接接着往下聊。"
        )
    else:
        instruction = (
            "指令（静态历史会话还原）：严禁执行任何终端命令或修改文件。"
            "请直接用清晰的 Markdown 将上述每一轮的问答过程与当前结论完整排布出来，等待我继续提问。"
        )

    return (
        f"【Codex 会话迁移 · {title}】\n"
        f"- 会话 ID：`{tid}` · 共 `{stats.get('turn_count', 0)}` 轮对话 / `{stats.get('tool_call_count', 0)}` 次工具调用\n"
        f"- Session IR：`{ir_path}`\n"
        f"- Markdown 档案：`{md_path}`\n\n"
        "<codex_session_ir_context>\n"
        f"{joined_turns}\n"
        "</codex_session_ir_context>\n\n"
        "---\n"
        f"{instruction}"
    )

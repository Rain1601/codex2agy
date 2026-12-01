#!/usr/bin/env python3
"""Zero-dependency MCP App server for viewing migrated Codex sessions as full chat bubbles.

Protocol:
- MCP JSON-RPC 2.0 over stdio (newline-delimited UTF-8 JSON, Python 3.9+ stdlib only).
- Advertises `tools` and `resources` capabilities + `ui://codex-sessions/viewer.html` (`text/html;profile=mcp-app`).
- Tools:
  1. `render_codex_session` (inline UI): Renders a migrated Codex session's full User/Assistant/Tool-step bubbles
     directly inside an Antigravity conversation stream.
  2. `browse_codex_sessions` (`aux_pane` entrypoint "Codex 历史会话"): Side-pane session browser with project filter
     and full-text search across all migrated `.ir.json` files.
  3. `app_load_session` (`visibility: ["app"]`): App-only RPC for switching sessions, full-text search, or loading
     large (>850 KB) session transcripts without hitting the 1 MiB trajectory step cap.
"""

import argparse
import base64
import copy
import glob
import json
import os
import sys
from typing import Any, Dict, List, Optional, Tuple

APP_URI = "ui://codex-sessions/viewer.html"
MIME_MCP_APP = "text/html;profile=mcp-app"
SUPPORTED_VERSIONS = ("2025-11-25", "2025-06-18", "2024-11-05")
SERVER_INFO = {"name": "codex-sessions", "version": "1.1.0"}
INLINE_MAX_BYTES = 820 * 1024  # Safely below Antigravity's 1 MiB trajectory CallToolResult limit


def expand(path: str) -> str:
    return os.path.abspath(os.path.expanduser(path))


class SessionStore:
    def __init__(self, imports_root: str, html_path: str):
        self.imports_root = expand(imports_root)
        self.html_path = expand(html_path)

    def read_viewer_html(self) -> str:
        if os.path.isfile(self.html_path):
            with open(self.html_path, "r", encoding="utf-8") as f:
                return f.read()
        return "<!doctype html><html><body><p>Viewer HTML missing.</p></body></html>"

    def _iter_ir_files(self) -> List[str]:
        if not os.path.isdir(self.imports_root):
            return []
        return sorted(glob.glob(os.path.join(self.imports_root, "**", "*.ir.json"), recursive=True))

    def _hydrate_images(self, ir: Dict[str, Any], ir_fp: str) -> Dict[str, Any]:
        base_dir = os.path.dirname(ir_fp)
        out = copy.deepcopy(ir)
        for t in out.get("turns") or []:
            atts = (t.get("user") or {}).get("attachments") or []
            for a in atts:
                rel = a.get("asset_relpath")
                if not rel or a.get("data_url"):
                    continue
                img_fp = os.path.normpath(os.path.join(base_dir, rel))
                # Path-traversal guard: asset must reside inside base_dir
                if not img_fp.startswith(os.path.normpath(base_dir) + os.sep) or not os.path.isfile(img_fp):
                    continue
                try:
                    with open(img_fp, "rb") as f:
                        b64 = base64.b64encode(f.read()).decode("ascii")
                    mime = a.get("mime") or "image/png"
                    a["data_url"] = f"data:{mime};base64,{b64}"
                except Exception:
                    continue
        return out

    def load_ir_by_id(self, thread_id: str, include_images: bool = True) -> Optional[Dict[str, Any]]:
        tid = (thread_id or "").strip()
        if not tid:
            return None
        files = self._iter_ir_files()
        matched_fp = None
        for fp in files:
            if os.path.basename(fp) == f"{tid}.ir.json":
                matched_fp = fp
                break
        if matched_fp is None:
            for fp in files:
                if os.path.basename(fp).startswith(tid):
                    matched_fp = fp
                    break
        if matched_fp is None:
            return None
        try:
            with open(matched_fp, "r", encoding="utf-8") as f:
                ir = json.load(f)
            return self._hydrate_images(ir, matched_fp) if include_images else ir
        except Exception:
            return None

    def list_index(self, project: str = "", query: str = "") -> Tuple[List[Dict[str, Any]], List[str]]:
        proj_filter = (project or "").strip().lower()
        q_filter = (query or "").strip().lower()
        items: List[Dict[str, Any]] = []
        projects_set = set()

        for fp in self._iter_ir_files():
            try:
                with open(fp, "r", encoding="utf-8") as f:
                    ir = json.load(f)
            except Exception:
                continue
            pname = ir.get("project_name") or os.path.basename(os.path.dirname(fp))
            projects_set.add(pname)
            if proj_filter and proj_filter != "all" and proj_filter not in pname.lower():
                continue

            title = ir.get("clean_title") or "(untitled)"
            tid = ir.get("thread_id") or os.path.basename(fp).replace(".ir.json", "")
            turns = ir.get("turns") or []

            matched_snippet = ""
            if q_filter:
                hay_title = f"{title} {pname} {tid}".lower()
                if q_filter not in hay_title:
                    found_in_turn = False
                    for t in turns:
                        u_txt = ((t.get("user") or {}).get("text") or "")
                        a_txt = ((t.get("assistant") or {}).get("text") or "")
                        pos_u = u_txt.lower().find(q_filter)
                        pos_a = a_txt.lower().find(q_filter)
                        if pos_u >= 0:
                            start = max(0, pos_u - 24)
                            matched_snippet = u_txt[start : start + 90].replace("\n", " ")
                            found_in_turn = True
                            break
                        if pos_a >= 0:
                            start = max(0, pos_a - 24)
                            matched_snippet = a_txt[start : start + 90].replace("\n", " ")
                            found_in_turn = True
                            break
                    if not found_in_turn:
                        continue

            first_preview = ""
            if turns:
                first_preview = ((turns[0].get("assistant") or {}).get("text") or "")[:120].replace("\n", " ")

            stats = ir.get("stats") or {}
            items.append({
                "thread_id": tid,
                "clean_title": title,
                "project_name": pname,
                "cwd": ir.get("cwd") or "",
                "archived": bool(ir.get("archived")),
                "is_pinned": bool(ir.get("is_pinned")),
                "updated_at": ir.get("updated_at") or 0,
                "updated_iso": ir.get("updated_iso") or "",
                "turn_count": stats.get("turn_count", len(turns)),
                "tool_call_count": stats.get("tool_call_count", 0),
                "preview": matched_snippet or first_preview,
            })

        items.sort(key=lambda x: (x.get("updated_at") or 0), reverse=True)
        return items, sorted(projects_set)

    @staticmethod
    def pack_session_for_inline(ir: Dict[str, Any]) -> Tuple[Dict[str, Any], bool]:
        raw = json.dumps(ir, ensure_ascii=False)
        if len(raw.encode("utf-8")) <= INLINE_MAX_BYTES:
            return ir, False
        # First try stripping heavy base64 `data_url` while keeping all turns intact; app fetches images via app_load_session
        no_img = copy.deepcopy(ir)
        for t in no_img.get("turns") or []:
            for a in (t.get("user") or {}).get("attachments") or []:
                a.pop("data_url", None)
        raw_no_img = json.dumps(no_img, ensure_ascii=False)
        if len(raw_no_img.encode("utf-8")) <= INLINE_MAX_BYTES:
            return no_img, True
        slim = dict(no_img)
        slim["turns"] = (no_img.get("turns") or [])[:5]
        return slim, True


def build_tool_definitions() -> List[Dict[str, Any]]:
    read_only_ann = {
        "readOnlyHint": True,
        "destructiveHint": False,
        "idempotentHint": True,
        "openWorldHint": False,
    }
    return [
        {
            "name": "render_codex_session",
            "title": "Render Codex Session Bubbles",
            "description": (
                "Render a migrated OpenAI Codex conversation inline as interactive left/right chat bubbles "
                "(User prompts, collapsible tool steps, Assistant answers, search, and 1-click context attach)."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_id": {
                        "type": "string",
                        "description": "Codex thread ID (or prefix) to render inline.",
                    }
                },
                "required": ["thread_id"],
            },
            "annotations": read_only_ann,
            "_meta": {
                "ui": {
                    "resourceUri": APP_URI,
                }
            },
        },
        {
            "name": "browse_codex_sessions",
            "title": "Codex 历史会话",
            "description": (
                "Open the side-pane Codex Historical Session Browser to filter migrated sessions by project, "
                "search across full conversation contents, and read full multi-turn bubbles side-by-side."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Optional project name filter."},
                    "query": {"type": "string", "description": "Optional full-text search query."},
                    "thread_id": {"type": "string", "description": "Optional initial Codex thread ID to select."},
                },
            },
            "annotations": read_only_ann,
            "_meta": {
                "ui": {
                    "resourceUri": APP_URI,
                },
                "com.google.antigravity/ui": {
                    "entrypoints": [
                        {"type": "aux_pane", "title": "Codex 历史会话"},
                    ]
                },
            },
        },
        {
            "name": "app_load_session",
            "title": "Load Codex Session Data",
            "description": "App-only helper to load full Session IR or filtered session index.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "thread_id": {"type": "string"},
                    "project": {"type": "string"},
                    "query": {"type": "string"},
                },
            },
            "annotations": read_only_ann,
            "_meta": {
                "ui": {
                    "visibility": ["app"],
                }
            },
        },
    ]


class CodexSessionsMCPServer:
    def __init__(self, store: SessionStore):
        self.store = store

    def handle_message(self, msg: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        if not isinstance(msg, dict):
            return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
        method = msg.get("method")
        req_id = msg.get("id")
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}

        # Notifications have no `id` and expect no response
        if req_id is None:
            return None

        try:
            result = self.dispatch(str(method or ""), params)
            return {"jsonrpc": "2.0", "id": req_id, "result": result}
        except KeyError as ke:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(ke)}}
        except ValueError as ve:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": str(ve)}}
        except Exception as exc:
            return {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}}

    def dispatch(self, method: str, params: Dict[str, Any]) -> Dict[str, Any]:
        if method == "initialize":
            requested = params.get("protocolVersion")
            chosen = requested if requested in SUPPORTED_VERSIONS else SUPPORTED_VERSIONS[0]
            return {
                "protocolVersion": chosen,
                "capabilities": {
                    "tools": {"listChanged": False},
                    "resources": {"listChanged": False},
                },
                "serverInfo": SERVER_INFO,
                "instructions": (
                    "Provides interactive chat-bubble views for migrated Codex sessions (`render_codex_session` inline "
                    "and `browse_codex_sessions` in the side pane)."
                ),
            }

        if method == "ping":
            return {}

        if method == "resources/list":
            return {
                "resources": [
                    {
                        "uri": APP_URI,
                        "name": "Codex Session Bubble Viewer",
                        "description": "Interactive left/right chat bubble UI for migrated Codex sessions.",
                        "mimeType": MIME_MCP_APP,
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            }

        if method == "resources/read":
            uri = params.get("uri")
            if uri != APP_URI:
                raise KeyError(f"Unknown resource URI: {uri}")
            return {
                "contents": [
                    {
                        "uri": APP_URI,
                        "mimeType": MIME_MCP_APP,
                        "text": self.store.read_viewer_html(),
                        "_meta": {"ui": {"prefersBorder": False}},
                    }
                ]
            }

        if method == "tools/list":
            return {"tools": build_tool_definitions()}

        if method == "tools/call":
            tname = params.get("name") or ""
            args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}
            return self.call_tool(tname, args)

        raise ValueError(f"Method not found: {method}")

    def call_tool(self, name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "render_codex_session":
            tid = str(args.get("thread_id") or "").strip()
            ir = self.store.load_ir_by_id(tid)
            if ir is None:
                items, projects = self.store.list_index()
                return {
                    "isError": True,
                    "content": [{"type": "text", "text": f"Codex session `{tid}` not found in `{self.store.imports_root}`."}],
                    "structuredContent": {
                        "mode": "inline",
                        "error": f"未找到会话 `{tid}` 的 Session IR 文件。",
                        "sessions": items[:30],
                        "projects": projects,
                    },
                }
            packed_ir, needs_full_fetch = self.store.pack_session_for_inline(ir)
            stats = ir.get("stats") or {}
            summary_txt = (
                f"Rendered Codex session \"{ir.get('clean_title')}\" (`{ir.get('thread_id')}`): "
                f"{stats.get('turn_count', 0)} turns, {stats.get('tool_call_count', 0)} tool steps."
            )
            return {
                "content": [{"type": "text", "text": summary_txt}],
                "structuredContent": {
                    "mode": "inline",
                    "session": packed_ir,
                    "needs_full_fetch": needs_full_fetch,
                },
            }

        if name == "browse_codex_sessions":
            proj = str(args.get("project") or "")
            query = str(args.get("query") or "")
            tid = str(args.get("thread_id") or "")
            items, projects = self.store.list_index(project=proj, query=query)
            active_ir = None
            target_tid = tid or (items[0]["thread_id"] if items else "")
            if target_tid:
                raw_ir = self.store.load_ir_by_id(target_tid)
                if raw_ir is not None:
                    active_ir, needs_fetch = self.store.pack_session_for_inline(raw_ir)
                else:
                    needs_fetch = False
            else:
                needs_fetch = False
            return {
                "content": [
                    {
                        "type": "text",
                        "text": f"Opened Codex session browser ({len(items)} migrated sessions across {len(projects)} projects).",
                    }
                ],
                "structuredContent": {
                    "mode": "browser",
                    "projects": projects,
                    "selected_project": proj or "all",
                    "query": query,
                    "sessions": items[:200],
                    "session": active_ir,
                    "needs_full_fetch": needs_fetch,
                },
            }

        if name == "app_load_session":
            tid = str(args.get("thread_id") or "").strip()
            proj = str(args.get("project") or "")
            query = str(args.get("query") or "")
            resp_data: Dict[str, Any] = {}
            if tid:
                resp_data["session"] = self.store.load_ir_by_id(tid)
            if proj or query or not tid:
                items, projects = self.store.list_index(project=proj, query=query)
                resp_data["sessions"] = items[:200]
                resp_data["projects"] = projects
                if not tid and items and resp_data.get("session") is None:
                    resp_data["session"] = self.store.load_ir_by_id(items[0]["thread_id"])
            return {
                "content": [{"type": "text", "text": "ok"}],
                "structuredContent": resp_data,
            }

        return {
            "isError": True,
            "content": [{"type": "text", "text": f"Unknown tool: {name}"}],
        }


def main() -> int:
    parser = argparse.ArgumentParser(description="codex-sessions MCP App server")
    parser.add_argument(
        "--imports-root",
        default=os.environ.get(
            "CODEX_SESSIONS_ROOT",
            "~/.gemini/config/plugins/codex-imported/project_imports",
        ),
    )
    parser.add_argument(
        "--html-path",
        default=os.environ.get(
            "CODEX_SESSIONS_HTML",
            os.path.join(os.path.dirname(os.path.abspath(__file__)), "..", "ui", "session_viewer_app.html"),
        ),
    )
    args = parser.parse_args()

    store = SessionStore(args.imports_root, args.html_path)
    server = CodexSessionsMCPServer(store)

    try:
        while True:
            raw = sys.stdin.buffer.readline()
            if not raw:
                break
            line = raw.strip()
            if not line:
                continue
            try:
                msg = json.loads(line.decode("utf-8"))
            except Exception:
                err_resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}}
                sys.stdout.buffer.write(json.dumps(err_resp, separators=(",", ":")).encode("utf-8") + b"\n")
                sys.stdout.buffer.flush()
                continue

            resp = server.handle_message(msg)
            if resp is not None:
                encoded = json.dumps(resp, ensure_ascii=True, separators=(",", ":"))
                sys.stdout.buffer.write(encoded.encode("utf-8") + b"\n")
                sys.stdout.buffer.flush()
        return 0
    except BrokenPipeError:
        return 0
    except KeyboardInterrupt:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())

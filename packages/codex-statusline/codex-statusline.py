"""A Codex statusline provider using newline-delimited MCP over stdio."""

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path


URI = "ui://codex-statusline/footer"
TOOL = {
    "name": "statusline",
    "title": "Codex statusline",
    "description": "Show the current model, context, usage limits and workspace.",
    "inputSchema": {"type": "object", "properties": {}},
    "_meta": {
        "openai/ui": {"entrypoints": [{"type": "statusline", "resourceUri": URI}]}
    },
}


def text(value, color):
    return {"type": "text", "props": {"color": color}, "children": [value]}


def git_branch(cwd):
    try:
        return subprocess.check_output(
            ["git", "symbolic-ref", "--quiet", "--short", "HEAD"],
            cwd=cwd,
            stderr=subprocess.DEVNULL,
            text=True,
            timeout=250 / 1000,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return ""


def usage_limits(account):
    rate_limits = account.get("rate_limits") or []
    bucket = next((limit for limit in rate_limits if limit.get("limit_id") == "codex"), None)
    if bucket is None and len(rate_limits) == 1:
        bucket = rate_limits[0]
    if bucket is None:
        return

    windows = {
        window.get("window_minutes"): window
        for key in ("primary_limit", "secondary_limit")
        if (window := bucket.get(key))
    }
    for minutes, label, reset_format in (
        (5 * 60, "5h", "%H:%M"),
        (7 * 24 * 60, "week", "%a %H:%M"),
    ):
        window = windows.get(minutes)
        if window is None:
            continue
        label = f"{label}: {window['used_percent']:.0f}%"
        if (reset := window.get("resets_at")) is not None:
            label += datetime.fromtimestamp(reset).strftime(f" · {reset_format}")
        yield text(label, "status-limit")


def render(state):
    thread = state.get("thread") or {}
    model = thread.get("model") or {}
    usage = thread.get("usage") or {}
    context = usage.get("context") or {}
    cost = usage.get("cost") or {}
    cwd = (thread.get("workspace") or {}).get("cwd")

    model_name = model.get("display_name") or "Codex"
    if reasoning := model.get("reasoning_level"):
        model_name += f" {reasoning}"
    fields = [text(model_name, "status-model")]

    if (used := context.get("used_percentage")) is not None:
        fields.append(text(f"{max(0, 100 - used):.0f}% left", "status-usage"))
    if size := context.get("context_window_size"):
        compact_size = f"{size / 1_000_000:g}M" if size >= 1_000_000 else f"{size / 1000:g}k"
        fields.append(text(f"ctx: {compact_size}", "status-metadata"))
    if (dollars := cost.get("total_cost_usd")) is not None:
        fields.append(text(f"${dollars:.2f}", "status-usage"))
    if cwd and (branch := git_branch(cwd)):
        fields.append(text(branch, "status-branch"))
    fields.extend(usage_limits(state.get("account") or {}))

    items = []
    for field in fields:
        if items:
            items.append(text("|", "status-metadata"))
        items.append(field)
    footer = {"type": "row", "props": {"gap": 1, "wrap": "wrap"}, "children": items}
    if not cwd:
        return footer
    home = str(Path.home())
    if cwd == home or cwd.startswith(f"{home}/"):
        cwd = "~" + cwd[len(home):]
    return {
        "type": "col",
        "props": {"gap": 0},
        "children": [footer, text(f"cwd: {cwd}", "status-path")],
    }


def respond(method, params):
    if method == "initialize":
        return {
            "protocolVersion": "2025-06-18",
            "capabilities": {"tools": {}, "resources": {}},
            "serverInfo": {"name": "codex-statusline", "version": "0.1.0"},
        }
    if method == "ping":
        return {}
    if method == "tools/list":
        return {"tools": [TOOL]}
    if method == "tools/call":
        if params.get("name") != TOOL["name"]:
            raise ValueError("Unknown tool name")
        return {
            "content": [{"type": "text", "text": f"The statusline resource is {URI}."}]
        }
    if method == "resources/list":
        return {
            "resources": [
                {"name": "footer", "uri": URI, "mimeType": "application/json"}
            ]
        }
    if method == "resources/templates/list":
        return {"resourceTemplates": []}
    if method == "resources/read":
        if params.get("uri") != URI:
            raise ValueError("Unknown resource URI")
        state = params.get("_meta", {}).get("com.openai/codex-statusline-state", {})
        return {
            "contents": [
                {
                    "uri": URI,
                    "mimeType": "application/json",
                    "text": json.dumps(render(state), ensure_ascii=False),
                }
            ]
        }
    raise KeyError(method)


def main():
    for line in sys.stdin.buffer:
        reply = {"jsonrpc": "2.0", "id": None}
        try:
            request = json.loads(line)
            if not isinstance(request, dict) or not isinstance(
                request.get("method"), str
            ):
                reply["error"] = {"code": -32600, "message": "Invalid request"}
            elif "id" not in request:
                continue
            else:
                reply["id"] = request["id"]
                reply["result"] = respond(request["method"], request.get("params", {}))
        except json.JSONDecodeError:
            reply["error"] = {"code": -32700, "message": "Parse error"}
        except KeyError:
            reply["error"] = {"code": -32601, "message": "Method not found"}
        except (TypeError, ValueError, AttributeError):
            reply["error"] = {"code": -32602, "message": "Invalid parameters"}
        print(json.dumps(reply), flush=True)


if __name__ == "__main__":
    main()

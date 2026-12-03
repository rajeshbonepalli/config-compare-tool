#!/usr/bin/env python3
"""
Config Compare Tool
Compares configuration exports from two environments before deployment.
Supports JSON, YAML, ENV, INI/Properties, XML, directories, and ZIP archives.
"""

import argparse
import configparser
import fnmatch
import html
import http.server
import io
import json
import os
import re
import socketserver
import sys
import tempfile
import webbrowser
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path
from typing import Any, Dict, List, Tuple

SECRET_KEY_PATTERNS = (
    "*password*",
    "*passwd*",
    "*secret*",
    "*token*",
    "*api_key*",
    "*apikey*",
    "*private_key*",
    "*credential*",
)


def is_secret_key(key: str) -> bool:
    low = key.lower()
    return any(fnmatch.fnmatch(low, pat) for pat in SECRET_KEY_PATTERNS)


def mask_value(key: str, val: Any, reveal_secrets: bool = False) -> Any:
    if reveal_secrets or val is None:
        return val
    if is_secret_key(key):
        s = str(val)
        if len(s) <= 4:
            return "****"
        return f"{s[:2]}****{s[-2:]}"
    return val


def parse_env_or_properties(text: str) -> Dict[str, Any]:
    result: Dict[str, Any] = {}
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith(";"):
            continue
        if line.startswith("export "):
            line = line[7:].strip()
        if "=" in line:
            k, v = line.split("=", 1)
        elif ":" in line:
            k, v = line.split(":", 1)
        else:
            continue
        k = k.strip()
        v = v.strip().strip('"').strip("'")
        result[k] = v
    return result


def parse_simple_yaml(text: str) -> Dict[str, Any]:
    try:
        import yaml  # type: ignore

        loaded = yaml.safe_load(text)
        return loaded if isinstance(loaded, dict) else {"root": loaded}
    except ImportError:
        pass

    root: Dict[str, Any] = {}
    stack: List[Tuple[int, Dict[str, Any]]] = [(-1, root)]
    for raw_line in text.splitlines():
        if not raw_line.strip() or raw_line.lstrip().startswith("#"):
            continue
        indent = len(raw_line) - len(raw_line.lstrip(" "))
        line = raw_line.strip()
        if ":" not in line:
            continue
        key, val = line.split(":", 1)
        key = key.strip()
        val = val.strip()
        while len(stack) > 1 and indent <= stack[-1][0]:
            stack.pop()
        current = stack[-1][1]
        if val == "":
            nested: Dict[str, Any] = {}
            current[key] = nested
            stack.append((indent, nested))
        else:
            val_clean = val.strip('"').strip("'")
            if val_clean.lower() in ("true", "false"):
                current[key] = val_clean.lower() == "true"
            elif re.fullmatch(r"-?\d+", val_clean):
                current[key] = int(val_clean)
            elif re.fullmatch(r"-?\d+\.\d+", val_clean):
                current[key] = float(val_clean)
            else:
                current[key] = val_clean
    return root


def xml_to_dict(elem: ET.Element) -> Any:
    children = list(elem)
    result: Dict[str, Any] = {}
    for attr_k, attr_v in elem.attrib.items():
        result[f"@{attr_k}"] = attr_v
    if children:
        grouped: Dict[str, List[Any]] = {}
        for child in children:
            grouped.setdefault(child.tag, []).append(xml_to_dict(child))
        for tag, items in grouped.items():
            result[tag] = items[0] if len(items) == 1 else items
    text = (elem.text or "").strip()
    if text:
        if result:
            result["#text"] = text
        else:
            return text
    return result


def parse_config_bytes(filename: str, raw_bytes: bytes) -> Dict[str, Any]:
    text = raw_bytes.decode("utf-8", errors="replace")
    ext = Path(filename).suffix.lower()
    name = Path(filename).name.lower()

    if ext == ".json":
        data = json.loads(text)
        return data if isinstance(data, dict) else {"root": data}
    if ext in (".yaml", ".yml"):
        return parse_simple_yaml(text)
    if ext == ".xml":
        root = ET.fromstring(text)
        return {root.tag: xml_to_dict(root)}
    if ext == ".ini":
        parser = configparser.ConfigParser()
        parser.read_string(text)
        return {s: dict(parser.items(s)) for s in parser.sections()}
    if ext in (".env", ".properties") or name.startswith(".env"):
        return parse_env_or_properties(text)

    # Fallback: try JSON then key=value
    try:
        data = json.loads(text)
        return data if isinstance(data, dict) else {"root": data}
    except Exception:
        return parse_env_or_properties(text)


def flatten_dict(data: Any, prefix: str = "") -> Dict[str, Any]:
    items: Dict[str, Any] = {}
    if isinstance(data, dict):
        for k in sorted(data.keys(), key=lambda x: str(x)):
            new_key = f"{prefix}.{k}" if prefix else str(k)
            items.update(flatten_dict(data[k], new_key))
    elif isinstance(data, list):
        for idx, val in enumerate(data):
            new_key = f"{prefix}[{idx}]"
            items.update(flatten_dict(val, new_key))
    else:
        items[prefix] = data
    return items


def load_source(path_str: str) -> Dict[str, Any]:
    p = Path(path_str)
    if not p.exists():
        raise FileNotFoundError(f"Path not found: {path_str}")

    if p.is_file():
        if p.suffix.lower() == ".zip":
            merged: Dict[str, Any] = {}
            with zipfile.ZipFile(p, "r") as zf:
                for member in sorted(zf.namelist()):
                    if member.endswith("/"):
                        continue
                    parsed = parse_config_bytes(member, zf.read(member))
                    flat = flatten_dict(parsed, prefix=member)
                    merged.update(flat)
            return merged
        parsed = parse_config_bytes(p.name, p.read_bytes())
        return flatten_dict(parsed)

    if p.is_dir():
        merged = {}
        for file_path in sorted(p.rglob("*")):
            if file_path.is_file():
                rel = file_path.relative_to(p).as_posix()
                parsed = parse_config_bytes(rel, file_path.read_bytes())
                flat = flatten_dict(parsed, prefix=rel)
                merged.update(flat)
        return merged

    raise ValueError(f"Unsupported path: {path_str}")


def should_ignore(key: str, ignore_patterns: List[str]) -> bool:
    return any(fnmatch.fnmatch(key, pat) for pat in ignore_patterns)


def compare_configs(
    source_map: Dict[str, Any],
    target_map: Dict[str, Any],
    ignore_patterns: List[str] | None = None,
    reveal_secrets: bool = False,
) -> Dict[str, Any]:
    ignore_patterns = ignore_patterns or []
    all_keys = sorted(set(source_map.keys()) | set(target_map.keys()))

    added: List[Dict[str, Any]] = []
    removed: List[Dict[str, Any]] = []
    modified: List[Dict[str, Any]] = []
    ignored_count = 0

    for key in all_keys:
        if should_ignore(key, ignore_patterns):
            ignored_count += 1
            continue

        in_src = key in source_map
        in_tgt = key in target_map

        if not in_src and in_tgt:
            added.append(
                {
                    "key": key,
                    "new_value": mask_value(key, target_map[key], reveal_secrets),
                }
            )
        elif in_src and not in_tgt:
            removed.append(
                {
                    "key": key,
                    "old_value": mask_value(key, source_map[key], reveal_secrets),
                }
            )
        else:
            old_val = source_map[key]
            new_val = target_map[key]
            if old_val != new_val or type(old_val) is not type(new_val):
                modified.append(
                    {
                        "key": key,
                        "old_value": mask_value(key, old_val, reveal_secrets),
                        "new_value": mask_value(key, new_val, reveal_secrets),
                        "type_changed": type(old_val).__name__ != type(new_val).__name__,
                    }
                )

    return {
        "summary": {
            "added": len(added),
            "removed": len(removed),
            "modified": len(modified),
            "ignored": ignored_count,
            "total_changes": len(added) + len(removed) + len(modified),
        },
        "added": added,
        "removed": removed,
        "modified": modified,
    }


def format_terminal(diff: Dict[str, Any], src_label: str, tgt_label: str) -> str:
    s = diff["summary"]
    lines = [
        f"Configuration Diff: {src_label} -> {tgt_label}",
        "=" * 64,
        f"Total Changes: {s['total_changes']} | + Added: {s['added']} | - Removed: {s['removed']} | ~ Modified: {s['modified']} | Ignored: {s['ignored']}",
        "",
    ]
    if s["total_changes"] == 0:
        lines.append("No configuration differences detected.")
        return "\n".join(lines)

    if diff["modified"]:
        lines.append("[~] MODIFIED KEYS:")
        for item in diff["modified"]:
            type_note = " (TYPE CHANGED)" if item["type_changed"] else ""
            lines.append(
                f"  ~ {item['key']}: {json.dumps(item['old_value'])} -> {json.dumps(item['new_value'])}{type_note}"
            )
        lines.append("")

    if diff["added"]:
        lines.append("[+] ADDED KEYS:")
        for item in diff["added"]:
            lines.append(f"  + {item['key']}: {json.dumps(item['new_value'])}")
        lines.append("")

    if diff["removed"]:
        lines.append("[-] REMOVED KEYS:")
        for item in diff["removed"]:
            lines.append(f"  - {item['key']}: {json.dumps(item['old_value'])}")
        lines.append("")

    return "\n".join(lines)


def format_markdown(diff: Dict[str, Any], src_label: str, tgt_label: str) -> str:
    s = diff["summary"]
    lines = [
        f"# Pre-Deployment Configuration Diff",
        f"**Baseline:** `{src_label}`  |  **Target:** `{tgt_label}`",
        "",
        f"- **Total Changes:** {s['total_changes']}",
        f"- **Modified:** {s['modified']}",
        f"- **Added:** {s['added']}",
        f"- **Removed:** {s['removed']}",
        f"- **Ignored:** {s['ignored']}",
        "",
    ]
    if s["total_changes"] == 0:
        lines.append("> No configuration differences detected.")
        return "\n".join(lines)

    if diff["modified"]:
        lines += [
            "## Modified Settings",
            "| Key | Before | After |",
            "| :--- | :--- | :--- |",
        ]
        for item in diff["modified"]:
            lines.append(
                f"| `{item['key']}` | `{json.dumps(item['old_value'])}` | `{json.dumps(item['new_value'])}` |"
            )
        lines.append("")

    if diff["added"]:
        lines += [
            "## Added Settings",
            "| Key | New Value |",
            "| :--- | :--- |",
        ]
        for item in diff["added"]:
            lines.append(f"| `{item['key']}` | `{json.dumps(item['new_value'])}` |")
        lines.append("")

    if diff["removed"]:
        lines += [
            "## Removed Settings",
            "| Key | Previous Value |",
            "| :--- | :--- |",
        ]
        for item in diff["removed"]:
            lines.append(f"| `{item['key']}` | `{json.dumps(item['old_value'])}` |")
        lines.append("")

    return "\n".join(lines)


WEB_UI_HTML = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<title>Config Compare Tool</title>
<style>
  body { font-family: system-ui, -apple-system, sans-serif; max-width: 1100px; margin: 24px auto; padding: 0 16px; background: #f8fafc; color: #0f172a; }
  h1 { margin-bottom: 4px; }
  .sub { color: #475569; margin-bottom: 20px; }
  .grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; }
  textarea { width: 100%; height: 220px; font-family: ui-monospace, monospace; font-size: 13px; padding: 10px; border: 1px solid #cbd5e1; border-radius: 6px; box-sizing: border-box; }
  .controls { margin: 16px 0; display: flex; gap: 12px; align-items: center; flex-wrap: wrap; }
  input[type=text] { padding: 8px 10px; border: 1px solid #cbd5e1; border-radius: 6px; width: 320px; }
  button { background: #2563eb; color: #fff; border: none; padding: 9px 18px; border-radius: 6px; font-weight: 600; cursor: pointer; }
  button:hover { background: #1d4ed8; }
  .card { background: #fff; border: 1px solid #e2e8f0; border-radius: 8px; padding: 16px; margin-top: 16px; }
  table { width: 100%; border-collapse: collapse; margin-top: 8px; font-size: 13px; }
  th, td { text-align: left; padding: 8px; border-bottom: 1px solid #e2e8f0; font-family: ui-monospace, monospace; }
  .mod { background: #fef9c3; }
  .add { background: #dcfce7; }
  .rem { background: #fee2e2; }
</style>
</head>
<body>
  <h1>Config Compare Tool</h1>
  <div class="sub">Paste or load two environment configuration exports (JSON, YAML, .env, XML, INI) to inspect changes before deployment.</div>
  <div class="grid">
    <div>
      <label><strong>Baseline Environment (e.g., Current Prod)</strong></label>
      <input type="file" id="fileA" onchange="loadFile(this, 'textA')">
      <textarea id="textA" placeholder='{"app": {"replicas": 2, "debug": false}}'></textarea>
    </div>
    <div>
      <label><strong>Target Environment (e.g., Release Candidate)</strong></label>
      <input type="file" id="fileB" onchange="loadFile(this, 'textB')">
      <textarea id="textB" placeholder='{"app": {"replicas": 4, "debug": false, "newFlag": true}}'></textarea>
    </div>
  </div>
  <div class="controls">
    <input type="text" id="ignore" placeholder="Ignore patterns (comma-separated, e.g. *.url, env)">
    <label><input type="checkbox" id="reveal"> Reveal masked secrets</label>
    <button onclick="runCompare()">Compare Configurations</button>
  </div>
  <div id="output"></div>
<script>
function loadFile(input, targetId) {
  const file = input.files[0];
  if (!file) return;
  const reader = new FileReader();
  reader.onload = e => {
    const el = document.getElementById(targetId);
    el.value = e.target.result;
    el.dataset.filename = file.name;
  };
  reader.readAsText(file);
}
async function runCompare() {
  const res = await fetch('/api/compare', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      textA: document.getElementById('textA').value,
      nameA: document.getElementById('textA').dataset.filename || 'baseline.json',
      textB: document.getElementById('textB').value,
      nameB: document.getElementById('textB').dataset.filename || 'target.json',
      ignore: document.getElementById('ignore').value,
      reveal: document.getElementById('reveal').checked
    })
  });
  const data = await res.json();
  const out = document.getElementById('output');
  if (data.error) { out.innerHTML = `<div class="card">Error: ${data.error}</div>`; return; }
  const s = data.summary;
  let rows = '';
  data.modified.forEach(m => rows += `<tr class="mod"><td>MODIFIED</td><td>${m.key}</td><td>${JSON.stringify(m.old_value)}</td><td>${JSON.stringify(m.new_value)}</td></tr>`);
  data.added.forEach(a => rows += `<tr class="add"><td>ADDED</td><td>${a.key}</td><td>—</td><td>${JSON.stringify(a.new_value)}</td></tr>`);
  data.removed.forEach(r => rows += `<tr class="rem"><td>REMOVED</td><td>${r.key}</td><td>${JSON.stringify(r.old_value)}</td><td>—</td></tr>`);
  out.innerHTML = `<div class="card">
    <strong>Summary:</strong> ${s.total_changes} changes (${s.modified} modified, ${s.added} added, ${s.removed} removed, ${s.ignored} ignored)
    ${s.total_changes ? `<table><thead><tr><th>Type</th><th>Key</th><th>Before</th><th>After</th></tr></thead><tbody>${rows}</tbody></table>` : '<p>No differences found.</p>'}
  </div>`;
}
</script>
</body>
</html>
"""


def run_web_server(port: int = 8765) -> None:
    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(WEB_UI_HTML.encode("utf-8"))

        def do_POST(self):
            if self.path != "/api/compare":
                self.send_response(404)
                self.end_headers()
                return
            length = int(self.headers.get("Content-Length", 0))
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            try:
                map_a = flatten_dict(parse_config_bytes(payload.get("nameA", "a.json"), payload["textA"].encode("utf-8")))
                map_b = flatten_dict(parse_config_bytes(payload.get("nameB", "b.json"), payload["textB"].encode("utf-8")))
                ignores = [x.strip() for x in payload.get("ignore", "").split(",") if x.strip()]
                diff = compare_configs(map_a, map_b, ignores, bool(payload.get("reveal")))
                body = json.dumps(diff).encode("utf-8")
                self.send_response(200)
            except Exception as exc:
                body = json.dumps({"error": str(exc)}).encode("utf-8")
                self.send_response(400)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format, *args):
            return

    with socketserver.TCPServer(("127.0.0.1", port), Handler) as httpd:
        url = f"http://127.0.0.1:{port}"
        print(f"Config Compare Web UI running at {url} (Press Ctrl+C to stop)")
        try:
            webbrowser.open(url)
        except Exception:
            pass
        httpd.serve_forever()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Compare configuration exports from two environments before deployment."
    )
    parser.add_argument("baseline", nargs="?", help="Baseline config file, directory, or .zip export")
    parser.add_argument("target", nargs="?", help="Target config file, directory, or .zip export")
    parser.add_argument(
        "--ignore",
        nargs="*",
        default=[],
        help="Glob patterns of keys to ignore (e.g., '*.url' 'database.host')",
    )
    parser.add_argument(
        "--format",
        choices=["terminal", "markdown", "json"],
        default="terminal",
        help="Output report format",
    )
    parser.add_argument("--output", "-o", help="Write report to a file instead of stdout")
    parser.add_argument(
        "--reveal-secrets",
        action="store_true",
        help="Show full values for secret/password/token keys instead of masking",
    )
    parser.add_argument(
        "--fail-on-diff",
        action="store_true",
        help="Exit with code 1 if any differences are detected (useful for CI/CD gates)",
    )
    parser.add_argument("--web", action="store_true", help="Launch local browser UI")
    parser.add_argument("--port", type=int, default=8765, help="Port for --web mode")

    args = parser.parse_args()

    if args.web:
        run_web_server(args.port)
        return 0

    if not args.baseline or not args.target:
        parser.error("baseline and target paths are required unless --web is specified")

    src_map = load_source(args.baseline)
    tgt_map = load_source(args.target)
    diff = compare_configs(
        src_map,
        tgt_map,
        ignore_patterns=args.ignore,
        reveal_secrets=args.reveal_secrets,
    )

    if args.format == "json":
        rendered = json.dumps(diff, indent=2)
    elif args.format == "markdown":
        rendered = format_markdown(diff, args.baseline, args.target)
    else:
        rendered = format_terminal(diff, args.baseline, args.target)

    if args.output:
        Path(args.output).write_text(rendered, encoding="utf-8")
        print(f"Report written to {args.output}")
    else:
        print(rendered)

    if args.fail_on_diff and diff["summary"]["total_changes"] > 0:
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())

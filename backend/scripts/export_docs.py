"""Regenerate the API docs in ../docs from the code, so they can never drift from it.

    cd backend && .venv/bin/python scripts/export_docs.py

docs/openapi.json            the OpenAPI 3 schema FastAPI serves at /openapi.json (no DB needed)
docs/postman_collection.json Postman v2.1 collection built from ../requests.http (same requests,
                             same comments, variables {{base}} and {{jid}})
"""
from __future__ import annotations

import json
import re
import sys
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[1]
ROOT = BACKEND.parent
sys.path.insert(0, str(BACKEND))

from app.main import create_app  # noqa: E402


def export_openapi() -> dict:
    return create_app("postgresql://unused/never-connected").openapi()   # schema only, lifespan never runs


def parse_requests_http(text: str) -> tuple[dict[str, str], list[dict]]:
    """Blocks start with '###'. The first '###' line of a block is the name, following '###' lines are
    the description, then 'METHOD URL', headers, a blank line, and an optional body."""
    variables = dict(re.findall(r"^@(\w+)\s*=\s*(.+?)\s*$", text, re.M))
    requests, block = [], None
    for line in text.splitlines() + ["###"]:
        if line.startswith("###"):
            if block and block.get("method"):
                requests.append(block)
            comment = line.lstrip("#").strip()
            if block and not block.get("method"):          # still in the comment lines of a block
                block["description"].append(comment)
            else:
                block = {"name": comment, "description": [], "headers": [], "body": []}
            continue
        if line.startswith("@"):                           # variables end the file header
            block = None
            continue
        if block is None:
            continue
        if "method" not in block:
            m = re.match(r"^(GET|POST|PUT|PATCH|DELETE)\s+(\S+)", line)
            if m:
                block["method"], block["url"] = m.groups()
            continue
        if not block["body"] and ":" in line and line.strip() and not line.lstrip().startswith("{"):
            k, v = line.split(":", 1)
            block["headers"].append({"key": k.strip(), "value": v.strip()})
        elif line.strip() or block["body"]:
            block["body"].append(line)
    return variables, requests


def to_postman(variables: dict[str, str], requests: list[dict]) -> dict:
    items = []
    for r in requests:
        raw_url = r["url"]
        path_query = raw_url.replace("{{base}}", "")
        path, _, query = path_query.partition("?")
        req = {
            "method": r["method"],
            "header": r["headers"],
            "url": {"raw": raw_url, "host": ["{{base}}"], "path": [p for p in path.split("/") if p],
                    "query": [dict(zip(("key", "value"), q.split("=", 1))) for q in query.split("&") if q]},
            "description": "\n".join([r["name"], *r["description"]]),
        }
        body = "\n".join(r["body"]).strip()
        if body:
            req["body"] = {"mode": "raw", "raw": body, "options": {"raw": {"language": "json"}}}
        items.append({"name": r["name"], "request": req})
    return {
        "info": {"name": "Factory Floor Traffic & Bay Interlock API",
                 "description": "Generated from requests.http by backend/scripts/export_docs.py. "
                                "Interactive docs: {{base}}/docs. MQTT topics: README.md, section 'MQTT Transport'.",
                 "schema": "https://schema.getpostman.com/json/collection/v2.1.0/collection.json"},
        "variable": [{"key": k, "value": v} for k, v in variables.items()],
        "item": items,
    }


def main() -> None:
    docs = ROOT / "docs"
    docs.mkdir(exist_ok=True)
    (docs / "openapi.json").write_text(json.dumps(export_openapi(), indent=2) + "\n")
    variables, requests = parse_requests_http((ROOT / "requests.http").read_text())
    (docs / "postman_collection.json").write_text(json.dumps(to_postman(variables, requests), indent=2) + "\n")
    print(f"docs/openapi.json, docs/postman_collection.json ({len(requests)} requests)")


if __name__ == "__main__":
    main()

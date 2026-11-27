"""Validate and optionally deploy an n8n workflow JSON via the n8n Public REST API.

Reads N8N_BASE_URL and N8N_API_KEY solely from environment variables. Never prints
or persists API credentials, enforces HTTPS for remote hosts, and refuses HTTP redirects.
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

DEFAULT_WORKFLOW = Path(__file__).resolve().parent / "lead-triage-workflow.json"
MAX_RESPONSE_BYTES = 1_048_576
LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


class _NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Refuse HTTP redirects so X-N8N-API-KEY cannot be forwarded off-origin."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url,
            code,
            "Redirects are disabled to protect API key",
            headers,
            None,
        )


def validate_base_url(url: str) -> str:
    """Ensure N8N_BASE_URL is a clean http(s) origin without credentials, queries, or fragments."""
    cleaned = url.strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise ValueError("N8N_BASE_URL must be a valid http:// or https:// URL")
    if parsed.username or parsed.password or parsed.query or parsed.params or parsed.fragment:
        raise ValueError("N8N_BASE_URL must not contain credentials, queries, or fragments")
    host = (parsed.hostname or "").lower()
    if parsed.scheme == "http" and host not in LOOPBACK_HOSTS:
        raise ValueError("N8N_BASE_URL must use https:// for non-loopback hosts")
    return cleaned


def prepare_workflow_payload(workflow: dict[str, Any]) -> dict[str, Any]:
    """Validate required fields and strip immutable export keys before POST /api/v1/workflows."""
    if not isinstance(workflow, dict):
        raise ValueError("Workflow JSON must be an object")
    if not isinstance(workflow.get("name"), str) or not workflow["name"].strip():
        raise ValueError("Workflow JSON 'name' must be a non-empty string")
    if not isinstance(workflow.get("nodes"), list):
        raise ValueError("Workflow JSON 'nodes' must be a list")
    if not isinstance(workflow.get("connections"), dict):
        raise ValueError("Workflow JSON 'connections' must be an object")

    raw_settings = workflow.get("settings")
    if raw_settings is not None and not isinstance(raw_settings, dict):
        raise ValueError("Workflow JSON 'settings' must be an object")
    settings = dict(raw_settings or {})
    settings.setdefault("executionOrder", "v1")
    return {
        "name": workflow["name"],
        "nodes": workflow["nodes"],
        "connections": workflow["connections"],
        "settings": settings,
    }


def deploy_workflow(base_url: str, api_key: str, payload: dict[str, Any]) -> dict[str, Any]:
    """POST a clean workflow payload to /api/v1/workflows without following redirects."""
    endpoint = f"{validate_base_url(base_url)}/api/v1/workflows"
    req = urllib.request.Request(
        endpoint,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-N8N-API-KEY": api_key,
        },
        method="POST",
    )
    opener = urllib.request.build_opener(_NoRedirectHandler)
    with opener.open(req, timeout=15) as resp:
        raw_bytes = resp.read(MAX_RESPONSE_BYTES + 1)
        if len(raw_bytes) > MAX_RESPONSE_BYTES:
            raise ValueError("n8n API response exceeded maximum allowed size")
        decoded = json.loads(raw_bytes.decode("utf-8"))
        if not isinstance(decoded, dict):
            raise ValueError("Unexpected non-object JSON response from n8n API")
        return decoded


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Validate or deploy an n8n workflow JSON.")
    parser.add_argument("--workflow", type=Path, default=DEFAULT_WORKFLOW, help="Path to workflow JSON.")
    parser.add_argument("--deploy", action="store_true", help="Deploy to live n8n via N8N_BASE_URL and N8N_API_KEY.")
    args = parser.parse_args(argv)

    try:
        raw = json.loads(args.workflow.read_text(encoding="utf-8"))
        payload = prepare_workflow_payload(raw)
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        sys.stderr.write(f"ERROR: Invalid workflow file: {exc}\n")
        return 1

    if not args.deploy:
        print(f"[OK] Validated n8n payload '{payload['name']}' ({len(payload['nodes'])} nodes, executionOrder={payload['settings']['executionOrder']})")
        return 0

    base_url = os.environ.get("N8N_BASE_URL", "").strip()
    api_key = os.environ.get("N8N_API_KEY", "").strip()
    if not base_url or not api_key:
        sys.stderr.write("ERROR: Set N8N_BASE_URL and N8N_API_KEY environment variables before --deploy.\n")
        return 2

    try:
        created = deploy_workflow(base_url, api_key, payload)
    except (ValueError, json.JSONDecodeError) as exc:
        sys.stderr.write(f"ERROR: {exc}\n")
        return 2
    except urllib.error.HTTPError as exc:
        sys.stderr.write(f"ERROR: n8n API returned HTTP {exc.code}\n")
        return 3
    except urllib.error.URLError as exc:
        sys.stderr.write(f"ERROR: Unable to reach n8n endpoint: {exc.reason}\n")
        return 3
    except (TimeoutError, http.client.HTTPException, OSError) as exc:
        sys.stderr.write(f"ERROR: Network or transport failure: {type(exc).__name__}\n")
        return 3

    print(f"[OK] Deployed workflow id={created.get('id', 'unknown')} name={created.get('name', payload['name'])}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

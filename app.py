"""HTTP API, MCP tools, A2A tasks, and the application entry point."""

import argparse
import csv
import hmac
import io
import ipaddress
import json
import logging
import mimetypes
import os
import re
import sqlite3
import sys
import time
import uuid
from contextlib import closing
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import finance
import orchestrator


ROOT = Path(__file__).parent
WEB_ROOT = ROOT / "web"
if not WEB_ROOT.is_dir():
    _installed_web = Path(sys.prefix) / "share" / "multi-agent-finance-orchestrator" / "web"
    if _installed_web.is_dir():
        WEB_ROOT = _installed_web
DATABASE_PATH = Path(os.environ.get("DATABASE_PATH", finance.DATABASE_PATH))
MAX_REQUEST_BYTES = 1_000_000
MCP_PROTOCOL_VERSIONS = {"2025-06-18"}
AGENT_CARD = {
    "name": "Finance Operations Agent",
    "description": "Provides auditable finance reviews and MCP/A2A interfaces; its operator workspace can coordinate an LLM and configured enterprise agents.",
    "version": "1.0.0",
    "capabilities": {"streaming": False, "pushNotifications": False},
    "defaultInputModes": ["text/plain", "application/json"],
    "defaultOutputModes": ["application/json"],
    "skills": [
        {
            "id": "finance-review",
            "name": "Finance review",
            "description": "Summarize monthly spend, compare budgets, and flag items for human review.",
            "tags": ["finance", "transactions", "budget", "audit"],
        }
    ],
}


class ApiError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; "
        "img-src 'self' data:; connect-src 'self'; object-src 'none'; "
        "base-uri 'none'; frame-ancestors 'none'; form-action 'self'"
    ),
    "Cache-Control": "no-store",
}


def validate_public_origin(value):
    if not isinstance(value, str) or not value.strip() or any(c.isspace() for c in value):
        raise ValueError("PUBLIC_URL must be an http(s) origin without a path.")
    parsed = urlparse(value.strip().rstrip("/"))
    if (
        parsed.scheme not in ("http", "https")
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.path not in ("", "/")
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("PUBLIC_URL must be an http(s) origin without credentials or a path.")
    try:
        parsed.port
    except ValueError:
        raise ValueError("PUBLIC_URL contains an invalid port.") from None
    hostname = parsed.hostname
    if not re.fullmatch(r"[A-Za-z0-9.-]+|\[[0-9A-Fa-f:]+\]", hostname) and ":" not in hostname:
        raise ValueError("PUBLIC_URL contains an invalid host.")
    return f"{parsed.scheme}://{parsed.netloc}"


def validate_host_header(value):
    if not isinstance(value, str) or not value.strip() or any(c.isspace() for c in value):
        raise ValueError("Invalid Host header.")
    host = value.strip()
    if any(c in host for c in "/\\@?#"):
        raise ValueError("Invalid Host header.")
    parsed = urlparse(f"http://{host}")
    if not parsed.hostname or parsed.username or parsed.password or parsed.path not in ("", "/"):
        raise ValueError("Invalid Host header.")
    try:
        parsed.port
    except ValueError:
        raise ValueError("Invalid Host header.") from None
    return host


def parse_content_length(values):
    if not values:
        return 0
    if len(values) != 1 or not re.fullmatch(r"0|[1-9][0-9]*", values[0].strip()):
        raise ValueError("Invalid Content-Length.")
    return int(values[0].strip())


def is_loopback_host(host):
    if host in ("localhost",):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _normalised_headers(headers):
    return {str(k).lower(): str(v) for k, v in (headers or {}).items()}


def _authorised(headers, api_token):
    if not api_token:
        return True
    supplied = _normalised_headers(headers).get("authorization", "")
    return hmac.compare_digest(supplied, f"Bearer {api_token}")


def json_response(status, body):
    return status, body, {"content-type": "application/json; charset=utf-8"}


def _is_formula_cell(value):
    return value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@"))


def _export_csv_cell(value):
    if not isinstance(value, str):
        return value
    if value.startswith("'"):
        return "'" + value
    return "'" + value if _is_formula_cell(value) else value


def _import_csv_cell(value):
    if not isinstance(value, str):
        return value
    if value.startswith("''"):
        return value[1:]
    if value.startswith("'") and _is_formula_cell(value[1:]):
        return value[1:]
    return value


def mcp_response(request_id, result=None, error=None):
    response = {"jsonrpc": "2.0", "id": request_id}
    if error:
        response["error"] = error
    else:
        response["result"] = result
    return response


def mcp_request(request, database_path=DATABASE_PATH):
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return mcp_response(request.get("id") if isinstance(request, dict) else None,
                            error={"code": -32600, "message": "Invalid Request"})
    method = request.get("method")
    request_id = request.get("id")
    if not isinstance(method, str):
        return mcp_response(request_id, error={"code": -32600, "message": "Invalid Request"})
    if method.startswith("notifications/"):
        return None
    if "id" not in request:
        return mcp_response(None, error={"code": -32600, "message": "Request id is required."})

    if method == "initialize":
        parameters = request.get("params", {})
        requested_version = parameters.get("protocolVersion") if isinstance(parameters, dict) else None
        protocol_version = (
            requested_version
            if isinstance(requested_version, str) and requested_version in MCP_PROTOCOL_VERSIONS
            else "2025-06-18"
        )
        return mcp_response(
            request_id,
            {
                "protocolVersion": protocol_version,
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "finance-operations", "version": "1.0.0"},
            },
        )
    if method == "ping":
        return mcp_response(request_id, {})
    if method == "tools/list":
        return mcp_response(
            request_id,
            {
                "tools": [
                    {
                        "name": "get_cashflow_summary",
                        "description": "Get current account balance and this month's posted income and expenses.",
                        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                        "annotations": {"readOnlyHint": True},
                    },
                    {
                        "name": "list_transactions",
                        "description": "Read recent finance transactions.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                                "offset": {"type": "integer", "minimum": 0},
                                "category": {"type": "string"},
                                "status": {"type": "string", "enum": ["posted", "pending"]},
                                "kind": {"type": "string", "enum": ["expense", "income"]},
                                "search": {"type": "string", "maxLength": 120},
                            },
                            "additionalProperties": False,
                        },
                        "annotations": {"readOnlyHint": True},
                    },
                    {
                        "name": "run_finance_review",
                        "description": "Run the finance analysis workflow and save its audit trail.",
                        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                        "annotations": {"readOnlyHint": False},
                    },
                    {
                        "name": "record_transaction",
                        "description": "Add an income or expense transaction to the finance ledger.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "merchant": {"type": "string"},
                                "category": {"type": "string"},
                                "amount": {"type": "number", "exclusiveMinimum": 0},
                                "kind": {"type": "string", "enum": ["expense", "income"]},
                                "status": {"type": "string", "enum": ["posted", "pending"]},
                                "date": {"type": "string", "format": "date"},
                                "description": {"type": "string"},
                            },
                            "required": ["merchant", "category", "amount"],
                            "additionalProperties": False,
                        },
                        "annotations": {"readOnlyHint": False},
                    },
                ]
            },
        )
    if method != "tools/call":
        return mcp_response(
            request_id, error={"code": -32601, "message": f"Method not found: {method}"}
        )

    parameters = request.get("params")
    if not isinstance(parameters, dict):
        return mcp_response(request_id, error={"code": -32602, "message": "params must be an object."})
    name = parameters.get("name")
    arguments = parameters.get("arguments", {})
    if not isinstance(arguments, dict):
        return mcp_response(request_id, error={"code": -32602, "message": "arguments must be an object."})
    try:
        if name == "get_cashflow_summary":
            if arguments:
                raise ValueError("get_cashflow_summary takes no arguments.")
            result = finance.get_overview(database_path)
        elif name == "list_transactions":
            if set(arguments) - {"limit", "offset", "category", "status", "kind", "search"}:
                raise ValueError("list_transactions received an unsupported field.")
            limit = arguments.get("limit", 10)
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
                raise ValueError("limit must be an integer from 1 to 50.")
            result = finance.search_transactions(
                limit=limit,
                offset=arguments.get("offset", 0),
                category=arguments.get("category"),
                status=arguments.get("status"),
                kind=arguments.get("kind"),
                search=arguments.get("search"),
                database_path=database_path,
            )
        elif name == "run_finance_review":
            if arguments:
                raise ValueError("run_finance_review takes no arguments.")
            result = finance.run_finance_review(database_path)["result"]
        elif name == "record_transaction":
            allowed = {"merchant", "category", "amount", "kind", "status", "date", "description"}
            if set(arguments) - allowed:
                raise ValueError("record_transaction received an unsupported field.")
            result = finance.create_transaction(arguments, database_path)
        else:
            raise ValueError(f"Unknown tool: {name}")
    except ValueError as error:
        return mcp_response(request_id, error={"code": -32602, "message": str(error)})
    except sqlite3.Error:
        logging.exception("MCP finance tool failed to access the database")
        return mcp_response(
            request_id,
            error={"code": -32603, "message": "The finance database could not complete the tool call."},
        )
    except Exception:
        logging.exception("Unexpected MCP finance tool failure")
        return mcp_response(
            request_id,
            error={"code": -32603, "message": "The finance tool could not complete the request."},
        )

    return mcp_response(
        request_id,
        {
            "content": [{"type": "text", "text": json.dumps(result, indent=2)}],
            "structuredContent": result,
            "isError": False,
        },
    )


def a2a_request(request, database_path=DATABASE_PATH):
    if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
        return mcp_response(
            request.get("id") if isinstance(request, dict) else None,
            error={"code": -32600, "message": "Invalid Request"},
        )
    request_id = request.get("id")
    method = request.get("method")
    parameters = request.get("params", {})
    if method == "message/send":
        message = parameters.get("message", {}) if isinstance(parameters, dict) else {}
        parts = message.get("parts", []) if isinstance(message, dict) else []
        text = " ".join(
            part.get("text", "")
            for part in parts
            if isinstance(part, dict) and part.get("type") == "text"
        )
        if not text.strip():
            return mcp_response(
                request_id, error={"code": -32602, "message": "A non-empty text message part is required."}
            )
        workflow = finance.run_finance_review(database_path)
        task = {
            "id": workflow["id"],
            "contextId": workflow["id"],
            "status": {
                "state": "completed",
                "timestamp": workflow["completedAt"],
                "message": {
                    "role": "agent",
                    "parts": [{"type": "text", "text": "Finance review completed."}],
                },
            },
            "artifacts": [
                {
                    "artifactId": f"{workflow['id']}-report",
                    "name": "Finance review",
                    "parts": [{"type": "data", "data": workflow["result"]}],
                }
            ],
        }
        return mcp_response(request_id, task)
    if method == "tasks/get":
        task_id = parameters.get("id") if isinstance(parameters, dict) else None
        if not isinstance(task_id, str) or not task_id:
            return mcp_response(request_id, error={"code": -32602, "message": "params.id is required."})
        workflow = finance.get_workflow(task_id, database_path)
        if not workflow:
            return mcp_response(request_id, error={"code": -32001, "message": "Task not found."})
        task = {
            "id": workflow["id"],
            "contextId": workflow["id"],
            "status": {
                "state": workflow["status"],
                "timestamp": workflow["completedAt"] or workflow["startedAt"],
            },
            "artifacts": (
                [
                    {
                        "artifactId": f"{workflow['id']}-report",
                        "name": "Finance review",
                        "parts": [{"type": "data", "data": workflow["result"]}],
                    }
                ]
                if workflow["result"]
                else []
            ),
        }
        return mcp_response(request_id, task)
    return mcp_response(
        request_id, error={"code": -32601, "message": f"Method not found: {method}"}
    )


def handle_request(
    method,
    target,
    body=None,
    database_path=DATABASE_PATH,
    public_origin="http://localhost",
    request_headers=None,
    api_token=None,
):
    """Dispatch one HTTP request; kept separate so routes are easy to test."""
    parsed = urlparse(target)
    path = parsed.path
    query = parse_qs(parsed.query)
    payload = body if isinstance(body, dict) else {}
    public_paths = {
        "/api/health", "/api/health/live", "/api/health/ready",
        "/api/protocols", "/.well-known/agent-card.json",
    }
    protected = path.startswith("/api/") or path in ("/mcp", "/a2a")
    if protected and path not in public_paths and not _authorised(request_headers, api_token):
        return json_response(401, {"error": "A valid bearer token is required."})

    try:
        public_origin = validate_public_origin(public_origin)
        if path == "/api/transactions/export" and method == "GET":
            output = io.StringIO(newline="")
            writer = csv.DictWriter(
                output,
                fieldnames=["merchant", "category", "kind", "amount", "status", "date", "description"],
                lineterminator="\r\n",
            )
            writer.writeheader()
            writer.writerows(
                {
                    key: _export_csv_cell(value)
                    for key, value in transaction.items()
                }
                for transaction in finance.export_transactions(
                    database_path,
                    date_from=query.get("from", [None])[0],
                    date_to=query.get("to", [None])[0],
                )
            )
            return 200, output.getvalue().encode("utf-8-sig"), {
                "content-type": "text/csv; charset=utf-8",
                "content-disposition": 'attachment; filename="finance-transactions.csv"',
            }
        transaction_match = re.fullmatch(
            r"/api/transactions/([a-f0-9-]+)(?:/(post|events))?",
            path,
            flags=re.IGNORECASE,
        )
        if transaction_match and (transaction_match.group(2) or "").lower() == "post" and method == "POST":
            transaction_id = transaction_match.group(1)
            transaction = finance.post_pending_transaction(transaction_id, database_path)
            return json_response(200, {"transaction": transaction})
        if transaction_match and (transaction_match.group(2) or "").lower() == "events" and method == "GET":
            events = finance.list_transaction_events(transaction_match.group(1), database_path)
            return json_response(200, {"events": events})
        if transaction_match and not transaction_match.group(2) and method == "GET":
            transaction = finance.get_transaction(transaction_match.group(1), database_path)
            return json_response(200, {"transaction": transaction})
        if transaction_match and not transaction_match.group(2) and method in ("PUT", "PATCH"):
            transaction = finance.update_transaction(
                transaction_match.group(1), payload, database_path
            )
            return json_response(200, {"transaction": transaction})
        if transaction_match and not transaction_match.group(2) and method == "DELETE":
            removed = finance.delete_transaction(transaction_match.group(1), database_path)
            return json_response(200, {"deleted": True, "transaction": removed})
        if path == "/api/transactions/import" and method == "POST":
            csv_text = body.get("csv") if isinstance(body, dict) else body
            if not isinstance(csv_text, str) or not csv_text.strip():
                raise ValueError("Upload a CSV file with transaction rows.")
            try:
                reader = csv.DictReader(io.StringIO(csv_text.lstrip("\ufeff")), strict=True)
                required = {"merchant", "category", "amount"}
                fieldnames = reader.fieldnames or []
                if (
                    not fieldnames
                    or any(not isinstance(name, str) or not name.strip() for name in fieldnames)
                    or len(set(fieldnames)) != len(fieldnames)
                ):
                    raise ValueError("CSV must have unique, non-empty column names.")
                headers = set(fieldnames)
                if not required.issubset(headers):
                    raise ValueError("CSV headers must include merchant, category, and amount.")
                allowed = required | {"kind", "status", "date", "description"}
                if headers - allowed:
                    raise ValueError("CSV has unsupported columns: " + ", ".join(sorted(headers - allowed)))
                records = []
                for line_number, row in enumerate(reader, start=2):
                    if None in row:
                        raise ValueError(f"CSV row {line_number} has more fields than its header.")
                    if not any((value or "").strip() for value in row.values()):
                        continue
                    records.append(
                        {
                            key: _import_csv_cell(value.strip()) if value else value
                            for key, value in row.items()
                        }
                    )
            except csv.Error as error:
                raise ValueError(f"Could not read CSV: {error}") from None
            result = finance.import_transactions(records, database_path)
            return json_response(200 if result["duplicateImport"] else 201, result)
        if path in ("/api/health", "/api/health/live") and method == "GET":
            return json_response(200, {"status": "ok", "service": "finance-operations"})
        if path == "/api/health/ready" and method == "GET":
            finance.initialize_database(database_path)
            with closing(finance.connect(database_path)) as db:
                db.execute("SELECT 1 FROM settings WHERE id = 1").fetchone()
            return json_response(
                200, {"status": "ready", "service": "finance-operations", "database": "ok"}
            )
        if path == "/api/settings" and method == "GET":
            return json_response(200, {"settings": finance.get_settings(database_path)})
        if path == "/api/settings" and method in ("PUT", "PATCH"):
            return json_response(
                200, {"settings": finance.update_settings(payload, database_path)}
            )
        if path == "/api/agent/status" and method == "GET":
            return json_response(200, orchestrator.get_capabilities())
        if path == "/api/agent/runs" and method == "GET":
            return json_response(200, {"runs": orchestrator.list_runs(database_path)})
        if path == "/api/agent/runs" and method == "POST":
            agent_run = orchestrator.run_agent_request(
                payload.get("request"), database_path
            )
            return json_response(201, agent_run)
        agent_run_match = re.fullmatch(r"/api/agent/runs/([a-f0-9-]+)", path, flags=re.IGNORECASE)
        if agent_run_match and method == "GET":
            agent_run = orchestrator.get_run(agent_run_match.group(1), database_path)
            if not agent_run:
                raise ApiError(404, "Orchestration run not found.")
            return json_response(200, agent_run)
        if path == "/api/overview" and method == "GET":
            return json_response(200, finance.get_overview(database_path))
        if path == "/api/reports/categories" and method == "GET":
            raw_status = query.get("status", ["posted"])[0]
            return json_response(
                200,
                finance.category_summary(
                    date_from=query.get("from", [None])[0],
                    date_to=query.get("to", [None])[0],
                    kind=query.get("kind", [None])[0],
                    status=None if raw_status == "all" else raw_status,
                    database_path=database_path,
                ),
            )
        if path == "/api/transactions" and method == "GET":
            raw_limit = query.get("limit", ["50"])[0]
            try:
                limit = int(raw_limit)
            except ValueError:
                raise ValueError("limit must be an integer from 1 to 100.") from None
            raw_offset = query.get("offset", ["0"])[0]
            try:
                offset = int(raw_offset)
            except ValueError:
                raise ValueError("offset must be a non-negative integer.") from None
            return json_response(
                200,
                finance.search_transactions(
                    limit=limit,
                    offset=offset,
                    category=query.get("category", [None])[0],
                    status=query.get("status", [None])[0],
                    kind=query.get("kind", [None])[0],
                    search=query.get("search", [None])[0],
                    date_from=query.get("from", [None])[0],
                    date_to=query.get("to", [None])[0],
                    database_path=database_path,
                ),
            )
        if path == "/api/transactions" and method == "POST":
            return json_response(201, {"transaction": finance.create_transaction(payload, database_path)})
        if path == "/api/budgets" and method == "GET":
            return json_response(
                200, {"budgets": finance.list_budgets(database_path)}
            )
        if path == "/api/budgets" and method == "POST":
            unsupported = set(payload) - {
                "category", "limit", "warnPercent", "alertPercent"
            }
            if unsupported:
                raise ValueError(
                    "Budget contains unsupported fields: "
                    + ", ".join(sorted(unsupported))
                )
            thresholds = {}
            if "warnPercent" in payload:
                thresholds["warn_percent"] = payload["warnPercent"]
            if "alertPercent" in payload:
                thresholds["alert_percent"] = payload["alertPercent"]
            budget = finance.upsert_budget(
                payload.get("category"), payload.get("limit"),
                database_path, **thresholds,
            )
            return json_response(200, {"budget": budget})
        if path == "/api/budgets/alerts" and method == "GET":
            month = query.get("month", [None])[0]
            raw_evaluate = query.get("evaluate", ["true"])[0].lower()
            if raw_evaluate not in ("true", "false"):
                raise ValueError("evaluate must be true or false.")
            if raw_evaluate == "true":
                finance.evaluate_budget_alerts(month, database_path)
            return json_response(
                200,
                finance.list_budget_alerts(
                    month=month,
                    status=query.get("status", [None])[0],
                    level=query.get("level", [None])[0],
                    database_path=database_path,
                ),
            )
        if path == "/api/budgets/alerts/evaluate" and method == "POST":
            unsupported = set(payload) - {"month"}
            if unsupported:
                raise ValueError(
                    "Alert evaluation contains unsupported fields: "
                    + ", ".join(sorted(unsupported))
                )
            return json_response(
                200,
                finance.evaluate_budget_alerts(
                    payload.get("month"), database_path
                ),
            )
        alert_ack_match = re.fullmatch(
            r"/api/budgets/alerts/([a-f0-9-]+)/acknowledge",
            path,
            flags=re.IGNORECASE,
        )
        if alert_ack_match and method == "POST":
            alert = finance.acknowledge_budget_alert(
                alert_ack_match.group(1), database_path
            )
            return json_response(200, {"alert": alert})
        if path == "/api/workflows" and method == "GET":
            return json_response(200, {"workflows": finance.list_workflows(database_path)})
        if path == "/api/workflows" and method == "POST":
            return json_response(201, finance.run_finance_review(database_path))
        if path.startswith("/api/workflows/") and method == "GET":
            workflow_id = path.removeprefix("/api/workflows/")
            workflow = finance.get_workflow(workflow_id, database_path)
            if not workflow:
                raise ApiError(404, "Workflow not found.")
            return json_response(200, workflow)
        if path == "/api/protocols" and method == "GET":
            return json_response(
                200,
                {
                    "mcp": {
                        "endpoint": f"{public_origin}/mcp",
                        "tools": [
                            "get_cashflow_summary",
                            "list_transactions",
                            "run_finance_review",
                            "record_transaction",
                        ],
                    },
                    "a2a": {
                        "endpoint": f"{public_origin}/a2a",
                        "agentCard": f"{public_origin}/.well-known/agent-card.json",
                        "methods": ["message/send", "tasks/get"],
                    },
                    "orchestrator": {
                        "status": "/api/agent/status",
                        "runs": "/api/agent/runs",
                        "capabilities": ["LLM planning", "read-only MCP tools", "A2A delegation"],
                    },
                },
            )
        if path == "/.well-known/agent-card.json" and method == "GET":
            return json_response(200, {**AGENT_CARD, "url": f"{public_origin}/a2a"})
        if path == "/mcp":
            if method != "POST":
                raise ApiError(405, "MCP accepts POST requests.")
            mcp_method = body.get("method") if isinstance(body, dict) else None
            is_notification = isinstance(mcp_method, str) and mcp_method.startswith("notifications/")
            if mcp_method != "initialize" and not is_notification:
                version = (request_headers or {}).get("MCP-Protocol-Version")
                if version not in MCP_PROTOCOL_VERSIONS:
                    return json_response(
                        400,
                        {"error": "A supported MCP-Protocol-Version header is required."},
                    )
            result = mcp_request(body, database_path)
            if result is None:
                return 202, None, {}
            response = json_response(200, result)
            if mcp_method == "initialize":
                response[2]["MCP-Protocol-Version"] = result["result"]["protocolVersion"]
            else:
                response[2]["MCP-Protocol-Version"] = (request_headers or {}).get(
                    "MCP-Protocol-Version", "2025-06-18"
                )
            return response
        if path == "/a2a":
            if method != "POST":
                raise ApiError(405, "A2A accepts POST requests.")
            return json_response(200, a2a_request(body, database_path))
        if path.startswith("/api/"):
            raise ApiError(404, "API route not found.")
        if method not in ("GET", "HEAD"):
            raise ApiError(405, "Method not allowed.")
        file_name = "index.html" if path == "/" else path.lstrip("/")
        file_path = (WEB_ROOT / file_name).resolve()
        if WEB_ROOT.resolve() not in file_path.parents or not file_path.is_file():
            raise ApiError(404, "Page not found.")
        content_type = mimetypes.guess_type(file_path.name)[0] or "application/octet-stream"
        return 200, file_path.read_bytes(), {"content-type": content_type}
    except ValueError as error:
        return json_response(400, {"error": str(error)})
    except finance.TransactionNotFoundError as error:
        return json_response(404, {"error": str(error)})
    except finance.TransactionStateConflictError as error:
        return json_response(409, {"error": str(error)})
    except finance.BudgetAlertNotFoundError as error:
        return json_response(404, {"error": str(error)})
    except finance.BudgetAlertStateConflictError as error:
        return json_response(409, {"error": str(error)})
    except orchestrator.OrchestrationError as error:
        return json_response(error.status, {"error": str(error)})
    except ApiError as error:
        return json_response(error.status, {"error": str(error)})
    except sqlite3.Error:
        logging.exception("Finance database request failed")
        return json_response(500, {"error": "The finance database could not complete the request."})
    except Exception:
        logging.exception("Unexpected finance request failure")
        return json_response(500, {"error": "The finance service could not complete the request."})


class JsonLogFormatter(logging.Formatter):
    def format(self, record):
        payload = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in ("request_id", "method", "path", "status", "duration_ms"):
            if hasattr(record, field):
                payload[field] = getattr(record, field)
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload)


def configure_logging():
    handler = logging.StreamHandler()
    if os.environ.get("LOG_FORMAT", "text").lower() == "json":
        handler.setFormatter(JsonLogFormatter())
    else:
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(message)s"))
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO").upper(), handlers=[handler], force=True)


class FinanceHandler(BaseHTTPRequestHandler):
    server_version = "FinanceOperations/1.0"
    protocol_version = "HTTP/1.1"

    def _handle(self):
        started = time.monotonic()
        supplied_id = self.headers.get("X-Request-ID", "")
        self.request_id = (
            supplied_id if re.fullmatch(r"[A-Za-z0-9._-]{1,80}", supplied_id)
            else str(uuid.uuid4())
        )
        status = 500
        try:
            body = None
            if self.command in ("POST", "PUT", "PATCH"):
                if self.headers.get("Transfer-Encoding"):
                    status, response_body, headers = json_response(
                        400, {"error": "Transfer-Encoding is not supported."}
                    )
                    self._send(status, response_body, headers)
                    return
                try:
                    size = parse_content_length(self.headers.get_all("Content-Length") or [])
                except ValueError:
                    status, response_body, headers = json_response(
                        400, {"error": "Invalid Content-Length."}
                    )
                    self._send(status, response_body, headers)
                    return
                if size > MAX_REQUEST_BYTES:
                    status, response_body, headers = json_response(
                        413, {"error": "Request body exceeds 1 MB."}
                    )
                    self._send(status, response_body, headers)
                    return
                raw_body = self.rfile.read(size) if size else b"{}"
                if len(raw_body) != size:
                    status, response_body, headers = json_response(
                        400, {"error": "Request body ended before Content-Length bytes."}
                    )
                    self._send(status, response_body, headers)
                    return
                if self.headers.get_content_type() == "text/csv":
                    try:
                        body = raw_body.decode("utf-8-sig")
                    except UnicodeDecodeError:
                        status, response_body, headers = json_response(
                            400, {"error": "CSV file must use UTF-8 encoding."}
                        )
                        self._send(status, response_body, headers)
                        return
                else:
                    try:
                        body = json.loads(raw_body)
                    except (json.JSONDecodeError, UnicodeDecodeError):
                        status, response_body, headers = json_response(
                            400, {"error": "Request body must be valid JSON."}
                        )
                        self._send(status, response_body, headers)
                        return
            try:
                host = validate_host_header(self.headers.get("Host", "localhost"))
                scheme = "https" if getattr(self.server, "is_https", False) else "http"
                origin = validate_public_origin(
                    os.environ.get("PUBLIC_URL", f"{scheme}://{host}")
                )
            except ValueError as error:
                status, response_body, headers = json_response(400, {"error": str(error)})
                self._send(status, response_body, headers)
                return
            status, response_body, headers = handle_request(
                self.command,
                self.path,
                body,
                getattr(self.server, "database_path", DATABASE_PATH),
                public_origin=origin,
                request_headers={
                    "MCP-Protocol-Version": self.headers.get("MCP-Protocol-Version", ""),
                    "Authorization": self.headers.get("Authorization", ""),
                },
                api_token=getattr(self.server, "api_token", None),
            )
            self._send(status, response_body, headers)
        finally:
            logging.getLogger("finance.http").info(
                "request completed",
                extra={
                    "request_id": getattr(self, "request_id", ""),
                    "method": self.command,
                    "path": urlparse(self.path).path,
                    "status": status,
                    "duration_ms": round((time.monotonic() - started) * 1000, 2),
                },
            )

    def _send(self, status, body, headers=None):
        self.send_response(status)
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.send_header("X-Request-ID", getattr(self, "request_id", str(uuid.uuid4())))
        for name, value in (headers or {}).items():
            if name.lower() not in {key.lower() for key in SECURITY_HEADERS}:
                self.send_header(name, value)
        if isinstance(body, dict):
            body = json.dumps(body).encode("utf-8")
            if not any(name.lower() == "content-type" for name in (headers or {})):
                self.send_header("Content-Type", "application/json; charset=utf-8")
        elif isinstance(body, str):
            body = body.encode("utf-8")
        elif body is None:
            body = b""
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def do_GET(self):
        self._handle()

    def do_POST(self):
        self._handle()

    def do_PUT(self):
        self._handle()

    def do_PATCH(self):
        self._handle()

    def do_DELETE(self):
        self._handle()

    def do_HEAD(self):
        self._handle()

    def log_message(self, format_string, *args):
        logging.getLogger("finance.http").debug(format_string % args)


def _env_bool(name):
    return os.environ.get(name, "").strip().lower() in ("1", "true", "yes", "on")


def main(argv=None):
    parser = argparse.ArgumentParser(description="Run the finance operations application.")
    parser.add_argument("--host", default=os.environ.get("HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("PORT", "8000")))
    parser.add_argument("--database", default=os.environ.get("DATABASE_PATH", str(DATABASE_PATH)))
    parser.add_argument("--demo", action="store_true", help="Seed demo data if the database is empty, then run.")
    parser.add_argument("--seed-demo", action="store_true", help="Seed demo data if empty and exit.")
    args = parser.parse_args(argv)
    if not 0 <= args.port <= 65535:
        parser.error("--port must be from 0 to 65535")
    configure_logging()
    database_path = Path(args.database)
    finance.initialize_database(database_path)
    currency = os.environ.get("CURRENCY")
    if currency:
        finance.update_settings({"currency": currency}, database_path)
    if args.demo or args.seed_demo or _env_bool("DEMO_MODE"):
        result = finance.seed_demo_data(database_path)
        logging.info("Demo seed result: %s", result)
        if args.seed_demo:
            return 0
    api_token = os.environ.get("FINANCE_API_TOKEN") or None
    if not is_loopback_host(args.host) and not api_token and not _env_bool("ALLOW_INSECURE_NETWORK"):
        parser.error(
            "Refusing non-loopback bind without FINANCE_API_TOKEN. "
            "Set a token, bind to loopback, or explicitly set ALLOW_INSECURE_NETWORK=1 "
            "behind a trusted proxy."
        )
    if os.environ.get("PUBLIC_URL"):
        validate_public_origin(os.environ["PUBLIC_URL"])
    server = ThreadingHTTPServer((args.host, args.port), FinanceHandler)
    server.database_path = database_path
    server.api_token = api_token
    print(f"Finance Operations is ready at http://{args.host}:{server.server_address[1]}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Finance Operations.")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

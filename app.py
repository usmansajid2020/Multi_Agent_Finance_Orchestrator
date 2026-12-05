"""HTTP API, MCP tools, A2A tasks, and the application entry point."""

import json
import logging
import mimetypes
import os
import sqlite3
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import finance


ROOT = Path(__file__).parent
WEB_ROOT = ROOT / "web"
DATABASE_PATH = Path(os.environ.get("DATABASE_PATH", finance.DATABASE_PATH))
MAX_REQUEST_BYTES = 1_000_000
MCP_PROTOCOL_VERSIONS = {"2025-06-18"}
AGENT_CARD = {
    "name": "Finance Operations Agent",
    "description": "Coordinates finance transaction, risk, and budget analysis.",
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


def json_response(status, body):
    return status, body, {"content-type": "application/json; charset=utf-8"}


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
                    },
                    {
                        "name": "list_transactions",
                        "description": "Read recent finance transactions.",
                        "inputSchema": {
                            "type": "object",
                            "properties": {
                                "limit": {"type": "integer", "minimum": 1, "maximum": 50},
                                "category": {"type": "string"},
                            },
                            "additionalProperties": False,
                        },
                    },
                    {
                        "name": "run_finance_review",
                        "description": "Run the finance analysis workflow and save its audit trail.",
                        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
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
            if set(arguments) - {"limit", "category"}:
                raise ValueError("list_transactions accepts only limit and category.")
            limit = arguments.get("limit", 10)
            if not isinstance(limit, int) or isinstance(limit, bool) or not 1 <= limit <= 50:
                raise ValueError("limit must be an integer from 1 to 50.")
            category = arguments.get("category")
            if category is not None and not isinstance(category, str):
                raise ValueError("category must be a string.")
            result = finance.list_transactions(limit, category, database_path=database_path)
        elif name == "run_finance_review":
            if arguments:
                raise ValueError("run_finance_review takes no arguments.")
            result = finance.run_finance_review(database_path)["result"]
        else:
            raise ValueError(f"Unknown tool: {name}")
    except ValueError as error:
        return mcp_response(request_id, error={"code": -32602, "message": str(error)})
    except Exception as error:
        return mcp_response(request_id, error={"code": -32603, "message": str(error)})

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
):
    """Dispatch one HTTP request; kept separate so routes are easy to test."""
    parsed = urlparse(target)
    path = parsed.path
    query = parse_qs(parsed.query)
    payload = body if isinstance(body, dict) else {}

    try:
        if path == "/api/health" and method == "GET":
            return json_response(200, {"status": "ok", "service": "finance-operations"})
        if path == "/api/overview" and method == "GET":
            return json_response(200, finance.get_overview(database_path))
        if path == "/api/transactions" and method == "GET":
            raw_limit = query.get("limit", ["50"])[0]
            try:
                limit = int(raw_limit)
            except ValueError:
                raise ValueError("limit must be an integer from 1 to 100.") from None
            category = query.get("category", [None])[0]
            status = query.get("status", [None])[0]
            rows = finance.list_transactions(limit, category, status, database_path)
            return json_response(200, {"transactions": rows})
        if path == "/api/transactions" and method == "POST":
            return json_response(201, {"transaction": finance.create_transaction(payload, database_path)})
        if path == "/api/budgets" and method == "GET":
            with closing(finance.connect(database_path)) as db:
                rows = db.execute(
                    "SELECT category, limit_cents FROM budgets ORDER BY category"
                ).fetchall()
            budgets = [
                {"category": row["category"], "limit": finance.cents_to_money(row["limit_cents"])}
                for row in rows
            ]
            return json_response(200, {"budgets": budgets})
        if path == "/api/budgets" and method == "POST":
            budget = finance.upsert_budget(
                payload.get("category"), payload.get("limit"), database_path
            )
            return json_response(200, {"budget": budget})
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
                        ],
                    },
                    "a2a": {
                        "endpoint": f"{public_origin}/a2a",
                        "agentCard": f"{public_origin}/.well-known/agent-card.json",
                        "methods": ["message/send", "tasks/get"],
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
    except ApiError as error:
        return json_response(error.status, {"error": str(error)})
    except sqlite3.Error:
        logging.exception("Finance database request failed")
        return json_response(500, {"error": "The finance database could not complete the request."})


class FinanceHandler(BaseHTTPRequestHandler):
    server_version = "FinanceOperations/1.0"

    def _handle(self):
        body = None
        if self.command == "POST":
            try:
                size = int(self.headers.get("Content-Length", "0"))
            except ValueError:
                self._send(*json_response(400, {"error": "Invalid Content-Length."}))
                return
            if size > MAX_REQUEST_BYTES:
                self._send(*json_response(413, {"error": "Request body exceeds 1 MB."}))
                return
            try:
                body = json.loads(self.rfile.read(size) or b"{}")
            except (json.JSONDecodeError, UnicodeDecodeError):
                self._send(*json_response(400, {"error": "Request body must be valid JSON."}))
                return

        host = self.headers.get("Host", "localhost")
        scheme = "https" if getattr(self.server, "is_https", False) else "http"
        origin = os.environ.get("PUBLIC_URL", f"{scheme}://{host}").rstrip("/")
        response = handle_request(
            self.command,
            self.path,
            body,
            DATABASE_PATH,
            public_origin=origin,
            request_headers={
                "MCP-Protocol-Version": self.headers.get("MCP-Protocol-Version", "")
            },
        )
        self._send(*response)

    def _send(self, status, body, headers=None):
        self.send_response(status)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Cache-Control", "no-store")
        for name, value in (headers or {}).items():
            self.send_header(name, value)
        if isinstance(body, dict):
            body = json.dumps(body).encode("utf-8")
            if not any(name.lower() == "content-type" for name in (headers or {})):
                self.send_header("Content-Type", "application/json; charset=utf-8")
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

    def log_message(self, format_string, *args):
        print(f"{self.address_string()} - {format_string % args}")


def main():
    finance.initialize_database(DATABASE_PATH)
    host = os.environ.get("HOST", "127.0.0.1")
    port = int(os.environ.get("PORT", "8000"))
    server = ThreadingHTTPServer((host, port), FinanceHandler)
    print(f"Finance Operations is ready at http://{host}:{port}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopping Finance Operations.")
    finally:
        server.server_close()


if __name__ == "__main__":
    main()

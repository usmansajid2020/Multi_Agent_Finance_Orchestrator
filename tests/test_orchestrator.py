import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import finance
import orchestrator
from app import handle_request


class FakeLLM:
    def __init__(self, actions):
        self.actions = iter(actions)
        self.observed = []

    def plan(self, request, tools, agents, observations):
        self.observed.append((request, tools, agents, list(observations)))
        return next(self.actions)

    def synthesize(self, request, observations):
        return f"Summary based on {len(observations)} observations."


class FakeMCP:
    def __init__(self):
        self.calls = []

    def discover(self):
        return [
            {
                "name": "research.lookup",
                "description": "Look up supplier information.",
                "inputSchema": {
                    "type": "object",
                    "properties": {"supplier": {"type": "string", "maxLength": 80}},
                    "required": ["supplier"],
                    "additionalProperties": False,
                },
                "readOnly": True,
                "clientName": "research",
                "remoteName": "lookup",
            },
            {
                "name": "research.change_record",
                "description": "Change a record.",
                "inputSchema": {"type": "object", "properties": {}},
                "readOnly": False,
                "clientName": "research",
                "remoteName": "change_record",
            },
        ]

    def call(self, tool_name, arguments):
        self.calls.append((tool_name, arguments))
        return {"source": "supplier registry", "supplier": arguments["supplier"]}


class FakeA2A:
    def __init__(self):
        self.tasks = []

    def discover(self):
        return {"name": "procurement", "displayName": "Procurement Agent", "skills": []}

    def send(self, task):
        self.tasks.append(task)
        return {"state": "completed", "analysis": "Two invoices need review."}


class OrchestratorTests(unittest.TestCase):
    def setUp(self):
        self.temporary_directory = tempfile.TemporaryDirectory()
        self.database_path = Path(self.temporary_directory.name) / "finance.sqlite3"
        finance.initialize_database(self.database_path)

    def tearDown(self):
        self.temporary_directory.cleanup()

    def test_llm_plans_readonly_mcp_then_a2a_and_saves_trace(self):
        llm = FakeLLM([
            {
                "action": "mcp",
                "tool": "research.lookup",
                "arguments": {"supplier": "Acme"},
            },
            {
                "action": "a2a",
                "agent": "procurement",
                "task": "Check for duplicate supplier invoices; report findings only.",
            },
            {"action": "finish", "reason": "Evidence gathered."},
        ])
        mcp = FakeMCP()
        a2a = FakeA2A()

        run = orchestrator.run_agent_request(
            "Check supplier charges for duplicates.",
            self.database_path,
            llm=llm,
            mcp_clients={"research": mcp},
            a2a_agents={"procurement": a2a},
        )

        self.assertEqual(run["status"], "completed")
        self.assertEqual(mcp.calls, [("lookup", {"supplier": "Acme"})])
        self.assertEqual(len(a2a.tasks), 1)
        self.assertEqual([event["action"] for event in run["events"]], ["tools/call", "message/send"])
        self.assertEqual([event["status"] for event in run["events"]], ["completed", "completed"])
        self.assertNotIn("research.change_record", [tool["name"] for tool in llm.observed[0][1]])
        self.assertEqual(len(llm.observed[1][3]), 1)
        saved = orchestrator.get_run(run["id"], self.database_path)
        self.assertEqual(saved["answer"], run["answer"])
        self.assertEqual(len(saved["plan"]), 3)
        self.assertEqual(orchestrator.list_runs(self.database_path)[0]["id"], run["id"])
        status, retrieved, _ = handle_request(
            "GET", f"/api/agent/runs/{run['id']}", database_path=self.database_path
        )
        self.assertEqual(status, 200)
        self.assertEqual(retrieved["id"], run["id"])

    def test_unknown_or_mutating_mcp_action_fails_without_calling_tool(self):
        llm = FakeLLM([
            {
                "action": "mcp",
                "tool": "research.change_record",
                "arguments": {},
            },
        ])
        mcp = FakeMCP()

        with self.assertRaisesRegex(orchestrator.OrchestrationError, "unknown or non-read-only"):
            orchestrator.run_agent_request(
                "Change a supplier record.",
                self.database_path,
                llm=llm,
                mcp_clients={"research": mcp},
            )

        failed = orchestrator.list_runs(self.database_path)[0]
        self.assertEqual(failed["status"], "failed")
        self.assertEqual(mcp.calls, [])
        self.assertEqual(orchestrator.get_run(failed["id"], self.database_path)["events"][-1]["status"], "failed")

    def test_mcp_arguments_are_validated_against_discovered_schema(self):
        llm = FakeLLM([
            {
                "action": "mcp",
                "tool": "research.lookup",
                "arguments": {"supplier": "Acme", "unlisted": "value"},
            },
        ])
        mcp = FakeMCP()
        with self.assertRaisesRegex(orchestrator.OrchestrationError, "unsupported fields"):
            orchestrator.run_agent_request(
                "Look up Acme.",
                self.database_path,
                llm=llm,
                mcp_clients={"research": mcp},
            )
        self.assertEqual(mcp.calls, [])

    def test_failed_remote_tool_is_reported_in_answer_and_audit(self):
        class FailingMCP(FakeMCP):
            def call(self, tool_name, arguments):
                raise orchestrator.IntegrationError("remote error must not leak")

        llm = FakeLLM([
            {"action": "mcp", "tool": "research.lookup", "arguments": {"supplier": "Acme"}},
            {"action": "finish", "reason": "Done."},
        ])
        run = orchestrator.run_agent_request(
            "Look up Acme.",
            self.database_path,
            llm=llm,
            mcp_clients={"research": FailingMCP()},
        )
        self.assertEqual(run["status"], "completed")
        self.assertIn("research.lookup", run["answer"])
        self.assertNotIn("remote error must not leak", run["answer"])
        self.assertEqual(run["events"][0]["status"], "failed")

    def test_remote_mcp_negotiates_protocol_and_filters_mutating_tools(self):
        calls = []

        def fake_http(url, payload=None, headers=None, timeout=None):
            calls.append((payload, headers))
            method = payload["method"]
            if method == "initialize":
                result = {
                    "protocolVersion": "2025-06-18",
                    "capabilities": {"tools": {}},
                    "serverInfo": {"name": "remote", "version": "1"},
                }
                return json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result}).encode(), {
                    "Mcp-Session-Id": "session-1",
                }
            if method == "notifications/initialized":
                return b"", {}
            if method == "tools/list":
                result = {
                    "tools": [
                        {
                            "name": "read",
                            "description": "Read details.",
                            "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
                            "annotations": {"readOnlyHint": True},
                        },
                        {
                            "name": "write",
                            "description": "Write details.",
                            "inputSchema": {"type": "object", "properties": {}},
                            "annotations": {"readOnlyHint": False},
                        },
                    ]
                }
                return json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result}).encode(), {}
            result = {"structuredContent": {"value": "safe"}, "isError": False}
            return json.dumps({"jsonrpc": "2.0", "id": payload["id"], "result": result}).encode(), {}

        client = orchestrator.RemoteMCPClient("ledger", "https://mcp.example/mcp")
        with patch("orchestrator._http_request", side_effect=fake_http):
            tools = client.discover()
            result = client.call("read", {})

        self.assertEqual([tool["name"] for tool in tools], ["ledger.read"])
        self.assertEqual(result, {"value": "safe"})
        self.assertEqual(calls[2][1]["MCP-Protocol-Version"], "2025-06-18")
        self.assertEqual(calls[2][1]["Mcp-Session-Id"], "session-1")

    def test_remote_mcp_reads_paginated_tool_catalog(self):
        requests = []

        def fake_http(url, payload=None, headers=None, timeout=None):
            requests.append(payload)
            method = payload["method"]
            if method == "initialize":
                result = {"protocolVersion": "2025-06-18"}
            elif method == "notifications/initialized":
                return b"", {}
            elif (payload.get("params") or {}).get("cursor") == "page-2":
                result = {
                    "tools": [
                        {
                            "name": "second",
                            "description": "Second page tool.",
                            "inputSchema": {"type": "object", "properties": {}},
                            "annotations": {"readOnlyHint": True},
                        }
                    ]
                }
            else:
                result = {
                    "tools": [
                        {
                            "name": "first",
                            "description": "First page tool.",
                            "inputSchema": {"type": "object", "properties": {}},
                            "annotations": {"readOnlyHint": True},
                        }
                    ],
                    "nextCursor": "page-2",
                }
            return json.dumps({"jsonrpc": "2.0", "id": payload.get("id"), "result": result}).encode(), {}

        client = orchestrator.RemoteMCPClient("catalog", "https://mcp.example/mcp")
        with patch("orchestrator._http_request", side_effect=fake_http):
            tools = client.discover()

        self.assertEqual([tool["name"] for tool in tools], ["catalog.first", "catalog.second"])
        self.assertEqual(requests[3]["params"], {"cursor": "page-2"})

    def test_openai_compatible_client_sends_chat_and_json_mode(self):
        body = json.dumps(
            {"choices": [{"message": {"content": '{"action":"finish","reason":"Done."}'}}]}
        ).encode()
        client = orchestrator.OpenAICompatibleLLM(
            "https://llm.example/v1", "model-x", "test-secret"
        )
        with patch("orchestrator._http_request", return_value=(body, {})) as send:
            response = client.complete("system", {"request": "check"}, json_mode=True)

        self.assertEqual(response, '{"action":"finish","reason":"Done."}')
        endpoint, payload, headers = send.call_args.args
        self.assertEqual(endpoint, "https://llm.example/v1/chat/completions")
        self.assertEqual(payload["model"], "model-x")
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(headers["Authorization"], "Bearer test-secret")

    def test_remote_a2a_polls_working_task_until_complete(self):
        responses = [
            (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": "request",
                        "result": {"id": "task-1", "status": {"state": "working"}},
                    }
                ).encode(),
                {},
            ),
            (
                json.dumps(
                    {
                        "jsonrpc": "2.0",
                        "id": "poll-id",
                        "result": {
                            "id": "task-1",
                            "status": {"state": "completed"},
                            "artifacts": [{"name": "analysis"}],
                        },
                    }
                ).encode(),
                {},
            ),
        ]
        client = orchestrator.RemoteA2AClient(
            "procurement", "https://agents.example/card"
        )
        client.task_url = "https://agents.example/a2a"
        with (
            patch("orchestrator._http_request", side_effect=responses) as send,
            patch("orchestrator.time.sleep"),
            patch("orchestrator.uuid.uuid4", side_effect=["request", "message", "poll-id"]),
        ):
            result = client.send("Review supplier costs.")

        self.assertEqual(result["status"]["state"], "completed")
        self.assertEqual(send.call_count, 2)
        self.assertEqual(send.call_args_list[1].args[1]["method"], "tasks/get")

    def test_a2a_agent_card_cannot_redirect_tasks_to_another_origin(self):
        client = orchestrator.RemoteA2AClient(
            "vendor", "https://agents.example/.well-known/agent-card.json"
        )
        card = {
            "name": "Vendor Agent",
            "url": "https://other.example/a2a",
        }
        with patch(
            "orchestrator._http_request",
            return_value=(json.dumps(card).encode(), {}),
        ):
            with self.assertRaisesRegex(orchestrator.IntegrationError, "same origin"):
                client.discover()

    def test_remote_json_rejects_nonstandard_numeric_constants(self):
        with self.assertRaisesRegex(orchestrator.IntegrationError, "invalid JSON"):
            orchestrator._decode_json(b'{"amount":NaN}', "MCP")

    def test_insecure_remote_urls_are_rejected_but_local_model_urls_are_allowed(self):
        self.assertEqual(
            orchestrator._validated_url("http://127.0.0.1:11434/v1", "LLM"),
            "http://127.0.0.1:11434/v1",
        )
        with self.assertRaisesRegex(orchestrator.IntegrationError, "use HTTPS"):
            orchestrator._validated_url("http://mcp.example/tools", "MCP server")

    def test_status_and_routes_do_not_disclose_llm_credentials(self):
        secret = "never-return-this-key"
        with patch.dict(
            "os.environ",
            {
                "LLM_BASE_URL": "https://llm.example/v1",
                "LLM_MODEL": "test-model",
                "LLM_API_KEY": secret,
                "MCP_SERVERS": "[]",
                "A2A_AGENTS": "[]",
            },
            clear=True,
        ):
            status, details, _ = handle_request(
                "GET", "/api/agent/status", database_path=self.database_path
            )
        self.assertEqual(status, 200)
        self.assertTrue(details["llm"]["configured"])
        self.assertNotIn(secret, json.dumps(details))

        with patch.dict(
            "os.environ",
            {
                "LLM_BASE_URL": "http://llm.example/v1",
                "LLM_MODEL": "test-model",
                "LLM_API_KEY": secret,
            },
            clear=True,
        ):
            status, details, _ = handle_request(
                "GET", "/api/agent/status", database_path=self.database_path
            )
        self.assertEqual(status, 200)
        self.assertFalse(details["llm"]["configured"])
        self.assertIn("HTTPS", details["configurationErrors"][0])

    def test_run_route_reports_missing_llm_configuration(self):
        with patch.dict("os.environ", {}, clear=True):
            status, response, _ = handle_request(
                "POST",
                "/api/agent/runs",
                {"request": "Summarize current spend."},
                self.database_path,
            )
        self.assertEqual(status, 503)
        self.assertIn("LLM_BASE_URL", response["error"])
        self.assertEqual(orchestrator.list_runs(self.database_path), [])

    def test_configuration_rejects_duplicate_and_invalid_remote_names(self):
        with patch.dict(
            "os.environ",
            {"MCP_SERVERS": '[{"name":"finance","url":"https://mcp.example"}]'},
            clear=True,
        ):
            status = orchestrator.get_capabilities()
        self.assertTrue(status["configurationErrors"])
        self.assertIn("reserved", status["configurationErrors"][0])

        with patch.dict(
            "os.environ",
            {
                "MCP_SERVERS": (
                    '[{"name":"reports","url":"https://mcp.example/a"},'
                    '{"name":"reports","url":"https://mcp.example/b"}]'
                )
            },
            clear=True,
        ):
            status = orchestrator.get_capabilities()
        self.assertIn("unique", status["configurationErrors"][0])

        with patch.dict(
            "os.environ",
            {"A2A_AGENTS": '[{"name":"bad name","card_url":"https://agents.example/card"}]'},
            clear=True,
        ):
            status = orchestrator.get_capabilities()
        self.assertTrue(status["configurationErrors"])

        with patch.dict(
            "os.environ",
            {"MCP_SERVERS": '[{"name":"reports","url":"http://mcp.example","token_env":"TOKEN"}]'},
            clear=True,
        ):
            status = orchestrator.get_capabilities()
        self.assertIn("HTTPS", status["configurationErrors"][0])


if __name__ == "__main__":
    unittest.main()

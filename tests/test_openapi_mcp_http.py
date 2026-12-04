"""Scenarios 20, 21 and 25: MCP 2026-07-28 header validation, 2025-06-18
backward compatibility (including SSE framing), and OpenAPI contract parity."""

import http.client
import json
import unittest
import urllib.parse

from _support import HttpServerCase

from citegrep import SCHEMA_VERSION, __version__

LATEST = "2026-07-28"


def rpc(id_, method, params=None):
    msg = {"jsonrpc": "2.0", "id": id_, "method": method}
    if params is not None:
        msg["params"] = params
    return msg


def search_call(id_, query, **args):
    return rpc(id_, "tools/call", {"name": "repo_search", "arguments": dict(query=query, **args)})


class Mcp2026HeaderTest(HttpServerCase):
    """Scenario 20: Mcp-Method / Mcp-Name must agree with the body."""

    def post(self, message, **headers):
        hdrs = {"MCP-Protocol-Version": LATEST, "Accept": "application/json, text/event-stream"}
        hdrs.update(headers)
        status, resp_headers, body = self.request("POST", "/mcp", message, headers=hdrs)
        return status, (json.loads(body) if body else None)

    def test_s20_matching_headers_accepted(self):
        status, body = self.post(rpc(1, "server/discover"), **{"Mcp-Method": "server/discover"})
        self.assertEqual(status, 200)
        discover = body["result"]
        self.assertEqual(discover["resultType"], "complete")
        self.assertEqual(discover["supportedVersions"], [LATEST, "2025-11-25", "2025-06-18"])
        self.assertEqual(discover["capabilities"], {"tools": {"listChanged": False}})
        self.assertIsInstance(discover["instructions"], str)
        self.assertIs(type(discover["ttlMs"]), int)
        self.assertEqual(discover["ttlMs"], 300_000)
        self.assertEqual(discover["cacheScope"], "public")
        self.assertEqual(
            discover["_meta"]["io.modelcontextprotocol/serverInfo"],
            {"name": "citegrep", "version": __version__},
        )
        self.assertNotIn("protocolVersion", discover)

        status, body = self.post(rpc(2, "tools/list"), **{"Mcp-Method": "tools/list"})
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["resultType"], "complete")
        # ttlMs / cacheScope stay at the top level of the tools/list result.
        self.assertEqual(body["result"]["cacheScope"], "public")
        self.assertIsInstance(body["result"]["ttlMs"], int)

        status, body = self.post(
            search_call(3, "deploy_trees_sync_ff"), **{"Mcp-Method": "tools/call", "Mcp-Name": "repo_search"}
        )
        self.assertEqual(status, 200)
        self.assertEqual(body["result"]["resultType"], "complete")
        self.assertIs(body["result"]["isError"], False)
        self.assertIn("deploy_trees_sync_ff", body["result"]["content"][0]["text"])
        self.assertNotIn("ttlMs", body["result"])
        self.assertNotIn("cacheScope", body["result"])

        status, body = self.post(rpc(4, "ping"), **{"Mcp-Method": "ping"})
        self.assertEqual((status, body["result"]), (200, {"resultType": "complete"}))

    def test_s20_mismatched_method_rejected(self):
        status, body = self.post(rpc(1, "tools/list"), **{"Mcp-Method": "tools/call"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32020)
        self.assertIn("Mcp-Method", body["error"]["message"])

    def test_s20_mismatched_name_rejected(self):
        status, body = self.post(
            search_call(1, "deploy"), **{"Mcp-Method": "tools/call", "Mcp-Name": "repo_status"}
        )
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32020)
        self.assertIn("Mcp-Name", body["error"]["message"])

    def test_s20_missing_routing_headers_rejected(self):
        for message, headers in (
            (rpc(1, "tools/list"), {}),
            (search_call(2, "deploy"), {"Mcp-Method": "tools/call"}),
        ):
            with self.subTest(method=message["method"]):
                status, body = self.post(message, **headers)
                self.assertEqual(status, 400)
                self.assertEqual(body["error"]["code"], -32020)

    def test_s20_unsupported_protocol_version(self):
        status, body = self.post(rpc(1, "ping"), **{"MCP-Protocol-Version": "1999-01-01", "Mcp-Method": "ping"})
        self.assertEqual(status, 400)
        self.assertEqual(body["error"]["code"], -32600)

    def test_s20_tool_errors_set_is_error(self):
        status, body = self.post(
            search_call(1, "deploy", limit=0), **{"Mcp-Method": "tools/call", "Mcp-Name": "repo_search"}
        )
        self.assertEqual(status, 200)
        self.assertIs(body["result"]["isError"], True)
        self.assertEqual(body["result"]["resultType"], "complete")

    def test_s20_get_mcp_is_405(self):
        status, headers, _ = self.request("GET", "/mcp", headers={"Accept": "text/event-stream"})
        self.assertEqual(status, 405)
        self.assertIn("POST", headers["allow"])
        self.assertEqual(self.request("HEAD", "/mcp")[0], 200)


class Mcp2025CompatTest(HttpServerCase):
    """Scenario 21: initialize / notifications / tools over 2025-06-18."""

    def test_s21_session_style_flow(self):
        status, headers, body = self.request(
            "POST",
            "/mcp",
            rpc(1, "initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "t", "version": "0"}}),
            headers={"Accept": "application/json, text/event-stream"},
        )
        self.assertEqual(status, 200)
        result = json.loads(body)["result"]
        self.assertEqual(result["protocolVersion"], "2025-06-18")
        self.assertIn("tools", result["capabilities"])
        self.assertNotIn("resultType", result)
        self.assertNotIn("mcp-session-id", headers)

        status, headers, body = self.request(
            "POST", "/mcp", {"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers={"MCP-Protocol-Version": "2025-06-18"},
        )
        self.assertEqual(status, 202)
        self.assertEqual(body, b"")
        self.assertEqual(headers.get("content-length"), "0")

        compat = {"MCP-Protocol-Version": "2025-06-18"}
        status, _, body = self.request("POST", "/mcp", rpc(2, "tools/list"), headers=compat)
        self.assertEqual(status, 200)
        listed = json.loads(body)["result"]
        self.assertEqual(listed["tools"][0]["name"], "repo_search")
        self.assertNotIn("resultType", listed)

        status, _, body = self.request("POST", "/mcp", search_call(3, "RepoIndex.query"), headers=compat)
        result = json.loads(body)["result"]
        self.assertIs(result["isError"], False)
        self.assertNotIn("resultType", result)
        self.assertIn("RepoIndex.query", result["content"][0]["text"])

        status, _, body = self.request("POST", "/mcp", search_call(4, "()"), headers=compat)
        self.assertIs(json.loads(body)["result"]["isError"], True)

    def test_s21_no_version_header_keeps_legacy_shape(self):
        for version in (None, "2025-11-25"):
            with self.subTest(version=version):
                headers = {"MCP-Protocol-Version": version} if version else {}
                status, _, body = self.request("POST", "/mcp", rpc(1, "ping"), headers=headers)
                self.assertEqual((status, json.loads(body)["result"]), (200, {}))

    def test_s21_unknown_initialize_version_negotiates(self):
        status, _, body = self.request("POST", "/mcp", rpc(1, "initialize", {"protocolVersion": "2024-01-01"}))
        self.assertIn(json.loads(body)["result"]["protocolVersion"], ("2025-11-25", "2025-06-18"))

    def test_s21_sse_framing(self):
        status, headers, body = self.request(
            "POST", "/mcp", rpc(7, "tools/list"), headers={"Accept": "text/event-stream"}
        )
        self.assertEqual(status, 200)
        self.assertTrue(headers["content-type"].startswith("text/event-stream"))
        self.assertEqual(headers.get("x-accel-buffering"), "no")
        text = body.decode("utf-8")
        self.assertTrue(text.endswith("\n\n"))
        data_lines = [line[len("data: "):] for line in text.splitlines() if line.startswith("data: ")]
        self.assertEqual(len(data_lines), 1)
        self.assertEqual(json.loads(data_lines[0])["id"], 7)

    def test_s21_malformed_bodies(self):
        status, _, body = self.request("POST", "/mcp", "{not json", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"]["code"], -32700)
        status, _, body = self.request("POST", "/mcp", "[]", headers={"Content-Type": "application/json"})
        self.assertEqual(status, 400)
        self.assertEqual(json.loads(body)["error"]["code"], -32600)


class LegacySseTest(HttpServerCase):
    """--legacy-sse opts back into GET /mcp streams for older clients."""

    legacy_sse = True

    def test_get_mcp_streams_endpoint_event(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request("GET", "/mcp", headers={"Accept": "text/event-stream"})
            resp = conn.getresponse()
            self.assertEqual(resp.status, 200)
            self.assertEqual(resp.getheader("X-Accel-Buffering"), "no")
            self.assertEqual(resp.fp.readline(), b"event: endpoint\n")
            self.assertEqual(resp.fp.readline(), b"data: /mcp\n")
        finally:
            conn.close()


# A small validator for the OpenAPI 3.0.3 subset this server uses.
def validate(instance, schema, components, path="$"):
    if "$ref" in schema:
        name = schema["$ref"].rsplit("/", 1)[-1]
        return validate(instance, components[name], components, path)
    if instance is None:
        assert schema.get("nullable"), "%s is null but not nullable" % path
        return
    kind = schema.get("type")
    checks = {
        "object": lambda v: isinstance(v, dict),
        "array": lambda v: isinstance(v, list),
        "string": lambda v: isinstance(v, str),
        "integer": lambda v: isinstance(v, int) and not isinstance(v, bool),
        "number": lambda v: isinstance(v, (int, float)) and not isinstance(v, bool),
        "boolean": lambda v: isinstance(v, bool),
    }
    if kind:
        assert checks[kind](instance), "%s: expected %s, got %r" % (path, kind, instance)
    if "enum" in schema:
        assert instance in schema["enum"], "%s: %r not in enum" % (path, instance)
    if kind == "object":
        for key in schema.get("required", []):
            assert key in instance, "%s: missing %s" % (path, key)
        props = schema.get("properties", {})
        for key, value in instance.items():
            if key in props:
                validate(value, props[key], components, "%s.%s" % (path, key))
            elif props:
                raise AssertionError("%s: undocumented field %s" % (path, key))
    if kind == "array":
        for i, item in enumerate(instance):
            validate(item, schema.get("items", {}), components, "%s[%d]" % (path, i))


class OpenApiContractTest(HttpServerCase):
    """Scenario 25: the published OpenAPI document matches the responses."""

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        conn = http.client.HTTPConnection("127.0.0.1", cls.port, timeout=10)
        conn.request("GET", "/openapi.json")
        resp = conn.getresponse()
        cls.raw_spec = resp.read().decode("utf-8")
        cls.spec_status = resp.status
        conn.close()
        cls.spec = json.loads(cls.raw_spec)

    def test_s25_document_basics(self):
        self.assertEqual(self.spec_status, 200)
        self.assertEqual(self.spec["openapi"], "3.0.3")
        self.assertNotIn("chars/" + "4", self.raw_spec)
        self.assertIn("chars/3", self.raw_spec)
        ops = self.spec["paths"]["/repo_search"]
        self.assertEqual(ops["post"]["operationId"], "repo_search")
        # GET /repo_search is served but not documented, so tool-server
        # clients such as Open WebUI register exactly one search tool.
        self.assertEqual(set(ops), {"post"})
        operation_ids = [
            op["operationId"] for path in self.spec["paths"].values() for op in path.values()
        ]
        self.assertEqual(sorted(operation_ids), ["repo_search", "repo_status"])
        self.assertTrue(self.spec["servers"][0]["url"].startswith("http://127.0.0.1:"))

    def test_s25_no_openapi31_type_arrays(self):
        def walk(node, path="$"):
            if isinstance(node, dict):
                if "type" in node:
                    self.assertIsInstance(node["type"], str, path)
                for key, value in node.items():
                    walk(value, "%s.%s" % (path, key))
            elif isinstance(node, list):
                for i, value in enumerate(node):
                    walk(value, "%s[%d]" % (path, i))

        walk(self.spec)

    def response_schema(self):
        return self.spec["paths"]["/repo_search"]["post"]["responses"]["200"]["content"]["application/json"]["schema"]

    def test_s25_post_matches_schema(self):
        status, _, body = self.request(
            "POST", "/repo_search", {"query": "deploy", "limit": 5, "max_snippet_tokens": 40}
        )
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertTrue(payload["results"])
        validate(payload, self.response_schema(), self.spec["components"]["schemas"])

    def test_s25_undocumented_get_still_matches_post_schema(self):
        qs = urllib.parse.urlencode({"query": "RepoIndex.query", "extension": "py", "limit": "3"})
        status, _, body = self.request("GET", "/repo_search?" + qs)
        self.assertEqual(status, 200)
        payload = json.loads(body)
        self.assertEqual(payload["results"][0]["symbol"], "RepoIndex.query")
        validate(payload, self.response_schema(), self.spec["components"]["schemas"])

    def test_s25_documented_parameters_are_accepted(self):
        body_schema = self.spec["paths"]["/repo_search"]["post"]["requestBody"]["content"]["application/json"]["schema"]
        documented = set(body_schema["properties"])
        self.assertEqual(documented, {"query", "repo", "extension", "path_glob", "limit", "max_snippet_tokens"})
        self.assertEqual(body_schema["required"], ["query"])
        params = {"query": "deploy", "repo": "fixture-repo", "extension": "py",
                  "path_glob": "modules/*", "limit": 3, "max_snippet_tokens": 40}
        self.assertEqual(set(params), documented)
        status, _, raw = self.request("POST", "/repo_search", params)
        self.assertEqual(status, 200, raw)
        self.assertTrue(json.loads(raw)["results"])
        # The undocumented GET form accepts the same parameter names.
        status, _, raw = self.request("GET", "/repo_search?" + urllib.parse.urlencode(params))
        self.assertEqual(status, 200, raw)

    def test_s25_errors_match_schema(self):
        for body in ({"query": "x", "limit": 0}, {"limit": 3}, {"query": "()"}):
            with self.subTest(body=body):
                status, _, raw = self.request("POST", "/repo_search", body)
                self.assertEqual(status, 400)
                validate(json.loads(raw), self.spec["components"]["schemas"]["Error"], self.spec["components"]["schemas"])

    def test_s25_open_webui_style_duplicate_params(self):
        # Body wins over the query string when both are present.
        status, _, raw = self.request("POST", "/repo_search?query=nothing_matches_this&limit=1",
                                      {"query": "deploy_trees_sync_ff", "limit": 2})
        payload = json.loads(raw)
        self.assertEqual((status, payload["limit"]), (200, 2))
        self.assertEqual(payload["results"][0]["symbol"], "deploy_trees_sync_ff")

    def test_s25_status_endpoint(self):
        status, _, raw = self.request("GET", "/")
        payload = json.loads(raw)
        self.assertEqual(status, 200)
        self.assertEqual(payload["schema_version"], SCHEMA_VERSION)
        self.assertGreater(payload["chunk_count"], 0)
        self.assertEqual({r["name"] for r in payload["repos"]}, {"fixture-repo", "other-repo"})
        self.assertEqual(payload["estimator"], "chars/3")


if __name__ == "__main__":
    unittest.main()

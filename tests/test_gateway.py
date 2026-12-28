"""Offline acceptance tests for relay.gateway.

These tests use only synthetic fixtures.  No network, subprocess, browser or
credential is touched.
"""

from __future__ import annotations

import copy
import json
import unittest

from relay.gateway import Blocked, check_text, finish, prepare, redact_log


USAGE = {"input_tokens": 12, "output_tokens": 8, "total_tokens": 20}


def base_request() -> dict:
    return {
        "model": "gpt-5.1-codex-max",
        "instructions": "You are a coding assistant. Follow the user request.",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [
                    {"type": "input_text", "text": "Inspect the fixture file."}
                ],
            }
        ],
        "tools": [
            {
                "type": "function",
                "name": "read_file",
                "description": "Read a file from the workspace.",
                "parameters": {
                    "type": "object",
                    "properties": {"path": {"type": "string"}},
                    "required": ["path"],
                },
                "strict": False,
            }
        ],
        "tool_choice": "auto",
        "parallel_tool_calls": True,
        "reasoning": {"effort": "medium", "summary": "auto"},
        "store": False,
        "stream": True,
        "include": ["reasoning.encrypted_content"],
        "prompt_cache_key": "demo",
        "text": {"verbosity": "medium"},
    }


def request_bytes(request: dict | None = None) -> bytes:
    return json.dumps(request if request is not None else base_request()).encode(
        "utf-8"
    )


def response_object(status: str = "completed") -> dict:
    return {
        "id": "resp_synthetic_001",
        "object": "response",
        "status": status,
        "model": "gpt-5.1-codex-max",
        "output": [
            {
                "type": "message",
                "id": "msg_synthetic_001",
                "status": "completed",
                "role": "assistant",
                "content": [
                    {"type": "output_text", "text": "Done.", "annotations": []}
                ],
            }
        ],
        "usage": dict(USAGE),
    }


def sse_bytes(events: list[dict], extra_lines: str = "") -> bytes:
    chunks = []
    for event in events:
        chunks.append("event: %s\n" % event.get("type", ""))
        chunks.append("data: %s\n\n" % json.dumps(event, ensure_ascii=False))
    chunks.append(extra_lines)
    return "".join(chunks).encode("utf-8")


class BlockedContractTests(unittest.TestCase):
    def test_blocked_is_exception_with_code_only(self):
        err = Blocked("sensitive_content")
        self.assertIsInstance(err, Exception)
        self.assertEqual(err.code, "sensitive_content")
        self.assertEqual(err.args, ("sensitive_content",))
        self.assertEqual(str(err), "sensitive_content")

    def test_blocked_never_echoes_secret(self):
        secret = "synthetic@example.invalid"
        with self.assertRaises(Blocked) as ctx:
            check_text(secret)
        self.assertNotIn(secret, str(ctx.exception))
        self.assertRegex(ctx.exception.code, r"^[a-z][a-z0-9_]{0,63}$")


class CheckTextTests(unittest.TestCase):
    def test_ordinary_engineering_text_is_allowed(self):
        text = (
            "Exit code 7 at src/worker.py:42. Token count is 128.\n"
            "Retry after 30s; see build output for details.\n"
        )
        self.assertIsNone(check_text(text))

    def test_blocks_private_key_markers(self):
        for kind in ("PRIVATE KEY", "RSA PRIVATE KEY", "OPENSSH PRIVATE KEY", "PGP PRIVATE KEY BLOCK"):
            marker = f"-----BEGIN {kind}-----"
            with self.subTest(marker=marker):
                with self.assertRaises(Blocked):
                    check_text("prefix\n" + marker + "\nabc\n")

    def test_blocks_credential_assignments(self):
        for text in (
            "password: synthetic-value",
            'api_key="synthetic-key"',
            "API_KEY=synthetic",
            "access_token = abcdef",
            "client_secret: synthetic",
            "x-api-key: synthetic",
        ):
            with self.subTest(text=text):
                with self.assertRaises(Blocked):
                    check_text(text)

    def test_blocks_auth_headers_cookies_and_bearer_tokens(self):
        for text in (
            "Authorization: Bearer SYNTHETIC",
            "proxy-authorization: Basic c3ludGhldGlj",
            "Cookie: session=synthetic",
            "set-cookie: sid=synthetic",
            "Bearer synthetic-token-value",
        ):
            with self.subTest(text=text):
                with self.assertRaises(Blocked):
                    check_text(text)

    def test_blocks_url_credentials_and_signed_urls(self):
        for text in (
            "postgres://demo:synthetic@db.example.invalid/app",
            "https://example.invalid/file?X-Amz-Signature=deadbeef",
            "https://example.invalid/file?token=fake",
            "https://example.invalid/file?sig=fake",
        ):
            with self.subTest(text=text):
                with self.assertRaises(Blocked):
                    check_text(text)

    def test_blocks_common_token_shapes(self):
        for text in (
            ".".join(("eyJ" + "a" * 18, "eyJ" + "b" * 18, "c" * 16)),
            "AKIA" + "A" * 16,
            "ghp_" + "A" * 30,
            "sk-ant-" + "a" * 24,
            "xoxb-" + "a" * 20,
        ):
            with self.subTest(text=text):
                with self.assertRaises(Blocked):
                    check_text(text)

    def test_blocks_email_and_phone_and_national_ids(self):
        for text in (
            "contact synthetic@example.invalid",
            "call 13800138000",
            "+86 13800138000",
            "+1 415 555 0100",
            "身份证 11010519491231002X",
            "SSN 123-45-6789",
        ):
            with self.subTest(text=text):
                with self.assertRaises(Blocked):
                    check_text(text)

    def test_blocks_control_characters(self):
        with self.assertRaises(Blocked):
            check_text("safe prefix\x00suffix")

    def test_blocks_nfkc_and_zero_width_obfuscation(self):
        with self.assertRaises(Blocked):
            check_text("ｐａｓｓｗｏｒｄ：synthetic")
        with self.assertRaises(Blocked):
            check_text("pass\u200bword: synthetic")

    def test_non_string_is_blocked_not_crashing(self):
        with self.assertRaises(Blocked):
            check_text(None)  # type: ignore[arg-type]
        with self.assertRaises(Blocked):
            check_text(123)  # type: ignore[arg-type]


class RedactLogTests(unittest.TestCase):
    def test_clean_log_is_unchanged(self):
        text = "exit=7\n  at src/worker.py:42\nretry in 30s\n"
        self.assertEqual(redact_log(text), text)

    def test_redacts_whole_sensitive_line_and_keeps_other_lines(self):
        text = (
            "exit=7 before\n"
            "Authorization: Bearer SYNTHETIC\n"
            "  at src/worker.py:42\n"
            "contact synthetic@example.invalid\n"
            "retry in 30s\n"
        )
        self.assertEqual(
            redact_log(text),
            "exit=7 before\n[REDACTED]\n  at src/worker.py:42\n"
            "[REDACTED]\nretry in 30s\n",
        )

    def test_redacts_cookie_and_url_values(self):
        text = "cookie: session=synthetic\nurl=https://x.invalid/?token=fake\n"
        self.assertEqual(redact_log(text), "[REDACTED]\n[REDACTED]\n")

    def test_preserves_crlf_line_endings(self):
        text = "ok\r\npassword: synthetic\r\nnext\r\n"
        self.assertEqual(redact_log(text), "ok\r\n[REDACTED]\r\nnext\r\n")

    def test_keeps_clean_log_byte_for_byte(self):
        text = "  indented diagnostic line\nurl https://example.invalid/a?b=1\n"
        self.assertEqual(redact_log(text), text)

    def test_private_key_or_control_text_blocks_whole_log(self):
        with self.assertRaises(Blocked):
            kind = "RSA PRIVATE KEY"
            redact_log(f"line1\n-----BEGIN {kind}-----\nabc\n")
        with self.assertRaises(Blocked):
            redact_log("line1\n-----BEGIN RSA PRIVATE\n")
        with self.assertRaises(Blocked):
            redact_log("before\x00after\n")

    def test_incomplete_credential_fragment_blocks(self):
        with self.assertRaises(Blocked):
            redact_log("ok\nAuthorization:\nnext\n")
        with self.assertRaises(Blocked):
            redact_log("ok\npassword=\nnext\n")

    def test_redaction_is_idempotent(self):
        once = redact_log("Authorization: Bearer SYNTHETIC\nnext\n")
        self.assertEqual(redact_log(once), once)

    def test_empty_log(self):
        self.assertEqual(redact_log(""), "")


def grouped_request() -> dict:
    doc = base_request()
    doc.pop("tools")
    doc["reasoning"] = {"effort": "low", "context": "all_turns"}
    doc["input"][:0] = [
        {"type": "additional_tools", "role": "developer",
         "id": "at_00000000-2222-7777-bbbb-000000000000", "tools": [
             {"type": "namespace", "name": "functions", "description": "",
              "tools": [{"type": "custom", "name": "exec", "format": {"type": "text"}},
                        {"type": "function", "name": "wait", "parameters": {}}]},
             {"type": "namespace", "name": "clock", "description": "",
              "tools": [{"type": "function", "name": "sleep", "parameters": {}}]}]},
        {"type": "message", "role": "developer",
         "content": [{"type": "input_text", "text": doc.pop("instructions")}]},
    ]
    return doc


class GroupedRequestTests(unittest.TestCase):
    def test_client_tools_roundtrip(self):
        doc = grouped_request()
        body = request_bytes(doc)
        self.assertEqual(prepare(body), body)
        doc["input"].append({"type": "custom_tool_call", "name": "exec",
                             "namespace": "functions", "call_id": "test_1", "input": "text(42)"})
        with self.assertRaisesRegex(Blocked, "missing_output"):
            prepare(request_bytes(doc))
        doc["input"].append({"type": "custom_tool_call_output", "call_id": "test_1",
                             "output": [{"type": "input_text", "text": "42"}]})
        body = request_bytes(doc)
        self.assertEqual(prepare(body), body)

    def test_requires_developer_instructions_and_user(self):
        for role in ("user", "assistant", "system"):
            doc = grouped_request()
            doc["input"][1]["role"] = role
            with self.assertRaises(Blocked):
                prepare(request_bytes(doc))
        doc = grouped_request()
        doc["input"][1]["content"][0]["text"] = " "
        with self.assertRaises(Blocked):
            prepare(request_bytes(doc))
        doc = grouped_request()
        doc["input"][-1]["role"] = "developer"
        with self.assertRaises(Blocked):
            prepare(request_bytes(doc))

    def test_invalid_groups_and_conflicting_formats(self):
        for change in (
            lambda d, h, g, t: h.update(role="user"),
            lambda d, h, g, t: h.update(id="wrong"),
            lambda d, h, g, t: h["tools"].append(g),
            lambda d, h, g, t: g.update(name="collaboration"),
            lambda d, h, g, t: g.update(tools=[]),
            lambda d, h, g, t: g["tools"].append(t),
            lambda d, h, g, t: t.update(name="spawn_agent"),
            lambda d, h, g, t: t.update(type="web_search"),
            lambda d, h, g, t: t.update(type="namespace"),
            lambda d, h, g, t: t.update(description="private@example.com"),
            lambda d, h, g, t: d.update(tools=[]),
            lambda d, h, g, t: d.update(instructions="mixed"),
            lambda d, h, g, t: d["input"].append(h),
            lambda d, h, g, t: d["reasoning"].update(context="unknown"),
        ):
            doc = grouped_request()
            header = doc["input"][0]
            group = header["tools"][0]
            change(doc, header, group, group["tools"][0])
            with self.subTest(line=change.__code__.co_firstlineno), self.assertRaises(Blocked):
                prepare(request_bytes(doc))


class PrepareTests(unittest.TestCase):
    def test_accepts_realistic_request_and_returns_original_bytes(self):
        body = request_bytes()
        self.assertEqual(prepare(body), body)

    def test_accepts_string_message_content(self):
        request = base_request()
        request["input"] = [
            {"type": "message", "role": "user", "content": "plain text prompt"}
        ]
        body = request_bytes(request)
        self.assertEqual(prepare(body), body)

    def test_accepts_full_history_with_function_and_custom_tool_roundtrip(self):
        request = base_request()
        request["input"] = [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Inspect and patch."}],
            },
            {
                "type": "reasoning",
                "id": "rs_1",
                "summary": [{"type": "summary_text", "text": "Need to inspect."}],
                "encrypted_content": "c3ludGhldGljLW9wYXF1ZS1ibG9i",
            },
            {
                "type": "function_call",
                "name": "read_file",
                "arguments": '{"path": "/tmp/synthetic.txt"}',
                "call_id": "call_synthetic_1",
            },
            {
                "type": "function_call_output",
                "call_id": "call_synthetic_1",
                "output": "fixture contents\n",
            },
            {
                "type": "custom_tool_call",
                "call_id": "call_synthetic_2",
                "name": "apply_patch",
                "input": "*** Begin Patch\n*** End Patch\n",
            },
            {
                "type": "custom_tool_call_output",
                "call_id": "call_synthetic_2",
                "output": "done",
            },
            {
                "type": "message",
                "role": "assistant",
                "content": [{"type": "output_text", "text": "All set."}],
                "phase": "final_answer",
            },
        ]
        body = request_bytes(request)
        self.assertEqual(prepare(body), body)

    def test_accepts_web_search_history_item(self):
        request = base_request()
        request["input"].append(
            {"type": "web_search_call", "id": "ws_1", "status": "completed"}
        )
        self.assertEqual(prepare(request_bytes(request)), request_bytes(request))

    def test_accepts_encrypted_reasoning_with_include(self):
        request = base_request()
        request["input"] = [
            {"type": "message", "role": "user", "content": "go"},
            {
                "type": "reasoning",
                "summary": [],
                "encrypted_content": "b3BhcXVl",
            },
        ]
        body = request_bytes(request)
        self.assertEqual(prepare(body), body)

    def test_requires_non_empty_instructions(self):
        for value in ("missing", "", "   \n\t"):
            request = base_request()
            if value == "missing":
                del request["instructions"]
            else:
                request["instructions"] = value
            with self.subTest(value=value):
                with self.assertRaises(Blocked):
                    prepare(request_bytes(request))

    def test_requires_stream_true_and_store_false(self):
        request = base_request()
        request["stream"] = False
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))
        request = base_request()
        del request["stream"]
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

        request = base_request()
        request["store"] = True
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

    def test_rejects_unknown_top_level_field(self):
        request = base_request()
        request["admin_override"] = True
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

    def test_rejects_previous_response_id(self):
        request = base_request()
        request["previous_response_id"] = "resp_previous"
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

    def test_rejects_unknown_item_type_and_empty_input(self):
        request = base_request()
        request["input"].append({"type": "mystery_item"})
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

        request = base_request()
        request["input"] = []
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

        request = base_request()
        del request["input"]
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

    def test_rejects_unknown_message_field(self):
        request = base_request()
        request["input"][0]["metadata"] = {"x": "y"}
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

    def test_rejects_attachment_content(self):
        request = base_request()
        request["input"][0]["content"].append(
            {"type": "input_image", "image_url": "https://example.invalid/i.png"}
        )
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

    def test_rejects_duplicate_json_keys(self):
        body = b'{"model":"m","instructions":"i","input":[{"type":"message","role":"user","content":"x"}],"stream":true,"stream":false}'
        with self.assertRaises(Blocked):
            prepare(body)

    def test_rejects_invalid_json_and_non_object(self):
        for body in (b"{", b"[]", b"null", b'"x"', b"", b"\xff"):
            with self.subTest(body=body):
                with self.assertRaises(Blocked):
                    prepare(body)

    def test_rejects_nan_constant(self):
        body = (
            b'{"model":"m","instructions":"i","stream":true,'
            b'"input":[{"type":"message","role":"user","content":"x"}],'
            b'"max_output_tokens":NaN}'
        )
        with self.assertRaises(Blocked):
            prepare(body)

    def test_rejects_deeply_nested_json(self):
        nested: list = []
        for _ in range(120):
            nested = [nested]
        request = base_request()
        request["input"] = nested
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

    def test_rejects_missing_function_output(self):
        request = base_request()
        request["input"] = [
            {"type": "message", "role": "user", "content": "go"},
            {
                "type": "function_call",
                "name": "read_file",
                "arguments": "{}",
                "call_id": "call_1",
            },
        ]
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

    def test_rejects_unmatched_or_duplicate_or_mistyped_outputs(self):
        request = base_request()
        request["input"] = [
            {"type": "message", "role": "user", "content": "go"},
            {
                "type": "function_call_output",
                "call_id": "call_missing",
                "output": "x",
            },
        ]
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

        request = base_request()
        request["input"] = [
            {"type": "message", "role": "user", "content": "go"},
            {
                "type": "function_call",
                "name": "read_file",
                "arguments": "{}",
                "call_id": "call_1",
            },
            {
                "type": "function_call",
                "name": "read_file",
                "arguments": "{}",
                "call_id": "call_1",
            },
        ]
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

        request = base_request()
        request["input"] = [
            {"type": "message", "role": "user", "content": "go"},
            {
                "type": "custom_tool_call",
                "name": "apply_patch",
                "input": "patch",
                "call_id": "call_1",
            },
            {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": "out",
            },
        ]
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

    def test_rejects_malformed_function_arguments(self):
        for arguments in ("not-json", "[]", "null", '"abc"', "{bad"):
            request = base_request()
            request["input"] = [
                {"type": "message", "role": "user", "content": "go"},
                {
                    "type": "function_call",
                    "name": "read_file",
                    "arguments": arguments,
                    "call_id": "call_1",
                },
                {
                    "type": "function_call_output",
                    "call_id": "call_1",
                    "output": "x",
                },
            ]
            with self.subTest(arguments=arguments):
                with self.assertRaises(Blocked):
                    prepare(request_bytes(request))

    def test_rejects_sensitive_function_arguments(self):
        request = base_request()
        request["input"] = [
            {"type": "message", "role": "user", "content": "go"},
            {
                "type": "function_call",
                "name": "write_note",
                "arguments": '{"note":"email synthetic@example.invalid"}',
                "call_id": "call_1",
            },
            {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": "ok",
            },
        ]
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

    def test_rejects_sensitive_instruction_or_message(self):
        request = base_request()
        request["instructions"] += "\npassword: synthetic"
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

        request = base_request()
        request["input"][0]["content"][0]["text"] = "mail synthetic@example.invalid"
        with self.assertRaises(Blocked):
            prepare(request_bytes(request))

    def test_rejects_unknown_tool_and_bad_tool_shape(self):
        for tool in (
            {"type": "evil_tool"},
            {"type": "function"},
            {"type": "function", "name": "x", "parameters": []},
            {"type": "custom", "name": "x", "format": {"type": "wat"}},
        ):
            request = base_request()
            request["tools"] = [tool]
            with self.subTest(tool=tool):
                with self.assertRaises(Blocked):
                    prepare(request_bytes(request))

    def test_accepts_custom_grammar_and_web_search_tools(self):
        request = base_request()
        request["tools"] = [
            {
                "type": "custom",
                "name": "apply_patch",
                "description": "Patch files.",
                "format": {
                    "type": "grammar",
                    "syntax": "lark",
                    "definition": "start: /.+/",
                },
            },
            {"type": "web_search", "external_web_access": True},
        ]
        body = request_bytes(request)
        self.assertEqual(prepare(body), body)

    def test_accepts_minimal_valid_request(self):
        request = {
            "model": "fixture",
            "instructions": "Follow the user.",
            "stream": True,
            "input": [
                {"type": "message", "role": "user", "content": "hello"}
            ],
        }
        body = request_bytes(request)
        self.assertEqual(prepare(body), body)


class FinishJsonTests(unittest.TestCase):
    def test_accepts_completed_json_response(self):
        body = json.dumps(response_object()).encode()
        self.assertEqual(finish(body, "application/json"), USAGE)

    def test_accepts_content_type_with_charset(self):
        body = json.dumps(response_object()).encode()
        self.assertEqual(
            finish(body, "Application/JSON; charset=utf-8"), USAGE
        )

    def test_result_has_exact_int_keys(self):
        result = finish(json.dumps(response_object()).encode(), "application/json")
        self.assertEqual(set(result), {"input_tokens", "output_tokens", "total_tokens"})
        self.assertTrue(all(type(v) is int for v in result.values()))

    def test_rejects_bad_status_error_or_incomplete_details(self):
        for mutator in (
            lambda r: r.update(status="failed"),
            lambda r: r.update(status="incomplete"),
            lambda r: r.update(status="queued"),
            lambda r: r.update(error={"message": "boom"}),
            lambda r: r.update(incomplete_details={"reason": "max_output_tokens"}),
            lambda r: r.pop("status"),
        ):
            response = response_object()
            mutator(response)
            with self.subTest(response=response):
                with self.assertRaises(Blocked):
                    finish(json.dumps(response).encode(), "application/json")

    def test_rejects_invalid_usage(self):
        cases = [
            None,
            {"input_tokens": 10, "output_tokens": 5},
            {"input_tokens": 10, "output_tokens": 5, "total_tokens": 16},
            {"input_tokens": -1, "output_tokens": 5, "total_tokens": 4},
            {"input_tokens": 10, "output_tokens": 5, "total_tokens": 15.0},
            {"input_tokens": "10", "output_tokens": 5, "total_tokens": 15},
            {"input_tokens": True, "output_tokens": 5, "total_tokens": 6},
            {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0},
        ]
        for usage in cases:
            response = response_object()
            if usage is None:
                response.pop("usage", None)
            else:
                response["usage"] = usage
            with self.subTest(usage=usage):
                with self.assertRaises(Blocked):
                    finish(json.dumps(response).encode(), "application/json")

    def test_allows_zero_side_with_positive_total(self):
        response = response_object()
        response["usage"] = {
            "input_tokens": 10,
            "output_tokens": 0,
            "total_tokens": 10,
        }
        self.assertEqual(
            finish(json.dumps(response).encode(), "application/json"),
            {"input_tokens": 10, "output_tokens": 0, "total_tokens": 10},
        )

    def test_rejects_sensitive_output(self):
        response = response_object()
        response["output"][0]["content"][0]["text"] = (
            "Contact synthetic@example.invalid for details."
        )
        with self.assertRaises(Blocked):
            finish(json.dumps(response).encode(), "application/json")

    def test_rejects_malformed_or_wrong_content_type(self):
        for body in (b"{", b"[]", b"null", b'{"status":"completed"}'):
            with self.subTest(body=body):
                with self.assertRaises(Blocked):
                    finish(body, "application/json")
        with self.assertRaises(Blocked):
            finish(json.dumps(response_object()).encode(), "text/plain")
        with self.assertRaises(Blocked):
            finish(json.dumps(response_object()).encode(), "")


class FinishSseTests(unittest.TestCase):
    def completed_event(self) -> dict:
        return {"type": "response.completed", "response": response_object()}

    def test_accepts_valid_stream_with_deltas(self):
        events = [
            {"type": "response.created", "response": {"status": "in_progress"}},
            {
                "type": "response.output_text.delta",
                "item_id": "msg_synthetic_001",
                "output_index": 0,
                "content_index": 0,
                "delta": "Done",
            },
            {
                "type": "response.output_text.delta",
                "item_id": "msg_synthetic_001",
                "output_index": 0,
                "content_index": 0,
                "delta": ".",
            },
            {
                "type": "response.output_text.done",
                "item_id": "msg_synthetic_001",
                "text": "Done.",
            },
            self.completed_event(),
        ]
        self.assertEqual(finish(sse_bytes(events), "text/event-stream"), USAGE)

    def test_accepts_done_sentinel_only_after_completed(self):
        body = sse_bytes([self.completed_event()], "data: [DONE]\n\n")
        self.assertEqual(finish(body, "text/event-stream"), USAGE)

    def test_rejects_stream_without_completed_event(self):
        body = sse_bytes(
            [
                {"type": "response.created", "response": {"status": "in_progress"}},
                {"type": "response.output_text.delta", "delta": "partial"},
            ]
        )
        with self.assertRaises(Blocked):
            finish(body, "text/event-stream")

    def test_rejects_done_without_completed(self):
        body = sse_bytes(
            [{"type": "response.output_text.delta", "delta": "partial"}],
            "data: [DONE]\n\n",
        )
        with self.assertRaises(Blocked):
            finish(body, "text/event-stream")

    def test_rejects_error_and_noncompleted_terminal_events(self):
        for terminal in (
            {"type": "response.failed", "response": response_object("failed")},
            {"type": "response.incomplete", "response": response_object("incomplete")},
            {"type": "error", "message": "synthetic failure"},
        ):
            with self.subTest(terminal=terminal["type"]):
                with self.assertRaises(Blocked):
                    finish(sse_bytes([terminal]), "text/event-stream")

    def test_rejects_trailing_data_after_completed(self):
        body = sse_bytes(
            [
                self.completed_event(),
                {"type": "response.output_text.delta", "delta": "late"},
            ]
        )
        with self.assertRaises(Blocked):
            finish(body, "text/event-stream")

    def test_rejects_unknown_event_type(self):
        body = sse_bytes(
            [
                {"type": "bogus.event", "x": 1},
                self.completed_event(),
            ]
        )
        with self.assertRaises(Blocked):
            finish(body, "text/event-stream")

    def test_rejects_sensitive_text_split_across_deltas(self):
        events = [
            {"type": "response.output_text.delta", "delta": "contact synthetic@exam"},
            {"type": "response.output_text.delta", "delta": "ple.invalid now"},
            self.completed_event(),
        ]
        with self.assertRaises(Blocked):
            finish(sse_bytes(events), "text/event-stream")

    def test_rejects_credential_split_across_deltas(self):
        events = [
            {"type": "response.output_text.delta", "delta": "password: "},
            {"type": "response.output_text.delta", "delta": "synthetic-value"},
            self.completed_event(),
        ]
        with self.assertRaises(Blocked):
            finish(sse_bytes(events), "text/event-stream")

    def test_rejects_invalid_usage_in_completed_event(self):
        event = self.completed_event()
        event["response"]["usage"] = {
            "input_tokens": 5,
            "output_tokens": 5,
            "total_tokens": 11,
        }
        with self.assertRaises(Blocked):
            finish(sse_bytes([event]), "text/event-stream")

    def test_rejects_completed_with_noncompleted_status(self):
        event = self.completed_event()
        event["response"]["status"] = "in_progress"
        with self.assertRaises(Blocked):
            finish(sse_bytes([event]), "text/event-stream")

    def test_accepts_crlf_comments_and_multiline_data(self):
        event = self.completed_event()
        payload = json.dumps(event)
        split = payload.index(",") + 1
        first, second = payload[:split], payload[split:]
        body = (
            ": keepalive\r\n\r\n"
            "event: response.completed\r\n"
            "data: " + first + "\r\n"
            "data: " + second + "\r\n\r\n"
        ).encode()
        self.assertEqual(finish(body, "text/event-stream"), USAGE)

    def test_rejects_malformed_sse_and_empty_response(self):
        with self.assertRaises(Blocked):
            finish(b"", "text/event-stream")
        with self.assertRaises(Blocked):
            finish(b"data: {not-json}\n\n", "text/event-stream")
        with self.assertRaises(Blocked):
            finish(b"wat: nonsense\n\n", "text/event-stream")


if __name__ == "__main__":
    unittest.main()

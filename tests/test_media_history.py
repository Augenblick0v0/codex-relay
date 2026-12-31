"""Synthetic, offline contract tests for relay.media_history.sanitized.

Every row used here is a plain JSON object with ``timestamp``, ``type`` and
``payload`` fields.  The media is a generated 1x1 PNG; no real archive,
service or network is read.
"""

import json
import unittest

from relay import media_history


TIMESTAMP = "2026-12-31T08:00:00.000Z"
CALL_ID = "call_synthetic_media_0001"
OTHER_CALL_ID = "call_synthetic_media_0002"
OTHER_RESULT_TEXT = "OTHER-RESULT-CONTENT-7f3a9c"

# A synthetic 1x1 RGB PNG (69 bytes), base64-encoded on one line.
PNG_1X1_B64 = (
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGP4z8AAAAMBAQDJ/pLvAAAAAElFTkSuQmCC"
)
IMAGE_TEXT = "data:image/png;base64," + PNG_1X1_B64


def _row(kind, payload):
    return {"timestamp": TIMESTAMP, "type": kind, "payload": payload}


def _message(text="a previous synthetic message", role="user"):
    return _row(
        "response_item",
        {
            "type": "message",
            "role": role,
            "content": [{"type": "input_text", "text": text}],
        },
    )


def _call(call_id=CALL_ID, name="exec"):
    return _row(
        "response_item",
        {
            "type": "custom_tool_call",
            "call_id": call_id,
            "name": name,
            "input": "echo synthetic",
        },
    )


def _text(text):
    return {"type": "input_text", "text": text}


def _result(parts=None, call_id=CALL_ID):
    return _row(
        "response_item",
        {
            "type": "custom_tool_call_output",
            "call_id": call_id,
            "output": [_text(IMAGE_TEXT)] if parts is None else parts,
        },
    )


def _task_complete():
    return _row("event_msg", {"type": "task_complete"})


def _archive(rows):
    return b"".join(
        json.dumps(row, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        for row in rows
    )


def _rows(payload):
    return [json.loads(line) for line in payload.splitlines()]


def _baseline():
    return [
        _row("session_meta", {"id": "synthetic-thread", "cwd": "/synthetic"}),
        _message("please capture the synthetic image"),
        _row("response_item", {"type": "reasoning", "summary": []}),
        _call(),
        _result(),
        _task_complete(),
    ]


def _strings(value):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _joined_output_text(row):
    return " ".join(part["text"] for part in row["payload"]["output"])


class SanitizedContractTests(unittest.TestCase):
    def test_returns_same_shape_jsonl_with_only_the_final_tool_output_replaced(self):
        rows = _baseline()
        payload = _archive(rows)
        out = media_history.sanitized(payload)

        self.assertIsInstance(out, bytes)
        self.assertEqual(out.count(b"\n"), payload.count(b"\n"))
        self.assertTrue(out.endswith(b"\n"))

        out_rows = _rows(out)
        self.assertEqual(len(out_rows), len(rows))
        for index, (original, changed) in enumerate(zip(rows, out_rows)):
            if index == 4:
                continue
            self.assertEqual(changed, original)

        result = out_rows[4]
        self.assertEqual(result["timestamp"], TIMESTAMP)
        self.assertEqual(result["type"], "response_item")
        self.assertEqual(result["payload"]["type"], "custom_tool_call_output")
        self.assertEqual(result["payload"]["call_id"], CALL_ID)

        output = result["payload"]["output"]
        self.assertIsInstance(output, list)
        self.assertTrue(output)
        for part in output:
            self.assertEqual(part.get("type"), "input_text")
            self.assertIsInstance(part.get("text"), str)
            self.assertTrue(part["text"].strip())

        notice = _joined_output_text(result).lower()
        self.assertTrue(
            any(
                word in notice
                for word in ("withheld", "removed", "omitted", "not sent", "not included", "safety")
            )
        )

        for value in _strings(result):
            self.assertNotIn("data:image", value.lower())
            self.assertNotIn(PNG_1X1_B64, value)
            self.assertNotIn(OTHER_RESULT_TEXT, value)

    def test_replaces_every_part_of_the_same_tool_result(self):
        parts = [
            _text("screen capture follows: " + IMAGE_TEXT),
            _text(OTHER_RESULT_TEXT),
            _text("exit 0, path /synthetic/capture.png"),
        ]
        rows = _baseline()
        rows[4] = _result(parts)
        out_rows = _rows(media_history.sanitized(_archive(rows)))
        result = out_rows[4]

        self.assertNotEqual(result["payload"]["output"], parts)
        for value in _strings(result):
            for original in parts:
                self.assertNotIn(original["text"], value)

        joined = _joined_output_text(result)
        self.assertTrue(joined.strip())
        self.assertNotIn(OTHER_RESULT_TEXT, joined)
        self.assertNotIn(PNG_1X1_B64, joined)

    def test_accepts_any_input_text_containing_the_1x1_png_base64(self):
        candidates = (
            PNG_1X1_B64,
            "prefix " + PNG_1X1_B64 + " suffix",
            IMAGE_TEXT,
            "captured:\n" + IMAGE_TEXT + "\n" + OTHER_RESULT_TEXT,
        )
        for text in candidates:
            with self.subTest(text=text[:32]):
                rows = _baseline()
                rows[4] = _result([_text(text)])
                out_rows = _rows(media_history.sanitized(_archive(rows)))
                self.assertNotIn(PNG_1X1_B64, _joined_output_text(out_rows[4]))

    def test_non_response_item_rows_between_call_and_result_do_not_break_pairing(self):
        rows = _baseline()
        rows.insert(4, _row("event_msg", {"type": "token_count", "info": None}))
        rows.insert(4, _row("turn_context", {"cwd": "/synthetic"}))

        out_rows = _rows(media_history.sanitized(_archive(rows)))
        result = next(
            row["payload"]
            for row in out_rows
            if row.get("payload", {}).get("type") == "custom_tool_call_output"
        )
        self.assertEqual(result["call_id"], CALL_ID)
        self.assertNotIn(PNG_1X1_B64, " ".join(part["text"] for part in result["output"]))


class RejectedContractTests(unittest.TestCase):
    def assertRejected(self, payload):
        with self.assertRaises(ValueError):
            media_history.sanitized(payload)

    def test_rejects_call_id_mismatch(self):
        cases = {}
        rows = _baseline()
        rows[4] = _result(call_id=OTHER_CALL_ID)
        cases["result call_id differs"] = rows
        rows = _baseline()
        rows[3] = _call(call_id=OTHER_CALL_ID)
        cases["call call_id differs"] = rows
        rows = _baseline()
        del rows[4]["payload"]["call_id"]
        cases["result call_id missing"] = rows
        rows = _baseline()
        rows[3]["payload"]["call_id"] = ""
        cases["call call_id empty"] = rows
        rows = _baseline()
        rows[4]["payload"]["call_id"] = None
        cases["result call_id null"] = rows

        for label, rows in cases.items():
            with self.subTest(label=label):
                self.assertRejected(_archive(rows))

    def test_rejects_missing_or_non_matching_tool_call(self):
        cases = {}
        rows = _baseline()
        del rows[3]
        cases["call removed"] = rows
        rows = _baseline()
        rows[3] = _message("not a tool call")
        cases["call replaced by message"] = rows
        rows = _baseline()
        rows[3] = _call(name="shell")
        cases["call name is not exec"] = rows
        rows = _baseline()
        rows.insert(4, _message("unrelated response item"))
        cases["response item between call and result"] = rows
        rows = _baseline()
        del rows[3:5]
        cases["call and result removed"] = rows
        rows = _baseline()
        rows.insert(2, _call())
        cases["duplicate call_id earlier in history"] = rows

        for label, rows in cases.items():
            with self.subTest(label=label):
                self.assertRejected(_archive(rows))

    def test_rejects_plain_text_final_result(self):
        cases = {}
        rows = _baseline()
        rows[4] = _message("the final result is ordinary text", role="assistant")
        cases["last response item is a message"] = rows
        rows = _baseline()
        rows[4]["payload"]["output"] = "plain text"
        cases["output is a string"] = rows
        rows = _baseline()
        rows[4]["payload"]["output"] = [_text("no image here")]
        cases["output text has no media"] = rows
        rows = _baseline()
        rows[4]["payload"]["output"] = []
        cases["output is empty"] = rows
        rows = _baseline()
        del rows[4]["payload"]["output"]
        cases["output is missing"] = rows
        rows = _baseline()
        rows[4]["payload"]["output"] = [{"type": "output_text", "text": IMAGE_TEXT}]
        cases["output part is not input_text"] = rows

        for label, rows in cases.items():
            with self.subTest(label=label):
                self.assertRejected(_archive(rows))

    def test_rejects_invalid_json(self):
        cases = (
            b"not json\n",
            b'{"timestamp":"x","type":"response_item","payload":\n',
            b"\xff\xfe\n",
            b"[]\n",
            b"1\n",
        )
        for payload in cases:
            with self.subTest(payload=payload[:24]):
                self.assertRejected(payload)

    def test_rejects_any_response_item_after_the_final_tool_output(self):
        cases = {}
        rows = _baseline()
        rows.insert(5, _message("late response item"))
        cases["response item before task_complete"] = rows
        rows = _baseline()
        rows.append(_message("late response item after task_complete"))
        cases["response item after task_complete"] = rows
        rows = _baseline()
        rows.append(_result())
        cases["second tool output after task_complete"] = rows
        rows = _baseline()
        rows.append(_call())
        cases["call after task_complete"] = rows

        for label, rows in cases.items():
            with self.subTest(label=label):
                self.assertRejected(_archive(rows))


if __name__ == "__main__":
    unittest.main()

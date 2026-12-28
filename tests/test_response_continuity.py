"""Exercise the production Gate with synthetic Responses data, no model or network."""
import json
import unittest
from unittest.mock import patch
from relay import gateway, transport
from tests.test_core import Fixture
from tests.test_gateway import response_object, sse_bytes, request_bytes


class ResponseContinuity(Fixture):
    def setUp(self):
        super().setUp()
        self.submit()
        key = self.db.claim()
        self.gate = transport.Gate(self.db, key, self.cfg, "fixture", self.send)
        self.sent = 0
        self.doc = response_object()
        self.request = request_bytes(dict(json.loads(request_bytes()), model=self.cfg['model']))

    def send(self, *_):
        self.sent += 1
        return 200, self.media, self.body

    def reply(self, events=None):
        if events is None:
            self.media, self.body = "application/json", json.dumps(self.doc).encode()
        else:
            self.media, self.body = "text/event-stream", sse_bytes(events)
        return self.gate.request(self.request)

    def completed(self):
        return {"type": "response.completed", "response": self.doc}

    def delivered_events(self, events=None):
        status, media, data = self.reply(events)
        self.assertEqual((status, media, self.gate.stop), (200, "text/event-stream", None))
        self.assertEqual(gateway.finish(data, media), self.doc["usage"])
        return [json.loads(line) for _,line in gateway._iter_sse(data.decode()) if line != '[DONE]']

    def interrupted_sse(self, body):
        import http.client
        from unittest.mock import MagicMock
        conn = MagicMock()
        response = conn.getresponse.return_value
        response.status = 200
        response.chunked = True
        response.getheader.side_effect = lambda key, default=None: {
            'content-type': 'text/event-stream', 'x-request-id': 'req-verified',
        }.get(key.lower(), default)
        response.read.side_effect = http.client.IncompleteRead(body)
        self.gate.send = None
        with patch('relay.endpoint.resolve_public', return_value=[]), \
             patch('relay.endpoint.PinnedHTTPSConnection', return_value=conn):
            result = self.gate.request(self.request)
        conn.request.assert_called_once()
        return result

    def test_chunk_eof_after_completed_sse_keeps_fully_verified_answer(self):
        body = sse_bytes([self.completed()], 'data: [DONE]\r\n\r\n')
        status, media, reply = self.interrupted_sse(body)
        self.assertEqual(status, 200)
        self.assertEqual(gateway.finish(reply, media), self.doc['usage'])
        self.assertTrue(self.gate.meta['missing_chunk_terminator'])

    def test_chunk_eof_without_terminal_completion_is_not_enough(self):
        status, _, _ = self.interrupted_sse(b'data: [DONE]\n\n')
        self.assertEqual(status, 400)
        self.assertIsNone(self.gate.usage)
        self.assertEqual(self.gate.stop, 'response_incomplete')

    def test_incomplete_chunk_does_not_skip_privacy_review(self):
        self.doc['output'][0]['content'][0]['text'] = 'password: PRIVATE_SENTINEL'
        status, _, data = self.interrupted_sse(sse_bytes([self.completed()], 'data: [DONE]\n\n'))
        self.assertEqual(status, 200)
        self.assertNotIn(b'PRIVATE_SENTINEL', data)
        self.assertIsNone(self.gate.stop)
        self.assertIn(b'REDACTED', data)
        self.assertTrue(self.gate.meta['missing_chunk_terminator'])

    def test_auxiliary_frames_and_two_turns(self):
        auxiliary = [{'type': 'codex.rate_limits', 'rate_limits': {'primary': {'used_percent': 4}}},
                     {'type': 'ping'}, {'type': 'keepalive'}]
        for _ in range(2):
            result = self.delivered_events(auxiliary + [self.completed()])
            self.assertEqual(result[-1], self.completed())
            self.assertFalse(any(e in result for e in auxiliary))
        self.assertEqual(self.sent, 2)
        self.assertEqual(len(self.db.ledger.requests()), 2)
        self.assertFalse(self.db.ledger.errors())

    def test_terminal_and_json_restore_tool_exactly_once(self):
        item = dict(type='function_call', id='fc_example', call_id='call_example',
                    name='exec_command', status='completed', arguments='{"cmd":"pwd"}')
        self.doc['output'] = [item]
        for events in (None, [self.completed()]):
            out = self.delivered_events(events)
            self.assertEqual([e['item'] for e in out if e['type']=='response.output_item.done'], [item])
            self.assertEqual(out[-1], self.completed())
        self.assertEqual(self.sent, 2)

    def test_standard_events_are_preserved(self):
        events = [dict(type='response.output_item.done', output_index=0, item=self.doc['output'][0]),
                  self.completed()]
        self.assertEqual(self.delivered_events(events), events)
        self.assertEqual(self.gate.usage.get('total_tokens'), self.doc['usage']['total_tokens'])

    def test_only_missing_suffix_is_recovered(self):
        first = dict(type='function_call', id='fc_1', call_id='call_1',
                     name='exec_command', status='completed', arguments='{"cmd":"pwd"}')
        self.doc['output'].insert(0,first)
        done = dict(type='response.output_item.done', output_index=0, item=first)
        events = self.delivered_events([done, self.completed()])
        self.assertEqual([e['item'] for e in events if e['type']=='response.output_item.done'],
                         self.doc['output'])
        self.assertEqual(self.sent,1)

    def test_duplicate_tool_is_not_replayed(self):
        first = dict(type='function_call', id='fc_1', call_id='call_1',
                     name='exec_command', status='completed', arguments='{"cmd":"pwd"}')
        self.doc['output'] = [first, dict(first, id='fc_2')]
        done = dict(type='response.output_item.done', output_index=0, item=first)
        self.assertEqual(self.reply([done, self.completed()])[0],400)
        self.assertEqual(self.db.ledger.errors()[0]['evidence'], 'duplicate_call')
        self.assertEqual(self.sent,1)

    def test_custom_tool_and_reasoning_are_preserved(self):
        self.doc['output'] = [
            dict(type='reasoning',id='rs_1',summary=[],encrypted_content='opaque_example'),
            dict(type='custom_tool_call',id='ctc_1',call_id='call_1',name='exec',
                 namespace='functions',input='text(2+2)',status='completed')]
        events = self.delivered_events()
        self.assertEqual([e['item'] for e in events if e['type']=='response.output_item.done'],
                         self.doc['output'])
        self.assertNotIn('opaque_example',str(self.db.ledger.requests()))

    def test_unknown_event_does_not_leak_into_diagnostics(self):
        self.assertEqual(self.reply([{'type':'PRIVATE_SENTINEL'}, self.completed()])[0],400)
        error = self.db.ledger.errors()[0]
        self.assertEqual(error['evidence'],'unsupported_response_event')
        self.assertNotIn('PRIVATE_SENTINEL',str(error))

    def test_extra_metadata_must_not_end_a_verified_stream(self):
        begin = dict(type='response.created',response={'id':self.doc['id'],'status':'in_progress'})
        meta = dict(type='server.telemetry',sequence_number=2,latency_ms=34,
                    details={'trace':'PRIVATE_SENTINEL'})
        events = self.delivered_events([begin,meta,self.completed()])
        self.assertNotIn('PRIVATE_SENTINEL',str(events))
        self.assertEqual([e['type'] for e in events],
                         ['response.created','response.output_item.done','response.completed'])
        self.assertIn('extension_filtered',self.gate.meta['response_adjustments'])
        self.assertNotIn('PRIVATE_SENTINEL',str(self.db.ledger.requests()))
        self.assertEqual(self.sent,1)

    def test_filter_requires_proof_and_no_ambiguous_output(self):
        begin = dict(type='response.created',response={'id':self.doc['id'],'status':'in_progress'})
        meta = dict(type='server.telemetry',latency_ms=34)
        for frames in (
            [meta, self.completed()],
            [dict(begin,response={'id':'different'}), meta, self.completed()],
            [begin, dict(meta,details={'item':{'type':'function_call'}}), self.completed()],
            [begin, dict(meta,details={'error':'bad'}), self.completed()],
            [begin, dict(meta,type='provider.failed'), self.completed()],
            [begin, dict(meta,details={'status':'failed'}), self.completed()],
            [begin, dict(meta,delta='text'), self.completed()],
            [begin, dict(meta,details={'password':'PRIVATE_SENTINEL'}), self.completed()],
            [begin, meta],
            [begin, meta, self.completed(), self.completed()],
        ):
            with self.subTest(frames=frames), self.assertRaises(gateway.Blocked):
                gateway.finish(sse_bytes(frames),'text/event-stream')

    def test_auxiliary_event_cannot_hide_failure(self):
        self.assertEqual(self.reply([{'type':'ping','error':{'message':'PRIVATE_SENTINEL'}},
                                     self.completed()])[0],400)
        self.assertNotIn('PRIVATE_SENTINEL',str(self.db.ledger.errors()))

    def test_unused_logprobs_not_misclassified_or_forwarded(self):
        part = self.doc['output'][0]['content'][0]
        part['logprobs'] = [{'token': 'OPTIONAL_SENTINEL', 'logprob': -1}]
        result = self.delivered_events([{'type':'response.output_text.delta','delta':'Done.',
                                         'logprobs':part['logprobs']}, self.completed()])
        self.assertNotIn('OPTIONAL_SENTINEL', str(result))
        self.assertIn('Done.', str(result))
        self.assertNotIn('OPTIONAL_SENTINEL', str(self.db.ledger.requests()))

    def test_credential_masked_on_delivery_without_replay(self):
        self.doc['output'][0]['content'][0]['text'] = 'password: PRIVATE_SENTINEL'
        reply = self.reply([{'type': 'ping'}, self.completed()])
        self.assertEqual(reply[0], 200)
        self.assertIsNone(self.gate.stop)
        self.assertEqual(self.sent, 1)
        self.assertFalse(self.db.ledger.errors())
        self.assertEqual(self.gate.meta['redactions']['response'], {'credential': 1})
        self.assertNotIn('PRIVATE_SENTINEL', str([reply, self.db.ledger.requests()]))
        self.assertEqual(self.reply()[0], 200)
        self.assertEqual(self.sent, 2)

    def test_unknown_rejection_messages_never_become_diagnostics(self):
        with patch.object(gateway,'finish',side_effect=gateway.Blocked('arbitrary_provider_text')):
            self.assertEqual(self.reply()[0], 400)
        self.assertNotIn('arbitrary_provider_text', str(self.db.ledger.errors()))

    def test_no_repair_on_failed_response_or_invalid_usage(self):
        self.doc['usage']['total_tokens'] += 1
        self.assertEqual(self.reply([{'type':'ping'}, self.completed()])[0], 400)
        self.assertEqual(self.gate.stop, 'usage_unknown')
        self.assertEqual(self.db.ledger.errors()[0]['evidence'], 'invalid_usage')
        self.assertEqual(self.sent, 1)

    def test_conflicting_or_incomplete_tools_never_recovered(self):
        self.doc['output'] = [dict(type='function_call', id='fc_example', status='completed',
                                   name='exec_command',call_id='call_example',arguments='{')]
        self.assertEqual(self.reply([self.completed()])[0],400)
        self.assertEqual(self.sent,1)

    def test_deltas_split_credentials_masked_together(self):
        events = [dict(type='response.output_text.delta', delta='synthetic@exam'),
                  dict(type='response.output_text.delta', delta='ple.invalid'), self.completed()]
        received = self.delivered_events(events)
        self.assertNotIn('synthetic@exam', str(received))
        self.assertNotIn('ple.invalid', str(received))
        self.assertEqual(self.gate.meta['redactions']['response'], {'pii_email': 1})
        self.assertEqual(self.sent, 1)

    def test_codex_stream_only_tool_reaches_client_once(self):
        frames = codex_stream()
        tool = dict(type="custom_tool_call", id="ctc_1", call_id="call_1",
                    name="exec", namespace="functions", input="text(2+2)", status="completed")
        frames[3]["item"] = tool
        events = self.delivered_events(frames)
        self.assertEqual([e["item"] for e in events if e["type"] == "response.output_item.done"],
                         [tool])
        self.assertEqual(self.sent, 1)
        request, = self.db.ledger.requests()
        self.assertTrue(request["has_output"])
        self.assertIn("codex_diagnostics", self.gate.meta["response_adjustments"])
        self.assertNotIn("FIXTURE_HEADER", str([events, request]))


def codex_stream():
    """No final output snapshot. All output is carried by individual done events."""
    data = response_object()
    item = data["output"].pop()
    return [
        dict(type="codex.rate_limits", rate_limits={}),
        dict(type="codex.response.metadata", headers={"x-model": "FIXTURE_HEADER"}),
        dict(type="response.created", response={"id": data["id"], "status": "in_progress"}),
        dict(type="response.output_item.done", output_index=0, item=item),
        dict(type="responsesapi.websocket_timing", timing_metrics={"output_tokens": 8}),
        dict(type="response.completed", response=data),
    ]


class CodexMetadata(unittest.TestCase):
    def test_codex_metadata_and_stream_only_items(self):
        frames = codex_stream()
        result = gateway.finish(sse_bytes(frames), "text/event-stream")
        self.assertTrue(result.has_output)
        events = [json.loads(x) for _, x in gateway._iter_sse(result.delivery.decode())]
        self.assertEqual(events, [frames[2], frames[3], frames[5]])
        self.assertEqual(result, frames[-1]["response"]["usage"])

    def test_invalid_metadata_does_not_hide_errors_tools_or_credentials(self):
        for i, key in ((1, "headers"), (4, "timing_metrics")):
            for field in ("error", "item", "response", "delta", "output", "failure", "password"):
                for nested in (True, False):
                    frames = codex_stream()
                    (frames[i][key] if nested else frames[i])[field] = "unexpected"
                    with self.subTest(i=i, field=field, nested=nested), self.assertRaises(gateway.Blocked):
                        gateway.finish(sse_bytes(frames), "text/event-stream")

    def test_unrecognized_diagnostic_envelopes_are_rejected(self):
        for i, field in ((1, "headers"), (4, "timing_metrics")):
            for value in (None, "text", [], 0, {"data": [{"status": "failed"}]},
                          {"x-usage": "synthetic@example.invalid"}):
                frames = codex_stream()
                frames[i][field] = value
                with self.subTest(i=i, value=value), self.assertRaises(gateway.Blocked):
                    gateway.finish(sse_bytes(frames), "text/event-stream")

    def test_diagnostics_never_replace_terminal_validation(self):
        frames = codex_stream()
        invalid_usage = dict(frames[-1], response=dict(frames[-1]["response"], usage={}))
        for ending in ([], [invalid_usage], [dict(type="response.failed")], [dict(type="error")],
                       [frames[-1], frames[-1]], [frames[-1], frames[3]]):
            with self.subTest(ending=ending), self.assertRaises(gateway.Blocked):
                gateway.finish(sse_bytes(frames[:-1] + ending), "text/event-stream")

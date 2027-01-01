"""Synthetic Responses fixtures. No provider or unmasked user data."""
import json
import time
import unittest
from unittest.mock import patch

from relay import cli, dashboard, gateway, retention, transport
from relay import reasoning as integrity
from relay.redaction import Redactor
from tests.test_core import Fixture
from tests.test_gateway import base_request, request_bytes, response_object, sse_bytes


REF = 'pirten_ref:v1:SYNTHETIC'


def reasoning(value=REF):
    return dict(type='reasoning', id='rs_test', summary=[], encrypted_content=value)


def stream(item, snapshot=None):
    doc = response_object()
    doc['output'] = [snapshot if snapshot is not None else item]
    return sse_bytes([dict(type='response.output_item.' + stage, output_index=0, item=item)
                      for stage in ('added', 'done')] + [dict(type='response.completed', response=doc)])


class ReferenceIntegrity(unittest.TestCase):
    def test_both_formats_and_next_request(self):
        for media in ('application/json', 'text/event-stream'):
            with self.subTest(media=media):
                red = Redactor(execution=True)
                item = reasoning()
                body = (json.dumps(dict(response_object(), output=[item])).encode()
                        if media == 'application/json' else stream(item))
                usage = gateway.finish(body, media, red, no_tools=True)
                frames = [json.loads(data) for _, data in gateway._iter_sse((usage.delivery or body).decode())]
                done = next(x['item'] for x in frames if x['type'] == 'response.output_item.done')
                self.assertEqual(done, item)
                red.verified()
                red.begin({})
                req = base_request()
                req['input'].append(done)
                raw = request_bytes(req)
                self.assertEqual(gateway.prepare(raw, redactor=red), raw)
                gateway.recheck(raw, red)
                self.assertNotIn(REF, str(vars(red)))

    def test_ordinary_text_and_lookalikes_stay_private(self):
        red = Redactor(execution=True)
        gateway.finish(stream(reasoning()), 'text/event-stream', red)
        red.verified()
        red.begin({})
        req = base_request()
        req['input'].append(reasoning())
        req['metadata'] = reasoning()
        req['input'][0]['content'][0]['text'] = REF
        req['input'].extend([dict(type='function_call', call_id='c', name='read_file', arguments='{}'),
                             dict(type='function_call_output', call_id='c', output=json.dumps(reasoning()))])
        wire = gateway.prepare(request_bytes(req), redactor=red)
        self.assertEqual(wire.count(REF.encode()), 1)
        self.assertEqual(json.loads(wire)['input'][1], reasoning())

    def test_drop_reorder_duplicate_replace_and_copy_across_threads(self):
        red = Redactor(execution=True)
        a, b = reasoning(), reasoning(REF+'2')
        for item in (a, b):
            red.begin({})
            gateway.finish(stream(item), 'text/event-stream', red)
            red.verified()
        for items in ([], [a], [b,a], [a,b,b], [a,reasoning(REF+'3')], [a,reasoning(None)]):
            red.begin({})
            with self.subTest(size=len(items)), self.assertRaisesRegex(gateway.Blocked, 'reasoning_integrity'):
                gateway.prepare(request_bytes(dict(base_request(), input=items+base_request()['input'])), redactor=red)
        with self.assertRaisesRegex(gateway.Blocked, 'reasoning_integrity'):
            gateway.prepare(request_bytes(dict(base_request(),input=[a,b])), redactor=Redactor(execution=True))

    def test_failed_or_conflicting_reply_does_not_authorize(self):
        for bad in (reasoning(REF+'changed'), reasoning(None), reasoning('[REDACTED_CREDENTIAL_EXAMPLE]'),
                    reasoning(REF+' password=fixture'), reasoning('pirten_ref:')):
            red = Redactor(execution=True)
            with self.assertRaisesRegex(gateway.Blocked, 'reasoning_integrity'):
                gateway.finish(stream(reasoning(), bad), 'text/event-stream', red)
            red.begin({})
            with self.assertRaisesRegex(gateway.Blocked, 'reasoning_integrity'):
                gateway.prepare(request_bytes(dict(base_request(),input=[reasoning()])), redactor=red)

    def test_duplicate_added_and_nested_credential_are_rejected(self):
        body = stream(reasoning())
        duplicate = body.split(b'\n\n',1)[0] + b'\n\n' + body
        for wire in (duplicate, stream(reasoning('pirten_ref:v1:password:EXAMPLE')),
                     stream(reasoning('pirten_ref:v1:REDACTED_EXAMPLE'))):
            with self.assertRaisesRegex(gateway.Blocked, integrity.ERROR):
                gateway.finish(wire, 'text/event-stream', Redactor(execution=True))


class GateIntegrity(Fixture):
    @staticmethod
    def archive(*values):
        return b''.join(json.dumps(dict(type='response_item',payload=reasoning(v))).encode()+b'\n'
                        for v in values)

    def setUp(self):
        super().setUp()
        self.submit()
        self.key = self.db.claim()
        self.calls = []
        self.doc = dict(base_request(), model=self.cfg['model'])
        self.gate = transport.Gate(self.db, self.key, self.cfg, 'fixture', self.send)
        self.gate.thread_id = 'fixture-thread'

    def send(self, payload, secret):
        self.calls.append(json.loads(payload))
        return 200, 'text/event-stream', stream(reasoning(REF + str(len(self.calls))))

    def test_wire_preservation_and_local_block(self):
        for n in (1,2):
            self.assertEqual(self.gate.request(request_bytes(self.doc))[0], 200)
            self.doc['input'].append(reasoning(REF + str(n)))
        self.assertEqual(self.calls[1]['input'][-1]['encrypted_content'],REF+'1')
        self.doc['input'].pop()
        self.assertEqual(self.gate.request(request_bytes(self.doc))[0],400)
        self.assertEqual(len(self.calls),2)
        self.assertEqual(self.gate.stop,'reasoning_integrity')
        self.assertFalse(self.db.ledger.requests()[-1]['sent'])
        view = cli.status(self.db,self.key[0])['jobs'][0]['reasoning_integrity']
        self.assertEqual(view,dict(state='damaged',items=None,invalid=None))
        self.assertNotIn(REF.encode(),self.db.path.read_bytes())
        with self.db.tx() as sql:
            row = sql.execute("SELECT summary,action FROM relay_notices WHERE code='reasoning_integrity'").fetchone()
            self.assertIn(integrity.MESSAGE, row[0])
            self.assertEqual(integrity.ACTION, row[1])

    def test_host_proof_and_full_resume(self):
        sid, thread = self.gate.sid, self.gate.thread_id
        self.doc.pop('include')
        self.assertEqual(self.gate.request(request_bytes(self.doc))[0], 200)
        self.assertEqual(self.calls[0]['include'], ['reasoning.encrypted_content'])
        data = self.archive(REF+'1')
        with self.assertRaisesRegex(ValueError, integrity.ERROR):
            integrity.restore(self.db, sid, thread, self.cfg, data)
        self.db.ledger.mark_request(self.gate.attempt, delivered=1)
        for ident, tid, cfg, raw in (
                (sid, thread, self.cfg, b''), (sid, thread, self.cfg, self.archive(REF+'2')),
                (sid, thread, self.cfg, self.archive('[REDACTED_CREDENTIAL_EXAMPLE]')),
                (sid, thread+'2', self.cfg, data), (sid+'2', thread, self.cfg, data),
                (sid, thread, dict(self.cfg,model='other'), data), (sid, thread, {}, data),
                (sid, thread, dict(self.cfg,api_base_url='https://example.org/v1'), data)):
            with self.assertRaisesRegex(ValueError, integrity.ERROR):
                integrity.restore(self.db, ident, tid, cfg, raw)
        resumed = transport.Gate(self.db, self.key, self.cfg, 'fixture', self.send)
        resumed.reference_thread = resumed.thread_id = thread
        resumed.redactor.references = integrity.restore(self.db, sid, thread, self.cfg, data)
        self.doc['input'].append(reasoning(REF+'1'))
        self.assertEqual(resumed.request(request_bytes(self.doc))[0], 200)
        self.db.ledger.mark_request(resumed.attempt, delivered=1)
        view = cli.status(self.db,self.key[0])['jobs'][0]['reasoning_integrity']
        self.assertEqual(view,dict(state='verified',items=2,invalid=0))
        self.assertEqual(dashboard.session_detail(self.db.root,sid)['reasoning_integrity'],view)
        resumed.thread_id = 'another'
        self.doc['input'].append(reasoning(REF+'2'))
        self.assertEqual(resumed.request(request_bytes(self.doc))[0],400)
        self.assertEqual(len(self.calls),2)

    def test_legacy_audit_keeps_only_counts_and_cannot_authorize_a_resume(self):
        sid = self.gate.sid
        self.db.finish(self.key,'blocked','fixture')
        before = self.db.ledger.session(sid)
        with self.db.tx() as sql:
            sql.execute(retention._SCHEMA)
            sql.execute("INSERT INTO session_retention(session_id,state,has_history,expires_at) VALUES(?,'retained',1,?)",
                        (sid,int(time.time()+3600)))
        data = self.archive(REF,'[REDACTED_CREDENTIAL_EXAMPLE]')
        with patch.object(retention,'history',return_value=(None,data)) as read:
            integrity.audit_legacy(self.db)
            integrity.audit_legacy(self.db)
            read.assert_called_once()
        self.assertEqual(self.db.ledger.session(sid),before)
        self.assertIsNone(self.db.meta('reasoning:'+sid))
        self.assertEqual(dashboard.session_detail(self.db.root,sid)['reasoning_integrity'],
                         dict(state='damaged',items=2,invalid=1,scope='archive'))
        with self.assertRaisesRegex(ValueError, integrity.ERROR):
            integrity.restore(self.db,sid,self.gate.thread_id,self.cfg,data)

    def test_positive_reasoning_usage_without_a_reference(self):
        response = response_object()
        response['usage']['output_tokens_details'] = dict(reasoning_tokens=1)
        self.gate.send = lambda *_:(200,'application/json',json.dumps(response).encode())
        self.assertEqual(self.gate.request(request_bytes(self.doc))[0],400)
        self.assertEqual(self.gate.stop,integrity.ERROR)
        self.assertTrue(self.db.ledger.requests()[-1]['sent'])
        self.assertIsNone(self.db.meta('reasoning:'+self.gate.sid))

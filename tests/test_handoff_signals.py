import json
from relay import transport,notices
from tests.test_core import Fixture
from tests.test_gateway import base_request,response_object
from tests.test_request_size import wire,invoke,FakeGate


class Signals(Fixture):
    def test_handoff_view_only_exposes_known_signals(self):
        from relay import allocation
        row = dict(thread_calls=75,history_assistants=7,pending_tools=0,estimated_input=999,
                   handoff_status='warn',handoff_reasons=['calls','warn','raw-value'],extra='raw')
        self.assertEqual(allocation.handoff_view([{'meta':json.dumps(row)}, {'meta':'invalid'}]),
            dict(thread_calls=75,history_assistants=7,history_assistants_estimated=True,
                 pending_tools=0,estimated_input=999,handoff_status='warn',handoff_reasons=['calls','warn']))
        self.assertEqual(allocation.handoff_view([{'meta':'{"thread_calls":true,"handoff_status":"raw"}'}]),{})

    def test_boundaries_and_closed_headers(self):
        for calls, assistants, tokens, expected in [(74,74,179999,[]),(75,74,179999,['calls']),
                (74,75,179999,['assistants']),(74,74,180000,['input']),(74,74,187500,['input']),
                (78,1,1,['calls','urgent']),(80,1,1,['calls','urgent'])]:
            self.assertEqual(transport.signals(calls,assistants,tokens,self.cfg),expected)
        for h in ['warn','rotate_required']:
            self.assertEqual(transport.signals(2,1,500,self.cfg,transport.handoff_header(h)),[h])
        self.assertIsNone(transport.handoff_header(None))
        self.assertEqual(transport.handoff_header('unexpected-header'),'unknown')

    def test_rotate_delivers_once_and_never_submits_again(self):
        self.submit()
        key=self.db.claim()
        sent=[]
        def send(body,secret):
            sent.append(body)
            gate.meta['handoff_status']='rotate_required'
            return 200,'application/json',json.dumps(response_object()).encode()
        gate=transport.Gate(self.db,key,self.cfg,'test',send)
        request=json.dumps(dict(base_request(),model=self.cfg['model'])).encode()
        self.assertEqual(gate.request(request)[0],200)
        self.assertTrue(gate.warning)
        self.assertEqual(gate.request(request)[0],400)
        self.assertEqual(len(sent),1)
        self.assertEqual(notices.list_notices(self.db)['notices'][0]['code'],'rotate_required')

    def test_actual_wire_boundary_and_zero_send(self):
        incoming=FakeGate()
        limit=32*1024*1024
        reply,_=invoke(wire(b'x'*limit),incoming)
        self.assertIn(b'200',reply[:26])
        self.assertEqual(len(incoming.bodies[0]),limit)
        self.submit()
        key=self.db.claim()
        gate=transport.Gate(self.db,key,self.cfg,'test',lambda *a: self.fail('unexpected send'))
        reply,_=invoke(wire(b'{}',declared=limit+1),gate)
        self.assertIn(b'400',reply[:26])
        self.assertFalse(self.db.ledger.requests(gate.sid)[0]['sent'])
        self.assertEqual(self.db.get(key)['calls'],0)

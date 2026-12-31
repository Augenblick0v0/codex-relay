"""Synthetic privacy and protocol checks for the per-thread redactor."""
import copy
import json
import unittest

from relay import gateway as gw
from relay.redaction import Redactor
from tests.test_gateway import base_request, grouped_request, request_bytes, response_object, sse_bytes

PHONE = '13800138000'
EMAIL = 'fake.user@example.invalid'
SENTINEL = 'SYNTHETIC_ONLY_SENTINEL'


class Masking(unittest.TestCase):
    def setUp(self):
        self.r = Redactor()
        self.meta = {}
        self.r.begin(self.meta)

    def send(self, request):
        return json.loads(gw.prepare(request_bytes(request), redactor=self.r))

    def receive(self, events, prefix=b''):
        data = prefix + sse_bytes(events)
        usage = gw.finish(data, 'text/event-stream', self.r)
        stream = (usage.delivery or data).decode()
        return [json.loads(payload) for _, payload in gw._iter_sse(stream)], stream

    def test_scope_and_persistence_of_aliases(self):
        masked = self.r.text(EMAIL, 'response')
        self.assertEqual(self.meta, {'redactions': {'response': {'pii_email': 1}}})
        self.assertNotIn(EMAIL, str(vars(self.r)))
        self.assertNotIn(masked, str(self.meta))
        next_meta = {}
        self.r.begin(next_meta)
        self.assertEqual(masked, self.r.text(EMAIL, 'request'))
        self.assertEqual(masked, self.r.text(masked, 'request'))
        self.assertNotEqual(masked, Redactor().text(EMAIL, 'request'))
        self.assertEqual(next_meta, {'redactions': {'request': {'pii_email': 1}}})
        self.assertEqual(self.meta, {'redactions': {'response': {'pii_email': 1}}})

    def test_full_headers_and_key_blocks(self):
        for raw in [
            'Authorization: Basic ' + SENTINEL,
            'Proxy-Authorization: Bearer ' + SENTINEL,
            'Cookie: session=first; second=' + SENTINEL,
            'Set-Cookie: key=' + SENTINEL + '; secure; HttpOnly',
            'Cookie: first=abc;\r\n  another=' + SENTINEL,
            'Bearer ' + SENTINEL, 'sk-' + SENTINEL, 'cf_clearance=' + SENTINEL,
            'https://example.invalid/file?sig=' + SENTINEL,
            'postgres://demo:' + SENTINEL + '@host.invalid/db',
            'password="first\\"' + SENTINEL + '"',
            *(f'-----BEGIN {kind}-----\n{body}\n-----END {kind}-----' for kind, body in (
                ('OPENSSH PRIVATE KEY', 'first\n' + SENTINEL), ('PGP PRIVATE KEY BLOCK', SENTINEL))),
        ]:
            with self.subTest(kind=raw.split(':')[0][:15]):
                value = self.r.text('before\n' + raw + '\nafter', 'request')
                self.assertNotIn(SENTINEL, value)
                self.assertTrue(value.startswith('before\n'))
                self.assertTrue(value.endswith('\nafter'))
                gw.check_text(value)
        partial = '-----BEGIN PRIVATE KEY-----\n' + SENTINEL
        self.assertNotIn(SENTINEL, self.r.text(partial, 'response'))

    def test_credential_names_with_environment_prefixes(self):
        doc = base_request()
        for name in ('PIRTEN_API_KEY', 'OPENAI_API_KEY', 'DB_PASSWORD', 'GITHUB_TOKEN',
                     'GITLAB_TOKEN', 'AWS_SESSION_TOKEN', 'PROJECT_CLIENT_SECRET'):
            with self.subTest(name=name):
                doc['instructions'] = 'export ' + name + '=' + SENTINEL
                doc['metadata'] = {name: SENTINEL, 'max_output_tokens': 900}
                clean = self.send(doc)
                self.assertNotIn(SENTINEL, str(clean))
                self.assertIsNone(clean['metadata'][name])
                self.assertEqual(clean['metadata']['max_output_tokens'], 900)
                self.assertNotIn(SENTINEL, str(self.meta))

    def test_obfuscation_does_not_change_unrelated_code(self):
        for raw in ['ｐａｓｓｗｏｒｄ：' + SENTINEL, 'pass\u200bword: ' + SENTINEL,
                    '１３８００１３８０００', '13800\u200b138000', '11010519491231002X']:
            clean = self.r.text('Ａ（）　' + raw + '　Ｂ１', 'request')
            self.assertNotIn(SENTINEL, clean)
            self.assertNotIn(raw, clean)
            self.assertTrue(clean.startswith('Ａ（）　'))
            self.assertTrue(clean.endswith('　Ｂ１'))
            gw.check_text(clean)

    def test_label_withholds_its_content_and_strict_checks_stay_strict(self):
        doc = base_request()
        raw = 'Internal use only\n' + SENTINEL
        doc['input'][0]['content'][0]['text'] = raw
        self.assertNotIn(SENTINEL, str(self.send(doc)))
        with self.assertRaisesRegex(gw.Blocked, 'private_label'):
            gw.prepare(request_bytes(doc))
        for text in [EMAIL, 'password: ' + SENTINEL]:
            with self.assertRaises(gw.Blocked):
                gw.check_text(text)
        for value in ['data:image/png;base64,ABC', 'bad\x00data']:
            with self.assertRaises(gw.Blocked):
                self.r.text(value, 'request')

    def test_structured_and_encoded_content_and_numbers(self):
        doc = base_request()
        doc['metadata'] = {'ident': int(PHONE), 'proxy-authorization': SENTINEL,
                           'ｐａｓｓｗｏｒｄ': {'value': SENTINEL}, EMAIL: 'keep'}
        raw = r'{"tel":"\u00313800138000","password":"A\"B","safe":"keep"}'
        doc['input'].extend([
            dict(type='function_call', call_id='call_1', name='read_file',
                 arguments=json.dumps({'contact': int(PHONE), 'details': raw})),
            dict(type='function_call_output', call_id='call_1', output=raw),
        ])
        clean = self.send(doc)
        self.assertNotIn(SENTINEL, str(clean))
        self.assertNotIn(EMAIL, str(clean))
        self.assertNotIn(PHONE, str(clean))
        self.assertIsNone(clean['metadata']['ｐａｓｓｗｏｒｄ'])
        args = json.loads(clean['input'][1]['arguments'])
        self.assertEqual(json.loads(args['details'])['safe'], 'keep')
        self.assertEqual(json.loads(clean['input'][2]['output'])['safe'], 'keep')
        self.assertNotIn('A"B', json.loads(clean['input'][2]['output']).values())
        self.assertEqual(self.send(clean), clean)
        self.assertNotIn(SENTINEL, str(self.meta))

    def test_multiple_text_parts_and_recheck_are_idempotent(self):
        doc = base_request()
        doc['input'][0]['content'] = [
            {'type': 'input_text', 'text': v} for v in ('before fake.user@', 'example.invalid after')
        ]
        clean = self.send(doc)
        joined = ''.join(p['text'] for p in clean['input'][0]['content'])
        self.assertNotIn('fake.user', joined)
        self.assertNotIn('example.invalid', joined)
        self.assertTrue(joined.startswith('before ') and joined.endswith(' after'))
        self.assertEqual(self.send(clean), clean)
        self.assertEqual(self.meta['redactions']['request'], {'pii_email': 1})

    def test_generated_tool_and_cache_ids_cannot_break_revalidation(self):
        doc = grouped_request()
        doc['input'][0]['id'] = 'at_00000000-2222-7777-bbbb-c' + PHONE
        doc['prompt_cache_key'] = 'x' * 245 + PHONE
        clean = self.send(doc)
        self.assertNotIn(PHONE, str(clean))
        self.assertEqual(clean, self.send(clean))
        self.assertEqual(clean, self.send(doc))
        self.assertEqual(self.meta['redactions']['request'], {'pii_phone': 4})
        gw.prepare(request_bytes(clean))  # standard, strict validation
        doc['input'][0]['id'] = 'at_invalid_' + PHONE
        with self.assertRaisesRegex(gw.Blocked, 'missing_instructions'):
            self.send(doc)

    def test_final_text_does_not_mutate_the_current_request_counters(self):
        original = self.r.text(EMAIL, 'request')
        before = copy.deepcopy(self.meta)
        self.assertEqual('DONE ' + original, self.r.local_text('DONE ' + EMAIL))
        self.assertEqual(before, self.meta)

    def test_only_verified_provider_ids_can_round_trip_in_protocol_positions(self):
        call = 'call_' + 'a' * 22 + PHONE + 'b' * 8
        cipher = 'gAAAA' + 'x' * 80 + PHONE + 'abcdef'
        items = [
            dict(type='reasoning', summary=[], encrypted_content=cipher),
            dict(type='function_call', call_id=call, name='read_file', arguments='{}'),
        ]
        request = base_request()
        request['input'].extend(items + [dict(type='function_call_output', call_id=call, output='ok')])
        before = self.send(request)
        self.assertNotIn(PHONE, str(before))
        self.assertEqual(before['input'][-1]['call_id'], before['input'][-2]['call_id'])
        doc = response_object()
        doc['id'] = 'resp_' + 'b' * 20 + PHONE + 'f' * 20
        doc['output'] = items
        frames, _ = self.receive([
            dict(type='response.created', response={'id': doc['id'], 'status': 'in_progress'}),
            dict(type='response.completed', response=doc)
        ])
        self.assertEqual(frames[0]['response']['id'], frames[-1]['response']['id'])
        self.assertNotIn(PHONE, str(self.send(request)))
        self.r.verified()
        self.r.begin({})
        request['metadata'] = dict(type='function_call', call_id=call, id=doc['id'])
        request['input'][0]['id'] = call
        clean = self.send(request)
        self.assertNotIn(PHONE, str(clean['metadata']))
        self.assertNotIn(PHONE, clean['input'][0]['id'])
        self.assertEqual(clean['input'][1:], request['input'][1:])
        self.assertNotIn(PHONE, str(vars(self.r)))

    def test_function_arguments_split_across_deltas_remain_valid_json(self):
        doc = response_object()
        raw = json.dumps({'to': EMAIL, 'password': SENTINEL, 'ok': 7})
        item = dict(type='function_call', id='fc_test', call_id='call_test',
                    name='read_file', arguments=raw, status='completed')
        doc['output'] = [item]
        frames, body = self.receive([
            dict(type='response.output_item.added', output_index=0,
                 item=dict(item, status='in_progress', arguments='')),
            *[dict(type='response.function_call_arguments.delta', output_index=0,
                   item_id='fc_test', delta=p) for p in (raw[:13], raw[13:])],
            dict(type='response.function_call_arguments.done', item_id='fc_test', arguments=raw),
            dict(type='response.completed', response=doc),
        ])
        self.assertNotIn(SENTINEL, body)
        self.assertNotIn('fake.user', body)
        args = json.loads(''.join(f['delta'] for f in frames if 'delta' in f))
        self.assertEqual(args['ok'], 7)
        self.assertIsNone(args['password'])
        self.assertEqual(args, json.loads(frames[-2]['item']['arguments']))
        self.assertEqual(args, json.loads(frames[-1]['response']['output'][0]['arguments']))

    def test_partial_function_arguments_in_added_event(self):
        doc = response_object()
        raw = json.dumps({'to': EMAIL, 'ok': 7})
        item = dict(type='function_call', id='fc_test', call_id='call_test',
                    name='read_file', arguments=raw, status='completed')
        doc['output'] = [item]
        start = dict(type='response.output_item.added', output_index=0,
                     item=dict(item, status='in_progress', arguments=raw[:14]))
        delta = dict(type='response.function_call_arguments.delta', item_id='fc_test', delta=raw[14:])
        terminal = dict(type='response.completed', response=doc)
        frames, stream = self.receive([start, delta, terminal])
        self.assertNotIn('fake.user', stream)
        self.assertEqual(frames[0]['item']['arguments'], '')
        self.assertEqual(json.loads(frames[1]['delta']), json.loads(frames[-2]['item']['arguments']))
        _, stream = self.receive([start, terminal])
        self.assertNotIn('fake.user', stream)
        doc['output'] = []
        with self.assertRaisesRegex(gw.Blocked, 'invalid_arguments'):
            self.receive([start, terminal])

    def test_escaped_output_and_confidential_siblings_are_withheld(self):
        for raw in ['log output ' + r'{"contact":"\\u00313800138000"}',
                    json.dumps({'classification': 'Internal use only', 'payload': SENTINEL})]:
            doc = base_request()
            doc['input'][0]['content'] = raw
            safe = self.send(doc)['input'][0]['content']
            self.assertNotIn('3800138000', safe)
            self.assertNotIn(SENTINEL, safe)
            self.assertIn('REDACTED', safe)
        doc['input'][0]['content'] = [dict(type='input_text', text=t)
                                      for t in ['Internal use only', SENTINEL]]
        self.assertNotIn(SENTINEL, str(self.send(doc)))

    def test_sse_comment_id_retry_are_never_passed_through(self):
        doc = response_object()
        doc['output'] = []
        events = [dict(type='response.completed', response=doc)]
        for field in [': ', 'id: ', 'retry: ', 'event: ']:
            with self.subTest(field=field):
                prefix = (field + EMAIL + '\r\n\r\n').encode()
                frames, stream = self.receive(events, prefix)
                self.assertNotIn(EMAIL, stream)
                self.assertEqual(frames, events)

    def test_usage_and_envelope_numbers_are_preserved(self):
        amount = int(PHONE)
        doc = response_object()
        doc['usage'] = dict(input_tokens=amount, output_tokens=12, total_tokens=amount+12)
        doc['output'][0]['content'][0]['text'] = PHONE
        frames, _ = self.receive([dict(type='response.completed', response=copy.deepcopy(doc),
                                       sequence_number=amount)])
        self.assertEqual(frames[-1]['response']['usage'], doc['usage'])
        self.assertEqual(frames[-1]['sequence_number'], amount)
        self.assertNotIn(PHONE, str(frames[-1]['response']['output']))

    def test_invalid_arguments_and_paired_output_validation_survive_filter(self):
        for raw, reason in [('{"password":1,"password":2}', 'duplicate_key'),
                            ('{"password":', 'invalid_json'), ('[]', 'invalid_arguments'),
                            ('{"password":1}', 'missing_output')]:
            doc = base_request()
            doc['input'].append(dict(type='function_call', call_id='call_1', name='read_file', arguments=raw))
            with self.subTest(reason=reason), self.assertRaisesRegex(gw.Blocked, reason):
                self.send(doc)

    def test_ambiguous_log_headers_and_static_material_are_checked(self):
        for raw in ['payload={"headers":[["Authorization","SYNTHETIC"]]}',
                    'print({"headers":[["Cookie","SYNTHETIC"]]})',
                    '{"val":"SYNTHETIC", "name":"Authorization", "header":"Accept",',
                    r'log=[\"\u0041uthorization\",\"SYNTHETIC\"]',
                    'redis://:SYNTHETIC@localhost/0', 'pirten_ref:v1:SYNTHETIC',
                    'log= {"pirten_ref":"SYNTHETIC"}']:
            with self.subTest(raw=raw):
                with self.assertRaises(gw.Blocked):
                    gw.check_text(raw)
                doc = base_request()
                doc['input'][0]['content'] = raw
                first = self.send(doc)
                self.assertNotIn('SYNTHETIC', json.dumps(first))
                self.assertEqual(self.send(first), first)
        gw.check_text('print([["Accept", "text/plain"]])')
        gw.check_text('options.get("token") or options["password"]')

    def test_structured_header_variants_and_database_url(self):
        raw = '{"headers":[["Authorization",""],["Accept","ok"],{"Key":"Cookie","value":null}],"password":"x","a":-0,"b":0}'
        doc=base_request()
        doc['input'][0]['content']=raw
        value=self.send(doc)['input'][0]['content']
        self.assertEqual(value,'{"headers":[["Accept","ok"]],"a":-0,"b":0}')
        self.assertNotIn('sample-value',self.r.text('postgresql://user:sample-value@localhost/db','request'))

    def test_four_synthetic_reproductions_are_redacted_and_repeat_stable(self):
        sample = 'SYNTHETIC_SAMPLE'

        def run(raw):
            item = {'input': [{'type': 'function_call_output',
                               'call_id': 'call_example', 'output': raw}]}
            red = Redactor()
            red.begin({})
            red.tree(item, 'request')
            return item['input'][0]['output']

        reference = 'a pirten_ref:v1:' + sample + ' end'
        out = run(reference)
        self.assertNotIn(sample, out)
        self.assertTrue(out.startswith('a ') and out.endswith(' end'))
        self.assertEqual(run(out), out)

        for raw in ['{"headers":[["X-API-Key","' + sample + '"]],"other":1}',
                    '{"requestHeaders":[{"name":"Authorization","value":"' + sample
                    + '"}],"other":1}']:
            with self.subTest(raw=raw):
                out = run(raw)
                self.assertNotIn(sample, out)
                self.assertIn('"other":1', out)
                self.assertEqual(run(out), out)

        raw = ('{"password":"' + sample + '","seq":18446744073709551615,'
               '"scale":1.2300e-07,"weight":0.12345678901234567890}')
        out = run(raw)
        self.assertNotIn(sample, out)
        self.assertIn('"seq":18446744073709551615', out)
        self.assertIn('"scale":1.2300e-07', out)
        self.assertIn('"weight":0.12345678901234567890', out)
        self.assertEqual(run(out), out)

    def test_plaintext_reference_and_header_shapes_survive_gateway_prepare(self):
        for raw in ['a pirten_ref:v1:SYNTHETIC_SAMPLE end',
                    '{"headers":[["X-API-Key","SYNTHETIC_SAMPLE"]],"other":1}',
                    '{"requestHeaders":[{"name":"Authorization","value":"SYNTHETIC_SAMPLE"}],"other":1}']:
            doc = base_request()
            doc['input'][0]['content'] = raw
            self.assertNotIn('SYNTHETIC_SAMPLE', json.dumps(self.send(doc)))

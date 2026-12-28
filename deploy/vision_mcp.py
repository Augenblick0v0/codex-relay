#!/usr/bin/env python3
"""stdio MCP shim for the Codex Relay vision tool (container side, stdlib only).

The real image store, ledger and provider quota live on the host in
``relay.vision``.  This file is mounted read-only into the task container and
talks to that host code over a per-session Unix socket; it never sees a
provider key, a text upstream address, or any path outside ``/work``.

Wire format (one JSON object per line, both directions)::

    {"jsonrpc":"2.0","id":1,"method":"tools/list"}
    {"jsonrpc":"2.0","id":2,"method":"tools/call",
     "params":{"name":"analyze_image","arguments":{"attachment_ids":["img_..."],"question":"..."}}}

The helper is invoked by the Codex MCP client as::

    python3 -I /opt/vision_mcp.py --socket /gate/vision.sock --workdir /work

No network calls are made here.  A missing socket is reported as a normal
tool error, never as a crash.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import socket
import sys

SERVER_NAME = 'codex-relay-vision'
SERVER_VERSION = '0.1.0'
DEFAULT_SOCKET = '/gate/vision.sock'
DEFAULT_WORKDIR = '/work'
MAX_REPLY_BYTES = 4 * 1024 * 1024
MAX_TOOL_TEXT = 30000

ANALYZE_SCHEMA = {
    'type': 'object',
    'properties': {
        'attachment_ids': {
            'type': 'array', 'minItems': 1, 'maxItems': 8,
            'items': {'type': 'string', 'minLength': 1, 'maxLength': 128},
            'description': '已登记图片的 ID（来自 list_images 或派工附件清单）',
        },
        'question': {'type': 'string', 'minLength': 1, 'maxLength': 2000,
                     'description': '具体问题；只描述任务相关的视觉判断'},
        'region': {
            'type': 'object',
            'properties': {'x': {'type': 'integer'}, 'y': {'type': 'integer'},
                           'w': {'type': 'integer'}, 'h': {'type': 'integer'}},
            'required': ['x', 'y', 'w', 'h'], 'additionalProperties': False,
            'description': '可选：原图像素坐标矩形，只发送该区域',
        },
    },
    'required': ['attachment_ids', 'question'],
    'additionalProperties': False,
}

REGISTER_SCHEMA = {
    'type': 'object',
    'properties': {'path': {'type': 'string', 'minLength': 1, 'maxLength': 4096,
                            'description': '容器 /images 内已授权图片的相对路径'}},
    'required': ['path'], 'additionalProperties': False,
}

LIST_SCHEMA = {'type': 'object', 'properties': {}, 'additionalProperties': False}


def build_tools():
    return [
        {
            'name': 'analyze_image',
            'description': ('按需识别已登记图片：返回可见文字、位置、差异、置信说明与未覆盖区域。'
                            '只有主动调用才会上报视觉模型；可传一张或多张图，或用 region 看局部。'),
            'inputSchema': ANALYZE_SCHEMA,
        },
        {
            'name': 'list_images',
            'description': '列出当前会话已登记的图片元数据（ID、名称、尺寸、大小、保留期限）。只读，不调用视觉模型。',
            'inputSchema': LIST_SCHEMA,
        },
        {
            'name': 'register_image',
            'description': ('登记当前会话 /images 内的一张已授权截图或测试产物，返回图片 ID。'
                            '登记只做本地校验，不调用视觉模型。'),
            'inputSchema': REGISTER_SCHEMA,
        },
    ]


class SocketTransport:
    """One newline-JSON round trip to the host over a session Unix socket."""

    def __init__(self, path, timeout=180):
        self.path = path
        self.timeout = timeout

    def call(self, request):
        try:
            sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
            sock.settimeout(self.timeout)
            try:
                sock.connect(self.path)
                sock.sendall(json.dumps(request, ensure_ascii=False).encode('utf-8') + b'\n')
                buf = b''
                while not buf.endswith(b'\n'):
                    chunk = sock.recv(65536)
                    if not chunk:
                        break
                    buf += chunk
                    if len(buf) > MAX_REPLY_BYTES:
                        break
            finally:
                sock.close()
        except OSError:
            return {'ok': False, 'error': {'code': 'vision_mcp_unavailable',
                                           'message': '视觉工具 socket 不可用'}}
        try:
            reply = json.loads(buf.decode('utf-8'))
        except (ValueError, UnicodeDecodeError):
            return {'ok': False, 'error': {'code': 'vision_mcp_invalid_reply',
                                           'message': '视觉工具返回格式无效'}}
        if not isinstance(reply, dict) or 'ok' not in reply:
            return {'ok': False, 'error': {'code': 'vision_mcp_invalid_reply',
                                           'message': '视觉工具返回格式无效'}}
        return reply


class StdioMCP:
    """Small JSON-RPC MCP server: initialize, tools/list, tools/call, ping."""

    def __init__(self, transport, out=None):
        self.transport = transport
        self.out = out if out is not None else sys.stdout

    # ---- JSON-RPC plumbing -------------------------------------------------
    def send(self, message):
        self.out.write(json.dumps(message, ensure_ascii=False, separators=(',', ':')) + '\n')
        self.out.flush()

    @staticmethod
    def success(msg_id, result):
        return {'jsonrpc': '2.0', 'id': msg_id, 'result': result}

    @staticmethod
    def failure(msg_id, code, message):
        return {'jsonrpc': '2.0', 'id': msg_id,
                'error': {'code': code, 'message': message}}

    def handle(self, message):
        """Return a response dict, or None for a notification."""
        if not isinstance(message, dict) or message.get('jsonrpc') != '2.0':
            return self.failure(message.get('id') if isinstance(message, dict) else None,
                                -32600, 'Invalid Request')
        method = message.get('method')
        msg_id = message.get('id')
        if msg_id is None:
            return None                       # notification: never answer
        if method == 'initialize':
            params = message.get('params') if isinstance(message.get('params'), dict) else {}
            protocol = params.get('protocolVersion')
            if not isinstance(protocol, str) or not protocol:
                protocol = '2024-11-05'
            return self.success(msg_id, {
                'protocolVersion': protocol,
                'capabilities': {'tools': {'listChanged': False}},
                'serverInfo': {'name': SERVER_NAME, 'version': SERVER_VERSION},
            })
        if method == 'ping':
            return self.success(msg_id, {})
        if method == 'tools/list':
            return self.success(msg_id, {'tools': build_tools()})
        if method == 'tools/call':
            params = message.get('params') if isinstance(message.get('params'), dict) else {}
            return self.success(msg_id, self.call_tool(params.get('name'), params.get('arguments'),msg_id))
        if method in ('resources/list', 'prompts/list'):
            key = 'resources' if method.startswith('resources') else 'prompts'
            return self.success(msg_id, {key: []})
        return self.failure(msg_id, -32601, 'Method not found')

    # ---- tools --------------------------------------------------------------
    def call_tool(self, name, arguments, msg_id=None):
        if name not in ('analyze_image', 'list_images', 'register_image'):
            return _tool_error('unknown_tool', '未知的视觉工具')
        if arguments is None:
            arguments = {}
        if not isinstance(arguments, dict):
            return _tool_error('invalid_request', '工具参数必须是对象')
        if name == 'list_images':
            request = {'op': 'list_images', 'args': {}}
        elif name == 'register_image':
            path = arguments.get('path')
            if not isinstance(path, str) or not path:
                return _tool_error('invalid_request', '缺少图片路径')
            request = {'op': 'register_image', 'args': {'path': path}}
        else:
            ids = arguments.get('attachment_ids')
            question = arguments.get('question')
            if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
                return _tool_error('invalid_request', 'attachment_ids 必须为非空字符串数组')
            if not isinstance(question, str) or not question.strip():
                return _tool_error('invalid_request', '缺少 question')
            args = {'attachment_ids': ids, 'question': question}
            if 'region' in arguments and arguments['region'] is not None:
                args['region'] = arguments['region']
            if msg_id is not None:
                args['call_id']='rpc_'+hashlib.sha256(json.dumps([msg_id,args],sort_keys=True).encode()).hexdigest()[:32]
            request = {'op': 'analyze', 'args': args}
        reply = self.transport.call(request)
        if reply.get('ok'):
            return {'content': [_text_content(reply.get('result'))], 'isError': False}
        error = reply.get('error') if isinstance(reply.get('error'), dict) else {}
        return _tool_error(str(error.get('code') or 'vision_error'),
                           str(error.get('message') or '视觉工具调用失败'))


def _text_content(value):
    if isinstance(value, str):
        text = value
    else:
        text = json.dumps(value, ensure_ascii=False, separators=(',', ':'))
    if len(text) > MAX_TOOL_TEXT:
        text = text[:MAX_TOOL_TEXT] + '\n…(截断)'
    return {'type': 'text', 'text': text}


def _tool_error(code, message):
    payload = {'ok': False, 'error': {'code': code, 'message': message}}
    return {'content': [_text_content(payload)], 'isError': True}


def make_parser():
    parser = argparse.ArgumentParser(description='Codex Relay vision stdio MCP')
    parser.add_argument('--socket', default=os.environ.get('RELAY_VISION_SOCKET', DEFAULT_SOCKET))
    parser.add_argument('--workdir', default=os.environ.get('RELAY_VISION_WORKDIR', DEFAULT_WORKDIR))
    parser.add_argument('--timeout', type=int, default=180)
    return parser


def main(argv=None):
    args = make_parser().parse_args(argv)
    server = StdioMCP(SocketTransport(args.socket, timeout=args.timeout))
    for line in sys.stdin:
        if not line.strip():
            continue
        try:
            message = json.loads(line)
        except ValueError:
            server.send(StdioMCP.failure(None, -32700, 'Parse error'))
            continue
        response = server.handle(message)
        if response is not None:
            server.send(response)
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

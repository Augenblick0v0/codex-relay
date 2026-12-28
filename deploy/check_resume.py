"""Read one sealed rollout with the original offline client in a disposable tmpfs."""
import json
import os
import runpy
import signal
import subprocess
import sys


def read_thread(proc, thread_id, model):
    def call(method, params, number=None):
        message = dict(method=method, params=params)
        if number is not None:
            message['id'] = number
        proc.stdin.write((json.dumps(message) + '\n').encode())
        proc.stdin.flush()
        if number is None:
            return
        for line in proc.stdout:
            reply = json.loads(line)
            if reply.get('id') == number:
                return reply['result']
        raise ValueError('incomplete_reply')

    call('initialize', dict(clientInfo=dict(name='codex_relay', title='Relay', version='1.0')), 1)
    call('initialized', {})
    thread = call('thread/resume', dict(threadId=thread_id, model=model,
                  cwd='/work', modelProvider='relay', approvalPolicy='never',
                  config={'agents': {'enabled': False}}), 2)['thread']
    if thread['id'] != thread_id or thread['ephemeral'] or not thread['turns']:
        raise ValueError('thread_mismatch')
    return len(thread['turns'])


def main():
    os.umask(0o077)
    signal.signal(signal.SIGALRM, lambda *_: os._exit(124))
    signal.alarm(40)
    meta = json.loads(sys.stdin.buffer.readline())
    bridge = runpy.run_path('/opt/relay/bridge.py')
    state = bridge['make_state_base']('/tmp')
    home = state['codex_home']
    env = bridge['child_environment'](state['home'], home, state['temp'])
    binary = bridge['CODEX_BIN']
    bridge['probe_codex_version'](binary, env, meta['version'])
    # No network, gate socket, listeners, original HOME, work files or MCP.
    bridge['_write_config'](home, bridge['make_config'](meta['model'], 1))
    path = home / meta['path']
    path.parent.mkdir(mode=0o700, parents=True)
    path.write_bytes(sys.stdin.buffer.read())
    with subprocess.Popen([binary, 'app-server', '--listen', 'stdio://'], cwd='/work',
                          env=env, stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                          stderr=subprocess.DEVNULL) as proc:
        turns = read_thread(proc, meta['thread'], meta['model'])
        proc.stdin.close()
        if proc.wait(timeout=10):
            raise ValueError('client_shutdown_failed')
    print(turns)


if __name__ == '__main__':
    main()

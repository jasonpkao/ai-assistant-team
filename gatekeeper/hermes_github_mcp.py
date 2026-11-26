#!/usr/bin/python3
"""bot 端 stdio MCP：經守門員 socket 操作 GitHub。bot 不持有任何 token。

repo 會 checkout 到 ~/repos/<repo>，origin 指向守門員提供的 bundle。
"""
import base64
import json
import os
import socket
import subprocess
import sys
from pathlib import Path

SOCKET = '/run/hermes-heavy-jobs/github.sock'
HOME = Path(os.environ.get('HOME') or '/home/agent')
REPOS = HOME / 'repos'
CACHE = HOME / '.cache' / 'hh-gate'
S = {'type': 'string'}


def schema(props, required):
    return {'type': 'object', 'properties': props, 'required': required, 'additionalProperties': False}


TOOLS = [
    {'name': 'gh_repos', 'description': '列出守門員允許的 GitHub repo。',
     'inputSchema': schema({}, []), 'annotations': {'readOnlyHint': True}},
    {'name': 'gh_checkout', 'description': '取得或更新 repo 到 ~/repos/<repo>（origin/main 為 GitHub 最新）。在那裡建立 bot/<名稱> 分支修改並 commit。',
     'inputSchema': schema({'repo': S}, ['repo']), 'annotations': {'readOnlyHint': False}},
    {'name': 'gh_push_branch', 'description': '把 ~/repos/<repo> 的 bot/<名稱> 分支推上 GitHub（只能 bot/ 開頭，不需核准）。',
     'inputSchema': schema({'repo': S, 'branch': S}, ['repo', 'branch']), 'annotations': {'readOnlyHint': False}},
    {'name': 'gh_open_pr', 'description': '為已推送的 bot/ 分支開 PR 到 main（已存在則回傳既有 PR）。',
     'inputSchema': schema({'repo': S, 'branch': S, 'title': S, 'body': S}, ['repo', 'branch', 'title']), 'annotations': {'readOnlyHint': False}},
    {'name': 'gh_pr_status', 'description': '查 PR 狀態、head commit 與變更量。',
     'inputSchema': schema({'repo': S, 'number': S}, ['repo', 'number']), 'annotations': {'readOnlyHint': True}},
    {'name': 'gh_request_merge', 'description': '請 Jason 在 Discord #dev-review 核准合併 PR 到 main。只會建立核准請求、不會立即合併；之後用 gh_merge_status 查結果，不要重複請求。核准後若再推新 commit，需重新請求。',
     'inputSchema': schema({'repo': S, 'number': S}, ['repo', 'number']), 'annotations': {'readOnlyHint': False, 'destructiveHint': True}},
    {'name': 'gh_merge_status', 'description': '查合併核准請求結果：waiting／merged／rejected／expired／stale／failed。',
     'inputSchema': schema({'request_id': S}, ['request_id']), 'annotations': {'readOnlyHint': True}},
]


def call(request):
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
        s.settimeout(120)
        s.connect(SOCKET)
        s.sendall((json.dumps(request) + '\n').encode())
        data = b''
        while b'\n' not in data:
            part = s.recv(1 << 20)
            if not part:
                raise OSError('NO_RESPONSE')
            data += part
    return json.loads(data.split(b'\n', 1)[0])


def git(*args, cwd=None):
    result = subprocess.run(['git', *args], cwd=cwd, capture_output=True, text=True, timeout=300)
    if result.returncode != 0:
        raise RuntimeError('git ' + args[0] + ': ' + (result.stderr.strip().splitlines() or ['?'])[-1][:300])
    return result.stdout


def repo_dir(repo):
    repo = (repo or '').rsplit('/', 1)[-1]  # 接受 owner/repo
    if not repo or repo.startswith('.'):
        raise ValueError('REPO_INVALID')
    return REPOS / repo


def checkout(args):
    out = call({'action': 'checkout', 'repo': args['repo']})
    if out.get('status') != 'ok':
        return out
    # 守門員把 bundle 寫在唯讀共用目錄；clone 後 origin 指向它，之後 fetch 也從這裡讀。
    bundle = out['result']['bundle_path']
    path = repo_dir(out['result']['repo'])
    if not path.exists():
        REPOS.mkdir(parents=True, exist_ok=True)
        git('clone', '-q', bundle, str(path))
        git('config', 'user.name', 'Hermes Bot', cwd=path)
        git('config', 'user.email', 'hermes-bot@users.noreply.github.com', cwd=path)
    else:
        git('remote', 'set-url', 'origin', bundle, cwd=path)  # 舊版 clone 的 origin 指向 ~/.cache
        git('fetch', '-q', '--prune', 'origin', '+refs/heads/*:refs/remotes/origin/*', cwd=path)
    return {'status': 'ok', 'result': {'path': str(path), 'branch': git('branch', '--show-current', cwd=path).strip(),
                                       'origin_main': git('rev-parse', 'origin/main', cwd=path).strip()}}


def push_branch(args):
    path, branch = repo_dir(args['repo']), args['branch']
    if not branch.startswith('bot/'):
        return {'status': 'denied', 'error': 'BRANCH_MUST_BE_bot/<name>'}
    CACHE.mkdir(parents=True, exist_ok=True)
    bundle = CACHE / 'push.bundle'
    git('bundle', 'create', '-q', str(bundle), 'refs/heads/' + branch, '^origin/main', cwd=path)
    return call({'action': 'push_branch', 'repo': args['repo'], 'branch': branch,
                 'bundle_b64': base64.b64encode(bundle.read_bytes()).decode()})


def run_tool(name, args):
    if name == 'gh_checkout':
        return checkout(args)
    if name == 'gh_push_branch':
        return push_branch(args)
    action = {'gh_repos': 'repos', 'gh_open_pr': 'open_pr', 'gh_pr_status': 'pr_status',
              'gh_request_merge': 'request_merge', 'gh_merge_status': 'merge_status'}[name]
    return call({'action': action, **args})


def main():
    initialized = ready = False
    version = '2025-06-18'
    for line in sys.stdin.buffer:
        msg = None
        try:
            msg = json.loads(line)
            method, params = msg.get('method'), msg.get('params', {})
            if 'id' not in msg:
                if method == 'notifications/initialized' and initialized:
                    ready = True
                continue
            if method == 'initialize':
                requested = params.get('protocolVersion')
                version = requested if requested in ('2025-06-18', '2025-03-26', '2024-11-05') else '2025-06-18'
                initialized = True
                result = {'protocolVersion': version, 'capabilities': {'tools': {'listChanged': False}},
                          'serverInfo': {'name': 'hermes-github', 'version': '1.0.0'},
                          'instructions': '只能推 bot/ 分支；合併 main 必須經 gh_request_merge 由 Jason 在 Discord 核准，不要嘗試其他推送方式。'}
            elif method == 'ping':
                result = {}
            elif not ready:
                raise ValueError('NOT_INITIALIZED')
            elif method == 'tools/list':
                result = {'tools': TOOLS}
            elif method == 'tools/call':
                name, args = params.get('name'), params.get('arguments', {})
                tool = next((t for t in TOOLS if t['name'] == name), None)
                props = tool['inputSchema'] if tool else None
                if not tool or not isinstance(args, dict) or set(args) - set(props['properties']) \
                        or set(props['required']) - set(args) or any(not isinstance(v, str) for v in args.values()):
                    raise ValueError('INVALID_ARGUMENTS')
                try:
                    output = run_tool(name, args)
                except Exception as e:
                    output = {'status': 'error', 'error': str(e)[:300] or type(e).__name__}
                result = {'content': [{'type': 'text', 'text': json.dumps(output, ensure_ascii=False)}],
                          'isError': output.get('status') != 'ok'}
                if version == '2025-06-18':
                    result['structuredContent'] = output
            else:
                print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'error': {'code': -32601, 'message': 'Method not found'}}), flush=True)
                continue
            print(json.dumps({'jsonrpc': '2.0', 'id': msg['id'], 'result': result}, ensure_ascii=False), flush=True)
        except Exception:
            if isinstance(msg, dict) and 'id' not in msg:
                continue
            print(json.dumps({'jsonrpc': '2.0', 'id': msg.get('id') if isinstance(msg, dict) else None,
                              'error': {'code': -32602, 'message': 'Invalid request'}}), flush=True)


if __name__ == '__main__':
    main()

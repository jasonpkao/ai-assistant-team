#!/usr/bin/python3
"""hh-gate：Hermes bots 的 GitHub 守門服務。

以 hh-gate 帳號執行，持有 GitHub 與 Discord 守門員 token。五個 bot 只能經各自的
Unix socket 請求固定動作；合併 PR 必須由 Jason 在 Discord 對核准訊息按 ✅。
bot 的變更以 git bundle 傳入，在守門員自己的 bare mirror 檢查後才推上 GitHub。
"""
import base64
import datetime
import json
import os
import re
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from pathlib import Path

STATE = Path(os.environ.get('HH_GATE_STATE', '/var/lib/hh-gate'))
POLICY = Path(os.environ.get('HH_GATE_POLICY', '/srv/hermes/control/gatekeeper/policy.json'))
SOCKET_ROOT = '/run/hermes-heavy-jobs-production/'
ROLES = ('manager', 'atlas', 'milo', 'dex', 'argus')
MAX_REQUEST = 40 * 1024 * 1024
MAX_BUNDLE = 25 * 1024 * 1024          # bot 推送的 bundle（只含新 commit）
MAX_CHECKOUT = 300 * 1024 * 1024       # 給 bot 的完整 repo bundle
# checkout 的 bundle 寫成檔案給 bot 讀，不經 socket：大 repo 轉 base64 會撐爆 bot 容器記憶體。
# 主機 <EXPORT_ROOT>/<role>/gate/ 在 bot 容器內是 /run/hermes-heavy-jobs/gate/。
EXPORT_ROOT = Path(os.environ.get('HH_GATE_EXPORT_ROOT', SOCKET_ROOT))
BOT_EXPORT_DIR = '/run/hermes-heavy-jobs/gate'
REPO_RE = re.compile(r'^[A-Za-z0-9._-]{1,100}$')
BRANCH_RE = re.compile(r'^bot/[A-Za-z0-9_][A-Za-z0-9._-]{0,60}(/[A-Za-z0-9_][A-Za-z0-9._-]{0,60})?$')
APPROVE, REJECT = '✅', '❌'
GITHUB = 'https://api.github.com'
DISCORD = 'https://discord.com/api/v10'

repo_locks = {}
pending_lock = threading.Lock()


class Denied(Exception):
    pass


def now():
    return datetime.datetime.now(datetime.timezone.utc)


def secret(name):
    return (STATE / 'secrets' / name).read_text().strip()


def policy():
    return json.loads(POLICY.read_text())


def audit(role, event, **fields):
    line = {'time': now().isoformat(timespec='seconds'), 'role': role, 'event': event, **fields}
    with open(STATE / 'audit.log', 'a') as f:
        f.write(json.dumps(line, ensure_ascii=False) + '\n')


def check_repo(repo):
    pol = policy()
    if isinstance(repo, str) and repo.startswith(pol['owner'] + '/'):
        repo = repo[len(pol['owner']) + 1:]  # 也接受 owner/repo 寫法
    if not isinstance(repo, str) or not REPO_RE.match(repo) or repo.startswith('.'):
        raise Denied('REPO_INVALID')
    if (pol['repos'] != '*' and repo not in pol['repos']) or repo in pol.get('exclude', []):
        raise Denied('REPO_NOT_ALLOWED')
    return repo


def check_branch(branch):
    if not isinstance(branch, str) or not BRANCH_RE.match(branch) or '..' in branch or branch.endswith('.lock'):
        raise Denied('BRANCH_MUST_BE_bot/<name>')
    return branch


def check_number(number):
    if isinstance(number, str) and number.isdigit():
        number = int(number)
    if type(number) is not int or not 0 < number < 10**7:
        raise Denied('PR_NUMBER_INVALID')
    return number


def http(method, url, headers, body=None):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={**headers, 'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            raw = resp.read()
            return resp.status, json.loads(raw) if raw else None
    except urllib.error.HTTPError as e:
        raw = e.read()
        try:
            return e.code, json.loads(raw)
        except ValueError:
            return e.code, None


def github(method, path, body=None):
    return http(method, GITHUB + path, {
        'Authorization': 'Bearer ' + secret('github.token'),
        'Accept': 'application/vnd.github+json',
        'X-GitHub-Api-Version': '2022-11-28',
        'User-Agent': 'hh-gate',
    }, body)


def discord(method, path, body=None):
    return http(method, DISCORD + path, {
        'Authorization': 'Bot ' + secret('discord.token'),
        'User-Agent': 'DiscordBot (https://github.com/jasonpkao/ai-assistant-team, 1.0)',
    }, body)


def git(*args, cwd=None, check=True):
    # token 經環境變數傳給 git，不出現在 process 的命令列。
    auth = base64.b64encode(('x-access-token:' + secret('github.token')).encode()).decode()
    env = {
        'PATH': '/usr/bin:/bin', 'HOME': str(STATE), 'GIT_TERMINAL_PROMPT': '0',
        'GIT_CONFIG_NOSYSTEM': '1', 'GIT_CONFIG_GLOBAL': '/dev/null',
        'GIT_CONFIG_COUNT': '3',
        'GIT_CONFIG_KEY_0': 'http.https://github.com/.extraheader',
        'GIT_CONFIG_VALUE_0': 'AUTHORIZATION: basic ' + auth,
        'GIT_CONFIG_KEY_1': 'transfer.fsckObjects', 'GIT_CONFIG_VALUE_1': 'true',
        'GIT_CONFIG_KEY_2': 'core.hooksPath', 'GIT_CONFIG_VALUE_2': '/dev/null',
    }
    result = subprocess.run(['git', *args], cwd=cwd, env=env, capture_output=True, text=True, timeout=300)
    if check and result.returncode != 0:
        raise Denied('GIT_FAILED: ' + (result.stderr.strip().splitlines() or ['?'])[-1][:300])
    return result.stdout


def remote_url(repo):
    return f"https://github.com/{policy()['owner']}/{repo}.git"


def mirror(repo):
    """回傳已同步 GitHub 的 bare mirror 路徑。"""
    path = STATE / 'mirrors' / (repo + '.git')
    if not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        git('init', '-q', '--bare', '--initial-branch=main', str(path))
        git('remote', 'add', 'origin', remote_url(repo), cwd=path)
    git('fetch', '-q', '--prune', 'origin', '+refs/heads/*:refs/heads/*', cwd=path)
    return path


def repo_lock(repo):
    with pending_lock:
        return repo_locks.setdefault(repo, threading.Lock())


def act_repos(role, req):
    return {'repos': policy()['repos'], 'owner': policy()['owner']}


def act_checkout(role, req):
    repo = check_repo(req.get('repo'))
    out_dir = EXPORT_ROOT / role / 'gate'
    final = out_dir / (repo + '.bundle')
    tmp = out_dir / (repo + '.bundle.tmp')
    with repo_lock(repo):
        path = mirror(repo)
        # 含 HEAD（指向 main），bot clone 後才會直接 checkout main。
        git('bundle', 'create', '-q', str(tmp), 'HEAD', '--branches', cwd=path)
    size = tmp.stat().st_size
    if size > MAX_CHECKOUT:
        tmp.unlink()
        raise Denied('REPO_TOO_LARGE')
    tmp.chmod(0o644)
    os.replace(tmp, final)
    audit(role, 'checkout', repo=repo, bytes=size)
    return {'repo': repo, 'bundle_path': f'{BOT_EXPORT_DIR}/{repo}.bundle', 'bytes': size}


def act_push_branch(role, req):
    repo, branch = check_repo(req.get('repo')), check_branch(req.get('branch'))
    raw = base64.b64decode(req.get('bundle_b64') or '', validate=True)
    if not raw or len(raw) > MAX_BUNDLE:
        raise Denied('BUNDLE_SIZE')
    with repo_lock(repo):
        path = mirror(repo)
        with tempfile.NamedTemporaryFile(dir=STATE / 'tmp', suffix='.bundle') as f:
            f.write(raw)
            f.flush()
            heads = git('bundle', 'list-heads', f.name, cwd=path).split()
            if heads[1::2] != ['refs/heads/' + branch]:
                raise Denied('BUNDLE_MUST_CONTAIN_ONLY_' + branch)
            git('bundle', 'verify', '-q', f.name, cwd=path)
            git('fetch', '-q', f.name, f'+refs/heads/{branch}:refs/gate/incoming', cwd=path)
        sha = git('rev-parse', 'refs/gate/incoming', cwd=path).strip()
        stat = git('diff', '--shortstat', 'refs/heads/main...refs/gate/incoming', cwd=path).strip()
        git('push', '-q', '--force', 'origin', f'refs/gate/incoming:refs/heads/{branch}', cwd=path)
    audit(role, 'push_branch', repo=repo, branch=branch, sha=sha)
    return {'repo': repo, 'branch': branch, 'sha': sha, 'diff': stat,
            'compare_url': f"https://github.com/{policy()['owner']}/{repo}/compare/main...{branch}"}


def act_open_pr(role, req):
    repo, branch = check_repo(req.get('repo')), check_branch(req.get('branch'))
    title, body = req.get('title'), req.get('body', '')
    if not isinstance(title, str) or not 0 < len(title) <= 200 or not isinstance(body, str) or len(body) > 20000:
        raise Denied('TITLE_OR_BODY_INVALID')
    owner = policy()['owner']
    body = (body + f'\n\n---\n由 Hermes {role} 透過守門員建立；合併需 Jason 在 Discord 核准。').strip()
    status, pr = github('POST', f'/repos/{owner}/{repo}/pulls', {'title': title, 'body': body, 'head': branch, 'base': 'main'})
    if status == 422:
        status, prs = github('GET', f'/repos/{owner}/{repo}/pulls?state=open&head={owner}:{urllib.parse.quote(branch)}')
        if status == 200 and prs:
            pr = prs[0]
            status = 201
    if status != 201:
        raise Denied(f'GITHUB_{status}: {(pr or {}).get("message", "")}'[:300])
    audit(role, 'open_pr', repo=repo, number=pr['number'])
    return {'number': pr['number'], 'url': pr['html_url'], 'head_sha': pr['head']['sha']}


def pr_summary(repo, number):
    owner = policy()['owner']
    status, pr = github('GET', f'/repos/{owner}/{repo}/pulls/{number}')
    if status != 200:
        raise Denied(f'PR_NOT_FOUND_{status}')
    return pr


def act_pr_status(role, req):
    repo, number = check_repo(req.get('repo')), check_number(req.get('number'))
    pr = pr_summary(repo, number)
    return {'number': number, 'state': pr['state'], 'merged': pr.get('merged'), 'mergeable': pr.get('mergeable'),
            'head': pr['head']['ref'], 'head_sha': pr['head']['sha'], 'url': pr['html_url'],
            'changed_files': pr.get('changed_files'), 'additions': pr.get('additions'), 'deletions': pr.get('deletions')}


def save_pending(item):
    path = STATE / 'pending' / (item['id'] + '.json')
    tmp = path.with_suffix('.tmp')
    tmp.write_text(json.dumps(item, ensure_ascii=False))
    os.replace(tmp, path)


def load_pending(request_id):
    if not isinstance(request_id, str) or not re.fullmatch(r'[0-9a-f]{12}', request_id):
        raise Denied('REQUEST_ID_INVALID')
    path = STATE / 'pending' / (request_id + '.json')
    if not path.exists():
        raise Denied('REQUEST_NOT_FOUND')
    return json.loads(path.read_text())


def auto_merge_allowed(pol, repo, pr, files):
    """policy 的 auto_merge 規則：PR 只新增指定資料夾第一層的 .md 檔、總行數不超過上限時，免核准合併。"""
    if not files or len(files) != pr.get('changed_files') or pr.get('deletions'):
        return False
    for rule in pol.get('auto_merge', []):
        prefix = rule['added_only_under']
        if rule['repo'] == repo and pr.get('additions', 0) <= rule.get('max_additions', 200) and all(
                f['status'] == 'added' and f['filename'].startswith(prefix) and f['filename'].endswith('.md')
                and '/' not in f['filename'][len(prefix):] and not f['filename'][len(prefix):].startswith(('_', '.'))
                and f['filename'] != prefix + 'README.md'
                for f in files):
            return True
    return False


def merge(item):
    with repo_lock(item['repo']):
        status, res = github('PUT', f"/repos/{policy()['owner']}/{item['repo']}/pulls/{item['number']}/merge",
                             {'sha': item['sha'], 'merge_method': policy().get('merge_method', 'squash')})
    if status == 200 and res.get('merged'):
        item.update(status='merged', merge_sha=res['sha'], detail='已合併')
    else:
        item.update(status='failed', detail=f"GITHUB_{status}: {(res or {}).get('message', '')}"[:300])


def act_request_merge(role, req):
    repo, number = check_repo(req.get('repo')), check_number(req.get('number'))
    pol = policy()
    pr = pr_summary(repo, number)
    if pr['state'] != 'open' or pr['base']['ref'] != 'main' or not pr['head']['ref'].startswith('bot/'):
        raise Denied('PR_MUST_BE_OPEN_bot_BRANCH_INTO_main')
    status, files = github('GET', f"/repos/{pol['owner']}/{repo}/pulls/{number}/files?per_page=100")
    files = files if status == 200 else []
    rid = uuid.uuid4().hex[:12]
    if auto_merge_allowed(pol, repo, pr, files):
        item = {'id': rid, 'role': role, 'repo': repo, 'number': number, 'sha': pr['head']['sha'], 'created': time.time()}
        merge(item)
        names = '、'.join(f"`{f['filename']}`" for f in files)
        icon = '📝' if item['status'] == 'merged' else '⚠️'
        discord('POST', f"/channels/{pol['approval_channel_id']}/messages", {
            'content': f"{icon} {role} 新增 {names}（{repo} PR #{number}）：{item['detail']}（免核准規則）\n<{pr['html_url']}>",
            'allowed_mentions': {'parse': []}})
        save_pending(item)
        audit(role, 'auto_merge', id=rid, repo=repo, number=number, sha=item['sha'], status=item['status'])
        return {'request_id': rid, 'status': item['status'], 'detail': item['detail']}
    ttl = int(pol.get('approval_ttl_seconds', 900))
    lines = [f"- `{f['filename']}` (+{f['additions']} −{f['deletions']})" for f in files[:15]]
    if len(files) > 15:
        lines.append(f'- …另 {len(files) - 15} 個檔案')
    content = '\n'.join([
        f'🔐 **合併核准請求** `{rid}`',
        f"**{role}** 請求合併 `{pol['owner']}/{repo}` PR #{number}：{pr['title'][:150]}",
        f"<{pr['html_url']}>",
        f"`{pr['head']['ref']}` → `main`｜commit `{pr['head']['sha'][:12]}`｜{pr.get('changed_files', len(files))} 個檔案 +{pr.get('additions', 0)} −{pr.get('deletions', 0)}",
        *lines,
        f"<@{pol['approver_discord_id']}> 按 {APPROVE} 核准合併、{REJECT} 拒絕。{ttl // 60} 分鐘內有效，只對此 commit 有效。",
    ])[:1900]
    status, msg = discord('POST', f"/channels/{pol['approval_channel_id']}/messages",
                          {'content': content, 'allowed_mentions': {'users': [pol['approver_discord_id']]}})
    if status != 200:
        raise Denied(f'DISCORD_POST_{status}: {(msg or {}).get("message", "")}'[:200])
    item = {'id': rid, 'role': role, 'repo': repo, 'number': number, 'sha': pr['head']['sha'],
            'message_id': msg['id'], 'channel_id': pol['approval_channel_id'], 'status': 'waiting',
            'created': time.time(), 'expires': time.time() + ttl}
    save_pending(item)
    audit(role, 'request_merge', id=rid, repo=repo, number=number, sha=item['sha'])
    return {'request_id': rid, 'status': 'waiting',
            'note': '已在 Discord #dev-review 請 Jason 核准；用 gh_merge_status 查結果，不要重複請求。'}


def act_merge_status(role, req):
    item = load_pending(req.get('request_id'))
    return {k: item.get(k) for k in ('id', 'repo', 'number', 'sha', 'status', 'detail', 'merge_sha')}


ACTIONS = {
    'repos': act_repos, 'checkout': act_checkout, 'push_branch': act_push_branch, 'open_pr': act_open_pr,
    'pr_status': act_pr_status, 'request_merge': act_request_merge, 'merge_status': act_merge_status,
}


def reactors(item, emoji):
    status, users = discord('GET', f"/channels/{item['channel_id']}/messages/{item['message_id']}/reactions/"
                            + urllib.parse.quote(emoji) + '?limit=100')
    return {u['id'] for u in users} if status == 200 else set()


def reply(item, text):
    discord('POST', f"/channels/{item['channel_id']}/messages",
            {'content': text, 'message_reference': {'message_id': item['message_id']}, 'allowed_mentions': {'parse': []}})


def settle(item):
    """檢查一筆等待中的核准；回傳是否有變更。"""
    approver = policy()['approver_discord_id']
    if approver in reactors(item, REJECT):
        item.update(status='rejected', detail='Jason 拒絕')
        reply(item, f"{REJECT} `{item['id']}` 已拒絕，未合併。")
    elif approver in reactors(item, APPROVE):
        pr = pr_summary(item['repo'], item['number'])
        if pr['state'] != 'open' or pr['head']['sha'] != item['sha']:
            item.update(status='stale', detail='PR 已關閉或核准後有新 commit')
            reply(item, f"⚠️ `{item['id']}` 未合併：PR 在請求後有變動，請 bot 重新請求核准。")
        else:
            merge(item)
            if item['status'] == 'merged':
                reply(item, f"{APPROVE} `{item['id']}` 已合併 PR #{item['number']}（`{item['merge_sha'][:12]}`）。")
            else:
                reply(item, f"⚠️ `{item['id']}` 合併失敗：{item['detail']}")
    elif time.time() > item['expires']:
        item.update(status='expired', detail='逾時未核准')
        reply(item, f"⌛ `{item['id']}` 已逾時，未合併。")
    else:
        return False
    audit(item['role'], 'settle', id=item['id'], status=item['status'], detail=item.get('detail'))
    return True


def approval_loop():
    while True:
        for path in sorted((STATE / 'pending').glob('*.json')):
            try:
                item = json.loads(path.read_text())
                if item.get('status') == 'waiting' and settle(item):
                    save_pending(item)
            except Exception as e:
                audit('-', 'approval_error', file=path.name, error=type(e).__name__)
        time.sleep(5)


def serve(conn, role):
    with conn:
        conn.settimeout(120)
        data = b''
        try:
            while b'\n' not in data:
                part = conn.recv(1 << 20)
                if not part:
                    return
                data += part
                if len(data) > MAX_REQUEST:
                    raise Denied('REQUEST_TOO_LARGE')
            req = json.loads(data.split(b'\n', 1)[0])
            action = ACTIONS.get(req.get('action')) if isinstance(req, dict) else None
            if not action:
                raise Denied('UNKNOWN_ACTION')
            out = {'status': 'ok', 'result': action(role, req)}
        except Denied as e:
            out = {'status': 'denied', 'error': str(e)}
            audit(role, 'denied', error=str(e)[:300])
        except Exception as e:
            out = {'status': 'error', 'error': type(e).__name__}
            audit(role, 'error', error=type(e).__name__)
        try:
            conn.sendall((json.dumps(out, ensure_ascii=False) + '\n').encode())
        except OSError:
            pass


def listeners():
    """systemd socket activation；每個 socket 路徑決定請求者角色。"""
    if int(os.environ.get('LISTEN_PID', '0')) != os.getpid():
        raise SystemExit('SOCKET_ACTIVATION_REQUIRED')
    out = []
    for fd in range(3, 3 + int(os.environ.get('LISTEN_FDS', '0'))):
        sock = socket.socket(fileno=fd)
        path = sock.getsockname()
        role = Path(path).parent.name
        if role not in ROLES or path != f'{SOCKET_ROOT}{role}/github.sock':
            raise SystemExit('SOCKET_PATH_DENIED')
        out.append((sock, role))
    return out


def accept_loop(sock, role):
    while True:
        conn, _ = sock.accept()
        threading.Thread(target=serve, args=(conn, role), daemon=True).start()


def main():
    for d in ('mirrors', 'pending', 'tmp'):
        (STATE / d).mkdir(mode=0o700, exist_ok=True)
    socks = listeners()
    threading.Thread(target=approval_loop, daemon=True).start()
    for sock, role in socks[1:]:
        threading.Thread(target=accept_loop, args=(sock, role), daemon=True).start()
    accept_loop(*socks[0])


if __name__ == '__main__':
    main()

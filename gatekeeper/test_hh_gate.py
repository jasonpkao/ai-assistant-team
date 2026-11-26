"""hh-gate 單元測試：以本機 bare repo 代替 GitHub，不呼叫網路。

執行：python3 -m unittest test_hh_gate.py
"""
import base64
import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import hh_gate


def sh(*args, cwd=None):
    return subprocess.run(['git', *args], cwd=cwd, check=True, capture_output=True, text=True).stdout


class GateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        state = root / 'state'
        for d in ('secrets', 'mirrors', 'pending', 'tmp'):
            (state / d).mkdir(parents=True)
        (state / 'secrets' / 'github.token').write_text('test-token\n')
        (root / 'policy.json').write_text(json.dumps({
            'owner': 'o', 'repos': ['demo'], 'approver_discord_id': '1', 'approval_channel_id': '2'}))
        hh_gate.STATE, hh_gate.POLICY = state, root / 'policy.json'
        hh_gate.EXPORT_ROOT = root / 'export'
        (root / 'export' / 'dex' / 'gate').mkdir(parents=True)
        # 以本機 bare repo 代替 GitHub。
        self.origin = root / 'origin.git'
        seed = root / 'seed'
        sh('init', '-q', '-b', 'main', str(seed))
        (seed / 'README.md').write_text('hello\n')
        sh('add', '.', cwd=seed)
        sh('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-qm', 'init', cwd=seed)
        sh('clone', '-q', '--bare', str(seed), str(self.origin))
        hh_gate.remote_url = lambda repo: str(self.origin)
        self.root = root

    def tearDown(self):
        self.tmp.cleanup()

    def bot_clone(self):
        """模擬 MCP 端：用守門員給的 bundle clone，建立 bot 分支並 commit。"""
        out = hh_gate.act_checkout('dex', {'repo': 'o/demo'})  # owner/repo 寫法也接受
        self.assertEqual(out['repo'], 'demo')
        self.assertEqual(out['bundle_path'], '/run/hermes-heavy-jobs/gate/demo.bundle')
        bundle = self.root / 'export' / 'dex' / 'gate' / 'demo.bundle'
        self.assertEqual(bundle.stat().st_mode & 0o777, 0o644)
        work = self.root / 'work'
        sh('clone', '-q', str(bundle), str(work))
        sh('checkout', '-qb', 'bot/test', cwd=work)
        (work / 'README.md').write_text('hello\nchanged\n')
        sh('-c', 'user.name=b', '-c', 'user.email=b@b', 'commit', '-qam', 'change', cwd=work)
        return work

    def bundle_of(self, work, *refs):
        path = self.root / 'push.bundle'
        sh('bundle', 'create', '-q', str(path), *refs, cwd=work)
        return base64.b64encode(path.read_bytes()).decode()

    def test_checkout_push_roundtrip(self):
        work = self.bot_clone()
        res = hh_gate.act_push_branch('dex', {'repo': 'demo', 'branch': 'bot/test',
                                              'bundle_b64': self.bundle_of(work, 'refs/heads/bot/test', '^origin/main')})
        self.assertEqual(res['sha'], sh('rev-parse', 'HEAD', cwd=work).strip())
        self.assertEqual(sh('rev-parse', 'refs/heads/bot/test', cwd=self.origin).strip(), res['sha'])
        self.assertIn('1 file changed', res['diff'])
        # main 沒有被動到。
        self.assertNotEqual(sh('rev-parse', 'main', cwd=self.origin).strip(), res['sha'])

    def test_bundle_with_other_ref_denied(self):
        work = self.bot_clone()
        sh('branch', '-f', 'main', 'bot/test', cwd=work)
        b64 = self.bundle_of(work, 'refs/heads/main', '^origin/main')
        with self.assertRaisesRegex(hh_gate.Denied, 'BUNDLE_MUST_CONTAIN_ONLY'):
            hh_gate.act_push_branch('dex', {'repo': 'demo', 'branch': 'bot/test', 'bundle_b64': b64})
        self.assertEqual(sh('branch', '--list', cwd=self.origin).split(), ['*', 'main'])

    def test_branch_rules(self):
        for ok in ('bot/fix', 'bot/dex/fix-1', 'bot/a.b_c-d'):
            self.assertEqual(hh_gate.check_branch(ok), ok)
        for bad in ('main', 'bot/', 'bot/../main', 'bot/a/b/c', 'feature/x', 'bot/x.lock', 'bot/-x', None):
            with self.assertRaises(hh_gate.Denied, msg=bad):
                hh_gate.check_branch(bad)

    def test_repo_allowlist(self):
        self.assertEqual(hh_gate.check_repo('demo'), 'demo')
        for bad in ('other', '../demo', '.git', '', 3):
            with self.assertRaises(hh_gate.Denied, msg=bad):
                hh_gate.check_repo(bad)

    def test_repo_wildcard(self):
        hh_gate.POLICY.write_text(json.dumps({'owner': 'o', 'repos': '*', 'exclude': ['secret-repo']}))
        self.assertEqual(hh_gate.check_repo('anything'), 'anything')
        with self.assertRaises(hh_gate.Denied):
            hh_gate.check_repo('secret-repo')
        for bad in ('../x', '.git', 'a/b'):
            with self.assertRaises(hh_gate.Denied, msg=bad):
                hh_gate.check_repo(bad)

    def test_auto_merge_only_new_inbox_notes(self):
        pol = {'auto_merge': [{'repo': 'llm-wiki', 'added_only_under': 'inbox/', 'max_additions': 200}]}
        def check(files, repo='llm-wiki', **pr):
            pr = {'changed_files': len(files), 'additions': sum(f.get('additions', 5) for f in files), 'deletions': 0, **pr}
            files = [{'status': 'added', 'additions': 5, **f} for f in files]
            return hh_gate.auto_merge_allowed(pol, repo, pr, files)
        self.assertTrue(check([{'filename': 'inbox/2026-10-25-milo-x.md'}]))
        self.assertTrue(check([{'filename': 'inbox/a.md'}, {'filename': 'inbox/b.md'}]))
        self.assertFalse(check([{'filename': 'inbox/a.md'}], repo='agent-skills'))
        self.assertFalse(check([{'filename': 'wiki/jason.md'}]))
        self.assertFalse(check([{'filename': 'inbox/a.md'}, {'filename': 'wiki/jason.md'}]))
        self.assertFalse(check([{'filename': 'inbox/a.md', 'status': 'modified'}]))
        self.assertFalse(check([{'filename': 'inbox/_template.md'}]))
        self.assertFalse(check([{'filename': 'inbox/README.md'}]))
        self.assertFalse(check([{'filename': 'inbox/sub/a.md'}]))
        self.assertFalse(check([{'filename': 'inbox/a.sh'}]))
        self.assertFalse(check([{'filename': 'inbox/a.md', 'additions': 500}]))
        self.assertFalse(check([{'filename': 'inbox/a.md'}], deletions=1))
        self.assertFalse(check([{'filename': 'inbox/a.md'}], changed_files=150))
        self.assertFalse(check([]))

    def test_pending_id_validation(self):
        with self.assertRaises(hh_gate.Denied):
            hh_gate.load_pending('../../secrets/github')


if __name__ == '__main__':
    unittest.main()

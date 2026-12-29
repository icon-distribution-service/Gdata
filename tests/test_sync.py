import json, os, pathlib, subprocess, sys, tempfile, unittest

SCRIPT = str(pathlib.Path(__file__).resolve().parents[1] / 'scripts' / 'sync.py')

def repo(path, files):
    path.mkdir(parents=True, exist_ok=True)
    if not (path / '.git').exists(): subprocess.run(['git', 'init', '-q', str(path)], check=True)
    for name, body in files.items():
        (path / name).parent.mkdir(parents=True, exist_ok=True)
        (path / name).write_text(body)
    g = ['git', '-C', str(path), '-c', 'user.name=t', '-c', 'user.email=t@t']
    subprocess.run(g + ['add', '-A'], check=True)
    subprocess.run(g + ['commit', '-qm', 'x', '--allow-empty'], check=True)
    for k, v in (('uploadpack.allowFilter', 'true'), ('user.name', 't'), ('user.email', 't@t')):
        subprocess.run(g + ['config', k, v], check=True)

class SyncTest(unittest.TestCase):
    def test_mirror_rewrite_and_additive_update(self):
        t = pathlib.Path(tempfile.mkdtemp())
        up, site = t / 'up', t / 'site'
        repo(up / 'bubbls/ugs-assets.git', {'game/a.js': 'a1', 'other/b.js': 'b', 'my game/d.js': 'd'})
        gone = 'https://cdn.jsdelivr.net/gh/no/such@main/x.js'
        repo(site, {'p.html': '<base href="https://cdn.jsdelivr.net/gh/bubbls/UGS-Assets@main/game/">' + gone, 'sdk.framework': 'https://cdn.jsdelivr.net/gh/bubbls/ugs-assets/my%20game/d.js'})
        env = dict(os.environ, GIT_BASE=f'file://{up}', NO_PUSH='1', MIN_FREE_BYTES='0')
        run = lambda: subprocess.run([sys.executable, SCRIPT], cwd=site, env=env, check=True, capture_output=True)
        run()
        dest = json.loads((site / 'redir.json').read_text())['sources']['bubbls/ugs-assets']
        d = site / dest.strip('/')
        html = (site / 'p.html').read_text()
        self.assertIn(f'gdata@main{dest}game/"', html)
        self.assertIn(f'gdata@main{dest}my%20game/d.js', (site / 'sdk.framework').read_text())
        self.assertIn(gone, html)                       # unreachable source untouched
        self.assertTrue((d / 'game/a.js').exists())
        self.assertFalse((d / 'other/b.js').exists())   # unreferenced not copied
        repo(up / 'bubbls/ugs-assets.git', {'game/a.js': 'a2', 'game/c.js': 'c'})
        run()
        self.assertEqual((d / 'game/a.js').read_text(), 'a2')
        self.assertTrue((d / 'game/c.js').exists())
        self.assertEqual(json.loads((site / 'redir.json').read_text())['sources']['bubbls/ugs-assets'], dest)

if __name__ == '__main__':
    unittest.main()

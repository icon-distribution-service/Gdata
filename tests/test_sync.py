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

class FakeOrg:
    def __init__(self, up):
        self.up, self.repos = up, {7: 'Gdata2'}
    def by_name(self, n):
        if n == 'Gdata': return {'size': 10**8}             # main repo is already full
        return next(({'id': i, 'name': v, 'size': 0} for i, v in self.repos.items() if v == n), None)
    def by_id(self, i): return {'id': int(i), 'name': self.repos[int(i)], 'size': 0}
    def rename(self, old, new):
        i = next(i for i, v in self.repos.items() if v == old)
        self.repos[i] = new
        (self.up / f'{old}.git').rename(self.up / f'{new}.git')

class RotateTest(unittest.TestCase):
    def test_new_source_goes_to_storage_repo_and_links_follow_renames(self):
        t = pathlib.Path(tempfile.mkdtemp())
        up, site = t / 'up', t / 'site'
        repo(up / 'some/src.git', {'a.js': 'a'})
        repo(up / 'icon-distribution-service/Gdata2.git', {'keep.txt': 'k'})
        store = up / 'icon-distribution-service/Gdata2.git'
        subprocess.run(['git', '-C', str(store), 'branch', '-M', 'main'], check=True)
        store.rename(t / 'seed')                                # pushes need a bare repo
        subprocess.run(['git', 'clone', '-q', '--bare', str(t / 'seed'), str(store)], check=True)
        for k in ('uploadpack.allowFilter',):
            subprocess.run(['git', '-C', str(store), 'config', k, 'true'], check=True)
        repo(site, {'p.html': '<script src="https://cdn.jsdelivr.net/gh/some/src@main/a.js"></script>'})
        origin = t / 'origin.git'
        subprocess.run(['git', 'clone', '-q', '--bare', str(site), str(origin)], check=True)
        subprocess.run(['git', '-C', str(site), 'remote', 'add', 'origin', str(origin)], check=True)
        sys.path.insert(0, str(pathlib.Path(SCRIPT).parent))
        import sync
        sync.GIT_BASE, sync.MIN_FREE = f'file://{up}', 0
        org = FakeOrg(up / 'icon-distribution-service')
        os.environ.setdefault('GIT_CONFIG_COUNT', '2')
        os.environ.update(GIT_CONFIG_KEY_0='user.name', GIT_CONFIG_VALUE_0='t',
                          GIT_CONFIG_KEY_1='user.email', GIT_CONFIG_VALUE_1='t@t')
        old = os.getcwd(); os.chdir(site)
        try:
            sync.main(org); first = org.repos[7]
            self.assertIn(f'/{first}@main/distributed/', (site / 'p.html').read_text())
            sync.main(org); second = org.repos[7]
        finally: os.chdir(old)
        self.assertNotEqual(first, second)
        self.assertEqual(len(second), 16)
        self.assertIn(f'/{second}@main/distributed/', (site / 'p.html').read_text())
        redir = json.loads((site / 'redir.json').read_text())
        self.assertEqual(redir['repos']['7']['name'], second)
        self.assertEqual(redir['repos']['7']['sources'], ['some/src'])

if __name__ == '__main__':
    unittest.main()

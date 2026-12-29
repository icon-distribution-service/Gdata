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
        self.up, self.repos, self.next = up, {}, 7
    def by_name(self, n):
        if n.lower() == 'gdata': return {'size': 10**8}     # main repo is already full
        return next(({'id': i, 'name': v, 'size': 0} for i, v in self.repos.items() if v == n), None)
    def by_id(self, i):
        return {'id': int(i), 'name': self.repos[int(i)], 'size': 0} if int(i) in self.repos else None
    def create(self, name):
        subprocess.run(['git', 'init', '-q', '--bare', '-b', 'main', str(self.up / f'{name}.git')], check=True)
        i, self.next = self.next, self.next + 1
        self.repos[i] = name
        return {'id': i}
    def rename(self, old, new):
        i = next(i for i, v in self.repos.items() if v == old)
        self.repos[i] = new
        (self.up / f'{old}.git').rename(self.up / f'{new}.git')

class RotateTest(unittest.TestCase):
    def test_new_source_goes_to_storage_repo_and_links_follow_renames(self):
        t = pathlib.Path(tempfile.mkdtemp())
        up, site = t / 'up', t / 'site'
        repo(up / 'some/src.git', {'a.js': 'a'})
        (up / 'icon-distribution-service').mkdir(parents=True)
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
            os.environ['GITHUB_OUTPUT'] = str(t / 'out')
            sync.main(org); first = org.repos[7]
            self.assertIn('more=true', (t / 'out').read_text())
            os.environ.pop('GITHUB_OUTPUT')
            self.assertIn(f'/{first}@main/distributed/', (site / 'p.html').read_text())
            sync.main(org); second = org.repos[7]
            renamed = (site / 'p.html').read_text()
            del org.repos[7]                                    # repo deleted by hand
            sync.main(org); third = org.repos[8]
            self.assertIn(f'/{third}@main/distributed/', (site / 'p.html').read_text())
            self.assertNotIn(second, (site / 'p.html').read_text())
        finally: os.chdir(old)
        self.assertNotEqual(first, second)
        self.assertEqual(len(second), 16)
        self.assertIn(f'/{second}@main/distributed/', renamed)
        redir = json.loads((site / 'redir.json').read_text())
        self.assertEqual(list(redir['repos']), ['8'])
        self.assertEqual(redir['repos']['8']['sources'], ['some/src'])

class SolidTest(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(pathlib.Path(SCRIPT).parent))
        import sync
        self.sync, self.old = sync, os.getcwd()
        self.t = pathlib.Path(tempfile.mkdtemp())
        os.environ.update(GIT_CONFIG_COUNT='2', GIT_CONFIG_KEY_0='user.name', GIT_CONFIG_VALUE_0='t',
                          GIT_CONFIG_KEY_1='user.email', GIT_CONFIG_VALUE_1='t@t')

    def tearDown(self):
        os.chdir(self.old); os.environ.pop('GITHUB_REPOSITORY', None)
        self.sync.ORG, self.sync.REPO = 'icon-distribution-service', 'gdata'
        self.sync.OLD_OWNERS.clear()

    def test_links_follow_owner_and_repo_rename(self):
        repo(self.t, {'p.html': 'cdn.jsdelivr.net/gh/icon-distribution-service/gdata@main/a '
                                'icon-distribution-service.github.io/gdata/b '
                                'github.com/icon-distribution-service/unrelated'})
        os.chdir(self.t); self.sync.PUSH = False
        os.environ['GITHUB_REPOSITORY'] = 'new-owner/Files'
        redir = {'repos': {}}
        self.sync.identify(redir); self.sync.fix_renamed(redir, ['.'])
        self.assertEqual(pathlib.Path('p.html').read_text(),
            'cdn.jsdelivr.net/gh/new-owner/Files@main/a new-owner.github.io/Files/b '
            'github.com/icon-distribution-service/unrelated')

    def test_push_survives_a_commit_made_during_the_run(self):
        origin, a, b = self.t / 'o.git', self.t / 'a', self.t / 'b'
        repo(self.t / 'seed', {'x': '1'})
        for src, dst, extra in ((self.t / 'seed', origin, ['--bare']), (origin, a, []), (origin, b, [])):
            subprocess.run(['git', 'clone', '-q', *extra, str(src), str(dst)], check=True)
        self.sync.PUSH = True
        for d, name in ((b, 'theirs'), (a, 'ours')):
            (d / name).write_text(name)
            self.sync.commit(name, str(d))
        files = self.sync.git('ls-tree', '--name-only', 'HEAD', cwd=str(origin)).split()
        self.assertEqual(files, ['ours', 'theirs', 'x'])

class PickTest(SolidTest):
    def test_picks_small_games_in_name_order(self):
        base = '<script src="https://cdn.jsdelivr.net/gh/o/{}@main/a.js"></script>'
        repo(self.t, {'10.html': base.format('ten'), '1.html': base.format('one'),
                      'b.html': '<title>Doge Clicker</title>' + base.format('doge'),
                      'big.html': base.format('big')})
        os.chdir(self.t)
        class Org:
            def tree(self, key): return {'a.js': 10**9 if key == 'o/big' else 10}
        pick = self.sync.pick_games
        self.assertEqual(list(pick(Org(), '', 50, 0)), ['o/one', 'o/ten', 'o/doge'])
        self.assertEqual(list(pick(Org(), '1, doge clicker', 50, 0)), ['o/one', 'o/doge'])
        self.assertEqual(list(pick(Org(), '', 50, 1)), ['o/one'])

class ResetTest(SolidTest):
    def test_reset_removes_mirrored_folder_and_restores_links(self):
        repo(self.t, {'p.html': 'https://cdn.jsdelivr.net/gh/icon-distribution-service/gdata@main/distributed/abc/g.js '
                                'https://icon-distribution-service.github.io/gdata/distributed/abc/i.html',
                      'distributed/abc/g.js': 'g', 'keep.js': 'k'})
        os.chdir(self.t); self.sync.PUSH = False
        redir = {'repos': {}, 'sources': {'o/game': '/distributed/abc/'}}
        self.sync.identify(redir)
        self.sync.restore([self.sync.reset(redir)], redir, {}, ['.'])
        self.assertEqual(pathlib.Path('p.html').read_text(),
            'https://cdn.jsdelivr.net/gh/o/game/g.js https://o.github.io/game/i.html')
        self.assertFalse(pathlib.Path('distributed/abc/g.js').exists())
        self.assertTrue(pathlib.Path('keep.js').exists())
        self.assertEqual(redir['sources'], {})

if __name__ == '__main__':
    unittest.main()

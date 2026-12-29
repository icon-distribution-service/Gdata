#!/usr/bin/env python3
"""Mirror third-party asset sources into Gdata (additive only) and repoint URLs.

redir.json maps each source to its generated folder. A URL is rewritten only
once its target really exists here, so a failed source keeps working upstream.
"""
import json, os, re, secrets, shutil, subprocess, tempfile, time
from urllib.parse import unquote
import urllib.request, urllib.error

OWNER, REPO = 'icon-distribution-service', 'gdata'
GIT_BASE = os.environ.get('GIT_BASE', 'https://github.com')
MAX_FILE = 99 * 1024 * 1024                      # GitHub rejects 100 MB
PUSH_BYTES = 800 * 1024**2                       # stay well under GitHub's 2 GB push limit
DEADLINE = time.time() + 60 * int(os.environ.get('MAX_MINUTES', 320))
MIN_FREE = int(os.environ.get('MIN_FREE_BYTES', 3 * 1024**3))  # runner disk headroom
pending = 0
PUSH = os.environ.get('NO_PUSH') != '1'
SOFT = int(os.environ.get('SOFT_BYTES', 5 * 1024**3))   # no new sources past this
HARD = int(os.environ.get('HARD_BYTES', 9 * 1024**3))   # nothing at all past this
ORG = 'icon-distribution-service'                # replaced at run time, see identify()
OLD_OWNERS = set()
SPARSE = ['*' + e for e in ('.html', '.htm', '.js', '.mjs', '.css', '.json', '.xml', '.svg',
                            '.txt', '.framework', '.asset', '.html-a')]
TEXT = ('.html', '.htm', '.js', '.mjs', '.css', '.json', '.xml', '.svg', '.txt',
        '.framework', '.asset', '.html-a')
# source repo -> fixed destination ('' = repo root) or redir.json key
FIXED = {'freebuisness/assets': ('', None), 'freebuisness/html': (None, 'html'),
         'freebuisness/covers': (None, 'covers')}
URL = re.compile(r'''(?:https?:)?//(?:
    (?P<jsd>(?:cdn|fastly|gcore|testingcf)\.jsdelivr\.net/gh|cdn\.statically\.io/gh)/(?P<o1>[\w.-]+)/(?P<r1>[\w.-]+)(?:@(?P<ref1>[\w.-]+))?
  | (?P<raw>raw\.githubusercontent\.com|raw(?:cdn)?\.githack\.com)/(?P<o2>[\w.-]+)/(?P<r2>[\w.-]+)/(?:refs/heads/)?(?P<ref2>[\w.-]+)
  | (?P<o3>[\w-]+)\.github\.io/(?P<r3>[\w.-]+)
  )(?P<path>/[^"'`<>()\s\\?\#]*)?''', re.I | re.X)

def git(*a, cwd='.', inp=None):
    return subprocess.run(['git', *a], cwd=cwd, input=inp, check=True,
                          capture_output=True, text=True).stdout

def load(p, default):
    try:
        with open(p) as f: return json.load(f)
    except (OSError, ValueError): return default

def save(p, obj):
    os.makedirs(os.path.dirname(p) or '.', exist_ok=True)
    with open(p, 'w') as f: json.dump(obj, f, indent=2); f.write('\n')

def parse(m):
    owner = (m['o1'] or m['o2'] or m['o3']).lower()
    repo = (m['r1'] or m['r2'] or m['r3']).lower()
    if owner == OWNER or owner == ORG.lower() or owner in OLD_OWNERS: return None
    ref = m['ref1'] or m['ref2']
    key = f'{owner}/{repo}'
    if ref and ref.lower() not in ('main', 'master', 'head', 'latest') and owner != 'freebuisness':
        key += '@' + ref
    return key, unquote(m['path'] or '').strip('/')

class Org:
    """The few GitHub API calls needed. GH_TOKEN needs Contents and Administration write."""
    def call(self, method, path, body=None):
        req = urllib.request.Request('https://api.github.com' + path, method=method,
            data=json.dumps(body).encode() if body else None,
            headers={'Authorization': 'Bearer ' + os.environ['GH_TOKEN'], 'User-Agent': 'gdata-sync'})
        for attempt in range(5):
            try:
                with urllib.request.urlopen(req, timeout=60) as r: return json.load(r)
            except urllib.error.HTTPError as e:
                if e.code == 404: return None
                if e.code < 500 or attempt == 4: raise
            except urllib.error.URLError:
                if attempt == 4: raise
            time.sleep(2 ** attempt)
    def by_name(self, name): return self.call('GET', f'/repos/{ORG}/{name}')
    def by_id(self, rid): return self.call('GET', f'/repositories/{rid}')
    def tree(self, key):
        """{path: bytes} of a source without downloading it; None if unknown or too big to list."""
        name, _, ref = key.partition('@')
        try: t = self.call('GET', f'/repos/{name}/git/trees/{ref or "HEAD"}?recursive=1')
        except urllib.error.URLError: return None
        if not t or t.get('truncated'): return None
        return {e['path']: e.get('size', 0) for e in t['tree'] if e['type'] == 'blob'}
    def rename(self, old, new): return self.call('PATCH', f'/repos/{ORG}/{old}', {'name': new})
    def create(self, name):
        body = {'name': name, 'private': False}
        return self.call('POST', f'/orgs/{ORG}/repos', body) or self.call('POST', '/user/repos', body)

def identify(redir):
    """Actions reports the current owner/name; remember earlier ones so links can follow."""
    global ORG, REPO
    me = redir.setdefault('identity', {'owner': 'icon-distribution-service', 'repo': 'gdata',
                                       'previous_owners': [], 'previous_repos': []})
    now = os.environ.get('GITHUB_REPOSITORY') or f"{me['owner']}/{me['repo']}"
    for field, value, old in zip(('owner', 'repo'), now.split('/', 1), ('previous_owners', 'previous_repos')):
        if me[field].lower() != value.lower():
            if me[field] not in me[old]: me[old].append(me[field])
            me[old] = [x for x in me[old] if x.lower() != value.lower()]   # renamed back
            me[field] = value
    ORG, REPO = me['owner'], me['repo']
    OLD_OWNERS.clear(); OLD_OWNERS.update(x.lower() for x in me['previous_owners'])

def rotate(org, redir, rename=True):
    """Give every storage repo a new random name. The old one is saved before renaming."""
    plan, gone = [], []
    for rid, r in list(redir['repos'].items()):
        info = org.by_id(rid)
        if not info:
            print(f'repo {rid} ({r["name"]}) is gone; its sources will be re-synced')
            gone.append(redir['repos'].pop(rid)); continue
        for old in (r['name'], info['name']):
            if old not in r['previous']: r['previous'].append(old)
        r['bytes'] = max(r['bytes'], info.get('size', 0) * 1024)
        if rename: plan.append((r, info['name']))
        else: r['name'] = info['name']
    save('redir.json', redir); commit('Record storage repo names before renaming')
    for r, current in plan:
        new = secrets.token_hex(8)
        try: org.rename(current, new)
        except urllib.error.URLError as e: print(f'could not rename {current}: {e}'); new = current
        r['name'] = new
    save('redir.json', redir); commit('Rename storage repos')
    return gone

def restore(gone, redir, state, dirs):
    """A storage repo was deleted: send its links back upstream so they get mirrored again."""
    swaps = []
    for r in gone:
        for key in r['sources']:
            folder = redir['sources'].pop(key, '').strip('/'); state.pop(key, None)
            man = f'.sync/{re.sub(r"[^a-z0-9.-]+", "_", key.lower())}.json'
            if os.path.exists(man): os.remove(man)
            if not folder: continue
            src, _, ref = key.partition('@')
            for name in {r['name'], *r['previous']}:
                swaps.append((f'cdn.jsdelivr.net/gh/{ORG}/{name}@main/{folder}/',
                              f'cdn.jsdelivr.net/gh/{src}{"@" + ref if ref else ""}/'))
                owner, _, project = src.partition('/')
                swaps.append((f'{ORG}.github.io/{name}/{folder}/', f'{owner}.github.io/{project}/'))
                swaps.append((f'raw.githubusercontent.com/{ORG}/{name}/main/{folder}/',
                              f'raw.githubusercontent.com/{src}/{ref or "HEAD"}/'))
    if not swaps: return
    for d in dirs:
        for p in text_files(d):
            old = read(p)
            if not old: continue
            new = old
            for a, b in swaps: new = new.replace(a, b)
            if new != old: write(p, new)
        commit('Send links from deleted storage repos back upstream', d)
    save('redir.json', redir); save('.sync-state.json', state); commit('Forget deleted storage repos')

def clone(name):
    d = tempfile.mkdtemp(prefix='store-')
    git('clone', '-q', '--depth', '1', '--filter=blob:none', '--no-checkout', f'{GIT_BASE}/{ORG}/{name}.git', d)
    git('sparse-checkout', 'set', '--no-cone', *SPARSE, cwd=d)
    if git('ls-remote', '--heads', 'origin', cwd=d): git('checkout', '-q', 'main', cwd=d)
    else: git('symbolic-ref', 'HEAD', 'refs/heads/main', cwd=d)
    for k in ('user.name', 'user.email'):
        git('config', k, git('config', k).strip(), cwd=d)
    return d

def fix_renamed(redir, dirs):
    """Point every link using an earlier owner or repo name at the current one."""
    me, stores = redir['identity'], redir['repos'].values()
    live = {r['name'].lower() for r in stores} | {REPO.lower()}
    names = {n: n for n in live}
    names.update({o.lower(): r['name'] for r in stores for o in r['previous'] if o.lower() not in live})
    names.update({o.lower(): REPO for o in me['previous_repos'] if o.lower() not in live})
    owners = [ORG, *me['previous_owners']]
    if not me['previous_owners'] and all(k == v.lower() for k, v in names.items()): return
    alt = lambda xs: '|'.join(map(re.escape, sorted(xs, key=len, reverse=True)))
    rx = re.compile(rf'(?<![\w-])({alt(owners)})(\.github\.io/|/)({alt(names)})(?![\w-])', re.I)
    def sub(m):
        new = names[m[3].lower()]
        if m[1].lower() == ORG.lower() and m[3].lower() == new.lower(): return m[0]
        return ORG + m[2] + new
    for d in dirs:
        for p in text_files(d):
            old = read(p)
            if not old: continue
            out = rx.sub(sub, old)
            if out != old: write(p, out)
        commit('Update renamed repo links', d)

def write(p, text):
    with open(p, 'w', encoding='utf-8', errors='surrogateescape', newline='') as f: f.write(text)

def text_files(root='.'):
    for p in git('ls-files', '-z', '--cached', '--others', '--exclude-standard', cwd=root).split('\0'):
        if p.lower().endswith(TEXT) and not p.startswith(('.', 'scripts/', 'tests/')) \
           and p != 'redir.json' and os.path.isfile(os.path.join(root, p)):
            yield os.path.join(root, p)

def read(p):
    try:
        with open(p, encoding='utf-8', errors='surrogateescape', newline='') as f: return f.read()
    except OSError: return None

HOSTS = ('jsdelivr', 'githubusercontent', 'githack', 'statically', '.github.io')

def urls_in(text):
    return URL.finditer(text) if any(h in text for h in HOSTS) else ()

def wanted_paths(dirs=('.',)):
    want = {k: set() for k in FIXED}
    for d in dirs:
        for p in text_files(d):
            for m in urls_in(read(p) or ''):
                hit = parse(m)
                if hit: want.setdefault(hit[0], set()).add(hit[1])
    return want

def select(tree, paths):
    """Files under each referenced path. Unknown name (URL prefix) -> its parent folder."""
    if '' in paths: return set(tree)
    dirs = {f[:i] for f in tree for i, c in enumerate(f) if c == '/'}
    out, pre = set(), []
    for p in paths:
        if p in tree: out.add(p)
        elif p in dirs: pre.append(p + '/')
        elif '/' in p and p.rsplit('/', 1)[0] in dirs: pre.append(p.rsplit('/', 1)[0] + '/')
    return out | {f for f in tree if f.startswith(tuple(pre))} if pre else out

def out_of_room():
    return time.time() > DEADLINE or shutil.disk_usage('.').free < MIN_FREE

def push(cwd):
    for attempt in range(5):
        try: return git('push', '-q', 'origin', 'HEAD', cwd=cwd)
        except subprocess.CalledProcessError:
            if attempt == 4: raise
            time.sleep(2 ** attempt)
            branch = git('symbolic-ref', '--short', 'HEAD', cwd=cwd).strip()
            try: git('pull', '-q', '--rebase', '-X', 'theirs', 'origin', branch, cwd=cwd)
            except subprocess.CalledProcessError:
                subprocess.run(['git', 'rebase', '--abort'], cwd=cwd, capture_output=True)

def commit(msg, cwd='.'):
    global pending
    pending = 0
    git('add', '-A', '--sparse', cwd=cwd)
    if subprocess.run(['git', 'diff', '--cached', '--quiet'], cwd=cwd).returncode == 0: return
    git('commit', '-qm', msg, cwd=cwd)
    if PUSH:
        t0 = time.time(); push(cwd); print(f'  pushed in {time.time() - t0:.0f}s: {msg}')
        if os.path.exists(os.path.join(cwd, '.git/info/sparse-checkout')):
            git('sparse-checkout', 'reapply', cwd=cwd)  # drop pushed binaries from disk

def unchanged(key, paths, state):
    """Already synced at the current commit: decided without downloading anything."""
    name, _, ref = key.partition('@')
    old = state.get(key)
    if not old or old[1] != sorted(paths): return False
    if re.fullmatch(r'[0-9a-f]{40}', ref): return old[0] == ref
    try: out = git('ls-remote', f'{GIT_BASE}/{name}.git', ref or 'HEAD')
    except subprocess.CalledProcessError: return False
    return out.split('\t')[0] == old[0]

def mirror(key, dest, paths, state, store='.', room=HARD, whole=True):
    global pending
    if unchanged(key, paths, state): return 0
    name, _, ref = key.partition('@')
    tmp = tempfile.mkdtemp()
    try:
        git('init', '-q', cwd=tmp)
        git('remote', 'add', 'origin', f'{GIT_BASE}/{name}.git', cwd=tmp)
        git('fetch', '-q', '--depth', '1', '--filter=blob:none', 'origin', ref or 'HEAD', cwd=tmp)
        sha = git('rev-parse', 'FETCH_HEAD', cwd=tmp).strip()
        stamp = [sha, sorted(paths)]
        if state.get(key) == stamp: return 0
        tree = {}
        for line in git('ls-tree', '-r', '-z', sha, cwd=tmp).split('\0'):
            if line:
                meta, path = line.split('\t', 1)
                mode, kind, blob = meta.split()
                if kind == 'blob' and mode != '120000': tree[path] = blob
        man_path = f'.sync/{re.sub(r"[^a-z0-9.-]+", "_", key.lower())}.json'
        man = load(man_path, {})
        here = {}
        for line in git('ls-files', '-s', '-z', '--', dest or '.', cwd=store).split('\0'):
            if line:
                meta, path = line.split('\t', 1)
                here[path] = meta.split()[1]
        need = []
        for f in sorted(select(tree, {''} if dest == '' and whole else paths)):
            if dest == '' and (f.startswith(('.', 'scripts/', 'tests/', 'distributed/')) or f == 'redir.json'):
                continue
            if man.get(f) == tree[f]: continue
            if here.get(os.path.join(dest, f)) == tree[f]: man[f] = tree[f]; continue
            need.append(f)
        used, done = 0, True
        for i in range(0, len(need), 200):
            if out_of_room(): done = False; break
            if used >= room: done = False; break
            batch = need[i:i + 200]
            t0 = time.time()
            try: git('-c', 'fetch.negotiationAlgorithm=noop', 'fetch', 'origin', '--no-tags',
                     '--no-write-fetch-head', '--recurse-submodules=no', '--filter=blob:none', '--stdin',
                     cwd=tmp, inp=''.join(tree[f] + '\n' for f in batch))
            except subprocess.CalledProcessError: pass  # checkout below fetches what is missing
            git('--literal-pathspecs', 'checkout', '-q', sha, '--pathspec-from-file=-',
                '--pathspec-file-nul', cwd=tmp, inp='\0'.join(batch))
            print(f'  {key}: {i + len(batch)}/{len(need)} files, download {time.time() - t0:.0f}s')
            for f in batch:
                src, out = os.path.join(tmp, f), os.path.join(store, dest, f)
                size = os.path.getsize(src)
                if size > MAX_FILE: print(f'  too large, left upstream: {key}/{f}'); continue
                if used + size > room: done = False; print(f'  repo full, rest left upstream: {key}'); break
                os.makedirs(os.path.dirname(out) or '.', exist_ok=True)
                shutil.copyfile(src, out)
                man[f] = tree[f]; used += size; pending += size
                if pending >= PUSH_BYTES:
                    save(man_path, man); commit(f'Sync {key} (part)', store)
        save(man_path, man)
        if done: state[key] = stamp
        return used
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def rewrite(sources, complete, dirs):
    """sources: key -> (folder, repo name, repo directory)."""
    index = {}
    for _, _, d in sources.values():
        if d not in index:
            files = set(git('ls-files', '-z', cwd=d).split('\0'))   # index, so sparse files count
            index[d] = files, {f[:i] for f in files for i, c in enumerate(f) if c == '/'}
    def sub(m):
        hit = parse(m)
        if not hit or hit[0] not in sources: return m[0]
        key, path = hit
        dest, repo, d = sources[key]
        files, folders = index[d]
        local = os.path.join(dest, path).rstrip('/')
        # Not mirrored (skipped, too large, or missing) -> leave the original URL.
        if not (local in files or (local in folders and path in complete.get(key, ()))):
            if path or path not in complete.get(key, ()): return m[0]
        orig = (m['path'] or '').strip('/')            # keep %20 etc. as written
        tail = os.path.join(dest, orig) if orig else dest
        if (m['path'] or '').endswith('/') and tail and not tail.endswith('/'): tail += '/'
        jsd = f'https://cdn.jsdelivr.net/gh/{ORG}/{repo}@main/{tail}'
        if m['jsd']: return jsd
        if m['raw']: return f'https://raw.githubusercontent.com/{ORG}/{repo}/main/{tail}'
        if repo == REPO: return f'https://{ORG}.github.io/{REPO}/{tail}'
        # Storage repos have no Pages site; jsDelivr serves assets but not web pages.
        return m[0] if local in folders or local.endswith(('.html', '.htm')) else jsd
    for root in dirs:
        n = 0
        for p in text_files(root):
            old = read(p)
            if old is None or not any(h in old for h in HOSTS): continue
            new = URL.sub(sub, old)
            if new != old: write(p, new); n += 1
        print('rewrote', n, 'files')
        commit('Point URLs at Gdata folders', root)

def pick_games(org, terms, max_mb, limit):
    """HTML pages in name order that match and fit the size; returns their sources in that order."""
    norm = lambda t: re.sub(r'[^a-z0-9]', '', t.lower())
    natural = lambda p: [int(x) if x.isdigit() else x for x in re.split(r'(\d+)', os.path.basename(p).lower())]
    terms = [norm(t) for t in terms.split(',') if norm(t)]
    want, trees, count = {}, {}, 0
    for p in sorted((p for p in text_files() if p.lower().endswith(('.html', '.htm'))), key=natural):
        if limit and count >= limit: break
        text = read(p) or ''
        title = re.search(r'<title>(.*?)</title>', text, re.I | re.S)
        names = [norm(os.path.splitext(os.path.basename(p))[0]), norm(title[1] if title else '')]
        # Numbers must match exactly, so "1" does not pick 10 or 2048-1.
        if terms and not any(t == n or (not t.isdigit() and t in n) for t in terms for n in names): continue
        refs = {}
        for m in urls_in(text):
            hit = parse(m)
            if hit: refs.setdefault(hit[0], set()).add(hit[1])
        if not refs: continue
        if max_mb:
            total = 0
            for key, paths in refs.items():
                if key not in trees: trees[key] = org.tree(key)
                if trees[key] is None: total = None; break
                total += sum(trees[key][f] for f in select(trees[key], paths))
            if total is None or total > max_mb * 1024**2: continue
        count += 1
        print(f'picked {p}')
        for key, paths in refs.items(): want.setdefault(key, set()).update(paths)
    return want

def reset(redir):
    """Forget everything mirrored into the main repo; returns it in the shape restore() takes."""
    stored = {k for r in redir['repos'].values() for k in r['sources']}
    keys = [k for k in redir['sources'] if k not in stored and k not in FIXED]
    for key in keys:
        folder = redir['sources'][key].strip('/')
        git('rm', '-r', '-q', '--cached', '--sparse', '--ignore-unmatch', '--', folder)
        shutil.rmtree(folder, ignore_errors=True)
    return {'name': REPO, 'previous': redir['identity']['previous_repos'], 'sources': keys}

def main(org=None, opener=clone):
    org = org or (Org() if os.environ.get('GH_TOKEN') else None)
    redir = load('redir.json', {})
    state = load('.sync-state.json', {})
    ids = redir.setdefault('sources', {})
    repos = redir.setdefault('repos', {})
    size = {'.': 0}
    identify(redir)
    gone = []
    if org:
        gone = rotate(org, redir, os.environ.get('CONTINUE') != 'true')
        size['.'] = (org.by_name(REPO) or {}).get('size', 0) * 1024
    where = {rid: opener(r['name']) for rid, r in repos.items()}
    for rid, d in where.items(): size[d] = repos[rid]['bytes']
    dirs = ['.', *where.values()]
    fix_renamed(redir, dirs)
    if os.environ.get('RESET') == 'true':
        gone.append(reset(redir))
        state.clear(); save('.sync/wanted.json', {})
    restore(gone, redir, state, dirs)
    save('.sync-state.json', state)

    games = os.environ.get('GAMES', '')
    max_mb, limit = int(os.environ.get('MAX_MB') or 0), int(os.environ.get('LIMIT') or 0)
    picking = bool(games or max_mb or limit)
    ok = {}
    want = pick_games(org, games, max_mb, limit) if picking else wanted_paths(dirs)
    order = {k: i for i, k in enumerate(want)}
    before, copied = set(state), 0
    # Keep syncing sources whose URLs were already rewritten on an earlier run.
    for k, v in load('.sync/wanted.json', {}).items(): want.setdefault(k, set()).update(unquote(x) for x in v)
    if picking:                                        # plus the pages and covers themselves
        for k in ('freebuisness/html', 'freebuisness/covers'): want.setdefault(k, set())
    save('.sync/wanted.json', {k: sorted(v) for k, v in sorted(want.items())})
    home = {k: rid for rid, r in repos.items() for k in r['sources']}

    def place(key):
        """(repo id or None for Gdata, directory), creating a repo when all are full."""
        if key in home: return home[key], where[home[key]]
        if key in ids or key in FIXED or size['.'] < SOFT: return None, '.'
        for rid, d in where.items():
            if size[d] < SOFT: return rid, d
        if not org: return None
        name = secrets.token_hex(8)
        rid = str(org.create(name)['id'])
        repos[rid] = {'name': name, 'previous': [], 'bytes': 0, 'sources': []}
        save('redir.json', redir); commit(f'Add storage repo {name}')
        where[rid] = d = opener(name); size[d] = 0; dirs.append(d)
        return rid, d

    # Never-synced first, most-referenced first, so reruns go straight to what is missing.
    for key in sorted(want, key=lambda k: (k in state, order.get(k, -1) if picking else k not in FIXED, -len(want[k]), k)):
        fixed, legacy = FIXED.get(key, (None, None))
        if fixed is not None: dest = fixed
        else:
            route = (redir.get(legacy) if legacy else ids.get(key)) or f'/distributed/{secrets.token_hex(8)}/'
            dest = route.strip('/')
        if out_of_room() and not (key in state and (key in home or key in ids or key in FIXED)): continue
        spot = place(key)
        if not spot: print(f'{key}: no storage repo available'); continue
        rid, d = spot
        name = repos[rid]['name'] if rid else REPO
        if out_of_room():
            if key in state: ok[key] = dest, name, d
            continue
        try: used = mirror(key, dest, want[key], state, d, max(HARD - size[d], 0), whole=not picking)
        except (subprocess.CalledProcessError, OSError) as e:
            print(f'{key}: skipped ({(getattr(e, "stderr", "") or str(e)).strip()[:200]})'); continue
        size[d] += used; copied += used
        if dest:
            if legacy: redir[legacy] = f'/{dest}/'
            else: ids[key] = f'/{dest}/'
        ok[key] = dest, name, d
        if rid:
            repos[rid]['bytes'] = size[d]
            if key not in home: home[key] = rid; repos[rid]['sources'].append(key)
        if used:
            redir['updated'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())
            if d != '.': commit(f'Sync {key}', d)        # content first, then the index
        save('redir.json', redir); save('.sync-state.json', state)
        if used: commit(f'Sync {key}')
    rewrite(ok, {k: want[k] for k in ok if k in state}, dirs)
    commit('Update index')
    left = len(set(want) - set(state))
    print(f'{left} of {len(want)} sources still to sync')
    if left and (copied or set(state) - before) and os.environ.get('GITHUB_OUTPUT'):
        with open(os.environ['GITHUB_OUTPUT'], 'a') as f: f.write('more=true\n')

if __name__ == '__main__':
    main()

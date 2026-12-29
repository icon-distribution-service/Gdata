#!/usr/bin/env python3
"""Mirror third-party asset sources into Gdata (additive only) and repoint URLs.

redir.json maps each source to its generated folder. A URL is rewritten only
once its target really exists here, so a failed source keeps working upstream.
"""
import json, os, re, secrets, shutil, subprocess, tempfile, time

OWNER, REPO = 'icon-distribution-service', 'gdata'
GIT_BASE = os.environ.get('GIT_BASE', 'https://github.com')
MAX_FILE = 99 * 1024 * 1024                      # GitHub rejects 100 MB
MAX_RUN = int(os.environ.get('MAX_RUN_BYTES', 3 * 1024**3 // 2))
PUSH = os.environ.get('NO_PUSH') != '1'
TEXT = ('.html', '.htm', '.js', '.mjs', '.css', '.json', '.xml', '.svg', '.txt')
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
    if owner == OWNER: return None
    ref = m['ref1'] or m['ref2']
    key = f'{owner}/{repo}'
    if ref and ref.lower() not in ('main', 'master', 'head', 'latest') and owner != 'freebuisness':
        key += '@' + ref
    return key, (m['path'] or '').strip('/')

def text_files():
    for p in git('ls-files', '-z', '--cached', '--others', '--exclude-standard').split('\0'):
        if p.lower().endswith(TEXT) and not p.startswith(('.', 'scripts/', 'tests/')) \
           and p != 'redir.json' and os.path.isfile(p):
            yield p

def read(p):
    try:
        with open(p, encoding='utf-8', newline='') as f: return f.read()
    except (OSError, UnicodeDecodeError): return None

HOSTS = ('jsdelivr', 'githubusercontent', 'githack', 'statically', '.github.io')

def urls_in(text):
    return URL.finditer(text) if any(h in text for h in HOSTS) else ()

def wanted_paths():
    want = {k: set() for k in FIXED}
    for p in text_files():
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

def commit(msg):
    git('add', '-A', '--sparse')
    if subprocess.run(['git', 'diff', '--cached', '--quiet']).returncode == 0: return
    git('commit', '-qm', msg)
    if PUSH: git('push', '-q', 'origin', 'HEAD')

def mirror(key, dest, paths, state, budget):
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
        for line in git('ls-files', '-s', '-z', '--', dest or '.').split('\0'):
            if line:
                meta, path = line.split('\t', 1)
                here[path] = meta.split()[1]
        need = []
        for f in sorted(select(tree, {''} if dest == '' else paths)):
            if dest == '' and (f.startswith(('.', 'scripts/', 'tests/', 'distributed/')) or f == 'redir.json'):
                continue
            if man.get(f) == tree[f]: continue
            if here.get(os.path.join(dest, f)) == tree[f]: man[f] = tree[f]; continue
            need.append(f)
        used, done = 0, True
        for i in range(0, len(need), 200):
            if used >= budget: done = False; break
            batch = need[i:i + 200]
            git('--literal-pathspecs', 'checkout', '-q', sha, '--pathspec-from-file=-',
                '--pathspec-file-nul', cwd=tmp, inp='\0'.join(batch))
            for f in batch:
                src, out = os.path.join(tmp, f), os.path.join(dest, f)
                size = os.path.getsize(src)
                if size > MAX_FILE: print(f'  too large, left upstream: {key}/{f}'); continue
                os.makedirs(os.path.dirname(out) or '.', exist_ok=True)
                shutil.copyfile(src, out)
                man[f] = tree[f]; used += size
        save(man_path, man)
        if done: state[key] = stamp
        return used
    finally:
        shutil.rmtree(tmp, ignore_errors=True)

def rewrite(sources):
    def sub(m):
        hit = parse(m)
        if not hit or hit[0] not in sources: return m[0]
        key, path = hit
        dest = sources[key]
        local = os.path.join(dest, path).rstrip('/')
        # Not mirrored (skipped, too large, or missing) -> leave the original URL.
        if not (local in files or (local in dirs and key in complete)):
            if path or key not in complete: return m[0]
        tail = os.path.join(dest, path) if path else dest
        if (m['path'] or '').endswith('/') and tail and not tail.endswith('/'): tail += '/'
        if m['jsd']: return f'https://cdn.jsdelivr.net/gh/{OWNER}/{REPO}@main/{tail}'
        if m['raw']: return f'https://raw.githubusercontent.com/{OWNER}/{REPO}/main/{tail}'
        return f'https://{OWNER}.github.io/{REPO}/{tail}'
    complete = sources.pop('_complete')
    files = set(git('ls-files', '-z').split('\0'))  # index, so sparse files count
    dirs = {f[:i] for f in files for i, c in enumerate(f) if c == '/'}
    n = 0
    for p in text_files():
        old = read(p)
        if old is None or not any(h in old for h in HOSTS): continue
        new = URL.sub(sub, old)
        if new != old:
            with open(p, 'w', encoding='utf-8', newline='') as f: f.write(new)
            n += 1
    print('rewrote', n, 'files')

def main():
    redir = load('redir.json', {})
    state = load('.sync-state.json', {})
    ids = redir.setdefault('sources', {})
    want, budget, ok = wanted_paths(), MAX_RUN, {}
    # Keep syncing sources whose URLs were already rewritten on an earlier run.
    seen = load('.sync/wanted.json', {})
    for k, v in seen.items(): want.setdefault(k, set()).update(v)
    save('.sync/wanted.json', {k: sorted(v) for k, v in sorted(want.items())})
    for key in sorted(want, key=lambda k: (k not in FIXED, k)):
        fixed, legacy = FIXED.get(key, (None, None))
        if fixed is not None: dest = fixed
        else:
            route = (redir.get(legacy) if legacy else ids.get(key)) or f'/distributed/{secrets.token_hex(8)}/'
            dest = route.strip('/')
        if budget <= 0: print('run budget reached; the rest syncs next run'); break
        try: used = mirror(key, dest, want[key], state, budget)
        except (subprocess.CalledProcessError, OSError) as e:
            print(f'{key}: skipped ({(getattr(e, "stderr", "") or str(e)).strip()[:200]})'); continue
        budget -= used
        if dest:
            if legacy: redir[legacy] = f'/{dest}/'
            else: ids[key] = f'/{dest}/'
        ok[key] = dest
        redir['updated'] = time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()) if used else redir.get('updated')
        save('redir.json', redir); save('.sync-state.json', state)
        if used: commit(f'Sync {key}')
    ok['_complete'] = {k: set(want[k]) for k in ok if k != '_complete' and k in state}
    rewrite(ok)
    commit('Point URLs at Gdata folders')

if __name__ == '__main__':
    main()

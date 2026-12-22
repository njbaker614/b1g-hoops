"""One time move of the league into the multiple leagues layout (stage 2, Dec 19 2026).

Run from GitHub: Actions, "Copy league", Run workflow, pick a mode. Modes:
  practice  reads everything and reports what a copy would do. Writes nothing.
  copy      copies every league record into leagues/<id>/... and the shared feed into feed/..., records a
            fingerprint of every record copied, then reads every copy back and compares it field by field with
            the original. Refuses to start if a copy already exists and differs (so it can be rerun safely).
  catchup   after the switch: copies originals that changed after the copy (a lineup saved in the gap),
            only where the copy itself has not changed since. Reports anything changed on both sides.
  rollback  after switching back: copies records that changed in the new place after the copy back to the
            original places, only where the original has not changed since. Reports conflicts.
  members   lists the copied member accounts (short names only, since the Actions log is public). Writes nothing.
  backfill  Stage 3 (Dec 20): fills in each member's team on the member record, each member's My Leagues record
            (users/<uid>), the league's number on the league record, and the next league number in site/settings.
            Only adds missing values; never changes roles or deletes.
  testleague  creates the private test league 0 (Dec 20): only the Site Owner is a member (as commissioner);
            refuses if league 0 already exists.
  invites   Stage 5 (Dec 21): makes the join code record (invites/<league password>) for every league that lacks one.
  spot      gives the creator of one league (--target) a team spot, if he is its commissioner and has no team (Dec 22).
  tidy      in the NEW location only (Dec 19, asked by Nick): removes empty rosters that belong to no current team,
            and the member record of one account (--member, the first letters of its account id) if it has no team.
            The originals are not touched.
Nothing is ever deleted. The originals stay where they are as the backup.

The report lists record paths, counts and field names only, never values (the Actions log is public).
Uses the FIREBASE_SERVICE_ACCOUNT secret, like the League update.
"""
import argparse, datetime as dt, hashlib, json, os, sys

LEAGUE_DOC = {'league/config': 'config/main', 'league/draft': 'config/draft', 'league/links': 'config/links',
              'league/scoring': 'config/scoring', 'secret/league': 'secret/invite'}
FEED_DOC = {'league/curstats': 'feed/curstats', 'league/injuries': 'feed/injuries', 'league/espn': 'feed/espn',
            'league/tips': 'feed/tips'}
LEAGUE_COLS = ['league', 'secret', 'members', 'rosters', 'rounds', 'coachlu', 'changes', 'logos',
               'logopending', 'logoreports', 'logolog']          # copied into the league
SHARED_COLS = ['players', 'profiles', 'contacts', 'meta']        # shared, stay where they are
NEW_COLS = ['leagues', 'feed', 'site']                           # the new layout itself
ADDED = ('role', 'cid')                                          # fields the copy adds to member records
LOG = []
MEMBER = ''
TARGET = ''


def log(*a):
    s = ' '.join(str(x) for x in a)
    LOG.append(s)
    print(s, flush=True)


def canon(d):
    return json.dumps(d, sort_keys=True, separators=(',', ':'), default=str, ensure_ascii=False)


def fp(d):
    return None if d is None else hashlib.sha256(canon(d).encode()).hexdigest()[:20]


def target_of(path, league):
    if path in FEED_DOC:
        return FEED_DOC[path]
    return f'leagues/{league}/' + LEAGUE_DOC.get(path, path)


def source_of(target, league):
    for k, v in FEED_DOC.items():
        if target == v:
            return k
    rest = target[len(f'leagues/{league}/'):]
    for k, v in LEAGUE_DOC.items():
        if rest == v:
            return k
    return rest


# ---------------------------------------------------------------- database access (real or a test file)
class Fake:
    """A stand in for Firestore over a {path: data} dict, for testing on a saved copy of the league."""
    class Snap:
        def __init__(self, path, data):
            self.id = path.split('/')[-1]
            self.path = path
            self._d = data
            self.exists = data is not None

        def to_dict(self):
            return json.loads(json.dumps(self._d)) if self._d is not None else None

    class Ref:
        def __init__(self, db, path):
            self.db, self.path, self.id = db, path, path.split('/')[-1]

        def get(self):
            return Fake.Snap(self.path, self.db.docs.get(self.path))

        def stream(self):
            n = self.path.count('/') + 2
            for p in sorted(self.db.docs):
                if p.startswith(self.path + '/') and p.count('/') + 1 == n:
                    yield Fake.Snap(p, self.db.docs[p])

        def collections(self):
            n = self.path.count('/') + 2
            ids = sorted({p.split('/')[n - 1] for p in self.db.docs if p.startswith(self.path + '/') and p.count('/') + 1 > n})
            return [Fake.Ref(self.db, f'{self.path}/{i}') for i in ids]

        def delete(self):
            self.db.docs.pop(self.path, None)
            self.db.writes += 1

        def set(self, data, merge=False):
            self.db.docs[self.path] = {**(self.db.docs.get(self.path) or {}), **data} if merge else json.loads(json.dumps(data))
            self.db.writes += 1

    class Batch:
        def __init__(self):
            self.ops = []

        def set(self, ref, data):
            self.ops.append((ref, data))

        def commit(self):
            for ref, data in self.ops:
                ref.set(data)

    def __init__(self, docs):
        self.docs, self.writes = docs, 0

    def collections(self):
        return [Fake.Ref(self, c) for c in sorted({p.split('/')[0] for p in self.docs})]

    def collection(self, p):
        return Fake.Ref(self, p)

    def document(self, p):
        return Fake.Ref(self, p)

    def batch(self):
        return Fake.Batch()

    def get_all(self, refs):
        return [r.get() for r in refs]


def client(fake):
    if fake:
        return Fake(json.load(open(fake)))
    import firebase_admin
    from firebase_admin import credentials, firestore
    raw = os.environ.get('FIREBASE_SERVICE_ACCOUNT', '').strip()
    if not raw:
        sys.exit('FIREBASE_SERVICE_ACCOUNT secret is missing.')
    firebase_admin.initialize_app(credentials.Certificate(json.loads(raw)))
    return firestore.client()


def read_many(db, paths):
    out = {}
    paths = list(paths)
    for i in range(0, len(paths), 200):
        for s in db.get_all([db.document(p) for p in paths[i:i + 200]]):
            out[s.reference.path if hasattr(s, 'reference') else s.path] = s.to_dict() if s.exists else None
    return out


def write_many(db, items):
    """items: [(path, data)]; plain set (not merge), in batches."""
    b, n, size = db.batch(), 0, 0
    for path, data in items:
        b.set(db.document(path), data)
        n += 1
        size += len(canon(data))
        if n >= 100 or size > 4_000_000:
            b.commit()
            b, n, size = db.batch(), 0, 0
    if n:
        b.commit()


# ---------------------------------------------------------------- the plan
def read_legacy(db):
    docs, unknown = {}, {}
    for c in db.collections():
        cid = c.id
        if cid in NEW_COLS:
            continue
        rows = {f'{cid}/{d.id}': d.to_dict() for d in db.collection(cid).stream()}
        if cid in LEAGUE_COLS or cid in SHARED_COLS:
            docs.update(rows)
        else:
            unknown[cid] = len(rows)
    return docs, unknown


def plan(legacy, league, now_iso):
    """Every record the copy writes: {target path: (source path or None, data)}."""
    out = {}
    admins = list(((legacy.get('meta/admins') or {}).get('uids')) or [])
    links = ((legacy.get('league/links') or {}).get('map')) or {}
    by_uid = {u: c for c, u in links.items()}
    coach_ids = {c.get('id') for c in ((legacy.get('league/config') or {}).get('coaches') or []) if isinstance(c, dict)}
    for path, data in legacy.items():
        col = path.split('/')[0]
        if col not in LEAGUE_COLS:
            continue
        doc = dict(data or {})
        if col == 'members':
            uid = path.split('/', 1)[1]
            doc['role'] = 'commissioner' if uid in admins else 'coach'
            cid = by_uid.get(uid) or (('j_' + uid) if ('j_' + uid) in coach_ids else '')
            if cid:
                doc['cid'] = cid
        out[target_of(path, league)] = (path, doc)
    for uid in admins:  # the commissioner may never have needed a member record
        t = f'leagues/{league}/members/{uid}'
        if t not in out:
            name = ((legacy.get(f'profiles/{uid}') or {}).get('name')) or ''
            doc = {'name': name, 'role': 'commissioner', 'ts': int(dt.datetime.now().timestamp() * 1000), 'migrated': True}
            cid = by_uid.get(uid) or (('j_' + uid) if ('j_' + uid) in coach_ids else '')
            if cid:
                doc['cid'] = cid
            out[t] = (None, doc)
    cfg = legacy.get('league/config') or {}
    out[f'leagues/{league}'] = (None, {'name': cfg.get('name') or league, 'season': '2026-27', 'createdAt': now_iso,
                                        'createdBy': admins[0] if admins else '', 'migratedFrom': 'original layout'})
    out['site/settings'] = (None, {'owners': admins, 'allowAnyoneToCreate': False, 'createdAt': now_iso})
    return out, admins


def strip_added(src, tgt):
    """A member copy minus the fields the copy added, for comparing with the original."""
    if tgt is None:
        return None
    t = dict(tgt)
    for k in ADDED:
        if k not in (src or {}):
            t.pop(k, None)
    return t


def field_diff(a, b):
    a, b = a or {}, b or {}
    return sorted(k for k in set(a) | set(b) if canon(a.get(k)) != canon(b.get(k)))


# ---------------------------------------------------------------- modes
def summary_counts(pl):
    cnt = {}
    for t in pl:
        parts = t.split('/')
        key = parts[0] if parts[0] != 'leagues' else ('/'.join(parts[:3]) if len(parts) > 2 else 'leagues')
        cnt[key] = cnt.get(key, 0) + 1
    return cnt


def run(db, mode, league):
    now_iso = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    rec_path = f'leagues/{league}/_migration/copy'
    if mode == 'members':
        return members_report(db, league)
    if mode == 'tidy':
        return tidy(db, league, MEMBER)
    if mode == 'spot':
        return creator_spot(db, TARGET)
    if mode == 'invites':
        return make_invites(db)
    if mode == 'testleague':
        return create_test_league(db)
    if mode == 'backfill':
        return backfill(db, league, '1')
    legacy, unknown = read_legacy(db)
    log(f'Mode: {mode}. League id: {league}. Original records read: {len(legacy)}.')
    for c, n in unknown.items():
        log(f'NOTE: collection "{c}" ({n} records) is not part of the league layout and is left as is.')
    pl, admins = plan(legacy, league, now_iso)
    big = [t for t, (_, d) in pl.items() if len(canon(d)) > 900_000]
    for t in big:
        log(f'WARNING: {t} is close to the 1 MiB record limit.')
    rec = (db.document(rec_path).get().to_dict() or None)

    if mode in ('practice', 'copy'):
        cur = read_many(db, list(pl) + [rec_path])
        exist_same = [t for t in pl if cur.get(t) is not None and canon(cur[t]) == canon(pl[t][1])]
        exist_diff = [t for t in pl if cur.get(t) is not None and canon(cur[t]) != canon(pl[t][1])
                      and t not in (f'leagues/{league}', 'site/settings')
                      and not (pl[t][0] is None and t.startswith(f'leagues/{league}/members/'))]
        roles = {}
        for t, (s, d) in pl.items():
            if t.startswith(f'leagues/{league}/members/'):
                roles[d['role']] = roles.get(d['role'], 0) + 1
        log(f'Site Owner accounts (from the commissioner list): {len(admins)}.')
        log('Members to copy: ' + ', '.join(f'{n} {r}' for r, n in sorted(roles.items())) + '.')
        log('Records the copy writes, by place: ' + ', '.join(f'{k} {v}' for k, v in sorted(summary_counts(pl).items())) + '.')
        unmapped = [s for t, (s, _) in pl.items() if s and s.startswith('league/') and s not in LEAGUE_DOC and s not in FEED_DOC]
        for s in unmapped:
            log(f'NOTE: {s} is not a known setup record; it is copied to {target_of(s, league)}.')
        log(f'Already copied and identical: {len(exist_same)}. Already copied but different: {len(exist_diff)}.')
        for t in exist_diff[:30]:
            log(f'  different: {t} (fields: {", ".join(field_diff(cur[t], pl[t][1]))})')
        if mode == 'practice':
            log('Practice run: nothing was written.')
            return True
        if exist_diff:
            log('STOPPED: some copies already exist and differ from the originals. Nothing was written. '
                'If the site has already switched, use catchup instead.')
            return False
        if rec and rec.get('switched'):
            log('STOPPED: this league is marked as switched. Use catchup instead. Nothing was written.')
            return False
        keep = {t: d for t, (s, d) in pl.items()}
        # keep the existing league and site records if present (a rerun must not reset them)
        for t, (s, d) in pl.items():
            if s is None and cur.get(t) is not None:   # records the copy creates (league, site, a commissioner's member record)
                keep[t] = cur[t]
        todo = [(t, d) for t, d in keep.items() if canon(cur.get(t)) != canon(d)]
        write_many(db, todo)
        record = {'at': now_iso, 'league': league,
                  'src': {s: fp(legacy[s]) for t, (s, d) in pl.items() if s},
                  'tgt': {t: fp(d) for t, d in keep.items()},
                  'map': {s: t for t, (s, d) in pl.items() if s}}
        db.document(rec_path).set(record)
        log(f'Copied {len(todo)} records ({len(keep) - len(todo)} were already copied and identical).')
        return verify(db, pl, legacy, league)

    if not rec:
        log('STOPPED: no copy record found. Run copy first.')
        return False

    if mode == 'catchup':
        tg = read_many(db, list(pl))
        did, conflicts, gone = [], [], []
        for s in [p for p in rec['src'] if p not in legacy]:
            gone.append(s)
        for t, (s, d) in pl.items():
            if not s:
                continue
            src_then = rec['src'].get(s)
            if src_then == fp(legacy[s]):
                continue                                   # original unchanged since the copy
            tgt_then = rec['tgt'].get(t)
            tgt_now = fp(tg.get(t))
            if tgt_now == tgt_then or (tgt_then is None and tg.get(t) is None):
                did.append((t, s, d))
            else:
                conflicts.append((t, s))
        write_many(db, [(t, d) for t, s, d in did])
        for t, s, d in did:
            rec['src'][s] = fp(legacy[s])
            rec['tgt'][t] = fp(d)
            rec['map'][s] = t
            log(f'  caught up: {s} -> {t}')
        for t, s in conflicts:
            log(f'  CONFLICT (changed in both places, left alone): {s} and {t} '
                f'(fields: {", ".join(field_diff(strip_added(legacy[s], tg.get(t)), legacy[s]))})')
        for s in gone:
            log(f'  NOTE: {s} no longer exists in the original place (nothing deleted anywhere).')
        rec['caughtUpAt'] = now_iso
        rec['switched'] = True
        db.document(rec_path).set(rec)
        log(f'Catch up: {len(did)} records copied, {len(conflicts)} conflicts.')
        return not conflicts

    if mode == 'rollback':
        # everything in the new place now (league collections and the shared feed)
        newdocs = {}
        for c in db.document(f'leagues/{league}').collections():
            if c.id == '_migration':
                continue
            for d in c.stream():
                newdocs[f'leagues/{league}/{c.id}/{d.id}'] = d.to_dict()
        for d in db.collection('feed').stream():
            newdocs[f'feed/{d.id}'] = d.to_dict()
        did, conflicts = [], []
        for t, data in newdocs.items():
            if rec['tgt'].get(t) == fp(data):
                continue                                   # unchanged since the copy
            s = source_of(t, league)
            if rec['src'].get(s) == fp(legacy.get(s)) or (s not in rec['src'] and s not in legacy):
                back = dict(data)
                if s.startswith('members/'):
                    back = {k: v for k, v in back.items() if k not in ADDED or k in (legacy.get(s) or {})}
                did.append((s, back, t))
            else:
                conflicts.append((t, s))
        write_many(db, [(s, d) for s, d, t in did])
        for s, d, t in did:
            log(f'  copied back: {t} -> {s}')
        for t, s in conflicts:
            log(f'  CONFLICT (changed in both places, left alone): {t} and {s}')
        rec['rolledBackAt'] = now_iso
        rec['switched'] = False
        db.document(rec_path).set(rec)
        log(f'Rollback: {len(did)} records copied back, {len(conflicts)} conflicts.')
        return not conflicts

    log(f'Unknown mode {mode}')
    return False


def short(name):
    """First name and last initial (the log is public): 'Nick Baker' -> 'Nick B.', 'jo@x.com' -> 'j... (email)'."""
    name = (name or '').strip()
    if not name:
        return '(no name)'
    if '@' in name:
        return name[0] + '... (email address as name)'
    parts = name.split()
    return parts[0] if len(parts) == 1 else f'{parts[0]} {parts[-1][0]}.'


def members_report(db, league):
    base = f'leagues/{league}'
    cfg = db.document(f'{base}/config/main').get().to_dict() or {}
    teams = {c.get('id'): c for c in (cfg.get('coaches') or []) if isinstance(c, dict)}
    links = ((db.document(f'{base}/config/links').get().to_dict() or {}).get('map')) or {}
    mem = {d.id: d.to_dict() for d in db.collection(f'{base}/members').stream()}
    lu = {d.id: d.to_dict() for d in db.collection(f'{base}/coachlu').stream()}
    prof = read_many(db, [f'profiles/{u}' for u in mem])
    log(f'League has {len(teams)} teams and {len(mem)} member accounts.')
    used = set()
    rows = []
    for uid, m in mem.items():
        cid = m.get('cid') or ''
        claim = (lu.get(uid) or {}).get('cid') or ''
        t = cid or claim
        used.add(t)
        tm = teams.get(t) or {}
        nm = m.get('name') or (prof.get(f'profiles/{uid}') or {}).get('name') or ''
        when = dt.datetime.fromtimestamp(m['ts'] / 1000).strftime('%b %-d') if isinstance(m.get('ts'), (int, float)) and m['ts'] > 1e11 else '?'
        how = 'team linked' if cid else ('team claimed, not yet linked' if claim else 'NO TEAM')
        rows.append((0 if m.get('role') == 'commissioner' else 1, short(nm), m.get('role', 'coach'), tm.get('team') or '-', short(tm.get('name')) if tm else '-', how, when, uid[:4]))
    for i, r in enumerate(sorted(rows), 1):
        log(f'{i}. {r[1]} | {r[2]} | team: {r[3]} (coach on team list: {r[4]}) | {r[5]} | joined {r[6]} | account starts {r[7]}')
    for c, tm in teams.items():
        if c not in used:
            log(f'Team with no member account: {tm.get("team")} (coach on team list: {short(tm.get("name"))})')
    # rosters: which belong to a current team
    cur = dict(teams)
    for u, d in lu.items():
        if d and d.get('join') and d.get('cid') == 'j_' + u:
            cur['j_' + u] = {'team': (d.get('join') or {}).get('team') if isinstance(d.get('join'), dict) else d.get('team'), 'name': d.get('name') or (mem.get(u) or {}).get('name')}
    ros = {d.id: d.to_dict() for d in db.collection(f'{base}/rosters').stream()}
    log(f'Rosters: {len(ros)} records; current teams: {len(cur)}.')
    for rid, r in sorted(ros.items(), key=lambda x: (x[0] not in cur, x[0])):
        n = len(r.get('starters') or []) + len(r.get('reserves') or [])
        ts = r.get('ts') or r.get('updatedAt') or r.get('at')
        when = dt.datetime.fromtimestamp(ts / 1000).strftime('%b %-d') if isinstance(ts, (int, float)) and ts > 1e11 else '?'
        owner = cur.get(rid)
        who = f'current team of {short((owner or {}).get("name"))}' if owner else (
            f'old record of {short((mem.get(rid[2:]) or {}).get("name"))} ({"member" if rid[2:] in mem else "not a member"})' if rid.startswith('j_') else 'not a current team')
        log(f'  {rid[:10]:10} | {who} | {n} players | fields: {", ".join(sorted(r))[:80]} | saved {when}')
    return True


def tidy(db, league, member):
    base = f'leagues/{league}'
    cfg = db.document(f'{base}/config/main').get().to_dict() or {}
    cur = {c.get('id') for c in (cfg.get('coaches') or []) if isinstance(c, dict)}
    links = ((db.document(f'{base}/config/links').get().to_dict() or {}).get('map')) or {}
    cur |= set(links)
    lu = {d.id: d.to_dict() for d in db.collection(f'{base}/coachlu').stream()}
    cur |= {'j_' + u for u, d in lu.items() if d and d.get('join') and d.get('cid') == 'j_' + u}
    ros = {d.id: d.to_dict() for d in db.collection(f'{base}/rosters').stream()}
    gone = [r for r, d in ros.items() if r not in cur and not (d.get('starters') or d.get('reserves') or d.get('off') or d.get('def'))]
    keep_nonempty = [r for r in ros if r not in cur and r not in gone]
    log(f'Current teams: {len(cur)}. Rosters: {len(ros)}. Empty leftovers to remove: {len(gone)}.')
    for r in keep_nonempty:
        log(f'  NOTE: {r[:10]} is not a current team but has players, so it is kept.')
    mem = {d.id: d.to_dict() for d in db.collection(f'{base}/members').stream()}
    rm = []
    if member:
        hits = [u for u in mem if u.startswith(member)]
        if len(hits) != 1:
            log(f'STOPPED: account "{member}" matches {len(hits)} members (needs exactly 1). Nothing removed.')
            return False
        u = hits[0]
        m = mem[u]
        has_team = ('j_' + u) in cur or u in links.values() or m.get('cid')
        if m.get('role') != 'coach' or has_team:
            log(f'STOPPED: account {u[:4]} is a {m.get("role")} or has a team; not removing it. Nothing removed.')
            return False
        rm.append(u)
    for r in gone:
        db.document(f'{base}/rosters/{r}').delete()
        log(f'  removed empty roster {r}')
    for u in rm:
        db.document(f'{base}/members/{u}').delete()
        log(f'  removed member {short(mem[u].get("name"))} (account starts {u[:4]})')
    left = len(list(db.collection(f'{base}/rosters').stream())), len(list(db.collection(f'{base}/members').stream()))
    log(f'Now in the new location: {left[0]} rosters, {left[1]} members. Originals unchanged.')
    return True


def backfill(db, league, num):
    base = f'leagues/{league}'
    lu = {d.id: d.to_dict() for d in db.collection(f'{base}/coachlu').stream()}
    links = ((db.document(f'{base}/config/links').get().to_dict() or {}).get('map')) or {}
    by_uid = {u: c for c, u in links.items()}
    mem = {d.id: d.to_dict() for d in db.collection(f'{base}/members').stream()}
    users = read_many(db, [f'users/{u}' for u in mem])
    now = int(dt.datetime.now().timestamp() * 1000)
    todo = []
    for u, m in mem.items():
        cid = by_uid.get(u) or ((lu.get(u) or {}).get('cid') if ((lu.get(u) or {}).get('join') and (lu.get(u) or {}).get('cid') == 'j_' + u) else '')
        if cid and not m.get('cid'):
            todo.append((f'{base}/members/{u}', {**m, 'cid': cid}, f'team on member record of {short(m.get("name"))}'))
        ud = users.get(f'users/{u}') or {}
        if league not in (ud.get('leagues') or {}):
            todo.append((f'users/{u}', {**ud, 'leagues': {**(ud.get('leagues') or {}), league: {'num': num, 'at': m.get('ts') or now}}},
                         f'My Leagues record of {short(m.get("name"))}'))
    lg = db.document(base).get().to_dict() or {}
    if str(lg.get('number', '')) != num:
        todo.append((base, {**lg, 'number': num}, f'league number {num} on the league record'))
    st = db.document('site/settings').get().to_dict() or {}
    nxt = max(int(st.get('nextLeague') or 0), int(num) + 1)
    if st.get('nextLeague') != nxt:
        todo.append(('site/settings', {**st, 'nextLeague': nxt}, f'next league number {nxt} in site settings'))
    write_many(db, [(p, d) for p, d, _ in todo])
    for _, _, what in todo:
        log(f'  filled in: {what}')
    log(f'Backfill: {len(todo)} records updated ({len(mem)} members checked).')
    return True


def create_test_league(db):
    import secrets
    if db.document('leagues/0').get().exists:
        log('STOPPED: league 0 already exists. Nothing written.')
        return False
    owners = ((db.document('site/settings').get().to_dict() or {}).get('owners')) or []
    if not owners:
        log('STOPPED: no Site Owner in site/settings. Nothing written.')
        return False
    uid = owners[0]
    name = ((db.document(f'profiles/{uid}').get().to_dict() or {}).get('name')) or 'Site Owner'
    now = int(dt.datetime.now().timestamp() * 1000)
    iso = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    ud = db.document(f'users/{uid}').get().to_dict() or {}
    items = [
        ('leagues/0', {'name': 'B1G Test League', 'number': '0', 'season': '2026-27', 'test': True, 'createdAt': iso, 'createdBy': uid}),
        ('leagues/0/config/main', {'name': 'B1G Test League', 'coaches': [], 'expected': 0}),
        (f'leagues/0/members/{uid}', {'name': name, 'role': 'commissioner', 'ts': now, 'createdWithLeague': True}),
        ('leagues/0/secret/invite', {'code': 'test' + secrets.token_hex(4), 'updatedAt': now, 'by': uid}),
        (f'users/{uid}', {**ud, 'leagues': {**(ud.get('leagues') or {}), '0': {'num': '0', 'at': now}}}),
    ]
    write_many(db, items)
    for p, _ in items:
        log(f'  created {p.replace(uid, uid[:4] + "...")}')
    log(f'Test league 0 created with {short(name)} as its commissioner. Address: /b1g-hoops/0/home')
    return True


def make_invites(db):
    n = 0
    for d in db.collection('leagues').stream():
        L, info = d.id, d.to_dict() or {}
        sec = db.document(f'leagues/{L}/secret/invite').get().to_dict() or {}
        orig = str(sec.get('code') or '').strip()
        code = orig.lower()
        if not code:
            log(f'  league {L}: no league password yet, skipped')
            continue
        num = str(info.get('number') or ('1' if L == 'b1g-hoops-2026' else L))
        cur = db.document(f'invites/{code}').get().to_dict()
        if cur and cur.get('league') != L:
            log(f'  league {L}: its password is also used by league {cur.get("league")}; change one of them')
            continue
        if cur:
            log(f'  league {L}: join code record already there')
            continue
        db.document(f'invites/{code}').set({'league': L, 'num': num, 'code': orig})
        n += 1
        log(f'  league {L}: join code record made (league number {num})')
    log(f'Join codes: {n} records made.')
    return True


def creator_spot(db, L):
    base = f'leagues/{L}'
    get = lambda p: db.document(p).get().to_dict() or {}
    uid = get(base).get('createdBy') or ''
    m = get(f'{base}/members/{uid}') if uid else {}
    if m.get('role') != 'commissioner':
        log(f'STOPPED: the creator of league {L} is not its commissioner. Nothing written.')
        return False
    cfg, lu = get(f'{base}/config/main'), {d.id: d.to_dict() or {} for d in db.collection(f'{base}/coachlu').stream()}
    joined = [u for u, d in lu.items() if d.get('join') and d.get('cid') == 'j_' + u]
    if uid in joined or uid in (get(f'{base}/config/links').get('map') or {}).values():
        log(f'League {L}: the creator already has a team. Nothing written.')
        return True
    if get(f'{base}/config/draft').get('picks'):
        log(f'STOPPED: the draft in league {L} has started. Nothing written.')
        return False
    size, used = int(cfg.get('expected') or 0) or 8, len(cfg.get('coaches') or []) + len(joined)
    if used >= size:
        log(f'STOPPED: league {L} is full. Nothing written.')
        return False
    one = 'leagues/b1g-hoops-2026'  # his names in league 1, if he has a team there
    cid1 = next((c for c, u in (get(f'{one}/config/links').get('map') or {}).items() if u == uid), '')
    c1 = next((c for c in get(f'{one}/config/main').get('coaches') or [] if c.get('id') == cid1), {})
    l1 = get(f'{one}/coachlu/{uid}')
    name = l1.get('name') or c1.get('name') or m.get('name') or ''
    team = l1.get('team') or c1.get('team') or ((name.split() or ['My'])[0] + "'s Team")
    now = int(dt.datetime.now().timestamp() * 1000)
    write_many(db, [(f'{base}/coachlu/{uid}', {**lu.get(uid, {}), 'join': True, 'cid': 'j_' + uid, 'name': name[:40], 'team': team[:40], 'claimedAt': now, 'hist': []}),
                    (f'{base}/members/{uid}', {**m, 'cid': 'j_' + uid})])
    log(f'League {L}: {short(name)} now has a team ({team}). {used + 1} of {size} spots filled.')
    return True


def verify(db, pl, legacy, league):
    got = read_many(db, list(pl))
    bad = []
    for t, (s, d) in pl.items():
        g = got.get(t)
        if g is None:
            bad.append((t, ['missing']))
            continue
        if s:  # a copied record: must match the original field by field (member records may add role and cid)
            want = legacy[s]
            have = strip_added(want, g) if s.startswith('members/') else g
            diff = field_diff(have, want)
            if diff:
                bad.append((t, diff))
            if s.startswith('members/') and g.get('role') not in ('coach', 'commissioner'):
                bad.append((t, ['role']))
    checked = len(pl)
    if bad:
        log(f'CHECK FAILED: {len(bad)} of {checked} records differ.')
        for t, diff in bad[:50]:
            log(f'  {t}: {", ".join(diff)}')
        return False
    log(f'Check passed: all {checked} records read back and match the originals field by field.')
    return True


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--mode', required=True, choices=['practice', 'copy', 'catchup', 'rollback', 'members', 'tidy', 'backfill', 'testleague', 'invites', 'spot'])
    ap.add_argument('--league', default='b1g-hoops-2026')
    ap.add_argument('--fake', help='test: read and write this {path: data} JSON file instead of Firebase')
    ap.add_argument('--fake-out', help='test: save the fake database here afterwards')
    ap.add_argument('--member', default='', help='tidy: first letters of the account id of a member to remove')
    ap.add_argument('--target', default='', help='spot: the league id')
    a = ap.parse_args()
    global MEMBER, TARGET
    MEMBER, TARGET = a.member.strip(), a.target.strip()
    if a.mode == 'spot' and not TARGET:
        ap.error('spot needs --target')
    db = client(a.fake)
    ok = run(db, a.mode, a.league)
    if a.fake and a.fake_out:
        json.dump(db.docs, open(a.fake_out, 'w'))
    summ = os.environ.get('GITHUB_STEP_SUMMARY')
    if summ:
        with open(summ, 'a') as f:
            f.write(f'### Copy league: {a.mode}\n\n' + '\n'.join('- ' + x for x in LOG) + '\n')
    sys.exit(0 if ok else 1)


if __name__ == '__main__':
    main()

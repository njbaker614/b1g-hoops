#!/usr/bin/env python3
"""Daily website update for the B1G Hoops fantasy league.

Runs on GitHub Actions (see .github/workflows/daily-update.yml) and writes to the league's
Firebase database with the service account key stored in the FIREBASE_SERVICE_ACCOUNT secret.

Each run:
  1. Reads the league from Firebase (config, rosters, rounds, coach lineups, added players).
  2. Downloads this season's ESPN box scores and schedule from the sportsdataverse hoopR data
     (updated several times a day on GitHub).
  3. Loads the hub page (index.html) in a headless browser so rounds, lock times, lineups and
     player ids come from the hub's own code.
  4. Writes:
     - league/tips       tip times for games in the next 14 days that have none (never changes a time)
     - rounds/rN         locks a round's lineups once its first tip has passed, then fills box score
                         lines for lineup players and team units after each game (never overwrites)
     - league/curstats   season to date fantasy points per game, games started, minutes, team scores
     - league/injuries   from the Covers college basketball injury report (read every run), keeping
                         the commissioner's manual entries (feed/injuries.json is the fallback if Covers fails)
Nothing is written when nothing changed. Use --dry-run to print the writes instead.

Lock watch (--lock-watch MINUTES, run by .github/workflows/lock-watch.yml): if a round's first tip is
within MINUTES, waits until that tip, reloads the league and records the round's lineups right away,
so the lock is saved within seconds of the tip instead of at the next hourly run.
"""
import argparse, datetime as dt, io, json, os, re, sys, time, unicodedata, urllib.error, urllib.parse, urllib.request
from zoneinfo import ZoneInfo

import pandas as pd

ET = ZoneInfo('America/New_York')
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BASE = 'https://njbaker614.github.io/b1g-hoops/'
HOOPR = 'https://raw.githubusercontent.com/sportsdataverse/hoopR-mbb-data/main/mbb/{k}/parquet/{f}_2027.parquet'
ESPN = {'ILL': 356, 'IND': 84, 'IOWA': 2294, 'MD': 120, 'MICH': 130, 'MSU': 127, 'MINN': 135, 'NEB': 158, 'NU': 77,
        'OSU': 194, 'ORE': 2483, 'PSU': 213, 'PUR': 2509, 'RUT': 164, 'UCLA': 26, 'USC': 30, 'UW': 264, 'WIS': 275}
ID2K = {v: k for k, v in ESPN.items()}
# Scoring comes from the league's saved settings (league/scoring, edited on the Scoring Settings page); these are the
# original rules, used when nothing is saved. Season stats and the game log use the newest version.
SC_DEFAULT = {'stats': [{'k': 'pts', 'w': 1, 'on': True}, {'k': 'ast', 'w': 1.5, 'on': True}, {'k': 'reb', 'w': 1.2, 'on': True},
                        {'k': 'stl', 'w': 3, 'on': True}, {'k': 'blk', 'w': 3, 'on': True}, {'k': 'to', 'w': -3, 'on': True},
                        {'k': 'dd', 'w': 3, 'on': False}, {'k': 'td', 'w': 5, 'on': False}],
              'off': {'base': 10, 'mid': 74, 'slope': 0.5, 'floor': None, 'ceil': None},
              'def': {'base': 10, 'mid': 74, 'slope': 0.5, 'floor': None, 'ceil': None}}
SCORING = SC_DEFAULT


def set_scoring(state):
    global SCORING
    vs = [v for v in ((state.get('league/scoring') or {}).get('versions') or []) if isinstance(v, dict) and v.get('s')]
    SCORING = max(vs, key=lambda v: v.get('v', 0))['s'] if vs else SC_DEFAULT


def scoring_is_default():
    key = lambda S: (json.dumps([[x['k'], float(x['w']), bool(x.get('on'))] for x in S['stats']]),
                     json.dumps({u: {k: S[u].get(k) for k in ('base', 'mid', 'slope', 'floor', 'ceil')} for u in ('off', 'def')}, sort_keys=True, default=str))
    return key(SCORING) == key(SC_DEFAULT)


def cs_for_league(cs):
    """Season stats with this league's scoring (the shared copy is scored with the default rules)."""
    if scoring_is_default():
        return cs
    ps = {}
    for pid, a in (cs.get('players') or {}).items():
        if a.get('pts') is None:
            ps[pid] = a
            continue
        val = lambda k: float(a.get(k) or 0)
        ps[pid] = {**a, 'fp': r1(sum(float(x['w']) * val(x['k']) for x in SCORING['stats'] if x.get('on')))}
    ts = {}
    for k, a in (cs.get('teams') or {}).items():
        rows = a.get('sc') or []
        ts[k] = {**a, 'ofp': r1(sum(unit_fp('O', p) for p, _ in rows) / len(rows)), 'dfp': r1(sum(unit_fp('D', q) for _, q in rows) / len(rows))} if rows else a
    return {**cs, 'players': ps, 'teams': ts}


def fp_line(d):
    """Fantasy points for a stat line {pts, reb, ast, stl, blk, to} with the current scoring."""
    c = sum(1 for k in ('pts', 'reb', 'ast', 'stl', 'blk') if float(d.get(k) or 0) >= 10)
    val = lambda k: (1 if c >= 2 else 0) if k == 'dd' else (1 if c >= 3 else 0) if k == 'td' else float(d.get(k) or 0)
    return sum(float(x['w']) * val(x['k']) for x in SCORING['stats'] if x.get('on'))


def unit_fp(kind, pts):
    u = SCORING['off' if kind == 'O' else 'def']
    v = u['base'] + (1 if kind == 'O' else -1) * u['slope'] * (pts - u['mid'])
    if u.get('floor') not in (None, ''):
        v = max(v, float(u['floor']))
    if u.get('ceil') not in (None, ''):
        v = min(v, float(u['ceil']))
    return v
SUFFIX = re.compile(r'-(jr|sr|ii|iii|iv)$')
# Same player, different spelling (team, ESPN name slug without suffix) -> pool name slug without suffix
ALIASES = {('OSU', 'john-mobley'): 'juni-mobley', ('MD', 'mike-mcnair'): 'michael-mcnair', ('MICH', 'marcus-moller'): 'marcus-mller'}
COLLECTIONS = ['league', 'rosters', 'rounds', 'coachlu', 'players', 'changes']

# Multiple leagues (stage 2, Dec 19). The job always works with the original record names below (league/config,
# rounds/r1, ...), so none of the logic changes. B1G_LEAGUE (set in the workflows after the migration) says where
# those records live: unset = the original places; set = leagues/<id>/... for league records and feed/... for the
# shared Big Ten feed. Same mapping as LP() and SP() in index.html. Players stay shared at players/.
LEAGUE = os.environ.get('B1G_LEAGUE', '').strip()
# Stage 4 (Dec 20): with B1G_LEAGUE set the database uses the league layout and the job runs EVERY league in
# leagues/ (shared Big Ten work once, then each league in turn). LEAGUE then names the league being worked on.
LAYOUT = bool(LEAGUE)
READS = [0]   # documents read this run (Firestore free plan: 50,000 a day)
WROTE = [0]   # records written (or that a dry run would write)
LEAGUE_DOC = {'league/config': 'config/main', 'league/draft': 'config/draft', 'league/links': 'config/links',
              'league/scoring': 'config/scoring', 'secret/league': 'secret/invite'}
FEED_DOC = {'league/curstats': 'feed/curstats', 'league/injuries': 'feed/injuries', 'league/espn': 'feed/espn',
            'league/tips': 'feed/tips'}
SHARED_COLS = ('players', 'profiles', 'contacts', 'meta', 'site', 'feed', 'leagues')


def db_path(key, league=None):
    """Where the record the job calls `key` lives in the database."""
    league = LEAGUE if league is None else league
    if not league:
        return key
    if key in FEED_DOC:
        return FEED_DOC[key]
    if key.split('/')[0] in SHARED_COLS:
        return key
    return f'leagues/{league}/' + LEAGUE_DOC.get(key, key)


def key_for(path, league=None):
    """The record name the job uses for a database path (the reverse of db_path)."""
    league = LEAGUE if league is None else league
    if not league:
        return path
    for k, v in FEED_DOC.items():
        if path == v:
            return k
    pre = f'leagues/{league}/'
    if path.startswith(pre):
        rest = path[len(pre):]
        for k, v in LEAGUE_DOC.items():
            if rest == v:
                return k
        return rest
    return path
LOG = []


def log(*a):
    s = ' '.join(str(x) for x in a)
    LOG.append(s)
    print(s, flush=True)


def mdY(d):  # "Nov 26, 2026"
    return d.strftime('%b ') + str(d.day) + d.strftime(', %Y')


# ---------------------------------------------------------------- data in
def load_hoopr(local_dir=None):
    out = {}
    for key, kind, fname in [('box', 'player_box', 'player_box'), ('sched', 'schedules', 'mbb_schedule')]:
        if local_dir:
            out[key] = pd.read_parquet(os.path.join(local_dir, f'{fname}_2027.parquet'))
            continue
        url = HOOPR.format(k=kind, f=fname)
        for i in range(4):
            try:
                with urllib.request.urlopen(url, timeout=120) as r:
                    out[key] = pd.read_parquet(io.BytesIO(r.read()))
                break
            except Exception as e:
                if i == 3:
                    raise
                log('retrying hoopR download:', e)
                time.sleep(10 * (i + 1))
    s = out['sched']
    s['home_id'] = pd.to_numeric(s['home_id'], errors='coerce')
    s['away_id'] = pd.to_numeric(s['away_id'], errors='coerce')
    s['et'] = pd.to_datetime(s['game_date_time'], utc=True).dt.tz_convert(ET)
    s['ymd'] = s['et'].dt.strftime('%Y-%m-%d')
    b = out['box']
    b['team_id'] = pd.to_numeric(b['team_id'], errors='coerce')
    b['game_id'] = pd.to_numeric(b['game_id'], errors='coerce')
    s['game_id'] = pd.to_numeric(s['game_id'], errors='coerce')
    return out


def firestore_client():
    import firebase_admin
    from firebase_admin import credentials, firestore
    raw = os.environ.get('FIREBASE_SERVICE_ACCOUNT', '').strip()
    if not raw:
        sys.exit('FIREBASE_SERVICE_ACCOUNT secret is missing. Add it in GitHub: Settings, Secrets and variables, Actions.')
    firebase_admin.initialize_app(credentials.Certificate(json.loads(raw)))
    return firestore.client()


def load_state(db):
    st = {}
    if LEAGUE:
        # league setup docs (config/*), the shared feed (feed/*), then the league's own collections and the shared players
        cols = [f'leagues/{LEAGUE}/config', 'feed'] + [f'leagues/{LEAGUE}/{c}' for c in COLLECTIONS if c not in ('league', 'players')] + ['players']
    else:
        cols = COLLECTIONS
    for c in cols:
        for d in db.collection(c).stream():
            k = key_for(f'{c}/{d.id}')
            if LEAGUE and c == f'leagues/{LEAGUE}/config' and k == f'config/{d.id}':
                k = f'league/{d.id}'  # an unexpected setup doc keeps a league/ name
            st[k] = d.to_dict()
            READS[0] += 1
    return json.loads(json.dumps(st, default=str))


# ---------------------------------------------------------------- the hub page
JS_BASE = """()=>{const ymd=d=>d.getFullYear()+'-'+String(d.getMonth()+1).padStart(2,'0')+'-'+String(d.getDate()).padStart(2,'0');
return {games:GAMES.map(g=>({id:g.id,date:ymd(g.date),away:g.away,home:g.home,tip0:TIP0[g.id]||''})),
 teams:TEAMS.map(t=>t.k),
 players:allPlayers().map(p=>({id:p.id,name:p.name,team:p.team})),
 rounds:ROUNDS.map(R=>({n:R.n,games:R.entries.map(e=>({team:e.team,gid:e.game.id}))})),
 coaches:S.cfg.coaches.map(c=>c.id),
 pl:(()=>{const p=plan(leagueSize());return {reg:p.reg,spans:p.spans,poEnd:p.poEnd}})(),pp:S.cfg.postponed||{}}}"""
JS_LOCKS = """([tips,now])=>{S.tips=tips;const cs=S.cfg.coaches;
const ready=cs.length>0&&cs.every(c=>rosterAt(c.id,now).starters.length);
const F=typeof seasonFirst==='function'?seasonFirst():1;
return {ready,rounds:ROUNDS.map(R=>{const L=lockTs(R);return {n:R.n,lock:L,lineups:ready&&R.n>=F&&L<=now?Object.fromEntries(cs.map(c=>{const ro=rosterAt(c.id,L);
 return [c.id,{starters:[...ro.starters],reserves:[...ro.reserves],off:ro.off||'',def:ro.def||''}]})):null}})}}"""


# Per player locks: while a round is in progress, rebuild each coach's round lineup (swaps between players whose
# games have not started count) and freeze every player whose game has tipped (plock), so later edits cannot move him.
JS_PROG = """([tips,now,docs])=>{S.tips=tips;const out={};
for(const rd of docs){const n=rd.n,R=ROUNDS[n-1];if(!R||!rd.lineups||rd.final||rd.plockDone)continue;
 const lineups={},plock={};let all=true;
 for(const cid of Object.keys(rd.lineups)){const base=(rd.lu0||{})[cid]||rd.lineups[cid];const fz={...((rd.plock||{})[cid]||{})};
  const lu=roundLineup(cid,n,now,fz,base,rd);lineups[cid]=lu;
  for(const p of [...lu.starters,...lu.reserves]){if(!fz[p]&&pTip(p,n)<=now)fz[p]=lu.starters.includes(p)?'S':'R';if(!fz[p])all=false}
  plock[cid]=fz}
 out[n]={lineups,plock,plockDone:all&&now>=lastTip(R)}}
return out}"""

JS_TIPS = """([tips])=>{S.tips=tips;const F=typeof seasonFirst==='function'?seasonFirst():1;return ROUNDS.filter(R=>R.n>=F).map(R=>({n:R.n,lock:lockTs(R),tips:[...new Set(R.entries.map(e=>tipAt(e.game).ts))]}))}"""


_PW = {}  # one browser for every league's page in a run (Stage 4)


def _browser():
    if not _PW:
        from playwright.sync_api import sync_playwright
        import atexit
        _PW['pw'] = sync_playwright().start()
        _PW['browser'] = _PW['pw'].chromium.launch()

        def stop():
            try:
                _PW['browser'].close()
                _PW['pw'].stop()
            except Exception:
                pass
        atexit.register(stop)
    return _PW['browser']


class Hub:
    def __init__(self, store):
        mock = open(os.path.join(ROOT, 'sync', 'pagemock.js')).read().replace('__STORE__', json.dumps(store))
        ctx = _browser().new_context(timezone_id='America/New_York')
        self.ctx = ctx

        def route(r):
            u = r.request.url
            if not u.startswith(BASE):
                return r.abort()
            f = u[len(BASE):].split('?')[0].split('#')[0] or 'index.html'
            if f == 'firebase-shim.js':
                return r.fulfill(body=mock, content_type='text/javascript')
            if f == 'firebase-config.js':
                return r.fulfill(body='window.FIREBASE_CONFIG={};', content_type='text/javascript')
            p = os.path.join(ROOT, f)
            return r.fulfill(path=p) if os.path.isfile(p) else r.fulfill(status=404)

        ctx.route('**/*', route)
        self.page = ctx.new_page()
        self.errors = []
        self.page.on('pageerror', lambda e: self.errors.append(str(e)))
        self.page.goto(BASE + 'index.html')
        self.page.wait_for_function('typeof S!=="undefined" && S.loaded', timeout=60000)
        self.page.wait_for_timeout(1000)

    def ev(self, js, arg=None):
        return self.page.evaluate(js, arg)

    def close(self):
        try:
            self.ctx.close()
        except Exception:
            pass


# ---------------------------------------------------------------- computing
ROSTER_URL = 'https://site.api.espn.com/apis/site/v2/sports/basketball/mens-college-basketball/teams/{}/roster'


def pslug(name):
    """Same as the page's slug(): player ids are slug(name) + '-' + team key."""
    t = unicodedata.normalize('NFKD', name.lower())
    t = re.sub(r'[^A-Za-z0-9_\s-]', '', t)
    return re.sub(r'-+', '-', re.sub(r'[\s_]+', '-', t))


def jersey_numbers(base, b1g, match):
    """Jersey number for every pool player: ESPN team rosters first (current numbers, players who have not played),
    then this season's box scores."""
    ids = {p['id'] for p in base['players']}
    out = {}
    col = 'game_date' if 'game_date' in b1g.columns else 'game_id'
    for aid, j in zip(b1g.sort_values(col)['athlete_id'].astype(str), b1g.sort_values(col)['athlete_jersey']):
        pid = match.get(aid)
        if pid and j is not None and str(j).strip() not in ('', 'nan', 'None'):
            out[pid] = str(j).strip()
    got = 0
    for key, tid in ESPN.items():
        try:
            req = urllib.request.Request(ROSTER_URL.format(tid), headers={'User-Agent': 'Mozilla/5.0'})
            with urllib.request.urlopen(req, timeout=30) as r:
                d = json.load(r)
        except Exception:
            continue
        got += 1
        items = []
        for a in d.get('athletes') or []:
            items.extend(a.get('items') or [] if isinstance(a, dict) and 'items' in a else [a])
        for a in items:
            j = str(a.get('jersey') or '').strip()
            if not j:
                continue
            pid = match.get(str(a.get('id')))
            if not pid:
                c = pslug(a.get('displayName') or '') + '-' + key.lower()
                pid = c if c in ids else None
            if pid:
                out[pid] = j
    if got < len(ESPN):
        log(f'Jersey numbers: read {got} of {len(ESPN)} ESPN team rosters (box scores fill the rest)')
    return out


def lock_rounds(hub, state, have, now_ms, writes):
    """Record the lineups of every round whose first tip has passed and that is not locked yet."""
    lk = hub.ev(JS_LOCKS, [have, now_ms])
    locked = []
    for R in lk['rounds']:
        path = f"rounds/r{R['n']}"
        cur = state.get(path) or {}
        if R['lineups'] and not cur.get('lineups'):
            doc = {'n': R['n'], 'lineups': R['lineups'], 'lu0': json.loads(json.dumps(R['lineups'])), 'plock': {},
                   'stats': cur.get('stats') or {}, 'teams': cur.get('teams') or {}, 'final': bool(cur.get('final')), 'lockedAt': now_ms}
            if cur.get('edits'):  # commissioner fixes saved before the job recorded the lock
                doc['edits'] = cur['edits']
            writes.append((path, doc, False))
            state[path] = doc
            locked.append(R['n'])
    return lk, locked


def progress_rounds(hub, state, have, now_ms, writes):
    """Per player locks for rounds in progress. Returns [(round, newly frozen players)]."""
    docs = [{**d, 'n': d.get('n') or int(k[8:])} for k, d in state.items() if k.startswith('rounds/r') and isinstance(d, dict)
            and d.get('lineups') and not d.get('final') and not d.get('plockDone')]
    out = hub.ev(JS_PROG, [have, now_ms, docs]) if docs else {}
    changed = []
    for n, res in out.items():
        path = f'rounds/r{n}'
        cur = state.get(path) or {}
        newly = sum(len(v) for v in res['plock'].values()) - sum(len(v) for v in (cur.get('plock') or {}).values())
        if res['lineups'] != cur.get('lineups') or res['plock'] != (cur.get('plock') or {}) or res['plockDone'] != bool(cur.get('plockDone')):
            upd = {'lineups': res['lineups'], 'plock': res['plock'], 'plockDone': res['plockDone']}
            if not cur.get('lu0'):
                upd['lu0'] = cur.get('lineups')
            writes.append((path, upd, True))
            state[path] = {**cur, **upd}
            changed.append((int(n), newly))
    return changed


def lock_watch(a, minutes):
    """Wake at every game tip in the next `minutes` (for rounds starting or in progress), and right at each tip
    record the round's lineups (first tip) and freeze the players whose games just started. Every league (Stage 4)."""
    test = bool(a.state)
    clock = (lambda: int(dt.datetime.fromisoformat(a.now).timestamp() * 1000)) if a.now else (lambda: int(time.time() * 1000))
    if a.state:
        db = None
        loaders = [(None, lambda: json.load(open(a.state)))]
    else:
        db = get_db(a)
        if LAYOUT:
            loaders = [(L, (lambda L=L: load_league(db, L, load_shared(db)))) for L in list_leagues(db)]
        else:
            loaders = [(None, lambda: load_state(db))]
    multi = len(loaders) > 1
    start = clock()
    plan = {}  # tip -> [(league, loader)]
    for L, load in loaders:
        state = load()
        if 'league/config' not in state:
            log(f'League {L}: not set up yet, nothing to watch.' if L else 'No league in the database yet. Nothing to watch.')
            continue
        have = dict((state.get('league/tips') or {}).get('times') or {})
        hub = Hub(state)
        try:
            rr = hub.ev(JS_TIPS, [have])
        finally:
            hub.close()
        for t in sorted({t for R in rr if not (state.get(f"rounds/r{R['n']}") or {}).get('final')
                         and not (state.get(f"rounds/r{R['n']}") or {}).get('plockDone')
                         for t in R['tips'] if start < t <= start + minutes * 60000}):
            plan.setdefault(t, []).append((L, load))
    if not plan:
        log(f'No game tips in the next {minutes} minutes.')
    else:
        log('Tips to watch: ' + ', '.join(dt.datetime.fromtimestamp(t / 1000, ET).strftime('%b %-d %-I:%M %p')
                                         + (f" ({', '.join(L for L, _ in plan[t])})" if multi else '') for t in sorted(plan)))
    for t in sorted(plan):
        if a.now:  # test run: pretend the wait happened
            at_ms = t + 2000
        else:
            while clock() < t + 2000:
                time.sleep(min(60, max(1, (t + 2000 - clock()) / 1000)))
            at_ms = clock()
        when = dt.datetime.fromtimestamp(t / 1000, ET).strftime('%-I:%M %p')
        for L, load in plan[t]:
            pre = f'[{L}] ' if multi else ''
            try:
                state = load()  # fresh read right at the tip
                have = dict((state.get('league/tips') or {}).get('times') or {})
                writes = []
                set_scoring(state)
                hub = Hub(state)
                try:
                    lk, locked = lock_rounds(hub, state, have, at_ms, writes)
                    prog = progress_rounds(hub, state, have, at_ms, writes)
                    if hub.errors:
                        log(f'{pre}Page warnings:', '; '.join(hub.errors[:5]))
                finally:
                    hub.close()
                flush(db, writes, a.dry_run or test, L, keys=True)
                if locked:
                    log(f"{pre}{when}: Round {', '.join(map(str, locked))} rosters set {round((at_ms - t) / 1000)} seconds after the first tip.")
                for n, newly in prog:
                    log(f'{pre}{when}: Round {n}: {newly} player spots frozen {round((at_ms - t) / 1000)} seconds after the tip.')
                if not locked and not prog:
                    log(f'{pre}{when}: nothing to lock.' if lk['ready'] else f'{pre}{when}: rosters are not all set yet.')
            except Exception as e:  # one league's problem never stops the others
                log(f'{pre}{when}: ERROR, this league was skipped at this tip: {type(e).__name__}: {e}')
                if not multi:
                    raise
    summ = os.environ.get('GITHUB_STEP_SUMMARY')
    if summ:
        with open(summ, 'a') as f:
            f.write('### Lock watch\n\n' + '\n'.join('- ' + x for x in LOG) + '\n')


def num0(x, kind=int):
    v = pd.to_numeric(x, errors='coerce')
    return kind(0 if pd.isna(v) else v)


def r3(x):
    return round(float(x), 3)


def r1(x):
    return round(float(x) + 1e-9, 1)


def build_matcher(hub, base, box):
    """Map ESPN athlete ids on Big Ten teams to pool player ids."""
    pool = {}
    for p in base['players']:
        stem = SUFFIX.sub('', p['id'][: -(len(p['team']) + 1)])
        pool.setdefault((p['team'], stem), p['id'])
    rows = box[box['team_id'].isin(ID2K.keys())][['athlete_id', 'athlete_display_name', 'team_id']].drop_duplicates('athlete_id')
    names = rows['athlete_display_name'].fillna('').tolist()
    slugs = hub.ev('n=>n.map(x=>slug(x))', names)
    m = {}
    for (aid, tid), s in zip(zip(rows['athlete_id'], rows['team_id']), slugs):
        k = ID2K[int(tid)]
        stem = SUFFIX.sub('', s)
        stem = ALIASES.get((k, stem), stem)
        pid = pool.get((k, stem))
        if pid:
            m[str(aid)] = pid
    return m


def played(df):
    mins = pd.to_numeric(df['minutes'], errors='coerce').fillna(0)
    dnp = df['did_not_play'].fillna(False).astype(bool) if 'did_not_play' in df else False
    return df[(mins > 0) & ~dnp]


def team_adjust(sched, lam=4.0):
    """Schedule adjusted scoring for each Big Ten team: a ridge fit of every completed Division I game this
    season (points = average + offense of the scorer + defense of the opponent + home), then each team's
    points for and against an average Big Ten opponent on a neutral floor, centered on the Big Ten conference
    average of 74 so early season blowouts against weak teams do not inflate team unit projections."""
    import numpy as np
    d = sched[sched['status_type_completed'].fillna(False).astype(bool)].copy()
    for c in ['home_score', 'away_score']:
        d[c] = pd.to_numeric(d[c], errors='coerce')
    d = d.dropna(subset=['home_id', 'away_id', 'home_score', 'away_score'])
    if len(d) < 50:
        return {}
    teams = sorted(set(d['home_id']) | set(d['away_id']))
    ix = {t: i for i, t in enumerate(teams)}
    n = len(teams)
    rows, y = [], []
    for _, g in d.iterrows():
        neu = bool(g['neutral_site']) if pd.notna(g.get('neutral_site')) else False
        rows.append((ix[g['home_id']], ix[g['away_id']], 0 if neu else 1)); y.append(g['home_score'])
        rows.append((ix[g['away_id']], ix[g['home_id']], 0 if neu else -1)); y.append(g['away_score'])
    X = np.zeros((len(rows), 2 * n + 1))
    for r, (o, de, h) in enumerate(rows):
        X[r, o] = 1; X[r, n + de] = 1; X[r, 2 * n] = h
    y = np.array(y, float)
    mu = y.mean()
    b = np.linalg.solve(X.T @ X + lam * np.diag([1.0] * (2 * n) + [0.0]), X.T @ (y - mu))
    off, dfn = b[:n], b[n:2 * n]
    bi = [ix[t] for t in ID2K if t in ix]
    if not bi:
        return {}
    pf = {ID2K[t]: mu + off[ix[t]] + dfn[bi].mean() for t in ID2K if t in ix}
    pa = {ID2K[t]: mu + dfn[ix[t]] + off[bi].mean() for t in ID2K if t in ix}
    mpf, mpa = sum(pf.values()) / len(pf), sum(pa.values()) / len(pa)
    return {k: {'apf': r1(74 + pf[k] - mpf), 'apa': r1(74 + pa[k] - mpa)} for k in pf}


def compute_curstats(box, sched, match, prev):
    b = box[box['team_id'].isin(ID2K.keys())].copy()
    b = played(b)
    num = lambda c: pd.to_numeric(b[c], errors='coerce').fillna(0)
    for c in ['minutes', 'points', 'rebounds', 'assists', 'steals', 'blocks', 'turnovers']:
        b[c] = num(c)
    b['gs'] = b['starter'].fillna(False).astype(bool).astype(int)
    b['pid'] = b['athlete_id'].astype(str).map(match)
    players = dict((prev or {}).get('players') or {})
    unmatched = []
    for aid, g in b.groupby('athlete_id'):
        n = len(g)
        mp, pts, reb, ast, stl, blk, tov = (g[c].mean() for c in ['minutes', 'points', 'rebounds', 'assists', 'steals', 'blocks', 'turnovers'])
        tens = (g[['points', 'rebounds', 'assists', 'steals', 'blocks']].fillna(0) >= 10).sum(axis=1)
        pid = g['pid'].iloc[0]
        if not isinstance(pid, str):
            if mp >= 12:
                unmatched.append(f"{g['athlete_display_name'].iloc[0]} ({ID2K[int(g['team_id'].iloc[0])]}, {mp:.1f} min)")
            continue
        # fp: default scoring (shared by every league). The raw per game averages (and double and triple double
        # rates) let each league rescore with its own settings (Stage 4, Dec 20).
        players[pid] = {'g': int(n), 'gs': int(g['gs'].sum()), 'mp': r1(mp),
                        'fp': r1(fp_line({'pts': pts, 'reb': reb, 'ast': ast, 'stl': stl, 'blk': blk, 'to': tov})),
                        'pts': r3(pts), 'reb': r3(reb), 'ast': r3(ast), 'stl': r3(stl), 'blk': r3(blk), 'to': r3(tov),
                        'dd': r3((tens >= 2).mean()), 'td': r3((tens >= 3).mean())}
    teams = dict((prev or {}).get('teams') or {})
    done = sched[sched['status_type_completed'].fillna(False).astype(bool)]
    for k, tid in ESPN.items():
        rows = []
        for _, r in done[(done['home_id'] == tid) | (done['away_id'] == tid)].iterrows():
            home = r['home_id'] == tid
            pf = pd.to_numeric(r['home_score' if home else 'away_score'], errors='coerce')
            pa = pd.to_numeric(r['away_score' if home else 'home_score'], errors='coerce')
            if pd.notna(pf) and pd.notna(pa):
                rows.append((float(pf), float(pa)))
        if rows:
            n = len(rows)
            teams[k] = {'g': n, 'pf': r1(sum(p for p, _ in rows) / n), 'pa': r1(sum(a for _, a in rows) / n),
                        'ofp': r1(sum(unit_fp('O', p) for p, _ in rows) / n),
                        'dfp': r1(sum(unit_fp('D', a) for _, a in rows) / n),
                        'sc': [[p, a] for p, a in rows]}
    for k, a in team_adjust(sched).items():
        if k in teams:
            teams[k] = {**teams[k], **a}
    bt = done[done['home_id'].isin(ID2K.keys()) | done['away_id'].isin(ID2K.keys())]
    as_of = mdY(dt.datetime.strptime(bt['ymd'].max(), '%Y-%m-%d')) if len(bt) else (prev or {}).get('asOf', '')
    return {'asOf': as_of, 'players': players, 'teams': teams}, unmatched


def new_tips(base, sched, have, now_et):
    add = {}
    horizon = (now_et + dt.timedelta(days=14)).strftime('%Y-%m-%d')
    today = now_et.strftime('%Y-%m-%d')
    for g in base['games']:
        gid = str(g['id'])
        if gid in have or g['tip0'] or not (today <= g['date'] <= horizon):
            continue
        r = sched[(sched['ymd'] == g['date']) & (sched['away_id'] == ESPN[g['away']]) & (sched['home_id'] == ESPN[g['home']])]
        if not len(r) or not bool(r['time_valid'].iloc[0]):
            continue
        t = r['et'].iloc[0]
        add[gid] = t.strftime('%I:%M %p').lstrip('0')
    return add


def fix_sites(sched, base):
    """ESPN's feed sometimes lists a league game with home and away reversed (Feb 5, 2027 Michigan State at Illinois).
    The league schedule decides who is home, so the feed's row is turned around, scores included."""
    pairs = [(c, 'away' + c[4:]) for c in sched.columns if c.startswith('home_') and 'away' + c[4:] in sched.columns]
    for g in base['games']:
        a, h = ESPN[g['away']], ESPN[g['home']]
        on = sched['ymd'] == g['date']
        if (on & (sched['away_id'] == a) & (sched['home_id'] == h)).any():
            continue
        rev = on & (sched['away_id'] == h) & (sched['home_id'] == a)
        if not rev.any():
            continue
        for x, y in pairs:
            hv, av = sched.loc[rev, x].copy(), sched.loc[rev, y].copy()
            sched.loc[rev, x], sched.loc[rev, y] = av, hv
        sched.loc[rev, 'neutral_site'] = False
        log(f"ESPN lists {gtxt(g)} with home and away reversed; using the league schedule")
    return sched


def match_game(sched, g):
    r = sched[(sched['ymd'] == g['date']) & (sched['away_id'] == ESPN[g['away']]) & (sched['home_id'] == ESPN[g['home']])]
    return r.iloc[0] if len(r) else None


def done(r):
    return r is not None and bool(pd.Series([r['status_type_completed']]).fillna(False).iloc[0])


NAMES = {'ILL': 'Illinois', 'IND': 'Indiana', 'IOWA': 'Iowa', 'MD': 'Maryland', 'MICH': 'Michigan', 'MSU': 'Michigan State',
         'MINN': 'Minnesota', 'NEB': 'Nebraska', 'NU': 'Northwestern', 'OSU': 'Ohio State', 'ORE': 'Oregon', 'PSU': 'Penn State',
         'PUR': 'Purdue', 'RUT': 'Rutgers', 'UCLA': 'UCLA', 'USC': 'USC', 'UW': 'Washington', 'WIS': 'Wisconsin'}


def gtxt(g):
    return f"{mdY(dt.datetime.strptime(g['date'], '%Y-%m-%d'))[:-6]} {NAMES[g['away']]} at {NAMES[g['home']]}"


def resolve(k, n, base, sched, ctx):
    """Which game scores team k in round n. Returns (kind, sched_row, note): kind is 'game', 'avg' or 'wait'.
    Postponed or canceled games rule: the makeup if played before the team's next scheduled game, otherwise the
    team's next scheduled game; for the last regular season round and the playoffs that game must start before the
    next playoff round's lineups lock, else (and in the final round) season averages."""
    tg = ctx['team_games'][k]
    g = base['games'][tg[n - 1]]
    if str(g['id']) not in ctx['pp']:
        r = match_game(sched, g)
        return ('game', r, '') if done(r) else ('wait', None, '')
    pl, today = ctx['pl'], ctx['today']
    later = [sp[0] for sp in pl['spans'] if sp[0] > n]
    strict = n >= pl['reg']
    deadline = ctx['locks'].get(later[0]) if (strict and later) else None
    nxt_date = base['games'][tg[n]]['date'] if n < len(tg) else None
    pair = {ESPN[g['away']], ESPN[g['home']]}
    cand = sched[sched['status_type_completed'].fillna(False).astype(bool) & (sched['ymd'] > g['date'])]
    cand = cand[cand.apply(lambda x: {x['home_id'], x['away_id']} == pair, axis=1)] if len(cand) else cand
    if nxt_date:
        cand = cand[cand['ymd'] < nxt_date]
    pick, note = None, ''
    if len(cand):
        pick = cand.sort_values('et').iloc[0]
        note = f"{gtxt(g)} postponed; the makeup game on {mdY(pick['et'].to_pydatetime())[:-6]} counts"
    elif strict and not later:
        if today > g['date']:
            return 'avg', None, f"{gtxt(g)} postponed in the final round; season averages count"
        return 'wait', None, ''
    else:
        for j in range(n, len(tg)):
            g2 = base['games'][tg[j]]
            r2 = match_game(sched, g2)
            if str(g2['id']) in ctx['pp'] and not done(r2):
                continue
            if done(r2):
                pick, note = r2, f"{gtxt(g)} postponed; {gtxt(g2)} counts instead"
            break
    if pick is not None and deadline is not None and int(pick['et'].timestamp() * 1000) >= deadline:
        pick = None
    if pick is not None:
        return 'game', pick, note
    if deadline is not None and ctx['now_ms'] >= deadline:
        return 'avg', None, f"{gtxt(g)} postponed and not made up before the next playoff round locked; season averages count"
    return 'wait', None, ''


def fill_round(doc, rnd, base, sched, box, match, ctx=None):
    """Box score lines for lineup players and teams whose round game is final. Never overwrites a line the
    commissioner typed. A line this job filled earlier (autoFilled) is corrected when the official box score
    now differs (for example the box score was only partly posted when the line was first filled). A round the
    commissioner marked final only gets those corrections. A game counts only once its box score has player
    lines for that team: the schedule can show a final score before the box score is posted."""
    team_of = {p['id']: p['team'] for p in base['players']}
    game_of = {e['team']: base['games'][e['gid']] for e in rnd['games']}
    stats, teams = doc.get('stats') or {}, doc.get('teams') or {}
    auto, fix_only, fixed = doc.get('autoFilled') or {}, doc.get('final') is True, []
    need = {}
    for lu in (doc.get('lineups') or {}).values():
        for pid in (lu.get('starters') or []) + (lu.get('reserves') or []):
            if pid and pid in team_of:
                need.setdefault(team_of[pid], set()).add(pid)
        for k in (lu.get('off'), lu.get('def')):
            if k:
                need.setdefault(k, set())
    add_s, add_t, flags, through, waiting, notes = {}, {}, {}, '', [], {}
    for k, pids in sorted(need.items()):
        g = game_of.get(k)
        if not g:
            continue
        kind, r, note = resolve(k, rnd['n'], base, sched, ctx)
        if note and (doc.get('pp') or {}).get(k) != note:
            notes[k] = note
        if kind == 'avg':
            if fix_only:
                continue
            cs = ctx['cs']
            for pid in pids:
                cur = stats.get(pid) or {}
                if cur.get('min') not in (None, ''):
                    continue
                a = (cs['players'] or {}).get(pid) or {}
                mp = float(a.get('mp') or 0)
                add_s[pid] = {'min': int(round(mp)) if a.get('g') else 0, 'pts': 0, 'reb': 0, 'ast': 0, 'stl': 0, 'blk': 0, 'to': 0,
                              'fp': float(a.get('fp') or 0) if a.get('g') else 0, 'avg': True}
                flags[pid] = True
            t = teams.get(k) or {}
            if t.get('pf') in (None, '') or t.get('pa') in (None, ''):
                a = (cs['teams'] or {}).get(k) or {}
                add_t[k] = {'pf': a.get('pf', ''), 'pa': a.get('pa', ''), 'ofp': a.get('ofp', 0), 'dfp': a.get('dfp', 0), 'avg': True}
                flags['T:' + k] = True
            continue
        if kind == 'wait':
            if g['date'] < ctx['today'] and str(g['id']) not in ctx['pp']:
                waiting.append(f"{g['away']} at {g['home']} ({g['date']})")
            continue
        gb = box[(box['game_id'] == int(r['game_id'])) & (box['team_id'] == ESPN[k])]
        if len(gb) < 5:  # final score posted, box score not yet (or only partly): wait for it
            if not fix_only:
                waiting.append(f"{g['away']} at {g['home']} ({g['date']})")
            continue
        lines = {}
        for _, x in played(gb).iterrows():
            pid = match.get(str(x['athlete_id']))
            if pid:
                v = lambda c: num0(x[c])
                lines[pid] = {'min': int(round(num0(x['minutes'], float))), 'pts': v('points'),
                              'reb': v('rebounds'), 'ast': v('assists'), 'stl': v('steals'), 'blk': v('blocks'), 'to': v('turnovers')}
        for pid in pids:
            cur = stats.get(pid) or {}
            new = lines.get(pid, {'min': 0, 'pts': 0, 'reb': 0, 'ast': 0, 'stl': 0, 'blk': 0, 'to': 0})
            if cur.get('min') not in (None, ''):
                if auto.get(pid) and not cur.get('avg') and any(num0(cur.get(f)) != new[f] for f in new):
                    add_s[pid] = new
                    flags[pid] = True
                    fixed.append(pid)
                    through = max(through, str(r['ymd']))
                continue
            if fix_only:
                continue
            add_s[pid] = new
            flags[pid] = True
        t = teams.get(k) or {}
        if not fix_only and (t.get('pf') in (None, '') or t.get('pa') in (None, '')):
            home = ESPN[k] == r['home_id']
            add_t[k] = {'pf': int(r['home_score' if home else 'away_score']), 'pa': int(r['away_score' if home else 'home_score'])}
            flags['T:' + k] = True
        through = max(through, str(r['ymd']))
    return add_s, add_t, flags, through, waiting, notes, fixed


LOC2K = {'Illinois': 'ILL', 'Michigan State': 'MSU', 'Michigan': 'MICH', 'Nebraska': 'NEB', 'Ohio State': 'OSU', 'Purdue': 'PUR',
         'Indiana': 'IND', 'Iowa': 'IOWA', 'Maryland': 'MD', 'Wisconsin': 'WIS', 'Oregon': 'ORE', 'Minnesota': 'MINN',
         'Washington': 'UW', 'Rutgers': 'RUT', 'Northwestern': 'NU', 'Penn State': 'PSU'}


def build_gamelog(box, sched, match, base, old):
    """Game log file for the Game Log page: keeps past seasons as they are and rebuilds this season
    (2027) from ESPN box scores. Row: [season, date, team, opponent, H/A/N, result, started, min,
    pts, reb, ast, stl, blk, to, fp, conference game]."""
    gl = {k: [r for r in v if r[0] != 2027] for k, v in old.items() if not k.startswith('_')}
    conf = {(g['date'], g['away'], g['home']) for g in base['games']}
    sc = sched.drop_duplicates('game_id').set_index('game_id')
    b = played(box[box['team_id'].isin(ID2K.keys())]).copy()
    b['pid'] = b['athlete_id'].astype(str).map(match)
    b = b[b['pid'].notna()]
    for _, x in b.iterrows():
        gid = int(x['game_id'])
        if gid not in sc.index:
            continue
        g = sc.loc[gid]
        k, ok = ID2K[int(x['team_id'])], int(pd.to_numeric(x['opponent_team_id'], errors='coerce') or 0)
        home = int(x['team_id']) == g['home_id']
        ha = 'N' if bool(g['neutral_site']) else ('H' if home else 'A')
        n = lambda c: num0(x[c])
        fp = fp_line({'pts': n('points'), 'reb': n('rebounds'), 'ast': n('assists'), 'stl': n('steals'), 'blk': n('blocks'), 'to': n('turnovers')})
        opp = str(x['opponent_team_location'])
        opp = ID2K.get(ok, LOC2K.get(opp, opp)) if opp not in ('UCLA', 'USC') else opp
        date = str(g['ymd'])
        ak, hk = (ID2K.get(ok), k) if home else (k, ID2K.get(ok))
        res = ('W ' if bool(x['team_winner']) else 'L ') + f"{num0(x['team_score'])}-{num0(x['opponent_team_score'])}"
        gl.setdefault(x['pid'], []).append([2027, date, str(x['team_location']), opp, ha, res, int(bool(x['starter'])),
                                            int(round(num0(x['minutes'], float))), n('points'), n('rebounds'), n('assists'),
                                            n('steals'), n('blocks'), n('turnovers'), r1(fp), int((date, ak, hk) in conf)])
    for k in gl:
        gl[k].sort(key=lambda r: (r[0], r[1]))
    done = sched[sched['status_type_completed'].fillna(False).astype(bool)]
    bt = done[done['home_id'].isin(ID2K.keys()) | done['away_id'].isin(ID2K.keys())]
    gl['_meta'] = {'asOf': mdY(dt.datetime.strptime(bt['ymd'].max(), '%Y-%m-%d')) if len(bt) else ''}
    return gl


def build_teamlog(sched, old):
    """Team log file for the Team Log page: every completed game for each Big Ten school. Keeps the seasons
    the schedule does not cover as they are and rebuilds the ones it does (this season on a normal run).
    Row: [season, date, opponent (league key or school name), H/A/N, points for, points against,
    Big Ten opponent, overtime periods]."""
    seasons = {int(x) for x in pd.to_numeric(sched['season'], errors='coerce').dropna().unique()}
    tl = {k: [r for r in v if r[0] not in seasons] for k, v in old.items() if not k.startswith('_')}
    s = sched.drop_duplicates('game_id')
    s = s[s['status_type_completed'].fillna(False).astype(bool) & s['status_type_detail'].astype(str).str.startswith('Final')]
    s = s[s['home_id'].isin(ID2K.keys()) | s['away_id'].isin(ID2K.keys())]
    for _, g in s.iterrows():
        det = str(g['status_type_detail'])
        ot = 0 if '/' not in det else int(re.sub(r'\D', '', det.split('/')[1]) or 1)
        hs, as_ = int(num0(g['home_score'])), int(num0(g['away_score']))
        hk, ak = ID2K.get(int(g['home_id'])), ID2K.get(int(g['away_id'])) if pd.notna(g['away_id']) else None
        neutral = bool(g['neutral_site'])
        for me, opp_k, opp_loc, home, pf, pa in [(hk, ak, g['away_location'], True, hs, as_), (ak, hk, g['home_location'], False, as_, hs)]:
            if not me:
                continue
            tl.setdefault(me, []).append([int(g['season']), str(g['ymd']), opp_k or str(opp_loc), 'N' if neutral else ('H' if home else 'A'),
                                          pf, pa, int(bool(opp_k)), ot])
    for k in tl:
        tl[k].sort(key=lambda r: (r[0], r[1]))
    last = max((r[1] for v in tl.values() for r in v), default='')
    tl['_meta'] = {'asOf': mdY(dt.datetime.strptime(last, '%Y-%m-%d')) if last else ''}
    return tl


# ---------------------------------------------------------------- injuries (Covers)
COVERS_URL = 'https://www.covers.com/sport/basketball/ncaab/injuries'
COVERS_TEAMS = {'illinois-fighting-illini': 'ILL', 'indiana-hoosiers': 'IND', 'iowa-hawkeyes': 'IOWA', 'maryland-terrapins': 'MD',
                'michigan-wolverines': 'MICH', 'michigan-state-spartans': 'MSU', 'minnesota-golden-gophers': 'MINN',
                'nebraska-cornhuskers': 'NEB', 'northwestern-wildcats': 'NU', 'ohio-state-buckeyes': 'OSU', 'oregon-ducks': 'ORE',
                'penn-state-nittany-lions': 'PSU', 'purdue-boilermakers': 'PUR', 'rutgers-scarlet-knights': 'RUT',
                'ucla-bruins': 'UCLA', 'washington-huskies': 'UW', 'wisconsin-badgers': 'WIS'}
LONG_OUT = re.compile(r'week|month|season|indefinite|surgery|extended|eligib|suspen|personal|transfer|redshirt|leave', re.I)
MON = {m: i for i, m in enumerate(['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'], 1)}


def covers_team(slug):
    if slug in COVERS_TEAMS:
        return COVERS_TEAMS[slug]
    if slug.startswith('usc') or slug.startswith('southern-california') or slug.startswith('southern-cal-'):
        return 'USC'
    return None


def fetch_covers(path=None):
    if path:
        return open(path, encoding='utf-8', errors='replace').read()
    req = urllib.request.Request(COVERS_URL, headers={'User-Agent': 'Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36'})
    with urllib.request.urlopen(req, timeout=40) as r:
        return r.read().decode('utf-8', errors='replace')


def parse_covers(html):
    """Big Ten rows from the Covers page: {team key: [(player slug, shown name, status, reason, report date, note)]}."""
    out = {}
    for sec in html.split('<a id="')[1:]:
        m = re.search(r'href="/sport/basketball/ncaab/teams/main/([^"]+)"', sec)
        k = covers_team(m.group(1)) if m else None
        if not k:
            continue
        rows = out.setdefault(k, [])
        for r in re.finditer(r"/ncaab/players/\d+/([a-z0-9-]+)'[^>]*>(.*?)</a>.*?<td><b>(.*?)</b><br>\(\s*(.*?)\s*\)</td>(.*?)(?=/ncaab/players/|</tbody>)", sec, re.S):
            slug, shown, stat, date, rest = r.groups()
            c = re.search(r'injuryCopy">\s*(.*?)\s*</div>', rest, re.S)
            st, _, reason = [x.strip() for x in re.sub(r'\s+', ' ', stat).partition(' - ')]
            rows.append((slug, re.sub(r'\s+', ' ', shown).strip(), st, reason, re.sub(r'\s+', ' ', date),
                         re.sub(r'\s+', ' ', c.group(1)).strip() if c else ''))
    return out


def covers_date(txt, today):
    """'Fri, Nov 27' -> 'YYYY-MM-DD' (season years: Oct to Dec is this calendar year's fall)."""
    m = re.search(r'([A-Z][a-z]{2})\w*\s+(\d{1,2})', txt or '')
    if not m or m.group(1) not in MON:
        return ''
    mo, d = MON[m.group(1)], int(m.group(2))
    y = today.year if (mo >= 8) == (today.month >= 8) else (today.year - 1 if mo >= 8 else today.year + 1)
    return f'{y:04d}-{mo:02d}-{d:02d}'


def covers_status(st, reason, note):
    s = st.lower()
    if 'season' in s or 'indefinite' in s:
        return 'O'
    if s.startswith('out'):
        return 'O' if LONG_OUT.search(reason + ' ' + note) else 'D'
    if s.startswith('doubt'):
        return 'D'
    return 'Q'  # questionable, day to day, game time decision, probable


def covers_injuries(html, base, last_played, today, prev):
    """Map the Covers report to pool players. Returns ({playerId: entry}, found teams, unmatched names)."""
    pool = {}
    for p in base['players']:
        stem = SUFFIX.sub('', p['id'][: -(len(p['team']) + 1)])
        pool.setdefault((p['team'], stem), p['id'])
    by_last = {}
    for (k, stem), pid in pool.items():
        by_last.setdefault((k, stem.split('-')[-1]), []).append((stem, pid))
    data = parse_covers(html)
    players, unmatched, now_ms = {}, [], int(time.time() * 1000)
    for k, rows in data.items():
        for slug, shown, st, reason, date, note in rows:
            stem = ALIASES.get((k, SUFFIX.sub('', slug)), SUFFIX.sub('', slug))
            pid = pool.get((k, stem))
            if not pid:  # same last name and first initial on that team
                c = [q for s2, q in by_last.get((k, stem.split('-')[-1]), []) if s2[:1] == stem[:1]]
                pid = c[0] if len(c) == 1 else None
            if not pid:
                unmatched.append(f'{shown} ({k})')
                continue
            rd = covers_date(date, today)
            lp = last_played.get(pid, '')
            if rd and lp and lp > rd:
                continue  # played after the report: stale, treat as healthy
            s = covers_status(st, reason, note)
            txt = (note or f'{st}: {reason}').replace(' - ', ', ')
            txt = f"{txt} ({st}{', ' + reason if reason else ''}; Covers, {re.sub(r'^[A-Za-z]+,\s*', '', date)})"
            old = prev.get(pid) or {}
            players[pid] = {'s': s, 'note': txt, 'src': 'Covers', 'manual': False,
                            'ts': old.get('ts') if old.get('s') == s and old.get('note') == txt and old.get('ts') else now_ms}
    return players, sorted(data), unmatched


# ---------------------------------------------------------------- main
# ------------------------------------------------ automatic logo check (Stage 5, Dec 21)
# New or changed team logos are checked with Google Cloud Vision SafeSearch (VISION_API_KEY secret). A logo that is
# likely adult, violent or racy is removed; others are marked ok, and the site shows a logo to other members only once
# it is ok (site/settings.logoCheck turns that on after the key first works).
LIKELY = {'LIKELY', 'VERY_LIKELY'}
LOGO = {'state': None}  # None not tried, 'on' key works, 'off' no key, 'error'
PIXEL = 'iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNkYAAAAAYAAjCB0C8AAAAASUVORK5CYII='


def safesearch(b64):
    fake = os.environ.get('SYNC_FAKE_VISION')
    if fake is not None:  # testing: images whose data contains this text count as adult
        return {'adult': 'VERY_LIKELY' if fake and fake in b64 else 'VERY_UNLIKELY', 'violence': 'UNLIKELY', 'racy': 'UNLIKELY'}
    key = os.environ.get('VISION_API_KEY', '').strip()
    if not key:
        return None
    body = json.dumps({'requests': [{'image': {'content': b64}, 'features': [{'type': 'SAFE_SEARCH_DETECTION'}]}]}).encode()
    req = urllib.request.Request('https://vision.googleapis.com/v1/images:annotate?key=' + urllib.parse.quote(key), data=body,
                                 headers={'Content-Type': 'application/json'})
    try:
        with urllib.request.urlopen(req, timeout=30) as r:
            out = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise RuntimeError(f'Vision API HTTP {e.code}: {e.read().decode(errors="replace")[:200]}')
    res = (out.get('responses') or [{}])[0]
    if 'error' in res:
        raise RuntimeError(res['error'].get('message', 'Vision API error'))
    return res.get('safeSearchAnnotation') or {}


def logo_check_ready(db, dry):
    """Is the logo check working? The first time, a one pixel test call confirms the key and turns the check on."""
    if LOGO['state'] is not None:
        return LOGO['state'] == 'on'
    st = db.document('site/settings').get().to_dict() or {}
    READS[0] += 1
    if st.get('logoCheck') and (os.environ.get('VISION_API_KEY', '').strip() or os.environ.get('SYNC_FAKE_VISION') is not None):
        LOGO['state'] = 'on'  # confirmed on an earlier run: no test call, so only new or changed logos use the free 1,000 a month
        return True
    try:
        if safesearch(PIXEL) is None:
            LOGO['state'] = 'off'
            log('Logo check: not set up yet (VISION_API_KEY secret missing), so logos show as before.')
            return False
    except Exception as e:
        LOGO['state'] = 'error'
        log(f'Logo check: the Vision API did not work ({e}); logos left as they are.')
        return False
    LOGO['state'] = 'on'
    if not st.get('logoCheck'):
        if dry:
            log('[dry run] merge site/settings: logoCheck')
        else:
            db.document('site/settings').set({'logoCheck': True, 'logoCheckSince': dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}, merge=True)
        log('Logo check: switched on (Google SafeSearch).')
    return True


def check_logos(db, league, dry, pre):
    """Check this league's logos that changed since their last check."""
    if db is None or not LAYOUT or not logo_check_ready(db, dry):
        return
    iso = dt.datetime.now(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    for snap in db.collection(f'leagues/{league}/logos').stream():
        READS[0] += 1
        a = snap.to_dict() or {}
        url = a.get('url') or ''
        if not url.startswith('data:image/') or ',' not in url or (a.get('ok') is True and a.get('okAt') == a.get('at')):
            continue
        try:
            ss = safesearch(url.split(',', 1)[1])
        except Exception as e:
            log(f'{pre}Logo check for team {snap.id}: could not check ({e}); will try again next run.')
            continue
        bad = [k for k in ('adult', 'violence', 'racy') if ss.get(k) in LIKELY]
        upd = ({'url': '', 'ok': False, 'removed': {'at': iso, 'reason': 'automatic check', 'flags': bad, 'by': a.get('by', '')}}
               if bad else {'ok': True, 'okAt': a.get('at'), 'checkedAt': iso, 'check': {k: ss.get(k, '') for k in ('adult', 'violence', 'racy')}})
        path = f'leagues/{league}/logos/{snap.id}'
        if dry:
            log(f'[dry run] merge {path}: ' + ', '.join(upd))
        else:
            ref = db.document(path)
            try:  # only if the logo has not changed since it was read (a new upload gets its own check)
                ref.update(upd, option=db.write_option(last_update_time=snap.update_time))
            except AttributeError:  # the test database
                ref.set(upd, merge=True)
            except Exception as e:
                log(f'{pre}Logo check for team {snap.id}: changed while checking, will check again next run ({type(e).__name__}).')
                continue
        WROTE[0] += 1
        log(f'{pre}Logo check: team {snap.id} logo ' + (f"REMOVED ({', '.join(bad)} likely)" if bad else 'ok'))


def list_leagues(db):
    """Every league in the league layout, league 1 first (by league number; the test league 0 last)."""
    out = []
    for d in db.collection('leagues').stream():
        READS[0] += 1
        if (d.to_dict() or {}).get('archived'):
            continue  # archived leagues are not updated
        num = str((d.to_dict() or {}).get('number') or '')
        out.append((int(num) if num.isdigit() and int(num) > 0 else 10 ** 6, d.id))  # test league 0 runs last
    return [L for _, L in sorted(out)]


def load_shared(db):
    """The shared Big Ten feed and the player list, under the job's original record names."""
    st = {}
    inv = {v: k for k, v in FEED_DOC.items()}
    for d in db.collection('feed').stream():
        st[inv.get(f'feed/{d.id}', f'feed/{d.id}')] = d.to_dict()
        READS[0] += 1
    for d in db.collection('players').stream():
        st[f'players/{d.id}'] = d.to_dict()
        READS[0] += 1
    return st


def load_league(db, league, shared):
    """One league's records plus the shared ones, under the job's original record names."""
    st = dict(shared)
    inv = {v: k for k, v in LEAGUE_DOC.items()}
    base = f'leagues/{league}'
    for d in db.collection(f'{base}/config').stream():
        st[inv.get(f'config/{d.id}', f'league/{d.id}')] = d.to_dict()
        READS[0] += 1
    for c in COLLECTIONS:
        if c in ('league', 'players'):
            continue
        for d in db.collection(f'{base}/{c}').stream():
            st[f'{c}/{d.id}'] = d.to_dict()
            READS[0] += 1
    return json.loads(json.dumps(st, default=str))


def flush(db, writes, dry, league, keys=False):
    """Write (path, data, merge) records for `league` (None: the original single league layout)."""
    global LEAGUE
    LEAGUE = league or ''
    WROTE[0] += len(writes)
    for path, data, merge in writes:
        if dry or db is None:
            if keys:  # the lock watch's dry run lists field names
                log(f'[dry run] {"update" if merge else "set"} {db_path(path)}: ' + (json.dumps(data, default=str) if os.environ.get('SYNC_FULL_LOG') else ', '.join(data)))
            else:
                log(f'[dry run] {"merge" if merge else "set"} {db_path(path)}: {json.dumps(data) if os.environ.get("SYNC_FULL_LOG") else json.dumps(data)[:300]}')
        else:
            db.document(db_path(path)).set(data, merge=merge)


def get_db(a):
    if getattr(a, 'fake_db', None):
        from migrate import Fake
        return Fake(json.load(open(a.fake_db)))
    return firestore_client()


def leagues_to_run(a):
    """[(league id or None, state)], and the database. League layout: every league; otherwise the original layout."""
    if a.state:
        return [(None, json.load(open(a.state)))], None
    db = get_db(a)
    if LAYOUT:
        shared = load_shared(db)
        return [(L, load_league(db, L, shared)) for L in list_leagues(db)], db
    return [(None, load_state(db))], db


def main():
    global SCORING
    ap = argparse.ArgumentParser()
    ap.add_argument('--dry-run', action='store_true')
    ap.add_argument('--state', help='read league data from this JSON file instead of Firebase (testing)')
    ap.add_argument('--fake-db', help='use this {path: data} JSON file as the database (testing; implies the league layout)')
    ap.add_argument('--fake-out', help='with --fake-db: save the database here after the writes (testing)')
    ap.add_argument('--hoopr-dir', help='read hoopR parquet files from this folder (testing)')
    ap.add_argument('--now', help='pretend the time is this ISO time (testing)')
    ap.add_argument('--covers', help='read the Covers injury page from this saved HTML file (testing)')
    ap.add_argument('--lock-watch', type=int, metavar='MINUTES', help='wait for a round lock within MINUTES and record it at the tip')
    a = ap.parse_args()
    if a.fake_db:
        globals()['LAYOUT'] = True
    if a.lock_watch:
        return lock_watch(a, a.lock_watch)
    now = dt.datetime.fromisoformat(a.now) if a.now else dt.datetime.now(dt.timezone.utc)
    now_ms = int(now.timestamp() * 1000)
    now_et = now.astimezone(ET)
    iso = now.astimezone(dt.timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    dry = a.dry_run or (a.state and not a.fake_db)

    leagues, db = leagues_to_run(a)
    if LAYOUT:
        names = [L for L, _ in leagues]
        log(f"League: {names[0]}" if len(names) == 1 else f"Leagues ({len(names)}): {', '.join(names)}")
    skipped = [L for L, st in leagues if 'league/config' not in st]
    for L in skipped:
        log(f'League {L}: not set up yet (no league setup), skipped.')
    leagues = [(L, st) for L, st in leagues if 'league/config' in st]
    if not leagues:
        log('No league in the database yet (league/config missing). Nothing to do.')
        return
    multi = len(leagues) > 1
    hr = load_hoopr(a.hoopr_dir)
    box, sched = hr['box'], hr['sched']
    log(f"hoopR data: {len(box)} player lines, games through {sched[sched['status_type_completed'].fillna(False).astype(bool)]['ymd'].max()}")

    # ------------------------------------------------ shared Big Ten work (once), scored with the default rules
    SCORING = SC_DEFAULT
    L0, state0 = leagues[0]
    shared_writes = []  # (path, data, merge)
    hub0 = Hub(state0)
    try:
        base = hub0.ev(JS_BASE)
        fix_sites(sched, base)
        match = build_matcher(hub0, base, box)

        # 1. tip times
        tips_doc = state0.get('league/tips') or {}
        have = dict(tips_doc.get('times') or {})
        add = new_tips(base, sched, have, now_et)
        if add:
            shared_writes.append(('league/tips', {'times': add}, True))
            have.update(add)
            log(f'Tip times added: {len(add)}')

        # 1b. ESPN ids for live scoring on the website: league game -> ESPN event, ESPN player -> pool player, ESPN team -> key
        ev = {}
        for g in base['games']:
            r = match_game(sched, g)
            if r is not None:
                ev[str(g['id'])] = str(r['game_id'])
        b1g = box[box['team_id'].isin(ID2K.keys())]
        ath = {}
        for aid in b1g['athlete_id'].astype(str).unique():
            pid = match.get(aid)
            if pid:
                ath[aid] = pid
        espn = {'ev': ev, 'ath': ath, 'team': {str(v): k for k, v in ESPN.items()}, 'jersey': jersey_numbers(base, b1g, match)}
        cur_espn = state0.get('league/espn') or {}
        if {k: cur_espn.get(k) for k in espn} != espn:
            shared_writes.append(('league/espn', {**espn, 'updatedAt': iso}, False))
            log(f'ESPN ids for live scoring: {len(ev)} games, {len(ath)} players')

        # season to date stats (needed by the round fills: postponed games use season averages)
        prev = state0.get('league/curstats') or {}
        cs, unmatched = compute_curstats(box, sched, match, prev)

        # ------------------------------------------------ league work (each league in turn, with its own scoring)
        for i, (L, state) in enumerate(leagues):
            pre = f'[{L}] ' if multi else ''
            writes = []
            hub = hub0 if i == 0 else None
            try:
                set_scoring(state)
                if hub is None:
                    hub = Hub(state)
                baseL = base if i == 0 else hub.ev(JS_BASE)
                # 2. lock rounds
                lk, locked = lock_rounds(hub, state, have, now_ms, writes)
                for n, newly in progress_rounds(hub, state, have, now_ms, writes):
                    log(f'{pre}Round {n}: round lineups updated ({newly} player spots newly frozen at their tips)')
                if locked:
                    log(f'{pre}Rounds locked:', ', '.join(map(str, locked)))
                elif not lk['ready']:
                    log(f'{pre}Rosters are not all set yet (draft not done), so no rounds were locked.')
                if hub.errors:
                    log(f'{pre}Page warnings:', '; '.join(hub.errors[:5]))
                # 3. box scores
                rounds_by_n = {r['n']: r for r in baseL['rounds']}
                team_games = {k: [] for k in ESPN}
                for n in sorted(rounds_by_n):
                    for e in rounds_by_n[n]['games']:
                        team_games[e['team']].append(e['gid'])
                ctx = {'team_games': team_games, 'pp': {str(k): v for k, v in (baseL.get('pp') or {}).items()}, 'pl': baseL['pl'],
                       'locks': {R['n']: R['lock'] for R in lk['rounds']}, 'now_ms': now_ms, 'today': now_et.strftime('%Y-%m-%d'),
                       'cs': cs_for_league(cs)}
                for n, rnd in rounds_by_n.items():
                    path = f'rounds/r{n}'
                    doc = state.get(path)
                    if not doc or not doc.get('lineups'):
                        continue
                    s, t, flags, through, waiting, notes, fixed = fill_round(doc, rnd, baseL, sched, box, match, ctx)
                    if fixed:
                        log(f"{pre}Round {n}: corrected {len(fixed)} auto filled player lines to match the official box score" + (' (round is final)' if doc.get('final') is True else '') + ': ' + ', '.join(fixed))
                    for w in waiting:
                        log(f'{pre}Round {n}: box score not posted yet for {w}')
                    if notes:
                        writes.append((path, {'pp': notes}, True))
                        for k, v in notes.items():
                            log(f'{pre}Round {n}, {k}: {v}')
                    if s or t:
                        through_md = mdY(dt.datetime.strptime(through, '%Y-%m-%d'))[:-6] if through else ''
                        # Only send maps that have lines: in a merge write an empty map replaces the stored one (wiping it).
                        upd = {k: v for k, v in (('stats', s), ('teams', t), ('autoFilled', flags)) if v}
                        upd['auto'] = {'updatedAt': iso, 'through': through_md, 'sources': ['ESPN box scores via sportsdataverse hoopR']}
                        writes.append((path, upd, True))
                        if len(s) > len(fixed) or t:
                            log(f'{pre}Round {n}: filled {len(s) - len(fixed)} player lines and {len(t)} team lines')
                if multi and not writes:
                    log(f'{pre}nothing to change.')
                flush(db, writes, dry, L)
                check_logos(db, L, dry, pre)
            except Exception as e:  # one league's problem never stops the others
                log(f'{pre}ERROR, this league was skipped this run: {type(e).__name__}: {e}')
                if not multi:
                    raise
            finally:
                if hub is not None and hub is not hub0:
                    hub.close()
    finally:
        hub0.close()
        SCORING = SC_DEFAULT

    # 4. season to date stats (shared)
    if cs['players'] != (prev.get('players') or {}) or cs['teams'] != (prev.get('teams') or {}) or cs['asOf'] != prev.get('asOf'):
        shared_writes.append(('league/curstats', {**cs, 'updatedAt': iso}, False))
        log(f"Current stats: {len(cs['players'])} players, {len(cs['teams'])} teams, games through {cs['asOf']}")
    else:
        log('Current stats unchanged.')
    if unmatched:
        log('Players with 12+ minutes not in the pool:', '; '.join(sorted(unmatched)))

    # 5. injuries: the Covers report every run (feed/injuries.json from the old Claude task is the fallback)
    cur = state0.get('league/injuries') or {}
    manual = {k: v for k, v in (cur.get('players') or {}).items() if v.get('manual')}
    inj = None
    try:
        html = fetch_covers(a.covers)
        b = played(box[box['team_id'].isin(ID2K.keys())]).copy()
        b['pid'] = b['athlete_id'].astype(str).map(match)
        ymd = sched.drop_duplicates('game_id').set_index('game_id')['ymd']
        b['ymd'] = b['game_id'].map(ymd)
        last_played = b[b['pid'].notna()].groupby('pid')['ymd'].max().to_dict()
        found, teams, unm = covers_injuries(html, base, last_played, now_et.date(), cur.get('players') or {})
        if len(teams) < 15:
            log(f'Covers injury page: only {len(teams)} Big Ten teams found, so the injury report was left as it is.')
        else:
            players = dict(manual)
            for k, v in found.items():
                players.setdefault(k, v)
            inj = {'asOf': mdY(now_et), 'updatedAt': iso, 'source': 'Covers', 'players': players}
            if unm:
                log('Covers injuries not matched to a pool player:', '; '.join(unm))
    except Exception as e:  # network or page change
        log(f'Covers injury page could not be read ({type(e).__name__}: {e}); injury report left as it is.')
    if inj is not None:
        if inj['players'] != (cur.get('players') or {}) or inj['asOf'] != cur.get('asOf'):
            shared_writes.append(('league/injuries', inj, False))
            olds = cur.get('players') or {}
            chg = [f"{pid} {(olds.get(pid) or {}).get('s', '-')}>{(inj['players'].get(pid) or {}).get('s', '-')}"
                   for pid in sorted(set(olds) | set(inj['players'])) if (olds.get(pid) or {}).get('s') != (inj['players'].get(pid) or {}).get('s')]
            log(f"Injury report (Covers): {len(inj['players'])} tagged players" + (f"; changes: {', '.join(chg)}" if chg else '; no status changes'))
        else:
            log('Injury report unchanged.')
    else:
        feed_path = os.path.join(ROOT, 'feed', 'injuries.json')
        if os.path.isfile(feed_path):
            feed = json.load(open(feed_path))
            if (feed.get('updatedAt') or '') > (cur.get('updatedAt') or ''):
                ids = {p['id'] for p in base['players']}
                players = dict(manual)
                for k, v in (feed.get('players') or {}).items():
                    if k in ids and k not in players:
                        players[k] = {**v, 'manual': False}
                shared_writes.append(('league/injuries', {'asOf': feed.get('asOf', ''), 'updatedAt': feed['updatedAt'], 'players': players}, False))
                log(f'Injury report (feed file): {len(players)} tagged players (as of {feed.get("asOf", "")})')

    # 6. game log file (a site file, committed by the workflow when it changes)
    gl_path = os.path.join(ROOT, 'gamelog.json')
    if os.path.isfile(gl_path):
        old = json.load(open(gl_path))
        gl = build_gamelog(box, sched, match, base, old)
        if gl != old:
            n27 = sum(1 for v in gl.values() if isinstance(v, list) for r in v if r[0] == 2027)
            if dry or db is None or a.fake_db:  # never write the site file during a test run
                log(f"[dry run] game log: {n27} games this season, through {gl['_meta']['asOf']}")
            else:
                with open(gl_path, 'w') as f:
                    json.dump(gl, f, separators=(',', ':'), ensure_ascii=False)
                log(f"Game log updated: {n27} games this season, through {gl['_meta']['asOf']}")

    tl_path = os.path.join(ROOT, 'teamlog.json')
    if os.path.isfile(tl_path):
        old = json.load(open(tl_path))
        tl = build_teamlog(sched, old)
        if tl != old:
            if dry or db is None or a.fake_db:
                log(f"[dry run] team log through {tl['_meta']['asOf']}")
            else:
                with open(tl_path, 'w') as f:
                    json.dump(tl, f, separators=(',', ':'), ensure_ascii=False)
                log(f"Team log updated through {tl['_meta']['asOf']}")

    # write the shared records (feed/ in the league layout)
    flush(db, shared_writes, dry, L0)
    if not WROTE[0]:
        log('Nothing changed.')
    if a.fake_db and a.fake_out and not dry:
        json.dump(db.docs, open(a.fake_out, 'w'))
    if READS[0]:
        log(f'Database reads this run: about {READS[0]}.')
    summ = os.environ.get('GITHUB_STEP_SUMMARY')
    if summ:
        with open(summ, 'a') as f:
            f.write('### League update\n\n' + '\n'.join('- ' + x for x in LOG) + '\n')

if __name__ == '__main__':
    main()

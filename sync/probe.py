"""Temporary read only check of round docs (prints counts, no secrets)."""
import json, sys
sys.path.insert(0, 'sync')
import sync
db = sync.firestore_client()
for n in (1, 2):
    d = db.document(f'rounds/r{n}').get().to_dict() or {}
    st, tm, af = d.get('stats') or {}, d.get('teams') or {}, d.get('autoFilled') or {}
    lu = d.get('lineups') or {}
    pids = sorted({p for v in lu.values() for p in (v.get('starters') or []) + (v.get('reserves') or [])})
    have = [p for p in pids if (st.get(p) or {}).get('min') not in (None, '')]
    print(f"r{n}: keys={sorted(d)} final={d.get('final')} lineups={len(lu)} lineup players={len(pids)} with stats={len(have)} stats entries={len(st)} teams={len(tm)} autoFilled={len(af)} auto={d.get('auto')}")
    for p in ('pryce-sandfort-neb', 'josh-reed-psu', 'ethan-brown-ill'):
        print('  ', p, st.get(p), af.get(p))
    print('   missing sample:', [p for p in pids if p not in have][:12])

// Checks firestore.rules (and the later firestore.cleanup.rules) against the Firestore emulator.
// Run by the "Rules test" workflow: firebase emulators:exec --only firestore "node test.mjs <rules file>"
import { readFileSync } from 'node:fs';
import { initializeTestEnvironment, assertSucceeds, assertFails } from '@firebase/rules-unit-testing';
import { doc, getDoc, setDoc, deleteDoc, collection, getDocs } from 'firebase/firestore';

const file = process.argv[2];
const cleanup = true; // the original layout is a read only backup since Dec 19
const env = await initializeTestEnvironment({ projectId: 'demo-b1g', firestore: { rules: readFileSync(file, 'utf8'), host: '127.0.0.1', port: 8080 } });
const L = 'leagues/b1g-hoops-2026';
const seed = {
  // original layout
  'meta/admins': { uids: ['nick', 'oldadmin'] }, 'secret/league': { code: 'hoops' }, 'league/config': { name: 'B1G' },
  'league/links': { map: { cnick: 'nick' } }, 'members/coach1': { code: 'hoops' }, 'rounds/r1': { n: 1 },
  'rosters/j_coach1': { starters: [] }, 'profiles/coach1': { name: 'C1' }, 'players/p1': { name: 'P' },
  'contacts/coach1': { email: 'c1@x' }, 'contacts/coach2': { email: 'c2@x' },
  // new layout
  'site/settings': { owners: ['nick'], allowAnyoneToCreate: false }, 'feed/curstats': { asOf: 'x' },
  [L]: { name: 'B1G' }, [`${L}/config/main`]: { name: 'B1G' }, [`${L}/config/links`]: { map: { cnick: 'nick', cteam2: 'coach2' } },
  [`${L}/secret/invite`]: { code: 'hoops' }, [`${L}/_migration/copy`]: { at: 'x' },
  [`${L}/members/coach1`]: { code: 'hoops', role: 'coach' }, [`${L}/members/coach2`]: { code: 'hoops', role: 'coach', cid: 'cteam2' },
  [`${L}/members/kay`]: { role: 'cocommish' }, [`${L}/members/boss`]: { role: 'commissioner' }, [`${L}/members/kay2`]: { role: 'cocommish' },
  [`${L}/members/nick`]: { role: 'commissioner' }, 'users/coach1': { leagues: { 'b1g-hoops-2026': { num: '1' } } }, [`${L}/rounds/r1`]: { n: 1 }, [`${L}/rosters/j_coach1`]: { starters: [] },
  [`${L}/rosters/cteam2`]: { starters: [] }, [`${L}/logos/j_coach1`]: { url: 'a', locked: false }, [`${L}/logos/cteam2`]: { url: 'a', locked: true },
  [`${L}/logolog/a`]: { by: 'x' },
  'leagues/other/config/main': { name: 'Other' }, 'leagues/other/members/zed': { role: 'commissioner' },
};
await env.withSecurityRulesDisabled(async c => { const f = c.firestore(); for (const [p, v] of Object.entries(seed)) await setDoc(doc(f, p), v); });

const g = (uid, ver = true) => env.authenticatedContext(uid, { email: uid + '@x.com', email_verified: ver }).firestore();
const anon = env.unauthenticatedContext().firestore();
let pass = 0, fail = 0;
async function t(name, ok, p) {
  try { await (ok ? assertSucceeds(p) : assertFails(p)); pass++; }
  catch (e) { fail++; console.log(`FAIL: ${name} (expected ${ok ? 'allowed' : 'denied'})`, e.message?.slice(0, 140)); }
}
const rd = (db, p) => getDoc(doc(db, p)), wr = (db, p, v) => setDoc(doc(db, p), v), ls = (db, p) => getDocs(collection(db, p));
const nick = g('nick'), coach1 = g('coach1'), coach2 = g('coach2'), kay = g('kay'), stranger = g('stranger'), oldadmin = g('oldadmin'), zed = g('zed'), boss = g('boss');

// ---- new layout
await t('coach reads league setup', true, rd(coach1, `${L}/config/main`));
await t('coach reads a round', true, rd(coach1, `${L}/rounds/r1`));
await t('coach reads the league record', true, rd(coach1, L));
await t('coach cannot read the league password', false, rd(coach1, `${L}/secret/invite`));
await t('coach cannot read the copy record', false, rd(coach1, `${L}/_migration/copy`));
await t('coach cannot read logo history', false, rd(coach1, `${L}/logolog/a`));
await t('coach reads own member record', true, rd(coach1, `${L}/members/coach1`));
await t('coach cannot read another member record', false, rd(coach1, `${L}/members/coach2`));
await t('coach cannot list members', false, ls(coach1, `${L}/members`));
await t('coach cannot change league setup', false, wr(coach1, `${L}/config/main`, { name: 'X' }));
await t('coach cannot make himself commissioner', false, wr(coach1, `${L}/members/coach1`, { code: 'hoops', role: 'commissioner' }));
await t('coach saves own roster (joined team)', true, wr(coach1, `${L}/rosters/j_coach1`, { starters: ['a'] }));
await t('coach saves own roster (linked team)', true, wr(coach2, `${L}/rosters/cteam2`, { starters: ['a'] }));
await t('coach cannot save another roster', false, wr(coach1, `${L}/rosters/cteam2`, { starters: ['a'] }));
await t('coach logs own change', true, wr(coach2, `${L}/changes/c1`, { by: 'coach2', coach: 'cteam2' }));
await t('coach cannot log a change for another team', false, wr(coach1, `${L}/changes/c2`, { by: 'coach1', coach: 'cteam2' }));
await t('coach cannot log a change as someone else', false, wr(coach1, `${L}/changes/c3`, { by: 'coach2', coach: 'j_coach1' }));
await t('coach saves own names', true, wr(coach1, `${L}/coachlu/coach1`, { name: 'C' }));
await t('coach cannot save another coach names', false, wr(coach1, `${L}/coachlu/coach2`, { name: 'C' }));
await t('coach saves own logo', true, wr(coach1, `${L}/logos/j_coach1`, { url: 'b', locked: false }));
await t('coach cannot lock own logo', false, wr(coach1, `${L}/logos/j_coach1`, { url: 'b', locked: true }));
await t('coach cannot change a locked logo', false, wr(coach2, `${L}/logos/cteam2`, { url: 'b', locked: false }));
await t('coach reads the shared feed', true, rd(coach1, 'feed/curstats'));
await t('coach cannot write the shared feed', false, wr(coach1, 'feed/curstats', { asOf: 'y' }));
await t('coach reads site settings', true, rd(coach1, 'site/settings'));
await t('coach cannot change site settings', false, wr(coach1, 'site/settings', { owners: ['coach1'] }));
await t('coach cannot see another league', false, rd(coach1, 'leagues/other/config/main'));
await t('other league commissioner cannot see this league', false, rd(zed, `${L}/config/main`));
await t('other league commissioner cannot read this league password', false, rd(zed, `${L}/secret/invite`));
await t('co commissioner changes league setup', true, wr(kay, `${L}/config/main`, { name: 'B1G!' }));
await t('co commissioner reads the password', true, rd(kay, `${L}/secret/invite`));
await t('co commissioner lists members', true, ls(kay, `${L}/members`));
await t('co commissioner updates a coach (team)', true, wr(kay, `${L}/members/coach2`, { code: 'hoops', role: 'coach', cid: 'cteam2' }));
await t('co commissioner cannot change site settings', false, wr(kay, 'site/settings', { owners: ['kay'] }));
await t('co commissioner cannot read the copy record', false, rd(kay, `${L}/_migration/copy`));
// ---- roles (Dec 20)
await t('co commissioner cannot make a coach co commissioner', false, wr(kay, `${L}/members/coach2`, { code: 'hoops', role: 'cocommish', cid: 'cteam2' }));
await t('co commissioner cannot make himself commissioner', false, wr(kay, `${L}/members/kay`, { role: 'commissioner' }));
await t('co commissioner cannot demote another co commissioner', false, wr(kay, `${L}/members/kay2`, { role: 'coach' }));
await t('co commissioner cannot remove the commissioner', false, deleteDoc(doc(kay, `${L}/members/boss`)));
await t('co commissioner cannot remove another co commissioner', false, deleteDoc(doc(kay, `${L}/members/kay2`)));
await t('co commissioner cannot add a co commissioner', false, wr(kay, `${L}/members/new9`, { role: 'cocommish' }));
await t('co commissioner adds a coach', true, wr(kay, `${L}/members/new8`, { role: 'coach', name: 'N8' }));
await t('co commissioner removes a coach', true, deleteDoc(doc(kay, `${L}/members/new8`)));
await t('commissioner makes a coach co commissioner', true, wr(boss, `${L}/members/coach2`, { code: 'hoops', role: 'cocommish', cid: 'cteam2' }));
await t('new co commissioner can change league setup', true, wr(coach2, `${L}/config/main`, { name: 'B1G' }));
await t('commissioner makes him a coach again', true, wr(boss, `${L}/members/coach2`, { code: 'hoops', role: 'coach', cid: 'cteam2' }));
await t('demoted coach can no longer change league setup', false, wr(coach2, `${L}/config/main`, { name: 'X' }));
await t('commissioner removes a co commissioner', true, deleteDoc(doc(boss, `${L}/members/kay2`)));
await t('commissioner cannot demote the Site Owner', false, wr(boss, `${L}/members/nick`, { role: 'coach' }));
await t('commissioner cannot remove the Site Owner', false, deleteDoc(doc(boss, `${L}/members/nick`)));
await t('Site Owner changes any role', true, wr(nick, `${L}/members/boss`, { role: 'commissioner' }));
await t('coach cannot change roles', false, wr(coach2, `${L}/members/coach2`, { code: 'hoops', role: 'commissioner', cid: 'cteam2' }));
await t('own my leagues record readable', true, rd(coach1, 'users/coach1'));
await t('own my leagues record writable', true, wr(coach2, 'users/coach2', { leagues: { 'b1g-hoops-2026': { num: '1' } } }));
await t('another person\'s my leagues record not readable', false, rd(coach2, 'users/coach1'));
await t('another person\'s my leagues record not writable', false, wr(coach2, 'users/coach1', { leagues: {} }));
await t('site owner lists all leagues', true, ls(nick, 'leagues'));
await t('a coach cannot list all leagues', false, ls(coach1, 'leagues'));
await t('site owner changes league setup without a member record', true, wr(nick, `${L}/config/main`, { name: 'B1G' }));
await t('site owner writes the shared feed', true, wr(nick, 'feed/curstats', { asOf: 'z' }));
await t('site owner reads another league', true, rd(nick, 'leagues/other/config/main'));
await t('site owner reads the copy record', true, rd(nick, `${L}/_migration/copy`));
await t('nobody writes the copy record from the site', false, wr(nick, `${L}/_migration/copy`, { at: 'y' }));
await t('stranger cannot read the league', false, rd(stranger, `${L}/config/main`));
await t('unverified email cannot join', false, wr(g('newbie', false), `${L}/members/newbie`, { code: 'hoops', name: 'N' }));
await t('verified, wrong password cannot join', false, wr(g('newbie2'), `${L}/members/newbie2`, { code: 'nope' }));
await t('verified, right password joins as coach', true, wr(g('newbie3'), `${L}/members/newbie3`, { code: 'hoops', name: 'N' }));
await t('cannot join as commissioner', false, wr(g('newbie4'), `${L}/members/newbie4`, { code: 'hoops', role: 'commissioner' }));
await t('cannot join for someone else', false, wr(g('newbie5'), `${L}/members/other5`, { code: 'hoops' }));
await t('a joined coach reads the league', true, rd(g('newbie3'), `${L}/rounds/r1`));
await t('a coach can leave', true, deleteDoc(doc(coach1, `${L}/members/coach1`)));
await t('only the site owner creates leagues', false, wr(kay, 'leagues/new1', { name: 'N' }));
await t('site owner creates a league', true, wr(nick, 'leagues/new2', { name: 'N' }));
await t('profiles readable when signed in', true, rd(stranger, 'profiles/coach1'));
await t('own profile writable', true, wr(coach2, 'profiles/coach2', { name: 'C2' }));
await t('another profile not writable', false, wr(coach2, 'profiles/coach1', { name: 'C2' }));
await t('players readable when signed in', true, rd(coach2, 'players/p1'));
await t('coach cannot change players', false, wr(coach2, 'players/p1', { name: 'Q' }));
await t('site owner changes players', true, wr(nick, 'players/p1', { name: 'P' }));
await t('own contact readable', true, rd(coach2, 'contacts/coach2'));
await t('another contact not readable', false, rd(coach2, 'contacts/coach1'));
await t('site owner lists contacts', true, ls(nick, 'contacts'));
await t('signed out reads nothing (league)', false, rd(anon, `${L}/config/main`));
await t('signed out reads nothing (feed)', false, rd(anon, 'feed/curstats'));
await t('old commissioner list does not reach the new layout', false, wr(oldadmin, `${L}/config/main`, { name: 'X' }));
await t('old commissioner list cannot read the new password', false, rd(oldadmin, `${L}/secret/invite`));

// ---- original layout
if (!cleanup) {
  await t('original: member reads a round', true, rd(coach1, 'rounds/r1'));
  await t('original: commissioner changes setup', true, wr(nick, 'league/config', { name: 'B1G' }));
  await t('original: coach saves own roster', true, wr(coach1, 'rosters/j_coach1', { starters: ['x'] }));
  await t('original: stranger cannot read', false, rd(stranger, 'rounds/r1'));
  await t('original: unverified email cannot join', false, wr(g('nv', false), 'members/nv', { code: 'hoops' }));
  await t('original: verified email joins', true, wr(g('vv'), 'members/vv', { code: 'hoops' }));
  await t('original: coach cannot read the password', false, rd(coach1, 'secret/league'));
} else {
  await t('backup: site owner reads the original layout', true, rd(nick, 'rounds/r1'));
  await t('backup: site owner cannot write the original layout', false, wr(nick, 'rounds/r1', { n: 2 }));
  await t('backup: coach cannot read the original layout', false, rd(coach1, 'rounds/r1'));
  await t('backup: old commissioner list has no access', false, rd(oldadmin, 'league/config'));
  await t('backup: nobody joins the original layout', false, wr(g('vv'), 'members/vv', { code: 'hoops' }));
}
console.log(`${file}: ${pass} passed, ${fail} failed`);
await env.cleanup();
process.exit(fail ? 1 : 0);

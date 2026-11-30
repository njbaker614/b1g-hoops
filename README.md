# B1G Hoops Fantasy League

Live site: https://njbaker614.github.io/b1g-hoops/

Big Ten men's basketball fantasy league hub for the 2026-27 season: draft board, player and team pools with daily projections, game logs, roster summary with drag and drop lineups, head to head matchups, round schedule, playoff bracket, results, standings and commissioner tools.

## How it is built
- `index.html` is the whole app (one page, no build step).
- `firebase-shim.js` connects the page to Firebase: Firestore for league data and Google sign-in for coaches.
- `firebase-config.js` holds the Firebase web app settings (public by design).
- `firestore.rules` are the database security rules: signed in people can read; only the commissioner writes league data; each coach can save only his own lineup moves.
- `gamelog.json` is the historical box score log used by the Game Log page.

## Daily update

`.github/workflows/daily-update.yml` runs `sync/sync.py` every hour. It reads ESPN box scores and
the schedule from the sportsdataverse hoopR data, runs the hub page's own round and lineup code in a
headless browser, and writes tip times, lineup locks, box score lines, season to date stats and the
injury report to Firebase. Injury tags come from the Covers college basketball injury page
(read every run; Big Ten players only, a report is dropped once the player has played since, and the
commissioner's manual tags always win). `feed/injuries.json` is only a fallback if Covers cannot be read. It needs the repository secret
`FIREBASE_SERVICE_ACCOUNT` (the Firebase service account key JSON). Run it any time from the
Actions tab with **Run workflow**. Test locally with `python sync/sync.py --dry-run`.

`.github/workflows/lock-watch.yml` runs every hour at :47. When a round's first tip is within 80
minutes, it waits for the tip and records that round's lineups within seconds (`sync.py --lock-watch 80`),
so a lineup change made after the tip can never count. The hourly update still locks any round it misses.

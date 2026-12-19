/* Firebase web app settings for the b1g-hoops project (public by design; the data is protected by firestore.rules). */
window.FIREBASE_CONFIG = {
  apiKey: "AIzaSyCikAMkbTGBw-u_5Zj3wSbt3FgkAgeESxE",
  authDomain: "b1g-hoops.firebaseapp.com",
  projectId: "b1g-hoops",
  storageBucket: "b1g-hoops.firebasestorage.app",
  messagingSenderId: "379797329009",
  appId: "1:379797329009:web:460d3cda3e43c38452f7d0"
};

/* Multiple leagues (switched Dec 2026): the league this site shows. Its records live in leagues/<id>/ in the database.
   Remove this line to go back to the original layout (see sync/migrate.py rollback). */
window.B1G_LEAGUE = 'b1g-hoops-2026';
/* League numbers in the address (njbaker614.github.io/b1g-hoops/1/home). New leagues use their number as their folder
   name, so only the first needs listing. */
window.B1G_LEAGUE_NUMBERS = { 1: 'b1g-hoops-2026' };
window.B1G_BASE = '/b1g-hoops/';
/* A direct visit to /b1g-hoops/1/home is served 404.html, which sends it here as /b1g-hoops/?r=1/home: put the address
   back, and make every relative file (gamelog.json, icons) load from /b1g-hoops/ whatever the address shows. */
(function () {
  try {
    var u = new URL(location.href), r = u.searchParams.get('r');
    if (r !== null && u.pathname === window.B1G_BASE) {
      u.searchParams.delete('r');
      history.replaceState(null, '', window.B1G_BASE + r.replace(/^\/+/, '') + u.search + u.hash);
    }
    var b = document.createElement('base'); b.href = window.B1G_BASE; document.head.appendChild(b);
  } catch (e) {}
})();

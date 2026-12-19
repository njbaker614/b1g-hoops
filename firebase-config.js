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

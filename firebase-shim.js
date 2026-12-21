/* Connects the league hub to Firebase (Firestore + Google sign-in).
   It provides window.claude.use('db') and use('user') with the same calls the hub already makes,
   so the hub page itself did not need rewriting. Settings live in firebase-config.js. */
(function(){
  const V='10.12.2';const CDN=`https://www.gstatic.com/firebasejs/${V}/`;
  let ready=null;let holdReload=false;
  const INVITE=(()=>{try{return new URLSearchParams(location.search).get('invite')||''}catch(e){return ''}})();
  /* Commissioner invite link (Stage 5): ?commish=<code> makes the signed in person this league's commissioner. */
  const COMMISH=(()=>{try{return new URLSearchParams(location.search).get('commish')||''}catch(e){return ''}})();
  let COMMISH_MSG='';
  const dropParam=k=>{try{const u=new URL(location.href);u.searchParams.delete(k);history.replaceState(null,'',u.pathname+u.search+u.hash)}catch(e){}};
  const dropInvite=()=>{try{if(INVITE){const u=new URL(location.href);u.searchParams.delete('invite');history.replaceState(null,'',u.pathname+u.search+u.hash)}}catch(e){}};
  const clean=v=>JSON.parse(JSON.stringify(v));
  function init(){
    if(ready)return ready;
    ready=(async()=>{
      const cfg=window.FIREBASE_CONFIG;
      if(!cfg||!cfg.apiKey){bar({state:'nocfg'});return null}
      const [{initializeApp},fs,au]=await Promise.all([import(CDN+'firebase-app.js'),import(CDN+'firebase-firestore.js'),import(CDN+'firebase-auth.js')]);
      const app=initializeApp(cfg);const F=fs.getFirestore(app);const A=au.getAuth(app);
      const user=await new Promise(r=>{const un=au.onAuthStateChanged(A,u=>{un();r(u)})});
      au.onAuthStateChanged(A,u=>{if(!holdReload&&(u&&u.uid)!==(user&&user.uid))location.reload()});
      if(needsVerify(user)){try{await user.reload()}catch(e){}}/* picks up a just clicked verification link */
      let admins=null,member=false;
      if(user){
        if(LEAGUE()&&COMMISH&&!needsVerify(user)){
          const md=fs.doc(F,LPS('members/'+user.uid));
          try{let old={};try{const m=await fs.getDoc(md);if(m.exists())old=m.data()}catch(e){}
            await fs.setDoc(md,{...old,role:'commissioner',code:COMMISH,name:old.name||user.displayName||user.email||'',email:old.email||user.email||'',ts:old.ts||Date.now()});
            try{await fs.setDoc(fs.doc(F,'users/'+user.uid),{leagues:{[LEAGUE()]:{num:LNUM(),at:Date.now()}}},{merge:true})}catch(e){}
            try{await fs.deleteDoc(fs.doc(F,LPS('secret/commish')))}catch(e){} /* the invite works once */
            dropParam('commish');location.reload();return new Promise(()=>{})}
          catch(e){COMMISH_MSG='This commissioner invite link is no longer valid. Ask the Site Owner for a new one.';dropParam('commish')}
        }
        if(LEAGUE()){
          /* Multiple leagues: commissioner = this league's member record says so, or the Site Owner (site/settings). */
          let owner=false,role='';
          try{const s=await fs.getDoc(fs.doc(F,'site/settings'));owner=s.exists()&&(s.data().owners||[]).includes(user.uid)}catch(e){}
          try{const m=await fs.getDoc(fs.doc(F,LPS('members/'+user.uid)));if(m.exists()){member=true;role=m.data().role||'coach'}}catch(e){}
          if(owner)member=true;
          admins=(owner||role==='commissioner'||role==='cocommish')?[user.uid]:[];
          ROLE=owner?'owner':(member?role:'');
          /* My Leagues record (users/{uid}): make sure this league is listed for a member who has not been here since. */
          if(member&&role){try{const u=await fs.getDoc(fs.doc(F,'users/'+user.uid));const L=LEAGUE();
            if(!(u.exists()&&(u.data().leagues||{})[L]))await fs.setDoc(fs.doc(F,'users/'+user.uid),{leagues:{[L]:{num:LNUM(),at:Date.now()}}},{merge:true})}catch(e){}}
        }else{
        try{const s=await fs.getDoc(fs.doc(F,'meta/admins'));admins=s.exists()?(s.data().uids||[]):null}catch(e){admins=[]}
        if(admins&&admins.includes(user.uid))member=true;
        else{try{member=(await fs.getDoc(fs.doc(F,LPS('members/'+user.uid)))).exists()}catch(e){member=false}}
        }
        if(member)fs.setDoc(fs.doc(F,'profiles/'+user.uid),{name:user.displayName||String(user.email||'').split('@')[0],email:'',verified:!needsVerify(user)},{merge:true}).catch(()=>{});
      }
      const ctx={fs,F,A,au,user,admins,member};
      if(member)dropInvite();
      bar({state:user?'in':'out',ctx});
      if(user&&admins&&admins.includes(user.uid)&&!LEAGUE()){importOffer(ctx);
        fs.getDoc(fs.doc(F,LPS('secret/league'))).then(s=>{if(!s.exists())pwPanel(ctx,true)}).catch(()=>{})}
      return ctx;
    })().catch(e=>{console.error(e);bar({state:'err',msg:String(e.message||e)});return null});
    return ready;
  }
  function wrapDoc(c,p){const r=c.fs.doc(c.F,p);return{
    onSnapshot(cb,err){return c.fs.onSnapshot(r,s=>cb({exists:s.exists(),id:s.id,data:()=>s.data(),metadata:{fromCache:false}}),e=>{console.warn(p,e);err&&err(e)})},
    set:v=>c.fs.setDoc(r,clean(v)),update:v=>c.fs.setDoc(r,clean(v),{merge:true}),delete:()=>c.fs.deleteDoc(r),
    async get(){const s=await c.fs.getDoc(r);return{exists:s.exists(),id:s.id,data:()=>s.data()}}}}
  function wrapCol(c,p,cons=[]){return{
    orderBy:(f,d)=>wrapCol(c,p,[...cons,c.fs.orderBy(f,d)]),limit:n=>wrapCol(c,p,[...cons,c.fs.limit(n)]),
    doc:k=>wrapDoc(c,p+'/'+k),add:v=>c.fs.addDoc(c.fs.collection(c.F,p),clean(v)),
    onSnapshot(cb,err){return c.fs.onSnapshot(c.fs.query(c.fs.collection(c.F,p),...cons),q=>cb({docs:q.docs.map(d=>({id:d.id,data:()=>d.data()})),metadata:{fromCache:false}}),e=>{console.warn(p,e);err&&err(e)})}}}
  /* Join with a code (Stage 5): invites/<code> names the league; join it as a coach. */
  window.B1G_JOIN=async raw=>{const c=await init();if(!c||!c.user)return {err:'Sign in first (bottom right).'};
    if(needsVerify(c.user))return {err:'Verify your email first: click the link we sent, then reload this page.'};
    const code=String(raw||'').trim().toLowerCase();if(!code)return {err:'Enter the league password or code.'};
    let inv=null;try{const s=await c.fs.getDoc(c.fs.doc(c.F,'invites/'+code));if(s.exists())inv=s.data()}catch(e){return {err:'Could not look up that code. Try again.'}}
    if(!inv||!inv.league)return {err:'No league uses that code. Check it with your commissioner.'};
    const L=String(inv.league),num=String(inv.num||''),pw=String(inv.code||code);const md=c.fs.doc(c.F,'leagues/'+L+'/members/'+c.user.uid);
    try{const m=await c.fs.getDoc(md);if(m.exists())return {ok:true,num,already:true}}catch(e){}
    try{await c.fs.setDoc(md,{code:pw,name:c.user.displayName||c.user.email||'',email:c.user.email||'',ts:Date.now()});
      try{await c.fs.setDoc(c.fs.doc(c.F,'users/'+c.user.uid),{leagues:{[L]:{num,at:Date.now()}}},{merge:true})}catch(e){}
      return {ok:true,num}}catch(e){return {err:'That code did not work. It may have just changed; check with your commissioner.'}}};
  window.claude={async use(name){const c=await init();if(!c||!c.user||!c.member)return null;
    if(name==='db')return{doc:p=>wrapDoc(c,p),collection:p=>wrapCol(c,p)};
    if(name==='user'){const isAdm=()=>!!(c.admins&&c.admins.includes(c.user.uid));return{
      canEdit:async()=>isAdm(),isOwner:async()=>isAdm(),id:async()=>c.user.uid,role:async()=>ROLE||(isAdm()?'commissioner':'coach'),verified:async()=>!needsVerify(c.user),email:async()=>c.user.email||'',
      async profiles(ids){const out={};await Promise.all(ids.map(async id=>{try{const s=await c.fs.getDoc(c.fs.doc(c.F,'profiles/'+id));out[id]={name:s.exists()?(s.data().name||''):''}}catch(e){out[id]={name:''}}}));return out}}}
    return null}};
  /* Sign in bar */
  function el(h){const d=document.createElement('div');d.innerHTML=h;return d.firstElementChild}
  /* League data path from the page's league layer (multiple leagues); unchanged paths until the migration. */
  const LEAGUE=()=>window.B1G_LEAGUE||'';
  /* The league's number in the address (1 for b1g-hoops-2026; later leagues use their number as their folder). */
  const LNUM=()=>{const L=LEAGUE(),m=window.B1G_LEAGUE_NUMBERS||{};for(const k in m)if(m[k]===L)return String(k);return /^\d+$/.test(L)?L:''};
  let ROLE='';
  const LPS=p=>{const L=LEAGUE();if(!L)return p;return 'leagues/'+L+'/'+(p==='secret/league'?'secret/invite':p)};
  /* Email and password accounts must verify their email (Google accounts are verified by Google). */
  const needsVerify=u=>!!u&&!u.emailVerified&&(u.providerData||[]).some(x=>x&&x.providerId==='password');
  function bar({state,ctx,msg}){
    const go=()=>{let b=document.getElementById('fbBar');if(b)b.remove();
      const css='position:fixed;right:12px;bottom:12px;z-index:9999;background:#0E2A47;color:#fff;font:500 13px/1.3 system-ui,sans-serif;padding:10px 12px;border-radius:10px;box-shadow:0 6px 20px rgba(0,0,0,.25);display:flex;gap:10px;align-items:center;max-width:calc(100vw - 24px);flex-wrap:wrap';
      const btn='background:#E8702A;color:#fff;border:0;border-radius:6px;padding:6px 10px;font:600 13px system-ui;cursor:pointer';
      const ghost='background:transparent;color:#fff;border:1px solid rgba(255,255,255,.5);border-radius:6px;padding:5px 9px;font:500 12px system-ui;cursor:pointer';
      let h='';
      if(state==='nocfg')h=`<div id="fbBar" style="${css}">Database not connected yet (firebase-config.js is empty). Showing preseason data only.</div>`;
      else if(state==='err')h=`<div id="fbBar" style="${css}">Could not connect: ${msg.replace(/</g,'&lt;')}</div>`;
      else if(state==='out')h=`<div id="fbBar" style="${css}"><span>${INVITE?"<strong>You're invited to the league.</strong> Sign in to join.":'Sign in to see the league and set your lineup.'}</span><button id="fbIn" style="${btn}">Sign in with Google</button><button id="fbEm" style="${ghost}">Use email instead</button></div>`;
      else{const u=ctx.user;const adm=ctx.admins&&ctx.admins.includes(u.uid);
        const nm=(u.displayName||u.email||'Signed in').replace(/</g,'&lt;');
        const unv=needsVerify(u);const verBtn=`<button id="fbVer" style="${ghost}">Resend verification email</button>`;
        if(!ctx.member&&ctx.admins!==null&&unv)h=`<div id="fbBar" style="${css}"><span><strong>Verify your email first.</strong> We sent a link to ${(u.email||'').replace(/</g,'&lt;')}. Click it, then reload this page.</span>${verBtn}<button id="fbOut" style="${ghost}">Sign out</button></div>`;
        else if(!ctx.member&&ctx.admins!==null&&window.B1G_SITE_PAGE)h=`<div id="fbBar" style="${css}"><span>${nm}</span><button id="fbOut" style="${ghost}">Sign out</button></div>`;
        else if(!ctx.member&&ctx.admins!==null)h=`<div id="fbBar" style="${css}"><span><strong>This league is private.</strong> Enter the league password from the commissioner.${COMMISH_MSG?' <strong>'+COMMISH_MSG+'</strong>':''}${LEAGUE()&&window.B1G_BASE?` <a href="${window.B1G_BASE}join" style="color:#fff">Joining a different league?</a>`:''}</span><input id="fbCode" type="password" autocomplete="off" placeholder="League password" value="${INVITE.replace(/[&<>"]/g,'')}" style="padding:6px 8px;border-radius:6px;border:0;font:500 13px system-ui;min-width:150px"><button id="fbJoin" style="${btn}">Enter league</button><button id="fbOut" style="${ghost}">Sign out</button><span id="fbCodeMsg" style="flex-basis:100%;color:#FFC9A8;display:none"></span></div>`;
        else h=`<div id="fbBar" style="${css}"><span>${nm}${adm?' · '+({owner:'Site Owner',cocommish:'Co commissioner'}[ROLE]||'Commissioner'):''}${unv?' · <strong>email not verified</strong>':''}</span>${unv?verBtn:''}${ctx.admins===null?`<button id="fbClaim" style="${btn}">I am the commissioner</button>`:''}${adm?`<button id="fbPw" style="${ghost}">${LEAGUE()?'League members':'League password'}</button>`:''}<button id="fbOut" style="${ghost}">Sign out</button></div>`}
      b=el(h);document.body.appendChild(b);
      b.querySelector('#fbVer')?.addEventListener('click',async e=>{const t=e.currentTarget;try{await ctx.au.sendEmailVerification(ctx.user);t.textContent='Sent. Check your inbox and spam folder.';t.disabled=true}catch(er){t.textContent=(er&&er.code)==='auth/too-many-requests'?'Already sent. Try again later.':'Could not send. Try again.'}});
      b.querySelector('#fbIn')?.addEventListener('click',async()=>{const c=await init();try{await c.au.signInWithPopup(c.A,new c.au.GoogleAuthProvider())}catch(e){alert('Sign in failed: '+e.message)}});
      b.querySelector('#fbEm')?.addEventListener('click',()=>emailPanel());
      b.querySelector('#fbOut')?.addEventListener('click',async()=>{await ctx.au.signOut(ctx.A)});
      const jb=b.querySelector('#fbJoin');
      if(jb){const inp=b.querySelector('#fbCode'),m=b.querySelector('#fbCodeMsg');
        const tryJoin=async()=>{const code=(inp.value||'').trim().toLowerCase();if(!code){inp.focus();return}
          jb.disabled=true;jb.textContent='Checking…';
          try{await ctx.fs.setDoc(ctx.fs.doc(ctx.F,LPS('members/'+ctx.user.uid)),{code,name:ctx.user.displayName||ctx.user.email||'',email:ctx.user.email||'',ts:Date.now()});
            if(LEAGUE()){try{await ctx.fs.setDoc(ctx.fs.doc(ctx.F,'users/'+ctx.user.uid),{leagues:{[LEAGUE()]:{num:LNUM(),at:Date.now()}}},{merge:true})}catch(e){}}
            dropInvite();location.reload()}
          catch(e){m.style.display='block';m.textContent='That password is not right. Check with the commissioner and try again.';jb.disabled=false;jb.textContent='Enter league'}};
        jb.addEventListener('click',tryJoin);inp.addEventListener('keydown',e=>{if(e.key==='Enter')tryJoin()});if(INVITE)setTimeout(tryJoin,0)}
      b.querySelector('#fbPw')?.addEventListener('click',()=>{if(LEAGUE()&&window.B1G_OPEN_MEMBERS)window.B1G_OPEN_MEMBERS();else pwPanel(ctx)});
      b.querySelector('#fbClaim')?.addEventListener('click',async()=>{if(!confirm('Make this account the league commissioner? Only the first person can do this.'))return;try{await ctx.fs.setDoc(ctx.fs.doc(ctx.F,'meta/admins'),{uids:[ctx.user.uid]});location.reload()}catch(e){alert('Could not set commissioner: '+e.message)}});
    };
    if(document.body)go();else document.addEventListener('DOMContentLoaded',go);
  }
  /* Email and password sign in, for people without a Google account */
  function emailPanel(){
    document.getElementById('fbEmPanel')?.remove();
    const inp='width:100%;padding:8px;border:1px solid #bbb;border-radius:6px;font:500 14px system-ui;box-sizing:border-box;margin-top:3px';
    const lab='display:block;margin-top:8px;font-size:12px;color:#444';
    const p=el(`<div id="fbEmPanel" role="dialog" aria-label="Sign in with email" style="position:fixed;right:12px;top:12px;z-index:10000;background:#fff;color:#111;border:2px solid #0E2A47;font:500 13px/1.4 system-ui,sans-serif;padding:14px;border-radius:10px;width:min(360px,calc(100vw - 24px));max-height:calc(100vh - 110px);overflow:auto;box-shadow:0 8px 24px rgba(0,0,0,.25)">
      <div style="display:flex;justify-content:space-between;align-items:center"><strong id="fbEmTitle">Sign in with email</strong><button id="fbEmX" style="border:0;background:none;font-size:18px;cursor:pointer" aria-label="Close">×</button></div>
      <div style="display:flex;gap:6px;margin-top:8px"><button id="fbEmTabIn" data-on="1" style="flex:1;padding:6px;border-radius:6px;border:1px solid #0E2A47;font:600 13px system-ui;cursor:pointer">Sign in</button><button id="fbEmTabNew" style="flex:1;padding:6px;border-radius:6px;border:1px solid #0E2A47;font:600 13px system-ui;cursor:pointer">Create account</button></div>
      <label id="fbEmNameL" style="${lab};display:none">Your name<input id="fbEmName" autocomplete="name" style="${inp}" maxlength="40" placeholder="First and last name"></label>
      <label style="${lab}">Email<input id="fbEmAddr" type="email" autocomplete="email" style="${inp}" placeholder="you@example.com"></label>
      <label style="${lab}">Password<input id="fbEmPw" type="password" autocomplete="current-password" style="${inp}" placeholder="At least 6 characters"></label>
      <button id="fbEmGo" style="margin-top:12px;width:100%;background:#E8702A;color:#fff;border:0;border-radius:6px;padding:9px;font:600 14px system-ui;cursor:pointer">Sign in</button>
      <div id="fbEmMsg" style="margin-top:8px;color:#B3261E;display:none"></div>
      <button id="fbEmReset" style="margin-top:6px;background:none;border:0;color:#0E2A47;text-decoration:underline;font:500 12px system-ui;cursor:pointer;padding:0">Forgot password?</button>
      <div style="color:#666;font-size:12px;margin-top:8px">Any email works. This is only your sign in; you still need the league invite link or password to get into the league.</div></div>`);
    document.body.appendChild(p);
    let mode='in';const $=id=>p.querySelector('#'+id);const msg=(t,ok)=>{const m=$('fbEmMsg');m.style.display=t?'block':'none';m.style.color=ok?'#1B6E3A':'#B3261E';m.textContent=t||''};
    const setMode=m=>{mode=m;const nw=m==='new';$('fbEmNameL').style.display=nw?'block':'none';$('fbEmTitle').textContent=nw?'Create an account with email':'Sign in with email';
      $('fbEmGo').textContent=nw?'Create account':'Sign in';$('fbEmReset').style.display=nw?'none':'inline';$('fbEmPw').autocomplete=nw?'new-password':'current-password';
      [['fbEmTabIn',!nw],['fbEmTabNew',nw]].forEach(([id,on])=>{$(id).style.background=on?'#0E2A47':'#fff';$(id).style.color=on?'#fff':'#0E2A47'});msg('')};
    setMode('in');
    $('fbEmX').addEventListener('click',()=>p.remove());$('fbEmTabIn').addEventListener('click',()=>setMode('in'));$('fbEmTabNew').addEventListener('click',()=>setMode('new'));
    const why=e=>{const c=(e&&e.code)||'';
      if(c==='auth/operation-not-allowed')return 'Email sign in is not turned on yet. Ask the commissioner to turn it on in Firebase.';
      if(c==='auth/invalid-credential'||c==='auth/wrong-password'||c==='auth/user-not-found'||c==='auth/invalid-login-credentials')return 'That email and password do not match. Check them, or tap Create account if you are new.';
      if(c==='auth/email-already-in-use')return 'That email already has an account. Tap Sign in instead (or Forgot password).';
      if(c==='auth/weak-password')return 'Use a password with at least 6 characters.';
      if(c==='auth/invalid-email'||c==='auth/missing-email')return 'Enter a valid email address.';
      if(c==='auth/too-many-requests')return 'Too many tries. Wait a few minutes and try again.';
      if(c==='auth/network-request-failed')return 'No connection. Check your internet and try again.';
      return 'Something went wrong: '+((e&&e.message)||e)};
    const go=async()=>{const email=$('fbEmAddr').value.trim(),pw=$('fbEmPw').value,name=$('fbEmName').value.trim();
      if(!email){msg('Enter your email.');return}if(!pw){msg('Enter a password.');return}if(mode==='new'&&!name){msg('Enter your name so the league knows who you are.');return}
      const c=await init();if(!c){msg('Could not connect. Try again.');return}
      const btn=$('fbEmGo');btn.disabled=true;btn.textContent='One moment…';holdReload=true;
      try{if(mode==='new'){const r=await c.au.createUserWithEmailAndPassword(c.A,email,pw);await c.au.updateProfile(r.user,{displayName:name});try{await c.au.sendEmailVerification(r.user)}catch(e){}}
        else await c.au.signInWithEmailAndPassword(c.A,email,pw);
        location.reload()}
      catch(e){holdReload=false;msg(why(e));btn.disabled=false;btn.textContent=mode==='new'?'Create account':'Sign in'}};
    $('fbEmGo').addEventListener('click',go);[$('fbEmAddr'),$('fbEmPw'),$('fbEmName')].forEach(i=>i.addEventListener('keydown',e=>{if(e.key==='Enter')go()}));
    $('fbEmReset').addEventListener('click',async()=>{const email=$('fbEmAddr').value.trim();if(!email){msg('Type your email above first, then tap Forgot password.');return}
      const c=await init();try{await c.au.sendPasswordResetEmail(c.A,email);msg('If that email has an account, a reset link is on its way. Check your inbox and spam folder.',true)}catch(e){msg(why(e))}});
    setTimeout(()=>$('fbEmAddr').focus(),0);
  }
  /* Commissioner: set the league password and see or remove members */
  async function pwPanel(c,first){
    document.getElementById('fbPwPanel')?.remove();
    const esc=t=>String(t||'').replace(/[&<>"]/g,ch=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[ch]));
    let cur='';try{const s=await c.fs.getDoc(c.fs.doc(c.F,LPS('secret/league')));if(s.exists())cur=s.data().code||''}catch(e){}
    let mem=[];try{const q=await c.fs.getDocs(c.fs.collection(c.F,LPS('members')));mem=q.docs.map(d=>({id:d.id,...d.data()})).sort((a,b)=>(a.ts||0)-(b.ts||0))}catch(e){}
    const p=el(`<div id="fbPwPanel" style="position:fixed;right:12px;top:12px;z-index:10000;background:#fff;color:#111;border:2px solid #0E2A47;font:500 13px/1.4 system-ui,sans-serif;padding:14px;border-radius:10px;width:min(380px,calc(100vw - 24px));max-height:calc(100vh - 110px);overflow:auto;box-shadow:0 8px 24px rgba(0,0,0,.25)">
      <div style="display:flex;justify-content:space-between;align-items:center"><strong>League password</strong><button id="fbPwX" style="border:0;background:none;font-size:18px;cursor:pointer" aria-label="Close">×</button></div>
      <div style="color:#555;margin:4px 0 8px">${first?'<strong style="color:#B3261E">No password set yet.</strong> Nobody but you can get in until you set one. ':''}People enter this once after signing in. Share it only with your league. It is not case sensitive.</div>
      <div style="display:flex;gap:6px"><input id="fbPwIn" value="${esc(cur)}" placeholder="e.g. hoosierhoops27" style="flex:1;padding:7px 8px;border:1px solid #bbb;border-radius:6px;font:500 13px system-ui"><button id="fbPwSave" style="background:#E8702A;color:#fff;border:0;border-radius:6px;padding:7px 12px;font:600 13px system-ui;cursor:pointer">Save</button></div>
      <div id="fbPwMsg" style="margin-top:6px;color:#555"></div>
      <div style="margin-top:12px"><strong>Members (${mem.length})</strong> <span style="color:#555">· people who entered the password. You are always in as commissioner.</span></div>
      <div id="fbMem">${mem.length?mem.map(m=>`<div style="display:flex;justify-content:space-between;align-items:center;gap:8px;padding:6px 0;border-top:1px solid #eee"><span>${esc(m.name||'Unknown')}<br><span style="color:#777;font-size:12px">${esc(m.email)}</span></span><button data-rm="${esc(m.id)}" style="background:#fff;color:#B3261E;border:1px solid #B3261E;border-radius:6px;padding:4px 8px;font:600 12px system-ui;cursor:pointer">Remove</button></div>`).join(''):'<div style="color:#777;padding:6px 0">No one yet.</div>'}</div>
      <div style="color:#777;font-size:12px;margin-top:8px">Changing the password does not remove anyone already in. Removing a member takes away access; also remove his team in Commissioner, Step 4.</div></div>`);
    document.body.appendChild(p);
    p.querySelector('#fbPwX').addEventListener('click',()=>p.remove());
    p.querySelector('#fbPwSave').addEventListener('click',async()=>{const v=p.querySelector('#fbPwIn').value.trim().toLowerCase();const m=p.querySelector('#fbPwMsg');
      if(v.length<6){m.style.color='#B3261E';m.textContent='Use at least 6 characters.';return}
      try{await c.fs.setDoc(c.fs.doc(c.F,LPS('secret/league')),{code:v,updatedAt:Date.now()});p.querySelector('#fbPwIn').value=v;m.style.color='#1B6E3A';m.textContent='Saved. New people use this password from now on.'}catch(e){m.style.color='#B3261E';m.textContent='Could not save: '+e.message}});
    p.querySelectorAll('[data-rm]').forEach(bt=>bt.addEventListener('click',async()=>{if(!confirm('Remove this person from the league? He will lose access until he enters the password again.'))return;
      try{await c.fs.deleteDoc(c.fs.doc(c.F,LPS('members/'+bt.dataset.rm)));bt.closest('div').remove()}catch(e){alert('Could not remove: '+e.message)}}));
  }
  /* One time import of the league from the Claude hub export (commissioner only, only while the database is empty) */
  async function importOffer(c){
    const s=await c.fs.getDoc(c.fs.doc(c.F,'league/config'));if(s.exists())return;
    const go=()=>{const b=el(`<div style="position:fixed;left:12px;bottom:12px;z-index:9999;background:#fff;color:#111;border:2px solid #E8702A;font:500 13px system-ui;padding:12px;border-radius:10px;max-width:360px;box-shadow:0 6px 20px rgba(0,0,0,.2)"><strong>Empty league database.</strong> Import the league export file (league-export.json) to bring over settings, coaches, draft, rosters and stats.<div style="margin-top:8px"><input type="file" accept=".json,application/json" id="fbImp"></div><div id="fbImpMsg" style="margin-top:6px;color:#555"></div></div>`);
      document.body.appendChild(b);
      b.querySelector('#fbImp').addEventListener('change',async e=>{const f=e.target.files[0];if(!f)return;const m=b.querySelector('#fbImpMsg');
        try{const data=JSON.parse(await f.text());let n=0;for(const [path,v] of Object.entries(data.docs||{})){await c.fs.setDoc(c.fs.doc(c.F,path),clean(v));n++;m.textContent=`Imported ${n} items…`}
          m.textContent=`Done: ${n} items imported. Reloading…`;setTimeout(()=>location.reload(),900)}catch(err){m.textContent='Import failed: '+err.message}});};
    if(document.body)go();else document.addEventListener('DOMContentLoaded',go);
  }
})();

/* The Settings panel, behind the cog, in two parts. Settings is what a person can
   change, and each control writes through and says so. Advanced is the read-only
   diagnostics, behind a <details> because their audience is someone debugging,
   not someone configuring. */

import {ago, esc, infoTip, plural, serverNow, shortDay} from './format.js';
import {$, JOBRUN, S, STALE, TILE_LABELS, api, cooldownLeft, jobFor, once, pending, tileKeys}
  from './state.js';

/* The panel's own state: whether Advanced is open (see the `#adv` toggle), the
   tile chooser's draft and the row being dragged, and the status words a redraw
   must not wipe (`holdNote`). */
export const P={advOpen:false,tiledraft:null,tiledrag:null,held:{},
  /* The token's presence, as `/api/settings/token` last answered (the Check
     button, or a save's reply). Never on the payload: a keyring read takes
     seconds (measured in keychain.py), so it is asked for by a button, and the
     answer stands across reloads until the reader asks again. Null until then. */
  token:null,
  /* The same, for the tastytrade credentials the Watchlist's IV rank is read
     with, as `/api/settings/tastytrade` last answered. */
  tasty:null};

/* Whether tastytrade credentials are stored, in words, as the token's line says
   it: presence only, and null is nobody having asked yet. */
function tastyLine(tok){
  return tok===null?`<span class="dim2">not checked</span>`
    :tok.usable===false
      ?`<span class="neg">unusable</span> <span class="dim">${esc(tok.message)}</span>`
    :tok.present===true
      ?`<span class="pos">stored</span> <span class="dim">for ${esc(tok.account)}</span>`
    :tok.present===false
      ?`<span class="neg">missing</span> <span class="dim">(paste both above)</span>`
    :`<span class="neg">unreadable</span> <span class="dim">${esc(tok.message)}</span>`;
}

export function settingsPanel(){
  const st=S.state, se=st.settings;
  /* An id the server says is not writable from here is supplied by the command
     line or a variable, which outranks anything saved here, so its field is
     read-only rather than accepting a save that would not take effect, and the
     server's note says which one it is. */
  const overridden=!se.query_id_writable, confirmOverridden=!se.confirm_query_id_writable;
  const tok=P.token;
  /* The token is PRESENCE only, fetched on demand (`P.token`). Null means nobody
     has asked yet, and rendering that as "missing" would tell a reader with a
     good token to re-enter it. */
  const tokLine=tok===null
    ? `<span class="dim2">not checked</span>`
    : tok.usable===false
      ? `<span class="neg">unusable</span>
         <span class="dim">what is stored cannot be a Flex token, so paste a new one below</span>`
      : tok.present===true
        ? `<span class="pos">stored</span> <span class="dim">for ${esc(tok.account)}</span>`
        : tok.present===false
          ? `<span class="neg">missing</span> <span class="dim">(paste it below)</span>`
          : `<span class="neg">unreadable</span> <span class="dim">${esc(
             tok.message)}</span>`;
  return `<div class="card">
    <div class="crow"><div><h2>Settings</h2>
      <div class="sub">Stored beside the journal in <code>.optjournal.json</code>,
      so they survive a restart. The Flex <b>token</b> and the tastytrade
      credentials are the exception: they go to the OS keyring, and this page can
      replace them but never read them back.
      </div></div></div>

    <h2 class="sub3">IBKR connection</h2>
    <div class="setrow">
      <label class="flabel" for="qid">Flex Query ID</label>
      <input id="qid" class="tin mono" inputmode="numeric" maxlength="${se.query_id_length}"
        value="${esc(se.query_id)}" placeholder="1234567"
        ${overridden?'disabled':''}>
      <button class="setbtn" id="qidsave" ${overridden||pending.has('query_id')
        ?'disabled':''}>Save</button>
      <span id="qidmsg" class="dim">${pending.has('query_id')?'saving…'
        :esc(heldNote('qidmsg'))}</span>
    </div>
    ${overridden?`<div class="note">${esc(se.query_id_note)}</div>`
      :se.query_id==null?`<div class="note"><b>No query id yet.</b> ${
        esc(se.query_page)}.</div>`:''}
    <div class="setrow mt-s6">
      <label class="flabel" for="cqid">Confirms Query ID</label>
      <input id="cqid" class="tin mono" inputmode="numeric" maxlength="${se.query_id_length}"
        value="${esc(se.confirm_query_id)}" placeholder="optional"${
        confirmOverridden?' disabled':''}>
      <button class="setbtn" id="cqidsave"${confirmOverridden||pending.has('confirm_query_id')
        ?' disabled':''}>Save</button>
      <span id="cqidmsg" class="dim">${pending.has('confirm_query_id')?'saving…'
        :esc(heldNote('cqidmsg'))}</span>
    </div>${confirmOverridden?`<div class="note">${esc(se.confirm_query_id_note)}</div>`:''}
    <div class="note">Optional. A <b>Trade Confirmation</b> query makes today's fills
    appear within minutes.${infoTip(
    `A confirm reports fills the SAME session, where the Activity Statement above is
     next-day. With one set, the journal polls it through market hours.
     <br><br>Those fills are marked <b>provisional</b>, because a confirm carries no
     realised P&amp;L and no FX rate.
     <br><br>Leave it empty for statement-only, which is what every figure here was
     built on.`)}</div>

    <div class="setrow mt-s6">
      <label class="flabel" for="tok">Flex token</label>
      <input id="tok" class="tin mono" type="password" autocomplete="off"
        placeholder="paste to replace">
      <button class="setbtn" id="toksave"${pending.has('token')?' disabled':''}>Save</button>
      <span id="tokmsg" class="dim">${pending.has('token')?'storing…':esc(heldNote('tokmsg'))}</span>
    </div>
    <div class="setrow">
      <span class="flabel"></span>
      <span>${tokLine}</span>
      <button class="setbtn" id="tokcheck"${pending.has('token-check')?' disabled':''}>Check keyring</button>
      <span class="dim">presence only, and never the value</span>
    </div>
    <div class="note">${esc(se.token_page)}.${infoTip(
    `An expired token still reads as <b>stored</b> here: the keyring holds whatever
     it was given, and only a real fetch can say whether IBKR still accepts it. A
     save says when that fetch comes, and the dot on the Sync button says how it
     went.`
    )}</div>

    <h2 class="sub3">tastytrade connection</h2>
    <div class="setrow">
      <label class="flabel" for="ttsecret">Client secret</label>
      <input id="ttsecret" class="tin mono" type="password" autocomplete="off"
        placeholder="paste to replace">
    </div>
    <div class="setrow mt-s6">
      <label class="flabel" for="ttrefresh">Refresh token</label>
      <input id="ttrefresh" class="tin mono" type="password" autocomplete="off"
        placeholder="paste to replace">
      <button class="setbtn" id="ttsave"${pending.has('tasty')?' disabled':''}>Save</button>
      <span id="ttmsg" class="dim">${pending.has('tasty')?'asking tastytrade…'
        :esc(heldNote('ttmsg'))}</span>
    </div>
    <div class="setrow">
      <span class="flabel"></span>
      <span>${tastyLine(P.tasty)}</span>
      <button class="setbtn" id="ttcheck"${pending.has('tasty-check')?' disabled':''}>Check keyring</button>
      <span class="dim">presence only, and never the values</span>
    </div>
    <div class="note">Optional. The Watchlist's <b>IV rank</b> is tastytrade's own
    figure, and it is read with these.${infoTip(
    `On tastytrade's website, under Manage → My Profile → API → OAuth Applications,
     create an OAuth client with the <b>read</b> scope only: this journal never
     places an order. Its client secret is shown once.
     <br><br>Then <b>Manage → Create Grant</b> on that client shows the refresh
     token.
     <br><br>Saving asks tastytrade whether it accepts the pair, and stores
     nothing it refuses. To cut the journal off, delete the grant there.`
    )}</div>

    <h2 class="sub3">Trade journal</h2>
    <div class="setrow"><button class="btn sm" data-prompt-pref aria-pressed="${!!se.journal_prompts}"
      ${pending.has('journal-prompts')?'disabled':''}>New-trade prompts · ${se.journal_prompts?'on':'off'}</button>
      <span class="dim">Offer to journal new option entries and rolls after collection.</span></div>
    ${tileChooser()}

    <details class="adv mt-s7" id="adv"${st.dev||P.advOpen?' open':''}>
      <summary>Advanced — journal details and archive</summary>
      <div class="note">Diagnostics, not settings: nothing here is editable, and
      it is what you want when something looks wrong rather than when you are
      setting the journal up.</div>
      <table class="tscroll"><tbody>
        <tr><td class="dim">version</td><td class="mono">${esc(st.version)}</td></tr>
        <tr><td class="dim">database</td><td class="mono">${esc(st.db)}</td></tr>
        <tr><td class="dim">archive</td><td class="mono">${esc(st.archive)}</td></tr>
        <tr><td class="dim">last fetch</td><td class="mono">${esc(st.sync.last_fetch||'never')}</td></tr>
        <tr><td class="dim">fetch cooldown</td><td class="mono">${st.sync.cooldown_s}s
          (${cooldownLeft(st.sync)}s remaining)</td></tr>
        <tr><td class="dim">generated</td><td class="mono">${esc(st.generated_at)}</td></tr>
      </tbody></table>
      <h2 class="sub3">Archive · ${plural(st.statements.length,'statement')}</h2>
      <table class="tscroll"><thead><tr><th>file</th><th>period</th><th class="n">bytes</th>
        <th>ingested</th></tr></thead><tbody>
        ${st.statements.map(stm=>`<tr><td class="mono">${esc(stm.file)}</td>
          <td class="dim">${esc(stm.from_date?shortDay(stm.from_date):'?')} to ${
            esc(stm.to_date?shortDay(stm.to_date):'?')}</td>
          <td class="n">${stm.bytes.toLocaleString()}</td>
          <td class="${stm.ingested?'pos':'dim2'}">${esc(stm.says)}</td></tr>`).join('')}
      </tbody></table>
      ${historyImport(st.history_plan)}
      ${collection()}
      <div class="note"><b>Needs the Flex query template:</b>
        <i>Gain % of Net Liq</i> reads the Net Asset Value (NAV) in Base section —
        enable it on the query and sync, and the figure fills in from the next statement. <i>Trade
        Replay</i> needs intraday underlying prices, implied volatility and greeks —
        none of which a statement carries.</div>
    </details>
  </div>`;
}

/* The import of the years before the journal's oldest statement. Where the
   server runs a scheduler it runs BY ITSELF, once, after the first sync
   (`jobs.Once`), so this is a status with a button for running it sooner, not a
   step of setup; `plan.runs` says which this server does, or why this journal
   never runs it. The count and the oldest date are the server's plan, not a
   guess made here, so the dialogue and the button cannot disagree about the
   cost. */
function historyImport(plan){
  /* The job by what it is for, so its name is the registry's. */
  const j=jobFor('history'), out=pending.has(JOBRUN(j));
  const owed=plan.chunks;
  if(!owed.length) return `<h2 class="sub3">History import</h2>
    <div class="note">${plan.waits?esc(plan.waits):`The journal already reaches back to ${
      esc(plan.floor)}, as far
    as IBKR keeps.`}</div>`;
  const hc=owed[owed.length-1];
  return `<h2 class="sub3">History import</h2>
    <div class="setrow">
      <span>Back to <b class="mono">${esc(hc.from)}</b> still to fetch:
        ${plural(owed.length,'IBKR request')}, one per year,
        newest first, ${plan.pause_s} seconds apart.</span>
      <button class="btn sm${out?' busy':''}" data-job="${esc(j.job)}" data-requests="${owed.length}"${
        j.why_not?` disabled title="${esc(j.why_not)}"`:out?' disabled':''}>Import now</button>
    </div>
    <div class="note">${esc(plan.runs)}</div>`;
}


/* THE TILE CHOOSER, in Settings. A draft is edited in `P.tiledraft` and saved in
   one request, rather than every tick writing through: a count off the step
   (`tile_step`, settings.py's `TILE_STEP` as `Settings.state_data` sends it) is a
   legitimate state to pass through on the way to the one you want (untick two,
   tick two others), and saving on each click would either refuse the middle step
   or store a grid with a hole in it.

   Two ways to reorder, both writing the same draft: drag, as the reference app
   does and as a pointer wants to, and the up and down buttons on each row,
   because native drag and drop has no keyboard path at all, and a reorder only a
   mouse can perform is a setting some readers cannot change.

   The draft is null until touched and holds {key,on} for EVERY tile, visible
   ones first in their order, so a hidden tile keeps its place in the list while
   it is off and comes back where the reader left it. */
function tileDraft(){
  if(P.tiledraft) return P.tiledraft;
  const shown=tileKeys();
  return shown.map(k=>({key:k,on:true}))
    .concat(S.state.settings.tile_keys.filter(k=>!shown.includes(k))
      .map(k=>({key:k,on:false})));
}
function tileChooser(){
  const se=S.state.settings, step=se.tile_step;
  const draft=tileDraft(), label=TILE_LABELS;
  const n=draft.filter(dr=>dr.on).length;
  const valid=n>0&&n%step===0;
  /* Every count the grid can hold, up to showing them all, stated rather than
     a sentence that goes stale when a tile is added. */
  const counts=Array.from({length:Math.floor(se.tile_keys.length/step)},(_,i)=>(i+1)*step);
  const dirty=!!P.tiledraft, out=pending.has('tiles');
  const rows=draft.map((dr,i)=>`<li class="tilerow${dr.on?'':' off'}" draggable="true"
      data-tilerow="${dr.key}"><span class="grip" aria-hidden="true">⠿</span>
      <label><input type="checkbox" data-tilecheck="${dr.key}"${dr.on?' checked':''}>
        ${esc(label[dr.key])}</label>
      <span class="tilemove">
        <button data-tilemove="${dr.key}" data-dir="-1" ${i?'':'disabled'}
          aria-label="Move ${esc(label[dr.key])} up">↑</button>
        <button data-tilemove="${dr.key}" data-dir="1" ${i<draft.length-1?'':'disabled'}
          aria-label="Move ${esc(label[dr.key])} down">↓</button></span></li>`).join('');
  /* The status line says what the count must be BEFORE the reader tries to save,
     rather than letting Save fail: the rule is arithmetic a reader can satisfy
     at a glance once it is stated. */
  return `<h2 class="sub3">Dashboard tiles</h2>
    <div class="note">Drag or use the arrows to reorder. The grid is ${step} across,
      so show ${counts.join(', ').replace(/, (\d+)$/,' or $1')}.</div>
    <ul class="tilelist">${rows}</ul>
    <div class="setrow"><span class="${valid?'dim':'warn2'}" id="tilestat">${n} shown${
      valid?'':` — choose a multiple of ${step}`}</span>
      <button class="btn sm" id="tilesave" ${valid&&dirty&&!out?'':'disabled'}>Save tiles</button>
      <button class="btn sm" id="tilereset"
        ${(se.tiles||dirty)&&!out?'':'disabled'}>Default</button></div>`;
}


/* WHAT EACH BACKGROUND JOB DID LAST, in Settings → Advanced. Where a scheduler
 * runs, collection runs by itself (its clock, a save in Settings, the server's
 * start), so the reader's question "is this journal still being fed?" is
 * answered by ONE state, `collection_status`, on the Sync button and in a banner
 * when it needs them.
 * This table is what you open when that state says something is wrong.
 *
 * A row can be green on outcome while nothing drives the schedule, so the
 * heartbeat pill says whether the loop runs at all.
 *
 * READ-ONLY. No Run button per job: a scheduler runs every job by itself, a
 * server that runs none is fed with Sync and the CLI, and the one job worth
 * starting sooner, the history import, has its own button above it with the
 * request count in front of the reader.
 */
function collection(){
  const sc=S.state.scheduler;

  /* THE HEARTBEAT PILL, and its three states are three different situations.
     Not running is NOT an alarm: this server runs no scheduler (`scheduled`, as
     `serve --no-scheduler` and the demo), so the journal is fed by hand, as the
     collection status says, or its scheduler has written no heartbeat yet, and
     tinting either red would be the noise this project avoids. Stale IS an alarm.
     Fresh is fine. `running` already encodes fresh against stale server-side, so
     the page holds no copy of the threshold (`stale_after_s`). */
  const beat=!sc.scheduled||!sc.ever_ran
    ? `<span class="pill" title="${sc.scheduled?`This server runs a scheduler, which has
        written no heartbeat in this journal yet.`:`No scheduler runs in this server: the journal is
        fed by hand, with Sync or the CLI. This is not a fault.`}"
        >scheduler <b>not running</b></span>`
    : sc.running
    ? `<span class="pill" title="The tick loop wrote a heartbeat ${
        ago(sc.heartbeat_age_s)}, within the ${sc.stale_after_s}s freshness
        window.">scheduler <b class="pos">alive</b> · ${esc(ago(sc.heartbeat_age_s))}</span>`
    : `<span class="pill" title="The last heartbeat is older than ${
        sc.stale_after_s}s, so the loop is not ticking. Jobs are NOT running, no
        matter what the rows below say about their last outcome."
        >scheduler <b class="neg">stale</b> · ${esc(ago(sc.heartbeat_age_s))}</span>`;

  /* One row per registered job. `last_status` is rendered as itself rather than
     collapsed to a colour: `nothing` (a legitimately empty run) and `ok` are both
     healthy and must stay distinguishable, because a job can report health while
     collecting nothing. The hue is the server's tone for the run: a healthy one,
     empty or not, and a failure are tinted, and a wait (`warn`) stays plain. */
  const rows=sc.jobs.map(j=>{
    const run=j.last_run;
    const status=j.last_status;
    const tint={ok:'pos',bad:'neg'}[run&&run.tone]||'';
    const detail=run&&run.detail?run.detail:'';
    /* `ended` over `started`: for a job that is still running the former is
       null, and "started 3m ago" is the honest thing to say then. */
    const when=run&&(run.ended??run.started);
    const age=when==null?'':(run.ended!=null?'':'started ')+ago(serverNow()-when);
    const runs=!j.schedule?'':sc.scheduled?`Runs ${j.schedule}`
      :`On a server that runs a scheduler, it runs ${j.schedule}. This one runs none.`;
    return `<div class="jobrow">
      <span class="jobname mono"${runs?` title="${esc(runs)}"`:''}>${
        esc(j.label)}</span>
      <span class="jobstat ${tint}">${esc(status||'never run')}</span>
      <span class="dim jobdet">${esc(detail)}</span>
      <span class="dim2 jobwhen mono">${esc(age)}</span>
      ${j.consecutive_failures>1?`<span class="pill gap bad"
        title="${j.backed_off?esc(j.backoff):'Consecutive failures since the last healthy run.'}"
        >${j.backed_off?'backed off ':''}×${j.consecutive_failures}</span>`:''}
      ${j.retired
        /* The job left the registry. Its history stays visible and labelled
           rather than disappearing, because a row that vanishes reads as "this
           never happened". */
        ? `<span class="dim2 lbl-sm" title="This job is no longer registered. Its
            history is kept so a rename does not erase what it did."
            >retired</span>`:''}
    </div>`;
  }).join('');

  return `<h2 class="sub3">Collection details${infoTip(
      `What each background job did last. A green status means the last run
       SUCCEEDED, which is a different question from whether anything is running
       at all. The scheduler pill answers the second.`)}</h2>
    <div class="pills">${beat}</div>
    ${rows}`;
}


/* One POST for every setting, returning the server's own reply rather than
   raising or banner-ing: each caller in the settings panel reports differently
   (the query id writes into a field's own status span, the tile chooser raises a
   note and reloads), and a helper that decided that for them would make one of
   the two wrong. */
const save=body=>api('/api/settings',{method:'POST',body});

/* One of the two query-id fields, saved; its status span is `<id>msg`.
   The SERVER's message on a refusal, not a local guess: it holds the shape rule,
   and the field's length is the one it sends (`query_id_length`).
   On success the field is given the TRIMMED value before the reload re-renders
   the panel, since `preserveInputs` would otherwise put the typed spaces back,
   unless the reader typed on while the save was out. And "saved" is held across
   that redraw (`holdNote`), as a refusal is until the field is edited. The write
   out is named by the setting (`pending`). */
function saveQueryId(key,id,ctx){
  const typed=$('#'+id).value, value=typed.trim();
  return once(key,ctx.draw,async()=>{
    const sres=await save({[key]:value});
    if(!sres.ok){holdNote(id+'msg',sres.message,Infinity); return;}
    const live=$('#'+id); if(live&&live.value===typed) live.value=value;
    holdNote(id+'msg','saved');
    /* A save the server answered with `collecting: true` asked for the first
       collection, and says so; the reload after it reads the request in the
       collection status, which the page follows until the run ends. */
    if(sres.collecting) ctx.note(sres.message,'ok');
    await ctx.load();
  });
}

/* A status word a redraw must not wipe at once, held in state and rendered by the
   panel that owns the span: for a few seconds, then cleared in place if the span
   still says it, or (`ms` Infinity) until the reader types into its field (`unhold`),
   closes Settings, or saves it again. */
const HELD_MS=4000;
function holdNote(id,text,ms=HELD_MS){
  P.held={...P.held,[id]:{text,until:Date.now()+ms}};
  const shown=$('#'+id); if(shown) shown.textContent=text;
  if(ms<Infinity) setTimeout(()=>{const later=$('#'+id);
    if(later&&later.textContent===text&&!heldNote(id)) later.textContent='';},ms+50);
}
/* Ends what a span held; answers whether it held anything. */
function unhold(id){
  const {[id]:was,...rest}=P.held;
  P.held=rest;
  return !!was;
}
function heldNote(id){
  const hn=P.held[id];
  return hn&&hn.until>Date.now()?hn.text:'';
}

/* The tile chooser edits a draft; nothing here reaches the server until Save.
   Every handler copies the draft, changes the copy, and redraws, so the list on
   screen is always a rendering of `P.tiledraft` and never a DOM the page has
   rearranged under its own state. */
function moveTile(key,to,ctx){
  const order=tileDraft().slice(), from=order.findIndex(dr=>dr.key===key);
  if(from<0||to<0||to>=order.length||from===to) return;
  const [it]=order.splice(from,1); order.splice(to,0,it);
  P.tiledraft=order; ctx.draw();
}

/* Typing into a field ends what its span held of the value before. */
const edited=(el,ev,ctx)=>{if(unhold(el.id+'msg')) ctx.draw();};

/* The panel behind the cog, which the shell draws above any tab while it is open. */
export const settingsView={render:settingsPanel,
  preserve:()=>['qid','cqid','tok','ttsecret','ttrefresh'],actions:{
  change:{'data-tilecheck':(el,ev,ctx)=>{
    P.tiledraft=tileDraft().map(dr=>dr.key===el.dataset.tilecheck?{...dr,on:el.checked}:dr);
    ctx.draw();}},
  /* Native drag and drop. The dragged key rides in dataTransfer as well as in the
     slice, because Firefox starts no drag at all without `setData`. `dragover`
     must cancel its default or the row refuses the drop; the highlight is a
     class, never a style write, which this page does not make. */
  dragstart:{'data-tilerow':(el,ev)=>{P.tiledrag=el.dataset.tilerow;
    ev.dataTransfer.setData('text/plain',el.dataset.tilerow);}},
  dragover:{'data-tilerow':(el,ev)=>{ev.preventDefault(); el.classList.add('over');}},
  dragleave:{'data-tilerow':el=>el.classList.remove('over')},
  drop:{'data-tilerow':(el,ev,ctx)=>{ev.preventDefault();
    const k=P.tiledrag||ev.dataTransfer.getData('text/plain'); P.tiledrag=null;
    moveTile(k,tileDraft().findIndex(dr=>dr.key===el.dataset.tilerow),ctx);}},
  /* Open stays open across a redraw: the page redraws every tick (app.js
     `TICK_MS`) while collection runs, and the details it points the reader to are
     in here. */
  toggle:{'#adv':el=>{P.advOpen=el.open;}},
  input:{'#tok':edited,'#qid':edited,'#cqid':edited,
    '#ttsecret':(el,ev,ctx)=>{if(unhold('ttmsg')) ctx.draw();},
    '#ttrefresh':(el,ev,ctx)=>{if(unhold('ttmsg')) ctx.draw();}},
  click:{
    /* The cog's press while the panel is open, the one that closes it: what the
       panel held goes with it. */
    '#cog':()=>{P.held={};},
    /* A tab press closes the panel too (the shell's `data-tab`). */
    'data-tab':()=>{P.held={};},
    'data-tilemove':(el,ev,ctx)=>{const k=el.dataset.tilemove;
      moveTile(k,tileDraft().findIndex(dr=>dr.key===k)+Number(el.dataset.dir),ctx);},
    'data-prompt-pref':(el,ev,ctx)=>once('journal-prompts',ctx.draw,async()=>{
      const enabled=!S.state.settings.journal_prompts;
      const reply=await save({journal_prompts:enabled});
      if(!reply.ok){ctx.note(reply.message,'bad'); return;}
      await ctx.load();
    }),
    '#tilesave':(el,ev,ctx)=>once('tiles',ctx.draw,async()=>{
      const sent=P.tiledraft;
      const res=await save({tiles:tileDraft().filter(dr=>dr.on).map(dr=>dr.key)});
      /* The server's reason on refusal, not a local guess, as the query-id form
         does: it owns the rule, and the page restating it is two rules to keep in
         step. */
      if(!res.ok){ctx.note(res.message,'bad');return;}
      /* A draft the reader changed while the save was out is theirs to save next:
         every edit replaces the draft with a changed copy (`moveTile`). */
      if(P.tiledraft===sent) P.tiledraft=null;
      ctx.note('Dashboard tiles saved.','ok'); await ctx.load();
    }),
    '#tilereset':(el,ev,ctx)=>once('tiles',ctx.draw,async()=>{
      const sent=P.tiledraft;
      const res=await save({tiles:null});
      if(!res.ok){ctx.note(res.message,'bad');return;}
      if(P.tiledraft===sent) P.tiledraft=null;
      await ctx.load();
    }),
    '#qidsave':(el,ev,ctx)=>saveQueryId('query_id','qid',ctx),
    /* An EMPTY value is a real choice for the confirms id (it turns the intraday
       poll off), so this sends the blank rather than refusing it the way the token
       field does. */
    '#cqidsave':(el,ev,ctx)=>saveQueryId('confirm_query_id','cqid',ctx),
    '#toksave':(el,ev,ctx)=>{
      const token=$('#tok').value.trim();
      if(!token){holdNote('tokmsg','paste a token first',Infinity); return;}
      unhold('tokmsg');
      return once('token',ctx.draw,async()=>{
        /* NOT through `save()`: that helper posts to /api/settings, and this is a
           different endpoint with a different reply. Its own path because it writes
           a credential to the OS keyring rather than a preference to a file. */
        const tok=await api('/api/settings/token',{method:'POST',body:{token}});
        /* The SERVER's message, held in state so no redraw wipes it. */
        if(!tok.ok){holdNote('tokmsg',tok.message,Infinity); return;}
        /* CLEARED, so the credential is not still sitting in a form field in a tab
           left open for the rest of the day. Kept on failure, above: the reader
           would otherwise go back to Client Portal to fix one stray character. Kept
           too when the reader corrected it while the save was out: that is the
           token still to store. */
        const field=$('#tok'); if(field&&field.value.trim()===token) field.value='';
        /* The reply IS a token status, so it lands where the Check button's answer
           lands and the line below reports "stored" for itself -- rather than the
           page claiming it from the fact that a request came back. */
        P.token=tok;
        /* What happens next is the server's to say: fetching now, waiting for the
           query id, or Sync by hand on a server with no scheduler. The reload
           reads what the save changed: the collection it asked for, and a header
           that no longer asks for a token. */
        ctx.note(tok.message,'ok');
        await ctx.load();
      });
    },
    '#ttsave':(el,ev,ctx)=>{
      const fields=[$('#ttsecret'),$('#ttrefresh')];
      const [client_secret,refresh_token]=fields.map(f=>f.value.trim());
      if(!client_secret||!refresh_token){
        holdNote('ttmsg','paste the client secret and the refresh token first',Infinity);
        return;
      }
      unhold('ttmsg');
      return once('tasty',ctx.draw,async()=>{
        /* Its own endpoint, like the Flex token's and for its reason: these go to
           the OS keyring, not to the settings file. */
        const tok=await api('/api/settings/tastytrade',
          {method:'POST',body:{client_secret,refresh_token}});
        /* The SERVER's message, held so no redraw wipes it, and the fields keep
           what was pasted, so one stray character is fixed in place. */
        if(!tok.ok){holdNote('ttmsg',tok.message,Infinity); return;}
        /* CLEARED, so neither secret sits in a form field in a tab left open.
           Kept where the reader corrected one while the save was out. */
        [[client_secret,'#ttsecret'],[refresh_token,'#ttrefresh']].forEach(([sent,id])=>{
          const field=$(id); if(field&&field.value.trim()===sent) field.value='';});
        P.tasty=tok;
        /* The ranks these were saved for: the Watchlist asks again at once where
           it is open, and as it opens otherwise. */
        STALE.add('quotes');
        ctx.note(tok.message,'ok');
      });
    },
    /* As `#tokcheck` below: a keyring read, out in the write map so a redraw does
       not offer it again meanwhile. */
    '#ttcheck':(el,ev,ctx)=>once('tasty-check',ctx.draw,async()=>{
      const tok=await api('/api/settings/tastytrade');
      if(tok.kind==='unreachable') ctx.note('Could not check the keyring: '+tok.message,'bad');
      else P.tasty=tok;
    }),
    /* A GET, which reads the keyring and writes nothing, out in the write map all
       the same: a keyring read can take seconds, and a redraw must not offer it
       again meanwhile. The answer is held in the panel's state so the next redraw
       still shows it, and never persisted, because a keyring can change under a
       running server. */
    '#tokcheck':(el,ev,ctx)=>once('token-check',ctx.draw,async()=>{
      const tok=await api('/api/settings/token');
      if(tok.kind==='unreachable') ctx.note('Could not check the keyring: '+tok.message,'bad');
      else P.token=tok;
    }),
  },
}};

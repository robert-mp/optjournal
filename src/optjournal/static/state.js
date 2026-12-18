/* What the shell and the view modules share: the state `S`, the request and event
   plumbing, and the display-currency rules. ES modules are evaluated once per URL,
   so every module of the page that imports this file shares one `S`. */

import {esc, infoTip, money, num, serverNow, shortDay, signedMoney} from './format.js';

export const $=s=>document.querySelector(s);

/* EVERY REQUEST THE PAGE MAKES, and the one wording of a failure. A reply the
   server sent is answered as sent: what was asked for, or a refusal (`ok` false,
   the `kind` the page tells it by and the sentence to show, complete as sent). A
   request that met no server is answered in a refusal's shape too, kind
   `unreachable`, and so is a reply that is neither, kind `unreadable`, so no
   caller parses or catches, each with a sentence of its own that ends with one
   stop, as the server's do, whatever the browser's error ends with. `init` is
   fetch's; a `body` is sent as JSON. */
export async function api(path,{body,...init}={}){
  const sentence=text=>/[.!?…]$/.test(text)?text:`${text}.`;
  let r;
  try{
    r=await fetch(path,body==null?init:{...init,
      headers:{'Content-Type':'application/json'},body:JSON.stringify(body)});
  }catch(err){
    return {ok:false,kind:'unreachable',message:sentence(`could not reach the journal: ${err}`)};
  }
  const reply=await r.json().catch(()=>null);
  if(reply&&typeof reply==='object'&&(r.ok||reply.ok===false)) return reply;
  return {ok:false,kind:'unreadable',message:(reply&&reply.message)||`HTTP ${r.status}.`};
}

/* EVERY HANDLER IS AN ACTION, keyed by its hook: a `data-` attribute, or an id
   written `#id`. A class is a styling hook and never one of these, so renaming a
   class in app.css cannot unbind a control. `actions` is a list of tables, each
   by event type and then by hook; the shell passes its own, the open tab's, and
   the open settings panel's. Every hook from the event's target up fires,
   innermost first, as a handler bound on each element would, and gets the element
   that carries it, the event and the shell's services (`ctx`: draw, load, note,
   runJob). A `press` is a click, and also Enter or Space on the element itself
   (`pressKey`), for a control that is not a <button>. Answers every handler's
   result, for a caller that waits on them. */
const isHook=(el,hook)=>hook[0]==='#'?el.id===hook.slice(1):el.getAttribute(hook)!==null;
export function dispatch(actions,types,ev,ctx){
  const done=[];
  for(let el=ev.target;el&&el.getAttribute;el=el.parentElement)
    for(const type of types) for(const table of actions){
      const hooks=table[type]||{};
      for(const hook in hooks) if(isHook(el,hook)) done.push(hooks[hook](el,ev,ctx));
    }
  return Promise.all(done);
}
/* EVERY POLL A VIEW DECLARES (`polls`): when it is due and what it refreshes.
   The shell's one ticker runs the shell's and the open tab's, and only while the
   page is visible: every few seconds and once on coming back to the tab (`shown`).
   A draw runs the open tab's. A poll's own clock is its `due`. */
export function runPolls(views,shown,ctx){
  if(document.visibilityState!=='visible') return;
  for(const v of views) for(const p of v.polls||[]) if(p.due(shown)) p.run(ctx);
}

/* THE WRITES OUT that controls are drawn busy from, each by what it writes: a card's
   journal row, the hand links, a query id, the tiles, the token, a watched row's own
   fields, a job's run (`JOBRUN`), and one read, the keyring check that can take
   seconds (`token-check`). The Watchlist's quotes ask and its add are here too. An install
   action is here too, but its buttons are drawn from the restart it asks for
   (`shell.restart` in app.js), which outlasts the write. A control is drawn disabled
   while its write is here, so a redraw while the request is out draws it so again.
   A write enters and leaves only through `once`: a press while it is out sends
   nothing, and it leaves once `send` has settled, the reload it ends in included. */
export const pending=new Set();
export async function once(key,draw,send){
  if(pending.has(key)) return;
  pending.add(key);
  /* A draw that throws still sends the write and hands the key back. */
  try{try{draw();}finally{await send();}}finally{pending.delete(key); draw();}
}
/* What one view holds from the server that another's write has made stale, by
   name: the writer adds it, and the holder asks again and takes it out. Views do
   not import each other, so this is where Settings tells the Watchlist that the
   credentials its IV ranks are read with have changed (`'quotes'`). */
export const STALE=new Set();
/* The key a run the page asked for is out under, by its job's jobs-block row `j`. */
export const JOBRUN=j=>'job:'+j.job;

/* Enter and Space on a `press` hook, only when the key lands on the element
   itself, so a field inside one keeps its own Space. */
export function pressKey(actions,ev,ctx){
  if(ev.key!=='Enter'&&ev.key!==' ') return Promise.all([]);
  const el=ev.target, done=[];
  for(const table of actions) for(const [hook,fn] of Object.entries(table.press||{}))
    if(el&&el.getAttribute&&isHook(el,hook)){ev.preventDefault(); done.push(fn(el,ev,ctx));}
  return Promise.all(done);
}

/* EVERY KEY PRESSED, as the shell's one keydown listener hands it on: a `press`
   (`pressKey`), then every `keydown` hook from the target up, for a control that
   answers keys of its own (an arrow on a slider), then a key a view binds for the
   whole page (`keys`, by the key's lower-case name, "h"). That last only off a
   field, where the key is typing, and without a modifier, which is the browser's
   or the system's. */
export function keyDown(actions,ev,ctx){
  const done=[pressKey(actions,ev,ctx),dispatch(actions,['keydown'],ev,ctx)];
  const el=ev.target;
  const typing=el&&el.closest&&el.closest('input,textarea,select,[contenteditable]');
  if(!typing&&!ev.ctrlKey&&!ev.metaKey&&!ev.altKey&&typeof ev.key==='string')
    for(const table of actions){
      const fn=(table.keys||{})[ev.key.toLowerCase()];
      if(fn) done.push(fn(el,ev,ctx));
    }
  return Promise.all(done);
}

/* The state the shell and the view modules share: the tab, the scope the payload
   was asked for, the display currency, the theme and the payload itself. Each
   view keeps its own state in its own module. */
export const S={tab:'dashboard',month:'current',type:null,ccy:null,state:null,
  /* The active theme id, in the hash for the reason the display currency is: a
     reload keeps it and a link carries the palette you were looking at. Not
     localStorage: the page stores no other preference there, and a setting the
     URL cannot express disagrees with a shared link. */
  theme:null};

/* What an empty state says of the job that fills it: its label, then what it
   `does` for that state, by itself and when (`jobs.Job.label`,
   `jobs.schedule_says`, both the jobs block's, so the name is the one the
   Settings list shows) on a server that runs a scheduler, and only when it runs
   on one that runs none (`scheduled`). Found by what the job is for
   (`jobs.Role`), and a role no job is for throws: the registry lists every job,
   so that is a role the server renamed. */
export function jobDoes(role,does){
  const j=jobFor(role);
  if(!j) throw new Error(`no job is for ${role}`);
  return S.state.scheduler.scheduled?`${j.label} job (${j.schedule}) ${does} by itself`
    :`${j.label} job ${does} when it runs (this server runs no job by itself)`;
}

/* ---- display currency -------------------------------------------------
   Base is canonical: every *_base figure is IBKR's own conversion, performed
   at that row's own trade or snapshot date. Choosing another display currency
   RESTATES those totals at a single rate, IBKR's newest (`stored.fx_quotes`), so
   it is a presentation choice rather than a reconciliation, and the page names
   the rate wherever it restates (`restatement`).

   Contract prices are never restated. A TSLA 270 strike is 270 dollars
   whatever currency you total in, so strike, mark and fill prices always
   render in the instrument's own currency. */
export const BASE=()=>S.state.fx.base;
export const QUOTES=()=>S.state.fx.quotes;
export const DISP=()=>{const c=S.ccy;
  return c&&QUOTES().some(q=>q.code===c)?c:BASE();};
export const QUOTE=()=>QUOTES().find(q=>q.code===DISP())||null;

/* Restate a base-currency amount into the display currency. */
export const conv=v=>{if(v==null)return null;const q=QUOTE();
  return q?Number(v)*q.per_base:Number(v);};
/* The inverse of `conv`: a display-currency amount back into base. The chart
   picks its axis ticks in the currency the reader sees, so a round number is
   round there (a tidy €500 tick would otherwise print an untidy dollar figure
   under a USD toggle), and then places them on a scale built from base-currency values. The
   same quote's rate, so the round trip goes through one rate, not two. */
export const unconv=v=>{if(v==null)return null;const q=QUOTE();
  return q&&q.per_base?Number(v)/q.per_base:Number(v);};
/* An amount already in base currency: restate and symbol in one step. */
export const cash=(v,d)=>money(conv(v),DISP(),d);
/* The same, with both signs as text and the class that hues them (`signedMoney`). */
export const signedCash=v=>signedMoney(conv(v),DISP());

/* ---- one rule for every as-charged figure -----------------------------
   A figure is billed in one currency and debited in it (IBKR takes dollars for
   a US option, never euros), so its `base` is an accounting translation, and
   restating that into a display currency sends a USD charge on a round trip
   through two different rates (its own trade-date rate to base at ingest, then
   one display rate back out), which does not come back to the amount billed. So
   when the reader is already looking at the currency a figure was charged in,
   show the charge, else the restatement. `native` is null whenever the figure
   spans currencies, which cannot share a number, and then the restatement is
   the honest best available.

   Written once because figures that share a sentence must share a basis, and
   SIGNED for every figure: a loss keeps its minus, and a commission, which the
   payload states as a cost, keeps a credit's. */
const isNativeCharge=(nat,ccy)=>nat!=null&&ccy===DISP();
/** `mo` is a figure as the payload sends it (`money.MoneyData`); `digits` defaults to
    `money`'s own places. */
export const moneyOf=(mo,digits)=>mo==null?cash(null)
  :isNativeCharge(mo.native,mo.ccy)?money(mo.native,mo.ccy,digits):cash(mo.base,digits);
/** The NUMBER `moneyOf` prints, by the same rule, for a cell that has to print it
    shorter (`compact`). */
export const amountOf=mo=>mo==null?null
  :isNativeCharge(mo.native,mo.ccy)?mo.native:conv(mo.base);
/** The figure `moneyOf` prints, with both signs as text and the class that hues
    them, both from that one printed number (`signedMoney`). */
export const signedMo=mo=>isNative(mo)?signedMoney(mo.native,mo.ccy):signedCash(mo&&mo.base);
export const isNative=mo=>mo!=null&&isNativeCharge(mo.native,mo.ccy);
/* Which basis the figure on screen uses, of three. "restated" is false when the
   reader is looking at the base currency: that figure is IBKR's own conversion,
   unrestated. */
export const basisOf=m=>isNative(m)?'as charged'
  :DISP()===BASE()?`IBKR's figure in ${BASE()}`:restatement(QUOTE()).basis;

/* Every sentence the page says a restatement in, from the one quote it is at, so
   its rate and the day that rate is from are worded in one place: the note under
   a panel's heading, the currency button's tooltip, the caption under the
   toggle, and the basis a figure's note names. */
export function restatement(q){
  const base=BASE(), rate=num(q.per_base,4), day=shortDay(q.as_of);
  return {
    note:`Totals restated from ${base} into ${q.code} at ${rate} (${q.source} ${day}); `
      +`IBKR's own figures are in ${base}.`,
    tip:`Totals restated from ${base} at ${rate} ${q.code} per ${base} (${q.source} ${day}). `
      +'Contract prices stay in their own currency.',
    caption:`restated at ${rate} ${q.code}/${base} · ${day}`,
    basis:`restated from ${base}`,
  };
}

/* One sentence telling the reader which currency they are looking at, and
   whether it is IBKR's own figure or a restatement of it. */
export function ccyNote(){
  const q=QUOTE();
  /* Silent in the base case: the symbol on every figure already says it, and a
     caption identical on every load is read once and then ignored. A restatement
     is the journal's figure, not IBKR's, at a rate it should name, so it says so. */
  return q?restatement(q).note:'';
}

/* The tabs the server names under `control` (`controls`), by the labels their
   registrations give them (`tabName`): "Dashboard, Calendar, Trades and Journal". */
export function tabList(control,tabName){
  const names=S.state.controls[control].map(tabName);
  return names.length>1?`${names.slice(0,-1).join(', ')} and ${names.at(-1)}`:names.join('');
}

/* Rendered by the shell at the head of every tab the trade type drives
   (`controls`), and nowhere else. The control sits in a panel that is usually
   closed, and a filter that silently changes every number is the same failure as
   a total that silently spans a wider scope than its label, so the note names
   which figures moved and which tabs did not. A type on another category gets
   its own wording, and the type's own note (`TradeType.note`) behind its `i`: it
   is a category switch, not a subset of the home category's journal. */
export function scopeNote(tab,tabName){
  if(!S.type||!S.state.controls.type.includes(tab)) return '';
  const [home]=S.state.trade_types;
  const t=S.state.trade_types.find(x=>x.key===S.type)||home;
  const homeName=esc(home.label.toLowerCase());
  if(t.category!==home.category)
    return `<div class="note"><b>${esc(t.label)}.</b> ${esc(tabList('type',tabName))}
      show ${esc(t.category)} activity; ${esc(tabList('home',tabName))} stay on ${homeName}.${infoTip(
      esc(t.note))}</div>`;
  return `<div class="note"><b>${esc(S.state.trade_type_label)} only.</b> ${esc(tabList('home',tabName))} are unaffected.${infoTip(
    `Fills, orders, P&amp;L, commission, win rate and the daily series are all
     restricted to this subset.
     <br><br>Months with no fills in it render as zeros rather than disappearing.`
    )}</div>`;
}

/* ------------------------------------------------ the dashboard's tiles

   Each tile's label, for the chooser in Settings to list without a payload to
   render against. Which tiles there are, their default order and the step a
   count must be a multiple of are the server's (`settings.Settings.state_data`), and
   every key has a renderer in `dashboard()`.

   The visible count is a multiple of the step (`settings.TILE_STEP`), and that is
   the grid, not a taste: `.stats` runs 4, 2 and 1 columns across its breakpoints,
   and a count none of them divides leaves an empty cell. So the chooser enforces
   the step the server sends, and `settings.update` refuses anything else. */
export const TILE_LABELS={
  net_pnl:'Net P&L',trades:'Closes',win_rate:'Win Rate',profit_factor:'Profit Factor',
  wins:'Winning Closes',losses:'Losing Closes',avg_win:'Avg Win',avg_loss:'Avg Loss',
  commissions:'Commissions',avg_pnl:'Avg P&L / Close',gain:'Gain % of Net Liq',
  open_premium:'Open Premium',open_positions:'Open Positions',green_days:'Green Days',
  red_days:'Red Days',orders:'Orders',best_strategy:'Best Strategy',
  worst_strategy:'Worst Strategy',largest_win:'Largest Win',largest_loss:'Largest Loss',
};
/* The tiles to render, in order: the reader's choice, else the default. The
   server sends only a choice the grid can draw (`settings.read`). */
export function tileKeys(){
  return S.state.settings.tiles||S.state.settings.tile_default;
}

/* The jobs-block row of the job that is for `role` (`jobs.Role`), so a name the
   registry changes is the one the page runs. */
export function jobFor(role){
  return S.state.scheduler.jobs.find(j=>j.role===role);
}

/* The seconds left of the statement query's cooldown, by the server's clock. */
export function cooldownLeft(sync){
  return sync.cooldown_ends==null?0:Math.max(0,Math.floor(sync.cooldown_ends-serverNow()));
}

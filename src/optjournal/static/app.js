/* The page's shell: the rail of registered views (`VIEWS`), the header, the URL,
   the one load of /api/state, the draw, and the listeners and the ticker that run
   the shell's and the open tab's actions and polls. */

/* Only what the page actually calls: a stale name here reads as "the page uses
   this", which is how the reader's map of what the page does drifts from what it
   does. */
import {$, BASE, DISP, JOBRUN, QUOTE, QUOTES, S, api, cooldownLeft, dispatch, jobFor, once,
  keyDown, pending, runPolls,
  restatement, scopeNote, signedMo, tabList} from './state.js';
import {THEMES, esc, glyph, icon, longDay, monthLabel, plural, readerClock, serverNow,
  setClock, shortDay} from './format.js';
import {watchView} from './watch-view.js';
import {odteView} from './zdte-view.js';
import {reviewView, tradesView} from './trades-view.js';
import {dashboardView} from './dashboard-view.js';
import {calendarView} from './calendar-view.js';
import {portfolioView, positionsView} from './portfolio-view.js';
import {costsView} from './costs-view.js';
import {annualView} from './annual-view.js';
import {marketView} from './market-view.js';
import {settingsView} from './settings-view.js';

/* The shell's own state: the release check's answer and the journals a previous
   download left (each asked once per page load), when the page last asked the
   pulse and the payload and last confirmed it shows what the server holds, the
   timer that draws Sync again while it cools down, the runs it follows
   (`pollRun`), the newest load's number and how many loads are out, and whether
   the Settings panel is drawn (the cog). */
const shell={update:null,previous:null,pulseAt:0,readAt:0,checkedAt:null,cooldown:null,
  runs:new Set(),loadSeq:0,reading:0,settings:false,
  /* The restart a banner button asked for, by the path its button posts to, from
     the press until the page reloads onto the next server or hands the button back
     (`bannerPost`): one at a time, and every button that restarts is drawn from it
     (`restartButton`). */
  restart:null,
  /* The collection status in force: the newest payload's, which the banners drawn
     with no payload in hand still read (`bareBanners`). */
  collection:{},
  /* What the newest payload says of the server's code, when it is not this page's
     release (`staleServerCheck`): the banner's words and whether it can restart. */
  stale:null};

/* ------------------------------------------------ the views

   Every tab, in the rail's order, each its module's registration: its id in the
   URL, its label, the rail destination it sits under and what it draws. A tab is
   one registration and one entry here. An id is a URL, so a leaf keeps its id
   when its label changes: Holdings is still `#tab=positions`. */
const VIEWS=[dashboardView,calendarView,tradesView,portfolioView,positionsView,annualView,
  costsView,reviewView,odteView,marketView,watchView];
const VIEW=Object.fromEntries(VIEWS.map(v=>[v.tab,v]));
const tabName=id=>VIEW[id].label;

/* ------------------------------------------------ the rail

   One destination per rail id, in the order its first leaf is listed, labelled
   and drawn by that leaf. Portfolio carries two leaves and Analysis three,
   because each group answers one question between them: what the account is
   worth and what it holds, and the look back over the whole journal. Calendar
   and Annual are both time views and are separate destinations, because "this
   month day by day" and "every year side by side" are two questions, not one
   asked twice.

   An icon is path data on the 24-unit grid `icon` draws on, stroked and unfilled.
   No fill or stroke on the paths: the colour is `.railico`'s in app.css, which
   keeps every colour in this page inside a theme block. */
const RAIL=VIEWS.filter(v=>v.icon).map(v=>({id:v.rail,label:v.railLabel||v.label,icon:v.icon,
  leaves:VIEWS.filter(l=>l.rail===v.rail).map(l=>l.tab)}));
/* `S.tab` is validated against VIEW, so every tab has a destination. */
const RAIL_OF=id=>RAIL.find(r=>r.leaves.includes(id));

function renderRail(){
  const here=RAIL_OF(S.tab).id;
  $('#rail').innerHTML=RAIL.map(({id,label,icon:path,leaves})=>{
    const on=id===here;
    /* An ACTIVE destination points at the leaf you are on, so clicking it is the
       no-op `syncHash` already guards against minting a history entry for. An
       inactive one points at its first leaf, which is the view that names it.
       Derived, not remembered: a stored "last sub-view per destination" is state
       the URL cannot express, and this page keeps its view coordinates in the
       hash for exactly that reason. */
    return `<button class="tab${on?' on':''}" data-tab="${on?S.tab:leaves[0]}"${
      on?' aria-current="page"':''}><span class="railtile">${icon('railico',path)
      }</span>${esc(label)}</button>`;
  }).join('');
}

/* The sub-view switcher, shown only where a destination has more than one leaf.
   `.seg` rather than a second row of tabs, because that shape already means "pick
   one" everywhere else on this page and a reader should not have to learn that
   two controls with different silhouettes do the same thing. Empty string, not a
   hidden element, for a destination with one leaf: a control that is
   always there and sometimes inert is a control a reader has to test. */
function subnav(){
  const leaves=RAIL_OF(S.tab).leaves;
  if(leaves.length<2) return '';
  return `<div class="seg subnav">${leaves.map(id=>
    `<button data-tab="${id}" aria-pressed="${S.tab===id}"
      >${esc(tabName(id))}</button>`).join('')}</div>`;
}

/* ------------------------------------------------ themes */
const THEME_IDS=()=>THEMES.map(t=>t[0]);
const themeLabel=id=>(THEMES.find(t=>t[0]===id)||THEMES[0])[1];
/* On <html>, not <body>: `:root` is where the default block lives, so both the
   default and every override then resolve against the same element and a theme
   cannot half-apply to a page whose body has not parsed yet. */
function applyTheme(){
  document.documentElement.dataset.theme=S.theme||THEMES[0][0];
  $('#edition').textContent=themeLabel(S.theme||THEMES[0][0])+' Edition';
}
/* Cycles rather than opening a menu. A handful of themes is too few to earn a
   dropdown, and the chip is set in `--t0`, so a caret on it would be decoration
   rather than an affordance. Its `title` says what it does, because a chip that
   reads as a label is not obviously clickable. */
function nextTheme(){
  const ids=THEME_IDS();
  return ids[(ids.indexOf(S.theme||ids[0])+1)%ids.length];
}

/* ------------------------------------------------ the log's dateline

   What the header's kicker says, and the reason it is computed rather than
   written: see the note on #kicker in the markup. Three clauses, each dropped
   rather than faked when its fact is absent, so the line never states something
   the journal cannot back:

     LOG DAY 348 · SINCE 28 AUG 2025 · CARRYING TSLA GOOG META PLTR
     LOG DAY 348 · SINCE 28 AUG 2025 · FLAT          <- nothing open
     BITÁCORA                                        <- empty journal

   `CARRYING` names UNDERLYINGS, not contracts and not a count. A strangle is
   two contracts on one name, so a count of contracts would contradict the
   Trades tab's open cards, the disagreement `campaigns.position_count` exists to
   end. Names sidestep the question: two legs on GOOG are one GOOG either way. The
   server reads them off the campaigns the Trades tab's open rows come from
   (`campaigns.open_by_underlying`), not the statement's position snapshot, which
   cannot hold a position opened since the statement. */
const KICKER_NAMES=4;
function logbookLine(){
  const lb=S.state.logbook;
  /* No first day means nothing has happened in this account, so there is no
     log to be on day N of. The title alone carries the header. */
  if(!lb.day) return 'Bitácora';
  const parts=['Log day '+lb.day], since=longDay(lb.opened);
  if(since) parts.push('since '+since);
  const names=lb.carrying;
  /* Truncated rather than allowed to wrap under the title: this is a small
     letterspaced line (`.kicker`) above the title, and a book of a dozen names
     would push the title down the page. The overflow is counted, not silently
     dropped: "+3 more" is honest about what is not shown. */
  if(!names.length) parts.push('flat');
  else parts.push('carrying '+names.slice(0,KICKER_NAMES).join(' ')
    +(names.length>KICKER_NAMES?' +'+(names.length-KICKER_NAMES)+' more':''));
  return parts.join(' · ');
}
function renderKicker(){
  $('#kicker').textContent=logbookLine();
}

/* ------------------------------------------------ display-currency toggle */
/* The display-currency toggle, as markup for the view-options panel, which
   `renderViewOptions` places beside the trade type; its presses are the shell's
   `data-ccy` action.

   Nothing at all without a quote. A toggle offering only the base currency is a
   control with one position, which reads as broken rather than as "there is
   nothing to restate into", and the section's absence is what lets the panel's
   button disappear on a tab where nothing else is left to choose. */
function ccyControl(){
  const base=BASE(), quotes=QUOTES();
  if(!base||!quotes.length) return '';
  const opts=[{code:base}].concat(quotes);
  const row=opts.map(qo=>{
    const on=qo.code===DISP();
    const tip=qo.per_base?restatement(qo).tip
      : `${base} is the account base currency — IBKR's own conversions, unrestated.`;
    return `<button data-ccy="${esc(qo.code)}" aria-pressed="${on}"
      title="${esc(tip)}">${esc(glyph(qo.code))}${esc(qo.code)}</button>`;
  }).join('');
  const q=QUOTE();
  return `<div><div class="flabel">Currency</div><div class="ccywrap">
    <div class="ccytog">${row}</div>${q
    ? `<div class="ccynote">${esc(restatement(q).caption)}</div>`:''}</div></div>`;
}

/* ------------------------------------------------ the period and view options

   The tabs whose figures the month moves, and the ones the trade type moves, as
   the server builds them (`controls`), because the period stepper appears only
   on the first and the view-options panel offers the trade type only on the
   second. Everywhere else those controls would change nothing on screen, which
   is the page's invariant (a tab's numbers change only with a control it
   displays) read in the direction it is easy to forget: a control it
   displays must move its numbers. Trades lists every position whatever the
   month, so it shows the trade type and not the stepper; Holdings ignores both,
   so it gets neither. */
const drives=(control,tab)=>S.state.controls[control].includes(tab);
/* The trade type in force, the default where none is chosen. */
const tradeType=()=>S.state.trade_types.find(t=>t.key===S.type)||S.state.trade_types[0];

/* THE MONTH STEPPER, the one control that writes `S.month`.

   The walk is All time, then the account's life oldest to newest. The CURRENT
   month is the default, as the reference app (IAG 2.0.16) opens on it with the
   forward button greyed, so a fresh page has the forward button disabled. All
   time is one step before the oldest month. `S.month` is `current` for that
   default, which the URL leaves out so a bookmark follows the calendar into next
   month; All time is spelled `all`. The walk is `month_range` rather than the
   fills-only `months`: with one traded month the walk would have one stop, and
   an empty month is still a real answer, rendered as honest zeros.

   A month with no fills in scope is dimmed, not skipped, and says so in the
   label's tooltip: a label that grew and shrank would move both buttons under
   the pointer. */
function monthSteps(){
  const range=S.state.month_range;
  return ['all'].concat([...range].reverse());
}
function renderPeriod(){
  const el=$('#period'), pick=$('#mpop');
  if(!drives('month',S.tab)){
    el.innerHTML=''; pick.innerHTML='';
    if(pick.matches(':popover-open')) pick.hidePopover();
    return;}
  const steps=monthSteps(), cur=S.month==='current'?S.state.selected_month||'all':S.month;
  const i=steps.indexOf(cur);
  /* A hand-edited month outside the range has no neighbours to step to. Both
     buttons still lead somewhere sensible: back to All time, which is where the
     healed page is heading anyway, and forward to the newest month. */
  const prev=i>0?steps[i-1]:i<0?'all':null;
  const next=i>=0&&i<steps.length-1?steps[i+1]:i<0?steps[steps.length-1]:null;
  const has=cur==='all'||S.state.months.includes(cur);
  const label=cur==='all'?'All time':monthLabel(cur);
  const tipFor=m=>m==='all'?'All time':monthLabel(m);
  /* On every tab with the stepper, the Dashboard included: the month's result
     belongs beside the month it is for, wherever the tiles below are scrolled. */
  const pnl=signedMo(S.state.stats.net_pnl);
  el.innerHTML=`<div class="pstep">
      <button data-month="${prev??''}" ${prev===null?'disabled':''}
        title="${prev===null?'account start':esc(tipFor(prev))}"
        aria-label="Previous period">‹</button>
      <button class="plabel${has?'':' nofill'}" popovertarget="mpop" aria-haspopup="dialog"
        title="${has?'':'No fills in this month. '}Choose a month">${esc(label)}</button>
      <button data-month="${next??''}" ${next===null?'disabled':''}
        title="${next===null?'most recent':esc(tipFor(next))}"
        aria-label="Next period">›</button>
    </div><div class="pfig"><span class="plk caps">Net P&amp;L</span>
      <span class="ppl fig ${pnl.cls}">${pnl.text}</span></div>`;
  pick.innerHTML=monthPicker(steps,cur);
}

/* THE MONTH PICKER, behind the period label: every browsable month at once, a row
   per year, newest first, so a jump of many months is one press rather than many
   presses of an arrow. A month outside the range is a gap, so each row stays a
   January-to-December grid; one with no fills is drawn dim, as the label is.
   Its buttons are the stepper's `data-month`, so a choice loads like a step. */
function monthPicker(steps,cur){
  const range=new Set(steps), filled=new Set(S.state.months);
  const years=[...new Set(steps.filter(m=>m!=='all').map(m=>m.slice(0,4)))].reverse();
  const cell=m=>range.has(m)
    ?`<button data-month="${m}" aria-pressed="${m===cur}"${filled.has(m)?'':' class="nofill"'}
        title="${esc(monthLabel(m))}">${esc(monthLabel(m).split(' ')[0])}</button>`
    :'<span></span>';
  return `<button class="mall" data-month="all" aria-pressed="${cur==='all'}">All time</button>`
    +years.map(y=>`<div class="myear"><span class="myl">${y}</span><div class="mgrid">${
      Array.from({length:12},(_,i)=>cell(`${y}-${String(i+1).padStart(2,'0')}`)).join('')
    }</div></div>`).join('');
}

/* The view options and the button that opens them. The button's LABEL is the
   state in force ("Options · €EUR"), so the choices are on screen without the
   panel being open, which keeps a restated page honest while the currency toggle
   sits in a closed panel. No button at all when the panel would be empty:
   one-currency accounts on a tab with no trade type. */
function renderViewOptions(){
  const pop=$('#vpop'), btn=$('#vbtn');
  const onType=drives('type',S.tab);
  const ccy=ccyControl();
  const parts=[];
  if(onType) parts.push(tradeType().label);
  if(ccy) parts.push(`${glyph(DISP())}${DISP()}`);
  if(!parts.length){
    btn.innerHTML=''; pop.innerHTML='';
    if(pop.matches(':popover-open')) pop.hidePopover();
    return;
  }
  btn.innerHTML=`<button class="btn vbtn" popovertarget="vpop"
    title="View options">${esc(parts.join(' · '))} ▾</button>`;
  pop.innerHTML=(onType?`<div><div class="flabel">Trade type</div>
      <div class="seg">${S.state.trade_types.map((t,i)=>
        `<button data-type="${i?esc(t.key):''}" aria-pressed="${t===tradeType()}"
          ${t.offerable?'':'disabled'} title="${esc(typeNote(t))}">${esc(t.label)}</button>`
      ).join('')}
      </div></div>`:'')
    +ccy
    +(onType?`<div><div class="flabel">Account</div>
      <div class="vacct">${esc(accountLabel())}</div></div>`:'');
}

/* ------------------------------------------------ the view options' words

   What the view-options panel's account line and trade-type buttons say. */
function accountLabel(){
  const n=S.state.account_count;
  return n===0?'No statements':n===1?'Single account':`${n} accounts`;
}
/* What a trade type's button says: the server's note, and for a pressable type on
   another category, which tabs it moves. */
function typeNote(t){
  const [home]=S.state.trade_types;
  return t.offerable&&t.category!==home.category
    ? `${t.note} ${tabList('type',tabName)} switch to ${t.category}, and other tabs stay on `
      +`${home.label.toLowerCase()}.`
    : t.note;
}


/* The class of each tone the collection status gives Sync's dot. */
const COLLECT_DOT={ok:'collect-ok',behind:'collect-behind',need:'collect-need'};

/* What the app itself has to say: collection needs you, a newer version, and a
   journal a previous download left. Each is at most one button because the people
   this is for do not use a terminal; everything the button does is on the server. */
function appBanners(){
  const upd=shell.update, ins=(S.state&&S.state.install)||{};
  const cn=shell.collection;
  let out='';
  if(cn.banner){
    out+=`<div class="card banner"><span><b>Collection:</b> ${esc(cn.message)}</span>
      ${cn.fix==='settings'&&!shell.settings
        ?`<button class="btn" data-settings>Open Settings</button>`:''}</div>`;
  }
  if(upd&&upd.available){
    out+=`<div class="card banner"><b>Version ${esc(upd.latest)} is available</b>
      <span class="dim">(you have ${esc(upd.current)})</span>
      ${ins.update_failed?`<div class="note">${esc(ins.update_failed)}</div>`:''}${upd.cannot_apply
        ? `<div class="note">${esc(upd.cannot_apply)}</div>`
        : restartButton('updgo','/api/update',`Update to ${upd.latest}`,{busy:'Updating…'})}
      ${upd.notes?`<details><summary>What's new</summary>
        <pre class="note">${esc(upd.notes)}</pre></details>`:''}
    </div>`;
  }
  const found=(shell.previous||[])[0];
  /* The sentence is ONE span: the banner is a flex row, so every bare text run in
     it is a flex item of its own, and the full stop after the path would wrap
     onto a line by itself. */
  const unmoved=ins.import_failed?`<div class="note">${esc(ins.import_failed)}</div>`:'';
  /* The list is asked once per load, and the server adopts nothing into a journal
     holding statements, so the first collection's payload takes the offer down. */
  if(found&&ins.supervised&&!S.state.account_count){
    out+=`<div class="card banner"><span><b>Found your journal</b> in
      <span class="mono">${esc(found)}</span>.</span>
      ${restartButton('impgo','/api/install/import','Use this journal',
        {attrs:` data-source="${esc(found)}"`})}
      ${unmoved}<div class="note">It moves into ${esc(ins.home)}, where every future version
      finds it.</div></div>`;
  }else if(unmoved&&ins.supervised){
    out+=`<div class="card banner"><span><b>Your journal was not moved.</b></span>${unmoved}</div>`;
  }
  return out;
}

/* A button that restarts the server, by the path it posts to, as the restart
   under way has it (`shell.restart`): disabled while there is one, and busy, under
   its `busy` label, while it is the one pressed. So a redraw during the wait cannot
   hand any of them back for a second press. */
function restartButton(id,path,label,{busy=label,attrs=''}={}){
  const r=shell.restart, mine=r===path;
  return `<button class="btn${mine?' busy':''}" id="${id}"${attrs}${r?' disabled':''}>${
    esc(mine?busy:label)}</button>`;
}

/* Ask whether another download left a journal this one could adopt. Once per page
   load rather than on the payload it polls: on macOS each look through Downloads,
   Desktop and Documents can ask the reader for access. */
async function checkPrevious(){
  const found=await api('/api/install/import');
  shell.previous=found.ok?found.previous:null;
  await keepPlace(draw);
}

/* Ask the server whether a newer release exists. Once per page load: the server
   caches the answer for hours, and an offline laptop just shows no banner. */
async function checkUpdate(){
  const answer=await api('/api/update');
  shell.update=answer.ok===false?null:answer;
  await keepPlace(draw);
}

/* What draw() draws with no payload in hand: the first read is still in flight,
   or it failed, or its payload could not be drawn. A release whose migration
   fails on this journal answers every read with a 500, and the update that fixes
   it must still be offered, which it can be: POST /api/update never opens the
   journal. The journal banners read the payload, so only the update banner, and
   a collection banner an earlier payload left, can show here. */
function bareBanners(){
  $('#body').innerHTML=appBanners();
  /* Sync runs the job the payload names for it, so with none it waits for one,
     and the cooldown an earlier payload drew is no longer the one in force. */
  clearTimeout(shell.cooldown);
  $('#sync').disabled=true;
}

/* Redraw without moving what the reader is in. The update check answers seconds
   after the page, by which time the reader may be typing into a journal entry,
   and a banner landing above it would move the field under the cursor. So
   whatever holds focus stays where it was on screen: the page scrolls by exactly
   the height the redraw added above it. Shared by every redraw the reader did
   not ask for: the banners, and the page following the server. */
async function keepPlace(redraw){
  const was=document.activeElement, top=was&&was!==document.body
    ?was.getBoundingClientRect().top:null;
  await redraw();
  const now=document.activeElement;
  if(top!==null&&now&&now!==document.body)
    window.scrollBy(0,now.getBoundingClientRect().top-top);
}

/* After a restart is asked for, reload once the probe answers a boot other than
   the one the restart's reply named, for as long as the reply says to wait, and
   answer whether it reloaded. The old server keeps answering until its scheduler
   has stopped, and a reload then would land on a process about to exit. An older
   server names no boot in either reply, and its successor does, so the reload
   still comes. */
async function awaitRestart(ures){
  const wait=ures.wait_s??Infinity;
  for(let s=0;s<wait;s++){
    await new Promise(r=>setTimeout(r,1000));
    /* No answer is a server gone, or not back yet. */
    const answer=await api('/api/ping',{cache:'no-store'});
    if(answer.ok!==false&&answer.boot!==ures.boot){
      location.reload();
      /* Stay in the browser's leave dialog keeps this page, with its buttons held. */
      note('Reload this page to use the new version.','warn');
      return true;
    }
    /* An idle scheduler stops within a second, so the old server still answering
       at the second poll is waiting out its run in progress, a fetch for as long
       as `scheduler.STOP_WAIT_S`. Not a success, which fades within the wait. */
    if(s===1&&answer.ok!==false)
      note('optjournal restarts once the run in progress has finished, which can take '
        +'several minutes. The page reloads by itself.','warn');
  }
  note('optjournal has not come back. '+remedy(S.state),'bad');
  return false;
}

/* One press of a banner button: POST, then wait for the restart, the only one
   (`shell.restart`) until the page reloads. Every button that restarts is drawn
   from it at the press, the stale server's banner's included (`renderHold`).
   EVERY way this can end short of a reload hands the buttons back, redrawn: a
   refusal, a network error, a reply that is not JSON, or a server not back within
   the wait its reply named. */
function bannerPost(path,body,failed,started){
  if(shell.restart) return;
  shell.restart=path;
  return once(path,draw,async()=>{
    const ures=await api(path,{method:'POST',body});
    if(ures.ok){note(started(ures),'ok'); if(await awaitRestart(ures)) return;}
    /* Already on the newest: the banner came from a check older than the update
       that made it true, so it goes rather than offering the same click again. */
    else if(ures.kind==='current'){
      shell.update={...shell.update,available:false}; note(ures.message,'ok');}
    else note(failed+ures.message,'bad');
    shell.restart=null;
  });
}

/* THE PAGE FOLLOWS THE SERVER. Collection runs by itself, so the data moves while
   the page sits open. Every minute while visible, and on coming back to the tab,
   the page asks `/api/pulse` (`state.pulse_state`). A moved `stamp` reloads
   everything, and so does a changed collection status: the status is derived from
   the payload's scheduler block, which Settings draws and the banner sends the
   reader to, so the two are read together. A status changes a few times a day.

   NOT A REFRESH BUTTON PER TAB: one payload feeds every tab, so each button would
   reload the same thing, and a button is something to remember to press. The
   refreshes the page has are for the outside feeds read on demand (quotes, the
   0DTE readings, the economic calendar). */
const PULSE_MS=60000;
async function pulse(){
  shell.pulseAt=Date.now();
  const answer=await api('/api/pulse');
  /* A missed pulse is the next minute's to make up. */
  if(answer.ok===false||!S.state) return;
  setClock(answer.clock);
  if(answer.stamp!==S.state.stamp
     ||JSON.stringify(answer.collection)!==JSON.stringify(shell.collection)){
    await keepPlace(load);
    return;
  }
  shell.checkedAt=serverNow();
  const fresh=$('#fresh'); if(fresh) fresh.textContent=freshNote();
}

/* ------------------------------------------------ one ticker

   The shell's polls and the open tab's, run every few seconds and on coming back
   to the tab, and the open tab's after a draw (`runPolls`), and only while the
   page is visible: a hidden tab's timers are throttled, and the first check
   after it is shown again is the one that counts. */
const SHELL_POLLS={polls:[
  {due:shown=>!!S.state&&(shown||Date.now()-shell.pulseAt>=PULSE_MS),run:pulse},
  /* With no payload in hand, from a read that failed or one the page could not
     draw, there is no stamp to pulse against: the page reads it again as often,
     once the read it has out has answered. */
  {due:shown=>!S.state&&!shell.reading&&(shown||Date.now()-shell.readAt>=PULSE_MS),run:load},
  /* While collection runs, or a run a save asked for has not ended, the page
     follows it: Sync's dot turns from running to done, and the figures fill in,
     without a reload by hand. Each is a full /api/state, so only then, and only
     once the read it has out has answered: a newer read would discard it. */
  {due:()=>!!S.state&&!shell.reading&&(shell.collection.busy||shell.collection.requested),
    run:()=>keepPlace(load)},
  /* A run a press found in flight, followed to its end (`pollRun`). */
  {due:()=>shell.runs.size>0,run:()=>Promise.all([...shell.runs].map(pollRun))},
]};
const TICK_MS=5000;
setInterval(()=>runPolls([SHELL_POLLS,VIEW[S.tab]],false,ctx),TICK_MS);
document.addEventListener('visibilitychange',()=>runPolls([SHELL_POLLS,VIEW[S.tab]],true,ctx));

/* When the page last confirmed it shows what the server holds: a load, or a
   pulse that found nothing new. */
function freshNote(){
  return 'checked '+readerClock(shell.checkedAt);
}

/* The shell's own keys: the tab, the scope the payload is read for (type and
   month), the display currency and the theme. */
const SHELL_URL={
  read(hs){
    /* Validated against the registered tabs rather than trusted: an unknown id
       would otherwise render "nothing here yet" from a URL. An ABSENT key must
       reset to the default, not leave the current tab standing: the back button
       lands on entries whose hash has no tab key, and keeping the old tab would
       make syncHash rewrite it into the entry just navigated to. */
    const tab=hs.get('tab');
    S.tab=tab&&Object.hasOwn(VIEW,tab)?tab:'dashboard';
    S.type=hs.get('type')||null;
    /* `current` is the default, so a link can carry it and a hash without one
       means it. */
    S.month=hs.get('month')||'current';
    S.ccy=(hs.get('ccy')||'').toUpperCase()||null;
    /* Validated against the registry, like the tab: an unknown id would otherwise
       put an unstyled `data-theme` on <html>, where the attribute matches no block
       and the page silently falls back to `:root` while the chip claims the bogus
       name. Healing to null instead means the chip and the palette agree. */
    const th=(hs.get('theme')||'').toLowerCase();
    S.theme=THEME_IDS().includes(th)?th:null;
  },
  /* Defaults are omitted so the common case has a clean URL, and so a stale key
     cannot outlive the state it described. The display currency's default is the
     account base and the theme's is Leather, which `:root` already carries, so
     only a restatement and another palette are worth recording. */
  write(hs){
    if(S.tab!=='dashboard') hs.set('tab',S.tab);
    if(S.type) hs.set('type',S.type);
    if(S.month!=='current') hs.set('month',S.month);
    if(S.ccy&&S.ccy!==BASE()) hs.set('ccy',S.ccy);
    if(S.theme&&S.theme!==THEMES[0][0]) hs.set('theme',S.theme);
  },
  /* A currency the account has no quote for falls back to base on display (DISP
     does that); clearing it makes the hash heal to match. Healed on every draw
     rather than in load() because a hash edit is a same-document navigation --
     load() never runs for it, only the hashchange -> draw path does. */
  heal(){
    if(S.ccy&&S.ccy!==BASE()&&!QUOTES().some(qo=>qo.code===S.ccy)) S.ccy=null;
  },
};

/* ------------------------------------------------ view state in the URL

   The filter, the month, the tab and each view's own coordinates live in the
   hash so a reload lands on the view you left, and so a link carries it.

   ONE TABLE: the shell's keys, then each view's, which the view's registration
   reads, writes and heals (`url`). A key the payload decides is healed against it
   before the URL is written, so the address bar never names what the page cannot
   show.

   `replaceState`, not `location.hash = ...`: assigning pushes a history entry
   per click, so toggling a filter a few times buries the page under back-button
   history. Only a tab jump pushes (`syncHash`). */
const URL_KEYS=[SHELL_URL,...VIEWS.map(v=>v.url).filter(Boolean)];
function applyHash(){
  const hs=new URLSearchParams(location.hash.replace(/^#/,''));
  URL_KEYS.forEach(u=>u.read(hs));
}
/* Before syncHash, with the payload in hand. A surviving day holds fills in the
   payload, so its month is the payload's own, and it is pinned after the heal: a
   day the payload does not hold (a failed read's leftover, say) must not name a
   month over figures from another. */
function healHash(){
  URL_KEYS.forEach(u=>u.heal&&u.heal());
  pinDayMonth();
}
function syncHash(push){
  const hs=new URLSearchParams();
  URL_KEYS.forEach(u=>u.write(hs));
  const next=hs.toString()?'#'+hs:'';
  if(next===location.hash) return;
  /* A tab jump is a navigation, so it pushes and the back button walks tabs.
     Everything else -- filter, month, currency -- mutates the current entry:
     those are adjustments to the view you are on, and pushing them would bury
     the tab trail under one entry per click. Clicking the current tab is a
     no-op by the guard above, so it cannot mint duplicate entries. */
  if(push) history.pushState(null,'',location.pathname+next);
  else history.replaceState(null,'',location.pathname+next);
}

/* ------------------------------------------------ shell */
function draw(push){
  renderHold();
  if(!S.state) return bareBanners();
  healHash();
  const fk=focusKey();
  syncHash(push);
  /* Before the regions render, not after: the attribute drives every colour on the
     page, so setting it later would paint one frame in the old palette. */
  applyTheme();
  REGIONS.forEach(([,write])=>write());
  restoreFocus(fk);
  const bind=VIEW[S.tab].bind;
  if(bind) bind(ctx);
  runPolls([VIEW[S.tab]],false,ctx);
  drawSync(S.state);
}

/* The regions draw() rewrites, each with its writer, in the order they are
   written. Focus a redraw took from any of them is put back (`focusKey`). */
const REGIONS=[[['rail'],renderRail],[['kicker'],renderKicker],[['period'],renderPeriod],
  [['vbtn','vpop'],renderViewOptions],[['body'],renderBody],[['foot'],renderFoot]];

/* The banners, the settings panel while it is open, the sub-view switcher, the
   trade type's note and the open tab. */
function renderBody(){
  /* WHAT THE USER WAS TYPING SURVIVES THE RENDER.
   *
   * #body re-renders by replacing its innerHTML wholesale, which discards a
   * field's text, its focus and the node, and a redraw can come at any moment (a
   * poll, a feed answering). So the value and cursor of every field the open tab
   * and the settings panel register (`preserve`) are carried across, keyed by
   * element id. */
  const keep=preserveInputs();
  /* A VIEW THAT THROWS MUST NOT LEAVE A BLANK PAGE.
   *
   * Every view function reads deep into the payload, so one unexpected shape
   * throws a TypeError halfway through building the string. `innerHTML` is then
   * never assigned, #body keeps the PREVIOUS tab's markup or nothing at all, and
   * the only evidence is a stack trace in a console the reader is not looking at.
   *
   * The catch does not swallow it. The error is re-thrown on a later task so the
   * console still gets the trace with its original stack, and the reader gets a
   * banner naming the tab that failed. A journal that renders half a screen and
   * stays silent is worse than one that says it could not read the reply:
   * silence, here, looks like "there is no data", which is a different claim. */
  let html;
  try{
    html=appBanners()+tradesView.prompt.render()+(shell.settings?settingsView.render():'')+subnav()+scopeNote(S.tab,tabName)
      +VIEW[S.tab].render();
  }catch(err){
    note(`Could not render the ${S.tab} tab: ${String(err&&err.message||err)}`
      +'. The reply may be from a different version of the server. '+remedy(S.state)
      +' The browser console has the full trace.','bad');
    html=`<div class="card"><div class="empty">This tab could not be rendered from `
      +`the server's reply</div></div>`;
    setTimeout(()=>{throw err;},0);
  }
  $('#body').innerHTML=html;
  restoreInputs(keep);
}

/* innerHTML rather than textContent for the `#fresh` span and the dev-mode tag,
   so the dynamic pieces are escaped. The tag is visible and always on in dev
   mode: a dev should never wonder whether dev mode is on, and should never ship
   a screenshot not knowing it was. */
function renderFoot(){
  const st=S.state, cn=shell.collection;
  $('#foot').innerHTML=`optjournal ${esc(st.version)} · ${esc(st.db)}`
    +`${cn.through?` · statements through ${esc(shortDay(cn.through))}`:''}`
    +` · <span id="fresh">${esc(freshNote())}</span> · loopback only, `
    +`no authentication${st.dev?' · <b class="devtag">dev mode</b>':''}`;
}

/* The Sync button from one payload: whether it can be pressed, its tooltip, and
   the collection dot. */
function drawSync(st){
  const cn=shell.collection;
  const b=$('#sync'), sync=st.sync, rem=cooldownLeft(sync);
  /* The cooldown runs down with the clock alone, so Sync is drawn again when it
     would read otherwise: at the next minute its tooltip counts, or as it ends. */
  clearTimeout(shell.cooldown);
  shell.cooldown=rem>0?setTimeout(()=>drawSync(st),(rem%60||60)*1000):null;
  b.classList.remove('busy');
  /* THE COLLECTION DOT. Sync is where a reader looks to ask "is this up to date",
     so the one answer (`collection_status`) is its colour and the first line of
     its tooltip; the second line is what pressing it would do, or why it is
     held, unless the first line is that reason. */
  b.classList.remove(...Object.values(COLLECT_DOT));
  if(COLLECT_DOT[cn.tone]) b.classList.add(COLLECT_DOT[cn.tone]);
  let does;
  /* Held back by the server's reason; busy while a run is in flight, which a
     second fetch would only meet the fetch lock of. */
  if(cn.sync_held){b.disabled=true;does=cn.sync_held;if(cn.busy) b.classList.add('busy');}
  else if(rem>0){b.disabled=true;
    does=`Cooldown: ${Math.ceil(rem/60)}m left. Prevents spending an IBKR request for data that cannot have changed.`;}
  else {b.disabled=false;does='Fetch from IBKR now (spends one request).';}
  if(pending.has(JOBRUN(jobFor('sync')))){b.disabled=true; b.classList.add('busy');}
  b.title=(cn.message&&cn.message!==does?cn.message+'\n':'')+does;
}

/* Read the value, selection and focus of every field the open tab and the open
 * settings panel register (`preserve`), before a render.
 *
 * Keyed by `id` because that is what survives innerHTML replacement: the NODES do
 * not, so nothing can be held by reference. A field is carried only if its view
 * names it, so a new field is one entry in its registration rather than a rule the
 * shell's selector happens to cover: without it, a redraw mid-sentence in the
 * journal form discards writing that nothing in this database can rebuild.
 *
 * `data-subject` is the other half, and it is a different failure. An id is unique
 * per RENDER, not per subject: `#wearn` is the earnings field whatever row is open,
 * so selecting another symbol would restore the previous symbol's typed date under
 * the new symbol's heading, and pressing Save would write it there. A field may
 * name what it is editing, and a restore across subjects is refused rather than
 * reconciled.
 *
 * `data-bound` is the opposite case. A bound field renders its value from state
 * that its own input handler writes on every keystroke, so the new markup already
 * holds what was typed, and putting the old text back can only be wrong: a render
 * before the 0DTE feed answers would restore its empty text over the reading the
 * next render writes. A bound field gets its focus and caret back, never its old
 * value. */
function preserveInputs(){
  const keep={};
  [VIEW[S.tab],shell.settings&&settingsView].forEach(v=>((v&&v.preserve)||(()=>[]))().forEach(id=>{
    const el=document.getElementById(id); if(!el) return;
    keep[id]={value:el.value,subject:el.dataset.subject||'',
      start:el.selectionStart,end:el.selectionEnd,checked:el.checked,
      focused:document.activeElement===el};
  }));
  return keep;
}

/* Put it back on the freshly rendered nodes.
 *
 * A field the new render does not contain is simply dropped: the tab changed, and
 * carrying text into a different panel would be worse than losing it. So is one
 * whose subject changed under it, for the same reason one level finer. setSelectionRange
 * is guarded because it throws on input types that do not support selection. */
function restoreInputs(keep){
  Object.keys(keep).forEach(id=>{
    const el=document.getElementById(id); if(!el) return;
    const was=keep[id];
    if((el.dataset.subject||'')!==was.subject) return;
    if(!('bound' in el.dataset)) el.value=was.value;
    /* A checkbox's state is `checked`, not its value. */
    if(el.type==='checkbox') el.checked=was.checked;
    if(was.focused){
      el.focus();
      try{ el.setSelectionRange(was.start,was.end); }catch(e){ /* unsupported type */ }
    }
  });
}

/* WHICH CONTROL HAD FOCUS, said so the next render can answer it.
 *
 * `preserveInputs` carries a text field's focus, not a button's: every redraw
 * replaces the pressed button and focus falls to <body>, so a keyboard reader
 * pressing Enter on a cost chip, a sort header or a calendar day would tab back
 * from the top of the page after every press.
 *
 * The key is the nearest element, from the focused one upward, that names itself
 * in a way a re-render keeps: an id, an aria-label, or its data attributes (the
 * page's behaviour hooks, `[data-cost="STK"]`). An aria-label outranks the data
 * attributes because a data VALUE can move under a control (the month stepper's
 * `data-month` is the month it leads to), while "Previous period" stays itself.
 * Counted within the region draw() rewrote, so a rail tab and a sub-view button
 * that share `data-tab="annual"` are not confused; `inner` finds a keyless button
 * inside a keyed row (the watchlist's symbol button in `tr[data-wsel]`). */
const FOCUSABLE='button,input,select,textarea,summary,[tabindex]';
function focusKey(){
  const el=document.activeElement, box=el&&el.closest&&el.closest(
    REGIONS.flatMap(([ids])=>ids).map(id=>'#'+id).join(','));
  if(!box) return null;
  for(let node=el;node&&node!==box;node=node.parentElement){
    const aria=node.getAttribute('aria-label');
    const sel=node.id?'#'+CSS.escape(node.id)
      :aria?`[aria-label="${CSS.escape(aria)}"]`
      :[...node.attributes].filter(at=>at.name.startsWith('data-'))
        .map(at=>`[${at.name}="${CSS.escape(at.value)}"]`).join('');
    if(!sel) continue;
    return {el,box:'#'+box.id,sel,nth:[...box.querySelectorAll(sel)].indexOf(node),
      inner:node===el?-1:[...node.querySelectorAll(FOCUSABLE)].indexOf(el)};
  }
  return null;
}
/* Only when the node itself was replaced: a control draw() does not rewrite (the
   theme chip, the sync button) never lost focus, and a field `restoreInputs`
   already refocused is left alone. */
function restoreFocus(fk){
  if(!fk||fk.el.isConnected) return;
  if(document.activeElement&&document.activeElement!==document.body) return;
  const box=$(fk.box), host=box&&box.querySelectorAll(fk.sel)[fk.nth];
  const next=host&&fk.inner>=0?host.querySelectorAll(FOCUSABLE)[fk.inner]:host;
  if(next) next.focus({preventScroll:true});
}

/* WHAT THE APP SAYS, and the one writer of #msg. The kind is a class and its
   colours live in the theme blocks: inline colours outrank every rule, so no theme
   could repaint them. Text is said as text, and `html` is the caller saying it
   built markup. A note raised with an `id` can be taken down by whoever raised it
   (`dropNote`), which leaves a newer note standing for its reader.

   Only a success goes by itself. CSS fades it (`.msgbar>.ok`), and the class is taken
   away when that fade ends: a success has been read the moment it appears, while
   a failure the reader looked away from must still be there when they look back. */
let noteId=null;
/* The kinds a note is raised in: the tones a reply carries (`outcome.Tone`), which
   a run's note is shown in as sent, each with its `.msgbar` rule. */
const NOTE_KINDS=['bad','warn','ok'];
function note(text,kind,{id=null,html=false}={}){
  if(!NOTE_KINDS.includes(kind)) throw new TypeError(`no note kind ${kind}`);
  const m=$('#msg');
  if(html) m.innerHTML=text; else m.textContent=text;
  m.className=kind; noteId=id;
  /* A success over a success starts its fade again. */
  (m.getAnimations?.()||[]).forEach(a=>{a.currentTime=0;});
}
function dropNote(id){
  if(noteId!==id) return;
  $('#msg').className=''; noteId=null;
}

/* Run a registered job from the page, its jobs-block row `j`: Sync, the
 * calendar's Refresh and the history import's Import now, each by the job it runs.
 *
 * WHETHER IT ASKS FOR CONFIRMATION IS DECIDED SERVER-SIDE, by
 * `JobRow.spends_request`, which comes from the registry's
 * `spends_broker_request`, and `requests` says how many it spends: one for a
 * sync, one per year for a history import.
 * The page holds no list of which jobs touch the broker, for the same reason it
 * holds no copy of the calendar's default filter: a second copy of a fact is a
 * copy that drifts.
 *
 * The server runs it and answers the note to show, in its tone, whatever the job
 * and however it ended. A `busy` refusal (409) means a run of it is already in
 * flight, a working system and not an error, so the page follows that run to its
 * end (`shell.runs`). Any other refusal carries no tone and reads as one.
 *
 * Its button is drawn busy from the write map (`JOBRUN`) until the reply and the
 * reload after it have landed. */
function runJob(j,requests=1){
  if(j.spends_request&&!confirm(`Run the ${j.label} now?\n\nThis spends `
    +`${plural(requests,'IBKR Flex request')} against your `
    +'Flex request budget. IBKR locks out clients that ask too often.')) return;
  return once(JOBRUN(j),draw,async()=>{
    const res=await api('/api/jobs/run',{method:'POST',body:{job:j.job}});
    note(res.message,res.tone||'bad');
    if(res.kind==='busy'&&res.run_id) shell.runs.add(res.run_id);
    await load();
  });
}


/* One poll of a run the page follows, on the shell's ticker until the server says
 * it ended, however long it takes; then what the server says of it, and the
 * state it left. The server answers a run in flight only while its process holds
 * the job's lock, so a `running` row whose process died reads as ended at the
 * next poll. A server that stops answering ends the follow, said. */
async function pollRun(id){
  const jres=await api(`/api/jobs/run?id=${encodeURIComponent(id)}`);
  /* Still running, or another poll of it has said how it ended. */
  if((jres.ok&&!jres.tone)||!shell.runs.delete(id)) return;
  /* A finished run carries its tone, and the terminal statuses read
     differently on purpose: `nothing` is a healthy empty run (the normal
     outcome for a bars poll outside the session), neither a success nor a
     failure. */
  if(jres.ok) note(jres.message,jres.tone);
  else note('Lost track of the run: '+jres.message,'warn');
  await load();
}

/* The version of the code this page ships with, written into the file because a
   server of another release serves the file as it is and cannot say it. A payload
   of another version, or of none, comes from a process left running across an
   update, and the page raises the restart banner. Set with pyproject's by
   `scripts/release`, and held equal to it by `test_web`. */
const PAGE_VERSION='0.6.3';

/* How to restart the server the page faces: its own words, or, with no payload
   or from an older server, the Start file's. */
function remedy(state){
  return ((state||{}).install||{}).remedy||'Close its window and open Start optjournal again.';
}

/* A stale server, said in the banner the page keeps for it (`renderHold`); answers
   whether the payload is one. Not a console warning (nobody has devtools open on
   their own journal) and not a thrown error: one fixed sentence saying the figures
   may be from the old version and how to restart, over the figures the page can
   draw from the payload, or over none where it cannot draw it (`load`). Checked on
   every payload, so a payload of this page's release takes the banner down.

   Where the server can restart, the button beside the sentence is the whole
   instruction: the remedy would ask for by hand what the button does. */
function staleServerCheck(state){
  const stale=!!state.code_changed||state.version!==PAGE_VERSION;
  const restartable=state.install.restartable;
  shell.stale=!stale?null:{restartable,
    says:'Bitácora was updated while it was running, so the figures on '
      +'this page may be from the old version. '
      +(restartable?'Restart it to load the new one.':remedy(state))};
  return stale;
}

/* The stale server's banner, in a slot of its own beside the notes, so no note
   replaces it: it holds until its cause clears. Written only when it changes, so
   its live region announces it once and not on every redraw. */
let holdDrawn='';
function renderHold(){
  const st=shell.stale, html=!st?'':esc(st.says)+(st.restartable
    ?' '+restartButton('restartgo','/api/restart','Restart now'):'');
  if(html===holdDrawn) return;
  holdDrawn=html;
  const hold=$('#hold');
  hold.innerHTML=html; hold.className=st?'bad':'';
}

/* The query `/api/state` is asked with, from the view state. ONE function, read by
   load() and by the hashchange handler, so "which keys does the server see" has a
   single answer, and a typed or back/forward change of any of them reloads. */
function stateQuery(){
  const qs=new URLSearchParams();
  /* The month as the page spells it: `current` asks the server for the month
     today falls in, which only it can resolve. A linked day with no month names
     its own month: `#calday=2026-07-24` must load July, or the drill-down has no
     data behind it. */
  qs.set('month',S.month==='current'?viewMonth()||'current':S.month);
  if(S.type) qs.set('type',S.type);
  /* And what each view's own state asks the server for (`scope`). */
  VIEWS.forEach(v=>v.scope?.query(qs));
  return qs.toString();
}

/* A linked day with no month key names its own month (stateQuery above), and the
   figures in hand are for it, so it is pinned as the month. Held in the day alone,
   the month would go when the day does (it heals away when it holds no fills, a
   failed read rolls back to LOADED, the reader clears it), leaving the figures of
   the day's month under a URL that means the current month, which a reload then
   opens. The current month keeps its default spelling, `current`, as the stepper
   leaves it. TWO callers, because the day can arrive by two paths: load() for a
   read, and draw() for a hash the handler did not reload for (the same link
   followed again asks for the same month, so no read runs and applyHash has just
   put the month back to `current`). */
function pinDayMonth(){
  const dm=S.month==='current'&&viewMonth();
  if(dm&&dm!==S.state.current_month) S.month=dm;
}
/* The month a tab's own state names, asked of its registration (`period`): the
   Calendar's linked day's. */
function viewMonth(){
  return VIEWS.map(v=>v.period?.month()).find(Boolean);
}

/* THE SCOPE THE PAYLOAD IN HAND WAS READ FOR, so a failed read can put it back.
 *
 * Every control that changes the query writes its new value into S and THEN calls
 * load(). When the read fails the page redraws from the payload it still has, and
 * without this the header, the view button and the URL would name the scope asked
 * for over the figures of the old one, through every later redraw until the next
 * successful load. Recorded as each payload lands rather than at the top of
 * load(), because by then S already holds the scope being asked for.
 *
 * The keys are the ones stateQuery() sends, each with the state that holds it:
 * the shell's, and each view's own (`scope`). Not `calday`, although with no month
 * key it does name the month asked for: load() pins that month into `month` once
 * its figures land, so the month is recorded here and the day stays what it is, a
 * selection within the payload that draw() drops when the payload holds no fills
 * for it. */
const SCOPE_KEYS=[[S,'month'],[S,'type'],...VIEWS.flatMap(v=>v.scope?v.scope.keys.map(key=>[v.scope.state,key]):[])];
let LOADED=[];
async function load(){
  /* The newest load wins. The page reloads by itself while collection runs, and
     a slower reply landing after the reader's own (a filter, a month) would put
     the scope it was asked for back over the one on screen. */
  const seq=shell.loadSeq=shell.loadSeq+1;
  shell.readAt=Date.now();
  const qs=stateQuery();
  /* A refusal says why in its `message`, the reason the reader can act on. */
  shell.reading++;
  const reply=await api('/api/state?'+qs);
  shell.reading--;
  const st=reply.ok===false?null:reply, why=st?'':reply.message;
  if(seq!==shell.loadSeq) return;
  /* A button an action disabled in place is handed back by the redraw its load()
     ends in, which replaces it. A reply that cannot be read therefore still
     redraws, from the payload already in hand, or that button stays disabled with
     nothing left to wait for. */
  if(!st){
    /* During a restart a read fails because the old server is going, which the
       restart's wait already says. */
    if(!shell.restart) note('Could not read state: '+why,'bad',{id:'read'});
    /* Over figures that did not move, with the controls that produced them: the
       banner says the read failed, and nothing else claims otherwise. */
    if(S.state) LOADED.forEach(([state,key,value])=>{state[key]=value;});
    draw();
    return;
  }
  /* A failed read's banner never goes by itself, which is wrong once the server
     answers; a newer note (a Sync's refusal) is left for its reader. */
  dropNote('read');
  S.state=st;
  shell.collection=st.collection;
  setClock(st.clock); shell.checkedAt=serverNow();
  const stale=staleServerCheck(S.state);
  try{
    /* Before the heal below, so a day in a month the account never had still heals
       to all time. */
    pinDayMonth();
    /* A month outside the account's lifetime heals to ALL TIME, because that is
       what the server answered it with (selected_month null, all-time figures).
       Healed to the current month instead, `#month=1999-01` would draw all-time
       figures and leave a URL whose reload, and whose next Sync or type switch,
       showed the current month. Both entry points arrive here, a fresh load
       and a typed hash, so they heal alike. Months WITH no fills are legitimate --
       validated against month_range, not the fills-only list, or picking one would
       revert on the very next load. */
    if(S.month!=='current' && S.month!=='all'
       && !S.state.month_range.includes(S.month))
      S.month='all';
    /* Server-resolved, so an unrecognised type falls back to everything here too
       instead of leaving the button set out of step with the numbers. */
    S.type=S.state.trade_type===S.state.trade_types[0].key?null:S.state.trade_type;
    /* AFTER the heals the server answered with, so what is remembered is the scope
       these figures are for rather than the one that was asked for. */
    LOADED=SCOPE_KEYS.map(([state,key])=>[state,key,state[key]]);
    /* A view's state the payload offers no choice for was answered as something
       else: read again without it. */
    if(VIEWS.map(v=>v.scope?.heal(S.state)).some(Boolean)) return load();
    draw();
  }catch(err){
    /* A payload the page cannot read, from a server the banner already says is
       stale: the banner, over no figures, until the restart it asks for. */
    if(!stale) throw err;
    S.state=null; draw();
  }
}

/* ------------------------------------------------ the shell's actions

   What the shell's own regions and the header's buttons do, keyed by hook like a
   view's (`dispatch` in state.js). */
const SHELL_ACTIONS={
  click:{
    /* The rail and the sub-view switcher. Both are navigation, so both push a
       history entry and the back button walks them. Going somewhere closes
       Settings, which would otherwise sit on top of every tab visited. */
    'data-journal-prompt':(el,ev,ctx)=>{
      if(el.dataset.journalPrompt==='open') shell.settings=false;
      return tradesView.prompt.act(el,ctx);
    },
    'data-tab':el=>{S.tab=el.dataset.tab; shell.settings=false; draw(true);},
    /* The month stepper goes through load(), never a redraw: the stats are
       aggregated server-side per period, so a step that only redrew would show a
       month the server never filtered for. `all` is All time. */
    'data-month':el=>{
      const pick=$('#mpop'); if(pick.matches(':popover-open')) pick.hidePopover();
      /* A selection from the old month means nothing in the new. */
      VIEWS.forEach(v=>v.period?.leave());
      /* Landing back on the current month is the default again, not a pin:
         the URL stays clean and follows the calendar forward. */
      const m=el.dataset.month||null;
      S.month=m===S.state.current_month?'current':m; load();},
    /* Server-side like the month, so the aggregations are recomputed rather than
       the page trying to re-sum a filtered subset of totals. */
    'data-type':el=>{const t=el.dataset.type||null;
      if(t===S.type) return; S.type=t; load();},
    'data-ccy':el=>{S.ccy=el.dataset.ccy; draw();},
    'data-job':el=>runJob(S.state.scheduler.jobs.find(j=>j.job===el.dataset.job),
      Number(el.dataset.requests)),
    '#updgo':()=>bannerPost('/api/update',null,'Could not update: ',
      ures=>`Installing version ${ures.version}. The page reloads by itself.`),
    '#impgo':el=>bannerPost('/api/install/import',{source:el.dataset.source},
      'Could not use that journal: ',()=>'Moving your journal. The page reloads by itself.'),
    '#restartgo':()=>bannerPost('/api/restart',null,'Could not restart: ',
      ()=>'Restarting. The page reloads by itself.'),
    /* Every way to Settings: the collection banner's, and a view's own to where a
       thing is set, which names the field it leads to, so a press with Settings
       already open still takes the reader there. */
    'data-settings':el=>{
      const to=el.dataset.settings;
      shell.settings=true; draw();
      if(to) $('#'+to).focus();
    },
    '#cog':()=>{shell.settings=!shell.settings; draw();},
    /* The edition chip IS the theme control. `draw()` without a push, because
       recolouring is an adjustment to the view you are on rather than a
       navigation -- the same rule the currency toggle and the filters follow. */
    '#edition':()=>{S.theme=nextTheme(); draw();},
    '#sync':()=>runJob(jobFor('sync')),
  },
  /* A success's fade has ended, so it leaves the layout. Its own animation, not
     one of a button inside it. */
  animationend:{'#msg':(el,ev)=>{if(ev.target===el){el.className=''; noteId=null;}}},
};

/* The shell's services, as every view's action, poll and binder is handed them. */
const ctx={draw,load,note,runJob};

/* ONE LISTENER PER EVENT TYPE, on the document. The live actions are the shell's,
   the open tab's and the settings panel's while it is open, so a tab's controls do
   nothing off its tab. `toggle` does not bubble, so it is caught on its way down. */
const live=()=>[SHELL_ACTIONS,VIEW[S.tab].actions||{},shell.settings?settingsView.actions:{}];
for(const type of ['input','change','submit','dragstart','dragover','dragleave','drop',
  'dblclick','animationend','pointerdown','pointermove','pointerup','pointerout'])
  document.addEventListener(type,ev=>dispatch(live(),[type],ev,ctx));
document.addEventListener('click',ev=>dispatch(live(),['click','press'],ev,ctx));
document.addEventListener('keydown',ev=>keyDown(live(),ev,ctx));
document.addEventListener('toggle',ev=>dispatch(live(),['toggle'],ev,ctx),true);

/* An edited or externally set hash is honoured, so the URL is the source of
   truth rather than a write-only echo of it. `replaceState` does not fire
   hashchange, so `syncHash` cannot feed this back into a loop.

   Reloads only when the query load() would send moved: the tab is drawn from
   state already in hand, and refetching for it would spend a request to render
   the same payload. The back and forward buttons arrive here too. */
window.onhashchange=()=>{
  const was=stateQuery();
  applyHash();
  if(stateQuery()!==was) load(); else draw();
};

applyHash();
load();
checkUpdate();
checkPrevious();

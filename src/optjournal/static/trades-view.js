/* The Trades tab: one row per position, the card a row opens with its replay and
   its events' legs, and the journal layer on that card, the one thing on this page
   no statement records. Also the Journal tab's review of what the write-ups say. */

import {columns, esc, etDay, infoTip, openedDay, pct, plural, shortDay, signedPct} from './format.js';
import {estMark, legRow, provisionalBanner} from './components.js';
import {R, REPLAY_ACTIONS, REPLAY_FIELDS, bindReplayControls, replayPanel, toggleReplay}
  from './replay-view.js';
import {$, S, api, once, pending, signedCash, signedMo} from './state.js';

/* The Trades tab's own state. */
export const T={
  /* Which positions the list shows ('all', 'open' or 'closed'), the symbol
     search, and the rows opened into their cards, by anchor. None is in the hash,
     for the watchlist filters' reason, but a replay named in the hash opens its
     row, so a link to a replay still lands on it. */
  tshow:'all',tsearch:'',topen:new Set(),
  /* Which decision's journal editor is open, by anchor. NOT in the hash: an open
     form is not a view of the data, it is an unfinished act. A reload restoring it
     would restore an EMPTY form -- the typing is not in the URL and could not be --
     which looks like the writing was lost. A link to "that trade" is `replay`,
     which is in the hash and shows what happened. */
  jrnl:null,
  /* The editor's unsaved text, by anchor and then field, written as the reader
     types. Here rather than only in the form, so switching tabs or opening another
     card's editor keeps it and reopening shows it. A save clears what it sent, and
     closing the card and agreeing to discard it clears all of it. */
  jdraft:{},
  /* What each draft was typed over, by anchor (`draftFrom`): the row its card
     showed as it began, and the card. A statement or a link can give a card
     another row, or fold it into another card, while a draft waits, and the draft
     goes with its row (`placeDrafts`). */
  jfrom:{},
  /* Drafts no card can take, each with what it was typed over: listed with their
     text until the reader discards them, so text typed is neither lost nor saved
     over another write-up. */
  jstray:[],
  /* Which card's roll-link picker is open, by anchor. Not in the hash for the
     `jrnl` reason. */
  lnk:null,
  /* Entries a write answered, by anchor (null for one it deleted), and the
     payload they were written over: drawn at once, and dropped by the next load,
     whose payload holds them. */
  written:{over:null,entries:{}}};

/* ------------------------------------------------ trades / strategy */
/* An open position the newest statement holds no mark for: opened since it, as a
   rule. Said rather than summed to €0.00, which would read as break-even. */
const NO_PRICE='no price yet';
const NO_PRICE_WHY='The newest statement has no price for a contract this position '
  +'holds, usually because it opened after that statement. The next one prices it.';
const RETURN_WHY='The P&L as a share of the net credit the position took in (or the '
  +'net debit it paid), after commission: the opening plus what each roll netted. On '
  +'a closed position, what it realised. On an open one, so far: what its rolls and '
  +'closes realised plus the newest statement\'s mark on what it still holds. Blank '
  +'where the opening is not on record, the rolls left no credit, an open position '
  +'has no mark yet, or it has traded since the statement that marked it: the next '
  +'statement fills it in.';
/* One roll's or close's own return, which the row's does not add up from. */
const STEP_WHY='What this step booked, as a share of what the contracts it closed '
  +'were sold (or bought) for, after the commission of opening them. The row\'s '
  +'Return is the whole position\'s, over its net credit, so the steps do not add up '
  +'to it; a position opened and closed once shows one figure on both.';
/* An open position's return, which moves until it closes. */
const SO_FAR_WHY=day=>`So far, not final: realised plus the mark on what is still held, `
  +`as the statement of ${shortDay(day)} priced it. It moves until the position closes.`;
/* The Trades list's three views, [T.tshow, label]. */
const TSHOW=[['all','All'],['open','Open'],['closed','Closed']];
function tradeDates(lc){
  const from=openedDay(lc.opened_at);
  if(lc.status==='open') return lc.opened_at?'since '+from:from;
  const to=shortDay(lc.closed_at);
  return from===to?from:`${from} to ${to}`;
}
/* The calendar days the server counts, so a day trade is "same day". */
function heldFor(lc){
  const days=lc.holding_days;
  return days==null?'':days===0?'same day':plural(days,'day');
}

/* How many times a position was rolled, beside its name, so a rolled position is
   told from a plain one without opening its card. Nothing on a position never
   rolled, which is most of them. The sentence is the tooltip and the accessible
   name; the figure alone is what the row shows. */
const ROLL_ICON='M20 12a8 8 0 1 1-2.34-5.66L20 8.7 M20 4v4.7h-4.7';
function rollMark(lc){
  const n=lc.rolls;
  if(!n) return '';
  const why=`Rolled ${n===1?'once':n===2?'twice':n+' times'}${
    lc.status==='open'?' so far':''}`;
  return ` <span class="rolls" role="img" aria-label="${why}" title="${why}"
    ><svg class="rollico" viewBox="0 0 24 24" aria-hidden="true"><path d="${
    ROLL_ICON}"/></svg>${n}</span>`;
}

export function trades(){
  /* One row per position, a campaign (campaigns.py): an opening trade and every
     roll of it, or a spread's legs placed together. So a short put opened in July
     and bought back in August is one row with two events. Realised P&L is what
     IBKR booked on the position's fills, the Dashboard's and the Calendar's rule,
     so an open row already carries a partial close and a roll's closed leg.

     A row opens into the position's card, the Watchlist's drawer shape, since
     every card drawn at once is too long to scan. Open positions lead, newest
     first, then closed ones by their close, and the search narrows by symbol. */
  const lcs=S.state.lifecycles;
  if(!lcs.length) return `${strayDrafts()}${orphanNotes()}${orphanLinks()}<div class="card"><div class="empty">No positions in ${
    esc(S.state.trade_type_label)}</div></div>`;
  const q=T.tsearch.trim().toUpperCase();
  const match=lc=>String(lc.underlying||'').toUpperCase().includes(q);
  const found=lcs.filter(match);
  const inView=(lc,k)=>k==='all'||lc.status===k;
  const since=lc=>String((lc.status==='open'?lc.opened_at:lc.closed_at)||'');
  /* The open replay's card is drawn whatever the view and the search hide, so the
     tab shows the chart the URL names. */
  const rows=lcs.filter(lc=>match(lc)&&inView(lc,T.tshow)||lc.anchor===R.replay).sort((lc,olc)=>
    (olc.status==='open')-(lc.status==='open')||since(olc).localeCompare(since(lc)));
  const head=`<tr><th>Position</th><th>Strategy</th><th>Status</th>
      <th>Dates</th><th class="n">Held</th>
      <th class="n" title="${esc('What IBKR booked on the position\'s fills, net of '
        +'commission. On an open position, what is booked so far.')}">Realised</th>
      <th class="n" title="${esc(RETURN_WHY)}">Return</th>
      <th class="n" title="${esc('The contracts still held, as the newest statement '
        +'marked them.')}">Unrealised</th>
    </tr>`, cols=columns(head);
  const row=lc=>{
    const open=T.topen.has(lc.anchor), openLc=lc.status==='open', uz=lc.unrealized;
    const real=signedMo(lc.realized_pnl), un=signedMo(uz), ret=signedPct(lc.return_pct,0);
    return `<tr class="lrow${open?' open':''}" data-topen="${esc(lc.anchor)}" tabindex="0"
        aria-expanded="${open}">
      <td><span class="caret${open?' open':''}">▸</span> <b data-symbol>${esc(lc.underlying||'?')}</b>${
        rollMark(lc)}</td>
      <td class="dim">${esc(lc.label)}</td>
      <td>${openLc?'<span class="pill">OPEN</span>':'<span class="pill dim2">CLOSED</span>'}</td>
      <td>${esc(tradeDates(lc))}</td>
      <td class="n">${esc(heldFor(lc))}</td>
      <td class="n">${estMark(lc.pnl_estimated)}<span class="${real.cls}">${real.text}</span></td>
      <td class="n">${lc.return_pct==null?'':`${estMark(lc.pnl_estimated)}${openLc
        ?`<span class="sofar" title="${esc(SO_FAR_WHY(lc.marked_on))}">${ret.text}</span>`
        :`<span class="${ret.cls}">${ret.text}</span>`}`}</td>
      <td class="n ${un.cls}"${openLc&&!uz?` title="${esc(NO_PRICE_WHY)}"`:''}>${
        !openLc?'':uz?un.text:`— <span class="dim2">${NO_PRICE}</span>`}</td>
    </tr>${open?`<tr class="ldrawer"><td colspan="${cols}">${tradeCard(lc)}</td></tr>`:''}`;
  };
  const none=`<tr><td colspan="${cols}" class="empty">No ${T.tshow==='all'?'':T.tshow+' '
    }position${q?` matches “${esc(q)}”`:''}. <button class="btn sm" data-tclear
    >Show all</button></td></tr>`;
  return strayDrafts()+orphanNotes()+orphanLinks()+`<div class="card">
    <div class="crow"><div class="seg" role="group" aria-label="Which positions">${
      TSHOW.map(([k,label])=>`<button data-tshow="${k}"
        aria-pressed="${T.tshow===k}">${label} <b>${
        found.filter(lc=>inView(lc,k)).length}</b></button>`).join('')}</div>
      <input id="tsearch" class="tin" value="${esc(T.tsearch)}"
        maxlength="${S.state.watch_rules.symbol_length}"
        autocomplete="off" spellcheck="false" data-bound placeholder="Symbol"
        aria-label="Find a symbol"></div>
    <table class="tlist tscroll"><thead>${head}</thead><tbody>${rows.map(row).join('')||none}</tbody></table>
  </div>`;
}

/* The card a row opens: the replay, each EVENT (the strategy-grouped orders from
   strategies.py) with its legs, so the order-level truth is intact, and the
   write-up. The row above it carries the figures and the dates. */
function tradeCard(lc){
  const evs=lc.events;
  const rp=S.state.replays[lc.anchor];
  const shown=R.replay===lc.anchor;
  const un=signedMo(lc.unrealized), real=signedMo(lc.realized_pnl);
  const score=lc.status==='open'?['Unrealised',`<b class="${un.cls}">${un.text}</b>`]
    :['Realised',`${estMark(lc.pnl_estimated)}<b class="${real.cls}">${real.text}</b>`];
  return `<div class="tbar"><button class="btn jbtn" data-replay="${esc(lc.anchor)}"
      aria-expanded="${shown}">${shown?'hide replay':'replay'}</button></div>
    ${shown?replayPanel(rp,score[0],score[1]):''}
    ${evs.map(g=>{
      const glegs=g.orders.flatMap(o=>o.legs);
      /* Inside its own card, an event whose shape merely repeats the
         card's is noise: a "Short put" lifecycle does not need its events
         captioned "Short put" and "Short put close" -- those are "Opened"
         and "Closed" here, by what the server says the event did. An event
         that carries NEW information (a Roll, a different shape added to a
         campaign) keeps its full name. Pure presentation: g.label itself is
         unchanged everywhere else the payload is read (the calendar
         drill-down has no card context, so it needs the full name). */
      const evl=g.shape!==lc.label||g.kind==='roll'?g.label
        :g.kind==='open'?'Opened':'Closed';
      /* The order ids are IBKR's handle, not the reader's, so they ride in the
         tooltip for matching against a statement rather than in the line. */
      const ids=g.order_ids, gpnl=signedMo(g.realized_pnl), gret=signedPct(g.return_pct,0);
      return `<div class="grp">
      <div class="gh"><span class="gl mono" title="${esc(ids.length?`order${ids.length>1?'s':''} ${
        ids.join(', ')}`:'no order id')}">${esc(shortDay(g.first_fill_at))} — ${esc(evl)}</span>
        ${g.realized_pnl?`<span class="gfig">${g.return_pct==null?'':`<span class="pill fig gret ${
          gret.cls}" title="${esc(STEP_WHY)}">${estMark(g.pnl_estimated)}${gret.text}</span>`}${
          estMark(g.pnl_estimated)}<span
          class="fig ${gpnl.cls}">${gpnl.text}</span></span>`:''}</div>
      ${glegs.map(l=>legRow(l)).join('')}
    </div>`;}).join('')}
    ${journalRow(lc)}`;
}

/* ------------------------------------------------ the journal layer */
/* The one thing on this page that is not derived from a statement.
 *
 * Everything else here can be rebuilt by re-ingesting `raw/`; a plan cannot, so
 * the editor is deliberately hard to lose text in. It opens on click and stays
 * open until the reader closes it, a redraw keeps its unsaved text (`jdraft`;
 * see `jrnl` in T on why it is not in the hash), and Save reports what the
 * server stored rather than assuming.
 */
const J=()=>S.state.journal;
/* The write out for a card's row (`pending`): its Save and its taps, one at a time. */
const JWRITE=a=>'journal:'+a;
/* The write out for the hand links: one at a time, from whichever card or list. */
const LINKS='links';
const undoLink=pair=>`<button class="lunlink" data-lunlink="${esc(pair.join('|'))}"
      aria-label="undo this link"${pending.has(LINKS)?' disabled':''}>×</button>`;
const JENTRY=a=>{
  const w=T.written;
  if(w.over===S.state&&a in w.entries) return w.entries[a];
  return J().entries[a]||null;
};

/* Writing no card shows. Where a later statement regroups the fills a note was
   filed under, or two written cards become one, a note shows on no card. The
   server lists those (`cards.shown`) so they stay readable, with the underlying
   and open date they were written against. */
function orphanNotes(){
  const rows=J().orphans;
  if(!rows.length) return '';
  return `<div class="card">
    <div class="crow"><div><h2>Notes no position claims${infoTip(
      `Written against a decision whose grouping has since changed, so it no
       longer names a card below. Nothing was deleted.`)}</h2>
      <div class="sub">${plural(rows.length,'entry','entries')}, kept as written.</div></div></div>
    ${rows.map(je=>`<div class="note"><b>${esc(je.underlying||'?')}</b>
      <span class="dim2 mono">opened ${esc(openedDay(je.opened_on))}
        · ${je.fill!=null?'fill '+esc(je.fill):'order '+esc(je.order)}</span>
      ${J().fields.filter(jf=>je[jf.name]!=null&&String(je[jf.name])!=='').map(jf=>
        `<div><span class="dim">${esc(jf.label)}:</span> ${esc(je[jf.name])}</div>`
      ).join('')}</div>`).join('')}
  </div>`;
}

/* Hand links no card holds: one whose fills no one position holds now joins
   nothing and shows on no card, so it is listed here with the pill's own undo. */
function orphanLinks(){
  const rows=J().orphan_links;
  if(!rows.length) return '';
  return `<div class="card">
    <div class="crow"><div><h2>Links no position holds${infoTip(
      `Joined by hand between fills no one position below holds now, so the link
       joins nothing. Undoing it removes the link and nothing else.`)}</h2>
      <div class="sub">${plural(rows.length,'link')}, kept as made.</div></div></div>
    ${rows.map(ol=>`<div class="note"><span class="dim2 mono">${ol.fills.map((fill,i)=>
        fill!=null?'fill '+esc(fill):'order '+esc(ol.pair[i])).join(' · ')}</span>
      ${undoLink(ol.pair)}</div>`).join('')}
  </div>`;
}

/* A field as the editor shows it: the reader's unsaved text, else what is stored. */
function jvalue(a,name){
  const d=(T.jdraft[a]||{})[name], je=JENTRY(a);
  return d!=null?d:(je&&je[name]!=null?String(je[name]):'');
}
/* Whether the editor holds text the server does not. */
function jdirty(a){
  const je=JENTRY(a);
  return J().fields.some(jf=>jvalue(a,jf.name)!==(je&&je[jf.name]!=null?String(je[jf.name]):''));
}
/* Leaving the page (a reload, the page's own after a restart, closing the tab) asks
   the browser to confirm while any write-up holds text the server does not, because
   nothing else keeps it. Listened for only then, as a page that always listens is
   kept out of some browsers' back-forward cache. Run after every change to a draft. */
const askToLeave=ev=>ev.preventDefault();
function guardDrafts(){
  if(T.jstray.length||Object.keys(T.jdraft).some(jdirty)) addEventListener('beforeunload',askToLeave);
  else removeEventListener('beforeunload',askToLeave);
}

/* The row a card shows, by its key, or null for none. */
const showing=a=>{const je=JENTRY(a); return je?je.key:null;};
const sameRow=(key,other)=>JSON.stringify(key)===JSON.stringify(other);
/* What a draft is typed over as it begins, or begins again once nothing in it
   differs from what is stored: the row its card shows, and the card as the list
   names it and the trade type it is listed under, for a draft no card takes
   (`strayDrafts`). */
function draftFrom(a){
  const lc=S.state.lifecycles.find(l=>l.anchor===a)||{};
  return {key:showing(a),underlying:lc.underlying,label:lc.label,opened_at:lc.opened_at,
    type:S.state.trade_type,type_label:S.state.trade_type_label};
}
/* Each draft on the card that shows the row it was typed over, as the payload in
   hand has the cards: a statement or a link since it began can give its card
   another row, or fold the card into another. A draft whose row no card shows, or
   whose card shows another row now, is a stray, listed with its text and saved
   nowhere: Save would write it over another write-up. A stray holding no value, one
   that only emptied fields, is dropped: the list could show nothing of it. A draft
   whose card has a write out stays: if it is typed over the row that write was sent over, it
   is typed over the row the write makes (`wrote`), and a reload landing first
   shows that row. */
function placeDrafts(){
  if(!Object.keys(T.jdraft).length&&!T.jstray.length) return;
  for(const [a,draft] of Object.entries(T.jdraft)){
    const from=T.jfrom[a];
    if(pending.has(JWRITE(a))||sameRow(showing(a),from.key)) continue;
    delete T.jdraft[a]; delete T.jfrom[a];
    const to=from.key&&Object.keys(J().entries).find(b=>sameRow(showing(b),from.key));
    if(to&&!(to in T.jdraft)){
      T.jdraft[to]=draft; T.jfrom[to]=from;
      T.topen.add(to);
      if(T.jrnl===a) T.jrnl=to;
    }else if(J().fields.some(jf=>draft[jf.name])) T.jstray.push({...from,anchor:a,draft});
  }
  /* A stray typed over no row is back in its card's editor once the card shows no
     row again, while that editor is open and holds no draft of its own: Save there
     writes over nothing, as it would have when the text was typed. One typed over a
     row stays listed, since the row its key names may have been written since. */
  T.jstray=T.jstray.filter(({anchor,draft,...from})=>{
    if(from.key||T.jrnl!==anchor||anchor in T.jdraft||showing(anchor)!==null) return true;
    T.jdraft[anchor]=draft; T.jfrom[anchor]=from;
    return false;
  });
  guardDrafts();
}

/* Write-ups typed and not saved that no card in the list takes: the strays
   (`placeDrafts`), and a draft whose card the list leaves out, as a statement since
   it began or the trade type can. Each with its text, to copy, until discarded. A
   draft the trade type leaves out names the type it was typed under, which shows
   its card again with the draft in its editor. */
function strayDrafts(){
  const listed=new Set(S.state.lifecycles.map(lc=>lc.anchor));
  const typedUnder=from=>from.type===S.state.trade_type?'':`
      <div class="cap">Typed under ${esc(from.type_label)}: choose it again to bring back its
        card, with this text in its editor.</div>`;
  const rows=[...T.jstray.map((st,i)=>[st,st.draft,'',`data-jstray="${i}"`]),
    ...Object.keys(T.jdraft).filter(a=>!listed.has(a)&&jdirty(a))
      .map(a=>[T.jfrom[a],T.jdraft[a],typedUnder(T.jfrom[a]),`data-jdrop="${esc(a)}"`])];
  if(!rows.length) return '';
  return `<div class="card">
    <div class="crow"><div><h2>Write-ups not saved${infoTip(
      `Typed on a position whose write-up has changed since, where saving it would
       write over another write-up, or on one the list below leaves out. It is kept
       here, saved nowhere, until you save it on a card yourself or discard it.`)}</h2>
      <div class="sub">${plural(rows.length,'draft')}, kept as typed. To keep a draft, copy
        its text into a card's write-up and save it there.</div></div></div>
    ${rows.map(([from,draft,back,drop])=>`<div class="note"><b>${esc(from.underlying||'?')}</b>
      <span class="dim2 mono">${esc(from.label)} · opened ${esc(openedDay(from.opened_at))}</span>
      ${J().fields.filter(jf=>draft[jf.name]).map(jf=>
        `<div><span class="dim">${esc(jf.label)}:</span> ${esc(draft[jf.name])}</div>`
      ).join('')}${back}
      <button class="btn sm" ${drop}>Discard</button></div>`).join('')}
  </div>`;
}

/* The badge on a card, and the button that opens the editor. */
function journalRow(lc){
  const a=lc.anchor;
  const je=JENTRY(a), shownj=T.jrnl===a;
  /* A closed card asks the one question the review counts, a tap to answer, and
     its badge counts what was written besides, as the review does. */
  const closed=lc.status==='closed', noted=je?(closed?je.written:je.filled):0;
  const badge=closed?`${triggerTaps(a,je)}${noted?`<span class="pill ok">written up <b>${
      noted}</b></span>`:''}`
    :noted?`<span class="pill ok">written up <b>${noted}</b></span>`
    :`<span class="pill dim2">not written up</span>`;
  const joins=lc.links.map(pair=>`<span class="pill">joined by hand
    ${undoLink(pair)}</span>`).join('');
  const others=rollCandidates(lc), shownl=T.lnk===a;
  return `<div class="jrow">
    <div class="jsum">${badge}${joins}${je&&je.updated_ts!=null?`<span class="dim2"
      >last written ${esc(shortDay(etDay(je.updated_ts)))}</span>`:''}</div>
    <div class="jbtns">${others.length?`<button class="btn jbtn" data-lopen="${esc(a)}">${
      shownl?'cancel':'link a roll'}</button>`:''}
    <button class="btn jbtn" data-jopen="${esc(a)}">${
      shownj?'close':(noted?'edit the write-up':'write this up')}</button></div>
  </div>${shownl?linkForm(lc,others):''}${shownj?journalForm(lc):''}`;
}

/* The exit triggers as one row of chips, the chosen one pressed. A tap saves it,
   tapping it again clears it, and the full form shows the same field. */
function triggerTaps(a,je){
  const now=je&&je.exit_trigger, out=pending.has(JWRITE(a));
  return `<span class="jtap"><span class="dim">Why it came off:</span>
    <span class="seg" role="group" aria-label="Why it came off">${J().triggers.map(trg=>
      `<button data-jtrig="${esc(trg.key)}" data-anchor="${esc(a)}"
        aria-pressed="${now===trg.key}"${out?' disabled':''}
        title="${esc(trg.label)}">${esc(trg.tap)}</button>`).join('')}
    </span></span>`;
}

/* The other cards this one could continue, as the server decides them by the
   rules it refuses a link by, so the form offers no link it would refuse. */
function rollCandidates(lc){
  const may=new Set(lc.link_candidates);
  return S.state.lifecycles.filter(olc=>may.has(olc.anchor));
}

/* For a roll the 90-second window could not see: closed one day, reopened the
   next. The window stays the default because it is right almost always, and
   this is how a reader says the rest. */
function linkForm(lc,others){
  const out=pending.has(LINKS);
  return `<div class="lform">
    <span class="dim">This position continues</span>
    <select id="lk-pick" data-subject="${esc(lc.anchor)}">${others.map(olc=>
      `<option value="${esc(olc.anchor)}">${esc(olc.label)} · opened ${
        esc(openedDay(olc.opened_at))} · ${esc(olc.status)}</option>`).join('')}
    </select>
    <button class="jsave" data-lsave="${esc(lc.anchor)}"${
      out?' disabled':''}>Link</button>
  </div>`;
}

/* An id such as `#j-lessons` is the same whichever card's editor is open, so
   each field is bound (`data-bound`): it renders from `T.jdraft` by anchor, and a
   redraw never carries one card's text into another's. `data-subject` is the
   anchor, so `restoreInputs` also refuses a restore across cards, as it does
   across `#wearn`'s symbols. */
function jfield(jf,anchor){
  const v=jvalue(anchor,jf.name);
  const id='j-'+jf.name;
  const subj=` data-subject="${esc(anchor)}" data-bound data-jdraft="${esc(jf.name)}"`;
  const hint=jf.hint?`<span class="cap jh">${esc(jf.hint)}</span>`:'';
  /* A select, not radios: every field is one element with the id `j-<name>`,
     which `preserve` and Save both read it by, and radios sharing a `name` have
     no one id. */
  const options=jf.kind==='choice'?J().adherence:J().triggers;
  if(jf.kind!=='text')
    return `<label class="jf"><span class="jl">${esc(jf.label)}</span>
      <select class="field" id="${esc(id)}"${subj}><option value=""${v?'':' selected'}>—</option>
      ${options.map(trg=>`<option value="${esc(trg.key)}"${
        v===trg.key?' selected':''}>${esc(trg.label)}</option>`).join('')}</select>
      ${hint}</label>`;
  return `<label class="jf"><span class="jl">${esc(jf.label)}</span>
    <textarea class="field" id="${esc(id)}" rows="2"${subj}>${esc(v)}</textarea>
    ${hint}</label>`;
}

/* Two sections, because the two halves are written weeks apart and a form that
   mixes them asks a reader at entry to answer questions only the close can. Both
   are always shown -- hiding the review until a lifecycle closes would hide the
   plan's own review from anyone reading an old trade -- but the captions say
   which moment each belongs to. */
function journalForm(lc){
  const entered=J().fields.filter(jf=>jf.at==='entry');
  const closed=J().fields.filter(jf=>jf.at==='close');
  const out=pending.has(JWRITE(lc.anchor));
  return `<div class="jform">
    <div class="jsec"><h3>At entry</h3>
      <div class="cap jsub">Written before the outcome is known, which is what makes it
        worth reading afterwards.</div>
      ${entered.map(jf=>jfield(jf,lc.anchor)).join('')}</div>
    <div class="jsec"><h3>At the close</h3>
      <div class="cap jsub">The review. Whether the plan was followed is a different
        question from whether the trade won.</div>
      ${closed.map(jf=>jfield(jf,lc.anchor)).join('')}</div>
  </div>
  <div class="jact">
    <button class="jsave" data-jsave="${esc(lc.anchor)}"${
      out?' disabled':''}>Save</button>
    <span class="dim2">Only what you changed is written. Emptying every field
      deletes the entry.</span>
  </div>`;
}

function postLink(body,ctx){
  return once(LINKS,ctx.draw,async()=>{
    const lkres=await api('/api/links',{method:'POST',body});
    if(!lkres.ok){ctx.note(lkres.message,'bad');return;}
    T.lnk=null;
    if(body.unlink&&!lkres.removed) ctx.note('That link was already gone.','warn');
    else ctx.note(body.unlink?'Link removed.':'Linked. The two cards are now one position.','ok');
    await ctx.load();
    /* The card a link made takes either card's anchor, and an unlink gives one back,
       so the cards filed under the link's two ends are opened again rather than
       folding shut under the reader. */
    S.state.lifecycles.forEach(lc=>{
      if(body.pair.includes(lc.filed)) T.topen.add(lc.anchor);});
  });
}


/* One write to /api/journal, its refusal said once. Save posts every field and a
   tap posts one, both safe because the server merges on key presence: a field
   left out is left alone, and an empty one is cleared, which is what a reader
   deleting a sentence intends. `shows` is the row this card shows, by the key it
   was sent with: the server edits that row in place, and refuses the write where
   it is no longer this card's, which a statement since this page loaded can do. `kept`
   says what a failure leaves on screen. Answers the server's reply, with the row it
   was sent over (`shows`), when the write landed, else null. */
async function postJournal(anchor,values,kept,ctx){
  const je=JENTRY(anchor);
  const body={anchor,shows:je?je.key:null,...values};
  const jnres=await api('/api/journal',{method:'POST',body});
  if(!jnres.ok){
    /* The server's sentence is whole: a refused write-up says itself that
       nothing was saved. */
    ctx.note(`${jnres.message}${kept?' '+kept:''}`,'bad');
    return null;
  }
  return {...jnres,shows:body.shows};
}
/* An entry a write answered, drawn at once over the payload it was written over, so
   the chips and an open form agree with what was stored before the reload lands: a
   Save or a tap in between would otherwise act on the old entry. A draft on the card
   typed over the row the write was sent over is now typed over the row it made.
   Answers whether the card's draft, if it holds one, is typed over the row it made,
   and so is the write's to settle: one a reload moved onto the card while the write
   was out is typed over another row, and keeps all it holds. */
function wrote(anchor,entry,shows){
  if(T.written.over!==S.state) T.written={over:S.state,entries:{}};
  T.written.entries[anchor]=entry;
  if(!(anchor in T.jdraft)) return true;
  const from=T.jfrom[anchor], made=entry?entry.key:null;
  if(sameRow(from.key,shows)) T.jfrom[anchor]={...from,key:made};
  return sameRow(T.jfrom[anchor].key,made);
}

/* ------------------------------------------------ journal review */
/* What the write-ups say, counted. The trigger list is fixed and adherence has
   three answers so this table can exist. Win rate and P&L sit beside each group
   because the question is not only "did I follow the plan" but "did following it
   pay". */
export function review(){
  const rv=J().review;
  if(!rv.closed) return `<div class="card"><div class="empty">Nothing has
    closed yet, so there is no outcome to set a plan against.</div></div>`;
  const row=(name,ty)=>{const pnl=signedCash(ty.pnl);
    return `<tr><td>${esc(name)}</td><td class="n">${ty.count}</td>
    <td class="n">${pct(ty.win_rate,0)}</td><td class="n ${pnl.cls}">${pnl.text}</td></tr>`;};
  const head=first=>`<thead><tr><th>${first}</th><th class="n">positions</th>
    <th class="n">win rate per position</th><th class="n">realised</th></tr></thead>`;
  const ans=said=>J().adherence.map(ad=>`${esc(ad.label)} <b>${said[ad.key]}</b>`).join(' · ');
  const coverage=`<div class="card">
    <div class="crow"><div><h2>Journal review${infoTip(
      `Closed positions only: a review is written at the close, and an open
       position has no outcome yet. Follows the trade-type scope, like the Trades
       tab whose cards these are.`)}</h2>
      <div class="sub">Over ${plural(rv.closed,'closed position')}.${provisionalBanner(rv.same_session)}</div></div>
      <div class="pills"><span class="pill">written up <b>${rv.written}</b></span>
        <span class="pill">with a plan <b>${rv.planned}</b></span>
        <span class="pill">reviewed <b>${rv.reviewed}</b></span></div></div>
    ${rv.reviewed?'':`<div class="empty">Nothing reviewed yet. Open a closed
      position on the Trades tab and tap why it came off, or write it up.</div>`}
  </div>`;
  /* First, because a tap on a closed card answers it: how often each reason took
     a position off, with the ones not answered yet, so the rows add up. */
  const triggers=rv.triggers.length?`<div class="card">
    <div class="crow"><div><h2>Why they came off</h2>
      <div class="sub">The exit trigger each closed position was given.</div></div></div>
    <table class="tscroll">${head('trigger')}<tbody>
      ${rv.triggers.map(tt=>row(tt.label,tt)).join('')}
      ${rv.untriggered.count?row('Not answered yet',rv.untriggered):''}</tbody></table>
  </div>`:'';
  /* Only once a plan was answered: before that it is one row of every position
     under "Not reviewed", which says nothing. */
  const plan=rv.plan.held.count+rv.plan.broken.count?`<div class="card">
    <div class="crow"><div><h2>Did the plan hold${infoTip(
      `Held: neither half answered ${esc(rv.breaks)}, and at least one answered ${
        esc(rv.holds)}. Broken:
       either half answered ${esc(rv.breaks)}. A position with no answer is not reviewed, which is
       not the same as held.`)}</h2>
      <div class="sub mono">${Object.entries(rv.adherence).map(([half,said])=>
        `${esc(half)} ${ans(said)}`).join(' &nbsp; ')}</div></div></div>
    <table class="tscroll">${head('plan')}<tbody>
      ${row('Plan held',rv.plan.held)}${row('Plan broken',rv.plan.broken)}
      ${row('Not reviewed',rv.plan.unreviewed)}</tbody></table>
  </div>`:'';
  return coverage+triggers+plan;
}

export const tradesView={tab:'trades',label:'Trades',rail:'trades',
  icon:'M4 9h13 M14 6l3 3-3 3 M20 15H7 M10 12l-3 3 3 3',render:trades,
  /* The replay's key, which Holdings opens too: read here once, and on this tab
     its row opened, so a link to a replay, or a replay Holdings opened, lands on
     the card that holds it. */
  url:{
    read(hs){R.replay=hs.get('replay')||null;},
    write(hs){if(R.replay) hs.set('replay',R.replay);},
    /* A card the trade-type filter excludes leaves its key describing nothing. */
    heal(){
      if(R.replay&&!S.state.replays[R.replay]) R.replay=null;
      if(R.replay&&S.tab==='trades') T.topen.add(R.replay);
      placeDrafts();
    },
  },
  bind:bindReplayControls,
  preserve:()=>['tsearch','lk-pick',...J().fields.map(jf=>'j-'+jf.name),...REPLAY_FIELDS],
  actions:{...REPLAY_ACTIONS,
    press:{...REPLAY_ACTIONS.press,
      'data-replay':toggleReplay,
      /* Closing a row closes what it held: its replay, and an editor or link form
         left open inside it, which the next render would drop with the card. */
      'data-topen':(el,ev,ctx)=>{
        const a=el.dataset.topen;
        if(!T.topen.has(a)){T.topen.add(a); ctx.draw(); return;}
        if(jdirty(a)
           &&!confirm('Close this card? Its write-up has text that is not saved.')) return;
        delete T.jdraft[a]; delete T.jfrom[a];
        guardDrafts();
        T.topen.delete(a);
        if(R.replay===a) R.replay=null;
        if(T.jrnl===a) T.jrnl=null;
        if(T.lnk===a) T.lnk=null;
        ctx.draw();
      },
    },
    click:{...REPLAY_ACTIONS.click,
      'data-tshow':(el,ev,ctx)=>{T.tshow=el.dataset.tshow; ctx.draw();},
      'data-tclear':(el,ev,ctx)=>{T.tshow='all'; T.tsearch=''; ctx.draw();},
      'data-lopen':(el,ev,ctx)=>{const a=el.dataset.lopen; T.lnk=T.lnk===a?null:a; ctx.draw();},
      /* A link is named by the pair it is stored as, the two cards' `filed`, to make
         it as to undo it. */
      'data-lsave':(el,ev,ctx)=>postLink({pair:[el.dataset.lsave,$('#lk-pick').value].map(a=>
        S.state.lifecycles.find(lc=>lc.anchor===a).filed)},ctx),
      'data-lunlink':(el,ev,ctx)=>postLink({pair:el.dataset.lunlink.split('|'),unlink:true},ctx),
      'data-jopen':(el,ev,ctx)=>{const a=el.dataset.jopen; T.jrnl=T.jrnl===a?null:a; ctx.draw();},
      /* A draft no card in the list takes, discarded: one the list leaves out, by
         its card, and a stray, by its place in the list. */
      'data-jdrop':(el,ev,ctx)=>{
        if(!confirm('Discard this write-up? Its text is saved nowhere.')) return;
        delete T.jdraft[el.dataset.jdrop]; delete T.jfrom[el.dataset.jdrop];
        guardDrafts(); ctx.draw();
      },
      'data-jstray':(el,ev,ctx)=>{
        if(!confirm('Discard this write-up? Its text is saved nowhere.')) return;
        T.jstray.splice(Number(el.dataset.jstray),1);
        guardDrafts(); ctx.draw();
      },
      'data-jsave':(el,ev,ctx)=>{
        const anchor=el.dataset.jsave;
        /* Every field is one element with an id -- textarea or select -- so this
           reads them all the same way, as they stand when Save is pressed. */
        const values={};
        J().fields.forEach(jf=>{values[jf.name]=$('#j-'+jf.name).value;});
        return once(JWRITE(anchor),ctx.draw,async()=>{
          const jnres=await postJournal(anchor,values,'Your text is still on screen.',ctx);
          if(!jnres) return;
          /* Only the text this save sent is saved: a field typed into while it was
             out keeps its draft, and the editor stays open on it. Closed otherwise,
             because the reader has finished the act. Reopening is one click and the
             badge above it now says what landed. */
          if(wrote(anchor,jnres.entry,jnres.shows)){
            const draft=T.jdraft[anchor]||{};
            for(const name in values) if(draft[name]===values[name]) delete draft[name];
            if(!Object.keys(draft).length){
              delete T.jdraft[anchor]; delete T.jfrom[anchor];
              if(T.jrnl===anchor) T.jrnl=null;
            }
          }
          guardDrafts();
          ctx.note(jnres.entry?'Written up.':'Entry deleted: every field was empty.','ok');
          await ctx.load();
        });
      },
      'data-jtrig':(el,ev,ctx)=>{
        const anchor=el.dataset.anchor, je=JENTRY(anchor);
        const trigger=je&&je.exit_trigger===el.dataset.jtrig?'':el.dataset.jtrig;
        return once(JWRITE(anchor),ctx.draw,async()=>{
          const jnres=await postJournal(anchor,{exit_trigger:trigger},'',ctx);
          if(!jnres) return;
          if(wrote(anchor,jnres.entry,jnres.shows)&&T.jdraft[anchor])
            delete T.jdraft[anchor].exit_trigger;
          guardDrafts();
          ctx.draw();
          await ctx.load();
        });
      },
    },
    input:{...REPLAY_ACTIONS.input,
      '#tsearch':(el,ev,ctx)=>{T.tsearch=el.value; ctx.draw();},
      'data-jdraft':el=>{
        const a=el.dataset.subject;
        if(!jdirty(a)) T.jfrom[a]=draftFrom(a);
        (T.jdraft[a]||={})[el.dataset.jdraft]=el.value;
        guardDrafts();
      },
    },
    change:REPLAY_ACTIONS.change,
  }};
export const reviewView={tab:'review',label:'Journal',rail:'analysis',render:review};

/* The Market tab: this week's economic calendar and the two after it. The filter
   and the day it opens on are market.js's; this file draws them and binds them. */

import {esc, plural, rankDot, shortDay} from './format.js';
import {JOBRUN, S, jobDoes, jobFor, pending} from './state.js';
import {chooseMarketDay, eventPasses, facetsAtDefault, seedFacets} from './market.js';

/* The Market tab's own state. */
export const M={
  /* Which day is expanded. NOT in the hash: the strip always has a default
     (`chooseMarketDay`), so there is no state a reload could silently lose, and a
     link to "the calendar" means the week, not one cell of it. */
  marketday:null,
  /* The filter, TWO INDEPENDENT AXES: a Set of countries and a Set of impacts,
     each holding the values currently chosen.

     NULL means "whatever the server calls default". The page cannot name the
     defaults itself (they live in `events.py` and arrive as `default_countries`
     and `default_impacts`), so an axis stays null until the reader changes it,
     and each draw takes the defaults from the payload (`seedFacets`). An empty
     Set is a different state, reached by deselecting or by All: nothing chosen,
     which filters nothing out (`eventPasses`), and it must not spring back to the
     default. Not in the hash, for marketday's reason. */
  mkcountries:null,mkimpacts:null,
  /* Which week the tab shows, as the word its link names it by (`Market.key`):
     '' for this week. IN the hash, unlike marketday: "next week's calendar" is a
     week worth sending. */
  mkweek:''};

/* The week the hash names, which its `heal` keeps to one the payload holds. */
function marketWeek(){
  return S.state.market.find(mk=>mk.key===M.mkweek);
}
/* Market Awareness: this week and the two after it, and what lands on each day.
 *
 * Read-only. A tab load never fetches the calendar: the `market` job does each
 * weekday morning, and so does Refresh, which runs that job, because the feed
 * rate limits (429 with a retry-after) and a reload is not a reason to spend a
 * request against it.
 *
 * Every timestamp arrives ALREADY RENDERED in the payload's zone (`mk.zone`), so
 * this function parses no dates and knows nothing about timezones. Deriving the
 * week here would put a second calendar in a second language; events.market_data owns it.
 */
export function market(){
  const mk=marketWeek();
  const weeks=S.state.market, at=weeks.indexOf(mk);
  const near=n=>esc((weeks[n]||{}).label);

  /* THE FILTER, on two independent axes. Most of a week's events are Low impact,
     so showing everything buries the releases an options book reacts to, and a
     single key-or-all toggle cannot express "USD, every impact", the question a
     USD book asks. Currency and impact are filtered separately.

     The VOCABULARY and the defaults are the server's (`mk.countries`,
     `mk.impacts`, and the default filter whole beside them), so the page holds no
     copy of which currencies exist or which ones matter, both of which would
     drift from the feed. `seedFacets` takes those defaults while an axis is null
     and respects an empty Set; see `M.mkcountries`. */
  const countries=seedFacets(M.mkcountries,mk.default_countries);
  const impacts=seedFacets(M.mkimpacts,mk.default_impacts);
  /* Whether this is still the server's default view, so the reset control can be
     disabled rather than offered as a no-op. Compared by value: same size, same
     members, on both axes. */
  const atDefault=facetsAtDefault(countries,mk.default_countries)
    &&facetsAtDefault(impacts,mk.default_impacts);
  /* One filter for every view, the default one included, so the rows the page
     opens on are the ones `Default (N)` counts. An axis with nothing selected
     filters nothing OUT, rather than emptying the calendar: "no currency chosen"
     reads as a question not yet asked, and a blank panel with every button dark
     looks broken. Same convention as `events.passes`, where an empty filter tuple
     means no filter. */
  const evs=mk.events.filter(mev=>eventPasses(mev,countries,impacts));
  /* Counted from the FILTERED events rather than from a per-filter total the
     server precomputed. There are 2^n filter combinations and the page already
     holds every row, so counting here is both cheaper and the only way the strip
     cannot disagree with the rows a day opens. */
  const shownByDay=new Map();
  evs.forEach(mev=>shownByDay.set(mev.day,(shownByDay.get(mev.day)||0)+1));
  const countOf=d=>shownByDay.get(d.day)||0;

  /* Which day is expanded, chosen from the days that have events UNDER THE
     CURRENT FILTER, so a filter change never leaves an empty day selected, which
     would read as the calendar being broken rather than filtered.

     FORWARD FIRST, then back (`chooseMarketDay`). Today when it qualifies, else
     the next qualifying day, and only then the most recent past one, since a
     calendar is consulted to learn what is COMING. So a week whose events have
     all happened opens on the most recent one. */
  const withEvents=mk.week.filter(d=>countOf(d)>0).map(d=>d.day);
  const sel=chooseMarketDay(withEvents,mk.today,M.marketday);

  const cells=mk.week.map(d=>{
    /* The dot row is a preview, capped at three: a 20-event day would otherwise
       make one cell taller than the rest and break the strip's grid. */
    const mine=evs.filter(mev=>mev.day===d.day);
    const shown=mine.slice(0,3);
    const dots=shown.map(mev=>
      `<div class="mkdot"><span class="impdot ${
        rankDot(mev.grade)}"></span><span class="mkt">${
        esc(mev.title)}</span></div>`).join('');
    const more=mine.length>shown.length?
      `<div class="mkdot dim2"><span class="mkt">+${mine.length-shown.length} more</span></div>`:'';
    const quiet=mine.length?'':`<div class="mkdot dim2"><span class="mkt">—</span></div>`;
    /* A day listed ahead is dashed, and its title and the attribution line below
       say why: a cell has no room for a word at phone width. */
    return `<div class="mkday${d.day===sel?' selected':''}${
      d.today?' mktoday':''}${d.ahead?' mkahead':''}" data-marketday="${d.day}"
      role="button" tabindex="0"${d.ahead?` title="${
      esc(mk.impact_source)} has not published this day yet"`:''}>
      <div class="top"><span class="dim">${esc(d.label)}</span><b>${d.dom}</b></div>
      <div class="mkdots">${dots}${more}${quiet}</div></div>`;
  }).join('');

  const chosen=evs.filter(mev=>mev.day===sel);
  const rows=chosen.map(mev=>{
    /* forecast and previous are null when unpublished, which is NOT zero -- a
       holiday has no forecast and a release forecast of 0 would be a number. */
    const figs=[['fc',mev.forecast],['prev',mev.previous]]
      .filter(([,v])=>v!=null&&v!=='')
      .map(([k,v])=>`${k} <b>${esc(v)}</b>`).join(' · ');
    return `<div class="mkrow">
      <div class="mkrow-h">
        <span class="impdot ${rankDot(mev.grade)}"
          ></span><b>${esc(mev.title)}</b>
        <span class="pill">${esc(mev.country)}</span>
        <span class="dim">${esc(mev.at)}</span>
      </div>${figs?`<div class="dim mkfig">${figs}</div>`:''}</div>`;
  }).join('');

  /* "Nothing on it is released yet" for a day still to come only: today has
     released some of its rows by the afternoon, and a listed day is in the past
     only when the feed stopped serving weeks. */
  const aheadNote=mk.week.some(d=>d.day===sel&&d.ahead)?`<div class="note">Listed ahead by
    ${esc(mk.ahead_source)}, since ${esc(mk.impact_source)} has not published this
    day yet.${sel>mk.today?' Nothing on it is released yet.':''} The grades are
    this journal's, as ${esc(mk.ahead_source)} publishes none, and
    ${esc(mk.impact_source)}'s listing replaces these rows when it arrives.</div>`:'';
  /* How many rows the filter is holding back, so the reader knows the calendar is
     narrowed rather than quiet. */
  const hidden=mk.total_events-evs.length;

  /* One row of chips per axis. Each states its own count, so choosing is not a
     guess -- and each is `aria-pressed`, because a chip that only signals
     selection by colour says nothing to a screen reader. */
  const chips=(facets,axis,picked)=>facets.map(mf=>{
    const on=picked.has(mf.value);
    return `<button class="btn chip" data-mkaxis="${axis}"
      data-mkvalue="${esc(mf.value)}" aria-pressed="${on?'true':'false'}"
      >${esc(mf.value)} <span class="chipn">${mf.events}</span></button>`;
  }).join('');

  const filters=`<div class="mkfilter">
    <div class="mkaxis"><span class="dim mkaxlabel">currency</span>
      <div class="multi">${chips(mk.countries,'country',countries)}</div></div>
    <div class="mkaxis"><span class="dim mkaxlabel">impact</span>
      <div class="multi">${chips(mk.impacts,'impact',impacts)}</div></div>
    <div class="mkaxis"><span class="dim mkaxlabel">show</span>
      <div class="mkbtns">
        <button class="btn sm" data-mkreset="1" ${atDefault?'disabled':''}
          >Default (${mk.default_events})</button>
        <button class="btn sm" data-mkall="1" ${hidden===0?'disabled':''}
          >All ${mk.total_events}</button>
      </div></div></div>`;

  /* Drawn only when no day is chosen, which is when the filter shows no event of
     the week (`chooseMarketDay`). Two empty states, because they need different
     actions: nothing stored needs a FETCH, nothing matching the filter needs a
     WIDER filter, and conflating them makes a working calendar read as broken. */
  const empty=mk.total_events===0
    ? `<div class="empty">No events stored for ${esc(mk.label.toLowerCase())} yet.
        The ${esc(jobDoes('calendar','fetches them'))}, or press <b>Refresh</b>
        above.</div>`
    : `<div class="empty">No events match this filter.
        ${hidden} of ${plural(mk.total_events,'stored event')} hidden by the filter. Widen a row
        above, or press <b>All ${mk.total_events}</b>.</div>`;

  /* Held while the calendar's run is in flight, in its job row's words, and busy
     while a press's run is out. */
  const job=jobFor('calendar'), held=job.why_not, out=pending.has(JOBRUN(job));
  return `<div class="card">
    <div class="crow"><h3>Economic Calendar</h3>
      <div class="pstep">
        <button data-mkweek="${at-1}" ${at<=0?'disabled':''}
          title="${near(at-1)}" aria-label="Previous week">‹</button>
        <span class="plabel">${esc(mk.label)} ·
          ${esc(shortDay(mk.from_day))} to ${esc(shortDay(mk.to_day))}</span>
        <button data-mkweek="${at+1}" ${at>=weeks.length-1?'disabled':''}
          title="${near(at+1)}" aria-label="Next week">›</button>
      </div>
      <button id="mkfetch" class="btn sm${out?' busy':''}"${held?` disabled title="${esc(held)}"`
        :out?' disabled':''}>Refresh</button></div>
    ${filters}
    <div class="mkweek">${cells}</div>
    ${sel?`<div class="crow mt-s6"><h3>${esc(shortDay(sel))}</h3>
      <span class="dim">${plural(chosen.length,'event')}${
        hidden?` · ${hidden} hidden by the filter`:''}</span></div>${aheadNote}${rows}`
      :empty}
    <div class="dim srcnote">${esc(mk.attribution)} · times in ${esc(mk.zone)}</div>
  </div>`;
}


/* The current selection on one filter axis, as a Set the caller owns. REBUILT
   rather than mutated in place, because `M.mkcountries` may still be null (the
   server's default), and mutating the Set `market()` derived from the payload
   would edit a value the state does not own yet. Read back out of the same
   payload through `seedFacets`, so the chips and the rows cannot disagree about
   what was showing. */
const mkFacet=axis=>{
  const mk=marketWeek();
  return new Set(axis==='country'?seedFacets(M.mkcountries,mk.default_countries)
    :seedFacets(M.mkimpacts,mk.default_impacts));
};
/* A new filter drops the chosen day, which may hold nothing under it: a stale
   selection would open an empty panel. */
const mkPut=(axis,next,ctx)=>{
  if(axis==='country') M.mkcountries=next; else M.mkimpacts=next;
  M.marketday=null; ctx.draw();
};

export const marketView={tab:'market',label:'Market',rail:'market',
  icon:'M4 9h16v11H4z M3 9l2-5h14l2 5 M9 20v-6h6v6',render:market,
  url:{
    read(hs){M.mkweek=hs.get('week')||'';},
    write(hs){if(M.mkweek) hs.set('week',M.mkweek);},
    /* `#week=` names only a week the stepper can show. */
    heal(){if(M.mkweek&&!S.state.market.some(mk=>mk.key===M.mkweek)) M.mkweek='';},
  },
  /* Every control but Refresh is a PURE REDRAW: every event is already in the
     payload and both axes are filtered client-side, so narrowing costs no request,
     unlike the cost scope, whose predicate is summed server-side. */
  actions:{
    /* Not a toggle, unlike the calendar: the strip always shows SOME day, so
       clearing the selection would leave the panel empty with no way back. */
    press:{'data-marketday':(el,ev,ctx)=>{M.marketday=el.dataset.marketday; ctx.draw();}},
    click:{
      'data-mkaxis':(el,ev,ctx)=>{const axis=el.dataset.mkaxis, value=el.dataset.mkvalue;
        const next=mkFacet(axis);
        if(next.has(value)) next.delete(value); else next.add(value);
        mkPut(axis,next,ctx);},
      /* Reset goes back to NULL rather than to a copy of the defaults, so the page
         keeps deferring to the server on what "default" means -- a copied Set would
         silently stop tracking a change to `events.DEFAULT_COUNTRIES`. */
      'data-mkreset':(el,ev,ctx)=>{M.mkcountries=null; M.mkimpacts=null; M.marketday=null;
        ctx.draw();},
      /* All is an EMPTY Set on both axes, which filters nothing out -- see
         `eventPasses` in market.js. Not "every value selected": a new country
         arriving in the feed would then be excluded until the reader noticed. */
      'data-mkall':(el,ev,ctx)=>{M.mkcountries=new Set(); M.mkimpacts=new Set();
        M.marketday=null; ctx.draw();},
      /* A week step keeps the filter, which is the reader's question rather than a
         property of either week, and drops the day, which belongs to one week. */
      'data-mkweek':(el,ev,ctx)=>{M.mkweek=S.state.market[Number(el.dataset.mkweek)].key;
        M.marketday=null; ctx.draw();},
      /* Refresh runs the `market` job, which spends no IBKR request, so it asks
         nothing first. */
      '#mkfetch':(el,ev,ctx)=>ctx.runJob(jobFor('calendar')),
    },
  }};

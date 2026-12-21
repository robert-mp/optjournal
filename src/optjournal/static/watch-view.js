/* The Watchlist tab: its view, its actions and its two requests, the quotes and the
   writes. Its state is `W`; the arithmetic is watch.js's.

   `shownPrice` is the one derivation of the price on screen, called by the row,
   the drawer, the sort and the price filter, so no two of them can print a price
   from one session beside a change from another. The gauge geometry is in
   watch.js because a gauge can be arithmetically wrong while every rendered check
   passes: an inverted knob or an arc scaled by the radius renders a well-formed
   picture with no `undefined` in it. Only an executed test sees those, so the
   numbers live where node can run them and this file keeps the markup they
   position. */
import {PRICE_TIERS, alertState, bxDirection, bxStrong, earningsSoon, histBars,
  meterKnob,
  priceTier, ringArc, ringPoint, shownPrice} from './watch.js';
import {ago, dayLabel, esc, etDay, icon, lastClose, num, plural, shortDay, signedNum, signedPct, strike,
  utcStamp}
  from './format.js';
import {$, S, STALE, api, jobDoes, once, pending} from './state.js';

/* Watchlist: a table of watched symbols, six columns or seven once an IV rank has
 * arrived, with the open row's detail in a drawer beneath it.
 *
 * The table holds what is worth scanning; the drawer is where a figure explains
 * itself, with its window, its periods or its count beside it. The 1d and 5d
 * changes, the expected move and the option positions are in the drawer. The
 * positions are the reason this is not a quote screen: a broker app shows a
 * price, and only this journal can say "you are short the 520 put on it".
 *
 * `realised_vol` and `rv_rank` are REALISED, and every label here says so. This
 * journal computes no implied vol for a symbol it does not hold: that is solved
 * from an OPTION's own closes, and a watched name has none (see vol.py). The IV
 * rank is tastytrade's, fetched with the quotes (`watchlist._iv_ranks`, tasty.py).
 * Its cut (`iv.IVR_HIGH`) is the reader's own screening line on implied vol, and
 * no threshold here carries it onto the realised rank, which would be a mislabel
 * in a threshold rather than in a value (`vol.RANK_BANDS_SOURCE`).
 */

/* The Watchlist's own state. */
export const W={
  /* Which watched symbol's drawer is open. IN the hash (`#wsym=`): "DELL on the
     watchlist" is a view worth linking to. Healed against the payload before the
     URL is written, the `replay` discipline, so the address bar never carries a
     symbol the page cannot open -- a removed row is exactly how that happens.
     NULL is no drawer open, which is how the table opens, as IAG's does. */
  wsym:null,
  /* The table's sort, as "column:dir" -- one string, because the two halves are
     never useful apart and two keys would let a column arrive without a
     direction. NOT in the hash: a sort narrows nothing and changes no figure.
     NULL until the reader sorts, and until then the rows keep the server's order
     (`WatchRules.sort`), so the page and the terminal list them alike. */
  wsort:null,
  /* The five filters: the search box's text, the BXTRENDER and IV rank toggles
     (null means off; each partitions its range, so one choice at a time),
     earnings (`out` hides, `in` keeps, the symbols reporting within WEARN_SOON
     days), and the share-price tiers, a string of tier digits because
     any number may be picked. None is in the hash: each narrows a list the payload
     has already delivered in full and changes no figure in it, where `wsym` names
     a view worth linking to. A row whose bucket or band is null is hidden by a
     chosen one, which is the honest reading: an unmeasured symbol is not quietly
     inside the set the reader believes was measured. */
  wsearch:'',wbx:null,wivr:null,wearn:null,wtier:'',
  /* Live quotes, keyed by symbol, and the server clock when they were asked for.
     NOT part of the payload: they come from their own endpoint because each one
     costs an HTTP request. Null until the tab asks. `wqat` is when the last ask
     STARTED; see quotesDue. */
  quotes:null,quotesAt:null,wqat:0,
  /* IV ranks, from the SAME reply as the quotes, and the whole reply rather than
     just its ranks: `{ranks, unranked, ranks_failed, setup}`. The rest is what
     lets a dash say WHICH absence it is -- not fetched, no working credentials,
     tastytrade's none, or failed -- and those have different remedies. Null until a fetch has happened: null
     means "never asked" and an empty `ranks` means "asked, and nothing came
     back", which the empty-state prose distinguishes. */
  ivr:null};

/* What the figures are measured against arrives with them (`WatchRules`, from
   `watchlist.rules_data`): the gates a dash waits on, the band edges and the
   sentences saying where each came from, and the limits a field is typed within.
   A dash has to say what it is WAITING for -- "43" means nothing without "of 120"
   -- and a chip labelled "below -20" beside a bucket cut somewhere else is a
   control that lies about what it does, so none of them is retyped here. The
   bucketing itself is server-side too (`trend.bucket`, `iv.band`), so these
   numbers are LABELS, and the one cut point is spent everywhere it appears: the
   IV rank's sets both chip labels AND the ring's threshold tick. */

/* How near is "reporting soon", for the earnings filter. 28 days rather than a
   month because it is four whole weeks of expiries, which is the unit an options
   seller actually holds; a calendar month would make the filter's reach depend on
   which month it is. It is a filter's threshold and nothing else: no figure on
   this tab is computed from it, and the countdown itself is
   `watchlist.watchlist_data`'s. */
const WEARN_SOON=28;

/* How each bucket and each band is WORDED, once, so the chip a reader presses and
   the sentence naming what is hidden say the same thing. Derived from the cut
   points rather than typed, which is what stops a chip reading "below -20" after
   the band moved.
   The keys are the server's -- `trend.bucket` returns low/mid/high and `iv.band`
   returns upper/lower -- and they carry no valuation vocabulary on purpose:
   "oversold" and "overbought" are claims about what a share is WORTH, and an RSI of
   an EMA difference is a statement about the shape of recent closes. Those two
   words appear on this tab exactly once each, inside `WatchRules.bands`, attributed
   to the convention they come from. A B-Xtrender band's edge is in it
   (`trend.bucket`); the IV rank's cut is in the lower band (`iv.band`). */
const wbxLabel=(wr,key)=>({low:'at or below '+num(wr.bx_low,0),mid:'mid',
  high:'at or above +'+num(wr.bx_high,0)})[key];
const wivrLabel=(wr,key)=>({upper:'above '+num(wr.ivr_high,0),
  lower:'at or below '+num(wr.ivr_high,0)})[key];

/* One symbol's IV rank, and WHY it is absent when it is.
 *
 * Four absences, told apart, because they have different remedies and a single
 * dash would send the reader looking for the wrong one. Not fetched yet is a
 * button press away; no working tastytrade credentials is a trip to Settings, and
 * the server's sentence says which trip; tastytrade's answer that it has none is
 * nothing to fix; a failed request is worth retrying. `/api/quotes` returns them
 * separately for exactly this (`watchlist._iv_ranks`, which keeps a failure apart
 * from an answer because a server having a bad minute would otherwise render as
 * "this symbol has no options", a false statement about the reader's own watchlist).
 *
 * Absent until the tab's first quotes reply, like the company name and for the same
 * reason: a rank costs `WatchRules.ivr_cost`, so `/api/state` never carries one. */
const ivrOf=sym=>(W.ivr&&W.ivr.ranks||{})[sym]||null;
const ivrWhy=sym=>{
  const wr=S.state.watch_rules;
  if(!W.ivr) return `no IV rank yet: it arrives with the quotes, which this tab asks `
    +`for as it opens and every ${QUOTES_EVERY_MIN} minutes. It costs ${wr.ivr_cost}, so only an open `
    +'Watchlist asks';
  if(W.ivr.unranked.includes(sym)) return 'tastytrade has no IV rank for '+sym
    +'. Nothing to fix';
  if(W.ivr.setup) return W.ivr.setup;
  if(W.ivr.ranks_failed.includes(sym)) return 'the IV rank request for '+sym
    +' failed. Press Refresh prices to try again';
  return 'no IV rank for '+sym;
};

/* The meter's box AND its domain, as one object, because the two must not drift:
   the numbers printed at the ends of the scale and the knob's position between
   them are read from the same four fields, so a picture that disagrees with its own
   labels is unrepresentable.
   `lo` and `hi` are B-Xtrender's OWN bounds, not a range measured off the visible
   rows: the arm is an RSI minus 50, so it lives in [-50, +50] by construction
   (`WatchRules.bx_bound`), and
   measured over 756 real closes for four symbols the widest excursion was -37.7 and
   +41.6 (see watch.js for the figures) -- headroom rather than a fit, which is what
   makes the scale stable. Auto-scaling to the rows on screen would make one knob
   position mean a different reading per refresh, and `meterKnob` clamps rather than
   extrapolating so an impossible input reads as "at the limit" instead of as a knob
   off the end of its track.
   The geometry is in viewBox units: 6 units of margin at each end is the knob's own
   radius plus one, so a knob pinned at either bound is fully inside the picture. */
const wmeterBox=wr=>({x:6,w:156,lo:-wr.bx_bound,hi:wr.bx_bound});
/* The ring, likewise in viewBox units. `r` sizes the track, the arc and its
   dasharray, and both ends of the threshold tick, so a resize moves them
   together. 34 centres a 26-radius ring inside a 68-unit box, leaving 8 units for
   the 6-unit stroke and the tick's overhang. */
const WRING={cx:34,cy:34,r:26};

/* An absent figure, with the reason within reach. Never 0, and never a bare dash:
   in a column of measurements a bare dash reads as "nothing to report", where what
   it means here is "not enough history yet" -- a different sentence, and one with a
   remedy attached. Escaped here rather than at each call site, so a symbol
   interpolated into a reason cannot slip through unescaped. */
const wdash=why=>`<span class="dim" title="${esc(why)}">&mdash;</span>`;
/* The direction glyph, one per state name from `bxDirection`. A GLYPH and not a
   fourth colour: app.css's own rule is that hue alone does not survive red-green
   colour blindness, and two shades of green meaning "rising" and "falling" is a
   harder discrimination than green against rose. */
const WDIR={up:'↑',down:'↓',flat:'→'};

/* The row's price: the figure, plus the stale marker and its title when what is
   on screen is a stored close rather than a fetched quote. The derivation is
   `shownPrice`'s (in watch.js, unit-tested); this is its rendering. The marker
   names the SESSION, from `closes_through`, so a stored close is never undated:
   "stored close" alone does not say whether it is yesterday's or a fortnight's,
   and an undated price is what `marketdata.parse_quote` drops. */
function wprice(px,w){
  if(px.price==null) return wdash(`no close stored for ${w.symbol} yet: the `
    +jobDoes('prices','fills it in'));
  return num(px.price,2)+(px.live?'':`<span class="dim wstale" title="stored close from ${
    esc(shortDay(w.closes_through))}; press Refresh prices for a quote">*</span>`);
}

/* The table's order: one column, one direction, nulls last in BOTH of them.
 *
 * NULLS LAST IS THE RULE WORTH STATING. An absent B-Xtrender is not a small one:
 * it means the symbol has not stored enough sessions to have a reading. So a
 * symbol holding nothing must never top an ascending sort, where it would read as
 * the most extreme value in the column. Measured rows first in both directions,
 * unmeasured after them.
 *
 * The tie-break is always the symbol, so equal values -- and the block of nulls,
 * which is every value tied -- come out in a stable readable order rather than in
 * whatever order the payload happened to arrive in.
 *
 * The close column sorts on what is SHOWN, through the same `shownPrice` the cell
 * prints, so the column deciding the order cannot disagree with the figures in
 * it once quotes have arrived.
 *
 * A COPY is sorted. `Array.sort` is in place, and sorting `S.state.watchlist`
 * itself would permanently reorder the payload, whose order is the server's
 * `watchlist.SORT`, which the CLI prints.
 */
/* The sort in force as [column, direction]: the reader's, else the order the rows
   arrive in (`WatchRules.sort`), which is where the table opens. */
const wsortShown=()=>(W.wsort||S.state.watch_rules.sort).split(':');
function watchSort(rows){
  const qs=W.quotes||{};
  const[col,dir]=wsortShown();
  const asc=dir!=='desc';
  const value=w=>col==='close'?shownPrice(w,qs[w.symbol]).price
    :col==='bxtrender'?w.bx_daily
    :col==='ivr'?(ivrOf(w.symbol)||{}).rank
    :col==='earn'?w.earnings_in_days
    :w.symbol;
  return rows.slice().sort((wa,wb)=>{
    const va=value(wa), vb=value(wb);
    if(va==null||vb==null){
      if(va==null&&vb==null) return wa.symbol<wb.symbol?-1:1;
      return va==null?1:-1;
    }
    if(va===vb) return wa.symbol<wb.symbol?-1:1;
    return (va<vb?-1:1)*(asc?1:-1);
  });
}

/* The earnings cell: the countdown IAG prints ("36d"), with the date and whose it
   is in its title. A past date says so rather than counting backwards, and an
   empty cell means no date is known, never none due, so its dash says why. */
/* Whose date it is, in the server's words, for the title and the drawer: the
   reader's, Nasdaq's, tastytrade's where Nasdaq had none, or one estimated from
   past report days where neither had. An estimate says it
   is one: it moves when the company announces. */
const wearnWhose=w=>{
  const wr=S.state.watch_rules;
  if(w.earnings_feed==='history')return wr.earnings_guessed;
  return (w.earnings_feed==='tastytrade'?wr.earnings_listed:wr.earnings_said)[w.earnings_source];
};
/* The day, with the feed's word for when in it on an announced one: when on that
   day the company reports. */
const wearnDay=w=>`${shortDay(w.earnings_date)}${
  w.earnings_source==='confirmed'&&w.earnings_timing?' '+w.earnings_timing:''}`;
/* What an estimated date is printed after, so a guessed one never reads as known. */
const wearnMark=w=>w.earnings_source==='estimated'?S.state.watch_rules.earnings_mark:'';
const wearn=w=>{
  if(!w.earnings_date) return wdash(`no earnings date: a fund has none, and for a `
    +`company the feed has not answered yet`);
  const when=esc(w.earnings_when??shortDay(w.earnings_date));
  return `<span class="${w.earnings_source==='estimated'?'dim':''}" title="${esc(
    `${wearnDay(w)}, ${wearnWhose(w)}`)}">${esc(wearnMark(w))}${when}</span>`;
};

/* The row button's title, and the ONLY place the held marker's meaning is written:
 * you have options open on this name, the one thing a quote screen cannot say.
 *
 * The glyph itself is `aria-hidden`, because a mark is not a word. What a screen
 * reader and a hover both get is this sentence, on the button that already owns a
 * title, rather than a second `title` nested inside the first, which is a tooltip
 * whose winner depends on where the pointer stopped. The count comes from `options`,
 * the same rows the drawer lists contract by contract, so the row and the drawer
 * cannot disagree about whether the name is held. */
const wselwhy=(w,name)=>{
  const what=name||w.symbol;
  if(!w.held) return what;
  const n=w.options.length;
  return `${what}; you hold ${plural(n,'option position')} on it`;
};

/* Whether a company NAME exists to search against yet.
 *
 * The name is not stored: it rides in the `/api/quotes` reply (`Quote.name`, at no
 * extra request), so until the first reply this tab knows only symbols. `watchlist`
 * is the user-input table, and a cached name would need an age story like every
 * other fetched figure here. Until then a search box offering "symbol or company"
 * would match no company, so the placeholder says which, from this one derivation,
 * and the search itself reads the same answer.
 *
 * Asked of the QUOTES rather than of `W.quotesAt`, because a reply can come back
 * with prices and no names for a symbol the source is thin on: what matters is
 * whether there is a name to match. */
function wnamed(){
  return Object.values(W.quotes||{}).some(wq=>!!(wq&&wq.name));
}

/* Whether some watched symbol has an IV rank: the rank column is drawn, and its
   chips offered, only then, since a chip pressed with no rank to match hides every
   row. */
const wranked=()=>S.state.watchlist.some(w=>ivrOf(w.symbol));

/* Which rows the table shows: the filters, then the sort.
 *
 * NARROWING ONLY: every figure is already in the payload, so filtering is a pure
 * function of state with no request. A row with no bucket, band or price is hidden
 * by a filter on that axis, because an unmeasured row does not belong in a set the
 * reader believes was measured.
 *
 * EARNINGS IS THE EXCEPTION: "out" hides the rows reporting within WEARN_SOON days
 * and keeps a row with no date, since an unknown date is not a known-clear one.
 * "in" keeps only the rows reporting within WEARN_SOON days. The date is the one in
 * force (`earnings_date`: the one you recorded, else Nasdaq's, else tastytrade's).
 * Both go through `earningsSoon`, whose `null >= 0` trap is node-tested. */
function watchRows(){
  const ws=S.state.watchlist;
  const qs=W.quotes||{};
  const needle=W.wsearch.trim().toUpperCase();
  const named=wnamed();
  const finds=w=>{
    if(!needle) return true;
    if(String(w.symbol).toUpperCase().includes(needle)) return true;
    const wq=qs[w.symbol];
    return named&&!!wq&&String(wq.name||'').toUpperCase().includes(needle);
  };
  const soon=w=>earningsSoon(w.earnings_in_days,WEARN_SOON);
  return watchSort(ws.filter(w=>finds(w)
    &&(!W.wbx||w.bx_bucket===W.wbx)
    &&(!W.wivr||(ivrOf(w.symbol)||{}).band===W.wivr)
    &&!(W.wearn==='out'&&soon(w))
    &&!(W.wearn==='in'&&!soon(w))
    &&(!W.wtier||W.wtier.includes(priceTier(shownPrice(w,qs[w.symbol]).price)||'-'))));
}

/* Which controls are narrowing the table, worded as the controls word them. Used
   only to explain an empty result, so it names the CONTROL rather than saying "the
   filters", and quotes the search verbatim because a typo is the likeliest cause. */
function wactive(){
  const wr=S.state.watch_rules;
  const on=[];
  const needle=W.wsearch.trim();
  if(needle) on.push(`the search box ("${needle}")`);
  if(W.wbx) on.push(`the BXTRENDER filter (${wbxLabel(wr,W.wbx)})`);
  if(W.wivr) on.push(`the IV rank filter (${wivrLabel(wr,W.wivr)})`);
  if(W.wearn) on.push(`the EARNINGS filter (${W.wearn==='out'
    ?`hide ≤ ${WEARN_SOON}d`:`only ≤ ${WEARN_SOON}d`})`);
  if(W.wtier) on.push(`the SHARE PRICE filter (${W.wtier.split('').map(t=>
    '$'.repeat(Number(t))).join(', ')})`);
  return on;
}

/* The sentence an empty filtered table prints, naming what is hiding everything. */
function wnorows(){
  const total=S.state.watchlist.length;
  const on=wactive();
  return `Nothing matches: ${plural(total,'watched symbol')} hidden by `
    +`${on.join(' and ')||'the filter row'}`;
}

/* Stroked 24-unit glyphs for the filter toggles and the alert bell, drawn from
   `currentColor` like the rail's, so a toggle's state colours its glyph with no
   colour in the markup. */
const W_ICONS={
  down:'M12 4v12 M7 11l5 5 5-5 M5 20h14',
  up:'M12 20V8 M7 13l5-5 5 5 M5 4h14',
  cal:'M4 6h16v14H4z M4 10h16 M8 3v4 M16 3v4',
  calx:'M4 6h16v14H4z M4 10h16 M8 3v4 M16 3v4 M9 13l6 5 M15 13l-6 5',
  clear:'M21 12a9 9 0 1 1-18 0a9 9 0 1 1 18 0z M5.6 5.6l12.8 12.8',
  bell:'M6 16v-5a6 6 0 0 1 12 0v5l2 2H4z M10 20a2 2 0 0 0 4 0',
  refresh:'M20 11a8 8 0 0 0-14.3-4.9L4 8 M4 4v4h4 M4 13a8 8 0 0 0 14.3 4.9L20 16 M20 20v-4h-4',
};
const wicon=name=>icon('wico',W_ICONS[name]);

/* The filter bar: search with its add button, then four groups of icon toggles
 * and a clear, IAG's shape. What each band MEANS and where its numbers come from is
 * behind the group label's info tip rather than printed under it: the provenance is
 * still one hover away, and the bar reads as controls. */
function watchFilters(){
  const wr=S.state.watch_rules;
  const named=wnamed(), ranked=wranked();
  const dated=S.state.watchlist.some(w=>!!w.earnings_date);
  /* One toggle builder: pressing the lit one turns it off, so every group can be
     emptied without a separate All. */
  const tog=(attr,val,on,body,hint,off,hue)=>`<button class="wtog${hue?' '+hue:''}"
    data-${attr}="${val}" aria-pressed="${on?'true':'false'}" title="${esc(hint)}"
    ${off?'disabled':''}>${body}</button>`;
  const any=!!(W.wsearch||W.wbx||W.wivr||W.wearn||W.wtier);
  const undated='no watched symbol carries an earnings date yet, so this would '
    +'change nothing. Record one in a row\'s drawer';
  const unranked='no watched symbol has an IV rank yet, so this would hide every row';
  return `<div class="filters wf">
    <div><div class="flabel">search</div>
      <form id="waddf" class="wsrch"><input class="field" id="wsearch" value="${esc(W.wsearch)}"
        maxlength="${wr.symbol_length}" autocomplete="off" spellcheck="false" data-bound${
        pending.has(WATCH_ADD)?' disabled':''}
        placeholder="${esc(named?'Symbol or company…'
          :'Symbol… (company names arrive with the quotes)')}">
        <button class="btn wplus" type="submit" title="Watch the symbol you typed"
          aria-label="Watch the symbol you typed">+</button></form></div>
    <div class="wfgroups">
      <div><div class="flabel" title="${esc(
        `The daily short arm, ${wr.bands}. ${wr.params}`)}">bxtrender ${esc(wr.bx_edges)}</div>
        <div class="wtogs wbxtogs">${tog('wbx','low',W.wbx==='low',wicon('down'),
          `the daily short arm ${wbxLabel(wr,'low')}`,false,'wlow')}${
          tog('wbx','high',W.wbx==='high',wicon('up'),
          `the daily short arm ${wbxLabel(wr,'high')}`,false,'whigh')}</div></div>
      <div><div class="flabel" title="${esc(
        `Cut at ${num(wr.ivr_high,0)}, ${wr.ivr_bands}. ${wr.ivr_source}`)}">iv rank ${
        num(wr.ivr_high,0)}</div>
        <div class="wtogs">${tog('wivr','upper',W.wivr==='upper',wicon('up'),
          ranked?`IV rank ${wivrLabel(wr,'upper')}: premium dear for this name`
            :unranked,!ranked)}${
          tog('wivr','lower',W.wivr==='lower',wicon('down'),
          ranked?`IV rank ${wivrLabel(wr,'lower')}`:unranked,!ranked)}</div></div>
      <div><div class="flabel" title="${esc(
        `${wr.earnings_whose}. Hiding keeps a row with no date, `
        +`because an unknown date is not a known-clear one.`)}">earnings ${
        WEARN_SOON}d</div>
        <div class="wtogs">${tog('wearn','out',W.wearn==='out',wicon('calx'),
          dated?`hide the symbols reporting within ${WEARN_SOON} days`
            :undated,!dated)}${tog('wearn','in',W.wearn==='in',wicon('cal'),
          dated?`only the symbols reporting within ${WEARN_SOON} days`
            :undated,!dated)}</div></div>
      <div><div class="flabel" title="${esc(
        `$ up to ${PRICE_TIERS[0]}, $$ over ${PRICE_TIERS[0]} and under `
        +`${PRICE_TIERS[1]}, $$$ ${PRICE_TIERS[1]} and up, on the price shown in `
        +`the table. Pick any number of tiers.`)}">share price</div>
        <div class="wtogs">${['1','2','3'].map(t=>tog('wtier',t,
          W.wtier.includes(t),`<span class="wtier fig">${'$'.repeat(Number(t))
          }</span>`,t==='1'?`include symbols with share price up to ${PRICE_TIERS[0]}`
          :t==='2'?`include symbols with share price over ${PRICE_TIERS[0]}, under `
            +PRICE_TIERS[1]
          :`include symbols with share price of ${PRICE_TIERS[1]} and up`))
          .join('')}</div></div>
      <div><div class="flabel">&nbsp;</div><div class="wtogs">${tog('wclear','1',
        false,wicon('clear'),'clear every filter',!any)}</div></div>
    </div>
  </div>`;
}

/* The table: one row per watched symbol, six columns or seven with the IV rank,
 * and the open row's detail as a drawer directly beneath it.
 *
 * The symbol cell holds a real `<button>` for the keyboard; the ROW carries
 * `data-wsel` and the one handler, so a click anywhere in it toggles the drawer and
 * the button's click bubbles to that same handler exactly once.
 *
 * The IV rank column is drawn only once some symbol has a rank. Ranks are not in
 * the payload: `/api/quotes` asks tastytrade for them (`WatchRules.ivr_cost`), and
 * until that reply lands, or if the request fails or no credentials are saved, the
 * column would be all dashes. The drawer still says which absence a symbol has,
 * and the header says when Settings is where the fix is. */
function watchTable(rows,open){
  const qs=W.quotes||{};
  const wr=S.state.watch_rules;
  const ranked=wranked(), cols=ranked?7:6;
  const[col,dir]=wsortShown();
  const asc=dir!=='desc';
  const th=(key,label,hint,klass)=>`<th class="${klass}" aria-sort="${
    col===key?(asc?'ascending':'descending'):'none'}"><button class="sortb"
      data-wsort="${key}" title="${esc(hint)}">${esc(label)}<span class="sortg">${
      col===key?(asc?'↑':'↓'):'⇅'}</span></button></th>`;
  const plain=(label,hint,klass)=>`<th class="${klass}" title="${esc(hint)}">${
    esc(label)}</th>`;
  const body=rows.map(w=>{
    const wq=qs[w.symbol];
    const px=shownPrice(w,wq);
    const name=wq&&wq.name?wq.name:'';
    const on=w.symbol===open;
    const bell=alertState(px.price,w.alert_above,w.alert_below), bx=signedNum(w.bx_daily,1);
    return `<tr class="lrow${on?' open':''}" data-wsel="${esc(w.symbol)}"
      aria-expanded="${on?'true':'false'}">
      <td><button class="wselb" title="${esc(wselwhy(w,name))}">${w.held
          ?'<span class="whold" aria-hidden="true">◉</span>':''}<b class="mono">${
        esc(w.symbol)}</b> ${
        name?`<span class="wname">${esc(name)}</span>`:''}</button></td>
      <td class="n">${wprice(px,w)}</td>
      <td class="whist">${whist(w,wr)}</td>
      <td class="n wdaily ${bx.cls}${w.bx_daily==null?'':' reading'}${
        bxStrong(w.bx_recent)?' strong':''}">${w.bx_daily==null
        ?wdash(`${w.bx_daily_why}. The ${jobDoes('prices','adds one each session')}`)
        :bx.text}</td>
      ${ranked?`<td class="n">${(()=>{const ir=ivrOf(w.symbol);
        return ir?num(ir.rank,1):wdash(ivrWhy(w.symbol));})()}</td>`:''}
      <td class="n">${wearn(w)}</td>
      <td class="center"><span class="wbell${bell?' '+bell:''}" title="${esc(
        bell==='hit'?`${w.symbol} has crossed your alert`
        :bell==='set'?`alert set${w.alert_above!=null?`, above ${num(w.alert_above,2)}`
          :''}${w.alert_below!=null?`, below ${num(w.alert_below,2)}`:''}`
        :'no alert: open the row to set one')}">${wicon('bell')}</span></td>
    </tr>${on?`<tr class="ldrawer"><td colspan="${cols}">${watchDetail(w)}</td></tr>`:''}`;
  }).join('');
  const none=`<tr><td colspan="${cols}" class="empty">${esc(wnorows())}
    <button class="btn sm" data-wclear="1">Clear filters</button></td></tr>`;
  return `<table class="wtab"><thead><tr>
    ${th('symbol','symbol','the ticker, and the company name once a quote has '
      +'been fetched','')}
    ${th('close','close','the fetched quote when there is one, else the newest '
      +'stored session close, marked with *','n')}
    ${plain('bxtrender',`the daily short arm over the last ${wr.bx_history_said} sessions, newest `
      +'on the right: up is positive, down negative, and a lighter bar is one '
      +'moving back toward zero. '+wr.params,'whist')}
    ${th('bxtrender','bx daily','B-Xtrender\'s daily short arm at the newest close: '
      +'a momentum reading around zero, not a price change','n')}
    ${ranked?th('ivr','ivr','IV rank, 1y: where implied vol sits between this symbol\'s '
      +'own yearly low and high, 0 to 100. In the drawer, '
      +'realised vol is what the stock DID; IVR is what the '
      +'market CHARGES for what it might do. '
      +wr.ivr_source,'n'):''}
    ${th('earn','earnings','days to the earnings date. '+wr.earnings_whose,'n')}
    ${plain('alert','your price alert: lit when set, and marked when the price '
      +'on screen has crossed it','center')}
  </tr></thead><tbody>${body||none}</tbody></table>`;
}

/* THE ROW HISTOGRAM: the daily arm over five sessions, as bars on a baseline
   coloured by sign. Geometry is `histBars`'s (node-tested); colour is by class. */
/* IAG's proportions: five wide bars, a narrow gap, a full half-height at ±40. */
const WHIST={w:60,h:22,gap:2.5,cap:40,min:1.2,r:1.8};
function whist(w,wr){
  const bars=histBars(w.bx_recent,WHIST);
  if(!bars.length) return wdash(w.bx_recent_why);
  return `<svg class="whbars" viewBox="0 0 ${WHIST.w} ${WHIST.h}" role="img"
    aria-label="${esc(`last ${wr.bx_history_said} daily readings: `+w.bx_recent.map(v=>
      v==null?'none':num(v,1)).join(', '))}">${bars.map(hb=>`<path class="whb ${
      signedNum(hb.value,1).cls}${hb.strong?' strong':''}" d="${hb.d}"/>`).join('')}</svg>`;
}

/* THE METER: one reading placed on the indicator's own fixed scale.
 *
 * It earns its place by making the position readable without reading the number,
 * which is the gradient's job and the reason the track is not a plain bar: the
 * knob's distance from the centre says how far the arm has run, and the hue behind
 * it says which way. Both scale ends are printed, because a picture whose bounds are
 * not on screen is a picture that could be showing anything.
 *
 * GEOMETRY ATTRIBUTES, NEVER A `style`. Inline styles are forbidden anywhere in this
 * page (a rule with a test behind it), and they are also invisible to the layout
 * assertions, so a knob positioned by CSS would be a knob nothing could check. SVG
 * attributes are what the performance chart and the replay chart use.
 *
 * NO COLOUR IN THE MARKUP EITHER, which is why the gradient's three stops carry
 * CLASSES and no `stop-color` attribute. A presentation attribute cannot hold a
 * `var()`, so a hex in one is a colour that survives a theme swap unchanged.
 *
 * `meterKnob` returns null for an absent reading rather than a knob at the left end,
 * because that end is a POSITION and the strongest reading the meter can show. A
 * symbol inside its warm-up window gets the dash and its reason, and no picture. */
function wmeter(w,wr){
  const box=wmeterBox(wr);
  const knob=meterKnob(w.bx_daily,box);
  if(knob==null) return '';
  const mid=box.x+box.w/2;
  return `<svg class="wmeter" viewBox="0 0 168 30" role="img"
    aria-label="${esc(`${num(w.bx_daily,1)} on a fixed scale from ${
      num(box.lo,0)} to +${num(box.hi,0)}`)}">
    <defs><linearGradient id="wmg" x1="0" y1="0" x2="1" y2="0">
      <stop class="lo" offset="0"/><stop class="mid" offset="0.5"/>
      <stop class="hi" offset="1"/></linearGradient></defs>
    <rect x="${box.x}" y="6" width="${box.w}" height="7" rx="3.5"
      fill="url(#wmg)"/>
    <line class="wmzero" x1="${mid}" y1="3" x2="${mid}" y2="16"/>
    <circle class="wmknob ${signedNum(w.bx_daily,1).cls}"
      cx="${knob.toFixed(2)}" cy="9.5" r="5"/>
    <text class="wmend fig" x="${box.x}" y="28">${num(box.lo,0)}</text>
    <text class="wmend wmr fig" x="${box.x+box.w}" y="28">+${
      num(box.hi,0)}</text></svg>`;
}

/* THE RING: the rank as a proportion, drawn from 12 o'clock clockwise.
 *
 * Three elements, and each is load-bearing. The TRACK, because an arc with nothing
 * behind it cannot be read as a proportion: 40% of a circle and 40% of nothing
 * look identical. The ARC, whose length is a fraction of the circumference
 * (`ringArc`), rotated -90 degrees about its own centre so it begins at the top and
 * runs clockwise: a dasharray carries a length and says nothing about where the
 * stroke starts, so the direction is stated here and pinned by `ringPoint`'s tests.
 * The TICK, because the picture and the filter chips must agree about where the cut
 * point is, and it comes from the same `ivr_high` the chips are labelled from.
 *
 * THE TRACK AND THE TICK ARE DRAWN EVEN WITH NO RANK, and the arc is not. An empty
 * ring beside a dash reads as "the scale exists, the reading does not", which is the
 * honest picture on a symbol whose year is still filling in; drawing nothing at all
 * would leave the IV rank line beside it explaining an absence with no shape to
 * attach it to. A rank of 0 draws the same empty arc and is a different fact, so the two are
 * told apart where it counts: the figure beside the ring, and this element's own
 * accessible name. */
function wring(w,wr){
  const ir=ivrOf(w.symbol);
  const value=ir?ir.rank:null;
  const arc=ringArc(value,WRING.r);
  const tin=ringPoint(wr.ivr_high/100,WRING.r-5);
  const tout=ringPoint(wr.ivr_high/100,WRING.r+5);
  return `<svg class="wring" viewBox="0 0 68 68" role="img"
    aria-label="${esc(value==null
      ?'no IV rank yet, so the ring is empty'
      :`${num(value,1)} of 100, with a mark at ${num(wr.ivr_high,0)}`)}">
    <circle class="wrtrack" cx="${WRING.cx}" cy="${WRING.cy}" r="${WRING.r}"/>
    ${arc?`<circle class="wrarc" cx="${WRING.cx}" cy="${WRING.cy}" r="${WRING.r}"
      stroke-dasharray="${arc.on.toFixed(2)} ${arc.off.toFixed(2)}"
      transform="rotate(-90 ${WRING.cx} ${WRING.cy})"/>`:''}
    <line class="wrtick" x1="${(WRING.cx+tin.x).toFixed(2)}"
      y1="${(WRING.cy+tin.y).toFixed(2)}" x2="${(WRING.cx+tout.x).toFixed(2)}"
      y2="${(WRING.cy+tout.y).toFixed(2)}"/></svg>`;
}

/* The drawer: the open row's detail as ONE quiet card, IAG's shape, in three
 * sections under small kicker labels (the trend, the volatility, and yours: what
 * you record, with the earnings date in force), each a column of label-and-figure
 * lines rather than a grid of big tiles. The row above already prints the price,
 * so the drawer does not.
 *
 * Every figure's provenance rides behind the info tip on its label, and every
 * absent figure is an em dash whose title names what it waits on, because
 * the rendered checks fail on `undefined` or `NaN` anywhere on screen.
 */
/* The write out for a watched row's own fields (`pending`): its earnings date and
   its alerts, one at a time. */
const WWRITE=symbol=>'watch:'+symbol;
function watchDetail(w){
  const wr=S.state.watch_rules, out=pending.has(WWRITE(w.symbol));
  const save=`<button class="btn sm${out?' busy':''}" type="submit"${out?' disabled':''}>Save</button>`;
  const wq=(W.quotes||{})[w.symbol];
  const px=shownPrice(w,wq);
  const ivr=ivrOf(w.symbol);
  const way=bxDirection(w.bx_daily_delta);
  const pc=v=>{const p=signedPct(v,2);
    return v==null?wdash('not enough stored sessions to measure a change over '
    +'that span'):`<span class="${p.cls}">${p.text}</span>`;};
  const daily=signedNum(w.bx_daily,1), delta=signedNum(w.bx_daily_delta,1),
    weekly=signedNum(w.bx_weekly,1);
  const kv=(label,value,cap)=>`<div class="wkv"><span class="wkl mono caps"${
    cap?` title="${esc(cap)}"`:''}>${esc(label)}</span><span class="wkf fig">${value}</span></div>`;
  const sec=(title,body)=>`<div class="wsec"><div class="wkick mono">${esc(title)}</div>
    ${body}</div>`;

  const trend=sec('bxtrender',
    `<div class="wbig fig"><span class="${daily.cls}">${w.bx_daily==null
      ?wdash(w.bx_daily_why):daily.text}</span>${w.bx_daily_delta==null?'':`<span class="wdelta fig ${
        delta.cls}">${delta.text}${WDIR[way]}</span>`}
      <span class="wkl mono caps" title="${esc(wr.params)}">daily</span></div>
    ${wmeter(w,wr)}
    ${kv('weekly',w.bx_weekly==null?wdash(w.bx_weekly_why)
      :`<span class="${weekly.cls}">${weekly.text}</span>`,
      w.bx_weekly_week==null?'no closes stored yet, so there is no week to read'
        :`${w.bx_weekly_week}, ${plural(w.bx_weekly_sessions,'session')} of a full week's `
          +`five: the newest week is usually partial, and a figure over it repaints `
          +`as its sessions land`)}`);

  const vol=sec('volatility',
    `<div class="wvolrow">${wring(w,wr)}<div>
      ${kv('ivr · iv rank, 1y',ivr?num(ivr.rank,1):wdash(ivrWhy(w.symbol)),
        ivr?`${ivr.iv_index==null?'':`implied vol is ${num(ivr.iv_index,1)}%. `}`
          +`${wr.ivr_source}${ivr.as_of==null?'':`, ${whenFetched(ivr.as_of,W.quotesAt)}`}`
          :ivrWhy(w.symbol))}
      ${kv('realised vol',w.realised_vol==null?wdash(w.realised_vol_why)
        :num(w.realised_vol,1)+'%',
        'annualised from the stored daily closes: what the stock DID, where IV '
          +'rank is what the market charges'
          +(w.expected_move_5d==null?''
            :`; it implies ±${num(w.expected_move_5d,2)} over five sessions`)
          +(w.rv_rank==null?`. No realised rank: ${w.rv_rank_why}`
            :`. ${num(w.rv_rank,1)} of 100 against its own year, `
              +`${num(w.rv_rank_low,1)}% to ${num(w.rv_rank_high,1)}% over `
              +`${w.rv_rank_windows} windows`))}
      ${kv('1d',pc(px.chg1),px.live?'from the quote\'s own previous close'
        :'from the stored closes')}
      ${kv('5d',pc(w.change_5d),'over five stored sessions')}
    </div></div>`);

  const bell=alertState(px.price,w.alert_above,w.alert_below);
  const opts=w.options.map(wo=>
    `<div class="mono wpos">${signedNum(wo.quantity,0).text} ${
      wo.strike!=null?strike(wo.strike):''}${esc(wo.put_call)}${wo.expiry?
      ` <span class="dim">${esc(dayLabel(wo.expiry,true))}</span>`:''}</div>`).join('');
  const mine=sec('yours',
    `${kv('earnings',w.earnings_date?`${esc(wearnMark(w))}${
      esc(wearnDay(w))}${w.earnings_when==null?''
      :` <span class="dim">${esc(w.earnings_in_days>0?'in '+w.earnings_when
        :w.earnings_when)}</span>`}`
      :wdash(`no earnings date for ${w.symbol}`),
      w.earnings_date?`${wearnWhose(w)}. Type a date below to override it; empty `
        +`the box to go back to the feed's.`
        :'a fund has no earnings; for a company, type one below')}
    ${w.earnings_date&&w.earnings_source!=='typed'?`<div class="wkv"><span class="wkl mono caps"
      ></span><span class="dim wkf fig">${esc(wearnWhose(w))}</span></div>`:''}
    <form class="wed" data-wsave="${esc(w.symbol)}" data-wfield="earnings_on">
      <input class="field" id="wearn" data-subject="${esc(w.symbol)}"
      value="${esc(w.earnings_on)}" placeholder="override ${esc(wr.day_form)}"
      maxlength="${wr.day_form.length}"
      autocomplete="off" spellcheck="false">
      ${save}</form>
    ${kv('alert',bell==='hit'?'<span class="warn2">crossed</span>'
      :bell==='set'?'set':wdash(`no alert on ${w.symbol}`),
      'a level you chose, judged against the price in the row; nothing is '
        +'fetched to check it and nothing is sent anywhere')}
    <form class="wed walerts" data-walerts="${esc(w.symbol)}">
      <input class="field" id="walup" data-subject="${esc(w.symbol)}" inputmode="decimal"
        value="${esc(w.alert_above==null?'':String(w.alert_above))}"
        placeholder="above" autocomplete="off" spellcheck="false">
      <input class="field" id="waldn" data-subject="${esc(w.symbol)}" inputmode="decimal"
        value="${esc(w.alert_below==null?'':String(w.alert_below))}"
        placeholder="below" autocomplete="off" spellcheck="false">
      ${save}</form>
    ${kv('positions',opts?'':`<span class="dim">none open</span>`)}${opts}
    <button class="wrm" data-wrm="${esc(w.symbol)}"
      title="stop watching ${esc(w.symbol)}: the note and the earnings date go
      with it">stop watching ${esc(w.symbol)}</button>`);

  return `<div class="wdpane"><div class="wdet">${trend}${vol}${mine}</div></div>`;
}

export function watchlist(){
  const ws=S.state.watchlist, asking=pending.has(QUOTE_ASK);
  /* Title, BETA and the refresh glyph, IAG's header. Adding a symbol is the
     search box's `+`, so the header carries no second input. */
  const header=`<div class="crow">
    <div class="wtitle"><h2>Watchlist</h2><span class="pill warn gap">BETA</span>
      <button id="wquote" class="btn wrefresh${asking?' busy':''}" title="Refresh prices and IV ranks"
        aria-label="Refresh prices and IV ranks"${asking?' disabled':''}>${wicon('refresh')}</button>${
        quoteNote()}${W.ivr&&W.ivr.setup?`<button class="btn sm" data-settings="ttsecret"
          title="${esc(W.ivr.setup)}">IV rank: connect tastytrade</button>`:''}</div>
    <div class="wshow fig dim">${ws.length?`${watchRows().length} of ${ws.length}`:''}</div>
  </div>`;
  if(!ws.length) return `<div class="card">${header}${watchFilters()}
    <div class="empty">Nothing watched yet — type a symbol above and press +</div></div>`;
  const rows=watchRows();
  /* The open row is the reader's choice and only theirs: closed by default, so the
     table opens as IAG's does. draw() heals a symbol the payload no longer holds. */
  const open=W.wsym&&rows.some(w=>w.symbol===W.wsym)?W.wsym:'';
  const thin=ws.filter(w=>w.realised_vol_why);
  return `<div class="card">${header}
    ${watchFilters()}
    <div class="wtpane">${watchTable(rows,open)}</div>
    ${thin.length?`<div class="dim srcnote">no realised vol yet for ${
      esc(thin.map(w=>`${w.symbol} (${w.realised_vol_why})`).join(', '))}: the ${
      esc(jobDoes('prices','fills the closes in'))}</div>`:''}
  </div>`;
}

/* Open or close one row's drawer. A pure redraw and no request: every figure is
   already in the payload. Clicking the open row closes it, the calendar's toggle,
   because the drawer is closed by default and the table must be able to return
   to that. */
function selectWatch(symbol,ctx){
  W.wsym=symbol===W.wsym?null:symbol;
  ctx.draw();
}

/* How old the fetched quotes are, in words.
 *
 * A price with no age is the whole problem this feature could introduce. Run on a
 * Saturday the source returns Friday's 16:00 close for every symbol -- 22 hours
 * old, perfectly correct, and nothing a page may call "live". So the age is
 * stated, and once a close has passed it, it says the DATE instead of a duration:
 * "22h ago" invites you to read a stale number as nearly current.
 *
 * Deliberately not "market open/closed": the chart response carries no such
 * field (checked), so that would be inferred from a clock this page does not
 * own -- a guess presented beside measurements. */
function quoteNote(){
  const meta=W.quotesAt;
  if(!meta) return `<span class="dim wnote">stored closes</span>`;
  const ages=Object.values(W.quotes).map(wq=>wq.at).filter(a=>a!=null);
  if(!ages.length) return `<span class="dim wnote">no quote came back</span>`;
  const newest=Math.max.apply(null,ages);
  return `<span class="dim wnote" title="${esc(`quotes fetched ${utcStamp(newest)}`)}">${esc(
    whenFetched(newest,meta))}</span>`;
}

/* A fetched figure's stamp `at` in words, as of `asked`, the server's clock when
   the reply was asked for: the quotes' and an IV rank's alike. One stamped no
   later than the last close IS that close, so it is dated rather than aged:
   "22h ago" invites reading a stale number as nearly current. */
const whenFetched=(at,asked)=>at>lastClose()?`updated ${ago(asked-at)}`
  :`${shortDay(etDay(at))} close`;

/* Quotes for an open Watchlist: on its first view, so the tab is useful without
   a click, and every `QUOTES_EVERY_MIN` while it stays open and visible, so a tab left
   open keeps quotes minutes old. Each ask spends the server's feeds on every
   watched symbol (`watchlist.quotes`), so no faster, and the interval runs
   from when an ask STARTS: the redraws an ask causes, and one that failed, ask
   nothing more. Refresh is the way to ask sooner. */
const QUOTES_EVERY_MIN=5;
function quotesDue(){
  return !!S.state&&S.state.watchlist.length>0
    &&(STALE.has('quotes')||Date.now()-W.wqat>=QUOTES_EVERY_MIN*60000);
}

/* A removed symbol's quote and rank must not outlive it: a re-add would draw them
   as live. Copies, because the maps are the server's reply, which the page does not
   write. */
function forget(symbol){
  const drop=m=>Object.fromEntries(Object.entries(m).filter(([k])=>k!==symbol));
  if(W.quotes) W.quotes=drop(W.quotes);
  const not=l=>l.filter(k=>k!==symbol);
  if(W.ivr) W.ivr={ranks:drop(W.ivr.ranks),unranked:not(W.ivr.unranked),
    ranks_failed:not(W.ivr.ranks_failed),setup:W.ivr.setup};
}

/* The symbols removed, and not watched again, since the quotes ask out started: its
   reply was asked for before they went, so it still holds them. */
const removedWhileAsking=new Set();

/* `said` overrides the toast, because these three writes are not one act: an add
   and a remove announce themselves by what they did to the LIST, while saving a
   field changed one row that is already on screen -- and "Watching DELL." after
   editing a note describes something that did not happen. Pre-escaped by the
   caller, since it carries markup, and said only when the server says the write
   changed something. Answers whether the server took the write. */
async function watchWrite(body,said,ctx){
  const wres=await api('/api/watchlist',{method:'POST',body});
  if(!wres.ok){ctx.note(wres.message,'bad');return false;}
  if(!wres.changed)
    ctx.note(wres.action==='remove'?`${wres.symbol} was not on the watchlist.`
      :said?`Nothing changed for ${wres.symbol}.`:`${wres.symbol} is already on the watchlist.`,
    'warn');
  else if(wres.fetch_error)
    ctx.note(`Watching <b>${esc(wres.symbol)}</b>, but its history could not be
        fetched (${esc(wres.fetch_error)}); the ${esc(jobDoes('prices','fills it in'))}.`,'warn',
        {html:true});
  else ctx.note(said||(wres.action==='add'?`Watching <b>${esc(wres.symbol)}</b>.`
    :`Stopped watching <b>${esc(wres.symbol)}</b>.`),'ok',{html:true});
  const added=wres.action==='add'&&!said&&wres.changed>0;
  if(wres.action==='remove'){
    removedWhileAsking.add(wres.symbol);
    forget(wres.symbol);
  }else removedWhileAsking.delete(wres.symbol);
  await ctx.load();
  /* A new watch gets its quote, name and IV rank at once, since the server has
     just stored its history: the row is complete on arrival. An ask already out
     was answered without it, so the tab's poll asks again once that one lands. No
     other write changes a quote, and each ask spends the feeds on every watched
     symbol (`quotesDue`), so no other write asks. */
  if(added){W.wqat=0; await loadQuotes(false,ctx);}
  return true;
}

/* The quotes ask out (`pending`), one at a time: Refresh, the timer and a new
   watch can each start one, and Refresh is drawn busy while it is out. */
const QUOTE_ASK='quotes';
/* The add out, which the search box is drawn disabled from. */
const WATCH_ADD='watch-add';
/* `announce` is false for the asks nobody pressed for, the poll and the ask after
   a new watch: a toast saying "prices updated" when you only added a symbol is
   noise. */
export function loadQuotes(announce,ctx){
  return once(QUOTE_ASK,ctx.draw,async()=>{
    W.wqat=Date.now();
    STALE.delete('quotes');
    removedWhileAsking.clear();
    const qres=await api('/api/quotes');
    /* A refusal leaves the quotes and ranks in hand, and says why: wiping them would
       read as "asked, and nothing came back", which is a different answer. */
    if(!qres.ok) ctx.note(qres.message,'bad');
    else{
      W.quotes=qres.quotes; W.quotesAt=qres.asked_at;
      /* Set even when `ranks` is empty, because the OBJECT is the signal: null means
         never asked and `{}` means asked-and-nothing-came-back, and `ivrWhy` words
         a dash differently for each. */
      W.ivr={ranks:qres.ranks,unranked:qres.unranked,ranks_failed:qres.ranks_failed,
        setup:qres.ranks_setup};
      removedWhileAsking.forEach(forget);
      if(qres.earnings_asked) await ctx.load();
      if(qres.failed.length)
        ctx.note('No quote for '+qres.failed.join(', '),'warn');
      else if(qres.ranks_failed.length)
        ctx.note('No IV rank for '+qres.ranks_failed.join(', ')
          +' — the request failed, not the symbol.','warn');
      else if(announce) ctx.note('Prices updated.','ok');
    }
  });
}

export const watchView={tab:'watchlist',label:'Watchlist',rail:'watchlist',
  icon:'M2 12s4-6 10-6 10 6 10 6-4 6-10 6-10-6-10-6z M15 12a3 3 0 1 1-6 0 3 3 0 0 1 6 0z',
  render:watchlist,preserve:()=>['wsearch','wearn','walup','waldn'],
  polls:[{due:quotesDue,run:ctx=>loadQuotes(false,ctx)}],
  url:{
    /* Upper-cased, because that is how `watchlist.symbol` stores a symbol and how
       the payload sends it back: `#wsym=dell` from a hand-typed URL would otherwise
       match no row and heal away, silently losing a link that was almost right. */
    read(hs){W.wsym=(hs.get('wsym')||'').toUpperCase()||null;},
    /* Only an EXPLICIT selection is recorded: no row open is the default, and the
       default stays out of the URL. */
    write(hs){if(W.wsym) hs.set('wsym',W.wsym);},
    /* The reader can DELETE the row that is open. Stop watching DELL and the
       payload reloads without it, so without this heal the URL keeps naming a
       symbol the journal no longer holds. */
    heal(){if(W.wsym&&!S.state.watchlist.some(w=>w.symbol===W.wsym)) W.wsym=null;},
  },
  /* A write POSTs, then reloads, so the table always shows what the DATABASE
     holds: a row spliced in optimistically would show a symbol with no bars, no
     vol and no options as though those were measured and empty. The filters and
     the sort are pure redraws over the payload in hand. */
  actions:{
    submit:{
      /* The search box's `+` watches what was typed: the field is the one place a
         symbol is entered, IAG's shape. On success the box AND the filter are
         cleared, together, as the write starts. On a refusal (`BRK B`) both come
         back and the box is live again, so one character can be corrected. Focus
         stays in the box either way, ready for the next symbol. */
      '#waddf':async(el,ev,ctx)=>{
        ev.preventDefault();
        const typed=$('#wsearch').value, symbol=typed.trim();
        if(!symbol) return;
        W.wsearch='';
        await once(WATCH_ADD,ctx.draw,async()=>{
          if(!await watchWrite({symbol:symbol,action:'add'},undefined,ctx)) W.wsearch=typed;
        });
        const box=$('#wsearch');
        if(box){box.focus(); box.setSelectionRange(box.value.length,box.value.length);}
      },
      /* Typed single fields (the earnings date): the form names its column. */
      'data-wsave':(el,ev,ctx)=>{
        ev.preventDefault();
        const field=el.querySelector('input');
        const body={symbol:el.dataset.wsave,action:'add'};
        body[el.dataset.wfield]=field.value;
        return once(WWRITE(el.dataset.wsave),ctx.draw,
          ()=>watchWrite(body,`Saved <b>${esc(el.dataset.wsave)}</b>.`,ctx));
      },
      /* The alert pair, sent together; an emptied box clears that side. */
      'data-walerts':(el,ev,ctx)=>{
        ev.preventDefault();
        const body={symbol:el.dataset.walerts,action:'add',
          alert_above:$('#walup').value,
          alert_below:$('#waldn').value};
        return once(WWRITE(el.dataset.walerts),ctx.draw,
          ()=>watchWrite(body,`Alert saved for <b>${esc(el.dataset.walerts)}</b>.`,ctx));
      },
    },
    click:{
      'data-wrm':async(el,ev,ctx)=>{
        const symbol=el.dataset.wrm;
        if(!confirm(`Stop watching ${symbol}?`)) return;
        el.disabled=true;
        if(W.wsym===symbol) W.wsym=null;
        /* A refusal draws nothing, so the button is handed back here. */
        if(!await watchWrite({symbol:symbol,action:'remove'},undefined,ctx)){
          el.disabled=false; W.wsym=symbol;}
      },
      '#wquote':(el,ev,ctx)=>loadQuotes(true,ctx),
      /* The ROW carries `data-wsel`; clicks inside the drawer row do not, so typing
         into a drawer field never toggles it closed. */
      'data-wsel':(el,ev,ctx)=>selectWatch(el.dataset.wsel,ctx),
      'data-wsort':(el,ev,ctx)=>{
        const key=el.dataset.wsort, was=wsortShown();
        W.wsort=key===was[0]?key+':'+(was[1]==='desc'?'asc':'desc')
          :key+':'+(key==='symbol'?'asc':'desc');
        ctx.draw();
      },
      /* Toggles: pressing the lit one turns its group off. Share price is the one
         multi-select, kept as a string of tier digits. */
      'data-wbx':(el,ev,ctx)=>{W.wbx=W.wbx===el.dataset.wbx?null:el.dataset.wbx; ctx.draw();},
      'data-wivr':(el,ev,ctx)=>{W.wivr=W.wivr===el.dataset.wivr?null:el.dataset.wivr; ctx.draw();},
      'data-wearn':(el,ev,ctx)=>{W.wearn=W.wearn===el.dataset.wearn?null:el.dataset.wearn;
        ctx.draw();},
      'data-wtier':(el,ev,ctx)=>{const t=el.dataset.wtier, cur=W.wtier;
        W.wtier=(cur.includes(t)?cur.replace(t,''):cur+t).split('').sort().join('');
        ctx.draw();},
      'data-wclear':(el,ev,ctx)=>{W.wsearch=''; W.wbx=null; W.wivr=null; W.wearn=null; W.wtier='';
        ctx.draw();},
    },
    input:{'#wsearch':(el,ev,ctx)=>{W.wsearch=el.value; ctx.draw();}},
  }};

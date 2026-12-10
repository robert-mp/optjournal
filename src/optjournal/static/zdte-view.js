/* The 0DTE tab: the calculator's view and binder, the feed check behind its two
   readings, and the Broker Companion window it opens. Its arithmetic is zdte.js's;
   this file draws it and wires the fields. */
import {SIGMA_LABEL, STRIKE_STEP, VIX_DIVISOR, companionHash, expectedMove, ladderRows,
  padReads, parseNumber, railScores, sanitizeLevel, scratchLines, scratchRead} from './zdte.js';
import {provisionalBanner} from './components.js';
import {THEMES, clock, columns, esc, infoTip, level, pct, plural, rankDot, shortDay, statCard,
  statsGrid} from './format.js';
import {BASE, S, api, ccyNote, jobDoes, signedMo} from './state.js';

/* THE ONE SURFACE WHOSE INPUTS ARE THE READER'S. The calculator opens on the
 * feed's S&P close and VIX, and the reader may RETYPE either, because a ladder is
 * checked against a tape that is already moving. A typed reading is marked as
 * typed, the feed's own is one click away, and nothing the calculator shows is
 * written to the journal. The journal's own figures on this tab are the 0DTE
 * cohort under the calculator (`odteCohorts`).
 *
 * WHY THE LADDER IS ONE TABLE WITH THE STRIKE DOWN THE MIDDLE. A seller is
 * choosing a distance from the money in two directions at once, and the two
 * choices are not independent: a strangle is one decision. So the strikes are a
 * single sorted column with the current level marked inside it, calls read
 * leftward and puts rightward, and the row a level sits between is visible in both
 * directions without scrolling between two tables. It is also the shape the
 * platform this journal is checked against uses, which matters when the two are
 * open side by side.
 */
/* The 0DTE tab's own state. */
export const Z={
  /* The feed check: when it last answered, whether one is in flight, and the
     fetch error if it failed. Not in the hash; it is a network state. */
  zat:0,zbusy:false,zerr:null,
  /* THE CALCULATOR'S FOUR TYPED FIELDS, and they are STRINGS, not numbers. A
     field being edited holds "77", "7706." and "" on the way to 7706.03, none of
     which is a number, and coercing on every keystroke would blank the ladder
     mid-entry and move the caret. `zdte.js` parses; the page carries what was
     typed.

     Null, not '': null means "nothing has been typed, so the feed's reading
     stands" and '' means "the reader cleared the field", which draws the empty
     ladder rather than silently restoring the feed. The distinction is what makes
     the reset control honest about whether there is anything to reset.

     `zsort` and `zall` are the ladder's two view switches -- which way the strike
     column runs, and whether the rails inside the expected move and beyond the
     fifth row are collapsed. */
  zspx:null,zvix:null,zcall:null,zput:null,zsort:'asc',zall:false,
  /* The Broker Companion window, once opened. Held so a second click focuses the
     window that is already floating over the broker rather than opening another,
     and so a typed change can be posted into it. */
  zpop:null,
  /* The reading the last refresh answered, and the payload it was answered over:
     it stands until the next load, whose payload carries the stored reading. */
  refreshed:null};
const zctx=()=>Z.refreshed&&Z.refreshed.over===S.state?Z.refreshed.context:S.state.odte.context;

export function odte(){
  const od=S.state.odte;
  /* A null context is a real state (no usable index closes are stored yet), and
     the status line says how to fix it. Both readings can be typed, so the
     fields are still drawn and a `#spx=…&vix=…` link still fills them; `oc` is an
     empty context rather than a branch per read. */
  const none=!zctx(), oc=zctx()||{};

  const spx=zread('spx'), vix=zread('vix');
  const zm=expectedMove(spx,vix);
  const {rows:zrows,hidden:zhidden}=ladderRows(spx,vix,
    {showAll:Z.zall,desc:Z.zsort==='desc'});
  const marks=scratchLines(zrows,Z.zcall,Z.zput);

  /* One typed reading, its provenance, and a way back to the feed's. The reset is
     PER FIELD and only appears on the field that was touched: overriding the close
     to a live quote while leaving the VIX as fetched is the ordinary case, so one
     button restoring both would undo a reading the reader still wants. */
  const field=(key,id,label,typed,feed,day)=>`<div class="zfield">
    <label class="zk caps" for="${id}">${esc(label)}</label>
    <input id="${id}" class="tin zin" inputmode="decimal" maxlength="12"
      autocomplete="off" spellcheck="false" data-zread="${key}" data-bound
      aria-describedby="${id}from" value="${esc(zread(key))}">
    <div class="cap" id="${id}from">${typed==null
      ?(oc.fresh?`the feed's reading, ${esc(shortDay(day))}`:'no current reading: type one')
      :feed==null?'typed; there is no feed reading to go back to yet'
      :`typed; the feed read <b>${level(feed)}</b> on ${esc(shortDay(day))}
        <button class="zlink" data-zreset="${key}">use it</button>`}</div>
  </div>`;

  /* A scratch pad: a level you have sold, read against the close (`padReads`). */
  const pad=(side,zs)=>`<div class="zpad ${side==='call'?'zpadcall':'zpadput'}">
    <div class="zpadh">
      <label class="zk caps" for="z${side}">Scratch pad ${side} sold</label>
      <button class="zpop" data-zpop="${side}" ${zs?'':'disabled'}
        aria-label="Open the Broker Companion window"
        title="${zs?'Broker Companion — float this pad over your broker'
          :'Enter a sold level first'}">⧉</button>
    </div>
    <input id="z${side}" class="tin zin" inputmode="decimal" maxlength="12"
      autocomplete="off" spellcheck="false" data-zread="${side}" data-bound
      placeholder="Enter sold ${side} level" value="${esc(zread(side))}">
    <div class="zreads">${padReads(zs).map(([k,v])=>`<div class="zread"><div
      class="zk caps">${k}</div><div class="zv fig">${v}</div></div>`).join('')}</div>
    ${zs&&zs.side!=='at'&&zs.side!==(side==='call'?'above':'below')
      /* Said out loud rather than refused. A call typed below the level is either
         a typo or a deliberate in-the-money short, and the figures above are true
         about it either way -- what the pad must not do is imply it is an
         out-of-the-money strike. */
      ?`<div class="cap zwarn">That level is ${esc(zs.side)} the current level,
        so this is an in-the-money ${side}.</div>`:''}
  </div>`;

  /* Spelled out per side rather than assembled from a tag, so every class this
     page can write down is written down: `app.css` is held to the page in BOTH
     directions (tests/test_web.py), and a name built out of fragments is invisible
     to the check that would otherwise catch a rule nobody reaches. */
  const edge=(mark,call)=>mark==='top'?(call?' zctop':' zptop')
    :mark==='bottom'?(call?' zcbot':' zpbot'):'';
  const callHead=`
      <th class="n zc">Call exact</th><th class="n zc">Move %</th>
      <th class="n zc">Points</th>`, putHead=`
      <th class="zp">Points</th><th class="zp">Move %</th>
      <th class="zp">Put exact</th>`;
  const row=(zr,zl)=>{
    if(zr.current) return `<tr class="zcur">
      <td colspan="${columns(callHead)}"></td>
      <td class="center fig"><span class="zk caps">current</span>
        ${level(zr.strike,0)} <span class="zk caps">current</span></td>
      <td colspan="${columns(putHead)}"></td></tr>`;
    const call=zr.side==='call';
    const cc=`n zc${edge(zl.call,true)}`, pc=`zp fig${edge(zl.put,false)}`;
    return `<tr class="${zr.base?'zbase':''}${zl.call==='on'?' zoncall':''}${
      zl.put==='on'?' zonput':''}">
      <td class="${cc}">${call?level(zr.exact):''}</td>
      <td class="${cc}">${call?pct(zr.pct,2):''}</td>
      <td class="${cc}">${call?level(zr.points):''}</td>
      <td class="center zstrike fig${edge(zl.call,true)}${edge(zl.put,false)}"
        draggable="true" data-zstrike="${zr.strike}"
        title="Drag — or double-click — into a scratch pad">${level(zr.strike,0)}</td>
      <td class="${pc}">${call?'':level(zr.points)}</td>
      <td class="${pc}">${call?'':pct(zr.pct,2)}</td>
      <td class="${pc}">${call?'':level(zr.exact)}</td></tr>`;
  };

  /* Which releases this tab shows is the server's decision
     (`events.session_events`), not this function's: US only, ranked by what moves
     the S&P, and the session's Fed speakers folded into one chip.

     THE DOT IS THE JOURNAL'S TIER, and each chip's title says so and names the
     feed's grade beside it. The two disagree most of the time and the disagreement
     is the point: the feed grades every Fed speaker Low, level with gas storage,
     which is the ranking this strip exists to correct. Attributed rather than
     silently substituted; the Market tab still shows the feed's own view. */
  const events=oc.events_today, extra=oc.events_hidden;
  return `<div class="card zcalc">
    <div class="crow"><div><h2>0DTE calculator${infoTip(`The <b>1σ</b> rows are tinted: they are
      the expected move's own strikes, and the opening view runs outward from them.
      Rails inside the expected move exist on a high-VIX day and are collapsed, not
      dropped — <b>Show more strikes</b> has them. Double-click or drag a strike
      into a scratch pad to read it as a sold level; the coloured line in the ladder
      is where that level falls. ${esc(S.state.odte.definition)} Those are under
      <b>Trades</b> with the <b>0DTE</b> filter, and how they did against the rest of
      the book is below the ladder.`)}</h2>
      <div class="sub">Where a same-day move lands${oc.today?` for <b>${
      esc(shortDay(oc.today))}</b>`:''}, strike by strike. Index levels, not ${
      esc(BASE())}.</div></div></div>
    ${none?'':events.length?`<div class="zevents">${events.map(oe=>`<span
      class="pill zevent" title="${esc(oe.tier_says)}, by the journal's ranking. ${oc.events_ahead
        ?'Listed ahead of the feed, so the journal grades it':'The feed grades it'}
        ${esc(oe.impact)}${oe.count>1?`, the highest of the ${oe.count} releases
        this chip merges`:''}. ${oe.count>1?'First at':'At'} ${esc(oe.at)} in the
        market zone."><span class="impdot ${rankDot(oe.tier)}"
        ></span><b class="mono">${esc(oe.at)}</b>
      ${esc(oe.title)}</span>`).join('')}
      ${extra>0?`<span class="pill zevent dim2" title="US releases only, ranked by what
        moves the S&amp;P rather than by the feed's general-audience grade. The
        Market tab lists the whole day, every country, as the feed sends it."
        >+${extra} more US</span>`:''}</div>`
    /* A print at 08:30 is the most common reason a quiet tape turns into a 2% day,
       so its absence is worth stating too -- silence here would read as "not
       checked" rather than as "nothing scheduled". And a session no calendar was
       stored for says so, as the Market tab does, rather than reading as quiet. */
    :oc.events_stored?`<div class="cap zevents">No US release on the calendar for ${
      esc(shortDay(oc.today))} — a lighter tape than a print day, though nothing rules out
      an intraday headline.</div>`
    :`<div class="cap zevents">The calendar for this session is not fetched yet, so
      its releases are not known. The ${esc(jobDoes('calendar','fetches it'))}, or
      press <b>Refresh</b> on the Market tab.</div>`}
    ${none?`<div class="note"><b>Not available yet.</b> The calculator opens on the
      S&amp;P and VIX daily closes, which the ${esc(jobDoes('prices','collects'))}.
      Until then, type both readings below.</div>`
    :!Z.zat?`<div class="cap zstat">Checking the feed…</div>`
    :!oc.fresh?`<div class="note zwarn zstat"><b>Not current, so not
      shown.</b> ${esc(oc.stale_reason)}${Z.zerr?` The refresh failed:
      ${esc(Z.zerr)}`:''} Type a live reading into either field, or
      <button class="zlink" data-zretry>check again</button>.</div>`
    :`<div class="cap zstat">S&amp;P close from <b>${esc(shortDay(oc.spx_date))}</b> ·
      VIX ${oc.live?'live, ':''}as of <b>${esc(clock(oc.vix_fetched_ts))} ET</b>${
      Z.zbusy?' · checking…':''}${Z.zerr?` · the refresh failed: ${esc(Z.zerr)}`:''}</div>`}
    <div class="zfeed">
      ${field('spx','zspx','Most recent closing SPX price',
        Z.zspx,oc.spx_prev_close,oc.spx_date)}
      ${field('vix','zvix','Current VIX price',Z.zvix,oc.vix,oc.vix_date)}
    </div>
    <div class="zmove">${zm
      /* THE FIGURE STAYS, THE REASONING HIDES. What the expected move IS is a
         number a seller reads at a glance and then sizes against; why the VIX
         de-annualises by 16, what one sigma promises, and why a strike's Move %
         is not quite its rail's are each true once and then in the way. So the
         line carries the reading and the `i` carries the argument -- the idiom
         the Statistics heading already uses for the same reason. */
      ?`<span class="zk caps">expected move</span>
      <b class="zfig fig">±${pct(zm.pct,2)}</b><span class="dim2">·</span>
      <b class="zfig fig">±${level(zm.points)}</b><span class="dim">points</span>
      <span class="pill zsig">1σ</span>${infoTip(`A VIX of <b>${level(parseNumber(vix))}</b> read as one
        session — the desk's <b>÷ ${VIX_DIVISOR}</b>, not the textbook root of 252
        — is an expected move of <b>±${pct(zm.pct,2)}</b>, or
        <b>±${level(zm.points)}</b> points. That is ONE SIGMA: roughly two closes
        in three land inside it, which is a probability and not a limit. Each rail
        below is a percentage of the level resolved to the nearest listed <b>$${STRIKE_STEP}</b>
        strike, so a strike's <b>Move %</b> is the distance to the CONTRACT and
        reads a little either side of the rail that produced it.${
        /* Two dates over two figures, and why they differ (`date_gap`). */
        oc.date_gap==='session'?` The VIX is the live level of
        ${esc(shortDay(oc.vix_date))} and the S&amp;P close the last settled one, from
        ${esc(shortDay(oc.spx_date))}: the two differ until this session settles.`
        :oc.date_gap==='lag'?` The VIX is from ${esc(shortDay(oc.vix_date))} while the
        S&amp;P close is ${esc(shortDay(oc.spx_date))}; the next fetch aligns them.`
        :''}`)}`
      /* An instruction, not an explanation, so it stays on screen: there is no
         figure to hide it behind and nothing on the tab works until it is
         followed. */
      :`<span class="dim2">Enter a closing SPX level and a VIX to draw the
        ladder.</span>`}</div>
    <div class="zpads">
      ${pad('call',scratchRead(spx,Z.zcall,'call'))}
      ${pad('put',scratchRead(spx,Z.zput,'put'))}
    </div>
    ${zrows.length?`<div class="zladwrap"><table class="zlad"><thead><tr>${callHead}
      <th class="center"><button class="sortb" data-zsort
        title="Sort the strike column the other way">Strike <span class="sortg"
        >${Z.zsort==='desc'?'▼':'▲'}</span></button></th>${putHead}</tr></thead>
      <tbody>${zrows.map((zr,i)=>row(zr,marks[i])).join('')}</tbody></table>
      ${zhidden||Z.zall?`<div class="zmore"><button class="btn sm" data-zall
        >${Z.zall?'Show fewer strikes'
        :`Show ${plural(zhidden,'more strike')}`}</button></div>`:''}</div>`
    :`<div class="empty">No ladder yet — both readings above have to be
      numbers</div>`}
    ${zscore(od.history)}
  </div>
  ${odteCohorts()}`;
}

/* HOW OFTEN EACH RAIL ACTUALLY HELD, which the ladder above cannot tell you,
 * re-drawn from the stored bars by `zdte.railScores` (whose comment says why there
 * is no snapshot table). The score's one limit, bands drawn from the prior
 * session's VIX close while the ladder uses the live one, is stated on screen in
 * the note's tip. */
function zscore(history){
  const rails=railScores(history);
  if(!rails.length) return `<div class="zscore"><div class="empty">No settled
    sessions to score yet — two sessions of price bars and the rails start
    keeping a record</div></div>`;
  const sigma=rails.find((r)=>r.label===SIGMA_LABEL);
  return `<div class="zscore">
    <div class="crow"><div><h3>How often each rail held</h3>
      <div class="sub">${plural(history.length,'settled session')}, scored against what the index did next.</div>
    </div></div>
    <table class="zsc tscroll"><thead><tr><th>Rail</th><th class="n">Held</th>
      <th class="n">Of</th><th class="n">Rate</th></tr></thead>
      <tbody>${rails.map((r)=>`<tr${r.label===SIGMA_LABEL?' class="zsig-row"':''}
        ><td class="fig">${esc(r.label)}</td><td class="n">${r.held}</td>
        <td class="n">${r.tested}</td>
        <td class="n">${pct(r.rate*100,0)}</td></tr>`).join('')}</tbody></table>
    <div class="note">The 1σ held <b>${pct(sigma.rate*100,0)}</b> of
      ${plural(sigma.tested,'session')}, against the <b>≈68%</b>
      one sigma implies. A record, not a promise.${infoTip(`Each band here is
      drawn from the <b>previous</b> session's VIX close, because stored daily bars
      carry no intraday reading. The ladder above uses the <b>live</b> VIX, so
      these are the rails the last settled readings would have drawn rather than
      the exact ones this tab showed that morning. Close enough to be worth
      counting, and far enough apart to say so: the same S&amp;P close can carry a
      settled VIX of 16.33 against a 15.67 read intraday.`)}</div>
  </div>`;
}

/* 0DTE against the rest of the book, under the calculator: the journal's own
 * figures on this tab, over the whole journal rather than the Dashboard's month.
 * Both sides count closes by the Dashboard's rule and add up to its all-time
 * figures (`stats.odte_cohorts`). The position list is Trades with the 0DTE filter.
 */
function odteCohorts(){
  const od=S.state.odte;
  if(!(od.cohort.closes+od.rest.closes)) return '';
  /* A cohort of one against a cohort of eight will always show a difference in win
     rate, and it means nothing. Flagged rather than hidden, because the numbers are
     real and worth showing -- what is not real is the comparison. Ten is a
     judgement call, stated as such on screen: a defensible threshold would need a
     significance test this tool has no business claiming to run. */
  const thin=Math.min(od.cohort.closes,od.rest.closes)<10;
  const block=(label,co)=>{const pnl=signedMo(co.net_pnl), avg=signedMo(co.avg_pnl);
    return `<div class="card inner">
    <h2 class="sub3">${esc(label)}</h2>
    ${statsGrid([
      statCard('Closes',co.closes,plural(co.total_trades,'fill'),'sm'),
      statCard('Win rate',pct(co.win_rate),`${co.wins}W / ${co.losses}L`,'sm'),
      statCard('Net P&L',pnl.text,'realised, net of commission','sm '+pnl.cls),
      statCard('Avg per close',avg.text,'wins and losses together','sm '+avg.cls)])}</div>`;};
  return `<div class="card">
    <div class="crow"><div><h2>Zero days to expiration${infoTip(
      `<b>Avg per close</b> is the figure that decides whether the cohort is worth
       trading, not the win rate: a better win rate with a worse average is a losing
       strategy. That is why the rest of the book is shown beside it. A high 0DTE
       win rate means nothing on its own.
       <br><br>Counted in closes, as on the Dashboard. ${esc(S.state.close_rule)}
       ${esc(S.state.odte.definition)} Every other fill is the rest, so the two sides
       add up to the Dashboard's all-time figures.`)}</h2>
      <div class="sub">0DTE against everything else, over the whole journal. ${
      esc(S.state.odte.definition)} ${esc(ccyNote())}${provisionalBanner(od.same_session)}</div></div></div>
    ${thin?`<div class="note"><b>Too few closes to conclude anything.</b>
      ${od.cohort.closes} 0DTE against ${od.rest.closes} other.${infoTip(
      `A difference in win rate across samples this small is noise, not evidence.
       The threshold is a rule of thumb, not a significance test.`)}</div>`:''}
    <div class="duo">${block('0DTE',od.cohort)}${block('Everything else',od.rest)}</div>
  </div>`;
}

/* Fetch the S&P and VIX now and swap the reading in. */
async function zrefresh(ctx){
  if(Z.zbusy) return;
  Z.zbusy=true;
  /* A reading is answered even when the feed failed (`ok`, with its `error`);
     anything else is a refusal, which leaves the reading in hand. */
  const zr2=await api('/api/odte/refresh',{method:'POST'});
  Z.zbusy=false; Z.zat=Date.now();
  if(!zr2.ok) Z.zerr=zr2.message;
  else{
    Z.zerr=zr2.error;
    Z.refreshed={over:S.state,context:zr2.context};
  }
  ctx.draw();
}
/* Due when the tab opens, then at most once a minute. */
const zdue=()=>!!S.state&&Date.now()-Z.zat>=60000;

/* THE READING IN FORCE: what was typed, or the feed's where nothing has been.
 *
 * One function because the view and the handlers must not disagree about which
 * number is on screen. A double-click deciding "above the current level" against
 * the payload's close while the ladder was drawn around a typed one would put a
 * strike in the wrong pad, and the two rules sitting far apart is
 * exactly how that happens. */
const zread=key=>{
  const oc=zctx();
  /* A reading the server could not confirm as current is NOT offered: an empty
     field asks for a number, a stale one looks like an answer. */
  const ok=oc&&oc.fresh;
  if(key==='spx') return Z.zspx==null?zfeed(ok?oc.spx_prev_close:null):Z.zspx;
  if(key==='vix') return Z.zvix==null?zfeed(ok?oc.vix:null):Z.zvix;
  return (key==='call'?Z.zcall:Z.zput)||'';
};

/* The feed's own reading, as the two decimals a platform quotes it in.
 *
 * `toFixed`, NOT `level()`: this string goes into an <input>, which holds the bare
 * number its mask (`sanitizeLevel`) keeps, and `heal` compares it with what was
 * typed. `level` writes the reader's locale separators, which belong on screen and
 * not in a field. The stored close is a float32 from the bar feed, so it
 * arrives as 7706.02978515625: two decimals is both what the index is quoted to
 * and what keeps every rail below derived from a number the reader can see in
 * full. */
const zfeed=value=>value==null?'':Number(value).toFixed(2);

/* Set one field's state, then redraw. The fields are `data-bound`, so the render
   writes the value and the preserver leaves it there (see `preserveInputs`). */
function zfill(key,value,ctx){
  if(key==='spx') Z.zspx=value;
  else if(key==='vix') Z.zvix=value;
  else if(key==='call') Z.zcall=value;
  else Z.zput=value;
  ctx.draw();
}

/* THE BROKER COMPANION: the scratch pads in a window of their own.
 *
 * The one thing this page does that a tab cannot. A 0DTE seller works in the
 * broker's order ticket, not in a journal, and the figure they need while doing it
 * is how far the level they are about to sell sits from the close, so it goes in
 * a small always-visible window over the ticket, and the ladder stays here.
 *
 * `/companion` is its own document rather than this page in a narrow window: the
 * shell alone is a header slab, the rail of tabs and a payload fetch, none of
 * which is wanted at the companion's width, and the companion needs no payload at
 * all: the close and the two sold levels travel in its hash. It carries the
 * reader's theme for the same reason the favicon carries its own colours: it
 * renders outside this page, where nothing here reaches it.
 *
 * ONE WINDOW, REUSED. Named, so a second click focuses the window already floating
 * over the broker instead of opening another, and `noopener` is deliberately
 * absent: `companionPost` needs the handle to keep the floating figures in step
 * with what is typed here. Same origin both ways, and the message is the three
 * levels and the theme (`companionLevels`).
 */
function companionLevels(){
  return {spx:zread('spx'),call:Z.zcall||'',put:Z.zput||'',theme:S.theme||THEMES[0][0]};
}
function companionUrl(){
  return '/companion#'+companionHash(companionLevels(),THEMES[0][0]);
}
function openCompanion(){
  if(Z.zpop&&!Z.zpop.closed){
    /* Already floating: post the current figures into it and bring it forward,
       rather than reloading a window the reader has already positioned. */
    companionPost();
    Z.zpop.focus();
    return;
  }
  /* A first size: the companion fits its content once drawn. */
  Z.zpop=window.open(companionUrl(),'bitacora-companion','width=330,height=392');
}
/* Called from `draw()`, so the floating pad follows every keystroke here and the
   two surfaces cannot show different levels. A no-op until a window exists, and
   after the reader closes one. */
function companionPost(){
  if(!Z.zpop||Z.zpop.closed) return;
  Z.zpop.postMessage(companionLevels(),location.origin);
}

export const odteView={tab:'odte',label:'0DTE',rail:'odte',
  icon:'M6 3h12v18H6z M9 7h6 M9 11h1 M14 11h1 M9 15h1 M14 15h1',render:odte,
  preserve:()=>['zspx','zvix','zcall','zput'],
  /* THE CALCULATOR'S TYPED FIELDS RIDE IN THE HASH, like the tab and the filter,
     and for the same two reasons: a reload lands on the view you left, and a link
     carries it -- "the ladder around 7706 with my short call at 7780" is a thing
     worth sending to yourself, and the four fields are the whole of it. */
  url:{
    read(hs){
      /* Run through the mask the keystroke handler uses, because a hash is
         hand-editable: `#spx=seven` would otherwise sit in the address bar
         describing a ladder the page cannot draw. An empty result reads as null
         (the feed's reading stands) rather than as a cleared field, since a URL
         carrying `spx=` was not a reader clearing anything. */
      const typed=key=>{
        const raw=sanitizeLevel(hs.get(key)||'',{grouped:key!=='vix'});
        return raw===''?null:raw;
      };
      Z.zspx=typed('spx');Z.zvix=typed('vix');
      Z.zcall=typed('call');Z.zput=typed('put');
      Z.zall=hs.get('strikes')==='all';
      Z.zsort=hs.get('strikesort')==='desc'?'desc':'asc';
    },
    /* Only what was TYPED, and only while it differs from the feed (see `heal`), so
       this writes an override and never a restatement of what the server sent.
       The two view switches leave their defaults out of the URL. */
    write(hs){
      if(Z.zspx!=null) hs.set('spx',Z.zspx);
      if(Z.zvix!=null) hs.set('vix',Z.zvix);
      if(Z.zcall!=null) hs.set('call',Z.zcall);
      if(Z.zput!=null) hs.set('put',Z.zput);
      if(Z.zall) hs.set('strikes','all');
      if(Z.zsort==='desc') hs.set('strikesort','desc');
    },
    /* A typed reading that AGREES with the feed is not an override, so it heals
       out of the URL. Nothing moves on screen when it does: the field falls back
       to the payload's reading, which is the number that was just typed. Compared
       as the STRING the field would hold without an override, the feed's reading
       at two decimals -- not the stored float, which no reader can retype
       (7706.02978515625). */
    heal(){
      const oc=zctx();
      if(!oc||!oc.fresh) return;
      if(Z.zspx===zfeed(oc.spx_prev_close)) Z.zspx=null;
      if(Z.zvix===zfeed(oc.vix)) Z.zvix=null;
    },
  },
  /* After the render, so a floating Broker Companion shows the level that is on
     screen here rather than the one that was. */
  bind:companionPost,
  polls:[{due:zdue,run:zrefresh}],
  /* Typing, a strike moved into a pad, a reset and the ladder's two switches are
     PURE REDRAWS: the ladder is four typed fields and a payload already in hand,
     which is why typing can afford to redraw on every keystroke. */
  actions:{
    input:{'data-zread':(el,ev,ctx)=>{
      /* Masked as it is typed, not validated on blur: a stray letter has to be
         refused at the moment it would otherwise blank the ladder. The caret then
         goes back where it was, less whatever the mask removed -- without that,
         typing into the middle of a number jumps the cursor to the end. */
      const key=el.dataset.zread, was=el.value, clean=sanitizeLevel(was,{grouped:key!=='vix'});
      if(clean!==was){
        const at=Math.max(0,(el.selectionStart||clean.length)-(was.length-clean.length));
        el.value=clean;
        el.setSelectionRange(at,at);
      }
      zfill(key,clean,ctx);
    }},
    /* A strike dragged from the ladder lands in a PAD, never in a reading: the two
       readings are what the ladder is drawn from, and dropping one of its own rows
       back into them would be a loop with no meaning. */
    dragover:{'data-zread':(el,ev)=>{if(PADS.includes(el.dataset.zread)) ev.preventDefault();}},
    drop:{'data-zread':(el,ev,ctx)=>{
      if(!PADS.includes(el.dataset.zread)) return;
      ev.preventDefault();
      const text=ev.dataTransfer.getData('text/plain');
      if(text) zfill(el.dataset.zread,sanitizeLevel(text,{grouped:true}),ctx);
    }},
    /* Two ways to move a strike into a pad, because the mouse gesture people reach
       for differs: drag when the target is in sight, double-click when it is not.
       Which pad is decided by the SIDE the strike is on, not by which pad is empty --
       a level below the market is a put whatever the reader has typed so far. */
    dragstart:{'data-zstrike':(el,ev)=>{
      ev.dataTransfer.setData('text/plain',el.dataset.zstrike);
    }},
    dblclick:{'data-zstrike':(el,ev,ctx)=>{
      const at=parseNumber(el.dataset.zstrike), close=parseNumber(zread('spx'));
      if(at==null||close==null||at===close) return;
      zfill(at>close?'call':'put',String(at),ctx);
    }},
    click:{
      'data-zretry':(el,ev,ctx)=>{Z.zat=0; zrefresh(ctx);},
      'data-zreset':(el,ev,ctx)=>zfill(el.dataset.zreset,null,ctx),
      'data-zsort':(el,ev,ctx)=>{Z.zsort=Z.zsort==='desc'?'asc':'desc'; ctx.draw();},
      'data-zall':(el,ev,ctx)=>{Z.zall=!Z.zall; ctx.draw();},
      'data-zpop':()=>openCompanion(),
    },
  }};
/* The two fields a strike can be dropped into. */
const PADS=['call','put'];

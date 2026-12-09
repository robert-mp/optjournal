/* The Portfolio destination's two leaves: Holdings (the option book, grouped by
   the open position each row belongs to, and the allocation above it) and
   Portfolio (net liquidation against the money put in). */

import {columns, dayLabel, esc, infoTip, money, monthLabel, openedDay, pct, shortDay, sideHue,
  signedNum, statCard, statsGrid}
  from './format.js';
import {R, REPLAY_ACTIONS, REPLAY_FIELDS, bindReplayControls, replayPanel, toggleReplay}
  from './replay-view.js';
import {legendKey} from './chart.js';
import {contractChips, lineFrame} from './components.js';
import {DISP, S, cash, moneyOf, signedCash, signedMo} from './state.js';

/* ------------------------------------------------ positions */
export function positions(){
  const ps=S.state.positions;
  /* Each record short of complete that a row shows, in the server's words. */
  const marked=Object.entries(S.state.history.records).filter(([word])=>
    ps.some(pos=>pos.record===word));
  const bk=S.state.book, bv=signedMo(bk.value);
  /* Snapshot rows grouped by the replay each opens, which is the card's that
     holds its position's newest episode where one does (`holdings`, the home
     category's cards unscoped, since the trade type does not drive this tab):
     an open card, or one the fills have closed since the snapshot, as the server
     says. So the strangle is one position with two contract rows beneath it,
     and clicking either leg opens one chart showing both strikes. A row no card
     holds (a snapshot-only contract from before the archive) opens a replay of
     its own and groups under its own heading rather than being forced into a
     strategy story the data cannot back. */
  const held={};
  S.state.holdings.forEach(lc=>held[lc.anchor]=lc);
  const buckets=[]; const seen={};
  ps.forEach(pos=>{
    const key=pos.replay_key;
    if(!seen[key]){seen[key]={lc:held[key],rows:[]};buckets.push(seen[key]);}
    seen[key].rows.push(pos);
  });
  /* Which row OWNS the open panel, when several share one replay, as a strangle's
     two legs do, so the chart is drawn once. The FIRST row in table order claims
     it, which is also the one whose subtotal the reader is reading down from. */
  const owner={};
  ps.forEach(pos=>{owner[pos.replay_key]??=pos.position_key;});
  const lead=`<tr><th>contract</th><th>side</th><th class="n">qty</th>
      <th class="n">mark</th>`, rest=`<th class="n">value</th><th class="n">cost basis</th>
      <th class="n">unrealised</th><th>price ccy</th><th>record</th></tr>`;
  /* Cost basis is the snapshot row's, which every position carries. A row fills
     have closed since the snapshot says so beside its record, unless its card's
     heading already says it of every row. */
  const row=pos=>{const key=pos.replay_key;
    const shown=R.replay===key&&owner[key]===pos.position_key;
    const closed=!pos.held&&held[key]?.held!==false;
    const qty=signedNum(pos.position,0), un=signedMo(pos.unrealized);
    /* A tab stop and Enter/Space, like a Trades row. No button role: it
       would take the row out of the table for a screen reader, and a row that
       opens a panel beneath it is what `aria-expanded` on a row already says. */
    return `<tr class="rk" data-replay="${esc(key)}" tabindex="0"
      aria-expanded="${shown?'true':'false'}"><td>${contractChips(pos)}</td>
    <td class="side ${sideHue(pos.side)}">${esc(pos.side)}</td>
    <td class="n ${qty.cls}">${qty.text}</td>
    <td class="n">${money(pos.mark_price,pos.currency)}</td>
    <td class="n">${moneyOf(pos.value)}</td>
    <td class="n">${moneyOf(pos.cost_basis)}</td>
    <td class="n ${un.cls}">${un.text}</td>
    <td class="dim">${esc(pos.currency)}</td>
    <td class="dim2">${esc(pos.record)}${closed?' · closed since the snapshot':''}</td>
  </tr>${shown?`<tr class="rpanel"><td colspan="${columns(lead+rest)}">${
    replayPanel(S.state.replays[key],'Unrealised',
      `<b class="${un.cls}">${un.text}</b>`)}</td></tr>`:''}`;};
  const grpRow=bkt=>{
    const label=bkt.lc?`${bkt.lc.underlying||''} · ${bkt.lc.label}, ${bkt.lc.held?
      `opened ${openedDay(bkt.lc.opened_at)}`:'closed since the snapshot'}`
      :'Ungrouped (no opening fill in the archive)';
    /* A position's own value where no card claims it, as its row has. */
    const sub=signedMo(bkt.lc?bkt.lc.value:bkt.rows[0].value);
    /* The subtotal sums `value`, so it sits in the `value` column. The label
       spans the header's columns left of it (`lead`) and an empty cell the rest,
       both counted off the header, so a column added on either side keeps the
       subtotal under `value`. */
    return `<tr class="trgrp"><td colspan="${columns(lead)}" class="dim">${esc(label)}</td>
      <td class="n ${sub.cls}">${sub.text}</td>
      <td colspan="${columns(rest)-1}"></td></tr>${bkt.rows.map(row).join('')}`;};
  return allocationCard()+`<div class="card">
    <div class="crow"><div><h2>Option book${infoTip(
      `A position snapshot is the only cost-basis source for anything opened before
       the archive starts, which is why this panel is dated rather than live.
       <br><br>Rows are grouped by the strategy each position was opened as.`)}</h2>
      <div class="sub">From the ${esc(bk.as_of?shortDay(bk.as_of):'latest')} snapshot.</div></div>
      <div class="pills"><span class="pill">book value
        <b class="${bv.cls}">${bv.text}</b></span></div></div>
    ${ps.length?`<table class="tscroll"><thead>${lead}${rest}</thead><tbody>
      ${buckets.map(grpRow).join('')}</tbody></table>`:'<div class="empty">No open options</div>'}
    ${marked.length?`<div class="note">${marked.map(([word,means])=>
      `A position marked <b>${esc(word)}</b> ${esc(means)}`).join(' ')}</div>`:''}
  </div>`;
}

/* How much of the account rides on each name. Stocks are here and the option
   book below is not all of it, which is why this card leads the tab: a TSLA put
   reads differently beside the TSLA shares it is written against. The bar is the
   share's size on a fixed 0-100% scale, drawn in SVG units so no style is set. */
function allocationCard(){
  const al=S.state.allocation;
  if(!al.rows.length) return '';
  const bar=share=>share==null?'':`<svg class="abar" viewBox="0 0 100 6"
    preserveAspectRatio="none" aria-hidden="true"><rect class="abtrack" x="0" y="0"
    width="100" height="6"/><rect class="abfill${share<0?' neg':''}" x="0" y="0"
    width="${Math.min(100,Math.abs(share)*100).toFixed(2)}" height="6"/></svg>`;
  const line=(name,stock,opts,net,share)=>{
    const st=signedCash(stock), op=signedCash(opts), nt=signedCash(net);
    return `<tr><td class="mono">${esc(name)}</td>
    <td class="n ${st.cls}">${stock==null?'':stock?st.text:'—'}</td>
    <td class="n ${op.cls}">${opts==null?'':opts?op.text:'—'}</td>
    <td class="n ${nt.cls}">${nt.text}</td>
    <td class="n">${share==null?'—':pct(share*100)}</td><td class="abcell">${bar(share)}</td></tr>`;};
  return `<div class="card">
    <div class="crow"><div><h2>Allocation${infoTip(
      `Each stock, and the underlying each option is written on, as a share of net
       liquidation. A short option is money the account owes back, so its share is
       negative. The rows, cash and anything else IBKR counts (accruals, bonds,
       funds) sum to net liquidation.`)}</h2>
      <div class="sub">From the ${esc(shortDay(al.as_of))} snapshot.</div></div>
      ${al.nav!=null?`<div class="pills"><span class="pill">net liquidation
        <b>${cash(al.nav)}</b></span></div>`:''}</div>
    <table class="alloc tscroll"><thead><tr><th>holding</th><th class="n">stock</th>
      <th class="n">options</th><th class="n">net</th><th class="n">share</th><th></th>
      </tr></thead><tbody>
      ${al.rows.map(ar=>line(ar.holding,ar.stock,ar.options,ar.net,ar.share)).join('')}
      ${al.cash!=null?line('Cash',null,null,al.cash,al.cash_share):''}
      ${al.other!=null?line('Accruals and other',null,null,al.other,al.other_share):''}
    </tbody></table>
  </div>`;
}

/* ------------------------------------------------ portfolio */
/* WHAT THE ACCOUNT IS WORTH, AND HOW MUCH OF THAT IT EARNED. Two lines rather than
   one, because a net-liquidation curve alone reads every deposit as a gain: on an
   account funded month by month it climbs whether the trading worked or not. The
   dashed line is what was PUT IN -- the first reported value plus every deposit
   since -- and the shaded gap between them is the account's own result, which is
   the one figure here a reader cannot get from the broker's balance at a glance.

   Every value is the broker's reported net liquidation (`nav.portfolio_data`
   says why it cannot be derived), so this tab adds arithmetic only where the
   deposits come in, and the monthly gains sum to the headline gain by
   construction. */
export function portfolio(){
  const pf=S.state.portfolio;
  const ptot=pf.total;
  if(!ptot) return `<div class="card"><div class="empty">No account value yet — net
    liquidation arrives with the statements' equity summary section</div></div>`;
  const shown=(v,pmo)=>pmo.nav?pct(v/pmo.nav*100,0):'—';
  /* The broker's total can hold things this split does not name (bonds, funds,
     accruals). The column appears only where it is ever non-trivial, so an account
     with none of them is not handed a column of dashes. */
  const other=pf.months.some(pmo=>Math.abs(pmo.other)>=1);
  const line=pmo=>{const gain=signedCash(pmo.gain);
    return `<tr><td>${esc(monthLabel(pmo.month))}</td>
    <td class="n">${cash(pmo.nav)}</td>
    <td class="n">${pmo.deposits?cash(pmo.deposits):'—'}</td>
    <td class="n ${gain.cls}">${gain.text}</td>
    <td class="n">${cash(pmo.cash)} <span class="dim">${shown(pmo.cash,pmo)}</span></td>
    <td class="n">${cash(pmo.stock)} <span class="dim">${shown(pmo.stock,pmo)}</span></td>
    <td class="n">${cash(pmo.options)} <span class="dim">${
      shown(pmo.options,pmo)}</span></td>
    ${other?`<td class="n">${cash(pmo.other)}</td>`:''}</tr>`;};
  return `<div class="card">
    <div class="crow"><div><h2>Portfolio${infoTip(
      `<b>Net liquidation</b> is the broker's own reported value of the account.
       <b>Put in</b> is its first reported value plus every deposit since, less
       withdrawals. The gap between them is what the account earned or lost, so a
       deposit moves both lines and changes nothing about the result.
       <br><br>Only cash counts as money put in. Shares transferred in from
       another broker are not ingested, so a transfer would read as a gain.`)}</h2>
      <div class="sub">${esc(dayLabel(ptot.start,true))} to
        ${esc(dayLabel(ptot.end,true))}, in ${esc(DISP())}.</div></div></div>
    ${statsGrid([
      statCard('Net liquidation',cash(ptot.nav),`As reported for ${shortDay(ptot.end)}.`),
      statCard('Put in',cash(ptot.put_in),
        `${cash(ptot.start_nav)} on ${shortDay(ptot.start)}, plus ${cash(ptot.deposits)} deposited since.`),
      statCard('Market result',signedCash(ptot.gain).text,
        'Net liquidation less the money put in.',signedCash(ptot.gain).cls)])}
    ${navChart(pf.days)}
  </div>
  <div class="card">
    <div class="crow"><div><h2>Month by month${infoTip(
      `<b>Result</b> is the change in net liquidation that deposits do not explain.
       It is marked to market, so it moves with open positions as well as closed
       ones: a stock or an option that lost value this month counts here whether or
       not it was sold. The Dashboard's P&amp;L counts only what IBKR realised on
       fills, so the two differ whenever something is still open.
       <br><br><b>Cash, stock and options</b> are what each held on the month's last
       session, not gains. <b>Options</b> is the value of the open contracts: long
       ones are worth something to the account, short ones are owed back, so it is
       negative when the short premium outweighs the long.`)}</h2>
      <div class="sub">Each month at its last reported session. Result includes
        open positions; cash, stock and options are holdings, not gains.</div></div></div>
    <table class="pmon tscroll"><thead><tr><th>month</th><th class="n">net liq</th>
      <th class="n">deposits</th><th class="n">result</th><th class="n">cash</th>
      <th class="n">stock</th><th class="n">options value</th>${
      other?'<th class="n">other</th>':''}</tr></thead>
      <tbody>${[...pf.months].reverse().map(line).join('')}</tbody></table>
  </div>`;
}

/* The two lines and the gap between them, in `lineFrame`'s box. */
function navChart(days){
  if(days.length<2) return '';
  const {sx,sy,svg}=lineFrame(days.map(pday=>pday.day),
    days.flatMap(pday=>[pday.nav,pday.put_in]),0.08,
    'Net liquidation against the money put in');
  const at=(pday,i,key)=>`${sx(i).toFixed(1)},${sy(pday[key]).toFixed(1)}`;
  const path=key=>days.map((pday,i)=>`${i?'L':'M'}${at(pday,i,key)}`).join('');
  /* The gap as one closed shape: along net liquidation, back along what was put
     in. It crosses itself where the result changes sign, which fills correctly
     under the default nonzero rule and needs no crossing points found. */
  const gap=path('nav')+days.map((pday,i)=>`L${at(pday,i,'put_in')}`).reverse().join('')+'Z';
  return svg(`<path class="pgap" d="${gap}"/>
    <path class="pput" d="${path('put_in')}" fill="none"/>
    <path class="pnav" d="${path('nav')}" fill="none"/>`)
  +`<div class="plegend"><span>${legendKey('pnav')}net liquidation</span>
    <span>${legendKey('pput')}put in</span></div>`;
}

export const portfolioView={tab:'portfolio',label:'Portfolio',rail:'portfolio',
  icon:'M3 8h18v12H3z M9 8V5h6v3 M3 13h18',render:portfolio};
/* Keyed `positions` though labelled Holdings, so `#tab=positions` links land
   on it. */
export const positionsView={tab:'positions',label:'Holdings',rail:'portfolio',render:positions,
  bind:bindReplayControls,preserve:()=>REPLAY_FIELDS,
  actions:{...REPLAY_ACTIONS,press:{...REPLAY_ACTIONS.press,'data-replay':toggleReplay}}};

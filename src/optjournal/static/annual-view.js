/* The Annual tab: every year side by side, and the months of the period under
   them, each row the period row the Dashboard's figures extend. */

import {provisionalBanner} from './components.js';
import {columns, esc, infoTip, monthLabel, pct} from './format.js';
import {S, ccyNote, moneyOf, signedMo} from './state.js';

/* The Annual and Month tables print the same stats payload through one header
   and one row builder. Two copies of a column ORDER is the dangerous kind: swap
   two <th>s in one table and every figure below them still renders, just under
   the wrong heading, which no test and no glance catches.

   `wide` adds the avg pair to both the header and the row together, which is
   what makes them impossible to disagree about. */
const statsHead=(first,wide)=>`<tr><th>${first}</th><th class="n">fills</th>
  <th class="n">orders</th><th class="n">closes</th>
  <th class="n">W</th>
  <th class="n">L</th><th class="n">win rate</th><th class="n">net P&amp;L</th>
  ${wide?`<th class="n">avg win</th><th class="n">avg loss</th>`:''}
  <th class="n">commission</th><th class="n">green/red</th></tr>`;

function statsRow(s,{label,wide=false,klass=''}={}){
  const pnl=signedMo(s.net_pnl);
  return `<tr${klass?` class="${klass}"`:''}>
  <td class="mono">${esc(label)}</td>
  <td class="n">${s.total_trades}</td>
  <td class="n">${s.orders}</td>
  <td class="n">${s.closes}</td>
  <td class="n pos">${s.wins}</td>
  <td class="n neg">${s.losses}</td>
  <td class="n">${pct(s.win_rate)}</td>
  <td class="n ${pnl.cls}">${pnl.text}</td>
  ${wide?`<td class="n">${s.avg_win==null?'—':moneyOf(s.avg_win)}</td>
  <td class="n">${s.avg_loss==null?'—':moneyOf(s.avg_loss)}</td>`:''}
  <td class="n">${moneyOf(s.commissions)}</td>
  <td class="n"><span class="pos">${s.green_days}</span>/<span
    class="neg">${s.red_days}</span></td></tr>`; }

export function annual(){
  const yrs=S.state.annual, tot=S.state.annual_total;
  if(!yrs.length) return `<div class="card"><div class="empty">No trades to summarise</div></div>`;
  /* Every row is the period row the Dashboard's figures extend
     (`stats.period_data`), built by the same summations over a year-wide period
     rather than a parallel aggregation. The total row is `annual_total`, computed independently of the
     years -- so if they ever stop accounting for everything the discrepancy is
     on screen. Not the Dashboard's all-time `stats`: that one follows the Trade
     Types filter, which this tab does not show, and using it would make the
     total shrink below the sum of its own rows whenever the filter is on. */
  let best=yrs[0];
  yrs.forEach(s=>{if(s.net_pnl.base>best.net_pnl.base)best=s;});
  const bestPnl=signedMo(best.net_pnl);
  const row=(s,klass,label)=>statsRow(s,{label:label||s.month, wide:true, klass:klass||''});
  return `<div class="card">
    <div class="crow"><div><h2>Year by year${infoTip(
      `A close counts in the year IBKR booked it, the same rule the month selector
       uses, so a position opened in December and closed in January is a January
       outcome.
       <br><br><b>fills</b> counts executions: an order filled in two parts is two
       fills but one outcome.
       <br><b>closes</b>: ${esc(S.state.close_rule)} W, L and win rate
       measure closes, so every leg of a spread and every leg of a roll is its own
       W or L, which is what a broker trade log shows. <b>net P&amp;L</b> is what
       IBKR booked on the year's fills, and the year's closes sum to it.
       <br><br>A year that traded without deciding anything shows no rate rather
       than 0%.`)}</h2>
      <div class="sub">${esc(ccyNote())}${provisionalBanner(tot.same_session)}</div></div>
      <div class="pills">
        <span class="pill">years <b>${yrs.length}</b></span>
        ${yrs.length>1?`<span class="pill">best <b>${esc(best.month)}</b>
          <b class="${bestPnl.cls}">${bestPnl.text}</b></span>`:''}
      </div></div>
    <table class="tscroll"><thead>${statsHead('year',true)}</thead><tbody>
      ${yrs.map(s=>row(s)).join('')}
      ${row(tot,'trgrp','all time')}
    </tbody></table>
    ${monthlyTable()}
  </div>`;
}

function monthlyTable(){
  /* Each row is `month_stats` for one month, the call the month selector makes,
     so with no trade-type filter on, the Dashboard's March is this table's March.
     Deliberately does not repeat the year totals: they are in the table directly
     above, which is what makes the month rows checkable against them. */
  const mons=S.state.monthly;
  if(mons.length<2) return '';
  const head=statsHead('month',false);
  let year=null; const out=[];
  mons.forEach(s=>{
    const y=String(s.month).slice(0,4);
    if(y!==year){year=y;
      out.push(`<tr class="trgrp"><td class="mono dim" colspan="${columns(head)}">${esc(y)}</td></tr>`);}
    out.push(statsRow(s,{label:monthLabel(s.month)}));
  });
  return `<h2 class="sub3">Month by month</h2>
    <div class="note">Grouped by year, so the rows above add up to these.</div>
    <table class="tscroll"><thead>${head}</thead>
      <tbody>${out.join('')}</tbody></table>`;
}

/* The first leaf of Analysis, so it names the destination: the years side by
   side, what the broker cost and the write-ups, the look back over the whole
   journal. */
export const annualView={tab:'annual',label:'Annual',rail:'analysis',railLabel:'Analysis',
  icon:'M4 20h16 M7 20v-5 M12 20V8 M17 20v-9',render:annual};

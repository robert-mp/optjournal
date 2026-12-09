/* What more than one tab draws: a fill's leg, a contract's cells, the mark on a
   figure the journal estimated and the sentence saying so, and the frame both
   money charts draw in. Here, so no tab imports another to draw a row. */

import {domain, niceTicks, scales, tickDigits} from './chart.js';
import {actLabel, dayLabel, esc, money, rightClass, sideHue, strike} from './format.js';
import {cash, conv, signedMo, unconv} from './state.js';

/* Same-session P&L, priced by the journal from the fills: marked wherever it is
   shown, since it reads as final otherwise (trades.pnl_estimated). */
const EST_WHY="Estimated from your fills; the next statement replaces it.";
export const estMark=on=>on?`<span class="approx" title="${EST_WHY}">≈</span>`:'';

/* SAYS SO WHEN A FIGURE CONTAINS AN ESTIMATE, in the caption of the Dashboard,
   Annual, the 0DTE cohorts and the Journal review: `says` is the server's sentence
   over the fills that card's own figures are made of, null when none of them is
   same-session, so a card holding no estimate says nothing.

   Every other figure this journal reports is broker-stated, save the AutoFX markup
   the Costs tab shows as a range, and modelled numbers are quarantined so none
   can reach a card.
   Same-session fills are the named exception: a Trade Confirmation carries no FX
   rate, so their base-currency figures are converted at a live rate fetched at
   ingest, and no realised P&L either, so a close's is replayed FIFO from the
   fills (estimate.fifo_realized). The exception is only defensible if the page
   admits it, which is what this is, in the server's words (`stored.provisional`). */
export function provisionalBanner(says){
  return says?` <b class="warn2">${esc(says.count)}</b>. ${esc(says.means)}`:'';
}

/* THE CONTRACT AS CELLS, on a fill's leg and on a Holdings row: expiry, strike,
   right, each in its own chip, the reference app's shape. Run together as
   `NVDA 140P 2026-03-20` the three read as one token, and the part a reader
   scans for (which strike, which month) sits mid-string. Two departures, both on
   purpose. The expiry keeps its year, because a LEAP two years out would
   otherwise read as this year's. And the quantity stays in its own column rather
   than joining the chips: it is already beside the BTO/STO badge, and a second
   copy is a second place to disagree. A stock leg has no strike or expiry, so it
   gets the symbol and no chips. */
export function contractChips(ctr){
  const K=(ctr.put_call||'').toUpperCase();
  return `<span class="kchips"><span class="mono" data-symbol>${esc(ctr.underlying)}</span>${
    ctr.strike!=null&&ctr.expiry?`<span class="kchip">${esc(dayLabel(ctr.expiry,true))}</span>
      <span class="kchip kstrike fig">${strike(ctr.strike)}</span>${
      K?`<span class="kchip ${rightClass(K)}">${esc(K)}</span>`:''}`:''}</span>`;
}
export function legRow(l,extra=''){
  /* One fill line, shared by the Trades cards and the calendar drill-down, so a
     leg reads the same wherever it appears. `extra` is where they differ: the
     drill-down puts the strategy label between contract and quantity, because
     there the leg sits outside its strategy card; the Trades card, already under
     its strategy header, passes nothing. */
  /* The last figure is the cash the fill moved, signed but in the text colour:
     green and red mean P&L on this page, and a sold put's premium in green
     beside "Realised —" would read as a profit. */
  return `<div class="leg">
    <span class="act mono ${sideHue(l.buy_sell)}">${esc(actLabel(l))}</span>
    ${contractChips(l)}
    ${extra}
    <span class="fig dim">×${Math.abs(l.quantity)}</span>
    <span class="fig" title="fill price, always in the contract's own currency"
      >${money(l.avg_price,l.currency)}</span>
    <span class="fig" title="cash in or out on the fill: premium, not profit">${
      signedMo(l.money.proceeds).text}</span>
  </div>`;
}

/* A money axis's gridlines and labels, from `x0` to `x1` over a base-currency
   scale `sy`. ROUND TICKS (`niceTicks`), CHOSEN IN DISPLAY SPACE: picked from the
   CONVERTED domain, then mapped back through `unconv` to position them. Choosing
   them in base and labelling with `cash` would round the wrong quantity: a round
   €500 tick renders as an unround dollar figure under a USD toggle. Rounding has
   to happen in the space the reader is actually reading.

   `cash`, not `num`, for the label: the values are base-currency, and `cash`
   restates them into the display currency the reader chose. The plotted SHAPE
   is unaffected either way, since conv() is a uniform scale factor and cancels
   out of sy()'s normalisation. */
function yTicks(lo,hi,sy,x0,x1){
  const ticks=niceTicks(conv(lo),conv(hi)), digits=tickDigits(ticks);
  return ticks.map(dv=>{
    const v=unconv(dv), y=sy(v).toFixed(1);
    return `<line class="grid" x1="${x0}" y1="${y}" x2="${x1}" y2="${y}"/>
     <text class="axis fig" x="${x0-8}" y="${(sy(v)+3.5).toFixed(1)}"
       text-anchor="end">${cash(v,digits)}</text>`;
  }).join('');
}
/* The box both money charts draw in.

   W IS THE WIDTH THE CARD GETS (about 1400px), and the SVG scales UNIFORMLY:
     `.chart` sets no width and the SVG is `xMidYMid meet`, so the viewBox's own
     ratio governs. A narrower viewBox stretched to the card's width would draw
     every glyph wider than tall and land strokes on fractional pixels.

     PL leaves room for a tick label carrying a currency symbol as well as
     digits; at 54px "€4,138" overlaps the plot area. */
export const CHART={W:1400,H:230,PL:76,PR:18,PT:16,PB:28};

/* One money chart's frame: the box, the axis, and the first and last session
   under it, sessions evenly spaced rather than on a calendar axis. Shared by the
   performance curve and the Portfolio's two lines, which sit in the same kind of
   card, so the reader does not re-learn the scale between tabs. `values` set the
   domain, padded by `pad` of their range, and `name` is what a screen reader
   says the chart is. Returns the two scales and `svg`, which wraps the series
   drawn with them. */
export function lineFrame(days,values,pad,name){
  if(!name) throw new Error('lineFrame needs the name a screen reader says');
  const {W,H,PL,PR,PT,PB}=CHART, n=days.length;
  const {lo,hi,span}=domain(values,pad);
  const {xAt:sx,yOf:sy}=scales(n,{lo,span},{left:PL,top:PT,width:W-PL-PR,height:H-PT-PB});
  /* The year appears only when the span crosses one, decided from the data rather
     than always shown or always hidden: on a two-week chart "'26" twice is noise,
     and on one running from December into January its absence makes the axis lie
     about the order of its own ends. */
  const spansYears=String(days[0]).slice(0,4)!==String(days[n-1]).slice(0,4);
  const label=(i,anchor)=>`<text class="axis fig" x="${sx(i).toFixed(1)}" y="${H-9}"
      text-anchor="${anchor}">${esc(dayLabel(days[i],spansYears))}</text>`;
  return {sx,sy,svg:series=>`<svg class="chart" width="${W}" viewBox="0 0 ${W} ${H}"
    preserveAspectRatio="xMidYMid meet" role="img" aria-label="${esc(name)}">
    ${yTicks(lo,hi,sy,PL,W-PR)}${series}${label(0,'start')}${n>1?label(n-1,'end'):''}
  </svg>`};
}

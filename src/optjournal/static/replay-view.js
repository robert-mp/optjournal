/* The replay panel, on a Trades card or under a Holdings row: the chart, its
   scrubber and playback, the event strip under it and the card over it where
   playback halts. Its geometry is replay.js's; this file draws it and moves it in
   place. */
import {domain, legendKey, niceTicks, scales, tickDigits} from './chart.js';
import {
  MIN_POINTS, bandEdges, barsPerMs, deltaDomain, deltaOf, deltaSegments, frameAt, horizons,
  nextStop, reachedEvents, plotGeometry, ruleExit, ruleLevels, sessionBreaks, sessionClock,
  strikeSpan, whatIfAt, whatIfPoints,
} from './replay.js';
import {actLabel, clock, esc, etDay, infoTip, money, num, openedDay, plural, rightClass, sideHue,
  signedMoney, stamp, strike} from './format.js';
import {amountOf, jobDoes, moneyOf, signedMo} from './state.js';

/* The panel the last draw mounted, or null: one replay is open at a time (`R`).
   It owns its playback loop, where the loop stands and the elements it moves,
   found inside its own root, so a redraw hands a playing loop to the panel drawn
   for the same replay. Everything else on this page redraws wholesale on
   interaction, which is right for a click and wrong for a continuous drag. */
let panel=null;
/* What the panel just drawn plots: written with its markup, read when the draw
   mounts it. */
let drawn=null;

/* Wall-clock a whole replay takes at 1x, whatever its length -- the constant the
   speed control is a multiplier OF. What a reader asks for is "watch this trade",
   so the duration is the thing to fix and the bars-per-second is what follows;
   see barsPerMs. 20s is long enough to follow a 24-bar strangle bar by bar and
   short enough that 10x (2s) is still a glance rather than a jump. */
const REPLAY_SECONDS=20;

/* An instant as the panel prints every one, on the exchange's clock: the span's
   entry and exit, and each event's. */
const etStamp=ts=>`${etDay(ts)} ${clock(ts)}`;

/* ------------------------------------------------------------ what if I held?

   A closed card's replay can draw what holding on past the exit would have done
   (`replay.WhatIfData`), when the reader asks: one toggle, and three ways to ask.
   HOLD to a horizon, DRAG the exit along the bars, or apply an exit RULE from the
   entry. Every figure it draws is HYPOTHETICAL: marked ≈ and boxed dashed, with
   where its mark came from beside it, and the realised figure the broker stated
   stays in a solid box of its own, never added to one.

   What the reader asked lives here, the page's own as `R` is: on or off, the tool,
   the horizon, where the dragged exit stands, and the exit rule last typed for each
   kind of trade, so the next trade of that kind opens with it. Not in the hash,
   for the reason the scrubber's position is not: it is an inspection inside the
   open panel, not which panel is open; and not in browser storage, which this page
   keeps nothing in. So it lasts as long as the page does. */
export const HY={on:false,tool:'hold',horizon:'3d',drag:null,
  rules:{days:{target:'50',stop:'2',days:'21',check:'daily'},
    odte:{target:'50',stop:'2',clock:'15:00'}}};

/* The P&L pane's box under the price, in the chart's viewBox units, and the
   chart's height with it. */
const HY_TOP=274, HY_PANE=136, HY_H=HY_TOP+HY_PANE+30;

/* The rule a what-if reads its levels by: a 0DTE's own, whose time stop is a
   clock time on its session, or every other trade's, whose is days held. */
const ruleKind=wf=>wf.odte?'odte':'days';

/* The what-if as drawn now, or null when it is not: the horizon held to, the bars
   it reads to there, the chart's points through them, and where the dragged exit
   and the rule stand. DRAG and RULE read to the furthest horizon the series
   reaches, a week or the settlement; HOLD to the one picked, or the furthest
   short of it. */
function whatIfView(rp){
  const wf=HY.on&&rp.whatif;
  if(!wf||rp.points.length<MIN_POINTS) return null;
  const hz=horizons(wf), reach=hz.filter(h=>h.end!=null);
  const pick=HY.tool!=='hold'?null:reach.find(h=>h.key===HY.horizon)||reach.at(-1)||null;
  const end=pick?pick.end:reach.length?reach.at(-1).end:wf.series.at(-1)[0];
  const rows=wf.series.filter(row=>row[0]<=end);
  const kept=HY.drag&&HY.drag.key===rp.key?HY.drag.ts:wf.exit_ts;
  const drag=rows.some(row=>row[0]===kept&&row[0]>wf.entry_ts)?kept:wf.exit_ts;
  const view={wf,hz,pick,end,rows,drag,pts:whatIfPoints(rp.points,wf,end)};
  view.rule=HY.tool==='rule'?ruleOf(rp,view):null;
  return view;
}

/* The rule as typed, read: each field's number or that it is none, the levels it
   names, the instant its time stop fires at, which bars it is checked on, and where
   it closes the position (`ruleExit`). A field that names no number names no rule,
   rather than one the reader did not type. */
function ruleOf(rp,{wf,rows,end}){
  const typed=HY.rules[ruleKind(wf)];
  const target=Number(typed.target), stop=Number(typed.stop);
  const bad={target:!(String(typed.target).trim()&&target>0),
    stop:!(String(typed.stop).trim()&&stop>1)};
  let time=null;
  if(wf.odte){time=sessionClock(wf.session_open,typed.clock); bad.clock=time==null;}
  else{
    const days=Number(typed.days);
    bad.days=!(String(typed.days).trim()&&Number.isInteger(days)&&days>0);
    if(!bad.days) time=(rp.opened_ts??wf.entry_ts)+days*86400;
  }
  const levels=bad.target||bad.stop?null:ruleLevels(wf.premium,{target,stop});
  const check=wf.odte?'hourly':rp.intraday?typed.check:'daily';
  const ok=!Object.values(bad).some(Boolean);
  return {typed,bad,levels,time,check,ok,
    hit:ok?ruleExit(rows,{from:wf.entry_ts,levels,time,check,until:end}):null};
}

/* What each source tag says, and what a figure from it is. */
const HY_TAG={close:'close',model:'modelled',exact:'exact'};
const HY_FROM={
  close:'the model at the contracts’ own daily close, which it reprices',
  model:'a modelled mark, at the vol your contracts’ closes and fills imply',
  exact:'intrinsic at the expiry’s own print, with no closing commission to pay',
};
const hyTag=kind=>`<span class="hytag ${kind}">${HY_TAG[kind]||esc(kind)}</span>`;
const RULE_WHY={stop:'stop hit',target:'target hit',time:'time stop',
  settled:'never fired · settled',never:'never fired'};

/* A hypothetical figure as the panel prints every one: ≈ before a mark, = before
   the settlement, which is the one figure here that is a fact. */
function hyMoney(value,exact,currency){
  const shown=signedMoney(value,currency,exact?2:0);
  return {text:`${exact?'=':'≈'} ${shown.text}`,cls:shown.cls};
}

/* The P&L pane: the zone after the exit, the P&L while held and on past the exit
   as the dashed what-if, the realised figure held flat from the exit, and the
   tool's own marks. In three layers, as the chart draws: UNDER the price (the
   zone and the axis), REVEALED by the scrubber with the price (every figure that
   says what happened, or would have), and OVER it (the rule's levels and the
   dragged exit, which are the reader's own and known before any bar). `frame` is
   what the mounted panel moves in place. */
function hyPane(rp,wv,geo,box){
  const {wf,rows,end}=wv, L=box.left, iw=box.width, top=box.top, h=box.height;
  const rule=wv.rule, dragging=HY.tool==='drag', ccy=rp.currency;
  const values=[0,wf.realised,...rows.map(row=>row[1])];
  if(rule&&rule.levels) values.push(rule.levels.target,rule.levels.stop);
  const qd=domain(values,0.1), {yOf:yQ}=scales(2,qd,{left:L,top,width:iw,height:h});
  const xOf=ts=>geo.at(ts).x;
  const xy=row=>`${xOf(row[0]).toFixed(1)},${yQ(row[1]).toFixed(1)}`;
  const held=rows.filter(row=>row[0]<=wf.exit_ts);
  const cut=dragging?Math.max(wv.drag,wf.exit_ts)
    :rule&&rule.hit?Math.max(rule.hit.ts,wf.exit_ts):end;
  const after=rows.filter(row=>row[0]>=wf.exit_ts);
  const full=after.filter(row=>row[0]<=cut), dim=after.filter(row=>row[0]>=cut);
  const xExit=xOf(rp.closed_ts??wf.exit_ts), right=L+iw;
  const ticks=niceTicks(qd.lo,qd.hi);
  const under=`<rect class="hyzone" x="${xExit.toFixed(1)}" y="${box.price}" width="${
      Math.max(0,right-xExit).toFixed(1)}" height="${top+h-box.price}"/>
    ${/* At the zone's start where it has the room, and against the right edge where
       it is narrower than its own words. */''}<text class="hyzlab caps" x="${
      (right-xExit>230?xExit+6:right).toFixed(1)}" y="${top-8}"${
      right-xExit>230?'':' text-anchor="end"'}>after you closed · hypothetical</text>
    <text class="hyplab caps" x="${L+4}" y="${top-8}">est. P&amp;L · anchored to what you took</text>
    ${ticks.map(v=>`<line class="gr" x1="${L}" y1="${yQ(v).toFixed(1)}" x2="${right}" y2="${
      yQ(v).toFixed(1)}"/><text class="tk fig" x="${L-7}" y="${(yQ(v)+3.5).toFixed(1)}" text-anchor="end">${
      money(v,ccy,0)}</text>`).join('')}
    <line class="ax" x1="${L}" y1="${top}" x2="${L}" y2="${top+h}"/>
    <line class="ax" x1="${L}" y1="${top+h}" x2="${right}" y2="${top+h}"/>`;
  const last=rows.at(-1), settled=last&&last[2]==='exact'?last:null;
  const realY=yQ(wf.realised).toFixed(1), xAnchor=xOf(wf.exit_ts);
  const revealed=`<line class="zero" x1="${L}" y1="${yQ(0).toFixed(1)}" x2="${right}" y2="${
      yQ(0).toFixed(1)}"/>
    <line class="hyreal" x1="${xAnchor.toFixed(1)}" y1="${realY}" x2="${right}" y2="${realY}"/>
    ${held.length>1?`<polyline class="hypnl" points="${held.map(xy).join(' ')}"/>`:''}
    <polyline class="hyghost" id="hyfull" points="${full.map(xy).join(' ')}"/>
    <polyline class="hyghost dim" id="hydim" points="${dim.map(xy).join(' ')}"/>
    ${after.filter(row=>row[0]>wf.exit_ts&&row[2]==='close').map(row=>
      `<circle class="hyring" cx="${xOf(row[0]).toFixed(1)}" cy="${yQ(row[1]).toFixed(1)}" r="2.8"/>`).join('')}
    <circle class="fill" cx="${xAnchor.toFixed(1)}" cy="${realY}" r="3.4"/>
    ${settled?hySettle(settled,xOf(settled[0]),yQ(settled[1]),ccy,right,top+h/2):''}
    ${rule&&rule.hit?hyDiamond(rule.hit,xOf(rule.hit.ts),yQ(rule.hit.pnl),ccy,right,top):''}
    <circle class="hycur" id="hycur" cx="-10" cy="-10" r="3.6"/>`;
  let over='';
  if(rule&&rule.levels){
    const x0=xOf(wf.entry_ts).toFixed(1);
    /* Labelled from the entry the rule applies from, which leaves the right edge
       to the settlement. */
    over+=[['t','target',rule.levels.target,-4],['s','stop',rule.levels.stop,12]].map(([k,name,v,dy])=>
      `<line class="hythr ${k}" x1="${x0}" y1="${yQ(v).toFixed(1)}" x2="${right}" y2="${yQ(v).toFixed(1)}"/>
      <text class="hytlab ${k}" x="${(Number(x0)+4).toFixed(1)}" y="${(yQ(v)+dy).toFixed(1)}">${name} ${
        signedMoney(v,ccy,0).text}</text>`).join('');
  }
  if(rule&&rule.time!=null&&rule.time<=end&&rule.time>wf.entry_ts){
    const tx=geo.at(rule.time).x.toFixed(1);
    over+=`<line class="hythr m" x1="${tx}" y1="${top}" x2="${tx}" y2="${top+h}"/>
      <text class="hytlab m" x="${(Number(tx)-4).toFixed(1)}" y="${top+h-5}" text-anchor="end">time stop</text>`;
  }
  if(dragging){
    const x=xOf(wv.drag), row=whatIfAt(wf,wv.drag), py=geo.at(wv.drag).y;
    over+=`<g id="hyhandle"><line class="hyhandle" id="hyhl" x1="${x.toFixed(1)}" y1="${box.price}" x2="${
      x.toFixed(1)}" y2="${top+h}"/>
      <circle class="hydot" id="hyhp" cx="${x.toFixed(1)}" cy="${py.toFixed(1)}" r="3.4"/>
      <circle class="hydot" id="hyhq" cx="${x.toFixed(1)}" cy="${yQ(row[1]).toFixed(1)}" r="4.4"/>
      <rect class="hygrip" id="hygrip" data-hygrip tabindex="0" role="slider"
        aria-label="your exit, moved" aria-valuemin="0" aria-valuemax="${rows.length-1}"
        aria-valuenow="${rows.indexOf(row)}" aria-valuetext="${esc(hyWhen(wv.drag,rp.intraday))}"
        x="${(x-6).toFixed(1)}" y="${top-22}" width="12" height="18" rx="4"/></g>`;
  }
  const keys=[`${legendKey('hypnl')} est. P&amp;L`,`${legendKey('hyghost')} if held · hypothetical`,
    rule&&rule.levels?`${legendKey('hythr t')}${legendKey('hythr s')} target · stop`:''];
  return {under,revealed,over,keys,frame:{wf,rows,end,xOf,yQ,priceAt:ts=>geo.at(ts).y,
    closed:rp.closed_ts??wf.exit_ts,currency:ccy,intraday:rp.intraday,key:rp.key,
    tool:HY.tool,pick:wv.pick,drag:wv.drag,rule}};
}

/* A bar's close as the cells and the handle name it: the day and the clock on an
   hourly chart, the day on a daily one. */
const hyWhen=(ts,intraday)=>stamp(ts,intraday);

/* The settlement, where the series ends at one: a ringed dot and its exact figure.
   Beside the dot where the chart has room right of it; at the right edge, left of
   it and away from the line, which comes in from the left: under the dot in the
   pane's upper half, over it in the lower. */
function hySettle(row,x,y,ccy,right,middle){
  const v=signedMoney(row[1],ccy,2), edge=x>right-110, anchor=edge?'end':'start';
  const lx=edge?x-12:x+12, ly=!edge?y-2:y<middle?y+20:y-20;
  return `<circle class="hysettle" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="8"/>
    <circle class="hysdot ${v.cls}" cx="${x.toFixed(1)}" cy="${y.toFixed(1)}" r="4.5"/>
    <text class="hyslab fig ${v.cls}" x="${lx.toFixed(1)}" y="${ly.toFixed(1)}" text-anchor="${
      anchor}">= ${v.text}</text>
    <text class="hyssub mono caps" x="${lx.toFixed(1)}" y="${(ly+12).toFixed(1)}" text-anchor="${
      anchor}">exact · ${esc(clock(row[0]))}</text>`;
}

/* Where the rule fired: a diamond on the line and what it took. */
function hyDiamond(hit,x,y,ccy,right,top){
  const v=hyMoney(hit.pnl,hit.source==='exact',ccy), anchor=x>right-130?'end':'start';
  return `<path class="hydia" d="M${x.toFixed(1)} ${(y-6).toFixed(1)}l6 6-6 6-6-6z"/>
    <text class="hydlab fig" x="${(anchor==='end'?x-9:x+9).toFixed(1)}" y="${
      (y<top+24?y+16:y-8).toFixed(1)}" text-anchor="${anchor}">rule ${v.text}</text>`;
}

/* What the cells say, for the tool and the bar: the hypothetical, what you took,
   and Δ between them. HOLD follows the bar scrubbed or hovered past the exit, and
   the horizon's end before it; DRAG reads the dragged exit; RULE where it fired. */
function hyCells(hy,ts){
  const {wf,currency:ccy,intraday}=hy;
  let label, row;
  if(hy.tool==='drag'){row=whatIfAt(wf,hy.drag); label='Exit here';}
  else if(hy.tool==='rule'){
    row=hy.rule.hit&&whatIfAt(wf,hy.rule.hit.ts);
    label=hy.rule.hit?`Rule exit · ${RULE_WHY[hy.rule.hit.why]}`:'Rule';
  }else{
    const at=ts!=null&&ts>wf.exit_ts?whatIfAt(wf,ts):null;
    row=at||whatIfAt(wf,hy.end);
    label=at?'If still held':!hy.pick?'If held on':hy.pick.key==='close'?'If held to the close'
      :`If held to ${hy.pick.label}`;
  }
  const real=signedMoney(wf.realised,ccy,2);
  const took=`<div class="hyk caps">vs you took ${hyTag('broker')}</div>
    <div class="hyv fig ${real.cls}">${real.text}</div>
    <div class="cap">realised, net of commission, as IBKR booked it</div>`;
  if(!row) return {hyp:`<div class="hyk caps">${esc(label)}</div><div class="cap">${
    hy.tool==='rule'?'Type a target, a stop and a time stop to apply one.':'No bar to read.'}</div>`,
    took,delta:''};
  const exact=row[2]==='exact', v=hyMoney(row[1],exact,ccy), d=deltaOf(wf,row);
  const dv=d.value===0?{text:signedMoney(0,ccy,0).text,cls:''}:hyMoney(d.value,d.exact,ccy);
  const why=row[0]===wf.exit_ts?'your exit’s own bar, where Δ is 0':HY_FROM[row[2]];
  return {
    hyp:`<div class="hyk caps">${esc(label)} <span class="mono">${esc(hyWhen(row[0],intraday))}</span> ${
      hyTag(row[2])}</div><div class="hyv fig ${v.cls}">${v.text}</div><div class="cap">${why}</div>`,
    took,
    delta:`<div class="hyk caps">Δ ${hyTag('hyp')}</div><div class="hyv fig ${dv.cls}">${dv.text}</div>
      <div class="cap">${d.value===0?'same as your exit':d.value>0?'better than your exit'
        :'worse than your exit'}${hy.tool==='drag'?` · <button class="linkish" id="hyreset"${
        hy.drag===wf.exit_ts?' disabled':''}>reset</button>`:''}</div>`,
  };
}

/* Why a closed card draws no what-if, as `replay.WhatIfMissing` names it. */
const HY_MISSING={
  unpriced:'Unavailable: its realised P&L is not stated in its contracts’ own currency, or a '
    +'cost it held is not on record, so there is nothing to measure a what-if from.',
  expired:'Held to expiry: nothing was left to hold past it.',
  no_bars:'Unavailable: no bar after your exit is stored. The prices job asks for the week '
    +'after every close while the source still serves it.',
  no_model:'Unavailable: the model can price none of the contracts after your exit.',
};

/* The toggle, and with it on the tool, its options and the cells. Drawn for a
   closed card only: an open one has no exit to hold past. */
function hyRow(rp,wv){
  if(rp.closed_ts==null||(!rp.whatif&&!rp.whatif_missing)) return '';
  const icon='<svg class="hyicon" viewBox="0 0 16 8" aria-hidden="true"><line x1="0" y1="4" x2="16" y2="4"/></svg>';
  if(!rp.whatif) return `<div class="hyrow"><button class="btn hybtn" id="hyon" aria-pressed="false"
    disabled aria-describedby="hywhy">${icon}What if I held?</button><span class="cap" id="hywhy">${
    esc(HY_MISSING[rp.whatif_missing]||'Unavailable.')}</span></div>`;
  const button=`<button class="btn hybtn" id="hyon" aria-pressed="${!!wv}" aria-keyshortcuts="h"
    title="Keep marking the contracts past your exit (H)">${icon}What if I held?</button>`;
  if(!wv) return `<div class="hyrow">${button}</div>`;
  const tools=`<div class="seg hyseg" role="group" aria-label="what-if tool">${
    [['hold','Hold'],['drag','Drag'],['rule','Rule']].map(([k,label])=>
      `<button data-hytool="${k}" aria-pressed="${HY.tool===k}">${label}</button>`).join('')}</div>`;
  const hy={wf:rp.whatif,currency:rp.currency,intraday:rp.intraday,tool:HY.tool,
    pick:wv.pick,end:wv.end,drag:wv.drag,rule:wv.rule};
  const cells=hyCells(hy,null);
  return `<div class="hyrow">${button}${tools}<div class="hyopts">${hyOptions(rp,wv)}</div></div>
    <div class="hyreads" aria-live="polite"><div class="hycell hyp" id="hyhyp">${cells.hyp}</div>
      <div class="hycell real" id="hytook">${cells.took}</div>
      <div class="hycell hyp" id="hydelta">${cells.delta}</div></div>
    <div class="cap hynote">≈ is a hypothetical figure, = the settlement, and neither was booked.${infoTip(
      `Past your exit the contracts you held just before it are marked as if you had kept
       them: the ones the exit closed, a partial close included. A roll is not the exit,
       so a rolled position holds what it held before its final close.
       <br><br>Each figure is what you took plus how far the model's mark of those
       contracts moved from your exit's bar, so at that bar it is exactly what you took and
       an error in the model's level is no gain or loss. The line before the exit is the
       same modelled P&amp;L moved to meet it, which is why it can sit apart from the
       readout's estimate.
       <br><br>A <b>close</b> is a bar the contracts printed a real daily close at; a
       <b>modelled</b> one the model marks between closes; the settlement is
       <b>exact</b>, intrinsic at the expiry's print, with no closing commission.
       Every other figure carries the commission your own trade paid.`)}</div>`;
}

/* Each tool's options. HOLD's horizons, the ones the series does not reach
   disabled with why; DRAG's how; RULE's fields, read live as they are typed. */
function hyOptions(rp,wv){
  const wf=wv.wf;
  if(HY.tool==='hold') return `<div class="seg hyhz" role="group" aria-label="hold for">${
    wv.hz.map(h=>`<button data-hyhz="${h.key}" aria-pressed="${wv.pick?.key===h.key}"${
      h.end==null?` disabled title="${esc(h.settled?'the contracts settled before then'
        :'no bars stored that far yet')}"`:h.settled?` title="the contracts settle first, so this ends there"`:''}>${
      esc(h.label)}</button>`).join('')}</div>
    <span class="cap">scrub or hover past the exit to follow it</span>`;
  if(HY.tool==='drag') return `<span class="cap">drag the exit, or focus its handle and press ← →; it snaps
    to ${esc(rp.bars)} closes${wf.odte?' inside the session':''}, and Esc puts it back</span>`;
  const rule=wv.rule, typed=rule.typed, kind=ruleKind(wf), basis=wf.premium<0?'debit':'credit';
  const field=(name,label,unit,size='')=>`<label class="hyf">${label}<input class="tin hynum${size}"
    id="hy${name}" data-hyrule="${name}" data-hykind="${kind}" data-bound inputmode="${
      name==='clock'?'text':'decimal'}"
    autocomplete="off" spellcheck="false" value="${esc(typed[name])}" aria-invalid="${!!rule.bad[name]}"
    >${unit}</label>`;
  const check=wf.odte?`<span class="hytag model">checked on ${esc(rp.bars)} bars · modelled</span>`
    :!rp.intraday?`<span class="hytag close">checked on daily closes</span>`
    :`<div class="seg hycheck" role="group" aria-label="checked on">${
      [['daily','daily closes'],['hourly','hourly · modelled']].map(([k,label])=>
        `<button data-hycheck="${k}" aria-pressed="${typed.check===k}">${label}</button>`).join('')}</div>`;
  const levels=wf.premium==null?'No opening credit or debit is on record, so the target and stop '
    +'have nothing to measure against; only the time stop applies.'
    :basis==='debit'?'On a debit the target is that share of what you paid gained, and the '
      +'stop the position worth what you paid divided by it.'
    :'The target keeps that share of the credit; the stop buys it back at that multiple of it.';
  return `<div class="hyrule">${basis==='debit'?field('target','target +','% on the debit')
    :field('target','target ','% of the credit')}${basis==='debit'
    ?field('stop','stop at the debit ÷ ',''):field('stop','stop ','× the credit')}${
    wf.odte?field('clock','time stop ',' ET',' wide'):field('days','time stop ',' days held')}${check}</div>
    <div class="cap">${levels} Applied from your entry; on one bar the stop is read first, then
      the target, then the time stop. Fills at the mark with no slippage, at your own
      trade's commission and none of its own.${rule.ok?'':' <b>Type a number in each field.</b>'}</div>`;
}

function replayChart(rp){
  let pts=rp.points;
  const of=esc(rp.underlying||'this underlying');
  /* "no" is an underlying the journal names no series for. Any other series is
     read over the trade's window only, so the store may hold bars outside it. */
  if(pts.length<MIN_POINTS) return `<div class="empty" data-empty>${rp.bars==='no'
    ?`No price bars stored for ${of} yet`
    :pts.length
    ?`Only ${plural(pts.length,`${esc(rp.bars)} bar`)} stored for ${of} in this trade's window, too few to draw`
    :`No price bars stored for ${of} in this trade's window yet`}. The ${esc(jobDoes('prices','collects them'))}.</div>`;
  const sks=rp.strikes;
  /* With the what-if drawn the chart runs on past its own last bar to the
     horizon's (`whatIfView`), every bar it draws without it keeping its place, and
     a P&L pane opens under the price: the same box above it, taller. */
  const wv=whatIfView(rp);
  if(wv) pts=wv.pts;
  const W=920,H=wv?HY_H:280,L=52,R=46,T=22,B=30, iw=W-L-R, ih=280-T-B;
  const bottom=wv?HY_TOP+HY_PANE:T+ih;
  const mks=rp.marks;
  const geo=plotGeometry(pts,sks,rp.band,{left:L,top:T,width:iw,height:ih});
  const dp=geo.span>40?0:2;
  const yt=niceTicks(geo.lo,geo.hi), yd=tickDigits(yt);
  const yticks=yt.map(v=>
    `<line class="gr" x1="${L}" y1="${geo.yOf(v).toFixed(1)}" x2="${L+iw}" y2="${
      geo.yOf(v).toFixed(1)}"/><text class="tk fig" x="${L-7}" y="${
      (geo.yOf(v)+3.5).toFixed(1)}" text-anchor="end">${num(v,yd)}</text>`).join('');
  /* Ticks land on real bars, not on an even split of the span: an interpolated
     label can name a timestamp that has no bar -- a weekend midnight. */
  const xticks=[0,0.5,1].map(f=>Math.round(f*(pts.length-1))).map((ix,i)=>
    `<text class="tk fig" x="${geo.xs[ix].toFixed(1)}" y="${H-10}" text-anchor="${
      i===0?'start':i===2?'end':'middle'}">${esc(stamp(pts[ix][0],rp.intraday))}</text>`
  ).join('');
  /* Only for hourly: on a daily series every bar IS a session, so a rule per
     bar would be a picket fence rather than information. */
  const breaks=!rp.intraday?'':sessionBreaks(pts,etDay).map(i=>{
    const x=((geo.xs[i-1]+geo.xs[i])/2).toFixed(1);
    return `<line class="sess" x1="${x}" y1="${T}" x2="${x}" y2="${bottom}"/>`;
  }).join('');
  const line=pts.map((p,i)=>`${geo.xs[i].toFixed(1)},${geo.yOf(p[1]).toFixed(1)}`).join(' ');
  /* SEGMENTS, not full-width rules: a strike drawn edge to edge claims to have
     existed for the whole chart, including the context before entry and every
     bar after a roll moved it elsewhere. Coloured by right and dashed by side,
     so put/call and short/long are two independent readings of one line -- the
     encoding the reference implementation uses, which is why it needs no label
     per line beyond the strike itself. */
  const strikes=sks.map(sk=>{
    const y=geo.yOf(sk.strike), sp=strikeSpan(sk,geo,{left:L,width:iw});
    const kind=rightClass(sk.put_call);
    return `<line class="sk ${kind}${sk.side==='long'?' long':''}" x1="${
      sp.x1.toFixed(1)}" y1="${y.toFixed(1)}" x2="${sp.x2.toFixed(1)}" y2="${
      y.toFixed(1)}"/><text class="sklab mono ${kind}" x="${(sp.x1+4).toFixed(1)}" y="${
      (y-5).toFixed(1)}">${strike(sk.strike)}${esc(sk.put_call)}</text>${
      /* A strike the what-if holds on past the exit, faint: a level still
         live only in the hypothetical. */
      wv&&sk.to!=null&&sk.to===rp.closed_ts?`<line class="sk ${kind}${
        sk.side==='long'?' long':''} after" x1="${sp.x2.toFixed(1)}" y1="${
        y.toFixed(1)}" x2="${L+iw}" y2="${y.toFixed(1)}"/>`:''}`;
  }).join('');
  /* Effective delta on its OWN axis, because it is not a price: the sum of signed
     quantity times delta, so a delta-neutral strangle sits on the centre line and
     a short put rides above it. Dotted to stay subordinate -- a derived
     sensitivity, not something that traded. */
  const dd=deltaDomain(mks);
  const y2=v=>T+ih/2-(v/dd.reach)*(ih/2);
  /* One polyline PER HOLDING PERIOD, not one across the whole series. Delta is
     null on any bar holding nothing, and a single line over those would glide
     from the last real delta to the first one after the gap -- drawing exposure
     across a stretch that had none. The split is deltaSegments', in the tested
     module. A one-bar holding gets a dot, because a polyline of one point draws
     nothing and a position held for a single bar is not nothing. */
  const dsegs=!dd?[]:deltaSegments(mks,geo,y2);
  const dline=dsegs.map(seg=>seg.length<2
    ?`<circle class="ddot" cx="${seg[0][0].toFixed(1)}" cy="${
      seg[0][1].toFixed(1)}" r="1.6"/>`
    :`<polyline class="dline" points="${
      seg.map(q=>`${q[0].toFixed(1)},${q[1].toFixed(1)}`).join(' ')}"/>`).join('');
  const dax=!dd?'':[dd.reach,0,-dd.reach].map(v=>
    `<text class="tk fig" x="${L+iw+6}" y="${(y2(v)+3.5).toFixed(1)}">${
      num(v,2)}</text>`).join('')
    +`<line class="zero" x1="${L}" y1="${y2(0).toFixed(1)}" x2="${L+iw}" y2="${
      y2(0).toFixed(1)}"/>`;
  /* Expected move, one standard deviation to the position's expiry, from the
     implied vol at the money (`rp.band_from` says where it was not). Spot and
     time-to-expiry are per bar so the envelope moves and tapers hourly; the vol
     input steps daily, because the source serves no intraday option history at
     all. */
  const edges=bandEdges(rp.band,geo);
  const fmt=xy=>xy.map(q=>`${q[0].toFixed(1)},${q[1].toFixed(1)}`).join(' ');
  const band=!edges.upper.length?'':
    `<polygon class="emband" points="${fmt(edges.upper.concat(
      edges.lower.slice().reverse()))}"/>`
    +`<polyline class="emedge" points="${fmt(edges.upper)}"/>`
    +`<polyline class="emedge" points="${fmt(edges.lower)}"/>`;
  /* Entry and exit as labelled rules rather than a shaded span: the band is
     already a filled region, and a second translucent fill over it goes muddy
     without telling the reader anything the two rules do not. */
  const edge=(m,label,faint=false)=>!m?'':`<line class="edge${faint?' faint':''}" x1="${
    m.x.toFixed(1)}" y1="${T}" x2="${m.x.toFixed(1)}" y2="${bottom}"/><text class="edgelab mono caps${
    faint?' faint':''}" x="${(m.x+4).toFixed(1)}" y="${T+11}">${label}</text>`;
  const dragging=!!wv&&HY.tool==='drag';
  const pane=wv?hyPane(rp,wv,geo,{left:L,width:iw,top:HY_TOP,height:HY_PANE,price:T}):null;
  const dots=rp.fills.map(ts=>geo.at(ts)).map(m=>
    `<circle class="fill" cx="${m.x.toFixed(1)}" cy="${m.y.toFixed(1)}" r="3.2"/>`).join('');
  const frame={points:pts,marks:mks,xs:geo.xs,intraday:rp.intraday,dp:dp,
    currency:rp.currency,costUnknown:rp.cost_unknown,
    events:rp.events,hy:pane&&pane.frame};
  drawn=frame;
  const opening=frameAt(frame,pts.length-1);
  /* The legend states the encoding rather than making the reader infer it: a
     dashed line means two different things on this chart (a long strike, and the
     expected-move edge), and hue means put or call rather than profit or loss.
     Rendered only for what is actually drawn -- a legend entry for an absent
     series is a promise the picture does not keep. */
  const key=[
    sks.some(sk=>rightClass(sk.put_call)==='put')
      ?`${legendKey('sk put')} put strike`:'',
    sks.some(sk=>rightClass(sk.put_call)==='call')
      ?`${legendKey('sk call')} call strike`:'',
    sks.some(sk=>sk.side==='long')?'<span class="dim2">dashed = bought</span>':'',
    `${legendKey('pxline')} ${sks.length?'underlying':'price'}`,
    dd?`${legendKey('dline')} eff Δ (right)`:'',
    edges.upper.length?`${legendKey('emedge','emband')} expected move (${BAND_KEY[rp.band_from]})`:'',
    ...(pane?pane.keys:[]),
  ].filter(Boolean).join('<span class="dim2"> · </span>');
  return `<div class="rkey">${key}</div>
  <div class="rwrap">
  <svg viewBox="0 0 ${W} ${H}" role="img" preserveAspectRatio="xMidYMid meet"${
    dragging?' class="drag" data-rchart':wv?' data-rchart':''}
    ><title>${esc(rp.underlying)} ${num(pts[0][1],dp)} → ${
      num(pts[pts.length-1][1],dp)} across ${pts.length} ${
      esc(rp.bars)} bars</title>
    <defs><clipPath id="rclip"><rect id="rclipr" x="0" y="0" width="${W}" height="${H}"/></clipPath></defs>
    ${pane?pane.under:''}${yticks}${dax}${breaks}
    <line class="ax" x1="${L}" y1="${T}" x2="${L}" y2="${T+ih}"/>
    <line class="ax" x1="${L}" y1="${T+ih}" x2="${L+iw}" y2="${T+ih}"/>
    <g clip-path="url(#rclip)">${band}${strikes}${
      edge(geo.at(rp.opened_ts),'entry')}${
      edge(geo.at(rp.closed_ts),dragging?'your exit':'exit',dragging)}${dline}<polyline class="pxline" points="${
      line}"/>${dots}${pane?pane.revealed:''}</g>${pane?pane.over:''}
    <line id="rcross" class="cross" x1="${geo.xs[pts.length-1].toFixed(1)}" y1="${T}" x2="${
      geo.xs[pts.length-1].toFixed(1)}" y2="${bottom}"/>
    ${xticks}</svg>
  <div class="rfocus" id="rfocus"></div></div>
  <div class="rctl">
    <button class="btn rbtn" data-rseek="0" title="to the start">|◀</button>
    <button class="btn rbtn rplay" data-rplay="1"><span>▶ play</span><span>❚❚ pause</span></button>
    <button class="btn rbtn" data-rseek="${pts.length-1}" title="to the end">▶|</button>
    <input class="rscrub" id="rscrub" data-subject="${esc(rp.key)}${
      /* Another view of the what-if is another chart: the scrubber starts at its end. */
      wv?esc(`|${HY.tool}|${wv.end}`):''}"
      type="range" min="0" max="${pts.length-1}"
      value="${pts.length-1}" step="1" aria-label="replay position">
    <select class="rspeed" id="rspeed" aria-label="playback speed">
      <option value="1">1×</option><option value="2">2×</option>
      <option value="4">4×</option><option value="10">10×</option>
    </select>
    <label class="rauto"><input type="checkbox" id="rloop"> loop</label>
    <label class="rauto" title="halt at each decision so its card can be read"
      ><input type="checkbox" id="rstops" checked> stop on events</label>
    <span class="rread fig" id="rread">${replayReadout(opening,frame)}</span>
  </div>${hyRow(rp,wv)}${replayEvents(rp)}`;
}

/* What one event did, as [label, figure] pairs: the strip card prints them in a
   line and the overlay as rows, so the two cannot state one event differently.

   Credit or debit is named beside the signed figure: "−$780" alone leaves the
   reader to recall which sign means paid, and which one it was is the first thing
   you want off a closing card. And the delta is before → after, where NULL on either side
   is not zero: an opening event has no before, and a closing one has no after.
   Naming that empty side "flat" rather than dropping the row is what makes a
   close state the exposure it removed. An after is also NULL while a position is
   still held and no bar has closed since, so "flat" waits on `held_after`. */
function eventFacts(e){
  const real=signedMo(e.realized);
  return [
    [amountOf(e.cash)<0?'debit':'credit', moneyOf(e.cash)],
    ['commission', moneyOf(e.commission)],
    !e.realized?null:['realised', `<b class="${real.cls}">${real.text}</b>`],
    (e.delta_before==null&&e.delta_after==null)?null:['eff Δ', `${
      e.delta_before==null?'':num(e.delta_before,2)+' <span class="fa">→</span> '
      }${e.delta_after==null&&!e.held_after?'flat':num(e.delta_after,2)}`],
  ].filter(Boolean);
}

/* One card per decision on the timeline. Rendered once and toggled by class as
   the replay reaches each one: rebuilding the strip on every scrub tick would
   discard its DOM on every animation frame of playback to change one class.

   Each card seeks to its own event, which makes the strip a table of contents
   for the trade: click "Short put close" to jump the chart to the buyback. */
function replayEvents(rp){
  const evs=rp.events;
  if(!evs.length) return '';
  return `<div class="evs">${evs.map(e=>{
    const legs=e.legs.map(l=>
      `<div><span class="side ${sideHue(l.buy_sell)}">${esc(actLabel(l))}</span> ${
        Math.abs(l.quantity)}${l.strike!=null?` × ${strike(l.strike)}${esc(l.put_call)}`:''} @ ${
        money(l.avg_price,l.currency)}</div>`).join('');
    const bits=eventFacts(e).map(([k,v])=>`${k} ${v}`)
      .join('<span class="dim2"> · </span>');
    return `<div class="evc" data-rts="${e.ts}" data-rseek="${e.bar}" role="button" tabindex="0"
      title="jump the replay here"><div class="evh"><span class="evk mono caps ${
      esc(e.kind)}">${esc(e.kind)}</span><span class="evt">${
      esc(e.label)}</span><span class="cap mono">${esc(etStamp(e.ts))}</span></div>
      <div class="evl mono">${legs}</div><div class="cap evm">${bits}</div></div>`;
  }).join('')}</div>`;
}

/* The event the replay is PARKED on, over the chart.

   An overlay rather than only the strip below, because playback halts here: a
   stop the reader has to look away from the chart to understand is a stop that
   reads as a stall. It states what changed at this instant and waits.

   One node, rewritten per stop, rather than one per event kept in the DOM. The
   strip is already the full table of contents; this is the single card for the
   single moment playback is holding, so there is nothing to toggle and no set to
   keep in sync, and the reader dismisses it to see the chart underneath.

   Every figure is the strip card's, from the same `eventFacts`: two renderers
   over one event could disagree about a roll's credit, and the panel would then
   contradict itself depending on where you looked. */
function replayFocus(host,e){
  if(!e){host.innerHTML='';host.classList.remove('on');return;}
  /* Strikes as the roll itself reads: what closed, then what opened. A roll's
     whole content is that substitution, and naming both sides is what makes the
     card answer "why did that line move" without the reader inferring it. */
  const legsOf=kept=>e.legs.filter(kept)
    .map(l=>`${strike(l.strike)}${esc(l.put_call)}`).join(' + ');
  const closed=legsOf(l=>l.action==='close'), opened=legsOf(l=>l.action==='open');
  const moved=closed&&opened?`${closed} <span class="fa">→</span> ${opened}`
    :(opened||closed);
  const rows=[moved?['strikes', moved]:null, ...eventFacts(e)].filter(Boolean).map(([k,v])=>
    `<div class="fr"><span class="fk caps">${k}</span><span class="fv fig">${v}</span></div>`
  ).join('');
  host.innerHTML=`<div class="fcard" role="dialog" aria-label="${
    esc(e.label)}"><div class="fh"><span class="ft">${esc(e.label)}</span>
    <button class="fx" id="rfx" aria-label="dismiss and continue">×</button></div>
    <div class="cap fw mono">${esc(etStamp(e.ts))}</div>${rows}</div>`;
  host.classList.add('on');
}

/* The scrubbed bar in words. Shared by the initial render and every seek, so the
   two cannot drift into disagreeing about the same frame. */
function replayReadout(fr,{intraday,dp,currency,costUnknown,hy}){
  const when=`${esc(stamp(fr.ts,intraday))} · ${num(fr.price,dp)}`;
  /* Past the bars the replay draws, the what-if's: the position was flat there,
     and the hypothetical says what it would have been. */
  if(fr.pnl==null&&hy&&fr.ts>hy.closed) return `${when} · <span class="dim2">flat: you had closed</span>`;
  if(fr.pnl==null) return `${when} · <span class="dim2">${
    costUnknown?'P&L unknown, its cost is not on record':'no mark'}</span>`;
  /* signedMoney(), not cash(): the modelled figure is in the CONTRACT's currency, which
     the replay names, and cash() restates a base-currency amount into the display
     one. Running a USD model output through it would relabel dollars as euros
     without converting them -- the exact class of error the Money type exists to
     prevent, which is why this figure is never mixed into a base-currency total. */
  /* "flat" rather than "Δ 0.00" off-position. Delta is null on a bar holding
     nothing, and naming that state is the useful readout: the figure is absent
     because there is no position, not because the exposure was zero. */
  const dl=fr.delta==null?'<span class="dim2">flat</span>':`Δ ${num(fr.delta,2)}`;
  const pnl=signedMoney(fr.pnl,currency,2);
  return `${when} · <b class="${pnl.cls}">${pnl.text}</b> `
    +`<span class="dim2">est. P&L · </span>${dl}`;
}

/* One drawn panel, mounted: its scrubber, playback and readout, which its controls
   (`REPLAY_ACTIONS`) mutate IN PLACE rather than going through draw(). A click is a state change
   worth re-rendering for, a continuous drag is not, and re-rendering the whole
   page per scrub tick would rebuild every card to move one rect. Null for a panel
   with no chart to drive. */
function mount(root){
  const frame=drawn, at=sel=>root.querySelector(sel);
  const scrub=at('#rscrub'), speed=at('#rspeed'), play=at('[data-rplay]'), host=at('#rfocus');
  if(!frame||!scrub) return null;
  const toggled=at('#hyon');
  /* rAF rather than an interval, so the marker glides between data points
     instead of stepping a whole bar per tick. `timer` is nulled BEFORE the cancel
     so a frame already queued sees the null and returns instead of scheduling
     another. */
  let timer=null;
  /* WHERE the running loop stands, unrounded. The scrubber is integral, so it
     holds the NEAREST bar, up to half a bar ahead of the drawing. The two resumes
     (a redraw while playing, a speed change) carry on from this instead: from the
     scrubber, a resume in the half bar before a stop would start past the stop
     and never raise its card. Written by the frame loop, read by those resumes. */
  let position=null;
  /* The event whose card is on screen, and what dismissing it does next: carry
     playback on, when playback is what raised it (`dismiss`). */
  let card=null, resumeCard=null;
  const focus=(e,resume=null)=>{card=e; resumeCard=e?resume:null; replayFocus(host,e);};
  const stop=()=>{if(timer!==null){const h=timer;timer=null;cancelAnimationFrame(h);}};
  const idle=()=>{stop();play.classList.remove('playing');};
  const seek=i=>{
    /* All the arithmetic is frameAt's, in the unit-tested module. This is the DOM
       half and nothing else: which attributes to set, on which elements. That
       division is what lets "scrubbing to bar 7 selects bar 7" be a test rather
       than something only a human clicking can confirm. */
    const fr=frameAt(frame,i);
    const clip=at('#rclipr'), cross=at('#rcross'), read=at('#rread');
    clip.setAttribute('width', fr.revealWidth.toFixed(1));
    cross.setAttribute('x1',fr.x.toFixed(1));
    cross.setAttribute('x2',fr.x.toFixed(1));
    read.innerHTML=replayReadout(fr,frame);
    /* Which cards the replay has reached is reachedEvents' decision, in the tested
       module -- it is the half that has to agree with the clip on the fill dots.
       `now` marks the most recent one, so during playback the strip reads as a
       cursor moving through the trade rather than as a set that only grows. */
    const reached=reachedEvents(frame.events,fr.index);
    const latest=reached.length?reached[reached.length-1]:null;
    /* `[data-rts]`, not `.evc`: this reads `el.dataset.rts` on the very next line,
       so the attribute is what identifies the element, and renaming `.evc` in
       app.css cannot stop the strip lighting up during playback. */
    root.querySelectorAll('[data-rts]').forEach(el=>{
      const ts=Number(el.dataset.rts);
      el.classList.toggle('on',reached.includes(ts));
      el.classList.toggle('now',ts===latest);
    });
    if(frame.hy) follow(fr.ts);
  };
  /* THE WHAT-IF, moved in place like the scrubber: the cells for the bar the
     reader is on, a ring on the dashed line there, and the dragged exit. */
  const hy=frame.hy;
  const follow=ts=>{
    if(!hy) return;
    const cells=hyCells(hy,ts);
    at('#hyhyp').innerHTML=cells.hyp; at('#hydelta').innerHTML=cells.delta;
    const row=hy.tool==='hold'&&ts>hy.wf.exit_ts?whatIfAt(hy.wf,ts):null, ring=at('#hycur');
    ring.setAttribute('cx',row?hy.xOf(row[0]).toFixed(1):'-10');
    ring.setAttribute('cy',row?hy.yQ(row[1]).toFixed(1):'-10');
  };
  /* The bar nearest a pointer, of those the what-if reads past the entry, by the
     chart's own x: the box the browser drew it in, in viewBox units. */
  const nearest=ev=>{
    const svg=at('[data-rchart]'), box=svg.getBoundingClientRect();
    if(!box.width) return null;
    const x=(ev.clientX-box.left)/box.width*svg.viewBox.baseVal.width;
    let best=null;
    for(const row of hy.rows){
      if(row[0]<=hy.wf.entry_ts) continue;
      if(!best||Math.abs(hy.xOf(row[0])-x)<Math.abs(hy.xOf(best[0])-x)) best=row;
    }
    return best;
  };
  const moveDrag=ts=>{
    if(!hy||hy.tool!=='drag') return;
    const rows=hy.rows.filter(row=>row[0]>hy.wf.entry_ts), row=rows.find(r=>r[0]===ts);
    if(!row) return;
    HY.drag={key:hy.key,ts}; hy.drag=ts;
    const x=hy.xOf(ts).toFixed(1);
    for(const id of ['#hyhl']){at(id).setAttribute('x1',x); at(id).setAttribute('x2',x);}
    at('#hyhp').setAttribute('cx',x); at('#hyhp').setAttribute('cy',hy.priceAt(ts).toFixed(1));
    at('#hyhq').setAttribute('cx',x); at('#hyhq').setAttribute('cy',hy.yQ(row[1]).toFixed(1));
    const grip=at('#hygrip');
    grip.setAttribute('x',(Number(x)-6).toFixed(1));
    grip.setAttribute('aria-valuenow',String(hy.rows.indexOf(row)));
    grip.setAttribute('aria-valuetext',hyWhen(ts,hy.intraday));
    const cut=Math.max(ts,hy.wf.exit_ts), xy=r=>`${hy.xOf(r[0]).toFixed(1)},${hy.yQ(r[1]).toFixed(1)}`;
    const after=hy.rows.filter(r=>r[0]>=hy.wf.exit_ts);
    at('#hyfull').setAttribute('points',after.filter(r=>r[0]<=cut).map(xy).join(' '));
    at('#hydim').setAttribute('points',after.filter(r=>r[0]>=cut).map(xy).join(' '));
    follow(null);
  };
  /* The handle's keys: a bar either way, to either end, and Esc back to your exit. */
  const nudge=ev=>{
    const rows=hy.rows.filter(row=>row[0]>hy.wf.entry_ts), i=rows.findIndex(r=>r[0]===hy.drag);
    const to={ArrowLeft:i-1,ArrowDown:i-1,ArrowRight:i+1,ArrowUp:i+1,Home:0,End:rows.length-1,
      Escape:rows.findIndex(r=>r[0]===hy.wf.exit_ts)}[ev.key];
    if(to==null) return;
    ev.preventDefault();
    const row=rows[Math.max(0,Math.min(rows.length-1,to))];
    if(row) moveDrag(row[0]);
  };
  let pulling=false;
  const pointer=(ev,type)=>{
    if(!hy) return;
    if(hy.tool==='drag'){
      if(type==='down'){pulling=true; at('[data-rchart]').setPointerCapture?.(ev.pointerId);}
      if(type==='up'||type==='out'&&!pulling){pulling=false; return;}
      if(!pulling) return;
      const row=nearest(ev); if(row) moveDrag(row[0]);
      return;
    }
    if(hy.tool!=='hold') return;
    /* Hovering reads a bar the scrubber has revealed, and leaving gives the cells
       back to the scrubber. */
    if(type==='out'){if(!at('[data-rchart]').contains(ev.relatedTarget)) seek(Number(scrub.value)); return;}
    const row=nearest(ev);
    if(row&&row[0]<=frame.points[Number(scrub.value)][0]) follow(row[0]);
  };
  /* Sync once on open. The cards render hidden and are revealed by seek, so
     without this the strip would stay blank until the first interaction even
     though the scrubber already sits at the end with everything reached. One
     source of truth for "what is revealed at frame i" rather than two. */
  seek(Number(scrub.value));
  /* Dragging dismisses the parked card: the reader has taken the timeline back
     into their own hands, and a card naming the instant they scrubbed away from
     would be describing somewhere the chart no longer is. */
  const scrubbed=()=>{idle();focus(null);seek(Number(scrub.value));};
  /* The frame loop, from bar `from`: the scrubber's bar on a press, and the
     loop's own unrounded position when it carries on after a redraw or a speed
     change. */
  const run=from=>{
    play.classList.add('playing');
    /* Pressing play dismisses the parked card. It is the answer to "I have read
       this, continue" -- leaving it up would have it hang over a moving chart
       and describe an instant the replay has left. */
    focus(null);
    const max=Number(scrub.max);
    let last=null;
    position=from;
    /* Bars per millisecond from the LENGTH, so the setting means "this replay in
       REPLAY_SECONDS/speed" rather than "this many ms per bar". */
    const rate=barsPerMs(frame.points.length, REPLAY_SECONDS,
                         Number(speed.value));
    /* The bar to halt on, from the CURRENT bar. nextStop is exclusive, so
       standing on a stop and pressing play looks past it to the next one.
       FLOORED, because a resume starts between bars: at 8.6 the bar playback
       stands on is 8, and a stop at 9 is still ahead of it. */
    const stops=at('#rstops');
    const halt=stops.checked
      ?nextStop(frame.events,Math.floor(position)):null;
    const tick=(now)=>{
      if(timer===null) return;                     /* stopped mid-frame */
      /* A redraw for another tab took the panel away, and nothing rebinds it. */
      if(!root.isConnected){timer=null; return;}
      if(last===null) last=now;
      position+=(now-last)*rate;
      last=now;
      /* A stop is honoured BEFORE the end check, so an event on the last bar
         parks on its card instead of being overtaken by the finish. */
      if(halt!==null&&position>=halt){
        scrub.value=String(halt);seek(halt);idle();
        /* The card for the bar just landed on: its last event, which is the one
           the strip marks `now`, so the overlay cannot describe a different event
           than the one highlighted below it. */
        const hit=frame.events.filter(e=>e.bar===halt);
        /* Closing THIS card carries on, because playback is what raised it. The
           resume is `toggle` itself rather than a copy of the loop: one
           entry point, so dismissing a card and pressing play cannot diverge --
           and the handler already re-derives the next stop from where we now
           stand, which is what carries the replay to the following event. */
        focus(hit.length?hit[hit.length-1]:null,()=>toggle());
        return;
      }
      if(position>=max){
        /* Loop rather than stop, when asked. A short trade is 20-odd bars, which
           is over in a few seconds -- watching it twice is often how the shape
           registers. */
        const loop=at('#rloop');
        if(loop.checked){position=0;}
        else{scrub.value=String(max);seek(max);idle();return;}
      }
      /* The range input is integral, so it tracks the nearest bar while the
         drawing follows the fraction -- the scrubber stays a bar selector. */
      scrub.value=String(Math.round(position));
      seek(position);
      timer=requestAnimationFrame(tick);
    };
    timer=requestAnimationFrame(tick);
  };
  const toggle=()=>{
    if(timer!==null){idle();return;}
    /* Restart from the beginning when the cursor is already at the end,
       otherwise pressing play on a finished replay does nothing visible. */
    if(Number(scrub.value)>=Number(scrub.max)) scrub.value='0';
    run(Number(scrub.value));
  };
  /* A new rate from where playback stands: stop the loop and run it again from
     its own position, which the rate is read at the start of. */
  const respeed=()=>{if(timer!==null){stop();run(position);}};
  /* Jump to either end, or to an event. Stops playback first: leaving a timer
     running would have it march away from the position just asked for. The
     annotation cards carry data-rseek too, which makes the strip a table of
     contents. */
  const jump=el=>{idle();
    scrub.value=el.dataset.rseek;seek(Number(scrub.value));
    /* Clicking an event's own card raises the overlay for it; the end and start
       buttons carry no timestamp and simply clear it. */
    const ts=Number(el.dataset.rts);
    const hit=frame.events.filter(e=>e.ts===ts);
    focus(hit.length?hit[0]:null);};
  /* Dismissing RESUMES. The card is what playback stopped for, so closing it is
     the reader saying "read it, carry on", as its aria-label says ("dismiss and
     continue"), and the control that continues sits where the reader is already
     looking rather than on the play button.

     Only in the parked-by-playback case: a card raised by CLICKING an event in
     the strip is a lookup, not a pause, and starting playback from it would march
     the chart away from the bar just asked for. Every other clear (a scrub,
     pressing play) just hides the card. */
  const dismiss=()=>{const resume=resumeCard; focus(null); if(resume) resume();};
  /* Where the panel stands, for the panel a redraw draws for the same replay to
     carry on from: playing from its loop's position, or halted under an event's
     card, which dismissing resumes from when playback raised it. Null when idle. */
  const held=()=>timer!==null?{position}:card&&{ts:card.ts,resumes:!!resumeCard};
  const carry=h=>{
    if(h.ts==null) return run(h.position);
    const e=frame.events.find(ev=>ev.ts===h.ts);
    if(e) focus(e,h.resumes?()=>toggle():null);
  };
  return {key:root.dataset.rpanel, stop, held, carry, toggle, scrubbed, respeed, jump, dismiss,
    pointer, nudge, reset:()=>hy&&moveDrag(hy.wf.exit_ts), whatif:!!toggled&&!toggled.disabled,
    kind:hy?ruleKind(hy.wf):null};
}

/* What the panel's controls do, for the tabs that draw one (Trades, Holdings) to
   run through the shell's listeners. A `press`, because the event cards are
   role=button and Enter and Space have to work. */
export const REPLAY_ACTIONS={
  click:{'data-rplay':()=>panel?.toggle(),'#rfx':()=>panel?.dismiss(),
    /* The what-if's controls are a state change each, so a redraw: the toggle, the
       tool, the horizon and which bars a rule is checked on. */
    '#hyon':(el,ev,ctx)=>{HY.on=!HY.on; ctx.draw();},
    'data-hytool':(el,ev,ctx)=>{HY.tool=el.dataset.hytool; ctx.draw();},
    'data-hyhz':(el,ev,ctx)=>{HY.horizon=el.dataset.hyhz; ctx.draw();},
    'data-hycheck':(el,ev,ctx)=>{HY.rules.days.check=el.dataset.hycheck; ctx.draw();},
    '#hyreset':()=>panel?.reset()},
  press:{'data-rseek':el=>panel?.jump(el)},
  /* A rule's field is read on every keystroke, and kept for the next trade of its
     kind; the field is `data-bound`, so the redraw writes what was typed. */
  input:{'#rscrub':()=>panel?.scrubbed(),
    'data-hyrule':(el,ev,ctx)=>{HY.rules[el.dataset.hykind][el.dataset.hyrule]=el.value; ctx.draw();}},
  change:{'#rspeed':()=>panel?.respeed()},
  keydown:{'data-hygrip':(el,ev)=>panel?.nudge(ev)},
  /* H, anywhere off a field, while a panel that can draw a what-if is open. */
  keys:{h:(el,ev,ctx)=>{if(!panel?.whatif) return; ev.preventDefault(); HY.on=!HY.on; ctx.draw();}},
  pointerdown:{'data-rchart':(el,ev)=>panel?.pointer(ev,'down')},
  pointermove:{'data-rchart':(el,ev)=>panel?.pointer(ev,'move')},
  pointerup:{'data-rchart':(el,ev)=>panel?.pointer(ev,'up')},
  pointerout:{'data-rchart':(el,ev)=>panel?.pointer(ev,'out')},
};

/* The open replay's key, IN the hash (`#replay=`): which chart is open is
   navigational, so a link to "that trade's chart" survives a reload. Healed
   against the payload's replays before the URL is written. Trades and Holdings
   both open replays, so the key is the replay's and not either tab's. A scrubber
   POSITION would not belong in the hash: that is an inspection inside an open
   panel, not which panel is open. */
export const R={replay:null};
/* A panel's fields, which the tab drawing it keeps across a redraw. The scrubber's
   subject is its replay's key, so another replay opens at its own end and not at
   the bar this one was left on. */
export const REPLAY_FIELDS=['rscrub','rspeed','rloop','rstops','hytarget','hystop','hydays',
  'hyclock'];

/* A row's or a card's replay toggle, as a calendar day is: a pure redraw, since
   every bar is already in the payload, so opening a chart costs no request. Trades
   and Holdings both carry it. */
export function toggleReplay(el,ev,ctx){
  const k=el.dataset.replay;
  R.replay=R.replay===k?null:k;
  ctx.draw();
}

/* Mounts the panel the draw just wrote, after it writes it: a panel is an
   instance owning its timer, which its controls drive. The panel it replaces, when
   the same replay is redrawn under it, hands over where it stood (`held`): a loop
   carries on from where it stood, not from the bar the scrubber held (which
   `restoreInputs` put back, and which can be half a bar ahead), and a card stays
   up; any other loop stops with the panel it drove. */
export function bindReplayControls(){
  const key=panel?.key, held=panel?.held();
  panel?.stop();
  const root=document.querySelector('[data-rpanel]');
  panel=root&&mount(root);
  drawn=null;
  if(held&&panel?.key===key) panel.carry(held);
}

export function replayPanel(rp,label,valueHtml){
  const bars=`${rp.bars} bars`;
  /* With no open date, a replay with a fill on record is a card's held from before
     the archive, and one with none a snapshot's. */
  const when=rp.opened_ts==null&&!rp.fills.length?'entry date unknown — every bar held'
    :`${esc(openedDay(rp.opened_ts,etStamp))}${
      rp.closed_ts!=null?` → ${esc(etStamp(rp.closed_ts))}`:' → open'}`;
  return `<div class="replay" data-rpanel="${esc(rp.key)}"><div class="crow">
    <div><div class="kicker">replay · ${esc(rp.underlying||'?')}${
      rp.strikes.length?' underlying':''}</div>
      <div class="sub mono">${when} · ${esc(bars)} · times ET</div></div>
    <div class="pills"><span class="pill">${esc(label)} ${valueHtml}</span></div>
  </div>${replayChart(rp)}
  <div class="note">${replayNote(rp)}</div></div>`;
}

/* Where a band read its vol (`replay.BandFrom`), as the legend says it and as the
   note explains it. The vol at the money is the underlying's expected move; a
   strike's own carries its skew, so a band read from the strikes held is said to
   be, on the chart and not only behind a tip. */
const BAND_KEY={money:'1 SD',strikes:'1 SD, from your strikes',
  both:'1 SD, partly from your strikes'};
const FROM_STRIKES=`the vol implied by the strikes you held, which away from the money
  carries their skew: below the market it draws the band wider than the
  underlying's own expected move, and above it narrower`;
const BAND_WHY={
  money:`Its vol is the one implied by the option nearest the money on that expiry, which
    is what states an underlying's expected move.`,
  strikes:`The journal holds no price for an option at the money on that expiry, so its
    vol is ${FROM_STRIKES}.`,
  both:`Its vol is the one implied by the option nearest the money on that expiry
    where the journal holds its price. Elsewhere it is ${FROM_STRIKES}.`,
};

/* What the chart's line is, and how far to trust what is drawn over it: the
   strikes and the model explained only for a replay that draws them, which a
   stock's replay does not, and one with no band draws no model. */
function replayNote(rp){
  const hidden=`Everything that states a fact about the trade is hidden ahead of the
     scrubber, so a replay cannot show you its own outcome.`;
  const modelled=!rp.band.length?'':`Expected move and eff &Delta; are MODELLED, so they are estimates. The
     card above states the figure the broker billed.
     <br><br>The expected move is one standard deviation, either side of each
     bar's price, to the nearest expiry held. ${BAND_WHY[rp.band_from]}
     <br><br>Eff &Delta; is from the vol implied by your own contracts' closes and
     by your fills.`;
  if(!rp.strikes.length) return hidden+(modelled&&infoTip(modelled));
  return `The line is the UNDERLYING's price, not the option's.${infoTip(
    `The underlying is what the strikes are read against. Each strike spans only the
     period it was held; hue says put or call, and a dashed one was bought rather
     than sold.
     <br><br>${hidden}${modelled&&`
     <br><br>${modelled}`}`)}`;
}

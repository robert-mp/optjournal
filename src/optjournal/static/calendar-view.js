/* The Calendar tab: the month as a grid of days, each day's realised P&L, and the
   day's fills listed under the grid when one is picked. */

import {compact, dayLabel, esc, infoTip, monthLabel, plural, shortDay} from './format.js';
import {estMark, legRow} from './components.js';
import {S, amountOf, moneyOf, signedMo} from './state.js';

/* The Calendar's own state: the day whose fills are listed under the grid. IN
   the hash (`#calday=`), because which drill-down is open is navigational: a link
   to "that day" should survive a reload. Healed against the payload, because a
   day from another month means nothing here. */
export const C={calday:null};

/* ------------------------------------------------ calendar */
export function calendar(){
  const s=S.state.stats;
  const by={}; s.days.forEach(dy=>by[dy.day]=dy);
  /* Under "All time" the payload's days span the whole account, but a grid can
     only draw one month, so it lands on the newest month that actually HAS a day
     rather than the current month, which may have none. */
  const active=s.days.map(dy=>dy.day.slice(0,7)).sort();
  /* A calday names the month to show, and outranks the selected month, so its
     panel always sits under its own grid with its cell highlighted. It only
     reaches here having survived the redraw's heal, which proves it is in
     `s.days`, so the month it names is inside the period and its grid cannot come
     back empty. */
  const month=C.calday?C.calday.slice(0,7)
    :S.state.selected_month||active[active.length-1]||S.state.current_month;
  if(!month) return `<div class="card"><div class="empty">No months with trades</div></div>`;
  const [Y,M]=month.split('-').map(Number);
  const first=new Date(Y,M-1,1), lead=first.getDay(), len=new Date(Y,M,0).getDate();
  /* The grid's own month (`s.months`), not the payload's period-wide totals,
     which under "All time" cover the account's whole life. A month with no day on
     record booked nothing. */
  const mt=s.months[month]
    ||{realized:{base:0,native:null,ccy:null},green_days:0,red_days:0};
  const pl=signedMo(mt.realized);

  const cells=[];
  for(let i=0;i<lead;i++) cells.push(`<div class="day void"></div>`);
  for(let d=1;d<=len;d++){
    const key=`${Y}-${String(M).padStart(2,'0')}-${String(d).padStart(2,'0')}`;
    const dy=by[key];
    const k=!dy?'':dy.green?'g':dy.red?'r':'';
    /* A day with fills is a drill-down target: clicking it lists that day's
       trades below the calendar. Only days with activity get the handler --
       an empty day has nothing to show, and making it clickable would
       promise detail that does not exist. */
    const sel=C.calday===key?' selected':'';
    /* A button to the keyboard as well as the pointer, as the Market strip's days
       are: without the role and the tab stop, the drill-down opens only with a
       mouse. */
    const fills=dy?plural(dy.trades,'fill'):'';
    /* BOTH forms of the figure, and the stylesheet shows one: the amount where it
       fits, `compact` on a phone, where the full amount is clipped. The label is
       what a screen reader hears either way, and it has the exact one. */
    const est=estMark(dy&&dy.pnl_estimated);
    const fig=k?`<span class="dplw">${est}${moneyOf(dy.realized)}</span><span class="dpln">${
      est}${compact(amountOf(dy.realized))}</span>`:'—';
    cells.push(`<div class="day ${k}${dy?' clk':''}${sel}"${dy?` data-calday="${key}"
      role="button" tabindex="0" aria-pressed="${sel?'true':'false'}" aria-label="${
      esc(`${dayLabel(key)}: ${fills}${k?', '+moneyOf(dy.realized):''}${
        k&&dy.pnl_estimated?', estimated':''}`)}"`:''}>
      <div class="top"><span class="dnum">${d}</span>
        <span class="dct">${fills}</span></div>
      <div class="dpl fig ${dy&&!k?'dim':''}">${dy?fig:'<span class="dim2">—</span>'}</div>
    </div>`);
  }
  /* No chevrons of its own: the header's stepper already walks `month_range`,
     and one state wants one control. */
  return `
  <div class="card">
    <div class="crow"><div><h2>${esc(monthLabel(month))}${infoTip(
      `Each day carries the P&amp;L IBKR booked on its fills, a partial close
       included. A day with only opening fills shows the activity and a dash, not
       money.`)}</h2>
      <div class="sub">Daily realised P&L.</div></div>
      <div class="pills">
        <span class="pill">Month P/L <b class="${pl.cls}">${pl.text}</b></span>
        <span class="pill" data-days="green">Green days <b>${mt.green_days}</b></span>
        <span class="pill" data-days="red">Red days <b>${mt.red_days}</b></span>
      </div></div>
    ${!S.state.selected_month&&active.length?`<div class="note">Showing <b>${esc(monthLabel(month))}</b>,
      the most recent month with activity — step back from All time to walk the rest.</div>`:''}
    <div class="cal">${['Sun','Mon','Tue','Wed','Thu','Fri','Sat']
      .map(d=>`<div class="dow caps">${d}</div>`).join('')}</div>
    <div class="cal mt-s0">${cells.join('')}</div>
    ${dayDetail()}
  </div>`;
}

function dayDetail(){
  /* The clicked day's trades, from the leg data already in the payload --
     no extra request. The server sends each leg as a row per IBKR trade date,
     the day the cell's money is booked on, so a day lists the fills its cell
     counts: an opening day shows its fills beside a dash, an evening fill is on
     the next session's day as its money is, and an order filled over two days
     is on each with that day's fills. The panel says which day it describes
     rather than leaving the reader to infer it from the highlight. */
  const key=C.calday;
  if(!key) return `<div class="note">Click a day with fills to see its trades.</div>`;
  const groups=S.state.strategies;
  const rows=[];
  groups.forEach(g=>g.orders.forEach(o=>o.legs.forEach(l=>{
    if(l.trade_date===key) rows.push({g,o,l});
  })));
  if(!rows.length) return `<div class="note">No trades to list for ${esc(shortDay(key))}.</div>`;
  const fills=rows.reduce((n,{l})=>n+l.fills,0);
  return `<div class="grp">
    <div class="gh"><span class="gl mono">${esc(shortDay(key))} · ${plural(fills,'fill')}</span>
      <button class="linkish" data-calday-clear="1">clear</button></div>
    ${rows.map(({g,l})=>legRow(l,
      `<span class="dim lbl-sm">${esc(g.label)}</span>`)).join('')}
  </div>`;
}
export const calendarView={tab:'calendar',label:'Calendar',rail:'calendar',
  icon:'M4 6h16v14H4z M4 11h16 M9 3v4 M15 3v4',render:calendar,
  url:{
    /* Validated against the payload when it heals, not here: a day from another
       month means nothing in this one, and the hash is read before the state it
       would check. */
    read(hs){C.calday=hs.get('calday')||null;},
    write(hs){if(C.calday) hs.set('calday',C.calday);},
    /* A day the payload holds no fills for cannot be drilled into, so it heals out
       of the URL rather than sitting there describing nothing. Before the URL is
       written, so the stale key never reaches the address bar. */
    heal(){if(C.calday&&!S.state.stats.days.some(dy=>dy.day===C.calday)) C.calday=null;},
  },
  /* The day's month, which a link naming the day and no month is read for. A step
     to another period leaves the day, which names nothing there. */
  period:{month:()=>C.calday&&C.calday.slice(0,7),leave(){C.calday=null;}},
  /* The drill-down is a pure redraw, no request -- the leg data is already in the
     payload. Pressing the selected day again clears it. */
  actions:{
    press:{'data-calday':(el,ev,ctx)=>{const k=el.dataset.calday;
      C.calday=C.calday===k?null:k; ctx.draw();}},
    click:{'data-calday-clear':(el,ev,ctx)=>{C.calday=null; ctx.draw();}},
  }};

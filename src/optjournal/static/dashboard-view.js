/* The Dashboard: the period's figures as the tiles the reader chose, and the
   performance curve under them. */

import {CHART, lineFrame, provisionalBanner} from './components.js';
import {dayLabel, esc, infoTip, monthLabel, num, pct, plural, shortDay, signedPct,
  statCard, statsGrid} from './format.js';
import {S, TILE_LABELS, basisOf, cash, ccyNote, moneyOf, signedMo, tileKeys} from './state.js';

/* The period tiles over one period's stats `s`, keyed by tile. A function of `s`
   so the month grid and the year scorecard draw the same cards. */
function tileRegistry(s){
  const nl=s.net_liq_base;
  /* Keyed by tile and drawn in the reader's order (`tileKeys`). Each renderer is
     handed its label from state.js's TILE_LABELS, the list the Settings chooser
     shows, and its key. The registry takes the period's stats because every figure
     needs them. Every tile, Net P&L included, takes one cell of a
     uniform grid, so the order the reader chooses is the order shown. */
  const signedTile=(k,mo,note,key)=>{const f=signedMo(mo);
    return statCard(k,f.text,note,f.cls,key);};
  /* A side with closes but none of its own says so (`none yet`, `4 closed, none at
     a loss`), since a dash reads as a figure that failed to load and no loss is a
     fact. With nothing closed the dash stays. False otherwise, for the tile's own
     figure to follow. */
  const noneOn=(k,count,at,key,v='none yet')=>count===0&&s.closes>0
    &&statCard(k,`<span class="nil">${v}</span>`,`${s.closes} closed, none at a ${at}`,'',key);
  const R={
    net_pnl:(k,key)=>signedTile(k,s.net_pnl,'realised per fill, net of commission',key),
    /* Closes as stats.py's module docstring defines them, the population the
       wins, losses and averages measure, not fills. */
    trades:(k,key)=>statCard(k, s.closes,
      `${plural(s.total_trades,'fill')}, ${plural(s.orders,'order')}`,'',key),
    /* As the Annual and Month tables print it, a charge positive and a credit
       (IBKR's adjustment of a per-order minimum) with its minus. Tinted as a cost,
       or as a gain when the period nets a credit, so it never sits untinted in a
       row of tinted tiles. */
    commissions:(k,key)=>statCard(k, moneyOf(s.commissions),
      basisOf(s.commissions)+' · stated by IBKR',
      s.commissions.base<0?'pos':s.commissions.base>0?'neg':'',key),
    /* No account-level fees tile: market-data and custody charges carry no asset
       category, so they are outside this panel's scope, one category's trades and
       commission. The Costs tab itemises them. */
    wins:(k,key)=>statCard(k, s.wins, 'closed at a profit',
      s.wins?'pos':'',key),
    losses:(k,key)=>statCard(k, s.losses, 'closed at a loss',
      s.losses?'neg':'',key),
    win_rate:(k,key)=>statCard(k, pct(s.win_rate),
      s.closes?plural(s.closes,'close'):'nothing closed yet',
      '',key),
    avg_win:(k,key)=>noneOn(k,s.wins,'profit',key)||signedTile(k, s.avg_win, 'per close',key),
    avg_loss:(k,key)=>noneOn(k,s.losses,'loss',key)||signedTile(k, s.avg_loss, 'per close',key),
    gain:(k,key)=>nl!=null
      ? statCard(k, signedPct(s.gain_pct_of_net_liq,2).text,
          `NAV ${cash(nl)} · ${shortDay(s.net_liq_date)}`,
          signedPct(s.gain_pct_of_net_liq,2).cls,key)
      : statCard(k, '—',
          'enable Net Asset Value (NAV) in Base on the Flex query', 'dim2',key),
    /* The ratio is tinted by which side of 1 it falls, not by its sign: it is not a
       signed amount, so a `+` before it would be wrong, and
       0.8 is a loss-making book even though the number is positive. With no loss
       there is no ratio, so the tile is empty by the losing side's rule. */
    profit_factor:(k,key)=>{
      const pf=s.profit_factor;
      return noneOn(k,s.losses,'loss',key,'no losses')||statCard(k,
        pf!=null?num(pf,2):'—',
        pf!=null?`gross won over gross lost · ${plural(s.closes,'close')}`:'nothing closed yet',
        pf==null?'':pf>1?'pos':pf<1?'neg':'',key);},
    avg_pnl:(k,key)=>signedTile(k, s.avg_pnl,
      'per close, scratches included',key),
    open_premium:(k,key)=>signedTile(k, s.open_premium,
      'collected on shorts, paid on longs · not in Net P&L until it closes'+(s.open_premium_unknown
        ?` · ${plural(s.open_premium_unknown,'open contract')} of unknown cost left out`:''),key),
    open_positions:(k,key)=>statCard(k, s.open_positions,
      `${plural(s.open_episodes,'open contract')}, a multi-leg strategy counted once`,
      '',key),
    green_days:(k,key)=>statCard(k, s.green_days,
      'days whose realised P&L closed above zero', s.green_days?'pos':'',key),
    red_days:(k,key)=>statCard(k, s.red_days,
      'days whose realised P&L closed below zero', s.red_days?'neg':'',key),
    orders:(k,key)=>statCard(k, s.orders, 'orders filled', '',key),
    /* A strategy tile names a SHAPE and carries its money underneath, because the
       name is the answer and the sum is its evidence -- a tile reading only
       "Strangle" asks the reader to trust it. Summed, not averaged: see
       stats.strategy_ranking. Worst is absent rather than equal to best when one
       strategy made every close, and says so. */
    best_strategy:(k,key)=>stratTile(k, s.best_strategy, key,
      'nothing closed yet'),
    worst_strategy:(k,key)=>stratTile(k, s.worst_strategy, key,
      s.best_strategy?'only one strategy closed anything':'nothing closed yet'),
    largest_win:(k,key)=>noneOn(k,s.wins,'profit',key)||signedTile(k, s.largest_win,
      'the best single close',key),
    largest_loss:(k,key)=>noneOn(k,s.losses,'loss',key)||signedTile(k, s.largest_loss,
      'the worst single close',key),
  };
  function stratTile(k,rk,key,none){
    const f=rk&&signedMo(rk.pnl);
    return rk
      ? statCard(k,`${esc(rk.label)}<span class="vsub ${f.cls}">${f.text}</span>`,
          `${plural(rk.decided,'close')}, realised P&L summed`,'sm',key)
      : statCard(k,'—',none,'dim2',key);
  }
  return R;
}

export function dashboard(){
  const st=S.state, s=st.stats;
  const label=monthLabel(st.selected_month);
  const R=tileRegistry(s);
  const cards=tileKeys().map(key=>R[key](TILE_LABELS[key],key));

  /* The `.sub` caption says something only when it is unusual (a restatement
     rate, unsettled fills), so an empty caption means nothing about these figures
     needs a note. The scope sits behind the heading's `i`.

     This note is JS above the return, not an HTML comment in the template: an
     HTML comment there ships to the client, and a backtick inside one ends the
     template literal. */
  return `
  <div class="card">
    <div class="crow"><div><h2>${esc(label)} Statistics${infoTip(
      `${esc(S.state.pnl_rule)}
        <br><br>Wins and losses count <b>closes</b>. ${esc(S.state.close_rule)}`
      +` <br><br>Scope: ${esc(s.asset_category)} trades and commission only.
        Account-level fees and other instruments are on the Costs tab.`)}</h2>
      <div class="sub">${esc(ccyNote())}${provisionalBanner(s.same_session)}</div></div>
      <div class="pills">
        ${S.type?`<span class="pill" title="Every trade-derived figure below is
          restricted to this subset.">filter <b>${esc(st.trade_type_label)}</b></span>`:''}
        ${tileKeys().includes('open_positions')?'':`<span class="pill" title="Open
          positions, with a multi-leg strategy counted once: ${
          plural(s.open_episodes,'open contract')} across ${
          plural(s.open_positions,'position')}, grouped the way Holdings groups them."
          >open <b>${s.open_positions}</b></span>`}
      </div></div>
    ${statsGrid(cards)}
    ${s.closes===0?`<div class="note">Nothing has closed yet, so the
      outcome figures are empty rather than zero.${infoTip(
      `Win Rate, Avg Win and Avg Loss wait for the first close, and Net P&amp;L
       starts with it. ${esc(S.state.close_rule)}
       <br><br>${s.open_premium.base?`The ${moneyOf(s.open_premium)} net premium in
       ${plural(s.open_positions,'open position')} is not profit until ${
       s.open_positions===1?'it closes':'they close'}.`
       :`The open position${s.open_positions===1?' is':'s are'} under <b>Holdings</b>.`}`
      )}</div>`:''}
  </div>
  <div class="card">
    <div class="crow"><div><h2>${esc(label)} Performance</h2>
      <div class="sub">Realised P&amp;L added up day by day, one dot per day with a
        fill.</div></div></div>
    ${chart(s.days)}
  </div>
  ${st.year?yearScorecard(st.year):''}`;
}

/* The selected month's whole year, in the dashboard's own tiles. A fixed set, not
   the reader's order, which arranges the month above. No `data-tile` key: that
   names the chooser's tiles, and these are not them. */
const YEAR_TILES=['net_pnl','trades','win_rate','profit_factor',
  'avg_win','avg_loss','commissions','gain'];
function yearScorecard(y){
  const R=tileRegistry(y);
  return `<div class="card">
    <div class="crow"><div><h2>${esc(y.month)} Scorecard</h2>
      <div class="sub">The whole year so far, counted the same way.</div></div></div>
    ${statsGrid(YEAR_TILES.map(key=>R[key](TILE_LABELS[key],'')))}
  </div>`;
}

/* ------------------------------------------------ chart (inline SVG) */
function chart(days){
  if(!days.length) return `<div class="empty">No fills in this period</div>`;
  /* Each point's running total is a Money, so its tooltip prints by the rule the
     day cells use; the line is drawn from its base. */
  const pts=days.map(dy=>({x:dy.day,y:dy.cumulative.base,n:dy.trades,total:dy.cumulative}));
  const {W,H,PT,PB}=CHART;
  const {sx,sy,svg}=lineFrame(pts.map(pt=>pt.x),pts.map(pt=>pt.y).concat([0]),0.12,
    'Running total of realised P&L over the period');
  const line=pts.map((pt,i)=>`${i?'L':'M'}${sx(i).toFixed(1)},${sy(pt.y).toFixed(1)}`).join('');
  const area=pts.length>1
    ? `${line}L${sx(pts.length-1).toFixed(1)},${sy(0).toFixed(1)}L${sx(0).toFixed(1)},${sy(0).toFixed(1)}Z`
    : '';
  /* No rule at zero: the area below zero and every dot below it take the loss
     colour, so the series' sign already shows, and zero gets a labelled gridline
     (the domain includes 0, and niceTicks puts a tick on it). */
  const dots=pts.map((pt,i)=>`<circle class="cdot ${pt.y<0?'neg':'pos'}"
     cx="${sx(i).toFixed(1)}" cy="${sy(pt.y).toFixed(1)}" r="3.5"
     ><title>${esc(dayLabel(pt.x,true))} · total ${moneyOf(pt.total)} (${plural(pt.n,'fill')})</title></circle>`).join('');
  /* The sign is in the fill, without cutting the area path: the one path is
     painted twice, each clipped to the half-plane on one side of zero, the chart
     line's colour above and the loss colour below. So a series that crosses zero
     any number of times needs no crossing points found. `y2` on the gradients is
     the zero line rather than the viewBox edge, so each fade is measured from
     break-even. A series on one side of zero leaves the other clip nothing to
     paint, so there is no `crosses` branch. */
  const z=sy(0).toFixed(1);
  return svg(`<defs>
      <linearGradient id="gpos" gradientUnits="userSpaceOnUse"
        x1="0" x2="0" y1="${PT}" y2="${z}">
        <stop class="gpos" offset="0%" stop-opacity=".28"/>
        <stop class="gpos" offset="100%" stop-opacity="0"/></linearGradient>
      <linearGradient id="gneg" gradientUnits="userSpaceOnUse"
        x1="0" x2="0" y1="${z}" y2="${H-PB}">
        <stop class="gneg" offset="0%" stop-opacity="0"/>
        <stop class="gneg" offset="100%" stop-opacity=".26"/></linearGradient>
      <clipPath id="cabove"><rect x="0" y="0" width="${W}" height="${z}"/></clipPath>
      <clipPath id="cbelow"><rect x="0" y="${z}" width="${W}"
        height="${(H-Number(z)).toFixed(1)}"/></clipPath>
    </defs>
    ${area?`<path d="${area}" fill="url(#gpos)" clip-path="url(#cabove)"/>
      <path d="${area}" fill="url(#gneg)" clip-path="url(#cbelow)"/>`:''}
    <path class="cline pos" d="${line}" fill="none"
      clip-path="url(#cabove)"/>
    <path class="cline neg" d="${line}" fill="none"
      clip-path="url(#cbelow)"/>
    ${dots}`);
}

export const dashboardView={tab:'dashboard',label:'Dashboard',rail:'dashboard',
  icon:'M4 4h6v6H4z M14 4h6v6h-6z M4 14h6v6H4z M14 14h6v6h-6z',render:dashboard};

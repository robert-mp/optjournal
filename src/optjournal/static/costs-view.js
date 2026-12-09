/* The Costs tab answers one question, what has the broker cost me, and its whole
   design is about not overstating the answer.

   Three rules run through it:

   1. THE SCOPE IS THE READER'S. The options (`scope.COST_OPTIONS`) are not
      mutually exclusive, so the control is a multi-select (`.multi`) rather than
      a segmented `.seg`. The server owns the default and echoes back the scope it
      measured, so a caption can never name a scope the figures did not come
      from.
   2. CHARGED AND ESTIMATED NEVER MERGE SILENTLY. Part of this account's friction
      is the AutoFX rate markup, which IBKR never itemises in any currency. The
      headline prints the midpoint of its range because a headline has to print
      something, and the range sits immediately beneath it.
   3. A COST IS SHOWN IN THE CURRENCY IT WAS BILLED IN. `Charge` carries the whole
      per-currency ledger, so widening the scope adds a line per currency instead
      of collapsing exact charges into one restatement. The base total is
      labelled as the translation it is. */

import {dp, esc, infoTip, num, pct, plural, shortDay, tipped} from './format.js';
import {BASE, DISP, S, cash, ccyNote, moneyOf} from './state.js';

/* The Costs tab's selection: an array, because it is a multi-select over options
   that are not mutually exclusive (`scope.COST_OPTIONS`). Null means "not
   chosen", which the server answers with its own default (`scope.DEFAULT_COSTS`),
   so the page holds no copy of that decision. Kept out of the shell's `type`, the
   single-select the other tabs share: "pick one" and "pick any" cannot share a
   state key without one of them lying about the other. */
export const K={cost:null};
/* Which sections' refunded lines the reader has open (`refundedLines`). */
const OPEN={};

/* The lit chips, from the SERVER's answer, not K.cost: with nothing chosen
   K.cost is null and the server applied its own default, so reading local state
   would leave every chip unlit on first load while the figures below described a
   real scope, and the first click would discard that default instead of adding
   to it. */
function costOn(){
  const csc=S.state.broker_costs.scope;
  const on=new Set(csc.categories);
  if(csc.subset) on.add(csc.subset);
  return on;
}
/** The scope selector, its options the server's (`broker_costs.options`): the
 * ones that ARE asset categories, plus 0DTE, which is not (it is a subset of
 * options), so it renders as a modifier (dashed) and narrows whatever categories
 * are in scope rather than adding one. */
function costScope(){
  const bc=S.state.broker_costs, csc=bc.scope, on=costOn();
  return `<div class="filters">
    <div><div class="flabel">Costs to include</div>
      <div class="multi">${bc.options.map(({key,label,subset:sub,offerable,note})=>{
        const sel=on.has(key);
        return `<button data-cost="${esc(key)}" class="btn sm${
          sub?' subset':''}" aria-pressed="${sel}" ${offerable?'':'disabled'} title="${esc(
          note)}">${esc(label)}</button>`;
      }).join('')}</div></div>
  </div>${costScopeNote(csc)}`;
}
/* Names a subset in force, and is empty otherwise. That fees never narrow with
   the selection is said on the account-level aside's own caption, beside the
   figures it is about. */
function costScopeNote(csc){
  return csc.is_subset?`<div class="note"><b>${esc(csc.subset)} only.</b> Commission and taxes
    are restricted to those round trips.</div>`:'';
}

/** One line per currency a cost was actually billed in, plus the base
 * translation labelled as derived. This is what `Charge` buys over `Money`:
 * under a mixed scope the ledger survives where a single figure cannot. */
function ledger(ch){
  const rows=Object.entries(ch.charged);
  if(!rows.length) return '';
  /* One charge in the display currency needs no reconciliation line: the charge
     IS the figure, and adding "= €15.16" beside "$17.46" when the reader asked
     for dollars would restate the very number they came for. */
  const single=rows.length===1&&rows[0][0]===DISP();
  return `<div class="ledger">
    ${rows.map(([c,a])=>`<span class="amt fig"><span class="c">${esc(c)}</span>${
      esc(num(a,dp(a)))}</span>`).join('')}
    ${!single?tipped('amt calc fig',`= ${cash(ch.base)}`,`The base-currency translation:
      each charge converted at IBKR's own rate for its own date, then summed.
      Addable, and never exactly what left the account.`):''}
  </div>`;
}

export function costs(){
  const bc=S.state.broker_costs;
  const CT=bc.totals, F=CT.friction;
  if(bc.empty) return costScope()
    +`<div class="card"><div class="empty">Nothing in this selection</div></div>`;
  /* The headline is ONE figure. Its range and its composition are both one hover
     away, and the line under it states the split unconditionally -- so the number
     can be read quickly and cannot be mistaken for a measurement. */
  const est=F.estimated_mid_base;
  return `${costScope()}
  <div class="card">
    <div class="crow"><div><h2>Broker cost${F.is_estimated?infoTip(`Part of this total was
      never itemised by IBKR. The AutoFX rate markup is estimated between two rates:
      ${esc(bc.notes.rates)}. The figure shown is the midpoint of
      ${cash(F.total_low_base)}–${cash(F.total_high_base)}.`,false):''}</h2>
      <div class="sub">${esc(costPeriod(bc))} ·
        ${plural(CT.fills,'fill')} · ${esc(bc.scope.label)}${
          ccyNote()?` · ${esc(ccyNote())}`:''}</div></div>
      <div class="pills">
        ${tipped('pill',`charged <b>${cash(F.stated.base)}</b>`,`What IBKR billed, summed from
          the per-currency charges below. A measurement, not an estimate.`)}
        ${F.is_estimated?tipped('pill',`estimated <b>${cash(est)}</b>`,`The AutoFX rate markup on ${
          num(CT.autofx.notional_base,0)} ${esc(BASE())} converted across ${
          plural(CT.autofx.conversions,'auto-conversion')}. ${esc(bc.notes.rates)}.
          Shown here as the midpoint of ${cash(F.estimated_low_base)}–${
          cash(F.estimated_high_base)}.`):''}
      </div>
    </div>
    <div class="hero">
      <div class="fig${F.is_estimated?' est':''}">${cash(F.headline_base)}</div>
      <div class="split">${cash(F.stated.base)} charged${F.is_estimated
        ?` · ${cash(F.estimated_low_base)}–${cash(F.estimated_high_base)} estimated`
        :` · nothing estimated`}</div>
    </div>
    ${ledger(F.stated)}
    ${costCategories(bc)}
    ${costFx(bc)}
    ${costAside(bc)}
  </div>`;
}
/* The span the figures cover, from the first and last fill IN SCOPE, or the
   report's own sentence where nothing in scope dates one. */
function costPeriod(bc){
  return bc.span_note||`${shortDay(bc.from_date)} to ${shortDay(bc.to_date)}`;
}

/** Per category: what it was billed, and what that is per contract or share.
 * A table rather than stat cards because the interesting reading is a COMPARISON
 * down the per-unit column, and cards put the figures on separate lines. */
function costCategories(bc){
  const rows=bc.by_category;
  if(!rows.length) return '';
  const anyQty=rows.some(cc=>cc.per_unit!=null);
  return `<div class="card inner">
    <h2 class="sub3">Charged per category</h2>
    <table class="tscroll"><thead><tr><th>category</th><th class="n">fills</th>
      <th class="n">orders</th><th class="n">quantity</th>
      <th class="n">commission</th><th class="n">taxes</th>
      ${anyQty?`<th class="n">per unit</th>`:''}</tr></thead><tbody>
      ${rows.map(cc=>`<tr><td class="mono">${esc(cc.category)}</td>
        <td class="n">${cc.fills}</td>
        <td class="n">${cc.orders}</td>
        <td class="n">${cc.quantity?num(cc.quantity,cc.quantity%1?4:0):'—'}</td>
        <td class="n">${moneyOf(cc.commission)}</td>
        <td class="n">${cc.taxes.base?moneyOf(cc.taxes):'—'}</td>
        ${anyQty?`<td class="n">${cc.per_unit==null
          /* Not a gap: a conversion's quantity is an amount of money, so cost
             per unit would be commission per euro. The dash says "not a rate". */
          ?tipped('nil','n/a',`A
            conversion's quantity is an amount of money, so a per-unit cost would
            be commission per euro -- not a rate anyone charges.`)
          :moneyOf(cc.per_unit,4)}</td>`:''}</tr>`).join('')}
    </tbody></table>
    ${bc.notes.credit?`<div class="note">${esc(bc.notes.credit)}</div>`:''}
  </div>`;
}
/** Conversions, with the two legs kept apart: a manual conversion pays a stated
 * commission, an auto-conversion pays a markup buried in the rate. Both in bps,
 * because that is the only way to see that the "free" one is not cheaper. */
function costFx(bc){
  const rows=bc.fx;
  if(!rows.length) return '';
  const A=bc.totals.autofx, F=bc.totals.friction;
  return `<div class="card inner">
    <h2 class="sub3">Currency conversions</h2>
    <div class="sub">A manual conversion pays commission; an auto-conversion pays
      a rate markup instead, which IBKR does not itemise. Both shown in bps so
      they are comparable.</div>
    <table class="tscroll"><thead><tr><th>pair</th><th class="n">n</th>
      <th class="n">notional</th><th class="n">commission</th><th class="n">bps</th>
      <th class="n">auto n</th><th class="n">auto notional</th>
      <th class="n">markup @${A.bps}bps</th></tr></thead><tbody>
      ${rows.map(fxr=>`<tr><td class="mono">${esc(fxr.symbol)}</td>
        <td class="n">${fxr.conversions}</td>
        <td class="n">${cash(fxr.notional_base)}</td>
        <td class="n">${fxr.commission.base?moneyOf(fxr.commission):'—'}</td>
        <td class="n">${num(fxr.commission_bps,2)}</td>
        <td class="n">${fxr.auto.conversions||'—'}</td>
        <td class="n">${fxr.auto.notional_base?cash(fxr.auto.notional_base):'—'}</td>
        <td class="n ${fxr.auto.markup_base?'dim':''}">${
          fxr.auto.markup_base?'≈'+cash(fxr.auto.markup_base):'—'}</td></tr>`).join('')}
    </tbody></table>
    <div class="note">${esc(bc.notes.markup)}${A.notional_base?` The total sits near ${
      cash(F.estimated_low_base)}–${cash(F.estimated_high_base)}.`:''}</div>
  </div>`;
}

/** Fees and withholding: real money, attributable to nothing. Always shown,
 * because a total that hid them under a narrow scope would be measuring less
 * than the tab claims -- and set apart, because they are a different KIND of
 * figure rather than a warning about the ones above. A line that nets to zero
 * is not a row of its table; its section ends in the server's count of them,
 * which opens them (`refundedLines`). */
function costAside(bc){
  const fees=bc.fees, wh=bc.withholding;
  if(!fees.length&&!wh.length) return '';
  const U=bc.totals.unattributable, owed=line=>!line.refunded, paid=line=>line.refunded;
  return `<div class="aside">
    <h2>Account-level — attributable to nothing${infoTip(
      `Levied on the account, not on a trade: ${esc(bc.notes.fees)}.`)}</h2>
    <div class="sub">${esc(bc.notes.narrow)}</div>
    ${fees.length?`${feeTable(fees.filter(owed))}${refundedLines('fees',
      bc.notes.fees_refunded,feeTable(fees.filter(paid)))}
    ${ledger(U)}`:''}
    ${wh.length?`<h2>Dividend withholding</h2>
    <div class="sub">A recurring loss, not a broker charge.${infoTip(
      `The broker forwards this rather than levying it. The effective rate is how a
       non-treaty rate shows up.`)}</div>
    ${withholdingTable(wh.filter(owed))}${refundedLines('withholding',
      bc.notes.withholding_refunded,withholdingTable(wh.filter(paid)))}`:''}
  </div>`;
}
function feeTable(fees){
  return fees.length?`<table class="tscroll"><thead><tr><th>fee</th><th class="n">n</th>
      <th class="n">total</th><th>example</th></tr></thead><tbody>
      ${fees.map(fee=>`<tr><td>${esc(fee.name)}</td>
        <td class="n">${fee.count}</td>
        <td class="n">${moneyOf(fee.total)}</td>
        <td class="dim2">${esc(fee.examples[0])}</td></tr>`).join('')}
    </tbody></table>`:'';
}
function withholdingTable(wh){
  return wh.length?`<table class="tscroll"><thead><tr><th>symbol</th><th>ccy</th><th class="n">gross</th>
      <th class="n">withheld</th><th class="n">effective</th></tr></thead><tbody>
      ${wh.map(whr=>`<tr><td class="mono">${esc(whr.symbol||'—')}</td>
        <td class="mono">${esc(whr.currency)}</td>
        <td class="n">${whr.gross.base?moneyOf(whr.gross):'—'}</td>
        <td class="n">${moneyOf(whr.withheld)}</td>
        <td class="n">${whr.effective_rate==null
          ?tipped('nil','n/a',`No matching
            dividend, so there is no gross to take a percentage of — withholding
            on credit interest arrives without one.`)
          :pct(whr.effective_rate)}</td></tr>`).join('')}
    </tbody></table>`:'';
}
/* Closed on each load, as Settings' Advanced is, and open across a redraw once
   the reader opens it (`OPEN`, in memory only). */
function refundedLines(key,said,table){
  return said?`<details class="adv" data-refunded="${key}"${OPEN[key]?' open':''}>
      <summary>${esc(said)}</summary>${table}</details>`:'';
}

export const costsView={tab:'costs',label:'Costs',rail:'analysis',render:costs,
  url:{
    /* Repeated key, not a delimited string: `#cost=OPT&cost=CASH`. URLSearchParams
       already models a repeated key, and `getAll` is the whole parser; a separator
       would mean the page and the server each carrying a split rule that has to
       agree. Empty is null, the one spelling of "not chosen". Healed against the
       payload's options (`scope`), which arrive with the first read. */
    read(hs){
      const cost=hs.getAll('cost').map(c=>c.toUpperCase());
      K.cost=cost.length?cost:null;
    },
    /* `append`, so the multi-select round-trips as the repeated key `read` reads.
       `set` would keep only the last one and silently narrow a four-way selection
       to one on the next reload. */
    write(hs){(K.cost||[]).forEach(c=>hs.append('cost',c));},
  },
  /* What the payload is read for (`/api/state?cost=`): the shell sends it with
     every read and keeps it with the figures read for it. */
  scope:{state:K,keys:['cost'],
    /* Same repeated key on the wire as in the hash, so one vocabulary spans URL,
       request and payload -- `parse_qs` hands the server the list directly. */
    query(qs){(K.cost||[]).forEach(c=>qs.append('cost',c));},
    /* The keys the selector offers. The server reads any other key as a category,
       so a selection naming one was answered for it: dropped, and whether it was,
       which the shell reads again for. */
    heal(st){
      const offered=st.broker_costs.options.map(o=>o.key), asked=String(K.cost);
      K.cost=(K.cost||[]).filter(c=>offered.includes(c));
      if(!K.cost.length) K.cost=null;
      return String(K.cost)!==asked;
    }},
  /* The cost scope TOGGLES rather than selects: this is a multi-select, so a press
     flips one option and leaves the rest alone. The last lit option stays lit: the
     wire has no word for "nothing", so an empty selection would ask for the
     server's default and relight a chip at the cost of a request. A reload,
     because commission is summed server-side under the new predicate. */
  actions:{click:{'data-cost':(el,ev,ctx)=>{
    const on=costOn(), key=el.dataset.cost;
    if(on.has(key)&&on.size===1) return;
    if(on.has(key)) on.delete(key); else on.add(key);
    K.cost=[...on];
    ctx.load();
  }},
  toggle:{'data-refunded':el=>{OPEN[el.dataset.refunded]=el.open;}}}};

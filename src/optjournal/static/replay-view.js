/* The replay panel, on a Trades card or under a Holdings row: the chart, its
   scrubber and playback, the event strip under it and the card over it where
   playback halts. Its geometry is replay.js's; this file draws it and moves it in
   place. */
import {legendKey, niceTicks, tickDigits} from './chart.js';
import {
  MIN_POINTS, bandEdges, barsPerMs, deltaDomain, deltaSegments, frameAt,
  nextStop, reachedEvents, plotGeometry, sessionBreaks, strikeSpan,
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

function replayChart(rp){
  const pts=rp.points;
  const of=esc(rp.underlying||'this underlying');
  /* "no" is an underlying the journal names no series for. Any other series is
     read over the trade's window only, so the store may hold bars outside it. */
  if(pts.length<MIN_POINTS) return `<div class="empty" data-empty>${rp.bars==='no'
    ?`No price bars stored for ${of} yet`
    :pts.length
    ?`Only ${plural(pts.length,`${esc(rp.bars)} bar`)} stored for ${of} in this trade's window, too few to draw`
    :`No price bars stored for ${of} in this trade's window yet`}. The ${esc(jobDoes('prices','collects them'))}.</div>`;
  const sks=rp.strikes;
  const W=920,H=280,L=52,R=46,T=22,B=30, iw=W-L-R, ih=H-T-B;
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
    return `<line class="sess" x1="${x}" y1="${T}" x2="${x}" y2="${T+ih}"/>`;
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
      (y-5).toFixed(1)}">${strike(sk.strike)}${esc(sk.put_call)}</text>`;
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
  const edge=(m,label)=>!m?'':`<line class="edge" x1="${m.x.toFixed(1)}" y1="${
    T}" x2="${m.x.toFixed(1)}" y2="${T+ih}"/><text class="edgelab mono caps" x="${
    (m.x+4).toFixed(1)}" y="${T+11}">${label}</text>`;
  const dots=rp.fills.map(ts=>geo.at(ts)).map(m=>
    `<circle class="fill" cx="${m.x.toFixed(1)}" cy="${m.y.toFixed(1)}" r="3.2"/>`).join('');
  const frame={points:pts,marks:mks,xs:geo.xs,intraday:rp.intraday,dp:dp,
    currency:rp.currency,costUnknown:rp.cost_unknown,
    events:rp.events};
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
  ].filter(Boolean).join('<span class="dim2"> · </span>');
  return `<div class="rkey">${key}</div>
  <div class="rwrap">
  <svg viewBox="0 0 ${W} ${H}" role="img" preserveAspectRatio="xMidYMid meet"
    ><title>${esc(rp.underlying)} ${num(pts[0][1],dp)} → ${
      num(pts[pts.length-1][1],dp)} across ${pts.length} ${
      esc(rp.bars)} bars</title>
    <defs><clipPath id="rclip"><rect id="rclipr" x="0" y="0" width="${W}" height="${H}"/></clipPath></defs>
    ${yticks}${dax}${breaks}
    <line class="ax" x1="${L}" y1="${T}" x2="${L}" y2="${T+ih}"/>
    <line class="ax" x1="${L}" y1="${T+ih}" x2="${L+iw}" y2="${T+ih}"/>
    <g clip-path="url(#rclip)">${band}${strikes}${
      edge(geo.at(rp.opened_ts),'entry')}${
      edge(geo.at(rp.closed_ts),'exit')}${dline}<polyline class="pxline" points="${
      line}"/>${dots}</g>
    <line id="rcross" class="cross" x1="${geo.xs[pts.length-1].toFixed(1)}" y1="${T}" x2="${
      geo.xs[pts.length-1].toFixed(1)}" y2="${T+ih}"/>
    ${xticks}</svg>
  <div class="rfocus" id="rfocus"></div></div>
  <div class="rctl">
    <button class="btn rbtn" data-rseek="0" title="to the start">|◀</button>
    <button class="btn rbtn rplay" data-rplay="1"><span>▶ play</span><span>❚❚ pause</span></button>
    <button class="btn rbtn" data-rseek="${pts.length-1}" title="to the end">▶|</button>
    <input class="rscrub" id="rscrub" data-subject="${esc(rp.key)}"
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
  </div>${replayEvents(rp)}`;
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
function replayReadout(fr,{intraday,dp,currency,costUnknown}){
  const when=`${esc(stamp(fr.ts,intraday))} · ${num(fr.price,dp)}`;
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
  return {root, key:root.dataset.rpanel, stop, held, carry, toggle, scrubbed, respeed, jump,
    dismiss};
}

/* What the panel's controls do, for the tabs that draw one (Trades, Holdings) to
   run through the shell's listeners. A `press`, because the event cards are
   role=button and Enter and Space have to work. */
export const REPLAY_ACTIONS={
  click:{'data-rplay':()=>panel?.toggle(),'#rfx':()=>panel?.dismiss()},
  press:{'data-rseek':el=>panel?.jump(el)},
  input:{'#rscrub':()=>panel?.scrubbed()},
  change:{'#rspeed':()=>panel?.respeed()},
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
export const REPLAY_FIELDS=['rscrub','rspeed','rloop','rstops'];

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

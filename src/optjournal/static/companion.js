/* The Broker Companion's script: its levels, from its hash and then the opener's
   messages, drawn as the 0DTE tab's two scratch pads. */

import {THEMES, esc, level} from './format.js';
import {COMPANION_KEYS, companionHash, padReads, parseNumber, scratchRead} from './zdte.js';

/* The state is three strings and a theme name, and it arrives two ways: in the
   hash at open, and by message afterwards. One shape for both, so the render
   cannot tell which it was and there is only one code path to be wrong. */
const levels={spx:'',call:'',put:'',theme:THEMES[0][0]};

function fromHash(){
  const hs=new URLSearchParams(location.hash.replace(/^#/,''));
  take(Object.fromEntries(COMPANION_KEYS.map(key=>
    [key,hs.get(key)||(key==='theme'?THEMES[0][0]:'')])));
}

function take(next){
  /* Assigned key by key rather than by replacing the object: a message that
     carries only some of them must not blank the rest. */
  COMPANION_KEYS.forEach(key=>{
    if(next[key]!=null) levels[key]=String(next[key]);
  });
  syncHash();
  render();
}

/* The levels on screen, kept in this window's own URL, so a reload after the tab
   has moved a level reads the new one. `replaceState`, the page's rule: it is not
   a navigation, and it fires no hashchange to loop back through `fromHash`.
   `companionHash` writes it, as it writes the URL the tab opens this window with. */
function syncHash(){
  const hs=companionHash(levels,THEMES[0][0]);
  const next=hs?'#'+hs:'';
  if(next!==location.hash) history.replaceState(null,'',location.pathname+next);
}

/* One pad. Empty is a dash in every cell rather than a hidden block: a window
   that changes height as levels are typed moves under the pointer, and this one
   is positioned by hand over something else. */
function pad(side){
  const zs=scratchRead(levels.spx,side==='call'?levels.call:levels.put,side);
  return `<div class="zpad ${side==='call'?'zpadcall':'zpadput'}">
    <div class="zpadh"><span class="zk caps">${side} sold</span>
      <span class="zv fig">${zs?level(zs.level):'—'}</span></div>
    <div class="zreads">${padReads(zs).map(([k,v])=>`<div class="zread"><div
      class="zk caps">${k}</div><div class="zv fig">${v}</div></div>`).join('')}</div></div>`;
}

function render(){
  document.documentElement.dataset.theme=levels.theme;
  const spx=parseNumber(levels.spx);
  document.getElementById('comp').innerHTML=`<div class="zcomph">
      <span class="kicker">Bitácora · 0DTE</span>
      <span class="mono">SPX ${spx==null?'—':esc(level(spx))}</span>
    </div>
    ${pad('call')}${pad('put')}`;
}

/* Same-origin only, and the check is not a formality: this window is opened with
   a handle its opener keeps, so any document able to reach it could otherwise
   move the numbers a reader is about to trade against. */
window.addEventListener('message',ev=>{
  if(ev.origin!==location.origin) return;
  if(ev.data&&typeof ev.data==='object') take(ev.data);
});
window.addEventListener('hashchange',fromHash);
fromHash();

/* The opener's size is a first guess: once drawn in its own fonts, the window fits
   what it drew, so a pad that grows a line is never clipped below the fold. Only
   a window a script opened can be resized, which this one is. */
document.fonts.ready.then(()=>{
  const comp=document.getElementById('comp');
  window.resizeBy(Math.max(0,comp.scrollWidth-window.innerWidth),
    comp.offsetHeight-window.innerHeight);
});

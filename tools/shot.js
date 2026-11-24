const {chromium}=require('playwright');
(async()=>{const b=await chromium.launch();const p=await b.newPage({viewport:{width:1920,height:1080}});
await p.goto('file://'+process.cwd()+'/preview.html');await p.waitForTimeout(2500);
const fonts=await p.evaluate(()=>[...document.fonts].filter(f=>f.status==='loaded').map(f=>f.family));console.log('fonts',[...new Set(fonts)]);
const ids=await p.$$eval('section',s=>s.map(x=>x.id));
const only=process.argv.slice(2);
for(const id of ids){ if(only.length&&!only.includes(id))continue;
 const el=await p.$('#'+id);
 // overflow check: any child bottom beyond 1080-64 (except foot) or right beyond 1920-100
 const o=await el.evaluate(s=>{const r=s.getBoundingClientRect();let worst=0,wr=0,small=[];s.querySelectorAll('*').forEach(e=>{if(e.closest('aside')||e.classList.contains('bg')||e.classList.contains('ramp')||e.classList.contains('blob'))return;const b=e.getBoundingClientRect();if(!e.closest('.foot'))worst=Math.max(worst,b.bottom-r.top);wr=Math.max(wr,b.right-r.left);
 if(e.scrollWidth>e.clientWidth+2&&e.clientWidth>0&&getComputedStyle(e).display!=='inline')small.push(e.className+':'+e.scrollWidth+'>'+e.clientWidth)});return {bottom:Math.round(worst),right:Math.round(wr),n:s.querySelectorAll('*').length,over:small.slice(0,4)}});
 console.log(id,JSON.stringify(o));
 await el.screenshot({path:'shots/'+id+'.png'});}
await b.close()})();

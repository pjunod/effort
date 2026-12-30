'use strict';
const {test}=require('node:test'), assert=require('node:assert/strict'), vm=require('node:vm'), fs=require('node:fs'), path=require('node:path');
const ctx={window:{}};
vm.runInNewContext(fs.readFileSync(path.join(__dirname,'../ui/view.js'),'utf8'),ctx);
const view=ctx.window.EffortView;
const docs=[['1','codex','running','programme','2026-11-17'],['2','claude','unknown','programme','2026-11-16'],['3','unknown','unknown','other','2026-11-15']].map(([id,provider,state,key,at])=>({id,status:'active',title:'Slice '+id,origin:{key,title:key,request:'original request'},ui:{project:'Cinema',activity_at:at,execution:{provider,state}},updated_at:'2099-01-01'}));
const state={filter:'open',sort:'origin',query:'',project:null,provider:'',activity:''};
test('original grouping retains distinct slice IDs and searches original wording',()=>{
 const result=view.select(docs,{...state,query:'original request'},()=>false);
 assert.equal(result.length,3); assert.equal(result[0].id,'3'); assert.equal(result[1].id,'1'); assert.equal(result[2].id,'2');
});
test('provider and session filters compose independently; last-known Claude is not active',()=>{
 assert.equal(view.select(docs,{...state,provider:'claude'},()=>false)[0].id,'2');
 assert.equal(view.select(docs,{...state,provider:'claude',activity:'running'},()=>false).length,0);
 assert.equal(view.select(docs,{...state,activity:'running'},()=>false)[0].id,'1');
 assert.equal(view.select(docs,{...state,provider:'unknown'},()=>false)[0].id,'3');
});
test('provider order is stable; metadata update timestamp does not replace work activity',()=>{
 assert.equal(view.select(docs,{...state,sort:'provider'},()=>false).map(d=>d.id).join(','),'2,1,3');
 assert.equal(view.select(docs,{...state,sort:'updated'},()=>false).map(d=>d.id).join(','),'1,2,3');
});
test('archived efforts appear only under the archived filter',()=>{
 const archived=[...docs,{...docs[0],id:'4',archived:{at:'2026-11-21',reason:'old'}}];
 assert.equal(view.select(archived,{...state,filter:'all'},()=>false).some(d=>d.id==='4'),false);
 assert.equal(view.select(archived,{...state,filter:'open'},()=>false).some(d=>d.id==='4'),false);
 assert.deepEqual(view.select(archived,{...state,filter:'archived'},()=>false).map(d=>d.id),['4']);
});
test('effort grouping files each effort under its first group, ungrouped last',()=>{
 const g=(id,title)=>({id,title});
 const items=[{id:'1',ui:{groups:[g('G-2','Zeta'),g('G-1','Alpha')]}},{id:'2',ui:{groups:[]}},{id:'3',ui:{groups:[g('G-1','Alpha')]}},{id:'4',ui:{}},{id:'5',groups:[g('G-3','Ask side')]}];
 assert.equal(view.groupKey(items[0]),'G-2'); assert.equal(view.groupTitle(items[0]),'Zeta');
 assert.equal(view.groupKey(items[1]),'__ungrouped'); assert.equal(view.groupTitle(items[3]),'Ungrouped');
 assert.equal(view.groupTitle(items[4]),'Ask side');
 const map=new Map(); for(const d of items.slice(0,4)){const key=view.groupKey(d); if(!map.has(key)) map.set(key,{key,title:view.groupTitle(d),docs:[]}); map.get(key).docs.push(d.id);}
 const ordered=view.orderGroups([...map.values()]);
 assert.equal(ordered.map(x=>x.title).join(','),'Alpha,Zeta,Ungrouped');
 assert.equal(ordered[2].docs.join(','),'2,4');
});
// Messages map: a deterministic layout of sessions, hubs and the flows between them.
const key=n=>'claude:'+String(n).padStart(8,'0')+'-session';
function mailbox(sessions,hubs=4){
 const hubIds=['user','all',...Array.from({length:Math.max(0,hubs-2)},(_,i)=>`effort:E-${i}`)].slice(0,hubs);
 const nodes=[...hubIds.map(id=>({id,kind:id.startsWith('effort:')?'effort':id})),...Array.from({length:sessions},(_,i)=>({id:key(i),kind:'session'}))];
 const flows=[];
 for(let i=0;i<sessions;i++){
  const peer=key((i*7+3)%sessions);
  if(peer!==key(i)) flows.push({conversation:'direct:'+[key(i),peer].sort().join('~'),kind:'direct',source:key(i),target:peer,count:1+(i*13)%40,unacknowledged:i%3,gone:i%5===0?1:0,last_at:`2026-11-${String(1+i%28).padStart(2,'0')}`});
  if(hubIds.length){ const hub=hubIds[i%hubIds.length]; flows.push({conversation:hub.startsWith('effort:')?hub:'broadcast',kind:hub.startsWith('effort:')?'effort':'broadcast',source:key(i),target:hub,count:1+i%4,unacknowledged:0,gone:0,last_at:'2026-11-20'}); }
 }
 return {nodes,flows};
}
function shuffled(list,seed){ const out=[...list]; for(let i=out.length-1;i>0;i--){ seed=(seed*1103515245+12345)%2147483648; const j=seed%(i+1); [out[i],out[j]]=[out[j],out[i]]; } return out; }
const positions=layout=>Object.fromEntries(layout.nodes.map(b=>[b.id,[b.x,b.y]]));
test('map layout depends only on the set of nodes and flows, not their order',()=>{
 const {nodes,flows}=mailbox(30,14);
 const first=JSON.stringify(view.mapLayout(nodes,flows));
 for(const seed of [1,2,3]) assert.equal(JSON.stringify(view.mapLayout(shuffled(nodes,seed),shuffled(flows,seed+10))),first);
 assert.equal(JSON.stringify(view.mapLayout(nodes,flows)),first);
});
test('no two map boxes overlap at any size, the hubs ring inside the sessions, and the drawing is never scaled down',()=>{
 for(const n of [1,2,3,5,30,80,100,300]) for(const hubs of [0,1,12,40]){
  const {nodes,flows}=mailbox(n,hubs); const layout=view.mapLayout(nodes,flows); const {w,h,gap}=view.MAP_BOX;
  assert.equal(layout.nodes.length,nodes.length);
  for(const b of layout.nodes){ assert.equal(b.w,w); assert.equal(b.h,h); assert.ok(b.x>=0&&b.y>=0&&b.x+b.w<=layout.width&&b.y+b.h<=layout.height,`${n}/${hubs}: ${b.id} inside`); }
  // Sorted by x, only boxes within a box's width (plus the gap) of each other can touch.
  const byX=[...layout.nodes].sort((p,q)=>p.x-q.x);
  byX.forEach((p,i)=>{ for(let j=i+1;j<byX.length&&byX[j].x-p.x<w+gap;j++) assert.ok(Math.abs(byX[j].y-p.y)>=h+gap,`${n} sessions, ${hubs} hubs: ${p.id} overlaps ${byX[j].id}`); });
  const {p,aspect}=view.MAP_RING; const reach=b=>(Math.abs(b.x+w/2-layout.width/2)**p+Math.abs((b.y+h/2-layout.height/2)/aspect)**p)**(1/p);  // Size of the rounded ring through the box.
  const ring=layout.nodes.filter(b=>b.id.startsWith('claude:')), inner=layout.nodes.filter(b=>!b.id.startsWith('claude:'));
  if(inner.length) assert.ok(Math.min(...ring.map(reach))>Math.max(...inner.map(reach)),`${n}/${hubs}: the session ring lies outside the hub ring`);
 }
});
test('map rings are spaced by what each box needs, so a big mailbox stays workable',()=>{
 const size=n=>{ const {nodes,flows}=mailbox(n,12); const t=Date.now(); const l=view.mapLayout(nodes,flows); return [l.width,l.height,Date.now()-t]; };
 // Equal angles on an ellipse drew 100 sessions at 6016x3588 and a spaced ellipse at 4220x2510. The rounded ring measures
 // 3180x2186: close to 3000x2000, which the walk's corners keep it from reaching.
 const [width,height]=size(100); assert.ok(width<=3200&&height<=2200,`100 sessions: ${width}x${height}`);
 const [,, ms]=size(300); assert.ok(ms<3000,`300 sessions took ${ms} ms`);  // About 40 ms on a laptop; the bound only catches a runaway walk.
 // Boxes stack at the sides of the ring: neighbours there are a box's height apart, not its width.
 const {nodes,flows}=mailbox(100,0); const ring=view.mapLayout(nodes,flows).nodes; const right=ring.reduce((p,q)=>q.x>p.x?q:p);
 const next=ring[(ring.indexOf(right)+1)%ring.length]; assert.ok(Math.abs(next.x-right.x)<view.MAP_BOX.w&&Math.abs(next.y-right.y)<view.MAP_BOX.h*2,'side neighbours are stacked');
});
test('a single hub sits in the centre',()=>{
 const {nodes,flows}=mailbox(6,1); const layout=view.mapLayout(nodes,flows); const hub=layout.nodes.find(b=>b.id==='user');
 assert.equal(hub.x+hub.w/2,layout.width/2); assert.equal(hub.y+hub.h/2,layout.height/2);
});
test('a busier pair moves no box, and a new session keeps every other box in ring order',()=>{
 const {nodes,flows}=mailbox(30,12); const before=positions(view.mapLayout(nodes,flows));
 const busier=flows.map((f,i)=>i===4?{...f,count:f.count+400}:f);
 assert.equal(JSON.stringify(positions(view.mapLayout(nodes,busier))),JSON.stringify(before));
 const angle=([x,y],layout)=>Math.atan2(y+view.MAP_BOX.h/2-layout.height/2,x+view.MAP_BOX.w/2-layout.width/2);  // Clockwise from the top: a box's direction from the centre.
 const order=(layout)=>layout.nodes.filter(b=>b.id.startsWith('claude:')).map(b=>[b.id,(angle([b.x,b.y],layout)+Math.PI*2.5)%(Math.PI*2)]).sort((a,b)=>a[1]-b[1]).map(x=>x[0]);
 const grown=[...nodes,{id:'claude:00000015a-new',kind:'session'}];
 const was=order(view.mapLayout(nodes,flows)), now=order(view.mapLayout(grown,[...flows,{conversation:'broadcast',kind:'broadcast',source:'claude:00000015a-new',target:'all',count:1,unacknowledged:0,gone:0,last_at:''}]));
 assert.equal(now.filter(id=>id!=='claude:00000015a-new').join(','),was.join(','));
 assert.equal(now.indexOf('claude:00000015a-new'),now.indexOf(key(15))+1);
});
test('map links merge both directions of a pair in one conversation',()=>{
 const f=(source,target,count,extra={})=>({conversation:'direct:a~b',kind:'direct',source,target,count,unacknowledged:0,gone:0,last_at:'2026-11-01',...extra});
 const links=view.mapLinks([f('b','a',3,{unacknowledged:1,last_at:'2026-11-05'}),f('a','b',5,{gone:1}),{...f('a','effort:E-1',2),conversation:'effort:E-1',kind:'effort'}]);
 assert.equal(links.length,2);
 const pair=links.find(l=>l.conversation==='direct:a~b');
 assert.equal(JSON.stringify([pair.a,pair.b,pair.count,pair.ab,pair.ba,pair.unacknowledged,pair.gone,pair.last_at,pair.lane]),JSON.stringify(['a','b',8,5,3,1,1,'2026-11-05',0]));
});
test('each conversation between one pair gets its own lane, centred on zero',()=>{
 const f=(conversation,source,target)=>({conversation,kind:conversation.split(':')[0],source,target,count:1,unacknowledged:0,gone:0,last_at:''});
 const links=view.mapLinks([f('effort:E-2','b','a'),f('direct:a~b','a','b'),f('effort:E-1','a','b'),f('effort:E-1','b','a'),f('broadcast','a','all')]);
 assert.equal(JSON.stringify(links.filter(l=>l.b==='b').map(l=>[l.conversation,l.lane])),JSON.stringify([['direct:a~b',-1],['effort:E-1',0],['effort:E-2',1]]));
 assert.equal(links.find(l=>l.b==='all').lane,0);
 assert.equal(JSON.stringify(view.mapLinks([f('effort:E-1','a','b'),f('direct:a~b','a','b')]).map(l=>l.lane)),'[-0.5,0.5]');
});
test('map line width grows with volume and stays bounded',()=>{
 const width=count=>view.mapLinks([{conversation:'broadcast',kind:'broadcast',source:'a',target:'all',count,unacknowledged:0,gone:0,last_at:''}])[0].width;
 assert.equal(width(1),1.5);
 const widths=[1,2,5,20,100,500].map(width);
 widths.slice(1).forEach((w,i)=>assert.ok(w>widths[i]||w===12,`${w} after ${widths[i]}`));
 assert.ok(width(10)>width(2)); assert.equal(width(5000),12);
});
test('a hub faces the sessions it links to',()=>{
 const s=Array.from({length:12},(_,i)=>({id:key(i),kind:'session'})); const hubs=[{id:'effort:E-A',kind:'effort'},{id:'effort:E-B',kind:'effort'},{id:'user',kind:'user'}];
 const to=(i,hub)=>({conversation:hub.startsWith('effort:')?hub:'broadcast',kind:'effort',source:key(i),target:hub,count:1,unacknowledged:0,gone:0,last_at:''});
 const layout=view.mapLayout([...s,...hubs],[to(0,'effort:E-A'),to(1,'effort:E-A'),to(11,'effort:E-A'),to(5,'effort:E-B'),to(6,'effort:E-B'),to(7,'effort:E-B'),to(3,'user')]);
 const at=id=>layout.nodes.find(b=>b.id===id);
 assert.ok(at('effort:E-A').y<at('effort:E-B').y,'E-A faces the top sessions, E-B the bottom ones');
});

test('parent grouping shows filtered children in every direct parent and leaves separate groups independent', () => {
 const [first, second, child] = docs;
 const standalone = { ...child, id: '4' };
 const hierarchy = view.hierarchy([
  { source: child.id, target: first.id, kind: 'slice-of' },
  { source: child.id, target: second.id, kind: 'slice-of' },
  { source: second.id, target: first.id, kind: 'slice-of' },
  { source: standalone.id, target: second.id, kind: 'related' }
 ]);
 const result = view.parentGroups([second, child, standalone], [...docs, standalone], hierarchy);
 assert.equal(result.groups.map(g => g.parent.id).join(','), '1,2');
 assert.equal(result.groups[0].row, null);
 assert.equal(result.groups[0].children.map(d => d.id).join(','), '2,3');
 assert.equal(result.groups[1].row, second);
 assert.equal(result.groups[1].children[0], child);
 assert.equal(result.standalone[0], standalone);
 assert.equal([...view.ancestors(child.id, hierarchy.parents)].sort().join(','), '1,2,3');
});
// Messages map model: the filters, the cap and the undrawn lines, from the endpoint payload.
const payload=(()=>{
 const f=(source,target,count,conversation,kind,extra={})=>({conversation,kind,source,target,count,unacknowledged:0,gone:0,last_at:'2026-11-20',...extra});
 const sessions=['s1','s2','s3','s4','s5'].map(id=>({id,kind:'session'}));
 return {nodes:[...sessions,{id:'user',kind:'user'},{id:'all',kind:'all'},{id:'effort:E-1',kind:'effort'}],flows:[
  f('s1','s2',10,'direct:s1~s2','direct'),f('s2','s1',2,'direct:s1~s2','direct'),f('s3','effort:E-1',5,'effort:E-1','effort'),
  f('s1','s3',1,'effort:E-1','effort',{unacknowledged:1}),f('s4','user',3,'effort:E-2','effort'),f('user','s4',1,'effort:E-2','effort'),
  f('s5','all',1,'broadcast','broadcast'),f('s4','s5',1,'direct:s4~s5','direct',{unacknowledged:1,gone:1})]};
})();
const model=(options={})=>view.mapModel(payload,{only:'',session:'',all:false,cap:24,...options});
const pairs=m=>m.flows.map(f=>f.source+'>'+f.target).join(' ');
test('map model filters flows by the List filter names and by session',()=>{
 assert.equal(pairs(model()),pairs(payload));
 assert.equal(pairs(model({only:'direct'})),'s1>s2 s2>s1 s4>s5');
 assert.equal(pairs(model({only:'effort'})),'s3>effort:E-1 s1>s3 s4>user user>s4');
 assert.equal(pairs(model({only:'broadcast'})),'s5>all');
 assert.equal(pairs(model({only:'user'})),'s4>user user>s4');
 assert.equal(pairs(model({only:'unacknowledged'})),'s1>s3 s4>s5');
 assert.equal(pairs(model({only:'gone'})),'s4>s5');
 assert.equal(pairs(model({only:'no-effort'})),'s1>s2 s2>s1 s5>all s4>s5');
 assert.deepEqual(Object.keys(view.MAP_ONLY).sort(),['broadcast','direct','effort','gone','no-effort','room','unacknowledged','user']);
 assert.equal(pairs(model({session:'s4'})),'s4>user user>s4 s4>s5');
 assert.equal(pairs(model({session:'s4',only:'direct'})),'s4>s5');
});
test('map model caps the busiest nodes, keeps their hubs and counts the lines it leaves out',()=>{
 const ids=m=>m.nodes.map(n=>n.id).sort().join(',');
 const two=model({cap:2});  // s1 (13 messages) and s2 (12); neither touches a hub.
 assert.equal(JSON.stringify([ids(two),two.total,two.capped,two.hidden]),JSON.stringify(['s1,s2',8,true,5]));
 const three=model({cap:3});  // s3 (6) joins, and its effort thread comes with it.
 assert.equal(JSON.stringify([ids(three),three.capped,three.hidden]),JSON.stringify(['effort:E-1,s1,s2,s3',true,3]));
 for(const m of [model({cap:8}),model({cap:2,all:true})]) assert.equal(JSON.stringify([ids(m),m.total,m.capped,m.hidden]),JSON.stringify(['all,effort:E-1,s1,s2,s3,s4,s5,user',8,false,0]));
});
test('map model draws no box without a line',()=>{
 const f=(source,target,count)=>({conversation:'direct:'+[source,target].sort().join('~'),kind:'direct',source,target,count,unacknowledged:0,gone:0,last_at:''});
 const m=view.mapModel({nodes:['a','b','c','d'].map(id=>({id,kind:'session'})),flows:[f('a','b',10),f('c','d',1)]},{only:'',session:'',all:false,cap:3});
 assert.equal(JSON.stringify([m.nodes.map(n=>n.id),m.capped,m.hidden]),JSON.stringify([['a','b'],true,1]));  // c is among the three busiest, but its only line goes to d.
});
test('map labels are cut in the middle, keeping both ends',()=>{
 assert.equal(view.fit('short',19),'short'); assert.equal(view.fit('x'.repeat(19),19),'x'.repeat(19));
 const a=view.fit('Codex shared-library playback A',19), b=view.fit('Codex shared-library playback B',19);
 assert.equal(a,'Codex sha…layback A'); assert.equal([...a].length,19); assert.notEqual(a,b);
 for(const length of [8,19,23]) assert.equal([...view.fit('abcdefghijklmnopqrstuvwxyz0123456789',length)].length,length);
 assert.equal(view.fit('abcdefghij',6),'abc…ij');
});
test('two session boxes with the same label get their session ids on the second line',()=>{
 const box=(id,name,note='Claude Code',kind='session')=>({id,kind,name,note});
 const labels=view.mapLabels([box('claude:aaaaaaaa-1111','Codex shared-library playback fix one'),box('codex:bbbbbbbb-2222','Codex shared-library playback fix two'),
  box('claude:cccccccc-3333','Codex shared-library playback A'),box('claude:dddddddd-4444','Codex shared-library playback B'),
  box('claude:eeeeeeee-5555','Same name','a very long harness name · gone'),box('claude:ffffffff-6666','Same name'),box('effort:E-1','Same name','Effort thread','effort')]);
 const at=id=>labels.get(id);
 assert.notEqual(at('claude:aaaaaaaa-1111').name,at('codex:bbbbbbbb-2222').name);  // The ends differ, so the cut alone tells them apart.
 assert.equal(JSON.stringify([at('claude:cccccccc-3333').tag,at('claude:dddddddd-4444').tag]),'[null,null]');
 assert.equal(at('claude:eeeeeeee-5555').tag,'eee-5555'); assert.equal(at('claude:ffffffff-6666').note,'Clau…Code · fff-6666');
 assert.ok(at('claude:eeeeeeee-5555').note.endsWith(' · eee-5555')); assert.equal([...at('claude:eeeeeeee-5555').note].length,view.MAP_LABEL.note);
 assert.equal(JSON.stringify(at('effort:E-1')),JSON.stringify({name:'Same name',note:'Effort thread',tag:null}));  // Only session boxes collide.
 const drawn=[...labels.values()].filter((_,i)=>i<6).map(l=>l.name+'\n'+l.note); assert.equal(new Set(drawn).size,drawn.length);
});
test('sessions started together keep distinct tags, and fit never splits a grapheme',()=>{
 const box=(id,name)=>({id,kind:'session',name,note:'codex'});
 const labels=view.mapLabels([box('codex:01a221e7-0000-7000-8000-00000000aaaa','Batch worker'),box('codex:01a221e7-0000-7000-8000-00000000bbbb','Batch worker')]);
 assert.notEqual(labels.get('codex:01a221e7-0000-7000-8000-00000000aaaa').note,labels.get('codex:01a221e7-0000-7000-8000-00000000bbbb').note);
 const accent='e\u0301'; const cut=view.fit(accent.repeat(30),9);
 assert.equal(cut,accent.repeat(4)+'…'+accent.repeat(4));
});

// Live rooms: the swimlane model and budget meters.
test('room timeline puts turns in lanes, the user last, and spans pauses',()=>{
 const t=(m)=>new Date(Date.UTC(2026,10,29,12,m)).toISOString();
 const events=[{id:1,kind:'open',at:t(0),actor:'claude:a',data:{}},{id:2,kind:'say',at:t(1),actor:'claude:a',message_id:9,data:{part:'proposal'}},
  {id:3,kind:'say',at:t(2),actor:'codex:b',message_id:10,data:{part:'decision-request',ask:'A-1'}},{id:4,kind:'pause',at:t(2),actor:'system',data:{reason:'ask:A-1'}},
  {id:5,kind:'say',at:t(3),actor:'user',message_id:11,data:{part:'comment'}},{id:6,kind:'resume',at:t(4),actor:'system',data:{}}];
 const model=view.roomTimeline(events,[{key:'claude:a'},{key:'codex:b'}]);
 assert.deepEqual([...model.lanes],['claude:a','codex:b','user']);
 assert.equal(model.marks.length,3);
 assert.equal(model.marks[2].lane,'user');
 assert.equal(model.steps,5); assert.equal(model.marks[0].x,0.1);  // open is not drawn; five steps evenly spaced.
 assert.equal(model.spans.length,1); assert.equal(model.spans[0].from,0.5); assert.equal(model.spans[0].to,0.9);
 assert.equal(model.asks[0].ask,'A-1');
 const open=view.roomTimeline(events.slice(0,4),[{key:'claude:a'}]);
 assert.deepEqual([...open.lanes],['claude:a','codex:b','user']);  // A speaker no longer in the roster keeps a lane.
 assert.equal(open.spans[0].to,1);
});
test('budget meters warn at three quarters and fill at the limit',()=>{
 assert.equal(view.meter(5,20).tone,'ok'); assert.equal(view.meter(15,20).tone,'warn'); assert.equal(view.meter(25,20).tone,'full');
 assert.equal(view.meter(25,20).ratio,1); assert.equal(view.meter(3,null).tone,'none');
});

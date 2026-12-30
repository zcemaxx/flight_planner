// Run with node --test test_direct_form.js. Exercise the actual form's submit
// handler with a controllable MCP Apps host, including delayed and failed replies.
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const html = fs.readFileSync(__dirname + '/ui/traveller.html', 'utf8');
const script = html.slice(html.indexOf('function travellerDetails()'), html.indexOf('form.onsubmit='));
const trip = {origin:'Beijing', destination_city:'Dubai', airport:'DXB', arrival_date:'2027-03-31',
  mode:'flights_only', checked_bags:false, landing_period:'afternoon', rank_by:'cost',
  passengers:{adults:1,children:0,infants:0}, flex_days:0};
const discovery = {stage:'discovery', pricing_ready:false, backend_requests:0, search:trip,
  arrival_airports:['DXB'], departure_dates:['2027-03-31','2027-03-30'],
  discovery:{allowed_hubs:{DOH:['DXB'],HKG:['DXB'],SIN:['DXB']}},
  search_plan:{test:{provider:'published schedules'}}, instructions:'Do not forward this text'};

function widget(data=trip, legacy=false){
  const events=[], fields={confirm:{disabled:false},origin:{value:data.origin},foot:{}};
  const context={form:{reportValidity:()=>true}, $:id=>fields[id]||{disabled:true},
    known:()=>!!data.flight_number, preview:false, busy:false, sent:false, dirty:false,
    refresh(){}, setTimeout, clearTimeout, parent:{postMessage:m=>events.push(m)},
    window:{openai:{}}, record:(...args)=>events.push({method:'finish',args}), data};
  vm.runInNewContext(script + `
    initialized=!legacy;
    travellerDetails=()=>data;
    finish=record;
    this.submit=()=>submitDetails({preventDefault(){}});
    this.reply=(id,response)=>waiting.get(id)({id,...response});
  `,Object.assign(context,{legacy}));
  return Object.assign(context,{events});
}
test('awaits discovery, suppresses double submit, passes only the route summary',async()=>{
  const w=widget({...trip,destination:'Private hotel',transport:'car',currency:'GBP'});
  const done=w.submit();
  await w.submit();
  assert.deepEqual(w.events.map(x=>x.method),['tools/call']);
  const call=w.events[0];
  assert.equal(call.params.name,'find_flights');
  const {rank_by,...inputs}=trip;
  assert.deepEqual(JSON.parse(JSON.stringify(call.params.arguments)),inputs);
  w.reply(call.id,{result:{structuredContent:discovery}});
  await new Promise(resolve=>setImmediate(resolve));
  const message=w.events[1];
  assert.equal(message.method,'ui/message');
  const text=message.params.content[0].text;
  assert.match(text,/find_flights completed/);
  assert.doesNotMatch(text,/Do not forward this text/);
  assert.deepEqual(JSON.parse(text.slice(text.indexOf('{'))).discovery.allowed_hubs,discovery.discovery.allowed_hubs);
  w.reply(message.id,{result:{}});
  await done;
  await w.submit();
  assert.deepEqual(w.events.map(x=>x.method),['tools/call','ui/message','finish']);
});
test('discovery errors and unexpected results never send a chat message',async()=>{
  for(const reply of [{error:{code:-32601}}, {result:{isError:true}},
      {result:{structuredContent:{reason:'invalid'}}},
      {result:{structuredContent:{...discovery,stage:'pricing'}}},
      {result:{structuredContent:{...discovery,backend_requests:1}}}]){
    const w=widget(), done=w.submit();
    w.reply(w.events[0].id,reply);
    await done;
    assert.deepEqual(w.events.map(x=>x.method),['tools/call','finish']);
    assert.match(w.events[1].args[2],/find_flights first/);
  }
});
test('legacy host calls discovery before the follow-up',async()=>{
  const w=widget(trip,true), steps=[];
  w.window.openai.callTool=async name=>{steps.push(name);return discovery};
  w.window.openai.sendFollowUpMessage=async()=>steps.push('follow-up');
  await w.submit();
  assert.deepEqual(steps,['find_flights','follow-up']);
});
test('known flights and previews bypass flight discovery',async()=>{
  const w=widget({...trip,flight_number:'EX100',mode:'airport_arrival'}), done=w.submit();
  assert.equal(w.events[0].method,'ui/message');
  w.reply(w.events[0].id,{result:{}});
  await done;
  const demo=widget();
  demo.preview=true;
  await demo.submit();
  assert.deepEqual(demo.events.map(x=>x.method),['finish']);
});

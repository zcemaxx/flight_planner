// Shared by the submitted form and find_flights. No provider HTML or remote scripts.
function routeProgress(root,status,days,candidates=[],pricing=false,history=null){
  const make=(tag,text)=>{
    const node=document.createElement(tag);
    if(text!=null)node.textContent=text;
    return node;
  };
  const labels={pending:'Pending',verified:'Matched',empty:'No match',failed:'Check failed',unavailable:'No timetable'};
  const groups=new Map();
  for(const [id,state] of Object.entries(status)){
    const [route,day]=id.split('/').reverse();
    if(!groups.has(route))groups.set(route,[]);
    groups.get(route).push([day||days[0],state]);
  }
  const table=make('table');
  table.className='route-progress';
  table.append(make('caption','Timetable checks by departure date'));
  const head=make('tr');
  for(const title of ['Route','Timetable','Fare'])head.append(make('th',title));
  table.append(head);
  for(const [route,checks] of [...groups].sort(([a],[b])=>Number(b.startsWith('direct-'))-Number(a.startsWith('direct-'))||a.localeCompare(b))){
    const [hub,airport]=route.split('-');
    const via=hub==='direct'?null:hub;
    const matches=candidates.filter(c=>c.hub===via&&c.airport===airport);
    const row=make('tr'),cell=make('td'),details=make('details');
    const pending=checks.filter(([,state])=>state==='pending').length;
    const completed=checks.filter(([,s])=>s==='verified'||s==='empty').length;
    const summary=checks.length===1?labels[checks[0][1]]:completed+' of '+checks.length+' checked';
    details.append(make('summary',summary));
    for(const [day,state] of checks.sort())details.append(make('p',day+' · '+labels[state]));
    cell.append(details);
    const fare=pricing&&matches.some(c=>c.preferred)?'Ready to price':pending?'Pending':'Unpriced';
    row.append(make('th',(via?'Via '+via:'Direct')+' → '+airport),cell,make('td',fare));
    table.append(row);
  }
  root.replaceChildren();
  historicalTable(root,history);
  root.append(table);
  if(!candidates.length)root.append(make('p','Expand a timetable for dates. Pending checks may still return flights.'));
  else{
    const flights=make('details');
    flights.open=true;
    flights.append(make('summary',candidates.length+' dated options · local times'));
    for(const c of [...candidates].sort((a,b)=>Number(b.preferred)-Number(a.preferred))){
      const item=make('p');
      item.append(make('strong',c.flights+' · '+(c.hub?'Via '+c.hub:'Direct')),make('br'),
        c.origin+' '+c.departure_local+' → '+c.airport+' '+c.landing_local+(c.preferred?'':' · Outside preference'));
      flights.append(item);
    }
    root.append(flights,make('p','Schedule only. Check ticket protection and whether you must collect and re-check luggage.'));
  }
}

function historicalTable(root,history){
  if(!Array.isArray(history?.candidates)||!history.candidates.length)return;
  const node=(tag,text)=>{
    const el=document.createElement(tag);
    if(text!=null)el.textContent=text;
    return el;
  };
  const box=node('details');
  box.open=true;
  box.append(node('summary','Historical estimates · '+history.preferred_count+' match your time preference'));
  box.append(node('p','Local times from past flights. Dates, seats and fares are unconfirmed. Check the connecting flight and whether to collect and re-check luggage.'));
  const table=node('table'),head=node('tr');
  table.className='route-progress';
  for(const label of ['Route','Transfer','Landing'])head.append(node('th',label));
  table.append(head);
  for(const r of history.candidates){
    const line=node('tr'),route=node('td'),gap=node('td'),end=node('td');
    route.append(node('strong',r.origin+' → '+(r.hub?r.hub+' → ':'')+r.airport),
      node('p',r.flights),node('p',r.departure_local||'Departure unknown'),node('p',r.sources.join(' / ')));
    if(r.hub){
      gap.append(node('strong',r.connection_min+' min'+(r.connection_min<60?' · Tight':'')),
        node('p',r.hub_arrival_local),node('p',r.hub_departure_local));
    }else gap.textContent='Direct';
    end.append(node('strong',r.landing_local));
    if(!r.preferred)end.append(node('p','Outside preference'));
    line.append(route,gap,end);
    table.append(line);
  }
  const scroll=node('div');
  scroll.setAttribute?.('style','max-height:380px;overflow:auto');
  scroll.append(table);
  box.append(scroll);
  if(history.total>history.candidates.length)box.append(node('p','Showing '+history.candidates.length+' of '+history.total+' estimates.'));
  root.append(box);
}

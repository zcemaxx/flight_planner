// Shared by the submitted form and find_flights. No provider HTML or remote scripts.
function routeProgress(root,status,days,candidates=[],pricing=false){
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
    const summary=checks.length===1?labels[checks[0][1]]:(checks.length-pending)+' of '+checks.length+' checked';
    details.append(make('summary',summary));
    for(const [day,state] of checks.sort())details.append(make('p',day+' · '+labels[state]));
    cell.append(details);
    const fare=pricing&&matches.some(c=>c.preferred)?'Ready to price':pending?'Pending':'Unpriced';
    row.append(make('th',(via?'Via '+via:'Direct')+' → '+airport),cell,make('td',fare));
    table.append(row);
  }
  root.replaceChildren(table);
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

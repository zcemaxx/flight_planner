"""Local, offline MCP Apps test host. Run directly and open the printed URL."""
import json
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import agent_connector as c
from ground import hotel


def fixtures():
    offers = [c.Schedule(flights=f"EX10{i}", airport="LHR", terminal="T3", origin="PVG",
                         departure_local=f"2027-03-18 02:{i:02}", landing_local=f"2027-03-18 07:{10+i}",
                         fare=400 + i) for i in range(5)]
    offers.append(c.Schedule(flights="EX200 EX201", origin="PVG", hub="DOH", airport="LHR",
                             departure_local="2027-03-17 18:20", hub_arrival_local="2027-03-17 23:50",
                             hub_departure_local="2027-03-18 02:20", landing_local="2027-03-18 06:55",
                             minimum_connection_min=60, fare=460))
    criteria = dict(origin="Shanghai", destination_city="London", arrival_date="2027-03-18",
                    checked_bags=True, landing_period="morning", mode="flights_only")
    plan = c.find_flights(**criteria)
    hits = {"2027-03-18/direct-LHR", "2027-03-17/DOH-LHR"}
    search = plan["search"]
    search["attempts"] = [dict(id=k, status="results") for k in hits]
    def comparison():
        result = c.compare_itineraries(offers, checked_bags=True, search=c.FlightSearch(**search), allow_partial=True)
        return {k: v for k, v in result.items() if k not in ("recommended", "recommended_offer")}
    partial = comparison()
    search["attempts"].extend(dict(id=k, status="empty") for k in plan["search_plan"] if k not in hits)
    route = dict(airport="LHR", terminal="T3", landing="2026-12-24 07:10", flight_number="EX100",
                 checked_bags=True, exit_walk_min=20)
    transfer = hotel.RoadTransfer(minutes=45, upper_minutes=65, source="Test journey")
    door = c.plan_trip(**route, destination="Example Hotel", transport="car", transfer=transfer)
    policy = hotel.Policy(property_name="Example Hotel", source="hotel", source_url="https://example.org",
                          checkin_from="15:00", checkin_to="23:00")
    return dict(form=c.show_traveller_form(**criteria), flights=comparison(), partial=partial,
                pickup=c.predict_pickup(**route), door=door,
                hotel=c.check_hotel_arrival("LHR", "Example Hotel", "car", policy=policy,
                                           pickup_range=door["range_local"], transfer=transfer))


if __name__ == "__main__":
    pages = {"/form": c.traveller_ui(), "/flights": c.results_ui(),
             "/arrival": c.arrival_ui(), "/": """<!doctype html><meta charset="utf-8">
<title>Triplanner local checks</title>
<style>body{font:15px system-ui;background:#f0f6f6}iframe{width:100%;border:0;height:780px}
main{max-width:690px;margin:auto}pre{white-space:pre-wrap}button{padding:8px;margin:4px}</style>
<main><b>Local sample</b><nav></nav><pre></pre><iframe title="Triplanner"></iframe></main>
<script>
const fixtures=DATA, frame=document.querySelector('iframe'), log=document.querySelector('pre');
let view;
function openCard(key){
  view=key;log.textContent='';
  frame.src=key==='partial'?'flights':['form','flights'].includes(key)?key:'arrival';
}
for(const k of Object.keys(fixtures)){
  const b=document.createElement('button');b.textContent=k;b.onclick=()=>openCard(k);
  document.querySelector('nav').append(b);
}
function post(m){frame.contentWindow.postMessage({jsonrpc:'2.0',...m},location.origin)}
window.onmessage=e=>{
  if(e.source!==frame.contentWindow||e.origin!==location.origin)return;
  const {method,id,params}=e.data;
  if(method==='ui/initialize')post({id,result:{}});
  if(method==='ui/notifications/initialized')post({method:'ui/notifications/tool-result',params:{structuredContent:fixtures[view]}});
  if(method==='ui/notifications/size-changed')frame.style.height=params.height+12+'px';
  if(method==='ui/message'){log.textContent=params.content[0].text;post({id,result:{}})}
};
openCard('form');
</script>""".replace("DATA", json.dumps(fixtures()).replace("<", r"\u003c"))}

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path not in pages:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(pages[self.path].encode())

    with ThreadingHTTPServer(("127.0.0.1", 8766), Handler) as httpd:
        print("http://127.0.0.1:8766/", flush=True)
        httpd.serve_forever()

const board = document.querySelector('.board')
const buttons = [...document.querySelectorAll('.tabs button')]
const compare = board.innerHTML
const later = [
  {title:'Will I make a 09:30 meeting?', copy:'Start with the 07:10 landing. Allow for bags, then take the train and walk to the hotel. Adjust the delay to see how much time remains.', label:'Landing delay', options:['On time','15 minutes','30 minutes'], steps:['Touchdown at Heathrow','Through arrivals with bags','Train departs','Arrive at the hotel'], times:[430,495,510,545]},
  {title:'When should my driver meet me?', copy:'A driver can plan around the time you reach the arrivals hall. See how collecting a suitcase might change your pickup window.', label:'Baggage', options:['Checked luggage','Hand luggage only'], steps:['Touchdown at Heathrow','Leave the aircraft','Clear passport control','Meet your driver'], times:[430,445,480,495]}
]
function clock(m) {
  return [Math.floor(m/60),m%60].map(x=>String(x).padStart(2,'0')).join(':')
}
function show(i) {
  buttons.forEach((btn,n)=>btn.setAttribute('aria-pressed',String(n===i)))
  if (!i) {
    board.innerHTML=compare
    const fares=board.querySelector('#fares')
    board.querySelector('select').onchange=()=>fares.append(fares.firstElementChild)
    return
  }
  const trip=later[i-1]
  board.innerHTML=`<article><h3>${trip.title}</h3><p>${trip.copy}</p><label for="setting">${trip.label}</label> <select id="setting">${trip.options.map(o=>'<option>'+o+'</option>').join('')}</select></article><div class="results"></div>`
  const input=board.querySelector('select')
  function calculate() {
    const times=trip.times.map((t,n)=>t+(i===1?input.selectedIndex*15:n===3?-10*input.selectedIndex:0))
    const last=times[3], margin=570-last
    const message=i===2?'Pickup window · '+clock(last-5)+'–'+clock(last+10):Math.abs(margin)+(margin<0?' minutes late':' minutes to spare')
    board.querySelector('.results').innerHTML=trip.steps.map((step,n)=>`<div class="step"><b>${clock(times[n])}</b>${step}</div>`).join('')+`<span class="${i===1&&margin<15?'warn':''}">${message}</span>`
  }
  input.onchange=calculate
  calculate()
}
buttons.forEach((btn,i)=>btn.onclick=()=>show(i))
show(0)

// Enable only after the aggregate endpoint and privacy notice have been reviewed.
const enableCounts = false
if (enableCounts && location.origin === 'https://zcemaxx.github.io') {
  const consent = document.querySelector('#countVisit')
  let counted = false
  consent.checked = false
  document.querySelector('#counts').hidden = false
  function count(event) {
    if (!consent.checked) return
    fetch('https://flight-planner-pf5y.onrender.com/site/count/' + event, {
      method: 'POST', credentials: 'omit', referrerPolicy: 'no-referrer', redirect: 'error'
    }).catch(() => {}) // Metrics never block the sample trip.
  }
  consent.onchange = () => {
    if (consent.checked && !counted) {
      counted = true
      count('visit')
    }
  }
  buttons.forEach((btn,i) => btn.addEventListener('click', () => count(['flights','door','pickup'][i])))
}

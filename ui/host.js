// Shared by the flight results and arrival cards. Inlined by the MCP resource.
let host, ready=false, received=false, serial=1;
const pending=new Map();
const send=message=>parent.postMessage({jsonrpc:'2.0',...message},host||'*');
async function follow(button,text){
  if(button.disabled)return;
  const original=button.textContent;
  button.disabled=true;
  try{
    if(preview)throw Error();
    if(ready){
      await new Promise((resolve,reject)=>{
        const id=++serial;
        const timer=setTimeout(()=>{pending.delete(id);reject(Error())},12000);
        pending.set(id,m=>{
          clearTimeout(timer);pending.delete(id);
          if(m.error||m.result?.isError)reject(Error());
          else resolve();
        });
        send({id,method:'ui/message',params:{role:'user',content:[{type:'text',text}]}});
      });
    }else if(window.openai?.sendFollowUpMessage)await window.openai.sendFollowUpMessage({prompt:text});
    else throw Error();
    if(button.tagName==='SELECT')button.replaceWith('Sent to chat');
    else button.textContent='Sent to chat';
  }catch{
    const fallback=document.createElement('textarea');
    fallback.readOnly=true;fallback.value=text;
    fallback.setAttribute('aria-label','Follow-up request');
    button.after(' If this did not appear in chat, copy the request below.',fallback);
    if(button.tagName!=='SELECT')button.textContent=original;
  }
}
if(!preview){
  window.addEventListener('message',event=>{
    const m=event.data;
    if(event.source!==parent||(host&&event.origin!==host)||m?.jsonrpc!=='2.0')return;
    if(m.id===1&&m.result&&!m.method&&!ready){
      if(event.origin!=='null')host=event.origin;
      ready=true;
      send({method:'ui/notifications/initialized'});
      new ResizeObserver(()=>send({method:'ui/notifications/size-changed',
        params:{height:Math.ceil(document.body.getBoundingClientRect().height)}})).observe(document.body);
    }else if(!m.method&&pending.has(m.id))pending.get(m.id)(m);
    else if(m.method==='ui/notifications/tool-result'&&m.params?.structuredContent){
      received=true;render(m.params.structuredContent);
    }
  });
  send({id:1,method:'ui/initialize',params:{appInfo:{name:'triplanner-results',version:'1.9.10'},appCapabilities:{},protocolVersion:'2026-01-26'}});
  setTimeout(()=>{if(!received&&window.openai?.toolOutput)render(window.openai.toolOutput)},1500);
}

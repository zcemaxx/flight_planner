// Discovery stays in the form. Only compare_itineraries opens a results widget.
function routeProgress(root){
  const message=document.createElement('p');
  message.setAttribute?.('role','status');
  message.textContent='Routes checked. Next step is to verify schedules and prices.';
  root.replaceChildren(message);
}

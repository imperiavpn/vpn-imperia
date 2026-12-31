// The link is constructed server-side from an active registry encoder and a verified /sub.
const copy=document.getElementById('copy-url');
copy.onclick=async()=>{
  const text=document.getElementById('sub-url');
  try{
    await navigator.clipboard.writeText(text.textContent);
    copy.textContent='Скопировано ✓';
    setTimeout(()=>copy.textContent='Скопировать ссылку',2000);
  }catch{
    window.getSelection()?.selectAllChildren(text);
    copy.textContent='Выделено · скопируйте вручную';
  }
};

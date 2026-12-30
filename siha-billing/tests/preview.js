const player=document.querySelector('video');
const toggle=document.querySelector('.movie button');
const reduced=matchMedia('(prefers-reduced-motion: reduce)');
const label=()=>{toggle.textContent=player.paused?'Воспроизвести':'Пауза';};
function play(){player.play().catch(()=>{player.controls=true;label();});}
player.controls=false;toggle.hidden=false;label();
player.onpause=player.onplaying=label;
player.onclick=toggle.onclick=()=>player.paused?play():player.pause();
const intro=document.querySelector('#bot-intro img');
const still=document.querySelector('#bot-intro canvas');
const replay=document.querySelector('.intro button');
function showIntro(playing){
  intro.hidden=!playing;
  still.hidden=playing;
  replay.textContent=playing?'Пауза':'Воспроизвести';
}
function ready(){
  still.getContext('2d').drawImage(intro,0,0);
  replay.hidden=false;
  showIntro(!reduced.matches);
}
intro.hidden=reduced.matches;
if(intro.complete&&intro.naturalWidth)ready();
else intro.addEventListener('load',ready,{once:true});
replay.onclick=()=>showIntro(intro.hidden);
reduced.onchange=()=>{if(reduced.matches){player.pause();showIntro(false);}};
if(!reduced.matches)play();

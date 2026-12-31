// From siha-billing, with playwright-core, Chromium and ffmpeg. Pass brand name and hero subtitle.
const fs=require('node:fs'),{spawn}=require('node:child_process'),{once}=require('node:events');
const {chromium}=require('playwright-core');
const [title,subtitle]=process.argv.slice(2),src='frontend/public/',out='bot/media/';
if(!title||!subtitle)throw Error('Provide brand name and hero subtitle');
fs.mkdirSync(out,{recursive:true});
const font=file=>'data:font/ttf;base64,'+fs.readFileSync(src+file).toString('base64');
// Append --description to render just the BotFather GIF, without rewriting the approved PNG/MP4.
const mode=process.argv[4];
const welcome=mode==='--welcome';
const description=mode==='--description'||welcome;
const frames=description?110:264; // 8.8 s, exactly 8 centiseconds per GIF frame, no duplicate endpoint.

async function encode(page,rate,args){
 const ff=spawn('ffmpeg',['-hide_banner','-loglevel','error','-y','-f','image2pipe','-framerate',rate,
   '-vcodec','png','-i','pipe:0','-an',...args],{stdio:['pipe','ignore','inherit'],windowsHide:true});
 const done=once(ff,'close');
 try{
  for(let i=0;i<frames;i++){
   const bytes=Buffer.from(await page.evaluate(p=>window.frame(p),i/frames),'base64');
   if(!ff.stdin.write(bytes))await once(ff.stdin,'drain');
  }
 }finally{ff.stdin.end();}
 if((await done)[0]!==0)throw Error('Encoding failed');
}
async function renderDescription(page){
 const path=require('node:path');
 const tmp=fs.mkdtempSync(path.join(require('node:os').tmpdir(),'imperia-gif-'));
 const raw=path.join(tmp,'frames.mkv'),palette=path.join(tmp,'palette.png');
 const ffmpeg=(...args)=>require('node:child_process').execFileSync('ffmpeg',
   ['-hide_banner','-loglevel','error','-i',raw,...args],{windowsHide:true});
 try{
  // Use the lossless scene to avoid dithering H.264 noise on the stationary graphite background.
  await encode(page,'25/2',['-vf',`${welcome?'scale=960:540':'crop=1152:648:0:36,scale=640:360'}:flags=lanczos+accurate_rnd,setsar=1,format=rgb24`,
    '-c:v','ffv1','-pix_fmt','bgr0','-threads','4',raw]);
  ffmpeg('-vf','palettegen=max_colors=48:stats_mode=full','-frames:v','1',palette);
  ffmpeg('-i',palette,'-filter_complex','[0:v][1:v]paletteuse=dither=bayer:bayer_scale=4:diff_mode=rectangle',
    '-an','-loop','0','-y',out+(welcome?'welcome.gif':'description.gif'));
 }finally{
  for(const file of [raw,palette])if(fs.existsSync(file))fs.unlinkSync(file);
  fs.rmdirSync(tmp);
 }
}
(async()=>{
 const browser=await chromium.launch({args:['--disable-background-networking']});
 try{
  const page=await browser.newPage();
  await page.route('**/*',r=>r.abort());
  await page.evaluate(async({title,subtitle,emblem,crown,serif,sans,welcome})=>{
   const canvas=(w,h)=>Object.assign(document.createElement('canvas'),{width:w,height:h});
   async function svg(s){
    const img=new Image();
    img.src='data:image/svg+xml;charset=UTF-8,'+encodeURIComponent(s);
    await img.decode();return img;
   }
   const lace=await svg(emblem.replace(/<circle[^>]*\/>/g,''));
   const rims=await svg(emblem.replace(/<use[^>]*\/>/g,''));
   const mark=await svg(crown.replace('<svg ','<svg width="1536" height="1536" '));
   for(const [name,url] of [['Regal',serif],['Text',sans]])
    document.fonts.add(await new FontFace(name,'url('+url+')').load());
   function compose(icon){
    // Give the 16:9 Welcome Picture the full pulse radius, including the last fading ring.
    const wide=welcome&&!icon;
    const w=icon?1024:wide?1312:1152,h=icon?1024:wide?738:720,x=w/2,y=icon?512:wide?272:263;
    const d=icon?740:404,edge=d*.476;
    const buffer=canvas(w*2,h*2),screen=canvas(w,h),c=buffer.getContext('2d',{alpha:false});
    const finish=screen.getContext('2d',{alpha:false,willReadFrequently:true});
    c.scale(2,2);
    c.imageSmoothingQuality=finish.imageSmoothingQuality='high';
    const paint=c.createRadialGradient(x,y,0,x,y,650);
    paint.addColorStop(0,'#262628');paint.addColorStop(.38,'#1b1d20');paint.addColorStop(1,'#0e1013');
    c.fillStyle=paint;c.fillRect(0,0,w,h);
    c.save();c.translate(x,y);
    const halo=c.createRadialGradient(0,0,edge-1.5,0,0,edge*1.41);
    halo.addColorStop(0,'#f3c67600');halo.addColorStop(.022,'#f3c67631');
    halo.addColorStop(.11,'#e7b66610');halo.addColorStop(1,'#e7b66600');
    c.fillStyle=halo;c.fillRect(-x,-y,w,h);
    const layer=img=>c.drawImage(img,-d/2,-d/2,d,d);
    layer(rims);c.shadowBlur=36;c.shadowColor='#080a0cba';layer(mark);c.restore();
    if(!icon){
     c.save();
     if(wide)c.translate(0,9);
     for(let side of [-1,1]){
      c.save();c.translate(x,0);c.scale(side,1);
      const glint=c.createLinearGradient(235,0,x,0);
      glint.addColorStop(0,'#dbad6900');glint.addColorStop(.38,'#dbad6935');glint.addColorStop(1,'#dbad6959');
      c.strokeStyle=glint;c.lineWidth=.85;
      for(let i=0;i<30;i++){
       c.beginPath();c.moveTo(187,378+i*3.4);c.bezierCurveTo(382,252+i*11,385,659-i*9,wide?700:630,480-i*6.8);c.stroke();
      }
      c.restore();
     }
     function label(str,base,size,font,max,space,fill){
      c.textAlign='center';c.letterSpacing=space+'px';
      do{c.font=size+'px '+font;size--;}while(c.measureText(str).width>max&&size>15);
      c.fillStyle=fill;c.fillText(str,x,base,max);
     }
     const gold=c.createLinearGradient(0,503,0,594);
     gold.addColorStop(0,'#ffecbf');gold.addColorStop(.52,'#f6d79d');gold.addColorStop(1,'#ca9756');
     label(title,583,98,'Regal',870,1,gold);
     label(subtitle,647,32,'Text',920,.8,'#d7cdbb');
     c.restore();
    }
    const base=canvas(w*2,h*2);base.getContext('2d').drawImage(buffer,0,0);
    return phase=>{
     c.drawImage(base,0,0,w,h);
     c.save();c.translate(x,y);
     for(let i=0;i<4;i++){
      const t=(phase+i/4+.035)%1;
      const alpha=.22*Math.min(1,t/.08)*(1-Math.max(0,t-.34)/.66);
      c.beginPath();c.arc(0,0,edge-1+edge*.398*t**2.25,0,Math.PI*2);
      c.strokeStyle='rgba(239,195,121,'+alpha+')';c.lineWidth=icon?2:1.45;c.stroke();
     }
     // 21 lobes. Advance one repeat while keeping the metallic gradient fixed.
     c.rotate(phase*2*Math.PI/21);
     layer(lace);c.restore();
     finish.drawImage(buffer,0,0,w,h);
     return screen.toDataURL('image/png').split(',')[1];
    };
   }
   window.icon=compose(true)(0);window.frame=compose(false);
  },{title,subtitle,welcome,emblem:fs.readFileSync(src+'seal.svg','utf8'),crown:fs.readFileSync(src+'seal-crown.svg','utf8'),
     serif:font('LiberationSerif-Regular.ttf'),sans:font('LiberationSans-Regular.ttf')});
  if(description)await renderDescription(page);
  else{
   fs.writeFileSync(out+'avatar.png',Buffer.from(await page.evaluate(()=>window.icon),'base64'));
   await encode(page,'30',['-vcodec','libx264','-preset','medium','-threads','4','-crf','15',
    '-pix_fmt','yuv420p','-vf','scale=out_color_matrix=bt709','-colorspace','bt709','-color_trc','bt709',
    '-color_primaries','bt709','-movflags','+faststart',out+'header.mp4']);
  }
  console.log('Rendered',frames,'frames');
 }finally{await browser.close();}
})().catch(err=>{console.error(err);process.exitCode=1;});

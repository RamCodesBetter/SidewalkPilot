const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const {pathToFileURL} = require('node:url');
const {chromium} = require('playwright');

async function verifyFrameFit(page) {
  const panels = page.locator('.pane:visible .stage');
  const gaps = () => panels.evaluateAll(stages => stages.map(stage => {
    const frame = stage.getBoundingClientRect();
    const art = stage.querySelector('.imagebox > :first-child').getBoundingClientRect();
    const css = getComputedStyle(stage);
    return [art.left - frame.left - parseFloat(css.borderLeftWidth),
      art.top - frame.top - parseFloat(css.borderTopWidth),
      frame.right - parseFloat(css.borderRightWidth) - art.right,
      frame.bottom - parseFloat(css.borderBottomWidth) - art.bottom];
  }));
  const check = async () => {
    for (const edges of await gaps()) {
      assert.ok(edges.every(px => Math.abs(px) < 0.1), 'Fit gaps [left, top, right, bottom]: ' + edges);
    }
  };
  await page.locator('#reference').check();
  for (const width of [1440, 1280, 390]) {
    await page.setViewportSize({width, height:900});
    await check();
  }
  await page.click('#zoom-in');
  const stage = page.locator('#stage-original');
  assert.ok(await stage.evaluate(el => {
    el.scrollTo(el.scrollWidth, el.scrollHeight);
    return el.scrollLeft > 0 && el.scrollTop > 0;
  }), 'Zoomed frames must still pan on both axes');
  await page.click('#fit');
  await check();
  await page.setViewportSize({width:1440, height:900});
  await page.click('button[data-layout=stack]');
  await check();
  await page.click('button[data-layout=columns]');
  await page.locator('#reference').uncheck();
}

async function verifyMultiPaneColors(page, frame, keys) {
  const panes=page.locator('#panes');
  await page.locator('label:has(input[name=mode][value=source])').click();
  const source=(await panes.screenshot()).toString('base64');
  await page.locator('label:has(input[name=mode][value=overlay])').click();
  await page.locator('#opacity').fill('100');
  await page.locator('#opacity').fill('40');
  const overlay=(await panes.screenshot()).toString('base64');
  const pngs=Object.fromEntries(keys.map(k=>[k,frame.predictions[k].png_base64]));
  const results=await panes.evaluate(async (el,{source,overlay,pngs})=>{
    async function read(encoded){
      const image=new Image();image.src='data:image/png;base64,'+encoded;await image.decode();
      const canvas=document.createElement('canvas');canvas.width=image.width;canvas.height=image.height;
      const ctx=canvas.getContext('2d');ctx.drawImage(image,0,0);
      return ctx.getImageData(0,0,image.width,image.height);
    }
    const [before,after]=await Promise.all([read(source),read(overlay)]);
    const grid=el.getBoundingClientRect(), results={};
    for(const [key,png] of Object.entries(pngs)){
      const mask=await read(png), shape=el.querySelector('#view-'+key).getBoundingClientRect();
      const cls=(x,y)=>mask.data[4*(y*mask.width+x)];
      let samples=0,wrong=0,foreground=0;
      for(let y=4;y<shape.height-4;y+=3)for(let x=4;x<shape.width-4;x+=3){
        const col=Math.floor((x+.5)*mask.width/shape.width), row=Math.floor((y+.5)*mask.height/shape.height);
        const label=cls(col,row);
        // Exclude ambiguous edge pixels where browser downsampling can mix both classes.
        if([[-5,0],[5,0],[0,-5],[0,5]].some(([dx,dy])=>cls(col+dx,row+dy)!==label))continue;
        const i=4*(Math.round(shape.top-grid.top+y)*before.width+Math.round(shape.left-grid.left+x));
        const off=[30,210,140].some((green,c)=>{
          const expected=label===1?.6*before.data[i+c]+.4*green:before.data[i+c];
          return Math.abs(after.data[i+c]-expected)>5;
        });
        samples++;foreground+=label===1;wrong+=off;
      }
      results[key]={samples,foreground,wrong};
    }
    return results;
  },{source,overlay,pngs});
  for(const [key,{samples,foreground,wrong}] of Object.entries(results)){
    assert.ok(foreground>100&&samples-foreground>100&&wrong/samples<.01,`${key}: ${JSON.stringify(results[key])}`);
  }
  console.log('Frame 18: all',keys.length,'40% overlays match their own saved PNG and the source photograph.');
}

(async () => {
  const root = path.resolve(process.argv[2]);
  const data = JSON.parse(fs.readFileSync(path.join(root, 'manifest.json')));
  const keys = Object.keys(data.models);
  assert.equal(data.frames.length, data.count);
  if(process.argv[3])assert.equal(data.count,Number(process.argv[3]));
  assert.equal(new Set(data.frames.map(f => f.id)).size, data.count);
  if(data.selection){
    assert.ok(keys.includes('d'));
    const actual = {};
    for(const f of data.frames) actual[f.recording_run]=(actual[f.recording_run]||0)+1;
    assert.deepEqual(actual,data.selection.runs);
    assert.equal(Object.keys(actual).length,5);
    assert.ok(Object.values(actual).every(n=>n===data.count/5));
    assert.equal(data.partition,'mixed inspection');
  }
  // Headless Chrome normally hides scrollbar gutters, concealing fit errors seen on a desktop.
  const browser = await chromium.launch({executablePath:process.env.CHROME_PATH,
    ignoreDefaultArgs:['--hide-scrollbars'],args:['--no-sandbox','--disable-features=OverlayScrollbar']});
  try {
    const page = await browser.newPage({viewport:{width:1440,height:900}});
    const errors=[];
    page.on('pageerror', e=>errors.push(e.message));
    await page.goto(pathToFileURL(path.join(root,'index.html')).href);
    const ready=()=>page.waitForFunction(()=>!document.body.classList.contains('loading'));
    await ready();
    if(data.compatible_review_package_ids?.length && data.selection?.retained_count){
      const k=keys[0], f=data.frames[data.selection.retained_count-1];
      const row={model:k,source_sha256:f.id,prediction_sha256:f.predictions[k].sha256,decision:'correct',notes:'prior review'};
      await page.evaluate(({current,prior,index,k,id,row})=>{
        localStorage.removeItem('sp-beta-comparison:'+current);
        localStorage.setItem('sp-beta-comparison:'+prior,JSON.stringify({index,target:k,visible:[k],reviews:{[id+':'+k]:row}}));
      },{current:data.package_id,prior:data.compatible_review_package_ids[0],index:data.selection.retained_count-1,k,id:f.id,row});
      await page.reload();await ready();
      assert.equal(await page.locator('#filename').innerText(),f.name);
      assert.equal(await page.locator('#notes').inputValue(),row.notes);
      await page.evaluate(()=>localStorage.clear());await page.reload();await ready();
      if(keys.includes('f')){
        const previous=Object.fromEntries(Object.entries(data.models).filter(([key])=>!['f','fb','fs'].includes(key)));
        const imported={schema:'sidewalkpilot-beta-comparison-ratings-v1',package_id:data.compatible_review_package_ids[0],
          partition:data.partition,models:previous,reviews:{[f.id+':'+k]:row}};
        const upload=()=>page.locator('#import-file').setInputFiles({name:'prior.json',mimeType:'application/json',buffer:Buffer.from(JSON.stringify(imported))});
        await upload();
        await page.waitForFunction(()=>document.getElementById('message').textContent==='Review imported.');
        imported.models[k]={...previous[k],checkpoint_sha256:'wrong'};
        await upload();
        await page.waitForFunction(()=>document.getElementById('message').textContent==='Review belongs to another package or model.');
        await page.evaluate(()=>localStorage.clear());await page.reload();await ready();
      }
    }
    for (const key of keys) {
      await page.locator('input[name=visible][value='+key+']').check();
      await ready();
    }
    assert.equal(await page.locator('.pane:visible').count(),keys.length+1);
    await verifyFrameFit(page);
    if(data.selection){
      const jump=async n=>{await page.locator('#position').fill(String(n));await page.locator('#position').press('Enter');await ready();};
      await jump(18);await jump(19);await jump(18);
      assert.equal(await page.locator('#unknown-legend').isVisible(),false);
      // Keep the whole grid on screen: a beyond-viewport screenshot can reflow the page scrollbar.
      const viewport=page.viewportSize();
      await page.setViewportSize({...viewport,height:await page.evaluate(()=>document.documentElement.scrollHeight+32)});
      await verifyMultiPaneColors(page,data.frames[17],keys);
      await page.setViewportSize(viewport);
      await jump(1);
    }
    const first=data.frames[0];
    function expand(rec){
      const pixels=new Uint8Array(first.size[0]*first.size[1]);
      let k=0;for(let i=0;i<rec.rle.length;i+=2){pixels.fill(rec.rle[i],k,k+rec.rle[i+1]);k+=rec.rle[i+1];}
      assert.equal(k,pixels.length);return pixels;
    }
    const ref=expand(first.reference);
    for(const key of keys){
      const pred=expand(first.predictions[key]), counts=[0,0,0,0];
      for(let i=0;i<pred.length;i++)if(ref[i]!==255)counts[2*ref[i]+pred[i]]++;
      const [tn,fp,fn,tp]=counts;
      const s=tp/(tp+fp+fn),b=tn/(tn+fp+fn);
      const scores=[tp/(tp+fp),tp/(tp+fn),2*tp/(2*tp+fp+fn),s,b,(s+b)/2];
      assert.deepEqual(await page.locator('#pane-'+key+' dd').allTextContents(),
        scores.map(v=>Number.isFinite(v)?(100*v).toFixed(2)+'%':'N/A'));
    }
    for(const key of keys.filter(k=>k!=='es')){
      await page.locator('input[name=visible][value='+key+']').uncheck();await ready();
    }
    assert.equal(await page.locator('.pane:visible').count(),2);
    assert.equal(await page.locator('dd[data-better=true]:visible').count(),0);
    await page.keyboard.press('2');await page.keyboard.press('1');await ready();
    assert.equal(await page.locator('#position').inputValue(),'2');
    await page.reload();await ready();
    assert.equal(await page.locator('input[name=target]:checked').inputValue(),'es');
    await page.locator('input[name=visible][value=cb]').check();await ready();
    await page.locator('#reference').check();
    await page.screenshot({path:'/tmp/model-lab-desktop.png'});
    await page.setViewportSize({width:390,height:844});
    assert(await page.evaluate(()=>document.documentElement.scrollWidth<=innerWidth));
    await page.screenshot({path:'/tmp/model-lab-mobile.png'});
    assert.deepEqual(errors,[]);
    await page.locator('#position').fill(String(data.count));await page.locator('#position').press('Enter');await ready();
    assert.equal(await page.locator('#filename').textContent(),data.frames.at(-1).name);
    if(data.selection){
      const unlabelled=data.frames.findIndex(f=>!f.reference);
      await page.locator('#position').fill(String(unlabelled+1));await page.locator('#position').press('Enter');await ready();
      assert.equal(await page.locator('#reference').isDisabled(),true);
      assert.ok((await page.locator('#pane-cb dd').allTextContents()).every(v=>v==='N/A'));
      await page.selectOption('#run-jump',data.frames[0].recording_run);await ready();
      assert.equal(await page.locator('#position').inputValue(),'1');

      // Score the *displayed* green footprint against the saved PNG, not the RLE
      // used by the viewer. Correct overlap metrics alone cannot catch a CSS offset.
      const idx=data.frames.findIndex(f=>f.id==='cf70e72e094ec663e062199f0419fb5ab376cd33d3f15155fbaf21d6b23b68fa');
      if(idx>=0){
        await page.locator('#position').fill(String(idx+1));await page.locator('#position').press('Enter');await ready();
        await page.locator('input[name=visible][value=d]').check();await ready();
        await page.locator('#opacity').fill('100');
        for(const [width,zoom] of [[1440,false],[390,true]]){
          await page.setViewportSize({width,height:900});
          if(zoom)await page.click('#zoom-in');
          const stage=page.locator('#stage-d');
          await stage.scrollIntoViewIfNeeded();
          const shown=(await page.screenshot()).toString('base64');
          const agreement=await stage.evaluate(async (el,{shown,png})=>{
            async function raster(bytes){
              const im=new Image();im.src='data:image/png;base64,'+bytes;await im.decode();
              const c=document.createElement('canvas');c.width=im.width;c.height=im.height;
              const ctx=c.getContext('2d');ctx.drawImage(im,0,0);
              return {width:c.width,height:c.height,px:ctx.getImageData(0,0,c.width,c.height).data};
            }
            const shot=await raster(shown),mask=await raster(png);
            const view=el.getBoundingClientRect(),bounds=el.querySelector('.aligned-mask').getBoundingClientRect();
            // Compare screen pixels inside the scrollport, excluding borders and the actual native scrollbar gutters.
            const left=Math.max(0,Math.ceil(view.left+el.clientLeft)),top=Math.max(0,Math.ceil(view.top+el.clientTop));
            const right=Math.min(shot.width,Math.floor(view.left+el.clientLeft+el.clientWidth));
            const bottom=Math.min(shot.height,Math.floor(view.top+el.clientTop+el.clientHeight));
            let intersection=0,union=0,knownBg=0;
            for(let y=top;y<bottom;y++)for(let x=left;x<right;x++){
              const c=Math.floor((x+.5-bounds.left)*mask.width/bounds.width);
              const r=Math.floor((y+.5-bounds.top)*mask.height/bounds.height);
              if(c<0||c>=mask.width||r<0||r>=mask.height)continue;
              const k=4*(y*shot.width+x);
              const green=Math.abs(shot.px[k]-30)<5&&Math.abs(shot.px[k+1]-210)<5&&Math.abs(shot.px[k+2]-140)<5;
              const expected=mask.px[4*(r*mask.width+c)]===1;
              if(green||expected)union++;
              if(green&&expected)intersection++;
              if(!expected)knownBg++;
            }
            return {iou:intersection/union,bg:knownBg,aspect:bounds.width/bounds.height};
          },{shown,png:data.frames[idx].predictions.d.png_base64});
          assert.ok(agreement.bg>100&&agreement.iou>.98,JSON.stringify(agreement));
          assert.ok(Math.abs(agreement.aspect-16/9)<.01,'distorted photo');
          console.log('Frame 18 displayed-mask vs PNG IoU:',width,agreement.iou);
        }
      }
    }
    console.log('Passed:',keys.length,'checkpoints, six independently computed scores, selection, ratings, persistence, last photo and mobile layout.');
  }finally{await browser.close();}
})().catch(e=>{console.error(e);process.exitCode=1;});

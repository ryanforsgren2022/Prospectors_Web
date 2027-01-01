// Local-only rendering and review-form smoke test. No decisions are submitted.
import {chromium} from 'playwright';
import {createHmac} from 'node:crypto';
import {readFileSync,writeFileSync,mkdirSync,readdirSync,existsSync} from 'node:fs';
import {execFileSync} from 'node:child_process';
import assert from 'node:assert/strict';
import {dirname,join} from 'node:path';
import {fileURLToPath} from 'node:url';
import {gunzipSync} from 'node:zlib';

const local=dirname(fileURLToPath(import.meta.url));
const root='/media/ryan/659a5ffc-7124-4da1-b7ab-873c8e97c14c/AEM/local/state/acquisition/historic-institutions';
// The worker performs the drive guard before this test creates browser files.
execFileSync('bash',[join(local,'institutions-worker.sh'),'status','--state','ia']);
const out=join(root,'tests/browser');mkdirSync(out,{recursive:true});
process.env.TMPDIR=join(root,'tmp');process.env.SQLITE_TMPDIR=process.env.TMPDIR;
const build=join(root,'builds/ia/current');
const manifest=JSON.parse(readFileSync(join(build,'manifest.json'),'utf8'));
const features=JSON.parse(readFileSync(join(build,'candidates.geojson'),'utf8')).features;
assert(features.length>0,'Iowa pilot must contain real drawable candidates');
const archive='/media/ryan/659a5ffc-7124-4da1-b7ab-873c8e97c14c/AEM/historic-institutions/ia/tiles/ia-historic-institutions-candidates.mbtiles';
const records=JSON.parse(execFileSync('/usr/bin/python3',['-c',
 'import sqlite3,json,base64,sys; db=sqlite3.connect("file:"+sys.argv[1]+"?mode=ro",uri=True); print(json.dumps([[z,x,(1<<z)-1-y,base64.b64encode(b).decode()] for z,x,y,b in db.execute("SELECT zoom_level,tile_column,tile_row,tile_data FROM tiles")]))',archive],{encoding:'utf8',maxBuffer:32*1024*1024}));
const tiles=new Map(records.map(([z,x,y,body])=>[`${z}/${x}/${y}`,Buffer.from(body,'base64')]));
const keys=Object.fromEntries(readFileSync(join(local,'state/keys'),'utf8').trim().split('\n').map(line=>{const n=line.indexOf('=');return[line.slice(0,n),line.slice(n+1)]}));
const expires=Math.floor(Date.now()/1000)+600;
const sign=(body,secret)=>{const payload=Buffer.from(JSON.stringify(body)).toString('base64url');return payload+'.'+createHmac('sha256',secret).update(payload).digest('base64url')};
const cookie='__Secure-prospectors_access='+sign({userId:'institutions-local-render-test',map:'prospectors-midwest',expires},keys.ACCESS_COOKIE_SECRET)+
 '; __Secure-aem_data_access='+sign({userId:'institutions-local-render-test',maps:['prospectors','prospectors-midwest'],expires},keys.DATA_ACCESS_SECRET);
const cache='/home/ryan/.cache/ms-playwright';
const executable=readdirSync(cache).filter(name=>name.startsWith('chromium_headless_shell-')).map(name=>join(cache,name,'chrome-headless-shell-linux64/chrome-headless-shell')).find(existsSync);
assert(executable,'Installed Chromium headless shell is required');
const browser=await chromium.launch({executablePath:executable,args:['--enable-unsafe-swiftshader','--use-gl=angle','--use-angle=swiftshader']});
let results={site:'http://localhost:8780/midwest/',scope:'Temporary candidate render test; no map integration or real record approval',source_records:manifest.source_records,candidates:features.length};
try{
 const ctx=await browser.newContext({viewport:{width:1100,height:780}});
 // Local signatures live only in this disposable localhost cookie jar.
 await ctx.addCookies(cookie.split('; ').map(pair=>{const at=pair.indexOf('=');return{name:pair.slice(0,at),value:pair.slice(at+1),domain:'localhost',path:'/',secure:true,httpOnly:true,sameSite:'Lax'}}));
 await ctx.route('http://localhost:8780/__institutions-review-test',route=>route.fulfill({status:200,contentType:'text/html',body:readFileSync(join(build,'review.html'))}));
 await ctx.route(/http:\/\/localhost:8780\/__institutions-worker-test\/ia\/\d+\/\d+\/\d+\.pbf/,route=>{
  const key=new URL(route.request().url()).pathname.split('/').slice(-3).join('/').replace('.pbf','');
  const body=tiles.get(key);
  const raw=body&&body[0]===0x1f&&body[1]===0x8b?gunzipSync(body):body;
  return route.fulfill({status:raw?200:204,contentType:'application/x-protobuf',body:raw||Buffer.alloc(0)});
 });
 const review=await ctx.newPage();
 const errors=[];review.on('pageerror',error=>errors.push(error.message));
 await review.goto('http://localhost:8780/__institutions-review-test');
 assert.equal(await review.locator('article').count(),manifest.source_records);
 await review.screenshot({path:join(out,'review.png'),fullPage:false});
 const row=review.locator('article:not(.held)').first();
 await row.locator('select').nth(0).selectOption('include');
 await row.locator('select').nth(2).selectOption('current');
 await row.locator('input[type=url]').fill('https://example.org/historical-evidence');
 await row.locator('textarea').first().fill('Synthetic UI test only; do not execute this command.');
 await row.getByRole('button').click();
 assert.match(await row.locator('[role=status]').innerText(),/Explicitly approve this current facility/);
 assert.equal(await row.locator('textarea.command').inputValue(),'');
 await row.locator('input[type=checkbox]').check();
 await row.getByRole('button').click();
 const generated=await row.locator('textarea.command').inputValue();
 assert(generated.includes('--allow-current')&&generated.includes('--record-sha256'));
 assert.deepEqual(errors,[]);
 results.review_ui={records_displayed:manifest.source_records,current_approval_gate:'passed',record_fingerprint_required:true,decisions_submitted:0};
 const page=await ctx.newPage();
 page.on('pageerror',error=>console.log('Local page script error:',error.message.slice(0,240)));
 page.on('response',response=>{const url=new URL(response.url());if(url.origin==='http://localhost:8780'&&response.status()>=400)console.log('Local resource:',response.status(),url.pathname)});
 const response=await page.goto(results.site,{waitUntil:'domcontentloaded'});
 assert.equal(response.status(),200,'Local Midwest page must load');
 console.log('Local page:',new URL(page.url()).pathname,await page.title());
 await page.waitForFunction(()=>Boolean(window.maplibregl?.Map),undefined,{timeout:15000});
 const coords=features.map(item=>item.geometry.coordinates);
 const bounds=[[Math.min(...coords.map(p=>p[0])),Math.min(...coords.map(p=>p[1]))],[Math.max(...coords.map(p=>p[0])),Math.max(...coords.map(p=>p[1]))]];
 await page.evaluate(async bounds=>{
  const container=document.createElement('div');container.id='institutions-worker-test';Object.assign(container.style,{position:'fixed',inset:'0',zIndex:'2147483647'});document.body.append(container);
  const map=new maplibregl.Map({container,style:{version:8,sources:{},layers:[{id:'background',type:'background',paint:{'background-color':'#eceee7'}}]},center:[-93.5,42],zoom:6,pitch:0});window.institutionsTestMap=map;
  map.on('error',event=>console.error('Candidate render error:',event.error?.message));
  await new Promise(resolve=>map.once('load',resolve));
  map.addSource('institutions-worker-candidates',{type:'vector',tiles:[location.origin+'/__institutions-worker-test/ia/{z}/{x}/{y}.pbf'],minzoom:6,maxzoom:16});
  map.addLayer({id:'institutions-worker-candidates',type:'circle',source:'institutions-worker-candidates','source-layer':'historic_institutions',paint:{'circle-radius':7,'circle-stroke-width':2,'circle-stroke-color':'#ffffff','circle-color':['match',['get','feature_type'],'psychiatric_institution','#385d92','#9a5b39']}});
  map.fitBounds(bounds,{padding:65,maxZoom:8,duration:0});
 },bounds);
 await page.waitForFunction(()=>window.institutionsTestMap.isSourceLoaded('institutions-worker-candidates'),undefined,{timeout:30000});
 await page.waitForFunction(()=>window.institutionsTestMap.queryRenderedFeatures({layers:['institutions-worker-candidates']}).length>0,undefined,{timeout:15000});
 const rendered=await page.evaluate(()=>[...new Set(institutionsTestMap.queryRenderedFeatures({layers:['institutions-worker-candidates']}).map(f=>f.properties.aem_id))].sort());
 const expected=features.map(f=>f.properties.aem_id).sort();
 assert.deepEqual(rendered,expected,'Every candidate must render in the fit viewport');
 await page.screenshot({path:join(out,'local-map-candidates.png')});
 results.map_render={passed:true,source_layer:'historic_institutions',unique_features_rendered:rendered.length,all_candidate_ids_rendered:true};
 writeFileSync(join(out,'results.json'),JSON.stringify(results,null,2)+'\n');
 console.log(JSON.stringify(results));
}finally{await browser.close()}

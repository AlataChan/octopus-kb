import fs from 'node:fs/promises';
import path from 'node:path';
import {fileURLToPath,pathToFileURL} from 'node:url';
import {createRequire} from 'node:module';
let playwright;
try{playwright=createRequire(import.meta.url)('playwright')}
catch(error){
 const modules=process.env.RUNTIME_NODE_MODULES||process.env.CODEX_PRIMARY_RUNTIME_NODE_MODULES;
 if(!modules)throw new Error('Set RUNTIME_NODE_MODULES to an existing node_modules directory containing playwright.',{cause:error});
 playwright=createRequire(path.join(modules,'__runtime__.cjs'))('playwright');
}
const {chromium}=playwright;
const root=path.dirname(path.dirname(fileURLToPath(import.meta.url)));
let browser;
try{
 browser=await chromium.launch({headless:true,...(process.env.DIAGRAM_CHROMIUM_EXECUTABLE?{executablePath:process.env.DIAGRAM_CHROMIUM_EXECUTABLE}:{})});
 const page=await browser.newPage({viewport:{width:2400,height:1350},deviceScaleFactor:1});
 await page.goto(pathToFileURL(path.join(root,'index.html')).href);
 await page.evaluate(()=>{document.body.classList.add('export');document.querySelector('.page').style.transform='none';document.body.style.height='auto'});
 await page.evaluate(async()=>{await document.fonts.ready;await Promise.all([...document.images].map(img=>img.decode()))});
 const check=await page.evaluate(()=>({images:[...document.images].map(img=>({src:img.getAttribute('src'),loaded:img.complete&&img.naturalWidth>0})),size:{width:document.querySelector('.page').offsetWidth,height:document.querySelector('.page').offsetHeight},overflow:[...document.querySelectorAll('.result')].map(x=>({label:x.querySelector('h2').textContent,overflow:x.scrollHeight>x.clientHeight}))}));
 if(check.images.some(x=>!x.loaded)||check.overflow.some(x=>x.overflow))throw new Error(JSON.stringify(check));
 await page.locator('.page').screenshot({path:path.join(root,'一套知识-五类成果介绍页.png')});
 await fs.writeFile(path.join(root,'source','page-validation.json'),JSON.stringify(check,null,2)+'\n');
 console.log(JSON.stringify(check));
}finally{await browser?.close()}

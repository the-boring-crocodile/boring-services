import fs from "node:fs";
import http from "node:http";
import assert from "node:assert/strict";
import path from "node:path";
import {createRequire} from "node:module";
const require=createRequire(import.meta.url);
const {firefox}=require(process.env.PLAYWRIGHT_MODULE);
const fixture=JSON.parse(fs.readFileSync(process.argv[2],"utf8"));
let browser, webmail;let phase="startup";
try{
 browser=await firefox.launch({headless:true});
 const context=await browser.newContext({acceptDownloads:true});
 const page=await context.newPage();
 const violations=[];
 await page.addInitScript(()=>{window.cspViolations=[];document.addEventListener("securitypolicyviolation",e=>window.cspViolations.push(e.violatedDirective));});
 page.on("console",m=>{if(m.type()==="error")violations.push(m.text().includes("Content-Security-Policy")?"csp":"other");});
 phase="download-page";await page.goto(fixture.download.open_url);
 if(page.url().includes("#"))throw Error("fragment not cleared");
 if(await page.locator("#upload,#file").count())throw Error("upload controls on download page");
 phase="two-first-tabs";
 const tab=await context.newPage();
 await tab.goto(fixture.second_download.url);
 await tab.locator("#token").fill(fixture.second_download.token);
 // Hold the first tab before its cookie arrives, then click in the second tab.
 let started, release;
 const firstSetup=new Promise(resolve=>{started=resolve;});
 const gate=new Promise(resolve=>{release=resolve;});
 await page.route("**/api/browser",async route=>{
  started();
  await gate;
  await route.continue();
 },{times:1});
 const button=p=>p.getByRole("button",{name:"Download",exact:true});
 const promise=page.waitForEvent("download"), secondDownload=tab.waitForEvent("download");
 await button(page).click();
 await firstSetup;
 try{
  await button(tab).click();
  await tab.waitForFunction(async()=>(await navigator.locks.query()).pending.length>0);
 }finally{release();}
 phase="download-save";const download=await promise;
 const secondFile=path.join(fixture.directory,"second-result.bin");
 const expected=fs.readFileSync(path.join(fixture.directory,"browser-source.bin"));
 await (await secondDownload).saveAs(secondFile);
 assert.deepEqual(fs.readFileSync(secondFile),expected);
 await tab.reload();
 const secondRetry=tab.waitForEvent("download");
 await button(tab).click();
 await (await secondRetry).saveAs(secondFile);
 assert.deepEqual(fs.readFileSync(secondFile),expected);
 await tab.close();
 await download.saveAs(path.join(fixture.directory,"browser-result.bin"));
 if((await download.failure())!==null)throw Error("download failed");
 const firstBytes=fs.readFileSync(path.join(fixture.directory,"browser-result.bin"));
 async function retry(name) {
  phase=name;
  const pending=page.waitForEvent("download");
  await page.getByRole("button",{name:"Download",exact:true}).click();
  const received=await pending;
  const target=path.join(fixture.directory,name+".bin");
  await received.saveAs(target);
  assert.deepEqual(fs.readFileSync(target), firstBytes);
 }
 await retry("immediate-retry");
 await page.reload();
 await retry("refresh-retry");
 const href=fixture.download.open_url.replaceAll("&","&amp;").replaceAll('"',"&quot;");
 webmail=http.createServer((req,res)=>{
  res.writeHead(200,{"Content-Type":"text/html"});
  res.end('<a href="'+href+'">Open attachment</a>');
 });
 await new Promise(resolve=>webmail.listen(0,"127.0.0.1",resolve));
 const mailHost=new URL(fixture.download.open_url).hostname==="localhost"?"127.0.0.1":"localhost";
 await page.goto("http://"+mailHost+":"+webmail.address().port+"/");
 await page.getByRole("link",{name:"Open attachment"}).click();
 await retry("webmail-retry");
 phase="foreign-browser";const other=await browser.newContext();
 const second=await other.newPage();
 await second.goto(fixture.download.open_url);
 await second.getByRole("button",{name:"Download",exact:true}).click();
 await second.waitForFunction(()=>document.querySelector("#status").textContent.includes("already claimed"));
 await other.close();
 phase="upload";await page.goto(fixture.upload.open_url.replace("#this-is-unsafe-dont-do-this-auth=","#token="));
 if(await page.locator("#download").count())throw Error("download control on upload page");
 if(page.url().includes("#"))throw Error("upload fragment not cleared");
 await page.locator("#file").setInputFiles(path.join(fixture.directory,"browser-source.bin"));
 await page.getByRole("button",{name:"Upload",exact:true}).click();
 await page.waitForFunction(()=>document.querySelector("#status").textContent.startsWith("Uploaded."));
 if(!(await page.getByRole("button",{name:"Uploaded",exact:true}).isDisabled()))throw Error("completed upload still enabled");
 await page.reload();
 if(!(await page.getByRole("button",{name:"Uploaded",exact:true}).isDisabled()))throw Error("completed upload lost after reload");
 phase="console";if(violations.length){console.error(JSON.stringify({consoleCategories:violations,cspDirectives:await page.evaluate(()=>window.cspViolations)}));throw Error("browser console/CSP error");}
 await context.close();
 console.log("PASS: Firefox fragment cleanup, explicit claim/download/retry, foreign browser refusal, file upload and CSP");
}catch(e){
 console.error("FAIL: Firefox rehearsal phase="+phase+" ("+e.constructor.name+"); private details suppressed");
 process.exitCode=1;
}finally{if(browser)await browser.close();if(webmail)webmail.close();}

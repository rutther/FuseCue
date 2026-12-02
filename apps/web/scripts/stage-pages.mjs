import {readFile,writeFile,readdir,lstat,mkdir,unlink} from 'node:fs/promises';
import {dirname,relative,resolve,sep} from 'node:path';
import {fileURLToPath} from 'node:url';

const source=fileURLToPath(new URL('../dist/',import.meta.url));
const target=fileURLToPath(new URL('../../website/',import.meta.url));
const manifest=resolve(target,'snapshot-routes.json');
let previous=[];
try{previous=JSON.parse(await readFile(manifest,'utf8'));}catch(error){if(error.code!=='ENOENT')throw error;}
async function collect(dir){
  const found=[];
  for(const entry of await readdir(dir,{withFileTypes:true})){
    const child=resolve(dir,entry.name);
    if(entry.isDirectory())found.push(...await collect(child));
    else if(entry.isFile())found.push(relative(source,child).split(sep).join('/'));
    else throw Error('Unexpected node in release build');
  }
  return found.sort();
}
const files=await collect(source);
if(!files.length)throw Error('Empty release build');
for(const file of new Set([...files,...previous])){
  if(!/^[a-z]{2}(?:\/[a-zA-Z0-9_-]+)*\/index\.html$/.test(file))throw Error('Unexpected release path: '+file);
  const stat=await lstat(resolve(target,file)).catch(e=>{if(e.code!=='ENOENT')throw e;});
  if(stat&&(!stat.isFile()||!previous.includes(file)))throw Error('Unmanaged destination: '+file);
}
for(const file of files){
  const out=resolve(target,file);
  await mkdir(dirname(out),{recursive:true});
  await writeFile(out,await readFile(resolve(source,file)));
}
for(const file of previous)if(!files.includes(file))await unlink(resolve(target,file));
await writeFile(manifest,JSON.stringify(files,null,2)+'\n');

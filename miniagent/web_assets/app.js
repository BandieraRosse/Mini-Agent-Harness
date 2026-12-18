"use strict";
const $ = q => document.querySelector(q);
const el = (tag, text, cls) => {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
};
const token = location.hash.slice(1) || sessionStorage.getItem("miniagent");
if (location.hash) {
  sessionStorage.setItem("miniagent", token);
  history.replaceState(null, "", "/");
}
let state = {}, files = [], sending = false, polling = false, prior;
const input = $("textarea"), feed = $("#feed");
function error(message) {
  $("#error").textContent = message;
  $("#error").hidden = !message;
}
async function api(path, body={}) {
  const result = await fetch("/"+path, {method:"POST",headers:{
    "Authorization":"Bearer "+token, "Content-Type":"application/json"
  },body:JSON.stringify({...body,session:state.session})});
  if (result.status === 403) throw Error("请重新打开终端中带访问令牌的完整链接。");
  const data = await result.json();
  if (!result.ok) throw Error(data.error || "操作失败，请检查附件大小和服务状态。");
  return data;
}
function button(label, action) {
  const b=el("button",label);
  b.type="button";
  b.onclick=action;
  return b;
}
function preview(file) {
  const kind=file.type.split("/")[0];
  if(!["image","audio","video"].includes(kind))return;
  const media=el(kind==="image"?"img":kind);
  media.controls=true;
  media.src=URL.createObjectURL(file);
  $("#preview div").replaceChildren(media);
  $("#preview").onclose=()=>{
    media.remove();
    URL.revokeObjectURL(media.src);
  };
  $("#preview").showModal();
}
async function view(index,file) {
  try {
    const {type,data}=await api("media",{index,file});
    preview(new Blob([Uint8Array.from(atob(data),c=>c.charCodeAt(0))],{type}));
  } catch(e){error(e.message)}
}
function queue() {
  $("#queue").replaceChildren();
  files.forEach((f,i)=>{
    $("#queue").append(button(f.name,()=>preview(f)),button("×",()=>{
      files.splice(i,1); queue();
    }));
  });
}
function add(batch) {
  const all=[...files,...batch];
  if(all.length>4 || all.some(f=>f.size>4194304 || !/^(image|audio|video)\//.test(f.type)))
    return error("选择最多 4 个媒体附件，每个不超过 4 MiB。");
  files=all;
  queue();
  error("");
}
function encode(file) {
  return new Promise((resolve,reject)=>{
    const reader=new FileReader();
    reader.onload=()=>resolve(reader.result.split(",")[1]);
    reader.onerror=()=>reject(reader.error);
    reader.readAsDataURL(file);
  });
}
function historyList(s) {
  $("#count").textContent=s.sessions.length;
  const nav=$("nav");
  nav.replaceChildren();
  for(const row of s.sessions) {
    const title=row.title || row.id;
    const b=button(title,()=>run("/resume "+row.id));
    b.title=title;
    b.append(el("small",new Date(row.updated_at).toLocaleString("zh-CN",{hour12:false})));
    b.disabled=s.busy || row.id===s.session;
    if(row.id===s.session)b.className="selected";
    nav.append(b);
  }
}
function diff(target,text) {
  target.replaceChildren();
  for(const line of text.split("\n")){
    const sign=line.trimStart()[0];
    const cls=({"+":"add","-":"remove","@":"hunk"})[sign];
    target.append(el("span",line+"\n",cls));
  }
}
function record(row,prev) {
  const node=el("article",null,row.kind);
  if(row.kind==="compact") {
    const section=el("details"), lines=row.text.split("\n");
    section.open=!!prev?.querySelector("details")?.open;
    section.append(el("summary",lines.shift()),el("pre",lines.join("\n")));
    for(const {key,title,body} of row.panels) {
      const panel=el("details",null,"compact-"+key);
      panel.open=prev?.querySelector("details.compact-"+key)?.open ?? (key==="choices");
      panel.append(el("summary",title),el("pre",body));
      section.append(panel);
    }
    node.append(section);
  } else if(["tool","summary"].includes(row.kind)) {
    const d=el("details");
    d.open=prev?.querySelector("details")?.open ?? !!row.expanded;
    const lines=row.text.split("\n");
    const body=el("pre");
    d.append(el("summary",lines.shift()||row.name),body);
    diff(body,lines.join("\n").trim());
    node.append(d);
  } else if(row.fragments) {
    const fragments=row.fragments.slice();
    while(fragments.length && !fragments.at(-1)[1].trim())fragments.pop();
    for(const [style,text] of fragments) {
      const cls=({"class:md.code":"literal","class:heading":"strong","class:md.link":"link"})[style];
      node.append(el("span",text,cls));
    }
  } else {
    node.textContent=row.kind==="user"?row.text.replace(/^› /,""):row.text;
  }
  if(row.kind==="user"){
    const index=Number(row.text.match(/\[附件 #(\d+) · \d+ 个\]$/)?.[1]);
    if(state.media[index]){
      const group=el("div",null,"attachments");
      for(let j=0;j<state.media[index];j++){
        const b=button("预览附件 "+(j+1),()=>view(index,j));
        b.disabled=state.busy;
        group.append(b);
      }
      node.append(group);
    }
  }
  return node;
}
function render(s) {
  const end=feed.scrollHeight-feed.scrollTop-feed.clientHeight<90 || state.session!==s.session;
  const prev=state;
  if(prev.session && prev.session!==s.session){files=[];queue();}
  state=s;
  $("#folder").textContent=s.workspace.split(/[\\/]/).pop() || s.workspace;
  $("#path").textContent=s.workspace;
  const first=s.events.find(r=>r.kind==="user");
  $("#title").textContent=first?.text.split("\n")[0].replace(/^› /,"") || "新会话";
  $("#status").textContent=s.approval?"等待审批":s.busy?(s.thinking?"思考中":"执行中"):s.resume?"可继续":s.connected?"就绪":"未配置密钥";
  $("#permission").textContent=({ask:"逐次审批",trust:"信任执行","read-only":"只读"})[s.permission]+" · "+(s.search||"联网关闭");
  $("#saving").textContent=s.save?"保存开启":"仅内存";
  $("#model").textContent=s.provider+" / "+s.model+" · "+s.effort;
  const [used,total]=s.context;
  $("#budget").textContent="上下文 ≈ "+used.toLocaleString()+" / "+total.toLocaleString();
  $("#details pre").textContent=[s.workspace,s.session,s.status,s.stats].join("\n\n");
  $("progress").max=total;
  $("progress").value=used;
  $("#approval").hidden=!s.approval;
  if(s.approval)diff($("#approval pre"),s.approval.details);
  $("#resume").hidden=!s.resume || s.busy;
  $("#send").textContent=s.busy?"■":"↑";
  $("#send").setAttribute("aria-label",s.busy?"中断":"发送");
  $("#send").disabled=s.busy && !s.cancellable;
  document.querySelectorAll("[data-task],#commands,#add").forEach(b=>b.disabled=s.busy);
  $("#welcome").hidden=s.events.some(e=>e.kind!=="notice");
  if(prev.busy!==s.busy || !s.busy)historyList(s);
  const list=$("#records");
  s.events.forEach((r,i)=>{
    const old=list.children[i];
    if(old && prev.events?.[i]?.text===r.text && r.kind!=="user" && prev.events[i].kind===r.kind
      && (r.kind!=="compact" || prev.events[i].panels===r.panels)
      && !!prev.events[i].fragments===!!r.fragments)return;
    const node=record(r,old);
    if(old)old.replaceWith(node);else list.append(node);
  });
  while(list.children.length>s.events.length)list.lastChild.remove();
  if(end)feed.scrollTop=feed.scrollHeight;
}
async function poll() {
  if(polling)return;
  polling=true;
  try{
    const s=await api("state",{revision:state.revision,base:state.appendFrom});
    if(s.appendFrom!==undefined){
      if(state.revision===s.appendFrom)prior=state.events;
      if(!prior){state.revision=null;return}
      render({...state,...s,events:prior.concat(s.events)});
    } else if(s.session) {
      prior=null;
      render(s);
    }
  }catch(e){error(e.message)}
  finally{polling=false}
}
async function run(text) {
  if(sending || state.busy || !text.trim())return;
  document.body.classList.remove("open");
  $("#details").close();
  $("#actions").hidden=true;
  sending=true;
  error("");
  const task=!text.trim().startsWith("/");
  const selected=files;
  try {
    await api("run",{text,files:task?await Promise.all(selected.map(encode)):[]});
    if(input.value===text){input.value="";input.style.height=""}
    if(task || text==="/new" || text.startsWith("/resume ")){
      files=[]; queue();
    }
    await poll();
    input.focus();
  }catch(e){error(e.message)}
  finally{sending=false}
}
async function control(route,body) {
  try {await api(route,body);await poll()}catch(e){error(e.message)}
}
$("form").onsubmit=e=>{
  e.preventDefault();
  if(state.busy)control("stop");else run(input.value);
};
input.onkeydown=e=>{
  if(e.key==="Enter"&&!e.shiftKey&&!e.isComposing){
    e.preventDefault();run(input.value);
  }
  if(e.key==="Escape")$("#actions").hidden=true;
};
input.oninput=()=>{
  $("#actions").hidden=input.value!=="/";
  input.style.height="auto";
  input.style.height=Math.max(input.scrollHeight,56)+"px";
};
$("#add").onclick=()=>$("input").click();
$("input").onchange=e=>{add(e.target.files);e.target.value=""};
document.ondragover=e=>e.preventDefault();
document.ondrop=e=>{e.preventDefault();add(e.dataTransfer.files)};
input.onpaste=e=>{if(e.clipboardData.files.length){e.preventDefault();add(e.clipboardData.files)}};
$("#allow").onclick=()=>control("approve",{id:state.approval.id,allow:true});
$("#deny").onclick=()=>control("approve",{id:state.approval.id,allow:false});
$("#commands").onclick=()=>$("#actions").hidden=!$("#actions").hidden;
for(const cmd of ["/status","/logs","/stats","/stats turns","/jobs","/compact","/skills","/save","/sessions","/continue"]){
  $("#actions").append(button(cmd,()=>{if(input.value==="/")input.value="";run(cmd)}));
}
document.querySelectorAll("[data-task]").forEach(b=>b.onclick=()=>run(b.dataset.task));
$("#budget").onclick=$("#info").onclick=()=>$("#details").showModal();
document.querySelectorAll(".x").forEach(b=>b.onclick=()=>b.closest("dialog").close());
$("#menu").onclick=$("#close").onclick=()=>document.body.classList.toggle("open");
(async function watch(){
  await poll();
  setTimeout(watch,state.busy?240:1200);
})();

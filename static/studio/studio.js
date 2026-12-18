"use strict";
const $ = id => document.getElementById(id);
const limits = document.body.dataset;
const api = "/api/brand-media/jobs";
const form = $("zip").form;
let items = [], selected, original, running = false, previewURL, sharing, generation = 0;
const mib = bytes => bytes < 104858 ? Math.ceil(bytes / 1024) + " KiB" : (bytes / 1048576).toFixed(1) + " MiB";

const list = $("list");
function updateScrollHint() {
  const remaining = list.scrollHeight - list.clientHeight - Math.max(0, list.scrollTop);
  $("more-files").hidden = !list.clientHeight || remaining <= 1;
}
const listObserver = new ResizeObserver(updateScrollHint);
listObserver.observe(list);
listObserver.observe($("rows"));
list.addEventListener("scroll", updateScrollHint, {passive:true});

function refresh() {
  const ready = items.filter(i => i.state === "ready");
  $("count").textContent = items.length ? ready.length + " of " + items.length + " ready" : "No files selected";
  const pending = items.filter(i => i.state === "queued");
  const bytes = pending.reduce((total, i) => total + i.file.size, 0);
  $("estimate").textContent = pending.length ? mib(bytes) + " queued · About " +
    Math.max(1, Math.ceil(bytes * 8 / 10000000)) + " s to upload at 10 Mbps, plus processing." : "";
  $("clear").disabled = !items.length;
  $("run").disabled = running || !items.some(i => i.state === "queued");
  $("run").textContent = running ? "Branding…" : "Brand files";
  $("intensity").disabled = $("scale").disabled = running;
  form.hidden = ready.length < 2;
  $("run").hidden = !running && ready.length > 0 && !pending.length;
  $("file-panel").hidden = !items.length || (items.length === 1 && ready.length === 1);
  form.querySelectorAll("input").forEach(el => el.remove());
  for (const item of ready) {
    const input = document.createElement("input");
    Object.assign(input, {type:"hidden", name:"key", value:item.key});
    form.append(input);
  }
  for (const i of items) {
    i.row.dataset.state = i.state;
    i.status.textContent = [i.file.name.split(".").pop().toUpperCase(), mib(i.file.size), i.error || i.state,
      i.result?.size?.join(" × ")].filter(Boolean).join(" · ");
    i.download.hidden = i.state !== "ready";
    i.download.elements.key.value = i.state === "ready" ? i.key : "";
    i.retry.hidden = i.state !== "failed";
    i.retry.disabled = running;
  }
  requestAnimationFrame(updateScrollHint);
}

async function request(path, options) {
  const res = await fetch(api + path, {cache:"no-store", ...options});
  if (!res.ok) {
    const info = await res.json().catch(() => ({}));
    throw new Error(info.error || (res.status === 404 ? "Export expired. Brand again." : "Request failed. Retry shortly."));
  }
  return path === "/file" ? res.blob() : res.json();
}

async function preview(item, before = false) {
  const version = ++generation;
  selected = item;
  original = before || item?.state !== "ready";
  $("compare").disabled = true;
  $("compare").textContent = original ? "Show branded" : "Show original";
  $("title").textContent = item?.file.name || "Preview";
  $("caption").textContent = "";
  $("actions").hidden = true;
  sharing = null;
  URL.revokeObjectURL(previewURL);
  $("frame").textContent = item ? "Loading…" : "Select a file to preview";
  if (!item) return;
  try {
    const blob = original ? item.file : await request("/file", {headers:{"X-Job":item.key}});
    if (version !== generation) return;
    const media = document.createElement(item.video ? "video" : "img");
    media.controls = media.playsInline = true;
    media.onerror = () => {
      if (version === generation) $("frame").textContent = "Preview unavailable in this browser.";
    };
    media.src = previewURL = URL.createObjectURL(blob);
    $("frame").replaceChildren(media);
    $("compare").disabled = item.state !== "ready";
    if (original) {
      $("caption").textContent = "Original · Branding stays inside the frame.";
      return;
    }
    const {size, name} = item.result;
    const format = name.endsWith(".jpg") ? "SDR JPEG · " : "";
    $("caption").textContent = "Branded · " + format + size.join(" × ") + " px · Original resolution";
    Object.assign($("actions").querySelector("a"), {href:previewURL, download:name});
    sharing = {files:[new File([blob], name, {type:blob.type})]};
    $("share").hidden = !navigator.canShare?.(sharing);
    $("actions").hidden = false;
  } catch (e) {
    if (version === generation) $("frame").textContent = e.message;
  }
}

function add(files) {
  $("notice").textContent = "";
  if (items.length + files.length > +limits.batch) {
    $("notice").textContent = "Choose up to " + limits.batch + " files per batch.";
    return;
  }
  for (const file of files) {
    const row = document.createElement("div");
    row.className = "row";
    row.innerHTML = '<button class="pick"><b></b><span></span></button><button>Retry</button>';
    const item = {file, row, status:row.querySelector("span"), retry:row.lastChild,
      video:/\.(mov|mp4)$/i.test(file.name), state:"queued"};
    row.querySelector("b").textContent = file.name;
    row.firstChild.onclick = () => {
      preview(item);
      if (innerWidth <= 760) $("preview").scrollIntoView();
    };
    item.retry.onclick = () => run([item]);
    const download = document.createElement("form");
    download.method = "post";
    download.action = api + "/file";
    download.innerHTML = '<input type="hidden" name="key"><button class="primary">Download</button>';
    download.querySelector("button").setAttribute("aria-label", "Download " + file.name);
    item.download = download;
    row.append(download);
    $("rows").append(row);
    items.push(item);
  }
  if (!selected && items.length) preview(items[0]);
  refresh();
}

function discard(i) {
  if (i.key) fetch(api, {method:"DELETE", headers:{"X-Job":i.key}}).catch(() => {});
}

async function processFile(i) {
  discard(i);
  i.key = i.result = null;
  i.error = "";
  i.state = "uploading";
  refresh();
  try {
    const {file, video} = i;
    if (!/\.(jpe?g|webp|png|mp4|mov)$/i.test(file.name)) throw new Error("Unsupported file type");
    if (!file.size || file.size > +(video ? limits.video : limits.image)) throw new Error("Empty or oversized file");
    const {key} = await request("", {method:"POST", headers:{"Content-Type":"application/json"},
      body:JSON.stringify({name:file.name, bytes:file.size, video,
        scale:$("scale").selectedIndex, intensity:$("intensity").selectedIndex})});
    i.key = key;
    if (!items.includes(i)) { discard(i); return; }
    const headers = {"X-Job":key};
    for (let pos = 0; pos < file.size; pos += +limits.chunk) {
      if (!items.includes(i)) return;
      await request("", {method:"PUT", headers:{...headers,"X-Offset":String(pos)},
        body:file.slice(pos, pos + +limits.chunk)});
    }
    while (items.includes(i)) {
      i.result = await request("", {headers});
      i.state = i.result.state;
      if (i.state === "failed") throw new Error(i.result.error);
      if (i.state === "ready") {
        if (selected === i || selected?.state === "failed") preview(i);
        break;
      }
      refresh();
      await new Promise(resolve => setTimeout(resolve, 800));
    }
  } catch (e) {
    i.state = "failed";
    i.error = e.message;
    if (selected === i) {
      const ready = items.find(item => item.state === "ready");
      if (ready) preview(ready);
    }
  }
  refresh();
}

async function run(batch) {
  if (running) return;
  running = true;
  refresh();
  const waiting = [...batch];
  let videos = 0;
  // Each slot owns one file through upload, processing and download readiness.
  // Skip waiting videos when the per-IP limit is full so photos can still run.
  async function nextFile() {
    while (waiting.length) {
      const index = waiting.findIndex(item => !item.video || videos < +limits.videos);
      if (index < 0) return;
      const [item] = waiting.splice(index, 1);
      if (!items.includes(item)) continue;
      if (item.video) videos++;
      try {
        await processFile(item);
      } finally {
        if (item.video) videos--;
      }
    }
  }
  try {
    await Promise.all(Array.from({length: Math.min(batch.length, +limits.workers)}, nextFile));
  } finally {
    running = false;
    refresh();
  }
}

$("files").onchange = e => { add(e.target.files); e.target.value = ""; };
$("drop").ondragover = e => {e.preventDefault(); $("drop").classList.add("over");};
$("drop").ondragleave = () => $("drop").classList.remove("over");
$("drop").ondrop = e => {e.preventDefault(); $("drop").ondragleave(); add(e.dataTransfer.files);};
$("compare").onclick = () => preview(selected, !original);
$("run").onclick = () => run(items.filter(i => i.state === "queued"));
$("clear").onclick = () => {
  items.forEach(discard);
  items = [];
  $("rows").replaceChildren();
  $("notice").textContent = "";
  preview(null);
  refresh();
};
$("share").onclick = async () => {
  try { await navigator.share(sharing); }
  catch (e) { if (e.name !== "AbortError") $("caption").textContent = "Download first, then share from Files."; }
};
for (const control of [$("scale"), $("intensity")]) {
  control.onchange = () => {
    for (const i of items) if (i.state === "ready") { discard(i); i.key = null; i.state = "queued"; }
    preview(selected);
    refresh();
  };
}

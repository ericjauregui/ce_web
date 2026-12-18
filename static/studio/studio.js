"use strict";
const $ = id => document.getElementById(id);
const limits = document.body.dataset;
const api = "/api/brand-media/jobs";
const form = $("zip").form;
let items = [], selected, original, running = false, previewURL, sharing, generation = 0;
const mib = bytes => bytes < 104858 ? Math.ceil(bytes / 1024) + " KiB" : (bytes / 1048576).toFixed(1) + " MiB";

const list = $("list");
function nudge(button) {
  button.classList.remove("nudge");
  void button.offsetWidth; // Restart even on two quick selections.
  button.classList.add("nudge");
}

function meter(button) {
  button.setAttribute("aria-busy", "true");
  function update(percent) {
    button.dataset.progress = percent + "%";
    button.style.setProperty("--fill", String(percent / 100));
  }
  function reset() {
    button.removeAttribute("aria-busy");
    delete button.dataset.progress;
    button.style.removeProperty("--fill");
  }
  update(0);
  return {
    update, reset,
    finish() {
      update(100);
      setTimeout(reset, 1200);
    }
  };
}

// The preview already owns a complete blob. Preserve the native click and
// user gesture, especially on Safari, without downloading the export twice.
const appleMobile = /iPhone|iPad|iPod/.test(navigator.userAgent) ||
  (navigator.platform === "MacIntel" && navigator.maxTouchPoints > 1);
const mobile = appleMobile || /Android/.test(navigator.userAgent);
const save = $("actions").querySelector("a");
function saveOnPhone(item) {
  if (!mobile || !item?.shareable || item !== selected || !sharing) return false;
  // The OS owns the destination. Open the sheet during the tap when possible.
  if (navigator.userActivation?.isActive === false) {
    $("notice").textContent = "File ready. Tap Save again to open the save options.";
  } else {
    $("notice").textContent = "";
    shareItem(item);
  }
  return true;
}

function cachedSave(button) {
  const progress = meter(button);
  requestAnimationFrame(() => requestAnimationFrame(progress.finish));
}

save.onclick = event => {
  if (save.hasAttribute("aria-busy")) return event.preventDefault();
  if (saveOnPhone(selected)) event.preventDefault();
  cachedSave(save);
};

function downloadFile(event, item) {
  const source = event.currentTarget;
  const button = source.querySelector("button");
  if (button.hasAttribute("aria-busy")) return event.preventDefault();
  if (item && saveOnPhone(item)) {
    event.preventDefault();
    cachedSave(button);
    return;
  }
  const key = item?.key;
  const bytes = item ? item.result.bytes : items.reduce((sum, i) =>
    sum + (i.state === "ready" ? i.result.bytes : 0), 0);
  // Leave oversized archives streaming directly to the browser's disk writer.
  if (bytes > +limits.video) {
    $("notice").textContent = "Check your browser’s Downloads for large file progress.";
    return;
  }
  event.preventDefault();
  const name = item ? item.result.name : "California-Earrings.zip";
  const progress = meter(button);
  $("notice").textContent = "";
  const xhr = new XMLHttpRequest();
  xhr.open("POST", source.action);
  xhr.responseType = "blob";
  xhr.onprogress = e => {
    const total = (e.lengthComputable && e.total) || bytes;
    progress.update(Math.min(99, Math.floor(e.loaded * 100 / total)));
  };
  function failed() {
    progress.reset();
    $("notice").textContent = xhr.status === 404 ? "Export expired. Brand again." : "Download failed. Try again.";
  }
  xhr.onerror = xhr.onabort = failed;
  xhr.onload = () => {
    if (xhr.status !== 200 || !xhr.response?.size) return failed();
    if (mobile && item?.shareable) {
      if (!items.includes(item) || item.key !== key) return progress.reset();
      // Keep just the selected export in memory for any required second tap.
      preview(item, false, xhr.response);
      if (saveOnPhone(item)) return progress.finish();
    }
    const link = document.createElement("a");
    link.download = name;
    link.href = URL.createObjectURL(xhr.response);
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(link.href), 60000);
    progress.finish();
  };
  xhr.send(new URLSearchParams(new FormData(source)));
}
form.onsubmit = event => downloadFile(event);

async function shareItem(item) {
  if (selected !== item || !sharing) {
    item.share.disabled = true;
    item.share.textContent = "Loading…";
    await preview(item);
    item.share.disabled = false;
    item.share.textContent = "Share";
    if (selected !== item) return;
    if (!sharing || !item.shareable) {
      $("notice").textContent = "Can't share this file. Try Download.";
      return;
    }
    // A large video can outlast Safari's transient user activation.
    if (navigator.userActivation?.isActive === false) {
      item.share.textContent = "Tap Share";
      nudge(item.share);
      return;
    }
  }
  item.share.textContent = "Share";
  try { await navigator.share(sharing); }
  catch (e) {
    if (e.name !== "AbortError") {
      $("notice").textContent = mobile ? "Tap Share again or use Download file instead." : "Download first, then share from Files.";
    }
  }
}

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
    const action = mobile && i.shareable ? "Save" : "Download";
    const button = i.download.querySelector("button");
    button.textContent = action;
    button.setAttribute("aria-label", action + " " + i.file.name);
    i.share.hidden = i.state !== "ready" || !i.shareable;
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

async function preview(item, before = false, prepared = null) {
  const version = ++generation;
  if (selected?.share && !selected.share.disabled) selected.share.textContent = "Share";
  selected = item;
  original = before || item?.state !== "ready";
  $("compare").disabled = true;
  $("compare").textContent = original ? "Show branded" : "Show original";
  $("title").textContent = item?.file.name || "Preview";
  $("caption").textContent = "";
  $("save-help").hidden = $("actions").hidden = true;
  sharing = null;
  URL.revokeObjectURL(previewURL);
  $("frame").textContent = item ? "Loading…" : "Select a file to preview";
  if (!item) return;
  try {
    const blob = original ? item.file : prepared ?? await request("/file", {headers:{"X-Job":item.key}});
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
    Object.assign(save, {href:previewURL, download:name});
    sharing = {files:[new File([blob], name, {type:blob.type})]};
    item.shareable = !!navigator.share && !!navigator.canShare?.(sharing);
    item.share.hidden = $("share").hidden = !item.shareable;
    const phoneSave = mobile && item.shareable;
    save.textContent = phoneSave ? (appleMobile ? "Save to Photos" : "Save") : "Download";
    $("save-help").hidden = !phoneSave;
    if (phoneSave) {
      $("save-guide").textContent = appleMobile
        ? "Choose Save " + (item.video ? "Video" : "Image") + " in the share sheet."
        : "Choose Photos or Gallery if available.";
      Object.assign($("direct-file"), {href:previewURL, download:name});
    }
    if (item.shareable) nudge($("share"));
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
    item.download = download;
    download.onsubmit = event => downloadFile(event, item);
    item.share = document.createElement("button");
    item.share.className = "row-share";
    item.share.textContent = "Share";
    item.share.setAttribute("aria-label", "Share " + file.name);
    item.share.onclick = () => shareItem(item);
    row.append(download, item.share);
    $("rows").append(row);
    items.push(item);
  }
  if (!selected && items.length) preview(items[0]);
  refresh();
  if (files.length && !$("run").disabled) nudge($("run"));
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
        if (!items.includes(i)) return;
        const type = i.video ? "video/mp4" : "image/" + i.result.name.split(".").pop().replace("jpg", "jpeg");
        i.shareable = !!navigator.share && !!navigator.canShare?.({files:[new File([" "], i.result.name, {type})]});
        refresh();
        if (i.shareable && items.length > 1) nudge(i.share);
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
$("share").onclick = () => shareItem(selected);
for (const control of [$("scale"), $("intensity")]) {
  control.onchange = () => {
    for (const i of items) if (i.state === "ready") { discard(i); i.key = null; i.state = "queued"; }
    preview(selected);
    refresh();
  };
}

"use strict";
const $ = (id) => document.getElementById(id);
const form = $("options");
const DAY = 86400000;
let file = null;          // summary of the uploaded export
let days = [];            // [{date, km}] for every calendar day in it
let facts = null;         // latest estimate
let busy = false;         // a render is running
let timer = null, estimateTurn = 0, previewTurn = 0, shownPreview = "", previewUrl = "";

const toTime = (iso) => Date.parse(iso + "T00:00:00Z");
const toIso = (time) => new Date(time).toISOString().slice(0, 10);
const nice = (iso) => new Date(toTime(iso)).toLocaleDateString("en-GB",
  { day: "numeric", month: "short", year: "numeric", timeZone: "UTC" });
const plural = (n, word) => `${n.toLocaleString("en")} ${word}${n === 1 ? "" : "s"}`;

function duration(seconds) {
  const s = Math.round(seconds);
  if (s < 60) return plural(s, "second");
  if (s < 3600) {
    const m = Math.floor(s / 60);
    return s < 600 && s % 60 ? `${m} min ${s % 60} s` : `${Math.round(s / 60)} min`;
  }
  return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
}
// Render times are estimates, so they are rounded to what we can honestly claim.
function about(seconds) {
  if (seconds < 50) return `About ${Math.max(10, Math.round(seconds / 10) * 10)} seconds`;
  if (seconds < 90) return "About 1 minute";
  if (seconds < 3300) return `About ${Math.round(seconds / 60)} minutes`;
  return `About ${(seconds / 3600).toFixed(1).replace(".0", "")} hours`;
}

async function ask(path, body, headers = {}) {
  const post = body !== undefined;
  let reply;
  try {
    reply = await fetch(path, post ? { method: "POST", body, headers: { "X-Timeline": "1", ...headers } } : {});
  } catch {
    throw new Error("The app is not responding. Check that its window is still open.");
  }
  if (reply.status === 204) return null;
  if ((reply.headers.get("Content-Type") || "").startsWith("image/")) return reply.blob();
  const data = await reply.json();
  if (!reply.ok) throw new Error(data.error);
  return data;
}

/* ---- choosing a file ---- */

async function upload(chosen) {
  if (!chosen) return;
  show("start");
  $("choose").disabled = true;
  $("upload-note").textContent = `Reading ${chosen.name}`;
  try {
    open(await ask("/api/upload", chosen, { "X-Name": encodeURIComponent(chosen.name) }));
    $("upload-note").textContent = "";
  } catch (e) {
    $("upload-note").textContent = e.message;
  }
  $("choose").disabled = false;
  $("file").value = "";
}

function show(which) {
  $("start").hidden = which !== "start";
  $("studio").hidden = which !== "studio";
  $("file-line").hidden = which !== "studio";
}

function open(summary) {
  file = summary;
  days = [];
  for (let t = toTime(file.first); t <= toTime(file.last); t += DAY) {
    const date = toIso(t);
    days.push({ date, km: file.daily[date] });
  }
  $("file-name").textContent = file.name;
  $("day-count").textContent = `${plural(file.data_days, "day")} of data`;
  const empty = file.calendar_days - file.data_days;
  $("day-range").textContent = `${nice(file.first)} to ${nice(file.last)}, ${file.km.toLocaleString("en")} km` +
    (empty ? `, ${plural(empty, "day")} without data` : "");
  for (const id of ["start-date", "end-date"]) {
    $(id).min = file.first;
    $(id).max = file.last;
  }
  $("count").max = days.length;
  show("studio");
  setRange(file.first, file.last);
}

/* ---- choosing days ---- */

function setRange(start, end) {
  if (start > end) [start, end] = [end, start];
  const clamp = (d) => (d < file.first ? file.first : d > file.last ? file.last : d);
  $("start-date").value = clamp(start);
  $("end-date").value = clamp(end);
  $("count").value = (toTime($("end-date").value) - toTime($("start-date").value)) / DAY + 1;
  draw();
  changed();
}

function draw() {
  const canvas = $("bars"), box = canvas.getBoundingClientRect(), ratio = devicePixelRatio || 1;
  if (!box.width || !days.length) return;
  canvas.width = Math.round(box.width * ratio);
  canvas.height = Math.round(box.height * ratio);
  const g = canvas.getContext("2d");
  g.scale(ratio, ratio);
  const from = $("start-date").value, to = $("end-date").value;
  const step = box.width / days.length, top = Math.max(1, ...days.map((d) => d.km || 0));
  const base = box.height - 20, tall = base - 26;
  days.forEach((d, i) => {
    const inside = d.date >= from && d.date <= to;
    if (inside) {
      g.fillStyle = "#1b2a3d";
      g.fillRect(i * step, 0, step + 0.5, base);
    }
    if (d.km === undefined) return;
    // Square root, so ordinary days stay visible beside long trips.
    const h = Math.max(1.5, Math.sqrt(d.km / top) * tall);
    g.fillStyle = inside ? "#ff4a50" : "#5b636d";
    g.fillRect(i * step, base - h, Math.max(step - (step > 4 ? 1 : 0), 0.8), h);
  });
  g.fillStyle = "#a9b0b8";
  g.font = "12px 'Segoe UI', sans-serif";
  let free = 0;
  days.forEach((d, i) => {
    if (!d.date.endsWith("-01") && i) return;
    const x = i * step + 2;
    const text = new Date(toTime(d.date)).toLocaleDateString("en-GB",
      days.length > 60 ? { month: "short", timeZone: "UTC" } : { day: "numeric", month: "short", timeZone: "UTC" });
    const wide = g.measureText(text).width;
    if (x < free || x + wide > box.width) return;
    g.fillText(text, x, box.height - 5);
    free = x + wide + 10;
  });
}

function dayAt(event) {
  const box = $("bars").getBoundingClientRect();
  const i = Math.floor((event.clientX - box.left) / box.width * days.length);
  return days[Math.min(days.length - 1, Math.max(0, i))];
}

let dragFrom = null;
$("bars").addEventListener("pointerdown", (e) => {
  if (busy || e.button) return;
  dragFrom = dayAt(e).date;
  $("bars").setPointerCapture(e.pointerId);
  setRange(dragFrom, dragFrom);
});
$("bars").addEventListener("pointermove", (e) => {
  const day = dayAt(e), box = $("bars").getBoundingClientRect(), tip = $("hover");
  if (dragFrom) setRange(dragFrom, day.date);
  tip.textContent = `${nice(day.date)}: ${day.km === undefined ? "no movement" : `${Math.round(day.km)} km`}`;
  tip.style.left = `${Math.max(0, Math.min(box.width - tip.offsetWidth, e.clientX - box.left + 8))}px`;
});
for (const type of ["pointerup", "pointercancel"]) $("bars").addEventListener(type, () => { dragFrom = null; });
$("bars").addEventListener("pointerleave", () => { $("hover").textContent = ""; });
$("start-date").addEventListener("change", (e) => e.target.value && setRange(e.target.value,
  e.target.value > $("end-date").value ? e.target.value : $("end-date").value));
$("end-date").addEventListener("change", (e) => e.target.value && setRange(
  e.target.value < $("start-date").value ? e.target.value : $("start-date").value, e.target.value));
$("count").addEventListener("change", (e) => {
  const n = Math.min(days.length, Math.max(1, Math.round(Number(e.target.value) || 1)));
  // Keep the first day; near the end of the data, move it back so all n days fit.
  const start = Math.min(toTime($("start-date").value), toTime(file.last) - (n - 1) * DAY);
  setRange(toIso(start), toIso(start + (n - 1) * DAY));
});
document.querySelector(".quick").addEventListener("click", (e) => {
  const kind = e.target.dataset.quick;
  if (!kind) return;
  if (kind === "all") return setRange(file.first, file.last);
  if (kind === "longest") {
    const best = days.reduce((a, b) => ((b.km || 0) > (a.km || 0) ? b : a));
    return setRange(best.date, best.date);
  }
  setRange(toIso(toTime(file.last) - (kind - 1) * DAY), file.last);
});

/* ---- options, estimate and preview ---- */

function options() {
  const data = new FormData(form);
  const own = data.get("length-mode") === "set";
  return {
    start: $("start-date").value, end: $("end-date").value,
    view: data.get("view"), repeats: data.has("repeats"),
    length: own ? (Number($("minutes").value) || 0) * 60 + (Number($("seconds").value) || 0) : null,
    quality: data.get("quality"), shape: data.get("shape"), fps: Number(data.get("fps")),
    detail: data.get("detail"), theme: data.get("theme"), color: data.get("color"),
    trail: Number(data.get("trail")), names: data.has("names"), clock: data.has("clock"),
    credit: data.has("credit"),
  };
}

function changed() {
  if (!busy && !$("result").hidden) backToPreview();
  $("length-row").hidden = options().length === null;
  facts = null;
  estimateTurn++;
  $("render").disabled = true;
  $("e-time").textContent = "Working it out";
  clearTimeout(timer);
  timer = setTimeout(refresh, 350);
}

function refresh() {
  if (busy || !file) return;
  estimate();
  preview();
}

async function estimate() {
  const turn = ++estimateTurn;
  try {
    const result = await ask("/api/estimate", JSON.stringify(options()));
    if (turn !== estimateTurn || !result) return;
    facts = result;
    $("error").textContent = "";
    $("e-time").textContent = about(result.work_seconds);
    $("e-video").textContent = `${duration(result.video_seconds)}, about ${Math.max(1, Math.round(result.megabytes))} MB`;
    $("e-days").textContent = `${result.days} of ${file.data_days}, ${result.km.toLocaleString("en")} km`;
    $("auto-length").textContent = duration(result.comfortable_seconds);
    speedNote(result);
    $("power").hidden = !result.battery;
    $("render").disabled = busy;
  } catch (e) {
    if (turn !== estimateTurn) return;
    $("error").textContent = e.message;
    for (const id of ["e-time", "e-video", "e-days"]) $(id).textContent = "–";
    $("speed-note").textContent = "";
  }
}

function speedNote(result) {
  const note = $("speed-note"), times = result.map_speed / 360;
  note.className = "hint";
  if (!result.follows) {
    note.textContent = "The map stays still, so any length is readable.";
  } else if (times <= 1.6) {
    note.textContent = "Place names will be easy to read.";
  } else {
    note.classList.add("warn");
    note.textContent = `The map will move ${times < 10 ? times.toFixed(1) : Math.round(times)} times faster than is comfortable` +
      (times > 4 ? ", mostly a blur." : ", so names will be hard to read.") + " Use a longer video, fewer days or a wider view.";
  }
}

async function preview() {
  const o = options();
  // Only redraw when something visible changed.
  const { length, fps, quality, detail, ...seen } = o;
  const key = JSON.stringify(seen);
  if (key === shownPreview) return;
  const turn = ++previewTurn;
  $("frame").classList.add("waiting");
  $("preview-note").textContent = "Drawing a preview";
  try {
    const image = await ask("/api/preview", JSON.stringify({ ...o, length: null }));
    if (turn !== previewTurn || !image) return;
    if (previewUrl) URL.revokeObjectURL(previewUrl);
    previewUrl = URL.createObjectURL(image);
    $("preview").src = previewUrl;
    shownPreview = key;
    $("preview-note").textContent = "";
  } catch {
    if (turn !== previewTurn) return;
    $("preview-note").textContent = "No preview for these options";
  }
  $("frame").classList.remove("waiting");
}

form.addEventListener("input", changed);

/* ---- rendering ---- */

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  if (busy || !facts) return;
  $("render").disabled = true;
  try {
    follow((await ask("/api/render", JSON.stringify(options()))).job);
  } catch (error) {
    $("error").textContent = error.message;
    $("render").disabled = false;
  }
});

function lock(on) {
  busy = on;
  for (const el of [...form.querySelectorAll("fieldset"), ...$("days").querySelectorAll("input, button"),
    $("change-file")]) el.disabled = on;
  $("render").disabled = on || !facts;
  $("render").textContent = on ? "Making your video" : "Render my video";
}

function follow(job) {
  if (!job) return;
  const over = ["done", "error", "cancelled"].includes(job.stage);
  $("progress").hidden = over;
  $("result").hidden = true;
  if (!over) {
    if (!busy) {
      lock(true);
      $("video").hidden = true;
      $("preview").hidden = false;
    }
    const drawing = job.stage === "render" && job.total;
    const percent = drawing ? Math.round(job.done / job.total * 100) : 0;
    $("stage-text").textContent = drawing ? `Drawing your video, ${percent}%`
      : job.stage === "map" ? "Downloading the map" : "Preparing the route";
    if (drawing) $("bar").value = percent; else $("bar").removeAttribute("value");
    $("time-left").textContent = job.left == null ? "" : percent >= 90 ? "Nearly done" : `${about(job.left)} left`;
    $("stage-note").textContent = `${duration(job.elapsed)} so far`;
    document.title = drawing ? `${percent}% Timeline video` : "Timeline video";
    setTimeout(async () => {
      try { follow((await ask("/api/status")).job); } catch (e) {
        lock(false);
        $("progress").hidden = true;
        $("error").textContent = e.message;
      }
    }, 1000);
    return;
  }
  lock(false);
  document.title = job.stage === "done" ? "Video ready" : "Timeline video";
  if (job.stage === "done") {
    const link = `/video/${job.id}`;
    $("video").src = link;
    $("video").hidden = false;
    $("preview").hidden = true;
    $("preview-note").textContent = "";
    $("download").href = `${link}?download`;
    $("result-title").textContent = "Your video is ready.";
    $("result-note").textContent = `${job.megabytes} MB, made in ${duration(job.took)}. Saved as output\\${job.file}`;
    $("result").hidden = false;
    $("stage").scrollIntoView({ block: "nearest" });
  } else if (job.stage === "error") {
    $("error").textContent = job.note;
  }
  estimate();
}

function backToPreview() {
  $("video").pause();
  $("video").hidden = true;
  $("preview").hidden = false;
  $("result").hidden = true;
  document.title = "Timeline video";
}

$("cancel").addEventListener("click", async () => {
  $("stage-text").textContent = "Cancelling";
  try { await ask("/api/cancel", ""); } catch (e) { $("error").textContent = e.message; }
});
$("again").addEventListener("click", () => { backToPreview(); preview(); });

/* ---- start ---- */

$("choose").addEventListener("click", () => $("file").click());
$("change-file").addEventListener("click", () => $("file").click());
$("file").addEventListener("change", (e) => upload(e.target.files[0]));
addEventListener("dragover", (e) => { e.preventDefault(); $("drop").classList.add("over"); });
addEventListener("dragleave", (e) => { if (!e.relatedTarget) $("drop").classList.remove("over"); });
addEventListener("drop", (e) => {
  e.preventDefault();
  $("drop").classList.remove("over");
  if (!busy) upload(e.dataTransfer.files[0]);
});
new ResizeObserver(draw).observe($("bars"));

ask("/api/state").then(({ file: known, job }) => {
  if (!known) return show("start");
  open(known);
  if (job && job.stage !== "cancelled") follow(job);
}).catch((e) => { show("start"); $("upload-note").textContent = e.message; });

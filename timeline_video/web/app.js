"use strict";
const $ = (id) => document.getElementById(id);
const form = $("options");
const DAY = 86400000;
const DROP = $("drop-note").textContent;
let file = null;          // summary of the uploaded export
let days = [];            // [{date, km}] for every calendar day in it
let facts = null;         // latest estimate
let mode = "edit";        // edit, rendering or ready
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
  if (!chosen || busy || $("choose").disabled) return;
  // With a file already open, stay in the studio unless the new one is good.
  const note = file ? $("preview-note") : $("drop-note"), before = file ? "" : DROP;
  const problem = file ? $("error") : $("upload-error");
  $("choose").disabled = $("change-file").disabled = true;
  problem.textContent = "";
  note.textContent = `Reading ${chosen.name}`;
  try {
    const summary = await ask("/api/upload", chosen, { "X-Name": encodeURIComponent(chosen.name) });
    note.textContent = before;
    open(summary);
  } catch (e) {
    note.textContent = before;
    problem.textContent = file ? `${chosen.name} was not opened. ${e.message}` : e.message;
  }
  $("choose").disabled = false;
  $("change-file").disabled = busy;
  $("file").value = "";
}

function show(which) {
  $("start").hidden = which !== "start";
  $("studio").hidden = which !== "studio";
  $("file-line").hidden = which !== "studio";
}

function open(summary) {
  setMode("edit");
  shownPreview = "";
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
  const base = box.height - 24, tall = base - 12;
  const css = getComputedStyle(document.documentElement), tone = (name) => css.getPropertyValue(name).trim();
  const accent = tone("--accent"), other = tone("--bar"), marked = tone("--control");
  g.fillStyle = tone("--well");
  g.fillRect(0, 0, box.width, base);
  days.forEach((d, i) => {
    const inside = d.date >= from && d.date <= to;
    if (inside) {
      g.fillStyle = marked;
      g.fillRect(i * step, 0, step + 0.5, base);
    }
    if (d.km === undefined) return;
    // Square root, so ordinary days stay visible beside long trips.
    const h = Math.max(1.5, Math.sqrt(d.km / top) * tall);
    g.fillStyle = inside ? accent : other;
    g.fillRect(i * step, base - h, Math.max(step - (step > 4 ? 1 : 0), 0.8), h);
  });
  g.strokeStyle = tone("--line");
  g.strokeRect(0.5, 0.5, box.width - 1, base - 1);
  g.fillStyle = tone("--quiet");
  g.font = "500 12px 'Spline Sans Mono', Consolas, monospace";
  let free = 0;
  days.forEach((d, i) => {
    if (!d.date.endsWith("-01") && i) return;
    const x = i * step + 2;
    const text = new Date(toTime(d.date)).toLocaleDateString("en-GB",
      days.length > 60 ? { month: "short", timeZone: "UTC" } : { day: "numeric", month: "short", timeZone: "UTC" }).replace("Sept", "Sep");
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

let chosen = null;
function options() {
  if (busy) return chosen;  // locked fields are missing from the form data
  const data = new FormData(form);
  const own = data.get("length-mode") === "set";
  return chosen = {
    start: $("start-date").value, end: $("end-date").value,
    view: data.get("view"), repeats: data.has("repeats"),
    length: own ? (Number($("minutes").value) || 0) * 60 + (Number($("seconds").value) || 0) : null,
    quality: data.get("quality"), shape: data.get("shape"), fps: Number(data.get("fps")),
    detail: data.get("detail"), theme: data.get("theme"), color: data.get("color"),
    trail: Number(data.get("trail")), names: data.has("names"), clock: data.has("clock"),
    credit: data.has("credit"),
  };
}

function describe() {
  const o = options(), picked = (name) => form.elements[name].selectedOptions[0].text;
  $("color-text").textContent = o.color.toUpperCase();
  $("trail-text").textContent = `${o.trail.toFixed(1)} sec`;
  $("length-row").hidden = o.length === null;
  const long = facts ? duration(facts.video_seconds) : "";
  $("length-sum").textContent = o.length === null ? `Comfortable${long && ` (${long})`}` : duration(o.length);
  $("look-sum").textContent = `${o.theme === "dark" ? "Dark" : "Light"} map · Trail ${o.color.toUpperCase()} · ${o.trail.toFixed(1)} sec fade`;
  $("quality-sum").textContent = ["quality", "shape", "fps", "detail"].map(picked).join(" · ");
}

// Put the options of a render back after the page was reloaded.
function restore(o) {
  $("start-date").value = o.start;
  $("end-date").value = o.end;
  $("count").value = (toTime(o.end) - toTime(o.start)) / DAY + 1;
  for (const name of ["view", "quality", "shape", "fps", "detail", "theme", "color", "trail"]) form.elements[name].value = o[name];
  for (const name of ["repeats", "names", "clock", "credit"]) form.elements[name].checked = o[name];
  form.elements["length-mode"].value = o.length === null ? "auto" : "set";
  if (o.length !== null) {
    $("minutes").value = Math.floor(o.length / 60);
    $("seconds").value = Math.round(o.length % 60);
  }
  draw();
}

function changed() {
  if (busy) return;
  if (mode === "ready") backToPreview();
  facts = null;
  describe();
  estimateTurn++;
  $("render").disabled = true;
  $("e-time").textContent = "Working it out";
  clearTimeout(timer);
  timer = setTimeout(refresh, 350);
}

function refresh() {
  if (!file) return;
  if (mode === "edit") estimate();
  preview();
}

async function estimate() {
  const turn = ++estimateTurn;
  try {
    const result = await ask("/api/estimate", JSON.stringify(options()));
    if (turn !== estimateTurn || !result || mode !== "edit") return;
    $("error").textContent = "";
    showFacts(result);
    $("render").disabled = false;
  } catch (e) {
    if (turn !== estimateTurn) return;
    $("error").textContent = e.message;
    for (const id of ["e-time", "e-video", "e-days"]) $(id).textContent = "–";
    $("auto-length").textContent = $("speed-note").textContent = "";
  }
}

function showFacts(result) {
  facts = result;
  $("e-time").textContent = about(result.work_seconds);
  $("e-video").textContent = `${duration(result.video_seconds)}, about ${Math.max(1, Math.round(result.megabytes))} MB`;
  $("e-days").textContent = `${result.days} of ${file.data_days}, ${result.km.toLocaleString("en")} km`;
  $("auto-length").textContent = `Suggested: ${duration(result.comfortable_seconds)}`;
  speedNote(result);
  $("power").hidden = !result.battery;
  describe();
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
    note.textContent = `The map will move ${times < 10 ? times.toFixed(1).replace(".0", "") : Math.round(times)} times faster than is comfortable` +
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

form.addEventListener("input", (e) => {
  // The day fields act once they are complete, and the player is not an option.
  if (!e.target.closest("#days, #stage")) changed();
});

/* ---- rendering ---- */

form.addEventListener("submit", (e) => e.preventDefault());
$("render").addEventListener("click", async () => {
  if (busy || !facts) return;
  $("render").disabled = true;
  try {
    follow((await ask("/api/render", JSON.stringify(options()))).job);
  } catch (error) {
    $("error").textContent = error.message;
    $("render").disabled = false;
  }
});

function setMode(next) {
  mode = form.dataset.mode = next;
  busy = next === "rendering";
  for (const el of [...form.querySelectorAll("fieldset"), $("change-file")]) el.disabled = busy;
  const ready = next === "ready";
  $("progress").hidden = !busy;
  $("result").hidden = $("player").hidden = $("video").hidden = !ready;
  $("preview").hidden = ready;
  if (!ready) $("video").pause();
  document.title = ready ? "Video ready" : "Timeline Video";
}

function follow(job) {
  if (!job) return;
  const over = ["done", "error", "cancelled"].includes(job.stage);
  if (!over) {
    if (!busy) {
      clearTimeout(timer);
      estimateTurn++;
      describe();
      setMode("rendering");
      $("error").textContent = "";
      scrollTo({ top: 0 });
      $("cancel").focus({ preventScroll: true });
    }
    const drawing = job.stage === "render" && job.total;
    const percent = drawing ? Math.round(job.done / job.total * 100) : 0;
    $("stage-text").textContent = drawing ? `Drawing your video, ${percent}%`
      : job.stage === "map" ? "Downloading the map" : "Preparing the route";
    $("step-plan").classList.toggle("done", job.stage !== "plan");
    $("step-map").classList.toggle("done", Boolean(drawing));
    if (drawing) $("bar").value = percent; else $("bar").removeAttribute("value");
    $("time-left").textContent = job.left == null ? "" : percent >= 90 ? "Nearly done" : `${about(job.left)} left`;
    $("e-time").textContent = $("time-left").textContent || "Working it out";
    $("stage-note").textContent = `${duration(job.elapsed)} so far`;
    document.title = drawing ? `${percent}% Timeline Video` : "Timeline Video";
    setTimeout(async () => {
      try { follow((await ask("/api/status")).job); } catch (e) {
        setMode("edit");
        $("error").textContent = e.message;
      }
    }, 1000);
    return;
  }
  if (job.stage === "done") {
    const link = `/video/${job.id}`;
    $("video").src = link;
    $("preview-note").textContent = "";
    $("play").classList.remove("on");
    setMode("ready");
    $("download").href = `${link}?download`;
    $("result-note").textContent = `${job.megabytes} MB · made in ${duration(job.took)} · output\\${job.file}`;
    if (facts) $("e-video").textContent = `${duration(facts.video_seconds)}, ${job.megabytes} MB`;
    describe();
    $("result-title").focus({ preventScroll: true });
  } else {
    setMode("edit");
    estimate().then(() => { if (job.stage === "error") $("error").textContent = job.note; });
  }
}

function backToPreview() {
  setMode("edit");
}

$("cancel").addEventListener("click", async () => {
  $("stage-text").textContent = "Cancelling";
  try { await ask("/api/cancel", ""); } catch (e) { $("error").textContent = e.message; }
});
$("again").addEventListener("click", () => { changed(); $("start-date").focus({ preventScroll: true }); });

/* ---- player ---- */

const video = $("video");
const stamp = (s) => [s / 60, s % 60].map((n) => String(Math.floor(n || 0)).padStart(2, "0")).join(":");
function showTime() {
  $("clock").textContent = `${stamp(video.currentTime)} / ${stamp(video.duration)}`;
  $("seek").max = video.duration || 1;
  $("seek").value = video.currentTime;
  $("seek").setAttribute("aria-valuetext", stamp(video.currentTime));
}
const playPause = () => (video.paused ? video.play().catch(() => {}) : video.pause());
for (const type of ["loadedmetadata", "timeupdate", "seeked"]) video.addEventListener(type, showTime);
for (const type of ["play", "pause", "ended"]) video.addEventListener(type, () => {
  $("play").classList.toggle("on", !video.paused);
  $("play").setAttribute("aria-label", video.paused ? "Play" : "Pause");
});
$("play").addEventListener("click", playPause);
video.addEventListener("click", () => { if (!document.fullscreenElement) playPause(); });
$("seek").addEventListener("input", (e) => { video.currentTime = Number(e.target.value); });
$("full").addEventListener("click", () => video.requestFullscreen().catch(() => {}));
document.addEventListener("fullscreenchange", () => { video.controls = document.fullscreenElement === video; });

/* ---- tabs on small screens, and the app's own theme ---- */

$("tabs").addEventListener("click", (e) => {
  const tab = e.target.dataset.tab;
  if (!tab) return;
  form.dataset.tab = tab;
  for (const b of $("tabs").children) b.setAttribute("aria-pressed", b.dataset.tab === tab);
});

function setTheme(name) {
  document.documentElement.dataset.theme = name;
  $("theme").setAttribute("aria-label", `Use ${name === "dark" ? "light" : "dark"} theme`);
  draw();
}
$("theme").addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  setTheme(next);
  try { localStorage.setItem("theme", next); } catch { /* storage is off */ }
});
try { if (localStorage.getItem("theme") === "light") setTheme("light"); } catch { /* storage is off */ }
document.fonts.ready.then(draw);

/* ---- start ---- */

$("choose").addEventListener("click", () => $("file").click());
$("change-file").addEventListener("click", () => $("file").click());
$("file").addEventListener("change", (e) => upload(e.target.files[0]));
// Only files from outside the page count; dragging something on the page itself does not.
let ownDrag = false;
addEventListener("dragstart", () => { ownDrag = true; });
addEventListener("dragend", () => { ownDrag = false; });
const bringsFile = (e) => !ownDrag && e.dataTransfer.types.includes("Files");
function dragging(on) {
  $("drop").classList.toggle("over", on);
  if (!$("choose").disabled) $("drop-note").textContent = on ? "Release to read your Timeline JSON file." : DROP;
}
addEventListener("dragover", (e) => { e.preventDefault(); if (bringsFile(e)) dragging(true); });
addEventListener("dragleave", (e) => { if (!e.relatedTarget) dragging(false); });
addEventListener("drop", (e) => {
  e.preventDefault();
  dragging(false);
  if (bringsFile(e)) upload(e.dataTransfer.files[0]);
  ownDrag = false;
});
new ResizeObserver(draw).observe($("bars"));

ask("/api/state").then(({ file: known, job }) => {
  if (!known) return show("start");
  open(known);
  if (!job || job.stage === "cancelled") return;
  restore(job.options);
  if (job.facts) showFacts(job.facts);
  follow(job);
  preview();
}).catch((e) => { show("start"); $("upload-error").textContent = e.message; });

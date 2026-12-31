// Yvara AI – Studio: Aufträge, Rückfragen, Skills, Bild-KI, PC-Zugriff
const stu = { files: [], data: null, sig: {} };
const chatUploads = [];
const STU_OPEN = ["wartet", "läuft", "fragt"];
const stuPost = (url, body) => api("/api/studio" + url, { method: "POST", body: body || {} });
const mb = (b) => b > 1e9 ? (b / 1e9).toFixed(1) + " GB" : b > 1e6 ? (b / 1e6).toFixed(1) + " MB" : Math.max(1, Math.round(b / 1e3)) + " KB";

// --- Dateien anhängen --------------------------------------------------------
function uploadFiles(list, target, box, done) {
  const files = [...list]; if (!files.length) return;
  const fd = new FormData(); files.forEach((f) => fd.append("file", f, f.name));
  const x = new XMLHttpRequest(), info = document.createElement("span");
  info.className = "chip"; info.textContent = "lädt …"; $(box).appendChild(info);
  x.upload.onprogress = (e) => { if (e.lengthComputable) info.textContent = `lädt … ${Math.round(e.loaded / e.total * 100)} %`; };
  x.onloadend = () => {
    let r; try { r = JSON.parse(x.responseText); } catch { r = { ok: false, error: "Yvara AI ist nicht erreichbar" }; }
    if (!r.ok) toast("Nicht angehängt: " + (r.error || ""), false); else target.push(...r.files);
    showUploads(box, target, done); if (done) done();
  };
  x.open("POST", "/api/studio/upload"); x.send(fd);
}
function showUploads(box, target, done) {
  $(box).innerHTML = "";
  target.forEach((f, i) => {
    const c = document.createElement("span"); c.className = "chip";
    c.innerHTML = `📎 ${esc(f.name)} <button type="button" class="x" aria-label="${esc(f.name)} entfernen">✕</button>`;
    c.querySelector("button").onclick = () => { target.splice(i, 1); showUploads(box, target, done); if (done) done(); };
    $(box).appendChild(c);
  });
}
$("#stuAttach").onclick = () => $("#stuFile").click();
$("#stuFile").onchange = (e) => { uploadFiles(e.target.files, stu.files, "#stuFiles", stuQuick); e.target.value = ""; };
$("#chatAttach").onclick = () => $("#chatFile").click();
$("#chatFile").onchange = (e) => { uploadFiles(e.target.files, chatUploads, "#chatFiles"); e.target.value = ""; };
const drop = $("#stuDrop");
["dragover", "dragenter"].forEach((n) => drop.addEventListener(n, (e) => { e.preventDefault(); drop.classList.add("over"); }));
["dragleave", "drop"].forEach((n) => drop.addEventListener(n, (e) => { e.preventDefault(); drop.classList.remove("over"); }));
drop.addEventListener("drop", (e) => uploadFiles(e.dataTransfer.files, stu.files, "#stuFiles", stuQuick));

// --- Schnell-Knöpfe: ohne KI, passend zur Datei --------------------------------
const QUICK = {
  video: [["Highlights", "highlights"], ["Untertitel", "subtitles"], ["Hochformat 9:16", "change_format", { fmt: "9:16" }], ["Für Discord (10 MB)", "compress_video", { target_mb: 10 }],
    ["Ton angleichen", "change_sound", { mode: "normalize" }], ["Nur Ton (MP3)", "change_sound", { mode: "extract" }]],
  bild: [["Freistellen", "remove_background"], ["Zuschneiden 16:9", "crop_image", { ratio: "16:9" }], ["Quadrat", "crop_image", { ratio: "1:1" }], ["Schwarz-weiß", "adjust_image", { saturation: 0 }],
    ["Video mit Zoom", "slideshow", { seconds: 5 }]],
  mehrere_video: [["Zusammenfügen", "join_videos"]], mehrere_bild: [["Collage", "collage"], ["Diashow", "slideshow", { seconds: 3 }]],
};
function stuQuick() {
  const k = [...new Set(stu.files.map((f) => f.kind))], box = $("#stuQuick");
  const rows = k.length === 1 ? QUICK[(stu.files.length > 1 ? "mehrere_" : "") + k[0]] || [] : [];
  box.classList.toggle("hidden", !rows.length); box.innerHTML = rows.length ? '<span class="hint">Oder direkt:</span>' : "";
  for (const [label, action, args] of rows) {
    const b = document.createElement("button"); b.className = "ghost small"; b.textContent = label;
    b.onclick = async () => { const r = await stuPost("/direct", { action, args, files: stu.files.map((f) => f.id) }); if (failed(r)) toast(r.error, false, b); loadStudio(); };
    box.appendChild(b);
  }
}
$("#stuGo").onclick = async () => {
  const b = $("#stuGo"); b.disabled = true;
  const r = await stuPost("/jobs", { text: $("#stuText").value, files: stu.files.map((f) => f.id) });
  b.disabled = false;
  if (failed(r)) return toast(r.error || "Ging nicht", false, b);
  $("#stuText").value = ""; stu.files = []; showUploads("#stuFiles", stu.files); stuQuick(); loadStudio();
};
$("#stuText").addEventListener("keydown", (e) => { if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) $("#stuGo").click(); });

// --- Auftrags-Karte (Studio und Chat) ------------------------------------------
function jobCard(el, j, again) {
  const open = STU_OPEN.includes(j.state);
  const outs = j.outputs.map((o) => {
    const u = `/api/studio/jobs/${j.id}/file/${o.n}`;
    const view = o.kind === "bild" ? `<img src="${u}" alt="${esc(o.name)}" loading="lazy">` : o.kind === "video" ? `<video src="${u}" controls preload="metadata"></video>`
      : o.kind === "audio" ? `<audio src="${u}" controls preload="none"></audio>` : "";
    return `<figure>${view}<figcaption><a href="${u}?download" download="${esc(o.name)}">⬇ ${esc(o.name)}</a> <small class="hint">${mb(o.bytes)}</small></figcaption></figure>`;
  }).join("");
  el.innerHTML = `
    ${open && j.state !== "fragt" ? `<div class="stunow"><span class="dotpulse"></span><span>${esc(j.state === "wartet" ? "wartet" : j.now || "arbeitet")}${j.pct ? ` · ${j.pct} %` : ""}</span><button class="ghost small stop">Stoppen</button></div>${j.pct ? `<div class="bar"><i style="width:${j.pct}%"></i></div>` : ""}` : ""}
    ${j.pending ? `<div class="stuask" role="alertdialog" aria-label="Rückfrage"><b>${j.pending.kind === "internet" ? "🌐 Darf ich dafür ins Internet?" : "✋ Darf ich das machen?"}</b><div>${esc(j.pending.title)}</div><pre></pre>
      <div class="row"><button class="small yes">Ja, erlauben</button><button class="ghost small no">Nein</button></div></div>` : ""}
    ${j.reply ? `<div class="md">${md(j.reply)}</div>` : ""}${j.error ? `<div class="stuerr">⚠️ ${esc(j.error)}</div>` : ""}
    ${outs ? `<div class="stuouts">${outs}</div>` : ""}
    ${j.steps.length ? `<details class="stusteps"><summary>${j.steps.length} ${j.steps.length === 1 ? "Schritt" : "Schritte"}${j.skills.length ? " · Skill: " + esc(j.skills.join(", ")) : ""}</summary><ol>${j.steps.map((s) => `<li>${s.ok ? "✓" : s.declined ? "–" : s.result ? "✕" : "…"} ${esc(s.label)}${s.ok || !s.result ? "" : ` <small class="hint">${esc(s.result)}</small>`}</li>`).join("")}</ol></details>` : ""}
    ${!open ? `<div class="stufb"><button class="ghost small up" ${j.rating ? "disabled" : ""}>👍 Passt</button><button class="ghost small down">✏️ Ändern</button></div>` : ""}`;
  if (j.pending) el.querySelector("pre").textContent = j.pending.text;
  const on = (sel, fn) => { const b = el.querySelector(sel); if (b) b.onclick = () => fn(b); };
  const reply = async (b, ok) => { b.disabled = true; const r = await stuPost(`/jobs/${j.id}/answer`, { token: j.pending.token, ok }); if (failed(r)) toast(r.error, false); again(); };
  on(".yes", (b) => reply(b, true)); on(".no", (b) => reply(b, false));
  on(".stop", async (b) => { b.disabled = true; await stuPost(`/jobs/${j.id}/stop`); again(); });
  on(".up", async (b) => { b.disabled = true; const r = await stuPost(`/jobs/${j.id}/feedback`, { good: true }); toast(failed(r) ? r.error : r.skill ? "Gemerkt. Daraus wird ein Skill." : "Gemerkt", !failed(r)); });
  on(".down", () => {
    const f = el.querySelector(".stufb");
    f.innerHTML = '<input class="grow" aria-label="Was soll anders sein?" placeholder="Was soll anders sein? Daraus lernt sie auch."><button class="small">Neu machen</button>';
    const i = f.querySelector("input"), b = f.querySelector("button"); i.focus();
    b.onclick = async () => {
      b.disabled = true; const r = await stuPost(`/jobs/${j.id}/feedback`, { text: i.value }); b.disabled = false;
      if (failed(r)) return toast(r.error, false, b);
      f.innerHTML = '<small class="hint">Neuer Versuch läuft</small>'; again(r.job);
    };
    i.onkeydown = (e) => { if (e.key === "Enter") b.click(); };
  });
}
const jobSig = (j) => JSON.stringify([j.state, j.now, j.pct, j.steps, j.reply, j.error, j.pending, j.outputs, j.rating, j.skills]);

// Auftrag im Chat verfolgen
function followJob(msg, id) {
  const box = document.createElement("div"); box.className = "stujob inchat"; msg.appendChild(box);
  let sig = "";
  const tick = async (next) => {
    if (next) { const m = addMsg("assistant", "Ich mach es neu."); return followJob(m, next.id); }
    if (!box.isConnected) return;
    const j = await api("/api/studio/jobs/" + id);
    if (j.id) {
      const s = jobSig(j);
      if (s !== sig) { sig = s; jobCard(box, j, tick); if (j.pending || !STU_OPEN.includes(j.state)) msg.scrollIntoView({ block: "nearest" }); }
      if (!STU_OPEN.includes(j.state)) return;
    } else if (j.error && /gibt es nicht/.test(j.error)) return;
    clearTimeout(box._t); box._t = setTimeout(tick, 1200);
  };
  tick();
}

// --- Tab -----------------------------------------------------------------------
async function loadStudio() {
  const d = await api("/api/studio");
  if (failed(d) || !d.jobs) return;
  stu.data = d;
  const box = $("#stuJobs"), keep = new Set(d.jobs.map((j) => j.id));
  box.querySelectorAll("[data-job]").forEach((e) => { if (!keep.has(e.dataset.job)) { delete stu.sig[e.dataset.job]; e.remove(); } });
  if (!d.jobs.length) box.innerHTML = '<p class="hint empty">Noch nichts. Häng ein Video an und schreib, was damit passieren soll.</p>'; else box.querySelector(".empty")?.remove();
  d.jobs.forEach((j, i) => {
    let e = box.querySelector(`[data-job="${j.id}"]`);
    if (!e) {
      e = document.createElement("article"); e.className = "stujob"; e.dataset.job = j.id;
      e.innerHTML = `<header><b></b><small class="hint"></small><button class="x" type="button" aria-label="Auftrag entfernen" title="Aus der Liste entfernen (Dateien bleiben)">✕</button></header><div></div>`;
      e.querySelector("b").textContent = j.request; e.querySelector("small").textContent = dmy(j.ts) + (j.inputs.length ? " · " + j.inputs.join(", ") : "");
      e.querySelector(".x").onclick = async () => { const r = await api("/api/studio/jobs/" + j.id, { method: "DELETE" }); if (failed(r)) toast(r.error, false); loadStudio(); };
    }
    if (box.children[i] !== e) box.insertBefore(e, box.children[i] || null);
    const s = jobSig(j);
    if (s !== stu.sig[j.id]) { stu.sig[j.id] = s; jobCard(e.lastElementChild, j, () => loadStudio()); }
  });
  stuSetup(d); stuSkills(d);
}
function stuSetup(d) {
  const g = d.genai, s = JSON.stringify([g, d.pc_access, d.folders, d.guest_images, d.common]);
  if (s === stu.setup) return; stu.setup = s;
  const card = (part, title, sub, note) => {
    const p = g.parts[part];
    if (!p) return `<div class="stugen"><div><b>${title}</b><div class="hint">${esc(note)}</div></div><span class="pill">hier nicht möglich</span></div>`;
    return `<div class="stugen"><div><b>${title}</b><div class="hint">${esc(p.model)}. ${p.ready ? sub : `Einmaliger Download, etwa ${p.gb} GB. Danach läuft es ohne Internet.`} ${esc(note)}</div></div>${p.ready ? '<span class="pill ok">bereit</span>'
      : `<button class="small" data-part="${part}" ${g.busy ? "disabled" : ""}>Einrichten</button>`}</div>`;
  };
  $("#stuGen").innerHTML = card("image", "Bilder erzeugen und umgestalten", "Bereit.", g.note) + card("video", "Kurze Videos erzeugen", "Ein Clip dauert mehrere Minuten.", g.video_note)
    + (g.busy ? `<div class="stunow"><span class="dotpulse"></span><span>${esc(g.busy)} · ${g.progress} %</span><button class="ghost small" id="stuInstStop">Abbrechen</button></div><div class="bar"><i style="width:${g.progress}%"></i></div>` : "")
    + (g.error ? `<div class="stuerr">⚠️ ${esc(g.error)}</div>` : "");
  $("#stuGen").querySelectorAll("[data-part]").forEach((b) => b.onclick = async () => { const r = await stuPost("/install", { part: b.dataset.part }); if (failed(r)) toast(r.error, false, b); loadStudio(); });
  if ($("#stuInstStop")) $("#stuInstStop").onclick = async () => { await stuPost("/install", { stop: true }); loadStudio(); };
  $("#stuPc").checked = d.pc_access; $("#stuGuest").checked = d.guest_images;
  const box = $("#stuFolders"); box.innerHTML = "";
  const chip = (label, path, on) => {
    const b = document.createElement("button"); b.type = "button"; b.className = "small " + (on ? "" : "ghost"); b.textContent = (on ? "✓ " : "+ ") + label; b.title = path;
    b.setAttribute("aria-pressed", on); b.onclick = () => stuAccess({ folders: on ? d.folders.filter((x) => x !== path) : [...d.folders, path] }, b); box.appendChild(b);
  };
  const common = Object.entries(d.common);
  common.forEach(([n, p]) => { const hit = d.folders.find((f) => f === p); chip(n, hit || p, !!hit); });
  d.folders.filter((f) => !common.some(([, p]) => p === f)).forEach((f) => chip(f, f, true));
}
async function stuAccess(body, el) {
  const r = await stuPost("/access", body);
  toast(failed(r) ? r.error : "Gespeichert", !failed(r), el); stu.setup = ""; await loadStudio(); return r;
}
$("#stuPc").onchange = (e) => stuAccess({ pc_access: e.target.checked });
$("#stuGuest").onchange = (e) => stuAccess({ guest_images: e.target.checked });
$("#stuFolderAdd").onclick = async () => { const v = $("#stuFolder").value.trim(); if (!v) return; const r = await stuAccess({ folders: [...stu.data.folders, v] }, $("#stuFolderAdd")); if (!failed(r)) $("#stuFolder").value = ""; };
$("#stuOpen").onclick = async () => { const r = await stuPost("/open"); if (failed(r)) toast(r.error, false); };

// --- Skills --------------------------------------------------------------------
function stuSkills(d) {
  const s = JSON.stringify([d.skills, d.rules]); if (s === stu.skills || $("#skList").querySelector("textarea")) return; stu.skills = s;
  fillList("#skList", d.skills, "Noch keine. Der erste entsteht, wenn sie etwas lernt oder du einen guten Auftrag mit 👍 bewertest.", (li, k) => {
    li.innerHTML = `<details class="skill"><summary><b>${esc(k.name)}</b> <small class="hint">Stand ${k.version} · ${k.uses}× benutzt</small></summary><p>${esc(k.when)}</p><ol>${k.steps.map((x) => `<li>${esc(x)}</li>`).join("")}</ol>
      ${k.tips.length ? `<p class="hint">Tipps: ${esc(k.tips.join(" · "))}</p>` : ""}${k.by_hand ? `<p class="hint">Das machst du selbst: ${esc(k.by_hand)}</p>` : ""}
      ${k.log.length ? `<p class="hint">Verbessert, weil: ${esc(k.log[k.log.length - 1].text)}</p>` : ""}<p class="hint">Quelle: ${esc(k.source || "unbekannt")}</p></details>
      <span class="plbtn"><button class="small ghost pr">Üben</button><button class="small ghost ed">Ändern</button>${k.before ? '<button class="small ghost un">Zurück</button>' : ""}<button class="small ghost de">Löschen</button></span>`;
    li.querySelector(".pr").onclick = async (e) => { const r = await stuPost(`/skills/${k.id}/practice`); toast(failed(r) ? r.error : "Sie übt. Das Ergebnis steht oben bei den Aufträgen.", !failed(r), e.target); loadStudio(); };
    li.querySelector(".ed").onclick = () => skEdit(li, k);
    if (k.before) sure(li.querySelector(".un"), "Alten Stand holen?", async () => { const r = await stuPost(`/skills/${k.id}/undo`); toast(failed(r) ? r.error : "Alter Stand ist zurück", !failed(r)); loadStudio(); });
    sure(li.querySelector(".de"), "Wirklich löschen?", async () => { await api("/api/studio/skills/" + k.id, { method: "DELETE" }); loadStudio(); });
  });
  fillList("#stuRules", d.rules.map((t, i) => ({ t, i })), "Noch nichts. Wenn du bei einem Ergebnis „Ändern“ drückst, merkt sie sich, was auch künftig gilt.", (li, r) => {
    li.innerHTML = `<span>${esc(r.t)}</span><button type="button" class="x" aria-label="Vergessen" title="Vergessen">✕</button>`;
    li.querySelector(".x").onclick = async () => { await stuPost("/rules", { rules: d.rules.filter((_, i) => i !== r.i) }); loadStudio(); };
  });
}
function skEdit(li, k) {
  li.innerHTML = `<div class="grow"><label class="lbl">Name</label><input class="n"><label class="lbl">Wann benutzen?</label><input class="w"><label class="lbl">Schritte (einer pro Zeile)</label><textarea class="s" rows="6"></textarea>
    <label class="lbl">Tipps (einer pro Zeile)</label><textarea class="t" rows="3"></textarea><div class="row"><button class="small ok">Speichern</button><button class="small ghost no">Abbrechen</button></div></div>`;
  const q = (c) => li.querySelector(c), done = () => { li.innerHTML = ""; stu.skills = ""; loadStudio(); };
  q(".n").value = k.name; q(".w").value = k.when; q(".s").value = k.steps.join("\n"); q(".t").value = k.tips.join("\n");
  q(".no").onclick = done;
  q(".ok").onclick = async () => {
    const r = await stuPost("/skills", { id: k.id, name: q(".n").value, when: q(".w").value, steps: q(".s").value.split("\n"), tips: q(".t").value.split("\n"), by_hand: k.by_hand });
    if (failed(r)) return toast(r.error, false); toast("Skill gespeichert"); done();
  };
}
$("#skLearn").onclick = async () => {
  const t = $("#skTopic").value.trim(); if (!t) return toast("Schreib kurz, was sie lernen soll", false, $("#skTopic"));
  const r = await stuPost("/jobs", { text: "Lern diesen Skill: " + t }); if (failed(r)) return toast(r.error, false);
  $("#skTopic").value = ""; loadStudio(); $("#stuJobs").scrollIntoView({ behavior: "smooth", block: "center" });
  toast("Sie fragt gleich, ob sie dafür ins Internet darf.");
};
onTab("studio", loadStudio);
setInterval(() => { if (tabOpen("studio")) loadStudio(); }, 1500);

// Yvara AI 1.0 – Selbstlernen, Werkstatt (eigene Funktionen), Termine, Ziele, Veto, Scoreboard, Sicherungen
const onTab = (t, fn) => document.querySelector(`.tabs button[data-tab="${t}"]`).addEventListener("click", fn);
const dmy = (ts) => new Date(ts * 1000).toLocaleString("de-DE", { day: "2-digit", month: "2-digit", hour: "2-digit", minute: "2-digit" });
function fillList(sel, rows, empty, make) {
  const ul = $(sel); ul.innerHTML = "";
  if (!rows.length) ul.innerHTML = `<li><span class="hint">${esc(empty)}</span></li>`;
  for (const r of rows) { const li = document.createElement("li"); make(li, r); ul.appendChild(li); }
}
// Zweiter Klick bestätigt (für Löschen/Zurückspielen)
function sure(btn, text, fn) {
  btn.onclick = () => {
    if (btn.dataset.sure) { clearTimeout(btn._t); delete btn.dataset.sure; btn.textContent = btn.dataset.old; return fn(); }
    btn.dataset.sure = "1"; btn.dataset.old = btn.textContent; btn.textContent = text;
    btn._t = setTimeout(() => { delete btn.dataset.sure; btn.textContent = btn.dataset.old; }, 4000);
  };
}

// --- Selbstlernen ------------------------------------------------------------
const SL_NAMES = { lektionen: "Lektionen", videos: "Videos", erinnerungen: "Erinnerungen", korrekturen: "Korrekturen", taktiken: "eigene Taktiken", matches: "Matches" };
const SL_ICON = { video: "🎬", korrektur: "✏️", "lücke": "🔍", "aufgeräumt": "🧹", taktik: "💡" };
function slGrowth(rows) {
  // Wachstum: Lektionen + Erinnerungen pro Tag als schlichte Balken (erst ab 2 Tagen sinnvoll)
  if (rows.length < 2) return '<p class="hint">Ab morgen siehst du hier, wie das Wissen wächst.</p>';
  const v = rows.map((r) => r.lektionen + r.erinnerungen), max = Math.max(...v, 1);
  return `<div class="slbars" role="img" aria-label="Gesamtwissen von ${v[0]} auf ${v[v.length - 1]} Einträge gewachsen">`
    + rows.map((r, i) => `<i style="height:${Math.max(3, v[i] / max * 100)}%" title="${r.day.split("-").reverse().join(".")}: ${v[i]} Einträge"></i>`).join("")
    + `</div><div class="row between slaxis"><small class="hint">${rows[0].day.split("-").reverse().join(".")}: ${v[0]} Einträge</small><small class="hint">heute: ${v[v.length - 1]} Einträge</small></div>`;
}
async function loadLearning() {
  const d = await api("/api/learning");
  if (failed(d) || d.unavailable) return;
  if (document.activeElement !== $("#slOn")) $("#slOn").checked = d.enabled;
  $("#slBusy").textContent = d.busy ? `${d.busy} …` : "";
  $("#slCounts").innerHTML = Object.entries(SL_NAMES).map(([k, n]) => `<div class="stat"><b>${d.counts[k] || 0}</b><span>${n}</span></div>`).join("");
  $("#slGrowth").innerHTML = slGrowth(d.growth || []);
  fillList("#slFacts", d.insights, "Ab drei beendeten Matches rechnet sie hier Stärken und Schwächen aus.", (li, t) => { li.innerHTML = `<span>${esc(t)}</span>`; });
  fillList("#slGaps", d.gaps.slice(0, 8), "Noch keine gefunden. Stell ihr Fragen zum Spiel, daraus erkennt sie Lücken.", (li, g) => {
    li.innerHTML = `<span><b>${esc(g.topic)}</b> <small class="hint">${g.status === "offen" ? "kommt als Nächstes dran" : "sucht Videos dazu"}<br>${esc(g.why || "")}</small></span>`; });
  fillList("#slFixes", d.corrections, "Noch keine. Sag einfach „Nein, das stimmt nicht, …“ und wie es richtig ist.", (li, c) => {
    li.innerHTML = `<span>${esc(c.text)}</span><b class="x" title="Vergessen">✕</b>`;
    li.querySelector(".x").onclick = async () => { const r = await api(`/api/memories/${c.id}`, { method: "DELETE" }); toast(failed(r) ? "Nicht gelöscht: " + r.error : "Korrektur vergessen", !failed(r)); loadLearning(); }; });
  fillList("#slLog", d.journal, "Noch leer. Hier steht bald, was sie wann gelernt hat.", (li, j) => {
    li.innerHTML = `<span>${SL_ICON[j.kind] || "•"} ${esc(j.text)} <small class="hint">${dmy(j.ts)}</small></span>`; });
  if (!$("#slArchive").closest("details").open || !$("#slArchive").children.length)
    fillList("#slArchive", d.archive, "Nichts im Archiv.", (li, a) => {
      li.innerHTML = `<span>${esc(a.text)} <small class="hint">${esc(a.reason)}</small></span><button class="ghost small">Zurückholen</button>`;
      li.querySelector("button").onclick = async (e) => { const r = await act(e.target, api("/api/learning/restore", { method: "POST", body: { id: a.id } }), "Wieder im Gedächtnis", "Ging nicht"); if (!failed(r)) li.remove(); }; });
}
$("#slRun").onclick = async () => {
  $("#slBusy").textContent = "lernt … das kann ein paar Minuten dauern";
  const r = await act($("#slRun"), api("/api/learning/run", { method: "POST", body: {} }), "Lern-Durchgang fertig", "Lernen ging nicht");
  $("#slBusy").textContent = "";
  if (!failed(r)) {
    const t = r.result.tidy || {}, n = r.result.gaps || 0;
    notice("Durchgang fertig", `${n} neue Wissenslücken gefunden, ${t.merged || 0} ähnliche Erinnerungen zusammengefasst, ${t.outdated || 0} überholte archiviert.`, "learn");
  }
  loadLearning();
};
$("#slOn").onchange = () => act(null, api("/api/learning/enabled", { method: "POST", body: { on: $("#slOn").checked } }),
  $("#slOn").checked ? "Lernt jetzt automatisch im Leerlauf" : "Automatisches Selbstlernen aus", "Nicht gespeichert");
$("#alIdeas").addEventListener("click", async (e) => {
  const b = e.target.closest("[data-id]"); if (!b) return;
  await act(b, api(`/api/ideas/${b.dataset.id}/rate`, { method: "POST", body: { worked: b.dataset.w === "1" } }), "Gemerkt, sie lernt daraus", "Nicht gespeichert");
  loadLibrary();
});
onTab("study", loadLearning);
setInterval(() => { if (tabOpen("study")) loadLearning(); }, 8000);

// --- Werkstatt ---------------------------------------------------------------
let plExamples = [], plOpen = null;  // plOpen = Name der geöffneten Datei (null = neu)
const PL_EMPTY = `from coach.plugin_api import command

NAME = "Meine Funktion"
BESCHREIBUNG = "Was sie macht"


@command("mein befehl")
def mein_befehl(ctx, text):
    return "Hallo! Du hast gesagt: " + text
`;
function plShow(name, code, isNew) {
  plOpen = isNew ? null : name;
  $("#plEditor").classList.remove("hidden");
  $("#plName").value = name; $("#plName").disabled = !isNew; $("#plCode").value = code; $("#plCheck").textContent = "";
  $("#plEditor").scrollIntoView({ behavior: "smooth", block: "start" });
}
function plCheckText(c) {
  $("#plCheck").textContent = !c ? "" : c.ok ? "✓ Der Code ist in Ordnung und kann eingeschaltet werden." : "⚠️ " + c.error;
}
async function loadPlugins() {
  const d = await api("/api/plugins");
  if (failed(d)) return;
  plExamples = d.examples; $("#plFolder").textContent = d.folder;
  $("#plExample").innerHTML = '<option value="">Vorlage laden …</option>' + d.examples.map((x) => `<option value="${esc(x.name)}">${esc(x.title)}</option>`).join("");
  fillList("#plList", d.plugins, "Noch keine. Beschreib unten, was du haben möchtest, oder lade eine Vorlage.", (li, p) => {
    const info = p.error && !(p.on && !p.error) ? `⚠️ ${p.error}` : p.changed ? "Geändert, bitte neu einschalten" : p.about;
    li.innerHTML = `<span><b>${esc(p.title)}</b> <span class="pill ${p.on ? "ok" : ""}">${p.on ? "an" : "aus"}</span>
      <small class="hint"><br>${esc(info || "")}${p.commands.length ? `<br>Sag: ${p.commands.map((c) => `„Coach, ${esc(c)}“`).join(" · ")}` : ""}</small></span>
      <span class="plbtn"><button class="small ${p.on ? "ghost" : ""}">${p.on ? "Ausschalten" : "Einschalten"}</button><button class="ghost small">Bearbeiten</button><button class="ghost small">Löschen</button></span>`;
    const [tog, edit, del] = li.querySelectorAll("button");
    tog.onclick = () => p.on ? plOff(p.name, tog) : plOn(p.name, tog);
    edit.onclick = async () => { const r = await api(`/api/plugins/${p.name}`); if (!failed(r)) { plShow(p.name, r.code, false); plCheckText({ ok: p.ok, error: p.error }); } };
    sure(del, "Wirklich löschen?", async () => { await act(null, api(`/api/plugins/${p.name}`, { method: "DELETE" }), "Funktion gelöscht", "Löschen ging nicht"); if (plOpen === p.name) $("#plEditor").classList.add("hidden"); loadPlugins(); });
  });
}
async function plOff(name, btn) { await act(btn, api(`/api/plugins/${name}/disable`, { method: "POST", body: {} }), "Funktion ausgeschaltet", "Ging nicht"); loadPlugins(); }
async function plOn(name, btn) {
  let r = await fetch(`/api/plugins/${name}/enable`, { method: "POST", headers: { "Content-Type": "application/json" }, body: "{}" }).then((x) => x.json()).catch(() => ({ error: "Yvara AI ist nicht erreichbar" }));
  if (r.confirm) {
    const risks = r.risks.length ? "Schau dir diese Stellen an:\n\n" + r.risks.slice(0, 12).join("\n") + "\n\n" : "Auffällige Stellen wurden nicht gefunden.\n\n";
    if (!(await plAsk(name, risks + "Eingeschaltet darf die Funktion alles, was Yvara AI auf diesem Computer darf."))) return;
    r = await api(`/api/plugins/${name}/enable`, { method: "POST", body: { confirmed: true, sha: r.sha } });
  }
  toast(failed(r) ? "Nicht eingeschaltet: " + (r.error || "") : "Funktion ist an", !failed(r), btn);
  loadPlugins();
}
function plAsk(name, text) {
  return new Promise((done) => {
    const d = document.createElement("dialog"); d.className = "ask";
    d.innerHTML = `<b></b><p></p><div class="row"><button class="small">Einschalten</button><button class="ghost small">Abbrechen</button></div>`;
    d.querySelector("b").textContent = `„${name}“ einschalten?`; d.querySelector("p").textContent = text;
    const [yes, no] = d.querySelectorAll("button");
    let ok = false;
    yes.onclick = () => { ok = true; d.close(); }; no.onclick = () => d.close();
    d.onclose = () => { d.remove(); done(ok); };
    document.body.appendChild(d); d.showModal(); no.focus();
  });
}
async function plSave() {
  const r = await api("/api/plugins", { method: "POST", body: { name: plOpen || $("#plName").value, code: $("#plCode").value, new: !plOpen } });
  if (failed(r)) { toast(r.error || "Nicht gespeichert", false, $("#plSave")); return null; }
  plOpen = r.name; $("#plName").value = r.name; $("#plName").disabled = true; plCheckText(r.check);
  await loadPlugins();
  return r;
}
$("#plSave").onclick = async () => { const r = await plSave(); if (r) toast("Gespeichert. Geänderte Funktionen musst du neu einschalten."); };
$("#plSaveOn").onclick = async () => { const r = await plSave(); if (r && r.check.ok) plOn(r.name, $("#plSaveOn")); else if (r) toast(r.check.error, false); };
$("#plClose").onclick = () => $("#plEditor").classList.add("hidden");
$("#plEmpty").onclick = () => plShow("", PL_EMPTY, true);
$("#plExample").onchange = (e) => { const x = plExamples.find((p) => p.name === e.target.value); if (x) plShow(x.name, x.code, true); e.target.value = ""; };
$("#plCode").addEventListener("keydown", (e) => {  // Tab rückt ein; Esc + Tab verlässt das Feld (Tastaturbedienung)
  if (e.key === "Escape") { e.target.dataset.leave = "1"; return; }
  if (e.key === "Tab" && !e.shiftKey && !e.target.dataset.leave) { e.preventDefault(); e.target.setRangeText("    ", e.target.selectionStart, e.target.selectionEnd, "end"); }
  if (e.key !== "Shift") delete e.target.dataset.leave;
});
$("#plDraft").onclick = async () => {
  const b = $("#plDraft"); b.disabled = true; b.textContent = "✨ schreibt … (kann ein paar Minuten dauern)";
  const r = await api("/api/plugins/draft", { method: "POST", body: { wish: $("#plWish").value } });
  b.disabled = false; b.textContent = "✨ Von der KI schreiben lassen";
  if (failed(r)) return toast(r.error || "Entwurf ging nicht", false, b);
  plShow(r.name, r.code, true); plCheckText(r.check);
  toast("Entwurf ist da. Lies ihn durch, bevor du ihn einschaltest.");
};
onTab("workshop", loadPlugins);

// --- Termine, Ziele, Veto, Scoreboard ----------------------------------------
async function loadDates() {
  const rows = await api("/api/schedule"); if (failed(rows)) return;
  fillList("#dtList", rows, "Keine Termine. Per Stimme: „Coach, Termin Scrim gegen Atlas morgen um 20 Uhr“.", (li, r) => {
    li.innerHTML = `<span><b>${esc(r.title)}</b> <small class="hint">${esc(r.text)}</small></span><b class="x" title="Löschen">✕</b>`;
    li.querySelector(".x").onclick = async () => { const x = await api(`/api/schedule/${r.id}`, { method: "DELETE" }); toast(failed(x) ? "Nicht gelöscht: " + x.error : "Termin gelöscht", !failed(x)); loadDates(); }; });
}
$("#dtAdd").onclick = async () => {
  const r = await act($("#dtAdd"), api("/api/schedule", { method: "POST", body: { title: $("#dtTitle").value, at: $("#dtAt").value } }), "Termin eingetragen", "Nicht eingetragen");
  if (!failed(r)) { $("#dtTitle").value = ""; loadDates(); }
};
$("#vetoBtn").onclick = async () => {
  const r = await api(`/api/veto?opponent=${encodeURIComponent($("#mOpp").value.trim())}`);
  if (!failed(r)) $("#vetoOut").textContent = r.text;
};
$("#scoreBtn").onclick = async () => {
  $("#vetoOut").textContent = "Liest das Scoreboard …";
  const r = await act($("#scoreBtn"), api("/api/scoreboard", { method: "POST", body: {} }), "Scoreboard gespeichert", "Nicht gelesen");
  $("#vetoOut").textContent = failed(r) ? r.error : r.text;
  if (!failed(r)) refresh();
};
async function loadGoals() {
  const rows = await api("/api/goals"); if (failed(rows)) return;
  const names = ((state.team && state.team.players) || []).map((p) => p.ingame).filter(Boolean);
  $("#glPlayer").innerHTML = [...names, "Team"].map((n) => `<option>${esc(n)}</option>`).join("");
  fillList("#glList", rows, "Noch keine Ziele.", (li, g) => {
    const done = g.status === "geschafft";
    li.innerHTML = `<label class="toggle"><input type="checkbox" ${done ? "checked" : ""}> <span class="${done ? "hint" : ""}"><b>${esc(g.player)}</b>: ${esc(g.goal)}</span></label><b class="x" title="Löschen">✕</b>`;
    li.querySelector("input").onchange = async (e) => { await act(null, api("/api/goals", { method: "POST", body: { id: g.id, status: e.target.checked ? "geschafft" : "offen" } }), e.target.checked ? "Ziel geschafft!" : "Ziel wieder offen", "Nicht gespeichert"); loadGoals(); };
    li.querySelector(".x").onclick = async () => { const x = await api(`/api/goals/${g.id}`, { method: "DELETE" }); toast(failed(x) ? "Nicht gelöscht: " + x.error : "Ziel gelöscht", !failed(x)); loadGoals(); }; });
}
$("#glAdd").onclick = async () => {
  const r = await act($("#glAdd"), api("/api/goals", { method: "POST", body: { player: $("#glPlayer").value, goal: $("#glText").value } }), "Ziel gespeichert", "Nicht gespeichert");
  if (!failed(r)) { $("#glText").value = ""; loadGoals(); }
};
onTab("match", loadDates); onTab("team", loadGoals);

// --- Sicherungen -------------------------------------------------------------
async function loadBackups() {
  const d = await api("/api/backups"); if (failed(d)) return;
  $("#bkFolder").textContent = `Ordner: ${d.folder}`;
  fillList("#bkList", d.items.slice(0, 12), "Noch keine Sicherung.", (li, b) => {
    li.innerHTML = `<span>${dmy(b.ts)} <small class="hint">${b.name.includes("_auto") ? "automatisch" : b.name.includes("_vorher") ? "vor dem Zurückspielen" : "von dir"} · ${(b.bytes / 1e6).toFixed(1)} MB</small></span><button class="ghost small">Zurückspielen</button>`;
    sure(li.querySelector("button"), "Wirklich? Yvara AI startet neu", async () => {
      const r = await api("/api/backups/restore", { method: "POST", body: { name: b.name, confirm: true } });
      if (failed(r)) return toast("Ging nicht: " + r.error, false);
      notice("Sicherung wird zurückgespielt", "Yvara AI startet jetzt neu. Dein jetziger Stand wird vorher gesichert.", "ok");
    }); });
}
$("#bkNow").onclick = async () => { await act($("#bkNow"), api("/api/backups", { method: "POST", body: {} }), "Sicherung angelegt", "Sicherung ging nicht"); loadBackups(); };
onTab("settings", loadBackups);

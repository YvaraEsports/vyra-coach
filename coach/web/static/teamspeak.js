// TeamSpeak: verbinden, trennen, Übertragungen anschauen (Einstellungen → TeamSpeak)
const TS_FIELDS = { address: "#tsAddress", nickname: "#tsNick", channel: "#tsChannel", follow_user: "#tsFollow", stun_server: "#tsStun" };
const TS_PW = { password: "#tsPw", channel_password: "#tsChPw" };
let tsLoaded = false;
function tsShow(d) {
  const on = d.connected, st = $("#tsState");
  st.textContent = d.connecting ? "verbindet …" : on ? `✓ ${d.server || "verbunden"}${d.channel ? " · " + d.channel : ""}` : "getrennt";
  st.className = "pill " + (on ? "ok" : d.error ? "bad" : "");
  $("#tsError").textContent = d.error || "";
  $("#tsConnect").textContent = on || d.connecting ? "Trennen" : "Verbinden";
  $("#tsConnect").dataset.on = on || d.connecting ? "1" : "";
  $("#tsPeople").textContent = !on ? "" : d.people.length ? `Im Channel: ${d.people.join(", ")}` : "Im Channel ist gerade sonst niemand.";
  $("#tsChannels").innerHTML = d.channels.map((c) => `<option value="${esc(c)}"></option>`).join("");
  $("#tsStreamBox").classList.toggle("hidden", !on);
  if (!on) return;
  const key = JSON.stringify([d.streams, d.streams_supported]);
  if ($("#tsStreams").dataset.key !== key) {
    $("#tsStreams").dataset.key = key;
    fillList("#tsStreams", d.streams, d.streams_supported ? "Gerade überträgt niemand." : "Dieser Server kann keine Bildschirmübertragung. Das geht nur mit TeamSpeak-6-Servern.", (li, s) => {
      li.innerHTML = `<span><b>${esc(s.person)}</b> <small class="hint">${esc(s.name)}</small></span><button class="ghost small">${s.watching ? "Nicht mehr zuschauen" : "Zuschauen"}</button>`;
      li.querySelector("button").onclick = async (e) => {
        await act(e.target, api("/api/teamspeak/watch", { method: "POST", body: { on: !s.watching, person: s.person } }), s.watching ? "Schaut nicht mehr zu" : `Schaut bei ${s.person} zu`, "Zuschauen ging nicht");
        loadTeamspeak(); }; });
  }
  if (d.watch_error) $("#tsError").textContent = `Übertragung: ${d.watch_error}`;
}
async function loadTeamspeak() {
  const d = await api("/api/teamspeak");
  if (failed(d) || d.unavailable) { $("#tsBox").classList.add("hidden"); return; }
  if (!tsLoaded) {
    tsLoaded = true;
    for (const [k, sel] of Object.entries(TS_FIELDS)) $(sel).value = d.settings[k] || "";
    for (const [k, sel] of Object.entries(TS_PW)) $(sel).placeholder = d.settings["has_" + k] ? "gespeichert (zum Ändern neu eintippen)" : "leer = keins";
    $("#tsAuto").checked = d.settings.auto_connect;
  }
  tsShow(d);
}
async function tsSave() {
  const body = { auto_connect: $("#tsAuto").checked };
  for (const [k, sel] of Object.entries(TS_FIELDS)) body[k] = $(sel).value.trim();
  for (const [k, sel] of Object.entries(TS_PW)) if ($(sel).value) body[k] = $(sel).value;
  const r = await api("/api/teamspeak", { method: "POST", body });
  if (!failed(r)) for (const [k, sel] of Object.entries(TS_PW)) if ($(sel).value) { $(sel).value = ""; $(sel).placeholder = "gespeichert (zum Ändern neu eintippen)"; }
  return r;
}
$("#tsSave").onclick = () => act($("#tsSave"), tsSave(), "TeamSpeak-Einstellungen gespeichert", "Nicht gespeichert");
$("#tsPwClear").onclick = async () => {
  const r = await act($("#tsPwClear"), api("/api/teamspeak", { method: "POST", body: { password: "", channel_password: "" } }), "Passwörter gelöscht", "Nicht gelöscht");
  if (!failed(r)) for (const sel of Object.values(TS_PW)) { $(sel).value = ""; $(sel).placeholder = "leer = keins"; }
};
$("#tsConnect").onclick = async () => {
  const on = !$("#tsConnect").dataset.on;
  if (on) { const s = await tsSave(); if (failed(s)) { toast("Nicht gespeichert: " + s.error, false); return; } }
  await act($("#tsConnect"), api("/api/teamspeak/connect", { method: "POST", body: { on } }), on ? "Mit TeamSpeak verbunden" : "TeamSpeak getrennt", on ? "Verbinden ging nicht" : "Trennen ging nicht");
  loadTeamspeak();
};
$("#tsBox").addEventListener("toggle", loadTeamspeak);
onTab("settings", loadTeamspeak);
setInterval(() => { if ($("#tsBox").open && !$("#tab-settings").classList.contains("hidden")) loadTeamspeak(); }, 3000);
setInterval(() => {
  const d = state && state.teamspeak, card = $("#cTeamspeak");
  card.classList.toggle("hidden", !d || !(d.connected || d.connecting || d.error));
  if (!d) return;
  const text = d.error || (d.connected ? `Im Channel: ${d.channel || d.server}` : "verbindet …");
  card.classList.toggle("ok", d.connected && !d.error); card.classList.toggle("bad", !!d.error);
  card.querySelector("small").textContent = text; card.title = text;
}, 1500);

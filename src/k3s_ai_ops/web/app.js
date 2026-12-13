// Tableau de bord k3s-ai-ops : lit l'API de lecture du serveur et l'affiche.
// Aucune écriture, aucune ressource externe. Le contenu venu du serveur est posé
// en texte (textContent), jamais interprété comme du HTML.
"use strict";

const API = "ui/api/";
const AUDIT_LINES = 20;
const LABELS_HIDDEN = ["kubernetes.io/", "k3s.io/"];

const byId = (id) => document.getElementById(id);

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function pill(text, tone) {
  return el("span", tone ? `pill ${tone}` : "pill", text);
}

function show(target, ...nodes) {
  target.replaceChildren(...nodes.filter(Boolean));
}

function list(values, none) {
  return values && values.length ? values.join(", ") : none;
}

// --- appels ------------------------------------------------------------------

class ApiError extends Error {
  constructor(status, code, detail) {
    super(detail);
    this.status = status;
    this.code = code;
  }
}

async function get(path) {
  let response;
  try {
    response = await fetch(API + path, {
      headers: { accept: "application/json" },
      credentials: "same-origin",
      cache: "no-store",
    });
  } catch {
    throw new ApiError(0, "reseau", "Le serveur ne répond pas.");
  }
  let body = null;
  try {
    body = await response.json();
  } catch {
    body = null;
  }
  if (!response.ok) {
    const detail = body && typeof body.detail === "string" ? body.detail : null;
    throw new ApiError(response.status, (body && body.error) || "erreur", detail || reason(response.status));
  }
  return body;
}

function reason(status) {
  if (status === 401) return "Accès refusé : cette instance exige une identité.";
  if (status === 403) return "Accès refusé.";
  if (status === 429) return "Trop d'appels : réessayez dans un instant.";
  if (status === 421) return "Nom d'hôte non autorisé par le serveur (ALLOWED_HOSTS).";
  return `Le serveur a répondu ${status}.`;
}

function failure(error) {
  return el("p", "error", error instanceof ApiError ? error.message : "Affichage impossible.");
}

function partial(data) {
  if (!data || !data.truncated) return null;
  const detail = list(data.truncated_detail, "");
  return el("p", "partial", `Réponse partielle${detail ? ` : ${detail}` : ""}.`);
}

function table(headers, rows) {
  const wrapper = el("div", "scroll");
  const t = el("table");
  const head = el("tr");
  for (const h of headers) head.append(el("th", null, h));
  const thead = el("thead");
  thead.append(head);
  const tbody = el("tbody");
  for (const cells of rows) {
    const tr = el("tr");
    for (const cell of cells) {
      const td = el("td", cell && cell.className ? cell.className : null);
      const content = cell && cell.node ? cell.node : cell;
      if (content instanceof Node) td.append(content);
      else td.textContent = content === null || content === undefined || content === "" ? "—" : String(content);
      tr.append(td);
    }
    tbody.append(tr);
  }
  t.append(thead, tbody);
  wrapper.append(t);
  return wrapper;
}

const cell = (node, className) => ({ node, className });

// --- garde-fous ----------------------------------------------------------------

function rule(name, state, tone, text) {
  const box = el("div", "rule");
  const head = el("div", "rule-head");
  head.append(el("span", "rule-name", name), pill(state, tone));
  box.append(head, el("p", "rule-text", text));
  return box;
}

function renderGuardrails(g) {
  byId("version").textContent = `version ${g.version}`;
  byId("actor").textContent = `Identité : ${g.actor}`;
  const mode = byId("mode");
  mode.hidden = false;
  mode.textContent = g.read_only ? "Lecture seule" : "Écriture ouverte par MCP";
  mode.className = g.read_only ? "pill ok" : "pill warn";

  const rules = [
    g.read_only
      ? rule("Écriture dans le cluster", "Refusée", "ok", "Aucun namespace n'est ouvert à l'écriture (WRITE_NAMESPACES).")
      : rule(
          "Écriture dans le cluster",
          "Ouverte par MCP",
          "warn",
          `Après confirmation humaine, dans : ${list(g.write_namespaces, "aucun namespace")}.`,
        ),
    g.write_tools_exposed
      ? rule("Outils d'écriture", "Exposés par MCP", "warn", "Chaque outil rend un plan et un jeton ; rien n'est écrit sans confirmation.")
      : rule("Outils d'écriture", "Non exposés", "ok", "Le serveur MCP ne présente que les outils de lecture."),
    rule(
      "Ce tableau de bord",
      "Lecture seule",
      "ok",
      "Aucune route d'écriture et aucun log, quels que soient les autres réglages.",
    ),
    g.dry_run
      ? rule("Mode dry-run", "Actif", "ok", "Aucune écriture n'est exécutée, même confirmée (DRY_RUN).")
      : rule("Mode dry-run", "Inactif", null, "Une écriture confirmée serait exécutée, là où l'écriture est ouverte."),
    g.read_namespaces.length
      ? rule("Namespaces lisibles", "Liste fermée", "ok", `Seuls sont lus : ${g.read_namespaces.join(", ")} (READ_NAMESPACES).`)
      : rule("Namespaces lisibles", "Tous sauf interdits", null, "READ_NAMESPACES est vide : tout namespace non interdit est lisible."),
    g.deny_namespaces.length
      ? rule("Namespaces interdits", `${g.deny_namespaces.length} interdit(s)`, "ok", `Jamais lus ni écrits : ${g.deny_namespaces.join(", ")} (DENY_NAMESPACES).`)
      : rule("Namespaces interdits", "Aucun", "warn", "DENY_NAMESPACES est vide."),
    g.log_namespaces.length
      ? rule("Logs des pods", "Ouverts par MCP", "warn", `Lisibles par MCP, secrets masqués, dans : ${g.log_namespaces.join(", ")}. Jamais affichés ici.`)
      : rule("Logs des pods", "Fermés", "ok", "Aucun namespace n'ouvre ses logs (LOG_NAMESPACES)."),
    g.rate_limit_per_minute > 0
      ? rule("Débit par client", `${g.rate_limit_per_minute} / min`, "ok", "Au-delà, les appels sont refusés et tracés.")
      : rule("Débit par client", "Sans limite", "warn", "RATE_LIMIT_PER_MINUTE vaut 0."),
    rule(
      "Charge et taille des réponses",
      g.cache_ttl_seconds > 0 ? `Cache ${g.cache_ttl_seconds} s` : "Sans cache",
      g.cache_ttl_seconds > 0 ? "ok" : null,
      `Au plus ${g.max_items} objets par liste et ${g.max_response_bytes} octets par réponse.`,
    ),
    g.token_required
      ? rule("Accès", "Jeton exigé", "ok", accessText(g))
      : rule("Accès", "Sans jeton", g.trusted_user_header ? null : "warn", accessText(g)),
  ];
  show(byId("guardrails"), ...rules);
}

function accessText(g) {
  const who = g.trusted_user_header
    ? `Identité lue dans l'en-tête ${g.trusted_user_header}, posé par le proxy d'authentification.`
    : "Aucun en-tête d'identité déclaré : l'audit ne distingue pas les personnes.";
  return g.token_required ? `Jeton Bearer exigé hors des sondes. ${who}` : who;
}

// --- nœuds ---------------------------------------------------------------------

function renderNodes(data) {
  const nodes = data.nodes || [];
  const ready = nodes.filter((n) => n.ready).length;
  byId("nodes-summary").textContent = nodes.length ? `${ready} prêt(s) sur ${nodes.length}` : "";
  if (!nodes.length) return show(byId("nodes"), partial(data), el("p", "empty", "Aucun nœud rendu par le cluster."));
  const rows = nodes.map((n) => {
    const labels = Object.entries(n.labels || {})
      .filter(([key]) => !LABELS_HIDDEN.some((hidden) => key.includes(hidden)))
      .map(([key, value]) => `${key}=${value}`);
    const pressures = el("span");
    if (n.pressures && n.pressures.length) pressures.append(...n.pressures.map((p) => pill(p, "warn")));
    else pressures.textContent = "Aucune";
    return [
      cell(el("span", "mono", n.name), "nowrap"),
      cell(n.ready ? pill("Prêt", "ok") : pill("Non prêt", "bad")),
      cell(pressures),
      n.unschedulable ? "Non (cordonné)" : "Oui",
      n.cpu_allocatable,
      n.memory_allocatable,
      cell(el("span", "mono", list(labels, "—")), "wrap"),
    ];
  });
  show(
    byId("nodes"),
    partial(data),
    table(["Nœud", "État", "Pressions", "Planifiable", "CPU allouable", "Mémoire allouable", "Labels"], rows),
  );
}

// --- namespace -------------------------------------------------------------------

function finding(tone, severity, code, target, message, adviceLabel, advice) {
  const item = el("li", `finding ${tone}`);
  const head = el("div", "finding-head");
  head.append(pill(severity, tone), el("span", "finding-target", target), el("span", "finding-code", code));
  const adviceLine = el("p", "finding-advice");
  adviceLine.append(el("strong", null, `${adviceLabel} : `), document.createTextNode(advice));
  item.append(head, el("p", null, message), adviceLine);
  return item;
}

function renderDiagnostic(data) {
  const findings = data.findings || [];
  const critical = findings.filter((f) => f.severity === "critique").length;
  byId("diagnostic-summary").textContent =
    `${data.pods} pod(s) · ` + (findings.length ? `${findings.length} constat(s), dont ${critical} critique(s)` : "aucune panne détectée");
  const nodes = [partial(data)];
  if (findings.length) {
    const items = el("ul", "findings");
    for (const f of findings) {
      const tone = f.severity === "critique" ? "bad" : "warn";
      items.append(finding(tone, f.severity, f.code, f.target, f.message, "Recommandation", f.suggestion));
    }
    nodes.push(items);
  } else {
    nodes.push(el("p", "empty", "Aucune panne détectée dans ce namespace ni sur les nœuds."));
  }
  const events = data.warning_events || [];
  if (events.length) {
    nodes.push(el("p", "subtitle", "Événements d'alerte les plus fréquents"));
    nodes.push(
      table(
        ["Motif", "Objet", "Message", "Occurrences"],
        events.map((e) => [cell(el("span", "mono", e.reason), "nowrap"), cell(el("span", "mono", e.object), "nowrap"), cell(el("span", null, e.message), "wrap"), e.count]),
      ),
    );
  }
  show(byId("diagnostic"), ...nodes);
}

function renderSecurity(data) {
  const issues = data.issues || [];
  const summary = data.summary || {};
  byId("security-summary").textContent = issues.length
    ? Object.entries(summary)
        .map(([severity, count]) => `${count} de gravité ${severity}`)
        .join(" · ")
    : "aucun constat";
  if (!issues.length) return show(byId("security"), partial(data), el("p", "empty", "Aucun défaut de posture relevé."));
  const items = el("ul", "findings");
  for (const i of issues) {
    const tone = i.severity === "élevée" ? "bad" : "warn";
    items.append(finding(tone, i.severity, i.code, i.target, i.message, "Correction", i.fix));
  }
  show(byId("security"), partial(data), items);
}

function quantities(values) {
  const parts = Object.entries(values || {})
    .filter(([, value]) => value !== null && value !== undefined && value !== "")
    .map(([key, value]) => `${key} ${value}`);
  return parts.length ? parts.join(" · ") : "—";
}

function renderResources(data) {
  const recs = data.recommendations || [];
  const proposed = recs.filter((r) => r.proposed).length;
  byId("resources-summary").textContent = recs.length ? `${proposed} proposition(s) pour ${recs.length} conteneur(s)` : "";
  if (!recs.length) return show(byId("resources"), partial(data), el("p", "empty", "Aucune charge dans ce namespace."));
  const rows = recs.map((r) => {
    const current = r.current || {};
    const observed = r.observed
      ? `CPU ${r.observed.cpu_peak} · mémoire ${r.observed.memory_peak} (${r.observed.source})`
      : "—";
    return [
      cell(el("span", "mono", `${r.kind}/${r.name} · ${r.container}`), "nowrap"),
      r.replicas,
      cell(el("span", "mono", `requests ${quantities(current.requests)} ; limits ${quantities(current.limits)}`), "wrap"),
      observed,
      cell(el("span", "mono", r.proposed ? quantities(r.proposed) : "—")),
      r.confidence ? cell(pill(r.confidence, r.confidence === "faible" ? "warn" : "info")) : "—",
      cell(el("span", null, r.reason), "wrap"),
    ];
  });
  show(
    byId("resources"),
    partial(data),
    table(["Charge · conteneur", "Réplicas", "Actuel", "Pic observé", "Proposé", "Confiance", "Motif"], rows),
  );
}

const PANELS = [
  ["diagnostic", renderDiagnostic],
  ["security", renderSecurity],
  ["resources", renderResources],
];

async function loadNamespace(namespace) {
  for (const [name] of PANELS) {
    byId(`${name}-summary`).textContent = "";
    show(byId(name), el("p", "empty", "Lecture en cours…"));
  }
  // L'une après l'autre : les trois lectures partagent alors le cache court du serveur.
  for (const [name, render] of PANELS) {
    try {
      render(await get(`namespaces/${encodeURIComponent(namespace)}/${name}`));
    } catch (error) {
      show(byId(name), failure(error));
    }
  }
}

async function loadNamespaces() {
  const select = byId("namespace");
  let wanted = select.value;
  try {
    wanted = decodeURIComponent(location.hash.slice(1)) || wanted;
  } catch {
    // ancre illisible : on garde le choix courant
  }
  let data;
  try {
    data = await get("namespaces");
  } catch (error) {
    select.disabled = true;
    for (const [name] of PANELS) show(byId(name), failure(error));
    return null;
  }
  const names = data.namespaces || [];
  show(select, ...names.map((name) => el("option", null, name)));
  select.disabled = !names.length;
  if (!names.length) {
    for (const [name] of PANELS) show(byId(name), el("p", "empty", "Aucun namespace lisible avec cette configuration."));
    return null;
  }
  select.value = names.includes(wanted) ? wanted : names[0];
  return select.value;
}

// --- journal d'audit -------------------------------------------------------------

const OUTCOME_TONES = { ok: "ok", refuse: "bad", erreur: "bad", planifie: "info", dry_run: "info" };

function renderAudit(data) {
  const entries = (data.entries || []).slice().reverse();
  if (!entries.length) return show(byId("audit"), el("p", "empty", "Aucun appel enregistré."));
  const rows = entries.map((e) => {
    const args = Object.entries(e.args || {}).filter(([, value]) => value !== null);
    return [
      cell(el("span", "mono", String(e.ts || "").replace("T", " ").slice(0, 19)), "nowrap"),
      cell(el("span", null, e.actor), "nowrap"),
      cell(el("span", "mono", e.tool), "nowrap"),
      e.level,
      cell(pill(e.outcome, OUTCOME_TONES[e.outcome])),
      cell(el("span", "mono", args.length ? JSON.stringify(Object.fromEntries(args)) : "—"), "wrap"),
      cell(el("span", null, e.detail || "—"), "wrap"),
    ];
  });
  show(byId("audit"), partial(data), table(["Heure (UTC)", "Acteur", "Outil", "Niveau", "Issue", "Arguments", "Détail"], rows));
}

async function loadAudit() {
  try {
    renderAudit(await get(`audit?limit=${AUDIT_LINES}`));
  } catch (error) {
    show(byId("audit"), failure(error));
  }
}

// --- page ------------------------------------------------------------------------

async function section(target, path, render) {
  try {
    render(await get(path));
  } catch (error) {
    show(byId(target), failure(error));
    return error;
  }
  return null;
}

async function loadAll() {
  const refresh = byId("refresh");
  const notice = byId("notice");
  refresh.disabled = true;
  notice.hidden = true;
  const error = await section("guardrails", "guardrails", renderGuardrails);
  if (error && (error.status === 401 || error.status === 0)) {
    notice.textContent = error.message;
    notice.hidden = false;
  }
  await section("nodes", "nodes", renderNodes);
  const namespace = await loadNamespaces();
  if (namespace) await loadNamespace(namespace);
  await loadAudit(); // en dernier : le journal montre aussi les lectures qui précèdent
  refresh.disabled = false;
}

byId("namespace").addEventListener("change", async (event) => {
  const namespace = event.target.value;
  history.replaceState(null, "", `#${encodeURIComponent(namespace)}`);
  await loadNamespace(namespace);
  await loadAudit();
});
byId("refresh").addEventListener("click", loadAll);
loadAll();

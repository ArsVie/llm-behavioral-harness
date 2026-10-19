/* Harness observability front-end. Vanilla JS, no build step.
   Everything renders from /api/* payloads; the only state kept here is the
   selected run, the newest event cursor and the open inspector. */

const state = {
  runs: [],
  runId: null,
  detail: null,
  cursor: 0,
  events: [],
  source: null,
  //: "ledger" | "surface" — the ledger of calls, or one call's messages.
  view: "ledger",
  //: The call the fine-grained views are about; null follows the newest.
  focus: null,
  // `?nostream=1` renders one static frame: no EventSource, so the page
  // reaches network idle (headless capture, tests, no-SSE environments).
  // `?run=<path>&call=<id>` deep-links a run and opens one call's inspector.
  streaming: typeof EventSource !== "undefined"
    && new URLSearchParams(window.location.search).get("nostream") !== "1",
};

const LINKED = new URLSearchParams(window.location.search);

const $ = (id) => document.getElementById(id);

/* ------------------------------------------------------------- utilities */
function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined && text !== null) node.textContent = String(text);
  return node;
}

function fmtTokens(value) {
  if (value === null || value === undefined) return "n/a";
  const n = Number(value);
  if (!Number.isFinite(n)) return "n/a";
  if (Math.abs(n) < 1000) return String(Math.round(n));
  if (Math.abs(n) < 1e6) return `${(n / 1e3).toFixed(n < 1e4 ? 1 : 0)}K`;
  return `${(n / 1e6).toFixed(2)}M`;
}

// "~" says "estimate"; a part with no price on record says "n/a" and nothing else.
function fmtEstimate(value) {
  return value === null || value === undefined ? "n/a" : `~${fmtTokens(value)}`;
}

function fmtPct(value) {
  return value === null || value === undefined ? "n/a" : `${Number(value).toFixed(1)}%`;
}

async function getJSON(url) {
  const response = await fetch(url, { cache: "no-store" });
  if (!response.ok) throw new Error(`${response.status} ${url}`);
  return response.json();
}

function setStat(id, value, stateName, foot) {
  const card = $(id);
  card.querySelector(".stat-value").textContent = value;
  card.querySelector(".stat-foot").textContent = foot || "";
  card.dataset.state = stateName || "";
}

/* Dollars small enough that two decimals round them to zero keep four
   decimals: a spend of a tenth of a cent reads as $0.0013, not $0.00. */
function fmtMoney(value) {
  if (value === null || value === undefined) return "n/a";
  const n = Number(value);
  if (!Number.isFinite(n)) return "n/a";
  if (n === 0) return "$0";
  if (n < 0.01) return `$${Number(n.toFixed(4))}`;
  if (n < 1) return `$${n.toFixed(3)}`;
  return `$${n.toFixed(2)}`;
}

/* ---------------------------------------------------------------- header */
function renderRuns(payload) {
  state.runs = payload.runs;
  const picker = $("run-picker");
  picker.replaceChildren();
  if (payload.runs.length === 0) {
    picker.append(el("option", null, "no deployed run found"));
    return;
  }
  for (const run of payload.runs) {
    // The label alone: the closed select is a pill, and a count cut off
    // mid-digit reads as a rendering fault. It rides in the tooltip.
    const option = el("option", null, run.label);
    // "live" keys off the PROCESS that serves the database, not the last
    // write: a quiet bot still has a pid behind it, and telling the reader
    // "idle" while its process is up reads as dead. Write freshness is the
    // chip's job (live / running, quiet / process gone) once the run is open.
    option.title = `${run.process_up ? "live" : "idle"} · `
      + `${run.deployed || "probe"} · ${run.calls} calls`;
    picker.append(option);
  }
  const hidden = (payload.total || 0) - (payload.deployed || 0);
  const scripts = [...new Set(
    payload.runs.map((run) => run.deployed_by).filter(Boolean))];
  const line = $("root-line");
  line.textContent = `${payload.deployed} deployed run${payload.deployed === 1 ? "" : "s"}`
    + (hidden > 0 ? ` · ${hidden} hidden` : "");
  // "deployed" and "hidden" without their objects say nothing: name both, and
  // the launcher scripts that do the deploying.
  line.title = `${payload.total} databases under ${payload.root}`
    + (scripts.length ? `; deployed by ${scripts.join(", ")}` : "")
    + (hidden > 0
      ? ` | ${hidden} probe/experiment runs hidden, tick "probe runs" to list them`
      : "");
}

/* The database has not been written to since this moment. Held as a local
   instant rather than the server's `idle_s`, so the age ticks on its own and
   survives a clock that disagrees with the server's. */
/* window_s = seconds of quiet after which a run is no longer "live"; the
   server sends db.ACTIVE_WINDOW_S with the summary, so the two never drift. */
const liveness = { anchor: 0, processUp: false, pid: null, window_s: null };

function ageText(seconds) {
  if (seconds < 60) return `wrote ${Math.max(0, Math.round(seconds))}s ago`;
  if (seconds < 5400) return `wrote ${Math.round(seconds / 60)}m ago`;
  return `wrote ${(seconds / 3600).toFixed(1)}h ago`;
}

/* A clock: the age counts up every second, not only when a new call lands. */
function tickLiveness() {
  if (!liveness.anchor) return;
  const chip = $("liveness");
  const idle = (Date.now() - liveness.anchor) / 1000;
  const wrote = ageText(idle);
  if (idle <= liveness.window_s && liveness.processUp) {
    chip.dataset.state = "live";
    chip.textContent = `live · ${wrote}`;
  } else if (liveness.processUp) {
    chip.dataset.state = "idle";
    chip.textContent = `running, quiet · ${wrote}`;
  } else {
    chip.dataset.state = "stale";
    chip.textContent = `process gone · ${wrote}`;
  }
  chip.title = liveness.processUp
    ? `pid ${liveness.pid} is running; the database is opened read-only`
    : "no live_companion process serves this database";
}

setInterval(tickLiveness, 1000);

function renderHeader(detail) {
  const summary = detail.summary;
  liveness.anchor = Date.now() - (Number(summary.idle_s) || 0) * 1000;
  liveness.processUp = Boolean(summary.process_up);
  liveness.pid = summary.pid;
  liveness.window_s = Number(summary.active_window_s);
  tickLiveness();
  // No wall clock here: the reader has one, and the run's own times are on
  // every event and call row already. What the header owes is the DAY, which
  // is a counter into the run and appears nowhere else.
  const clock = detail.clock;
  const day = clock.virtual_day === null || clock.virtual_day === undefined ? "?" : clock.virtual_day;
  $("day-chip").textContent = `day ${day}`;
  $("day-chip").title = "the run's own day counter; its last action was at "
    + `${clock.real_now || "unknown"} (${clock.tz || "timezone unknown"})`;
  // "deepseek/deepseek-v4-flash" names one model; the leading segment is the
  // provider route, which the chip is not about.
  const model = String(summary.model || "");
  $("model-chip").textContent = model ? model.slice(model.lastIndexOf("/") + 1)
    : "model unknown";
  $("model-chip").title = model || "model unknown";
}

/* ------------------------------------------------------------- statsline */
function renderStats(detail) {
  const usage = detail.usage.totals;
  // Rows written before the usage reconciliation store miss=0, which would
  // read as a 100% cache hit; the prompt-denominated share is the truth there.
  const mismatched = usage.ledger_mismatch_calls > 0;
  const hit = mismatched ? usage.prompt_hit_pct : usage.cache_hit_pct;

  // What the run has actually cost, at the tiered rates in harness/pricing.py
  // (cached input, fresh input and output are billed at three prices). An
  // unpriced call is a model with no rate entry, so say so instead of
  // quietly reporting a total that is missing calls.
  const unpriced = usage.unpriced_calls || 0;
  // The bill and the cache hit are one fact read twice: the hit is WHY the
  // bill is what it is, and the saving is only what the bill would otherwise
  // have been. One tile, with the figures it is derived from in the tooltip.
  setStat("stat-spend", `${fmtMoney(usage.cost_usd)} · ${fmtPct(hit)}`,
    hit !== null && hit >= 60 ? "good" : (hit !== null && hit < 30 ? "warn" : ""),
    unpriced ? `${unpriced} unpriced`
      : `${fmtTokens(usage.cached_tokens)} of ${fmtTokens(usage.prompt_tokens)} cached`);
  $("stat-spend").title = "tiered spend: cached input + fresh input + output, "
    + "at the $/1M rates in harness/pricing.py. The prefix cache took it from "
    + `${fmtMoney(usage.uncached_cost_usd)} to ${fmtMoney(usage.cost_usd)}, `
    + `a ${fmtMoney(usage.savings_usd)} saving. Hit rate is `
    + (mismatched
      ? `cached ÷ prompt (${usage.ledger_mismatch_calls} row(s) store a miss count that does not sum to their prompt total)`
      : "provider-reported cached ÷ (cached + fresh)")
    + `: ${fmtTokens(usage.cached_tokens)} of ${fmtTokens(usage.prompt_tokens)} `
    + `prompt tokens over ${usage.calls} calls, ${usage.completion_tokens} out`
    + (unpriced ? ` | ${unpriced} call(s) have no rate for their model` : "");

  // Calls and turns count the same activity at two grains — a turn costs
  // several calls — so they belong in one tile rather than two that invite
  // being read as unrelated totals; "messages" is the rows the run's messages
  // table holds, the same rows the stream lists under kind "message".
  setStat("stat-calls", String(usage.calls), "",
    `${detail.counters.conversation_turns} turns · ${detail.counters.messages} messages`);
  $("stat-calls").title = "model calls on the ledger below; a single "
    + "conversation turn can spend several of them (decide legs, then the reply)";
  // "events" is the state_events table — the engine's own log — NOT the whole
  // Event flow card below, which mixes every kind. Name the rows they are.
  setStat("stat-events", String(detail.counters.state_events), "", "state rows");
  $("stat-events").title = "rows in the run's state_events table | the engine's "
    + "own log (day rollovers, boundary checks, settles, cache and parse notes); "
    + "the Event flow card below adds messages, calls, steers, decisions and more";
  const checks = detail.checks;
  const codes = checks.findings.map((finding) => finding.code);
  setStat("stat-checks",
    checks.counts.error ? `${checks.counts.error} error` : `${checks.counts.warn} warn`,
    checks.counts.error ? "bad" : (checks.counts.warn ? "warn" : "good"),
    codes.join(" · "));
  // Say what the number is made of, so a bare "2 warn" is never a mystery.
  $("stat-checks").title = codes.length
    ? `click to read the full verdicts: ${codes.join(", ")}`
    : "click to read: all clear";
}

/* ---------------------------------------------------------------- context */
function renderContext(payload) {
  const ring = $("ring-fill");
  const circumference = 2 * Math.PI * 16;
  if (!payload.available) {
    $("ring-percent").textContent = "n/a";
    ring.setAttribute("stroke-dasharray", `0 ${circumference}`);
    $("pressure-line").textContent = payload.reason || "context unavailable";
    $("pressure-sub").textContent = "";
    // No composition, no provenance: clear the tooltips with the figures.
    $("pressure-line").title = "";
    $("pressure-sub").title = "";
    document.querySelector(".ring").title = "";
    $("context-bar").replaceChildren();
    $("context-legend").replaceChildren();
    $("system-parts").replaceChildren(el("li", "empty", "n/a"));
    $("tool-list").replaceChildren(el("li", "empty", "n/a"));
    $("surface").replaceChildren();
    $("surface-foot").hidden = true;
    return;
  }

  const pressure = payload.pressure;
  const used = pressure.provider_prompt_tokens || 0;
  const window = payload.context_window || 1;
  const percent = Math.min(100, (used / window) * 100);
  $("ring-percent").textContent = `${(used / window * 100).toFixed(1)}%`;
  ring.setAttribute("stroke-dasharray", `${circumference * percent / 100} ${circumference}`);
  $("pressure-line").textContent =
    `${fmtTokens(used)} / ${fmtTokens(window)} tokens on the model`;
  // The window is the server's assumption, not the model's spec: say which,
  // with the flag that sets it, so "1.00M" never reads as a model fact.
  const windowNote = `window ${fmtTokens(window)} = the server's --context-window `
    + "assumption; the model's own capacity is not on file";
  $("pressure-line").title = windowNote;
  document.querySelector(".ring").title = windowNote;
  const anchor = payload.anchor;
  // "provider-anchored" alone is jargon; the numbers behind it are the point:
  // the heuristic estimate, the scale, and the provider's own prompt total.
  $("pressure-sub").title = (anchor.kind === "none"
    ? "no provider usage on this row: the prices are the heuristic estimate alone (~)"
    : `~ = heuristic estimate, scaled ×${anchor.scale} to the provider's own `
      + `${anchor.provider_tokens.toLocaleString()} prompt tokens `
      + `(estimate ${anchor.heuristic_tokens.toLocaleString()})`)
    + (pressure.ledger_ok ? ""
      : " · fresh = prompt − cached, derived because the row's split did not sum");
  $("pressure-sub").textContent =
    `${fmtTokens(pressure.cached_tokens)} cached · ${fmtTokens(pressure.fresh_tokens)} fresh`
    + ` · ${fmtTokens(pressure.completion_tokens)} out`
    + ` · ${anchor.kind === "none" ? "heuristic prices" : "provider-anchored"}`
    + (pressure.ledger_ok ? "" : " · fresh derived from the prompt total");

  const bar = $("context-bar");
  bar.replaceChildren();
  const legend = $("context-legend");
  legend.replaceChildren();
  // The system prompt, the tool schemas, then the conversation split by what
  // each message is: day plans, state cards, his messages, her replies…
  // A segment holding a part with no price on record (a tool menu this build
  // does not hold) carries no number: it shows "n/a" and takes no width in the
  // bar, because a guessed width would read as a measured share.
  const segments = payload.composition;
  const total = segments.reduce((sum, seg) => sum + (seg.tokens || 0), 0) || 1;
  for (const seg of segments) {
    const price = seg.tokens ?? null;
    const color = `seg-${seg.key}`;
    const segment = el("span", color);
    segment.style.width = `${price === null ? 0 : price / total * 100}%`;
    segment.title = price === null
      ? `${seg.label}: price unknown`
      : `${seg.label} (${seg.count}): ${price} tokens`
        + (seg.share_pct == null ? "" : ` · ${seg.share_pct}% of the prompt`);
    bar.append(segment);
    // One row per part, as Claude Code lists it: colour, name, tokens, share.
    const row = el("li");
    row.append(el("span", `swatch ${color}`),
      el("span", "ctx-name", seg.label),
      el("span", "ctx-tokens", fmtEstimate(price)),
      el("span", "ctx-pct", price === null ? "" : `${(price / total * 100).toFixed(1)}%`));
    row.title = segment.title;
    legend.append(row);
  }

  // A system block is prose, and a clipped first line inside a tooltip is not
  // a way to read prose. The row names the block; clicking it opens the whole
  // text, the same way a surface node does.
  const parts = $("system-parts");
  parts.replaceChildren();
  payload.system_parts.forEach((part, index) => {
    const row = el("li", "clickable");
    const left = el("span", "name");
    left.append(el("b", "fixed", part.kind), el("span", "preview", part.label));
    row.append(left, el("span", "tokens", fmtEstimate(part.priced_tokens)));
    row.title = "click to read the whole block";
    row.addEventListener("click", () => {
      const { text, preview, ...rest } = part;
      showRawPayload(`system block #${index + 1} · ${part.kind}`,
        { ...rest, content: text || preview || "" });
    });
    parts.append(row);
  });
  if (payload.system_parts.length === 0) parts.append(el("li", "empty", "empty system prompt"));

  $("tools-source").textContent = payload.tools_source;
  const tools = $("tool-list");
  tools.replaceChildren();
  for (const tool of payload.tools) {
    // A section titled "Tool schemas" that shows names and prices only is the
    // title lying: the schema is what the call actually sent, so the row
    // opens it the same way a system block opens its text. A row with no
    // recorded body says so instead of pretending.
    const row = el("li", tool.schema ? "clickable" : null);
    row.append(el("span", "name", tool.name),
      el("span", "tokens", fmtEstimate(tool.tokens)));
    if (tool.schema) {
      row.title = "click to read the full schema";
      const schema = tool.schema.function || tool.schema;
      row.addEventListener("click", () => showRawPayload(
        `tool schema · ${schema.name || tool.name}`, schema));
    } else if (tool.tokens === null) {
      row.title = "no schema body on record for this tool";
    }
    tools.append(row);
  }
  if (payload.tools.length === 0) tools.append(el("li", "empty", "none on this call"));

  const surface = $("surface");
  surface.replaceChildren();
  const states = { cached: 0, partial: 0, fresh: 0 };
  for (const node of payload.surface) states[node.state] = (states[node.state] || 0) + 1;
  $("surface-foot").hidden = payload.surface.length === 0;
  const foot = [`${payload.surface.length} messages`, `${states.cached} cached`];
  if (states.partial) foot.push(`${states.partial} partial`);
  foot.push(`${states.fresh} fresh`);
  $("surface-foot").textContent = foot.join(" · ");
  // The marks answer "what did this call pay from cache", read off the
  // provider's own split; only a call with no usage numbers falls back to
  // the byte walk against the call before, and the foot says so.
  const byBytes = Boolean(payload.prefix) && payload.prefix.source === "bytes";
  $("surface-foot").title = byBytes
    ? "no usage numbers on this call: marks show byte-identity with the call before"
    : `the provider's own split: ${payload.prefix && payload.prefix.fresh_tokens} tokens billed fresh`;
  // Newest first, like the ledger: the message that made this call is the
  // one you came to read, not the persona prompt at #0.
  for (const node of [...payload.surface].reverse()) {
    const row = el("li");
    row.dataset.index = String(node.index);
    const name = el("span", "name");
    name.append(el("span", `role role-${node.role}`, node.role),
      el("b", "fixed", `#${node.index} ${node.label}`),
      el("span", "preview", node.preview));
    const right = el("span", "name");
    // The mark follows the provider's own cached/fresh split (the press
    // tile's numbers), not the byte walk: "partial" is the message the
    // block boundary cuts. Without usage numbers the byte story is the
    // only one, and the titles say which is shown.
    const state = node.state || "fresh";
    const mark = el("span", state,
      state === "cached" ? "cached prefix" : state === "partial" ? "partial" : "fresh");
    const byBytes = Boolean(payload.prefix) && payload.prefix.source === "bytes";
    if (byBytes) {
      mark.title = state === "cached"
        ? "byte-identical to the call before (this call recorded no usage numbers)"
        : "not byte-identical to the call before";
    } else {
      mark.title = state === "cached"
        ? "inside the provider's cached prefix"
        : state === "partial"
          ? "the provider's cache boundary cuts this message: its head was cached, its tail billed fresh"
          : "billed fresh";
    }
    right.append(mark, el("span", "tokens", fmtEstimate(node.priced_tokens)));
    row.append(name, right);
    row.addEventListener("click", () => showRawPayload(`surface node #${node.index}`, node));
    surface.append(row);
  }
}

/* ------------------------------------------------------------------ calls */
function renderCalls(calls, selectedId) {
  const body = $("calls-table").querySelector("tbody");
  body.replaceChildren();
  if (!calls.length) {
    const row = el("tr");
    const cell = el("td", "empty", "no calls yet");
    cell.colSpan = 9;
    row.append(cell);
    body.append(row);
    return;
  }
  for (const call of [...calls].reverse()) {
    const row = el("tr");
    row.dataset.call = String(call.id);
    if (call.id === selectedId) row.dataset.selected = "true";
    const leg = el("span", `tag ${String(call.role).startsWith("chat") ? "tag-chat" : "tag-decide"}`,
      call.role);
    const hitClass = call.cache_hit_pct !== null && call.cache_hit_pct >= 60 ? "ok" : "";
    // Date AND clock, exactly like a stream row: a bare clock repeats every
    // day of a multi-day run (calls #1 and #15 both read 00:00:00).
    const when = call.real
      ? `${call.real.slice(5, 10)} ${call.real.slice(11, 19)}`
      : `d${call.day} t${Number(call.t_h).toFixed(2)}`;
    const whenCell = el("td", "when", when);
    whenCell.title = call.real ? call.real.replace("T", " ")
      : `day ${call.day} · t_h ${call.t_h}`;
    row.append(
      el("td", null, `#${call.id}`),
      whenCell,
      (() => {
        const cell = el("td", "leg");
        cell.append(leg);
        // The lane rides the hover, not a second line: the tag alone names
        // the call's leg.
        if (call.lane) cell.title = call.lane;
        return cell;
      })(),
      el("td", null, fmtTokens(call.prompt_tokens)),
      el("td", null, fmtTokens(call.cached_tokens)),
      el("td", hitClass, fmtPct(call.cache_hit_pct)),
      el("td", null, fmtPct(call.prefix_share_pct)),
      el("td", null, fmtTokens(call.completion_tokens)),
      (() => {
        // The server classifies the verdict; the styling and short form key
        // off its code, never off the sentence's wording.
        const code = call.verdict_code || "";
        const text = call.verdict || (call.system_stable === false ? "stable prefix changed" : "");
        // The column is narrow on a half-width card: an expiry shows as its
        // idle gap ("idle 8.0h"), the whole verdict rides the hover.
        const expired = code === "cache_expired";
        const quiet = expired || code === "fork_not_cached";
        const cell = el("td", quiet ? "note expired" : "note",
          expired ? `idle ${(call.verdict_idle_h ?? 0).toFixed(1)}h` : text);
        if (text) cell.title = text;
        return cell;
      })(),
    );
    // Reading the call is what a row click is for; the neighbouring cards
    // follow it, so the other zooms land on the same request.
    row.addEventListener("click", () => { focusCall(call.id); openEnvelope(call.id); });
    body.append(row);
  }
  renderLedgerFoot();
}

/* A dump with no call row is a real thing — an earlier run, or the bounded
   re-ask, which goes on the wire but records nothing in llm_calls. */
function renderLedgerFoot() {
  const orphans = wireState.files.filter((file) => !file.call_id).length;
  const foot = $("ledger-foot");
  foot.hidden = false;
  foot.textContent = `${callsList().length} calls · click one to read what the model saw`
    + (orphans ? ` · ${orphans} of ${wireState.files.length} wire dumps have no call row`
      : "");
  foot.title = orphans
    ? "an unmatched dump is an earlier run, or the bounded re-ask: it goes on "
      + "the wire but records no llm_calls row of its own"
    : "";
}

/* ------------------------------------------------------------ granularity */
/* The ledger, the ordered surface and the bytes are the SAME calls at three
   resolutions, so they are one card with one focused call between them rather
   than three cards repeating each other's subject. The context card beside it
   reads that same focus: both cards are always about one request. */
function callsList() {
  return (state.detail && state.detail.calls) || [];
}

function focusedCall() {
  const calls = callsList();
  if (!calls.length) return null;
  if (state.focus === null) return calls[calls.length - 1];
  return calls.find((call) => call.id === state.focus) || calls[calls.length - 1];
}

function setView(view) {
  state.view = view;
  for (const button of document.querySelectorAll("#viewswitch .vbtn")) {
    button.setAttribute("aria-pressed", String(button.dataset.view === view));
  }
  for (const name of ["ledger", "surface"]) {
    $(`view-${name}`).hidden = name !== view;
  }
  renderFocus();
}

/* Point both cards at whatever `state.focus` now names. */
function applyFocus() {
  renderFocus();
  loadFocusContext();
  renderCalls(callsList(), focusedCall() && focusedCall().id);
}

function focusCall(callId, view) {
  const calls = callsList();
  const newest = calls.length ? calls[calls.length - 1].id : null;
  state.focus = callId === newest ? null : callId;
  if (view) setView(view);
  applyFocus();
}

/* No picker of its own: the ledger IS the picker, and every view that shows
   one call says which one. */
function renderFocus() {
  const call = focusedCall();
  const name = call ? `call #${call.id} · ${call.role}` : "no calls yet";
  $("context-call").textContent = name;
  $("surface-note").textContent = call
    ? `${name} | every message it carried, newest → oldest` : name;
}

async function loadFocusContext() {
  const call = focusedCall();
  if (!call) return;
  const payload = await getJSON(
    `/api/run/context?id=${encodeURIComponent(state.runId)}&call=${call.id}`);
  renderContext(payload);
}

/* ------------------------------------------------------------------- flow */
let flowBuffer = [];

/* A mechanism row that repeats tells you nothing the first one did not: the
   same check firing four times is ONE fact. Collapsing runs is what makes the
   rows that do not repeat -- a verdict, a close, a refusal -- findable. */
function collapseRuns(events) {
  const runs = [];
  for (const event of events) {
    const last = runs[runs.length - 1];
    const key = `${event.kind}|${event.label}|${event.detail || ""}`;
    if (last && last.key === key) { last.count += 1; last.event = event; }
    else runs.push({ key, count: 1, event });
  }
  return runs;
}

/* Decision details arrive as a Python repr: {'initiate': True, ...}. The
   verdict is the reason the row is interesting, so it is read out of the
   string and shown as fields instead of one quoted blob. */
function verdictChips(detail) {
  const chips = [];
  const pattern = /'([a-z_]+)':\s*('([^']*)'|True|False|None|-?\d+(?:\.\d+)?)/g;
  let match;
  while ((match = pattern.exec(detail || "")) !== null) {
    let value = match[3] !== undefined ? match[3] : match[2];
    if (value === "True") value = "yes";
    if (value === "False") value = "no";
    if (value === "None") continue;
    if (value.length > 44) value = `${value.slice(0, 42)}…`;
    chips.push(`${match[1]}=${value}`);
  }
  return chips;
}

/* One row of flow as a card: the vertical stream's row anatomy (stamp,
   kind, label, chips, detail) stood on the other axis, newest at the right
   edge where the tail lands. */
function flowCard(event, count) {
  const card = el("article", "flow-slide");
  card.dataset.severity = event.severity;
  card.dataset.seq = String(event.seq);
  // The kind drives the card's badge colour (see the legend), aligned in the
  // right of the head so the stamp column reads straight down the strip.
  card.dataset.kind = event.kind;
  if (count > 1) card.dataset.grouped = "1";
  card.tabIndex = 0;
  // The date is part of the card: a bare clock repeats every day of a run,
  // and an unanchored run stamps "d2 t50.00" rather than a clock at all.
  const stamp = el("time", null, event.stamp);
  stamp.title = `day ${event.day} · t_h ${event.t_h}` + (event.real ? ` · ${event.real}` : "");
  const when = el("div", "flow-when");
  when.append(stamp, el("span", "kind", event.kind));
  const label = el("div", "flow-label", event.label);
  if (count > 1) label.append(el("span", "repeat", `×${count}`));
  const raw = event.raw || {};
  const chips = el("div", "flow-chips");
  // The agenda item the card is about, where the row has one: "decision" and
  // the call it made are otherwise only distinguishable by their detail text.
  if (raw.event_label) chips.append(el("span", "chip-item", String(raw.event_label)));
  if (event.kind === "decision") {
    // Two chips, no more: the strip card is one line, and the drawer holds
    // the whole verdict for reading.
    for (const chip of verdictChips(event.detail).slice(0, 2)) {
      chips.append(el("span", "chip-verdict", chip));
    }
  }
  card.append(when, label);
  if (chips.childElementCount) card.append(chips);
  card.append(el("div", "flow-detail", event.detail || ""));
  card.addEventListener("click", () => showRawPayload(`${event.kind} · ${event.label}`, event.raw));
  return card;
}

/* A slim gutter between the cards where the virtual day turns. */
function flowNodes(events) {
  const nodes = [];
  let day = null;
  for (const run of collapseRuns(events)) {
    const event = run.event;
    if (event.day !== day) {
      day = event.day;
      const marker = el("div", "flow-day");
      marker.append(el("strong", null, `day ${day}`),
        el("span", null, event.real ? event.real.slice(5, 10) : ""));
      nodes.push(marker);
    }
    nodes.push(flowCard(event, run.count));
  }
  return nodes;
}

/* Kinds the reader has switched off. Thirty bookkeeping rows can bury the
   three that decided something, so the legend is also the filter. */
const hiddenKinds = new Set();

function renderKindLegend(events) {
  const counts = new Map();
  for (const event of events) {
    counts.set(event.kind, (counts.get(event.kind) || 0) + 1);
  }
  const bar = $("kind-legend");
  bar.replaceChildren();
  for (const [kind, n] of [...counts].sort((a, b) => b[1] - a[1])) {
    const toggle = el("button", "kind-toggle");
    toggle.type = "button";
    toggle.dataset.kind = kind;
    if (hiddenKinds.has(kind)) toggle.dataset.off = "1";
    toggle.append(el("span", "sq"), el("span", null, kind), el("span", "n", n));
    toggle.title = hiddenKinds.has(kind)
      ? `${kind} rows are hidden | click to show them`
      : `${n} ${kind} row(s) | click to hide them`;
    toggle.addEventListener("click", () => {
      if (hiddenKinds.has(kind)) hiddenKinds.delete(kind);
      else hiddenKinds.add(kind);
      renderFlow([], false);
    });
    bar.append(toggle);
  }
}

/* The strip is the run's story left to right; the follow rule is the old
   vertical stream's, on the other axis: follow the tail only when the
   reader was already at the edge they were reading toward. */
function renderFlow(events, replace) {
  const track = $("flow-track");
  if (replace) flowBuffer = [];
  flowBuffer = flowBuffer.concat(events);
  if (flowBuffer.length > 400) flowBuffer = flowBuffer.slice(-400);
  renderKindLegend(flowBuffer);
  const shown = flowBuffer.filter((event) => !hiddenKinds.has(event.kind));
  const atEdge = track.scrollWidth - track.scrollLeft - track.clientWidth < 40;
  track.replaceChildren();
  for (const node of flowNodes(shown)) track.append(node);
  if (!shown.length) {
    track.append(el("p", "flow-empty",
      hiddenKinds.size ? "every kind hidden" : "no events yet"));
  }
  const foot = $("flow-foot");
  foot.hidden = !hiddenKinds.size;
  foot.textContent = foot.hidden
    ? ""
    : `showing ${shown.length} of ${flowBuffer.length} · hiding ${[...hiddenKinds].join(", ")}`;
  // The newest card lives at the right edge, which is where the tail lands.
  if (replace || atEdge) track.scrollLeft = track.scrollWidth;
  updateFlowNav();
}

/* One press, one card (plus the gap). */
function flowStep() {
  const card = $("flow-track").querySelector(".flow-slide");
  return card ? card.getBoundingClientRect().width + 10 : 320;
}

/* The ends disable rather than wrap: the strip has a first card and a
   last one, and the buttons should say which end you are at. */
function updateFlowNav() {
  const track = $("flow-track");
  $("flow-older").disabled = track.scrollLeft <= 1;
  $("flow-newer").disabled =
    track.scrollWidth - track.clientWidth - track.scrollLeft <= 1;
}

function setTailChip(on) {
  const chip = $("tail-chip");
  chip.dataset.state = on ? "on" : "off";
  chip.textContent = on ? "live tail on" : "tail off";
  chip.title = on
    ? "live: events appear as the run records them; the strip follows the newest card while you are at its right edge"
    : "paused | press Refresh to catch up";
}

/* ----------------------------------------------------------------- drawer */
function showDrawer(title, nodes) {
  $("scrim").hidden = false;
  $("drawer").hidden = false;
  $("drawer-title").textContent = title;
  const body = $("drawer-body");
  body.replaceChildren();
  for (const node of nodes) body.append(node);
}

function closeDrawer() {
  $("drawer").hidden = true;
  $("scrim").hidden = true;
}

/* A decide leg's answer in four words, for the head strip. */
function verdictSummary(verdict) {
  if (!verdict) return "";
  const parts = [];
  if (verdict.reply === true) parts.push("reply");
  if (verdict.reply === false) parts.push("no reply");
  if (verdict.initiate === true) parts.push("initiate");
  if (verdict.initiate === false) parts.push("hold");
  if (verdict.action) parts.push(String(verdict.action));
  if (verdict.terminate_event) parts.push("end event");
  if (!parts.length && verdict.message) parts.push("message");
  return parts.join(" · ") || "see below";
}

/* The head of a call's drawer: a sentence that identifies the call, then the
   figures that measure it. */
function callHeadNodes(detail) {
  const call = detail.call;
  const when = String(call.real || "").replace("T", " ").slice(0, 19);
  const model = String(call.model || "");
  const nodes = [el("p", "drawer-sub", [call.role, call.lane, when,
    model.slice(model.lastIndexOf("/") + 1)].filter(Boolean).join(" · "))];

  const strip = el("div", "factstrip");
  const tile = (label, value, foot, state) => {
    const node = el("div", "stat");
    if (state) node.dataset.state = state;
    node.append(el("span", "stat-label", label), el("span", "stat-value", value));
    if (foot) node.append(el("span", "stat-foot", foot));
    strip.append(node);
  };
  const hit = call.cache_hit_pct;
  // Exact here: the ledger rounds to 3.7K because it is a column of nine, and
  // this drawer is where the reader came for the number itself.
  const exact = (value) => (value === null || value === undefined ? "n/a"
    : Number(value).toLocaleString());
  tile("prompt", exact(call.prompt_tokens), `${exact(call.cached_tokens)} cached`);
  tile("cache hit", fmtPct(hit), "",
    hit !== null && hit >= 60 ? "good" : (hit !== null && hit < 30 ? "warn" : ""));
  tile("shared prefix", call.prefix_share_pct === null
    ? "first call" : fmtPct(call.prefix_share_pct));
  tile("output", exact(call.completion_tokens));
  // What a decide leg ANSWERED: its `response` column is empty by design.
  if (detail.decision) {
    tile("verdict", verdictSummary(detail.decision.verdict), detail.decision.state_label);
  }
  // `call.verdict` is the CACHE verdict, not the model's; a changed stable
  // prefix costs the whole cache, so it shows only when there is one.
  if (call.system_stable === false) tile("system", "prefix changed", "", "bad");
  else if (call.verdict) tile("cache", call.verdict, "", "warn");
  nodes.push(strip);
  return nodes;
}

function showRawPayload(title, payload) {
  const nodes = [];
  if (payload && typeof payload.content === "string" && payload.content) {
    // The row in the list carries a CLIPPED preview; this is the whole node.
    nodes.push(el("h3", null, `Full text (${payload.content.length} chars)`));
    nodes.push(el("div", "full-text", payload.content));
    const rest = { ...payload };
    delete rest.content;
    nodes.push(el("h3", null, "Node"));
    nodes.push(el("pre", null, JSON.stringify(rest, null, 2)));
  } else {
    nodes.push(el("pre", null, JSON.stringify(payload, null, 2)));
  }
  showDrawer(title, nodes);
}

function envelopeNodes(detail) {
  const call = detail.call;
  const nodes = callHeadNodes(detail);
  if (!detail.envelope_available) {
    nodes.push(el("pre", null, "no persisted envelope (hash-only row)"));
    return nodes;
  }
  const envelope = detail.envelope;
  nodes.push(el("h3", null, "System prompt"));
  nodes.push(el("pre", null, envelope.system || ""));
  nodes.push(el("h3", null, `Tool schemas | ${detail.tools_source}`));
  // Two shapes reach here: the OpenAI {type, function} wrapper the call's
  // own wire dump holds, and the plain Hermes schema ({name, ...}) of this
  // build's menu. Each schema renders as sent.
  const tools = detail.tools || [];
  if (!tools.length) {
    nodes.push(el("pre", null, "none"));
  }
  for (const tool of tools) {
    const schema = tool.function || tool;
    nodes.push(el("h3", null, `Schema · ${schema.name || "(unnamed)"}`));
    nodes.push(el("pre", null, JSON.stringify(schema, null, 2)));
  }
  nodes.push(el("h3", null, `Messages (${(envelope.messages || []).length})`));
  let index = 0;
  for (const message of envelope.messages || []) {
    const bubble = el("div", `bubble role-${message.role}`);
    const meta = el("div", "meta");
    const text = typeof message.content === "string"
      ? message.content : JSON.stringify(message.content);
    meta.append(el("span", null, `#${index} ${message.role}`),
      el("span", null, `${(text || "").length} chars`));
    bubble.append(meta, el("div", "bubble-text", text || "(tool call)"));
    if (message.tool_calls) bubble.append(el("pre", null, JSON.stringify(message.tool_calls, null, 2)));
    nodes.push(bubble);
    index += 1;
  }
  // Reasoning comes BEFORE the response: the model thought, then answered.
  // It is response-side metadata (llm_calls.meta), never a member of `messages`.
  if (detail.reasoning) {
    nodes.push(el("h3", null, "Reasoning"));
    nodes.push(el("pre", "aside", detail.reasoning));
  }
  // A decide leg's answer LEAVES as a tool call, so `response` is empty by
  // design; its verdict is a decision_records row the server pairs to it.
  const decision = detail.decision;
  if (decision) {
    nodes.push(el("h3", null, ["Verdict", decision.kind, decision.event_label,
      decision.state_label].filter(Boolean).join(" · ")));
    nodes.push(el("pre", null, decision.verdict
      ? JSON.stringify(decision.verdict, null, 2)
      : "the record kept no parsed verdict"));
    nodes.push(el("p", "sub",
      `answered as a ${decision.transport || "?"} tool call`
      + (decision.reask ? " · after a bounded re-ask" : "")
      + " | its tool_call and result appear in the NEXT call's messages, "
      + "which is where the model reads them back"));
  }
  if (detail.response || !decision) {
    nodes.push(el("h3", null, "Response"));
    nodes.push(el("pre", null, detail.response || "(empty)"));
  }
  return nodes;
}

/* One call, read two ways: the envelope as the model reads it, and the exact
   bytes that carried it. They are the same request, so they are one drawer
   with a switch — the dumps were never a subject of their own. */
const drawerCall = { id: null, detail: null, dump: null, mode: "rendered" };

async function openEnvelope(callId) {
  const call = callId || (focusedCall() && focusedCall().id);
  if (!call) return;
  if (drawerCall.id !== call) {
    drawerCall.id = call;
    drawerCall.detail = null;
    drawerCall.dump = null;
  }
  drawerCall.mode = "rendered";
  renderCallDrawer();
  if (!drawerCall.detail) {
    const detail = await getJSON(
      `/api/run/call?id=${encodeURIComponent(state.runId)}&call=${call}`);
    if (drawerCall.id !== call) return;
    drawerCall.detail = detail;
    renderCallDrawer();
  }
}

/* The dump this call's bytes were written to, if one was kept. */
function dumpFor(callId) {
  return wireState.files.find((file) => file.call_id === callId) || null;
}

async function showCallBytes() {
  drawerCall.mode = "bytes";
  const file = dumpFor(drawerCall.id);
  renderCallDrawer();
  if (file && drawerCall.dump === null) {
    const id = drawerCall.id;
    const text = await fetchWireText(file.name);
    if (drawerCall.id !== id) return;
    drawerCall.dump = text;
    renderCallDrawer();
  }
}

function modeSwitch() {
  const row = el("div", "viewswitch drawer-modes");
  for (const [mode, label] of [["rendered", "Rendered"], ["bytes", "Raw bytes"]]) {
    const button = el("button", "vbtn", label);
    button.type = "button";
    button.setAttribute("aria-pressed", String(drawerCall.mode === mode));
    button.addEventListener("click", () => {
      if (mode === "bytes") showCallBytes();
      else { drawerCall.mode = "rendered"; renderCallDrawer(); }
    });
    row.append(button);
  }
  return row;
}

function bytesNodes() {
  const file = dumpFor(drawerCall.id);
  if (!file) {
    return [el("p", "sub", "no wire dump kept for this call | "
      + "HARNESS_WIRE_DUMP was off, or the directory was cleared")];
  }
  const nodes = [el("p", "sub", `${file.name} · ${Math.round(file.size / 1024)} KB`
    + " | the request body exactly as it went out")];
  // Adjacent calls share almost everything, so the diff that says something
  // is against the call before this one.
  const index = wireState.files.indexOf(file);
  const previous = index > 0 ? wireState.files[index - 1] : null;
  if (previous) {
    const button = el("button", "btn btn-small",
      `Diff against ${wireLabel(previous.name)}`);
    button.type = "button";
    button.addEventListener("click", () => openWireDiff(previous.name, file.name));
    const actions = el("div", "drawer-actions");
    actions.append(button);
    nodes.push(actions);
  }
  nodes.push(drawerCall.dump === null ? el("p", "sub", "loading…")
    : el("pre", null, drawerCall.dump));
  return nodes;
}

function renderCallDrawer() {
  const nodes = [modeSwitch()];
  if (drawerCall.mode === "bytes") nodes.push(...bytesNodes());
  else if (drawerCall.detail) nodes.push(...envelopeNodes(drawerCall.detail));
  else nodes.push(el("p", "sub", "loading…"));
  showDrawer(`Call #${drawerCall.id} | what the model saw`, nodes);
}

/* -------------------------------------------------------------------- wire */
const wireState = { files: [] };

/* Which dump belongs to which call, so a drawer can offer the bytes. The
   server matches them by content: the wire directory outlives a reset and
   several decide legs share one virtual second, so neither position nor
   timestamp identifies a dump. */
async function loadWire() {
  const payload = await getJSON(`/api/run/wire?id=${encodeURIComponent(state.runId)}`);
  wireState.files = payload.files || [];
  if (state.detail) renderLedgerFoot();
}

/* `00031_20260913-195144.json` is a filename, not a fact: the number is the
   dump's place in the sequence and the rest is its timestamp. */
function wireLabel(name) {
  const match = /^(\d+)_/.exec(name);
  return match ? `#${Number(match[1])}` : name.replace(/\.json$/, "");
}

async function fetchWireText(name) {
  const url = `/api/run/wire/file?id=${encodeURIComponent(state.runId)}`
    + `&name=${encodeURIComponent(name)}`;
  const response = await fetch(url);
  if (!response.ok) throw new Error(`wire dump ${name}: HTTP ${response.status}`);
  return response.text();
}

async function openWireDiff(a, b) {
  const title = `Wire diff · ${wireLabel(a)} → ${wireLabel(b)}`;
  showDrawer(title, [el("p", "sub", "loading…")]);
  const [aText, bText] = await Promise.all([fetchWireText(a), fetchWireText(b)]);
  showDrawer(title, wireDiffNodes(a, b, aText, bText));
}

/* Line diff by common prefix/suffix strip: adjacent calls share almost
   everything, and what changed in the middle reads as straight -/+ lines. */
function wireDiffNodes(aName, bName, aText, bText) {
  const a = aText.split("\n");
  const b = bText.split("\n");
  let start = 0;
  while (start < a.length && start < b.length && a[start] === b[start]) start += 1;
  let endA = a.length - 1;
  let endB = b.length - 1;
  while (endA >= start && endB >= start && a[endA] === b[endB]) { endA -= 1; endB -= 1; }
  const lines = [];
  const above = Math.min(start, 4);
  for (let i = start - above; i < start; i += 1) lines.push(`  ${a[i]}`);
  if (start - above > 0) lines.push(`@@ ${start} identical lines above @@`);
  for (let i = start; i <= endA; i += 1) lines.push(`- ${a[i]}`);
  for (let i = start; i <= endB; i += 1) lines.push(`+ ${b[i]}`);
  const below = Math.min(a.length - 1 - endA, 4);
  for (let i = a.length - below; i < a.length; i += 1) lines.push(`  ${a[i]}`);
  if (a.length - 1 - endA > below) {
    lines.push(`@@ ${a.length - 1 - endA - below} identical lines below @@`);
  }
  return [
    el("p", "sub", `${a.length} vs ${b.length} lines · `
      + `−${endA - start + 1} +${endB - start + 1}`),
    el("pre", null, lines.join("\n")),
  ];
}

/* ----------------------------------------------------------------- study */
/* Two cards under the live rows: the CALENDAR (left) and the STUDY panels
   (right) — the same pair the context window and the model calls make above.
   Everything is HTML plus text-free SVG geometry on the app's own type scale:
   a chart's labels must not grow because the window did.
   The panels mark the run's events ON its state functions; a count is never
   the default reading — the contact raster only becomes a grid once the run
   is a month old. Every colour the row paints carries a key: the calendar
   gets the same `.legend-key` idiom the event flow uses for its exceptions,
   and every panel says what it is in one line under its levers. Only what
   the two of them said reaches these charts — a state card is machinery. */
const study = {
  runId: null,
  day: null,          // null follows the run's newest day
  // "month" | "week" | "day"; ?cal= deep-links one.
  cal: ["month", "week", "day"].includes(LINKED.get("cal")) ? LINKED.get("cal") : "day",
  // "mood" | "rhythm" | "contact"; ?panel= deep-links one.
  panel: ["mood", "rhythm", "contact"].includes(LINKED.get("panel")) ? LINKED.get("panel") : "mood",
  view: null,
};

const PANELS = [
  { key: "mood", label: "Mood" },
  { key: "rhythm", label: "Rhythm" },
  { key: "contact", label: "Contact" },
];

/* One line per panel, in the app's own voice: a chart the reader has to
   decode from the project's vocabulary has already failed. */
const PANEL_NOTE = {
  // The mood trend's window comes from the payload, never a literal here.
  mood: (view) => "her mood each day, on the phase she was in | the dashed "
    + `line is her ${(view && view.mood_series && view.mood_series.window) || 7}-day trend`,
  rhythm: () => "her energy across the day, one curve per cycle phase lived, with each reach-out at its hour on its day's curve",
  contact: () => "one mark per message, at its hour | you wrote, she replied, or she reached out first",
};

const WEEKDAYS = ["SUN", "MON", "TUE", "WED", "THU", "FRI", "SAT"];

/* The calendar columns' pixel heights live in app.css (--cal-day-px and
   --cal-week-px); the label-fit math reads them from there, so the two can
   never drift apart. The fallbacks are the values the math shipped with. */
const CSS_PX = (name, fallback) => {
  const value = parseFloat(
    getComputedStyle(document.documentElement).getPropertyValue(name));
  return Number.isFinite(value) && value > 0 ? value : fallback;
};
const DAY_PX = CSS_PX("--cal-day-px", 470);
const WEEK_PX = CSS_PX("--cal-week-px", 720);

function hourText(hour) {
  const h = Math.max(0, Math.floor(hour));
  const m = Math.round((hour - h) * 60);
  return `${String(h % 24).padStart(2, "0")}:${String(m).padStart(2, "0")}`;
}

// A day's last stripe is 24:00, not a second 00:00.
function hourLabel(hour) {
  return hour === 24 ? "24:00" : hourText(hour);
}

function plural(count, noun) {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

const STATUS_COLOR = {
  completed: ["var(--mint-soft)", "var(--mint)"],
  planned: ["var(--lav-soft)", "var(--lav)"],
  in_progress: ["var(--sun-soft)", "var(--sun)"],
  shifted: ["var(--clay-soft)", "var(--clay)"],
  skipped: ["var(--grey-soft)", "var(--grey)"],
};

/* Cycle phases in the app's own palette: pink is the cycle's colour and also
   the app's "meaning" colour, so the phase tones stay soft — which is why a
   reach-out mark is ink here, never rose, or it would vanish on its curve. */
const PHASE_TONE = {
  menstrual: ["var(--rose-soft)", "var(--rose)"],
  follicular: ["var(--mint-soft)", "var(--mint)"],
  ovulatory: ["var(--sun-soft)", "var(--sun)"],
  luteal_early: ["var(--lav-soft)", "var(--lav)"],
  luteal_late: ["var(--plum-soft)", "var(--plum)"],
};

function phaseTone(label) {
  return PHASE_TONE[label] || ["var(--grey-soft)", "var(--grey)"];
}

function statusColors(status) {
  return STATUS_COLOR[status] || ["var(--paper-2)", "var(--grey)"];
}

function svgNode(tag, attrs = {}) {
  const node = document.createElementNS("http://www.w3.org/2000/svg", tag);
  for (const [key, value] of Object.entries(attrs)) node.setAttribute(key, value);
  return node;
}

/* ------------------------------------------------------------- tooltips */
/* The browser's own black box is not this app's voice: one styled layer for
   the whole study row, fed by data-tip. */
function tipLayer() {
  let layer = document.getElementById("tip-layer");
  if (!layer) {
    layer = el("div", "tip");
    layer.id = "tip-layer";
    layer.hidden = true;
    document.body.append(layer);
  }
  return layer;
}

function attachTip(node, text) {
  node.dataset.tip = text;
  node.addEventListener("mouseenter", () => {
    const layer = tipLayer();
    layer.textContent = text;
    layer.hidden = false;
  });
  node.addEventListener("mousemove", (event) => {
    const layer = tipLayer();
    const edge = 12;
    const width = layer.offsetWidth;
    const left = Math.min(event.clientX + 14, window.innerWidth - width - edge);
    layer.style.left = `${Math.max(edge, left)}px`;
    layer.style.top = `${event.clientY + 16}px`;
  });
  node.addEventListener("mouseleave", () => { tipLayer().hidden = true; });
}

function legendKeys(entries) {
  const row = el("p", "cal-legend legend-key");
  for (const [label, swatch] of entries) {
    const key = el("span", "key");
    key.append(swatch, el("span", null, label));
    row.append(key);
  }
  return row;
}

function swatch(color, { border, dashed, hatch } = {}) {
  const square = el("span", "sq");
  if (hatch) {
    square.classList.add("sq-hatch");
    return square;
  }
  square.style.background = color;
  if (border) square.style.borderColor = border;
  else if (!String(color).startsWith("linear-gradient")) {
    square.style.borderColor = color;
  }
  if (dashed) {
    square.style.background = "transparent";
    square.style.borderStyle = "dashed";
  }
  return square;
}

/* The agenda's own words for its statuses, in the calendar's canonical order,
   so a legend only ever names a colour the reader can actually see. */
const STATUS_WORD = {
  completed: "completed", planned: "planned", in_progress: "in progress",
  shifted: "shifted", skipped: "skipped",
};

function statusKeys(statuses) {
  return Object.keys(STATUS_WORD)
    .filter((key) => statuses.has(key))
    .map((key) => {
      const [fill, edge] = statusColors(key);
      return [STATUS_WORD[key], swatch(fill, { border: edge })];
    });
}

/* A run day's date as "Sat 19" — a calendar needs dates, not ordinals. */
function dayLabel(day) {
  const stamp = study.view && study.view.dates ? study.view.dates[day] : null;
  if (!stamp) return `day ${day}`;
  return `${stamp.weekday} ${Number(String(stamp.date).slice(8, 10))}`;
}

function isoOf(date) {
  const year = date.getFullYear();
  const month = String(date.getMonth() + 1).padStart(2, "0");
  const day = String(date.getDate()).padStart(2, "0");
  return `${year}-${month}-${day}`;
}

async function loadStudy(runId) {
  if (study.runId !== runId) {
    study.runId = runId;
    study.day = null;      // a day number from another run means nothing here
  }
  const query = study.day === null ? "" : `&day=${encodeURIComponent(study.day)}`;
  study.view = await getJSON(
    `/api/study/day?id=${encodeURIComponent(runId)}${query}`);
  renderStudy();
}

function renderStudy() {
  if (!study.view) return;
  renderCalendar();
  renderPanel();
}

/* One panel at a time, in the order the questions come: what does she feel,
   what does her body clock say, and when did the two of them talk. */
function renderPanel() {
  const host = $("study-panel");
  host.textContent = "";
  for (const button of $("lever-switch").querySelectorAll(".vbtn")) {
    button.setAttribute("aria-pressed",
      String(button.dataset.panel === study.panel));
  }
  if (!study.view) return;
  const note = PANEL_NOTE[study.panel];
  host.append(el("p", "panel-sub", note ? note(study.view) : ""));
  if (study.panel === "rhythm") host.append(rhythmChart(study.view));
  else if (study.panel === "contact") host.append(contactChart(study.view));
  else host.append(moodChart(study.view));
}

/* ---------------------------------------------------------- the calendar */
function quietBands([from, to]) {
  return from > to ? [[from, 24], [0, to]] : [[from, to]];
}

/* Blocks as bare boxes: lanes exist only where two blocks would overlap. */
function laidOut(items, day) {
  const placed = items.map((item) => ({
    ...item,
    hour: Number(item.start_t_h) - day * 24,
    end: Number(item.end_t_h) - day * 24,
  })).sort((a, b) => a.hour - b.hour);
  let group = [];
  let groupEnd = -Infinity;
  const flush = () => {
    const lanes = [];
    for (const item of group) {
      let lane = lanes.findIndex((last) => last <= item.hour);
      if (lane === -1) { lanes.push(item.end); lane = lanes.length - 1; }
      lanes[lane] = item.end;
      item.lane = lane;
    }
    for (const item of group) item.lanes = lanes.length;
    group = [];
  };
  for (const item of placed) {
    if (group.length && item.hour >= groupEnd) { flush(); groupEnd = -Infinity; }
    group.push(item);
    groupEnd = Math.max(groupEnd, item.end);
  }
  flush();
  return placed;
}

function hourGutter(futureAfter) {
  const box = el("div", "cal-hours");
  for (let hour = 0; hour <= 24; hour += 2) {
    const label = el("span", null, hourLabel(hour));
    label.style.top = `${(hour / 24) * 100}%`;
    if (futureAfter !== null && futureAfter !== undefined && hour > futureAfter) {
      label.classList.add("is-future");
    }
    box.append(label);
  }
  return box;
}

function quietBandsInto(column, quietHours) {
  for (const [from, to] of quietBands(quietHours)) {
    const band = el("div", "cal-quiet");
    band.style.top = `${(from / 24) * 100}%`;
    band.style.height = `${((to - from) / 24) * 100}%`;
    attachTip(band, `quiet hours ${hourText(from)}–${hourText(to)}`);
    // A grey band this tall would otherwise read as time that never
    // happened; the calm grey says why, in place.
    if (to - from >= 4) band.append(el("span", "cal-quiet-tag", "quiet"));
    column.append(band);
  }
}

function renderCalendar() {
  const host = $("cal-panel");
  const title = $("cal-title");
  host.textContent = "";
  const view = study.view;
  for (const button of $("cal-switch").querySelectorAll(".vbtn")) {
    button.setAttribute("aria-pressed", String(button.dataset.cal === study.cal));
  }
  if (!view.span.length && !view.agenda.length) {
    title.textContent = "";
    host.append(el("p", "cal-empty", "this run has nothing recorded yet"));
    return;
  }
  if (study.cal === "day") {
    title.textContent = `day ${view.day} · ${dayLabel(view.day)}`;
    host.append(dayChart(view));
    const keys = statusKeys(new Set(view.agenda.map((item) => item.status)));
    keys.push(
      ["you", swatch("var(--ink)")],
      ["her", swatch("var(--sky)")],
      ["reach-out", swatch("var(--rose)")],
      ["quiet hours", swatch("var(--grey-soft)")],
    );
    if (view.now_hour !== null && view.now_hour !== undefined) {
      keys.push(["not yet", swatch(null, { hatch: true })]);
    }
    host.append(legendKeys(keys));
  } else if (study.cal === "week") {
    title.textContent = weekTitle(view);
    host.append(weekChart(view));
    const statuses = new Set();
    for (const entry of view.span) {
      for (const item of entry.agenda) statuses.add(item.status);
    }
    const keys = statusKeys(statuses);
    keys.push(
      ["reach-out", swatch("var(--rose)")],
      ["quiet hours", swatch("var(--grey-soft)")],
      ["not yet", swatch(null, { hatch: true })],
    );
    host.append(legendKeys(keys));
  } else {
    title.textContent = monthTitle(view);
    host.append(monthChart(view));
    const phases = new Set(view.span.map((entry) => entry.phase_label));
    host.append(legendKeys(Object.keys(PHASE_WORD)
      .filter((label) => phases.has(label))
      .map((label) => [phaseWord(label), swatch(phaseTone(label)[1])])));
  }
}

function dayChart(view) {
  const chart = el("div", "cal-chart");
  const now = view.now_hour;

  // One mark per message, at its own minute — you on the lane's left, her on
  // the right — so two marks at the same instant sit side by side and a
  // burst is a streak, never ticks stacked on top of each other.
  const marks = el("div", "cal-marks");
  marks.append(el("span", "cal-lane", "msg"));
  for (const message of view.messages) {
    const kind = message.proactive ? "reach"
      : message.role === "user" ? "you" : "her";
    const mark = el("span", `cal-mark ${kind}`);
    mark.style.top = `${(message.hour / 24) * 100}%`;
    attachTip(mark, `${hourText(message.hour)} | ${kind === "you" ? "you wrote"
      : kind === "her" ? "she replied" : "she reached out"}`);
    marks.append(mark);
  }

  const column = el("div", "cal-col");
  quietBandsInto(column, view.quiet_hours);
  if (now !== null && now < 24) {
    const ahead = el("div", "cal-ahead");
    ahead.style.top = `${(now / 24) * 100}%`;
    attachTip(ahead, "the rest of the day");
    column.append(ahead);
  }

  for (const item of laidOut(view.agenda, view.day)) {
    const block = el("div", "cal-block");
    const [fill, edge] = statusColors(item.status);
    const future = now !== null && item.hour > now;
    const tall = ((item.end - item.hour) / 24) * DAY_PX >= 30;
    if (future) block.classList.add("is-future");
    if (item.status === "in_progress") block.classList.add("is-active");
    block.style.top = `calc(${(item.hour / 24) * 100}% + 1px)`;
    block.style.height = `calc(${((item.end - item.hour) / 24) * 100}% - 2px)`;
    block.style.minHeight = "18px";
    block.style.left = `${(item.lane / item.lanes) * 100}%`;
    block.style.width = `calc(${100 / item.lanes}% - 6px)`;
    block.style.background = future ? "var(--paper-2)" : fill;
    block.style.borderColor = future ? "var(--line)" : edge;
    if (tall) {
      block.append(el("span", "cal-when",
        `${hourText(item.hour)}–${hourText(item.end)}`));
    }
    block.append(el("span", "cal-what", item.activity));
    attachTip(block, [
      `${hourText(item.hour)}–${hourText(item.end)} · ${item.activity}`,
      item.status, item.source_type,
      item.salience === null ? "" : `salience ${Number(item.salience).toFixed(2)}`,
      item.outcome,
    ].filter(Boolean).join("\n"));
    column.append(block);
  }

  if (now !== null) {
    const line = el("div", "cal-now");
    line.style.top = `${(now / 24) * 100}%`;
    line.append(el("b", null, `now ${hourText(now)}`));
    column.append(line);
  }

  const flags = el("div", "cal-flags");
  // No label on the flag rail: the legend chip names the colour, and a
  // second caption only collided with the msg one at this width.
  for (const reach of view.proactive) {
    const flag = el("span", `cal-flag${reach.fired ? "" : " held"}`);
    flag.style.top = `calc(${(reach.hour / 24) * 100}% - 5px)`;
    attachTip(flag, `${reach.fired ? "reached out" : "held back"} · ` +
      hourText(reach.hour) + (reach.reason ? `\n${reach.reason}` : "") +
      (reach.hook ? `\n${reach.hook}` : ""));
    flags.append(flag);
  }

  chart.append(hourGutter(now), column, marks, flags);
  return chart;
}

/* The day the run is in, and its date stamp (null on an unanchored run). */
function currentDay(view) {
  const current = view.today === null || view.today === undefined
    ? view.day : view.today;
  return { current, stamp: view.dates ? view.dates[current] : null };
}

/* The Sunday that opens the week holding `stamp`. */
function weekStart(stamp) {
  const start = new Date(`${stamp.date}T00:00:00`);
  start.setDate(start.getDate() - start.getDay());
  return start;
}

function weekTitle(view) {
  const { stamp } = currentDay(view);
  if (!stamp) return "this week";
  const start = weekStart(stamp);
  const end = new Date(start);
  end.setDate(start.getDate() + 6);
  const short = { month: "short", day: "numeric" };
  return `this week · ${start.toLocaleString(undefined, short)} – ` +
    `${end.toLocaleString(undefined, short)}`;
}

/* Week: Sunday to Saturday of the run's current week, as a calendar is read:
   the hours that carry the run start on screen, headers stay put while the
   day scrolls, and a block that is tall enough says what it is. */
function weekChart(view) {
  const { current, stamp } = currentDay(view);
  const chart = el("div", "cal-week");
  const columns = el("div", "cal-days");
  const byDate = {};
  for (const entry of view.span) if (entry.date) byDate[entry.date] = entry;

  const week = [];
  if (stamp) {
    const start = weekStart(stamp);
    for (let i = 0; i < 7; i++) {
      const date = new Date(start);
      date.setDate(start.getDate() + i);
      week.push(date);
    }
  } else {
    for (const entry of view.span.slice(-7)) week.push(null);
  }

  week.forEach((date, index) => {
    const holder = el("div");
    const entry = date ? byDate[isoOf(date)] : view.span[index];
    holder.append(el("h4", null, date
      ? `${WEEKDAYS[date.getDay()]} ${date.getDate()}`
      : `day ${entry ? entry.day : index}`));
    const column = el("div", "cal-col");
    if (entry && entry.day === current) column.classList.add("is-today");
    if (entry && entry.day > current) column.classList.add("is-future-day");
    if (!entry) column.classList.add("is-empty");
    if (entry) {
      column.dataset.day = entry.day;
      attachTip(column, `day ${entry.day} · ${dayLabel(entry.day)}` +
        (entry.M === null ? "" : `\nmood M ${entry.M}`));
      quietBandsInto(column, view.quiet_hours);
      for (const item of laidOut(entry.agenda.map((block) => ({
        ...block,
        start_t_h: block.hour + entry.day * 24,
        end_t_h: block.end + entry.day * 24,
      })), entry.day)) {
        const [fill, edge] = statusColors(item.status);
        const block = el("div", "cal-block");
        const future = entry.day > current ||
          (entry.day === current &&
            view.now_hour !== null && item.hour > view.now_hour);
        const px = ((item.end - item.hour) / 24) * WEEK_PX;
        block.style.top = `calc(${(item.hour / 24) * 100}% + 1px)`;
        block.style.height = `calc(${((item.end - item.hour) / 24) * 100}% - 2px)`;
        block.style.minHeight = "9px";
        block.style.left = "2px";
        block.style.width = "calc(100% - 4px)";
        block.style.background = future ? "var(--paper-2)" : fill;
        block.style.borderColor = future ? "var(--line)" : edge;
        // The block names its tag; the description is in the pop-up.
        if (px >= 34) {
          block.append(el("span", "cal-when",
            `${hourText(item.hour)}–${hourText(item.end)}`));
        }
        if (px >= 12) {
          if (px < 20) {
            block.classList.add("is-short");
            block.style.minHeight = "14px";
          }
          block.append(el("span", "cal-what", item.tag || item.activity));
        }
        attachTip(block, `${hourText(item.hour)}–${hourText(item.end)} · ` +
          `${item.activity}\n${item.status}`);
        column.append(block);
      }
      if (entry.day === current && view.now_hour !== null) {
        const line = el("div", "cal-now");
        line.style.top = `${(view.now_hour / 24) * 100}%`;
        column.append(line);
      }
      for (const reach of entry.reach_outs) {
        const flag = el("span", `cal-flag aside${reach.fired ? "" : " held"}`);
        flag.style.top = `calc(${(reach.hour / 24) * 100}% - 5px)`;
        attachTip(flag, `${reach.fired ? "reached out" : "held back"} · ` +
          hourText(reach.hour));
        column.append(flag);
      }
    }
    holder.append(column);
    columns.append(holder);
  });

  // The gutter carries the same header row the day columns do, so its
  // 08:00 sits on the columns' 08:00 line, not one header-height above it.
  const gutter = el("div", "cal-gutter");
  gutter.append(el("h4", null, "\u00a0"), hourGutter());
  const body = el("div", "cal-scroll");
  body.append(gutter, columns);
  chart.append(body);
  // A scrollbar the reader can actually see: this engine paints only
  // overlay scrollbars, which show nothing until touched, so the rail is
  // drawn — and the day opens on the week's first morning, not midnight.
  const rail = el("div", "cal-rail");
  const thumb = el("div", "cal-thumb");
  rail.append(thumb);
  chart.append(rail);
  const sync = () => {
    const span = body.scrollHeight - body.clientHeight;
    const height = span > 4
      ? Math.max(10, (body.clientHeight / body.scrollHeight) * 100) : 0;
    rail.classList.toggle("on", height > 0);
    if (!height) return;
    thumb.style.height = `${height}%`;
    thumb.style.top = `${(body.scrollTop / span) * (100 - height)}%`;
  };
  body.addEventListener("scroll", sync);
  requestAnimationFrame(() => {
    let earliest = null;
    for (const entry of view.span) {
      for (const item of entry.agenda) {
        if (earliest === null || item.hour < earliest) earliest = item.hour;
      }
    }
    const top = earliest === null ? 7 : Math.max(0, earliest - 0.5);
    body.scrollTop = (top / 24) * WEEK_PX;
    sync();
  });
  return chart;
}

function monthTitle(view) {
  const { stamp } = currentDay(view);
  if (!stamp) return "every day so far";
  const date = new Date(`${stamp.date}T00:00:00`);
  return date.toLocaleString(undefined, { month: "long", year: "numeric" });
}

/* The cycle phases in plain words, for a reader who does not know the
   engine's labels. */
const PHASE_WORD = {
  menstrual: "period", follicular: "follicular", ovulatory: "ovulation",
  luteal_early: "luteal", luteal_late: "pre-period",
};

function phaseWord(label) {
  return PHASE_WORD[label] || String(label || "").replace("_", " ");
}

/* Month: a real month grid, one cell per date, and every day the run lived
   says what happened in words: the cycle phase (the coloured edge and its
   name), how many messages each of them sent, how her plans went, and
   whether she wrote first. Click a day to open it. */
function monthChart(view) {
  const wrap = el("div", "cal-month");
  const { current, stamp } = currentDay(view);
  const head = el("div", "cal-weekdays");
  for (const name of WEEKDAYS) head.append(el("span", null, name));
  const grid = el("div", "cal-grid");
  const byDate = {};
  for (const entry of view.span) if (entry.date) byDate[entry.date] = entry;
  const todayIso = stamp ? stamp.date : null;
  const firstIso = Object.values(view.dates || {})
    .map((d) => d.date).sort()[0] || null;

  if (stamp) {
    const date = new Date(`${stamp.date}T00:00:00`);
    const year = date.getFullYear();
    const month = date.getMonth();
    const first = new Date(year, month, 1);
    const length = new Date(year, month + 1, 0).getDate();
    for (let blank = 0; blank < first.getDay(); blank++) {
      grid.append(el("div", "cal-blank"));
    }
    for (let day = 1; day <= length; day++) {
      const iso = isoOf(new Date(year, month, day));
      const cell = el("div", "cal-date");
      const top = el("div", "cal-date-top");
      top.append(el("span", "cal-date-n", day));
      cell.append(top);
      const entry = byDate[iso];
      if (entry) {
        monthCell(cell, top, entry, current);
      } else if ((todayIso && iso > todayIso) || (firstIso && iso < firstIso)) {
        // Before the run began or not lived yet: not a day with nothing in it.
        cell.classList.add("is-future");
      }
      grid.append(cell);
    }
  } else {
    // A run without calendar dates (a simulation): its days in weeks of
    // seven, numbered by run day instead of by date.
    head.textContent = "";
    for (const entry of view.span) {
      const cell = el("div", "cal-date");
      const top = el("div", "cal-date-top");
      top.append(el("span", "cal-date-n", `d${entry.day}`));
      cell.append(top);
      monthCell(cell, top, entry, current);
      grid.append(cell);
    }
  }
  wrap.append(head, grid);
  return wrap;
}

function monthCell(cell, top, entry, current) {
  cell.classList.add("has-run");
  cell.dataset.day = entry.day;
  if (entry.day === current) cell.classList.add("is-today");
  else if (entry.day > current) cell.classList.add("is-future");
  if (entry.phase_label) {
    const [, edge] = phaseTone(entry.phase_label);
    cell.style.borderLeftColor = edge;
    const phase = el("span", "cal-date-phase", phaseWord(entry.phase_label));
    phase.style.color = edge;
    top.append(phase);
  }

  if (entry.M !== null && entry.M !== undefined) {
    const mood = el("div", "cal-date-mood");
    const meter = el("i", "cal-date-meter");
    meter.style.setProperty("--fill", `${Math.max(0, Math.min(10, entry.M)) * 10}%`);
    mood.append(el("span", null, `mood ${Math.round(entry.M)}`), meter);
    cell.append(mood);
  }
  // Her own read of the day, in her voice; the day still being lived has none.
  if (entry.verdict && entry.verdict.text) {
    cell.append(el("div", "cal-date-verdict", entry.verdict.text));
  }

  const plans = entry.agenda.length;
  if (plans) {
    const done = entry.agenda.filter((item) => item.status === "completed").length;
    const skipped = entry.agenda.filter((item) => item.status === "skipped").length;
    cell.append(el("div", "cal-date-line", `plans ${done}/${plans} done`));
    if (skipped) cell.append(el("div", "cal-date-line", `${skipped} skipped`));
  }
  if (entry.sent) {
    cell.append(el("div", "cal-date-line cal-date-first",
      entry.sent === 1 ? "she wrote first" : `she wrote first ×${entry.sent}`));
  }

  const doing = entry.agenda
    .filter((item) => item.source !== "routine" && item.activity)
    .map((item) => `· ${item.activity}${item.status === "completed" ? "" : ` (${item.status.replace("_", " ")})`}`);
  attachTip(cell, `day ${entry.day} (${dayLabel(entry.day)})` +
    (entry.phase_label ? ` · ${phaseWord(entry.phase_label)}` : "") +
    (entry.cycle_day === null ? "" : `, cycle day ${Math.round(entry.cycle_day)}`) +
    (entry.M === null ? "" : `\nmood ${Math.round(entry.M)}/10`) +
    (entry.verdict && entry.verdict.text ? `\n\n"${entry.verdict.text}"` : "") +
    (doing.length ? `\n\nwhat she did:\n${doing.join("\n")}` : "") +
    (entry.suppressed ? `\n\nthought about writing first ${entry.suppressed}× and didn't` : "") +
    "\n\nclick to open the day");
}

/* ----------------------------------------------------------- the panels */
/* A panel is a plot box on the app's type scale: HTML for everything with
   text, one text-free SVG under the marks for the geometry. */
function panelFrame({ yTicks = [], xLabels = [], yName = "" }) {
  const box = el("div", "panel-chart");
  const axis = el("div", "panel-y");
  if (yName) axis.append(el("span", "panel-y-name", yName));
  for (const [label, at] of yTicks) {
    const span = el("span", null, label);
    span.style.top = `${at}%`;
    axis.append(span);
  }
  const events = el("div", "panel-events");
  const plot = el("div", "panel-plot");
  const lines = svgNode("svg", {
    class: "panel-lines", viewBox: "0 0 100 100",
    preserveAspectRatio: "none", "aria-hidden": "true",
  });
  plot.append(lines, el("div", "panel-marks"));
  const xAxis = el("div", "panel-x");
  for (const label of xLabels) {
    const span = el("span", null, label.text);
    span.style.left = `${label.at}%`;
    if (label.at <= 0.5) span.style.transform = "none";
    if (label.at >= 99.5) span.style.transform = "translateX(-100%)";
    xAxis.append(span);
  }
  box.append(axis, events, plot, xAxis);
  return { box, plot, lines, marks: plot.lastChild, events };
}

function nearestValue(points, hour) {
  let best = points.length ? points[0][1] : 0;
  let distance = Infinity;
  for (const [h, value] of points) {
    const gap = Math.abs(h - hour);
    if (gap < distance) { distance = gap; best = value; }
  }
  return best;
}

//: The mood panel's window: two weeks while the run is young, then a month.
const MOOD_FORTNIGHT = 14;
const MOOD_MONTH = 30;

/* A slot's label: the day's own date, or for a day not lived yet, the date
   it will be, counted from the window's first day. */
function slotLabel(firstDay, offset) {
  const day = firstDay + offset;
  const known = study.view && study.view.dates ? study.view.dates[day] : null;
  const first = study.view && study.view.dates ? study.view.dates[firstDay] : null;
  if (known || !first) return dayLabel(day);
  const date = new Date(`${first.date}T12:00:00`);
  date.setDate(date.getDate() + offset);
  return `${date.toLocaleDateString("en-US", { weekday: "short" })} ${date.getDate()}`;
}

/* Mood: the run's line and the trend it deviates from over a fixed window,
   two weeks and then a month, each lived day tinted with the phase she was
   in, and every reach-out marked at its own hour inside its day. */
function moodChart(view) {
  const all = view.mood_series;
  const slots = all.days.length <= MOOD_FORTNIGHT ? MOOD_FORTNIGHT : MOOD_MONTH;
  // The window holds the newest days: a run past a month scrolls.
  const from = Math.max(0, all.days.length - slots);
  const pick = (values) => (values || []).slice(from);
  const series = {
    days: pick(all.days), M: pick(all.M), phase: pick(all.phase),
    expected: pick(all.expected),
  };
  const n = slots;
  const lived = series.days.length;
  const firstDay = lived ? series.days[0] : 0;
  // One label per day while they fit; a month labels its weeks.
  const every = slots > MOOD_FORTNIGHT ? 7 : 1;
  const xLabels = [];
  for (let index = 0; index < slots; index += every) {
    xLabels.push({ text: slotLabel(firstDay, index), at: ((index + 0.5) / n) * 100 });
  }
  const frame = panelFrame({
    yTicks: [["10", 0], ["5", 50], ["0", 100]],
    yName: "mood",
    xLabels,
  });
  if (!lived) {
    frame.plot.append(el("p", "cal-empty", "no engine rows yet"));
    return frame.box;
  }
  const slot = (index) => (index / n) * 100;
  const x = (index) => ((index + 0.5) / n) * 100;
  const y = (value) => (1 - Math.max(0, Math.min(10, Number(value))) / 10) * 100;

  // The phase behind each day; its name once, where a phase begins.
  series.phase.forEach((phase, index) => {
    const [tone, edge] = phaseTone(phase);
    frame.lines.append(svgNode("rect", {
      x: `${slot(index)}`, y: "0", width: `${100 / n}`, height: "100",
      style: `fill:${tone}`, opacity: "0.5",
    }));
    if (phase && phase !== series.phase[index - 1]) {
      const tag = el("span", "panel-tag", phaseWord(phase));
      tag.style.left = `${slot(index)}%`;
      tag.style.transform = "none";
      tag.style.paddingLeft = "4px";
      tag.style.top = "2px";
      tag.style.color = edge;
      frame.marks.append(tag);
    }
  });

  const points = series.M.map((value, index) => [x(index), y(value)]);
  if (lived > 1) {
    frame.lines.append(svgNode("polygon", {
      points: [[points[0][0], 100], ...points, [points[lived - 1][0], 100]]
        .map((pair) => pair.join(" ")).join(" "),
      style: "fill:var(--peach)", opacity: "0.13",
    }));
    frame.lines.append(svgNode("polyline", {
      points: points.map((pair) => pair.join(" ")).join(" "),
      fill: "none", "vector-effect": "non-scaling-stroke",
      style: "stroke:var(--peach)", "stroke-width": "2",
    }));
    if (series.expected.length === lived) {
      frame.lines.append(svgNode("polyline", {
        points: series.expected
          .map((value, index) => [x(index), y(value)].join(" ")).join(" "),
        fill: "none", "vector-effect": "non-scaling-stroke",
        style: "stroke:var(--sky)", "stroke-width": "1.6",
        "stroke-dasharray": "5 4",
      }));
    }
  }
  series.M.forEach((value, index) => {
    const dot = el("span", "mood-dot");
    dot.style.left = `${x(index)}%`;
    dot.style.top = `${y(value)}%`;
    attachTip(dot, `${dayLabel(series.days[index])} · ` +
      `${phaseWord(series.phase[index])}\nmood ${value}`);
    frame.marks.append(dot);
  });

  for (const event of view.panels.proactive) {
    const index = series.days.indexOf(event.day);
    if (index < 0) continue;
    const at = slot(index) + (event.hour / 24) * (100 / n);
    const mark = el("span", `ev${event.fired ? "" : " held"}`);
    mark.style.left = `${at}%`;
    attachTip(mark, `${dayLabel(event.day)} · ${hourText(event.hour)} | ` +
      `${event.fired ? "reached out" : "held back"}` +
      (event.reason ? `\n${event.reason}` : "") +
      (event.hook ? `\n${event.hook}` : ""));
    frame.events.append(mark);
  }
  const keys = [["her mood", swatch("var(--peach)")]];
  if (lived > 1) keys.push(["trend", swatch("var(--sky)")]);
  keys.push(
    ["reached out", swatch("var(--rose)")],
    ["held back", swatch("var(--grey-soft)", { border: "var(--grey)" })],
  );
  frame.box.append(legendKeys(keys));
  return frame.box;
}

/* Rhythm: the engine's energy curve for each phase the run has lived, with
   every reach-out decision placed at its own hour on that day's curve.
   The marks are ink, never the curve's own colour. */
function rhythmChart(view) {
  const { curves, current } = view.rhythm;
  const frame = panelFrame({
    yTicks: [["1", 0], ["", 50], ["0", 100]],
    yName: "energy",
    xLabels: [0, 6, 12, 18, 24].map((hour) => ({
      text: String(hour), at: (hour / 24) * 100,
    })),
  });
  if (!curves.length) {
    frame.plot.append(el("p", "cal-empty", "no engine rows yet"));
    return frame.box;
  }
  const quiet = quietBands(view.quiet_hours);
  const widest = quiet.reduce((best, band) =>
    (band[1] - band[0] > best[1] - best[0] ? band : best), quiet[0]);
  for (const [from, to] of quiet) {
    const band = svgNode("rect", {
      x: `${(from / 24) * 100}`, y: "0",
      width: `${((to - from) / 24) * 100}`, height: "100%",
      style: "fill:var(--grey-soft)", opacity: "0.45",
    });
    // The app's own popover, not the browser's black box.
    attachTip(band, `quiet hours ${hourText(from)}–${hourText(to)}`);
    frame.lines.append(band);
    if (from === widest[0]) {
      const tag = el("span", "panel-tag", "quiet");
      tag.style.left = `${(from / 24) * 100 + 1}%`;
      tag.style.top = "2px";
      frame.marks.append(tag);
    }
  }
  // Her day's shape, filled in: the curve alone read as an empty box; the
  // area under it is the same reading with body. Drawn before every line.
  const currentCurve = curves.find((curve) => curve.phase === current);
  if (currentCurve) {
    const [, edge] = phaseTone(currentCurve.phase);
    frame.lines.append(svgNode("polygon", {
      points: `0 100 ${currentCurve.points
        .map(([hour, value]) => [(hour / 24) * 100, (1 - value) * 100].join(" "))
        .join(" ")} 100 100`,
      style: `fill:${edge}`, opacity: "0.13", stroke: "none",
    }));
  }
  for (const curve of curves) {
    const [, edge] = phaseTone(curve.phase);
    const isCurrent = curve.phase === current;
    frame.lines.append(svgNode("polyline", {
      points: curve.points
        .map(([hour, value]) => [
          (hour / 24) * 100, (1 - value) * 100].join(" ")).join(" "),
      fill: "none", "vector-effect": "non-scaling-stroke",
      style: `stroke:${edge}`,
      "stroke-width": isCurrent ? "2" : "1.1",
      opacity: isCurrent ? "0.9" : "0.4",
    }));
    // Each curve named at its right end, where it lands.
    const last = curve.points[curve.points.length - 1];
    const label = el("span", "panel-series", phaseWord(curve.phase));
    label.style.color = edge;
    label.style.opacity = isCurrent ? "1" : "0.6";
    label.style.left = "100%";
    label.style.top = `${(1 - last[1]) * 100}%`;
    frame.marks.append(label);
  }
  const phases = {};
  for (const entry of view.span) phases[entry.day] = entry.phase_label;
  for (const event of view.panels.proactive) {
    const phase = phases[event.day];
    const curve = curves.find((item) => item.phase === phase);
    if (!curve) continue;
    const value = nearestValue(curve.points, event.hour);
    const dot = el("span", `rh-dot${event.fired ? "" : " held"}`);
    dot.style.left = `${(event.hour / 24) * 100}%`;
    dot.style.top = `${(1 - value) * 100}%`;
    attachTip(dot, `day ${event.day} · ${hourText(event.hour)} · energy ` +
      `${value.toFixed(2)}\n${event.fired ? "reached out" : "held back"}` +
      (event.reason ? `\n${event.reason}` : "") +
      (event.hook ? `\n${event.hook}` : ""));
    frame.marks.append(dot);
  }
  frame.box.append(legendKeys([
    ["reached out", swatch("var(--ink)")],
    ["held back", swatch("transparent", { border: "var(--ink)", dashed: true })],
    ["quiet hours", swatch("var(--grey-soft)")],
  ]));
  return frame.box;
}

/* Contact: one mark per message — who spoke, and at what hour. Binned into a
   density grid only once the run is a month long and a shape exists. */
function contactChart(view) {
  const days = view.panels.contact_days;
  const dense = view.panels.mode === "grid";
  const frame = panelFrame({
    yTicks: [],
    xLabels: [0, 6, 12, 18, 24].map((hour) => ({
      text: String(hour), at: (hour / 24) * 100,
    })),
  });
  if (!days.length) {
    frame.plot.append(el("p", "cal-empty", "no messages yet"));
    return frame.box;
  }
  const byDay = {};
  for (const entry of view.span) byDay[entry.day] = entry;
  const peak = dense
    ? Math.max(1, ...view.panels.contact.flat()
      .map((cell) => cell[0] + cell[1] + cell[2]))
    : 1;
  days.forEach((day, index) => {
    const entry = byDay[day] || {};
    const caption = el("span", null, dayLabel(day));
    caption.style.top = `${((index + 0.5) / days.length) * 100}%`;
    const [, edge] = phaseTone(entry.phase_label || "");
    const chip = el("span", "ct-chip");
    chip.style.background = entry.phase_label ? edge : "var(--grey-soft)";
    caption.prepend(chip);
    frame.box.querySelector(".panel-y").append(caption);

    const row = el("div", "ct-row");
    row.style.top = `${(index / days.length) * 100}%`;
    row.style.height = `${100 / days.length}%`;
    if (dense) {
      view.panels.contact[index].forEach((cell, hour) => {
        const total = cell[0] + cell[1] + cell[2];
        if (!total) return;
        const block = el("span", "ct-cell");
        block.style.left = `${(hour / 24) * 100}%`;
        block.style.width = `${100 / 24}%`;
        block.style.opacity = String(0.15 + 0.75 * (total / peak));
        attachTip(block, `${dayLabel(day)} · ${hourText(hour)} | ` +
          `${plural(total, "message")}`);
        row.append(block);
      });
    } else {
      // The talk comes first, behind its marks: the exchange reads as one
      // thing on the day's own time band, not a scatter of ticks.
      for (const talk of view.panels.talks) {
        if (talk.day !== day) continue;
        const from = Math.max(0, talk.from - 0.05);
        const to = Math.min(24, talk.to + 0.05);
        const band = el("span", "ct-talk");
        band.style.left = `${(from / 24) * 100}%`;
        band.style.width = `${Math.max(0.6, ((to - from) / 24) * 100)}%`;
        attachTip(band, `${dayLabel(day)} · ${hourText(talk.from)}–` +
          `${hourText(talk.to)} | ${plural(talk.turns, "turn")} together`);
        row.append(band);
      }
      for (const [markDay, hour, kind] of view.panels.marks) {
        if (markDay !== day) continue;
        const mark = el("span", `ct-mark ${kind === 0 ? "you"
          : kind === 1 ? "her" : "reach"}`);
        // You and her a breath apart: when a reply lands the same minute as
        // the message, the two marks read as the pair they are. Reach-outs
        // keep the centre so her decisions never hide inside a cluster.
        const nudge = kind === 0 ? -3 : kind === 1 ? 3 : 0;
        mark.style.left = `calc(${(hour / 24) * 100}% + ${nudge}px)`;
        attachTip(mark, `${dayLabel(day)} · ${hourText(hour)} | ` +
          `${kind === 0 ? "you wrote" : kind === 1 ? "she replied"
            : "she reached out"}`);
        row.append(mark);
      }
    }
    frame.plot.append(row);
  });
  frame.box.append(legendKeys(dense ? [
    ["fewer", swatch("var(--plum-soft)")],
    ["more", swatch("var(--plum)")],
  ] : [
    ["conversation", swatch("var(--lav-soft)")],
    ["you", swatch("var(--ink)")],
    ["her", swatch("var(--sky)")],
    ["reach-out", swatch("var(--rose)")],
  ]));
  return frame.box;
}

/* --------------------------------------------------------------- events */
function buildSwitches() {
  const host = $("lever-switch");
  host.textContent = "";
  for (const panel of PANELS) {
    const button = el("button", "vbtn", panel.label);
    button.type = "button";
    button.dataset.panel = panel.key;
    button.setAttribute("aria-pressed", String(panel.key === study.panel));
    button.addEventListener("click", () => {
      study.panel = panel.key;
      renderPanel();
    });
    host.append(button);
  }
  for (const button of $("cal-switch").querySelectorAll(".vbtn")) {
    button.addEventListener("click", () => {
      study.cal = button.dataset.cal;
      renderCalendar();
    });
  }
  $("cal-panel").addEventListener("click", (event) => {
    const hit = event.target.closest("[data-day]");
    if (!hit) return;
    study.day = Number(hit.dataset.day);
    study.cal = "day";
    loadStudy(study.runId).catch((error) => console.warn("study failed", error));
  });
}

/* ------------------------------------------------------------------- boot */
async function loadRun(runId) {
  state.runId = runId;
  const detail = await getJSON(`/api/run?id=${encodeURIComponent(runId)}`);
  state.detail = detail;
  renderHeader(detail);
  renderStats(detail);
  renderContext(detail.context);
  renderCalls(detail.calls, focusedCall() && focusedCall().id);
  renderFlow(detail.events.events, true);
  await loadStudy(runId);
  await loadWire();
  setView(state.view);
  state.cursor = detail.events.latest_seq;
  setTailChip(false);
  if (state.streaming) openStream(runId);
}

function openStream(runId) {
  if (state.source) state.source.close();
  state.source = new EventSource(`/api/run/stream?id=${encodeURIComponent(runId)}`);
  state.source.onopen = () => setTailChip(true);
  state.source.onmessage = async (message) => {
    const probe = JSON.parse(message.data);
    setTailChip(true);
    try {
      const fresh = await getJSON(
        `/api/run/events?id=${encodeURIComponent(runId)}&after=${state.cursor}`);
      if (fresh.events.length) {
        renderFlow(fresh.events, false);
        state.cursor = fresh.latest_seq;
        // A recorded event is a write to the database, so the "wrote N ago"
        // age restarts here — not only when a whole new call lands.
        liveness.anchor = Date.now();
        liveness.processUp = true;
        tickLiveness();
      }
      if (probe.call_id !== (state.detail.summary.calls || 0)) {
        const detail = await getJSON(`/api/run?id=${encodeURIComponent(runId)}`);
        state.detail = detail;
        renderHeader(detail);
        renderStats(detail);
        renderCalls(detail.calls, focusedCall() && focusedCall().id);
        loadStudy(runId).catch((error) => console.warn("study refresh failed", error));
        // Following the newest call means following it into the fine views.
        if (state.focus === null) {
          renderContext(detail.context);
          renderFocus();
          await loadWire();
        }
      }
    } catch (error) {
      console.warn("refresh failed", error);
    }
  };
  state.source.onerror = () => {
    setTailChip(false);
    liveness.processUp = false;
    tickLiveness();
  };
}

async function loadRuns() {
  const query = $("show-all").checked ? "?all=1" : "";
  const payload = await getJSON(`/api/runs${query}`);
  renderRuns(payload);
  return payload;
}

async function boot() {
  let payload = await loadRuns();
  $("show-all").addEventListener("change", async () => {
    const next = await loadRuns();
    const keep = next.runs.find((run) => run.path === state.runId) || next.runs[0];
    if (keep) {
      $("run-picker").selectedIndex = next.runs.indexOf(keep);
      await loadRun(keep.path);
    }
  });
  // The picker maps through state.runs, never through boot's first payload:
  // with "show all" the option list grows to every database, and a stale
  // list silently loads the wrong run (index 1 of two is not index 1 of
  // sixty).
  $("run-picker").addEventListener("change", (event) => {
    const run = state.runs[event.target.selectedIndex];
    if (run) loadRun(run.path);
  });
  $("refresh").addEventListener("click", () => loadRun(state.runId));
  // The strip's own controls: a page per press, and the ends disable rather
  // than wrap.
  $("flow-older").addEventListener("click", () =>
    $("flow-track").scrollBy({ left: -flowStep(), behavior: "smooth" }));
  $("flow-newer").addEventListener("click", () =>
    $("flow-track").scrollBy({ left: flowStep(), behavior: "smooth" }));
  $("flow-track").addEventListener("scroll", updateFlowNav);
  for (const button of $("viewswitch").querySelectorAll(".vbtn")) {
    button.addEventListener("click", () => setView(button.dataset.view));
  }
  buildSwitches();
  $("drawer-close").addEventListener("click", closeDrawer);
  $("scrim").addEventListener("click", closeDrawer);
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape") closeDrawer();
  });
  $("stat-checks").addEventListener("click", () => {
    if (!state.detail) return;
    const findings = state.detail.checks.findings;
    showDrawer("Invariant checks", [
      el("p", "sub", "python -m harness.trace checks"),
      findings.length
        ? el("pre", null, findings.map((f) => `[${f.severity}] ${f.code}\n  ${f.message}`).join("\n\n"))
        : el("p", null, "all clear"),
    ]);
  });
  // A deep link wins over the newest run; an unknown path falls back to it.
  // A link to a probe run widens the list rather than silently ignoring it.
  const wanted = LINKED.get("run");
  if (wanted && !payload.runs.some((run) => run.path === wanted)) {
    $("show-all").checked = true;
    payload = await loadRuns();
  }
  const index = payload.runs.findIndex((run) => run.path === wanted);
  const initial = index >= 0 ? payload.runs[index] : payload.runs[0];
  if (!initial) return;
  $("run-picker").selectedIndex = index >= 0 ? index : 0;
  await loadRun(initial.path);
  const view = LINKED.get("view");
  if (["ledger", "surface"].includes(view)) setView(view);
  // A link to a call opens it the way clicking its row does.
  const linked = Number(LINKED.get("call"));
  if (Number.isInteger(linked) && linked > 0) {
    focusCall(linked);
    await openEnvelope(linked);
    if (LINKED.get("read") === "bytes") await showCallBytes();
  }
}

boot().catch((error) => {
  $("root-line").textContent = `failed to load: ${error}`;
  console.error(error);
});

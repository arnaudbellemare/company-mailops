(() => {
  "use strict";

  let mutationToken = "";
  const columnMeta = {
    triage: { title: "New / Triage", hint: "Unscheduled cases" },
    today: { title: "Action today", hint: "Urgent or due" },
    in_progress: { title: "In progress", hint: "Owned work" },
    waiting: { title: "Waiting", hint: "External reply" },
    done: { title: "Done", hint: "Resolved evidence" },
  };
  const priorityMeta = ["Urgent", "High", "Normal", "Low", "Backlog"];
  const state = { data: null, fieldData: null, documentData: null, detail: null, selectedId: null, selectedDocumentId: null, selectedFactId: null, documentReviewMode: "form", documentDraftValues: {}, activeTab: "overview", desktopView: "board", mobileView: "today", mobileSearch: "", search: "", priorities: new Set(), signals: new Set(), forcedColumn: "", documentSearch: "", documentScope: "all", documentType: "", documentView: "grid" };

  const $ = (selector) => document.querySelector(selector);
  const $$ = (selector) => [...document.querySelectorAll(selector)];
  const escapeHtml = (value) => String(value ?? "").replace(/[&<>'"]/g, (character) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", "'": "&#39;", '"': "&quot;" }[character]));
  const safeUrl = (value) => /^https:\/\//i.test(String(value || "")) ? String(value) : "";
  const compactId = (value) => {
    const text = String(value || "");
    return text.length > 24 ? `${text.slice(0, 12)}…${text.slice(-7)}` : text;
  };
  const formatDate = (value, withTime = false) => {
    if (!value) return "Not set";
    const date = new Date(value);
    if (Number.isNaN(date.valueOf())) return "Not set";
    return new Intl.DateTimeFormat("en-CA", { month: "short", day: "numeric", ...(withTime ? { hour: "numeric", minute: "2-digit" } : {}) }).format(date);
  };
  const relativeTime = (value) => {
    if (!value) return "No sync yet";
    const delta = Date.now() - new Date(value).valueOf();
    const minutes = Math.max(0, Math.round(delta / 60000));
    if (minutes < 1) return "Just now";
    if (minutes < 60) return `${minutes}m ago`;
    const hours = Math.round(minutes / 60);
    return hours < 24 ? `${hours}h ago` : `${Math.round(hours / 24)}d ago`;
  };
  const isOverdue = (value) => value && new Date(value).valueOf() < Date.now();
  const formatMoney = (minor, currency = "CAD") => {
    if (minor === null || minor === undefined || minor === "") return "Value not set";
    return new Intl.NumberFormat("en-CA", { style: "currency", currency: currency || "CAD", maximumFractionDigits: 0 }).format(Number(minor) / 100);
  };
  const formatBytes = (value) => {
    const bytes = Number(value);
    if (!Number.isFinite(bytes) || bytes <= 0) return "Not recorded";
    const units = ["B", "KB", "MB", "GB"];
    const index = Math.min(units.length - 1, Math.floor(Math.log(bytes) / Math.log(1024)));
    return `${(bytes / (1024 ** index)).toFixed(index ? 1 : 0)} ${units[index]}`;
  };

  function toast(message) {
    const node = document.createElement("div");
    node.className = "toast";
    node.textContent = message;
    $("#toastRegion").append(node);
    setTimeout(() => node.remove(), 2800);
  }

  function isReplaySafe(path, method) {
    if (method !== "POST") return true;
    return !path.endsWith("/extract");
  }

  async function api(path, options = {}) {
    const headers = { ...(options.headers || {}) };
    if (options.method === "POST") {
      if (!mutationToken) {
        const session = await fetch("/api/session", { cache: "no-store" });
        if (!session.ok) throw new Error("A secure editing session is unavailable");
        mutationToken = (await session.json()).mutation_token || "";
      }
      headers["Content-Type"] = "application/json";
      headers["X-MailOps-Token"] = mutationToken;
    }
    let response;
    try {
      response = await fetch(path, { ...options, headers, cache: "no-store" });
    } catch (networkError) {
      // A refused connection (the local service briefly restarting) rejects the
      // fetch rather than returning a status. Wait a moment and retry once, and
      // re-mint the token in case the restart rotated it.
      //
      // A rejected fetch cannot distinguish "never arrived" from "arrived, then
      // the server died before answering", so only replay requests that are safe
      // to run twice. Every board mutation sets state to a given value and is
      // idempotent; /extract creates a new extraction revision and is not.
      if (!isReplaySafe(path, options.method)) throw networkError;
      await new Promise((resolve) => setTimeout(resolve, 900));
      if (options.method === "POST") {
        const session = await fetch("/api/session", { cache: "no-store" }).catch(() => null);
        if (session && session.ok) {
          mutationToken = (await session.json()).mutation_token || "";
          headers["X-MailOps-Token"] = mutationToken;
        }
      }
      response = await fetch(path, { ...options, headers, cache: "no-store" });
    }
    if (response.status === 403 && options.method === "POST") {
      const session = await fetch("/api/session", { cache: "no-store" });
      if (session.ok) {
        mutationToken = (await session.json()).mutation_token || "";
        headers["X-MailOps-Token"] = mutationToken;
        response = await fetch(path, { ...options, headers, cache: "no-store" });
      }
    }
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error || `Request failed (${response.status})`);
    return payload;
  }

  function drawerInputActive() {
    const body = $("#drawerBody");
    if (!body || !$("#detailDrawer").classList.contains("is-open")) return false;
    if (body.contains(document.activeElement)) return true;
    return [...body.querySelectorAll("input")].some((input) => input.value !== input.defaultValue) || [...body.querySelectorAll("select")].some((select) => [...select.options].some((option) => option.selected !== option.defaultSelected));
  }

  async function loadData({ quiet = false, auto = false } = {}) {
    if (!quiet) { $("#loadingScreen").classList.remove("is-hidden"); $("#loadingScreen").setAttribute("aria-hidden", "false"); }
    $("#errorBanner").hidden = true;
    try {
      [state.data, state.fieldData, state.documentData] = await Promise.all([api("/api/board"), api("/api/field-sales"), api("/api/documents")]);
      renderDocket();
      renderBoard();
      renderDocuments();
      renderMobileView();
      if (state.selectedId) {
        const stillExists = state.data.cards.some((card) => card.id === state.selectedId);
        if (!stillExists) closeDrawer();
        else if (!(auto && drawerInputActive())) await loadDetail(state.selectedId);
      }
    } catch (error) {
      $("#errorMessage").textContent = error.message;
      $("#errorBanner").hidden = false;
    } finally {
      $("#loadingScreen").classList.add("is-hidden");
      $("#loadingScreen").setAttribute("aria-hidden", "true");
    }
  }

  function renderDocket() {
    const data = state.data;
    const company = data.agent_supervision?.company || {};
    $("#brandCompany").textContent = company.display_name || "Company";
    $("#mobileCompany").textContent = company.display_name || "Company";
    $("#breadcrumbCompany").textContent = company.display_name || "Company";
    $("#taskTotal").textContent = data.cards.length;
    $("#docketToday").textContent = data.docket.requires_action;
    $("#docketWaiting").textContent = data.docket.waiting;
    $("#docketInvoices").textContent = data.docket.invoice_attention;
    $("#docketAlerts").textContent = data.open_alerts || 0;
    $("#lastSync").textContent = relativeTime(data.latest_mail_sync);
    $("#railSync").textContent = `Last sync ${relativeTime(data.latest_mail_sync)}`;
  }

  function visibleCards() {
    if (!state.data) return [];
    const search = state.search.trim().toLowerCase();
    return state.data.cards.filter((card) => {
      if (state.forcedColumn && card.column !== state.forcedColumn) return false;
      if (state.priorities.size && !state.priorities.has(String(card.priority))) return false;
      if (state.signals.has("invoice") && !card.invoice.state) return false;
      if (state.signals.has("review") && card.mail.confidence >= .7) return false;
      if (state.signals.has("missing") && !card.recommendation.missing_facts.length) return false;
      if (state.signals.has("alerts") && !card.alerts.length) return false;
      if (!search) return true;
      const haystack = [card.id, card.title, card.description, card.mail.subject, card.mail.sender, card.mail.topic, card.case.key, card.invoice.number, card.invoice.customer, card.client.display_name, card.client.stage_id, card.client.action_type, ...card.labels].join(" ").toLowerCase();
      return haystack.includes(search);
    });
  }

  function cardSignals(card) {
    const signals = [];
    if (card.priority <= 1) signals.push(`<span class="signal-chip ${card.priority === 0 ? "is-urgent" : "is-priority"}">${priorityMeta[card.priority]}</span>`);
    if (card.invoice.state) signals.push(`<span class="signal-chip is-invoice">${escapeHtml(card.invoice.state)} · #${escapeHtml(card.invoice.number || "invoice")}</span>`);
    if (card.recommendation.missing_facts.length) signals.push(`<span class="signal-chip">${card.recommendation.missing_facts.length} missing facts</span>`);
    if (card.related_beads.length) signals.push(`<span class="signal-chip">${card.related_beads.length + 1} related Beads</span>`);
    if (card.client.journey_id) signals.push(`<span class="signal-chip is-priority">${escapeHtml(card.client.stage_id.replaceAll("_", " "))} · ${escapeHtml(card.client.action_type)}</span>`);
    signals.push(`<span class="signal-chip is-squad" style="--squad:${escapeHtml(card.assignment.squad_color)}">${escapeHtml(card.assignment.squad_name)}</span>`);
    if (card.alerts.length) signals.push(`<span class="signal-chip is-alert">${card.alerts.length} autopilot alert${card.alerts.length === 1 ? "" : "s"}</span>`);
    if (!signals.length && card.mail.topic) signals.push(`<span class="signal-chip">${escapeHtml(card.mail.topic)}</span>`);
    return signals.join("");
  }

  function renderCard(card) {
    const confidence = Math.round(card.mail.confidence * 100);
    return `<article class="task-card ${card.id === state.selectedId ? "is-selected" : ""}" draggable="true" tabindex="0" data-id="${escapeHtml(card.id)}">
      <div class="case-stamp"><code>${escapeHtml(card.id)}</code><span class="confidence ${confidence < 70 ? "is-low" : ""}">${confidence || "—"}%</span></div>
      <h3>${escapeHtml(card.title)}</h3>
      <p class="card-preview">${escapeHtml(card.mail.preview || card.description || "No email preview available")}</p>
      <div class="card-signals">${cardSignals(card)}</div>
      <div class="card-foot"><span class="sender">Owner · ${escapeHtml(card.assignment.owner)}</span><span class="due ${isOverdue(card.due_at) && card.column !== "done" ? "is-overdue" : ""}">${formatDate(card.due_at)}</span></div>
    </article>`;
  }

  function renderBoard() {
    const cards = visibleCards();
    $("#kanbanBoard").innerHTML = Object.keys(columnMeta).map((column) => {
      const items = cards.filter((card) => card.column === column);
      return `<section class="kanban-column" data-column="${column}">
        <header class="column-head"><div class="column-title"><i class="column-dot"></i><span>${columnMeta[column].title}</span><span class="column-count">${items.length}</span></div><span class="eyebrow">${columnMeta[column].hint}</span></header>
        <div class="card-stack">${items.length ? items.map(renderCard).join("") : `<div class="empty-column">No matching cases</div>`}</div>
      </section>`;
    }).join("");
    bindCards();
    updateFilterCount();
  }

  function documentParty(item) {
    return item.links.person_name || item.links.organization_name || item.links.deal_title || item.links.project_title || item.source.label || "Company document";
  }

  function documentNeedsReview(item) {
    return ["draft", "review", "declined", "unavailable"].includes(item.status) || (item.approval_required && !["signed", "archived"].includes(item.status));
  }

  function documentIsExpiring(item) {
    if (!item.expires_at) return false;
    const expires = new Date(item.expires_at).valueOf();
    return Number.isFinite(expires) && expires >= Date.now() && expires <= Date.now() + (45 * 86400000);
  }

  function visibleDocuments() {
    if (!state.documentData) return [];
    const query = state.documentSearch.trim().toLowerCase();
    return state.documentData.documents.filter((item) => {
      if (state.documentType && item.type !== state.documentType) return false;
      if (state.documentScope === "review" && !documentNeedsReview(item)) return false;
      if (state.documentScope === "approved" && !["shared", "opened", "signed", "archived", "recorded"].includes(item.status)) return false;
      if (state.documentScope === "expiring" && !documentIsExpiring(item)) return false;
      if (!query) return true;
      return [item.id, item.title, item.type, item.status, item.metadata.file_name, item.metadata.invoice_number, item.metadata.unit, item.metadata.building, item.links.person_name, item.links.organization_name, item.links.deal_title, item.links.project_title, item.links.case_key, item.links.bead_id, item.source.label].join(" ").toLowerCase().includes(query);
    });
  }

  function thumbnailUrl(item) {
    if (!item.preview?.available) return "";
    // The revision rides along so a replaced attachment busts the browser cache
    // rather than showing the previous document's first page.
    const revision = item.provenance?.document_revision || item.version || "";
    return `/api/documents/${encodeURIComponent(item.id)}/thumbnail?revision=${encodeURIComponent(revision)}`;
  }

  function documentTile(item) {
    const thumb = thumbnailUrl(item);
    // The badge is the ground state and the render is layered over it once it
    // decodes, so a document that cannot be rendered — or has not been fetched
    // yet — degrades to exactly the previous tile instead of an empty box.
    return `<button class="document-tile ${item.id === state.selectedDocumentId ? "is-selected" : ""}" type="button" data-document-id="${escapeHtml(item.id)}" aria-label="Inspect ${escapeHtml(item.title)}">
      <span class="document-thumb is-${escapeHtml(item.preview_kind)}" data-kind="${escapeHtml(item.preview_kind.replaceAll("_", " "))}">${thumb ? `<img class="document-thumb-render" alt="" loading="lazy" decoding="async" src="${escapeHtml(thumb)}">` : ""}<span class="document-status is-${escapeHtml(item.status)}">${escapeHtml(item.status)}</span><span class="document-version">v${item.version}</span></span>
      <span class="document-tile-copy"><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(documentParty(item))}</small><small>${formatDate(item.updated_at, true)} · ${escapeHtml(item.type.replaceAll("_", " "))}</small></span>
    </button>`;
  }

  function renderDocumentInspector() {
    const item = state.documentData?.documents.find((value) => value.id === state.selectedDocumentId);
    if (!item) {
      $("#documentInspector").innerHTML = `<div class="document-inspector-empty"><span aria-hidden="true">▤</span><strong>Select a document</strong><p>Inspect its source, version, evidence state, client and work links without exposing provider credentials.</p></div>`;
      return;
    }
    const openUrl = safeUrl(item.source.open_url);
    const linked = item.links.deal_title || item.links.project_title || item.links.case_key || "Not linked yet";
    $("#documentInspector").innerHTML = `<div class="document-preview"><div class="document-preview-sheet"><span>${escapeHtml(item.preview_kind.replaceAll("_", " "))}</span><strong>${escapeHtml(item.metadata.file_name || item.title)}</strong></div></div>
      <div class="document-inspector-body"><p class="eyebrow">${escapeHtml(item.type.replaceAll("_", " "))} · version ${item.version}</p><h2>${escapeHtml(item.title)}</h2>
      <div class="document-inspector-tags"><span>${escapeHtml(item.status)}</span><span>${escapeHtml(item.provenance.evidence_state)}</span>${item.approval_required ? "<span>approval controlled</span>" : ""}</div>
      <dl class="document-facts">
        <div><dt>Relationship</dt><dd>${escapeHtml(documentParty(item))}</dd></div><div><dt>Linked work</dt><dd>${escapeHtml(linked)}</dd></div>
        <div><dt>Beads</dt><dd>${escapeHtml(item.links.bead_id || "Not linked")}</dd></div><div><dt>Source</dt><dd>${escapeHtml(item.source.label)}</dd></div>
        <div><dt>Updated</dt><dd>${formatDate(item.updated_at, true)}</dd></div><div><dt>Expires</dt><dd>${formatDate(item.expires_at, true)}</dd></div>
        <div><dt>Size</dt><dd>${formatBytes(item.metadata.size_bytes)}</dd></div><div><dt>Pages</dt><dd>${escapeHtml(item.metadata.page_count || "Not recorded")}</dd></div>
      </dl>
      <div class="document-provenance"><strong>Evidence provenance</strong><br>${escapeHtml(item.provenance.source)} · ${escapeHtml(item.provenance.evidence_state)}. Storage references and signed URLs are withheld from this view.</div>
      ${item.approval_required ? `<div class="document-approval"><strong>Protected document</strong><br>Pricing, terms, recipient, signature, sharing and version changes require exact approval.</div>` : ""}
      <div class="document-inspector-actions"><button class="document-review-launch" type="button" data-review-document="${escapeHtml(item.id)}">Review evidence</button><a class="${openUrl ? "" : "is-disabled"}" href="${escapeHtml(openUrl || "#")}" target="_blank" rel="noreferrer">Open source</a><button type="button" data-copy-document="${escapeHtml(item.id)}">Copy command</button></div></div>`;
    const copy = $("[data-copy-document]");
    if (copy) copy.addEventListener("click", async () => {
      const command = `Review document ${item.id} with its linked client, case and Beads evidence`;
      try { await navigator.clipboard.writeText(command); toast("Document review command copied"); }
      catch (_) { toast(command); }
    });
    const review = $("[data-review-document]");
    if (review) review.addEventListener("click", () => openDocumentReview(item.id));
  }

  function currentDocument() {
    return state.documentData?.documents.find((item) => item.id === state.selectedDocumentId) || null;
  }

  function extractionFactsHtml(item) {
    const extraction = item.extraction || { status: "not_started", facts: [] };
    if (extraction.status === "not_started") return `<div class="evidence-empty"><strong>No facts extracted yet</strong><p>Run the local extractor to find invoice numbers, units, totals and dates. Results remain proposals until you approve each exact value.</p></div>`;
    if (!extraction.facts?.length) return `<div class="evidence-empty"><strong>No structured facts found</strong><p>The file was inspected, but no supported fact pattern was detected. Nothing was promoted into company memory.</p></div>`;
    return `<div class="extracted-fact-list">${extraction.facts.map((fact) => {
      const hasDraft = Object.prototype.hasOwnProperty.call(state.documentDraftValues, fact.fact_id);
      const selected = hasDraft ? state.documentDraftValues[fact.fact_id] : fact.selected_is_null ? null : fact.selected_value ?? fact.proposed_value;
      const modified = selected === null || String(selected) !== String(fact.proposed_value);
      const citation = fact.page_number ? `Page ${fact.page_number}` : "Page unavailable";
      return `<article class="extracted-fact is-${escapeHtml(fact.review_status)} ${fact.fact_id === state.selectedFactId ? "is-selected" : ""} ${modified ? "is-modified" : ""} ${selected === null ? "is-null" : ""}" data-fact-card="${escapeHtml(fact.fact_id)}" data-field-key="${escapeHtml(fact.field_key)}" tabindex="0">
        <button class="fact-source" type="button" data-select-fact="${escapeHtml(fact.fact_id)}"><span>${escapeHtml(fact.field_key.replaceAll("_", " "))}<i aria-label="${modified ? "Edited" : "Unedited"}"></i></span><span class="fact-type">text</span><b>${Math.round(Number(fact.confidence || 0) * 100)}%</b></button>
        <div class="fact-compare"><div><span>Proposed</span><p>${escapeHtml(fact.proposed_value)}</p></div><label><span>Reviewed</span><input data-fact-value="${escapeHtml(fact.fact_id)}" value="${escapeHtml(selected === null ? "" : selected)}" placeholder="${selected === null ? "NULL" : ""}" ${fact.review_status !== "proposed" ? "disabled" : ""}></label></div>
        <div class="fact-citation"><span>${escapeHtml(citation)} · source region ${fact.bbox && Object.keys(fact.bbox).length ? "recorded" : "unavailable"}</span><i>${escapeHtml(fact.sensitivity)}</i></div>
        <p>${escapeHtml(fact.source_text || "No text excerpt retained")}</p>
        ${fact.review_status === "proposed" ? `<div class="fact-edit-actions"><button type="button" data-reset-fact="${escapeHtml(fact.fact_id)}" aria-label="Undo ${escapeHtml(fact.field_key)}">Undo</button><button type="button" data-null-fact="${escapeHtml(fact.fact_id)}" aria-label="Set ${escapeHtml(fact.field_key)} to null">Set NULL</button></div><div class="fact-actions"><button type="button" data-review-fact="${escapeHtml(fact.fact_id)}" data-decision="approved">Approve exact value</button><button type="button" data-review-fact="${escapeHtml(fact.fact_id)}" data-decision="rejected">Reject</button></div>` : `<div class="fact-decision is-${escapeHtml(fact.review_status)}">${escapeHtml(fact.review_status)}${fact.reviewed_by ? ` by ${escapeHtml(fact.reviewed_by)}` : ""}</div>`}
      </article>`;
    }).join("")}</div>`;
  }

  function extractionJsonHtml(item) {
    const facts = item.extraction?.facts || [];
    const proposed = Object.fromEntries(facts.map((fact) => [fact.field_key, fact.proposed_value]));
    const reviewed = Object.fromEntries(facts.map((fact) => [fact.field_key, Object.prototype.hasOwnProperty.call(state.documentDraftValues, fact.fact_id) ? state.documentDraftValues[fact.fact_id] : fact.selected_is_null ? null : fact.selected_value ?? fact.proposed_value]));
    return `<div class="evidence-json-diff"><section><header>Proposed JSON</header><pre>${escapeHtml(JSON.stringify(proposed, null, 2))}</pre></section><section><header>Reviewed JSON</header><pre>${escapeHtml(JSON.stringify(reviewed, null, 2))}</pre></section></div>`;
  }

  function previewPlaceholder(item) {
    const preview = item.preview || {};
    if (!preview.available) return `<div class="preview-unavailable"><span aria-hidden="true">▤</span><strong>Secure preview unavailable</strong><p>${item.source.kind === "crm_document" ? "This CRM connector currently supplies metadata only." : "Only validated PDF, JPEG, PNG and WebP attachments up to 15 MB can be previewed."}</p></div>`;
    return `<div class="preview-gate"><span aria-hidden="true">⌁</span><strong>Preview bytes stay private</strong><p>A 90-second same-origin ticket will fetch this file directly from Outlook. It will not be cached by MailOps or the service worker.</p><button type="button" data-load-preview="${escapeHtml(item.id)}">Load secure preview</button></div>`;
  }

  function renderDocumentReview() {
    const item = currentDocument();
    if (!item) return;
    const extraction = item.extraction || { status: "not_started", facts: [] };
    const revision = extraction.document_revision || item.provenance.document_revision || "metadata revision";
    $("#documentReviewKicker").textContent = `${item.source.label} · ${item.type.replaceAll("_", " ")}`;
    $("#documentReviewTitle").textContent = item.title;
    $("#documentReviewSubtitle").textContent = `${documentParty(item)} · ${formatBytes(item.metadata.size_bytes)} · ${item.status}`;
    let paneSize = Number(localStorage.getItem("mailops-evidence-review-pane") || 42);
    if (!Number.isFinite(paneSize)) paneSize = 42;
    paneSize = Math.max(30, Math.min(60, paneSize));
    $("#documentReviewBody").innerHTML = `<div class="evidence-provenance-ribbon"><span><b>Source</b>${escapeHtml(item.provenance.source)}</span><span><b>Document revision</b><code>${escapeHtml(compactId(revision))}</code></span><span><b>Extraction</b>${escapeHtml(extraction.status)}${extraction.extraction_revision ? ` · r${extraction.extraction_revision}` : ""}</span><span><b>Authority</b>Proposals only until reviewed</span></div>
      <div class="evidence-review-grid" style="--evidence-right:${paneSize}%"><section class="evidence-source-pane"><header><div><span>Source evidence</span><small>${escapeHtml(item.preview_kind)} · ${escapeHtml(item.metadata.content_type || "type unverified")}</small></div><div class="evidence-viewer-controls"><button type="button" data-page-previous aria-label="Previous page" disabled>←</button><label>Page <input data-preview-page inputmode="numeric" value="1" aria-label="Page number" disabled> of <span data-preview-pages>${extraction.page_count || item.metadata.page_count || "–"}</span></label><button type="button" data-page-next aria-label="Next page" disabled>→</button><select data-preview-zoom aria-label="PDF zoom" disabled><option value="page-width">Fit width</option><option value="75">75%</option><option value="100">100%</option><option value="125">125%</option><option value="150">150%</option><option value="200">200%</option></select></div></header><div class="secure-preview-stage" id="securePreviewStage">${previewPlaceholder(item)}</div></section>
      <button class="evidence-splitter" type="button" role="separator" aria-orientation="vertical" aria-label="Resize evidence and review panes" aria-valuemin="30" aria-valuemax="60" aria-valuenow="${paneSize}"></button>
      <aside class="evidence-facts-pane"><header><div><div class="evidence-mode-tabs" role="tablist"><button type="button" role="tab" data-evidence-mode="form" class="${state.documentReviewMode === "form" ? "is-active" : ""}" aria-selected="${state.documentReviewMode === "form"}">Form</button><button type="button" role="tab" data-evidence-mode="json" class="${state.documentReviewMode === "json" ? "is-active" : ""}" aria-selected="${state.documentReviewMode === "json"}">JSON</button></div><small>${extraction.facts?.length || 0} proposals · ${extraction.page_count || item.metadata.page_count || 0} pages</small></div>${item.preview?.available ? `<button type="button" data-extract-document="${escapeHtml(item.id)}">${extraction.status === "not_started" ? "Extract facts" : "Re-extract"}</button>` : ""}</header><div class="evidence-review-note"><strong>Human review boundary</strong><p>Approving a fact records the exact document revision, extraction revision and selected value. It does not pay, send, sign, share or change Outlook or CRM.</p></div>${state.documentReviewMode === "json" ? extractionJsonHtml(item) : extractionFactsHtml(item)}</aside></div>`;
    bindDocumentReviewActions(item);
  }

  function openDocumentReview(documentId, { loadPreview = false } = {}) {
    state.selectedDocumentId = documentId;
    const item = currentDocument();
    state.selectedFactId = item?.extraction?.facts?.[0]?.fact_id || null;
    state.documentReviewMode = "form";
    state.documentDraftValues = Object.fromEntries((item?.extraction?.facts || []).map((fact) => [fact.fact_id, fact.selected_is_null ? null : fact.selected_value ?? fact.proposed_value]));
    const overlay = $("#documentReviewOverlay");
    overlay.hidden = false;
    overlay.setAttribute("aria-hidden", "false");
    document.body.classList.add("has-document-review");
    renderDocumentReview();
    overlay.querySelector("[data-close-document-review]").focus();
    // Opening straight onto the document is itself the operator asking for the
    // bytes, so the gate has already been answered — but only fetch what can
    // actually be shown, and leave the explanatory placeholder in place
    // otherwise instead of failing into an error card.
    if (loadPreview && item?.preview?.available) loadSecurePreview(item);
  }

  function closeDocumentReview() {
    const overlay = $("#documentReviewOverlay");
    overlay.hidden = true;
    overlay.setAttribute("aria-hidden", "true");
    document.body.classList.remove("has-document-review");
  }

  async function loadSecurePreview(item) {
    const stage = $("#securePreviewStage");
    if (!stage) return;
    stage.innerHTML = `<div class="preview-loading"><i></i><strong>Verifying file bytes…</strong><p>Checking size and actual MIME type before display.</p></div>`;
    try {
      const ticket = await api(`/api/documents/${encodeURIComponent(item.id)}/preview-ticket`, { method: "POST", body: "{}" });
      if (item.preview_kind === "image") {
        stage.innerHTML = `<div class="evidence-image-wrap"><img alt="Preview of ${escapeHtml(item.title)}"><span class="evidence-highlight" hidden></span></div>`;
        stage.querySelector("img").src = ticket.url;
      } else {
        stage.dataset.previewPage = "1";
        stage.dataset.previewZoom = "page-width";
        await renderPdfDocument(item, ticket.url);
      }
      stage.dataset.previewUrl = ticket.url;
      stage.dataset.previewKind = item.preview_kind;
      if (item.preview_kind === "pdf") {
        $$('[data-page-previous], [data-page-next], [data-preview-page], [data-preview-zoom]').forEach((control) => { control.disabled = false; });
      }
      highlightSelectedFact();
    } catch (error) {
      stage.innerHTML = `<div class="preview-unavailable is-error"><span aria-hidden="true">!</span><strong>Preview could not be opened</strong><p>${escapeHtml(error.message)}</p><button type="button" data-load-preview="${escapeHtml(item.id)}">Try again</button></div>`;
      stage.querySelector("[data-load-preview]")?.addEventListener("click", () => loadSecurePreview(item));
    }
  }

  // -- PDF rendering -----------------------------------------------------
  // The browser's built-in viewer will not display these documents inside the
  // evidence pane: it loads, paints its backdrop, and never renders a page. The
  // engine is therefore vendored and driven directly, which also buys a text
  // layer (selection, copy, find) and lets a fact's bbox be drawn over the exact
  // page it came from — neither of which an opaque plugin allowed.
  let pdfEnginePromise = null;
  function pdfEngine() {
    if (!pdfEnginePromise) {
      pdfEnginePromise = import("/vendor/pdfjs/pdf.min.mjs").then((library) => {
        library.GlobalWorkerOptions.workerSrc = "/vendor/pdfjs/pdf.worker.min.mjs";
        return library;
      });
    }
    return pdfEnginePromise;
  }

  const pdfView = { doc: null, pages: [], scale: 1, token: 0 };

  async function renderPdfDocument(item, ticketUrl) {
    const stage = $("#securePreviewStage");
    if (!stage) return;
    const token = ++pdfView.token;
    stage.innerHTML = `<div class="pdf-scroll" id="pdfScroll"></div>`;
    const container = $("#pdfScroll");
    try {
      const library = await pdfEngine();
      // Fetched once here rather than handing the engine the URL: the preview
      // ticket is single-use-ish and short-lived, so exactly one read of it must
      // satisfy the whole document.
      const response = await fetch(ticketUrl, { cache: "no-store" });
      if (!response.ok) throw new Error("The document could not be read from Outlook");
      const bytes = new Uint8Array(await response.arrayBuffer());
      if (token !== pdfView.token) return;
      const doc = await library.getDocument({
        data: bytes,
        standardFontDataUrl: "/vendor/pdfjs/standard_fonts/",
        isEvalSupported: false,
      }).promise;
      if (token !== pdfView.token) { doc.destroy(); return; }
      pdfView.doc = doc;
      pdfView.pages = [];
      const label = $("[data-preview-pages]");
      if (label) label.textContent = String(doc.numPages);
      stage.dataset.previewPageCount = String(doc.numPages);
      for (let number = 1; number <= doc.numPages; number += 1) {
        const holder = document.createElement("div");
        holder.className = "pdf-page";
        holder.dataset.pageNumber = String(number);
        holder.innerHTML = `<canvas></canvas><div class="textLayer"></div><span class="evidence-highlight" hidden></span>`;
        container.appendChild(holder);
        pdfView.pages.push(holder);
      }
      await sizePdfPages(item);
      observePdfPages(library, token);
      watchPdfScroll();
      highlightSelectedFact();
    } catch (error) {
      if (token !== pdfView.token) return;
      stage.innerHTML = `<div class="preview-unavailable is-error"><span aria-hidden="true">!</span><strong>Preview could not be opened</strong><p>${escapeHtml(error.message)}</p><button type="button" data-load-preview="${escapeHtml(item.id)}">Try again</button></div>`;
      stage.querySelector("[data-load-preview]")?.addEventListener("click", () => loadSecurePreview(item));
    }
  }

  async function sizePdfPages() {
    // Reserve each page's true aspect ratio up front so the column has its final
    // height before anything is rasterised; otherwise lazily-rendered pages
    // reflow the scroll position out from under the reader.
    const container = $("#pdfScroll");
    if (!container || !pdfView.doc) return;
    const width = container.clientWidth - 24;
    for (const holder of pdfView.pages) {
      const page = await pdfView.doc.getPage(Number(holder.dataset.pageNumber));
      const unscaled = page.getViewport({ scale: 1 });
      const scale = (width / unscaled.width) * pdfView.scale;
      const viewport = page.getViewport({ scale });
      holder.style.width = `${Math.floor(viewport.width)}px`;
      holder.style.height = `${Math.floor(viewport.height)}px`;
      holder.dataset.rendered = "";
    }
  }

  function observePdfPages(library, token) {
    // Only pages near the viewport are rasterised. A 40-page report should cost
    // what the reader actually looks at, not 40 canvases up front.
    const container = $("#pdfScroll");
    if (!container) return;
    const observer = new IntersectionObserver((entries) => {
      if (token !== pdfView.token) { observer.disconnect(); return; }
      entries.filter((entry) => entry.isIntersecting).forEach((entry) => renderPdfPage(library, entry.target, token));
    }, { root: container, rootMargin: "200% 0px" });
    pdfView.pages.forEach((holder) => observer.observe(holder));
  }

  async function renderPdfPage(library, holder, token) {
    if (holder.dataset.rendered === "1" || holder.dataset.rendered === "busy") return;
    holder.dataset.rendered = "busy";
    try {
      const page = await pdfView.doc.getPage(Number(holder.dataset.pageNumber));
      if (token !== pdfView.token) return;
      const canvas = holder.querySelector("canvas");
      const ratio = window.devicePixelRatio || 1;
      const scale = holder.clientWidth / page.getViewport({ scale: 1 }).width;
      const viewport = page.getViewport({ scale });
      canvas.width = Math.floor(viewport.width * ratio);
      canvas.height = Math.floor(viewport.height * ratio);
      canvas.style.width = "100%";
      canvas.style.height = "100%";
      await page.render({
        canvasContext: canvas.getContext("2d", { alpha: false }),
        viewport,
        transform: ratio === 1 ? null : [ratio, 0, 0, ratio, 0, 0],
      }).promise;
      if (token !== pdfView.token) return;
      const layer = holder.querySelector(".textLayer");
      layer.replaceChildren();
      layer.style.setProperty("--total-scale-factor", String(scale));
      const text = new library.TextLayer({
        textContentSource: page.streamTextContent(),
        container: layer,
        viewport,
      });
      await text.render();
      holder.dataset.rendered = "1";
    } catch (error) {
      holder.dataset.rendered = "";
    }
  }

  function watchPdfScroll() {
    const container = $("#pdfScroll");
    if (!container) return;
    container.addEventListener("scroll", () => {
      const middle = container.scrollTop + container.clientHeight / 2;
      const current = pdfView.pages.findIndex((holder) => holder.offsetTop + holder.offsetHeight > middle);
      const page = current < 0 ? pdfView.pages.length : current + 1;
      const stage = $("#securePreviewStage");
      if (stage) stage.dataset.previewPage = String(page);
      const input = $("[data-preview-page]");
      if (input && document.activeElement !== input) input.value = String(page);
    }, { passive: true });
  }

  async function applyPreviewZoom(zoom) {
    // Zoom re-lays-out and re-rasterises rather than scaling pixels, so text
    // stays crisp at any magnification.
    pdfView.scale = zoom === "page-width" ? 1 : (Number(zoom) || 100) / 100;
    await sizePdfPages();
    const library = await pdfEngine();
    pdfView.pages.forEach((holder) => { holder.dataset.rendered = ""; });
    const container = $("#pdfScroll");
    if (!container) return;
    pdfView.pages
      .filter((holder) => holder.offsetTop < container.scrollTop + container.clientHeight * 2)
      .forEach((holder) => renderPdfPage(library, holder, pdfView.token));
  }

  function updatePdfView(page, zoom) {
    const stage = $("#securePreviewStage");
    const item = currentDocument();
    if (!stage || !item || stage.dataset.previewKind !== "pdf") return;
    const maximum = Number(stage.dataset.previewPageCount || item.extraction?.page_count || item.metadata.page_count || 0);
    const nextPage = Math.max(1, maximum ? Math.min(maximum, Number(page) || 1) : Number(page) || 1);
    const nextZoom = zoom || stage.dataset.previewZoom || "page-width";
    stage.dataset.previewZoom = nextZoom;
    const input = $("[data-preview-page]");
    if (input) input.value = String(nextPage);
    if (String(nextPage) === stage.dataset.previewPage) {
      applyPreviewZoom(nextZoom);
      return;
    }
    stage.dataset.previewPage = String(nextPage);
    pdfView.pages[nextPage - 1]?.scrollIntoView({ behavior: "smooth", block: "start" });
  }

  function highlightSelectedFact() {
    const item = currentDocument();
    const stage = $("#securePreviewStage");
    const fact = item?.extraction?.facts?.find((value) => value.fact_id === state.selectedFactId);
    if (!stage || !fact) return;
    if (stage.dataset.previewKind === "pdf" && fact.page_number) {
      updatePdfView(fact.page_number, stage.dataset.previewZoom || "page-width");
    }
    // Each page carries its own marker now, so a citation lands on the page it
    // was extracted from instead of on whatever the pane happens to be showing.
    stage.querySelectorAll(".evidence-highlight").forEach((node) => { node.hidden = true; });
    const marker = stage.dataset.previewKind === "pdf"
      ? pdfView.pages[Number(fact.page_number || 1) - 1]?.querySelector(".evidence-highlight")
      : stage.querySelector(".evidence-highlight");
    if (marker && fact.bbox && Object.keys(fact.bbox).length) {
      marker.hidden = false;
      marker.style.left = `${Number(fact.bbox.x) * 100}%`;
      marker.style.top = `${Number(fact.bbox.y) * 100}%`;
      marker.style.width = `${Number(fact.bbox.width) * 100}%`;
      marker.style.height = `${Number(fact.bbox.height) * 100}%`;
    }
  }

  function bindDocumentReviewActions(item) {
    $$('[data-evidence-mode]').forEach((button) => button.addEventListener("click", () => {
      state.documentReviewMode = button.dataset.evidenceMode;
      renderDocumentReview();
    }));
    const grid = $(".evidence-review-grid");
    const splitter = $(".evidence-splitter");
    if (grid && splitter) {
      const setPaneSize = (value) => {
        const next = Math.max(30, Math.min(60, value));
        grid.style.setProperty("--evidence-right", `${next}%`);
        splitter.setAttribute("aria-valuenow", String(Math.round(next)));
        localStorage.setItem("mailops-evidence-review-pane", String(next));
      };
      splitter.addEventListener("pointerdown", (event) => {
        event.preventDefault();
        splitter.setPointerCapture?.(event.pointerId);
        const move = (moveEvent) => {
          const bounds = grid.getBoundingClientRect();
          setPaneSize(((bounds.right - moveEvent.clientX) / bounds.width) * 100);
        };
        const stop = () => { window.removeEventListener("pointermove", move); window.removeEventListener("pointerup", stop); };
        window.addEventListener("pointermove", move);
        window.addEventListener("pointerup", stop);
      });
      splitter.addEventListener("keydown", (event) => {
        if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
        event.preventDefault();
        const current = Number(splitter.getAttribute("aria-valuenow") || 42);
        setPaneSize(current + (event.key === "ArrowLeft" ? 2 : -2));
      });
    }
    $("[data-load-preview]")?.addEventListener("click", () => loadSecurePreview(item));
    $("[data-page-previous]")?.addEventListener("click", () => updatePdfView(Number($("#securePreviewStage")?.dataset.previewPage || 1) - 1));
    $("[data-page-next]")?.addEventListener("click", () => updatePdfView(Number($("#securePreviewStage")?.dataset.previewPage || 1) + 1));
    $("[data-preview-page]")?.addEventListener("change", (event) => updatePdfView(event.target.value));
    $("[data-preview-zoom]")?.addEventListener("change", (event) => updatePdfView($("#securePreviewStage")?.dataset.previewPage || 1, event.target.value));
    $("[data-extract-document]")?.addEventListener("click", async (event) => {
      const button = event.currentTarget;
      button.disabled = true;
      button.textContent = "Extracting…";
      try {
        item.extraction = await api(`/api/documents/${encodeURIComponent(item.id)}/extract`, { method: "POST", body: "{}" });
        item.metadata.page_count = item.extraction.page_count;
        item.version = item.extraction.extraction_revision;
        item.status = item.extraction.facts.length ? "review" : "recorded";
        toast(`${item.extraction.facts.length} facts proposed for review`);
        renderDocumentReview();
        renderDocuments();
      } catch (error) { toast(error.message); button.disabled = false; button.textContent = "Extract facts"; }
    });
    $$('[data-select-fact]').forEach((button) => button.addEventListener("click", () => {
      state.selectedFactId = button.dataset.selectFact;
      $$('[data-fact-card]').forEach((card) => card.classList.toggle("is-selected", card.dataset.factCard === state.selectedFactId));
      highlightSelectedFact();
    }));
    $$('[data-fact-card]').forEach((card) => {
      const focusCitation = () => {
        state.selectedFactId = card.dataset.factCard;
        $$('[data-fact-card]').forEach((value) => value.classList.toggle("is-selected", value === card));
        highlightSelectedFact();
      };
      card.addEventListener("mouseenter", focusCitation);
      card.addEventListener("focusin", focusCitation);
    });
    $$('[data-fact-value]').forEach((input) => input.addEventListener("input", () => {
      state.documentDraftValues[input.dataset.factValue] = input.value;
      const fact = item.extraction?.facts?.find((value) => value.fact_id === input.dataset.factValue);
      input.closest("[data-fact-card]")?.classList.remove("is-null");
      input.placeholder = "";
      input.closest("[data-fact-card]")?.classList.toggle("is-modified", Boolean(fact && input.value !== String(fact.proposed_value)));
    }));
    $$('[data-reset-fact]').forEach((button) => button.addEventListener("click", () => {
      const fact = item.extraction?.facts?.find((value) => value.fact_id === button.dataset.resetFact);
      const input = $(`[data-fact-value="${CSS.escape(button.dataset.resetFact)}"]`);
      if (!fact || !input) return;
      input.value = fact.proposed_value;
      state.documentDraftValues[fact.fact_id] = fact.proposed_value;
      input.closest("[data-fact-card]")?.classList.remove("is-modified");
      input.closest("[data-fact-card]")?.classList.remove("is-null");
      input.placeholder = "";
    }));
    $$('[data-null-fact]').forEach((button) => button.addEventListener("click", () => {
      const input = $(`[data-fact-value="${CSS.escape(button.dataset.nullFact)}"]`);
      if (!input) return;
      input.value = "";
      input.placeholder = "NULL";
      state.documentDraftValues[button.dataset.nullFact] = null;
      input.closest("[data-fact-card]")?.classList.add("is-modified");
      input.closest("[data-fact-card]")?.classList.add("is-null");
    }));
    $$('[data-review-fact]').forEach((button) => button.addEventListener("click", async () => {
      const factId = button.dataset.reviewFact;
      const extraction = item.extraction;
      const hasDraft = Object.prototype.hasOwnProperty.call(state.documentDraftValues, factId);
      const value = hasDraft ? state.documentDraftValues[factId] : $(`[data-fact-value="${CSS.escape(factId)}"]`).value;
      button.disabled = true;
      try {
        item.extraction = await api(`/api/documents/${encodeURIComponent(item.id)}/facts/${encodeURIComponent(factId)}/review`, { method: "POST", body: JSON.stringify({ decision: button.dataset.decision, selected_value: value === null ? "" : value, selected_is_null: value === null, document_revision: extraction.document_revision, extraction_revision: extraction.extraction_revision, reviewer: "Operator" }) });
        item.status = item.extraction.facts.some((fact) => fact.review_status === "proposed") ? "review" : "recorded";
        toast(`Fact ${button.dataset.decision}`);
        renderDocumentReview();
        renderDocuments();
      } catch (error) { toast(error.message); button.disabled = false; }
    }));
  }

  function renderDocuments() {
    if (!state.documentData) return;
    const counts = state.documentData.counts;
    $("#documentAll").textContent = counts.all;
    $("#documentReview").textContent = counts.review;
    $("#documentApproved").textContent = counts.approved;
    $("#documentExpiring").textContent = counts.expiring;
    const franken = state.documentData.capabilities?.extractors?.frankenocr;
    $("#documentOcrStatus").textContent = franken?.available
      ? "Local OCR · FrankenOCR fallback ready"
      : "Local OCR · FrankenOCR optional / not installed";
    const types = [...new Set(state.documentData.documents.map((item) => item.type))].sort();
    const typeSelect = $("#documentType");
    const currentOptions = [...typeSelect.options].slice(1).map((option) => option.value).join("|");
    if (currentOptions !== types.join("|")) typeSelect.innerHTML = `<option value="">All types</option>${types.map((type) => `<option value="${escapeHtml(type)}">${escapeHtml(type.replaceAll("_", " "))}</option>`).join("")}`;
    typeSelect.value = state.documentType;
    const items = visibleDocuments();
    if (state.selectedDocumentId && !items.some((item) => item.id === state.selectedDocumentId)) state.selectedDocumentId = items[0]?.id || null;
    if (!state.selectedDocumentId && items.length) state.selectedDocumentId = items[0].id;
    const results = $("#documentResults");
    results.classList.toggle("is-list", state.documentView === "list");
    results.innerHTML = items.length ? items.map(documentTile).join("") : `<div class="empty-column">No documents match this view. Outlook attachment bundles appear after the next message sync; CRM files appear after a provider is connected.</div>`;
    $$('[data-document-id]').forEach((button) => button.addEventListener("click", () => {
      if (state.selectedDocumentId === button.dataset.documentId) return;
      state.selectedDocumentId = button.dataset.documentId;
      renderDocuments();
    }));
    // Promote the render over the placeholder only once it has decoded. Bound in
    // JS rather than an inline onload because script-src is 'self' with no
    // 'unsafe-inline'. A tile whose document cannot be rendered stays on its
    // badge, which is why nothing is done on error.
    $$(".document-thumb-render").forEach((image) => {
      const reveal = () => image.parentElement?.classList.add("has-render");
      if (image.complete && image.naturalWidth) reveal();
      else image.addEventListener("load", reveal, { once: true });
    });
    renderDocumentInspector();
  }

  function switchDesktopView(view) {
    state.desktopView = ["documents", "deals"].includes(view) ? view : "board";
    $("#documentWorkspace").hidden = state.desktopView !== "documents";
    $("#dealWorkspace").hidden = state.desktopView !== "deals";
    $$(".desktop-surface").forEach((element) => { if (!element.classList.contains("workspace-header")) element.hidden = state.desktopView !== "board"; });
    const crumb = { board: "Email operations", documents: "Documents & evidence", deals: "Deals & follow-ups" };
    $("#breadcrumbCompany").nextElementSibling.nextElementSibling.textContent = crumb[state.desktopView];
    $$(".rail-item").forEach((button) => button.classList.toggle("is-active", button.dataset.desktopView === state.desktopView));
    if (state.desktopView === "documents") renderDocuments();
    if (state.desktopView === "deals") renderDeals();
  }

  const DEAL_STATE_LABELS = { on_track: "On track", stale: "Stale", overdue: "Overdue", rotting: "No next action" };

  async function openDealDrawer(dealId) {
    const drawer = $("#dealDrawer");
    drawer.classList.add("is-open");
    drawer.setAttribute("aria-hidden", "false");
    drawer.removeAttribute("inert");
    $("#dealDrawerBody").innerHTML = `<p class="drawer-loading">Loading…</p>`;
    try {
      const detail = await api(`/api/deals/${encodeURIComponent(dealId)}`);
      renderDealDrawer(detail);
    } catch (error) {
      $("#dealDrawerBody").innerHTML = `<p class="drawer-loading">${escapeHtml(error.message)}</p>`;
    }
  }

  function closeDealDrawer() {
    const drawer = $("#dealDrawer");
    drawer.classList.remove("is-open");
    drawer.setAttribute("aria-hidden", "true");
    drawer.setAttribute("inert", "");
  }

  function renderDealDrawer(detail) {
    const deal = detail.deal;
    const health = deal.health || {};
    const client = detail.client;
    $("#dealDrawerKicker").textContent = `${health.stage || deal.stage_id} · ${DEAL_STATE_LABELS[health.state] || deal.status}`;
    $("#dealDrawerTitle").textContent = deal.title;
    const dueValue = deal.next_action_due_at ? new Date(deal.next_action_due_at).toISOString().slice(0, 16) : "";
    // Everything editable sits at the top, one control per decision, big
    // targets: this is the in-the-car surface. Lists of evidence come after.
    $("#dealDrawerBody").innerHTML = `
      <div class="deal-edit-block">
        <label class="drawer-field">Stage
          <select id="dealStageSelect">${detail.stages.map((stage) =>
            `<option value="${escapeHtml(stage.stage_id)}" ${stage.stage_id === deal.stage_id ? "selected" : ""}>${escapeHtml(stage.name)}${stage.terminal_outcome !== "none" ? " (closes the deal)" : ""}</option>`).join("")}</select>
        </label>
        <label class="drawer-field">Next action
          <input id="dealActionInput" value="${escapeHtml(deal.next_action || "")}" placeholder="${escapeHtml(health.suggested_action || "What happens next?")}">
        </label>
        <label class="drawer-field">Due
          <input id="dealDueInput" type="datetime-local" value="${dueValue}">
        </label>
        <div class="deal-edit-actions">
          ${health.suggested_action && !deal.next_action ? `<button type="button" id="dealUseSuggestion">Use: ${escapeHtml(health.suggested_action)}</button>` : ""}
          <button type="button" id="dealSaveAction">Save next action</button>
        </div>
        <p class="deal-drawer-hint" id="dealDrawerHint">${health.reason ? escapeHtml(health.reason) : ""}</p>
      </div>
      ${client ? `<h3>Client</h3>
      <div class="deal-edit-block client-edit-block">
        <label class="drawer-field">Name <input id="clientNameInput" value="${escapeHtml(client.person.display_name)}"></label>
        <label class="drawer-field">Email <input id="clientEmailInput" type="email" value="${escapeHtml((client.channels.find((channel) => channel.channel_type === "email") || {}).value || "")}"></label>
        <label class="drawer-field">Phone <input id="clientPhoneInput" type="tel" value="${escapeHtml((client.channels.find((channel) => channel.channel_type === "phone") || {}).value || "")}" placeholder="e.g. 514 555 1234"></label>
        <label class="drawer-field">Areas they like <input id="clientAreasInput" value="${escapeHtml((client.person.preferred_areas || []).join(", "))}" placeholder="e.g. Rosemont, Villeray, Plateau"></label>
        <div class="deal-edit-actions"><button type="button" id="clientSaveButton">Save client</button></div>
        <p class="deal-drawer-hint" id="clientEditHint"></p>
      </div>
      ${client.visits.length ? `<h3>Visits</h3>${client.visits.slice(0, 5).map((visit) => `<p class="deal-list-line">${escapeHtml(visit.subject)} — ${escapeHtml(visit.outcome || visit.status)}</p>`).join("")}` : ""}
      ${client.documents.length ? `<h3>Documents</h3>${client.documents.slice(0, 6).map((doc) => `<p class="deal-list-line">${escapeHtml(doc.title)}</p>`).join("")}` : ""}
      ${client.cases.length ? `<h3>Email cases</h3>${client.cases.slice(0, 5).map((item) => `<p class="deal-list-line">${escapeHtml(item.title)}</p>`).join("")}` : ""}` : ""}
    `;
    $("#dealStageSelect").addEventListener("change", async (event) => {
      const stageId = event.target.value;
      const chosen = detail.stages.find((stage) => stage.stage_id === stageId);
      let lossReason = "";
      if (chosen?.terminal_outcome === "lost") {
        lossReason = prompt("Why was it lost? (optional)") || "";
      }
      try {
        await api(`/api/deals/${encodeURIComponent(deal.deal_id)}/move`, {
          method: "POST",
          body: JSON.stringify({ stage_id: stageId, loss_reason: lossReason, by: "Operator" }),
        });
        await loadData({ quiet: true });
        renderDeals();
        openDealDrawer(deal.deal_id);
      } catch (error) {
        $("#dealDrawerHint").textContent = error.message;
      }
    });
    const saveAction = async (action) => {
      const due = $("#dealDueInput").value;
      try {
        await api(`/api/deals/${encodeURIComponent(deal.deal_id)}/next-action`, {
          method: "POST",
          body: JSON.stringify({
            action, due_at: due ? new Date(due).toISOString() : "", by: "Operator",
          }),
        });
        await loadData({ quiet: true });
        renderDeals();
        openDealDrawer(deal.deal_id);
      } catch (error) {
        $("#dealDrawerHint").textContent = error.message;
      }
    };
    $("#dealSaveAction").addEventListener("click", () => saveAction($("#dealActionInput").value.trim()));
    $("#dealUseSuggestion")?.addEventListener("click", () => saveAction(health.suggested_action));
    $("#clientSaveButton")?.addEventListener("click", async () => {
      const hint = $("#clientEditHint");
      hint.textContent = "";
      try {
        const result = await api(`/api/clients/${encodeURIComponent(deal.person_id)}/update`, {
          method: "POST",
          body: JSON.stringify({
            display_name: $("#clientNameInput").value,
            email: $("#clientEmailInput").value,
            phone: $("#clientPhoneInput").value,
            preferred_areas: $("#clientAreasInput").value,
            by: "Operator",
          }),
        });
        clientRoster = null; // names or emails may have changed; picker refetches
        hint.style.color = "var(--ledger)";
        hint.textContent = result.unchanged ? "Nothing changed." : "Saved.";
        await loadData({ quiet: true });
        renderDeals();
      } catch (error) {
        hint.style.color = "";
        hint.textContent = error.message;
      }
    });
  }

  let clientRoster = null;
  async function openDealComposer() {
    const composer = $("#dealComposer");
    composer.hidden = false;
    const error = $("#composerError");
    error.textContent = "";
    try {
      // The roster and stage list load on first open, not on page load — 335
      // clients have no business in the boot path of the mail board.
      if (!clientRoster) {
        clientRoster = (await api("/api/clients")).clients;
        $("#clientOptions").innerHTML = clientRoster
          .filter((client) => client.email)
          .map((client) => `<option value="${escapeHtml(client.email)}">${escapeHtml(client.display_name)}</option>`)
          .join("");
      }
      const stageSelect = $("#composerStage");
      if (!stageSelect.options.length) {
        // fieldData may not have arrived yet when the operator is quick; the
        // stage list is too load-bearing to leave empty, so fetch it directly.
        let stages = (state.fieldData?.stages || []);
        if (!stages.length) stages = (await api("/api/field-sales")).stages || [];
        stages.filter((stage) => stage.terminal_outcome === "none")
          .forEach((stage) => stageSelect.add(new Option(stage.name, stage.stage_id)));
      }
      $("#composerClient").focus();
    } catch (failure) {
      // A failed open must say so — a silently empty form is a trap.
      clientRoster = null;
      error.textContent = `${failure.message} — close and try again.`;
    }
  }

  async function submitDealComposer(event) {
    event.preventDefault();
    const error = $("#composerError");
    error.textContent = "";
    const submit = $("#composerSubmit");
    submit.disabled = true;
    try {
      const client = $("#composerClient").value.trim();
      const known = clientRoster?.find((item) =>
        (item.email || "").toLowerCase() === client.toLowerCase());
      await api("/api/deals/create", {
        method: "POST",
        body: JSON.stringify({
          title: $("#composerTitle").value,
          stage_id: $("#composerStage").value,
          person_id: known ? known.person_id : "",
          client_email: known ? "" : client,
          client_name: $("#composerClientName").value,
          value: $("#composerValue").value.trim(),
          next_action: $("#composerAction").value,
        }),
      });
      clientRoster = null; // a new client may exist now; refetch next open
      $("#dealComposer").hidden = true;
      $("#dealComposer").reset();
      await loadData({ quiet: true });
      renderDeals();
    } catch (failure) {
      error.textContent = failure.message;
    } finally {
      submit.disabled = false;
    }
  }

  function dealCard(item) {
    const health = item.health || {};
    const stateKey = health.state || "on_track";
    const due = item.next_action_due_at ? formatDate(item.next_action_due_at, true) : "";
    // The card answers the road question in one glance: who, what next, when —
    // and if the loop is unarmed, the stage's suggested action is one tap away.
    return `<article class="deal-card is-${escapeHtml(stateKey)}" draggable="true" tabindex="0" data-deal-id="${escapeHtml(item.deal_id)}">
      <header><strong>${escapeHtml(item.display_name)}</strong><span class="deal-state is-${escapeHtml(stateKey)}">${escapeHtml(DEAL_STATE_LABELS[stateKey] || stateKey)}</span></header>
      <p class="deal-title">${escapeHtml(item.title)}</p>
      ${item.next_action ? `<p class="deal-next"><b>Next:</b> ${escapeHtml(item.next_action)}${due ? ` <small>· ${escapeHtml(due)}</small>` : ""}</p>` : ""}
      ${health.reason && stateKey !== "on_track" ? `<p class="deal-reason">${escapeHtml(health.reason)}</p>` : ""}
      ${health.suggested_action ? `<button type="button" class="deal-suggest" data-deal-suggest="${escapeHtml(item.deal_id)}" data-suggest-action="${escapeHtml(health.suggested_action)}" data-suggest-days="${health.suggested_due_days || 1}">Schedule: ${escapeHtml(health.suggested_action)}</button>` : ""}
    </article>`;
  }

  function renderDeals() {
    const data = state.fieldData;
    if (!data) return;
    const tally = $("#dealTally");
    const states = data.deal_states || {};
    tally.innerHTML = ["rotting", "overdue", "stale", "on_track"].map((key) =>
      `<span class="deal-tally-chip is-${key}"><b>${states[key] || 0}</b> ${escapeHtml(DEAL_STATE_LABELS[key])}</span>`).join("");
    const board = $("#dealBoard");
    const stages = (data.stages || []).filter((stage) => stage.terminal_outcome === "none");
    const open = (data.clients || []).filter((item) => item.status === "open" && item.health);
    if (!stages.length) {
      board.innerHTML = `<div class="empty-column">No pipeline is seeded yet. Run <code>sales-pipeline-seed</code> to create the real-estate stages.</div>`;
      return;
    }
    board.innerHTML = stages.map((stage) => {
      const deals = open.filter((item) => item.stage_id === stage.stage_id);
      return `<section class="deal-column" data-stage-id="${escapeHtml(stage.stage_id)}"><header><h2>${escapeHtml(stage.name)}</h2><span>${deals.length}</span></header>
        <div class="deal-column-cards">${deals.map(dealCard).join("") || `<div class="deal-empty">No deals at this stage</div>`}</div></section>`;
    }).join("");
    $$(".deal-card").forEach((card) => {
      card.addEventListener("click", (event) => {
        if (event.target.closest("[data-deal-suggest]")) return;
        openDealDrawer(card.dataset.dealId);
      });
      card.addEventListener("keydown", (event) => {
        if (event.key === "Enter") openDealDrawer(card.dataset.dealId);
      });
      card.addEventListener("dragstart", (event) => {
        card.classList.add("is-dragging");
        event.dataTransfer.setData("text/plain", card.dataset.dealId);
        event.dataTransfer.effectAllowed = "move";
      });
      card.addEventListener("dragend", () => card.classList.remove("is-dragging"));
    });
    $$(".deal-column").forEach((column) => {
      column.addEventListener("dragover", (event) => { event.preventDefault(); event.dataTransfer.dropEffect = "move"; column.classList.add("is-dragover"); });
      column.addEventListener("dragleave", (event) => { if (!column.contains(event.relatedTarget)) column.classList.remove("is-dragover"); });
      column.addEventListener("drop", async (event) => {
        event.preventDefault();
        column.classList.remove("is-dragover");
        const dealId = event.dataTransfer.getData("text/plain");
        if (!dealId) return;
        try {
          await api(`/api/deals/${encodeURIComponent(dealId)}/move`, {
            method: "POST",
            body: JSON.stringify({ stage_id: column.dataset.stageId, by: "Operator" }),
          });
          await loadData({ quiet: true });
          renderDeals();
        } catch (error) {
          alert(error.message);
        }
      });
    });
    $$("[data-deal-suggest]").forEach((button) => button.addEventListener("click", async () => {
      const days = Number(button.dataset.suggestDays) || 1;
      const due = new Date(Date.now() + days * 86400000).toISOString();
      button.disabled = true;
      try {
        await api(`/api/deals/${encodeURIComponent(button.dataset.dealSuggest)}/next-action`, {
          method: "POST",
          body: JSON.stringify({ action: button.dataset.suggestAction, due_at: due, by: "Operator" }),
        });
        await loadData({ quiet: true });
        renderDeals();
      } catch (error) {
        button.disabled = false;
        button.textContent = error.message;
      }
    }));
  }

  function mobileCard(card, context = "task") {
    const overdue = isOverdue(card.due_at) && card.column !== "done";
    const subject = card.mail?.subject || card.title;
    const party = card.client?.display_name || card.mail?.sender || card.assignment?.owner || "Client context pending";
    return `<article class="field-card ${overdue ? "is-overdue" : ""}" data-mobile-card="${escapeHtml(card.id)}">
      <div class="field-card-top"><span class="field-kicker">${escapeHtml(context)}</span><time>${formatDate(card.due_at, true)}</time></div>
      <h2>${escapeHtml(subject)}</h2><p>${escapeHtml(party)}</p>
      <div class="field-card-meta"><span>P${card.priority}</span><span>${escapeHtml(columnMeta[card.column]?.title || card.column)}</span>${card.mail?.topic ? `<span>${escapeHtml(card.mail.topic)}</span>` : ""}</div>
      <div class="field-actions"><button type="button" data-open-task="${escapeHtml(card.id)}">Open brief</button><button type="button" data-field-action="prepare" data-id="${escapeHtml(card.id)}">Prepare next step</button></div>
    </article>`;
  }

  function clientCard(client) {
    const stage = client.stage_name || String(client.stage_id || "Unstaged").replaceAll("_", " ");
    const next = client.next_action || client.next_activity?.subject || "Choose the next action";
    const sourceBead = client.source_bead_id || client.next_activity?.bead_id || "";
    return `<article class="client-journey" data-client-id="${escapeHtml(client.deal_id)}">
      <button class="client-summary" type="button" aria-expanded="false" data-client-toggle="${escapeHtml(client.deal_id)}">
        <span class="client-avatar" aria-hidden="true">${escapeHtml(String(client.display_name || "?").trim().slice(0, 1).toUpperCase())}</span>
        <span><strong>${escapeHtml(client.display_name)}</strong><small>${escapeHtml(client.organization_name || client.title)}</small></span><i aria-hidden="true">›</i>
      </button>
      <div class="journey-rail"><span>${escapeHtml(stage)}</span><b style="--journey:${Math.round(Number(client.probability || 0) * 100)}%"></b><span>${formatMoney(client.value_minor, client.currency)}</span></div>
      <div class="client-next"><small>Next commitment</small><strong>${escapeHtml(next)}</strong><time>${formatDate(client.next_action_due_at || client.next_activity?.starts_at || client.expected_close_at, true)}</time></div>
      <div class="client-expanded" hidden>
        <dl><div><dt>Owner</dt><dd>${escapeHtml(client.owner_id || "Unassigned")}</dd></div><div><dt>Language</dt><dd>${escapeHtml(client.preferred_language || "Not set")}</dd></div><div><dt>Deal</dt><dd><code>${escapeHtml(client.deal_id)}</code></dd></div></dl>
        <div class="field-actions">${sourceBead ? `<button type="button" data-open-task="${escapeHtml(sourceBead)}">Open task</button>` : ""}<button type="button" data-field-action="brief" data-id="${escapeHtml(client.deal_id)}">Copy brief command</button><button type="button" data-field-action="capture" data-id="${escapeHtml(client.deal_id)}">Capture outcome</button></div>
      </div>
    </article>`;
  }

  function mobileEmpty(title, detail) {
    return `<div class="mobile-empty"><span aria-hidden="true">✓</span><h2>${escapeHtml(title)}</h2><p>${escapeHtml(detail)}</p></div>`;
  }

  function todayView(data) {
    const items = data.today;
    if (!items.length) return mobileEmpty("Field queue clear", "No urgent or in-progress sales work is waiting right now.");
    const next = items[0];
    return `<section class="next-stop-ribbon" aria-label="Next field commitment"><div><span>Next commitment</span><strong>${escapeHtml(next.client?.display_name || next.mail?.sender || next.title)}</strong><p>${escapeHtml(next.title)}</p></div><time>${formatDate(next.due_at, true)}</time><button type="button" data-open-task="${escapeHtml(next.id)}">Brief me</button></section>
      <div class="mobile-section-label"><span>After that</span><b>${items.length} active</b></div>${items.map((item) => mobileCard(item, item === next ? "Now" : "Field task")).join("")}`;
  }

  function clientsView(data) {
    return data.clients.length ? `<div class="mobile-section-label"><span>Active relationships</span><b>${data.clients.length} clients</b></div>${data.clients.map(clientCard).join("")}` : mobileEmpty("No clients synchronized", "Connect or synchronize a CRM to assemble client journeys here.");
  }

  function routeView(data) {
    if (!data.route.length) return mobileEmpty("No route stops scheduled", "Visits and appointments with a confirmed location will appear in chronological order.");
    return `<ol class="route-list">${data.route.map((stop, index) => {
      const location = stop.location?.formatted || stop.location?.address || stop.location?.name || "Location not confirmed";
      return `<li><div class="route-marker"><b>${index + 1}</b><i></i></div><article><div><time>${formatDate(stop.starts_at || stop.due_at, true)}</time><span>${escapeHtml(stop.activity_type.replaceAll("_", " "))}</span></div><h2>${escapeHtml(stop.person_name || stop.organization_name || stop.deal_title || stop.subject)}</h2><p>${escapeHtml(stop.subject)}</p><address>${escapeHtml(location)}</address><div class="field-actions"><button type="button" data-field-action="route" data-id="${escapeHtml(stop.activity_id)}">Open route</button>${stop.bead_id ? `<button type="button" data-open-task="${escapeHtml(stop.bead_id)}">Visit brief</button>` : ""}</div></article></li>`;
    }).join("")}</ol>`;
  }

  function captureView(data) {
    const enabled = data.capabilities.online_capture;
    return `<section class="capture-pad"><span class="capture-orbit" aria-hidden="true">＋</span><p class="eyebrow">Post-visit capture</p><h2>Tell MailOps what happened</h2><p>Notes, outcomes, follow-ups, photos, and promised dates will be bound to the confirmed client before anything changes.</p><button type="button" data-field-action="capture-start" ${enabled ? "" : "disabled"}>Start secure capture</button><small>${enabled ? "Review is required before protected actions." : "Locked until the encrypted outbox and entity-confirmation gate pass validation."}</small></section>
      <section class="safety-ledger"><h3>Capture boundary</h3><ul><li><span>Notes and evidence</span><b>Prepared locally</b></li><li><span>CRM or Beads changes</span><b>Exact approval</b></li><li><span>Email, call, appointment</span><b>Exact approval</b></li></ul></section>`;
  }

  function approvalsView(data) {
    if (!data.approvals.length) return mobileEmpty("Nothing awaiting approval", "Protected actions will appear here with their exact target, evidence, and revision.");
    return `<div class="approval-ledger">${data.approvals.map((item) => `<article><header><span class="risk-seal is-${escapeHtml(item.risk_level)}">${escapeHtml(item.risk_level)} risk</span><time>${formatDate(item.requested_at, true)}</time></header><h2>${escapeHtml(item.action.replaceAll(".", " "))}</h2><p>${escapeHtml(item.reason)}</p><dl><div><dt>Source</dt><dd>MailOps</dd></div><div><dt>Revision</dt><dd>${item.revision}</dd></div><div><dt>Evidence</dt><dd>${item.evidence.length} items</dd></div></dl><button type="button" data-field-action="review-approval" data-id="${escapeHtml(item.approval_id)}">Review exact action in Codex or Claude</button></article>`).join("")}</div>`;
  }

  function documentsView() {
    const data = state.documentData;
    if (!data || !data.documents.length) return mobileEmpty("No documents synchronized", "Outlook attachment bundles and connected CRM documents will appear here with source and work links.");
    return `<label class="mobile-search"><span aria-hidden="true">⌕</span><input id="mobileDocumentSearch" type="search" value="${escapeHtml(state.documentSearch)}" placeholder="Document, client, invoice, unit…" autocomplete="off" aria-label="Search documents"></label>
      <div class="mobile-document-summary"><div><strong>${data.counts.all}</strong><span>documents</span></div><div><strong>${data.counts.review}</strong><span>need review</span></div><div><strong>${data.counts.expiring}</strong><span>expiring</span></div></div>
      ${visibleDocuments().map((item) => { const openUrl = safeUrl(item.source.open_url); return `<details class="mobile-document-card"><summary><span class="mobile-document-icon">${escapeHtml(item.preview_kind.replaceAll("attachment_bundle", "email"))}</span><span class="mobile-document-copy"><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(documentParty(item))} · ${escapeHtml(item.status)} · v${item.version}</small></span><i aria-hidden="true">›</i></summary><div class="mobile-document-detail"><p>${escapeHtml(item.metadata.description || `${item.type.replaceAll("_", " ")} from ${item.source.label}`)}</p><dl><div><dt>Evidence</dt><dd>${escapeHtml(item.provenance.evidence_state)}</dd></div><div><dt>Linked work</dt><dd>${escapeHtml(item.links.bead_id || item.links.case_key || item.links.deal_title || "Not linked")}</dd></div><div><dt>Updated</dt><dd>${formatDate(item.updated_at, true)}</dd></div></dl><button type="button" data-mobile-document-review="${escapeHtml(item.id)}">Review evidence</button>${openUrl ? `<a href="${escapeHtml(openUrl)}" target="_blank" rel="noreferrer">Open source</a>` : ""}</div></details>`; }).join("") || mobileEmpty("No matching documents", "Try a client, document type, invoice number, unit or Beads ID.")}`;
  }

  function waitingView(data) {
    return data.waiting.length ? `<div class="mobile-section-label"><span>Waiting on someone else</span><b>${data.waiting.length} cases</b></div>${data.waiting.map((item) => mobileCard(item, `Waiting${item.case?.waiting_for ? ` · ${item.case.waiting_for}` : ""}`)).join("")}` : mobileEmpty("No stalled conversations", "MailOps has no open field-sales case marked as waiting.");
  }

  function searchView(data) {
    const query = state.mobileSearch.trim().toLowerCase();
    const clients = query ? data.search.clients.filter((item) => [item.display_name, item.organization_name, item.title, item.deal_id, item.next_action].join(" ").toLowerCase().includes(query)) : [];
    const cards = query ? data.search.cards.filter((item) => [item.title, item.mail?.subject, item.mail?.sender, item.case?.key, item.id].join(" ").toLowerCase().includes(query)) : [];
    return `<label class="mobile-search"><span aria-hidden="true">⌕</span><input id="mobileSearchInput" type="search" value="${escapeHtml(state.mobileSearch)}" placeholder="Client, deal, email, unit, task…" autocomplete="off" aria-label="Search field sales"></label>${!query ? `<div class="search-hint"><strong>Search the operating context</strong><p>Results stay inside ${escapeHtml(data.company_id)} and include active clients, deals, Outlook cases, and Beads work.</p></div>` : `${clients.map(clientCard).join("")}${cards.map((item) => mobileCard(item, "Task result")).join("")}${!clients.length && !cards.length ? mobileEmpty("No matching context", "Try a client name, company, deal, unit, email subject, or Beads ID.") : ""}`}`;
  }

  function renderMobileView() {
    if (!state.fieldData) return;
    const views = { today: ["Your field day", "Today", todayView], clients: ["Relationship journeys", "Clients", clientsView], route: ["Appointments in order", "Route", routeView], capture: ["Safe field input", "Capture", captureView], approvals: ["Protected actions", "Approvals", approvalsView], documents: ["Evidence and files", "Documents", documentsView], waiting: ["External dependencies", "Waiting", waitingView], search: ["Tenant-scoped retrieval", "Search", searchView] };
    const [eyebrow, title, renderer] = views[state.mobileView];
    $("#mobileViewEyebrow").textContent = eyebrow;
    $("#mobileViewTitle").textContent = title;
    $("#mobileViewContent").setAttribute("aria-busy", "false");
    $("#mobileViewContent").innerHTML = renderer(state.fieldData);
    const conflict = $("#mobileConflict");
    conflict.hidden = !state.fieldData.conflicts.length;
    conflict.textContent = state.fieldData.conflicts.length ? `${state.fieldData.conflicts.length} synchronization conflict${state.fieldData.conflicts.length === 1 ? "" : "s"} require review. No conflicting change was applied.` : "";
    $$(".mobile-tabbar button").forEach((button) => {
      const active = button.dataset.mobileView === state.mobileView;
      button.classList.toggle("is-active", active);
      if (active) button.setAttribute("aria-current", "page"); else button.removeAttribute("aria-current");
    });
    bindMobileActions();
    updateConnectionState();
  }

  function bindMobileActions() {
    $$('[data-mobile-document-review]').forEach((button) => button.addEventListener("click", () => openDocumentReview(button.dataset.mobileDocumentReview)));
    $$('[data-open-task]').forEach((button) => button.addEventListener("click", () => {
      const id = button.dataset.openTask;
      if (state.data.cards.some((card) => card.id === id || card.related_beads.some((item) => item.id === id))) openDrawer(id);
      else toast("This activity is not linked to an open Beads card yet");
    }));
    $$('[data-client-toggle]').forEach((button) => button.addEventListener("click", () => {
      const expanded = button.getAttribute("aria-expanded") === "true";
      button.setAttribute("aria-expanded", String(!expanded));
      button.closest(".client-journey").querySelector(".client-expanded").hidden = expanded;
    }));
    $$('[data-field-action]').forEach((button) => button.addEventListener("click", async () => {
      const action = button.dataset.fieldAction;
      if (action === "brief") {
        const command = `Brief me on sales deal ${button.dataset.id}`;
        try { await navigator.clipboard.writeText(command); toast("Client brief command copied for Codex or Claude"); }
        catch (_) { toast(command); }
        return;
      }
      if (action === "route") { toast("Route handoff will use the configured maps provider after approval"); return; }
      if (action === "review-approval") { toast(`Ask Codex or Claude to review approval ${button.dataset.id}`); return; }
      if (action.startsWith("capture")) { toast("Secure capture stays locked until encrypted offline replay is validated"); return; }
      toast("MailOps prepared the context; use Codex or Claude to review the protected next step");
    }));
    const search = $("#mobileSearchInput");
    if (search) {
      search.focus({ preventScroll: true });
      search.setSelectionRange(search.value.length, search.value.length);
      search.addEventListener("input", (event) => { state.mobileSearch = event.target.value; renderMobileView(); });
    }
    const documentSearch = $("#mobileDocumentSearch");
    if (documentSearch) {
      documentSearch.focus({ preventScroll: true });
      documentSearch.setSelectionRange(documentSearch.value.length, documentSearch.value.length);
      documentSearch.addEventListener("input", (event) => { state.documentSearch = event.target.value; renderMobileView(); });
    }
  }

  function updateConnectionState() {
    const node = $("#connectionState");
    const online = navigator.onLine;
    node.classList.toggle("is-offline", !online);
    node.querySelector("span").textContent = online ? `Live · ${relativeTime(state.fieldData?.generated_at)}` : "Offline shell · read only";
  }

  function bindCards() {
    $$(".task-card").forEach((card) => {
      const open = () => openDrawer(card.dataset.id);
      card.addEventListener("click", open);
      card.addEventListener("keydown", (event) => { if (event.key === "Enter" || event.key === " ") { event.preventDefault(); open(); } });
      card.addEventListener("dragstart", (event) => { card.classList.add("is-dragging"); event.dataTransfer.setData("text/plain", card.dataset.id); event.dataTransfer.effectAllowed = "move"; });
      card.addEventListener("dragend", () => card.classList.remove("is-dragging"));
    });
    $$(".kanban-column").forEach((column) => {
      column.addEventListener("dragover", (event) => { event.preventDefault(); event.dataTransfer.dropEffect = "move"; column.classList.add("is-dragover"); });
      column.addEventListener("dragleave", (event) => { if (!column.contains(event.relatedTarget)) column.classList.remove("is-dragover"); });
      column.addEventListener("drop", async (event) => {
        event.preventDefault();
        column.classList.remove("is-dragover");
        const id = event.dataTransfer.getData("text/plain");
        if (id) await moveTask(id, column.dataset.column);
      });
    });
  }

  function currentCard() {
    return state.data?.cards.find((card) => card.id === state.selectedId) || null;
  }

  async function openDrawer(id) {
    const matchingCard = state.data?.cards.find((card) => card.id === id || card.related_beads.some((item) => item.id === id));
    state.selectedId = matchingCard?.id || id;
    state.activeTab = "overview";
    $("#scrim").hidden = false;
    $("#detailDrawer").classList.add("is-open");
    $("#detailDrawer").setAttribute("aria-hidden", "false");
    $("#detailDrawer").removeAttribute("inert");
    renderBoard();
    state.detail = null;
    renderDrawer();
    await loadDetail(state.selectedId);
    $("#closeDrawer").focus();
  }

  async function loadDetail(id) {
    try {
      state.detail = await api(`/api/tasks/${encodeURIComponent(id)}`);
      if (state.selectedId === id) renderDrawer();
    } catch (error) { toast(error.message); }
  }

  function closeDrawer() {
    state.selectedId = null;
    $("#detailDrawer").classList.remove("is-open");
    $("#detailDrawer").setAttribute("aria-hidden", "true");
    $("#detailDrawer").setAttribute("inert", "");
    if (!$("#editDrawer").classList.contains("is-open")) $("#scrim").hidden = true;
    renderBoard();
  }

  function networkHtml(card) {
    const people = card.case.participants.slice(0, 5).map((person) => person.display_name || person.email.split("@")[0]);
    const evidence = card.recommendation.evidence.slice(0, 4).map((_, index) => `Evidence ${index + 1}`);
    const nodes = ["Case", ...people, ...evidence, card.recommendation.playbook_id ? "Playbook" : "Context"];
    const centerX = 50, centerY = 50;
    return nodes.map((label, index) => {
      if (index === 0) return `<div class="network-node is-core" style="width:76px;height:76px;left:calc(${centerX}% - 38px);top:calc(${centerY}% - 38px)">${escapeHtml(compactId(card.case.key || card.id))}</div>`;
      const angle = ((index - 1) / Math.max(1, nodes.length - 1)) * Math.PI * 2 - Math.PI / 2;
      const radius = index % 2 ? 38 : 32;
      const size = label.startsWith("Evidence") ? 42 : 54;
      const left = centerX + Math.cos(angle) * radius;
      const top = centerY + Math.sin(angle) * radius;
      return `<div class="network-node ${label.startsWith("Evidence") ? "is-evidence" : ""}" style="width:${size}px;height:${size}px;left:calc(${left}% - ${size / 2}px);top:calc(${top}% - ${size / 2}px)">${escapeHtml(label)}</div>`;
    }).join("");
  }

  function treemapHtml(card) {
    const values = [card.mail.topic, ...card.labels, ...card.mail.workflow, card.invoice.state ? `Invoice · ${card.invoice.state}` : "", card.recommendation.playbook_id].filter(Boolean).slice(0, 8);
    return values.map((value, index) => `<div class="tree-cell ${index === 0 || index === 3 ? "is-wide" : ""}">${escapeHtml(value)}</div>`).join("") || `<div class="empty-column">No context tags yet</div>`;
  }

  function overviewHtml(card) {
    const confidence = Math.round(card.mail.confidence * 100);
    const readiness = Math.max(12, 100 - card.recommendation.missing_facts.length * 14);
    const risk = Math.min(100, card.recommendation.approval_reasons.length * 28);
    const evidence = card.recommendation.evidence;
    const clientJourney = card.client.journey_id ? `<section class="analysis-card"><div class="analysis-head"><h3>Client journey</h3><span>${escapeHtml(card.client.integration_id)} · ${escapeHtml(card.client.pipeline_id)}</span></div><table class="summary-table"><tr><th>Client</th><td>${escapeHtml(card.client.display_name)}</td></tr><tr><th>Stage</th><td>${escapeHtml(card.client.stage_id.replaceAll("_", " "))}</td></tr><tr><th>Current follow-up</th><td>${escapeHtml(card.client.action_type)} · ${escapeHtml(card.client.followup_status)}</td></tr><tr><th>Next action</th><td>${escapeHtml(card.client.next_action || card.title)}</td></tr><tr><th>Due</th><td>${formatDate(card.client.next_action_due_at || card.due_at, true)}</td></tr><tr><th>Journey</th><td><code>${escapeHtml(card.client.journey_id)}</code></td></tr></table></section>` : "";
    return `
      ${card.recommendation.approval_reasons.length ? `<div class="recommendation-note"><strong>Reviewer gates</strong><br>${card.recommendation.approval_reasons.map(escapeHtml).join(" ")}</div>` : ""}
      ${clientJourney}
      <section class="analysis-card"><div class="analysis-head"><h3>Case network</h3><span>${card.case.participants.length} people · ${evidence.length} precedents</span></div><div class="case-network">${networkHtml(card)}</div></section>
      <section class="analysis-card"><div class="analysis-head"><h3>Decision readiness</h3><span>${escapeHtml(card.recommendation.playbook_id || "No playbook selected")}</span></div><div class="signal-bars">
        ${bar("Classification confidence", confidence, `${confidence}%`)}
        ${bar("Required context available", readiness, `${readiness}%`)}
        ${bar("Approval risk", risk, `${card.recommendation.approval_reasons.length} gates`, true)}
      </div></section>
      <section class="analysis-card"><div class="analysis-head"><h3>Context map</h3><span>Topic · workflow · Beads</span></div><div class="context-treemap">${treemapHtml(card)}</div></section>
      <section class="analysis-card"><div class="analysis-head"><h3>Signal distribution</h3><span>Relative strength</span></div><div class="activity-bars">
        ${activityBar("Confidence", confidence)}${activityBar("Context", readiness)}${activityBar("Evidence", Math.min(100, evidence.length * 28))}${activityBar("Risk", risk)}
      </div></section>
      <section class="analysis-card"><div class="analysis-head"><h3>Missing facts</h3><span>${card.recommendation.missing_facts.length} outstanding</span></div><ul class="fact-list">${card.recommendation.missing_facts.length ? card.recommendation.missing_facts.map((fact) => `<li>${escapeHtml(fact)}</li>`).join("") : "<li>No required facts flagged</li>"}</ul></section>
      <section class="analysis-card"><div class="analysis-head"><h3>Prior correspondence used</h3><span>Evidence, not assumptions</span></div><ul class="evidence-list">${evidence.length ? evidence.map((item) => `<li>${safeUrl(item.web_link) ? `<a href="${escapeHtml(item.web_link)}" target="_blank" rel="noreferrer">${escapeHtml(item.subject || item.message_id)}</a>` : `<strong>${escapeHtml(item.subject || item.message_id)}</strong>`}<small>${escapeHtml(item.direction)} · ${formatDate(item.received_at, true)}</small></li>`).join("") : "<li>No matching precedent retrieved yet</li>"}</ul></section>`;
  }

  function bar(label, value, detail, risk = false) {
    return `<div class="bar-row"><div class="bar-label"><span>${escapeHtml(label)}</span><b>${escapeHtml(detail)}</b></div><div class="bar-track"><div class="bar-fill ${risk ? "is-risk" : ""}" style="width:${Math.max(2, value)}%"></div></div></div>`;
  }

  function activityBar(label, value) {
    return `<div class="activity-bar" style="height:${Math.max(4, value)}%"><span>${escapeHtml(label)}</span></div>`;
  }

  function emailHtml(card) {
    return `<section class="analysis-card"><table class="summary-table"><tr><th>From</th><td>${escapeHtml(card.mail.sender || "Unknown")}</td></tr><tr><th>Received</th><td>${formatDate(card.mail.received_at, true)}</td></tr><tr><th>Topic</th><td>${escapeHtml(card.mail.topic || "Unclassified")}</td></tr><tr><th>Workflow</th><td>${escapeHtml(card.mail.workflow.join(" · ") || "Reference")}</td></tr><tr><th>Confidence</th><td>${Math.round(card.mail.confidence * 100)}%</td></tr></table></section><div class="email-preview">${escapeHtml(card.mail.preview || "No preview was retained for this message.")}</div>`;
  }

  function beadsHtml(card) {
    const related = card.related_beads.length ? `<section class="analysis-card"><div class="analysis-head"><h3>Related Beads merged into this case</h3><span>Status moves stay synchronized</span></div><ul class="participant-list">${card.related_beads.map((item) => `<li><strong>${escapeHtml(item.id)}</strong> · ${escapeHtml(item.title)}<small>${escapeHtml(item.status)}</small></li>`).join("")}</ul></section>` : "";
    return `<section class="analysis-card"><table class="summary-table"><tr><th>Bead</th><td><code>${escapeHtml(card.id)}</code></td></tr><tr><th>Status</th><td>${escapeHtml(card.status)}</td></tr><tr><th>Board state</th><td>${escapeHtml(columnMeta[card.column].title)}</td></tr><tr><th>Priority</th><td>P${card.priority} · ${priorityMeta[card.priority]}</td></tr><tr><th>Due</th><td>${formatDate(card.due_at, true)}</td></tr><tr><th>Assignee</th><td>${escapeHtml(card.assignee || "Unassigned")}</td></tr><tr><th>Case key</th><td><code>${escapeHtml(card.case.key || "Not linked")}</code></td></tr>${card.client.journey_id ? `<tr><th>Client journey</th><td><code>${escapeHtml(card.client.journey_id)}</code> · ${escapeHtml(card.client.stage_id.replaceAll("_", " "))}</td></tr>` : ""}<tr><th>Labels</th><td>${escapeHtml(card.labels.join(" · ") || "None")}</td></tr></table></section>${related}<section class="analysis-card"><div class="analysis-head"><h3>Task brief</h3><span>Redacted</span></div><div class="email-preview">${escapeHtml(card.description || "No Beads description available.")}</div></section>${card.invoice.state ? `<section class="analysis-card"><div class="analysis-head"><h3>Invoice state</h3><span>${escapeHtml(card.invoice.state)}</span></div><table class="summary-table"><tr><th>Invoice</th><td>${escapeHtml(card.invoice.number)}</td></tr><tr><th>Customer</th><td>${escapeHtml(card.invoice.customer)}</td></tr><tr><th>Amount</th><td>${escapeHtml(card.invoice.amount || "Unknown")}</td></tr></table></section>` : ""}`;
  }

  function activityHtml(card) {
    if (!state.detail) return `<div class="empty-column">Loading complete case history…</div>`;
    const assignment = card.assignment;
    const squads = state.detail.squads;
    const alerts = state.detail.autopilot_alerts;
    const timeline = state.detail.timeline;
    return `
      <section class="analysis-card responsibility-card"><div class="analysis-head"><h3>Responsibility & routing</h3><span class="routing-state is-${escapeHtml(assignment.routing_status)}">${escapeHtml(assignment.routing_status)}</span></div>
        <form id="assignmentForm" class="assignment-form">
          <label><span>Responsible person</span><input name="owner" value="${escapeHtml(assignment.owner)}"></label>
          <label><span>Operational squad</span><select name="squad_id">${squads.map((squad) => `<option value="${escapeHtml(squad.squad_id)}" ${squad.squad_id === assignment.squad_id ? "selected" : ""}>${escapeHtml(squad.name)}</option>`).join("")}</select></label>
          <label class="assignment-watchers"><span>Watchers · comma separated</span><input name="watchers" value="${escapeHtml(assignment.watchers.join(", "))}" placeholder="Board, accountant, contractor…"></label>
          <p class="routing-reason"><strong>MailOps recommends:</strong> ${escapeHtml(assignment.routing_reason)} · ${Math.round(assignment.routing_confidence * 100)}% confidence. Sensitive routing remains reviewable.</p>
          <label class="assignment-approve"><input type="checkbox" name="approved" value="1" ${assignment.routing_status === "approved" ? "checked" : ""}> <span>Approve this routing as the operator</span></label>
          <button class="primary-button" type="submit">Save routing</button>
        </form>
      </section>
      <section class="analysis-card"><div class="analysis-head"><h3>Autopilot review queue</h3><span>${alerts.filter((alert) => alert.status === "open").length} open</span></div>
        <div class="alert-list">${alerts.length ? alerts.map((alert) => `<article class="autopilot-alert is-${escapeHtml(alert.severity)}"><div><strong>${escapeHtml(alert.title)}</strong><p>${escapeHtml(alert.detail)}</p><small>${escapeHtml(alert.autopilot_id)} · ${formatDate(alert.created_at, true)} · ${escapeHtml(alert.status)}</small></div>${alert.status === "open" ? `<div><button class="text-button alert-action" data-alert-id="${alert.id}" data-status="resolved" type="button">Resolve</button><button class="text-button alert-action" data-alert-id="${alert.id}" data-status="dismissed" type="button">Dismiss</button></div>` : ""}</article>`).join("") : `<div class="empty-column">No autopilot alerts for this case</div>`}</div>
      </section>
      <section class="analysis-card"><div class="analysis-head"><h3>Complete case activity</h3><span>${timeline.length} events</span></div>
        <ol class="case-timeline">${timeline.length ? timeline.map((event) => `<li><i></i><div class="timeline-copy"><div><strong>${escapeHtml(event.title)}</strong><time>${formatDate(event.occurred_at, true)}</time></div><p>${escapeHtml(event.detail || event.event_type)}</p><small>${escapeHtml(event.actor || "MailOps")} · ${escapeHtml(event.event_type)}</small></div></li>`).join("") : `<li><div class="timeline-copy"><p>No activity has been recorded yet.</p></div></li>`}</ol>
      </section>`;
  }

  function renderDrawer() {
    const card = currentCard();
    if (!card) return;
    $("#drawerId").textContent = `${card.id} · ${columnMeta[card.column].title}`;
    $("#drawerTitle").textContent = card.title;
    $("#drawerSubtitle").textContent = `${card.mail.topic || "Email case"} · ${card.mail.sender || "Unknown sender"}`;
    $("#moveSelect").value = card.column;
    const outlook = $("#openOutlook");
    outlook.href = safeUrl(card.mail.web_link) || "#";
    outlook.classList.toggle("is-disabled", !safeUrl(card.mail.web_link));
    $$(".drawer-tabs button").forEach((button) => button.classList.toggle("is-active", button.dataset.tab === state.activeTab));
    $("#drawerBody").innerHTML = state.activeTab === "activity" ? activityHtml(card) : state.activeTab === "email" ? emailHtml(card) : state.activeTab === "beads" ? beadsHtml(card) : overviewHtml(card);
    bindDetailActions();
    $("#drawerBody").scrollTop = 0;
  }

  function bindDetailActions() {
    const form = $("#assignmentForm");
    if (form) form.addEventListener("submit", saveAssignment);
    $$(".alert-action").forEach((button) => button.addEventListener("click", () => updateAlert(button.dataset.alertId, button.dataset.status)));
  }

  async function saveAssignment(event) {
    event.preventDefault();
    const card = currentCard();
    const data = new FormData(event.currentTarget);
    // Approval is an explicit operator act: editing a watcher must not silently
    // record a sensitive assignment as operator-approved.
    const approved = data.get("approved") !== null;
    const payload = { owner: String(data.get("owner") || "").trim(), squad_id: data.get("squad_id"), watchers: String(data.get("watchers") || "").split(",").map((value) => value.trim()).filter(Boolean), approved };
    try {
      await api(`/api/tasks/${encodeURIComponent(card.id)}/assign`, { method: "POST", body: JSON.stringify(payload) });
      toast(approved ? "Routing approved and responsibility saved" : "Routing saved as a recommendation");
      await loadData({ quiet: true });
    } catch (error) { toast(error.message); }
  }

  async function updateAlert(id, status) {
    try {
      await api(`/api/alerts/${encodeURIComponent(id)}/status`, { method: "POST", body: JSON.stringify({ status }) });
      toast(`Autopilot alert ${status}`);
      await loadData({ quiet: true });
    } catch (error) { toast(error.message); }
  }

  async function moveTask(id, column) {
    const card = state.data.cards.find((item) => item.id === id);
    if (!card || card.column === column) return;
    const previous = card.column;
    card.column = column;
    renderBoard();
    if (state.selectedId === id) renderDrawer();
    try {
      await api(`/api/tasks/${encodeURIComponent(id)}/move`, { method: "POST", body: JSON.stringify({ column }) });
      toast(`Moved to ${columnMeta[column].title}`);
      await loadData({ quiet: true });
    } catch (error) {
      card.column = previous;
      renderBoard();
      if (state.selectedId === id) renderDrawer();
      toast(error.message);
    }
  }

  function openEditor() {
    const card = currentCard();
    if (!card) return;
    $("#editTitle").value = card.title;
    $("#editPriority").value = card.priority;
    $("#editAssignee").value = card.assignee;
    const due = card.due_at ? new Date(card.due_at) : null;
    $("#editDue").value = due && !Number.isNaN(due.valueOf()) ? new Date(due.getTime() - due.getTimezoneOffset() * 60000).toISOString().slice(0, 16) : "";
    $("#editDrawer").classList.add("is-open");
    $("#editDrawer").setAttribute("aria-hidden", "false");
    $("#editDrawer").removeAttribute("inert");
    $("#editTitle").focus();
  }

  function closeEditor() {
    $("#editDrawer").classList.remove("is-open");
    $("#editDrawer").setAttribute("aria-hidden", "true");
    $("#editDrawer").setAttribute("inert", "");
    if (!state.selectedId) $("#scrim").hidden = true;
  }

  async function saveEdit(event) {
    event.preventDefault();
    const card = currentCard();
    if (!card) return;
    const dueValue = $("#editDue").value;
    const changes = { title: $("#editTitle").value.trim(), priority: Number($("#editPriority").value), assignee: $("#editAssignee").value.trim(), due_at: dueValue ? new Date(dueValue).toISOString() : "" };
    const submit = $("#editForm button[type='submit']");
    submit.disabled = true;
    try {
      await api(`/api/tasks/${encodeURIComponent(card.id)}/update`, { method: "POST", body: JSON.stringify(changes) });
      toast("Beads task updated");
      closeEditor();
      await loadData({ quiet: true });
    } catch (error) {
      toast(error.message);
    } finally {
      submit.disabled = false;
    }
  }

  function updateFilterCount() {
    const count = state.priorities.size + state.signals.size + (state.forcedColumn ? 1 : 0);
    $("#filterCount").textContent = count ? `(${count})` : "";
  }

  function clearFilters() {
    state.priorities.clear(); state.signals.clear(); state.forcedColumn = ""; state.search = "";
    $("#searchInput").value = "";
    $$("#filterPopover input").forEach((input) => { input.checked = false; });
    renderBoard();
  }

  $("#refreshButton").addEventListener("click", () => loadData());
  $("#retryButton").addEventListener("click", () => loadData());
  $("#searchInput").addEventListener("input", (event) => { state.search = event.target.value; renderBoard(); });
  $("#compactToggle").addEventListener("click", (event) => { event.currentTarget.classList.toggle("is-active"); $(".workspace").classList.toggle("is-compact"); });
  $("#filterButton").addEventListener("click", () => { const popover = $("#filterPopover"); popover.hidden = !popover.hidden; $("#filterButton").setAttribute("aria-expanded", String(!popover.hidden)); });
  $("#filterPopover").addEventListener("change", (event) => { const set = event.target.name === "priority" ? state.priorities : state.signals; event.target.checked ? set.add(event.target.value) : set.delete(event.target.value); renderBoard(); });
  $("#clearFilters").addEventListener("click", clearFilters);
  $("#focusAction").addEventListener("click", () => { clearFilters(); state.forcedColumn = "today"; renderBoard(); });
  $$(".docket-cell[data-filter-column]").forEach((button) => button.addEventListener("click", () => { clearFilters(); state.forcedColumn = button.dataset.filterColumn; renderBoard(); }));
  $$(".docket-cell[data-special-filter]").forEach((button) => button.addEventListener("click", () => { clearFilters(); state.signals.add(button.dataset.specialFilter); renderBoard(); }));
  $$(".rail-item[data-desktop-view]").forEach((button) => button.addEventListener("click", () => switchDesktopView(button.dataset.desktopView)));
  $("#newDealButton").addEventListener("click", openDealComposer);
  $("#closeDealDrawer").addEventListener("click", closeDealDrawer);
  $("#composerCancel").addEventListener("click", () => { $("#dealComposer").hidden = true; });
  $("#dealComposer").addEventListener("submit", submitDealComposer);
  $$(".rail-item[data-view]").forEach((button) => button.addEventListener("click", () => { switchDesktopView("board"); clearFilters(); if (button.dataset.view === "invoices") state.signals.add("invoice"); if (button.dataset.view === "review") state.signals.add("review"); if (button.dataset.view === "autopilots") state.signals.add("alerts"); renderBoard(); }));
  $$("[data-document-scope]").forEach((button) => button.addEventListener("click", () => { state.documentScope = button.dataset.documentScope; $$("[data-document-scope]").forEach((value) => value.classList.toggle("is-active", value === button)); renderDocuments(); }));
  $("#documentSearch").addEventListener("input", (event) => { state.documentSearch = event.target.value; renderDocuments(); });
  $("#documentType").addEventListener("change", (event) => { state.documentType = event.target.value; renderDocuments(); });
  $("#documentGrid").addEventListener("click", () => { state.documentView = "grid"; $("#documentGrid").classList.add("is-active"); $("#documentList").classList.remove("is-active"); renderDocuments(); });
  $("#documentList").addEventListener("click", () => { state.documentView = "list"; $("#documentList").classList.add("is-active"); $("#documentGrid").classList.remove("is-active"); renderDocuments(); });
  $$('[data-close-document-review]').forEach((button) => button.addEventListener("click", closeDocumentReview));
  $("#closeDrawer").addEventListener("click", closeDrawer);
  $("#scrim").addEventListener("click", () => { closeEditor(); closeDrawer(); });
  $("#editTask").addEventListener("click", openEditor);
  $("#closeEdit").addEventListener("click", closeEditor);
  $("#cancelEdit").addEventListener("click", closeEditor);
  $("#editForm").addEventListener("submit", saveEdit);
  $("#moveSelect").addEventListener("change", (event) => { const card = currentCard(); if (card) moveTask(card.id, event.target.value); });
  $$(".drawer-tabs button").forEach((button) => button.addEventListener("click", () => { state.activeTab = button.dataset.tab; renderDrawer(); }));
  $$(".mobile-tabbar button").forEach((button) => button.addEventListener("click", () => { state.mobileView = button.dataset.mobileView; renderMobileView(); $("#mobileFieldSales").scrollTop = 0; }));
  $("#mobileRefresh").addEventListener("click", () => loadData());
  window.addEventListener("online", () => { updateConnectionState(); loadData({ quiet: true }); });
  window.addEventListener("offline", updateConnectionState);
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") { if (!$("#documentReviewOverlay").hidden) closeDocumentReview(); else if ($("#dealDrawer").classList.contains("is-open")) closeDealDrawer(); else if ($("#editDrawer").classList.contains("is-open")) closeEditor(); else closeDrawer(); } });
  document.addEventListener("click", (event) => { if (!$("#filterPopover").hidden && !$("#filterPopover").contains(event.target) && !(event.target instanceof Element && event.target.closest("#filterButton"))) { $("#filterPopover").hidden = true; $("#filterButton").setAttribute("aria-expanded", "false"); } });
  // Delegated, and bound once on the container rather than per tile: the first
  // click of the pair re-renders the grid, so the two clicks land on different
  // nodes and the browser dispatches dblclick to their common ancestor. A
  // per-tile listener would simply never fire.
  $("#documentResults").addEventListener("dblclick", (event) => {
    const tile = event.target instanceof Element ? event.target.closest("[data-document-id]") : null;
    if (!tile) return;
    event.preventDefault();
    window.getSelection()?.removeAllRanges();
    openDocumentReview(tile.dataset.documentId, { loadPreview: true });
  });

  loadData();
  if ("serviceWorker" in navigator) navigator.serviceWorker.register("/service-worker.js").catch(() => {});
  setInterval(() => { if (document.visibilityState === "visible" && !$("#editDrawer").classList.contains("is-open") && $("#documentReviewOverlay").hidden) loadData({ quiet: true, auto: true }); }, 60000);
})();

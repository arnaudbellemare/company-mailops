(() => {
  "use strict";

  // A dashboard boot failure must never strand the operator behind a spinner.
  // This boundary also turns deployment-only browser errors into a useful,
  // visible diagnosis instead of requiring console access.
  window.addEventListener("error", (event) => {
    const loading = document.querySelector("#loadingScreen");
    const banner = document.querySelector("#errorBanner");
    const message = document.querySelector("#errorMessage");
    loading?.classList.add("is-hidden");
    loading?.setAttribute("aria-hidden", "true");
    if (message) message.textContent = `Interface startup failed: ${event.message || "Unknown browser error"}`;
    if (banner) banner.hidden = false;
  });

  let mutationToken = "";
  const columnMeta = {
    triage: { title: "New / Triage", hint: "Unscheduled cases" },
    today: { title: "Action today", hint: "Urgent or due" },
    in_progress: { title: "In progress", hint: "Owned work" },
    waiting: { title: "Waiting", hint: "External reply" },
    done: { title: "Done", hint: "Resolved evidence" },
  };
  const priorityMeta = ["Urgent", "High", "Normal", "Low", "Backlog"];
  const state = { data: null, fieldData: null, documentData: null, crmData: null, crmTab: "pipeline", selectedClientId: null, detail: null, selectedId: null, selectedDocumentId: null, selectedFactId: null, documentReviewMode: "form", documentDraftValues: {}, activeTab: "overview", desktopView: "board", mobileView: "today", mobileSearch: "", search: "", priorities: new Set(), signals: new Set(), forcedColumn: "", documentSearch: "", documentScope: "all", documentType: "", documentView: "grid", activeDealDetail: null, deleteDealTarget: null, obligationsData: null, obligationsScope: "risk", obligationsSearch: "", obligationsKind: "", obligationsProperty: "", selectedObligationId: null, obligationsFormOpen: false, fundingData: null, fundingScope: "all", fundingSearch: "", fundingCategory: "", fundingJurisdiction: "", selectedFundingId: null, fundingBusy: false };
  const voiceState = { recognition: null, captionRecognition: null, recorder: null, stream: null, streamSession: "", chunks: [], confirmArmedAt: 0, discardRecording: false, liveMessage: null, listening: false, listenArmedAt: 0, openedAt: 0, pending: null, proposalShownAt: 0, welcomed: false, runtime: null, lastSource: "typed", partialActive: false, partialAudioContext: null, partialGeneration: 0, partialGain: null, partialInFlight: false, partialPcmChunks: [], partialPcmSamples: 0, partialProcessor: null, partialQueued: false, partialSentChunks: 0, partialSource: null, partialTimer: null };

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
  const formatPhone = (value) => {
    const text = String(value || "").trim();
    const digits = text.replace(/\D/g, "");
    if (digits.length === 10) return `(${digits.slice(0, 3)}) ${digits.slice(3, 6)}-${digits.slice(6)}`;
    if (digits.length === 11 && digits.startsWith("1")) return `+1 (${digits.slice(1, 4)}) ${digits.slice(4, 7)}-${digits.slice(7)}`;
    return text;
  };

  function toast(message) {
    const node = document.createElement("div");
    node.className = "toast";
    node.textContent = message;
    $("#toastRegion").append(node);
    setTimeout(() => node.remove(), 2800);
  }

  function voiceMessage(role, text) {
    const conversation = $("#voiceConversation");
    const node = document.createElement("div");
    node.className = `voice-message ${role === "You" ? "is-user" : ""}`;
    node.innerHTML = `<strong>${escapeHtml(role)}</strong>${escapeHtml(text)}`;
    conversation.append(node);
    conversation.scrollTop = conversation.scrollHeight;
    return node;
  }

  function updateVoiceLiveMessage(text) {
    const value = String(text || "").trim() || "Listening…";
    $("#voiceTextInput").value = value === "Listening…" ? "" : value;
    if (!voiceState.liveMessage) {
      voiceState.liveMessage = voiceMessage("You", value);
      voiceState.liveMessage.classList.add("is-live");
    }
    voiceState.liveMessage.innerHTML = `<strong>You · live</strong><span>${escapeHtml(value)}</span>`;
    const conversation = $("#voiceConversation");
    conversation.scrollTop = conversation.scrollHeight;
  }

  function commitVoiceLiveMessage(text) {
    if (!voiceState.liveMessage) return false;
    voiceState.liveMessage.classList.remove("is-live");
    voiceState.liveMessage.innerHTML = `<strong>You</strong>${escapeHtml(text)}`;
    $("#voiceTextInput").value = text;
    voiceState.liveMessage = null;
    return true;
  }

  function clearVoiceLiveMessage() {
    voiceState.liveMessage?.remove();
    voiceState.liveMessage = null;
    $("#voiceTextInput").value = "";
  }

  function speakVoice(text) {
    if (!("speechSynthesis" in window) || !text) return;
    window.speechSynthesis.cancel();
    const utterance = new SpeechSynthesisUtterance(text);
    utterance.lang = navigator.language || "en-CA";
    utterance.rate = .98;
    window.speechSynthesis.speak(utterance);
  }

  function answerVoice(text, { speak = true } = {}) {
    voiceMessage("CRM assistant", text);
    if (speak) speakVoice(text);
  }

  function setVoiceStatus(text, listening = false) {
    $("#voiceStatus").textContent = text;
    $("#voiceStatus").classList.toggle("is-listening", listening);
  }

  async function loadVoiceRuntime() {
    try {
      voiceState.runtime = await api("/api/voice/status");
    } catch (error) {
      voiceState.runtime = { connected: false, parakeet_ready: false, commander_ready: false };
    }
    const ready = voiceState.runtime.connected && voiceState.runtime.parakeet_ready && voiceState.runtime.commander_ready;
    $("#voiceRuntime").classList.toggle("is-ready", ready);
    $("#voiceRuntimeLabel").textContent = ready ? "Parakeet + Commander-1" : "Browser voice fallback";
    renderVoicePrivacyLabel(ready);
    return ready;
  }

  function renderVoicePrivacyLabel(ready = voiceState.runtime?.connected && voiceState.runtime?.parakeet_ready && voiceState.runtime?.commander_ready) {
    const events = Object.values(voiceState.runtime?.telemetry?.events || {}).reduce((total, value) => total + Number(value || 0), 0);
    $("#voicePrivacyLabel").textContent = ready ? `${events} private events · no command text stored` : "No command text stored";
  }

  function incrementVoiceMetric(name) {
    if (!voiceState.runtime) return;
    voiceState.runtime.telemetry ||= { events: {} };
    voiceState.runtime.telemetry.events ||= {};
    voiceState.runtime.telemetry.events[name] = Number(voiceState.runtime.telemetry.events[name] || 0) + 1;
    renderVoicePrivacyLabel();
  }

  function recordVoiceOutcome(outcome) {
    api("/api/voice/telemetry", { method: "POST", body: JSON.stringify({ outcome, source: voiceState.lastSource }) })
      .then(() => incrementVoiceMetric(outcome)).catch(() => {});
  }

  async function refineAndInterpretVoice(text, source = "typed", { reuseLive = false } = {}) {
    const utterance = String(text || "").trim();
    if (!utterance) return;
    voiceState.lastSource = source;
    if (reuseLive) updateVoiceLiveMessage(utterance);
    const control = utterance.toLowerCase().replace(/[?.!]+$/g, "");
    if (["confirm", "confirm it", "yes confirm", "apply it", "do it", "cancel", "cancel it", "never mind", "do not do it"].includes(control)) {
      interpretVoice(utterance, { reuseLive });
      return;
    }
    setVoiceStatus(source === "typed" ? "Refining with Commander-1…" : "Cleaning the transcript with Commander-1…");
    try {
      const result = await api("/api/voice/refine", { method: "POST", body: JSON.stringify({ text: utterance, source }) });
      incrementVoiceMetric("refine");
      const engine = result.cleanup_model === "commander-1" ? "Commander-1" : "Voice Commander fallback";
      const refined = refineCrmDictation(result.text || utterance);
      setVoiceStatus(result.runtime === "voice-commander" ? `${engine} + CRM cleanup · ${result.latency_ms} ms` : "Local voice fallback used");
      interpretVoice(refined, { reuseLive });
    } catch (error) {
      setVoiceStatus("Using the original words; refinement was unavailable.");
      interpretVoice(utterance, { reuseLive });
    }
  }

  function currentVoiceDetail() {
    return state.activeDealDetail;
  }

  function voiceHelp() {
    const text = "Try: brief me on this client; what needs follow-up today; set the next action to call tomorrow; move this deal to contacted; or update the budget to 700 thousand dollars.";
    answerVoice(text);
  }

  function voiceBrief(detail = currentVoiceDetail()) {
    if (!detail) {
      answerVoice("Open a deal first, then ask me to brief you on that client.");
      return;
    }
    const deal = detail.deal;
    const person = detail.client?.person || {};
    const areas = person.preferred_areas?.join(", ") || "no preferred areas recorded";
    const price = person.target_price ? `a target price of ${person.target_price}` : "no target price recorded";
    const action = deal.next_action || "no next action";
    answerVoice(`${person.display_name || "This client"} is at ${deal.health?.stage || deal.stage_id} for ${deal.title}. The next action is ${action}. They have ${areas} and ${price}.`);
    recordVoiceOutcome("understood");
  }

  function voiceToday() {
    const deals = state.crmData?.deals || [];
    const needsAction = deals.filter((deal) => !deal.next_action || ["overdue", "rotting", "stale"].includes(deal.health?.state));
    if (!needsAction.length) {
      answerVoice(`All ${deals.length} active ${deals.length === 1 ? "deal is" : "deals are"} on track.`);
      recordVoiceOutcome("understood");
      return;
    }
    const sample = needsAction.slice(0, 3).map((deal) => `${deal.title}: ${deal.health?.reason || "needs a next action"}`).join("; ");
    answerVoice(`${needsAction.length} ${needsAction.length === 1 ? "deal needs" : "deals need"} attention. ${sample}`);
    recordVoiceOutcome("understood");
  }

  function showVoiceProposal(proposal) {
    voiceState.pending = proposal;
    voiceState.proposalShownAt = Date.now();
    const node = $("#voiceProposal");
    node.hidden = false;
    node.innerHTML = `<strong>Confirm CRM update</strong><small>${escapeHtml(proposal.summary)}</small><div><button type="button" id="voiceConfirmProposal">Confirm update</button><button type="button" id="voiceCancelProposal">Cancel</button></div>`;
    $("#voiceConfirmProposal").addEventListener("pointerdown", () => { voiceState.confirmArmedAt = Date.now(); });
    $("#voiceConfirmProposal").addEventListener("click", (event) => {
      // The proposal is inserted above the command form. Embedded harnesses can
      // release the form's original Send click over this newly inserted button.
      // Pointer confirmation is valid only when pointer-down began here.
      if (Date.now() - voiceState.proposalShownAt < 800) return;
      if (event.detail > 0 && Date.now() - voiceState.confirmArmedAt > 1200) return;
      voiceState.confirmArmedAt = 0;
      executeVoiceProposal();
    });
    $("#voiceCancelProposal").addEventListener("click", cancelVoiceProposal);
    answerVoice(`I’m ready to ${proposal.spoken}. Say confirm to apply it, or cancel.`);
    recordVoiceOutcome("proposed");
  }

  function cancelVoiceProposal() {
    voiceState.pending = null;
    $("#voiceProposal").hidden = true;
    $("#voiceProposal").innerHTML = "";
    answerVoice("Cancelled. Nothing was changed.");
    recordVoiceOutcome("cancelled");
  }

  function verifiedClientValue(detail, proposal) {
    const person = detail.client?.person || {};
    if (proposal.field === "phone") return (detail.client?.channels || []).find((channel) => channel.channel_type === "phone")?.value || "";
    if (proposal.field === "preferred_areas") return (person.preferred_areas || []).join(", ");
    return String(person[proposal.field] || "");
  }

  function comparableVoiceValue(value) {
    return String(value || "").toLowerCase().replace(/[^a-z0-9]+/g, "");
  }

  async function executeVoiceProposal() {
    const proposal = voiceState.pending;
    if (!proposal) {
      answerVoice("There is no pending CRM update to confirm.");
      return;
    }
    voiceState.pending = null;
    $("#voiceProposal").hidden = true;
    setVoiceStatus("Updating and verifying the CRM…");
    try {
      if (proposal.kind === "create-client") {
        const created = await api("/api/clients/create", {
          method: "POST",
          body: JSON.stringify({ display_name: proposal.name, email: proposal.email, phone: proposal.phone }),
        });
        const person = created.client?.person || {};
        const channels = created.client?.channels || [];
        const savedEmail = channels.find((channel) => channel.channel_type === "email")?.value || "";
        const savedPhone = channels.find((channel) => channel.channel_type === "phone")?.value || "";
        if (person.display_name !== proposal.name || savedEmail.toLowerCase() !== proposal.email.toLowerCase() || comparableVoiceValue(savedPhone) !== comparableVoiceValue(proposal.phone)) {
          throw new Error("The saved client did not match the confirmed proposal");
        }
        clientRoster = null;
        await refreshCRM();
        answerVoice(`Done. I created ${proposal.name} and verified the email and phone in the CRM.`);
        setVoiceStatus("New client verified");
        recordVoiceOutcome("confirmed");
        return;
      } else if (proposal.kind === "next-action") {
        await api(`/api/deals/${encodeURIComponent(proposal.dealId)}/next-action`, { method: "POST", body: JSON.stringify({ action: proposal.value, due_at: proposal.dueAt || "", by: "Voice operator" }) });
      } else if (proposal.kind === "stage") {
        await api(`/api/deals/${encodeURIComponent(proposal.dealId)}/move`, { method: "POST", body: JSON.stringify({ stage_id: proposal.value, by: "Voice operator" }) });
      } else if (proposal.kind === "client") {
        await api(`/api/clients/${encodeURIComponent(proposal.personId)}/update`, { method: "POST", body: JSON.stringify({ [proposal.field]: proposal.value, by: "Voice operator" }) });
      }
      await refreshCRM();
      const verified = await api(`/api/deals/${encodeURIComponent(proposal.dealId)}`);
      state.activeDealDetail = verified;
      if (proposal.kind === "next-action" && verified.deal.next_action !== proposal.value) throw new Error("The saved next action did not match the proposal");
      if (proposal.kind === "stage" && verified.deal.stage_id !== proposal.value) throw new Error("The saved stage did not match the proposal");
      if (proposal.kind === "client" && comparableVoiceValue(verifiedClientValue(verified, proposal)) !== comparableVoiceValue(proposal.value)) throw new Error("The saved client value did not match the proposal");
      await openDealDrawer(proposal.dealId);
      const completion = proposal.kind === "stage" ? `Done. I verified that the deal is now in ${verified.deal.health?.stage || proposal.stageName}.` : `Done. I verified the CRM update: ${proposal.summary}`;
      answerVoice(completion);
      setVoiceStatus("CRM update verified");
      recordVoiceOutcome("confirmed");
    } catch (error) {
      answerVoice(`I could not verify that update. ${error.message}`);
      setVoiceStatus("Update not completed");
      recordVoiceOutcome("failed");
    }
  }

  function stageFromVoice(detail, text) {
    const normalized = text.toLowerCase().replaceAll("/", " ");
    const aliases = { contacted: "stage-contacted", qualified: "stage-qualified", showing: "stage-showing", showings: "stage-showing", offer: "stage-offer", "under contract": "stage-under-contract", contracted: "stage-under-contract", closed: "stage-closed-won", won: "stage-closed-won", lost: "stage-closed-lost", "new lead": "stage-new-lead" };
    const alias = Object.entries(aliases).find(([name]) => normalized.includes(name));
    if (alias) return detail.stages.find((stage) => stage.stage_id === alias[1]);
    return detail.stages.find((stage) => normalized.includes(stage.name.toLowerCase()));
  }

  function normalizeSpokenMoney(value) {
    const clean = value.toLowerCase().replaceAll(",", "").replaceAll(" dollars", "").replace(/[.!?]+$/g, "").trim();
    const match = clean.match(/^([\d.]+)\s*(thousand|k|million|m)?$/);
    if (!match) return value.trim();
    const multiplier = ["thousand", "k"].includes(match[2]) ? 1000 : ["million", "m"].includes(match[2]) ? 1000000 : 1;
    return String(Math.round(Number(match[1]) * multiplier));
  }

  function refineCrmDictation(value) {
    return String(value || "")
      .replace(/\b([a-z0-9._%+-]+)\s+(?:at|@)\s+([a-z0-9-]+)\s*(?:dot|\.)\s*([a-z]{2,})\b/gi, "$1@$2.$3")
      .replace(/\b(\d{3})[\s.-]?(\d{3})[\s.-]?(\d{4})\b/g, "($1) $2-$3")
      .replace(/(\bnext action\b.*?)\b(?:toot|too|two)\b(?=\s+)/gi, "$1to")
      .replace(/\s+([?.!,])/g, "$1")
      .trim();
  }

  function newClientFromVoice(value) {
    const match = value.match(/\b(?:create|add)\s+(?:a\s+)?(?:new\s+)?client(?:\s+(?:named|called))?\s+(.+)/i);
    if (!match) return null;
    const remainder = match[1].trim();
    const emailMatch = remainder.match(/[a-z0-9._%+-]+@[a-z0-9.-]+\.[a-z]{2,}/i);
    const phoneMatch = remainder.match(/(?:\+?1[\s.-]?)?(?:\(\d{3}\)|\d{3})[\s.-]?\d{3}[\s.-]?\d{4}/);
    const boundaries = [emailMatch?.index, phoneMatch?.index].filter((item) => Number.isInteger(item));
    const nameEnd = boundaries.length ? Math.min(...boundaries) : remainder.length;
    const name = remainder.slice(0, nameEnd).replace(/\b(?:phone|email)(?:\s+is)?\s*$/i, "").trim().replace(/[,:;-]+$/g, "");
    return {
      name,
      email: emailMatch?.[0]?.toLowerCase() || "",
      phone: phoneMatch?.[0] || "",
    };
  }

  function voiceEntityKey(value) {
    return String(value || "").normalize("NFD").replace(/[\u0300-\u036f]/g, "").toLowerCase().replace(/[^a-z0-9]+/g, " ").trim();
  }

  function voiceEditDistance(left, right) {
    const previous = Array.from({ length: right.length + 1 }, (_, index) => index);
    for (let row = 1; row <= left.length; row += 1) {
      const current = [row];
      for (let column = 1; column <= right.length; column += 1) {
        current[column] = Math.min(
          current[column - 1] + 1,
          previous[column] + 1,
          previous[column - 1] + (left[row - 1] === right[column - 1] ? 0 : 1),
        );
      }
      previous.splice(0, previous.length, ...current);
    }
    return previous[right.length];
  }

  function voiceEntityMention(command, entity) {
    if (!entity) return false;
    if (` ${command} `.includes(` ${entity} `)) return true;
    const entityWords = entity.split(" ");
    if (entityWords.length < 2 || entity.length < 7) return false;
    const words = command.split(" ");
    const allowedEdits = Math.max(1, Math.floor(entity.length * 0.12));
    for (let index = 0; index <= words.length - entityWords.length; index += 1) {
      const candidate = words.slice(index, index + entityWords.length).join(" ");
      if (voiceEditDistance(candidate, entity) <= allowedEdits) return true;
    }
    return false;
  }

  async function resolveVoiceDeal(value) {
    const command = voiceEntityKey(value);
    const deals = (state.crmData?.deals || []).filter((deal) => deal.status === "open");
    const matches = deals.filter((deal) => {
      const client = voiceEntityKey(deal.display_name);
      const title = voiceEntityKey(deal.title);
      return voiceEntityMention(command, client) || voiceEntityMention(command, title);
    });
    const unique = [...new Map(matches.map((deal) => [deal.deal_id, deal])).values()];
    if (unique.length > 1) {
      const client = unique[0].display_name || "That client";
      answerVoice(`${client} has ${unique.length} active deals: ${unique.map((deal) => deal.title).join(", ")}. Tell me which property or deal you mean.`);
      recordVoiceOutcome("unrecognized");
      return { handled: true, detail: null };
    }
    const selected = unique[0] || (!state.activeDealDetail && deals.length === 1 ? deals[0] : null);
    if (selected) {
      const detail = await api(`/api/deals/${encodeURIComponent(selected.deal_id)}`);
      state.activeDealDetail = detail;
      return { handled: false, detail };
    }
    if (state.activeDealDetail) return { handled: false, detail: state.activeDealDetail };
    return { handled: false, detail: null };
  }

  async function interpretVoice(text, { reuseLive = false } = {}) {
    const utterance = text.trim();
    if (!utterance) return;
    if (!reuseLive || !commitVoiceLiveMessage(utterance)) voiceMessage("You", utterance);
    const normalized = utterance.toLowerCase().replace(/[?.!]+$/g, "");
    const commandText = utterance.replace(/[?.!]+$/g, "");
    if (["confirm", "confirm it", "yes confirm", "apply it", "do it"].includes(normalized)) { executeVoiceProposal(); return; }
    if (["cancel", "cancel it", "never mind", "do not do it"].includes(normalized)) { cancelVoiceProposal(); return; }
    if (normalized.includes("what can i say") || normalized === "help") { voiceHelp(); return; }
    if (normalized.includes("brief") || normalized.includes("tell me about this client") || normalized.includes("who is this client")) {
      const resolution = await resolveVoiceDeal(commandText);
      if (!resolution.handled) voiceBrief(resolution.detail);
      return;
    }
    if (normalized.includes("follow-up today") || normalized.includes("follow up today") || normalized.includes("needs attention today") || normalized.includes("what should i do today")) { voiceToday(); return; }

    const newClient = newClientFromVoice(commandText);
    if (newClient) {
      if (!newClient.name || !newClient.email || !newClient.phone) {
        const missing = [!newClient.name && "name", !newClient.email && "email", !newClient.phone && "phone"].filter(Boolean).join(", ");
        answerVoice(`I can create that client, but I still need the ${missing}. Say the full name, phone number, and email in one sentence.`);
        recordVoiceOutcome("unrecognized");
        return;
      }
      showVoiceProposal({
        kind: "create-client", name: newClient.name, email: newClient.email, phone: newClient.phone,
        summary: `Create client ${newClient.name} with email ${newClient.email} and phone ${newClient.phone}.`,
        spoken: `create ${newClient.name} with email ${newClient.email} and phone ${newClient.phone}`,
      });
      return;
    }

    const resolution = await resolveVoiceDeal(commandText);
    if (resolution.handled) return;
    const detail = resolution.detail;
    if (!detail) {
      answerVoice("I could not match that name or property to an active CRM deal. Say the client name or deal title, or create a new client first.");
      recordVoiceOutcome("unrecognized");
      return;
    }
    const nextAction = commandText.match(/(?:set|update|change)\s+(?:the\s+)?next action(?:\s+(?:for|of)\s+.+?)?\s+(?:to|as)\s+(.+)/i)
      || commandText.match(/(?:set|update|change)\s+.+?[’']s\s+next action\s+(?:to|as)\s+(.+)/i)
      || commandText.match(/(?:set|update|change)\s+.+?\s+next action\s+(?:to|as)\s+(.+)/i);
    if (nextAction) {
      const value = nextAction[1].trim();
      showVoiceProposal({ kind: "next-action", dealId: detail.deal.deal_id, value, dueAt: detail.deal.next_action_due_at || "", summary: `Set the next action for ${detail.deal.title} to “${value}”.`, spoken: `set the next action to ${value}` });
      return;
    }
    if (/\b(move|advance|change|switch)\b/i.test(commandText) && /\b(stage|deal|client|to)\b/i.test(commandText)) {
      const stage = stageFromVoice(detail, commandText);
      if (stage) {
        showVoiceProposal({ kind: "stage", dealId: detail.deal.deal_id, value: stage.stage_id, stageName: stage.name, summary: `Move ${detail.deal.title} from ${detail.deal.health?.stage || detail.deal.stage_id} to ${stage.name}.`, spoken: `move this deal to ${stage.name}` });
        return;
      }
    }
    const clientUpdate = commandText.match(/(?:set|update|change)\s+(?:the\s+)?(phone(?: number)?|budget|target price|preferred areas?|areas?|property type)\s+(?:to|as)\s+(.+)/i);
    if (clientUpdate) {
      const labels = { phone: "phone", "phone number": "phone", budget: "target_price", "target price": "target_price", area: "preferred_areas", areas: "preferred_areas", "preferred area": "preferred_areas", "preferred areas": "preferred_areas", "property type": "property_type" };
      const spokenField = clientUpdate[1].toLowerCase();
      const field = labels[spokenField];
      const rawValue = clientUpdate[2].trim();
      const value = field === "target_price" ? normalizeSpokenMoney(rawValue) : rawValue;
      const clientName = detail.client?.person?.display_name || "this client";
      showVoiceProposal({ kind: "client", dealId: detail.deal.deal_id, personId: detail.deal.person_id, field, value, summary: `Update ${clientName}’s ${spokenField} to “${value}”.`, spoken: `update ${clientName}’s ${spokenField} to ${value}` });
      return;
    }
    answerVoice("I understood the words, but I’m not confident about the CRM action. Ask for a client brief, today’s follow-ups, a next-action change, a stage move, or a client profile update.");
    recordVoiceOutcome("unrecognized");
  }

  function stopVoiceListening(discard = false) {
    if (voiceState.recorder && voiceState.recorder.state === "recording") {
      voiceState.discardRecording = discard;
      stopParakeetPartialStream();
      voiceState.recorder.stop();
      return;
    }
    if (voiceState.recognition && voiceState.listening) voiceState.recognition.stop();
    voiceState.listening = false;
    $("#voiceListenButton").classList.remove("is-listening");
    $("#voiceListenButton").setAttribute("aria-pressed", "false");
    $("#voiceListenButton span").textContent = "Start listening";
    if (discard) clearVoiceLiveMessage();
  }

  function stopLiveCaptions() {
    const captions = voiceState.captionRecognition;
    voiceState.captionRecognition = null;
    if (!captions) return;
    captions.onend = null;
    captions.onerror = null;
    try { captions.stop(); } catch (error) { /* Recognition may already be ending. */ }
  }

  function startLiveCaptions() {
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Recognition) { updateVoiceLiveMessage("Listening…"); return; }
    const captions = new Recognition();
    captions.continuous = true;
    captions.interimResults = true;
    captions.lang = navigator.language || "en-CA";
    captions.onresult = (event) => {
      let transcript = "";
      for (let index = 0; index < event.results.length; index += 1) transcript += `${event.results[index][0].transcript} `;
      if (transcript.trim()) updateVoiceLiveMessage(transcript);
    };
    captions.onerror = () => { voiceState.captionRecognition = null; };
    captions.onend = () => {
      if (voiceState.listening && voiceState.recorder?.state === "recording" && voiceState.captionRecognition === captions) {
        try { captions.start(); } catch (error) { voiceState.captionRecognition = null; }
      }
    };
    voiceState.captionRecognition = captions;
    updateVoiceLiveMessage("Listening…");
    try { captions.start(); } catch (error) { voiceState.captionRecognition = null; }
  }

  async function transcribeVoiceBlob(blob, { partial = false } = {}) {
    if (!mutationToken) {
      const session = await fetch("/api/session", { cache: "no-store" });
      if (!session.ok) throw new Error("A secure voice session is unavailable");
      mutationToken = (await session.json()).mutation_token || "";
    }
    const extension = /wav/i.test(blob.type) ? "wav" : "webm";
    const response = await fetch(partial ? "/api/voice/transcribe/partial" : "/api/voice/transcribe", {
      method: "POST", cache: "no-store", body: blob,
      headers: { "Content-Type": blob.type || "audio/webm", "X-File-Extension": extension, "X-MailOps-Token": mutationToken },
    });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw new Error(payload.error || `Voice transcription failed (${response.status})`);
    return payload;
  }

  function stopParakeetPartialStream() {
    voiceState.partialActive = false;
    voiceState.partialGeneration += 1;
    voiceState.partialQueued = false;
    if (voiceState.partialTimer) clearInterval(voiceState.partialTimer);
    voiceState.partialTimer = null;
    if (voiceState.partialProcessor) voiceState.partialProcessor.onaudioprocess = null;
    try { voiceState.partialProcessor?.disconnect(); } catch (error) { /* Already disconnected. */ }
    try { voiceState.partialSource?.disconnect(); } catch (error) { /* Already disconnected. */ }
    try { voiceState.partialGain?.disconnect(); } catch (error) { /* Already disconnected. */ }
    voiceState.partialProcessor = null;
    voiceState.partialSource = null;
    voiceState.partialGain = null;
    voiceState.partialAudioContext?.close().catch(() => {});
    voiceState.partialAudioContext = null;
    voiceState.partialPcmChunks = [];
    voiceState.partialPcmSamples = 0;
  }

  function pcm16Blob(chunks) {
    const sampleCount = chunks.reduce((total, chunk) => total + chunk.length, 0);
    const buffer = new ArrayBuffer(sampleCount * 2);
    const view = new DataView(buffer);
    let offset = 0;
    chunks.forEach((chunk) => chunk.forEach((sample) => {
      const safe = Math.max(-1, Math.min(1, sample));
      view.setInt16(offset, safe < 0 ? safe * 32768 : safe * 32767, true);
      offset += 2;
    }));
    return new Blob([buffer], { type: "application/octet-stream" });
  }

  async function startParakeetPartialStream(stream) {
    const AudioRuntime = window.AudioContext || window.webkitAudioContext;
    if (!AudioRuntime) return false;
    const context = new AudioRuntime();
    const source = context.createMediaStreamSource(stream);
    const processor = context.createScriptProcessor(4096, 1, 1);
    const gain = context.createGain();
    gain.gain.value = 0;
    voiceState.partialAudioContext = context;
    voiceState.partialSource = source;
    voiceState.partialProcessor = processor;
    voiceState.partialGain = gain;
    voiceState.partialPcmChunks = [];
    voiceState.partialPcmSamples = 0;
    voiceState.partialSentChunks = 0;
    voiceState.partialActive = true;
    voiceState.partialGeneration += 1;
    voiceState.partialInFlight = false;
    voiceState.partialLastBytes = 0;
    voiceState.partialQueued = false;
    processor.onaudioprocess = (event) => {
      if (!voiceState.partialActive) return;
      const samples = new Float32Array(event.inputBuffer.getChannelData(0));
      voiceState.partialPcmChunks.push(samples);
      voiceState.partialPcmSamples += samples.length;
    };
    source.connect(processor);
    processor.connect(gain);
    gain.connect(context.destination);
    await context.resume();
    voiceState.partialTimer = setInterval(streamParakeetPartial, 900);
    return true;
  }

  function streamParakeetPartial() {
    if (!voiceState.partialActive || !voiceState.listening || !voiceState.streamSession || voiceState.partialSentChunks >= voiceState.partialPcmChunks.length) return;
    if (voiceState.partialInFlight) { voiceState.partialQueued = true; return; }
    const chunks = voiceState.partialPcmChunks.slice(voiceState.partialSentChunks);
    voiceState.partialSentChunks = voiceState.partialPcmChunks.length;
    const blob = pcm16Blob(chunks);
    if (!blob.size) return;
    const generation = voiceState.partialGeneration;
    voiceState.partialInFlight = true;
    fetch("/api/voice/stream/audio", {
      method: "POST", cache: "no-store", body: blob,
      headers: {
        "Content-Type": "application/octet-stream", "X-MailOps-Token": mutationToken,
        "X-Voice-Session": voiceState.streamSession,
        "X-Voice-Sample-Rate": String(Math.round(voiceState.partialAudioContext?.sampleRate || 48000)),
      },
    }).then(async (response) => {
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) throw new Error(payload.error || `Live Parakeet failed (${response.status})`);
      return payload;
    })
      .then((result) => {
        if (generation !== voiceState.partialGeneration || !voiceState.partialActive || !voiceState.listening) return;
        const transcript = String(result.text || "").trim();
        if (transcript) {
          updateVoiceLiveMessage(transcript);
          setVoiceStatus("Parakeet · live transcript", true);
        }
      })
      // Short early chunks can legitimately contain no complete speech yet.
      .catch(() => {})
      .finally(() => {
        if (generation !== voiceState.partialGeneration) return;
        voiceState.partialInFlight = false;
        if (voiceState.partialQueued) {
          voiceState.partialQueued = false;
          streamParakeetPartial();
        }
      });
  }

  async function startParakeetRecording() {
    setVoiceStatus("Warming the live Parakeet stream…", true);
    const streamStart = await api("/api/voice/stream/start", { method: "POST", body: "{}" });
    voiceState.streamSession = streamStart.session;
    const stream = await navigator.mediaDevices.getUserMedia({ audio: true });
    const preferredType = MediaRecorder.isTypeSupported?.("audio/webm;codecs=opus") ? "audio/webm;codecs=opus" : "audio/webm";
    const recorder = new MediaRecorder(stream, { mimeType: preferredType });
    voiceState.stream = stream;
    voiceState.recorder = recorder;
    voiceState.chunks = [];
    voiceState.discardRecording = false;
    recorder.addEventListener("dataavailable", (event) => {
      if (!event.data.size) return;
      voiceState.chunks.push(event.data);
    });
    recorder.addEventListener("stop", async () => {
      const discard = voiceState.discardRecording;
      const chunks = voiceState.chunks;
      const streamSession = voiceState.streamSession;
      voiceState.streamSession = "";
      stopParakeetPartialStream();
      stream.getTracks().forEach((track) => track.stop());
      voiceState.stream = null;
      voiceState.recorder = null;
      voiceState.listening = false;
      $("#voiceListenButton").classList.remove("is-listening");
      $("#voiceListenButton").setAttribute("aria-pressed", "false");
      $("#voiceListenButton span").textContent = "Start listening";
      if (discard || !chunks.length) {
        if (streamSession) api("/api/voice/stream/cancel", { method: "POST", body: JSON.stringify({ session: streamSession }) }).catch(() => {});
        clearVoiceLiveMessage(); setVoiceStatus("Ready to listen"); return;
      }
      setVoiceStatus("Parakeet is finalizing locally…");
      try {
        let result;
        try {
          result = await api("/api/voice/stream/finish", { method: "POST", body: JSON.stringify({ session: streamSession }) });
          if (!result.text) throw new Error("The live stream returned no final words");
        } catch (streamError) {
          result = await transcribeVoiceBlob(new Blob(chunks, { type: preferredType }));
        }
        voiceState.lastSource = "parakeet";
        setVoiceStatus("Refining the Parakeet transcript with Commander-1…");
        await refineAndInterpretVoice(refineCrmDictation(result.text), "parakeet", { reuseLive: true });
      } catch (error) {
        setVoiceStatus(`Could not transcribe that recording. ${error.message}`);
        recordVoiceOutcome("failed");
      }
    });
    voiceState.listening = true;
    await startParakeetPartialStream(stream);
    recorder.start();
    $("#voiceListenButton").classList.add("is-listening");
    $("#voiceListenButton").setAttribute("aria-pressed", "true");
    $("#voiceListenButton span").textContent = "Stop & transcribe";
    setVoiceStatus("Parakeet is listening and transcribing live…", true);
    updateVoiceLiveMessage("Listening…");
  }

  function startBrowserSpeechRecognition() {
    const Recognition = window.SpeechRecognition || window.webkitSpeechRecognition;
    if (!Recognition) {
      setVoiceStatus("Voice recognition is unavailable here; type the command below.");
      $("#voiceTextInput").focus();
      return;
    }
    if (!voiceState.recognition) {
      const recognition = new Recognition();
      recognition.continuous = false;
      recognition.interimResults = true;
      recognition.lang = navigator.language || "en-CA";
      recognition.onresult = (event) => {
        let interim = "";
        let finalText = "";
        for (let index = event.resultIndex; index < event.results.length; index += 1) {
          const value = event.results[index][0].transcript;
          if (event.results[index].isFinal) finalText += value; else interim += value;
        }
        setVoiceStatus(interim ? `Hearing: ${interim}` : "Processing…", true);
        if (interim.trim() || finalText.trim()) updateVoiceLiveMessage(`${finalText} ${interim}`);
        if (finalText.trim()) { stopVoiceListening(); setVoiceStatus("Thinking about the CRM context…"); refineAndInterpretVoice(finalText, "browser-speech", { reuseLive: true }); }
      };
      recognition.onerror = (event) => { stopVoiceListening(); setVoiceStatus(event.error === "not-allowed" ? "Microphone access was not allowed. You can still type commands." : `Could not hear that (${event.error}). Try again.`); };
      recognition.onend = () => { if (voiceState.listening) stopVoiceListening(); };
      voiceState.recognition = recognition;
    }
    window.speechSynthesis?.cancel();
    voiceState.listening = true;
    $("#voiceListenButton").classList.add("is-listening");
    $("#voiceListenButton").setAttribute("aria-pressed", "true");
    $("#voiceListenButton span").textContent = "Listening…";
    setVoiceStatus("Listening…", true);
    updateVoiceLiveMessage("Listening…");
    try { voiceState.recognition.start(); } catch (error) { stopVoiceListening(); setVoiceStatus("The microphone is already in use."); }
  }

  async function startVoiceListening(event) {
    // A pointer click is accepted only when its pointer-down began on this
    // control. This blocks click-through from launchers and disappearing cards
    // while preserving keyboard activation (detail === 0).
    if (event?.detail > 0 && Date.now() - voiceState.listenArmedAt > 1200) return;
    voiceState.listenArmedAt = 0;
    // Some embedded-browser pointer implementations can deliver the launcher's
    // release to the newly rendered control underneath it. A human cannot
    // intentionally open the panel and press Record within this small window.
    if (Date.now() - voiceState.openedAt < 600) return;
    if (voiceState.listening) { stopVoiceListening(); return; }
    const localReady = voiceState.runtime ? voiceState.runtime.connected && voiceState.runtime.parakeet_ready : await loadVoiceRuntime();
    if (localReady && navigator.mediaDevices?.getUserMedia && typeof MediaRecorder !== "undefined") {
      try { await startParakeetRecording(); return; }
      catch (error) {
        if (error?.name === "NotAllowedError") { setVoiceStatus("Microphone access was not allowed. You can still type commands."); return; }
      }
    }
    startBrowserSpeechRecognition();
  }

  function openVoiceAssistant() {
    voiceState.openedAt = Date.now();
    $("#voiceAssistantPanel").hidden = false;
    $("#voiceAssistantLauncher").setAttribute("aria-expanded", "true");
    if (!voiceState.welcomed) {
      voiceState.welcomed = true;
      answerVoice("I’m ready. Open a deal for client-specific updates, or ask what needs attention today.", { speak: false });
    }
    // Keep opening and recording as two distinct user actions. Focusing the
    // microphone button during the launcher's click sequence can activate it
    // in keyboard/assistive browser modes.
    $("#voiceTextInput").focus();
    loadVoiceRuntime();
  }

  function closeVoiceAssistant() {
    stopVoiceListening(true);
    window.speechSynthesis?.cancel();
    $("#voiceAssistantPanel").hidden = true;
    $("#voiceAssistantLauncher").setAttribute("aria-expanded", "false");
    $("#voiceAssistantLauncher").focus();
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
      [state.data, state.fieldData, state.documentData, state.crmData, state.fundingData] = await Promise.all([api("/api/board"), api("/api/field-sales"), api("/api/documents"), api("/api/crm"), api("/api/funding").catch(() => null)]);
      state.obligationsData = await api("/api/obligations").catch(() => null);
      renderDocket();
      renderBoard();
      renderDocuments();
      renderCRM();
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
    const replyLabels = {
      needs_reply: "Reply needed",
      internal_action: "Internal action",
      waiting_external: "Waiting externally",
      no_reply_needed: "No reply needed",
      resolved: "Resolved",
      needs_review: "Reply state review",
    };
    if (card.dispatch_signal) signals.push(`<span class="signal-chip is-urgent">Urgence possible · à vérifier</span>`);
    if (card.mail.is_read === false) signals.push(`<span class="signal-chip is-unread">Unread</span>`);
    if (card.case.reply_state) signals.push(`<span class="signal-chip is-reply-state">${escapeHtml(replyLabels[card.case.reply_state] || card.case.reply_state.replaceAll("_", " "))}</span>`);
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
    state.desktopView = ["documents", "deals", "funding", "obligations"].includes(view) ? view : "board";
    $("#obligationsWorkspace").hidden = state.desktopView !== "obligations";
    $("#documentWorkspace").hidden = state.desktopView !== "documents";
    $("#dealWorkspace").hidden = state.desktopView !== "deals";
    $("#fundingWorkspace").hidden = state.desktopView !== "funding";
    $$(".desktop-surface").forEach((element) => { if (!element.classList.contains("workspace-header")) element.hidden = state.desktopView !== "board"; });
    const crumb = { board: "Email operations", documents: "Documents & evidence", deals: "Client CRM", funding: "Funding & opportunity radar", obligations: "Obligations ledger" };
    $("#breadcrumbCompany").nextElementSibling.nextElementSibling.textContent = crumb[state.desktopView];
    $$(".rail-item").forEach((button) => button.classList.toggle("is-active", button.dataset.desktopView === state.desktopView));
    if (state.desktopView === "documents") renderDocuments();
    if (state.desktopView === "deals") { renderDeals(); renderCRM(); }
    if (state.desktopView === "funding") renderFunding();
    if (state.desktopView === "obligations") renderObligations();
  }

  // ---- Obligations ledger ---------------------------------------------------------
  const RISK_ORDER = ["breached", "critical", "high", "waiting_overdue", "watch", "later"];
  const RISK_LABEL = { breached: "Breached", critical: "Due in 2 days", high: "Due this week", waiting_overdue: "Waiting past promise", watch: "Next 30 days", later: "Later / no date", closed: "Closed" };

  function allObligations() {
    const data = state.obligationsData;
    if (!data) return [];
    const open = RISK_ORDER.flatMap((level) => data.sections[level] || []);
    return open.concat(data.closed || []);
  }

  function visibleObligations() {
    const needle = state.obligationsSearch.trim().toLowerCase();
    return allObligations().filter((item) => {
      const closed = ["satisfied", "cancelled"].includes(item.status);
      if (state.obligationsScope === "closed" && !closed) return false;
      if (state.obligationsScope !== "closed" && closed) return false;
      if (state.obligationsScope === "risk" && !["breached", "critical", "high", "waiting_overdue"].includes(item.risk)) return false;
      if (state.obligationsScope === "week" && !["breached", "critical", "high"].includes(item.risk)) return false;
      if (state.obligationsKind && item.kind !== state.obligationsKind) return false;
      if (state.obligationsProperty && item.property_key !== state.obligationsProperty) return false;
      if (needle && !`${item.title} ${item.counterparty} ${item.owner} ${item.notes}`.toLowerCase().includes(needle)) return false;
      return true;
    });
  }

  function obligationRow(item) {
    const active = item.obligation_id === state.selectedObligationId;
    const amount = item.amount ? `${Number(item.amount).toLocaleString("en-CA", { minimumFractionDigits: 2 })} ${item.currency}` : "";
    return `<button class="funding-row obligation-row${active ? " is-active" : ""}" type="button" data-obligation-id="${escapeHtml(item.obligation_id)}">
      <span class="obligation-risk is-${escapeHtml(item.risk)}">${escapeHtml(RISK_LABEL[item.risk] || item.risk)}</span>
      <span class="funding-row-copy"><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(item.counterparty || "no counterparty")}${item.property_key ? " · " + escapeHtml(item.property_key) : ""} · ${escapeHtml(item.owner)}${item.waiting_on ? " · waiting on " + escapeHtml(item.waiting_on) : ""}</small></span>
      <span class="funding-row-meta"><span class="funding-chip">${escapeHtml(item.kind.replace("_", " "))}</span>${item.due_at ? `<span>${escapeHtml(item.due_at.slice(0, 10))}</span>` : ""}${amount ? `<span>${escapeHtml(amount)}</span>` : ""}${item.missing_evidence ? `<span class="funding-chip is-urgent">no evidence</span>` : ""}</span>
    </button>`;
  }

  function obligationForm() {
    const data = state.obligationsData;
    return `<form class="obligation-form" id="obligationForm">
      <strong>New obligation</strong>
      <label>Title<input name="title" required maxlength="300"></label>
      <div class="obligation-form-row">
        <label>Kind<select name="kind">${(data.kinds || []).map((kind) => `<option value="${escapeHtml(kind)}">${escapeHtml(kind.replace("_", " "))}</option>`).join("")}</select></label>
        <label>Due date<input name="due_at" type="date"></label>
      </div>
      <div class="obligation-form-row">
        <label>Counterparty<input name="counterparty"></label>
        <label>Amount (CAD)<input name="amount" inputmode="decimal"></label>
      </div>
      <div class="obligation-form-row">
        <label>Property<input name="property_key" placeholder="SDC Enticy"></label>
        <label>Owner<input name="owner" placeholder="Arnaud Bellemare"></label>
      </div>
      <label>Consequence if missed<input name="consequence"></label>
      <label>Notes<textarea name="notes" rows="2"></textarea></label>
      <div class="obligation-form-actions"><button type="button" class="text-button" id="obligationFormCancel">Cancel</button><button type="submit">Save</button></div>
    </form>`;
  }

  function obligationInspector(item) {
    if (!item) return `<div class="document-inspector-empty"><strong>No obligation selected</strong><p>Pick a row, or add a new commitment.</p></div>`;
    const statuses = state.obligationsData.statuses || [];
    const amount = item.amount ? `${Number(item.amount).toLocaleString("en-CA", { minimumFractionDigits: 2 })} ${item.currency}` : "";
    return `<div class="funding-detail">
      <div><span class="obligation-risk is-${escapeHtml(item.risk)}">${escapeHtml(RISK_LABEL[item.risk] || item.risk)}</span> <span class="funding-chip">${escapeHtml(item.kind.replace("_", " "))}</span> <span class="funding-chip is-reviewed">${escapeHtml(item.status.replace("_", " "))}</span></div>
      <h2>${escapeHtml(item.title)}</h2>
      <dl>
        <dt>Counterparty</dt><dd>${escapeHtml(item.counterparty || "—")}</dd>
        <dt>Owner</dt><dd>${escapeHtml(item.owner || "—")}</dd>
        ${item.property_key ? `<dt>Property</dt><dd>${escapeHtml(item.property_key)}</dd>` : ""}
        <dt>Due</dt><dd>${item.due_at ? escapeHtml(item.due_at.slice(0, 10)) : "no date"} · ${escapeHtml(item.risk_reason || "")}</dd>
        ${item.waiting_on ? `<dt>Waiting on</dt><dd>${escapeHtml(item.waiting_on)}${item.promised_at ? " · promised " + escapeHtml(item.promised_at.slice(0, 10)) : ""}</dd>` : ""}
        ${amount ? `<dt>Amount</dt><dd>${escapeHtml(amount)}</dd>` : ""}
        ${item.consequence ? `<dt>Consequence</dt><dd>${escapeHtml(item.consequence)}</dd>` : ""}
        <dt>Source</dt><dd>${escapeHtml(item.source_type)}${item.source_id ? " · " + escapeHtml(item.source_id.slice(0, 40)) : ""}</dd>
        ${item.satisfied_at ? `<dt>Satisfied</dt><dd>${escapeHtml(formatDate(item.satisfied_at, true))} · ${escapeHtml(item.satisfied_by)}</dd>` : ""}
      </dl>
      ${item.notes ? `<p>${escapeHtml(item.notes)}</p>` : ""}
      <div><strong>Evidence (${item.evidence.length})</strong><ul>${item.evidence.length ? item.evidence.map((e) => `<li>${escapeHtml(e.type)} · ${escapeHtml(e.label || e.ref)}${e.ref && /^https?:/.test(e.ref) ? ` <a href="${escapeHtml(e.ref)}" target="_blank" rel="noopener noreferrer">open</a>` : ""}</li>`).join("") : "<li>None yet</li>"}</ul>
        <div class="funding-actions"><button type="button" class="text-button" id="obligationEvidenceButton" data-obligation-id="${escapeHtml(item.obligation_id)}">Attach evidence…</button></div></div>
      <div><strong>Status</strong><div class="funding-actions">${statuses.map((status) => `<button type="button" class="text-button obligation-status${item.status === status ? " is-active" : ""}" data-obligation-status="${escapeHtml(status)}" data-obligation-id="${escapeHtml(item.obligation_id)}">${escapeHtml(status.replace("_", " "))}</button>`).join("")}</div><small>Satisfied requires evidence. Recorded locally and audited; nothing is paid or sent from here.</small></div>
    </div>`;
  }

  async function saveObligation(id, body) {
    const path = id ? `/api/obligations/${encodeURIComponent(id)}/update` : "/api/obligations/create";
    await api(path, { method: "POST", body: JSON.stringify({ ...body, by: "Dashboard operator" }) });
    state.obligationsData = await api("/api/obligations");
  }

  function renderObligations() {
    const data = state.obligationsData;
    if (!data) { $("#obligationsResults").innerHTML = `<div class="empty-column">The obligations ledger is unavailable.</div>`; return; }
    const counts = data.counts;
    const attention = (counts.breached || 0) + (counts.critical || 0) + (counts.high || 0) + (counts.waiting_overdue || 0);
    $("#obligationsRisk").textContent = attention;
    $("#obligationsWeek").textContent = (counts.breached || 0) + (counts.critical || 0) + (counts.high || 0);
    $("#obligationsOpen").textContent = data.open_total;
    $("#obligationsClosed").textContent = (data.closed || []).length;
    $("#obligationsAsOf").textContent = `As of ${formatDate(data.as_of, true)}`;
    $("#obligationsPayments").textContent = data.payments_due_soon ? `Payments breached or due within 7 days: ${Number(data.payments_due_soon).toLocaleString("en-CA", { minimumFractionDigits: 2 })} CAD` : "No payment due within 7 days";
    const kindSelect = $("#obligationsKind");
    if (kindSelect.dataset.filled !== "1") { kindSelect.innerHTML = `<option value="">All kinds</option>${(data.kinds || []).map((kind) => `<option value="${escapeHtml(kind)}">${escapeHtml(kind.replace("_", " "))}</option>`).join("")}`; kindSelect.dataset.filled = "1"; }
    kindSelect.value = state.obligationsKind;
    const propertySelect = $("#obligationsProperty");
    const properties = (data.properties || []).join("|");
    if (propertySelect.dataset.filled !== properties) { propertySelect.innerHTML = `<option value="">All</option>${(data.properties || []).map((key) => `<option value="${escapeHtml(key)}">${escapeHtml(key)}</option>`).join("")}`; propertySelect.dataset.filled = properties; }
    propertySelect.value = state.obligationsProperty;
    const items = visibleObligations();
    if (state.selectedObligationId && !items.some((item) => item.obligation_id === state.selectedObligationId)) state.selectedObligationId = null;
    if (!state.selectedObligationId && items.length) state.selectedObligationId = items[0].obligation_id;
    let html = "";
    let group = "";
    for (const item of items) {
      const label = RISK_LABEL[item.risk] || item.risk;
      if (label !== group) { group = label; html += `<div class="obligation-group">${escapeHtml(label)}</div>`; }
      html += obligationRow(item);
    }
    $("#obligationsResults").innerHTML = html || `<div class="empty-column">Nothing here. Add a commitment, import a list, or sync from MailOps.</div>`;
    const selected = allObligations().find((item) => item.obligation_id === state.selectedObligationId) || null;
    const signals = data.signals || {};
    const signalHtml = `<div class="obligation-signals"><strong>Signals from MailOps</strong><ul>${(signals.invoice_exceptions || []).map((row) => `<li>Invoice ${escapeHtml(row.invoice_number || "?")} · ${escapeHtml(row.customer || "?")} · ${escapeHtml(String(row.amount || "?"))} · ${escapeHtml(row.state)}</li>`).join("")}${(signals.waiting_cases || []).map((row) => `<li>Waiting: ${escapeHtml(row.title.slice(0, 70))} · on ${escapeHtml(row.waiting_for)}</li>`).join("")}${(signals.funding_closing_soon || []).map((row) => `<li>Funding closes ${escapeHtml(String(row.deadline_at).slice(0, 10))}: ${escapeHtml(row.title.slice(0, 70))}</li>`).join("") || ""}</ul></div>`;
    $("#obligationsInspector").innerHTML = (state.obligationsFormOpen ? obligationForm() : "") + obligationInspector(selected) + signalHtml;
    $$("[data-obligation-id].obligation-row").forEach((button) => button.addEventListener("click", () => { state.selectedObligationId = button.dataset.obligationId; renderObligations(); }));
    $$(".obligation-status").forEach((button) => button.addEventListener("click", async () => {
      const status = button.dataset.obligationStatus;
      const body = { status };
      if (status === "satisfied") {
        const proof = window.prompt("Evidence that this obligation is satisfied (receipt number, message, document, photo)…");
        if (!proof) return;
        body.evidence = [proof];
      }
      if (status === "waiting") {
        const on = window.prompt("Waiting on whom?");
        if (on) body.waiting_on = on;
      }
      try { await saveObligation(button.dataset.obligationId, body); renderObligations(); } catch (error) { alert(error.message || "The change could not be recorded"); }
    }));
    const evidenceButton = $("#obligationEvidenceButton");
    if (evidenceButton) evidenceButton.addEventListener("click", async () => {
      const proof = window.prompt("Describe the evidence (receipt, message subject, document name, photo)…");
      if (!proof) return;
      try { await saveObligation(evidenceButton.dataset.obligationId, { evidence: [proof] }); renderObligations(); } catch (error) { alert(error.message || "Evidence not recorded"); }
    });
    const form = $("#obligationForm");
    if (form) {
      $("#obligationFormCancel").addEventListener("click", () => { state.obligationsFormOpen = false; renderObligations(); });
      form.addEventListener("submit", async (event) => {
        event.preventDefault();
        const fields = Object.fromEntries(new FormData(form).entries());
        Object.keys(fields).forEach((key) => { if (fields[key] === "") delete fields[key]; });
        try { await saveObligation("", fields); state.obligationsFormOpen = false; state.obligationsScope = "open"; $$("[data-obligation-scope]").forEach((value) => value.classList.toggle("is-active", value.dataset.obligationScope === "open")); renderObligations(); } catch (error) { alert(error.message || "The obligation could not be saved"); }
      });
    }
  }

  // ---- Funding & opportunity radar -------------------------------------------
  function visibleFunding() {
    const data = state.fundingData;
    if (!data) return [];
    const needle = state.fundingSearch.trim().toLowerCase();
    return data.opportunities.filter((item) => {
      if (state.fundingScope === "new" && item.review_status !== "new") return false;
      if (state.fundingScope === "closing" && !(item.days_to_deadline !== null && item.days_to_deadline >= 0 && item.days_to_deadline <= 14)) return false;
      if (state.fundingScope === "interested" && !["interested", "applied"].includes(item.review_status)) return false;
      if (state.fundingScope !== "interested" && ["dismissed", "not_eligible"].includes(item.review_status)) return false;
      if (state.fundingCategory && item.category !== state.fundingCategory) return false;
      if (state.fundingJurisdiction && item.jurisdiction !== state.fundingJurisdiction) return false;
      if (needle && !`${item.title} ${item.provider} ${item.region} ${item.summary}`.toLowerCase().includes(needle)) return false;
      return true;
    });
  }

  function fundingDeadlineChip(item) {
    if (item.days_to_deadline === null || item.days_to_deadline === undefined) return "";
    const days = Math.round(item.days_to_deadline);
    const label = days < 0 ? "closed" : days === 0 ? "closes today" : `${days} d left`;
    return `<span class="funding-chip${days <= 7 ? " is-urgent" : ""}">${escapeHtml(label)}</span>`;
  }

  function fundingRow(item) {
    const active = item.opportunity_id === state.selectedFundingId;
    return `<button class="funding-row${active ? " is-active" : ""}" type="button" data-funding-id="${escapeHtml(item.opportunity_id)}">
      <span class="funding-score">${Math.round(item.match_score)}<small>score</small></span>
      <span class="funding-row-copy"><strong>${escapeHtml(item.title)}</strong><small>${escapeHtml(item.provider || "provider unknown")} · ${escapeHtml(item.jurisdiction)}${item.region ? " · " + escapeHtml(item.region) : ""}</small></span>
      <span class="funding-row-meta"><span class="funding-chip">${escapeHtml(item.category.replace("_", " "))}</span>${fundingDeadlineChip(item)}${item.review_status !== "new" ? `<span class="funding-chip is-reviewed">${escapeHtml(item.review_status.replace("_", " "))}</span>` : ""}</span>
    </button>`;
  }

  function fundingInspector(item) {
    if (!item) return `<div class="document-inspector-empty"><strong>No opportunity selected</strong><p>Pick a row to see its evidence, reasons, and next steps.</p></div>`;
    const data = state.fundingData;
    const statuses = data.review_statuses || [];
    return `<div class="funding-detail">
      <div><span class="funding-chip">${escapeHtml(item.category.replace("_", " "))}</span> <span class="funding-chip">${escapeHtml(item.jurisdiction)}</span> ${fundingDeadlineChip(item)}</div>
      <h2>${escapeHtml(item.title)}</h2>
      <dl>
        <dt>Provider</dt><dd>${escapeHtml(item.provider || "unknown")}</dd>
        <dt>Source</dt><dd>${escapeHtml(item.source_id)} · seen ${escapeHtml(formatDate(item.last_seen_at, true))}</dd>
        ${item.published_at ? `<dt>Published</dt><dd>${escapeHtml(formatDate(item.published_at))}</dd>` : ""}
        ${item.deadline_at ? `<dt>Deadline</dt><dd>${escapeHtml(formatDate(item.deadline_at, true))}</dd>` : ""}
        ${item.region ? `<dt>Region</dt><dd>${escapeHtml(item.region)}</dd>` : ""}
        <dt>Score</dt><dd>${escapeHtml(String(item.match_score))} / 100</dd>
        <dt>Link</dt><dd><a href="${escapeHtml(item.url)}" target="_blank" rel="noopener noreferrer">${escapeHtml(item.url)}</a></dd>
        ${item.review_status !== "new" ? `<dt>Decision</dt><dd>${escapeHtml(item.review_status.replace("_", " "))} · ${escapeHtml(item.reviewed_by || "")} ${item.review_note ? "· " + escapeHtml(item.review_note) : ""}</dd>` : ""}
      </dl>
      ${item.summary ? `<p>${escapeHtml(item.summary)}</p>` : ""}
      <div><strong>Why it matches</strong><ul>${(item.match_reasons || []).map((reason) => `<li>${escapeHtml(reason)}</li>`).join("")}</ul></div>
      <div><strong>Your decision</strong><div class="funding-actions">${statuses.map((status) => `<button type="button" class="text-button funding-review${item.review_status === status ? " is-active" : ""}" data-funding-status="${escapeHtml(status)}" data-funding-id="${escapeHtml(item.opportunity_id)}">${escapeHtml(status.replace("_", " "))}</button>`).join("")}</div><small>Recorded locally and audited. Applying happens on the source site, by a person.</small></div>
    </div>`;
  }

  function renderFunding() {
    const data = state.fundingData;
    if (!data) { $("#fundingResults").innerHTML = `<div class="empty-column">The funding radar is unavailable. Run funding-scan from the CLI or check the dashboard log.</div>`; return; }
    $("#fundingAll").textContent = data.counts.all;
    $("#fundingNew").textContent = data.counts.new;
    $("#fundingClosing").textContent = data.counts.closing_soon;
    $("#fundingInterested").textContent = data.counts.interested + data.counts.applied;
    $("#fundingLastScan").textContent = data.last_scan_at ? `Last scan ${formatDate(data.last_scan_at, true)}` : "Never scanned";
    $("#fundingProfileGaps").textContent = data.profile_gaps.length ? `Profile gaps: ${data.profile_gaps.join(", ")}` : "Profile complete";
    const select = $("#fundingCategory");
    const options = (data.categories || []).map((category) => `<option value="${escapeHtml(category)}">${escapeHtml(category.replace("_", " "))}</option>`).join("");
    if (select.dataset.filled !== "1") { select.innerHTML = `<option value="">All categories</option>${options}`; select.dataset.filled = "1"; }
    select.value = state.fundingCategory;
    $("#fundingJurisdiction").value = state.fundingJurisdiction;
    const items = visibleFunding();
    if (state.selectedFundingId && !items.some((item) => item.opportunity_id === state.selectedFundingId)) state.selectedFundingId = null;
    if (!state.selectedFundingId && items.length) state.selectedFundingId = items[0].opportunity_id;
    $("#fundingResults").innerHTML = items.length ? items.map(fundingRow).join("") : `<div class="empty-column">No opportunity matches this view. The daily scan runs at 07:30; press “Scan now” to refresh from the public sources.</div>`;
    const selected = data.opportunities.find((item) => item.opportunity_id === state.selectedFundingId) || null;
    const sources = (data.sources || []).filter((source) => source.automatic);
    $("#fundingInspector").innerHTML = fundingInspector(selected) + `<div class="funding-sources"><strong>Sources</strong><ul>${sources.map((source) => `<li class="${source.last_status === "error" ? "is-error" : ""}">${escapeHtml(source.name)} — ${escapeHtml(source.last_status || "never")}${source.last_fetched_at ? " · " + escapeHtml(formatDate(source.last_fetched_at, true)) : ""}${source.last_error ? " · " + escapeHtml(source.last_error) : ""}</li>`).join("")}</ul></div>`;
    $$("[data-funding-id].funding-row").forEach((button) => button.addEventListener("click", () => { state.selectedFundingId = button.dataset.fundingId; renderFunding(); }));
    $$(".funding-review").forEach((button) => button.addEventListener("click", async () => {
      try {
        const updated = await api(`/api/funding/${encodeURIComponent(button.dataset.fundingId)}/review`, { method: "POST", body: JSON.stringify({ status: button.dataset.fundingStatus, by: "Dashboard operator" }) });
        const index = data.opportunities.findIndex((item) => item.opportunity_id === updated.opportunity_id);
        if (index >= 0) data.opportunities[index] = { ...data.opportunities[index], ...updated };
        data.counts.new = data.opportunities.filter((item) => item.review_status === "new").length;
        data.counts.interested = data.opportunities.filter((item) => item.review_status === "interested").length;
        data.counts.applied = data.opportunities.filter((item) => item.review_status === "applied").length;
        renderFunding();
      } catch (error) { alert(error.message || "The decision could not be recorded"); }
    }));
  }

  async function runFundingScan() {
    if (state.fundingBusy) return;
    state.fundingBusy = true;
    const button = $("#fundingScanButton");
    button.disabled = true;
    button.textContent = "Scanning…";
    try {
      await api("/api/funding/scan", { method: "POST", body: JSON.stringify({}) });
      state.fundingData = await api("/api/funding");
      renderFunding();
    } catch (error) {
      alert(error.message || "The scan failed");
    } finally {
      state.fundingBusy = false;
      button.disabled = false;
      button.textContent = "Scan now";
    }
  }

  function crmEmpty(title, detail) {
    return `<div class="crm-empty"><strong>${escapeHtml(title)}</strong><p>${escapeHtml(detail)}</p></div>`;
  }

  function renderCRM() {
    if (!state.crmData) return;
    $$('[data-crm-tab]').forEach((button) => {
      const active = button.dataset.crmTab === state.crmTab;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-selected", String(active));
    });
    $$('[data-crm-panel]').forEach((panel) => { panel.hidden = panel.dataset.crmPanel !== state.crmTab; });
    $("#newDealButton").hidden = state.crmTab !== "pipeline";
    $("#dealTally").hidden = state.crmTab !== "pipeline";
    $("#crmLeadCount").textContent = state.crmData.leads.filter((lead) => ["open", "qualified"].includes(lead.status)).length + state.crmData.inquiries.length;
    renderCRMLeads();
    renderCRMClients();
    renderCRMActivities();
    renderCRMAutomations();
    renderCRMSync();
  }

  function renderCRMLeads() {
    const inbox = state.crmData.inquiries;
    const leads = state.crmData.leads;
    $("#crmLeads").innerHTML = `<div class="crm-section-head"><div><p class="eyebrow">Separate lead inbox</p><h2>New property inquiries</h2></div><span>${inbox.length} unreviewed · ${leads.length} captured</span></div>
      <div class="crm-lead-grid">
        ${inbox.map((item) => `<article class="crm-card crm-inquiry"><div class="crm-card-top"><span class="crm-badge">${escapeHtml(item.kind.replaceAll("_", " "))}</span><time>${formatDate(item.received_at, true)}</time></div><h3>${escapeHtml(item.subject)}</h3><p>${escapeHtml(item.sender)}</p>${item.availability_candidates?.length ? `<small>Availability: ${escapeHtml(item.availability_candidates.join(", "))}</small>` : ""}<button type="button" data-capture-inquiry="${escapeHtml(item.message_id)}">Add to leads</button></article>`).join("") || crmEmpty("Inbox is clear", "New Centris and showing requests will appear here automatically.")}
        ${leads.map((lead) => `<article class="crm-card"><div class="crm-card-top"><span class="crm-badge is-ledger">${escapeHtml(lead.status)}</span><time>${formatDate(lead.updated_at, true)}</time></div><h3>${escapeHtml(lead.title)}</h3><p>${escapeHtml(lead.display_name || lead.source_name || "Unassigned lead")}</p><small>${escapeHtml(lead.next_action || "Next action not set")}</small>${lead.person_id ? `<button type="button" class="quiet-button" data-client-360="${escapeHtml(lead.person_id)}">Open client file</button>` : ""}</article>`).join("")}
      </div>`;
    $$('[data-capture-inquiry]').forEach((button) => button.addEventListener("click", async () => {
      button.disabled = true;
      try {
        await api("/api/leads/from-inquiry", { method: "POST", body: JSON.stringify({ message_id: button.dataset.captureInquiry }) });
        await refreshCRM();
        toast("Inquiry added to the lead inbox");
      } catch (error) { button.disabled = false; toast(error.message); }
    }));
    bindClient360Buttons();
  }

  function renderCRMClients() {
    const clients = state.crmData.clients;
    $("#crmClients").innerHTML = `<div class="crm-client-list"><div class="crm-section-head"><div><p class="eyebrow">Unified Client 360</p><h2>Client roster</h2></div><span>${clients.length} clients</span></div>
      <div class="crm-roster">${clients.map((client) => `<button type="button" data-client-360="${escapeHtml(client.person_id)}"><span class="client-option-avatar">${escapeHtml(String(client.display_name || "?").split(/\s+/).slice(0,2).map((part) => part[0]).join(""))}</span><span><strong>${escapeHtml(client.display_name)}</strong><small>${escapeHtml(client.email || formatPhone(client.phone) || "No contact channel")}</small></span><b>›</b></button>`).join("") || crmEmpty("No clients yet", "Capture a lead or open a new deal to create the first client file.")}</div></div>
      <aside class="crm-client-preview"><p class="eyebrow">How it works</p><h2>One chronological file</h2><p>Inbox and Sent mail link by every known client email. Activities, showings, documents, cases, and deals join the same evidence rail without guessing which deal an email belongs to.</p><div class="crm-link-proof"><span>Inbox</span><span>Sent</span><span>Activities</span><span>Documents</span></div></aside>`;
    bindClient360Buttons();
  }

  function renderCRMActivities() {
    const activities = state.crmData.activities;
    const open = activities.filter((item) => item.status === "open");
    const complete = activities.filter((item) => item.status !== "open").slice(-20).reverse();
    const clientOptions = state.crmData.clients.map((client) => `<option value="${escapeHtml(client.person_id)}">${escapeHtml(client.display_name)}</option>`).join("");
    $("#crmActivities").innerHTML = `<div class="crm-section-head"><div><p class="eyebrow">Calendar & showings</p><h2>Activities</h2></div><button type="button" id="crmNewActivity">Schedule activity</button></div>
      <form class="crm-activity-form" id="crmActivityForm" hidden><label>Type<select id="crmActivityType"><option>call</option><option>task</option><option>meeting</option><option>appointment</option><option>showing</option><option>site_visit</option></select></label><label>Client<select id="crmActivityClient"><option value="">No client</option>${clientOptions}</select></label><label>Subject<input id="crmActivitySubject" required placeholder="Showing at 1160 Mackay"></label><label>Starts<input id="crmActivityStarts" type="datetime-local"></label><label>Location<input id="crmActivityLocation" placeholder="Address or meeting link"></label><div><button type="button" class="quiet-button" id="crmActivityCancel">Cancel</button><button type="submit">Create activity</button></div></form>
      <div class="crm-activity-columns"><section><h3>Upcoming <span>${open.length}</span></h3>${open.map(crmActivityCard).join("") || crmEmpty("Nothing scheduled", "Create the next call, meeting, or showing.")}</section><section><h3>Completed</h3>${complete.map(crmActivityCard).join("") || crmEmpty("No completed activities", "Completed work stays visible in the client timeline.")}</section></div>`;
    $("#crmNewActivity").addEventListener("click", () => { $("#crmActivityForm").hidden = false; $("#crmActivitySubject").focus(); });
    $("#crmActivityCancel").addEventListener("click", () => { $("#crmActivityForm").hidden = true; });
    $("#crmActivityForm").addEventListener("submit", async (event) => {
      event.preventDefault();
      const starts = $("#crmActivityStarts").value;
      try {
        await api("/api/activities/create", { method: "POST", body: JSON.stringify({ activity_type: $("#crmActivityType").value, person_id: $("#crmActivityClient").value, subject: $("#crmActivitySubject").value, starts_at: starts ? new Date(starts).toISOString() : "", location: $("#crmActivityLocation").value }) });
        await refreshCRM(); toast("Activity scheduled");
      } catch (error) { toast(error.message); }
    });
    $$('[data-complete-activity]').forEach((button) => button.addEventListener("click", async () => {
      await api(`/api/activities/${encodeURIComponent(button.dataset.completeActivity)}/complete`, { method: "POST", body: JSON.stringify({ outcome: "Completed", by: "Operator" }) });
      await refreshCRM(); toast("Activity completed");
    }));
  }

  function crmActivityCard(item) {
    const when = item.starts_at || item.due_at;
    const location = item.metadata?.location || item.location?.address || "";
    return `<article class="crm-activity"><span class="crm-activity-icon">${["showing", "visit", "site_visit"].includes(item.activity_type) ? "⌂" : "◷"}</span><div><strong>${escapeHtml(item.subject)}</strong><small>${escapeHtml(item.display_name || item.deal_title || item.lead_title || item.activity_type)} · ${formatDate(when, true)}</small>${location ? `<small>${escapeHtml(location)}</small>` : ""}</div>${item.status === "open" ? `<button type="button" data-complete-activity="${escapeHtml(item.activity_id)}" aria-label="Mark complete">✓</button>` : `<span class="crm-done">Done</span>`}</article>`;
  }

  function renderCRMAutomations() {
    $("#crmAutomations").innerHTML = `<div class="crm-section-head"><div><p class="eyebrow">Follow-up automations</p><h2>Safe, review-first reminders</h2></div><span>No automatic sending</span></div><div class="crm-automation-grid">${state.crmData.automations.map((rule) => `<article class="crm-automation"><div><span class="automation-status ${rule.enabled ? "is-on" : ""}"></span><strong>${escapeHtml(rule.name)}</strong></div><p>${escapeHtml(rule.description)}</p><dl><div><dt>Cadence</dt><dd>${escapeHtml(rule.cadence)}</dd></div><div><dt>Last run</dt><dd>${escapeHtml(relativeTime(rule.last_run_at))}</dd></div></dl><small>Creates an internal review alert. It never emails or calls a client on its own.</small></article>`).join("")}</div>`;
  }

  function renderCRMSync() {
    const sync = state.crmData.sync;
    const configured = sync.state !== "unconfigured";
    $("#crmSync").innerHTML = `<div class="crm-section-head"><div><p class="eyebrow">Live Pipedrive synchronization</p><h2>${sync.state === "connected" ? "Pipedrive connected" : sync.state === "disabled" ? "Pipedrive configured but disabled" : "Connect Pipedrive"}</h2></div><span class="crm-sync-state is-${escapeHtml(sync.state)}">${escapeHtml(sync.state)}</span></div>
      <div class="crm-sync-grid"><article class="crm-sync-card"><h3>Connection</h3><p>${configured ? "The connector uses a secret reference outside the browser. Enable it only after a read-only tenant smoke test." : "No live tenant is registered yet. Add the API token to macOS Keychain or an environment secret, then register the disabled connector manifest."}</p><div class="crm-sync-flow"><span>Outlook</span><b>↔</b><span>Client 360</span><b>↔</b><span>Pipedrive</span></div><small>Raw tokens are never stored in this page or returned by the API.</small></article>
      <article class="crm-sync-card"><h3>Sync health</h3><dl><div><dt>Entity cursors</dt><dd>${sync.cursors.length}</dd></div><div><dt>Open conflicts</dt><dd>${sync.conflicts.length}</dd></div><div><dt>Writes</dt><dd>Approval-bound</dd></div></dl>${sync.conflicts.length ? `<p class="crm-warning">Resolve ${sync.conflicts.length} conflict${sync.conflicts.length === 1 ? "" : "s"} before advancing affected records.</p>` : `<p class="crm-good">No open synchronization conflicts.</p>`}</article></div>`;
  }

  async function refreshCRM() {
    state.crmData = await api("/api/crm");
    state.fieldData = await api("/api/field-sales");
    renderCRM(); renderDeals();
  }

  function bindClient360Buttons() {
    $$('[data-client-360]').forEach((button) => button.addEventListener("click", () => openClient360(button.getAttribute("data-client-360"))));
  }

  async function openClient360(personId) {
    const drawer = $("#dealDrawer");
    drawer.classList.add("is-open"); drawer.setAttribute("aria-hidden", "false"); drawer.removeAttribute("inert");
    $("#dealDrawerKicker").textContent = "Unified Client 360";
    $("#dealDrawerTitle").textContent = "Loading client…";
    $("#dealDrawerBody").innerHTML = `<p class="drawer-loading">Linking Inbox, Sent, activities, and evidence…</p>`;
    try {
      const file = await api(`/api/clients/${encodeURIComponent(personId)}/360`);
      renderClient360(file);
    } catch (error) { $("#dealDrawerBody").innerHTML = `<p class="drawer-loading">${escapeHtml(error.message)}</p>`; }
  }

  function renderClient360(file) {
    const person = file.person;
    const phone = formatPhone(file.channels.find((channel) => channel.channel_type === "phone")?.value) || "Not set";
    const email = file.channels.find((channel) => channel.channel_type === "email")?.value || "Not set";
    $("#dealDrawerKicker").textContent = `${file.mail_linking.matched} automatically linked emails`;
    $("#dealDrawerTitle").textContent = person.display_name;
    $("#dealDrawerBody").innerHTML = `<section class="client360-identity"><div><span class="client360-avatar">${escapeHtml(person.display_name.split(/\s+/).slice(0,2).map((part) => part[0]).join(""))}</span><div><strong>${escapeHtml(email)}</strong><small>${escapeHtml(phone)}</small></div></div><span class="crm-badge is-ledger">Automatic mail linking</span></section>
      <section class="client360-next"><p class="eyebrow">Next commitment</p>${file.next_commitment ? `<strong>${escapeHtml(file.next_commitment.next_action)}</strong><small>${formatDate(file.next_commitment.next_action_due_at, true)} · ${escapeHtml(file.next_commitment.title)}</small>` : `<strong>No next commitment</strong><small>Open a deal or schedule an activity to close the follow-up loop.</small>`}</section>
      <div class="client360-facts"><div><small>Areas</small><strong>${escapeHtml(person.preferred_areas.join(", ") || "Not set")}</strong></div><div><small>Target</small><strong>${escapeHtml(person.target_price || "Not set")}</strong></div><div><small>Property</small><strong>${escapeHtml(person.property_type || "Not set")}</strong></div><div><small>Deals</small><strong>${file.deals.length}</strong></div></div>
      <section class="client360-timeline"><div class="crm-section-head"><div><p class="eyebrow">Chronological evidence</p><h3>Timeline</h3></div><span>Inbox + Sent + CRM</span></div>${file.timeline.map((item) => `<article class="timeline-event is-${escapeHtml(item.kind)}"><span>${item.kind === "email" ? (item.direction === "outbound" ? "↗" : "↙") : item.kind === "activity" ? "◷" : "▤"}</span><div><div><strong>${escapeHtml(item.title)}</strong><time>${formatDate(item.occurred_at, true)}</time></div><small>${escapeHtml(item.direction)} · ${escapeHtml(item.subtype || item.kind)}</small><p>${escapeHtml(item.summary || "")}</p></div></article>`).join("") || crmEmpty("No timeline events", "Linked email and client work will appear here.")}</section>`;
  }

  const DEAL_STATE_LABELS = { on_track: "On track", stale: "Stale", overdue: "Overdue", rotting: "No next action" };
  const PROPERTY_TYPES = ["", "Condo", "House", "Townhouse", "Duplex / multiplex", "Land", "Commercial", "Other"];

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
    state.activeDealDetail = null;
  }

  function openDeleteDealDialog(detail) {
    const deal = detail.deal;
    const clientName = detail.client?.person?.display_name || "this client";
    state.deleteDealTarget = { dealId: deal.deal_id, title: deal.title };
    $("#deleteDealDescription").textContent = `“${deal.title}” for ${clientName} will disappear from the pipeline and active deal lists.`;
    $("#deleteDealError").textContent = "";
    $("#confirmDeleteDeal").disabled = false;
    $("#deleteDealDialog").showModal();
  }

  async function confirmDeleteDeal() {
    const target = state.deleteDealTarget;
    if (!target) return;
    const button = $("#confirmDeleteDeal");
    button.disabled = true;
    button.textContent = "Deleting…";
    $("#deleteDealError").textContent = "";
    try {
      await api(`/api/deals/${encodeURIComponent(target.dealId)}/delete`, {
        method: "POST",
        body: JSON.stringify({ expected_title: target.title, by: "Operator" }),
      });
      $("#deleteDealDialog").close("deleted");
      closeDealDrawer();
      state.deleteDealTarget = null;
      clientRoster = null;
      await loadData({ quiet: true });
      renderDeals();
      toast(`Deleted deal: ${target.title}`);
    } catch (error) {
      $("#deleteDealError").textContent = error.message;
      button.disabled = false;
    } finally {
      button.textContent = "Delete deal";
    }
  }

  function renderStageRequirements(requirements) {
    if (!requirements?.total) return "";
    const rows = requirements.items.map((item) => `
      <label class="deal-checklist-item">
        ${item.automatic ? `<span class="deal-checklist-auto" aria-hidden="true"><svg viewBox="0 0 24 24"><path d="m5 12 4 4L19 6"></path></svg></span>` : `<input type="checkbox" data-deal-check="${escapeHtml(item.id)}" ${item.complete ? "checked" : ""}>`}
        <span>${escapeHtml(item.label)}</span>
        ${item.automatic ? "" : `<small>${item.complete ? "Confirmed" : "Needed"}</small>`}
      </label>`).join("");
    if (requirements.ready) {
      return `<details class="deal-checklist deal-checklist-ready">
        <summary>
          <span class="deal-checklist-status" aria-hidden="true">
            <svg viewBox="0 0 24 24"><path d="m5 12 4 4L19 6"></path></svg>
          </span>
          <span class="deal-checklist-summary-copy">
            <strong>Ready for next stage</strong>
            <small>All ${requirements.total} requirements are complete</small>
          </span>
          <svg class="deal-checklist-chevron" viewBox="0 0 24 24" aria-hidden="true"><path d="m8 10 4 4 4-4"></path></svg>
        </summary>
        <div class="deal-checklist-items">${rows}</div>
      </details>`;
    }
    const remaining = requirements.total - requirements.complete;
    return `<section class="deal-checklist">
      <header>
        <span>
          <span class="eyebrow">Stage requirements</span>
          <strong>${remaining} ${remaining === 1 ? "item" : "items"} needed</strong>
        </span>
        <small>${requirements.complete} of ${requirements.total} complete</small>
      </header>
      <div class="deal-checklist-items">${rows}</div>
    </section>`;
  }

  function renderDealDrawer(detail) {
    state.activeDealDetail = detail;
    const deal = detail.deal;
    const health = deal.health || {};
    const client = detail.client;
    const clientEmail = (client?.channels.find((channel) => channel.channel_type === "email") || {}).value || "";
    const clientPhone = formatPhone((client?.channels.find((channel) => channel.channel_type === "phone") || {}).value) || "";
    const clientAreas = client?.person.preferred_areas || [];
    const clientTargetPrice = client?.person.target_price || "";
    const clientPropertyType = client?.person.property_type || "";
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
      ${renderStageRequirements(state.crmData?.deals.find((item) => item.deal_id === deal.deal_id)?.requirements)}
      ${client ? `<div class="client-section-heading">
        <h3>Client</h3>
        <button class="client-edit-toggle" type="button" id="clientEditButton" aria-label="Edit client information" title="Edit client information">
          <svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
            <path d="M21.174 6.812a1 1 0 0 0-3.986-3.987L3.842 16.174a2 2 0 0 0-.5.83l-1.321 4.352a.5.5 0 0 0 .623.622l4.353-1.32a2 2 0 0 0 .83-.497z"></path>
            <path d="m15 5 4 4"></path>
          </svg>
        </button>
      </div>
      <div class="client-information" id="clientInformation">
        <dl>
          <div><dt>Name</dt><dd>${escapeHtml(client.person.display_name || "Not set")}</dd></div>
          <div><dt>Email</dt><dd>${escapeHtml(clientEmail || "Not set")}</dd></div>
          <div><dt>Phone</dt><dd>${escapeHtml(clientPhone || "Not set")}</dd></div>
          <div><dt>Areas they like</dt><dd>${escapeHtml(clientAreas.join(", ") || "Not set")}</dd></div>
          <div><dt>Approx. target price</dt><dd>${escapeHtml(clientTargetPrice || "Not set")}</dd></div>
          <div><dt>Property type</dt><dd>${escapeHtml(clientPropertyType || "Not set")}</dd></div>
        </dl>
      </div>
      <div class="deal-edit-block client-edit-block" id="clientEditForm" hidden>
        <label class="drawer-field">Name <input id="clientNameInput" value="${escapeHtml(client.person.display_name)}"></label>
        <label class="drawer-field">Email <input id="clientEmailInput" type="email" value="${escapeHtml(clientEmail)}"></label>
        <label class="drawer-field">Phone <input id="clientPhoneInput" type="tel" value="${escapeHtml(clientPhone)}" placeholder="e.g. 514 555 1234"></label>
        <label class="drawer-field">Areas they like <input id="clientAreasInput" value="${escapeHtml(clientAreas.join(", "))}" placeholder="e.g. Rosemont, Villeray, Plateau"></label>
        <label class="drawer-field">Approx. target price <input id="clientTargetPriceInput" inputmode="decimal" value="${escapeHtml(clientTargetPrice)}" placeholder="e.g. 650,000"></label>
        <label class="drawer-field">Property type <select id="clientPropertyTypeInput">${PROPERTY_TYPES.map((propertyType) => `<option value="${escapeHtml(propertyType)}" ${propertyType === clientPropertyType ? "selected" : ""}>${escapeHtml(propertyType || "Not decided yet")}</option>`).join("")}</select></label>
        <div class="client-edit-actions"><button class="quiet-button" type="button" id="clientCancelButton">Cancel</button><button type="button" id="clientSaveButton">Save client</button></div>
        <p class="deal-drawer-hint" id="clientEditHint" role="status"></p>
      </div>
      ${client.visits.length ? `<h3>Visits</h3>${client.visits.slice(0, 5).map((visit) => `<p class="deal-list-line">${escapeHtml(visit.subject)} — ${escapeHtml(visit.outcome || visit.status)}</p>`).join("")}` : ""}
      ${client.documents.length ? `<h3>Documents</h3>${client.documents.slice(0, 6).map((doc) => `<p class="deal-list-line">${escapeHtml(doc.title)}</p>`).join("")}` : ""}
      ${client.cases.length ? `<h3>Email cases</h3>${client.cases.slice(0, 5).map((item) => `<p class="deal-list-line">${escapeHtml(item.title)}</p>`).join("")}` : ""}` : ""}
      <section class="deal-danger-zone">
        <div><strong>Delete deal</strong><p>Remove this deal from the CRM without deleting the client or their emails.</p></div>
        <button type="button" id="dealDeleteButton">Delete deal</button>
      </section>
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
    $("#dealDeleteButton").addEventListener("click", () => openDeleteDealDialog(detail));
    $$('[data-deal-check]').forEach((input) => input.addEventListener("change", async () => {
      try {
        await api(`/api/deals/${encodeURIComponent(deal.deal_id)}/checklist`, { method: "POST", body: JSON.stringify({ item_id: input.dataset.dealCheck, complete: input.checked, by: "Operator" }) });
        await refreshCRM(); await openDealDrawer(deal.deal_id);
      } catch (error) { input.checked = !input.checked; toast(error.message); }
    }));
    $("#clientEditButton")?.addEventListener("click", () => {
      $("#clientInformation").hidden = true;
      $("#clientEditForm").hidden = false;
      $("#clientEditButton").hidden = true;
      $("#clientNameInput").focus();
    });
    $("#clientCancelButton")?.addEventListener("click", () => {
      $("#clientInformation").hidden = false;
      $("#clientEditForm").hidden = true;
      $("#clientEditButton").hidden = false;
      $("#clientEditButton").focus();
    });
    $("#clientSaveButton")?.addEventListener("click", async () => {
      const hint = $("#clientEditHint");
      const saveButton = $("#clientSaveButton");
      hint.textContent = "";
      saveButton.disabled = true;
      try {
        const result = await api(`/api/clients/${encodeURIComponent(deal.person_id)}/update`, {
          method: "POST",
          body: JSON.stringify({
            display_name: $("#clientNameInput").value,
            email: $("#clientEmailInput").value,
            phone: $("#clientPhoneInput").value,
            preferred_areas: $("#clientAreasInput").value,
            target_price: $("#clientTargetPriceInput").value,
            property_type: $("#clientPropertyTypeInput").value,
            by: "Operator",
          }),
        });
        clientRoster = null; // names or emails may have changed; picker refetches
        await loadData({ quiet: true });
        renderDeals();
        await openDealDrawer(deal.deal_id);
        toast(result.unchanged ? "Client information unchanged" : "Client information saved");
      } catch (error) {
        hint.style.color = "";
        hint.textContent = error.message;
        saveButton.disabled = false;
      }
    });
  }

  let clientRoster = null;
  let activeClientOption = -1;
  let dealComposerStep = "client";

  function updateComposerPropertyRemoveButtons() {
    const buttons = $$("#composerProperties .composer-property-remove");
    buttons.forEach((button) => {
      button.disabled = buttons.length === 1;
      button.setAttribute("aria-hidden", String(button.disabled));
    });
  }

  function addComposerProperty() {
    const row = document.createElement("div");
    row.className = "composer-property-row";
    row.innerHTML = `<label>Address or listing link <input class="composer-property-reference" type="text" placeholder="Address or https://listing…"></label>
      <label>Showing date & time <input class="composer-property-showing-at" type="datetime-local"></label>
      <button class="composer-property-remove" type="button" aria-label="Remove interested property">
        <svg viewBox="0 0 20 20" aria-hidden="true"><path d="M5 10h10"/></svg>
      </button>`;
    $("#composerProperties").append(row);
    updateComposerPropertyRemoveButtons();
    return row;
  }

  function resetComposerProperties() {
    $("#composerProperties").replaceChildren();
    addComposerProperty();
  }

  function composerInterestedProperties() {
    return $$("#composerProperties .composer-property-row").map((row) => {
      const reference = row.querySelector(".composer-property-reference").value.trim();
      const localShowingAt = row.querySelector(".composer-property-showing-at").value;
      return {
        reference,
        showing_at: localShowingAt ? new Date(localShowingAt).toISOString() : "",
      };
    }).filter((property) => property.reference || property.showing_at);
  }

  function setDealComposerStep(step) {
    dealComposerStep = step === "opportunity" ? "opportunity" : "client";
    $$('[data-composer-step]').forEach((panel) => {
      panel.hidden = panel.dataset.composerStep !== dealComposerStep;
    });
    $$('[data-composer-step-marker]').forEach((marker) => {
      const active = marker.dataset.composerStepMarker === dealComposerStep;
      marker.classList.toggle("is-active", active);
      marker.classList.toggle(
        "is-complete",
        dealComposerStep === "opportunity" && marker.dataset.composerStepMarker === "client",
      );
    });
    $("#composerStepTitle").textContent = dealComposerStep === "client"
      ? "Client brief"
      : "Property & deal";
    $("#composerBack").hidden = dealComposerStep === "client";
    $("#composerNext").hidden = dealComposerStep !== "client";
    $("#composerSubmit").hidden = dealComposerStep !== "opportunity";
    $("#composerError").textContent = "";
  }

  function advanceDealComposer() {
    const error = $("#composerError");
    const isNewClient = $('[data-composer-client-mode="new"]').getAttribute("aria-pressed") === "true";
    if (isNewClient) {
      if (!$("#composerClientName").reportValidity() || !$("#composerClientEmail").reportValidity()) return;
    } else {
      const selectedId = $("#composerClient").dataset.personId;
      const selected = clientRoster?.find((client) => client.person_id === selectedId);
      if (!selected) {
        error.textContent = "Choose an existing client from the suggestions, or switch to New client.";
        $("#composerClient").focus();
        return;
      }
    }
    setDealComposerStep("opportunity");
    $("#composerTitle").focus();
  }

  function populateComposerClientRequirements(client = null) {
    $("#composerClientPhone").value = client?.phone || "";
    $("#composerClientAreas").value = Array.isArray(client?.preferred_areas) ? client.preferred_areas.join(", ") : (client?.preferred_areas || "");
    $("#composerClientTargetPrice").value = client?.target_price || "";
    $("#composerClientPropertyType").value = client?.property_type || "";
  }

  function matchingComposerClients(query = "") {
    const needle = query.trim().toLowerCase();
    const roster = (clientRoster || []).filter((client) => client.email);
    if (!needle) return roster.slice(0, 8);
    return roster
      .filter((client) => `${client.display_name || ""} ${client.email || ""}`.toLowerCase().includes(needle))
      .sort((left, right) => {
        const leftName = String(left.display_name || "").toLowerCase();
        const rightName = String(right.display_name || "").toLowerCase();
        const leftStarts = leftName.startsWith(needle) || String(left.email || "").toLowerCase().startsWith(needle);
        const rightStarts = rightName.startsWith(needle) || String(right.email || "").toLowerCase().startsWith(needle);
        return Number(rightStarts) - Number(leftStarts) || leftName.localeCompare(rightName);
      })
      .slice(0, 8);
  }

  function setActiveClientOption(index) {
    const options = $$("#clientOptions [role='option']");
    if (!options.length) {
      activeClientOption = -1;
      $("#composerClient").removeAttribute("aria-activedescendant");
      return;
    }
    activeClientOption = Math.max(0, Math.min(index, options.length - 1));
    options.forEach((option, optionIndex) => option.classList.toggle("is-active", optionIndex === activeClientOption));
    const active = options[activeClientOption];
    $("#composerClient").setAttribute("aria-activedescendant", active.id);
    active.scrollIntoView({ block: "nearest" });
  }

  function closeClientOptions() {
    $("#clientOptions").hidden = true;
    $("#composerClient").setAttribute("aria-expanded", "false");
    $("#composerClientToggle").setAttribute("aria-expanded", "false");
    $("#composerClientToggle").setAttribute("aria-label", "Show clients");
    $("#composerClient").removeAttribute("aria-activedescendant");
    activeClientOption = -1;
  }

  function selectComposerClient(client) {
    const input = $("#composerClient");
    input.value = client.email || "";
    input.dataset.personId = client.person_id || "";
    populateComposerClientRequirements(client);
    closeClientOptions();
    input.focus();
  }

  function renderClientOptions(query = "") {
    const menu = $("#clientOptions");
    if (!clientRoster) {
      menu.innerHTML = `<div class="client-options-empty">Loading clients…</div>`;
      return;
    }
    const matches = matchingComposerClients(query);
    if (!matches.length) {
      menu.innerHTML = `<div class="client-options-empty">No matching client. Try another name or use New client.</div>`;
      activeClientOption = -1;
      return;
    }
    const selectedEmail = $("#composerClient").value.trim().toLowerCase();
    menu.innerHTML = `${matches.map((client, index) => {
      const selected = String(client.email || "").toLowerCase() === selectedEmail;
      const initial = String(client.display_name || client.email || "?").trim().slice(0, 1).toUpperCase();
      return `<button class="client-combobox-option" type="button" role="option" id="client-option-${index}" data-client-person-id="${escapeHtml(client.person_id)}" aria-selected="${selected}">
        <span class="client-option-avatar" aria-hidden="true">${escapeHtml(initial)}</span>
        <span class="client-option-copy"><strong>${escapeHtml(client.display_name || client.email)}</strong><small>${escapeHtml(client.email)}</small></span>
        <svg class="client-option-check" viewBox="0 0 20 20" aria-hidden="true"><path d="m5 10 3 3 7-7"/></svg>
      </button>`;
    }).join("")}<div class="client-options-foot">${matches.length} client${matches.length === 1 ? "" : "s"} shown</div>`;
    $$("#clientOptions [data-client-person-id]").forEach((option) => option.addEventListener("click", () => {
      const client = clientRoster.find((item) => item.person_id === option.dataset.clientPersonId);
      if (client) selectComposerClient(client);
    }));
    activeClientOption = -1;
  }

  function openClientOptions() {
    if ($("#composerClient").disabled) return;
    renderClientOptions($("#composerClient").value);
    $("#clientOptions").hidden = false;
    $("#composerClient").setAttribute("aria-expanded", "true");
    $("#composerClientToggle").setAttribute("aria-expanded", "true");
    $("#composerClientToggle").setAttribute("aria-label", "Hide clients");
  }

  function setDealComposerClientMode(mode) {
    const isNew = mode === "new";
    $$('[data-composer-client-mode]').forEach((button) => {
      const active = button.dataset.composerClientMode === mode;
      button.classList.toggle("is-active", active);
      button.setAttribute("aria-pressed", String(active));
    });
    $("#composerExistingClientField").hidden = isNew;
    $("#composerNewClientFields").hidden = !isNew;
    $("#composerClient").disabled = isNew;
    $("#composerClient").required = !isNew;
    $("#composerClientName").disabled = !isNew;
    $("#composerClientName").required = isNew;
    $("#composerClientEmail").disabled = !isNew;
    $("#composerClientEmail").required = isNew;
    closeClientOptions();
    if (isNew) {
      $("#composerClient").value = "";
      $("#composerClient").dataset.personId = "";
      populateComposerClientRequirements();
    } else {
      const selected = clientRoster?.find((client) => client.person_id === $("#composerClient").dataset.personId);
      populateComposerClientRequirements(selected || null);
    }
    if (!$("#dealComposer").hidden) (isNew ? $("#composerClientName") : $("#composerClient")).focus();
  }

  async function openDealComposer() {
    const composer = $("#dealComposer");
    composer.hidden = false;
    setDealComposerStep("client");
    setDealComposerClientMode("existing");
    const error = $("#composerError");
    error.textContent = "";
    try {
      // The roster and stage list load on first open, not on page load — 335
      // clients have no business in the boot path of the mail board.
      if (!clientRoster) {
        clientRoster = (await api("/api/clients")).clients;
        if (document.activeElement === $("#composerClient")) openClientOptions();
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
    } catch (failure) {
      // A failed open must say so — a silently empty form is a trap.
      clientRoster = null;
      error.textContent = `${failure.message} — close and try again.`;
    }
  }

  async function submitDealComposer(event) {
    event.preventDefault();
    if (dealComposerStep !== "opportunity") {
      advanceDealComposer();
      return;
    }
    const error = $("#composerError");
    error.textContent = "";
    const submit = $("#composerSubmit");
    submit.disabled = true;
    try {
      const isNewClient = $('[data-composer-client-mode="new"]').getAttribute("aria-pressed") === "true";
      const client = $("#composerClient").value.trim();
      const known = isNewClient ? null : clientRoster?.find((item) =>
        item.person_id === $("#composerClient").dataset.personId ||
        (item.email || "").toLowerCase() === client.toLowerCase());
      if (!isNewClient && !known) {
        throw new Error("Choose an existing client from the suggestions, or switch to New client.");
      }
      const result = await api("/api/deals/create", {
        method: "POST",
        body: JSON.stringify({
          title: $("#composerTitle").value,
          stage_id: $("#composerStage").value,
          person_id: known ? known.person_id : "",
          client_email: isNewClient ? $("#composerClientEmail").value.trim() : "",
          client_name: isNewClient ? $("#composerClientName").value.trim() : "",
          client_phone: $("#composerClientPhone").value.trim(),
          preferred_areas: $("#composerClientAreas").value.trim(),
          target_price: $("#composerClientTargetPrice").value.trim(),
          property_type: $("#composerClientPropertyType").value,
          value: $("#composerValue").value.trim(),
          next_action: $("#composerAction").value,
          interested_properties: composerInterestedProperties(),
        }),
      });
      clientRoster = null; // a new client may exist now; refetch next open
      $("#dealComposer").hidden = true;
      $("#dealComposer").reset();
      resetComposerProperties();
      $("#composerClient").dataset.personId = "";
      closeClientOptions();
      setDealComposerClientMode("existing");
      setDealComposerStep("client");
      await loadData({ quiet: true });
      renderDeals();
      const showingCount = (result.showing_ids || []).length;
      toast(showingCount ? `Deal opened and ${showingCount} showing${showingCount === 1 ? "" : "s"} scheduled` : "Deal opened");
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

  function dispatchHtml(card) {
    const dispatch = state.detail?.dispatch;
    if (!dispatch || !["contractor", "safety"].includes(dispatch.case.request_type) && card.assignment.squad_id !== "maintenance" && !card.dispatch_signal) return "";
    const options = (values) => values.map(([value, label]) => `<option value="${escapeHtml(value)}">${escapeHtml(label)}</option>`).join("");
    const actionLabels = { ask: "Demander une précision", remote_guidance: "Conseil à réviser", dispatch: "Faire intervenir un professionnel", escalate: "Escalader", wait: "Attendre" };
    const outcomeLabels = { resolved: "Résolu", unresolved: "Non résolu", duplicate: "Doublon", not_confirmed: "Non confirmé" };
    const history = dispatch.history.map((entry) => `<li><strong>${escapeHtml(entry.type === "decision" ? `Décision · ${actionLabels[entry.data.action] || entry.data.action}` : `Résultat · ${outcomeLabels[entry.data.outcome] || entry.data.outcome}`)}</strong><small>${escapeHtml(entry.data.reason || entry.data.finding)} · ${escapeHtml(entry.data.source || entry.data.evidence)} · ${escapeHtml(entry.data.actor)} · ${formatDate(entry.created_at, true)}</small></li>`).join("");
    return `<section class="analysis-card dispatch-card"><div class="analysis-head"><h3>Dispatch · entretien</h3><span>Révision humaine</span></div>
      <p><strong>Suggestion à vérifier :</strong> ${escapeHtml(dispatch.recommendation.reason)}</p>
      ${dispatch.recommendation.options.length ? `<ul class="dispatch-options">${dispatch.recommendation.options.map((option) => `<li>${escapeHtml(option)}</li>`).join("")}</ul>` : ""}
      <p class="dispatch-note">${dispatch.limitations.map(escapeHtml).join(" ")}</p>
      <p><strong>Sources :</strong> ${dispatch.sources.length ? dispatch.sources.map((source) => safeUrl(source.web_link) ? `<a href="${escapeHtml(source.web_link)}" target="_blank" rel="noreferrer">${escapeHtml(source.subject || source.message_id)}</a>` : escapeHtml(source.subject || source.message_id)).join(" · ") : "Aucun message lié"}</p>
      ${dispatch.related_episodes.length ? `<details><summary>Décisions antérieures · même immeuble et système (${dispatch.related_episodes.length})</summary><ul class="participant-list">${dispatch.related_episodes.map((item) => `<li><strong>${escapeHtml(item.case_key)}</strong><small>${escapeHtml(item.decision.reason)} · ${formatDate(item.created_at, true)}</small>${item.latest_outcome ? `<small>Résultat associé : ${escapeHtml(outcomeLabels[item.latest_outcome.data.outcome] || item.latest_outcome.data.outcome)} · ${escapeHtml(item.latest_outcome.data.finding)}</small>` : ""}</li>`).join("")}</ul><p class="dispatch-note">Rapprochement fondé sur les identifiants saisis par les responsables; la relation avec le cas actuel reste à confirmer.</p></details>` : ""}
      <details><summary>Pièces jointes observées (${dispatch.attachments.length})</summary><ul class="participant-list">${dispatch.attachments.map((item) => `<li>${escapeHtml(item.file_name || "Pièce jointe")}<small>${escapeHtml(item.verified_content_type || item.reported_content_type || "Type non vérifié")} · ${escapeHtml(item.reconciliation_status)}</small></li>`).join("") || "<li>Aucune pièce jointe enregistrée dans cette vue.</li>"}</ul><p class="dispatch-note">Métadonnées seulement. Consultez le message original ou Documents pour examiner les fichiers; une absence ici ne prouve pas qu’aucune pièce jointe n’existe.</p></details>
      <details><summary>Consulter l’historique d’un immeuble</summary><form id="dispatchContext" class="dispatch-form">
        <label>Identifiant ManagerSyndicat de l’immeuble<input name="building_id" required value="${escapeHtml(dispatch.default_building_id)}" placeholder="UUID de l’immeuble"></label>
        <label>Identifiant de l’équipement (facultatif)<input name="asset_id" placeholder="UUID de l’équipement"></label>
        <button class="primary-button" type="submit">Consulter l’historique</button>
        <p class="dispatch-note">Choisissez un immeuble confirmé. Les dossiers affichés ne sont pas automatiquement liés à cette demande.</p>
        <div id="dispatchContextResults" aria-live="polite"></div>
      </form></details>
      <details><summary>Consigner une décision</summary><form id="dispatchDecision" class="dispatch-form">
        <label>Action<select name="action" required><option value="">Sélectionner…</option>${options([["ask","Demander une précision"],["remote_guidance","Conseil à réviser"],["dispatch","Faire intervenir un professionnel"],["escalate","Escalader"],["wait","Attendre"]])}</select></label>
        <label>Système<select name="system" required>${options([["unknown","À confirmer"],["water","Eau"],["hvac","Chauffage / climatisation"],["other","Autre"]])}</select></label>
        <label>Urgence évaluée<select name="urgency" required>${options([["unknown","À confirmer"],["routine","Courante"],["soon","Bientôt"],["urgent","Urgente"]])}</select></label>
        <label>Situation observée<textarea name="observed_condition" placeholder="Faits connus; laisser vide si inconnu"></textarea></label>
        <label>Immeuble (à confirmer)<input name="building"></label><label>Identifiant d’immeuble confirmé (facultatif)<input name="building_id" placeholder="UUID ManagerSyndicat"></label><label>Unité<input name="unit"></label>
        <label>Accès et contraintes (facultatif)<input name="access"></label><label>Métier envisagé (facultatif)<input name="trade"></label><label>Responsabilité à confirmer (facultatif)<input name="responsibility"></label>
        <label>Motif de la décision<textarea name="reason" required></textarea></label><label>Référence de la preuve<input name="source" required placeholder="Message, photo ou rapport"></label>
        <label>Responsable de la décision<input name="actor" required></label><button class="primary-button" type="submit">Consigner la décision</button>
      </form></details>
      <details><summary>Consigner un résultat</summary>${dispatch.history.some((entry) => entry.type === "decision") ? `<form id="dispatchOutcome" class="dispatch-form">
        <label>Décision associée<select name="decision_id" required>${dispatch.history.filter((entry) => entry.type === "decision").map((entry) => `<option value="${entry.id}">${escapeHtml(actionLabels[entry.data.action] || entry.data.action)} · ${escapeHtml(entry.data.reason)} · ${formatDate(entry.created_at, true)}</option>`).join("")}</select></label>
        <label>Résultat<select name="outcome" required><option value="">Sélectionner…</option>${options([["resolved","Résolu"],["unresolved","Non résolu"],["duplicate","Doublon"],["not_confirmed","Non confirmé"]])}</select></label>
        <label>Constat<textarea name="finding" required></textarea></label><label>Preuve du résultat<input name="evidence" required placeholder="Rapport, photo ou confirmation"></label>
        <label>Entrepreneur (facultatif)<input name="contractor"></label><label>Coût (facultatif)<input name="cost"></label><label>Suivi nécessaire (facultatif)<input name="follow_up"></label><label>Responsable<input name="actor" required></label><button class="primary-button" type="submit">Consigner le résultat</button>
      </form>` : `<p class="dispatch-note">Consignez d’abord une décision pour y associer le résultat.</p>`}</details><p class="dispatch-note">Ces enregistrements ne contactent personne et ne créent aucun mandat.</p>
      <ul class="participant-list">${history || "<li>Aucune décision ou résultat enregistré.</li>"}</ul></section>`;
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
      ${dispatchHtml(card)}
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
    const contextForm = $("#dispatchContext");
    const loadDispatchContext = async (offset) => {
      const card = currentCard();
      if (!card) return;
      const results = $("#dispatchContextResults");
      results.textContent = "Chargement…";
      try {
        const data = await api(`/api/tasks/${encodeURIComponent(card.id)}/dispatch-context`, { method: "POST", body: JSON.stringify({ building_id: new FormData(contextForm).get("building_id"), asset_id: new FormData(contextForm).get("asset_id"), offset }) });
        const groups = [["requests", "Demandes"], ["work_orders", "Travaux"], ["equipment", "Équipements"]];
        results.innerHTML = `<p class="dispatch-note">Source : ${escapeHtml(data.source_label)}</p>` + groups.map(([key, label]) => `<div><strong>${escapeHtml(label)}</strong><ul class="participant-list">${data.pages[key].items.map((item) => `<li>${escapeHtml(item.subject || item.title || item.name || item.id)}<small>${escapeHtml(item.status || "")} · ${escapeHtml(item.id)}</small></li>`).join("") || "<li>Aucun résultat sur cette page.</li>"}</ul>${data.pages[key].has_more ? "<small>D’autres résultats existent.</small>" : ""}</div>`).join("") + (data.asset_history ? `<div><strong>Historique : ${escapeHtml(data.asset_history.asset.name)}</strong><ul class="participant-list">${data.asset_history.history.items.map((item) => `<li>${escapeHtml(item.description || item.maintenance_type || item.id)}<small>${escapeHtml(item.maintenance_date || "")} · ${escapeHtml(item.findings || "")}</small></li>`).join("") || "<li>Aucun entretien sur cette page.</li>"}</ul>${data.asset_history.history.hasMore ? "<small>D’autres entretiens existent.</small>" : ""}</div>` : "") + `<p class="dispatch-note">${data.limitations.map(escapeHtml).join(" ")}</p><div class="dispatch-page-controls">${offset > 0 ? `<button type="button" data-context-offset="${Math.max(0, offset - 25)}">Page précédente</button>` : ""}${Object.values(data.pages).some((page) => page.has_more) || data.asset_history?.history?.hasMore ? `<button type="button" data-context-offset="${offset + 25}">Page suivante</button>` : ""}</div>`;
        results.querySelectorAll("[data-context-offset]").forEach((button) => button.addEventListener("click", () => loadDispatchContext(Number(button.dataset.contextOffset))));
      } catch (error) { results.textContent = error.message; }
     };
    if (contextForm) contextForm.addEventListener("submit", (event) => { event.preventDefault(); void loadDispatchContext(0); });
    [["#dispatchDecision", "decision"], ["#dispatchOutcome", "outcome"]].forEach(([selector, eventType]) => {
      const dispatchForm = $(selector);
      if (dispatchForm) dispatchForm.addEventListener("submit", async (event) => {
        event.preventDefault();
        const card = currentCard();
        if (!card) return;
        const payload = Object.fromEntries(new FormData(dispatchForm).entries());
        try {
          await api(`/api/tasks/${encodeURIComponent(card.id)}/dispatch`, { method: "POST", body: JSON.stringify({ ...payload, event_type: eventType }) });
          toast(eventType === "decision" ? "Décision enregistrée" : "Résultat enregistré");
          await loadDetail(card.id);
        } catch (error) { toast(error.message); }
      });
    });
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
  $$('[data-crm-tab]').forEach((button) => button.addEventListener("click", () => {
    state.crmTab = button.dataset.crmTab;
    if (state.crmTab !== "pipeline") $("#dealComposer").hidden = true;
    renderCRM();
  }));
  $("#newDealButton").addEventListener("click", openDealComposer);
  $("#closeDealDrawer").addEventListener("click", closeDealDrawer);
  $("#confirmDeleteDeal").addEventListener("click", confirmDeleteDeal);
  $("#deleteDealDialog").addEventListener("close", () => { state.deleteDealTarget = null; $("#deleteDealError").textContent = ""; });
  $$('[data-composer-client-mode]').forEach((button) => button.addEventListener("click", () => setDealComposerClientMode(button.dataset.composerClientMode)));
  $("#composerClient").addEventListener("focus", openClientOptions);
  $("#composerClient").addEventListener("click", openClientOptions);
  $("#composerClient").addEventListener("input", (event) => {
    event.currentTarget.dataset.personId = "";
    const exact = clientRoster?.find((client) => String(client.email || "").toLowerCase() === event.currentTarget.value.trim().toLowerCase());
    populateComposerClientRequirements(exact || null);
    if (exact) event.currentTarget.dataset.personId = exact.person_id;
    openClientOptions();
  });
  $("#composerClient").addEventListener("keydown", (event) => {
    const menu = $("#clientOptions");
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (menu.hidden) openClientOptions();
      const options = $$("#clientOptions [role='option']");
      if (options.length) setActiveClientOption(event.key === "ArrowDown" ? activeClientOption + 1 : (activeClientOption < 0 ? options.length - 1 : activeClientOption - 1));
    } else if (event.key === "Enter" && !menu.hidden && activeClientOption >= 0) {
      event.preventDefault();
      const option = $$("#clientOptions [role='option']")[activeClientOption];
      const client = option && clientRoster?.find((item) => item.person_id === option.dataset.clientPersonId);
      if (client) selectComposerClient(client);
    } else if (event.key === "Escape" && !menu.hidden) {
      event.preventDefault();
      event.stopPropagation();
      closeClientOptions();
    }
  });
  $("#composerClientToggle").addEventListener("click", () => {
    if ($("#clientOptions").hidden) {
      $("#composerClient").focus();
      openClientOptions();
    } else {
      // Keep focus on the arrow. Refocusing the search input here fires its
      // focus handler and immediately reopens the menu we just closed.
      closeClientOptions();
    }
  });
  $("#composerCancel").addEventListener("click", () => {
    $("#dealComposer").hidden = true;
    $("#dealComposer").reset();
    resetComposerProperties();
    $("#composerClient").dataset.personId = "";
    closeClientOptions();
    setDealComposerClientMode("existing");
    setDealComposerStep("client");
  });
  $("#composerNext").addEventListener("click", advanceDealComposer);
  $("#composerBack").addEventListener("click", () => {
    setDealComposerStep("client");
    const isNewClient = $('[data-composer-client-mode="new"]').getAttribute("aria-pressed") === "true";
    (isNewClient ? $("#composerClientName") : $("#composerClient")).focus();
  });
  $("#composerAddProperty").addEventListener("click", () => {
    addComposerProperty().querySelector(".composer-property-reference").focus();
  });
  $("#composerProperties").addEventListener("click", (event) => {
    const button = event.target instanceof Element ? event.target.closest(".composer-property-remove") : null;
    if (!button || button.disabled) return;
    button.closest(".composer-property-row").remove();
    updateComposerPropertyRemoveButtons();
  });
  $("#composerProperties").addEventListener("focusout", (event) => {
    const input = event.target instanceof Element ? event.target.closest(".composer-property-reference") : null;
    if (input && !$("#composerTitle").value.trim() && input.value.trim()) {
      $("#composerTitle").value = input.value.trim();
    }
  });
  resetComposerProperties();
  $("#dealComposer").addEventListener("submit", submitDealComposer);
  $$(".rail-item[data-view]").forEach((button) => button.addEventListener("click", () => { switchDesktopView("board"); clearFilters(); if (button.dataset.view === "invoices") state.signals.add("invoice"); if (button.dataset.view === "review") state.signals.add("review"); if (button.dataset.view === "autopilots") state.signals.add("alerts"); renderBoard(); }));
  $$("[data-document-scope]").forEach((button) => button.addEventListener("click", () => { state.documentScope = button.dataset.documentScope; $$("[data-document-scope]").forEach((value) => value.classList.toggle("is-active", value === button)); renderDocuments(); }));
  $$("[data-funding-scope]").forEach((button) => button.addEventListener("click", () => { state.fundingScope = button.dataset.fundingScope; $$("[data-funding-scope]").forEach((value) => value.classList.toggle("is-active", value === button)); renderFunding(); }));
  $("#fundingSearch").addEventListener("input", (event) => { state.fundingSearch = event.target.value; renderFunding(); });
  $("#fundingCategory").addEventListener("change", (event) => { state.fundingCategory = event.target.value; renderFunding(); });
  $("#fundingJurisdiction").addEventListener("change", (event) => { state.fundingJurisdiction = event.target.value; renderFunding(); });
  $("#fundingScanButton").addEventListener("click", runFundingScan);
  $$("[data-obligation-scope]").forEach((button) => button.addEventListener("click", () => { state.obligationsScope = button.dataset.obligationScope; $$("[data-obligation-scope]").forEach((value) => value.classList.toggle("is-active", value === button)); renderObligations(); }));
  $("#obligationsSearch").addEventListener("input", (event) => { state.obligationsSearch = event.target.value; renderObligations(); });
  $("#obligationsKind").addEventListener("change", (event) => { state.obligationsKind = event.target.value; renderObligations(); });
  $("#obligationsProperty").addEventListener("change", (event) => { state.obligationsProperty = event.target.value; renderObligations(); });
  $("#obligationsNewButton").addEventListener("click", () => { state.obligationsFormOpen = true; renderObligations(); });
  $("#obligationsSyncButton").addEventListener("click", async () => { try { await api("/api/obligations/sync", { method: "POST", body: JSON.stringify({}) }); state.obligationsData = await api("/api/obligations"); renderObligations(); } catch (error) { alert(error.message || "Sync failed"); } });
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
  $("#voiceAssistantLauncher").addEventListener("click", () => $("#voiceAssistantPanel").hidden ? openVoiceAssistant() : closeVoiceAssistant());
  $("#voiceAssistantClose").addEventListener("click", closeVoiceAssistant);
  $("#voiceListenButton").addEventListener("pointerdown", () => { voiceState.listenArmedAt = Date.now(); });
  $("#voiceListenButton").addEventListener("click", startVoiceListening);
  $("#voiceHelpButton").addEventListener("click", voiceHelp);
  $("#voiceInputForm").addEventListener("submit", (event) => {
    event.preventDefault();
    const input = $("#voiceTextInput");
    const text = input.value.trim();
    if (!text) return;
    input.value = "";
    refineAndInterpretVoice(text, "typed");
  });
  window.addEventListener("online", () => { updateConnectionState(); loadData({ quiet: true }); });
  window.addEventListener("offline", updateConnectionState);
  document.addEventListener("keydown", (event) => { if (event.key === "Escape") { if ($("#deleteDealDialog").open) return; if (!$("#voiceAssistantPanel").hidden) closeVoiceAssistant(); else if (!$("#documentReviewOverlay").hidden) closeDocumentReview(); else if ($("#dealDrawer").classList.contains("is-open")) closeDealDrawer(); else if ($("#editDrawer").classList.contains("is-open")) closeEditor(); else closeDrawer(); } });
  document.addEventListener("click", (event) => {
    if (!$("#filterPopover").hidden && !$("#filterPopover").contains(event.target) && !(event.target instanceof Element && event.target.closest("#filterButton"))) { $("#filterPopover").hidden = true; $("#filterButton").setAttribute("aria-expanded", "false"); }
    if (!$("#clientOptions").hidden && !(event.target instanceof Element && event.target.closest("#composerClientCombobox"))) closeClientOptions();
  });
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
  if ("serviceWorker" in navigator) {
    navigator.serviceWorker.register("/service-worker.js", { updateViaCache: "none" })
      .then((registration) => registration.update())
      .catch(() => {});
  }
  setInterval(() => { if (document.visibilityState === "visible" && !$("#editDrawer").classList.contains("is-open") && $("#documentReviewOverlay").hidden) loadData({ quiet: true, auto: true }); }, 60000);
})();

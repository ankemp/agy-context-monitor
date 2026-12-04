// Frontend client logic for Antigravity Context Monitor side panel.
//
// Communicates with the sidecar backend via /api/session or /api/global,
// and dispatches action prompts to the active Antigravity conversation.

const sidecar = window.sidecar;
const $ = (id) => document.getElementById(id);

const SSE_CHANNEL_NAME = 'context-monitor-sse-v1';
const SSE_LEADER_LOCK_NAME = 'context-monitor-sse-leader-v1';
const API_FETCH_TIMEOUT_MS = 10000;

let isInitialized = false;
let pageLoaded = (typeof document === 'undefined' || document.readyState === 'complete');
let eventSource = null;
let streamKey = null;
let sseChannel = null;
let leaderLockRelease = null;
let leaderLockAbort = null;
let leaderElectionActive = false;
let isRefreshing = false;
let pendingRefresh = false;
let activeQuota = null;
let activeQuotaFamily = 'gemini';
let userSelectedQuotaFamily = false;
let lastCid = undefined;
let isGlobalMode = false;
let inspectedCid = null;
let activeFleet = null;
let activeSessionImpact = null;

function syncScheme() {
  if (
    typeof document === 'undefined' ||
    !document.documentElement ||
    typeof document.createElement !== 'function'
  ) {
    return;
  }
  const getComputedStyleFn =
    (typeof window !== 'undefined' && typeof window.getComputedStyle === 'function' && window.getComputedStyle.bind(window)) ||
    (typeof getComputedStyle === 'function' ? getComputedStyle : null);
  if (!getComputedStyleFn) return;

  const probe = document.createElement('span');
  if (probe.style) {
    probe.style.cssText = 'position:absolute;visibility:hidden;color:var(--background, #f7f7f8)';
  }
  if (typeof document.documentElement.appendChild === 'function') {
    document.documentElement.appendChild(probe);
  }
  const computed = getComputedStyleFn(probe);
  if (typeof probe.remove === 'function') {
    probe.remove();
  } else if (typeof document.documentElement.removeChild === 'function') {
    document.documentElement.removeChild(probe);
  }

  const c = computed && typeof computed.color === 'string' ? computed.color.trim() : '';
  if (!c) return;
  const body = c.startsWith('color(') ? c.replace(/^color\(\s*[a-z0-9-]+\s+/i, '') : c;
  const nums = (body.match(/[-+]?(?:\d*\.\d+|\d+)/g) || []).map(Number);
  if (nums.length < 3 || nums.slice(0, 3).some(Number.isNaN)) return;

  // "rgb(r, g, b)" is 0–255; "color(srgb r g b)" is 0–1.
  const scale = c.startsWith('color(') ? 1 : 255;
  const [r, g, b] = nums.slice(0, 3).map((v) => v / scale);
  const lum = 0.2126 * r + 0.7152 * g + 0.0722 * b;
  const theme = lum < 0.5 ? 'dark' : 'light';

  if (document.documentElement.dataset) {
    if (document.documentElement.dataset.theme !== theme) {
      document.documentElement.dataset.theme = theme;
    }
  } else if (typeof document.documentElement.setAttribute === 'function') {
    document.documentElement.setAttribute('data-theme', theme);
  }
}

if (typeof window !== 'undefined') {
  window.syncScheme = syncScheme;
}

function hideLoadingSkeleton() {
  const skel = $('loading-skeleton');
  if (!skel) return;
  skel.hidden = true;
  if (typeof skel.setAttribute === 'function') {
    skel.setAttribute('aria-busy', 'false');
  }
}

function setLiveStatusState(state) {
  const liveEl = $('live-status');
  if (!liveEl) return;
  if (liveEl.classList && typeof liveEl.classList.toggle === 'function') {
    liveEl.classList.toggle('stale', state === 'stale');
    liveEl.classList.toggle('error', state === 'error');
  } else if (
    liveEl.classList &&
    typeof liveEl.classList.add === 'function' &&
    typeof liveEl.classList.remove === 'function'
  ) {
    liveEl.classList.remove('stale');
    liveEl.classList.remove('error');
    if (state === 'stale') liveEl.classList.add('stale');
    if (state === 'error') liveEl.classList.add('error');
  } else {
    const suffix = state === 'stale' ? ' stale' : (state === 'error' ? ' error' : '');
    liveEl.className = `live${suffix}`;
  }
}

function formatTokens(n) {
  const num = Number(n) || 0;
  if (num >= 1000000) return (num / 1000000).toFixed(2) + 'M';
  if (num >= 1000) return (num / 1000).toFixed(1) + 'k';
  return String(Math.round(num));
}

function formatCost(n) {
  const num = Number(n) || 0;
  return `$${num.toFixed(2)}`;
}

function shortenModelName(name) {
  if (!name) return 'Gemini';
  let clean = String(name).trim();
  const lower = clean.toLowerCase();
  if (lower.startsWith('gemini ')) {
    clean = clean.substring(7).trim();
  } else if (lower.startsWith('gemini-')) {
    clean = clean.substring(7).trim();
  } else if (lower.startsWith('claude ')) {
    clean = clean.substring(7).trim();
  } else if (lower.startsWith('claude-')) {
    clean = clean.substring(7).trim();
  }
  clean = clean.replace(/\(Medium\)/i, '(Med)');
  if (clean.length > 20) {
    clean = clean.slice(0, 19) + '…';
  }
  return clean;
}

function updateCostHeaderBadge(localCost, fleet, isGlobal = isGlobalMode) {
  const badge = $('cost-badge');
  if (!badge) return;
  if (typeof fleet === 'boolean') {
    isGlobal = fleet;
    fleet = arguments[2] || null;
  }
  if (!isGlobal && fleet?.is_swarm) {
    badge.textContent = `${formatCost(localCost)} · ${formatCost(fleet.total_cost)} fleet`;
    badge.title = 'Session Cost · Fleet Cost';
  } else {
    badge.textContent = formatCost(localCost);
    badge.title = isGlobal ? 'Total Fleet Cost' : 'Estimated Value';
  }
}

function updateQuotaHeaderBadge(localPct, isGlobal = isGlobalMode, fleet = null) {
  const badge = $('quota-badge');
  if (!badge) return;
  if (typeof isGlobal === 'object' && isGlobal !== null) {
    fleet = isGlobal;
    isGlobal = isGlobalMode;
  }
  const localNum = Number(localPct) || 0;
  if (!isGlobal && fleet?.is_swarm) {
    const fleetNum = Number(fleet.weekly_quota_pct) || 0;
    const thresholdNum = Math.max(localNum, fleetNum);
    const cssClass = thresholdNum >= 10 ? 'error' : (thresholdNum >= 5 ? 'warning' : 'ok');
    badge.textContent = `${localNum.toFixed(2)}% · ${fleetNum.toFixed(2)}% fleet wk`;
    badge.title = 'Session Quota · Fleet Quota Impact';
    badge.className = `badge ${cssClass}`;
    return;
  }
  const num = localNum;
  const suffix = isGlobal ? 'fleet' : 'wk';
  const title = isGlobal ? 'Fleet Quota Impact' : 'Session Quota Impact';
  const cssClass = num >= 10 ? 'error' : (num >= 5 ? 'warning' : 'ok');
  badge.textContent = `${num.toFixed(2)}% ${suffix}`;
  badge.title = title;
  badge.className = `badge ${cssClass}`;
}

let toastTimer;
function toast(message, isError = false) {
  const el = $('toast');
  if (!el) return;
  el.textContent = message;
  el.classList.toggle('error', isError);
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 3000);
}

function getCategoryColor(category) {
  const cat = (category || '').toLowerCase();
  if (cat.includes('instruction') || cat.includes('overhead')) return { cssClass: 'overhead', color: '#78909c' };
  if (cat.includes('reasoning') || cat.includes('planner')) return { cssClass: 'reasoning', color: '#1a73e8' };
  if (cat.includes('summary') || cat.includes('checkpoint')) return { cssClass: 'summary', color: '#a142f4' };
  if (cat.includes('user')) return { cssClass: 'user', color: '#34a853' };
  if (cat.includes('system') || cat.includes('ephemeral')) return { cssClass: 'system', color: '#f9ab00' };
  if (cat.includes('file') || cat.includes('tool')) return { cssClass: 'tools', color: '#12b5cb' };
  return { cssClass: 'other', color: '#9aa0a6' };
}

function getCurrentConversationId() {
  const activeSidecar = (typeof window !== 'undefined' && window.sidecar) || sidecar;
  const fromBridge =
    activeSidecar && activeSidecar.conversationId
      ? String(activeSidecar.conversationId).trim()
      : '';
  if (fromBridge) return fromBridge;
  if (
    typeof window !== 'undefined' &&
    window.location &&
    window.location.search &&
    typeof URLSearchParams !== 'undefined'
  ) {
    const fromUrl = new URLSearchParams(window.location.search).get('conversationId');
    if (fromUrl && fromUrl.trim()) return fromUrl.trim();
  }
  return null;
}

if (typeof window !== 'undefined') {
  window.getCurrentConversationId = getCurrentConversationId;
}

async function callApi(path) {
  const fetchFn = (sidecar && typeof sidecar.fetch === 'function')
    ? sidecar.fetch.bind(sidecar)
    : fetch;

  const AbortControllerCtor =
    (typeof window !== 'undefined' && window.AbortController) ||
    (typeof AbortController !== 'undefined' ? AbortController : null);
  const controller = AbortControllerCtor ? new AbortControllerCtor() : null;
  let timeoutId = null;
  if (controller) {
    timeoutId = setTimeout(() => {
      try {
        controller.abort();
      } catch {}
    }, API_FETCH_TIMEOUT_MS);
  }

  try {
    const res = controller
      ? await fetchFn(path, { signal: controller.signal })
      : await fetchFn(path);
    if (!res.ok) {
      throw new Error(`API returned HTTP ${res.status}`);
    }
    return res.json();
  } finally {
    if (timeoutId !== null) {
      clearTimeout(timeoutId);
    }
  }
}

async function fetchSessionData(cid, inspectCid = null) {
  let url = `/api/session?cid=${encodeURIComponent(cid)}`;
  if (inspectCid) {
    url += `&inspect_cid=${encodeURIComponent(inspectCid)}`;
  }
  return callApi(url);
}

function renderMultiSegmentBar(container, categories, maxTokens, totalPct) {
  if (!container) return;
  container.innerHTML = '';

  if (!categories || categories.length === 0 || !maxTokens) {
    const singleSegment = document.createElement('div');
    singleSegment.className = 'bar-segment other';
    singleSegment.style.width = `${Math.min(100, Math.max(0, totalPct || 0))}%`;
    container.appendChild(singleSegment);
    return;
  }

  // Multi-segment rendering proportional to maxTokens
  for (const cat of categories) {
    const segWidth = (cat.tokens / maxTokens) * 100;
    if (segWidth <= 0.05) continue;
    const { cssClass, color } = getCategoryColor(cat.category);
    const seg = document.createElement('div');
    seg.className = `bar-segment ${cssClass}`;
    seg.style.width = `${segWidth}%`;
    seg.style.backgroundColor = color;
    seg.title = `${cat.category}: ~${formatTokens(cat.tokens)} (${cat.share.toFixed(1)}%)`;
    container.appendChild(seg);
  }
}

function renderQuota(quotaData, sessionImpactPct, fleet = null) {
  if (!quotaData) return;
  activeQuota = quotaData;
  if (sessionImpactPct !== undefined) activeSessionImpact = sessionImpactPct;
  if (fleet !== undefined) activeFleet = fleet;
  const currentFleet = fleet || activeFleet;

  // Auto-switch to model's prefix if user hasn't explicitly clicked a tab
  if (!userSelectedQuotaFamily && quotaData.prefix) {
    activeQuotaFamily = quotaData.prefix;
  }

  const tabGemini = $('quota-tab-gemini');
  const tab3p = $('quota-tab-3p');
  const isGemini = activeQuotaFamily === 'gemini';
  if (tabGemini) {
    tabGemini.classList.toggle('active', isGemini);
    tabGemini.setAttribute('aria-selected', String(isGemini));
    tabGemini.setAttribute('tabindex', isGemini ? '0' : '-1');
  }
  if (tab3p) {
    tab3p.classList.toggle('active', !isGemini);
    tab3p.setAttribute('aria-selected', String(!isGemini));
    tab3p.setAttribute('tabindex', !isGemini ? '0' : '-1');
  }

  const weeklyBucket = quotaData.buckets ? quotaData.buckets[`${activeQuotaFamily}-weekly`] : null;
  const fiveHBucket = quotaData.buckets ? quotaData.buckets[`${activeQuotaFamily}-5h`] : null;

  const rawRemWk = weeklyBucket?.remaining_pct ?? quotaData.weekly_remaining_pct ?? 100.0;
  const remWk = Number.isFinite(rawRemWk) ? rawRemWk : 100.0;
  const resetWk = weeklyBucket?.reset_countdown ?? quotaData.weekly_reset_countdown ?? '';
  const wkExpired = Boolean(weeklyBucket?.is_expired ?? quotaData.weekly_is_expired);
  const wkEstRem = weeklyBucket?.estimated_remaining_pct ?? quotaData.weekly_estimated_remaining_pct;
  const capWk = weeklyBucket?.calibrated_capacity ?? quotaData.calibrated_weekly_capacity ?? (activeQuotaFamily === 'gemini' ? 672.0 : 200.0);

  const rawRem5h = fiveHBucket?.remaining_pct ?? quotaData.five_hour_remaining_pct ?? 100.0;
  const rem5h = Number.isFinite(rawRem5h) ? rawRem5h : 100.0;
  const reset5h = fiveHBucket?.reset_countdown ?? quotaData.five_hour_reset_countdown ?? '';
  const fiveHExpired = Boolean(fiveHBucket?.is_expired ?? quotaData.five_hour_is_expired);
  const fiveHEstRem = fiveHBucket?.estimated_remaining_pct ?? quotaData.five_hour_estimated_remaining_pct;
  const cap5h = fiveHBucket?.calibrated_capacity ?? quotaData.calibrated_5h_capacity ?? (activeQuotaFamily === 'gemini' ? 236.7 : 70.0);

  const sessionImpact = weeklyBucket?.session_impact_pct ?? sessionImpactPct ?? quotaData.session_weekly_pct ?? 0.0;

  // Session impact badge
  const impactEl = $('quota-session-impact');
  if (impactEl) {
    const sNum = Number(sessionImpact) || 0.0;
    if (!isGlobalMode && currentFleet?.is_swarm) {
      const fNum = Number(currentFleet.weekly_quota_pct) || 0.0;
      impactEl.textContent = `${sNum.toFixed(2)}% session · ${fNum.toFixed(2)}% fleet`;
      const maxImpact = Math.max(sNum, fNum);
      impactEl.className = `badge ${maxImpact >= 10 ? 'error' : maxImpact >= 5 ? 'warning' : 'ok'}`;
    } else {
      const label = isGlobalMode ? 'fleet total' : 'session share';
      impactEl.textContent = `${sNum.toFixed(2)}% ${label}`;
      impactEl.className = `badge ${sNum >= 10 ? 'error' : sNum >= 5 ? 'warning' : 'ok'}`;
    }
  }

  const BUCKET_IDS = {
    weekly: {
      pct: 'quota-weekly-pct',
      reset: 'quota-weekly-reset',
      sub: 'quota-weekly-sub',
      bar: 'quota-weekly-bar',
      track: 'quota-weekly-track',
    },
    '5h': {
      pct: 'quota-5h-pct',
      reset: 'quota-5h-reset',
      sub: 'quota-5h-sub',
      bar: 'quota-5h-bar',
      track: 'quota-5h-track',
    },
  };

  const applyBucketView = (ids, rawRem, resetStr, cap, isExpired, estRem) => {
    const hasEst = isExpired && estRem !== null && estRem !== undefined && Number.isFinite(Number(estRem));
    const displayRem = hasEst ? Number(estRem) : Number(rawRem);
    const pctEl = $(ids.pct);
    if (pctEl) {
      pctEl.textContent = isExpired
        ? (hasEst ? `~${displayRem.toFixed(1)}% est. remaining` : `${displayRem.toFixed(1)}% remaining (stale)`)
        : `${displayRem.toFixed(1)}% remaining`;
      pctEl.className = `quota-val ${displayRem <= 10 ? 'error' : displayRem <= 25 ? 'warning' : 'ok'}`;
    }
    const resetEl = $(ids.reset);
    if (resetEl) {
      resetEl.textContent = isExpired
        ? 'expired — awaiting sync'
        : (resetStr ? `resets in ${resetStr}` : '');
    }
    const subEl = $(ids.sub);
    if (subEl) {
      subEl.textContent = `Calibrated capacity: $${Number(cap).toFixed(2)}`;
    }
    const clamped = Math.min(100, Math.max(0, displayRem));
    const barEl = $(ids.bar);
    if (barEl) {
      barEl.style.width = `${clamped}%`;
      barEl.className = `quota-bar ${displayRem <= 10 ? 'error' : displayRem <= 25 ? 'warning' : 'ok'}`;
    }
    const trackEl = $(ids.track);
    if (trackEl && typeof trackEl.setAttribute === 'function') {
      trackEl.setAttribute('aria-valuenow', String(Math.round(clamped)));
    }
  };

  applyBucketView(BUCKET_IDS.weekly, remWk, resetWk, capWk, wkExpired, wkEstRem);
  applyBucketView(BUCKET_IDS['5h'], rem5h, reset5h, cap5h, fiveHExpired, fiveHEstRem);
}

function renderCategories(container, categories) {
  if (!container) return;
  if (!categories || categories.length === 0) {
    container.innerHTML = '<div class="empty-state small muted">No category data</div>';
    return;
  }

  container.innerHTML = categories.map(c => {
    const { color } = getCategoryColor(c.category);
    return `
      <div class="category-item">
        <span class="cat-label">
          <span class="cat-dot" style="background-color: ${color}"></span>
          <span title="${escapeHtml(c.category)}">${escapeHtml(c.category)}</span>
        </span>
        <span class="cat-val small muted">~${formatTokens(c.tokens)} (${c.share.toFixed(1)}%)</span>
      </div>
    `;
  }).join('');
}

function renderTopSteps(container, topSteps, rangeSpan, minStep, maxStep) {
  if (rangeSpan) {
    rangeSpan.textContent = `Steps #${minStep}–#${maxStep}`;
  }
  if (!container) return;
  if (!topSteps || topSteps.length === 0) {
    container.innerHTML = '<div class="empty-state small muted">No steps recorded</div>';
    return;
  }

  container.innerHTML = topSteps.map(s => {
    const quotaStr = (s.weekly_quota_pct !== undefined && s.weekly_quota_pct !== null && s.weekly_quota_pct > 0)
      ? ` · ${Number(s.weekly_quota_pct).toFixed(2)}% wk`
      : '';
    return `
      <div class="step-item">
        <div class="step-header">
          <span class="step-source">#${s.step_index} · ${escapeHtml(s.activity || s.tool_or_source)}</span>
          <span class="step-tokens">~${formatTokens(s.est_tokens)} tok${quotaStr}</span>
        </div>
        <div class="step-detail small" title="${escapeHtml(s.detail || '')}">${escapeHtml(s.detail || 'Step details')}</div>
      </div>
    `;
  }).join('');
}

function renderGlobal(globalData) {
  const statusBadge = $('status-badge');
  const globalCard = $('global-card');
  const capacityCard = $('capacity-card');
  const topStepsCard = $('top-steps-card');
  const banner = $('compaction-banner');
  const actionsCard = $('actions-card');
  const quotaCard = $('quota-card');
  const fleetCard = $('fleet-card');
  const inspectBanner = $('inspect-banner');

  if (statusBadge) {
    statusBadge.textContent = 'Live';
    statusBadge.className = 'badge ok';
  }
  setLiveStatusState('ok');
  const modelBadge = $('model-badge');
  if (modelBadge) modelBadge.textContent = 'Global Overview';
  updateCostHeaderBadge(globalData.total_cost, null, true);
  const globalQuotaPct = globalData.weekly_quota_pct ?? (globalData.quota?.session_weekly_pct ?? 0);
  updateQuotaHeaderBadge(globalQuotaPct, true);

  if (globalCard) globalCard.hidden = false;
  if (capacityCard) capacityCard.hidden = true;
  if (topStepsCard) topStepsCard.hidden = true;
  if (banner) banner.hidden = true;
  if (actionsCard) actionsCard.hidden = true;
  if (quotaCard) quotaCard.hidden = false;
  if (fleetCard) fleetCard.hidden = true;
  if (inspectBanner) inspectBanner.hidden = true;

  const convsEl = $('global-convs');
  if (convsEl) {
    const subCount = globalData.subagent_conversations || 0;
    const rootCount = globalData.root_conversations ?? globalData.total_conversations;
    if (subCount > 0) {
      convsEl.textContent = `${rootCount} Campaigns · ${subCount} Sub-Agents`;
    } else {
      convsEl.textContent = `${globalData.total_conversations} Sessions`;
    }
  }

  const tokensEl = $('global-tokens');
  if (tokensEl) tokensEl.textContent = formatTokens(globalData.total_tokens);
  const costEl = $('global-cost');
  if (costEl) costEl.textContent = formatCost(globalData.total_cost);
  const globalQuotaEl = $('global-quota');
  if (globalQuotaEl) {
    globalQuotaEl.textContent = `${(globalData.weekly_quota_pct || 0).toFixed(2)}% wk`;
  }
  const compactionsEl = $('global-compactions');
  if (compactionsEl) compactionsEl.textContent = `${globalData.total_compactions} events`;
  const prunedEl = $('global-pruned');
  if (prunedEl) prunedEl.textContent = `~${formatTokens(globalData.total_pruned_tokens)} tokens`;

  if (globalData.quota) {
    renderQuota(globalData.quota, globalData.weekly_quota_pct, null);
  }
  hideLoadingSkeleton();
}

function renderFleetCard(fleet) {
  const card = $('fleet-card');
  const banner = $('inspect-banner');
  const list = $('fleet-node-list');

  if (!fleet || !fleet.is_swarm) {
    if (card) card.hidden = true;
    if (banner) banner.hidden = true;
    if (list) list.innerHTML = '';
    inspectedCid = null;
    return;
  }

  if (card) card.hidden = false;

  const countBadge = $('fleet-count-badge');
  if (countBadge) {
    countBadge.textContent = `${fleet.agent_count} Agents`;
  }

  if (banner) {
    if (fleet.is_inspecting_other) {
      banner.hidden = false;
      const label = $('inspect-banner-label');
      if (label) {
        label.textContent = `Viewing: ${fleet.inspected_role || 'Sub-Agent'}`;
      }
    } else {
      banner.hidden = true;
    }
  }

  const costEl = $('fleet-total-cost');
  if (costEl) costEl.textContent = formatCost(fleet.total_cost);

  const tokensEl = $('fleet-total-tokens');
  if (tokensEl) tokensEl.textContent = formatTokens(fleet.total_tokens);

  const shieldEl = $('fleet-shielding');
  if (shieldEl) {
    const rawRatio = Number(fleet.shielding_ratio);
    const ratioStr = (!isNaN(rawRatio) && rawRatio > 0) ? rawRatio.toFixed(1) : '1.0';
    shieldEl.textContent = `${ratioStr}x`;
  }

  if (!list) return;
  list.innerHTML = '';

  const cid = getCurrentConversationId();
  const currentInspectedId = inspectedCid || cid;

  const nodes = fleet.nodes || [];
  for (const node of nodes) {
    const isInspected = node.id === currentInspectedId;
    const item = document.createElement('div');
    item.className = `fleet-node-item${isInspected ? ' inspected' : ''}`;
    item.setAttribute('data-node-id', node.id);
    item.setAttribute('role', 'button');
    item.setAttribute('tabindex', '0');
    item.setAttribute('aria-pressed', String(isInspected));

    const isRoot = Boolean(node.is_root);
    const isActiveSession = Boolean(node.is_active || node.is_active_session);
    let statusBadgeHtml = '';
    if (isRoot) {
      statusBadgeHtml = '<span class="badge root">Root</span>';
    } else if (isActiveSession) {
      statusBadgeHtml = '<span class="badge active">Active</span>';
    }

    const roleName = node.role || node.subagent_role || 'Worker';
    const modelShort = shortenModelName(node.model_name);
    const costText = `${formatCost(node.billed_cost)} · ${Number(node.weekly_quota_pct || 0).toFixed(2)}% wk`;
    const pct = Math.min(100, Math.max(0, Number(node.context_pct) || 0));
    const pctClass = pct >= 80 ? 'error' : (pct >= 50 ? 'warning' : 'ok');
    const activeTok = (node.active_tokens !== undefined && node.active_tokens !== null)
      ? Number(node.active_tokens)
      : (Number(node.total_tokens) || 0);
    const maxTok = Number(node.max_tokens) || 1000000;
    const tokenLabel = `~${formatTokens(activeTok)} / ${formatTokens(maxTok)} (${pct.toFixed(1)}%)`;

    item.innerHTML = `
      <div class="fleet-node-header">
        <div class="fleet-node-meta">
          <span class="fleet-role-pill">${escapeHtml(roleName)}</span>
          ${statusBadgeHtml}
          <span class="badge secondary model">${escapeHtml(modelShort)}</span>
        </div>
        <span class="fleet-node-cost">${costText}</span>
      </div>
      <div class="fleet-node-bar-row">
        <div class="fleet-mini-track" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(pct)}" aria-label="${escapeHtml(roleName)} context capacity">
          <div class="fleet-mini-bar ${pctClass}" style="width: ${pct}%;"></div>
        </div>
        <span class="fleet-node-tokens muted small">${tokenLabel}</span>
      </div>
    `;

    const selectNode = () => selectFleetNode(node.id);

    item.addEventListener('click', selectNode);
    item.addEventListener('keydown', (e) => {
      if (e.key === 'Enter' || e.key === ' ') {
        e.preventDefault();
        selectNode();
      }
    });

    list.appendChild(item);
  }
}

function getSharedSseApis() {
  if (typeof window === 'undefined' || !window) return null;
  const BcCtor = typeof window.BroadcastChannel === 'function' ? window.BroadcastChannel : null;
  const locks =
    window.navigator &&
    window.navigator.locks &&
    typeof window.navigator.locks.request === 'function'
      ? window.navigator.locks
      : null;
  if (!BcCtor || !locks) return null;
  return { BcCtor, locks };
}

function ensureSseChannel(BcCtor) {
  if (sseChannel) return sseChannel;
  try {
    sseChannel = new BcCtor(SSE_CHANNEL_NAME);
    const onMessage = (ev) => {
      const msg = ev && ev.data ? ev.data : ev;
      if (msg && msg.type === 'update') {
        refreshTelemetry();
      }
    };
    if (typeof sseChannel.addEventListener === 'function') {
      sseChannel.addEventListener('message', onMessage);
    } else {
      sseChannel.onmessage = onMessage;
    }
  } catch {
    sseChannel = null;
  }
  return sseChannel;
}

function releaseLeaderLock() {
  if (leaderLockAbort) {
    try {
      leaderLockAbort.abort();
    } catch {}
    leaderLockAbort = null;
  }
  if (leaderLockRelease) {
    const release = leaderLockRelease;
    leaderLockRelease = null;
    try {
      release();
    } catch {}
  }
  leaderElectionActive = false;
}

function buildSseUrl(cid, inspectCidVal) {
  const params = new URLSearchParams();
  if (cid) params.set('cid', cid);
  if (inspectCidVal) params.set('inspect_cid', inspectCidVal);

  if (
    typeof window !== 'undefined' &&
    window.location &&
    window.location.search &&
    typeof URLSearchParams !== 'undefined'
  ) {
    const urlParams = new URLSearchParams(window.location.search);
    const token = urlParams.get('token');
    if (token) params.set('token', token);
  }

  const queryStr = params.toString();
  return `/api/events${queryStr ? '?' + queryStr : ''}`;
}

function closeEventStream({ releaseLeadership = true } = {}) {
  if (eventSource) {
    try {
      eventSource.close();
    } catch {}
    eventSource = null;
  }
  streamKey = null;
  if (releaseLeadership) {
    releaseLeaderLock();
  }
}

function openDirectEventSource(sseUrl, key, { broadcastUpdates = false } = {}) {
  const EventSourceCtor =
    (typeof window !== 'undefined' && window.EventSource) ||
    (typeof EventSource !== 'undefined' ? EventSource : null);

  if (!EventSourceCtor) {
    return;
  }

  try {
    const es = new EventSourceCtor(sseUrl);
    eventSource = es;
    streamKey = key;

    const handleIncomingUpdate = () => {
      if (broadcastUpdates && sseChannel) {
        try {
          sseChannel.postMessage({ type: 'update', timestamp: Date.now() });
        } catch {}
      }
      refreshTelemetry();
    };

    es.addEventListener('update', handleIncomingUpdate);
    es.addEventListener('message', handleIncomingUpdate);
    es.onerror = () => {
      // If the browser permanently closed the stream (readyState === CLOSED / 2),
      // clear the reference so subsequent connectEventStream() calls can recover.
      if (es.readyState === 2) {
        if (eventSource === es) {
          eventSource = null;
          streamKey = null;
        }
      }
      // EventSource automatically reconnects per SSE specification
      const statusBadge = $('status-badge');
      if (statusBadge) {
        statusBadge.textContent = 'Reconnecting';
        statusBadge.className = 'badge warning';
      }
      setLiveStatusState('stale');
    };
  } catch (err) {
    console.warn('[app.js] Failed to connect EventSource:', err);
  }
}

function connectEventStream() {
  if (typeof document !== 'undefined' && document.hidden) return;
  if (!pageLoaded) return;

  // Multiplex all same-origin sidecar iframes over a single leader SSE connection
  // via Web Locks + BroadcastChannel so accumulated Hub tabs never exhaust Chromium's
  // 6-connection-per-origin HTTP/1.1 pool.
  const sharedApis = getSharedSseApis();
  if (sharedApis) {
    ensureSseChannel(sharedApis.BcCtor);
    if (leaderLockRelease) {
      if (!eventSource || eventSource.readyState === 2) {
        openDirectEventSource(buildSseUrl(null, null), '__shared_leader__', { broadcastUpdates: true });
      }
      return;
    }
    if (leaderElectionActive) {
      return;
    }

    leaderElectionActive = true;
    const AbortControllerCtor =
      (typeof window !== 'undefined' && window.AbortController) ||
      (typeof AbortController !== 'undefined' ? AbortController : null);
    const abortCtrl = AbortControllerCtor ? new AbortControllerCtor() : null;
    leaderLockAbort = abortCtrl;

    const lockOpts = abortCtrl ? { signal: abortCtrl.signal } : {};
    Promise.resolve(
      sharedApis.locks.request(SSE_LEADER_LOCK_NAME, lockOpts, () => {
        leaderLockAbort = null;
        if (typeof document !== 'undefined' && document.hidden) {
          leaderElectionActive = false;
          return Promise.resolve();
        }
        return new Promise((resolve) => {
          leaderLockRelease = () => {
            leaderLockRelease = null;
            leaderElectionActive = false;
            resolve();
          };
          openDirectEventSource(buildSseUrl(null, null), '__shared_leader__', { broadcastUpdates: true });
        });
      })
    ).catch(() => {
      leaderLockAbort = null;
      leaderLockRelease = null;
      leaderElectionActive = false;
    });
    return;
  }

  const cid = getCurrentConversationId();
  const currentKey = `${cid || ''}::${inspectedCid || ''}`;

  if (eventSource && streamKey === currentKey && eventSource.readyState !== 2) {
    return;
  }

  closeEventStream({ releaseLeadership: false });
  openDirectEventSource(buildSseUrl(cid, inspectedCid), currentKey, { broadcastUpdates: false });
}

function selectFleetNode(nodeId) {
  const activeCid = getCurrentConversationId() || lastCid;
  inspectedCid = (nodeId === activeCid ? null : nodeId);
  connectEventStream();
  refreshTelemetry();
}

function resetInspectedNode() {
  inspectedCid = null;
  connectEventStream();
  refreshTelemetry();
}

if (typeof window !== 'undefined') {
  window.selectFleetNode = selectFleetNode;
  window.resetInspectedNode = resetInspectedNode;
}

async function refreshTelemetry() {
  // Respect visibility state: pause work when side panel or tab is hidden
  if (typeof document !== 'undefined' && document.hidden) return;

  if (isRefreshing) {
    pendingRefresh = true;
    return;
  }
  isRefreshing = true;

  const statusBadge = $('status-badge');
  const globalCard = $('global-card');
  const capacityCard = $('capacity-card');
  const topStepsCard = $('top-steps-card');
  const banner = $('compaction-banner');
  const actionsCard = $('actions-card');
  const quotaCard = $('quota-card');

  try {
    const cid = getCurrentConversationId();
    if (lastCid !== cid) {
      lastCid = cid;
      userSelectedQuotaFamily = false;
      inspectedCid = null;
      connectEventStream();
    }
    isGlobalMode = !cid;
    if (!cid) {
      // Global Aggregate Overview
      const globalData = await callApi('/api/global');
      renderGlobal(globalData);
      return;
    }

    // Active Conversation Telemetry
    if (globalCard) globalCard.hidden = true;
    if (capacityCard) capacityCard.hidden = false;
    if (topStepsCard) topStepsCard.hidden = false;
    if (actionsCard) actionsCard.hidden = false;
    if (quotaCard) quotaCard.hidden = false;

    let sessionData;
    try {
      sessionData = await fetchSessionData(cid, inspectedCid);
    } catch (fetchErr) {
      if (inspectedCid) {
        console.warn(`Inspected CID ${inspectedCid} failed to load, falling back to active CID ${cid}:`, fetchErr);
        inspectedCid = null;
        sessionData = await fetchSessionData(cid, null);
      } else {
        throw fetchErr;
      }
    }

    if (statusBadge) {
      statusBadge.textContent = 'Live';
      statusBadge.className = 'badge ok';
    }
    setLiveStatusState('ok');
    const modelBadge = $('model-badge');
    if (modelBadge) modelBadge.textContent = sessionData.model_name || 'Gemini 3.7 Flash';
    updateCostHeaderBadge(sessionData.billed_cost, sessionData.fleet, false);
    const sessionQuotaPct = sessionData.weekly_quota_pct ?? (sessionData.quota?.session_weekly_pct ?? 0);
    updateQuotaHeaderBadge(sessionQuotaPct, false, sessionData.fleet);

    const capPctEl = $('capacity-pct');
    if (capPctEl) capPctEl.textContent = `${(sessionData.pct || 0).toFixed(1)}%`;
    const capSubEl = $('capacity-sub');
    if (capSubEl) capSubEl.textContent = `${formatTokens(sessionData.active_tokens)} / ${formatTokens(sessionData.max_tokens)} tokens`;

    // Multi-segment capacity bar
    renderMultiSegmentBar($('capacity-bar'), sessionData.categories, sessionData.max_tokens, sessionData.pct);
    const capPctClamped = Math.min(100, Math.max(0, Number(sessionData.pct) || 0));
    const capTrackEl = $('capacity-track');
    if (capTrackEl && typeof capTrackEl.setAttribute === 'function') {
      capTrackEl.setAttribute('aria-valuenow', String(Math.round(capPctClamped)));
    }

    // Subscription Quota rendering
    if (sessionData.quota) {
      renderQuota(sessionData.quota, sessionData.weekly_quota_pct, sessionData.fleet);
    }

    // Swarm Fleet card
    renderFleetCard(sessionData.fleet);

    // Compaction banner
    if (banner) {
      if (sessionData.compaction_detected) {
        banner.hidden = false;
        const compCountEl = $('compaction-count');
        if (compCountEl) compCountEl.textContent = `${sessionData.compaction_count} ${sessionData.compaction_count === 1 ? 'event' : 'events'}`;
        const compPrunedEl = $('compaction-pruned');
        if (compPrunedEl) compPrunedEl.textContent = `~${formatTokens(sessionData.pruned_tokens)} freed`;
        const compWindowEl = $('compaction-window');
        if (compWindowEl) compWindowEl.textContent = `Steps #${sessionData.min_step}–#${sessionData.max_step} active`;
      } else {
        banner.hidden = true;
      }
    }

    // Category breakdown
    renderCategories($('category-list'), sessionData.categories);

    // Top steps
    renderTopSteps($('top-steps-list'), sessionData.top_steps, $('steps-range'), sessionData.min_step, sessionData.max_step);
    hideLoadingSkeleton();

  } catch (err) {
    if (statusBadge) {
      statusBadge.textContent = 'Offline';
      statusBadge.className = 'badge error';
    }
    setLiveStatusState('error');
    hideLoadingSkeleton();
    console.error('Context Monitor refresh failed:', err);
  } finally {
    isRefreshing = false;
    if (pendingRefresh) {
      pendingRefresh = false;
      refreshTelemetry();
    }
  }
}

function escapeHtml(str) {
  if (str === undefined || str === null) return '';
  return String(str)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

async function sendPrompt(promptText, actionName) {
  const activeSidecar = (typeof window !== 'undefined' && window.sidecar) || sidecar;
  const cid = getCurrentConversationId();
  if (!activeSidecar || !activeSidecar.agent || typeof activeSidecar.agent.sendMessage !== 'function' || !cid) {
    toast('No active conversation connected', true);
    return;
  }
  try {
    await activeSidecar.agent.sendMessage(promptText, cid);
    toast(`${actionName} sent to agent`);
  } catch (err) {
    toast(`Failed to send prompt: ${err.message}`, true);
  }
}

function init() {
  if (isInitialized) return;
  isInitialized = true;

  syncScheme();

  if (typeof document !== 'undefined' && document.documentElement) {
    const MutationObserverCtor =
      (typeof window !== 'undefined' && typeof window.MutationObserver === 'function' && window.MutationObserver) ||
      (typeof MutationObserver === 'function' ? MutationObserver : null);
    if (MutationObserverCtor) {
      const themeObserver = new MutationObserverCtor(() => syncScheme());
      themeObserver.observe(document.documentElement, {
        attributes: true,
        attributeFilter: ['style'],
      });
    }
  }

  const headerEl = $('panel-header');
  if (headerEl && typeof document !== 'undefined' && document.documentElement) {
    const updateHeaderHeight = () => {
      if (document.documentElement.style && typeof document.documentElement.style.setProperty === 'function') {
        const height = headerEl.offsetHeight || 0;
        document.documentElement.style.setProperty('--header-h', `${height}px`);
      }
    };
    updateHeaderHeight();
    const ResizeObserverCtor =
      (typeof window !== 'undefined' && typeof window.ResizeObserver === 'function' && window.ResizeObserver) ||
      (typeof ResizeObserver === 'function' ? ResizeObserver : null);
    if (ResizeObserverCtor) {
      const headerObserver = new ResizeObserverCtor(updateHeaderHeight);
      headerObserver.observe(headerEl);
    }
  }

  const btnAudit = $('btn-audit');
  if (btnAudit) {
    btnAudit.addEventListener('click', () => {
      sendPrompt(
        'Audit recent file reads, search outputs, and tool executions in this conversation. Identify any redundant operations and estimate token savings.',
        'Audit request'
      );
    });
  }

  const btnPlan = $('btn-plan');
  if (btnPlan) {
    btnPlan.addEventListener('click', () => {
      sendPrompt(
        'Review current context window utilization and breakdown. Provide recommendations to optimize context efficiency.',
        'Optimization request'
      );
    });
  }

  const btnCompact = $('btn-compact');
  if (btnCompact) {
    btnCompact.addEventListener('click', () => {
      sendPrompt(
        'Summarize recent context compaction events, how many tokens were pruned, and explain the current active memory boundary.',
        'Compaction review'
      );
    });
  }

  const tabGemini = $('quota-tab-gemini');
  const tab3p = $('quota-tab-3p');
  const quotaTabs = [
    { el: tabGemini, family: 'gemini' },
    { el: tab3p, family: '3p' },
  ].filter((t) => t.el);

  const selectQuotaFamily = (family, shouldFocus = false) => {
    userSelectedQuotaFamily = true;
    activeQuotaFamily = family;
    if (activeQuota) {
      renderQuota(activeQuota, activeSessionImpact, activeFleet);
    } else {
      const isGemini = family === 'gemini';
      if (tabGemini) {
        tabGemini.classList.toggle('active', isGemini);
        tabGemini.setAttribute('aria-selected', String(isGemini));
        tabGemini.setAttribute('tabindex', isGemini ? '0' : '-1');
      }
      if (tab3p) {
        tab3p.classList.toggle('active', !isGemini);
        tab3p.setAttribute('aria-selected', String(!isGemini));
        tab3p.setAttribute('tabindex', !isGemini ? '0' : '-1');
      }
    }
    if (shouldFocus) {
      const targetTab = family === 'gemini' ? tabGemini : tab3p;
      if (targetTab && typeof targetTab.focus === 'function') {
        targetTab.focus();
      }
    }
  };

  quotaTabs.forEach((tab, idx) => {
    tab.el.addEventListener('click', () => {
      selectQuotaFamily(tab.family, false);
    });
    tab.el.addEventListener('keydown', (e) => {
      if (!e) return;
      let nextIdx = null;
      if (e.key === 'ArrowRight') {
        nextIdx = (idx + 1) % quotaTabs.length;
      } else if (e.key === 'ArrowLeft') {
        nextIdx = (idx - 1 + quotaTabs.length) % quotaTabs.length;
      } else if (e.key === 'Home') {
        nextIdx = 0;
      } else if (e.key === 'End') {
        nextIdx = quotaTabs.length - 1;
      }
      if (nextIdx === null) return;
      if (typeof e.preventDefault === 'function') {
        e.preventDefault();
      }
      selectQuotaFamily(quotaTabs[nextIdx].family, true);
    });
  });

  const btnResetInspect = $('btn-reset-inspect');
  if (btnResetInspect) {
    btnResetInspect.addEventListener('click', resetInspectedNode);
  }

  const activeSidecar = (typeof window !== 'undefined' && window.sidecar) || sidecar;
  if (activeSidecar && typeof activeSidecar.onWorkspaceChange === 'function') {
    activeSidecar.onWorkspaceChange(() => {
      lastCid = undefined;
      inspectedCid = null;
      userSelectedQuotaFamily = false;
      closeEventStream();
      connectEventStream();
      refreshTelemetry();
    });
  }

  // Handle visibility changes: close event stream when hidden, reconnect and refresh when visible
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) {
      closeEventStream();
    } else {
      connectEventStream();
      refreshTelemetry();
    }
  });

  // Always tear down EventSource and BroadcastChannel on iframe unload/navigation
  if (typeof window !== 'undefined' && typeof window.addEventListener === 'function') {
    const handleUnload = () => {
      closeEventStream({ releaseLeadership: true });
      if (sseChannel) {
        try {
          sseChannel.close();
        } catch {}
        sseChannel = null;
      }
    };
    window.addEventListener('pagehide', handleUnload);
    window.addEventListener('beforeunload', handleUnload);
  }

  // Initial fetch; defer opening the long-lived SSE stream until window load
  // so Chromium/Electron iframes finish their load event immediately.
  if (
    !pageLoaded &&
    typeof window !== 'undefined' &&
    typeof window.addEventListener === 'function'
  ) {
    window.addEventListener('load', () => {
      pageLoaded = true;
      connectEventStream();
    }, { once: true });
  } else {
    pageLoaded = true;
    connectEventStream();
  }
  refreshTelemetry();
}

document.addEventListener('DOMContentLoaded', init);
if (document.readyState === 'interactive' || document.readyState === 'complete') {
  init();
}

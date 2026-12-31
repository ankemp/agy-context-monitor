// Completely disable animations globally to prevent spamming animations on live SSE updates
    let _chartDefaultsApplied = false;
    let _quotaResetLinesPlugin = null;
    let _quotaResetPluginRegistered = false;

    function isStaticExportMode() {
      return typeof IS_STATIC_EXPORT !== 'undefined' && Boolean(IS_STATIC_EXPORT);
    }

    function ensureChartInitialized() {
      if (typeof Chart === 'undefined') return false;
      if (!_chartDefaultsApplied && Chart.defaults) {
        Chart.defaults.animation = false;
        Chart.defaults.animations = false;
        Chart.defaults.transitions = {
          active: { animation: { duration: 0 } },
          resize: { animation: { duration: 0 } }
        };
        _chartDefaultsApplied = true;
      }
      if (_quotaResetLinesPlugin && !_quotaResetPluginRegistered && typeof Chart.register === 'function') {
        const alreadyRegistered = Boolean(
          Chart.registry &&
          Chart.registry.plugins &&
          typeof Chart.registry.plugins.get === 'function' &&
          Chart.registry.plugins.get('quotaResetLines')
        );
        if (!alreadyRegistered) {
          Chart.register(_quotaResetLinesPlugin);
        }
        _quotaResetPluginRegistered = true;
      }
      return true;
    }

    ensureChartInitialized();

    let timelineChart = null;
    let velocityChart = null;
    let modelsChart = null;
    let projectCostChart = null;
    let toolsChart = null;
    let categoryChart = null;
    let phaseChart = null;
    let mcpServerChart = null;
    let activeHeatmapHover = null;
    let currentSessionData = null;

    function trackCanvasPointer(canvas) {
      if (!canvas || canvas._hasPointerTracker) return;
      canvas._hasPointerTracker = true;
      canvas.addEventListener('pointermove', (e) => {
        canvas._lastPointer = {
          clientX: e.clientX,
          clientY: e.clientY
        };
      });
      canvas.addEventListener('pointerleave', () => {
        canvas._lastPointer = null;
      });
    }

    function restoreChartTooltip(chart) {
      const canvas = chart?.canvas;
      if (!chart || !canvas || !canvas._lastPointer) return;
      const pos = canvas._lastPointer;

      // 1. Dispatch synthetic mousemove so Chart.js native event handlers recalculate hover
      canvas.dispatchEvent(new MouseEvent('mousemove', {
        clientX: pos.clientX,
        clientY: pos.clientY,
        bubbles: true
      }));

      // 2. Programmatically ensure active elements & tooltip plugin are synced
      try {
        const rect = canvas.getBoundingClientRect();
        const relativePos = {
          x: pos.clientX - rect.left,
          y: pos.clientY - rect.top
        };
        const mode = chart.options?.interaction?.mode || 'nearest';
        const intersect = chart.options?.interaction?.intersect ?? true;
        const elements = chart.getElementsAtEventForMode(relativePos, mode, { intersect }, false);
        if (elements && elements.length > 0) {
          chart.setActiveElements(elements);
          if (chart.tooltip) {
            chart.tooltip.setActiveElements(elements, relativePos);
          }
          chart.render();
        }
      } catch (e) {
        // Safe fallback for transient geometry calculation during redraws
      }
    }

    function upsertChart(existingChart, canvas, config) {
      if (typeof Chart === 'undefined') return null;
      ensureChartInitialized();
      if (!canvas || typeof canvas.getContext !== 'function') return null;
      trackCanvasPointer(canvas);

      if (existingChart && existingChart.config.type === config.type) {
        existingChart.data.labels = config.data.labels;
        existingChart.data.datasets = config.data.datasets;
        if (config.options) {
          existingChart.options = config.options;
        }
        existingChart.update('none');
        restoreChartTooltip(existingChart);
        return existingChart;
      }

      if (existingChart) {
        try { existingChart.destroy(); } catch (e) {}
      }
      const newChart = new Chart(canvas.getContext('2d'), config);
      restoreChartTooltip(newChart);
      return newChart;
    }

    let allHotFiles = [];
    let allConversations = [];
    let allTimelineData = [];
    let allQuotaResets = (typeof STATIC_DATA !== 'undefined' && STATIC_DATA && Array.isArray(STATIC_DATA.quota_resets)) ? STATIC_DATA.quota_resets : [];
    let currentTimelineResetMode = 'weekly'; // 'weekly' | 'all' | 'off'
    let cycleTimelineData = (typeof STATIC_DATA !== 'undefined' && STATIC_DATA && STATIC_DATA.timeline_cycle) ? STATIC_DATA.timeline_cycle : null;
    let cachedCycleProject = (typeof STATIC_DATA !== 'undefined' && STATIC_DATA && STATIC_DATA.timeline_cycle) ? 'all' : null;
    let allHourlySeries = (typeof STATIC_DATA !== 'undefined' && STATIC_DATA)
      ? (STATIC_DATA.hourly_series || STATIC_DATA.summary?.hourly_series || [])
      : [];

    function getCycleTimelineQuery(clientTz, project) {
      let params = ['days=cycle'];
      if (clientTz) params.push(`tz=${encodeURIComponent(clientTz)}`);
      if (typeof project !== 'undefined' && project && project !== 'all') {
        params.push(`project=${encodeURIComponent(project)}`);
      }
      return `?${params.join('&')}`;
    }

    function getCycleItemSuffix(item) {
      if (item?.is_start) return ` · Week Start (${item.label})`;
      if (item?.is_reset) return ` · Reset (${item.label})`;
      return '';
    }

    let allProjectCostData = null;
    let allToolsData = [];
    let allMcpData = [];
    let currentTimelineDays = 'cycle';
    let currentWeeklyQuotaCapacity = 672.0;
    let current3pWeeklyQuotaCapacity = 232.0;

    function updateWeeklyQuotaCapacity(quota) {
      if (!quota) return;
      const buckets = quota.buckets || quota;
      let changed = false;
      const geminiWeeklyBucket = buckets['gemini-weekly'] || quota['gemini-weekly'] || quota.gemini_weekly;
      const weeklyCalibratedCapacity = geminiWeeklyBucket?.calibrated_capacity || quota.calibrated_weekly_capacity;
      if (Number(weeklyCalibratedCapacity) > 0) {
        const newCap = Number(weeklyCalibratedCapacity);
        if (newCap !== currentWeeklyQuotaCapacity) {
          currentWeeklyQuotaCapacity = newCap;
          changed = true;
        }
      }
      const threepWeeklyBucket = buckets['3p-weekly'] || quota['3p-weekly'] || quota.threep_weekly;
      const threepCalibratedCapacity = threepWeeklyBucket?.calibrated_capacity;
      if (Number(threepCalibratedCapacity) > 0) {
        const new3pCap = Number(threepCalibratedCapacity);
        if (new3pCap !== current3pWeeklyQuotaCapacity) {
          current3pWeeklyQuotaCapacity = new3pCap;
          changed = true;
        }
      }
      if (changed && typeof timelineChart !== 'undefined' && timelineChart) {
        timelineChart.update('none');
      }
    }

    function formatDayQuotaPctLabel(item, fallbackCost) {
      const gPct = item?.gemini_quota_pct;
      const tPct = item?.threep_quota_pct;
      if (typeof gPct === 'number' && Number.isFinite(gPct) && typeof tPct === 'number' && Number.isFinite(tPct)) {
        const gCost = Number(item?.gemini_cost || 0);
        const tCost = Number(item?.threep_cost || 0);
        if (tCost > 0 && gCost > 0) {
          return `${gPct.toFixed(2)}% Gemini wk · ${tPct.toFixed(2)}% 3P wk`;
        }
        if (tCost > 0 && gCost === 0) {
          return `${tPct.toFixed(2)}% of 3P weekly quota`;
        }
        return `${gPct.toFixed(2)}% of weekly quota`;
      }
      const cap = Number(item?.gemini_weekly_capacity) > 0
        ? Number(item.gemini_weekly_capacity)
        : currentWeeklyQuotaCapacity;
      const pct = cap > 0 ? ((Number(fallbackCost || 0) / cap) * 100).toFixed(2) : '0.00';
      return `${pct}% of weekly quota`;
    }

    function formatSegmentQuotaPctLabel(item, datasetLabel, segCost, isProjectFiltered) {
      const labelStr = String(datasetLabel || '');
      const is3p = Boolean(
        isProjectFiltered
        && !/other models/i.test(labelStr)
        && /claude|gpt|\bo[134]\b|anthropic|openai/i.test(labelStr)
      );
      const cap = is3p
        ? (Number(item?.threep_weekly_capacity) > 0 ? Number(item.threep_weekly_capacity) : current3pWeeklyQuotaCapacity)
        : (Number(item?.gemini_weekly_capacity) > 0 ? Number(item.gemini_weekly_capacity) : currentWeeklyQuotaCapacity);
      const pct = cap > 0 ? ((Number(segCost || 0) / cap) * 100).toFixed(2) : '0.00';
      return `${pct}% ${is3p ? '3P wk quota' : 'wk quota'}`;
    }
    if (typeof STATIC_DATA !== 'undefined' && STATIC_DATA && STATIC_DATA.quota) {
      updateWeeklyQuotaCapacity(STATIC_DATA.quota);
    }
    let currentToolFilter = 'all';
    let currentHotFilesFilter = 'files';
    let cachedActivityMatrix = null;
    let currentHeatmapMode = 'year';
    let currentHourlyNormMode = 'avg';
    let localTimezoneAbbr = Intl.DateTimeFormat().resolvedOptions().timeZone || 'Local';
    function getProjectFromUrl() {
      try {
        const params = new URLSearchParams(window.location.search);
        const p = params.get('project');
        if (p !== null) {
          const trimmed = p.trim();
          if (trimmed.toLowerCase() === 'all') {
            return 'all';
          }
          if (trimmed) {
            return trimmed;
          }
        }
      } catch (e) {
        console.error('Failed to read project from URL', e);
      }
      if (typeof STATIC_DATA !== 'undefined' && STATIC_DATA && STATIC_DATA.cost_by_project) {
        const staticProj = STATIC_DATA.cost_by_project.filtered_project;
        if (typeof staticProj === 'string' && staticProj.trim() && staticProj.trim().toLowerCase() !== 'all') {
          return staticProj.trim();
        }
      }
      return 'all';
    }

    function syncProjectToUrl(val) {
      try {
        const url = new URL(window.location.href);
        if (val && val !== 'all') {
          url.searchParams.set('project', val);
        } else {
          url.searchParams.delete('project');
        }
        const newUrl = url.pathname + (url.search ? url.search : '') + url.hash;
        if ((window.location.pathname + window.location.search + window.location.hash) !== newUrl) {
          window.history.pushState({ project: val }, '', newUrl);
        }
      } catch (e) {
        console.error('Failed to sync project to URL', e);
      }
    }

    function updateProjectFilterUI(val) {
      const filterSelect = document.getElementById('projectFilter');
      if (filterSelect) {
        if (val && val !== 'all') {
          let opt = Array.from(filterSelect.options).find(o => o.value === val);
          if (!opt) {
            opt = document.createElement('option');
            opt.value = val;
            opt.textContent = val;
            filterSelect.appendChild(opt);
          }
          filterSelect.value = val;
          filterSelect.classList.remove('hidden');
        } else {
          filterSelect.value = 'all';
        }
      }
      const modeGroup = document.getElementById('timelineModeGroup');
      const divider = document.getElementById('timelineDivider');
      const btnStacked = document.getElementById('btnTmStacked');
      if (modeGroup) modeGroup.classList.remove('hidden');
      if (divider) divider.classList.remove('hidden');
      if (btnStacked) {
        if (val && val !== 'all') {
          btnStacked.textContent = 'By Model';
          btnStacked.title = 'Break down daily tokens by model family';
        } else {
          btnStacked.textContent = 'By Project';
          btnStacked.title = 'Break down daily tokens by project';
        }
      }
    }

    let currentProject = getProjectFromUrl();
    let currentTimelineViewMode = 'stacked'; // 'stacked' | 'aggregate' | 'cache' | 'leverage'
    let currentWorkflowBucket = 'medium'; // 'small' | 'medium' | 'large' | 'zero_edit' | 'all'
    let currentWorkflowDays = '30'; // '30' | '90' | 'all'
    let workMixChart = null;

    window.setTimelineViewMode = function(mode) {
      currentTimelineViewMode = mode;
      const btnStacked = document.getElementById('btnTmStacked');
      const btnAggregate = document.getElementById('btnTmAggregate');
      const btnCache = document.getElementById('btnTmCache');
      const btnLeverage = document.getElementById('btnTmLeverage');
      const btnClasses = {
        active: 'px-2.5 py-1 rounded-md bg-brand-600 text-white font-medium shadow-sm transition text-[11px] whitespace-nowrap outline-none focus:outline-none focus:ring-0',
        inactive: 'px-2.5 py-1 rounded-md text-gray-400 hover:text-white transition text-[11px] whitespace-nowrap outline-none focus:outline-none focus:ring-0'
      };
      const leverageClasses = {
        active: btnClasses.active.replace(' transition', ''),
        inactive: btnClasses.inactive.replace(' transition', '')
      };
      if (btnStacked) btnStacked.className = mode === 'stacked' ? btnClasses.active : btnClasses.inactive;
      if (btnAggregate) btnAggregate.className = mode === 'aggregate' ? btnClasses.active : btnClasses.inactive;
      if (btnCache) btnCache.className = mode === 'cache' ? btnClasses.active : btnClasses.inactive;
      if (btnLeverage) btnLeverage.className = mode === 'leverage' ? leverageClasses.active : leverageClasses.inactive;
      setTimelineRange(currentTimelineDays);
    };

    let currentConvViewMode = 'hierarchy'; // 'hierarchy' | 'flat'
    let expandedConvs = new Set();
    let activeConvViewReqId = 0;

    window.setConvViewMode = async function(mode) {
      currentConvViewMode = mode;
      const reqId = ++activeConvViewReqId;
      const expectedProject = currentProject;
      const btnHierarchy = document.getElementById('btnConvHierarchy');
      const btnFlat = document.getElementById('btnConvFlat');
      const activeCls = 'px-2.5 py-1 rounded-md bg-brand-600 text-white font-medium shadow transition text-[11px] whitespace-nowrap inline-flex items-center space-x-1.5 shrink-0';
      const inactiveCls = 'px-2.5 py-1 rounded-md text-gray-400 hover:text-white transition text-[11px] whitespace-nowrap inline-flex items-center space-x-1.5 shrink-0';
      if (btnHierarchy) btnHierarchy.className = mode === 'hierarchy' ? activeCls : inactiveCls;
      if (btnFlat) btnFlat.className = mode === 'flat' ? activeCls : inactiveCls;

      try {
        const clientTz = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
        let params = [`view=${encodeURIComponent(mode)}`];
        if (mode === 'hierarchy' && !isStaticExportMode()) params.push('include_subagents=0');
        if (clientTz) params.push(`tz=${encodeURIComponent(clientTz)}`);
        if (currentProject !== 'all') params.push(`project=${encodeURIComponent(currentProject)}`);
        const convs = await fetchJson(`/api/conversations?${params.join('&')}`);
        if (reqId !== activeConvViewReqId || mode !== currentConvViewMode || currentProject !== expectedProject) {
          return;
        }
        if (convs) {
          renderConversations(convs);
        }
      } catch (err) {
        if (reqId !== activeConvViewReqId || mode !== currentConvViewMode || currentProject !== expectedProject) {
          return;
        }
        console.error('Failed to switch conversation view mode', err);
      }
    };

    window.toggleSubagents = function(convId) {
      const target = Array.isArray(allConversations) ? allConversations.find(c => c && c.id === convId) : null;
      if (target) {
        target.subagents_load_error = false;
      }
      if (expandedConvs.has(convId)) {
        expandedConvs.delete(convId);
        filterConversations();
      } else {
        expandedConvs.add(convId);
        filterConversations();
        if (target && target.subagent_count > 0 && target.subagents_loaded === false) {
          loadConversationSubagents(convId);
        }
      }
    };

    window.handleProjectChange = function(val, updateUrl = true) {
      currentProject = val || 'all';
      workflowRoiReqSeq += 1;
      if (workflowRoiAbortController) {
        try { workflowRoiAbortController.abort(); } catch (_) {}
        workflowRoiAbortController = null;
      }
      updateProjectFilterUI(currentProject);
      if (updateUrl) {
        syncProjectToUrl(currentProject);
      }
      allTimelineData = [];
      cycleTimelineData = null;
      cachedCycleProject = null;
      fetchDashboardData();
    };

    window.addEventListener('popstate', () => {
      const projFromUrl = getProjectFromUrl();
      if (projFromUrl !== currentProject) {
        window.handleProjectChange(projFromUrl, false);
      }
    });

    let currentProjectMetric = 'cost'; // 'cost' | 'tokens'
    let showAllProjects = false;
    let showAllMcpServers = false;

    window.toggleProjectShowAll = function(forceState) {
      showAllProjects = typeof forceState === 'boolean' ? forceState : !showAllProjects;
      if (allProjectCostData) {
        renderProjectCostSection(allProjectCostData, currentProject);
      }
    };

    window.toggleMcpShowAll = function(forceState) {
      showAllMcpServers = typeof forceState === 'boolean' ? forceState : !showAllMcpServers;
      if (allMcpData && allMcpData.length > 0) {
        renderMcpSection(allMcpData);
      }
    };

    window.setProjectCostMetric = function(metric) {
      currentProjectMetric = metric;
      const btnCost = document.getElementById('projectMetricCost');
      const btnTokens = document.getElementById('projectMetricTokens');
      const activeCls = 'px-2.5 py-1 rounded bg-brand-600 text-white font-medium shadow transition text-[11px]';
      const inactiveCls = 'px-2.5 py-1 rounded text-gray-400 hover:text-white transition text-[11px]';
      if (btnCost) btnCost.className = metric === 'cost' ? activeCls : inactiveCls;
      if (btnTokens) btnTokens.className = metric === 'tokens' ? activeCls : inactiveCls;
      if (allProjectCostData) {
        renderProjectCostSection(allProjectCostData, currentProject);
      }
    };

    let currentModelGroupMode = 'family'; // 'family' | 'variant'
    let currentModelLegacyMode = 'active'; // 'active' | 'all'
    let lastModelsData = [];

    const _MODEL_PILL_ACTIVE_CLS = 'px-2 py-0.5 rounded-md bg-brand-600 text-white font-medium shadow-sm transition text-[11px] whitespace-nowrap outline-none focus:outline-none';
    const _MODEL_PILL_INACTIVE_CLS = 'px-2 py-0.5 rounded-md text-gray-400 hover:text-white transition text-[11px] whitespace-nowrap outline-none focus:outline-none';

    window.setModelGroupMode = function(mode) {
      currentModelGroupMode = mode === 'variant' ? 'variant' : 'family';
      const btnFamily = document.getElementById('btnModelFamily');
      const btnVariant = document.getElementById('btnModelVariant');
      if (btnFamily) btnFamily.className = currentModelGroupMode === 'family' ? _MODEL_PILL_ACTIVE_CLS : _MODEL_PILL_INACTIVE_CLS;
      if (btnVariant) btnVariant.className = currentModelGroupMode === 'variant' ? _MODEL_PILL_ACTIVE_CLS : _MODEL_PILL_INACTIVE_CLS;
      renderModelsChart();
    };

    window.setModelLegacyMode = function(mode) {
      currentModelLegacyMode = mode === 'all' ? 'all' : 'active';
      const btnActive = document.getElementById('btnModelActive');
      const btnAll = document.getElementById('btnModelAll');
      if (btnActive) btnActive.className = currentModelLegacyMode === 'active' ? _MODEL_PILL_ACTIVE_CLS : _MODEL_PILL_INACTIVE_CLS;
      if (btnAll) btnAll.className = currentModelLegacyMode === 'all' ? _MODEL_PILL_ACTIVE_CLS : _MODEL_PILL_INACTIVE_CLS;
      renderModelsChart();
    };

    const PROJECT_PALETTE = [
      '#6366f1', '#a855f7', '#06b6d4', '#10b981', '#f59e0b',
      '#ec4899', '#3b82f6', '#14b8a6', '#f43f5e', '#8b5cf6'
    ];
    const MODEL_CHART_PALETTE = ['#6366f1', '#06b6d4', '#a855f7', '#10b981', '#f59e0b'];
    const OTHER_SLATE_COLOR = '#475569';

    function getDistinctPaletteColor(index, palette = PROJECT_PALETTE) {
      const pal = Array.isArray(palette) && palette.length > 0 ? palette : PROJECT_PALETTE;
      const idx = Math.max(0, Math.floor(Number(index) || 0));
      if (idx < pal.length) {
        return pal[idx];
      }
      return `hsl(${((idx * 137.508) % 360).toFixed(1)}, 68%, 58%)`;
    }

    function getProjectColor(projectName, index) {
      if (!projectName || projectName === '(unassigned)') {
        return '#64748b';
      }
      return getDistinctPaletteColor(index, PROJECT_PALETTE);
    }

    function colorWithAlpha(color, alpha = 0.8) {
      if (typeof color !== 'string') return color;
      if (color.startsWith('#') && color.length === 7) {
        const hexAlpha = Math.round(alpha * 255).toString(16).padStart(2, '0');
        return color + hexAlpha;
      }
      if (color.startsWith('hsl(')) {
        return color.replace(/^hsl\((.+)\)$/, `hsla($1, ${alpha})`);
      }
      return color;
    }

    const _RAW_MODEL_DISPLAY_MAP = {
      'gemini-3.8-flash-tiered': 'Gemini 3.8 Flash (Tiered)',
      'gemini-3.8-flash': 'Gemini 3.8 Flash (High)',
      'gemini-4-argon': 'Gemini 4 Argon (Medium)',
      'gemini-4-argon-b': 'Gemini 4 Argon (High)',
      'gemini-4-carbon': 'Gemini 4 Carbon (Medium)',
      'gemini-4-helium': 'Gemini Helium (High)',
      'gemini-helium': 'Gemini Helium (High)',
      'gemini-helium-high': 'Gemini Helium (High)',
      'gemini-helium-medium': 'Gemini Helium (Medium)',
      'gemini-helium-low': 'Gemini Helium (Low)',
      'gemini-helium-xhigh': 'Gemini Helium (XHigh)',
      'gemini-helium-tiered-high': 'Gemini Helium (High)',
      'gemini-helium-tiered-xhigh': 'Gemini Helium (XHigh)',
      'gemini-4-hydrogen': 'Gemini 4 Hydrogen (High)',
      'gemini-4-hydrogen-tiered-high': 'Gemini 4 Hydrogen (High)',
      'gemini-4-neon': 'Gemini 4 Neon (High)',
      'gemini-pro-orchestrator': 'Orchestrator (Carbon)',
      'gemini-pro-orchestrator-neon': 'Orchestrator (Neon)',
      'gemini-pro-orchestrator-argon': 'Orchestrator (Argon)',
      'gemini-flash-worker-agy': 'Gemini Flash',
      'model_placeholder_m322': 'Gemini 3.8 Flash (Tiered)',
      'model_placeholder_m318': 'Gemini 3.8 Flash (High)',
      'model_placeholder_m319': 'Gemini 3.8 Flash (Medium)',
      'model_placeholder_m417': 'Gemini 4 Argon (High)',
      'model_placeholder_m418': 'Gemini 4 Argon (Medium)',
      'model_placeholder_m419': 'Gemini 4 Argon (Low)',
      'model_placeholder_m437': 'Gemini 4 Carbon (Medium)',
      'model_placeholder_m438': 'Gemini 4 Carbon (Low)',
      'model_placeholder_m525': 'Gemini 4 Hydrogen (High)',
      'model_placeholder_m526': 'Gemini 4 Hydrogen (Medium)',
      'model_placeholder_m528': 'Gemini 4 Hydrogen (XHigh)',
      'model_placeholder_m530': 'Gemini 4 Hydrogen (High)',
      'model_placeholder_m532': 'Gemini 4 Neon (High)',
      'model_placeholder_m533': 'Gemini 4 Neon (Medium)',
      'model_placeholder_m535': 'Gemini 4 Neon (XHigh)',
      'model_placeholder_m537': 'Orchestrator (Neon)',
      'model_placeholder_m556': 'Gemini Helium (High)',
      'model_placeholder_m562': 'Gemini Helium (XHigh)',
      'model_placeholder_m667': 'Orchestrator (Carbon)',
      'model_placeholder_m669': 'Gemini Flash'
    };
    const _MODEL_TIER_SUFFIX_RE = /\s*\((?:high|medium|low|xhigh|tiered|thinking|reasoning|orchestrator)\)\s*$/i;
    const _LEGACY_GEMINI_VERSION_RE = /\bgemini[- ]?(?:1(?:\.\d+)?|2(?:\.\d+)?|3\.[0-7])\b/i;
    const _MODEL_VENDOR_PREFIX_RE = /^(?:google|anthropic|openai)[ -]+(?=\S)/i;
    const _MODEL_FAMILY_PREFIX_RE = /^(?:gemini|claude)[ -]+(?=\S)/i;

    function formatModelChartLabel(name) {
      const raw = String(name || '').replace(/\s+/g, ' ').trim();
      if (!raw) return 'Unknown';
      let clean = raw.replace(_MODEL_VENDOR_PREFIX_RE, '').trim();
      clean = clean.replace(_MODEL_FAMILY_PREFIX_RE, '').trim();
      return clean || raw;
    }

    function getModelFamilyJs(modelName, apiFamily) {
      if (typeof apiFamily === 'string' && apiFamily.trim()) {
        return apiFamily.trim();
      }
      const raw = String(modelName || '').trim();
      if (!raw) return 'Gemini';
      const resolved = _RAW_MODEL_DISPLAY_MAP[raw.toLowerCase()] || raw;
      const collapsed = resolved.replace(/\s+/g, ' ').trim();
      const lower = collapsed.toLowerCase();
      if (lower.includes('orchestrator')) {
        if (lower.includes('neon')) return 'Gemini 4 Neon';
        if (lower.includes('helium')) return 'Gemini Helium';
        if (lower.includes('hydrogen')) return 'Gemini 4 Hydrogen';
        if (lower.includes('argon') || lower.includes('argo')) return 'Gemini 4 Argon';
        if (lower.includes('carbon') || lower === 'orchestrator') return 'Gemini 4 Carbon';
      }
      const family = collapsed.replace(_MODEL_TIER_SUFFIX_RE, '').replace(/\s+/g, ' ').trim();
      return family || 'Gemini';
    }

    function isLegacyModelJs(modelName, apiLegacy) {
      if (typeof apiLegacy === 'boolean') {
        return apiLegacy;
      }
      const raw = String(modelName || '').trim();
      if (!raw) return false;
      const resolved = _RAW_MODEL_DISPLAY_MAP[raw.toLowerCase()] || raw;
      const m = resolved.toLowerCase().replace(/\s+/g, ' ').trim();
      if (
        m.includes('orchestrator') ||
        m.includes('gemini 4') ||
        m.includes('gemini-4') ||
        m.includes('neon') ||
        m.includes('helium') ||
        m.includes('3.8') ||
        m === 'gemini flash'
      ) {
        return false;
      }
      if (_LEGACY_GEMINI_VERSION_RE.test(m)) {
        return true;
      }
      if ((m.includes('gemini pro') || m.includes('gemini-pro')) && !m.includes('4')) {
        return true;
      }
      return false;
    }

    function rollupTopNWithOther(items, opts = {}) {
      const list = Array.isArray(items) ? items : [];
      const maxItems = Math.max(0, Math.floor(Number(opts.maxItems ?? 5)));
      const minSharePct = Number(opts.minSharePct ?? 0) || 0;
      const getValue = typeof opts.getValue === 'function' ? opts.getValue : (x => Number(x?.value ?? 0));
      const keepItem = typeof opts.keepItem === 'function' ? opts.keepItem : null;
      const buildOther = typeof opts.buildOther === 'function' ? opts.buildOther : null;

      const valOf = (item) => {
        const v = Number(getValue(item));
        return Number.isFinite(v) && v > 0 ? v : 0;
      };

      const sorted = list.slice().sort((a, b) => valOf(b) - valOf(a));
      const totalValue = sorted.reduce((acc, item) => acc + valOf(item), 0);

      if (totalValue <= 0) {
        return {
          items: sorted.slice(0, maxItems),
          otherCount: 0,
          otherValue: 0,
          totalValue: 0
        };
      }

      const primary = [];
      const tail = [];
      let primaryNonPinnedCount = 0;

      for (const item of sorted) {
        const val = valOf(item);
        const sharePct = (val / totalValue) * 100;
        const isPinned = keepItem ? Boolean(keepItem(item)) : false;
        if (isPinned) {
          primary.push(item);
        } else if (primaryNonPinnedCount < maxItems && sharePct >= minSharePct) {
          primary.push(item);
          primaryNonPinnedCount += 1;
        } else {
          tail.push(item);
        }
      }

      if (
        tail.length === 1 &&
        primaryNonPinnedCount === maxItems &&
        ((valOf(tail[0]) / totalValue) * 100) >= minSharePct
      ) {
        primary.push(tail.pop());
      }

      const otherCount = tail.length;
      const otherValue = tail.reduce((acc, item) => acc + valOf(item), 0);
      const resultItems = primary.slice();

      if (otherCount > 0) {
        const otherItem = buildOther
          ? buildOther(tail, otherValue, totalValue)
          : { label: `Other (${otherCount})`, value: otherValue, isOther: true };
        if (otherItem && typeof otherItem === 'object' && otherItem.isOther === undefined) {
          otherItem.isOther = true;
        }
        resultItems.push(otherItem);
      }

      return {
        items: resultItems,
        otherCount,
        otherValue,
        totalValue
      };
    }

    const COLOR_PALETTE = {
      lvl0: '#151d2f',
      lvl1: '#1e1b4b',
      lvl2: '#312e81',
      lvl3: '#3730a3',
      lvl4: '#4338ca',
      lvl5: '#4f46e5',
      lvl6: '#6366f1',
      lvl7: '#818cf8',
      lvl8: '#c7d2fe'
    };

    const DEFAULT_HEATMAP_THRESHOLDS = [25, 100, 300, 750, 1500, 3500, 7500];
    const DAYS_OF_WEEK = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];

    function formatTokens(n) {
      if (!n) return "0";
      if (n >= 1000000000) return (n / 1000000000).toFixed(2) + "B";
      if (n >= 1000000) return (n / 1000000).toFixed(2) + "M";
      if (n >= 1000) return (n / 1000).toFixed(1) + "k";
      return n.toLocaleString();
    }

    function formatDuration(sec) {
      if (!sec) return "0m";
      const h = Math.floor(sec / 3600);
      const m = Math.floor((sec % 3600) / 60);
      if (h > 0) return `${h}h ${m}m`;
      return `${m}m`;
    }

    function shortenModelName(name) {
      if (!name) return 'Gemini';
      let clean = String(name).trim();
      if (clean.toLowerCase().startsWith('gemini ')) {
        clean = clean.substring(7).trim();
      }
      clean = clean.replace(/\(Medium\)/i, '(Med)');
      return clean;
    }

    function getModelTierClass(modelStr) {
      const m = String(modelStr || '').toLowerCase();
      if (m.includes('neon')) {
        return 'bg-fuchsia-950/70 text-fuchsia-300 border-fuchsia-500/40';
      }
      if (m.includes('helium')) {
        return 'bg-teal-950/70 text-teal-300 border-teal-500/40';
      }
      if (m.includes('hydrogen')) {
        return 'bg-sky-950/70 text-sky-300 border-sky-500/40';
      }
      if (m.includes('argon')) {
        return 'bg-cyan-950/70 text-cyan-300 border-cyan-500/40';
      }
      if (m.includes('carbon') || m.includes('orchestrator')) {
        return 'bg-emerald-950/70 text-emerald-300 border-emerald-500/40';
      }
      if (m.includes('opus')) {
        return 'bg-indigo-950/70 text-indigo-300 border-indigo-500/40';
      }
      if (m.includes('haiku')) {
        return 'bg-purple-950/70 text-purple-300 border-purple-500/40';
      }
      if (m.includes('claude') || m.includes('sonnet') || m.includes('gpt')) {
        return 'bg-amber-950/70 text-amber-300 border-amber-500/40';
      }
      if (m.includes('pro')) {
        return 'bg-indigo-950/70 text-indigo-300 border-indigo-500/40';
      }
      if (m.includes('flash') || (m.includes('mini') && !m.includes('gemini'))) {
        return 'bg-purple-950/70 text-purple-300 border-purple-500/40';
      }
      if (m.includes('reasoning') || m.includes('thinking')) {
        return 'bg-cyan-950/70 text-cyan-300 border-cyan-500/40';
      }
      return 'bg-zinc-800/80 text-gray-400 border-zinc-700/50';
    }

    function formatModelBadgeHtml(modelStr, modelsUsed = '', customTitle = '') {
      if (!modelStr) {
        const fallbackTitle = escapeModelText(customTitle || 'Unknown');
        return `<span class="px-1.5 py-0.5 rounded text-[10px] font-mono font-medium bg-zinc-800/80 text-gray-400 border border-zinc-700/50 shrink-0" title="${fallbackTitle}">Gemini</span>`;
      }

      const str = String(modelStr).trim();
      const parts = str.split(/\s*(?:→|➔|->)\s*/).filter(Boolean);

      if (parts.length === 0) {
        const safeStr = escapeModelText(str);
        const safeTitle = escapeModelText(customTitle || str || 'Unknown');
        return `<span class="px-1.5 py-0.5 rounded text-[10px] font-mono font-medium bg-zinc-800/80 text-gray-400 border border-zinc-700/50 shrink-0" title="${safeTitle}">${safeStr || 'Gemini'}</span>`;
      }

      const escapedModelsUsed = escapeModelText(modelsUsed || customTitle || str);
      const badgesHtml = parts.map(part => {
        if (part === '...' || part === '…') {
          return `<span class="text-slate-500 text-[10px] px-0.5" title="${escapedModelsUsed}">…</span>`;
        }
        const short = escapeModelText(shortenModelName(part));
        const safePartTitle = escapeModelText(customTitle || part);
        const tierClass = getModelTierClass(part);
        return `<span class="px-1.5 py-0.5 rounded text-[10px] font-mono font-medium ${tierClass} border shrink-0" title="${safePartTitle}">${short}</span>`;
      });

      if (parts.length === 1) {
        return `<div class="flex flex-wrap items-center gap-1 max-w-[220px]">${badgesHtml[0]}</div>`;
      }

      const joinedHtml = badgesHtml.join('<span class="text-gray-500 text-[10px] font-mono select-none">→</span>');
      return `<div class="flex flex-wrap items-center gap-1 max-w-[220px]">${joinedHtml}</div>`;
    }

    let dashboardAbortController = null;
    let isDashboardFetchInFlight = false;
    let pendingSseRefresh = false;
    let activeDashboardFetchId = 0;
    let summaryFetchFailed = false;
    let lastSummaryHasTz = false;

    const TIER2_SSE_COOLDOWN_MS = 15000;
    const visibleTier2Keys = new Set();
    const visibleTargetsByKey = new Map();
    const staleTier2Keys = new Set();
    const tier2CooldownTimers = new Map();
    const tier2StaleSeq = {};
    const inFlightTier2Tokens = new Map();
    let nextTier2Token = 0;
    let nonSseFetchGeneration = 0;
    const lastTier2FetchAt = {};
    const inFlightTier2Keys = new Set();
    let tier2VisibilityObserver = null;

    function clearTier2CooldownTimer(key) {
      const timerId = tier2CooldownTimers.get(key);
      if (timerId != null) {
        clearTimeout(timerId);
        tier2CooldownTimers.delete(key);
      }
    }

    function clearAllTier2CooldownTimers() {
      for (const timerId of tier2CooldownTimers.values()) {
        clearTimeout(timerId);
      }
      tier2CooldownTimers.clear();
    }

    function markTier2Stale(key) {
      staleTier2Keys.add(key);
      tier2StaleSeq[key] = (tier2StaleSeq[key] || 0) + 1;
    }

    function beginTier2Flight(key) {
      const token = ++nextTier2Token;
      inFlightTier2Tokens.set(key, token);
      inFlightTier2Keys.add(key);
      return token;
    }

    function endTier2Flight(key, token) {
      if (inFlightTier2Tokens.get(key) === token) {
        inFlightTier2Tokens.delete(key);
        inFlightTier2Keys.delete(key);
      }
    }

    function scheduleTier2CooldownFlush(key, now) {
      if (!visibleTier2Keys.has(key) || tier2CooldownTimers.has(key)) return;
      const delay = Math.max(0, TIER2_SSE_COOLDOWN_MS - (now - (lastTier2FetchAt[key] || 0)));
      const timerId = setTimeout(() => {
        tier2CooldownTimers.delete(key);
        if (staleTier2Keys.has(key) && visibleTier2Keys.has(key)) {
          refreshTier2Endpoint(key);
        }
      }, delay);
      tier2CooldownTimers.set(key, timerId);
    }

    const TIER2_SECTIONS = {
      costByProject: {
        anchorIds: ['projectCostChart', 'topCostDriversBody'],
        getUrl: (q) => `/api/cost-by-project${q.queryStr}`,
        render: (data) => {
          allProjectCostData = data || { total_cost: 0, projects: [] };
          renderProjectCostSection(allProjectCostData, currentProject);
        }
      },
      tools: {
        anchorIds: ['toolsChart'],
        getUrl: (q) => `/api/tools${q.queryStr}`,
        render: (data) => {
          allToolsData = Array.isArray(data) ? data : [];
          renderToolsChart(allToolsData);
        }
      },
      mcp: {
        anchorIds: ['mcpServerChart', 'mcpToolsTableBody'],
        getUrl: (q) => `/api/mcp${q.queryStr}`,
        render: (data) => {
          allMcpData = Array.isArray(data) ? data : [];
          renderMcpSection(allMcpData);
        }
      },
      hotFiles: {
        anchorIds: ['hotFilesTableBody'],
        getUrl: (q) => `/api/hot-files${q.queryStr}`,
        render: (data) => {
          renderHotFiles(data);
        }
      },
      activityMatrix: {
        anchorIds: ['heatmapOpsCount'],
        getUrl: (q) => `/api/activity-matrix${q.queryStr}`,
        render: (matrixRes) => {
          if (!matrixRes) return;
          if (matrixRes.timezone_abbr) {
            localTimezoneAbbr = matrixRes.timezone_abbr;
            const tzEl = document.getElementById('tzLabel');
            if (tzEl && !lastSummaryHasTz) {
              tzEl.textContent = matrixRes.timezone_abbr;
            }
          }
          cachedActivityMatrix = matrixRes;
          renderHeatmapAllViews(matrixRes);
        }
      },
      workflowRoi: {
        anchorIds: ['cardWorkflowCohorts', 'workMixChart'],
        getUrl: (q) => {
          const sep = q.queryStr ? '&' : '?';
          return `/api/workflow-roi${q.queryStr}${sep}days=${encodeURIComponent(currentWorkflowDays)}&bucket=${encodeURIComponent(currentWorkflowBucket)}`;
        },
        render: (data) => {
          renderWorkflowRoi(data);
        }
      }
    };

    function buildDashboardQueryParams() {
      const clientTz = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
      let baseQuery = [];
      if (clientTz) baseQuery.push(`tz=${encodeURIComponent(clientTz)}`);
      if (currentProject !== 'all') baseQuery.push(`project=${encodeURIComponent(currentProject)}`);
      const queryStr = baseQuery.length > 0 ? `?${baseQuery.join('&')}` : '';

      const cycleQueryStr = getCycleTimelineQuery(clientTz, currentProject);

      let convQuery = [...baseQuery, `view=${encodeURIComponent(currentConvViewMode)}`];
      if (currentConvViewMode === 'hierarchy' && !isStaticExportMode()) {
        convQuery.push('include_subagents=0');
      }
      const convQueryStr = convQuery.length > 0 ? `?${convQuery.join('&')}` : '';

      const isCycleActive = (typeof currentTimelineDays === 'string' && currentTimelineDays.toLowerCase().trim() === 'cycle');
      const activeTimelineUrl = isCycleActive ? `/api/timeline${cycleQueryStr}` : `/api/timeline${queryStr}`;
      const tzOnlyQueryStr = clientTz ? `?tz=${encodeURIComponent(clientTz)}` : '';

      return {
        queryStr,
        cycleQueryStr,
        convQueryStr,
        activeTimelineUrl,
        tzOnlyQueryStr,
        isCycleActive
      };
    }

    function initTier2VisibilityObserver() {
      if (typeof IntersectionObserver === 'undefined' || isStaticExportMode()) return;
      if (tier2VisibilityObserver && typeof tier2VisibilityObserver.disconnect === 'function') {
        try { tier2VisibilityObserver.disconnect(); } catch (e) {}
      }
      visibleTargetsByKey.clear();
      const targetToKeys = new Map();
      tier2VisibilityObserver = new IntersectionObserver((entries) => {
        for (const entry of entries || []) {
          const keys = targetToKeys.get(entry.target) || [];
          for (const key of keys) {
            let targets = visibleTargetsByKey.get(key);
            if (!targets) {
              targets = new Set();
              visibleTargetsByKey.set(key, targets);
            }
            if (entry.isIntersecting) {
              targets.add(entry.target);
              visibleTier2Keys.add(key);
              if (staleTier2Keys.has(key)) {
                refreshTier2Endpoint(key);
              }
            } else {
              targets.delete(entry.target);
              if (targets.size === 0) {
                visibleTier2Keys.delete(key);
                clearTier2CooldownTimer(key);
              }
            }
          }
        }
      }, { rootMargin: '200px 0px' });

      for (const [key, section] of Object.entries(TIER2_SECTIONS)) {
        const anchorIds = Array.isArray(section.anchorIds) ? section.anchorIds : [];
        for (const anchorId of anchorIds) {
          const el = document.getElementById(anchorId);
          if (!el) continue;
          const target = el.closest ? (el.closest('.card') || el) : el;
          if (!targetToKeys.has(target)) {
            targetToKeys.set(target, []);
            tier2VisibilityObserver.observe(target);
          }
          const keysForTarget = targetToKeys.get(target);
          if (!keysForTarget.includes(key)) {
            keysForTarget.push(key);
          }
        }
      }
    }

    function refreshTier2Endpoint(key) {
      const section = TIER2_SECTIONS[key];
      if (!section || inFlightTier2Keys.has(key) || isStaticExportMode()) {
        return Promise.resolve();
      }
      clearTier2CooldownTimer(key);
      const expectedProject = currentProject;
      const expectedGen = nonSseFetchGeneration;
      const startedSeq = tier2StaleSeq[key] || 0;
      const flightToken = beginTier2Flight(key);
      let wfReqSeq = null;
      if (key === 'workflowRoi') {
        if (workflowRoiAbortController) {
          try { workflowRoiAbortController.abort(); } catch (_) {}
          workflowRoiAbortController = null;
        }
        wfReqSeq = ++workflowRoiReqSeq;
      }
      let succeeded = false;
      const q = buildDashboardQueryParams();
      const url = section.getUrl(q);

      return fetchJson(url)
        .then((data) => {
          if (currentProject !== expectedProject || nonSseFetchGeneration !== expectedGen) {
            return;
          }
          if (wfReqSeq !== null && wfReqSeq !== workflowRoiReqSeq) {
            return;
          }
          succeeded = true;
          lastTier2FetchAt[key] = Date.now();
          if ((tier2StaleSeq[key] || 0) === startedSeq) {
            staleTier2Keys.delete(key);
          }
          section.render(data);
        })
        .catch((err) => {
          if (currentProject !== expectedProject || nonSseFetchGeneration !== expectedGen) {
            return;
          }
          if (wfReqSeq !== null && wfReqSeq !== workflowRoiReqSeq) {
            return;
          }
          staleTier2Keys.add(key);
          if (err && (err.name === 'AbortError' || err.code === 20)) return;
          console.error(`Failed to load ${url}`, err);
        })
        .finally(() => {
          endTier2Flight(key, flightToken);
          if (
            succeeded &&
            currentProject === expectedProject &&
            nonSseFetchGeneration === expectedGen &&
            staleTier2Keys.has(key) &&
            visibleTier2Keys.has(key)
          ) {
            scheduleTier2CooldownFlush(key, Date.now());
          }
        });
    }

    async function fetchJson(url, fetchOpts) {
      const res = await fetch(url, fetchOpts);
      if (res && res.ok === false) {
        throw new Error(`${url}: HTTP ${res.status || 'error'}`);
      }
      if (!res || typeof res.json !== 'function') {
        throw new Error(`${url}: invalid response`);
      }
      return res.json();
    }

    async function fetchDashboardData(options = {}) {
      const isSse = Boolean(options && options.source === 'sse');
      if (isSse && isDashboardFetchInFlight) {
        pendingSseRefresh = true;
        return;
      }

      if (dashboardAbortController) {
        dashboardAbortController.abort();
      }
      if (!isSse) {
        pendingSseRefresh = false;
        nonSseFetchGeneration++;
        staleTier2Keys.clear();
        clearAllTier2CooldownTimers();
      }

      dashboardAbortController = typeof AbortController !== 'undefined' ? new AbortController() : null;
      const signal = dashboardAbortController ? dashboardAbortController.signal : undefined;
      const fetchId = ++activeDashboardFetchId;
      isDashboardFetchInFlight = true;

      if (dbUpdateDebounceTimer) {
        clearTimeout(dbUpdateDebounceTimer);
        dbUpdateDebounceTimer = null;
      }

      try {
        const q = buildDashboardQueryParams();
        const fetchOpts = signal ? { signal } : {};
        const isAbortErr = (err) => Boolean(err && (err.name === 'AbortError' || err.code === 20));
        const isStale = () => Boolean((signal && signal.aborted) || fetchId !== activeDashboardFetchId);

        let summarySetTz = false;
        let timelineResolved = false;

        const tasks = [
          // Tier 1: critical above-the-fold endpoints
          fetchJson(`/api/summary${q.queryStr}`, fetchOpts)
            .then((summaryRes) => {
              if (isStale() || !summaryRes) return;
              const tzEl = document.getElementById('tzLabel');
              if (summaryRes.timezone_label) {
                if (tzEl) {
                  tzEl.textContent = summaryRes.timezone_label;
                }
                summarySetTz = true;
                lastSummaryHasTz = true;
              } else {
                lastSummaryHasTz = false;
              }
              const syncTextEl = document.getElementById('syncText');
              if (summaryFetchFailed) {
                summaryFetchFailed = false;
                if (syncTextEl) {
                  syncTextEl.textContent = 'Live Sync: SSE Active';
                }
              }
              renderKPIs(summaryRes);
              if (summaryRes.quota || summaryRes.quota_summary) {
                renderQuotaSection(summaryRes.quota || summaryRes.quota_summary);
              }
              renderModelsChart(summaryRes.models);
              renderCategoryChart(summaryRes.categories);
              renderPhaseChart(summaryRes.phases);
            })
            .catch((err) => {
              if (isStale() || isAbortErr(err)) return;
              console.error('Failed to load /api/summary', err);
              summaryFetchFailed = true;
              const syncTextEl = document.getElementById('syncText');
              if (syncTextEl) {
                syncTextEl.textContent = 'Live Sync: Summary unavailable (partial view)';
              }
            }),

          fetchJson(q.activeTimelineUrl, fetchOpts)
            .then((timelineActiveRes) => {
              if (isStale()) return;
              if (q.isCycleActive) {
                cycleTimelineData = Array.isArray(timelineActiveRes) ? timelineActiveRes : [];
                cachedCycleProject = currentProject;
              } else {
                allTimelineData = Array.isArray(timelineActiveRes) ? timelineActiveRes : [];
              }
              timelineResolved = true;
              setTimelineRange(currentTimelineDays);
            })
            .catch((err) => {
              if (isStale() || isAbortErr(err)) return;
              console.error(`Failed to load ${q.activeTimelineUrl}`, err);
            }),

          fetchJson(`/api/quota-resets${q.tzOnlyQueryStr}`, fetchOpts)
            .then((resetsRes) => {
              if (isStale()) return;
              if (Array.isArray(resetsRes)) {
                allQuotaResets = resetsRes;
                const activeTimeline = q.isCycleActive ? cycleTimelineData : allTimelineData;
                if (timelineResolved || (Array.isArray(activeTimeline) && activeTimeline.length > 0)) {
                  setTimelineRange(currentTimelineDays);
                }
              }
            })
            .catch((err) => {
              if (isStale() || isAbortErr(err)) return;
              console.error('Failed to load /api/quota-resets', err);
            }),

          fetchJson(`/api/conversations${q.convQueryStr}`, fetchOpts)
            .then((convsRes) => {
              if (isStale() || !convsRes) return;
              renderConversations(convsRes);
            })
            .catch((err) => {
              if (isStale() || isAbortErr(err)) return;
              console.error('Failed to load /api/conversations', err);
            })
        ];

        // Tier 2: below-the-fold endpoints (always on initial/user loads; visible+cooldown gated on SSE)
        const now = Date.now();
        const tier2Order = ['costByProject', 'tools', 'mcp', 'hotFiles', 'activityMatrix', 'workflowRoi'];
        for (const key of tier2Order) {
          const shouldFetch = !isSse || (
            visibleTier2Keys.has(key) &&
            !inFlightTier2Keys.has(key) &&
            (now - (lastTier2FetchAt[key] || 0) >= TIER2_SSE_COOLDOWN_MS)
          );
          if (!shouldFetch) {
            markTier2Stale(key);
            if (isSse && !inFlightTier2Keys.has(key)) {
              scheduleTier2CooldownFlush(key, now);
            }
            continue;
          }
          clearTier2CooldownTimer(key);
          const startedSeq = tier2StaleSeq[key] || 0;
          const flightToken = beginTier2Flight(key);
          let wfReqSeq = null;
          if (key === 'workflowRoi') {
            if (workflowRoiAbortController) {
              try { workflowRoiAbortController.abort(); } catch (_) {}
              workflowRoiAbortController = null;
            }
            wfReqSeq = ++workflowRoiReqSeq;
          }
          const section = TIER2_SECTIONS[key];
          const url = section.getUrl(q);
          tasks.push(
            fetchJson(url, fetchOpts)
              .then((data) => {
                if (isStale()) return;
                if (wfReqSeq !== null && wfReqSeq !== workflowRoiReqSeq) return;
                lastTier2FetchAt[key] = Date.now();
                if ((tier2StaleSeq[key] || 0) === startedSeq) {
                  staleTier2Keys.delete(key);
                }
                if (key === 'activityMatrix') {
                  if (data && data.timezone_abbr) {
                    localTimezoneAbbr = data.timezone_abbr;
                    const tzEl = document.getElementById('tzLabel');
                    if (tzEl && !summarySetTz && !lastSummaryHasTz) {
                      tzEl.textContent = data.timezone_abbr;
                    }
                  }
                  if (data) {
                    cachedActivityMatrix = data;
                    renderHeatmapAllViews(data);
                  }
                } else {
                  section.render(data);
                }
              })
              .catch((err) => {
                if (isStale() || isAbortErr(err)) return;
                if (wfReqSeq !== null && wfReqSeq !== workflowRoiReqSeq) return;
                staleTier2Keys.add(key);
                console.error(`Failed to load ${url.split('?')[0]}`, err);
              })
              .finally(() => {
                endTier2Flight(key, flightToken);
              })
          );
        }

        await Promise.allSettled(tasks);
      } catch (err) {
        if (err && (err.name === 'AbortError' || err.code === 20 || (signal && signal.aborted))) {
          return;
        }
        console.error("Failed to load dashboard data", err);
      } finally {
        if (fetchId === activeDashboardFetchId) {
          isDashboardFetchInFlight = false;
          if (dashboardAbortController && dashboardAbortController.signal === signal) {
            dashboardAbortController = null;
          }
          if (pendingSseRefresh && !(signal && signal.aborted)) {
            pendingSseRefresh = false;
            fetchDashboardData({ source: 'sse' });
          }
        }
      }
    }

    function renderQuotaSection(quota) {
      if (!quota) return;
      updateWeeklyQuotaCapacity(quota);
      const buckets = quota.buckets || quota;
      const gw = buckets['gemini-weekly'] || quota['gemini-weekly'] || quota.gemini_weekly;
      const g5 = buckets['gemini-5h'] || quota['gemini-5h'] || quota.gemini_5h;
      const pw = buckets['3p-weekly'] || quota['3p-weekly'] || quota.threep_weekly;
      const p5 = buckets['3p-5h'] || quota['3p-5h'] || quota.threep_5h;

      const renderBucket = (bucket, prefixId, defaultCap, fallbackRem, fallbackCd) => {
        if (!bucket) return;
        const rawRem = bucket.quota_remaining_pct != null
          ? bucket.quota_remaining_pct
          : (bucket.remaining_pct != null
              ? bucket.remaining_pct
              : (bucket.remaining_fraction != null ? bucket.remaining_fraction * 100 : 100));
        const rem = fallbackRem != null && bucket.quota_remaining_pct == null && bucket.remaining_pct == null && bucket.remaining_fraction == null
          ? fallbackRem
          : rawRem;
        const cap = bucket.calibrated_capacity || defaultCap;
        const cd = bucket.reset_countdown || fallbackCd || '';
        const isExpired = Boolean(bucket.is_expired);
        const estRem = bucket.estimated_remaining_pct;

        const elRem = document.getElementById(`${prefixId}Rem`);
        const elBar = document.getElementById(`${prefixId}Bar`);
        const elReset = document.getElementById(`${prefixId}Reset`);
        const elCap = document.getElementById(`${prefixId}Cap`);

        if (isExpired) {
          if (estRem != null && !isNaN(Number(estRem))) {
            if (elRem) elRem.textContent = `~${Number(estRem).toFixed(1)}% est.`;
            if (elBar) elBar.style.width = `${Math.min(Math.max(0, 100 - Number(estRem)), 100)}%`;
          } else {
            if (elRem) elRem.textContent = `${Number(rem).toFixed(1)}% rem (stale)`;
            if (elBar) elBar.style.width = `${Math.min(Math.max(0, 100 - rem), 100)}%`;
          }
          if (elReset) elReset.textContent = 'Reset: Expired (stale)';
        } else {
          if (elRem) elRem.textContent = `${Number(rem).toFixed(1)}% rem`;
          if (elBar) elBar.style.width = `${Math.min(Math.max(0, 100 - rem), 100)}%`;
          if (elReset) elReset.textContent = cd ? `Reset: ${cd}` : 'Reset: --';
        }
        if (elCap) elCap.textContent = `Cap: $${Number(cap).toFixed(2)}`;
      };

      renderBucket(gw, 'quotaGeminiWeekly', quota.calibrated_weekly_capacity || 672.0, null, quota.weekly_reset_countdown);
      renderBucket(g5, 'quotaGemini5h', quota.calibrated_5h_capacity || 236.7, null, quota.five_hour_reset_countdown);
      renderBucket(pw, 'quota3pWeekly', 200.0, null, '');
      renderBucket(p5, 'quota3p5h', 70.0, null, '');

      // Pacing and projection calculation
      const weeklyPacing = quota.weekly_pacing || (gw && gw.pacing) || (pw && pw.pacing) || null;
      const fiveHourPacing = quota.five_hour_pacing || (g5 && g5.pacing) || (p5 && p5.pacing) || null;

      const projWkPct = quota.projected_weekly_pct != null
        ? quota.projected_weekly_pct
        : (weeklyPacing && weeklyPacing.projected_pct != null ? weeklyPacing.projected_pct : null);

      const projWkCost = quota.projected_weekly_cost != null
        ? quota.projected_weekly_cost
        : (weeklyPacing && weeklyPacing.projected_cost != null ? weeklyPacing.projected_cost : null);

      const weeklyExpired = Boolean(quota.weekly_is_expired || (gw && gw.is_expired));

      // Determine calibration state defensively
      const isCalibrating = weeklyExpired || (
        (weeklyPacing && weeklyPacing.is_calibrating != null)
          ? Boolean(weeklyPacing.is_calibrating)
          : (quota.is_calibrating != null
              ? Boolean(quota.is_calibrating)
              : (projWkPct == null || isNaN(Number(projWkPct))))
      );

      // Determine pacing status: prefer explicit status; if absent, infer from projected %
      let rawStatus = quota.pacing_status || (weeklyPacing && weeklyPacing.status) || null;
      if (!rawStatus) {
        if (isCalibrating || projWkPct == null || isNaN(Number(projWkPct))) {
          rawStatus = 'calibrating';
        } else {
          const p = Number(projWkPct);
          if (p <= 80.0) rawStatus = 'on_track';
          else if (p <= 100.0) rawStatus = 'moderate';
          else rawStatus = 'exceeding';
        }
      }

      const statusKey = isCalibrating ? 'calibrating' : String(rawStatus || 'calibrating').toLowerCase().replace(/[-\s]/g, '_');

      const proj5hPct = quota.projected_5h_pct != null
        ? quota.projected_5h_pct
        : (fiveHourPacing && fiveHourPacing.projected_pct != null ? fiveHourPacing.projected_pct : null);

      const is5hCalibrating = (fiveHourPacing && fiveHourPacing.is_calibrating != null)
        ? Boolean(fiveHourPacing.is_calibrating)
        : (quota.is_5h_calibrating != null ? Boolean(quota.is_5h_calibrating) : false);

      const elSessWk = document.getElementById('sessionQuotaImpactWk');
      const elSess5h = document.getElementById('sessionQuotaImpact5h');
      const elBadge = document.getElementById('pacingBadge');

      if (elSessWk) {
        if (isCalibrating || projWkPct == null || isNaN(Number(projWkPct))) {
          elSessWk.textContent = 'Calibrating...';
        } else {
          const costStr = (projWkCost != null && !isNaN(Number(projWkCost)))
            ? ` (~$${Math.round(Number(projWkCost)).toLocaleString()})`
            : '';
          elSessWk.textContent = `~${Number(projWkPct).toFixed(1)}% projected${costStr}`;
        }
      }

      if (elBadge) {
        let badgeLabel = 'Calibrating';
        let badgeClass = 'px-2 py-0.5 rounded text-[11px] font-medium bg-cyan-950/60 text-cyan-300 border border-cyan-500/30';

        if (statusKey === 'on_track') {
          badgeLabel = 'On Track';
          badgeClass = 'px-2 py-0.5 rounded text-[11px] font-medium bg-emerald-950/60 text-emerald-300 border border-emerald-500/30';
        } else if (statusKey === 'moderate' || statusKey === 'near_limit') {
          badgeLabel = 'Near Limit';
          badgeClass = 'px-2 py-0.5 rounded text-[11px] font-medium bg-amber-950/60 text-amber-300 border border-amber-500/30';
        } else if (statusKey === 'exceeding' || statusKey === 'pacing_alert' || statusKey === 'alert') {
          badgeLabel = 'Pacing Alert';
          badgeClass = 'px-2 py-0.5 rounded text-[11px] font-medium bg-rose-950/60 text-rose-300 border border-rose-500/30';
        } else {
          badgeLabel = 'Calibrating';
          badgeClass = 'px-2 py-0.5 rounded text-[11px] font-medium bg-cyan-950/60 text-cyan-300 border border-cyan-500/30';
        }
        elBadge.textContent = badgeLabel;
        elBadge.className = badgeClass;
      }

      if (elSess5h) {
        if (is5hCalibrating) {
          elSess5h.textContent = 'Calibrating...';
        } else if (proj5hPct != null && !isNaN(Number(proj5hPct))) {
          elSess5h.textContent = `~${Number(proj5hPct).toFixed(1)}% projected`;
        } else {
          elSess5h.textContent = '--% projected';
        }
      }

      // Explanatory tooltip on hover explaining calculation details
      const banner = document.getElementById('sessionQuotaImpactBanner');
      if (banner || elSessWk) {
        let tooltip = 'End-of-Week Quota Projection & Cycle Pacing:\nProjected consumption based on elapsed cycle velocity and calibrated compute capacity.';
        if (weeklyPacing) {
          const elapsedHoursStr = (weeklyPacing.elapsed_hours != null && !isNaN(Number(weeklyPacing.elapsed_hours))) ? `${Number(weeklyPacing.elapsed_hours).toFixed(1)}h` : '--';
          const remainingHoursStr = (weeklyPacing.remaining_hours != null && !isNaN(Number(weeklyPacing.remaining_hours))) ? `${Number(weeklyPacing.remaining_hours).toFixed(1)}h` : '--';
          const rate = (weeklyPacing.burn_rate_pct_per_hour != null && !isNaN(Number(weeklyPacing.burn_rate_pct_per_hour))) ? `${Number(weeklyPacing.burn_rate_pct_per_hour).toFixed(3)}%/h` : '--';
          const used = (weeklyPacing.used_pct != null && !isNaN(Number(weeklyPacing.used_pct))) ? `${Number(weeklyPacing.used_pct).toFixed(1)}%` : '--';
          const proj = (weeklyPacing.projected_pct != null && !isNaN(Number(weeklyPacing.projected_pct))) ? `~${Number(weeklyPacing.projected_pct).toFixed(1)}%` : '--';
          const cost = (weeklyPacing.projected_cost != null && !isNaN(Number(weeklyPacing.projected_cost))) ? `~$${Math.round(Number(weeklyPacing.projected_cost)).toLocaleString()}` : '--';

          const isActivityWeighted = weeklyPacing.weighting_mode === 'activity_weighted' && weeklyPacing.elapsed_activity_pct != null && !isNaN(Number(weeklyPacing.elapsed_activity_pct));
          const elapsedCycleStr = isActivityWeighted
            ? `• Elapsed Cycle: ${elapsedHoursStr} (${Number(weeklyPacing.elapsed_activity_pct).toFixed(1)}% of weekly activity) | Remaining: ${remainingHoursStr}`
            : `• Elapsed Cycle: ${elapsedHoursStr} | Remaining: ${remainingHoursStr}`;

          let projStr = `• Projected End-of-Week: ${proj} (${cost})`;
          if (isActivityWeighted && weeklyPacing.linear_projected_pct != null && !isNaN(Number(weeklyPacing.linear_projected_pct))) {
            projStr = `• Projected End-of-Week: ${proj} (${cost}) [vs ~${Number(weeklyPacing.linear_projected_pct).toFixed(1)}% unweighted linear]`;
          }

          const modelStr = isActivityWeighted
            ? '• Pacing Model: 24x7 Activity Matrix Weighted'
            : '• Pacing Model: Linear Wall-Clock';

          tooltip = `Weekly Pacing Calculation:\n${elapsedCycleStr}\n• Current Used: ${used}\n• Velocity / Burn Rate: ${rate}\n${projStr}\n${modelStr}`;
          if (weeklyPacing.hours_until_exhaustion != null && !isNaN(Number(weeklyPacing.hours_until_exhaustion))) {
            const hrs = Number(weeklyPacing.hours_until_exhaustion);
            const timeStr = hrs >= 24
              ? `~${(hrs / 24).toFixed(1)} days (~${hrs.toFixed(1)}h)`
              : `~${hrs.toFixed(1)}h`;
            tooltip += `\n• Exhaustion Risk: 100% quota reached in ${timeStr}`;
          }
          if (isCalibrating || weeklyPacing.is_calibrating) {
            tooltip += '\n• Early-Cycle Guard: Trajectory calibrating during initial cycle window';
          }
        } else if (projWkPct != null && !isNaN(Number(projWkPct))) {
          const cost = (projWkCost != null && !isNaN(Number(projWkCost))) ? ` (~$${Math.round(Number(projWkCost)).toLocaleString()})` : '';
          tooltip = `Weekly Pacing Calculation:\n• Projected End-of-Week: ~${Number(projWkPct).toFixed(1)}%${cost}`;
        }
        if (proj5hPct != null && !isNaN(Number(proj5hPct)) && !is5hCalibrating) {
          tooltip += `\n\n5-Hour Cycle Pace: ~${Number(proj5hPct).toFixed(1)}% projected`;
        }
        if (banner) banner.title = tooltip;
        if (elSessWk) elSessWk.title = tooltip;
      }
    }

    function renderKPIs(data) {
      document.getElementById('kpiTokens').textContent = formatTokens(data.total_tokens);
      document.getElementById('kpiChars').textContent = (data.total_chars || 0).toLocaleString() + ' chars';
      document.getElementById('kpiConvs').textContent = (data.total_convs || 0).toLocaleString();
      const elDateRange = document.getElementById('kpiDateRange');
      if (elDateRange) {
        if (data.subagent_convs > 0) {
          elDateRange.textContent = `${(data.root_convs || 0).toLocaleString()} campaigns · ${(data.subagent_convs || 0).toLocaleString()} sub-agents`;
        } else {
          elDateRange.textContent = (typeof currentProject !== 'undefined' && currentProject && currentProject !== 'all') ? currentProject : 'Across all repos';
        }
      }
      document.getElementById('kpiSteps').textContent = (data.total_steps || 0).toLocaleString();
      document.getElementById('kpiAvgSteps').textContent = data.avg_steps + ' avg/session';
      document.getElementById('kpiTools').textContent = (data.total_tools || 0).toLocaleString();
      
      const agentWork = data.total_agent_work || 0;
      const pairingWork = data.total_pairing_work || 0;
      const wallSpan = data.total_duration || 0;
      
      document.getElementById('kpiDuration').textContent = formatDuration(agentWork);
      document.getElementById('kpiPairingSub').textContent = `~${formatDuration(pairingWork)} pairing • ${formatDuration(wallSpan)} span`;
      
      const cardEl = document.getElementById('cardActiveTime');
      if (cardEl) {
        cardEl.title = `Agent Execution Time: ${formatDuration(agentWork)} (pure active LLM reasoning & tool runs across root + fleet).\nInter-Turn Human Pairing Time: ${formatDuration(pairingWork)} (reading/thinking/writing, capped at 15m AFK).\nTotal Wall-Clock Span: ${formatDuration(wallSpan)} (across all open sessions).`;
      }
      
      document.getElementById('kpiCost').textContent = '$' + (data.total_billed_cost || 0).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
      document.getElementById('kpiBilledTokens').textContent = `~${formatTokens(data.total_billed_input_tokens)} in / ${formatTokens(data.total_billed_output_tokens)} out`;

      const cacheHitRate = Number(data.cache_hit_rate || 0);
      const cacheSavings = Number(data.total_cache_savings_cost || 0);
      const cacheSavingsStr = cacheSavings.toFixed(2);
      const billedInTokens = Number(data.total_billed_input_tokens || 0);
      const cachedReadTokens = Number(data.total_cache_read_tokens || 0);
      const cacheableBilledInTokens = Number(
        data.cacheable_billed_input_tokens !== undefined
          ? data.cacheable_billed_input_tokens
          : billedInTokens
      );
      const cacheableCachedTokens = Number(
        data.cacheable_cache_read_tokens !== undefined
          ? data.cacheable_cache_read_tokens
          : cachedReadTokens
      );

      const elKpiCacheSavings = document.getElementById('kpiCacheSavings');
      if (elKpiCacheSavings) {
        elKpiCacheSavings.textContent = cacheableBilledInTokens > 0
          ? `${cacheHitRate.toFixed(1)}% cached · $${cacheSavingsStr} saved`
          : (billedInTokens > 0 ? 'No cacheable input yet' : 'No cached input yet');
      }
      const cardApiValue = document.getElementById('cardApiValue');
      if (cardApiValue) {
        const baseApiTooltip = 'Calculated as the multi-turn cumulative context cost (with implicit KV cache-read discounts on Gemini 4) across Gemini 4 Carbon/Argon ($2-$4/M in, $10-$20/M out), Neon ($3/M in, $15/M out), Hydrogen/Helium ($1.50/M in, $7.50/M out), Pro ($1.25-$2.50/M), Flash ($0.075-$0.15/M), and 3P models.';
        cardApiValue.title = cacheableBilledInTokens > 0
          ? `${baseApiTooltip}\nPrompt Cache Savings: ${cacheHitRate.toFixed(1)}% cached (${formatTokens(cacheableCachedTokens)} / ${formatTokens(cacheableBilledInTokens)} cacheable in) saving $${cacheSavingsStr}.`
          : baseApiTooltip;
      }

      // 1b. Developer Velocity Strip
      const elAutonomy = document.getElementById('kpiAutonomy');
      if (elAutonomy) elAutonomy.textContent = `${data.autonomy_multiplier || 1}x`;
      const elAutonomySub = document.getElementById('kpiAutonomySub');
      if (elAutonomySub) elAutonomySub.textContent = `${(data.total_tools || 0).toLocaleString()} ops / ${(data.total_prompts || 0).toLocaleString()} prompts`;
      const cardAutonomy = document.getElementById('cardAutonomy');
      if (cardAutonomy) {
        const tools = (data.total_tools || 0).toLocaleString();
        const prompts = (data.total_prompts || 0).toLocaleString();
        const multiplier = data.autonomy_multiplier || 1;
        cardAutonomy.title = `Autonomous leverage ratio: ${multiplier}x\nAverage of ${tools} automated operations executed across ${prompts} human prompts.\nHigher ratios represent deeper autonomous execution per instruction.`;
      }

      const elThinking = document.getElementById('kpiThinking');
      if (elThinking) elThinking.textContent = formatTokens(data.total_thinking || 0);
      const cardThinking = document.getElementById('cardThinking');
      if (cardThinking) {
        const thinkingTokens = (data.total_thinking || 0).toLocaleString();
        cardThinking.title = `Internal chain-of-thought volume: ${thinkingTokens} thinking tokens.\nGenerated during deep reasoning and deliberative planning phases before producing visible responses.`;
      }

      const elCodeLines = document.getElementById('kpiCodeLines');
      if (elCodeLines) elCodeLines.textContent = (data.total_code_lines || 0).toLocaleString();
      const elCodeSub = document.getElementById('kpiCodeSub');
      if (elCodeSub) elCodeSub.textContent = `+${(data.lines_written || 0).toLocaleString()} / ~${(data.lines_edited || 0).toLocaleString()}`;
      const cardCodeLines = document.getElementById('cardCodeLines');
      if (cardCodeLines) {
        const total = (data.total_code_lines || 0).toLocaleString();
        const written = (data.lines_written || 0).toLocaleString();
        const edited = (data.lines_edited || 0).toLocaleString();
        cardCodeLines.title = `Total code authored: ${total} lines\n• +${written} new lines written to created files (write_file, write_to_file)\n• ~${edited} modified lines replaced in existing files (edit_file, replace_file_content)`;
      }

      const elTimeSaved = document.getElementById('kpiTimeSaved');
      if (elTimeSaved) elTimeSaved.textContent = `~${(data.saved_hours || 0).toLocaleString()}h`;
      const cardTimeSaved = document.getElementById('cardTimeSaved');
      if (cardTimeSaved) {
        if (data.saved_reads != null) {
          const reads = (data.saved_reads || 0).toLocaleString();
          const cmds = (data.saved_cmds || 0).toLocaleString();
          const edits = (data.saved_edits || 0).toLocaleString();
          const hours = (data.saved_hours || 0).toLocaleString();
          cardTimeSaved.title = `Calculated from automated developer actions (~${hours}h saved):\n• ${reads} file reads/searches (30s each)\n• ${cmds} command executions (45s each)\n• ${edits} code edits/writes (120s each)`;
        } else {
          cardTimeSaved.title = `Calculated from automated developer actions: 30s per file read/search (read_file, view_file, grep_search, find_by_name, list_dir), 45s per command execution (run_command), and 120s per code write/edit (write_file, edit_file, write_to_file, replace_file_content).`;
        }
      }

      const elForceMultiplier = document.getElementById('kpiForceMultiplier');
      if (elForceMultiplier) elForceMultiplier.textContent = `${data.force_multiplier || 1}x`;

      const savedSec = data.saved_seconds != null ? data.saved_seconds : ((data.saved_hours || 0) * 3600);
      const savedHours = data.saved_hours != null ? data.saved_hours : Math.round(savedSec / 3600);
      const effectiveSec = pairingWork > 0
        ? (pairingWork + agentWork + savedSec)
        : (agentWork > 0 ? (agentWork + savedSec) : 0);
      const effectiveHours = data.effective_output_hours != null
        ? data.effective_output_hours
        : (effectiveSec / 3600);
      const denomWork = pairingWork > 0 ? pairingWork : agentWork;
      const displayHours = effectiveHours > 0 ? effectiveHours : (effectiveSec / 3600);

      const elForceMultiplierSub = document.getElementById('kpiForceMultiplierSub');
      if (elForceMultiplierSub) {
        if ((effectiveHours > 0 || effectiveSec > 0) && pairingWork > 0) {
          elForceMultiplierSub.textContent = `~${displayHours.toFixed(1)}h output / ${formatDuration(pairingWork)}`;
        } else if ((effectiveHours > 0 || effectiveSec > 0) && agentWork > 0) {
          elForceMultiplierSub.textContent = `~${displayHours.toFixed(1)}h output / ${formatDuration(agentWork)}`;
        } else {
          elForceMultiplierSub.textContent = 'Effective output';
        }
      }

      const elForceMultiplier30d = document.getElementById('kpiForceMultiplier30d');
      if (elForceMultiplier30d) {
        if (data.force_multiplier_30d != null) {
          const fm30 = Number(data.force_multiplier_30d).toFixed(1);
          const agRatio = data.agent_ratio_all_time != null ? Number(data.agent_ratio_all_time).toFixed(1) : '0.0';
          const svRatio = data.saved_ratio_all_time != null ? Number(data.saved_ratio_all_time).toFixed(1) : '0.0';
          elForceMultiplier30d.textContent = `30d: ${fm30}x · Agent ${agRatio}x · Saved ${svRatio}x`;
          elForceMultiplier30d.className = 'text-[10px] text-slate-400 mt-0.5';
        } else {
          elForceMultiplier30d.textContent = '';
          elForceMultiplier30d.className = 'text-[10px] text-slate-400 mt-0.5 hidden';
        }
      }

      const cardForceMultiplier = document.getElementById('cardForceMultiplier');
      if (cardForceMultiplier) {
        const agentDur = formatDuration(agentWork);
        const pairingDur = formatDuration(pairingWork);
        const speedUpRatio = denomWork > 0 ? Math.max(0, (effectiveSec - denomWork) / denomWork).toFixed(1) : '0.0';
        const agSplitLine = (data.agent_ratio_all_time != null || data.saved_ratio_all_time != null)
          ? `\n• Split: Agent ${Number(data.agent_ratio_all_time || 0).toFixed(1)}x / Saved ${Number(data.saved_ratio_all_time || 0).toFixed(1)}x`
          : '';
        cardForceMultiplier.title = `Pairing Force Multiplier: ${data.force_multiplier || 1}x\n` +
          `Formula: (Human Pairing + Agent Work + Dev Time Saved) / Human Pairing (capped at 15m AFK)\n` +
          `• Effective Engineering Output: ~${effectiveHours.toFixed(1)}h\n` +
          `• Human Pairing Time: ${pairingDur} (reading/thinking/writing)\n` +
          `• Agent Work Time: ${agentDur} (fleet execution)\n` +
          `• Equivalent Dev Time Saved: ~${savedHours}h (automated actions)\n` +
          `• Direct speed-up ratio: +${speedUpRatio}x speed-up vs manual${agSplitLine}`;
      }

      if (data.hourly_series && Array.isArray(data.hourly_series)) {
        allHourlySeries = data.hourly_series;
      }

      // Context Hygiene Diagnostics
      const elReReadRate = document.getElementById('diagReReadRate');
      if (elReReadRate) elReReadRate.textContent = `${data.re_read_rate || 0}%`;
      const elReReadBar = document.getElementById('diagReReadBar');
      if (elReReadBar) elReReadBar.style.width = `${Math.min(data.re_read_rate || 0, 100)}%`;
      const elReReadCount = document.getElementById('diagReReadCount');
      if (elReReadCount) elReReadCount.textContent = `${(data.total_re_reads || 0).toLocaleString()} repeated views`;
      const elReReadWaste = document.getElementById('diagReReadWaste');
      if (elReReadWaste) elReReadWaste.textContent = `~${formatTokens(data.re_read_waste_tokens || 0)} waste`;
      const cardDiagReRead = document.getElementById('cardDiagReRead');
      if (cardDiagReRead) {
        const rate = data.re_read_rate || 0;
        const count = (data.total_re_reads || 0).toLocaleString();
        const waste = formatTokens(data.re_read_waste_tokens || 0);
        cardDiagReRead.title = `File re-read health: ${rate}% re-read rate\n${count} repeated views of previously inspected files in the same session.\nEstimated context waste: ~${waste} tokens (~750 tok/re-read).`;
      }

      const elResilienceRate = document.getElementById('diagResilienceRate');
      if (elResilienceRate) elResilienceRate.textContent = `${data.resilience_rate || 100}%`;
      const elResilienceBar = document.getElementById('diagResilienceBar');
      if (elResilienceBar) elResilienceBar.style.width = `${Math.min(data.resilience_rate || 100, 100)}%`;
      const elErrorCount = document.getElementById('diagErrorCount');
      if (elErrorCount) elErrorCount.textContent = `${(data.failed_tool_calls || 0).toLocaleString()} errors resolved`;
      const elCmdPassRow = document.getElementById('diagCmdPassRow');
      const hasCmdPass = data.cmd_pass_rate != null;
      const hasVerifyPass = data.verify_pass_rate != null;
      if (elCmdPassRow) {
        if (hasCmdPass || hasVerifyPass) {
          const cmdText = hasCmdPass ? `Cmd Pass: ${Number(data.cmd_pass_rate).toFixed(1)}%` : 'Cmd Pass: —';
          const verifyText = hasVerifyPass ? `Verify: ${Number(data.verify_pass_rate).toFixed(1)}%` : 'Verify: —';
          elCmdPassRow.textContent = `${cmdText} · ${verifyText}`;
          elCmdPassRow.className = 'text-[10px] text-gray-400 mt-1 flex justify-between font-mono';
        } else {
          elCmdPassRow.textContent = '';
          elCmdPassRow.className = 'text-[10px] text-gray-400 mt-1 flex justify-between font-mono hidden';
        }
      }
      const cardDiagResilience = document.getElementById('cardDiagResilience');
      if (cardDiagResilience) {
        const rate = data.resilience_rate || 100;
        const fails = (data.failed_tool_calls || 0).toLocaleString();
        const tools = (data.total_tools || 0).toLocaleString();
        let titleText = `Tool execution resilience: ${rate}% first-attempt success\n${fails} errors recovered across ${tools} total tool calls.\nMeasures autonomous self-correction without human intervention.`;
        if (hasCmdPass || hasVerifyPass) {
          const fpvText = data.first_pass_verify_rate != null ? `${Number(data.first_pass_verify_rate).toFixed(1)}%` : '—';
          titleText += `\nCommands: ${data.cmd_total || 0} resolved (${data.cmd_failed || 0} failed)`;
          titleText += `\nVerification: ${data.verify_passed || 0}/${data.verify_total || 0} passed (First-pass: ${fpvText})`;
        }
        cardDiagResilience.title = titleText;
      }

      const elDiagCacheRate = document.getElementById('diagCacheRate');
      if (elDiagCacheRate) elDiagCacheRate.textContent = `${cacheHitRate.toFixed(1)}%`;
      const elDiagCacheBar = document.getElementById('diagCacheBar');
      if (elDiagCacheBar) elDiagCacheBar.style.width = `${Math.min(100, Math.max(0, cacheHitRate))}%`;
      const elDiagCacheTokens = document.getElementById('diagCacheTokens');
      if (elDiagCacheTokens) elDiagCacheTokens.textContent = `${formatTokens(cacheableCachedTokens)} / ${formatTokens(cacheableBilledInTokens)} in`;
      const elDiagCacheSavings = document.getElementById('diagCacheSavings');
      if (elDiagCacheSavings) elDiagCacheSavings.textContent = `$${cacheSavingsStr} saved`;
      const cardDiagCacheRate = document.getElementById('cardDiagCacheRate');
      if (cardDiagCacheRate) {
        cardDiagCacheRate.title = `Prompt KV cache hit rate: ${cacheHitRate.toFixed(1)}%\n${formatTokens(cacheableCachedTokens)} cached out of ${formatTokens(cacheableBilledInTokens)} cache-eligible input tokens.\nEstimated cache savings: $${cacheSavingsStr}.`;
      }

      // Bloat Table
      const bloatTbody = document.getElementById('bloatTableBody');
      if (bloatTbody && data.bloat_steps) {
        bloatTbody.innerHTML = '';
        const phaseBadges = {
          'discovery': 'bg-amber-500/10 text-amber-400 border-amber-500/20',
          'reasoning': 'bg-indigo-500/10 text-indigo-400 border-indigo-500/20',
          'execution': 'bg-emerald-500/10 text-emerald-400 border-emerald-500/20',
          'verification': 'bg-purple-500/10 text-purple-400 border-purple-500/20'
        };
        for (const b of data.bloat_steps) {
          const tr = document.createElement('tr');
          tr.className = 'hover:bg-dark-800/60 transition';
          const p = (b.phase || 'other').toLowerCase();
          const badgeCls = phaseBadges[p] || 'bg-gray-500/10 text-gray-400 border-gray-500/20';
          const safePhase = escapeModelText(b.phase || '');
          const safeDetail = escapeModelText(b.detail || '');
          tr.innerHTML = `
            <td class="py-1.5 px-2 font-mono text-[10px] text-gray-400">#${b.step_index}</td>
            <td class="py-1.5 px-2"><span class="px-1.5 py-0.5 rounded text-[9px] uppercase font-semibold border ${badgeCls}">${safePhase}</span></td>
            <td class="py-1.5 px-2 text-right font-mono font-bold text-rose-400 text-[11px]">${formatTokens(b.est_tokens)}</td>
            <td class="py-1.5 px-2 text-[10px] text-gray-300 max-w-[120px] truncate" title="${safeDetail}">${safeDetail || '--'}</td>
          `;
          bloatTbody.appendChild(tr);
        }
      }
    }

    function formatLocalDateKey(dateObj) {
      if (!dateObj) return '';
      if (typeof dateObj === 'number') {
        dateObj = new Date(dateObj);
      } else if (typeof dateObj === 'string') {
        if (/^\d{4}-\d{2}-\d{2}$/.test(dateObj)) return dateObj;
        const parsed = new Date(dateObj);
        if (isNaN(parsed.getTime())) return dateObj.substring(0, 10);
        dateObj = parsed;
      }
      if (!dateObj || typeof dateObj.getFullYear !== 'function' || isNaN(dateObj.getTime())) {
        return '';
      }
      const y = dateObj.getFullYear();
      const m = String(dateObj.getMonth() + 1).padStart(2, '0');
      const d = String(dateObj.getDate()).padStart(2, '0');
      return `${y}-${m}-${d}`;
    }

    function computeQuantileThresholds(values) {
      if (!values || !Array.isArray(values)) {
        return {
          cutoffs: [0, 0, 0, 0, 0, 0, 0],
          min: 0,
          max: 0,
          p50: 0,
          count: 0
        };
      }

      const valid = [];
      for (let i = 0; i < values.length; i++) {
        const v = Number(values[i]);
        if (Number.isFinite(v) && v > 0) {
          valid.push(v);
        }
      }

      if (valid.length === 0) {
        return {
          cutoffs: [0, 0, 0, 0, 0, 0, 0],
          min: 0,
          max: 0,
          p50: 0,
          count: 0
        };
      }

      valid.sort((a, b) => a - b);
      const n = valid.length;
      const minVal = valid[0];
      const maxVal = valid[n - 1];

      function getPercentile(p) {
        if (n === 1) return valid[0];
        const index = (n - 1) * p;
        const lower = Math.floor(index);
        const upper = Math.ceil(index);
        const fraction = index - lower;
        if (lower === upper) {
          return valid[lower];
        }
        return valid[lower] + fraction * (valid[upper] - valid[lower]);
      }

      const QUANTILE_STOPS = [0.2, 0.4, 0.6, 0.75, 0.85, 0.93, 0.98];
      const cutoffs = QUANTILE_STOPS.map(p => getPercentile(p));
      const p50 = getPercentile(0.5);

      return {
        cutoffs,
        min: minVal,
        max: maxVal,
        p50,
        count: n
      };
    }

    function formatLegendVal(v) {
      if (v === undefined || v === null || isNaN(v)) return '0';
      if (v >= 1000000) return (v / 1000000).toFixed(1) + 'M';
      if (v >= 10000) return (v / 1000).toFixed(1) + 'k';
      if (v % 1 !== 0) return Number(v.toFixed(1)).toString();
      return Math.round(v).toLocaleString();
    }

    function updateHeatmapLegend(thresholds, unitLabel) {
      const unit = unitLabel || 'ops';
      const summaryEl = document.getElementById('ghScaleSummary');
      const legendEl = document.getElementById('ghColorLegend');

      const hasActivity = thresholds && thresholds.count > 0;
      const hasDynamicScale = hasActivity && thresholds.min < thresholds.max;

      if (summaryEl) {
        if (hasActivity) {
          const fmtP50 = formatLegendVal(thresholds.p50);
          const fmtMax = formatLegendVal(thresholds.max);
          summaryEl.textContent = `P50: ${fmtP50} · Max: ${fmtMax} ${unit}`;
        } else {
          summaryEl.textContent = 'No activity';
        }
      }

      if (legendEl) {
        const swatches = (typeof legendEl.querySelectorAll === 'function')
          ? legendEl.querySelectorAll('[data-level]')
          : (legendEl.children || []);

        const cutoffs = (thresholds && thresholds.cutoffs) || [0, 0, 0, 0, 0, 0, 0];
        const t = DEFAULT_HEATMAP_THRESHOLDS;
        const titles = {
          lvl0: `0 ${unit}`,
          lvl1: hasDynamicScale ? `≤ ${formatLegendVal(cutoffs[0])} ${unit} (P20)` : `≤ ${formatLegendVal(t[0])} ${unit}`,
          lvl2: hasDynamicScale ? `${formatLegendVal(cutoffs[0])} – ${formatLegendVal(cutoffs[1])} ${unit} (P40)` : `${t[0] + 1} – ${formatLegendVal(t[1])} ${unit}`,
          lvl3: hasDynamicScale ? `${formatLegendVal(cutoffs[1])} – ${formatLegendVal(cutoffs[2])} ${unit} (P60)` : `${t[1] + 1} – ${formatLegendVal(t[2])} ${unit}`,
          lvl4: hasDynamicScale ? `${formatLegendVal(cutoffs[2])} – ${formatLegendVal(cutoffs[3])} ${unit} (P75)` : `${t[2] + 1} – ${formatLegendVal(t[3])} ${unit}`,
          lvl5: hasDynamicScale ? `${formatLegendVal(cutoffs[3])} – ${formatLegendVal(cutoffs[4])} ${unit} (P85)` : `${t[3] + 1} – ${formatLegendVal(t[4])} ${unit}`,
          lvl6: hasDynamicScale ? `${formatLegendVal(cutoffs[4])} – ${formatLegendVal(cutoffs[5])} ${unit} (P93)` : `${t[4] + 1} – ${formatLegendVal(t[5])} ${unit}`,
          lvl7: hasDynamicScale ? `${formatLegendVal(cutoffs[5])} – ${formatLegendVal(cutoffs[6])} ${unit} (P98)` : `${t[5] + 1} – ${formatLegendVal(t[6])} ${unit}`,
          lvl8: hasDynamicScale ? `> ${formatLegendVal(cutoffs[6])} ${unit} (Top 2%)` : `> ${formatLegendVal(t[6])} ${unit}`
        };

        if (swatches && swatches.length) {
          for (let i = 0; i < swatches.length; i++) {
            const swatch = swatches[i];
            const lvl = (swatch.getAttribute && swatch.getAttribute('data-level')) || (swatch.dataset && swatch.dataset.level);
            if (lvl && titles[lvl] !== undefined) {
              swatch.title = titles[lvl];
            }
          }
        }
      }
    }

    function getCommitColor(steps, thresholds) {
      if (!steps || steps <= 0) return COLOR_PALETTE.lvl0;

      if (
        thresholds &&
        thresholds.count > 0 &&
        thresholds.min < thresholds.max &&
        Array.isArray(thresholds.cutoffs) &&
        thresholds.cutoffs.length === 7
      ) {
        const cutoffs = thresholds.cutoffs;
        if (steps <= cutoffs[0]) return COLOR_PALETTE.lvl1;
        if (steps <= cutoffs[1]) return COLOR_PALETTE.lvl2;
        if (steps <= cutoffs[2]) return COLOR_PALETTE.lvl3;
        if (steps <= cutoffs[3]) return COLOR_PALETTE.lvl4;
        if (steps <= cutoffs[4]) return COLOR_PALETTE.lvl5;
        if (steps <= cutoffs[5]) return COLOR_PALETTE.lvl6;
        if (steps <= cutoffs[6]) return COLOR_PALETTE.lvl7;
        return COLOR_PALETTE.lvl8;
      }

      for (let i = 0; i < DEFAULT_HEATMAP_THRESHOLDS.length; i++) {
        if (steps <= DEFAULT_HEATMAP_THRESHOLDS[i]) {
          return COLOR_PALETTE[`lvl${i + 1}`];
        }
      }
      return COLOR_PALETTE.lvl8;
    }

    function collectDailyStepValues(daily, startDate, endDate) {
      const values = [];
      let iterDate = new Date(startDate);
      const endOfRange = new Date(endDate.getFullYear(), endDate.getMonth(), endDate.getDate(), 23, 59, 59, 999);
      while (iterDate <= endOfRange) {
        const ds = formatLocalDateKey(iterDate);
        const st = (daily && daily[ds] && daily[ds].steps) || 0;
        values.push(st);
        iterDate.setDate(iterDate.getDate() + 1);
      }
      return values;
    }

    function flattenHourlyGridValues(data) {
      const values = [];
      if (data) {
        for (const dateStr in data) {
          if (Array.isArray(data[dateStr])) {
            for (let h = 0; h < data[dateStr].length; h++) {
              values.push(data[dateStr][h] || 0);
            }
          }
        }
      }
      return values;
    }

    function getActiveHourlyMatrix(data) {
      const d = data || cachedActivityMatrix || {};
      if (currentHourlyNormMode === 'avg') {
        return (d.hourly_aggregate_avg && d.hourly_aggregate_avg.length > 0)
          ? d.hourly_aggregate_avg
          : (d.hourly_aggregate || []);
      }
      if (currentHourlyNormMode === 'rolling30d') {
        return (d.hourly_aggregate_30d && d.hourly_aggregate_30d.length > 0)
          ? d.hourly_aggregate_30d
          : (d.hourly_aggregate || []);
      }
      return d.hourly_aggregate || [];
    }

    function formatHourlyAggTooltip(dayIdx, hour, dayName, timeFormatted, fallbackVal) {
      const d = cachedActivityMatrix;
      const dName = dayName || DAYS_OF_WEEK[dayIdx] || 'Day';
      const tFmt = timeFormatted || `${hour < 10 ? '0' + hour : hour}:00`;
      const hasGranularData = Boolean(
        d && (
          (d.hourly_aggregate_avg && d.hourly_aggregate_avg.length > 0) ||
          (d.hourly_aggregate_30d && d.hourly_aggregate_30d.length > 0) ||
          (d.weekday_active_counts && d.weekday_active_counts.length > 0)
        )
      );

      if (!d || !hasGranularData) {
        let val = fallbackVal !== undefined ? fallbackVal : 0;
        if (d && d.hourly_aggregate && d.hourly_aggregate[dayIdx] && d.hourly_aggregate[dayIdx][hour] !== undefined) {
          val = d.hourly_aggregate[dayIdx][hour];
        }
        return `${dName} at ${tFmt} (${localTimezoneAbbr}) — ${val.toLocaleString()} operations across all history`;
      }

      const total = (d.hourly_aggregate && d.hourly_aggregate[dayIdx] && d.hourly_aggregate[dayIdx][hour]) || 0;
      let avg = (d.hourly_aggregate_avg && d.hourly_aggregate_avg[dayIdx] && d.hourly_aggregate_avg[dayIdx][hour]) !== undefined
        ? d.hourly_aggregate_avg[dayIdx][hour]
        : null;
      const r30d = (d.hourly_aggregate_30d && d.hourly_aggregate_30d[dayIdx] && d.hourly_aggregate_30d[dayIdx][hour]) || 0;
      let activeCount = (d.weekday_active_counts && d.weekday_active_counts[dayIdx]) || 0;

      if (activeCount === 0 && avg !== null && avg > 0 && total > 0) {
        activeCount = Math.max(1, Math.round(total / avg));
      }
      if (avg === null) {
        avg = (total > 0 && activeCount > 0) ? Math.round((total / activeCount) * 10) / 10 : total;
      }

      const totalFmt = total.toLocaleString();
      const avgFmt = typeof avg === 'number' ? (avg % 1 === 0 ? avg.toLocaleString() : avg.toFixed(1)) : String(avg);
      const r30dFmt = r30d.toLocaleString();

      let details = '';
      if (currentHourlyNormMode === 'avg') {
        details = `${avgFmt} avg ops/active ${dName} (${totalFmt} total across ${activeCount} ${dName} · ${r30dFmt} in 30d)`;
      } else if (currentHourlyNormMode === 'rolling30d') {
        details = `${r30dFmt} ops in 30d (${totalFmt} total across ${activeCount} ${dName} · ${avgFmt} avg/active ${dName})`;
      } else {
        details = `${totalFmt} total ops across ${activeCount} ${dName} (${avgFmt} avg/active ${dName} · ${r30dFmt} in 30d)`;
      }
      return `${dName} at ${tFmt} (${localTimezoneAbbr}) — ${details}`;
    }

    function setHourlyAggNormMode(normMode) {
      if (normMode !== 'avg' && normMode !== 'rolling30d' && normMode !== 'total') {
        normMode = 'avg';
      }
      currentHourlyNormMode = normMode;

      const btnClasses = {
        active: 'px-2.5 py-1 rounded-md bg-brand-600 text-white font-medium shadow transition whitespace-nowrap',
        inactive: 'px-2.5 py-1 rounded-md text-gray-400 hover:text-white transition whitespace-nowrap'
      };

      const btnAvg = document.getElementById('hmNormAvg');
      const btn30d = document.getElementById('hmNorm30d');
      const btnTotal = document.getElementById('hmNormTotal');

      if (btnAvg) btnAvg.className = normMode === 'avg' ? btnClasses.active : btnClasses.inactive;
      if (btn30d) btn30d.className = normMode === 'rolling30d' ? btnClasses.active : btnClasses.inactive;
      if (btnTotal) btnTotal.className = normMode === 'total' ? btnClasses.active : btnClasses.inactive;

      if (cachedActivityMatrix) {
        renderActiveHeatmapGrid(cachedActivityMatrix);
      }

      if (activeHeatmapHover && activeHeatmapHover.type === 'hourly_agg' && document.getElementById('ghTooltipText')) {
        const tooltipMsg = formatHourlyAggTooltip(activeHeatmapHover.dayIdx, activeHeatmapHover.hour, activeHeatmapHover.dayName, activeHeatmapHover.timeFormatted);
        document.getElementById('ghTooltipText').innerHTML = `<strong>${tooltipMsg}</strong>`;
      }
    }

    window.COLOR_PALETTE = COLOR_PALETTE;
    window.DEFAULT_HEATMAP_THRESHOLDS = DEFAULT_HEATMAP_THRESHOLDS;
    window.formatLocalDateKey = formatLocalDateKey;
    window.computeQuantileThresholds = computeQuantileThresholds;
    window.getCommitColor = getCommitColor;
    window.updateHeatmapLegend = updateHeatmapLegend;
    window.setHourlyAggNormMode = setHourlyAggNormMode;
    window.getActiveHourlyMatrix = getActiveHourlyMatrix;
    window.formatHourlyAggTooltip = formatHourlyAggTooltip;
    try {
      Object.defineProperty(window, 'currentHourlyNormMode', {
        get: () => currentHourlyNormMode,
        set: (v) => setHourlyAggNormMode(v),
        configurable: true
      });
    } catch (e) {
      window.currentHourlyNormMode = currentHourlyNormMode;
    }

    function renderActiveHeatmapGrid(data) {
      const d = data || cachedActivityMatrix;
      if (!d) return;
      const daily = d.daily || {};

      if (currentHeatmapMode === 'year') {
        renderYearGrid(daily);
      } else if (currentHeatmapMode === 'quarter') {
        renderQuarterGrid(daily);
      } else if (currentHeatmapMode === 'month') {
        renderMonthHourlyGrid(d.past_30_days_hourly || {});
      } else if (currentHeatmapMode === 'past7hourly') {
        renderPast7HourlyGrid(d.past_7_days_hourly || {});
      } else if (currentHeatmapMode === 'hourly') {
        const mat = getActiveHourlyMatrix(d);
        renderHourlyAggregateGrid(mat);
      }
    }

    function renderHeatmapAllViews(data) {
      if (!data) return;
      cachedActivityMatrix = data;
      const daily = data.daily || {};
      const streak = data.streak || {};

      document.getElementById('streakCurrent').textContent = `${streak.current} days`;
      document.getElementById('streakLongest').textContent = `${streak.longest} days`;
      document.getElementById('activeDaysCount').textContent = `${streak.total_active_days} days`;

      let totalOps = 0;
      for (const k in daily) totalOps += daily[k].steps || 0;
      document.getElementById('heatmapOpsCount').textContent = `${totalOps.toLocaleString()} operations in 2026`;

      // Lazy Heatmap: Render only the active mode's grid on refresh to avoid rebuilding 1,500+ hidden DOM elements
      renderActiveHeatmapGrid(data);

      if (activeHeatmapHover) {
        if (activeHeatmapHover.type === 'daily') {
          const dayData = daily[activeHeatmapHover.dateStr] || { steps: 0, tokens: 0, sessions: 0 };
          const tooltipMsg = dayData.steps > 0 
            ? `${dayData.steps.toLocaleString()} operations (${formatTokens(dayData.tokens)} tokens across ${dayData.sessions} sessions) on ${activeHeatmapHover.formattedDate}`
            : `No operations on ${activeHeatmapHover.formattedDate}`;
          document.getElementById('ghTooltipText').innerHTML = `<strong>${tooltipMsg}</strong>`;
        } else if (activeHeatmapHover.type === 'month_hourly') {
          const monthHourly = data.past_30_days_hourly || {};
          const hours = monthHourly[activeHeatmapHover.dateStr] || [];
          const val = hours[activeHeatmapHover.hour] || 0;
          const tooltipMsg = `${activeHeatmapHover.dateStr} @ ${activeHeatmapHover.timeFormatted} — ${val.toLocaleString()} operations`;
          document.getElementById('ghTooltipText').innerHTML = `<strong>${tooltipMsg}</strong>`;
        } else if (activeHeatmapHover.type === 'past7_hourly') {
          const past7 = data.past_7_days_hourly || {};
          const hours = past7[activeHeatmapHover.dateStr] || [];
          const val = hours[activeHeatmapHover.hour] || 0;
          const tooltipMsg = `${activeHeatmapHover.dateStr} @ ${activeHeatmapHover.timeFormatted} — ${val.toLocaleString()} operations`;
          document.getElementById('ghTooltipText').innerHTML = `<strong>${tooltipMsg}</strong>`;
        } else if (activeHeatmapHover.type === 'hourly_agg') {
          const tooltipMsg = formatHourlyAggTooltip(activeHeatmapHover.dayIdx, activeHeatmapHover.hour, activeHeatmapHover.dayName, activeHeatmapHover.timeFormatted);
          document.getElementById('ghTooltipText').innerHTML = `<strong>${tooltipMsg}</strong>`;
        }
      }
    }

    // --- Mode 1: 52-Week Grid ---
    function renderYearGrid(daily) {
      const gridContainer = document.getElementById('ghGrid');
      const monthLabelsContainer = document.getElementById('ghMonthLabels');
      gridContainer.innerHTML = '';
      monthLabelsContainer.innerHTML = '';

      const today = new Date();
      const dayOfWeek = today.getDay();
      const totalDays = 52 * 7 + dayOfWeek + 1;
      
      const startDate = new Date(today);
      startDate.setDate(today.getDate() - totalDays + 1);

      const viewValues = collectDailyStepValues(daily, startDate, today);
      const thresholds = computeQuantileThresholds(viewValues);
      updateHeatmapLegend(thresholds, 'ops');

      let currentDate = new Date(startDate);
      let monthCols = {};
      let colIdx = 0;

      while (currentDate <= today) {
        const col = document.createElement('div');
        col.className = 'flex flex-col space-y-[3px]';

        for (let row = 0; row < 7; row++) {
          if (currentDate > today) {
            const emptyCell = document.createElement('div');
            emptyCell.className = 'commit-square-sm opacity-0 pointer-events-none';
            col.appendChild(emptyCell);
            continue;
          }

          const dateStr = formatLocalDateKey(currentDate);
          const monthName = currentDate.toLocaleString('default', { month: 'short' });
          const dayNum = currentDate.getDate();

          if (row === 0 && dayNum <= 7 && !monthCols[monthName]) {
            monthCols[monthName] = colIdx;
          }

          const dayData = (daily && daily[dateStr]) || { steps: 0, tokens: 0, sessions: 0 };
          const cell = document.createElement('div');
          cell.className = 'commit-square-sm';
          cell.style.backgroundColor = getCommitColor(dayData.steps, thresholds);

          const formattedDate = currentDate.toLocaleDateString('default', { weekday: 'short', month: 'short', day: 'numeric', year: 'numeric' });
          const tooltipMsg = dayData.steps > 0 
            ? `${dayData.steps.toLocaleString()} operations (${formatTokens(dayData.tokens)} tokens across ${dayData.sessions} sessions) on ${formattedDate}`
            : `No operations on ${formattedDate}`;

          cell.addEventListener('mouseenter', () => {
            activeHeatmapHover = { type: 'daily', dateStr, formattedDate };
            document.getElementById('ghTooltipText').innerHTML = `<strong>${tooltipMsg}</strong>`;
          });
          cell.addEventListener('mouseleave', () => {
            activeHeatmapHover = null;
            document.getElementById('ghTooltipText').textContent = 'Hover over any commit square to see operations';
          });
          cell.addEventListener('click', () => {
            const el = document.getElementById('convSearch');
            if (el) {
              el.value = dateStr;
              filterConversations();
              el.scrollIntoView({ behavior: 'smooth' });
            }
          });

          col.appendChild(cell);
          currentDate.setDate(currentDate.getDate() + 1);
        }

        gridContainer.appendChild(col);
        colIdx++;
      }

      for (let c = 0; c < colIdx; c++) {
        const span = document.createElement('span');
        span.style.width = '14px';
        span.style.display = 'inline-block';
        for (const [mName, mCol] of Object.entries(monthCols)) {
          if (mCol === c) { span.textContent = mName; break; }
        }
        monthLabelsContainer.appendChild(span);
      }
    }

    // --- Mode 2: 3 Months (14 Weeks) Matrix ---
    function renderQuarterGrid(daily) {
      const container = document.getElementById('ghQuarterGrid');
      const labelContainer = document.getElementById('ghQuarterMonthLabels');
      container.innerHTML = '';
      labelContainer.innerHTML = '';

      const today = new Date();
      const totalDays = 14 * 7;
      const startDate = new Date(today);
      startDate.setDate(today.getDate() - totalDays + (6 - today.getDay()));

      const viewValues = collectDailyStepValues(daily, startDate, today);
      const thresholds = computeQuantileThresholds(viewValues);
      updateHeatmapLegend(thresholds, 'ops');

      let currentDate = new Date(startDate);
      let colIdx = 0;
      let monthCols = {};

      while (currentDate <= today) {
        const col = document.createElement('div');
        col.className = 'flex flex-col space-y-[3px]';

        for (let row = 0; row < 7; row++) {
          if (currentDate > today) {
            const emptyCell = document.createElement('div');
            emptyCell.className = 'commit-square opacity-0 pointer-events-none';
            col.appendChild(emptyCell);
            continue;
          }

          const dateStr = formatLocalDateKey(currentDate);
          const monthName = currentDate.toLocaleString('default', { month: 'short' });
          if (row === 0 && !monthCols[monthName]) {
            monthCols[monthName] = colIdx;
          }

          const dayData = (daily && daily[dateStr]) || { steps: 0, tokens: 0, sessions: 0 };
          const cell = document.createElement('div');
          cell.className = 'commit-square';
          cell.style.backgroundColor = getCommitColor(dayData.steps, thresholds);

          const formattedDate = currentDate.toLocaleDateString('default', { weekday: 'short', month: 'short', day: 'numeric' });
          const tooltipMsg = `${dayData.steps.toLocaleString()} ops (${formatTokens(dayData.tokens)} tokens) on ${formattedDate}`;

          cell.addEventListener('mouseenter', () => {
            activeHeatmapHover = { type: 'daily', dateStr, formattedDate };
            document.getElementById('ghTooltipText').innerHTML = `<strong>${tooltipMsg}</strong>`;
          });
          cell.addEventListener('mouseleave', () => {
            activeHeatmapHover = null;
            document.getElementById('ghTooltipText').textContent = 'Hover over any commit square to see operations';
          });
          cell.addEventListener('click', () => {
            const el = document.getElementById('convSearch');
            if (el) {
              el.value = dateStr;
              filterConversations();
              el.scrollIntoView({ behavior: 'smooth' });
            }
          });

          col.appendChild(cell);
          currentDate.setDate(currentDate.getDate() + 1);
        }
        container.appendChild(col);
        colIdx++;
      }

      for (let c = 0; c < colIdx; c++) {
        const span = document.createElement('span');
        span.style.width = '16px';
        span.style.display = 'inline-block';
        for (const [mName, mCol] of Object.entries(monthCols)) {
          if (mCol === c) { span.textContent = mName; break; }
        }
        labelContainer.appendChild(span);
      }
    }

    // --- Mode 3: Past 30 Days (Hourly Matrix: 24 cols x 30 rows) ---
    function renderMonthHourlyGrid(data) {
      const headerContainer = document.getElementById('monthHourHeader');
      if (!headerContainer) return;
      headerContainer.innerHTML = '';
      for (let h = 0; h < 24; h++) {
        const span = document.createElement('span');
        span.className = 'w-[13px] inline-block text-center';
        span.textContent = h % 4 === 0 ? (h < 10 ? '0' + h : h) : '';
        headerContainer.appendChild(span);
      }

      const container = document.getElementById('ghMonthGrid');
      if (!container) return;
      container.innerHTML = '';

      const viewValues = flattenHourlyGridValues(data);
      const thresholds = computeQuantileThresholds(viewValues);
      updateHeatmapLegend(thresholds, 'ops');

      const sortedDates = Object.keys(data || {}).sort().reverse();

      for (const dateStr of sortedDates) {
        const hours = (data && data[dateStr]) || [];
        const row = document.createElement('div');
        row.className = 'flex items-center space-x-[3px]';

        const dObj = new Date(dateStr + 'T00:00:00');
        const label = document.createElement('div');
        label.className = 'w-16 text-[10px] font-medium text-gray-400 whitespace-nowrap text-right pr-2 select-none';
        label.textContent = dObj.toLocaleDateString('default', { month: 'short', day: 'numeric' });
        row.appendChild(label);

        const squaresContainer = document.createElement('div');
        squaresContainer.className = 'flex space-x-[3px]';

        hours.forEach((val, h) => {
          const cell = document.createElement('div');
          cell.className = 'commit-square';
          cell.style.backgroundColor = getCommitColor(val, thresholds);

          const timeFormatted = `${h < 10 ? '0' + h : h}:00`;
          const tooltipMsg = `${dateStr} @ ${timeFormatted} — ${val.toLocaleString()} operations`;

          cell.addEventListener('mouseenter', () => {
            activeHeatmapHover = { type: 'month_hourly', dateStr, timeFormatted, hour: h };
            document.getElementById('ghTooltipText').innerHTML = `<strong>${tooltipMsg}</strong>`;
          });
          cell.addEventListener('mouseleave', () => {
            activeHeatmapHover = null;
            document.getElementById('ghTooltipText').textContent = 'Hover over any commit square to see operations';
          });
          cell.addEventListener('click', () => {
            const el = document.getElementById('convSearch');
            if (el) {
              el.value = dateStr;
              filterConversations();
              el.scrollIntoView({ behavior: 'smooth' });
            }
          });

          squaresContainer.appendChild(cell);
        });

        row.appendChild(squaresContainer);
        container.appendChild(row);
      }
    }

    // --- Mode 4: Past 7 Days (Hourly 24x7 Commit Squares) ---
    function renderPast7HourlyGrid(data) {
      const headerContainer = document.getElementById('past7HourHeader');
      if (!headerContainer) return;
      headerContainer.innerHTML = '';
      for (let h = 0; h < 24; h++) {
        const span = document.createElement('span');
        span.className = 'w-[13px] inline-block text-center';
        span.textContent = h % 4 === 0 ? (h < 10 ? '0' + h : h) : '';
        headerContainer.appendChild(span);
      }

      const container = document.getElementById('ghPast7Grid');
      if (!container) return;
      container.innerHTML = '';

      const viewValues = flattenHourlyGridValues(data);
      const thresholds = computeQuantileThresholds(viewValues);
      updateHeatmapLegend(thresholds, 'ops');

      for (const [dateStr, hours] of Object.entries(data || {})) {
        const row = document.createElement('div');
        row.className = 'flex items-center space-x-[3px]';

        const dObj = new Date(dateStr + 'T00:00:00');
        const label = document.createElement('div');
        label.className = 'w-16 text-[10px] font-medium text-gray-400 whitespace-nowrap text-right pr-2 select-none';
        label.textContent = dObj.toLocaleDateString('default', { weekday: 'short', day: 'numeric' });
        row.appendChild(label);

        const squaresContainer = document.createElement('div');
        squaresContainer.className = 'flex space-x-[3px]';

        hours.forEach((val, h) => {
          const cell = document.createElement('div');
          cell.className = 'commit-square';
          cell.style.backgroundColor = getCommitColor(val, thresholds);

          const timeFormatted = `${h < 10 ? '0' + h : h}:00`;
          const tooltipMsg = `${dateStr} @ ${timeFormatted} — ${val.toLocaleString()} operations`;

          cell.addEventListener('mouseenter', () => {
            activeHeatmapHover = { type: 'past7_hourly', dateStr, timeFormatted, hour: h };
            document.getElementById('ghTooltipText').innerHTML = `<strong>${tooltipMsg}</strong>`;
          });
          cell.addEventListener('mouseleave', () => {
            activeHeatmapHover = null;
            document.getElementById('ghTooltipText').textContent = 'Hover over any commit square to see operations';
          });
          cell.addEventListener('click', () => {
            const el = document.getElementById('convSearch');
            if (el) {
              el.value = dateStr;
              filterConversations();
              el.scrollIntoView({ behavior: 'smooth' });
            }
          });

          squaresContainer.appendChild(cell);
        });

        row.appendChild(squaresContainer);
        container.appendChild(row);
      }
    }

    // --- Mode 5: 24x7 Aggregate (Hourly 24x7 Commit Squares) ---
    function renderHourlyAggregateGrid(matrix) {
      const days = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
      const headerContainer = document.getElementById('hourlyHourHeader');
      if (!headerContainer) return;
      headerContainer.innerHTML = '';
      for (let h = 0; h < 24; h++) {
        const span = document.createElement('span');
        span.className = 'w-[13px] inline-block text-center';
        span.textContent = h % 4 === 0 ? (h < 10 ? '0' + h : h) : '';
        headerContainer.appendChild(span);
      }

      const container = document.getElementById('ghHourlyGrid');
      if (!container) return;
      container.innerHTML = '';

      const mat = matrix || getActiveHourlyMatrix(cachedActivityMatrix);
      const viewValues = [];
      if (Array.isArray(mat)) {
        for (let d = 0; d < mat.length; d++) {
          if (Array.isArray(mat[d])) {
            for (let h = 0; h < mat[d].length; h++) {
              viewValues.push(mat[d][h] || 0);
            }
          }
        }
      }
      const thresholds = computeQuantileThresholds(viewValues);
      const unitLabel = currentHourlyNormMode === 'avg' ? 'avg ops' : 'ops';
      updateHeatmapLegend(thresholds, unitLabel);

      for (let d = 0; d < 7; d++) {
        const row = document.createElement('div');
        row.className = 'flex items-center space-x-[3px]';
        
        const label = document.createElement('div');
        label.className = 'w-10 text-[10px] font-medium text-gray-400 text-right pr-2 select-none';
        label.textContent = days[d];
        row.appendChild(label);

        const squaresContainer = document.createElement('div');
        squaresContainer.className = 'flex space-x-[3px]';

        for (let h = 0; h < 24; h++) {
          const val = (mat && mat[d] && mat[d][h]) || 0;
          const cell = document.createElement('div');
          cell.className = 'commit-square';
          cell.style.backgroundColor = getCommitColor(val, thresholds);

          const timeFormatted = `${h < 10 ? '0' + h : h}:00`;

          cell.addEventListener('mouseenter', () => {
            activeHeatmapHover = { type: 'hourly_agg', dayName: days[d], timeFormatted, dayIdx: d, hour: h };
            document.getElementById('ghTooltipText').innerHTML = `<strong>${formatHourlyAggTooltip(d, h, days[d], timeFormatted, val)}</strong>`;
          });
          cell.addEventListener('mouseleave', () => {
            activeHeatmapHover = null;
            document.getElementById('ghTooltipText').textContent = 'Hover over any commit square to see operations';
          });

          squaresContainer.appendChild(cell);
        }

        row.appendChild(squaresContainer);
        container.appendChild(row);
      }
    }

    function setHeatmapMode(mode) {
      currentHeatmapMode = mode;
      activeHeatmapHover = null;
      const tooltip = document.getElementById('ghTooltipText');
      if (tooltip) {
        tooltip.textContent = (mode === 'hourly' || mode === 'month' || mode === 'past7hourly')
          ? 'Hover over any hour cell to see historical operation distribution'
          : 'Hover over any commit square to see operations';
      }

      document.getElementById('ghYearView').className = mode === 'year' ? 'flex flex-col w-fit' : 'hidden';
      document.getElementById('ghQuarterView').className = mode === 'quarter' ? 'flex flex-col w-fit' : 'hidden';
      document.getElementById('ghMonthView').className = mode === 'month' ? 'flex flex-col w-fit' : 'hidden';
      document.getElementById('ghPast7View').className = mode === 'past7hourly' ? 'flex flex-col w-fit' : 'hidden';
      document.getElementById('ghHourlyView').className = mode === 'hourly' ? 'flex flex-col w-fit' : 'hidden';

      const normGroup = document.getElementById('hmAggNormGroup');
      if (normGroup) {
        if (mode === 'hourly') {
          if (normGroup.classList) {
            normGroup.classList.remove('hidden');
            normGroup.classList.add('flex');
          }
          if (typeof normGroup.className === 'string') {
            normGroup.className = normGroup.className.replace(/\bhidden\b/g, '').trim();
            if (!normGroup.className.includes('flex')) {
              normGroup.className = (normGroup.className + ' flex').trim();
            }
          }
        } else {
          if (normGroup.classList) {
            normGroup.classList.remove('flex');
            normGroup.classList.add('hidden');
          }
          if (typeof normGroup.className === 'string') {
            normGroup.className = normGroup.className.replace(/\bflex\b/g, '').trim();
            if (!normGroup.className.includes('hidden')) {
              normGroup.className = (normGroup.className + ' hidden').trim();
            }
          }
        }
      }

      const btnClasses = {
        active: 'px-3 py-1 rounded-md bg-brand-600 text-white font-medium shadow transition whitespace-nowrap',
        inactive: 'px-3 py-1 rounded-md text-gray-400 hover:text-white transition whitespace-nowrap'
      };

      document.getElementById('hmBtnYear').className = mode === 'year' ? btnClasses.active : btnClasses.inactive;
      document.getElementById('hmBtnQuarter').className = mode === 'quarter' ? btnClasses.active : btnClasses.inactive;
      document.getElementById('hmBtnMonth').className = mode === 'month' ? btnClasses.active : btnClasses.inactive;
      document.getElementById('hmBtnPast7').className = mode === 'past7hourly' ? btnClasses.active : btnClasses.inactive;
      document.getElementById('hmBtnHourly').className = mode === 'hourly' ? btnClasses.active : btnClasses.inactive;

      if (cachedActivityMatrix) {
        renderActiveHeatmapGrid(cachedActivityMatrix);
      }
    }
    window.setHeatmapMode = setHeatmapMode;

    // ==========================================
    // CHARTS & TABLES
    // ==========================================
    const QUOTA_RESET_STYLES = {
      scheduled: {
        color: '#10b981',
        dash: [4, 4],
        label: 'Reset',
        priority: 1,
        bg: 'rgba(6, 78, 59, 0.88)',
        border: 'rgba(16, 185, 129, 0.65)',
        text: '#6ee7b7'
      },
      early_reset: {
        color: '#f59e0b',
        dash: [8, 3],
        label: 'Early',
        priority: 3,
        bg: 'rgba(120, 53, 15, 0.90)',
        border: 'rgba(245, 158, 11, 0.70)',
        text: '#fcd34d'
      },
      top_up: {
        color: '#a855f7',
        dash: [2, 3],
        label: 'Top-up',
        priority: 2,
        bg: 'rgba(88, 28, 135, 0.90)',
        border: 'rgba(168, 85, 247, 0.70)',
        text: '#d8b4fe'
      }
    };

    const QUOTA_RESET_PRIORITY = {
      early_reset: 3,
      top_up: 2,
      scheduled: 1
    };

    const QUOTA_RESET_TOOLTIP_LABELS = {
      early_reset: 'Early Reset',
      top_up: 'Top-up',
      scheduled: 'Scheduled Reset'
    };

    function filterQuotaResetsForMode(events, mode = currentTimelineResetMode) {
      if (!Array.isArray(events)) return [];
      const m = String(mode || 'weekly').toLowerCase().trim();
      if (m === 'off') return [];
      const valid = events.filter(e => e && typeof e === 'object');
      if (m === 'all') return valid.slice();
      return valid.filter(e => Boolean(
        e.is_weekly ||
        String(e.window || '').toLowerCase() === 'weekly' ||
        String(e.bucket_id || '').toLowerCase().includes('weekly')
      ));
    }

    function compareQuotaResetEvents(a, b) {
      const parseTs = (ev) => {
        if (!ev) return NaN;
        if (ev.reset_at) {
          const t = Date.parse(ev.reset_at);
          if (Number.isFinite(t)) return t;
        }
        if (ev.detected_at) {
          const t = Date.parse(ev.detected_at);
          if (Number.isFinite(t)) return t;
        }
        return NaN;
      };
      const tA = parseTs(a);
      const tB = parseTs(b);
      if (Number.isFinite(tA) && Number.isFinite(tB) && tA !== tB) {
        return tA - tB;
      }
      const timeCmp = String(a?.local_time || '').localeCompare(String(b?.local_time || ''));
      if (timeCmp !== 0) return timeCmp;
      return (Number(a?.id) || 0) - (Number(b?.id) || 0);
    }

    function groupQuotaResetsByDay(events, timelineData) {
      if (!Array.isArray(events) || events.length === 0 || !Array.isArray(timelineData) || timelineData.length === 0) {
        return {};
      }
      const dayToIndex = Object.create(null);
      timelineData.forEach((item, idx) => {
        if (item && item.day) {
          dayToIndex[String(item.day)] = idx;
        }
      });

      const byIndex = {};
      for (const ev of events) {
        if (!ev || !ev.day) continue;
        const idx = dayToIndex[String(ev.day)];
        if (idx === undefined) continue;
        if (!byIndex[idx]) {
          byIndex[idx] = {
            index: idx,
            day: String(ev.day),
            events: [],
            dominantType: null,
            dominantEvent: null
          };
        }
        byIndex[idx].events.push(ev);
      }

      Object.values(byIndex).forEach((group) => {
        group.events.sort(compareQuotaResetEvents);
        let bestEvent = group.events[0] || null;
        let bestPriority = -1;
        for (const ev of group.events) {
          const prio = QUOTA_RESET_PRIORITY[ev.event_type] || 0;
          if (prio > bestPriority) {
            bestPriority = prio;
            bestEvent = ev;
          }
        }
        group.dominantEvent = bestEvent;
        group.dominantType = (bestEvent && bestEvent.event_type) ? bestEvent.event_type : 'scheduled';
      });

      return byIndex;
    }

    function formatResetPctValue(pctVal, fracVal) {
      let num = null;
      if (pctVal !== undefined && pctVal !== null && pctVal !== '' && Number.isFinite(Number(pctVal))) {
        num = Number(pctVal);
      } else if (fracVal !== undefined && fracVal !== null && fracVal !== '' && Number.isFinite(Number(fracVal))) {
        num = Number(fracVal) * 100;
      }
      if (num === null) return null;
      const rounded = Math.round(num * 10) / 10;
      return Number.isInteger(rounded) ? `${rounded}%` : `${rounded.toFixed(1)}%`;
    }

    function formatResetTooltipLines(dayGroupOrEvents) {
      const events = Array.isArray(dayGroupOrEvents)
        ? dayGroupOrEvents
        : (dayGroupOrEvents && Array.isArray(dayGroupOrEvents.events) ? dayGroupOrEvents.events : []);
      if (events.length === 0) return [];

      const lines = [];
      for (const ev of events) {
        if (!ev || typeof ev !== 'object') continue;
        const typeLabel = QUOTA_RESET_TOOLTIP_LABELS[ev.event_type]
          || (ev.event_type ? String(ev.event_type).replace(/_/g, ' ') : 'Quota Reset');
        const bucketName = ev.bucket_label || ev.bucket_id || 'Quota';
        const timePart = ev.local_time ? ` @ ${ev.local_time}` : '';
        const oldStr = formatResetPctValue(ev.old_remaining_pct, ev.old_remaining_fraction);
        const newStr = formatResetPctValue(ev.new_remaining_pct, ev.new_remaining_fraction);
        const pctPart = (oldStr !== null && newStr !== null) ? ` (${oldStr} → ${newStr})` : '';
        lines.push(`${typeLabel} · ${bucketName}${timePart}${pctPart}`);
      }
      return lines;
    }

    function drawQuotaResetPill(ctx, pillLeft, pillTop, pillW, pillH, labelText, style, pillFont) {
      const radius = Math.min(4, pillH / 2, pillW / 2);
      ctx.beginPath();
      if (typeof ctx.roundRect === 'function') {
        ctx.roundRect(pillLeft, pillTop, pillW, pillH, radius);
        ctx.fillStyle = style.bg;
        ctx.fill();
        ctx.strokeStyle = style.border;
        ctx.lineWidth = 1;
        ctx.stroke();
      } else if (typeof ctx.quadraticCurveTo === 'function') {
        ctx.moveTo(pillLeft + radius, pillTop);
        ctx.lineTo(pillLeft + pillW - radius, pillTop);
        ctx.quadraticCurveTo(pillLeft + pillW, pillTop, pillLeft + pillW, pillTop + radius);
        ctx.lineTo(pillLeft + pillW, pillTop + pillH - radius);
        ctx.quadraticCurveTo(pillLeft + pillW, pillTop + pillH, pillLeft + pillW - radius, pillTop + pillH);
        ctx.lineTo(pillLeft + radius, pillTop + pillH);
        ctx.quadraticCurveTo(pillLeft, pillTop + pillH, pillLeft, pillTop + pillH - radius);
        ctx.lineTo(pillLeft, pillTop + radius);
        ctx.quadraticCurveTo(pillLeft, pillTop, pillLeft + radius, pillTop);
        ctx.closePath();
        ctx.fillStyle = style.bg;
        ctx.fill();
        ctx.strokeStyle = style.border;
        ctx.lineWidth = 1;
        ctx.stroke();
      } else {
        ctx.fillStyle = style.bg;
        if (typeof ctx.fillRect === 'function') ctx.fillRect(pillLeft, pillTop, pillW, pillH);
        ctx.strokeStyle = style.border;
        ctx.lineWidth = 1;
        if (typeof ctx.strokeRect === 'function') ctx.strokeRect(pillLeft, pillTop, pillW, pillH);
      }

      ctx.fillStyle = style.text;
      ctx.font = pillFont;
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      if (typeof ctx.fillText === 'function') {
        ctx.fillText(labelText, pillLeft + pillW / 2, pillTop + pillH / 2 + 0.5);
      }
    }

    const quotaResetLinesPlugin = {
      id: 'quotaResetLines',
      afterDatasetsDraw(chart, args, pluginOptions) {
        const eventsByIndex = (pluginOptions && pluginOptions.eventsByIndex)
          || (chart && chart.options && chart.options.plugins && chart.options.plugins.quotaResetLines && chart.options.plugins.quotaResetLines.eventsByIndex);
        if (!chart || !chart.ctx || !chart.chartArea || !chart.scales || !chart.scales.x) return;
        if (!eventsByIndex || typeof eventsByIndex !== 'object') return;

        const entries = Object.entries(eventsByIndex);
        if (entries.length === 0) return;

        const { ctx, chartArea } = chart;
        const xScale = chart.scales.x;
        if (typeof xScale.getPixelForValue !== 'function') return;

        const items = [];
        for (const [idxKey, group] of entries) {
          const idx = Number(idxKey);
          if (!Number.isFinite(idx) || !group || !Array.isArray(group.events) || group.events.length === 0) {
            continue;
          }
          const x = xScale.getPixelForValue(idx);
          if (!Number.isFinite(x) || x < chartArea.left - 1 || x > chartArea.right + 1) {
            continue;
          }
          const style = QUOTA_RESET_STYLES[group.dominantType] || QUOTA_RESET_STYLES.scheduled;
          items.push({
            idx,
            x,
            group,
            style,
            count: group.events.length,
            priority: style.priority || 1
          });
        }
        if (items.length === 0) return;

        // Draw vertical dashed lines for every reset day in slice
        for (const item of items) {
          ctx.save();
          ctx.beginPath();
          if (typeof ctx.setLineDash === 'function') {
            ctx.setLineDash(item.style.dash);
          }
          ctx.strokeStyle = item.style.color;
          ctx.lineWidth = 1.5;
          ctx.moveTo(item.x, chartArea.top);
          ctx.lineTo(item.x, chartArea.bottom);
          ctx.stroke();
          ctx.restore();
        }

        // Draw top pill badges in priority order (early_reset > top_up > scheduled, tie-break left-to-right)
        const pillOrder = items.slice().sort((a, b) => {
          if (b.priority !== a.priority) return b.priority - a.priority;
          return a.x - b.x;
        });

        const placedPills = [];
        const minLeft = chartArea.left + 2;
        const maxRight = chartArea.right - 2;
        const pillH = 15;
        const pillTop = chartArea.top + 4;
        const padX = 5;
        const pillFont = '600 10px ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace';

        for (const item of pillOrder) {
          const labelText = item.count > 1 ? `${item.style.label} ×${item.count}` : item.style.label;
          ctx.save();
          ctx.font = pillFont;
          const textWidth = (typeof ctx.measureText === 'function')
            ? (ctx.measureText(labelText)?.width || labelText.length * 6)
            : labelText.length * 6;
          const pillW = Math.ceil(textWidth + padX * 2);

          let pillLeft = item.x - pillW / 2;
          if (pillLeft < minLeft) pillLeft = minLeft;
          if (pillLeft + pillW > maxRight) {
            pillLeft = Math.max(minLeft, maxRight - pillW);
          }
          const pillRight = pillLeft + pillW;

          const boxLeft = pillLeft - 4;
          const boxRight = pillRight + 4;
          if (placedPills.some(p => boxLeft <= p.right && boxRight >= p.left)) {
            ctx.restore();
            continue;
          }

          placedPills.push({ left: pillLeft, right: pillRight });
          drawQuotaResetPill(ctx, pillLeft, pillTop, pillW, pillH, labelText, item.style, pillFont);
          ctx.restore();
        }
      }
    };

    _quotaResetLinesPlugin = quotaResetLinesPlugin;
    ensureChartInitialized();

    function setTimelineResetMode(mode) {
      const normalized = (mode === 'all' || mode === 'off' || mode === 'weekly') ? mode : 'weekly';
      currentTimelineResetMode = normalized;
      const btnWeekly = document.getElementById('btnResetWeekly');
      const btnAll = document.getElementById('btnResetAll');
      const btnOff = document.getElementById('btnResetOff');
      const btnClasses = {
        active: 'px-2.5 py-1 rounded-md bg-brand-600 text-white font-medium shadow-sm transition text-[11px] whitespace-nowrap outline-none focus:outline-none focus:ring-0',
        inactive: 'px-2.5 py-1 rounded-md text-gray-400 hover:text-white transition text-[11px] whitespace-nowrap outline-none focus:outline-none focus:ring-0'
      };
      if (btnWeekly) btnWeekly.className = normalized === 'weekly' ? btnClasses.active : btnClasses.inactive;
      if (btnAll) btnAll.className = normalized === 'all' ? btnClasses.active : btnClasses.inactive;
      if (btnOff) btnOff.className = normalized === 'off' ? btnClasses.active : btnClasses.inactive;
      setTimelineRange(currentTimelineDays);
    }

    window.setTimelineResetMode = setTimelineResetMode;
    window.filterQuotaResetsForMode = filterQuotaResetsForMode;
    window.groupQuotaResetsByDay = groupQuotaResetsByDay;
    window.formatResetTooltipLines = formatResetTooltipLines;
    window.quotaResetLinesPlugin = quotaResetLinesPlugin;

    function setTimelineRange(days) {
      currentTimelineDays = days;
      const isCycle = (typeof days === 'string' && days.toLowerCase().trim() === 'cycle');
      const btnCycle = document.getElementById('btnCycle');
      const btn7d = document.getElementById('btn7d');
      const btn14d = document.getElementById('btn14d');
      const btn30d = document.getElementById('btn30d');
      const btnAll = document.getElementById('btnAll');

      const btnClasses = {
        active: 'px-2.5 py-1 rounded-md bg-brand-600 text-white font-medium shadow-sm transition text-[11px] whitespace-nowrap outline-none focus:outline-none focus:ring-0',
        inactive: 'px-2.5 py-1 rounded-md text-gray-400 hover:text-white transition text-[11px] whitespace-nowrap outline-none focus:outline-none focus:ring-0'
      };

      if (btnCycle) btnCycle.className = isCycle ? btnClasses.active : btnClasses.inactive;
      if (btn7d) btn7d.className = days === 7 ? btnClasses.active : btnClasses.inactive;
      if (btn14d) btn14d.className = days === 14 ? btnClasses.active : btnClasses.inactive;
      if (btn30d) btn30d.className = days === 30 ? btnClasses.active : btnClasses.inactive;
      if (btnAll) btnAll.className = days === null ? btnClasses.active : btnClasses.inactive;
      
      if (isCycle) {
        if (cycleTimelineData && (!cachedCycleProject || cachedCycleProject === currentProject)) {
          renderTimelineChart(cycleTimelineData);
        } else {
          const clientTz = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
          fetch(`/api/timeline${getCycleTimelineQuery(clientTz, currentProject)}`)
            .then(r => r.json())
            .then(res => {
              cycleTimelineData = Array.isArray(res) ? res : [];
              cachedCycleProject = currentProject;
              if (currentTimelineDays === 'cycle' || (typeof currentTimelineDays === 'string' && currentTimelineDays.toLowerCase().trim() === 'cycle')) {
                renderTimelineChart(cycleTimelineData);
              }
            })
            .catch(e => {
              console.error('Failed to fetch cycle timeline data', e);
              if (currentTimelineDays === 'cycle' || (typeof currentTimelineDays === 'string' && currentTimelineDays.toLowerCase().trim() === 'cycle')) {
                renderTimelineChart([]);
              }
            });
        }
        return;
      }

      if (!allTimelineData || allTimelineData.length === 0) {
        const clientTz = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
        let baseQuery = [];
        if (clientTz) baseQuery.push(`tz=${encodeURIComponent(clientTz)}`);
        if (currentProject !== 'all') baseQuery.push(`project=${encodeURIComponent(currentProject)}`);
        const queryStr = baseQuery.length > 0 ? `?${baseQuery.join('&')}` : '';
        fetch(`/api/timeline${queryStr}`)
          .then(r => r.json())
          .then(res => {
            allTimelineData = Array.isArray(res) ? res : [];
            if (currentTimelineDays === days) {
              setTimelineRange(days);
            }
          })
          .catch(e => {
            console.error('Failed to fetch timeline data', e);
          });
        return;
      }

      let sliced = allTimelineData;
      if (days) {
        sliced = allTimelineData.slice(-days);
      } else {
        const firstActiveIdx = allTimelineData.findIndex(d => (d.steps > 0 || d.tokens > 0 || d.sessions > 0));
        if (firstActiveIdx > 0 && (allTimelineData.length - firstActiveIdx) >= 1) {
          sliced = allTimelineData.slice(firstActiveIdx);
        } else {
          sliced = allTimelineData;
        }
      }
      renderTimelineChart(sliced);
    }
    window.setTimelineRange = setTimelineRange;

    function buildStackedTimelineBarDatasets(data, opts) {
      const {
        fieldName,
        costFieldName = null,
        otherLabel,
        palette,
        otherColor = '#64748b',
        formatLabel = null,
        specialColorKeys = null,
        fallbackLabel
      } = opts;

      const keySums = {};
      data.forEach(d => {
        const map = d && d[fieldName];
        if (map && typeof map === 'object') {
          Object.entries(map).forEach(([k, val]) => {
            keySums[k] = (keySums[k] || 0) + (val || 0);
          });
        }
      });

      const sortedKeys = Object.entries(keySums)
        .filter(([_, sum]) => sum > 0)
        .sort((a, b) => b[1] - a[1])
        .map(entry => entry[0]);

      const topKeys = sortedKeys.slice(0, 5);
      const otherKeys = new Set(sortedKeys.slice(5));

      let colorIdx = 0;
      const barDatasets = topKeys.map(k => {
        const isSpecial = specialColorKeys && specialColorKeys.has(k);
        const color = isSpecial ? otherColor : getDistinctPaletteColor(colorIdx++, palette);
        const ds = {
          label: formatLabel ? formatLabel(k) : k,
          type: 'bar',
          stack: 'tokens_stack',
          data: data.map(d => (d[fieldName] ? d[fieldName][k] || 0 : 0)),
          backgroundColor: colorWithAlpha(color, 0.7),
          borderColor: color,
          borderWidth: 1,
          borderRadius: 2,
          yAxisID: 'y',
          order: 3
        };
        if (costFieldName) {
          ds._dailyCosts = data.map(d => (d[costFieldName] ? Number(d[costFieldName][k] || 0) : 0));
        }
        return ds;
      });

      if (otherKeys.size > 0) {
        const otherDs = {
          label: otherLabel,
          type: 'bar',
          stack: 'tokens_stack',
          data: data.map(d => {
            if (!d[fieldName]) return 0;
            let sumOther = 0;
            for (const [k, val] of Object.entries(d[fieldName])) {
              if (otherKeys.has(k)) {
                sumOther += (val || 0);
              }
            }
            return sumOther;
          }),
          backgroundColor: colorWithAlpha(otherColor, 0.7),
          borderColor: otherColor,
          borderWidth: 1,
          borderRadius: 2,
          yAxisID: 'y',
          order: 3
        };
        if (costFieldName) {
          otherDs._dailyCosts = data.map(d => {
            if (!d[costFieldName]) return 0;
            let sumOtherCost = 0;
            for (const [k, costVal] of Object.entries(d[costFieldName])) {
              if (otherKeys.has(k)) {
                sumOtherCost += Number(costVal || 0);
              }
            }
            return sumOtherCost;
          });
        }
        barDatasets.push(otherDs);
      }

      if (barDatasets.length === 0) {
        barDatasets.push({
          label: fallbackLabel,
          data: data.map(d => d.tokens),
          backgroundColor: 'rgba(99, 102, 241, 0.65)',
          borderColor: '#6366f1',
          borderWidth: 1,
          borderRadius: 4,
          yAxisID: 'y',
          order: 3
        });
      }

      return barDatasets;
    }

    function renderTimelineChart(data) {
      const canvas = document.getElementById('timelineChart');
      if (!canvas || !canvas.getContext || !Array.isArray(data)) return;
      const labels = data.map(d => d.label || d.day);
      const isProjectFiltered = currentProject !== 'all';
      const isCacheMode = (currentTimelineViewMode === 'cache');
      const isLeverageMode = (currentTimelineViewMode === 'leverage');
      const isStacked = (currentTimelineViewMode === 'stacked');

      let barDatasets = [];
      let lineDatasets = [];

      if (isLeverageMode) {
        barDatasets = [
          {
            label: 'Output tok / pairing hr',
            type: 'bar',
            data: data.map(d => (d.pairing_seconds > 0 && d.output_tok_per_pairing_hr != null ? Number(d.output_tok_per_pairing_hr) : null)),
            backgroundColor: 'rgba(16, 185, 129, 0.65)',
            borderColor: '#10b981',
            borderWidth: 1,
            borderRadius: 2,
            yAxisID: 'y',
            order: 3
          },
          {
            label: 'Uncached in / pairing hr',
            type: 'bar',
            data: data.map(d => (d.pairing_seconds > 0 && d.uncached_input_per_pairing_hr != null ? Number(d.uncached_input_per_pairing_hr) : null)),
            backgroundColor: 'rgba(99, 102, 241, 0.65)',
            borderColor: '#6366f1',
            borderWidth: 1,
            borderRadius: 2,
            yAxisID: 'y',
            order: 3
          }
        ];
        lineDatasets = [
          {
            label: 'Force Multiplier',
            type: 'line',
            data: data.map(d => (d.pairing_seconds > 0 && d.force_multiplier != null ? Number(d.force_multiplier) : null)),
            borderColor: '#22d3ee',
            backgroundColor: '#22d3ee',
            borderWidth: 2,
            pointStyle: 'circle',
            pointRadius: 3,
            pointHoverRadius: 5,
            tension: 0.2,
            spanGaps: false,
            yAxisID: 'yMult',
            order: 1
          },
          {
            label: 'Agent / Pairing (ag/p)',
            type: 'line',
            data: data.map(d => (d.pairing_seconds > 0 && d.agent_per_pairing != null ? Number(d.agent_per_pairing) : null)),
            borderColor: '#f59e0b',
            backgroundColor: '#f59e0b',
            borderWidth: 2,
            borderDash: [6, 4],
            pointStyle: 'triangle',
            pointRadius: 3.5,
            pointHoverRadius: 5,
            tension: 0.2,
            spanGaps: false,
            yAxisID: 'yMult',
            order: 1
          }
        ];
      } else if (isCacheMode) {
        barDatasets = [
          {
            label: 'Cached Input',
            type: 'bar',
            stack: 'cache_stack',
            data: data.map(d => Number(d.cache_read_tokens || 0)),
            backgroundColor: 'rgba(16, 185, 129, 0.7)',
            borderColor: '#10b981',
            borderWidth: 1,
            borderRadius: 2,
            yAxisID: 'y',
            order: 2
          },
          {
            label: 'Uncached Input',
            type: 'bar',
            stack: 'cache_stack',
            data: data.map(d => {
              if (d.uncached_input_tokens != null) return Number(d.uncached_input_tokens || 0);
              return Math.max(0, Number(d.billed_input_tokens || 0) - Number(d.cache_read_tokens || 0));
            }),
            backgroundColor: 'rgba(99, 102, 241, 0.7)',
            borderColor: '#6366f1',
            borderWidth: 1,
            borderRadius: 2,
            yAxisID: 'y',
            order: 2
          }
        ];
        lineDatasets = [
          {
            label: 'Cache Hit Rate (%)',
            type: 'line',
            data: data.map(d => ((d.billed_input_tokens || 0) > 0 ? Number(d.cache_hit_rate || 0) : null)),
            borderColor: '#22d3ee',
            backgroundColor: '#22d3ee',
            borderWidth: 2,
            tension: 0.2,
            pointRadius: 2.5,
            pointHoverRadius: 4,
            spanGaps: false,
            yAxisID: 'yCache',
            order: 1
          }
        ];
      } else {
        if (!isStacked) {
          barDatasets = [
            {
              label: isProjectFiltered ? `API Tokens (${currentProject})` : 'API Tokens Consumed',
              data: data.map(d => d.tokens),
              backgroundColor: 'rgba(99, 102, 241, 0.65)',
              borderColor: '#6366f1',
              borderWidth: 1,
              borderRadius: 4,
              yAxisID: 'y',
              order: 3
            }
          ];
        } else if (isProjectFiltered) {
          barDatasets = buildStackedTimelineBarDatasets(data, {
            fieldName: 'models',
            costFieldName: 'model_costs',
            otherLabel: 'Other Models',
            palette: MODEL_CHART_PALETTE,
            otherColor: '#64748b',
            formatLabel: formatModelChartLabel,
            fallbackLabel: `API Tokens (${currentProject})`
          });
        } else {
          barDatasets = buildStackedTimelineBarDatasets(data, {
            fieldName: 'projects',
            otherLabel: 'Other Projects',
            palette: ['#6366f1', '#38bdf8', '#a855f7', '#10b981', '#f59e0b'],
            otherColor: '#64748b',
            specialColorKeys: new Set(['(unassigned)']),
            fallbackLabel: 'API Tokens Consumed'
          });
        }

        const sessions = data.map(d => d.sessions);
        const costs = data.map(d => d.cost || 0);

        lineDatasets = [
          {
            label: 'Est. API Value ($)',
            data: costs,
            type: 'line',
            borderColor: '#f43f5e',
            backgroundColor: '#f43f5e',
            borderWidth: 2,
            tension: 0.3,
            pointRadius: 2,
            pointHoverRadius: 4,
            yAxisID: 'yCost',
            order: 1
          },
          {
            label: 'Sessions',
            data: sessions,
            type: 'line',
            borderColor: '#e0e7ff',
            backgroundColor: '#e0e7ff',
            borderWidth: 2,
            borderDash: [4, 4],
            tension: 0.3,
            pointRadius: 2,
            pointHoverRadius: 4,
            yAxisID: 'y1',
            order: 2
          }
        ];
      }

      const hasStackedBars = barDatasets.some(ds => ds.stack === 'tokens_stack');

      const filteredResets = filterQuotaResetsForMode(allQuotaResets, currentTimelineResetMode);
      const resetsByIndex = groupQuotaResetsByDay(filteredResets, data);
      const hasResetMarkers = Object.keys(resetsByIndex).length > 0;

      const scalesConfig = isLeverageMode
        ? {
            x: {
              stacked: false,
              grid: { color: '#1f2937' },
              ticks: { color: '#9ca3af', maxTicksLimit: 12, font: { size: 10 } }
            },
            y: {
              type: 'linear',
              position: 'left',
              stacked: false,
              beginAtZero: true,
              grid: { color: '#1f2937' },
              ticks: { color: '#9ca3af', callback: v => formatTokens(v), font: { size: 10 } },
              title: { display: true, text: 'Tokens / Pairing Hr', color: '#9ca3af', font: { size: 10 } }
            },
            yMult: {
              type: 'linear',
              position: 'right',
              stacked: false,
              beginAtZero: true,
              grid: { drawOnChartArea: false },
              ticks: { color: '#22d3ee', callback: v => `${v}x`, font: { size: 10 } },
              title: { display: true, text: 'Multiplier (x)', color: '#22d3ee', font: { size: 10 } }
            }
          }
        : isCacheMode
        ? {
            x: {
              stacked: true,
              grid: { color: '#1f2937' },
              ticks: { color: '#9ca3af', maxTicksLimit: 12, font: { size: 10 } }
            },
            y: {
              type: 'linear',
              position: 'left',
              stacked: true,
              beginAtZero: true,
              grid: { color: '#1f2937' },
              ticks: { color: '#9ca3af', callback: v => formatTokens(v), font: { size: 10 } },
              title: { display: true, text: 'Billed Input Tokens', color: '#6b7280', font: { size: 10 } }
            },
            yCache: {
              type: 'linear',
              position: 'right',
              min: 0,
              max: 100,
              stacked: false,
              grid: { drawOnChartArea: false },
              ticks: { color: '#22d3ee', callback: v => `${v}%`, font: { size: 10 } },
              title: { display: true, text: 'Cache Hit Rate (%)', color: '#22d3ee', font: { size: 10 } }
            }
          }
        : {
            x: { 
              stacked: hasStackedBars,
              grid: { color: '#1f2937' }, 
              ticks: { color: '#9ca3af', maxTicksLimit: 12, font: { size: 10 } } 
            },
            y: {
              type: 'linear',
              position: 'left',
              stacked: hasStackedBars,
              beginAtZero: true,
              grid: { color: '#1f2937' },
              ticks: { color: '#9ca3af', callback: v => formatTokens(v), font: { size: 10 } },
              title: { display: true, text: 'API Tokens', color: '#6b7280', font: { size: 10 } }
            },
            y1: {
              type: 'linear',
              position: 'right',
              stacked: false,
              beginAtZero: true,
              grid: { drawOnChartArea: false },
              ticks: { color: '#e0e7ff', font: { size: 10 }, precision: 0 },
              title: { display: true, text: 'Sessions', color: '#e0e7ff', font: { size: 10 } }
            },
            yCost: {
              type: 'linear',
              position: 'right',
              stacked: false,
              beginAtZero: true,
              grid: { drawOnChartArea: false },
              ticks: {
                color: '#f43f5e',
                callback: v => {
                  let costStr;
                  if (v >= 1000) {
                    costStr = '$' + (v / 1000).toFixed(1) + 'k';
                  } else if (Math.abs(v - Math.round(v)) < 1e-4) {
                    costStr = '$' + Math.round(v);
                  } else {
                    costStr = '$' + v.toFixed(2);
                  }
                  const pct = currentWeeklyQuotaCapacity > 0 ? ((v / currentWeeklyQuotaCapacity) * 100).toFixed(1) : '0.0';
                  return `${costStr} (${pct}%)`;
                },
                font: { size: 10 }
              },
              title: { display: true, text: 'Est. API Value ($ / % wk)', color: '#f43f5e', font: { size: 10 } }
            }
          };

      timelineChart = upsertChart(timelineChart, canvas, {
        type: 'bar',
        data: {
          labels: labels,
          datasets: [...barDatasets, ...lineDatasets]
        },
        options: {
          animation: false,
          animations: false,
          responsive: true,
          maintainAspectRatio: false,
          layout: {
            padding: {
              top: hasResetMarkers ? 18 : 0
            }
          },
          interaction: { mode: 'index', intersect: false },
          plugins: {
            quotaResetLines: {
              eventsByIndex: resetsByIndex
            },
            legend: { 
              labels: { 
                color: '#9ca3af', 
                font: { size: 10 },
                usePointStyle: true,
                boxWidth: 8
              } 
            },
            tooltip: {
              filter: function(tooltipItem) {
                if (hasStackedBars && tooltipItem.dataset.stack === 'tokens_stack') {
                  return (tooltipItem.raw || 0) > 0;
                }
                return true;
              },
              callbacks: {
                title: (items) => {
                  if (!items || items.length === 0) return '';
                  const idx = items[0].dataIndex;
                  const item = data[idx];
                  if (!item) return items[0].label || '';
                  if (item.is_start) return `${item.day} · Week Start (${item.label})`;
                  if (item.is_reset) return `${item.day} · Reset (${item.label})`;
                  if (item.is_future) return `${item.day} · Upcoming in cycle`;
                  return item.day || items[0].label || '';
                },
                label: (ctx) => {
                  const item = data[ctx.dataIndex];
                  const isFuture = item?.is_future;
                  const suffix = getCycleItemSuffix(item);

                  if (isLeverageMode) {
                    const rawVal = ctx.parsed?.y ?? ctx.raw;
                    if (rawVal === null || rawVal === undefined) return `${ctx.dataset.label}: —`;
                    if (ctx.dataset.yAxisID === 'yMult') {
                      return `${ctx.dataset.label}: ${Number(rawVal).toFixed(2)}x`;
                    }
                    return `${ctx.dataset.label}: ${formatTokens(rawVal)}/hr`;
                  }
                  if (ctx.dataset.label === 'Cache Hit Rate (%)') {
                    if (isFuture) return `Cache Hit Rate (%): Upcoming${suffix}`;
                    const rateVal = ctx.parsed?.y ?? ctx.raw;
                    if (rateVal === null || rateVal === undefined) {
                      return `${ctx.dataset.label}: —${suffix}`;
                    }
                    return `${ctx.dataset.label}: ${Number(rateVal).toFixed(1)}%${suffix}`;
                  }
                  if (isCacheMode && ctx.dataset.stack === 'cache_stack') {
                    if (isFuture) {
                      return `${ctx.dataset.label}: Upcoming in cycle · 0 tokens${suffix}`;
                    }
                    const dayBilledIn = item?.billed_input_tokens || 0;
                    const val = Number(ctx.parsed?.y ?? ctx.raw ?? 0);
                    const pct = dayBilledIn > 0 ? ((val / dayBilledIn) * 100).toFixed(1) : '0.0';
                    return `${ctx.dataset.label}: ${formatTokens(val)} (${pct}% of billed in)${suffix}`;
                  }
                  if (ctx.dataset.label === 'Est. API Value ($)') {
                    if (isFuture) return `Est. API Value: Upcoming${suffix}`;
                    const val = Number(ctx.raw || 0);
                    const costFormatted = val.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
                    return `Est. API Value: $${costFormatted} (${formatDayQuotaPctLabel(item, val)})${suffix}`;
                  }
                  if (ctx.dataset.label === 'Sessions') {
                    if (isFuture) return `Sessions: Upcoming${suffix}`;
                    return `Sessions: ${ctx.raw}${suffix}`;
                  }
                  if (hasStackedBars && ctx.dataset.stack === 'tokens_stack') {
                    if (isFuture) {
                      return `${ctx.dataset.label}: Upcoming in cycle · 0 tokens${suffix}`;
                    }
                    const dayTotal = data[ctx.dataIndex]?.tokens || 0;
                    const dayCost = data[ctx.dataIndex]?.cost || 0;
                    const pct = dayTotal > 0 ? ((ctx.raw / dayTotal) * 100).toFixed(1) : '0.0';
                    const hasExactModelCosts = isProjectFiltered && item?.model_costs && typeof item.model_costs === 'object' && Array.isArray(ctx.dataset._dailyCosts);
                    const segCost = hasExactModelCosts
                      ? Number(ctx.dataset._dailyCosts[ctx.dataIndex] || 0)
                      : (dayTotal > 0 ? dayCost * (ctx.raw / dayTotal) : 0);
                    const segQuotaLabel = formatSegmentQuotaPctLabel(item, ctx.dataset.label, segCost, isProjectFiltered);
                    if (isProjectFiltered) {
                      const segCostFormatted = segCost.toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
                      return `${ctx.dataset.label}: ${formatTokens(ctx.raw)} (${pct}% · $${segCostFormatted} · ${segQuotaLabel})${suffix}`;
                    }
                    return `${ctx.dataset.label}: ${formatTokens(ctx.raw)} (${pct}% · ${segQuotaLabel})${suffix}`;
                  }
                  if (isFuture) {
                    return `${ctx.dataset.label || 'API Tokens'}: Upcoming in cycle · 0 tokens${suffix}`;
                  }
                  const dayCost = data[ctx.dataIndex]?.cost || 0;
                  return `${ctx.dataset.label || 'API Tokens'}: ${formatTokens(ctx.raw)} (${formatDayQuotaPctLabel(item, dayCost)})${suffix}`;
                },
                footer: (items) => {
                  const idx = items[0]?.dataIndex;
                  const item = data[idx];
                  if (!item) return '';
                  const suffix = getCycleItemSuffix(item);
                  if (item.is_future) {
                    if (isCacheMode) return `Total Billed Input: Upcoming in cycle · 0 tokens${suffix}`;
                    if (hasStackedBars) return `Total API Tokens: Upcoming in cycle · 0 tokens${suffix}`;
                    return '';
                  }
                  const footerParts = [];
                  if (isLeverageMode) {
                    if (item.blended_cost_per_mtok != null) {
                      footerParts.push(`Blended: $${Number(item.blended_cost_per_mtok).toFixed(3)}/M tok`);
                    }
                    if (item.top_model_family) {
                      footerParts.push(`Top model: ${item.top_model_family}`);
                    }
                    return footerParts.join(' · ');
                  }
                  if (isCacheMode) {
                    const dayBilledIn = item.billed_input_tokens || 0;
                    footerParts.push(`Total Billed Input: ${formatTokens(dayBilledIn)}${suffix}`);
                  } else if (hasStackedBars) {
                    const dayTokens = item.tokens || 0;
                    const dayCost = item.cost || 0;
                    footerParts.push(`Total API Tokens: ${formatTokens(dayTokens)} (${formatDayQuotaPctLabel(item, dayCost)})${suffix}`);
                  }
                  if ((item.billed_input_tokens || 0) > 0) {
                    const hitRate = Number(item.cache_hit_rate || 0).toFixed(1);
                    const saved = Number(item.cache_savings_cost || 0).toFixed(2);
                    footerParts.push(`Cache Hit: ${hitRate}% ($${saved} saved)`);
                  }
                  return footerParts.join('\n');
                },
                afterBody: (items) => {
                  if (!items || items.length === 0) return [];
                  const idx = items[0]?.dataIndex;
                  if (idx === undefined || idx === null) return [];
                  return formatResetTooltipLines(resetsByIndex[idx]);
                }
              }
            }
          },
          scales: scalesConfig
        }
      });
      velocityChart = timelineChart;
      window.velocityChart = timelineChart;
    }

    function renderHourlyTimelineChart(hourlySeries) {
      const canvas = document.getElementById('timelineChart');
      if (!canvas || !canvas.getContext) return;
      const series = Array.isArray(hourlySeries) ? hourlySeries : [];
      const labels = series.map(h => {
        if (!h.hour_key) return '';
        const parts = h.hour_key.split('T');
        if (parts.length > 1) {
          const datePart = parts[0].slice(5);
          return `${datePart} ${parts[1]}:00`;
        }
        return h.hour_key;
      });

      const billedTokens = series.map(h => h.billed_tokens || 0);
      const estTokens = series.map(h => h.est_tokens || 0);
      const costs = series.map(h => h.billed_cost || 0);
      const steps = series.map(h => h.step_count || 0);

      const datasets = [
        {
          label: 'Billed Tokens / Hr (TPH)',
          type: 'bar',
          data: billedTokens,
          backgroundColor: 'rgba(99, 102, 241, 0.65)',
          borderColor: '#6366f1',
          borderWidth: 1,
          borderRadius: 4,
          yAxisID: 'y',
          order: 3
        },
        {
          label: 'Context Growth (Tokens / Hr)',
          type: 'bar',
          data: estTokens,
          backgroundColor: 'rgba(56, 189, 248, 0.4)',
          borderColor: '#38bdf8',
          borderWidth: 1,
          borderRadius: 4,
          yAxisID: 'y',
          order: 4
        },
        {
          label: 'Est. API Value ($)',
          data: costs,
          type: 'line',
          borderColor: '#f43f5e',
          backgroundColor: '#f43f5e',
          borderWidth: 2,
          tension: 0.3,
          pointRadius: 2,
          pointHoverRadius: 4,
          yAxisID: 'yCost',
          order: 1
        },
        {
          label: 'Steps',
          data: steps,
          type: 'line',
          borderColor: '#e0e7ff',
          backgroundColor: '#e0e7ff',
          borderWidth: 2,
          borderDash: [4, 4],
          tension: 0.3,
          pointRadius: 2,
          pointHoverRadius: 4,
          yAxisID: 'y1',
          order: 2
        }
      ];

      timelineChart = upsertChart(timelineChart, canvas, {
        type: 'bar',
        data: {
          labels: labels,
          datasets: datasets
        },
        options: {
          animation: false,
          animations: false,
          responsive: true,
          maintainAspectRatio: false,
          interaction: { mode: 'index', intersect: false },
          plugins: {
            legend: {
              labels: {
                color: '#9ca3af',
                font: { size: 10 },
                usePointStyle: true,
                boxWidth: 8
              }
            },
            tooltip: {
              callbacks: {
                title: (items) => {
                  if (!items || items.length === 0) return '';
                  const idx = items[0].dataIndex;
                  const item = series[idx];
                  if (!item) return items[0].label || '';
                  return `Hour: ${item.hour_key || items[0].label}`;
                },
                afterBody: (items) => {
                  if (!items || items.length === 0) return '';
                  const idx = items[0].dataIndex;
                  const item = series[idx];
                  if (!item) return '';
                  const bTpm = item.billed_tpm != null ? item.billed_tpm : Math.round((item.billed_tokens || 0) / 60);
                  const eTpm = item.est_tpm != null ? item.est_tpm : Math.round((item.est_tokens || 0) / 60);
                  return `Throughput: ~${formatTokens(Math.round(bTpm))} Billed TPM · ~${formatTokens(Math.round(eTpm))} Context TPM`;
                }
              }
            }
          },
          scales: {
            x: {
              grid: { color: '#1f2937' },
              ticks: { color: '#9ca3af', maxTicksLimit: 12, font: { size: 10 } }
            },
            y: {
              type: 'linear',
              position: 'left',
              beginAtZero: true,
              grid: { color: '#1f2937' },
              ticks: { color: '#9ca3af', callback: v => formatTokens(v), font: { size: 10 } },
              title: { display: true, text: 'Tokens / Hour (TPH)', color: '#6b7280', font: { size: 10 } }
            },
            y1: {
              type: 'linear',
              position: 'right',
              beginAtZero: true,
              grid: { drawOnChartArea: false },
              ticks: { color: '#e0e7ff', font: { size: 10 }, precision: 0 },
              title: { display: true, text: 'Steps', color: '#e0e7ff', font: { size: 10 } }
            },
            yCost: {
              type: 'linear',
              position: 'right',
              beginAtZero: true,
              grid: { drawOnChartArea: false },
              ticks: {
                color: '#f43f5e',
                callback: v => '$' + v.toFixed(2),
                font: { size: 10 }
              },
              title: { display: true, text: 'Cost ($)', color: '#f43f5e', font: { size: 10 } }
            }
          }
        }
      });
      velocityChart = timelineChart;
      window.velocityChart = timelineChart;
    }

    function formatWorkflowPct(val) {
      return val != null ? `${Number(val).toFixed(1)}%` : '—';
    }

    function updateWorkflowToggleButtons() {
      const activeCls = 'px-2 py-0.5 rounded-md bg-brand-600 text-white font-medium shadow-sm text-[11px] whitespace-nowrap outline-none focus:outline-none';
      const inactiveCls = 'px-2 py-0.5 rounded-md text-gray-400 hover:text-white text-[11px] whitespace-nowrap outline-none focus:outline-none';
      const bucketMap = {
        small: 'wfBucketSmall',
        medium: 'wfBucketMedium',
        large: 'wfBucketLarge',
        zero_edit: 'wfBucketZero',
        all: 'wfBucketAll'
      };
      for (const [b, id] of Object.entries(bucketMap)) {
        const el = document.getElementById(id);
        if (el) el.className = currentWorkflowBucket === b ? activeCls : inactiveCls;
      }
      const daysMap = {
        '30': 'wfDays30',
        '90': 'wfDays90',
        'all': 'wfDaysAll'
      };
      for (const [d, id] of Object.entries(daysMap)) {
        const el = document.getElementById(id);
        if (el) el.className = String(currentWorkflowDays) === d ? activeCls : inactiveCls;
      }
    }

    let workflowRoiReqSeq = 0;
    let workflowRoiAbortController = null;

    async function fetchAndRenderWorkflowRoi() {
      updateWorkflowToggleButtons();
      const reqSeq = ++workflowRoiReqSeq;
      if (workflowRoiAbortController) {
        try { workflowRoiAbortController.abort(); } catch (_) {}
        workflowRoiAbortController = null;
      }
      const controller = typeof AbortController !== 'undefined' ? new AbortController() : null;
      workflowRoiAbortController = controller;
      const expectedProject = currentProject;
      const expectedDays = currentWorkflowDays;
      const expectedBucket = currentWorkflowBucket;
      try {
        const url = TIER2_SECTIONS.workflowRoi.getUrl(buildDashboardQueryParams());
        const opts = controller ? { signal: controller.signal } : undefined;
        const data = await fetchJson(url, opts);
        if (
          reqSeq !== workflowRoiReqSeq ||
          expectedProject !== currentProject ||
          expectedDays !== currentWorkflowDays ||
          expectedBucket !== currentWorkflowBucket
        ) {
          return;
        }
        if (data) {
          lastTier2FetchAt['workflowRoi'] = Date.now();
          staleTier2Keys.delete('workflowRoi');
          clearTier2CooldownTimer('workflowRoi');
          renderWorkflowRoi(data);
        }
      } catch (err) {
        if (err && (err.name === 'AbortError' || err.code === 20)) return;
        if (reqSeq !== workflowRoiReqSeq) return;
        console.error('Failed to load /api/workflow-roi', err);
      } finally {
        if (controller && workflowRoiAbortController === controller) {
          workflowRoiAbortController = null;
        }
      }
    }

    window.setWorkflowBucket = function(bucket) {
      currentWorkflowBucket = String(bucket || 'medium');
      return fetchAndRenderWorkflowRoi();
    };

    window.setWorkflowDays = function(days) {
      currentWorkflowDays = String(days || '30');
      return fetchAndRenderWorkflowRoi();
    };

    function renderWorkflowRoi(data) {
      if (!data || typeof data !== 'object') return;
      if (data.bucket) currentWorkflowBucket = String(data.bucket);
      if (data.days === null) currentWorkflowDays = 'all';
      else if (data.days != null) currentWorkflowDays = String(data.days);
      updateWorkflowToggleButtons();

      const hintEl = document.getElementById('wfAllBucketHint');
      if (hintEl) {
        hintEl.className = currentWorkflowBucket === 'all'
          ? 'mb-2 px-3 py-1.5 rounded-md bg-amber-950/40 border border-amber-500/30 text-[11px] text-amber-300'
          : 'hidden mb-2 px-3 py-1.5 rounded-md bg-amber-950/40 border border-amber-500/30 text-[11px] text-amber-300';
      }

      const tbody = document.getElementById('workflowCohortTableBody');
      if (tbody) {
        const cohorts = Array.isArray(data.cohorts) ? data.cohorts : [];
        if (cohorts.length === 0) {
          tbody.innerHTML = '<tr><td colspan="11" class="py-4 text-center text-gray-500">No workflow trees in this window/bucket.</td></tr>';
        } else {
          tbody.innerHTML = cohorts.map(c => {
            const cohortLabel = escapeModelText(c.cohort || 'direct');
            const prePost = `${Number(c.pre_edit_pairing_min || 0).toFixed(1)}/${Number(c.post_edit_pairing_min || 0).toFixed(1)}m`;
            const cost1k = c.cost_per_1k_lines != null ? `$${Number(c.cost_per_1k_lines).toFixed(2)}` : '—';
            const steering = (c.post_edit_defect_rate != null || c.post_edit_rework_rate != null)
              ? `${formatWorkflowPct(c.post_edit_defect_rate)} / ${formatWorkflowPct(c.post_edit_rework_rate)}`
              : '—';
            const git7d = c.git_survival_7d_rate != null ? formatWorkflowPct(c.git_survival_7d_rate) : '—';
            const verifyTitle = c.first_pass_verify_rate != null ? `First-pass verify: ${Number(c.first_pass_verify_rate).toFixed(1)}%` : '';
            return `<tr class="hover:bg-dark-800/60">
              <td class="py-1.5 px-2.5 font-mono text-white">${cohortLabel}</td>
              <td class="py-1.5 px-2 text-right font-mono">${Number(c.trees || 0).toLocaleString()}</td>
              <td class="py-1.5 px-2 text-right font-mono">${c.agent_per_pairing != null ? `${Number(c.agent_per_pairing).toFixed(2)}x` : '—'}</td>
              <td class="py-1.5 px-2 text-right font-mono">${Number(c.tools_per_prompt || 0).toFixed(1)}</td>
              <td class="py-1.5 px-2 text-right font-mono text-cyan-300/90">${prePost}</td>
              <td class="py-1.5 px-2 text-right font-mono" title="${escapeModelText(verifyTitle)}">${formatWorkflowPct(c.verify_pass_rate)}</td>
              <td class="py-1.5 px-2 text-right font-mono">${c.edits_per_file != null ? Number(c.edits_per_file).toFixed(2) : '—'}</td>
              <td class="py-1.5 px-2 text-right font-mono">${cost1k}</td>
              <td class="py-1.5 px-2 text-right font-mono text-amber-300">${Number(c.overhead_cost_pct || 0).toFixed(1)}%</td>
              <td class="py-1.5 px-2 text-right font-mono">${steering}</td>
              <td class="py-1.5 px-2 text-right font-mono text-emerald-300">${git7d}</td>
            </tr>`;
          }).join('');
        }
      }

      const gf = data.goldfish_summary || {};
      const elGfRuns = document.getElementById('wfGoldfishRuns');
      if (elGfRuns) elGfRuns.textContent = `${Number(gf.runs_per_tree || 0).toFixed(1)} runs/tree`;
      const elGfShare = document.getElementById('wfGoldfishShare');
      if (elGfShare) elGfShare.textContent = `${Number(gf.cost_share_pct || 0).toFixed(1)}% cost`;
      const elGfCatch = document.getElementById('wfGoldfishCatchRate');
      if (elGfCatch) {
        const catchStr = gf.catch_rate != null ? `${Number(gf.catch_rate).toFixed(1)}% catch` : '— catch';
        elGfCatch.textContent = catchStr;
        const r1 = gf.round1_pass_rate != null ? `${Number(gf.round1_pass_rate).toFixed(1)}%` : '—';
        elGfCatch.title = `Round-1 pass rate: ${r1} · Blockers: ${gf.total_blockers || 0} · Majors: ${gf.total_majors || 0}`;
      }

      const canvas = document.getElementById('workMixChart');
      const weekly = Array.isArray(data.work_mix_weekly) ? data.work_mix_weekly : [];
      if (canvas && typeof canvas.getContext === 'function') {
        workMixChart = upsertChart(workMixChart, canvas, {
          type: 'bar',
          data: {
            labels: weekly.map(w => w.week || ''),
            datasets: [
              {
                label: 'Zero-edit Trees',
                type: 'bar',
                stack: 'mix',
                data: weekly.map(w => Number(w.zero_edit_trees || 0)),
                backgroundColor: 'rgba(148, 163, 184, 0.55)',
                borderColor: '#94a3b8',
                borderWidth: 1,
                yAxisID: 'y',
                order: 2
              },
              {
                label: 'Execution Trees',
                type: 'bar',
                stack: 'mix',
                data: weekly.map(w => Number(w.exec_trees || 0)),
                backgroundColor: 'rgba(99, 102, 241, 0.7)',
                borderColor: '#6366f1',
                borderWidth: 1,
                yAxisID: 'y',
                order: 2
              },
              {
                label: 'Goldfish Cost %',
                type: 'line',
                data: weekly.map(w => Number(w.goldfish_cost_pct || 0)),
                borderColor: '#f59e0b',
                backgroundColor: '#f59e0b',
                borderWidth: 2,
                borderDash: [5, 4],
                pointStyle: 'triangle',
                pointRadius: 3,
                yAxisID: 'yPct',
                order: 1
              }
            ]
          },
          options: {
            animation: false,
            animations: false,
            responsive: true,
            maintainAspectRatio: false,
            interaction: { mode: 'index', intersect: false },
            plugins: {
              legend: {
                labels: { color: '#9ca3af', font: { size: 10 }, usePointStyle: true, boxWidth: 8 }
              }
            },
            scales: {
              x: {
                stacked: true,
                grid: { color: '#1f2937' },
                ticks: { color: '#9ca3af', font: { size: 10 } }
              },
              y: {
                type: 'linear',
                position: 'left',
                stacked: true,
                beginAtZero: true,
                grid: { color: '#1f2937' },
                ticks: { color: '#9ca3af', precision: 0, font: { size: 10 } },
                title: { display: true, text: 'Trees / Week', color: '#9ca3af', font: { size: 10 } }
              },
              yPct: {
                type: 'linear',
                position: 'right',
                min: 0,
                max: 100,
                stacked: false,
                grid: { drawOnChartArea: false },
                ticks: { color: '#f59e0b', callback: v => `${v}%`, font: { size: 10 } },
                title: { display: true, text: 'Goldfish Cost %', color: '#f59e0b', font: { size: 10 } }
              }
            }
          }
        });
      }
    }

    function escapeModelText(str) {
      return String(str ?? '')
        .replace(/&/g, '&amp;')
        .replace(/</g, '&lt;')
        .replace(/>/g, '&gt;')
        .replace(/"/g, '&quot;')
        .replace(/'/g, '&#39;');
    }

    function renderModelsChart(models) {
      if (models !== undefined) {
        lastModelsData = Array.isArray(models) ? models : [];
      }
      const rawModels = Array.isArray(lastModelsData) ? lastModelsData : [];
      const canvas = document.getElementById('modelsChart');
      const legendEl = document.getElementById('modelsLegend');
      const footerEl = document.getElementById('modelsFooterNote');
      if (!canvas) return;

      const activeModels = [];
      const legacyModels = [];
      for (const m of rawModels) {
        if (isLegacyModelJs(m?.model_name, m?.is_legacy)) {
          legacyModels.push(m);
        } else {
          activeModels.push(m);
        }
      }

      let filteredModels = rawModels;
      let hiddenLegacyCount = 0;
      let hiddenLegacyTokens = 0;
      let usedLegacyFallback = false;

      if (currentModelLegacyMode === 'active') {
        if (activeModels.length > 0) {
          filteredModels = activeModels;
          hiddenLegacyCount = legacyModels.length;
          hiddenLegacyTokens = legacyModels.reduce((acc, m) => acc + (Number(m?.tokens) || 0), 0);
        } else if (rawModels.length > 0) {
          filteredModels = rawModels;
          usedLegacyFallback = true;
        } else {
          filteredModels = [];
        }
      }

      const groupedMap = new Map();
      for (const m of filteredModels) {
        const rawLabel = currentModelGroupMode === 'family'
          ? getModelFamilyJs(m?.model_name, m?.model_family)
          : String(m?.model_name || 'Unknown');
        const label = formatModelChartLabel(rawLabel);
        const tok = Number(m?.tokens) || 0;
        const stp = Number(m?.steps) || 0;
        const existing = groupedMap.get(label);
        if (existing) {
          existing.tokens += tok;
          existing.steps += stp;
        } else {
          groupedMap.set(label, { label, rawLabel, tokens: tok, steps: stp, isOther: false });
        }
      }
      const grouped = Array.from(groupedMap.values());

      const rolled = rollupTopNWithOther(grouped, {
        maxItems: 5,
        minSharePct: 1.5,
        getValue: (m) => m.tokens,
        buildOther: (tail, sum) => ({
          label: 'Other (' + tail.length + ')',
          rawLabel: tail.map((t) => t.label).join(', '),
          tokens: sum,
          steps: tail.reduce((a, b) => a + (b.steps || 0), 0),
          isOther: true
        })
      });

      const slices = rolled.items;
      const totalTokens = rolled.totalValue;
      const labels = slices.map((item) => item.label);
      const data = slices.map((item) => item.tokens);
      const colors = slices.map((item, idx) =>
        item.isOther ? OTHER_SLATE_COLOR : getDistinctPaletteColor(idx, MODEL_CHART_PALETTE)
      );

      modelsChart = upsertChart(modelsChart, canvas, {
        type: 'doughnut',
        data: {
          labels: labels,
          datasets: [{
            data: data,
            backgroundColor: colors,
            borderColor: '#111827',
            borderWidth: 2
          }]
        },
        options: {
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          animations: false,
          cutout: '65%',
          plugins: {
            legend: { display: false },
            tooltip: {
              callbacks: {
                label: (ctx) => {
                  const val = Number(ctx.raw) || 0;
                  const pct = totalTokens > 0 ? ((val / totalTokens) * 100).toFixed(1) : '0.0';
                  return ` ${ctx.label}: ${pct}% (${formatTokens(val)} tokens)`;
                }
              }
            }
          }
        }
      });

      if (legendEl) {
        if (slices.length === 0) {
          legendEl.innerHTML = '<div class="text-xs text-gray-500">No model token data recorded</div>';
        } else {
          legendEl.innerHTML = slices.map((item, idx) => {
            const pct = totalTokens > 0 ? ((item.tokens / totalTokens) * 100).toFixed(1) : '0.0';
            const safeLabel = escapeModelText(item.label);
            const safeTitle = escapeModelText(item.rawLabel || item.label);
            return `
              <div class="flex items-center justify-between gap-2 text-xs leading-tight">
                <div class="flex items-center gap-2 min-w-0">
                  <span class="w-2.5 h-2.5 rounded-full shrink-0" style="background-color: ${colors[idx]}"></span>
                  <span class="text-gray-200 truncate" title="${safeTitle}">${safeLabel}</span>
                </div>
                <div class="flex items-center gap-3 shrink-0 font-mono text-[11px] tabular-nums">
                  <span class="text-gray-300 font-medium w-12 text-right">${pct}%</span>
                  <span class="text-gray-400 w-16 text-right">${formatTokens(item.tokens)}</span>
                </div>
              </div>
            `;
          }).join('');
        }
      }

      if (footerEl) {
        if (usedLegacyFallback) {
          footerEl.innerHTML = '<span>Showing legacy models (no active models recorded)</span>';
        } else if (hiddenLegacyCount > 0) {
          const totalAllTokens = rawModels.reduce((acc, m) => acc + (Number(m?.tokens) || 0), 0);
          const hiddenPct = totalAllTokens > 0 ? ((hiddenLegacyTokens / totalAllTokens) * 100).toFixed(1) : '0.0';
          footerEl.innerHTML = `
            <span>Hiding ${hiddenLegacyCount} legacy model${hiddenLegacyCount === 1 ? '' : 's'} (${hiddenPct}% tokens)</span>
            <button onclick="window.setModelLegacyMode('all')" class="text-brand-400 hover:text-brand-300 font-medium transition whitespace-nowrap">Show all</button>
          `;
        } else if (currentModelLegacyMode === 'all' && legacyModels.length > 0) {
          footerEl.innerHTML = `
            <span>Showing all ${rawModels.length} models (${legacyModels.length} legacy)</span>
            <button onclick="window.setModelLegacyMode('active')" class="text-brand-400 hover:text-brand-300 font-medium transition whitespace-nowrap">Active only</button>
          `;
        } else if (rawModels.length > 0) {
          const unit = currentModelGroupMode === 'family' ? 'families' : 'variants';
          footerEl.innerHTML = `<span>Showing ${grouped.length} active ${unit}</span>`;
        } else {
          footerEl.innerHTML = '<span>No model usage recorded</span>';
        }
      }
    }

    function renderProjectCostSection(costData, currentProject) {
      if (!costData) return;
      allProjectCostData = costData;
      const projects = costData.projects || [];
      const totalCost = costData.total_cost || 0;

      // Header Subtitle
      const costSub = document.getElementById('costProjectSub');
      const isFiltered = Boolean(currentProject && currentProject !== 'all');

      if (costSub) {
        if (isFiltered) {
          costSub.textContent = `Filtered to ${currentProject} • Non-selected projects de-emphasized in grayscale`;
        } else {
          costSub.textContent = 'Cumulative API cost and resource attribution across workspaces';
        }
      }

      // Total Spend / Tokens KPI Stat Callout
      const totalTokens = projects.reduce((acc, p) => acc + (p.tokens || 0), 0);
      const selProj = projects.find(p => p.project === currentProject);
      const headerValEl = document.getElementById('projectCostHeaderValue');
      const headerLabelEl = document.getElementById('projectCostHeaderLabel');

      if (headerValEl && headerLabelEl) {
        if (currentProjectMetric === 'cost') {
          if (isFiltered) {
            const costVal = selProj ? selProj.cost : (costData.filtered_project_cost || 0);
            headerValEl.textContent = '$' + costVal.toFixed(2);
            headerLabelEl.textContent = `${currentProject} SPEND (${selProj ? selProj.percentage : 0}%)`;
          } else {
            headerValEl.textContent = '$' + totalCost.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
            headerLabelEl.textContent = 'TOTAL SPEND';
          }
        } else {
          if (isFiltered) {
            const tokVal = selProj ? selProj.tokens : 0;
            const pctTok = totalTokens > 0 ? (tokVal / totalTokens * 100).toFixed(1) : '0';
            headerValEl.textContent = formatTokens(tokVal);
            headerLabelEl.textContent = `${currentProject} TOKENS (${pctTok}%)`;
          } else {
            headerValEl.textContent = formatTokens(totalTokens);
            headerLabelEl.textContent = 'TOTAL TOKENS';
          }
        }
      }

      const elCountBadge = document.getElementById('projectCountBadge');
      if (elCountBadge) {
        elCountBadge.textContent = `${projects.length} project${projects.length === 1 ? '' : 's'}`;
      }

      const isCost = (currentProjectMetric === 'cost');

      // 1. Chart.js Horizontal Bar Chart
      const chartCanvas = document.getElementById('projectCostChart');
      if (chartCanvas && typeof chartCanvas.getContext === 'function') {
        const sortedProjects = projects.slice().sort((a, b) => {
          const va = isCost ? (a.cost || 0) : (a.tokens || 0);
          const vb = isCost ? (b.cost || 0) : (b.tokens || 0);
          return vb - va;
        });

        const collapsedRollup = rollupTopNWithOther(sortedProjects, {
          maxItems: 8,
          minSharePct: 1.5,
          getValue: p => isCost ? (p.cost || 0) : (p.tokens || 0),
          keepItem: p => isFiltered && p.project === currentProject,
          buildOther: (tail) => {
            const tailCost = tail.reduce((a, b) => a + (b.cost || 0), 0);
            return {
              project: 'Other (' + tail.length + ' projects)',
              cost: tailCost,
              tokens: tail.reduce((a, b) => a + (b.tokens || 0), 0),
              sessions: tail.reduce((a, b) => a + (b.sessions || 0), 0),
              percentage: totalCost > 0 ? Number((tailCost / totalCost * 100).toFixed(1)) : 0,
              isOther: true,
              _otherCount: tail.length
            };
          }
        });

        const hasTail = collapsedRollup.otherCount > 0;
        const displayProjects = showAllProjects ? sortedProjects : collapsedRollup.items;

        const showAllBtn = document.getElementById('projectShowAllBtn');
        if (showAllBtn) {
          if (hasTail || (showAllProjects && sortedProjects.length > 8)) {
            showAllBtn.classList.remove('hidden');
            showAllBtn.textContent = showAllProjects ? 'Top 8 + Other' : `Show all (${sortedProjects.length})`;
          } else {
            showAllBtn.classList.add('hidden');
          }
        }

        const chartInner = document.getElementById('projectCostChartInner');
        if (chartInner) {
          chartInner.style.height = Math.max(260, displayProjects.length * 28) + 'px';
        }

        const labels = displayProjects.map(p => p.project);
        const dataValues = isCost ? displayProjects.map(p => p.cost) : displayProjects.map(p => p.tokens);

        const backgroundColors = [];
        const borderColors = [];
        const borderWidths = [];

        displayProjects.forEach((p, idx) => {
          const baseColor = p.isOther ? OTHER_SLATE_COLOR : getProjectColor(p.project, idx);
          const isSelected = isFiltered && !p.isOther && (p.project === currentProject);

          if (!isFiltered) {
            // Normal state: all projects vibrant
            backgroundColors.push(colorWithAlpha(baseColor, 0.8));
            borderColors.push(baseColor);
            borderWidths.push(1);
          } else if (isSelected) {
            // Active selected project: intense highlight
            backgroundColors.push(baseColor);
            borderColors.push('#ffffff');
            borderWidths.push(2);
          } else {
            // Other projects: GRAYSCALE
            backgroundColors.push('rgba(75, 85, 99, 0.35)');
            borderColors.push('#4b5563');
            borderWidths.push(1);
          }
        });

        projectCostChart = upsertChart(projectCostChart, chartCanvas, {
          type: 'bar',
          data: {
            labels: labels,
            datasets: [{
              data: dataValues,
              backgroundColor: backgroundColors,
              borderColor: borderColors,
              borderWidth: borderWidths,
              borderRadius: 4
            }]
          },
          options: {
            indexAxis: 'y',
            responsive: true,
            maintainAspectRatio: false,
            animation: false,
            animations: false,
            plugins: {
              legend: { display: false },
              tooltip: {
                callbacks: {
                  label: (ctx) => {
                    const p = displayProjects[ctx.dataIndex];
                    if (!p) return '';
                    if (isCost) {
                      const costStr = '$' + ctx.raw.toLocaleString(undefined, { minimumFractionDigits: 2, maximumFractionDigits: 2 });
                      return ` ${costStr} (${p.percentage}% share • ${p.sessions} sessions • ${formatTokens(p.tokens)} API tokens)`;
                    } else {
                      const tokShare = totalTokens > 0 ? (p.tokens / totalTokens * 100).toFixed(1) : '0';
                      return ` ${formatTokens(ctx.raw)} API tokens (${tokShare}% share • $${p.cost.toFixed(2)} • ${p.sessions} sessions)`;
                    }
                  }
                }
              }
            },
            onClick: (evt, elements) => {
              if (elements && elements.length > 0) {
                const idx = elements[0].index;
                const clickedItem = displayProjects[idx];
                if (clickedItem && clickedItem.isOther) {
                  window.toggleProjectShowAll(true);
                  return;
                }
                const clickedProject = labels[idx];
                if (currentProject === clickedProject) {
                  window.handleProjectChange('all');
                } else {
                  window.handleProjectChange(clickedProject);
                }
              }
            },
            scales: {
              x: {
                beginAtZero: true,
                grid: { color: '#1f2937' },
                ticks: {
                  color: '#9ca3af',
                  font: { size: 10 },
                  callback: v => isCost ? ('$' + (v >= 1000 ? (v / 1000).toFixed(1) + 'k' : v.toFixed(v < 10 ? 2 : 0))) : formatTokens(v)
                }
              },
              y: {
                grid: { display: false },
                ticks: {
                  color: (ctx) => {
                    const item = displayProjects[ctx.index];
                    const label = labels[ctx.index];
                    if (item && item.isOther) return '#94a3b8';
                    if (!isFiltered) return '#e5e7eb';
                    return label === currentProject ? '#ffffff' : '#6b7280';
                  },
                  font: (ctx) => {
                    const item = displayProjects[ctx.index];
                    const label = labels[ctx.index];
                    const isSelected = isFiltered && !(item && item.isOther) && label === currentProject;
                    return {
                      size: 11,
                      weight: isSelected ? 'bold' : 'normal'
                    };
                  }
                }
              }
            }
          }
        });
      }

      // 2. Top Cost Drivers Table
      const subEl = document.getElementById('topCostDriversSub');
      if (subEl) {
        if (currentProject && currentProject !== 'all') {
          subEl.textContent = `Highest-expenditure conversations in ${currentProject}`;
        } else {
          subEl.textContent = 'Highest-expenditure conversations across all projects';
        }
      }

      const scopeBadge = document.getElementById('topCostScopeBadge');
      if (scopeBadge) {
        if (currentProject && currentProject !== 'all') {
          scopeBadge.textContent = currentProject;
          scopeBadge.className = 'text-[11px] font-mono px-2 py-0.5 rounded bg-brand-500/20 border border-brand-500/40 text-brand-300';
        } else {
          scopeBadge.textContent = 'Global Top 6';
          scopeBadge.className = 'text-[11px] font-mono px-2 py-0.5 rounded bg-dark-800 border border-dark-700 text-gray-300';
        }
      }

      const topSessions = costData.top_sessions || [];
      const countBadge = document.getElementById('topCostCountBadge');
      if (countBadge) {
        countBadge.textContent = `${topSessions.length} session${topSessions.length === 1 ? '' : 's'}`;
      }

      const tbody = document.getElementById('topCostDriversBody');
      if (tbody) {
        tbody.innerHTML = '';
        if (topSessions.length === 0) {
          tbody.innerHTML = '<tr><td colspan="6" class="py-6 text-center text-gray-500 font-mono text-xs">No sessions recorded</td></tr>';
        } else {
          const isStatic = isStaticExportMode();
          topSessions.forEach(s => {
            const tr = document.createElement('tr');
            tr.className = 'hover:bg-dark-800/60 transition';
            const hasSubagents = (s.subagent_count && s.subagent_count > 0);
            const subagentBadge = hasSubagents
              ? ` <span class="px-1.5 py-0.2 rounded text-[9px] font-mono font-semibold bg-pink-950/80 text-pink-300 border border-pink-500/40 inline-flex items-center shrink-0">+${s.subagent_count}</span>`
              : '';
            const costTooltip = hasSubagents
              ? `Local: $${(s.local_cost != null ? s.local_cost : s.billed_cost).toFixed(2)} · Fleet: $${s.billed_cost.toFixed(2)}`
              : `$${s.billed_cost.toFixed(2)}`;
            const titleTooltip = hasSubagents
              ? `${s.title} (+${s.subagent_count} sub-agents) · ${costTooltip}`
              : s.title;

            tr.innerHTML = `
              <td class="py-2 px-2 font-medium text-white max-w-[160px]" title="${titleTooltip}">
                <div class="flex items-center space-x-1.5 min-w-0">
                  <span class="truncate">${s.title}</span>
                  ${subagentBadge}
                </div>
              </td>
              <td class="py-2 px-2 whitespace-nowrap"><span class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-dark-900 border border-dark-700 text-gray-300">${s.project}</span></td>
              <td class="py-2 px-2 align-middle">${formatModelBadgeHtml(s.model_name, s.models_used)}</td>
              <td class="py-2 px-2 text-right font-semibold text-indigo-400 font-mono text-[11px]" title="${formatTokens(s.disk_tokens || 0)} disk footprint">${formatTokens(s.tokens || s.total_tokens)}</td>
              <td class="py-2 px-2 text-right font-mono font-bold text-rose-400 text-[11px]" title="${costTooltip}">$${s.billed_cost.toFixed(2)}</td>
              <td class="py-2 px-2 text-center">
                ${isStatic ? '' : `<button onclick="inspectSession('${s.id}')" class="px-2 py-0.5 rounded bg-brand-600/80 hover:bg-brand-600 text-[10px] font-medium text-white transition">Inspect</button>`}
              </td>
            `;
            tbody.appendChild(tr);
          });
        }
      }
    }

    function setToolFilter(filter) {
      currentToolFilter = filter;
      const btnAll = document.getElementById('toolBtnAll');
      const btnNative = document.getElementById('toolBtnNative');
      const btnMcp = document.getElementById('toolBtnMcp');
      const btnClasses = {
        active: 'px-2.5 py-1 rounded bg-brand-600 text-white font-medium shadow transition',
        inactive: 'px-2.5 py-1 rounded text-gray-400 hover:text-white transition'
      };
      if (btnAll) btnAll.className = filter === 'all' ? btnClasses.active : btnClasses.inactive;
      if (btnNative) btnNative.className = filter === 'native' ? btnClasses.active : btnClasses.inactive;
      if (btnMcp) btnMcp.className = filter === 'mcp' ? btnClasses.active : btnClasses.inactive;
      renderToolsChart(allToolsData);
    }

    function renderToolsChart(tools) {
      const canvas = document.getElementById('toolsChart');
      if (!canvas) return;
      let filtered = tools || [];
      if (currentToolFilter === 'native') {
        filtered = filtered.filter(t => !t.is_mcp);
      } else if (currentToolFilter === 'mcp') {
        filtered = filtered.filter(t => t.is_mcp);
      }

      const top10 = filtered.slice(0, 10);
      const labels = top10.map(t => t.tool_name);
      const data = top10.map(t => t.total_calls);

      const barBg = currentToolFilter === 'mcp' ? 'rgba(6, 182, 212, 0.75)' : 'rgba(245, 158, 11, 0.75)';
      const barBorder = currentToolFilter === 'mcp' ? '#06b6d4' : '#f59e0b';

      toolsChart = upsertChart(toolsChart, canvas, {
        type: 'bar',
        data: {
          labels: labels,
          datasets: [{
            label: 'Calls',
            data: data,
            backgroundColor: barBg,
            borderColor: barBorder,
            borderWidth: 1,
            borderRadius: 4
          }]
        },
        options: {
          indexAxis: 'y',
          responsive: true,
          maintainAspectRatio: false,
          plugins: { legend: { display: false } },
          scales: {
            x: { grid: { color: '#1f2937' }, ticks: { color: '#9ca3af', font: { size: 10 } } },
            y: { grid: { display: false }, ticks: { color: '#e5e7eb', font: { size: 11, family: 'monospace' } } }
          }
        }
      });
    }

    function renderMcpSection(mcpData) {
      allMcpData = Array.isArray(mcpData) ? mcpData : [];
      const canvas = document.getElementById('mcpServerChart');
      const showAllBtn = document.getElementById('mcpShowAllBtn');
      if (!canvas || allMcpData.length === 0) {
        if (showAllBtn) showAllBtn.classList.add('hidden');
        return;
      }

      const MCP_PALETTE = ['#06b6d4', '#3b82f6', '#10b981', '#f59e0b', '#ec4899', '#8b5cf6', '#a855f7', '#64748b'];
      const sortedServers = allMcpData.slice().sort((a, b) => (b.calls || 0) - (a.calls || 0));
      const collapsedRollup = rollupTopNWithOther(sortedServers, {
        maxItems: 6,
        minSharePct: 1.5,
        getValue: s => s.calls || 0,
        buildOther: (tail, sumCalls) => ({
          server: 'Other (' + tail.length + ' servers)',
          calls: sumCalls,
          isOther: true
        })
      });

      const hasTail = collapsedRollup.otherCount > 0;
      const displayServers = showAllMcpServers ? sortedServers : collapsedRollup.items;

      if (showAllBtn) {
        if (hasTail || showAllMcpServers) {
          showAllBtn.classList.remove('hidden');
          showAllBtn.textContent = showAllMcpServers ? 'Top 6 + Other' : `Show all (${allMcpData.length})`;
        } else {
          showAllBtn.classList.add('hidden');
        }
      }

      const chartInner = document.getElementById('mcpServerChartInner');
      if (chartInner) {
        chartInner.style.height = Math.max(200, displayServers.length * 28) + 'px';
      }

      const labels = displayServers.map(s => s.server);
      const data = displayServers.map(s => s.calls);
      const itemColors = displayServers.map((s, idx) =>
        s.isOther ? OTHER_SLATE_COLOR : getDistinctPaletteColor(idx, MCP_PALETTE)
      );

      mcpServerChart = upsertChart(mcpServerChart, canvas, {
        type: 'bar',
        data: {
          labels: labels,
          datasets: [{
            data: data,
            backgroundColor: itemColors.map(c => colorWithAlpha(c, 0.8)),
            borderColor: itemColors,
            borderWidth: 1
          }]
        },
        options: {
          indexAxis: 'y',
          responsive: true,
          maintainAspectRatio: false,
          animation: false,
          animations: false,
          plugins: {
            legend: { display: false },
            tooltip: {
              callbacks: {
                label: (ctx) => ` ${ctx.label}: ${ctx.raw.toLocaleString()} calls`
              }
            }
          },
          scales: {
            x: {
              beginAtZero: true,
              grid: { color: '#1f2937' },
              ticks: { color: '#9ca3af', font: { size: 10 } }
            },
            y: {
              grid: { display: false },
              ticks: { color: '#9ca3af', font: { size: 10 } }
            }
          }
        }
      });

      const leg = document.getElementById('mcpServerLegend');
      if (leg) {
        leg.innerHTML = '';
        const totalCalls = allMcpData.reduce((a, b) => a + (b.calls || 0), 0) || 1;
        displayServers.forEach((s, idx) => {
          const pct = (((s.calls || 0) / totalCalls) * 100).toFixed(1);
          const color = itemColors[idx];
          leg.innerHTML += `
            <div class="flex items-center space-x-1.5 min-w-0">
              <div class="w-2.5 h-2.5 rounded-full shrink-0" style="background-color: ${color}"></div>
              <span class="text-gray-300 font-medium min-w-0 flex-1 truncate" title="${s.server}">${s.server}</span>
              <span class="text-gray-400 ml-auto shrink-0 font-mono text-[11px]">${pct}%</span>
            </div>
          `;
        });
      }

      const select = document.getElementById('mcpServerSelect');
      if (select) {
        const prevVal = select.value || 'all';
        select.innerHTML = '<option value="all">All Servers</option>';
        allMcpData.forEach(s => {
          select.innerHTML += `<option value="${s.server}">${s.server} (${s.calls})</option>`;
        });
        if (prevVal !== 'all' && allMcpData.some(s => s.server === prevVal)) {
          select.value = prevVal;
        }
      }

      filterMcpToolsTable();
    }

    function filterMcpToolsTable() {
      const select = document.getElementById('mcpServerSelect');
      const selectedServer = select ? select.value : 'all';
      const tbody = document.getElementById('mcpToolsTableBody');
      if (!tbody) return;
      tbody.innerHTML = '';

      let toolsList = [];
      allMcpData.forEach(s => {
        if (selectedServer === 'all' || selectedServer === s.server) {
          (s.tools || []).forEach(t => {
            toolsList.push({
              server: s.server,
              tool: t.tool,
              calls: t.calls,
              sessions: t.sessions,
              error_rate: t.error_rate
            });
          });
        }
      });

      toolsList.sort((a, b) => b.calls - a.calls);

      if (toolsList.length === 0) {
        tbody.innerHTML = '<tr><td colspan="5" class="py-4 text-center text-gray-500">No MCP tool invocations found</td></tr>';
        return;
      }

      toolsList.forEach(t => {
        const tr = document.createElement('tr');
        tr.className = 'hover:bg-dark-800/50 transition';
        tr.innerHTML = `
          <td class="py-1.5 px-3 font-mono text-cyan-300 font-medium">${t.tool}</td>
          <td class="py-1.5 px-3"><span class="px-2 py-0.5 rounded text-[10px] font-mono bg-dark-700 text-gray-300 border border-dark-600">${t.server}</span></td>
          <td class="py-1.5 px-3 text-right font-semibold text-white">${t.calls.toLocaleString()}</td>
          <td class="py-1.5 px-3 text-right text-gray-400 font-mono">${t.sessions.toLocaleString()}</td>
          <td class="py-1.5 px-3 text-right font-mono ${t.error_rate > 0 ? 'text-rose-400 font-bold' : 'text-emerald-400'}">${t.error_rate.toFixed(1)}%</td>
        `;
        tbody.appendChild(tr);
      });
    }

    function renderCategoryChart(categories) {
      const canvas = document.getElementById('categoryChart');
      if (!canvas || !categories) return;
      const top7 = categories.slice(0, 7);
      const labels = top7.map(c => c.category);
      const data = top7.map(c => c.tokens);
      const colors = ['#10b981', '#6366f1', '#3b82f6', '#f59e0b', '#ec4899', '#8b5cf6', '#64748b'];

      categoryChart = upsertChart(categoryChart, canvas, {
        type: 'bar',
        data: {
          labels: labels,
          datasets: [{
            data: data,
            backgroundColor: colors.map(c => c + 'aa'),
            borderColor: colors,
            borderWidth: 1
          }]
        },
        options: {
          indexAxis: 'y',
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: { display: false },
            tooltip: {
              callbacks: {
                label: (ctx) => ` ${ctx.label}: ${formatTokens(ctx.raw)} tokens`
              }
            }
          },
          scales: {
            x: {
              beginAtZero: true,
              grid: { color: '#1f2937' },
              ticks: { color: '#9ca3af', callback: v => formatTokens(v), font: { size: 10 } }
            },
            y: {
              grid: { display: false },
              ticks: { color: '#9ca3af', font: { size: 10 } }
            }
          }
        }
      });
    }

    function renderPhaseChart(phases) {
      const canvas = document.getElementById('phaseChart');
      if (!canvas || !phases || phases.length === 0) return;

      const labels = phases.map(p => p.phase.charAt(0).toUpperCase() + p.phase.slice(1));
      const data = phases.map(p => p.tokens);
      const colors = {
        'Reasoning': '#6366f1',
        'Discovery': '#f59e0b',
        'Execution': '#10b981',
        'Verification': '#a855f7',
        'Other': '#6b7280'
      };
      const bgColors = labels.map(l => colors[l] || '#6366f1');

      phaseChart = upsertChart(phaseChart, canvas, {
        type: 'bar',
        data: {
          labels: labels,
          datasets: [{
            data: data,
            backgroundColor: bgColors.map(c => c + 'cc'),
            borderColor: bgColors,
            borderWidth: 1
          }]
        },
        options: {
          indexAxis: 'y',
          responsive: true,
          maintainAspectRatio: false,
          plugins: {
            legend: { display: false },
            tooltip: {
              callbacks: {
                label: (ctx) => ` ${ctx.label}: ${formatTokens(ctx.raw)} tokens`
              }
            }
          },
          scales: {
            x: {
              beginAtZero: true,
              grid: { color: '#1f2937' },
              ticks: { color: '#9ca3af', callback: v => formatTokens(v), font: { size: 10 } }
            },
            y: {
              grid: { display: false },
              ticks: { color: '#9ca3af', font: { size: 10 } }
            }
          }
        }
      });

      const leg = document.getElementById('phaseLegend');
      if (leg) {
        leg.innerHTML = '';
        const total = data.reduce((a, b) => a + b, 0) || 1;
        phases.forEach(p => {
          const name = p.phase.charAt(0).toUpperCase() + p.phase.slice(1);
          const pct = ((p.tokens / total) * 100).toFixed(1);
          const color = colors[name] || '#6366f1';
          leg.innerHTML += `
            <div class="flex items-center space-x-1.5">
              <div class="w-2.5 h-2.5 rounded-full shrink-0" style="background-color: ${color}"></div>
              <span class="text-gray-300 font-medium">${name}</span>
              <span class="text-gray-400 ml-auto font-mono text-[11px]">${pct}%</span>
            </div>
          `;
        });
      }
    }

    function renderHotFiles(files) {
      allHotFiles = Array.isArray(files) ? files : [];
      filterHotFiles();
    }

    function setHotFilesTypeFilter(filterType) {
      currentHotFilesFilter = filterType;
      
      const btnClasses = {
        active: 'px-2.5 py-1 rounded-md bg-brand-600 text-white font-medium shadow transition whitespace-nowrap',
        inactive: 'px-2.5 py-1 rounded-md text-gray-400 hover:text-white transition whitespace-nowrap'
      };

      document.getElementById('hfBtnFiles').className = filterType === 'files' ? btnClasses.active : btnClasses.inactive;
      document.getElementById('hfBtnDirs').className = filterType === 'dirs' ? btnClasses.active : btnClasses.inactive;
      document.getElementById('hfBtnAll').className = filterType === 'all' ? btnClasses.active : btnClasses.inactive;

      if (filterType === 'dirs') {
        document.getElementById('hfColViews').textContent = 'Searches';
        document.getElementById('hfColEdits').textContent = 'Listings';
      } else {
        document.getElementById('hfColViews').textContent = 'Views';
        document.getElementById('hfColEdits').textContent = 'Edits';
      }

      filterHotFiles();
    }

    function filterHotFiles() {
      const q = document.getElementById('hotFilesSearch').value.toLowerCase();
      const tbody = document.getElementById('hotFilesTableBody');
      tbody.innerHTML = '';

      let filtered = allHotFiles.filter(f => f.name.toLowerCase().includes(q) || f.path.toLowerCase().includes(q));

      if (currentHotFilesFilter === 'files') {
        filtered = filtered.filter(f => !f.is_dir);
      } else if (currentHotFilesFilter === 'dirs') {
        filtered = filtered.filter(f => f.is_dir);
      }

      for (const f of filtered.slice(0, 40)) {
        const tr = document.createElement('tr');
        tr.className = 'hover:bg-dark-800/60 transition';
        
        let typeBadge = '';
        if (f.is_dir) {
          typeBadge = '<span class="px-2 py-0.5 rounded text-[10px] font-mono bg-amber-950/60 border border-amber-500/30 text-amber-300 flex items-center w-fit space-x-1"><i data-lucide="folder" class="w-2.5 h-2.5 inline mr-1"></i>dir</span>';
        } else {
          const extBadgeClass = f.type === '.ts' ? 'bg-blue-900/60 text-blue-300' :
                               f.type === '.java' ? 'bg-amber-900/60 text-amber-300' :
                               f.type === '.html' ? 'bg-orange-900/60 text-orange-300' :
                               f.type === '.json' ? 'bg-emerald-900/60 text-emerald-300' :
                               f.type === '.md' ? 'bg-purple-900/60 text-purple-300' :
                               'bg-gray-800 text-gray-300';
          typeBadge = `<span class="px-2 py-0.5 rounded text-[10px] font-mono ${extBadgeClass}">${escapeModelText(f.type || 'file')}</span>`;
        }

        const safePath = escapeModelText(f.path);
        const safeName = escapeModelText(f.name);
        const col4Val = f.is_dir ? (f.searches || 0).toLocaleString() : (f.views || 0).toLocaleString();
        const col5Val = f.is_dir ? (currentHotFilesFilter === 'dirs' ? (f.listings || 0).toLocaleString() : '-') : (f.edits || 0).toLocaleString();
        const col5Class = f.is_dir ? (currentHotFilesFilter === 'dirs' ? 'text-gray-400' : 'text-gray-500') : 'text-indigo-300 font-semibold';

        tr.innerHTML = `
          <td class="py-2.5 px-3 font-mono font-medium text-white max-w-xs truncate" title="${safePath}">
            ${f.is_dir ? '📁 ' : '📄 '}${safeName}
          </td>
          <td class="py-2.5 px-3">${typeBadge}</td>
          <td class="py-2.5 px-3 text-right font-semibold text-white">${f.touches.toLocaleString()}</td>
          <td class="py-2.5 px-3 text-right text-gray-400">${col4Val}</td>
          <td class="py-2.5 px-3 text-right ${col5Class}">${col5Val}</td>
          <td class="py-2.5 px-3 text-right text-gray-400">${f.sessions.toLocaleString()}</td>
        `;
        tbody.appendChild(tr);
      }
      if (typeof lucide !== 'undefined' && lucide.createIcons) {
        lucide.createIcons({ root: tbody });
      }
    }

    function _extractItemModelList(item) {
      if (!item || typeof item !== 'object') return [];
      const seen = new Set();
      const result = [];
      const addParts = (raw) => {
        if (!raw) return;
        const arr = Array.isArray(raw) ? raw : String(raw).split(',');
        for (const chunk of arr) {
          const subParts = String(chunk).split(/\s*(?:→|➔|->)\s*/);
          for (const p of subParts) {
            const clean = p.trim();
            if (!clean || clean === '...' || clean === '…') continue;
            if (!seen.has(clean)) {
              seen.add(clean);
              result.push(clean);
            }
          }
        }
      };
      addParts(item.models_used);
      addParts(item.model_name);
      return result;
    }

    const loadedSubagentsCache = new Map();
    const inFlightSubagentFetches = new Map();
    const MAX_AUTO_EXPAND_SUBAGENT_FETCHES = 4;
    let convSearchDebounceTimer = null;

    window.onConvSearchInput = function() {
      clearTimeout(convSearchDebounceTimer);
      convSearchDebounceTimer = setTimeout(() => filterConversations(), 150);
    };

    function getSubagentCacheSig(c) {
      return `${c?.subagent_count ?? 0}:${c?.fleet_steps ?? 0}:${c?.fleet_cost ?? 0}:${c?.fleet_tokens ?? 0}:${c?.fleet_agent_seconds ?? 0}:${c?.fleet_compaction_count ?? 0}`;
    }

    function loadConversationSubagents(convId) {
      if (!convId || isStaticExportMode() || inFlightSubagentFetches.has(convId)) {
        return inFlightSubagentFetches.get(convId) || Promise.resolve();
      }
      const initialTarget = Array.isArray(allConversations)
        ? allConversations.find(c => c && c.id === convId)
        : null;
      const expectedSig = initialTarget ? getSubagentCacheSig(initialTarget) : null;
      let needsRefetch = false;
      const clientTz = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
      const tzOnlyQueryStr = clientTz ? `?tz=${encodeURIComponent(clientTz)}` : '';
      const url = `/api/conversations/${encodeURIComponent(convId)}/subagents${tzOnlyQueryStr}`;

      const p = fetchJson(url)
        .then((data) => {
          if (currentConvViewMode !== 'hierarchy') return;
          const subagents = Array.isArray(data) ? data : [];
          const target = Array.isArray(allConversations)
            ? allConversations.find(c => c && c.id === convId)
            : null;
          if (!target || !(target.subagent_count > 0)) return;
          if (expectedSig !== null) {
            loadedSubagentsCache.set(convId, {
              sig: expectedSig,
              subagents
            });
          }
          if (expectedSig !== null && getSubagentCacheSig(target) !== expectedSig) {
            needsRefetch = true;
            return;
          }
          target.subagents = subagents;
          target.subagents_loaded = true;
          target.subagents_load_error = false;
          populateConvModelFilter(allConversations);
          filterConversations();
        })
        .catch((err) => {
          if (currentConvViewMode !== 'hierarchy') return;
          console.error(`Failed to load subagents for ${convId}`, err);
          const target = Array.isArray(allConversations)
            ? allConversations.find(c => c && c.id === convId)
            : null;
          if (target && target.subagent_count > 0) {
            target.subagents_load_error = true;
          }
          filterConversations();
        })
        .finally(() => {
          inFlightSubagentFetches.delete(convId);
          if (needsRefetch && currentConvViewMode === 'hierarchy') {
            loadConversationSubagents(convId);
          }
        });

      inFlightSubagentFetches.set(convId, p);
      return p;
    }

    window.retryConversationSubagents = function(convId) {
      expandedConvs.add(convId);
      const target = Array.isArray(allConversations)
        ? allConversations.find(c => c && c.id === convId)
        : null;
      if (target) {
        target.subagents_load_error = false;
      }
      filterConversations();
      return loadConversationSubagents(convId);
    };

    function populateConvModelFilter(conversations) {
      const selectEl = document.getElementById('convModelFilter');
      if (!selectEl) return;
      const prevVal = String(selectEl.value || '');
      const modelSet = new Set();
      const list = Array.isArray(conversations) ? conversations : [];
      for (const c of list) {
        for (const m of _extractItemModelList(c)) {
          if (m.toLowerCase() !== 'inherit' && m.toLowerCase() !== 'default') {
            modelSet.add(m);
          }
        }
        if (Array.isArray(c?.subagent_models)) {
          for (const rawModel of c.subagent_models) {
            const clean = String(rawModel || '').trim();
            if (clean && clean.toLowerCase() !== 'inherit' && clean.toLowerCase() !== 'default') {
              modelSet.add(clean);
            }
          }
        }
        if (Array.isArray(c?.subagents)) {
          for (const sub of c.subagents) {
            for (const m of _extractItemModelList(sub)) {
              if (m.toLowerCase() !== 'inherit' && m.toLowerCase() !== 'default') {
                modelSet.add(m);
              }
            }
          }
        }
      }
      const sortedModels = Array.from(modelSet).sort((a, b) => a.localeCompare(b));
      const optionsHtml = ['<option value="">All Models</option>'];
      for (const m of sortedModels) {
        const escaped = escapeModelText(m);
        optionsHtml.push(`<option value="${escaped}">${escaped}</option>`);
      }
      selectEl.innerHTML = optionsHtml.join('');
      selectEl.value = (prevVal && modelSet.has(prevVal)) ? prevVal : '';
    }

    function _convItemMatchesQuery(item, q) {
      if (!q) return true;
      if (!item || typeof item !== 'object') return false;
      const familiesStr = Array.isArray(item.model_families)
        ? item.model_families.join(' ')
        : String(item.model_families || '');
      return (
        String(item.title || '').toLowerCase().includes(q) ||
        String(item.id || '').toLowerCase().includes(q) ||
        String(item.created_at || '').toLowerCase().includes(q) ||
        String(item.updated_at || '').toLowerCase().includes(q) ||
        String(item.subagent_role || '').toLowerCase().includes(q) ||
        String(item.model_name || '').toLowerCase().includes(q) ||
        String(item.models_used || '').toLowerCase().includes(q) ||
        familiesStr.toLowerCase().includes(q)
      );
    }

    function _convItemMatchesModel(item, selectedModel) {
      if (!selectedModel) return true;
      const target = selectedModel.toLowerCase();
      return _extractItemModelList(item).some(m => m.toLowerCase() === target);
    }

    function _resolveParentEffectiveModel(conv) {
      const candidates = _extractItemModelList({ model_name: conv?.model_name });
      if (candidates.length > 0) {
        return candidates[candidates.length - 1];
      }
      const fromUsed = _extractItemModelList({ models_used: conv?.models_used });
      return fromUsed.length > 0 ? fromUsed[fromUsed.length - 1] : '';
    }

    function renderConversations(convs) {
      allConversations = Array.isArray(convs) ? convs : [];
      for (const c of allConversations) {
        if (c && c.subagents_loaded === false) {
          const cached = loadedSubagentsCache.get(c.id);
          if (cached && cached.sig === getSubagentCacheSig(c)) {
            c.subagents = cached.subagents;
            c.subagents_loaded = true;
            c.subagents_load_error = false;
          }
        }
      }
      populateConvModelFilter(allConversations);
      filterConversations();
    }

    function filterConversations() {
      const searchEl = document.getElementById('convSearch');
      const modelFilterEl = document.getElementById('convModelFilter');
      const countEl = document.getElementById('convFilterCount');
      const tbody = document.getElementById('convTableBody');
      if (!tbody) return;
      const q = String(searchEl?.value || '').trim().toLowerCase();
      const selectedModel = String(modelFilterEl?.value || '').trim();
      const hasActiveFilter = Boolean(q || selectedModel);
      tbody.innerHTML = '';

      const convList = Array.isArray(allConversations) ? allConversations : [];
      const autoExpandIds = new Set();
      const filtered = convList.filter(c => {
        const subs = Array.isArray(c?.subagents) ? c.subagents : [];
        const rootMatchesQuery = _convItemMatchesQuery(c, q);
        const rootMatchesModel = _convItemMatchesModel(c, selectedModel);
        let subMatchesQuery = false;
        let subMatchesModel = false;
        if (c && c.subagents_loaded === false) {
          subMatchesQuery = Boolean(q) && String(c.subagent_search_index || '').toLowerCase().includes(q);
          subMatchesModel = Boolean(selectedModel) && (Array.isArray(c.subagent_models) ? c.subagent_models : []).some(
            m => String(m || '').toLowerCase() === selectedModel.toLowerCase()
          );
        } else {
          subMatchesQuery = Boolean(q) && subs.some(sub => _convItemMatchesQuery(sub, q));
          subMatchesModel = Boolean(selectedModel) && subs.some(sub => _convItemMatchesModel(sub, selectedModel));
        }

        const matchesQuery = !q || rootMatchesQuery || subMatchesQuery;
        const matchesModel = !selectedModel || rootMatchesModel || subMatchesModel;
        if (!matchesQuery || !matchesModel) {
          return false;
        }
        if (hasActiveFilter && (subMatchesQuery || subMatchesModel)) {
          autoExpandIds.add(c.id);
        }
        return true;
      });

      const displayed = filtered.slice(0, 50);
      if (countEl) {
        if (hasActiveFilter || filtered.length > 50) {
          if (hasActiveFilter && filtered.length > 50) {
            countEl.textContent = `Showing ${displayed.length} of ${filtered.length} matched (${convList.length} total)`;
          } else {
            countEl.textContent = `Showing ${displayed.length} of ${convList.length}`;
          }
          countEl.classList?.remove('hidden');
        } else {
          countEl.textContent = '';
          countEl.classList?.add('hidden');
        }
      }

      let autoExpandedSlotIndex = 0;
      for (const c of displayed) {
        const tr = document.createElement('tr');
        tr.className = 'hover:bg-dark-800/60 transition';
        
        const lastActiveStr = c.updated_at || c.created_at || '--';
        const startedStr = c.created_at || '--';
        const agentSec = c.active_agent_seconds || 0;
        const pairingSec = c.active_pairing_seconds || 0;
        const fleetAgentSec = c.fleet_agent_seconds || agentSec;
        const wallSec = c.duration_seconds || 0;
        const hasFleetDiff = fleetAgentSec > agentSec;
        const timeTitle = `Agent Work: ${formatDuration(agentSec)}${hasFleetDiff ? ` (Fleet: ${formatDuration(fleetAgentSec)})` : ''} | Human Pairing: ${formatDuration(pairingSec)} | Total Span: ${formatDuration(wallSec)}`;
        const isExpanded = expandedConvs.has(c.id) || autoExpandIds.has(c.id);

        let titleHtml = '';
        let stepsHtml = '';
        let costHtml = '';
        let tokensHtml = '';

        let compactionBadge = '';
        if (c.compaction_count > 0) {
          compactionBadge = `<span class="px-1.5 py-0.5 rounded text-[10px] font-mono font-medium bg-amber-950/80 text-amber-300 border border-amber-500/40 shrink-0" title="${c.compaction_count} compaction events (~${formatTokens(c.pruned_tokens)} tokens pruned from context)">⚡ ${c.compaction_count} pruned</span>`;
        } else if (c.fleet_compaction_count > 0) {
          compactionBadge = `<span class="px-1.5 py-0.5 rounded text-[10px] font-mono font-medium bg-amber-950/60 text-amber-400 border border-amber-500/30 shrink-0" title="${c.fleet_compaction_count} fleet compaction events (~${formatTokens(c.fleet_pruned_tokens)} tokens pruned across swarm)">⚡ ${c.fleet_compaction_count} fleet pruned</span>`;
        }

        if (currentConvViewMode === 'hierarchy' && c.subagent_count > 0) {
          titleHtml = `
            <div class="flex items-center space-x-1.5 max-w-sm flex-wrap gap-y-1">
              <button onclick="toggleSubagents('${c.id}')" class="p-0.5 rounded hover:bg-dark-700 text-gray-400 hover:text-white transition font-mono text-xs select-none shrink-0" title="Toggle subagents">
                ${isExpanded ? '▼' : '▶'}
              </button>
              <span class="font-medium text-white truncate" title="${c.title}">${c.title}</span>
              <span class="px-1.5 py-0.5 rounded text-[10px] font-mono bg-pink-950/80 text-pink-300 border border-pink-500/40 shrink-0 font-medium">
                ${c.subagent_count} sub-agent${c.subagent_count === 1 ? '' : 's'}
              </span>
              ${compactionBadge}
            </div>
          `;
          stepsHtml = `<span class="font-mono text-gray-200 text-xs">${c.total_steps}</span> <span class="text-[10px] text-gray-500 font-mono">/ ${c.fleet_steps}</span>`;
          const cWkStr = c.weekly_quota_pct != null ? ` <span class="text-[10px] text-cyan-300 font-mono">(${c.weekly_quota_pct.toFixed(2)}% wk)</span>` : '';
          const flWkStr = c.fleet_weekly_quota_pct != null ? ` <span class="text-[10px] text-pink-300 font-mono font-medium">(${c.fleet_weekly_quota_pct.toFixed(2)}% wk)</span>` : '';
          costHtml = `<span class="font-bold text-rose-400 font-mono text-[11px]">$${(c.billed_cost || 0).toFixed(2)}${cWkStr}</span> <span class="text-[10px] text-pink-300 font-mono font-medium">/ $${(c.fleet_cost || 0).toFixed(2)}${flWkStr}</span>`;
          tokensHtml = `<span class="font-semibold text-indigo-400 font-mono text-[11px]">${formatTokens(c.tokens || c.total_tokens)}</span> <span class="text-[10px] text-purple-300 font-mono font-medium">/ ${formatTokens(c.fleet_tokens)}</span>`;
        } else {
          let roleBadge = '';
          if (c.parent_id || c.subagent_role) {
            roleBadge = `<span class="mr-1.5 px-1.5 py-0.5 rounded text-[10px] font-semibold bg-pink-950/80 text-pink-300 border border-pink-500/40 font-mono shrink-0">${c.subagent_role || 'Sub-Agent'}</span>`;
          }
          titleHtml = `
            <div class="flex items-center space-x-1 max-w-sm flex-wrap gap-y-1">
              ${roleBadge}
              <span class="font-medium text-white truncate" title="${c.title}">${c.title}</span>
              ${compactionBadge}
            </div>
          `;
          stepsHtml = `<span class="text-gray-300 font-mono text-xs">${c.total_steps}</span>`;
          const singleWkStr = c.weekly_quota_pct != null ? ` <span class="text-[10px] text-cyan-300 font-mono">(${c.weekly_quota_pct.toFixed(2)}% wk)</span>` : '';
          costHtml = `<span class="font-bold text-rose-400 font-mono text-[11px]">$${(c.billed_cost || 0).toFixed(2)}${singleWkStr}</span>`;
          tokensHtml = `<span class="font-semibold text-indigo-400 font-mono text-[11px]" title="${formatTokens(c.disk_tokens || 0)} disk footprint">${formatTokens(c.tokens || c.total_tokens)}</span>`;
        }

        const actTpm = c.active_context_tpm != null ? Math.round(c.active_context_tpm) : 0;
        const bldTph = c.pairing_billed_tph != null ? Math.round(c.pairing_billed_tph) : (c.active_billed_tpm != null ? Math.round(c.active_billed_tpm * 60) : 0);
        if (actTpm > 0 || bldTph > 0) {
          tokensHtml += `<span class="text-[10px] text-cyan-400 font-mono block" title="Active Context: ${actTpm.toLocaleString()} TPM | Pairing Billed: ${bldTph.toLocaleString()} TPH">${formatTokens(actTpm)} TPM · ${formatTokens(bldTph)} TPH</span>`;
        }

        tr.innerHTML = `
          <td class="py-2.5 px-3 text-gray-300 whitespace-nowrap font-mono text-[11px]" title="Started: ${startedStr}">
            <span class="font-medium text-emerald-400">${lastActiveStr}</span>
            <span class="text-[10px] text-gray-500 block font-mono">Started ${startedStr}</span>
          </td>
          <td class="py-2.5 px-3">${titleHtml}</td>
          <td class="py-2.5 px-3 max-w-[220px] align-middle">${formatModelBadgeHtml(c.model_name, c.models_used)}</td>
          <td class="py-2.5 px-3 text-right">${stepsHtml}</td>
          <td class="py-2.5 px-3 text-right">${costHtml}</td>
          <td class="py-2.5 px-3 text-right">${tokensHtml}</td>
          <td class="py-2.5 px-3 text-right text-gray-300 whitespace-nowrap" title="${timeTitle}">
            <span class="font-medium text-emerald-400 text-xs">${formatDuration(agentSec)}</span>
            ${pairingSec > 0 ? `<span class="text-[10px] text-amber-300/90 font-mono block">Pair: ${formatDuration(pairingSec)}</span>` : ''}
            ${hasFleetDiff ? `<span class="text-[10px] text-pink-300 font-mono font-medium block">Fleet: ${formatDuration(fleetAgentSec)}</span>` : ''}
            <span class="text-[10px] text-gray-500 block font-mono">(${formatDuration(wallSec)})</span>
          </td>
          <td class="py-2.5 px-3 text-center">
            ${isStaticExportMode() ? "" : `<button onclick="inspectSession('${c.id}')" class="px-2.5 py-1 rounded bg-brand-600/80 hover:bg-brand-600 text-[11px] font-medium text-white transition">Inspect</button>`}
          </td>
        `;
        tbody.appendChild(tr);

        // If expanded in hierarchy view, render lazy loading/error row or loaded child rows
        let autoExpandSlotIdx = -1;
        if (currentConvViewMode === 'hierarchy' && !expandedConvs.has(c.id) && isExpanded && c.subagent_count > 0) {
          autoExpandSlotIdx = autoExpandedSlotIndex++;
        }
        if (currentConvViewMode === 'hierarchy' && isExpanded && c.subagent_count > 0 && c.subagents_loaded === false) {
          const stateTr = document.createElement('tr');
          stateTr.className = 'bg-dark-900/40 border-l-2 border-pink-500/50';
          const escapedConvId = escapeModelText(c.id);
          if (c.subagents_load_error) {
            stateTr.innerHTML = `
              <td colspan="8" class="py-2 px-3 pl-8 text-xs text-rose-300 font-mono">
                Failed to load ${c.subagent_count} sub-agent${c.subagent_count === 1 ? '' : 's'}.
                <button data-conv-id="${escapedConvId}" onclick="retryConversationSubagents(this.dataset.convId)" class="ml-2 px-2 py-0.5 rounded bg-rose-600/80 hover:bg-rose-600 text-[10px] font-medium text-white transition">Retry</button>
              </td>
            `;
            tbody.appendChild(stateTr);
          } else if (
            expandedConvs.has(c.id) ||
            inFlightSubagentFetches.has(c.id) ||
            autoExpandSlotIdx < MAX_AUTO_EXPAND_SUBAGENT_FETCHES
          ) {
            stateTr.innerHTML = `
              <td colspan="8" class="py-2 px-3 pl-8 text-xs text-gray-400 font-mono">
                Loading ${c.subagent_count} sub-agent${c.subagent_count === 1 ? '' : 's'}...
              </td>
            `;
            tbody.appendChild(stateTr);
            if (!inFlightSubagentFetches.has(c.id)) {
              loadConversationSubagents(c.id);
            }
          } else {
            stateTr.innerHTML = `
              <td colspan="8" class="py-2 px-3 pl-8 text-xs text-gray-400 font-mono">
                <button data-conv-id="${escapedConvId}" onclick="retryConversationSubagents(this.dataset.convId)" class="px-2 py-0.5 rounded bg-dark-700 hover:bg-dark-600 text-[10px] font-medium text-gray-200 transition">Load ${c.subagent_count} sub-agent${c.subagent_count === 1 ? '' : 's'}</button>
              </td>
            `;
            tbody.appendChild(stateTr);
          }
        } else if (currentConvViewMode === 'hierarchy' && isExpanded && c.subagents && c.subagents.length > 0) {
          for (const sub of c.subagents) {
            const childTr = document.createElement('tr');
            childTr.className = 'bg-dark-900/40 hover:bg-dark-800/40 transition border-l-2 border-pink-500/50';
            const childAgentSec = sub.active_agent_seconds || 0;
            const childPairingSec = sub.active_pairing_seconds || 0;
            const childFleetSec = sub.fleet_agent_seconds || childAgentSec;
            const hasChildFleetDiff = childFleetSec > childAgentSec;
            const childActiveSec = childAgentSec;
            const childWallSec = sub.duration_seconds || 0;
            const childTimeTitle = `Agent Work: ${formatDuration(childAgentSec)}${hasChildFleetDiff ? ` (Fleet: ${formatDuration(childFleetSec)})` : ''} | Human Pairing: ${formatDuration(childPairingSec)} | Total Span: ${formatDuration(childWallSec)}`;

            let subCompactionBadge = '';
            if (sub.compaction_count > 0) {
              subCompactionBadge = `<span class="px-1.5 py-0.5 rounded text-[10px] font-mono font-medium bg-amber-950/80 text-amber-300 border border-amber-500/40 shrink-0" title="${sub.compaction_count} compaction events (~${formatTokens(sub.pruned_tokens)} tokens pruned)">⚡ ${sub.compaction_count} pruned</span>`;
            }

            const depth = sub.depth || 1;
            const padClass = depth === 1 ? 'pl-8' : depth === 2 ? 'pl-12' : 'pl-16';
            const childLastActiveStr = sub.updated_at || sub.created_at || '--';
            const childStartedStr = sub.created_at || '--';

            const subActTpm = sub.active_context_tpm != null ? Math.round(sub.active_context_tpm) : 0;
            const subBldTph = sub.pairing_billed_tph != null ? Math.round(sub.pairing_billed_tph) : (sub.active_billed_tpm != null ? Math.round(sub.active_billed_tpm * 60) : 0);
            const subVelHtml = (subActTpm > 0 || subBldTph > 0)
              ? `<span class="text-[9px] text-cyan-400 font-mono block" title="Active Context: ${subActTpm.toLocaleString()} TPM | Pairing Billed: ${subBldTph.toLocaleString()} TPH">${formatTokens(subActTpm)} TPM · ${formatTokens(subBldTph)} TPH</span>`
              : '';

            const parentResolvedModel = _resolveParentEffectiveModel(c);
            const rawSubModel = String(sub.model_name || '').trim();
            const isInheritedSubModel = !rawSubModel || rawSubModel.toLowerCase() === 'inherit' || rawSubModel.toLowerCase() === 'default' || (rawSubModel === 'Gemini' && parentResolvedModel && parentResolvedModel !== 'Gemini');
            const effectiveSubModel = (isInheritedSubModel && parentResolvedModel) ? parentResolvedModel : (rawSubModel || 'inherit');
            const subBadgeTitle = isInheritedSubModel ? (parentResolvedModel ? `Inherited from ${parentResolvedModel}` : 'Inherited from parent') : '';

            childTr.innerHTML = `
              <td class="py-2 px-3 text-gray-400 whitespace-nowrap font-mono text-[10px] pl-6" title="Started: ${childStartedStr}">
                <span class="text-emerald-400/80">${childLastActiveStr}</span>
                <span class="text-[9px] text-gray-500 block font-mono">Started ${childStartedStr}</span>
              </td>
              <td class="py-2 px-3 ${padClass}">
                <div class="flex items-center space-x-2 max-w-sm flex-wrap gap-y-1">
                  <span class="text-pink-400 font-mono text-xs">↳</span>
                  <span class="px-1.5 py-0.5 rounded text-[10px] font-semibold bg-pink-950/80 text-pink-300 border border-pink-500/40 font-mono shrink-0">${sub.subagent_role || 'Worker'}</span>
                  <span class="font-mono text-gray-300 truncate text-xs" title="${sub.title}">${sub.title}</span>
                  ${subCompactionBadge}
                </div>
              </td>
              <td class="py-2 px-3 max-w-[220px] align-middle">${formatModelBadgeHtml(effectiveSubModel, sub.models_used || '', subBadgeTitle)}</td>
              <td class="py-2 px-3 text-right text-gray-400 font-mono text-xs">${sub.total_steps}</td>
              <td class="py-2 px-3 text-right font-mono font-medium text-rose-400/80 text-xs">$${(sub.billed_cost || 0).toFixed(2)}${sub.weekly_quota_pct != null ? ` <span class="text-[10px] text-cyan-300 font-mono">(${sub.weekly_quota_pct.toFixed(2)}% wk)</span>` : ''}</td>
              <td class="py-2 px-3 text-right font-mono font-medium text-indigo-400/80 text-xs">${formatTokens(sub.tokens || sub.total_tokens)}${subVelHtml}</td>
              <td class="py-2 px-3 text-right text-gray-400 whitespace-nowrap text-xs" title="${childTimeTitle}">
                <span class="text-emerald-400/80">${formatDuration(childActiveSec)}</span>
                ${hasChildFleetDiff ? `<span class="text-[10px] text-pink-300 font-mono font-medium block">Fleet: ${formatDuration(childFleetSec)}</span>` : ''}
              </td>
              <td class="py-2 px-3 text-center">
                ${isStaticExportMode() ? "" : `<button onclick="inspectSession('${sub.id}')" class="px-2 py-0.5 rounded bg-pink-600/70 hover:bg-pink-600 text-[10px] font-medium text-white transition">Inspect</button>`}
              </td>
            `;
            tbody.appendChild(childTr);
          }
        }
      }
      if (typeof lucide !== 'undefined' && lucide.createIcons) {
        lucide.createIcons({ root: tbody });
      }
    }

    async function inspectSession(cid) {
      try {
        const clientTz = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
        const res = await fetch(`/api/session/${cid}?tz=${encodeURIComponent(clientTz)}`);
        const data = await res.json();
        if (!data) return;

        const conv = data.conversation || {};
        const modalTitleEl = document.getElementById('modalTitle');
        if (modalTitleEl) modalTitleEl.textContent = conv.title || `Session ${(conv.id || '').substring(0, 8)}`;
        const modalSubEl = document.getElementById('modalSub');
        if (modalSubEl) modalSubEl.textContent = `ID: ${conv.id || '--'} • Started: ${conv.created_at || '--'}`;

        const stepsList = Array.isArray(data.steps) ? data.steps : [];
        const stepTransitions = [];
        for (const s of stepsList) {
          const m = s?.model_name ? String(s.model_name).trim() : '';
          if (m && (stepTransitions.length === 0 || stepTransitions[stepTransitions.length - 1] !== m)) {
            stepTransitions.push(m);
          }
        }
        const modelLabel = stepTransitions.length > 0 ? stepTransitions.join(' → ') : (conv.model_name || 'Gemini');
        const modalModelEl = document.getElementById('modalModel');
        if (modalModelEl) {
          modalModelEl.innerHTML = formatModelBadgeHtml(modelLabel, conv.models_used || '');
        }
        
        const convAgentSec = conv.active_agent_seconds || 0;
        const convPairingSec = conv.active_pairing_seconds || 0;
        const fleetSummaryAgent = (data.fleet_summary && data.fleet_summary.total_agent_seconds != null) ? data.fleet_summary.total_agent_seconds : convAgentSec;
        const hasFleetAgent = fleetSummaryAgent > convAgentSec;

        const durationEl = document.getElementById('modalDuration');
        if (durationEl) {
          if (hasFleetAgent) {
            durationEl.innerHTML = `${formatDuration(convAgentSec)} <span class="text-xs text-pink-300 font-normal">/ Fleet: ${formatDuration(fleetSummaryAgent)}</span>`;
          } else {
            durationEl.textContent = formatDuration(convAgentSec);
          }
          durationEl.title = `Agent Work: ${formatDuration(convAgentSec)}${hasFleetAgent ? ` (Fleet: ${formatDuration(fleetSummaryAgent)})` : ''} | Human Pairing: ${formatDuration(convPairingSec)} | Total Span: ${formatDuration(conv.duration_seconds || 0)}`;
        }
        const modalWallSpanEl = document.getElementById('modalWallSpan');
        if (modalWallSpanEl) {
          modalWallSpanEl.textContent = `Span: ${formatDuration(conv.duration_seconds || 0)}${convPairingSec > 0 ? ` • Pairing: ${formatDuration(convPairingSec)}` : ''}`;
        }

        const fs = data.fleet_summary || null;
        const modalWorkflowBadgeEl = document.getElementById('modalWorkflowBadge');
        if (modalWorkflowBadgeEl) {
          if (fs && fs.workflow_cohort) {
            const cohortText = String(fs.workflow_cohort);
            const gfRuns = Number(fs.goldfish_runs || 0);
            const gfCostPct = Number(fs.goldfish_cost_pct || 0).toFixed(1);
            modalWorkflowBadgeEl.textContent = gfRuns > 0
              ? `${cohortText} · ${gfRuns} GF (${gfCostPct}%)`
              : cohortText;
            const verdicts = Array.isArray(fs.goldfish_verdicts) ? fs.goldfish_verdicts : [];
            if (verdicts.length > 0) {
              modalWorkflowBadgeEl.title = verdicts.map(v =>
                `${String(v.subagent_type || 'goldfish')}: ${String(v.verdict || 'aborted')} (B:${v.blockers || 0}/M:${v.majors || 0}/m:${v.minors || 0})`
              ).join('\n');
            } else {
              modalWorkflowBadgeEl.title = `Workflow cohort: ${cohortText}`;
            }
            modalWorkflowBadgeEl.className = 'px-2 py-0.5 rounded-full text-[10px] font-mono font-medium bg-cyan-950/60 text-cyan-300 border border-cyan-500/30 cursor-help';
          } else {
            modalWorkflowBadgeEl.textContent = '';
            modalWorkflowBadgeEl.className = 'hidden';
          }
        }

        const modalEditSplitEl = document.getElementById('modalEditSplit');
        if (modalEditSplitEl) {
          if (fs && (fs.pre_edit_pairing_seconds != null || fs.post_edit_pairing_seconds != null)) {
            const preMin = Math.round(Number(fs.pre_edit_pairing_seconds || 0) / 60);
            const postMin = Math.round(Number(fs.post_edit_pairing_seconds || 0) / 60);
            modalEditSplitEl.textContent = `Pre-edit ${preMin}m · Post-edit ${postMin}m`;
            modalEditSplitEl.className = 'text-[10px] text-cyan-300/80 mt-0.5 font-mono';
          } else {
            modalEditSplitEl.textContent = '';
            modalEditSplitEl.className = 'hidden';
          }
        }

        // Fix MIA Total Tokens & Total Steps
        const modalTokensEl = document.getElementById('modalTokens');
        if (modalTokensEl) {
          const tokVal = conv.tokens || conv.total_tokens || 0;
          if (data.fleet_summary && data.fleet_summary.subagent_count > 0) {
            modalTokensEl.textContent = `${formatTokens(tokVal)} / ${formatTokens(data.fleet_summary.total_tokens)} fleet`;
            modalTokensEl.title = `Local: ${tokVal.toLocaleString()} tokens · Fleet: ${data.fleet_summary.total_tokens.toLocaleString()} tokens (${data.fleet_summary.subagent_count} sub-agents)`;
          } else {
            modalTokensEl.textContent = formatTokens(tokVal);
            modalTokensEl.title = `${tokVal.toLocaleString()} active tokens (Disk Footprint: ${(conv.disk_tokens || conv.total_tokens || 0).toLocaleString()} tokens)`;
          }
        }

        const modalStepsEl = document.getElementById('modalSteps');
        if (modalStepsEl) {
          const stepVal = conv.total_steps != null
            ? conv.total_steps
            : (data.steps ? data.steps.filter(s => !s.is_inherited).length : 0);
          if (data.fleet_summary && data.fleet_summary.subagent_count > 0) {
            modalStepsEl.textContent = `${stepVal.toLocaleString()} / ${data.fleet_summary.total_steps.toLocaleString()} fleet`;
            modalStepsEl.title = `Local: ${stepVal.toLocaleString()} steps · Fleet: ${data.fleet_summary.total_steps.toLocaleString()} steps (${data.fleet_summary.subagent_count} sub-agents)`;
          } else {
            modalStepsEl.textContent = stepVal.toLocaleString();
            modalStepsEl.title = `${stepVal.toLocaleString()} logged steps in this conversation`;
          }
        }

        // Context Compaction & Working Memory Status
        const compBanner = document.getElementById('modalCompactionBanner');
        const compCard = document.getElementById('modalCompactionCard');
        const compScore = document.getElementById('modalCompactionScore');
        const compStats = document.getElementById('modalCompactionStats');
        const compTitle = document.getElementById('modalCompactionTitle');
        const compDesc = document.getElementById('modalCompactionDesc');

        const compCount = conv.compaction_count || (data.compaction ? data.compaction.count : 0) || 0;
        const prunedTok = conv.pruned_tokens || (data.compaction ? data.compaction.pruned_tokens : 0) || 0;

        if (compCount > 0 || prunedTok > 0) {
          if (compBanner) {
            compBanner.className = 'flex rounded-lg p-2.5 text-xs border items-center justify-between bg-amber-950/40 border-amber-500/50 text-amber-300';
            if (compTitle) compTitle.textContent = 'Context Compaction Detected';
            if (compDesc) compDesc.textContent = `${compCount} truncation event${compCount === 1 ? '' : 's'} pruned earlier history to respect model limits`;
            if (compStats) compStats.textContent = `~${formatTokens(prunedTok)} freed (${prunedTok.toLocaleString()} tokens)`;
          }
          if (compScore) {
            compScore.textContent = `⚡ ${compCount} Prunes`;
            compScore.className = 'font-semibold text-amber-400 font-mono mt-0.5 block';
          }
          if (compCard) {
            compCard.title = `Working memory health: ${compCount} historical compaction event(s) trimmed ~${formatTokens(prunedTok)} (${prunedTok.toLocaleString()} tokens) from active attention window.`;
          }
        } else {
          if (compBanner) {
            compBanner.className = 'hidden';
          }
          if (compScore) {
            compScore.textContent = '100% Retained';
            compScore.className = 'font-semibold text-emerald-400 font-mono mt-0.5 block';
          }
          if (compCard) {
            compCard.title = 'Working memory health: 100% of conversation history is currently retained in active attention window with 0 compactions.';
          }
        }

        // Populate Scorecard
        const toolsCnt = conv.tool_calls_count || 0;
        const promptsCnt = conv.user_prompts || 1;
        const autonomyRatio = (toolsCnt / Math.max(1, promptsCnt)).toFixed(1);
        const elAutonomy = document.getElementById('modalAutonomy');
        if (elAutonomy) elAutonomy.textContent = `${autonomyRatio}x (${toolsCnt} tools)`;
        const cardModalAutonomy = document.getElementById('modalAutonomyCard');
        if (cardModalAutonomy) {
          cardModalAutonomy.title = `Autonomous leverage: ${autonomyRatio}x\n${toolsCnt.toLocaleString()} automated operations executed across ${promptsCnt.toLocaleString()} human prompts in this session.`;
        }

        const elThinking = document.getElementById('modalThinking');
        if (elThinking) elThinking.textContent = formatTokens(conv.thinking_tokens || 0);
        const cardModalThinking = document.getElementById('modalThinkingCard');
        if (cardModalThinking) {
          cardModalThinking.title = `Internal chain-of-thought: ${(conv.thinking_tokens || 0).toLocaleString()} tokens\nGenerated during deep reasoning and deliberative planning phases in this session.`;
        }

        const elReReads = document.getElementById('modalReReads');
        const reReads = conv.redundant_file_reads || 0;
        if (elReReads) {
          elReReads.textContent = reReads === 0 ? '✓ 0 re-reads' : `⚠️ ${reReads} repeated`;
          elReReads.className = reReads === 0 ? 'font-semibold text-emerald-400 font-mono mt-0.5 block' : 'font-semibold text-amber-400 font-mono mt-0.5 block';
        }
        const cardModalReReads = document.getElementById('modalReReadsCard');
        if (cardModalReReads) {
          cardModalReReads.title = `File re-read health: ${reReads} repeated file views in this session (~${formatTokens(reReads * 750)} estimated wasted context tokens).`;
        }

        const elCodeLines = document.getElementById('modalCodeLines');
        if (elCodeLines) elCodeLines.textContent = `+${(conv.lines_written || 0).toLocaleString()} / ~${(conv.lines_edited || 0).toLocaleString()}`;
        const cardModalCodeLines = document.getElementById('modalCodeLinesCard');
        if (cardModalCodeLines) {
          const written = (conv.lines_written || 0).toLocaleString();
          const edited = (conv.lines_edited || 0).toLocaleString();
          const total = ((conv.lines_written || 0) + (conv.lines_edited || 0)).toLocaleString();
          cardModalCodeLines.title = `Code authored in this session: ${total} total lines\n• +${written} new lines written (write_file, write_to_file)\n• ~${edited} modified lines replaced (edit_file, replace_file_content)`;
        }

        const modalBilledIn = Number(conv.billed_input_tokens || 0);
        const modalCacheRead = Number(conv.cache_read_tokens || 0);
        const modalCacheRate = Number(conv.cache_hit_rate || 0);
        const modalCacheSavings = Number(conv.cache_savings_cost || 0);
        const elModalCacheRate = document.getElementById('modalCacheRate');
        if (elModalCacheRate) {
          elModalCacheRate.textContent = modalBilledIn > 0 ? `${modalCacheRate.toFixed(1)}%` : '—';
        }
        const cardModalCacheRate = document.getElementById('modalCacheRateCard');
        if (cardModalCacheRate) {
          cardModalCacheRate.title = modalBilledIn > 0
            ? `Prompt KV cache hit rate: ${modalCacheRate.toFixed(1)}%\n${formatTokens(modalCacheRead)} cached / ${formatTokens(modalBilledIn)} billed input tokens ($${modalCacheSavings.toFixed(3)} saved).`
            : 'No billed input tokens recorded for prompt caching in this session.';
        }

        const elModalVerifyPass = document.getElementById('modalVerifyPass');
        if (elModalVerifyPass) {
          if (fs && fs.verify_pass_rate != null) {
            const verifyDenom = fs.verify_resolved != null ? fs.verify_resolved : (fs.verify_cmds || 0);
            elModalVerifyPass.textContent = `${Number(fs.verify_pass_rate).toFixed(1)}% (${fs.verify_passed || 0}/${verifyDenom})`;
          } else {
            elModalVerifyPass.textContent = '—';
          }
        }
        const elModalSteering = document.getElementById('modalSteering');
        if (elModalSteering) {
          const st = fs && fs.post_edit_steering ? fs.post_edit_steering : null;
          if (st && Number(st.total_turns || 0) > 0) {
            elModalSteering.textContent = `A:${st.approvals || 0} D:${st.defects || 0} R:${st.reworks || 0}`;
          } else {
            elModalSteering.textContent = '—';
          }
        }
        const elModalGit = document.getElementById('modalGit');
        if (elModalGit) {
          const gc = fs && fs.git_correlation ? fs.git_correlation : null;
          if (gc) {
            const surv = gc.survival_7d_rate != null ? `${Number(gc.survival_7d_rate).toFixed(1)}%` : '—';
            elModalGit.textContent = `${surv} (${gc.matched_commits || 0}c / ${gc.revert_commits_48h || 0}rv)`;
          } else {
            elModalGit.textContent = '—';
          }
        }

        if (data.quota || conv.quota) {
          const q = data.quota || conv.quota;
          const sessWk = q.session_weekly_pct != null ? q.session_weekly_pct : (q.weekly_pct || 0);
          const sess5h = q.session_5h_pct != null ? q.session_5h_pct : (q.five_hour_pct || 0);
          const elModalSessWk = document.getElementById('modalSessionQuotaImpactWk');
          const elModalSess5h = document.getElementById('modalSessionQuotaImpact5h');
          if (elModalSessWk) elModalSessWk.textContent = `${Number(sessWk).toFixed(2)}% weekly`;
          if (elModalSess5h) elModalSess5h.textContent = `${Number(sess5h).toFixed(2)}% 5h`;
        }

        function formatToolBadge(toolOrSource, activity) {
          const isMcp = (activity && activity.startsWith('MCP')) || (toolOrSource && (toolOrSource.includes(':') || toolOrSource.startsWith('`mcp')));
          const safeTool = escapeModelText(toolOrSource || '');
          if (isMcp) {
            return `<span class="px-1.5 py-0.5 rounded text-[11px] font-mono bg-cyan-950/60 text-cyan-300 border border-cyan-500/30">${safeTool}</span>`;
          }
          return `<span class="text-indigo-300 font-mono">${safeTool}</span>`;
        }

        const tcBody = document.getElementById('modalTopConsumers');
        if (tcBody) {
          tcBody.innerHTML = '';
          for (const s of (Array.isArray(data.top_consumers) ? data.top_consumers : [])) {
            const costStr = (s.billed_cost != null && s.billed_cost > 0)
              ? `$${s.billed_cost.toFixed(4)}${s.weekly_quota_pct != null ? ` <span class="text-[10px] text-cyan-300 font-mono">(${s.weekly_quota_pct.toFixed(2)}% wk)</span>` : ''}`
              : '$0.00';
            const safeActivity = escapeModelText(s.activity || '');
            const safeDetail = escapeModelText(s.detail || '');
            const tr = document.createElement('tr');
            tr.innerHTML = `
              <td class="py-2 px-2.5 text-gray-400 font-mono">#${s.step_index}</td>
              <td class="py-2 px-2.5 font-medium text-white">${safeActivity}</td>
              <td class="py-2 px-2.5">${formatToolBadge(s.tool_or_source, s.activity)}</td>
              <td class="py-2 px-2.5 text-right font-semibold text-white">${formatTokens(s.est_tokens)}</td>
              <td class="py-2 px-2.5 text-right font-mono text-gray-300 whitespace-nowrap">${costStr}</td>
              <td class="py-2 px-2.5 text-gray-400 max-w-xs truncate" title="${safeDetail}">${safeDetail || '--'}</td>
            `;
            tcBody.appendChild(tr);
          }
        }

        const sBody = document.getElementById('modalStepList');
        if (sBody) {
          sBody.innerHTML = '';
          let lastModel = null;
          for (const s of stepsList) {
            const stepModel = s?.model_name ? String(s.model_name).trim() : '';
            const isInitialModel = !lastModel && Boolean(stepModel);
            const isModelSwitch = Boolean(lastModel && stepModel && stepModel !== lastModel);
            if (stepModel) {
              lastModel = stepModel;
            }

            if (isInitialModel) {
              const initTr = document.createElement('tr');
              initTr.className = 'bg-dark-800/70 border-y border-dark-700';
              initTr.innerHTML = `
                <td colspan="7" class="py-1 px-2.5 text-center text-xs font-medium text-gray-300">
                  <div class="inline-flex items-center justify-center gap-1.5 flex-wrap">
                    <span>Initial Model:</span>
                    ${formatModelBadgeHtml(stepModel)}
                  </div>
                </td>
              `;
              sBody.appendChild(initTr);
            } else if (isModelSwitch) {
              const switchTr = document.createElement('tr');
              switchTr.className = 'bg-brand-950/60 border-y border-brand-500/30';
              switchTr.innerHTML = `
                <td colspan="7" class="py-1 px-2.5 text-center text-xs font-semibold text-brand-300">
                  <div class="inline-flex items-center justify-center gap-1.5 flex-wrap">
                    <span>🔄 Model Switched to:</span>
                    ${formatModelBadgeHtml(stepModel)}
                  </div>
                </td>
              `;
              sBody.appendChild(switchTr);
            }

            const sType = s.step_type || s.activity || '';
            if (sType === 'CHECKPOINT' || sType === 'CONVERSATION_HISTORY' || sType.includes('Compaction')) {
              const compTr = document.createElement('tr');
              compTr.className = 'bg-amber-950/60 border-y border-amber-500/50';
              compTr.innerHTML = `
                <td colspan="7" class="py-1.5 px-2.5 text-center text-xs font-semibold text-amber-300">
                  ⚡ Memory Compaction Checkpoint #${s.step_index}: Context window was truncated/compacted at this step
                </td>
              `;
              sBody.appendChild(compTr);
            }

            const stepCostStr = (s.billed_cost != null && s.billed_cost > 0)
              ? `$${s.billed_cost.toFixed(4)}${s.weekly_quota_pct != null ? ` <span class="text-[10px] text-cyan-300 font-mono">(${s.weekly_quota_pct.toFixed(2)}% wk)</span>` : ''}`
              : '$0.00';
            const sBilledIn = Number(s.billed_input_tokens || 0);
            const sCacheRead = Number(s.cache_read_tokens || 0);
            const sCacheRate = Number(s.cache_hit_rate || 0);
            const sCacheSavings = Number(s.cache_savings_cost || 0);
            const stepCacheStr = sBilledIn > 0
              ? `<span class="text-cyan-300" title="${formatTokens(sCacheRead)} / ${formatTokens(sBilledIn)} in ($${sCacheSavings.toFixed(3)} saved)">${sCacheRate.toFixed(1)}%</span>`
              : '<span class="text-gray-500">—</span>';
            const safeStepActivity = escapeModelText(s.activity || '');
            const safeStepDetail = escapeModelText(s.detail || '');
            const tr = document.createElement('tr');
            tr.innerHTML = `
              <td class="py-1.5 px-2.5 text-gray-400 font-mono">#${s.step_index}</td>
              <td class="py-1.5 px-2.5 text-gray-300">${safeStepActivity}</td>
              <td class="py-1.5 px-2.5">${formatToolBadge(s.tool_or_source, s.activity)}</td>
              <td class="py-1.5 px-2.5 text-right text-gray-400">${formatTokens(s.est_tokens)}</td>
              <td class="py-1.5 px-2.5 text-right font-mono text-gray-300 whitespace-nowrap">${stepCostStr}</td>
              <td class="py-1.5 px-2.5 text-right font-mono whitespace-nowrap">${stepCacheStr}</td>
              <td class="py-1.5 px-2.5 text-gray-400 max-w-md truncate" title="${safeStepDetail}">${safeStepDetail || '--'}</td>
            `;
            sBody.appendChild(tr);
          }
        }

        currentSessionData = data;
        
        // Modal breadcrumb lineage trail
        const breadcrumbsEl = document.getElementById('modalBreadcrumbs');
        if (breadcrumbsEl) {
          breadcrumbsEl.innerHTML = '';
          if (data.ancestors && data.ancestors.length > 0) {
            for (const a of data.ancestors) {
              const btn = document.createElement('button');
              btn.className = 'text-brand-400 hover:text-brand-300 underline transition truncate max-w-[160px] text-xs font-mono';
              btn.title = a.title;
              btn.textContent = a.role ? `[${a.role}] ${a.title}` : a.title;
              btn.onclick = () => inspectSession(a.id);
              breadcrumbsEl.appendChild(btn);

              const sep = document.createElement('span');
              sep.className = 'text-gray-600 font-sans text-xs px-0.5';
              sep.textContent = '>';
              breadcrumbsEl.appendChild(sep);
            }
            const currentSpan = document.createElement('span');
            currentSpan.className = 'text-gray-300 font-semibold truncate max-w-[200px] text-xs font-mono';
            currentSpan.textContent = conv.subagent_role ? `[${conv.subagent_role}] ${conv.title || 'Current'}` : (conv.title || 'Current');
            breadcrumbsEl.appendChild(currentSpan);
            breadcrumbsEl.classList.remove('hidden');
          } else {
            breadcrumbsEl.classList.add('hidden');
          }
        }

        const btnSwarmText = document.getElementById('btnViewSwarmText');
        if (btnSwarmText) {
          const count = (data.fleet_summary && data.fleet_summary.subagent_count > 0) 
            ? data.fleet_summary.subagent_count 
            : (data.children ? data.children.length : 0);
          btnSwarmText.textContent = count > 0 ? `Swarm Fleet (${count})` : 'Swarm Fleet';
        }

        populateDiffSelectors(data.steps);
        renderFlowSequence(data.steps);
        renderSwarmView(data);
        setSessionViewMode('flow');

        const modal = document.getElementById('sessionModal');
        if (modal) {
          modal.classList.remove('hidden');
          modal.classList.add('flex');
          if (typeof lucide !== 'undefined' && lucide.createIcons) {
            lucide.createIcons({ root: modal });
          }
        }
      } catch (err) {
        console.error("Failed to fetch session", err);
      }
    }

    function setSessionViewMode(mode) {
      const btnTable = document.getElementById('btnViewTable');
      const btnFlow = document.getElementById('btnViewFlow');
      const btnDiff = document.getElementById('btnViewDiff');
      const btnSwarm = document.getElementById('btnViewSwarm');
      const tableContainer = document.getElementById('sessionViewTable');
      const flowContainer = document.getElementById('sessionViewFlow');
      const diffContainer = document.getElementById('sessionViewDiff');
      const swarmContainer = document.getElementById('sessionViewSwarm');

      const activeClass = 'px-2.5 py-1 rounded-md bg-brand-600 text-white font-medium shadow transition whitespace-nowrap';
      const inactiveClass = 'px-2.5 py-1 rounded-md text-gray-400 hover:text-white transition whitespace-nowrap';

      if (btnTable) btnTable.className = mode === 'table' ? activeClass : inactiveClass;
      if (btnFlow) btnFlow.className = mode === 'flow' ? activeClass : inactiveClass;
      if (btnDiff) {
        btnDiff.className = (mode === 'diff' ? activeClass : inactiveClass) + ' flex items-center space-x-1';
      }
      if (btnSwarm) {
        btnSwarm.className = (mode === 'swarm' ? activeClass : inactiveClass) + ' flex items-center space-x-1';
      }

      if (tableContainer) tableContainer.classList.toggle('hidden', mode !== 'table');
      if (flowContainer) flowContainer.classList.toggle('hidden', mode !== 'flow');
      if (diffContainer) {
        diffContainer.classList.toggle('hidden', mode !== 'diff');
      }
      if (swarmContainer) {
        swarmContainer.classList.toggle('hidden', mode !== 'swarm');
      }

      if (mode === 'diff') {
        onDiffStepChange();
      }
    }

    let currentSwarmLayoutMode = 'list';

    function setSwarmLayoutMode(mode) {
      currentSwarmLayoutMode = mode;
      const btnList = document.getElementById('btnSwarmList');
      const btnTree = document.getElementById('btnSwarmTree');
      if (btnList && btnTree) {
        if (mode === 'list') {
          btnList.className = 'px-2.5 py-1 rounded bg-brand-600 text-white font-medium transition text-xs flex items-center space-x-1 shadow';
          btnTree.className = 'px-2.5 py-1 rounded text-gray-400 hover:text-white transition text-xs flex items-center space-x-1';
        } else {
          btnTree.className = 'px-2.5 py-1 rounded bg-brand-600 text-white font-medium transition text-xs flex items-center space-x-1 shadow';
          btnList.className = 'px-2.5 py-1 rounded text-gray-400 hover:text-white transition text-xs flex items-center space-x-1';
        }
      }
      if (currentSessionData) {
        renderSwarmView(currentSessionData);
      }
    }
    window.setSwarmLayoutMode = setSwarmLayoutMode;

    function renderSwarmView(data) {
      const summaryEl = document.getElementById('modalSwarmSummary');
      const badgeEl = document.getElementById('modalSwarmBadge');
      const treeEl = document.getElementById('modalSwarmTree');
      if (!summaryEl || !treeEl) return;

      const btnList = document.getElementById('btnSwarmList');
      const btnTree = document.getElementById('btnSwarmTree');
      if (btnList && btnTree) {
        if (currentSwarmLayoutMode === 'list') {
          btnList.className = 'px-2.5 py-1 rounded bg-brand-600 text-white font-medium transition text-xs flex items-center space-x-1 shadow';
          btnTree.className = 'px-2.5 py-1 rounded text-gray-400 hover:text-white transition text-xs flex items-center space-x-1';
        } else {
          btnTree.className = 'px-2.5 py-1 rounded bg-brand-600 text-white font-medium transition text-xs flex items-center space-x-1 shadow';
          btnList.className = 'px-2.5 py-1 rounded text-gray-400 hover:text-white transition text-xs flex items-center space-x-1';
        }
      }

      const conv = data.conversation || {};
      const summary = data.fleet_summary || {};
      const totalAgents = summary.subagent_count ? (summary.subagent_count + 1) : ((data.children && data.children.length > 0) ? (data.children.length + 1) : 1);
      const totalTokens = summary.total_tokens || conv.tokens || conv.total_tokens || 0;
      const totalCost = summary.total_cost || conv.billed_cost || 0;
      const totalSteps = summary.total_steps || conv.total_steps || 0;
      const localTokens = conv.tokens || conv.total_tokens || 0;
      const shieldedTokens = Math.max(0, totalTokens - localTokens);
      const shieldingRatio = localTokens > 0 ? (totalTokens / localTokens).toFixed(1) : '1.0';

      summaryEl.innerHTML = `
        <div class="p-2.5 rounded-lg bg-pink-950/30 border border-pink-500/40">
          <span class="text-gray-400 block text-[10px] uppercase font-medium">Swarm Fleet</span>
          <span class="font-bold text-pink-400 font-mono mt-0.5 block text-sm">${totalAgents} Agents</span>
          <span class="text-[10px] text-gray-400">${(totalAgents > 1 ? (totalAgents - 1) + ' delegated' : 'Standalone')}</span>
        </div>
        <div class="p-2.5 rounded-lg bg-indigo-950/30 border border-indigo-500/40">
          <span class="text-gray-400 block text-[10px] uppercase font-medium">Fleet Tokens</span>
          <span class="font-bold text-indigo-400 font-mono mt-0.5 block text-sm">${formatTokens(totalTokens)}</span>
          <span class="text-[10px] text-gray-400">${formatTokens(shieldedTokens)} shielded</span>
        </div>
        <div class="p-2.5 rounded-lg bg-rose-950/30 border border-rose-500/40">
          <span class="text-gray-400 block text-[10px] uppercase font-medium">Fleet Cost</span>
          <span class="font-bold text-rose-400 font-mono mt-0.5 block text-sm">$${Number(totalCost).toFixed(2)}</span>
          <span class="text-[10px] text-gray-400">across ${totalSteps} ops</span>
        </div>
        <div class="p-2.5 rounded-lg bg-emerald-950/30 border border-emerald-500/40">
          <span class="text-gray-400 block text-[10px] uppercase font-medium">Context Shielding</span>
          <span class="font-bold text-emerald-400 font-mono mt-0.5 block text-sm">${shieldingRatio}x</span>
          <span class="text-[10px] text-gray-400">parent window saved</span>
        </div>
      `;

      if (badgeEl) {
        badgeEl.textContent = `${totalAgents} agent session${totalAgents === 1 ? '' : 's'} in campaign`;
      }

      treeEl.innerHTML = '';
      const isStatic = isStaticExportMode();

      function renderNodeCardContent(node, depth = 0, isCurrent = false, showRank = false, rankIdx = 0) {
        const roleBadgeClass = depth === 0 
          ? 'bg-brand-500/20 text-brand-300 border-brand-500/40' 
          : depth === 1 
            ? 'bg-pink-500/20 text-pink-300 border-pink-500/40' 
            : 'bg-purple-500/20 text-purple-300 border-purple-500/40';

        const ctxPct = (node.context_pct != null && !isNaN(node.context_pct)) ? node.context_pct : 0;
        const barColor = ctxPct > 80 ? 'bg-rose-500' : (ctxPct > 50 ? 'bg-amber-400' : 'bg-emerald-400');
        const maxTok = node.max_tokens || 1000000;
        const actTok = node.active_tokens != null ? node.active_tokens : (node.tokens || node.total_tokens || 0);
        const miniBarHtml = `
          <div class="flex items-center space-x-1.5 shrink-0" title="Context: ${ctxPct}% (~${formatTokens(actTok)} / ${formatTokens(maxTok)})">
            <div class="w-14 bg-dark-700 rounded-full h-1.5 overflow-hidden">
              <div class="h-full rounded-full ${barColor}" style="width: ${Math.min(ctxPct, 100)}%"></div>
            </div>
            <span class="text-[10px] font-mono text-gray-400 w-8 text-right">${ctxPct}%</span>
          </div>
        `;

        let compactionBadge = '';
        if (node.compaction_count > 0) {
          compactionBadge = `<span class="px-1.5 py-0.5 rounded text-[10px] font-mono font-medium bg-amber-950/80 text-amber-300 border border-amber-500/40 shrink-0" title="${node.compaction_count} compaction events (~${formatTokens(node.pruned_tokens || 0)} tokens pruned)">⚡ ${node.compaction_count} pruned</span>`;
        }

        const hasWk = (node.weekly_quota_pct != null && !isNaN(node.weekly_quota_pct));
        const wkStr = hasWk ? ` <span class="text-[10px] text-cyan-300 font-mono">(${Number(node.weekly_quota_pct).toFixed(2)}% wk)</span>` : '';

        return `
          <div class="flex items-center justify-between flex-wrap gap-2">
            <div class="flex items-center space-x-2 flex-wrap gap-y-1">
              ${showRank ? `<span class="text-gray-500 font-mono text-xs w-4">#${rankIdx + 1}</span>` : ''}
              ${(!showRank && depth > 0) ? `<span class="text-pink-400 font-mono text-xs">↳</span>` : ''}
              <span class="px-2 py-0.5 rounded text-[11px] font-semibold font-mono border ${roleBadgeClass}">
                ${node.role || (depth === 0 ? 'Root Coordinator' : 'Worker')}
              </span>
              <span class="font-medium text-white text-xs truncate max-w-xs" title="${node.title}">
                ${node.title}
              </span>
              ${formatModelBadgeHtml(node.model_name || 'Gemini', node.models_used || '')}
              ${compactionBadge}
              ${isCurrent ? `<span class="px-1.5 py-0.2 rounded text-[10px] bg-emerald-500/20 text-emerald-300 font-mono border border-emerald-500/40">Active</span>` : ''}
            </div>
            <div class="flex items-center space-x-3 text-xs font-mono">
              ${miniBarHtml}
              <span class="text-gray-400">${node.steps} steps</span>
              <span class="text-indigo-400">${formatTokens(node.tokens || node.total_tokens || 0)} tok</span>
              <span class="text-rose-400 font-bold">$${Number(node.cost || 0).toFixed(2)}${wkStr}</span>
              ${node.duration ? `<span class="text-emerald-400">${formatDuration(node.duration)}</span>` : ''}
              ${(!isStatic && !isCurrent) ? `
                <button onclick="inspectSession('${node.id}')" class="px-2 py-0.5 rounded bg-brand-600/80 hover:bg-brand-600 text-[10px] text-white font-sans transition">
                  Inspect ➔
                </button>
              ` : ''}
            </div>
          </div>
        `;
      }

      if (currentSwarmLayoutMode === 'list') {
        let nodes = data.fleet_nodes;
        if (!nodes || nodes.length === 0) {
          if (data.fleet_tree) {
            nodes = [];
            const collect = (n) => {
              nodes.push(n);
              if (n.children) n.children.forEach(collect);
            };
            collect(data.fleet_tree);
            nodes.sort((a, b) => ((b.cost || 0) - (a.cost || 0)) || ((b.tokens || 0) - (a.tokens || 0)));
          }
        }
        if (!nodes || nodes.length === 0) {
          treeEl.innerHTML = `
            <div class="text-center py-6 text-gray-500 font-mono text-xs">
              This session operated as a standalone agent with no delegated sub-agents.
            </div>
          `;
          return;
        }

        nodes.forEach((node, idx) => {
          const nodeCard = document.createElement('div');
          const isCurrent = Boolean(node.is_current);
          nodeCard.className = `p-3 rounded-lg border transition ${
            isCurrent 
              ? 'bg-brand-950/40 border-brand-500 ring-1 ring-brand-500/50 shadow-md' 
              : 'bg-dark-900/70 border-dark-700 hover:border-dark-600'
          }`;
          nodeCard.innerHTML = renderNodeCardContent(node, node.depth || 0, isCurrent, true, idx);
          treeEl.appendChild(nodeCard);
        });
      } else {
        function renderTreeNode(node, depth = 0, isLast = false) {
          const nodeCard = document.createElement('div');
          const isCurrent = Boolean(node.is_current);
          const indentClass = depth === 0 ? '' : depth === 1 ? 'ml-6 border-l-2 border-pink-500/40 pl-3' : 'ml-12 border-l-2 border-purple-500/40 pl-3';
          
          nodeCard.className = `p-3 rounded-lg border transition ${indentClass} ${
            isCurrent 
              ? 'bg-brand-950/40 border-brand-500 ring-1 ring-brand-500/50 shadow-md' 
              : 'bg-dark-900/70 border-dark-700 hover:border-dark-600'
          }`;

          nodeCard.innerHTML = renderNodeCardContent(node, depth, isCurrent, false, 0);
          treeEl.appendChild(nodeCard);

          if (node.children && node.children.length > 0) {
            node.children.forEach((child, i) => {
              renderTreeNode(child, depth + 1, i === node.children.length - 1);
            });
          }
        }

        if (data.fleet_tree) {
          renderTreeNode(data.fleet_tree, 0, true);
        } else if (data.children && data.children.length > 0) {
          renderTreeNode({
            id: conv.id,
            title: conv.title,
            role: conv.subagent_role || 'Root Coordinator',
            depth: 0,
            steps: conv.total_steps || 0,
            tokens: conv.tokens || conv.total_tokens || 0,
            cost: conv.billed_cost || 0,
            duration: conv.duration_seconds || 0,
            model_name: conv.model_name || 'Gemini',
            compaction_count: conv.compaction_count || 0,
            pruned_tokens: conv.pruned_tokens || 0,
            is_current: true,
            children: data.children.map(ch => ({
              id: ch.id,
              title: ch.title,
              role: ch.role,
              depth: ch.depth || 1,
              steps: ch.steps,
              tokens: ch.tokens,
              cost: ch.cost,
              model_name: ch.model_name || 'Gemini',
              duration: 0,
              is_current: false,
              children: []
            }))
          }, 0, true);
        } else {
          treeEl.innerHTML = `
            <div class="text-center py-6 text-gray-500 font-mono text-xs">
              This session operated as a standalone agent with no delegated sub-agents.
            </div>
          `;
        }
      }

      if (typeof lucide !== 'undefined' && lucide.createIcons) {
        lucide.createIcons({ root: treeEl });
      }
    }

    function populateDiffSelectors(steps) {
      const selectA = document.getElementById('diffSelectA');
      const selectB = document.getElementById('diffSelectB');
      if (!selectA || !selectB) return;
      selectA.innerHTML = '';
      selectB.innerHTML = '';

      if (!steps || steps.length === 0) return;

      for (let i = 0; i < steps.length; i++) {
        const s = steps[i];
        const label = `Step #${s.step_index}: ${s.activity || 'Step'} (${formatTokens(s.est_tokens)} tok)`;
        const optA = document.createElement('option');
        optA.value = s.step_index;
        optA.textContent = label;
        selectA.appendChild(optA);

        const optB = document.createElement('option');
        optB.value = s.step_index;
        optB.textContent = label;
        selectB.appendChild(optB);
      }

      if (steps.length > 1) {
        selectA.value = steps[steps.length - 2].step_index;
        selectB.value = steps[steps.length - 1].step_index;
      } else {
        selectA.value = steps[0].step_index;
        selectB.value = steps[0].step_index;
      }
    }

    function setDiffPreset(preset) {
      if (!currentSessionData || !currentSessionData.steps || currentSessionData.steps.length === 0) return;
      const steps = currentSessionData.steps;
      const selectA = document.getElementById('diffSelectA');
      const selectB = document.getElementById('diffSelectB');
      if (!selectA || !selectB) return;

      if (preset === 'prev') {
        const curBIdx = selectB.selectedIndex;
        if (curBIdx > 0) {
          selectA.selectedIndex = curBIdx - 1;
        } else if (steps.length > 1) {
          selectA.selectedIndex = steps.length - 2;
          selectB.selectedIndex = steps.length - 1;
        }
      } else if (preset === 'first_to_last') {
        selectA.selectedIndex = 0;
        selectB.selectedIndex = steps.length - 1;
      }
      onDiffStepChange();
    }

    async function onDiffStepChange() {
      const selectA = document.getElementById('diffSelectA');
      const selectB = document.getElementById('diffSelectB');
      const toggleCumulative = document.getElementById('diffCumulativeToggle');
      if (!selectA || !selectB || !currentSessionData) return;

      const stepA = parseInt(selectA.value, 10);
      const stepB = parseInt(selectB.value, 10);
      const cumulative = toggleCumulative ? toggleCumulative.checked : true;

      await loadTurnDiff(currentSessionData.conversation.id, stepA, stepB, cumulative);
    }

    function computeLocalTurnDiff(steps, stepA, stepB, cumulative) {
      let blocksA = [];
      let blocksB = [];

      for (const s of steps) {
        const sBlocks = s.blocks || [];
        if (cumulative) {
          if (s.step_index <= stepA) blocksA.push(...sBlocks);
          if (s.step_index <= stepB) blocksB.push(...sBlocks);
        } else {
          if (s.step_index === stepA) blocksA.push(...sBlocks);
          if (s.step_index === stepB) blocksB.push(...sBlocks);
        }
      }

      function norm(b) {
        const kind = b.block_type || b.type || b.kind || 'generic';
        const content = b.content || b.text || '';
        const hash = b.block_hash || b.hash || `${kind}:${content.substring(0, 100)}`;
        const tokens = b.est_tokens || Math.max(1, Math.round(content.length / 3.8));
        return {
          kind,
          block_type: kind,
          content,
          hash,
          step_index: b.step_index || 0,
          call_id: b.call_id,
          tool_name: b.tool_name,
          est_tokens: tokens
        };
      }

      const normA = blocksA.map(norm);
      const normB = blocksB.map(norm);

      const aKeys = new Set(normA.map(x => x.hash));
      const bKeys = new Set(normB.map(x => x.hash));

      const added = normB.filter(x => !aKeys.has(x.hash));
      const removed = normA.filter(x => !bKeys.has(x.hash));
      const common = normB.filter(x => aKeys.has(x.hash));

      const addedTokens = added.reduce((sum, x) => sum + x.est_tokens, 0);
      const removedTokens = removed.reduce((sum, x) => sum + x.est_tokens, 0);
      const commonTokens = common.reduce((sum, x) => sum + x.est_tokens, 0);

      const stepAObj = steps.find(s => s.step_index === stepA) || { step_index: stepA };
      const stepBObj = steps.find(s => s.step_index === stepB) || { step_index: stepB };

      return {
        conversation_id: currentSessionData.conversation.id,
        step_a: stepAObj,
        step_b: stepBObj,
        cumulative: cumulative,
        added: added,
        removed: removed,
        common: common,
        stats: {
          added_count: added.length,
          removed_count: removed.length,
          common_count: common.length,
          added_tokens: addedTokens,
          removed_tokens: removedTokens,
          common_tokens: commonTokens,
          net_token_delta: addedTokens - removedTokens,
          compaction_detected: removed.length > 0,
          pruned_step_indices: [...new Set(removed.map(x => x.step_index))],
          pruned_kinds: {},
          summary: `+${added.length} blocks (~${addedTokens} tok)`
        }
      };
    }

    async function loadTurnDiff(cid, stepA, stepB, cumulative) {
      try {
        let diffData = null;
        if (isStaticExportMode()) {
          diffData = computeLocalTurnDiff(currentSessionData.steps, stepA, stepB, cumulative);
        } else {
          const clientTz = Intl.DateTimeFormat().resolvedOptions().timeZone || '';
          const res = await fetch(`/api/turn-diff?conv_id=${encodeURIComponent(cid)}&a=${stepA}&b=${stepB}&cumulative=${cumulative}&tz=${encodeURIComponent(clientTz)}`);
          if (res.ok) {
            diffData = await res.json();
          } else {
            diffData = computeLocalTurnDiff(currentSessionData.steps, stepA, stepB, cumulative);
          }
        }
        renderTurnDiff(diffData);
      } catch (e) {
        console.error("Failed to fetch turn diff", e);
        if (currentSessionData && currentSessionData.steps) {
          const fallback = computeLocalTurnDiff(currentSessionData.steps, stepA, stepB, cumulative);
          renderTurnDiff(fallback);
        }
      }
    }

    function renderDiffBlock(block, mode) {
      const isAdded = mode === 'added';
      const isRemoved = mode === 'removed';
      const kind = block.block_type || block.kind || 'generic';
      const content = block.content || block.text || '';
      const tokens = block.est_tokens || 0;
      const stepIdx = block.step_index || 0;

      let borderCls = 'border-l-4 border-l-gray-600 bg-dark-900/30';
      let badgeCls = 'bg-gray-500/20 text-gray-300 border-gray-500/40';
      let signLabel = '= Retained';

      if (isAdded) {
        borderCls = 'border-l-4 border-l-emerald-500 bg-emerald-950/20';
        badgeCls = 'bg-emerald-500/20 text-emerald-300 border-emerald-500/40';
        signLabel = '+ Added';
      } else if (isRemoved) {
        borderCls = 'border-l-4 border-l-rose-500 bg-rose-950/20';
        badgeCls = 'bg-rose-500/20 text-rose-300 border-rose-500/40';
        signLabel = '- Evicted';
      }

      let kindIcon = 'file-text';
      let kindTitle = kind.toUpperCase();
      if (kind === 'user') { kindIcon = 'user'; kindTitle = 'User Prompt'; }
      else if (kind === 'assistant') { kindIcon = 'message-square'; kindTitle = 'Assistant Response'; }
      else if (kind === 'thinking') { kindIcon = 'brain-circuit'; kindTitle = 'Model Reasoning'; }
      else if (kind === 'tool_use') { kindIcon = 'wrench'; kindTitle = `Tool Call (${block.name || block.tool_name || 'Tool'})`; }
      else if (kind === 'tool_result') { kindIcon = 'check-square'; kindTitle = 'Tool Output'; }
      else if (kind === 'system') { kindIcon = 'cpu'; kindTitle = 'System Context'; }

      return `
        <div class="flex flex-col bg-dark-800 rounded-lg border border-dark-700 overflow-hidden ${borderCls} p-3.5">
          <div class="flex items-center justify-between">
            <div class="flex items-center space-x-2">
              <span class="px-2 py-0.5 rounded text-[10px] font-bold uppercase font-mono border ${badgeCls}">${signLabel}</span>
              <div class="flex items-center space-x-1.5 text-xs font-semibold text-gray-200">
                <i data-lucide="${kindIcon}" class="w-3.5 h-3.5 opacity-80"></i>
                <span>${kindTitle}</span>
              </div>
            </div>
            <div class="flex items-center space-x-2 text-[10px] font-mono">
              <span class="text-gray-400 font-bold">~${formatTokens(tokens)} tok</span>
              <span class="text-gray-500">Step #${stepIdx}</span>
            </div>
          </div>
          ${renderCollapsibleBody(content)}
        </div>
      `;
    }

    function renderTurnDiff(diffData) {
      if (!diffData) return;
      const stats = diffData.stats || {};

      // 1. Update KPI numbers
      document.getElementById('diffKpiAdded').textContent = `+${formatTokens(stats.added_tokens || 0)} tok`;
      document.getElementById('diffKpiAddedSub').textContent = `${(stats.added_count || 0).toLocaleString()} block${stats.added_count === 1 ? '' : 's'}`;

      document.getElementById('diffKpiRemoved').textContent = `-${formatTokens(stats.removed_tokens || 0)} tok`;
      document.getElementById('diffKpiRemovedSub').textContent = `${(stats.removed_count || 0).toLocaleString()} block${stats.removed_count === 1 ? '' : 's'}`;

      const delta = stats.net_token_delta || 0;
      const deltaEl = document.getElementById('diffKpiDelta');
      deltaEl.textContent = `${delta >= 0 ? '+' : ''}${formatTokens(delta)} tok`;
      deltaEl.className = delta > 0 ? 'font-bold text-emerald-400 font-mono mt-0.5 block text-sm' : (delta < 0 ? 'font-bold text-rose-400 font-mono mt-0.5 block text-sm' : 'font-bold text-indigo-300 font-mono mt-0.5 block text-sm');

      const compactionEl = document.getElementById('diffKpiCompaction');
      const compactionAlert = document.getElementById('diffCompactionAlert');
      const compactionDetail = document.getElementById('diffCompactionDetail');

      if (stats.compaction_detected) {
        compactionEl.textContent = `⚠️ Compaction (${stats.removed_count} pruned)`;
        compactionEl.className = 'font-bold text-amber-400 text-xs mt-0.5';
        if (compactionAlert) {
          compactionAlert.classList.remove('hidden');
          const prunedSteps = (stats.pruned_step_indices || []).join(', ') || 'earlier turns';
          compactionDetail.textContent = `Context Compaction / Truncation Boundary Detected: Older history blocks from step(s) ${prunedSteps} (~${formatTokens(stats.removed_tokens)} tokens) were evicted from the prompt window.`;
        }
      } else {
        compactionEl.textContent = '✓ Clean (0 pruned)';
        compactionEl.className = 'font-bold text-emerald-400 text-xs mt-0.5';
        if (compactionAlert) {
          compactionAlert.classList.add('hidden');
        }
      }

      // 2. Render diff stream
      const container = document.getElementById('diffStreamContainer');
      container.innerHTML = '';

      const added = diffData.added || [];
      const removed = diffData.removed || [];
      const common = diffData.common || [];

      if (added.length === 0 && removed.length === 0 && common.length === 0) {
        container.innerHTML = '<div class="text-xs text-gray-500 italic p-6 text-center">No blocks found between Turn A and Turn B.</div>';
        if (typeof lucide !== 'undefined' && lucide.createIcons) {
          lucide.createIcons({ root: container });
        }
        return;
      }

      // Evicted blocks section
      if (removed.length > 0) {
        const header = document.createElement('div');
        header.className = 'text-xs font-bold text-rose-400 uppercase tracking-wider flex items-center space-x-1.5 pt-1';
        header.innerHTML = `<i data-lucide="minus-circle" class="w-3.5 h-3.5"></i><span>Evicted / Pruned from Context (${removed.length} blocks • ~${formatTokens(stats.removed_tokens)} tok)</span>`;
        container.appendChild(header);

        for (const b of removed) {
          const el = document.createElement('div');
          el.innerHTML = renderDiffBlock(b, 'removed');
          container.appendChild(el.firstElementChild);
        }
      }

      // Added blocks section
      if (added.length > 0) {
        const header = document.createElement('div');
        header.className = 'text-xs font-bold text-emerald-400 uppercase tracking-wider flex items-center space-x-1.5 pt-2';
        header.innerHTML = `<i data-lucide="plus-circle" class="w-3.5 h-3.5"></i><span>Added to Context (${added.length} blocks • ~${formatTokens(stats.added_tokens)} tok)</span>`;
        container.appendChild(header);

        for (const b of added) {
          const el = document.createElement('div');
          el.innerHTML = renderDiffBlock(b, 'added');
          container.appendChild(el.firstElementChild);
        }
      }

      // Retained / Common blocks section (collapsible)
      if (common.length > 0) {
        const details = document.createElement('details');
        details.className = 'group bg-dark-900/60 rounded-lg border border-dark-700/60 p-3 mt-2';
        
        let commonBlocksHtml = '';
        for (const b of common) {
          commonBlocksHtml += renderDiffBlock(b, 'common');
        }

        details.innerHTML = `
          <summary class="text-xs text-gray-400 font-semibold cursor-pointer select-none hover:text-gray-200 transition flex items-center justify-between">
            <div class="flex items-center space-x-1.5">
              <span class="inline-block transition group-open:rotate-90">▸</span>
              <span>= Retained Context (${common.length} blocks • ~${formatTokens(stats.common_tokens)} tok)</span>
            </div>
            <span class="text-[10px] text-gray-500 font-mono">click to expand</span>
          </summary>
          <div class="mt-3 space-y-2 pt-2 border-t border-dark-800">
            ${commonBlocksHtml}
          </div>
        `;
        container.appendChild(details);
      }

      if (typeof lucide !== 'undefined' && lucide.createIcons) {
        lucide.createIcons({ root: container });
      }
    }

    function hashCode(str) {
      let hash = 0;
      if (!str || str.length === 0) return hash;
      for (let i = 0; i < str.length; i++) {
        const char = str.charCodeAt(i);
        hash = ((hash << 5) - hash) + char;
        hash = hash & hash;
      }
      return hash;
    }

    function getColorFromCallId(callId) {
      const colors = ['#f87171', '#fb923c', '#fbbf24', '#a3e635', '#34d399', '#22d3ee', '#38bdf8', '#818cf8', '#a78bfa', '#e879f9', '#f43f5e'];
      if (!callId) return '#6b7280';
      const hash = Math.abs(hashCode(callId));
      return colors[hash % colors.length];
    }

    function renderCollapsibleBody(content) {
      if (!content) return '';
      let formatted = content;
      try {
        const trimmed = content.trim();
        if ((trimmed.startsWith('{') && trimmed.endsWith('}')) || (trimmed.startsWith('[') && trimmed.endsWith(']'))) {
          formatted = JSON.stringify(JSON.parse(trimmed), null, 2);
        }
      } catch (e) {}

      const lines = formatted.split('\n');
      const escapedContent = formatted.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;');

      if (lines.length > 15 || formatted.length > 800) {
        return `
          <details class="group mt-2">
            <summary class="text-[10px] text-gray-400 cursor-pointer select-none hover:text-gray-200 transition font-mono flex items-center space-x-1 py-1">
              <span class="inline-block transition group-open:rotate-90">▸</span>
              <span>show ${lines.length} lines (${Math.round(formatted.length / 1024 * 10) / 10} KB)</span>
            </summary>
            <pre class="mt-1 text-[10px] text-gray-300 bg-dark-900/80 p-2.5 rounded border border-dark-700/60 whitespace-pre-wrap break-all overflow-x-auto max-h-[400px] overflow-y-auto font-mono leading-relaxed">${escapedContent}</pre>
          </details>
        `;
      } else {
        return `<pre class="mt-2 text-[10px] text-gray-300 bg-dark-900/80 p-2.5 rounded border border-dark-700/60 whitespace-pre-wrap break-all font-mono leading-relaxed">${escapedContent}</pre>`;
      }
    }

    function renderFlowSequence(steps) {
      const container = document.getElementById('modalFlowSequence');
      if (!container) return;
      container.innerHTML = '';

      if (!steps || steps.length === 0) {
        container.innerHTML = '<div class="text-xs text-gray-500 italic p-4 text-center">No steps found for this session.</div>';
        return;
      }

      let subagentCidMap = {};

      for (const step of steps) {
        const blocks = (step.blocks && step.blocks.length > 0) ? step.blocks : [];

        // Fallback for steps without parsed transcript blocks
        if (blocks.length === 0) {
          const row = document.createElement('div');
          row.className = 'flex flex-col bg-dark-800 rounded-lg border border-dark-700 p-3.5 border-l-4 border-l-gray-600';
          row.innerHTML = `
            <div class="flex items-center justify-between">
              <div class="flex items-center space-x-2 text-xs font-semibold text-gray-200">
                <i data-lucide="layers" class="w-3.5 h-3.5 opacity-70"></i>
                <span>${step.activity || 'Step'}</span>
                <span class="text-gray-400 font-mono text-[11px] font-normal">(${step.tool_or_source || step.source || ''})</span>
              </div>
              <div class="text-[10px] text-gray-500 font-mono">Step #${step.step_index}</div>
            </div>
            ${step.detail ? `<div class="mt-1 text-[11px] text-gray-300 font-mono">${step.detail}</div>` : ''}
          `;
          container.appendChild(row);
          continue;
        }

        for (const b of blocks) {
          const blockType = b.block_type || b.type;
          const callId = b.call_id;
          const content = b.content || '';
          const colorHex = b.color || getColorFromCallId(callId);

          const row = document.createElement('div');
          row.className = 'flex flex-col bg-dark-800 rounded-lg border border-dark-700 overflow-hidden';

          if (blockType === 'user' || blockType === 'system') {
            const isUser = blockType === 'user';
            const title = isUser ? 'User Prompt' : 'System';
            const icon = isUser ? 'user' : 'cpu';
            const headerColor = isUser ? 'border-l-blue-500' : 'border-l-gray-600';
            const bgColor = isUser ? 'bg-blue-950/20' : 'bg-dark-900/30';

            row.innerHTML = `
              <div class="p-3.5 border-l-4 ${headerColor} ${bgColor}">
                <div class="flex items-center justify-between">
                  <div class="flex items-center space-x-2 text-xs font-semibold text-gray-200">
                    <i data-lucide="${icon}" class="w-3.5 h-3.5 text-blue-400"></i>
                    <span>${title}</span>
                  </div>
                  <div class="text-[10px] text-gray-500 font-mono">Step #${step.step_index}</div>
                </div>
                ${renderCollapsibleBody(content)}
              </div>
            `;
            container.appendChild(row);
            continue;
          }

          if (blockType === 'thinking') {
            row.innerHTML = `
              <div class="p-3.5 border-l-4 border-l-purple-500 bg-purple-950/15">
                <div class="flex items-center justify-between">
                  <div class="flex items-center space-x-2 text-xs font-semibold text-purple-300">
                    <i data-lucide="brain-circuit" class="w-3.5 h-3.5 text-purple-400"></i>
                    <span>Model Reasoning (Thinking)</span>
                  </div>
                  <div class="text-[10px] text-gray-500 font-mono">Step #${step.step_index}</div>
                </div>
                ${renderCollapsibleBody(content)}
              </div>
            `;
            container.appendChild(row);
            continue;
          }

          if (blockType === 'assistant') {
            row.innerHTML = `
              <div class="p-3.5 border-l-4 border-l-indigo-500 bg-indigo-950/15">
                <div class="flex items-center justify-between">
                  <div class="flex items-center space-x-2 text-xs font-semibold text-indigo-200">
                    <i data-lucide="message-square" class="w-3.5 h-3.5 text-indigo-400"></i>
                    <span>Assistant Response</span>
                  </div>
                  <div class="text-[10px] text-gray-500 font-mono">Step #${step.step_index}</div>
                </div>
                ${renderCollapsibleBody(content)}
              </div>
            `;
            container.appendChild(row);
            continue;
          }

          if (blockType === 'tool_use') {
            row.style.borderLeft = `4px solid ${colorHex}`;
            const toolName = b.tool_name || 'Tool Call';
            const isSubagent = b.is_subagent || toolName === 'invoke_subagent';
            const isSkill = b.is_skill || Boolean(b.skill_name);
            const isMcp = Boolean(b.mcp_server) || toolName.startsWith('mcp_') || toolName === 'call_mcp_tool';

            let badgesHtml = '';
            if (isSubagent) {
              badgesHtml += `<span class="px-2 py-0.5 rounded text-[10px] font-semibold bg-pink-950/80 text-pink-300 border border-pink-500/40 flex items-center space-x-1"><i data-lucide="bot" class="w-3 h-3"></i><span>Sub-Agent</span></span>`;
            }
            if (isSkill) {
              badgesHtml += `<span class="px-2 py-0.5 rounded text-[10px] font-semibold bg-purple-950/80 text-purple-300 border border-purple-500/40 flex items-center space-x-1"><i data-lucide="sparkles" class="w-3 h-3"></i><span>Skill: ${b.skill_name || 'Skill'}</span></span>`;
            }
            if (isMcp) {
              const serverName = b.mcp_server || toolName.replace('mcp_', '');
              badgesHtml += `<span class="px-2 py-0.5 rounded text-[10px] font-semibold bg-cyan-950/80 text-cyan-300 border border-cyan-500/40 font-mono flex items-center space-x-1"><i data-lucide="plug" class="w-3 h-3"></i><span>MCP: ${serverName}</span></span>`;
            }

            // Sub-agent task cards isolation
            let subagentCardHtml = '';
            if (isSubagent && b.subagents && b.subagents.length > 0) {
              for (const sa of b.subagents) {
                const saRole = sa.Role || sa.role || 'Autonomous Worker';
                const saModel = sa.Model || sa.model || 'inherit';
                const saType = sa.TypeName || sa.type || 'self';
                const saPrompt = sa.Prompt || sa.prompt || '';
                const promptLines = saPrompt ? saPrompt.split('\n').length : 0;

                subagentCardHtml += `
                  <div class="mt-3 p-3 rounded-lg bg-dark-900/90 border border-pink-500/30 space-y-2">
                    <div class="flex items-center justify-between">
                      <div class="flex items-center space-x-2">
                        <span class="px-2 py-0.5 rounded bg-pink-500/20 text-pink-300 font-semibold text-xs font-mono flex items-center space-x-1">
                          <i data-lucide="bot" class="w-3 h-3"></i>
                          <span>${saRole}</span>
                        </span>
                        <span class="px-1.5 py-0.5 rounded bg-dark-800 text-gray-300 text-[10px] font-mono border border-dark-700">model: ${saModel}</span>
                        <span class="px-1.5 py-0.5 rounded bg-dark-800 text-gray-400 text-[10px] font-mono border border-dark-700">type: ${saType}</span>
                      </div>
                      <div class="flex items-center space-x-2">
                        ${(() => {
                          if (currentSessionData && currentSessionData.children) {
                            const matchedChild = currentSessionData.children.find(ch => 
                              (ch.step_index === step.step_index) || 
                              (ch.role && saRole && ch.role.toLowerCase() === saRole.toLowerCase())
                            );
                            if (matchedChild) {
                              return `<button onclick="inspectSession('${matchedChild.id}')" class="px-2 py-0.5 rounded bg-pink-600/80 hover:bg-pink-600 text-white font-mono text-[10px] transition flex items-center space-x-1"><i data-lucide="external-link" class="w-3 h-3"></i><span>Inspect Flow (${matchedChild.steps} ops)</span></button>`;
                            }
                          }
                          return '';
                        })()}
                        <span class="text-[10px] text-emerald-400 font-mono font-medium flex items-center space-x-1">
                          <span class="w-1.5 h-1.5 rounded-full bg-emerald-400 animate-pulse"></span>
                          <span>Dispatched</span>
                        </span>
                      </div>
                    </div>
                    ${saPrompt ? `
                      <details class="group">
                        <summary class="text-[10px] text-pink-300/80 cursor-pointer select-none hover:text-pink-200 transition font-mono flex items-center space-x-1">
                          <span class="inline-block transition group-open:rotate-90">▸</span>
                          <span>show task prompt (${promptLines} lines)</span>
                        </summary>
                        <pre class="mt-1 text-[10px] text-gray-300 bg-dark-950/80 p-2 rounded border border-dark-800 whitespace-pre-wrap break-all font-mono max-h-[300px] overflow-y-auto">${saPrompt.replace(/&/g, '&amp;').replace(/</g, '&lt;').replace(/>/g, '&gt;')}</pre>
                      </details>
                    ` : ''}
                  </div>
                `;
              }
            }

            row.innerHTML = `
              <div class="p-3.5 bg-amber-950/10">
                <div class="flex items-center justify-between">
                  <div class="flex items-center space-x-2.5">
                    <span class="px-2 py-0.5 rounded text-xs font-mono font-bold border flex items-center space-x-1.5" style="background-color: ${colorHex}20; color: ${colorHex}; border-color: ${colorHex}50;">
                      <i data-lucide="wrench" class="w-3.5 h-3.5"></i>
                      <span>${toolName}</span>
                    </span>
                    ${badgesHtml}
                  </div>
                  <div class="flex items-center space-x-2 text-[10px] text-gray-500 font-mono">
                    ${callId ? `<span class="px-1.5 py-0.5 rounded bg-dark-900 border border-dark-700 text-gray-400">id: ${callId}</span>` : ''}
                    <span>Step #${step.step_index}</span>
                  </div>
                </div>
                ${subagentCardHtml ? subagentCardHtml : renderCollapsibleBody(content)}
              </div>
            `;
            container.appendChild(row);
            continue;
          }

          if (blockType === 'tool_result') {
            row.style.borderLeft = `4px solid ${colorHex}`;
            const pairedName = b.paired_tool_name || 'Tool';
            const isSubagent = b.is_subagent || pairedName === 'invoke_subagent';
            const subagentCid = b.subagent_conversation_id;

            let inspectSubagentBtn = '';
            if (subagentCid) {
              inspectSubagentBtn = `
                <button onclick="inspectSession('${subagentCid}')" class="px-2.5 py-1 rounded bg-pink-600 hover:bg-pink-500 text-white font-medium text-[11px] transition shadow-md shadow-pink-900/30 flex items-center space-x-1.5">
                  <i data-lucide="external-link" class="w-3.5 h-3.5"></i>
                  <span>Inspect Sub-Agent Flow</span>
                </button>
              `;
            }

            row.innerHTML = `
              <div class="p-3.5 bg-emerald-950/10">
                <div class="flex items-center justify-between">
                  <div class="flex items-center space-x-2.5">
                    <span class="px-2 py-0.5 rounded text-xs font-mono font-bold border flex items-center space-x-1.5" style="background-color: ${colorHex}20; color: ${colorHex}; border-color: ${colorHex}50;">
                      <i data-lucide="check-square" class="w-3.5 h-3.5"></i>
                      <span>${pairedName} Result</span>
                    </span>
                    ${isSubagent ? `<span class="px-2 py-0.5 rounded text-[10px] font-semibold bg-pink-950/80 text-pink-300 border border-pink-500/40 font-mono">Sub-Agent Output</span>` : ''}
                    ${inspectSubagentBtn}
                  </div>
                  <div class="flex items-center space-x-2 text-[10px] text-gray-500 font-mono">
                    ${callId ? `<span class="px-1.5 py-0.5 rounded bg-dark-900 border border-dark-700 text-gray-400">id: ${callId}</span>` : ''}
                    <span>Step #${step.step_index}</span>
                  </div>
                </div>
                ${renderCollapsibleBody(content)}
              </div>
            `;
            container.appendChild(row);
            continue;
          }

          // Other block types
          row.innerHTML = `
            <div class="p-3.5 border-l-4 border-l-gray-600 bg-dark-900/30">
              <div class="flex items-center justify-between">
                <div class="flex items-center space-x-2 text-xs font-semibold text-gray-200">
                  <i data-lucide="circle" class="w-3.5 h-3.5 opacity-70"></i>
                  <span>${blockType}</span>
                </div>
                <div class="text-[10px] text-gray-500 font-mono">Step #${step.step_index}</div>
              </div>
              ${renderCollapsibleBody(content)}
            </div>
          `;
          container.appendChild(row);
        }
      }
      if (typeof lucide !== 'undefined' && lucide.createIcons) {
        lucide.createIcons({ root: container });
      }
    }

    function closeModal() {
      const modal = document.getElementById('sessionModal');
      if (modal) {
        modal.classList.add('hidden');
        modal.classList.remove('flex');
      }
    }

    let dbUpdateDebounceTimer = null;
    let pendingDashboardRefresh = false;

    if (typeof document !== 'undefined') {
      document.addEventListener('visibilitychange', () => {
        if (!document.hidden && pendingDashboardRefresh) {
          console.log("⚡ Tab became visible with pending SQLite update. Refreshing UI...");
          pendingDashboardRefresh = false;
          fetchDashboardData({ source: 'sse' });
        }
      });
    }

    function initLiveSyncSSE() {
      let evtSource = null;

      function connect() {
        evtSource = new EventSource('/api/events');

        evtSource.addEventListener('connected', (event) => {
          const badge = document.getElementById('liveSyncBadge');
          const text = document.getElementById('syncText');
          if (badge) badge.className = 'px-3 py-1.5 rounded-md bg-emerald-950/60 border border-emerald-500/30 text-emerald-300 text-xs font-medium flex items-center space-x-1.5 transition select-none';
          if (text && !summaryFetchFailed) text.textContent = 'Live Sync: SSE Active';
          try {
            if (event.data) {
              const d = JSON.parse(event.data);
              if (d && d.quota) renderQuotaSection(d.quota);
            }
          } catch (e) {}
        });

        evtSource.addEventListener('db_update', (event) => {
          console.log("⚡ SQLite change detected via SSE. Refreshing UI...");
          try {
            if (event.data) {
              const d = JSON.parse(event.data);
              if (d && (d.quota || d.quota_summary)) renderQuotaSection(d.quota || d.quota_summary);
            }
          } catch (e) {}

          if (typeof document !== 'undefined' && document.hidden) {
            pendingDashboardRefresh = true;
            return;
          }

          if (dbUpdateDebounceTimer) {
            clearTimeout(dbUpdateDebounceTimer);
          }
          // 2000ms SSE debounce window (previously 300ms) to coalesce rapid sub-agent writes
          const sseDebounceMs = 2000;
          dbUpdateDebounceTimer = setTimeout(() => {
            dbUpdateDebounceTimer = null;
            fetchDashboardData({ source: 'sse' });
          }, sseDebounceMs);
        });

        evtSource.addEventListener('quota_update', (event) => {
          try {
            if (event.data) {
              const d = JSON.parse(event.data);
              renderQuotaSection(d.quota || d);
            }
          } catch (e) {
            console.error("Failed to parse quota_update SSE event", e);
          }
        });

        evtSource.onerror = () => {
          const badge = document.getElementById('liveSyncBadge');
          const text = document.getElementById('syncText');
          if (badge) badge.className = 'px-3 py-1.5 rounded-md bg-amber-950/60 border border-amber-500/30 text-amber-300 text-xs font-medium flex items-center space-x-1.5 transition select-none';
          if (text) text.textContent = 'Live Sync: Reconnecting...';
          try { evtSource.close(); } catch (e) {}
          setTimeout(connect, 3000);
        };
      }

      connect();
    }

    async function loadProjectsFilter() {
      try {
        const projects = await fetchJson('/api/projects');
        const filterSelect = document.getElementById('projectFilter');
        if (filterSelect && Array.isArray(projects) && projects.length > 0) {
          projects.forEach(p => {
            if (!Array.from(filterSelect.options).some(o => o.value === p)) {
              const opt = document.createElement('option');
              opt.value = p;
              opt.textContent = p;
              filterSelect.appendChild(opt);
            }
          });
          filterSelect.value = currentProject;
          filterSelect.classList.remove('hidden');
        }
      } catch (e) {
        console.error('Failed to load projects', e);
      }
    }

    document.addEventListener('DOMContentLoaded', () => {
      ensureChartInitialized();
      initTier2VisibilityObserver();
      updateProjectFilterUI(currentProject);
      loadProjectsFilter();
      if (typeof lucide !== 'undefined' && lucide.createIcons) {
        lucide.createIcons();
      }
      fetchDashboardData().finally(() => {
        if (!isStaticExportMode()) {
          initLiveSyncSSE();
        }
      });
    });
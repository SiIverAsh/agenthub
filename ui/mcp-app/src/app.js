import {
  App,
  applyDocumentTheme,
  applyHostStyleVariables,
} from '@modelcontextprotocol/ext-apps';

const DEFAULT_ROW_H = 52;
const GRAPH_PAD_X = 12;
const GRAPH_RIGHT_PAD = 12;

const AGENTS = {
  antigravity: { label: 'Antigravity', icon: '✦', color: '#818cf8', stroke: '#c7d2fe', haloColor: '#6366f1', textColor: '#a5b4fc' },
  codex:       { label: 'Codex',       icon: '◈', color: '#34d399', stroke: '#a7f3d0', haloColor: '#10b981', textColor: '#6ee7b7' },
  'claude-code': { label: 'Claude Code', icon: '◆', color: '#fb923c', stroke: '#fed7aa', haloColor: '#f97316', textColor: '#fdba74' },
  copilot:     { label: 'Copilot',     icon: '⌘', color: '#4ade80', stroke: '#bbf7d0', haloColor: '#22c55e', textColor: '#86efac' },
  'github-copilot': { label: 'Copilot', icon: '⌘', color: '#4ade80', stroke: '#bbf7d0', haloColor: '#22c55e', textColor: '#86efac' },
  deepseek:    { label: 'DeepSeek',    icon: '◉', color: '#38bdf8', stroke: '#bae6fd', haloColor: '#0ea5e9', textColor: '#7dd3fc' },
  dsh:         { label: 'DeepSeek',    icon: '◉', color: '#38bdf8', stroke: '#bae6fd', haloColor: '#0ea5e9', textColor: '#7dd3fc' },
};

const RIPPLE_SELECTOR = '.btn, .project-item, .node-row, .host-pill, .seg-btn, .itab, .crumb-btn, .search-hit';

function installClickRipples() {
  document.addEventListener('pointerdown', (e) => {
    if (e.button !== 0) return;
    const target = e.target.closest(RIPPLE_SELECTOR);
    if (!target || target.disabled) return;
    const rect = target.getBoundingClientRect();
    const size = Math.max(rect.width, rect.height) * 1.15;
    const ripple = document.createElement('span');
    ripple.className = 'click-ripple';
    ripple.style.width = `${size}px`;
    ripple.style.height = `${size}px`;
    ripple.style.left = `${e.clientX - rect.left}px`;
    ripple.style.top = `${e.clientY - rect.top}px`;
    target.appendChild(ripple);
    ripple.addEventListener('animationend', () => ripple.remove(), { once: true });
  });
}

function animateElement(el, cls = 'animating') {
  if (!el) return;
  el.classList.remove(cls);
  void el.offsetWidth;
  el.classList.add(cls);
}

function getAgent(name) {
  const key = String(name || '').toLowerCase();
  return AGENTS[key] || {
    label: name || 'Agent',
    icon: '●',
    color: '#94a3b8',
    stroke: '#e2e8f0',
    haloColor: '#64748b',
    textColor: '#cbd5e1',
  };
}

function escapeHtml(raw) {
  return String(raw ?? '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

function formatShortTime(iso) {
  if (!iso) return '';
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso).slice(0, 16);
  const pad = (n) => String(n).padStart(2, '0');
  return `${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`;
}

const state = {
  projects: [],
  selectedProjectId: null,
  graph: null,
  selectedNodeId: null,
  nodeDetail: null,
  viewMode: 'graph',
  hostFilter: 'all',
  inspectorTab: 'summary',
  mobilePane: 'tree',
  initialFocus: { projectId: null, nodeId: null, view: null },
  hostConnected: false,
  bootstrapped: false,
  bootstrapping: false,
  offline: false,
};

const reqSeq = { project: 0, node: 0, search: 0 };
let toastTimer = null;
let retryTimer = null;

function clearRetryTimer() {
  if (retryTimer !== null) {
    clearTimeout(retryTimer);
    retryTimer = null;
  }
}

function scheduleOfflineRetry() {
  clearRetryTimer();
  retryTimer = setTimeout(() => {
    retryTimer = null;
    if (state.hostConnected && state.offline && !state.bootstrapping) {
      bootstrap({ silent: true });
    }
  }, 5000);
}

function showToast(msg) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.hidden = false;
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => { el.hidden = true; }, 2400);
}

function applyHostContext(ctx) {
  if (!ctx) return;
  if (ctx.theme) {
    applyDocumentTheme(ctx.theme);
  }
  if (ctx.styles?.variables) {
    applyHostStyleVariables(ctx.styles.variables);
  }
}

const app = new App({ name: 'AgentHub', version: '0.1.0' }, {});

async function callServer(name, args = {}) {
  const res = await app.callServerTool({ name, arguments: args });
  if (res?.isError) {
    const errText = res.content?.map((c) => c.text || '').join('\n') || `Tool ${name} failed`;
    throw new Error(errText.replace(/^Error:\s*/i, ''));
  }
  if (res?.structuredContent !== undefined && res.structuredContent !== null) {
    return res.structuredContent;
  }
  const text = res?.content?.[0]?.text || '';
  if (!text) return null;
  try {
    return JSON.parse(text);
  } catch {
    return text;
  }
}

function setMobilePane(pane) {
  state.mobilePane = pane;
  document.querySelector('.workspace').dataset.mobilePane = pane;
  document.getElementById('tab-compact-tree').classList.toggle('active', pane === 'tree');
  document.getElementById('tab-compact-detail').classList.toggle('active', pane === 'detail');
}

function getAncestorsSet(nodeId) {
  const set = new Set();
  if (!nodeId || !state.graph?.nodes) return set;
  const byId = new Map(state.graph.nodes.map((n) => [n.node_id, n]));
  const stack = [nodeId];
  while (stack.length) {
    const cur = stack.pop();
    if (!cur || set.has(cur)) continue;
    set.add(cur);
    const node = byId.get(cur);
    if (node?.parent_ids) {
      for (const pid of node.parent_ids) {
        if (!set.has(pid)) stack.push(pid);
      }
    }
  }
  return set;
}

function renderProjects() {
  document.getElementById('projects-count').textContent = String(state.projects.length);
  const listEl = document.getElementById('project-list');
  const selEl = document.getElementById('compact-project-select');

  if (!state.projects.length) {
    listEl.innerHTML = `<div class="empty-state">—</div>`;
    selEl.innerHTML = `<option value="">—</option>`;
    return;
  }

  listEl.innerHTML = state.projects.map((p) => {
    const active = p.project_id === state.selectedProjectId ? 'active' : '';
    return `
      <button class="project-item ${active}" data-pid="${escapeHtml(p.project_id)}" type="button">
        <div class="project-top">
          <div class="project-name">${escapeHtml(p.name)}</div>
          <div class="project-counts">
            ${p.dirty_node_count ? `<span style="color:var(--warning)" title="${p.dirty_node_count} dirty">●</span>` : ''}
            <span>${p.node_count}</span>
          </div>
        </div>
      </button>
    `;
  }).join('');

  listEl.querySelectorAll('.project-item').forEach((btn) => {
    btn.addEventListener('click', () => selectProject(btn.dataset.pid));
  });

  selEl.innerHTML = state.projects.map((p) => {
    const sel = p.project_id === state.selectedProjectId ? 'selected' : '';
    return `<option value="${escapeHtml(p.project_id)}" ${sel}>${escapeHtml(p.name)} (${p.node_count})</option>`;
  }).join('');
}

function renderRepoBar() {
  if (!state.graph) return;
  document.getElementById('repo-title').textContent = state.graph.project.name;
  const hosts = state.graph.hosts || [];
  document.getElementById('tree-stats').textContent =
    `${state.graph.nodes.length}N · ${state.graph.branches.length}B · ${hosts.length}H`;

  document.getElementById('btn-view-graph').classList.toggle('active', state.viewMode === 'graph');
  document.getElementById('btn-view-hosts').classList.toggle('active', state.viewMode === 'hosts');

  const pills = [
    { host_id: 'all', label: '全部', online: null },
    ...hosts.map((h) => ({ host_id: h.host_id, label: h.host_id, online: h.online })),
  ];
  const el = document.getElementById('host-filters');
  el.innerHTML = pills.map((p) => {
    const active = state.hostFilter === p.host_id ? 'active' : '';
    const dot = p.online === null ? '' : `<span class="dot ${p.online ? 'dot-online' : 'dot-offline'}"></span>`;
    return `<button class="host-pill ${active}" data-host="${escapeHtml(p.host_id)}" type="button">${dot}<span>${escapeHtml(p.label)}</span></button>`;
  }).join('');
  el.querySelectorAll('.host-pill').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.hostFilter = btn.dataset.host;
      renderRepoBar();
      renderTree();
    });
  });
}

function computeVisualLanes(nodes, edges) {
  const idxById = new Map(nodes.map((n, i) => [n.node_id, i]));
  const spans = new Map();
  const ensureSpan = (track, idx) => {
    const cur = spans.get(track);
    if (!cur) spans.set(track, { start: idx, end: idx });
    else {
      if (idx < cur.start) cur.start = idx;
      if (idx > cur.end) cur.end = idx;
    }
  };

  nodes.forEach((n, idx) => ensureSpan(n.lane || 0, idx));
  edges.forEach((e) => {
    const pIdx = idxById.get(e.parent_id);
    const cIdx = idxById.get(e.child_id);
    if (pIdx === undefined || cIdx === undefined) return;
    const pTrack = nodes[pIdx].lane || 0;
    const cTrack = nodes[cIdx].lane || 0;
    const lo = Math.min(pIdx, cIdx);
    const hi = Math.max(pIdx, cIdx);
    if (pTrack === cTrack) {
      ensureSpan(pTrack, lo);
      ensureSpan(pTrack, hi);
    } else {
      ensureSpan(cTrack, lo);
      ensureSpan(cTrack, hi);
    }
  });

  const trackToVisual = new Map();
  const laneEnds = [];
  if (spans.has(0)) {
    trackToVisual.set(0, 0);
    laneEnds[0] = spans.get(0).end;
  }

  const ordered = [...spans.entries()]
    .filter(([track]) => track !== 0)
    .sort((a, b) => a[1].start - b[1].start || a[1].end - b[1].end || a[0] - b[0]);

  for (const [track, span] of ordered) {
    let assigned = -1;
    for (let v = 1; v < laneEnds.length; v++) {
      if (laneEnds[v] < span.start) {
        assigned = v;
        break;
      }
    }
    if (assigned === -1) {
      assigned = Math.max(1, laneEnds.length);
    }
    laneEnds[assigned] = span.end;
    trackToVisual.set(track, assigned);
  }

  return nodes.map((n) => trackToVisual.get(n.lane || 0) ?? 0);
}

function buildEdgePath(pIdx, pLane, cIdx, cLane, laneStep, rowCenters, rowHeights, opts = {}) {
  const x1 = GRAPH_PAD_X + pLane * laneStep;
  const y1 = rowCenters[pIdx] ?? (pIdx * DEFAULT_ROW_H + DEFAULT_ROW_H / 2);
  const x2 = GRAPH_PAD_X + cLane * laneStep;
  const y2 = rowCenters[cIdx] ?? (cIdx * DEFAULT_ROW_H + DEFAULT_ROW_H / 2);
  const pH = rowHeights[pIdx] ?? DEFAULT_ROW_H;
  const cH = rowHeights[cIdx] ?? DEFAULT_ROW_H;
  if (x1 === x2) {
    if (y2 >= y1) return `M ${x1} ${y1} L ${x2} ${y2}`;
    const bowX = x1 + Math.max(8, laneStep * 0.65);
    const midY = (y1 + y2) / 2;
    return `M ${x1} ${y1} C ${bowX} ${midY}, ${bowX} ${midY}, ${x2} ${y2}`;
  }
  if (y2 > y1) {
    if (cIdx - pIdx === 1) {
      const midY = (y1 + y2) / 2;
      return `M ${x1} ${y1} C ${x1} ${midY}, ${x2} ${midY}, ${x2} ${y2}`;
    }
    if (!opts.isMerge && cLane > pLane && !opts.childLaneBlocked) {
      const curveEndY = y1 + Math.min(pH * 0.86, (y2 - y1) * 0.65);
      return `M ${x1} ${y1} C ${x1} ${y1 + (curveEndY - y1) * 0.55}, ${x2} ${y1 + (curveEndY - y1) * 0.44}, ${x2} ${curveEndY} L ${x2} ${y2}`;
    }
    const curveStartY = y2 - Math.min(cH * 0.86, (y2 - y1) * 0.65);
    return `M ${x1} ${y1} L ${x1} ${curveStartY} C ${x1} ${y2 - (y2 - curveStartY) * 0.44}, ${x2} ${y2 - (y2 - curveStartY) * 0.55}, ${x2} ${y2}`;
  }
  const midY = (y1 + y2) / 2;
  return `M ${x1} ${y1} C ${x1} ${midY}, ${x2} ${midY}, ${x2} ${y2}`;
}

let treeResizeObserver = null;
let treeResizeRaf = 0;

function drawGraphSvg(container, nodes, edges, visualLanes, idxById, byId, ancestors, laneStep, svgW) {
  const wrap = container.querySelector('.graph-wrap');
  const svg = container.querySelector('.graph-svg');
  if (!wrap || !svg) return;

  const rowEls = [...wrap.querySelectorAll('.node-row')];
  const rowCenters = rowEls.map((el) => el.offsetTop + el.offsetHeight / 2);
  const rowHeights = rowEls.map((el) => el.offsetHeight);
  const svgH = Math.max(wrap.scrollHeight, nodes.length * DEFAULT_ROW_H);

  const laneRowSets = new Map();
  visualLanes.forEach((lane, idx) => {
    if (!laneRowSets.has(lane)) laneRowSets.set(lane, new Set());
    laneRowSets.get(lane).add(idx);
  });

  function hasNodeBetween(lane, a, b) {
    const rows = laneRowSets.get(lane);
    if (!rows) return false;
    const lo = Math.min(a, b);
    const hi = Math.max(a, b);
    for (let r = lo + 1; r < hi; r++) {
      if (rows.has(r)) return true;
    }
    return false;
  }

  let dimEdges = '';
  let activeEdges = '';
  edges.forEach((e) => {
    const p = byId.get(e.parent_id);
    const c = byId.get(e.child_id);
    if (!p || !c) return;
    const pIdx = idxById.get(p.node_id);
    const cIdx = idxById.get(c.node_id);
    const pLane = visualLanes[pIdx] ?? 0;
    const cLane = visualLanes[cIdx] ?? 0;
    const onChain = ancestors.has(p.node_id) && ancestors.has(c.node_id);
    const owner = (c.is_merge && pLane !== cLane) ? p : c;
    const color = getAgent(owner.agent).haloColor;
    const dash = e.edge_type === 'git_inferred' ? 'stroke-dasharray="4 3"' : '';
    const d = buildEdgePath(pIdx, pLane, cIdx, cLane, laneStep, rowCenters, rowHeights, {
      isMerge: Boolean(c.is_merge),
      childLaneBlocked: hasNodeBetween(cLane, pIdx, cIdx),
    });
    const markup = `<path d="${d}" fill="none" stroke="${color}" stroke-width="${onChain ? 2.2 : 1.4}" ${dash} stroke-linecap="round" opacity="${onChain ? 1 : 0.32}" />`;
    if (onChain) activeEdges += markup;
    else dimEdges += markup;
  });

  const dotR = laneStep < 12 ? 3.5 : 4.2;
  const selDotR = laneStep < 12 ? 4.6 : 5.4;
  let dotsSvg = '';
  nodes.forEach((n, idx) => {
    const cx = GRAPH_PAD_X + (visualLanes[idx] ?? 0) * laneStep;
    const cy = rowCenters[idx] ?? (idx * DEFAULT_ROW_H + DEFAULT_ROW_H / 2);
    const isSel = n.node_id === state.selectedNodeId;
    const onChain = ancestors.has(n.node_id);
    const ag = getAgent(n.agent);
    if (isSel) {
      dotsSvg += `<circle class="graph-halo" cx="${cx}" cy="${cy}" r="${selDotR + 4}" fill="${ag.haloColor}" opacity="0.24" />`;
    }
    dotsSvg += `<circle class="graph-dot" cx="${cx}" cy="${cy}" r="${isSel ? selDotR : dotR}" fill="${ag.color}" stroke="${ag.stroke}" stroke-width="1.4" opacity="${onChain ? 1 : 0.36}" />`;
  });

  svg.setAttribute('width', String(svgW));
  svg.setAttribute('height', String(svgH));
  svg.innerHTML = `${dimEdges}${activeEdges}${dotsSvg}`;
}

function renderTree() {
  const container = document.getElementById('tree-scroll');
  if (!state.graph?.nodes?.length) {
    container.innerHTML = `<div class="empty-state">—</div>`;
    return;
  }
  if (state.viewMode === 'hosts') {
    renderHostsView(container);
  } else {
    renderGraphView(container);
  }
}

function renderGraphView(container) {
  const nodes = state.graph.nodes;
  const edges = state.graph.edges || [];
  const hostsById = new Map((state.graph.hosts || []).map((h) => [h.host_id, h]));
  const idxById = new Map(nodes.map((n, i) => [n.node_id, i]));
  const byId = new Map(nodes.map((n) => [n.node_id, n]));
  const ancestors = getAncestorsSet(state.selectedNodeId);

  const visualLanes = computeVisualLanes(nodes, edges);
  const maxLane = Math.max(0, ...visualLanes);
  const containerW = container.clientWidth || 360;
  const maxGraphW = Math.max(48, Math.min(148, Math.floor(containerW * 0.34)));
  const laneStep = maxLane > 0
    ? Math.max(8, Math.min(18, Math.floor((maxGraphW - GRAPH_PAD_X - GRAPH_RIGHT_PAD) / maxLane)))
    : 18;
  const svgW = Math.max(36, GRAPH_PAD_X + maxLane * laneStep + GRAPH_RIGHT_PAD);

  const rowsHtml = nodes.map((n) => {
    const ag = getAgent(n.agent);
    const host = hostsById.get(n.host_id);
    const isSel = n.node_id === state.selectedNodeId;
    const onChain = ancestors.has(n.node_id);
    const hostMatch = state.hostFilter === 'all' || state.hostFilter === n.host_id;
    const cls = ['node-row', isSel ? 'selected' : '', !hostMatch ? 'very-dim' : (!onChain ? 'dim' : '')].join(' ');
    const gitRef = n.has_dirty_patch
      ? `<span class="dirty-tag">● dirty</span>`
      : (n.end_commit ? `<span class="mono">@${escapeHtml(n.end_commit.slice(0, 7))}</span>` : '');
    return `
      <button class="${cls}" data-node="${escapeHtml(n.node_id)}" style="padding-left:${svgW + 4}px" type="button">
        <div class="node-top">
          <div class="node-title-wrap">
            <span class="node-label" style="color:${ag.textColor}">${n.is_merge ? '🔀 ' : ''}${escapeHtml(n.short_label)}</span>
            <span class="node-title">${escapeHtml(n.title)}</span>
          </div>
          <span class="branch-pill" title="${escapeHtml(n.branch)}">${escapeHtml(n.branch)}</span>
        </div>
        <div class="node-sub">
          <span class="node-sub-host" title="${escapeHtml(n.host_id)}">
            <span class="dot ${host?.online ? 'dot-online' : 'dot-offline'}"></span>
            ${escapeHtml(n.host_id)}
          </span>
          <span>${ag.icon} ${escapeHtml(ag.label)}</span>
          ${gitRef}
          <span class="mono node-sub-time">${formatShortTime(n.ended_at)}</span>
        </div>
      </button>
    `;
  }).join('');

  container.innerHTML = `
    <div class="graph-wrap">
      <svg class="graph-svg" width="${svgW}" height="${nodes.length * DEFAULT_ROW_H}" style="position:absolute;left:0;top:0;pointer-events:none"></svg>
      <div>${rowsHtml}</div>
    </div>
  `;

  drawGraphSvg(container, nodes, edges, visualLanes, idxById, byId, ancestors, laneStep, svgW);

  if (typeof ResizeObserver !== 'undefined') {
    if (treeResizeObserver) treeResizeObserver.disconnect();
    let lastW = containerW;
    treeResizeObserver = new ResizeObserver(() => {
      const nextW = container.clientWidth || 0;
      if (state.viewMode !== 'graph' || nextW <= 0 || nextW === lastW) return;
      lastW = nextW;
      if (treeResizeRaf) cancelAnimationFrame(treeResizeRaf);
      treeResizeRaf = requestAnimationFrame(() => {
        if (state.viewMode === 'graph' && state.graph?.nodes?.length) {
          renderGraphView(container);
        }
      });
    });
    treeResizeObserver.observe(container);
  }

  container.querySelectorAll('[data-node]').forEach((btn) => {
    btn.addEventListener('click', () => loadNodeDetail(btn.dataset.node, true));
  });
}

function renderHostsView(container) {
  const hosts = (state.graph.hosts || []).filter((h) => state.hostFilter === 'all' || h.host_id === state.hostFilter);
  const nodes = state.graph.nodes || [];
  container.innerHTML = hosts.map((h) => {
    const hNodes = nodes.filter((n) => n.host_id === h.host_id);
    const items = hNodes.length
      ? hNodes.map((n) => {
          const ag = getAgent(n.agent);
          const sel = n.node_id === state.selectedNodeId ? 'selected' : '';
          return `
            <button class="node-row ${sel}" data-node="${escapeHtml(n.node_id)}" type="button" style="padding:7px 8px">
              <div class="node-top">
                <div class="node-title-wrap">
                  <span class="node-label" style="color:${ag.textColor}">${ag.icon} ${escapeHtml(n.short_label)}</span>
                  <span class="node-title">${escapeHtml(n.title)}</span>
                </div>
                <span class="mono muted tiny">${formatShortTime(n.ended_at)}</span>
              </div>
            </button>
          `;
        }).join('')
      : `<div class="muted tiny" style="padding:8px">—</div>`;
    return `
      <div class="host-group">
        <div class="host-group-head">
          <div style="display:flex;align-items:center;gap:6px;font-weight:600">
            <span class="dot ${h.online ? 'dot-online' : 'dot-offline'}"></span>
            <span>${escapeHtml(h.host_id)}</span>
            <span class="muted tiny" style="font-weight:400">${h.online ? '' : formatShortTime(h.last_seen_at)}</span>
          </div>
          <span class="mono muted tiny">${escapeHtml(h.local_path || '')}</span>
        </div>
        <div class="host-group-items">${items}</div>
      </div>
    `;
  }).join('');

  container.querySelectorAll('[data-node]').forEach((btn) => {
    btn.addEventListener('click', () => loadNodeDetail(btn.dataset.node, true));
  });
}

function renderDiffHtml(patch) {
  return patch.split('\n').map((line) => {
    const esc = escapeHtml(line);
    if (line.startsWith('+') && !line.startsWith('+++')) return `<span class="diff-add">${esc}</span>`;
    if (line.startsWith('-') && !line.startsWith('---')) return `<span class="diff-del">${esc}</span>`;
    if (line.startsWith('@@') || line.startsWith('diff --git')) return `<span class="diff-hunk">${esc}</span>`;
    return esc;
  }).join('\n');
}

function openEditModalFromDetail() {
  const d = state.nodeDetail;
  if (!d) return;
  document.getElementById('edit-title').value = d.title || '';
  document.getElementById('edit-status').value = d.status || 'done';
  document.getElementById('edit-branch').value = d.branch || 'main';
  document.getElementById('edit-summary').value = d.handoff_summary || '';
  document.getElementById('edit-todos').value = (d.todos || []).join('\n');
  openModal('edit-modal');
}

function renderInspector() {
  const headEl = document.getElementById('inspector-head');
  const tabsEl = document.getElementById('inspector-tabs');
  const bodyEl = document.getElementById('inspector-body');
  const d = state.nodeDetail;

  if (!d) {
    headEl.innerHTML = `<span class="muted">—</span>`;
    tabsEl.hidden = true;
    bodyEl.innerHTML = `<div class="empty-state">—</div>`;
    return;
  }

  const ag = getAgent(d.agent);
  headEl.innerHTML = `
    <div style="display:flex;align-items:center;gap:6px;flex-wrap:wrap">
      <span class="node-label" style="color:${ag.textColor}">${d.is_merge ? '🔀 ' : ''}${escapeHtml(d.short_label)}</span>
      <span class="status-pill status-${escapeHtml(d.status)}">${escapeHtml(d.status)}</span>
      <span class="branch-pill">${escapeHtml(d.branch)}</span>
      <span class="mono muted tiny" style="margin-left:auto">${formatShortTime(d.ended_at)}</span>
      <button id="btn-edit-open" class="btn btn-sm btn-icon" type="button" title="编辑节点">✎</button>
    </div>
    <div class="insp-title">${escapeHtml(d.title)}</div>
    <div class="insp-meta">
      <span><span class="dot ${d.host_online ? 'dot-online' : 'dot-offline'}"></span> ${escapeHtml(d.host_id)}</span>
      <span>${ag.icon} ${escapeHtml(ag.label)}</span>
      ${d.end_commit ? `<span class="mono">@${escapeHtml(d.end_commit.slice(0, 7))}</span>` : ''}
      <span>${d.turn_count || 0}T</span>
      ${d.redaction_count ? `<span title="脱敏 ${d.redaction_count}">🔒 ${d.redaction_count}</span>` : ''}
    </div>
  `;

  const editBtn = document.getElementById('btn-edit-open');
  if (editBtn) editBtn.addEventListener('click', openEditModalFromDetail);

  tabsEl.hidden = false;
  document.getElementById('patch-dot').hidden = !d.has_dirty_patch;
  document.getElementById('turn-badge').textContent = String((d.transcript || []).length);
  tabsEl.querySelectorAll('.itab').forEach((btn) => {
    btn.classList.toggle('active', btn.dataset.tab === state.inspectorTab);
  });

  if (state.inspectorTab === 'summary') {
    const ancestry = d.ancestry || [];
    const chainHtml = ancestry.length
      ? ancestry.map((a, idx) => `
          ${idx > 0 ? '<span class="muted">→</span>' : ''}
          <button class="crumb-btn ${a.node_id === d.node_id ? 'current' : ''}" data-crumb="${escapeHtml(a.node_id)}" type="button">${escapeHtml(a.short_label)}</button>
        `).join('')
      : `<span class="muted tiny">—</span>`;
    const todosHtml = d.todos?.length
      ? `<ul class="todo-list">${d.todos.map((t) => `<li>${escapeHtml(t)}</li>`).join('')}</ul>`
      : `<span class="muted tiny">—</span>`;
    const filesHtml = d.files?.length
      ? d.files.slice(0, 24).map((f) => `<span class="file-chip">${escapeHtml(f)}</span>`).join('')
      : `<span class="muted tiny">—</span>`;
    bodyEl.innerHTML = `
      <div class="section-card">
        <div class="section-title">链路</div>
        <div class="ancestry-chain">${chainHtml}</div>
      </div>
      <div class="section-card">
        <div class="section-title">摘要</div>
        <div class="summary-text">${escapeHtml(d.handoff_summary || '—')}</div>
      </div>
      <div class="section-card">
        <div class="section-title">待办</div>
        ${todosHtml}
      </div>
      <div class="section-card">
        <div class="section-title">文件 (${(d.files || []).length})</div>
        <div>${filesHtml}</div>
      </div>
    `;
    bodyEl.querySelectorAll('[data-crumb]').forEach((btn) => {
      btn.addEventListener('click', () => loadNodeDetail(btn.dataset.crumb));
    });
  } else if (state.inspectorTab === 'patch') {
    if (d.dirty_patch) {
      bodyEl.innerHTML = `
        <div class="section-card">
          <div class="section-title">Patch</div>
          <div class="diff-box">${renderDiffHtml(d.dirty_patch)}</div>
        </div>
      `;
    } else {
      bodyEl.innerHTML = `<div class="empty-state">无未提交补丁</div>`;
    }
  } else {
    const turns = d.transcript || [];
    if (!turns.length) {
      bodyEl.innerHTML = `<div class="empty-state">无对话</div>`;
    } else {
      bodyEl.innerHTML = turns.map((t) => {
        const isUser = t.role === 'user';
        return `
          <div class="turn-card ${isUser ? 'user' : 'agent'}">
            <div class="turn-head">
              <strong>${isUser ? 'User' : escapeHtml(t.model || ag.label)}</strong>
              <span class="mono">${formatShortTime(t.timestamp)}</span>
            </div>
            <div class="turn-text">${escapeHtml(t.text)}</div>
          </div>
        `;
      }).join('');
    }
  }
}

async function selectProject(projectId, preferredNodeRef = null) {
  const seq = ++reqSeq.project;
  state.selectedProjectId = projectId;
  state.hostFilter = 'all';
  renderProjects();
  document.getElementById('tree-scroll').innerHTML = `<div class="empty-state">···</div>`;

  try {
    const graph = await callServer('get_project_tree', { project_id: projectId });
    if (seq !== reqSeq.project) return;
    state.graph = graph;
    const nodes = graph?.nodes || [];
    let targetId = null;
    if (preferredNodeRef) {
      const match = nodes.find((n) => n.node_id === preferredNodeRef || n.short_label === preferredNodeRef);
      if (match) targetId = match.node_id;
    }
    if (!targetId && state.selectedNodeId && nodes.some((n) => n.node_id === state.selectedNodeId)) {
      targetId = state.selectedNodeId;
    }
    if (!targetId && nodes.length) {
      targetId = nodes[nodes.length - 1].node_id;
    }
    state.selectedNodeId = targetId;
    renderRepoBar();
    renderTree();
    if (targetId) {
      await loadNodeDetail(targetId, false);
    } else {
      state.nodeDetail = null;
      renderInspector();
    }
  } catch (err) {
    if (seq !== reqSeq.project) return;
    document.getElementById('tree-scroll').innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
  }
}

async function loadNodeDetail(nodeId, switchMobile = false) {
  const seq = ++reqSeq.node;
  state.selectedNodeId = nodeId;
  renderTree();
  if (switchMobile) setMobilePane('detail');
  document.getElementById('inspector-body').innerHTML = `<div class="empty-state">···</div>`;
  try {
    const detail = await callServer('inspect_node', { node_id: nodeId, max_turns: 40 });
    if (seq !== reqSeq.node) return;
    state.nodeDetail = detail;
    renderInspector();
    animateElement(document.getElementById('inspector-body'));
  } catch (err) {
    if (seq !== reqSeq.node) return;
    document.getElementById('inspector-body').innerHTML = `<div class="empty-state">${escapeHtml(err.message)}</div>`;
  }
}

async function bootstrap(opts = {}) {
  if (state.bootstrapping) return;
  state.bootstrapping = true;
  clearRetryTimer();

  const pill = document.getElementById('health-pill');
  const offlineBanner = document.getElementById('offline-banner');
  if (!opts.silent) {
    pill.textContent = '···';
    pill.className = 'health-pill';
  }

  try {
    const data = await callServer('app_bootstrap', {});
    state.bootstrapped = true;
    state.offline = false;
    offlineBanner.hidden = true;
    document.getElementById('offline-detail').textContent = '';

    const projects = Array.isArray(data?.projects) ? data.projects : [];
    state.projects = projects;
    const stats = data?.health?.stats;
    pill.textContent = stats ? `${stats.nodes}` : `${projects.length}`;
    pill.title = stats ? `${stats.projects} 项目 · ${stats.nodes} 节点` : `${projects.length} 项目`;
    pill.className = 'health-pill ok';

    if (state.initialFocus.view === 'hosts' || state.initialFocus.view === 'graph') {
      state.viewMode = state.initialFocus.view;
    }

    let nextPid = state.selectedProjectId;
    if (state.initialFocus.projectId) {
      const matched = projects.find(
        (p) => p.project_id === state.initialFocus.projectId || p.name === state.initialFocus.projectId
      );
      if (matched) nextPid = matched.project_id;
    }
    if (!nextPid || !projects.some((p) => p.project_id === nextPid)) {
      nextPid = projects[0]?.project_id || null;
    }

    const prefNode = state.initialFocus.nodeId;
    state.initialFocus = { projectId: null, nodeId: null, view: null };

    renderProjects();
    if (nextPid) {
      await selectProject(nextPid, prefNode);
    } else {
      state.graph = null;
      state.nodeDetail = null;
      renderTree();
      renderInspector();
    }
  } catch (err) {
    state.offline = true;
    pill.textContent = '离线';
    pill.className = 'health-pill err';
    offlineBanner.hidden = false;
    document.getElementById('offline-detail').textContent = `${err.message || ''}`;
    scheduleOfflineRetry();
  } finally {
    state.bootstrapping = false;
  }
}

function openModal(id) {
  document.getElementById(id).hidden = false;
}
function closeModal(id) {
  document.getElementById(id).hidden = true;
}

function wireEvents() {
  installClickRipples();

  document.getElementById('btn-refresh').addEventListener('click', (e) => {
    animateElement(e.currentTarget, 'spinning');
    bootstrap();
  });
  document.getElementById('btn-retry').addEventListener('click', () => bootstrap());

  document.getElementById('compact-project-select').addEventListener('change', (e) => {
    if (e.target.value) selectProject(e.target.value);
  });

  document.getElementById('tab-compact-tree').addEventListener('click', () => setMobilePane('tree'));
  document.getElementById('tab-compact-detail').addEventListener('click', () => setMobilePane('detail'));

  document.getElementById('btn-view-graph').addEventListener('click', () => {
    state.viewMode = 'graph';
    renderRepoBar();
    renderTree();
  });
  document.getElementById('btn-view-hosts').addEventListener('click', () => {
    state.viewMode = 'hosts';
    renderRepoBar();
    renderTree();
  });

  document.querySelectorAll('#inspector-tabs .itab').forEach((btn) => {
    btn.addEventListener('click', () => {
      state.inspectorTab = btn.dataset.tab;
      renderInspector();
      animateElement(document.getElementById('inspector-body'));
    });
  });

  document.querySelectorAll('[data-close]').forEach((btn) => {
    btn.addEventListener('click', () => closeModal(btn.dataset.close));
  });

  // Search
  let searchTimer = null;
  const searchInput = document.getElementById('search-input');
  const searchDrop = document.getElementById('search-results');

  searchInput.addEventListener('input', () => {
    clearTimeout(searchTimer);
    const q = searchInput.value.trim();
    if (!q) {
      searchDrop.hidden = true;
      return;
    }
    searchTimer = setTimeout(async () => {
      const seq = ++reqSeq.search;
      try {
        const hits = await callServer('search_sessions', { query: q, limit: 12 });
        if (seq !== reqSeq.search) return;
        const arr = Array.isArray(hits) ? hits : [];
        if (!arr.length) {
          searchDrop.innerHTML = `<div class="muted tiny" style="padding:10px;text-align:center">无结果</div>`;
        } else {
          searchDrop.innerHTML = arr.map((h) => `
            <button class="search-hit" data-pid="${escapeHtml(h.project_id)}" data-nid="${escapeHtml(h.node_id)}" type="button">
              <div class="search-hit-head">
                <span class="mono" style="color:var(--accent)">[${escapeHtml(h.short_label)}]</span>
                <span>${escapeHtml(h.project_name)}</span>
                <span class="muted tiny" style="font-weight:400;margin-left:auto">${escapeHtml(h.host_id)} · ${escapeHtml(h.agent)}</span>
              </div>
              <div class="search-hit-snip">${escapeHtml(h.title)}${h.snippet ? ' — ' + escapeHtml(h.snippet) : ''}</div>
            </button>
          `).join('');
          searchDrop.querySelectorAll('.search-hit').forEach((btn) => {
            btn.addEventListener('click', () => {
              searchDrop.hidden = true;
              selectProject(btn.dataset.pid, btn.dataset.nid);
              setMobilePane('detail');
            });
          });
        }
        searchDrop.hidden = false;
      } catch (err) {
        if (seq !== reqSeq.search) return;
        searchDrop.innerHTML = `<div class="muted tiny" style="padding:10px">${escapeHtml(err.message)}</div>`;
        searchDrop.hidden = false;
      }
    }, 200);
  });

  document.addEventListener('click', (e) => {
    if (!e.target.closest('.search-wrap')) searchDrop.hidden = true;
  });

  document.getElementById('edit-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!state.nodeDetail) return;
    const saveBtn = document.getElementById('btn-edit-save');
    saveBtn.disabled = true;
    try {
      const todos = document.getElementById('edit-todos').value
        .split('\n')
        .map((x) => x.trim())
        .filter(Boolean);
      const updated = await callServer('edit_node', {
        node_id: state.nodeDetail.node_id,
        title: document.getElementById('edit-title').value.trim(),
        status: document.getElementById('edit-status').value,
        branch: document.getElementById('edit-branch').value.trim() || 'main',
        handoff_summary: document.getElementById('edit-summary').value,
        todos,
      });
      state.nodeDetail = updated;
      closeModal('edit-modal');
      showToast(`已保存 [${updated.short_label}]`);
      await selectProject(state.selectedProjectId, updated.node_id);
    } catch (err) {
      showToast(`${err.message}`);
    } finally {
      saveBtn.disabled = false;
    }
  });

  // Create Merge Node
  document.getElementById('btn-merge-open').addEventListener('click', () => {
    if (!state.selectedProjectId) {
      showToast('请先选择项目');
      return;
    }
    const prefill = state.nodeDetail?.short_label || '';
    document.getElementById('merge-parents').value = prefill;
    document.getElementById('merge-title').value = '';
    document.getElementById('merge-branch').value = 'main';
    document.getElementById('merge-summary').value = '';
    openModal('merge-modal');
  });

  document.getElementById('merge-form').addEventListener('submit', async (e) => {
    e.preventDefault();
    if (!state.selectedProjectId) return;
    const submitBtn = document.getElementById('btn-merge-submit');
    submitBtn.disabled = true;
    try {
      const parents = document.getElementById('merge-parents').value
        .split(',')
        .map((x) => x.trim())
        .filter(Boolean);
      const created = await callServer('create_merge_node', {
        project_id: state.selectedProjectId,
        parent_ids: parents,
        title: document.getElementById('merge-title').value.trim(),
        branch: document.getElementById('merge-branch').value.trim() || 'main',
        handoff_summary: document.getElementById('merge-summary').value.trim(),
      });
      closeModal('merge-modal');
      showToast(`已创建 [${created.short_label}]`);
      await selectProject(state.selectedProjectId, created.node_id);
    } catch (err) {
      showToast(`${err.message}`);
    } finally {
      submitBtn.disabled = false;
    }
  });
}

// Register SDK handlers BEFORE connect() so no initial notification is missed
app.ontoolinput = ({ arguments: args }) => {
  if (args && typeof args === 'object') {
    state.initialFocus = {
      projectId: args.project_id || null,
      nodeId: args.node_id || null,
      view: args.view || null,
    };
  }
};

app.ontoolresult = (result) => {
  const sc = result?.structuredContent;
  if (sc && typeof sc === 'object') {
    state.initialFocus = {
      projectId: sc.initial_project_id || state.initialFocus.projectId,
      nodeId: sc.initial_node_id || state.initialFocus.nodeId,
      view: sc.initial_view || state.initialFocus.view,
    };
  }
  if (state.hostConnected) {
    bootstrap();
  }
};

app.onhostcontextchanged = (ctx) => {
  applyHostContext(ctx);
};

window.addEventListener('focus', () => {
  if (state.hostConnected && state.offline && !state.bootstrapping) {
    bootstrap({ silent: true });
  }
});

document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible' && state.hostConnected && state.offline && !state.bootstrapping) {
    bootstrap({ silent: true });
  }
});

async function init() {
  wireEvents();
  try {
    await app.connect();
    state.hostConnected = true;
    applyHostContext(app.getHostContext());
  } catch (err) {
    document.getElementById('health-pill').textContent = '离线';
    document.getElementById('health-pill').className = 'health-pill err';
    document.getElementById('offline-banner').hidden = false;
    document.getElementById('offline-detail').textContent = String(err?.message || err);
    return;
  }
  await bootstrap();
}

init();

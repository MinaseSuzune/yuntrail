(function () {
  'use strict';

  const IS_LIVE = window.location.protocol !== 'file:';
  const runView = window.RunView.create({ durationMs: 280 });

  const WIZARD_STEPS = [
    { chamber: 'atelier', title: '检查运行环境', desc: '确认核心组件已就绪，缺少时点「安装核心依赖」即可，不影响系统环境。' },
    { chamber: 'account', title: '填写账号资料', desc: '点「从抓包文本填入」粘贴最省事，核对 5 项资料后点保存。' },
    { chamber: 'gallery', title: '选择任务与路线', desc: '先选好要跑的任务，再从历史记录导入一条，或选择本地路线文件。' },
    { chamber: 'stage',   title: '刷新并预览路线', desc: '填好里程范围、选好拟真档位（默认低风险），点「刷新路线」查看轨迹与打卡点。' },
    { chamber: 'stage',   title: '做一次离线检查', desc: '正式运行前建议先点「离线检查」，纯本机模拟不上传数据，可在终端查看结果。' }
  ];

  const TILE_PROVIDERS = [
    { name: '高德中文', crs: 'gcj02', url: 'https://webrd01.is.autonavi.com/appmaptile?lang=zh_cn&size=1&scale=1&style=8&x={x}&y={y}&z={z}', attr: '© AutoNavi', maxNativeZoom: 18 },
    { name: '高德卫星', crs: 'gcj02', url: 'https://webst01.is.autonavi.com/appmaptile?style=6&x={x}&y={y}&z={z}', attr: '© AutoNavi Satellite', maxNativeZoom: 18 },
    { name: 'Esri 卫星', crs: 'wgs84', url: 'https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}', attr: '© Esri (WGS-84 自动纠偏)', maxNativeZoom: 17 },
    { name: '纯背景', crs: 'wgs84', url: null }
  ];

  const state = {
    theme: document.documentElement.dataset.theme || 'paper',
    chamber: 'stage',
    viewMode: 'art',
    tileIdx: 0,
    tasks: [],
    routes: [],
    historyRecords: [],
    historyChecked: false,
    historyLoading: false,
    historyError: '',
    checkpoints: [],
    checkpointsRead: false,
    planLatLngs: [],
    originalLatLngs: [],
    planMeta: null,
    accountFormDirty: false,
    accountDirtyFields: {},
    demo: false,
    terminalEnabled: false,
    selectedTaskId: '',
    selectionStatus: 'unknown',
    selectedRouteId: '',
    deletedCache: null,
    strategy: 'original',
    routeProfile: 'conservative',
    routeProfiles: {
      conservative: {
        id: 'conservative',
        label: '稳健低风险',
        short_desc: '默认推荐 · 紧贴真实跑道走廊，温和变化起终点与节奏',
        ui_defaults: { jitter_m: 0.8, pace_pct: 3.0, cadence_spm: 4 }
      },
      balanced: {
        id: 'balanced',
        label: '自然拟真',
        short_desc: '明显错开起终点与每圈走线，真实快慢起伏，风险可控',
        ui_defaults: { jitter_m: 1.8, pace_pct: 5.0, cadence_spm: 7 }
      },
      expressive: {
        id: 'expressive',
        label: '高随机探索',
        short_desc: '最大化每次路线与节奏差异，内置弯道收紧与走廊护栏防穿墙',
        ui_defaults: { jitter_m: 3.0, pace_pct: 7.5, cadence_spm: 10 }
      }
    },
    distMin: 1.6,
    distMax: 5.0,
    jitter: 0.8,
    paceJitter: 3.0,
    cadenceJitter: 4,
    randomize: true,
    running: false,
    selectedPhotoFile: null,
    paused: false,
    soundEnabled: false,
    seed: 1,
    wizardStep: 0,
    wizardDismissed: false,
    wizardStarted: false,
    envOk: null,
    runtime: { running: false, kind: 'idle', status: '就绪' },
    connectionOffline: false,
    readiness: null,
    guide: window.__EMBEDDED_GUIDE__ || null,
    school: { school_name: '', school_id: '', school_host: '', yun_host: '', app_edition: '' },
    account: { token: '', device_id: '', device_name: '', sys_edition: '', sys_version: '' },
    face: { use_face: false, face_mirror: false, face_photo: '', face_detection: '' },
    deps: []
  };

  let pendingRenameRouteId = null;
  let pendingMismatchAction = null;

  // ============================================================
  // Coordinate Helper: Auto-handles YunTrail [lng, lat] -> Leaflet [lat, lng]!
  // ============================================================
  function toLatLng(p) {
    if (Array.isArray(p) && p.length >= 2) {
      const lng = Number(p[0]), lat = Number(p[1]);
      if (!Number.isFinite(lat) || !Number.isFinite(lng) || Math.abs(lat) > 90 || Math.abs(lng) > 180) return null;
      return [lat, lng];
    }
    if (p && typeof p === 'object') {
      const lat = Number(p.lat ?? p.latitude);
      const lng = Number(p.lng ?? p.lon ?? p.longitude);
      if (Number.isFinite(lat) && Number.isFinite(lng)) return [lat, lng];
    }
    if (typeof p === 'string' && p.includes(',')) {
      const parts = p.split(',').map(Number);
      return toLatLng(parts);
    }
    return null;
  }


  // Precise GCJ-02 -> WGS-84 inverse transform (fixes ~400m China offset on Esri/WGS-84 tiles!)
  function _transformLat(x, y) {
    let ret = -100.0 + 2.0 * x + 3.0 * y + 0.2 * y * y + 0.1 * x * y + 0.2 * Math.sqrt(Math.abs(x));
    ret += (20.0 * Math.sin(6.0 * x * Math.PI) + 20.0 * Math.sin(2.0 * x * Math.PI)) * 2.0 / 3.0;
    ret += (20.0 * Math.sin(y * Math.PI) + 40.0 * Math.sin(y / 3.0 * Math.PI)) * 2.0 / 3.0;
    ret += (160.0 * Math.sin(y / 12.0 * Math.PI) + 320.0 * Math.sin(y * Math.PI / 30.0)) * 2.0 / 3.0;
    return ret;
  }
  function _transformLng(x, y) {
    let ret = 300.0 + x + 2.0 * y + 0.1 * x * x + 0.1 * x * y + 0.1 * Math.sqrt(Math.abs(x));
    ret += (20.0 * Math.sin(6.0 * x * Math.PI) + 20.0 * Math.sin(2.0 * x * Math.PI)) * 2.0 / 3.0;
    ret += (20.0 * Math.sin(x * Math.PI) + 40.0 * Math.sin(x / 3.0 * Math.PI)) * 2.0 / 3.0;
    ret += (150.0 * Math.sin(x / 12.0 * Math.PI) + 300.0 * Math.sin(x / 30.0 * Math.PI)) * 2.0 / 3.0;
    return ret;
  }
  function gcj02ToWgs84(lat, lng) {
    if (lng < 72.004 || lng > 137.8347 || lat < 0.8293 || lat > 55.8271) return [lat, lng];
    const a = 6378245.0, ee = 0.00669342162296594323;
    let dLat = _transformLat(lng - 105.0, lat - 35.0);
    let dLng = _transformLng(lng - 105.0, lat - 35.0);
    const radLat = lat / 180.0 * Math.PI;
    let magic = Math.sin(radLat);
    magic = 1 - ee * magic * magic;
    const sqrtMagic = Math.sqrt(magic);
    dLat = (dLat * 180.0) / ((a * (1 - ee)) / (magic * sqrtMagic) * Math.PI);
    dLng = (dLng * 180.0) / (a / sqrtMagic * Math.cos(radLat) * Math.PI);
    return [lat - dLat, lng - dLng];
  }
  function mapCoord(lat, lng) {
    const p = TILE_PROVIDERS[state.tileIdx % TILE_PROVIDERS.length];
    return p.crs === 'wgs84' ? gcj02ToWgs84(lat, lng) : [lat, lng];
  }

  function haversineM(a, b) {
    const R = 6371000;
    const toRad = d => d * Math.PI / 180;
    const dLat = toRad(b[0] - a[0]);
    const dLng = toRad(b[1] - a[1]);
    const s = Math.sin(dLat / 2) ** 2 + Math.cos(toRad(a[0])) * Math.cos(toRad(b[0])) * Math.sin(dLng / 2) ** 2;
    return 2 * R * Math.asin(Math.min(1, Math.sqrt(s)));
  }

  // ============================================================
  // Audio, Toast, Terminal, Gentle Mismatch Modal
  // ============================================================
  let audioCtx = null;
  const PENTATONIC = [261.63, 293.66, 329.63, 392.00, 440.00, 523.25];
  function chime(idx) {
    if (!state.soundEnabled) return;
    try {
      if (!audioCtx) {
        const Ctx = window.AudioContext || window.webkitAudioContext;
        if (!Ctx) return;
        audioCtx = new Ctx();
      }
      if (audioCtx.state === 'suspended') audioCtx.resume();
      const now = audioCtx.currentTime;
      const osc = audioCtx.createOscillator();
      const gain = audioCtx.createGain();
      osc.type = 'sine';
      osc.frequency.setValueAtTime(PENTATONIC[idx % PENTATONIC.length], now);
      gain.gain.setValueAtTime(0.0001, now);
      gain.gain.exponentialRampToValueAtTime(0.045, now + 0.02);
      gain.gain.exponentialRampToValueAtTime(0.0001, now + 0.75);
      osc.connect(gain);
      gain.connect(audioCtx.destination);
      osc.start(now);
      osc.stop(now + 0.8);
    } catch (_) {}
  }



  function fmtPaceFromSec(sec) {
    if (!Number.isFinite(sec) || sec <= 0) return '--';
    const r = Math.round(sec);
    return `${Math.floor(r / 60)}'${String(r % 60).padStart(2, '0')}" /km`;
  }
  function fmtDurFromSec(sec) {
    if (!Number.isFinite(sec) || sec <= 0) return '--';
    const r = Math.round(sec);
    return `${Math.floor(r / 60)}分${String(r % 60).padStart(2, '0')}秒`;
  }

  // Smooth ease-out-expo numeric tweening for dashboard figures!
  const _animVals = new WeakMap();
  const _animFrames = new WeakMap();
  function resetNumber(el, value) {
    cancelAnimationFrame(_animFrames.get(el));
    _animFrames.delete(el);
    _animVals.delete(el);
    el.textContent = value;
  }

  let hashTimer;
  function animateNumber(el, targetVal, formatter, duration = 460) {
    if (!el) return;
    cancelAnimationFrame(_animFrames.get(el));
    if (!Number.isFinite(targetVal)) { el.textContent = formatter(targetVal); return; }
    const prev = _animVals.has(el) ? _animVals.get(el) : targetVal;
    if (Math.abs(prev - targetVal) < 1e-4) {
      el.textContent = formatter(targetVal);
      _animVals.set(el, targetVal);
      return;
    }
    const start = performance.now();
    function tick(now) {
      const p = Math.min(1, (now - start) / duration);
      const eased = p === 1 ? 1 : 1 - Math.pow(2, -10 * p);
      const cur = prev + (targetVal - prev) * eased;
      _animVals.set(el, cur);
      el.textContent = formatter(cur);
      if (p < 1) {
        _animFrames.set(el, requestAnimationFrame(tick));
      } else {
        _animFrames.delete(el);
        _animVals.set(el, targetVal);
        el.textContent = formatter(targetVal);
      }
    }
    _animFrames.set(el, requestAnimationFrame(tick));
  }

  let toastTimer = null;
  function showToast(msg) {
    const el = document.getElementById('atelier-toast');
    el.textContent = msg;
    el.classList.add('show');
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => el.classList.remove('show'), 3200);
  }

  const terminalBody = document.getElementById('term-body');
  let followTerminal = true;

  function pinTerminalOutput() {
    if (followTerminal) terminalBody.scrollTop = terminalBody.scrollHeight;
  }

  terminalBody.addEventListener('scroll', () => {
    if (terminalBody.clientHeight) {
      followTerminal = terminalBody.scrollHeight - terminalBody.scrollTop - terminalBody.clientHeight < 24;
    }
  });
  new ResizeObserver(pinTerminalOutput).observe(terminalBody);

  function appendTerminal(line) {
    const previousTop = terminalBody.scrollTop;
    terminalBody.textContent = (terminalBody.textContent + line).slice(-200000);
    if (followTerminal) pinTerminalOutput();
    else terminalBody.scrollTop = previousTop;
  }

  function askMismatchConfirm(message, onProceed) {
    document.getElementById('mismatch-message').textContent = message;
    pendingMismatchAction = onProceed;
    document.getElementById('mismatch-backdrop').classList.add('open');
  }

  function currentTask() {
    return state.tasks.find(t => String(t.id) === String(state.selectedTaskId)) || null;
  }

  function accountReady() {
    return state.demo || (IS_LIVE ? Boolean(state.readiness?.account) : Object.values(state.account).every(Boolean));
  }

  function taskDistanceLabel(task) {
    const { min_km: min, max_km: max } = task;
    if (Number.isFinite(min) && Number.isFinite(max)) {
      return min <= max ? `${min} – ${max} km` : '待确认';
    }
    if (Number.isFinite(min)) return `≥ ${min} km`;
    if (Number.isFinite(max)) return `≤ ${max} km`;
    return '待确认';
  }

  function taskFaceLabel(task) {
    if (task.face_required === true) return '需人脸校验';
    if (task.face_required === false) return '免人脸';
    return '未确认';
  }

  function routesForTask() {
    if (!state.routes.length) return [];
    const tid = String(state.selectedTaskId || '');
    if (!tid) return state.routes;
    return state.routes.filter(r => !r.task_id || String(r.task_id) === tid);
  }

  function currentRoute() {
    const list = routesForTask();
    return list.find(r => r.route_id === (state.selectedRouteId || state.planMeta?.source_route_id)) || list[0] || null;
  }

  function activeLatLngs() {
    if (state.planLatLngs && state.planLatLngs.length >= 2) return state.planLatLngs;
    const r = currentRoute();
    if (r && r.latlngs && r.latlngs.length >= 2) return r.latlngs;
    return [];
  }

  function progressMatchesPlan(snapshot = progressSnapshot) {
    return Boolean(snapshot?.visible && (!snapshot.confirmed?.plan_id || snapshot.confirmed.plan_id === state.planMeta?.id));
  }

  // Aspect-ratio-preserving geographic projection so Art Canvas matches Real Map 1:1!
  function buildGeoProjector(routeLLs, cpList) {
    const allPts = [];
    for (const p of routeLLs) allPts.push(p);
    for (const cp of cpList) {
      if (Number.isFinite(cp.lat) && Number.isFinite(cp.lng)) allPts.push([cp.lat, cp.lng]);
    }
    if (!allPts.length) return null;

    let minLat = Infinity, maxLat = -Infinity, minLng = Infinity, maxLng = -Infinity;
    for (const [lat, lng] of allPts) {
      if (lat < minLat) minLat = lat;
      if (lat > maxLat) maxLat = lat;
      if (lng < minLng) minLng = lng;
      if (lng > maxLng) maxLng = lng;
    }
    const midLat = (minLat + maxLat) / 2;
    const midLng = (minLng + maxLng) / 2;
    const cosLat = Math.cos(midLat * Math.PI / 180) || 1;
    const spanX = Math.max(1e-5, (maxLng - minLng) * cosLat);
    const spanY = Math.max(1e-5, maxLat - minLat);

    function project(lat, lng, boxW, boxH, zoom = 1, panX = 0, panY = 0, padRatioW = 0.44, padRatioH = 0.56) {
      const availW = boxW * padRatioW;
      const availH = boxH * padRatioH;
      const scale = Math.min(availW / spanX, availH / spanY) * zoom;
      const x = boxW * 0.508 + panX + ((lng - midLng) * cosLat) * scale;
      const y = boxH * 0.49 + panY - (lat - midLat) * scale;
      return [x, y];
    }
    project.metersToPx = function (meters, boxW, boxH, zoom = 1, padRatioW = 0.44, padRatioH = 0.56) {
      const availW = boxW * padRatioW;
      const availH = boxH * padRatioH;
      const scale = Math.min(availW / spanX, availH / spanY) * zoom;
      return (meters / 111320) * scale;
    };
    return project;
  }

  // ============================================================
  // Real Leaflet Map — Auto-centers on current task / route!
  // ============================================================
  let leafMap = null;
  let leafTileLayer = null;
  let leafLayerGroup = null;
  let leafRunner = null;
  let leafRunnerPoints = [];
  let leafRouteSignature = null;

  function setTileStatus(message) {
    const status = document.getElementById('map-tile-status');
    status.textContent = message;
    status.hidden = !message;
  }

  function applyTileProvider() {
    if (!leafMap) return;
    if (leafTileLayer) leafMap.removeLayer(leafTileLayer);
    leafTileLayer = null;
    setTileStatus('');
    const p = TILE_PROVIDERS[state.tileIdx % TILE_PROVIDERS.length];
    if (p.url) {
      const layer = L.tileLayer(p.url, { maxZoom: 19, maxNativeZoom: p.maxNativeZoom, attribution: p.attr }).addTo(leafMap);
      leafTileLayer = layer;
      layer.on('tileerror', () => {
        if (leafTileLayer === layer) setTileStatus('底图未加载，轨迹仍可查看。可切换到纯背景。');
      });
    }
    const btn = document.getElementById('btn-tile-switch');
    if (btn) btn.textContent = '底图：' + p.name;
  }

  function ensureLeafletMap() {
    if (leafMap || typeof window.L === 'undefined') return;
    const container = document.getElementById('real-map-layer');
    leafMap = L.map(container, { zoomControl: false, attributionControl: true }).setView([31.8206, 117.2272], 12);
    applyTileProvider();
    leafLayerGroup = L.layerGroup().addTo(leafMap);
  }

  function syncLeafletRoute(force = false) {
    if (!leafMap || !leafLayerGroup) return;
    const signature = JSON.stringify([activeLatLngs(), state.checkpoints, state.theme]);
    if (!force && signature === leafRouteSignature) return;
    leafRouteSignature = signature;
    leafLayerGroup.clearLayers();
    leafRunner = null;
    const lls = activeLatLngs();
    const accent = getComputedStyle(document.documentElement).getPropertyValue('--accent').trim() || '#B83A2A';
    const jade = getComputedStyle(document.documentElement).getPropertyValue('--jade').trim() || '#3F6E65';

    const bounds = L.latLngBounds([]);
    const mappedLLs = lls.map(pt => mapCoord(pt[0], pt[1]));
    leafRunnerPoints = mappedLLs;
    if (mappedLLs.length >= 2) {
      L.polyline(mappedLLs, { color: accent, weight: 4, opacity: 0.92, lineJoin: 'round' }).addTo(leafLayerGroup);
      L.circleMarker(mappedLLs[0], { radius: 5, color: jade, fillColor: jade, fillOpacity: 1 }).bindTooltip('起点').addTo(leafLayerGroup);
      L.circleMarker(mappedLLs[mappedLLs.length - 1], { radius: 5, color: accent, fillColor: accent, fillOpacity: 1 }).bindTooltip('终点').addTo(leafLayerGroup);
      for (const point of mappedLLs) bounds.extend(point);
    }

    state.checkpoints.forEach((cp, idx) => {
      const ll = (Number.isFinite(cp.lat) && Number.isFinite(cp.lng)) ? mapCoord(cp.lat, cp.lng) : null;
      if (!ll) return;
      bounds.extend(ll);
      const circleOptions = {
        color: cp.ok ? jade : accent,
        fillColor: cp.ok ? jade : accent,
        fillOpacity: 0.18,
        weight: 1.5
      };
      const marker = cp.radius ? L.circle(ll, { ...circleOptions, radius: cp.radius })
        : L.circleMarker(ll, { ...circleOptions, radius: 4 });
      marker.bindTooltip(`打卡点 ${idx + 1}${cp.distance_m != null ? ' (' + cp.distance_m + 'm)' : ''}`).addTo(leafLayerGroup);
    });

    if (bounds.isValid()) {
      const size = leafMap.getSize();
      const padding = Math.min(110, Math.min(size.x, size.y) / 5);
      leafMap.fitBounds(bounds, { padding: [padding, padding], maxZoom: 17 });
    }
  }

  function setViewMode(mode) {
    state.viewMode = mode;
    const mapMode = mode === 'map';
    document.body.classList.toggle('map-mode-active', mapMode);
    document.querySelectorAll('[data-view-mode]').forEach(button => {
      button.setAttribute('aria-pressed', String(button.dataset.viewMode === mode));
    });
    document.getElementById('btn-tile-switch').hidden = !mapMode;
    document.getElementById('btn-map-recenter').hidden = !mapMode;
    document.getElementById('btn-reshuffle').hidden = mapMode;
    if (mapMode) {
      ensureLeafletMap();
      setTimeout(() => {
        if (leafMap) {
          leafMap.invalidateSize();
          syncLeafletRoute();
        }
      }, 60);
    }
    scheduleFrame();
  }

  // ============================================================
  // Generative Cartographic Art Canvas (1:1 geo-aligned with Real Map!)
  // ============================================================
  const canvas = document.getElementById('art-canvas');
  const ctx = canvas.getContext('2d');
  let W = 0, H = 0, DPR = 1;
  let mouse = { x: 0.5, y: 0.5 };
  let artZoom = 1.0, artZoomTarget = 1.0;
  let artPanX = 0, artPanY = 0, artPanTargetX = 0, artPanTargetY = 0;
  let artDragging = false, dragStartX = 0, dragStartY = 0, panStartX = 0, panStartY = 0;
  let ripples = [];
  let cometT = 0;
  let animTime = 0;
  const particles = Array.from({ length: 34 }, (_, i) => ({
    x: (i * 73 % 100) / 100,
    y: (i * 41 % 100) / 100,
    r: 0.8 + (i % 3) * 0.65,
    vx: ((i % 5) - 2) * 0.00007,
    vy: -0.00005 - (i % 4) * 0.00003,
    alpha: 0.14 + (i % 5) * 0.08
  }));

  function resizeCanvas() {
    DPR = Math.min(window.devicePixelRatio || 1, 2);
    W = window.innerWidth;
    H = window.innerHeight;
    canvas.width = Math.floor(W * DPR);
    canvas.height = Math.floor(H * DPR);
    ctx.setTransform(DPR, 0, 0, DPR, 0, 0);
  }
  window.addEventListener('resize', resizeCanvas);
  resizeCanvas();

  let themeForColors;
  const paletteColors = new Map();
  function cssVar(name) {
    if (themeForColors !== state.theme) {
      themeForColors = state.theme;
      paletteColors.clear();
    }
    if (!paletteColors.has(name)) {
      paletteColors.set(name, getComputedStyle(document.documentElement).getPropertyValue(name).trim());
    }
    return paletteColors.get(name);
  }

  // Smooth sub-pixel interpolation along polyline by normalized t in [0, 1)
  function sampleAt(pts, tNorm) {
    const n = pts.length;
    if (n === 0) return null;
    if (n === 1) return pts[0];
    const t = state.running || progressMatchesPlan() ? Math.max(0, Math.min(1, tNorm)) : ((tNorm % 1) + 1) % 1;
    const f = t * (n - 1);
    const i = Math.floor(f);
    const frac = f - i;
    const p0 = pts[i];
    const p1 = pts[Math.min(n - 1, i + 1)];
    return [p0[0] + (p1[0] - p0[0]) * frac, p0[1] + (p1[1] - p0[1]) * frac];
  }

  function drawSmoothCurve(pts) {
    if (pts.length < 2) return;
    ctx.beginPath();
    ctx.moveTo(pts[0][0], pts[0][1]);
    for (let i = 1; i < pts.length - 1; i++) {
      const mx = (pts[i][0] + pts[i + 1][0]) * 0.5;
      const my = (pts[i][1] + pts[i + 1][1]) * 0.5;
      ctx.quadraticCurveTo(pts[i][0], pts[i][1], mx, my);
    }
    const last = pts[pts.length - 1];
    ctx.lineTo(last[0], last[1]);
  }

  const motionPreference = window.matchMedia?.('(prefers-reduced-motion: reduce)');
  let reducedMotion = Boolean(motionPreference?.matches);
  motionPreference?.addEventListener?.('change', event => {
    reducedMotion = event.matches;
    scheduleFrame();
  });
  let lastFrameTs = performance.now();
  let frameRequest = null;
  let progressSnapshot = runView.sample(lastFrameTs);
  let lastAnnouncedMilestone = '';

  function scheduleFrame() {
    if (frameRequest === null && !document.hidden) frameRequest = requestAnimationFrame(frame);
  }

  function syncRunProgress(data, now = performance.now()) {
    progressSnapshot = runView.sync(data, now);
    const confirmed = progressSnapshot.confirmed;
    const runId = progressSnapshot.job_start_cursor ?? '';
    const milestone = progressSnapshot.visible && confirmed
      ? `${runId}:${confirmed.uploaded_points}/${confirmed.point_count}` : '';
    if (milestone && milestone !== lastAnnouncedMilestone) {
      lastAnnouncedMilestone = milestone;
      document.getElementById('mph-announcement').textContent =
        `已确认上传 ${confirmed.uploaded_points} / ${confirmed.point_count} 个点，${confirmed.percent.toFixed(1)}%。`;
    }
    scheduleFrame();
  }

  function runProgressLabel(snapshot) {
    const outcomes = {
      accepted: '已受理', rejected: '未受理', unknown: '结果待确认', stopped: '已停止',
      offline_ok: '离线检查完成', offline_route_rejected: '离线路线校验未通过',
      offline_route_unchecked: '离线路线未核验'
    };
    const phases = {
      preflight: '正在核对路线', starting: '正在启动', uploading: '正在上传确认点',
      checking_finish: '正在核对结果', trajectory_uploaded: '轨迹已提交',
      finishing: '正在收尾', stopping: '正在停止', finished: '运行结束'
    };
    return outcomes[snapshot.outcome] || phases[snapshot.phase] || snapshot.status || '';
  }

  function renderRunProgress(now = performance.now()) {
    const wrap = document.getElementById('slim-progress-wrap');
    if (!wrap) return;
    progressSnapshot = runView.sample(now);
    const confirmed = progressSnapshot.confirmed;
    const visible = progressMatchesPlan(progressSnapshot);
    wrap.classList.toggle('visible', visible);
    document.getElementById('mph-status').textContent = runProgressLabel(progressSnapshot);
    if (!visible) return;
    const percent = confirmed.percent;
    const visual = progressSnapshot.visual;
    cometT = visual?.fraction || 0;
    const fmtMS = seconds => `${String(Math.floor(seconds / 60)).padStart(2, '0')}:${String(Math.floor(seconds % 60)).padStart(2, '0')}`;
    document.getElementById('mph-fill').style.transform = `scaleX(${(visual?.percent ?? percent) / 100})`;
    const progressBar = document.getElementById('mph-progress');
    const ariaPercent = String(Math.round(percent * 10) / 10);
    if (progressBar.getAttribute('aria-valuenow') !== ariaPercent) progressBar.setAttribute('aria-valuenow', ariaPercent);
    for (const [id, text] of [
      ['mph-pct', `${percent.toFixed(1)}%`],
      ['mph-dist', `${(confirmed.distance_km || 0).toFixed(2)} / ${(confirmed.total_distance_km || 0).toFixed(2)} KM`],
      ['mph-time', `${fmtMS(confirmed.route_time_s || 0)} / ${fmtMS(confirmed.duration_s || 0)}`],
    ]) {
      const element = document.getElementById(id);
      if (element.textContent !== text) element.textContent = text;
    }
  }

  function frame(now) {
    frameRequest = null;
    if (document.hidden) return;
    const dt = Math.min(0.05, Math.max(0.001, (now - lastFrameTs) / 1000));
    lastFrameTs = now;
    progressSnapshot = runView.sample(now);
    ctx.clearRect(0, 0, W, H);
    artZoom += (artZoomTarget - artZoom) * Math.min(1, dt * 10);
    artPanX += (artPanTargetX - artPanX) * Math.min(1, dt * 10);
    artPanY += (artPanTargetY - artPanY) * Math.min(1, dt * 10);
    if (!state.paused && !reducedMotion) {
      animTime += dt * 0.85;
      const realDur = (state.planMeta && state.planMeta.durationSec > 30) ? state.planMeta.durationSec : 540;
      if (!state.running && !progressSnapshot.animating) {
        cometT = ((cometT + dt * (4.0 / realDur)) % 1);
      }
    }
    const currentProgress = progressMatchesPlan(progressSnapshot);
    if (currentProgress && progressSnapshot.visual) cometT = progressSnapshot.visual.fraction;
    renderRunProgress(now);
    if (state.viewMode === 'map' && leafRunnerPoints.length > 1) {
      if (progressSnapshot.running || currentProgress) {
        const position = sampleAt(leafRunnerPoints, currentProgress ? progressSnapshot.visual.fraction : cometT);
        if (!leafRunner) {
          leafRunner = L.circleMarker(position, {
            radius: 7, color: '#fff', weight: 2, fillColor: cssVar('--accent'), fillOpacity: 1,
            className: 'run-position-marker',
          }).bindTooltip('当前位置').addTo(leafLayerGroup);
        }
        leafRunner.setLatLng(position);
      } else if (leafRunner) {
        leafLayerGroup.removeLayer(leafRunner);
        leafRunner = null;
      }
    }

    if (state.viewMode === 'art') {
      const contourColor = cssVar('--canvas-contour');
      const gridColor = cssVar('--canvas-grid');
      const colA = cssVar('--canvas-trail-a');
      const colB = cssVar('--canvas-trail-b');
      const colComet = cssVar('--canvas-comet');
      const colNode = cssVar('--canvas-node');
      const colJade = cssVar('--jade');
      const colAcc = cssVar('--accent');
      const isDark = state.theme !== 'paper';

      const px = (mouse.x - 0.5) * 22;
      const py = (mouse.y - 0.5) * 16;
      const cx = W * 0.50 + px * 0.35;
      const cy = H * 0.49 + py * 0.35;
      const maxR = Math.min(W, H) * 0.45;

      ctx.save();

      // Layer A: Ambient Radial Mist Glow
      const mist = ctx.createRadialGradient(cx, cy, maxR * 0.05, cx, cy, maxR * 1.35);
      mist.addColorStop(0, isDark ? 'rgba(223, 190, 130, 0.065)' : 'rgba(184, 58, 42, 0.045)');
      mist.addColorStop(0.55, isDark ? 'rgba(120, 175, 166, 0.035)' : 'rgba(158, 123, 67, 0.025)');
      mist.addColorStop(1, 'rgba(0, 0, 0, 0)');
      ctx.fillStyle = mist;
      ctx.fillRect(0, 0, W, H);

      // Layer B: Layered Ink-Wash Mountain Silhouettes (东方山水远岫)
      const mountainLayers = [
        { base: 0.78, amp: 52, freq: 3.1, speed: 0.07, alpha: isDark ? 0.055 : 0.042, col: colA },
        { base: 0.85, amp: 38, freq: 4.4, speed: -0.05, alpha: isDark ? 0.07 : 0.052, col: colJade },
        { base: 0.92, amp: 24, freq: 5.8, speed: 0.04, alpha: isDark ? 0.08 : 0.048, col: colNode }
      ];
      for (const m of mountainLayers) {
        ctx.beginPath();
        ctx.moveTo(0, H);
        for (let x = 0; x <= W; x += 24) {
          const nx = x / W;
          const h1 = Math.sin(nx * m.freq * Math.PI + animTime * m.speed + 1.2) * m.amp;
          const h2 = Math.cos(nx * (m.freq * 1.9) * Math.PI - animTime * m.speed * 0.7) * (m.amp * 0.42);
          const y = H * m.base - Math.abs(h1 + h2) + py * 0.25;
          ctx.lineTo(x, y);
        }
        ctx.lineTo(W, H);
        ctx.closePath();
        ctx.fillStyle = m.col;
        ctx.globalAlpha = m.alpha;
        ctx.fill();
      }

      // Layer C: Flowing Topographic Contour Isolines
      ctx.globalAlpha = 1;
      ctx.strokeStyle = contourColor;
      ctx.lineWidth = 1;
      for (let band = 0; band < 9; band++) {
        ctx.beginPath();
        const baseY = (H / 8.5) * band;
        for (let x = 0; x <= W; x += 30) {
          const nx = x / W;
          const wave = Math.sin(nx * 4.6 + band * 0.6 + animTime * 0.18) * 22 +
                       Math.cos(nx * 8.4 - band * 0.4 + animTime * 0.12) * 9;
          const y = baseY + wave + py * (band - 4) * 0.05;
          if (x === 0) ctx.moveTo(x, y); else ctx.lineTo(x, y);
        }
        ctx.stroke();
      }

      // Layer D & E: Only render Astrolabe & Trajectory on Home Stage (clean tranquil background on other pages!)
      if (state.chamber === 'stage' && state.viewMode === 'art') {
      // Layer D0: Subtle PRTS Tactical Isometric Crosshair Grid (fills center with architectural precision!)
      ctx.save();
      ctx.strokeStyle = contourColor;
      ctx.lineWidth = 0.8;
      const gStep = 64;
      for (let gx = (W * 0.5) % gStep; gx < W; gx += gStep) {
        for (let gy = (H * 0.5) % gStep; gy < H; gy += gStep) {
          ctx.beginPath();
          ctx.moveTo(gx - 3, gy); ctx.lineTo(gx + 3, gy);
          ctx.moveTo(gx, gy - 3); ctx.lineTo(gx, gy + 3);
          ctx.stroke();
        }
      }
      ctx.restore();

      // Layer D: Precision Rotating Celestial Astrolabe & Tactical Radar Sweep
      ctx.save();
      ctx.translate(cx, cy);

      ctx.strokeStyle = gridColor;
      ctx.lineWidth = 1;
      for (let r = 1; r <= 4; r++) {
        const rad = (maxR / 4) * r;
        ctx.save();
        ctx.rotate(animTime * (r % 2 === 0 ? 0.045 : -0.03));
        ctx.beginPath();
        ctx.setLineDash(r === 2 ? [4, 10] : r === 4 ? [2, 14] : []);
        ctx.arc(0, 0, rad, 0, Math.PI * 2);
        ctx.stroke();
        ctx.restore();
      }
      ctx.setLineDash([]);
      // Delicate degree ticks on outer astrolabe ring
      ctx.globalAlpha = 0.42;
      for (let deg = 0; deg < 360; deg += 15) {
        const a = (deg * Math.PI / 180) + animTime * 0.015;
        const inner = deg % 90 === 0 ? maxR * 0.93 : maxR * 0.965;
        ctx.beginPath();
        ctx.moveTo(Math.cos(a) * inner, Math.sin(a) * inner);
        ctx.lineTo(Math.cos(a) * maxR, Math.sin(a) * maxR);
        ctx.stroke();
      }
      ctx.font = '600 10px "JetBrains Mono", monospace';
      ctx.fillStyle = cssVar('--ink-muted');
      ctx.textAlign = 'center';
      ctx.textBaseline = 'middle';
      ctx.globalAlpha = 0.6;
      const lblR = maxR + 14;
      ctx.fillText('N', 0, -lblR);
      ctx.fillText('S', 0, lblR);
      ctx.fillText('E', lblR, 0);
      ctx.fillText('W', -lblR, 0);
      ctx.restore();

      // Layer E: Silky Bezier-Smoothed Real GPS Trajectory & Dual Luminous Comets
      const lls = activeLatLngs();
      const projector = buildGeoProjector(lls, state.checkpoints);

      if (projector && (lls.length >= 2 || state.checkpoints.length > 0)) {
        const jAmp = state.jitter * 0.75;
        const step = Math.max(1, Math.ceil((lls.length - 1) / 260));
        const screenPts = [];
        const segments = Math.ceil((lls.length - 1) / step);
        for (let i = 0; i <= segments; i++) {
          const index = Math.min(lls.length - 1, i * step);
          const p = projector(lls[index][0], lls[index][1], W, H, artZoom, artPanX, artPanY);
          const phase = index * 0.18 + state.seed * 2.1;
          screenPts.push([
            p[0] + Math.sin(phase * 1.4 + animTime * 0.45) * jAmp,
            p[1] + Math.cos(phase * 1.1 - animTime * 0.38) * jAmp
          ]);
        }

        // Faint dashed original route ghost
        if (state.originalLatLngs && state.originalLatLngs.length >= 2 && state.chamber === 'stage') {
          const oStep = Math.max(1, Math.floor(state.originalLatLngs.length / 180));
          const origPts = [];
          for (let i = 0; i < state.originalLatLngs.length; i += oStep) {
            origPts.push(projector(state.originalLatLngs[i][0], state.originalLatLngs[i][1], W, H, artZoom, artPanX, artPanY));
          }
          drawSmoothCurve(origPts);
          ctx.setLineDash([3, 7]);
          ctx.strokeStyle = cssVar('--ink-muted');
          ctx.globalAlpha = 0.24;
          ctx.lineWidth = 1.1;
          ctx.stroke();
          ctx.setLineDash([]);
        }

        if (screenPts.length >= 2) {
          const grad = ctx.createLinearGradient(W * 0.3, H * 0.2, W * 0.7, H * 0.8);
          grad.addColorStop(0, colA);
          grad.addColorStop(0.5, colNode);
          grad.addColorStop(1, colB);

          // Soft ink-wash ambient aura
          drawSmoothCurve(screenPts);
          ctx.strokeStyle = grad;
          ctx.globalAlpha = state.chamber === 'stage' ? (isDark ? 0.22 : 0.14) : 0.06;
          ctx.lineWidth = 13;
          ctx.lineCap = 'round';
          ctx.lineJoin = 'round';
          ctx.stroke();

          // Crisp silk calligraphy core stroke
          drawSmoothCurve(screenPts);
          ctx.strokeStyle = grad;
          ctx.globalAlpha = state.chamber === 'stage' ? 0.88 : 0.22;
          ctx.lineWidth = 2.2;
          ctx.stroke();

          // Continuous silky tapered shooting-star ribbon at realistic 4x running speed!
          if (state.chamber === 'stage') {
            const segs = 24;
            const tailSpan = 0.022;
            for (let k = 0; k < segs; k++) {
              const r0 = 1 - k / segs;
              const p0 = sampleAt(screenPts, cometT - (k / segs) * tailSpan);
              const p1 = sampleAt(screenPts, cometT - ((k + 1) / segs) * tailSpan);
              if (!p0 || !p1) continue;
              ctx.beginPath();
              ctx.moveTo(p0[0], p0[1]);
              ctx.lineTo(p1[0], p1[1]);
              ctx.strokeStyle = colComet;
              ctx.lineWidth = Math.max(0.8, r0 * 4.4);
              ctx.lineCap = 'round';
              ctx.globalAlpha = r0 * r0 * (state.running ? 0.95 : 0.82);
              ctx.stroke();
            }
            const head = sampleAt(screenPts, cometT);
            if (head) {
              const glow = ctx.createRadialGradient(head[0], head[1], 1, head[0], head[1], 18);
              glow.addColorStop(0, colComet);
              glow.addColorStop(1, 'rgba(0,0,0,0)');
              ctx.fillStyle = glow;
              ctx.globalAlpha = 0.55;
              ctx.beginPath();
              ctx.arc(head[0], head[1], 18, 0, Math.PI * 2);
              ctx.fill();
              ctx.beginPath();
              ctx.arc(head[0], head[1], 3.4, 0, Math.PI * 2);
              ctx.fillStyle = colComet;
              ctx.globalAlpha = 1;
              ctx.fill();
            }
          }
        }

        // Exact geographic checkpoint star pins with comet proximity resonance
        if (state.chamber === 'stage') {
          const headPos = screenPts.length >= 2 ? sampleAt(screenPts, cometT) : null;
          state.checkpoints.forEach((cp, idx) => {
            if (!Number.isFinite(cp.lat) || !Number.isFinite(cp.lng)) return;
            const pt = projector(cp.lat, cp.lng, W, H, artZoom, artPanX, artPanY);
            const realRadPx = cp.radius ? projector.metersToPx(cp.radius, W, H, artZoom) : 0;
            const near = headPos ? Math.hypot(headPos[0] - pt[0], headPos[1] - pt[1]) <= realRadPx : false;
            const cCol = cp.ok ? colJade : colNode;

            // True-to-scale geographic geofence radius circle (matches Real Map 1:1!)
            if (realRadPx > 0) {
              ctx.beginPath();
              ctx.arc(pt[0], pt[1], realRadPx, 0, Math.PI * 2);
              ctx.fillStyle = cCol;
              ctx.globalAlpha = near ? 0.16 : 0.085;
              ctx.fill();
              ctx.setLineDash([4, 4]);
              ctx.strokeStyle = cCol;
              ctx.globalAlpha = near ? 0.72 : 0.42;
              ctx.lineWidth = near ? 1.6 : 1.15;
              ctx.stroke();
              ctx.setLineDash([]);
            }

            // Center star anchor
            ctx.beginPath();
            ctx.arc(pt[0], pt[1], 3.8, 0, Math.PI * 2);
            ctx.fillStyle = cCol;
            ctx.globalAlpha = 0.95;
            ctx.fill();

            ctx.font = '10px "JetBrains Mono", monospace';
            ctx.fillStyle = cssVar('--ink-secondary');
            ctx.globalAlpha = 0.85;
            ctx.fillText(String(idx + 1), pt[0] + 9, pt[1] + 3);
          });
        }
      } else {
        // Serene breathing dual-orbit astrolabe when waiting for route
        const orbitR = Math.min(W, H) * 0.21;
        const ox = cx + Math.cos(animTime * 0.65) * orbitR;
        const oy = cy + Math.sin(animTime * 0.65) * orbitR;
        ctx.beginPath();
        ctx.arc(cx, cy, orbitR, 0, Math.PI * 2);
        ctx.strokeStyle = colAcc;
        ctx.globalAlpha = 0.22;
        ctx.lineWidth = 1.2;
        ctx.stroke();
        const glow = ctx.createRadialGradient(ox, oy, 1, ox, oy, 16);
        glow.addColorStop(0, colAcc);
        glow.addColorStop(1, 'rgba(0,0,0,0)');
        ctx.fillStyle = glow;
        ctx.globalAlpha = 0.7;
        ctx.beginPath();
        ctx.arc(ox, oy, 16, 0, Math.PI * 2);
        ctx.fill();
        ctx.beginPath();
        ctx.arc(ox, oy, 3.6, 0, Math.PI * 2);
        ctx.fillStyle = colAcc;
        ctx.globalAlpha = 0.95;
        ctx.fill();
      }

      } // end stage-only layer

      // Layer F: Luminous Silk Dust Motes & Interactive Ripples
      for (const p of particles) {
        if (!state.paused && !reducedMotion) {
          p.x = (p.x + p.vx * (dt * 60) + 1) % 1;
          p.y = (p.y + p.vy * (dt * 60) + 1) % 1;
        }
        ctx.beginPath();
        ctx.arc(p.x * W, p.y * H, p.r, 0, Math.PI * 2);
        ctx.fillStyle = colAcc;
        ctx.globalAlpha = p.alpha;
        ctx.fill();
      }
      if (reducedMotion) ripples.length = 0;
      for (let i = ripples.length - 1; i >= 0; i--) {
        const rp = ripples[i];
        rp.r += 130 * dt;
        rp.a *= Math.pow(0.955, dt * 60);
        if (rp.a < 0.01) { ripples.splice(i, 1); continue; }
        ctx.beginPath();
        ctx.arc(rp.x, rp.y, rp.r, 0, Math.PI * 2);
        ctx.strokeStyle = colAcc;
        ctx.globalAlpha = rp.a;
        ctx.lineWidth = 1.2;
        ctx.stroke();
      }
      ctx.restore();
    }
    if (!reducedMotion || progressSnapshot.animating ||
        Math.abs(artZoomTarget - artZoom) > 0.001 ||
        Math.abs(artPanTargetX - artPanX) > 0.1 || Math.abs(artPanTargetY - artPanY) > 0.1 || ripples.length) {
      scheduleFrame();
    }
  }
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) {
      lastFrameTs = performance.now();
      scheduleFrame();
    }
  });
  window.addEventListener('resize', scheduleFrame);
  scheduleFrame();

  canvas.addEventListener('pointermove', e => {
    mouse.x = e.clientX / Math.max(1, W);
    mouse.y = e.clientY / Math.max(1, H);
    if (!reducedMotion) scheduleFrame();
  });
  canvas.addEventListener('wheel', e => {
    if (state.chamber !== 'stage' || state.viewMode !== 'art') return;
    e.preventDefault();
    const factor = e.deltaY < 0 ? 1.14 : 0.88;
    artZoomTarget = Math.max(0.45, Math.min(4.5, artZoomTarget * factor));
    scheduleFrame();
  }, { passive: false });

  canvas.addEventListener('pointerdown', e => {
    if (!reducedMotion) ripples.push({ x: e.clientX, y: e.clientY, r: 4, a: 0.55 });
    scheduleFrame();
    if (state.chamber === 'stage' && state.viewMode === 'art') {
      artDragging = true;
      dragStartX = e.clientX; dragStartY = e.clientY;
      panStartX = artPanTargetX; panStartY = artPanTargetY;
    }
  });
  window.addEventListener('pointermove', e => {
    if (!artDragging) return;
    artPanTargetX = panStartX + (e.clientX - dragStartX);
    artPanTargetY = panStartY + (e.clientY - dragStartY);
    scheduleFrame();
  });
  window.addEventListener('pointerup', () => { artDragging = false; });
  canvas.addEventListener('dblclick', () => {
    artZoomTarget = 1.0; artPanTargetX = 0; artPanTargetY = 0;
    scheduleFrame();
    showToast('已恢复居中视角');
  });

  // ============================================================
  // Render Functions
  // ============================================================
  function renderWizard() {
    const ribbon = document.getElementById('wizard-ribbon');
    ribbon.classList.toggle('hidden', state.wizardDismissed);
    const step = WIZARD_STEPS[state.wizardStep] || WIZARD_STEPS[0];
    document.getElementById('wizard-step-badge').textContent = `新手引导 ${state.wizardStep + 1} / ${WIZARD_STEPS.length}`;
    document.getElementById('wizard-title').textContent = step.title;
    document.getElementById('wizard-desc').textContent = step.desc;
    document.getElementById('wizard-prev').disabled = state.wizardStep === 0;
    document.getElementById('wizard-next').textContent = state.wizardStep === WIZARD_STEPS.length - 1 ? '完成引导 ✓' : '下一步 →';
    const demoBtn = document.getElementById('wizard-demo-btn');
    if (demoBtn) demoBtn.style.display = (!IS_LIVE && state.tasks.length === 0) ? 'inline-flex' : 'none';
  }

  const guideToc = document.getElementById('guide-toc');
  const guideBox = document.getElementById('guide-articles');

  function syncGuideSection() {
    if (!guideBox.clientHeight || !guideToc.firstElementChild) return;
    const readingLine = guideBox.scrollTop + guideBox.firstElementChild.offsetTop + 4;
    let index = 0;
    while (index + 1 < guideBox.children.length &&
           guideBox.children[index + 1].offsetTop <= readingLine) {
      index += 1;
    }
    const button = guideToc.children[index];
    if (button.hasAttribute('aria-current')) return;
    guideToc.querySelector('[aria-current]')?.removeAttribute('aria-current');
    button.setAttribute('aria-current', 'location');
    const top = button.offsetTop;
    const bottom = top + button.offsetHeight;
    if (top < guideToc.scrollTop) guideToc.scrollTop = top;
    else if (bottom > guideToc.scrollTop + guideToc.clientHeight) {
      guideToc.scrollTop = bottom - guideToc.clientHeight;
    }
  }
  guideBox.addEventListener('scroll', syncGuideSection, { passive: true });

  function renderGuideModal() {
    guideToc.replaceChildren();
    guideBox.replaceChildren();
    const articles = state.guide?.articles || [];
    if (!articles.length) {
      const empty = document.createElement('div');
      empty.className = 'empty-hint';
      empty.textContent = state.guide ? '教程暂时没能打开，刷新页面再试试吧。' : '正在打开教程…';
      guideBox.append(empty);
      return;
    }
    articles.forEach((art, i) => {
      const id = 'guide-art-' + (i + 1);
      const num = String(i + 1).padStart(2, '0');
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.className = 'guide-toc-btn';
      const nSpan = document.createElement('span');
      nSpan.className = 'guide-toc-num';
      nSpan.textContent = num;
      const tSpan = document.createElement('span');
      tSpan.textContent = art.title;
      btn.append(nSpan, tSpan);
      const el = document.createElement('article');
      el.className = 'guide-article';
      el.id = id;
      btn.setAttribute('aria-controls', id);
      btn.addEventListener('click', () => {
        const reduceMotion = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
        guideBox.scrollTo({
          top: el.offsetTop - guideBox.firstElementChild.offsetTop,
          behavior: reduceMotion ? 'instant' : 'smooth'
        });
      });
      guideToc.append(btn);
      const h3 = document.createElement('h3');
      h3.textContent = `${num} · ${art.title}`;
      el.append(h3);
      for (const para of (art.paragraphs || [])) {
        const p = document.createElement('p');
        p.textContent = para;
        el.append(p);
      }
      if (art.example) {
        const pre = document.createElement('pre');
        const code = document.createElement('code');
        code.textContent = art.example;
        pre.append(code);
        el.append(pre);
      }
      if (art.warnings?.length) {
        const warnings = document.createElement('ol');
        warnings.className = 'guide-warnings';
        for (const warning of art.warnings) {
          const item = document.createElement('li');
          const title = document.createElement('strong');
          title.textContent = warning.title;
          const body = document.createElement('p');
          body.textContent = warning.text;
          item.append(title, body);
          warnings.append(item);
        }
        el.append(warnings);
      }
      if (art.links && art.links.length) {
        const wrap = document.createElement('div');
        wrap.className = 'guide-links';
        for (const lk of art.links) {
          const a = document.createElement('a');
          a.className = 'guide-link-chip';
          a.href = lk.url;
          a.target = '_blank';
          a.rel = 'noreferrer';
          a.textContent = lk.label + ' ↗';
          wrap.append(a);
        }
        el.append(wrap);
      }
      guideBox.append(el);
    });

    guideBox.scrollTop = guideToc.scrollTop = 0;
    guideToc.firstElementChild.setAttribute('aria-current', 'location');
  }

  function renderStage() {
    const task = currentTask();
    const list = routesForTask();
    const route = currentRoute();
    const schoolName = state.school.school_name.trim();

    document.getElementById('task-kicker').textContent = task
      ? (schoolName ? `${schoolName} · ${task.label}` : task.label)
      : '尚未选择任务';
    document.getElementById('gallery-task-kicker').textContent = task ? `当前任务 · ${task.label}` : '尚未选择任务';
    document.getElementById('task-rule-distance').textContent = task ? taskDistanceLabel(task) : '—';
    document.getElementById('task-rule-face').textContent = task ? taskFaceLabel(task) : '—';

    const lls = activeLatLngs();
    if (route || state.planMeta) {
      const pm = state.planMeta;
      const kmVal = (pm && pm.km > 0) ? pm.km : (route?.km || 0);
      if (kmVal > 0) animateNumber(document.getElementById('hero-km'), kmVal, v => v.toFixed(2)); else resetNumber(document.getElementById('hero-km'), '--');
      document.getElementById('hero-route-title').textContent = (route && route.display_name) || (pm && pm.source_name) || '已生成本次路线';
      const paceStr = (pm && pm.pace) || (route && route.pace) || '';
      const cadStr = (pm && pm.cadence) || (route && route.cadence) || '';
      const durStr = (pm && pm.duration) || (route && route.duration) || '';
      const hashStr = (pm && pm.hash) || (route && route.hash) || '';
      const paceEl = document.getElementById('hero-pace');
      const cadEl = document.getElementById('hero-cadence');
      const durInlineEl = document.getElementById('hero-dur-inline');
      const hashEl = document.getElementById('hero-hash');
      const dEl = document.getElementById('prts-dur');
      const cEl = document.getElementById('prts-cad');

      const paceSec = (pm && Number.isFinite(pm.paceSec) && pm.paceSec > 0) ? pm.paceSec : NaN;
      const durSec = (pm && Number.isFinite(pm.durationSec) && pm.durationSec > 0) ? pm.durationSec : NaN;
      const cadNum = (cadStr && Number.isFinite(Number(cadStr))) ? Number(cadStr) : NaN;

      if (Number.isFinite(paceSec)) animateNumber(paceEl, paceSec, v => `配速 ${fmtPaceFromSec(v)}`);
      else resetNumber(paceEl, paceStr ? `配速 ${paceStr}` : '点「刷新路线」生成配速');

      if (Number.isFinite(cadNum)) animateNumber(cadEl, cadNum, v => `步频 ${Math.round(v)} spm`);
      else resetNumber(cadEl, '待刷新');

      if (Number.isFinite(durSec)) animateNumber(durInlineEl, durSec, v => fmtDurFromSec(v));
      else resetNumber(durInlineEl, durStr || '');

      const nextHash = hashStr ? `校验码 · ${hashStr}` : '';
      clearTimeout(hashTimer);
      if (hashEl.textContent !== nextHash) {
        hashEl.style.opacity = '0.25';
        hashTimer = setTimeout(() => { hashEl.textContent = nextHash; hashEl.style.opacity = '1'; }, 140);
      } else {
        hashEl.style.opacity = '1';
      }

      if (dEl) {
        if (Number.isFinite(durSec)) animateNumber(dEl, durSec, v => fmtDurFromSec(v));
        else resetNumber(dEl, durStr || '--');
      }
      if (cEl) {
        if (Number.isFinite(cadNum)) animateNumber(cEl, cadNum, v => `${Math.round(v)} spm`);
        else resetNumber(cEl, '--');
      }
    } else {
      clearTimeout(hashTimer);
      document.getElementById('hero-hash').style.opacity = '1';
      resetNumber(document.getElementById('hero-km'), '--');
      document.getElementById('hero-route-title').textContent = task ? '当前任务还没有路线' : '选好任务后即可导入路线';
      resetNumber(document.getElementById('hero-pace'), '配速 --');
      resetNumber(document.getElementById('hero-cadence'), '步频 --');
      document.getElementById('hero-hash').textContent = '校验码 --';
      const durInlineEl = document.getElementById('hero-dur-inline');
      if (durInlineEl) resetNumber(durInlineEl, '');
      const dEl = document.getElementById('prts-dur');
      const cEl = document.getElementById('prts-cad');
      if (dEl) resetNumber(dEl, '--');
      if (cEl) resetNumber(cEl, '--');
    }
    const cpCell = document.getElementById('prts-cp');
    if (cpCell) {
      const okN = state.checkpoints.filter(c => c.ok).length;
      const totN = state.checkpoints.length;
      if (totN > 0) animateNumber(cpCell, okN, v => `${Math.round(v)} / ${totN}`);
      else resetNumber(cpCell, '0 / 0');
    }
    if (lls.length) {
      document.getElementById('cursor-coords').textContent = `${lls[0][0].toFixed(4)}° N, ${lls[0][1].toFixed(4)}° E`;
    } else if (state.checkpoints.length && Number.isFinite(state.checkpoints[0].lat)) {
      document.getElementById('cursor-coords').textContent = `${state.checkpoints[0].lat.toFixed(4)}° N, ${state.checkpoints[0].lng.toFixed(4)}° E`;
    } else {
      document.getElementById('cursor-coords').textContent = '等待载入路线';
    }

    // Task select
    const taskSel = document.getElementById('select-task');
    taskSel.replaceChildren();
    const emptyTaskOpt = document.createElement('option');
    emptyTaskOpt.value = '';
    emptyTaskOpt.textContent = state.tasks.length ? '选择一项任务' : '还没有可选任务';
    taskSel.append(emptyTaskOpt);
    state.tasks.forEach(t => {
      const opt = document.createElement('option');
      opt.value = t.id;
      opt.textContent = t.label;
      taskSel.append(opt);
    });
    taskSel.value = state.selectedTaskId || '';

    // Route select
    const routeSel = document.getElementById('select-route');
    routeSel.replaceChildren();
    const randOpt = document.createElement('option');
    randOpt.value = '';
    randOpt.textContent = list.length ? '随机选一条路线' : '还没导入路线';
    routeSel.append(randOpt);
    list.forEach(r => {
      const opt = document.createElement('option');
      opt.value = r.route_id;
      opt.textContent = r.display_name;
      routeSel.append(opt);
    });
    routeSel.value = state.selectedRouteId || '';

    document.querySelectorAll('[data-strategy]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.strategy === state.strategy);
    });
    document.getElementById('distance-range-row').style.display = state.strategy === 'distance' ? 'flex' : 'none';
    document.getElementById('val-dist').textContent = `${state.distMin.toFixed(2)} – ${state.distMax.toFixed(2)} km`;

    const activeProfile = state.routeProfiles[state.routeProfile] || state.routeProfiles.conservative;
    document.querySelectorAll('[data-route-profile]').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.routeProfile === activeProfile.id);
    });
    const profVal = document.getElementById('val-route-profile');
    if (profVal) profVal.textContent = activeProfile.label;
    const profHint = document.getElementById('route-profile-hint');
    if (profHint) profHint.textContent = activeProfile.short_desc;

    // Checkpoints — 打卡点 1, 2, 3...
    const cpList = document.getElementById('checkpoint-list');
    cpList.replaceChildren();
    if (!state.checkpoints.length) {
      document.getElementById('cp-summary').textContent = state.checkpointsRead ? '无打卡点' : '还没读取';
      const empty = document.createElement('div');
      empty.className = 'empty-hint';
      empty.textContent = state.checkpointsRead ? '这项任务暂时没有需要核对的打卡点。'
        : task ? '点「更新打卡点」，看看这项任务要经过哪些点。' : '选好任务后，可以在这里查看打卡点。';
      cpList.append(empty);
    } else {
      const okCount = state.checkpoints.filter(c => c.ok).length;
      document.getElementById('cp-summary').textContent = `${okCount} / ${state.checkpoints.length} 通过`;
      if (!window.__CP_PREV_DIST__) window.__CP_PREV_DIST__ = {};
      state.checkpoints.forEach((cp, idx) => {
        const item = document.createElement('div');
        item.className = 'cp-item' + (cp.ok ? '' : ' pending');
        const left = document.createElement('div');
        left.className = 'cp-left';
        const star = document.createElement('span');
        star.className = 'cp-star';
        const name = document.createElement('span');
        name.className = 'cp-name';
        name.textContent = `打卡点 ${idx + 1}`;
        left.append(star, name);
        const dist = document.createElement('span');
        dist.className = 'cp-dist';
        const rad = cp.radius ? cp.radius + 'm' : '范围未知';
        const prefix = cp.ok ? '已通过' : cp.distance_m == null ? '待检查' : '未经过';
        if (cp.distance_m != null && Number.isFinite(Number(cp.distance_m))) {
          const targetD = Number(cp.distance_m);
          const prevD = Number.isFinite(window.__CP_PREV_DIST__[idx]) ? window.__CP_PREV_DIST__[idx] : targetD;
          _animVals.set(dist, prevD);
          window.__CP_PREV_DIST__[idx] = targetD;
          animateNumber(dist, targetD, v => `${prefix} · ${v.toFixed(1)}m / ${rad}`, 420);
        } else {
          dist.textContent = `${prefix} · ${rad}`;
        }
        item.append(left, dist);
        cpList.append(item);
      });
    }

    // Human-friendly Readiness Indicator
    const strip = document.getElementById('readiness-strip');
    const actions = [];
    if (state.envOk === false) actions.push({ text: '请先到「运行环境」查看缺少的基础组件。', label: '检查环境', chamber: 'atelier', target: 'btn-check-env' });
    if (!accountReady()) actions.push({ text: '请先到「账号与学校」填写并保存账号资料。', label: '填写账号', chamber: 'account', target: 'inp-token' });
    if (!task) actions.push({ text: '请点击「读取任务」选择要参加的跑步任务。', label: '读取任务', chamber: 'stage', target: 'btn-sync-tasks-home' });
    if (!list.length) actions.push({ text: state.routeError || '请到「路线管理」为当前任务导入一条路线。', label: '导入路线', chamber: 'gallery', target: 'btn-import-local' });
    if (list.length && !state.planMeta) actions.push({ text: '请点击「刷新路线」生成本次轨迹预览。', label: '刷新路线', chamber: 'stage', target: 'btn-refresh-route' });
    if (state.planMeta && state.readiness?.checkpointOk === false) actions.push({ text: '右侧有打卡点未覆盖，可更换路线或调整后再试。', label: '更新打卡点', chamber: 'stage', target: 'btn-refresh-cp' });
    if ((state.face.use_face || task?.face_required) && !state.readiness?.photo) actions.push({ text: '当前任务需要人脸核验，请先到「人脸照片」准备照片。', label: '准备照片', chamber: 'photo', target: 'photo-dropzone' });
    if (state.envOk === null) actions.push({ text: '请到「运行环境」确认组件状态。', label: '检查环境', chamber: 'atelier', target: 'btn-check-env' });
    const action = actions[0];
    const message = document.getElementById('readiness-message');
    const actionButton = document.getElementById('readiness-action');
    if (action) {
      strip.className = 'readiness-strip';
      message.textContent = action.text;
      actionButton.textContent = action.label;
      actionButton.hidden = false;
      actionButton.dataset.chamber = action.chamber;
      actionButton.dataset.target = action.target;
    } else {
      strip.className = 'readiness-strip ready';
      message.textContent = '已就绪，建议先点击「离线检查」确认流程。';
      actionButton.textContent = '离线检查';
      actionButton.hidden = false;
      actionButton.dataset.chamber = 'stage';
      actionButton.dataset.target = 'btn-dry';
    }

    renderRuntime();
    if (state.viewMode === 'map') syncLeafletRoute();
    scheduleFrame();
  }

  function renderRuntime() {
    const runtime = state.runtime;
    const managed = runtime.kind === 'managed';
    const busy = runtime.running || runtime.install?.running;
    const halo = document.getElementById('status-halo');
    halo.classList.toggle('running', !state.connectionOffline && Boolean(busy));
    halo.classList.toggle('offline', state.connectionOffline);
    halo.disabled = !state.connectionOffline;
    document.getElementById('status-text').textContent = state.connectionOffline ? '本地服务已断开 · 重连中'
      : runtime.install?.running ? '正在装组件' : runProgressLabel(runtime);
    document.getElementById('launch-label').textContent = managed ? '停止任务' : '开始运行';
    document.getElementById('btn-launch').disabled = Boolean(!managed && busy);
    document.getElementById('term-stop').disabled = !runtime.running;
    const terminalEnabled = state.terminalEnabled;
    const terminalInput = document.getElementById('term-input');
    terminalInput.disabled = !runtime.running && !terminalEnabled;
    terminalInput.placeholder = runtime.running ? '运行中可在这里回复提示…'
      : terminalEnabled ? '输入本机 PowerShell 命令…' : 'PowerShell 未启用；请到「运行环境」→「高级调试」手动开启';
    document.getElementById('term-submit').disabled = !runtime.running && !terminalEnabled;
    document.getElementById('terminal-enable-status').textContent = terminalEnabled ? 'PowerShell 已为本次登录启用' : 'PowerShell 未启用';
    document.getElementById('btn-enable-terminal').disabled = terminalEnabled;
    document.getElementById('btn-enable-terminal').textContent = terminalEnabled ? '已启用' : '启用 PowerShell';
    const install = runtime.install || {};
    const cancelInstall = document.getElementById('btn-cancel-install');
    cancelInstall.hidden = !install.running || !install.cancellable;
    cancelInstall.disabled = Boolean(install.cancel_requested || !install.cancellable);
    cancelInstall.textContent = install.cancel_requested ? '正在取消…' : '取消安装';
    for (const cid of ['select-task', 'select-route', 'btn-refresh-route', 'btn-refresh-cp', 'btn-sync-tasks-home', 'slider-jitter', 'slider-pace', 'slider-cadence', 'btn-save-run-cfg', 'btn-dry', 'inp-dist-min', 'inp-dist-max', 'btn-install-core', 'btn-install-photo', 'btn-check-env']) {
      const el = document.getElementById(cid);
      if (el) el.disabled = Boolean(busy);
    }
    for (const id of ['btn-load-history', 'btn-fetch-records', 'select-term']) {
      document.getElementById(id).disabled = Boolean(busy || state.historyLoading);
    }
    document.querySelectorAll('[data-strategy]').forEach(btn => { btn.disabled = Boolean(busy); });
    document.querySelectorAll('[data-route-profile]').forEach(btn => { btn.disabled = Boolean(busy); });
  }

  function buildRoutePrintSvg(latlngs) {
    const NS = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', '0 0 240 136');
    svg.setAttribute('preserveAspectRatio', 'xMidYMid meet');

    if (!latlngs || latlngs.length < 2) {
      const ring = document.createElementNS(NS, 'circle');
      ring.setAttribute('cx', '120'); ring.setAttribute('cy', '68'); ring.setAttribute('r', '34');
      ring.setAttribute('fill', 'none'); ring.setAttribute('stroke', 'var(--accent)');
      ring.setAttribute('stroke-width', '1.2'); ring.setAttribute('stroke-dasharray', '4 6'); ring.setAttribute('opacity', '0.45');
      svg.append(ring);
      return svg;
    }

    const proj = buildGeoProjector(latlngs, []);
    const step = Math.max(1, Math.floor(latlngs.length / 90));
    const pts = [];
    for (let i = 0; i < latlngs.length; i += step) {
      pts.push(proj(latlngs[i][0], latlngs[i][1], 240, 136, 1, 0, 0, 0.72, 0.68));
    }

    // Smooth quadratic Bezier SVG path
    let d = `M ${pts[0][0].toFixed(1)} ${pts[0][1].toFixed(1)}`;
    for (let i = 1; i < pts.length - 1; i++) {
      const mx = ((pts[i][0] + pts[i + 1][0]) * 0.5).toFixed(1);
      const my = ((pts[i][1] + pts[i + 1][1]) * 0.5).toFixed(1);
      d += ` Q ${pts[i][0].toFixed(1)} ${pts[i][1].toFixed(1)} ${mx} ${my}`;
    }
    const last = pts[pts.length - 1];
    d += ` L ${last[0].toFixed(1)} ${last[1].toFixed(1)}`;

    // Soft ambient glow ribbon
    const glow = document.createElementNS(NS, 'path');
    glow.setAttribute('d', d);
    glow.setAttribute('fill', 'none');
    glow.setAttribute('stroke', 'var(--accent)');
    glow.setAttribute('stroke-width', '7');
    glow.setAttribute('stroke-linecap', 'round');
    glow.setAttribute('stroke-linejoin', 'round');
    glow.setAttribute('opacity', '0.16');

    // Crisp fine-art ink stroke
    const main = document.createElementNS(NS, 'path');
    main.setAttribute('d', d);
    main.setAttribute('fill', 'none');
    main.setAttribute('stroke', 'var(--accent)');
    main.setAttribute('stroke-width', '2');
    main.setAttribute('stroke-linecap', 'round');
    main.setAttribute('stroke-linejoin', 'round');

    // Start (jade) & End (accent) pins
    const startDot = document.createElementNS(NS, 'circle');
    startDot.setAttribute('cx', pts[0][0].toFixed(1));
    startDot.setAttribute('cy', pts[0][1].toFixed(1));
    startDot.setAttribute('r', '3.5');
    startDot.setAttribute('fill', 'var(--jade)');

    const endDot = document.createElementNS(NS, 'circle');
    endDot.setAttribute('cx', last[0].toFixed(1));
    endDot.setAttribute('cy', last[1].toFixed(1));
    endDot.setAttribute('r', '3.5');
    endDot.setAttribute('fill', 'var(--accent)');

    svg.append(glow, main, startDot, endDot);
    return svg;
  }

  function renderGallery() {
    const wall = document.getElementById('route-wall');
    wall.replaceChildren();
    const list = routesForTask();

    if (!list.length) {
      const empty = document.createElement('div');
      empty.className = 'atelier-card empty-hint';
      empty.style.gridColumn = '1 / -1';
      empty.textContent = state.selectedTaskId
        ? '当前任务还没有路线。可以导入本地路线，或从下方的历史记录里挑一条。'
        : '先在上面选一项跑步任务，导入的路线会放进这个任务里。';
      wall.append(empty);
    } else {
      list.forEach((r, idx) => {
        const card = document.createElement('article');
        card.className = 'route-print' + (r.route_id === state.selectedRouteId ? ' selected' : '');

        const frame = document.createElement('div');
        frame.className = 'print-frame';
        frame.append(buildRoutePrintSvg(r.latlngs));

        const seal = document.createElement('span');
        seal.className = 'print-seal';
        seal.textContent = r.route_id === state.selectedRouteId ? '当前选用' : `路线 ${idx + 1}`;
        frame.append(seal);
        frame.addEventListener('click', () => {
          chime(idx);
          if (typeof window.__LIVE_SELECT_ROUTE__ === 'function') {
            window.__LIVE_SELECT_ROUTE__(r.route_id, true);
            return;
          }
          state.selectedRouteId = r.route_id;
          renderStage();
          renderGallery();
          switchChamber('stage');
          showToast(`已载入路线：${r.display_name}`);
        });

        const title = document.createElement('h3');
        title.className = 'print-title';
        title.textContent = r.display_name;

        const metrics = document.createElement('div');
        metrics.className = 'print-metrics';
        const kmTxt = r.km ? `${Number(r.km).toFixed(2)} km` : '路线文件';
        metrics.textContent = `${kmTxt}${r.date ? ' · ' + r.date : ''}`;

        const actions = document.createElement('div');
        actions.className = 'print-actions';

        const useBtn = document.createElement('button');
        useBtn.type = 'button';
        useBtn.className = 'ghost-btn';
        useBtn.textContent = '选用';
        useBtn.addEventListener('click', () => frame.click());

        const renameBtn = document.createElement('button');
        renameBtn.type = 'button';
        renameBtn.className = 'ghost-btn';
        renameBtn.textContent = '重命名';
        renameBtn.addEventListener('click', () => {
          pendingRenameRouteId = r.route_id;
          document.getElementById('rename-input').value = r.display_name;
          document.getElementById('rename-backdrop').classList.add('open');
          document.getElementById('rename-input').focus();
        });

        const delBtn = document.createElement('button');
        delBtn.type = 'button';
        delBtn.className = 'ghost-btn';
        delBtn.textContent = '删除';
        delBtn.addEventListener('click', () => {
          if (typeof window.__LIVE_DELETE_ROUTE__ === 'function') {
            window.__LIVE_DELETE_ROUTE__(r.route_id);
            return;
          }
          state.deletedCache = r;
          state.routes = state.routes.filter(item => item.route_id !== r.route_id);
          if (state.selectedRouteId === r.route_id) state.selectedRouteId = state.routes[0]?.route_id || '';
          document.getElementById('btn-undo-delete').style.display = 'inline-flex';
          renderGallery();
          renderStage();
          showToast(`已移除「${r.display_name}」`);
        });

        actions.append(useBtn, renameBtn, delBtn);
        card.append(frame, title, metrics, actions);
        wall.append(card);
      });
    }

    const histEl = document.getElementById('history-list');
    document.getElementById('history-status').textContent = state.historyLoading ? '读取中…'
      : state.historyError ? (state.historyRecords.length ? '读取失败 · 保留上次列表' : '读取失败') : '按学期查找';
    histEl.replaceChildren();
    if (!state.historyRecords.length) {
      const empty = document.createElement('div');
      empty.className = 'empty-hint';
      empty.style.gridColumn = '1 / -1';
      empty.textContent = !accountReady() ? '保存账号资料后，即可查询历史跑步记录。'
        : state.historyLoading ? '正在读取历史跑步记录…'
        : state.historyError ? `${state.historyError} 可点击右上角「读取历史记录」重试。`
        : state.historyChecked ? '本次未查到可导入的记录。'
        : state.runtime.running ? '任务结束后会自动读取历史记录。'
        : '进入本页后会自动读取历史记录。';
      histEl.append(empty);
    } else {
      state.historyRecords.forEach(rec => {
        const row = document.createElement('div');
        row.className = 'history-row';
        const info = document.createElement('div');
        const t1 = document.createElement('div');
        t1.style.fontWeight = '600';
        t1.style.fontSize = '12.5px';
        t1.textContent = `${rec.task || '历史记录'} · ${Number(rec.km || 0).toFixed(2)} km`;
        const t2 = document.createElement('div');
        t2.style.fontFamily = 'var(--font-mono)';
        t2.style.fontSize = '11px';
        t2.style.color = 'var(--ink-muted)';
        t2.textContent = `${rec.date || ''}${rec.duration ? ' · ' + rec.duration : ''}`;
        info.append(t1, t2);

        const impBtn = document.createElement('button');
        impBtn.type = 'button';
        impBtn.className = 'icon-pill';
        impBtn.textContent = '导入';
        impBtn.disabled = Boolean(state.historyLoading || state.runtime.running);
        impBtn.addEventListener('click', () => {
          const curTask = currentTask();
          const doImport = () => {
            if (typeof window.__LIVE_IMPORT_HISTORY__ === 'function') {
              window.__LIVE_IMPORT_HISTORY__(rec.key);
              return;
            }
            const nr = {
              route_id: 'hist-' + Date.now(),
              task_id: state.selectedTaskId,
              display_name: `${rec.task || '历史路线'} · ${(rec.date || '').slice(5, 10)}`,
              date: (rec.date || '').slice(0, 10),
              km: rec.km || 2.4,
              latlngs: rec.latlngs || [[31.7484, 117.2518], [31.7498, 117.2518], [31.7506, 117.2535], [31.7498, 117.2552], [31.7484, 117.2552], [31.7476, 117.2535], [31.7484, 117.2518]]
            };
            state.routes.unshift(nr);
            state.selectedRouteId = nr.route_id;
            renderGallery();
            renderStage();
            showToast('已导入至当前任务');
          };

          // Gentle non-blocking task mismatch warning!
          const sourceLabel = rec.task || '';
          const curLabel = curTask?.label || '';
          const idMismatch = rec.source_task_id && state.selectedTaskId && String(rec.source_task_id) !== String(state.selectedTaskId);
          const nameMismatch = sourceLabel && curLabel && sourceLabel !== '历史记录' && !curLabel.includes(sourceLabel) && !sourceLabel.includes(curLabel);
          if (idMismatch || nameMismatch) {
            askMismatchConfirm(
              `这条历史记录原本属于「${sourceLabel || rec.source_task_id}」，和当前选的任务「${curLabel}」好像不太一样。如果只是名称差异，或者你确实想跑这条路线，点「仍要导入」就行。`,
              doImport
            );
          } else {
            doImport();
          }
        });
        row.append(info, impBtn);
        histEl.append(row);
      });
    }
  }

  function renderAccountFields() {
    document.getElementById('inp-token').value = state.account.token || '';
    document.getElementById('inp-device-id').value = state.account.device_id || '';
    document.getElementById('inp-device-name').value = state.account.device_name || '';
    document.getElementById('inp-sys-edition').value = state.account.sys_edition || '';
    document.getElementById('inp-sys-version').value = state.account.sys_version || '';

    document.getElementById('inp-school-name').value = state.school.school_name || '';
    document.getElementById('inp-school-id').value = state.school.school_id || '';
    document.getElementById('inp-school-host').value = state.school.school_host || '';
    document.getElementById('inp-yun-host').value = state.school.yun_host || '';
    document.getElementById('inp-app-edition').value = state.school.app_edition || '';
  }

  function renderAccount() {
    const list = document.getElementById('task-list');
    list.replaceChildren();
    if (!state.tasks.length) {
      const empty = document.createElement('div');
      empty.className = 'empty-hint';
      empty.textContent = !accountReady() ? '先去「账号与学校」填好资料并保存，任务就会显示在这里。'
        : state.selectionStatus === 'empty' ? '这个账号目前还没有可选任务，可以稍后再刷新看看。'
        : '点右上角「刷新任务列表」，看看现在能跑哪些任务。';
      list.append(empty);
    } else {
      state.tasks.forEach((task, idx) => {
        const card = document.createElement('div');
        card.className = 'task-seal-card' + (String(task.id) === String(state.selectedTaskId) ? ' active' : '');
        const left = document.createElement('div');
        const tTitle = document.createElement('div');
        tTitle.style.fontFamily = 'var(--font-serif)';
        tTitle.style.fontSize = '15px';
        tTitle.textContent = task.label;
        const tMeta = document.createElement('div');
        tMeta.style.fontFamily = 'var(--font-mono)';
        tMeta.style.fontSize = '11px';
        tMeta.style.color = 'var(--ink-muted)';
        const faceText = task.face_required == null ? '人脸要求未确认' : taskFaceLabel(task);
        tMeta.textContent = `ID: ${task.id} · ${taskDistanceLabel(task)} · ${faceText}`;
        left.append(tTitle, tMeta);

        const badge = document.createElement('span');
        badge.className = 'dep-badge' + (String(task.id) === String(state.selectedTaskId) ? ' ok' : '');
        badge.textContent = String(task.id) === String(state.selectedTaskId) ? '已选用' : '选用';
        card.append(left, badge);
        card.addEventListener('click', () => {
          if (typeof window.__LIVE_SELECT_TASK__ === 'function') {
            window.__LIVE_SELECT_TASK__(task.id);
            return;
          }
          state.selectedTaskId = task.id;
          renderAccount();
          renderStage();
          renderGallery();
          showToast(`已绑定任务：${task.label}`);
        });
        list.append(card);
      });
    }
  }

  function renderAtelier() {
    const list = document.getElementById('dep-list');
    list.replaceChildren();
    const summary = document.getElementById('env-pkg-summary');
    if (!state.deps.length) {
      if (summary) summary.textContent = '待检测';
      const empty = document.createElement('div');
      empty.className = 'empty-hint';
      empty.textContent = '点击「检查环境」查看组件安装情况。';
      list.append(empty);
    } else {
      const okCount = state.deps.filter(d => d.ok).length;
      if (summary) summary.textContent = `${okCount} / ${state.deps.length} 已就绪`;
      state.deps.forEach(d => {
        const row = document.createElement('div');
        row.className = 'dep-row';
        const left = document.createElement('div');
        const name = document.createElement('span');
        name.textContent = d.name;
        left.append(name);
        if (d.desc) {
          const sub = document.createElement('span');
          sub.className = 'dep-sub';
          sub.textContent = d.desc;
          left.append(sub);
        }
        const badge = document.createElement('span');
        badge.className = 'dep-badge' + (d.ok ? ' ok' : '');
        badge.textContent = d.label;
        row.append(left, badge);
        list.append(row);
      });
    }
  }

  // ============================================================
  // Navigation & Interactive Bindings
  // ============================================================
  function switchChamber(name) {
    state.chamber = name;
    document.querySelectorAll('.chamber').forEach(el => {
      el.classList.toggle('active', el.id === 'chamber-' + name);
    });
    document.querySelectorAll('.dock-item').forEach(btn => {
      btn.classList.toggle('active', btn.dataset.chamber === name);
    });
    if (name !== 'stage' && state.viewMode === 'map') setViewMode('art');
    syncTerminalUI();
    if (name === 'gallery') window.__LIVE_LOAD_HISTORY__?.();
    if (name === 'account') window.__LIVE_LOAD_ACCOUNT_CONFIG__?.();
    scheduleFrame();
  }

  document.querySelectorAll('.dock-item').forEach((btn, idx) => {
    btn.addEventListener('click', () => { chime(idx); switchChamber(btn.dataset.chamber); });
  });

  document.getElementById('readiness-action').addEventListener('click', e => {
    const button = e.currentTarget;
    switchChamber(button.dataset.chamber);
    const target = document.getElementById(button.dataset.target);
    if (target?.tagName === 'BUTTON' || target?.id === 'photo-dropzone') target.click();
    else target?.focus();
  });

  document.querySelectorAll('[data-view-mode]').forEach(btn => {
    btn.addEventListener('click', () => {
      if (btn.dataset.viewMode === state.viewMode) return;
      chime(2);
      setViewMode(btn.dataset.viewMode);
    });
  });

  document.getElementById('btn-tile-switch').addEventListener('click', () => {
    state.tileIdx = (state.tileIdx + 1) % TILE_PROVIDERS.length;
    applyTileProvider();
    syncLeafletRoute();
    showToast('已切换底图：' + TILE_PROVIDERS[state.tileIdx].name);
  });
  document.getElementById('btn-map-recenter').addEventListener('click', () => {
    syncLeafletRoute(true);
    showToast('已重新居中到当前任务区域');
  });

  document.querySelectorAll('[data-theme-pick]').forEach((btn, idx) => {
    btn.addEventListener('click', () => {
      state.theme = btn.dataset.themePick;
      document.documentElement.dataset.theme = state.theme;
      document.querySelectorAll('[data-theme-pick]').forEach(b => b.classList.toggle('active', b.dataset.themePick === state.theme));
      chime(idx + 2);
      if (state.viewMode === 'map') syncLeafletRoute();
      scheduleFrame();
    });
  });

  // Onboarding Welcome Popup + Auto-navigating Next/Prev!
  document.getElementById('welcome-start').addEventListener('click', () => {
    document.getElementById('welcome-backdrop').classList.remove('open');
    state.wizardStarted = true;
    state.wizardDismissed = false;
    state.wizardStep = 0;
    renderWizard();
    switchChamber(WIZARD_STEPS[0].chamber);
    if (typeof window.__LIVE_SAVE_WIZARD__ === 'function') window.__LIVE_SAVE_WIZARD__();
  });
  document.getElementById('welcome-skip').addEventListener('click', () => {
    document.getElementById('welcome-backdrop').classList.remove('open');
    state.wizardStarted = true;
    state.wizardDismissed = true;
    renderWizard();
    if (typeof window.__LIVE_SAVE_WIZARD__ === 'function') window.__LIVE_SAVE_WIZARD__();
  });

  document.getElementById('wizard-prev').addEventListener('click', () => {
    state.wizardStep = Math.max(0, state.wizardStep - 1);
    renderWizard();
    switchChamber(WIZARD_STEPS[state.wizardStep].chamber);
    if (typeof window.__LIVE_SAVE_WIZARD__ === 'function') window.__LIVE_SAVE_WIZARD__();
  });
  document.getElementById('wizard-next').addEventListener('click', () => {
    if (state.wizardStep >= WIZARD_STEPS.length - 1) {
      state.wizardDismissed = true;
      renderWizard();
      showToast('引导完成。需要时可从「使用教程」再次打开。');
    } else {
      state.wizardStep += 1;
      renderWizard();
      switchChamber(WIZARD_STEPS[state.wizardStep].chamber);
    }
    if (typeof window.__LIVE_SAVE_WIZARD__ === 'function') window.__LIVE_SAVE_WIZARD__();
  });
  document.getElementById('wizard-dismiss').addEventListener('click', () => {
    state.wizardDismissed = true;
    renderWizard();
    if (typeof window.__LIVE_SAVE_WIZARD__ === 'function') window.__LIVE_SAVE_WIZARD__();
  });

  // Preview-only optional demo loader
  document.getElementById('wizard-demo-btn').addEventListener('click', () => {
    state.demo = true;
    const sampleLL = [
      [31.7484, 117.2518], [31.7498, 117.2518], [31.7506, 117.2526],
      [31.7506, 117.2544], [31.7498, 117.2552], [31.7484, 117.2552],
      [31.7476, 117.2544], [31.7476, 117.2526], [31.7484, 117.2518]
    ];
    state.account.token = 'demo-token';
    renderAccountFields();
    state.tasks = [
      { id: 'task-1', label: '一期田径场', min_km: 1.6, max_km: 5.0, face_required: true },
      { id: 'task-2', label: '二期田径场', min_km: 1.6, max_km: 5.0, face_required: false }
    ];
    state.selectedTaskId = 'task-1';
    state.routes = [{
      route_id: 'demo-r1', task_id: 'task-1', display_name: '已导入路线 01',
      date: '2026-11-28', km: 2.42, pace: "5'05\" /km", cadence: 176, hash: '9F4C2A', latlngs: sampleLL
    }];
    state.planLatLngs = sampleLL;
    state.selectedRouteId = 'demo-r1';
    state.checkpoints = [
      { lat: 31.7498, lng: 117.2518, radius: 35, distance_m: 1.2, ok: true },
      { lat: 31.7506, lng: 117.2544, radius: 35, distance_m: 2.5, ok: true },
      { lat: 31.7484, lng: 117.2552, radius: 35, distance_m: 1.8, ok: true },
      { lat: 31.7476, lng: 117.2526, radius: 35, distance_m: 0.9, ok: true }
    ];
    state.historyRecords = [
      { key: 'h1', date: '2026-11-25 19:15', km: 2.55, task: '一期田径场', duration: '13分02秒', source_task_id: 'task-1' },
      { key: 'h2', date: '2026-11-21 18:40', km: 2.88, task: '二期田径场', duration: '14分35秒', source_task_id: 'task-2' }
    ];
    state.deps = [
      { name: 'requests', ok: true, label: '已就绪', desc: 'HTTP 网络请求' },
      { name: 'gmssl == 3.2.2', ok: true, label: '已就绪', desc: '国密 SM2/SM4 加解密' },
      { name: 'pycryptodome', ok: true, label: '已就绪', desc: '加密支持' },
      { name: 'pillow', ok: true, label: '已就绪', desc: '图像处理' },
      { name: 'opencv-python-headless', ok: true, label: '已就绪', desc: '人脸 YuNet 依赖（可选）' }
    ];
    state.envOk = true;
    document.getElementById('env-py-ver').textContent = 'Python 3.13.17';
    document.getElementById('env-venv-state').textContent = '已就绪';
    document.getElementById('env-venv-state').classList.add('ok');
    renderAll();
    showToast('已载入演示数据（本地运行时始终以真实数据为准）');
  });

  // Guide, Rename, Mismatch modal bindings + ESC shortcut
  document.getElementById('btn-open-guide').addEventListener('click', () => {
    document.getElementById('guide-backdrop').classList.add('open');
    renderGuideModal();
    guideBox.focus({ preventScroll: true });
  });
  document.getElementById('btn-close-guide').addEventListener('click', () => document.getElementById('guide-backdrop').classList.remove('open'));
  document.getElementById('guide-backdrop').addEventListener('click', e => {
    if (e.target.id === 'guide-backdrop') document.getElementById('guide-backdrop').classList.remove('open');
  });
  document.getElementById('btn-reopen-wizard').addEventListener('click', () => {
    state.wizardDismissed = false;
    state.wizardStep = 0;
    renderWizard();
    switchChamber(WIZARD_STEPS[0].chamber);
    document.getElementById('guide-backdrop').classList.remove('open');
    if (typeof window.__LIVE_SAVE_WIZARD__ === 'function') window.__LIVE_SAVE_WIZARD__();
  });

  const captureDialog = document.getElementById('capture-dialog');
  const captureInput = document.getElementById('capture-input');
  const captureStatus = document.getElementById('capture-status');
  const captureFields = {
    'User.token': 'inp-token',
    'User.device_id': 'inp-device-id',
    'User.device_name': 'inp-device-name',
    'User.sys_edition': 'inp-sys-edition',
    'User.sys_version': 'inp-sys-version',
    'Yun.app_edition': 'inp-app-edition'
  };
  document.getElementById('btn-open-capture').addEventListener('click', () => captureDialog.showModal());
  document.getElementById('btn-close-capture').addEventListener('click', () => captureDialog.close());
  captureDialog.addEventListener('close', () => {
    captureInput.value = '';
    captureStatus.textContent = '';
  });
  document.getElementById('capture-form').addEventListener('submit', e => {
    e.preventDefault();
    try {
      const { entries } = window.CaptureParser.parseCapture(captureInput.value);
      const supported = entries.filter(entry => Object.hasOwn(captureFields, entry.section + '.' + entry.key));
      if (!supported.length) throw new Error('未在文本中找到账号表单所需的字段。');
      const conflict = supported.find(entry => entry.values.length !== 1);
      if (conflict) throw new Error(`字段 ${conflict.key} 存在多个不同值，请只粘贴单次请求的内容。`);
      for (const entry of supported) {
        document.getElementById(captureFields[entry.section + '.' + entry.key]).value = entry.values[0];
      }
      captureDialog.close();
      showToast(`已填入 ${supported.length} 项资料，核对后记得保存。`);
    } catch (err) {
      captureStatus.textContent = err.message;
    }
  });

  document.getElementById('rename-cancel').addEventListener('click', () => document.getElementById('rename-backdrop').classList.remove('open'));
  document.getElementById('rename-confirm').addEventListener('click', () => {
    const val = document.getElementById('rename-input').value.trim();
    if (!val || !pendingRenameRouteId) return;
    document.getElementById('rename-backdrop').classList.remove('open');
    if (typeof window.__LIVE_RENAME_ROUTE__ === 'function') {
      window.__LIVE_RENAME_ROUTE__(pendingRenameRouteId, val);
      return;
    }
    const item = state.routes.find(r => r.route_id === pendingRenameRouteId);
    if (item) item.display_name = val;
    renderGallery();
    renderStage();
  });
  document.getElementById('rename-input').addEventListener('keydown', e => {
    if (e.key === 'Enter') document.getElementById('rename-confirm').click();
  });

  document.getElementById('mismatch-cancel').addEventListener('click', () => {
    pendingMismatchAction = null;
    document.getElementById('mismatch-backdrop').classList.remove('open');
  });
  document.getElementById('mismatch-proceed').addEventListener('click', () => {
    const fn = pendingMismatchAction;
    pendingMismatchAction = null;
    document.getElementById('mismatch-backdrop').classList.remove('open');
    if (typeof fn === 'function') fn();
  });

  window.addEventListener('keydown', e => {
    if (e.key === 'Escape' && !document.querySelector('dialog[open]')) {
      document.getElementById('guide-backdrop').classList.remove('open');
      document.getElementById('rename-backdrop').classList.remove('open');
      document.getElementById('mismatch-backdrop').classList.remove('open');
      if (state.chamber === 'stage') closeTerminal();
    }
  });

  // Stage & Form controls
  document.getElementById('select-task').addEventListener('change', e => {
    state.selectedTaskId = e.target.value;
    const list = routesForTask();
    state.selectedRouteId = list[0]?.route_id || '';
    renderStage();
    renderGallery();
    renderAccount();
  });
  document.getElementById('select-route').addEventListener('change', e => {
    if (typeof window.__LIVE_SELECT_ROUTE__ === 'function') {
      window.__LIVE_SELECT_ROUTE__(e.target.value);
    } else {
      state.selectedRouteId = e.target.value;
      renderStage();
      renderGallery();
    }
  });
  document.querySelectorAll('[data-strategy]').forEach(btn => {
    btn.addEventListener('click', () => {
      state.strategy = btn.dataset.strategy;
      document.querySelectorAll('[data-strategy]').forEach(b => b.classList.toggle('active', b.dataset.strategy === state.strategy));
      renderStage();
    });
  });
  document.querySelectorAll('[data-route-profile]').forEach(btn => {
    btn.addEventListener('click', () => {
      const nextId = btn.dataset.routeProfile;
      const spec = state.routeProfiles[nextId];
      if (!spec) return;
      state.routeProfile = nextId;
      if (spec.ui_defaults) {
        state.jitter = Number(spec.ui_defaults.jitter_m ?? state.jitter);
        state.paceJitter = Number(spec.ui_defaults.pace_pct ?? state.paceJitter);
        state.cadenceJitter = Number(spec.ui_defaults.cadence_spm ?? state.cadenceJitter);
        document.getElementById('slider-jitter').value = String(state.jitter);
        document.getElementById('val-jitter').textContent = `${state.jitter.toFixed(1)} m`;
        document.getElementById('slider-pace').value = String(state.paceJitter);
        document.getElementById('val-pace').textContent = `${state.paceJitter.toFixed(1)} %`;
        document.getElementById('slider-cadence').value = String(state.cadenceJitter);
        document.getElementById('val-cadence').textContent = `${state.cadenceJitter} spm`;
      }
      renderStage();
    });
  });
  document.getElementById('inp-dist-min').addEventListener('input', e => { state.distMin = Math.max(0.5, parseFloat(e.target.value) || 1.6); renderStage(); });
  document.getElementById('inp-dist-max').addEventListener('input', e => { state.distMax = Math.max(state.distMin, parseFloat(e.target.value) || 5.0); renderStage(); });
  document.getElementById('slider-jitter').addEventListener('input', e => {
    state.jitter = parseFloat(e.target.value);
    document.getElementById('val-jitter').textContent = `${state.jitter.toFixed(1)} m`;
  });
  document.getElementById('slider-pace').addEventListener('input', e => {
    state.paceJitter = parseFloat(e.target.value);
    document.getElementById('val-pace').textContent = `${state.paceJitter.toFixed(1)} %`;
  });
  document.getElementById('slider-cadence').addEventListener('input', e => {
    state.cadenceJitter = parseInt(e.target.value, 10);
    document.getElementById('val-cadence').textContent = `${state.cadenceJitter} spm`;
  });

  document.getElementById('btn-reshuffle').addEventListener('click', () => {
    state.seed += 1;
    artZoomTarget = 1.0; artPanTargetX = 0; artPanTargetY = 0;
    if (!reducedMotion) ripples.push({ x: W * 0.5, y: H * 0.48, r: 8, a: 0.6 });
    scheduleFrame();
    chime(3);
  });


  // Local JSON import with gentle geographic distance mismatch check (NEVER blocks!)
  document.getElementById('btn-import-local').addEventListener('click', () => {
    document.getElementById('import-json-input').click();
  });
  document.getElementById('import-json-input').addEventListener('change', async e => {
    const files = Array.from(e.target.files || []);
    e.target.value = '';
    if (!files.length) return;

    // Inspect first file for optional gentle geographic mismatch warning
    let mismatchNote = '';
    if (state.checkpoints.length && Number.isFinite(state.checkpoints[0].lat)) {
      try {
        const parsed = JSON.parse(await files[0].text());
        const pts = parsed?.data?.pointsList || [];
        const firstLL = pts.length ? toLatLng(pts[0].point) : null;
        if (firstLL) {
          const dist = haversineM(firstLL, [state.checkpoints[0].lat, state.checkpoints[0].lng]);
          if (dist > 1500) {
            mismatchNote = `检测到「${files[0].name}」起点距离当前任务「${currentTask()?.label || ''}」打卡点约 ${(dist / 1000).toFixed(1)} 公里，可能不在同一场地。如果仍要使用，点击「仍要导入」即可。`;
          }
        }
      } catch (_) {}
    }

    const doImportFiles = async () => {
      if (typeof window.__LIVE_IMPORT_FILES__ === 'function') {
        window.__LIVE_IMPORT_FILES__(files);
        return;
      }
      for (const f of files) {
        try {
          const parsed = JSON.parse(await f.text());
          const pts = (parsed?.data?.pointsList || []).map(p => toLatLng(p.point)).filter(Boolean);
          state.routes.unshift({
            route_id: 'local-' + Date.now(),
            task_id: state.selectedTaskId,
            display_name: f.name.replace(/\.json$/i, ''),
            date: new Date().toISOString().slice(0, 10),
            km: Number(parsed?.data?.recordMileage || 2.4),
            latlngs: pts.length >= 2 ? pts : undefined
          });
        } catch (_) {
          showToast(`${f.name} 不是有效的 JSON 文件`);
        }
      }
      state.selectedRouteId = state.routes[0]?.route_id || '';
      if (state.routes[0]?.latlngs) state.planLatLngs = state.routes[0].latlngs;
      renderGallery();
      renderStage();
      showToast(`已导入 ${files.length} 个路线文件`);
    };

    if (mismatchNote) askMismatchConfirm(mismatchNote, doImportFiles);
    else doImportFiles();
  });

  // Fallback preview handlers
  document.getElementById('btn-sync-tasks-home').addEventListener('click', () => showToast('请先在「账号与学校」保存资料后再读取任务'));
  document.getElementById('btn-refresh-tasks-gallery').addEventListener('click', () => showToast('请先在「账号与学校」保存资料后再刷新任务'));
  document.getElementById('btn-refresh-route').addEventListener('click', () => showToast(state.routes.length ? '路线预览已更新' : '当前任务还没有路线，请先到「路线管理」导入'));
  document.getElementById('btn-refresh-cp').addEventListener('click', () => showToast(state.selectedTaskId ? '打卡点已更新' : '请先读取并选择跑步任务'));
  document.getElementById('btn-save-run-cfg').addEventListener('click', () => showToast('微调参数已保存'));
  document.getElementById('btn-export-plan').addEventListener('click', () => showToast(currentRoute() ? '路线文件已保存' : '暂无可保存的路线'));
  document.getElementById('btn-launch').addEventListener('click', () => {
    if (!currentRoute()) { showToast('请先选择任务并导入路线后再运行'); return; }
    state.running = !state.running;
    renderStage();
  });
  document.getElementById('btn-dry').addEventListener('click', () => {
    if (!currentRoute()) { showToast('请先选择任务并导入路线后再检查'); return; }
    window.__OPEN_TERMINAL__?.();
    appendTerminal('[离线检查] 路线预览与打卡点校验通过。\n');
  });
  document.getElementById('btn-load-history').addEventListener('click', () => showToast('本地运行时会拉取账号历史学期与记录'));
  document.getElementById('btn-fetch-records').addEventListener('click', () => showToast('请先点击「读取历史记录」获取学期'));
  document.getElementById('btn-undo-delete').addEventListener('click', () => {
    if (!state.deletedCache) return;
    state.routes.unshift(state.deletedCache);
    state.deletedCache = null;
    document.getElementById('btn-undo-delete').style.display = 'none';
    renderGallery();
    renderStage();
  });
  document.getElementById('btn-save-account').addEventListener('click', () => {
    state.school.school_name = document.getElementById('inp-school-name').value.trim();
    renderStage();
    showToast('账号与学校配置已保存');
  });
  document.getElementById('btn-password-login').addEventListener('click', () => showToast('本地运行时将调用账密登录接口获取 Token'));
  document.getElementById('chk-use-face').addEventListener('change', e => { state.face.use_face = e.target.checked; });
  document.getElementById('chk-face-mirror').addEventListener('change', e => {
    state.face.face_mirror = e.target.checked;
    document.getElementById('face-reticle').classList.toggle('mirrored', e.target.checked);
  });
  function loadPhotoPreview(file) {
    if (!file) return;
    state.selectedPhotoFile = file;
    const url = URL.createObjectURL(file);
    const reticle = document.getElementById('face-reticle');
    const ph = document.getElementById('darkroom-placeholder');
    ph.hidden = true;
    let img = reticle.querySelector('img');
    if (!img) { img = document.createElement('img'); reticle.prepend(img); }
    if (img.src.startsWith('blob:')) URL.revokeObjectURL(img.src);
    img.alt = '本地图片预览';
    img.src = url;
    document.getElementById('reticle-label').textContent = file.name.slice(0, 22);
    const pill = document.getElementById('photo-dropzone-file');
    if (pill) { pill.textContent = '已选择：' + file.name; pill.classList.add('has-file'); }
  }
  const photoInput = document.getElementById('photo-file-input');
  const photoDrop = document.getElementById('photo-dropzone');
  photoDrop.addEventListener('click', () => photoInput.click());
  photoDrop.addEventListener('keydown', e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); photoInput.click(); } });
  photoDrop.addEventListener('dragover', e => { e.preventDefault(); photoDrop.classList.add('dragover'); });
  photoDrop.addEventListener('dragleave', () => photoDrop.classList.remove('dragover'));
  photoDrop.addEventListener('drop', e => {
    e.preventDefault();
    photoDrop.classList.remove('dragover');
    const f = e.dataTransfer?.files?.[0];
    if (f) loadPhotoPreview(f);
  });
  photoInput.addEventListener('change', e => loadPhotoPreview(e.target.files?.[0]));
  document.getElementById('btn-prepare-photo').addEventListener('click', () => showToast('本地运行时会在本机生成人脸数据'));
  document.getElementById('btn-save-photo').addEventListener('click', () => showToast('人脸设置已保存'));
  document.querySelectorAll('[data-choose]').forEach(btn => btn.addEventListener('click', () => showToast('本地运行时将打开文件选择窗口')));
  document.getElementById('btn-check-env').addEventListener('click', () => showToast('本地运行时将检查 Python 与组件状态'));
  document.getElementById('btn-install-core').addEventListener('click', () => showToast('本地运行时将安装核心依赖'));
  document.getElementById('btn-install-photo').addEventListener('click', () => showToast('本地运行时将安装照片组件'));
  document.getElementById('btn-shutdown').addEventListener('click', () => showToast('本地运行时将安全退出程序'));



  // Choreographed Dockable + Detachable Draggable Terminal Controller
  const terminalEl = document.getElementById('ink-terminal');
  const terminalToggle = document.getElementById('terminal-toggle');
  const dockSlot = document.getElementById('terminal-dock-slot');
  const popoutBtn = document.getElementById('term-popout');
  const termDragHandle = document.getElementById('term-drag-handle');
  let termOpen = false;
  let termFloating = false;
  let termDrag = null;

  function positionTerminal(left, top) {
    const width = Math.min(560, window.innerWidth - 36);
    const height = Math.min(390, window.innerHeight - 104);
    terminalEl.style.left = Math.max(12, Math.min(window.innerWidth - width - 12, left)) + 'px';
    terminalEl.style.top = Math.max(12, Math.min(window.innerHeight - height - 12, top)) + 'px';
  }

  function syncTerminalUI() {
    const isHome = state.chamber === 'stage';
    const visible = isHome && termOpen;
    terminalToggle.hidden = !isHome;
    terminalToggle.setAttribute('aria-expanded', String(visible));
    terminalEl.inert = !visible;
    if (!visible) {
      termDrag = null;
      dockSlot.classList.remove('docked-open');
      document.getElementById('ritual-column')?.classList.remove('has-docked-term');
      terminalEl.classList.add('hidden-float');
      return;
    }
    if (termFloating) {
      dockSlot.classList.remove('docked-open');
      document.getElementById('ritual-column')?.classList.remove('has-docked-term');
      if (terminalEl.parentElement !== document.body) {
        document.body.append(terminalEl);
      }
      terminalEl.classList.add('floating');
      terminalEl.classList.remove('hidden-float');
      if (!terminalEl.style.left) {
        const width = Math.min(560, window.innerWidth - 36);
        positionTerminal(Math.round((window.innerWidth - width) / 2), Math.round((window.innerHeight - 390) / 2));
      }
      popoutBtn.textContent = '放回右下';
    } else {
      terminalEl.classList.remove('floating', 'hidden-float');
      terminalEl.style.left = '';
      terminalEl.style.top = '';
      if (terminalEl.parentElement !== dockSlot) {
        dockSlot.append(terminalEl);
      }
      // Next frame so CSS transition expands smoothly and pushes right cards up!
      requestAnimationFrame(() => {
        if (state.chamber !== 'stage' || !termOpen || termFloating) return;
        dockSlot.classList.add('docked-open');
        document.getElementById('ritual-column')?.classList.add('has-docked-term');
      });
      popoutBtn.textContent = '弹出放大';
    }
    followTerminal = true;
    pinTerminalOutput();
  }

  function openTerminal() {
    if (state.chamber !== 'stage') return;
    termOpen = true;
    syncTerminalUI();
  }
  function closeTerminal() {
    termOpen = false;
    syncTerminalUI();
  }
  window.__OPEN_TERMINAL__ = openTerminal;

  terminalToggle.addEventListener('click', () => {
    termOpen = !termOpen;
    syncTerminalUI();
  });
  document.getElementById('term-close').addEventListener('click', closeTerminal);
  document.getElementById('term-clear').addEventListener('click', () => {
    terminalBody.textContent = '';
    followTerminal = true;
  });

  popoutBtn.addEventListener('click', e => {
    e.stopPropagation();
    if (state.chamber !== 'stage') return;
    termFloating = !termFloating;
    syncTerminalUI();
  });

  // Drag terminal header to smoothly detach/reposition!
  termDragHandle.addEventListener('pointerdown', e => {
    if (e.target.closest('button')) return;
    const rect = terminalEl.getBoundingClientRect();
    if (!termFloating) {
      termFloating = true;
      positionTerminal(rect.left - 180, rect.top - 120);
      syncTerminalUI();
    }
    const r2 = terminalEl.getBoundingClientRect();
    termDrag = { startX: e.clientX, startY: e.clientY, origL: r2.left, origT: r2.top };
  });
  window.addEventListener('pointermove', e => {
    if (!termDrag) return;
    positionTerminal(termDrag.origL + e.clientX - termDrag.startX, termDrag.origT + e.clientY - termDrag.startY);
  });
  window.addEventListener('pointerup', () => { termDrag = null; });
  window.addEventListener('pointercancel', () => { termDrag = null; });
  window.addEventListener('resize', () => {
    if (termFloating && termOpen) {
      positionTerminal(parseFloat(terminalEl.style.left), parseFloat(terminalEl.style.top));
    }
  });
  document.getElementById('term-stop').addEventListener('click', () => showToast('当前没有正在运行的任务'));
  document.getElementById('term-form').addEventListener('submit', e => {
    e.preventDefault();
    const inp = document.getElementById('term-input');
    const cmd = inp.value.trim();
    if (!cmd) return;
    inp.value = '';
    appendTerminal(`PS Yun> ${cmd}\n`);
  });

  function renderAll() {
    renderWizard();
    renderStage();
    renderGallery();
    renderAccount();
    renderAtelier();
    scheduleFrame();
  }

  window.__YUNTRAIL_ATELIER__ = {
    state, toLatLng, renderAll, renderAccountFields, renderAtelier, renderStage, renderGallery, renderRuntime, renderGuideModal, showToast, appendTerminal, switchChamber, syncRunProgress
  };

  renderAll();
  syncTerminalUI();
})();

// ============================================================
// Full Live Backend Bridge for launcher/server.py
// ============================================================
(function initLiveBridge() {
  if (window.location.protocol === 'file:') return;
  const hook = window.__YUNTRAIL_ATELIER__;
  if (!hook) return;
  const { state, toLatLng, renderAll, renderAccountFields, renderAtelier, renderStage, renderGallery, renderRuntime,
    renderGuideModal, showToast, appendTerminal, switchChamber, syncRunProgress } = hook;

  let B = null;
  let accountConfigRequest = null;
  let accountConfigLoaded = false;
  let welcomeChecked = false;
  let actionPending = false;
  let installAnnouncement = '';

  async function api(path, data, method) {
    const body = data === undefined ? undefined : JSON.stringify(data);
    const res = await fetch(path, {
      method: method || (data === undefined ? 'GET' : 'POST'),
      headers: {
        ...(data === undefined ? {} : { 'Content-Type': 'application/json' }),
      },
      body,
      cache: 'no-store',
      credentials: 'same-origin',
    });
    return readApiResponse(res);
  }

  async function readApiResponse(res) {
    let payload = {};
    try { payload = await res.json(); } catch (_) { payload = { error: 'HTTP ' + res.status }; }
    if (res.status === 401) {
      window.location.assign('/login');
      const error = new Error(payload.error || '工作台登录已失效，正在返回登录页。');
      error.status = 401;
      throw error;
    }
    if (!res.ok) {
      const error = new Error(payload.error || ('HTTP ' + res.status));
      error.status = res.status;
      error.kind = payload.error_kind;
      throw error;
    }
    return payload;
  }

  function extractPlanLatLngs(plan) {
    const rawPts = plan?.prepared?.points || plan?.original?.points || plan?.points || plan?.preview?.points || [];
    return rawPts.map(toLatLng).filter(Boolean);
  }
  function extractOriginalLatLngs(plan) {
    const rawPts = plan?.original?.points || [];
    return rawPts.map(toLatLng).filter(Boolean);
  }

  function extractCheckpoints(data) {
    const taskObj = data?.route_plan?.checkpoint?.task || data?.checkpoints?.task || null;
    const taskPts = Array.isArray(taskObj?.points) ? taskObj.points.map(toLatLng) : [];
    const radius = taskObj?.radius_m || null;
    const valPts = data?.route_plan?.checkpoint?.validation?.point_results;

    if (Array.isArray(valPts) && valPts.length) {
      return valPts.map((p, idx) => {
        const ll = taskPts[p.index ?? idx] || taskPts[idx] || null;
        return {
          radius,
          distance_m: p.distance_m,
          ok: Boolean(p.ok ?? p.passed),
          lat: ll ? ll[0] : NaN,
          lng: ll ? ll[1] : NaN
        };
      });
    }
    if (taskPts.length) {
      return taskPts.map(ll => ({
        radius,
        distance_m: null,
        ok: false,
        lat: ll ? ll[0] : NaN,
        lng: ll ? ll[1] : NaN
      }));
    }
    return [];
  }

  function formatPace(val) {
    const n = Number(val);
    if (!Number.isFinite(n) || n <= 0) return '';
    const seconds = Math.round(n * 60);
    const mins = Math.floor(seconds / 60);
    const secs = seconds % 60;
    return `${mins}'${String(secs).padStart(2, '0')}" /km`;
  }
  function formatDuration(sec) {
    const n = Math.round(Number(sec));
    if (!Number.isFinite(n) || n <= 0) return '';
    const m = Math.floor(n / 60);
    const s = n % 60;
    return `${m}分${String(s).padStart(2, '0')}秒`;
  }

  function applyEnvironment(env) {
    if (!env) return;
    state.envOk = Boolean(env.ok);
    const verEl = document.getElementById('env-py-ver');
    const stEl = document.getElementById('env-venv-state');
    if (verEl) {
      verEl.textContent = env.python_version ? ('Python ' + env.python_version) : '未检测到';
      verEl.classList.toggle('ok', Boolean(env.python_version));
    }
    if (stEl) {
      stEl.textContent = env.ok ? '已就绪' : '缺少组件';
      stEl.classList.toggle('ok', Boolean(env.ok));
    }
    const phEl = document.getElementById('env-photo-state');
    if (phEl) {
      phEl.textContent = env.photo_ready ? '已就绪' : '未安装（可选）';
      phEl.classList.toggle('ok', Boolean(env.photo_ready));
    }
    if (env.interpreter) document.getElementById('inp-interpreter').value = env.interpreter;

    // Correctly read env.packages returned by environment_service.py!
    const pkgs = Array.isArray(env.packages) ? env.packages : [];
    state.deps = pkgs.map(pkg => ({
      name: pkg.name || pkg.id,
      ok: Boolean(pkg.installed),
      label: pkg.installed ? '已安装' : (pkg.required ? '缺失（必需）' : '未安装（可选）'),
      desc: pkg.explanation || (pkg.group === 'photo' ? '人脸照片处理可选组件' : '核心运行依赖')
    }));
    renderAtelier();
    renderStage();
  }

  function applyRuntime(data) {
    state.runtime = { running: Boolean(data.running), kind: data.kind || 'idle', status: data.status || '就绪',
                      install: data.install, progress: data.progress || null };
    state.running = Boolean(data.running) && data.kind === 'managed' && !data.dry_run;
    syncRunProgress(data);
    renderRuntime();
    const install = data.install;
    if (install?.install_id) {
      const status = document.getElementById('env-install-status');
      status.hidden = false;
      status.textContent = [install.message, install.running && install.last_output].filter(Boolean).join('\n');
    }
  }

  function applyBootstrap(data, changed = '') {
    const initial = B === null;
    state.demo = false;
    if (!initial && B.account_revision !== data.account_revision) historyView.invalidate();
    B = data;
    state.routeError = data.route_error || '';
    const cfg = data.config_sections || {};
    const yun = cfg.Yun || {};
    const run = cfg.Run || {};
    const set = data.settings || {};

    state.school.school_name = yun.school_name || '';
    if (initial || changed === 'photo' || changed === 'restored') state.face = {
      use_face: Boolean(set.use_face),
      face_mirror: Boolean(set.face_mirror),
      face_photo: set.face_photo || '',
      face_detection: set.face_detection || ''
    };
    if (Array.isArray(data.route_profiles)) {
      data.route_profiles.forEach(item => {
        if (item?.id) state.routeProfiles[item.id] = item;
      });
    }
    if (initial || changed === 'run') {
      state.strategy = set.route_strategy || 'original';
      state.routeProfile = state.routeProfiles[set.route_profile] ? set.route_profile : 'conservative';
      state.distMin = Number(set.distance_min_km ?? 1.6);
      state.distMax = Number(set.distance_max_km ?? 5.0);
      state.jitter = Number(run.table_position_jitter_m ?? 0);
      state.paceJitter = Number(run.table_duration_jitter_ratio ?? 0) * 100;
      state.cadenceJitter = Number(run.table_cadence_jitter_spm ?? 0);
    }
    applyRuntime(data);

    if (data.ui_state && data.ui_state.onboarding) {
      state.wizardStep = Number(data.ui_state.onboarding.step || 0);
      state.wizardDismissed = Boolean(data.ui_state.onboarding.dismissed);
      state.wizardStarted = Boolean(data.ui_state.onboarding.started);
      // First-time launch popup so user never misses onboarding!
      if (!welcomeChecked && !state.wizardStarted && !state.wizardDismissed) {
        welcomeChecked = true;
        document.getElementById('welcome-backdrop').classList.add('open');
      }
    }

    state.tasks = Array.isArray(data.tasks) ? data.tasks : [];
    state.selectedTaskId = data.selected_task_id || '';
    state.selectionStatus = data.selection_status || 'unknown';

    const plan = data.route_plan || null;
    const prep = plan?.prepared || plan?.original || null;
    state.planLatLngs = extractPlanLatLngs(plan);
    state.originalLatLngs = extractOriginalLatLngs(plan);
    state.planMeta = prep ? {
      id: plan.id,
      km: Number(prep.distance_km || 0),
      pace: formatPace(prep.pace),
      paceSec: Number(prep.pace) * 60,
      cadence: prep.cadence ? Math.round(Number(prep.cadence)) : '',
      duration: formatDuration(prep.duration),
      durationSec: Number(prep.duration || 0),
      hash: (plan.sha256 || plan.id || '').slice(0, 6).toUpperCase(),
      source_name: plan.source_name || '',
      source_route_id: plan.source_route_id || ''
    } : null;

    state.routes = Array.isArray(data.routes) ? data.routes.map(r => {
      const isPlan = plan?.source_route_id === r.route_id;
      return {
        route_id: r.route_id,
        task_id: state.selectedTaskId,
        display_name: r.display_name || r.name || r.route_id,
        date: (r.provenance && r.provenance.date) || r.date || '',
        km: Number((isPlan && prep ? prep.distance_km : r.distance_km) || 0),
        pace: (isPlan && prep) ? formatPace(prep.pace) : (r.pace ? formatPace(r.pace) : ''),
        cadence: (isPlan && prep && prep.cadence) ? Math.round(Number(prep.cadence)) : (r.cadence || ''),
        duration: formatDuration((isPlan && prep) ? prep.duration : r.duration),
        hash: ((isPlan ? plan.sha256 : r.sha256) || r.route_id || '').slice(0, 6).toUpperCase(),
        latlngs: (isPlan && state.planLatLngs.length >= 2)
          ? state.planLatLngs
          : (Array.isArray(r.preview_points) && r.preview_points.length >= 2 ? r.preview_points.map(toLatLng).filter(Boolean) : undefined)
      };
    }) : [];
    state.selectedRouteId = set.selected_route_id || '';
    state.checkpoints = extractCheckpoints(data);
    state.checkpointsRead = Boolean(plan?.checkpoint?.task || data.checkpoints?.task);
    state.readiness = { ...data.readiness, checkpointOk: Boolean(plan?.checkpoint?.validation?.ok) };

    document.getElementById('slider-jitter').value = String(state.jitter);
    document.getElementById('val-jitter').textContent = `${state.jitter.toFixed(1)} m`;
    document.getElementById('slider-pace').value = String(state.paceJitter);
    document.getElementById('val-pace').textContent = `${state.paceJitter.toFixed(1)} %`;
    document.getElementById('slider-cadence').value = String(state.cadenceJitter);
    document.getElementById('val-cadence').textContent = `${state.cadenceJitter} spm`;
    document.getElementById('inp-dist-min').value = String(state.distMin);
    document.getElementById('inp-dist-max').value = String(state.distMax);
    if (initial || changed === 'photo' || changed === 'restored') {
      document.getElementById('chk-use-face').checked = state.face.use_face;
      document.getElementById('chk-face-mirror').checked = state.face.face_mirror;
      document.getElementById('inp-face-photo').value = state.face.face_photo;
      document.getElementById('inp-face-det').value = state.face.face_detection;
    }
    if (initial && set.interpreter) document.getElementById('inp-interpreter').value = set.interpreter;
    document.getElementById('btn-undo-delete').style.display =
      (data.delete_operations && data.delete_operations.length) ? 'inline-flex' : 'none';

    renderAll();
    if (data.command_preview && Array.isArray(data.command_preview.command)) {
      document.getElementById('cmd-preview').textContent = data.command_preview.command.join(' ');
    }
    if (state.chamber === 'account' && changed !== 'account' && !accountConfigLoaded) window.__LIVE_LOAD_ACCOUNT_CONFIG__?.();
  }

  function field(id) {
    return document.getElementById(id).value.trim();
  }

  async function loadAccountConfig(force = false) {
    if (!B) return;
    if (accountConfigRequest) {
      const pending = accountConfigRequest;
      await pending;
      if (!force) return;
      return loadAccountConfig(true);
    }
    const request = (async () => {
      const result = await api('/api/account/config', undefined, 'GET');
      if (B.account_revision != null && B.account_revision !== result.account_revision) historyView.invalidate();
      B = { ...B, revision: result.revision, account_revision: result.account_revision };
      const dirtyValues = {};
      if (!force) {
        for (const id of Object.keys(state.accountDirtyFields)) dirtyValues[id] = document.getElementById(id).value;
      }
      const sections = result.config_sections || {};
      state.school = { ...state.school, ...(sections.Yun || {}) };
      state.account = { ...state.account, ...(sections.User || {}) };
      state.accountDirtyFields = Object.fromEntries(Object.keys(dirtyValues).map(id => [id, true]));
      state.accountFormDirty = Object.keys(dirtyValues).length > 0;
      accountConfigLoaded = true;
      renderAccountFields();
      for (const [id, value] of Object.entries(dirtyValues)) document.getElementById(id).value = value;
      renderAll();
      return result;
    })();
    accountConfigRequest = request.finally(() => {
      if (accountConfigRequest === tracked) accountConfigRequest = null;
    });
    const tracked = accountConfigRequest;
    return tracked;
  }
  window.__LIVE_LOAD_ACCOUNT_CONFIG__ = () => loadAccountConfig().catch(error => showToast(`账号资料读取失败：${error.message || error}`));
  for (const id of ['inp-token', 'inp-device-id', 'inp-device-name', 'inp-sys-edition', 'inp-sys-version',
    'inp-school-name', 'inp-school-id', 'inp-school-host', 'inp-yun-host', 'inp-app-edition']) {
    document.getElementById(id).addEventListener('input', () => {
      state.accountDirtyFields[id] = true;
      state.accountFormDirty = true;
    });
  }

  function runDraft() {
    const settings = {
      route_strategy: state.strategy,
      route_profile: state.routeProfile,
      distance_min_km: state.distMin,
      distance_max_km: state.distMax
    };
    const run = {
      table_position_jitter_m: state.jitter,
      table_duration_jitter_ratio: Number((state.paceJitter / 100).toFixed(4)),
      table_cadence_jitter_spm: state.cadenceJitter
    };
    return { settings, run };
  }

  async function saveSection(section, changes = {}) {
    const settings = { ...B.settings };
    const updates = {};
    if (section === 'run') {
      const draft = runDraft();
      Object.assign(settings, draft.settings);
      updates.Run = draft.run;
    } else if (section === 'account') {
      updates.Yun = {
        school_name: field('inp-school-name'),
        school_id: field('inp-school-id'),
        school_host: field('inp-school-host'),
        yun_host: field('inp-yun-host'),
        app_edition: field('inp-app-edition')
      };
      updates.User = {
        token: field('inp-token'),
        device_id: field('inp-device-id'),
        device_name: field('inp-device-name'),
        sys_edition: field('inp-sys-edition'),
        sys_version: field('inp-sys-version')
      };
    } else if (section === 'photo') {
      Object.assign(settings, {
        use_face: state.face.use_face,
        face_mirror: state.face.face_mirror,
        face_photo: field('inp-face-photo'),
        face_detection: field('inp-face-det'),
        ...changes
      });
    } else {
      Object.assign(settings, changes);
    }
    if (section === 'account' && !accountConfigLoaded) {
      throw new Error('工作台还没读到账户配置，请稍后再保存。');
    }
    const saved = await api('/api/save', { settings, config_updates: updates, revision: B.revision });
    applyBootstrap(saved, section);
    if (section === 'account') await loadAccountConfig(true);
  }

  async function prepareCurrentRoute() {
    const res = await api('/api/route/prepare', {});
    applyBootstrap({ ...B, route_plan: res.plan });
  }

  async function runAction(handler) {
    if (!B) { showToast('尚未连接本地工作台，请刷新页面重试。'); return; }
    if (actionPending) { showToast('上一步还在处理，请稍候。'); return; }
    actionPending = true;
    try {
      await handler();
    } catch (err) {
      showToast(err.message || String(err));
    } finally {
      actionPending = false;
    }
  }

  function intercept(id, handler, evt = 'click', canInterrupt = null) {
    const el = document.getElementById(id);
    if (!el) return;
    el.addEventListener(evt, e => {
      e.preventDefault();
      e.stopImmediatePropagation();
      if (actionPending && canInterrupt?.()) {
        handler(e).catch(err => showToast(err.message || String(err)));
      } else {
        runAction(() => handler(e));
      }
    }, true);
  }

  window.__LIVE_SAVE_WIZARD__ = () => {
    api('/api/ui-state', { onboarding: { step: state.wizardStep, dismissed: state.wizardDismissed, started: true } }).catch(() => {});
  };
  function selectTask(taskId) {
    return runAction(async () => {
      applyBootstrap(await api('/api/account/select-task', { task_id: taskId }));
      showToast(taskId ? '已选用这项任务。' : '已取消选择。');
    }).then(() => ensureHistoryLoaded(false, true));
  }
  window.__LIVE_SELECT_TASK__ = selectTask;
  window.__LIVE_SELECT_ROUTE__ = async (routeId, returnHome = false) => {
    try {
      await runAction(async () => {
        await saveSection('route', { selected_route_id: routeId });
        await prepareCurrentRoute();
        if (returnHome) switchChamber('stage');
      });
    } finally {
      document.getElementById('select-route').value = state.selectedRouteId;
    }
  };
  window.__LIVE_RENAME_ROUTE__ = (routeId, name) => runAction(async () => {
    applyBootstrap(await api('/api/routes/rename', { task_id: state.selectedTaskId, route_id: routeId, name }));
    showToast('路线已重命名');
  });
  window.__LIVE_DELETE_ROUTE__ = routeId => runAction(async () => {
    applyBootstrap(await api('/api/routes/delete', { task_id: state.selectedTaskId, route_ids: [routeId] }));
    showToast('路线已移除（可撤销）');
  });
  async function importRouteFiles(files) {
    if (!state.selectedTaskId) throw new Error('先在「路线管理」选一项任务，再导入路线。');
    const taskId = state.selectedTaskId;
    const maxBytes = 32 * 1024 * 1024;
    const maxFiles = 30;
    const encoder = new TextEncoder();
    const status = document.getElementById('import-status');
    const failures = [];
    let added = 0;
    let duplicates = 0;
    let batch = [];
    status.hidden = true;
    status.textContent = '';

    const bodySize = entries => encoder.encode(JSON.stringify({ task_id: taskId, files: entries, activate: false })).byteLength;
    const recordResult = result => {
      applyBootstrap(result);
      const imported = result.imported || [];
      added += imported.filter(route => !route.duplicate).length;
      duplicates += imported.filter(route => route.duplicate).length;
      for (const rejected of result.rejected || []) failures.push(`${rejected.name}：${rejected.error}`);
    };
    const submitBatch = async entries => {
      try {
        recordResult(await api('/api/import-routes', { task_id: taskId, files: entries, activate: false }));
      } catch (error) {
        if (error.status === 401) throw error;
        if (entries.length === 1) {
          failures.push(`${entries[0].name}：${error.message || error}`);
          return;
        }
        for (const entry of entries) {
          try {
            recordResult(await api('/api/import-routes', { task_id: taskId, files: [entry], activate: false }));
          } catch (singleError) {
            if (singleError.status === 401) throw singleError;
            failures.push(`${entry.name}：${singleError.message || singleError}`);
          }
        }
      }
    };

    for (const file of files) {
      if (file.size > 8 * 1024 * 1024) {
        failures.push(`${file.name}：文件超过 8 MiB`);
        continue;
      }
      let entry;
      try {
        entry = { name: file.name, content: await file.text() };
      } catch (error) {
        failures.push(`${file.name}：读取失败`);
        continue;
      }
      const singleSize = bodySize([entry]);
      if (singleSize > maxBytes) {
        failures.push(`${file.name}：编码后的请求超过 32 MiB`);
        continue;
      }
      const nextBatch = [...batch, entry];
      if (batch.length && (nextBatch.length > maxFiles || bodySize(nextBatch) > maxBytes)) {
        await submitBatch(batch);
        batch = [];
      }
      batch.push(entry);
    }
    if (batch.length) await submitBatch(batch);

    const lines = [`新增 ${added} 条路线，${duplicates} 条已存在。`];
    if (failures.length) lines.push(`未导入 ${failures.length} 个文件：${failures.join('；')}`);
    status.textContent = lines.join('\n');
    status.hidden = false;
    showToast(failures.length ? `路线导入完成，${added} 条新增，${failures.length} 个文件未导入。` : `路线导入完成，新增 ${added} 条。`);
  }
  window.__LIVE_IMPORT_FILES__ = files => runAction(() => importRouteFiles(files));
  window.__LIVE_IMPORT_HISTORY__ = recordKey => runAction(async () => {
    if (!state.selectedTaskId) throw new Error('先选一项任务，再导入这条记录。');
    applyBootstrap(await api('/api/history/import', {
      session_id: historyView.snapshot.sessionId,
      record_key: recordKey,
      target_task_id: state.selectedTaskId,
      activate: true
    }));
    showToast('历史路线已导入至当前任务');
  });

  document.querySelectorAll('[data-theme-pick]').forEach(btn => {
    btn.addEventListener('click', () => api('/api/ui-state', { theme: btn.dataset.themePick }).catch(() => {}));
  });
  document.querySelectorAll('[data-choose]').forEach(btn => {
    btn.addEventListener('click', e => {
      e.stopImmediatePropagation();
      api('/api/choose', { kind: btn.dataset.choose }).then(r => {
        if (r.path) document.getElementById(btn.dataset.target).value = r.path;
      }).catch(err => showToast(err.message));
    }, true);
  });

  async function refreshTaskList() {
    applyBootstrap(await api('/api/account/tasks', {}));
    return state.tasks.length ? `已读取 ${state.tasks.length} 项任务。` : '当前账号暂无可选任务。';
  }

  intercept('btn-save-account', async () => {
    await saveSection('account');
    if (B.readiness.account) {
      try {
        showToast('账号资料已保存，' + await refreshTaskList());
        return;
      } catch (err) {
        showToast('账号资料已保存，任务列表读取失败：' + (err.message || err));
        return;
      }
    }
    showToast('资料已保存。填齐五项账号资料后即可读取任务。');
  });
  intercept('btn-save-run-cfg', async () => {
    await saveSection('run');
    if (state.routes.length) {
      await prepareCurrentRoute();
      showToast('微调参数已保存，路线预览已更新。');
    } else {
      showToast('微调参数已保存');
    }
  });
  intercept('btn-save-photo', async () => {
    await saveSection('photo');
    showToast('人脸设置已保存');
  });

  function chooseFace(result) {
    const dialog = document.getElementById('photo-face-dialog');
    const select = document.getElementById('photo-face-index');
    const preview = document.getElementById('photo-face-preview');
    preview.src = result.source_preview.data_url;
    select.replaceChildren(new Option('请选择编号', ''), ...result.faces.map(face =>
      new Option(`人脸 ${face.index + 1}`, String(face.index))));
    dialog.returnValue = '';
    dialog.showModal();
    return new Promise(resolve => {
      dialog.addEventListener('close', () => {
        preview.removeAttribute('src');
        resolve(dialog.returnValue === 'select' ? Number(select.value) : null);
      }, { once: true });
    });
  }

  intercept('btn-prepare-photo', async () => {
    const file = state.selectedPhotoFile;
    const path = field('inp-face-photo');
    if (!file && !path) throw new Error('请先选择一张照片，也可以直接拖入或粘贴文件路径。');
    if (file?.size > 20 * 1024 * 1024) throw new Error('请选择 20 MB 以内的照片');
    const lbl = document.getElementById('reticle-label');
    lbl.textContent = '正在检查照片…';
    let generated = false;
    try {
      const body = file ? await new Promise((resolve, reject) => {
        const reader = new FileReader();
        reader.onload = () => resolve({ file: { name: file.name, base64: String(reader.result).split(',')[1] } });
        reader.onerror = () => reject(new Error('读取本地照片失败'));
        reader.readAsDataURL(file);
      }) : { path };
      let result = await api('/api/photo/prepare', body);
      if (result.needs_selection) {
        const faceIndex = await chooseFace(result);
        if (faceIndex === null) { lbl.textContent = '已取消人脸选择'; return; }
        result = await api('/api/photo/prepare', { source_id: result.source_id, face_index: faceIndex });
      }
      if (!result.ok) throw new Error(result.reason || '人脸检测失败');
      generated = true;
      document.getElementById('inp-face-photo').value = result.photo_path;
      document.getElementById('inp-face-det').value = result.detection_path;
      state.face.use_face = true;
      document.getElementById('chk-use-face').checked = true;
      const reticle = document.getElementById('face-reticle');
      let img = reticle.querySelector('img');
      if (!img) {
        img = document.createElement('img');
        reticle.prepend(img);
      }
      document.getElementById('darkroom-placeholder').hidden = true;
      if (img.src.startsWith('blob:')) URL.revokeObjectURL(img.src);
      img.alt = '人脸检测标注预览';
      img.src = result.annotation_data_url;
      await saveSection('photo', { face_video: '' });
      lbl.textContent = '检测完成 · 已保存';
      showToast('照片和识别数据已生成并保存。');
    } catch (err) {
      lbl.textContent = generated ? '检测完成 · 配置尚未保存' : '检测未通过';
      throw err;
    }
  });


  intercept('btn-sync-tasks-home', async () => showToast(await refreshTaskList()));
  intercept('btn-refresh-tasks-gallery', async () => showToast(await refreshTaskList()));
  const taskSelect = document.getElementById('select-task');
  taskSelect.addEventListener('change', async e => {
    e.stopImmediatePropagation();
    await selectTask(e.target.value);
    taskSelect.value = state.selectedTaskId;
  }, true);

  intercept('btn-refresh-route', async () => {
    await saveSection('run');
    await prepareCurrentRoute();
    const prof = state.routeProfiles[state.routeProfile] || state.routeProfiles.conservative;
    showToast(`路线预览已更新（${prof.label}）。`);
  });

  intercept('btn-refresh-cp', async () => {
    const res = await api('/api/checkpoints/refresh', { route_plan_id: B?.route_plan?.id });
    if (res.plan) B.route_plan = res.plan;
    if (res.checkpoints) B.checkpoints = res.checkpoints;
    applyBootstrap(B);
    if (res.checkpoints?.fetch_error) throw new Error(res.checkpoints.fetch_error);
    showToast(state.checkpoints.length ? `已读取 ${state.checkpoints.length} 个打卡点。` : '当前任务暂无需要显示的打卡点。');
  });

  intercept('btn-export-plan', async () => {
    if (!B?.route_plan?.id) throw new Error('请先点击「刷新路线」生成预览');
    const data = await api('/api/route-plan/export?id=' + encodeURIComponent(B.route_plan.id));
    const blob = new Blob([JSON.stringify(data, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url; a.download = `route_${B.route_plan.id}.json`;
    document.body.append(a); a.click(); a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 500);
  });

  async function startManaged(dry) {
    const draft = runDraft();
    if (Object.entries(draft.settings).some(([key, value]) => value !== B.settings[key]) ||
        Object.entries(draft.run).some(([key, value]) => value !== Number(B.config_sections.Run[key] ?? 0))) {
      throw new Error('路线设置有改动，请点击「刷新路线」更新预览后再试。');
    }
    if (!B.route_plan?.id) throw new Error('请先点击「刷新路线」生成路线预览。');
    window.__OPEN_TERMINAL__?.();
    applyRuntime(await api('/api/run', {
      route_plan_id: B.route_plan.id, dry_run: dry,
      checkpoint_fingerprint: B.route_plan.checkpoint?.task?.fingerprint,
    }));
    showToast(dry ? '离线检查已开始，可在运行终端查看结果。' : '任务已启动。');
  }

  intercept('btn-launch', async () => {
    if (state.runtime.kind === 'managed') {
      applyRuntime(await api('/api/stop', {}));
      showToast('已发送停止指令');
    } else {
      await startManaged(false);
    }
  }, 'click', () => state.runtime.kind === 'managed');
  intercept('btn-dry', () => startManaged(true));

  intercept('btn-password-login', async () => {
    const password = document.getElementById('inp-login-pass');
    if (!document.getElementById('chk-login-ack').checked || !field('inp-login-user') || !password.value) {
      throw new Error('请填写学号和密码，并确认账密登录可能影响手机端会话');
    }
    try {
      applyBootstrap(await api('/api/auth/login', {
        username: field('inp-login-user'), password: password.value, acknowledged: true
      }), 'account');
      await loadAccountConfig(true);
      showToast('登录成功，Token 已自动写入');
    } finally {
      password.value = '';
    }
  });

  intercept('btn-panel-change-password', async () => {
    const current = document.getElementById('panel-current-password');
    const next = document.getElementById('panel-new-password');
    const confirm = document.getElementById('panel-confirm-password');
    if (!current.value || !next.value || !confirm.value) throw new Error('请填完整工作台密码。');
    if (next.value !== confirm.value) throw new Error('两次输入的新密码不一致。');
    try {
      await api('/api/panel/password', { current_password: current.value, new_password: next.value });
      window.location.assign('/login?changed=1');
    } finally {
      current.value = '';
      next.value = '';
      confirm.value = '';
    }
  });
  intercept('btn-panel-logout', async () => {
    await api('/api/panel/logout', {});
    window.location.assign('/login');
  });

  function historyRows(records) {
    return (records || []).map(r => ({
      key: r.key,
      date: r.date || '',
      km: Number(r.distance_km || 0),
      task: r.task_name || r.source_task_name || '历史记录',
      source_task_id: r.source_task_id || r.task_id || '',
      duration: formatDuration(r.duration)
    }));
  }

  let renderedTerms = null;
  let renderedRecords = null;
  const historyView = window.HistoryView.create(api, renderHistoryView);

  function renderHistoryView(view) {
    state.historyLoading = view.loading;
    state.historyChecked = view.checked;
    state.historyError = view.error;
    if (view.records !== renderedRecords) {
      renderedRecords = view.records;
      state.historyRecords = historyRows(view.records);
    }
    const select = document.getElementById('select-term');
    if (view.terms !== renderedTerms) {
      renderedTerms = view.terms;
      select.replaceChildren(...view.terms.map(term => new Option(term.label || term.key, term.key)));
      if (!view.terms.length) select.append(new Option(view.checked ? '没有可选学期' : '还没读取学期', ''));
    }
    if (!view.loading || view.selected) select.value = view.selected;
    renderGallery();
    renderRuntime();
  }

  async function ensureHistoryLoaded(force = false, explicit = false) {
    if (!B?.readiness?.account || state.runtime.running || state.runtime.install?.running) return;
    if (!force && (actionPending || (!explicit && state.chamber !== 'gallery'))) return;
    const loaded = await historyView.refresh(force);
    if (force && loaded) showToast(`查询到 ${historyView.snapshot.records.length} 条历史记录`);
    if (force && historyView.snapshot.error) showToast(historyView.snapshot.error);
  }

  window.__LIVE_LOAD_HISTORY__ = () => ensureHistoryLoaded(false, true);
  intercept('btn-load-history', () => ensureHistoryLoaded(true));
  async function querySelectedTerm() {
    if (!B?.readiness?.account || state.runtime.running || state.runtime.install?.running) return;
    const loaded = await historyView.select(document.getElementById('select-term').value);
    if (loaded) showToast(`查询到 ${historyView.snapshot.records.length} 条历史记录`);
    else if (historyView.snapshot.error) showToast(historyView.snapshot.error);
  }
  intercept('btn-fetch-records', querySelectedTerm);
  intercept('select-term', querySelectedTerm, 'change');

  intercept('btn-undo-delete', async () => {
    const op = B?.delete_operations?.[0];
    if (!op) return;
    const res = await api('/api/routes/undo', { task_id: state.selectedTaskId, operation_id: op.operation_id });
    applyBootstrap(res);
    showToast('已恢复删除的路线');
  });

  intercept('btn-check-env', async () => {
    const env = await api('/api/environment/check', { interpreter: field('inp-interpreter') || B.settings.interpreter });
    await saveSection('environment', { interpreter: env.interpreter });
    applyEnvironment(env);
    showToast(env.ok ? '运行环境已就绪。' : '有组件尚未安装，可在本页点击安装。');
  });
  async function installDependencies(group) {
    const result = await api('/api/environment/install', {
      source: field('select-mirror'), interpreter: field('inp-interpreter') || B.settings.interpreter, group
    });
    applyRuntime({ ...state.runtime, install: result.install });
    showToast(result.install.message);
  }
  intercept('btn-install-core', () => installDependencies('core'));
  intercept('btn-install-photo', () => installDependencies('photo'));
  intercept('btn-cancel-install', async () => {
    const install = state.runtime.install;
    if (!install?.install_id || !install.cancellable || install.cancel_requested) return;
    const result = await api('/api/environment/install/cancel', { install_id: install.install_id });
    applyRuntime({ ...state.runtime, install: result.install });
    showToast(result.accepted ? '已请求取消依赖安装。' : '这次安装已不能取消。');
  });
  intercept('btn-enable-terminal', async () => {
    const result = await api('/api/terminal/enable', {});
    state.terminalEnabled = result.enabled === true;
    renderRuntime();
    showToast(state.terminalEnabled ? 'PowerShell 已为本次登录启用。' : '未能启用 PowerShell。');
  });
  intercept('btn-download-diagnostics', async () => {
    const result = await api('/api/diagnostics', undefined, 'GET');
    const blob = new Blob([JSON.stringify(result, null, 2)], { type: 'application/json' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = 'YunTrail_diagnostics.json';
    document.body.append(link);
    link.click();
    link.remove();
    setTimeout(() => URL.revokeObjectURL(url), 500);
    showToast('诊断 JSON 已下载。');
  });
  const localDataPanel = document.getElementById('local-data-panel');
  const backupFile = document.getElementById('backup-file');
  const cleanupChoices = Array.from(localDataPanel.querySelectorAll('.local-data-cleanup input'));
  const restoreButton = document.getElementById('btn-backup-restore');
  const cleanupButton = document.getElementById('btn-data-cleanup');

  function dataOptions() {
    return new URLSearchParams({
      credentials: document.getElementById('backup-credentials').checked ? '1' : '0',
      media: document.getElementById('backup-media').checked ? '1' : '0',
    });
  }

  function formatDataSize(bytes) {
    if (bytes < 1024) return bytes + ' B';
    if (bytes < 1024 ** 2) return (bytes / 1024).toFixed(1) + ' KiB';
    if (bytes < 1024 ** 3) return (bytes / 1024 ** 2).toFixed(1) + ' MiB';
    return (bytes / 1024 ** 3).toFixed(1) + ' GiB';
  }

  async function loadLocalData() {
    const note = document.getElementById('local-data-summary');
    note.textContent = '正在统计占用…';
    try {
      const inventory = await api('/api/data');
      const rows = document.createDocumentFragment();
      for (const item of inventory.categories) {
        const name = document.createElement('dt');
        const value = document.createElement('dd');
        name.textContent = item.label;
        value.textContent = `${formatDataSize(item.bytes)} · ${item.files} 个文件`;
        rows.append(name, value);
      }
      document.getElementById('local-data-categories').replaceChildren(rows);
      note.textContent = '可管理资料占用：' + formatDataSize(inventory.total_bytes);
    } catch (error) {
      note.textContent = error.message;
    }
  }

  localDataPanel.addEventListener('toggle', () => {
    if (localDataPanel.open) loadLocalData();
  });
  backupFile.addEventListener('change', () => { restoreButton.disabled = !backupFile.files.length; });
  for (const choice of cleanupChoices) {
    choice.addEventListener('change', () => { cleanupButton.disabled = !cleanupChoices.some(item => item.checked); });
  }
  const backupLink = document.getElementById('btn-backup-download');
  for (const id of ['backup-credentials', 'backup-media']) {
    document.getElementById(id).addEventListener('change', () => {
      backupLink.href = '/api/data/backup?' + dataOptions().toString();
    });
  }
  backupLink.addEventListener('click', event => {
    if (typeof window.showSaveFilePicker !== 'function') return;
    event.preventDefault();
    runAction(async () => {
      try {
        const destination = await window.showSaveFilePicker({
          suggestedName: 'YunTrail_local_backup.zip',
          types: [{ description: 'YunTrail ZIP 备份', accept: { 'application/zip': ['.zip'] } }],
        });
        const response = await fetch(backupLink.href, {
          cache: 'no-store', headers: { Accept: 'application/zip' },
        });
        if (!response.ok) await readApiResponse(response);
        if (response.status !== 200 || !response.body || Number(response.headers.get('Content-Length')) <= 0) {
          throw new Error('没有收到有效的备份文件，请重试。');
        }
        const output = await destination.createWritable();
        await response.body.pipeTo(output);
        showToast('本机资料备份已保存。');
      } catch (error) {
        if (error.name !== 'AbortError') throw error;
      }
    });
  });
  intercept('btn-backup-restore', async () => {
    const file = backupFile.files[0];
    if (!file || !window.confirm('从这个备份恢复本机资料？替换前会保留当前配置的保护副本；收藏冲突不会被覆盖。')) return;
    const options = dataOptions();
    options.set('confirm', '1');
    restoreButton.disabled = true;
    try {
      const res = await fetch('/api/data/restore?' + options.toString(), {
        method: 'POST', headers: { 'Content-Type': 'application/zip' }, body: file, cache: 'no-store',
      });
      const restored = await readApiResponse(res);
      applyBootstrap(restored.bootstrap, 'restored');
      backupFile.value = '';
      await loadLocalData();
      showToast(`已恢复 ${restored.restored_files} 个文件`);
    } finally {
      restoreButton.disabled = !backupFile.files.length;
    }
  });
  intercept('btn-data-cleanup', async () => {
    const categories = cleanupChoices.filter(item => item.checked).map(item => item.value);
    if (!categories.length || !window.confirm('彻底清理选中的旧资料？当前预览的完整编辑链、收藏和照片不会删除。')) return;
    const result = await api('/api/data/cleanup', { categories, confirm: true });
    for (const choice of cleanupChoices) choice.checked = false;
    cleanupButton.disabled = true;
    await loadLocalData();
    showToast('已清理 ' + Object.values(result.removed).reduce((sum, count) => sum + count, 0) + ' 个文件');
  });

  intercept('btn-shutdown', async () => {
    await api('/api/shutdown', {});
    showToast('后台服务已安全退出');
  });
  intercept('term-stop', async () => {
    applyRuntime(await api('/api/stop', {}));
    showToast('已请求停止任务');
  }, 'click', () => state.runtime.running);
  intercept('term-form', async () => {
    const inp = document.getElementById('term-input');
    const text = inp.value;
    if (!text.trim() && !state.runtime.running) return;
    const res = await api(state.runtime.running ? '/api/input' : '/api/terminal', { text });
    if (inp.value === text) inp.value = '';
    if (res.kind) applyRuntime(res);
  }, 'submit');

  const statusHalo = document.getElementById('status-halo');
  const connection = window.ConnectionState.create({
    request: after => api('/api/events?after=' + after),
    isHidden: () => document.hidden,
    onOffline() {
      state.connectionOffline = true;
      statusHalo.title = '与本地服务失去连接，正在自动重连；若已关闭启动窗口，重新双击 start.cmd 即可。点击立即重试';
      renderRuntime();
      showToast('与本地服务断开连接，正在自动重连…');
      appendTerminal('[连接提示] 与本地服务暂时断开，正在自动重连…\n');
    },
    async onUpdate(res, reconnected) {
      if (reconnected) {
        state.connectionOffline = false;
        statusHalo.removeAttribute('title');
      }
      applyRuntime(res);
      if (reconnected) {
        showToast('已重新连上本地服务');
        appendTerminal('[本地服务] 已重新连上 YunTrail 后端。\n');
      }
      if (res.events.length) {
        const gap = res.dropped_events ? '[终端] 较早输出已超出实时缓冲区。\n' : '';
        appendTerminal(gap + res.events.map(ev => ev.text).join(''));
      }
      const install = res.install;
      if (install?.install_id && !install.running && installAnnouncement !== install.install_id) {
        installAnnouncement = install.install_id;
        if (!reconnected) showToast(install.message);
        if (install.phase === 'complete') {
          // Refresh errors here are not failures of the event connection.
          const bootstrap = await api('/api/bootstrap').catch(() => null);
          if (!bootstrap) return;
          applyBootstrap(bootstrap);
          applyEnvironment(await api('/api/environment').catch(() => null));
        }
      }
    },
  });
  statusHalo.addEventListener('click', connection.retry);

  // Auto-load tutorial, bootstrap, AND environment status on launch!
  api('/api/copy').then(copy => {
    state.guide = copy.guide || {};
    renderGuideModal();
  }).catch(() => {
    state.guide = {};
    renderGuideModal();
  });

  api('/api/environment').then(applyEnvironment).catch(err => {
    const pyEl = document.getElementById('env-py-ver');
    const stEl = document.getElementById('env-venv-state');
    const phEl = document.getElementById('env-photo-state');
    if (pyEl && pyEl.textContent.includes('检测中')) pyEl.textContent = '检查失败';
    if (stEl) stEl.textContent = '检查失败';
    if (phEl && phEl.textContent.includes('检测中')) phEl.textContent = '检查失败';
    const status = document.getElementById('env-install-status');
    status.hidden = false;
    status.textContent = err.message;
  });

  api('/api/bootstrap').then(data => {
    applyBootstrap(data);
    appendTerminal('[本地服务] 已连接 YunTrail 后端。\n');
    connection.start((data.running ? data.job_start_cursor : data.event_cursor) || 0);
  }).catch(err => {
    if (err.status === 401) return;
    appendTerminal('[连接提示] ' + err.message + '\n');
    showToast('本地服务连接失败：' + err.message);
  });
})();

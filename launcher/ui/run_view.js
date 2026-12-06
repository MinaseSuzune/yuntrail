(function (root, factory) {
  'use strict';

  const api = factory();

  if (typeof module === 'object' && module.exports) module.exports = api;
  if (root) root.RunView = api;
})(typeof globalThis === 'object' ? globalThis : this, function () {
  'use strict';

  const DEFAULT_WINDOW_MS = 280;
  const PHASES = new Set([
    'idle', 'preflight', 'starting', 'uploading', 'trajectory_uploaded', 'checking_finish',
    'finishing', 'stopping', 'finished'
  ]);

  function finiteNonNegative(value) {
    if ((typeof value !== 'number' && typeof value !== 'string') ||
        (typeof value === 'string' && value.trim() === '')) return null;
    const number = Number(value);
    return Number.isFinite(number) && number >= 0 ? number : null;
  }

  function readProgress(progress) {
    if (!progress || typeof progress !== 'object') return null;

    const uploadedPoints = finiteNonNegative(progress.uploaded_points);
    const pointCount = finiteNonNegative(progress.point_count);
    if (uploadedPoints === null || pointCount === null || uploadedPoints > pointCount) return null;

    const completed = Math.floor(uploadedPoints);
    const total = Math.floor(pointCount);
    if (completed !== uploadedPoints || total !== pointCount) return null;

    return {
      uploaded_points: completed,
      point_count: total,
      percent: total > 0 ? completed * 100 / total : 0,
      distance_km: finiteNonNegative(progress.distance_km),
      total_distance_km: finiteNonNegative(progress.total_distance_km),
      route_time_s: finiteNonNegative(progress.route_time_s),
      duration_s: finiteNonNegative(progress.duration_s),
      plan_id: progress.plan_id ?? null
    };
  }

  function readRecoveryPoint(progress, confirmed) {
    const from = progress?.animation?.from;
    if (!from || typeof from !== 'object') return null;
    const uploadedPoints = finiteNonNegative(from.uploaded_points);
    if (uploadedPoints === null || !Number.isInteger(uploadedPoints) ||
        uploadedPoints > confirmed.uploaded_points) return null;
    return uploadedPoints;
  }

  function getRunMode(runtime) {
    if (runtime.run_mode === 'live' || runtime.run_mode === 'offline') return runtime.run_mode;
    if (runtime.dry_run === true) return 'offline';
    if (runtime.kind === 'managed' || runtime.progress) return 'live';
    return null;
  }

  function getPhase(runtime) {
    return PHASES.has(runtime.phase) ? runtime.phase : 'idle';
  }

  function hasManagedRun(runtime, progress, runMode, phase) {
    if (runMode === 'offline') return false;
    if (runMode === 'live' || runtime.kind === 'managed') return true;
    if (phase !== 'idle' || runtime.outcome != null) return true;
    return Boolean(progress && runtime.job_start_cursor != null);
  }

  function create(options = {}) {
    const requestedWindow = Number(options.durationMs);
    const durationMs = Number.isFinite(requestedWindow) && requestedWindow > 0
      ? requestedWindow
      : DEFAULT_WINDOW_MS;

    let runKey = null;
    let confirmed = null;
    let visualStart = 0;
    let visualTarget = 0;
    let visualStartedAt = null;
    let current = null;

    function sample(now = 0) {
      if (!current) {
        return {
          visible: false,
          running: false,
          dryRun: false,
          runMode: null,
          phase: 'idle',
          outcome: null,
          status: '',
          confirmed: null,
          visual: null,
          animating: false
        };
      }

      const timestamp = Number.isFinite(Number(now)) ? Number(now) : 0;
      const elapsed = visualStartedAt === null ? durationMs : Math.max(0, timestamp - visualStartedAt);
      const fraction = Math.min(1, elapsed / durationMs);
      const eased = 1 - Math.pow(1 - fraction, 3);
      const uploadedPoints = visualStart + (visualTarget - visualStart) * eased;
      const visual = {
        uploaded_points: uploadedPoints,
        point_count: confirmed?.point_count ?? 0,
        percent: confirmed?.point_count ? uploadedPoints * 100 / confirmed.point_count : 0,
        fraction: confirmed?.point_count > 1
          ? Math.max(0, Math.min(1, (uploadedPoints - 1) / (confirmed.point_count - 1)))
          : 0
      };

      return {
        ...current,
        confirmed,
        visual,
        animating: current.visible && visualStartedAt !== null && fraction < 1
      };
    }

    function sync(runtime = {}, now = 0) {
      const data = runtime && typeof runtime === 'object' ? runtime : {};
      const progress = readProgress(data.progress);
      const phase = getPhase(data);
      const runMode = getRunMode(data);
      const dryRun = data.dry_run === true || runMode === 'offline';
      const runId = data.job_start_cursor ?? null;
      const nextRunKey = runId == null ? null : String(runId);
      const sameRun = runKey !== null && nextRunKey === runKey;
      const managed = hasManagedRun(data, progress, runMode, phase);
      const visible = Boolean(managed && !dryRun && progress);
      const timestamp = Number.isFinite(Number(now)) ? Number(now) : 0;
      const previous = visible && sameRun && confirmed ? sample(timestamp).visual.uploaded_points : null;
      const target = progress?.uploaded_points ?? 0;
      const checkpointChanged = !confirmed || !progress ||
        confirmed.uploaded_points !== progress.uploaded_points ||
        confirmed.point_count !== progress.point_count ||
        confirmed.distance_km !== progress.distance_km ||
        confirmed.route_time_s !== progress.route_time_s ||
        confirmed.total_distance_km !== progress.total_distance_km ||
        confirmed.duration_s !== progress.duration_s ||
        confirmed.plan_id !== progress.plan_id;

      if (visible && checkpointChanged) {
        if (previous !== null) {
          visualStart = Math.min(previous, target);
        } else {
          const recovered = readRecoveryPoint(data.progress, progress);
          visualStart = recovered === null ? target : recovered;
        }
        visualTarget = target;
        visualStartedAt = visualStart === visualTarget ? null : timestamp;
      } else if (!visible || !sameRun) {
        visualStart = target;
        visualTarget = target;
        visualStartedAt = null;
      }

      runKey = nextRunKey;
      confirmed = progress;
      current = {
        visible,
        running: Boolean(data.running) && managed && !dryRun,
        dryRun,
        runMode,
        phase,
        outcome: data.outcome ?? null,
        status: typeof data.status === 'string' ? data.status : '',
        job_start_cursor: runId
      };
      return sample(timestamp);
    }

    return {sync, sample};
  }

  return {create};
});

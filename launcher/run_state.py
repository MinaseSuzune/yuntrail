"""Structured state for a single managed run. Callers serialize state changes."""
import json
import math
import threading
import time

from core.route_validation import DRY_ROUTE_REJECTED, DRY_ROUTE_UNCHECKED


PHASE_STATUS = {
    'idle': '就绪',
    'preflight': '正在核对启动条件',
    'starting': '正在请求开始',
    'uploading': '正在上传轨迹',
    'checking_finish': '正在核对提交条件',
    'trajectory_uploaded': '轨迹已上传，等待平台受理',
    'finishing': '正在等待平台受理',
    'stopping': '正在停止',
}


class ManagedRun:
    def __init__(self):
        self.done = threading.Event()
        self.done.set()
        self.mode = None
        self.phase = 'idle'
        self.status = PHASE_STATUS[self.phase]
        self.outcome = None
        self.exit_code = None
        self.progress = None
        self.preflight = False
        self.active = False
        self.stop_requested = False
        self.last_result = None
        self.remote_started = False
        self.started_at = None
        self.ended_at = None

    def begin(self, dry):
        self.done.clear()
        self.mode = 'offline' if dry else 'live'
        self.phase = 'preflight'
        self.status = PHASE_STATUS[self.phase]
        self.outcome = self.exit_code = self.progress = self.last_result = None
        self.preflight, self.active, self.stop_requested, self.remote_started = True, False, False, False
        self.started_at, self.ended_at = None, None

    def attach(self, plan):
        prepared = plan['prepared']
        self.progress = {'uploaded_points': 0, 'point_count': prepared['point_count'], 'percent': 0,
                         'distance_km': 0, 'total_distance_km': prepared['distance_km'],
                         'route_time_s': 0, 'duration_s': prepared['duration'], 'plan_id': plan['id']}
        self.started_at = time.monotonic()
        self.active, self.preflight = True, False
        if self.mode == 'offline':
            self.status = '离线检查中'

    @property
    def elapsed_s(self):
        if self.started_at is None:
            return 0.0
        end = self.ended_at if self.ended_at is not None else time.monotonic()
        return round(max(0, end - self.started_at), 2)

    def accept(self, event):
        if not self.active or not isinstance(event, dict):
            return
        event_type = event.get('type')
        if event_type == 'result':
            result = event.get('result')
            if self.mode == 'live' and result in ('accepted', 'rejected', 'unknown'):
                self.last_result = result
            return
        if event_type == 'progress':
            if not self._confirm_progress(event):
                return
        elif event_type != 'phase':
            return
        phase = event.get('phase')
        if not isinstance(phase, str) or phase not in PHASE_STATUS or phase in ('idle', 'stopping'):
            return
        if self.mode == 'live' and phase != 'preflight':
            self.remote_started = True
        if not self.stop_requested:
            self.phase = phase
            self.status = '离线检查中' if self.mode == 'offline' else PHASE_STATUS[phase]

    def _confirm_progress(self, event):
        uploaded = event.get('confirmed_uploaded_points')
        count = self.progress['point_count']
        distance = event.get('distance_km')
        route_time = event.get('route_time_s')
        if (type(uploaded) is not int or event.get('point_count') != count or
                not self.progress['uploaded_points'] < uploaded <= count):
            return False
        if not all(type(value) in (int, float) and 0 <= value <= 1e12 and math.isfinite(value)
                   for value in (distance, route_time)):
            return False
        self.progress.update(uploaded_points=uploaded, percent=round(uploaded * 100 / count, 1),
                             distance_km=round(distance, 2), route_time_s=min(route_time, self.progress['duration_s']))
        return True

    def request_stop(self):
        self.stop_requested = True
        self.phase = 'stopping'
        self.status = '正在取消启动' if self.preflight else PHASE_STATUS[self.phase]

    def finish(self, code):
        launched = self.started_at is not None
        if self.last_result == 'accepted':
            self.outcome, self.status = 'accepted', '平台已受理 · 成绩以平台显示为准'
        elif self.last_result == 'rejected':
            self.outcome, self.status = 'rejected', '平台未受理 / 请查看日志'
        elif self.last_result == 'unknown' or (self.mode == 'live' and self.remote_started):
            self.outcome = 'unknown'
            self.status = ('本机已停止，平台结果未知' if self.stop_requested else '平台结果未知 · 请核对历史记录')
        elif self.stop_requested:
            self.outcome, self.status = 'stopped', '已停止'
        elif self.mode == 'offline' and code == 0:
            self.outcome, self.status = 'offline_ok', '离线流程与路线校验均通过'
        elif self.mode == 'offline' and code == DRY_ROUTE_REJECTED:
            self.outcome, self.status = 'offline_route_rejected', '离线流程通过 / 路线未通过'
        elif self.mode == 'offline' and code == DRY_ROUTE_UNCHECKED:
            self.outcome, self.status = 'offline_route_unchecked', '离线流程通过 / 路线未核对'
        else:
            self.outcome = 'rejected'
            self.status = '执行失败 / 请查看日志' if launched else '启动失败 / 未创建进程'
        self.phase, self.exit_code = 'finished', code
        self.preflight = self.active = False
        self.ended_at = time.monotonic()
        self.done.set()


class RunOutput:
    """Keep streaming log prompts even when a private event arrives fragmented."""

    def __init__(self, marker, on_text, on_event):
        self.marker = marker
        self.on_text = on_text
        self.on_event = on_event
        self.pending = ''

    def feed(self, text):
        text = self.pending + text
        self.pending = ''
        while text:
            index = text.find(self.marker)
            if index == -1:
                held = min(len(text), len(self.marker) - 1)
                while held and not self.marker.startswith(text[-held:]):
                    held -= 1
                if held:
                    text, self.pending = text[:-held], text[-held:]
                if text:
                    self.on_text(text)
                return
            if index:
                self.on_text(text[:index])
                text = text[index:]
            end = text.find('\n')
            if end == -1:
                if len(text) < 4096:
                    self.pending = text
                return
            raw, text = text[len(self.marker):end], text[end + 1:]
            try:
                event = json.loads(raw)
            except ValueError:
                continue
            self.on_event(event)

    def finish(self):
        if self.pending and not self.pending.startswith(self.marker):
            self.on_text(self.pending)
        self.pending = ''

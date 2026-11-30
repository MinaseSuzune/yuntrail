"""Validate route fields shared by the launcher and execution engine."""
import math


DRY_ROUTE_REJECTED = 3
DRY_ROUTE_UNCHECKED = 4


def _number(value, field, *, positive=False, integer=False):
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError):
        number = math.nan
    if (isinstance(value, bool) or not math.isfinite(number) or number < 0 or
            (positive and number == 0) or (integer and not number.is_integer())):
        requirement = '非负整数' if integer else '有限正数' if positive else '有限非负数'
        raise ValueError(f'{field} 必须为{requirement}。')
    return number


def validate_route_data(obj, *, split_count=None, strides=None):
    if not isinstance(obj, dict) or not isinstance(obj.get('data'), dict):
        raise ValueError('缺少路线 data 对象（需导入打表路线 JSON）。')
    data = obj['data']
    for key in ('duration', 'recordMileage', 'recodeCadence', 'recodePace'):
        _number(data.get(key), f'data.{key}', positive=True)
    _number(data.get('recodeDislikes', 0), 'data.recodeDislikes', integer=True)

    manage = data.get('manageList', [])
    if not isinstance(manage, list):
        raise ValueError('data.manageList 必须为数组。')
    for index, item in enumerate(manage, 1):
        label = f'data.manageList 第 {index} 项'
        if not isinstance(item, dict):
            raise ValueError(f'{label}必须为对象。')
        _number(item.get('index', 0), f'{label}的 index', integer=True)

    points = data.get('pointsList')
    if not isinstance(points, list) or len(points) < 2:
        raise ValueError('data.pointsList 至少需要两个轨迹点。')
    previous_time = previous_mileage = previous_steps = 0
    batch_has_steps = False
    for index, point in enumerate(points, 1):
        label = f'第 {index} 个轨迹点'
        try:
            lon, lat = map(float, point['point'].split(','))
        except (KeyError, AttributeError, TypeError, ValueError, OverflowError):
            raise ValueError(f'{label}的坐标无效。') from None
        if not (-180 <= lon <= 180 and -90 <= lat <= 90):
            raise ValueError(f'{label}的坐标无效。')
        run_time = _number(point.get('runTime'), f'{label}的 runTime')
        mileage = _number(point.get('runMileage'), f'{label}的 runMileage')
        steps = _number(point.get('runStep', 0), f'{label}的 runStep')
        _number(point.get('speed', 0), f'{label}的 speed')
        if run_time < previous_time or mileage < previous_mileage or steps < previous_steps:
            raise ValueError(f'{label}的累计时间、里程或步数回退。')
        previous_time, previous_mileage, previous_steps = run_time, mileage, steps
        if split_count is not None:
            batch_has_steps = batch_has_steps or int(steps) != 0
            if index % split_count == 0 or index == len(points):
                if not batch_has_steps:
                    _number(strides, '轨迹分段无步数时的 strides', positive=True)
                batch_has_steps = False

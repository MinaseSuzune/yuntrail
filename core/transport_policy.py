"""Transport requirements for requests carrying account credentials."""
from urllib.parse import urlsplit


ACCOUNT_READ_ROUTES = frozenset((
    '/run/getHomeRunInfo', '/run/listXnYearXqByStudentId',
    '/run/crsReocordInfoList', '/run/crsReocordInfo',
))
WORKOUT_ROUTES = ACCOUNT_READ_ROUTES | frozenset((
    '/run/start', '/run/splitPointCheating', '/run/isStandard', '/run/finish',
    '/run/appFace/runFaceInfoComparison',
))


class InsecureTransportError(ValueError):
    def __init__(self):
        super().__init__('学校接口必须使用证书有效的 HTTPS。请在「账号与学校」填写学校提供的 HTTPS 地址。')


def require_school_transport(url, *, allow_http=False):
    try:
        if not isinstance(url, str) or any(c.isspace() or ord(c) < 32 or c == '\\' for c in url):
            raise ValueError()
        parsed = urlsplit(url)
        allowed_scheme = parsed.scheme == 'https' or (
            allow_http and parsed.scheme == 'http' and not parsed.query and not parsed.fragment
        )
        if (allowed_scheme and parsed.hostname and parsed.username is None and parsed.password is None and
                (parsed.port is None or parsed.port > 0)):
            return
    except (TypeError, ValueError):
        pass
    raise InsecureTransportError()


def require_https(url):
    require_school_transport(url)

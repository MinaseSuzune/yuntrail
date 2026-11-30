"""Transport requirements for requests carrying account credentials."""
from urllib.parse import urlsplit


class InsecureTransportError(ValueError):
    def __init__(self):
        super().__init__('学校接口必须使用证书有效的 HTTPS。请在「账号与学校」填写学校提供的 HTTPS 地址。')


def require_https(url):
    try:
        parsed = urlsplit(url)
        if parsed.scheme == 'https' and parsed.hostname and parsed.username is None and parsed.password is None:
            return
    except (TypeError, ValueError):
        pass
    raise InsecureTransportError()

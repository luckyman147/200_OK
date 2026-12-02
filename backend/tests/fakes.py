"""Small stand-ins shared by the tests."""


class FakeHttp:
    """Stands in for the relay's shared httpx client: .request(method, url, **kw) and .post(url, **kw) go to the given functions."""

    def __init__(self, request=None, post=None):
        self._request, self._post = request, post

    def request(self, method, url, **kw):
        return self._request(method, url, **kw)

    def post(self, url, **kw):
        return self._post(url, **kw)

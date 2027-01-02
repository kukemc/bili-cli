"""upload_multipart: the multipart/new + part + complete protocol (offline)."""

import asyncio
import json

import httpx
import pytest

from bili_cli import upload_multipart as um
from bili_cli.errors import BiliError


def test_pick_route_prefers_alia():
    reqs = [
        {"cdn_name": "luffy_jscs_txa", "url": "https://txa/x"},
        {"cdn_name": "luffy_jscs_alia", "url": "https://alia/x"},
    ]
    assert um._pick_route(reqs)["url"] == "https://alia/x"
    assert um._pick_route([{"url": "https://only/x"}])["url"] == "https://only/x"


def test_new_upload_sends_the_expected_body(tmp_path):
    video = tmp_path / "a.mp4"
    video.write_bytes(b"x" * 100)
    seen = {}

    def handler(request):
        seen["path"] = request.url.path
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"code": 0, "data": {
            "uri": "upos://ugcfxever/n.mp4", "upload_token": "tok", "biz_id": 42,
            "filename": "n", "chunk_size": 10485760}})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            return await um._new_upload(client, video)

    info = asyncio.run(go())
    assert info["biz_id"] == 42
    assert seen["path"] == "/upload/multipart/new"
    assert seen["body"]["profile"] == "ugcfx/bup"
    assert seen["body"]["name"] == "a.mp4" and seen["body"]["size"] == 100


def test_new_upload_rejects_a_response_without_required_fields(tmp_path):
    video = tmp_path / "a.mp4"
    video.write_bytes(b"x")

    def handler(request):
        return httpx.Response(200, json={"code": 0, "data": {"uri": "upos://x"}})

    async def go():
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            await um._new_upload(client, video)

    with pytest.raises(BiliError) as err:
        asyncio.run(go())
    assert "缺少字段" in err.value.message


def test_cdn_client_carries_no_login_cookies():
    class Cred:
        sessdata = "SESS"
        bili_jct = "JCT"
        dedeuserid = "42"
        buvid3 = "b3"
        buvid4 = "b4"

    api, cdn = um._make_clients(Cred(), httpx.Timeout(30))
    api_names = {c.name for c in api.cookies.jar}
    cdn_names = {c.name for c in cdn.cookies.jar}
    assert "SESSDATA" in api_names
    assert cdn_names == set()          # the CDN client must never receive the login cookie


class _Resp:
    def __init__(self, payload, status=200, headers=None):
        self.status_code = status
        self._payload = payload
        self.headers = headers or {}
        self.text = ""
        self.content = b""

    def json(self):
        return self._payload


def test_upload_refuses_a_non_https_cdn_url(tmp_path, monkeypatch):
    video = tmp_path / "a.mp4"
    video.write_bytes(b"x" * 20)
    info = {"uri": "upos://x", "upload_token": "t", "biz_id": 1, "filename": "n",
            "chunk_size": 10, "retry": 1, "retry_delay": 0, "threads": 1}

    class Api:
        async def post(self, url, json=None, **kw):
            if url.endswith("/part"):
                return _Resp({"code": 0, "data": {"reqs": [
                    {"url": "http://insecure.example/x", "method": "PUT", "cdn_name": "luffy_jscs_alia"}]}})
            return _Resp({"code": 0})

    class Cdn:
        called = 0

        async def request(self, *a, **k):
            Cdn.called += 1
            return _Resp({}, headers={"etag": '"e"'})

    with pytest.raises(BiliError) as err:
        asyncio.run(um._upload_file_parts(Api(), Cdn(), video, info, 60, None))
    assert "https" in str(err.value.message)
    assert Cdn.called == 0

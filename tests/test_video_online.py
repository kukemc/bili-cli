"""bili video online: map /x/player/online/total to the "N 人正在看" badge."""

import asyncio
import json

import pytest
from typer.testing import CliRunner

from bili_cli.commands import video as video_cmd
from bili_cli.errors import BiliError
from bili_cli.main import app


class _Resp:
    def __init__(self, body):
        self._body = body

    def raise_for_status(self):
        return None

    def json(self):
        return self._body


class _Client:
    def __init__(self, resp):
        self.resp = resp
        self.calls = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, params=None, **kwargs):
        self.calls.append((url, params))
        return self.resp


INFO = {"bvid": "BV1xx", "title": "标题", "aid": 111}
PAGE = {"page": 1, "cid": 222}


def test_online_sample_reads_display_value_and_count(monkeypatch):
    client = _Client(_Resp({"code": 0, "data": {
        "total": "2000+", "count": "1656", "show_switch": {"total": True, "count": True}}}))
    monkeypatch.setattr(video_cmd, "web_client", lambda **kwargs: client)

    out = asyncio.run(video_cmd._online_sample(INFO, PAGE))

    assert out["watching"] == "2000+"
    assert out["count"] == "1656"
    assert out["cid"] == 222
    url, params = client.calls[0]
    assert url.endswith("/x/player/online/total")
    assert params["aid"] == 111 and params["cid"] == 222 and params["bvid"] == "BV1xx"


def test_online_sample_surfaces_api_errors(monkeypatch):
    client = _Client(_Resp({"code": -400, "message": "请求错误"}))
    monkeypatch.setattr(video_cmd, "web_client", lambda **kwargs: client)
    with pytest.raises(BiliError) as err:
        asyncio.run(video_cmd._online_sample(INFO, PAGE))
    assert "-400" in err.value.message


class _FakeVideo:
    async def get_info(self):
        return {"bvid": "BV1xx", "title": "标题", "aid": 111,
                "pages": [{"page": 1, "cid": 222, "part": "P1"}]}


def test_cli_online_emits_one_json_document(monkeypatch):
    monkeypatch.setattr(video_cmd, "_video", lambda video_id: _FakeVideo())

    async def fake_sample(info, pg):
        return {"bvid": info["bvid"], "cid": pg["cid"], "watching": "5", "count": "5"}

    monkeypatch.setattr(video_cmd, "_online_sample", fake_sample)

    result = CliRunner().invoke(app, ["video", "online", "BV1xx"])
    assert result.exit_code == 0, result.output
    doc = json.loads(result.output.strip().splitlines()[-1])
    assert doc["ok"] is True and doc["data"]["watching"] == "5"


def test_cli_online_watch_mode_emits_one_line_per_sample(monkeypatch):
    monkeypatch.setattr(video_cmd, "_video", lambda video_id: _FakeVideo())
    n = {"i": 0}

    async def fake_sample(info, pg):
        n["i"] += 1
        return {"watching": str(n["i"])}

    monkeypatch.setattr(video_cmd, "_online_sample", fake_sample)

    result = CliRunner().invoke(app, ["video", "online", "BV1xx", "--interval", "1", "--samples", "2"])
    assert result.exit_code == 0, result.output
    lines = [json.loads(line) for line in result.output.strip().splitlines() if line.strip()]
    assert [line["data"]["watching"] for line in lines] == ["1", "2"]


def test_cli_online_rejects_samples_without_interval(monkeypatch):
    monkeypatch.setattr(video_cmd, "_video", lambda video_id: _FakeVideo())
    result = CliRunner().invoke(app, ["video", "online", "BV1xx", "--samples", "3"])
    assert result.exit_code == 2
    assert "--interval" in result.output


def test_cli_online_rejects_interval_below_one_second(monkeypatch):
    monkeypatch.setattr(video_cmd, "_video", lambda video_id: _FakeVideo())
    result = CliRunner().invoke(app, ["video", "online", "BV1xx", "--interval", "0.2"])
    assert result.exit_code == 2
    assert "1 秒" in result.output

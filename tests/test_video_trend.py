"""bili data video-trend: map archive_diagnose/trend hourly increments to the 48h chart."""

import json

from typer.testing import CliRunner

from bili_cli.commands import data as data_cmd
from bili_cli.main import app


def test_video_trend_maps_hourly_points(monkeypatch):
    calls = {}

    async def fake_own(cred, path, wanted):
        calls[path] = wanted
        if path.endswith("/trend"):
            return {
                "hour_realtime_tendency": [
                    {"date_key": 1798722000, "total_inc": 1},
                    {"date_key": 1798725600, "total_inc": 173},
                ],
                "update_time": 1798733940,
            }
        return {"bvid": "BV1fd24zkEHB", "title": "标题", "pubtime": 1798725505}

    monkeypatch.setattr(data_cmd, "_own", fake_own)
    monkeypatch.setattr(data_cmd.config, "require_credential", lambda: object())

    result = CliRunner().invoke(app, ["data", "video-trend", "BV1fd24zkEHB"])
    assert result.exit_code == 0, result.output
    doc = json.loads(result.output.strip().splitlines()[-1])
    data = doc["data"]

    assert doc["ok"] is True
    assert [p["plays"] for p in data["points"]] == [1, 173]
    assert data["points"][0]["time"] == "2026-12-31T21:00:00+08:00"
    assert data["title"] == "标题"
    assert data["bvid"] == "BV1fd24zkEHB"
    # the trend request asks for the play curve, keyed by the same id
    assert calls["/x/web/data/archive_diagnose/trend"] == {"bvid": "BV1fd24zkEHB", "type": "play"}
    assert "sum" not in data and "total_plays" not in data

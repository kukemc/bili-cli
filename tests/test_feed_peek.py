"""Reading notices must not clear B 站's unread counts unless asked to."""

import asyncio

from bili_cli.commands import feed


def _reply(i, ts):
    return {"id": i, "reply_time": ts, "user": {"mid": 1, "nickname": "u"},
            "item": {"business_id": 1, "source_id": i, "subject_id": 9, "uri": "https://www.bilibili.com/video/BV1xx411c7mD"}}


class FakeSession:
    def __init__(self, unread=None):
        self.calls = []
        self.unread = unread or {}

    async def get_replies(self, cred, last_reply_id=None, reply_time=None):
        self.calls.append((last_reply_id, reply_time))
        first = last_reply_id is None
        return {"items": [_reply(3, 300), _reply(2, 200), _reply(1, 100)],
                "cursor": {"is_end": True}, "last_view_at": 150 if first else None}

    async def get_likes(self, cred, last_id=None, like_time=None):
        self.calls.append((last_id, like_time))
        return {"total": {"items": [], "cursor": {"is_end": True}}, "latest": {"last_view_at": 1}}

    async def get_unread_messages(self, cred):
        return self.unread


def test_replies_peek_uses_future_cursor_and_marks_newest_by_count(monkeypatch):
    fake = FakeSession({"reply": 2})
    monkeypatch.setattr(feed, "session", fake)
    out = asyncio.run(feed._replies(object(), None, 10))
    last_id, last_time = fake.calls[0]
    assert last_id == feed._PEEK_ID and last_time > 0
    assert [i["is_new"] for i in out["items"]] == [True, True, False]


def test_replies_mark_read_requests_first_page_without_cursor(monkeypatch):
    fake = FakeSession()
    monkeypatch.setattr(feed, "session", fake)
    out = asyncio.run(feed._replies(object(), None, 10, mark_read=True))
    assert fake.calls[0] == (None, None)
    assert [i["is_new"] for i in out["items"]] == [True, True, False]  # from last_view_at


def test_explicit_cursor_is_kept(monkeypatch):
    fake = FakeSession()
    monkeypatch.setattr(feed, "session", fake)
    asyncio.run(feed._replies(object(), "5,500", 10))
    assert fake.calls[0] == (5, 500)


def test_likes_peek(monkeypatch):
    fake = FakeSession()
    monkeypatch.setattr(feed, "session", fake)
    asyncio.run(feed._likes(object(), None, 5))
    assert fake.calls[0][0] == feed._PEEK_ID
    asyncio.run(feed._likes(object(), None, 5, mark_read=True))
    assert fake.calls[1] == (None, None)

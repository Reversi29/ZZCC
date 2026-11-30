"""测试：SNN 微信式聊天——多媒体消息模型与 schema 迁移。

验证：
1. _row_to_message 正确处理多媒体字段（content_url/mime_type/size_bytes/lat/lon/call_state/sdp）
2. SendMessageRequest 支持 msgtype/url/mime/size/lat/lon/call_state/sdp
3. chat_message schema 迁移列（content_url/mime_type/size_bytes/lat/lon/call_state/sdp/metadata）
"""
import sys
import os

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

import pytest
from routers.chat import SendMessageRequest, _row_to_message


def test_row_to_message_multimedia_fields():
    """_row_to_message 返回多媒体扩展字段。"""
    row = {
        "id": 1,
        "room_id": "room-1",
        "sender_id": "sender-1",
        "msg_type": "m.image",
        "content": "photo.png",
        "sent_at": "2026-11-30T10:00:00",
        "content_url": "/feed-media/abc123.png",
        "mime_type": "image/png",
        "size_bytes": 2048,
        "lat": 31.23,
        "lon": 121.47,
        "call_state": None,
        "sdp": None,
    }
    msg = _row_to_message(row)
    assert msg["msgtype"] == "m.image"
    assert msg["url"] == "/feed-media/abc123.png"
    assert msg["mime"] == "image/png"
    assert msg["size"] == 2048
    assert msg["lat"] == 31.23
    assert msg["lon"] == 121.47
    assert msg["call_state"] is None


def test_row_to_message_fallback_missing_keys():
    """旧行（无多媒体列）不报错，返回 None 兜底。"""
    row = {
        "id": 2,
        "room_id": "room-1",
        "sender_id": "sender-1",
        "msg_type": "m.text",
        "content": "hello",
        "sent_at": "2026-11-30T10:00:00",
    }
    msg = _row_to_message(row)
    assert msg["msgtype"] == "m.text"
    assert msg["url"] is None
    assert msg["mime"] is None
    assert msg["size"] is None
    assert msg["lat"] is None
    assert msg["lon"] is None


def test_send_message_request_multimedia():
    """SendMessageRequest 接受多媒体字段。"""
    req = SendMessageRequest(
        body="photo.png",
        msgtype="m.image",
        url="/feed-media/abc.png",
        mime="image/png",
        size=2048,
        lat=31.23,
        lon=121.47,
        call_state="ringing",
        sdp="v=0...",
    )
    assert req.msgtype == "m.image"
    assert req.url == "/feed-media/abc.png"
    assert req.mime == "image/png"
    assert req.size == 2048
    assert req.lat == 31.23
    assert req.lon == 121.47
    assert req.call_state == "ringing"
    assert req.sdp == "v=0..."


def test_send_message_request_defaults():
    """默认 msgtype 为 m.text。"""
    req = SendMessageRequest(body="hi")
    assert req.msgtype == "m.text"
    assert req.url is None


def test_schema_migration_columns_present():
    """_CREATE_INDEXES 包含 chat_message 多媒体扩展列迁移。"""
    from services.user_db import _CREATE_INDEXES
    text = "\n".join(_CREATE_INDEXES)
    for col in ("content_url", "mime_type", "size_bytes", "lat", "lon", "call_state", "sdp", "metadata"):
        assert f"ADD COLUMN IF NOT EXISTS {col}" in text, f"missing column {col}"
    # msg_type 扩容到 32
    assert "ALTER COLUMN msg_type TYPE VARCHAR(32)" in text

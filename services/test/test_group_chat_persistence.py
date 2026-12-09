# -*- coding: utf-8 -*-
"""test_group_chat_persistence.py — 群聊会话持久化测试

验证：
- create_session 写入持久化文件
- _append 追加后自动保存
- 重启（重新加载）会话可恢复
- _load_sessions 从文件读入
- _save_sessions 原子写（tmp + rename）
- 会话上限 _MAX_SESSIONS 淘汰最旧
"""
import sys
import os
import json
import tempfile

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain import group_chat as gc


def _isolate(tmp_path):
    """把持久化路径指向 tmp 目录，避免污染生产数据。"""
    gc._SESSIONS_DIR = str(tmp_path)
    gc._SESSIONS_PATH = os.path.join(str(tmp_path), "group_chat_sessions.json")
    gc._sessions = {}
    # 不触发全局 load（隔离测试手动控制）


def test_create_session_writes_file(tmp_path):
    """create_session 落盘：文件存在且含该会话。"""
    _isolate(tmp_path)
    s = gc.create_session()
    assert os.path.exists(gc._SESSIONS_PATH)
    with open(gc._SESSIONS_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    assert s["id"] in data
    assert data[s["id"]]["messages"] == []


def test_append_autosaves(tmp_path):
    """_append 后自动持久化：文件里消息数正确。"""
    _isolate(tmp_path)
    s = gc.create_session()
    gc._append(s, "user", "你好", {"k": "v"})
    gc._append(s, "snn", "你好呀")
    with open(gc._SESSIONS_PATH, "r", encoding="utf-8") as f:
        data = json.load(f)
    assert len(data[s["id"]]["messages"]) == 2
    assert data[s["id"]]["messages"][0]["sender"] == "user"
    assert data[s["id"]]["messages"][1]["sender"] == "snn"


def test_reload_restores_sessions(tmp_path):
    """重启模拟：清空内存 → _load_sessions 恢复。"""
    _isolate(tmp_path)
    s = gc.create_session()
    gc._append(s, "user", "报销500")
    gc._append(s, "snn", "你好")

    # 模拟重启：清空内存，重新加载
    gc._sessions = {}
    gc._load_sessions()
    assert s["id"] in gc._sessions
    assert len(gc._sessions[s["id"]]["messages"]) == 2
    assert gc.get_session(s["id"])["messages"][0]["text"] == "报销500"


def test_save_is_atomic(tmp_path):
    """原子写：临时文件被 rename，不留 .tmp。"""
    _isolate(tmp_path)
    s = gc.create_session()
    gc._save_sessions()
    assert os.path.exists(gc._SESSIONS_PATH)
    assert not os.path.exists(gc._SESSIONS_PATH + ".tmp")


def test_max_sessions_trim(tmp_path, monkeypatch):
    """会话上限：超过 _MAX_SESSIONS 淘汰最旧。"""
    _isolate(tmp_path)
    monkeypatch.setattr(gc, "_MAX_SESSIONS", 3)
    ids = []
    for i in range(5):
        s = gc.create_session()
        ids.append(s["id"])
        gc._save_sessions()
    gc._trim_sessions()
    assert len(gc._sessions) <= 3
    # 最旧的被淘汰
    assert ids[0] not in gc._sessions
    assert ids[1] not in gc._sessions
    # 最新的保留
    assert ids[3] in gc._sessions
    assert ids[4] in gc._sessions


def test_load_invalid_file_ignored(tmp_path):
    """损坏文件：加载失败不崩溃，内存保持空。"""
    _isolate(tmp_path)
    with open(gc._SESSIONS_PATH, "w", encoding="utf-8") as f:
        f.write("{{{ not json")
    gc._sessions = {}
    gc._load_sessions()  # 不应抛异常
    assert gc._sessions == {}


def test_get_session_after_reload(tmp_path):
    """get_session 重启后仍可查询。"""
    _isolate(tmp_path)
    s = gc.create_session()
    gc._append(s, "user", "今天天气")
    gc._sessions = {}
    gc._load_sessions()
    assert gc.get_session(s["id"]) is not None

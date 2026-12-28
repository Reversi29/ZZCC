"""SNN 网络二进制存储：mmap 原地读写（阶段 2）。

在 netbin.py 的定长记录格式之上提供：

- **按 (src,tgt) / id 定位**：内存索引 + 文件偏移，改一条边只写它那 64 字节；
- **原地更新**：权重 / ewc / theta_ref 等字段写进 mmap，不再整体序列化；
- **预留槽**：边表与神经元表都留空槽（flags=0），新增记录直接写进去；
  删除打墓碑（flags 清位）并从边链表摘除，墓碑槽优先复用；
- **扩容**：槽位用尽时整体重写（按 grow 倍扩容）；
- **快照与回档**：事件驱动复制（保留最近 N 份），可回档到任意一份。

所有写操作都先重算该记录的 crc32，保证崩溃时坏记录能被加载器丢弃。
"""
from __future__ import annotations

import json
import mmap
import os
import shutil
import struct
import time
import zlib
from typing import Any, Dict, List, Optional, Tuple

import numpy as np

try:  # 包内导入
    from . import netbin as _nb
except ImportError:  # 直接当脚本跑
    import netbin as _nb  # type: ignore

_END = 0xFFFFFFFF
_FLAG_VALID = _nb._FLAG_VALID

# ── 与 netbin.py 的记录布局一一对应（偏移量见下方 assert）──
_EDGE_DTYPE = np.dtype([
    ("source", "<u4"), ("target", "<u4"), ("next", "<u4"),
    ("weight", "<f8"), ("ewc", "<f8"), ("fire_rate_ema", "<f8"),
    ("theta_ref", "<f8"), ("tau_ref", "<u2"), ("tau_cold_ref", "<u2"),
    ("step", "u1"), ("memory_stage", "u1"), ("flags", "u1"), ("pad", "u1"),
    ("receptor_code", "<u2"), ("prov_code", "<u2"), ("crc", "<u4"), ("pad2", "<u4"),
])
_NEURON_DTYPE = np.dtype([
    ("id", "<u4"), ("type_code", "<u2"), ("flags", "u1"), ("disclosed", "u1"),
    ("inh_code", "<u2"), ("threshold", "<f8"), ("decay", "<f8"),
    ("refractory", "<i4"), ("fire_count", "<u4"), ("last_fire_time", "<i4"),
    ("disclosure_evidence", "<f8"), ("share_priority", "<f8"),
    ("reason_code", "<u2"), ("label_code", "<u2"), ("edge_head", "<u4"),
    ("crc", "<u4"), ("pad", "<u4"), ("pad2", "<u2"),
])
assert _EDGE_DTYPE.itemsize == _nb.EDGE_REC, _EDGE_DTYPE.itemsize
assert _NEURON_DTYPE.itemsize == _nb.NEURON_REC, _NEURON_DTYPE.itemsize

# 字段 → (逻辑名, 打包格式, 记录内偏移)
_EDGE_FIELDS = {
    "weight": ("<d", 12), "ewc": ("<d", 20), "fire_rate_ema": ("<d", 28),
    "theta_ref": ("<d", 36), "tau_ref": ("<H", 44), "tau_cold_ref": ("<H", 46),
    "step": ("B", 48), "memory_stage": ("B", 49), "flags": ("B", 50),
    "receptor_code": ("<H", 52), "prov_code": ("<H", 54),
}
_NEURON_FIELDS = {
    "id": ("<I", 0), "type_code": ("<H", 4), "flags": ("B", 6), "disclosed": ("B", 7),
    "inh_code": ("<H", 8), "threshold": ("<d", 10), "decay": ("<d", 18),
    "refractory": ("<i", 26), "fire_count": ("<I", 30), "last_fire_time": ("<i", 34),
    "disclosure_evidence": ("<d", 38), "share_priority": ("<d", 46),
    "reason_code": ("<H", 54), "label_code": ("<H", 56), "edge_head": ("<I", 58),
}
# 逻辑字段名 → 记录字段名（字符串字段走字符串池码）
_EDGE_LOGICAL = {
    "weight": "weight", "ewc": "ewc", "fire_rate_ema": "fire_rate_ema",
    "theta_ref": "theta_ref", "tau_ref": "tau_ref", "tau_cold_ref": "tau_cold_ref",
    "step": "step", "memory_stage": "memory_stage",
    "receptor_type": "receptor_code", "provenance": "prov_code",
}
_NEURON_LOGICAL = {
    "type": "type_code", "disclosed": "disclosed", "inh_subtype": "inh_code",
    "threshold": "threshold", "decay": "decay", "refractory": "refractory",
    "fire_count": "fire_count", "last_fire_time": "last_fire_time",
    "disclosure_evidence": "disclosure_evidence", "share_priority": "share_priority",
    "disclosure_reason": "reason_code", "disclosure_label": "label_code",
}
_EDGE_STR = {"receptor_type", "provenance"}
_NEURON_STR = {"type", "inh_subtype", "disclosure_reason", "disclosure_label"}


class CapacityError(RuntimeError):
    """预留槽用尽，需要整体重写（compact）。"""


class NetStore:
    """mmap 打开的二进制网络。rw=False 时只读。"""

    def __init__(self, path: str, rw: bool = False):
        self.path = path
        self.rw = bool(rw)
        self._f = open(path, "rb" if not self.rw else "r+b")
        self.mm = mmap.mmap(
            self._f.fileno(), 0,
            access=mmap.ACCESS_WRITE if self.rw else mmap.ACCESS_READ,
        )
        h = _nb._read_header(self.mm)
        self.h = h
        self.neuron_off = h["neuron_off"]
        self.edge_off = h["edge_off"]
        self.nslots = max(0, (h["edge_off"] - h["neuron_off"]) // _nb.NEURON_REC)
        self.edge_count = int(h["edge_count"])
        self.edge_cap = int(h["edge_cap"])
        self.neuron_count = int(h["neuron_count"])
        self.num_neurons = int(h["num_neurons"])
        self.seq = int(h["seq"])
        self._pool = _nb._decode_pool(self.mm, h["strpool_off"], h["strpool_len"])
        self._pool_map = {s: i for i, s in enumerate(self._pool)}
        self.n = (np.frombuffer(self.mm, dtype=_NEURON_DTYPE, count=self.nslots,
                                offset=self.neuron_off)
                  if self.nslots else np.zeros(0, _NEURON_DTYPE))
        self.e = (np.frombuffer(self.mm, dtype=_EDGE_DTYPE, count=self.edge_cap,
                                offset=self.edge_off)
                  if self.edge_cap else np.zeros(0, _EDGE_DTYPE))
        self._idx: Optional[Dict[Tuple[int, int], int]] = None
        self._free: Optional[List[int]] = None      # 墓碑槽（< edge_count 且无效）
        self._cursor: int = self.edge_count          # 追加游标（>= edge_count 的空槽）
        self._dirty_header = False
        self._base: Optional[Dict[str, List]] = None  # 边字段的 Python 基线（快照比较用）

    def _baseline(self) -> Dict[str, List]:
        """边/神经元字段的 Python 列表副本（.tolist() 是 C 级转换，150k 条约 5ms）。

        为什么要 Python 列表：numpy 标量逐元素取值约 300ns/次，10 个字段 × 150k
        条就是 450ms；Python 列表取值约 40ns。建表一次 50ms，之后每次同步都省。
        """
        if self._base is None:
            e, n = self.e, self.n
            self._base = {
                "weight": e["weight"].tolist(), "ewc": e["ewc"].tolist(),
                "fire_rate_ema": e["fire_rate_ema"].tolist(),
                "theta_ref": e["theta_ref"].tolist(), "tau_ref": e["tau_ref"].tolist(),
                "tau_cold_ref": e["tau_cold_ref"].tolist(), "step": e["step"].tolist(),
                "memory_stage": e["memory_stage"].tolist(),
                "receptor_code": e["receptor_code"].tolist(),
                "prov_code": e["prov_code"].tolist(),
                "n_threshold": n["threshold"].tolist(), "n_decay": n["decay"].tolist(),
                "n_refractory": n["refractory"].tolist(),
                "n_fire_count": n["fire_count"].tolist(),
                "n_last_fire_time": n["last_fire_time"].tolist(),
                "n_disclosure_evidence": n["disclosure_evidence"].tolist(),
                "n_share_priority": n["share_priority"].tolist(),
                "n_type_code": n["type_code"].tolist(),
                "n_disclosed": n["disclosed"].tolist(),
                "n_inh_code": n["inh_code"].tolist(),
                "n_reason_code": n["reason_code"].tolist(),
                "n_label_code": n["label_code"].tolist(),
            }
        return self._base

    def _refresh_base_edge(self, i: int) -> None:
        b = self._base
        if b is None:
            return
        e = self.e
        b["weight"][i] = float(e["weight"][i]); b["ewc"][i] = float(e["ewc"][i])
        b["fire_rate_ema"][i] = float(e["fire_rate_ema"][i])
        b["theta_ref"][i] = float(e["theta_ref"][i]); b["tau_ref"][i] = int(e["tau_ref"][i])
        b["tau_cold_ref"][i] = int(e["tau_cold_ref"][i]); b["step"][i] = int(e["step"][i])
        b["memory_stage"][i] = int(e["memory_stage"][i])
        b["receptor_code"][i] = int(e["receptor_code"][i]); b["prov_code"][i] = int(e["prov_code"][i])

    def _refresh_base_neuron(self, slot: int) -> None:
        b = self._base
        if b is None:
            return
        n = self.n
        b["n_threshold"][slot] = float(n["threshold"][slot]); b["n_decay"][slot] = float(n["decay"][slot])
        b["n_refractory"][slot] = int(n["refractory"][slot])
        b["n_fire_count"][slot] = int(n["fire_count"][slot])
        b["n_last_fire_time"][slot] = int(n["last_fire_time"][slot])
        b["n_disclosure_evidence"][slot] = float(n["disclosure_evidence"][slot])
        b["n_share_priority"][slot] = float(n["share_priority"][slot])
        b["n_type_code"][slot] = int(n["type_code"][slot]); b["n_disclosed"][slot] = int(n["disclosed"][slot])
        b["n_inh_code"][slot] = int(n["inh_code"][slot])
        b["n_reason_code"][slot] = int(n["reason_code"][slot]); b["n_label_code"][slot] = int(n["label_code"][slot])

    # ───────────────────────── 索引 ─────────────────────────

    def index(self) -> Dict[Tuple[int, int], int]:
        """(src,tgt) → 边记录下标。首次调用时扫描边表建立。"""
        if self._idx is None:
            if self.edge_cap:
                fl = self.e["flags"] & _FLAG_VALID
                valid = np.nonzero(fl)[0]
                src, tgt = self.e["source"], self.e["target"]
                self._idx = {(int(src[i]), int(tgt[i])): int(i) for i in valid}
                self._free = [int(i) for i in range(self.edge_count) if not fl[i]]
            else:
                self._idx, self._free = {}, []
        return self._idx

    def stats(self) -> Dict[str, Any]:
        self.index()
        tomb = len(self._free or [])
        return {
            "neurons": self.neuron_count, "nslots": self.nslots,
            "edges": len(self._idx or {}), "edge_count": self.edge_count,
            "edge_cap": self.edge_cap, "tombstones": tomb,
            "tombstone_ratio": (tomb / self.edge_count) if self.edge_count else 0.0,
            "seq": self.seq, "rw": self.rw, "path": self.path,
        }

    # ───────────────────────── 读 ─────────────────────────

    def _edge_dict(self, i: int) -> Dict[str, Any]:
        r = self.e[i]
        pool = self._pool
        return {
            "source": int(r["source"]), "target": int(r["target"]),
            "weight": float(r["weight"]), "step": int(r["step"]),
            "provenance": pool[int(r["prov_code"])] if r["prov_code"] < len(pool) else "native",
            "ewc": float(r["ewc"]), "fire_rate_ema": float(r["fire_rate_ema"]),
            "theta_ref": float(r["theta_ref"]), "tau_ref": int(r["tau_ref"]),
            "tau_cold_ref": int(r["tau_cold_ref"]),
            "receptor_type": pool[int(r["receptor_code"])] if r["receptor_code"] < len(pool) else "none",
            "memory_stage": int(r["memory_stage"]),
        }

    def get_edge(self, src: int, tgt: int) -> Optional[Dict[str, Any]]:
        i = self.index().get((int(src), int(tgt)))
        return None if i is None else self._edge_dict(i)

    def _neuron_dict(self, slot: int) -> Dict[str, Any]:
        r = self.n[slot]
        pool = self._pool
        return {
            "id": int(r["id"]),
            "type": pool[int(r["type_code"])] if r["type_code"] < len(pool) else "exc",
            "threshold": float(r["threshold"]), "decay": float(r["decay"]),
            "refractory": int(r["refractory"]), "fire_count": int(r["fire_count"]),
            "last_fire_time": int(r["last_fire_time"]),
            "disclosed": bool(r["disclosed"]),
            "disclosure_reason": pool[int(r["reason_code"])] if r["reason_code"] < len(pool) else "",
            "disclosure_label": pool[int(r["label_code"])] if r["label_code"] < len(pool) else "",
            "disclosure_evidence": float(r["disclosure_evidence"]),
            "share_priority": float(r["share_priority"]),
            "inh_subtype": pool[int(r["inh_code"])] if r["inh_code"] < len(pool) else "pv",
        }

    def get_neuron(self, nid: int) -> Optional[Dict[str, Any]]:
        if nid < 0 or nid >= self.nslots or not (self.n[nid]["flags"] & _FLAG_VALID):
            return None
        return self._neuron_dict(int(nid))

    def lookup_edge(self, src: int, tgt: int) -> Optional[Dict[str, Any]]:
        """沿边链表查（校验链表结构与索引一致；调试/验证用）。"""
        if src >= self.nslots:
            return None
        i = int(self.n[src]["edge_head"])
        hops = 0
        while i != _END and i < self.edge_cap:
            r = self.e[i]
            if (r["flags"] & _FLAG_VALID) and int(r["target"]) == tgt:
                d = self._edge_dict(i)
                d["hops"] = hops
                return d
            i = int(r["next"])
            hops += 1
        return None

    # ───────────────────────── 写 ─────────────────────────

    def _require_rw(self) -> None:
        if not self.rw:
            raise RuntimeError("NetStore 以只读方式打开，不能写")

    def _finish_edge(self, i: int, rec: bytearray) -> None:
        crc = zlib.crc32(rec[:_nb._EDGE_CRC_OFF]) & 0xFFFFFFFF
        struct.pack_into("<I", rec, _nb._EDGE_CRC_OFF, crc)
        off = self.edge_off + i * _nb.EDGE_REC
        self.mm[off:off + _nb.EDGE_REC] = rec
        self._refresh_base_edge(i)

    def _finish_neuron(self, slot: int, rec: bytearray) -> None:
        crc = zlib.crc32(rec[:_nb._NEURON_CRC_OFF]) & 0xFFFFFFFF
        struct.pack_into("<I", rec, _nb._NEURON_CRC_OFF, crc)
        off = self.neuron_off + slot * _nb.NEURON_REC
        self.mm[off:off + _nb.NEURON_REC] = rec
        self._refresh_base_neuron(slot)

    def _edge_rec(self, i: int) -> bytearray:
        off = self.edge_off + i * _nb.EDGE_REC
        return bytearray(self.mm[off:off + _nb.EDGE_REC])

    def _neuron_rec(self, slot: int) -> bytearray:
        off = self.neuron_off + slot * _nb.NEURON_REC
        return bytearray(self.mm[off:off + _nb.NEURON_REC])

    def update_edge(self, src: int, tgt: int, **fields: Any) -> bool:
        """原地改一条边的若干字段。返回 False 表示边不存在。"""
        self._require_rw()
        i = self.index().get((int(src), int(tgt)))
        if i is None:
            return False
        rec = self._edge_rec(i)
        self._apply(rec, fields, _EDGE_LOGICAL, _EDGE_FIELDS, _EDGE_STR)
        self._finish_edge(i, rec)
        return True

    def update_neuron(self, nid: int, **fields: Any) -> bool:
        self._require_rw()
        if nid < 0 or nid >= self.nslots or not (self.n[nid]["flags"] & _FLAG_VALID):
            return False
        rec = self._neuron_rec(nid)
        self._apply(rec, fields, _NEURON_LOGICAL, _NEURON_FIELDS, _NEURON_STR)
        self._finish_neuron(nid, rec)
        return True

    def _apply(self, rec: bytearray, fields: Dict[str, Any],
               logical: Dict[str, str], spec: Dict[str, Tuple[str, int]],
               str_fields: set) -> None:
        for k, v in fields.items():
            name = logical.get(k)
            if name is None:
                raise KeyError("unknown field %r" % k)
            fmt, off = spec[name]
            if k in str_fields:
                v = self._pool_map.get(str(v))
                if v is None:
                    raise CapacityError("string pool miss: %r（需整体重写）" % (fields[k],))
            if fmt in ("B", "H", "<H", "<I", "<i"):
                v = int(v)
            else:
                v = float(v)
            struct.pack_into(fmt, rec, off, v)

    # ── 新增 / 删除 ──

    def _alloc_edge_slot(self) -> int:
        self.index()
        if self._free:
            slot = self._free.pop()
        else:
            slot = self._cursor
            while slot < self.edge_cap and (int(self.e["flags"][slot]) & _FLAG_VALID):
                slot += 1
            if slot >= self.edge_cap:
                raise CapacityError("edge table full (%d slots)" % self.edge_cap)
            self._cursor = slot + 1
        # 清空槽位（复用墓碑时残留 next/flags）
        off = self.edge_off + slot * _nb.EDGE_REC
        self.mm[off:off + _nb.EDGE_REC] = b"\x00" * _nb.EDGE_REC
        return slot

    def add_edge(self, src: int, tgt: int, **fields: Any) -> int:
        """新增一条边（已存在则原地更新）。返回记录下标。"""
        self._require_rw()
        src, tgt = int(src), int(tgt)
        idx = self.index()
        i = idx.get((src, tgt))
        if i is not None:
            self.update_edge(src, tgt, **fields)
            return i
        if src < 0 or src >= self.nslots:
            raise CapacityError("source %d 超出神经元表 (%d 槽)" % (src, self.nslots))
        slot = self._alloc_edge_slot()
        rec = bytearray(_nb.EDGE_REC)
        head = int(self.n[src]["edge_head"])
        struct.pack_into("<I I I", rec, 0, src, tgt, head)
        struct.pack_into("<d d d d", rec, 12, float(fields.get("weight", 1.0)),
                         float(fields.get("ewc", 0.0)),
                         float(fields.get("fire_rate_ema", 0.0)),
                         float(fields.get("theta_ref", 0.0)))
        struct.pack_into("<H H", rec, 44, int(fields.get("tau_ref", 40)),
                         int(fields.get("tau_cold_ref", 500)))
        struct.pack_into("<B B B", rec, 48, int(fields.get("step", 1)),
                         int(fields.get("memory_stage", 0)), _FLAG_VALID)
        rest = {k: v for k, v in fields.items()
                if k in ("receptor_type", "provenance")}
        rest.setdefault("receptor_type", "none")
        rest.setdefault("provenance", "native")
        self._apply(rec, rest, _EDGE_LOGICAL, _EDGE_FIELDS, _EDGE_STR)
        self._finish_edge(slot, rec)
        # 头插：src 的 edge_head 指向新边
        self._set_edge_head(src, slot)
        idx[(src, tgt)] = slot
        if slot >= self.edge_count:
            self.edge_count = slot + 1
            self._dirty_header = True
        return slot

    def remove_edge(self, src: int, tgt: int) -> bool:
        """打墓碑 + 从边链表摘除。"""
        self._require_rw()
        src, tgt = int(src), int(tgt)
        idx = self.index()
        i = idx.pop((src, tgt), None)
        if i is None:
            return False
        # 链表摘除
        head = int(self.n[src]["edge_head"])
        nxt = int(self.e["next"][i])
        if head == i:
            self._set_edge_head(src, nxt)
        else:
            p, prev = head, -1
            while p != _END and p < self.edge_cap:
                if int(self.e["next"][p]) == i:
                    prev = p
                    break
                p = int(self.e["next"][p])
            if prev < 0:
                idx[(src, tgt)] = i   # 链表不一致：回滚索引，避免误删
                return False
            rec = self._edge_rec(prev)
            struct.pack_into("<I", rec, 8, nxt)
            self._finish_edge(prev, rec)
        rec = self._edge_rec(i)
        rec[50] = rec[50] & (~_FLAG_VALID & 0xFF)
        self._finish_edge(i, rec)
        self._free.append(i)
        return True

    def add_neuron(self, nid: int, **fields: Any) -> int:
        self._require_rw()
        nid = int(nid)
        if nid < 0 or nid >= self.nslots:
            raise CapacityError("neuron %d 超出预留槽 (%d)" % (nid, self.nslots))
        _was_valid = bool(int(self.n[nid]["flags"]) & _FLAG_VALID)
        rec = self._neuron_rec(nid)
        # 注意：id 不是存储字段（槽位下标就是 id），_NEURON_LOGICAL 里没有它，
        # 带上会被 _apply 判成 unknown field —— 曾导致「新增神经元必失败」
        # （snn: 增量写失败，改整体重写 ("unknown field 'id'")）。
        base = {
            "type": fields.get("type", "exc"), "disclosed": 1 if fields.get("disclosed") else 0,
            "inh_subtype": fields.get("inh_subtype", "pv"),
            "threshold": float(fields.get("threshold", 1.0)),
            "decay": float(fields.get("decay", 0.95)),
            "refractory": int(fields.get("refractory", 3)),
            "fire_count": int(fields.get("fire_count", 0)),
            "last_fire_time": int(fields.get("last_fire_time", -999)),
            "disclosure_evidence": float(fields.get("disclosure_evidence", 0.0)),
            "share_priority": float(fields.get("share_priority", 0.0)),
            "disclosure_reason": fields.get("disclosure_reason", ""),
            "disclosure_label": fields.get("disclosure_label", ""),
        }
        self._apply(rec, base, _NEURON_LOGICAL, _NEURON_FIELDS, _NEURON_STR)
        struct.pack_into("<I", rec, 0, nid)
        struct.pack_into("<B", rec, 6, _FLAG_VALID)
        struct.pack_into("<I", rec, 58, _END)   # edge_head 空
        self._finish_neuron(nid, rec)
        if not _was_valid:
            self.neuron_count += 1
            self._dirty_header = True
        self.num_neurons = max(self.num_neurons, nid + 1)
        return nid

    def remove_neuron(self, nid: int) -> bool:
        self._require_rw()
        nid = int(nid)
        if nid < 0 or nid >= self.nslots or not (self.n[nid]["flags"] & _FLAG_VALID):
            return False
        rec = self._neuron_rec(nid)
        rec[6] = rec[6] & (~_FLAG_VALID & 0xFF)
        self._finish_neuron(nid, rec)
        self.neuron_count -= 1
        self._dirty_header = True
        return True

    # ── 头指针 / 头部 ──

    def _set_edge_head(self, nid: int, val: int) -> None:
        rec = self._neuron_rec(nid)
        struct.pack_into("<I", rec, 58, int(val))
        self._finish_neuron(nid, rec)

    def _write_header(self) -> None:
        hdr = bytearray(_nb.HEADER_SIZE)
        _nb._HEADER_FMT.pack_into(
            hdr, 0, _nb.MAGIC, _nb.VERSION, 0, self.seq,
            self.num_neurons, self.neuron_count, self.edge_count, self.edge_cap,
            self.h["neuron_off"], self.h["edge_off"], self.h["strpool_off"],
            self.h["strpool_len"], self.h["meta_off"], self.h["meta_len"], 0,
        )
        crc = zlib.crc32(bytes(hdr[:_nb._HEADER_CRC_OFF])) & 0xFFFFFFFF
        struct.pack_into("<I", hdr, _nb._HEADER_CRC_OFF, crc)
        self.mm[0:_nb.HEADER_SIZE] = hdr
        self._dirty_header = False

    def meta_capacity(self) -> int:
        """meta 区可用字节数 = 文件大小 - meta_off（含预留区）。"""
        return max(0, self.mm.size() - self.h["meta_off"])

    def write_meta(self, meta: Dict[str, Any]) -> int:
        """把 meta JSON 原地写进 meta 区。

        meta 区在文件末尾，容量 = 文件大小 - meta_off（write_bin 的
        meta_reserve 提供预留）。新 JSON 超出容量抛 CapacityError，
        调用方应回退整体重写（compact / write_bin）。
        """
        self._require_rw()
        buf = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        cap = self.meta_capacity()
        if len(buf) > cap:
            raise CapacityError("meta area full (%d > %d bytes)" % (len(buf), cap))
        off = self.h["meta_off"]
        old_len = self.h["meta_len"]
        self.mm[off:off + len(buf)] = buf
        if len(buf) < old_len:   # 清掉旧内容尾部（读取只按 meta_len，纯整洁）
            self.mm[off + len(buf):off + old_len] = b"\x00" * (old_len - len(buf))
        self.h["meta_len"] = len(buf)
        self._dirty_header = True
        return len(buf)

    def flush(self, fsync: bool = True, bump_seq: bool = True) -> None:
        if not self.rw:
            return
        if bump_seq:
            self.seq += 1
            self._dirty_header = True
        if self._dirty_header:
            self._write_header()
        self.mm.flush()
        if fsync:
            os.fsync(self._f.fileno())

    def close(self, flush: bool = True) -> None:
        try:
            if self.rw and flush:
                self.flush()
        finally:
            # numpy 视图持有 mmap 的导出指针，先释放再 close，否则 BufferError
            self.n = None
            self.e = None
            self._idx = None
            self._free = None
            try:
                self.mm.close()
            finally:
                self._f.close()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


# ───────────────────────── 整体重写 / 快照 / 回档 ─────────────────────────


def should_compact(store: NetStore, threshold: float = 0.30) -> bool:
    """墓碑占比超过阈值（默认 30%）→ 建议压实。"""
    if not store.edge_count:
        return False
    store.index()
    return (len(store._free or []) / store.edge_count) > threshold


def compact(path: str, grow: float = 1.2, edge_headroom: int = 4096,
            neuron_headroom: int = 2048, fsync: bool = True,
            meta_reserve: Optional[int] = None) -> Dict[str, Any]:
    """压实：丢掉墓碑、按 grow 倍扩容后整体重写（原子替换）。

    调用前请先 close() 对应的 NetStore。
    meta_reserve=None 时按当前 meta 体积的 50%（至少 256KB）预留。
    """
    data = _nb.read_bin(path, verify=True)
    data.pop("_bin_bad_records", None)
    n_edges = len(data.get("edges") or [])
    n_neurons = len(data.get("neurons") or [])
    e_head = max(edge_headroom, int(n_edges * (grow - 1.0)))
    n_head = max(neuron_headroom, int(n_neurons * (grow - 1.0)))
    if meta_reserve is None:
        _mb = json.dumps({k: v for k, v in data.items() if k not in ("neurons", "edges")},
                         ensure_ascii=False, separators=(",", ":"))
        meta_reserve = max(262144, int(len(_mb) * 0.5))
    info = _nb.write_bin(path, data, seq=int(_nb.inspect(path)["seq"]), fsync=fsync,
                         edge_headroom=e_head, neuron_headroom=n_head,
                         meta_reserve=meta_reserve)
    info["edge_headroom"] = e_head
    info["neuron_headroom"] = n_head
    return info


def snapshot(bin_path: str, keep: int = 3, tag: str = "") -> str:
    """复制一份快照：<bin>.bak.<ts>[.tag]，只保留最近 keep 份。"""
    ts = time.strftime("%Y%m%d-%H%M%S")
    dst = "%s.bak.%s%s" % (bin_path, ts, ("." + tag) if tag else "")
    tmp = dst + ".tmp"
    shutil.copy2(bin_path, tmp)
    os.replace(tmp, dst)
    # 清理超出 keep 的旧快照
    d = os.path.dirname(os.path.abspath(bin_path)) or "."
    base = os.path.basename(bin_path) + ".bak."
    baks = sorted(f for f in os.listdir(d) if f.startswith(base) and not f.endswith(".tmp"))
    for f in baks[:-keep] if keep > 0 else []:
        try:
            os.unlink(os.path.join(d, f))
        except OSError:
            pass
    return dst


def list_snapshots(bin_path: str) -> List[str]:
    d = os.path.dirname(os.path.abspath(bin_path)) or "."
    base = os.path.basename(bin_path) + ".bak."
    return sorted(os.path.join(d, f) for f in os.listdir(d)
                  if f.startswith(base) and not f.endswith(".tmp"))


def rollback(bin_path: str, which: Optional[str] = None) -> str:
    """回档：用指定（默认最新）快照覆盖当前存档。返回所用快照路径。"""
    snaps = list_snapshots(bin_path)
    if not snaps:
        raise FileNotFoundError("no snapshot for %s" % bin_path)
    src = which if which else snaps[-1]
    if not os.path.exists(src):
        raise FileNotFoundError(src)
    tmp = bin_path + ".rb.tmp"
    shutil.copy2(src, tmp)
    os.replace(tmp, bin_path)
    return src


# ───────────────────────── 与内存网络同步 ─────────────────────────


def sync_from_snn(store: NetStore, snn: Any, flush: bool = True) -> Dict[str, int]:
    """把内存网络里「变了的」记录原地写回 store（阶段 2 的增量写）。

    - 神经元：按 id 对齐，比较 12 个字段，变了才写那 72 字节；
    - 边：按 (src,tgt) 查索引，比较 10 个字段，变了写那 64 字节；
    - 新增边 / 神经元：写进预留槽（墓碑优先）；容量不足抛 CapacityError，
      调用方应回退到整体重写（compact / write_bin）。

    比较走 store._baseline() 的 Python 列表（.tolist() 建表），避免 numpy
    标量逐元素取值的高开销；150k 条边的一次全量比较约 0.1s。

    边记录的 ewc 取 `snn._ewc_importance.get((src,tgt), conn.ewc)`，与
    SNN.to_dict() 同口径；最后把 meta 区（_meta_dict()）原地重写。

    返回 {"neurons_written","edges_written","edges_added","edges_removed",
          "neurons_added","neurons_removed","meta_bytes"}。
    """
    idx = store.index()
    pool = store._pool_map
    b = store._baseline()
    out = {"neurons_written": 0, "neurons_added": 0, "neurons_removed": 0,
           "edges_written": 0, "edges_added": 0, "edges_removed": 0,
           "meta_bytes": 0}
    # 边记录里的 ewc 必须与 to_dict() 同口径：优先 _ewc_importance（运行时
    # EWC 固化只更新它、不回写 conn.ewc），否则增量写会和 JSON 不一致。
    ewc_map = getattr(snn, "_ewc_importance", None) or {}

    b_nt = b["n_threshold"]; b_nd = b["n_decay"]; b_nr = b["n_refractory"]
    b_nf = b["n_fire_count"]; b_nl = b["n_last_fire_time"]
    b_ne = b["n_disclosure_evidence"]; b_ns = b["n_share_priority"]
    b_nty = b["n_type_code"]; b_ndi = b["n_disclosed"]; b_ni = b["n_inh_code"]
    b_nre = b["n_reason_code"]; b_nla = b["n_label_code"]

    # ── 神经元 ──
    seen_n = set()
    for nd in snn.neurons:
        nid = int(nd.id)
        seen_n.add(nid)
        if nid >= store.nslots:
            raise CapacityError("neuron %d 超出预留槽" % nid)
        _nt = getattr(nd.neuron_type, "value", nd.neuron_type)
        _tc = pool.get(_nt, -1)
        _ic = pool.get(nd.inh_subtype, -1)
        _rc = pool.get(nd.disclosure_reason, -1)
        _lc = pool.get(nd.disclosure_label, -1)
        if not (int(store.n["flags"][nid]) & _FLAG_VALID):
            store.add_neuron(nid, type=_nt, disclosed=nd.disclosed,
                             inh_subtype=nd.inh_subtype, threshold=nd.threshold,
                             decay=nd.decay, refractory=nd.refractory,
                             fire_count=nd.fire_count, last_fire_time=nd.last_fire_time,
                             disclosure_evidence=nd.disclosure_evidence,
                             share_priority=nd.share_priority,
                             disclosure_reason=nd.disclosure_reason,
                             disclosure_label=nd.disclosure_label)
            out["neurons_added"] += 1
            continue
        if (nd.threshold == b_nt[nid] and nd.decay == b_nd[nid]
                and nd.refractory == b_nr[nid] and nd.fire_count == b_nf[nid]
                and nd.last_fire_time == b_nl[nid]
                and nd.disclosure_evidence == b_ne[nid]
                and nd.share_priority == b_ns[nid]
                and _tc == b_nty[nid] and (1 if nd.disclosed else 0) == b_ndi[nid]
                and _ic == b_ni[nid] and _rc == b_nre[nid] and _lc == b_nla[nid]):
            continue
        store.update_neuron(nid, type=_nt, disclosed=nd.disclosed,
                            inh_subtype=nd.inh_subtype, threshold=nd.threshold,
                            decay=nd.decay, refractory=nd.refractory,
                            fire_count=nd.fire_count, last_fire_time=nd.last_fire_time,
                            disclosure_evidence=nd.disclosure_evidence,
                            share_priority=nd.share_priority,
                            disclosure_reason=nd.disclosure_reason,
                            disclosure_label=nd.disclosure_label)
        out["neurons_written"] += 1
    # 删除的神经元（按 flags 扫一遍）
    if store.nslots:
        fl = store.n["flags"] & _FLAG_VALID
        for slot in np.nonzero(fl)[0]:
            if int(slot) not in seen_n:
                store.remove_neuron(int(slot))
                out["neurons_removed"] += 1

    # ── 边 ──
    b_w = b["weight"]; b_ewc = b["ewc"]; b_fre = b["fire_rate_ema"]
    b_th = b["theta_ref"]; b_tr = b["tau_ref"]; b_tc = b["tau_cold_ref"]
    b_st = b["step"]; b_ms = b["memory_stage"]
    b_rc = b["receptor_code"]; b_pv = b["prov_code"]
    live = len(idx)
    seen_e = 0
    for src, row in snn.out_edges.items():
        for tgt, conn in row.items():
            seen_e += 1
            i = idx.get((src, tgt))
            w = conn.weight
            ew = ewc_map.get((src, tgt), conn.ewc)
            if i is None:
                store.add_edge(src, tgt, weight=w, ewc=ew,
                               fire_rate_ema=conn.fire_rate_ema,
                               theta_ref=conn.theta_ref, tau_ref=conn.tau_ref,
                               tau_cold_ref=conn.tau_cold_ref, step=conn.step,
                               memory_stage=conn.memory_stage,
                               receptor_type=conn.receptor_type,
                               provenance=conn.provenance)
                out["edges_added"] += 1
                continue
            if (w == b_w[i] and ew == b_ewc[i]
                    and conn.fire_rate_ema == b_fre[i] and conn.theta_ref == b_th[i]
                    and conn.tau_ref == b_tr[i] and conn.tau_cold_ref == b_tc[i]
                    and conn.step == b_st[i] and conn.memory_stage == b_ms[i]
                    and pool.get(conn.receptor_type, -1) == b_rc[i]
                    and pool.get(conn.provenance, -1) == b_pv[i]):
                continue
            store.update_edge(src, tgt, weight=w, ewc=ew,
                              fire_rate_ema=conn.fire_rate_ema,
                              theta_ref=conn.theta_ref, tau_ref=conn.tau_ref,
                              tau_cold_ref=conn.tau_cold_ref, step=conn.step,
                              memory_stage=conn.memory_stage,
                              receptor_type=conn.receptor_type,
                              provenance=conn.provenance)
            out["edges_written"] += 1
    if seen_e - out["edges_added"] < live:
        # 有边被删（数量对不上才扫，避免每次全量扫描）。
        # 注意要减掉本轮新增的，否则「加得比删得多」时会漏判。
        for (s, t) in list(idx.keys()):
            row = snn.out_edges.get(s)
            if row is None or t not in row:
                store.remove_edge(s, t)
                out["edges_removed"] += 1

    # ── meta 区（ewc_importance / sustained_fire_log / registered_at …）──
    _md = getattr(snn, "_meta_dict", None)
    if _md is not None:
        out["meta_bytes"] = store.write_meta(_md())

    if flush:
        store.flush()
    return out


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="SNN netstore: mmap 原地读写")
    sub = ap.add_subparsers(dest="cmd", required=True)
    p = sub.add_parser("stats"); p.add_argument("bin_path")
    p = sub.add_parser("snapshot"); p.add_argument("bin_path"); p.add_argument("--keep", type=int, default=3); p.add_argument("--tag", default="")
    p = sub.add_parser("snapshots"); p.add_argument("bin_path")
    p = sub.add_parser("rollback"); p.add_argument("bin_path"); p.add_argument("--which", default=None)
    p = sub.add_parser("compact"); p.add_argument("bin_path"); p.add_argument("--grow", type=float, default=1.5)
    a = ap.parse_args()
    if a.cmd == "stats":
        with NetStore(a.bin_path) as s:
            print(json.dumps(s.stats(), ensure_ascii=False, indent=2))
    elif a.cmd == "snapshot":
        print(snapshot(a.bin_path, keep=a.keep, tag=a.tag))
    elif a.cmd == "snapshots":
        print("\n".join(list_snapshots(a.bin_path)))
    elif a.cmd == "rollback":
        print("restored from", rollback(a.bin_path, a.which))
    elif a.cmd == "compact":
        print(json.dumps(compact(a.bin_path, grow=a.grow), ensure_ascii=False, indent=2))

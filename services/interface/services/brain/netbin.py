"""SNN 网络二进制存储（定长记录 + 偏移索引）v1。

设计目标（2026-12-28）：
- 随机寻址：记录定长，按 (id * REC_SIZE + 表偏移) 直接定位，不再整体序列化；
- 体积：神经元 72B/条、边 64B/条，约为 JSON（紧凑）的 1/6；
- 索引：每个神经元一条边链表（edge_head + next），平均度 3.3，
  按 (src, tgt) 查只需几跳；新增边 O(1) 插头，删除打墓碑（flags bit0）；
- 崩溃保护：每条记录带 crc32，加载时校验，坏记录丢弃（不会读到撕裂数据）。

文件布局（全部小端）：
    [0, 128)            header（magic/version/seq/计数/各段偏移/crc）
    neuron_off          神经元表：num_neurons * NEURON_REC(72)
    edge_off            边表：    edge_cap * EDGE_REC(64)
    strpool_off         字符串池：u32 count + count*(u16 len + utf8 bytes)
    meta_off            元数据 JSON（除 neurons/edges 外的全部顶层键）

本模块只做「整体写入 / 整体读取」（阶段 1）。阶段 2 会在其上做 mmap 原地写。
"""
from __future__ import annotations

import json
import mmap
import os
import struct
import tempfile
import zlib
from typing import Any, Dict, List, Optional

MAGIC = b"SNNBN001"
VERSION = 1

HEADER_SIZE = 128
NEURON_REC = 72
EDGE_REC = 64

# 字符串池码 0 恒为空串；provenance / receptor_type / inh_subtype /
# disclosure_reason / disclosure_label / neuron type 都走池，不硬编码枚举。
_HEADER_FMT = struct.Struct("<8s I I Q I I I I Q Q Q Q Q Q I 36x")
_NEURON_FMT = struct.Struct("<I H B B H d d i I i d d H H I I 6x")
_EDGE_FMT = struct.Struct("<I I I d d d d H H B B B B H H I 4x")

assert _HEADER_FMT.size == HEADER_SIZE
assert _NEURON_FMT.size == NEURON_REC, _NEURON_FMT.size
assert _EDGE_FMT.size == EDGE_REC, _EDGE_FMT.size

# crc 字段在记录内的偏移（crc 覆盖它之前的全部字节）
_NEURON_CRC_OFF = 62
_EDGE_CRC_OFF = 56
_HEADER_CRC_OFF = 88

_END = 0xFFFFFFFF  # 链表结尾哨兵
_FLAG_VALID = 0x01


class _StrPool:
    """字符串池：值 → u16 码（0 为空串）。"""

    def __init__(self) -> None:
        self._map: Dict[str, int] = {"": 0}
        self._list: List[str] = [""]

    def code(self, s: Any) -> int:
        if not isinstance(s, str):
            s = "" if s is None else str(s)
        c = self._map.get(s)
        if c is None:
            c = len(self._list)
            if c > 0xFFFF:
                raise ValueError("string pool overflow (>65535 entries)")
            self._list.append(s)
            self._map[s] = c
        return c

    def encode(self) -> bytes:
        out = bytearray(struct.pack("<I", len(self._list)))
        for s in self._list:
            b = s.encode("utf-8")
            if len(b) > 0xFFFF:
                raise ValueError("string too long for pool entry")
            out += struct.pack("<H", len(b))
            out += b
        return bytes(out)


def _decode_pool(buf, off: int, length: int) -> List[str]:
    if length <= 0:
        return [""]
    n = struct.unpack_from("<I", buf, off)[0]
    p = off + 4
    out: List[str] = []
    for _ in range(n):
        ln = struct.unpack_from("<H", buf, p)[0]
        p += 2
        out.append(bytes(buf[p:p + ln]).decode("utf-8"))
        p += ln
    return out


# ──────────────────────────── 写入 ────────────────────────────


def write_bin(path: str, data: Dict[str, Any], seq: int = 0,
              fsync: bool = True, edge_headroom: int = 0,
              neuron_headroom: int = 0, meta_reserve: int = 0) -> Dict[str, Any]:
    """把 to_dict() 结构的字典写成二进制文件（临时文件 + 原子替换）。

    Args:
        path: 目标文件
        data: SNN.to_dict() 的返回结构
        seq: 保存序号（写入 header，便于后续增量/回滚定位）
        fsync: 是否 fsync 落盘
        edge_headroom: 边表预留空槽数（阶段 2 原地追加用；空槽 flags=0，
            读取时跳过，不占 edge_count）
        neuron_headroom: 神经元表预留空槽数
        meta_reserve: meta 区尾部预留字节（阶段 2 原地重写 meta 用）。
            预留区不计入 meta_len，读回只按 meta_len 解析 JSON；
            容量 = 文件大小 - meta_off，超出即需整体重写。

    Returns:
        {"path", "bytes", "neurons", "edges", "strings", "meta_bytes"}
    """
    neurons = data.get("neurons") or []
    edges = data.get("edges") or []

    num_neurons = int(data.get("num_neurons") or len(neurons))
    max_id = -1
    for n in neurons:
        nid = int(n.get("id", -1))
        if nid > max_id:
            max_id = nid
    # 槽位数只用于定位表长（空洞不占 neurons 列表）；真实神经元数以
    # neuron_count 为准，两者不可混用（否则有空洞时读回会凭空多出空神经元）
    nslots = max(num_neurons, max_id + 1) + max(0, int(neuron_headroom))
    if nslots <= 0:
        nslots = 0

    pool = _StrPool()

    # ── 边表：按 source 串成链表（头插），记录里存 next ──
    heads: Dict[int, int] = {}
    edge_count = len(edges)
    edge_cap = edge_count + max(0, int(edge_headroom))
    ebuf = bytearray(edge_cap * EDGE_REC)
    for i, e in enumerate(edges):
        src = int(e["source"])
        tgt = int(e["target"])
        nxt = heads.get(src, _END)
        heads[src] = i
        _EDGE_FMT.pack_into(
            ebuf, i * EDGE_REC,
            src, tgt, nxt,
            float(e.get("weight", 1.0)),
            float(e.get("ewc", 0.0)),
            float(e.get("fire_rate_ema", 0.0)),
            float(e.get("theta_ref", 0.0)),
            int(e.get("tau_ref", 40)),
            int(e.get("tau_cold_ref", 500)),
            int(e.get("step", 1)),
            int(e.get("memory_stage", 0)),
            _FLAG_VALID,
            0,
            pool.code(e.get("receptor_type", "none")),
            pool.code(e.get("provenance", "native")),
            0,  # crc 占位
        )
        crc = zlib.crc32(ebuf[i * EDGE_REC:i * EDGE_REC + _EDGE_CRC_OFF]) & 0xFFFFFFFF
        struct.pack_into("<I", ebuf, i * EDGE_REC + _EDGE_CRC_OFF, crc)

    # ── 神经元表：按 id 定长索引 ──
    nbuf = bytearray(nslots * NEURON_REC)
    for n in neurons:
        nid = int(n.get("id", -1))
        if nid < 0 or nid >= nslots:
            continue
        _NEURON_FMT.pack_into(
            nbuf, nid * NEURON_REC,
            nid,
            pool.code(n.get("type", "exc")),
            _FLAG_VALID,  # flags：bit0 有效位（空槽/墓碑为 0）
            1 if n.get("disclosed") else 0,
            pool.code(n.get("inh_subtype", "pv")),
            float(n.get("threshold", 1.0)),
            float(n.get("decay", 0.95)),
            int(n.get("refractory", 3)),
            int(n.get("fire_count", 0)),
            int(n.get("last_fire_time", -999)),
            float(n.get("disclosure_evidence", 0.0)),
            float(n.get("share_priority", 0.0)),
            pool.code(n.get("disclosure_reason", "")),
            pool.code(n.get("disclosure_label", "")),
            heads.get(nid, _END),
            0,  # crc 占位
        )
        crc = zlib.crc32(nbuf[nid * NEURON_REC:nid * NEURON_REC + _NEURON_CRC_OFF]) & 0xFFFFFFFF
        struct.pack_into("<I", nbuf, nid * NEURON_REC + _NEURON_CRC_OFF, crc)

    # ── 字符串池 + 元数据 ──
    sbuf = pool.encode()
    meta = {k: v for k, v in data.items() if k not in ("neurons", "edges")}
    mbuf = json.dumps(meta, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    meta_reserve = max(0, int(meta_reserve))

    neuron_off = HEADER_SIZE
    edge_off = neuron_off + len(nbuf)
    strpool_off = edge_off + len(ebuf)
    meta_off = strpool_off + len(sbuf)

    hdr = bytearray(HEADER_SIZE)
    _HEADER_FMT.pack_into(
        hdr, 0,
        MAGIC, VERSION, 0, int(seq),
        num_neurons, len(neurons), edge_count, edge_cap,
        neuron_off, edge_off, strpool_off, len(sbuf), meta_off, len(mbuf), 0,
    )
    hcrc = zlib.crc32(bytes(hdr[:_HEADER_CRC_OFF])) & 0xFFFFFFFF
    struct.pack_into("<I", hdr, _HEADER_CRC_OFF, hcrc)

    directory = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(directory, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".snn_bin_", suffix=".tmp", dir=directory)
    try:
        with os.fdopen(fd, "wb") as f:
            f.write(hdr)
            f.write(nbuf)
            f.write(ebuf)
            f.write(sbuf)
            f.write(mbuf)
            if meta_reserve:
                f.write(b" " * meta_reserve)
            f.flush()
            if fsync:
                os.fsync(f.fileno())
        os.replace(tmp, path)
    except Exception:
        try:
            if os.path.exists(tmp):
                os.unlink(tmp)
        except OSError:
            pass
        raise

    return {
        "path": path,
        "bytes": os.path.getsize(path),
        "neurons": len(neurons),
        "edges": edge_count,
        "strings": len(pool._list),
        "meta_bytes": len(mbuf),
        "meta_reserve": meta_reserve,
    }


# ──────────────────────────── 读取 ────────────────────────────


def _read_header(mm) -> Dict[str, int]:
    (magic, version, flags, seq, num_neurons, neuron_count, edge_count,
     edge_cap, neuron_off, edge_off, strpool_off, strpool_len,
     meta_off, meta_len, hcrc) = _HEADER_FMT.unpack_from(mm, 0)
    if magic != MAGIC:
        raise ValueError(f"bad magic: {magic!r}")
    if version != VERSION:
        raise ValueError(f"unsupported version: {version}")
    got = zlib.crc32(bytes(mm[:_HEADER_CRC_OFF])) & 0xFFFFFFFF
    if hcrc and got != hcrc:
        raise ValueError("header crc mismatch")
    return {
        "version": version, "flags": flags, "seq": seq,
        "num_neurons": num_neurons, "neuron_count": neuron_count,
        "edge_count": edge_count, "edge_cap": edge_cap,
        "neuron_off": neuron_off, "edge_off": edge_off,
        "strpool_off": strpool_off, "strpool_len": strpool_len,
        "meta_off": meta_off, "meta_len": meta_len,
    }


def read_bin(path: str, verify: bool = True) -> Dict[str, Any]:
    """读取二进制网络，返回与 to_dict() 同结构的字典。

    verify=True 时逐条校验 crc，坏记录直接跳过（不污染网络）。
    """
    with open(path, "rb") as f:
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            h = _read_header(mm)
            pool = _decode_pool(mm, h["strpool_off"], h["strpool_len"])
            # 槽位数由表长反推（neuron 表紧接 header，边表紧随其后）
            nslots = max(0, (h["edge_off"] - h["neuron_off"]) // NEURON_REC)
            neurons: List[Dict[str, Any]] = []
            bad_n = 0
            for i in range(nslots):
                off = h["neuron_off"] + i * NEURON_REC
                if off + NEURON_REC > len(mm):
                    break
                rec = mm[off:off + NEURON_REC]
                if verify:
                    crc = struct.unpack_from("<I", rec, _NEURON_CRC_OFF)[0]
                    if crc and (zlib.crc32(rec[:_NEURON_CRC_OFF]) & 0xFFFFFFFF) != crc:
                        bad_n += 1
                        continue
                (nid, type_code, flags, disclosed, inh_code, threshold, decay,
                 refractory, fire_count, last_fire_time, disclosure_evidence,
                 share_priority, reason_code, label_code, edge_head, _crc) = \
                    _NEURON_FMT.unpack(rec)
                if not (flags & _FLAG_VALID):
                    continue  # 空槽 / 已删除
                neurons.append({
                    "id": nid,
                    "type": pool[type_code] if type_code < len(pool) else "exc",
                    "threshold": threshold,
                    "decay": decay,
                    "refractory": refractory,
                    "fire_count": fire_count,
                    "last_fire_time": last_fire_time,
                    "disclosed": bool(disclosed),
                    "disclosure_reason": pool[reason_code] if reason_code < len(pool) else "",
                    "disclosure_label": pool[label_code] if label_code < len(pool) else "",
                    "disclosure_evidence": disclosure_evidence,
                    "share_priority": share_priority,
                    "inh_subtype": pool[inh_code] if inh_code < len(pool) else "pv",
                })
            edges: List[Dict[str, Any]] = []
            bad_e = 0
            for i in range(h["edge_count"]):
                off = h["edge_off"] + i * EDGE_REC
                if off + EDGE_REC > len(mm):
                    break
                rec = mm[off:off + EDGE_REC]
                if verify:
                    crc = struct.unpack_from("<I", rec, _EDGE_CRC_OFF)[0]
                    if crc and (zlib.crc32(rec[:_EDGE_CRC_OFF]) & 0xFFFFFFFF) != crc:
                        bad_e += 1
                        continue
                (src, tgt, nxt, weight, ewc, fire_rate_ema, theta_ref,
                 tau_ref, tau_cold_ref, step, memory_stage, flags, _pad,
                 rec_code, prov_code, _crc) = _EDGE_FMT.unpack(rec)
                if not (flags & _FLAG_VALID):
                    continue
                edges.append({
                    "source": src, "target": tgt,
                    "weight": weight, "step": step,
                    "provenance": pool[prov_code] if prov_code < len(pool) else "native",
                    "ewc": ewc,
                    "fire_rate_ema": fire_rate_ema,
                    "theta_ref": theta_ref,
                    "tau_ref": tau_ref,
                    "tau_cold_ref": tau_cold_ref,
                    "receptor_type": pool[rec_code] if rec_code < len(pool) else "none",
                    "memory_stage": memory_stage,
                })
            meta = json.loads(bytes(mm[h["meta_off"]:h["meta_off"] + h["meta_len"]]).decode("utf-8"))
        finally:
            mm.close()

    meta["neurons"] = neurons
    meta["edges"] = edges
    meta["num_neurons"] = h["num_neurons"]
    if verify:
        meta["_bin_bad_records"] = bad_n + bad_e
    return meta


# ──────────────────────────── 查询工具 ────────────────────────────


def lookup_edge(mm, h: Dict[str, int], src: int, tgt: int) -> Optional[Dict[str, Any]]:
    """按 (src, tgt) 查一条边：沿 src 的边链表走，平均 3~4 跳。"""
    pool = None
    off = h["neuron_off"] + src * NEURON_REC
    if off + NEURON_REC > len(mm):
        return None
    edge_head = struct.unpack_from("<I", mm, off + 58)[0]
    i = edge_head
    hops = 0
    while i != _END and i < h["edge_count"]:
        eoff = h["edge_off"] + i * EDGE_REC
        (e_src, e_tgt, nxt, weight, ewc, fire_rate_ema, theta_ref,
         tau_ref, tau_cold_ref, step, memory_stage, flags, _pad,
         rec_code, prov_code, _crc) = _EDGE_FMT.unpack_from(mm, eoff)
        if e_tgt == tgt:
            if pool is None:
                pool = _decode_pool(mm, h["strpool_off"], h["strpool_len"])
            return {
                "source": e_src, "target": e_tgt, "weight": weight, "step": step,
                "ewc": ewc, "fire_rate_ema": fire_rate_ema, "theta_ref": theta_ref,
                "tau_ref": tau_ref, "tau_cold_ref": tau_cold_ref,
                "receptor_type": pool[rec_code] if rec_code < len(pool) else "none",
                "provenance": pool[prov_code] if prov_code < len(pool) else "native",
                "memory_stage": memory_stage, "hops": hops,
            }
        i = nxt
        hops += 1
    return None


def inspect(path: str) -> Dict[str, Any]:
    """只读文件头 + 目录，不加载内容。"""
    with open(path, "rb") as f:
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            h = _read_header(mm)
        finally:
            mm.close()
    h["file_bytes"] = os.path.getsize(path)
    h["nslots"] = max(0, (h["edge_off"] - h["neuron_off"]) // NEURON_REC)
    h["neuron_bytes"] = h["nslots"] * NEURON_REC
    h["edge_bytes"] = h["edge_cap"] * EDGE_REC
    h["meta_cap"] = max(0, h["file_bytes"] - h["meta_off"])
    h["meta_reserve"] = max(0, h["meta_cap"] - h["meta_len"])
    return h


def bin_path_for(path: str) -> str:
    """JSON 存档路径 → 对应的二进制存档路径（同目录、同主名）。"""
    if path.endswith(".json"):
        return path[:-5] + ".bin"
    return path + ".bin"


def read_num_neurons(path: str) -> int:
    """只读文件头取神经元数（不加载内容，微秒级）。供骤降保护等轻量校验。"""
    with open(path, "rb") as f:
        mm = mmap.mmap(f.fileno(), 0, access=mmap.ACCESS_READ)
        try:
            return int(_read_header(mm)["neuron_count"])
        finally:
            mm.close()


def convert(json_path: str, bin_path: str, seq: int = 0) -> Dict[str, Any]:
    """JSON 存档 → 二进制存档。"""
    with open(json_path, "r", encoding="utf-8") as f:
        data = json.load(f)
    return write_bin(bin_path, data, seq=seq)


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="SNN netbin: JSON <-> binary")
    sub = ap.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("convert")
    c.add_argument("json_path")
    c.add_argument("bin_path")
    v = sub.add_parser("inspect")
    v.add_argument("bin_path")
    r = sub.add_parser("verify")
    r.add_argument("json_path")
    r.add_argument("bin_path")
    args = ap.parse_args()

    if args.cmd == "convert":
        print(json.dumps(convert(args.json_path, args.bin_path), ensure_ascii=False, indent=2))
    elif args.cmd == "inspect":
        print(json.dumps(inspect(args.bin_path), ensure_ascii=False, indent=2))
    elif args.cmd == "verify":
        # 按 (src,tgt) / id 集合比对：增量写（阶段 2）会让边表顺序随增删变化，
        # 位置 zip 比对会误报，必须按主键对齐。
        a = json.load(open(args.json_path, encoding="utf-8"))
        b = read_bin(args.bin_path)
        _bad = int(b.pop("_bin_bad_records", 0) or 0)
        mism = 0
        if _bad:
            print("bad records:", _bad)
        na = {int(x["id"]): x for x in a.get("neurons", [])}
        nb = {int(y["id"]): y for y in b["neurons"]}
        if len(na) != len(nb):
            print("neuron count mismatch", len(na), len(nb))
            mism += 1
        only_a = sorted(set(na) - set(nb))
        only_b = sorted(set(nb) - set(na))
        if only_a or only_b:
            print("neuron id diff: only_in_json=%d %s only_in_bin=%d %s"
                  % (len(only_a), only_a[:10], len(only_b), only_b[:10]))
            mism += 1
        for nid in sorted(set(na) & set(nb)):
            x, y = na[nid], nb[nid]
            for k in ("type", "threshold", "decay", "refractory", "fire_count",
                      "last_fire_time", "disclosed", "disclosure_reason",
                      "disclosure_label", "disclosure_evidence", "share_priority",
                      "inh_subtype"):
                if x.get(k) != y.get(k):
                    print("neuron mismatch", nid, k, x.get(k), y.get(k)); mism += 1
                    break
        ea = {(int(x["source"]), int(x["target"])): x for x in a.get("edges", [])}
        eb = {(int(y["source"]), int(y["target"])): y for y in b["edges"]}
        if len(ea) != len(eb):
            print("edge count mismatch", len(ea), len(eb))
            mism += 1
        only_a = list(set(ea) - set(eb))
        only_b = list(set(eb) - set(ea))
        if only_a or only_b:
            print("edge key diff: only_in_json=%d %s only_in_bin=%d %s"
                  % (len(only_a), sorted(only_a)[:10], len(only_b), sorted(only_b)[:10]))
            mism += 1
        fdiff = {}
        for key in set(ea) & set(eb):
            x, y = ea[key], eb[key]
            for k in ("weight", "step", "provenance", "ewc",
                      "fire_rate_ema", "theta_ref", "tau_ref", "tau_cold_ref",
                      "receptor_type", "memory_stage"):
                if x.get(k) != y.get(k):
                    fdiff[k] = fdiff.get(k, 0) + 1
        if fdiff:
            print("edge field diffs:", dict(sorted(fdiff.items(), key=lambda kv: -kv[1])))
            mism += sum(fdiff.values())
        # 顶层 meta 键（除 neurons/edges）
        ma = {k: v for k, v in a.items() if k not in ("neurons", "edges")}
        mb = {k: v for k, v in b.items() if k not in ("neurons", "edges")}
        for k in sorted(set(ma) | set(mb)):
            if ma.get(k) != mb.get(k):
                print("meta mismatch", k); mism += 1
        print("neurons %d / edges %d / mismatches: %d"
              % (len(na), len(ea), mism))
        raise SystemExit(1 if mism else 0)

# -*- coding: utf-8 -*-
"""SNN 子网声明式配置（``snn_subnets.json``）：加载 / 校验 / 应用 / 导出 / 落盘。

背景（2026-12-31 已上线）：SNN 支持「子网」——一组神经元共享静息模式 / 放电
适应强度，persist 子网在静息沉降期不被触碰（可当内部时钟）。此前子网只在
代码里用 ``snn.set_subnet(...)`` 硬编码；本模块把「子网声明」做成显式、可
落盘、可校验的声明式配置，SNNRegion 加载存档后可读一份 JSON 文件一键应用。

字段语义（一条子网声明 = 一个子网）
------------------------------------
================  ==========================================================
字段               含义 / 对应 SNN 属性
================  ==========================================================
``name``          子网名（非空、唯一）。对应 ``Neuron.subnet`` 的值；也用作
                  ``SNN.subnet_rest`` / ``SNN.subnet_ahp`` /
                  ``SNN.subnet_out_allow`` 的键。
``neurons``       属于该子网的神经元 id 列表（整数、非空、互不重叠）。
                  应用时写 ``snn.neurons[nid].subnet = name``。
``rest_mode``     ``null`` / ``"reset"`` / ``"relax"`` / ``"persist"``。
                  对应 ``SNN.subnet_rest[name]``；``null`` = 不写该键（保持
                  现状 / 旧值）。目前只有 ``"persist"`` 有隔离语义：静息沉降
                  / 漏电 / quench / 兜底强清都不触碰它（时钟跨窗连续）。
``ahp_u``         ``null`` 或 >= 0 的有限数。对应 ``SNN.subnet_ahp[name]``，
                  并逐个写 ``neurons[nid].ahp_u``（0 = 不自熄）。
``allow_out_to``  persist 子网的「专用读出边」落点白名单（整数 id 列表）。
                  对应 ``SNN.subnet_out_allow[name]``。persist 子网不得有指向
                  「非本子网且不在白名单」的出边（与 ``set_subnet`` 同一口径，
                  越权即报错）。白名单为空 = 旧语义（persist 子网不得有任何出边）。
``stp``           ``"reset"``（默认，不动边级 STP）或 ``"off"``。
                  ``"off"``：把「源在本子网、靶不在本子网」的出边（即读出边）
                  的 ``conn._stp_u_dep = conn._stp_u_fac = 0.0``（单独关掉这些
                  边的短时程可塑性），子网内部边不变。
``mode``          ``"live"``（默认）或 ``"shadow"``。**目前仅记录、不产生任何
                  行为**（``apply_subnet_config`` 原样应用，``shadow`` 只写进
                  返回值的 ``mode`` 映射）；shadow 的「只观测不生效」开关由
                  SNNRegion 整合时接。
================  ==========================================================

文件 schema
-----------
::

    {"version": 1, "subnets": [
      {"name": "clock", "neurons": [22234, 22235], "rest_mode": "persist",
       "ahp_u": 0.0, "allow_out_to": [123], "stp": "reset", "mode": "live"}
    ]}

``version`` 必须为整数 ``SCHEMA_VERSION``；``subnets`` 为对象列表。除
``name`` / ``neurons`` 外字段都可省略，加载时补默认值（``rest_mode=None``、
``ahp_u=None``、``allow_out_to=[]``、``stp="reset"``、``mode="live"``），
``neurons`` / ``allow_out_to`` 排序去重为 ``list[int]``。未知字段视为错误
（version 已限定格式，未知键基本是拼写错误）。

接口
----
- ``load_subnet_config(path)``：文件不存在 → ``None``；存在 → 读 JSON、校验
  schema、规范化返回；非法 → ``ValueError``（中文，指明字段）。
- ``validate_subnet_config(snn, cfg)``：返回错误消息列表（空 = 可应用）；
  不抛异常、不改 ``snn``。
- ``apply_subnet_config(snn, cfg, strict=True)``：应用；``strict=True`` 时
  有任何错误就一个子网都不动（先全量校验，失败直接返回，``snn`` 零改动）；
  ``strict=False`` 跳过有错的子网、继续应用其余（被跳过的子网若牵连其它
  子网，按「划完后」的 P 集合反复预演，直到稳定）。
- ``dump_subnet_config(snn)``：从活网导出声明（按 ``neurons[*].subnet`` 分组）。
- ``save_subnet_config(path, cfg)``：原子写（同目录临时文件 + ``os.replace``）。
- ``config_to_json(cfg)``：规范化后的 JSON 文本（日志 / 看板展示）。

实现要点 / 边界
---------------
- **persist 子网的应用顺序**：``set_subnet`` 的越权检查按「调用时刻」的 P
  集合算。同一批里两个 persist 子网互相有边（A→B 与 B→A）时，逐个调用
  第一次必然误报（B 的神经元还没划进来）。做法：应用 A 时把「指向尚未应用
  的 persist 子网的落点」临时并入 ``allow_out_to``，全部应用完后再用真实
  白名单重放一次 A——最终 ``subnet_out_allow`` 与声明一致。
- **stp="off" 只在对象传播路径生效**：边级 STP 参数是 ``Connection`` 上的
  ``_stp_u_dep/_stp_u_fac``，对象路径（``SNN`` 与 ``SNNVectorized`` 的
  objects 运行时）读它。``SNNVectorized`` 的 ``view`` 运行时（
  ``BRAIN_SNN_RUNTIME=view``）用 ``EdgeView`` 的表级全局 ``u_dep/u_fac``
  （取自 ``snn.stp_u_dep/stp_u_fac``），**不支持按边关闭**——此时 apply 仍会
  把边级参数置 0（落盘 / 切回对象路径后生效），但 view 传播本身不会变。
  另外 ``_sync_stp_params_to_edges()`` 是全局覆盖，会把这里的 0 冲掉；
  调用方不要再在 apply 之后调用它（``connect()`` 新建的边也会带上 net 级
  STP 参数）。
- **幂等**：同一 ``snn`` 重复 apply 同一 cfg 不抛错、结果一致（子网已存在且
  参数相同 → 照样算 applied）。
- 本模块不改 ``snn.py`` / ``snn_vectorized.py``，只调用既有公开接口
  ``set_subnet`` / ``invalidate_cache`` 与既有属性。
"""
from __future__ import annotations

import json
import math
import os
import tempfile
from typing import Any, Dict, List, Optional, Tuple

DEFAULT_FILENAME = "snn_subnets.json"
SCHEMA_VERSION = 1

#: rest_mode 合法取值（None = 不写 SNN.subnet_rest）
REST_MODES = (None, "reset", "relax", "persist")
#: stp 合法取值（目前只实现 reset / off）
STP_MODES = ("reset", "off")
#: mode 合法取值（目前仅记录，不产生行为）
SUBNET_MODES = ("live", "shadow")

#: 一条子网声明允许的字段（顺序即落盘顺序）
_FIELDS = ("name", "neurons", "rest_mode", "ahp_u", "allow_out_to", "stp", "mode")


# ── 小工具 ────────────────────────────────────────────────────

def _is_int(x: Any) -> bool:
    return isinstance(x, int) and not isinstance(x, bool)


def _is_num(x: Any) -> bool:
    if isinstance(x, bool) or not isinstance(x, (int, float)):
        return False
    try:
        return math.isfinite(float(x))
    except (TypeError, ValueError, OverflowError):
        return False


# ── schema 校验 / 规范化 ──────────────────────────────────────

def _schema_errors(cfg: Any) -> List[str]:
    """只查结构与字段取值（不碰 snn）。返回中文错误消息列表。"""
    errs: List[str] = []
    if not isinstance(cfg, dict):
        return ["配置必须是 JSON 对象（dict），当前为 %s" % type(cfg).__name__]
    if "version" not in cfg:
        errs.append("缺少 version 字段（应为整数 %d）" % SCHEMA_VERSION)
    else:
        v = cfg["version"]
        if not _is_int(v):
            errs.append("version 必须是整数，当前为 %r" % (v,))
        elif v != SCHEMA_VERSION:
            errs.append("不支持的 version: %d（当前仅支持 %d）" % (v, SCHEMA_VERSION))
    if "subnets" not in cfg:
        errs.append("缺少 subnets 字段（应为子网声明列表）")
        return errs
    subs = cfg["subnets"]
    if not isinstance(subs, list):
        errs.append("subnets 必须是列表，当前为 %s" % type(subs).__name__)
        return errs
    seen: Dict[str, int] = {}
    for i, s in enumerate(subs):
        tag = "subnets[%d]" % i
        if not isinstance(s, dict):
            errs.append("%s 必须是对象，当前为 %s" % (tag, type(s).__name__))
            continue
        name = s.get("name")
        if not isinstance(name, str) or not name.strip():
            errs.append("%s.name 必须是非空字符串，当前为 %r" % (tag, name))
        else:
            nm = name.strip()
            tag = "子网 %s" % nm
            if nm in seen:
                errs.append("%s: 子网名重复（与 subnets[%d] 同名）" % (tag, seen[nm]))
            else:
                seen[nm] = i
        unknown = sorted(k for k in s if k not in _FIELDS)
        if unknown:
            errs.append("%s: 未知字段 %s（允许字段: %s）" % (tag, unknown, list(_FIELDS)))
        # neurons
        if "neurons" not in s:
            errs.append("%s: 缺少 neurons 字段" % tag)
        else:
            ns = s["neurons"]
            if not isinstance(ns, list):
                errs.append("%s.neurons 必须是整数 id 列表，当前为 %s"
                            % (tag, type(ns).__name__))
            elif not ns:
                errs.append("%s.neurons 不能为空" % tag)
            else:
                bad = [x for x in ns if not _is_int(x)]
                if bad:
                    errs.append("%s.neurons 含非整数项: %r" % (tag, bad[:5]))
                neg = [x for x in ns if _is_int(x) and x < 0]
                if neg:
                    errs.append("%s.neurons 含负 id: %r" % (tag, neg[:5]))
        # rest_mode
        rm = s.get("rest_mode", None)
        if rm is not None and (not isinstance(rm, str)
                               or rm.strip().lower() not in ("reset", "relax", "persist")):
            errs.append('%s.rest_mode 只能是 null / "reset" / "relax" / "persist"，当前为 %r'
                        % (tag, rm))
        # ahp_u
        ahp = s.get("ahp_u", None)
        if ahp is not None:
            if not _is_num(ahp):
                errs.append("%s.ahp_u 必须是 >= 0 的有限数或 null，当前为 %r" % (tag, ahp))
            elif float(ahp) < 0.0:
                errs.append("%s.ahp_u 不能为负，当前为 %r" % (tag, ahp))
        # allow_out_to
        al = s.get("allow_out_to", [])
        if not isinstance(al, list):
            errs.append("%s.allow_out_to 必须是整数 id 列表，当前为 %s"
                        % (tag, type(al).__name__))
        else:
            bad = [x for x in al if not _is_int(x)]
            if bad:
                errs.append("%s.allow_out_to 含非整数项: %r" % (tag, bad[:5]))
            neg = [x for x in al if _is_int(x) and x < 0]
            if neg:
                errs.append("%s.allow_out_to 含负 id: %r" % (tag, neg[:5]))
        # stp
        stp = s.get("stp", "reset")
        if not isinstance(stp, str) or stp.strip().lower() not in STP_MODES:
            errs.append("%s.stp 只能是 %s，当前为 %r" % (tag, list(STP_MODES), stp))
        # mode
        md = s.get("mode", "live")
        if not isinstance(md, str) or md.strip().lower() not in SUBNET_MODES:
            errs.append("%s.mode 只能是 %s，当前为 %r" % (tag, list(SUBNET_MODES), md))
    return errs


def _normalize(cfg: dict) -> dict:
    """补默认值 + 排序去重（假定 schema 已通过校验）。"""
    subs: List[dict] = []
    for s in cfg["subnets"]:
        rm = s.get("rest_mode", None)
        rm = None if rm is None else str(rm).strip().lower()
        ahp = s.get("ahp_u", None)
        ahp = None if ahp is None else float(ahp)
        subs.append({
            "name": str(s["name"]).strip(),
            "neurons": sorted({int(x) for x in s["neurons"]}),
            "rest_mode": rm,
            "ahp_u": ahp,
            "allow_out_to": sorted({int(x) for x in (s.get("allow_out_to") or [])}),
            "stp": str(s.get("stp", "reset")).strip().lower(),
            "mode": str(s.get("mode", "live")).strip().lower(),
        })
    return {"version": SCHEMA_VERSION, "subnets": subs}


# ── 加载 / 落盘 / 展示 ────────────────────────────────────────

def load_subnet_config(path: str) -> Optional[dict]:
    """读取子网声明文件。

    - 文件不存在 → ``None``（调用方据此「没有声明」）。
    - 存在 → 读 JSON、校验 schema、规范化后返回；非法 → ``ValueError``
      （消息中文并指明出错字段）。
    """
    if not os.path.exists(path):
        return None
    try:
        with open(path, "r", encoding="utf-8") as f:
            raw = json.load(f)
    except ValueError as e:            # JSONDecodeError / UnicodeDecodeError
        raise ValueError("子网配置 %s 不是合法 JSON: %s" % (path, e))
    except OSError as e:
        raise ValueError("子网配置 %s 读取失败: %s" % (path, e))
    errs = _schema_errors(raw)
    if errs:
        raise ValueError("子网配置 %s 校验失败: %s" % (path, "; ".join(errs)))
    return _normalize(raw)


def save_subnet_config(path: str, cfg: dict) -> None:
    """原子写（同目录临时文件 + ``os.replace``）；UTF-8、ensure_ascii=False、indent=2。

    写前做 schema 校验（非法 → ``ValueError``，不写盘、不覆盖旧文件）。
    """
    errs = _schema_errors(cfg)
    if errs:
        raise ValueError("子网配置校验失败，拒绝写入 %s: %s" % (path, "; ".join(errs)))
    norm = _normalize(cfg)
    text = json.dumps(norm, ensure_ascii=False, indent=2) + "\n"
    d = os.path.dirname(os.path.abspath(path)) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix=".snn_subnets.", suffix=".tmp", dir=d)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


def config_to_json(cfg: dict) -> str:
    """规范化后的 JSON 文本（日志 / 看板展示用）。合法 cfg 先规范化，非法原样转储。"""
    try:
        if not _schema_errors(cfg):
            cfg = _normalize(cfg)
    except Exception:
        pass
    return json.dumps(cfg, ensure_ascii=False, indent=2, default=str)


# ── 校验 ──────────────────────────────────────────────────────

def _validate_batch(snn, subnets: List[dict]) -> Tuple[Dict[str, List[str]], List[str]]:
    """语义校验（不碰 snn）。返回 ``({子网名: [错误]}, [全局错误])``。

    口径与 ``SNN.set_subnet`` 一致：先按「全部子网都划完后」的状态预演归属 /
    ``subnet_rest`` / ``subnet_out_allow``，再查 P（persist 子网神经元集合）的
    出边——指向「非 P 且不在本子网白名单」即越权。同一批多个 persist 子网
    互相允许（划完后同属 P）。
    """
    n = len(snn.neurons)
    per: Dict[str, List[str]] = {s["name"]: [] for s in subnets}
    glob: List[str] = []
    out_edges = getattr(snn, "out_edges", None) or {}

    # 1) neurons：存在 / 非空 / 不重叠 / 不跨子网改划 / 不静默缩容
    seen: Dict[int, str] = {}
    for s in subnets:
        nm = s["name"]
        if not s["neurons"]:
            per[nm].append("子网 %s: neurons 不能为空" % nm)
        for nid in s["neurons"]:
            if nid < 0 or nid >= n:
                per[nm].append("子网 %s: 神经元 %d 不存在（网络共 %d 个）" % (nm, nid, n))
            elif nid in seen:
                per[nm].append("子网 %s: 神经元 %d 与子网 %s 重叠" % (nm, nid, seen[nid]))
            else:
                seen[nid] = nm
                cur = str(getattr(snn.neurons[nid], "subnet", "") or "")
                if cur and cur != nm:
                    per[nm].append("子网 %s: 神经元 %d 已属于子网 %s（不支持跨子网改划）"
                                   % (nm, nid, cur))
    # 已归属本子网的神经元必须全部列入（本模块没有「移出子网」接口）
    for s in subnets:
        nm = s["name"]
        idset = set(s["neurons"])
        stale = [int(x.id) for x in snn.neurons
                 if str(getattr(x, "subnet", "") or "") == nm and int(x.id) not in idset]
        if stale:
            per[nm].append("子网 %s: 神经元 %s 当前归属该子网但未列入本次 neurons"
                           "（本模块不支持把神经元移出子网）" % (nm, stale[:5]))

    # 2) allow_out_to：目标必须存在
    for s in subnets:
        nm = s["name"]
        for t in s["allow_out_to"]:
            if t < 0 or t >= n:
                per[nm].append("子网 %s: allow_out_to 含不存在的神经元 %d" % (nm, t))

    # 3) 预演「划完后」的归属 / rest / allow
    owner: Dict[int, str] = {int(x.id): str(getattr(x, "subnet", "") or "")
                             for x in snn.neurons}
    rest_after: Dict[str, str] = dict(getattr(snn, "subnet_rest", None) or {})
    allow_after: Dict[str, frozenset] = dict(getattr(snn, "subnet_out_allow", None) or {})
    for s in subnets:
        nm = s["name"]
        for nid in s["neurons"]:
            if 0 <= nid < n:
                owner[nid] = nm
        if s["rest_mode"] is not None:
            rest_after[nm] = s["rest_mode"]
        if s["allow_out_to"]:
            allow_after[nm] = frozenset(s["allow_out_to"])
        else:
            allow_after.pop(nm, None)          # 与 set_subnet 一致：空白名单 = 删除该键
    p_after = frozenset(i for i in range(n) if rest_after.get(owner.get(i, "")) == "persist")

    # 4) persist 越权边（每个 persist 子网单独归因）
    batch_names = {s["name"] for s in subnets}
    for s in subnets:
        nm = s["name"]
        if rest_after.get(nm) != "persist":
            continue
        allow = allow_after.get(nm, frozenset())
        bad = []
        for nid in s["neurons"]:
            if not (0 <= nid < n):
                continue
            for tgt in out_edges.get(nid, {}):
                if tgt not in p_after and tgt not in allow:
                    bad.append((nid, tgt))
        if bad:
            per[nm].append(
                "子网 %s: persist 子网有 %d 条指向非本子网的越权出边（例 %s）；"
                "请先断开这些边（或把它们的目标列入 allow_out_to 作为专用读出边）"
                % (nm, len(bad), bad[:5]))
    # 5) 已在网上的 persist 子网（不在本批）同样要合法——set_subnet 会连带检查
    for nm, rm in rest_after.items():
        if nm in batch_names or rm != "persist":
            continue
        allow = allow_after.get(nm, frozenset())
        bad = []
        for nid in range(n):
            if owner.get(nid) != nm:
                continue
            for tgt in out_edges.get(nid, {}):
                if tgt not in p_after and tgt not in allow:
                    bad.append((nid, tgt))
        if bad:
            glob.append(
                "已有 persist 子网 %s 有 %d 条越权出边（例 %s）；请先断开这些边"
                "再应用子网配置" % (nm, len(bad), bad[:5]))
    return per, glob


def validate_subnet_config(snn, cfg: dict) -> List[str]:
    """校验子网声明能否应用到 ``snn``。返回错误消息列表（空 = 可应用）。

    不抛异常、不改 ``snn``。检查项：schema（version / 字段类型 / 取值）、
    子网名非空且唯一、neurons 存在且非空且不重叠（含不跨子网改划、不静默
    缩容）、allow_out_to 目标存在、persist 子网越权边（按「划完后」的 P 集合
    预演，同一批多个 persist 子网互相允许）、``mode`` / ``stp`` 取值。
    """
    errs = _schema_errors(cfg)
    if errs:
        return errs
    norm = _normalize(cfg)
    per, glob = _validate_batch(snn, norm["subnets"])
    out: List[str] = []
    for s in norm["subnets"]:
        out.extend(per[s["name"]])
    out.extend(glob)
    return out


# ── 应用 ──────────────────────────────────────────────────────

def _snapshot(snn) -> dict:
    """应用前的可回滚快照（子网归属 / 子网表 / P 缓存）。"""
    return {
        "subnet": [str(getattr(x, "subnet", "") or "") for x in snn.neurons],
        "ahp_u": [float(getattr(x, "ahp_u", 0.0) or 0.0) for x in snn.neurons],
        "rest": dict(getattr(snn, "subnet_rest", None) or {}),
        "ahp_map": dict(getattr(snn, "subnet_ahp", None) or {}),
        "allow": dict(getattr(snn, "subnet_out_allow", None) or {}),
        "cache": getattr(snn, "_persist_ids_cache", None),
    }


def _restore(snn, snap: dict) -> None:
    for x, sub, ahp in zip(snn.neurons, snap["subnet"], snap["ahp_u"]):
        x.subnet = sub
        x.ahp_u = ahp
    snn.subnet_rest = dict(snap["rest"])
    snn.subnet_ahp = dict(snap["ahp_map"])
    snn.subnet_out_allow = dict(snap["allow"])
    if hasattr(snn, "_persist_ids_cache"):
        snn._persist_ids_cache = None
    if hasattr(snn, "invalidate_cache"):
        snn.invalidate_cache(rebuild=True)


def apply_subnet_config(snn, cfg: dict, strict: bool = True) -> dict:
    """把子网声明应用到 ``snn``。

    返回 ``{"applied": [names], "errors": [str], "skipped": [names],
    "mode": {name: mode}, "stp_off_edges": int}``：

    - ``strict=True``（默认）：先全量校验，有任何错误 → 一个子网都不应用
      （``applied=[]``、``skipped`` 列出全部子网名、``snn`` 零改动）。
    - ``strict=False``：跳过有错的子网（原因记在 ``errors``、名字记在
      ``skipped``），继续应用其余；被跳过的子网若牵连其它子网（例如 persist
      子网的读出边落点被跳掉），按「划完后」的 P 集合反复预演直到稳定。
    - 应用顺序：先非 persist 子网，再 persist 子网（persist 的校验依赖最终 P
      集合）。同一批多个 persist 子网互相有边时，先临时把「指向尚未应用的
      persist 子网的落点」并入白名单，全部应用完后再用真实白名单重放一次。
    - ``stp == "off"`` 的子网：把「源在本子网、靶不在本子网」的出边（读出边）
      的 ``_stp_u_dep/_stp_u_fac`` 置 0（对象传播路径生效；view 运行时见模块
      docstring），条数记在 ``stp_off_edges``。
    - 应用后 ``_persist_ids_cache`` 置 ``None``，``SNNVectorized`` 另
      ``invalidate_cache(rebuild=True)``。
    - 返回里另有 ``warnings``（列表，通常为空）：目前只用于提示「view 运行时
      下 stp="off" 的按边关闭不生效」。
    - 幂等：同一 ``snn`` 重复 apply 同一 cfg 不抛错、结果一致。
    - 应用途中若 ``set_subnet`` 意外抛错：回滚到应用前状态并把异常原样抛出。
    """
    res: Dict[str, Any] = {"applied": [], "errors": [], "skipped": [],
                           "mode": {}, "stp_off_edges": 0, "warnings": []}
    schema_errs = _schema_errors(cfg)
    if schema_errs:
        res["errors"] = list(schema_errs)
        if isinstance(cfg, dict) and isinstance(cfg.get("subnets"), list):
            for s in cfg["subnets"]:
                if isinstance(s, dict) and isinstance(s.get("name"), str) and s["name"].strip():
                    res["skipped"].append(s["name"].strip())
        return res
    norm = _normalize(cfg)
    subnets = norm["subnets"]

    per, glob = _validate_batch(snn, subnets)
    if strict:
        msgs = [m for s in subnets for m in per[s["name"]]] + list(glob)
        if msgs:
            res["errors"] = msgs
            res["skipped"] = [s["name"] for s in subnets]
            return res
        active = list(subnets)
    else:
        active = list(subnets)
        while True:                       # 反复预演，直到剩余子网互相自洽
            per, glob = _validate_batch(snn, active)
            bad = [s["name"] for s in active if per[s["name"]]]
            if not bad:
                break
            badset = set(bad)
            for nm in bad:
                res["errors"].extend(per[nm])
                res["skipped"].append(nm)
            active = [s for s in active if s["name"] not in badset]
        if glob:                          # 非本批引起的错误：set_subnet 必然报错
            res["errors"].extend(glob)
            res["skipped"].extend(s["name"] for s in active)
            active = []
    if not active:
        return res

    snap = _snapshot(snn)
    n_off = 0
    try:
        non_persist = [s for s in active if s["rest_mode"] != "persist"]
        persist_subs = [s for s in active if s["rest_mode"] == "persist"]
        for s in non_persist:
            snn.set_subnet(s["neurons"], s["name"], rest_mode=s["rest_mode"],
                           ahp_u=s["ahp_u"],
                           allow_out_to=(s["allow_out_to"] or None))
        # persist：先临时白名单（指向尚未应用的 persist 子网的落点），全部应用后重放
        temp_applied: List[dict] = []
        for i, s in enumerate(persist_subs):
            later = set()
            for t in persist_subs[i + 1:]:
                later.update(t["neurons"])
            real_allow = set(s["allow_out_to"])
            extra = sorted({tgt for nid in s["neurons"]
                            for tgt in (getattr(snn, "out_edges", None) or {}).get(nid, {})
                            if tgt in later and tgt not in real_allow})
            allow = sorted(real_allow | set(extra)) if extra else s["allow_out_to"]
            snn.set_subnet(s["neurons"], s["name"], rest_mode="persist",
                           ahp_u=s["ahp_u"], allow_out_to=(allow or None))
            if extra:
                temp_applied.append(s)
        for s in temp_applied:
            snn.set_subnet(s["neurons"], s["name"], rest_mode="persist",
                           ahp_u=s["ahp_u"],
                           allow_out_to=(s["allow_out_to"] or None))
        # stp="off"：读出边（源在本子网、靶不在本子网）关掉 STP
        for s in active:
            if s["stp"] != "off":
                continue
            idset = set(s["neurons"])
            for nid in s["neurons"]:
                for tgt, conn in (getattr(snn, "out_edges", None) or {}).get(nid, {}).items():
                    if tgt not in idset:
                        conn._stp_u_dep = 0.0
                        conn._stp_u_fac = 0.0
                        n_off += 1
    except Exception:
        _restore(snn, snap)
        raise
    if hasattr(snn, "invalidate_cache"):
        snn.invalidate_cache(rebuild=True)   # 重建 numpy 缓存（P 的数组态会被保留）
    if hasattr(snn, "_persist_ids_cache"):
        snn._persist_ids_cache = None        # 置空：下次 _persist_ids() 按新归属重算
    if n_off and hasattr(snn, "_edge_view"):
        try:
            _rt = str(snn._runtime())
        except Exception:
            _rt = "objects"
        if _rt == "view":
            res["warnings"].append(
                'stp="off" 的读出边 STP 已在对象层置 0，但 view 运行时'
                "（BRAIN_SNN_RUNTIME=view）传播走 EdgeView 表级全局 STP，按边关闭不生效")
    res["applied"] = [s["name"] for s in active]
    res["mode"] = {s["name"]: s["mode"] for s in active}
    res["stp_off_edges"] = n_off
    return res


# ── 导出 ──────────────────────────────────────────────────────

def dump_subnet_config(snn) -> dict:
    """从活网导出子网声明（``{"version": 1, "subnets": [...]}``）。

    按 ``snn.neurons[*].subnet`` 非空分组（子网名升序）。``rest_mode`` 取自
    ``snn.subnet_rest``（缺 → None），``ahp_u`` 取自 ``snn.subnet_ahp``
    （缺 → None），``allow_out_to`` 取自 ``snn.subnet_out_allow``（缺 → []）。
    ``stp``：判定规则（自行判定，说明在此）——子网有读出边（源在本子网、靶不在
    本子网）、且**全部**读出边的 ``_stp_u_dep == _stp_u_fac == 0.0``、且网上
    另有边的 STP 参数非 0（说明 STP 是开着的，读出边的 0 是子网级特意关的）
    → ``"off"``；否则 ``"reset"``。全网 STP 被关成 0（``snn.stp_u_dep=0`` 且
    所有边参数为 0）时无法区分，按 ``"reset"``（此时 ``off`` 与 ``reset`` 效果
    相同）。子网没有读出边时按 ``"reset"``。
    ``mode`` 固定 ``"live"``（运行期没有 shadow 状态可读）。
    """
    groups: Dict[str, List[int]] = {}
    for x in snn.neurons:
        nm = str(getattr(x, "subnet", "") or "")
        if nm:
            groups.setdefault(nm, []).append(int(x.id))
    rest_map = getattr(snn, "subnet_rest", None) or {}
    ahp_map = getattr(snn, "subnet_ahp", None) or {}
    allow_map = getattr(snn, "subnet_out_allow", None) or {}
    out_edges = getattr(snn, "out_edges", None) or {}
    subs: List[dict] = []
    for nm in sorted(groups):
        nids = sorted(groups[nm])
        idset = set(nids)
        rm = rest_map.get(nm)
        rm = None if rm is None else str(rm)
        ahp = ahp_map.get(nm)
        ahp = None if ahp is None else float(ahp)
        allow = sorted(int(v) for v in (allow_map.get(nm) or ()))
        out_conns = [c for nid in nids
                     for tgt, c in out_edges.get(nid, {}).items() if tgt not in idset]
        stp = "reset"
        if out_conns and all(float(c._stp_u_dep) == 0.0 and float(c._stp_u_fac) == 0.0
                             for c in out_conns):
            # 读出边全为 0 还不足以判定：得网上另有非 0 的边（STP 开着）
            out_ids = {id(c) for c in out_conns}
            if any(float(c._stp_u_dep) != 0.0 or float(c._stp_u_fac) != 0.0
                   for d in out_edges.values() for c in d.values() if id(c) not in out_ids):
                stp = "off"
        subs.append({
            "name": nm,
            "neurons": nids,
            "rest_mode": rm,
            "ahp_u": ahp,
            "allow_out_to": allow,
            "stp": stp,
            "mode": "live",
        })
    return {"version": SCHEMA_VERSION, "subnets": subs}

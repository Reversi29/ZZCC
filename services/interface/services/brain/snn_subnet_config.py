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
（version 已限定格式，未知键基本是拼写错误；顶层未知键同样报错）。

拓扑声明（可选，2026-12-31 扩展）
--------------------------------
顶层可选 ``neurons`` / ``edges``，让「子网 + 种子边 + 专用读出神经元 / 读出边」
一条配置在加载时幂等补齐::

    {"version": 1,
     "neurons": [{"id": 208, "type": "exc", "threshold": 1.0}],
     "edges": [{"src": 15, "tgt": 22234, "weight": 1.2, "step": 1},
               {"src": 22234, "tgt": 208, "weight": 1.2, "step": 1}],
     "subnets": [...]}

``neurons``
    对象列表。字段：``id``（int >= 0，必填）、``type``（必填：``exc`` /
    ``inh`` / ``input`` / ``output`` / ``mod``，也接受枚举名 ``EXCITATORY``
    等）、``threshold``（可省，> 0 的有限数）、``decay``（可省，(0, 1] 的
    有限数）。语义 **ensure**：神经元不存在 → ``add_neuron`` 创建（缺省
    threshold=1.0、decay=0.95）；已存在 → ``neuron_type`` 必须一致、声明了的
    ``threshold`` / ``decay`` 必须与现值一致（|差| <= 1e-6），否则报错——声明
    式，不静默改已存在神经元。「不存在」的判定见 ``_neuron_exists``：
    ``id >= len(neurons)``，或该槽是从未用过的占位（不在 ``_registered_at``、
    默认 EXC 参数、无入出边、``fire_count == 0``、未划入子网）。
``edges``
    对象列表。字段：``src`` / ``tgt``（int >= 0，必填，不能相同）、
    ``weight``（必填，> 0 的有限数）、``step``（必填，1..6 的整数）。边不存在
    → ``connect`` 创建；已存在 → ``weight``（|差| <= 1e-6）与 ``step`` 必须
    一致，否则报错。端点必须在「现有网络 ∪ 本次声明的 neurons」里。
``edges_drop``
    对象列表（2026-12-31 扩展）。字段：``src`` / ``tgt``（int >= 0，必填，不能
    相同）。语义：**按 (src, tgt) 删除现有边**（``disconnect``）——用于清理候选
    区的遗留边（实测：线上 22234 除环边外还挂着旧实验的 5 条入边，会把时钟周期
    从 11 拉成 5–6）。**幂等**：边已不存在 → 不算错，记入 ``edges_drop_missing``
    （删过一次后配置每次加载重放都走这条分支）。端点必须在「现有网络 ∪ 本次声明
    的 neurons」里；同一对 (src,tgt) 不能同时出现在 ``edges`` 与 ``edges_drop``
    （schema 报错）。落地在 edges 之后、子网之前（被声明删除的越权出边删掉后
    ``set_subnet`` 的越权检查才通过）。

三个键都可省。**都省时行为与扩展前逐位一致**：``load`` 的规范化结果不含这些
键（「缺省为空」体现在 apply / validate 内部按 ``[]`` 处理），``dump`` 也不
输出它们（拓扑导出不在本模块范围内）。

声明式触发（可选，2026-12-31 扩展）
----------------------------------
顶层可选 ``firings``：运行期「什么时候往哪个神经元注一次强度」（种子 / 脉冲
源）。**本模块只做校验、规范化与回传**（``apply_subnet_config`` 返回
``firings`` 列表），真正的触发时机由 ``SNNRegion`` 在每次开窗前决定
（``SNN.step_with_learning(..., triggers={nid: strength})``，注入发生在
``_prepare_rest()`` 沉降之后，不会被漏电吃掉）::

    "firings": [{"neurons": [15], "strength": 2.0, "if_quiet": true,
                 "quiet_ticks": 20, "max_total": 1, "every_n": 0}]

字段（除 ``neurons`` 外都可省）：

``neurons``
    非空非负整数列表；每个 id 必须在「现有网络 ∪ 本次声明的 neurons」里
    （否则拓扑校验报错、strict 下什么都不落地）。
``strength``
    注入强度，> 0 的有限数，默认 2.0（与 ``input_neurons`` 统一 strength
    同语义：膜电位 += strength、gain=1.0）。
``if_quiet``
    默认 false。true = **仅当「子网时钟静默」时才触发**：网络有 persist 子网
    时看 P 内神经元最近 ``quiet_ticks`` 拍内有没有放过电；没有 P 时看全网
    ``is_quiescent()``。种子用 true：时钟在响就不踢（每窗都踢会破坏节拍），
    时钟停了/重启后才补一脚。
``quiet_ticks``
    ``if_quiet`` 的静默判据窗口（拍），>= 1 的整数，默认 20（两个 10 拍周期）。
``every_n``
    节流：距上次触发至少间隔 N 个窗口（按「被触发检查的窗口」计），0 = 不限。
``max_total``
    触发次数上限（**每个进程内**计数，进程重启/重新加载配置即清零），
    0 = 不限。配合 ``if_quiet=true`` 时上限只是保险丝（时钟正常时不触发）。

``firings`` 键缺省时 ``load`` 的规范化结果不含该键（与扩展前逐位一致）；
``dump`` 不导出。strict 原子性同样覆盖它：firings 有错 → 神经元 / 边 / 子网
一个都不创建。

- **校验先模拟**：validate / apply 都把声明的 neurons / edges 算进虚拟拓扑
  （``_VirtualTopology``）再做子网校验——「persist 子网的读出边正是本次声明的
  edge」不会因网上还没有这条边而误报越权。
- **原子性**：strict=True 时任何错误（schema / 拓扑 / 子网）→ 一个神经元、
  一条边、一个子网都不创建。拓扑错误与 strict 无关：拓扑非法就什么都不落地
  （拓扑是子网的前提，没有「跳过某条边」的语义）。
- **落地顺序**：neurons → edges → edges_drop → persist 子网（含临时白名单重放）
  → 非 persist 子网 → 重放临时白名单 → ``stp="off"`` 的边级置 0 → ``invalidate_cache``。
  persist 先于非 persist：``set_subnet`` 的越权检查扫「全部 P」的出边，网上已有
  旧 persist 子网（如线上 clock，``allow_out_to=[]``）时，本次配置新增的读出边
  只有在 persist 子网（带新白名单）先应用后才会被授权。

接口
----
- ``load_subnet_config(path)``：文件不存在 → ``None``；存在 → 读 JSON、校验
  schema、规范化返回；非法 → ``ValueError``（中文，指明字段）。
- ``validate_subnet_config(snn, cfg)``：返回错误消息列表（空 = 可应用）；
  不抛异常、不改 ``snn``。
- ``apply_subnet_config(snn, cfg, strict=True)``：应用；``strict=True`` 时
  有任何错误就一个神经元 / 一条边 / 一个子网都不动（先全量校验，失败直接返
  回，``snn`` 零改动）；``strict=False`` 跳过有错的子网、继续应用其余（被跳
  过的子网若牵连其它子网，按「划完后」的 P 集合反复预演，直到稳定）。
  返回 ``applied / errors / skipped / mode / stp_off_edges / warnings /
  neurons_created / edges_created / edges_existing / edges_dropped /
  edges_drop_missing``。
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

from services.brain.snn import NeuronType

DEFAULT_FILENAME = "snn_subnets.json"
SCHEMA_VERSION = 1

#: rest_mode 合法取值（None = 不写 SNN.subnet_rest）
REST_MODES = (None, "reset", "relax", "persist")
#: stp 合法取值（目前只实现 reset / off）
STP_MODES = ("reset", "off")
#: mode 合法取值（目前仅记录，不产生行为）
SUBNET_MODES = ("live", "shadow")

#: 一条子网声明允许的字段（顺序即落盘顺序）
_FIELDS = ("name", "neurons", "rest_mode", "ahp_u", "allow_out_to",
           "clear_on", "stp", "mode")
#: 顶层允许的字段
_TOP_FIELDS = ("version", "neurons", "edges", "edges_drop", "firings", "subnets")
#: 拓扑声明里神经元 / 边允许的字段
_NEURON_FIELDS = ("id", "type", "threshold", "decay")
_EDGE_FIELDS = ("src", "tgt", "weight", "step")
#: 声明式删边（edges_drop）允许的字段
_EDGE_DROP_FIELDS = ("src", "tgt")
#: 声明式触发（firings）允许的字段与默认值
_FIRING_FIELDS = ("neurons", "strength", "every_n", "max_total", "if_quiet", "quiet_ticks")
FIRING_DEFAULTS = {"strength": 2.0, "every_n": 0, "max_total": 0,
                   "if_quiet": False, "quiet_ticks": 20}
#: 神经元 type 的短名 → NeuronType 枚举名
NEURON_TYPE_ALIASES = {"exc": "EXCITATORY", "inh": "INHIBITORY", "input": "INPUT",
                       "output": "OUTPUT", "mod": "MODULATORY"}
_ALIAS_OF_NAME = {v: k for k, v in NEURON_TYPE_ALIASES.items()}
#: step 合法范围
STEP_MIN, STEP_MAX = 1, 6
#: 拓扑比较容差（weight / threshold / decay）
_TOL = 1e-6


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


def _canon_type(tp: Any) -> Optional[str]:
    """神经元 type → 短名（``exc`` 等）；无法识别 → None。

    接受短名（``exc`` / ``inh`` / ``input`` / ``output`` / ``mod``，大小写
    不敏感）与 NeuronType 枚举名（``EXCITATORY`` 等）。
    """
    if not isinstance(tp, str):
        return None
    s = tp.strip().lower()
    if s in NEURON_TYPE_ALIASES:
        return s
    for alias, name in NEURON_TYPE_ALIASES.items():
        if name.lower() == s:
            return alias
    return None


# ── schema 校验 / 规范化 ──────────────────────────────────────

def _topology_schema_errors(cfg: dict) -> List[str]:
    """顶层可选 ``neurons`` / ``edges`` 的结构与取值校验（不碰 snn）。"""
    errs: List[str] = []
    if "neurons" in cfg:
        ns = cfg["neurons"]
        if not isinstance(ns, list):
            errs.append("neurons 必须是对象列表，当前为 %s" % type(ns).__name__)
        else:
            seen_n: Dict[int, Tuple[str, Any, Any]] = {}
            for j, d in enumerate(ns):
                tag = "neurons[%d]" % j
                if not isinstance(d, dict):
                    errs.append("%s 必须是对象，当前为 %s" % (tag, type(d).__name__))
                    continue
                unknown = sorted(k for k in d if k not in _NEURON_FIELDS)
                if unknown:
                    errs.append("%s: 未知字段 %s（允许字段: %s）"
                                % (tag, unknown, list(_NEURON_FIELDS)))
                nid = d.get("id")
                if not _is_int(nid):
                    errs.append("%s.id 必须是整数，当前为 %r" % (tag, nid))
                elif nid < 0:
                    errs.append("%s.id 不能为负，当前为 %r" % (tag, nid))
                tp = _canon_type(d.get("type"))
                if tp is None:
                    errs.append("%s.type 只能是 %s（或枚举名），当前为 %r"
                                % (tag, list(NEURON_TYPE_ALIASES), d.get("type")))
                thr = d.get("threshold", None)
                if thr is not None and (not _is_num(thr) or float(thr) <= 0.0):
                    errs.append("%s.threshold 必须是 > 0 的有限数或 null，当前为 %r"
                                % (tag, thr))
                dc = d.get("decay", None)
                if dc is not None and (not _is_num(dc) or not (0.0 < float(dc) <= 1.0)):
                    errs.append("%s.decay 必须是 (0, 1] 内的有限数或 null，当前为 %r"
                                % (tag, dc))
                if _is_int(nid) and nid >= 0 and tp is not None:
                    key = (tp, None if thr is None else float(thr),
                           None if dc is None else float(dc))
                    if nid in seen_n and seen_n[nid] != key:
                        errs.append("neurons: 神经元 %d 被重复声明且参数不一致" % nid)
                    seen_n.setdefault(nid, key)
    if "edges" in cfg:
        es = cfg["edges"]
        if not isinstance(es, list):
            errs.append("edges 必须是对象列表，当前为 %s" % type(es).__name__)
        else:
            seen_e: Dict[Tuple[int, int], Tuple[float, int]] = {}
            for j, d in enumerate(es):
                tag = "edges[%d]" % j
                if not isinstance(d, dict):
                    errs.append("%s 必须是对象，当前为 %s" % (tag, type(d).__name__))
                    continue
                unknown = sorted(k for k in d if k not in _EDGE_FIELDS)
                if unknown:
                    errs.append("%s: 未知字段 %s（允许字段: %s）"
                                % (tag, unknown, list(_EDGE_FIELDS)))
                src = d.get("src")
                tgt = d.get("tgt")
                if not _is_int(src) or src < 0:
                    errs.append("%s.src 必须是非负整数，当前为 %r" % (tag, src))
                if not _is_int(tgt) or tgt < 0:
                    errs.append("%s.tgt 必须是非负整数，当前为 %r" % (tag, tgt))
                if _is_int(src) and _is_int(tgt) and src == tgt:
                    errs.append("%s: src 与 tgt 不能相同（%r）" % (tag, src))
                w = d.get("weight")
                if "weight" not in d:
                    errs.append("%s: 缺少 weight 字段（> 0 的有限数）" % tag)
                elif not _is_num(w) or float(w) <= 0.0:
                    errs.append("%s.weight 必须是 > 0 的有限数，当前为 %r" % (tag, w))
                st = d.get("step")
                if "step" not in d:
                    errs.append("%s: 缺少 step 字段（1..6 的整数）" % tag)
                elif not _is_int(st) or not (STEP_MIN <= st <= STEP_MAX):
                    errs.append("%s.step 必须是 %d..%d 的整数，当前为 %r"
                                % (tag, STEP_MIN, STEP_MAX, st))
                if (_is_int(src) and src >= 0 and _is_int(tgt) and tgt >= 0
                        and src != tgt and _is_num(w) and float(w) > 0.0
                        and _is_int(st) and STEP_MIN <= st <= STEP_MAX):
                    key = (src, tgt)
                    val = (float(w), int(st))
                    if key in seen_e and seen_e[key] != val:
                        errs.append("edges: 边 %d→%d 被重复声明且参数不一致" % (src, tgt))
                    seen_e.setdefault(key, val)
    if "edges_drop" in cfg:
        ds = cfg["edges_drop"]
        if not isinstance(ds, list):
            errs.append("edges_drop 必须是对象列表，当前为 %s" % type(ds).__name__)
        else:
            decl_keys = set()
            if isinstance(cfg.get("edges"), list):
                for d in cfg["edges"]:
                    if (isinstance(d, dict) and _is_int(d.get("src"))
                            and _is_int(d.get("tgt"))):
                        decl_keys.add((int(d["src"]), int(d["tgt"])))
            for j, d in enumerate(ds):
                tag = "edges_drop[%d]" % j
                if not isinstance(d, dict):
                    errs.append("%s 必须是对象，当前为 %s" % (tag, type(d).__name__))
                    continue
                unknown = sorted(k for k in d if k not in _EDGE_DROP_FIELDS)
                if unknown:
                    errs.append("%s: 未知字段 %s（允许字段: %s）"
                                % (tag, unknown, list(_EDGE_DROP_FIELDS)))
                src = d.get("src")
                tgt = d.get("tgt")
                if not _is_int(src) or src < 0:
                    errs.append("%s.src 必须是非负整数，当前为 %r" % (tag, src))
                if not _is_int(tgt) or tgt < 0:
                    errs.append("%s.tgt 必须是非负整数，当前为 %r" % (tag, tgt))
                if _is_int(src) and _is_int(tgt) and src == tgt:
                    errs.append("%s: src 与 tgt 不能相同（%r）" % (tag, src))
                if (_is_int(src) and _is_int(tgt)
                        and (int(src), int(tgt)) in decl_keys):
                    errs.append("%s: 边 %d→%d 同时出现在 edges 声明里"
                                "（不能既声明创建又声明删除）" % (tag, src, tgt))
    return errs


def _firings_schema_errors(cfg: dict) -> List[str]:
    """顶层可选 ``firings``（声明式触发）的结构与取值校验（不碰 snn）。"""
    errs: List[str] = []
    if "firings" not in cfg:
        return errs
    fs = cfg["firings"]
    if not isinstance(fs, list):
        return ["firings 必须是对象列表，当前为 %s" % type(fs).__name__]
    for j, d in enumerate(fs):
        tag = "firings[%d]" % j
        if not isinstance(d, dict):
            errs.append("%s 必须是对象，当前为 %s" % (tag, type(d).__name__))
            continue
        unknown = sorted(k for k in d if k not in _FIRING_FIELDS)
        if unknown:
            errs.append("%s: 未知字段 %s（允许字段: %s）"
                        % (tag, unknown, list(_FIRING_FIELDS)))
        nids = d.get("neurons")
        if not isinstance(nids, list) or not nids:
            errs.append("%s.neurons 必须是非空的整数列表，当前为 %r" % (tag, nids))
        else:
            for x in nids:
                if not _is_int(x) or x < 0:
                    errs.append("%s.neurons 只能含非负整数，当前有 %r" % (tag, x))
        st = d.get("strength", FIRING_DEFAULTS["strength"])
        if st is not None and (not _is_num(st) or float(st) <= 0.0):
            errs.append("%s.strength 必须是 > 0 的有限数，当前为 %r" % (tag, st))
        for key in ("every_n", "max_total"):
            v = d.get(key, FIRING_DEFAULTS[key])
            if v is not None and (not _is_int(v) or v < 0):
                errs.append("%s.%s 必须是 >= 0 的整数（0=不限），当前为 %r"
                            % (tag, key, v))
        iq = d.get("if_quiet", FIRING_DEFAULTS["if_quiet"])
        if not isinstance(iq, bool):
            errs.append("%s.if_quiet 必须是布尔值，当前为 %r" % (tag, iq))
        qt = d.get("quiet_ticks", FIRING_DEFAULTS["quiet_ticks"])
        if qt is not None and (not _is_int(qt) or qt < 1):
            errs.append("%s.quiet_ticks 必须是 >= 1 的整数，当前为 %r" % (tag, qt))
    return errs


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
    unknown_top = sorted(k for k in cfg if k not in _TOP_FIELDS)
    if unknown_top:
        errs.append("未知顶层字段 %s（允许字段: %s）" % (unknown_top, list(_TOP_FIELDS)))
    errs.extend(_topology_schema_errors(cfg))
    errs.extend(_firings_schema_errors(cfg))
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
        # clear_on（采样即清零的触发者，2026-12-31）
        cl = s.get("clear_on", [])
        if not isinstance(cl, list):
            errs.append("%s.clear_on 必须是整数 id 列表，当前为 %s"
                        % (tag, type(cl).__name__))
        else:
            bad = [x for x in cl if not _is_int(x)]
            if bad:
                errs.append("%s.clear_on 含非整数项: %r" % (tag, bad[:5]))
            neg = [x for x in cl if _is_int(x) and x < 0]
            if neg:
                errs.append("%s.clear_on 含负 id: %r" % (tag, neg[:5]))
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
    """补默认值 + 排序去重（假定 schema 已通过校验）。

    拓扑键 ``neurons`` / ``edges`` / ``edges_drop`` 只在输入声明了它们时出现在结果里（旧配置
    的规范化结果与扩展前逐位一致）；内部一律按 ``norm.get(...) or []`` 取。
    """
    out: Dict[str, Any] = {"version": SCHEMA_VERSION}
    if "neurons" in cfg:
        by_id: Dict[int, dict] = {}
        for d in cfg["neurons"]:
            nid = int(d["id"])
            thr = d.get("threshold", None)
            dc = d.get("decay", None)
            by_id[nid] = {
                "id": nid,
                "type": _canon_type(d.get("type")),
                "threshold": None if thr is None else float(thr),
                "decay": None if dc is None else float(dc),
            }
        out["neurons"] = [by_id[k] for k in sorted(by_id)]
    if "edges" in cfg:
        seen: Dict[Tuple[int, int], dict] = {}
        for d in cfg["edges"]:
            key = (int(d["src"]), int(d["tgt"]))
            if key in seen:            # 同 (src,tgt) 参数相同 → 去重（不同 → schema 已报错）
                continue
            seen[key] = {"src": key[0], "tgt": key[1],
                         "weight": float(d["weight"]), "step": int(d["step"])}
        out["edges"] = [seen[k] for k in sorted(seen)]
    if "edges_drop" in cfg:
        drop_keys = sorted({(int(d["src"]), int(d["tgt"])) for d in cfg["edges_drop"]})
        out["edges_drop"] = [{"src": k[0], "tgt": k[1]} for k in drop_keys]
    if "firings" in cfg:
        fs: List[dict] = []
        for d in cfg["firings"]:
            st = d.get("strength")
            en = d.get("every_n")
            mt = d.get("max_total")
            iq = d.get("if_quiet")
            qt = d.get("quiet_ticks")
            fs.append({
                "neurons": sorted({int(x) for x in d["neurons"]}),
                "strength": float(FIRING_DEFAULTS["strength"] if st is None else st),
                "every_n": int(FIRING_DEFAULTS["every_n"] if en is None else en),
                "max_total": int(FIRING_DEFAULTS["max_total"] if mt is None else mt),
                "if_quiet": bool(FIRING_DEFAULTS["if_quiet"] if iq is None else iq),
                "quiet_ticks": int(FIRING_DEFAULTS["quiet_ticks"] if qt is None else qt),
            })
        out["firings"] = fs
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
        # clear_on 只在非空时出现（旧配置的规范化结果逐位不变，2026-12-31）
        _cl = sorted({int(x) for x in (s.get("clear_on") or [])})
        if _cl:
            subs[-1]["clear_on"] = _cl
    out["subnets"] = subs
    return out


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

def _neuron_exists(snn, nid: int) -> bool:
    """神经元 ``nid`` 是否「已存在」（声明式 ensure 的判定）。

    - ``nid >= len(snn.neurons)``（或 < 0）→ 不存在（``add_neuron`` 会扩展 list）。
    - 槽位在 list 里但是**从未用过的占位**：不在 ``_registered_at``（``add_neuron``
      必登记）、默认 EXC 参数（threshold 1.0 / decay 0.95）、无入边无出边、
      ``fire_count == 0``、未划入子网 → 视为不存在（可被声明创建；创建后登记
      进 ``_registered_at``，重复 apply 即判为已存在 → 幂等）。注意 ``ahp_u``
      不作为判据：``SNN.__init__`` 会按 env 默认给所有占位槽一起设值。
    - 其余一律算已存在 → 只做一致性校验，不静默改。
    """
    real = getattr(snn, "neurons", None) or []
    if nid < 0 or nid >= len(real):
        return False
    neu = real[nid]
    if nid in (getattr(snn, "_registered_at", None) or {}):
        return True
    if int(getattr(neu, "fire_count", 0) or 0) != 0:
        return True
    if str(getattr(neu, "subnet", "") or ""):
        return True
    if (getattr(snn, "out_edges", None) or {}).get(nid):
        return True
    if (getattr(snn, "in_edges", None) or {}).get(nid):
        return True
    if getattr(neu, "neuron_type", None) != NeuronType.EXCITATORY:
        return True
    if abs(float(getattr(neu, "threshold", 1.0)) - 1.0) > _TOL:
        return True
    if abs(float(getattr(neu, "decay", 0.95)) - 0.95) > _TOL:
        return True
    return False


class _VNeuron:
    """虚拟拓扑里的神经元占位（只带子网校验要用的两个属性）。"""
    __slots__ = ("id", "subnet")

    def __init__(self, nid: int, subnet: str = ""):
        self.id = nid
        self.subnet = subnet


class _VirtualTopology:
    """校验用的只读虚拟拓扑：现有网络 + 本次声明的 neurons / edges（尚未落地）。

    只暴露 ``_validate_batch`` 用到的四个属性，不持有也不修改真网。
    """
    __slots__ = ("neurons", "out_edges", "subnet_rest", "subnet_out_allow")

    def __init__(self, neurons, out_edges, subnet_rest, subnet_out_allow):
        self.neurons = neurons
        self.out_edges = out_edges
        self.subnet_rest = subnet_rest
        self.subnet_out_allow = subnet_out_allow


def _virtual_topology(snn, norm: dict) -> _VirtualTopology:
    """把声明的 neurons / edges 并进现有网络，得到校验用虚拟拓扑。"""
    real = list(getattr(snn, "neurons", None) or [])
    n_real = len(real)
    decl = norm.get("neurons") or []
    edges = norm.get("edges") or []
    ids = [n_real - 1] + [d["id"] for d in decl]
    for e in edges:
        ids.append(e["src"])
        ids.append(e["tgt"])
    n_virt = max(n_real, max(ids) + 1 if ids else 0)
    neurons: List[_VNeuron] = []
    for i in range(n_virt):
        if i < n_real:
            neurons.append(_VNeuron(i, str(getattr(real[i], "subnet", "") or "")))
        else:
            neurons.append(_VNeuron(i, ""))
    out: Dict[int, set] = {}
    for src, d in (getattr(snn, "out_edges", None) or {}).items():
        out[int(src)] = set(d.keys())
    for e in edges:
        out.setdefault(e["src"], set()).add(e["tgt"])
    for e in (norm.get("edges_drop") or []):
        (out.get(e["src"]) or set()).discard(e["tgt"])
    return _VirtualTopology(neurons, out,
                            dict(getattr(snn, "subnet_rest", None) or {}),
                            dict(getattr(snn, "subnet_out_allow", None) or {}))


def _topology_errors(snn, norm: dict) -> List[str]:
    """声明的 neurons / edges 与现网是否自洽（不碰 snn）。"""
    errs: List[str] = []
    real = list(getattr(snn, "neurons", None) or [])
    n_real = len(real)
    decl = norm.get("neurons") or []
    edges = norm.get("edges") or []
    out_edges = getattr(snn, "out_edges", None) or {}

    for d in decl:
        nid = d["id"]
        if not _neuron_exists(snn, nid):
            continue                       # 不存在 → 本次创建（ensure）
        neu = real[nid]
        want = NEURON_TYPE_ALIASES[d["type"]]
        cur = getattr(neu, "neuron_type", None)
        cur_name = str(getattr(cur, "name", cur))
        if cur_name != want:
            errs.append("neurons: 神经元 %d 已存在且类型为 %s，与声明的 type=%r 不一致"
                        "（声明式：不静默改已存在神经元）" % (nid, cur_name, d["type"]))
        if d["threshold"] is not None:
            cur_thr = float(getattr(neu, "threshold", 0.0))
            if abs(cur_thr - d["threshold"]) > _TOL:
                errs.append("neurons: 神经元 %d 已存在且 threshold=%r 与声明的 %r 不一致"
                            "（声明式：不静默改已存在神经元）"
                            % (nid, cur_thr, d["threshold"]))
        if d["decay"] is not None:
            cur_dc = float(getattr(neu, "decay", 0.0))
            if abs(cur_dc - d["decay"]) > _TOL:
                errs.append("neurons: 神经元 %d 已存在且 decay=%r 与声明的 %r 不一致"
                            "（声明式：不静默改已存在神经元）"
                            % (nid, cur_dc, d["decay"]))

    known = set(range(n_real)) | {d["id"] for d in decl}
    for e in edges:
        src, tgt = e["src"], e["tgt"]
        missing = [x for x in (src, tgt) if x not in known]
        if missing:
            errs.append("edges: 边 %d→%d 的端点 %s 既不在现有网络中，也未在本次声明的"
                        " neurons 中（现有网络共 %d 个神经元）"
                        % (src, tgt, missing, n_real))
            continue
        conn = (out_edges.get(src) or {}).get(tgt)
        if conn is None:
            continue                       # 不存在 → 本次创建
        cur_w = float(getattr(conn, "weight", 0.0))
        if abs(cur_w - e["weight"]) > _TOL:
            errs.append("edges: 边 %d→%d 已存在且 weight=%r 与声明的 %r 不一致"
                        "（声明式：不静默改已存在边）" % (src, tgt, cur_w, e["weight"]))
        cur_st = int(getattr(conn, "step", 0))
        if cur_st != e["step"]:
            errs.append("edges: 边 %d→%d 已存在且 step=%r 与声明的 %r 不一致"
                        "（声明式：不静默改已存在边）" % (src, tgt, cur_st, e["step"]))
    # edges_drop（2026-12-31）：只查端点存在；「边本身已不存在」不算错——
    # 删过一次之后网络里就没有这条边了，配置每次加载都要幂等（记入
    # apply 结果的 edges_drop_missing）。
    for j, e in enumerate(norm.get("edges_drop") or []):
        src, tgt = e["src"], e["tgt"]
        missing = [x for x in (src, tgt) if x not in known]
        if missing:
            errs.append("edges_drop[%d]: 边 %d→%d 的端点 %s 既不在现有网络中，"
                        "也未在本次声明的 neurons 中（现有网络共 %d 个神经元）"
                        % (j, src, tgt, missing, n_real))
    for j, f in enumerate(norm.get("firings") or []):
        missing = [x for x in f["neurons"] if x not in known]
        if missing:
            errs.append("firings[%d]: 神经元 %s 既不在现有网络中，也未在本次声明的"
                        " neurons 中（现有网络共 %d 个神经元）"
                        % (j, missing, n_real))
    return errs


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

    不抛异常、不改 ``snn``。检查项：schema（version / 字段类型 / 取值 / 未知
    键）、声明的 neurons / edges 与现网自洽（已存在者的 type / threshold /
    decay / weight / step 必须与声明一致；边端点必须在「现有网络 ∪ 本次声明
    的 neurons」里）、子网名非空且唯一、neurons 存在且非空且不重叠（含不跨子
    网改划、不静默缩容）、allow_out_to 目标存在、persist 子网越权边（按
    「划完后」的 P 集合预演，同一批多个 persist 子网互相允许）、``mode`` /
    ``stp`` 取值、``firings`` 的结构与引用（触发神经元必须在「现有网络 ∪
    本次声明的 neurons」里）。

    声明的 neurons / edges 会先并进**虚拟拓扑**再做子网校验——「persist 子网
    的读出边正是本次声明的 edge」不会误报越权；声明了指向白名单之外的边则
    照样报越权。
    """
    errs = _schema_errors(cfg)
    if errs:
        return errs
    norm = _normalize(cfg)
    topo_errs = _topology_errors(snn, norm)
    vnet = _virtual_topology(snn, norm)
    per, glob = _validate_batch(vnet, norm["subnets"])
    out: List[str] = list(topo_errs)
    for s in norm["subnets"]:
        out.extend(per[s["name"]])
    out.extend(glob)
    return out


# ── 应用 ──────────────────────────────────────────────────────

def _snapshot(snn) -> dict:
    """应用前的可回滚快照（子网归属 / 子网表 / P 缓存 / 拓扑规模 / 登记表）。"""
    return {
        "subnet": [str(getattr(x, "subnet", "") or "") for x in snn.neurons],
        "ahp_u": [float(getattr(x, "ahp_u", 0.0) or 0.0) for x in snn.neurons],
        "rest": dict(getattr(snn, "subnet_rest", None) or {}),
        "ahp_map": dict(getattr(snn, "subnet_ahp", None) or {}),
        "allow": dict(getattr(snn, "subnet_out_allow", None) or {}),
        "clear_on": dict(getattr(snn, "subnet_clear_on", None) or {}),
        "cache": getattr(snn, "_persist_ids_cache", None),
        "n_neurons": len(snn.neurons),
        "num_neurons": getattr(snn, "num_neurons", None),
        "registered": dict(getattr(snn, "_registered_at", None) or {}),
        "created_edges": [],
        "dropped_edges": [],               # [(src, tgt, Connection)] 供回滚还原
    }


def _restore(snn, snap: dict) -> None:
    # 拓扑回滚：删掉本次新建的边、截掉本次新增的神经元、还原登记表
    out_edges = getattr(snn, "out_edges", None) or {}
    in_edges = getattr(snn, "in_edges", None) or {}
    for src, tgt in snap.get("created_edges") or []:
        try:
            if hasattr(snn, "disconnect"):
                snn.disconnect(src, tgt)
        except Exception:
            pass
        (out_edges.get(src) or {}).pop(tgt, None)
        (in_edges.get(tgt) or {}).pop(src, None)
        if src in out_edges and not out_edges[src]:
            out_edges.pop(src, None)       # 不留空壳（defaultdict 访问过就会留键）
        if tgt in in_edges and not in_edges[tgt]:
            in_edges.pop(tgt, None)
    # 拓扑回滚：把本次删掉的边（原 Connection 对象）放回去
    for src, tgt, conn in snap.get("dropped_edges") or []:
        try:
            out_edges.setdefault(src, {})[tgt] = conn
            in_edges.setdefault(tgt, {})[src] = conn
        except Exception:
            pass
    n0 = snap.get("n_neurons")
    if n0 is not None and len(snn.neurons) > n0:
        del snn.neurons[n0:]
    if snap.get("num_neurons") is not None:
        snn.num_neurons = snap["num_neurons"]
    if snap.get("registered") is not None and hasattr(snn, "_registered_at"):
        snn._registered_at = dict(snap["registered"])
    if hasattr(snn, "_view_dirty"):
        snn._view_dirty = True
    for x, sub, ahp in zip(snn.neurons, snap["subnet"], snap["ahp_u"]):
        x.subnet = sub
        x.ahp_u = ahp
    snn.subnet_rest = dict(snap["rest"])
    snn.subnet_ahp = dict(snap["ahp_map"])
    snn.subnet_out_allow = dict(snap["allow"])
    snn.subnet_clear_on = dict(snap.get("clear_on") or {})
    if hasattr(snn, "_clear_map_cache"):
        snn._clear_map_cache = None
    if hasattr(snn, "_persist_ids_cache"):
        snn._persist_ids_cache = None
    if hasattr(snn, "invalidate_cache"):
        snn.invalidate_cache(rebuild=True)


def apply_subnet_config(snn, cfg: dict, strict: bool = True) -> dict:
    """把子网声明（含可选拓扑 neurons / edges / edges_drop）应用到 ``snn``。

    返回 ``{"applied": [names], "errors": [str], "skipped": [names],
    "mode": {name: mode}, "stp_off_edges": int, "warnings": [str],
    "neurons_created": [ids], "edges_created": [[src, tgt], ...],
    "edges_existing": int, "edges_dropped": [[src, tgt], ...],
    "edges_drop_missing": [[src, tgt], ...], "firings": [归一化后的触发声明, ...]}``：

    - ``strict=True``（默认）：先全量校验（schema → 拓扑 → 子网），有任何错误
      → 一个神经元、一条边、一个子网都不创建（``applied=[]``、``skipped``
      列出全部子网名、``snn`` 零改动）。
    - ``strict=False``：跳过有错的子网（原因记在 ``errors``、名字记在
      ``skipped``），继续应用其余；被跳过的子网若牵连其它子网（例如 persist
      子网的读出边落点被跳掉），按「划完后」的 P 集合反复预演直到稳定。
      **拓扑错误例外**：声明的 neurons / edges 与现网不自洽时（不管 strict）
      一个都不创建、全部子网记 skipped——拓扑是子网的前提，没有「跳过某条
      边」的语义。
    - 落地顺序：neurons（按 id 升序，不存在才 ``add_neuron``）→ edges（不存在
      才 ``connect``）→ edges_drop（按 ``(src,tgt)`` ``disconnect``；边已不存在
      记入 ``edges_drop_missing``，不算错——删过一次后配置重放必须幂等）→
      persist 子网（含临时白名单重放）→ 非 persist 子网 →
      重放临时白名单 → ``stp="off"`` 的读出边置 0 → ``invalidate_cache``。
      （edges_drop 在子网之前：被声明删除的越权出边删掉后 set_subnet 才通过。）
      （persist 先于非 persist：旧 persist 子网的白名单要先被本次配置更新，
      否则它的新读出边会在应用非 persist 子网时被误报越权。）
    - 同一批多个 persist 子网互相有边时，先临时把「指向尚未应用的 persist 子
      网的落点」并入白名单，全部应用完后再用真实白名单重放一次。
    - ``stp == "off"`` 的子网：把「源在本子网、靶不在本子网」的出边（读出边）
      的 ``_stp_u_dep/_stp_u_fac`` 置 0（对象传播路径生效；view 运行时见模块
      docstring），条数记在 ``stp_off_edges``。
    - 应用后 ``_persist_ids_cache`` 置 ``None``，``SNNVectorized`` 另
      ``invalidate_cache(rebuild=True)``。
    - ``warnings``（列表，通常为空）：目前只用于提示「view 运行时下
      stp="off" 的按边关闭不生效」。
    - 幂等：同一 ``snn`` 重复 apply 同一 cfg 不抛错、结果一致；第二次起
      ``neurons_created == []``、``edges_created == []``、``edges_existing``
      为声明边数、``edges_dropped == []``、``edges_drop_missing`` 为声明删除边数。
    - ``firings``（声明式触发）只做校验 + 回传（本模块不执行触发，见模块
      docstring）；有错按拓扑错误处理（什么都不落地）。
    - 应用途中若意外抛错：回滚到应用前状态（含本次新建的边 / 神经元）并把
      异常原样抛出。
    """
    res: Dict[str, Any] = {"applied": [], "errors": [], "skipped": [],
                           "mode": {}, "stp_off_edges": 0, "warnings": [],
                           "neurons_created": [], "edges_created": [],
                           "edges_existing": 0, "edges_dropped": [],
                           "edges_drop_missing": [], "firings": []}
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
    decl_neurons = norm.get("neurons") or []
    decl_edges = norm.get("edges") or []
    # 声明式删边集合：钉在 snn 上，任何路径再 connect 同一对都被拒绝
    # （2026-12-31 线上实测：live 下旧实验入边 22250/22251/22252/22254/22262→22234
    # 被某条路径复活，把时钟环周期从 11 拉成 5–6；edges_drop 是声明式删除，
    # 删掉的边不允许被发育重连/回放/撤销重新连回来）。空集 → 零行为变化。
    try:
        snn._subnet_forbidden_edges = frozenset(
            (int(e["src"]), int(e["tgt"])) for e in (norm.get("edges_drop") or []))
    except Exception:
        pass

    # 1) 拓扑自洽性（先全量校验，失败则一个都不创建）
    topo_errs = _topology_errors(snn, norm)
    if topo_errs:
        res["errors"] = list(topo_errs)
        res["skipped"] = [s["name"] for s in subnets]
        return res

    # 2) 子网校验：在「现网 + 声明拓扑」的虚拟拓扑上预演
    vnet = _virtual_topology(snn, norm)
    per, glob = _validate_batch(vnet, subnets)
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
            per, glob = _validate_batch(vnet, active)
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
    if not active and subnets:
        return res                        # 全部子网被跳过：拓扑也不落地

    snap = _snapshot(snn)
    n_off = 0
    n_existing = 0
    created_neurons: List[int] = []
    created_edges: List[List[int]] = []
    dropped_edges: List[List[int]] = []
    drop_missing: List[List[int]] = []
    try:
        # 3) neurons → edges（ensure：不存在才创建）
        for d in decl_neurons:
            if _neuron_exists(snn, d["id"]):
                continue
            ntype = NeuronType[NEURON_TYPE_ALIASES[d["type"]]]
            snn.add_neuron(d["id"], ntype,
                           threshold=(1.0 if d["threshold"] is None else d["threshold"]),
                           decay=(0.95 if d["decay"] is None else d["decay"]))
            created_neurons.append(int(d["id"]))
        for e in decl_edges:
            cur = ((getattr(snn, "out_edges", None) or {}).get(e["src"]) or {})
            if e["tgt"] in cur:
                n_existing += 1
                continue
            if not snn.connect(e["src"], e["tgt"], weight=e["weight"], step=e["step"]):
                raise RuntimeError("connect(%d→%d) 失败（端点不存在或自环）"
                                   % (e["src"], e["tgt"]))
            created_edges.append([int(e["src"]), int(e["tgt"])])
            snap["created_edges"].append((int(e["src"]), int(e["tgt"])))
        # 3.5) edges_drop（2026-12-31）：按 (src,tgt) 删边。
        # 幂等：边已不存在 → 记入 edges_drop_missing，不算错（配置每次加载都会重放）。
        # 放在子网应用之前：若某条越权出边被声明删除，删掉后 set_subnet 的越权检查才通过。
        for e in (norm.get("edges_drop") or []):
            _src, _tgt = int(e["src"]), int(e["tgt"])
            _cur = ((getattr(snn, "out_edges", None) or {}).get(_src) or {})
            if _tgt not in _cur:
                drop_missing.append([_src, _tgt])
                continue
            _conn = _cur[_tgt]
            if hasattr(snn, "disconnect"):
                _ok = bool(snn.disconnect(_src, _tgt))
            else:
                (getattr(snn, "out_edges", None) or {}).get(_src, {}).pop(_tgt, None)
                (getattr(snn, "in_edges", None) or {}).get(_tgt, {}).pop(_src, None)
                _ok = True
            if not _ok:
                raise RuntimeError("disconnect(%d→%d) 失败" % (_src, _tgt))
            snap["dropped_edges"].append((_src, _tgt, _conn))
            dropped_edges.append([_src, _tgt])
        # 4) 子网：**先 persist、后非 persist**（2026-12-31 修）
        # 为什么是这个顺序：set_subnet 的越权检查扫的是「全部 P」的出边。若网上
        # 已有旧 persist 子网（线上实测：clock 已以 allow_out_to=[] 落盘），而
        # 本次配置新增了它的读出边（22234→208），先应用非 persist 子网
        # （readout）时旧 P 的白名单还没被本次配置更新 → 误报「persist 子网有
        # 越权出边」。先应用 persist（白名单随本次配置一起生效）再应用非
        # persist，旧 P 的新出边就已获授权。校验阶段（_validate_batch 按「划完
        # 后」的 P 预演）不受顺序影响。
        non_persist = [s for s in active if s["rest_mode"] != "persist"]
        persist_subs = [s for s in active if s["rest_mode"] == "persist"]
        # 2027-01-01 修：本次配置要**更新白名单**的 persist 子网，先把新旧白名单
        # 并集临时写进 snn.subnet_out_allow。否则先应用的 persist 子网（如 clock）
        # 做越权检查时会按「后应用子网（如 latch）的旧白名单」扫它本次新增的读出
        # 边 → 误报「persist 子网有越权出边」（实测：latch 新增 45271→45809 并在
        # 同一份配置里把 45809 加进 allow_out_to，apply 仍报错）。并集只作校验期
        # 通行证：随后每个 persist 子网都会用本次配置的**精确**白名单重设一遍。
        for s in persist_subs:
            try:
                _old = frozenset(getattr(snn, "subnet_out_allow", {}).get(s["name"]) or ())
            except Exception:
                _old = frozenset()
            try:
                snn.subnet_out_allow[s["name"]] = _old | frozenset(s["allow_out_to"])
            except Exception:
                pass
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
                           ahp_u=s["ahp_u"], allow_out_to=(allow or None),
                           clear_on=(s.get("clear_on") or None))
            if extra:
                temp_applied.append(s)
        for s in non_persist:
            snn.set_subnet(s["neurons"], s["name"], rest_mode=s["rest_mode"],
                           ahp_u=s["ahp_u"],
                           allow_out_to=(s["allow_out_to"] or None),
                           clear_on=(s.get("clear_on") or None))
        for s in temp_applied:
            snn.set_subnet(s["neurons"], s["name"], rest_mode="persist",
                           ahp_u=s["ahp_u"],
                           allow_out_to=(s["allow_out_to"] or None),
                           clear_on=(s.get("clear_on") or None))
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
    if hasattr(snn, "_clear_map_cache"):
        snn._clear_map_cache = None          # 清零触发者反查表按新归属重算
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
    res["neurons_created"] = created_neurons
    res["edges_created"] = created_edges
    res["edges_existing"] = n_existing
    res["edges_dropped"] = dropped_edges
    res["edges_drop_missing"] = drop_missing
    res["firings"] = [dict(f) for f in (norm.get("firings") or [])]
    return res


# ── 导出 ──────────────────────────────────────────────────────

def _live_topology(snn, nids) -> Tuple[List[dict], List[dict]]:
    """活网拓扑快照（dump include_topology 与 topology_diff 共用）。

    neurons：``nids`` 里存在的每个神经元 → ``{id, type, threshold, decay}``
    edges  ：源在 ``nids`` 里的全部出边 → ``{src, tgt, weight, step}``
    """
    real = list(getattr(snn, "neurons", None) or [])
    n_real = len(real)
    out_edges = getattr(snn, "out_edges", None) or {}
    neu: List[dict] = []
    for nid in sorted(int(x) for x in nids if _is_int(x)):
        if nid < 0 or nid >= n_real:
            continue
        n = real[nid]
        cur = getattr(n, "neuron_type", None)
        nm = str(getattr(cur, "name", cur))
        tp = _ALIAS_OF_NAME.get(nm, nm.lower())
        neu.append({"id": nid, "type": tp,
                    "threshold": float(getattr(n, "threshold", 0.0)),
                    "decay": float(getattr(n, "decay", 0.0))})
    edg: List[dict] = []
    for src in sorted(int(x) for x in nids if _is_int(x)):
        for tgt, c in (out_edges.get(src) or {}).items():
            edg.append({"src": int(src), "tgt": int(tgt),
                        "weight": float(getattr(c, "weight", 0.0)),
                        "step": int(getattr(c, "step", 0))})
    return neu, edg


def topology_diff(snn, cfg: dict) -> dict:
    """声明式配置 ↔ 活网拓扑差异（只读审计，2027-01-01，§8.17）。

    查三类（只报不修）：
      1. 声明的 ``neurons``：网中缺失 / type·threshold·decay 不一致
      2. 声明的 ``edges``  ：网中缺失 / weight·step 不一致
      3. ``edges_undeclared``：活网里「声明神经元 ∪ 子网神经元」的出边，既不在
         ``edges`` 也不在 ``edges_drop`` 里 —— 未声明残留/发育新增（2027-01-01
         的 45271→45275 旧边残留正是这一类）

    返回 ``{"ok": bool, "neurons_missing": [...], "neuron_mismatch": [...],
    "edges_missing": [...], "edge_mismatch": [...], "edges_undeclared": [...]}``。
    异常不抛：记 ``error`` 且 ``ok=False``。
    """
    res: Dict[str, Any] = {
        "ok": True, "neurons_missing": [], "neuron_mismatch": [],
        "edges_missing": [], "edge_mismatch": [], "edges_undeclared": [],
    }
    try:
        real = list(getattr(snn, "neurons", None) or [])
        n_real = len(real)
        out_edges = getattr(snn, "out_edges", None) or {}
        decl_n = {int(d["id"]): d for d in (cfg.get("neurons") or [])
                  if isinstance(d, dict) and _is_int(d.get("id"))}
        decl_e = {(int(d["src"]), int(d["tgt"])): d for d in (cfg.get("edges") or [])
                  if isinstance(d, dict) and _is_int(d.get("src"))
                  and _is_int(d.get("tgt"))}
        drop_e = {(int(d["src"]), int(d["tgt"]))
                  for d in (cfg.get("edges_drop") or [])
                  if isinstance(d, dict) and _is_int(d.get("src"))
                  and _is_int(d.get("tgt"))}

        for nid in sorted(decl_n):
            d = decl_n[nid]
            if nid < 0 or nid >= n_real:
                res["neurons_missing"].append(nid)
                continue
            n = real[nid]
            cur = getattr(n, "neuron_type", None)
            cur_name = str(getattr(cur, "name", cur))
            want = NEURON_TYPE_ALIASES.get(_canon_type(d.get("type")) or "", "")
            if want and cur_name != want:
                res["neuron_mismatch"].append(
                    {"id": nid, "field": "type", "declared": d.get("type"),
                     "live": _ALIAS_OF_NAME.get(cur_name, cur_name.lower())})
            if d.get("threshold") is not None:
                cur_t = float(getattr(n, "threshold", 0.0))
                if abs(cur_t - float(d["threshold"])) > _TOL:
                    res["neuron_mismatch"].append(
                        {"id": nid, "field": "threshold",
                         "declared": float(d["threshold"]), "live": cur_t})
            if d.get("decay") is not None:
                cur_d = float(getattr(n, "decay", 0.0))
                if abs(cur_d - float(d["decay"])) > _TOL:
                    res["neuron_mismatch"].append(
                        {"id": nid, "field": "decay",
                         "declared": float(d["decay"]), "live": cur_d})

        for (src, tgt) in sorted(decl_e):
            d = decl_e[(src, tgt)]
            c = (out_edges.get(src) or {}).get(tgt)
            if c is None:
                res["edges_missing"].append([src, tgt])
                continue
            cur_w = float(getattr(c, "weight", 0.0))
            if abs(cur_w - float(d.get("weight", cur_w))) > _TOL:
                res["edge_mismatch"].append(
                    {"src": src, "tgt": tgt, "field": "weight",
                     "declared": float(d["weight"]), "live": cur_w})
            if _is_int(d.get("step")):
                cur_s = int(getattr(c, "step", 0))
                if cur_s != int(d["step"]):
                    res["edge_mismatch"].append(
                        {"src": src, "tgt": tgt, "field": "step",
                         "declared": int(d["step"]), "live": cur_s})

        scope = set(decl_n)
        for s in (cfg.get("subnets") or []):
            for nid in (s.get("neurons") or []):
                if _is_int(nid):
                    scope.add(int(nid))
        for src in sorted(scope):
            for tgt in (out_edges.get(src) or {}):
                key = (src, int(tgt))
                if key in decl_e or key in drop_e:
                    continue
                res["edges_undeclared"].append([src, int(tgt)])

        res["ok"] = not any(res[k] for k in (
            "neurons_missing", "neuron_mismatch", "edges_missing",
            "edge_mismatch", "edges_undeclared"))
    except Exception as e:                       # 审计工具绝不抛
        res["ok"] = False
        res["error"] = str(e)
    return res


def dump_subnet_config(snn, include_topology: bool = False) -> dict:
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

    ``include_topology=True``（2027-01-01，§8.17）：额外导出活网拓扑快照
    ``neurons``（子网神经元 → ``{id,type,threshold,decay}``）与 ``edges``
    （源在子网里的全部出边 → ``{src,tgt,weight,step}``），供 ``topology_diff``
    与离线审计用。默认 False → 返回结构与旧版逐字节一致（零回归）。
    """
    groups: Dict[str, List[int]] = {}
    for x in snn.neurons:
        nm = str(getattr(x, "subnet", "") or "")
        if nm:
            groups.setdefault(nm, []).append(int(x.id))
    rest_map = getattr(snn, "subnet_rest", None) or {}
    ahp_map = getattr(snn, "subnet_ahp", None) or {}
    allow_map = getattr(snn, "subnet_out_allow", None) or {}
    clear_map = getattr(snn, "subnet_clear_on", None) or {}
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
        _cl = sorted(int(v) for v in (clear_map.get(nm) or ()))
        if _cl:
            subs[-1]["clear_on"] = _cl
    out: Dict[str, Any] = {"version": SCHEMA_VERSION, "subnets": subs}
    if include_topology:
        # 拓扑快照（2027-01-01，§8.17）：子网神经元 + 它们的全部出边。
        # 用途：与声明配置做 diff（topology_diff）或离线复现 / 审计。
        _nids = {int(x) for ids in groups.values() for x in ids if _is_int(x)}
        neu, edg = _live_topology(snn, _nids)
        out["neurons"] = neu
        out["edges"] = edg
    return out

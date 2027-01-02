"""services/brain/snn_region.py - SNN 脑区适配器

将 NeuralSignal 编码为 SNN 输入模式,执行 SNN 持续学习推理,将输出解码为 CognitionResult。

架构位置:
    ReasoningEngine._register_regions()
        → snn_region(signal, context, budget) → RegionResult
            → SNN.step_with_learning() → 融合推理+微学习+探索
            → 决策日志自动记录(JSONL)
            → 解码为 CognitionResult

持续学习:
    - 每个信号既是推理输入也是训练数据(在线学习)
    - EWC 防灾难性遗忘(重要权重保护)
    - 探索机制(混乱权利:随机扰动发现边界模式)
    - 自动调节探索率(稳定性↑→探索率↓,错误→探索率↑)

概率涌现:
    - SNN 输出布尔值,不直接暴露概率
    - 决策日志累积后查询 → 事后统计概率分布
    - 相同模式多次决策 → 准确率自然形成概率

反馈学习:
    /brain/learn → 反馈标注 → 微学习(不是批量训练)

持久化:
    SNN.save()/load() → JSON 文件(brain_config_dir/snn_network.json)
    决策日志 → JSONL 文件(brain_config_dir/snn_decision_log.jsonl)
"""
from __future__ import annotations

import asyncio
import functools
import gzip
import json
import logging
import math
import os
import threading
import time
from typing import Any, Dict, List, Optional, Tuple

from models.brain import Action, CognitionResult, NeuralSignal, _now_iso
from services.brain.snn import SNN, NeuronType
from services.brain.snn_vectorized import load_snn, create_default_snn
from services.brain.snn_subnet_config import (
    load_subnet_config as _load_subnet_config,
    apply_subnet_config as _apply_subnet_config,
    topology_diff as _topology_diff,
    DEFAULT_FILENAME as _SUBNET_CFG_FILENAME,
)
from services.brain.neuro_registry import (

    InputRegistry, OutputRegistry, ConceptRegistry,
)
from services.brain.cognitive_coder import _text_to_concepts
from services.brain import bitcode as _bitcode
from services.brain.compute_budget import snn_budget_ms as _snn_budget_ms

logger = logging.getLogger("brain.snn_region")

# ── SNN 图访问互斥锁（2026-12-29）────────────────────────────
# 发育循环（development_tick，实测 8.3s）原先在事件循环线程里同步执行，
# 整块阻塞 asyncio：SSE/HTTP/coordinator 全部停摆，同轮 reasoning 被拖长，
# 表现为"encode+step 只要 50ms 却记录 3~4s"。现由 core._development_tick
# 用 asyncio.to_thread 挪到工作线程——但工作线程与事件循环线程会并行读写
# 同一张 SNN 图（out_edges / neurons / 边数组），并发插入会触发
# "dictionary changed size during iteration"、边数组越界。
# 因此用 RLock 串行化所有图访问：reason / snn_iterate / development_tick。
# 锁只在单线程同步段内持有（reason 内唯一的 await 都在入口早段），
# 不会跨协程长期持有。
_GRAPH_LOCK = threading.RLock()
# 有推理正在等图锁（发育线程据此在让出点释放图锁，见 development._yield_point）
_REASON_WAITING = threading.Event()


def _graph_serialized_sync(fn):
    """同步图访问方法串行化装饰器。"""
    @functools.wraps(fn)
    def wrapper(*args, **kwargs):
        with _GRAPH_LOCK:
            return fn(*args, **kwargs)
    return wrapper


def _graph_serialized_async(fn):
    """异步图访问方法串行化装饰器（协程整体持锁）。

    竞争时（后台发育线程正持有图锁，一次约 3s，优化前 9s）分片等待并让出
    事件循环：否则事件循环线程会在 acquire 上被堵满整段发育时长，SSE/HTTP 全部停摆。
    """
    @functools.wraps(fn)
    async def wrapper(*args, **kwargs):
        if not _GRAPH_LOCK.acquire(blocking=False):
            _REASON_WAITING.set()
            try:
                while not _GRAPH_LOCK.acquire(timeout=0.05):
                    await asyncio.sleep(0)
            finally:
                _REASON_WAITING.clear()
        try:
            return await fn(*args, **kwargs)
        finally:
            _GRAPH_LOCK.release()
    return wrapper


def _default_brain_config_dir() -> str:
    configured = os.environ.get("BRAIN_CONFIG_DIR", "/app/config_data")
    if os.path.isdir(configured) or os.path.abspath(configured) == "/app/config_data":
        return configured
    local_data = os.path.abspath(os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(__file__)))), "data"))
    if os.path.isdir(local_data):
        return local_data
    return configured


def _on_disk_num_neurons(path: str) -> int:
    """读磁盘存档的神经元数：二进制头优先（微秒级），否则回退 JSON 全量解析。

    2026-12-28：_auto_save 的「神经元骤降保护」原来每次保存都 json.load
    整个 60MB 存档（实测 316ms/次，占单次写盘 2.2s 的 14%）。二进制存档
    头部就带计数，直接读文件头即可。返回 0 表示读不到（不阻断保存）。
    """
    try:
        if os.environ.get("BRAIN_SNN_BIN", "").strip().lower() in ("read", "rw", "write"):
            from services.brain import netbin as _netbin
            _bp = _netbin.bin_path_for(path)
            if os.path.exists(_bp):
                return int(_netbin.read_num_neurons(_bp))
        if os.path.exists(path):
            import json as _json
            with open(path, "r", encoding="utf-8") as _f:
                return int(_json.load(_f).get("num_neurons", 0) or 0)
    except Exception:
        pass
    return 0


# ── 信号类型 → 输入神经元 ID 映射 ─────────────────────────────
_SIGNAL_TO_NEURON = {
    "expense": 0,
    "invoice": 0,           # 费用类归并
    "payment": 0,
    "reimbursement": 0,
    "expense_approval": 0,  # 费用审批归并
    "approval_pending": 1,
    "purchase_order": 1,    # 采购订单归并
    "vendor_risk": 2,       # 供应商风险归并到阈值违规
    "threshold_breach": 2,
    "user_request": 3,
    "cron_alert": 4,
    "external_event": 5,
    "plugin_event": 5,      # 插件事件归并到外部事件
    "error": 6,
    "query": 7,
    "chitchat": 8,
    "chat": 8,          # SNN 聊天 sig_type（snn_reply 强制 chat）归并到 chitchat 神经元
    "dialogue": 8,      # 对话归并
    "conversation": 8,  # 会话归并
    "system": 9,
    "noise": 10,
}

# ── 输出神经元 ID → 决策类型映射 ──────────────────────────────

# 能力边界声明表（开放集识别：SNN 自述"不负责"的情形）
# 类型 → 无金额时的边界理由。这些不是网络故障，是**语义死区**：
# 先验通路依赖金额分桶神经元 12/13/14，无金额即通路动态不放电。
# 声明式（可解释、可审查）而非推断式——推断式判据会误报：
# 死区 inputs=[1] 静态照样可达 {32,34,35}，通路存在≠能力存在。
_SCOPE_DEAD_ZONES: Dict[str, str] = {
    "expense": "通路依赖金额分桶神经元 12/13/14，无金额即无判别依据",
    "invoice": "费用类归并到 expense 槽，同 expense",
    "payment": "费用类归并到 expense 槽，同 expense",
    "reimbursement": "费用类归并到 expense 槽，同 expense",
    "expense_approval": "费用类归并到 expense 槽，同 expense",
    "approval_pending": "通路依赖金额分桶神经元 12/13/14，无金额即无判别依据",
    "purchase_order": "采购归并到 approval_pending 槽，同 approval_pending",
}


def _payload_has_amount(payload: Optional[Dict[str, Any]]) -> bool:
    """payload 是否携带可分桶的金额。"""
    amount_neuron, _ = _payload_features(payload or {})
    return amount_neuron is not None


def _in_declared_dead_zone(sig_type: str, payload: Optional[Dict[str, Any]]) -> bool:
    """信号是否落入已声明的语义死区（先验类型 + 缺金额）。

    这是 SNN 对自身能力边界的显式声明：声明"这类信号缺关键特征时我不负责"，
    而非把无决策当故障累积。对外表现为 out_of_scope，由 rule/LLM 脑区承接。
    """
    key = (sig_type or "").lower()
    return key in _SCOPE_DEAD_ZONES and not _payload_has_amount(payload)


# 文本信号中，SNN 现阶段有概念表征的语义。仅当文本编码出的概念完全属于
# 这一类时，SNN 才自认有把握处理；否则视为"具体业务语义"，SNN 声明不负责。
# 背景：SNN 尚未有文字的概念表征（lexeme 通路仍是语块/字符生成，非语义理解），
# 报销/风险/查询等具体业务语义交给 rule/LLM/semantic 脑区，SNN 只保留纯聊天。
_TEXT_SNN_HANDLED_CONCEPTS = frozenset({
    "chitchat",
    "greeting",   # chitchat 子概念（2026-12-17）：问候
    "thanks",     # chitchat 子概念（2026-12-17）：道谢
    "farewell",   # chitchat 子概念（2026-12-17）：告别
    # 通用结构化逻辑（非业务特化）：SNN 能处理算术意图。
    # 数学是通用逻辑，与报销/审批等单个业务实例无关。
    # 用户 2026-12-09：业务逻辑太特化，SNN 不该碰；通用计算可以。
    "arithmetic",
    "math_add",
    "math_sub",
    "math_mul",
    "math_div",
    "math_sqrt",
    "math_compare",
})


def _text_is_snn_business_scope(text: str) -> bool:
    """文本是否超出 SNN 现阶段能力（具体业务语义）。

    对 text 信号用 _text_to_concepts 编码，若概念含任何非 chitchat 的
    业务语义（approval/danger/query/urgency/escalation/rejection/novelty
    等），说明这是 SNN 尚无概念表征的具体业务问题 → 返回 True，SNN 应
    声明 out_of_scope，由 rule/LLM/semantic 承接。
    """
    if not text:
        return False
    concepts = _text_to_concepts(text)
    if not concepts:
        # 无概念命中：可能是任意自然语言（SNN 无把握），视为业务范畴拦下，
        # 避免 SNN 用 lexeme 通路对未知文本硬答"什么"。
        return True
    # 只要含任一非 chitchat 概念，即超出 SNN 现阶段能力
    return any(k not in _TEXT_SNN_HANDLED_CONCEPTS for k in concepts)

_OUTPUT_DECISION = {
    32: "auto_approve",
    33: "reject",
    34: "escalate",
    35: "flag",
    36: "no_action",
    37: "chat",
}

# 方向3：概念→决策融合通道的可学习权重表
# 结构: {概念: {通道: 权重}}，通道 ∈ {"urg", "mag"}
# 默认系数与旧固定实现一致，训练后按反馈调整（上限 _CONCEPT_W_CEIL）
_DEFAULT_CONCEPT_DECISION_WEIGHTS = {
    "escalation": {"urg": 0.6},
    "danger": {"urg": 0.5},
    "urgency": {"urg": 0.5},
    "approval": {"mag": 0.4},
}
_CONCEPT_W_CEIL = 1.5   # 概念→通道权重上限
_CONCEPT_W_FLOOR = 0.1  # 概念→通道权重下限

# ── 概念预训练种子（P3）────────────────────────────────────
# 概念名模式 → 目标决策。新概念首次出现时（_ensure_concept_channel）
# 预置概念中继→目标输出连接，让概念第一次就能引导正确决策方向，
# 而非依赖真实反馈积累（无反馈历史的概念无法正确决策）。
# 这是"先验语义种子"：常见概念已知语义方向，不必等训练收敛。
_CONCEPT_PRETRAIN_SEEDS = {
    # 危险类 → escalate（风险信号应升级）
    "danger": "escalate",
    "risk": "escalate",
    "critical": "escalate",
    "violation": "escalate",
    "urgent": "escalate",
    "fire": "escalate",
    "alert": "escalate",
    # 紧急/升级类 → escalate
    "urgency": "escalate",
    "escalation": "escalate",
    "urgent_marker": "escalate",
    "risk_marker": "escalate",
    # 审批通过类 → auto_approve
    "approval": "auto_approve",
    "approved": "auto_approve",
    "approval_marker": "auto_approve",
    "ok": "auto_approve",
    # 拒绝/驳回类 → reject
    "rejection": "reject",
    "reject": "reject",
    "deny": "reject",
    # 新奇/未知类 → flag
    "novelty": "flag",
    "query": "flag",
    # 闲聊类 → chat
    "chitchat": "chat",
    "hello": "chat",
    "greeting": "chat",
}
# 概念预训练连接初始权重（需足以触发输出放电——输出阈值 1.0，
# 概念中继单次放电需 ≥ 阈值才能驱动输出，0.7 不足以触发。
# 设 1.0 刚好触发，但低于典型学习权重（8 次反馈≈1.1+），
# 让特异性学习能覆盖预训练语义先验）。
_CONCEPT_PRETRAIN_CONN_WEIGHT = 1.0

# 学习连接评分加成：学习过的特异性知识（连接权重>预训练基线）
# 给额外 drive 加成，确保学习能覆盖预训练语义先验（如 banana
# 学习 reject 后应胜 unlearned approval）。预训练连接（≤基线）
# 给完整 drive（×1.0），学习连接给完整 drive × 加成。
_CONCEPT_LEARNED_DRIVE_BONUS = 1.6

# ── need_info 污染治理系数 ────────────────────────────────
# need_info 是"信息请求"而非业务结论，不应作为默认赢家碾压
# reject/escalate 等实质决策。历史反馈过度强化了 need_info 槽
# （218→100 w=1.86 等），使其 score 碾压正确决策。
# 施加结构惩罚（×0.6），让 need_info 只在信息真正不足且
# 其他输出较弱时胜出。
_NEED_INFO_PENALTY = 0.4
# need_info 惩罚的可配覆盖（BRAIN_NEED_INFO_PENALTY，默认空=用 0.4）。
# 修完抑制符号反转后 need_info 可能重新成为赢家，需要按实测重新校准。
_NEED_INFO_PENALTY_ENV: str = os.environ.get(
    "BRAIN_NEED_INFO_PENALTY", "").strip()
# 决策窗口速率编码加成系数：fires>=2 时每个额外放电 +0.5 倍竞争分
_WINDOW_FIRE_BOOST = 0.5
# 时钟读出消费者（2026-12-31）：208 = data/snn_subnets.json 里 readout 子网的
# 读出神经元（id_zones 的 readout.clock 区，EXC thr=1.0，无出边）。
# 「消费者」= 下游谁读 208 的读出脉冲。本版只做**记账型**：_decode_output 每窗
# 把「208 是否在 active / 距上次读出多少 tick / 相邻读出间隔」写进
# memory_updates["clock_readout"] 与 _stats（不改 decision / confidence）。
# 调制型（用相位去调 confidence 等）留给下一步，且要带灰度闸。
_CLOCK_READOUT_NID = 208
# 表征稳定判据的成熟边下限（ZZCC8）：低于此权重的边是未成熟探索边
# （权重刚起步、CV 高、未定型），不纳入表征稳定评估。
# 生产实测权重 U 型分布：<0.3 共 3740 条（mean=0.097）探索边、
# >=0.3 共 14954 条（mean=0.680）主干边。
_REPRESENTATION_MATURE_MIN_W = 0.3

# teacher_aligned 的 Laplace（Beta(2,2)）先验强度（2026-12-30）：
# 原始口径 1 - dis/(agree+dis) 在小样本下会「假满分」（5/5 → 1.0 → readiness 虚高）。
# 平滑口径 (agree + 2) / (agree + dis + 4)：5/5 → 0.778、1/1 → 0.6、
# 42/1103 → 0.0397（与未平滑 0.038 基本一致，大样本时平滑可忽略）。
# 无对比样本仍显式 0.0（没有证据不算对齐），不走先验。
_ALIGN_PRIOR = 2.0

# ── 语块生成层（阶段A：意图→语块→字符）────────────────────
# 语块 ID 前缀：注册为 SNN 动态输出动作（与业务决策名不冲突）
LEXEME_ACTION_PREFIX = "lexeme:"
# 语块先验连接权重（概念中继→语块输出）：需 ≥1.0 触发输出放电（阈值 1.0）。
# 低于典型学习权重，让 SNN 真实反馈学习能覆盖先验（同概念预训练种子策略）。
_LEXEME_SEED_WEIGHT = 1.0

# ── 紧急度 → 输入神经元映射 ─────────────────────────────────
def _urgency_neuron(urgency: int) -> Optional[int]:
    """紧急度 0-100 → 输入神经元 11(高位标记)"""
    if urgency >= 70:
        return 11
    return None


# ── payload 特征 → 输入神经元映射(v2) ─────────────────────
_AMOUNT_LOW_MAX = 1000.0       # 金额 ≤ 此值 → amount_low (neuron 12)
_AMOUNT_HIGH_MIN = 100000.0    # 金额 > 此值 → amount_high (neuron 14)
_DETAIL_KEYS = (
    "description", "desc", "title", "text", "note",
    "content", "remark", "summary", "reason", "question",
)

# ── 连续调制通道(v4:去硬编码,大小/紧急度不再只分档) ──────
# 档位槽(12/13/14、11)仍保留二值激活,作为隐藏层 AND 门的条件;
# 但连续强度另进专用槽(200=magnitude, 201=urgency_cont),
# 让网络真正感知"具体多大/多急",而非只有三档标签。
_MAG_NEURON = 200            # 数值大小连续通道
# ID 区规划:固定 0-39 + 动态输入槽 40-135 + 动态输出槽 100-195
# → 200+ 为安全区,不与任何动态注册冲突
_URGENCY_CONT_NEURON = 201    # 紧急度连续通道
_MAG_SATURATION = 200000.0   # 对数归一化饱和值

# ── 连续通道独立中继子网(隔离硬编码层的污染)────────────────
# 连续通道若直连既有隐藏层(阈值 1.5 的 AND 门),会额外抬高膜电位
# 破坏档位选择--这是历史"架构天花板"的根源。
# 改为:200/201 → 中继层 210-215(阈值 1.2,亚阈值调制)
#       → 汇入既有层(权重 0.25,低于 AND 门阈值,只能微幅调制)
#       中继不连输出层:_decode_output 会把中继分数计入所有输出,
#       破坏竞争比较。中继只调制隐藏层膜电位。
_RELAY_START = 210
_RELAY_COUNT = 6
_RELAY_THRESHOLD = 0.95
_RELAY_IN_WEIGHT = 0.4      # 200/201 → 中继(乘上 gain 后膜电位约 0.6-1.0,
# 低于中继阈值 0.95,单通道不触发;膜电位随注入强度线性变化,可分辨)
_RELAY_OUT_WEIGHT = 0.3    # 中继 → 既有隐藏层(亚阈值调制,不触发 AND 门)
# 选择性投射:中继只连 escalate 相关隐藏层(17/18/20/21/26),
# 而非无差别撒网 16-21。无差别撒网下任何放电都破坏 12/12
# (实测阈值 0.95→8/12),选择性保持 12/12。
# 生物上感觉中继(丘脑)选择性投射到语义相关皮层层,非无差别撒网。
_RELAY_HIDDEN_TARGETS = (17, 18, 20, 21, 26)  # escalate 相关隐藏层


# ── 概念认知通道（通用认知学习）────────────────────────────
# 概念向量（开放集）的每个概念动态注册为概念输入神经元，
# 经独立概念中继子网接入既有隐藏层。概念槽与连续通道（200/201）、
# 动态类型槽（40+）、动态动作槽（100+）分属不同 ID 区，互不冲突。
# 概念→决策连接靠 STDP/反馈学习收敛，而非硬编码语义映射。
# ── V1 视觉层（2026-12-21 路径A，V1 样视网膜拓扑）─────────────────
# 决定性诊断（2026-12-21）：概念区余弦 0.8952（全响应），瓶颈是
# spatial_bin 概念经中继→枢纽（17/18/20/21/26）广播到全网络。
# V1 层参照生物视觉 V1（视网膜拓扑，DoG 中心-环绕感受野）：
#   784 神经元编码 28×28 空间位置的边缘响应（连续值，非网格密度）。
# 验证（tools/v1_v2_scan.py）：稀疏 V1 注入（top-2% 位置）+ V2 局部连接，
# 区分度 0.8952 → 0.5088（-0.386，改善 43%）。
# 关键：稀疏度是唯一决定变量（k=2% 0.509 / 4% 0.807 / 8% 0.892 / 基线 0.895），
# 注入强度 0.4-1.0 无影响（亚阈值已足）。
# 神经元 ID 必须超出 num_neurons（生产 4861），否则 _ensure_dynamic_neuron
# 不新建而覆盖现有连接（2000-3051 已被现有神经元占用，踩过此坑）。
_V1_BASE = 5000            # V1 层起点（28×28=784 神经元）
_V1_GRID = 28               # V1 空间网格边长（784 位置）
_V1_DOG_SIGMA = 1.5         # DoG 边缘检测 sigma
_V1_SPARSE_K = 2             # 稀疏注入 top-k%（生物 V1 稀疏激活 ~2-5%）
_V1_STRENGTH = 0.6          # V1 注入强度（亚阈值，但 > 阈值/decay）
                            # V1 阈值 0.5、decay 0.95：注入 0.5 经衰减
                            # → 0.475 < 0.5 不放电（ZZCC8 实测 V1=2/784
                            # 活跃的机制性根因）。需 > 0.5/0.95≈0.526，
                            # 取 0.6（衰减后 0.57 仍超阈值）。
_V2_BASE = 6000             # V2 空间概念层起点
_V2_N = 52                  # V2 概念神经元数
_V1_V2_STRIDE = 15           # 每 15 个 V1 位置 → 1 个 V2
_V2_CENTER_W = 0.5           # V1→V2 中心连接权重（增强：V1 放电需驱动 V2）
_V2_NEIGHBOR_W = 0.3        # V1→V2 邻域连接权重（V2 阈值 0.5，需汇聚）
# 候选1（2026-12-24）：V2 阈值参数化。V2 是空间汇聚层，阈值 0.5 过严：
# V1→V2 邻域边权重仅 0.3（2788 条），单条驱动不到阈值，V1 稀疏注入后
# V2 汇聚不足 → V2 恒亚阈值（fire_count 非零仅 3/52，KNN 0.083 vs
# 16×16 直方图 0.733）。默认维持 0.5（零回归），探针扫描调优。
_V2_THRESHOLD: float = float(os.environ.get("BRAIN_V2_THRESHOLD", "0.5"))
_V1_THRESHOLD = 0.5         # V1/V2 神经元阈值
# ── V2 二维拓扑（ZZCC8 2026-12-23，方向A：V1→V2 二维→一维坍缩修复）──────
# 现状：`v2_main = (pos // 15) % 52` 几乎只编码 V1 行坐标（row 0-9 → v2 0-16
# 单调），列坐标被压缩到 2-3 个 V2 神经元，造成二维空间→一维行坍缩。
# 实测（真实 DVS-Gesture user01_natural 0-10，11 样本，55 对非对角）：
#   V1 (784) Jaccard 0.1400（强判别）→ V2 (52) 0.5379（退化 4 倍）。
# 修复：行列独立量化到 _V2_ROWS×_V2_COLS 网格 + 邻域±1，恢复二维拓扑。
# 探针实测（容器 /app/tools/dvs_v2_fix_experiment.py）：
#   二维拓扑（52）0.6928（未配 bin 铺满，单用反而更差）；
#   二维拓扑 + bin 铺满（52）0.3901（改善 1.4 倍，与 0.5379 基线对照）。
# 默认关闭（BRAIN_V2_2D_TOPO=1 启用），零回归。
_V2_2D_TOPO: bool = os.environ.get("BRAIN_V2_2D_TOPO", "0") == "1"
_V2_ROWS = 7                # V2 网格行数（7×8=56 > 52，末 4 个 v2 索引跳过）
_V2_COLS = 8                # V2 网格列数
# ── V1 感知桥（BRAIN_V1_REVIVE=1 启用，默认关，零回归）─────────────
# 决定性诊断（2026-12-25，revive-v1）：生产推理里 V1 实测 2/999 放电。
# 根因不是阈值（V1 thr=0.5 比 body/output 主流 1.0 更低）也不是传导
# （正确 API 注入后 V1→v2_concept 通），而是**输入通路缺失**：
#   - V1 唯一注入通道是 payload["_visual_scan_temporal"]（图像/DVS 扫视时序）；
#   - 纯文本信号无该字段 → V1 零注入 → 零放电；
#   - _continuous_weights 显式跳过 int 键，_concept_vector 里 V1 nid 被丢。
# 而 Layer1 感知层已算出 28 维 TextPerceptionChannel 特征（lexical 8 /
# sentiment 6 / formality 4 / numeric 6 / structure 4），却只进 perception
# 与感受层，从未进 V1——正是 roadmap 里 Layer1→Layer2 断掉的那一环。
# 本桥把 28 维特征按对角线稀疏铺到 28×28 V1 网格（对角跨度保证 V1→V2
# 拓扑覆盖多行多列），逐激活维出帧，走 temporal_weights 正规通道注入。
# 稀疏度关键：全 784 铺满会饱和 v2_concept（实测 52/52），只取 top-k 维。
_V1_REVIVE: bool = os.environ.get("BRAIN_V1_REVIVE", "0") == "1"
# 噪声底：感知通道特征值多在 0-0.5（如 lexical[0]=0.5、sentiment[0]=0.4），
# 绝对阈值 0.5 会几乎全滤掉。用 0.05 只滤零/近零维，靠 top-k 控制稀疏。
_V1_REVIVE_MIN = float(os.environ.get("BRAIN_V1_REVIVE_MIN", "0.05"))
_V1_REVIVE_GAIN = float(os.environ.get("BRAIN_V1_REVIVE_GAIN", "0.4"))
_V1_REVIVE_TOP = int(os.environ.get("BRAIN_V1_REVIVE_TOP", "6"))
_V1_REVIVE_MAX_FRAMES = int(os.environ.get("BRAIN_V1_REVIVE_MAX_FRAMES", "6"))
_V1_PERCEPTION_DIMS = 28    # lexical8+sentiment6+formality4+numeric6+structure4


def _v1_perception_frames_from_features(features: Any) -> List[Dict[int, float]]:
    """28 维感知特征 → V1 帧序列（供 temporal_weights 注入）。

    映射：第 i 维 → V1 nid `_V1_BASE + i*(_V1_GRID+1)`（28×28 对角线，
    对角跨度让 V1→V2 拓扑覆盖多行多列，不同维落在不同 V2 空间块）。
    只保留值 >= _V1_REVIVE_MIN 的前 _V1_REVIVE_TOP 维（稀疏是判别力关键，
    全 784 铺满会饱和 v2_concept 52/52）。
    强度 `_V1_STRENGTH + _V1_REVIVE_GAIN*v`：下限 0.6 > 阈值/decay≈0.526
    保证放电，随特征值线性加权保留梯度（0.6-1.0）。

    Returns: [{v1_nid: strength}, ...]，无激活维返回 []。
    """
    if not isinstance(features, dict):
        return []
    try:
        from services.brain.perception import CHANNELS as _CH
    except Exception:
        return []
    dims: List[float] = []
    for _name, _d in _CH.items():
        vals = features.get(_name) or []
        if not isinstance(vals, (list, tuple)):
            vals = []
        for i in range(getattr(_d, "dim", 0)):
            try:
                dims.append(float(vals[i]) if i < len(vals) else 0.0)
            except (TypeError, ValueError):
                dims.append(0.0)
    dims = dims[:_V1_PERCEPTION_DIMS]
    active = [(i, v) for i, v in enumerate(dims) if v >= _V1_REVIVE_MIN]
    if not active:
        return []
    active.sort(key=lambda t: -t[1])
    active = active[:_V1_REVIVE_TOP][:_V1_REVIVE_MAX_FRAMES]
    frames: List[Dict[int, float]] = []
    for i, v in active:
        nid = _V1_BASE + i * (_V1_GRID + 1)
        frames.append({nid: _V1_STRENGTH + _V1_REVIVE_GAIN * v})
    return frames
# ── V2→隐藏层连接（ZZCC8 方向2：空间概念参与决策归纳）──────
# V2 是纯接收端（只被 V1 连入），未系统连到决策链路（实测 2/52 有出边、
# 20 条中 5 条到核心区）。本开关让 V2 激活调制隐藏层 16-27（输出层的
# 直接驱动源），使 V2 空间表征参与 SNN 归纳计算。默认关闭（
# BRAIN_V2_TO_HIDDEN=1 启用），零回归。
_V2_TO_HIDDEN: bool = os.environ.get("BRAIN_V2_TO_HIDDEN", "0") == "1"
_V2_HIDDEN_W = 0.9          # V2→隐藏层连接权重（隐藏层阈值 0.8-1.8）
_V2_HIDDEN_BASE = 16        # 隐藏层驱动源起点（输出层 32-37 的直接驱动）
_V2_HIDDEN_N = 12           # 隐藏层数（16-27）
# ── V2→输出层空间分块直连（ZZCC8 候选1：修复输出层空间坍缩）──────
# 诊断（2026-12-23 生产探针）：V2 放电有空间特异性（3 样本 V2 集合明显不同），
# 但 V2→隐藏层 `v2 % 12` 折叠把 52 个 V2 压到 12 个隐藏层 → 隐藏层饱和
# 12/12 全放电 → 输出层 11 类手势全部同一模式 [32,34,35,36,37]（o=33 孤岛，
# 净输入 -0.3，0 条隐藏层入边，永不放电）。即 V2 空间信息在隐藏层折叠后丢失。
# 修复：V2→输出层空间分块直连——V2 按网格行块切 6 组分别连 6 个输出层神经元，
# 每个输出神经元只接收自己空间块的 V2 激活，空间差异直达决策层不被折叠。
# 顺带补 o=33 孤岛（第 3 块 V2→33 入边），使 6 个输出层均有 V2 空间驱动。
# 默认关闭（BRAIN_V2_TO_OUTPUT=1 启用），零回归。
_V2_TO_OUTPUT: bool = os.environ.get("BRAIN_V2_TO_OUTPUT", "0") == "1"
_V2_OUTPUT_W = 0.6          # V2→输出层权重（输出层阈值 1.0，需多 V2 汇聚）
_V2_OUT_BASE = 32           # 输出层起点
_V2_OUT_N = 6              # 输出层数（32-37）

_CONCEPT_NEURON_BASE = 220    # 概念输入神经元起点
_CONCEPT_RELAY_BASE = 230     # 概念中继神经元起点
# 概念中继驱动输出的决策话语权加成。概念是语义记忆的直接激活，
# 应比感觉通路（档位槽隐藏层）更有决策话语权。避免概念槽特异性
# 学习（如 banana→reject）被隐藏层 escalate 路径压制。
_CONCEPT_DRIVE_BOOST = 2.2
# ── 解码端两个缺陷的开关（2026-12-25，默认全关，零回归）─────────
# 缺陷 A：抑制源的符号反转。snn.py:649 的动力学里，抑制性源的边按
#   `_inhibitory_inputs[tgt] += abs(weight)` 计入，effective = membrane - inh，
#   即「压制目标」；而 _decode_output 里 `score += conn.weight * drive`
#   对同一条正权边却「支持目标」——同一源在两侧语义相反。
#   生产实测（18505 网）：36 号槽竞争分 80.6% 来自抑制源的正权边。
# 打开后对抑制性源做符号感知：
#   skip = 直接跳过（抑制源语义是压制，不是支持）
#   neg  = 按 -abs(w)*drive 计入（镜像动力学 effective=membrane-inh）
_DECODE_INH_SIGN: bool = os.environ.get("BRAIN_DECODE_INH_SIGN", "0") == "1"
_DECODE_INH_SIGN_MODE: str = os.environ.get(
    "BRAIN_DECODE_INH_SIGN_MODE", "neg").strip().lower()


def _compete_window() -> bool:
    """竞争分口径开关（2027-01-01，默认关）：只算**本窗**驱动源。

    原口径（legacy）：`hidden_source_ids` = 所有 `last_fire_time >= 0` 的
    非输入/非输出神经元——即「曾经放过电的都算」，跨帧历史累积不清。
    生产实测 chat 竞争分 4×10³ 量级（几百个历史源 × w×2.0），位读出槽
    2.5 分占 0.06%，「这一位=1」在竞争分里没有量级（§8.11 结论）。
    窗口口径：只保留**本窗**（`snn.time - last_fire_time <= 10`，与
    `active` 同一定义）放过电的源，分数量级掉到「几十」，位读出槽的
    2.5 才可能与业务输出同台比较。

    每次重读环境变量（便于测试 monkeypatch / 热切换）。
    """
    return os.environ.get("BRAIN_COMPETE_WINDOW", "0").strip() == "1"


_COMPETE_WINDOW_STEPS = 10   # 与 active 的 10 步窗口同口径

# ── 读出模式（F1/F6）：把六槽 10 步的膜电位轨迹读成决策分 ──────────
# 生产原读出用 `membrane[-1]`（末帧）+ argmax。输出层放电后膜电位清零，
# 末帧读到的恰是「刚放电完的 0」——决策最确定的时刻信号被抹掉。
# 离线实测（_ANALYSIS_l1_l2_loss.md）：六槽 6×10 轨迹携带 1.758 bits，
# 比 L1 内部放电集（1.394）还多；信息一直在，是读出方式扔掉的。
#   BRAIN_READOUT=legacy  生产原行为（默认，零回归）
#   BRAIN_READOUT=f1      连续峰值（固定公式，无参数无训练）
#   BRAIN_READOUT=f6      可学习线性读出（无权重时自动回退 f1）
# 注意：这是模块级常量，A/B 对比必须**分进程**（同进程改 os.environ 无效）。
_READOUT_MODE: str = os.environ.get("BRAIN_READOUT", "legacy").strip().lower()


def _in_subnet_zone(nid: int) -> bool:
    """nid 是否落在声明式子网专属区（id_zones.SUBNET_ZONES：clock/latch/latch.readout）。

    这些神经元的拓扑由 snn_subnets.json 手写，通用接线（中继→隐藏层等）不该碰。
    导入失败返回 False（宁可不保护也不让主流程崩）。
    """
    try:
        from services.brain.id_zones import subnet_zone_ids
        return int(nid) in subnet_zone_ids()
    except Exception:
        return False


def _readout_mode() -> str:
    """当前读出模式。每次重读环境变量——便于测试内 monkeypatch 与热切换。"""
    return os.environ.get("BRAIN_READOUT", "legacy").strip().lower()


# 六槽 → 轨迹列下标。与 trajectory_readout.DECISION_SLOT_ORDER 必须同序，
# 否则 f1/f6 会把 A 槽的峰值算到 B 槽头上（静默错位，无异常可查）。
_SLOT_INDEX: Dict[int, int] = {32: 0, 33: 1, 34: 2, 35: 3, 36: 4, 37: 5}

# 缺陷 B（2026-12-29 A 修复后已根治）：概念中继加成判据曾是
#   `src_nid >= _CONCEPT_RELAY_BASE(230)`，在 id 域 0..18504 上命中 98.8%
#   的神经元——因为中继不再住 230..550（那段被概念槽/字源槽占了），
#   而是**尾部动态分配**（见 ConceptRegistry.register_relay /
#   SNNRegion._concept_relay_nid）。现在判据是集合成员：
#   `src_nid in self._concept_relay_ids`。
#   _CONCEPT_BOOST_BOUND 已废弃（保留常量仅兼容旧测试 monkeypatch）；
#   BRAIN_CONCEPT_BOOST_MAX_ID 显式给值 → 仅离线扫参：把 [230, 该值] 内
#   的 id 也按中继计分（等价旧行为）。
_CONCEPT_BOOST_BOUND: bool = os.environ.get("BRAIN_CONCEPT_BOOST_BOUND", "0") == "1"
_CONCEPT_BOOST_MAX_ID_ENV: str = os.environ.get(
    "BRAIN_CONCEPT_BOOST_MAX_ID", "").strip()
_CONCEPT_RELAY_THRESHOLD = 0.95   # 概念中继阈值（大强度放电）
_CONCEPT_RELAY_IN_WEIGHT = 0.4    # 概念 → 中继
_CONCEPT_RELAY_OUT_WEIGHT = 0.25  # 中继 → 既有隐藏层（亚阈值调制，不触发 AND 门）

# ── 位值编码（2027-01-01，第三步闭环）────────────────────────
# 算术求值结果 → 第 3 位 → latch 置位 S0（45272）。数值由 arithmetic.solve
# 精确计算（脉冲网不做数值运算）；置位脉冲走 step_with_learning 的 triggers
# 通道（在 _prepare_rest 之后注入），否则 relax 沉降会把注入漏掉。
_BIT_SET_NEURON = 45272      # latch 置位 S0（bit3=1 → 置位 H0）
_BIT_SET_STRENGTH = 10.0     # 穿过 relax quench 0.2 后 2.0（过 threshold 1.0 + adapt）
_BIT_INDEX = 3               # 读出第 3 位（8 的位）

# ── 逻辑位读出（2027-01-01，第四步：接主网读出）────────────────
# O 是「这一位 = 1」的单脉冲读出。它在网络里的消费者：
#   45275 → 45462（logic_bit 概念槽，1.2）→ 45463（中继，0.4）
#   中继 → 隐藏层 17/18/20/21/26（0.25，亚阈值调制）
#   声明边 45275 → 37（chat 输出，0.25）——进决策竞争分，实测不扰动
# 账本按**窗口**记（不看 last_fire_time，见 _record_logic_bit_readout）。
_LOGIC_BIT_OUT_NID = 45275    # O：位读出（位=1 时放电）
_LOGIC_BIT_SLOT_NID = 45462   # logic_bit 概念槽
_LOGIC_BIT_RELAY_NID = 45463  # logic_bit 中继
# 2027-01-01 追加：位专属「读出槽」（output_registry 动作名 logic_bit）——
# 声明在 snn_subnets.json 的 neurons（type=output, threshold=1.0）里，
# O→槽 1.2；槽有**独立竞争分**（drive = 1.2×2 = 2.4），能进 snn_competition
# 列表但不当选（见 _READOUT_ONLY_DECISIONS）。id 取当时网络尾（num_neurons）。
_LOGIC_BIT_SLOT_OUT_NID = 45570

# ── 位读出表（2027-01-01，第七步：每 bit 一条读出）──────────────────
# 单 O(45275) 同时收 H0/H1 的 1.2，只能给出 OR：「有没有位」读得到，
# 「是哪一位」读不到（§8.14 真值表 (1,0)/(0,1)/(1,1) 三组 O 都只放一次）。
# 每 bit 一条读出后，**哪个 O 放电就是哪一位为 1**：
#
#   bit3: S0 45272 → H0 45270 → O0 45275 → 槽 45462 → 中继 45463
#                                      → 读出槽 45570（output 动作 logic_bit）
#   bit2: S1 45273 → H1 45271 → O1 45809 → 槽 45810 → 中继 45811
#                                      → 读出槽 45812（output 动作 logic_bit2）
#
# bit2 那条的 id 取当时主网尾（num_neurons=45809）顺序分配，声明在
# data/snn_subnets.json（neurons/edges/subnets），见 id_zones latch.readout。
# 2027-01-01 Phase 2：读出扩到 4 位（0-15）。bit1/bit0 两条链镜像 bit2 的结构，
# id 取当时主网尾 num_neurons=46183 顺序分配（声明在 data/snn_subnets.json，
# 见 id_zones 的 bind.readout 区）：
#   bit1: S 46183 → H 46184 → O 46185 → 槽 46186 → 中继 46187
#                              → 读出槽 46188（output 动作 logic_bit1）
#   bit0: S 46189 → H 46190 → O 46191 → 槽 46192 → 中继 46193
#                              → 读出槽 46194（output 动作 logic_bit0）
_BIT_READOUTS: Dict[int, Dict[str, object]] = {
    3: {"set_nid": _BIT_SET_NEURON, "hold_nid": 45270,
        "out_nid": _LOGIC_BIT_OUT_NID, "concept": "logic_bit",
        "slot_nid": _LOGIC_BIT_SLOT_NID, "relay_nid": _LOGIC_BIT_RELAY_NID,
        "slot_out_nid": _LOGIC_BIT_SLOT_OUT_NID},
    2: {"set_nid": 45273, "hold_nid": 45271, "out_nid": 45809,
        "concept": "logic_bit2", "slot_nid": 45810, "relay_nid": 45811,
        "slot_out_nid": 45812},
    1: {"set_nid": 46183, "hold_nid": 46184, "out_nid": 46185,
        "concept": "logic_bit1", "slot_nid": 46186, "relay_nid": 46187,
        "slot_out_nid": 46188},
    0: {"set_nid": 46189, "hold_nid": 46190, "out_nid": 46191,
        "concept": "logic_bit0", "slot_nid": 46192, "relay_nid": 46193,
        "slot_out_nid": 46194},
}
# 读出槽动作名：参与竞争分、不进 argmax（位读出是观测信号，不是业务决策；
# 否则稀疏帧里「只有位槽放电」时 decision 会变成 logic_bit/logic_bit2，污染 /ask）。
_READOUT_ONLY_DECISIONS = frozenset(
    str(_c["concept"]) for _c in _BIT_READOUTS.values())

# ── 整合结构（2027-01-01 Phase 1+2：bind.result 真 AND 门 + 数字字槽）────────
# 2027-01-02 泛化：模板表 `_BIND_TEMPLATES`（bind:<X>）；Phase 3：两位数字字槽
# 十…十五（10-15）。原 bind:result 链（下）是模板表里的 "result" 一项：
# 逻辑脑区（位读出）与语言脑区（语块）在网内汇合：
#
#   L（bind_l 46210）: 逻辑侧「有结论」= bit_valid 46209(1.2) ∨ 4 位槽_out(0.5)
#                      ∨ 16 数字槽(0.5) ∨ 数学概念中继 45154/45461/45510(0.5)
#                      —— 中继/槽单路亚阈（<1.0），必须有真读出才放电
#   R（lexeme:结果是 46211）: 语言侧「要说结果」= 算术中继 45153/45154/45461/45510
#                      （1.2，任一算术帧即亮）
#   G（bind_g 46212）: 真 AND 门 —— L(0.6) + R(0.6)，threshold 1.0、decay 1.0：
#                      只亮一路 0.6 不过阈，两路同时到 1.2 才放电
#   bind:result 46213: G 的读出槽（output 动作 bind:result）
#
# 数字字槽（网内译码，不查表）：lexeme:零…九（46195-46204，output）。
#   每一位 hold（bit=1 的那一位才放）→ 数字槽 2.5（step=2）→ 数字槽
#   threshold = 2.5 × (popcount - 0.6)（零：0.5，靠 bit_valid 1.0 驱动）：
#     只亮齐「该位=1」的全部位才过阈，缺任一位不过阈（2 位→5.0≥3.5，
#     缺一位→2.5<3.5；7 三位→7.5≥6.0，缺一位→5.0<6.0）；
#   「该位=0」的位 → 该位的抑制神经元 inh_b（46205-46208，type=inh）→
#     数字槽 10.0（step=1），与兴奋同拍到达（hold→inh step1，inh→槽 step1；
#     hold→槽 step2），eff = mem - inh < 0 → 不放电。
#   零（46195）没有「该位=1」的位 → 靠 bit_valid（0≤值≤15 才触发）1.0 驱动：
#   值 0 时「无位亮」也能说出「零」；值 >15 / 负数 bit_valid 不触发 → 全链静默。
_BIND_VALID_NID = 46209
_BIND_L_NID = 46210
_BIND_R_SLOT_NID = 46211          # output 槽，动作名 lexeme:结果是
_BIND_GATE_NID = 46212
_BIND_RESULT_SLOT_NID = 46213     # output 槽，动作名 bind:result
_BIND_INH_NIDS: Dict[int, int] = {0: 46205, 1: 46206, 2: 46207, 3: 46208}
_BIND_HOLD_NIDS: Dict[int, int] = {0: 46190, 1: 46184, 2: 45271, 3: 45270}
_DIGIT_CHARS = "零一二三四五六七八九"
_DIGIT_SLOTS: Dict[int, str] = {46195 + i: c for i, c in enumerate(_DIGIT_CHARS)}
_DIGIT_TEXT_PREFIX = "结果是"

# ── Phase 3（2027-01-02）：两位数字字槽 十…十五（覆盖 10-15）──────────────
# 4 位二进制读出的 10-15 无法按「十位/个位」拆回位模式（11=1011 的低三位是 3
# 而不是 1，没有 4 位 BCD），所以网内用 6 个两位整词槽（十/十一/…/十五）各配
# 自己的位模式，机制与 0-9 完全同一条公式：
#   threshold = 2.5 × (popcount(v) − 0.6)
#   （十 3.5 / 十一 6.0 / 十二 3.5 / 十三 6.0 / 十四 6.0 / 十五 8.5）
#   该位=1 → hold_b 2.5/step2（位齐才过阈）；该位=0 → inh_b 10.0/step1 压灭。
# id 取建网时主网尾 num_neurons=47130 顺序分配（声明在 data/snn_subnets.json，
# 见 id_zones 的 bind.templates 区）。
_BIND_TEEN_TEXTS = ("十", "十一", "十二", "十三", "十四", "十五")
_BIND_TEEN_BASE_NID = 47130
_BIND_TEEN_SLOTS: Dict[int, str] = {
    _BIND_TEEN_BASE_NID + i: t for i, t in enumerate(_BIND_TEEN_TEXTS)}
# 数字/两位数字字槽统一表：nid → (文本, 数值)，值 0-15。
_BIND_WORD_SLOTS: Dict[int, "Tuple[str, int]"] = {
    **{nid: (c, i) for i, (nid, c) in enumerate(sorted(_DIGIT_SLOTS.items()))},
    **{nid: (t, 10 + i)
       for i, (nid, t) in enumerate(sorted(_BIND_TEEN_SLOTS.items()))},
}

# ── 泛化 bind:<X> 模板（2027-01-02）：模板表 ─────────────────────────
# 每个模板 = 一条「L ∧ R → G → 输出槽」的整合链：
#   L（逻辑侧「有结论」）= 共享 bind_l 46210（bit_valid / 位槽 / 数字槽 / 数学中继）
#   R（语言侧「要说结果」）= 模板自己的词槽 lexeme:<引导语>
#   G（真 AND 门）= L 0.6 + R 0.6 → 输出槽 bind:<X>；result 的 G decay 1.0，
#   sum 的 G decay 0.85（L 先亮、R 晚一步时 0.6 + 0.6×0.85 = 1.11 仍可过阈，
#   又不让 L 二次放电的残膜累积成假 G）
# 表序 = 优先级（靠前先选）：语言线索更具体的模板在前。
#   result: R = lexeme:结果是（46211）← 算术中继 45153/45154/45461/45510
#           （任一算术帧即亮）；G 46212 → bind:result 46213
#   sum   : R = lexeme:一共（47136）← 文字线索输入槽 47139（一共/总共/合计/
#           加总/求和 → 1.2）；G 47137 → bind:sum 47138
# 两个模板共享 L 与数字字槽：谁亮取决于 R（「要说哪句引导语」）。
_BIND_SUM_R_NID = 47136           # output 槽，动作名 lexeme:一共
_BIND_SUM_GATE_NID = 47137        # bind:sum 的 G（exc，thr 1.0，decay 0.85）
_BIND_SUM_SLOT_NID = 47138        # output 槽，动作名 bind:sum
_BIND_SUM_CUE_NID = 47139         # 线索输入槽（input，thr 0.5）
_BIND_SUM_CUES = ("一共", "总共", "合计", "加总", "求和")
_BIND_TEMPLATES: Dict[str, Dict[str, Any]] = {
    "sum": {
        "decision": "bind:sum",
        "r_nid": _BIND_SUM_R_NID,
        "r_lexeme": "lexeme:一共",
        "prefix": "一共",
        "gate_nid": _BIND_SUM_GATE_NID,
        "out_nid": _BIND_SUM_SLOT_NID,
        "l_nid": _BIND_L_NID,
    },
    "result": {
        "decision": "bind:result",
        "r_nid": _BIND_R_SLOT_NID,
        "r_lexeme": "lexeme:结果是",
        "prefix": _DIGIT_TEXT_PREFIX,
        "gate_nid": _BIND_GATE_NID,
        "out_nid": _BIND_RESULT_SLOT_NID,
        "l_nid": _BIND_L_NID,
    },
}
_BIND_DECISION_PREFIX = "bind:"
_BIND_DECISION_NAME = "bind:result"
_BIND_DECISIONS = frozenset(
    str(_t["decision"]) for _t in _BIND_TEMPLATES.values())
# 内部语块槽：只作整合结构的中间词（模板引导语 + 数字/两位数字字），
# **不单独当回复**——不进语块竞争（_fired_lexeme_scores 跳过）、不当选 argmax。
_INTERNAL_LEXEMES = frozenset(
    {str(_t["r_lexeme"]) for _t in _BIND_TEMPLATES.values()}
    | {f"lexeme:{_txt}" for _txt, _v in _BIND_WORD_SLOTS.values()})
# 结构化动作名（位读出槽 + bind 模板输出 + 内部语块槽）：参与竞争分但不进 argmax。
_STRUCTURAL_DECISIONS = (
    _READOUT_ONLY_DECISIONS | _BIND_DECISIONS | _INTERNAL_LEXEMES)
# 声明式静态输出槽（动作名 → nid）：由 data/snn_subnets.json 声明创建，
# 不走动态槽分配（_ensure_dynamic_output_slot），但必须登记进 output_registry
# 才能被 _decision_for_output / status 识别。
_STATIC_OUTPUT_SLOTS: Dict[str, int] = {
    **{f"lexeme:{_txt}": nid for nid, (_txt, _v) in _BIND_WORD_SLOTS.items()},
    **{str(_t["r_lexeme"]): int(_t["r_nid"])
       for _t in _BIND_TEMPLATES.values()},
    **{str(_t["decision"]): int(_t["out_nid"])
       for _t in _BIND_TEMPLATES.values()},
}


def _bind_sum_cue(text: str) -> bool:
    """整合模板 bind:sum 的文字线索（2027-01-02）：一共/总共/合计/加总/求和。"""
    _t = str(text or "")
    return any(c in _t for c in _BIND_SUM_CUES)


def _bind_result_enabled() -> bool:
    """整合输出开关（BRAIN_BIND_RESULT，默认 on；2027-01-02 灰度转正）。

    on（默认）：G 亮 ∧ 数字槽亮 → decision = bind:result，表达层产出整句
        「结果是 八」（由网内「结果是」槽 + 数字槽拼出，不再走外部
        f"结果是 {arith}" 格式化）；账本照记。
    off（显式 BRAIN_BIND_RESULT=0/false/...）：整块静态拓扑照常运行
        （G/数字槽会放电、账本照记），但 decision 不改、不产出整合整句
        → 回到 §8.19 行为（chat + 外部格式化）。
    每次重读环境变量（便于测试 monkeypatch / 热切换）。
    """
    return os.environ.get("BRAIN_BIND_RESULT", "1").strip().lower() in (
        "1", "true", "yes", "on")

# ── 位值进决策（语义开关，2027-01-01，默认 off，零回归）──────────────
# 此前位读出只记账（slot_score 2.4~6.0，业务输出 chat 2162~4×10³），
# 「位值左右 argmax」是语义变更，分两档灰度：
#   off   现状：读出槽参与竞争但不当选（_READOUT_ONLY_DECISIONS 过滤），
#         位值只进 memory_updates["logic_bit_readout"]。
#   win   放开读出槽当选：_eligible 不再过滤读出槽 → decision 可为
#         logic_bit / logic_bit2（计入 total_score / confidence）。
#   write 位值直写决策槽：本窗位读出 value != 0 时不走竞争，
#         直接把 value 写成决策 decision = "bit:{value}"（bit:4 / bit:8 / bit:12），
#         原竞争胜者记在 memory_updates["decision_slot"]["overrode"]。
# 每次重读环境变量（便于测试 monkeypatch / 热切换）；win 与 write 互斥，
# 取值非法一律按 off。
_BIT_DECISION_PREFIX = "bit:"
_BIT_DECISION_MODES = ("off", "win", "write")


def _bit_decision_mode() -> str:
    """位值进决策的语义开关（见上）。"""
    v = os.environ.get("BRAIN_BIT_DECISION", "off").strip().lower()
    return v if v in _BIT_DECISION_MODES else "off"


def _bit_decision_margin() -> float:
    """win 档读出槽分数抬升系数（默认 1.05）。

    win 档「本窗放电的读出槽（位=1）拥有最高决策权」：其竞争分抬到
    业务最高分 × margin。默认 1.05 → 只比业务最高分高 5%，仍是「位=1
    才当选」；设 >1 的任何值都成立，设 1.0 → 打平（同分按 nid 序），
    设 <1 则不保证当选。非法值回退 1.05。每次重读 env。
    """
    try:
        v = float(os.environ.get("BRAIN_BIT_DECISION_MARGIN", "1.05"))
    except ValueError:
        return 1.05
    return v if v > 0 else 1.05


def _is_bit_decision(decision) -> bool:
    """位值决策名：读出槽当选（logic_bit / logic_bit2，win）、位值直写
    （bit:N，write）或整合输出（bind:result）。表达层（语块/位编码说字）原本
    无条件把 decision 归一为 "chat"，位值/整合决策生效时不再覆盖——否则写进
    决策槽的位值到 reason() 出口就被改回 chat，业务侧看不到。
    """
    if decision in _READOUT_ONLY_DECISIONS or decision in _BIND_DECISIONS:
        return True
    return str(decision or "").startswith(_BIT_DECISION_PREFIX)


def _pred_min_weight() -> float:
    """P3 预测分布「计权下限」：低于此权重的边不计为预测。

    抑制路径 `_suppress_off_target_drive` 会把非目标输出压到 0.05 下限
    （保留可塑性），这些是抑制残留而非预测；计入会把概率质量摊到几十个
    动态槽上（2026-12-29 实测 match_prob 被稀释到 ~0.45）。默认 0.1，
    env BRAIN_PRED_MIN_WEIGHT 可覆盖（设 0 回退旧口径，仅诊断用）。
    """
    try:
        return float(os.environ.get("BRAIN_PRED_MIN_WEIGHT", "0.1"))
    except ValueError:
        return 0.1

# ── 感受认知接入（方向B：底层认知）──────────────────────
# sentience 6 维连续感受（threat/safety/interest/confusion/urgency/familiarity）
# 作为主 SNN 的底层认知输入，替代/补充人工编码的 type/urgency/金额分档。
# 每个感受维度一个输入神经元（202-207），经独立中继（216-221）连输出层。
# 中继不连隐藏层（不破坏 AND 门），感受→决策靠 STDP/反馈学习收敛，
# 而非人工"金额≤1000→批准"语义。
_SENTIENCE_BASE = 202            # 感受输入神经元起点（202=threat ... 207=familiarity）
_SENTIENCE_RELAY_BASE = 216      # 感受中继神经元起点（216-221）
_SENTIENCE_DIM_ORDER = ("threat", "safety", "interest", "confusion", "urgency", "familiarity")
_SENTIENCE_RELAY_THRESHOLD = 0.95   # 感受中继阈值（大强度放电）
_SENTIENCE_RELAY_IN_WEIGHT = 0.4    # 感受输入 → 中继
_SENTIENCE_RELAY_OUT_WEIGHT = 0.3   # 中继 → 输出层（弱驱动，不破坏 AND 门）
_SENTIENCE_RELAY_OUT_TARGETS = (32, 33, 34, 35, 36, 37)  # 输出层全部决策
_CONCEPT_LEARN_ETA = 0.12    # 概念槽学习率（独立于微学习 eta，训练足够快）

# ── 表达模式槽（决策维度，独立 ID 区）────────────────────────
# 2026-12-14：expr_* 原走通用 output_registry，但 _MAX_OUTPUT_SLOTS=196
# 已被 96 个 lexeme 槽占满（100-195），register 静默回退到 hash%6+32
# 固定槽 → 功能从未真正生效。
# 改用专属常量 ID 区（2940-2943，紧邻 max_id，避免 add_neuron 填充间隙），且**不注册进 output_registry**：
# 注册会让 expr 槽混入 all_actions() 的决策遍历（line 1893/1945/2037/2136），
# 被 _decision_for_output 当普通动作参与决策竞争。
# 专属区避开：核心区 0-39、动态区 40-199、感受/连续区 200-219、概念区 220-2939。
_EXPR_MODE_BASE = 2940        # 表达模式槽起点（紧邻生产 max_id=2939，无填充间隙）
_EXPR_MODE_THRESHOLD = 0.45      # expr 槽放电阈值（软决策：弱驱动可触发，多源竞争）
_EXPR_MODE_ORDER = ("text", "voice", "both", "silent")   # 顺序 = ID 偏移
_EXPR_MODE_NAMES = tuple("expr_" + m for m in _EXPR_MODE_ORDER)
_EXPR_MODE_NIDS = tuple(_EXPR_MODE_BASE + i for i in range(4))

# ── 表达侧独立声调槽（2026-12-15）──
# 关键区分（用户裁定「先感知记忆再表达槽」的第二步）：
#   感知侧声调槽 1060-1063 = **输入**（phoneme_channel 从音频 F0 注入）
#   表达侧声调槽 2944-2947 = **输出**（SNN 放电决定「自己用什么调说话」）
# 此前 _acoustic_profile_from_fires 读 1060-1063，那是感知侧输入槽——
# 纯文本推理时它们永不放电 → profile 恒默认（神经音频流空转的根因）。
# 表达侧槽让 SNN 自己选择输出的声调，放电率直接映射 F0 轮廓。
_EXPR_TONE_BASE = 2944                    # 表达侧声调槽起点（紧邻 expr 2940-2943）
_EXPR_TONE_ORDER = ("yinping", "yangping", "shang", "qu")  # 阴平/阳平/上声/去声
_EXPR_TONE_NAMES = tuple("expr_" + t for t in _EXPR_TONE_ORDER)
_EXPR_TONE_NIDS = tuple(_EXPR_TONE_BASE + i for i in range(4))
# 表达侧声调槽 → F0 轮廓（Hz）：与 _acoustic_profile_from_fires 的映射一致
_EXPR_TONE_F0 = {
    "yinping": (220.0, 220.0),    # 阴平：高平
    "yangping": (180.0, 240.0),   # 阳平：中升
    "shang": (180.0, 150.0),      # 上声：降
    "qu": (240.0, 150.0),         # 去声：全降
}

# ── 表达侧音色槽（2026-12-15）──
# 感知侧音色槽 1080-1087 = **输入**（phoneme_channel 从 MFCC 注入）。
# 表达侧音色槽 2948-2955 = **输出**（SNN 放电决定自己用什么音色说话）。
# 与声调槽同架构：8 槽对应 MFCC 量化档（0-7），SNN 放电最强槽 → 音色索引。
_EXPR_TIMBRE_BASE = 2948                    # 表达侧音色槽起点（紧邻声调 2944-2947）
_EXPR_TIMBRE_SLOTS = 8                      # 8 个音色档（0-7）
_EXPR_TIMBRE_NIDS = tuple(_EXPR_TIMBRE_BASE + i for i in range(_EXPR_TIMBRE_SLOTS))

# ── 表达侧停顿槽（2026-12-16）──
# 感知侧停顿槽 1092-1093 = **输入**（phoneme_channel 从 F0 清音段注入）。
# 表达侧停顿槽 2956-2957 = **输出**（SNN 放电决定自己说话时停多久）。
# 与声调/音色同架构：SNN 放电最长停槽 → 音节间隙时长（节奏维度）。
_EXPR_PAUSE_BASE = 2956
_EXPR_PAUSE_ORDER = ("short", "long")        # 短停（词界）/长停（句界）
_EXPR_PAUSE_MS = {                           # 停顿槽 → 音节间隙毫秒
    "short": 60.0,                            # 词界小停
    "long": 400.0,                            # 句界长停
}
_EXPR_PAUSE_NIDS = tuple(_EXPR_PAUSE_BASE + i for i in range(2))
_EXPR_PAUSE_DEFAULT_MS = 50.0                 # 无放电证据时（≈ 原 gap_s 0.05）

# 表达模式槽是 SNN 的"说话方式偏好"（决策维度），不是业务动作。
_EXPR_MODE_EXPLORATION_WEIGHT = 0.30   # 弱驱动（能触发但不稳定主导）


def _is_expression_mode_slot(nid: int) -> bool:
    """是否表达模式专属槽（供发育/概念区逻辑排除）。"""
    return _EXPR_MODE_BASE <= nid < _EXPR_MODE_BASE + 4


def _expression_tone_nid(tone: str) -> Optional[int]:
    """表达侧声调名 → 槽神经元 ID（2944-2947）。"""
    for i, t in enumerate(_EXPR_TONE_ORDER):
        if tone in (t, "expr_" + t, t.upper()):
            return _EXPR_TONE_BASE + i
    return None


def _expression_timbre_nid(slot: int) -> Optional[int]:
    """表达侧音色槽号（0-7）→ 神经元 ID（2948-2955）。"""
    if 0 <= slot < _EXPR_TIMBRE_SLOTS:
        return _EXPR_TIMBRE_BASE + slot
    return None


def _expression_pause_nid(name: str) -> Optional[int]:
    """表达侧停顿名（short/long）→ 神经元 ID（2956-2957）。"""
    n = str(name or "").lower()
    if n.startswith("expr_"):
        n = n[5:]
    for i, t in enumerate(_EXPR_PAUSE_ORDER):
        if n == t:
            return _EXPR_PAUSE_BASE + i
    return None


# ── 感觉-效应共享表征：概念 → 表达槽先验映射（语用学有依据）──
# 生物脑感知-运动连续体：感知和动作共用表征空间。
# 看到危险自然倾向紧迫表达（高音/短停/语音），感知即倾向行动。
# 这是**可学习的先验**——初始用语言语用学依据，长期经训练修正。
# 键：概念名 → (tone, pause, mode, strength)
# tone: yinping(阴平)/yangping(阳平)/shang(上声)/qu(去声)
# pause: short(词界短停)/long(句界长停)
# mode: text/voice/both/silent
_CONCEPT_TO_EXPRESSION: Dict[str, Dict[str, Any]] = {
    # 威胁类：紧迫——高音（阳平/去声上升）+ 短停 + 语音
    "danger": {"tone": "yangping", "pause": "short", "mode": "voice", "w": 0.85},
    "threat": {"tone": "qu", "pause": "short", "mode": "voice", "w": 0.85},
    "urgency": {"tone": "yangping", "pause": "short", "mode": "both", "w": 0.75},
    "motion_high": {"tone": "qu", "pause": "short", "mode": "both", "w": 0.6},
    # 舒缓类：低音（阴平平）+ 长停（句界）
    "approval": {"tone": "yinping", "pause": "long", "mode": "both", "w": 0.8},
    "comfort": {"tone": "yinping", "pause": "long", "mode": "both", "w": 0.75},
    "familiarity": {"tone": "yinping", "pause": "long", "mode": "both", "w": 0.6},
    # 中性愉悦：平调
    "apple": {"tone": "yinping", "pause": "long", "mode": "both", "w": 0.5},
}

# 概念优先级（冲突时高优先胜）：威胁 > 舒缓 > 中性
_CONCEPT_EXPR_PRIORITY = ("danger", "threat", "urgency", "motion_high",
                          "approval", "comfort", "familiarity", "apple")



def _is_expression_pause_zone(nid: int) -> bool:
    """判断 nid 是否在表达侧停顿槽区（2956-2957）。"""
    return _EXPR_PAUSE_BASE <= nid < _EXPR_PAUSE_BASE + len(_EXPR_PAUSE_ORDER)
    """是否表达侧停顿槽区（2956-2957）。"""
    return _EXPR_PAUSE_BASE <= nid < _EXPR_PAUSE_BASE + 2


def _is_expression_timbre_zone(nid: int) -> bool:
    """表达侧音色槽区（2948-2955）。"""
    return _EXPR_TIMBRE_BASE <= nid < _EXPR_TIMBRE_BASE + _EXPR_TIMBRE_SLOTS


def _is_expression_tone_zone(nid: int) -> bool:
    """表达侧声调槽区（2944-2947）。"""
    return _EXPR_TONE_BASE <= nid < _EXPR_TONE_BASE + 4


def _expression_mode_nid(mode: str) -> Optional[int]:
    """表达模式名（text/voice/both/silent 或 expr_*）→ 专属槽 ID。"""
    m = str(mode or "").lower()
    if m.startswith("expr_"):
        m = m[5:]
    for i, name in enumerate(_EXPR_MODE_ORDER):
        if m == name:
            return _EXPR_MODE_BASE + i
    return None



def _normalize_magnitude(amount: float) -> float:
    """金额/数值大小 → 0.0-1.0 连续值(对数缩放)。

    对数缩放贴近人类对数量级的感知(1000→10000 与 10000→100000
    的心理差距相当),避免线性映射把小额区间压缩到 0。
    """
    if amount <= 0:
        return 0.0
    v = math.log10(amount + 1.0) / math.log10(_MAG_SATURATION + 1.0)
    return max(0.0, min(1.0, v))


def _payload_features(payload: Any) -> tuple:
    """从 payload 提取 (金额分桶神经元 ID, 是否有详情字段)。

    Returns:
        (amount_neuron_id | None, has_detail: bool)
    """
    if not isinstance(payload, dict):
        return None, False

    # 金额提取:兼容 amount / price / value / total
    amount = payload.get("amount")
    if amount is None:
        amount = payload.get("price") or payload.get("value") or payload.get("total")

    amount_neuron = None
    if isinstance(amount, (int, float)) and amount >= 0:
        if amount <= _AMOUNT_LOW_MAX:
            amount_neuron = 12       # amount_low
        elif amount <= _AMOUNT_HIGH_MIN:
            amount_neuron = 13       # amount_medium
        else:
            amount_neuron = 14       # amount_high

    has_detail = any(k in payload for k in _DETAIL_KEYS)
    return amount_neuron, has_detail


class SNNRegion:
    """SNN 脑区:脉冲神经网络推理。

    特性:
    - 步进式计算(非真实时间延迟)
    - 奖励调制 Hebbian 学习(从反馈标注中学习)
    - 状态持久化(JSON 文件)
    - 结构可塑(增删神经元/连接)
    """

    _OUTPUT_NEURONS = [32, 33, 34, 35, 36, 37]

    # 推理步数:SNN 运行的最大时间步数
    INFERENCE_STEPS = 10

    def __init__(self, save_path: Optional[str] = None):
        config_dir = _default_brain_config_dir()
        self.save_path = save_path or os.path.join(config_dir, "snn_network.json")

        self._stats_path = self.save_path.replace(".json", "_stats.json")

        # ── 探针只读模式（2026-12-21）──
        # 实验探针（诊断脚本）加载生产网络后，_auto_save 会在 reason/learn
        # 路径写回 snn_network.json，与并行探针或生产进程撞车。
        # 设 probe_readonly=True 后，任何写盘调用（_auto_save/save）被拦截。
        # BRAIN_PROBE_READONLY=1 全局开启（供探针脚本统一走环境变量）。
        # 生产不设此标志 → 正常写盘，零回归。
        self.probe_readonly = bool(int(os.environ.get("BRAIN_PROBE_READONLY", "0")))
        # auto_save 显式初始化（此前靠 getattr 兄底 True）
        self.auto_save = True

        # ── 表征一致性追踪（ZZCC7 重构 readiness self_consistent）──
        # 旧指标读业务决策日志熵——用 SNN 不拥有的业务概念评估它。
        # 改为:同类型信号多次推理的「输出层放电模式」Jaccard 相似度。
        # 相同输入 → 相似放电模式 = 表征稳定一致(归纳可复现)。
        # 不同输入 → 相似放电模式 = 表征饱和(全响应,不判别)。
        # 存最近 N 个 (信号类型, 输出签名) 供同类型比对。
        self._sig_rep_signatures: dict[str, list] = {}  # sig_type -> [set(fired)]
        self._sig_rep_max = 20  # 每类型保留最近 20 次
        # 累积一致性相似度 EMA(同类同输入 vs 同类异输入 的判别力)
        self._sig_rep_consistent_ema: float = 0.5
        self._sig_rep_consistent_n: int = 0
        self._sig_rep_inconsistent_ema: float = 0.5
        self._sig_rep_inconsistent_n: int = 0

        # 加载或创建默认网络
        self.snn = load_snn(self.save_path)
        if self.snn is None:
            logger.info("snn: creating default topology")
            self.snn = create_default_snn()
            # 仅当目标文件不存在时才落盘（全新初始化）；若文件存在但解析失败
            # （损坏/并发半写），绝不覆盖——保留原文件供人工恢复，否则一次
            # 并发读损坏就把生产 16830 网络覆盖成 6052 空网（2026-12-23 事故）。
            if not os.path.exists(self.save_path):
                self._auto_save()
            else:
                logger.warning(
                    "snn: load failed but save_path exists, NOT overwriting "
                    "(%s) — preserving corrupt archive for recovery",
                    self.save_path,
                )
        # ── 子网声明式配置（2026-12-31）：data/snn_subnets.json（或
        # BRAIN_SNN_SUBNET_CONFIG 指定的文件）显式声明子网（clock/readout…），
        # 加载存档后应用；mode=="shadow" 的子网读出边全程静音只观测。
        # 文件不存在 / 校验失败 → 不阻断启动，结果记入 status()["subnet_config"]。
        self._subnet_config_info: dict = {}
        self._firings_state: list = []   # firings 运行期计数（每进程一份）
        self._apply_subnet_config_on_load()
        # 2026-12-28（阶段 2）：启动快照——发版/重启前的状态留档，保留最近 3 份
        self.snapshot_bin(tag="start")

        # 概念区冻结对齐: 概念预训练种子(220+)不参与结构可塑性演化
        self.snn.concept_freeze_start = _CONCEPT_NEURON_BASE

        # ── 大五人格移植（生产接入，默认关闭）──
        # 用户 2026-12-19: 内禀有涌现/移植/内化三个来源。把大五翻译成
        # 调制参数移植给 SNN，长期内化，移除外挂参数后行为倾向保留 = 内化成功。
        # BRAIN_PERSONALITY=1 启用；默认中性人格 = 无偏置 = 零回归。
        try:
            from services.brain.personality_transplant import apply_profile_to_region
            self.personality_bias = apply_profile_to_region(self.snn)
            if any(abs(v) > 1e-9 for v in self.personality_bias.values()):
                logger.info("snn: personality transplanted %s", self.personality_bias)
        except Exception as e:
            # 人格移植失败不阻塞启动（降级：无偏置）
            self.personality_bias = {}
            logger.warning("snn: personality transplant failed (%s)", e)

        # ── 说话计划工作记忆回路（Plan Attractor）──
        # 用户 2026-12-01: plan buffer 不是 Python 对象，是 SNN 内在神经回路。
        # 240+ 高位，不碰核心/概念/动态区，ewc 固化防修剪打穿。
        from services.brain.plan_attractor import PlanAttractor
        self.plan_attractor = PlanAttractor(self.snn)

        # ── 语块生成层（阶段A：意图→语块→字符）──
        # 用户 2026-12-01：不用 LLM，SNN 自己学会“意图→语块→字符”。
        # BRAIN_LEXEME_GENERATION=1 启用（默认关闭，保持既有行为零回归）。
        # 语块库从字源派生（etymology）；仅意图种子语块注册为 SNN 输出动作
        #（约14个，控制网络规模），字符级语块供查表组装不注册。
        self.lexeme = None
        self._lexeme_enabled = os.environ.get("BRAIN_LEXEME_GENERATION", "") == "1"
        if self._lexeme_enabled:
            from services.brain.lexeme import LexemeKB
            try:
                self.lexeme = LexemeKB()
                self.lexeme.derive_from_etymology()
                self.lexeme.seed_intent_lexemes()
            except Exception as e:
                logger.warning(f"snn_region: lexeme init failed: {e}")

        # ── 发育驱动器(增殖→突触探索→自发分簇)──
        # 用户 2026-11-26: 增殖分化的网络骨架需形成。
        # DevelopmentDriver 包装 SNN，只在动态区(40-199)生长，核心区不动。
        from services.brain.development import DevelopmentDriver
        from services.brain.development import _EXTENSION_START, _EXTENSION_CAP
        self.dev_driver = DevelopmentDriver(self.snn)
        # 2026-12-30：孤岛池征用台账（与 snn_network.json 同目录，probation 记录落盘）
        self._orphan_ledger = None
        try:
            from services.brain.orphan_pool import RecruitLedger
            self._orphan_ledger = RecruitLedger(
                os.path.join(os.path.dirname(self.save_path), "snn_orphan_ledger.json"))
        except Exception as _e_ol:
            logger.warning("snn: orphan ledger init failed: %s", _e_ol)
        self._recruit_last_ts = 0.0
        self._hidden_reach_cache = (0.0, None)
        # 2026-12-30：工具层接入运行路径（不确定 → 查字典 → 问老师 → 蒸馏）。
        # 懒建（首次需要时由 _ensure_tool_runtime 组装）；None = 尚未初始化。
        self._tool_runtime = None
        # v2 修复：加载现有网络时，把动态区(40-199)已有神经元同步到
        # _proliferated_ids，避免重载后 dev_neurons 只计新增增殖（丢失已形成骨架）。
        # v3（双向闭环）：扩展区(240+)也应回填——否则重启后 used_count=160
        # < effective_max=200，误判还有 40 额度，每次重启都继续增殖到扩展区
        # （生产 280 = 160动态区 + 120扩展区持续膨胀的根源）。
        for _n in self.snn.neurons:
            if 40 <= _n.id <= 199 and _n.neuron_type.value != "unused":
                self.dev_driver._proliferated_ids.add(_n.id)
            elif (_EXTENSION_START <= _n.id <
                  _EXTENSION_START + _EXTENSION_CAP and
                  _n.neuron_type.value != "unused"):
                self.dev_driver._proliferated_ids.add(_n.id)
        # 神经元数目调控：同步增殖计数到实际已占用动态区/扩展区数量，
        # 修复 _stats["proliferated"]=0 导致的剩余额度误判（_effective_max_proliferate
        # 以为还有 200 额度，实际 40-199 已满）。用 _proliferated_ids 实际长度对齐，
        # 而非累加增量——重启后 _stats 归零但 _proliferated_ids 已回填，需一致。
        self.dev_driver._stats["proliferated"] = len(self.dev_driver._proliferated_ids)

        # 时钟读出消费者（记账型，2026-12-31）：208 读出账本的进程内状态
        # （last_tick=上次记账到的放电 tick，gaps/gap_hist=相邻读出间隔）。
        self._last_clock_readout: Optional[dict] = None
        self._clock_readout_state: dict = {"last_tick": -1, "gaps": [], "gap_hist": {}}

        self._stats = {
            "reason_calls": 0,
            "reason_hits": 0,
            # 2026-12-30：工具通道计数（探针调用 / 入队次数 / 最近一次入队）
            "tool_probe_calls": 0,
            "tool_explore_submitted": 0,
            "tool_explore_last": None,
            "total_fires": 0,
            "last_decision": "",
            "last_confidence": 0.0,
            "training_count": 0,
            "edges_added": 0,
            "edges_strengthened": 0,
            "edges_penalized": 0,
            # 持续学习统计
            "exploration_rate": 0.1,
            "boundary_detected_count": 0,
            "ewc_protected_edges": 0,
            "micro_learn_steps": 0,
            # 动态区(≥40)演化监控: 结构可塑性是否健康演化
            "dyn_edges": 0,
            "dyn_step_spread": 0,
            "dyn_step_distinct": 0,
            "dyn_pruned": 0,
            "dyn_grown": 0,
            "dyn_last_updated": 0,
            # 方向3：概念→决策融合权重（可学习）
            # 深拷贝：内层 dict 也独立，避免改一个实例污染全局默认
            "concept_decision_weights": {
                k: dict(v) for k, v in _DEFAULT_CONCEPT_DECISION_WEIGHTS.items()
            },
            # 流输出：最近一次推理/迭代的活动轨迹（逐帧放电序列）
            "last_activity_trace": [],
            # 静息契约运行统计（2026-12-31，只做加法）：每次开窗前
            # SNN._prepare_rest() 写入 _last_rest_info 后由 _record_rest_stats()
            # 累计。键名统一 rest_ 前缀，不改变任何已有字段语义。
            "rest_windows": 0,              # 观测到的开窗次数
            "rest_settle_ticks_sum": 0,     # 累计沉降 tick
            "rest_settle_ticks_max": 0,     # 单次最大沉降 tick
            "rest_settle_ticks_last": 0,    # 最近一次沉降 tick
            "rest_fallback_count": 0,       # 沉降超 max_rest_ticks → 兜底强清次数
            "rest_fallback_last": False,    # 最近一次是否走了兜底强清
            "rest_max_adapt_last": 0.0,     # 最近一次开窗前的 max_adapt
            "rest_max_adapt_peak": 0.0,     # 观测到的 max_adapt 峰值
            "rest_mode_last": "",           # 最近一次生效的静息模式
            # 子网影子观测模式运行统计（2026-12-31，只做加法）：persist 子网
            # （时钟）照常运转、读出边全程静音时，被丢弃的读出事件读数。
            # 影子开时由 _record_shadow_stats() 增量并入（与 SNN.shadow_stats()
            # 的累计值做差，不重复计数）；影子关 → 全为 0。
            "shadow_enabled": False,              # 影子开关当前是否开启
            "shadow_events_dropped": 0,           # 累计被丢弃的到达事件数
            "shadow_readout_events": 0,           # 累计「窗内」被丢弃的读出事件数
            "shadow_readout_fires": 0,            # 读出落点实际放电次数（应恒 0）
            "shadow_windows": 0,                  # 影子开启期间的观测窗数
            "shadow_fallback_windows": 0,         # 其中走了兜底强清的窗数
            "shadow_clock_period_ok_windows": 0,  # 其中时钟周期稳定（周期众数+逐拍轮转）的窗数
            # 时钟读出消费者（记账型，2026-12-31，只做加法）：208 的读出账本。
            # 只观测、不改 decision / confidence；影子模式下 208 不放电 → fired 恒 0。
            "clock_readout_windows": 0,        # 观测窗数（每次 _decode_output 记 1）
            "clock_readout_fired_windows": 0,  # 208 落在 active 里的窗数
            "clock_readout_fires": 0,          # 208 累计新放电次数（按 last_fire_time 变化计）
            "clock_readout_last_tick": -1,     # 208 最近一次放电 tick
            "clock_readout_gap_mode": 0,       # 相邻读出间隔的众数（tick，应≈clock_period）
            "clock_readout_last": None,        # 最近一窗的账本 dict
        }
        self._load_stats()
        # 兜底：合并默认与文件值（文件可能缺某些概念键，保留已学习的值）
        if not isinstance(self._stats.get("concept_decision_weights"), dict):
            self._stats["concept_decision_weights"] = {}
        for _c, _ch in _DEFAULT_CONCEPT_DECISION_WEIGHTS.items():
            _entry = self._stats["concept_decision_weights"].setdefault(_c, {})
            for _ch_name, _w in _ch.items():
                if _ch_name not in _entry:
                    _entry[_ch_name] = _w

        # ── 筛选规则可学（阶段3）──
        # 用户 2026-12-20 架构提议：注意力筛选规则本身可学，非硬编码。
        # _RELAY_HIDDEN_TARGETS（中继→隐藏层汇聚点）从模块级常量改为实例可学属性：
        #   初始 = 种子（17/18/20/21/26，保留现有 12/12 eval）
        #   可学 = 基于隐藏层活动度缓慢演化（默认关闭 BRAIN_RELAY_LEARN=1 启用）
        # 关键约束（MEMORY）：无差别撒网 16-21 破坏 12/12（实测 8/12），
        #   选择性投射保持 12/12。故演化必须从种子出发、每次限幅、速率极低。
        self.relay_hidden_targets: list = list(_RELAY_HIDDEN_TARGETS)
        self.relay_learn_enable: bool = (
            os.environ.get("BRAIN_RELAY_LEARN", "0") == "1"
        )
        self.relay_learn_interval: int = 100   # 每多少步学习一次
        self.relay_learn_rate: float = 0.01     # 演化速率（极低，防撒网复现）
        self.relay_learn_max_targets: int = 8   # 目标集上限（种子 5 → 最多 8）
        # V1 视觉层（路径A，2026-12-21）：V1 样视网膜拓扑，默认关闭零回归
        # BRAIN_V1_REVIVE=1 也隐含构造 V1 层（感知桥需要 V1 存在且阈值正确）。
        self._v1_enable: bool = (
            os.environ.get("BRAIN_V1_LAYER", "0") == "1"
        )
        self._v1_revive_enable: bool = (
            os.environ.get("BRAIN_V1_REVIVE", "0") == "1"
        )
        if self._v1_revive_enable:
            self._v1_enable = True

        # ── 数学感知通道（BRAIN_MATH_PERCEPTION=1，默认关）──
        # 算式文本 → 24000+ 的分布式槽位（数字环/运算符/标记）。
        # 只做感知（字符→放电），不判断「这是加法题」——运算符选择性
        # 由网络从监督信号里学来（math_trainer），不是查表。
        self._math_perception_enable: bool = (
            os.environ.get("BRAIN_MATH_PERCEPTION", "0") == "1")
        self._last_math_slots: list[int] = []
        self._last_math_concepts: Optional[Dict[str, float]] = None
        self._math_circuit_ready = False
        # V1 感知桥帧序列（28 维感知特征 → V1 nid），_encode_signal 每信号重置
        self._last_perception_temporal: Optional[List[Dict[int, float]]] = None
        self._v1_initialized: bool = False
        self.relay_learn_min_weight: float = 0.05  # 权重下限（保留核心投射）
        # 隐藏层活动度 EMA（中继放电后跟踪哪些隐藏层被驱动）
        self._relay_hidden_activity: dict[int, float] = {}
        self._relay_last_learn: int = 0

        # ── 概念区相互 WTA（2026-12-21，概念区全响应根因修复）──
        # 用户 2026-12-21 17:33：手工构造 WTA。概念区 220-271 内部稠密
        # 广播连接（240-255 每对 +1.5）使任何输入激活全部概念节点（全响应）。
        # 相互 WTA：概念区内每对节点改为相互抑制（-w），让注入差异（spatial_bin
        # 连不同概念，权重 0.35-0.55）能产生空间选择性。实测（探针）：
        #   w=1.8 → 概念区 Jaccard 0.9814→0.4275，隐藏层 0.9769→0.6397，
        #   数字激活子集不同（0: 9 个，7: 16 个）。
        # 默认关闭（BRAIN_CONCEPT_WTA=1 启用），零回归。
        self._concept_wta_enable: bool = (
            os.environ.get("BRAIN_CONCEPT_WTA", "0") == "1"
        )
        self._concept_wta_weight: float = float(os.environ.get("BRAIN_CONCEPT_WTA_WEIGHT", "1.8"))
        self._concept_wta_lo: int = 220   # 概念区起点
        self._concept_wta_hi: int = int(os.environ.get("BRAIN_CONCEPT_WTA_HI", "272"))  # 概念区终点；272=220-271（零回归默认）。注意：扩到 540 会生成 ~10 万条相互抑制边（320×319），边暴涨 7.5 倍——ZZCC7 实测证明不可取，spatial_bin 应改走 V1/V2 式直连 nid 注入而非概念槽
        self._concept_wta_applied: bool = False
        if self._concept_wta_enable:
            self._apply_concept_wta()

        # 注入筛选学习钩子（step 末尾回调，用 snn.time 作时间步）
        self.snn.post_step_hook = lambda _t: self._learn_relay_targets(self.snn.time)

        # 决策日志路径
        self._decision_log_path = self.save_path.replace(".json", "_decision_log.jsonl")

        # ── 通用输入/输出槽注册器(新类型有新槽)────────────
        # registry 路径与 save_path 同目录（生产在 config_dir，测试在临时目录）
        _registry_path = os.path.join(os.path.dirname(self.save_path), "neuro_registry.json")
        self.input_registry = InputRegistry(_registry_path)
        self.output_registry = OutputRegistry(_registry_path)
        # 声明式静态输出槽（整合结构：数字字槽 / 「结果是」/ bind:result）登记：
        # 必须在 _apply_subnet_config_on_load 之后（神经元已由声明创建）。
        self._register_static_output_slots()
        # 概念槽注册器（开放集概念 → 概念输入神经元）
        self.concept_registry = ConceptRegistry(_registry_path)
        # 概念槽 ID 集合（中继 ID 冲突守卫用，见 _ensure_concept_channel）。
        # 概念槽已涨到 52 个（220-271），而中继公式 `230 + (nid-220)` 假设
        # 只有 220-229 这 10 个 —— 270/281 个中继 ID 撞上别的概念槽。
        # 守卫：目标若已是注册概念槽，就不再把它当中继（连边会把概念连到
        # 无关业务概念上，WTA 还会写成 -1.8）。
        self._concept_slot_ids = set(self.concept_registry._neuron_to_concept.keys())
        # 概念中继 id 集合（2026-12-29 A 修复）：中继改为尾部动态分配后，
        # 「是不是概念中继」只能按集合成员判定（旧判据 `src_nid >= 230` 命中
        # 全网 99.5% 的 nid）。集合 = registry 里已持久化的 concept_relays。
        self._concept_relay_ids: set = set(self.concept_registry.all_relays().values())
        # 批量建概念通道时抑制逐次 _auto_save（整网 56MB 写盘 ~2s/次）
        self._batch_save_depth: int = 0
        self._batch_save_pending: bool = False

        # ── A6: 基线预注册核心概念（概念区 220-232 补齐）──
        # 此前概念通道是信号驱动注册（_ensure_concept_channel 首次激活才建），
        # 基线网络概念区可能缺失（222-232 无神经元），语义→决策链断裂。
        # 预注册核心概念确保概念区从网络创建起就存在，不依赖首次信号。
        # 放在 _stats 初始化之后（_ensure_concept_channel 引用 _stats）。
        # 幂等：已注册返回现有 ID，已建神经元跳过，不会重复建。
        #
        # ── A 修复（2026-12-29）：存量概念中继一次性补齐 ──
        # 中继改尾部动态分配后，已注册的 283 个概念里 272 个没有中继（旧公式
        # 撞车被守卫置 -1）。启动时批量补齐（只落盘一次），而不是等每轮推理
        # 首次激活才建——否则一轮内多个新概念会各写一次整网 JSON。
        self._batch_save_depth += 1
        try:
            for _c in ("danger", "approval", "urgency", "query",
                       "escalation", "novelty", "rejection", "familiarity"):
                try:
                    self._ensure_concept_channel(_c)
                except Exception as _e:
                    logger.warning("snn_region: baseline concept '%s' failed: %s", _c, _e)
            for _c in list(self.concept_registry.all_concepts().keys()):
                try:
                    # 不为主网声明式子网扩容（2027-01-01）：注册表里登记的主网专用
                    # 概念（如 logic_bit2 的 45810/45811，声明在 snn_subnets.json）
                    # 在 num_neurons 更小的脑区里会被当成「神经元未建」去补建，
                    # add_neuron 会把中间一大段默认神经元垫进来。shadow 是异质变体，
                    # 不继承主网声明式拓扑（同 _SUBNET_CONFIG_DISABLED），跳过。
                    if self._concept_bootstrap_skipped(_c):
                        continue
                    self._ensure_concept_channel(_c, ensure_lexeme=False)
                except Exception as _e:
                    logger.warning("snn_region: relay backfill '%s' failed: %s", _c, _e)
        finally:
            self._batch_save_depth -= 1
        if self._batch_save_pending:
            self._batch_save_pending = False
            self._auto_save()

        # ── 语块输出槽注册（在 output_registry 就绪后）──
        # 仅意图种子语块注册为 SNN 输出动作（控制网络规模，避免 127 语块
        # 全部建输出神经元+探索连接导致网络爆炸）。字符级语块不注册，
        # 供查表组装（SNN 学到"说哪个字符级语块"时经此查表）。
        if self._lexeme_enabled and self.lexeme is not None:
            self._seed_lexeme_outputs()
            # 落盘：注册表 + 网络都要保存，否则进程重启后语块输出槽丢失。
            # 生产网络可能是 lexeme 启用前生成的（无 lexeme 槽），
            # _seed_lexeme_outputs 建神经元后必须持久化，否则加载时全丢。
            # ZZCC8（2026-12-23）：探针只读模式拦截。此前此处直接 snn.save()
            # 绕过 probe_readonly，探针（DVS/KNN 诊断）加载生产网络即改写存档
            # 边数（21959→22488），污染生产网络。
            try:
                if not self.probe_readonly:
                    self.output_registry._save()
                    self.snn.save(self.save_path)
            except Exception as _e:
                logger.warning(f"snn_region: lexeme persist failed: {_e}")

        # ── V1 视觉层（路径A，2026-12-21）──────
        # 默认关闭（BRAIN_V1_LAYER=1 启用），零回归。
        # V1=784（28×28 DoG 边缘响应）+ V2=52（空间概念层），
        # 稀疏 V1 注入（top-2%）+ V1→V2 局部连接。
        # 验证：区分度 0.8952 → 0.5088（改善 43%）。
        if self._v1_enable and not self._v1_initialized:
            try:
                if self._ensure_v1_layer():
                    self._v1_initialized = True
                    logger.info(
                        "snn_region: V1 层已构造 "
                        "(V1=%d+%d, V2=%d+%d)"
                        % (_V1_BASE, _V1_GRID * _V1_GRID,
                           _V2_BASE, _V2_N)
                    )
            except Exception as _e:
                logger.warning("snn_region: V1 层构造失败: %s", _e)

        # ── 多 SNN 容错健康状态（P2）──────────────
        # 连续无有效决策计数。SNN 可能不抛异常但持续返回
        # result=None（输出未达阈值 / _decode_output 无输出）——
        # 这是"隐形故障"，coordinator 会静默跳过，需要明确标记。
        # 超过阈值时 health() 报告不健康，reason() 快速降级让
        # 规则/统计/LLM 脑区承接，并触发网络健康恢复。
        self._consecutive_no_decision = 0
        self._health_status = "healthy"  # healthy | degraded | unhealthy
        self._health_reason = ""
        self._last_health_reset = time.time()
        # 健康阈值：连续 N 次无决策 → degraded；恢复需要 M 次成功
        self._HEALTH_DEGRADE_AFTER = 5
        self._HEALTH_RECOVER_AFTER = 2
        self._consecutive_healthy = 0
        # 能力边界清单（开放集识别）：{type_lower: {type, known_type, count, first_seen, last_seen}}
        # 与 _consecutive_no_decision 分开计：声明“不负责”不是故障，不参与降级循环。
        # 持久化：随 _stats 落盘（_load_stats 恢复），避免重启后压力信号丢失。
        # 根因（2026-12-09）：_out_of_scope 曾只存内存，重启后清空 →
        # _proliferation_pressure 的 scope_p 恒 0 → 压力卡 0.015 永远达不到 0.5
        # 阈值 → 系统永远不自主扩张（假饱和）。
        self._out_of_scope: Dict[str, Dict[str, Any]] = {}
        # 从已加载的 stats 恢复 _out_of_scope（_load_stats 在 444 行已执行）。
        # 必须在本初始化之后恢复，否则后面的赋值会覆盖恢复值。
        _restored_scope = self._stats.get("out_of_scope_list")
        if isinstance(_restored_scope, dict) and _restored_scope:
            self._out_of_scope = dict(_restored_scope)
        # 主动增殖请求（神经元数目调控）：SNN 遇到不认识的新类型时，
        # 直接发出"我要长神经元"的请求，不依赖 _out_of_scope 被动累计。
        # 值 0~1（时间衰减），由 _proliferation_pressure 计入；
        # out_of_scope 事件抬升，随时间（PROLIFERATION_REQUEST_DECAY_S）衰减。
        self._proliferation_request = 0.0
        self._proliferation_request_ts = 0.0  # 最近请求的 wall-clock 时间戳
        # P6 tonic/phasic：跨推理保留的基线兴奋性水平（tonic_levels）。
        # 生物调质有 tonic（基线持续）和 phasic（突发脉冲）两种模式。
        # tonic 是持续基线（跨推理保留，持久化），phasic 是瞬时偏差（单步脉冲）。
        # key=neuron_id，value=tonic 基线强度（EMA 平滑，持久化到 stats）。
        self._tonic_levels: Dict[int, float] = {}
        # tonic/phasic 分离开关（生产默认关，观测验证后再开）
        self._tonic_phasic_enabled = False
        # 图化记忆两段式检索：图做候选生成（慢），SNN 做精排（快）。
        # 默认关（观测验证后再开）——开启后推理会异步从图召回结构候选。
        self._struct_recall_enabled = os.environ.get("BRAIN_STRUCT_RECALL", "") == "1"

        # 2026-12-15：启动即补连表达模式探索边。
        # 根因（实测）：补连块原在 __init__ 早期（SNN.load 后），补连成功
        # 但被 __init__ 后续流程（channel/development 初始化）清除 → 探索边
        # 永不持久化。移到 __init__ 最末尾，所有初始化完成后补连，确保
        # 探索边（w=0.60, cLTP）在内存态与落盘中都存在。
        # 权重 0.60（原 0.30）：阈值降至 0.45 后，单源放电即可过阈值
        # （隐藏层稀疏放电，0.30 单源不足）。
        try:
            for _mode in _EXPR_MODE_ORDER:
                _nid = _expression_mode_nid(_mode)
                if _nid is not None:
                    self._ensure_expression_mode_slot(_nid)
            # 表达侧声调槽（2944-2947）：SNN 自己决定输出声调。
            # 与 expr 模式槽同批补建（__init__ 末尾，持久化）。
            for _tone in _EXPR_TONE_ORDER:
                _nid = _expression_tone_nid(_tone)
                if _nid is not None:
                    self._ensure_expression_tone_slot(_nid)
            # 表达侧音色槽（2948-2955）：SNN 自己决定输出音色。
            for _slot in range(_EXPR_TIMBRE_SLOTS):
                _nid = _expression_timbre_nid(_slot)
                if _nid is not None:
                    self._ensure_expression_timbre_slot(_nid)
            # 表达侧停顿槽（2956-2957）：SNN 自己决定音节停顿（节奏）。
            for _pname in _EXPR_PAUSE_ORDER:
                _nid = _expression_pause_nid(_pname)
                if _nid is not None:
                    self._ensure_expression_pause_slot(_nid)
            self._auto_save()
        except Exception as _e:
            logger.warning(f"snn_region: init expr mode slot failed: {_e}")

    def _register_signal_type(self, sig_type: str) -> int:
        """注册信号类型到动态输入槽(新类型有新槽,不挤占旧槽)。

        返回输入神经元 ID。新类型会分配新的输入神经元,并通过
        探索连接(弱随机连接)接入隐藏层,靠 STDP/强化学习收敛。
        """
        return self.input_registry.register(sig_type)

    # ── 编码/解码 ────────────────────────────────────────────

    def _merged_temporal(self) -> Optional[List[Dict[int, float]]]:
        """合并声学时序（音色/F0/停顿）与视觉扫视时序为统一帧序列。

        2026-12-18 时空认知：step_with_learning 只吃一个 temporal_weights，
        两类时序在同一时间步合并（概念 nid 不重叠：声学用声调/音色/停顿槽，
        视觉用概念通道槽 220+，无冲突）。帧长取两者最大值，短者补空帧。
        """
        audio = getattr(self, "_last_acoustic_temporal", None) \
            or getattr(self, "_last_timbre_temporal", None) or []
        visual = getattr(self, "_last_visual_temporal", None) or []
        # V1 感知桥（BRAIN_V1_REVIVE=1）：28 维感知特征 → V1 帧序列。
        # 与扫视时序互斥（_encode_signal 里二选一），不会叠加饱和 V2。
        perception = getattr(self, "_last_perception_temporal", None) or []
        if not audio and not visual and not perception:
            return None
        n = max(len(audio), len(visual), len(perception))
        merged: List[Dict[int, float]] = []
        for i in range(n):
            step: Dict[int, float] = {}
            if i < len(audio):
                step.update(audio[i] or {})
            if i < len(visual):
                for nid, v in (visual[i] or {}).items():
                    # 视觉概念强度取高（不覆盖声学同 nid，防冲突）
                    step[nid] = max(step.get(nid, 0.0), v)
            if i < len(perception):
                for nid, v in (perception[i] or {}).items():
                    step[nid] = max(step.get(nid, 0.0), v)
            merged.append(step)
        return merged

    def _ensure_math_circuit(self) -> bool:
        """确保数学感知回路就绪（幂等，只在首次成功时建边）。

        回路 = 数字环/运算符/标记槽 → 饱和中继 → 五个 math 概念槽。
        由 math_trainer 提供接线（它同时负责把历史存档里
        DIGIT_TO_RELAY=0.05 时代留下的弱边刷新到当前常量值——旧边若不
        刷新，中继 13×0.05=0.65 永远越不过阈值 1.0，概念恒不放电）。

        诚实边界：这里只建「感知→中继→概念」的管道，运算符槽到概念的
        选择性权重（初始 0.15 亚阈值）必须靠 math_trainer.train() 学，
        本函数不写任何语义权重。
        """
        if self._math_circuit_ready:
            return True
        try:
            from services.brain import math_trainer as _mt
            _mt._ensure_slots(self.snn)
            _mt._ensure_paths(self.snn, list(_mt.CONCEPT_NID))
            self._math_circuit_ready = True
            return True
        except Exception as exc:
            logger.debug("math circuit ensure failed: %s", exc)
            return False

    def _math_perception_neurons(self, text: str) -> List[int]:
        """算式文本 → 感知槽列表（非算式返回空，不污染网络）。"""
        if not text:
            return []
        try:
            from services.brain import math_perception as _mp
            enc = _mp.encode(text, 1.0)
        except Exception:
            return []
        if not enc:
            return []
        return sorted(enc)

    def _encode_signal(self, signal: NeuralSignal) -> List[int]:
        """将 NeuralSignal 编码为 SNN 输入神经元列表(v2:含 payload 特征)。

        编码维度:
        - 信号类型 → neuron 0-10
        - 紧急度高 → neuron 11
        - 金额分桶 → neuron 12 (low) / 13 (medium) / 14 (high)
        - 有详情字段 → neuron 15

        同类型信号可通过 payload 特征区分(如 approval_pending 小额→flag / 大额→escalate)。
        """
        neurons: List[int] = []
        # 帧级时序注入重置：每信号开始清空，仅当本信号含 MFCC 帧序列时
        # 由 audio_mfcc 分支重新填充（避免上次推理的时序权重泄漏到本次）。
        self._last_timbre_temporal = None
        # F0 轨迹频带时序注入（2026-12-15，感知侧句内韵律记忆）
        self._last_f0_temporal = None
        # 停顿感知时序注入（2026-12-15，跨句停顿）
        self._last_pause_temporal = None
        # 音色+F0+停顿 合并后的统一声学时序（step_with_learning 只吃一个 temporal）
        self._last_acoustic_temporal = None
        # 视觉扫视时序（2026-12-18，时空认知第一层）
        self._last_visual_temporal = None
        # 感觉-效应共享表征：概念→表达槽偏置（每信号重置）
        self._last_expression_binding = None
        sig_type = (signal.type or "").lower()
        nid = _SIGNAL_TO_NEURON.get(sig_type)
        if nid is not None:
            neurons.append(nid)
        else:
            # 类型未映射到固定槽 → 动态注册新槽(新类型有新槽)
            # 无论 payload 是否产生金额/详情特征,类型信息都必须保留
            dynamic_nid = self._ensure_dynamic_input_slot(sig_type)
            if dynamic_nid is not None:
                neurons.append(dynamic_nid)

        # 紧急度编码
        u_neuron = _urgency_neuron(signal.urgency)
        if u_neuron is not None:
            neurons.append(u_neuron)

        # payload 特征编码(v2)
        payload = signal.payload or {}
        amount_neuron, has_detail = _payload_features(payload)
        if amount_neuron is not None:
            neurons.append(amount_neuron)
        if has_detail:
            neurons.append(15)

        # ── 专用标记神经元(v3 编码消歧) ──────────────────
        # approval_pending + 低紧急度(<40) → 38 (ap_low_marker) → auto_approve
        # user_request + 动作关键词 → 39 (user_action_marker) → escalate
        if sig_type == "approval_pending" and signal.urgency < 40:
            neurons.append(38)
        elif sig_type == "user_request":
            text = str(payload.get("question", "")) + str(payload.get("text", ""))
            if any(k in text.lower() for k in
                   ("cancel", "order", "delete", "refund", "urgent", "escalate")):
                neurons.append(39)

        # 类型映射已在顶部处理:固定槽或动态注册槽

        # ── 字源结构通道(阶段B) ──────────────────────────
        # payload 文本中的汉字 → 结构特征(部首/声符/六书)输入神经元。
        # 纯结构,不给语义标签——SNN 从「江河湖海共享 rad:水」自己统计
        # 语义域。这是让 SNN 认字(字级表征)的第一步。
        text = ""
        for k in ("text", "question", "content", "message"):
            v = payload.get(k)
            if isinstance(v, str) and v:
                text += v
        if text and self._has_etymology():
            try:
                nids = self._etymology_ch.encode_text(text)
                # ── ID 冲突屏蔽（2026-12-26）──
                # etymology_channel.py:44 的 `_SHU_TYPE_BASE = 240` 与概念槽
                # 240-245（math_mul/math_sqrt/math_div/math_sub/
                # query_weather/query_meeting）是同一批 ID——两处各自动态
                # 分配，全仓没有统一分配器。后果：字「几」被判六书「象形」
                # → 槽 241，而 241 就是 math_sqrt 概念槽，于是任何含「几」
                # 的算式都直接点亮 math_sqrt（实测「3加5等于几」恒判 sqrt）。
                # 屏蔽这 5 个 ID：数学概念只能经「运算符→概念」学到的边放电，
                # 不能被字形通道旁路注入。语义上也是对的——六书类型本就
                # 不该占用概念槽。
                _math_concept_ids = frozenset()
                if self._math_perception_enable:
                    try:
                        from services.brain.math_trainer import (
                            CONCEPT_NID as _MC)
                        _math_concept_ids = frozenset(_MC.values())
                    except Exception:
                        _math_concept_ids = frozenset()
                for nid in nids:
                    if nid in _math_concept_ids:
                        continue
                    if nid not in neurons:
                        neurons.append(nid)
                # ── 音素通道(语音多模态, 2026-12-12) ──
                # 语言习得模型阶段1: 听觉皮层统计音素分布。给 SNN 一个
                # 独立的「音素」共现源——声母/韵母/声调结构神经元。
                # 与字形通道正交(音素 init:h 聚河/湖/海/火 vs 字形 rad:水
                # 聚江/河/湖/海), 非重复。
                # 音素作为感知输入注入(多模态感知), 不参与 observe——
                # 语义域保持字形主导(说字是字形对应的字), 音素域会
                # 干扰字形域的 active_domains 排序与位编码白名单。
                pnids: List[int] = []
                if text and self._has_phoneme():
                    try:
                        pnids = self._phoneme_ch.encode_text(text)
                        for nid in pnids:
                            if nid not in neurons:
                                neurons.append(nid)
                    except Exception:
                        pass
                # ── 声学→声调桥（2026-12-12）──
                # 真实语音的声调来自 F0 轨迹（基频滑音方向），非查表。
                # 感知层音频帧已提取 audio_tone 签名（rising/falling/...），
                # 这里把它注入声调槽，让 SNN 感知真实语音声调。
                # 知识通道（pypinyin 查表）与感知通道（F0 轨迹）双源：
                # 查表是音位知识，F0 是声学感知——两者对齐时声调才可靠。
                try:
                    payload = signal.payload or {}
                    atone = payload.get("audio_tone")
                    if atone and self._has_phoneme():
                        tone_nids = self._phoneme_ch.tone_nids_from_contour(
                            str(atone))
                        for nid in tone_nids:
                            if nid not in neurons:
                                neurons.append(nid)
                except Exception:
                    pass
                # ── 声学→音色桥（MFCC 共振峰形状，2026-12-12）──
                # 声调槽只表达「基频方向」，音色是另一个正交维度：
                # 两个元音可同声调但音色不同（a/i 共振峰位置不同）。
                # MFCC 系数量化到音色槽（1080+），与声调槽平行。
                try:
                    payload = signal.payload or {}
                    amfcc = payload.get("audio_mfcc")
                    if amfcc and self._has_phoneme():
                        if isinstance(amfcc, list) and amfcc and isinstance(
                                amfcc[0], (list, tuple)):
                            # 帧序列 [[c0..c7], ...] → 逐时间步时序注入。
                            # 静态指纹（list[float]）才走一次性注入。
                            # 时序维度：保留「音色如何随时间变化」（如 a→i 滑动）。
                            temporal = self._phoneme_ch.timbre_temporal_from_mfcc_frames(
                                amfcc, adaptive=True)
                            self._last_timbre_temporal = temporal
                            # 首帧音色槽也做一次静态注入，保证窗口早期有音色信号
                            # （避免时序注入全部落在 step>0、首拍无音色）。
                            first_nids = self._phoneme_ch.timbre_nids_from_mfcc(
                                amfcc[0])
                            for nid in first_nids:
                                if nid not in neurons:
                                    neurons.append(nid)
                        else:
                            # 静态指纹（平均 MFCC，list[float]）→ 一次性注入
                            self._last_timbre_temporal = None
                            timbre_nids = self._phoneme_ch.timbre_nids_from_mfcc(
                                amfcc)
                            for nid in timbre_nids:
                                if nid not in neurons:
                                    neurons.append(nid)
                except Exception:
                    pass
                # ── F0 轨迹时序（2026-12-15，感知侧句内韵律记忆）──
                # F0 逐帧序列 → 4 个频带槽逐帧注入，让 SNN 感知整句 F0
                # 轨迹（下沉/上升/重音）。与声调槽（单帧方向）互补：
                # 轨迹槽是**跨帧动态**——SNN 时序记忆的载体。
                try:
                    payload = signal.payload or {}
                    af0 = payload.get("audio_f0")
                    if af0 and self._has_phoneme():
                        # extract_f0 输出 [(frame_idx, f0_hz, voiced_prob), ...]
                        if isinstance(af0, list) and af0 and isinstance(
                                af0[0], (list, tuple)) and len(af0[0]) >= 2:
                            f0_temporal = self._phoneme_ch.f0_temporal_from_frames(
                                [tuple(f) for f in af0])
                            self._last_f0_temporal = f0_temporal
                        else:
                            self._last_f0_temporal = None
                        # 停顿感知（2026-12-15）：F0 帧序列 → 停顿槽
                        # （词界/句界）。清音连续帧检测停顿时长，让 SNN
                        # 感知节奏结构——词间小停、句界大停。
                        try:
                            _pause_temporal = self._phoneme_ch.pause_temporal_from_f0_frames(
                                [tuple(f) for f in af0]) if af0 else None
                            self._last_pause_temporal = _pause_temporal
                        except Exception:
                            self._last_pause_temporal = None
                        # 合并音色 + F0 轨迹 + 停顿为统一声学时序
                        # （step_with_learning 只吃一个 temporal_weights 列表）。
                        # 同一时间步的三种槽一起注入。
                        _merged: List[Dict[int, float]] = []
                        _n_t = max(
                            len(self._last_timbre_temporal or []),
                            len(self._last_f0_temporal or []),
                            len(self._last_pause_temporal or []),
                        )
                        for _si in range(_n_t):
                            _s: Dict[int, float] = {}
                            _tt = self._last_timbre_temporal or []
                            if _si < len(_tt):
                                _s.update(_tt[_si])
                            _ft = self._last_f0_temporal or []
                            if _si < len(_ft):
                                _s.update(_ft[_si])
                            _pt = self._last_pause_temporal or []
                            if _si < len(_pt):
                                _s.update(_pt[_si])
                            _merged.append(_s)
                        self._last_acoustic_temporal = _merged or None
                        # ── 声学→概念通道映射（2026-12-20，跨模态无感映射）──
                        # 音色槽（1080-1087）是感知输入，概念通道（220+）是
                        # 共享表征层。声学注入后把激活的音色槽映射到概念名
                        # timbre_<slot>，经 _ensure_concept_channel 注册为概念
                        # 通道——让声学与视觉在概念区汇聚（无感映射：
                        # 看到"7"和听到"七"激活同一概念）。
                        # 与视觉的 _visual_scan_temporal→概念通道同构。
                        try:
                            _aud_frames: List[Dict[int, float]] = []
                            for _fi in range(len(self._last_acoustic_temporal or [])):
                                _s = self._last_acoustic_temporal[_fi]
                                _step_nids: Dict[int, float] = {}
                                for _nid, _strength in _s.items():
                                    _cnid = None
                                    if 1080 <= _nid < 1088:
                                        # 音色槽 → timbre_<slot>
                                        _slot = _nid - 1080
                                        _cnid = self._ensure_concept_channel(
                                            f"timbre_{_slot}")
                                    elif 1088 <= _nid < 1092:
                                        # F0 轨迹频带槽 → pitch_<band>
                                        _band = _nid - 1088
                                        _cnid = self._ensure_concept_channel(
                                            f"pitch_{_band}")
                                    elif 1092 <= _nid < 1094:
                                        # 停顿槽 → pause_<type>
                                        _ptype = _nid - 1092
                                        _cnid = self._ensure_concept_channel(
                                            f"pause_{_ptype}")
                                    if _cnid is not None:
                                        _step_nids[_cnid] = max(
                                            _step_nids.get(_cnid, 0.0),
                                            1.0 + float(_strength or 0.0) * 2.0)
                                _aud_frames.append(_step_nids)
                            # 把音色概念通道合并回声学时序（保留 F0/停顿槽）
                            if _aud_frames:
                                self._last_acoustic_temporal = [
                                    {**_aud_frames[i], **(_merged[i] if i < len(_merged) else {})}
                                    for i in range(len(_aud_frames))
                                ] or None
                        except Exception:
                            pass
                except Exception:
                    self._last_f0_temporal = None
                    self._last_pause_temporal = None
                    self._last_acoustic_temporal = None
                    pass
                # ── 音素语义域统计学习(多模态共现) ──
                # 音素共现 → 语音语义域（「听」维度）。与字形域平行：
                # 音素域神经元注入 SNN 提供听觉感知，但**不参与说字**
                # （说字由字形域负责，音素域不挂 bitcode 白名单）。
                # 音素域激活时经中继注入隐藏层，与字形域共同影响表达。
                if pnids and self._has_phoneme_domain():
                    try:
                        self._phoneme_domain.observe(pnids)
                        pdom_nids = self._phoneme_domain.active_domains(pnids)
                        # 缓存激活音素域供多模态表达选择
                        self._last_active_pdomains = pdom_nids
                        # 注入音素域神经元（独立感知维度，不与字形域争白名单）
                        for pdnid in pdom_nids[:1]:
                            if pdnid not in neurons:
                                neurons.append(pdnid)
                    except Exception:
                        pass
                # ── 语义域统计学习(阶段C) ──
                # 字源结构激活后：观察共现（统计语义域），并激活语义域神经元。
                # 不查 _RADICAL_SEMANTIC（二次查表禁用），SNN 自己统计。
                # 多模态: 语义域由字形结构主导(说字是字形), 音素是感知输入。
                if nids and self._has_semantic_domain():
                    try:
                        # 字形共现源(语义域说字由字形主导)
                        self._semantic_domain.observe(nids, text)
                        dom_nids = self._semantic_domain.active_domains(nids)
                        # 只注入特异性最高的域（声符域优先于 rad 域）：
                        # 多域全注入会让 rad 域（如 rad:水→494）与声符域
                        # （如 sheng:工→496）同时放电，位编码解码竞争时
                        # rad 域常胜出 → 说「水」而非「江」。
                        # 排序后取首个（声符域）即逐字区分的落点。
                        # 缓存激活域顺序供 _attach_lexeme_reply 位编码解码优先。
                        self._last_active_domains = dom_nids
                        for dnid in dom_nids[:1]:
                            if dnid not in neurons:
                                neurons.append(dnid)
                    except Exception:
                        pass

                # ── 自主归纳闭环（ZZCC7）：按输入指纹激活 firing 域 ──
                # firing 域成员是内部放电 nid（隐藏/概念/输出层），永不出现于
                # 输入侧，active_domains() 无法匹配。用 firing 域记录的输入指纹
                # 匹配：本次输入与某 firing 域指纹重叠 → 激活该域。
                # 相同输入 → 相同放电簇 → firing 域再次激活 → 参与推理决策。
                # 这是「归纳 → 参与决策」的真闭环（不是只记录不回流）。
                # BRAIN_DISABLE_FIRING_INJECT=1：对照实验关闭注入（量化贡献）。
                try:
                    if os.environ.get("BRAIN_DISABLE_FIRING_INJECT") != "1":
                        fdom = self._semantic_domain.active_firing_domains(neurons)
                        for fdnid in fdom[:1]:
                            if fdnid not in neurons:
                                neurons.append(fdnid)
                except Exception:
                    pass
            except Exception:
                pass

        # ── 视觉扫视时序（2026-12-18，时空认知第一层）──
        # 扫视路径逐窗口概念序列 → 帧级时序注入，让 SNN 感知
        # 「先看到什么、再看到什么」的扫视顺序（非单帧融合结果）。
        # 独立于 text/字形域（图像信号无 text，必须顶层处理）。
        # 概念名→概念通道 nid 映射；帧 key 统一为 nid（与音频同形）。
        try:
            payload = signal.payload or {}
            vst = payload.get("_visual_scan_temporal")
            if vst and isinstance(vst, list):
                vis_frames: List[Dict[int, float]] = []
                for frame in vst:
                    if not isinstance(frame, dict):
                        continue
                    step_nids: Dict[int, float] = {}
                    for cname, strength in frame.items():
                        if isinstance(cname, int):
                            # V1 层直连注入（nid 键，如 5182）——不走概念名映射。
                            # V1 视觉层（5000+）在 _ensure_v1_layer 已建，
                            # 直接用 nid 注入，强度亚阈值（_V1_STRENGTH=0.5）。
                            if cname >= _V1_BASE and cname < _V2_BASE:
                                step_nids[cname] = max(step_nids.get(cname, 0.0), float(strength or 0.0))
                            continue
                        if not isinstance(cname, str):
                            continue
                        cnid = self._ensure_concept_channel(cname)
                        if cnid is not None:
                            step_nids[cnid] = max(
                                step_nids.get(cnid, 0.0),
                                1.0 + float(strength or 0.0) * 2.0)
                    vis_frames.append(step_nids)
                self._last_visual_temporal = vis_frames or None
            else:
                self._last_visual_temporal = None
        except Exception:
            self._last_visual_temporal = None
            pass

        # ── 闭环反馈概念（2026-12-18，本体感觉：动作结果回灌）──
        # action_feedback 信号的 payload.action_results 是概念集合
        # （feedback_ok / feedback_error / feedback_<action_type>），
        # 映射到概念通道神经元，SNN 感知「哪个动作 + 结果如何」。
        # 与视觉时序同层独立处理（不依赖 text/视觉）。
        try:
            payload = signal.payload or {}
            ar = payload.get("action_results")
            if ar:
                if isinstance(ar, (list, set, tuple)):
                    for cname in ar:
                        if isinstance(cname, str) and cname:
                            cnid = self._ensure_concept_channel(cname)
                            if cnid is not None and cnid not in neurons:
                                neurons.append(cnid)
                elif isinstance(ar, dict):
                    for cname, strength in ar.items():
                        if not isinstance(cname, str) or not cname:
                            continue
                        cnid = self._ensure_concept_channel(cname)
                        if cnid is not None and cnid not in neurons:
                            neurons.append(cnid)
        except Exception:
            pass

        # ── 视觉运动感知（2026-12-18，对标 MT/V5）──
        # payload._visual_motion 由 reasoning_v2 注入（扫视路径差分）。
        # 运动强度 → 概念通道激活：motion_high（强运动）/ motion_low（弱）。
        try:
            payload = signal.payload or {}
            mv = payload.get("_visual_motion")
            if mv and isinstance(mv, dict):
                # 内容变化强度：亮度/边缘/色差（不含 flow——
                # flow 是扫视几何属性，静止图也恒定，不是时间运动）。
                # 诚实边界：真正的视觉运动需视频同位置多帧差分，
                # 扫视差分是空间内容差异的近似（对标 MT/V5 的部分能力）。
                strength = (
                    float(mv.get("lum_change") or 0.0)
                    + float(mv.get("edge_change") or 0.0)
                    + float(mv.get("color_shift") or 0.0)
                )
                concept = "motion_high" if strength >= 0.15 else "motion_low"
                cnid = self._ensure_concept_channel(concept)
                if cnid is not None and cnid not in neurons:
                    neurons.append(cnid)
        except Exception:
            pass

        # ── 内感受感知（2026-12-18，自身生理状态）──
        # payload._interoception 由 core/reasoning 注入（系统运行指标→
        # 自身状态维度）。内感受概念经 concept 通道激活，SNN 感知
        # 「我现在唤醒高/疲劳高/负荷高/情绪正」，影响决策（累了减速）。
        try:
            payload = signal.payload or {}
            ic = payload.get("_interoception")
            if ic and isinstance(ic, dict):
                from services.brain.interoception import state_to_concepts
                for cname in state_to_concepts(ic):
                    cnid = self._ensure_concept_channel(cname)
                    if cnid is not None and cnid not in neurons:
                        neurons.append(cnid)
        except Exception:
            pass

        # ── 感觉-效应共享表征（2026-12-18，感知-运动连续体）──
        # 生物脑：感知和动作共用表征空间。看到 danger 自然倾向紧迫
        # 表达（高音/短停/语音），感知即倾向行动。
        # 从 _concept_vector（v2 注入）推导概念，映射到表达槽偏置。
        try:
            cv = (payload or {}).get("_concept_vector")
            if isinstance(cv, dict) and cv:
                # 概念强度（过滤噪声，>0.05）
                active = {k: float(v or 0.0) for k, v in cv.items()
                          if isinstance(k, str) and float(v or 0.0) > 0.05}
                expr = self._concept_to_expression(active)
                if expr:
                    # 表达槽偏置存下（供推理读表达槽放电）
                    self._last_expression_binding = expr
        except Exception:
            pass

        # ── V1 感知桥（BRAIN_V1_REVIVE=1，默认关，零回归）──────────
        # 诊断（2026-12-25）：V1 在生产推理里 2/999 放电。V1 唯一注入通道是
        # _visual_scan_temporal（图像/DVS 扫视时序），纯文本信号根本没有该
        # 字段 → V1 零注入。Layer1 感知层算出的 28 维 TextPerceptionChannel
        # 特征从未进 V1（roadmap 里 Layer1→Layer2 断链的那一环）。
        # 这里把 28 维特征稀疏铺到 V1 网格，逐激活维出帧，随
        # temporal_weights 走 step_with_learning 正规通道（不直写 .membrane）。
        # 图像信号已有扫视时序时优先扫视（更精确的空间表征），桥只补文本通路。
        try:
            self._last_perception_temporal = None
            if self._v1_revive_enable:
                has_visual_temporal = bool(
                    getattr(self, "_last_visual_temporal", None))
                if not has_visual_temporal:
                    feats = (signal.payload or {}).get("_perception_features")
                    frames = _v1_perception_frames_from_features(feats)
                    if frames:
                        self._last_perception_temporal = frames
                        self._stats["v1_revive_frames"] = (
                            self._stats.get("v1_revive_frames", 0) + 1)
        except Exception:
            self._last_perception_temporal = None

        # ── 数学感知（BRAIN_MATH_PERCEPTION=1，默认关）──
        # 只对 text 信号生效：算式文本 → 数字环/运算符/标记槽。
        # 非算式不注入（encode 返回空），所以普通对话零影响。
        # 槽位强度统一走 input_neurons 的 strength，不额外改 gain，
        # 避免打乱既有 AND 门的阈值算术。
        self._last_math_slots = []
        # 2027-01-01（§8.20 整合结构）：chat 也注入数学感知槽（**仅当本帧没有
        # v2 概念向量 `_concept_vector`**）。
        # 整合门 R 路（「要说结果」）由数学中继驱动，而 /snn/reply 的
        # sig_type == "chat" 之前不注入 → 中继永不放电 → 网内整合在真实聊天
        # 路径上永远不亮。非算式文本 encode 为空 → _math_perception_neurons
        # 返回 [] → 普通聊天零变化。
        # 但 v2 路径（coordinator 带 `_concept_vector`）里数学概念由向量通道
        # 驱动（cArith233/cAdd234），`_mt.CONCEPT_NID` 那批概念神经元不放电 →
        # `_fired_math_concepts` 会返回 {}（被 chat.py 读成「SNN 说这不是算式」）
        # → 算术题回落成语块「你好呀」（§8.20 上线实测回归）。所以有概念向量时
        # 不注入数学槽，保持三态门 None → chat.py 走规则 solve（§8.19 行为）。
        _has_cv = bool((signal.payload or {}).get("_concept_vector"))
        if (self._math_perception_enable and sig_type in ("text", "chat")
                and not _has_cv):
            _mtext = str((signal.payload or {}).get("text", "") or "")
            if _mtext and self._ensure_math_circuit():
                _mslots = self._math_perception_neurons(_mtext)
                if _mslots:
                    self._last_math_slots = _mslots
                    for _nid in _mslots:
                        if _nid not in neurons:
                            neurons.append(_nid)

        # ── 整合模板 R 路文字线索（2027-01-02 §8.21 模板泛化）──
        # 「一共/总共/合计/加总/求和」→ 线索输入槽（47139）→ R 槽 lexeme:一共
        # （1.2）→ G_sum（L 0.6 + R 0.6）→ bind:sum。只是语言线索，不是算式
        # 判定：没有算术帧（L 路不亮）时 G 不亮，只有 R 槽亮（结构化槽，不进
        # argmax）→ 普通聊天零影响。
        self._last_bind_cue = []
        if sig_type in ("text", "chat"):
            _ctext = str((signal.payload or {}).get("text", "") or "")
            if _ctext and _bind_sum_cue(_ctext):
                try:
                    _cnid = int(_BIND_SUM_CUE_NID)
                    if (_cnid < len(self.snn.neurons)
                            and _cnid not in neurons):
                        neurons.append(_cnid)
                        self._last_bind_cue = [_cnid]
                except Exception:
                    pass

        _out = neurons or [10]  # 默认 noise
        # 文字流公开摘要：最近一次编码的输入神经元（供看板可视化）
        self._last_text_neurons = list(_out)
        return _out

    def _has_etymology(self) -> bool:
        """懒加载字源通道(失败返回 False 并禁用,不阻断推理)。"""
        if getattr(self, "_etymology_ch", None) is not None:
            return True
        if getattr(self, "_etymology_disabled", False):
            return False
        try:
            from services.brain.etymology_channel import EtymologyChannel
            self._etymology_ch = EtymologyChannel(self)
            try:
                self._etymology_ch.ensure_relay()
            except Exception:
                pass
            return True
        except Exception:
            self._etymology_disabled = True
            return False

    def _has_phoneme(self) -> bool:
        """懒加载音素通道(语音多模态)。失败返回 False 并禁用,不阻断推理。"""
        if getattr(self, "_phoneme_ch", None) is not None:
            return True
        if getattr(self, "_phoneme_disabled", False):
            return False
        try:
            from services.brain.phoneme_channel import PhonemeChannel
            self._phoneme_ch = PhonemeChannel(self)
            if self._phoneme_ch._py is None:
                self._phoneme_disabled = True
                return False
            # 建立音素中继子网（注入的音素 nid 才能传播到隐藏层）
            try:
                self._phoneme_ch.ensure_relay()
            except Exception:
                pass
            return True
        except Exception:
            self._phoneme_disabled = True
            return False

    def _has_semantic_domain(self) -> bool:
        """懒加载语义域学习器(失败返回 False 并禁用,不阻断推理)。"""
        if getattr(self, "_semantic_domain", None) is not None:
            return True
        if getattr(self, "_semantic_domain_disabled", False):
            return False
        try:
            from services.brain.semantic_domain import SemanticDomainLearner
            # 与 neuro_registry 同模式：放 save_path 同目录（生产=config_dir，测试=临时目录）
            persist = os.path.join(
                os.path.dirname(self.save_path), "semantic_domain.json")
            self._semantic_domain = SemanticDomainLearner(self, persist)
            return True
        except Exception:
            self._semantic_domain_disabled = True
            return False

    def _has_phoneme_domain(self) -> bool:
        """懒加载音素语义域学习器(失败返回 False 并禁用,不阻断推理)。

        音素语义域：从音素共现统计语音语义簇（「听」维度），
        与字形语义域平行。多模态共现「音+形」的落点。
        """
        if getattr(self, "_phoneme_domain", None) is not None:
            return True
        if getattr(self, "_phoneme_domain_disabled", False):
            return False
        try:
            from services.brain.phoneme_domain import PhonemeDomain
            persist = os.path.join(
                os.path.dirname(self.save_path), "phoneme_domain.json")
            self._phoneme_domain = PhonemeDomain(self, persist)
            return True
        except Exception:
            self._phoneme_domain_disabled = True
            return False

    def _has_composition(self) -> bool:
        """懒加载组合生成器(失败返回 False 并禁用,不阻断推理)。

        组合生成在 _attach_lexeme_reply 的降级路径作为兜底——
        当 SNN 未学会语块、预置候选无法产出文本时，用字根按字源
        结构组合出可解释表达(用户方案「字根组合生成」)。
        既有预置候选优先，只在兜底时启用 → 零回归。
        """
        if getattr(self, "_composition", None) is not None:
            return True
        if getattr(self, "_composition_disabled", False):
            return False
        try:
            from services.brain.composition import CompositionGenerator
            comp = CompositionGenerator(ety=self.lexeme.ety
                                         if self.lexeme is not None else None)
            comp.load_roots()
            self._composition = comp
            return True
        except Exception:
            self._composition_disabled = True
            return False

    # ── 连续调制通道(v4) ─────────────────────────────────────
    def _has_edges(self, source: int) -> bool:
        """判断神经元是否已有出边(SNN 内部用 out_edges 邻接表)。"""
        out_edges = getattr(self.snn, "out_edges", None)
        if out_edges is None:
            return False
        return len(out_edges.get(source, ())) > 0

    def _ensure_continuous_channels(self) -> None:
        """确保连续调制通道神经元存在并建立探索连接。

        200 = magnitude(数值大小连续强度)
        201 = urgency_cont(紧急度连续强度)

        与档位槽(12/13/14、11)并存:档位槽保持二值激活,
        继续作为隐藏层 AND 门(阈值 1.5)的条件;
        连续通道承载"具体多大/多急",靠 STDP 学权重。
        """
        # 连续通道本身无出边(输入神经元),保证存在
        _dirty = False
        for nid in (_MAG_NEURON, _URGENCY_CONT_NEURON):
            if nid >= self.snn.num_neurons:
                _dirty = True
            self._ensure_dynamic_neuron(nid, NeuronType.INPUT)

        # 中继子网:隔离既有 AND 门,靠 STDP/反馈学习收敛
        for i in range(_RELAY_COUNT):
            rid = _RELAY_START + i
            if rid >= self.snn.num_neurons:
                _dirty = True
            self._ensure_dynamic_neuron(rid, NeuronType.EXCITATORY)
            if len(self.snn.out_edges.get(rid, ())) == 0:
                # 中继 → 既有隐藏层(弱调制,不触发 AND 门)
                for hid in self.relay_hidden_targets:
                    if hid < self.snn.num_neurons:
                        self.snn.connect(rid, hid, weight=_RELAY_OUT_WEIGHT, step=1)
                        # 不连输出层:避免 _decode_output 把中继分数计入所有输出
                # 破坏竞争比较(12 场景硬约束)。中继只调制隐藏层膜电位。
                # 设定中继阈值
                self.snn.neurons[rid].threshold = _RELAY_THRESHOLD
                _dirty = True

        # 连续通道 → 各自专属中继层。
        # 饱和控制:注入强度 × 权重 ≤ 中继阈值,膜电位随强度线性变化。
        # 200(magnitude) 与 201(urgency_cont) 连到不相交的中继子集,
        # 否则 201(urgency 普遍非零)会淹没 200 的连续差异--
        # 这正是"300 与 900 元同膜电位"的饱和失真根因。
        _chan_to_relay = {
            _MAG_NEURON: range(_RELAY_START, _RELAY_START + 3),
            _URGENCY_CONT_NEURON: range(_RELAY_START + 3, _RELAY_START + _RELAY_COUNT),
        }
        for nid, relay_ids in _chan_to_relay.items():
            if len(self.snn.out_edges.get(nid, ())) == 0:
                targets = [self.snn.neurons[rid].id for rid in relay_ids]
                for rid in targets:
                    self.snn.connect(nid, rid, weight=_RELAY_IN_WEIGHT, step=1)
                _dirty = True
                logger.info(
                    f"snn_region: continuous channel {nid} → relay {targets} "
                    f"(w={_RELAY_IN_WEIGHT}, sub-threshold modulation)"
                )

        # 速率编码:中继阈值放低到 0.95(原来 1.2),
        # 让大额/高紧急度的连续强度真正触发中继放电。
        # 中继放电 → 选择性加强 escalate 隐藏层 → 影响决策。
        # 持续注入(sustain_weights)是关键:感觉输入持续存在,
        # 一次性注入会在传播后衰减,永远到不了阈值。
        self._relay_threshold_applied = True
        # 2026-12-26：原来无条件落盘，而这个函数在 reason() 主路径上每轮
        # 都被 _continuous_weights 调用 → 每轮推理写一次 32MB JSON（~2.9s），
        # coordinator 的 800ms 预算必然超时。改为只有真正新建了神经元/连接
        # 时才写盘（首次构建时写一次，之后纯内存幂等）。
        if _dirty:
            self._auto_save()

    def _apply_concept_wta(self) -> None:
        """概念区相互 WTA（2026-12-21，概念区全响应根因修复）。

        用户 2026-12-21 17:33：手工构造 WTA。概念区 220-271 内部稠密
        广播连接（240-255 每对 +1.5）使任何输入激活全部概念节点（全响应，
        Jaccard 0.98）。相互 WTA：概念区内每对节点改为相互抑制（-w），
        让注入差异（spatial_bin 连不同概念，权重 0.35-0.55）产生空间选择性。

        实测（探针 w=1.8）：概念区 Jaccard 0.9814→0.4275，隐藏层 0.9769→
        0.6397，数字激活子集不同（0: 9 个，7: 16 个）。

        幂等：_concept_wta_applied 防止重复应用。仅作用于概念区内每对节点，
        不改节点入边（spatial_bin 注入不变），不改输出层映射。
        """
        if self._concept_wta_applied:
            return
        snn = self.snn
        lo, hi = self._concept_wta_lo, self._concept_wta_hi
        w = self._concept_wta_weight
        changed = 0
        for a in range(lo, hi):
            if a >= len(snn.neurons):
                continue
            e_a = snn.out_edges.get(a, {})
            for b in range(lo, hi):
                if a == b or b >= len(snn.neurons):
                    continue
                conn = e_a.get(b)
                if conn is None:
                    snn.connect(a, b, weight=-w, step=1)
                    changed += 1
                elif conn.weight > 0:
                    # 广播正权重 → 相互抑制（WTA 取代兴奋广播）
                    conn.weight = -w
                    changed += 1
        self._concept_wta_applied = True
        logger.info("snn_region: concept WTA applied (w=%s, %d edges in [%d,%d))", w, changed, lo, hi)

    def _learn_relay_targets(self, t: int) -> None:
        """筛选规则可学（阶段3）：按隐藏层活动度演化中继→隐藏层目标集。

        用户 2026-12-20 架构提议：注意力筛选规则本身可学。
        _RELAY_HIDDEN_TARGETS 硬编码（17/18/20/21/26）→ 实例可学 self.relay_hidden_targets。

        关键约束（MEMORY）：无差别撒网 16-21 破坏 12/12（实测 8/12），
        选择性投射保持 12/12。故演化必须：
        1. 从种子出发（初始 = 17/18/20/21/26）
        2. 每次限幅（最多增/减 1 个目标）
        3. 速率极低（relay_learn_rate=0.01）

        机制：中继放电后跟踪隐藏层活动度 EMA。
        - 活动度高的隐藏层 → 强化（权重增强，纳入筛选）
        - 活动度低的隐藏层 → 削弱（权重降低，但不下限，保留核心投射）
        - 允许在高活动非种子隐藏层新增连接（生长，限幅）

        默认关闭（relay_learn_enable=False，BRAIN_RELAY_LEARN=1 启用），不改变现有行为。
        """
        if not self.relay_learn_enable:
            return
        if t - self._relay_last_learn < self.relay_learn_interval:
            return
        self._relay_last_learn = t

        # 中继神经元（210-215 感觉中继 + 230+ 概念中继）
        relay_ids = list(range(_RELAY_START, _RELAY_START + _RELAY_COUNT))
        # 概念中继（2026-12-29 A 修复）：只遍历真实中继集合，不再扫
        # [230, num_neurons) 整个区间（那会把 4 万多个无关神经元当中继）。
        relay_ids += [r for r in self._concept_relay_ids if r < self.snn.num_neurons]

        # 1. 更新隐藏层活动度 EMA（基于中继近期放电）
        #    只追踪 16-27（既有隐藏层核心带）
        for rid in relay_ids:
            if rid >= self.snn.num_neurons:
                continue
            # 中继近期放电（last_fire_time 接近当前时间步）→ 相关隐藏层
            # fire_count 是累计值不可用，须用 last_fire_time 判近期
            relay_recent = (
                self.snn.neurons[rid].last_fire_time
                >= self.snn.time - self.relay_learn_interval
            )
            for hid in self.snn.out_edges.get(rid, {}):
                if hid < 16 or hid >= self.snn.num_neurons:
                    continue
                act = self._relay_hidden_activity.get(hid, 0.0)
                if relay_recent:
                    self._relay_hidden_activity[hid] = act + self.relay_learn_rate
                else:
                    self._relay_hidden_activity[hid] = act * 0.99  # 衰减

        # 2. 演化目标集：活动度高的纳入，低的削弱（限幅）
        #    计算每个候选隐藏层的平均活动度
        candidates = [
            hid for hid in range(16, 28)
            if hid < self.snn.num_neurons
        ]
        if not candidates:
            return
        avg_act = {
            hid: self._relay_hidden_activity.get(hid, 0.0)
            for hid in candidates
        }
        # 高活动非种子层 → 尝试纳入
        sorted_cands = sorted(avg_act.items(), key=lambda x: -x[1])
        changed = False
        for hid, act in sorted_cands:
            if hid not in self.relay_hidden_targets:
                if len(self.relay_hidden_targets) < self.relay_learn_max_targets \
                        and act > 0.05:
                    # 新增连接（限幅：每次最多 1 个新目标）
                    self.relay_hidden_targets.append(hid)
                    for rid in relay_ids:
                        if rid < self.snn.num_neurons \
                                and len(self.snn.out_edges.get(rid, ())) > 0:
                            # 只补到已有出边的中继（新连接低权重）
                            if hid not in self.snn.out_edges.get(rid, {}):
                                self.snn.connect(rid, hid, weight=0.05, step=1)
                    changed = True
                    break
        # 低活动种子层 → 尝试排除（但保留下限，防破坏核心投射）
        for hid in list(self.relay_hidden_targets):
            if hid not in avg_act:
                continue
            if avg_act[hid] < self.relay_learn_min_weight \
                    and len(self.relay_hidden_targets) > len(_RELAY_HIDDEN_TARGETS):
                # 只排除种子之外的（种子 5 个永不排除，保 12/12）
                if hid not in _RELAY_HIDDEN_TARGETS:
                    self.relay_hidden_targets.remove(hid)
                    changed = True
                    break
        if changed:
            logger.info(
                f"snn_region: relay targets evolved -> {self.relay_hidden_targets}")

    def _ensure_sentience_channels(self) -> None:
        """确保感受认知输入神经元存在并建立中继子网。

        方向B（底层认知）：sentience 6 维连续感受（threat/safety/interest/
        confusion/urgency/familiarity）作为主 SNN 的认知输入（202-207），
        经独立中继（216-221）连输出层（不连隐藏层，不破坏 AND 门）。
        感受→决策靠 STDP/反馈学习收敛，非人工语义映射。
        """
        # 2026-12-26：原来末尾无条件 _auto_save()，而这个函数在 reason() 主路径
        # 上每轮都被 _continuous_weights 调用 → 每轮写一次 32MB JSON（实测 5.4s，
        # 是 coordinator 800ms 预算超时的第二个根因，第一个是 _ensure_concept_channel）。
        _dirty = False
        for i, dim in enumerate(_SENTIENCE_DIM_ORDER):
            nid = _SENTIENCE_BASE + i
            if nid >= self.snn.num_neurons:
                _dirty = True
            self._ensure_dynamic_neuron(nid, NeuronType.INPUT)
            rid = _SENTIENCE_RELAY_BASE + i
            if rid >= self.snn.num_neurons:
                _dirty = True
            self._ensure_dynamic_neuron(rid, NeuronType.EXCITATORY)
            if len(self.snn.out_edges.get(rid, ())) == 0:
                # 受体分化（Phase 4）：同一调质信号对不同输出边产生分化效应。
                # 促进维（threat/urgency——驱动 escalate）→ d1 受体；
                # 抑制维（safety/familiarity——驱动批准）→ d2 受体。
                # 默认因子 1.0（零行为变化），受控激活后才产生分化。
                rec = "none"
                if dim in ("threat", "urgency"):
                    rec = "d1"
                elif dim in ("safety", "familiarity"):
                    rec = "d2"
                for out_nid in _SENTIENCE_RELAY_OUT_TARGETS:
                    if out_nid < self.snn.num_neurons:
                        self.snn.connect(rid, out_nid, weight=_SENTIENCE_RELAY_OUT_WEIGHT, step=1,
                                         receptor_type=rec)
                self.snn.neurons[rid].threshold = _SENTIENCE_RELAY_THRESHOLD
                _dirty = True
            if len(self.snn.out_edges.get(nid, ())) == 0:
                self.snn.connect(nid, rid, weight=_SENTIENCE_RELAY_IN_WEIGHT, step=1)
                _dirty = True
        if _dirty:
            self._auto_save()

    def _continuous_weights(self, signal: NeuralSignal) -> Dict[int, float]:
        """提取连续强度调制(v4 核心:去硬编码分档)。

        返回 {neuron_id: 强度},强度按信号语义归一化:
        - magnitude: 对数缩放,1000 → ~0.23,10000 → ~0.40,
          100000 → ~0.57,200000+ → 1.0(饱和)
        - urgency_cont: 原始 urgency/100

        强度 > 2.0 时乘以 scale,因为输入神经元阈值默认 0.5,
        需要足够膜电位才能激活下游。
        """
        self._ensure_continuous_channels()
        w: Dict[int, float] = {}

        payload = signal.payload or {}
        amount = payload.get("amount")
        if amount is None:
            amount = payload.get("price") or payload.get("value") or payload.get("total")
        if isinstance(amount, (int, float)) and amount >= 0:
            mag = _normalize_magnitude(float(amount))
            if mag > 0.0:
                # 强度映射到 1.0-3.0,保证能越过隐藏层阈值
                w[_MAG_NEURON] = 1.0 + mag * 2.0

        urg = max(0.0, min(100.0, float(signal.urgency or 0)))
        if urg > 0.0:
            w[_URGENCY_CONT_NEURON] = 1.0 + (urg / 100.0) * 2.0

        # 概念向量连续通道：概念直接驱动主 SNN 决策
        # 两层机制：
        #   1. 硬映射（方向3，可学习权重）：escalation/danger/urgency→urg 通道、
        #      approval→mag 通道（兼容 12 eval 的档位决策语义）
        #   2. 通用认知通道（新增）：**任意概念**（含开放集新概念）动态注册
        #      为概念输入神经元（220+），经独立概念中继子网接入隐藏层，
        #      概念→决策连接靠 STDP/反馈学习收敛，不硬编码语义映射。
        cv = (signal.payload or {}).get("_concept_vector")
        if isinstance(cv, dict) and cv:
            # 方向3：概念→通道权重可学习（默认 = 旧固定系数）
            cdw = self._stats.get("concept_decision_weights") or {}
            # 升级/危险/紧急概念 → urgency 通道增强
            boost_urg = (
                cv.get("escalation", 0) * cdw.get("escalation", {}).get("urg", 0.6)
                + cv.get("danger", 0) * cdw.get("danger", {}).get("urg", 0.5)
                + cv.get("urgency", 0) * cdw.get("urgency", {}).get("urg", 0.5)
            )
            if boost_urg > 0.05:
                w[_URGENCY_CONT_NEURON] = w.get(_URGENCY_CONT_NEURON, 1.0) + boost_urg * 1.5
            # 审批概念 → mag 通道增强（approve 倾向）
            boost_appr = cv.get("approval", 0) * cdw.get("approval", {}).get("mag", 0.4)
            if boost_appr > 0.05:
                w[_MAG_NEURON] = w.get(_MAG_NEURON, 1.0) + boost_appr * 1.0

            # 通用认知通道：任意激活概念（含开放集新概念）→ 概念输入神经元
            for concept_name, act in cv.items():
                if not concept_name or not isinstance(concept_name, str):
                    continue
                act = float(act or 0)
                if act <= 0.05:
                    continue
                cnid = self._ensure_concept_channel(concept_name)
                if cnid is not None:
                    # 概念激活强度映射到 1.0-3.0（越过隐藏层阈值，但走独立中继不污染 AND 门）
                    w[cnid] = max(w.get(cnid, 0.0), 1.0 + act * 2.0)

        # 感受认知接入（方向B：底层认知）
        # sentience 6 维连续感受（threat/safety/interest/confusion/urgency/familiarity）
        # 作为主 SNN 的认知输入，决策由认知表征涌现而非人工 type/金额分档。
        sent = (signal.payload or {}).get("_sentience")
        if isinstance(sent, dict) and sent:
            self._ensure_sentience_channels()
            for i, dim in enumerate(_SENTIENCE_DIM_ORDER):
                val = sent.get(dim)
                if isinstance(val, (int, float)) and val > 0.05:
                    nid = _SENTIENCE_BASE + i
                    # 感受强度映射到 1.0-3.0（越过中继阈值，驱动输出竞争）
                    w[nid] = max(w.get(nid, 0.0), 1.0 + float(val) * 2.0)

        return w

    def _ensure_dynamic_input_slot(self, sig_type: str) -> Optional[int]:
        """确保信号类型有动态输入槽,并确保神经元 + 探索连接存在。

        新类型有新槽(区别于旧 hash 分桶挤占旧槽):
        1. 注册新类型 → 分配新的输入神经元 ID(≥40)
        2. 确保神经元存在于 SNN(add_neuron 自动扩展 num_neurons)
        3. 建立探索连接(弱随机连接到兴奋性隐藏神经元)
        4. 靠 STDP/强化学习自然收敛
        """
        try:
            nid = self.input_registry.get(sig_type)
            if nid is None:
                nid = self.input_registry.register(sig_type)
                # 确保神经元存在(add_neuron 自动扩展 num_neurons)
                self._ensure_dynamic_neuron(nid)
                # 建立探索连接
                self._connect_dynamic_exploration(nid)
                # 立即持久化:动态神经元 + 探索连接不丢失(reason 不调 _auto_save)
                self._auto_save()
            return nid
        except Exception as e:
            logger.warning(f"snn_region: dynamic input slot failed for '{sig_type}': {e}")
            return None

    def _ensure_dynamic_neuron(self, nid: int, ntype: Optional[NeuronType] = None):
        """确保神经元存在且类型正确(默认 INPUT,可指定)。"""
        ntype = ntype or NeuronType.INPUT
        if nid >= self.snn.num_neurons:
            self.snn.add_neuron(nid, ntype, threshold=0.5)
        else:
            n = self.snn.neurons[nid]
            if n.neuron_type != ntype:
                n.neuron_type = ntype
                n.threshold = 0.5

    def _ensure_v1_layer(self) -> bool:
        """构造 V1 视觉层（784 神经元）+ V2 空间概念层（52 神经元）。

        路径A（2026-12-21）：V1 样视网膜拓扑，DoG 边缘响应编码空间位置。
        V1 神经元 ID 从 _V1_BASE（5000）起，必须超出 num_neurons（生产 4861）
        否则 _ensure_dynamic_neuron 不新建而覆盖现有连接（2000-3051 已占用）。

        V1 → V2 局部连接：每 _V1_V2_STRIDE 个 V1 位置映射 1 个 V2（邻域±1）。
        V2 是空间概念层，独立于业务概念区（220-271，保持语义驱动）。

        默认关闭（BRAIN_V1_LAYER=1 启用），不改变现有行为。
        """
        if not self._v1_enable:
            return False
        snn = self.snn
        # V1/V2 神经元可能已存在于生产网络（num_neurons 已超 nid，如 9212）
        # ——必须强制设置阈值/类型，不能只新建（否则保留默认 threshold=1.0/
        # type=None，V1 层是死代码，注入不放电）。ZZCC7 2026-12-22 实测修复。
        for pos in range(_V1_GRID * _V1_GRID):
            nid = _V1_BASE + pos
            if nid >= snn.num_neurons:
                snn.add_neuron(nid, NeuronType.EXCITATORY, threshold=_V1_THRESHOLD)
            else:
                n = snn.neurons[nid]
                n.threshold = _V1_THRESHOLD
                n.neuron_type = NeuronType.EXCITATORY
        for v2 in range(_V2_N):
            nid = _V2_BASE + v2
            if nid >= snn.num_neurons:
                snn.add_neuron(nid, NeuronType.EXCITATORY, threshold=_V2_THRESHOLD)
            else:
                n = snn.neurons[nid]
                n.threshold = _V2_THRESHOLD
                n.neuron_type = NeuronType.EXCITATORY
        # V1→V2 连接：一维行索引（_V1_V2_STRIDE）或二维拓扑（行列量化）。
        # ZZCC8 方向A：一维 `pos//15` 只编码 V1 行坐标，列坐标丢失（row 0-9
        # → v2 0-16 单调，col 0-27 仅贡献 2-3 个 v2），致 V2 区分度从 V1 的
        # 0.14 退化到 0.54。二维拓扑按行列独立量化到 7×8 网格，邻域±1 保持
        # 空间连续性。默认关闭（BRAIN_V2_2D_TOPO=1 启用），零回归。
        # 二维拓扑启用时清除存档中残留的一维 V1→V2 边。
        # snn.connect 是覆盖式（同 src→tgt 覆盖），但一维 `v2=(v2_main+dv)%_V2_N`
        # 与二维 `v2=r2*_V2_COLS+c2` 的目标集合不同——二维只叠加新边（0,1,8），
        # 旧边（如 51）仍残留，致连接变成"一维+二维混合"（实测 V1[0]→[0,1,8,51]）。
        # ZZCC8 方向A：实测叠加后 Jaccard 不改善（两档均 0.5468），必须清除。
        if _V2_2D_TOPO:
            for src in range(_V1_BASE, _V1_BASE + _V1_GRID * _V1_GRID):
                if src in snn.out_edges:
                    dead = [t for t in snn.out_edges[src]
                            if _V2_BASE <= t < _V2_BASE + _V2_N]
                    for t in dead:
                        snn.disconnect(src, t)
        for pos in range(_V1_GRID * _V1_GRID):
            v1 = _V1_BASE + pos
            if _V2_2D_TOPO:
                row = pos // _V1_GRID
                col = pos % _V1_GRID
                gr = min((row * _V2_ROWS) // _V1_GRID, _V2_ROWS - 1)
                gc = min((col * _V2_COLS) // _V1_GRID, _V2_COLS - 1)
                for dgr, dgc in ((-1, 0), (0, 0), (1, 0), (0, -1), (0, 1)):
                    r2 = max(0, min(_V2_ROWS - 1, gr + dgr))
                    c2 = max(0, min(_V2_COLS - 1, gc + dgc))
                    v2_main = r2 * _V2_COLS + c2
                    if v2_main >= _V2_N:
                        continue
                    tgt = _V2_BASE + v2_main
                    if tgt < snn.num_neurons:
                        center = (dgr == 0 and dgc == 0)
                        w = _V2_CENTER_W if center else _V2_NEIGHBOR_W
                        snn.connect(v1, tgt, weight=w, step=1)
            else:
                v2_main = (pos // _V1_V2_STRIDE) % _V2_N
                for dv in (-1, 0, 1):
                    v2 = (v2_main + dv) % _V2_N
                    tgt = _V2_BASE + v2
                    if tgt < snn.num_neurons:
                        w = _V2_CENTER_W if dv == 0 else _V2_NEIGHBOR_W
                        snn.connect(v1, tgt, weight=w, step=1)
        # ── V2→隐藏层连接（ZZCC8 方向2）──────
        # V2 激活调制隐藏层 16-27（输出层直接驱动源），让空间概念参与
        # 决策归纳。V2 v2 → 隐藏层 h = 16 + (v2 % 12)，权重 0.8（亚阈值，
        # 低阈值隐藏层 22-25 被 V2 激活推动，高阈值 19/27 需多 V2 汇聚）。
        # 默认关闭（BRAIN_V2_TO_HIDDEN=1 启用），零回归。
        if _V2_TO_HIDDEN:
            for v2 in range(_V2_N):
                src = _V2_BASE + v2
                if src >= snn.num_neurons:
                    continue
                h = _V2_HIDDEN_BASE + (v2 % _V2_HIDDEN_N)
                if h < snn.num_neurons:
                    snn.connect(src, h, weight=_V2_HIDDEN_W, step=1)
        # ── V2→输出层空间分块直连（ZZCC8 候选1：修复输出层空间撞缩）──────
        # 隐藏层 `v2 % 12` 折叠使 V2 空间信息丢失（隐藏层饱和 12/12 全放电，
        # 输出层 11 类同一模式）。V2 按网格行块切 _V2_OUT_N 组分别连输出层，
        # 每个输出神经元只接收自己空间块的 V2 激活——空间差异直达决策层。
        # 同时补 o=33 孤岛（生产实测 o=33 净输入 -0.3，无隐藏层入边永不放电）。
        if _V2_TO_OUTPUT:
            # 二维网格（7×8=56，末 4 个 v2 索引不存在）按行块分组
            v2_row = {}
            for r2 in range(_V2_ROWS):
                for c2 in range(_V2_COLS):
                    idx = r2 * _V2_COLS + c2
                    if idx < _V2_N:
                        # 7 行均分到 6 组：0-1→行块0，2-3→1，4-5→2，6→3，7→4，8→5
                        # 用均分保证每组权重均衡
                        blk = min(r2 * _V2_OUT_N // _V2_ROWS, _V2_OUT_N - 1)
                        v2_row[idx] = blk
            for v2 in range(_V2_N):
                src = _V2_BASE + v2
                if src >= snn.num_neurons:
                    continue
                out_nid = _V2_OUT_BASE + v2_row.get(v2, 0)
                if out_nid < snn.num_neurons:
                    snn.connect(src, out_nid, weight=_V2_OUTPUT_W, step=1)
        return True

    def _v1_dog_response(self, img, sigma: float = _V1_DOG_SIGMA):
        """DoG 中心-环绕边缘响应（连续值，0-1 归一化）。

        参照生物 V1 感受野：高斯差分检测边缘/对比。
        输入 img：灰度数组（任意尺寸，常用 28×28）。返回同尺寸归一化边缘响应。

        ZZCC8 候选4：numpy 实现（生产容器无 scipy，原实现 return 零矩阵导致
        DoG 稀疏注入在生产失效）。scipy 可用时走 scipy（更快），否则 numpy
        高斯核 + 边界 reflect 卷积，两者数值一致（实测 DVS 判别力方法B > 方法A）。
        """
        import numpy as _np
        img = _np.asarray(img, dtype=float)
        r = None
        try:
            from scipy import ndimage as _ndi
            r = (_ndi.gaussian_filter(img, sigma)
                 - _ndi.gaussian_filter(img, sigma * 1.6))
        except ImportError:
            r = self._dog_filter_numpy(img, sigma)
        r = _np.abs(r)
        mx = float(r.max())
        if mx < 1e-9:
            return r
        return r / mx

    @staticmethod
    def _dog_filter_numpy(img, sigma: float) -> "_np.ndarray":
        """numpy DoG（无 scipy）：高斯差分，边界 reflect 卷积。

        生产容器无 scipy，_v1_dog_response 原实现回退零矩阵（候选4 关键根因）。
        此处纯 numpy 实现等价：gaussian(sigma) - gaussian(sigma*1.6)。
        """
        import numpy as _np
        k_big = sigma * 1.6

        def gauss_1d(sigma_):
            half = 2
            cs = (_np.arange(half * 2 + 1) - half).astype(float)
            g = _np.exp(-(cs ** 2) / (2 * sigma_ ** 2))
            return g / g.sum()

        def conv(a, k):
            kh = k.shape[0] // 2
            p = _np.pad(a, kh, mode="reflect")
            out = _np.zeros_like(a)
            for i in range(k.shape[0]):
                for j in range(k.shape[1]):
                    out += k[i, j] * p[i:i + a.shape[0], j:j + a.shape[1]]
            return out

        g_s = gauss_1d(sigma)
        g_b = gauss_1d(k_big)
        return conv(img, _np.outer(g_s, g_s)) - conv(img, _np.outer(g_b, g_b))

    def _v1_sparse_inject(self, img) -> dict:
        """稀疏 V1 注入：DoG 边缘响应 → top-k% 位置 V1 神经元激活。

        稀疏度是区分度关键（k=2% → 0.5088 vs k=8% → 0.892 vs 基线 0.8952）。
        注入强度亚阈值（_V1_STRENGTH=0.5），保证 V1 不广泛放电。
        返回 {V1_nid: strength}。
        """
        import numpy as _np
        resp = self._v1_dog_response(img)
        flat = resp.flatten()
        if flat.size == 0:
            return {}
        thr = float(_np.percentile(flat, 100 - _V1_SPARSE_K))
        frame: dict = {}
        for pos, val in enumerate(flat):
            if val > thr and val > 0.1:
                frame[_V1_BASE + pos] = float(val) * _V1_STRENGTH
        return frame

    def _register_static_output_slots(self) -> int:
        """登记声明式静态输出槽（整合结构：数字/两位数字字槽 / 模板引导语槽 /
        bind:<X> 输出槽）。

        这些槽由 data/snn_subnets.json 的 neurons 声明创建（固定 nid，不经
        _ensure_dynamic_output_slot 分配），必须登记进 output_registry 才能被
        _decision_for_output / status 识别。只在神经元确实存在
        （nid < num_neurons）时登记——配置未加载（测试 / 影子网）不登记，
        避免污染注册表。返回本次新登记条数。
        """
        n = 0
        try:
            for action, nid in _STATIC_OUTPUT_SLOTS.items():
                if int(nid) >= self.snn.num_neurons:
                    continue
                if self.output_registry.get(action) is not None:
                    continue
                self.output_registry.register_with_nid(action, int(nid))
                n += 1
        except Exception as e:
            logger.warning(f"snn_region: register static output slots failed: {e}")
        return n

    def _seed_lexeme_outputs(self) -> None:
        """初始化语块库：派生字源语块 + 登记意图候选 + 注册输出动作。

        语块作为 SNN 动态输出动作注册（每个语块=一个输出神经元）。
        意图种子语块登记到 LexemeKB，供 _attach_lexeme_reply 降级使用。
        """
        if self.lexeme is None:
            return
        try:
            self.lexeme.derive_from_etymology()
            self.lexeme.seed_intent_lexemes()
            # 整合结构内部词（「结果是」/数字字）：只登记语块（文本查表），
            # 不进 _intent_lexemes → 不会被 _ensure_dynamic_output_slot 建成
            # 动态槽（它们的槽是 snn_subnets.json 声明的静态槽）。
            try:
                self.lexeme.seed_structural_lexemes()
            except Exception as _e_ss:
                logger.debug(f"snn_region: structural lexeme seed failed: {_e_ss}")
            # 预注册意图种子语块为 SNN 输出动作（确保输出神经元存在）
            # 仅意图种子（约14个），不注册字符级语块（127个会爆炸网络规模）
            for intent, lexeme_ids in list(self.lexeme._intent_lexemes.items()):
                for lexeme_id in lexeme_ids:
                    self._ensure_dynamic_output_slot(lexeme_id)
            # 先验引导：意图概念中继 → 语块槽的预训练强连接。
            # 「你好」→ chitchat 概念→中继(238)→ lexeme:你好(100)，
            # 权重与概念预训练一致（_CONCEPT_PRETRAIN_CONN_WEIGHT），
            # 让概念激活时直接驱动正确语块，先于 escalate 隐藏层竞争。
            # 这是先验种子（字源），后续 SNN 在线学习（train_from_lexeme_feedback）微调。
            self._seed_lexeme_concept_connections()
            _n_outputs = sum(
                1 for a in self.output_registry.all_actions()
                if isinstance(a, str) and a.startswith(LEXEME_ACTION_PREFIX)
            )
            logger.info(
                f"snn_region: lexeme outputs seeded "
                f"({_n_outputs} SNN outputs, "
                f"{self.lexeme.count()} lexemes in KB)"
            )
        except Exception as e:
            logger.warning(f"snn_region: lexeme seed failed: {e}")

    def _seed_lexeme_concept_connections(self) -> None:
        """建立意图概念中继 → 语块槽的预训练连接（先验引导）。

        每个意图（如 chitchat）对应一个概念中继神经元（230+）。
        概念中继 → 语块槽（lexeme:你好 等）权重 _CONCEPT_PRETRAIN_CONN_WEIGHT，
        使概念激活时直接驱动正确语块，胜出 escalate 等隐藏层竞争。
        先验种子来自字源，SNN 在线学习（train_from_lexeme_feedback）后续微调。
        """
        if self.lexeme is None:
            return
        try:
            for intent, lexeme_ids in list(self.lexeme._intent_lexemes.items()):
                # 意图名可能是决策名（chat），概念名是 chitchat/hello 等。
                # 用意图名直接找概念（chitchat/hello/danger/approval 等已是概念名）；
                # chat 决策名映射到 chitchat 概念。
                concept_name = intent
                if concept_name == "chat":
                    concept_name = "chitchat"
                elif concept_name in ("approved", "ok"):
                    concept_name = "approval"
                elif concept_name == "reject":
                    concept_name = "rejection"
                elif concept_name == "risk":
                    concept_name = "danger"
                elif concept_name == "urgent":
                    concept_name = "escalation"
                c_nid = self.concept_registry.get(concept_name)
                if c_nid is None:
                    continue
                relay_nid = self._concept_relay_nid(concept_name)
                if relay_nid < 0:
                    continue
                for lexeme_id in lexeme_ids:
                    out_nid = self.output_registry.get(lexeme_id)
                    if out_nid is None:
                        continue
                    # 建/更新概念中继 → 语块槽连接（预训练权重）
                    conn = self.snn.out_edges.get(relay_nid, {}).get(out_nid)
                    if conn is None:
                        self.snn.connect(relay_nid, out_nid,
                                         weight=_CONCEPT_PRETRAIN_CONN_WEIGHT, step=1)
                    elif conn.weight < _CONCEPT_PRETRAIN_CONN_WEIGHT:
                        conn.weight = _CONCEPT_PRETRAIN_CONN_WEIGHT
        except Exception as e:
            logger.warning(f"snn_region: lexeme concept connections failed: {e}")

    def consolidate_lexeme_connections(self, min_weight: float = None) -> dict:
        """固化已学语块连接（EWC 保护），防灾难性遗忘。

        2026-12-05：EWC 固化度 0.207 偏低（readiness joint 阶段），
        已学语块（概念中继→语块槽权重超先验）可能被后续训练/结构
        可塑性覆盖。此处对权重 > 先验的连接直接设 EWC importance = cap，
        让学习乘数 _get_ewc_multiplier ≈ 1/(1+alpha*cap) 极低，冻结覆盖。

        Args:
            min_weight: 固化的最小权重阈值（默认 _CONCEPT_PRETRAIN_CONN_WEIGHT，
                只固化已学习超先验的连接；传 None 用默认）

        Returns:
            固化统计 {intent, relay, slot, weight, importance}
        """
        if self.lexeme is None or not hasattr(self.snn, "_ewc_importance"):
            return {"ok": False, "reason": "lexeme disabled or no ewc"}
        threshold = min_weight if min_weight is not None else _CONCEPT_PRETRAIN_CONN_WEIGHT
        cap = float(getattr(self.snn, "ewc_importance_cap", 10.0))
        consolidated = []
        for intent, lexeme_ids in list(self.lexeme._intent_lexemes.items()):
            concept_name = intent
            if concept_name == "chat":
                concept_name = "chitchat"
            elif concept_name in ("approved", "ok"):
                concept_name = "approval"
            elif concept_name == "reject":
                concept_name = "rejection"
            elif concept_name == "risk":
                concept_name = "danger"
            elif concept_name == "urgent":
                concept_name = "escalation"
            c_nid = self.concept_registry.get(concept_name)
            if c_nid is None:
                continue
            relay_nid = self._concept_relay_nid(concept_name)
            if relay_nid < 0:
                continue
            for lexeme_id in lexeme_ids:
                out_nid = self.output_registry.get(lexeme_id)
                if out_nid is None:
                    continue
                conn = self.snn.out_edges.get(relay_nid, {}).get(out_nid)
                if conn is None or conn.weight < threshold:
                    continue
                key = (relay_nid, out_nid)
                self.snn._ewc_importance[key] = max(
                    self.snn._ewc_importance.get(key, 0.0), cap
                )
                consolidated.append({
                    "intent": intent,
                    "relay": relay_nid,
                    "slot": out_nid,
                    "weight": round(conn.weight, 3),
                    "importance": cap,
                })
        if consolidated:
            logger.info(
                f"snn_region: consolidated {len(consolidated)} lexeme connections "
                f"(EWC importance={cap}, threshold={threshold})"
            )
        return {"ok": True, "consolidated": consolidated, "count": len(consolidated)}

    def _decide_expression_mode(self, outputs: Dict[int, bool],
                               window_fires: Optional[Dict[int, int]] = None) -> str:
        """SNN 自主决定表达方式（发育式：这是 SNN 学会的决策维度）。

        注册 4 个表达模式输出动作槽，SNN 通过放电选择：
          - expr_text   : 只发文字
          - expr_voice  : 只发语音
          - expr_both   : 文字+语音（默认，牙牙学语阶段最自然）
          - expr_silent : 静默（SNN 选择不说话）

        未学会（无放电/无槽）时默认 "both"——SNN 在学会表达方式之前
        自然地同时用文字和语音，这与发育式架构一致（先广泛探索）。

        Returns: "text" | "voice" | "both" | "silent"
        """
        try:
            fired_modes = []
            created_any = False
            for mode in _EXPR_MODE_ORDER:
                slot = _expression_mode_nid(mode)
                if slot is None:
                    continue
                # 幂等确保神经元 + 探索连接（专属槽，不进通用注册器）
                if self._ensure_expression_mode_slot(slot):
                    created_any = True
                # 瞬时放电
                if outputs.get(slot, False):
                    fired_modes.append(mode)
                    continue
                # 窗口放电（推理中间帧放电，最后帧可能已清零）
                if window_fires and slot in window_fires and window_fires[slot] > 0:
                    fired_modes.append(mode)
            if not fired_modes:
                # 未学会表达方式 → 感觉-效应共享表征兜底：
                # 感知 danger 等概念时倾向用共享先验 mode（如 voice）。
                # 无 binding 才默认 both（发育式：先探索，不急于收敛）。
                binding = getattr(self, "_last_expression_binding", None)
                if binding and binding.get("mode") in _EXPR_MODE_ORDER:
                    return binding["mode"]
                return "both"
            # 多个模式放电 → 竞争强度排序（按放电次数多的优先，稳定）
            if len(fired_modes) > 1:
                def _wf(m):
                    if not window_fires:
                        return 0
                    nid = _expression_mode_nid(m)
                    return window_fires.get(nid, 0) if nid is not None else 0
                fired_modes.sort(key=lambda m: -_wf(m))
            # 2026-12-14：新槽创建后一次性持久化（含固定种子探索连接）。
            # 原不保存 → 重启后槽丢失、连接重建，学习无法跨重启累积。
            if created_any:
                self._auto_save()
            return fired_modes[0]
        except Exception as e:
            logger.warning(f"snn_region: decide_expression_mode failed: {e}")
            return "both"

    def _concept_to_expression(self, concepts: Dict[str, float]) -> Dict[str, Any]:
        """感觉-效应共享表征：概念 → 表达槽先验映射。

        生物脑感知-运动连续体：感知和动作共用表征空间。
        看到 danger 自然倾向紧迫表达（高音/短停/语音），感知即倾向行动。

        这是**可学习的先验**——初始用语言语用学依据，长期经训练修正。
        多概念冲突时按优先级（威胁 > 舒缓 > 中性）选择，非简单取强度。

        Args:
            concepts: 激活概念 {name: 强度 0~1}

        Returns:
            表达绑定 {tone, pause, mode, w}，空表示无映射
        """
        if not concepts:
            return {}
        best: Dict[str, Any] = {}
        best_pri = len(_CONCEPT_EXPR_PRIORITY) + 1
        best_w = 0.0
        for cname, strength in concepts.items():
            m = _CONCEPT_TO_EXPRESSION.get(cname)
            if not m:
                continue
            # 优先级小者胜（列表索引小=高优先）；同优先比强度
            pri = _CONCEPT_EXPR_PRIORITY.index(cname) if cname in _CONCEPT_EXPR_PRIORITY else len(_CONCEPT_EXPR_PRIORITY)
            eff_w = m["w"] * max(0.0, min(1.0, strength))
            if pri < best_pri or (pri == best_pri and eff_w > best_w):
                best_pri = pri
                best_w = eff_w
                best = {"tone": m["tone"], "pause": m["pause"],
                        "mode": m["mode"], "w": eff_w}
        return best

    def _acoustic_profile_from_fires(
        self, window_fires: Optional[Dict[int, int]] = None,
        outputs: Optional[Dict[int, bool]] = None,
    ) -> Dict[str, Any]:
        """SNN 放电率 → 声学参数（神经音频流雏形）。

        关键概念：SNN 放电音色槽（1080-1087）/声调槽（1060-1063）时，
        放电频率（window_fires 计数）直接映射到声学参数，而非查固定表。
        这样 SNN 的「表达方式」由它自己的放电决定——不是规则合成器
        读字，而是神经活动驱动声带。

        Returns:
            {
                "f0_base": 基频基准（Hz，音色槽放电率调制）
                "f0_range": (起点, 终点)（声调槽放电映射）
                "timbre": 音色索引 0-7（音色槽放电峰值槽）
                "rate": 语速倍率（放电率）
            }
            无放电证据时返回 None（回退规则表）。
        """
        try:
            # 感觉-效应共享表征兜底：无放电但概念→表达有绑定（感知即倾向表达）
            _binding = getattr(self, "_last_expression_binding", None)
            if not window_fires and not outputs and not _binding:
                return None
            # 合并窗口+瞬时放电（窗口优先，瞬时兜底）
            fires: Dict[int, int] = {}
            if window_fires:
                fires.update(window_fires)
            if outputs:
                for nid, v in outputs.items():
                    if v:
                        fires[nid] = fires.get(nid, 0) + 1
            if not fires:
                # 感觉-效应共享表征兜底：SNN 未学会放电表达槽时，
                # 用概念→表达先验映射（感知即倾向表达）。
                binding = getattr(self, "_last_expression_binding", None)
                if binding:
                    _tone = binding.get("tone", "yinping")
                    f0r = _EXPR_TONE_F0.get(_tone, (200.0, 200.0))
                    _pause = binding.get("pause", "short")
                    return {
                        "f0_base": round((f0r[0] + f0r[1]) / 2.0, 1),
                        "f0_range": (round(f0r[0], 1), round(f0r[1], 1)),
                        "timbre": None,
                        "timbre_rate": 0.0,
                        "rate": round(binding.get("w", 0.7) * 0.5 + 0.8, 2),
                        "gap_ms": float(_EXPR_PAUSE_MS.get(_pause, _EXPR_PAUSE_DEFAULT_MS)),
                        "pause_rate": round(binding.get("w", 0.7), 2),
                        "shared_rep": True,
                    }
                return None

            # 音色槽：优先**表达侧**（2948-2955，SNN 自己选音色），
            # 回退感知侧（1080-1087，音频 MFCC 注入）。
            # 关键（2026-12-15）：感知侧音色槽是输入，纯文本推理永不放电 →
            # timbre 恒 None。表达侧槽让 SNN 的放电直接决定输出音色。
            timbre_fires = [(nid, c) for nid, c in fires.items()
                            if _is_expression_timbre_zone(nid)]
            if not timbre_fires:
                timbre_fires = [(nid, c) for nid, c in fires.items()
                                if 1080 <= nid <= 1087]
            timbre_idx = None
            timbre_rate = 0.0
            if timbre_fires:
                # 竞争决胜：放电次数为主，入边权重和为辅（训练强化过的
                # 槽在平局时胜出——发育式竞争收敛，不靠低 ID 默认）。
                def _timbre_key(item):
                    _nid, _cnt = item
                    _w = sum(c.weight for c in self.snn.out_edges.get(_nid, {}).values())
                    return (_cnt, _w)
                _tb_nid = max(timbre_fires, key=_timbre_key)[0]
                if _is_expression_timbre_zone(_tb_nid):
                    timbre_idx = _tb_nid - _EXPR_TIMBRE_BASE
                else:
                    timbre_idx = _tb_nid - 1080
                timbre_rate = max(timbre_fires, key=lambda x: x[1])[1]

            # 声调槽：优先**表达侧**（2944-2947，SNN 自己选调），
            # 回退感知侧（1060-1063，音频输入注入）。
            # 关键（2026-12-15）：感知侧槽是输入，纯文本推理永不放电 →
            # profile 恒默认（神经音频流空转根因）。表达侧槽让 SNN 的
            # 放电直接决定输出声调。
            tone_fires = [(nid, c) for nid, c in fires.items()
                          if _EXPR_TONE_BASE <= nid < _EXPR_TONE_BASE + 4]
            _tone_src = "expression"
            if not tone_fires:
                tone_fires = [(nid, c) for nid, c in fires.items()
                              if 1060 <= nid <= 1063]
                _tone_src = "perception"
            f0_base = 200.0
            f0_range = (200.0, 200.0)
            tone_rate = 0.0
            if tone_fires:
                def _tone_key(item):
                    _nid, _cnt = item
                    _w = sum(c.weight for c in self.snn.out_edges.get(_nid, {}).values())
                    return (_cnt, _w)
                tone_nid, tone_rate = max(tone_fires, key=_tone_key)
                if _tone_src == "expression":
                    # 表达侧：按槽位映射（2944-2947 对应 _EXPR_TONE_ORDER）
                    _idx = tone_nid - _EXPR_TONE_BASE
                    _tone_name = _EXPR_TONE_ORDER[_idx] if 0 <= _idx < 4 else "yinping"
                    f0_range = _EXPR_TONE_F0.get(_tone_name, (200.0, 200.0))
                else:
                    _tone_f0_map = {
                        1060: (220.0, 220.0),   # 阴平
                        1061: (180.0, 240.0),   # 阳平
                        1062: (180.0, 150.0),   # 上声
                        1063: (240.0, 150.0),   # 去声
                    }
                    f0_range = _tone_f0_map.get(tone_nid, (200.0, 200.0))
                f0_base = (f0_range[0] + f0_range[1]) / 2.0

            # 语速：放电率调制
            total_rate = sum(fires.values()) / max(1, len(fires))
            rate = max(0.5, min(2.0, 0.8 + total_rate * 0.05))

            # 停顿槽：表达侧（2956-2957）→ 音节间隙毫秒（节奏维度）。
            # 感知侧（1092-1093）是输入，纯文本推理不放电 → 恒默认。
            # 表达侧让 SNN 自己决定「说话时停多久」——词界小停/句界长停。
            pause_fires = [(nid, c) for nid, c in fires.items()
                           if _is_expression_pause_zone(nid)]
            pause_ms = _EXPR_PAUSE_DEFAULT_MS
            pause_rate = 0.0
            if pause_fires:
                def _pause_key(item):
                    _nid, _cnt = item
                    _w = sum(c.weight for c in self.snn.out_edges.get(_nid, {}).values())
                    return (_cnt, _w)
                _pnid, pause_rate = max(pause_fires, key=_pause_key)
                _pidx = _pnid - _EXPR_PAUSE_BASE
                _pname = _EXPR_PAUSE_ORDER[_pidx] if 0 <= _pidx < 2 else "short"
                pause_ms = _EXPR_PAUSE_MS.get(_pname, _EXPR_PAUSE_DEFAULT_MS)

            return {
                "f0_base": round(f0_base, 1),
                "f0_range": (round(f0_range[0], 1), round(f0_range[1], 1)),
                "timbre": timbre_idx,
                "timbre_rate": round(timbre_rate, 2),
                "rate": round(rate, 2),
                "gap_ms": round(pause_ms, 1),
                "pause_rate": round(pause_rate, 2),
                "shared_rep": False,
            }
        except Exception as e:
            logger.debug(f"snn_region: acoustic profile failed: {e}")
            return None

    def _fired_lexeme_scores(self, outputs: Dict[int, bool],
                             intent: Optional[str] = None) -> List[Tuple[float, str]]:
        """从放电输出中提取语块动作 ID + 竞争分（按竞争强度降序）。

        all_actions() 返回 {action_name: neuron_id}，键是动作名。
        语块输出神经元也在输出层竞争，这里找出放电的语块。

        intent 过滤：只保留该意图（概念）对应的语块槽。
        语义真相（cv_intent）应决定语块候选——danger 输入不应被
        approval/escalation/query 中继的语块槽劫持（全网络竞争分
        排序会把其他意图语块排前）。传 cv_intent 后只竞争本意图
        语块，保证 SNN 输出与概念意图一致。

        注意：last_fire_time 是历史累积（推理前不 reset，snn.time 持续增长），
        跨推理的放电残留必须排除——用 10 步窗口（与 _decode_output 的 active
        判定一致）只含最近推理的放电，避免上次推理的语块误判为本次放电。
        """
        fired_with_score: List[Tuple[float, str]] = []
        try:
            # 当前推理窗口：最近 10 步内的放电（与 active 判定一致）
            cur_time = getattr(self.snn, "time", 0)
            # 竞争强度排序：概念中继（230+）→语块槽的连接权重×drive 分
            # 短语槽（学习后 2.2）应胜单字槽（1.96），但 all_actions 迭代
            # 顺序是注册序（单字先注册），不排序会取到单字。
            # 这里按 _decode_output 同款 drive 逻辑计算竞争分，降序取最强。
            # intent 过滤：只保留该意图的语块槽（cv_intent 语义真相）。
            intent_lexemes = None
            if intent and self.lexeme is not None:
                intent_lexemes = set(self.lexeme._intent_lexemes.get(intent, []))
            for action, nid in self.output_registry.all_actions().items():
                if not isinstance(action, str) or not action.startswith(LEXEME_ACTION_PREFIX):
                    continue
                # 内部语块槽（「结果是」/数字字）只作整合结构的中间词，不单独
                # 当回复：不进语块竞争（它们由 _record_bind_readout 消费）。
                if action in _INTERNAL_LEXEMES:
                    continue
                # intent 过滤：只保留该意图的语块槽
                if intent_lexemes is not None and action not in intent_lexemes:
                    continue
                fired = outputs.get(nid, False)
                if not fired and nid < len(self.snn.neurons):
                    lft = self.snn.neurons[nid].last_fire_time
                    fired = lft >= 0 and (cur_time - lft) <= 10
                if not fired:
                    continue
                # 竞争强度：概念中继（230+）前驱的驱动分（权重×drive）
                # 关键修复（2026-12-09）：必须只累加**窗口内真正放电**的
                # 概念中继前驱，而非所有 out_edges 里的概念中继边。
                # 旧代码不检查源放电状态 → 未放电的概念中继（如库存 240
                # 在 query 输入时 last_fire_time=-1）也把其→语块边权重
                # 计入 score → 槽 147「我来查查这个」恒得 1.585+2.856=4.441
                # 恒胜槽 119「什么」2.795 → 所有输入回「我来查查这个」。
                score = 0.0
                # 候选前驱：只认真实概念中继（集合成员），不再用 `src_nid >= 230`
                # 区间判据——那会把全网 99.5% 的 nid 当中继（缺陷 B 根因）。
                # 顺带把循环从「遍历 4 万+ 个 out_edges」缩到「几百个中继」。
                _bmax = self._concept_boost_max_id()
                _relay_srcs = [r for r in self._concept_relay_ids
                               if r < len(self.snn.neurons)]
                if _bmax is not None:
                    # 离线扫参兼容：显式上界内的 id 也按中继计（生产不设）
                    _relay_srcs += [
                        r for r in range(_CONCEPT_RELAY_BASE,
                                         min(_bmax + 1, self.snn.num_neurons))
                        if r not in self._concept_relay_ids
                    ]
                for src_nid in _relay_srcs:
                    conn = self.snn.out_edges.get(src_nid, {}).get(nid)
                    if conn is None:
                        continue
                    # 只计窗口内放电的概念中继（与 active 判定一致）
                    _src_lft = self.snn.neurons[src_nid].last_fire_time
                    if not (_src_lft >= 0 and (cur_time - _src_lft) <= 10):
                        continue
                    drive = 2.0 * _CONCEPT_DRIVE_BOOST
                    if conn.weight > _CONCEPT_PRETRAIN_CONN_WEIGHT:
                        drive *= _CONCEPT_LEARNED_DRIVE_BONUS
                    score += conn.weight * drive
                # 习惯化：刚说过的语块降权（读出层等价物，不改边）
                score *= self._recency_penalty(action)
                fired_with_score.append((score, action))
            # 降序：竞争强度最高的语块优先（同分按 action 名稳定排序）
            fired_with_score.sort(key=lambda t: (-t[0], t[1]))
        except Exception:
            pass
        return fired_with_score

    def _fired_lexeme_ids(self, outputs: Dict[int, bool],
                           intent: Optional[str] = None) -> List[str]:
        """兼容旧接口：只要 ID 序列（竞争分见 `_fired_lexeme_scores`）。"""
        return [action for _, action in self._fired_lexeme_scores(outputs, intent)]

    def _lexeme_competition(self, scored: List[Tuple[float, str]]) -> Dict[str, Any]:
        """语块读出竞争：softmax 相对阈值 + margin（侧抑制的读出层等价物）。

        生物对应：输出层多个语块槽同时放电时靠侧抑制形成 winner-take-all；
        读出层用「p1 占比 + 领先幅度 margin」近似，避免把噪声竞争当 utterance。

        阈值从环境变量读（2026-12-29 实测后定的默认值）：
          BRAIN_LEXEME_TEMP      softmax 温度（默认 1.0）
          BRAIN_LEXEME_MIN_PROB  p1 下限（默认 0.5）
          BRAIN_LEXEME_MARGIN    p1-p2 下限（默认 0.2）

        实测（41 次 chat 回复，6 次语块槽放电）：p1/margin 呈双峰——
        单槽放电时 p1=1.00 / margin=1.00（5 次），4 槽同时放电时
        p1=0.18 / margin=0.00（1 次，噪声竞争）。阈值 0.5/0.2 正好把
        噪声竞争挡在门外、放行干净的单槽放电。
        """
        out: Dict[str, Any] = {
            "n": len(scored), "p1": 0.0, "p2": 0.0, "margin": 0.0,
            "entropy": 0.0, "gate": False, "reason": "no_fire",
            "top": None, "top_score": 0.0, "probs": [],
        }
        if not scored:
            return out
        try:
            temp = float(os.environ.get("BRAIN_LEXEME_TEMP", "1.0") or 1.0)
        except Exception:
            temp = 1.0
        if temp <= 0:
            temp = 1.0
        mx = max(s for s, _ in scored)
        exps = [math.exp((s - mx) / temp) for s, _ in scored]
        z = sum(exps) or 1.0
        probs = [e / z for e in exps]
        p1 = probs[0]
        p2 = probs[1] if len(probs) > 1 else 0.0
        ent = -sum(p * math.log(p) for p in probs if p > 0)
        try:
            min_p = float(os.environ.get("BRAIN_LEXEME_MIN_PROB", "0.5") or 0.5)
            margin = float(os.environ.get("BRAIN_LEXEME_MARGIN", "0.2") or 0.2)
        except Exception:
            min_p, margin = 0.5, 0.2
        gate = (p1 >= min_p) and ((p1 - p2) >= margin)
        reason = "ok"
        if p1 < min_p:
            reason = "low_prob"
        elif (p1 - p2) < margin:
            reason = "small_margin"
        out.update({
            "p1": p1, "p2": p2, "margin": p1 - p2, "entropy": ent,
            "gate": gate, "reason": reason,
            "top": scored[0][1], "top_score": scored[0][0],
            "probs": [(a, round(p, 4)) for p, (_, a) in zip(probs, scored)][:4],
        })
        return out

    @staticmethod
    def _hist_bucket(v: float, step: float = 0.1) -> str:
        try:
            k = int(max(0.0, min(0.999999, float(v))) / step)
        except Exception:
            k = 0
        return f"{k * step:.1f}-{(k + 1) * step:.1f}"

    def _record_inner(self, comp: Dict[str, Any], text: Optional[str],
                      src: str) -> None:
        """心声层观测：统计 inner/gate/src 分布，并打一行日志。

        src 区分「SNN 自己诉说的」与「先验补的」：
          snn  = 语块槽放电竞争胜出（SNN 自己的 utterance）
          bit  = 位编码层读出（SNN 位模式）
          seed = 意图种子候选（先验，不是 SNN 说的）
          frag = 位编码字让位给语块（仍属读出层决策）
          compose = 字根组合兜底
        """
        try:
            st = self._stats
            st["inner_calls"] = int(st.get("inner_calls", 0)) + 1
            if comp.get("n"):
                st["inner_fires"] = int(st.get("inner_fires", 0)) + 1
                ph = st.setdefault("inner_p1_hist", {})
                k = self._hist_bucket(comp.get("p1", 0.0))
                ph[k] = ph.get(k, 0) + 1
                mh = st.setdefault("inner_margin_hist", {})
                k2 = self._hist_bucket(comp.get("margin", 0.0))
                mh[k2] = mh.get(k2, 0) + 1
                st["inner_entropy_sum"] = round(
                    float(st.get("inner_entropy_sum", 0.0))
                    + float(comp.get("entropy", 0.0)), 4)
            if comp.get("gate"):
                st["inner_gate_pass"] = int(st.get("inner_gate_pass", 0)) + 1
            elif comp.get("n"):
                r = comp.get("reason") or "reject"
                key = f"inner_gate_reject_{r}"
                st[key] = int(st.get(key, 0)) + 1
            srcc = st.setdefault("inner_src", {})
            srcc[src] = int(srcc.get(src, 0)) + 1
            _inner = ",".join(
                f"{a.split(':', 1)[-1]}:{p:.2f}" for a, p in comp.get("probs", []))
            logger.info(
                "snn: inner=[%s] gate=%s p1=%.2f margin=%.2f src=%s text=%s",
                _inner or "-", "PASS" if comp.get("gate") else
                ("REJECT(%s)" % comp.get("reason")), comp.get("p1", 0.0),
                comp.get("margin", 0.0), src, text or "-")
        except Exception as _e:
            logger.debug("snn: record_inner failed: %s", _e)

    def _lexeme_intent(self, lexeme_id: Optional[str]) -> Optional[str]:
        """反查语块 ID 所属意图（lexeme:同意 → approval）。

        _intent_lexemes 是 {意图: [语块ID,...]}，反查语块 ID 所在意图。
        用于判断 SNN 放电的语块是否与概念意图一致（如 chitchat 语块
        被业务概念输入误放电时，覆盖为业务概念语块）。
        """
        if not lexeme_id or self.lexeme is None:
            return None
        try:
            for intent, ids in self.lexeme._intent_lexemes.items():
                if lexeme_id in ids:
                    return intent
        except Exception:
            pass
        return None

    def _is_speakable_char(self, ch: str) -> bool:
        """位编码单字是否"说得出"：必须是已注册语块（SNN 学过的字素）。

        位编码层的字来自语义域学到的目标字（谢→请、再见→常、审批→销），
        它们只是语义邻近的单字，不是可用的回复。只有已注册语块（字源派生
        的高频字 / LLM 教过的字 / 组合生成的字）才算「能说出口」。
        """
        if not ch or self.lexeme is None:
            return False
        try:
            return self.lexeme.lexeme(f"lexeme:{ch}") is not None
        except Exception:
            return False

    def _recency_penalty(self, lexeme_id: str) -> float:
        """习惯化（2026-12-29）：刚说过的语块降权，避免「你好」刷屏。

        生物对应：重复刺激 → 反应衰减（habituation）。工程上不需要真的改
        突触权重（那会动拓扑/触发视图重建），只在读出竞争里乘一个衰减系数。
        """
        d = getattr(self, "_recent_lexemes", None)
        if not d:
            return 1.0
        last = d.get(lexeme_id)
        if last is None:
            return 1.0
        age = int(getattr(self, "_reply_turn", 0)) - int(last)
        if age <= 2:
            return 0.35
        if age <= 5:
            return 0.7
        return 1.0

    def _note_lexeme_used(self, lexeme_id: str) -> None:
        """记录本轮说出的语块（供 _recency_penalty 使用）。"""
        if not lexeme_id:
            return
        d = getattr(self, "_recent_lexemes", None)
        if d is None:
            d = {}
            self._recent_lexemes = d
        self._reply_turn = int(getattr(self, "_reply_turn", 0)) + 1
        d[lexeme_id] = self._reply_turn

    def _pick_candidate(self, candidates: List[str]) -> str:
        """从候选里挑一个：优先没刚说过的，其次信息量更高的（多字优先）。"""
        def _fresh(cid: str) -> bool:
            return self._recency_penalty(cid) >= 1.0

        def _multi(cid: str) -> bool:
            t = self.lexeme.text_of(cid) if self.lexeme else ""
            return bool(t and len(t) > 1)

        for cid in candidates:
            if _fresh(cid) and _multi(cid):
                return cid
        for cid in candidates:
            if _fresh(cid):
                return cid
        return candidates[0]

    def _attach_bind_reply(self, result: Any, outputs: Dict[int, bool],
                           window_fires: Optional[Dict[int, int]] = None) -> bool:
        """整合输出（2027-01-01 Phase 1+2；2027-01-02 模板泛化 + 10-15）：
        某模板 G 亮 ∧ 数字字槽亮 → 整句 chat_reply。

        「结果是 十二」「一共 八」= 该模板的 R 词槽文本（lexeme:结果是 / lexeme:一共）
        + 数字/两位数字字槽文本，由本窗真正放电的槽拼出（不再由外部格式化）。
        决策名取账本选中的模板（bind:result / bind:sum）；模板表序见
        ``_BIND_TEMPLATES``。
        返回 True 表示已产出整合表达（调用方不再走语块竞争）。
        开关关闭（BRAIN_BIND_RESULT=0）或账本无「G 亮 ∧ 有数字」→ False。
        """
        if not _bind_result_enabled():
            return False
        br = getattr(self, "_last_bind_readout", None)
        if not isinstance(br, dict) or not br.get("text") or not br.get("digit"):
            return False
        text = br.get("text")
        _decision = str(br.get("decision") or _BIND_DECISION_NAME)
        _template = str(br.get("template") or "result")
        if not _is_bit_decision(result.decision):
            result.decision = _decision
        params = {
            "reply_text": text,
            "lexeme_id": None,
            "bind": True,
            "bind_template": _template,
            "bind_digit": br.get("digit"),
            "bind_digit_value": br.get("digit_value"),
            "bind_window": br.get("window"),
            "expression_mode": None,
            "acoustic_profile": None,
        }
        try:
            params["expression_mode"] = self._decide_expression_mode(outputs, window_fires)
            params["acoustic_profile"] = self._acoustic_profile_from_fires(
                window_fires, outputs)
        except Exception:
            pass
        result.actions = list(result.actions or []) + [Action(
            type="chat_reply", reason=text, params=params)]
        try:
            self._stats["bind_replies"] = int(
                self._stats.get("bind_replies", 0) or 0) + 1
        except Exception:
            pass
        return True

    def _attach_lexeme_reply(self, result: Any, outputs: Dict[int, bool],
                              signal: Any = None,
                              window_fires: Optional[Dict[int, int]] = None,
                              low_confidence: bool = False) -> None:
        """把放电语块解码为 chat_reply action（意图→语块→字符）。

        语块放电 = SNN 选中了该语块作为回复。
        文本由字源库组装（带部首/声符字源注释），
        executor 的 _exec_chat_reply 读 action.reason 即可得到回复文本。
        """
        if self.lexeme is None or result is None:
            return
        # 整合输出（BRAIN_BIND_RESULT 默认 on）：G 亮 ∧ 数字字槽亮 → 整句「结果是 八」
        # （网内「结果是」槽 + 数字槽拼出；优先于语块竞争/种子降级）。
        try:
            if self._attach_bind_reply(result, outputs, window_fires):
                return
        except Exception as _eb:
            logger.debug("snn_region: bind reply failed: %s", _eb)
        try:
            # 概念意图（cv）：v2 注入 _concept_vector（approval/danger/chitchat 等）。
            # 语义真相优先——审批500 概念=approval 应回「同意」；
            # 若 SNN 误放电 chitchat 语块（sentience 高激活「你好」），
            # 概念仍应决定意图（业务概念覆盖闲聊语块）。
            # 先算 cv_intent（在 _fired_lexeme_ids 前），用于 intent 过滤：
            # 只竞争当前意图语块（danger 输入不应被 approval 语块劫持）。
            cv = None
            if signal is not None:
                cv = (getattr(signal, "payload", None) or {}).get("_concept_vector")
            cv_intent = None
            if isinstance(cv, dict) and cv:
                # 业务概念优先：urgency/chitchat 是抽象（可多个），
                # escalation/approval/danger/rejection/query/novelty 是
                # 业务动作（应决定语块）。紧急输入 cv={urgency:1, escalation:1}
                # 应选 escalation（业务）而非 urgency（抽象）。
                _BIZ_PRIORITY = ("confused",
                                 "escalation", "approval", "danger",
                                 "rejection",
                                 "query_weather", "query_meeting",
                                 "query_time", "query_status",
                                 "query", "novelty")
                # 标准意图概念白名单：只有这些能作 cv_intent。
                # 业务名词概念（开放集：合同/项目/订单 等）是领域实体非意图——
                # “这个合同要签吗” cv={合同:0.75} 若选合同 → 无语块 → escalate。
                # 白名单外的概念（业务名词/开放集）不作 cv_intent，
                # 回退全网络竞争（query 语块会自然胜出）。
                _INTENT_CONCEPTS = _BIZ_PRIORITY + (
                    "urgency", "chitchat", "hello", "greeting",
                    "approval", "danger", "rejection", "query",
                    "escalation", "novelty", "familiarity", "confused",
                    # 2026-12-29：chitchat 子概念（谢谢/再见）进白名单，
                    # 否则 cv_intent=None 恒落到 chitchat 第一候选「你好」
                    "thanks", "farewell")
                intent_cv = [(k, float(v or 0)) for k, v in cv.items()
                             if k in _INTENT_CONCEPTS]
                if intent_cv:
                    # 业务概念优先，否则取最强意图概念。
                    # 2026-12-09：query 子类型（query_weather 等）优先于通用 query。
                    # 原因：v2 引擎把通用 query 强化到 1.0，子类型仅 0.75，
                    # max(分数) 会选通用 query → 总回「我来查查这个」。
                    # 改为按 _BIZ_PRIORITY 顺序取第一个存在的概念（子类型排最前）。
                    biz = [(k, v) for k, v in intent_cv if k in _BIZ_PRIORITY]
                    if biz:
                        strongest = None
                        for _k in _BIZ_PRIORITY:
                            _v = dict(biz).get(_k)
                            if _v is not None and _v > 0.05:
                                strongest = (_k, _v)
                                break
                        if strongest is None:
                            strongest = max(biz, key=lambda kv: kv[1])
                    else:
                        # 2026-12-29：chitchat 子概念（thanks/farewell/greeting）
                        # 优先于泛化 chitchat。否则「谢谢」的 cv 里 chitchat 强度
                        # 更高 → 恒回「你好」。与上面 query 子类型同一思路。
                        _sub = [kv for kv in intent_cv
                                if kv[0] in ("thanks", "farewell", "greeting")]
                        strongest = max(_sub or intent_cv, key=lambda kv: kv[1])
                    cv_intent = strongest[0]
                # else: cv 只有业务名词（无标准意图）→ cv_intent=None →
                # 回退全网络竞争（_fired_lexeme_ids intent=None）

            # ── 位编码层（A 方案）：SNN 学会「概念→字」时优先表达 ──
            # 位输出放电 → 解码成字作为 chat_reply（SNN 真正的字素输出）。
            # 位输出无放电 → 回退现有语块逻辑（零回归）。
            # 用 window_fires（窗口累积放电）而非瞬时 outputs：位输出放电
            # 发生在推理中间帧，最后一帧 outputs 可能已不含它们（膜电位清零）。
            #
            # 2026-12-29：改为「候选 + 距离」读出（心声层雏形）。
            # 旧实现任意 1 位放电就出字 → 噪声位凑出合法汉字（线上 22% 的
            # chat 回复是单字，其中 泾/峞/晴 等并非已学模式）。现在把
            # 「放到位与已学模式的汉明距离」算出来交给闸门：
            #   dist=0 完全匹配已学模式；dist 越大越像噪声。
            # BRAIN_BITCODE_MAX_DIST 未设置(-1) 时不做门槛，只记分布（测量期）；
            # 设了才按阈值过滤（见 /snn/status 的 bitcode_dist_hist）。
            # 2026-12-29：先把「fired 语块」算出来——多字语块（「你好」）优先于
            # 单字位编码（「好」）。位编码只解一个字，语块是整句；位编码退为
            # 「没有多字语块时才说话」。fired 在此算一次，后面直接复用。
            fired_scored: List[Tuple[float, str]] = []
            try:
                fired_scored = self._fired_lexeme_scores(outputs, cv_intent)
            except Exception:
                fired_scored = []
            _comp = self._lexeme_competition(fired_scored)
            # 最近一次语块竞争的完整结果（p1/p2/margin/entropy/gate/probs）。
            # 不确定度探针（services/brain/uncertainty.py）读它决定要不要调工具；
            # 只读外露，不改任何决策逻辑。
            self._last_lexeme_comp = _comp
            # 2026-12-30：工具通道钩子——语块竞争结果已出 → 探针判「不确定」就入队
            # （只入队，微秒级；查字典/问老师/蒸馏在后台 worker 里跑）。
            try:
                self._maybe_tool_explore(signal)
            except Exception as _e_tl:
                logger.debug("snn: tool explore hook failed: %s", _e_tl)
            fired = [a for _, a in fired_scored]
            _gate_rejected_reason = None
            # 竞争闸门（2026-12-29）：SNN 自己诉说必须过阈值——
            #   p1 >= BRAIN_LEXEME_MIN_PROB 且 (p1 - p2) >= BRAIN_LEXEME_MARGIN
            # 不过闸 = SNN 没有明确要说的话（多槽同时放电、领先幅度小），
            # 不能把噪声竞争当 utterance；清空 fired 退回位编码/种子通路。
            if fired and not _comp["gate"]:
                self._stats["lexeme_gate_reject"] = int(
                    self._stats.get("lexeme_gate_reject", 0)) + 1
                # 方向① B（2026-12-29）：记下拒绝原因，本轮末尾做对比式重训
                _gate_rejected_reason = _comp.get("reason") or "low_prob"
                fired = []
            _intent_conflict = False
            _pre_lex_text = None
            if fired and self.lexeme is not None:
                _pre_lex_text = self.lexeme.text_of(fired[0])
            _prefer_lexeme = bool(_pre_lex_text and len(_pre_lex_text) > 1)

            bit_char = None
            _bit_meta = None
            try:
                if _prefer_lexeme:
                    self._stats["bitcode_yield_lexeme"] = int(
                        self._stats.get("bitcode_yield_lexeme", 0)) + 1
                elif not low_confidence and getattr(self.snn, "bit_groups", None):
                    bit_src = window_fires if window_fires else outputs
                    prefer = getattr(self, "_last_active_domains", None)
                    _cands = _bitcode.decode_candidates(
                        self.snn, bit_src, prefer_order=prefer)
                    if _cands:
                        _top0 = _cands[0]
                        _h = self._stats.setdefault("bitcode_dist_hist", {})
                        _hk = str(_top0["dist"])
                        _h[_hk] = _h.get(_hk, 0) + 1
                        _dh = self._stats.setdefault("bitcode_domain_hist", {})
                        _dk = str(_top0["domain"])
                        _dh[_dk] = _dh.get(_dk, 0) + 1
                        self._stats["bitcode_candidates"] = int(
                            self._stats.get("bitcode_candidates", 0)) + len(_cands)
                        # 闸门（2026-12-29）：位编码单字要说出口，必须同时满足
                        #  ① 与已学模式匹配（dist <= BRAIN_BITCODE_MAX_DIST，默认 0）
                        #  ② 这个字是已注册语块（SNN 真的"学过这个字素"）
                        # 实测（21 次位解码）：19 次 dist=0——放到位忠实地复现了
                        # 该域学到的字，但那个字往往只是语义邻近的单字
                        # （谢→请、再见→常、审批→销、几点→存），不是一句回复。
                        # 所以「像不像学过的」这一关不够，还要「能不能说出口」。
                        _maxd = int(os.environ.get("BRAIN_BITCODE_MAX_DIST", "0") or 0)
                        _n0 = len(_cands)
                        _cands = [c for c in _cands if c["dist"] <= _maxd]
                        if len(_cands) < _n0:
                            self._stats["bitcode_gated_out"] = int(
                                self._stats.get("bitcode_gated_out", 0)) + 1
                        _n1 = len(_cands)
                        _cands = [c for c in _cands if self._is_speakable_char(c["char"])]
                        if len(_cands) < _n1:
                            self._stats["bitcode_reject_unknown"] = int(
                                self._stats.get("bitcode_reject_unknown", 0)) + 1
                        if _cands:
                            _top0 = _cands[0]
                            bit_char = _top0["char"]
                            _bit_meta = {
                                "domain": _top0["domain"],
                                "dist": _top0["dist"],
                                "bits_on": _top0["bits_on"],
                                "canonical_char": _top0.get("canonical_char"),
                            }
                            self._stats["bitcode_picks"] = int(
                                self._stats.get("bitcode_picks", 0)) + 1
            except Exception as e:
                logger.debug(f"snn_region: bitcode decode failed: {e}")
            _frag_lexeme = None
            if bit_char:
                # 2026-12-29：位编码只能解一个字。若这个字是当前意图某个已注册
                # 多字语块的字素碎片（「好」∈「你好」，「呀」∈「你好呀」），
                # 说完整语块比说单字信息量更高 → 让位给语块通路。
                try:
                    _intent0 = cv_intent or (result.decision if result else "chat")
                    for _cand in self.lexeme.intent_candidates(_intent0):
                        _t = self.lexeme.text_of(_cand)
                        if _t and len(_t) > 1 and bit_char in _t:
                            self._stats["bitcode_yield_lexeme"] = int(
                                self._stats.get("bitcode_yield_lexeme", 0)) + 1
                            _frag_lexeme = _cand
                            bit_char = None
                            break
                except Exception:
                    pass
            if bit_char:
                # 位编码字作为表达（SNN 学会的字素），直接创建 chat_reply
                # （位值决策生效时不归一为 chat，见 _is_bit_decision）
                if not _is_bit_decision(result.decision):
                    result.decision = "chat"
                result.actions = list(result.actions or []) + [Action(
                    type="chat_reply",
                    reason=bit_char,
                    params={
                        "reply_text": bit_char,
                        "lexeme_id": None,
                        "bitcode": True,
                        "bit_char": bit_char,
                        "bit_meta": _bit_meta,
                        "expression_mode": self._decide_expression_mode(outputs, window_fires),
                        # 2026-12-15：神经音频流——SNN 放电率 → 声学参数
                        "acoustic_profile": self._acoustic_profile_from_fires(
                            window_fires, outputs),
                    },
                )]
                self._stats["lexeme_replies"] = self._stats.get("lexeme_replies", 0) + 1
                self._record_inner(_comp, bit_char, "bit")
                return

            # 优先：SNN 真实放电的语块（按 cv_intent 过滤竞争）
            # fired 已在上方位编码分支之前算过（多字语块优先需要它），这里直接复用
            lexeme_id = _frag_lexeme or (fired[0] if fired else None)
            src = "snn" if (fired and not _frag_lexeme) else (
                "frag" if _frag_lexeme else "seed")
            text = None
            if lexeme_id:
                text = self.lexeme.text_of(lexeme_id)
            # 若 fired 语块意图与 cv 概念意图冲突（如审批500 概念=approval
            # 但 SNN 误放电 rejection「不行」），语义真相（cv）优先——
            # 用 cv 意图生成语块而非信任误放电的 fired。
            if cv_intent and lexeme_id:
                # 冲突检查：fired 语块是否属于 cv_intent 意图集。
                # 用集合判断（_intent_lexemes[cv_intent]）而非 _lexeme_intent
                # 首个匹配——你好呀在 chat/chitchat/greeting 多键注册，
                # _lexeme_intent 返回首个（chat）会误判与 cv_intent(chitchat)
                # 冲突 → 降级取单字。集合判断：fired 在 chitchat 集即一致。
                intent_lexemes = set(self.lexeme._intent_lexemes.get(cv_intent, []))
                if lexeme_id not in intent_lexemes:
                    # fired 语块与概念意图不一致 → 用 cv 意图
                    lexeme_id = None
                    text = None
                    src = "seed"
                    _intent_conflict = True
            # 2026-12-29：fired 语块只有单字（如审批场景的「好」）而该意图
            # 还有更完整的多字候选（「同意」）时，说多字语块（信息量更高）。
            if text and len(text) <= 1:
                try:
                    _intent1 = cv_intent or (result.decision if result else "chat")
                    for _cand in self.lexeme.intent_candidates(_intent1):
                        _t = self.lexeme.text_of(_cand)
                        if (_t and len(_t) > 1
                                and self._recency_penalty(_cand) >= 1.0):
                            lexeme_id = _cand
                            text = _t
                            src = "seed"
                            break
                except Exception:
                    pass
            # 降级：SNN 未学会语块时，用意图先验候选（仍标 lexeme_id 供学习）。
            # 意图优先取 signal 的概念向量（v2 注入 _concept_vector，如 approval），
            # 而非 result.decision（chat 泛化）——审批500 应回「同意」非「你好」。
            # 降级不依赖 result.decision=="chat"：审批500 概念=approval 时
            # SNN 主决策可能是 escalate（概念中继误激活 escalate 隐藏层），
            # 但语义真相是 approval，应用概念意图生成语块而非丢弃。
            if not text:
                intent = cv_intent
                if not intent:
                    for concept in self._active_concepts(result):
                        intent = concept
                        break
                if not intent:
                    intent = result.decision
                candidates = self.lexeme.intent_candidates(intent)
                if not candidates and intent != "chitchat":
                    # 概念名未直接匹配语块意图（如 approval）→ 回退 chitchat
                    candidates = self.lexeme.intent_candidates("chitchat")
                if candidates:
                    # 2026-12-29：不再恒取 [0]（会永远回「你好」）——
                    # 优先没刚说过的候选（习惯化）
                    lexeme_id = self._pick_candidate(candidates)
                    text = self.lexeme.text_of(lexeme_id)
                    src = "seed"
                # 组合生成兜底：SNN 未学会语块、预置候选无法产出文本时，
                # 用字根按字源结构组合出可解释表达（用户方案「字根组合生成」）。
                # 既有预置候选优先，仅在兜底时启用 → 零回归。
                # 产出结构可解释表达，非语义正确的自然语言（架构边界）。
                if not text and self._has_composition():
                    try:
                        comp = self._composition
                        comp_phrases = comp.compose(intent or "chat", max_phrases=3)
                        if comp_phrases:
                            p = comp_phrases[0]
                            text = p["text"]
                            src = "compose"
                            # 组合短语注册为语块（幂等，只增候选不改既有放电）
                            # → SNN 可经 train_from_lexeme_feedback 学会选它
                            #   （主动学习组合的通路：候选→反馈学习→选它）。
                            # 预置候选仍优先（追加到意图候选尾部，不改头部）。
                            try:
                                cid = self.lexeme.register(text, source="composition")
                                if cid and self.lexeme is not None:
                                    lexeme_id = cid
                                    # 追加到意图候选（预置优先，组合在后）
                                    self.lexeme._intent_lexemes.setdefault(
                                        intent or "chat", []).append(cid)
                                else:
                                    lexeme_id = None
                            except Exception as e:
                                logger.debug("snn_region: composition register failed(%s)", e)
                                lexeme_id = None
                            # 附加组合字源注释供学习/字源注释
                            self._composition_used = {
                                "rule": p.get("rule"),
                                "radical": p.get("radical"),
                                "phonetic": p.get("phonetic"),
                                "roots": p.get("roots", []),
                            }
                    except Exception as e:
                        logger.debug("snn_region: composition fallback failed(%s)", e)
            if not text:
                self._record_inner(_comp, None, "none")
                return
            # ── 方向① B（2026-12-29）：语块竞争拒绝/冲突 → 对比式重训 ──
            # 闸门拒绝（p1 不够 / 领先不足）或 cv_intent 冲突覆盖时，本轮竞争
            # 没选出语义真相该说的语块。把「该说的语块」当目标做对比反馈
            # （目标槽加强、落选槽抑制），下一轮竞争分更高才能过闸 →
            # inner_speech.src_ratio 从 seed 走向 snn。
            if lexeme_id and (_gate_rejected_reason or _intent_conflict):
                if os.environ.get("BRAIN_LEXEME_RETRAIN", "1") != "0":
                    try:
                        self.train_lexeme_competition_feedback(
                            signal, lexeme_id,
                            [a for _, a in fired_scored],
                            "intent_conflict" if _intent_conflict
                            else str(_gate_rejected_reason))
                    except Exception as _rt:
                        logger.debug("snn: lexeme competition retrain failed: %s", _rt)
            # ── 方向① B 补样本（2026-12-29）：成功样本也做对比 ──
            # 拒绝样本稀少（393 次 inner 调用只 12 次拒，单槽 p1=1.0 恒过闸），
            # 只等闸门拒绝 B 永远没数据。SNN 自己成功说出的语块（src=snn）
            # 同样是样本：胜出槽当正样本强化，同意图兄弟槽（竞争分靠前的
            # k 个）当隐式负样本抑制 → 权重分化、下次 margin 更大。
            elif lexeme_id and src == "snn":
                if os.environ.get("BRAIN_LEXEME_RETRAIN", "1") != "0":
                    try:
                        _peers = self._lexeme_peer_actions(
                            locals().get("intent"), lexeme_id, k=1)
                        self.train_lexeme_competition_feedback(
                            signal, lexeme_id, _peers, "snn_win")
                    except Exception as _rt:
                        logger.debug("snn: lexeme competition win-retrain failed: %s", _rt)
            # 记录本轮说出的语块（习惯化用：下次同句降权）
            self._note_lexeme_used(lexeme_id)
            self._record_inner(_comp, text, src)
            # 方向① A（2026-12-29）：种子/碎片回复接上学习闭环——
            # 把这次说出的语块当正反馈，强化「概念输入→中继→语块槽」，
            # 让 SNN 下次自己放电说出它（status.inner_speech.src_ratio.snn
            # 的占比就是进度条）。src=snn 时本来就是它自己说的，不重复学。
            if src in ("seed", "frag", "compose") and lexeme_id:
                if os.environ.get("BRAIN_LEXEME_LEARN", "1") != "0":
                    try:
                        self.learn_lexeme_from_seed(signal, lexeme_id, src)
                    except Exception as _le:
                        logger.debug("snn: learn_lexeme_from_seed failed: %s", _le)
            # 语块真实放电 = SNN 学会「意图→语块」= 闲聊意图。
            # 主决策修正为 chat：lexeme 槽只注册 chat_reply 类动作，
            # 放电即闲聊回复（无业务审批风险），不应被 escalate 等
            # 隐藏层竞争误标为业务决策。escalate 等是「你好」意外激活
            # 的固定拓扑隐藏层，语块放电才是语义真相。
            # （位值决策生效时不归一为 chat，见 _is_bit_decision）
            if fired and not _is_bit_decision(result.decision):
                result.decision = "chat"
            gen = self.lexeme.generate(
                result.decision, lexeme_id,
                concepts=self._active_concepts(result),
                confidence=result.confidence,
            )
            result.actions = list(result.actions or []) + [Action(
                type="chat_reply",
                reason=text,
                params={
                    "reply_text": text,
                    "lexeme_id": lexeme_id,
                    "lexeme_roots": gen.get("roots", {}),
                    "expression_mode": self._decide_expression_mode(outputs, window_fires),
                    # 2026-12-15：神经音频流——SNN 放电率 → 声学参数
                    "acoustic_profile": self._acoustic_profile_from_fires(
                        window_fires, outputs),
                    # 组合生成兜底时，附加字根组合的字源结构注释
                    # （SNN 知道每个字由什么构字部件组成、为什么这样组合）
                    "composition": getattr(self, "_composition_used", None),
                },
            )]
            self._stats["lexeme_replies"] = self._stats.get("lexeme_replies", 0) + 1
        except Exception as e:
            logger.warning(f"snn_region: attach_lexeme_reply failed: {e}")

    def _active_concepts(self, result: Any) -> List[str]:
        """从推理结果提取激活概念名（用于语块字源注释）。"""
        concepts = []
        try:
            mv = getattr(result, "memory_updates", None) or {}
            cv = mv.get("snn_concepts") or {}
            if isinstance(cv, dict):
                concepts = [k for k, v in cv.items() if v and float(v or 0) > 0.05]
        except Exception:
            pass
        return concepts

    def train_from_lexeme_feedback(
        self,
        signal: Any,
        lexeme_id: str,
        was_correct: bool = True,
        eta: float = 0.02,
    ) -> dict:
        """语块反馈学习：概念学会驱动正确语块。

        复用 train_from_feedback + correct_decision=<语块ID> 学习通路。
        语块注册为动态输出动作 → _learn_concept_drives_output 自动
        加强概念中继→语块输出的连接。这就是 SNN 学会“意图→语块”。

        Args:
            signal: 原始信号（需带 _concept_vector）
            lexeme_id: 正确语块 ID（如 "lexeme:你好"）
            was_correct: 反馈是否正确（用于奖励/惩罚）
            eta: 学习率
        """
        if self.lexeme is None:
            return {"ok": False, "reason": "lexeme disabled"}
        if not lexeme_id.startswith(LEXEME_ACTION_PREFIX):
            lexeme_id = f"{LEXEME_ACTION_PREFIX}{lexeme_id}"
        # 确保语块输出槽存在
        target = self._ensure_dynamic_output_slot(lexeme_id)
        if target is None:
            return {"ok": False, "reason": f"lexeme slot failed: {lexeme_id}"}
        return self.train_from_feedback(
            signal=signal,
            correct_decision=lexeme_id,
            was_correct=was_correct,
            eta=eta,
        )

    def learn_lexeme_from_seed(self, signal: Any, lexeme_id: str,
                               src: str = "seed") -> dict:
        """种子回复的轻量学习闭环（2026-12-29，方向① A）。

        背景（观测实测）：52 次 chat 回复里 src=seed 占 81%、语块槽只放电 15%
        —— SNN 还没学会「这个概念 → 这个语块」。这里把这次实际说出的语块
        当作正反馈，只补/强化这一条通路（成本 ~ms，不重放推理）：
            概念输入(220+) → 概念中继(230+) → 语块槽
        等价于 train_from_feedback 的 _learn_concept_drives_output，但不动
        全图、不跑 _encode_signal（全量 2.7s），因此可以挂在每轮回复上。

        为什么必须补「概念输入→中继」这一段：_ensure_concept_channel 里
        `if len(out_edges.get(nid)) == 0: connect(nid, relay)`，概念已有出边
        （如 thanks 502 → 8547/36/37）时这条边永远不建，中继恒不放电——
        实测 502 的 outbound 里没有 512，512 的 inbound 只有 0.437/0.382
        两个弱边（阈值 0.95）→ 整条链路断在第一段。
        """
        try:
            if self.lexeme is None or not lexeme_id:
                return {"ok": False, "reason": "no_lexeme"}
            cv = (getattr(signal, "payload", None) or {}).get("_concept_vector")
            if not isinstance(cv, dict) or not cv:
                return {"ok": False, "reason": "no_concept_vector"}
            if not lexeme_id.startswith(LEXEME_ACTION_PREFIX):
                lexeme_id = f"{LEXEME_ACTION_PREFIX}{lexeme_id}"
            target = self._ensure_dynamic_output_slot(lexeme_id)
            if target is None:
                return {"ok": False, "reason": "no_slot"}
            try:
                eta = float(os.environ.get("BRAIN_LEXEME_LEARN_ETA", "0.06") or 0.06)
            except Exception:
                eta = 0.06
            try:
                act_floor = float(os.environ.get("BRAIN_LEXEME_LEARN_ACT", "0.2") or 0.2)
            except Exception:
                act_floor = 0.2
            touched = 0
            _slots = getattr(self, "_concept_slot_ids", set()) or set()
            for cname, act in cv.items():
                if not isinstance(cname, str) or not cname:
                    continue
                try:
                    act = float(act or 0)
                except Exception:
                    continue
                if act <= act_floor:
                    continue
                key = cname.lower()
                nid = self.concept_registry.get(key)
                if nid is None:
                    nid = self.concept_registry.get(cname)
                if nid is None:
                    nid = self._ensure_concept_channel(key)
                if nid is None or nid >= self.snn.num_neurons:
                    continue
                relay = self._concept_relay_nid(nid)
                if relay < 0:
                    continue
                # ① 概念输入 → 概念中继（缺失则建，然后加强）
                conn = self.snn.out_edges.get(nid, {}).get(relay)
                if conn is None:
                    self.snn.connect(nid, relay,
                                     weight=_CONCEPT_RELAY_IN_WEIGHT, step=1)
                    conn = self.snn.out_edges.get(nid, {}).get(relay)
                if conn is not None and conn.weight < self.snn.max_weight:
                    conn.weight = min(self.snn.max_weight,
                                      conn.weight + eta * act)
                    touched += 1
                # ② 概念中继 → 语块槽（缺失则建，然后加强）
                conn2 = self.snn.out_edges.get(relay, {}).get(target)
                if conn2 is None:
                    self.snn.connect(relay, target,
                                     weight=_CONCEPT_RELAY_OUT_WEIGHT, step=1)
                    conn2 = self.snn.out_edges.get(relay, {}).get(target)
                if conn2 is not None and conn2.weight < self.snn.max_weight:
                    conn2.weight = min(self.snn.max_weight,
                                       conn2.weight + eta * act)
                    touched += 1
            if touched:
                # 只改了权重 → 让边视图刷新 weight/rec（不整表重建）
                try:
                    self.snn._view_w_dirty = True
                except Exception:
                    pass
            st = self._stats
            st["lexeme_learn_calls"] = int(st.get("lexeme_learn_calls", 0)) + 1
            st["lexeme_learn_edges"] = int(st.get("lexeme_learn_edges", 0)) + touched
            if touched == 0:
                # 空转计数：A 修复前 272/283 个概念中继撞车 → 每次都 0 边。
                st["lexeme_learn_zero"] = int(st.get("lexeme_learn_zero", 0)) + 1
            st["lexeme_learn_last"] = {
                "lexeme": lexeme_id, "src": src,
                "edges": touched, "eta": eta,
            }
            return {"ok": True, "edges": touched}
        except Exception as e:
            return {"ok": False, "reason": str(e)}

    def _lexeme_peer_actions(self, intent: Optional[str], target_lexeme: str,
                             k: int = 2) -> List[str]:
        """同意图兄弟语块槽（除目标外），按当前「中继→槽」权重降序取前 k。

        方向① B 补样本（2026-12-29）：拒绝样本极稀少（393 次 inner 调用只
        12 次拒——单槽放电 p1=1.0 恒过闸，只有多槽混战才拒），B 的数据源
        必须从「闸门拒绝」扩展到「成功」：胜出语块当正样本，同意图其余
        语块槽当隐式负样本（对比：赢家强化、兄弟抑制）。没有这一步，
        train_lexeme_competition_feedback 的 weakened 计数永远是 0。
        """
        try:
            if self.lexeme is None:
                return []
            peers = list(self.lexeme._intent_lexemes.get(intent or "chat", []) or [])
            if not peers:
                return []
            nids: Dict[str, int] = {}
            for a in peers:
                if (not a or a == target_lexeme
                        or not str(a).startswith(LEXEME_ACTION_PREFIX)):
                    continue
                nid = self.output_registry.get(a)
                if nid is not None:
                    nids[a] = int(nid)
            if not nids:
                return []
            rev = {v: a for a, v in nids.items()}
            wmap = {a: 0.0 for a in nids}
            for r in self._concept_relay_ids:
                oe = self.snn.out_edges.get(r)
                if not oe:
                    continue
                for tgt, conn in oe.items():
                    act = rev.get(tgt)
                    if act is not None:
                        wmap[act] += float(conn.weight)
            ranked = sorted(wmap.items(), key=lambda kv: (-kv[1], kv[0]))
            return [a for a, _ in ranked[:max(0, int(k))]]
        except Exception:
            return []

    def train_lexeme_competition_feedback(self, signal: Any, target_lexeme: str,
                                          rejected_actions: Optional[List[str]] = None,
                                          reason: str = "low_prob") -> dict:
        """P3 语块竞争拒绝 → 对比式重训（方向① B，2026-12-29）。

        触发：`_attach_lexeme_reply` 里语块竞争闸门拒绝（p1 不够 / 领先幅度不足）
        或 cv_intent 冲突覆盖（SNN 放电的语块与语义真相不一致）。

        此时本轮「该说的语块」已知（语义真相 cv_intent 的候选），但 SNN 的
        竞争分没让它过闸。这里把该语块当目标做**对比式**反馈，只动
        「概念输入 → 中继 → 语块槽」这一条通路（成本 ~ms，不重放推理）：
          · 中继 → 目标语块槽：+eta*act*2.0（比正向种子学习更狠，尽快过闸）
          · 中继 → 落选语块槽：-eta*act*0.5（竞争抑制，floor 0.05）
          · 概念输入 → 中继：+eta*act
        下一轮该语块的竞争分 p1 更高、margin 更大 → 过闸 → src 从 seed 变 snn。

        Args:
            signal: 本轮信号（需带 _concept_vector，取概念强度）
            target_lexeme: 该说的语块 action 名（lexeme:xxx）
            rejected_actions: 本轮放电但没过闸/被覆盖的语块 action 名
            reason: low_prob / small_margin / intent_conflict（观测用）
        """
        try:
            if self.lexeme is None or not target_lexeme:
                return {"ok": False, "reason": "no_lexeme"}
            cv = (getattr(signal, "payload", None) or {}).get("_concept_vector")
            if not isinstance(cv, dict) or not cv:
                return {"ok": False, "reason": "no_concept_vector"}
            if not target_lexeme.startswith(LEXEME_ACTION_PREFIX):
                target_lexeme = f"{LEXEME_ACTION_PREFIX}{target_lexeme}"
            target = self._ensure_dynamic_output_slot(target_lexeme)
            if target is None:
                return {"ok": False, "reason": "no_slot"}
            try:
                eta = float(os.environ.get("BRAIN_LEXEME_RETRAIN_ETA", "0.12") or 0.12)
            except Exception:
                eta = 0.12
            # 2026-12-29：snn_win（成功样本）比闸门拒绝常见两个数量级
            # （每问 1 条 vs 3% 的拒绝率）。幅度减半、抑制系数降到 0.3，
            # 否则权重几次就到 max_weight 饱和，兄弟槽被压到 floor 0.05。
            _supp = 0.5
            if reason == "snn_win":
                eta = eta * 0.5
                _supp = 0.3
            try:
                act_floor = float(os.environ.get("BRAIN_LEXEME_LEARN_ACT", "0.2") or 0.2)
            except Exception:
                act_floor = 0.2
            # 落选语块槽 nid（排除目标自己）
            comp_nids: List[int] = []
            for a in (rejected_actions or []):
                if not a or a == target_lexeme or not str(a).startswith(LEXEME_ACTION_PREFIX):
                    continue
                n = self.output_registry.get(a)
                if n is not None and int(n) != int(target):
                    comp_nids.append(int(n))
            comp_nids = list(dict.fromkeys(comp_nids))
            strengthened = 0
            weakened = 0
            max_w = self.snn.max_weight
            for cname, act in cv.items():
                if not isinstance(cname, str) or not cname:
                    continue
                try:
                    act = float(act or 0)
                except Exception:
                    continue
                if act <= act_floor:
                    continue
                key = cname.lower()
                nid = self.concept_registry.get(key)
                if nid is None:
                    nid = self.concept_registry.get(cname)
                if nid is None:
                    nid = self._ensure_concept_channel(key)
                if nid is None:
                    continue
                relay = self._concept_relay_nid(int(nid))
                if relay < 0:
                    continue
                # ① 概念输入 → 中继
                conn = self.snn.out_edges.get(int(nid), {}).get(relay)
                if conn is None:
                    self.snn.connect(int(nid), relay,
                                     weight=_CONCEPT_RELAY_IN_WEIGHT, step=1)
                    conn = self.snn.out_edges.get(int(nid), {}).get(relay)
                if conn is not None and conn.weight < max_w:
                    conn.weight = min(max_w, conn.weight + eta * act)
                    strengthened += 1
                # ② 中继 → 目标语块槽（加强，×2）
                conn2 = self.snn.out_edges.get(relay, {}).get(target)
                if conn2 is None:
                    self.snn.connect(relay, target,
                                     weight=_CONCEPT_RELAY_OUT_WEIGHT, step=1)
                    conn2 = self.snn.out_edges.get(relay, {}).get(target)
                if conn2 is not None and conn2.weight < max_w:
                    conn2.weight = min(max_w, conn2.weight + eta * act * 2.0)
                    strengthened += 1
                # ③ 中继 → 落选语块槽（对比抑制）
                for cn in comp_nids:
                    c3 = self.snn.out_edges.get(relay, {}).get(cn)
                    if c3 is not None and c3.weight > 0.05:
                        c3.weight = max(0.05, c3.weight - eta * act * _supp)
                        weakened += 1
            if strengthened or weakened:
                try:
                    self.snn._view_w_dirty = True
                except Exception:
                    pass
            st = self._stats
            st["lexeme_retrain_calls"] = int(st.get("lexeme_retrain_calls", 0)) + 1
            st["lexeme_retrain_edges"] = int(st.get("lexeme_retrain_edges", 0)) + strengthened
            st["lexeme_retrain_weakened"] = int(st.get("lexeme_retrain_weakened", 0)) + weakened
            st["lexeme_retrain_last"] = {
                "target": target_lexeme, "reason": reason,
                "edges": strengthened, "weakened": weakened, "eta": eta,
            }
            return {"ok": True, "edges": strengthened, "weakened": weakened}
        except Exception as e:
            return {"ok": False, "reason": str(e)}

    def _connect_dynamic_exploration(self, input_nid: int):
        """新输入神经元 → 广泛连接到兴奋性隐藏神经元(探索连接)。

        敏感期广泛探索:连接全部兴奋性隐藏层,让网络自己
        发现哪些连接重要。权重与固定拓扑一致(0.90),确保
        新类型能参与推理;连接的选择靠 STDP/强化学习收敛。
        """
        import random
        hidden_pool = [h for h in range(16, 28) if h < self.snn.num_neurons]
        if not hidden_pool:
            return
        for hid in hidden_pool:
            self.snn.connect(input_nid, hid, weight=0.90, step=1)
        logger.info(f"snn_region: dynamic input {input_nid} exploration → {hidden_pool} (w=0.90)")

    # ── 输出侧动态动作(四肢百骸:改变世界的新动作)──────────

    def _ensure_dynamic_output_slot(self, action: str) -> Optional[int]:
        """确保动作有动态输出槽,并确保神经元 + 探索连接存在。

        新动作有新槽(对称于输入侧新类型有新槽):
        1. 注册新动作 → 分配新的输出神经元 ID(≥40)
        2. 确保神经元存在于 SNN(类型 OUTPUT)
        3. 建立探索连接(兴奋性隐藏神经元 → 新输出,弱权重)
        4. 立即持久化(reason 不调 _auto_save)

        2026-12-25 修复：OutputRegistry 槽满时 register() fallback 到
        32+stable_hash（业务决策区 32-37），会污染 auto_approve 等业务
        神经元（改类型为 OUTPUT）。检测 nid < 100（业务区）时改分配
        num_neurons 起的新 ID（生产 18498 起，无神经元），覆盖 registry
        映射，避开业务决策冲突。
        """
        try:
            # 位值决策名（"bit:8"，BRAIN_BIT_DECISION=write）不是动作槽：绝不注册
            # 成动态输出槽（否则 registry 被 bit:* 永久污染、写盘）。
            if str(action or "").startswith(_BIT_DECISION_PREFIX):
                logger.warning(
                    "snn_region: refuse dynamic output slot for bit decision '%s'",
                    action)
                return None
            nid = self.output_registry.get(action)
            if nid is None:
                # P2（2026-12-26）：告诉 registry 槽耗尽后的新 ID 起点。
                # 旧行为耗尽时 fallback 到 32+hash%6 正面污染业务决策区；
                # 现在 registry 从 num_neurons 起分配，32-37 永不被改写。
                try:
                    self.output_registry._output_floor = self.snn.num_neurons
                except Exception:
                    pass
                nid = self.output_registry.register(action)
                # 兜底（registry 未设 floor 时仍可能返回业务区 nid）
                if nid < 100:
                    new_nid = self.snn.num_neurons
                    # 确保不与已存神经元冲突（防御：跳过已存 ID）
                    while new_nid < len(self.snn.neurons) and self.snn.neurons[new_nid].id == new_nid:
                        new_nid += 1
                    # 覆盖 registry 映射（业务区旧 nid 废弃）
                    self.output_registry._action_to_neuron[action] = new_nid
                    self.output_registry._neuron_to_action.pop(nid, None)
                    self.output_registry._neuron_to_action[new_nid] = action
                    nid = new_nid
                # 确保输出神经元存在
                self._ensure_dynamic_output_neuron(nid)
                # 建立探索连接(隐藏层 → 新输出)
                self._connect_dynamic_output_exploration(nid)
                # 表达模式槽（expr_*）是决策维度，需弱驱动探索：
                # 预建中等弱连接让 SNN 早期能均匀触发任一模式，
                # 而非 lazy 永不放电（text 单点固化）。
                if action.startswith("expr_"):
                    self._connect_expression_mode_exploration(nid)
                # 立即持久化（批量建通道期间合并写盘，见 _maybe_auto_save）
                self._maybe_auto_save()
            return nid
        except Exception as e:
            logger.warning(f"snn_region: dynamic output slot failed for '{action}': {e}")
            return None

    def _ensure_dynamic_output_neuron(self, nid: int):
        """确保动态输出神经元存在且类型为 OUTPUT。"""
        if nid >= self.snn.num_neurons:
            self.snn.add_neuron(nid, NeuronType.OUTPUT, threshold=1.0)
        else:
            n = self.snn.neurons[nid]
            if n.neuron_type != NeuronType.OUTPUT:
                n.neuron_type = NeuronType.OUTPUT
                n.threshold = 1.0

    def _connect_dynamic_output_exploration(self, output_nid: int):
        """新输出神经元 ← 隐藏层探索连接(突触发生,非预建)。

        对称于输入侧:新动作的连接**不预建**,而是在训练时通过
        _reward_modulated_strengthen(auto_create=True, restrict_to_hidden=True)
        针对性创建--只创建与新类型实际放电的隐藏层的连接,
        避免无差别加强导致劫持所有路径(灾难性遗忘)。
        """
        # 不预建连接:让训练时突触发生针对性创建(避免劫持)
        logger.info(f"snn_region: dynamic output {output_nid} exploration (lazy, synaptogenesis)")

    def _ensure_expression_mode_slot(self, nid: int):
        """幂等确保表达模式专属槽存在（神经元 + 探索连接）。

        2026-12-14：专属 ID 区（3000-3003），不走通用 output_registry
        （已耗尽）。若神经元不存在则创建为 OUTPUT，并补弱探索连接。
        """
        try:
            was_new = nid >= self.snn.num_neurons
            if was_new:
                self.snn.add_neuron(nid, NeuronType.OUTPUT, threshold=_EXPR_MODE_THRESHOLD)
            else:
                n = self.snn.neurons[nid]
                if n.neuron_type != NeuronType.OUTPUT:
                    n.neuron_type = NeuronType.OUTPUT
                # 阈值统一压低：expr 槽是软决策维度，弱驱动（隐藏层稀疏放电）
                # 也应能触发。2026-12-15 实测 threshold=1.0 下隐藏层仅放电 1/16
                # （单源 0.30）永不达阈值 → expr 槽永不放电 → 模式卡死默认。
                # 0.45：单源 0.30 不触发，双源 0.60 触发（竞争仍有效）。
                n.threshold = _EXPR_MODE_THRESHOLD
            self._ensure_expression_mode_exploration(nid)
            return was_new
        except Exception as e:
            logger.warning(f"snn_region: ensure expression mode slot failed: {e}")
            return False

    def _ensure_expression_mode_exploration(self, output_nid: int):
        """幂等确保表达模式槽有探索连接（已存在槽补连）。

        2026-12-14：表达模式槽初建走 lazy（无连接），导致 text 单点固化。
        此方法对已存在槽补建中等弱连接（与 _connect_expression_mode_exploration
        同策略），使 SNN 能重新探索 voice/both/silent。

        判据：槽无任何入边（in_edges 空）才补建。
        """
        try:
            # 已有**探索边**（src in 16-27）则不补（幂等）
            # 2026-12-15：判据改为「是否已有隐藏层探索边」，而非「是否有任何入边」。
            # 原判据（是否有入边）会因 2940 已有 1420→2940 学习边而跳过补连 →
            # text 槽无探索边，竞争不公平。改判据：只要 16-27 源未连本槽就补。
            _existing_srcs = self.snn.in_edges.get(output_nid, {})
            _has_exploration = any(
                _src for _src in _existing_srcs if 16 <= _src <= 27
            )
            if _has_exploration:
                return
            self._connect_expression_mode_exploration(output_nid)
        except Exception as e:
            logger.warning(f"snn_region: ensure expression mode exploration failed: {e}")
    def _connect_expression_mode_exploration(self, output_nid: int):
        """表达模式槽（expr_*）探索连接：中等弱驱动，均匀覆盖。

        表达方式（text/voice/both/silent）是 SNN 的**决策维度**，不是
        业务动作。若走 lazy 突触发生，只有偶然被强化的模式能放电，
        其余永不放电路径 → 模式卡死单一（实测 text 单点固化）。

        预建中等弱连接（0.30），让 SNN 早期能均匀触发任一模式，再通过
        反馈学习收敛偏好——发育式「先广泛探索，后竞争收敛」。
        """
        import random
        try:
            hidden_pool = [h for h in range(16, 28) if h < self.snn.num_neurons]
            if not hidden_pool:
                return
            # 2026-12-14：固定种子（per slot）。原用全局 random.sample → 每次重启
            # 探索连接不同，SNN 无法累积学习偏好（训练永不生效）。
            # 固定种子让同一槽的探索连接跨重启稳定，学习可累积。
            rng = random.Random(20241214 + output_nid)
            # 从隐藏层随机抽一半，弱驱动 0.30（能触发但不稳定主导）
            picks = rng.sample(hidden_pool, max(1, len(hidden_pool) // 2))
            for hid in picks:
                self.snn.connect(hid, output_nid, weight=0.60, step=1)
                # cLTP 永久记忆豁免：探索连接不被睡眠/稳态修剪清除。
                # 2026-12-15：实测探索连接 w=0.30 被 sleep_prune 剪掉（落盘 0 入边），
                # expr 槽永不放电 → 模式卡死。设 memory_stage=2 永久豁免修剪。
                conn = self.snn.out_edges.get(hid, {}).get(output_nid)
                if conn is not None:
                    conn.memory_stage = 2
            # 补连后立即持久化：重启后 uvicorn load 网络（0 边），首次
            # _decide_expression_mode 补连若不保存，落盘仍 0 边 → 下次重启又丢。
            # 幂等：只有真正补连才保存（已有入边则提前 return）。
            try:
                self._auto_save()
            except Exception:
                pass
            logger.info(
                f"snn_region: expression mode {output_nid} exploration → {picks} (w=0.30, cLTP, saved)"
            )
        except Exception as e:
            logger.warning(f"snn_region: expression mode exploration failed: {e}")


    def _ensure_expression_tone_slot(self, nid: int):
        """幂等确保表达侧声调槽存在（神经元 + 探索连接）。

        2026-12-15：表达侧声调槽（2944-2947），SNN 放电决定自己用什么
        声调说话。与感知侧声调槽（1060-1063，音频输入注入）区分——
        这是**输出**维度，纯文本推理时也应能放电。
        """
        try:
            was_new = nid >= self.snn.num_neurons
            if was_new:
                self.snn.add_neuron(nid, NeuronType.OUTPUT,
                                   threshold=_EXPR_MODE_THRESHOLD)
            else:
                n = self.snn.neurons[nid]
                if n.neuron_type != NeuronType.OUTPUT:
                    n.neuron_type = NeuronType.OUTPUT
                n.threshold = _EXPR_MODE_THRESHOLD
            self._ensure_expression_tone_exploration(nid)
            return was_new
        except Exception as e:
            logger.warning(f"snn_region: ensure expression tone slot failed: {e}")
            return False

    def _ensure_expression_tone_exploration(self, output_nid: int):
        """幂等确保表达侧声调槽有探索连接（判据：隐藏层 16-27 源未连本槽）。"""
        try:
            _existing = self.snn.in_edges.get(output_nid, {})
            _has = any(_s for _s in _existing if 16 <= _s <= 27)
            if _has:
                return
            self._connect_expression_tone_exploration(output_nid)
        except Exception as e:
            logger.warning(f"snn_region: ensure expression tone exploration failed: {e}")

    def _connect_expression_tone_exploration(self, output_nid: int):
        """表达侧声调槽探索连接：让 SNN 早期能均匀触发任一调，后竞争收敛。

        与表达模式槽同策略：固定种子（per slot）保证跨重启稳定、
        学习可累积；w=0.60 + cLTP（豁免修剪）；补连即持久化。
        """
        import random
        try:
            hidden_pool = [h for h in range(16, 28) if h < self.snn.num_neurons]
            if not hidden_pool:
                return
            rng = random.Random(20241215 + output_nid)
            picks = rng.sample(hidden_pool, max(1, len(hidden_pool) // 2))
            for hid in picks:
                self.snn.connect(hid, output_nid, weight=0.60, step=1)
                conn = self.snn.out_edges.get(hid, {}).get(output_nid)
                if conn is not None:
                    conn.memory_stage = 2
            try:
                self._auto_save()
            except Exception:
                pass
            logger.info(
                f"snn_region: expression tone {output_nid} exploration → {picks}")
        except Exception as e:
            logger.warning(f"snn_region: expression tone exploration failed: {e}")

    def _ensure_expression_timbre_slot(self, nid: int):
        """幂等确保表达侧音色槽存在（神经元 + 探索连接）。

        2026-12-15：表达侧音色槽（2948-2955），SNN 放电决定自己用什么
        音色说话。与感知侧音色槽（1080-1087，音频 MFCC 注入）区分——
        这是**输出**维度，纯文本推理时也应能放电。
        """
        try:
            was_new = nid >= self.snn.num_neurons
            if was_new:
                self.snn.add_neuron(nid, NeuronType.OUTPUT,
                                   threshold=_EXPR_MODE_THRESHOLD)
            else:
                n = self.snn.neurons[nid]
                if n.neuron_type != NeuronType.OUTPUT:
                    n.neuron_type = NeuronType.OUTPUT
                n.threshold = _EXPR_MODE_THRESHOLD
            self._ensure_expression_timbre_exploration(nid)
            return was_new
        except Exception as e:
            logger.warning(f"snn_region: ensure expression timbre slot failed: {e}")
            return False

    def _ensure_expression_timbre_exploration(self, output_nid: int):
        """幂等确保表达侧音色槽有探索连接（判据：隐藏层 16-27 源未连本槽）。"""
        try:
            _existing = self.snn.in_edges.get(output_nid, {})
            _has = any(_s for _s in _existing if 16 <= _s <= 27)
            if _has:
                return
            self._connect_expression_timbre_exploration(output_nid)
        except Exception as e:
            logger.warning(f"snn_region: ensure expression timbre exploration failed: {e}")

    def _connect_expression_timbre_exploration(self, output_nid: int):
        """表达侧音色槽探索连接：让 SNN 早期能均匀触发任一音色，后竞争收敛。

        与声调槽同策略：固定种子（per slot）保证跨重启稳定、学习可累积；
        w=0.60 + cLTP（豁免修剪）；补连即持久化。
        """
        import random
        try:
            hidden_pool = [h for h in range(16, 28) if h < self.snn.num_neurons]
            if not hidden_pool:
                return
            rng = random.Random(20241216 + output_nid)
            picks = rng.sample(hidden_pool, max(1, len(hidden_pool) // 2))
            for hid in picks:
                self.snn.connect(hid, output_nid, weight=0.60, step=1)
                conn = self.snn.out_edges.get(hid, {}).get(output_nid)
                if conn is not None:
                    conn.memory_stage = 2
            try:
                self._auto_save()
            except Exception:
                pass
            logger.info(
                f"snn_region: expression timbre {output_nid} exploration → {picks}")
        except Exception as e:
            logger.warning(f"snn_region: expression timbre exploration failed: {e}")

    def _ensure_expression_pause_slot(self, nid: int):
        """幂等确保表达侧停顿槽存在（神经元 + 探索连接）。

        2026-12-16：表达侧停顿槽（2956-2957），SNN 放电决定自己说话时
        音节间隙多长（节奏维度）。与感知侧停顿槽（1092-1093，音频清音
        段注入）区分——这是**输出**维度，纯文本推理时也应能放电。
        """
        try:
            was_new = nid >= self.snn.num_neurons
            if was_new:
                self.snn.add_neuron(nid, NeuronType.OUTPUT,
                                   threshold=_EXPR_MODE_THRESHOLD)
            else:
                n = self.snn.neurons[nid]
                if n.neuron_type != NeuronType.OUTPUT:
                    n.neuron_type = NeuronType.OUTPUT
                n.threshold = _EXPR_MODE_THRESHOLD
            self._ensure_expression_pause_exploration(nid)
            return was_new
        except Exception as e:
            logger.warning(f"snn_region: ensure expression pause slot failed: {e}")
            return False

    def _ensure_expression_pause_exploration(self, output_nid: int):
        """幂等确保表达侧停顿槽有探索连接（判据：隐藏层 16-27 源未连本槽）。"""
        try:
            _existing = self.snn.in_edges.get(output_nid, {})
            _has = any(_s for _s in _existing if 16 <= _s <= 27)
            if _has:
                return
            self._connect_expression_pause_exploration(output_nid)
        except Exception as e:
            logger.warning(f"snn_region: ensure expression pause exploration failed: {e}")

    def _connect_expression_pause_exploration(self, output_nid: int):
        """表达侧停顿槽探索连接：让 SNN 早期能均匀触发任一停顿，后竞争收敛。

        与声调/音色槽同策略：固定种子（per slot）保证跨重启稳定、学习可
        累积；w=0.60 + cLTP（豁免修剪）；补连即持久化。
        """
        import random
        try:
            hidden_pool = [h for h in range(16, 28) if h < self.snn.num_neurons]
            if not hidden_pool:
                return
            rng = random.Random(20241216 + output_nid)
            picks = rng.sample(hidden_pool, max(1, len(hidden_pool) // 2))
            for hid in picks:
                self.snn.connect(hid, output_nid, weight=0.60, step=1)
                conn = self.snn.out_edges.get(hid, {}).get(output_nid)
                if conn is not None:
                    conn.memory_stage = 2
            try:
                self._auto_save()
            except Exception:
                pass
            logger.info(
                f"snn_region: expression pause {output_nid} exploration → {picks}")
        except Exception as e:
            logger.warning(f"snn_region: expression pause exploration failed: {e}")

    # ── 概念认知通道（通用认知学习）────────────────────────

    # ── 概念中继解析 / 分配（2026-12-29 A 修复）────────────────

    def _concept_relay_nid(self, concept_or_nid) -> int:
        """概念 → 中继 nid 的统一解析（替代旧公式 `230 + (nid - 220)`）。

        旧公式隐含「概念槽只有 220-229 十个」的假设，槽位涨到 220-503 后
        272/283 个概念的中继 id 撞上别的概念槽/字源槽（守卫置 -1），
        「概念→中继→隐藏层/输出」整条通路断掉。现在中继在**网络尾部动态
        分配**、映射持久化在 neuro_registry.concept_relays，解析一律走这里。

        Args:
            concept_or_nid: 概念名（str）或概念输入神经元 nid（int）
        Returns:
            中继 nid；无映射 / 未建神经元 / 落在概念槽上 → -1
        """
        try:
            if isinstance(concept_or_nid, str):
                nid = self.concept_registry.get_relay(concept_or_nid)
            else:
                nid = self.concept_registry.relay_of_neuron(int(concept_or_nid))
        except Exception:
            nid = None
        if nid is None:
            return -1
        try:
            nid = int(nid)
        except (TypeError, ValueError):
            return -1
        if nid < 0 or nid >= self.snn.num_neurons:
            return -1
        if nid in getattr(self, "_concept_slot_ids", set()):
            return -1
        return nid

    def _is_concept_relay(self, nid: int) -> bool:
        """nid 是否真实概念中继（集合成员判定，取代 `nid >= 230`）。"""
        return int(nid) in self._concept_relay_ids

    def _alloc_concept_relay(self, concept: str) -> int:
        """为概念分配尾部中继 nid（幂等）并登记到 `_concept_relay_ids`。

        候选下界 = max(网络尾 num_neurons, 各注册表已认领 id 最大值 + 1)，
        保证新中继落在所有已存在/已登记神经元之外（尾部 44k+，不再是
        230-550 的概念槽区）。失败返回 -1。
        """
        try:
            used = set()
            for _d in (
                self.concept_registry.all_concepts(),
                self.output_registry.all_actions(),
                self.input_registry.all_types(),
            ):
                for _v in (_d or {}).values():
                    try:
                        used.add(int(_v))
                    except (TypeError, ValueError):
                        continue
            used.update(int(r) for r in self._concept_relay_ids)
            floor = max(self.snn.num_neurons, (max(used) + 1) if used else 0)
            relay = self.concept_registry.register_relay(concept, floor=floor, used=used)
            relay = int(relay)
            self._concept_relay_ids.add(relay)
            return relay
        except Exception as e:
            logger.warning(f"snn_region: alloc concept relay failed for '{concept}': {e}")
            return -1

    def _maybe_auto_save(self) -> None:
        """批量构建期间合并写盘（_batch_save_depth > 0 时只记待落盘标记）。"""
        if getattr(self, "_batch_save_depth", 0) > 0:
            self._batch_save_pending = True
            return
        self._auto_save()

    def _ensure_concept_channel(self, concept: str,
                                ensure_lexeme: bool = True) -> Optional[int]:
        """确保概念有认知通道：概念输入神经元 + 概念中继子网。

        通用认知学习核心：概念向量（开放集）的每个概念动态注册
        为概念输入神经元，经独立概念中继子网接入既有隐藏层。
        - 概念 → 概念中继（权重 _CONCEPT_RELAY_IN_WEIGHT）
        - 概念中继 → 既有隐藏层（亚阈值调制，不触发 AND 门）
        - 概念→决策连接靠 STDP/反馈学习收敛，不硬编码语义映射

        ensure_lexeme=False 只建通道本身（启动期批量补齐用，不注册语块槽）。

        返回概念输入神经元 ID；失败返回 None。
        """
        try:
            concept = (concept or "").lower()
            if not concept:
                return None
            nid = self.concept_registry.get(concept)
            if nid is None:
                nid = self.concept_registry.register(concept)
            # 幂等：无论新注册还是已注册，都确保概念输入 + 中继 + 连接存在
            # （旧网络可能注册表有映射但神经元未建，如 216 神经元旧版网络）
            #
            # 2026-12-26 修复：原来每次调用都无条件 _auto_save()（整网 32MB
            # JSON 写盘 ~4.6s）。本函数在 reason() 主路径上对每个概念调用一次，
            # 于是**每轮推理都在写盘**，实测 reason 耗时 3.07s 里有 2.9s 是它，
            # 导致 coordinator 给 snn 的 800ms 预算必然超时、生产决策 100% 降级
            # 成 LLM。改为只在**确实新建了东西**时才落盘（首次出现该概念时才
            # 写，之后每轮纯内存幂等检查）。
            _dirty = False
            if nid >= self.snn.num_neurons:
                _dirty = True
            # ── 中继解析（2026-12-29 A 修复）──
            # 旧公式 `relay = 230 + (nid - 220)` 与概念槽 220-503 大面积重叠：
            # 272/283 个概念的中继撞上别的概念槽/字源槽 → 守卫置 -1 →
            # 概念→中继→隐藏层/输出 通路断掉（每轮刷 "relay -1"）。
            # 现在中继在尾部动态分配（映射持久化于 concept_relays），
            # 旧守卫只保留作防御（理论上不会再命中）。
            relay_nid = self.concept_registry.get_relay(concept)
            if relay_nid is None:
                relay_nid = self._alloc_concept_relay(concept)
                if relay_nid >= 0:
                    _dirty = True
            try:
                relay_nid = int(relay_nid)
            except (TypeError, ValueError):
                relay_nid = -1
            if relay_nid in getattr(self, "_concept_slot_ids", set()):
                relay_nid = -1
            if relay_nid >= self.snn.num_neurons:
                _dirty = True
            self._ensure_dynamic_neuron(nid, NeuronType.INPUT)
            if relay_nid >= 0:
                self._ensure_dynamic_neuron(relay_nid, NeuronType.EXCITATORY)
                self.snn.neurons[relay_nid].threshold = _CONCEPT_RELAY_THRESHOLD
                # 概念 → 中继：无论概念是否已有其它出边都必须存在。
                # 旧守卫 `if len(out_edges.get(nid)) == 0` 让已有出边的概念
                # （如 thanks 502 → 8547/36/37）永远连不上中继——这是 A 之前
                # 连 11 个「有中继」概念也断链的第二段根因。
                _cin = self.snn.out_edges.get(nid, {}).get(relay_nid)
                if _cin is None:
                    self.snn.connect(nid, relay_nid,
                                     weight=_CONCEPT_RELAY_IN_WEIGHT, step=1)
                    _dirty = True
                elif _cin.weight < _CONCEPT_RELAY_IN_WEIGHT:
                    _cin.weight = _CONCEPT_RELAY_IN_WEIGHT
                    _dirty = True
                # 中继 → 既有隐藏层（亚阈值调制，不触发 AND 门）
                # 2027-01-01（§8.17）：声明式子网专属区（clock/latch/latch.readout）
                # 的神经元不接这条通用调制边——拓扑是手写的，不该被通用接线污染。
                # 实测：logic_bit2 的中继 45811 刚建时没有出边，被这里连了 5 条
                # →17/18/20/21/26（0.25），topology_diff 报 edges_undeclared。
                if (len(self.snn.out_edges.get(relay_nid, ())) == 0
                        and not _in_subnet_zone(relay_nid)):
                    for hid in self.relay_hidden_targets:
                        if hid < self.snn.num_neurons:
                            self.snn.connect(relay_nid, hid, weight=_CONCEPT_RELAY_OUT_WEIGHT, step=1)
                    _dirty = True
            # P3 概念预训练种子：新概念首次出现即预置目标输出连接，
            # 让概念第一次就能引导正确决策方向（而非依赖反馈积累）。
            self._apply_pretrain_seed(concept, relay_nid)
            # P1 开放集语块：新概念（无 _intent_lexemes 种子）自动建立
            # 概念中继→语块槽连接。语块从概念名派生（lexeme:<concept>），
            # 让任何开放集概念首次激活即有自己的回复语块（SNN 自己学，
            # 非外部 LLM）。已有意图概念（query/approval 等）复用种子。
            # 语块槽/连接新建时也算 dirty（2026-12-26：只在首次出现时落盘）
            if ensure_lexeme and self._ensure_concept_lexeme_connection(concept, relay_nid):
                _dirty = True
            # need_info 污染治理：所有概念中继统一削弱→need_info 误导连接。
            # 概念是语义记忆直接激活，不应驱动"信息请求"输出（need_info
            # 是信息不足而非业务结论）。历史反馈可能强化概念中继→need_info
            # 边（如 218→100 w=1.5、221→100 w=1.14），劫持概念信号。
            # 每次调用都执行（不只新建），覆盖历史强化。
            self._suppress_concept_need_info(relay_nid)
            # 立即持久化：概念槽 + 神经元 + 连接不丢失
            # 2026-12-26：只在本次确实新建了神经元/连接/语块槽时才写盘。
            # 幂等重入（每轮推理对已存在概念）不再触发 32MB JSON 落盘，
            # 这是 reason() 从 3.07s 降到 ~0.09s 的关键。
            if _dirty:
                self._maybe_auto_save()
            logger.info(f"snn_region: concept channel {concept} → {nid} (relay {relay_nid})")
            return nid
        except Exception as e:
            logger.warning(f"snn_region: concept channel failed for '{concept}': {e}")
            return None

    def _ensure_concept_lexeme_connection(self, concept: str, relay_nid: int) -> bool:
        """开放集概念 → 语块槽连接（P1）。

        新概念（无 _intent_lexemes 种子）首次激活时，自动建立
        概念中继→语块槽连接，语块从概念名派生（lexeme:<concept>）。
        让任何开放集概念首次出现即有自己的回复语块（SNN 自己学，
        非外部 LLM）。已有意图概念（query/approval 等）复用种子。

        语义：概念是 SNN 认知的"语义单元"，语块是"字符表达"。
        新概念首次激活时，概念名是最自然的第一个语块候选——
        之后 SNN 在线学习（train_from_lexeme_feedback）微调选择。

        返回 True 表示本次确实新建了语块槽/连接（调用方据此决定是否落盘）。
        """
        if self.lexeme is None or not concept:
            return False
        try:
            # 已有意图概念（_intent_lexemes 有种子）→ 复用种子（幂等）
            if concept in self.lexeme._intent_lexemes:
                self._seed_lexeme_concept_connections()
                return False
            # 开放集新概念：注册概念名为语块（lexeme:<concept>）
            lexeme_id = self.lexeme.register(concept, source="open_set_concept")
            if lexeme_id is None:
                return False
            # 确保语块输出槽存在（注册为 SNN 动态输出动作）
            out_nid = self._ensure_dynamic_output_slot(lexeme_id)
            if out_nid is None:
                return False
            # 建立概念中继 → 语块槽连接（预训练权重）
            conn = self.snn.out_edges.get(relay_nid, {}).get(out_nid)
            created = False
            if conn is None:
                self.snn.connect(relay_nid, out_nid,
                                 weight=_CONCEPT_PRETRAIN_CONN_WEIGHT, step=1)
                created = True
            elif conn.weight < _CONCEPT_PRETRAIN_CONN_WEIGHT:
                conn.weight = _CONCEPT_PRETRAIN_CONN_WEIGHT
                created = True
            # 登记到 _intent_lexemes（后续 seed 复用）
            # 2026-12-28 修复：原来无条件 append，导致两个后果：
            #  (1) 列表每次推理都增长（运行时不落盘的 _intent_lexemes 无限膨胀）；
            #  (2) created 恒为 True → _dirty 恒为真 → 每轮推理都触发
            #      _auto_save()（整网 58MB 写盘实测 2.2s），在事件循环里同步
            #      执行，既让 coordinator 的 500ms 预算失效（snn 区记录
            #      "timeout after 2195ms"），又把同轮 semantic 区一起拖成
            #      "超时降级"，端到端从 ~50ms 涨到 6~8s。
            _lex_list = self.lexeme._intent_lexemes.setdefault(concept, [])
            if lexeme_id not in _lex_list:
                _lex_list.append(lexeme_id)
                created = True
            logger.info(
                f"snn_region: open-set concept '{concept}' → lexeme {lexeme_id} "
                f"(relay {relay_nid}→{out_nid})")
            return created
        except Exception as e:
            logger.warning(f"snn_region: open-set concept lexeme failed for '{concept}': {e}")
            return False

    def _suppress_concept_need_info(self, relay_nid: int) -> None:
        """need_info 污染治理：削弱概念中继→need_info 误导连接。

        need_info（动态输出槽 100+）是"信息请求"而非业务结论，不应作为
        默认赢家碾压 reject/escalate 等实质决策。历史反馈可能过度强化
        概念中继→need_info 边（如 218→100 w=1.5、221→100 w=1.14），
        导致概念信号被 need_info 劫持。每次概念注册/激活都削弱一次，
        覆盖学习强化。
        """
        try:
            need_nid = self._decision_to_output_neuron("need_info")
            if need_nid is None:
                return  # need_info 未注册，无可抑制
            conn = self.snn.out_edges.get(relay_nid, {}).get(need_nid)
            if conn is not None and conn.weight > 0:
                old_w = conn.weight
                conn.weight = min(old_w, 0.05)  # 削弱到接近零（保留可塑性）
                self._stats["need_info_suppressed"] = \
                    self._stats.get("need_info_suppressed", 0) + 1
                logger.info(
                    f"snn_region: suppress concept→need_info {relay_nid}→{need_nid} "
                    f"w={old_w:.3f}→{conn.weight:.3f}")
        except Exception as e:
            logger.warning(f"snn_region: need_info suppress failed: {e}")

    def _apply_pretrain_seed(self, concept: str, relay_nid: int) -> None:
        """P3 概念预训练种子：匹配概念名 → 目标决策，预置中继→输出连接。

        这是先验语义种子：常见概念（danger→escalate、approval→auto_approve、
        rejection→reject）已知语义方向，首次出现即预置正确输出连接，
        让概念立即引导决策，不依赖真实反馈积累。

        连接存在时不覆盖（尊重已学习权重）；不存在时以初始权重预置。
        """
        try:
            # 2026-12-29 修复：relay_nid < 0 表示中继 ID 撞车（_ensure_concept_channel
            # 置 -1，中继区已被概念槽占用），此时既没有中继神经元也没有中继边。
            # 原来只查了上界，于是每次推理都对 -1 调 connect(-1, 37)（snn.connect
            # 对 src<0 直接返回 False）→ 白算 + 每次刷 "concept pretrain seed
            # 'chitchat' → chat (relay -1→37)" 日志 + concept_pretrain_applied 虚增。
            if not concept or relay_nid < 0 or relay_nid >= self.snn.num_neurons:
                return
            c = concept.lower()
            target_decision = None
            # 精确匹配优先
            if c in _CONCEPT_PRETRAIN_SEEDS:
                target_decision = _CONCEPT_PRETRAIN_SEEDS[c]
            else:
                # 模糊匹配：概念名包含种子关键字（如 "fire_alarm" 含 "fire"）
                for pattern, dec in _CONCEPT_PRETRAIN_SEEDS.items():
                    if pattern in c:
                        target_decision = dec
                        break
            if target_decision is None:
                return
            target_output = self._decision_to_output_neuron(target_decision)
            if target_output is None:
                return
            # 预置连接：目标输出未连 → 以预训练权重新建；
            # 已存在但权重低于预训练基线（基线网络可能只有 0.9，
            # 不足以触发输出阈值 1.0）→ 提升到预训练基线。
            # 语义先验种子应保证目标输出能触发，不依赖历史弱连接。
            existing = None
            if relay_nid in self.snn.out_edges:
                existing = self.snn.out_edges.get(relay_nid, {}).get(target_output)
            if existing is None or existing.weight < _CONCEPT_PRETRAIN_CONN_WEIGHT:
                if existing is not None:
                    existing.weight = _CONCEPT_PRETRAIN_CONN_WEIGHT
                else:
                    self.snn.connect(relay_nid, target_output,
                                     weight=_CONCEPT_PRETRAIN_CONN_WEIGHT, step=1)
                # 同时预置 concept_decision_weights（供 _decode_output 融合参考）
                cdw = self._stats.setdefault("concept_decision_weights", {})
                entry = cdw.setdefault(c, {})
                # 根据目标决策选择通道
                channel = "urg" if target_decision in ("escalate", "flag") else "mag"
                if channel not in entry:
                    entry[channel] = 0.6 if channel == "urg" else 0.5
                self._stats["concept_pretrain_applied"] = \
                    self._stats.get("concept_pretrain_applied", 0) + 1
                logger.info(
                    f"snn_region: concept pretrain seed '{concept}' → {target_decision} "
                    f"(relay {relay_nid}→{target_output})")
            # P3 强化：抑制概念中继→非目标决策输出误导连接（每次调用都执行，
            # 不只新建连接时——历史连接的误导也可能存在）。
            # 动态输出槽 need_info(100+) 或冲突决策（escalate/auto_approve）
            # 可能被历史反馈强化，劫持概念信号（如 rejection 场景 escalate
            # 碾压 reject）。预训练种子的语义先验应压制这种误导：削弱中继→
            # 非目标输出连接，让正确决策输出（reject/escalate/auto_approve）胜出。
            self._suppress_off_target_drive(relay_nid, c, target_decision)
        except Exception as e:
            logger.warning(f"snn_region: pretrain seed failed for '{concept}': {e}")

    def _suppress_off_target_drive(self, relay_nid: int, concept: str,
                                   target_decision: str) -> None:
        """抑制概念中继→非目标决策输出的误导连接（P3 强化）。

        动态输出槽（need_info 100+ 或冲突决策 escalate/reject）可能
        因历史反馈被强化，导致概念信号被错误决策劫持（如 rejection→
        reject 被 escalate 碾压）。预训练种子的语义先验应压制这种误导，
        让概念中继不再驱动非目标输出，改由目标决策输出承接。
        """
        try:
            if relay_nid not in self.snn.out_edges:
                return
            # 所有业务输出神经元 ID（固定 + 动态）
            output_ids = list(self._OUTPUT_NEURONS)
            for act in self.output_registry.all_actions().values():
                if act not in output_ids:
                    output_ids.append(act)
            for out_nid in output_ids:
                dec = self._decision_for_output(out_nid)
                if dec is None or dec == target_decision:
                    continue  # 目标决策保留，非目标才抑制
                # P0 修复：跳过语块槽（lexeme:xxx）。语块槽是聊天回复生成
                # 通道（chat_reply），不是业务决策输出——被 off-target 抑制
                # 压到 0.05 会让 query 概念无法在 SNN 内部驱动正确语块，
                # 只能靠降级兜底。语块槽应保留预训练权重，让意图→语块
                # 在神经竞争层真实胜出（用户要求 SNN 自己学）。
                if isinstance(dec, str) and dec.startswith(LEXEME_ACTION_PREFIX):
                    continue
                conn = self.snn.out_edges.get(relay_nid, {}).get(out_nid)
                if conn is not None:
                    # 削弱误导连接（权重×0.3，不低于下限），不删除保留可塑性
                    old_w = conn.weight
                    conn.weight = max(0.05, min(conn.weight, old_w * 0.3))
                    self._stats["off_target_suppressed"] = \
                        self._stats.get("off_target_suppressed", 0) + 1
                    logger.info(
                        f"snn_region: suppress off-target drive relay {relay_nid}→{out_nid} "
                        f"w={old_w:.3f}→{conn.weight:.3f} "
                        f"(concept '{concept}', target {target_decision})")
        except Exception as e:
            logger.warning(f"snn_region: off-target suppress failed: {e}")

    def _compute_prediction_error(self, outputs: Dict[int, bool]) -> Optional[Dict[str, Any]]:
        """P3 预测编码：概念中继放电 → 预测输出层放电强度，与实际对比。

        生成模型/预测编码的核心：概念层（220+ 经中继 230+）是高层表征，
        应能预测核心输出层（32-37 + 动态输出槽）的期望激活。预测误差低 =
        概念层能预测输出 = 网络内生自洽（替代外部 shadow 事后对比）。

        预测模型：对每个输出神经元 o，预测强度 = Σ(概念中继 c 放电 × 连接权重)。
        实际：输出神经元是否放电（last_fire_time>=0）。
        预测误差 = 1 - (预测最强输出与实际放电输出的匹配度)。

        不改决策，纯观测——记录到 _stats 供 readiness 内生 teacher_aligned。
        """
        try:
            # 1. 概念中继实际放电（2026-12-29 A：只认真实中继集合 + 本窗口
            #    「放过电」。旧扫描区间 [230, num_neurons) 会把概念槽/隐藏层
            #    全算成中继；且 `last_fire_time >= 0` 是「曾经放过电」，跨轮
            #    累积 → 预测分布退化成所有概念的混合，误差恒 ~0.6。
            _cur_t = getattr(self.snn, "time", 0)
            concept_relay_fired = [
                nid for nid in self._concept_relay_ids
                if nid < self.snn.num_neurons
                and self.snn.neurons[nid].last_fire_time >= 0
                and (_cur_t - self.snn.neurons[nid].last_fire_time) <= 10
                and not _is_expression_mode_slot(nid)
            ]
            if not concept_relay_fired:
                return None  # 无概念激活，无预测可算

            # 2. 输出神经元全集（固定 32-37 + 动态注册槽）
            outputs_list = list(self._OUTPUT_NEURONS)
            for nid in self.output_registry.all_actions().values():
                if nid not in outputs_list and nid < self.snn.num_neurons:
                    # 读出槽（logic_bit）不算「被预测的输出」：它没有中继→槽的
                    # 预测边（predicted 恒 0），放进来只会摊薄 recall。
                    if self._decision_for_output(nid) in _STRUCTURAL_DECISIONS:
                        continue
                    outputs_list.append(nid)

            # 3. 预测强度：概念中继放电经连接权重线性组合
            #    【2026-12-29 A】只计「真实预测边」（权重 ≥ 阈值）。
            #    抑制路径 `_suppress_off_target_drive` 会把非目标输出压到
            #    0.05 下限（保可塑性），这些是抑制残留不是预测——计进去会
            #    把概率质量摊到几十个动态槽上，match_prob 被稀释到 ~0.45。
            #    阈值可用 env BRAIN_PRED_MIN_WEIGHT 覆盖（诊断用，设 0 即旧口径）。
            _pred_min_w = _pred_min_weight()
            predicted: Dict[int, float] = {}
            for out_nid in outputs_list:
                pred = 0.0
                for c_nid in concept_relay_fired:
                    conn = self.snn.out_edges.get(c_nid, {}).get(out_nid)
                    if conn is not None and conn.weight >= _pred_min_w:
                        pred += max(0.0, conn.weight)
                predicted[out_nid] = pred

            # 4. 预测概率分布（softmax 归一化）
            total_pred = sum(predicted.values())
            if total_pred <= 0:
                return None
            pred_probs = {o: predicted[o] / total_pred for o in predicted}

            # 5. 实际输出放电（one-hot，仅本窗口内放电的输出）
            #    2026-12-29 A 同源缺陷修复：旧判据 `last_fire_time >= 0` 是
            #    「曾经放过电」，跨轮累积 → actual_fired 越滚越大，match_prob
            #    被摊薄，误差恒 ~0.55（teacher_aligned 掉到 0.4）。改为与
            #    中继侧一致的 10 步窗口，只认本轮真实输出。
            actual_fired = [
                nid for nid in outputs_list
                if nid < len(self.snn.neurons)
                and self.snn.neurons[nid].last_fire_time >= 0
                and (_cur_t - self.snn.neurons[nid].last_fire_time) <= 10
            ]
            if not actual_fired:
                return None  # 无实际输出，预测误差不可算

            # 6. 预测误差：预测概率分布 vs 实际 one-hot 的 1 - 匹配概率
            #    2026-12-30 口径修正（P3）：旧 match_prob 只测 precision ——
            #    实际放电输出在预测分布中的总概率。predicted 候选全放电就是
            #    1.0 → error 0 → teacher_aligned 1.0（熟输入「你好」实测：
            #    predicted 12 个全中，但 actual 17 个里有 5 个没被预测到）。
            #    改为 precision × recall 的 F1：
            #      precision = Σ pred_probs[o] for o in actual_fired
            #      recall    = |actual ∩ predicted| / |actual|
            #    「预测了但没放电」（precision 低）与「放电了但没预测」（recall 低）
            #    都会被惩罚。BRAIN_PRED_F1=0 可回退旧口径（诊断用）。
            precision = sum(pred_probs.get(o, 0.0) for o in actual_fired)
            _actual_set = set(actual_fired)
            _pred_set = {o for o in predicted if predicted[o] > 0}
            recall = (len(_actual_set & _pred_set) / len(_actual_set)
                      if _actual_set else 0.0)
            if os.environ.get("BRAIN_PRED_F1", "1") != "0":
                match_prob = (2.0 * precision * recall / (precision + recall)
                              if (precision + recall) > 0 else 0.0)
            else:
                match_prob = precision
            prediction_error = max(0.0, min(1.0, 1.0 - match_prob))

            # 7. 预测 top-1 与实际 top-1 是否一致（决策级匹配）
            pred_top = max(pred_probs, key=pred_probs.get)
            actual_top = max(actual_fired, key=lambda o: predicted.get(o, 0.0))
            top_match = pred_top == actual_top

            return {
                "prediction_error": round(prediction_error, 4),
                "concept_relay_fired": len(concept_relay_fired),
                "pred_top": pred_top,
                "actual_top": actual_top,
                "top_match": top_match,
                "match_prob": round(match_prob, 4),
                "precision": round(precision, 4),
                "recall": round(recall, 4),
                "pred_n_pos": sum(1 for v in predicted.values() if v > 0),
                "pred_top_prob": round(pred_probs.get(pred_top, 0.0), 4),
                "pred_second_prob": round(
                    sorted(pred_probs.values(), reverse=True)[1], 4
                ) if len(pred_probs) > 1 else 0.0,
                "actual_n": len(actual_fired),
            }
        except Exception:
            return None

    def _learn_prediction_error(self, signal: NeuralSignal, target_output: int, correct_decision: str) -> dict:
        """P3 预测误差学习（自监督，训练路径）。

        概念中继放电 → 预测输出层。预测误差驱动概念中继→输出权重调整：
        - 教师输出（correct_decision 对应）是目标，概念中继→教师输出边巩固
        - 预测但非教师的输出边削弱（预测落空纠偏）
        - 预测误差大 = 学习信号强；误差小 = 巩固现有映射

        生物对应：预测误差学习（Hebbian × 误差）。只调概念中继→真实输出
        （32-37 + 动态槽）边，不碰核心区/隐藏层——保护精确放电组合。

        安全约束：
        - 学习率保守（eta_pred），只调概念→输出预测层边
        - 权重钳制 [0, max_weight]（预测层边应为正权重）
        """
        result = {"ok": False, "updated": 0, "reason": "no_concept_relay"}
        try:
            # 1. 概念中继实际放电（2026-12-29 A：只认真实中继集合 + 本窗口）
            _cur_t = getattr(self.snn, "time", 0)
            concept_relay_fired = [
                nid for nid in self._concept_relay_ids
                if nid < self.snn.num_neurons
                and self.snn.neurons[nid].last_fire_time >= 0
                and (_cur_t - self.snn.neurons[nid].last_fire_time) <= 10
                and not _is_expression_mode_slot(nid)
            ]
            # 若无放电（训练前无推理或概念未激活），主动用 _text_to_concepts
            # 驱动概念中继放电——训练路径必须让概念层真实参与，误差学习才有效。
            if not concept_relay_fired:
                text = (signal.payload or {}).get("text", "")
                if text:
                    concepts = _text_to_concepts(text)
                    for concept, act in concepts.items():
                        if act <= 0.05:
                            continue
                        c_nid = self.concept_registry.get(concept)
                        if c_nid is None:
                            continue
                        relay_nid = self._concept_relay_nid(c_nid)
                        if relay_nid >= 0:
                            self.snn.neurons[relay_nid].last_fire_time = self.snn.time
                            concept_relay_fired.append(relay_nid)
            if not concept_relay_fired:
                return result

            # 2. 输出神经元全集
            outputs_list = list(self._OUTPUT_NEURONS)
            for nid in self.output_registry.all_actions().values():
                if nid not in outputs_list and nid < self.snn.num_neurons:
                    outputs_list.append(nid)
            if target_output not in outputs_list:
                outputs_list.append(target_output)

            # 3. 预测强度（概念中继放电经连接权重线性组合）
            #    与 _compute_prediction_error 同口径：抑制残留边（0.05 下限）
            #    不计为预测，否则 teacher_prob 被摊薄、误差恒被高估。
            _pred_min_w = _pred_min_weight()
            predicted: Dict[int, float] = {}
            for out_nid in outputs_list:
                pred = 0.0
                for c_nid in concept_relay_fired:
                    conn = self.snn.out_edges.get(c_nid, {}).get(out_nid)
                    if conn is not None and conn.weight >= _pred_min_w:
                        pred += max(0.0, conn.weight)
                predicted[out_nid] = pred

            # 4. 预测概率分布
            total_pred = sum(predicted.values())
            if total_pred <= 0:
                return result
            pred_probs = {o: predicted[o] / total_pred for o in predicted}

            # 5. 教师输出在预测分布中的概率（误差 = 1 - 教师预测概率）
            teacher_prob = pred_probs.get(target_output, 0.0)
            error = max(0.0, min(1.0, 1.0 - teacher_prob))

            # 6. 学习率（保守，可 env 覆盖）
            eta = float(self.snn.pred_learning_rate)
            if eta <= 0:
                return {"ok": False, "updated": 0, "reason": "pred_learning_disabled"}

            # 7. 误差驱动更新：
            #    教师输出巩固（error 大→强巩固，error 小→轻巩固）
            #    预测非教师输出削弱（只削弱预测概率高的，防误伤）
            updated = 0
            for c_nid in concept_relay_fired:
                # 巩固教师输出边
                conn = self.snn.out_edges.get(c_nid, {}).get(target_output)
                if conn is not None and conn.weight < self.snn.max_weight:
                    # 巩固增量：error 大（预测差）→ 更强巩固
                    conn.weight = min(
                        self.snn.max_weight,
                        conn.weight + eta * (1.0 + error))
                    updated += 1
                elif conn is None:
                    # 概念中继→教师输出无连接：突触发生（建立预测路径）
                    if c_nid < self.snn.num_neurons:
                        self.snn.connect(c_nid, target_output,
                                         weight=eta * 2.0, step=1)
                        updated += 1

                # 削弱预测非教师输出边（预测落空纠偏）
                for out_nid, prob in pred_probs.items():
                    if out_nid == target_output:
                        continue
                    if prob < 0.1:  # 预测概率低的不动
                        continue
                    conn = self.snn.out_edges.get(c_nid, {}).get(out_nid)
                    if conn is not None and conn.weight > 0:
                        # 削弱：预测错→减权重（只减正权重，保号）
                        conn.weight = max(
                            0.0,
                            conn.weight - eta * error * prob * conn.weight)
                        updated += 1

            result = {
                "ok": True,
                "updated": updated,
                "prediction_error": round(error, 4),
                "teacher_prob": round(teacher_prob, 4),
                "concept_relay_fired": len(concept_relay_fired),
            }
            self._stats["pred_learning_count"] = self._stats.get("pred_learning_count", 0) + 1
            self._stats["pred_learning_error_last"] = round(error, 4)
        except Exception as e:
            result = {"ok": False, "updated": 0, "reason": f"error: {e}"}
        return result

    def _inhibition_participation(self, input_neurons: list[int]) -> float:
        """抑制参与度（坑4 修复：原硬编码 0.0 死特征）。

        定义：本轮激活的输入神经元集合中，其入边里负权重（抑制）边的占比。
        - 输入神经元若收到较多抑制入边 → 该任务结构高度依赖抑制调制。
        - 读 SNN 静态拓扑（in_edges[target][source].weight < 0），非运行时临时态。

        返回 0~1（0 = 无抑制入边，1 = 全抑制入边）。无输入/无网络 → 0.0。
        """
        try:
            snn = self.snn
            if snn is None or not input_neurons:
                return 0.0
            total = 0
            neg = 0
            for nid in input_neurons:
                if nid >= snn.num_neurons:
                    continue
                ie = snn.in_edges.get(nid)
                if not ie:
                    continue
                for _src, conn in ie.items():
                    total += 1
                    try:
                        if conn.weight < 0:
                            neg += 1
                    except Exception:
                        pass
            if total == 0:
                return 0.0
            return min(1.0, neg / total)
        except Exception:
            return 0.0

    def _concept_boost_max_id(self) -> Optional[int]:
        """概念中继加成的**兼容**上界（仅离线扫参用，默认 None）。

        2026-12-29 A 修复后，「是不是概念中继」改为集合成员判定
        （`src_nid in self._concept_relay_ids`），不再需要按 id 区间推导上界
        ——中继 id 已经不在 230..550，而在网络尾部动态分配。
        此函数仅为 `BRAIN_CONCEPT_BOOST_MAX_ID` 显式给值时的离线扫参保留：
        设置后 `_fired_lexeme_scores` / `_legacy_drive` 会把 [230, 该值] 内的
        id 也按中继计分（等价旧行为）。生产不设 → None → 只认真实中继。
        """
        if _CONCEPT_BOOST_MAX_ID_ENV:
            try:
                return int(_CONCEPT_BOOST_MAX_ID_ENV)
            except (TypeError, ValueError):
                logger.warning(
                    "snn_region: invalid BRAIN_CONCEPT_BOOST_MAX_ID=%r, ignored",
                    _CONCEPT_BOOST_MAX_ID_ENV)
        return None

    def _need_info_penalty(self) -> float:
        """need_info 竞争分惩罚系数（BRAIN_NEED_INFO_PENALTY，默认 0.4）。"""
        raw = _NEED_INFO_PENALTY_ENV
        if not raw:
            return _NEED_INFO_PENALTY
        try:
            val = float(raw)
        except (TypeError, ValueError):
            logger.warning(
                "snn_region: invalid BRAIN_NEED_INFO_PENALTY=%r, using %.2f",
                raw, _NEED_INFO_PENALTY)
            return _NEED_INFO_PENALTY
        if not (0.0 < val <= 5.0):
            logger.warning(
                "snn_region: BRAIN_NEED_INFO_PENALTY=%r out of (0,5], "
                "using %.2f", raw, _NEED_INFO_PENALTY)
            return _NEED_INFO_PENALTY
        return val

    def _legacy_drive(self, out_nid: int, hidden_source_ids: set) -> float:
        """legacy 竞争分的 drive 部分（前驱放电 × 权重 × 2.0 + 概念加成）。

        抽成独立方法是为了让 f1/f6 与 legacy **共用同一份** drive 口径：
        三种模式的唯一差异必须只在「膜电位怎么取」（末帧 / 峰值 / 学习读出），
        否则 A/B 对比不干净——曾把 drive 在两处各写一遍，f1 模式下 drive 被
        累加两次，分数虚高一倍。
        """
        d = 0.0
        _boost_max = self._concept_boost_max_id()
        for src_nid in hidden_source_ids:
            conn = self.snn.out_edges.get(src_nid, {}).get(out_nid)
            if conn is None:
                continue
            # ── 缺陷 A：抑制源的符号反转（开关默认关）──────────
            # 动力学（snn.py step）：抑制性源的到达事件走
            # `_inhibitory_inputs[tgt] += abs(weight)`，
            # effective = membrane - inhibitory_input → 压制目标。
            # 解码此前 `score += conn.weight * drive` 却把同一条
            # 正权边当作「支持」。打开开关后按抑制语义处理。
            _is_inh_src = False
            if _DECODE_INH_SIGN:
                try:
                    _is_inh_src = (
                        self.snn.neurons[src_nid].neuron_type
                        == NeuronType.INHIBITORY)
                except Exception:
                    _is_inh_src = False
                if _is_inh_src and _DECODE_INH_SIGN_MODE != "neg":
                    continue  # skip 策略：抑制源不计入竞争分
            drive = 2.0
            # 概念中继是语义控制信号，驱动加成。
            # 2026-12-29 A：判据改为「集合成员」——真实中继 id 在尾部
            # （> num_neurons 起点），旧的 `src_nid >= 230` 区间判据会命中
            # 全网 99.5% 的 nid。_boost_max 仅为离线扫参的显式上界。
            if (src_nid in self._concept_relay_ids
                    or (_boost_max is not None
                        and _CONCEPT_RELAY_BASE <= src_nid <= _boost_max)):
                drive *= _CONCEPT_DRIVE_BOOST
                if conn.weight > _CONCEPT_PRETRAIN_CONN_WEIGHT:
                    drive *= _CONCEPT_LEARNED_DRIVE_BONUS
            if _is_inh_src:
                # neg 策略：镜像动力学 effective = membrane - inh，
                # 用 -abs(w) 计入（权重符号在抑制源上无意义，
                # 动力学取的就是 abs）。
                d -= abs(conn.weight) * drive
            else:
                d += conn.weight * drive
        return d

    def _slot_scores(self, fired_outputs: List[int],
                     hidden_source_ids: set,
                     window_fires: Optional[Dict[int, int]] = None) -> Dict[int, float]:
        """按当前读出模式计算各输出槽的竞争分。

        ── 三种模式（BRAIN_READOUT）────────────────────────────────
        legacy：生产原行为。`membrane[-1]`（末帧）+ 一次性 drive + argmax。
                默认值，保证零回归。本函数对 legacy 返回 {}（调用方走原路径）。
        f1    ：连续峰值。`max_t(membrane)` 替代末帧。固定公式、无参数、
                无训练，可立即上线。唯一改动是「末帧 vs 峰值」这一处口径。
        f6    ：可学习线性读出。把 6×10 轨迹（+drive）投到 6 个决策分。
                无权重文件时**自动回退 f1**，所以上线代码不会让未训练
                的系统变差。

        ── 为什么末帧是错的 ────────────────────────────────────
        输出层是单次脉冲：放电后 `membrane = 0.0`（snn.py update_firing）。
        所以 `membrane[-1]` 在决策最确定的时刻读到的恰好是 0，把信号抹掉。
        峰值保留「曾经冲到多高」= 决策的确定程度。

        ── 数字口径（务必区分）──────────────────────────────────
        离线 5 类样本内 CV：legacy bal 0.2086 → f1 0.2945 → f6 0.4196。
        生产 3 类固定公式实测：legacy bal 0.3292 → f1 0.3519（+0.02）。
        f6 的 +0.211 需要监督训练才能拿到，且是样本内 CV 非泛化。
        """
        mode = _readout_mode()
        if mode == "legacy":
            return {}  # 调用方走原逻辑，本函数不参与

        traj = getattr(self.snn, "_last_slot_trajectory", None)
        if not traj:
            # 未采集轨迹（BRAIN_CAPTURE_TRAJECTORY 未开）：返回 {} 让调用方
            # 走 legacy 原路径。不返回全零分——那会让所有槽同分，argmax 退化成
            # 「取列表第一个」，是比不启用更糟的静默错误。
            return {}

        import numpy as _np
        from services.brain import trajectory_readout as _tr
        mat = _tr.trajectory_to_matrix(traj)
        drives = _np.asarray([self._legacy_drive(o, hidden_source_ids)
                              for o in fired_outputs], dtype=_np.float64)

        if mode == "f6":
            ro = _tr.load_readout(_default_brain_config_dir())
            if ro is not None:
                out = {}
                for i, o in enumerate(fired_outputs):
                    col = _SLOT_INDEX.get(o)
                    if col is None:
                        continue
                    sc = ro.predict_scores(mat, drives[i:i + 1])
                    if sc is not None:
                        out[o] = float(sc[0, col])
                if out:
                    return out
            # 无权重文件 → 回退 f1（不是报错：上线代码须能在未训练时工作）

        # f1：峰值膜 + drive，按槽顺序对齐
        out = {}
        for i, o in enumerate(fired_outputs):
            col = _SLOT_INDEX.get(o)
            if col is None:
                continue
            peak = float(_np.max(mat[:, col])) if mat.size else 0.0
            out[o] = max(0.1, peak) + float(drives[i])
        return out

    def _fired_math_concepts(self, active: List[int]) -> Optional[Dict[str, float]]:
        """本次推理里放电的数学概念槽 → {概念名: 归一化强度}。

        只读不写：不改拓扑、不改权重、不触发学习。用于把「SNN 认为
        这是什么运算」暴露给上层，而不是让上层自己去猜文本。

        归一化强度 = 该槽在本次窗口内的放电次数 / 五个数学槽的最大次数，
        窗口内只放一次电时全部为 1.0（二值语义）。
        """
        if not self._math_perception_enable:
            # 未启用 = 没参与（不是「SNN 说不是算式」）：返回 None 让上层走规则 solve。
            return None  # type: ignore[return-value]
        try:
            from services.brain import math_trainer as _mt
        except Exception:
            return None  # type: ignore[return-value]
        # ── 未训练 = 「不知道」，不是「不是算式」（2026-12-26）──
        # 运算符→概念的选择性权重从 OP_INIT_WEIGHT(0.15) 亚阈值起步，必须
        # 由 math_trainer.train() 学上来。若在未训练的网络上传空 dict，
        # 上层会读成「SNN 说这不是算式」→ 算术功能整个失效（原本正则
        # solve 是能用的）。所以未训练时返回 None（未知），让上层走老路径。
        # 判据：任一运算符权重已离开初始值即视为已训练——train() 只改
        # 这些边的权重，不写额外标记，所以存档本身就是训练状态。
        try:
            _w = _mt.op_weights(self.snn) or {}
            if not any(float(v) > _mt.OP_INIT_WEIGHT + 0.01
                       for v in _w.values()):
                return None  # type: ignore[return-value]
        except Exception:
            return None  # type: ignore[return-value]
        # ── 本帧没注入数学感知槽 = 「没参与」，不是「不是算式」（2027-01-01）──
        # `_encode_signal` 只在 sig_type ∈ {text, chat} 时注入数学槽（24000+）；
        # /ask 的 user_request 等其它类型不注入 → 概念槽永远不会放电。
        # 此前这里返回 {}，被 chat 的三态门读成「SNN 说这不是算式」→
        # 跳过算术分支 → 问「3加5等于几」回语块「你好呀」、bits_match=null
        # （§8.18 实调暴露）。返回 None（未知）让上层走老路径（规则 solve）。
        if not getattr(self, "_last_math_slots", None):
            return None  # type: ignore[return-value]
        if not active:
            return {}
        act_set = set(active)
        fired: Dict[str, float] = {}
        for cname, nid in _mt.CONCEPT_NID.items():
            if nid in act_set and nid < len(self.snn.neurons):
                fired[cname] = 1.0
        return fired

    def _decode_output(self, outputs: Dict[int, bool],
                        active: List[int],
                        window_fires: Optional[Dict[int, int]] = None) -> Optional[CognitionResult]:
        """将 SNN 输出解码为 CognitionResult。

        window_fires：决策窗口（≤10 步）的累积放电统计，作为观测数据传入。
        实测：输出层是单次脉冲（放电后不应期+膜电位清零，无法在窗口内再次放电），
        放电率编码判据（fires>=2）不适用——故不做决策降权，仅保留观测供调试。

        多输出时不直接全部采信:按当前激活/膜势强的前驱连接强度排序,
        选择最强输出,并把竞争输出写入 memory_updates 供调试。
        """
        # 时钟读出消费者（记账型，2026-12-31）：每次解码记 1 窗 208 的读出账本
        # （不改 decision / confidence；无输出提前返回也照记，见 _record_clock_readout）。
        _clock_rd = self._record_clock_readout(active, window_fires)
        # 逻辑位读出账本（记账型，2027-01-01）：本窗 O 是否放电 → bit 0/1。
        # 同样只记账，不改 decision / confidence。
        _bit_rd = self._record_logic_bit_readout(active, window_fires)
        # 整合结构账本（2027-01-01 Phase 1+2）：G 亮否 ∧ 哪个数字字槽亮。
        # 同样只记账（decision 改写见下方 BRAIN_BIND_RESULT 档）。
        _bind_rd = self._record_bind_readout(active, window_fires)
        # 检查输出神经元是否在推理期间放电过(last_fire_time >= 0)
        # 注意:放电后 membrane 会重置为 0,不能用 membrane > 0 判断
        # 同时包含 outputs dict 标记 + 所有 last_fire_time>=0 的输出神经元。
        # 关键:概念中继(230+)驱动的输出(如 33 reject)可能在 step() 返回的
        # outputs dict 里未被捕获(放电时序在循环 break 之后),必须用
        # last_fire_time 兜底确保概念槽特异性学习参与竞争。
        fired_outputs = [nid for nid, v in outputs.items() if v]
        # 始终合并 last_fire_time>=0 的输出神经元（不只在空时兜底）
        all_output_neurons = list(self._OUTPUT_NEURONS)
        for nid in self.output_registry.all_actions().values():
            if nid not in all_output_neurons:
                all_output_neurons.append(nid)
        fired_outputs = list(dict.fromkeys(fired_outputs + [
            nid for nid in all_output_neurons
            if nid < len(self.snn.neurons) and self.snn.neurons[nid].last_fire_time >= 0
        ]))
        if not fired_outputs:
            return None

        strengths: Dict[int, float] = {}
        # 前驱源：所有已放电的非输入/非输出神经元（隐藏层 16-31 + 中继层 210+/230+）
        # 扩展中继层：概念槽/连续通道经中继驱动输出时，正确计入竞争分
        # （原只含 16-31，概念中继 230 不计入 → 概念驱动输出无法胜出）
        hidden_source_ids = set(
            n.id for n in self.snn.neurons
            if n.last_fire_time >= 0
            and n.neuron_type not in (NeuronType.INPUT, NeuronType.OUTPUT)
        )
        # 窗口口径开关（BRAIN_COMPETE_WINDOW=1，默认关，零回归）：
        # 只保留本窗（≤10 步）放过电的驱动源——历史累积源不再给竞争分加分，
        # 位读出槽（2.5 分）才有量级与业务输出同台（§8.11 / §8.15）。
        if _compete_window():
            try:
                _now = int(getattr(self.snn, "time", 0) or 0)
                hidden_source_ids = {
                    nid for nid in hidden_source_ids
                    if nid < len(self.snn.neurons)
                    and 0 <= (_now - self.snn.neurons[nid].last_fire_time)
                    <= _COMPETE_WINDOW_STEPS
                }
            except Exception:
                pass
        # 概念中继驱动加成：概念是语义记忆的直接激活（类似前额叶语义控制），
        # 应比感觉通路（档位槽隐藏层）更有决策话语权。
        # 若概念中继（`_concept_relay_ids` 集合成员）明确驱动某输出，不应被
        # 档位槽 escalate 路径压制——概念槽特异性学习（如 banana→reject）
        # 必须能胜出隐藏层主导。
        #
        # BRAIN_DECODE_INH_SIGN=1（默认关）：抑制性源的边不再给竞争分加分。
        # 概念加成判据：集合成员（2026-12-29 A），见 _legacy_drive。
        # drive 计算统一在 _legacy_drive（f1/f6 与 legacy 共用同一份口径）。

        # ── f1/f6 读出模式：整体替换竞争分计算 ──────────────────
        # 语义差异只在「膜电位怎么取」（末帧 vs 峰值 vs 学习读出），
        # drive 口径由 _legacy_drive 与 legacy 逐项一致。
        # 模式为 legacy 或未采集轨迹时返回空 dict → 走下面原逻辑。
        _slot_scores = self._slot_scores(fired_outputs, hidden_source_ids,
                                         window_fires=window_fires)

        for out_nid in fired_outputs:
            n = self.snn.neurons[out_nid]
            if _slot_scores:
                # f1/f6：_slot_scores 已含 drive，直接取分不再累加。
                score = float(_slot_scores.get(out_nid, 0.1))
            else:
                # legacy：末帧膜电位 + drive。
                # 末帧的语义问题（放电后清零，读到 0）保留不动——
                # 这是生产基线，改它就不是基线了。
                score = max(0.1, float(n.membrane or 0.0)) + \
                    self._legacy_drive(out_nid, hidden_source_ids)
            if score <= 0.1:
                for src in self.snn.neurons:
                    if src.last_fire_time >= 0 and src.id < 16:
                        conn = self.snn.out_edges.get(src.id, {}).get(out_nid)
                        if conn is not None:
                            score += conn.weight
            # need_info 污染治理：need_info 是"信息请求"而非业务结论，
            # 不应作为默认赢家碾压 reject/escalate 等实质决策。
            # 历史反馈过度强化了 need_info 槽（218→100 w=1.86 等），
            # 使其 score 碾压正确决策。施加结构惩罚（×0.6），
            # 让 need_info 只在信息真正不足且其他输出较弱时胜出。
            if self._decision_for_output(out_nid) == "need_info":
                score *= self._need_info_penalty()
            # 决策窗口（速率编码）：感受中继持续注入时输出层周期放电，
            # window_fires 记录窗口内放电次数。fires>=2 表示该输出被
            # 稳定激活（速率编码），给予竞争加成——感受中继驱动的
            # 正确决策（威胁/紧急强度越高越频繁放电）获得胜出优势。
            # 单脉冲场景（档位槽一次性注入，无感受信号）wf 全为 1，
            # 加成不触发（fires>=2 才加），保持既有 12/12 行为。
            if window_fires:
                wf = window_fires.get(out_nid, 0)
                if wf >= 2:
                    score *= (1.0 + _WINDOW_FIRE_BOOST * (wf - 1))
            strengths[out_nid] = score

        sorted_outputs = sorted(strengths.items(), key=lambda item: item[1], reverse=True)
        # 读出槽（logic_bit，2027-01-01）：参与竞争列表（可观测、独立计分），
        # 但**不当选**、也不计入 total_score —— 位读出是观测信号，不是业务决策；
        # 否则稀疏帧里「只有位槽放电」时 decision 会变成 logic_bit，污染 /ask；
        # 计入 total 也会白白摊薄 confidence。极端（全是读出槽）退化原行为。
        # 位值进决策开关（BRAIN_BIT_DECISION，默认 off）：见 _bit_decision_mode。
        _bit_mode = _bit_decision_mode()
        if _bit_mode == "win":
            # 放开读出槽当选：不按 _READOUT_ONLY_DECISIONS 过滤，读出槽与业务
            # 输出同台竞争（也计入 total_score / confidence）。
            #
            # 量级补齐（§8.19）：读出槽的竞争分只有 2.4（O→槽 1.2 × drive 2.0，
            # 1 个驱动源），业务输出是几百~上千个源累加（chat 2309~4246），
            # 同台竞争永远输（§8.18 A/B：win 12/12 不变）。win 档语义因此定为
            # 「本窗放电的读出槽（位=1）拥有最高决策权」：其分数抬到业务最高分
            # × margin（_bit_decision_margin，默认 1.05）；未放电（位=0）的读出槽
            # 保持原分，照常竞争（几乎不可能赢）。抬升前的原分留在账本
            # bits[i]["slot_score_raw"]，竞争列表显示的是实际用的抬升分。
            _margin = _bit_decision_margin()
            _top_biz = max(
                (sc for nid, sc in sorted_outputs
                 if self._decision_for_output(nid) not in _STRUCTURAL_DECISIONS),
                default=0.0)
            _bits = (_bit_rd.get("bits") or {}) if isinstance(_bit_rd, dict) else {}
            for _b in _bits.values():
                if not (isinstance(_b, dict) and _b.get("slot_fired")):
                    continue
                try:
                    _sn = int(_b["slot_nid"])
                except Exception:
                    continue
                if _sn not in strengths:
                    continue
                _raw = float(strengths.get(_sn, 0.0))
                _b["slot_score_raw"] = round(_raw, 3)
                strengths[_sn] = max(_raw, _top_biz * _margin)
            sorted_outputs = sorted(strengths.items(), key=lambda item: item[1], reverse=True)
            _eligible = list(sorted_outputs)
        else:
            _eligible = [(nid, sc) for nid, sc in sorted_outputs
                         if self._decision_for_output(nid) not in _STRUCTURAL_DECISIONS]
        _pick = _eligible or sorted_outputs
        top_nid, top_score = _pick[0]
        decision = self._decision_for_output(top_nid)
        if decision is None:
            return None

        # 位值直写决策槽（write）：本窗位读出 value != 0 → 不走竞争，
        # decision 直接写成 "bit:{value}"；原竞争胜者留档供审计。
        _decision_slot = None
        if _bit_mode == "write" and isinstance(_bit_rd, dict):
            try:
                _bit_val = int(_bit_rd.get("value") or 0)
            except Exception:
                _bit_val = 0
            if _bit_val:
                _decision_slot = {
                    "mode": "write",
                    "source": "logic_bit_readout",
                    "value": _bit_val,
                    "decision": f"{_BIT_DECISION_PREFIX}{_bit_val}",
                    "overrode": decision,
                    "overrode_neuron": top_nid,
                }
                decision = _decision_slot["decision"]
                try:
                    st = self._stats
                    st["bit_decision_overrides"] = int(
                        st.get("bit_decision_overrides", 0) or 0) + 1
                    st["bit_decision_last"] = _decision_slot
                except Exception:
                    pass

        # 整合输出（BRAIN_BIND_RESULT 默认 on；2027-01-01 Phase 1+2，
        # 2027-01-02 模板泛化 + 10-15）：账本选中某模板（G 亮 ∧ 数字字槽亮）
        # → 决策写成该模板的 bind:<X>（bind:result / bind:sum），整句
        # （「结果是 十二」「一共 八」）由表达层按本窗放电槽拼出，见
        # _attach_bind_reply；原竞争胜者留档供审计。
        if (_bind_result_enabled() and isinstance(_bind_rd, dict)
                and _bind_rd.get("decision") and _bind_rd.get("text")):
            _decision_slot = {
                "mode": "bind",
                "source": "bind_readout",
                "template": _bind_rd.get("template"),
                "digit": _bind_rd.get("digit"),
                "digit_value": _bind_rd.get("digit_value"),
                "text": _bind_rd.get("text"),
                "decision": _bind_rd.get("decision"),
                "overrode": decision,
                "overrode_neuron": top_nid,
            }
            decision = str(_decision_slot["decision"])
            try:
                st = self._stats
                st["bind_result_overrides"] = int(
                    st.get("bind_result_overrides", 0) or 0) + 1
                st["bind_result_last"] = _decision_slot
                _tov = st.get("bind_template_overrides")
                if not isinstance(_tov, dict):
                    _tov = st["bind_template_overrides"] = {}
                _tname = str(_bind_rd.get("template") or "result")
                _tov[_tname] = int(_tov.get(_tname, 0) or 0) + 1
            except Exception:
                pass

        total_score = sum(max(0.0, score) for _, score in _pick)
        confidence = 0.35
        if total_score > 0:
            confidence += min(0.45, top_score / total_score * 0.65)
        if len(_pick) == 1:
            confidence += 0.1
        confidence = round(min(1.0, max(0.0, confidence)), 3)
        # 位读出账本补上「专属读出槽」的独立竞争分（可观测；不进 decision）
        # 每 bit 一条读出：每位读出槽各记各的 slot_score（bits[i]["slot_score"]），
        # 顶层 slot_nid/slot_score 仍是 bit3 的（兼容旧消费者）。
        try:
            if isinstance(_bit_rd, dict) and _bit_rd:
                for _idx, _b in (_bit_rd.get("bits") or {}).items():
                    try:
                        _b["slot_score"] = round(
                            float(strengths.get(int(_b["slot_nid"]), 0.0)), 3)
                    except Exception:
                        continue
                _bit_rd["slot_nid"] = _LOGIC_BIT_SLOT_OUT_NID
                _bit_rd["slot_score"] = round(
                    float(strengths.get(_LOGIC_BIT_SLOT_OUT_NID, 0.0)), 3)
        except Exception:
            pass

        competition = [
            {"output_neuron": nid, "decision": self._decision_for_output(nid), "score": round(score, 3)}
            for nid, score in sorted_outputs
        ]
        fired_outputs_serializable = [
            {"output_neuron": nid, "decision": self._decision_for_output(nid), "score": round(score, 3)}
            for nid, score in sorted_outputs
        ]

        return CognitionResult(
            reasoning_level=3,  # 类 L3 级别
            confidence=confidence,
            decision=decision,
            reasoning=f"SNN 脉冲推理: 激活神经元={active[:10]}, 输出={fired_outputs_serializable}",
            actions=[Action(type=decision, reason="SNN 脉冲神经网络推理")],
            memory_updates={
                "snn_active": active,
                "snn_outputs": outputs,
                "snn_competition": competition,
                "snn_selected": top_nid,
                # 数学概念槽放电（BRAIN_MATH_PERCEPTION=1 时才有内容）。
                # 这是 SNN 自己对「算式属于哪类运算」的判断，供上层
                # （chat 路由）决定是否采信——不是算术引擎的结果。
                # 空 dict = 本次推理没有数学概念放电（普通对话）。
                "math_concepts": self._fired_math_concepts(active),
                # 时钟读出消费者（记账型，2026-12-31）：208 的读出账本。
                # 只观测，不参与打分/置信度；上层（chat 路由/看板/调试）可读。
                "clock_readout": _clock_rd,
                # 逻辑位读出账本（记账型，2027-01-01）：本窗 O 放电 → bit=1。
                # 只观测；O→37 的驱动走竞争分（_legacy_drive），不在这里加权。
                "logic_bit_readout": _bit_rd,
                # 整合结构账本（2027-01-01 Phase 1+2）：G 亮否 ∧ 数字字槽。
                "bind_readout": _bind_rd,
                # 位值写决策槽留档（BRAIN_BIT_DECISION=write 且本窗 value!=0
                # 时才有值；off/win 恒 None；BRAIN_BIND_RESULT=1 时 mode=bind）。
                "decision_slot": _decision_slot,
            },
        )

    def _update_representation_consistency(
        self,
        signal: NeuralSignal,
        input_neurons: list[int],
        outputs: dict[int, bool],
    ) -> None:
        """ZZCC7: 表征一致性追踪（readiness self_consistent 的数据源）。

        同类型信号多次推理:相同输入指纹 → 输出放电模式应一致(归纳可复现),
        不同输入指纹 → 输出放电模式应不同(有判别力)。

        - 同类型「同输入」相似度高 = 表征稳定一致(自洽)
        - 同类型「异输入」相似度低 = 表征有区分(非全响应)
        最终 self_consistent = 同输入相似度 - 异输入相似度,截断到 [0,1]。
        只有「同输入异输出」(全响应/饱和)才拉低一致性,这是真正的表征缺陷。

        存储: _sig_rep_signatures[sig_type] = [(input_fp, output_set), ...]
        每类型最近 _sig_rep_max 条。

        【ZZCC7 修正】outputs 实为内部激活集（active）而非输出层布尔：
        输出层放电恒 0（单次脉冲+不应期+膜电位清零），active（最近 10 步
        放电神经元，含隐藏/概念/输出层）才是真实决策表征。
        """
        sig_type = (signal.type or "unknown").lower()
        # 输入指纹: 【ZZCC7 稳定化】优先语义键（文本哈希），回退 nid 集。
        # 问题：input_neurons 含动态注册 nid（40+ 概念/输入槽），同语义文本
        # 每次编码 nid 不同（概念动态注册漂移）→ 同输入判定失败 →
        # consistent_n 恒 0，EMA 无真实信号（实测跑 2 次同输入 n=0）。
        # 用文本哈希：同文本 = 同输入（语义轴稳定），不同文本 = 异输入。
        text_key = ""
        try:
            payload = getattr(signal, "payload", None) or {}
            if isinstance(payload, dict):
                text_key = str(payload.get("text") or payload.get("question") or "")
        except Exception:
            text_key = ""
        if text_key:
            input_fp = frozenset({text_key})
        else:
            # 回退：无文本时（结构化事件），用 nid 集
            input_fp = frozenset(nid for nid in input_neurons
                                 if nid is not None)
        if not input_fp:
            input_fp = frozenset({sig_type})
        # 输出签名: 内部激活集（决策表征，非输出层布尔）
        # 兼容 dict（旧调用）与 list（active）两种形态
        if isinstance(outputs, dict):
            out_sig = frozenset(nid for nid, v in outputs.items() if v)
        else:
            out_sig = frozenset(outputs)
        if not input_fp or not out_sig:
            return  # 无输入或无输出,不参与统计

        hist = self._sig_rep_signatures.setdefault(sig_type, [])
        hist.append((input_fp, out_sig))
        if len(hist) > self._sig_rep_max:
            hist[:] = hist[-self._sig_rep_max:]

        # 与同类型历史比对
        same_in_sims = []
        diff_in_sims = []
        for (h_in, h_out) in hist[:-1]:
            if h_in == input_fp:
                same_in_sims.append(self._jaccard(out_sig, h_out))
            else:
                diff_in_sims.append(self._jaccard(out_sig, h_out))

        # 更新 EMA(仅当有可比对)
        if same_in_sims:
            avg_same = sum(same_in_sims) / len(same_in_sims)
            self._sig_rep_consistent_n += 1
            n = min(self._sig_rep_consistent_n, 50)
            self._sig_rep_consistent_ema = (
                self._sig_rep_consistent_ema * (n - 1) / n
                + avg_same / n
            )
        if diff_in_sims:
            avg_diff = sum(diff_in_sims) / len(diff_in_sims)
            self._sig_rep_inconsistent_n += 1
            n = min(self._sig_rep_inconsistent_n, 50)
            self._sig_rep_inconsistent_ema = (
                self._sig_rep_inconsistent_ema * (n - 1) / n
                + avg_diff / n
            )

    @staticmethod
    def _jaccard(a: frozenset, b: frozenset) -> float:
        if not a or not b:
            return 0.0
        inter = len(a & b)
        union = len(a | b)
        return inter / union if union else 0.0

    def _decision_for_output(self, nid: int) -> Optional[str]:
        """输出神经元 → 决策名。支持固定 + 动态注册输出槽。"""
        # 固定输出映射(0-37 区间)
        dec = _OUTPUT_DECISION.get(nid)
        if dec is not None:
            return dec
        # 动态注册输出动作
        return self.output_registry.get_action(nid)

    # ── 推理入口(供协调器调用)────────────────────────────

    async def _struct_graph_has_concept(self, text: str) -> bool:
        """图中是否存在与文本概念关联的结构知识。

        用于业务拦截放行判定：若图里已存该细粒度概念的 BrainStruct 节点，
        说明 SNN 已有该概念的结构记忆，可放行推理。
        失败返回 False（保守拦截）。
        """
        try:
            from services.brain.cognitive_coder import _text_to_concepts
            concepts = _text_to_concepts(text)
            if not concepts:
                return False
            from services.brain import semantic
            for name in list(concepts)[:5]:
                nid = self._ensure_concept_channel(name)
                if nid is None:
                    continue
                r = await semantic.semantic_memory.recall_struct_by_concept(nid, limit=1)
                if r and r.get("vertices"):
                    return True
            return False
        except Exception as exc:
            logger.debug("struct_graph_has_concept_failed: %s", exc)
            return False

    async def _recall_struct_priors(self, signal: NeuralSignal) -> List[Tuple[int, float]]:
        """从图召回与信号概念关联的结构候选，作为先验输入注入。

        两段式检索第一步（图做候选生成，慢记忆）：
        - 从信号提取概念（名称→nid）
        - 用概念 nid 从 Nebula 召回 BrainStruct 节点
        - 从候选结构签名还原源神经元，返回 [(nid, 先验权重)]

        第二步（SNN 精排，快记忆）由调用方注入后由放电完成。

        Args:
            signal: 当前推理信号。

        Returns:
            [(输入神经元 nid, 先验强度)]；无召回或无启用返回 []。
        """
        try:
            # 功能开关：默认关（观测验证后再开）
            if not getattr(self, "_struct_recall_enabled", False):
                return []
            from services.brain.cognitive_coder import _text_to_concepts

            text = ""
            payload = signal.payload or {}
            for k in ("text", "question", "content", "message"):
                v = payload.get(k)
                if isinstance(v, str) and v:
                    text += v
            if not text:
                return []
            concepts = _text_to_concepts(text)
            if not concepts:
                return []
            # 概念名→nid 映射：确保概念已注册（开放集概念可能只出现在
            # _text_to_concepts 但从未经 _concept_vector 激活注册）。
            # 用 _ensure_concept_channel（注册+建神经元+中继），而非只读 get。
            concept_nids = []
            for name in concepts:
                nid = self._ensure_concept_channel(name)
                if nid is not None:
                    concept_nids.append(nid)
            if not concept_nids:
                return []
            # 图召回（批量概念）
            from services.brain import semantic
            candidates = []
            for cnid in concept_nids[:5]:
                r = await semantic.semantic_memory.recall_struct_by_concept(cnid, limit=3)
                vertices = r.get("vertices", []) if r else []
                for v in vertices:
                    candidates.append(v)
            if not candidates:
                return []
            # 去重（同 structure_hash）
            seen = set()
            uniq = []
            for v in candidates:
                h = v.get("structure_hash")
                if h and h not in seen:
                    seen.add(h)
                    uniq.append(v)
            # 还原源神经元（拓扑候选）
            from services.brain.struct_externalize import signature_source_neurons
            priors: List[Tuple[int, float]] = []
            for v in uniq[:5]:
                sig = v.get("signature") or ""
                for src, tgt, w in signature_source_neurons(sig):
                    if 0 <= src < self.snn.num_neurons:
                        priors.append((int(src), float(w)))
            # 按强度排序取前若干
            priors.sort(key=lambda x: x[1], reverse=True)
            return priors[:20]
        except Exception as exc:
            logger.debug("struct_recall_priors_failed: %s", exc)
            return []

    @_graph_serialized_async
    async def reason(
        self,
        signal: NeuralSignal,
        context: Dict[str, Any],
        budget: Any = None,
    ) -> Any:
        """SNN 推理入口。返回 RegionResult。

        从 coordinator 调用的标准签名。
        使用 step_with_learning() 融合推理+微学习+探索。

        持续学习流程:
        1. 编码信号为输入神经元
        2. step_with_learning() → 推理 + 微学习 + 探索
        3. 记录决策日志(JSONL)
        4. 解码输出为 CognitionResult

        注意:不在推理前 reset_learning_state(),保留学习历史。
        这样连续信号之间可以共享学习状态,实现真正的在线学习。
        """
        from services.brain.coordinator import RegionResult

        start = time.time()
        self._stats["reason_calls"] += 1
        # 2026-12-30：每轮 chat 推理先清空语块竞争记录，避免不确定度探针读到
        # 上一轮残留（本轮没说话 = 完全不确定，不该沿用上次的「确定」）。
        if (signal.type or "").lower() == "chat":
            self._last_lexeme_comp = None

        try:
            # 文本业务语义拦截（用户 2026-12-08）：SNN 尚无文字概念表征，
            # 报销/风险/查询等具体业务语义不应由 SNN 硬答。对 text 信号
            # 用 _text_to_concepts 判定：若含非 chitchat 业务概念（或无概念
            # 命中），SNN 显式声明不负责，交由 rule/LLM/semantic 承接。
            # 纯聊天（chitchat）仍留给 SNN。
            sig_type_l = (signal.type or "").lower()
            if sig_type_l == "text":
                text = str((signal.payload or {}).get("text", ""))
                # 算式放行（BRAIN_MATH_PERCEPTION=1）：数学感知通道给了 SNN
                # 一个**它自己拥有的**表征（数字环/运算符槽），不再是
                # 「没有文字概念表征」——死区拦截的前提已不成立。
                # 这是本开关唯一的行为改变：算式不再被声明为不负责，
                # 非算式文本（无 encode 结果）仍走原拦截，零回归。
                _math_pass = False
                if self._math_perception_enable and text:
                    try:
                        from services.brain import math_perception as _mp_gate
                        _math_pass = _mp_gate.parse_expression(text) is not None
                    except Exception:
                        _math_pass = False
                if not _math_pass and _text_is_snn_business_scope(text):
                    # 图化记忆放行（2026-12-17）：若图里已存该细粒度概念的
                    # 结构知识，SNN 具备概念表征，不必声明不负责。
                    # 让图记忆成为细粒度概念的"知识来源"，绕过死区拦截。
                    if self._struct_recall_enabled and \
                            await self._struct_graph_has_concept(text):
                        pass  # 放行，继续推理
                    else:
                        self._record_out_of_scope(signal.type or "<empty>", True)
                        return RegionResult(
                            region="snn", ok=True, result=None,
                            context={
                                "input_neurons": [],
                                "reason": "SNN 无文字概念表征，文本含具体业务语义，声明不负责",
                                "scope": "declared_dead_zone",
                                "signal_type_known": True,
                                "text_business": True,
                                "stats": self.snn.stats(),
                                "exploration_rate": self._stats["exploration_rate"],
                                "health": self.health(),
                            },
                            elapsed_ms=(time.time() - start) * 1000,
                        )

            # 编码输入
            _tr0 = time.time()
            if (os.environ.get("BRAIN_SNN_PROFILE_ENCODE", "").strip() == "1"
                    and not getattr(self, "_enc_profiled", False)):
                # 一次性性能剖析（冷启动首问 _encode_signal 7s 定位用）
                self._enc_profiled = True
                import cProfile as _cpr
                import pstats as _pst
                import io as _io
                _pr = _cpr.Profile()
                _pr.enable()
                input_neurons = self._encode_signal(signal)
                _pr.disable()
                _buf = _io.StringIO()
                _pst.Stats(_pr, stream=_buf).sort_stats("cumulative").print_stats(30)
                logger.warning("snn: encode profile\n%s", _buf.getvalue())
            else:
                input_neurons = self._encode_signal(signal)
            strength = 2.0 + (signal.urgency / 100.0) * 3.0  # 0.0-3.0

            # 图化记忆两段式检索第一步（2026-12-17）：
            # 从信号概念召回图结构候选，注入为先验输入（弱强度）。
            # 图做候选生成（慢记忆），SNN 放电做精排（快记忆）。
            struct_priors = await self._recall_struct_priors(signal)
            struct_prior_neurons = [n for n, _w in struct_priors]
            input_neurons = list(dict.fromkeys(input_neurons + struct_prior_neurons))
            _tr1 = time.time()

            # 连续调制通道(v4):大小/紧急度不再只分档
            # 档位槽保持二值激活(AND 门条件),连续槽承载"具体多大/多急"
            cont_weights = self._continuous_weights(signal)

            # 推理时禁用 Hebbian/LTD,防止 STDP 削弱权重(学习漂移)
            # 学习通过 train_from_feedback / _reward_modulated_strengthen 进行
            # 推理时禁用 Hebbian（推理是前向传播，不是学习）。
            # 推理开 LTP（即使小值）会无监督增强当前放电路径，无反馈无法平衡，
            # 长期累积强化最常放电路径（escalate），劫持其他决策——实测 50 次
            # 烧入后 12/12 掉到 6/12。学习必须由有反馈的训练路径完成。
            self.snn.enable_hebbian = False
            self.snn._inference_ltp = False
            # 推理时也禁用结构可塑性: 推理放电不驱动演化(修剪/生长/步长)。
            # 只有 train_from_feedback 显式学习才演化, 避免误剪/误建。
            self.snn.enable_structural_plasticity = False

            # 持续学习推理：融合推理+微学习+探索
            # 不传 expected_decision，因为推理时没有反馈
            # 速率编码（sustain_weights）：仅感受通道 202-207 持续注入。
            # 感受中继（216-221）连输出层（不连隐藏层），速率编码放电
            # 不会破坏档位槽 AND 门——威胁/紧急强度越高中继放电越频繁。
            # 连续通道 200/201 的中继（210-215）仍连隐藏层，保持一次性
            # 注入（亚阈值调制），避免破坏档位槽→隐藏层精确放电组合。
            sustain_weights = {
                nid: w for nid, w in cont_weights.items()
                if _SENTIENCE_BASE <= nid < _SENTIENCE_BASE + len(_SENTIENCE_DIM_ORDER)
            }
            # P6 tonic/phasic 分离：连续通道强度分基线（tonic，跨推理保留）
            # 与瞬时偏差（phasic，单步脉冲）。生物调质 tonic（基线持续）与
            # phasic（突发）两种模式。当前实现仅持续注入感受通道，P6 把
            # 连续通道 200/201 的 tonic 基线也纳入持续注入（跨推理保留），
            # phasic 偏差保留一次性注入（cont_weights）。
            # 开关默认关（观测验证后再开）——开启后连续通道跨推理保留基线，
            # 可能改变决策（持续兴奋），须先受控验证 eval 12/12。
            if self._tonic_phasic_enabled:
                for nid, w in cont_weights.items():
                    if not (0 <= nid < self.snn.num_neurons):
                        continue
                    # P6 关键约束：tonic 基线只作用于感受通道（202-207），
                    # 这些已经速率编码（sustain_weights）且连输出层不连隐藏层——
                    # 提高基线不破坏档位槽→隐藏层精确放电组合。连续通道
                    # 200/201（mag/urgency）连隐藏层，持续注入会破坏 AND 门
                    # （实测 eval 12/12→6/12），故 tonic 不覆盖它们。
                    if not (_SENTIENCE_BASE <= nid < _SENTIENCE_BASE + len(_SENTIENCE_DIM_ORDER)):
                        continue
                    prev = self._tonic_levels.get(nid, 0.0)
                    # EMA：tonic 缓慢追踪当前强度（alpha=0.1，10 次推理收敛）
                    new_tonic = prev * 0.9 + w * 0.1
                    self._tonic_levels[nid] = new_tonic
                # tonic 基线纳入持续注入（截到 1.0，防累积超阈值破坏决策）
                tonic_weights = {
                    nid: min(1.0, t) for nid, t in self._tonic_levels.items()
                }
                sustain_weights = {**sustain_weights, **tonic_weights}
            _tr2 = time.time()
            # ── 预算 → 软截止（2026-12-29）──
            # 给 encode / 读出留 15% 余量，到点由 SNN 自己提前读出（带已累计的
            # window_fires），而不是让协调器 wait_for 抛超时把结果整块丢掉。
            # 预算因此是「限时器」，不再是「丢弃开关」。
            _deadline_s = None
            _tick_budget = None
            try:
                _bms = float(getattr(budget, "time_ms", 0) or 0)
            except Exception:
                _bms = 0.0
            if _bms > 0:
                _remain = _bms / 1000.0 * 0.85 - (time.time() - _tr0)
                # 已超预算也必须给一个极短截止（~1 tick）：否则会跑满 10 tick
                # 再被协调器丢弃，白烧 CPU 还阻塞事件循环（其它脑区一起超时）。
                _deadline_s = max(0.02, _remain)
            try:
                _tb = int(os.environ.get("BRAIN_SNN_TICK_BUDGET", "0") or 0)
                _tick_budget = _tb if _tb > 0 else None
            except Exception:
                _tick_budget = None
            # 位值编码（2027-01-01，第三步闭环）：算术求值 → bit3 → 置位 S0。
            # 与声明式 firings 合并成同一份 triggers（都在 _prepare_rest 之后注入）。
            _triggers = dict(self._collect_firings() or {})
            try:
                for _bn, _bs in (self._bit_triggers(signal) or {}).items():
                    _triggers[_bn] = float(_triggers.get(_bn, 0.0) or 0.0) + float(_bs)
            except Exception:
                pass
            outputs, boundary_detected, window_fires, activity_trace = self.snn.step_with_learning(
                input_neurons, strength, weights=cont_weights, sustain_weights=sustain_weights or None
                , temporal_weights=self._merged_temporal(),
                deadline_s=_deadline_s, tick_budget=_tick_budget,
                triggers=_triggers,
            )
            # 静息统计（2026-12-31）：累计本次开窗前的沉降/兜底观测，失败不影响推理
            self._record_rest_stats()
            _es_info = getattr(self.snn, "_last_early_stop_info", None) or {}
            if _es_info.get("reason") in ("time_budget", "tick_budget"):
                self._stats["budget_early_readout"] = int(
                    self._stats.get("budget_early_readout", 0)) + 1
                self._stats["budget_early_readout_last"] = {
                    "reason": _es_info.get("reason"),
                    "step": _es_info.get("step"),
                    "budget_ms": _bms,
                    "elapsed_ms": round((time.time() - _tr0) * 1000, 1),
                }
                logger.info(
                    "snn: budget early readout reason=%s step=%s budget=%.0fms elapsed=%.0fms",
                    _es_info.get("reason"), _es_info.get("step"), _bms,
                    (time.time() - _tr0) * 1000)
            _tr3 = time.time()
            if _tr3 - _tr0 > 2.0:
                logger.warning(
                    "snn: reason slow total=%.0fms encode=%.0fms priors=%.0fms step=%.0fms",
                    (_tr3 - _tr0) * 1000, (_tr1 - _tr0) * 1000,
                    (_tr2 - _tr1) * 1000, (_tr3 - _tr2) * 1000)

            # 活动流：最近一次推理的逐帧放电序列（供流式消费/反刍）
            self._last_activity_trace = activity_trace
            self._stats["last_activity_trace"] = activity_trace

            # 抑制参与度（坑4）：输入神经元入边里的抑制（负权重）占比。
            # 写 _last_inhibition_participation 供 reasoning_v2 元认知特征读（原硬编码 0.0）。
            try:
                self._last_inhibition_participation = self._inhibition_participation(input_neurons)
            except Exception:
                self._last_inhibition_participation = 0.0

            # 记录探索结果
            if boundary_detected:
                self._stats["boundary_detected_count"] += 1

            # 记录探索率
            self._stats["exploration_rate"] = self.snn._exploration_rate

            # P3 预测编码：概念中继放电 → 预测输出层，记录预测误差（内生对齐度）
            # 预测误差低 = 概念层能预测输出 = 网络自洽，替代外部 shadow 事后对比。
            pred_info = self._compute_prediction_error(outputs)
            if pred_info is not None:
                self._stats["prediction_error"] = pred_info["prediction_error"]
                self._stats["prediction_top_match"] = pred_info["top_match"]
                self._stats["prediction_match_prob"] = pred_info["match_prob"]
                self._stats["prediction_concept_relay_fired"] = pred_info["concept_relay_fired"]
                self._stats["prediction_n_pos"] = pred_info.get("pred_n_pos")
                self._stats["prediction_top_prob"] = pred_info.get("pred_top_prob")
                self._stats["prediction_second_prob"] = pred_info.get("pred_second_prob")
                self._stats["prediction_actual_n"] = pred_info.get("actual_n")
                # 2026-12-30：F1 口径诊断字段（precision=覆盖度 / recall=命中率）
                self._stats["prediction_precision"] = pred_info.get("precision")
                self._stats["prediction_recall"] = pred_info.get("recall")

            active = [n.id for n in self.snn.neurons
                      if n.last_fire_time >= 0 and (self.snn.time - n.last_fire_time) <= 10]
            # 数学概念放电独立于决策槽（2026-12-26）。
            # 数学是通用结构化逻辑，不该依赖业务决策槽（auto_approve/
            # escalate…）是否过阈：`math_sub` 概念放电了却因为没点亮任何
            # 业务槽，`_decode_output` 返回空 → 整个 memory_updates 丢失，
            # 上层读不到「SNN 认为这是减法」。先在这里记下来，供决策存在
            # 时写进 memory_updates、决策不存在时写进 context。
            self._last_math_concepts = self._fired_math_concepts(active)
            result = self._decode_output(outputs, active, window_fires=window_fires)

            # ── 孤岛池兜底（2026-12-30）：槽无输出 / 预算提前读出 → 征用一条定向链 ──
            # 只在「没读出」时触发（有决策不动图），限流 + 亚阈值末跳，见方法注释。
            try:
                _early = (_es_info or {}).get("reason") in ("time_budget", "tick_budget")
                if result is None or _early:
                    self._maybe_recruit_shortcut(active, outputs, _es_info)
            except Exception as _e_rc:
                logger.debug("snn: recruit shortcut failed: %s", _e_rc)

            # ── 实际放电路径（方案E，2026-12-24）──
            # 把本次推理实际放电的兴奋神经元记入 snn._actual_firing_exc，
            # 供抑制重连（_pick_inh_targets）接入**真实推理路径**——而非
            # fire_count 排序的业务路径（业务路径 chitchat 不放电，
            # 导致抑制永远沉默）。累积保留，上限 2000 防无限增长。
            # 2026-12-31：排除时钟读出神经元 208——它不是业务兴奋；若进此集，
            # 抑制重连（_pick_inh_targets 给它 +100000 权重）会把它当高活动
            # 靶点连上抑制边 → 读出被压制，时钟周期被拖漂。
            try:
                _snn_obj = self.snn
                _exc_now = [nid for nid in active
                            if nid != _CLOCK_READOUT_NID
                            and nid < len(_snn_obj.neurons)
                            and _snn_obj.neurons[nid].neuron_type == NeuronType.EXCITATORY]
                if _exc_now:
                    _af = getattr(_snn_obj, "_actual_firing_exc", None)
                    if _af is None:
                        _snn_obj._actual_firing_exc = set()
                        _af = _snn_obj._actual_firing_exc
                    _af.update(_exc_now)
                    if len(_af) > 2000:
                        # 超限：保留任意 1000 个（set 无序，只防无限增长，
                        # 不依赖具体保留哪部分）。
                        _af = set(list(_af)[:1000])
                        _snn_obj._actual_firing_exc = _af
            except Exception:
                pass

            # ── 表征一致性记录（ZZCC7 重构 readiness self_consistent）──
            # 记录本次 (信号类型, 输入指纹, 输出签名)，供同类型多次推理比对。
            # 输出签名 = 内部激活集（active，含隐藏/概念/输出层真放电）。
            # 输出层放电恒 0（单次脉冲+不应期），active 才是真实决策表征。
            # 同输入→同激活=表征稳定一致（归纳可复现）。
            try:
                self._update_representation_consistency(
                    signal, input_neurons, active)
            except Exception as _e_rep:
                logger.debug("snn_region: representation consistency update failed: %s",
                             _e_rep)

            # ── 自主归纳闭环（ZZCC7）──
            # 从 SNN 自身放电模式统计语义域——「学习总结归纳能力」的自主通路。
            # 语义域不再是只从字源查表喂结构，而是从推理后的放电簇自组织。
            # 相同输入 → 相同放电簇 → 形成可复现的语义域（归纳）。
            # 数据源用 active（最近 10 步放电的神经元，含隐藏/概念/输出层）——
            # SNN 决策来自内部激活竞争，输出层放电恒 0（实测 outputs 布尔恒空，
            # 但 active 有 18-43 个神经元真放电，这才是可归纳的放电簇）。
            # input_fingerprint=input_neurons：记录触发该放电簇的输入，
            # 下一次同输入时 active_firing_domains 按指纹匹配激活 → 真闭环。
            try:
                if self._has_semantic_domain():
                    # 2026-12-31：时钟读出神经元 208 不进语义域——它是时钟，
                    # 不是语义；否则它会出现在每个指纹域的成员里，把域的
                    # 判别力稀释成「大家都有 208」。
                    _act_dom = [n for n in active if n != _CLOCK_READOUT_NID]
                    if _act_dom:
                        self._semantic_domain.observe_firing(
                            _act_dom, input_fingerprint=input_neurons)
            except Exception as _e_firing:
                logger.debug("snn_region: observe_firing failed: %s", _e_firing)

            # ── 开放集识别门（2026-12-09 第四次，安全版）─────────
            # 目标：让未知信号类型（weather_alert 等）也能累积到
            # _out_of_scope，使 _proliferation_pressure 能突破 0.5 触发扩容。
            #
            # 生产实测（2026-12-09 容器内）：text 与 weather_alert 解码结果
            # 完全相同（都 chat 0.426），输出侧无法区分。
            # 前三个版本（概念中继全局/窗口判据、无条件 force None）均失败或
            # 误伤 text 聊天，已 revert（见 7709996）。
            #
            # 本版判据：排除 sig_type == "text"（它有独立的 declared_dead_zone
            # 分支 1839 行处理，无需本门）。其余未知类型 → result=None，
            # 走下方 out_of_scope 分支。
            _st_l = (signal.type or "").lower()
            if result is not None and _st_l not in _SIGNAL_TO_NEURON and _st_l != "text":
                result = None
                logger.info(
                    "snn_region: unknown signal type %r → declared out_of_scope",
                    signal.type,
                )

            elapsed = (time.time() - start) * 1000

            # 记录决策日志
            self._log_decision(
                signal,
                input_neurons,
                outputs,
                result.decision if result else None,
                result.confidence if result else 0.0,
                elapsed,
                boundary_detected,
            )

            if result and result.confidence >= 0.3:
                result.signal_id = signal.id
                self._stats["reason_hits"] += 1
                self._stats["last_decision"] = result.decision
                self._stats["last_confidence"] = result.confidence
                self._stats["total_fires"] = self.snn.stats()["total_fires"]
                # 语块生成：解码选中的语块神经元 → 回复文本（字源组装）
                self._attach_lexeme_reply(result, outputs, signal, window_fires=window_fires)
                # 有效决策 → 健康恢复
                self._record_healthy()

                return RegionResult(
                    region="snn", ok=True,
                    result=result,
                    context={
                        "input_neurons": input_neurons,
                        "steps_run": self.snn.time,
                        "boundary_detected": boundary_detected,
                        "exploration_rate": self._stats["exploration_rate"],
                        "health": self.health(),
                    },
                    elapsed_ms=elapsed,
                )

            # ── P2（2026-12-29）：无决策也尝试语块读出 ────────────────────
            # 实测「会议安排」偶发 result=None（没有任何输出神经元放电），
            # 旧逻辑直接 no_action → 前端拿到 concepts JSON。
            # 但语块神经元可能已经放电——「心声层」仍能说出学过的语块，
            # 只是没有输出层决策背书，故合成一个 confidence=0 的 chat 结果，
            # 并且同样被 low_confidence 守卫挡住位编码。
            if result is None and (signal.type or "").lower() == "chat":
                _syn = CognitionResult(
                    reasoning_level=1,
                    confidence=0.0,
                    decision="chat",
                    reasoning="snn: lexeme-only readout (no output neuron fired)",
                    signal_id=signal.id,
                    actions=[],
                )
                try:
                    self._attach_lexeme_reply(
                        _syn, outputs, signal,
                        window_fires=window_fires, low_confidence=True)
                except Exception as _e:
                    logger.debug("snn: lexeme-only attach failed: %s", _e)
                logger.info(
                    "snn: chat result=None → lexeme-only readout: actions=%d "
                    "lexeme=%s window_fires=%d",
                    len(_syn.actions), self.lexeme is not None,
                    len(window_fires or {}))
                if _syn.actions:
                    self._stats["reason_hits"] += 1
                    self._stats["lexeme_only_replies"] = int(
                        self._stats.get("lexeme_only_replies", 0)) + 1
                    self._stats["last_decision"] = _syn.decision
                    self._stats["last_confidence"] = _syn.confidence
                    self._stats["total_fires"] = self.snn.stats()["total_fires"]
                    self._record_healthy()
                    return RegionResult(
                        region="snn", ok=True,
                        result=_syn,
                        context={
                            "input_neurons": input_neurons,
                            "steps_run": self.snn.time,
                            "boundary_detected": boundary_detected,
                            "exploration_rate": self._stats["exploration_rate"],
                            "health": self.health(),
                            "lexeme_only": True,
                        },
                        elapsed_ms=elapsed,
                    )

            # ── P2（2026-12-29）：低置信度也走语块通路 ────────────────────
            # 根因 C：谢谢/再见 等输入下 result 存在但 conf<0.3，
            # 语块通路从未被调用 → 直接掉到 concepts JSON 兜底（线上 11%
            # chat 无 chat_reply 的来源之一）。
            # 低置信度时只允许「语块 / 种子」说话（位编码被 low_confidence
            # 守卫挡掉：低置信度下放出的单字更可能是语义邻近的误命中）。
            # 只有真的挂上了 chat_reply 才算「有回复」，否则照旧按无决策处理。
            if result and result.confidence < 0.3:
                _n_before = len(getattr(result, "actions", None) or [])
                try:
                    self._attach_lexeme_reply(
                        result, outputs, signal,
                        window_fires=window_fires, low_confidence=True)
                except Exception as _e:
                    logger.debug("snn: low-confidence lexeme attach failed: %s", _e)
                _n_after = len(getattr(result, "actions", None) or [])
                if _n_after > _n_before:
                    result.signal_id = signal.id
                    self._stats["reason_hits"] += 1
                    self._stats["low_confidence_lexeme"] = int(
                        self._stats.get("low_confidence_lexeme", 0)) + 1
                    self._stats["last_decision"] = result.decision
                    self._stats["last_confidence"] = result.confidence
                    self._stats["total_fires"] = self.snn.stats()["total_fires"]
                    self._record_healthy()
                    return RegionResult(
                        region="snn", ok=True,
                        result=result,
                        context={
                            "input_neurons": input_neurons,
                            "steps_run": self.snn.time,
                            "boundary_detected": boundary_detected,
                            "exploration_rate": self._stats["exploration_rate"],
                            "health": self.health(),
                            "low_confidence_lexeme": True,
                        },
                        elapsed_ms=elapsed,
                    )

                logger.info(
                    "snn: chat low-confidence(%.3f) → lexeme readout: added=%d",
                    float(result.confidence or 0.0), _n_after - _n_before)

            if (signal.type or "").lower() == "chat":
                logger.info(
                    "snn: chat no reply (result=%s conf=%s) → out_of_scope/no_decision",
                    result is not None,
                    round(float(getattr(result, "confidence", 0.0) or 0.0), 3)
                    if result is not None else 0.0)
                # 2026-12-30：完全没读出（连语块都没挂上）= 最该查工具的情形
                try:
                    self._maybe_tool_explore(signal)
                except Exception as _e_tl:
                    logger.debug("snn: tool explore hook failed: %s", _e_tl)

            # 未产生有效结果——区分“能力边界”与“真故障”（开放集识别）
            # 1) 声明式死区（先验类型 + 缺关键特征）：SNN 显式声明不负责，
            #    不计入降级循环，避免“越生疏越无权尝试”的负反馈死锁。
            # 2) 动态槽类型：归纳给了机会仍未学会 → out_of_scope。
            # 3) 其余：真故障，照旧计入健康追踪。
            sig_key = (signal.type or "").lower()
            is_known_type = sig_key in _SIGNAL_TO_NEURON
            in_dead_zone = _in_declared_dead_zone(signal.type, signal.payload)
            if in_dead_zone or (not is_known_type):
                self._record_out_of_scope(signal.type or "<empty>", is_known_type)
                return RegionResult(
                    region="snn", ok=True, result=None,
                    context={
                        "input_neurons": input_neurons,
                        "reason": "SNN 输出未达阈值",
                        "math_concepts": getattr(self, "_last_math_concepts", None),
                        "scope": "declared_dead_zone" if in_dead_zone else "out_of_scope",
                        "signal_type_known": is_known_type,
                        "stats": self.snn.stats(),
                        "exploration_rate": self._stats["exploration_rate"],
                        "health": self.health(),
                    },
                    elapsed_ms=elapsed,
                )

            self._record_no_decision("SNN 输出未达阈值")
            return RegionResult(
                region="snn", ok=True, result=None,
                context={
                    "input_neurons": input_neurons,
                    "reason": "SNN 输出未达阈值",
                    "math_concepts": getattr(self, "_last_math_concepts", None),
                    "stats": self.snn.stats(),
                    "exploration_rate": self._stats["exploration_rate"],
                    "health": self.health(),
                },
                elapsed_ms=elapsed,
            )

        except Exception as e:
            elapsed = (time.time() - start) * 1000
            return RegionResult(
                region="snn", ok=False,
                error=str(e), elapsed_ms=elapsed,
            )

    # ── 多 SNN 容错健康追踪（P2）────────────────────

    def _record_out_of_scope(self, sig_type: str, known_type: bool):
        """记录一次能力边界事件（开放集识别：SNN 声明“我不负责”）。

        与 _record_no_decision 的本质区别：这不是故障，是 SNN 对自身能力边界的
        诚实声明。两类：
        - known_type=True ：类型在 _SIGNAL_TO_NEURON 先验表，但本次无决策
          → 有先验却未学会（真该关注，但**不计入**降级循环：先验通路恒可达，
            死区是动态不放电而非通路缺失，不该污染健康计数）
        - known_type=False：类型仅进动态槽，归纳给了机会仍未学会 → out_of_scope

        两者均**不递增** _consecutive_no_decision：把“不认识”当故障会触发
        coordinator 降权/跳过，造成“越生疏越无权尝试”的负反馈死锁
        （实测：连续 5 个无金额请求即 unhealthy，SNN 被整个踢出候选池）。
        改为累计 out_of_scope 清单，供外部（rule/LLM/运维）接管并作为发育信号。
        """
        self._stats["out_of_scope_calls"] = self._stats.get("out_of_scope_calls", 0) + 1
        key = (sig_type or "<empty>").lower()
        scope = self._out_of_scope.get(key)
        if scope is None:
            scope = {"type": key, "known_type": known_type,
                     "count": 0, "first_seen": _now_iso()}
            self._out_of_scope[key] = scope
        scope["count"] += 1
        scope["last_seen"] = _now_iso()
        # 保持清单精简：按累计次数倒序，只留前 50 种
        if len(self._out_of_scope) > 50:
            ranked = sorted(self._out_of_scope.items(),
                            key=lambda kv: kv[1]["count"], reverse=True)
            self._out_of_scope = dict(ranked[:50])
        # 主动增殖请求（神经元数目调控）：遇到不认识的新类型（known_type=False），
        # 直接抬升增殖请求信号——"SNN 不认识这类信号 → 需要新神经元来学"。
        # 已知类型（有先验却未学会）是学习问题不是容量问题，不请求增殖。
        # 敏感性增强（双向闭环）：单次 +0.45（原 0.3）——单次陌生类型
        # 产生 req_p=0.45×0.35=0.1575 压力，需 3-4 次持续陌生才达 0.5 阈值
        # （防单次误报过激），比原 0.105/次（需 5 次）更敏感但仍保守。
        if not known_type:
            import time as _t
            self._proliferation_request = min(1.0, self._proliferation_request + 0.45)
            self._proliferation_request_ts = _t.time()
            self._stats["proliferation_requests"] = self._stats.get("proliferation_requests", 0) + 1
        # 持久化镜像：_out_of_scope 随 stats 落盘，重启后 _load_stats 恢复。
        # 修复“压力假饱和”——重启前 out_of_scope 累计丢失→scope_p 恒 0→
        # _proliferation_pressure 卡 0.015 永远达不到 0.5 阈值→系统永不自主扩张。
        # 直接镜像当前 dict（已截断至 50 条，体积可控）。
        self._stats["out_of_scope_list"] = dict(self._out_of_scope)
        # 立即落盘：reason() 不调 _auto_save，stats 只在这里更新，
        # 不落盘则重启后 _out_of_scope 全丢（压力假饱和的另一半根因）。
        try:
            self._save_stats()
        except Exception as _e:
            logger.warning("snn: save out_of_scope stats failed: %s", str(_e))
        logger.info(
            "snn: out_of_scope signal_type=%r (known_type=%s, total=%d) — "
            "declared out of scope, not counted as failure",
            key, known_type, scope["count"])

    def _record_no_decision(self, reason: str):
        """记录一次无有效决策（隐形故障）。

        连续无决策超过阈值 → degraded；持续恶化 → unhealthy。
        健康状态供 coordinator 判断是否降级 SNN 权重。
        """
        self._consecutive_no_decision += 1
        self._consecutive_healthy = 0
        self._health_reason = reason
        if self._consecutive_no_decision >= self._HEALTH_DEGRADE_AFTER:
            self._health_status = "unhealthy"
            self._health_reason = f"连续 {self._consecutive_no_decision} 次无决策"
            logger.warning(
                "snn: health degraded after %d no-decision calls (%s)",
                self._consecutive_no_decision, reason)
        elif self._consecutive_no_decision >= 2:
            self._health_status = "degraded"
            self._health_reason = f"连续 {self._consecutive_no_decision} 次无决策"
        else:
            self._health_status = "healthy"
            self._health_reason = reason

    def _record_healthy(self):
        """记录一次有效决策，健康恢复。"""
        if self._health_status != "healthy":
            self._consecutive_healthy += 1
            if self._consecutive_healthy >= self._HEALTH_RECOVER_AFTER:
                self._health_status = "healthy"
                self._health_reason = ""
                logger.info("snn: health recovered after %d successful calls",
                            self._consecutive_healthy)
        else:
            self._consecutive_healthy = 0
        self._consecutive_no_decision = 0

    def health(self) -> dict:
        """健康状态快照（供 /snn/status 暴露）。"""
        return {
            "status": self._health_status,
            "reason": self._health_reason,
            "consecutive_no_decision": self._consecutive_no_decision,
            "consecutive_healthy": self._consecutive_healthy,
            "out_of_scope_calls": self._stats.get("out_of_scope_calls", 0),
            # 能力边界清单（供 /snn/status、运维与 rule/LLM 兜底消费）
            "out_of_scope": [
                {"type": v["type"], "known_type": v["known_type"], "count": v["count"]}
                for v in sorted(self._out_of_scope.values(),
                               key=lambda x: x["count"], reverse=True)
            ],
            "since": self._last_health_reset,
        }

    # ── 决策日志 ────────────────────────────────────────────

    def _log_decision(
        self,
        signal: NeuralSignal,
        input_neurons: List[int],
        outputs: Dict[int, bool],
        decision: Optional[str],
        confidence: float,
        elapsed_ms: float,
        boundary_detected: bool,
    ):
        """记录决策日志(JSONL 格式)。

        每条记录包含:
        - signal_id, signal_type, urgency
        - input_neurons, outputs
        - decision, confidence
        - timestamp, elapsed_ms
        - boundary_detected
        - exploration_rate

        用途:
        1. 事后查询概率分布(相同模式多次决策的准确率)
        2. 训练数据回放(选择高置信度样本)
        3. 决策审计(谁在什么时候做了什么决策)
        """
        import datetime

        entry = {
            "timestamp": datetime.datetime.utcnow().isoformat(),
            "signal_id": signal.id,
            "signal_type": signal.type,
            "urgency": signal.urgency,
            "input_neurons": input_neurons,
            "outputs": {str(k): v for k, v in outputs.items()},
            "decision": decision,
            "confidence": confidence,
            "elapsed_ms": round(elapsed_ms, 2),
            "boundary_detected": boundary_detected,
            "exploration_rate": self._stats.get("exploration_rate", 0.1),
        }

        try:
            with open(self._decision_log_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
        except Exception as e:
            logger.warning("snn: decision log failed: %s", str(e))

    def query_decision_probability(
        self,
        signal_type: str,
        limit: int = 100,
    ) -> Dict[str, Any]:
        """查询决策概率分布(事后统计)。

        从决策日志中统计相同信号类型的决策分布。

        Args:
            signal_type: 信号类型(如 "expense", "approval_pending")
            limit: 查询最近 N 条记录

        Returns:
            {
                "signal_type": "expense",
                "total": 50,
                "distribution": {"auto_approve": 0.6, "escalate": 0.3, ...},
                "recent": [...]  # 最近 10 条记录
            }
        """
        if not os.path.exists(self._decision_log_path):
            return {"signal_type": signal_type, "total": 0, "distribution": {}}

        try:
            entries = []
            with open(self._decision_log_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        entry = json.loads(line)
                        if entry.get("signal_type") == signal_type:
                            entries.append(entry)
                    except json.JSONDecodeError:
                        continue

            # 取最近 limit 条
            entries = entries[-limit:]

            if not entries:
                return {"signal_type": signal_type, "total": 0, "distribution": {}}

            # 统计决策分布
            decision_counts: Dict[str, int] = {}
            for e in entries:
                dec = e.get("decision")
                if dec:
                    decision_counts[dec] = decision_counts.get(dec, 0) + 1

            total = len(entries)
            distribution = {
                k: round(v / total, 3)
                for k, v in sorted(decision_counts.items(), key=lambda x: -x[1])
            }

            # 最近 10 条
            recent = [
                {
                    "timestamp": e.get("timestamp"),
                    "decision": e.get("decision"),
                    "confidence": e.get("confidence"),
                    "boundary_detected": e.get("boundary_detected"),
                }
                for e in entries[-10:]
            ]

            return {
                "signal_type": signal_type,
                "total": total,
                "distribution": distribution,
                "recent": recent,
            }

        except Exception as e:
            logger.warning("snn: probability query failed: %s", str(e))
            return {"signal_type": signal_type, "total": 0, "distribution": {}, "error": str(e)}

    # ── 反馈学习 ────────────────────────────────────────────

    def train_acoustic_calibration(
        self, signal: NeuralSignal, say_contrast: Dict[str, Any],
        eta: float = 0.015,
    ) -> dict:
        """say 对比训练：用真实语音韵律校准 SNN 声学放电。

        关键：say 的 F0/MFCC 是**真实韵律目标**（正样本）。
        SNN 当前声学 profile 与 say 真实韵律的差距（gap）作训练信号，
        强化声调槽/音色槽入边，让 SNN 放电率向真实韵律收敛。

        与 train_expression_mode 区别：
          - expression_mode 训「选哪个模式」（text/voice/both/silent）
          - acoustic_calibration 训「放电声学参数」（F0/音色/语速）
          - 前者是决策维度，后者是感知-表达对齐

        校准机制：
          1. 取 say 真实 F0 均值作为声调槽放电的目标强度
          2. F0 偏离 → 强化声调槽（1060-1063）入边（真实韵律驱动）
          3. c1 范围偏离 → 强化音色槽（1080-1087）入边
          4. gap 越小 = SNN 声学放电越接近真实韵律

        Args:
            signal: 原始信号（重放输入模式，形成因果链）
            say_contrast: _say_contrast_profile 产出的对比报告
                {"say_profile": {f0_mean,...}, "gap": {...}, "snn_profile": {...}}
            eta: 学习步长

        Returns: 校准结果摘要
        """
        try:
            say_p = say_contrast.get("say_profile") or {}
            gap = say_contrast.get("gap") or {}
            snn_p = say_contrast.get("snn_profile") or {}
            if not say_p:
                return {"ok": False, "reason": "no say profile"}

            f0_mean = float(say_p.get("f0_mean") or 0.0)
            if f0_mean <= 0:
                return {"ok": False, "reason": "no f0 target"}

            # 计算偏离度：SNN 声学参数 vs say 真实韵律
            snn_f0 = float(snn_p.get("f0_base") or 200.0)
            f0_deviation = abs(f0_mean - snn_f0) / max(1.0, f0_mean)
            # gap 里的合成 vs 真实差距
            synth_gap = float(gap.get("f0_mean_diff") or 0.0)

            # 注入信号重放（形成因果链：输入→隐藏层→声调/音色槽）
            try:
                input_neurons = self._encode_signal(signal)
            except Exception as e:
                return {"ok": False, "reason": f"encode failed: {e}"}

            strength = 2.0 + (getattr(signal, "urgency", 50) / 100.0) * 3.0

            # 校准目标：真实 F0 偏离越大，声调槽强化越强
            # 真实 F0 高（说清楚/强调）→ 声调槽放电率目标高
            target_strength = 1.0 + min(f0_deviation, 1.0) * 2.0

            # 选择目标声调槽：根据真实 F0 与默认声调轮廓匹配。
            # 2026-12-15：改训**表达侧**声调槽（2944-2947，SNN 自己选调），
            # 不再训感知侧（1060-1063，那是输入，训了纯文本推理也不放电）。
            # 表达侧槽让 SNN 学会「这个信号 → 用这个调说话」。
            _f0_to_tone = {
                2944: 220.0,   # yinping 阴平高平
                2945: 210.0,   # yangping 阳平中升
                2946: 165.0,   # shang 上声降
                2947: 195.0,   # qu 去声全降
            }
            best_tone_nid, best_diff = 2944, float("inf")
            for nid, t_f0 in _f0_to_tone.items():
                d = abs(f0_mean - t_f0)
                if d < best_diff:
                    best_diff = d
                    best_tone_nid = nid

            strengthened = 0
            fired = False
            saved_freeze = self.snn.plasticity_core_freeze
            self.snn.plasticity_core_freeze = False
            try:
                for _ in range(3):
                    self.snn.reset_learning_state()
                    self.snn.inject_pattern(input_neurons, strength)
                    self.snn.step()
                    self.snn.step()
                    # 注入真实韵律目标强度到声调槽（真实 F0 驱动）
                    self.snn.inject_input(best_tone_nid, target_strength)
                    outputs = self.snn.step()
                    if outputs.get(best_tone_nid, False):
                        fired = True
                        strengthened += self.snn._reward_modulated_strengthen(
                            best_tone_nid, eta=eta, auto_create=True,
                            auto_create_weight=0.20,
                            restrict_to_hidden=True, cap_weight=1.2,
                        )
                        break

                # ── 音色校准：say 真实 c1 分布 → 表达侧音色槽 ──
                # c1（DCT 系数1）反映共振峰位置。say 真实语音的 c1 范围
                # 映射到音色档（0-7），强化对应表达侧音色槽（2948-2955）。
                # 让 SNN 学会「这个信号 → 用这个音色说话」。
                timbre_result = {"ok": True, "slot": None, "strengthened": 0}
                try:
                    c1_min = float(say_p.get("c1_min") or 0.0)
                    c1_max = float(say_p.get("c1_max") or 0.0)
                    if c1_max > c1_min:
                        # 用 say 真实 c1 中点映射到音色档（0-7）
                        c1_mid = (c1_min + c1_max) / 2.0
                        # 与 timbre_nids_from_mfcc 同映射：tanh(c1/4) 归一化
                        import math as _m
                        norm = max(0.0, min(1.0, (_m.tanh(c1_mid / 4.0) + 1.0) / 2.0))
                        timbre_slot = max(0, min(7, int(norm * 8)))
                        timbre_nid = _EXPR_TIMBRE_BASE + timbre_slot
                        self._ensure_expression_timbre_slot(timbre_nid)
                        self.snn.inject_input(timbre_nid, target_strength)
                        outputs2 = self.snn.step()
                        if outputs2.get(timbre_nid, False):
                            timbre_result["slot"] = timbre_nid
                            timbre_result["strengthened"] += self.snn._reward_modulated_strengthen(
                                timbre_nid, eta=eta, auto_create=True,
                                auto_create_weight=0.30,
                                restrict_to_hidden=True, cap_weight=1.5)
                        # cLTP 保护
                        for src, conns in self.snn.out_edges.items():
                            conn = conns.get(timbre_nid)
                            if conn is not None and conn.memory_stage < 2:
                                conn.memory_stage = 2
                except Exception as te:
                    timbre_result = {"ok": False, "error": str(te)}

                # ── 停顿校准：say 真实停顿结构 → 表达侧停顿槽 ──
                # say 真实语音的句界长停（pause_long）与手搓合成的差异
                # 作训练信号：say 有明显长停 → 强化表达侧 long 槽（2957），
                # 让 SNN 学会「这个信号 → 说话时停久一点（句界）」。
                pause_result = {"ok": True, "slot": None, "strengthened": 0}
                try:
                    say_pause_long = int(say_p.get("pause_long") or 0)
                    say_pause_max = int(say_p.get("pause_max") or 0)
                    from services.brain.phoneme_channel import _PAUSE_LONG_THRESHOLD
                    if say_pause_long > 0 or say_pause_max >= _PAUSE_LONG_THRESHOLD:
                        pause_nid = _EXPR_PAUSE_BASE + 1  # long 槽
                        self._ensure_expression_pause_slot(pause_nid)
                        self.snn.inject_input(pause_nid, target_strength)
                        outputs3 = self.snn.step()
                        if outputs3.get(pause_nid, False):
                            pause_result["slot"] = pause_nid
                            pause_result["strengthened"] += self.snn._reward_modulated_strengthen(
                                pause_nid, eta=eta, auto_create=True,
                                auto_create_weight=0.30,
                                restrict_to_hidden=True, cap_weight=1.5)
                        for src, conns in self.snn.out_edges.items():
                            conn = conns.get(pause_nid)
                            if conn is not None and conn.memory_stage < 2:
                                conn.memory_stage = 2
                except Exception as pe:
                    pause_result = {"ok": False, "error": str(pe)}

                # cLTP 保护：声调槽入边豁免修剪
                for src, conns in self.snn.out_edges.items():
                    conn = conns.get(best_tone_nid)
                    if conn is not None and conn.memory_stage < 2:
                        conn.memory_stage = 2
                self._stats["training_count"] += 1
                return {
                    "ok": True, "f0_target": round(f0_mean, 1),
                    "f0_deviation": round(f0_deviation, 3),
                    "synth_gap": round(synth_gap, 1),
                    "target_tone_slot": best_tone_nid,
                    "target_strength": round(target_strength, 2),
                    "fired": fired, "strengthened": strengthened,
                    "timbre": timbre_result,
                    "pause": pause_result,
                }
            finally:
                self.snn.plasticity_core_freeze = saved_freeze
        except Exception as e:
            logger.warning(f"snn_region: acoustic calibration failed: {e}")
            return {"ok": False, "reason": str(e)}

    def train_expression_mode(self, signal: NeuralSignal, mode: str,
                              was_correct: bool = True,
                              eta: float = 0.02) -> dict:
        """训练 SNN 学会选择表达模式（text/voice/both/silent）。

        表达模式是 SNN 的决策维度，与业务决策同等重要——用户说
        「SNN 早晚要自己说话」，voice 偏好必须靠反馈学会，
        不能靠默认值硬填。

        难点：expr 槽 2940-2943 落在 concept_freeze_start=220 冻结区内，
        _reward_modulated_strengthen 的目标冻结保护会直接 return（保护
        概念区 220+ 不被外部驱动污染）。此处训练的是**专属决策槽**，
        不是概念内容，故临时关闭 plasticity_core_freeze（仅本次训练）。

        Args:
            signal: 原始信号（重放输入模式，让隐藏层放电形成因果链）
            mode: "text" | "voice" | "both" | "silent"
            was_correct: True 强化该模式；False 削弱该模式（竞争收敛）
            eta: 学习步长

        Returns: 学习结果摘要
        """
        slot = _expression_mode_nid(mode)
        if slot is None:
            return {"ok": False, "reason": f"unknown expression mode: {mode}"}
        try:
            self._ensure_expression_mode_slot(slot)
        except Exception:
            pass
        try:
            input_neurons = self._encode_signal(signal)
        except Exception as e:
            return {"ok": False, "reason": f"encode failed: {e}"}

        strength = 2.0 + (signal.urgency / 100.0) * 3.0
        # expr 槽在概念冻结区内；临时关闭冻结允许它成为学习目标。
        # 恢复在 finally，不泄漏到其他训练路径。
        saved_freeze = self.snn.plasticity_core_freeze
        self.snn.plasticity_core_freeze = False
        try:
            if was_correct:
                strengthened = 0
                fired = False
                for _ in range(3):
                    self.snn.reset_learning_state()
                    self.snn.inject_pattern(input_neurons, strength)
                    self.snn.step()  # 输入放电 → 隐藏层
                    self.snn.step()  # 隐藏层放电
                    # 外部注入目标槽 → 放电 → 回溯强化因果链（隐藏层→slot）
                    self.snn.inject_input(slot, 2.0)
                    outputs = self.snn.step()
                    if outputs.get(slot, False):
                        fired = True
                        strengthened += self.snn._reward_modulated_strengthen(
                            slot, eta=eta, auto_create=True,
                            auto_create_weight=0.30,
                            restrict_to_hidden=True, cap_weight=1.5,
                        )
                        break
                # 训练累积保护：本次创建的/已有的 slot 入边全部设 cLTP（豁免修剪）。
                # 2026-12-15 实测：auto_create 创建 w=0.15 边（fLTP）被回收 →
                # 训练不累积，25→2941 训练后即消失。设 memory_stage=2 永久豁免。
                for src, conns in self.snn.out_edges.items():
                    conn = conns.get(slot)
                    if conn is not None and conn.memory_stage < 2:
                        conn.memory_stage = 2
                self._stats["training_count"] += 1
                return {"ok": True, "mode": mode, "slot": slot,
                        "was_correct": True, "fired": fired,
                        "strengthened": strengthened}
            else:
                # 惩罚该模式：削弱驱动源→slot 的兴奋性入边（温和，保留下限）
                self.snn.reset_learning_state()
                self.snn.inject_pattern(input_neurons, strength)
                self.snn.step()
                self.snn.step()
                weakened = 0
                for src, conns in self.snn.out_edges.items():
                    conn = conns.get(slot)
                    if conn is not None and conn.weight > 0:
                        # 只削弱本次放电路径（与 train_from_feedback 方向2 一致）
                        if src == slot:
                            continue
                        src_neuron = self.snn.neurons[src] if src < len(self.snn.neurons) else None
                        if src_neuron is None or src_neuron.last_fire_time < 0:
                            continue
                        conn.weight = max(0.10, conn.weight * 0.92)
                        weakened += 1
                self._stats["training_count"] += 1
                self._stats["edges_penalized"] += weakened
                return {"ok": True, "mode": mode, "slot": slot,
                        "was_correct": False, "weakened": weakened}
        finally:
            self.snn.plasticity_core_freeze = saved_freeze

    def train_expression_tone(self, signal: NeuralSignal, tone: str,
                                was_correct: bool = True,
                                eta: float = 0.02) -> dict:
        """训练 SNN 学会表达声调（yinping/yangping/shang/qu）。

        表达侧声调槽（2944-2947）是**输出**维度——SNN 放电决定自己
        用什么调说话。与感知侧（1060-1063，音频输入注入）区分。

        复用 train_expression_mode 模式：临时关闭 plasticity_core_freeze
        （expr 槽在概念冻结区 220+ 内），让槽可学习。

        Args:
            signal: 原始信号（重放输入模式）
            tone: "yinping" | "yangping" | "shang" | "qu"
            was_correct: True 强化；False 削弱
            eta: 学习步长

        Returns: 学习结果摘要
        """
        slot = _expression_tone_nid(tone)
        if slot is None:
            return {"ok": False, "reason": f"unknown tone: {tone}"}
        try:
            self._ensure_expression_tone_slot(slot)
        except Exception:
            pass
        try:
            input_neurons = self._encode_signal(signal)
        except Exception as e:
            return {"ok": False, "reason": f"encode failed: {e}"}

        strength = 2.0 + (signal.urgency / 100.0) * 3.0
        saved_freeze = self.snn.plasticity_core_freeze
        self.snn.plasticity_core_freeze = False
        try:
            if was_correct:
                strengthened = 0
                fired = False
                for _ in range(3):
                    self.snn.reset_learning_state()
                    self.snn.inject_pattern(input_neurons, strength)
                    self.snn.step()
                    self.snn.step()
                    self.snn.inject_input(slot, 2.0)
                    outputs = self.snn.step()
                    if outputs.get(slot, False):
                        fired = True
                        strengthened += self.snn._reward_modulated_strengthen(
                            slot, eta=eta, auto_create=True,
                            auto_create_weight=0.30,
                            restrict_to_hidden=True, cap_weight=1.5,
                        )
                        break
                # 训练累积保护：slot 入边设 cLTP（豁免修剪）
                for src, conns in self.snn.out_edges.items():
                    conn = conns.get(slot)
                    if conn is not None and conn.memory_stage < 2:
                        conn.memory_stage = 2
                self._stats["training_count"] += 1
                return {"ok": True, "tone": tone, "slot": slot,
                        "was_correct": True, "fired": fired,
                        "strengthened": strengthened}
            else:
                self.snn.reset_learning_state()
                self.snn.inject_pattern(input_neurons, strength)
                self.snn.step()
                self.snn.step()
                weakened = 0
                for src, conns in self.snn.out_edges.items():
                    conn = conns.get(slot)
                    if conn is not None and conn.weight > 0:
                        if src == slot:
                            continue
                        src_neuron = self.snn.neurons[src] if src < len(self.snn.neurons) else None
                        if src_neuron is None or src_neuron.last_fire_time < 0:
                            continue
                        conn.weight = max(0.10, conn.weight * 0.92)
                        weakened += 1
                self._stats["training_count"] += 1
                self._stats["edges_penalized"] += weakened
                return {"ok": True, "tone": tone, "slot": slot,
                        "was_correct": False, "weakened": weakened}
        finally:
            self.snn.plasticity_core_freeze = saved_freeze

    def train_expression_timbre(self, signal: NeuralSignal, slot: int,
                                 was_correct: bool = True,
                                 eta: float = 0.02) -> dict:
        """训练 SNN 学会表达音色（0-7 档）。

        表达侧音色槽（2948-2955）是**输出**维度——SNN 放电决定自己
        用什么音色说话。与感知侧（1080-1087，音频 MFCC 注入）区分。

        复用 train_expression_mode 模式：临时关闭 plasticity_core_freeze
        （expr 槽在概念冻结区 220+ 内），让槽可学习。

        Args:
            signal: 原始信号（重放输入模式）
            slot: 音色档 0-7
            was_correct: True 强化；False 削弱
            eta: 学习步长

        Returns: 学习结果摘要
        """
        output_nid = _expression_timbre_nid(slot)
        if output_nid is None:
            return {"ok": False, "reason": f"unknown timbre slot: {slot}"}
        try:
            self._ensure_expression_timbre_slot(output_nid)
        except Exception:
            pass
        try:
            input_neurons = self._encode_signal(signal)
        except Exception as e:
            return {"ok": False, "reason": f"encode failed: {e}"}

        strength = 2.0 + (signal.urgency / 100.0) * 3.0
        saved_freeze = self.snn.plasticity_core_freeze
        self.snn.plasticity_core_freeze = False
        try:
            if was_correct:
                strengthened = 0
                fired = False
                for _ in range(3):
                    self.snn.reset_learning_state()
                    self.snn.inject_pattern(input_neurons, strength)
                    self.snn.step()
                    self.snn.step()
                    self.snn.inject_input(output_nid, 2.0)
                    outputs = self.snn.step()
                    if outputs.get(output_nid, False):
                        fired = True
                        strengthened += self.snn._reward_modulated_strengthen(
                            output_nid, eta=eta, auto_create=True,
                            auto_create_weight=0.30,
                            restrict_to_hidden=True, cap_weight=1.5,
                        )
                        break
                # 训练累积保护：slot 入边设 cLTP（豁免修剪）
                for src, conns in self.snn.out_edges.items():
                    conn = conns.get(output_nid)
                    if conn is not None and conn.memory_stage < 2:
                        conn.memory_stage = 2
                self._stats["training_count"] += 1
                return {"ok": True, "timbre": slot, "slot": output_nid,
                        "was_correct": True, "fired": fired,
                        "strengthened": strengthened}
            else:
                self.snn.reset_learning_state()
                self.snn.inject_pattern(input_neurons, strength)
                self.snn.step()
                self.snn.step()
                weakened = 0
                for src, conns in self.snn.out_edges.items():
                    conn = conns.get(output_nid)
                    if conn is not None and conn.weight > 0:
                        if src == output_nid:
                            continue
                        src_neuron = self.snn.neurons[src] if src < len(self.snn.neurons) else None
                        if src_neuron is None or src_neuron.last_fire_time < 0:
                            continue
                        conn.weight = max(0.10, conn.weight * 0.92)
                        weakened += 1
                self._stats["training_count"] += 1
                self._stats["edges_penalized"] += weakened
                return {"ok": True, "timbre": slot, "slot": output_nid,
                        "was_correct": False, "weakened": weakened}
        finally:
            self.snn.plasticity_core_freeze = saved_freeze

    def train_expression_pause(self, signal: NeuralSignal, name: str,
                               was_correct: bool = True,
                               eta: float = 0.02) -> dict:
        """训练 SNN 学会表达停顿（short/long）。

        表达侧停顿槽（2956-2957）是**输出**维度——SNN 放电决定自己
        说话时音节间隙多长（节奏）。与感知侧（1092-1093，音频清音段
        注入）区分。

        复用 train_expression_mode 模式：临时关闭 plasticity_core_freeze
        （expr 槽在概念冻结区 220+ 内），让槽可学习。

        Args:
            signal: 原始信号（重放输入模式）
            name: "short" | "long"
            was_correct: True 强化；False 削弱
            eta: 学习步长

        Returns: 学习结果摘要
        """
        output_nid = _expression_pause_nid(name)
        if output_nid is None:
            return {"ok": False, "reason": f"unknown pause: {name}"}
        try:
            self._ensure_expression_pause_slot(output_nid)
        except Exception:
            pass
        try:
            input_neurons = self._encode_signal(signal)
        except Exception as e:
            return {"ok": False, "reason": f"encode failed: {e}"}

        strength = 2.0 + (signal.urgency / 100.0) * 3.0
        saved_freeze = self.snn.plasticity_core_freeze
        self.snn.plasticity_core_freeze = False
        try:
            if was_correct:
                strengthened = 0
                fired = False
                for _ in range(3):
                    self.snn.reset_learning_state()
                    self.snn.inject_pattern(input_neurons, strength)
                    self.snn.step()
                    self.snn.step()
                    self.snn.inject_input(output_nid, 2.0)
                    outputs = self.snn.step()
                    if outputs.get(output_nid, False):
                        fired = True
                        strengthened += self.snn._reward_modulated_strengthen(
                            output_nid, eta=eta, auto_create=True,
                            auto_create_weight=0.30,
                            restrict_to_hidden=True, cap_weight=1.5,
                        )
                        break
                for src, conns in self.snn.out_edges.items():
                    conn = conns.get(output_nid)
                    if conn is not None and conn.memory_stage < 2:
                        conn.memory_stage = 2
                self._stats["training_count"] += 1
                return {"ok": True, "pause": name, "slot": output_nid,
                        "was_correct": True, "fired": fired,
                        "strengthened": strengthened}
            else:
                self.snn.reset_learning_state()
                self.snn.inject_pattern(input_neurons, strength)
                self.snn.step()
                self.snn.step()
                weakened = 0
                for src, conns in self.snn.out_edges.items():
                    conn = conns.get(output_nid)
                    if conn is not None and conn.weight > 0:
                        if src == output_nid:
                            continue
                        src_neuron = self.snn.neurons[src] if src < len(self.snn.neurons) else None
                        if src_neuron is None or src_neuron.last_fire_time < 0:
                            continue
                        conn.weight = max(0.10, conn.weight * 0.92)
                        weakened += 1
                self._stats["training_count"] += 1
                self._stats["edges_penalized"] += weakened
                return {"ok": True, "pause": name, "slot": output_nid,
                        "was_correct": False, "weakened": weakened}
        finally:
            self.snn.plasticity_core_freeze = saved_freeze

    def _cooperative_yield(self) -> None:
        """图锁持有者主动让出（2026-12-29）。

        训练（train_from_feedback ~550ms）与发育（~2.8s）都在后台线程持
        _GRAPH_LOCK 运行。若有推理正在等锁（_REASON_WAITING），就在这里放锁
        让推理先跑完——否则推理会等满整个持锁时长，被协调器 2s 预算杀掉
        退化成 concepts JSON。调用方必须已持有 _GRAPH_LOCK（同一线程）。
        """
        if not _REASON_WAITING.is_set():
            return
        _GRAPH_LOCK.release()
        try:
            _dl = time.monotonic() + 5.0
            while _REASON_WAITING.is_set() and time.monotonic() < _dl:
                time.sleep(0.003)
            time.sleep(0.005)
        finally:
            _GRAPH_LOCK.acquire()

    @_graph_serialized_sync
    def train_from_feedback(
        self,
        signal: NeuralSignal,
        correct_decision: str,
        was_correct: bool,
        wrong_decision: Optional[str] = None,
        eta: float = 0.02,
        inject_strength: float = 2.0,
        consolidate_level: float = 0.9,
    ) -> dict:
        """从反馈标注中学习。

        Args:
            signal: 原始信号(重放输入模式)
            correct_decision: 正确决策(如 "auto_approve")
            was_correct: 原始推理是否正确
            wrong_decision: 错误决策(was_correct=False 时用于惩罚;默认读 last_decision)
            consolidate_level: 快通道固化强度(0~1)。正确决策确认后把因果链
                一次性升到该水平。默认 0.9 → 记忆梯度升 cLTP(stage2, 永久记忆)。
                这是「经反馈确认的正确通路立即固化」的关键——否则快通道只到
                stage1(0.6), 强记忆永远停短期档。

        Returns:
            学习结果摘要
        """
        input_neurons = self._encode_signal(signal)
        target_output = self._decision_to_output_neuron(correct_decision)

        # ── 外部采信证据作为教师权重（双向非强制闭环的生效步）──
        # apply_external_label 只登记了 evidence（不强制），此处训练时真正生效：
        # SNN 已采信的外部标签 → 放大教师信号（eta 缩放）；未采信 → 常规。
        # 同时把外部标签与正确决策对齐验证（采信的证据是否与教师一致）。
        evidence_scale = 1.0
        evidence_reconciled = 0
        evidence_conflict = 0
        try:
            for n in self.snn.neurons:
                if n.disclosed and n.disclosure_evidence > 0.0:
                    # 该神经元是否参与当前目标输出路径？
                    # 简化：用采信度缩放教师信号（证据越高，教师信号越强）。
                    evidence_scale = max(evidence_scale, 1.0 + n.disclosure_evidence)
                    # 外部标签与正确决策的一致性检查（标签是决策名的证据）
                    if n.disclosure_label and n.disclosure_label in correct_decision:
                        evidence_reconciled += 1
                    elif n.disclosure_label:
                        evidence_conflict += 1
        except Exception:
            evidence_scale = 1.0
        self._stats["disclosure_evidence_scale"] = round(evidence_scale, 4)
        self._stats["disclosure_reconciled"] = evidence_reconciled
        self._stats["disclosure_conflict"] = evidence_conflict

        if target_output is None:
            # 新动作有新槽:动态注册输出槽(改变世界的新动作)
            target_output = self._ensure_dynamic_output_slot(correct_decision)
            if target_output is None:
                return {"ok": False, "reason": f"未知决策类型: {correct_decision}"}

        # P3 预测误差学习（自监督）：概念中继放电 → 预测输出层，
        # 误差驱动概念中继→输出权重调整。只调预测层边，不碰核心区。
        # 需要概念中继已放电（本训练调用前有推理），否则跳过。
        try:
            pred_learn = self._learn_prediction_error(signal, target_output, correct_decision)
            if pred_learn.get("ok"):
                self._stats["pred_learning_last"] = pred_learn
        except Exception as e:
            self._stats["pred_learning_last"] = {"ok": False, "reason": str(e)}

        # 目标导向强化:禁用 Hebbian LTD(被动削弱会磨弱新动作的探索连接)。
        # 只用 _reward_modulated_strengthen 做因果强化,不受被动 LTD 干扰。
        _saved_hebbian = self.snn.enable_hebbian
        self.snn.enable_hebbian = False
        # 渐进启用结构可塑性: 只在显式训练时演化(动态区≥40)。
        # 核心区冻结(plasticity_core_freeze)保护 0-39 不扰动 12/12。
        # 推理(reason)已设 enable_structural_plasticity=False, 此处显式开启。
        _saved_structural = self.snn.enable_structural_plasticity
        self.snn.enable_structural_plasticity = True

        # ── 自适应参数驱动: 从 readiness 读取(只读, 失败不阻断训练) ────
        # EWC 固化: 未成熟 → 强固化(保护教师蒸馏成果, 遗忘慢);
        #          成熟   → 弱固化(保留可塑, 遗忘快)。
        # 探索元参数: 未成熟 → 探索下限高/衰减慢/探测强;
        #             成熟   → 下限低/收敛快/探测精准。
        # Hebbian 内源: 随 readiness 退火, 成熟后 snn_iterate 自主生长。
        # 三组共用一次 readiness_score 计算, 避免重复读决策日志。
        if (getattr(self.snn, "ewc_adaptive", False)
                or getattr(self.snn, "exploration_adaptive", False)
                or getattr(self.snn, "hebbian_annealing", False)):
            rd = None
            comps = {}
            try:
                rd = self.readiness_score()
                comps = rd["components"]
            except Exception:
                rd = None
            if rd is not None:
                # EWC 固化: 用完整 readiness(含探索收敛与固化度)
                if getattr(self.snn, "ewc_adaptive", False):
                    try:
                        self._stats["ewc_adapted"] = self.snn.adapt_ewc_by_readiness(
                            rd["score"])
                    except Exception:
                        self._stats["ewc_adapted"] = {"error": "readiness_unavailable"}
                # 探索元参数: 只用与探索无关的分量(防学生刷自己的探索指标)
                if getattr(self.snn, "exploration_adaptive", False):
                    try:
                        maturity = (
                            comps["teacher_aligned"]
                            + comps["representation_stable"]
                            + comps["self_consistent"]
                        ) / 3.0
                        self._stats["exploration_adapted"] = (
                            self.snn.adapt_exploration_by_maturity(maturity)
                        )
                    except Exception:
                        self._stats["exploration_adapted"] = {
                            "error": "readiness_unavailable"}
            else:
                if getattr(self.snn, "ewc_adaptive", False):
                    self._stats["ewc_adapted"] = {"error": "readiness_unavailable"}
                if getattr(self.snn, "exploration_adaptive", False):
                    self._stats["exploration_adapted"] = {"error": "readiness_unavailable"}
            # Hebbian 内源退火: 用完整 readiness(它是"学生自己巩固网络"的总指标,
            # 与探索无自反馈风险——autonomy 不在 readiness 的任何分量里)
            if getattr(self.snn, "hebbian_annealing", False):
                if rd is not None:
                    try:
                        self._stats["hebbian_adapted"] = (
                            self.snn.adapt_hebbian_autonomy(rd["score"])
                        )
                    except Exception:
                        self._stats["hebbian_adapted"] = {
                            "error": "readiness_unavailable"}
                else:
                    self._stats["hebbian_adapted"] = {
                        "error": "readiness_unavailable"}

        self._stats["training_count"] += 1
        self._stats["micro_learn_steps"] += 1

        # 三阶段训练:输入 → 传播 → 奖励 → STDP
        # 关键:注入输入后先 step 让隐藏层放电,再注入输出
        # 这样 hidden.last_fire_time < output.last_fire_time,STDP 才能生效
        strength = 2.0 + (signal.urgency / 100.0) * 3.0
        eta = 0.02  # 微学习步长
        # 外部采信证据缩放教师信号（非强制：仅当 SNN 采信后才放大）
        eta = eta * evidence_scale
        auto_create = False  # auto_create 会导致非选择性直连,LTD 实验结论:禁用

        if was_correct:
            # 正确决策 → 加强到正确输出的连接
            for _ in range(5):
                self._cooperative_yield()
                # 每次循环重置学习状态,确保 last_fire_time 只反映本次放电
                # (否则历史放电累积,_reward_modulated_strengthen 无差别加强)
                self.snn.reset_learning_state()
                self.snn.inject_pattern(input_neurons, strength)
                self.snn.step()  # t=N:   输入放电,传播到隐藏层
                self.snn.step()  # t=N+1: 隐藏层放电(事件到达)
                self.snn.inject_input(target_output, inject_strength)
                outputs = self.snn.step()  # t=N+2: 输出放电
                if outputs.get(target_output, False):
                    before = sum(
                        1 for src in self.snn.out_edges
                        for c in self.snn.out_edges[src].values()
                        if c.weight > 0.1
                    )
                    # 动态输出槽:针对性突触发生(只创建/加强隐藏层→新输出)
                    # 固定输出槽:保持 auto_create=False(LTD 实验结论)
                    is_dynamic_output = target_output >= 40
                    strengthened = self.snn._reward_modulated_strengthen(
                        target_output, eta=eta,
                        auto_create=is_dynamic_output,
                        auto_create_weight=0.15,
                        restrict_to_hidden=is_dynamic_output,
                        cap_weight=1.5 if is_dynamic_output else None,
                        consolidate_level=consolidate_level,
                    )
                    after = sum(
                        1 for src in self.snn.out_edges
                        for c in self.snn.out_edges[src].values()
                        if c.weight > 0.1
                    )
                    self._stats["edges_added"] += max(0, after - before)
                    self._stats["edges_strengthened"] += strengthened
        else:
            # 错误决策 → 惩罚原始输出,同时轻微加强正确输出
            original_decision = wrong_decision or self._stats.get("last_decision", "")
            penalty_output = self._penalty_target(original_decision)
            # 有概念向量时:惩罚也概念特异性(只削弱概念槽→原始输出),不碰全局——
            # 概念槽独立学习,全局网络不被污染(否则无概念信号也偏目标决策)。
            # 无概念向量时:传统全局惩罚(纠正全局路径)。
            _has_concept = bool((signal.payload or {}).get("_concept_vector"))
            if _has_concept and penalty_output is not None:
                # 概念特异性惩罚:削弱概念中继→原始输出(若有)
                cv = (signal.payload or {}).get("_concept_vector") or {}
                for concept_name in cv:
                    cnid = self.concept_registry.get(concept_name)
                    if cnid is None:
                        continue
                    relay_nid = self._concept_relay_nid(cnid)
                    if relay_nid < 0:
                        continue
                    conn = self.snn.out_edges.get(relay_nid, {}).get(penalty_output)
                    if conn is not None and conn.weight > 0:
                        # 只惩罚兴奋性边(概念中继→输出),抑制性边不碰
                        conn.weight = max(0.5, conn.weight * 0.95)
                        self._stats["edges_penalized"] += 1
            elif penalty_output is not None:
                # 温和惩罚:削弱 5%(原来 20% 太狠导致权重净流失/灾难性遗忘)
                # 且保留最小权重 0.5,避免关键决策路径被磨没。
                # 方向2(漂移根因):只惩罚**本次实际放电**的源→penalty_output 边,
                # 不惩罚所有指向 penalty_output 的边。原全局遍历会在错误反馈
                # 时惩罚大量无辜边(edges_penalized 远超 edges_strengthened,
                # 权重整体下压,护栏每 6 小时恢复基线)。
                # 先注入输入让隐藏层放电,记录本次放电路径。
                self.snn.reset_learning_state()
                self.snn.inject_pattern(input_neurons, strength)
                self.snn.step()
                self.snn.step()
                fired_sources = set()
                for n in self.snn.neurons:
                    if n.last_fire_time >= 0 and n.id != penalty_output:
                        fired_sources.add(n.id)
                penalized = 0
                for src in fired_sources:
                    conn = self.snn.out_edges.get(src, {}).get(penalty_output)
                    if conn is not None and conn.weight > 0:
                        # 只惩罚兴奋性边(weight>0)。抑制性边(负权重)不碰——
                        # max(0.5, 负×0.95) 会把抑制边错误提升为兴奋边。
                        conn.weight = max(0.5, conn.weight * 0.95)
                        penalized += 1
                # 若没有放电路径命中(边缘情况),回退到指向 penalty_output
                # 的直接入边(仅直接源,不再全局遍历)
                if penalized == 0:
                    for src in list(self.snn.out_edges.keys()):
                        if penalty_output in self.snn.out_edges[src]:
                            conn = self.snn.out_edges[src][penalty_output]
                            if conn.weight > 0:
                                conn.weight = max(0.5, conn.weight * 0.95)
                                self._stats["edges_penalized"] += 1
                else:
                    self._stats["edges_penalized"] += penalized
            # 少量加强正确输出(让下次推理偏向正确决策)
            # 有概念向量时跳过全局加强:概念槽学习应特异性(只加强概念→目标输出),
            # 不污染全局网络(否则无概念信号也偏目标决策)。
            # 无概念向量时保留传统纠错(全局加强)。
            if not _has_concept:
                for _ in range(2):
                    self._cooperative_yield()
                    self.snn.reset_learning_state()
                    self.snn.inject_pattern(input_neurons, strength)
                    self.snn.step()
                    self.snn.step()
                    self.snn.inject_input(target_output, inject_strength * 0.5)  # 较弱注入
                    outputs = self.snn.step()
                    if outputs.get(target_output, False):
                        # 方向2(漂移根因):错误分支加强必须 auto_create 受限隐藏层——
                        # 原 auto_create=False 导致错误反馈无法建立正确决策路径
                        # (如 expense/500 不激活 escalate 隐藏层,加强永远失败),
                        # 只惩罚不加强,权重净流失(penalized 420 vs strengthened 0)。
                        # restrict_to_hidden=True 只创建隐藏层→正确输出连接,
                        # 不创建输入→输出直连(LTD 实验教训:非选择性直连)。
                        is_dynamic_output = target_output >= 40
                        strengthened = self.snn._reward_modulated_strengthen(
                            target_output, eta=eta * 0.5,
                            auto_create=True,
                            auto_create_weight=0.15,
                            restrict_to_hidden=True,
                            cap_weight=1.5 if is_dynamic_output else None,
                        )
                        self._stats["edges_strengthened"] += strengthened

        # 方向3：概念→决策融合权重学习
        # 反馈的正确决策 → 概念教师，若概念向量该概念激活，加强其→通道权重
        self._learn_concept_decision_weights(signal, correct_decision, eta)

        # 通用认知学习：概念槽学会驱动正确决策
        # 无论 was_correct 与否，correct_decision 就是学习目标（用户纠正的决策）。
        # 错误路径下原始决策≠correct_decision，但概念槽仍应学会正确决策——
        # 否则概念永远学不会（生产 learn 场景多数是纠正错误，was_correct=False）
        self._learn_concept_drives_output(signal, target_output, eta)

        # 感受认知学习（方向B）：感受中继学会驱动正确决策
        # sentience 6 维感受（threat/urgency/familiarity 等）作为主 SNN 认知输入，
        # 感受中继→输出连接靠反馈学习收敛（威胁→escalate、熟悉→auto_approve），
        # 而非人工"金额≤1000→批准"语义。
        self._learn_sentience_drives_output(signal, target_output, eta)

        # 动态区(≥40)演化监控: 结构可塑性是否健康演化
        self._update_dyn_evolution_stats()

        self._auto_save()

        # 恢复 Hebbian 状态(推理时可能被 reason() 设为 False)
        self.snn.enable_hebbian = _saved_hebbian
        # 恢复结构可塑性状态(默认推理关, 训练开)
        self.snn.enable_structural_plasticity = _saved_structural

        return {
            "ok": True,
            "signal_type": signal.type,
            "correct_decision": correct_decision,
            "was_correct": was_correct,
            "input_neurons": input_neurons,
            "target_output": target_output,
            "edges_strengthened": self._stats.get("edges_strengthened", 0),
            "edges_added": self._stats.get("edges_added", 0),
            "edges_penalized": self._stats.get("edges_penalized", 0),
            "snn_stats": self.snn.stats(),
        }

    def _learn_concept_decision_weights(
        self, signal: NeuralSignal, correct_decision: str, eta: float = 0.02
    ) -> None:
        """方向3：概念→决策融合权重学习。

        反馈的正确决策映射为概念教师（approve→approval、escalate→escalation），
        若 signal.payload._concept_vector 中该概念激活，则上调该概念→通道权重，
        让下次推理更偏向正确决策方向（非固定系数）。
        """
        try:
            cv = (signal.payload or {}).get("_concept_vector")
            if not isinstance(cv, dict) or not cv:
                return
            # 决策 → 概念（与 cognitive_coder.learn_from_feedback 一致）
            decision_concept = {
                "auto_approve": "approval",
                "approve": "approval",
                "reject": "rejection",
                "escalate": "escalation",
                "flag": "escalation",
                "no_action": "novelty",
                "chat": "chitchat",
            }.get(correct_decision, "")
            if not decision_concept:
                return
            act = float(cv.get(decision_concept, 0) or 0)
            if act <= 0.05:
                return
            # 概念 → 通道（默认映射）
            concept_channel = {
                "approval": "mag",
                "escalation": "urg",
                "danger": "urg",
                "urgency": "urg",
            }.get(decision_concept, "")
            if not concept_channel:
                return
            cdw = self._stats.setdefault("concept_decision_weights", {})
            entry = cdw.setdefault(decision_concept, {})
            old_w = float(entry.get(concept_channel, 0.4 if concept_channel == "mag" else 0.6))
            # 学习率按概念激活强度缩放（激活越强越信任该反馈）
            new_w = old_w + eta * act
            entry[concept_channel] = min(_CONCEPT_W_CEIL, new_w)
            self._stats["concept_weight_updates"] = \
                self._stats.get("concept_weight_updates", 0) + 1
        except Exception:
            pass

    def _learn_concept_drives_output(
        self, signal: NeuralSignal, target_output: int, eta: float = 0.02
    ) -> None:
        """通用认知学习：概念槽学会驱动正确决策。

        正确反馈时，对概念向量中每个激活概念，加强其概念中继→隐藏层连接，
        让概念激活更强地传导到隐藏层，最终触发目标输出。

        机制：
        - 概念输入(220+) → 概念中继(230+) → 隐藏层(17/18/20/21/26)
        - 概念中继→隐藏层连接经加强后，概念激活能可靠驱动隐藏层放电
        - 隐藏层→目标输出由 _reward_modulated_strengthen 加强
        - 最终概念成为该决策的可靠触发（非硬编码映射，靠学习收敛）
        """
        try:
            cv = (signal.payload or {}).get("_concept_vector")
            if not isinstance(cv, dict) or not cv:
                return
            for concept_name, act in cv.items():
                if not concept_name or not isinstance(concept_name, str):
                    continue
                act = float(act or 0)
                if act <= 0.05:
                    continue
                nid = self.concept_registry.get(concept_name)
                # 无条件确保概念槽存在（幂等）：即使注册表已有映射，
                # 也确保输入神经元+中继+连接存在（旧网络可能映射有但神经元未建）
                ensured = self._ensure_concept_channel(concept_name)
                if ensured is not None:
                    nid = ensured
                if nid is None:
                    continue
                relay_nid = self._concept_relay_nid(nid)
                if relay_nid < 0:
                    continue
                # 概念中继→目标输出：突触发生 + 加强（概念激活直接驱动输出）
                # 经多次训练，概念槽能独立触发目标输出（不依赖隐藏层 AND 门）
                # 只加强目标输出直连，不加强 relay→hidden 的 escalate 路径——
                # 那是档位槽语义，概念不应接管（避免概念激活偏 escalate）
                conn = self.snn.out_edges.get(relay_nid, {}).get(target_output)
                if conn is None:
                    # 突触发生：建立中继→输出连接（初始与隐藏层同权重）
                    self.snn.connect(relay_nid, target_output, weight=_CONCEPT_RELAY_OUT_WEIGHT, step=1)
                    conn = self.snn.out_edges.get(relay_nid, {}).get(target_output)
                if conn is not None and conn.weight < self.snn.max_weight:
                    conn.weight = min(self.snn.max_weight, conn.weight + _CONCEPT_LEARN_ETA * act)
        except Exception:
            pass

    def _learn_sentience_drives_output(
        self, signal: NeuralSignal, target_output: int, eta: float = 0.02
    ) -> None:
        """感受认知学习（方向B）：感受中继学会驱动正确决策。

        sentience 6 维连续感受（threat/safety/interest/confusion/urgency/familiarity）
        作为主 SNN 的认知输入（202-207），经独立中继（216-221）连输出层。
        正确反馈时，对每个激活感受维度，加强其感受中继→目标输出连接，
        让"威胁→escalate、熟悉→auto_approve"等映射靠学习收敛，
        而非人工"金额≤1000→批准"语义。
        """
        try:
            sent = (signal.payload or {}).get("_sentience")
            if not isinstance(sent, dict) or not sent:
                return
            # 确保感受通道存在（幂等）
            self._ensure_sentience_channels()
            for i, dim in enumerate(_SENTIENCE_DIM_ORDER):
                act = sent.get(dim)
                if not isinstance(act, (int, float)) or act <= 0.05:
                    continue
                relay_nid = _SENTIENCE_RELAY_BASE + i
                if relay_nid >= self.snn.num_neurons:
                    continue
                conn = self.snn.out_edges.get(relay_nid, {}).get(target_output)
                if conn is None:
                    # 突触发生：建立感受中继→输出连接
                    self.snn.connect(relay_nid, target_output, weight=_SENTIENCE_RELAY_OUT_WEIGHT, step=1)
                    conn = self.snn.out_edges.get(relay_nid, {}).get(target_output)
                if conn is not None and conn.weight < self.snn.max_weight:
                    conn.weight = min(self.snn.max_weight, conn.weight + _CONCEPT_LEARN_ETA * float(act))
        except Exception:
            pass

    def _penalty_target(self, decision: str) -> Optional[int]:
        """错误反馈要惩罚的输出神经元。

        读出槽（logic_bit / logic_bit2）是观测通路：BRAIN_BIT_DECISION=win 时
        它可能成为 snn 决策，被 LLM 教师判错不该反过来惩罚读出链（O→槽）的边；
        "bit:*"（write 模式）也不对应任何槽 → None（不惩罚）。
        """
        if decision in _READOUT_ONLY_DECISIONS or decision in _BIND_DECISIONS:
            return None
        if str(decision or "").startswith(_BIT_DECISION_PREFIX):
            return None
        return self._decision_to_output_neuron(decision)

    def _decision_to_output_neuron(self, decision: str) -> Optional[int]:
        """决策类型 → 输出神经元 ID。支持固定 + 动态注册输出槽。"""
        for nid, dec in _OUTPUT_DECISION.items():
            if dec == decision:
                return nid
        # 动态注册输出动作
        return self.output_registry.get(decision)

    # ── 持久化 ──────────────────────────────────────────────

    def _auto_save(self):
        """自动保存网络状态和统计。

        测试隔离：self.auto_save = False 时跳过（避免单测频繁写盘拖慢）。
        探针只读：self.probe_readonly = True 时拦截写盘（2026-12-21，防探针
        回写生产网络造成并发写冲突损坏）。生产默认写盘，零回归。

        2026-12-23 加神经元数骤降保护：若当前神经元数 < 已落盘存档的 50% 且
        存档存在，判定异常（并发读损坏后的空网/重写），拒绝覆盖，保留原存档。
        """
        if self.probe_readonly:
            return
        if not getattr(self, "auto_save", True):
            return
        try:
            import json as _json
            import os as _os
            _cur = getattr(self.snn, "num_neurons", 0) or len(getattr(self.snn, "neurons", []))
            if _cur > 0:
                _prev = _on_disk_num_neurons(self.save_path)
                if _prev > 0 and _cur < _prev * 0.5:
                    logger.warning(
                        "snn: auto_save blocked — neuron drop %d -> %d "
                        "(<50%% of on-disk %d), preserving archive",
                        _prev, _cur, _prev,
                    )
                    return
            self.snn.save(self.save_path)
            if hasattr(self, "_stats"):
                self._save_stats()
            # 2026-12-26：语义域 save 已被节流（见 semantic_domain._SAVE_MIN_INTERVAL），
            # 网络落盘时顺带强制冲刷一次，保证不丢域统计。
            self._flush_semantic_domain()
        except Exception as e:
            logger.warning("snn_auto_save_failed: %s", str(e))

    def _flush_semantic_domain(self) -> None:
        """语义域统计落盘（只在 dirty 时，且忽略节流窗口）。"""
        sd = getattr(self, "_semantic_domain", None)
        if sd is None or not getattr(sd, "_save_dirty", False):
            return
        try:
            sd.save(force=True)
        except Exception as e:
            logger.warning("semantic_domain flush failed: %s", e)

    def save(self, force_json: bool = False) -> bool:
        """手动保存。force_json=True 时在 write 模式下也强制写一次 JSON 快照。"""
        # 探针只读模式：拦截任何显式写盘（2026-12-21）
        if self.probe_readonly:
            return False
        # 2026-12-05：保存前固化已学语块连接（EWC 保护），防后续训练/结构
        # 可塑性覆盖。consolidate 设 _ewc_importance，save 的 to_dict 会持久化。
        try:
            self.consolidate_lexeme_connections()
        except Exception as e:
            logger.warning(f"snn_region: consolidate before save failed: {e}")
        self._flush_semantic_domain()
        return self.snn.save(self.save_path, force_json=force_json)

    def snapshot_bin(self, tag: str = "", keep: int = 5):
        """二进制存档快照（启动 / 关闭 / 发版前各一份，保留最近 keep 份）。

        2026-12-28（阶段 2）：事件驱动快照——不在每次写盘时复制，只在
        启动、关闭、发版前各留一份 13MB 的副本；回档：
          python -m services.brain.netstore rollback <snn_network.bin>
        探针只读模式下不产生快照。
        """
        if getattr(self, "probe_readonly", False):
            return None
        try:
            from services.brain import netbin as _netbin
            from services.brain import netstore as _netstore
            bp = _netbin.bin_path_for(self.save_path)
            if not os.path.exists(bp):
                return None
            return _netstore.snapshot(bp, keep=keep, tag=tag)
        except Exception as e:
            logger.warning("snn: snapshot_bin failed (%s)", e)
            return None

    # ── 管理接口 ────────────────────────────────────────────

    def reset(self):
        """重置推理状态(不重置权重)。"""
        self.snn.reset()

    def reset_network(self):
        """重置为默认网络(清除所有学习)。"""
        self.snn = create_default_snn()
        self._stats = {
            "reason_calls": 0, "reason_hits": 0,
            "total_fires": 0, "last_decision": "",
            "last_confidence": 0.0, "training_count": 0,
            "edges_added": 0, "edges_strengthened": 0, "edges_penalized": 0,
            # 持续学习统计（重置后 train_from_feedback 依赖这些键，缺失会 KeyError）
            "exploration_rate": 0.1,
            "boundary_detected_count": 0,
            "ewc_protected_edges": 0,
            "micro_learn_steps": 0,
            # 动态区(≥40)演化监控: 结构可塑性是否健康演化
            "dyn_edges": 0,
            "dyn_step_spread": 0,
            "dyn_step_distinct": 0,
            "dyn_pruned": 0,
            "dyn_grown": 0,
            "dyn_last_updated": 0,
            # 概念→决策融合权重（深拷贝，避免内层共享）
            "concept_decision_weights": {
                k: dict(v) for k, v in _DEFAULT_CONCEPT_DECISION_WEIGHTS.items()
            },
        }
        self._auto_save()

    def _load_stats(self):
        import json
        if not os.path.exists(self._stats_path):
            return
        try:
            with open(self._stats_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            self._stats.update(data)
            # 2026-12-30：预测误差是「当前网络自洽度」的在线测量，重启后
            # 磁盘旧值不代表当前状态（实测重启后旧值 0.0 → teacher_aligned
            # 1.0 假满分）。清掉，等下次推理重算；readiness 会回退 shadow。
            for _k in ("prediction_error", "prediction_match_prob",
                       "prediction_top_match", "prediction_n_pos",
                       "prediction_top_prob", "prediction_second_prob",
                       "prediction_actual_n", "prediction_concept_relay_fired",
                       "prediction_precision", "prediction_recall"):
                self._stats.pop(_k, None)
        except Exception as e:
            logger.warning("snn: stats load failed: %s", str(e))

    def _save_stats(self):
        import json
        try:
            with open(self._stats_path, "w", encoding="utf-8") as f:
                json.dump(self._stats, f, ensure_ascii=False)
        except Exception as e:
            logger.warning("snn: stats save failed: %s", str(e))

    def _update_dyn_evolution_stats(self):
        """动态区(≥40)演化监控。

        统计动态区边数/步长分布, 对比上次快照检测修剪/生长。
        用于观察结构可塑性(通断/步长)是否健康演化, 供看板/护栏决策。
        """
        import time
        snn = self.snn
        # 概念区(>= concept_freeze_start)冻结，不算可演化动态区。
        # A6 预注册核心概念后概念区边增多，不能污染动态区演化统计。
        dyn_cap = getattr(snn, "concept_freeze_start", 220)
        dyn_edges = 0
        dyn_steps = []
        for src, conns in snn.out_edges.items():
            for tgt, conn in conns.items():
                if src >= dyn_cap or tgt >= dyn_cap:
                    continue  # 概念区冻结
                if src >= 40 or tgt >= 40:
                    dyn_edges += 1
                    dyn_steps.append(conn.step)

        prev_edges = self._stats.get("dyn_edges", 0)
        cur = {
            "dyn_edges": dyn_edges,
            "dyn_step_spread": (max(dyn_steps) - min(dyn_steps)) if dyn_steps else 0,
            "dyn_step_distinct": len(set(dyn_steps)) if dyn_steps else 0,
            "dyn_pruned": max(0, prev_edges - dyn_edges),  # 边减少=修剪
            "dyn_grown": max(0, dyn_edges - prev_edges),    # 边增加=生长
            "dyn_last_updated": int(time.time()),
        }
        # 累计修剪/生长(非覆盖, 观察总量)
        self._stats["dyn_pruned_total"] = self._stats.get("dyn_pruned_total", 0) + cur["dyn_pruned"]
        self._stats["dyn_grown_total"] = self._stats.get("dyn_grown_total", 0) + cur["dyn_grown"]
        self._stats.update(cur)

    @_graph_serialized_sync
    def sleep_prune(self) -> dict:
        """睡眠大规模修剪：对应人脑睡眠突触稳态（SHY）的集中修剪。

        与清醒时的 _homeostatic_prune（细水长流、batch 小）不同：
        - 全探索区（40-219）统一修剪，batch 大幅提高
        - 按权重升序剪（最弱先剪），保护 EWC 高重要性/高权重边
        - 核心区（<40）与概念区（220+）冻结不剪

        由 BrainCore _endogenous_tick 的 rest 阶段触发（长时间无外部信号）。
        """
        snn = self.snn
        if not snn.enable_sleep_prune:
            return {
                "ok": False,
                "skipped": "sleep_prune_disabled",
                "pruned": 0,
                "pruned_signatures": [],
            }

        # 全探索区统一修剪（40-219），batch 大幅提高
        saved_batch = snn.homeostatic_prune_batch
        saved_interval = snn.homeostatic_check_interval
        snn.homeostatic_prune_batch = max(saved_batch, 20)  # 睡眠集中修剪 batch 提高
        try:
            pruned_total = 0
            regions = snn._get_homeostatic_regions()
            # 结构外化：收集被剪子网签名（图是慢记忆，SNN 是快记忆）
            pruned_signatures: list = []
            # 若默认只覆盖 40-99/100-195，扩展到 40-219（探索区全覆盖）
            covered = set()
            for start, end, _target in regions:
                region_neurons = [nid for nid in range(start, end)
                                  if nid < snn.num_neurons and nid not in snn._recycled]
                if not region_neurons:
                    continue
                # 拓扑聚类细分（复用现有逻辑）
                clusters = snn._cluster_by_topology(region_neurons)
                for cluster in clusters:
                    if not cluster:
                        continue
                    # 直接数 cluster 内出边连接数（无 _count_edges_for 辅助）
                    before = sum(len(snn.out_edges.get(src, {})) for src in cluster)
                    # 结构外化：修剪前快照（被剪子网签名提取）
                    before_snapshot = {src: dict(snn.out_edges.get(src, {})) for src in cluster}
                    snn._homeostatic_prune(cluster, start, end, snn.homeostatic_target_ratio)
                    after = sum(len(snn.out_edges.get(src, {})) for src in cluster)
                    pruned_total += max(0, before - after)
                    covered.update(cluster)
                    # 结构外化：修剪后对比提取被剪子网签名（睡眠记忆整理）
                    sig = self._pruned_subnet_signature(before_snapshot, snn.out_edges)
                    if sig:
                        pruned_signatures.append(sig)
            # 零度节点回收（睡眠也做）
            if snn.homeostatic_zero_recycle:
                for start, end, _t in regions:
                    region_neurons = [nid for nid in range(start, end)
                                      if nid < snn.num_neurons and nid not in snn._recycled]
                    if region_neurons:
                        snn._recycle_zero_neurons(region_neurons, snn.time)
            self._stats["sleep_prune_count"] = self._stats.get("sleep_prune_count", 0) + 1
            self._stats["sleep_prune_total"] = self._stats.get("sleep_prune_total", 0) + pruned_total
            self._auto_save()
            return {
                "ok": True,
                "pruned": pruned_total,
                "covered": len(covered),
                "total": snn.stats()["num_edges"],
                "pruned_signatures": pruned_signatures,
            }
        finally:
            snn.homeostatic_prune_batch = saved_batch

    def _pruned_subnet_signature(self, before_snapshot: Dict[int, Dict[int, float]], after_out_edges) -> str:
        """修剪前后对比 → 被剪子网局部签名（结构外化）。

        只外化被剪的结构（不是全网络），图节点大小可控、语义聚焦。
        被剪边 = before 有但 after 无（权重降为 0 也视作剪掉）。

        Args:
            before_snapshot: 修剪前 {src: {tgt: weight}}
            after_out_edges: 修剪后 snn.out_edges（含全部 src）

        Returns:
            局部签名字符串；无被剪边返回 ""。
        """
        try:
            from services.brain.struct_externalize import edges_to_signature

            pruned: list = []
            for src, tgts in (before_snapshot or {}).items():
                after_tgts = (after_out_edges or {}).get(src, {})
                for tgt, conn in tgts.items():
                    if tgt not in after_tgts:
                        w = getattr(conn, "weight", 0.0) or 0.0
                        pruned.append((int(src), int(tgt), float(w)))
                    elif getattr(after_tgts.get(tgt), "weight", 0.0) <= 0.001:
                        w = getattr(conn, "weight", 0.0) or 0.0
                        pruned.append((int(src), int(tgt), float(w)))
            return edges_to_signature(pruned)
        except Exception as exc:
            logger.debug("pruned_subnet_signature_failed: %s", exc)
            return ""

    def _ruminate_modes(self, n: int = 3) -> Optional[dict]:
        """反刍：回放最近关键模式（优先活动模式，回退决策日志）。

        关键模式 = 高置信度 + 高紧迫度的经验（值得反复巩固）。
        从日志读 input_neurons 直接重放（避免重新编码触发开放集扩张）。
        对应人脑睡眠期尖波涟漪（sharp-wave ripple）的再激活——内源重演，
        不是外部刺激。

        升级（流处理本体论）：优先回放**真实活动模式**（activity_trace）——
        即最近一次推理的逐帧放电序列，而非仅回放输入神经元。
        活动模式包含中间层放电，回放它让内源迭代更贴近真实传播路径。

        Returns:
            {inputs, strength, replayed, top_modes, source} 或 None（无可用日志）
            source: "activity_trace"（回放真实放电序列）或 "decision_log"（回退）
        """
        # ── 优先：真实活动模式回放（活动流底座）──
        # 最近一次推理的 activity_trace 记录了逐帧放电序列。
        # 用活动帧的 active 神经元作为注入目标（含中间层/输出层），
        # 而非仅 input_neurons——回放更完整、更贴近真实传播。
        trace = getattr(self, "_last_activity_trace", None) or []
        if trace:
            output_set = set(getattr(self, "_OUTPUT_NEURONS", [32, 33, 34, 35, 36, 37]))
            active_union: list[int] = []
            # 优先用窗口累计集（window_fired）：本次推理整个窗口内放过电的全部神经元。
            # 瞬时口径（active）因放电后膜电位清零+不应期，每步只抓 3-5 个，
            # 10 步合并仅 8 个 → 回放只能重放极少数神经元，内源活性几乎缺失。
            # 向后兼容：旧 trace 无 window_fired 键时回退用 active。
            for f in trace:
                wf = f.get("window_fired")
                for nid in (wf if wf is not None else f.get("active", [])):
                    # 排除输出层：回放是内源保持活性，不直接触发输出决策
                    # （输出层放电影响 _decode_output，回放不该产生决策）
                    if nid in output_set:
                        continue
                    if nid not in active_union:
                        active_union.append(nid)
            if active_union:
                return {
                    "inputs": active_union[:20],  # 上限 20
                    "strength": 1.5,
                    "replayed": len(trace),
                    "top_modes": [
                        {"frame_step": f.get("step"), "t": f.get("t"),
                         "active": f.get("active", [])}
                        for f in trace[:3]
                    ],
                    "source": "activity_trace",
                }

        # ── 回退：决策日志 input_neurons ──
        if not os.path.exists(self._decision_log_path):
            return None
        try:
            entries = []
            with open(self._decision_log_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        e = json.loads(line)
                        entries.append(e)
                    except json.JSONDecodeError:
                        continue
            if not entries:
                return None
            # 最近 N 条，按置信度×紧迫度排序（关键=值得巩固）
            recent = entries[-30:]  # 窗口：最近 30 条
            def _score(e):
                conf = float(e.get("confidence", 0.0))
                urg = float(e.get("urgency", 0.0))
                return conf * (0.5 + urg / 100.0)
            recent.sort(key=_score, reverse=True)
            top = recent[:n]
            if not top:
                return None
            # 用最高分模式的 input_neurons 回放（合并前 n 个的输入）
            inputs = []
            for e in top:
                for nid in e.get("input_neurons", []):
                    if nid not in inputs:
                        inputs.append(nid)
            # 内源弱脉冲（回放不强化，保持活性）
            strength = 1.5
            return {
                "inputs": inputs[:20],  # 上限 20 输入神经元
                "strength": strength,
                "replayed": len(top),
                "top_modes": [
                    {"signal_type": e.get("signal_type"), "decision": e.get("decision"),
                     "confidence": round(float(e.get("confidence", 0.0)), 4),
                     "urgency": int(e.get("urgency", 0))}
                    for e in top
                ],
                "source": "decision_log",
            }
        except Exception as exc:
            logger.warning("ruminate failed: %s", str(exc))
            return None

    @_graph_serialized_sync
    def snn_iterate(self) -> dict:
        """独立 SNN 迭代：定期驱动一次前向传播（无外部反馈）。

        解决"迭代周期完全依赖信号到达"的问题：
        - 用最近一次推理的上下文/工作记忆驱动
        - 无外部信号时用内源脉冲（保持 SNN 活性：放电/探索/EWC 更新）
        - 不改变权重（无反馈，enable_hebbian=False，同推理语义）

        由 BrainCore 独立迭代调度触发（可配置 snn_iteration_interval）。
        """
        snn = self.snn
        # 保留学习状态但推理语义：不改变权重
        saved_hebbian = snn.enable_hebbian
        saved_structural = snn.enable_structural_plasticity
        saved_eta_plus = snn.eta_plus
        saved_eta_minus = snn.eta_minus
        # 内源自主生长(清醒期突触生长, 人脑 SHY 对应): 随 readiness 退火。
        # enable_hebbian 在 reason/train 两条路径被强制 False(1036/1332),
        # snn_iterate 是唯一有落点的路径——无真实反馈、不产出决策。
        # 强度由 autonomy(0~1) 缩放 eta_plus/eta_minus, 不碰 _hebbian_update
        # 核心公式(避免破坏其他 enable_hebbian=True 的路径与向后兼容)。
        autonomy = 0.0
        if getattr(snn, "hebbian_annealing", False):
            autonomy = max(0.0, min(1.0, float(getattr(snn, "_hebbian_autonomy", 0.0))))
            snn.enable_hebbian = autonomy > 0.0
            snn.eta_plus = saved_eta_plus * autonomy
            snn.eta_minus = saved_eta_minus * autonomy
        else:
            snn.enable_hebbian = False
        snn.enable_structural_plasticity = False
        try:
            # 内源脉冲：优先反刍（回放最近关键模式），无日志则用固定感受神经元
            # ── 反刍扩展（你 2026-11-29 02:43 指出的第 2 步）──
            # 从决策日志取最近 N 个关键模式回放，代替单一固定脉冲：
            #   - 关键模式 = 高置信度 + 高紧迫度（值得反复巩固的经验）
            #   - 回放不是外部刺激，是内源重演（人脑睡眠期尖波涟漪/再激活对应）
            #   - 不改权重（同推理语义），但保持网络活性 + 让路径持续放电
            # 内源信号不是新概念类型，不该触发开放集扩张——用日志存好的 input_neurons
            replay = self._ruminate_modes(n=3)
            if replay:
                inputs = replay["inputs"]
                strength = replay["strength"]
                rumination = replay
            else:
                inputs = [_SENTIENCE_BASE]  # 固定感受神经元（threat），不扩张网络
                strength = 1.5  # 内源弱脉冲
                rumination = {"replayed": 0, "top_modes": []}
            outputs, boundary_detected, window_fires, activity_trace = snn.step_with_learning(
                inputs, strength, triggers=self._collect_firings(),
            )
            # 静息统计（2026-12-31）：内源迭代同样开窗，计入累计沉降/兜底
            self._record_rest_stats()
            # 活动流：内源迭代的逐帧放电序列
            self._last_activity_trace = activity_trace
            self._stats["last_activity_trace"] = activity_trace
            active = [n.id for n in snn.neurons
                      if n.last_fire_time >= 0 and (snn.time - n.last_fire_time) <= 10]
            result = self._decode_output(outputs, active, window_fires=window_fires)
            self._stats["snn_iterations"] = self._stats.get("snn_iterations", 0) + 1
            self._stats["last_snn_iterate_ts"] = time.time()
            # 说话计划工作记忆回路：内源迭代同步 plan attractor 状态
            plan_status = {}
            try:
                if hasattr(self, "plan_attractor"):
                    plan_status = self.plan_attractor.status()
            except Exception as _pe:
                plan_status = {"error": str(_pe)}
            return {
                "ok": True,
                "decision": result.decision if result else None,
                "confidence": result.confidence if result else 0.0,
                "boundary_detected": boundary_detected,
                "exploration_rate": snn._exploration_rate,
                # 内源自主生长强度(随 readiness 退火), 0=未启用/未成熟
                "hebbian_autonomy": round(autonomy, 4),
                # 反刍信息
                "rumination": rumination,
                # 流输出：本次内源迭代的逐帧活动轨迹
                "activity_trace": activity_trace,
                # 说话计划工作记忆回路状态
                "plan_attractor": plan_status,
            }
        except Exception as e:
            logger.warning("snn_iterate_error: %s", e)
            return {"ok": False, "error": str(e)}
        finally:
            snn.enable_hebbian = saved_hebbian
            snn.enable_structural_plasticity = saved_structural
            snn.eta_plus = saved_eta_plus
            snn.eta_minus = saved_eta_minus

    def _proliferation_pressure(self) -> float:
        """增殖压力 0~1：SNN 对自身神经元容量的内部需求评估。

        压力来源（开放集识别信号，代表"SNN 认识到自己不认识/不够用"）：
        1. out_of_scope 累计 — 声明过"这类信号我不负责"（反复遇到边界）
        2. boundary_detected — 能力逼近信号（网络接近其判别边界）
        3. 陌生类型占比 — 大量类型被拒收说明认知容量饱和

        返回 0~1，>0.5 视为"神经元不够用"，触发压力感知增殖。

        注意：只读评估，不改任何状态。压力高不代表故障，而是
        SNN 的"成长需求"信号（类比小孩说"我要学更多"）。
        """
        s = self._stats
        # 1) 能力边界清单累计（_out_of_scope 是 dict，取长度）
        n_scope = len(self._out_of_scope)
        scope_p = min(1.0, n_scope / 10.0)  # 10 个边界类型 → 满压

        # 2) 边界检测累计（能力逼近，取 min 到 1）
        n_boundary = s.get("boundary_detected_count", 0)
        boundary_p = min(1.0, n_boundary / 20.0)  # 20 次边界逼近 → 满压

        # 3) 陌生类型占比（_out_of_scope 里 known_type=False 的比例）
        unknown = sum(1 for v in self._out_of_scope.values() if not v.get("known_type", True))
        n_total = len(self._out_of_scope)
        unknown_p = (unknown / n_total) if n_total else 0.0

        # 4) 主动增殖请求（时间衰减）：SNN 直接发出的"我要长神经元"信号。
        #    out_of_scope 事件抬升 _proliferation_request，随时间衰减。
        #    这是"请求增加神经元"的主动反馈——不认识新类型立即反映，
        #    不依赖 _out_of_scope 被动累计（当前累计 10 种类型才满压，太钝）。
        import time as _t
        req_p = 0.0
        if self._proliferation_request > 0 and self._proliferation_request_ts > 0:
            elapsed = _t.time() - self._proliferation_request_ts
            if elapsed < 3600:  # 1 小时内有效
                req_p = self._proliferation_request * (1.0 - elapsed / 3600.0)
            else:
                self._proliferation_request = 0.0

        # 加权：边界清单为主（反复不认识是主信号），主动请求次之，
        # 边界逼近第三，陌生占比第四。主动请求权重高——它是"即时需求"信号。
        pressure = (0.45 * scope_p + 0.35 * req_p + 0.15 * boundary_p + 0.05 * unknown_p)
        return max(0.0, min(1.0, pressure))

    def development_tick(self) -> dict:
        """发育循环：增殖→突触探索→自发分簇→修剪（发育式结构形成）。

        用户 2026-11-26 洞察：人脑先增殖再分化、突触从无到有探索；
        当前 SNN 增殖分化骨架未形成。

        由 BrainCore _endogenous_tick 的 rest 阶段触发（睡眠期发育），
        或手动调用 /brain/dev/tick。

        与 sleep_prune（睡眠修剪）互补：
        - sleep_prune: 修剪已有边（突触稳态）
        - development_tick: 增殖+探索新边+分化（结构形成）

        安全：只在动态区(40-199)生长，核心区(0-39)完全不动。
        """
        try:
            pressure = self._proliferation_pressure()
            # 2026-12-29：发育循环在后台线程持图锁运行（≈9s）。装协作让出钩子：
            # 一旦有推理在等图锁（_REASON_WAITING），就在发育内部的让出点
            # （development._yield_point）放锁让推理先跑完再继续——否则这段时间
            # 到达的聊天请求会等满 9s 被协调器 2s 预算杀掉，退化成 concepts JSON。
            def _yield_hook():
                if not _REASON_WAITING.is_set():
                    return
                _GRAPH_LOCK.release()
                try:
                    _dl = time.monotonic() + 5.0
                    while _REASON_WAITING.is_set() and time.monotonic() < _dl:
                        time.sleep(0.003)
                    time.sleep(0.005)
                finally:
                    _GRAPH_LOCK.acquire()

            _GRAPH_LOCK.acquire()
            try:
                self.dev_driver._yield_hook = _yield_hook
                result = self.dev_driver.run_development_cycle(
                    time=self.snn.time, pressure=pressure)
                # 2026-12-30：推进孤岛征用 probation 台账（放电验收 / 超窗还原释放）
                try:
                    if self._orphan_ledger is not None:
                        from services.brain import orphan_pool as _op
                        result["orphan_recruit"] = _op.sweep(
                            self.snn, self._orphan_ledger)
                except Exception as _e_sw:
                    logger.warning("snn: orphan sweep failed: %s", _e_sw)
                self._stats["development_ticks"] = self._stats.get("development_ticks", 0) + 1
                self._stats["proliferation_pressure"] = round(pressure, 4)
                self._auto_save()
            finally:
                self.dev_driver._yield_hook = None
                _GRAPH_LOCK.release()
            return {"ok": True, "pressure": round(pressure, 4), **result}
        except Exception as exc:
            logger.warning("development_tick_error: %s", exc)
            return {"ok": False, "error": str(exc)}

    def development_status(self) -> dict:
        """发育状态（/brain/dev/status）。"""
        return self.dev_driver.status()

    # ── 孤岛池：索引 / 征用 / 兜底（2026-12-30）─────────────────
    # 孤岛 = 与主分量不连通的小分量（≤64 节点）。池只读；只有 recruit 写图，
    # 且必须记台账（probation）——观察窗内链上不放电就还原释放。
    @_graph_serialized_sync
    def orphan_pool_status(self, limit: int = 200, free_only: bool = False) -> dict:
        """孤岛池索引状态（GET /snn/orphan_pool）：路径清单 + 空闲中继 + 征用台账。"""
        from services.brain import orphan_pool as _op
        pool = _op.get_pool(self.snn, force=True)
        data = pool.to_dict(limit=limit, free_only=free_only)
        data["free_relays"] = len(_op.free_relay_nodes(self.snn))
        data["ledger"] = (self._orphan_ledger.stats()
                          if self._orphan_ledger is not None else None)
        return {"ok": True, "data": data}

    @_graph_serialized_sync
    def orphan_recruit(self, need_delay: Optional[int] = None,
                       src: Optional[int] = None, dst: Optional[int] = None,
                       consumer: str = "api", dry_run: bool = False) -> dict:
        """征用孤岛池中一条路径接成 src→…→dst 定向链（POST /snn/orphan_pool/recruit）。"""
        from services.brain import orphan_pool as _op
        pool = _op.get_pool(self.snn, force=True)
        if self._orphan_ledger is not None:
            _op.apply_ledger(pool, self._orphan_ledger)
        return _op.recruit(
            self.snn, need_delay=need_delay, src=src, dst=dst, consumer=consumer,
            pool=pool, ledger=(None if dry_run else self._orphan_ledger),
            dry_run=dry_run)

    @_graph_serialized_sync
    def orphan_reclaim(self, max_paths: Optional[int] = None, dry_run: bool = False,
                       consumer: str = "api") -> dict:
        """存量孤岛回收（POST /snn/orphan_pool/reclaim）：把空闲小分量拆成孤立节点。

        只断边不删节点：节点（未登记的填充 EXC）回空闲中继池，供培育/征用。
        只处理从没放过电的空闲路径（有放电史的留给征用/培育）。
        """
        from services.brain import orphan_pool as _op
        pool = _op.get_pool(self.snn, force=True)
        if self._orphan_ledger is not None:
            _op.apply_ledger(pool, self._orphan_ledger)
        res = _op.reclaim(
            self.snn, pool=pool,
            ledger=(None if dry_run else self._orphan_ledger),
            max_paths=max_paths, dry_run=dry_run, consumer=consumer)
        if self._orphan_ledger is not None and not dry_run:
            try:
                self._orphan_ledger.save()
            except Exception:
                pass
        return res

    def _maybe_recruit_shortcut(self, active, outputs, early_info) -> None:
        """协调器兜底：SNN 没读出（槽无输出 / 预算提前读出）→ 征用一条定向链。

        触发（保守）：
          · 本次推理没有输出放电（outputs 空）或预算提前读出（time_budget/tick_budget）；
          · 距上次征用 ≥ BRAIN_SNN_RECRUIT_COOLDOWN（默认 120s）；
          · 有活跃隐藏神经元（16-27）作 src，池里有空闲路径。
        动作：recruit(src=活跃隐藏神经元, dst=一个当前从隐藏不可达的输出神经元,
                    need_delay=10)。
        安全：中继权重 1.2 / 阈值 0.6（链能传导）；末跳 tail→dst 权重 0.9 亚阈值
        —— 单发不触发决策，只提供「空间求和即可过阈」的新通路；观察窗内不放电
        由 development_tick 的 sweep 还原释放。BRAIN_SNN_RECRUIT_ON_STARVE=0 关闭。
        """
        if os.environ.get("BRAIN_SNN_RECRUIT_ON_STARVE", "1") == "0":
            return
        # 结构性上限：保留（used）的征用链总数有上限，防长期无限长链
        if self._orphan_ledger is not None:
            try:
                max_used = int(os.environ.get("BRAIN_SNN_RECRUIT_MAX_USED", "200") or 200)
            except Exception:
                max_used = 200
            if self._orphan_ledger.stats().get("used", 0) >= max_used:
                return
        now = time.time()
        try:
            cooldown = float(os.environ.get("BRAIN_SNN_RECRUIT_COOLDOWN", "120") or 120)
        except Exception:
            cooldown = 120.0
        if now - float(getattr(self, "_recruit_last_ts", 0.0)) < cooldown:
            return
        # src：活跃的隐藏神经元（16-27）
        src = None
        for nid in (active or ()):
            if 16 <= int(nid) <= 27:
                src = int(nid)
                break
        if src is None:
            return
        # dst：从隐藏不可达的输出神经元（可达集缓存 300s，BFS 一次 ~40ms）
        ts, reach = getattr(self, "_hidden_reach_cache", (0.0, None))
        if reach is None or (now - ts) > 300.0:
            from services.brain import orphan_pool as _op
            reach = _op.reachable_from(self.snn, range(16, 28))
            self._hidden_reach_cache = (now, reach)
        unreachable = [n.id for n in self.snn.neurons
                       if n.neuron_type == NeuronType.OUTPUT
                       and n.id not in reach]
        if not unreachable:
            return
        import random as _random
        dst = _random.choice(unreachable)
        from services.brain import orphan_pool as _op
        pool = _op.get_pool(self.snn)
        if self._orphan_ledger is not None:
            _op.apply_ledger(pool, self._orphan_ledger)
        res = _op.recruit(
            self.snn, need_delay=10, src=src, dst=dst,
            consumer="coordinator:no_output", pool=pool,
            ledger=self._orphan_ledger)
        self._recruit_last_ts = now
        if res.get("ok"):
            self._stats["orphan_recruits"] = int(
                self._stats.get("orphan_recruits", 0)) + 1
            self._stats["orphan_recruit_last"] = {
                "ts": round(now, 1), "src": src, "dst": dst,
                "early": (early_info or {}).get("reason"),
                "record": res.get("record")}
            logger.info("snn: orphan recruit on no-output (src=%s dst=%s)", src, dst)
        else:
            logger.debug("snn: orphan recruit skipped: %s", res.get("error"))

    # ── 工具层接入（2026-12-30）：不确定 → 查字典 → 问老师 → 蒸馏 ──
    def _ensure_tool_runtime(self):
        """懒建工具通道运行时（首次需要时组装；构建失败不影响推理）。"""
        if self._tool_runtime is not None:
            return self._tool_runtime
        try:
            from services.brain.tools.runtime import build_runtime, runtime_enabled
            if not runtime_enabled():
                return None
            self._tool_runtime = build_runtime(self)
        except Exception as e:
            logger.warning("snn: tool runtime init failed: %s", e)
            self._tool_runtime = None
        return self._tool_runtime

    def _tool_char_in_kb(self, ch: str) -> bool:
        """该字在语块库里有槽位吗？蒸馏只能落到已注册的语块槽（lexeme:<字>）上。"""
        lex = getattr(self, "lexeme", None)
        if lex is None:
            return False
        try:
            return bool(lex.text_of(f"lexeme:{ch}"))
        except Exception:
            return False

    def _tool_explore_candidate(self, text: str):
        """挑一个「值得查工具」的单字：输入本身是单字 → 它；否则本轮竞争头名是单字 → 它。

        只返回语块库里已有的单字——库里没有槽位的字，老师答了也蒸馏不进去
        （线上实测「江」：老师答了，distill 报 not_in_lexeme_kb），白花一次 LLM 调用。
        """
        t = str(text or "").strip()
        if len(t) == 1 and self._tool_char_in_kb(t):
            return t
        comp = getattr(self, "_last_lexeme_comp", None) or {}
        top = comp.get("top")
        if top and self.lexeme is not None:
            try:
                txt = self.lexeme.text_of(top)
            except Exception:
                txt = None
            if txt and len(txt) == 1 and self._tool_char_in_kb(txt):
                return txt
        return None

    def _maybe_tool_explore(self, signal) -> None:
        """热路径钩子：探针说「不确定」→ 把候选字放进后台探索队列（只入队，不重活）。

        任何异常都在这里吞掉——工具通道绝不能影响推理主流程。
        """
        try:
            self._tool_explore_impl(signal)
        except Exception as e:
            logger.debug("snn: tool explore hook failed: %s", e)

    def _tool_explore_impl(self, signal) -> None:
        try:
            payload = (signal.payload or {}) if signal is not None else {}
            text = str(payload.get("text") or "")
        except Exception:
            text = ""
        if not text.strip():
            return
        try:
            from services.brain import uncertainty as _U
            p = _U.probe(self)
        except Exception:
            return
        self._stats["tool_probe_calls"] = int(self._stats.get("tool_probe_calls", 0)) + 1
        if not p.get("need_tool"):
            return
        ch = self._tool_explore_candidate(text)
        if not ch:
            return
        rt = self._ensure_tool_runtime()
        if rt is None:
            return
        ok = rt.submit(ch, u=p.get("u"), reason=p.get("reason"))
        self._stats["tool_explore_last"] = {
            "ts": round(time.time(), 1), "char": ch, "u": p.get("u"),
            "probe_reason": p.get("reason"), "queued": bool(ok),
        }
        if ok:
            self._stats["tool_explore_submitted"] = int(
                self._stats.get("tool_explore_submitted", 0)) + 1
            logger.info("snn: tool explore queued char=%s u=%s reason=%s",
                        ch, p.get("u"), p.get("reason"))

    def submit_tool_explore(self, char: str) -> Dict[str, Any]:
        """手动把一个字放进探索队列（API/调试用；须在事件循环线程里调用才能起 worker）。"""
        ch = str(char or "").strip()
        rt = self._ensure_tool_runtime()
        if rt is None:
            return {"ok": False, "error": "tool runtime disabled or init failed"}
        if len(ch) != 1:
            return {"ok": False, "error": "char must be a single character"}
        queued = rt.submit(ch, u=None, reason="manual")
        return {"ok": True, "queued": bool(queued), "char": ch, "status": rt.status()}

    def tool_status(self) -> Dict[str, Any]:
        rt = self._ensure_tool_runtime()
        if rt is None:
            return {"enabled": False,
                    "reason": "BRAIN_TOOL_RUNTIME=0 or init failed"}
        out = rt.status()
        out["stats"] = {k: self._stats.get(k) for k in
                        ("tool_probe_calls", "tool_explore_submitted",
                         "tool_explore_last")}
        return out

    def _load_shadow_compare_stats(self) -> tuple:
        """读取 shadow region 的 agreement/disagreement 对比统计。

        主 region 不积累对比统计（那些在 ShadowSNNRegion.reason 里累加），
        导致主 readiness 的 teacher_aligned 结构性恒为 0.0。
        从 shadow 的统计文件回退读取，让教师自主接管评分反映真实学生分歧。

        返回 (agree, dis, null_shadow)。读取失败返回 (0, 0, 0)——保持原"无样本=未对齐"语义。
        null_shadow = shadow 无输出而 main 有决策的次数（2026-12-30 诊断用，
        用于区分「shadow 真的判错」和「shadow 根本没输出」）。
        """
        try:
            shadow_stats_path = os.path.join(
                _default_brain_config_dir(), "snn_shadow_network_stats.json")
            with open(shadow_stats_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            agree = float(data.get("agreement", 0))
            dis = float(data.get("disagreement", 0))
            null_shadow = float(data.get("null_shadow_calls", 0))
            return agree, dis, null_shadow
        except Exception:
            return 0.0, 0.0, 0.0

    def readiness_score(self) -> dict:
        """自主接管 readiness 评分(0~1)。

        把"主动吃数据的意识"操作化为 5 个可观测指标,加权合成:
          1. 探索收敛   — exploration_rate 已从广撒网降到稳定区(权重 0.15)
          2. 表征收敛   — 权重分布稳定:最近演化导致的权重平均漂移小(权重 0.20)
          3. 教师分歧率 — shadow 与主 SNN 的 disagreement 占比低(权重 0.25)
          4. 固化度     — EWC 重要性均值(已有知识被锁定的程度, 权重 0.25)
          5. 自我一致性 — 蒙特卡洛多次推理决策方差小(权重 0.15)

        阈值判据(0~1):
          <0.35 → 教师主导(学生 shadow 观察)
          0.35~0.65 → 联合决策(教师纠偏但学生占主导)
          0.65~0.85 → 学生自主(教师仅异常/低置信介入)
          >0.85 → 完全自主(教师只做定期抽查)

        注意:不改变行为,只是让"意识"变得可观测。
        真实流量下先观察指标怎么走,再决定退火参数。
        """
        snn = self.snn
        s = self._stats

        # ── 指标 1: 探索收敛 ──────────────────────────────
        # exploration_rate 高(0.3+) = 还在广泛探索,低(→0.05) = 竞争收敛
        # 用 1 减去归一化探索率。设 0.3 为"完全未收敛",0.0 为"完全收敛"。
        explore = float(s.get("exploration_rate", 0.1))
        explore_score = max(0.0, min(1.0, 1.0 - explore / 0.3))

        # ── 指标 2: 表征收敛(权重分布稳定) ────────────────
        # 权重均值漂移:最近演化导致权重变化总量 vs 边总数。
        # 稳定表征 = 漂移小(边权重不再大幅变动)。
        # 代理:active_edges/num_edges 高(多数边有稳定激活) + 权重方差小。
        # 【ZZCC7 重构】只统计可学习边(正权重)。
        # 负权重边是设计性固定权重:WTA 相互抑制(-1.8/概念区 220-271)、
        # 抑制亚型出边(-0.3 PV/-0.2 SST/-0.15 VIP)、概念区强抑制(-1.5/-2.0)——
        # 这些是架构特征不是「表征漂移」,纳入全网络 std 会把指标结构性压到 0。
        # 正权重边才是 STDP 实际更新的可学习突触(抑制源被 _hebbian_update 跳过,
        # 只处理兴奋源)。
        w = []
        # 【ZZCC8 修复】只评估成熟边(weight>=0.3)。生产实测权重分布 U 型:
        # <0.3 共 3740 条(mean=0.097,CV=1.098)是未成熟探索边(权重刚起步、
        # 天生高度分散),>=0.3 共 14954 条(mean=0.680)是承载表征的主干。
        # 探索边的权重本身未定型,把它混进表征判据会惩罚「还在发育」,
        # 且其 CV 高达 1.1 让指标无法反映主干的真实稳定性。
        # 表征稳定的语义是「承载表征的成熟突触是否稳定」,未成熟边不在其内。
        for src in snn.out_edges:
            for c in snn.out_edges[src].values():
                if c.weight >= _REPRESENTATION_MATURE_MIN_W:
                    w.append(c.weight)
        if w:
            mean_w = sum(w) / len(w)
            var_w = sum((x - mean_w) ** 2 for x in w) / len(w)
            # 可学习边权重标准差小 → 表征稳定。以 0.6 为"完全稳定"。
            # 0.6 而非 0.8:正边范围 [0, max_weight=3],功能边强弱差异真实存在,
            # 0.8 对功能分化正常的网络给分过低。生产实测正边 std=0.44 → 0.45。
            std_w = var_w ** 0.5
            weight_stability = max(0.0, min(1.0, 1.0 - std_w / 0.6))
        else:
            weight_stability = 0.0

        # ── 指标 3: 教师分歧率 ─────────────────────────────
        # P3 预测编码：优先用内生预测误差（概念层预测输出层）。
        # 预测误差低 = 网络自洽，无需外部 shadow 对比。
        # 内存无样本时回退读磁盘 stats（服务重启后仍能恢复），
        # 最后回退 shadow 事后对比（保留旧机制）。
        pred_err = float(s.get("prediction_error", -1.0))
        # 2026-12-30：不再回退读磁盘 —— _stats 启动时已从磁盘加载（_load_stats），
        # 内存没有就是真的没有新样本。旧实现回退磁盘会把「上次运行的
        # prediction_error」当当前值（实测重启后旧值 0.0 → teacher_aligned 1.0
        # 假满分，和 A 之前 0.9974 的假信号同源）。_load_stats 里已清掉该键。
        if pred_err >= 0:
            # 预测误差 0~1，低=自洽。teacher_align = 1 - 预测误差。
            # 加平滑：预测误差 0.5 时 teacher_align=0.5（中性）。
            teacher_align = max(0.0, min(1.0, 1.0 - pred_err))
            teacher_align_raw = teacher_align   # 预测误差路径无小样本问题，不平滑
            agree = 0
            dis = 0  # 内生预测误差路径无外部对比统计
            null_shadow = 0
        else:
            agree = float(s.get("agreement", 0))
            dis = float(s.get("disagreement", 0))
            null_shadow = float(s.get("null_shadow_calls", 0))
            # agreement/disagreement 只在 shadow region 的 _stats 里累加
            # (ShadowSNNRegion.reason 写 self._stats)。主 region 自身不积累
            # 对比统计 → 主 readiness 的 teacher_aligned 结构性恒为 0.0
            # (权重 0.25 的最大单项永久归零)。回退读 shadow 对比统计，
            # 让教师自主接管评分反映真实学生分歧。
            # shadow 自身调用时已有值，不会触发回退。
            if not (agree or dis):
                agree, dis, null_shadow = self._load_shadow_compare_stats()
            total_comp = agree + dis
            if total_comp > 0:
                # 2026-12-30 Laplace 平滑（去小样本「假满分」）：见 _ALIGN_PRIOR 注释。
                # 原始值保留在 raw.teacher_align_raw 供对照/诊断。
                teacher_align_raw = 1.0 - (dis / total_comp)
                teacher_align = (agree + _ALIGN_PRIOR) / (total_comp + 2.0 * _ALIGN_PRIOR)
            else:
                teacher_align_raw = 0.0
                teacher_align = 0.0  # 无对比样本,视为未对齐

        # ── 指标 4: 固化度 ──────────────────────────────────
        # 【ZZCC7 重构】固化度 = 已被 EWC 锁定的边占网络的比例(巩固广度)。
        # 旧公式 ewc_mean/2.0 是早期 520 神经元小网络时代定的阈值,对当前
        # 9212 神经元/16953 边网络无意义(大量新边刚创建,ewc 还在积累初期,
        # ewc_mean 天然低 → 指标恒被压到 ~0.10)。
        # 覆盖率随网络规模自适应(分母=当前边数),语义清晰:
        # 「多大比例的知识已被锁定」,不依赖绝对重要性阈值。
        ewc_mean = float(snn.stats().get("ewc_mean", 0.0))
        ewc_count = int(snn.stats().get("ewc_count", 0))
        total_edges = sum(len(c) for c in snn.out_edges.values())
        if total_edges > 0:
            # 覆盖率为主,乘以 (0.5 + ewc_mean 归一) 作强度修正:
            # 纯覆盖不够(边被锁定但重要性低时仍要打折),
            # 但以 ewc_importance_decay 稳态值~1 为饱和点而非过时的 2.0。
            strength = min(1.0, ewc_mean / 1.0)
            # 【ZZCC8 修复】EWC 覆盖率分母改活跃边(而非全部边)。
            # 全网 25823 边中大量从未放电的死边(从未被 EWC 触碰、fire_rate_ema=0
            # 且 theta_ref=0)把覆盖率稀释:核心区活跃边 123 条已锁 78 条(63.4%),
            # 但除以全部边(含 305 条死边)后仅 25.8% → 固化度恒低。
            # 活跃边 = 有过放电史(fire_rate_ema>0)或已固化(theta_ref>0)的边,
            # 它们才是「可能承载知识」的边;死边不是知识,不该算进分母。
            # 语义修正后:核心区 63.4%、全网 37.8%(真实固化度)。
            active_edges = 0
            for _src, _tgts in snn.out_edges.items():
                for _c in _tgts.values():
                    if (getattr(_c, "fire_rate_ema", 0.0) > 0
                            or getattr(_c, "theta_ref", 0.0) > 0):
                        active_edges += 1
            denom = active_edges if active_edges > 0 else total_edges
            coverage = min(1.0, ewc_count / denom)
            ewc_score = min(1.0, coverage * (0.5 + strength * 0.5))
        else:
            ewc_score = 0.0

        # ── 指标 5: 自我一致性(表征可复现) ────────────────
        # 【ZZCC7 重构】不再读业务决策日志熵(用 SNN 不拥有的业务概念评估它)。
        # 改为:同类型信号多次推理的输出层放电模式一致性。
        #   同输入相似度高(归纳可复现) + 异输入相似度低(有判别) = 自洽。
        #   同输入相似度低 = 饱和/全响应(真正缺陷)拉低一致性。
        consistency_score = 0.0
        same = float(self._sig_rep_consistent_ema)
        diff = float(self._sig_rep_inconsistent_ema)
        _cn = int(self._sig_rep_consistent_n)
        _dn = int(self._sig_rep_inconsistent_n)
        if _cn > 0 and _dn > 0:
            # 同输入一致 0.5~1.0,异输入判别 0~0.5。相减:同输入高 + 异输入低
            # → 高分;同输入低(全响应)或异输入高(不判别) → 低分。
            consistency_score = max(0.0, min(1.0, same - diff))
        elif _dn > 0:
            # 2026-12-30 口径修正：只观测到「异输入」样本（还没出现过重复
            # 输入）时，same 还是初始先验 0.5 而不是测量值——旧实现直接
            # 0.5 - diff，导致全不同输入时分数恒 ≤0.5、diff 高就掉到 0
            # （误判为不自洽）。此时只能用判别力：异输入相似度越低 →
            # 表征越有区分 → 越自洽。
            consistency_score = max(0.0, min(1.0, 1.0 - diff))
        elif _cn > 0:
            # 只有同输入样本（还没出现过异输入）：直接用可复现性
            consistency_score = max(0.0, min(1.0, same))
        else:
            # 尚无同类型重复信号样本(生产早期),回退读旧决策日志熵保持有值
            try:
                if os.path.exists(self._decision_log_path):
                    from collections import Counter
                    recent_entries = []
                    with open(self._decision_log_path, "r", encoding="utf-8") as f:
                        for line in f:
                            try:
                                recent_entries.append(json.loads(line))
                            except json.JSONDecodeError:
                                continue
                    recent_entries = recent_entries[-50:]
                    if recent_entries:
                        dec_counts = Counter(e.get("decision") for e in recent_entries if e.get("decision"))
                        total_dec = sum(dec_counts.values())
                        if total_dec > 0:
                            import math
                            entropy = 0.0
                            for c in dec_counts.values():
                                p = c / total_dec
                                entropy -= p * math.log2(p) if p > 0 else 0
                            max_entropy = math.log2(max(2, len(dec_counts)))
                            if max_entropy > 0:
                                norm_entropy = entropy / max_entropy
                                consistency_score = max(0.0, min(1.0, 1.0 - norm_entropy))
            except Exception:
                consistency_score = 0.0

        # ── 加权合成 ──────────────────────────────────────
        components = {
            "explore_converged": round(explore_score, 4),
            "representation_stable": round(weight_stability, 4),
            "teacher_aligned": round(teacher_align, 4),
            "ewc_consolidated": round(ewc_score, 4),
            "self_consistent": round(consistency_score, 4),
        }
        weights = {
            "explore_converged": 0.15,
            "representation_stable": 0.20,
            "teacher_aligned": 0.25,
            "ewc_consolidated": 0.25,
            "self_consistent": 0.15,
        }
        score = sum(components[k] * weights[k] for k in components)

        # 档位
        if score < 0.35:
            stage = "teacher_led"      # 教师主导
        elif score < 0.65:
            stage = "joint"            # 联合决策
        elif score < 0.85:
            stage = "student_led"      # 学生自主(教师仅介入)
        else:
            stage = "autonomous"       # 完全自主

        return {
            "score": round(score, 4),
            "stage": stage,
            "components": components,
            "weights": weights,
            "raw": {
                "exploration_rate": explore,
                "agreement": agree,
                "disagreement": dis,
                # 2026-12-30：teacher_aligned 平滑前原值（诊断用）
                "teacher_align_raw": round(float(teacher_align_raw), 4),
                # 2026-12-30：shadow 无输出而 main 有决策的次数（disagreement 里
                # 有多少是「shadow 根本没输出」而不是「判得不一样」）。
                # 该值占比高 = shadow 拓扑漂移，用 POST /brain/shadow/rederive 重建。
                "shadow_null_calls": int(null_shadow),
                "ewc_mean": ewc_mean,
                # 2026-12-30：self_consistent 口径诊断（same/diff 的样本数）
                "rep_consistent_n": _cn,
                "rep_inconsistent_n": _dn,
                "rep_same_ema": round(same, 4),
                "rep_diff_ema": round(diff, 4),
                # 2026-12-30：预测误差 F1 口径诊断（precision=覆盖度 / recall=命中率）
                "prediction_error": round(pred_err, 4) if pred_err >= 0 else None,
                "prediction_precision": s.get("prediction_precision"),
                "prediction_recall": s.get("prediction_recall"),
            },
        }

    # ── 对外分享机制（双向非强制）──
    # 一来一回可解释性闭环：移植（进）的对偶。
    # SNN 自决标记值得分享的神经元；外部标签只作证据，采信度由 readiness 决定。
    def disclose(self, readiness_score: Optional[float] = None) -> dict:
        """触发 SNN 自决标记，返回分享清单。"""
        score = readiness_score
        if score is None:
            score = self.readiness_score().get("score", 0.0)
        bridge = self._compute_bridge_nodes()
        self.snn._mark_disclosure(readiness_score=score, bridge_nodes=bridge)
        return {"ok": True, "readiness": round(score, 4), "items": self.snn.get_disclosure()}

    def _compute_bridge_nodes(self, max_nodes: int = 20) -> set:
        """桥接角色：跨多个脑区出边的节点（中介中心性近似）。

        用图论近似：节点出边指向的脑区数≥2 即视为桥（跨区整合枢纽）。
        按连通量排序取前 max_nodes，避免全量中介中心性的 O(n²) 开销。
        """
        snn = self.snn
        if not hasattr(snn, "out_edges"):
            return set()
        # 节点→出边目标脑区集合
        node_regions = {}
        for src in snn.out_edges:
            regions = set()
            for tgt in snn.out_edges[src]:
                regions.add(self._region_of(tgt))
            node_regions[src] = regions
        # 出边指向≥2个不同脑区的节点=桥
        bridges = [nid for nid, regs in node_regions.items() if len(regs) >= 2]
        # 按出边量排序，取前 max_nodes
        bridges.sort(key=lambda nid: len(snn.out_edges.get(nid, {})), reverse=True)
        return set(bridges[:max_nodes])

    def _region_of(self, nid: int) -> int:
        """按 ID 区段划分脑区（与 ID 区规划一致）。"""
        if nid < 40:
            return 0  # 核心区
        if nid < 200:
            return 1  # 动态探索区
        if nid < 220:
            return 2  # 连续调制区
        return 3  # 概念区

    def disclosure_status(self) -> dict:
        """只读分享状态（不重新标记）。"""
        return {"ok": True, "items": self.snn.get_disclosure()}

    def apply_label(self, neuron_id: int, label: str, confidence: float = 0.5) -> dict:
        """外部指认/修正（非强制）：标签作证据，SNN 按 readiness 决定采信。"""
        score = self.readiness_score().get("score", 0.0)
        res = self.snn.apply_external_label(neuron_id, label,
                                            readiness_score=score, confidence=confidence)
        if res.get("ok"):
            self.save()
        return res

    def _record_rest_stats(self, info: Optional[dict] = None) -> None:
        """把最近一次开窗前的静息信息累计进 _stats（2026-12-31）。

        只做加法：纯观测计数，不改推理行为；任何异常都吞掉，绝不影响推理。
        调用点：reason() / snn_iterate() 里 step_with_learning() 返回之后
        （此时 SNN._prepare_rest() 已写好 _last_rest_info）。
        写入发生在 _GRAPH_LOCK 串行化的路径上；status() 侧只读。
        """
        try:
            if info is None:
                info = getattr(self.snn, "_last_rest_info", None)
            if not isinstance(info, dict) or not info:
                return
            st = self._stats
            st["rest_windows"] = int(st.get("rest_windows", 0) or 0) + 1
            try:
                ticks = int(info.get("settle_ticks", 0) or 0)
            except (TypeError, ValueError):
                ticks = 0
            st["rest_settle_ticks_sum"] = int(
                st.get("rest_settle_ticks_sum", 0) or 0) + ticks
            st["rest_settle_ticks_max"] = max(
                int(st.get("rest_settle_ticks_max", 0) or 0), ticks)
            st["rest_settle_ticks_last"] = ticks
            fb = bool(info.get("fallback_reset", False))
            st["rest_fallback_last"] = fb
            if fb:
                st["rest_fallback_count"] = int(
                    st.get("rest_fallback_count", 0) or 0) + 1
            try:
                ma = float(info.get("max_adapt", 0.0) or 0.0)
            except (TypeError, ValueError):
                ma = 0.0
            st["rest_max_adapt_last"] = round(ma, 4)
            st["rest_max_adapt_peak"] = round(max(
                float(st.get("rest_max_adapt_peak", 0.0) or 0.0), ma), 4)
            st["rest_mode_last"] = str(info.get("mode", "") or "")
            # 子网影子观测（2026-12-31）：影子开时额外累计 shadow_*（只做加法）
            self._record_shadow_stats(bool(fb))
        except Exception:
            pass

    def _record_clock_readout(self, active, window_fires=None) -> dict:
        """时钟读出消费者（记账型，2026-12-31）：把 208 的读出脉冲抄进账本。

        只记账、不改决策：写 `_stats["clock_readout_*"]`，返回值随
        `memory_updates["clock_readout"]` 交给上层（供调试 / 后续调制型消费者）。
          - 每次 `_decode_output` 记 1 个观测窗（windows）；
          - 208 落在 `active`（最近 10 tick 放电）→ fired_windows +1；
          - 逐拍（2026-12-31 修）：从 SNN._fire_history[208] 取「上次记账 tick 之后」
            的**全部**放电 tick，逐条记账 —— 每个 tick fires +1，相邻 tick 间隔入
            gap_hist，众数写 `clock_readout_gap_mode`。
            为什么不能只看 last_fire_time：观测窗是「沉降+窗口」一个周期（≥21 tick），
            而环周期 11 tick → 一窗内 208 可能放 2 次，只看 last_fire_time 会把间隔
            记成 22（窗口采样假象），把 33/44 误当「周期变长」。
          - 环周期（`clock_readout_ring_*`）：取 persist 子网里非读出的首个神经元
            （22234）的逐拍放电间隔众数 —— 这是时钟健康度的独立读数（与 208 的
            读出节奏解耦：沉降期 208 被静音时，环本身仍是 11 tick）。
          - `ticks_since_last` = 当前 tick - 上次读出 tick（相位年龄）。
        影子模式下 208 不放电 → fired 恒 False，只证明链路通；切 live 后才有读数。
        任何异常都吞掉（返回 {}），绝不影响解码。
        """
        try:
            st = self._stats
            for _k, _d in (("clock_readout_windows", 0),
                           ("clock_readout_fired_windows", 0),
                           ("clock_readout_fires", 0),
                           ("clock_readout_last_tick", -1),
                           ("clock_readout_gap_mode", 0),
                           ("clock_readout_ring_last_tick", -1),
                           ("clock_readout_ring_gap_mode", 0),
                           ("clock_readout_last", None)):
                st.setdefault(_k, _d)
            snn = self.snn
            nid = _CLOCK_READOUT_NID
            neurons = getattr(snn, "neurons", None) or []
            now = int(getattr(snn, "time", 0) or 0)

            def _ticks_since(target: int, since: int) -> list:
                """target 在 since（不含）之后的放电 tick（升序去重）。

                优先读 SNN._fire_history（persist 子网跨 reset 保留）；拿不到
                （老存档 / 轻量构造）退回 last_fire_time 单点。
                """
                out = []
                try:
                    hist = getattr(snn, "_fire_history", None)
                    if hist is not None:
                        out = [int(t) for t in (hist.get(target) or [])
                               if int(t) > since]
                except Exception:
                    out = []
                if not out and 0 <= target < len(neurons):
                    try:
                        lt = int(neurons[target].last_fire_time)
                    except Exception:
                        lt = -1
                    if lt > since:
                        out = [lt]
                return sorted(set(out))

            st["clock_readout_windows"] = int(st.get("clock_readout_windows", 0) or 0) + 1
            try:
                fired = nid in active
            except Exception:
                fired = False
            wf = 0
            if window_fires:
                try:
                    wf = int(window_fires.get(nid, 0) or 0)
                except Exception:
                    wf = 0
            stt = getattr(self, "_clock_readout_state", None)
            if not isinstance(stt, dict):
                stt = {"last_tick": -1, "gaps": [], "gap_hist": {}}
                self._clock_readout_state = stt
            # 208 逐拍记账
            _prev = int(stt.get("last_tick", -1))
            gap = None
            for _t in _ticks_since(nid, _prev):
                if _prev >= 0:
                    gap = int(_t) - _prev
                    if gap > 0:
                        gaps = stt.setdefault("gaps", [])
                        gaps.append(gap)
                        if len(gaps) > 64:
                            stt["gaps"] = gaps[-64:]
                        hist = stt.setdefault("gap_hist", {})
                        hist[str(gap)] = int(hist.get(str(gap), 0)) + 1
                        st["clock_readout_gap_mode"] = int(
                            max(hist.items(), key=lambda kv: kv[1])[0])
                _prev = int(_t)
                st["clock_readout_fires"] = int(
                    st.get("clock_readout_fires", 0) or 0) + 1
                st["clock_readout_last_tick"] = int(_t)
            stt["last_tick"] = _prev
            last = _prev
            if fired:
                st["clock_readout_fired_windows"] = int(
                    st.get("clock_readout_fired_windows", 0) or 0) + 1
            # 环周期（时钟健康度）：persist 子网里非读出神经元的逐拍间隔
            ring_last = -1
            ring_gap = None
            try:
                _P = snn._persist_ids() if hasattr(snn, "_persist_ids") else ()
                _ring_ids = sorted(int(x) for x in (_P or ()) if int(x) != nid)
            except Exception:
                _ring_ids = []
            if _ring_ids:
                _rid = _ring_ids[0]
                _rp = int(stt.get("ring_last_tick", -1))
                for _t in _ticks_since(_rid, _rp):
                    if _rp >= 0:
                        ring_gap = int(_t) - _rp
                        if ring_gap > 0:
                            rhist = stt.setdefault("ring_gap_hist", {})
                            rhist[str(ring_gap)] = int(
                                rhist.get(str(ring_gap), 0)) + 1
                            st["clock_readout_ring_gap_mode"] = int(
                                max(rhist.items(), key=lambda kv: kv[1])[0])
                    _rp = int(_t)
                    st["clock_readout_ring_last_tick"] = int(_t)
                stt["ring_last_tick"] = _rp
                ring_last = _rp
            info = {
                "nid": nid,
                "window": int(st["clock_readout_windows"]),
                "fired": bool(fired),
                "fires_in_window": wf,
                "last_fire_tick": int(last) if last >= 0 else None,
                "ticks_since_last": (now - int(last)) if last >= 0 else None,
                "gap": gap,
                "ring_gap": ring_gap,
                "ring_last_tick": int(ring_last) if ring_last >= 0 else None,
                "ring_gap_mode": int(st.get("clock_readout_ring_gap_mode", 0) or 0),
            }
            st["clock_readout_last"] = info
            self._last_clock_readout = info
            return info
        except Exception:
            return {}

    def _record_logic_bit_readout(self, active, window_fires=None) -> dict:
        """逻辑位读出账本（记账型，2027-01-01）：每个 O_i 本窗放电 → 第 i 位=1。

        与 clock_readout 同模式：**只记账、不改 decision / confidence**，
        返回值随 `memory_updates["logic_bit_readout"]` 交给上层。

        为什么按窗口记而不是看 last_fire_time：`last_fire_time` 是历史累积
        （推理前不 reset），O 放过一次后永远 >= 0；用它判位值会把「这一窗
        读出的位」和「曾经放过电」混为一谈（同 §8.4 坑 24 的对象值滞后）。
        窗口口径：`window_fires[O] >= 1` 或 O 落在 `active`（最近 10 tick 放电集）。

        每 bit 一条读出（2027-01-01 第七步）：按 `_BIT_READOUTS` 逐位记，
        `bits[str(i)]` 给该位的 nid/fired/bit/fires_in_window/slot_nid/slot_fired；
        顶层键保留 bit3（`_LOGIC_BIT_OUT_NID`）的旧字段不变，`value` 是把读到的
        各位拼回整数（bit3 记 8、bit2 记 4）。

        写 `_stats["logic_bit_readout_windows|fired_windows|last|bits|values"]`
        （`fired_windows` 仍是 bit3 口径，`bits[i]["fired_windows"]` 各记各的）。
        异常吞掉，返回 {}。
        """
        try:
            st = self._stats
            for _k, _d in (("logic_bit_readout_windows", 0),
                           ("logic_bit_readout_fired_windows", 0),
                           ("logic_bit_readout_last", None),
                           ("logic_bit_readout_bits", {}),
                           ("logic_bit_readout_values", {})):
                st.setdefault(_k, _d)

            def _win_fired(_nid):
                _wf = 0
                if window_fires:
                    try:
                        _wf = int(window_fires.get(_nid, 0) or 0)
                    except Exception:
                        _wf = 0
                try:
                    _in = _nid in active
                except Exception:
                    _in = False
                return _wf, bool(_wf >= 1 or _in)

            bits: Dict[str, dict] = {}
            value = 0
            for _idx in sorted(_BIT_READOUTS, reverse=True):
                _c = _BIT_READOUTS[_idx]
                _nid = int(_c["out_nid"])
                _slot = int(_c["slot_out_nid"])
                wf, fired = _win_fired(_nid)
                # 专属读出槽本窗是否放电：槽的竞争分 slot_score 是 legacy 口径
                # （曾放过电的源驱动，常驻 2.5），**不能**用来判位值；判位值看
                # bit（O 本窗放电），看槽看 slot_fired（本窗放电）。
                _swf, _sfired = _win_fired(_slot)
                if fired:
                    value |= (1 << int(_idx))
                bits[str(_idx)] = {
                    "nid": _nid,
                    "fired": fired,
                    "bit": 1 if fired else 0,
                    "fires_in_window": wf,
                    "slot_nid": _slot,
                    "slot_fired": _sfired,
                    "slot_fires_in_window": _swf,
                }
                _bstat = st["logic_bit_readout_bits"]
                if not isinstance(_bstat, dict):
                    _bstat = st["logic_bit_readout_bits"] = {}
                _bk = str(_idx)
                _cur = _bstat.get(_bk) or {}
                if not isinstance(_cur, dict):
                    _cur = {}
                _cur["fired_windows"] = int(_cur.get("fired_windows", 0) or 0) + (
                    1 if fired else 0)
                _bstat[_bk] = _cur

            st["logic_bit_readout_windows"] = int(
                st.get("logic_bit_readout_windows", 0) or 0) + 1
            _b3 = bits.get("3", {})
            if _b3.get("fired"):
                st["logic_bit_readout_fired_windows"] = int(
                    st.get("logic_bit_readout_fired_windows", 0) or 0) + 1
            _vals = st["logic_bit_readout_values"]
            if not isinstance(_vals, dict):
                _vals = st["logic_bit_readout_values"] = {}
            _vals[str(value)] = int(_vals.get(str(value), 0) or 0) + 1
            info = {
                "nid": int(_LOGIC_BIT_OUT_NID),
                "window": int(st["logic_bit_readout_windows"]),
                "fired": bool(_b3.get("fired")),
                "bit": 1 if _b3.get("fired") else 0,
                "fires_in_window": int(_b3.get("fires_in_window", 0) or 0),
                "slot_nid": int(_LOGIC_BIT_SLOT_OUT_NID),
                "slot_fired": bool(_b3.get("slot_fired")),
                "bits": bits,
                "value": int(value),
            }
            st["logic_bit_readout_last"] = info
            self._last_logic_bit_readout = info
            # 最近一次**读到非零位**的窗口（2027-01-01）：一次 /ask 会开两窗
            # （使能窗 + 收尾窗），收尾窗读到的是 0 → `last` 恒为 0；要问
            # 「这次问到的那几个位」看 last_nonzero（带 window 号，便于判新旧）。
            if value:
                st["logic_bit_readout_last_nonzero"] = info
                self._last_logic_bit_readout_nonzero = info
            return info
        except Exception:
            return {}

    def _record_bind_readout(self, active, window_fires=None) -> dict:
        """整合结构账本（2027-01-01 Phase 1+2；2027-01-02 模板泛化 + 10-15）：
        哪些模板的 G 放电 ∧ 哪个数字字槽放电。

        与 logic_bit_readout 同模式：**只记账**（窗口口径，不读历史
        last_fire_time）；返回值随 ``memory_updates["bind_readout"]`` 交上层。
        decision 的改写（bind:<X>）与整句产出只在 ``BRAIN_BIND_RESULT``
        开启（默认 on）时生效（见 ``_bind_result_enabled``）。

        字段：
          - templates: 每个模板一份 {decision, gate_nid, gate_fired,
            gate_fires_in_window, r_nid, r_fired, l_nid, l_fired, prefix, text}
          - template: 本窗选中的模板名（按 ``_BIND_TEMPLATES`` 表序，第一个
            「G 亮 ∧ R 亮 ∧ 有数字槽」的）；没有 → None。
            **R 必须亮**（2027-01-02 线上实测）：G 的 L 路有残膜（L 本窗会二次
            放电：slot_out + 数字字 各 0.5 → 1.0），纯算术题（无题词）时
            G_sum 会在 R_sum 没亮的情况下误放（线上 decay 实测 0.85 仍放；
            离线探针不放 → 运行时差异）。模板身份以 R（语言线索槽
            lexeme:结果是 / lexeme:一共）为准：R 亮才说明「要说这句引导语」。
          - decision: 选中模板的决策名（bind:result / bind:sum）；没有 → None
          - gate_fired: 任一模板 G 亮过；gate_nid / gate_fires_in_window /
            l_nid / l_fired / r_nid / r_fired = 选中模板的（未选中时取
            bind:result 的）
          - valid_fired: bit_valid 观测
          - digit / digit_nid / digit_value: 本窗放电的数字字槽（0-15，
            两位数字字如「十二」=12）；digits_fired 为全部放电的字
            （正常应恰一个；多个取 popcount 最大者）
          - text: 选中模板「前缀 + 空格 + 数字字」，如「结果是 十二」「一共 八」
        写 ``_stats["bind_readout_windows|gate_windows|digit_windows|digits|
        values|templates|last"]``；异常吞掉，返回 {}。
        """
        try:
            st = self._stats
            for _k, _d in (("bind_readout_windows", 0),
                           ("bind_readout_gate_windows", 0),
                           ("bind_readout_digit_windows", 0),
                           ("bind_readout_last", None),
                           ("bind_readout_digits", {}),
                           ("bind_readout_values", {}),
                           ("bind_readout_templates", {})):
                st.setdefault(_k, _d)

            def _win_fired(_nid):
                _wf = 0
                if window_fires:
                    try:
                        _wf = int(window_fires.get(_nid, 0) or 0)
                    except Exception:
                        _wf = 0
                try:
                    _in = _nid in active
                except Exception:
                    _in = False
                return _wf, bool(_wf >= 1 or _in)

            _, _vfired = _win_fired(_BIND_VALID_NID)
            # 数字 / 两位数字字槽：窗口内放电的全部字（正常应恰一个）
            digits: List[str] = []
            digit = None
            digit_nid = None
            _digit_best = -1
            for _nid, (_txt, _val) in _BIND_WORD_SLOTS.items():
                _, _df = _win_fired(_nid)
                if _df:
                    digits.append(_txt)
                    # 正常应恰一个数字字槽放电（每位匹配：1→hold 兴奋、0→inh 抑制，
                    # 且数字槽 decay=0.01 不靠残留膜补放）。若仍多个（如退化网），取
                    # popcount 最大者（位最全的那个字），避免恒取「零」。
                    _pc = bin(int(_val)).count("1")
                    if _pc > _digit_best:
                        _digit_best = _pc
                        digit, digit_nid = _txt, _nid
            digit_value = (_BIND_WORD_SLOTS[digit_nid][1]
                           if digit_nid is not None else None)
            # 逐模板：G 亮否 / R 亮否 / L 亮否 / 前缀文本
            templates: Dict[str, Dict[str, Any]] = {}
            _sel_name = None
            _sel: Optional[Dict[str, Any]] = None
            for _name, _tpl in _BIND_TEMPLATES.items():
                _gwf, _gfired = _win_fired(int(_tpl["out_nid"]))
                _, _rfired = _win_fired(int(_tpl["r_nid"]))
                _, _lfired = _win_fired(int(_tpl["l_nid"]))
                _prefix = str(_tpl["prefix"])
                try:
                    _lx = getattr(self, "lexeme", None)
                    if _lx is not None:
                        _t = _lx.text_of(str(_tpl["r_lexeme"]))
                        if _t:
                            _prefix = _t
                except Exception:
                    pass
                _tinfo = {
                    "decision": str(_tpl["decision"]),
                    "gate_nid": int(_tpl["out_nid"]),
                    "gate_fired": bool(_gfired),
                    "gate_fires_in_window": _gwf,
                    "r_nid": int(_tpl["r_nid"]),
                    "r_fired": bool(_rfired),
                    "l_nid": int(_tpl["l_nid"]),
                    "l_fired": bool(_lfired),
                    "prefix": _prefix,
                    "text": (f"{_prefix} {digit}"
                             if (_gfired and _rfired and digit) else None),
                }
                templates[_name] = _tinfo
                # 选中条件：G 亮 ∧ R 亮 ∧ 有数字槽（R 必亮——G 的 L 路残膜会让
                # 纯算术题的 G_sum 误放，见 docstring；模板身份以 R 为准）。
                if _sel_name is None and _gfired and _rfired and digit:
                    _sel_name, _sel = _name, _tinfo
            _base = templates.get("result") or next(iter(templates.values()))
            _ref = _sel or _base
            _any_gate = any(bool(_t["gate_fired"]) for _t in templates.values())
            st["bind_readout_windows"] = int(
                st.get("bind_readout_windows", 0) or 0) + 1
            if _any_gate:
                st["bind_readout_gate_windows"] = int(
                    st.get("bind_readout_gate_windows", 0) or 0) + 1
            if digit:
                st["bind_readout_digit_windows"] = int(
                    st.get("bind_readout_digit_windows", 0) or 0) + 1
                _dc = st["bind_readout_digits"]
                if not isinstance(_dc, dict):
                    _dc = st["bind_readout_digits"] = {}
                for _txt in digits:
                    _dc[_txt] = int(_dc.get(_txt, 0) or 0) + 1
                _vc = st["bind_readout_values"]
                if not isinstance(_vc, dict):
                    _vc = st["bind_readout_values"] = {}
                _vk = str(digit_value)
                _vc[_vk] = int(_vc.get(_vk, 0) or 0) + 1
            if _sel_name:
                _tc = st["bind_readout_templates"]
                if not isinstance(_tc, dict):
                    _tc = st["bind_readout_templates"] = {}
                _tc[_sel_name] = int(_tc.get(_sel_name, 0) or 0) + 1
            info = {
                "window": int(st["bind_readout_windows"]),
                "enabled": bool(_bind_result_enabled()),
                "template": _sel_name,
                "decision": (_sel["decision"] if _sel else None),
                "gate_nid": _ref["gate_nid"],
                "gate_fired": bool(_any_gate),
                "gate_fires_in_window": _ref["gate_fires_in_window"],
                "l_nid": _ref["l_nid"],
                "l_fired": _ref["l_fired"],
                "r_nid": _ref["r_nid"],
                "r_fired": _ref["r_fired"],
                "valid_nid": _BIND_VALID_NID,
                "valid_fired": bool(_vfired),
                "digit": digit,
                "digit_nid": digit_nid,
                "digit_value": digit_value,
                "digits_fired": digits,
                "text": (_sel["text"] if _sel else None),
                "templates": templates,
            }
            st["bind_readout_last"] = info
            self._last_bind_readout = info
            return info
        except Exception:
            return {}

    def _record_shadow_stats(self, fallback: bool = False) -> None:
        """把 SNN 的影子观测读数增量并入 _stats（2026-12-31）。

        影子关 → 直接返回（零开销、零变化）。影子开 → 每个观测窗（本方法被
        reason()/snn_iterate() 各调一次）累计：
          shadow_windows / shadow_fallback_windows   每调用 +1（按窗计）
          shadow_events_dropped 等  与 SNN.shadow_stats() 的累计值做差后并入
        （SNN 侧统计被 reset_shadow_stats()/进程重启清零时，差值取当前值，
        已累计到 _stats 的历史不抹掉）。任何异常都吞掉，绝不影响推理。
        """
        try:
            snn = self.snn
            if not bool(getattr(snn, "shadow_mode", False)):
                return
            st = self._stats
            # 旧存档 / 轻量构造的 _stats 可能缺 shadow_* 键 → 先补齐默认值
            for _k in ("shadow_enabled", "shadow_events_dropped",
                       "shadow_readout_events", "shadow_readout_fires",
                       "shadow_windows", "shadow_fallback_windows",
                       "shadow_clock_period_ok_windows"):
                st.setdefault(_k, False if _k == "shadow_enabled" else 0)
            st["shadow_enabled"] = True
            st["shadow_windows"] = int(st.get("shadow_windows", 0) or 0) + 1
            if fallback:
                st["shadow_fallback_windows"] = int(
                    st.get("shadow_fallback_windows", 0) or 0) + 1
            ss = snn.shadow_stats() or {}
            subnets = ss.get("subnets") or {}
            cur = {
                "dropped": sum(int(v.get("events_dropped", 0) or 0)
                               for v in subnets.values()),
                "readout": sum(int(v.get("readout_events_total", 0) or 0)
                               for v in subnets.values()),
                "fires": sum(int(v.get("readout_fires", 0) or 0)
                             for v in subnets.values()),
                "period_ok": sum(int(v.get("period_ok_windows", 0) or 0)
                                 for v in subnets.values()),
            }
            seen = getattr(self, "_shadow_seen", None)
            if not isinstance(seen, dict):
                seen = {}
            key_of = {"dropped": "shadow_events_dropped",
                      "readout": "shadow_readout_events",
                      "fires": "shadow_readout_fires",
                      "period_ok": "shadow_clock_period_ok_windows"}
            for k, sk in key_of.items():
                delta = int(cur[k]) - int(seen.get(k, 0) or 0)
                if delta < 0:          # SNN 侧被清零（reset / 重启）→ 以当前值为准
                    delta = int(cur[k])
                if delta:
                    st[sk] = int(st.get(sk, 0) or 0) + delta
            self._shadow_seen = cur
        except Exception:
            pass

    def set_subnet_shadow(self, on: bool) -> dict:
        """运行期开/关子网影子观测（SNN.set_shadow_mode）。

        没有 HTTP 路由：供运维脚本 / 线上冒烟直接调用
        （`docker exec nebula-interface python -c "...region.set_subnet_shadow(True)"`）。
        环境变量 BRAIN_SNN_SUBNET_SHADOW=1 则在进程启动时即开启。
        """
        try:
            v = self.snn.set_shadow_mode(bool(on))
            self._stats["shadow_enabled"] = bool(v)
            return {"ok": True, "enabled": bool(v)}
        except Exception as e:
            return {"ok": False, "error": str(e)}

    # ── 子网声明式配置（2026-12-31）─────────────────────────────
    def _concept_bootstrap_skipped(self, concept: str) -> bool:
        """启动期概念通道补齐是否跳过该概念（2027-01-01）。

        只有 `_CONCEPT_BOOTSTRAP_NO_GROW` 的脑区（shadow）才会跳过，且只跳过
        「注册表里有映射、但槽 id 超出本网 num_neurons」的概念——那是主网
        声明式子网专用的节点（如 logic_bit2 的 45810/45811），在 shadow 里
        补建会让 `add_neuron` 把中间一大段默认神经元垫进来（236 个）。
        主网（无该标志）恒返回 False，行为不变。
        """
        if not getattr(self, "_CONCEPT_BOOTSTRAP_NO_GROW", False):
            return False
        try:
            n = self.concept_registry.get(concept)
            return n is not None and int(n) >= self.snn.num_neurons
        except Exception:
            return False

    def _subnet_config_path(self) -> str:
        """子网配置文件路径：env BRAIN_SNN_SUBNET_CONFIG 优先，否则 data/snn_subnets.json。"""
        env = (os.environ.get("BRAIN_SNN_SUBNET_CONFIG", "") or "").strip()
        if env:
            return env
        return os.path.join(_default_brain_config_dir(), _SUBNET_CFG_FILENAME)

    def _apply_subnet_config_on_load(self) -> dict:
        """加载存档后应用声明式子网配置（见 snn_subnet_config.py）。

        - 文件不存在 → 不做事（info={"path","found":False,...}）。
        - 解析/校验/应用失败 → 不阻断启动；strict=True 时 SNN 零改动，
          errors 记入 status()["subnet_config"]。
        - mode=="shadow" 的子网 → 打开 SNN.shadow_mode（读出边全程静音，只观测）。
        - ShadowSNNRegion（_SUBNET_CONFIG_DISABLED=True）→ 不应用：shadow 是
          「异质变体」（权重扰动 + 结构扰动），而声明式配置钉死精确权重，
          对它必然校验失败（2027-01-01：启动日志里那条 NOT applied 即由
          shadow 触发，与主网无关）。info["skipped"]="shadow"。
        """
        info = {"path": "", "found": False, "applied": [], "errors": [],
                "mode": {}, "warnings": [], "shadow": False,
                "neurons_created": [], "edges_created": [], "edges_existing": 0,
                "edges_dropped": [], "edges_drop_missing": [],
                "firings": [], "firing_state": [], "topology_diff": {}}
        if getattr(self, "_SUBNET_CONFIG_DISABLED", False):
            try:
                info["path"] = self._subnet_config_path()
            except Exception:
                pass
            info["skipped"] = "shadow"
            self._subnet_config_info = info
            return info
        try:
            path = self._subnet_config_path()
            info["path"] = path
            cfg = _load_subnet_config(path)
            if cfg is None:
                self._subnet_config_info = info
                return info
            info["found"] = True
            res = _apply_subnet_config(self.snn, cfg, strict=True)
            info["applied"] = list(res.get("applied", []) or [])
            info["errors"] = list(res.get("errors", []) or [])
            info["mode"] = dict(res.get("mode", {}) or {})
            info["warnings"] = list(res.get("warnings", []) or [])
            info["neurons_created"] = list(res.get("neurons_created", []) or [])
            info["edges_created"] = list(res.get("edges_created", []) or [])
            info["edges_existing"] = int(res.get("edges_existing", 0) or 0)
            info["edges_dropped"] = [list(x) for x in (res.get("edges_dropped", []) or [])]
            info["edges_drop_missing"] = [list(x) for x in (res.get("edges_drop_missing", []) or [])]
            info["firings"] = [dict(f) for f in (res.get("firings", []) or [])]
            # 声明 ↔ 活网拓扑 diff（2027-01-01，§8.17）：只读审计，启动后即可
            # 从 status()["subnet_config"]["topology_diff"] 看漂移（旧边残留 /
            # step 被演化改掉 / 声明边缺失），不改任何东西。
            try:
                info["topology_diff"] = _topology_diff(self.snn, cfg)
            except Exception as _e_td:
                info["topology_diff"] = {"ok": False, "error": str(_e_td)}
            info["firing_state"] = [
                {"window": 0, "fired": 0, "last_fire_window": None,
                 "last_fire_snn_time": None, "last_skip": ""}
                for _ in info["firings"]]
            shadow = any(str(v).strip().lower() == "shadow"
                         for v in info["mode"].values())
            if shadow and hasattr(self.snn, "set_shadow_mode"):
                self.snn.set_shadow_mode(True)
            info["shadow"] = bool(getattr(self.snn, "shadow_mode", False))
            if info["errors"]:
                logger.warning("snn: subnet config %s NOT applied: %s",
                               path, info["errors"][:3])
            elif info["applied"]:
                logger.info("snn: subnet config applied=%s mode=%s shadow=%s "
                            "neurons_created=%s edges_created=%s edges_dropped=%s "
                            "firings=%d",
                            info["applied"], info["mode"], info["shadow"],
                            info["neurons_created"], info["edges_created"],
                            info["edges_dropped"], len(info["firings"]))
        except Exception as e:  # 配置问题绝不阻断启动
            info["errors"] = [str(e)]
            logger.warning("snn: subnet config load failed: %s", e)
        self._subnet_config_info = info
        return info

    def reload_subnet_config(self) -> dict:
        """运行期重新读取并应用子网配置（运维用；返回 info）。"""
        self._firings_state = []
        return self._apply_subnet_config_on_load()

    def _firings_quiet(self, quiet_ticks: int) -> bool:
        """「子网时钟是否静默」（firings.if_quiet 判据，2026-12-31）。

        有 persist 子网（P）：P 内任何神经元最近 ``quiet_ticks`` 拍内放过电
        → 不静默（时钟在响）。没有 P：退回全网 ``is_quiescent()``。任何异常
        按「不静默」处理——宁可不踢，也不破坏正在跑的节拍。
        """
        try:
            snn = self.snn
            t = int(getattr(snn, "time", 0) or 0)
            P = set(snn._persist_ids() or ())
            if P:
                for n in snn.neurons:
                    if int(n.id) not in P:
                        continue
                    lf = int(getattr(n, "last_fire_time", -1) or -1)
                    if lf >= 0 and (t - lf) <= int(quiet_ticks):
                        return False
                return True
            ok, _info = snn.is_quiescent()
            return bool(ok)
        except Exception:
            return False

    def _bit_triggers(self, signal) -> dict:
        """位值编码触发（2027-01-01）：算术求值 → 4 位 → 置位 S_i + bit_valid。

        算术题文本 → ``arithmetic.solve`` 精确求值（返回结果字符串）→
        按 ``_BIT_READOUTS`` 逐位取：第 i 位为 1 → 往该位的置位神经元
        （bit3→S0 45272、bit2→S1 45273、bit1→S2 46183、bit0→S3 46189）注入
        ``_BIT_SET_STRENGTH``，交给 ``step_with_learning(triggers=...)``（在
        ``_prepare_rest`` 之后注入，避免 relax 沉降把脉冲漏掉）。
        0 ≤ val ≤ 15 时另给 bit_valid（46209）注入同一强度——它是数字字槽的
        「这一帧有合法读出」门（值 0 时没有任何位亮，靠它驱动「零」；
        >15 / 负数一律 ``{}``，避免 4 位溢出读错数）。
        之后算术帧的使能（45153→45274）把已存的位权（set→hold 0.6）与 0.8
        相加顶过阈值：0.6+0.8=1.4 → H_i 放电 → O_i → 读出槽。
        四位可以同时置位（返回多个键），读出端各记各的位。
        异常吞掉，返回 {}。
        """
        try:
            p = getattr(signal, "payload", None)
            text = str(p.get("text", "") or "") if isinstance(p, dict) else ""
            if not text:
                return {}
            from services.brain.arithmetic import solve as _arith_solve
            ok, res = _arith_solve(text)
            if not ok:
                return {}
            try:
                val = int(str(res).strip())
            except (TypeError, ValueError):
                return {}
            if val < 0 or val > 15:
                return {}
            out: Dict[int, float] = {}
            for _idx, _cfg in _BIT_READOUTS.items():
                if (val >> int(_idx)) & 1:
                    out[int(_cfg["set_nid"])] = _BIT_SET_STRENGTH
            out[int(_BIND_VALID_NID)] = _BIT_SET_STRENGTH
            return out
        except Exception:
            pass
        return {}

    def _collect_firings(self) -> dict:
        """按 subnet_config.firings 决定本窗的声明式触发（2026-12-31）。

        返回 ``{neuron_id: strength}``（交给 ``step_with_learning(triggers=...)``，
        在静默沉降之后注入）；无 firings / 条件都不满足 → ``{}``（零行为变化）。

        每条声明的判定顺序（计数器都在内存里：进程重启 / reload 清零）：
          1) ``max_total``：已触发次数 >= 上限（>0）→ 跳过（skip="max_total"）
          2) ``every_n``：距上次触发的窗口数 < N（N>0）→ 跳过（skip="every_n"）
          3) ``if_quiet``：子网时钟最近 quiet_ticks 拍内有放电 → 跳过（"not_quiet"）
        触发 → 该条 neurons 全部注入（同一神经元被多条命中 → 强度相加）。
        运行态在 status()["subnet_config"]["firing_state"]，累计计数进
        ``_stats["subnet_trigger"]``（随 _stats.json 落盘）。异常吞掉、返回 {}。
        """
        out: dict = {}
        try:
            firings = self._subnet_config_info.get("firings") or []
            if not firings:
                return out
            st = getattr(self, "_firings_state", None)
            if not isinstance(st, list) or len(st) != len(firings):
                st = [{"window": 0, "fired": 0, "last_fire_window": None,
                       "last_fire_snn_time": None, "last_skip": ""}
                      for _ in firings]
                self._firings_state = st
            tr = self._stats.get("subnet_trigger")
            if not isinstance(tr, dict):
                tr = {"windows": 0, "triggers": 0, "kicks": 0, "skipped": 0,
                      "last_kick_snn_time": None, "last_skip": ""}
                self._stats["subnet_trigger"] = tr
            tr["windows"] = int(tr.get("windows", 0) or 0) + 1
            any_kick = False
            for i, f in enumerate(firings):
                e = st[i]
                e["window"] = int(e.get("window", 0) or 0) + 1
                e["last_skip"] = ""
                mt = int(f.get("max_total", 0) or 0)
                if mt > 0 and int(e.get("fired", 0) or 0) >= mt:
                    e["last_skip"] = "max_total"
                else:
                    en = int(f.get("every_n", 0) or 0)
                    lf = e.get("last_fire_window")
                    if en > 0 and lf is not None and (e["window"] - int(lf)) < en:
                        e["last_skip"] = "every_n"
                    elif bool(f.get("if_quiet", False)) and not self._firings_quiet(
                            int(f.get("quiet_ticks", 20) or 20)):
                        e["last_skip"] = "not_quiet"
                if e["last_skip"]:
                    tr["skipped"] = int(tr.get("skipped", 0) or 0) + 1
                    tr["last_skip"] = e["last_skip"]
                    continue
                strength = float(f.get("strength", 2.0) or 2.0)
                for nid in f.get("neurons") or []:
                    out[int(nid)] = out.get(int(nid), 0.0) + strength
                e["fired"] = int(e.get("fired", 0) or 0) + 1
                e["last_fire_window"] = e["window"]
                e["last_fire_snn_time"] = int(getattr(self.snn, "time", 0) or 0)
                any_kick = True
            if any_kick:
                tr["triggers"] = int(tr.get("triggers", 0) or 0) + 1
                tr["kicks"] = int(tr.get("kicks", 0) or 0) + len(out)
                tr["last_kick_snn_time"] = int(getattr(self.snn, "time", 0) or 0)
            self._subnet_config_info["firing_state"] = [dict(x) for x in st]
        except Exception:
            return out
        return out

    def status(self) -> dict:
        """网络状态快照。"""
        # 丰度调控诊断(生产运维 2026-11-24):
        # 暴露 enable/last_check/recycled/比例,用于确认 v3 在生产真实运行。
        snn = self.snn
        homeostatic_info = {
            "enable": getattr(snn, "enable_homeostatic_ratio", False),
            "last_check": getattr(snn, "_last_homeostatic_check", 0),
            "check_interval": getattr(snn, "homeostatic_check_interval", 50),
            "recycled_count": len(getattr(snn, "_recycled", set())),
            "zero_recycle": getattr(snn, "homeostatic_zero_recycle", False),
            "regions": getattr(snn, "homeostatic_regions", []) or [],
            "target_ratio": getattr(snn, "homeostatic_target_ratio", 2.0),
        }
        # 说话计划工作记忆回路状态（plan attractor）
        plan_status = {}
        try:
            if hasattr(self, "plan_attractor"):
                plan_status = self.plan_attractor.status()
        except Exception as _pe:
            plan_status = {"error": str(_pe)}
        # 统计盲区修复（2026-12-10）：ewc_protected_edges 硬编码 0 从未更新，
        # 而实际 EWC 边已由 consolidate_lexeme_connections 固化（数千条）。
        # status() 返回前动态填充真实值，让监控不再误报。
        self._stats["ewc_protected_edges"] = len(getattr(self.snn, "_ewc_importance", {}))
        # 心声层（inner speech）观测：读出分布 + 闸门 + 回复来源占比。
        # 与 /brain/snn/status 的 stats 字段同源，这里给一份聚合视图。
        _inner_stats = {}
        try:
            st = self._stats
            _calls = int(st.get("inner_calls", 0))
            _fires = int(st.get("inner_fires", 0))
            _src = st.get("inner_src", {}) or {}
            _inner_stats = {
                "calls": _calls,
                "fires": _fires,
                "gate_pass": int(st.get("inner_gate_pass", 0)),
                "gate_reject_low_prob": int(st.get("inner_gate_reject_low_prob", 0)),
                "gate_reject_small_margin": int(st.get("inner_gate_reject_small_margin", 0)),
                "p1_hist": st.get("inner_p1_hist", {}),
                "margin_hist": st.get("inner_margin_hist", {}),
                "entropy_avg": round(
                    float(st.get("inner_entropy_sum", 0.0)) / _fires, 3)
                if _fires else 0.0,
                "src": dict(_src),
                "src_ratio": {k: round(v / _calls, 3)
                              for k, v in _src.items()} if _calls else {},
                "learn": {
                    "calls": int(st.get("lexeme_learn_calls", 0)),
                    "edges": int(st.get("lexeme_learn_edges", 0)),
                    "zero": int(st.get("lexeme_learn_zero", 0)),
                    "last": st.get("lexeme_learn_last"),
                    "eta": float(os.environ.get("BRAIN_LEXEME_LEARN_ETA", "0.06") or 0.06),
                    "enabled": os.environ.get("BRAIN_LEXEME_LEARN", "1") != "0",
                    # 方向① B（2026-12-29）：语块竞争拒绝 → 对比式重训
                    "retrain": {
                        "calls": int(st.get("lexeme_retrain_calls", 0)),
                        "edges": int(st.get("lexeme_retrain_edges", 0)),
                        "weakened": int(st.get("lexeme_retrain_weakened", 0)),
                        "last": st.get("lexeme_retrain_last"),
                        "eta": float(os.environ.get("BRAIN_LEXEME_RETRAIN_ETA", "0.12") or 0.12),
                        "enabled": os.environ.get("BRAIN_LEXEME_RETRAIN", "1") != "0",
                    },
                },
                "thresholds": {
                    "temp": float(os.environ.get("BRAIN_LEXEME_TEMP", "1.0") or 1.0),
                    "min_prob": float(os.environ.get("BRAIN_LEXEME_MIN_PROB", "0.5") or 0.5),
                    "margin": float(os.environ.get("BRAIN_LEXEME_MARGIN", "0.2") or 0.2),
                },
            }
        except Exception as _ie:
            _inner_stats = {"error": str(_ie)}
        # 子网影子观测（2026-12-31）：persist 子网（时钟）照常运转、读出边全程
        # 静音时，暴露「如果放行会怎样」的读数（最近 8 窗）；字段缺失一律容错。
        _subnet_shadow = {"enabled": False, "subnets": {}}
        try:
            self._stats["shadow_enabled"] = bool(getattr(snn, "shadow_mode", False))
            _ss = snn.shadow_stats() or {}
            _subs = {}
            for _nm, _sd in (_ss.get("subnets") or {}).items():
                _subs[_nm] = {
                    "events_dropped": int(_sd.get("events_dropped", 0) or 0),
                    "readout_fires": int(_sd.get("readout_fires", 0) or 0),
                    "clock_period": _sd.get("clock_period"),
                    "clock_cadence": _sd.get("clock_cadence"),
                    "rotating": _sd.get("rotating"),
                    "windows_total": int(_sd.get("windows_total", 0) or 0),
                    "fallback_windows": int(_sd.get("fallback_windows", 0) or 0),
                    "period_ok_windows": int(_sd.get("period_ok_windows", 0) or 0),
                    "phase_hist": dict(_sd.get("phase_hist") or {}),
                    "by_target": dict(_sd.get("by_target") or {}),
                    "readout_ticks": list(_sd.get("readout_ticks") or [])[-32:],
                    "windows": list(_sd.get("windows") or [])[-8:],
                }
            _subnet_shadow = {"enabled": bool(_ss.get("enabled", False)),
                              "subnets": _subs}
        except Exception:
            pass
        return {
            "ok": True,
            "save_path": self.save_path,
            "stats": self._stats,
            "inner_speech": _inner_stats,
            # 预算 → 软截止（2026-12-29）：预算到点由 SNN 自己提前读出，
            # 不再整块丢弃。budget_ms 是单一来源 compute_budget.snn_budget_ms()。
            "snn_budget": {
                "budget_ms": _snn_budget_ms(),
                "early_readout": int(self._stats.get("budget_early_readout", 0)),
                "last": self._stats.get("budget_early_readout_last"),
                "early_stop_info": getattr(self.snn, "_last_early_stop_info", None),
                "tick_budget": os.environ.get("BRAIN_SNN_TICK_BUDGET", "0"),
            },
            "network": self.snn.stats(),
            # 静息契约 + 放电适应（2026-12-31）：看板上可确认当前是 reset 强清
            # 还是 relax 沉降，以及最近一次开窗前沉降了多少 tick / 是否走了兜底。
            "rest": {
                "mode": getattr(self.snn, "rest_mode", "reset"),
                "rest_leak": getattr(self.snn, "rest_leak", 1.0),
                "max_rest_ticks": getattr(self.snn, "max_rest_ticks", 0),
                "ahp_u": getattr(self.snn, "ahp_u", 0.0),
                "ahp_tau": getattr(self.snn, "ahp_tau", 0),
                "last": dict(getattr(self.snn, "_last_rest_info", {}) or {}),
            },
            # 子网影子观测模式（2026-12-31）：影子开关 + 各 persist 子网的
            # 丢弃事件/时钟周期/相位分布/最近 8 窗读数（来自 SNN.shadow_stats()）
            "subnet_shadow": _subnet_shadow,
            # 时钟读出消费者（记账型，2026-12-31）：208 的读出账本（不改决策）。
            # 影子模式下 fired_windows/fires 恒 0（读出边静音）；切 live 后才增长。
            "clock_readout": {
                "nid": _CLOCK_READOUT_NID,
                "windows": int(self._stats.get("clock_readout_windows", 0) or 0),
                "fired_windows": int(self._stats.get("clock_readout_fired_windows", 0) or 0),
                "fires": int(self._stats.get("clock_readout_fires", 0) or 0),
                "last_tick": int(self._stats.get("clock_readout_last_tick", -1) or -1),
                # 208 逐拍相邻放电间隔众数 = 读出节奏（沉降期 208 被静音时
                # 会 > 环周期；要判时钟健康度看 ring_gap_mode）。
                "gap_mode": int(self._stats.get("clock_readout_gap_mode", 0) or 0),
                # persist 环（22234）逐拍间隔众数 = 时钟周期（应恒 = clock_period）
                "ring_last_tick": int(self._stats.get("clock_readout_ring_last_tick", -1) or -1),
                "ring_gap_mode": int(self._stats.get("clock_readout_ring_gap_mode", 0) or 0),
                "last": self._stats.get("clock_readout_last"),
            },
            # 位读出消费者（记账型，2027-01-01；第七步每 bit 一条读出）：
            # 每位 O_i 的窗口账本 + 读到的位拼回的值（value = bit3*8 + bit2*4）。
            # 与 memory_updates["logic_bit_readout"] 同一份数据（last 是最近一窗）。
            "logic_bit_readout": {
                "windows": int(self._stats.get("logic_bit_readout_windows", 0) or 0),
                "fired_windows": int(self._stats.get("logic_bit_readout_fired_windows", 0) or 0),
                "bits": {str(_k): dict(_v or {}) for _k, _v in
                         (self._stats.get("logic_bit_readout_bits") or {}).items()},
                "values": {str(_k): int(_v or 0) for _k, _v in
                           (self._stats.get("logic_bit_readout_values") or {}).items()},
                "last": self._stats.get("logic_bit_readout_last"),
                "last_nonzero": self._stats.get("logic_bit_readout_last_nonzero"),
            },
            # 位值进决策开关状态（BRAIN_BIT_DECISION，2027-01-01）：当前档位 +
            # 写决策槽次数 / 最近一次留档（write 且 value!=0 才有值）。
            "bit_decision": {
                "mode": _bit_decision_mode(),
                "overrides": int(self._stats.get("bit_decision_overrides", 0) or 0),
                "last": self._stats.get("bit_decision_last"),
            },
            # 整合结构（2027-01-01 Phase 1+2；2027-01-02 模板泛化 + 10-15）：
            # 开关 / 窗数 / G 亮窗数 / 数字槽亮窗数 / 各字计数 / 模板命中窗数 /
            # 模板改写计数 / 最近一窗账本（与 memory_updates["bind_readout"] 同源）。
            "bind_readout": {
                "enabled": bool(_bind_result_enabled()),
                "windows": int(self._stats.get("bind_readout_windows", 0) or 0),
                "gate_windows": int(self._stats.get("bind_readout_gate_windows", 0) or 0),
                "digit_windows": int(self._stats.get("bind_readout_digit_windows", 0) or 0),
                "digits": {str(_k): int(_v or 0) for _k, _v in
                           (self._stats.get("bind_readout_digits") or {}).items()},
                "values": {str(_k): int(_v or 0) for _k, _v in
                           (self._stats.get("bind_readout_values") or {}).items()},
                "templates": {str(_k): int(_v or 0) for _k, _v in
                              (self._stats.get("bind_readout_templates") or {}).items()},
                "last": self._stats.get("bind_readout_last"),
                "replies": int(self._stats.get("bind_replies", 0) or 0),
                "overrides": int(self._stats.get("bind_result_overrides", 0) or 0),
                "template_overrides": {str(_k): int(_v or 0) for _k, _v in
                                       (self._stats.get("bind_template_overrides") or {}).items()},
                "last_override": self._stats.get("bind_result_last"),
            },
            # 子网声明式配置（2026-12-31）：文件路径 / 是否找到 / 已应用子网 / 错误
            "subnet_config": dict(getattr(self, "_subnet_config_info", {}) or {}),
            "health": self.health(),
            "homeostatic": homeostatic_info,
            "readiness": self._readiness_cached(),
            # 涌现指标（EI + 临界性）：节流缓存（60s），失败不阻断
            "emergence": self._emergence_cached(),
            # 流输出：最近一次推理/迭代的活动轨迹摘要（逐帧放电序列）
            "activity_stream": self._last_activity_trace_public(),
            # 感知流：视觉/音频/文字三流摘要（看板低帧率可视化）
            "sensory_stream": self._sensory_stream_public(),
            # 对外分享：SNN 主动标记的高价值神经元（按 share_priority 排序）
            "shared_neurons": self.snn.get_shared_neurons(top_k=10),
            # 说话计划工作记忆回路
            "plan_attractor": plan_status,
        }

    def _readiness_cached(self, ttl_s: float = 5.0) -> dict:
        """readiness 评分带 TTL 缓存（2026-12-29）。

        status() 被看板 SSE 每 2s 轮询一次，而 readiness_score() 要遍历全部
        边（10 万+ 条）算权重 std 与活跃边占比，实测 ~115ms——每次轮询都
        重算一遍纯属浪费。训练路径（自适应参数）与对外接口仍走无缓存的
        readiness_score()，保持「算完即准」；只有 status() 用这个缓存。
        """
        import time as _t
        now = _t.time()
        cache = getattr(self, "_readiness_cache", None)
        if cache and now - cache.get("_ts", 0) < ttl_s:
            return cache["data"]
        data = self.readiness_score()
        self._readiness_cache = {"_ts": now, "data": data}
        return data

    def _emergence_cached(self) -> dict:
        """涌现指标（EI + 临界性）带 60s 节流缓存。

        纯只读，不污染生产推理路径。失败返回降级值不阻断 status。
        """
        import time as _t
        now = _t.time()
        cache = getattr(self, "_emergence_cache", None)
        if cache and now - cache.get("_ts", 0) < 60.0:
            return cache["data"]
        try:
            from services.brain.emergence_probe import emergence_health
            data = emergence_health(self)
        except Exception as e:
            data = {"error": str(e), "emergence_score": 0.0,
                    "healthy": False, "verdict": "unknown"}
        self._emergence_cache = {"_ts": now, "data": data}
        return data

    def plan_op(self, op: str, slot: int = 0, strength: float = 1.5) -> dict:
        """操作说话计划工作记忆回路（SNN 内在回路，非 Python 对象）。

        Args:
            op: activate | shift | commit | reset | checkpoint | rollback | status
            slot: 目标槽位（0-7）
            strength: 注入强度

        关键：操作后跑几拍 step() 让回路真实放电——plan attractor 是
        动力学回路，不是 Python 数组，写入后需要时间步传播才体现状态。
        """
        try:
            pa = self.plan_attractor
            if not hasattr(pa, op):
                return {"ok": False, "error": f"未知操作: {op}"}
            if op == "status":
                return {"ok": True, "status": pa.status()}
            # 注入驱动（activate/shift/commit/reset/checkpoint/rollback）
            fn = getattr(pa, op)
            # shift/commit/reset 是单参(强度)，其余是(slot,强度)
            if op in ("shift", "commit", "reset"):
                ok = fn(strength)
            else:
                ok = fn(slot, strength)
            # 跑几拍让回路动力学传播（放电/自持/锁）
            saved_hebbian = self.snn.enable_hebbian
            saved_structural = self.snn.enable_structural_plasticity
            self.snn.enable_hebbian = False
            self.snn.enable_structural_plasticity = False
            try:
                for _ in range(6):
                    self.snn.step()
            finally:
                self.snn.enable_hebbian = saved_hebbian
                self.snn.enable_structural_plasticity = saved_structural
            self.save()
            return {"ok": bool(ok), "op": op, "slot": slot,
                    "status": pa.status()}
        except Exception as exc:
            return {"ok": False, "error": str(exc)}


    def _last_activity_trace_public(self) -> dict:
        """活动流公开摘要：最近一次推理/迭代的逐帧放电序列。

        返回 {"frames": [...], "frame_count": N, "active_union": [...]}：
        - frames: 逐帧 {step, t, active, outputs}（膜电位快照默认省略，避免大 payload）
        - active_union: 整个序列中出现过的神经元并集
        - frame_count: 有活动的帧数
        """
        trace = getattr(self, "_last_activity_trace", None) or []
        if not trace:
            return {"frames": [], "frame_count": 0, "active_union": []}
        active_union = sorted({nid for f in trace for nid in f.get("active", [])})
        # 窗口累计并集：本次推理整个窗口内放过电的全部神经元。
        # 比 active_union（瞬时并集）更能反映真实激活规模——
        # 瞬时口径因放电后膜电位清零+不应期，每步只抓到 3-5 个。
        # 向后兼容：旧 trace 无 window_fired 键时回退用 active 重建。
        window_union: set = set()
        for f in trace:
            wf = f.get("window_fired")
            window_union |= set(wf if wf is not None else f.get("active", []))
        frames = []
        for f in trace:
            frames.append({
                "step": f.get("step"),
                "t": f.get("t"),
                "active": f.get("active", []),
                "window_fired": f.get("window_fired", []),
                "outputs": f.get("outputs", {}),
            })
        return {
            "frames": frames,
            "frame_count": len(frames),
            "active_union": active_union,
            "window_union": sorted(window_union),
        }

    def _sensory_stream_public(self) -> dict:
        """感知流公开摘要：视觉/音频/文字三流，供看板低帧率可视化。

        返回 {"visual": [...], "audio": [...], "text": {...}}：
        - visual: 最近一次视觉扫视时序的逐帧摘要（帧长/注入强度谱）
        - audio: 最近一次声学时序的逐帧摘要（音色/F0/停顿槽强度）
        - text: 最近一次信号编码的输入神经元（文字流）

        低帧率：仅取摘要（每帧注入的神经元数+强度直方图），
        不推原始全帧，避免大 payload 占用 SSE 带宽。
        """
        # 视觉流：_last_visual_temporal 帧序列（每帧 {nid: strength}）
        visual = getattr(self, "_last_visual_temporal", None) or []
        vis_summary = []
        for i, frame in enumerate(visual):
            if not frame:
                continue
            # 强度直方图：分 8 桶（0-1 归一化）
            hist = [0] * 8
            total = 0.0
            for _nid, v in frame.items():
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                total += fv
                b = min(7, int(fv * 8)) if fv > 0 else 0
                if b < 0:
                    b = 0
                hist[b] += 1
            vis_summary.append({
                "frame": i,
                "n_neurons": len(frame),
                "total_strength": round(total, 3),
                "hist": hist,
            })

        # 音频流：_last_acoustic_temporal 帧序列（含 1080-1087 音色 / 1088-1091 F0 / 1092-1093 停顿）
        audio = getattr(self, "_last_acoustic_temporal", None) or []
        aud_summary = []
        for i, frame in enumerate(audio):
            if not frame:
                continue
            timbre = [0.0] * 8
            f0 = [0.0] * 4
            pause = [0.0] * 2
            for nid, v in frame.items():
                try:
                    fv = float(v)
                except (TypeError, ValueError):
                    continue
                if 1080 <= nid < 1088:
                    timbre[nid - 1080] = fv
                elif 1088 <= nid < 1092:
                    f0[nid - 1088] = fv
                elif 1092 <= nid < 1094:
                    pause[nid - 1092] = fv
            aud_summary.append({
                "frame": i,
                "timbre": timbre,
                "f0": f0,
                "pause": pause,
            })

        # 文字流：最近一次信号编码的输入神经元（信号类型 0-10 + 特征 11-15）
        text_neurons = getattr(self, "_last_text_neurons", None) or []
        text_map = {
            "signal_type": None,
            "urgency": False,
            "amount": None,
            "has_detail": False,
            "neurons": text_neurons[:20],
        }
        for nid in text_neurons:
            if 0 <= nid <= 10:
                text_map["signal_type"] = nid
            elif nid == 11:
                text_map["urgency"] = True
            elif 12 <= nid <= 14:
                text_map["amount"] = nid - 12
            elif nid == 15:
                text_map["has_detail"] = True

        return {
            "visual": vis_summary,
            "audio": aud_summary,
            "text": text_map,
        }

    def connection_graph(self, compact: bool = False) -> dict:
        """连接图(供前端可视化)。

        2026-12-30 性能优化：全量 44610 节点 / 205238 边 → 14.9MB、
        构建+序列化 ~2s（gzip 后仍 ~940KB、~2.9s）。看板刷新频繁，
        旧实现每次重算且路由是 async 里直接调同步重函数 → 阻塞事件循环。
        这里两处改：
          · compact=True：数组格式（节点 [id, typeCode, fireCount]、
            边 [src, tgt, weight, step]），去掉重复的 delay 字段，体积
            约降 60%（前端解包后字段不变）。
          · TTL 缓存（默认 20s，env BRAIN_GRAPH_CACHE_TTL 覆盖，0 关闭）：
            看板 3s 轮询/手动刷新命中缓存直接返回。
        """
        key = "compact" if compact else "full"
        ttl = 0.0
        try:
            ttl = float(os.environ.get("BRAIN_GRAPH_CACHE_TTL", "20") or 0)
        except Exception:
            ttl = 20.0
        cache = getattr(self, "_graph_cache", None)
        if ttl > 0 and cache and cache.get("key") == key \
                and (time.time() - cache.get("ts", 0)) < ttl:
            return cache["data"]

        # 类型短码表（固定顺序，前端解包时按同一表映射回来）
        _types = ["input", "exc", "inh", "mod", "output"]
        _tidx = {t: i for i, t in enumerate(_types)}
        nodes = []
        edges = []
        if compact:
            for n in self.snn.neurons:
                nodes.append([n.id, _tidx.get(n.neuron_type.value, 1),
                              n.fire_count])
            for src in self.snn.out_edges:
                for tgt, conn in self.snn.out_edges[src].items():
                    edges.append([src, tgt, round(conn.weight, 4), conn.step])
        else:
            for n in self.snn.neurons:
                nodes.append({
                    "id": n.id,
                    "type": n.neuron_type.value,
                    "fire_count": n.fire_count,
                })
            for src in self.snn.out_edges:
                for tgt, conn in self.snn.out_edges[src].items():
                    edges.append({
                        "source": src,
                        "target": tgt,
                        "weight": round(conn.weight, 4),
                        "step": conn.step,
                        "delay": conn.step,  # 兼容旧前端字段
                    })
        payload: Dict[str, Any] = {
            "nodes": nodes,
            "edges": edges,
            "stats": self.snn.stats(),
        }
        if compact:
            payload["compact"] = True
            payload["types"] = _types
        if ttl > 0:
            self._graph_cache = {"key": key, "ts": time.time(), "data": payload}
        return payload

    def connection_graph_json(self, compact: bool = False) -> str:
        """connection_graph 的已序列化版本（带 TTL 缓存，2026-12-30）。

        看板每次刷新都要传 4.6MB JSON：路由返回 dict 时 FastAPI 每次都要
        重新 json.dumps（~0.9s）。这里缓存序列化结果（含 ok 包装），
        命中时直接返回字符串，路由用 Response 透传。
        """
        key = "compact" if compact else "full"
        ttl = 0.0
        try:
            ttl = float(os.environ.get("BRAIN_GRAPH_CACHE_TTL", "20") or 0)
        except Exception:
            ttl = 20.0
        cache = getattr(self, "_graph_json_cache", None)
        if ttl > 0 and cache and cache.get("key") == key \
                and (time.time() - cache.get("ts", 0)) < ttl:
            return cache["data"]
        body = json.dumps({"ok": True, **self.connection_graph(compact)},
                          ensure_ascii=False)
        if ttl > 0:
            self._graph_json_cache = {"key": key, "ts": time.time(), "data": body}
        return body

    # ── 拓扑图快照（2026-12-30）───────────────────────────────
    # 看板拓扑图（4.4 万节点 / 20.5 万边）不直接读实时 SNN：
    #   · 实时遍历 44.6k 神经元 + 205k 边 + 序列化 ≈ 2s，且与学习/发育线程
    #     并发写图有竞争（需 _GRAPH_LOCK 串行化，会拖慢推理）；
    #   · 拓扑是「结构展示」，几小时粒度足够——每 4 小时由后台任务写一份
    #     gzip 快照（备份语义），接口只读快照文件，零计算成本。
    def graph_snapshot_path(self) -> str:
        """拓扑图快照文件路径（与 snn_network.json 同目录）。"""
        return self.save_path.replace(".json", "_graph_snapshot.json.gz")

    def write_graph_snapshot(self, compact: bool = True) -> Dict[str, Any]:
        """把当前连接图写成紧凑 gzip 快照（看板拓扑图数据源）。

        持 _GRAPH_LOCK 取图（避免与学习/发育线程并发改图），序列化后
        原子替换（tmp + os.replace），读侧永远看到完整文件。
        返回元信息（ok / nodes / edges / bytes / snapshot_ts）。
        """
        path = self.graph_snapshot_path()
        try:
            with _GRAPH_LOCK:
                payload = dict(self.connection_graph(compact=compact))
            # 2026-12-30：拓扑布局按「边的步长（step）决定距离」离线算（弹簧嵌入，
            # 见 graph_layout.py），随快照一起下发——4.4 万节点前端算不动力导向，
            # 之前只能退回网格矩阵（神经元被钉死在格点上）。布局在 _GRAPH_LOCK 之外算。
            if payload.get("nodes"):
                try:
                    from services.brain.graph_layout import compute_layout
                    _lay = compute_layout(payload["nodes"], payload.get("edges") or [])
                    payload["layout"] = _lay["coords"]
                    payload["layout_meta"] = _lay["meta"]
                except Exception as _le:
                    logger.warning("snn: graph layout failed: %s", str(_le))
            payload["ok"] = True
            payload["snapshot_ts"] = time.time()
            payload["snapshot_iso"] = time.strftime(
                "%Y-%m-%dT%H:%M:%SZ", time.gmtime(payload["snapshot_ts"]))
            body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
            raw = gzip.compress(body.encode("utf-8"), compresslevel=1)
            tmp = path + ".tmp"
            with open(tmp, "wb") as f:
                f.write(raw)
            os.replace(tmp, path)
            self._graph_snapshot_cache = {"mtime": None, "size": None, "body": body}
            meta = {
                "ok": True, "path": path, "bytes": len(raw),
                "body_bytes": len(body),
                "nodes": len(payload.get("nodes", [])),
                "edges": len(payload.get("edges", [])),
                "snapshot_ts": payload["snapshot_ts"],
                "layout_ms": (payload.get("layout_meta") or {}).get("layout_ms"),
            }
            logger.info("snn: graph snapshot written (%s nodes / %s edges, %s bytes, layout %sms)",
                        meta["nodes"], meta["edges"], meta["bytes"],
                        meta.get("layout_ms"))
            return meta
        except Exception as e:
            logger.warning("snn: graph snapshot failed: %s", str(e))
            return {"ok": False, "error": str(e)}

    def graph_snapshot_json(self, compact: bool = True) -> Optional[str]:
        """读快照（已序列化 JSON 字符串）。文件缺失/损坏返回 None。

        按文件 mtime+size 做内存缓存：看板轮询/刷新直接命中字符串，
        不需要每次 gzip 解压（解压 5.5MB 约 60ms）。
        """
        path = self.graph_snapshot_path()
        try:
            st = os.stat(path)
        except OSError:
            return None
        cache = getattr(self, "_graph_snapshot_cache", None)
        if cache and cache.get("mtime") == st.st_mtime \
                and cache.get("size") == st.st_size and cache.get("body"):
            return cache["body"]
        try:
            with open(path, "rb") as f:
                raw = f.read()
            body = gzip.decompress(raw).decode("utf-8")
            self._graph_snapshot_cache = {
                "mtime": st.st_mtime, "size": st.st_size, "body": body}
            return body
        except Exception as e:
            logger.warning("snn: graph snapshot read failed: %s", str(e))
            return None

    def graph_snapshot_meta(self) -> Dict[str, Any]:
        """快照文件元信息（供 status/接口暴露：更新时间、大小、节点数）。"""
        path = self.graph_snapshot_path()
        try:
            st = os.stat(path)
        except OSError:
            return {"exists": False, "path": path}
        body = self.graph_snapshot_json()
        info: Dict[str, Any] = {
            "exists": True, "path": path, "bytes": st.st_size,
            "mtime": st.st_mtime,
            "age_s": round(time.time() - st.st_mtime, 1),
        }
        if body:
            try:
                d = json.loads(body)
                info["nodes"] = len(d.get("nodes", []))
                info["edges"] = len(d.get("edges", []))
                info["snapshot_ts"] = d.get("snapshot_ts")
                info["snapshot_iso"] = d.get("snapshot_iso")
                _lm = d.get("layout_meta") or {}
                info["layout"] = bool(d.get("layout"))
                info["layout_version"] = _lm.get("version")
                info["layout_ms"] = _lm.get("layout_ms")
            except Exception:
                pass
        return info

    # 全局单例
    global_instance: Optional["SNNRegion"] = None


class ShadowSNNRegion(SNNRegion):
    """辅助 SNN shadow 脑区。

    MVP 最小闭环:
    - 复用 SNNRegion 的编码/解码逻辑
    - 只观察主 SNN 结果,不参与最终融合
    - 结果写入 context["shadow:snn_aux"] 供后续评估/回放
    """

    # 不应用声明式子网配置（2027-01-01）：shadow 是权重/结构扰动过的异质变体，
    # 声明式配置钉死精确权重 → 必然校验失败；主网子网配置与 shadow 无关。
    _SUBNET_CONFIG_DISABLED = True

    # 启动期概念通道补齐不为主网声明式概念扩容（2027-01-01）：shadow 的
    # num_neurons(45570) 比主网(45809+)小，注册表里的 logic_bit2(45810/45811)
    # 会被当成「神经元未建」补建 → add_neuron 垫进 236 个默认神经元。
    _CONCEPT_BOOTSTRAP_NO_GROW = True

    def __init__(self, save_path: Optional[str] = None):
        config_dir = _default_brain_config_dir()
        save_path = save_path or os.path.join(config_dir, "snn_shadow_network.json")
        # Shadow 必须是主 SNN 的"异质变体":优先从主网络拓扑派生。
        # 否则用 create_default() 独立初始化——276 神经元原生小拓扑，
        # 与主网络（280 神经元/4400+ 边）完全不同源，agreement/disagreement
        # 对比无意义（shadow 257 边 vs 主 4402 边 即此根因）。
        # 派生后立即施加异质化（权重扰动 + 结构扰动），保留独立推理价值。
        self._derive_from_main_if_missing()
        super().__init__(save_path=save_path)
        self._stats_path = self.save_path.replace(".json", "_stats.json")
        self._stats.update({
            "shadow_calls": 0,
            "shadow_hits": 0,
            "agreement": 0,
            "disagreement": 0,
            "replay_count": 0,
            "null_shadow_calls": 0,
            "null_main_calls": 0,
            "last_shadow_decision": "",
            "last_main_decision": "",
        })
        self._load_stats()
        # 决策对比日志路径(shadow 专用)
        self._shadow_log_path = self.save_path.replace(".json", "_shadow_compare.jsonl")
        # 扰动标记文件(确保只扰动一次)
        self._perturbed_flag_path = self.save_path.replace(".json", "_perturbed.flag")
        # Shadow 必须是主 SNN 的"异质变体":初始化时对所有权重加扰动,
        # 否则从同一 create_default() 出发、未训练时输出完全一致,永远 agreement,无观测价值。
        # 扰动只影响 shadow 自身网络,不触碰主 SNN。
        self._perturb_network()
        self._save_stats()  # 确保统计文件存在
        # ── 拓扑漂移告警（2026-12-30）──
        # shadow 平时几乎不长边（edges_added=0），主网络却在 relay 学习里
        # 从 7k 涨到 20 万条；漂移过大后 shadow 驱动不了输出层，每次对比都
        # 变成 shadow=None vs main=chat → teacher_aligned 塌到 0.04
        # （readiness 0.4273 的根因）。启动时比一次规模，超阈值就提示重建。
        try:
            _main = self._read_main_network_dict()
            if _main:
                _me = len(_main.get("edges", []))
                _se = sum(len(c) for c in self.snn.out_edges.values())
                if _me > 0 and _se < _me * 0.25:
                    logger.warning(
                        "shadow: topology drift — shadow %d edges vs main %d "
                        "(%.1f%%); consider POST /brain/shadow/rederive",
                        _se, _me, 100.0 * _se / _me)
        except Exception as _e:
            logger.debug("shadow: drift check failed: %s", str(_e))

    def _derive_from_main_if_missing(self):
        """shadow 网络不存在时，从主 SNN 拓扑派生（而非 create_default）。

        派生策略:
        - 复制主网络全量拓扑（神经元 + 边 + 参数）
        - **清空 EWC 重要性表**：学生从零学习教师知识，不应继承
          教师的固化标记——否则 shadow 被锁死无法训练，失去学生意义。
        - **清空内禀 theta_ref**：shadow 要从自己的放电历史重新涌现
          参考水平，而非直接搬用教师的固化状态。
        - 保留 _perturb_network 的异质化（随后调用），确保它仍会
          独立推理、产生真实 disagreement。
        """
        import json as _json
        config_dir = _default_brain_config_dir()
        shadow_path = os.path.join(config_dir, "snn_shadow_network.json")
        main_path = os.path.join(config_dir, "snn_network.json")
        if os.path.exists(shadow_path):
            return
        # 主网络读取走与 load_snn 相同的双读口径（阶段 2）：写盘启用 bin 后
        # snn_network.json 可能滞后，这里若直读 JSON 会把过期拓扑派生给 shadow。
        _bin_main = None
        if os.environ.get("BRAIN_SNN_BIN", "").strip().lower() in ("read", "rw", "write"):
            try:
                from services.brain import netbin as _netbin
                _p = _netbin.bin_path_for(main_path)
                if os.path.exists(_p):
                    _bin_main = _p
            except Exception as _e:
                logger.warning("shadow: bin probe failed (%s)", str(_e))
        if not os.path.exists(main_path) and not _bin_main:
            return
        try:
            main = None
            if _bin_main:
                try:
                    main = _netbin.read_bin(_bin_main, verify=False)
                except Exception as _e:
                    logger.warning("shadow: bin read failed (%s), fallback json", str(_e))
                    main = None
            if main is None:
                with open(main_path, "r", encoding="utf-8") as f:
                    main = _json.load(f)
            shadow = _json.loads(_json.dumps(main))  # 深拷贝，不污染源文件
            shadow["ewc_importance"] = {}
            for e in shadow.get("edges", []):
                e["theta_ref"] = 0.0
                e["fire_rate_ema"] = 0.0
                e["ewc"] = 0.0
            with open(shadow_path, "w", encoding="utf-8") as f:
                _json.dump(shadow, f, ensure_ascii=False)
            # 对比统计必须归零：派生前积累的 agreement/disagreement 是在
            # 异源拓扑（276 神经元/257 边）下产生的假分歧，与派生后
            # 的同源拓扑（4402+ 边）不可比。实测派生前 1128 一致/1346 分歧
            # （54% 假分歧），派生后 8/8 全一致——同源后零分歧。
            # 不重置会让历史假信号永久污染 teacher_aligned，
            # 甚至用它跨过 0.35 阈值提前背书自主接管等级。
            self._reset_shadow_compare_stats(shadow_path)
            logger.info(
                "shadow: derived from main network (%d neurons / %d edges, "
                "ewc_importance + theta_ref reset for student learning, "
                "compare stats reset)",
                len(shadow.get("neurons", [])), len(shadow.get("edges", [])),
            )
        except Exception as e:
            logger.warning("shadow: derive from main failed: %s", str(e))

    @staticmethod
    def _reset_shadow_compare_stats(shadow_path):
        """派生时重置 shadow 对比统计（agreement/disagreement 等）。

        旧统计是异源拓扑下产生的，保留会永久污染 teacher_aligned。
        """
        import json as _json
        stats_path = shadow_path.replace(".json", "_stats.json")
        try:
            with open(stats_path, "r", encoding="utf-8") as f:
                stats = _json.load(f)
        except Exception:
            return  # 无统计文件，无需重置
        for k in ("agreement", "disagreement", "shadow_hits",
                  "null_shadow_calls", "null_main_calls"):
            stats[k] = 0
        with open(stats_path, "w", encoding="utf-8") as f:
            _json.dump(stats, f, ensure_ascii=False)

    @staticmethod
    def _read_main_network_dict():
        """读当前主网络存档（bin 优先，回退 JSON），返回 dict 或 None。"""
        import json as _json
        config_dir = _default_brain_config_dir()
        main_path = os.path.join(config_dir, "snn_network.json")
        _mode = os.environ.get("BRAIN_SNN_BIN", "").strip().lower()
        if _mode in ("read", "rw", "write"):
            try:
                from services.brain import netbin as _netbin
                _p = _netbin.bin_path_for(main_path)
                if os.path.exists(_p):
                    return _netbin.read_bin(_p, verify=False)
            except Exception as _e:
                logger.warning("shadow: main bin read failed (%s), fallback json", str(_e))
        if not os.path.exists(main_path):
            return None
        try:
            with open(main_path, "r", encoding="utf-8") as f:
                return _json.load(f)
        except Exception as _e:
            logger.warning("shadow: main json read failed: %s", str(_e))
            return None

    def rederive_from_main(self) -> dict:
        """从当前主网络重新派生 shadow（修复拓扑漂移，2026-12-30）。

        为什么需要（readiness 0.4273 排查）：
          shadow 只在派生/回放训练时落盘，平时几乎不长边（edges_added=0）；
          主网络经 relay 学习从 12-08 的 7k 边涨到 20 万条，shadow 停在 2.1 万条。
          12-26 chat 路由改动（信号 type→chat，编码输入改走 [8,15,...]）后，
          稀疏的 shadow 驱动不了输出层 32-37 → 每次对比都是 shadow=None vs
          main=chat → disagreement 累计 1061（其中 865 次 null_shadow）→
          teacher_aligned 塌到 0.0381 → readiness 0.4273。

        重新派生 = 复制当前主拓扑（清 ewc/theta_ref）+ 重新异质化 + 对比统计归零。
        只影响 shadow 自身，不触碰主网络。

        Returns: {"ok": bool, "neurons": int, "edges": int, ...}
        """
        import json as _json
        try:
            main = self._read_main_network_dict()
            if not main:
                return {"ok": False, "error": "main network unreadable"}
            shadow = _json.loads(_json.dumps(main))  # 深拷贝，不污染主网络
            shadow["ewc_importance"] = {}
            for e in shadow.get("edges", []):
                e["theta_ref"] = 0.0
                e["fire_rate_ema"] = 0.0
                e["ewc"] = 0.0
            # 先移走旧 .bin：load_snn 在 bin 模式下优先读 .bin，
            # 不删会读到派生前的旧拓扑
            try:
                _old_bin = self.save_path.replace(".json", ".bin")
                if os.path.exists(_old_bin):
                    os.replace(_old_bin, _old_bin + ".bak.rederive")
            except Exception as _e:
                logger.warning("shadow: rederive old bin move failed: %s", str(_e))
            with open(self.save_path, "w", encoding="utf-8") as f:
                _json.dump(shadow, f, ensure_ascii=False)
            # 清扰动标记：派生后要重新施加异质化（否则与主网络完全同源，零分歧）
            try:
                if os.path.exists(self._perturbed_flag_path):
                    os.remove(self._perturbed_flag_path)
            except Exception as _e:
                logger.warning("shadow: rederive flag remove failed: %s", str(_e))
            net = load_snn(self.save_path)
            if net is None:
                return {"ok": False, "error": "shadow reload failed"}
            self.snn = net
            self.snn.concept_freeze_start = _CONCEPT_NEURON_BASE
            self.snn.post_step_hook = lambda _t: self._learn_relay_targets(self.snn.time)
            self._perturb_network()
            # 对比统计归零（内存 + 磁盘）：派生前的 agreement/disagreement
            # 是旧拓扑下产生的，保留会永久污染 teacher_aligned
            for _k in ("agreement", "disagreement", "shadow_hits",
                       "null_shadow_calls", "null_main_calls"):
                self._stats[_k] = 0
            self._stats["last_shadow_decision"] = ""
            self._stats["last_main_decision"] = ""
            self._save_stats()
            n_edges = sum(len(c) for c in self.snn.out_edges.values())
            logger.info("shadow: rederived from main (%d neurons / %d edges)",
                        len(self.snn.neurons), n_edges)
            return {"ok": True, "neurons": len(self.snn.neurons), "edges": n_edges}
        except Exception as e:
            logger.warning("shadow: rederive failed: %s", str(e))
            return {"ok": False, "error": str(e)}

    def _perturb_network(self, amplitude: float = 0.15, n_extra_edges: int = 4):
        """对 shadow 网络进行异质化:权重扰动 + 随机新增连接。

        仅第一次执行(标记文件不存在时)。

        异质化策略:
        1. 权重扰动:对现有边加 ±amplitude 的随机扰动
        2. 结构扰动:随机新增若干条 input→hidden 或 hidden→output 的边
           这些新边在主 SNN 中不存在,为 shadow 提供替代路径,
           从而在某些输入下产生不同的输出(真正的 disagreement)。
        """
        try:
            if os.path.exists(self._perturbed_flag_path):
                return
            import random
            rng = random.Random()

            # Phase 1: 权重扰动
            changed = 0
            for src, targets in self.snn.out_edges.items():
                for tgt, conn in list(targets.items()):
                    if conn is None:
                        continue
                    factor = 1.0 + rng.uniform(-amplitude, amplitude)
                    # 上限用 1.8 而非 max_weight(3.0)——异质化幅度 0.35 + max_weight 上限
                    # 会让 escalate 边触顶 3.0，shadow 恒输出 escalate（168/168 分歧样本），
                    # 失去异质观测价值。幅度降到 0.15 + 上限 1.8，shadow 更接近主 SNN。
                    conn.weight = max(0.05, min(1.8, conn.weight * factor))
                    changed += 1

            # Phase 2: 结构扰动 - 随机新增边
            # 输入层 (0-15) → 隐藏层 (16-27 exc, 28-31 inh)
            # 隐藏层 → 输出层 (32-37)
            added = 0
            input_range = list(range(0, 16))
            exc_range = list(range(16, 28))
            inh_range = list(range(28, 32))
            output_range = list(range(32, 38))
            attempts = n_extra_edges * 3  # 尝试更多次以避开已存在的边
            for _ in range(attempts):
                if added >= n_extra_edges:
                    break
                # 随机选择边类型
                if rng.random() < 0.5:
                    src = rng.choice(input_range)
                    tgt_pool = exc_range if rng.random() < 0.85 else inh_range
                    tgt = rng.choice(tgt_pool)
                    w = round(rng.uniform(0.5, 1.5), 3)
                else:
                    src = rng.choice(exc_range + inh_range)
                    tgt = rng.choice(output_range)
                    w = round(rng.uniform(0.8, 1.5), 3)
                # 跳过已存在的边
                if tgt in self.snn.out_edges.get(src, {}):
                    continue
                self.snn.connect(src, tgt, weight=w, step=1)
                added += 1

            logger.info(
                "shadow: perturbed %d edges + added %d structural edges (heterogenous topology)",
                changed, added,
            )

            # 持久化扰动后的网络
            try:
                self.snn.save(self.save_path)
            except Exception as e:
                logger.warning("shadow: perturb save failed: %s", str(e))

            # 写入标记
            with open(self._perturbed_flag_path, "w", encoding="utf-8") as f:
                f.write("ok")
        except Exception as e:
            logger.warning("shadow: perturb failed: %s", str(e))

    async def reason(self, signal: NeuralSignal, context: Dict[str, Any], budget: Any = None):
        from services.brain.coordinator import RegionResult
        from services.brain.compute_budget import RegionBudget

        start = time.time()
        self._stats["shadow_calls"] = self._stats.get("shadow_calls", 0) + 1
        try:
            budget = budget or RegionBudget(time_ms=300, tokens=0, allowed=True)
            if not getattr(budget, "allowed", True):
                return RegionResult(region="shadow:snn_aux", ok=True, result=None,
                                    context={"reason": "shadow disabled by budget"}, elapsed_ms=0)

            input_neurons = self._encode_signal(signal)
            outputs, _, window_fires, _activity_trace = self.snn.step_with_learning(input_neurons, 2.0)
            result = self._decode_output(outputs, self.snn.get_active_neurons(), window_fires=window_fires)
            main_decision = context.get("main_snn_result")
            if main_decision is not None and not isinstance(main_decision, str):
                main_decision = getattr(main_decision, "decision", None)
            shadow_decision = result.decision if result else None

            # 对比统计:
            # - agreement: shadow 与主决策都非空且相同
            # - disagreement: 两者都非空但不同,或一方为 null 另一方非 null(真实差异)
            #   null 差异是 shadow 异质化的核心价值--它在主 SNN 无法决策或决策不同的场景中提供不同视角
            if shadow_decision and main_decision:
                if shadow_decision == main_decision:
                    self._stats["agreement"] = self._stats.get("agreement", 0) + 1
                    self._stats["shadow_hits"] = self._stats.get("shadow_hits", 0) + 1
                else:
                    self._stats["disagreement"] = self._stats.get("disagreement", 0) + 1
            elif (shadow_decision and not main_decision) or (not shadow_decision and main_decision):
                # 一方有输出另一方无--记录为 disagreement(带类型区分)
                # 2026-12-30 修正：原实现两个分支都加 null_shadow_calls，
                # 字段名与语义不符（分不清「shadow 无输出」还是「main 无输出」）。
                # 现在按方向分别计数：null_shadow_calls = shadow 无输出而 main 有；
                # null_main_calls = main 无输出而 shadow 有。
                self._stats["disagreement"] = self._stats.get("disagreement", 0) + 1
                if shadow_decision and not main_decision:
                    self._stats["null_main_calls"] = self._stats.get("null_main_calls", 0) + 1
                else:
                    self._stats["null_shadow_calls"] = self._stats.get("null_shadow_calls", 0) + 1
            if shadow_decision:
                self._stats["last_shadow_decision"] = shadow_decision
            elif main_decision:
                # shadow 无输出时,记录主决策供回放/审计
                self._stats["last_shadow_decision"] = "<null>"
            if main_decision:
                self._stats["last_main_decision"] = main_decision

            # 写入 shadow 对比日志(JSONL),供回放/审计
            try:
                import datetime
                import json
                cmp_entry = {
                    "timestamp": datetime.datetime.utcnow().isoformat(),
                    "signal_id": signal.id,
                    "signal_type": signal.type,
                    "input_neurons": input_neurons,
                    "main_decision": main_decision,
                    "shadow_decision": shadow_decision,
                    "payload": signal.payload or {},
                    "urgency": signal.urgency,
                    "agreement": self._stats.get("agreement", 0),
                    "disagreement": self._stats.get("disagreement", 0),
                }
                with open(self._shadow_log_path, "a", encoding="utf-8") as f:
                    f.write(json.dumps(cmp_entry, ensure_ascii=False) + "\n")
            except Exception:
                pass

            # 立即落盘 shadow 统计,避免重启丢失
            try:
                self._save_stats()
            except Exception:
                pass

            if result:
                result.signal_id = signal.id
            elapsed = (time.time() - start) * 1000
            return RegionResult(
                region="shadow:snn_aux",
                ok=True,
                result=result,
                context={
                    "shadow": True,
                    "input_neurons": input_neurons,
                    "main_decision": main_decision,
                    "shadow_decision": shadow_decision,
                    "agreement": self._stats.get("agreement", 0),
                    "disagreement": self._stats.get("disagreement", 0),
                },
                elapsed_ms=elapsed,
            )
        except Exception as e:
            elapsed = (time.time() - start) * 1000
            return RegionResult(region="shadow:snn_aux", ok=False, error=str(e), elapsed_ms=elapsed)

    def replay_disagreements(self, limit: int = 50, dry_run: bool = True) -> dict:
        """从对比日志回放 disagreement 样本,训练 shadow 向主决策收敛。

        读取 snn_shadow_network_shadow_compare.jsonl,筛选 main_decision != shadow_decision 的样本,
        用 train_from_feedback() 以主决策为正确目标进行微学习。

        Args:
            limit: 最多回放的样本数
            dry_run: True 时只统计不训练;False 时实际训练并保存

        Returns:
            摘要:{ok, samples, matched, trained, strengthened, disagreement_before, disagreement_after}
        """
        import json
        import os

        if not os.path.exists(self._shadow_log_path):
            return {"ok": True, "samples": 0, "matched": 0, "trained": 0,
                    "reason": "no compare log", "disagreement_before": self._stats.get("disagreement", 0)}

        samples = []
        try:
            with open(self._shadow_log_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        s = json.loads(line)
                    except (ValueError, TypeError):
                        continue
                    main_d = s.get("main_decision")
                    shadow_d = s.get("shadow_decision")
                    # 只采样真实差异:两者都非空且不同,或一方 null 另一方非 null
                    if main_d is None and shadow_d is None:
                        continue
                    if main_d == shadow_d:
                        continue
                    samples.append(s)
        except Exception as e:
            return {"ok": False, "error": str(e)}

        if not samples:
            return {"ok": True, "samples": 0, "matched": 0, "trained": 0,
                    "reason": "no disagreement samples", "disagreement_before": self._stats.get("disagreement", 0)}

        samples = samples[-limit:]
        matched = 0
        trained = 0
        strengthened_before = self._stats.get("edges_strengthened", 0)
        strengthened_penalty_before = self._stats.get("edges_penalized", 0)
        for s in samples:
            sig_id = s.get("signal_id")
            main_d = s.get("main_decision")
            shadow_d = s.get("shadow_decision")
            payload = s.get("payload") or {}
            urgency = s.get("urgency", 50)
            sig_type = s.get("signal_type", "user_request")
            # 目标决策:主决策优先;主无输出则用 shadow 自身决策
            target_decision = main_d if main_d else shadow_d
            # 错误决策:shadow 原本输出(需被惩罚)
            wrong_d = shadow_d if (main_d and shadow_d and main_d != shadow_d) else None
            # 构造回放信号
            signal = NeuralSignal(
                id=sig_id or f"replay-{matched}",
                type=sig_type,
                payload=payload,
                source="shadow_replay",
                urgency=urgency,
            )
            if dry_run:
                matched += 1
                continue
            try:
                res = self.train_from_feedback(
                    signal=signal,
                    correct_decision=target_decision,
                    was_correct=False,
                    wrong_decision=wrong_d,
                    eta=0.16,
                    inject_strength=3.0,
                )
                if res.get("ok"):
                    matched += 1
                    trained += 1
            except Exception:
                continue

        if not dry_run:
            self._stats["replay_count"] = self._stats.get("replay_count", 0) + 1
            try:
                self._save_stats()
            except Exception:
                pass

        return {
            "ok": True,
            "samples": len(samples),
            "matched": matched,
            "trained": trained,
            "strengthened": self._stats.get("edges_strengthened", 0) - strengthened_before,
            "penalized": self._stats.get("edges_penalized", 0) - strengthened_penalty_before,
            "replay_count": self._stats.get("replay_count", 0),
            "dry_run": dry_run,
            "disagreement_before": self._stats.get("disagreement", 0),
        }


shadow_snn_region = ShadowSNNRegion(save_path=os.path.join(_default_brain_config_dir(), "snn_shadow_network.json"))
snn_region = SNNRegion()


@_graph_serialized_sync
def warm_semantic_domain() -> dict:
    """启动预热语义域学习器（2026-12-29）。

    SemanticDomainLearner 是懒加载的：首次 reason() 里 _has_semantic_domain()
    才构造它 → 读 semantic_domain.json（~570KB）+ _restore_domain_bit_groups()
    （重建缺失的域神经元/位编码组，恢复成功时还会触发一次整网 save）。
    这套同步 IO 落在第一次聊天请求的事件循环线程里，把首轮响应拖长。
    在 lifespan 启动阶段（后台线程）提前做掉，之后首个请求直接命中已缓存实例。

    持 _GRAPH_LOCK 执行：恢复会往 snn.neurons 里加域神经元，不能和推理并发。
    """
    t0 = time.monotonic()
    ok = snn_region._has_semantic_domain()
    ms = (time.monotonic() - t0) * 1000.0
    learner = getattr(snn_region, "_semantic_domain", None)
    domains = 0
    if learner is not None:
        try:
            domains = len(learner._domain_members)
        except Exception:
            pass
    logger.info("semantic_domain_warmup ok=%s domains=%d %.0fms", ok, domains, ms)
    return {"ok": bool(ok), "domains": domains, "ms": round(ms, 1)}


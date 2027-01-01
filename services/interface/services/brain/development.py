"""services/brain/development.py — 发育式 SNN 结构形成（增殖→探索→分化）

用户 2026-11-26 洞察：
- 人脑神经元先增殖再分化，突触由无到有探索
- 当前 SNN 增值分化的骨架未形成（生产网络 40-199 区 160 神经元 0 内部边）
- 单网络自发分簇成脑区，加弱引导信号避免完全乱分化

本模块实现四阶段发育（详见 DEVELOPMENT.md）：

Stage 1  增殖期  : 大量生成未分化神经元（动态区扩容），不接线
Stage 2  突触探索: 突触从无到有，弱随机连接互相试探，STDP/强化收敛
Stage 3  分化期  : 自发分簇成功能脑区（感知/语义/决策）+ 弱引导

设计原则：
1. **不破坏现有 12/12**：发育只作用于动态区（40-199）与预留区，
   固定核心（0-39）完全不动（plasticity_core_freeze 已保护）
2. **弱引导**：标签/概念先验 + 共同激活 + 化学亲和梯度 + 侧向抑制，
   防完全乱分化（非纯随机）
3. **可观测**：阶段/分簇/边数/聚类统计可查（/brain/dev/status）
4. **渐进**：发育速率可调，默认保守（不突然改变网络行为）

v2 修订（2026-11-27）：修复"探索空转/骨架未形成"
- 分功能区配额探索（非全对遍历低 ID 集中）
- 功能链打通：输出区→概念区/核心输出（消除死端）
- 探索边权重重设 0.35-0.55（>keep_weight，骨架稳固）
- 步长演化接入发育（非全 1）

用法：
    dev = DevelopmentDriver(snn)
    dev.proliferate(n=50)            # 增殖
    dev.explore_synapses()           # 突触探索
    dev.differentiate()              # 分化
    dev.status()                     # 发育状态
"""
from __future__ import annotations

import logging
import math
import os
import random
import time
from collections import defaultdict
from typing import Dict, List, Optional, Set, Tuple

from services.brain.snn import NeuronType

logger = logging.getLogger("brain.development")


def _declared_edge_pairs() -> frozenset:
    """声明式配置 `snn_subnets.json` 里显式声明的边 (src, tgt)：步长冻结。

    2027-01-01（logic_bit 中继叠加边）：新声明的 45153→45463 / 45154→45463
    声明 step=1，但端点在概念区、无放电证据 → 被 `_evolve_steps` 按权重分位
    改到 step 5（脉冲 5 拍后才到，中继永远凑不够阈值）。凡在配置 `edges` 里
    声明过的边，step 是手写时序的一部分，一律不参与步长演化。

    2027-01-01（线上事故复盘）：原先走 `load_subnet_config` 做完整 schema 校验，
    一旦配置本身有 schema 错误（如同一条边同时出现在 `edges` 与 `edges_drop`），
    它抛 ValueError → 本函数返回空集 → 冻结集瞬间失效，发育器把 3 条声明边
    从 step 1 改回 5。故改为**直接读原始 JSON**（不做 schema 校验），配置非法
    只影响「应用」，不该影响「冻结」。仅当文件缺失/JSON 不可解析时返回空集。
    """
    try:
        import json as _json
        from services.brain.snn_subnet_config import DEFAULT_FILENAME
        env = (os.environ.get("BRAIN_SNN_SUBNET_CONFIG", "") or "").strip()
        if env:
            path = env
        else:
            d = os.environ.get("BRAIN_CONFIG_DIR", "/app/config_data")
            if not (os.path.isdir(d) or os.path.abspath(d) == "/app/config_data"):
                local = os.path.abspath(os.path.join(
                    os.path.dirname(os.path.dirname(os.path.dirname(
                        os.path.dirname(__file__)))), "data"))
                if os.path.isdir(local):
                    d = local
            path = os.path.join(d, DEFAULT_FILENAME)
        if not os.path.exists(path):
            return frozenset()
        with open(path, "r", encoding="utf-8") as f:
            raw = _json.load(f)
        if not isinstance(raw, dict):
            return frozenset()
        return frozenset(
            (int(e["src"]), int(e["tgt"]))
            for e in (raw.get("edges") or [])
            if isinstance(e, dict) and "src" in e and "tgt" in e
        )
    except Exception:
        return frozenset()


def _declared_subnet_ids() -> frozenset:
    """声明式子网专属区（id_zones.SUBNET_ZONES）覆盖的 nid：发育器不碰。

    这些神经元由 snn_subnets.json 声明创建（时钟环 / latch），拓扑是手写
    时序，随机探索边会破坏它。失败返回空集——宁可不保护也不让发育崩。
    """
    try:
        from services.brain.id_zones import subnet_zone_ids
        return subnet_zone_ids()
    except Exception:
        return frozenset()


def _is_declared_subnet_neuron(x) -> bool:
    """声明式子网成员：neurons[].subnet != "" 或落在专属区（id_zones.SUBNET_ZONES）。

    2027-01-01（§8.20 上线事故）：bind_readout 的 inh_0..3（46205-46208）由
    snn_subnets.json 声明创建，拓扑是手写的（只接收对应 HOLD 位 + 抑制数字槽）。
    发育器把「fire_count==0 的抑制」一律当死抑制重连（_fill_inhibition_gaps
    先 pop 掉全部出边再随机接活跃兴奋 / _dead_inh_pool 复活 / 低活性回收），
    结果声明边被删、生出 12 条 undeclared 边。声明式结构发育器不碰：
    死抑制重连 / 复用 / 回收都先过这个守卫。
    """
    try:
        return bool(getattr(x, "subnet", "")) or \
            int(getattr(x, "id", -1)) in _declared_subnet_ids()
    except Exception:
        return False

# 发育区边界：动态区 40-199（输入槽 40-99 / 输出槽 100-199）
# 概念区 220+ 由 concept_registry 管理，不在发育驱动范围内
_DEV_START = 40
_DEV_INPUT_END = 99
_DEV_OUTPUT_START = 100
_DEV_OUTPUT_END = 199
_DEV_END = 199

# 功能链目标：核心输出神经元（决策输出 32-37）与概念区起点
_CORE_OUTPUTS = (32, 33, 34, 35, 36, 37)   # 决策输出层
_CONCEPT_START = 220                        # 概念区起点
_EXPR_MODE_BASE = 2940                     # 表达模式槽起点（紧邻生产 max_id，非概念区）
_EXPR_MODE_END = _EXPR_MODE_BASE + 3       # 表达模式槽终点（2940-2943）


_TYPE_VAL_CACHE: dict = {}


def _type_val(x) -> str:
    """取神经元类型值（兼容枚举与字符串存储）。

    NeuronType 枚举的 .value 是 'exc'/'inh'；部分路径用字符串存储。

    2026-12-29：原实现每次调用都 hasattr(t, "value") + t.value（枚举走
    DynamicClassAttribute 描述符），发育循环里被调 322 万次 → 3.4s（cProfile）。
    改为按枚举成员缓存结果（成员是单例、可哈希），字符串分支直接返回。
    """
    t = getattr(x, "neuron_type", None)
    if type(t) is str:
        return t
    try:
        return _TYPE_VAL_CACHE[t]
    except (KeyError, TypeError):
        v = t.value if hasattr(t, "value") else t
        try:
            _TYPE_VAL_CACHE[t] = v
        except TypeError:
            pass
        return v


def _is_expression_mode_zone(nid: int) -> bool:
    """表达模式专属区（3000-3003），非概念区、非发育区。"""
    return _EXPR_MODE_BASE <= nid <= _EXPR_MODE_END

# 压力感知增殖扩展区（40-199 满后，向 240+ 增殖，避开专用槽 200-239）
# 专用槽：200/201 连续、202-207 感受、210-215 连续中继、216-221 感受中继、
#         220+ 概念输入、230+ 概念中继。增殖扩展区从 240 起，不冲突。
_EXTENSION_START = 240
_EXTENSION_CAP = 200                        # 扩展区容量（240-439）

# 抑制平衡（增殖时按比例补抑制神经元）
# 目标兴奋:抑制比例。生物脑约 20:1；生产实测 558:1 失衡（28-31 无入边
# 永不放电，实际抑制为 0）。修复：增殖时每 INH_RATIO 个兴奋补 1 个抑制。
_INH_RATIO = 8                              # 每 8 个兴奋补 1 个抑制（成熟皮质目标）
# 发育阶段 → 目标兴奋:抑制比例（动态化，2026-12-18 设计层面）
# 胚胎期广泛增殖、竞争未形成 → 抑制少；成熟期竞争收敛 → 抑制多。
_INH_RATIO_BY_STAGE = {
    "embryo": 20,            # 胚胎期：少抑制，广泛探索
    "proliferating": 12,     # 增殖期：竞争开始，抑制渐增
    "exploring": 10,         # 探索期：突触试探，抑制适中
    "differentiated": 8,     # 分化期：成熟皮质 ~8:1
}
# 发育阶段顺序（不可逆：只前进不回退）
_STAGE_ORDER = ["embryo", "proliferating", "exploring", "differentiated"]
_INH_WEIGHT = -0.3                          # 抑制性出边权重（与核心区一致）
_INH_OUT_CONNECT = 3                        # 每个抑制神经元出边数（连向附近兴奋）
# ── 局部侧抑制回路（2026-12-18 设计层面修复）──
# 背景：新抑制只有出边无入边（生产 331 个抑制 327 个无入边）→ 永不放电 → 零抑制。
# 抑制神经元必须有入边才能被激活放电，放电才抑制下游。侧抑制回路：
#   兴奋簇 → 抑制（入边，w>阈值可激活）→ 同簇兴奋（出边，w<0 抑制）
_INH_IN_CONNECT = 3                         # 每个抑制神经元的入边数（兴奋→抑制）
_INH_IN_WEIGHT = 1.2                        # 入边权重（与核心区 28-31 一致，>阈值 1.0 可激活）
_INH_LOCAL_WINDOW = 1200                    # 局部窗口：ID 距离在此范围内的兴奋才算「同簇」

# ── 抑制分化（设计项第 4 点）──
# 生物脑皮质 GABA 能中间神经元亚型比例（近似）：PV 60% / SST 30% / VIP 10%
# PV（小清蛋白）：快速放电 FS，局部强抑制（step=1, w=-0.3）
# SST（生长抑素）：慢速调制性（step=3, w=-0.2）
# VIP（血管活性肠肽）：去抑制（抑制其他抑制神经元，w=-0.15）
_INH_SUBTYPE_PROPORTION = [
    ("pv", 0.60),    # 快速、强局部抑制
    ("sst", 0.30),   # 慢速、调制性
    ("vip", 0.10),   # 去抑制
]
_INH_SUBTYPE_PARAMS = {
    "pv":  {"step": 1, "weight": -0.30},
    "sst": {"step": 3, "weight": -0.20},
    "vip": {"step": 1, "weight": -0.15},
}

# 发育参数（默认保守，不突然改变行为）
_DEFAULT_PARAMS = {
    "proliferate_size": 20,        # 每轮增殖神经元数
    "max_proliferate": 200,        # 基础增殖上限（动态区容量，压力可突破）
    "pressure_boost_max": 100,     # 压力感知增殖最大额外神经元（基础+压力×boost）
    "pressure_boost_rate": 0.6,    # 压力→额外增殖的转换率（压力>0.5 才启用）
    # v2: 探索边权重提升到 0.35-0.55（> keep_weight=0.20），骨架稳固，停止空转
    "explore_weight_min": 0.35,    # 探索连接初始权重下限
    "explore_weight_max": 0.55,    # 探索连接初始权重上限
    "explore_step": 1,             # 探索连接初始步长（演化会调）
    "explore_prob": 0.08,          # 探索连接概率（每对神经元）
    "keep_weight": 0.20,           # 突触保留阈值（STDP 后 < 此值剪除）
    "cluster_hop": 3,              # 分簇 BFS 跳数
    "weak_guide": 0.3,             # 弱引导强度（0=纯随机, 1=强先验引导）
    "lateral_inhibition": 0.15,    # 侧向抑制强度
    "_activity_refill_threshold": 0.5,  # 感知驱动：活动度超过此值视为过兴奋，补抑制
    "synapse_prune_every": 50,     # 突触修剪间隔（时间步）
    "min_cluster_size": 4,         # 最小功能簇大小
    "max_dev_edges": 120,          # 发育区最大内部边（防过度生长，667 边前科）
    "prune_ratio": 0.35,           # 每轮修剪最弱边的比例（收敛）
    # v2: 分功能区探索配额（每轮每功能区最大新边）
    "zone_quota": 12,              # 每功能区每轮探索配额
    # v2: 步长演化参数（发育路径）
    "step_evolve_enabled": True,   # 发育边是否演化步长
    "step_evolve_rate": 0.05,      # 步长演化速率（每轮）
    "step_evolve_cooldown": 50,    # 同一边两次演化最小间隔
    "step_min": 1,
    "step_max": 8,
    # v2: 输出链打通参数
    "ensure_output_chain": True,   # 确保输出区→核心输出/概念区连通
    # v3（2026-12-30）: 培育直线链 —— 发育器主动长链（区别于「征用」修补）
    "cultivate_enabled": True,
    "cultivate_max_chains": 3,       # 同时培育的链数上限
    "cultivate_hops_min": 3,         # 链长（节）下限
    "cultivate_hops_max": 8,         # 链长（节）上限
    "cultivate_goal_prob": 0.5,      # 带目标（随机输出神经元）生长的比例
    "cultivate_relay_weight": 1.2,   # 中继边权重（> 阈值 0.6，单脉冲必过）
    "cultivate_relay_threshold": 0.6,  # 中继阈值（原 1.0，降阈使链能传导）
    "cultivate_goal_weight": 0.9,    # 收尾边权重（亚阈值：单发不触发决策，靠空间求和）
    "cultivate_probation_ticks": 3,  # 验收观察窗（发育轮次）
    "cultivate_step_max": 6,         # 单边步长上限
    # SOM 自组织映射（Kohonen 竞争学习，事前组织）
    "som_enabled": True,           # 分化期用 SOM 组织拓扑
    "som_lr": 0.05,                # 学习率（更新步长）
    "som_neighborhood": 2,         # 邻域半径（拓扑距离内更新）
    "som_sigma": 1.0,              # 邻域衰减 sigma（高斯核）
    "som_epochs": 3,               # 每轮 SOM 迭代次数
    "som_min_neurons": 8,          # 至少这么多神经元才启用 SOM
}


# ── 硬件算力感知（方案 B：max_proliferate 动态绑定设备算力）────
# 用户 2026-12-09：max_proliferate 不写死，绑定设备算力上限百分比（默认 70%，用户可控）。
# 设计：神经元数 = 算力预算 ÷ 每神经元成本，而非固定常量。
# 锚点：8 核 / 8GB → 200 神经元（当前默认值），成本参数由此校准。
_HW_BASELINE_CPU_CORES = 8.0
_HW_BASELINE_MEM_MB = 8192.0
_HW_BASELINE_MAX_PROLIFERATE = 200.0
_HW_MIN_MAX_PROLIFERATE = 40          # 下限（核心不动，但动态区至少留出空间）
_HW_DETECT_MIN_INTERVAL = 60.0        # 硬件探测最小间隔（秒，防每 tick 重读 /proc）
_HW_CPU_WEIGHT = 0.5                  # CPU 在算力预算中的权重
_HW_MEM_WEIGHT = 0.5                 # 内存权重

# ── 死抑制复用（2026-12-26，P1：给 output 区增殖加边界）────
# 生产实测：42522 神经元里 output 区(7000+) 35522 个，其中抑制 3524 个，
# 1968 个从未放电（fire_count==0）。但每个发育周期仍按 max_id+1 新建
# 20 个抑制 → ID 落在 output 区 → output 区无界膨胀（2h +823）。
# 根因不是"需要更多抑制"，是"死抑制从不被复用"：
#   _refill_inhibitory / _fill_inhibition_gaps 都 `max_id + 1` 分配，
#   从不看已有死抑制。于是每周期 +24 神经元，全是死抑制。
# 修复：优先复用死抑制（复活），死抑制池耗尽才新建；且新建受
# _INH_NEW_ID_CAP 限制，避免再次无界膨胀。
_DEAD_INH_REUSE = True                # 死抑制复用开关（False 回到旧行为）
_DEAD_INH_RECONNECT_BUDGET = 50       # 每周期重连死抑制的上限（防 O(N²) 卡死）
_DEAD_INH_CACHE_TTL = 30.0            # 死抑制池缓存有效期（秒）
_INH_NEW_ID_CAP = 200                 # 死抑制池空时，每周期新建抑制的上限

# ── 死抑制修复的删边策略（2026-12-26）────────────────────────────
# 旧行为：零放电抑制（fire_count==0）即使已有入边也先 disconnect 全部
# 入边+出边，再由 _connect_inhibitory_outputs 重建。生产实测每次加载
# SNNRegion 删 11568 条边（58841→58505）。
#
# 诊断结论（生产快照 42782 神经元 / 58841 边，2026-12-26）：
#   - 1872 个死抑制全部有入边（in-degree 3~9），删边数 11568
#     = 入边 5950 + 出边 5618。
#   - 删后重建 11232 条，**与原边重合 0 条**（0.0%）：重建的 3 个源
#     按 fire_count 重新挑选，与旧源不同。所以「删」不是清理冗余，
#     是**替换**：旧通路被真正丢弃，网络拓扑单向改变。
#   - 被删入边源 fire_count：max=643 mean=94，其中 2649 条源 fc>100、
#     3042 条 11-100 → 96% 来自**有活动**的兴奋，不是死通路。
#   - EWC 保护：被删边 `_ewc_importance` 命中 0 条，edge.ewc>=0.5 命中
#     0 条（死抑制区在 7740+，EWC 表只覆盖 0-2000 区），故当时未违约；
#     但函数本身**无 EWC 检查**，一旦高保护区出现死抑制就会违约。
#   - 幂等性：同一网络第二次调用边数不变、边集不变（jaccard=1.0），
#     因为重建后 in_edges 非空且 fire_count 仍为 0 → 第三次再删再建，
#     结果收敛。所以**漂移是一次性的**，但每次「加载快照」都会重放一次。
#
# 修法：默认只加不删（BRAIN_DORMANT_INH_PRUNE=0）。保留旧入边，
# 额外由 _connect_inhibitory_outputs 补边——connect 对已存在的 (src,tgt)
# 是覆盖更新，所以不会产生重复边，且原有的非 -1.2/-0.3 权重边被保留。
# 旧行为需显式 BRAIN_DORMANT_INH_PRUNE=1 开启。
_DORMANT_INH_PRUNE = os.environ.get("BRAIN_DORMANT_INH_PRUNE", "0") == "1"
# EWC 保护阈值：_ewc_importance / conn.ewc >= 此值的边永不被删
_DORMANT_INH_EWC_GUARD = 0.5


def detect_hardware() -> Dict:
    """探测宿主机/容器当前算力资源。

    只读 /proc 与 os.cpu_count，无外部依赖（psutil 可能未装）。
    容器内看不到宿主机全部内存时，用容器可见上限（更真实反映可用算力）。

    返回:
        {"cpu_cores", "mem_available_mb", "load_avg"}
    """
    info: Dict = {"cpu_cores": os.cpu_count() or 1, "mem_available_mb": 0.0,
                  "load_avg": 0.0}
    # 1) CPU 核数
    try:
        ncpu = os.cpu_count()
        if ncpu:
            info["cpu_cores"] = ncpu
    except Exception:
        pass
    # 2) 内存基准（稳定，避免 MemAvailable 瞬时波动导致上限剧烈跳动）
    #    优先 cgroup 限制（容器配额），无限制则用 MemTotal（宿主机共享，稳定）。
    #    不用 MemAvailable——它是瞬时值（随负载波动），会破坏算力绑定的稳定性。
    try:
        mem_total_kb = 0.0
        # 2a) cgroup 内存上限（容器配额，稳定）
        cgroup_limit = None
        for cg in ("/sys/fs/cgroup/memory.max",
                   "/sys/fs/cgroup/memory/memory.limit_in_bytes"):
            try:
                with open(cg, "r") as f:
                    v = f.read().strip()
                if v.isdigit() and int(v) > 0:
                    cgroup_limit = int(v)
                    break
            except Exception:
                pass
        # 2b) MemTotal（宿主机共享，稳定）
        with open("/proc/meminfo", "r") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    mem_total_kb = int(line.split()[1])
                    break
        # 有 cgroup 限制（且合理）用限制，否则用 MemTotal
        if cgroup_limit and 0 < cgroup_limit < 1 << 60:  # <1PB 合理
            info["mem_available_mb"] = cgroup_limit / 1024.0 / 1024.0
        else:
            info["mem_available_mb"] = mem_total_kb / 1024.0
    except Exception:
        pass
    # 3) 系统负载（loadavg 1 分钟值，归一化到每核）
    try:
        with open("/proc/loadavg", "r") as f:
            info["load_avg"] = float(f.read().split()[0])
    except Exception:
        pass
    return info


def compute_max_proliferate(hw: Dict, cpu_ratio: float = 0.7,
                           mem_ratio: float = 0.7) -> int:
    """硬件算力 → 神经元增殖上限映射。

    算力预算 = (CPU 可用核 × cpu_ratio + 内存基准 × mem_ratio) 校准到基线，
    再乘负载因子（负载高→收缩，算力真紧张；负载低→放宽）。
    默认 cpu_ratio/mem_ratio=0.7 —— 70% 设备算力供 SNN，30% 留给他用（系统/其他服务）。
    用户可通过 BRAIN_SNN_HW_CPU_RATIO / BRAIN_SNN_HW_MEM_RATIO 覆盖（用户可控）。

    Args:
        hw: detect_hardware() 的结果（cpu_cores / mem_available_mb 稳定基准 / load_avg）
        cpu_ratio: CPU 算力分配比例 0~1（默认 0.7）
        mem_ratio: 内存分配比例 0~1（默认 0.7）

    返回:
        max_proliferate 上限（≥ _HW_MIN_MAX_PROLIFERATE，取整到 10 的倍数）
    """
    cpu_cores = float(hw.get("cpu_cores") or 1)
    mem_mb = float(hw.get("mem_available_mb") or _HW_BASELINE_MEM_MB)
    load = float(hw.get("load_avg") or 0.0)
    # 归一化比例到 0~1（防超配/欠配）
    cpu_r = max(0.0, min(1.0, float(cpu_ratio)))
    mem_r = max(0.0, min(1.0, float(mem_ratio)))
    # CPU 预算：可用核数 / 基线核数 × 分配比例
    cpu_budget = (cpu_cores / _HW_BASELINE_CPU_CORES) * cpu_r
    # 内存预算：可用基准 / 基线基准 × 分配比例
    mem_budget = (mem_mb / _HW_BASELINE_MEM_MB) * mem_r
    # 取两者中较小者（短板约束），乘以基线上限
    scale = min(cpu_budget, mem_budget)
    # 负载因子：load/核 >1 表示算力紧张，收缩上限（最低 0.5 倍，平滑不过度）
    # load=0 → 1.0，load=核数 → 0.5（半收缩），load=2×核数 → 0.5（下限钳制）
    load_ratio = load / cpu_cores if cpu_cores > 0 else 0.0
    load_factor = max(0.5, 1.0 - 0.5 * min(1.0, load_ratio))
    cap = _HW_BASELINE_MAX_PROLIFERATE * scale * load_factor
    # 下限保护（核心不动，但动态区至少留出空间）+ 取整到 10
    cap = max(_HW_MIN_MAX_PROLIFERATE, cap)
    return int(cap // 10 * 10)


def nearest_neighbor_lags(src_hist: List, tgt_hist: List) -> List[int]:
    """最近邻配对传播时延（v4，2026-12-14「step=4 集中」修复）。

    对 src 的每次放电时间戳 st，找 tgt 在 st **之后最近的一次**放电时间 tt，
    差值 d = tt - st 即一次传播时延证据。返回所有有效 d。

    为什么不用 src_hist × tgt_hist 全笛卡尔积（v3 旧判据）：
    两个独立活跃的神经元各自产生均匀时间戳，任意配对的差值中位数必然聚在
    时间窗中值附近，不携带因果时延信息——生产实测因此坍缩成
    {4: 5419, 5: 5391} 对称双峰。最近邻配对只取「紧跟其后」的传播事件，
    才是真正的因果时延，分布随之拉开。

    复杂度：src_hist 每次 bisect tgt_hist，O(|src| log |tgt|)。
    """
    import bisect
    lags: List[int] = []
    if not src_hist or not tgt_hist:
        return lags
    for st in src_hist:
        i = bisect.bisect_right(tgt_hist, st)
        if i < len(tgt_hist):
            d = tgt_hist[i] - st
            if d > 0:
                lags.append(d)
    return lags


def all_pair_lags(src_hist: List, tgt_hist: List) -> List[int]:
    """全配对传播时延（v3 旧判据，保留供对照测试/回归对比）。

    已知缺陷：独立活跃神经元上产生窗口中值附近的伪相关双峰。
    保留此函数仅为验证 v4 修复有效性（见 test_step_lag_pairing.py）。
    """
    return [tt - st for st in src_hist for tt in tgt_hist if 0 < tt - st]


def _percentile(value: float, sorted_vals: List[float]) -> float:
    """value 在已排序集合中的百分位（ties 取中位，全同值 → 0.5）。"""
    import bisect
    n = len(sorted_vals)
    if n == 0:
        return 0.5
    less = bisect.bisect_left(sorted_vals, value)
    upper = bisect.bisect_right(sorted_vals, value)
    eq = upper - less
    return (less + eq * 0.5) / n


def relative_step_map(items: List, min_lag: int = 1, max_lag: int = 6,
                      inverse: bool = False) -> Dict:
    """相对快慢分位 → 目标步长（v5「step=4 集中」修复核心）。

    为什么用分位而不是绝对时延/权重：
    生产所有传播时延本身集中在 4-5 步，绝对判据把全网 step 压成
    {4: 5434, 5: 5409} 对称双峰；更糟的是 step 反哺放电时序，形成
    「step 大→传播慢→时延大→step 更大」的自证锁定。快慢是**相对**量：
    这条边比别的边快还是慢，只有相对位置才携带信息。

    映射方式：按 (value, 稳定出现序) 排序取全局秩，fraction = k/(n-1)，
    step = round(min_lag + fraction * span)。这样
      - 端点精确命中（最小值→min_lag、最大值→max_lag），分布铺满量程；
      - 同值 ties 在排序后相邻，自然在其秩区间内均匀铺开（否则生产
        {4: 5419, 5: 5409} 这类 ties 双峰分位后仍聚成双峰，修复失效）。

    Args:
        items: [(key, value)]，value 是时延（越小越快）或权重（越大越强）。
        min_lag / max_lag: 目标步长范围。
        inverse: False=默认（value 小 → step 小，用于时延）；
                True（value 大 → step 小，用于权重：权重强=路径快）。

    复杂度 O(n log n)。
    """
    if not items:
        return {}
    n = len(items)
    span = max(0.0, float(max_lag) - float(min_lag))
    if n == 1:
        k, v = items[0]
        q = 0.5
        if inverse:
            q = 1.0 - q
        return {k: int(round(min_lag + q * span))}
    order = sorted(range(n), key=lambda i: (items[i][1], i))
    out: Dict = {}
    for rank, idx in enumerate(order):
        key, _v = items[idx]
        q = rank / (n - 1)
        if inverse:
            q = 1.0 - q
        out[key] = int(round(min_lag + q * span))
    return out


class DevelopmentDriver:
    """发育式结构形成驱动器。

    包装 SNN，提供增殖/突触探索/分化/修剪的发育操作。
    不替换现有推理，只在结构层生长。
    """

    def __init__(self, snn, params: Optional[Dict] = None):
        self.snn = snn
        self.p = dict(_DEFAULT_PARAMS)
        if params:
            self.p.update(params)
        # 硬件算力绑定状态（方案 B）
        self._hw_last_detect = 0.0
        self._hw_info: Dict = {}
        self._hw_cap = 0          # 当前生效的算力上限（0=未探测）
        self._hw_ratio_cpu = float(
            os.environ.get("BRAIN_SNN_HW_CPU_RATIO", "0.7"))
        self._hw_ratio_mem = float(
            os.environ.get("BRAIN_SNN_HW_MEM_RATIO", "0.7"))
        self.stage = "embryo"        # embryo / proliferating / exploring / differentiated
        self.stage_history: List[str] = []
        self._stats = {
            "proliferated": 0,
            "explored_edges": 0,
            "pruned_edges": 0,
            "clusters": [],
            "guide_signals": 0,
            # v2 统计
            "zone_explored": {"input": 0, "output": 0, "concept": 0},
            "output_chain_edges": 0,
            "step_evolve_events": 0,
            "cultivated_edges": 0,
        }
        self._last_proliferate_time = 0
        self._step_change_time: Dict[Tuple[int, int], int] = {}
        # v3（2026-12-30）: 培育直线链状态
        self._chains: Dict[int, Dict] = {}      # cid -> 正在长/验收中的链
        self._chain_seq = 0
        self._chain_history: List[Dict] = []    # 最近 matured/released 的链（可观测）
        self._chain_stats = {"started": 0, "edges": 0, "matured": 0, "released": 0}
        self._free_relay_cache: Optional[List[int]] = None
        # 抑制摊销配额：跨调用计数已处理的兴奋位点，每满 _INH_RATIO 补 1 抑制。
        # 不依赖单次调用内下标（小批量增殖 idx<8 时旧逻辑恒不补抑制，
        # 导致生产 4290 扩展区神经元 0 抑制的失衡）。重启时从实际 exc/inh 重建。
        self._inh_debt = 0.0
        self._rebuild_inh_debt()
        # v2 修复：显式跟踪已增殖神经元 ID（不依赖 neuron_type 判断，
        # 因为 add_neuron 填充的中间神经元默认 EXCITATORY，会污染计数）
        self._proliferated_ids: Set[int] = set()
        # 回填容量预算：从网络实际物理节点数重建 _stats["proliferated"]
        # （_stats 不持久化，重启后归零；必须诚实反映物理节点数，
        #   否则 proliferated=0 < effective_max → 每次重启都重新增殖到上限）
        self._backfill_capacity()
        # 从网络实际发育进度推断 stage（重启后 stage 不重置回 embryo）。
        # 生产网络 4290 扩展区神经元却 stage=embryo → 抑制配额误用 20:1
        # （胚胎宽比），与实际成熟网络不符。用物理结构推断。
        self._infer_stage_from_network()
        # stage 推断后重算抑制配额（_inh_debt 依赖 _inh_ratio()，
        # 而 ratio 依赖 stage；上面那次 _rebuild_inh_debt 用的是
        # 默认 embryo 的 20:1，推断后须重算）。
        self._rebuild_inh_debt()
        # 死抑制修复：已有无入边的抑制神经元接入边（幂等）。
        # 生产 331 个动态区抑制中 327 个无入边 → 永不放电 → 零抑制。
        # 修复后这些抑制能被激活并抑制下游（真实生效而非数字好看）。
        self._repair_dormant_inhibitory()

    def _infer_stage_from_network(self) -> None:
        """从网络实际发育进度推断 stage（重启后不重置回 embryo）。

        生产网络 stage 停在 embryo 的原因：`stage` 不持久化，`__init__`
        每次重置为 embryo；而生产增殖已耗尽额度（走 _refill_inhibitory
        不推进 stage），故永远停在 embryo。这导致 _inh_ratio() 误用
        胚胎宽比（20:1），与实际成熟网络（4290 神经元）不符。

        推断规则：
            有扩展区神经元（>=240）→ differentiated（已大量发育）
            有动态区增殖（40-199）→ proliferating（发育中）
            否则 → embryo（未发育）
        """
        n = self.snn.num_neurons
        has_extension = any(
            nid < n for nid in range(_EXTENSION_START,
                                     _EXTENSION_START + _EXTENSION_CAP))
        has_dynamic = any(
            nid < n for nid in range(_DEV_START, _DEV_END + 1))
        if has_extension:
            self.stage = "differentiated"
            self.stage_history = ["embryo", "proliferating", "exploring",
                                  "differentiated"]
        elif has_dynamic:
            self.stage = "proliferating"
            self.stage_history = ["embryo", "proliferating"]
        else:
            self.stage = "embryo"
            self.stage_history = ["embryo"]

    def _repair_dormant_inhibitory(self) -> int:
        """给已有无入边/零放电的抑制神经元接侧抑制回路（幂等）。

        根因五：新抑制只接出边无入边 → 永不放电 → 零抑制。
        生产实测 331 个动态区/扩展区抑制中 327 个无入边。
        此方法在加载/初始化时修复历史遗留的死抑制。

        方案 A（2026-12-22）扩展：不只修无入边的抑制，还重连
        **零放电死抑制**（fire_count==0 且入边源无活动）到高活动兴奋。
        诊断证明 854/858 抑制扎堆尾部且 100% 零放电——入边来自尾部
        无活动兴奋，形成自我封闭孤岛。重连到高活动兴奋才能激活。

        2026-12-26 修订：**默认只加不删**（`_DORMANT_INH_PRUNE` 默认 False）。
        旧实现先 disconnect 全部入边+出边再重建，实测每次加载删 11568 条、
        重建 11232 条、与原边重合 0 条——这不是「清理冗余」，是**单向替换**
        已学到的通路（96% 的被删入边源有活动，fire_count 最高 643），
        且让每次加载后的网络边集与文件不一致（离线测量不可复现）。
        只加不删下 `connect` 对已存在的 (src,tgt) 是覆盖更新，不会产生重复边，
        原有权重边（如 ±1.8 WTA）保留，抑制照样能拿到能激活的入边。
        旧行为需显式 BRAIN_DORMANT_INH_PRUNE=1 开启。

        策略：每个无入边/零放电抑制，从高活动兴奋接侧抑制回路
        （入边 w=_INH_IN_WEIGHT 能激活，出边抑制下游）。
        幂等：已有入边且源有活动的不动；fire_count>0 的保留。

        Returns:
            修复的抑制神经元数
        """
        repaired = 0
        # 开关可在运行期通过环境变量覆盖（测试用 monkeypatch 改模块常量亦可）
        prune = _DORMANT_INH_PRUNE
        for x in list(self.snn.neurons):
            nt = getattr(x, "neuron_type", None)
            tv = nt.value if hasattr(nt, "value") else nt
            if tv not in ("inh", "INHIBITORY"):
                continue
            if x.id < 40:
                continue  # 核心区抑制已由 _ensure_inhibitory_connected 处理
            # 2027-01-01（§8.20 整合结构）：声明式子网的抑制神经元拓扑是手写的
            # （bind_readout 的 inh_0..3 只接收对应 HOLD 位 + 抑制数字槽），
            # 发育器不得把它当「休眠抑制」自动接入/接出——混入无关兴奋输入会
            # 让 0 位抑制误触发、把数字槽压灭。与 _pick_inh_targets 的
            # 「声明式子网专属区不当靶点」同一原则：声明式结构发育器不碰。
            if _is_declared_subnet_neuron(x):
                continue
            # 方案 A：零放电死抑制（fire_count==0）即使有入边也重连
            is_dead = getattr(x, "fire_count", 0) == 0
            if self.snn.in_edges.get(x.id) and not is_dead:
                continue  # 已有入边且历史放过电，非死抑制，保留
            # 先断开旧连接（若死抑制且已有入边，重连到高活动兴奋）
            # 只加不删模式（默认）跳过此段：保留旧边，由 _connect_inhibitory_outputs
            # 叠加新边；connect 覆盖同名边，不产生重复。
            if prune and is_dead and self.snn.in_edges.get(x.id):
                for src in list(self.snn.in_edges[x.id].keys()):
                    if self._edge_is_ewc_protected(src, x.id):
                        continue  # EWC 高保护边永不被删
                    self.snn.disconnect(src, x.id)
                for tgt in list(self.snn.out_edges.get(x.id, {}).keys()):
                    if self._edge_is_ewc_protected(x.id, tgt):
                        continue  # EWC 高保护边永不被删
                    self.snn.disconnect(x.id, tgt)
            # 修复：接侧抑制回路（含入边+出边），A2 活动度加权
            self._connect_inhibitory_outputs(x.id)
            if self.snn.in_edges.get(x.id):
                repaired += 1
        if repaired:
            logger.info(
                f"development: repaired {repaired} dormant inhibitory neurons "
                f"(added inhibitory inputs for activation, prune={prune})")
        return repaired

    def _edge_is_ewc_protected(self, src: int, tgt: int) -> bool:
        """该边是否受 EWC 高保护（永不可删）。

        双来源取最大：突触字段 `conn.ewc`（移植突触默认高值）与
        外部 EWC 表 `_ewc_importance`（训练中累积的重要性）。
        任一 >= _DORMANT_INH_EWC_GUARD 即视为受保护。
        """
        conn = self.snn.out_edges.get(src, {}).get(tgt)
        edge_ewc = float(getattr(conn, "ewc", 0.0)) if conn is not None else 0.0
        tbl_ewc = float(self.snn._ewc_importance.get((src, tgt), 0.0))
        return max(edge_ewc, tbl_ewc) >= _DORMANT_INH_EWC_GUARD

    def _network_activity(self) -> float:
        """网络近期活动度（感知驱动，0~1）。

        聚合所有神经元 `_fire_history` 在活动窗口内的放电，
        归一化到 0~1（每节点窗口内平均放电次数 / 窗口大小）。
        复用 `_region_activity` 范式，但覆盖全网络（非单簇）。

        Returns:
            0.0（完全静默）~ 1.0（窗口内每节点都高频率放电）
        """
        snn = self.snn
        window = getattr(snn, "homeostatic_activity_window", None) or 20
        t = getattr(snn, "time", 0)
        hist = getattr(snn, "_fire_history", None)
        if not hist or not snn.neurons:
            return 0.0
        total_fires = 0
        active_neurons = 0
        for x in snn.neurons:
            if x.id < _DEV_START:
                continue  # 核心区不计入（结构固定，活动稳态看发育区）
            h = hist.get(x.id, [])
            cnt = sum(1 for ft in h if ft >= t - window)
            total_fires += cnt
            if cnt > 0:
                active_neurons += 1
        if active_neurons == 0:
            return 0.0
        avg = total_fires / max(1, active_neurons)
        return min(1.0, avg / max(1, window))

    def _refill_inhibitory(self, budget: int, time: int = 0) -> int:
        """欠抑制时独立补抑制神经元（不占增殖额度）。

        背景：增殖额度（proliferated >= effective_max）耗尽后，
        普通增殖 remaining<=0 直接 return，但网络仍可能严重欠抑制
        （生产实测 exc=2682/inh=4，目标 8:1 需 335 抑制，缺 331）。
        抑制补种是修复失衡而非扩容，不应被额度卡死。

        感知驱动（设计项第 3 点，双通道）：
        - 结构通道（保底）：_inh_debt >= 1.0（比例失衡）→ 必补，
          不受活动门控（结构安全优先）。
        - 活动通道（感知）：比例达标但网络过兴奋 → 额外补。
          过兴奋判据：_network_activity() > _activity_refill_threshold。
          活动低 + 达标 → 不补（无谓膨胀）。

        新抑制神经元分配到扩展区之后的空闲 ID（不复用已用 ID，
        避免污染专用槽），并接抑制性出边连向附近兴奋神经元。
        返回实际补充的抑制神经元数。

        2026-12-26 P1：改为**优先复用死抑制**（fire_count==0 的抑制
        重新接回路），池空才新建。生产实测 output 区 1968 个死抑制
        无人复用，而每周期仍新建 20 个 → 2h +823 无界膨胀。
        """
        activity = self._network_activity()
        # 双通道：结构欠抑制（保底）或 过兴奋（感知）才补
        structural_gap = self._inh_debt >= 1.0
        overexcited = activity > self.p.get("_activity_refill_threshold", 0.5)
        if not structural_gap and not overexcited:
            return 0
        created = 0
        new_created = 0
        # 从已有最大 ID 之后分配新 ID（避开专用槽与已用区）
        max_id = max((x.id for x in self.snn.neurons), default=0)
        for _ in range(budget):
            # P1：优先复用死抑制（不新建神经元，不扩大 output 区）
            nid, reused = self._next_inh_id(created_so_far=new_created)
            if nid is None:
                break
            if reused:
                connected = self._revive_dead_inh(nid)
                if connected == 0:
                    continue
            else:
                self.snn.add_neuron(nid, NeuronType.INHIBITORY, threshold=1.0,
                                    inh_subtype=self._pick_inh_subtype())
                self.snn._recycled.discard(nid)
                self._proliferated_ids.add(nid)
                self._connect_inhibitory_outputs(nid)
                new_created += 1
            created += 1
            self._inh_debt = 0.0
            # 补了 1 个抑制后，若仍欠抑制（debt 重建需重算），
            # 用实际 exc/inh 重算，决定是否继续补
            self._rebuild_inh_debt()
            if self._inh_debt < 1.0:
                break
        if created:
            self._set_stage("differentiated")
            logger.info(
                f"development: refilled {created} inhibitory neurons "
                f"(reused {created - new_created} dead, new {new_created}, "
                f"independent of proliferation quota)")
        return created

    def _fill_inhibition_gaps(self, target_ratio: Optional[int] = None) -> dict:
        """按分区补齐抑制缺口（ZZCC8 抑制补齐，2026-12-23）。

        生产实测（17280 神经元）：全网 exc=15918/inh=1362（11.7:1），
        目标 8:1，缺 627 抑制。分区分布严重失衡：
        - 核心+概念(0-199): exc=196/inh=4（49:1）——业务决策区几乎无抑制
        - 兴奋体(200-4999): exc=4800/inh=0（无穷大）——完全裸奔
        - V1(5000-9999): exc=4090/inh=910（4.5:1）——已达标
        - 输出/动态(10000+): exc=6832/inh=448（15.2:1）——欠抑制

        与 _refill_inhibitory 的区别：后者受活动度门控 + 每次只补 1 个
        （budget 循环内 break），且只按全局 ratio 不分区；本方法是
        一次性按分区补齐（结构安全优先，不受活动门控），并重连死抑制
        （从未放电的抑制重新接入活跃兴奋，修复 72% 死抑制）。

        Args:
            target_ratio: 目标兴奋:抑制比例（默认当前 _inh_ratio()）

        Returns:
            {"created": n, "repaired": m, "zones": {...}, "ratio": r}
        """
        ratio = target_ratio or self._inh_ratio()
        # 分区定义（lo, hi, 名称）
        # 注意：概念区(40-199)/兴奋体(200-4999) ID 槽已完全占满（无空闲槽），
        # 新抑制只能放尾部；但功能归属由连接拓扑决定，不靠 ID。
        # 因此缺口按「出边目标落在本区」的抑制来计数（拓扑归属），
        # 而非抑制神经元自身 ID。
        zones = [
            (40, 199, "concept"),     # 概念区（业务概念，0 抑制）
            (200, 4999, "body"),      # 兴奋体（4800 兴奋 0 抑制）
            # V2 空间概念层（6000-6051，ZZCC9 2026-12-24）：
            # 注意：V2 概念层严格是 _V2_BASE(6000)+_V2_N(52)=6000-6051，
            # 6052-6999 是发育增殖游离区（入边几乎为空，非 V2 链路），
            # 不应纳入 V2 抑制补齐。V2 概念层生产仅 3/52 活跃（亚活跃），
            # 泛激活其实是游离增殖区（6052-6999）的假象。
            (6000, 6051, "v2"),
            # 输出区(10000+) 不含在补齐范围：输出神经元需自由放电报告决策，
            # 加新抑制会压制决策输出。输出区抑制仅通过死抑制重连修复。
        ]
        # 输出/动态区：只重连死抑制，不加新抑制
        _OUTPUT_ZONE = (10000, 999999)
        result = {"created": 0, "repaired": 0, "zones": {}, "ratio": ratio}

        # ── 0. 拓扑归属的抑制计数：抑制神经元按「入边源主区」归类 ──
        # 入边是兴奋→抑制（由 _pick_inh_targets zone 选），全部落在缺口区；
        # 出边对 VIP（去抑制）连其他抑制，不反映功能区归属。
        def _inh_zone_of(nid: int, in_edge_srcs: dict) -> Optional[str]:
            """抑制神经元的功能归属区（按入边源的主区）。"""
            srcs = in_edge_srcs.get(nid, [])
            if not srcs:
                return None
            for lo, hi, zname in zones:
                cnt = sum(1 for s in srcs if lo <= s <= hi)
                if cnt >= max(1, len(srcs) // 2):
                    return zname
            return None

        # 按拓扑归属统计各区抑制数
        # 构建入边索引（避免每神经元扫全部 out_edges，O(N×E) 太慢）
        in_edge_srcs = defaultdict(list)
        for s in self.snn.out_edges:
            for t in self.snn.out_edges[s]:
                in_edge_srcs[t].append(s)
        inh_by_zone = defaultdict(int)
        for n in self.snn.neurons:
            if getattr(n.neuron_type, "value", None) == "inh":
                z = _inh_zone_of(n.id, in_edge_srcs)
                if z:
                    inh_by_zone[z] += 1

        # ── 1. 重连死抑制（从未放电的抑制重新接入活跃兴奋）──
        # 生产输出区 448 抑制中 321 个零放电（72%）——从未放电的死抑制。
        # 它们不是没价值，是没入边驱动（或入边连的是死兴奋）。
        # 重新用 _pick_inh_targets 连到高活动兴奋，使其真正参与调控。
        #
        # 2026-12-26 P1：加预算上限。生产 2007 个死抑制全量重连一次要
        # 157s（cProfile：_pick_inh_targets 2060 次 157s，每次 O(N) 扫
        # 全部神经元），每周期必跑 → 发育周期被这一个循环卡死。
        # 限 _DEAD_INH_RECONNECT_BUDGET，按注册时间轮转覆盖。
        dead_repaired = 0
        _dead_cands = [
            n for n in self.snn.neurons
            if getattr(n.neuron_type, "value", None) == "inh"
            and n.fire_count == 0
            # 2027-01-01（§8.20 上线事故）：声明式子网（bind_readout 的 inh_0..3
            # 等）不是死抑制——拓扑是手写的，重连会先 pop 掉声明出边再乱接。
            and not _is_declared_subnet_neuron(n)
        ]
        _dead_cands.sort(
            key=lambda n: getattr(self.snn, "_registered_at", {}).get(n.id, 0))
        for n in _dead_cands[:_DEAD_INH_RECONNECT_BUDGET]:
            # 断开旧出边（若有），重连
            old = list(self.snn.out_edges.get(n.id, {}).keys())
            for tgt in old:
                self.snn.out_edges[n.id].pop(tgt, None)
            self._connect_inhibitory_outputs(n.id)
            dead_repaired += 1
        result["repaired"] = dead_repaired
        result["dead_candidates"] = len(_dead_cands)
        if dead_repaired:
            logger.info(
                f"development: repaired {dead_repaired}/{len(_dead_cands)} "
                f"dead inhibitory neurons (reconnected to active excitatory)")

        # ── 2. 分区补齐抑制 ──
        created_total = 0
        for lo, hi, zname in zones:
            exc_z = sum(1 for n in self.snn.neurons
                        if lo <= n.id <= hi
                        and getattr(n.neuron_type, "value", None) != "inh")
            inh_z = inh_by_zone.get(zname, 0)
            target_inh = exc_z // max(1, ratio)
            deficit = max(0, target_inh - inh_z)
            if deficit <= 0:
                result["zones"][zname] = {"exc": exc_z, "inh": inh_z,
                                          "deficit": 0}
                continue
            # 本区补齐（新抑制分配在尾部，但连接限定到本区兴奋，
            # 保证抑制真正参与本区调控而非连到全局活动度最高处）
            # 2026-12-26 P1：优先复用本区死抑制，池空才新建。
            # 注意 enforce_cap=False：这里是「修缺口」，必须一次补齐
            # （生产 body 区缺口可达 600 > _INH_NEW_ID_CAP=200）。
            # 若在此截断，第二次调用仍有剩余缺口 → 幂等破坏
            # （实测 test_idempotent_when_satisfied created=200）。
            # 无界膨胀的防护不靠这个 cap，靠「先复用死抑制」
            # （生产 2007 个死抑制，够补很久）。
            zone_created = 0
            zone_new = 0
            for _ in range(deficit):
                nid, reused = self._next_inh_id(created_so_far=zone_new,
                                                zone=(lo, hi),
                                                enforce_cap=False)
                if nid is None:
                    break
                if reused:
                    if self._revive_dead_inh(nid, zone=(lo, hi)) == 0:
                        continue
                else:
                    self.snn.add_neuron(nid, NeuronType.INHIBITORY,
                                        threshold=1.0,
                                        inh_subtype=self._pick_inh_subtype())
                    self.snn._recycled.discard(nid)
                    self._proliferated_ids.add(nid)
                    self._connect_inhibitory_outputs(nid, zone=(lo, hi))
                    zone_new += 1
                zone_created += 1
            created_total += zone_created
            result["zones"][zname] = {"exc": exc_z, "inh": inh_z,
                                      "deficit": deficit,
                                      "created": zone_created,
                                      "reused": zone_created - zone_new}
        result["created"] = created_total

        # 重算全局 ratio（不改 _inh_debt——那是 _refill_inhibitory 的判据）
        exc_all = sum(1 for n in self.snn.neurons
                      if getattr(n.neuron_type, "value", None) != "inh")
        inh_all = sum(1 for n in self.snn.neurons
                      if getattr(n.neuron_type, "value", None) == "inh")
        result["ratio"] = round(exc_all / max(1, inh_all), 2)

        if created_total or dead_repaired:
            self._set_stage("differentiated")
        logger.info(
            f"development: fill_inhibition_gaps created={created_total} "
            f"repaired={dead_repaired} ratio={result['ratio']}")
        return result

    def _inh_ratio(self) -> int:
        """当前发育阶段的目标兴奋:抑制比例（动态化）。

        设计（生物脑发育对标）：胚胎期广泛增殖、竞争未形成，
        抑制应少（~20:1）；随发育推进、竞争收敛，抑制逐步增加
        （成熟皮质 ~8:1）。避免胚胎期就过度补抑制。

        生产实证：stage=embryo 但已 8:1（331 抑制）——是之前
        _INH_RATIO 写死导致的胚胎期过度抑制。

        Returns:
            当前阶段的目标兴奋:抑制比例
        """
        return _INH_RATIO_BY_STAGE.get(self.stage, _INH_RATIO)

    def _rebuild_inh_debt(self) -> None:
        """从网络实际 exc/inh 重建抑制配额（重启安全）。

        若当前欠抑制（inh < exc/_INH_RATIO），_inh_debt 置为欠额
        （下次增殖立即补抑制）；否则置 0（已达标不补）。
        注意：neuron_type 是 NeuronType 枚举，str() 会得到
        'NeuronType.EXCITATORY'，需用 .value 或直接比较枚举。
        """
        try:
            from services.brain.snn import NeuronType as _NT
            exc = 0
            inh = 0
            for x in self.snn.neurons:
                t = getattr(x, "neuron_type", None)
                # 兼容枚举与字符串存储
                tv = t.value if hasattr(t, "value") else t
                if tv == _NT.EXCITATORY.value or tv == "exc" or tv == _NT.EXCITATORY:
                    exc += 1
                elif tv == _NT.INHIBITORY.value or tv == "inh" or tv == _NT.INHIBITORY:
                    inh += 1
            target = exc / max(1, self._inh_ratio())
            # 欠额 = max(0, target - inh)，上限 1（一个位点即可触发）
            self._inh_debt = max(0.0, min(1.0, target - inh))
        except Exception:
            self._inh_debt = 0.0

    def _backfill_capacity(self) -> None:
        """从网络物理节点回填容量预算（重启后状态恢复）。

        只更新 _stats["proliferated"]（容量预算），**不动**
        _proliferated_ids（候选集合）——若回填候选集会把 40-199 全标为
        "已增殖"，使 candidates 为空直接跳扩展区（破坏动态区增殖语义）。
        used_count 取两者最大值，两者一致即无副作用。
        """
        n = self.snn.num_neurons
        physical = 0
        for nid in list(range(_DEV_START, _DEV_END + 1)):
            if nid < n:
                physical += 1
        for nid in range(_EXTENSION_START, _EXTENSION_START + _EXTENSION_CAP):
            if nid < n:
                physical += 1
        self._stats["proliferated"] = physical

    # ── Stage 1: 增殖期 ──────────────────────────────────
    def _effective_max_proliferate(self, pressure: float = 0.0) -> int:
        """压力感知增殖上限。

        基础上限 max_proliferate，当内部压力超过阈值时突破上限：
            extra = pressure_boost_max × clamp((pressure - 0.5) / 0.5, 0, 1) × rate
        即压力 0.5~1.0 线性映射到 0~boost_max，再由 rate 缩放。
        压力=1.0 时上限 = max_proliferate + boost_max。

        Args:
            pressure: 内部增殖压力 0~1（0=无压力，1=满压力）

        Returns:
            有效增殖上限（≥ 基础 max_proliferate）
        """
        base = self.p.get("max_proliferate", 200)
        boost_max = self.p.get("pressure_boost_max", 100)
        rate = self.p.get("pressure_boost_rate", 0.6)
        if pressure <= 0.5:
            return base
        # 压力 0.5~1.0 映射到 0~1，再 × boost_max × rate
        p_norm = max(0.0, min(1.0, (pressure - 0.5) / 0.5))
        extra = int(boost_max * p_norm * rate)
        return base + extra

    def proliferate(self, n: Optional[int] = None, time: int = 0,
                    pressure: float = 0.0) -> int:
        """增殖未分化神经元（动态区扩容）。

        只创建神经元，不接线（增殖后进入探索期）。
        用显式已增殖集合跟踪（不依赖 neuron_type，避免 add_neuron
        填充中间神经元的默认 EXCITATORY 污染计数）。

        Args:
            n: 增殖数量（默认 proliferate_size）
            time: 时间步
            pressure: 内部增殖压力 0~1，用于突破基础上限（自主扩建）
        """
        n = n or self.p["proliferate_size"]
        created = 0
        # 有效上限：压力感知（基础 max_proliferate，压力>0.5 突破）
        effective_max = self._effective_max_proliferate(pressure)
        # 已增殖数不超上限：取候选集合长度与容量预算（物理节点数）的较大值。
        # _stats["proliferated"] 由 _backfill_capacity 从物理节点重建（重启不归零），
        # 用错会导致剩余额度虚高（误判还有 200 额度，实际 40-199 已满）。
        used_count = max(len(self._proliferated_ids),
                          self._stats.get("proliferated", 0))
        remaining = max(0, effective_max - used_count)
        if remaining <= 0:
            # 增殖额度耗尽：若仍欠抑制，走独立补抑制通路（不占额度）
            return self._refill_inhibitory(budget=max(1, n or 1), time=time)
        n = min(n, remaining)
        # 找动态区空闲槽（40-199 未增殖）
        candidates = [i for i in range(_DEV_START, _DEV_END + 1)
                      if i not in self._proliferated_ids]
        # 压力感知突破：40-199 满后，向扩展区(240+)增殖，避开专用槽(200-239)
        # 专用槽：200/201 连续、202-207 感受、210-215 连续中继、
        #         216-221 感受中继、220+ 概念输入、230+ 概念中继
        # 扩展区是 40-199 已满后的唯一出路，不受 pressure>0.5 硬门限卡死——
        # 只要动态区满了且还有剩余额度，就应能继续增殖（神经元数目调控）。
        if not candidates and remaining > 0:
            ext_start = _EXTENSION_START  # 240 起
            ext = ext_start
            while len(candidates) < n and ext < ext_start + _EXTENSION_CAP:
                if ext not in self._proliferated_ids:
                    candidates.append(ext)
                ext += 1
        # 随机取 n 个（不按顺序，避免 ID 聚类偏置）
        random.shuffle(candidates)
        # 抑制平衡：用摊销配额 _inh_debt 决定是否补抑制。
        # 旧逻辑 is_inhib=(idx>0 and idx%_INH_RATIO==0) 依赖调用内下标，
        # 生产是小批量增殖（n<8）时 idx 恒 <8 → 抑制永不补（实测 4290
        # 扩展区神经元 0 抑制）。改为累计配额：每处理一个兴奋位点累加
        # 1/_INH_RATIO，配额满 1 时下一个位点设为抑制（跨调用/跨重启收敛）。
        for idx, nid in enumerate(candidates[:n]):
            is_inhib = self._inh_debt >= 1.0
            if is_inhib:
                self.snn.add_neuron(nid, NeuronType.INHIBITORY, threshold=1.0,
                                   inh_subtype=self._pick_inh_subtype())
                self.snn._recycled.discard(nid)
                self._proliferated_ids.add(nid)
                created += 1
                # 抑制性出边：连向附近兴奋神经元（负权重，经 abs 计抑制）
                self._connect_inhibitory_outputs(nid)
                # 保留余量而非归零：配额超过 1.0 时保留超出部分，
                # 避免 18 兴奋只触发 1 次（滞后 1 位点）的比例失真。
                self._inh_debt -= 1.0
                continue
            # 兴奋神经元
            if nid >= self.snn.num_neurons:
                self.snn.add_neuron(nid, NeuronType.EXCITATORY, threshold=1.2)
            else:
                self.snn.neurons[nid].neuron_type = NeuronType.EXCITATORY
                self.snn.neurons[nid].threshold = 1.2
            # 若该 ID 曾被回收，清除回收标记（允许重新增殖/回收）
            self.snn._recycled.discard(nid)
            self._proliferated_ids.add(nid)
            created += 1
            # 兴奋位点：累加抑制配额（每目标比例个兴奋补 1 抑制）
            self._inh_debt += 1.0 / self._inh_ratio()
        if created:
            self._stats["proliferated"] += created
            self._set_stage("proliferating")
            self._last_proliferate_time = time
            logger.info(f"development: proliferated {created} neurons (total {self._stats['proliferated']})")
        return created

    def _pick_inh_subtype(self) -> str:
        """按生物脑亚型比例分配抑制亚型（PV 60% / SST 30% / VIP 10%）。

        亚型决定出边参数（step/weight/target）：PV 快强、SST 慢调制、
        VIP 去抑制（抑制其他抑制）。比例近似皮质中间神经元分布。
        """
        r = random.random()
        acc = 0.0
        for sub, prop in _INH_SUBTYPE_PROPORTION:
            acc += prop
            if r < acc:
                return sub
        return _INH_SUBTYPE_PROPORTION[-1][0]

    def _yield_point(self) -> None:
        """协作让出点（2026-12-29）。

        发育循环在后台线程持图锁运行（一次约 9s）。推理（reason）等锁时
        会置位 _REASON_WAITING；此处若检测到有人在等，就放锁让其先跑完，
        再继续发育。没有等待者时是空操作（一次 is_set 判断）。
        否则一次发育会让这段时间内到达的聊天请求等满 9s、被协调器
        2s 预算杀掉 → 退化成 concepts JSON。
        """
        hook = getattr(self, "_yield_hook", None)
        if hook is not None:
            hook()

    def _pick_inh_targets(self, inh_id: int, exclude: set = None,
                          inh_only: bool = False,
                          zone: Optional[tuple] = None) -> list:
        """按活动度加权挑选抑制目标神经元（方案 A，2026-12-22）。

        问题（诊断 2026-12-22）：旧逻辑用 ID 距离窗口选目标，但
        生产 854/858 抑制扎堆尾部且 100% 零放电——ID 距离 ≠ 拓扑需求，
        抑制连的全是尾部无活动兴奋，形成自我封闭孤岛，与业务网络零交互。

        方案 A 核心：**连高活动的神经元**（有业务驱动的活神经元），而非
        ID 邻近的兴奋。活动度用 _fire_history 近窗计数，无活动信号时
        回退到 ID 距离（保底，不改变旧行为）。

        Args:
            inh_id: 新抑制神经元 ID
            exclude: 排除的 ID 集合（默认 {inh_id}）
            inh_only: True 时只选抑制类型（VIP 去抑制目标）
            zone: (lo, hi) 可选——只选此 ID 区间的候选（抑制补齐用，
                让新抑制连接到缺口区的兴奋，而非全局活动度最高的）

        Returns:
            候选 ID 列表（已按活动度降序，无活动时按 ID 距离升序）
        """
        exclude = exclude if exclude is not None else {inh_id}
        self._yield_point()
        want = ("inh", "INHIBITORY") if inh_only else ("exc", "EXCITATORY", "inh_exc")
        # 2026-12-31：子网成员（persist 时钟环 22234/22235、声明式 readout 208、
        # 种子 22270 等，凡 neurons[].subnet != ""）不当抑制靶点——它们是声明式
        # 内化的结构，抑制边会改写其放电时序（读出被压制 → 周期漂移），且指向
        # 子网的边会触发 set_subnet 的越权检查。按 subnet 名判定，不依赖具体 ID。
        try:
            _sub_ids = {x.id for x in self.snn.neurons if getattr(x, "subnet", "")}
        except Exception:
            _sub_ids = set()
        _sub_ids |= _declared_subnet_ids()   # 2027-01-01：声明式子网专属区也不当靶点
        cands = [
            x.id for x in self.snn.neurons
            if x.id not in exclude and x.id not in _sub_ids
            and _type_val(x) in want
            and (zone is None or (zone[0] <= x.id <= zone[1]))
        ]
        if not cands:
            return []

        snn = self.snn
        window = getattr(snn, "homeostatic_activity_window", None) or 20
        t = getattr(snn, "time", 0)
        hist = getattr(snn, "_fire_history", None)

        # 持久活动度信号：优先用 fire_count（重启后保留，生产 1409/8692 神经元有历史放电），
            # _fire_history 只在运行时窗口内有值——加载后为空则回退 ID 距离等于没改。
        activity = {}
        for nid in cands:
            fc = getattr(self.snn.neurons[nid], "fire_count", 0) if nid < len(self.snn.neurons) else 0
            # 补充运行时近窗信号（若有），避免只看历史累计（可能陈旧）
            recent = 0
            if hist:
                h = hist.get(nid, [])
                recent = sum(1 for ft in h if ft >= t - window)
            activity[nid] = fc + recent * 2  # 近期放电权重加倍（新鲜度优先）

        # 方案E（2026-12-24）：实际放电路径优先。
        # snn._actual_firing_exc 由 snn_region.reason 主路径写入（本次推理
        # 实际放电的兴奋集）。抑制应接**真实推理路径**的兴奋，而非
        # fire_count 排序的业务路径——诊断证明业务路径 chitchat 不放电，
        # 导致抑制永远沉默（抑制系统被结构性旁路）。加巨权重置顶，
        # 轮转多样性仍生效（组内轮转，不过度集中）。
        # 边界：加载后 _actual_firing_exc 为空（内存属性），回退 fire_count；
        # 生产推理积累后才生效（渐进）。
        _actual = getattr(snn, "_actual_firing_exc", None) or set()
        if _actual:
            for nid in cands:
                if nid in _actual:
                    activity[nid] += 100000

        # 有活动度信号：按活动度降序（连活跃神经元，真正局部于需求处）。
        # 多样性：按 ID 距离分桶轮转，避免 854 个死抑制都连同样 3 个目标
        #（过度抑制热点）。生物学：真实侧抑制有拓扑局部性，但不会
        # N 个抑制指向同一个兴奋。用轮转代替随机（保证确定性 + 可复现）。
        if activity and any(activity.values()):
            active = [n for n in cands if activity.get(n, 0) > 0]
            inactive = [n for n in cands if activity.get(n, 0) == 0]
            active.sort(key=lambda nid: (-activity[nid], abs(nid - inh_id)))
            inactive.sort(key=lambda nid: abs(nid - inh_id))
            return self._rotate_targets(active, inactive, inh_id)

        # 无活动度信号：回退 ID 距离（旧行为保底，不改变网络动力学）。
        # 不轮转——无活动信号时无多样性依据，保序避免破坏确定性。
        cands.sort(key=lambda nid: abs(nid - inh_id))
        return cands

    def _rotate_targets(self, active: list[int], inactive: list[int],
                        inh_id: int) -> list[int]:
        """确定性轮转多样性：不同抑制神经元拿到不同目标，避免过度抑制热点。

        背景（2026-12-22）：854 个死抑制重连时若都选同样 3 个高活动兴奋，
        会形成过度抑制热点（3 个兴奋被 854 个抑制同时压制）。

        用 inh_id 做轮转偏移（确定性，可复现），**只在同活动度组内**轮转，
        高活动组整体在前——活动度优先原则不变，组内多样性保证。

        Args:
            active: 高活动候选（已按活动度排序，高活动在前）
            inactive: 低活动候选（已按 ID 距离排序）
            inh_id: 当前抑制 ID（做轮转偏移）

        Returns:
            合并后的目标列表（活动优先，组内轮转）
        """
        if not active and not inactive:
            return []

        def _rotate_group(group: list[int]) -> list[int]:
            if len(group) <= 1:
                return list(group)
            off = inh_id % len(group)
            return group[off:] + group[:off]

        return _rotate_group(active) + _rotate_group(inactive)

    def _connect_inhibitory_outputs(self, inh_id: int,
                                    zone: Optional[tuple] = None) -> int:
        """给新增抑制神经元接完整侧抑制回路（入边 + 出边，均局部化）。

        设计（生物脑侧抑制 / lateral inhibition）：
            兴奋簇 → 抑制（入边，w=_INH_IN_WEIGHT 可激活）
                    → 同簇兴奋（出边，w=_INH_WEIGHT 抑制）

        为什么必须有入边：抑制神经元无入边则永不放电，出边再负也无意义
        （生产实测 331 个动态区抑制中 327 个无入边 → 零抑制）。

        方案 A（2026-12-22）连接目标改造：从 ID 距离窗口改为
        活动度加权（_pick_inh_targets），连高活动兴奋而非 ID 邻近。
        诊断证明旧逻辑致 854/858 抑制零放电孤岛。

        Args:
            inh_id: 新抑制神经元 ID
            zone: (lo, hi) 可选——连接目标限定在此区（抑制补齐用，
                让新抑制真正参与缺口区兴奋的调控）

        Returns:
            接的边数（入边 + 出边）
        """
        # 候选兴奋：活动度加权（有活动连活跃，无活动回退 ID 距离）
        local_exc = self._pick_inh_targets(inh_id, exclude={inh_id}, zone=zone)
        if not local_exc:
            return 0
        connected = 0
        # 入边：同簇兴奋 → 抑制（使抑制能被激活）——所有亚型共用
        for src in local_exc[:_INH_IN_CONNECT]:
            if self.snn.connect(src, inh_id, weight=_INH_IN_WEIGHT, step=1):
                connected += 1
        # 出边：按亚型分配参数（抑制分化）
        sub = getattr(self.snn.neurons[inh_id], "inh_subtype", "pv")
        params = _INH_SUBTYPE_PARAMS.get(sub, _INH_SUBTYPE_PARAMS["pv"])
        # VIP 去抑制：目标选其他抑制神经元（抑制抑制 = 释放兴奋）
        if sub == "vip":
            local_inh = self._pick_inh_targets(inh_id, exclude={inh_id},
                                               inh_only=True)
            if local_inh:
                for tgt in local_inh[:_INH_OUT_CONNECT]:
                    if self.snn.connect(inh_id, tgt, weight=params["weight"],
                                        step=params["step"]):
                        connected += 1
                return connected
            # 无其他抑制可去抑制：回退到抑制同簇兴奋（保底）
        # PV / SST / VIP 回退：抑制同簇兴奋
        for tgt in local_exc[:_INH_OUT_CONNECT]:
            if self.snn.connect(inh_id, tgt, weight=params["weight"],
                                step=params["step"]):
                connected += 1
        return connected

    # ── 死抑制复用（P1：给 output 区增殖加边界）─────────────────────
    def _dead_inh_pool(self, zone: Optional[tuple] = None) -> List[int]:
        """可复用的死抑制神经元 ID 列表（fire_count==0 的抑制）。

        生产实测（2026-12-26）：42522 神经元里 2007 个抑制从未放电，
        而每个发育周期仍新建 20 个抑制 → output 区(7000+) 无界膨胀
        （2h +823，占全网 83.5%）。死抑制不是「没价值」，是「没入边
        驱动或入边连了死兴奋」——`_fill_inhibition_gaps` 的重连逻辑
        已经能救活它们，但重连每周期全量跑 2007 个要 157s。

        修复思路：新建抑制前先看池里有没有现成的，有就复活（重连入出边）
        而不是新建 ID。池结果带 TTL 缓存（全网扫描 O(N) 不便宜）。

        Args:
            zone: (lo, hi) 可选——只要此 ID 区间的死抑制（分区补齐用）。

        Returns:
            死抑制 ID 列表（已排序，供轮转复用）
        """
        if not _DEAD_INH_REUSE:
            return []
        now = time.time()
        grace = getattr(self.snn, "homeostatic_recycle_grace", 100)
        t_now = getattr(self.snn, "time", 0)
        reg_at_map = getattr(self.snn, "_registered_at", {})
        cache = getattr(self, "_dead_inh_cache", None)
        if (cache is not None
                and now - getattr(self, "_dead_inh_cache_ts", 0.0)
                < _DEAD_INH_CACHE_TTL):
            ids = cache
        else:
            ids = [
                n.id for n in self.snn.neurons
                if _type_val(n) == "inh"
                and getattr(n, "fire_count", 0) == 0
                # 核心区(0-39)绝不动：28-31 是核心抑制回路（默认网只有这 4 个
                # 抑制，fire_count 也是 0，但它们承担业务侧抑制，不是死抑制）
                and n.id >= _DEV_START
                and n.id not in self.snn._recycled
                # 2027-01-01（§8.20 上线事故）：声明式子网成员永不进死抑制池
                # （否则 _next_inh_id 会把它当可复用 ID 交给 _revive_dead_inh
                # 清空入出边重连，声明边被删）。
                and not _is_declared_subnet_neuron(n)
                # 考察期：刚复活/刚补的抑制不算死抑制（否则同一周期反复复用，
                # 幂等被破坏——实测 test_idempotent_when_satisfied created=200）。
                # 注意：reg_at 可能是 0（time 从 0 起），不能靠真值判断，
                # 必须用 `in` 判断是否登记过（踩过：0 是 falsy → 保护失效）。
                and not (n.id in reg_at_map
                         and (t_now - reg_at_map[n.id]) < grace)
            ]
            self._dead_inh_cache = ids
            self._dead_inh_cache_ts = now
        # 排除本周期已复用的（防同一 ID 被复活两次）
        used = getattr(self, "_dead_inh_used", set())
        if zone is not None:
            return [i for i in ids
                    if i not in used and zone[0] <= i <= zone[1]]
        return [i for i in ids if i not in used]

    def _revive_dead_inh(self, inh_id: int,
                         zone: Optional[tuple] = None) -> int:
        """复活死抑制：重置膜电位、重新接侧抑制回路。

        remove_neuron 只把 threshold 抬到 99999，类型仍是 INHIBITORY，
        所以复活只需把阈值放回 1.0 并重连（不新建神经元）。

        Returns:
            接的边数（0 = 复活失败，调用方应跳过此 ID）
        """
        try:
            n = self.snn.neurons[inh_id]
            if _is_declared_subnet_neuron(n):
                logger.warning(
                    "development: refuse to revive declared subnet neuron %d",
                    inh_id)
                return 0
            n.threshold = 1.0
            n.membrane = 0.0
            n.is_firing = False
            n.fire_count = 0
            self.snn._registered_at[inh_id] = self.snn.time
        except Exception as exc:
            logger.warning("development: revive inh %d failed: %s", inh_id, exc)
            return 0
        # 清掉旧边（可能连的是死兴奋），再按当前活动度重连
        for tgt in list(self.snn.out_edges.get(inh_id, {}).keys()):
            self.snn.out_edges[inh_id].pop(tgt, None)
            self.snn.in_edges.get(tgt, {}).pop(inh_id, None)
        for src in list(self.snn.in_edges.get(inh_id, {}).keys()):
            self.snn.in_edges[inh_id].pop(src, None)
            self.snn.out_edges.get(src, {}).pop(inh_id, None)
        return self._connect_inhibitory_outputs(inh_id, zone=zone)

    def _next_inh_id(self, created_so_far: int = 0,
                     zone: Optional[tuple] = None,
                     enforce_cap: bool = True) -> Tuple[Optional[int], bool]:
        """取下一个抑制神经元 ID：优先复用死抑制，池空才新建。

        zone 只影响**新建**的 ID 选择（分区补齐希望新 ID 落在本区附近）；
        复用池**不按 zone 过滤**——生产死抑制全在 output 区(7891+)，
        而 _fill_inhibition_gaps 的 zones 是 concept/body/v2，按 ID 过滤
        会恒空 → 复用永不生效。功能归属由连接拓扑决定，不靠 ID
        （见 _fill_inhibition_gaps 顶部注释），复活时用
        _revive_dead_inh(nid, zone=...) 把边连到目标区即可。

        Returns:
            (nid, reused) —— reused=True 表示复用已有 ID（不新增神经元），
            reused=False 表示需要 add_neuron 新建；nid=None 表示额度耗尽。
        """
        pool = self._dead_inh_pool()          # 不按 zone 过滤（见 docstring）
        if pool:
            nid = pool[0]
            if not hasattr(self, "_dead_inh_used"):
                self._dead_inh_used = set()
            self._dead_inh_used.add(nid)
            return nid, True
        if enforce_cap and created_so_far >= _INH_NEW_ID_CAP:
            return None, False
        max_id = max((x.id for x in self.snn.neurons), default=0)
        return max_id + 1 + created_so_far, False

    # ── Stage 1b: 丰度轴减侧——零度神经元回收 ──────────────────────
    def recycle_zero_neurons(self, time: int = 0,
                             batch: Optional[int] = None) -> int:
        """回收零度神经元（丰度轴减侧，双向闭环）。

        与 proliferate（加侧）对称：增殖加神经元，回收减零度神经元。
        构成「压力信号增 ↔ 零度回收减」的双向平衡——SNN 既能自主扩张
        （不认识新类型→增殖），也能自主收缩（无用神经元→回收）。

        安全边界：
        - 只收真正零度节点（无入边无出边），绝不误伤有连接的功能节点
        - 考察期保护：注册未满 recycle_grace 步不回收（防误伤刚增殖）
        - 只扫动态区(40-199)+扩展区(240+)，避开专用槽(200-239 概念/连续/感受)
        - 核心区(0-39)完全不动
        - 每轮 batch 限制（防一次性过猛，破坏结构）

        Args:
            time: 当前时间步（用于考察期判定）
            batch: 本轮回回收上限（默认 2，防过猛）

        Returns:
            回收的神经元数量
        """
        snn = self.snn
        if not getattr(snn, "homeostatic_zero_recycle", True):
            return 0
        batch = batch if batch is not None else 2
        recycle_grace = getattr(snn, "homeostatic_recycle_grace", 100)
        recycled = 0
        # 双向稳态（第 2 点）：抑制过量时回收低活性抑制。
        # 判据：抑制有边但 fire_count 低于阈值且考察期已过——
        # 补了但从未被真正使用（功能性冗余）。保留活跃抑制（功能必需）。
        lowact_inh = []
        if getattr(snn, "homeostatic_lowact_inh_recycle", True):
            inh_floor = getattr(snn, "homeostatic_inh_fire_floor", 0.0)
            for x in snn.neurons:
                if x.id < _DEV_START:
                    continue  # 核心区不动
                if getattr(x, "neuron_type", None) != NeuronType.INHIBITORY \
                   and str(getattr(x, "neuron_type", None)) not in ("inh", "INHIBITORY"):
                    continue
                if getattr(x, "fire_count", 0) > inh_floor:
                    continue  # 活跃抑制，保留
                # 2027-01-01（§8.20 上线事故）：声明式子网成员不回收（fire_count==0
                # 是手写拓扑的正常状态，不是低活性冗余）。
                if _is_declared_subnet_neuron(x):
                    continue
                # 考察期：未满 grace 不回收（防误伤刚补的）
                reg_at = getattr(snn, "_registered_at", {}).get(x.id, 0)
                if reg_at and (time - reg_at) < recycle_grace:
                    continue
                lowact_inh.append(x.id)
        # 扫描区域：动态区 40-199 + 扩展区 240+（避开专用槽 200-239）
        region_ids = (list(range(_DEV_START, _DEV_END + 1)) +
                      list(range(_EXTENSION_START, _EXTENSION_START + _EXTENSION_CAP)))
        # 优先回收最老的零度节点（先注册先回收，保持 ID 空间清爽）
        zero_candidates = []
        for nid in region_ids:
            if nid >= snn.num_neurons:
                continue
            if nid in snn._recycled:
                continue
            # 考察期保护：新注册未满 grace 不回收（防误伤刚增殖）
            reg_at = getattr(snn, "_registered_at", {}).get(nid, 0)
            if reg_at and (time - reg_at) < recycle_grace:
                continue
            # 零度判定：无入边无出边
            in_deg = len(snn.in_edges.get(nid, {}))
            out_deg = len(snn.out_edges.get(nid, {}))
            if in_deg == 0 and out_deg == 0:
                zero_candidates.append((reg_at or 0, nid))
        # 按注册时间升序（先注册先回收），batch 限制
        zero_candidates.sort(key=lambda x: x[0])
        for _reg_at, nid in zero_candidates[:batch]:
            try:
                snn.remove_neuron(nid)
                snn._recycled.add(nid)
                # 丰度轴反馈：从已增殖集合移除，ID 槽可复用（重新增殖）
                self._proliferated_ids.discard(nid)
                recycled += 1
            except Exception as exc:
                logger.warning("development: recycle zero neuron %d failed: %s", nid, exc)
        if recycled:
            # 注意：不减 _stats["proliferated"]——它是容量规模（历史增殖总量），
            # 回收是结构优化（清理零度浪费），不侵蚀容量预算。若减，会导致
            # 「回收→proliferated<上限→下轮增殖回同槽位→又零度→又回收」的震荡。
            # _proliferated_ids 已移除（诚实反映物理节点），容量预算保持。
            self._stats["recycled_neurons"] = self._stats.get("recycled_neurons", 0) + recycled
            logger.info(
                f"development: recycled {recycled} zero-degree neurons "
                f"(total {self._stats.get('recycled_neurons', 0)})")
        # 双向稳态：低活性抑制回收（补了但从未放电 = 功能性冗余）
        # 仅在确实欠抑制/抑制过量时，回收未使用的抑制，保留活跃抑制。
        # 独立 batch（不占零度回收额度）：零度回收是通用清理（每轮最多
        # 收 batch 个零度节点），低活性抑制是对"抑制过量"的定向回收。
        # 若共用 batch，生产 40-199 有大量零度会耗尽额度，抑制回收永远
        # 轮不到——故分开。
        if lowact_inh:
            inh_batch = max(1, batch // 2)
            lowact_inh.sort(key=lambda nid: getattr(snn, "_registered_at", {}).get(nid, 0))
            for nid in lowact_inh[:inh_batch]:
                try:
                    snn.remove_neuron(nid)
                    snn._recycled.add(nid)
                    self._proliferated_ids.discard(nid)
                    recycled += 1
                    self._stats["recycled_neurons"] = \
                        self._stats.get("recycled_neurons", 0) + 1
                except Exception as exc:
                    logger.warning("development: recycle low-act inh %d failed: %s", nid, exc)
            if recycled:
                logger.info(
                    f"development: recycled {recycled} neurons "
                    f"(incl {len(lowact_inh[:inh_batch])} low-activity inhibitory)")
        return recycled

    def _used_dev_slots(self) -> Set[int]:
        """动态区已占用神经元 ID 集合（用显式增殖跟踪）。"""
        return set(self._proliferated_ids)

    # ── Stage 2: 突触探索（v2 分功能区配额）────────────────
    def explore_synapses(self, time: int = 0, max_new: Optional[int] = None) -> int:
        """突触从无到有探索：分功能区配额 + 功能链打通（v2）。

        v1 问题：全对遍历 40-199 + attempts 上限 → 低 ID 集中，输出区死端。
        v2 修复：每个功能区（输入40-99/输出100-199/语义220+）独立探索配额，
        保证覆盖均匀；输出区显式连到核心输出/概念区，打通决策链。

        探索边权重 0.35-0.55（>keep_weight=0.20），骨架稳固，停止空转。
        """
        max_new = max_new or 50
        created = 0
        # 边数上限：防过度生长（667 边暴涨前科）
        # 2026-12-13 修复（生产死端停滞根因）：_count_dev_edges 只数动态区
        # 40-199 内部边，但原闸 `>= max_dev_edges` 直接 return 0——把概念区
        # （220+，不计入 dev_edges）的探索也一起闸住。生产 dev_edges=118 逼近
        # 120 上限后，整个函数停摆：explored_edges=14 不再增长，概念区死端
        # （语块槽动态注册产生）持续堆积。闸应只管动态区骨架，概念区探索
        # 独立（其边本就不消耗 dev_edges 预算）。
        current_dev_edges = self._count_dev_edges()
        dev_budget = self.p["max_dev_edges"] - current_dev_edges
        remaining = min(max_new, max(0, dev_budget))
        # 动态区探索受限（防过度生长）；概念区不受此限

        # v2: 输出链打通（最高优先，消除死端）
        # 注意：链边（输出→核心输出）目标 <40，不计入 _count_dev_edges，
        # 因此独立于骨架预算——不消耗 remaining，否则会耗尽预算导致
        # _explore_zone（真正的区内骨架）不跑。
        if self.p["ensure_output_chain"]:
            chain_created = self._ensure_output_chain()
            created += chain_created
            # 注：_ensure_output_chain 内部已统计 output_chain_edges，不重复

        # v2: 分功能区配额探索
        quota = self.p["zone_quota"]
        zones = self._dev_zones()
        # 每功能区探索（输入区优先连语义/中继；输出区连概念/核心输出）
        # 2026-12-13 概念区独立预算：概念区（220+）边不计入 dev_edges，
        # 其探索独立于 remaining（动态区骨架预算）。原逻辑 zones dict 顺序
        # input/output/concept，concept 排最后——dev_budget 只剩 2 时
        # remaining 被 input 消耗后 `remaining<=0` 提前 break，concept 区
        # 永远轮不到（生产 dev_edges=118 逼近 120 上限 → 概念区冻结）。
        # 概念区配额以死端数为目标（死端清零自然停止），防边暴涨——
        # 语块动态注册持续产生新概念神经元，按边数导向会无限增长。
        for zone_name, neurons in zones.items():
            if zone_name == "concept":
                # 概念区独立收敛：配额 = min(zone_quota, 死端数)
                dead_count = self._concept_dead_end_count()
                if dead_count <= 0:
                    continue  # 无死端，概念区不再探索（防边暴涨）
                zone_new = self._explore_zone(zone_name, neurons, min(quota, dead_count))
                created += zone_new
                self._stats["zone_explored"][zone_name] = \
                    self._stats["zone_explored"].get(zone_name, 0) + zone_new
                continue
            if remaining <= 0:
                continue  # 动态区预算耗尽则跳过（不 break——concept 独立预算）
            zone_new = self._explore_zone(zone_name, neurons, min(quota, remaining))
            created += zone_new
            remaining -= zone_new
            self._stats["zone_explored"][zone_name] = \
                self._stats["zone_explored"].get(zone_name, 0) + zone_new

        # v3（2026-12-30）：培育直线链 —— 止血之后发育器的新生长方式：
        # 不再「死端随机连死端」，而是从有信号的种子逐跳长等步长线性链
        # （见 _cultivate_chains）。步长刻意归一，不参与下面的分位演化。
        cultivated = self._cultivate_chains()
        if cultivated:
            self._stats["cultivated_edges"] = \
                self._stats.get("cultivated_edges", 0) + cultivated
            created += cultivated

        # v2: 步长演化（发育边按协同放电演化步长，非全 1）
        if self.p["step_evolve_enabled"]:
            evolved = self._evolve_steps(time)
            self._stats["step_evolve_events"] += evolved

        if created:
            self._stats["explored_edges"] += created
            logger.info(
                f"development: explored {created} synapses (total {self._stats['explored_edges']}, "
                f"zones={self._stats['zone_explored']})")
        # 探索后失效入边/死端缓存（新边已加入，下次 tick 需重新构建）
        if hasattr(self, "_all_targets_cache"):
            del self._all_targets_cache
        if hasattr(self, "_concept_dead_cache"):
            del self._concept_dead_cache
        return created

    def _count_dev_edges(self) -> int:
        """动态区内部边数。"""
        return sum(
            1 for s in self.snn.out_edges
            for t in self.snn.out_edges[s]
            if _DEV_START <= s <= _DEV_END and _DEV_START <= t <= _DEV_END
        )

    def _is_active(self, nid: int) -> bool:
        """神经元是否已增殖/激活（发育区 40-199 用显式增殖跟踪，
        概念区 220+ 用神经元存在判断）。"""
        if _DEV_START <= nid <= _DEV_END:
            return nid in self._proliferated_ids
        if nid >= _CONCEPT_START and not _is_expression_mode_zone(nid):
            return nid < len(self.snn.neurons) and self.snn.neurons[nid].neuron_type.value != "unused"
        if _is_expression_mode_zone(nid):
            return nid < len(self.snn.neurons) and self.snn.neurons[nid].neuron_type.value != "unused"
        return False

    def _dev_zones(self) -> Dict[str, List[int]]:
        """动态区分功能区神经元列表（基于物理存在，不依赖 neuron_type）。

        2026-12-13 修复：原用 _proliferated_ids（重启后为空，不持久化）
        判断 40-199 动态区 → input/output 恒为 0，动态区永远无法探索
        （结构可塑性停滞根因之一）。改为物理存在 + 未回收判断，与
        status() 的 physical_dev 一致（诚实反映重启后状态）。
        """
        zones: Dict[str, List[int]] = {"input": [], "output": [], "concept": []}
        recycled = getattr(self.snn, "_recycled", set())
        for nid in range(_DEV_START, _DEV_END + 1):
            if nid >= self.snn.num_neurons or nid in recycled:
                continue
            if nid <= _DEV_INPUT_END:
                zones["input"].append(nid)
            else:
                zones["output"].append(nid)
        # 概念区：物理存在 + 未回收 + 非 gap-fill 填充（2026-12-30 止血）
        # 正在培育的链节点也不参与常规探索（否则随机边会打破线性链）
        chain_nodes = self._chain_nodes()
        _sub_ids = _declared_subnet_ids()
        for n in self.snn.neurons:
            if (n.id >= _CONCEPT_START and n.id not in recycled
                    and n.id not in chain_nodes
                    and n.id not in _sub_ids
                    and not _is_expression_mode_zone(n.id)
                    and not self._is_fill(n.id)):
                zones["concept"].append(n.id)
        return zones

    def _explore_zone(self, zone_name: str, neurons: List[int], budget: int) -> int:
        """单个功能区探索（预算内建边）。

        - input:  连到概念区/中继/输出区（感知→语义/动作）
        - output: 连到核心输出/概念区（动作→决策）
        - concept: 连到输出区/中继（语义→决策）
        探索边权重 0.35-0.55（骨架稳固）。
        """
        if budget <= 0 or len(neurons) < 2:
            return 0
        self._yield_point()
        created = 0
        # 功能区目标池（按功能链方向）
        if zone_name == "input":
            targets = self._zone_targets("input")
        elif zone_name == "output":
            targets = self._zone_targets("output")
        else:  # concept
            targets = self._zone_targets("concept")

        # 随机起点 + 预算内尝试（避免低 ID 集中）
        # 2026-12-13 概念区死端优先：概念区已增殖到 1374 神经元（生产），
        # 死端（度0）348 个全部在 id≥301。随机洗牌会让死端排在队列后段，
        # attempts 上限（budget*30=360）触发提前 break → 死端永远轮不到。
        # 死端优先：度0 神经元排前面，每轮先给它们连边，直接解除死端。
        if zone_name == "concept" and len(neurons) > 100:
            dead = [n for n in neurons if not self.snn.out_edges.get(n) and not self._has_incoming(n)]
            # 2026-12-29：原来 `n not in set(dead)` 每轮重建集合 → O(N²)，
            # 实测 concept 区这一行独占 5.2s（整个发育周期 8.5s 的一半多）。
            _dead_set = set(dead)
            rest = [n for n in neurons if n not in _dead_set]
            random.shuffle(dead)
            random.shuffle(rest)
            neurons = dead + rest
        else:
            random.shuffle(neurons)
        attempts = 0
        for src in neurons:
            self._yield_point()
            if created >= budget:
                break
            tgt_pool = [t for t in targets if t != src and t not in self.snn.out_edges.get(src, {})]
            if not tgt_pool:
                continue
            random.shuffle(tgt_pool)
            for tgt in tgt_pool:
                attempts += 1
                # 基础概率 + 弱引导（同功能区倾向连接）
                prob = self.p["explore_prob"]
                if self._same_zone(src, tgt):
                    prob += self.p["weak_guide"] * 0.3
                if random.random() > prob:
                    continue
                # 弱权重连接（v2: 0.35-0.55 稳固）
                w = random.uniform(self.p["explore_weight_min"], self.p["explore_weight_max"])
                if self.snn.connect(src, tgt, weight=w, step=self.p["explore_step"]):
                    created += 1
                    self._stats["explored_edges"] += 1
                    # 2026-12-13 死端优先修复：每个 src 最多连 1 条边。
                    # 否则第一个死端会消耗全部 budget（12 条），337 个
                    # 死端需 337 轮才轮完。break 让 budget 覆盖更多死端。
                    break
                if created >= budget or attempts > budget * 30:
                    break
            if attempts > budget * 30:
                break
        return created

    def _is_fill(self, nid: int) -> bool:
        """未登记且无任何边的节点 = gap-fill 默认填充神经元（不是发育产生的）。

        2026-12-30 排查：semantic_domain 稀疏分配域/中继时从 num_neurons 起跳，
        add_neuron 的 gap-fill 把这些中间 id 填成默认 EXC（threshold 1.0、无边、
        不在 registered_at）。旧 `_explore_zone` 概念区把「无边无入」的死端当
        优先源、目标池又是全部 ≥220 节点 —— 同轮内死端串死端，长成 2-15 节点
        的树形孤岛（权重 0.35-0.55 < 中继阈值 1.0 → 永不放电 → 自锁）。

        止血：这类节点不参与常规探索（不当源也不当目标），只能被
        「征用 / 培育」（orphan_pool）显式取用 —— 那里有延迟/权重/阈值归一与
        验收释放，不会长成新的死树。
        """
        reg = getattr(self.snn, "_registered_at", None)
        if reg is None or nid in reg:
            return False
        return not self.snn.out_edges.get(nid) and not self.snn.in_edges.get(nid)

    def _has_incoming(self, nid: int) -> bool:
        """是否有入边（其他神经元指向它）。

        2026-12-13 优化：首次调用时一次扫描所有 out_edges 构建目标集合
        （O(E) 一次），后续 O(1) 查询。避免生产 1374 概念神经元 ×
        9800 边 = 1300 万次/tick 的重复扫描。
        """
        targets_set = getattr(self, "_all_targets_cache", None)
        if targets_set is None:
            targets_set = set()
            for src in self.snn.out_edges:
                targets_set.update(self.snn.out_edges[src].keys())
            self._all_targets_cache = targets_set
        return nid in targets_set

    def _concept_dead_end_count(self) -> int:
        """概念区纯死端（无入边且无出边）数量。

        2026-12-13：概念区探索的独立收敛判据。语块动态注册持续产生新
        概念神经元，死端数会自然回升，故以死端清零为目标导向停止
        （而非固定边数上限），避免概念区边无限增长。

        复用 _all_targets_cache 做入边判断（首次调用一次 O(E) 扫描）。
        """
        cached = getattr(self, "_concept_dead_cache", None)
        if cached is not None:
            return cached
        has_in = self._has_incoming  # 触发入边缓存构建
        count = 0
        for n in self.snn.neurons:
            nid = n.id
            if nid < _CONCEPT_START or n.neuron_type.value == "unused":
                continue
            if self._is_fill(nid):
                continue  # gap-fill 填充节点不算死端（不参与常规探索）
            if not self.snn.out_edges.get(nid) and not has_in(nid):
                count += 1
        self._concept_dead_cache = count
        return count

    def _same_zone(self, a: int, b: int) -> bool:
        """两个神经元是否同功能区。"""
        za = self._zone_of(a)
        zb = self._zone_of(b)
        return za is not None and za == zb

    def _zone_of(self, nid: int) -> Optional[str]:
        if _DEV_START <= nid <= _DEV_INPUT_END:
            return "input"
        if _DEV_OUTPUT_START <= nid <= _DEV_OUTPUT_END:
            return "output"
        if nid >= _CONCEPT_START and not _is_expression_mode_zone(nid):
            return "concept"
        if _is_expression_mode_zone(nid):
            return None  # 表达模式专属区，不属于任何发育功能区
        return None

    def _concept_targets(self) -> List[int]:
        """概念区探索目标池：所有实际存在的概念神经元（非 unused）。

        2026-12-13 修复：旧写死 _CONCEPT_START ~ _CONCEPT_START+40（220-259），
        但概念区已增殖到 1374 神经元（生产实测），id ≥260 的 1334 个概念
        神经元从未进入发育探索 → 348 个度0 死端（全部在 301-1559 范围）。
        """
        existing = []
        chain_nodes = self._chain_nodes()
        _sub_ids = _declared_subnet_ids()
        for n in self.snn.neurons:
            if (n.id >= _CONCEPT_START and n.neuron_type.value != "unused"
                    and n.id not in chain_nodes
                    and n.id not in _sub_ids
                    and not self._is_fill(n.id)):
                existing.append(n.id)
        return existing

    def _zone_targets(self, zone_name: str) -> List[int]:
        """功能区可连目标池（功能链方向）。

        每个功能区都包含自身区神经元（区内互连，保证单区也能形成骨架），
        跨区作为功能链补充：
        - input  → 自身输入区 + 输出区 + 概念区（感知→语义/动作）
        - output → 自身输出区 + 核心输出 + 概念区（动作→决策）
        - concept→ 自身概念区 + 核心输出（语义→决策）
        """
        targets = []
        # 用物理存在 + 概念区存在判断（不依赖 neuron_type）
        # 2026-12-13 修复：_proliferated_ids 重启后为空（不持久化），
        # 导致动态区（40-199）目标池缺失 → input/output 探索无目标。
        existing_ids = set()
        recycled = getattr(self.snn, "_recycled", set())
        for nid in range(_DEV_START, _DEV_END + 1):
            if nid < self.snn.num_neurons and nid not in recycled:
                existing_ids.add(nid)
        _sub_ids = _declared_subnet_ids()
        for n in self.snn.neurons:
            if (n.id >= _CONCEPT_START and n.id not in recycled
                    and n.id not in _sub_ids):
                existing_ids.add(n.id)
        if zone_name == "input":
            # 自身输入区 + 感知 → 动作/语义
            targets.extend([i for i in range(_DEV_START, _DEV_INPUT_END + 1) if i in existing_ids])
            targets.extend([i for i in range(_DEV_OUTPUT_START, _DEV_OUTPUT_END + 1) if i in existing_ids])
            targets.extend(self._concept_targets())
        elif zone_name == "output":
            # 自身输出区 + 动作 → 决策（核心输出 32-37）
            targets.extend([i for i in range(_DEV_OUTPUT_START, _DEV_OUTPUT_END + 1) if i in existing_ids])
            targets.extend([c for c in _CORE_OUTPUTS if c < self.snn.num_neurons])
            targets.extend(self._concept_targets())
        else:  # concept
            # 自身概念区 + 语义 → 决策
            targets.extend(self._concept_targets())
            targets.extend([c for c in _CORE_OUTPUTS if c < self.snn.num_neurons])
        # 去重
        return list(dict.fromkeys(targets))

    def _ensure_output_chain(self) -> int:
        """确保输出区(100-199)连到核心输出/概念区（打通决策链）。

        输出区神经元若无出边（死端），连到核心输出（32-37）或概念区，
        让"感知→动作→决策"链路完整。返回新建边数。
        """
        created = 0
        output_neurons = [
            nid for nid in range(_DEV_OUTPUT_START, _DEV_OUTPUT_END + 1)
            if nid in self._proliferated_ids
        ]
        if not output_neurons:
            return 0
        for out_nid in output_neurons:
            # 已有出边则无需打通
            if self.snn.out_edges.get(out_nid):
                continue
            # 连到核心输出（决策）
            for c in _CORE_OUTPUTS:
                if c < self.snn.num_neurons and c not in self.snn.out_edges.get(out_nid, {}):
                    w = random.uniform(self.p["explore_weight_min"], self.p["explore_weight_max"])
                    if self.snn.connect(out_nid, c, weight=w, step=self.p["explore_step"]):
                        created += 1
                        self._stats["output_chain_edges"] += 1
                        break  # 每输出神经元至少连一个核心输出
            # 若核心输出不可达，连概念区
            if created and not self.snn.out_edges.get(out_nid):
                concept_ids = self._concept_targets()
                if concept_ids:
                    c = random.choice(concept_ids)
                    w = random.uniform(self.p["explore_weight_min"], self.p["explore_weight_max"])
                    if self.snn.connect(out_nid, c, weight=w, step=self.p["explore_step"]):
                        created += 1
                        self._stats["output_chain_edges"] += 1
        if created:
            logger.info(f"development: output chain {created} edges (打通决策链)")
        return created

    # ── v3 培育：发育器主动长直线链（2026-12-30）──────────────
    def _cultivate_chains(self) -> int:
        """培育直线链：从有信号的种子出发，逐跳接空闲中继，长成 head→…→tail 线性链。

        与「修补」（orphan_pool.recruit：外部按需征用池中路径）的分工：
          · 修补 = 需求驱动（已知 src→dst 要几步），一次性把池中路径接上；
          · 培育 = 发育器的常规生长：没有 dst，从种子沿目标方向**每轮只长 1 节**，
            长满先 probation，放电才留用（不放电释放回池，不留死链）。

        直线怎么来（三个条件缺一不可）：
          1. 拓扑直 —— 每跳只接 1 个新节点，链内节点不再接别的边 →
             链内部 in=out=1，天然无分支（旧探索是「源随机连目标、目标又是
             另一个源」，同轮内串成树）。
          2. 几何直 —— 每跳等步长（总延迟均摊到各节）→ 布局的边弹簧理想边长
             ideal = A + B*step 处处相等，平衡解就是一条直线；链挂在主分量的
             种子上，会从主分量边缘笔直伸出去。
          3. 能传导 —— 中继权重 1.2、阈值 0.6（原 1.0）。0.35-0.55 的弱边传不过
             1.0 阈值 —— 这是孤岛永不放电的根因；不归一权重/阈值，长出来也是死链。
        """
        if not self.p.get("cultivate_enabled", True):
            return 0
        self._free_relay_cache = None
        created = 0
        # 先补足名额（新链同轮就长第一节），再推进已有链
        max_chains = int(self.p.get("cultivate_max_chains", 3))
        while sum(1 for c in self._chains.values()
                  if c["status"] in ("growing", "probation")) < max_chains:
            seed = self._pick_seed()
            if seed is None:
                break
            self._start_chain(seed)
        for cid in list(self._chains):
            ch = self._chains[cid]
            if ch["status"] == "growing":
                if self._grow_chain(cid):
                    created += 1
            elif ch["status"] == "probation":
                self._check_chain(cid)
        if created:
            self._chain_stats["edges"] += created
        return created

    def _pick_seed(self) -> Optional[int]:
        """种子：有信号来源的神经元（推理真放电过的优先，其次有放电有出边）。"""
        snn = self.snn
        used = self._chain_nodes()
        _sub_ids = _declared_subnet_ids()   # 2027-01-01：声明式子网专属区不当种子
        cands: List[int] = []
        for nid in getattr(snn, "_actual_firing_exc", None) or ():
            if nid in used or nid >= snn.num_neurons or _is_expression_mode_zone(nid):
                continue
            if nid < _CONCEPT_START and not (16 <= nid <= 27):
                continue  # 核心区/发育区不当种子（核心冻结）
            if nid in _sub_ids:
                continue
            cands.append(nid)
        if not cands:
            reg = getattr(snn, "_registered_at", {}) or {}
            for n in snn.neurons:
                nid = n.id
                if nid < _CONCEPT_START or nid in used or nid not in reg:
                    continue
                if _is_expression_mode_zone(nid):
                    continue
                if nid in _sub_ids:
                    continue
                if n.fire_count > 0 and snn.out_edges.get(nid):
                    cands.append(nid)
        if not cands:
            return None
        return random.choice(cands)

    def _start_chain(self, seed: int) -> int:
        """开一条新链：定目标（可选输出）、链长、每跳步长（总延迟均摊）。"""
        from services.brain.orphan_pool import split_steps
        snn = self.snn
        goal = None
        if random.random() < float(self.p.get("cultivate_goal_prob", 0.5)):
            outs = [n.id for n in snn.neurons
                    if n.neuron_type == NeuronType.OUTPUT]
            if outs:
                goal = random.choice(outs)
        hops = random.randint(int(self.p["cultivate_hops_min"]),
                              int(self.p["cultivate_hops_max"]))
        # 总延迟预算：hops ≤ budget ≤ min(10, hops*2)；带目标时给收尾边留 1 步
        cap = 9 if goal is not None else 10
        budget = random.randint(hops, min(cap, hops * 2))
        steps = split_steps(budget, hops, int(self.p.get("cultivate_step_max", 6)))
        self._chain_seq += 1
        cid = self._chain_seq
        self._chains[cid] = {
            "id": cid, "seed": seed, "goal": goal, "nodes": [seed],
            "steps": steps, "need_hops": hops, "head": seed, "delay": budget,
            "ticks": 0, "status": "growing", "fire_base": {},
            "orig_thr": {}, "newly_reg": [],
        }
        self._chain_stats["started"] += 1
        logger.info(
            "development: cultivate chain#%d seed=%d goal=%s hops=%d delay=%d",
            cid, seed, goal, hops, budget)
        return cid

    def _grow_chain(self, cid: int) -> int:
        """长一节：从空闲中继池取 1 个节点接在 head 后面（每轮 ≤1 节）。"""
        from services.brain.orphan_pool import activate_relay
        ch = self._chains[cid]
        if ch["head"] in _declared_subnet_ids():
            self._release_chain(cid, "head in declared subnet")
            return 0
        k = len(ch["nodes"]) - 1
        if k >= ch["need_hops"]:
            self._finish_chain(cid)
            return 0
        nxt = self._next_free_relay()
        if nxt is None:
            self._release_chain(cid, "no free relay")
            return 0
        snn = self.snn
        w = float(self.p["cultivate_relay_weight"])
        thr = float(self.p["cultivate_relay_threshold"])
        if nxt not in ch["orig_thr"]:
            ch["orig_thr"][nxt] = float(snn.neurons[nxt].threshold)
        reg = getattr(snn, "_registered_at", {}) or {}
        if nxt not in reg:
            ch["newly_reg"].append(nxt)
        activate_relay(snn, nxt, thr)
        if not snn.connect(ch["head"], nxt, weight=w, step=ch["steps"][k],
                           provenance="cultivate:chain"):
            self._release_chain(cid, "connect failed")
            return 0
        ch["nodes"].append(nxt)
        ch["head"] = nxt
        if len(ch["nodes"]) - 1 >= ch["need_hops"]:
            self._finish_chain(cid)
        return 1

    def _finish_chain(self, cid: int) -> None:
        """长满：可选的收尾边（亚阈值）+ 进入 probation 验收。"""
        ch = self._chains[cid]
        snn = self.snn
        if ch["goal"] is not None:
            gw = float(self.p.get("cultivate_goal_weight", 0.9))
            snn.connect(ch["head"], ch["goal"], weight=gw, step=1,
                        provenance="cultivate:chain")
        ch["status"] = "probation"
        ch["ticks"] = 0
        ch["fire_base"] = {nid: int(snn.neurons[nid].fire_count)
                           for nid in ch["nodes"]}

    def _check_chain(self, cid: int) -> None:
        """验收：观察窗内链上任一节点放电 → matured；超窗不放电 → released。"""
        ch = self._chains[cid]
        snn = self.snn
        fired = [nid for nid, b in ch["fire_base"].items()
                 if int(snn.neurons[nid].fire_count) > int(b)]
        if fired:
            self._chain_stats["matured"] += 1
            self._retire_chain(cid, "matured", fired=fired[:8])
            return
        ch["ticks"] += 1
        if ch["ticks"] >= int(self.p.get("cultivate_probation_ticks", 3)):
            self._release_chain(cid, "no fire in probation")

    def _release_chain(self, cid: int, reason: str) -> None:
        """释放：断链边、还原中继阈值与登记状态（节点回空闲池）。"""
        ch = self._chains.pop(cid, None)
        if ch is None:
            return
        snn = self.snn
        nodes = ch["nodes"]
        for a, b in zip(nodes, nodes[1:]):
            snn.disconnect(a, b)
        if ch["goal"] is not None:
            snn.disconnect(ch["head"], ch["goal"])
        for nid in nodes[1:]:
            try:
                snn.neurons[nid].threshold = float(ch["orig_thr"].get(nid, 1.0))
            except Exception:
                pass
        reg = getattr(snn, "_registered_at", None)
        if reg is not None:
            for nid in ch["newly_reg"]:
                reg.pop(nid, None)
        self._chain_stats["released"] += 1
        self._retire_chain(cid, "released", reason=reason)

    def _retire_chain(self, cid: int, status: str, **extra) -> None:
        ch = self._chains.pop(cid, None)
        if ch is None:
            return
        rec = {"id": cid, "seed": ch["seed"], "goal": ch["goal"],
               "nodes": list(ch["nodes"]), "hops": len(ch["nodes"]) - 1,
               "delay": ch["delay"], "status": status}
        rec.update(extra)
        self._chain_history.append(rec)
        if len(self._chain_history) > 50:
            del self._chain_history[:-50]
        logger.info("development: chain#%d %s (%s)", cid, status,
                    extra.get("reason", ""))

    def _next_free_relay(self) -> Optional[int]:
        if self._free_relay_cache is None:
            from services.brain.orphan_pool import free_relay_nodes
            used = self._chain_nodes()
            self._free_relay_cache = [
                n for n in free_relay_nodes(self.snn) if n not in used]
        if not self._free_relay_cache:
            return None
        return self._free_relay_cache.pop(
            random.randrange(len(self._free_relay_cache)))

    def _chain_nodes(self) -> Set[int]:
        out: Set[int] = set()
        for ch in self._chains.values():
            out.update(ch["nodes"])
            if ch["goal"] is not None:
                out.add(ch["goal"])
        return out

    def _evolve_steps(self, time: int) -> int:
        """发育边步长演化（v3：连续时延判据 + 全网络覆盖）。

        v3（2026-12-14 用户「步长绝大多数都是1，说明时间感知有问题」）：
        - 候选区从动态区(40-199)扩到全部非核心边（概念区 220+ 也参与）
        - 判据从二值化 weight>=0.4 改为实测放电时延（连续值）
        - 不再受 `created > 0` 耦合（结构饱和时仍演化）
        """
        evolved = 0
        t = time if time > 0 else self.snn.time
        recent_fire = getattr(self.snn, "_recent_fire", {})
        # 2026-12-31：声明式 persist 子网（snn_subnets.json 的 clock 环等）的边不参与
        # 步长演化——发育器按「最近邻时延分位」改写边 step（实测线上 22234→22235 从
        # 6 被改成 3，时钟周期 11→8，节律不可复现）。凡端点落在 P（persist 子网）的
        # 边一律冻结：环内边 + 种子入边 + 专用读出边（相位才不会漂）。
        try:
            _P = self.snn._persist_ids() or frozenset()
        except Exception:
            _P = frozenset()
        # 2027-01-01：声明式子网专属区（clock/latch）的边同样冻结——它们的 step 是
        # 手写时序的一部分。实测：latch 的置位入边 45148→45272 被改成 step 5，
        # 单拍中继脉冲 5 拍后才到，S0 只累到 0.6 永不放电（latch 静默失效）。
        _Z = _declared_subnet_ids()
        # 2027-01-01：声明式配置 `edges` 里显式声明过的边（step 是手写时序）同样
        # 冻结——否则 logic_bit 中继的叠加边（45153/45154→45463）会被按权重分位
        # 改到 step 5，脉冲永远赶不上同一窗口里的使能。
        _DE = _declared_edge_pairs()
        # 候选发育边（40-199，冷却期外，且权重≥keep_weight——将被保留的边）
        # 弱边（<keep_weight）会被修剪，演化无意义，不纳入候选。
        candidates = []
        for src in list(self.snn.out_edges.keys()):
            for tgt, conn in list(self.snn.out_edges[src].items()):
                # v3（2026-12-14 用户「步长绝大多数都是1，说明时间感知有问题」）：
                # 候选区从动态区(40-199)扩到全部非核心边。原逻辑概念区(220+，
                # 生产 7468 边占 72%)完全不参与演化，全网步长分布只有动态区
                # 2737 边能演，却坍缩到 {1: 10262, 8: 83} 两端。
                # 核心区(<40，固定拓扑)冻结；专用槽 200-219 也冻结（感受/中继固定），
                # 概念区 220+ 参与演化。
                if src < _CORE_OUTPUTS[0] or tgt < _CORE_OUTPUTS[0]:
                    continue
                if src in _P or tgt in _P:          # persist 子网边冻结（2026-12-31）
                    continue
                if src in _Z or tgt in _Z:          # 声明式子网专属区边冻结（2027-01-01）
                    continue
                if (src, tgt) in _DE:               # 声明式配置边步长冻结（2027-01-01）
                    continue
                if src < _CONCEPT_START and src >= 200 and src < 220:
                    continue
                if tgt < _CONCEPT_START and tgt >= 200 and tgt < 220:
                    continue
                if conn.weight < self.p["keep_weight"]:
                    continue
                # 2026-12-30：培育/征用边（provenance=cultivate:/recruit:）的步长是
                # 刻意归一的总延迟（等步长直线 / need_delay），不参与分位重写——
                # 否则刚接好的直线会被「无证据弱边按权重分位」重新打散到 step 5/6。
                prov = str(getattr(conn, "provenance", "native"))
                if prov.startswith("cultivate:") or prov.startswith("recruit:"):
                    continue
                if t - self._step_change_time.get((src, tgt), -10**6) < self.p["step_evolve_cooldown"]:
                    continue
                candidates.append((src, tgt, conn))
        if not candidates:
            return 0

        # v5（2026-12-14「step=4 集中」）：相对快慢分位判据。
        # 前几版失败的根因链：
        #   v3 二值化 weight>=0.4 → 弱边全顶到 step_max，双端坍缩
        #   v4 最近邻配对绝对时延 → 全网时延本身集中在 4-5，依旧对称双峰；
        #       且 step 反哺放电时序形成自证锁定（step大→传播慢→时延大→step更大）
        # 结论：快慢是**相对**量，绝对时延不携带「这条边比别的快还是慢」的信息。
        # 本版：有放电证据的边按最近邻时延做**全局分位**映射到 [step_min,6]；
        #       无证据边保持当前 step（不强行扰动）。
        MIN_LAG, MAX_LAG = self.p["step_min"], self.p["step_max"]
        CAP = min(MAX_LAG, 6)  # 生产实测时延中位数最大 6，封顶避免极端

        # 1. 收集有证据边的最近邻时延中位（用于全局分位）
        lag_items = []      # [(src,tgt), med_lag]
        lag_cache = {}      # (src,tgt) -> med_lag or None
        for src, tgt, conn in candidates:
            src_hist = recent_fire.get(src, [])
            tgt_hist = recent_fire.get(tgt, [])
            lags = nearest_neighbor_lags(src_hist, tgt_hist)
            if lags:
                lags.sort()
                med = lags[len(lags) // 2]
                lag_cache[(src, tgt)] = med
                lag_items.append(((src, tgt), med))
            else:
                lag_cache[(src, tgt)] = None

        # 2. 两类边各自全局分位 → 目标步长（时延越小越快；权重越强越快）
        lag_step_map = relative_step_map(lag_items, MIN_LAG, CAP, inverse=False)

        # 无证据边（长期不激活的弱连接）按**权重全局分位**映射，保证步长
        # 分布不被压到端点。此前用绝对权重映射（cap - norm*(cap-min)）会把
        # 权重 0.38-0.40 的边全顶到 step_max（双端坍缩根因）；分位版按相对
        # 强弱铺开，弱边自然落在大步长侧但不越界。
        weight_items = [
            ((src, tgt), conn.weight)
            for src, tgt, conn in candidates
            if lag_cache.get((src, tgt)) is None
        ]
        weight_step_map = relative_step_map(
            weight_items, MIN_LAG, CAP, inverse=True)

        # 3. 确定性取边：优先「有证据且步长不匹配」，其次无证据边按权重分位，
        #    同档内按权重降序保证确定性。
        scored = []
        for src, tgt, conn in candidates:
            med = lag_cache.get((src, tgt))
            if med is not None and (src, tgt) in lag_step_map:
                ts = lag_step_map[(src, tgt)]
                pri = 0 if ts != conn.step else 1
            elif (src, tgt) in weight_step_map:
                ts = weight_step_map[(src, tgt)]
                pri = 1 if ts != conn.step else 2
            else:
                ts = conn.step
                pri = 3
            scored.append((pri, ts, -conn.weight, src, tgt, conn))
        scored.sort(key=lambda e: (e[0], e[2], e[3], e[4]))
        n_evolve = max(1, int(len(candidates) * self.p["step_evolve_rate"]))
        for _pri, ts, _w, src, tgt, conn in scored[:n_evolve]:
            if ts == conn.step:
                continue
            self.snn.set_step(src, tgt, ts)
            self._step_change_time[(src, tgt)] = t
            evolved += 1
        return evolved

    def _build_guide_map(self, dev_neurons: List[int]) -> Dict[int, Optional[str]]:
        """构建弱引导映射：神经元 → 先验群标签。

        用 ID 区间做粗引导（输入槽 40-99 → "percept"，输出槽 100-199 → "action"），
        这是弱引导（非硬编码），只倾向同群连接，不强制。
        """
        guide: Dict[int, Optional[str]] = {}
        for nid in dev_neurons:
            if _DEV_INPUT_END >= nid >= _DEV_START:
                guide[nid] = "percept"
            elif _DEV_OUTPUT_END >= nid >= _DEV_OUTPUT_START:
                guide[nid] = "action"
            else:
                guide[nid] = None
        return guide

    # ── Stage 3: 分化期 ──────────────────────────────────
    def differentiate(self, time: int = 0) -> Dict:
        """自发分簇成功能脑区（感知/语义/决策）。

        用拓扑 BFS + 活跃度聚类，加弱引导。
        返回分簇结果（每簇神经元列表）。
        """
        dev_neurons = [
            i for i in range(_DEV_START, _DEV_END + 1)
            if i in self._proliferated_ids
        ]
        clusters = self._cluster_by_activity(dev_neurons)
        self._stats["clusters"] = [list(c) for c in clusters]
        self._set_stage("differentiated")
        # SOM 自组织映射（Kohonen 竞争学习）：分化期组织拓扑
        # 让相邻神经元响应相似输入（拓扑保持映射），非事后分簇。
        som_updated = self.som_organize(dev_neurons)
        return {"clusters": [list(c) for c in clusters], "count": len(clusters),
                "som_updated": som_updated}

    def som_organize(self, dev_neurons: Optional[List[int]] = None) -> int:
        """SOM 自组织映射（Kohonen 竞争学习），事前组织拓扑。

        用发育区神经元的**输入边权重向量**作为感受野（receptive field），
        竞争学习组织这些向量：

            1. 随机采样一个输入向量（来自某神经元的输入边权重）
            2. 找最近神经元（赢者，欧氏距离最小）
            3. 更新赢家 + 拓扑邻域内的神经元：
               w_new = w + lr * h(nb, win) * (input - w)

        高斯邻域 h(nb, win) = exp(-d²/(2σ²))，d 是拓扑距离（BFS 跳数）。
        效果：拓扑相邻的神经元权重靠拢 → 响应相似输入（拓扑保持映射）。
        这是 SOM 与"事后分簇"的本质区别：分簇是分析已有结构，
        SOM 是**组织**结构让映射有序。

        安全：只动发育区（40-199）突触权重，不动核心区、不新增神经元。
        只更新已存在的发育区连接（不添加新边），保证不破坏 12/12。

        Args:
            dev_neurons: 发育区神经元列表（默认用已增殖）

        Returns:
            被更新的神经元数
        """
        if not self.p.get("som_enabled", True):
            return 0
        if dev_neurons is None:
            dev_neurons = [
                i for i in range(_DEV_START, _DEV_END + 1)
                if i in self._proliferated_ids
            ]
        if len(dev_neurons) < self.p.get("som_min_neurons", 8):
            return 0  # 神经元太少，SOM 无意义
        # 每个神经元的输入权重向量（感受野）
        vectors = {}
        for nid in dev_neurons:
            in_w = [c.weight for c in self.snn.in_edges.get(nid, {}).values()]
            if in_w:
                vectors[nid] = in_w
        if len(vectors) < 3:
            return 0  # 太少有输入边的神经元
        # 拓扑距离（BFS 跳数）
        topo = self._bfs_distances(dev_neurons)
        # 拓扑邻居（半径内）
        lr = self.p.get("som_lr", 0.05)
        sigma = self.p.get("som_sigma", 1.0)
        nb_radius = self.p.get("som_neighborhood", 2)
        epochs = self.p.get("som_epochs", 3)
        updated = 0
        for _ in range(epochs):
            # 随机采样一个输入向量
            src_id = random.choice(list(vectors.keys()))
            input_vec = vectors[src_id]
            # 找赢家：欧氏距离最小的神经元
            winner = self._som_winner(input_vec, vectors, topo)
            if winner is None:
                continue
            # 更新赢家 + 拓扑邻域
            for nid in dev_neurons:
                if nid not in vectors:
                    continue
                d = topo.get((winner, nid), nb_radius + 1)
                if d > nb_radius:
                    continue
                h = math.exp(-(d * d) / (2 * sigma * sigma))
                vec = vectors[nid]
                # 更新每个权重分量（只更新已有连接）
                for idx, c in enumerate(self.snn.in_edges.get(nid, {}).values()):
                    if idx < len(input_vec):
                        new_w = c.weight + lr * h * (input_vec[idx] - c.weight)
                        c.weight = max(-1.0, min(3.0, new_w))
                updated += 1
        if updated:
            self._stats["som_updates"] = self._stats.get("som_updates", 0) + updated
        return updated

    def _som_winner(self, input_vec: List[float], vectors: Dict[int, List[float]],
                    topo: Dict) -> Optional[int]:
        """SOM 赢家：欧氏距离最小的神经元（忽略拓扑）。"""
        best = None
        best_d = float("inf")
        for nid, vec in vectors.items():
            d = sum((a - b) ** 2 for a, b in zip(vec, input_vec)) ** 0.5
            if d < best_d:
                best_d = d
                best = nid
        return best

    def _bfs_distances(self, nodes: List[int]) -> Dict[Tuple[int, int], int]:
        """拓扑 BFS 距离矩阵（节点间最短跳数）。"""
        node_set = set(nodes)
        dist = {}
        for src in nodes:
            if src not in node_set:
                continue
            visited = {src}
            queue = [(src, 0)]
            while queue:
                cur, d = queue.pop(0)
                if (src, cur) not in dist:
                    dist[(src, cur)] = d
                for tgt in self.snn.out_edges.get(cur, {}):
                    if tgt in node_set and tgt not in visited:
                        visited.add(tgt)
                        queue.append((tgt, d + 1))
        return dist

    def _cluster_by_activity(self, dev_neurons: List[int]) -> List[List[int]]:
        """拓扑 BFS 分簇 + 活跃度加权。

        复用 SNN 的 _cluster_by_topology（若存在），否则 BFS 实现。
        """
        if not dev_neurons:
            return []
        # 优先用 SNN 现有聚类（拓扑距离）
        if hasattr(self.snn, "_cluster_by_topology"):
            try:
                clusters = self.snn._cluster_by_topology(dev_neurons)
                return [c for c in clusters if len(c) >= self.p["min_cluster_size"]]
            except Exception:
                pass
        # 回退：简单 BFS
        return self._bfs_clusters(dev_neurons)

    def _bfs_clusters(self, dev_neurons: List[int]) -> List[List[int]]:
        """BFS 跳数聚类（拓扑连通性）。"""
        region_set = set(dev_neurons)
        unvisited = set(dev_neurons)
        clusters = []
        while unvisited:
            seed = min(unvisited)
            queue = [(seed, 0)]
            cluster = set()
            visited = {seed}
            while queue:
                node, d = queue.pop(0)
                if d > self.p["cluster_hop"]:
                    continue
                if node in region_set:
                    cluster.add(node)
                if d == self.p["cluster_hop"]:
                    continue
                for nb in list(self.snn.out_edges.get(node, {}).keys()):
                    if nb not in visited:
                        visited.add(nb)
                        queue.append((nb, d + 1))
                for nb in list(self.snn.in_edges.get(node, {}).keys()):
                    if nb not in visited:
                        visited.add(nb)
                        queue.append((nb, d + 1))
            clusters.append(sorted(cluster))
            unvisited -= cluster
        return [c for c in clusters if len(c) >= self.p["min_cluster_size"]]

    # ── 突触修剪（STDP 后收敛）──────────────────────────
    def prune_weak_synapses(self) -> int:
        """剪除弱突触（权重 < keep_weight），突触收敛。

        只剪正权重弱边（兴奋性冗余）；负权重抑制边（侧向抑制）
        是功能性的，不剪。

        移植突触（provenance=ported:*）同样纳入修剪范围——移植内容不豁免：
        被移植的结构若长期无用（权重低于 keep_weight），SNN 有权剪掉。
        """
        pruned = 0
        for src in list(self.snn.out_edges.keys()):
            for tgt in list(self.snn.out_edges[src].keys()):
                conn = self.snn.out_edges[src][tgt]
                in_dev = _DEV_START <= src <= _DEV_END and _DEV_START <= tgt <= _DEV_END
                is_ported = str(getattr(conn, "provenance", "native")).startswith("ported:")
                # 发育区连接 或 移植突触（移植不豁免修剪门控）
                if not (in_dev or is_ported):
                    continue
                if 0 < conn.weight < self.p["keep_weight"]:
                    prov = getattr(conn, "provenance", "native")
                    self.snn.disconnect(src, tgt)
                    pruned += 1
                    if prov.startswith("ported:"):
                        logger.info(f"development: pruned ported synapse ({src}->{tgt}, {prov})")
        if pruned:
            self._stats["pruned_edges"] += pruned
            logger.info(f"development: pruned {pruned} weak synapses (total {self._stats['pruned_edges']})")
        return pruned

    # ── 侧向抑制（分化期，防过度收敛）──────────────────
    def apply_lateral_inhibition(self, clusters: List[List[int]]) -> int:
        """同簇内加弱侧向抑制，防过度收敛成单簇。

        簇内神经元之间加弱抑制边（负权重），鼓励分化。
        """
        added = 0
        for cluster in clusters:
            for i, src in enumerate(cluster):
                for tgt in cluster[i + 1:]:
                    if tgt in self.snn.out_edges.get(src, {}):
                        continue
                    w = -self.p["lateral_inhibition"]
                    if self.snn.connect(src, tgt, weight=w, step=1):
                        added += 1
        if added:
            logger.info(f"development: lateral inhibition {added} edges")
        return added

    # ── 状态 ────────────────────────────────────────────
    def _set_stage(self, stage: str):
        """设置发育阶段（只前进不回退）。

        设计：发育不可逆（embryo→proliferating→exploring→differentiated）。
        成熟期（differentiated）的一次增殖不应把 stage 退回 proliferating——
        那会让 _inh_ratio() 从 8:1 变宽到 12:1，抑制目标比例失准。
        """
        if stage not in _STAGE_ORDER:
            return
        idx_new = _STAGE_ORDER.index(stage)
        idx_cur = _STAGE_ORDER.index(self.stage) if self.stage in _STAGE_ORDER else -1
        if idx_new <= idx_cur:
            return  # 只前进不回退
        self.stage = stage
        self.stage_history.append(stage)

    def status(self) -> Dict:
        """发育状态（可观测 /brain/dev/status）。"""
        dev_neurons = [
            i for i in range(_DEV_START, _DEV_END + 1)
            if i in self._proliferated_ids
        ]
        dev_edges = [
            (src, tgt) for src in self.snn.out_edges
            for tgt in self.snn.out_edges[src]
            if _DEV_START <= src <= _DEV_END and _DEV_START <= tgt <= _DEV_END
        ]
        # dev_neurons 诚实反映物理节点数（与 _backfill_capacity 一致）：
        # _proliferated_ids 重启后为空（不持久化），若只用它会误报 0。
        n = self.snn.num_neurons
        physical_dev = sum(
            1 for nid in list(range(_DEV_START, _DEV_END + 1)) +
            list(range(_EXTENSION_START, _EXTENSION_START + _EXTENSION_CAP))
            if nid < n and nid not in self.snn._recycled
        )
        return {
            "stage": self.stage,
            "stage_history": self.stage_history,
            "dev_neurons": physical_dev,
            "dev_edges": len(dev_edges),
            "dev_neuron_ids": dev_neurons[:50],
            "proliferated": self._stats["proliferated"],
            "explored_edges": self._stats["explored_edges"],
            "pruned_edges": self._stats["pruned_edges"],
            "recycled_neurons": self._stats.get("recycled_neurons", 0),
            "clusters": self._stats["clusters"],
            "zone_explored": self._stats.get("zone_explored", {}),
            "output_chain_edges": self._stats.get("output_chain_edges", 0),
            "step_evolve_events": self._stats.get("step_evolve_events", 0),
            "cultivated_edges": self._stats.get("cultivated_edges", 0),
            "chains": {
                "active": len(self._chains),
                **self._chain_stats,
                "history": self._chain_history[-5:],
            },
            "params": self.p,
            # 方案 B：硬件算力绑定状态（可观测）
            "hw": self.hw_status(),
        }

    def set_max_proliferate(self, new_max: int) -> int:
        """热调整增殖上限（方案 B：运行中自适应）。

        用户 2026-12-09：max_proliferate 动态绑定设备算力。
        运行中负载变化时，SNN 可收缩/放宽增殖上限（护栏，防神经元无度膨胀）。

        Args:
            new_max: 新增殖上限（≥ 下限保护，取整到 10 的倍数）

        Returns:
            实际生效的上限
        """
        new_max = max(_HW_MIN_MAX_PROLIFERATE, int(new_max))
        new_max = int(new_max // 10 * 10)
        self.p["max_proliferate"] = new_max
        return new_max

    def _sync_hw_cap(self, force: bool = False) -> int:
        """按当前硬件算力同步增殖上限（动态绑定）。

        每 _HW_DETECT_MIN_INTERVAL 秒探测一次硬件（防每 tick 重读 /proc），
        算力上限 = compute_max_proliferate(hw, ratio)。
        若算力上限变化，热调整 max_proliferate。

        Args:
            force: True 时忽略探测间隔强制同步（首次/手动调用）

        Returns:
            当前生效的算力上限
        """
        import time as _t
        now = _t.time()
        if force or (now - self._hw_last_detect) >= _HW_DETECT_MIN_INTERVAL:
            self._hw_info = detect_hardware()
            self._hw_cap = compute_max_proliferate(
                self._hw_info, self._hw_ratio_cpu, self._hw_ratio_mem)
            self._hw_last_detect = now
            # 若算力上限与当前参数不一致，热调整（护栏）
            if self._hw_cap != self.p.get("max_proliferate"):
                logger.info(
                    f"development: hw cap sync max_proliferate "
                    f"{self.p.get('max_proliferate')} -> {self._hw_cap} "
                    f"(cpu_ratio={self._hw_ratio_cpu}, mem_ratio={self._hw_ratio_mem})")
                self.set_max_proliferate(self._hw_cap)
        return self._hw_cap

    def hw_status(self) -> Dict:
        """硬件算力绑定状态（/brain/dev/status 可观测）。"""
        return {
            "hw_info": self._hw_info,
            "hw_cap": self._hw_cap,
            "hw_ratio_cpu": self._hw_ratio_cpu,
            "hw_ratio_mem": self._hw_ratio_mem,
            "hw_last_detect": self._hw_last_detect,
        }

    def run_development_cycle(self, time: int = 0, pressure: float = 0.0) -> Dict:
        """完整发育循环（增殖→探索→分化→修剪），幂等渐进。

        供 Brain Core tick 或手动调用。
        收敛机制：达到 max_dev_edges 后转为修剪最弱边（防 667 边暴涨）。

        Args:
            time: 时间步
            pressure: 内部增殖压力 0~1，超过 0.5 时自主突破基础上限增殖
        """
        # 硬件算力绑定（方案 B）：增殖前同步算力上限（护栏，防无度膨胀）
        self._sync_hw_cap(force=not bool(self._hw_cap))
        # P1：每周期重置死抑制复用标记（上周期复活的 ID 本周期可再用，
        # 但要先判断它是否仍死——重连后仍零放电的才进池）
        self._dead_inh_used = set()
        self._dead_inh_cache = None
        # 抑制补齐（ZZCC8）：分区欠抑制一次性补齐。生产分区失衡
        # （兴奋体 4800 兴奋 0 抑制、概念区 160 兴奋 0 抑制）是 _refill_inhibitory
        # 只按全局 ratio 且每次只补 1 个导致的。分区补齐 + 死抑制重连
        # 在发育循环里显式执行（幂等：无缺口则 no-op）。
        self._fill_inhibition_gaps()
        # 增殖（若动态区未满；压力感知：SNN 觉得神经元不够时自主突破上限）
        effective_max = self._effective_max_proliferate(pressure)
        # 丰度轴减侧：零度神经元回收（双向闭环）
        # 已达上限（proliferated >= effective_max）时优先回收零度节点——
        # 增殖加侧与回收减侧构成双向平衡：容量饱和时先回收无用节点，
        # 再考虑增殖（避免“长而不剪”：只增不减导致结构膨胀）
        if self._stats["proliferated"] >= effective_max:
            self.recycle_zero_neurons(time=time)
            # 饱和时仍补抑制：修复失衡而非扩容，不占增殖额度。
            # 生产 _stats[proliferated]=360 >= effective_max=200 恒走此分支，
            # 若不在这里补抑制，_refill_inhibitory 永不触发（670:1 根因）。
            self._refill_inhibitory(
                budget=self.p.get("proliferate_size", 20), time=time)
        if self._stats["proliferated"] < effective_max:
            self.proliferate(time=time, pressure=pressure)
        # 突触探索（边数上限内）
        self.explore_synapses(time=time)
        # 分化（周期刷新）
        clusters = self.differentiate(time=time)
        # 突触修剪：收敛机制
        # - 每 prune_every 步剪弱边
        # - 达到 max_dev_edges 后剪 prune_ratio 最弱边（防过度生长）
        current_dev_edges = self._count_dev_edges()
        if current_dev_edges >= self.p["max_dev_edges"]:
            self._prune_weakest(self.p["prune_ratio"])
        elif time % self.p["synapse_prune_every"] == 0 and time > 0:
            self.prune_weak_synapses()
        return {"stage": self.stage, **self.status()}

    def _prune_weakest(self, ratio: float) -> int:
        """剪除发育区最弱的 ratio 比例边（收敛，防过度生长）。

        多尺度边（step≠1）优先保留——它们是发育产生的结构，
        权重即使略低也不剪（除非全部都是多尺度边）。
        """
        dev_edges = [
            (s, t, self.snn.out_edges[s][t].weight, self.snn.out_edges[s][t].step)
            for s in self.snn.out_edges
            for t in self.snn.out_edges[s]
            if _DEV_START <= s <= _DEV_END and _DEV_START <= t <= _DEV_END
        ]
        if not dev_edges:
            return 0
        # 排序：step=1 的弱边先剪（多尺度 step≠1 排后，优先保留）
        # 注意：bool 排序 False < True，用 (step != 1) 让 step≠1 的边排后
        dev_edges.sort(key=lambda e: (e[3] != 1, e[2]))
        n_prune = max(1, int(len(dev_edges) * ratio))
        pruned = 0
        for s, t, _w, _step in dev_edges[:n_prune]:
            self.snn.disconnect(s, t)
            pruned += 1
        if pruned:
            self._stats["pruned_edges"] += pruned
            logger.info(f"development: converged-pruned {pruned} edges (ratio {ratio})")
        return pruned

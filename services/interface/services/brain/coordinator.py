"""services/brain/coordinator.py — 脑区协调器

类脑推理的核心调度层。取代旧的 L1→L2→L3 瀑布推理，改为：

1. 并行激活各脑区（asyncio.gather）
2. 收集候选结果
3. 加权融合 + 冲突解决 + 一致性增强
4. 产出最终 CognitionResult

脑区清单：
- RuleRegion        — L1 规则推理（低成本，窄范围）
- StatisticalRegion — L2 统计推理（低成本，模式匹配）
- LLMRegion         — L3 LLM 推理（高成本，宽范围）
- SemanticRegion    — 语义记忆检索（enrichment）
- EpisodicRegion    — 情景记忆检索（enrichment）

集成策略：
- 共识增强：多脑区同意 → 置信度加成
- 冲突仲裁：加权投票，权重由脑区类型决定
- 偏离检测：某脑区显著优于其他 → 信任该脑区
- 记忆增强：语义/情景记忆作为上下文注入，不直接决策
"""
from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional

from models.brain import Action, CognitionResult, NeuralSignal

logger = logging.getLogger("brain.coordinator")


@dataclass
class RegionResult:
    """单个脑区的推理输出。"""
    region: str                        # rule / statistical / llm / semantic / episodic
    ok: bool = True
    result: Optional[CognitionResult] = None
    context: Dict[str, Any] = field(default_factory=dict)
    elapsed_ms: float = 0.0
    tokens: int = 0
    error: str = ""
    timeout: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "region": self.region,
            "ok": self.ok,
            "has_result": self.result is not None,
            "decision": self.result.decision if self.result else None,
            "confidence": self.result.confidence if self.result else 0.0,
            "elapsed_ms": round(self.elapsed_ms, 1),
            "tokens": self.tokens,
            "timeout": self.timeout,
            "error": self.error,
        }


# 脑区权重配置（用于融合决策）
_REGION_WEIGHTS: Dict[str, float] = {
    "rule":        0.80,   # 规则引擎：高置信度但窄范围
    "statistical": 0.60,   # 统计推理：模式匹配，中等置信度
    "llm":         0.40,   # LLM：宽范围但可变置信度；429限流/温度致抖动，降权避免顶层拉偏
    "snn":         0.55,   # SNN：脉冲神经网络，训练后精准匹配
    "semantic":    0.20,   # 语义记忆：仅做上下文增强
    "episodic":    0.20,   # 情景记忆：仅做上下文增强
}

# 冲突时，按优先级决定最终决策方向
_DECISION_PRIORITY: Dict[str, int] = {
    "reject": 5,          # 拒绝优先（安全侧）
    "escalate": 4,        # 升级人工
    "flag": 3,            # 标记待审
    "need_info": 2,       # 需要更多信息
    "auto_approve": 1,    # 自动批准（最低优先级）
    "approve": 1,
    "no_action": 0,
    "chat": 0,            # 闲聊：不参与安全侧仲裁
    "reply": 0,           # 知识回复：不参与仲裁
}


class RegionCoordinator:
    """脑区并行协调器。

    用法：
        coordinator = RegionCoordinator()
        # 注册各脑区
        coordinator.register("rule", rule_fn)
        coordinator.register("statistical", stat_fn)
        coordinator.register("llm", llm_fn)
        coordinator.register("semantic", semantic_fn)
        coordinator.register("episodic", episodic_fn)
        # 并行执行 + 融合
        result = await coordinator.run(signal, context)
    """

    def __init__(self):
        self._regions: Dict[str, Callable] = {}
        self._region_weights: Dict[str, float] = dict(_REGION_WEIGHTS)
        self._shadow_regions: set[str] = set()

    def register(self, region: str, fn: Callable, weight: Optional[float] = None) -> None:
        """注册脑区推理函数。

        fn 签名: async (signal: NeuralSignal, context: Dict, budget: RegionBudget) -> RegionResult
        """
        self._regions[region] = fn
        if weight is not None:
            self._region_weights[region] = weight
        if region.startswith("shadow:"):
            self._shadow_regions.add(region)

    def set_weight(self, region: str, weight: float) -> None:
        self._region_weights[region] = weight

    async def run(
        self,
        signal: NeuralSignal,
        context: Dict[str, Any],
        plan: Optional[Dict[str, Any]] = None,  # from ComputeBudget.allocate()
        timeout_ms: float = 30000.0,
    ) -> CognitionResult:
        """并行执行所有启用的脑区，融合结果后返回。

        Args:
            signal: 输入信号
            context: 上下文字典（工作记忆、记忆上下文等）
            plan: 算力预算分配（{region: RegionBudget}），None 表示全部启用
            timeout_ms: 总超时（毫秒）

        Returns:
            CognitionResult — 融合后的最终认知结果
        """
        start = time.time()
        plan = plan or {}

        # 收集启用的脑区
        enabled_regions: List[str] = []
        skipped: Dict[str, str] = {}
        for name, fn in self._regions.items():
            budget = plan.get(name)
            if budget is not None and not getattr(budget, "allowed", True):
                skipped[name] = "intent 不激活"
            else:
                enabled_regions.append(name)

        # 主脑区：并行执行（shadow 不参与并行，改为后置串行，保证读到主决策）
        main_regions = [n for n in enabled_regions if n not in self._shadow_regions]
        shadow_regions = [n for n in enabled_regions if n in self._shadow_regions]

        tasks_map: Dict[asyncio.Task, str] = {}
        for name in main_regions:
            fn = self._regions[name]
            budget = plan.get(name)
            task = asyncio.ensure_future(self._run_region(name, fn, signal, context, budget))
            tasks_map[task] = name

        processed: List[RegionResult] = []
        deadline = start + timeout_ms / 1000.0
        try:
            for coro in asyncio.as_completed(list(tasks_map.keys()), timeout=timeout_ms / 1000.0):
                try:
                    r = await coro
                    processed.append(r)
                except Exception as e:
                    # 找到对应的 region name
                    pass  # 异常已在 _run_region 中处理
        except asyncio.TimeoutError:
            # 全局超时——收集已完成的，标记未完成的
            elapsed_now = (time.time() - start) * 1000
            completed_names = {r.region for r in processed}
            for task, name in tasks_map.items():
                if name not in completed_names and not task.done():
                    task.cancel()
                    processed.append(RegionResult(
                        region=name, ok=False, error="超时",
                        elapsed_ms=elapsed_now, timeout=True,
                    ))
                elif name not in completed_names and task.done():
                    # task 完成但 as_completed 循环已退出
                    try:
                        r = task.result()
                        if isinstance(r, RegionResult):
                            processed.append(r)
                    except Exception:
                        pass
            logger.warning("coordinator: global timeout after %dms, %d/%d regions completed",
                          int((time.time() - start) * 1000), len(processed), len(enabled_regions))

        # 加上跳过的脑区
        for name, reason in skipped.items():
            processed.append(RegionResult(region=name, ok=False, error=reason,
                                          elapsed_ms=0, timeout=False))

        # shadow 后置串行：主脑区全部完成后，再让 shadow 读取主决策进行观察
        # 这样 agreement/disagreement 才有真实对照（避免抢跑读到空主决策）
        shadow_tasks: List[asyncio.Task] = []
        for name in shadow_regions:
            fn = self._regions[name]
            budget = plan.get(name)
            shadow_tasks.append(asyncio.ensure_future(
                self._run_region(name, fn, signal, context, budget, shadow=True)
            ))
        if shadow_tasks:
            for st in asyncio.as_completed(shadow_tasks):
                try:
                    r = await st
                    processed.append(r)
                except Exception:
                    pass

        # 融合
        final = self._integrate(signal, processed, context)
        total_ms = (time.time() - start) * 1000

        logger.debug("coordinator: %dms, %d regions active, %d skipped, decision=%s conf=%.2f",
                      total_ms, len(enabled_regions), len(skipped), final.decision, final.confidence)

        # 慢请求分脑区耗时（冷启动首问 13~18s 时用来定位，只打印慢的）
        if total_ms > 2000:
            try:
                _br = ", ".join(
                    "%s=%.0fms%s" % (r.region, r.elapsed_ms,
                                     "(超时)" if getattr(r, "timeout", False) else "")
                    for r in sorted(processed, key=lambda x: -float(getattr(x, "elapsed_ms", 0) or 0))
                )
                logger.warning("coordinator: slow %.0fms | %s", total_ms, _br)
            except Exception:
                pass

        return final

    async def _run_region(
        self,
        name: str,
        fn: Callable,
        signal: NeuralSignal,
        context: Dict[str, Any],
        budget: Any,
        shadow: bool = False,
    ) -> RegionResult:
        """执行单个脑区，包装为 RegionResult。

        若 budget 指定了 time_ms 且为主脑区（非 shadow），则用 asyncio.wait_for
        限时该脑区执行；超时返回 ok=False + timeout=True，不阻断 coordinator 总流程。
        这是 LLM 慢时降级到 SNN 的关键机制。

        shadow 后置串行执行（观察性质，不占用主响应时间），不加独立限时——
        否则 shadow 会被自己的小预算永久超时废掉。
        """
        start = time.time()
        budget_ms = None
        if not shadow:
            try:
                if budget is not None:
                    bms = getattr(budget, "time_ms", None)
                    if bms:
                        budget_ms = float(bms)
            except Exception:
                budget_ms = None
        try:
            if budget_ms and budget_ms > 0:
                result = await asyncio.wait_for(
                    fn(signal, context, budget), timeout=budget_ms / 1000.0)
            else:
                result = await fn(signal, context, budget)
            elapsed = (time.time() - start) * 1000
            if isinstance(result, CognitionResult):
                return RegionResult(
                    region=name, ok=True, result=result,
                    elapsed_ms=elapsed,
                    tokens=getattr(result, "memory_updates", {}).get("_tokens", 0) if hasattr(result, "memory_updates") else 0,
                )
            elif isinstance(result, RegionResult):
                result.elapsed_ms = elapsed
                return result
            elif result is None:
                return RegionResult(region=name, ok=True, result=None,
                                    elapsed_ms=elapsed)
            else:
                return RegionResult(region=name, ok=False, error=f"unexpected return type: {type(result)}",
                                    elapsed_ms=elapsed)
        except Exception as e:
            elapsed = (time.time() - start) * 1000
            is_timeout = isinstance(e, (asyncio.TimeoutError, TimeoutError))
            if is_timeout:
                logger.warning("region %s timeout after %.0fms (budget %.0fms) — 降级", name, elapsed, budget_ms or 0)
                return RegionResult(region=name, ok=False,
                                   error=f"timeout after {budget_ms:.0f}ms",
                                   elapsed_ms=elapsed, timeout=True)
            logger.error("region %s failed: %s", name, e)
            return RegionResult(region=name, ok=False, error=str(e),
                                elapsed_ms=elapsed)

    def _integrate(
        self,
        signal: NeuralSignal,
        results: List[RegionResult],
        context: Dict[str, Any],
    ) -> CognitionResult:
        """融合多个脑区的候选结果。

        融合策略：
        1. 收集所有有效候选（有 result 且 ok）
        2. 加权置信度排序
        3. 冲突检测：决策方向不一致时，按优先级仲裁
        4. 共识增强：多脑区同意同一决策 → 置信度加成
        5. 记忆增强：合并所有脑区的 memory_updates
        6. 行动合并：去重后合并 actions
        7. 推理链：拼接各脑区的 reasoning
        """
        # 收集有效候选
        candidates: List[tuple] = []  # (region_name, CognitionResult, weight)
        enrichment_context: Dict[str, Any] = {}
        # SNN 能力边界声明（开放集识别）：收集所有脑区的 out_of_scope，
        # 作为“为何由我兜底”的显式依据，而非静默跳过。
        snn_scope: List[Dict[str, Any]] = []
        snn_math: List[Dict[str, float]] = []

        for r in results:
            if not r.ok:
                continue
            # 能力边界声明先于 result 判空：SNN 声明不负责时 result 为 None，
            # 若不提前采集，会被下面的 `continue` 静默丢弃，外部永远收不到反馈。
            if r.region == "snn" and r.context.get("scope"):
                snn_scope.append({
                    "scope": r.context["scope"],
                    "signal_type": (signal.type or "").lower(),
                    "signal_type_known": r.context.get("signal_type_known"),
                })
            # SNN 数学概念（2026-12-26）：数学概念放电独立于业务决策槽——
            # 算式可能没点亮任何决策槽（result 为 None，例如减法），但
            # SNN 已明确识别出是哪种运算。若不提前采集，会被下面的
            # `if r.result is None: continue` 静默丢弃，上层读不到。
            # 与 snn_scope 同构：先于 result 判空采集，写进 merged_memory。
            if r.region == "snn" and (r.context or {}).get("math_concepts"):
                snn_math.append(r.context["math_concepts"])
            if r.region in self._shadow_regions:
                enrichment_context[r.region] = {
                    "shadow": True,
                    "has_result": r.result is not None,
                    "decision": r.result.decision if r.result else None,
                    "confidence": r.result.confidence if r.result else 0.0,
                    "context": r.context,
                }
                continue
            if r.result is None:
                continue
            # LLM 失效信号过滤：LLM 限流/超时/返回空时会产出
            # decision="need_info" 但 reasoning 为空的"空壳结果"。
            # 这类结果不是真决策（无推理依据），若参与融合会以 level=3
            # 污染 reasoning_level 并可能压制本地脑区的可用决策，
            # 表现为顶层 /brain/ask 莫名返回 need_info（conf 恰为 0.7
            # 上限）。过滤后由 SNN/规则降级承接。
            if r.result.decision == "need_info" and not (r.result.reasoning or "").strip():
                logger.info(
                    "coordinator: drop empty LLM need_info from %s "
                    "(reasoning empty, likely LLM fallback)", r.region)
                continue
            weight = self._region_weights.get(r.region, 0.3)
            # 多 SNN 容错（P2）：SNN 健康不佳时降权/跳过，让规则承接
            if r.region == "snn":
                snn_health = (r.context or {}).get("health", {})
                if isinstance(snn_health, dict):
                    hstatus = snn_health.get("status", "healthy")
                    if hstatus == "unhealthy":
                        logger.warning(
                            "coordinator: SNN unhealthy, skipping "
                            "(consecutive_no_decision=%d), rules/LLM take over",
                            snn_health.get("consecutive_no_decision", 0))
                        continue
                    elif hstatus == "degraded":
                        weight *= 0.5
                        logger.info(
                            "coordinator: SNN degraded, weight halved to %.2f",
                            weight)
            candidates.append((r.region, r.result, weight))
            # 收集 enrichment context（语义/情景记忆等）
            if r.context:
                enrichment_context[r.region] = r.context

        # 空脑区兜底
        if not candidates:
            return CognitionResult(
                signal_id=signal.id,
                reasoning_level=1,
                confidence=0.0,
                decision="no_action",
                reasoning="所有脑区均无结论",
                actions=[],
                risks=[],
                memory_updates={"coordinator": {"results": [r.to_dict() for r in results],
                                                "enrichment": enrichment_context},
                    **({"snn_scope": {"out_of_scope": snn_scope}} if snn_scope else {}),
                },
            )

        # 按加权置信度排序
        def _weighted_conf(c: tuple) -> float:
            _, result, weight = c
            return result.confidence * weight
        candidates.sort(key=_weighted_conf, reverse=True)

        # 意识容量槽：只允许话语权最强的 k 个脑区进入融合（top-k 竞争）。
        # 认知科学依据：工作记忆容量极小（4±1 chunk），意识层是稀缺焦点算力，
        # 不是全部脑区无差别竞争。当前 _integrate 让所有脑区（rule/statistical/
        # snn/llm/semantic/episodic + shadow）全量进融合，靠事后冲突仲裁补救误判；
        # 但 LLM 抖动拉偏（expense/500 误判 escalate）正是"全员进入后单方误判
        # 恰好过 50% 阈值覆盖共识"——仲裁救不了全部，需事前限定焦点。
        # 截断发生在排序后、共识/仲裁前：共识加成与冲突仲裁均基于焦点集合，
        # 低置信度无关脑区（semantic/episodic 权重 0.20）被截断，不伤核心脑区。
        FOCUS_SLOT_K = 3
        if len(candidates) > FOCUS_SLOT_K:
            for region_name, result, weight in candidates[FOCUS_SLOT_K:]:
                logger.debug(
                    "coordinator: focus slot full, dropping %s "
                    "(conf %.2f x w %.2f = %.2f)",
                    region_name, result.confidence, weight,
                    result.confidence * weight)
            candidates = candidates[:FOCUS_SLOT_K]

        top_region, top_result, top_weight = candidates[0]
        top_weighted = top_result.confidence * top_weight

        # 冲突检测与共识增强
        decisions: List[str] = [c[1].decision for c in candidates]
        unique_decisions = set(decisions)

        final_decision = top_result.decision
        final_confidence = top_result.confidence

        # 共识加成：多脑区同意同一决策
        agreement_count = sum(1 for d in decisions if d == top_result.decision)
        if agreement_count >= 2:
            consensus_bonus = min(0.2, 0.05 * (agreement_count - 1))
            final_confidence = min(1.0, final_confidence + consensus_bonus)
            logger.debug("coordinator: consensus on %s from %d regions, bonus +%.2f",
                          top_result.decision, agreement_count, consensus_bonus)

        # 冲突仲裁：如果有拒绝/升级类决策且与主决策冲突，仲裁
        if len(unique_decisions) > 1:
            for region_name, result, weight in candidates:
                if result.decision == top_result.decision:
                    continue
                # 安全侧决策优先：reject/escalate/flag 优先级更高
                safe_priority = _DECISION_PRIORITY.get(result.decision, 0)
                top_priority = _DECISION_PRIORITY.get(top_result.decision, 0)
                # 用加权分（confidence×weight）而非纯权重：防 LLM 单方误判
                # （如 expense/500 LLM 偶发 escalate conf 0.7，weight 0.40 恰好
                # 达 rule 0.80×0.5，覆盖 rule+SNN 共识 auto_approve）。
                # 实质安全侧（reject/escalate/flag，优先级>=3）需加权分达
                # top 的 50% 且置信度 >=0.75 才覆盖共识。
                # need_info（优先级 2，中性缺信息决策）保持原 weight 条件，
                # 真 need_info（带 reasoning）应保留覆盖 auto_approve。
                safe_weighted = result.confidence * weight
                if safe_priority > top_priority:
                    if safe_priority >= 3:  # 实质安全侧：高置信才覆盖
                        if (result.confidence >= 0.75
                                and safe_weighted >= top_weighted * 0.5):
                            logger.info("coordinator: conflict resolution — %s overrides %s (priority %d > %d, weighted %.2f >= %.2f)",
                                         result.decision, top_result.decision, safe_priority, top_priority,
                                         safe_weighted, top_weighted * 0.5)
                            final_decision = result.decision
                            final_confidence = min(final_confidence, result.confidence)
                            break
                    else:  # need_info 等中性决策：原 weight 条件
                        # 共识保护（意识容量改造）：多脑区已就同一决策达成共识
                        # （agreement_count >= 2，如 rule+SNN 都给出 auto_approve）
                        # 时，单个 LLM 的 need_info"补信息"请求不应推翻共识。
                        # need_info 是中性"缺信息"请求而非业务结论，且其加权分
                        # 往往恰好过 50% 线（0.4 >= 0.8*0.5=0.4），会覆盖
                        # rule+SNN 明确共识。认知模型上：2 个脑区共识 > 1 个 LLM
                        # 的补信息请求。故有共识时需加权分显著超过（60%）才覆盖。
                        if agreement_count >= 2:
                            need_info_threshold = top_weighted * 0.6
                            if safe_weighted >= need_info_threshold:
                                logger.info(
                                    "coordinator: consensus-protected — %s need_info "
                                    "(weighted %.2f >= %.2f) overrides %s consensus(%d)",
                                    region_name, safe_weighted, need_info_threshold,
                                    top_result.decision, agreement_count)
                                final_decision = result.decision
                                final_confidence = min(final_confidence, result.confidence)
                                break
                            else:
                                logger.info(
                                    "coordinator: consensus-protected — %s need_info "
                                    "(weighted %.2f < %.2f) BLOCKED by %s consensus(%d)",
                                    region_name, safe_weighted, need_info_threshold,
                                    top_result.decision, agreement_count)
                        elif weight >= top_weight * 0.5:
                            logger.info("coordinator: conflict resolution — %s overrides %s (priority %d > %d)",
                                         result.decision, top_result.decision, safe_priority, top_priority)
                            final_decision = result.decision
                            final_confidence = min(final_confidence, result.confidence)
                            break

        # 偏离检测：如果 top 脑区置信度显著高于其他（>2x），信任它
        if len(candidates) > 1:
            second_weighted = candidates[1][1].confidence * candidates[1][2]
            if top_weighted / max(second_weighted, 0.01) > 2.0:
                logger.debug("coordinator: top region %s dominates (%.2f vs %.2f)",
                              top_region, top_weighted, second_weighted)

        # 合并 memory_updates
        merged_memory: Dict[str, Any] = {}
        for region_name, result, _ in candidates:
            if result.memory_updates:
                merged_memory[region_name] = {
                    k: v for k, v in result.memory_updates.items()
                    if not k.startswith("_")
                }
        merged_memory["coordinator"] = {
            "results": [r.to_dict() for r in results],
            "enrichment": enrichment_context,
            "conflict": len(unique_decisions) > 1,
            "agreement_count": agreement_count,
            "top_region": top_region,
            "top_weight": top_weight,
        }
        # 能力边界反馈（开放集识别）：SNN 声明“这类信号我不负责”的显式理由。
        # 非空即表明当前决策由 rule/LLM 兜底，且兜底原因可审查。
        if snn_scope:
            merged_memory["snn_scope"] = {"out_of_scope": snn_scope}
        if snn_math:
            # 与 memory_updates["snn"]["math_concepts"] 同形，上层读法一致
            merged_memory.setdefault("snn", {})
            if isinstance(merged_memory["snn"], dict):
                merged_memory["snn"]["math_concepts"] = snn_math[0]

        # 合并 actions（去重）
        all_actions: List[Action] = []
        seen_actions: set = set()
        for _, result, _ in candidates:
            for a in result.actions:
                # params 里可能有 list/dict，json.dumps 后再 hash
                key = (a.type, json.dumps(a.params, ensure_ascii=False, sort_keys=True, default=str))
                if key not in seen_actions:
                    seen_actions.add(key)
                    all_actions.append(a)

        # 对外求知（curiosity）：SNN 声明能力边界（out_of_scope）时，
        # 主动向协调层发出“我不知道这个，谁能告诉我”的求知请求。
        # 生物对应：未知刺激 → 定向注意 → 主动探索/询问，而非静默记录。
        # 此前缺口：snn_scope 只进 merged_memory（审计），从未生成动作，
        # “记录完就断”——SNN 遇到不认识的类型没有向外的求知通路。
        # 这里把 snn_scope 转成可执行的 curiosity_request 动作，
        # 由 rule/LLM/用户侧回应（不是替用户做决定，是诚实声明+请求）。
        if snn_scope and not any(a.type == "curiosity_request" for a in all_actions):
            _curiosity = Action(
                type="curiosity_request",
                params={
                    "unknown_types": [
                        {"type": s.get("signal_type"),
                         "known": s.get("signal_type_known"),
                         "scope": s.get("scope")}
                        for s in snn_scope
                    ],
                },
                reason="SNN 遇到不认识的信号类型，主动向外求知：无法自行判定，请求外部（规则/LLM/用户）提供判断依据",
                priority=4,
            )
            all_actions.append(_curiosity)

        # 合并 risks
        all_risks: List[str] = []
        seen_risks: set = set()
        for _, result, _ in candidates:
            for risk in result.risks:
                if risk not in seen_risks:
                    seen_risks.add(risk)
                    all_risks.append(risk)

        # 拼接推理链
        reasoning_parts: List[str] = []
        for region_name, result, weight in candidates:
            if result.reasoning:
                reasoning_parts.append(f"[{region_name}] {result.reasoning}")
        final_reasoning = " | ".join(reasoning_parts) if reasoning_parts else top_result.reasoning

        # 确定最终 reasoning_level（取最高层）
        final_level = max(c[1].reasoning_level for c in candidates)

        return CognitionResult(
            signal_id=signal.id,
            reasoning_level=final_level,
            confidence=round(final_confidence, 3),
            decision=final_decision,
            reasoning=final_reasoning,
            actions=all_actions,
            risks=all_risks,
            memory_updates=merged_memory,
        )


# 全局协调器单例
coordinator = RegionCoordinator()

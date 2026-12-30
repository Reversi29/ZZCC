# -*- coding: utf-8 -*-
"""tools — SNN 外部工具层（阶段① + 阶段② + 阶段③）。

组成：
- registry.py    ToolSpec / ToolRegistry：注册、按不确定度挑工具、调用审计（同步/异步）
- dictionary.py  DictionaryTool：本地字源字典（cost=0，离线），观察编码只输出结构事实
- ledger.py      QuestionLedger：问题账本（去重/预算/复习/冲突隔离）
- teacher.py     TeacherTool：LLM 老师（cost=1，兜底）+ 问题生成 + 交叉验证 + 蒸馏
- explore.py     ExploreLoop：自主探索循环——探针 → 字典 → 老师 → 账本 → 蒸馏 → 复习
- runtime.py     ToolRuntime：把工具层接进 SNN 运行路径（不确定 → 入队 → 后台 worker）

约束：工具结果是「观察」不是「答案」——要经编码器变成结构特征进输入通道，
再由反馈训练落到连接上（否则 SNN 只学会查表 = 假内化）。
"""
from .registry import ToolSpec, ToolRegistry, default_registry
from .dictionary import DictionaryTool
from .ledger import QuestionLedger
from .teacher import TeacherTool, formulate, parse_answer
from .explore import ExploreLoop
from .runtime import ToolRuntime, build_runtime, runtime_enabled

__all__ = ["ToolSpec", "ToolRegistry", "default_registry", "DictionaryTool",
           "QuestionLedger", "TeacherTool", "formulate", "parse_answer",
           "ExploreLoop", "ToolRuntime", "build_runtime", "runtime_enabled"]

# -*- coding: utf-8 -*-
"""tools — SNN 外部工具层（阶段①）。

组成：
- registry.py    ToolSpec / ToolRegistry：注册、按不确定度挑工具、调用审计
- dictionary.py  DictionaryTool：本地字源字典（cost=0，离线），观察编码只输出结构事实

约束：工具结果是「观察」不是「答案」——要经编码器变成结构特征进输入通道，
再由反馈训练落到连接上（否则 SNN 只学会查表 = 假内化）。
"""
from .registry import ToolSpec, ToolRegistry, default_registry
from .dictionary import DictionaryTool

__all__ = ["ToolSpec", "ToolRegistry", "default_registry", "DictionaryTool"]

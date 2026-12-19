"""test_metacognition_features.py — 元认知策略特征扩充

原 4 特征（confidence/urgency/concept_diversity/pred_error）是基础。
扩充更丰富的行为维度：
- sentience_arousal（感受唤醒：threat+safety+interest 均值）
- memory_retrieval（语义记忆检索强度）
- inhibition_participation（抑制参与：负权重边激活比例）
这些让"任务结构→策略"映射更能区分细微策略差异。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".."))

from services.brain.metacognition import MetacognitionTracker, TaskStrategyProfile, aggregate_strategy


class TestFeatureExtraction:
    def test_profile_includes_new_features(self):
        """聚合画像应包含扩充特征（默认 0 不崩）。"""
        t = MetacognitionTracker(window=100, persist_path=None)
        t.record(task={"concepts": {"a": 0.9}},
                 features={"confidence": 0.8, "urgency": 0.6,
                           "concept_diversity": 0.4, "pred_error": 0.2,
                           "sentience_arousal": 0.7, "memory_retrieval": 0.3,
                           "inhibition_participation": 0.5},
                 outcome=0.9)
        profiles = t.aggregate()
        assert len(profiles) == 1
        p = profiles[0]
        assert p.sentience_arousal_mean == 0.7
        assert p.memory_retrieval_mean == 0.3
        assert p.inhibition_participation_mean == 0.5

    def test_new_features_avg(self):
        """多记录时扩充特征取均值。"""
        t = MetacognitionTracker(window=100, persist_path=None)
        for i in range(3):
            t.record(task={"concepts": {"b": 0.9}},
                     features={"confidence": 0.5, "urgency": 0.5,
                               "concept_diversity": 0.3, "pred_error": 0.5,
                               "sentience_arousal": 0.2 * (i + 1),
                               "memory_retrieval": 0.1 * (i + 1),
                               "inhibition_participation": 0.3},
                     outcome=0.5)
        p = t.aggregate()[0]
        assert abs(p.sentience_arousal_mean - 0.4) < 1e-6
        assert abs(p.memory_retrieval_mean - 0.2) < 1e-6

    def test_old_records_default_zero(self):
        """旧格式记录（无新特征）不崩，新特征均值 0。"""
        t = MetacognitionTracker(window=100, persist_path=None)
        t.record(task={"concepts": {"c": 0.9}},
                 features={"confidence": 0.5, "urgency": 0.5,
                           "concept_diversity": 0.3, "pred_error": 0.5},
                 outcome=0.5)
        p = t.aggregate()[0]
        assert p.sentience_arousal_mean == 0.0
        assert p.memory_retrieval_mean == 0.0
        assert p.inhibition_participation_mean == 0.0

    def test_to_dict_includes_new(self):
        """to_dict 应输出扩充特征。"""
        t = MetacognitionTracker(window=100, persist_path=None)
        t.record(task={"concepts": {"d": 0.9}},
                 features={"confidence": 0.7, "urgency": 0.4,
                           "concept_diversity": 0.2, "pred_error": 0.3,
                           "sentience_arousal": 0.6, "memory_retrieval": 0.4,
                           "inhibition_participation": 0.8},
                 outcome=0.7)
        d = t.aggregate()[0].to_dict()
        assert "sentience_arousal_mean" in d
        assert "memory_retrieval_mean" in d
        assert "inhibition_participation_mean" in d

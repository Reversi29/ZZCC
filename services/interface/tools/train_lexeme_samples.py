# -*- coding: utf-8 -*-
"""train_lexeme_samples.py — 语块学习训练样本（P2 意图→语块）。

用户 2026-12-03：不用 LLM，SNN 自己学会「意图→语块→字符」。
P0/P1 用先验种子（_seed_lexeme_concept_connections / 开放集概念），
P2 用 train_from_lexeme_feedback 让 SNN 真实学习（权重超先验）。

本脚本对已验证正确的意图→语块配对（P0/P1 确认）做批量训练，
经 /snn/train 端点（容器服务实例），训练后 /snn/save 持久化。

用法（宿主）：
    python3 tools/train_lexeme_samples.py --api http://localhost:8001 --key <API_KEY>
    # 容器内：--api http://localhost:8000

训练样本（text → lexeme_id）：
    你好→你好（chitchat）、审批500→同意（approval）、风险→危险（danger）、
    天气→什么（query）、库存→什么（query）、不喜欢→不行（rejection）、
    紧急上报→紧急（escalation）、方案→新（novelty）
"""
import argparse
import json
import sys
import urllib.request

# 训练样本：text → lexeme_id（P0/P1 已验证正确的意图→语块配对）
TRAIN_PAIRS = [
    ("你好", "lexeme:你好"),
    ("帮我审批500元报销", "lexeme:同意"),
    ("这个项目有风险吗", "lexeme:危险"),
    ("今天天气怎么样", "lexeme:什么"),
    ("库存不足怎么办", "lexeme:什么"),
    ("我不喜欢这个", "lexeme:不行"),
    ("有紧急情况要上报", "lexeme:紧急"),
    ("这个方案可以批吗", "lexeme:新"),
]


def get_coder():
    """构造 CognitiveCoder（容器内路径）。"""
    sys.path.insert(0, "/app")
    from services.brain.cognitive_coder import CognitiveCoder
    return CognitiveCoder()


def train_one(api: str, key: str, coder, text: str, lexeme_id: str, steps: int = 8) -> bool:
    """对单个样本训练（概念向量注入 → /snn/train）。"""
    cv = coder.encode(text=text)
    body = json.dumps({
        "signal_type": "chat",
        "decision": lexeme_id,
        "payload": {"_concept_vector": dict(cv.concepts)},
        "steps": steps,
    }).encode()
    req = urllib.request.Request(
        f"{api}/api/v1/brain/snn/train",
        data=body,
        headers={"X-API-Key": key, "Content-Type": "application/json"},
    )
    try:
        with urllib.request.urlopen(req, timeout=30) as resp:
            d = json.loads(resp.read())
            ok = d.get("ok", False)
            print(f"  {text} -> {lexeme_id} ok={ok}")
            return ok
    except Exception as e:
        print(f"  {text} -> {lexeme_id} ERR: {str(e)[:80]}")
        return False


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--api", default="http://localhost:8001",
                        help="SNN API base（容器内用 http://localhost:8000）")
    parser.add_argument("--key", required=True, help="X-API-Key")
    parser.add_argument("--steps", type=int, default=8, help="每样本训练步数")
    args = parser.parse_args()

    print("=== P2 语块学习训练 ===")
    coder = get_coder()
    ok_count = 0
    for text, lexeme_id in TRAIN_PAIRS:
        if train_one(args.api, args.key, coder, text, lexeme_id, args.steps):
            ok_count += 1
    print(f"训练完成：{ok_count}/{len(TRAIN_PAIRS)} 样本成功")

    # 保存训练权重（持久化）
    save_req = urllib.request.Request(
        f"{args.api}/api/v1/brain/snn/save",
        data=b"",
        headers={"X-API-Key": args.key},
        method="POST",
    )
    try:
        with urllib.request.urlopen(save_req, timeout=15) as resp:
            print("保存:", resp.read().decode())
    except Exception as e:
        print("保存 ERR:", str(e)[:80])


if __name__ == "__main__":
    main()

#!/usr/bin/env python3
"""tools/collect_web_images.py — 网上找图喂 SNN/LLM 训练。

用法：
    python3 tools/collect_web_images.py --query "red apple fruit" --concept apple [--n 5]
    python3 tools/collect_web_images.py --batch   # 采集一批常见概念图

输出：采集样本数 + 视觉概念先验（LLM 可用）+ 训练 stats。
"""
import argparse
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services.brain.web_image_collector import WebImageCollector, concept_for_query

# 批量概念采集清单（真实世界图像分布，扩词后 2026-12-17）
DEFAULT_BATCH = [
    ("red apple fruit", "apple"),
    ("banana fruit", "banana"),
    ("orange fruit", "orange"),
    ("danger warning sign", "danger"),
    ("green check mark symbol", "approval"),
    ("question mark", "query"),
    ("help question", "query"),
    ("emergency alarm", "urgency"),
    ("green leaf nature", "nature"),
]


def main():
    ap = argparse.ArgumentParser(description="网上找图喂 SNN/LLM 训练")
    ap.add_argument("--query", help="搜索词（如 'red apple fruit'）")
    ap.add_argument("--concept", help="标注概念（如 apple/banana/danger）")
    ap.add_argument("--n", type=int, default=5, help="每查询采集图数")
    ap.add_argument("--batch", action="store_true", help="采集批量概念图")
    ap.add_argument("--cache", default=None, help="缓存目录（默认 /tmp/web_image_cache）")
    ap.add_argument("--epochs", type=int, default=8, help="SNN 训练轮数（默认 8，0=不训）")
    args = ap.parse_args()

    c = WebImageCollector(cache_dir=args.cache)

    if args.batch:
        for query, concept in DEFAULT_BATCH:
            got = c.collect(query, max_images=args.n)
            print(f"  [{concept}] {query}: {len(got)} 张")
    elif args.query:
        concept = args.concept or concept_for_query(args.query)
        got = c.collect(args.query, max_images=args.n)
        print(f"  [{concept or '未知'}] {args.query}: {len(got)} 张")
    else:
        ap.print_help()
        return

    batch = c.get_batch()
    print(f"\n累计样本: {len(batch)}")
    if batch:
        # LLM 视觉先验
        ctx = c.build_llm_vision_context()
        print("\n=== LLM 视觉概念先验 ===")
        print(ctx[:800])
        # SNN 多轮训练（真实图判别力提升）
        try:
            from services.brain.cognitive_coder import CognitiveCoder
            cc = CognitiveCoder()

            def top1_acc():
                hits = tot = 0
                for s in batch:
                    lab = max(s["concepts"], key=s["concepts"].get)
                    act = cc.visual_snn.encode(s["visual"])
                    if act:
                        tot += 1
                        if max(act, key=act.get) == lab:
                            hits += 1
                return hits, tot

            h0, t0 = top1_acc()
            acc0 = f"{h0/t0*100:.0f}%" if t0 else "无"
            if args.epochs > 0:
                for e in range(args.epochs):
                    cc.train_supervised(batch, eta=0.05)
                h1, t1 = top1_acc()
                acc1 = f"{h1/t1*100:.0f}%" if t1 else "无"
                print(f"\nSNN 训练 {args.epochs} 轮："
                      f"top1 {acc0} → {acc1}（{h0}/{t0} → {h1}/{t1}）")
            else:
                print(f"\nSNN 未训练，当前 top1: {acc0}（{h0}/{t0}）")
        except Exception as e:
            print(f"\nSNN 训练失败: {e}")


if __name__ == "__main__":
    main()

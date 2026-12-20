#!/usr/bin/env python3
"""跨模态整合验证：同一概念经视觉/声学/双模态三路输入，
检验概念区（220+）是否汇聚到同一通道（无感映射）。

设计（同一 MNIST 数字作载体）：
  - 视觉路：数字 → 扫视时序 → 概念通道 220+
  - 声学路：数字 → 合成音色时序（数字映射到音色槽 1080-1087 的档位）
  - 整合路：视觉+声学同时注入 _merged_temporal

指标：
  - 视觉 vs 声学 概念区激活重叠度（Jaccard）—— 是否汇聚同一概念
  - 双模态 vs 单模态 概念激活差异（整合是否增强）
  - 无感映射成立判据：视觉"7"和声学"七"激活的概念通道重叠度高

用法：
  cd /Users/mac/ZZCC/services/interface
  export PYTHONPATH=. BRAIN_CONFIG_DIR=/tmp/xmod_e2e
  python3 tools/xmodal_integration.py
"""
import os
import struct
import sys

import numpy as np

INTERFACE_ROOT = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..'))
sys.path.insert(0, INTERFACE_ROOT)

DATA_ROOT = os.path.join(INTERFACE_ROOT, 'data', 'datasets')

# 概念区 nid（220+），视觉/声学应在此汇聚
CONCEPT_ZONE = (220, 500)


def load_mnist():
    with open(os.path.join(DATA_ROOT, 'mnist_raw',
                           't10k-images-idx3-ubyte'), 'rb') as f:
        magic, n, rows, cols = struct.unpack('>IIII', f.read(16))
        imgs = np.frombuffer(f.read(), dtype=np.uint8).reshape(n, rows, cols)
    with open(os.path.join(DATA_ROOT, 'mnist_raw',
                           't10k-labels-idx1-ubyte'), 'rb') as f:
        magic, n = struct.unpack('>II', f.read(8))
        labs = np.frombuffer(f.read(), dtype=np.uint8)
    return imgs, labs


def visual_temporal(img, perc, n_frames=16):
    """视觉路：数字 → 伪事件流 → 扫视时序。"""
    ev = events_from_pixels(img, n_frames)
    res = perc.scan_dvs_events(ev, n_frames=n_frames)
    from services.brain.reasoning_v2 import _scan_temporal_from_path
    return _scan_temporal_from_path(res.get('path') or [])


def events_from_pixels(img, n_frames=16, sensor=128):
    ys, xs = np.nonzero(img)
    if len(xs) == 0:
        return np.zeros((1, 4))
    scale = sensor / 28.0
    xs = xs.astype(float) * scale
    ys = ys.astype(float) * scale
    n = len(xs)
    fid = np.repeat(np.arange(n_frames), np.ceil(n / n_frames))[:n]
    order = np.lexsort((xs, ys))
    return np.stack([xs[order], ys[order], np.ones(n),
                     fid.astype(float)], axis=1)


def acoustic_signal(digit):
    """声学路：数字 → MFCC 帧 + 文本，走完整 audio_mfcc 管线。

    数字映射到 MFCC c1（数字越高 c1 越高），音色槽 1080-1087 量化。
    需带 text（音频管线嵌套在 if text and _has_etymology 内）。
    """
    c1 = 4.0 + digit * 1.0  # 数字→c1（分散到不同音色槽）
    mfcc = [[0.5, c1, 1.0, 0.5] for _ in range(16)]
    # 数字拼音（触发音频管线需要 text）
    pinyin = ('ling','yi','er','san','si','wu','liu','qi','ba','jiu')[digit]
    return {'audio_mfcc': mfcc, 'text': pinyin}


def concept_activations(region, payload, n_frames=16):
    """注入 payload 并返回概念区激活 nid 集合。

    payload 可含 _visual_scan_temporal（视觉）和 audio_mfcc/text（声学）。
    """
    from models.brain import NeuralSignal
    sig = NeuralSignal(type='query', payload=payload)
    nids = region._encode_signal(sig)
    merged = region._merged_temporal()
    outputs, _, _, activity = region.snn.step_with_learning(
        nids, 2.0, temporal_weights=merged)
    active = set()
    for frame in (activity or []):
        if isinstance(frame, dict) and 'active' in frame:
            active.update(frame['active'])
    return ({n for n in active if CONCEPT_ZONE[0] <= n < CONCEPT_ZONE[1]},
            outputs, merged)


def jaccard(a, b):
    if not a and not b:
        return 1.0
    u = len(a | b)
    return len(a & b) / u if u else 0.0


def main():
    from services.brain.cognitive_coder import SaccadePerceiver
    from services.brain.snn_region import SNNRegion

    imgs, labs = load_mnist()
    perc = SaccadePerceiver(visual_encoder=None)

    region = SNNRegion()
    region.auto_save = False
    region.snn._micro_learn = lambda *a, **k: None  # 冻结网络

    # 取每个数字 3 个样本
    per = 3
    results = []
    for digit in range(10):
        idxs = np.where(labs == digit)[0][:per]
        for gi in idxs:
            img = imgs[gi]
            vt = visual_temporal(img, perc)
            payload_vis = {'_visual_scan_temporal': vt}
            payload_aud = acoustic_signal(digit)
            payload_both = {**payload_vis, **payload_aud}
            c_vis, out_vis, _ = concept_activations(region, payload_vis)
            c_aud, out_aud, _ = concept_activations(region, payload_aud)
            c_both, out_both, _ = concept_activations(region, payload_both)
            jac = jaccard(c_vis, c_aud)
            results.append((digit, len(c_vis), len(c_aud), len(c_both),
                           jac, out_vis, out_aud, out_both))

    # 汇总
    jacs = [r[4] for r in results]
    print('=' * 60)
    print('跨模态整合验证（视觉 vs 声学 概念区汇聚）')
    print('=' * 60)
    print(f'样本数: {len(results)}')
    print(f'概念区激活 nid 数（视觉）: 平均 '
          f'{np.mean([r[1] for r in results]):.1f}')
    print(f'概念区激活 nid 数（声学）: 平均 '
          f'{np.mean([r[2] for r in results]):.1f}')
    print(f'概念区激活 nid 数（双模态）: 平均 '
          f'{np.mean([r[3] for r in results]):.1f}')
    print(f'视觉-声学 Jaccard 重叠: 平均 {np.mean(jacs):.3f} '
          f'(0=无汇聚, 1=完全汇聚)')
    print(f'Jaccard 范围: [{min(jacs):.3f}, {max(jacs):.3f}]')
    print()
    print('逐数字（视觉/声学/双模态 概念数 + Jaccard）:')
    for r in results:
        print(f'  数字 {r[0]}: 视觉{r[1]:3d} 声学{r[2]:3d} 双模{r[3]:3d} '
              f'Jaccard={r[4]:.3f}')

    # 同数字内一致性（无感映射的关键：同概念应激活同通道）
    print()
    print('同数字内一致性（视觉路，应高）:')
    from collections import defaultdict
    by_d = defaultdict(list)
    for r in results:
        by_d[r[0]].append(r)
    cons = []
    for d, rs in by_d.items():
        for i in range(len(rs)):
            for j in range(i+1, len(rs)):
                # 比较同数字不同样本的输出模式重叠
                cons.append(jaccard(set(rs[i][5]), set(rs[j][5])))
    print(f'  同数字同模态 Jaccard: 平均 {np.mean(cons):.3f}')


if __name__ == '__main__':
    main()

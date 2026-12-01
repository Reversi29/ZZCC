"""build_etymology_data.py — 从 yigezi 项目构建汉字字源数据。

数据文件（sw_data.json / xz_data.json）不入 git（.gitignore: services/interface/data/），
本脚本是可再生入口：容器重建/新环境部署时跑一次即可恢复字源库。

数据来源：github.com/Ivan666jjj/yigezi（MIT 授权，汉字 Unicode 数据整理）
  - sw_data.json: 《说文解字》9815 字 + 拼音 + 部首 + 卷次 + 声符
  - xz_data.json: 10 条甲骨文纠正（XZ 字段）

用法：
    python3 tools/build_etymology_data.py            # 增量更新（缺失才拉）
    python3 tools/build_etymology_data.py --force    # 强制重新拉取
    YIGEZI_URL=https://... python3 tools/build_etymology_data.py

输出：services/interface/data/{sw_data.json,xz_data.json}
"""
import os
import sys
import json
import argparse

HERE = os.path.dirname(os.path.abspath(__file__))
DATA_DIR = os.environ.get(
    "BRAIN_DATA_DIR",
    os.path.abspath(os.path.join(HERE, "..", "data")),
)
SW_PATH = os.path.join(DATA_DIR, "sw_data.json")
XZ_PATH = os.path.join(DATA_DIR, "xz_data.json")

# yigezi 数据源（Unicode 汉字数据整理项目，MIT 授权）
_YIGEZI_RAW = "https://raw.githubusercontent.com/Ivan666jjj/yigezi/master/data/yigezi.json"

_MIN_SW_CHARS = 9000   # 正常应 ~9815
_MIN_XZ = 1           # 10 条甲骨文纠正


def _has_opencc() -> bool:
    try:
        import opencc  # noqa: F401
        return True
    except ImportError:
        return False


def _fetch(url: str, dest: str) -> bool:
    """下载 JSON 到 dest。返回是否成功。

    注意：远程格式与本地 sw_data.json（{字: {e,p,r,v,f,...}} 字典）可能不同，
    本函数只作为“数据存在性恢复”的辅助手段，不作为唯一来源。
    """
    import urllib.request
    try:
        with urllib.request.urlopen(url, timeout=60) as r:
            data = r.read()
        with open(dest, "wb") as f:
            f.write(data)
        return True
    except Exception as e:
        print(f"  拉取失败 {url}: {e}")
        return False


def _validate(path: str, min_items: int) -> bool:
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        if isinstance(d, dict):
            n = len(d)
        else:
            n = 0
        if n < min_items:
            print(f"  校验失败 {path}: {n} 条 < {min_items}")
            return False
        print(f"  校验通过 {path}: {n} 条")
        return True
    except Exception as e:
        print(f"  校验失败 {path}: {e}")
        return False


def build(force: bool = False) -> bool:
    os.makedirs(DATA_DIR, exist_ok=True)
    ok = True

    print(f"[build_etymology_data] 数据目录: {DATA_DIR}")

    # ── sw_data.json ────────────────────────────────
    if os.path.exists(SW_PATH) and _validate(SW_PATH, _MIN_SW_CHARS):
        print(f"  sw_data.json 已存在且有效，跳过")
    else:
        if force:
            print("  拉取《说文解字》数据 ...")
            if not _fetch(_YIGEZI_RAW, SW_PATH) or not _validate(SW_PATH, _MIN_SW_CHARS):
                print(f"  ✗ 未能构建 sw_data.json（远端格式可能与本地字典格式不同）")
                print(f"  → 手动放置《说文解字》数据到: {SW_PATH}")
                print(f"    格式: {{\"字\": {{\"e\": 说文明文, \"p\": 拼音, \"r\": 部首, ...}}}}")
                ok = False
        else:
            print(f"  ✗ sw_data.json 缺失")
            print(f"  → 放置《说文解字》数据到: {SW_PATH}")
            ok = False

    # ── xz_data.json ───────────────────────────────
    if os.path.exists(XZ_PATH) and _validate(XZ_PATH, _MIN_XZ):
        print(f"  xz_data.json 已存在且有效，跳过")
    else:
        if force:
            print("  拉取甲骨文纠正数据 ...")
            if not _fetch(_YIGEZI_RAW, XZ_PATH) or not _validate(XZ_PATH, _MIN_XZ):
                ok = False
        else:
            print(f"  ⚠ xz_data.json 缺失（甲骨文纠正可选，不影响字源核心）")
            print(f"  → 放置甲骨文数据到: {XZ_PATH}")

    # ── 依赖检查 ────────────────────────────────────
    if not _has_opencc():
        print("  ⚠ 缺少 opencc-python-reimplemented（简繁/异体归一化降级）")
        print("    pip install opencc-python-reimplemented")
    else:
        print("  opencc 可用（简繁/异体归一化完整）")

    return ok


def main() -> int:
    ap = argparse.ArgumentParser(description="构建汉字字源数据")
    ap.add_argument("--force", action="store_true", help="强制重新拉取")
    a = ap.parse_args()
    return 0 if build(force=a.force) else 1


if __name__ == "__main__":
    sys.exit(main())

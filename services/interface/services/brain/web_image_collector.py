"""services/brain/web_image_collector.py — 网上找图喂 SNN/LLM 训练。

背景（2026-12-17 用户提议）：
- 训练数据从「手写/生成图」升级为「真实世界图像」
- 提升 SNN 视觉概念的真实分布覆盖（手写红圆 vs 真实苹果照片）

设计：
- extract_image_urls(): 从搜索 snippet/HTML 里抽图片直链（img src + 图片扩展名 URL）
- concept_for_query(): 搜索词 → 标注概念（apple/banana/danger...）
- build_training_sample(): 真实图路径 → {visual, concepts, source_path, url}
- WebImageCollector: 采集器（下载缓存 + 去重 + 批量训练样本）

依赖：MultimodalExtractor.image() 特征提取、CognitiveCoder.train_supervised 训练。
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import tempfile
from typing import Any, Dict, List, Optional

logger = logging.getLogger("brain.web_image_collector")

# ── 概念映射：搜索词关键词 → 标注概念 ──
_QUERY_CONCEPT_MAP = {
    "apple": "apple",
    "red apple": "apple",
    "banana": "banana",
    "orange": "orange",
    "fruit": "fruit",
    "danger": "danger",
    "warning": "danger",
    "fire": "danger",
    "stop sign": "danger",
    "approval": "approval",
    "checkmark": "approval",
    "ok sign": "approval",
    "query": "query",
    "question": "query",
    "help": "query",
    "urgency": "urgency",
    "alarm": "urgency",
    "emergency": "urgency",
    "emergency alarm": "urgency",
    "paramedics": "urgency",
    "fire rescue": "urgency",
    # 扩词（Bing 出图多的关键词，2026-12-17）
    "green check mark": "approval",
    "check mark symbol": "approval",
    "approval stamp": "approval",
    "ok hand gesture": "approval",
    "thumbs up": "approval",
    "question mark icon": "query",
    "help desk sign": "query",
    "question mark": "query",
    "help sign": "query",
    "red apple": "apple",
    "fresh apple fruit": "apple",
    "banana bunch": "banana",
    "yellow banana": "banana",
    "orange fruit": "orange",
    "citrus orange": "orange",
    "green leaf": "nature",
    "nature landscape": "nature",
    "danger sign": "danger",
    "warning triangle": "danger",
}

# 图片文件扩展名（用于过滤非图片 URL）
_IMAGE_EXT_RE = re.compile(
    r"\.(?:png|jpe?g|gif|webp|bmp|svg|avif)(?:[?#].*)?$", re.IGNORECASE
)
# img src / href 里的图片 URL
_IMG_SRC_RE = re.compile(
    r'<img[^>]+src=["\']([^"\']+)["\']', re.IGNORECASE
)
# Bing 图搜 HTML 里的 murl（图片直链）
_MURL_RE = re.compile(r'murl&quot;:&quot;(https?://[^&"]+)')
# 通用 http(s) URL
_URL_RE = re.compile(r"https?://[^\s<>()\[\]\x22\x27]+")


def extract_image_urls(text: Optional[str], max_urls: int = 10) -> List[str]:
    """从搜索 snippet/HTML 里抽图片直链。

    优先抽 <img src>，其次抽扩展名为图片的 URL。去重。
    """
    if not text:
        return []
    urls: List[str] = []
    for m in _IMG_SRC_RE.finditer(text):
        u = m.group(1).strip()
        if u and u not in urls:
            urls.append(u)
    if len(urls) < max_urls:
        for m in _URL_RE.finditer(text):
            u = m.group(0).strip().rstrip(".,;")
            if _IMAGE_EXT_RE.search(u) and u not in urls:
                urls.append(u)
    return urls[:max_urls]


def concept_for_query(query: str) -> Optional[str]:
    """搜索词 → 标注概念。未知词返回 None（不强制标注）。"""
    q = (query or "").lower().strip()
    if not q:
        return None
    # 精确/前缀匹配
    for k, v in _QUERY_CONCEPT_MAP.items():
        if k in q:
            return v
    return None


def bing_image_search(query: str, max_images: int = 10) -> List[str]:
    """Bing 图片搜索（国内可达，免 key）：解析 HTML murl 直链。

    替代 SearXNG 图片引擎（当前全部 disabled/超时）。
    已验证：容器内访问 https://www.bing.com/images/async 返回 murl。
    """
    try:
        import urllib.request
        import urllib.parse
        import html as html_mod
        url = (
            "https://www.bing.com/images/async?"
            + urllib.parse.urlencode({
                "q": query, "first": 1, "count": max_images * 2,
                "async": "content", "format": "json"})
        )
        req = urllib.request.Request(url, headers={
            "User-Agent": "Mozilla/5.0", "Accept": "*/*"})
        resp = urllib.request.urlopen(req, timeout=20)
        content = resp.read().decode("utf-8", "ignore")
        urls: List[str] = []
        for m in _MURL_RE.finditer(content):
            u = html_mod.unescape(m.group(1)).strip()
            if u.startswith("http") and u not in urls:
                urls.append(u)
        return urls[:max_images]
    except Exception as e:
        logger.warning(f"web_image_collector: bing search failed ({e})")
        return []


def build_training_sample(
    image_path: str,
    concept: Optional[str],
    url: Optional[str] = None,
    extra_concepts: Optional[Dict[str, float]] = None,
) -> Optional[Dict[str, Any]]:
    """真实图路径 → 训练样本 {visual, concepts, source_path, url}。

    Returns:
        None 若图不存在或特征提取失败。
    """
    if not image_path or not os.path.exists(image_path):
        return None
    try:
        from services.brain.multimodal_features import MultimodalExtractor
        feats = MultimodalExtractor.image(image_path)
        if not feats:
            return None
    except Exception as e:
        logger.warning(f"web_image_collector: feature extract failed ({e})")
        return None

    concepts: Dict[str, float] = {}
    if concept:
        concepts[concept] = 0.9
    if extra_concepts:
        for k, v in extra_concepts.items():
            concepts[k] = max(concepts.get(k, 0.0), v)
    if not concepts:
        concepts = {"novelty": 0.6}  # 无标注 → 开放集 novelty

    return {
        "visual": feats,
        "concepts": concepts,
        "source_path": image_path,
        "url": url or "",
    }


class WebImageCollector:
    """网上找图采集器：下载缓存 + 去重 + 批量训练样本。

    用法：
        c = WebImageCollector(cache_dir="/tmp/web_images")
        c.collect("red apple fruit")          # 搜图+下载+构建样本
        batch = c.get_batch()                 # 取全部样本喂 train_supervised
    """

    def __init__(self, cache_dir: Optional[str] = None, max_per_query: int = 5):
        self.cache_dir = cache_dir or os.path.join(
            tempfile.gettempdir(), "web_image_cache")
        os.makedirs(self.cache_dir, exist_ok=True)
        self.max_per_query = max_per_query
        self.samples: List[Dict[str, Any]] = []
        self._seen: set = set()  # (concept, source_path) 去重
        self._load()

    def _load(self):
        """从缓存目录恢复已采集样本（跨会话复用）。"""
        try:
            manifest = os.path.join(self.cache_dir, "_manifest.json")
            if os.path.exists(manifest):
                with open(manifest, "r", encoding="utf-8") as f:
                    data = json.load(f)
                for s in data:
                    if s.get("source_path") and os.path.exists(s["source_path"]):
                        self.samples.append(s)
                        self._seen.add((s.get("concepts", {}).get("apple", "") or "",
                                        s["source_path"]))
        except Exception as e:
            logger.warning(f"web_image_collector: load failed ({e})")

    def _save(self):
        """持久化样本清单（供跨会话 LLM 先验复用）。"""
        try:
            manifest = os.path.join(self.cache_dir, "_manifest.json")
            with open(manifest, "w", encoding="utf-8") as f:
                json.dump(self.samples, f, ensure_ascii=False, indent=2)
        except Exception as e:
            logger.warning(f"web_image_collector: save failed ({e})")

    def add_image_file(
        self,
        image_path: str,
        concept: Optional[str],
        url: Optional[str] = None,
        concepts: Optional[Dict[str, float]] = None,
    ) -> List[Dict[str, Any]]:
        """本地图文件 → 训练样本（含去重）。"""
        if not image_path or not os.path.exists(image_path):
            return []
        key = (concept or "", image_path)
        if key in self._seen:
            return []
        self._seen.add(key)
        sample = build_training_sample(image_path, concept, url=url,
                                       extra_concepts=concepts)
        if sample:
            self.samples.append(sample)
            self._save()
        return [sample] if sample else []

    def download(self, url: str, concept: Optional[str]) -> Optional[str]:
        """下载网图到缓存。返回本地路径或 None。"""
        try:
            import httpx
            # 扩展名兜底
            ext = os.path.splitext(url.split("?")[0])[1] or ".jpg"
            if ext not in (".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp"):
                ext = ".jpg"
            name = hashlib.md5(url.encode()).hexdigest()[:16] + ext
            path = os.path.join(self.cache_dir, name)
            if os.path.exists(path):
                return path  # 已缓存
            # UA + Referer 伪装（防盗链：699pic/588ku 等素材站 403）
            headers = {
                "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                              "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36",
                "Referer": "https://www.bing.com/",
                "Accept": "image/avif,image/webp,image/*,*/*;q=0.8",
            }
            resp = httpx.get(url, timeout=20, follow_redirects=True, headers=headers)
            if resp.status_code == 200 and resp.content:
                with open(path, "wb") as f:
                    f.write(resp.content)
                return path
            logger.warning(f"web_image_collector: download failed {url} "
                           f"status={resp.status_code}")
            return None
        except Exception as e:
            logger.warning(f"web_image_collector: download error ({e})")
            return None

    def collect(self, query: str, max_images: Optional[int] = None) -> List[Dict[str, Any]]:
        """网上找图 → 下载 → 构建训练样本。

        优先用 Bing 图搜（国内可达免 key），SearXNG 图搜作兜底。
        返回本次新增样本列表。
        """
        max_images = max_images or self.max_per_query
        concept = concept_for_query(query)

        # 1. Bing 图搜（已验证国内可达，解析 murl 直链）
        urls = bing_image_search(query, max_images=max_images)
        if urls:
            return self._download_and_add(urls, concept)

        # 2. SearXNG 兜底
        try:
            from services.brain.web_search import search
            import asyncio
            # 已有运行中事件循环（如 FastAPI 请求内）则挂任务等待，
            # 否则 asyncio.run（CLI 无事件循环）
            try:
                loop = asyncio.get_running_loop()
                resp = loop.run_until_complete(
                    asyncio.ensure_future(search(query, max_results=max_images)))
            except RuntimeError:
                resp = asyncio.run(search(query, max_results=max_images))
        except Exception as e:
            logger.warning(f"web_image_collector: search failed ({e})")
            return []

        urls = []
        for r in (resp.results or []):
            urls.extend(extract_image_urls(r.snippet))
            urls.extend(extract_image_urls(r.title))
            urls.extend(extract_image_urls(r.url))
        seen: set = set()
        urls = [u for u in urls if not (u in seen or seen.add(u))]
        return self._download_and_add(urls, concept)

    def _download_and_add(self, urls: List[str], concept: Optional[str]) -> List[Dict[str, Any]]:
        """下载 URL 列表并构建样本。"""
        new_samples: List[Dict[str, Any]] = []
        for url in urls:
            path = self.download(url, concept)
            if path:
                got = self.add_image_file(path, concept, url=url)
                new_samples.extend(got)
        return new_samples

    def get_batch(self) -> List[Dict[str, Any]]:
        """取全部训练样本（供 train_supervised / LLM 提示）。"""
        return list(self.samples)

    def build_llm_vision_context(self, max_images: int = 20) -> str:
        """把采集的真实网图样本转成 LLM 可读的视觉概念先验块。

        LLM 是「老师」角色（不直接看图，消费 SNN 编码出的概念）。
        真实网图的概念分布作为先验注入，让 LLM 用真实世界视觉知识引导 SNN。

        Returns:
            多行文本（空字符串表示无样本）。
        """
        if not self.samples:
            return ""
        lines: List[str] = ["【真实网图视觉概念先验】"]
        for s in self.samples[:max_images]:
            concepts = s.get("concepts") or {}
            c_str = ", ".join(
                f"{k}({v:.2f})" for k, v in sorted(concepts.items(),
                                                   key=lambda x: -x[1])[:4])
            src = (s.get("url") or "").split("/")[-1][:40]
            lines.append(f"- 图像[{src}] 激活概念: {c_str}")
        lines.append("以上为真实世界图像激活的视觉概念分布，"
                      "可引导 SNN 对齐真实视觉语义。")
        return "\n".join(lines)

    def reset(self) -> None:
        self.samples = []
        self._seen = set()
        self._save()

"""test_web_image_collector.py — 网上找图喂 SNN/LLM 训练的工具链。

背景：训练数据从「手写/生成图」升级为「真实世界图像」，
提升 SNN 视觉概念的真实分布覆盖（手写红圆 vs 真实苹果照片）。

测试范围（不依赖网络，用本地 fixture 图）：
1. URL 提取：从搜索结果 snippet/HTML 里抽图片直链
2. 下载：真实 URL → 本地文件（mock）
3. 特征提取 + 训练样本构建：真实图 → visual features → sample
4. 概念映射：搜索词 → 标注概念（apple/banana/danger...）
5. 端到端：采集 → 样本 → train_supervised 可用
"""
import os
import sys
import tempfile

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "interface"))

from services.brain.web_image_collector import (
    extract_image_urls,
    concept_for_query,
    build_training_sample,
    WebImageCollector,
)


def _make_image(path: str, color=(200, 30, 30)) -> bool:
    """生成纯色测试图。返回是否成功（无 PIL 则 False）。"""
    try:
        from PIL import Image
        Image.new("RGB", (48, 48), color).save(path)
        return True
    except Exception:
        return False


class TestExtractImageUrls:
    """从搜索结果文本里抽图片直链。"""

    def test_extract_img_src(self):
        html = '<a><img src="https://img.example.com/apple.png" alt="x"></a>'
        urls = extract_image_urls(html)
        assert "https://img.example.com/apple.png" in urls

    def test_extract_direct_url(self):
        text = "图片： https://cdn.example.com/photo.jpg 下载"
        urls = extract_image_urls(text)
        assert "https://cdn.example.com/photo.jpg" in urls

    def test_filter_non_image(self):
        text = "页面 https://example.com/page.html 和 https://example.com/a.jpg"
        urls = extract_image_urls(text)
        assert "https://example.com/a.jpg" in urls
        assert "https://example.com/page.html" not in urls

    def test_dedup(self):
        text = "https://example.com/a.jpg 又 https://example.com/a.jpg"
        urls = extract_image_urls(text)
        assert urls.count("https://example.com/a.jpg") == 1

    def test_empty(self):
        assert extract_image_urls("") == []
        assert extract_image_urls(None) == []

    def test_bing_murl(self):
        """Bing HTML murl 直链解析。"""
        from services.brain.web_image_collector import _MURL_RE
        html = (
            '<a class="iusc" m="{&quot;murl&quot;:&quot;https://img.example.com/apple.jpg&quot;,'
            '&quot;turl&quot;:&quot;https://img.example.com/t.jpg&quot;}"></a>'
        )
        urls = [m.group(1) for m in _MURL_RE.finditer(html)]
        assert "https://img.example.com/apple.jpg" in urls


class TestConceptForQuery:
    """搜索词 → 标注概念。"""

    def test_known_concept(self):
        assert concept_for_query("red apple fruit") == "apple"
        assert concept_for_query("banana") == "banana"

    def test_danger_query(self):
        assert concept_for_query("danger warning sign") == "danger"

    def test_unknown(self):
        assert concept_for_query("zzz_unknown_xyz") is None


class TestBuildSample:
    """真实图 → 训练样本。"""

    def test_sample_structure(self):
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "img.jpg")
            if not _make_image(p):
                pytest.skip("PIL 不可用")
            s = build_training_sample(p, "apple")
            assert "visual" in s
            assert "concepts" in s
            assert isinstance(s["visual"], dict) and len(s["visual"]) > 0
            assert s["concepts"].get("apple", 0) > 0
            assert "source_path" in s  # 溯源
            assert "url" in s  # 网图来源

    def test_sample_missing_file(self):
        s = build_training_sample("/nonexistent/xyz.jpg", "apple")
        assert s is None


class TestCollector:
    """采集器端到端（mock 下载，不依赖网络）。"""

    def test_collect_builds_samples(self):
        with tempfile.TemporaryDirectory() as d:
            img_path = os.path.join(d, "apple.jpg")
            if not _make_image(img_path):
                pytest.skip("PIL 不可用")
            # 直接喂本地文件（bypass 网络），模拟采集结果
            c = WebImageCollector(cache_dir=d)
            samples = c.add_image_file(img_path, "apple", url="https://x.test/a.jpg")
            assert len(samples) == 1
            assert samples[0]["concepts"]["apple"] > 0
            assert samples[0]["url"] == "https://x.test/a.jpg"

    def test_collect_dedup(self):
        with tempfile.TemporaryDirectory() as d:
            img_path = os.path.join(d, "a.jpg")
            if not _make_image(img_path):
                pytest.skip("PIL 不可用")
            c = WebImageCollector(cache_dir=d)
            c.add_image_file(img_path, "apple")
            c.add_image_file(img_path, "apple")  # 同图同概念不重复
            assert len(c.samples) == 1

    def test_train_ready(self):
        with tempfile.TemporaryDirectory() as d:
            img_path = os.path.join(d, "a.jpg")
            if not _make_image(img_path):
                pytest.skip("PIL 不可用")
            c = WebImageCollector(cache_dir=d)
            c.add_image_file(img_path, "apple", concepts={"apple": 0.9, "fruit": 0.5})
            batch = c.get_batch()
            assert len(batch) == 1
            # 能被 CognitiveCoder.train_supervised 消费
            from services.brain.cognitive_coder import CognitiveCoder
            cc = CognitiveCoder()
            stats = cc.train_supervised(batch, eta=0.02)
            assert stats["visual"] == 1

    def test_llm_vision_context(self):
        """真实网图样本 → LLM 可读的视觉概念先验块。"""
        with tempfile.TemporaryDirectory() as d:
            img_path = os.path.join(d, "a.jpg")
            if not _make_image(img_path):
                pytest.skip("PIL 不可用")
            c = WebImageCollector(cache_dir=d)
            c.add_image_file(img_path, "apple", url="https://x.test/a.jpg",
                             concepts={"apple": 0.9, "fruit": 0.5})
            ctx = c.build_llm_vision_context()
            assert "真实网图视觉概念先验" in ctx
            assert "apple" in ctx
            assert "https://x.test/a.jpg" in ctx or "a.jpg" in ctx

    def test_llm_vision_context_empty(self):
        c = WebImageCollector(cache_dir=tempfile.mkdtemp())
        assert c.build_llm_vision_context() == ""


class TestWebSearchedImageMining:
    """从 web_search 结果里挖图片直链（真实搜索结果格式）。"""

    def test_mine_from_search_snippet(self):
        # 模拟 web_search 返回的 snippet（含 img src）
        snippet = (
            '图片预览: <img src="https://img.pikbest.com/png-images/20261124/'
            'fresh-ripe-glossy-red-apple-fruit-with-stem-and-water-drops-isolated-png'
            '_21451903.jpg!w700wp" alt="苹果">'
        )
        urls = extract_image_urls(snippet)
        assert any("pikbest.com" in u for u in urls)

    def test_mine_multiple(self):
        snippet = (
            '<img src="https://a.example.com/1.jpg">'
            '<img src="https://a.example.com/2.jpg">'
            '正文 https://a.example.com/3.jpg 与 https://a.example.com/x.html'
        )
        urls = extract_image_urls(snippet)
        assert "https://a.example.com/1.jpg" in urls
        assert "https://a.example.com/2.jpg" in urls
        assert "https://a.example.com/3.jpg" in urls
        assert "https://a.example.com/x.html" not in urls

"""ROI 定位：找到字符所在的区域，供下游 OCR 只在此区域运行。

为什么这个模块最重要（实测依据，见 log/S2-技术基线报告.md）：
- 全图 OCR 一张 3024×4032 要 36 秒
- 耗时与像素数近似成正比
- 所以先裁到字符区（约 1/20 面积），耗时应能降到 1-2 秒量级
- 更进一步，把 ROI 再上采样/缩放合适，可能降到百毫秒

算法选择（为什么不用模板匹配）：
- 全图模板匹配实测 145 ms（bench/smoke_test.py），且要求先有模板
- 本模块用**投影法**：不求匹配，只找「哪里文本密集」，是 O(N) 的
- 投影法对印刷/喷码/激光刻印都适用，不需要模板，冷启动就能用

投影法原理：
1. 灰度 + 去噪
2. 自适应/局部阈值二值化（应对光照不均）
3. 形态学闭运算把字符连成块
4. 分别沿 X、Y 方向做投影（统计每行/每列的前景像素数）
5. 找投影的「连续高区间」→ 就是一个文本行/文本块
6. 合并相邻块 → 最终 ROI
"""
from __future__ import annotations

import time
from typing import Any

import cv2
import numpy as np

from .base import BaseCapability, CapabilityError, Param


class Locate(BaseCapability):
    name = "locate"
    version = "0.1.0"

    def schema(self) -> list[Param]:
        return [
            Param("method", "enum", "projection",
                  options=["projection", "threshold", "manual"],
                  label="定位方式",
                  help="projection=自动找字符密集区（推荐）；threshold=按亮度对比找；manual=手填坐标",
                  group="定位"),
            Param("polarity", "enum", "dark_on_light",
                  options=["dark_on_light", "light_on_dark"],
                  label="字符深浅",
                  help="深色字浅色底选 dark_on_light；白字深底（如绿底白字）选 light_on_dark",
                  group="定位"),
            Param("min_text_ratio", "number", 0.15, 0.02, 0.95, 0.01, "",
                  label="文本密集度门槛",
                  help="该行/列的笔画密度至少达到峰值的多少倍才算文本行（相对值）。"
                       "整图都被框住时调大；漏掉稀疏字符时调小",
                  group="定位"),
            Param("merge_gap", "number", 3, 0, 50, 1, "px",
                  label="行间距合并",
                  help="相邻文本行距离小于此值时合并成一块。多行日期时间要合并时调大",
                  group="定位"),
            Param("padding", "number", 0, 0, 300, 1, "px",
                  label="额外边距",
                  help="在自动边距之外再多留的像素。切掉字符时调大",
                  group="定位"),
            Param("pad_ratio", "number", 0.6, 0.0, 3.0, 0.1, "倍行高",
                  label="自动留白",
                  help="按行高自动留白。OCR 需要上下留白才能认出这是一行字，"
                       "0.6 表示每边留 0.6 倍行高。裁得太紧 OCR 会认不出",
                  group="定位"),
            Param("max_rois", "number", 5, 1, 20, 1, "",
                  label="最多返回区域数",
                  help="按面积从大到小排序后取前 N 个。只要一块就设 1",
                  group="定位"),
            Param("manual_box", "roi", None,
                  label="手填区域",
                  help="方式选 manual 时必填。格式 {x, y, w, h}",
                  group="定位"),
            Param("stroke_size", "number", 0, 0, 81, 2, "px",
                  label="笔画尺度",
                  help="结构元大小，应略大于字符笔画宽度的 2 倍。填 0 自动估算（推荐）",
                  group="定位"),
            Param("min_line_h", "number", 0, 0, 500, 1, "px",
                  label="最小行高",
                  help="小于此高度的文本块会被丢弃，用于过滤噪点和装饰线。填 0 不过滤",
                  group="定位"),
            Param("downscale", "number", 0.5, 0.1, 1.0, 0.05, "倍",
                  label="定位前缩放",
                  help="先缩小再找区域能显著提速（0.5 通常够）。找到后坐标会还原",
                  group="性能"),
        ]

    def validate(self, params: dict) -> list[str]:
        errs = super().validate(params)
        if params.get("method") == "manual" and not params.get("manual_box"):
            errs.append("方式选「手填坐标」时必须填「手填区域」")
        return errs

    # ── 核心 ────────────────────────────────────────
    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        img = inputs.get("image")
        if img is None:
            raise CapabilityError("缺少输入图像（image）", "E_NO_INPUT")
        if not isinstance(img, np.ndarray):
            raise CapabilityError(f"输入不是图像，收到 {type(img).__name__}", "E_BAD_INPUT")

        p = {**{k.key: k.default for k in self.schema()}, **params}
        method = p["method"]

        t0 = time.perf_counter()

        if method == "manual":
            box = p.get("manual_box") or {}
            try:
                rois = [tuple(int(box[k]) for k in ("x", "y", "w", "h"))]
            except KeyError:
                raise CapabilityError("手填区域格式应为 {x,y,w,h}", "E_BAD_ROI")
            gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
            ms = (time.perf_counter() - t0) * 1000
            return self._build(gray, rois, ms, 0)

        # 定位前先缩放（提速关键）
        ds = float(p["downscale"])
        small = img
        if ds < 0.999:
            h, w = img.shape[:2]
            small = cv2.resize(img, (max(1, int(w * ds)), max(1, int(h * ds))),
                               interpolation=cv2.INTER_AREA)

        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY) if small.ndim == 3 else small

        # 二值化：局部阈值，抗光照不均（喷码图上常有阴影）
        binimg = self._binarize(gray, p["polarity"], int(p.get("stroke_size") or 0))

        # 投影找文本块
        rois_small = self._projection_rois(
            binimg,
            min_ratio=float(p["min_text_ratio"]),
            merge_gap=int(p["merge_gap"]),
            padding=int(p["padding"]),
            max_rois=int(p["max_rois"]),
            min_line_h=int(p.get("min_line_h") or 0),
            pad_ratio=float(p.get("pad_ratio") or 0.6),
        )

        # 坐标还原到原图
        inv = 1.0 / ds if ds < 0.999 else 1.0
        h_full, w_full = img.shape[:2]
        rois = []
        for (x, y, w, h) in rois_small:
            x2, y2 = int(x * inv), int(y * inv)
            w2, h2 = int(w * inv), int(h * inv)
            # 夹到图像边界内
            x2 = max(0, min(x2, w_full - 1))
            y2 = max(0, min(y2, h_full - 1))
            w2 = max(1, min(w2, w_full - x2))
            h2 = max(1, min(h2, h_full - y2))
            rois.append((x2, y2, w2, h2))

        ms = (time.perf_counter() - t0) * 1000
        return self._build(gray if img.ndim == 2 else img, rois, ms, len(rois_small))

    # ── 子步骤 ─────────────────────────────────────
    def _binarize(self, gray: np.ndarray, polarity: str,
                  block: int = 0) -> np.ndarray:
        """提取「笔画」，而非普通二值化。

        ★ 这是第一版失败后重写的方法。失败原因（实测，见 log/S2-ROI定位报告.md）：
          Otsu 全局阈值在有大面积背景的照片上彻底失效：
            A 图前景占比 33.6%，C 图 66%，行投影最小值 0.375/0.135
            → 每一行都超过阈值 → 返回整图 → 完全没提速

        正确做法：用**形态学黑帽/顶帽**只提取「比周围暗/亮的小块」，
        也就是笔画本身。背景是连续的，尺寸大于结构元，会被减掉。

        block 为结构元大小，应略大于笔画宽度。0 表示自动估算。
        """
        g = cv2.GaussianBlur(gray, (3, 3), 0)
        h, w = g.shape
        if block <= 0:
            # 自动估算笔画宽度：按图像短边的 1/120，夹在 5–41 之间并取奇数
            est = int(min(h, w) / 120) | 1
            block = max(5, min(41, est))

        k = cv2.getStructuringElement(cv2.MORPH_RECT, (block, block))

        if polarity == "dark_on_light":
            # 黑帽 = 闭运算 - 原图，提取「比周围暗的小块」= 深色字
            stroke = cv2.morphologyEx(g, cv2.MORPH_BLACKHAT, k)
        else:
            # 顶帽 = 原图 - 开运算，提取「比周围亮的小块」= 浅色字
            stroke = cv2.morphologyEx(g, cv2.MORPH_TOPHAT, k)

        # 自适应阈值把笔画分离出来（比固定阈值稳）
        _, b = cv2.threshold(stroke, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
        return b

    def _projection_rois(self, binimg: np.ndarray, min_ratio: float,
                         merge_gap: int, padding: int, max_rois: int,
                         min_line_h: int = 0, pad_ratio: float = 0.6) -> list[tuple]:
        """投影法找文本块"""
        h, w = binimg.shape[:2]
        # 前景 = 255
        fg = (binimg > 0).astype(np.uint8)

        # 先做闭运算，把字符之间的小空隙连起来（点阵字符尤其需要）
        k = cv2.getStructuringElement(cv2.MORPH_RECT, (max(3, w // 200) | 1, 3))
        merged = cv2.morphologyEx(fg, cv2.MORPH_CLOSE, k)

        # ── 行方向投影 ──
        row_proj = merged.sum(axis=1) / max(1, w)
        rows = self._runs(row_proj, min_ratio, merge_gap)
        if not rows:
            # 一行都没找到，退化为整图
            return [(0, 0, w, h)]

        # ── 对每个行段，再找列方向 ──
        rois = []
        for (r0, r1) in rows:
            if min_line_h and (r1 - r0 + 1) < min_line_h:
                continue
            band = merged[r0:r1, :]
            if band.size == 0:
                continue
            col_proj = band.sum(axis=0) / max(1, band.shape[0])
            cols = self._runs(col_proj, min_ratio, merge_gap)
            if not cols:
                cols = [(0, w - 1)]
            line_h = r1 - r0 + 1
            # 上下留白按行高比例（OCR 需要上下文才能认出这是文本行）
            pad_y = int(line_h * pad_ratio) + padding
            # 左右留白略大（防止切掉首尾字符）
            pad_x = max(int(line_h * pad_ratio * 0.8), padding)
            for (c0, c1) in cols:
                x = max(0, c0 - pad_x)
                y = max(0, r0 - pad_y)
                x2 = min(w, c1 + pad_x + 1)
                y2 = min(h, r1 + pad_y + 1)
                if (x2 - x) >= 8 and (y2 - y) >= 8:
                    rois.append((x, y, x2 - x, y2 - y))

        if not rois:
            return [(0, 0, w, h)]

        # 按面积排序，取前 N
        rois.sort(key=lambda r: r[2] * r[3], reverse=True)
        return rois[:max_rois]

    @staticmethod
    def _runs(proj: np.ndarray, min_ratio: float, merge_gap: int) -> list[tuple]:
        """从一维投影里找出「连续超过阈值」的区间，并合并邻近区间。

        ★ 第二版修正：阈值改为**相对值**（相对于该图投影的峰值），
          而不是绝对值。第一版用绝对 0.02 在这两张图上完全失效
          （最小值都大于 0.02）。

          相对阈值 = 峰值 × min_ratio。min_ratio 默认 0.02 太严，
          调用方现在传 0.15 左右更合适（见 schema 的 help）。
        """
        if proj.size == 0:
            return []
        peak = float(proj.max())
        if peak <= 0:
            return []
        # 相对阈值：至少达到峰值的 min_ratio 倍才算「有文本」
        th = max(peak * max(min_ratio, 0.02), 1e-6)
        above = proj > th
        if not above.any():
            return []
        segs = []
        start = None
        for i, v in enumerate(above):
            if v and start is None:
                start = i
            elif not v and start is not None:
                segs.append((start, i - 1))
                start = None
        if start is not None:
            segs.append((start, len(above) - 1))

        if not segs:
            return []
        # 合并间距小于 merge_gap 的段
        merged = [list(segs[0])]
        for s, e in segs[1:]:
            if s - merged[-1][1] - 1 <= merge_gap:
                merged[-1][1] = e
            else:
                merged.append([s, e])
        return [(int(s), int(e)) for s, e in merged]

    # ── 输出 ───────────────────────────────────────
    def _build(self, gray_or_img: np.ndarray, rois: list[tuple], ms: float,
               raw_count: int) -> dict:
        """组装输出：ROI 列表 + 每个 ROI 的裁切图"""
        crops = []
        for (x, y, w, h) in rois:
            crops.append(gray_or_img[y:y + h, x:x + w].copy())
        return {
            "rois": [{"x": x, "y": y, "w": w, "h": h} for (x, y, w, h) in rois],
            "crops": crops,
            "count": len(rois),
            "raw_count": raw_count,
            "elapsed_ms": round(ms, 2),
        }


def verify_rois(img: np.ndarray, rois: list[dict]) -> np.ndarray:
    """把 ROI 框画在图上，用于人工检查定位是否合理。"""
    out = img.copy()
    if out.ndim == 2:
        out = cv2.cvtColor(out, cv2.COLOR_GRAY2BGR)
    for i, r in enumerate(rois):
        cv2.rectangle(out, (r["x"], r["y"]),
                      (r["x"] + r["w"], r["y"] + r["h"]), (0, 255, 0), 3)
        cv2.putText(out, f"#{i + 1}", (r["x"] + 5, r["y"] + 30),
                    cv2.FONT_HERSHEY_SIMPLEX, 1.0, (0, 255, 0), 2)
    return out

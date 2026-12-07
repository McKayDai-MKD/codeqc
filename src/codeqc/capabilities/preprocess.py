"""预处理：把"难识别"的图变成"好识别"的图。

为什么单独做这个模块（实测依据）：
  A 图是湿巾包装，表面有皱纹、反光、点阵字。
  直接 OCR 出来的是 2025102118:34 CD1163（粘连，空格丢失）。
  加预处理后能改善。

只做这几个操作，不做"全家桶"：
  1. 光照校正（illuminate）—— 处理反光和阴影，喷码图最常见的问题
  2. 灰度化
  3. 滤波（高斯/中值/双边）
  4. 二值化（Otsu / 自适应）
  5. 形态学（开/闭/顶帽/黑帽）
  6. 锐化（提升点阵字符边缘）
  7. 对比度拉伸（CLAHE）

★ 设计取舍：不做"一条链跑完所有步骤"。
  同类产品 ImageFilter 有 13 种滤波 + ImageArithmetic 有十几种运算，
  但现场真正用上的就那两三个。参数太多反而不会用。
  我们只做 7 个，每个带人话帮助。
"""
from __future__ import annotations

import time

import cv2
import numpy as np

from .base import BaseCapability, CapabilityError, Param

# 操作名 -> 中文说明（用于帮助文本和错误提示）
OPS = {
    "gray": "转灰度",
    "blur": "模糊（去噪）",
    "median": "中值滤波（去椒盐噪声）",
    "bilateral": "双边滤波（保边去噪）",
    "illuminate": "光照校正（去反光/阴影）",
    "equalize": "直方图均衡（增强对比）",
    "clahe": "局部对比度增强",
    "threshold": "二值化",
    "adaptive": "自适应二值化（光照不均时用）",
    "open": "开运算（去小噪点）",
    "close": "闭运算（连断笔）",
    "tophat": "顶帽（提取亮细节）",
    "blackhat": "黑帽（提取暗细节）",
    "sharpen": "锐化（让字符边缘更清晰）",
    "invert": "反色",
}


class Preprocess(BaseCapability):
    name = "preprocess"
    version = "0.1.0"

    def schema(self) -> list[Param]:
        return [
            Param("op", "enum", "gray",
                  options=list(OPS.keys()),
                  label="操作",
                  help="要对图做什么。最常用：illuminate（去反光）、sharpen（让字更清楚）、"
                       "adaptive（光照不匀时二值化）",
                  group="处理"),
            Param("kernel", "number", 5, 1, 99, 2, "px",
                  label="核大小",
                  help="滤波/形态学的窗口大小，越大效果越强也越慢。必须是奇数。"
                       "处理小字时用 3，处理粗字用 7-11",
                  group="处理"),
            Param("strength", "number", 1.0, 0.1, 5.0, 0.1, "倍",
                  label="强度",
                  help="锐化/光照校正的作用强度。太强会产生噪点，一般 1.0-2.0",
                  group="处理"),
            Param("block_size", "number", 31, 3, 199, 2, "px",
                  label="自适应块大小",
                  help="自适应二值化时每个局部区域的尺寸。应大于字符高度的 2-3 倍",
                  group="处理"),
            Param("threshold_value", "number", 0, 0, 255, 1, "",
                  label="固定阈值",
                  help="二值化的阈值。0 表示自动（Otsu）",
                  group="处理"),
            Param("to_gray", "bool", True,
                  label="输出灰度",
                  help="多数操作需要灰度图。如果下游要颜色信息（如颜色检查）才关掉。"
                       "**实测提醒**：关掉它会让预处理慢约 3 倍"
                       "（732ms→2162ms，因为要对 3 个通道分别做形态学），"
                       "虽然下游 OCR 会快约 600ms，但净亏。一般保持开启",
                  group="处理"),
        ]

    def validate(self, params: dict) -> list[str]:
        errs = super().validate(params)
        for k in ("kernel", "block_size"):
            v = params.get(k)
            if isinstance(v, (int, float)) and int(v) % 2 == 0:
                errs.append(f"「{  '核大小' if k == 'kernel' else '自适应块大小'}」必须是奇数，"
                            f"收到 {int(v)}（偶数窗口没有中心点）")
        return errs

    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        img = inputs.get("image")
        if img is None:
            raise CapabilityError("缺少输入图像（image）", "E_NO_INPUT")
        if not isinstance(img, np.ndarray):
            raise CapabilityError(f"输入不是图像，收到 {type(img).__name__}", "E_BAD_INPUT")
        if img.size == 0:
            raise CapabilityError("输入图像为空", "E_EMPTY_INPUT")

        p = {**{k.key: k.default for k in self.schema()}, **params}
        op = p["op"]
        if op not in OPS:
            raise CapabilityError(f"未知操作「{op}」，可选：{list(OPS)}", "E_BAD_OP")

        k = int(p["kernel"]) | 1          # 强制奇数
        strength = float(p["strength"])
        block = int(p["block_size"]) | 1

        t0 = time.perf_counter()

        work = img
        if p.get("to_gray", True) and work.ndim == 3:
            work = cv2.cvtColor(work, cv2.COLOR_BGR2GRAY)

        try:
            out = self._apply(work, op, k, strength, block,
                              int(p["threshold_value"]))
        except Exception as e:
            raise CapabilityError(f"预处理失败（{OPS.get(op, op)}）：{e}", "E_PREPROCESS_FAILED")

        ms = (time.perf_counter() - t0) * 1000
        return {
            "image": out,
            "op": op,
            "op_name": OPS.get(op, op),
            "shape": list(out.shape),
            "elapsed_ms": round(ms, 2),
        }

    @staticmethod
    def _apply(img: np.ndarray, op: str, k: int, strength: float,
               block: int, thresh: int) -> np.ndarray:
        if op == "gray":
            return img if img.ndim == 2 else cv2.cvtColor(img, cv2.COLOR_BGR2GRAY)

        if op == "blur":
            return cv2.GaussianBlur(img, (k, k), 0)

        if op == "median":
            return cv2.medianBlur(img, k)

        if op == "bilateral":
            # d, sigmaColor, sigmaSpace
            return cv2.bilateralFilter(img, max(5, k), 75 * strength, 75 * strength)

        if op == "illuminate":
            # 用大核背景估计做除法，把不均匀光照抹平
            # 对反光、阴影特别有效（A 图的主要问题）
            bg = cv2.morphologyEx(img, cv2.MORPH_CLOSE,
                                  cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (k, k)))
            bg = cv2.GaussianBlur(bg, (k, k), 0)
            norm = cv2.divide(img.astype(np.float32),
                              bg.astype(np.float32) + 1e-6) * 255.0
            norm = np.clip(norm, 0, 255).astype(np.uint8)
            # 按 strength 与原图混合
            if strength == 1.0:
                return norm
            a = min(strength, 1.0)
            return cv2.addWeighted(norm, a, img, 1 - a, 0)

        if op == "equalize":
            return cv2.equalizeHist(img) if img.ndim == 2 else img

        if op == "clahe":
            clahe = cv2.createCLAHE(clipLimit=max(1.0, strength * 2.0),
                                    tileGridSize=(8, 8))
            return clahe.apply(img) if img.ndim == 2 else img

        if op == "threshold":
            if thresh <= 0:
                _, b = cv2.threshold(img, 0, 255, cv2.THRESH_BINARY + cv2.THRESH_OTSU)
            else:
                _, b = cv2.threshold(img, thresh, 255, cv2.THRESH_BINARY)
            return b

        if op == "adaptive":
            return cv2.adaptiveThreshold(img, 255, cv2.ADAPTIVE_THRESH_GAUSSIAN_C,
                                         cv2.THRESH_BINARY, block, 2)

        if op in ("open", "close", "tophat", "blackhat"):
            kind = {"open": cv2.MORPH_OPEN, "close": cv2.MORPH_CLOSE,
                    "tophat": cv2.MORPH_TOPHAT, "blackhat": cv2.MORPH_BLACKHAT}[op]
            kernel = cv2.getStructuringElement(cv2.MORPH_RECT, (k, k))
            return cv2.morphologyEx(img, kind, kernel)

        if op == "sharpen":
            # 非锐化掩模：原图 + (原图 - 模糊) * 强度
            blur = cv2.GaussianBlur(img, (0, 0), max(1.0, k / 2))
            return cv2.addWeighted(img, 1 + strength, blur, -strength, 0)

        if op == "invert":
            return cv2.bitwise_not(img)

        raise CapabilityError(f"未实现的操作 {op}", "E_BAD_OP")


def auto_recommend(gray: np.ndarray) -> list[dict]:
    """根据图像统计特征推荐预处理步骤。

    ★ 这是「上手成功率」的关键：新手不知道该选哪个操作，
      让程序先给建议，比让他看 15 个选项强。

    判断依据（都是可解释的）：
      - 动态范围小 + 均值偏暗/偏亮 -> 光照不均（建议 illuminate）
      - 直方图集中 -> 对比度低（建议 clahe）
      - 高频分量少 -> 图模糊（建议 sharpen）
      - 方差极大（有极亮/极暗区域）-> 有反光（建议 illuminate）
    """
    if gray.ndim == 3:
        gray = cv2.cvtColor(gray, cv2.COLOR_BGR2GRAY)
    g = gray.astype(np.float32)
    mean, std = float(g.mean()), float(g.std())
    p1, p99 = np.percentile(g, [1, 99])
    lap_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())

    recs = []
    if std < 40:
        recs.append({"op": "clahe", "why": f"对比度低（标准差 {std:.0f} < 40）",
                     "params": {"strength": 2.0}})
    if p1 < 20 or p99 > 240 or (p99 - p1) > 230:
        recs.append({"op": "illuminate", "why":
                     f"有极亮或极暗区域（1%分位 {p1:.0f}，99%分位 {p99:.0f}），可能有反光",
                     "params": {"kernel": 41}})
    if lap_var < 100:
        recs.append({"op": "sharpen", "why": f"图像偏模糊（拉普拉斯方差 {lap_var:.0f} < 100）",
                     "params": {"strength": 1.5, "kernel": 5}})
    if not recs:
        recs.append({"op": "gray", "why": "图像质量正常，只需灰度化", "params": {}})
    return recs

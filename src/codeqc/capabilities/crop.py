"""裁剪：按 ROI 取子图。

看似简单，但有几个容易出错的点（都在测试里覆盖了）：
  1. ROI 超出图像边界 -> 必须夹紧，不能崩
  2. 宽高为 0 或负数 -> 必须报错，不能返回空图让下游莫名其妙
  3. 坐标系：是 (x,y,w,h) 还是 (x1,y1,x2,y2) -> 明确用 (x,y,w,h)
"""
from __future__ import annotations

import time

import cv2
import numpy as np

from .base import BaseCapability, CapabilityError, Param


class Crop(BaseCapability):
    name = "crop"
    version = "0.1.0"

    def schema(self) -> list[Param]:
        return [
            Param("roi", "roi", None,
                  label="裁剪区域",
                  help="要裁的范围，格式 {x, y, w, h}。可从上游 locate 的输出取",
                  group="裁剪", required=True),
            Param("padding", "number", 0, 0, 200, 1, "px",
                  label="外扩",
                  help="四周多取多少像素。字符被切边时调大",
                  group="裁剪"),
            Param("clamp", "bool", True,
                  label="自动夹紧",
                  help="开着=超出图像边界时自动修正到边界内（推荐）；"
                       "关掉=超界直接报错",
                  group="裁剪"),
            Param("min_size", "number", 8, 1, 500, 1, "px",
                  label="最小边长",
                  help="裁剪结果小于此值时视为无效。太小说明 ROI 填错了",
                  group="裁剪"),
        ]

    def validate(self, params: dict) -> list[str]:
        errs = super().validate(params)
        roi = params.get("roi")
        if not roi:
            errs.append("「裁剪区域」必填")
        elif isinstance(roi, dict):
            miss = [k for k in ("x", "y", "w", "h") if k not in roi]
            if miss:
                errs.append(f"「裁剪区域」缺少 {miss}，格式应为 {{x, y, w, h}}")
            else:
                if roi["w"] <= 0 or roi["h"] <= 0:
                    errs.append(f"「裁剪区域」宽高必须为正，收到 w={roi['w']} h={roi['h']}")
        return errs

    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        img = inputs.get("image")
        if img is None:
            raise CapabilityError("缺少输入图像（image）", "E_NO_INPUT")
        if not isinstance(img, np.ndarray):
            raise CapabilityError(f"输入不是图像，收到 {type(img).__name__}", "E_BAD_INPUT")

        p = {**{k.key: k.default for k in self.schema()}, **params}
        roi = p.get("roi")
        if not roi:
            raise CapabilityError("缺少裁剪区域（roi）", "E_NO_ROI")
        try:
            x, y, w, h = (int(roi[k]) for k in ("x", "y", "w", "h"))
        except (KeyError, TypeError, ValueError) as e:
            raise CapabilityError(f"裁剪区域格式错误：{e}", "E_BAD_ROI")

        if w <= 0 or h <= 0:
            raise CapabilityError(f"裁剪宽高必须为正：w={w} h={h}", "E_BAD_ROI")

        t0 = time.perf_counter()
        H, W = img.shape[:2]
        pad = int(p["padding"])
        x0, y0 = x - pad, y - pad
        x1, y1 = x + w + pad, y + h + pad

        clamped = False
        if x0 < 0 or y0 < 0 or x1 > W or y1 > H:
            if not p.get("clamp", True):
                raise CapabilityError(
                    f"裁剪区域超出图像：ROI=({x},{y},{w},{h}) 图像={W}x{H}",
                    "E_ROI_OUT_OF_BOUNDS")
            nx0, ny0 = max(0, x0), max(0, y0)
            nx1, ny1 = min(W, x1), min(H, y1)
            clamped = (nx0, ny0, nx1, ny1) != (x0, y0, x1, y1)
            x0, y0, x1, y1 = nx0, ny0, nx1, ny1

        out = img[y0:y1, x0:x1].copy()
        ms = (time.perf_counter() - t0) * 1000

        min_size = int(p["min_size"])
        if out.shape[0] < min_size or out.shape[1] < min_size:
            raise CapabilityError(
                f"裁剪结果过小（{out.shape[1]}x{out.shape[0]}，下限 {min_size}），"
                f"检查 ROI 是否填错", "E_CROP_TOO_SMALL")

        return {
            "image": out,
            "shape": list(out.shape),
            "applied_roi": {"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0},
            "clamped": clamped,
            "elapsed_ms": round(ms, 3),
        }

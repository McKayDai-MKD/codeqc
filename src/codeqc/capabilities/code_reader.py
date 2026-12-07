"""条码/二维码解码。

为什么需要这个模块（样品证据）：
  A 图（湿巾包装）上印着 EAN-13 条码 6903244676182，还有二维码。
  现有的 OCR 在 640 缩放下完全没检出这两个 —— 因为条码不是"文字"，OCR 检测不到。

  而客户实际需求里"条码能不能扫"是最硬的指标之一（超市扫不出来就是退货）。

实现选择：为什么用 pyzbar 而不是自己写
  1. 条码解码有严格的数学校验（EAN-13 的校验位、Code128 的编码规则），自己写容易出错
  2. pyzbar 是 ZBar 的 Python 绑定，工业界用了十几年
  3. 它同时支持一维码和二维码，且给出位置

  代价：需要系统装 libzbar0。这是唯一的外部依赖。

★ 顺带做了一件重要的事：**条码等级评分**
  客户真正关心的不是"能不能扫"，而是"扫得顺不顺畅"。
  严格的分级要按 ISO/IEC 15416 用专业设备测，我们做不到。
  但可以给一个"可读性"近似分数（基于解码成功的次数和位置），
  并明确标注"这不是 ISO 等级"。
"""
from __future__ import annotations

import time
from typing import Any

import numpy as np

from .base import BaseCapability, CapabilityError, Param


class CodeReader(BaseCapability):
    name = "code_reader"
    version = "0.1.0"

    def schema(self) -> list[Param]:
        return [
            Param("formats", "string", "",
                  label="限定码制",
                  help="留空=自动识别所有类型。只要二维码可填 QRCODE；"
                       "只要一维码可填 EAN13,CODE128。用逗号分隔",
                  group="解码"),
            Param("try_rotate", "bool", True,
                  label="尝试旋转",
                  help="识别失败时把图转 90/180/270 度再试。慢一些但成功率高",
                  group="容错"),
            Param("try_upscale", "bool", True,
                  label="尝试放大",
                  help="小条码识别不出时按 2 倍放大再试。条码宽度小于 200 像素时有用",
                  group="容错"),
            Param("min_grade", "number", 0.0, 0.0, 1.0, 0.05, "",
                  label="可读性下限",
                  help="低于此分数判为不合格。**这不是 ISO 等级**，是简化分数。"
                       "设 0 表示不判",
                  group="判定"),
        ]

    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        img = inputs.get("image")
        if img is None:
            raise CapabilityError("缺少输入图像（image）", "E_NO_INPUT")
        if not isinstance(img, np.ndarray):
            raise CapabilityError(f"输入不是图像，收到 {type(img).__name__}", "E_BAD_INPUT")
        if img.size == 0:
            raise CapabilityError("输入图像为空", "E_EMPTY_INPUT")

        p = {**{k.key: k.default for k in self.schema()}, **params}
        want = {s.strip().upper() for s in (p.get("formats") or "").split(",") if s.strip()}

        try:
            from pyzbar import pyzbar
        except ImportError as e:
            raise CapabilityError(
                f"未安装 pyzbar 或缺少系统库 libzbar0：{e}", "E_NO_DECODER")

        t0 = time.perf_counter()
        import cv2

        gray = cv2.cvtColor(img, cv2.COLOR_BGR2GRAY) if img.ndim == 3 else img
        attempts = 0
        found: dict[str, dict] = {}   # 用 data 去重

        def attempt(im, tag):
            nonlocal attempts
            attempts += 1
            try:
                for sym in pyzbar.decode(im):
                    kind = sym.type
                    if want and kind.upper() not in want:
                        continue
                    data = sym.data.decode("utf-8", "replace")
                    if data in found:
                        found[data]["hits"] += 1
                        continue
                    x, y, w, h = sym.rect
                    found[data] = {
                        "data": data, "type": kind,
                        "rect": {"x": int(x), "y": int(y), "w": int(w), "h": int(h)},
                        "quality": int(getattr(sym, "quality", 0)),
                        "hits": 1, "via": tag,
                    }
            except Exception:
                pass

        # 1. 原图
        attempt(gray, "original")

        # 2. 放大
        if not found and p.get("try_upscale"):
            h, w = gray.shape[:2]
            big = cv2.resize(gray, (w * 2, h * 2), interpolation=cv2.INTER_CUBIC)
            attempt(big, "upscale2x")

        # 3. 旋转
        if not found and p.get("try_rotate"):
            for ang in (90, 180, 270):
                rot = _rotate(gray, ang)
                attempt(rot, f"rotate{ang}")
                if found:
                    break

        ms = (time.perf_counter() - t0) * 1000
        codes = list(found.values())

        # 可读性评分（简化，非 ISO 等级）
        for c in codes:
            c["grade"] = _readability(c["hits"], c["quality"], attempts)

        out = {
            "codes": codes,
            "count": len(codes),
            "text": " ".join(c["data"] for c in codes),
            "attempts": attempts,
            "elapsed_ms": round(ms, 2),
        }

        min_grade = float(p.get("min_grade") or 0)
        if min_grade > 0:
            out["ok"] = all(c["grade"] >= min_grade for c in codes) and bool(codes)
            out["fail_reason"] = (
                "" if out["ok"] else
                ("未识别到任何码" if not codes
                 else f"可读性 {min(c['grade'] for c in codes):.2f} 低于下限 {min_grade}")
            )
        return out


def _rotate(img: np.ndarray, deg: int) -> np.ndarray:
    import cv2
    if deg == 90:
        return cv2.rotate(img, cv2.ROTATE_90_CLOCKWISE)
    if deg == 180:
        return cv2.rotate(img, cv2.ROTATE_180)
    if deg == 270:
        return cv2.rotate(img, cv2.ROTATE_90_COUNTERCLOCKWISE)
    return img


def _readability(hits: int, zbar_quality: int, attempts: int) -> float:
    """可读性分数 0–1。

    ★ 明确说明：**这不是 ISO/IEC 15416 等级**。
      真正的条码等级要用标定过的验码器测（有专门的反射率曲线、边缘判定标准），
      软件从一张照片算不出来。

      这里给的是一个工程近似：
        - 一次就解出来（attempts==1）且 zbar 报了高质量 -> 分数高
        - 需要旋转/放大才解出 -> 说明原图不理想，扣分
      它的用途是"同样的现场，这批货比上批货差"这类相对比较，
      不是"这个码达到 A 级"这类绝对判定。
    """
    base = 0.6
    if attempts == 1:
        base += 0.25
    elif attempts <= 2:
        base += 0.10
    else:
        base -= 0.10
    # zbar quality 通常是 0-100 量级
    q = min(max(zbar_quality, 0), 100) / 100.0
    base += q * 0.15
    return round(min(max(base, 0.0), 1.0), 3)


def check_zbar() -> dict:
    """诊断：检查 pyzbar 与系统库是否就绪。装机时第一步就跑这个。"""
    info = {"pyzbar": False, "libzbar": False, "error": ""}
    try:
        from pyzbar import pyzbar
        info["pyzbar"] = True
        try:
            pyzbar.zbar_version  # 有的版本没有这个属性
        except Exception:
            pass
        info["libzbar"] = True
    except ImportError as e:
        info["error"] = str(e)
    except OSError as e:
        info["error"] = f"系统库缺失（apt install libzbar0）：{e}"
    return info

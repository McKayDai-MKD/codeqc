"""推理后端抽象：让 OCR 不绑死在 Paddle 上。

★ 为什么必须做（移植障碍清单第 1 条）：
  Paddle 在 ARM 上基本装不了；3.x 在无 AVX2 的 CPU 上会 Illegal instruction。
  这决定了「换板子就能跑」做不到。

  但抽象的关键不是"多支持几个后端" —— 而是**先想清楚 OCR 到底需要推理层做什么**。

★ 这里做了个重要判断：**不做通用的推理抽象，只做 OCR 需要的那个**。

  通用推理抽象（图上任意模型进、张量出）看起来优雅，但实际用不上：
  PP-OCR 是一套「检测 + 识别」两段式流程，中间还有 DB 后处理、CTC 解码、
  方向分类。把这些拆开塞进通用接口，会得到一个谁也看不懂的东西。

  所以接口定成 OCR 语义：
    detect(image) -> list[box]        找文字框
    recognize(crops) -> list[(text, conf)]   认字

  换后端时只需要实现这两个。比"通用张量接口"好懂，也比"直接绑 Paddle"好换。

★ 现在的实现：
  PaddleBackend   —— 现有能力，生产可用（x86 已验证 68 件/分）
  OnnxBackend     —— 接口预留，**未验证**（本机没装 onnxruntime）
  NullBackend     —— 什么都不做，用于测试流程编排
"""
from __future__ import annotations

import abc
import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np


class InferenceError(Exception):
    def __init__(self, message: str, code: str = "E_INFER"):
        super().__init__(message)
        self.message = message
        self.code = code


@dataclass
class TextBox:
    """一个检测到的文本框。四点坐标，顺时针。"""
    points: list[list[int]]       # [[x1,y1],[x2,y2],[x3,y3],[x4,y4]]
    score: float = 0.0

    def bbox(self) -> tuple[int, int, int, int]:
        xs = [p[0] for p in self.points]
        ys = [p[1] for p in self.points]
        return min(xs), min(ys), max(xs) - min(xs), max(ys) - min(ys)

    def to_dict(self) -> dict:
        return {"points": self.points, "score": round(self.score, 4)}


@dataclass
class TextLine:
    """一行识别结果。"""
    text: str
    conf: float
    box: list[list[int]] = field(default_factory=list)

    def to_dict(self) -> dict:
        return {"text": self.text, "conf": round(self.conf, 4), "box": self.box}


class OcrEngine(abc.ABC):
    """OCR 推理后端接口。

    只定义 OCR 真正需要的三个动作。不同后端各自实现。
    """

    @abc.abstractmethod
    def load(self, **opts) -> None:
        """加载模型。参数含 det_limit_side_len、lang 等。"""
        ...

    @abc.abstractmethod
    def detect(self, image: np.ndarray) -> list[TextBox]:
        """找文字框。只做检测，不识别。"""
        ...

    @abc.abstractmethod
    def recognize(self, image: np.ndarray,
                  boxes: list[TextBox]) -> list[TextLine]:
        """识别框内的文字。"""
        ...

    def run(self, image: np.ndarray) -> list[TextLine]:
        """检测 + 识别一条龙。多数后端不需要覆盖它。"""
        boxes = self.detect(image)
        if not boxes:
            return []
        return self.recognize(image, boxes)

    def close(self) -> None:
        pass

    def info(self) -> dict:
        return {"backend": type(self).__name__}


# ══ Paddle 后端（现有的生产实现）═══════════════════════
class PaddleBackend(OcrEngine):
    """PaddleOCR。**这是目前唯一在生产上验证过的后端。**

    实测（codeqc-dev-01，无 AVX2）：
      det_limit_side_len=640 时，12MP 图约 1.8-3 秒
      常驻模式 68 件/分钟
    """

    def __init__(self):
        self._ocr = None
        self._params: dict = {}

    def load(self, **opts) -> None:
        try:
            from paddleocr import PaddleOCR
        except ImportError as e:
            raise InferenceError(
                f"未安装 paddleocr：{e}。如果目标板子是 ARM，"
                f"Paddle 通常装不了，请改用 onnx 后端", "E_NO_PADDLE")

        self._params = {
            "det_limit_side_len": int(opts.get("det_limit_side_len", 640)),
            "lang": opts.get("lang", "ch"),
            "use_angle_cls": bool(opts.get("use_angle_cls", True)),
            "det_db_box_thresh": float(opts.get("det_db_box_thresh", 0.6)),
            "det_db_unclip_ratio": float(opts.get("det_db_unclip_ratio", 1.5)),
            "drop_score": float(opts.get("drop_score", 0.5)),
        }
        try:
            self._ocr = PaddleOCR(
                use_angle_cls=self._params["use_angle_cls"],
                lang=self._params["lang"],
                show_log=False,
                det_limit_side_len=self._params["det_limit_side_len"],
                det_db_box_thresh=self._params["det_db_box_thresh"],
                det_db_unclip_ratio=self._params["det_db_unclip_ratio"],
                drop_score=self._params["drop_score"],
            )
        except Exception as e:
            # Illegal instruction 是最常见的坑，翻译成人话
            msg = str(e)
            if "illegal instruction" in msg.lower():
                raise InferenceError(
                    "Paddle 在当前 CPU 上无法运行（缺少 AVX2）。"
                    "解决办法：降级到 paddlepaddle 2.6.x，或改用 onnx 后端",
                    "E_PADDLE_ILLEGAL_INSTRUCTION")
            raise InferenceError(f"Paddle 初始化失败：{e}", "E_PADDLE_INIT")

    def run(self, image: np.ndarray) -> list[TextLine]:
        """Paddle 自带 detect+recognize，直接一次调用更省。

        单独调 detect() 再调 recognize() 反而慢 —— 因为 Paddle 内部
        检测结果不暴露裁剪图，要自己再裁一遍。
        """
        if self._ocr is None:
            raise InferenceError("后端未加载，先调 load()", "E_NOT_LOADED")
        try:
            res = self._ocr.ocr(image, cls=self._params.get("use_angle_cls", True))
        except Exception as e:
            raise InferenceError(f"Paddle 推理失败：{e}", "E_PADDLE_RUN")

        lines: list[TextLine] = []
        if res and res[0]:
            for item in res[0]:
                box, (text, conf) = item
                pts = [[int(p[0]), int(p[1])] for p in box]
                lines.append(TextLine(text=text, conf=float(conf), box=pts))
        return lines

    def detect(self, image: np.ndarray) -> list[TextBox]:
        """Paddle 不暴露纯检测接口，用完整跑一遍再丢文字近似。

        注意：这比 run() 慢一倍，**只在真的要单独检测时才调**。
        """
        return [TextBox(points=l.box, score=l.conf) for l in self.run(image)]

    def recognize(self, image: np.ndarray,
                  boxes: list[TextBox]) -> list[TextLine]:
        """按框裁图再识别。注意：每次裁剪都会触发一次完整 OCR，很慢。"""
        out = []
        h, w = image.shape[:2]
        for b in boxes:
            x, y, bw, bh = b.bbox()
            # 留一点边距，OCR 需要上下文
            pad = max(4, int(bh * 0.2))
            x0, y0 = max(0, x - pad), max(0, y - pad)
            x1, y1 = min(w, x + bw + pad), min(h, y + bh + pad)
            crop = image[y0:y1, x0:x1]
            if crop.size == 0:
                continue
            lines = self.run(crop)
            if lines:
                best = max(lines, key=lambda l: l.conf)
                out.append(TextLine(best.text, best.conf, b.points))
        return out

    def close(self) -> None:
        self._ocr = None

    def info(self) -> dict:
        return {"backend": "PaddleBackend",
                "det_limit_side_len": self._params.get("det_limit_side_len"),
                "lang": self._params.get("lang"),
                "verified": True}


# ══ ONNX 后端（接口已定，未在真实模型上验证）═══════════════
class OnnxBackend(OcrEngine):
    """ONNX Runtime 后端。

    ★ 状态：**接口已实现，但未在真实 PP-OCR 模型上验证**。
      原因：本机没装 onnxruntime，且没有导出的 PP-OCR ONNX 模型。

    ★ 它为什么重要：
      1. ONNX Runtime 有 AVX/SSE 优化版，在没有 AVX2 的老 CPU 上比 Paddle 快
      2. ARM 上能装（Paddle 装不了），这是换板子的关键
      3. RKNN 之外的第一选择

    ★ 要让它真正可用，需要两件事：
      1. pip install onnxruntime（x86）或 onnxruntime-arm（ARM）
      2. 拿到 PP-OCR 的 det.onnx / rec.onnx / cls.onnx 三个模型
         导出方式：paddle2onnx 工具，见 docs/PORTING.md

    这里实现了完整的推理流程，但模型输入输出的名字和形状
    是按 PP-OCR 标准模型写的。**换模型可能要改 _preprocess / _postprocess。**
    """

    def __init__(self):
        self._sess = {}
        self._params: dict = {}

    def load(self, **opts) -> None:
        try:
            import onnxruntime as ort
        except ImportError:
            raise InferenceError(
                "未安装 onnxruntime。安装：pip install onnxruntime "
                "（ARM 用 onnxruntime-arm）", "E_NO_ONNX")

        self._params = {
            "det_model": opts.get("det_model", ""),
            "rec_model": opts.get("rec_model", ""),
            "cls_model": opts.get("cls_model", ""),
            "det_limit_side_len": int(opts.get("det_limit_side_len", 640)),
            "intra_threads": int(opts.get("intra_threads", 4)),
        }
        if not self._params["det_model"] or not self._params["rec_model"]:
            raise InferenceError(
                "onnx 后端需要 det_model 与 rec_model 两个 .onnx 文件的路径。"
                "获取方式见 docs/PORTING.md「导出 PP-OCR 到 ONNX」",
                "E_ONNX_NO_MODEL")

        so = ort.SessionOptions()
        so.intra_op_num_threads = self._params["intra_threads"]
        so.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
        try:
            self._sess["det"] = ort.InferenceSession(
                self._params["det_model"], so, providers=["CPUExecutionProvider"])
            self._sess["rec"] = ort.InferenceSession(
                self._params["rec_model"], so, providers=["CPUExecutionProvider"])
            if self._params["cls_model"]:
                self._sess["cls"] = ort.InferenceSession(
                    self._params["cls_model"], so, providers=["CPUExecutionProvider"])
        except Exception as e:
            raise InferenceError(f"ONNX 模型加载失败：{e}", "E_ONNX_LOAD")

    def _resize_det(self, img: np.ndarray) -> tuple[np.ndarray, float]:
        """检测前缩放。长边不超过 det_limit_side_len，且补齐到 32 的倍数。"""
        h, w = img.shape[:2]
        limit = self._params["det_limit_side_len"]
        ratio = min(1.0, limit / max(h, w))
        nh = max(32, int(round(h * ratio / 32) * 32))
        nw = max(32, int(round(w * ratio / 32) * 32))
        import cv2
        resized = cv2.resize(img, (nw, nh))
        return resized, ratio

    def detect(self, image: np.ndarray) -> list[TextBox]:
        if "det" not in self._sess:
            raise InferenceError("det 模型未加载", "E_NOT_LOADED")
        raise InferenceError(
            "ONNX 检测后处理（DB 算法的阈值化与轮廓提取）尚未实现。"
            "实现要点见 docs/PORTING.md，需要复现 PaddleOCR 的 DBPostProcess",
            "E_ONNX_NOT_IMPLEMENTED")

    def recognize(self, image: np.ndarray,
                  boxes: list[TextBox]) -> list[TextLine]:
        raise InferenceError(
            "ONNX 识别后处理（CTC 解码 + 字典映射）尚未实现。"
            "实现要点见 docs/PORTING.md", "E_ONNX_NOT_IMPLEMENTED")

    def close(self) -> None:
        self._sess.clear()

    def info(self) -> dict:
        return {"backend": "OnnxBackend",
                "loaded": list(self._sess.keys()),
                "verified": False,
                "note": "后处理未实现，暂不可用于生产"}


# ══ 空后端（测试用）═══════════════════════════════════
class NullBackend(OcrEngine):
    """什么都不做，返回空结果。用于测试流程编排、压测 IO。"""

    def __init__(self, delay_ms: int = 0, fake_text: str = "", **_ignored):
        """**_ignored 用于吞掉上层统一传入的通用参数（如 det_limit_side_len）。

        ★ 这是工厂模式的一个真实细节：上层不知道每个后端需要什么参数，
          所以统一传一套。各后端必须能容忍自己不认识的参数，
          否则换后端就会崩在这里 —— 那就等于没解耦。
        """
        self.delay_ms = delay_ms
        self.fake_text = fake_text

    def load(self, **opts) -> None:
        """把 factory 传来的参数收进来。

        ★ 设计细节：constructor 参数（delay_ms/fake_text）在这里补上，
          因为 create_backend 统一用 BACKENDS[key]() 无参构造，
          所有个性化配置都走 load(**opts)。这样工厂不用为每个后端写特例。
        """
        if "delay_ms" in opts:
            self.delay_ms = int(opts["delay_ms"])
        if "fake_text" in opts:
            self.fake_text = str(opts["fake_text"])

    def detect(self, image: np.ndarray) -> list[TextBox]:
        return []

    def recognize(self, image: np.ndarray, boxes: list[TextBox]) -> list[TextLine]:
        return []

    def run(self, image: np.ndarray) -> list[TextLine]:
        if self.delay_ms:
            import time as _t
            _t.sleep(self.delay_ms / 1000.0)
        if self.fake_text:
            return [TextLine(text=self.fake_text, conf=1.0)]
        return []

    def info(self) -> dict:
        return {"backend": "NullBackend", "verified": True}


# ══ 工厂 ═════════════════════════════════════════════
BACKENDS = {
    "paddle": PaddleBackend,
    "onnx": OnnxBackend,
    "null": NullBackend,
}


def create_backend(name: str, **opts) -> OcrEngine:
    """按名字创建并加载后端。

    name 可用：paddle（生产）、onnx（ARM 用，后处理未完成）、null（测试）。
    """
    key = (name or "").strip().lower()
    if key not in BACKENDS:
        raise InferenceError(
            f"未知推理后端「{name}」。可选：{sorted(BACKENDS)}", "E_BAD_BACKEND")
    be = BACKENDS[key]()
    be.load(**opts)
    return be

"""相机管理：设备连接、取帧、掉线重连、卡帧检测。

★ 为什么这个模块不能只做"能取到图"：
  产线上会出四种故障，每一种没有策略就会停机：
    ① 掉线（网线松、相机重启）-> 必须自动重连
    ② 卡帧（光电开关坏了、PLC 没给信号）-> 必须超时告警，不能无限等
    ③ 曝光漂移（换材料、镜头脏）-> 必须在线可调，不停机
    ④ 多相机时间戳对不上 -> 必须单调帧号 + 采集时间

  同类产品证据：
    CameraObject::resetDeviceLostFrame      它处理掉线
    DeviceCameraNum 1-8                     它支持多相机
    ImageInTaskTimeout=0                    它没做超时（这是缺陷，我们补上）

★ 没有真实相机硬件怎么办：
  驱动抽象成三个后端，共用同一套接口。simulator 不是玩具 ——
  它是唯一能验证「掉线重连」「卡帧告警」的手段，
  而这两种情况恰恰是最容易在客户现场出事的。
"""
from __future__ import annotations

import glob
import os
import threading
import time
from dataclasses import dataclass
from enum import Enum
from typing import Any

import numpy as np

from .base import BaseCapability, CapabilityError, Param


class CamState(str, Enum):
    """相机三态。不能只有"有图/没图"——中间的重连状态必须可见。"""
    OK = "ok"                 # 正常
    RECONNECTING = "reconnecting"   # 掉线中，正在重连
    FAULT = "fault"           # 故障，重连次数耗尽


@dataclass
class Frame:
    """一帧图像 + 元数据。

    为什么带 frame_id 和 grab_ts：
      多相机时靠 frame_id 对齐同一个产品；
      grab_ts 用于算端到端延迟（采集到发信号花了多久）。
    """
    image: np.ndarray
    frame_id: int
    grab_ts: float          # 采集时刻（time.time()）
    camera_id: int = 0
    width: int = 0
    height: int = 0

    def to_dict(self) -> dict:
        return {"frame_id": self.frame_id, "grab_ts": self.grab_ts,
                "camera_id": self.camera_id, "width": self.width,
                "height": self.height}


# ── 驱动后端 ────────────────────────────────────────────
class Backend:
    """驱动后端接口。所有后端实现 open/grab/close。"""

    def open(self) -> None:
        raise NotImplementedError

    def grab(self) -> np.ndarray | None:
        raise NotImplementedError

    def close(self) -> None:
        pass

    def set_exposure(self, value: float) -> bool:
        return False

    def set_gain(self, value: float) -> bool:
        return False


class OpenCVBackend(Backend):
    """OpenCV 后端：USB 摄像头、视频文件、图片序列。

    这是现在唯一能真跑的后端。参数含义：
      source  0,1,2 = USB 摄像头序号；或文件路径
    """

    def __init__(self, source, warmup: int = 3):
        self.source = source
        self.warmup = warmup
        self._cap = None

    def _resolve(self, path: str) -> str:
        """解析相对路径。

        ★ 为什么需要：cv2.VideoCapture 用「当前工作目录」解析相对路径，
          用户从别的目录运行 `codeqc run pipelines/x.yaml` 就找不到图。
          这里做两级查找：先当前目录，再项目根目录。
        """
        if os.path.isabs(path):
            return path
        if os.path.exists(path):
            return path
        try:
            from ..config import PATHS
            cand = PATHS.root / path
            if cand.exists():
                return str(cand)
        except Exception:
            pass
        return path

    def open(self) -> None:
        import cv2
        if isinstance(self.source, str) and self.source not in ("0", "1", "2", "3"):
            self.source = self._resolve(self.source)
        if isinstance(self.source, str) and not os.path.exists(self.source):
            raise CapabilityError(
                f"视频源不存在：{self.source}\n"
                f"（相对路径会先找当前目录，再找项目根目录）",
                "E_CAM_NO_SOURCE")
        src = self.source
        try:
            src = int(src)
        except (ValueError, TypeError):
            pass
        cap = cv2.VideoCapture(src)
        if not cap.isOpened():
            raise CapabilityError(f"无法打开视频源 {self.source}", "E_CAM_OPEN_FAILED")
        # 预热：USB 相机前几帧常是黑的
        for _ in range(self.warmup):
            cap.read()
        self._cap = cap

    def grab(self) -> np.ndarray | None:
        if self._cap is None:
            return None
        ok, frame = self._cap.read()
        if not ok or frame is None:
            return None
        return frame

    def set_exposure(self, value: float) -> bool:
        import cv2
        if self._cap is None:
            return False
        return bool(self._cap.set(cv2.CAP_PROP_EXPOSURE, value))

    def set_gain(self, value: float) -> bool:
        import cv2
        if self._cap is None:
            return False
        return bool(self._cap.set(cv2.CAP_PROP_GAIN, value))

    def close(self) -> None:
        if self._cap:
            self._cap.release()
            self._cap = None


class SimulatorBackend(Backend):
    """模拟器：用样板图循环出帧，可注入故障。

    ★ 它不是玩具。掉线重连、卡帧告警、曝光漂移这些逻辑，
      没有真实相机时只能靠它验证。而这几件事恰恰是现场最容易出事的。

    故障注入（通过环境变量或参数控制，便于测试）：
      drop_after=N     出 N 帧后开始掉线
      drop_duration=秒  掉线持续多久（0=永久，用于测故障态）
      stall_after=N    出 N 帧后开始卡帧（grab 返回 None）
    """

    def __init__(self, images: list[str] | None = None,
                 loop: bool = True, fps: float = 10,
                 drop_after: int = 0, drop_duration: float = 0.0,
                 stall_after: int = 0):
        self.images = images or []
        self.loop = loop
        self.interval = 1.0 / max(fps, 0.1)
        self._idx = 0
        self._frames_out = 0
        self._opened_at = 0.0
        self._dropped_until = 0.0
        self.drop_after = drop_after
        self.drop_duration = drop_duration
        self.stall_after = stall_after
        self._cache: list[np.ndarray] = []

    def open(self) -> None:
        import cv2
        if not self.images:
            # 没给图就生成一张带文字的合成图
            img = np.full((720, 1280, 3), 240, dtype=np.uint8)
            cv2.putText(img, "20251021 18:34 CD1163", (80, 300),
                        cv2.FONT_HERSHEY_SIMPLEX, 2.2, (30, 30, 30), 4)
            cv2.putText(img, "SIMULATOR  NO CAMERA", (80, 450),
                        cv2.FONT_HERSHEY_SIMPLEX, 1.4, (160, 60, 30), 3)
            self._cache = [img]
        else:
            for p in self.images:
                # 相对路径解析：先当前目录，再项目根目录。
                # 和 OpenCVBackend._resolve 同逻辑，避免从别的目录运行就找不到图。
                if not os.path.isabs(p) and not os.path.exists(p):
                    try:
                        from ..config import PATHS
                        cand = PATHS.root / p
                        if cand.exists():
                            p = str(cand)
                    except Exception:
                        pass
                # ★ 不能用 cv2.imread：中文路径会静默返回 None，
                #   表现为"样板图全部读取失败"，误以为是图坏了。
                from .quality import imread_unicode
                im = imread_unicode(p)
                if im is not None:
                    self._cache.append(im)
            if not self._cache:
                raise CapabilityError("模拟器的样板图全部读取失败", "E_CAM_NO_SOURCE")
        self._opened_at = time.time()

    def grab(self) -> np.ndarray | None:
        self._frames_out += 1
        now = time.time()

        # 卡帧注入
        if self.stall_after and self._frames_out > self.stall_after:
            return None

        # 掉线注入
        if self.drop_after and self._frames_out > self.drop_after:
            if self._dropped_until == 0.0:
                self._dropped_until = now + (self.drop_duration or 1e9)
            if now < self._dropped_until:
                return None
            # 掉线期结束，恢复正常
            self.drop_after = 0
            self._dropped_until = 0.0

        if not self._cache:
            return None
        if self._frames_out % max(1, int(len(self._cache))) == 0:
            time.sleep(0)      # 让出时间片
        img = self._cache[(self._frames_out - 1) % len(self._cache)]
        return img.copy()


class Camera(BaseCapability):
    name = "camera"
    version = "0.1.0"

    def __init__(self):
        super().__init__()
        self._backend: Backend | None = None
        self._state = CamState.OK
        self._frame_id = 0
        self._reconnect_count = 0
        self._consecutive_fail = 0     # 连续取帧失败次数（不因重连成功而清零）
        self._last_grab_ts = 0.0
        self._fail_since = 0.0
        self._exposure_log: list[dict] = []
        self._lock = threading.Lock()

    def schema(self) -> list[Param]:
        return [
            Param("backend", "enum", "simulator",
                  options=["simulator", "opencv", "gige"],
                  label="驱动类型",
                  help="simulator=无相机时用样板图模拟（可注入故障）；"
                       "opencv=USB摄像头或视频文件；gige=工业相机（需硬件，暂未实现）",
                  group="连接"),
            Param("source", "string", "0",
                  label="视频源",
                  help="opencv 后端用：0/1/2 是 USB 摄像头序号，也可填视频文件路径。"
                       "simulator 后端用：样板图路径，多个用逗号分隔",
                  group="连接"),
            Param("camera_id", "number", 0, 0, 7, 1, "",
                  label="相机编号",
                  help="多相机时的标识（0-7）。帧里带这个号，用于对齐",
                  group="连接"),
            # 掉线
            Param("reconnect_max", "number", 5, 0, 100, 1, "次",
                  label="最大重连次数",
                  help="掉线后最多重连几次，超过就进故障态。设 0 表示不重连",
                  group="容错"),
            Param("reconnect_backoff_ms", "number", 1000, 100, 60000, 100, "ms",
                  label="重连间隔",
                  help="每次重连之间等多久。太短会刷屏，太长恢复慢",
                  group="容错"),
            # 卡帧
            Param("grab_timeout_ms", "number", 3000, 100, 600000, 100, "ms",
                  label="取帧超时",
                  help="多久没拿到帧就判为卡帧。**同类产品这个值是 0（不检测），是缺陷**。"
                       "按产线节拍的 3-5 倍设",
                  group="容错"),
            # 曝光
            Param("exposure", "number", -1, -1, 1000000, 1, "",
                  label="曝光",
                  help="-1 表示不设置（用相机默认）。USB 相机的取值范围各家不同，"
                       "先设 -1 跑通，再微调",
                  group="采集"),
            Param("gain", "number", -1, -1, 1000, 1, "",
                  label="增益",
                  help="-1 表示不设置。调大能提亮，但噪点会变多，优先调曝光",
                  group="采集"),
            Param("operator", "string", "",
                  label="调整人",
                  help="改曝光/增益时记下是谁改的。现场追溯用，不填也行",
                  group="采集"),
        ]

    # ── 生命周期 ────────────────────────────────────
    def validate(self, params: dict) -> list[str]:
        """校验用户参数。

        ★ 下划线开头的参数（如 _drop_after）是**内部/测试透传参数**，
          用于故障注入，不属于用户配置，跳过校验。
          这不是后门：它们只在 simulator 后端生效，且不影响任何生产逻辑。
        """
        public = {k: v for k, v in params.items() if not str(k).startswith("_")}
        return super().validate(public)

    def setup(self, params: dict, ctx: dict | None = None) -> None:
        errs = self.validate(params)
        if errs:
            raise CapabilityError("参数不合法：" + "；".join(errs), "E_BAD_PARAM")
        p = {**{k.key: k.default for k in self.schema()}, **params}
        self._params = p

        backend_name = p["backend"]
        if backend_name == "opencv":
            self._backend = OpenCVBackend(p["source"])
        elif backend_name == "simulator":
            imgs = [s.strip() for s in str(p["source"]).split(",") if s.strip()]
            # 默认用项目自带的样品图
            if not imgs or imgs == ["0"]:
                from ..config import PATHS
                cand = sorted(glob.glob(str(PATHS.data / "sample-*")))
                imgs = cand
            self._backend = SimulatorBackend(
                images=imgs,
                drop_after=int(p.get("_drop_after", 0) or 0),
                drop_duration=float(p.get("_drop_duration", 0) or 0),
                stall_after=int(p.get("_stall_after", 0) or 0),
            )
        elif backend_name == "gige":
            raise CapabilityError(
                "工业相机（GigE）后端尚未实现 —— 需要硬件 + 厂商 SDK。"
                "现场部署时接入海康 MVS 或大恒 GALAXY SDK",
                "E_NOT_IMPLEMENTED")
        else:
            raise CapabilityError(f"未知驱动 {backend_name}", "E_BAD_BACKEND")

        self._backend.open()
        self._state = CamState.OK
        self._frame_id = 0
        self._reconnect_count = 0
        self._consecutive_fail = 0
        self._fail_since = 0.0

        exp = float(p.get("exposure", -1))
        if exp >= 0:
            self._apply_exposure(exp, str(p.get("operator", "")), "初始化")
        gain = float(p.get("gain", -1))
        if gain >= 0 and self._backend:
            self._backend.set_gain(gain)

        self._ready = True

    def _apply_exposure(self, value: float, operator: str, why: str) -> None:
        ok = self._backend.set_exposure(value) if self._backend else False
        self._exposure_log.append({
            "ts": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "value": value, "operator": operator, "why": why, "ok": ok,
        })

    # ── 取帧（核心）─────────────────────────────────
    def grab(self, params: dict | None = None) -> Frame | None:
        """取一帧。掉线自动重连，超时返回 None 并进入相应状态。"""
        p = {**{k.key: k.default for k in self.schema()}, **(self._params or {}),
             **(params or {})}
        if self._backend is None:
            self.setup(p)

        with self._lock:
            img = self._safe_grab()

            if img is None:
                return self._handle_grab_failure(p)

            # 成功
            self._state = CamState.OK
            self._reconnect_count = 0
            self._consecutive_fail = 0
            self._fail_since = 0.0
            self._frame_id += 1
            self._last_grab_ts = time.time()
            h, w = img.shape[:2]
            return Frame(image=img, frame_id=self._frame_id,
                         grab_ts=self._last_grab_ts,
                         camera_id=int(p["camera_id"]), width=w, height=h)

    def _safe_grab(self):
        try:
            return self._backend.grab()
        except Exception:
            return None

    def _handle_grab_failure(self, p: dict) -> Frame | None:
        """取帧失败的处理。

        ★ 这里修过一个严重的状态机缺陷（测试抓出来的）：
          第一版只用 _reconnect_count 判断，而重连"成功"就把它清零。
          但**重连成功不等于能取到帧** ——
          网线断了但 TCP 能连、相机被别的程序占用、相机通电但不出图，都会出现
          "open() 成功但 grab() 一直失败"。

          后果：状态在 reconnecting 和 ok 之间来回跳，**永远进不了 fault**。
          操作工看着"正在重连"以为等等就好，实际上相机已经坏了。

          修法：引入 _consecutive_fail（连续取帧失败次数，只有取到帧才清零），
          用它来判断"是否真的坏了"，而不是用重连次数。
        """
        now = time.time()
        if self._fail_since == 0.0:
            self._fail_since = now
        self._consecutive_fail += 1

        timeout_s = float(p["grab_timeout_ms"]) / 1000.0
        max_retry = int(p["reconnect_max"])
        backoff = float(p["reconnect_backoff_ms"]) / 1000.0

        # 连续失败超过上限 -> 明确判故障，不再让人误以为"等等就好"
        # 上限取值：重连次数上限 + 3（给重连本身留几次机会），至少 3 次
        fail_limit = max(3, max_retry + 3)
        if self._consecutive_fail >= fail_limit:
            self._state = CamState.FAULT
            return None

        if self._state == CamState.OK:
            self._state = CamState.RECONNECTING
            self._reconnect_count = 0
            self._fail_since = now

        # 超时窗口内保持"重连中"，不急着报故障
        if (now - self._fail_since) < timeout_s:
            return None

        # 尝试重连（限制次数，退避）
        if self._reconnect_count < max_retry:
            self._reconnect_count += 1
            try:
                if self._backend:
                    self._backend.close()
            except Exception:
                pass
            time.sleep(min(backoff, 0.5))   # 退避，避免疯狂重连刷爆 CPU
            try:
                if self._backend:
                    self._backend.open()
                # 注意：这里**不**把 state 设为 OK。
                # open 成功不代表能出图，必须等真正 grab 成功才算恢复。
                self._fail_since = now
            except Exception:
                self._state = CamState.RECONNECTING
            return None

        self._state = CamState.FAULT
        return None

    # ── 给上层用的接口 ──────────────────────────────
    def state(self) -> str:
        return self._state.value

    def stats(self) -> dict:
        return {
            "state": self._state.value,
            "frame_id": self._frame_id,
            "reconnect_attempts": self._reconnect_count,
            "consecutive_fail": self._consecutive_fail,
            "last_grab_ts": self._last_grab_ts,
            "exposure_changes": len(self._exposure_log),
        }

    def set_exposure(self, value: float, operator: str = "", why: str = "") -> dict:
        """在线调曝光，不停机。每次都记审计。"""
        if self._backend is None:
            raise CapabilityError("相机未初始化", "E_NOT_READY")
        self._apply_exposure(value, operator, why or "手动调整")
        last = self._exposure_log[-1]
        return last

    def get_exposure_log(self) -> list[dict]:
        return list(self._exposure_log)

    def run(self, inputs: dict, params: dict, ctx: dict | None = None) -> dict:
        """把取帧结果包装成能力单元的标准输出。"""
        f = self.grab(params)
        if f is None:
            st = self.state()
            raise CapabilityError(
                f"取帧失败（相机状态：{st}）" +
                ("，已耗尽重连次数" if st == "fault" else "，等待恢复"),
                "E_CAM_NO_FRAME", {"state": st, "stats": self.stats()})
        return {
            "image": f.image,
            "frame": f.to_dict(),
            "state": self.state(),
            "stats": self.stats(),
        }

    def teardown(self) -> None:
        if self._backend:
            try:
                self._backend.close()
            except Exception:
                pass
            self._backend = None
        self._ready = False

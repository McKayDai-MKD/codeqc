"""告警发送：把 AlertBox 产出的告警送到外面去。

## ★ 唯一的设计红线

**发送失败绝不能影响产线。**

网络会断、SMTP 会超时、webhook 会 500。这些都必须是"告警没发出去"
而不是"检测停了"。所以这里全部走后台队列 + 独立线程，
主流程只做一件事：往队列里塞一条，立刻返回。

## 三条通道

| 通道 | 依赖 | 说明 |
|---|---|---|
| 本地文件 | 无 | **永远可用**，断网也有记录 |
| Webhook | 网络 | 钉钉/企微/飞书群机器人，一个 URL 就够 |
| 邮件 | 网络 | SMTP，给不在现场的人 |

本地文件是底线：就算网络全断、webhook 全错，
事后还能翻日志知道"当时报过什么"。

## 为什么用队列而不是直接发

直接发的话，一次 SMTP 超时 30 秒就卡住调用方 30 秒。
如果这个调用方是产线主循环，那就是 30 秒不检测 —— 不可接受。
"""

from __future__ import annotations

import json
import queue
import smtplib
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from email.message import EmailMessage
from pathlib import Path

from .alerting import Alert, Channel, Severity, route


@dataclass
class SenderConfig:
    """发送配置。全部可选 —— 什么都不配也能用（只写本地文件）。"""

    # 本地日志（永远启用）
    log_path: str = ""
    # Webhook：钉钉/企微/飞书群机器人 URL
    webhook_url: str = ""
    webhook_type: str = "auto"      # auto / dingtalk / wecom / feishu / raw
    # 邮件
    smtp_host: str = ""
    smtp_port: int = 465
    smtp_user: str = ""
    smtp_pass: str = ""
    mail_from: str = ""
    mail_to: str = ""
    use_ssl: bool = True

    # 重试：失败后隔多久再试、最多几次
    retries: int = 2
    retry_delay: float = 5.0
    # 单次请求超时（秒）
    timeout: float = 10.0

    @property
    def has_webhook(self) -> bool:
        return bool(self.webhook_url)

    @property
    def has_email(self) -> bool:
        return bool(self.smtp_host and self.mail_to)


class AlertSender:
    """把告警发出去。全异步，主流程不受影响。"""

    def __init__(self, cfg: SenderConfig | None = None,
                 max_queue: int = 200):
        self.cfg = cfg or SenderConfig()
        # ★ 有界队列：如果外面一直发不出去（网断了），
        #   不能让内存无限堆积。满了就丢掉最旧的 —— 丢告警比撑爆内存好。
        self._q: queue.Queue = queue.Queue(maxsize=max_queue)
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        # 统计（给界面看"告警有没有真的发出去"）
        self.sent = 0
        self.failed = 0
        self.dropped = 0
        self.last_error = ""
        self._lock = threading.Lock()

    # ── 生命周期 ──────────────────────────────────────────
    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name="codeqc-alert-send")
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        t = self._thread
        if t is not None:
            t.join(timeout=3.0)
        self._thread = None

    # ── 入口：主流程只调这个 ──────────────────────────────
    def submit(self, alerts: list[Alert],
               reachable: set[Channel] | None = None) -> int:
        """投递一批告警。**立即返回**，不等待发送。

        返回成功入队的条数。
        """
        n = 0
        for a in alerts:
            try:
                self._q.put_nowait((a, reachable))
                n += 1
            except queue.Full:
                # 队列满：丢掉最旧的一条再放进去
                try:
                    self._q.get_nowait()
                except queue.Empty:
                    pass
                try:
                    self._q.put_nowait((a, reachable))
                    n += 1
                    with self._lock:
                        self.dropped += 1
                except queue.Full:
                    with self._lock:
                        self.dropped += 1
        return n

    def pending(self) -> int:
        return self._q.qsize()

    def stats(self) -> dict:
        return {
            "sent": self.sent, "failed": self.failed,
            "dropped": self.dropped, "pending": self.pending(),
            "last_error": self.last_error,
            "webhook": self.cfg.has_webhook,
            "email": self.cfg.has_email,
            "log": bool(self.cfg.log_path),
            "running": self._thread is not None and self._thread.is_alive(),
        }

    # ── 后台线程 ──────────────────────────────────────────
    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                item = self._q.get(timeout=0.5)
            except queue.Empty:
                continue
            if item is None:
                break
            a, reachable = item
            try:
                self._deliver(a, reachable)
                with self._lock:
                    self.sent += 1
            except Exception as e:
                with self._lock:
                    self.failed += 1
                    self.last_error = f"{type(e).__name__}: {e}"

    def _deliver(self, a: Alert, reachable: set[Channel] | None) -> None:
        """按 ROUTING 分发。单个通道失败不影响其它通道。"""
        chans = route(a, reachable)
        text = a.render()

        # ★ 本地文件先写：它永远可用，是最后的兜底。
        #   哪怕后面所有网络通道都失败，至少有这一份。
        if Channel.LOG in chans and self.cfg.log_path:
            self._append_log(a, text)

        if Channel.WEBHOOK in chans and self.cfg.has_webhook:
            self._post_webhook(a, text)

        if Channel.EMAIL in chans and self.cfg.has_email:
            self._send_email(a, text)

    # ── 通道实现 ──────────────────────────────────────────
    def _append_log(self, a: Alert, text: str) -> None:
        p = Path(self.cfg.log_path)
        p.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps({
            "ts": time.strftime("%Y-%m-%d %H:%M:%S"),
            "severity": a.severity.value,
            "key": a.key,
            "title": a.title,
            "detail": a.detail,
            "hint": a.hint,
            "count": a.count,
            "active": a.active,
        }, ensure_ascii=False)
        # 一行一条 JSON，便于事后 grep / 导入
        with p.open("a", encoding="utf-8") as f:
            f.write(line + "\n")

    def _webhook_payload(self, a: Alert, text: str) -> dict:
        """按群机器人的格式组装。自动识别三家。

        ★ 三家的格式真的不一样，用一个格式糊弄三家的结果是：
          钉钉不认、企微不认、飞书不认，然后大家以为"webhook 功能坏了"。
        """
        kind = self.cfg.webhook_type
        url = self.cfg.webhook_url
        if kind == "auto":
            low = url.lower()
            if "dingtalk" in low or "oapi.dingtalk" in low:
                kind = "dingtalk"
            elif "qyapi.weixin" in low:
                kind = "wecom"
            elif "feishu" in low or "larksuite" in low:
                kind = "feishu"
            else:
                kind = "raw"

        if kind == "dingtalk":
            return {"msgtype": "text",
                    "text": {"content": f"【喷码检测】{text}"}}
        if kind == "wecom":
            return {"msgtype": "text",
                    "text": {"content": f"【喷码检测】{text}"}}
        if kind == "feishu":
            return {"msg_type": "text",
                    "content": {"text": f"【喷码检测】{text}"}}
        # raw：直接把结构化内容 POST 过去，方便对接自建系统
        return {"ts": time.time(), "severity": a.severity.value,
                "key": a.key, "title": a.title, "detail": a.detail,
                "hint": a.hint, "text": text}

    def _post_webhook(self, a: Alert, text: str) -> None:
        body = json.dumps(self._webhook_payload(a, text),
                          ensure_ascii=False).encode("utf-8")
        req = urllib.request.Request(
            self.cfg.webhook_url, data=body,
            headers={"Content-Type": "application/json"}, method="POST")
        last = None
        for attempt in range(self.cfg.retries + 1):
            try:
                with urllib.request.urlopen(req,
                                            timeout=self.cfg.timeout) as r:
                    r.read(512)
                return
            except (urllib.error.URLError, OSError, TimeoutError) as e:
                last = e
                if attempt < self.cfg.retries:
                    time.sleep(self.cfg.retry_delay)
        if last is not None:
            raise last

    def _send_email(self, a: Alert, text: str) -> None:
        msg = EmailMessage()
        msg["From"] = self.cfg.mail_from or self.cfg.smtp_user
        msg["To"] = self.cfg.mail_to
        sev = "严重" if a.severity == Severity.CRITICAL else "注意"
        msg["Subject"] = f"[codeqc {sev}] {a.title}"
        body = text
        if a.detail:
            body += f"\n\n详情：{a.detail}"
        if a.hint:
            body += f"\n\n先查：{a.hint}"
        body += "\n\n—— codeqc 自动告警"
        msg.set_content(body)

        last = None
        for attempt in range(self.cfg.retries + 1):
            try:
                if self.cfg.use_ssl:
                    with smtplib.SMTP_SSL(self.cfg.smtp_host,
                                          self.cfg.smtp_port,
                                          timeout=self.cfg.timeout) as s:
                        if self.cfg.smtp_user:
                            s.login(self.cfg.smtp_user, self.cfg.smtp_pass)
                        s.send_message(msg)
                else:
                    with smtplib.SMTP(self.cfg.smtp_host,
                                      self.cfg.smtp_port,
                                      timeout=self.cfg.timeout) as s:
                        s.ehlo()
                        try:
                            s.starttls()
                            s.ehlo()
                        except smtplib.SMTPException:
                            pass      # 服务器不支持 TLS 就明文
                        if self.cfg.smtp_user:
                            s.login(self.cfg.smtp_user, self.cfg.smtp_pass)
                        s.send_message(msg)
                return
            except Exception as e:
                last = e
                if attempt < self.cfg.retries:
                    time.sleep(self.cfg.retry_delay)
        if last is not None:
            raise last

    # ── 自检 ──────────────────────────────────────────────
    def test_channels(self) -> dict:
        """发一条测试告警，看各通道通不通。

        ★ 给"配好了吗"这个问题一个确定答案。
          没有这个，现场只能等真出事才知道 webhook 配错了。
        """
        a = Alert(key="__selftest__", severity=Severity.WARNING,
                  title="通道自检", detail="这是一条测试告警，可以忽略",
                  hint="看到这条说明通道是通的",
                  first_seen=time.time(), last_seen=time.time())
        out = {"log": False, "webhook": False, "email": False}
        errs = {}
        text = a.render()
        if self.cfg.log_path:
            try:
                self._append_log(a, text)
                out["log"] = True
            except Exception as e:
                errs["log"] = f"{type(e).__name__}: {e}"
        if self.cfg.has_webhook:
            try:
                self._post_webhook(a, text)
                out["webhook"] = True
            except Exception as e:
                errs["webhook"] = f"{type(e).__name__}: {e}"
        if self.cfg.has_email:
            try:
                self._send_email(a, text)
                out["email"] = True
            except Exception as e:
                errs["email"] = f"{type(e).__name__}: {e}"
        # ★ ok 只看**已配置**的通道是否都通，不看没配的。
        #   写成 all(out.values()) 会让"配了日志+webhook且都通"报 ok=False，
        #   因为 email 没配是 False —— 那会让人以为自检失败，白折腾一轮。
        configured = []
        if self.cfg.log_path:
            configured.append("log")
        if self.cfg.has_webhook:
            configured.append("webhook")
        if self.cfg.has_email:
            configured.append("email")

        ok = bool(configured) and all(out.get(c) for c in configured)
        return {"ok": ok, "channels": out, "errors": errs,
                "configured": configured}

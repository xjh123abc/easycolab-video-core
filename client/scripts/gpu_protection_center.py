#!/usr/bin/env python3
"""EasyColab 算力卡保护中心 (Desktop Companion Utility).

Unified PySide6 control panel that lets the user:
  - See live active Colab GPUs, CU burn rate (CU/h), and remaining CU balance
  - Toggle the 20-minute anti-reclaim heartbeat daemon (and trigger a 1-click pulse)
  - Toggle the gentle 4-GPU cyclic allocator (G4 -> H100 -> A100 -> L4)
  - Click ONE red button (with safe confirmation dialog) to stop cyclic polling,
    stop heartbeat keepalive, AND execute EasyColab's full `stop_all` release so
    billing drops cleanly to 0.00 CU/h with zero forgotten overnight GPUs.
"""
from __future__ import annotations

import ctypes
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable, Dict, List

if sys.stdout is None:
    sys.stdout = open(os.devnull, "w", encoding="utf-8")
if sys.stderr is None:
    sys.stderr = open(os.devnull, "w", encoding="utf-8")

EASYCOLAB_DIR = Path(__file__).resolve().parents[1]
if str(EASYCOLAB_DIR) not in sys.path:
    sys.path.insert(0, str(EASYCOLAB_DIR))

from PySide6.QtCore import Qt, QTimer, Signal
from PySide6.QtGui import QFont, QIcon
from PySide6.QtWidgets import (
    QApplication,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from scripts import gpu_protection_ops as ops


def _apply_windows_app_id() -> None:
    if sys.platform != "win32":
        return
    try:
        ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
            "EasyColab.GPUProtectionCenter.1"
        )
    except Exception:
        pass


def _load_dark_mode_pref() -> bool:
    local_app = os.environ.get("LOCALAPPDATA", "").strip()
    if not local_app:
        return False
    p = Path(local_app) / "EasyColab" / "settings.json"
    if not p.is_file():
        return False
    try:
        return bool(json.loads(p.read_text(encoding="utf-8")).get("darkMode", False))
    except Exception:
        return False


def _build_qss(dark: bool) -> str:
    if dark:
        bg = "#12151B"
        card = "#1C2029"
        subtle = "#161921"
        border = "#2E3442"
        fg = "#F1F5F9"
        muted = "#94A3B8"
        btn_bg = "#252B37"
        btn_hover = "#313949"
        danger_box = "#2A1619"
        danger_border = "#7F1D1D"
    else:
        bg = "#F4F7FB"
        card = "#FFFFFF"
        subtle = "#F8FAFD"
        border = "#D6E0EE"
        fg = "#0F172A"
        muted = "#64748B"
        btn_bg = "#EFF4FA"
        btn_hover = "#E2EBF6"
        danger_box = "#FFF5F5"
        danger_border = "#FECACA"

    return f"""
    QWidget#RootWindow {{
        background-color: {bg};
        color: {fg};
    }}
    QFrame#Card {{
        background-color: {card};
        border: 1px solid {border};
        border-radius: 12px;
    }}
    QFrame#SubtlePanel {{
        background-color: {subtle};
        border: 1px solid {border};
        border-radius: 9px;
    }}
    QFrame#DangerCard {{
        background-color: {danger_box};
        border: 1.5px solid {danger_border};
        border-radius: 12px;
    }}
    QLabel {{
        color: {fg};
        background: transparent;
    }}
    QLabel#Muted {{
        color: {muted};
    }}
    QPushButton {{
        background-color: {btn_bg};
        color: {fg};
        border: 1px solid {border};
        border-radius: 8px;
        padding: 7px 14px;
        font-weight: 600;
    }}
    QPushButton:hover {{
        background-color: {btn_hover};
    }}
    QPushButton:disabled {{
        opacity: 0.55;
        color: {muted};
    }}
    QPushButton#PrimaryBtn {{
        background-color: #2563EB;
        color: #FFFFFF;
        border: none;
    }}
    QPushButton#PrimaryBtn:hover {{
        background-color: #1D4ED8;
    }}
    QPushButton#SuccessBtn {{
        background-color: #059669;
        color: #FFFFFF;
        border: none;
    }}
    QPushButton#SuccessBtn:hover {{
        background-color: #047857;
    }}
    QPushButton#DangerHeroBtn {{
        background-color: #DC2626;
        color: #FFFFFF;
        border: none;
        border-radius: 10px;
        padding: 12px 18px;
        font-size: 14px;
        font-weight: 700;
    }}
    QPushButton#DangerHeroBtn:hover {{
        background-color: #B91C1C;
    }}
    QPushButton#DangerHeroBtn:disabled {{
        background-color: #9CA3AF;
        color: #F8FAFC;
    }}
    QPlainTextEdit {{
        background-color: {subtle};
        color: {fg};
        border: 1px solid {border};
        border-radius: 8px;
        padding: 6px;
        font-family: Consolas, "Microsoft YaHei UI", monospace;
        font-size: 11.5px;
    }}
    """


class StatusBadge(QLabel):
    def __init__(self, text: str = "检测中...") -> None:
        super().__init__(text)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.set_tone("neutral", text)

    def set_tone(self, tone: str, text: str) -> None:
        self.setText(text)
        styles = {
            "ok": ("#047857", "rgba(16,185,129,0.16)"),
            "warn": ("#B45309", "rgba(245,158,11,0.18)"),
            "danger": ("#B91C1C", "rgba(239,68,68,0.16)"),
            "blue": ("#1D4ED8", "rgba(59,130,246,0.16)"),
            "neutral": ("#64748B", "rgba(148,163,184,0.18)"),
        }
        fg, bg = styles.get(tone, styles["neutral"])
        self.setStyleSheet(
            f"QLabel {{ color: {fg}; background-color: {bg}; border-radius: 10px; "
            f"padding: 3px 10px; font-size: 11.5px; font-weight: 700; }}"
        )


class GPUProtectionCenterWindow(QWidget):
    status_ready = Signal(dict)
    action_done = Signal(str, dict)

    def __init__(self) -> None:
        super().__init__()
        self.setObjectName("RootWindow")
        self.setWindowTitle("EasyColab 算力卡保护中心")
        self.setMinimumSize(640, 660)
        self.resize(680, 720)

        self._dark = _load_dark_mode_pref()
        self._busy = False
        self._refresh_inflight = False
        self._last_status: Dict[str, Any] = {}

        self._load_app_icon()
        self.setStyleSheet(_build_qss(self._dark))
        self._build_ui()

        self.status_ready.connect(self._apply_status)
        self.action_done.connect(self._on_action_done)

        self._auto_timer = QTimer(self)
        self._auto_timer.setInterval(15000)
        self._auto_timer.timeout.connect(lambda: self.refresh_status(silent=True))
        self._auto_timer.start()

        self.append_log("算力卡保护中心已就绪，正在同步云端显卡与本地守护状态...")
        self.refresh_status(silent=False)

    def _load_app_icon(self) -> None:
        ico = EASYCOLAB_DIR / "windows_app" / "assets" / "AppIcon.ico"
        if ico.is_file():
            self.setWindowIcon(QIcon(str(ico)))

    def _build_ui(self) -> None:
        root = QVBoxLayout(self)
        root.setContentsMargins(16, 14, 16, 14)
        root.setSpacing(12)

        # ── Header ──
        hdr = QHBoxLayout()
        title_col = QVBoxLayout()
        title_col.setSpacing(2)
        t_lbl = QLabel("EasyColab 算力卡保护中心")
        t_lbl.setStyleSheet("font-size: 18px; font-weight: 700;")
        sub_lbl = QLabel("统一查看在线显卡、开关 20 分钟保活与循环申请，不想用时一键彻底断卡归零")
        sub_lbl.setObjectName("Muted")
        sub_lbl.setStyleSheet("font-size: 12px;")
        title_col.addWidget(t_lbl)
        title_col.addWidget(sub_lbl)
        hdr.addLayout(title_col, 1)

        self.account_badge = StatusBadge("核验中")
        hdr.addWidget(self.account_badge)

        self.refresh_btn = QPushButton("立即刷新")
        self.refresh_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.refresh_btn.clicked.connect(lambda: self.refresh_status(silent=False))
        hdr.addWidget(self.refresh_btn)
        root.addLayout(hdr)

        # ── Card 1: Cloud GPU & CU Overview ──
        c1 = QFrame()
        c1.setObjectName("Card")
        c1_lay = QVBoxLayout(c1)
        c1_lay.setContentsMargins(14, 12, 14, 12)
        c1_lay.setSpacing(10)

        c1_top = QHBoxLayout()
        c1_title = QLabel("云端算力实况（Google Colab 实时账本）")
        c1_title.setStyleSheet("font-size: 13.5px; font-weight: 700;")
        self.updated_lbl = QLabel("")
        self.updated_lbl.setObjectName("Muted")
        self.updated_lbl.setStyleSheet("font-size: 11px;")
        c1_top.addWidget(c1_title)
        c1_top.addStretch(1)
        c1_top.addWidget(self.updated_lbl)
        c1_lay.addLayout(c1_top)

        metrics = QFrame()
        metrics.setObjectName("SubtlePanel")
        mg = QGridLayout(metrics)
        mg.setContentsMargins(12, 10, 12, 10)
        mg.setHorizontalSpacing(14)

        for col, caption in enumerate(["当前在线显卡", "实时扣费速率", "账号剩余额度"]):
            cap = QLabel(caption)
            cap.setObjectName("Muted")
            cap.setStyleSheet("font-size: 11.5px;")
            mg.addWidget(cap, 0, col)

        self.gpu_cnt_val = QLabel("-- 张")
        self.gpu_cnt_val.setStyleSheet("font-size: 17px; font-weight: 700;")
        self.burn_val = QLabel("-- CU/小时")
        self.burn_val.setStyleSheet("font-size: 17px; font-weight: 700;")
        self.balance_val = QLabel("-- CU")
        self.balance_val.setStyleSheet("font-size: 17px; font-weight: 700;")
        mg.addWidget(self.gpu_cnt_val, 1, 0)
        mg.addWidget(self.burn_val, 1, 1)
        mg.addWidget(self.balance_val, 1, 2)
        c1_lay.addWidget(metrics)

        self.gpu_list_lbl = QLabel("正在读取在线显卡列表...")
        self.gpu_list_lbl.setWordWrap(True)
        self.gpu_list_lbl.setStyleSheet(
            "font-family: Consolas, 'Microsoft YaHei UI', monospace; font-size: 12px; line-height: 1.45;"
        )
        c1_lay.addWidget(self.gpu_list_lbl)
        root.addWidget(c1)

        # ── Card 2: Heartbeat & Cyclic Polling Controls ──
        c2 = QFrame()
        c2.setObjectName("Card")
        c2_lay = QVBoxLayout(c2)
        c2_lay.setContentsMargins(14, 12, 14, 12)
        c2_lay.setSpacing(10)

        c2_title = QLabel("后台守护开关（保活 & 自动补卡）")
        c2_title.setStyleSheet("font-size: 13.5px; font-weight: 700;")
        c2_lay.addWidget(c2_title)

        # Row A: Heartbeat Daemon
        hb_box = QFrame()
        hb_box.setObjectName("SubtlePanel")
        hb_row = QHBoxLayout(hb_box)
        hb_row.setContentsMargins(12, 9, 12, 9)
        hb_row.setSpacing(8)

        hb_info = QVBoxLayout()
        hb_info.setSpacing(2)
        hb_t = QLabel("20 分钟防回收心跳保活")
        hb_t.setStyleSheet("font-size: 13px; font-weight: 700;")
        self.hb_sub = QLabel("上次心跳：检测中...")
        self.hb_sub.setObjectName("Muted")
        self.hb_sub.setStyleSheet("font-size: 11.5px;")
        hb_info.addWidget(hb_t)
        hb_info.addWidget(self.hb_sub)
        hb_row.addLayout(hb_info, 1)

        self.hb_badge = StatusBadge("检测中")
        hb_row.addWidget(self.hb_badge)

        self.pulse_now_btn = QPushButton("立即心跳")
        self.pulse_now_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pulse_now_btn.clicked.connect(self._on_pulse_once)
        hb_row.addWidget(self.pulse_now_btn)

        self.hb_toggle_btn = QPushButton("开启保活")
        self.hb_toggle_btn.setObjectName("SuccessBtn")
        self.hb_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.hb_toggle_btn.clicked.connect(self._on_toggle_heartbeat)
        hb_row.addWidget(self.hb_toggle_btn)
        c2_lay.addWidget(hb_box)

        # Row B: Cyclic 4-GPU Allocator
        pl_box = QFrame()
        pl_box.setObjectName("SubtlePanel")
        pl_row = QHBoxLayout(pl_box)
        pl_row.setContentsMargins(12, 9, 12, 9)
        pl_row.setSpacing(8)

        pl_info = QVBoxLayout()
        pl_info.setSpacing(2)
        pl_t = QLabel("一键循环申请 4 张算力卡（G4 → H100 → A100 → L4）")
        pl_t.setStyleSheet("font-size: 13px; font-weight: 700;")
        self.pl_sub = QLabel("防风控随机冷却，满 4 张自动停止")
        self.pl_sub.setObjectName("Muted")
        self.pl_sub.setStyleSheet("font-size: 11.5px;")
        pl_info.addWidget(pl_t)
        pl_info.addWidget(self.pl_sub)
        pl_row.addLayout(pl_info, 1)

        self.pl_badge = StatusBadge("检测中")
        pl_row.addWidget(self.pl_badge)

        self.pl_toggle_btn = QPushButton("开始循环申请")
        self.pl_toggle_btn.setObjectName("PrimaryBtn")
        self.pl_toggle_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.pl_toggle_btn.clicked.connect(self._on_toggle_poll)
        pl_row.addWidget(self.pl_toggle_btn)
        c2_lay.addWidget(pl_box)
        root.addWidget(c2)

        # ── Card 3: One-Click Release All (Stop Burning CU) ──
        c3 = QFrame()
        c3.setObjectName("DangerCard")
        c3_lay = QVBoxLayout(c3)
        c3_lay.setContentsMargins(14, 12, 14, 12)
        c3_lay.setSpacing(8)

        c3_title = QLabel("不想用了？一键全部断开（等同于 EasyColab「释放全部实例」）")
        c3_title.setStyleSheet("font-size: 13.5px; font-weight: 700; color: #DC2626;")
        c3_desc = QLabel(
            "点击下方红色按钮并确认后，将自动完成全部 4 步止损，确保不再浪费一分算力：\n"
            "① 停止后台循环申请（防止边关边新开卡）   ② 停止 20 分钟心跳保活（不再续命）\n"
            "③ 销毁账号下全部云端 Colab GPU 实例        ④ 回查云端账本确认在线 0 张、扣费 0.00 CU/小时"
        )
        c3_desc.setWordWrap(True)
        c3_desc.setStyleSheet("font-size: 11.8px; line-height: 1.45;")

        self.release_all_btn = QPushButton("一键释放全部实例并停止保活")
        self.release_all_btn.setObjectName("DangerHeroBtn")
        self.release_all_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        self.release_all_btn.clicked.connect(self._on_release_all_clicked)

        c3_lay.addWidget(c3_title)
        c3_lay.addWidget(c3_desc)
        c3_lay.addWidget(self.release_all_btn)
        root.addWidget(c3)

        # ── Live Action Log & Quick Links ──
        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setMinimumHeight(110)
        root.addWidget(self.log_view, 1)

        foot = QHBoxLayout()
        foot.setSpacing(8)
        open_ec_btn = QPushButton("打开 EasyColab 客户端")
        open_ec_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        open_ec_btn.clicked.connect(self._open_easycolab)
        open_log_btn = QPushButton("打开调度日志目录")
        open_log_btn.setCursor(Qt.CursorShape.PointingHandCursor)
        open_log_btn.clicked.connect(self._open_log_dir)
        foot.addWidget(open_ec_btn)
        foot.addWidget(open_log_btn)
        foot.addStretch(1)
        hint_lbl = QLabel("关闭本窗口不会中断已开启的后台保活或循环申请")
        hint_lbl.setObjectName("Muted")
        hint_lbl.setStyleSheet("font-size: 11px;")
        foot.addWidget(hint_lbl)
        root.addLayout(foot)

    def append_log(self, msg: str) -> None:
        ts = time.strftime("%H:%M:%S")
        self.log_view.appendPlainText(f"[{ts}] {msg}")

    def _set_controls_enabled(self, enabled: bool) -> None:
        for btn in (
            self.refresh_btn,
            self.pulse_now_btn,
            self.hb_toggle_btn,
            self.pl_toggle_btn,
            self.release_all_btn,
        ):
            btn.setEnabled(enabled)

    def refresh_status(self, silent: bool = False) -> None:
        if self._refresh_inflight or self._busy:
            return
        self._refresh_inflight = True
        if not silent:
            self.refresh_btn.setEnabled(False)
            self.refresh_btn.setText("刷新中...")

        def worker() -> None:
            try:
                st = ops.get_protection_status(include_cloud=True)
            except Exception as e:
                st = {"ok": False, "cloud_error": str(e)}
            self.status_ready.emit(st)

        threading.Thread(target=worker, daemon=True).start()

    def _apply_status(self, st: Dict[str, Any]) -> None:
        self._refresh_inflight = False
        if not self._busy:
            self.refresh_btn.setEnabled(True)
            self.refresh_btn.setText("立即刷新")

        self._last_status = st
        self.updated_lbl.setText(f"更新时间：{st.get('queried_at', '')}")

        if st.get("cloud_error"):
            self.account_badge.set_tone("warn", "云端查询异常")
            self.gpu_list_lbl.setText(f"云端查询失败：{st['cloud_error']}")
        elif not st.get("logged_in"):
            self.account_badge.set_tone("warn", "未登录 Colab")
            self.gpu_cnt_val.setText("-- 张")
            self.burn_val.setText("-- CU/小时")
            self.balance_val.setText("-- CU")
            self.gpu_list_lbl.setText("当前未检测到 Google Colab 登录态，请先在 EasyColab 绑定账号。")
        else:
            email_m = st.get("email_masked") or "已登录"
            self.account_badge.set_tone("ok", f"已连接 {email_m}")
            gpus: List[Dict[str, Any]] = list(st.get("gpus") or [])
            cnt = int(st.get("active_assignments") or len(gpus))
            burn = float(st.get("burn_rate_hourly") or 0.0)
            bal = st.get("paid_balance")

            self.gpu_cnt_val.setText(f"{cnt} 张")
            self.gpu_cnt_val.setStyleSheet(
                f"font-size: 17px; font-weight: 700; color: {'#D97706' if cnt > 0 else '#059669'};"
            )
            self.burn_val.setText(f"{burn:.2f} CU/小时")
            self.burn_val.setStyleSheet(
                f"font-size: 17px; font-weight: 700; color: {'#DC2626' if burn > 0 else '#059669'};"
            )
            self.balance_val.setText(f"{bal:.2f} CU" if isinstance(bal, (int, float)) else "-- CU")

            if gpus:
                lines = [
                    f"  [{idx}] {g['accelerator']:<5} | 节点 {g['endpoint']} | 规格 {g.get('shape', 'STANDARD')}"
                    for idx, g in enumerate(gpus, 1)
                ]
                self.gpu_list_lbl.setText("\n".join(lines))
            else:
                self.gpu_list_lbl.setText("当前无运行中的云端显卡，计费速率为 0.00 CU/小时，安心省额度。")

        # Heartbeat UI
        hb_on = bool(st.get("heartbeat_running"))
        last_pulse = st.get("last_pulse_at") or "暂无记录"
        if hb_on:
            pid = (st.get("heartbeat_pids") or ["?"])[0]
            self.hb_badge.set_tone("ok", f"运行中 (PID {pid})")
            self.hb_sub.setText(f"每 18~20 分钟自动保活全部在线卡 ｜ 上次心跳：{last_pulse}")
            self.hb_toggle_btn.setText("关闭保活")
            self.hb_toggle_btn.setObjectName("")
        else:
            self.hb_badge.set_tone("neutral", "已停止")
            self.hb_sub.setText(f"未开启自动保活（闲置约 90 分钟将被 Google 自动回收）｜ 上次心跳：{last_pulse}")
            self.hb_toggle_btn.setText("开启保活")
            self.hb_toggle_btn.setObjectName("SuccessBtn")
        self.hb_toggle_btn.style().unpolish(self.hb_toggle_btn)
        self.hb_toggle_btn.style().polish(self.hb_toggle_btn)

        # Polling UI
        pl_on = bool(st.get("poll_running"))
        pm = st.get("poll_meta") or {}
        notes = pm.get("recent_notes") or []
        last_note = notes[-1] if notes else ""
        if pl_on:
            pid = (st.get("poll_pids") or ["?"])[0]
            rnd = pm.get("round") or 1
            tgt = pm.get("target_total") or 4
            self.pl_badge.set_tone("blue", f"第 {rnd} 轮申请中 (PID {pid})")
            self.pl_sub.setText(f"目标 {tgt} 张 ｜ 最近记录：{last_note or '探测中...'}")
            self.pl_toggle_btn.setText("停止循环申请")
            self.pl_toggle_btn.setObjectName("")
        else:
            self.pl_badge.set_tone("neutral", "未运行")
            extra = f" ｜ 上次记录：{last_note}" if last_note else ""
            self.pl_sub.setText(f"温和防风控按序补卡至 4 张自动停止{extra}")
            self.pl_toggle_btn.setText("开始循环申请")
            self.pl_toggle_btn.setObjectName("PrimaryBtn")
        self.pl_toggle_btn.style().unpolish(self.pl_toggle_btn)
        self.pl_toggle_btn.style().polish(self.pl_toggle_btn)

        # Update red hero button label with live card count
        cnt_now = int(st.get("active_assignments") or len(st.get("gpus") or []))
        if cnt_now > 0:
            self.release_all_btn.setText(
                f"一键释放全部实例并停止保活（当前 {cnt_now} 张在线）"
            )
        else:
            self.release_all_btn.setText("一键释放全部实例并停止保活")

    def _run_bg_action(self, action_name: str, fn: Callable[[], Dict[str, Any]]) -> None:
        if self._busy:
            return
        self._busy = True
        self._set_controls_enabled(False)

        def worker() -> None:
            try:
                res = fn()
            except Exception as e:
                res = {"ok": False, "error": str(e)}
            self.action_done.emit(action_name, res)

        threading.Thread(target=worker, daemon=True).start()

    def _on_action_done(self, action_name: str, res: Dict[str, Any]) -> None:
        self._busy = False
        self._set_controls_enabled(True)

        if action_name == "release_all":
            msg = str(res.get("message") or res.get("error") or "释放操作已结束")
            self.append_log(msg)
            if res.get("ok"):
                QMessageBox.information(self, "已全部释放并停止计费", msg)
            else:
                QMessageBox.warning(self, "释放结果提示", msg)
        elif action_name == "pulse_once":
            if res.get("ok"):
                lines = res.get("lines") or []
                self.append_log("手动心跳完成：" + (" | ".join(lines[-3:]) if lines else "OK"))
            else:
                self.append_log(f"手动心跳异常：{res.get('error', '未知错误')}")
        else:
            msg = str(res.get("message") or res.get("error") or f"{action_name} 完成")
            self.append_log(msg)
            if not res.get("ok"):
                QMessageBox.warning(self, "操作未完成", msg)

        self.refresh_status(silent=False)

    def _on_toggle_heartbeat(self) -> None:
        if self._last_status.get("heartbeat_running"):
            self.append_log("正在停止 20 分钟心跳保活守护...")
            self._run_bg_action("stop_hb", ops.stop_heartbeat_daemon)
        else:
            self.append_log("正在开启 20 分钟心跳保活守护...")
            self._run_bg_action("start_hb", ops.start_heartbeat_daemon)

    def _on_pulse_once(self) -> None:
        self.append_log("正在对当前全部在线显卡执行一次即时安全心跳...")
        self._run_bg_action("pulse_once", ops.run_keepalive_once)

    def _on_toggle_poll(self) -> None:
        if self._last_status.get("poll_running"):
            self.append_log("正在停止后台循环申请进程...")
            self._run_bg_action("stop_poll", ops.stop_poll_allocator)
        else:
            self.append_log("正在启动温和防风控循环申请（目标 4 张卡）...")
            self._run_bg_action("start_poll", lambda: ops.start_poll_allocator(target=4))

    def _on_release_all_clicked(self) -> None:
        gpus = list(self._last_status.get("gpus") or [])
        cnt = int(self._last_status.get("active_assignments") or len(gpus))
        burn = float(self._last_status.get("burn_rate_hourly") or 0.0)
        if gpus:
            gpu_summary = "\n".join(
                f"  • {g['accelerator']} ({g['endpoint'][-10:]})" for g in gpus
            )
            detail = f"当前在线 {cnt} 张显卡（扣费 {burn:.2f} CU/小时）：\n{gpu_summary}\n\n"
        else:
            detail = "当前云端暂无已知在线卡（仍会核验并清空任何残留实例）。\n\n"

        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("确认释放全部算力卡？")
        box.setText(
            f"{detail}"
            "确认后将立即执行：\n"
            "1. 停止后台循环申请进程\n"
            "2. 停止 20 分钟心跳保活守护\n"
            "3. 等同于 EasyColab「释放全部实例」，销毁账号下所有云端 GPU\n"
            "4. 复查云端账本确认计费归 0.00 CU/小时\n\n"
            "未保存到云盘的临时显存/内存状态将丢失，确定要全部断开吗？"
        )
        btn_yes = box.addButton("确认全部释放", QMessageBox.ButtonRole.DestructiveRole)
        btn_cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(btn_cancel)
        box.exec()

        if box.clickedButton() is not btn_yes:
            self.append_log("已取消释放操作，所有在线显卡保持不变。")
            return

        self.append_log("用户已确认！正在依次停止循环申请、停止心跳保活并释放全部云端实例...")
        self._run_bg_action("release_all", lambda: ops.release_all_and_stop_protection(dry_run=False))

    def _open_easycolab(self) -> None:
        target = EASYCOLAB_DIR / "windows_app" / "easycolab_win.py"
        pyw = ops._resolve_venv_python(prefer_pythonw=True)
        try:
            subprocess.Popen(
                [str(pyw), str(target)],
                cwd=str(EASYCOLAB_DIR),
                creationflags=ops.WIN_DETACHED,
                close_fds=True,
            )
            self.append_log("正在打开 EasyColab 桌面客户端...")
        except Exception as e:
            self.append_log(f"打开 EasyColab 失败：{e}")

    def _open_log_dir(self) -> None:
        try:
            ops.OUT_DIR.mkdir(parents=True, exist_ok=True)
            os.startfile(str(ops.OUT_DIR))
        except Exception as e:
            self.append_log(f"打开目录失败：{e}")


def main() -> int:
    _apply_windows_app_id()
    app = QApplication(sys.argv)
    app.setApplicationName("EasyColab 算力卡保护中心")
    app.setFont(QFont("Microsoft YaHei UI", 10))
    win = GPUProtectionCenterWindow()
    win.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())

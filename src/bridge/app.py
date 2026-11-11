import argparse
import base64
import binascii
import copy
import hashlib
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import math
from pathlib import Path
import sys
import threading
import time
import webbrowser
from urllib.parse import parse_qs, urlsplit

from bridge.device_support.display import Display
from bridge.device_support.protocol import valid_reset, valid_reset_key
from .live_renderer import LiveRenderer
from .serial_link import SerialLink, list_ports
from .cities import city_catalog, city_location
from .reset_feed import ResetFeed, confirmation_key, device_event, INTERVAL as RESET_INTERVAL
from .sources import (LogObserver, chinese_city_name, geocode_city, locate_city, normalize_limits, read_app_server,
                      weather_fetch, quota_error_message, weather_error_message)

if getattr(sys, "frozen", False):
    ROOT = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
    CANMV_PREVIEW = ROOT / "CanMV_Preview.py"
    K210_PROGRAM = CANMV_PREVIEW
else:
    ROOT = Path(__file__).resolve().parents[2]
    CANMV_PREVIEW = ROOT / "K210" / "CanMV_Preview.py"
    K210_PROGRAM = ROOT / "K210" / "main.py"

WEATHER_HITBOX = (226, 0, 94, 82)
BACK_HITBOX = (0, 0, 72, 56)
INFO_HITBOX = (266, 0, 54, 52)
CODEX_HITBOX = (12, 57, 296, 38)
CLOCK_SETTINGS_HITBOX = (268, 0, 52, 48)
FLIP_HITBOX = (12, 99, 296, 38)
BLUETOOTH_HITBOX = (12, 141, 296, 38)
BRIGHTNESS_DOWN_HITBOX = (214, 184, 44, 46)
BRIGHTNESS_UP_HITBOX = (262, 184, 46, 46)
RESET_HITBOX = (216, 156, 100, 84)
PREVIEW_IDLE_SECONDS = 60


def point_in_rect(x, y, rect):
    left, top, width, height = rect
    return left <= x < left + width and top <= y < top + height


class Canvas:
    def __init__(self):
        self.ops = []

    def draw_rectangle(self, x, y, w, h, color, fill=False):
        self.ops.append(["rect", x, y, w, h, color, fill])

    def draw_line(self, x, y, x2, y2, color, thickness=1):
        self.ops.append(["line", x, y, x2, y2, color, thickness])

    def draw_circle(self, x, y, r, color, fill=False):
        self.ops.append(["circle", x, y, r, color, fill])


class Bridge:
    def __init__(self, config, config_path=None):
        self.config = config
        self.config_path = Path(config_path) if config_path else ROOT / "config.local.json"
        self.on_menu_bar_visibility_changed = None
        self.get_launch_at_login = None
        self.set_launch_at_login = None
        self.on_quit = None
        self.quit_requested = threading.Event()
        self.stop = threading.Event()
        self.lock = threading.Lock()
        self.tick_lock = threading.Lock()
        self.reconfigure_lock = threading.Lock()
        self.serial_connection_lock = threading.Lock()
        self.program_update_lock = threading.Lock()
        self.update_active = threading.Event()
        self.sync_lock = threading.Lock()
        self.quota_refresh_lock = threading.Lock()
        self.weather_refresh_lock = threading.Lock()
        self.reset_refresh_lock = threading.Lock()
        self.quota_wake = threading.Event()
        self.touch_sync_busy = False
        self.weather_wake = threading.Event()
        self.reset_wake = threading.Event()
        self.reset_feed = ResetFeed()
        self.observer = LogObserver(config["codex_home"], config["limit_id"])
        self.link = SerialLink(config["serial_port"], config["baudrate"])
        self.renderer = LiveRenderer(CANMV_PREVIEW)
        self.remote_quota = None
        self.remote_at = 0
        self.remote_error = None
        self.weather = {"temp": None, "condition": "未知", "at": 0}
        self.weather_error = None
        self.device_settings_error = None
        self.program_update = {"status": "idle", "progress": 0,
                               "message": "尚未更新"}
        self.demo_started_at = int(time.time())
        self.seq = 0
        self.snapshot = {}
        self.preview_key = None
        self.preview_frame = []
        self.preview_version = None
        self.preview_read_at = 0
        self.reset_preview = {"mode": "live", "event": None}
        self.last_sync = None
        self.threads = []
        self.tick(send=False, poll=False)

    def background(self, fn):
        with self.lock:
            if self.stop.is_set():
                return
            t = threading.Thread(target=fn, daemon=True)
            self.threads = [worker for worker in self.threads if worker.is_alive()]
            self.threads.append(t)
            t.start()

    def start(self):
        self.background(self.loop)
        self.background(self.quota_loop)
        self.background(self.weather_loop)
        self.background(self.reset_loop)

    def loop(self):
        next_refresh = 0
        while not self.stop.is_set():
            with self.tick_lock:
                changed = self.link.poll()
                requested = self.link.sync_requested
                self.link.sync_requested = False
            if requested and not self.touch_sync_busy:
                self.touch_sync_busy = True
                self.background(self.sync_from_touch)
            if not self.update_active.is_set():
                self.apply_device_settings()
            now = time.monotonic()
            if changed or now >= next_refresh:
                # Polling local data/refreshing the preview does not imply a write.
                self.tick()
                if not self.update_active.is_set():
                    self.apply_device_settings()
                next_refresh = now + 0.5
            self.stop.wait(0.1)

    def sync_from_touch(self):
        try:
            self.sync_now()
        except Exception as exc:
            with self.lock:
                self.last_sync = {"at": time.time(), "ok": False,
                                  "results": {"device": {"status": "failed", "message": str(exc)}}}
        finally:
            self.touch_sync_busy = False

    def quota_loop(self):
        while not self.stop.is_set():
            with self.lock:
                c = copy.deepcopy(self.config)
            active = c["source"] in ("app-server", "hybrid")
            if active:
                self.refresh_quota(c)
            self.quota_wake.wait(c["quota_poll_seconds"] if active else 3600)
            self.quota_wake.clear()

    def refresh_quota(self, config=None):
        if self.update_active.is_set():
            return None
        with self.quota_refresh_lock:
            if self.update_active.is_set():
                return None
            return self._refresh_quota(config)

    def _refresh_quota(self, config=None):
        """Query the Codex service once; keep the last good value on failure."""
        with self.lock:
            c = copy.deepcopy(self.config) if config is None else config
        if c["source"] not in ("app-server", "hybrid"):
            return None
        key = (c["source"], c["codex_bin"], c["codex_home"], c["limit_id"])
        try:
            raw = read_app_server(c["codex_bin"], c["codex_home"])
            quota = normalize_limits(raw, c["limit_id"])
            if quota is None:
                raise ValueError("No matching 5h/7d bucket")
        except Exception as exc:
            message = quota_error_message(exc)
            with self.lock:
                current = self.config
                if (current["source"], current["codex_bin"], current["codex_home"],
                        current["limit_id"]) == key:
                    self.remote_error = message
            return message
        with self.lock:
            current = self.config
            if (current["source"], current["codex_bin"], current["codex_home"],
                    current["limit_id"]) == key:
                self.remote_quota, self.remote_at = quota, time.time()
                self.remote_error = None
        return None

    def reset_loop(self):
        while not self.stop.is_set():
            self.refresh_reset()
            self.reset_wake.wait(RESET_INTERVAL)
            self.reset_wake.clear()

    def refresh_reset(self, config=None, force=False):
        if self.update_active.is_set():
            return None
        with self.reset_refresh_lock:
            if self.update_active.is_set():
                return None
            with self.lock:
                c = self.config if config is None else config
                active = c.get("reset_news_enabled", True) and c["source"] != "demo"
            if active:
                return self.reset_feed.refresh(force=force)
        return None

    def weather_loop(self):
        while not self.stop.is_set():
            with self.lock:
                c = copy.deepcopy(self.config)
            active = c["source"] != "demo"
            error = None
            if active:
                error = self.refresh_weather(c)
            delay = min(60, c["weather"]["poll_seconds"]) if error else (
                c["weather"]["poll_seconds"] if active else 3600)
            self.weather_wake.wait(delay)
            self.weather_wake.clear()

    def refresh_weather(self, config=None):
        if self.update_active.is_set():
            return None
        with self.weather_refresh_lock:
            if self.update_active.is_set():
                return None
            return self._refresh_weather(config)

    def _refresh_weather(self, config=None):
        """Fetch the current weather once; keep the last good value on failure."""
        with self.lock:
            c = copy.deepcopy(self.config) if config is None else config
        if c["source"] == "demo":
            return None
        stage = "天气查询"
        try:
            effective = dict(c["weather"])
            if effective.get("auto_location", False):
                stage = "自动定位"
                effective.update(locate_city())
            elif not chinese_city_name(effective["city"]):
                stage = "城市查询"
                effective.update(geocode_city(effective["city"]))
            stage = "天气查询"
            weather = weather_fetch(effective)
            weather["city"] = effective["city"]
        except Exception as exc:
            message = weather_error_message(exc, stage)
            with self.lock:
                if self.config["weather"] == c["weather"] and self.config["source"] == c["source"]:
                    self.weather_error = message
            return message
        with self.lock:
            if self.config["weather"] == c["weather"] and self.config["source"] == c["source"]:
                self.weather = weather
                self.weather_error = None
        return None

    def refresh_location(self):
        """Refresh IP location and weather, then publish the updated display."""
        with self.reconfigure_lock:
            with self.lock:
                c = copy.deepcopy(self.config)
            if not c["weather"].get("auto_location", False):
                raise ValueError("请先启用并保存自动获取位置")
            if c["source"] == "demo":
                raise ValueError("请切换到实时数据来源后刷新位置")
            error = self.refresh_weather(c)
            self.tick(send=True, poll=False)
            if error:
                raise RuntimeError(error)
        return self.read(include_frame=False)

    def sync_now(self):
        """Force one full refresh: logs, quota, weather, device time, then redraw."""
        if self.update_active.is_set():
            raise RuntimeError("正在更新 K210，其他通讯已暂停")
        if not self.sync_lock.acquire(blocking=False):
            raise RuntimeError("正在同步，请等待本次同步完成")
        try:
            with self.reconfigure_lock:
                with self.lock:
                    c = copy.deepcopy(self.config)
                demo = c["source"] == "demo"
                results = {}
                quota_error = None if demo else self.refresh_quota(c)
                weather_error = None if demo else self.refresh_weather(c)
                reset_error = None if demo else self.refresh_reset(c, force=True)
                results["quota"] = {"status": "skipped" if c["source"] not in ("hybrid", "app-server")
                                    else "failed" if quota_error else "ok",
                                    "message": quota_error or ("演示数据" if demo else
                                        "使用本地日志" if c["source"] == "logs" else "额度已更新")}
                results["weather"] = {"status": "skipped" if demo
                                      else "failed" if weather_error else "ok",
                                      "message": weather_error or ("未启用实时天气" if demo
                                                                  else "天气已更新")}
                results["reset"] = {"status": "skipped" if demo or not c.get("reset_news_enabled", True)
                                    else "failed" if reset_error else "ok",
                                    "message": reset_error or ("演示消息" if demo else
                                        "重置消息已检查" if c.get("reset_news_enabled", True) else "重置消息已关闭")}
                with self.tick_lock:
                    self.observer.next_scan = 0
                    self.link.request_time_sync()
                    sync_started = time.time()
                    self._tick(send=True, poll=not demo)
                results["logs"] = {"status": "skipped" if demo else "failed" if self.observer.error else "ok",
                                   "message": "演示数据" if demo else self.observer.error or "日志已刷新"}
                deadline = time.monotonic() + 2
                while c["serial_port"] and time.monotonic() < deadline:
                    with self.tick_lock:
                        self.link.poll()
                        info = self.link.info()
                    if (info.get("time_sync_at") or 0) >= sync_started or info.get("error"):
                        break
                    self.stop.wait(0.05)
                with self.tick_lock:
                    info = self.link.info()
                    confirmed = (info.get("time_sync_at") or 0) >= sync_started
                    results["clock"] = {"status": "skipped" if not c["serial_port"] else "ok" if confirmed else "failed",
                                        "message": "仅网页预览" if not c["serial_port"] else
                                            "设备已确认校时" if confirmed else "未收到设备校时确认，请检查连接"}
                    self._tick(send=False, poll=False)
                with self.lock:
                    self.last_sync = {"at": time.time(), "results": results,
                                      "ok": all(r["status"] != "failed" for r in results.values())}
        finally:
            self.sync_lock.release()
        self.apply_device_settings()
        return self.read(include_frame=False)

    def apply_device_settings(self):
        """Persist settings reported by the K210 touch UI."""
        with self.tick_lock:
            device_flip = self.link.take_device_flip()
            reset = self.snapshot.get("packet", {}).get("reset") or {}
            seen = self.link.device_reset_seen
            if not (seen and seen == reset.get("key") and reset.get("status") == "confirmed"):
                seen = None
        if device_flip is None and seen is None:
            return False
        with self.reconfigure_lock:
            with self.lock:
                new = copy.deepcopy(self.config)
                if device_flip is not None:
                    new["flip"] = device_flip
                if seen is not None:
                    new["reset_seen"] = seen
                if new == self.config:
                    self.device_settings_error = None
                    return False
            try:
                temporary = self.config_path.with_suffix(self.config_path.suffix + ".tmp")
                temporary.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n")
                temporary.replace(self.config_path)
            except OSError as exc:
                with self.lock:
                    self.device_settings_error = "设备设置保存失败：" + str(exc)
                return False
            with self.lock:
                self.config = new
                self.device_settings_error = None
                if device_flip is not None and self.snapshot.get("packet"):
                    self.snapshot["packet"]["flip"] = device_flip
            return True

    def tick(self, send=True, poll=True):
        with self.tick_lock:
            return self._tick(send, poll)

    def _tick(self, send=True, poll=True):
        c = self.config
        demo = c["source"] == "demo"
        if not demo and poll and not self.update_active.is_set():
            try:
                self.observer.poll()
            except Exception as exc:
                self.observer.error = type(exc).__name__ + ": 日志读取失败"
        now = time.time()
        reset = self.reset_feed.snapshot(now)
        reset["enabled"] = c.get("reset_news_enabled", True)
        if not reset["enabled"]:
            reset.update(event=None, error=None)
        with self.lock:
            remote, remote_at = self.remote_quota, self.remote_at
            weather = dict(self.weather)
        activity = self.observer.current_activity(c["activity_stale_seconds"])
        q, at, origin = None, 0, "unavailable"
        if c["source"] in ("logs", "hybrid") and self.observer.quota:
            q, at, origin = self.observer.quota, self.observer.quota_at, "logs"
        if c["source"] in ("app-server", "hybrid") and remote and remote_at >= at:
            q, at, origin = remote, remote_at, "app-server"
        if demo:
            q = {"q5": 88, "q7": 97, "r5": self.demo_started_at + 4320, "r7": self.demo_started_at + 604800}
            at, origin = now, "demo"
            activity = {"status": "RUNNING", "model": "demo-model"}
            weather = {"temp": 26, "condition": "多云", "at": now}
            if reset["enabled"]:
                reset.update(checked_at=int(now // RESET_INTERVAL) * RESET_INTERVAL, stale=False, error=None, event={
                    "id": "demo-reset", "type": "reset_credit", "status": "announced",
                    "precision": "window", "from": self.demo_started_at + 3600,
                    "through": self.demo_started_at + 7200, "confirmed_at": None,
                    "expires_at": self.demo_started_at + 7200,
                    "text": "演示预告，仅用于查看界面，不代表真实发放。",
                    "source_url": None, "original_url": None})
                if now > reset["event"]["expires_at"]:
                    reset["event"] = None
        self.seq += 1
        device_ui = self.link.ui_state()
        weather_city = chinese_city_name(weather.get("city", c["weather"]["city"])) or "未知城市"
        packet = {"v": 1, "type": "state", "seq": self.seq, "ts": int(now),
                  "offset": c["utc_offset_minutes"],
                  "city": (weather_city[:-1] if weather_city.endswith("市")
                           and weather_city != "未知城市" else weather_city),
                  "temp": weather["temp"], "condition": weather["condition"],
                  "status": activity["status"], "model": activity["model"],
                  "flip": bool(c.get("flip", False)),
                  "page": device_ui["page"],
                  "show_codex": device_ui["show_codex"],
                  "brightness": device_ui["brightness"],
                  "stale": not at or now - at > c["quota_stale_seconds"],
                  "weather_stale": now - weather["at"] > 3600, "demo": demo}
        packet["reset"] = device_event(reset)
        if packet["reset"] and packet["reset"]["key"]:
            packet["reset"]["seen"] = packet["reset"]["key"] in (
                c.get("reset_seen"), self.link.device_reset_seen)
        packet.update(q or {"q5": None, "q7": None, "r5": None, "r7": None})
        # Send the actual completed upload time back to that same device boot.
        with self.lock:
            update = dict(self.program_update)
        reported = self.link.info().get("device_info", {})
        if (update.get("status") == "success" and reported.get("version")
                and update.get("device_boot_id") == self.link.device_boot_id):
            packet["program_updated_at"] = int(update["updated_at"])
            packet["program_version"] = reported["version"]
        packet["time_sync"] = False
        if send:
            packet = self.link.exchange(packet, c["clock_sync_seconds"])
        link_info = self.link.info()
        self._confirm_program_update(link_info)
        with self.lock:
            if self.preview_frame and time.monotonic() - self.preview_read_at >= PREVIEW_IDLE_SECONDS:
                self.preview_frame = []
                self.preview_key = None
                self.preview_version = None
            self.snapshot = {"packet": packet, "serial": link_info,
                "weather_city": weather_city,
                "activity": activity,
                "quota_source": origin, "quota_updated_at": at or None,
                "weather_updated_at": weather["at"] or None,
                "reset_news": reset,
                "device_page": link_info.get("device_page", "dashboard"),
                "errors": [e for e in (self.observer.error if not demo else None,
                    self.remote_error, self.weather_error, self.link.error,
                    self.device_settings_error) if e],
                "source_mode": c["source"]}

    def _render_preview(self):
        """Generate a frame only for a reader requesting the browser preview."""
        packet, link_info = self.snapshot["packet"], self.snapshot["serial"]
        online = link_info["connected"]
        device_page = link_info.get("device_page", "dashboard")
        if self.reset_preview["mode"] != "live":
            event = self.reset_preview["event"]
            # Simulation stays fresh and visible until preview is switched off.
            if event:
                event = dict(event, checked_at=packet["ts"], expires_at=packet["ts"] + 172800)
            packet = dict(packet, reset=event, show_codex=True)
            device_page = self.reset_preview["page"]
        device_flip = link_info.get("device_flip")
        device_brightness = link_info.get("device_brightness", 100)
        render_flip = device_flip if isinstance(device_flip, bool) else packet["flip"]
        display_type = self.renderer.display_type()
        key = (display_type, {k: v for k, v in packet.items()
                             if k not in ("seq", "time_sync")},
               online, device_page, render_flip, device_brightness,
               link_info.get("device_show_codex", True),
               link_info.get("device_bluetooth_enabled", False),
               link_info.get("device_info", {}) if device_page == "info" else None)
        if key == self.preview_key:
            return
        canvas = Canvas()
        if display_type is not None:
            try:
                device_display = display_type(canvas)
                if device_page == "reset" and hasattr(device_display, "render_reset"):
                    device_display.render_reset(packet, online=online)
                elif device_page == "info" and hasattr(device_display, "render_info"):
                    device_display.render_info(link_info.get("device_info", {}),
                                               packet["offset"], online=online)
                elif device_page == "settings" and hasattr(device_display, "render_settings"):
                    device_display.render_settings(render_flip, device_brightness,
                                                   touch_ready=True,
                                                   show_codex=link_info.get("device_show_codex", True),
                                                   bluetooth_enabled=link_info.get("device_bluetooth_enabled", False),
                                                   online=online)
                else:
                    device_display.render(packet, online=online)
            except Exception as exc:
                self.renderer.report_render_error(exc)
                canvas = Canvas()
                Display(canvas, str(Path(__file__).parent / "device_support/font.json")).render(
                    packet, online=online)
        else:
            Display(canvas, str(Path(__file__).parent / "device_support/font.json")).render(
                packet, online=online)
        self.preview_frame = canvas.ops
        self.preview_version = hashlib.sha256(json.dumps(canvas.ops, separators=(",", ":")).encode()).hexdigest()[:20]
        self.preview_key = key

    def read(self, frame_version=None, include_frame=True):
        with self.lock:
            include_frame = include_frame and not self.update_active.is_set()
            if include_frame:
                self.preview_read_at = time.monotonic()
                self._render_preview()
            state = copy.deepcopy(self.snapshot)
            state["frame_version"] = self.preview_version
            if include_frame and frame_version != self.preview_version:
                state["frame"] = copy.deepcopy(self.preview_frame)
            if self.renderer.error:
                state["errors"].append(self.renderer.error)
            state["program_update"] = copy.deepcopy(self.program_update)
            state["sync"] = copy.deepcopy(self.last_sync)
            state["show_menu_bar_icon"] = self.config.get("show_menu_bar_icon", True)
            state["launch_at_login"] = (self.get_launch_at_login()
                                        if self.get_launch_at_login else None)
            state["reset_preview"] = copy.deepcopy(self.reset_preview)
            return state

    def set_reset_preview(self, update):
        if not isinstance(update, dict):
            raise ValueError("预览设置格式无效")
        mode = update.get("mode")
        fields = {"live": {"mode"}, "empty": {"mode"},
                  "announced": {"mode", "type", "precision", "from", "through"},
                  "confirmed": {"mode", "type", "confirmed_at"}}
        optional = {"page"} if mode != "live" else set()
        if mode == "announced":
            optional.update(("estimate_from", "estimate_through"))
        if (not isinstance(mode, str) or mode not in fields
                or set(update) - optional != fields[mode]):
            raise ValueError("预览状态或设置项无效")
        if "page" in update and update["page"] not in ("dashboard", "reset"):
            raise ValueError("预览页面无效")
        event = None
        if mode in ("announced", "confirmed"):
            now = int(time.time())
            event = {"type": update["type"], "status": mode,
                     "precision": update.get("precision"),
                     "from": update.get("from"), "through": update.get("through"),
                     "confirmed_at": update.get("confirmed_at"),
                     "checked_at": now, "expires_at": now + 172800, "stale": False}
            if mode == "announced":
                event.update({key: update[key] for key in ("estimate_from", "estimate_through")
                              if key in update})
            if (not valid_reset(event) or mode == "confirmed" and event["confirmed_at"] is None):
                raise ValueError("消息类型、时间精度或时间范围无效")
        with self.lock:
            page = update.get("page", self.reset_preview.get("page", "dashboard"))
            if event:
                event["key"] = confirmation_key(event)
                previous = self.reset_preview.get("event") or {}
                event["seen"] = bool(event["key"] and (
                    page == "reset" or previous.get("key") == event["key"] and previous.get("seen")))
            self.reset_preview = {"mode": mode, "event": event}
            if mode != "live":
                self.reset_preview["page"] = page
        return self.read()

    def _set_program_update(self, status, progress, message, **details):
        update = {"status": status, "progress": max(0, min(100, int(progress))),
                  "message": message, "updated_at": time.time()}
        update.update(details)
        with self.lock:
            was_active = self.update_active.is_set()
            self.program_update = update
            if status in ("preparing", "uploading", "restarting"):
                self.update_active.set()
            else:
                self.update_active.clear()
        if was_active and not self.update_active.is_set():
            self.quota_wake.set()
            self.weather_wake.set()
            self.reset_wake.set()

    def _confirm_program_update(self, link_info):
        """Mark an update successful only after a post-reset device reply."""
        with self.lock:
            pending = copy.deepcopy(self.program_update)
        if pending.get("status") != "restarting":
            return False
        if time.monotonic() >= pending.get("confirm_deadline", float("inf")):
            self._set_program_update("failed", 100,
                "文件已写入，但 45 秒内未确认新程序启动。请检查设备供电及程序；必要时用 CanMV IDE 恢复 main.py.bak。",
                target=pending.get("target"), backup=pending.get("backup"))
            return False
        confirm_after = pending.get("confirm_after", 0)
        ack_at = link_info.get("ack_at") or 0
        boot_id = link_info.get("device_boot_id")
        if (not link_info.get("connected") or ack_at < confirm_after
                or boot_id is None or boot_id == pending.get("previous_boot_id")):
            return False
        details = {key: value for key, value in pending.items()
                   if key not in ("status", "progress", "message",
                                  "updated_at", "confirm_after", "confirm_deadline")}
        details["device_boot_id"] = link_info.get("device_boot_id")
        self._set_program_update(
            "success", 100, "更新成功，K210 已重启并重新连接", **details)
        return True

    def update_device_program(self, target="auto", source_path=None,
                              source_bytes=None, source_name=None):
        """Upload a selected Python program over the active realtime link."""
        if not self.program_update_lock.acquire(blocking=False):
            raise RuntimeError("K210 程序正在更新，请等待当前更新完成")
        try:
            with self.lock:
                restarting = self.program_update.get("status") == "restarting"
            if self.quit_requested.is_set():
                raise RuntimeError("软件正在退出，无法更新 K210")
            if restarting:
                raise RuntimeError("正在等待 K210 重启，请等待确认结果")
            return self._update_device_program(
                target, source_path=source_path,
                source_bytes=source_bytes, source_name=source_name)
        except Exception as exc:
            if not restarting:
                self._set_program_update("failed", 0,
                                         type(exc).__name__ + ": " + str(exc))
            raise
        finally:
            self.program_update_lock.release()

    def _update_device_program(self, target="auto", source_path=None,
                               source_bytes=None, source_name=None):
        if target not in ("auto", "flash", "sd"):
            raise ValueError("无效的程序存储位置")
        if source_path is not None and source_bytes is not None:
            raise ValueError("文件路径和上传文件不能同时使用")
        if source_bytes is None:
            selected = Path(source_path).expanduser() if source_path else K210_PROGRAM
            if not selected.is_absolute():
                selected = ROOT / selected
            selected = selected.resolve()
            if selected.suffix.lower() != ".py":
                raise ValueError("主程序必须是 .py 文件")
            try:
                source = selected.read_bytes()
            except OSError as exc:
                raise OSError("无法读取主程序文件：" + str(exc))
            source_label = str(selected)
        else:
            if not isinstance(source_bytes, bytes):
                raise ValueError("上传的主程序内容无效")
            source_label = str(source_name or "已选择的 main.py")
            if not source_label.lower().endswith(".py"):
                raise ValueError("主程序必须是 .py 文件")
            source = source_bytes
        if not source or len(source) > 512 * 1024:
            raise ValueError("主程序大小必须在 1 B 到 512 KB 之间")
        try:
            source.decode("utf-8")
        except UnicodeDecodeError:
            raise ValueError("主程序必须使用 UTF-8 编码")
        online_update_preserved = (b"class ProgramUpdater" in source or
                                   b"from program_update import ProgramUpdater" in source)

        self._set_program_update("preparing", 0, "正在准备 main.py",
                                 source=source_label)

        def report(done, total):
            percent = int(done * 100 / total) if total else 0
            self._set_program_update("uploading", percent,
                                     "正在上传 main.py… %d%%" % percent)

        try:
            # Drain in-flight work before giving the upload exclusive use of the link.
            with (self.serial_connection_lock, self.sync_lock, self.reconfigure_lock,
                  self.quota_refresh_lock, self.weather_refresh_lock,
                  self.reset_refresh_lock, self.tick_lock):
                if not self.link.info()["connected"]:
                    raise ConnectionError("请先连接 K210，并等待设备确认")
                previous_boot_id = self.link.device_boot_id
                report(0, 1)
                result = self.link.update_program(source, target=target,
                                                  progress=report)
                self._set_program_update(
                    "restarting", 100,
                    "文件已写入，等待 K210 重启后确认",
                    target=result["target"], size=result["size"],
                    sha256=result["sha256"], backup=result["backup"],
                    source=source_label,
                    online_update_preserved=online_update_preserved,
                    previous_boot_id=previous_boot_id,
                    confirm_deadline=time.monotonic() + 45,
                    confirm_after=(time.time()
                                   + result.get("restart_ms", 1200) / 1000.0))
            result["source"] = source_label
            result["online_update_preserved"] = online_update_preserved
            return result
        except Exception as exc:
            self._set_program_update("failed", 0,
                                     type(exc).__name__ + ": " + str(exc))
            raise

    def device_touch(self, x, y):
        """Apply a browser-preview tap using the K210 screen's hit boxes."""
        if (not isinstance(x, (int, float)) or isinstance(x, bool)
                or not isinstance(y, (int, float)) or isinstance(y, bool)):
            raise ValueError("触摸坐标无效")
        x, y = int(x), int(y)
        if not 0 <= x < 320 or not 0 <= y < 240:
            raise ValueError("触摸坐标超出屏幕")

        with self.lock:
            previewing = self.reset_preview["mode"] != "live"
            if previewing:
                page = self.reset_preview["page"]
                if page == "reset" and point_in_rect(x, y, BACK_HITBOX):
                    self.reset_preview["page"] = "dashboard"
                elif page == "dashboard" and point_in_rect(x, y, RESET_HITBOX):
                    self.reset_preview["page"] = "reset"
                    event = self.reset_preview["event"]
                    if event and event["status"] == "confirmed":
                        event["seen"] = True
        if previewing:
            return self.read()

        flip_requested = False
        with self.tick_lock:
            ui = self.link.ui_state()
            page, brightness = ui["page"], ui["brightness"]
            if page == "dashboard" and point_in_rect(x, y,
                    WEATHER_HITBOX if ui["show_codex"] else CLOCK_SETTINGS_HITBOX):
                self.link.set_device_ui(page="settings")
            elif page == "settings" and point_in_rect(x, y, INFO_HITBOX):
                self.link.set_device_ui(page="info")
            elif page == "info" and point_in_rect(x, y, BACK_HITBOX):
                self.link.set_device_ui(page="settings")
            elif page == "reset" and point_in_rect(x, y, BACK_HITBOX):
                self.link.set_device_ui(page="dashboard")
            elif page == "dashboard" and ui["show_codex"] and point_in_rect(x, y, RESET_HITBOX):
                reset = self.snapshot["packet"].get("reset")
                if reset and reset["status"] == "confirmed" and reset.get("key"):
                    self.link.device_reset_seen = reset["key"]
                self.link.set_device_ui(page="reset")
            elif page == "settings" and point_in_rect(x, y, BACK_HITBOX):
                self.link.set_device_ui(page="dashboard")
            elif page == "settings" and point_in_rect(x, y, CODEX_HITBOX):
                self.link.set_device_ui(show_codex=not ui["show_codex"])
            elif page == "settings" and point_in_rect(x, y, FLIP_HITBOX):
                flip_requested = True
            elif page == "settings" and point_in_rect(x, y, BRIGHTNESS_DOWN_HITBOX):
                self.link.set_device_ui(brightness=max(20, brightness - 10))
            elif page == "settings" and point_in_rect(x, y, BRIGHTNESS_UP_HITBOX):
                self.link.set_device_ui(brightness=min(100, brightness + 10))
            if not flip_requested:
                self._tick(send=True, poll=False)
        if flip_requested:
            with self.lock:
                next_flip = not bool(self.config.get("flip", False))
            self.save_config({"flip": next_flip})
        self.apply_device_settings()
        return self.read()

    def config_view(self):
        with self.lock:
            c = copy.deepcopy(self.config)
        return {"source": c["source"], "serial_port": c["serial_port"],
                "baudrate": c["baudrate"], "utc_offset_minutes": c["utc_offset_minutes"],
                "flip": bool(c.get("flip", False)),
                "show_menu_bar_icon": c.get("show_menu_bar_icon", True),
                "launch_at_login": self.get_launch_at_login() if self.get_launch_at_login else None,
                "reset_news_enabled": c.get("reset_news_enabled", True),
                "weather": {"enabled": c["weather"]["enabled"],
                            "city": chinese_city_name(c["weather"]["city"]) or "未知城市",
                            "auto_location": c["weather"]["auto_location"]}}

    def save_config(self, update):
        if not isinstance(update, dict):
            raise ValueError("配置格式无效")
        allowed = {"source", "serial_port", "baudrate", "utc_offset_minutes", "flip",
                   "weather", "show_menu_bar_icon", "reset_news_enabled"}
        if set(update) - allowed:
            raise ValueError("包含不支持的配置项")
        with self.reconfigure_lock:
            with self.lock:
                new = copy.deepcopy(self.config)
            previous_icon_visibility = new.get("show_menu_bar_icon", True)
            for key in ("source", "serial_port", "baudrate", "utc_offset_minutes", "flip",
                        "show_menu_bar_icon", "reset_news_enabled"):
                if key in update:
                    new[key] = update[key]
            if "weather" in update:
                weather = update["weather"]
                weather_allowed = {"enabled", "city", "city_code", "auto_location"}
                if not isinstance(weather, dict) or set(weather) - weather_allowed:
                    raise ValueError("天气配置格式无效")
                previous_city = new["weather"]["city"]
                weather = dict(weather)
                selected_city_code = weather.pop("city_code", None)
                if weather.get("auto_location", new["weather"].get("auto_location", False)):
                    weather.pop("city", None)
                    selected_city_code = None
                new["weather"].update(weather)
                new["weather"]["enabled"] = True
                validate(new)
                if selected_city_code is not None:
                    new["weather"].update(city_location(selected_city_code))
                elif "city" in weather and (weather["city"] != previous_city
                                         or not chinese_city_name(weather["city"])):
                    new["weather"].update(geocode_city(weather["city"]))
            validate(new)
            temporary = self.config_path.with_suffix(self.config_path.suffix + ".tmp")
            temporary.write_text(json.dumps(new, ensure_ascii=False, indent=2) + "\n")
            temporary.replace(self.config_path)
            if set(update) == {"show_menu_bar_icon"}:
                # Native UI preferences must not wait for an in-flight serial exchange.
                with self.lock:
                    self.config["show_menu_bar_icon"] = new["show_menu_bar_icon"]
            elif set(update) == {"reset_news_enabled"}:
                with self.lock:
                    self.config["reset_news_enabled"] = new["reset_news_enabled"]
                self.reset_wake.set()
                self.tick(send=True, poll=False)
            else:
                self.reconfigure(new)
            icon_visibility_changed = (previous_icon_visibility !=
                                       new.get("show_menu_bar_icon", True))
        if icon_visibility_changed and self.on_menu_bar_visibility_changed:
            self.on_menu_bar_visibility_changed()
        return self.config_view()

    def reconfigure(self, new):
        with self.tick_lock:
            old = self.config
            observer_changed = (old["codex_home"], old["limit_id"]) != (
                new["codex_home"], new["limit_id"])
            link_changed = (old["serial_port"], old["baudrate"]) != (
                new["serial_port"], new["baudrate"])
            remote_changed = (old["source"], old["codex_bin"], old["codex_home"], old["limit_id"]) != (
                new["source"], new["codex_bin"], new["codex_home"], new["limit_id"])
            weather_changed = old["weather"] != new["weather"] or old["source"] != new["source"]
            flip_changed = bool(old.get("flip")) != bool(new.get("flip"))
            if observer_changed:
                self.observer = LogObserver(new["codex_home"], new["limit_id"])
            if link_changed:
                self.link.close()
                self.link = SerialLink(new["serial_port"], new["baudrate"])
            with self.lock:
                self.config = copy.deepcopy(new)
                if remote_changed:
                    self.remote_quota, self.remote_at, self.remote_error = None, 0, None
                if weather_changed:
                    self.weather = {"temp": None, "condition": "未知", "at": 0}
                    self.weather_error = None
        self.quota_wake.set()
        self.weather_wake.set()
        self.reset_wake.set()
        # A flip is a panel-level change: push it to the device right away.
        self.tick(send=flip_changed, poll=False)

    def prepare_quit(self):
        if not self.program_update_lock.acquire(blocking=False):
            raise RuntimeError("正在更新 K210，更新完成后才能退出")
        try:
            if self.update_active.is_set():
                raise RuntimeError("正在更新 K210，更新完成后才能退出")
            first_request = not self.quit_requested.is_set()
            self.quit_requested.set()
            return first_request
        finally:
            self.program_update_lock.release()

    def close(self):
        self.stop.set()
        self.quota_wake.set()
        self.weather_wake.set()
        self.reset_wake.set()
        with self.lock:
            threads = list(self.threads)
        for t in threads:
            t.join(timeout=25)
        self.link.close()

    def reconnect_serial(self):
        """Close and reopen the configured serial link on the next exchange."""
        if self.update_active.is_set():
            raise RuntimeError("正在更新 K210，其他通讯已暂停")
        with self.tick_lock:
            with self.lock:
                c = copy.deepcopy(self.config)
            self.link.close()
            self.link = SerialLink(c["serial_port"], c["baudrate"])
            self._tick(send=True, poll=False)
        self.apply_device_settings()
        return self.read(include_frame=False)

    def connect_bluetooth(self, address):
        from .bluetooth_devices import ADDRESS, serial_port_for_device
        if not isinstance(address, str) or not ADDRESS.fullmatch(address):
            raise ValueError("蓝牙设备地址无效")
        with self.serial_connection_lock:
            # Release the stream before reopening the selected device. Applying
            # the same port must also create a new channel and a fresh handshake.
            self.save_config({"serial_port": ""})
            port = serial_port_for_device(address)
            self.save_config({"serial_port": port, "baudrate": 9600})
            state = self.reconnect_serial()
            if state["serial"].get("error"):
                raise ConnectionError(state["serial"]["error"])
            return port


def handler_for(bridge):
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def allowed_host(self):
            host = self.headers.get("Host", "").split(":")[0]
            if host not in ("127.0.0.1", "localhost"):
                self.send_error(403)
                return False
            return True

        def send_body(self, status, body, mime="application/json; charset=utf-8"):
            self.send_response(status)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; frame-ancestors 'none'")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_GET(self):
            if not self.allowed_host():
                return
            parsed = urlsplit(self.path)
            path = parsed.path
            if path == "/api/state":
                query = parse_qs(parsed.query)
                version = query.get("frame_version", [None])[0]
                preview = query.get("preview", ["1"])[0] != "0"
                body = json.dumps(bridge.read(frame_version=version, include_frame=preview), ensure_ascii=False).encode()
                mime = "application/json; charset=utf-8"
            elif path == "/api/program-state":
                with bridge.lock:
                    body = json.dumps({"program_update": bridge.program_update}, ensure_ascii=False).encode()
                mime = "application/json; charset=utf-8"
            elif path == "/api/config":
                body = json.dumps(bridge.config_view(), ensure_ascii=False).encode()
                mime = "application/json; charset=utf-8"
            elif path == "/api/cities":
                body = json.dumps(city_catalog(), ensure_ascii=False).encode()
                mime = "application/json; charset=utf-8"
            elif path == "/api/ports":
                body = json.dumps([] if bridge.update_active.is_set() else list_ports(), ensure_ascii=False).encode()
                mime = "application/json; charset=utf-8"
            elif path == "/api/program-info":
                try:
                    size = K210_PROGRAM.stat().st_size
                except OSError:
                    size = None
                body = json.dumps({
                    "default_path": str(K210_PROGRAM.resolve()),
                    "exists": K210_PROGRAM.is_file(),
                    "size": size,
                }, ensure_ascii=False).encode()
                mime = "application/json; charset=utf-8"
            elif path == "/":
                body = (Path(__file__).parent / "web/index.html").read_bytes()
                mime = "text/html; charset=utf-8"
            else:
                self.send_error(404)
                return
            self.send_body(200, body, mime)

        def do_POST(self):
            if not self.allowed_host():
                return
            path = self.path.split("?", 1)[0]
            if bridge.update_active.is_set():
                self.send_body(409, json.dumps({"ok": False, "error": "正在更新 K210，其他通讯已暂停"},
                                               ensure_ascii=False).encode())
                return
            if path == "/api/quit":
                if self.headers.get_content_type() != "application/json":
                    self.send_error(415)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 128:
                        raise ValueError("退出请求大小无效")
                    if json.loads(self.rfile.read(length)) != {}:
                        raise ValueError("退出请求格式无效")
                except (ValueError, TypeError) as exc:
                    self.send_body(400, json.dumps({"ok": False, "error": str(exc)},
                                                   ensure_ascii=False).encode())
                    return
                if bridge.on_quit is None:
                    self.send_body(503, json.dumps({"ok": False, "error": "当前后台不支持退出操作"},
                                                   ensure_ascii=False).encode())
                    return
                try:
                    first_request = bridge.prepare_quit()
                except RuntimeError as exc:
                    self.send_body(409, json.dumps({"ok": False, "error": str(exc)},
                                                   ensure_ascii=False).encode())
                    return
                self.send_body(200, b'{"ok":true}')
                if first_request:
                    bridge.on_quit()
                return
            if path == "/api/launch-at-login":
                if self.headers.get_content_type() != "application/json":
                    self.send_error(415)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 1024:
                        raise ValueError("开机自启动请求大小无效")
                    request = json.loads(self.rfile.read(length))
                    if (not isinstance(request, dict) or set(request) != {"enabled"}
                            or not isinstance(request["enabled"], bool)):
                        raise ValueError("开机自启动请求格式无效")
                    if bridge.set_launch_at_login is None:
                        raise RuntimeError("请通过 macOS 菜单栏应用启动，以设置开机自启动")
                    enabled = bridge.set_launch_at_login(request["enabled"])
                    self.send_body(200, json.dumps({"ok": True, "launch_at_login": enabled},
                                                   ensure_ascii=False).encode())
                except (ValueError, TypeError) as exc:
                    self.send_body(400, json.dumps({"ok": False, "error": str(exc)},
                                                   ensure_ascii=False).encode())
                except (OSError, RuntimeError) as exc:
                    self.send_body(500, json.dumps({"ok": False, "error": str(exc)},
                                                   ensure_ascii=False).encode())
                return
            if path == "/api/location-refresh":
                try:
                    state = bridge.refresh_location()
                    self.send_body(200, json.dumps({"ok": True, "state": state},
                                                   ensure_ascii=False).encode())
                except ValueError as exc:
                    self.send_body(400, json.dumps({"ok": False, "error": str(exc)},
                                                   ensure_ascii=False).encode())
                except Exception as exc:
                    self.send_body(500, json.dumps({"ok": False, "error": str(exc)},
                                                   ensure_ascii=False).encode())
                return
            if path == "/api/sync":
                try:
                    state = bridge.sync_now()
                except Exception as exc:
                    body = json.dumps({"ok": False, "error": type(exc).__name__ + ": 同步过程中出现异常"},
                                      ensure_ascii=False).encode()
                    self.send_body(500, body)
                    return
                body = json.dumps({"ok": True, "state": state}, ensure_ascii=False).encode()
                self.send_body(200, body)
                return
            if path in ("/api/bluetooth/pair", "/api/bluetooth/select"):
                from .bluetooth_devices import pick_device
                try:
                    result = pick_device(path.rsplit("/", 1)[-1])
                    self.send_body(200, json.dumps(result, ensure_ascii=False).encode())
                except (OSError, RuntimeError, TimeoutError) as exc:
                    self.send_body(500, json.dumps({"ok": False, "error": str(exc)},
                                                   ensure_ascii=False).encode())
                return
            if path == "/api/bluetooth/connect":
                if self.headers.get_content_type() != "application/json":
                    self.send_error(415)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 1024:
                        raise ValueError("蓝牙连接请求大小无效")
                    request = json.loads(self.rfile.read(length))
                    if not isinstance(request, dict) or set(request) != {"address"}:
                        raise ValueError("蓝牙连接请求格式无效")
                    port = bridge.connect_bluetooth(request["address"])
                    self.send_body(200, json.dumps({"ok": True, "port": port},
                                                   ensure_ascii=False).encode())
                except (ValueError, TypeError, json.JSONDecodeError) as exc:
                    self.send_body(400, json.dumps({"ok": False, "error": str(exc)},
                                                   ensure_ascii=False).encode())
                except ConnectionError as exc:
                    self.send_body(409, json.dumps({"ok": False, "error": str(exc)},
                                                   ensure_ascii=False).encode())
                except (OSError, RuntimeError) as exc:
                    self.send_body(500, json.dumps({"ok": False, "error": str(exc)},
                                                   ensure_ascii=False).encode())
                return
            if path == "/api/reset-preview":
                if self.headers.get_content_type() != "application/json":
                    self.send_error(415)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 1024:
                        raise ValueError("预览设置大小无效")
                    state = bridge.set_reset_preview(json.loads(self.rfile.read(length)))
                    self.send_body(200, json.dumps({"ok": True, "state": state},
                                                   ensure_ascii=False).encode())
                except (ValueError, TypeError) as exc:
                    self.send_body(400, json.dumps({"ok": False, "error": str(exc)},
                                                   ensure_ascii=False).encode())
                return
            if path == "/api/device-touch":
                if self.headers.get_content_type() != "application/json":
                    self.send_error(415)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 1024:
                        raise ValueError("触摸数据大小无效")
                    touch = json.loads(self.rfile.read(length))
                    if not isinstance(touch, dict) or set(touch) != {"x", "y"}:
                        raise ValueError("触摸数据格式无效")
                    state = bridge.device_touch(touch["x"], touch["y"])
                    body = json.dumps({"ok": True, "state": state},
                                      ensure_ascii=False).encode()
                    self.send_body(200, body)
                except (ValueError, TypeError, json.JSONDecodeError) as exc:
                    body = json.dumps({"ok": False, "error": str(exc)},
                                      ensure_ascii=False).encode()
                    self.send_body(400, body)
                return
            if path == "/api/program-update":
                if self.headers.get_content_type() != "application/json":
                    self.send_error(415)
                    return
                try:
                    length = int(self.headers.get("Content-Length", "0"))
                    if not 0 < length <= 750000:
                        raise ValueError("更新请求大小无效")
                    request = json.loads(self.rfile.read(length))
                    allowed = {"target", "path", "content", "filename"}
                    if not isinstance(request, dict) or set(request) - allowed:
                        raise ValueError("更新请求格式无效")
                    encoded = request.get("content")
                    source = None
                    if encoded is not None:
                        if not isinstance(encoded, str):
                            raise ValueError("上传的主程序内容无效")
                        try:
                            source = base64.b64decode(encoded, validate=True)
                        except (binascii.Error, ValueError) as exc:
                            raise ValueError("上传的主程序内容不是有效的 Base64") from exc
                    result = bridge.update_device_program(
                        request.get("target", "auto"),
                        source_path=request.get("path"),
                        source_bytes=source,
                        source_name=request.get("filename"))
                    body = json.dumps({"ok": True, "result": result},
                                      ensure_ascii=False).encode()
                    self.send_body(200, body)
                except (ValueError, TypeError, json.JSONDecodeError) as exc:
                    body = json.dumps({"ok": False, "error": str(exc)},
                                      ensure_ascii=False).encode()
                    self.send_body(400, body)
                except ConnectionError as exc:
                    body = json.dumps({"ok": False, "error": str(exc)},
                                      ensure_ascii=False).encode()
                    self.send_body(409, body)
                except (OSError, RuntimeError, TimeoutError) as exc:
                    body = json.dumps({"ok": False, "error": str(exc)},
                                      ensure_ascii=False).encode()
                    self.send_body(500, body)
                return
            if path != "/api/config":
                self.send_error(404)
                return
            if self.headers.get_content_type() != "application/json":
                self.send_error(415)
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if not 0 < length <= 16384:
                    raise ValueError("配置内容大小无效")
                update = json.loads(self.rfile.read(length))
                config = bridge.save_config(update)
                body = json.dumps({"ok": True, "config": config}, ensure_ascii=False).encode()
                self.send_body(200, body)
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                body = json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False).encode()
                self.send_body(400, body)
            except OSError as exc:
                body = json.dumps({"ok": False, "error": "配置保存失败：" + str(exc)}, ensure_ascii=False).encode()
                self.send_body(500, body)
    return Handler


def load_config(path=None):
    c = json.loads((ROOT / "config.example.json").read_text())
    if path:
        custom = json.loads(Path(path).read_text())
        weather = dict(c["weather"], **custom.pop("weather", {}))
        c.update(custom)
        c["weather"] = weather
    c["weather"]["enabled"] = True
    return c


def validate(c):
    if c["source"] not in ("demo", "logs", "app-server", "hybrid"):
        raise ValueError("source must be demo/logs/app-server/hybrid")
    for name, lower, upper in (("quota_poll_seconds", 60, 86400), ("quota_stale_seconds", 60, 604800),
                               ("activity_stale_seconds", 30, 86400), ("http_port", 1024, 65535),
                               ("clock_sync_seconds", 60, 86400), ("baudrate", 9600, 1500000),
                               ("utc_offset_minutes", -720, 840)):
        if not isinstance(c[name], int) or isinstance(c[name], bool) or not lower <= c[name] <= upper:
            raise ValueError("Invalid " + name)
    if not isinstance(c.get("flip"), bool):
        raise ValueError("Invalid flip")
    if not isinstance(c.get("show_menu_bar_icon", True), bool):
        raise ValueError("Invalid show_menu_bar_icon")
    if not isinstance(c.get("reset_news_enabled", True), bool):
        raise ValueError("Invalid reset_news_enabled")
    if not valid_reset_key(c.get("reset_seen", "")):
        raise ValueError("Invalid reset_seen")
    w = c["weather"]
    if not isinstance(w.get("auto_location", False), bool):
        raise ValueError("Invalid auto_location")
    for key, lo, hi in (("latitude", -90, 90), ("longitude", -180, 180), ("poll_seconds", 600, 86400)):
        if not isinstance(w[key], (int, float)) or not math.isfinite(w[key]) or not lo <= w[key] <= hi:
            raise ValueError("Invalid weather " + key)
    if not isinstance(w["city"], str) or not 1 <= len(w["city"]) <= 16:
        raise ValueError("Invalid city")
    if not isinstance(w["enabled"], bool):
        raise ValueError("Invalid weather enabled")
    if not isinstance(c["serial_port"], str) or len(c["serial_port"]) > 256:
        raise ValueError("Invalid serial_port")


def runtime_config(config_path=None, overrides=None):
    path = Path(config_path) if config_path else ROOT / "config.local.json"
    c = load_config(path if path.exists() else None)
    for key, value in (overrides or {}).items():
        if value is not None:
            c[key] = value
    validate(c)
    return c, path


def create_runtime(config_path=None, overrides=None):
    """Create a bridge and HTTP server for CLI or menu-bar ownership."""
    c, path = runtime_config(config_path, overrides)
    bridge = Bridge(c, path)
    server = ThreadingHTTPServer(("127.0.0.1", c["http_port"]), handler_for(bridge))
    bridge.on_quit = server.shutdown
    url = "http://127.0.0.1:%d" % c["http_port"]
    return bridge, server, url


def main():
    parser = argparse.ArgumentParser(description="K210 Codex Display Hub")
    parser.add_argument("--config")
    parser.add_argument("--source", choices=["demo", "logs", "app-server", "hybrid"])
    parser.add_argument("--serial", help="Explicit serial path; omitted means preview only")
    parser.add_argument("--port", type=int)
    parser.add_argument("--open", action="store_true", help="Open browser")
    parser.add_argument("--list-ports", action="store_true")
    parser.add_argument("--once", action="store_true", help="Read local state once; no server or serial write")
    args = parser.parse_args()
    if args.list_ports:
        print(json.dumps(list_ports(), ensure_ascii=False, indent=2))
        return
    config_path = Path(args.config) if args.config else ROOT / "config.local.json"
    overrides = {"source": args.source, "serial_port": args.serial,
                 "http_port": args.port}
    if args.once:
        c, config_path = runtime_config(config_path, overrides)
        bridge = Bridge(c, config_path)
        bridge.tick(send=False)
        state = bridge.read(include_frame=False)
        print(json.dumps(state, ensure_ascii=False, indent=2))
        return
    bridge, server, url = create_runtime(config_path, overrides)
    c = bridge.config
    bridge.start()
    print("K210 Codex Display Hub:", url, "| source:", c["source"], "| Ctrl+C to stop", flush=True)
    if args.open:
        webbrowser.open(url)
    try:
        server.serve_forever(poll_interval=0.25)
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        bridge.close()


if __name__ == "__main__":
    main()

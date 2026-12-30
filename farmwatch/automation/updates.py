"""王者农场助手：updates。所有可变运行状态归 FarmApp 实例所有。"""

from __future__ import annotations
import re
import json
import xml.etree.ElementTree as ET
from farmwatch.vision.controls import FRAME_SIZE


class GameUpdates:
    def _read_remote_json(self, relative_path):
        """Read and parse a JSON file from the game's ADB-readable data dir."""
        remote_path = f"{self.GAME_UPDATE_DIR}/{relative_path}"
        result = self.adb_shell_result(f"cat '{remote_path}'", timeout=20)
        if result.returncode != 0:
            return None
        try:
            return json.loads(result.stdout)
        except (TypeError, ValueError):
            return None

    def read_game_update_system_state(self):
        """Return system-level required-resource progress, or None when absent.

        ``new.patchjson.required.pkglist`` is the set that must exist before the
        launcher continues.  ``downloaded_filelist_v2.json`` records downloaded
        package ids.  Matching the required target and required id set is more
        reliable than comparing byte counters, because those counters include
        optional/previously downloaded packages.
        """
        patch = self._read_remote_json("new.patchjson")
        downloaded_doc = self._read_remote_json("downloaded_filelist_v2.json")
        if not isinstance(patch, dict) or not isinstance(downloaded_doc, dict):
            return None

        required = patch.get("required")
        if not isinstance(required, dict):
            return None

        target = str(required.get("ver") or "")
        required_ids = set(required.get("pkglist") or [])
        if not target or not required_ids:
            return None

        done_entry = None
        filelist = downloaded_doc.get("filelist")
        if isinstance(filelist, list):
            for item in filelist:
                if not isinstance(item, dict):
                    continue
                if str(item.get("to_version") or "") != target:
                    continue
                filename = str(item.get("filename") or "")
                # The required stream is named *_rqd_*; the full/optional stream
                # has a different filename and must not make us start early.
                if "_rqd_" in filename:
                    done_entry = item
                    break

        done_ids = set(done_entry.get("pkglist") or []) if done_entry else set()
        finished_count = len(required_ids & done_ids)
        total_count = len(required_ids)
        complete = bool(done_entry) and finished_count >= total_count
        return {
            "updating": not complete,
            "complete": complete,
            "target_version": target,
            "done": finished_count,
            "total": total_count,
            "percent": (finished_count * 100.0 / total_count) if total_count else 0.0,
        }

    def read_game_update_screen_progress(self, screenshot_path=None):
        """Read the launcher's progress bar and version prompt from the same frame."""
        path = screenshot_path or self.SCREENSHOT_PATH
        img = self._read_image(path)
        if img is None or img.shape[:2] != FRAME_SIZE[::-1]:
            return None

        h, w = img.shape[:2]
        top = 565  # 包含启动器底部的两个版本选择按钮和进度栏
        roi = img[top:, :]
        try:
            result, _ = self.get_ocr()(roi, use_cls=False)
        except Exception:
            return None

        lines = [(re.sub(r"\s+", "", text), box) for box, text, score in result or []
                 if float(score) >= .80]
        text = " ".join(label for label, _ in lines)
        # 不停机更新时没有进度条，旧版资源清单也可能已经完成。
        if "发现新版本" in text and "更新至最新版本" in text:
            buttons = []
            skip = False
            for label, box in lines:
                x = sum(point[0] for point in box) / len(box)
                y = top + sum(point[1] for point in box) / len(box)
                if not .81 <= y / h <= .90:
                    continue
                if label in {"跳过，开始游戏", "跳过,开始游戏"} and .30 <= x / w <= .49:
                    skip = True
                if label == "更新" and .53 <= x / w <= .68:
                    buttons.append((round(x), round(y)))
            return {"updating": True, "percent": None, "text": text,
                    "version_prompt": True,
                    "button": buttons[0] if skip and len(buttons) == 1 else None}
        markers = (
            "游戏资源检查",
            "游戏安装包检查",
            "资源检查",
            "安装包检查",
            "下载资源包",
            "正在为您下载资源",
            "正在为您下载安装包资源",
            "正在为您安装资源包",
            "预计剩余时间",
        )
        if not any(marker in text for marker in markers):
            return None

        match = re.search(r"(?<!\d)(\d{1,3}(?:\.\d+)?)\s*%", text)
        percent = float(match.group(1)) if match else None
        return {"updating": True, "percent": percent, "text": text}

    def _read_android_ui_xml(self):
        """Dump and read the current Android accessibility hierarchy."""
        dump_result = self.adb_shell_result(
            "uiautomator dump /sdcard/farmwatch_window_dump.xml", timeout=15
        )
        if dump_result.returncode != 0:
            return None
        read_result = self.adb_shell_result(
            "cat /sdcard/farmwatch_window_dump.xml", timeout=10
        )
        if read_result.returncode != 0 or not read_result.stdout.strip():
            return None
        return read_result.stdout

    def _parse_ui_node_bounds(self, value):
        import re as _re

        match = _re.search(r"\[(-?\d+),(-?\d+)\]\[(-?\d+),(-?\d+)\]", str(value))
        if not match:
            return None
        x1, y1, x2, y2 = map(int, match.groups())
        if x2 <= x1 or y2 <= y1:
            return None
        return x1, y1, x2, y2

    def handle_android_update_dialog(self):
        """仅在 Android 安装程序中确认王者荣耀更新，安装成功后重新打开游戏。"""
        xml_text = self._read_android_ui_xml()
        if not xml_text:
            return False
        try:
            root = ET.fromstring(xml_text)
        except ET.ParseError:
            return False

        nodes = [node for node in root.iter() if node.get("package") in
                 {"com.android.packageinstaller", "com.google.android.packageinstaller"}]
        if not any(node.get("text") == "王者荣耀" for node in nodes):
            return False
        installed = any(node.get("resource-id", "").endswith(":id/install_success")
                        for node in nodes)
        if not installed and not any("要更新此应用吗" in node.get("text", "") for node in nodes):
            return False

        candidates = []
        for node in nodes:
            text = re.sub(r"\s+", "", str(node.attrib.get("text", "")))
            if installed:
                if text != "打开" or node.get("resource-id") != "android:id/button1":
                    continue
            elif text not in {"更新", "立即更新", "安装", "继续安装"}:
                continue
            bounds = self._parse_ui_node_bounds(node.attrib.get("bounds"))
            if not bounds:
                continue
            x1, y1, x2, y2 = bounds
            center = ((x1 + x2) // 2, (y1 + y2) // 2)
            if not (640 <= center[0] < 1280 and 360 <= center[1] < 720):
                continue
            candidates.append(center)

        if len(candidates) != 1:
            return False

        self.tap(*candidates[0], "更新后打开王者荣耀" if installed else "确认系统更新")
        return True

    def handle_game_update_prompt(self):
        """核对同一张启动截图中的更新或重启正文与按钮。"""
        img = self._read_image(self.SCREENSHOT_PATH)
        if img is None or img.shape[:2] != FRAME_SIZE[::-1]:
            return False

        try:
            result, _ = self.get_ocr()(img, use_cls=False)
        except Exception:
            return False
        if not result:
            return False

        lines = [(re.sub(r"\s+", "", text), box) for box, text, score in result
                 if float(score) >= .85]
        restart = any(text.replace(",", "，") == "游戏资源更新完毕，点击确定将为您自动重启游戏"
                      for text, _ in lines)
        prompt = any(
            "全新版本已发布" in text or "请更新后进入游戏" in text
            for text, _ in lines
        )
        if not (prompt or restart):
            return False

        h, w = img.shape[:2]
        candidates = []
        for text, box in lines:
            xs = [point[0] for point in box]
            ys = [point[1] for point in box]
            cx, cy = sum(xs) / len(xs), sum(ys) / len(ys)
            # The confirmation button is in the dialog body, not the bottom
            # resource progress bar or the announcement headline.
            if restart:
                if text == "确定" and .43 <= cx / w <= .57 and .66 <= cy / h <= .76:
                    candidates.append((cx, cy))
            elif text in {"更新", "立即更新"} and 0.50 <= cx / w <= 0.90 and 0.45 <= cy / h <= 0.95:
                candidates.append((cx, cy))

        if len(candidates) != 1:
            return False

        x, y = candidates[0]
        self.tap(int(x), int(y), "更新后重启游戏" if restart else "确认更新")
        return True

    def wait_for_game_update(self,
        timeout_minutes=None,
        poll_interval=None,
        sleep_func=None,
        monotonic_func=None,
    ):
        """Wait until the launcher's required resource update has finished."""
        if not self.settings.update_enabled:
            return True
        timeout_minutes = self.GAME_UPDATE_TIMEOUT_MIN if timeout_minutes is None else timeout_minutes
        poll_interval = self.GAME_UPDATE_POLL_SEC if poll_interval is None else poll_interval
        sleep_func = sleep_func or self.time.sleep
        monotonic_func = monotonic_func or self.time.monotonic
        deadline = monotonic_func() + timeout_minutes * 60
        clean_reads = 0
        system_seen_updating = False
        last_report = ""

        print("\n[FarmWatch / 资源更新] 检测游戏资源更新...")
        while True:
            remaining = deadline - monotonic_func()
            if remaining <= 0:
                print("  ❌ 等待游戏资源更新超时")
                return False

            if self.handle_android_update_dialog():
                clean_reads = 0
                system_seen_updating = True
                sleep_func(min(5, max(0.1, deadline - monotonic_func())))
                continue

            state = self.read_game_update_system_state()

            # 上轮农场截图和上阶段的资源清单都可能已过期，优先检查当前画面。
            self.screenshot(self.SCREENSHOT_PATH)
            screen_progress = self.read_game_update_screen_progress()
            if screen_progress and screen_progress.get("version_prompt"):
                clean_reads = 0
                system_seen_updating = True
                button = screen_progress["button"]
                if button:
                    self.tap(*button, "确认游戏版本更新")
                else:
                    print("  ⚠️ 发现游戏新版本，尚未确认更新按钮，等待复查")
                sleep_func(min(5, max(0.1, deadline - monotonic_func())))
                continue
            # 安装完成后的重启提示可能已无进度文字或资源清单。
            if self.handle_game_update_prompt():
                clean_reads = 0
                system_seen_updating = True
                sleep_func(min(5, max(0.1, deadline - monotonic_func())))
                continue
            if screen_progress is not None:
                clean_reads = 0
                system_seen_updating = True
                percent = screen_progress.get("percent")
                report = (
                    f"  ⏳ 屏幕更新状态: {percent:.1f}%"
                    if percent is not None
                    else "  ⏳ 屏幕显示正在更新资源..."
                )
                if report != last_report:
                    print(report)
                    last_report = report
                sleep_func(min(poll_interval, max(0.1, deadline - monotonic_func())))
                continue

            if state is not None:
                clean_reads = 0
                if not state.get("updating"):
                    print(
                        f"  ✅ 资源更新完成: v{state.get('target_version')} "
                        f"({state.get('done')}/{state.get('total')} 必需包)"
                    )
                    return True
                system_seen_updating = True
                report = (
                    f"  ⏳ 系统更新状态: v{state.get('target_version')} "
                    f"{state.get('percent'):.1f}% "
                    f"({state.get('done')}/{state.get('total')} 必需包)"
                )
                if report != last_report:
                    print(report)
                    last_report = report
            else:
                clean_reads += 1
                # Once ADB proved an update was running, don't proceed merely
                # because a transient cat/OCR read failed.  Require several
                # consecutive clean reads or wait until the configured timeout.
                clean_reads_needed = 10 if system_seen_updating else 2
                if clean_reads >= clean_reads_needed:
                    print("  ✅ 未检测到资源更新，继续启动流程")
                    return True
                print(
                    f"  ℹ️ 未读取到更新状态，二次确认中... "
                    f"({clean_reads}/{clean_reads_needed})"
                )

            sleep_func(min(poll_interval, max(0.1, deadline - monotonic_func())))

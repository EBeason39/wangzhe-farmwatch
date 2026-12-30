"""更新入口、安装器和资源重启提示的离线回归。"""
from contextlib import ExitStack
from dataclasses import replace
import unittest
from unittest.mock import Mock, call, patch

import numpy as np

from tests.support import make_app


def word(text, x, y, score=.99):
    return ([[x-20, y-10], [x+20, y-10], [x+20, y+10], [x-20, y+10]], text, score)


# 版本选择页在底部裁剪区域中的 OCR 坐标。
VERSION = word("发现新版本了哦，您可以更新至最新版本，也可以点击“跳过，开始游戏”直接进入游戏", 640, 109)
SKIP = word("跳过，开始游戏", 516, 48)
UPDATE = word("更新", 766, 50)
RESTART = word("游戏资源更新完毕，点击确定将为您自动重启游戏", 641, 345)
CONFIRM = word("确定", 640, 511)


class UpdateScreenTests(unittest.TestCase):
    def setUp(self):
        self.app = make_app()
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.ocr = Mock()
        self.stack.enter_context(patch.object(self.app, 'get_ocr', return_value=self.ocr))
        self.frame = self.stack.enter_context(patch.object(
            self.app, '_read_image', return_value=np.zeros((720, 1280, 3), np.uint8)))
        self.tap = self.stack.enter_context(patch.object(self.app, 'tap'))
        self.capture = self.stack.enter_context(patch.object(self.app, 'screenshot'))
        self.xml = self.stack.enter_context(patch.object(self.app, '_read_android_ui_xml', return_value=None))
        self.state = self.stack.enter_context(patch.object(self.app, 'read_game_update_system_state',
            return_value={"updating": False, "target_version": "12.2", "done": 1, "total": 1}))

    def test_refreshes_before_ocr_and_handles_both_prompts_despite_old_complete_manifest(self):
        frames = iter([
            ([VERSION, SKIP, UPDATE], []),
            ([word("游戏安装包检查 2.01%", 150, 110)], []),
            ([], [RESTART, CONFIRM]),
            ([], []),
        ])
        def capture(_path):
            bottom, full = next(frames)
            self.ocr.side_effect = lambda image, **_: (full if len(image) == 720 else bottom, None)

        self.capture.side_effect = capture
        self.assertTrue(self.app.wait_for_game_update(sleep_func=Mock()))
        self.assertEqual(self.capture.call_count, 4)
        self.assertEqual(self.tap.call_args_list, [
            call(766, 615, "确认游戏版本更新"), call(640, 511, "更新后重启游戏")])

    def test_unconfirmed_version_buttons_never_click_or_fall_through_to_login(self):
        for lines in ([VERSION, UPDATE], [VERSION, SKIP, UPDATE, UPDATE],
                      [VERSION, SKIP, word("更新", 766, 105)],
                      [VERSION, SKIP, word("更新", 766, 50, .45)]):
            with self.subTest(lines=lines):
                self.ocr.return_value = lines, None
                clock = Mock(side_effect=[0, 0, 1, 61])
                self.assertFalse(self.app.wait_for_game_update(
                    timeout_minutes=1, sleep_func=Mock(), monotonic_func=clock))
                self.tap.assert_not_called()

    def test_only_verified_restart_or_mandatory_update_is_pressed(self):
        for lines in ([CONFIRM], [RESTART, CONFIRM, CONFIRM], [RESTART, word("确定", 180, 511)],
                      [word("其他提示", 640, 345), word("更新", 766, 511)]):
            self.ocr.return_value = lines, None
            self.assertFalse(self.app.handle_game_update_prompt())
        self.tap.assert_not_called()
        self.ocr.return_value = [word("请更新后进入游戏", 640, 345), word("更新", 766, 511)], None
        self.assertTrue(self.app.handle_game_update_prompt())
        self.tap.assert_called_once_with(766, 511, "确认更新")

    def test_unsupported_canvas_and_disabled_updates_produce_no_actions(self):
        self.frame.return_value = np.zeros((360, 640, 3), np.uint8)
        self.assertIsNone(self.app.read_game_update_screen_progress())
        self.assertFalse(self.app.handle_game_update_prompt())
        self.app.settings = replace(self.app.settings, update_enabled=False)
        self.assertTrue(self.app.wait_for_game_update())
        self.xml.assert_not_called()
        self.capture.assert_not_called()
        self.ocr.assert_not_called()
        self.tap.assert_not_called()

    def test_android_update_and_open_are_limited_to_the_game_installer(self):
        def installer(title, message, button, package="com.android.packageinstaller"):
            return f"""<hierarchy>
                <node package="{package}" text="{title}"/>
                <node package="{package}" text="{message}" resource-id="{package}:id/{'install_success' if message == '已安装应用。' else 'message'}"/>
                <node package="{package}" text="{button}" resource-id="android:id/button1"
                      bounds="[872,439][1000,535]"/>
            </hierarchy>"""

        for xml in (installer("另一应用", "要更新此应用吗？", "更新"),
                    installer("王者荣耀", "其他提示", "打开"),
                    installer("王者荣耀", "已安装应用。", "打开", "other.package")):
            self.xml.return_value = xml
            self.assertFalse(self.app.handle_android_update_dialog())
        self.tap.assert_not_called()
        self.xml.return_value = installer("王者荣耀", "要更新此应用吗？", "更新")
        self.assertTrue(self.app.handle_android_update_dialog())
        self.xml.return_value = installer("王者荣耀", "已安装应用。", "打开")
        self.assertTrue(self.app.handle_android_update_dialog())
        self.assertEqual(self.tap.call_args_list, [
            call(936, 487, "确认系统更新"), call(936, 487, "更新后打开王者荣耀")])

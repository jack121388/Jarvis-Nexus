"""Regression tests for held keys during a desktop window change."""

import os
from types import SimpleNamespace
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QKeyEvent
from PySide6.QtWidgets import QApplication, QLineEdit, QMenu

from jarvis.desktop.shell.window import Window


class WindowKeysTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.state = SimpleNamespace(_repeat_owners={})
        self.old = QLineEdit()
        self.editor = QLineEdit()
        self.editor.show()
        self.editor.activateWindow()
        self.editor.setFocus()
        self.app.processEvents()
        self.assertIs(self.app.focusWidget(), self.editor)

    def tearDown(self):
        self.editor.close()
        self.old.close()
        self.app.processEvents()

    def route(self, target, key, kind=QEvent.KeyPress, *, repeat=False, scan=0, vk=0, mods=Qt.NoModifier):
        event = QKeyEvent(kind, key, mods, scan, vk, 0, "", repeat)
        return Window._redirected_repeat(self.state, target, event, kind)

    def test_backspace_does_not_follow_focus(self):
        self.route(self.old, Qt.Key_Backspace, scan=14)
        self.route(self.editor, Qt.Key_X, scan=45)
        self.route(self.editor, Qt.Key_X, QEvent.KeyRelease, scan=45)
        self.assertTrue(self.route(self.editor, Qt.Key_Backspace, repeat=True, scan=14))
        self.route(self.editor, Qt.Key_Backspace, QEvent.KeyRelease, scan=14)
        self.assertFalse(self.route(self.editor, Qt.Key_Backspace, scan=14))
        self.assertFalse(self.route(self.editor, Qt.Key_Backspace, repeat=True, scan=14))

    def test_shortcut_can_consume_press_before_widget_sees_it(self):
        self.route(self.old, Qt.Key_K, QEvent.ShortcutOverride, mods=Qt.ControlModifier)
        self.assertTrue(self.route(self.editor, Qt.Key_K, scan=37, repeat=True))
        self.route(self.editor, Qt.Key_K, QEvent.KeyRelease, scan=37)
        self.assertFalse(self.state._repeat_owners)

    def test_popup_receives_shifted_key_while_editor_keeps_focus(self):
        self.route(self.editor, Qt.Key_Exclam, mods=Qt.ShiftModifier)
        menu = QMenu(self.editor)
        menu.addAction("&1")
        menu.popup(QPoint(20, 20))
        try:
            self.app.processEvents()
            self.assertIs(self.app.activePopupWidget(), menu)
            self.assertTrue(self.route(menu, Qt.Key_1, repeat=True))
            self.route(menu, Qt.Key_1, QEvent.KeyRelease)
            self.assertFalse(self.state._repeat_owners)
        finally:
            menu.close()

    def test_changed_symbol_survives_missing_native_codes(self):
        for scan, vk in ((2, 0), (0, 18), (0, 0)):
            with self.subTest(scan=scan, vk=vk):
                self.state._repeat_owners.clear()
                self.route(self.old, Qt.Key_Exclam, mods=Qt.ShiftModifier, scan=scan, vk=vk)
                self.assertTrue(self.route(self.editor, Qt.Key_1, repeat=True))
                self.route(self.editor, Qt.Key_1, QEvent.KeyRelease)
                self.assertFalse(self.state._repeat_owners)

    def test_unrelated_release_does_not_claim_a_physical_key(self):
        self.route(self.old, Qt.Key_Exclam, scan=2, mods=Qt.ShiftModifier)
        self.route(self.editor, Qt.Key_X, QEvent.KeyRelease, repeat=True)
        self.route(self.editor, Qt.Key_X, QEvent.KeyRelease)
        self.assertTrue(self.route(self.editor, Qt.Key_1, scan=2, repeat=True))
        self.route(self.editor, Qt.Key_1, QEvent.KeyRelease, scan=2)
        self.assertFalse(self.state._repeat_owners)

    def test_shortcut_probe_cannot_reassign_a_held_symbol(self):
        self.route(self.old, Qt.Key_Exclam, scan=2, mods=Qt.ShiftModifier)
        self.route(self.editor, Qt.Key_X, QEvent.ShortcutOverride, repeat=True)
        self.route(self.editor, Qt.Key_X, repeat=True, scan=45)
        self.route(self.editor, Qt.Key_X, QEvent.KeyRelease, scan=45)
        self.assertTrue(self.route(self.editor, Qt.Key_1, scan=2, repeat=True))
        self.route(self.editor, Qt.Key_1, QEvent.KeyRelease, scan=2)
        self.assertFalse(self.state._repeat_owners)

    def test_releasing_one_symbol_preserves_other_held_keys(self):
        self.route(self.old, Qt.Key_A)
        self.route(self.old, Qt.Key_Exclam, mods=Qt.ShiftModifier)
        self.assertTrue(self.route(self.editor, Qt.Key_1, repeat=True))
        self.route(self.editor, Qt.Key_1, QEvent.KeyRelease)
        self.assertTrue(self.route(self.editor, Qt.Key_A, repeat=True))
        self.route(self.editor, Qt.Key_A, QEvent.KeyRelease)
        self.assertFalse(self.state._repeat_owners)

    def test_ordinary_repeats_still_reach_their_window(self):
        self.route(self.editor, Qt.Key_Exclam, mods=Qt.ShiftModifier)
        self.assertFalse(self.route(self.editor, Qt.Key_1, repeat=True))
        self.route(self.editor, Qt.Key_1, QEvent.KeyRelease)
        self.assertFalse(self.state._repeat_owners)


if __name__ == "__main__":
    unittest.main()

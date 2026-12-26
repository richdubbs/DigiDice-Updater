"""Exercise UI behavior against temporary drives; never writes to real devices."""
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
import threading
import time
import unittest
from unittest.mock import patch

from PIL import Image, ImageChops
import digidice_app as gui
import digidice_image
import digidice_ui
import digidice_update


class SourceUpdateTests(unittest.TestCase):
    def test_public_commits_are_reported_without_changing_the_checkout(self):
        local = "1" * 40
        remote = "2" * 40
        response = json.dumps({
            "status": "ahead",
            "ahead_by": 2,
            "behind_by": 0,
            "commits": [{"sha": "3" * 40}, {"sha": remote}],
            "merge_base_commit": {"sha": local},
        }).encode()
        with patch.object(digidice_update, "local_source_revision", return_value=local), \
                patch.object(digidice_update, "_get", return_value=response) as get:
            status = digidice_update.fetch_source_status()
        self.assertTrue(status.update_available)
        self.assertEqual(status.remote_revision, remote)
        get.assert_called_once_with(
            digidice_update.SOURCE_COMPARE_URL.format(revision=local))


class AppUpdateTests(unittest.TestCase):
    def test_the_replacement_starts_with_a_clean_environment(self):
        with tempfile.TemporaryDirectory() as temp:
            current, staged = Path(temp) / "app.exe", Path(temp) / "new.exe"
            current.write_bytes(b"old")
            staged.write_bytes(b"new")
            with patch.object(digidice_update, "is_frozen", return_value=True), \
                    patch.object(digidice_update.sys, "executable", str(current)), \
                    patch.object(digidice_update.subprocess, "Popen") as start:
                digidice_update.apply_app_update(str(staged))
            self.assertEqual(current.read_bytes(), b"new")
            self.assertEqual(start.call_args.args[0], [str(current)])
            self.assertEqual(start.call_args.kwargs["env"]["PYINSTALLER_RESET_ENVIRONMENT"], "1")


class GuidedUITests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.discovery = patch.object(gui.digidice_drive, "list_removable_drives", return_value=[])
        cls.host = patch.object(digidice_update, "base_url", return_value="")
        cls.discovery.start()
        cls.host.start()
        cls.app = gui.App()
        cls.app.root.after_cancel(cls.app._poll_id)
        cls.app._poll_id = None
        cls.app.root.withdraw()
        cls.app.root.report_callback_exception = lambda *args: cls.callback_errors.append(args)
        cls.callback_errors = []
        cls.drain()

    @classmethod
    def drain(cls, minimum=.25):
        deadline = time.monotonic() + 5
        until = time.monotonic() + minimum
        while cls.app.busy or cls.app.card_loading or time.monotonic() < until:
            cls.app.root.update()
            if time.monotonic() > deadline:
                raise AssertionError("UI job did not finish")
            time.sleep(.005)
        cls.app.root.update()

    @classmethod
    def tearDownClass(cls):
        cls.app.close()
        cls.host.stop()
        cls.discovery.stop()
        if cls.callback_errors:
            raise AssertionError(cls.callback_errors)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.base = Path(self.temp.name)
        self.drive = self.base / "card"
        self.drive.mkdir()
        a = self.app
        a.drive_map = {"Test DigiDice": str(self.drive)}
        a.drive_var.set("Test DigiDice")
        a.host = ""
        a.app_release = a.fw_release = a.remote_token = a.package = None
        a.source_status = None
        a.source_check_error = ""
        a.completed_drive = None
        a.online_busy = a.online_error = ""
        a.checked = False
        a.pending = []
        a.source = "file"
        a.render_previews()
        self.drain()

    def image(self, name, color="blue"):
        path = self.base / name
        Image.new("RGB", (650, 350), color).save(path)
        return str(path)

    def package(self):
        enc = self.base / "app.bin.enc"
        # A structurally valid sealed container is sufficient to test copying.
        enc.write_bytes(struct.pack("<I", 17) + bytes(range(16)) + b"x"*32)
        token = "0123456789abcdef0123456789abcdef"
        (self.base / "app.ver").write_text(token + "\n", encoding="ascii")
        return enc, token

    def test_file_update_and_repeat_confirmation(self):
        enc, token = self.package()
        a = self.app
        a.load_package(str(enc))
        self.drain()
        self.assertTrue(a.manual_update_btn.enabled)
        a.manual_update_btn.invoke()
        self.drain()
        self.assertEqual((self.drive / "app.bin.enc").read_bytes(), enc.read_bytes())
        self.assertEqual((self.drive / "app.ver").read_text().strip(), token)
        self.assertEqual(a.firmware_state.cget("text"), "Ready to restart")
        with patch.object(gui.messagebox, "askyesno", return_value=False) as question:
            a.update_device("file")
            question.assert_called_once()
        self.assertFalse(a.busy)

    def test_invalid_package_clears_previous_choice(self):
        enc, _ = self.package()
        a = self.app
        a.load_package(str(enc))
        self.drain()
        enc.write_bytes(b"broken")
        a.load_package(str(enc))
        self.drain()
        self.assertIsNone(a.package)
        self.assertFalse(a.manual_update_btn.enabled)
        self.assertTrue(a.log_open)
        self.assertIn("could not be loaded", a.file_state.cget("text"))

    def test_preview_matches_upload_crop_and_duplicates_are_skipped(self):
        path = self.image("art.png")
        with Image.open(path) as img:
            expected = digidice_image.resize_token(img)
            expected.thumbnail(gui.preview_size(), Image.Resampling.LANCZOS)
        bad = self.base / "bad.png"
        bad.write_text("not an image")
        self.app.add_images([path, path, str(bad)])
        self.drain()
        self.assertEqual(len(self.app.pending), 1)
        self.assertEqual(self.app.pending[0].preview.size, expected.size)
        self.assertIsNone(ImageChops.difference(self.app.pending[0].preview, expected).getbbox())
        self.assertEqual(len(self.app.preview_refs), 1)
        self.assertTrue(self.app.upload_btn.enabled)
        self.assertIn("1 skipped", self.app.status.cget("text"))

    def test_batch_upload_collisions_and_retry_retains_failure(self):
        first, second, lost = self.image("same.png"), self.image("same.jpg", "red"), self.image("lost.png")
        a = self.app
        a.add_images([first, second, lost])
        self.drain()
        os.remove(lost)
        a.upload_tokens()
        self.drain()
        self.assertEqual(sorted(p.name for p in (self.drive / "Tokens").iterdir()), ["same.jpg", "same_2.jpg"])
        for name in ("same.jpg", "same_2.jpg"):
            with Image.open(self.drive / "Tokens" / name) as img:
                self.assertEqual(img.size, (488, 681))
        self.assertEqual([p.path for p in a.pending], [lost])
        self.assertIn("Uploaded 2 of 3", a.status.cget("text"))
        self.image("lost.png")
        a.upload_tokens()
        self.drain()
        self.assertEqual(a.pending, [])
        self.assertFalse(a.upload_btn.enabled)

    def test_busy_blocks_competing_operations_but_allows_navigation(self):
        a = self.app
        gate = threading.Event()
        try:
            a.run_job("Test operation", lambda: gate.wait(3), lambda result: None)
            self.assertFalse(a.run_job("Second operation", lambda: None, lambda r: None))
            self.assertFalse(a.browse_images_btn.enabled)
            self.assertEqual(str(a.drive_combo.cget("state")), "disabled")
            a.show_screen(1)
            self.assertEqual(a.screens.active, 1)
            a.add_images([self.image("ignored.png")])
            self.assertEqual(a.pending, [])
        finally:
            gate.set()
            self.drain()
        self.assertTrue(a.browse_images_btn.enabled)

    def test_online_check_copy_and_card_comparison(self):
        enc, token = self.package()
        release = digidice_update.Release("2.0.0", "https://example.test/app.bin.enc", md5=hashlib.md5(enc.read_bytes()).hexdigest(), ver_url="https://example.test/app.ver", notes="Test release notes")
        a = self.app
        a.host = "https://example.test"
        source = digidice_update.SourceStatus("identical", "1"*40, "1"*40)
        with patch.object(digidice_update, "fetch_manifest", return_value=(None, release)), \
                patch.object(digidice_update, "_get", return_value=(token+"\n").encode()), \
                patch.object(digidice_update, "fetch_source_status", return_value=source):
            a.check_updates()
            self.drain()
        self.assertEqual(a.remote_token, token)
        self.assertIn("up to date", a.app_state.cget("text"))
        self.assertEqual(a.update_btn.text, "Update DigiDice Now!")
        def download(url, destination, **kwargs):
            data = enc.read_bytes() if url.endswith(".enc") else (token+"\n").encode()
            Path(destination).write_bytes(data)
            if kwargs.get("progress"):
                kwargs["progress"](len(data), len(data))
            return destination
        with patch.object(digidice_update, "cache_dir", return_value=str(self.base)), patch.object(digidice_update, "download", side_effect=download):
            a.update_btn.invoke()
            self.drain()
        self.assertEqual((self.drive / "app.bin.enc").read_bytes(), enc.read_bytes())
        self.assertEqual(a.update_btn.text, "Update copied!")

    def test_online_failure_recovers_and_manual_still_works(self):
        a = self.app
        a.host = "https://example.test"
        with patch.object(digidice_update, "fetch_manifest", side_effect=digidice_update.UpdateError("offline")):
            a.check_updates()
            self.drain()
        self.assertFalse(a.busy)
        self.assertTrue(a.update_btn.enabled)
        self.assertEqual(a.update_btn.text, "Try again")
        self.assertTrue(a.browse_update.enabled)
        self.assertIsNone(a.fw_release)

    def test_app_update_downloads_then_restarts(self):
        a = self.app
        a.app_release = digidice_update.Release("9.0.0", "https://example.test/app.exe")
        with patch.object(digidice_update, "is_frozen", return_value=True), patch.object(gui.messagebox, "askokcancel", return_value=True), patch.object(digidice_update, "staged_exe_path", return_value=str(self.base / "app.exe")), patch.object(digidice_update, "download") as download, patch.object(digidice_update, "apply_app_update") as apply, patch.object(a, "close") as close:
            a.update_app()
            self.drain()
            download.assert_called_once()
            apply.assert_called_once_with(str(self.base / "app.exe"))
            close.assert_called_once()

    def test_fast_navigation_and_button_keyboard_disabled_states(self):
        a = self.app
        for i in range(15):
            a.show_screen(i % 2)
        a.show_screen(1)
        self.drain()
        self.assertEqual(a.screens.active, 1)
        self.assertEqual(int(a.tokens_page.place_info()["x"]), 0)
        calls = []
        button = gui.Button(a.root, "Test", lambda: calls.append(1))
        try:
            button._key_press(None)
            button._key_press(None)
            button._key_release(None)
            self.assertEqual(calls, [1])
            button.set_enabled(False)
            button._key_press(None)
            button._key_release(None)
            button.invoke()
            self.assertEqual(calls, [1])
            button.set_enabled(True)
            button._hover(True)
            self.drain()
            self.assertNotEqual(button._fill, button.color)
        finally:
            button.destroy()

    def token(self, name, color="blue"):
        folder = self.drive / "Tokens"
        folder.mkdir(exist_ok=True)
        Image.new("RGB", (488, 681), color).save(folder / name, "JPEG")
        return folder / name

    def card_files(self):
        return sorted(p.name for p in (self.drive / "Tokens").iterdir())

    def pick(self, *names):
        a = self.app
        a.card_list.selection_clear(0, "end")
        for name in names:
            index = a.card_names.index(name)
            a.card_list.selection_set(index)
            a.card_list.activate(index)
        a._card_selected()
        self.drain()

    def reload(self):
        self.app.refresh_tokens()
        self.drain()

    def test_lists_the_cards_tokens_as_the_device_orders_them(self):
        a = self.app
        self.assertEqual(a.card_names, [])
        self.assertEqual(a.card_message.cget("text"), "No tokens on your DigiDice yet.")
        self.assertFalse(a.card_view.winfo_manager())
        for name in ("Zombie.jpg", "angel.JPEG", "Beast.jpg", "1_1 Soldier.jpg", "_x.jpg"):
            self.token(name)
        (self.drive / "Tokens" / "notes.txt").write_text("not a token")
        (self.drive / "Tokens" / "folder.jpg").mkdir()
        self.reload()
        self.assertEqual(a.card_names, ["1_1 Soldier.jpg", "_x.jpg", "angel.JPEG", "Beast.jpg", "Zombie.jpg"])
        self.assertEqual(list(a.card_list.get(0, "end")), a.card_names)
        self.assertTrue(a.card_view.winfo_manager())
        self.assertTrue(a.card_message.cget("text").startswith("5 tokens."))
        self.assertFalse(a.remove_btn.enabled)
        self.pick("Beast.jpg")
        self.assertTrue(a.remove_btn.enabled)
        self.assertIsNotNone(a.card_image)
        self.assertEqual(a.card_image.height(), gui.preview_size()[1])

    def test_an_unreadable_card_says_so_and_refresh_recovers(self):
        a = self.app
        self.token("a.jpg")
        with patch.object(gui.digidice_drive, "list_tokens", side_effect=OSError("device not ready")):
            self.reload()
        self.assertEqual(a.card_names, [])
        self.assertIn("Couldn't read", a.card_message.cget("text"))
        a.refresh_tokens_btn.invoke()
        self.drain()
        self.assertEqual(a.card_names, ["a.jpg"])

    def test_removal_asks_first_and_cancel_keeps_every_file(self):
        a = self.app
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            self.token(name)
        self.reload()
        self.pick("a.jpg", "c.jpg")
        self.assertEqual(a.remove_btn.text, "Remove 2 tokens…")
        with patch.object(gui.messagebox, "askyesno", return_value=False) as ask:
            a.remove_btn.invoke()
            self.drain()
        question = ask.call_args.args[1]
        for part in ("a.jpg", "c.jpg", "can't be undone", str(self.drive)):
            self.assertIn(part, question)
        self.assertNotIn("b.jpg", question)
        self.assertEqual(ask.call_args.kwargs["default"], gui.messagebox.NO)
        self.assertEqual(self.card_files(), ["a.jpg", "b.jpg", "c.jpg"])

    def test_confirmed_removal_deletes_only_the_selection_and_refreshes(self):
        a = self.app
        for name in ("a.jpg", "b.jpg", "c.jpg"):
            self.token(name)
        self.reload()
        self.pick("a.jpg", "c.jpg")   # c.jpg's preview has been read: it must still delete
        with patch.object(gui.messagebox, "askyesno", return_value=True):
            a.remove_btn.invoke()
            self.drain()
        self.assertEqual(self.card_files(), ["b.jpg"])
        self.assertEqual(a.card_names, ["b.jpg"])
        self.assertFalse(a.remove_btn.enabled)
        self.assertIsNone(a.card_image)
        self.assertIn("Removed 2 of 2 tokens", a.status.cget("text"))

    def test_a_file_that_will_not_delete_is_reported_and_the_rest_go(self):
        a = self.app
        for name in ("a.jpg", "b.jpg"):
            self.token(name)
        self.reload()
        self.pick("a.jpg", "b.jpg")
        real = gui.digidice_drive.remove_token
        def remove(drive, name):
            if name == "a.jpg":
                raise PermissionError("in use")
            real(drive, name)
        with patch.object(gui.messagebox, "askyesno", return_value=True), \
                patch.object(gui.digidice_drive, "remove_token", side_effect=remove):
            a.remove_btn.invoke()
            self.drain()
        self.assertEqual(a.card_names, ["a.jpg"])
        self.assertEqual(a.selected_tokens(), ["a.jpg"])
        self.assertIn("Removed 1 of 2 tokens", a.status.cget("text"))
        self.assertIn("in use", "\n".join(a.log_lines))

    def test_nothing_is_removed_if_the_card_changes_while_the_question_is_up(self):
        a = self.app
        self.token("a.jpg")
        other = self.base / "second-card"
        (other / "Tokens").mkdir(parents=True)
        (other / "Tokens" / "a.jpg").write_bytes(b"another card's")
        self.reload()
        self.pick("a.jpg")
        def swap(*args, **kwargs):
            a.drive_var.set(str(other))
            self.drain()
            return True
        with patch.object(gui.messagebox, "askyesno", side_effect=swap):
            a.remove_btn.invoke()
            self.drain()
        self.assertEqual(self.card_files(), ["a.jpg"])
        self.assertTrue((other / "Tokens" / "a.jpg").exists())
        self.assertIn("Nothing was removed", a.status.cget("text"))

    def test_list_follows_uploads_and_the_connection(self):
        a = self.app
        a.add_images([self.image("new.png")])
        self.drain()
        a.upload_tokens()
        self.drain()
        self.assertEqual(a.card_names, ["new.jpg"])
        a.drive_var.set("")
        self.drain()
        self.assertEqual(a.card_names, [])
        self.assertEqual(a.card_list.size(), 0)
        self.assertFalse(a.refresh_tokens_btn.enabled)
        self.assertIn("Connect your DigiDice", a.card_message.cget("text"))
        a.drive_var.set("Test DigiDice")
        self.drain()
        self.assertEqual(a.card_names, ["new.jpg"])
        self.token("added elsewhere.jpg")
        a.show_screen(0)
        a.show_screen(1)
        self.drain()
        self.assertEqual(a.card_names, ["added elsewhere.jpg", "new.jpg"])

    def test_token_removal_cannot_reach_outside_the_tokens_folder(self):
        self.token("a.jpg")
        outside = self.drive / "keep.jpg"
        outside.write_bytes(b"keep")
        for name in ("../keep.jpg", "..\\keep.jpg", str(outside), "app.ver", ""):
            with self.assertRaises(ValueError, msg=name):
                gui.digidice_drive.remove_token(str(self.drive), name)
        self.assertTrue(outside.exists())

    def test_window_follows_the_displays_scaling_and_stays_on_the_screen(self):
        for scale, screen, expected in (
                (1.0, (1920, 1080), [(760, 440), (700, 420)]),
                (1.5, (1366, 768), [(1140, 618), (1050, 618)]),
                (2.5, (3840, 2160), [(1900, 1100), (1750, 1050)])):
            with patch.object(digidice_ui, "_scale", scale):
                self.assertEqual(gui.window_sizes(*screen), expected)

    def test_buttons_are_wide_enough_for_their_captions(self):
        def buttons(widget):
            for child in widget.winfo_children():
                if isinstance(child, gui.Button) and child.pack_info()["fill"] == "none":
                    yield child
                yield from buttons(child)
        found = list(buttons(self.app.root))
        self.assertGreater(len(found), 8)
        for button in found:
            icon = digidice_ui.px(36) if button.text.startswith("↑") else 0
            caption = button.text[1:].strip() if icon else button.text
            self.assertLessEqual(button._font.measure(caption) + icon, int(button.cget("width")), button.text)

    def test_missing_drive_disables_writes_and_offline_is_clear(self):
        a = self.app
        a.drive_var.set("")
        self.drain()
        self.assertFalse(a.update_btn.enabled)
        self.assertFalse(a.upload_btn.enabled)
        self.assertEqual(a.update_btn.text, "Online updates unavailable")
        self.assertIn("More options", a.update_hint.cget("text"))

    def test_one_button_checks_without_a_device_then_offers_install_on_connection(self):
        a = self.app
        a.host = "https://example.test"
        a.drive_var.set("")
        self.drain()
        release = digidice_update.Release("2.0", "https://example.test/app.bin.enc")
        source = digidice_update.SourceStatus("identical", "1"*40, "1"*40)
        self.assertEqual(a.update_btn.text, "Get the latest update")
        with patch.object(digidice_update, "fetch_manifest", return_value=(None, release)) as check, \
                patch.object(digidice_update, "fetch_firmware_token", return_value="a"*32), \
                patch.object(digidice_update, "fetch_source_status", return_value=source), \
                patch.object(digidice_update, "download") as download:
            a.update_btn.invoke()
            self.assertFalse(a.update_btn.enabled)
            a.update_btn.invoke()  # Double-click cannot start a second request.
            self.drain()
            check.assert_called_once()
            download.assert_not_called()
        self.assertEqual(a.update_btn.text, "Please Connect DigiDice!")
        self.assertEqual(a.update_btn.color, gui.ORANGE)
        a._drives_found([gui.digidice_drive.DriveInfo(str(self.drive), "DigiDice", True)])
        self.drain()
        self.assertEqual(a.update_btn.text, "Update DigiDice Now!")
        a._drives_found([])
        self.drain()
        self.assertEqual(a.update_btn.text, "Please Connect DigiDice!")

    def test_matching_card_and_missing_release_never_offer_installation(self):
        a = self.app
        a.host = "https://example.test"
        a.checked = True
        a.sync()
        self.assertEqual(a.firmware_state.cget("text"), "No update published yet")
        a.fw_release = digidice_update.Release("2.0", "https://example.test/app.bin.enc")
        a.remote_token = "a"*32
        (self.drive / "app.ver").write_text(a.remote_token)
        a.sync()
        self.assertEqual(a.firmware_state.cget("text"), "DigiDice is up to date")
        self.assertEqual(a.update_btn.text, "Check again")

    def test_detection_does_not_guess_between_devices_or_choose_unrelated_usb(self):
        a = self.app
        a.drive_var.set("")
        a._drives_found([gui.digidice_drive.DriveInfo(str(self.drive), "Other USB", False)])
        self.assertIsNone(a.resolve_drive())
        other = self.base / "second-card"
        other.mkdir()
        a._drives_found([
            gui.digidice_drive.DriveInfo(str(self.drive), "DigiDice A", True),
            gui.digidice_drive.DriveInfo(str(other), "DigiDice B", True)])
        self.assertIsNone(a.resolve_drive())

    def test_bad_firmware_token_is_retryable_and_does_not_offer_install(self):
        a = self.app
        a.host = "https://example.test"
        a.sync()
        release = digidice_update.Release("2.0", "https://example.test/app.bin.enc")
        with patch.object(digidice_update, "fetch_manifest", return_value=(None, release)), \
                patch.object(digidice_update, "fetch_firmware_token", side_effect=digidice_update.UpdateError("bad token")):
            a.update_btn.invoke()
            self.drain()
        self.assertFalse(a.checked)
        self.assertIsNone(a.fw_release)
        self.assertEqual(a.update_btn.text, "Try again")

    def test_failed_download_keeps_card_unchanged_and_allows_retry(self):
        a = self.app
        a.host = "https://example.test"
        a.checked = True
        a.fw_release = digidice_update.Release("2.0", "https://example.test/app.bin.enc")
        a.remote_token = "a"*32
        a.sync()
        with patch.object(digidice_update, "cache_dir", return_value=str(self.base)), \
                patch.object(digidice_update, "download", side_effect=digidice_update.UpdateError("offline")):
            a.update_btn.invoke()
            self.drain()
        self.assertFalse((self.drive / "app.bin.enc").exists())
        self.assertEqual(a.update_btn.text, "Try again")
        self.assertTrue(a.update_btn.enabled)

    def test_online_install_refuses_a_pair_that_changed_while_downloading(self):
        enc, token = self.package()
        a = self.app
        a.host = "https://example.test"
        a.checked = True
        a.fw_release = digidice_update.Release("2.0", "https://example.test/app.bin.enc",
                                               ver_url="https://example.test/app.ver")
        a.remote_token = "b"*32   # what the check saw; the download brings back `token`
        a.sync()
        def download(url, destination, **kwargs):
            data = enc.read_bytes() if url.endswith(".enc") else (token+"\n").encode()
            Path(destination).write_bytes(data)
            return destination
        with patch.object(digidice_update, "cache_dir", return_value=str(self.base)), \
                patch.object(digidice_update, "download", side_effect=download):
            a.update_btn.invoke()
            self.drain()
        self.assertFalse((self.drive / "app.bin.enc").exists())
        self.assertFalse((self.drive / "app.ver").exists())
        self.assertEqual(a.update_btn.text, "Try again")
        self.assertIn("changed on the server", "\n".join(a.log_lines))

    def test_manifest_token_pins_the_published_app_ver(self):
        manifest = "https://example.test/version.json"
        release = digidice_update._release_from(
            {"version": "2.0", "url": "app.bin.enc", "token": "A"*32}, manifest, "firmware")
        self.assertEqual(release.token, "a"*32)
        self.assertEqual(release.ver_url, "https://example.test/app.ver")
        with patch.object(digidice_update, "_get", return_value=("a"*32 + "\n").encode()):
            self.assertEqual(digidice_update.fetch_firmware_token(release), "a"*32)
        with patch.object(digidice_update, "_get", return_value=("b"*32 + "\n").encode()), \
                self.assertRaises(digidice_update.UpdateError):
            digidice_update.fetch_firmware_token(release)
        with self.assertRaises(digidice_update.UpdateError):
            digidice_update._release_from({"version": "2.0", "url": "x", "token": "nope"}, manifest, "firmware")
        # Manifests published before the token existed still work.
        old = digidice_update._release_from({"version": "2.0", "url": "app.bin.enc"}, manifest, "firmware")
        self.assertIsNone(old.token)

    def test_sidebar_hides_secondary_controls_and_removes_step_sections(self):
        a = self.app
        a.show_screen(0)
        self.drain()
        self.assertFalse(a.options_page.winfo_manager())
        self.assertFalse(hasattr(a, "update_steps"))
        self.assertFalse(hasattr(a, "token_steps"))
        self.assertFalse(hasattr(a, "check_btn"))
        self.assertFalse(hasattr(a, "notes_btn"))
        self.assertTrue(a.nav_updates.selected)
        a.nav_options.invoke()
        self.drain()
        self.assertEqual(a.screens.active, 2)
        self.assertTrue(a.nav_options.selected)


if __name__ == "__main__":
    unittest.main(verbosity=2)

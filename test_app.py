import hashlib
import http.client
import io
import json
import lzma
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import tempfile
import threading
import time
import unittest
from unittest import mock
from urllib.error import HTTPError, URLError

import app


BLANK = """Media current: BD-R sequential recording
Media status : is blank
Media space  : 12219392s
"""


class HTTPResourceLimitTests(unittest.TestCase):
    def test_read_deadline_does_not_restart_on_progress(self):
        connection = mock.Mock()
        connection.recv_into.return_value = 1
        with mock.patch.object(app.time, "monotonic", side_effect=[0, 3, 7, 10, 11, 12]):
            reader = app.RequestReader(connection, 10)
            buffer = bytearray(16)
            self.assertEqual(reader.readinto(buffer), 1)
            self.assertEqual(reader.readinto(buffer), 1)
            with self.assertRaises(TimeoutError):
                reader.readinto(buffer)
            reader.start_deadline()
            self.assertEqual(reader.readinto(buffer), 1)
        self.assertEqual(connection.recv_into.call_count, 3)
        self.assertEqual(connection.settimeout.call_args_list,
                         [mock.call(7), mock.call(10), mock.call(3), mock.call(10),
                          mock.call(9), mock.call(10)])

    def test_handler_admission_releases_slots_on_completion_and_start_failure(self):
        class SingleHandlerServer(app.BoundedHTTPServer):
            max_handlers = 1

        with SingleHandlerServer(("127.0.0.1", 0), app.Handler, bind_and_activate=False) as server:
            with (mock.patch.object(app.ThreadingHTTPServer, "process_request") as start,
                  mock.patch.object(server, "finish_request"),
                  mock.patch.object(server, "shutdown_request") as close):
                active, excess = object(), object()
                address = ("127.0.0.1", 12345)
                server.process_request(active, address)
                server.process_request(excess, address)
                start.assert_called_once_with(active, address)
                close.assert_called_once_with(excess)
                server.process_request_thread(active, address)

                start.side_effect = RuntimeError("could not start worker")
                with self.assertRaises(RuntimeError):
                    server.process_request(excess, address)
                start.side_effect = None
                server.process_request(excess, address)
                self.assertEqual(start.call_count, 3)
                server.process_request_thread(excess, address)


class RecoveryMetadataTests(unittest.TestCase):
    def test_extended_header_limit_is_checked_before_reading(self):
        for kind in (tarfile.XHDTYPE, tarfile.XGLTYPE, tarfile.SOLARIS_XHDTYPE,
                     tarfile.GNUTYPE_LONGNAME, tarfile.GNUTYPE_LONGLINK):
            with self.subTest(kind=kind):
                member = app.RecoveryTarInfo()
                member.type = kind
                member.size = app.RECOVERY_HEADER_LIMIT + 1
                archive = mock.Mock()
                with self.assertRaisesRegex(RuntimeError, "extended header exceeds"):
                    member._proc_member(archive)
                archive.fileobj.read.assert_not_called()

    def test_extended_metadata_budget_is_cumulative_across_members(self):
        regular = app.RecoveryTarInfo()
        extension = app.RecoveryTarInfo()
        extension.type = tarfile.XHDTYPE
        extension.size = 1
        archive = mock.Mock(recovery_metadata=0, recovery_extensions=0)
        with (mock.patch.object(app, "RECOVERY_METADATA_LIMIT", 2 * tarfile.BLOCKSIZE),
              mock.patch.object(tarfile.TarInfo, "_proc_member") as parse):
            extension._proc_member(archive)
            regular._proc_member(archive)
            with self.assertRaisesRegex(RuntimeError, "extended metadata limit"):
                extension._proc_member(archive)
            self.assertEqual(parse.call_count, 2)


class BackupTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.source = self.root / "source"
        self.source.mkdir()
        (self.source / "hello.txt").write_text("Backup test\n", encoding="utf-8")
        self.work = self.root / "work"
        self.work.mkdir()
        self.config = self.root / "config"
        self.config.mkdir()
        self.home = self.root / "gnupg"
        self.home.mkdir(mode=0o700)
        self.env = mock.patch.dict(os.environ, {"GNUPGHOME": str(self.home),
                                               "TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""})
        self.env.start()
        self.addCleanup(self.env.stop)
        work_patch = mock.patch.object(app, "WORK", self.work)
        work_patch.start()
        self.addCleanup(work_patch.stop)
        config_patch = mock.patch.object(app, "CONFIG", self.config)
        config_patch.start()
        self.addCleanup(config_patch.stop)
        app.cancel_requested.clear()
        app.update(running=False, waiting_for_disc=False, cancel_requested=False,
                   phase="Idle", job_log=[])
        self.addCleanup(app.cancel_requested.clear)
        self.addCleanup(self.tmp.cleanup)

    def test_preflight_reports_space_and_drive_errors(self):
        app.update(running=False)
        with (mock.patch.object(app, "SOURCE", self.source),
              mock.patch.object(app.shutil, "disk_usage", return_value=mock.Mock(free=100)),
              mock.patch.object(app, "read_disc_info", return_value={"available_bytes": 100_000_000})):
            result = app.preflight("backup", "25")
            source = len(b"Backup test\n")
            self.assertEqual(result["source_bytes"], source)
            self.assertEqual(result["work_free_bytes"], 100)
            self.assertEqual(result["estimated_work_bytes"], source + 2 * (source + app.ISO_OVERHEAD_RESERVE))
            self.assertTrue(result["drive_ready"])
            self.assertGreater(result["estimated_work_bytes"], result["work_free_bytes"])
        with (mock.patch.object(app, "SOURCE", self.root / "missing"),
              mock.patch.object(app.shutil, "disk_usage", side_effect=OSError("disk unavailable")),
              mock.patch.object(app, "read_disc_info", side_effect=RuntimeError("no drive"))):
            result = app.preflight("backup", "25")
            self.assertIn("disk unavailable", result["work_error"])
            self.assertIn("not available", result["source_error"])
            self.assertIn("no drive", result["drive_error"])
            self.assertIsNone(result["estimated_work_bytes"])
        with (mock.patch.object(app, "check_device"),
              mock.patch.object(app, "run") as run):
            result = app.preflight("recovery")
            self.assertTrue(result["drive_ready"])
            self.assertIsNone(result["estimated_work_bytes"])
            run.assert_called_once_with(["xorriso", "-indev", app.DEVICE, "-toc"])
        app.update(running=True)
        try:
            with self.assertRaisesRegex(RuntimeError, "in use"):
                app.preflight("recovery")
        finally:
            app.update(running=False)

    def test_archive_roundtrip_unencrypted_and_encrypted(self):
        for password in ("", "a long passphrase"):
            archive = self.root / ("encrypted.gpg" if password else "plain.xz")
            with mock.patch.object(app, "SOURCE", self.source):
                app.create_archive(archive, password)
            if password:
                plain = subprocess.run(
                    ["gpg", "--batch", "--pinentry-mode", "loopback", "--passphrase-fd", "0", "--decrypt", str(archive)],
                    input=(password + "\n").encode(), stdout=subprocess.PIPE, stderr=subprocess.PIPE, check=True,
                ).stdout
                archive = self.root / "decrypted.xz"
                archive.write_bytes(plain)
            with tarfile.open(archive, "r:xz") as tar:
                self.assertEqual(tar.extractfile("./hello.txt").read(), b"Backup test\n")

    def test_media_checks(self):
        self.assertEqual(app.media_space(BLANK), 12219392 * 2048)
        for report in (
            BLANK.replace("BD-R", "DVD-R"),
            BLANK.replace("is blank", "is appendable"),
            BLANK.replace("Media space", "Unknown space"),
        ):
            with self.assertRaises(RuntimeError):
                app.media_space(report)

    def test_rewritable_media_overwrite_requires_confirmation(self):
        written = BLANK.replace("BD-R sequential recording", "BD-RE").replace("is blank", "is written , is appendable")
        with self.assertRaisesRegex(RuntimeError, "not reported as blank"):
            app.media_space(written)
        self.assertEqual(app.media_space(written, allow_overwrite=True), 12219392 * 2048)
        with mock.patch.object(app, "overwrite_ok", True):
            self.assertEqual(app.media_space(written), 12219392 * 2048)
            self.assertIn("overwritten", app.state["drive_warning"])
            with self.assertRaisesRegex(RuntimeError, "not reported as blank"):
                app.media_space(written.replace("BD-RE", "BD-R sequential recording"))

    def test_telegram_notification_request_and_errors(self):
        config = {"TELEGRAM_BOT_TOKEN": "123:test_token", "TELEGRAM_CHAT_ID": "-100123"}
        response = mock.MagicMock()
        response.__enter__.return_value.read.return_value = b'{"ok": true}'
        with (mock.patch.dict(os.environ, config),
              mock.patch.object(app, "urlopen", return_value=response) as urlopen):
            app.send_telegram_notification("backup", "completed")
            request = urlopen.call_args.args[0]
            self.assertEqual(request.full_url, "https://api.telegram.org/bot123:test_token/sendMessage")
            self.assertEqual(json.loads(request.data),
                             {"chat_id": "-100123", "text": "Blu-ray Backup: backup completed."})
            self.assertEqual(urlopen.call_args.kwargs["timeout"], 10)
        with mock.patch.dict(os.environ, config):
            for failure in (HTTPError("https://example/bot123:test_token", 403, "Forbidden", {}, None),
                            URLError("network unavailable")):
                with mock.patch.object(app, "urlopen", side_effect=failure):
                    with self.assertRaises(RuntimeError) as error:
                        app.send_telegram_notification("recovery", "failed")
                    self.assertNotIn("test_token", str(error.exception))
            response.__enter__.return_value.read.return_value = b'{"ok": false}'
            with mock.patch.object(app, "urlopen", return_value=response):
                with self.assertRaisesRegex(RuntimeError, "rejected"):
                    app.send_telegram_notification("recovery", "failed")

    def test_notification_job_lifecycle(self):
        config = {"TELEGRAM_BOT_TOKEN": "123:test_token", "TELEGRAM_CHAT_ID": "123"}
        with (mock.patch.dict(os.environ, config),
              mock.patch.object(app, "send_telegram_notification") as send):
            with mock.patch.object(app, "SOURCE", self.root / "missing"):
                app.update(running=True, notification_status="pending")
                app.backup("25", "", "set", True)
            self.assertEqual(send.call_args.args[:2], ("backup", "failed"))
            self.assertEqual(app.state["phase"], "Failed")
            self.assertEqual(app.state["notification_status"], "sent")
            self.assertFalse(app.state["running"])
        with (mock.patch.dict(os.environ, config),
              mock.patch.object(app, "send_telegram_notification", side_effect=RuntimeError("network error"))):
            app.update(running=True, phase="Complete", notification_status="pending")
            app.finish_job("recovery", True)
            self.assertEqual(app.state["phase"], "Complete")
            self.assertEqual(app.state["notification_status"], "failed")
            self.assertIn("network error", app.state["notification_message"])
            self.assertFalse(app.state["running"])
        with mock.patch.object(app, "send_telegram_notification") as send:
            app.update(running=True, phase="Complete", notification_status="off")
            app.finish_job("recovery", False)
            send.assert_not_called()

    def test_persistent_telegram_settings_and_event_selection(self):
        events = {event: event == "backup_complete" for event in app.TELEGRAM_EVENTS}
        settings = {"token": "123:test_token", "chat_id": "-123", "enabled": True, "events": events}
        app.save_telegram_settings(settings)
        saved = self.config / "telegram-settings.json"
        self.assertEqual(saved.stat().st_mode & 0o777, 0o600)
        self.assertEqual(app.load_telegram_settings()["events"], events)
        public = app.public_telegram_settings(app.load_telegram_settings())
        self.assertTrue(public["has_token"])
        self.assertNotIn("test_token", json.dumps(public))
        env = dict(os.environ, WORK_DIR=str(self.work), CONFIG_DIR=str(self.config),
                   PYTHONPATH=str(Path(app.__file__).parent))
        restored = subprocess.run(
            ["python3", "-c", "import app,json; print(json.dumps(app.public_telegram_settings(app.load_telegram_settings())))"],
            env=env, capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(restored.stdout), public)
        with mock.patch.object(app, "send_telegram_notification") as send:
            for selected in app.TELEGRAM_EVENTS:
                settings["events"] = {event: event == selected for event in app.TELEGRAM_EVENTS}
                app.save_telegram_settings(settings)
                for job_type, phase in (("backup", "Complete"), ("backup", "Failed"),
                                        ("recovery", "Complete"), ("recovery", "Failed")):
                    send.reset_mock()
                    app.update(running=True, phase=phase, notification_status="pending")
                    app.finish_job(job_type, True)
                    should_send = f"{job_type}_{phase.lower()}" == selected
                    self.assertEqual(send.called, should_send)
                    self.assertEqual(app.state["notification_status"], "sent" if should_send else "off")
        settings["token"] = ""
        settings["events"] = {event: True for event in app.TELEGRAM_EVENTS}
        app.save_telegram_settings(settings)
        self.assertEqual(app.load_telegram_settings()["token"], "123:test_token")
        settings.update(enabled=False, clear_token=True)
        app.save_telegram_settings(settings)
        self.assertFalse(app.load_telegram_settings()["token"])
        with mock.patch.object(app, "send_telegram_notification") as send:
            app.update(running=True, phase="Complete")
            app.finish_job("recovery", True)
            send.assert_not_called()
        settings.update(enabled=True)
        with self.assertRaisesRegex(ValueError, "valid bot token"):
            app.save_telegram_settings(settings)
        self.assertFalse(app.load_telegram_settings()["enabled"])

    def test_existing_settings_migrate_to_config_without_overwriting(self):
        events = {event: event == "recovery_complete" for event in app.TELEGRAM_EVENTS}
        legacy = {"token": "123:test_token", "chat_id": "123", "enabled": True, "events": events}
        legacy_path = self.work / "telegram-settings.json"
        legacy_path.write_text(json.dumps(legacy))
        migrated = app.load_telegram_settings()
        self.assertEqual(migrated["events"], events)
        config_path = self.config / "telegram-settings.json"
        self.assertEqual(json.loads(config_path.read_text()), legacy)
        self.assertEqual(config_path.stat().st_mode & 0o777, 0o600)
        self.assertTrue(legacy_path.exists())
        legacy["events"] = {event: False for event in app.TELEGRAM_EVENTS}
        legacy_path.write_text(json.dumps(legacy))
        self.assertEqual(app.load_telegram_settings()["events"], events)

    def test_backup_history_persists_and_marks_interrupted_jobs(self):
        complete = app.start_backup_history("same-set")
        app.update_backup_history(complete, 3, 3, "Complete")
        failed = app.start_backup_history("same-set")
        app.update_backup_history(failed, 3, 1, "Failed")
        interrupted = app.start_backup_history("unfinished")
        app.update_backup_history(interrupted, 2, 1)
        env = dict(os.environ, CONFIG_DIR=str(self.config), PYTHONPATH=str(Path(app.__file__).parent))
        subprocess.run(["python3", "-c", "import app; app.interrupt_running_backups()"],
                       env=env, check=True)
        history = app.list_backup_history()
        self.assertEqual([(row["set_id"], row["outcome"], row["discs_verified"], row["discs_total"])
                          for row in history],
                         [("unfinished", "Interrupted", 1, 2), ("same-set", "Failed", 1, 3),
                          ("same-set", "Complete", 3, 3)])
        self.assertTrue(all(row["started_at"] and row["finished_at"] for row in history))
        self.assertEqual((self.config / "backup-history.sqlite3").stat().st_mode & 0o777, 0o600)
        with self.assertRaisesRegex(RuntimeError, "record is missing"):
            app.update_backup_history(99999, None, 0)

    def test_source_size_counts_nested_regular_files_without_following_symlinks(self):
        nested = self.source / "nested"
        nested.mkdir()
        (nested / "data").write_bytes(b"12345")
        (self.source / "file-link").symlink_to(nested / "data")
        (self.source / "dir-link").symlink_to(nested, target_is_directory=True)
        with mock.patch.object(app, "SOURCE", self.source):
            self.assertEqual(app.source_size(), len(b"Backup test\n") + 5)
        with mock.patch.object(app, "SOURCE", self.root / "missing"):
            with self.assertRaises(RuntimeError):
                app.source_size()

    @unittest.skipUnless(shutil.which("xorriso"), "xorriso required")
    def test_full_job_and_size_guard(self):
        disc = self.root / "disc"
        original_run = app.run
        burned = []

        def fake_drive(args):
            if "-outdev" in args:
                return BLANK
            if "cdrecord" in args:
                burned.append(True)
                return original_run(["xorriso", "-as", "cdrecord", f"dev=stdio:{disc}", "-nopad", args[-1]])
            if "-eject" in args:
                raise RuntimeError("ejection not supported")
            return original_run(args)

        history_id = app.start_backup_history("test")
        app.update(running=True, discs_written=0, discs_total=None, drive_warning="")
        with (mock.patch.object(app, "SOURCE", self.source),
              mock.patch.object(app, "WORK", self.work),
              mock.patch.object(app, "DEVICE", str(disc)),
              mock.patch.object(app, "check_device"),
              mock.patch.object(app, "run", side_effect=fake_drive)):
            app.backup("25", "test passphrase", "test", False, history_id, True)
            self.assertEqual(app.state["phase"], "Complete", app.state["message"])
            self.assertEqual(app.state["discs_written"], 1)
            self.assertIn("ejection not supported", app.state["drive_warning"])
            self.assertEqual(app.search_catalog("hello.txt")["results"][0]["backup_id"], history_id)
            self.assertEqual(len(burned), 1)
            extracted = self.root / "extracted"
            original_run(["xorriso", "-osirrox", "on", "-indev", str(disc), "-extract", "/", str(extracted)])
            result = subprocess.run(["sha256sum", "-c", "SHA256SUMS.000001"], cwd=extracted, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            (extracted / "backup.tar.xz.gpg").write_bytes((extracted / "backup.part000001").read_bytes())
            result = subprocess.run(["sha256sum", "-c", "ARCHIVE.SHA256"], cwd=extracted, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            with mock.patch.dict(app.CAPACITIES, {"25": 1}):
                app.backup("25", "")
            self.assertEqual(app.state["phase"], "Failed")
            self.assertIn("too small", app.state["message"])
            self.assertEqual(len(burned), 1)
            self.assertEqual(list(self.work.iterdir()), [])
            with mock.patch.object(app, "media_space", return_value=1):
                app.backup("25", "")
            self.assertEqual(app.state["phase"], "Failed")
            self.assertIn("too small", app.state["message"])
            self.assertEqual(len(burned), 1)

    def test_multi_disc_parts_restore_and_verification_failure(self):
        data = bytes(range(250)) + bytes(range(100))
        disc = self.root / "disc"
        for fail_on_second in (False, True):
            contents = []
            waits = []
            burns = []
            volume_labels = []
            passphrases = []

            def fake_run(args):
                if "-outdev" in args:
                    return BLANK
                if "mkisofs" in args:
                    volume_labels.append(args[args.index("-V") + 1])
                    content = Path(args[-1])
                    files = {path.name: path.read_bytes() for path in content.iterdir()}
                    contents.append(files)
                    part = next(value for name, value in files.items() if name.startswith("backup.part"))
                    Path(args[args.index("-o") + 1]).write_bytes(part + b"ISO")
                    return ""
                if "cdrecord" in args:
                    burns.append(1)
                    disc.write_bytes(Path(args[-1]).read_bytes())
                    if fail_on_second and len(burns) == 2:
                        disc.write_bytes(b"X" * disc.stat().st_size)
                    return ""
                self.fail(f"Unexpected command: {args}")

            def fake_wait(number, total, image_size, reason=""):
                self.assertEqual(app.state["discs_written"], number - 1)
                waits.append((number, total))

            def fake_archive(path, passphrase):
                passphrases.append(passphrase)
                path.write_bytes(data)

            app.update(running=True, discs_written=0, discs_total=None, waiting_for_disc=False,
                       history_error="")
            history_id = app.start_backup_history("4-12-2026")
            with (mock.patch.object(app, "SOURCE", self.source),
                  mock.patch.object(app, "WORK", self.work),
                  mock.patch.object(app, "DEVICE", str(disc)),
                  mock.patch.object(app, "check_device"),
                  mock.patch.object(app, "create_archive", side_effect=fake_archive),
                  mock.patch.object(app, "catalog_archive"),
                  mock.patch.object(app, "run", side_effect=fake_run),
                  mock.patch.object(app, "media_space", return_value=200),
                  mock.patch.object(app, "wait_for_disc", side_effect=fake_wait),
                  mock.patch.object(app, "BURN_HEADROOM", 4),
                  mock.patch.object(app, "ISO_OVERHEAD_RESERVE", 32),
                  mock.patch.dict(app.CAPACITIES, {"25": 200})):
                app.backup("25", "test passphrase", "4-12-2026", False, history_id)

            self.assertEqual(app.state["discs_total"], 3)
            self.assertEqual(waits, [(2, 3)] if fail_on_second else [(2, 3), (3, 3)])
            self.assertEqual(app.state["discs_written"], 1 if fail_on_second else 3)
            self.assertEqual(app.state["phase"], "Failed" if fail_on_second else "Complete")
            if fail_on_second:
                self.assertIn("read-back SHA-256 does not match", app.state["message"])
            history = app.list_backup_history()[0]
            self.assertEqual(history["outcome"], "Failed" if fail_on_second else "Complete")
            self.assertEqual(history["discs_verified"], 1 if fail_on_second else 3)
            self.assertEqual(history["discs_total"], 3)
            self.assertTrue(history["finished_at"])
            self.assertEqual(passphrases, ["test passphrase"])
            self.assertEqual(volume_labels, [
                f"4-12-2026_D{number:06d}T000003" for number in range(1, len(volume_labels) + 1)
            ])
            if not fail_on_second:
                parts = []
                for number, files in enumerate(contents, 1):
                    part_name = f"backup.part{number:06d}"
                    parts.append(files[part_name])
                    self.assertEqual(
                        files["DISC-ID.txt"].decode(),
                        f"Backup set: 4-12-2026\nDisc: {number} out of 3\n"
                        f"Volume label: 4-12-2026_D{number:06d}T000003\n",
                    )
                    self.assertEqual(files[f"SHA256SUMS.{number:06d}"].decode(),
                                     f"{hashlib.sha256(files[part_name]).hexdigest()}  {part_name}\n")
                    self.assertEqual(files["ARCHIVE.SHA256"].decode(),
                                     f"{hashlib.sha256(data).hexdigest()}  backup.tar.xz.gpg\n")
                self.assertEqual(b"".join(parts), data)
            self.assertEqual(list(self.work.iterdir()), [])

    def test_cancel_during_burn_verifies_disc_and_cleans_up(self):
        disc = self.root / "disc"
        data = b"example archive"
        calls = []

        def fake_run(args):
            if "-outdev" in args:
                return BLANK
            if "mkisofs" in args:
                Path(args[args.index("-o") + 1]).write_bytes(b"image")
            elif "cdrecord" in args:
                disc.write_bytes(b"image")
                app.cancel_requested.set()
                calls.append("burned")
            elif "-eject" in args:
                calls.append("ejected")
            return ""

        def fake_archive(path, password):
            path.write_bytes(data)

        history_id = app.start_backup_history("set")
        app.update(running=True, discs_written=0, discs_total=None, backup_set_id="set",
                   waiting_for_disc=False, history_error="")
        with (mock.patch.object(app, "SOURCE", self.source),
              mock.patch.object(app, "DEVICE", str(disc)),
              mock.patch.object(app, "check_device"),
              mock.patch.object(app, "run", side_effect=fake_run),
              mock.patch.object(app, "create_archive", side_effect=fake_archive),
              mock.patch.object(app, "catalog_archive"),
              mock.patch.object(app, "media_space", return_value=200),
              mock.patch.object(app, "BURN_HEADROOM", 4),
              mock.patch.object(app, "ISO_OVERHEAD_RESERVE", 32),
              mock.patch.dict(app.CAPACITIES, {"25": 200})):
            app.backup("25", "", "set", False, history_id, True)
        self.assertEqual(calls, ["burned", "ejected"])
        self.assertEqual(app.state["phase"], "Cancelled")
        self.assertEqual(app.state["discs_written"], 1)
        self.assertEqual(app.list_backup_history()[0]["outcome"], "Cancelled")
        self.assertEqual(list(self.work.iterdir()), [])

    def test_disc_reminder_settings_and_cancelled_wait(self):
        config = {"enabled": True, "token": "123:fixture", "chat_id": "123",
                  "events": {name: True for name in app.TELEGRAM_EVENTS[:4]}}
        settings = self.config / "telegram-settings.json"
        settings.write_text(json.dumps(config))
        loaded = app.read_telegram_settings(settings)
        self.assertTrue(loaded["events"]["backup_disc_needed"])
        self.assertTrue(loaded["events"]["recovery_disc_needed"])
        with (mock.patch.object(app, "load_telegram_settings", return_value=loaded),
              mock.patch.object(app, "send_telegram_message") as send):
            app.remind_disc("recovery", 2, 3, "set")
            self.assertIn("disc 2 of 3", send.call_args.args[1])
            loaded["events"]["recovery_disc_needed"] = False
            app.remind_disc("recovery", 2, 3, "set")
            self.assertEqual(send.call_count, 1)
            app.cancel_requested.set()
            with self.assertRaises(app.JobCancelled):
                app.wait_for_disc_signal("backup", 2, 3, "set")
            self.assertEqual(send.call_count, 1)

    def test_catalog_and_selective_recovery(self):
        nested = self.source / "nested"
        nested.mkdir()
        (nested / "chosen.txt").write_text("selected")
        for password in ("", "fixture passphrase"):
            archive = self.root / ("encrypted.gpg" if password else "plain.xz")
            with mock.patch.object(app, "SOURCE", self.source):
                app.create_archive(archive, password)
            archive_hash = app.digest_file(archive)
            history_id = app.start_backup_history("catalog-set")
            app.catalog_archive(history_id, archive, password, archive_hash)
            self.assertNotIn(history_id, [item["backup_id"] for item in app.search_catalog("chosen")["results"]])
            app.update_backup_history(history_id, 1, 1, "Complete")
            root = app.browse_catalog(history_id, "")
            self.assertEqual({e["name"] for e in root["entries"]}, {"hello.txt", "nested"})
            self.assertEqual(root["entries"][0]["kind"], "directory")
            sub = app.browse_catalog(history_id, "nested")
            self.assertEqual([e["path"] for e in sub["entries"]], ["nested/chosen.txt"])
            self.assertIsNotNone(sub["entries"][0]["path_id"])
            with self.assertRaises(ValueError):
                app.browse_catalog(history_id + 1000, "")
            results = app.search_catalog("chosen")["results"]
            entry = next(item for item in results if item["backup_id"] == history_id)
            selected, expected_hash = app.selected_catalog_paths(history_id, [entry["path_id"]])
            self.assertEqual(selected, {"nested/chosen.txt"})
            self.assertEqual(expected_hash, archive_hash)
            with self.assertRaisesRegex(ValueError, "not found"):
                app.selected_catalog_paths(history_id + 1000, [entry["path_id"]])

            def fake_disc(root, number, expected_set, expected_total, expected_archive):
                part = root / "part"
                part.write_bytes(archive.read_bytes())
                return ("catalog-set", 1, "manifest", archive_hash,
                        "backup.tar.xz.gpg" if password else "backup.tar.xz", part)

            with mock.patch.object(app, "read_recovery_disc", side_effect=fake_disc):
                app.update(running=True, recovery_path=None, discs_written=0)
                app.recover(password, False, selected, archive_hash)
                self.assertEqual(app.state["phase"], "Complete", app.state["message"])
                restored = Path(app.state["recovery_path"])
                self.assertEqual((restored / "nested" / "chosen.txt").read_text(), "selected")
                self.assertFalse((restored / "hello.txt").exists())
                app.update(running=True, recovery_path=None, discs_written=0)
                app.recover(password, False, {"nested"}, archive_hash)
                self.assertEqual(app.state["phase"], "Complete", app.state["message"])
                self.assertEqual((Path(app.state["recovery_path"]) / "nested" / "chosen.txt").read_text(),
                                 "selected")
                app.update(running=True, recovery_path=None, discs_written=0)
                app.recover(password, False, selected, "0" * 64)
                self.assertEqual(app.state["phase"], "Failed")
                self.assertIn("does not match", app.state["message"])
                app.update(running=True, recovery_path=None, discs_written=0)
                app.recover(password, False, {"not-in-archive"}, archive_hash)
                self.assertEqual(app.state["phase"], "Failed")
                self.assertIn("not found", app.state["message"])
                self.assertIsNone(app.state["recovery_path"])

    def test_catalog_preserves_non_utf8_names(self):
        name = os.fsdecode(b"file-\xff.txt")
        (self.source / name).write_text("contents")
        archive = self.root / "archive.xz"
        with mock.patch.object(app, "SOURCE", self.source):
            app.create_archive(archive, "")
        archive_hash = app.digest_file(archive)
        history_id = app.start_backup_history("test")
        app.catalog_archive(history_id, archive, "", archive_hash)
        app.update_backup_history(history_id, 1, 1, "Complete")
        entry = app.search_catalog("file-")["results"][0]
        selected, selected_hash = app.selected_catalog_paths(history_id, [entry["path_id"]])
        self.assertEqual(selected, {name})
        self.assertEqual(selected_hash, archive_hash)

        def fake_disc(root, number, expected_set, expected_total, expected_archive):
            part = root / "part"
            part.write_bytes(archive.read_bytes())
            return "test", 1, "manifest", archive_hash, "backup.tar.xz", part

        with mock.patch.object(app, "read_recovery_disc", side_effect=fake_disc):
            app.update(running=True, recovery_path=None)
            app.recover("", False, selected, archive_hash)
            self.assertEqual(app.state["phase"], "Complete", app.state["message"])
            self.assertEqual((Path(app.state["recovery_path"]) / name).read_text(), "contents")

    def test_incremental_tar_is_rejected_instead_of_silently_restored(self):
        for archive_format in ("pax", "gnu"):
            with self.subTest(format=archive_format):
                (self.source / "hello.txt").write_text("Backup test\n")
                (self.source / "new.txt").unlink(missing_ok=True)
                snapshot = self.root / f"{archive_format}.snar"
                full = self.root / f"{archive_format}-full.tar.xz"
                delta = self.root / f"{archive_format}-delta.tar.xz"
                command = ["tar", f"--format={archive_format}", f"--listed-incremental={snapshot}",
                           "-cJf"]
                subprocess.run(command + [str(full), "-C", str(self.source), "."], check=True)
                (self.source / "hello.txt").unlink()
                (self.source / "new.txt").write_text("new")
                subprocess.run(command + [str(delta), "-C", str(self.source), "."], check=True)
                data = delta.read_bytes()
                archive_hash = hashlib.sha256(data).hexdigest()
                history_id = app.start_backup_history("incremental")
                with self.assertRaisesRegex(RuntimeError, "Incremental tar archives are not supported"):
                    app.catalog_archive(history_id, delta, "", archive_hash)

                def fake_disc(root, number, expected_set, expected_total, expected_archive):
                    part = root / "part"
                    part.write_bytes(data)
                    return "incremental", 1, "manifest", archive_hash, "backup.tar.xz", part

                with mock.patch.object(app, "read_recovery_disc", side_effect=fake_disc):
                    for selection in (None, {"new.txt"}):
                        app.update(running=True, recovery_path=None, discs_written=0)
                        app.recover("", False, selection, archive_hash)
                        self.assertEqual(app.state["phase"], "Failed")
                        self.assertIn("Incremental tar archives are not supported", app.state["message"])
                        self.assertIsNone(app.state["recovery_path"])

    def test_incremental_chain_backup_and_recovery(self):
        disc = self.root / "disc"
        discs = {}
        current = [None]
        wrong_once = [""]
        prompts = []

        def fake_run(args):
            if "-outdev" in args:
                return BLANK
            if "mkisofs" in args:
                content = Path(args[-1])
                files = {path.name: path.read_bytes() for path in content.iterdir()}
                set_id = files["DISC-ID.txt"].decode().splitlines()[0].split(": ", 1)[1]
                part_name = next(name for name in files if name.startswith("backup.part"))
                number = int(part_name.removeprefix("backup.part"))
                discs[(set_id, number)] = files
                part = files[part_name]
                Path(args[args.index("-o") + 1]).write_bytes(part + b"simulated ISO")
                return ""
            if "cdrecord" in args:
                disc.write_bytes(Path(args[-1]).read_bytes())
                return ""
            if "-extract" in args:
                for index, value in enumerate(args):
                    if value == "-extract":
                        name = args[index + 1].lstrip("/")
                        Path(args[index + 2]).write_bytes(discs[current[0]][name])
                return ""
            self.fail(f"Unexpected command: {args}")

        def fake_wait(job, number, total, set_id):
            prompts.append(app.state["message"])
            if wrong_once[0]:
                current[0] = (newest, 1) if wrong_once[0] == "set" else (set_id + "-wrong", 1)
                wrong_once[0] = ""
            else:
                current[0] = (set_id, number)

        (self.source / "large.bin").write_bytes(os.urandom(256 * 1024))
        (self.source / "delete.txt").write_text("delete me")
        (self.source / "old.txt").write_text("rename me")
        (self.source / "changed.txt").write_text("before")
        (self.source / "mode-only").write_text("same bytes")
        (self.source / "mode-only").chmod(0o600)
        (self.source / "café\nname").write_text("unicode")
        (self.source / "file-to-dir").write_text("before")
        (self.source / "dir-to-file").mkdir()
        (self.source / "dir-to-file" / "inside").write_text("inside")
        (self.source / "removed-dir").mkdir()
        (self.source / "removed-dir" / "inside").write_text("inside")
        (self.source / "mode-dir").mkdir(mode=0o700)
        (self.source / "mode-dir" / "child").write_text("child")
        with (mock.patch.object(app, "SOURCE", self.source),
              mock.patch.object(app, "DEVICE", str(disc)),
              mock.patch.object(app, "check_device"),
              mock.patch.object(app, "run", side_effect=fake_run),
              mock.patch.object(app, "media_space", return_value=180_000),
              mock.patch.object(app, "BURN_HEADROOM", 0),
              mock.patch.object(app, "ISO_OVERHEAD_RESERVE", 1_000),
              mock.patch.dict(app.CAPACITIES, {"25": 180_000}),
              mock.patch.object(app, "wait_for_disc"),
              mock.patch.object(app, "wait_for_disc_signal", side_effect=fake_wait)):
            for suffix, password in (("plain", ""), ("crypt", "fixture passphrase")):
                base, newest = "base-" + suffix, "delta-" + suffix
                base_id = app.start_backup_history(base)
                app.update(running=True, discs_written=0, discs_total=None)
                app.backup("25", password, base, False, base_id, False, "base")
                self.assertEqual(app.state["phase"], "Complete", app.state["message"])
                (self.source / "delete.txt").unlink()
                (self.source / "old.txt").rename(self.source / "renamed.txt")
                (self.source / "changed.txt").write_text("after")
                (self.source / "mode-only").chmod(0o644)
                (self.source / "added.txt").write_text("new")
                (self.source / "file-to-dir").unlink()
                (self.source / "file-to-dir").mkdir()
                (self.source / "file-to-dir" / "inside").write_text("new directory")
                shutil.rmtree(self.source / "dir-to-file")
                (self.source / "dir-to-file").write_text("new file")
                shutil.rmtree(self.source / "removed-dir")
                delta_id = app.start_backup_history(newest)
                app.update(running=True, discs_written=0, discs_total=None)
                app.backup("25", password, newest, False, delta_id, False, "incremental", base_id)
                self.assertEqual(app.state["phase"], "Complete", app.state["message"])
                self.assertIn((base, 2), discs)
                self.assertNotIn((newest, 2), discs)
                self.assertLess(len(discs[(newest, 1)]["backup.part000001"]),
                                len(discs[(base, 1)]["backup.part000001"]) // 2)
                self.assertIn(b"NOT a standalone", discs[(newest, 1)]["RESTORE.txt"])
                self.assertIn(b"backup.incremental.tar.xz", discs[(newest, 1)]["ARCHIVE.SHA256"])
                second = newest
                newest = "latest-" + suffix
                (self.source / "added.txt").unlink()
                (self.source / "changed.txt").write_text("final")
                (self.source / "latest.txt").write_text("latest")
                (self.source / "mode-dir").chmod(0o750)
                os.utime(self.source / "mode-dir", (1_600_000_000, 1_600_000_000))
                latest_id = app.start_backup_history(newest)
                app.update(running=True, discs_written=0, discs_total=None)
                app.backup("25", password, newest, False, latest_id, False, "incremental", delta_id)
                self.assertEqual(app.state["phase"], "Complete", app.state["message"])
                self.assertIn(base.encode(), discs[(newest, 1)]["RESTORE.txt"])
                self.assertIn(second.encode(), discs[(newest, 1)]["RESTORE.txt"])
                entries = [item for item in app.search_catalog("latest")["results"]
                           if item["backup_id"] == latest_id]
                selected, selected_hash = app.selected_catalog_paths(latest_id, [entries[0]["path_id"]])
                self.assertTrue(any(item["backup_id"] == latest_id
                                    for item in app.search_catalog("large.bin")["results"]))
                self.assertFalse(any(item["backup_id"] == latest_id
                                     for item in app.search_catalog("delete.txt")["results"]))
                if not password:
                    old_archive = self.root / "old-client.tar.xz"
                    old_archive.write_bytes(discs[(newest, 1)]["backup.part000001"])
                    old_destination = self.root / "old-client-output"
                    old_destination.mkdir()
                    with tarfile.open(old_archive, "r|xz") as archive:
                        with self.assertRaises(tarfile.FilterError):
                            archive.extractall(old_destination, filter="data")
                    self.assertEqual(list(old_destination.iterdir()), [])
                current[0] = (newest, 1)
                wrong_once[0] = "set"
                prompts.clear()
                empty_config = self.root / ("lost-config-" + suffix)
                empty_config.mkdir()
                with mock.patch.object(app, "CONFIG", empty_config):
                    app.update(running=True, recovery_path=None, discs_written=0)
                    app.recover(password)
                    self.assertEqual(app.state["phase"], "Complete", app.state["message"])
                    restored = Path(app.state["recovery_path"])
                    self.assertEqual((restored / "changed.txt").read_text(), "final")
                    self.assertEqual((restored / "renamed.txt").read_text(), "rename me")
                    self.assertEqual((restored / "large.bin").read_bytes(),
                                     (self.source / "large.bin").read_bytes())
                    self.assertEqual((restored / "café\nname").read_text(), "unicode")
                    self.assertEqual((restored / "mode-only").stat().st_mode & 0o777, 0o644)
                    self.assertEqual((restored / "mode-dir").stat().st_mode & 0o777, 0o750)
                    self.assertEqual(int((restored / "mode-dir").stat().st_mtime), 1_600_000_000)
                    self.assertFalse((restored / "delete.txt").exists())
                    self.assertFalse((restored / "old.txt").exists())
                    self.assertFalse((restored / "added.txt").exists())
                    self.assertFalse((restored / "removed-dir").exists())
                    self.assertEqual((restored / "file-to-dir" / "inside").read_text(), "new directory")
                    self.assertEqual((restored / "dir-to-file").read_text(), "new file")
                    self.assertTrue(any("Wrong disc or backup set" in text for text in prompts))
                    self.assertTrue(any("required incremental predecessor is missing" in text for text in prompts))
                    if password:
                        current[0] = (newest, 1)
                        app.update(running=True, recovery_path=None, discs_written=0)
                        app.recover("wrong")
                        self.assertEqual(app.state["phase"], "Failed")
                        self.assertIn("Decryption failed", app.state["message"])
                    current[0] = (newest, 1)
                    discs[(base + "-wrong", 1)] = dict(discs[(base, 1)])
                    manifest = discs[(base, 1)]["ARCHIVE.SHA256"]
                    discs[(base + "-wrong", 1)]["ARCHIVE.SHA256"] = b"0" * 64 + manifest[64:]
                    wrong_once[0] = "checksum"
                    prompts.clear()
                    app.update(running=True, recovery_path=None, discs_written=0)
                    app.recover(password, False, selected, selected_hash)
                    self.assertEqual(app.state["phase"], "Complete", app.state["message"])
                    restored = Path(app.state["recovery_path"])
                    self.assertEqual((restored / "latest.txt").read_text(), "latest")
                    self.assertFalse((restored / "large.bin").exists())
                    self.assertTrue(any("archive checksum does not match" in text for text in prompts))
                (self.source / "latest.txt").unlink()
                (self.source / "renamed.txt").rename(self.source / "old.txt")
                (self.source / "delete.txt").write_text("delete me")
                (self.source / "changed.txt").write_text("before")
                (self.source / "mode-only").chmod(0o600)
                (self.source / "mode-dir").chmod(0o700)
                shutil.rmtree(self.source / "file-to-dir")
                (self.source / "file-to-dir").write_text("before")
                (self.source / "dir-to-file").unlink()
                (self.source / "dir-to-file").mkdir()
                (self.source / "dir-to-file" / "inside").write_text("inside")
                (self.source / "removed-dir").mkdir()
                (self.source / "removed-dir" / "inside").write_text("inside")

    @unittest.skipUnless(shutil.which("xorriso"), "xorriso required")
    def test_incremental_recovery_from_real_iso_images(self):
        disc = self.root / "disc"
        images = {}
        current = [None]
        original_run = app.run

        def fake_drive(args):
            if "-outdev" in args:
                return BLANK
            if "mkisofs" in args:
                output = Path(args[args.index("-o") + 1])
                content = Path(args[-1])
                set_id = (content / "DISC-ID.txt").read_text().splitlines()[0].split(": ", 1)[1]
                result = original_run(args)
                image = self.root / (set_id + ".iso")
                shutil.copyfile(output, image)
                images[set_id] = image
                return result
            if "cdrecord" in args:
                shutil.copyfile(args[-1], disc)
                return ""
            if "-extract" in args:
                command = list(args)
                command[command.index("-indev") + 1] = str(images[current[0]])
                return original_run(command)
            self.fail(f"Unexpected command: {args}")

        (self.source / "unchanged.bin").write_bytes(os.urandom(64 * 1024))
        (self.source / "removed").write_text("remove")
        with (mock.patch.object(app, "SOURCE", self.source),
              mock.patch.object(app, "DEVICE", str(disc)),
              mock.patch.object(app, "check_device"),
              mock.patch.object(app, "run", side_effect=fake_drive),
              mock.patch.object(app, "wait_for_disc_signal",
                                side_effect=lambda job, number, total, set_id: current.__setitem__(0, set_id))):
            base_id = app.start_backup_history("iso-base")
            app.update(running=True, discs_written=0, discs_total=None)
            app.backup("25", "", "iso-base", False, base_id, False, "base")
            self.assertEqual(app.state["phase"], "Complete", app.state["message"])
            (self.source / "removed").unlink()
            (self.source / "added").write_text("new")
            delta_id = app.start_backup_history("iso-delta")
            app.update(running=True, discs_written=0, discs_total=None)
            app.backup("25", "", "iso-delta", False, delta_id, False, "incremental", base_id)
            self.assertEqual(app.state["phase"], "Complete", app.state["message"])
            current[0] = "iso-delta"
            app.update(running=True, recovery_path=None, discs_written=0)
            app.recover("")
            self.assertEqual(app.state["phase"], "Complete", app.state["message"])
            restored = Path(app.state["recovery_path"])
            self.assertEqual((restored / "unchanged.bin").read_bytes(),
                             (self.source / "unchanged.bin").read_bytes())
            self.assertEqual((restored / "added").read_text(), "new")
            self.assertFalse((restored / "removed").exists())

    def test_incremental_rejects_unsupported_and_failed_sets(self):
        disc = self.root / "disc"
        burns = []
        fail_burn = [False]
        folder = self.source / "folder"
        folder.mkdir()
        (folder / "unchanged.txt").write_text("value")

        def fake_run(args):
            if "-outdev" in args:
                return BLANK
            if "mkisofs" in args:
                Path(args[args.index("-o") + 1]).write_bytes(b"simulated ISO")
                return ""
            if "cdrecord" in args:
                burns.append(True)
                if fail_burn[0]:
                    raise RuntimeError("simulated write failure")
                disc.write_bytes(Path(args[-1]).read_bytes())
                return ""
            self.fail(f"Unexpected command: {args}")

        def attempt(set_id, password, base_id):
            history = app.start_backup_history(set_id)
            app.update(running=True, discs_written=0, discs_total=None)
            app.backup("25", password, set_id, False, history, False, "incremental", base_id)
            self.assertEqual(app.state["phase"], "Failed")
            record = next(item for item in app.list_backup_history() if item["id"] == history)
            self.assertFalse(record["chain_eligible"])
            return app.state["message"]

        with (mock.patch.object(app, "SOURCE", self.source),
              mock.patch.object(app, "DEVICE", str(disc)),
              mock.patch.object(app, "check_device"),
              mock.patch.object(app, "run", side_effect=fake_run)):
            base_id = app.start_backup_history("base")
            app.update(running=True, discs_written=0, discs_total=None)
            app.backup("25", "secret", "base", False, base_id, False, "base")
            self.assertEqual(app.state["phase"], "Complete", app.state["message"])
            self.assertIn("passphrase does not match", attempt("bad-pass", "wrong", base_id))
            os.link(self.source / "hello.txt", self.source / "hardlink")
            self.assertIn("links or special files", attempt("hardlink", "secret", base_id))
            (self.source / "hardlink").unlink()
            invalid_name = self.source / os.fsdecode(b"invalid-\xff")
            invalid_name.write_text("invalid")
            self.assertIn("non-UTF-8", attempt("nonutf", "secret", base_id))
            invalid_name.unlink()
            folder.rename(self.source / "renamed-folder")
            self.assertIn("rename or opcode", attempt("renamed", "secret", base_id))
            (self.source / "renamed-folder").rename(folder)
            self.assertEqual(len(burns), 1)
            fail_burn[0] = True
            self.assertIn("simulated write failure", attempt("burnfail", "secret", base_id))
            self.assertEqual(len(burns), 2)
            base = next(item for item in app.list_backup_history() if item["id"] == base_id)
            self.assertTrue(base["chain_eligible"])
            self.assertEqual(base["outcome"], "Complete")
            fail_burn[0] = False
            with app.history_database() as db:
                hashes = json.loads(db.execute(
                    "SELECT hashes FROM incremental_snapshots WHERE backup_id = ?", (base_id,)).fetchone()[0])
                hashes["folder/unchanged.txt"][0] = "0" * 64
                db.execute("UPDATE incremental_snapshots SET hashes = ? WHERE backup_id = ?",
                           (json.dumps(hashes), base_id))
            self.assertIn("omitted a changed or missing file", attempt("bad-snapshot", "secret", base_id))
            self.assertEqual(len(burns), 2)

    def test_incremental_recovery_rejects_rename_opcodes(self):
        source = self.root / "rename-source"
        source.mkdir()
        (source / "before").mkdir()
        (source / "before" / "unchanged").write_text("data")
        snapshot = self.root / "rename.snar"
        base = self.root / "rename-base.xz"
        delta = self.root / "rename-delta.xz"
        command = ["tar", "--format=pax", f"--listed-incremental={snapshot}", "-cJf"]
        subprocess.run(command + [str(base), "-C", str(source), "."], check=True)
        (source / "before").rename(source / "after")
        subprocess.run(command + [str(delta), "-C", str(source), "."], check=True)
        data = lzma.compress(app.chain_header("rename", []) + lzma.decompress(delta.read_bytes()))

        def fake_disc(root, number, expected_set, expected_total, expected_archive):
            part = root / "part"
            part.write_bytes(data)
            return "rename", 1, "manifest", hashlib.sha256(data).hexdigest(), app.CHAIN_NAME, part

        with mock.patch.object(app, "read_recovery_disc", side_effect=fake_disc):
            app.update(running=True, recovery_path=None, discs_written=0)
            app.recover("")
            self.assertEqual(app.state["phase"], "Failed")
            self.assertIn("rename or opcode", app.state["message"])
            self.assertIsNone(app.state["recovery_path"])
            self.assertEqual(list(self.work.iterdir()), [])
    def test_disc_readback_rejects_truncated_data(self):
        disc = self.root / "disc"
        disc.write_bytes(b"short")
        with self.assertRaisesRegex(RuntimeError, "unexpected end of data"):
            app.digest_file(disc, length=10)

    def test_catalog_http_selection_and_cancel(self):
        archive = self.root / "archive.xz"
        with mock.patch.object(app, "SOURCE", self.source):
            app.create_archive(archive, "")
        archive_hash = app.digest_file(archive)
        history_id = app.start_backup_history("test")
        app.catalog_archive(history_id, archive, "", archive_hash)
        app.update_backup_history(history_id, 1, 1, "Complete")
        server = app.BoundedHTTPServer(("127.0.0.1", 0), app.Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
            with mock.patch.object(app.Handler, "log_message") as log_message:
                connection.request("GET", "/api/catalog?search=hello")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                result = json.loads(response.read())["results"][0]
                self.assertNotIn("hello", str(log_message.call_args))
            body = {"confirmed": True, "catalog_backup_id": history_id,
                    "selected_paths": [result["path_id"]], "notify_telegram": False}
            connection.request("POST", "/api/recover", json.dumps({**body, "selected_paths": ["not-base64!"]}),
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            self.assertIn("Invalid catalog", json.loads(response.read())["error"])
            started = threading.Event()
            received = []

            def fake_recovery(*args):
                received.append(args)
                started.set()

            app.update(running=False)
            with mock.patch.object(app, "recover", side_effect=fake_recovery):
                connection.request("POST", "/api/recover", json.dumps(body),
                                   {"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 202)
                response.read()
                self.assertTrue(started.wait(5))
            self.assertEqual(received, [("", False, {"hello.txt"}, archive_hash)])
            connection.request("POST", "/api/cancel", '{"confirmed":true}',
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 202)
            response.read()
            self.assertTrue(app.cancel_requested.is_set())
            connection.request("POST", "/api/cancel", '{"confirmed":true}',
                               {"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 409)
            response.read()
            app.update(running=False)
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()

    def test_wait_for_disc_retries_unsuitable_media(self):
        def wait_until(predicate):
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                with app.lock:
                    if predicate(app.state):
                        return
                time.sleep(0.01)
            self.fail("Timed out waiting for disc prompt")

        with (mock.patch.object(app, "check_device"),
              mock.patch.object(app, "run", return_value=BLANK),
              mock.patch.object(app, "BURN_HEADROOM", 4),
              mock.patch.object(app, "media_space", side_effect=[50, 200])):
            worker = threading.Thread(target=app.wait_for_disc, args=(2, 3, 100), daemon=True)
            worker.start()
            wait_until(lambda state: state["waiting_for_disc"])
            with app.lock:
                app.state["waiting_for_disc"] = False
                app.disc_ready.set()
            wait_until(lambda state: state["waiting_for_disc"] and "at least 104 bytes" in state["message"])
            with app.lock:
                app.state["waiting_for_disc"] = False
                app.disc_ready.set()
            worker.join(5)
            self.assertFalse(worker.is_alive())

    @unittest.skipUnless(shutil.which("xorriso"), "xorriso required")
    def test_recovery_disc_images_and_retry(self):
        original_run = app.run
        for password in ("", "test passphrase"):
            archive = self.root / ("archive.gpg" if password else "archive.xz")
            with mock.patch.object(app, "SOURCE", self.source):
                app.create_archive(archive, password)
            data = archive.read_bytes()
            parts = (data[:len(data) // 2], data[len(data) // 2:])
            images = []
            archive_name = "backup.tar.xz.gpg" if password else "backup.tar.xz"
            for number, part in enumerate(parts, 1):
                content = self.root / f"content-{number}"
                content.mkdir()
                part_name = f"backup.part{number:06d}"
                (content / part_name).write_bytes(part)
                (content / f"SHA256SUMS.{number:06d}").write_text(
                    f"{hashlib.sha256(part).hexdigest()}  {part_name}\n")
                (content / "ARCHIVE.SHA256").write_text(
                    f"{hashlib.sha256(data).hexdigest()}  {archive_name}\n")
                (content / "DISC-ID.txt").write_text(
                    f"Backup set: test-set\nDisc: {number} out of 2\n"
                    f"Volume label: {app.disc_volume_label('test-set', number, 2)}\n")
                image = self.root / f"image-{number}.iso"
                original_run(["xorriso", "-as", "mkisofs", "-iso-level", "3", "-R", "-J",
                              "-o", str(image), str(content)])
                images.append(image)
                shutil.rmtree(content)
            current_image = [images[0]]

            def fake_run(args):
                args = list(args)
                if "-indev" in args:
                    args[args.index("-indev") + 1] = str(current_image[0])
                return original_run(args)

            def wait_for(predicate):
                deadline = time.monotonic() + 10
                while time.monotonic() < deadline:
                    with app.lock:
                        if predicate(app.state):
                            return
                    time.sleep(.01)
                self.fail(f"Timed out: {app.state}")

            app.update(running=True, waiting_for_disc=False, discs_written=0, discs_total=None)
            with (mock.patch.object(app, "WORK", self.work),
                  mock.patch.object(app, "check_device"),
                  mock.patch.object(app, "run", side_effect=fake_run)):
                worker = threading.Thread(target=app.recover, args=(password,), daemon=True)
                worker.start()
                wait_for(lambda state: state["waiting_for_disc"] and state["current_disc"] == 2)
                with app.lock:
                    app.state["waiting_for_disc"] = False
                    app.disc_ready.set()
                wait_for(lambda state: state["waiting_for_disc"] and "Wrong disc" in state["message"])
                current_image[0] = images[1]
                with app.lock:
                    app.state["waiting_for_disc"] = False
                    app.disc_ready.set()
                worker.join(10)
                self.assertFalse(worker.is_alive())
                self.assertEqual(app.state["phase"], "Complete", app.state["message"])
                self.assertEqual(app.state["discs_written"], 2)
                restored = Path(app.state["recovery_path"])
                self.assertEqual((restored / "hello.txt").read_text(), "Backup test\n")
            for image in images:
                image.unlink()

    def test_recovery_verifies_archive_and_rejects_bad_passphrase(self):
        archive = self.root / "encrypted.gpg"
        with mock.patch.object(app, "SOURCE", self.source):
            app.create_archive(archive, "correct")
        data = archive.read_bytes()

        def fake_disc(root, number, expected_set, expected_total, expected_archive):
            part = root / "part"
            part.write_bytes(data)
            return "set", 1, "manifest", hashlib.sha256(data).hexdigest(), "backup.tar.xz.gpg", part

        with (mock.patch.object(app, "WORK", self.work),
              mock.patch.object(app, "read_recovery_disc", side_effect=fake_disc)):
            app.update(running=True, recovery_path=None)
            app.recover("wrong")
            self.assertEqual(app.state["phase"], "Failed")
            self.assertIn("Decryption failed", app.state["message"])
            self.assertIsNone(app.state["recovery_path"])
            self.assertEqual(list(self.work.iterdir()), [])

    def test_recovery_rejects_corruption_and_unsafe_paths(self):
        disc = self.root / "disc-content"
        disc.mkdir()
        (disc / "DISC-ID.txt").write_text(
            "Backup set: set\nDisc: 1 out of 1\nVolume label: set_D000001T000001\n")
        (disc / "ARCHIVE.SHA256").write_text(f"{'a' * 64}  backup.tar.xz\n")
        (disc / "SHA256SUMS.000001").write_text(f"{'b' * 64}  backup.part000001\n")
        (disc / "backup.part000001").write_bytes(b"corrupted")

        def fake_extract(args):
            for index, value in enumerate(args):
                if value == "-extract":
                    shutil.copyfile(disc / args[index + 1].lstrip("/"), args[index + 2])
            return ""

        extracted = self.root / "disc-extracted"
        extracted.mkdir()
        with (mock.patch.object(app, "check_device"),
              mock.patch.object(app, "run", side_effect=fake_extract)):
            with self.assertRaisesRegex(RuntimeError, "Checksum verification failed"):
                app.read_recovery_disc(extracted, 1)

        archive = self.root / "unsafe.tar.xz"
        with tarfile.open(archive, "w:xz") as tar:
            member = tarfile.TarInfo("../escape")
            member.size = 4
            tar.addfile(member, io.BytesIO(b"data"))
        data = archive.read_bytes()

        def fake_disc(root, number, expected_set, expected_total, expected_archive):
            part = root / "part"
            part.write_bytes(data)
            return "set", 1, "manifest", hashlib.sha256(data).hexdigest(), "backup.tar.xz", part

        with (mock.patch.object(app, "WORK", self.work),
              mock.patch.object(app, "read_recovery_disc", side_effect=fake_disc)):
            app.update(running=True, recovery_path=None)
            app.recover("")
            self.assertEqual(app.state["phase"], "Failed")
            self.assertIsNone(app.state["recovery_path"])
            self.assertFalse((self.work / "escape").exists())
            self.assertEqual(list(self.work.iterdir()), [])

    @unittest.skipUnless(shutil.which("xorriso"), "xorriso required")
    def test_multi_disc_real_images_restore(self):
        data = os.urandom(900_000)
        (self.source / "random.bin").write_bytes(data)
        disc = self.root / "disc"
        images = []
        original_run = app.run

        def fake_drive(args):
            if "-outdev" in args:
                return BLANK
            if "cdrecord" in args:
                if disc.exists():
                    disc.unlink()
                result = original_run(["xorriso", "-as", "cdrecord", f"dev=stdio:{disc}", "-nopad", args[-1]])
                copy = self.root / f"disc-{len(images) + 1}.iso"
                shutil.copyfile(disc, copy)
                images.append(copy)
                return result
            return original_run(args)

        app.update(running=True, discs_written=0, discs_total=None, waiting_for_disc=False)
        with (mock.patch.object(app, "SOURCE", self.source),
              mock.patch.object(app, "WORK", self.work),
              mock.patch.object(app, "DEVICE", str(disc)),
              mock.patch.object(app, "check_device"),
              mock.patch.object(app, "run", side_effect=fake_drive),
              mock.patch.object(app, "media_space", return_value=1_100_000),
              mock.patch.object(app, "wait_for_disc"),
              mock.patch.object(app, "BURN_HEADROOM", 0),
              mock.patch.object(app, "ISO_OVERHEAD_RESERVE", 600_000),
              mock.patch.dict(app.CAPACITIES, {"25": 1_100_000})):
            app.backup("25", "")
        self.assertEqual(app.state["phase"], "Complete", app.state["message"])
        self.assertGreater(len(images), 1)
        parts = []
        for number, image in enumerate(images, 1):
            extracted = self.root / f"extracted-{number}"
            original_run(["xorriso", "-osirrox", "on", "-indev", str(image), "-extract", "/", str(extracted)])
            result = subprocess.run(["sha256sum", "-c", f"SHA256SUMS.{number:06d}"],
                                    cwd=extracted, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            parts.append((extracted / f"backup.part{number:06d}").read_bytes())
        archive = self.root / "backup.tar.xz"
        archive.write_bytes(b"".join(parts))
        manifest = (self.root / "extracted-1" / "ARCHIVE.SHA256").read_text()
        self.assertEqual(manifest, f"{hashlib.sha256(archive.read_bytes()).hexdigest()}  backup.tar.xz\n")
        with tarfile.open(archive, "r:xz") as tar:
            self.assertEqual(tar.extractfile("./random.bin").read(), data)

    def test_http_status_and_validation(self):
        server = app.BoundedHTTPServer(("127.0.0.1", 0), app.Handler)
        thread = threading.Thread(target=server.serve_forever)
        thread.start()
        try:
            connection = http.client.HTTPConnection("127.0.0.1", server.server_port)
            connection.request("GET", "/")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn(b"Blu-ray Backup", response.read())
            connection.request("GET", "/recover")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertIn(b"Recover from discs", response.read())
            connection.request("GET", "/settings")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            page = response.read()
            self.assertIn(b"Send notifications for", page)
            self.assertIn(b"Send test notification", page)
            self.assertIn(b"Eject disc", page)
            self.assertNotIn(b"Send selected Telegram notifications for this job", page)
            connection.request("GET", "/api/status")
            response = connection.getresponse()
            self.assertIn("phase", json.loads(response.read()))
            connection.request("GET", "/api/backup-history")
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            self.assertEqual(json.loads(response.read()), {"backups": []})
            with mock.patch.object(app, "CONFIG", self.root / "missing"):
                connection.request("GET", "/api/backup-history")
                response = connection.getresponse()
                self.assertEqual(response.status, 500)
                self.assertIn("backup history", json.loads(response.read())["error"])
            with mock.patch.object(app, "SOURCE", self.source):
                connection.request("GET", "/api/source-size")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read())["bytes"], len(b"Backup test\n"))
            with mock.patch.object(app, "SOURCE", self.root / "missing"):
                connection.request("GET", "/api/source-size")
                response = connection.getresponse()
                self.assertEqual(response.status, 500)
                self.assertIn("Could not measure", json.loads(response.read())["error"])
            with (mock.patch.object(app, "check_device"),
                  mock.patch.object(app, "run", return_value=BLANK)):
                connection.request("GET", "/api/disc-info")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                disc_info = json.loads(response.read())
                self.assertEqual(disc_info, {
                    "available_bytes": 12219392 * 2048,
                    "media": "BD-R sequential recording",
                    "overwrite": False,
                })
            with (mock.patch.object(app, "check_device"),
                  mock.patch.object(app, "run") as eject_run):
                connection.request("POST", "/api/eject-disc", body="{}",
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read()), {"message": "Disc ejected."})
                eject_run.assert_called_once_with(["xorriso", "-indev", app.DEVICE, "-eject", "in"])
            app.update(running=True)
            with (mock.patch.object(app, "check_device"),
                  mock.patch.object(app, "run") as eject_run):
                connection.request("POST", "/api/eject-disc", body="{}",
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 409)
                self.assertIn("drive is in use", json.loads(response.read())["error"])
                eject_run.assert_not_called()
            app.update(running=False)
            with (mock.patch.object(app, "check_device"),
                  mock.patch.object(app, "run", side_effect=RuntimeError("drive error"))):
                connection.request("POST", "/api/eject-disc", body="{}",
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 503)
                self.assertIn("drive error", json.loads(response.read())["error"])
            app.update(running=False)
            with (mock.patch.object(app, "SOURCE", self.source),
                  mock.patch.object(app, "check_device"),
                  mock.patch.object(app, "run", return_value=BLANK)):
                connection.request("GET", "/api/preflight?job=backup&capacity=25")
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                preflight = json.loads(response.read())
                self.assertTrue(preflight["drive_ready"])
                self.assertGreater(preflight["estimated_work_bytes"], 0)
                self.assertGreater(preflight["work_free_bytes"], 0)
            connection.request("GET", "/api/preflight?job=backup&capacity=invalid")
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            response.read()
            connection.request("POST", "/api/backup", body="{}", headers={"Content-Type": "text/plain"})
            response = connection.getresponse()
            self.assertEqual(response.status, 415)
            response.read()
            connection.request(
                "POST", "/api/backup", body=json.dumps({"capacity": "25", "confirmed": False}),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            response.read()
            connection.request(
                "POST", "/api/backup",
                body=json.dumps({"capacity": "25", "set_id": "bad label!", "confirmed": True}),
                headers={"Content-Type": "application/json"},
            )
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            response.read()
            with mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "", "TELEGRAM_CHAT_ID": ""}):
                connection.request("POST", "/api/telegram-test", body="{}",
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 400)
                self.assertIn("Save a valid", json.loads(response.read())["error"])
                connection.request("POST", "/api/recover",
                                   body=json.dumps({"notify_telegram": True, "confirmed": True}),
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 400)
                self.assertIn("not configured", json.loads(response.read())["error"])
            connection.request("POST", "/api/recover",
                               body=json.dumps({"notify_telegram": "yes", "confirmed": True}),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            response.read()
            app.update(running=True, waiting_for_disc=True)
            app.disc_ready.clear()
            connection.request("POST", "/api/next-disc", body=json.dumps({"confirmed": True}),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 202)
            response.read()
            self.assertTrue(app.disc_ready.is_set())
            connection.request("POST", "/api/next-disc", body=json.dumps({"confirmed": True}),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 409)
            response.read()
            app.update(running=False)
            with mock.patch.object(app, "CONFIG", self.root / "missing"):
                connection.request("POST", "/api/backup",
                                   body=json.dumps({"capacity": "25", "set_id": "test", "confirmed": True}),
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 500)
                self.assertIn("backup history", json.loads(response.read())["error"])
                self.assertFalse(app.state["running"])
            started = threading.Event()
            received = []

            def fake_backup(capacity, passphrase, set_id, notify, history_id, auto_eject):
                received.append((capacity, passphrase, set_id, notify, auto_eject))
                self.assertEqual(app.state["discs_written"], 0)
                app.update_backup_history(history_id, 1, 1, "Complete")
                app.update(running=False, phase="Complete", message="Test complete")
                started.set()

            with mock.patch.object(app, "backup", side_effect=fake_backup):
                app.update(discs_written=1)
                connection.request(
                    "POST", "/api/backup",
                    body=json.dumps({"capacity": "50", "set_id": "4-12-2026",
                                     "passphrase": "secret", "confirmed": True}),
                    headers={"Content-Type": "application/json"},
                )
                response = connection.getresponse()
                self.assertEqual(response.status, 202)
                response.read()
                self.assertTrue(started.wait(5))
            self.assertEqual(received, [("50", "secret", "4-12-2026", True, True)])
            self.assertEqual(app.state["backup_set_id"], "4-12-2026")
            connection.request("GET", "/api/backup-history")
            response = connection.getresponse()
            history = json.loads(response.read())["backups"]
            self.assertEqual([(row["set_id"], row["discs_total"], row["discs_verified"], row["outcome"])
                              for row in history], [("4-12-2026", 1, 1, "Complete")])
            connection.request("POST", "/api/backup",
                               body=json.dumps({"capacity": "25", "confirmed": True,
                                                "incremental_mode": "incremental"}),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 400)
            response.read()
            incremental_started = threading.Event()
            incremental_args = []
            def fake_incremental(*args):
                incremental_args.append(args)
                app.update(running=False, phase="Complete")
                incremental_started.set()
            with mock.patch.object(app, "backup", side_effect=fake_incremental):
                connection.request("POST", "/api/backup",
                                   body=json.dumps({"capacity": "25", "set_id": "delta",
                                                    "incremental_mode": "incremental",
                                                    "incremental_base_id": 42, "confirmed": True}),
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 202)
                response.read()
                self.assertTrue(incremental_started.wait(5))
            self.assertEqual(incremental_args[0][-2:], ("incremental", 42))
            with (mock.patch.object(app, "recover") as recovery,
                  mock.patch.dict(os.environ, {"TELEGRAM_BOT_TOKEN": "123:test_token",
                                               "TELEGRAM_CHAT_ID": "123456"})):
                connection.request("GET", "/api/status")
                response = connection.getresponse()
                status = json.loads(response.read())
                self.assertTrue(status["telegram_configured"])
                self.assertNotIn("test_token", json.dumps(status))
                connection.request("POST", "/api/recover",
                                   body=json.dumps({"passphrase": "secret", "confirmed": True,
                                                    "notify_telegram": True}),
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 202)
                response.read()
                deadline = time.monotonic() + 5
                while not recovery.called and time.monotonic() < deadline:
                    time.sleep(.01)
                recovery.assert_called_once_with("secret", True)
                self.assertEqual(app.state["job_type"], "recovery")
                self.assertEqual(app.state["notification_status"], "pending")
                app.update(running=False)
            events = {event: event == "recovery_failed" for event in app.TELEGRAM_EVENTS}
            connection.request("POST", "/api/telegram-settings",
                               body=json.dumps({"token": "123:test_token", "chat_id": "123456",
                                                "enabled": True, "events": events}),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
            connection.request("GET", "/api/telegram-settings")
            response = connection.getresponse()
            settings = json.loads(response.read())
            self.assertEqual(settings["events"], events)
            self.assertTrue(settings["has_token"])
            self.assertNotIn("test_token", json.dumps(settings))
            connection.request("POST", "/api/telegram-settings",
                               body=json.dumps({"token": "", "chat_id": "123456",
                                                "enabled": False, "events": events}),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
            fake_response = mock.MagicMock()
            fake_response.__enter__.return_value.read.return_value = b'{"ok": true}'
            with mock.patch.object(app, "urlopen", return_value=fake_response) as urlopen:
                connection.request("POST", "/api/telegram-test", body="{}",
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 200)
                self.assertEqual(json.loads(response.read())["message"], "Test notification sent.")
                payload = json.loads(urlopen.call_args.args[0].data)
                self.assertEqual(payload["text"], "Blu-ray Backup: This is a test notification.")
            with mock.patch.object(app, "urlopen", side_effect=URLError("unavailable")):
                connection.request("POST", "/api/telegram-test", body="{}",
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 502)
                self.assertIn("Could not reach Telegram", json.loads(response.read())["error"])
            connection.request("POST", "/api/telegram-settings",
                               body=json.dumps({"token": "", "chat_id": "123456",
                                                "enabled": True, "events": events}),
                               headers={"Content-Type": "application/json"})
            response = connection.getresponse()
            self.assertEqual(response.status, 200)
            response.read()
            with mock.patch.object(app, "recover") as recovery:
                connection.request("POST", "/api/recover", body=json.dumps({"confirmed": True}),
                                   headers={"Content-Type": "application/json"})
                response = connection.getresponse()
                self.assertEqual(response.status, 202)
                response.read()
                deadline = time.monotonic() + 5
                while not recovery.called and time.monotonic() < deadline:
                    time.sleep(.01)
                recovery.assert_called_once_with("", True)
                app.update(running=False)
            connection.close()
        finally:
            server.shutdown()
            server.server_close()
            thread.join()


if __name__ == "__main__":
    unittest.main()

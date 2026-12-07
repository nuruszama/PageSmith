import sys
import os
import json
import tempfile
import time
import subprocess
import urllib.request
from PySide6.QtCore import Qt, QTimer, QThread, Signal
from PySide6.QtGui import QAction
from PySide6.QtWidgets import QApplication, QMessageBox, QProgressDialog


def _parse_version(tag: str) -> tuple[int, ...]:
    cleaned = tag.strip().lstrip("vV")
    parts = []
    for p in cleaned.split("."):
        digits = "".join(ch for ch in p if ch.isdigit())
        parts.append(int(digits) if digits else 0)
    return tuple(parts)


def clean_child_env() -> dict:
    """Environment for relaunching a PyInstaller --onefile app after an update.

    The bootloader leaves _PYI_* variables (pointing at its temporary _MEIxxxx folder) in the
    environment. A relaunched copy that inherits them tries to reuse that folder, which is
    deleted the moment the old process exits -> "file missing" / "Failed to load Python DLL".
    PYINSTALLER_RESET_ENVIRONMENT=1 makes the new copy unpack itself from scratch.
    """
    env = {k: v for k, v in os.environ.items()
           if not k.startswith("_PYI") and k not in ("_MEIPASS", "_MEIPASS2")}
    env["PYINSTALLER_RESET_ENVIRONMENT"] = "1"
    if "LD_LIBRARY_PATH_ORIG" in env:                      # Linux: undo bootloader's change
        env["LD_LIBRARY_PATH"] = env.pop("LD_LIBRARY_PATH_ORIG")
    else:
        env.pop("LD_LIBRARY_PATH", None)
    return env


def real_exe_path() -> str:
    """Path of the outer PageSmith executable (not the _MEI temp folder)."""
    return os.path.abspath(sys.executable)


class UpdateCheckWorker(QThread):
    update_available = Signal(str, str, str)
    up_to_date = Signal(str)
    check_failed = Signal(str)

    def __init__(self, repo: str, current_version: str, manual: bool = False):
        super().__init__()
        self.repo = repo
        self.current_version = current_version
        self.manual = manual

    def run(self):
        try:
            url = f"https://api.github.com/repos/{self.repo}/releases/latest"
            req = urllib.request.Request(
                url,
                headers={"User-Agent": f"PageSmith/{self.current_version}", "Accept": "application/vnd.github+json"}
            )
            with urllib.request.urlopen(req, timeout=8) as resp:
                data = json.loads(resp.read().decode("utf-8"))

            latest_tag = data.get("tag_name", "").strip()
            if not latest_tag or _parse_version(latest_tag) <= _parse_version(self.current_version):
                if self.manual:
                    self.up_to_date.emit(self.current_version)
                return

            target_asset = "PageSmith.exe" if sys.platform == "win32" else "PageSmith"
            download_url = ""
            for asset in data.get("assets", []):
                if asset.get("name") == target_asset:
                    download_url = asset.get("browser_download_url", "")
                    break

            if download_url:
                notes = (data.get("body") or "Bug fixes and new features.").strip()
                self.update_available.emit(latest_tag, download_url, notes)
            elif self.manual:
                self.check_failed.emit(f"Release {latest_tag} is still compiling on GitHub Actions. Try again in 2 minutes.")
        except Exception as exc:
            if self.manual:
                self.check_failed.emit(f"Could not check for updates: {exc}")


class UpdateDownloadWorker(QThread):
    progress = Signal(int, int)      # bytes downloaded, total bytes (0 = unknown)
    finished = Signal(str)
    failed = Signal(str)

    IDLE_TIMEOUT = 20                # seconds without data before an attempt is abandoned
    ATTEMPTS = 3

    def __init__(self, download_url: str, current_version: str):
        super().__init__()
        self.download_url = download_url
        self.current_version = current_version

    def _download_once(self, temp_path: str) -> tuple[int, int]:
        req = urllib.request.Request(
            self.download_url,
            headers={
                "User-Agent": f"PageSmith/{self.current_version}",
                "Accept": "application/octet-stream",
                "Accept-Encoding": "identity",     # keep Content-Length accurate
            },
        )
        downloaded, last_emit = 0, 0.0
        with urllib.request.urlopen(req, timeout=self.IDLE_TIMEOUT) as resp:
            total_size = int(resp.headers.get("Content-Length", 0) or 0)
            self.progress.emit(0, total_size)
            with open(temp_path, "wb") as f:
                while True:
                    if self.isInterruptionRequested():
                        return -1, total_size
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    f.write(chunk)
                    downloaded += len(chunk)
                    now = time.monotonic()
                    if now - last_emit > 0.1:
                        last_emit = now
                        self.progress.emit(downloaded, total_size)
        self.progress.emit(downloaded, total_size)
        return downloaded, total_size

    def run(self):
        # Plain temp folder: always writable and not synced/guarded like the app's own folder
        suffix = ".exe" if sys.platform == "win32" else ""
        fd, temp_path = tempfile.mkstemp(prefix="PageSmith_update_", suffix=suffix)
        os.close(fd)
        last_err = "unknown error"
        try:
            for attempt in range(1, self.ATTEMPTS + 1):
                try:
                    downloaded, total_size = self._download_once(temp_path)
                    if downloaded < 0:                      # user cancelled
                        self._cleanup(temp_path)
                        return
                    # Sanity check: reject truncated downloads or HTML error pages
                    if downloaded < 5 * 1024 * 1024 or (total_size > 0 and downloaded != total_size):
                        raise RuntimeError(f"Incomplete download ({downloaded} bytes received).")
                    self.finished.emit(temp_path)
                    return
                except Exception as exc:
                    last_err = f"{type(exc).__name__}: {exc}"
                    if self.isInterruptionRequested():
                        self._cleanup(temp_path)
                        return
                    time.sleep(1.5)
            self._cleanup(temp_path)
            self.failed.emit(f"{last_err}\n\n(tried {self.ATTEMPTS} times)")
        except Exception as exc:
            self._cleanup(temp_path)
            self.failed.emit(str(exc))

    @staticmethod
    def _cleanup(path: str):
        try:
            if path and os.path.exists(path):
                os.remove(path)
        except OSError:
            pass


class UpdaterPlugin:
    def __init__(self, ctx):
        self.ctx = ctx
        self._checker: UpdateCheckWorker | None = None
        self._downloader: UpdateDownloadWorker | None = None

        ctx.toolbar.addSeparator()
        act_update = QAction("Check Updates", ctx.window)
        act_update.triggered.connect(lambda: self.check_for_updates(manual=True))
        ctx.toolbar.addAction(act_update)

        ctx.add_welcome_action("Check Updates", lambda: self.check_for_updates(manual=True))

        # Silent check 2 seconds after startup
        QTimer.singleShot(2000, lambda: self.check_for_updates(manual=False))

    def check_for_updates(self, manual: bool = False):
        if self._checker and self._checker.isRunning():
            return
        if manual:
            self.ctx.status_bar.showMessage("Checking GitHub for updates...")
        self._checker = UpdateCheckWorker(self.ctx.github_repo, self.ctx.app_version, manual=manual)
        self._checker.update_available.connect(self._prompt_update)
        self._checker.up_to_date.connect(
            lambda ver: QMessageBox.information(self.ctx.window, "PageSmith Up to Date", f"You are running the latest version ({ver}).")
        )
        self._checker.check_failed.connect(
            lambda msg: QMessageBox.warning(self.ctx.window, "Update Check", msg)
        )
        self._checker.start()

    def _prompt_update(self, latest_tag: str, download_url: str, notes: str):
        if not getattr(sys, "frozen", False):
            QMessageBox.information(
                self.ctx.window,
                f"Update Available ({latest_tag})",
                f"PageSmith {latest_tag} is available on GitHub!\nRun 'git pull' to update your local source checkout."
            )
            return

        reply = QMessageBox.question(
            self.ctx.window,
            f"Update Available — PageSmith {latest_tag}",
            f"A new version of PageSmith ({latest_tag}) is available! (Current: {self.ctx.app_version})\n\n"
            f"Release Notes:\n{notes[:400]}\n\n"
            f"Download and replace PageSmith automatically now?",
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes
        )
        if reply == QMessageBox.Yes:
            self._start_self_update(latest_tag, download_url)

    def _start_self_update(self, latest_tag: str, download_url: str):
        label = f"Downloading PageSmith {latest_tag}..."
        prog = QProgressDialog(label, "Cancel", 0, 100, self.ctx.window)
        prog.setWindowTitle("Updating PageSmith")
        prog.setWindowModality(Qt.WindowModal)
        prog.setAutoClose(False)
        prog.setAutoReset(False)
        prog.setMinimumDuration(0)
        prog.setRange(0, 0)                    # busy bar until we know the size / first bytes arrive
        prog.show()

        self._downloader = UpdateDownloadWorker(download_url, self.ctx.app_version)
        worker = self._downloader
        state = {"done": False}

        def on_progress(done: int, total: int):
            mb = done / 1048576
            if total > 0:
                if prog.maximum() != 100:
                    prog.setRange(0, 100)
                prog.setValue(int(done * 100 / total))
                prog.setLabelText(f"{label}\n{mb:.1f} / {total / 1048576:.1f} MB")
            else:
                prog.setRange(0, 0)
                prog.setLabelText(f"{label}\n{mb:.1f} MB (size unknown)")

        def on_cancel():
            if not state["done"]:
                worker.requestInterruption()

        def on_downloaded(temp_bin_path: str):
            state["done"] = True
            prog.close()
            self._apply_binary_replacement(temp_bin_path)

        def on_failed(err: str):
            state["done"] = True
            prog.close()
            QMessageBox.critical(
                self.ctx.window, "Update Failed",
                f"Failed to download update:\n{err}\n\n"
                f"You can also download the latest release manually from\n"
                f"https://github.com/{self.ctx.github_repo}/releases/latest")

        worker.progress.connect(on_progress)
        prog.canceled.connect(on_cancel)
        worker.finished.connect(on_downloaded)
        worker.failed.connect(on_failed)
        worker.start()

    def _apply_binary_replacement(self, new_bin_path: str):
        current_exe = real_exe_path()

        # Offer to save unsaved edits first; abort the update if the user cancels
        if not self.ctx.window.confirm_close_all():
            try:
                os.remove(new_bin_path)
            except OSError:
                pass
            return

        reopen_args = [self.ctx.tabs.widget(i).file_path for i in range(self.ctx.tabs.count())
                       if hasattr(self.ctx.tabs.widget(i), "file_path")]
        for i in range(self.ctx.tabs.count()):
            tab = self.ctx.tabs.widget(i)
            if hasattr(tab, "dispose"):
                tab.dispose()

        env = clean_child_env()

        if sys.platform == "win32":
            bat_fd, bat_path = tempfile.mkstemp(prefix="pagesmith_swap_", suffix=".bat")
            os.close(bat_fd)
            quoted_args = " ".join(f'"{p}"' for p in reopen_args)
            exe_dir = os.path.dirname(current_exe)
            pids = f"{os.getpid()} {os.getppid()}"       # python child + onefile bootloader parent
            # NOTE: the batch runs without a console, where timeout.exe fails instantly, so all
            # delays use "ping -n N 127.0.0.1" instead. Progress is logged to %TEMP%\pagesmith_update.log
            bat_script = "\r\n".join([
                "@echo off",
                "setlocal enabledelayedexpansion",
                'set "LOG=%TEMP%\\pagesmith_update.log"',
                'echo [%date% %time%] swap start > "%LOG%"',
                "set PYINSTALLER_RESET_ENVIRONMENT=1",
                "set _MEIPASS2=",
                'cd /d "%TEMP%"',
                "set /a n=0",
                ":waitpid",
                "set /a n+=1",
                "set alive=0",
                f"for %%P in ({pids}) do (",
                '  tasklist /FI "PID eq %%P" /NH 2>nul | find "%%P" >nul && set alive=1',
                ")",
                'if "!alive!"=="1" if !n! LSS 60 (',
                "  ping -n 2 127.0.0.1 >nul",
                "  goto waitpid",
                ")",
                'echo old process gone (waited !n!) >> "%LOG%"',
                "ping -n 3 127.0.0.1 >nul",
                "set /a n=0",
                ":swap",
                f'move /y "{new_bin_path}" "{current_exe}" >> "%LOG%" 2>&1',
                "if errorlevel 1 (",
                "  set /a n+=1",
                '  if !n! GEQ 40 (',
                '    echo swap FAILED >> "%LOG%"',
                "    goto launch",
                "  )",
                "  ping -n 2 127.0.0.1 >nul",
                "  goto swap",
                ")",
                'echo swapped >> "%LOG%"',
                "ping -n 4 127.0.0.1 >nul",
                ":launch",
                f'start "" /d "{exe_dir}" "{current_exe}" {quoted_args}',
                'echo launched >> "%LOG%"',
                '(goto) 2>nul & del "%~f0"',
                "",
            ])
            with open(bat_path, "w", encoding="utf-8") as f:
                f.write(bat_script)

            subprocess.Popen(
                ["cmd.exe", "/c", bat_path],
                env=env, cwd=tempfile.gettempdir(), close_fds=True,
                creationflags=(subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP),
            )
        else:
            os.chmod(new_bin_path, 0o755)
            os.replace(new_bin_path, current_exe)       # rename over the running binary is allowed
            subprocess.Popen([current_exe] + reopen_args, env=env, cwd=os.path.expanduser("~"),
                             start_new_session=True, close_fds=True)
        QApplication.quit()


def register(ctx):
    return UpdaterPlugin(ctx)
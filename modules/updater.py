import sys
import os
import json
import tempfile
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
    progress = Signal(int)
    finished = Signal(str)
    failed = Signal(str)

    def __init__(self, download_url: str, current_version: str):
        super().__init__()
        self.download_url = download_url
        self.current_version = current_version

    def run(self):
        temp_path = ""
        try:
            req = urllib.request.Request(
                self.download_url,
                headers={"User-Agent": f"PageSmith/{self.current_version}"}
            )
            suffix = ".exe" if sys.platform == "win32" else ""
            # Prefer the app's own folder (same drive -> instant, atomic rename on swap)
            try:
                fd, temp_path = tempfile.mkstemp(prefix="PageSmith_update_", suffix=suffix,
                                                 dir=os.path.dirname(real_exe_path()))
            except OSError:
                fd, temp_path = tempfile.mkstemp(prefix="PageSmith_update_", suffix=suffix)
            os.close(fd)

            with urllib.request.urlopen(req, timeout=60) as resp:
                total_size = int(resp.headers.get("Content-Length", 0))
                downloaded = 0
                with open(temp_path, "wb") as f:
                    while True:
                        if self.isInterruptionRequested():
                            f.close()
                            if os.path.exists(temp_path):
                                os.remove(temp_path)
                            return
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        f.write(chunk)
                        downloaded += len(chunk)
                        if total_size > 0:
                            self.progress.emit(int((downloaded / total_size) * 100))

            # Sanity check: reject truncated downloads or HTML error pages
            if downloaded < 5 * 1024 * 1024 or (total_size > 0 and downloaded != total_size):
                raise RuntimeError(f"Incomplete binary download ({downloaded} bytes received).")

            self.finished.emit(temp_path)
        except Exception as exc:
            if temp_path and os.path.exists(temp_path):
                try:
                    os.remove(temp_path)
                except OSError:
                    pass
            self.failed.emit(str(exc))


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
        prog = QProgressDialog(f"Downloading PageSmith {latest_tag}...", "Cancel", 0, 100, self.ctx.window)
        prog.setWindowTitle("Updating PageSmith")
        prog.setWindowModality(Qt.WindowModal)
        prog.setMinimumDuration(0)
        prog.setValue(0)

        self._downloader = UpdateDownloadWorker(download_url, self.ctx.app_version)
        self._downloader.progress.connect(prog.setValue)
        prog.canceled.connect(self._downloader.requestInterruption)

        def on_downloaded(temp_bin_path: str):
            prog.close()
            self._apply_binary_replacement(temp_bin_path)

        def on_failed(err: str):
            prog.close()
            QMessageBox.critical(self.ctx.window, "Update Failed", f"Failed to download update:\n{err}")

        self._downloader.finished.connect(on_downloaded)
        self._downloader.failed.connect(on_failed)
        self._downloader.start()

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
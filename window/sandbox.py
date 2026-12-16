"""Windows local sandbox for the CUA client.

This is a *process-level* sandbox, not a VM:
- file tools are confined to ROOT (path traversal is rejected);
- PowerShell children run in a Job Object with memory / process limits and
  kill-on-close, so a runaway command cannot leak descendants;
- the inherited environment is scrubbed (temp/appdata point inside ROOT).

It does NOT provide OS-level isolation: PowerShell can still read absolute
paths outside ROOT and can use the network. Run untrusted code in a VM if you
need real isolation.
"""
import ctypes
import os
import subprocess
import sys
import threading
import time

# ---- Job Object definitions (Win32) -------------------------------------
JOB_OBJECT_LIMIT_PROCESS_MEMORY = 0x00000100
JOB_OBJECT_LIMIT_JOB_MEMORY = 0x00000200
JOB_OBJECT_LIMIT_ACTIVE_PROCESS = 0x00000008
JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE = 0x00002000
JobObjectExtendedLimitInformation = 9


class _IO_COUNTERS(ctypes.Structure):
    _fields_ = [
        ("ReadOperationCount", ctypes.c_ulonglong),
        ("WriteOperationCount", ctypes.c_ulonglong),
        ("OtherOperationCount", ctypes.c_ulonglong),
        ("ReadTransferCount", ctypes.c_ulonglong),
        ("WriteTransferCount", ctypes.c_ulonglong),
        ("OtherTransferCount", ctypes.c_ulonglong),
    ]


class _JOBOBJECT_BASIC_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("PerProcessUserTimeLimit", ctypes.c_int64),
        ("PerJobUserTimeLimit", ctypes.c_int64),
        ("LimitFlags", ctypes.c_uint32),
        ("MinimumWorkingSetSize", ctypes.c_size_t),
        ("MaximumWorkingSetSize", ctypes.c_size_t),
        ("ActiveProcessLimit", ctypes.c_uint32),
        ("Affinity", ctypes.c_size_t),
        ("PriorityClass", ctypes.c_uint32),
        ("SchedulingClass", ctypes.c_uint32),
    ]


class _JOBOBJECT_EXTENDED_LIMIT_INFORMATION(ctypes.Structure):
    _fields_ = [
        ("BasicLimitInformation", _JOBOBJECT_BASIC_LIMIT_INFORMATION),
        ("IoInfo", _IO_COUNTERS),
        ("ProcessMemoryLimit", ctypes.c_size_t),
        ("JobMemoryLimit", ctypes.c_size_t),
        ("PeakProcessMemoryUsed", ctypes.c_size_t),
        ("PeakJobMemoryUsed", ctypes.c_size_t),
    ]


class SandboxError(Exception):
    pass


class Sandbox:
    def __init__(
        self,
        root: str,
        max_memory_mb: int = 1024,
        max_processes: int = 8,
        default_timeout: int = 60,
        output_limit: int = 20000,
    ):
        self.root = os.path.abspath(os.path.expanduser(root))
        os.makedirs(self.root, exist_ok=True)
        for sub in ("screenshots", ".tmp", "appdata", ".bin"):
            os.makedirs(os.path.join(self.root, sub), exist_ok=True)
        self._real_python = self._find_real_python()
        self._write_python_shims()
        self.max_memory_mb = max_memory_mb
        self.max_processes = max_processes
        self.default_timeout = default_timeout
        self.output_limit = output_limit

    # ---- paths -----------------------------------------------------
    def resolve(self, path: str) -> str:
        p = (path or ".").strip()
        if not os.path.isabs(p):
            p = os.path.join(self.root, p)
        p = os.path.abspath(p)
        try:
            inside = os.path.commonpath(
                [os.path.normcase(self.root), os.path.normcase(p)]
            ) == os.path.normcase(self.root)
        except ValueError:
            inside = False
        if not inside:
            raise SandboxError(
                f"路径越界：{path!r} 不在沙箱目录 {self.root} 内"
            )
        return p

    def rel(self, path: str) -> str:
        return os.path.relpath(path, self.root)

    # ---- environment ----------------------------------------------
    def _find_real_python(self):
        """Locate a real python.exe.

        When frozen (PyInstaller exe) sys.executable is the GUI exe itself, so
        fall back to registry / PATH (skipping the Microsoft Store alias, which
        hangs under the scrubbed sandbox environment) / common install dirs.
        """
        if not getattr(sys, "frozen", False):
            real = sys.executable
            if real and os.path.isfile(real):
                return real
        cands = []
        try:
            import winreg

            for root, sub in (
                (winreg.HKEY_CURRENT_USER, r"SOFTWARE\Python\PythonCore"),
                (winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Python\PythonCore"),
            ):
                try:
                    with winreg.OpenKey(root, sub) as k:
                        i = 0
                        while True:
                            try:
                                ver = winreg.EnumKey(k, i)
                                i += 1
                            except OSError:
                                break
                            try:
                                with winreg.OpenKey(k, ver + r"\InstallPath") as ik:
                                    p, _ = winreg.QueryValueEx(ik, "")
                                    exe = os.path.join(p, "python.exe")
                                    if os.path.isfile(exe):
                                        cands.append(exe)
                            except OSError:
                                pass
                except OSError:
                    pass
        except Exception:
            pass
        try:
            import shutil

            for name in ("python.exe", "python3.exe"):
                p = shutil.which(name)
                if p and "windowsapps" not in p.lower():
                    cands.append(p)
        except Exception:
            pass
        local = os.environ.get("LOCALAPPDATA", "")
        for base in (
            os.path.join(local, "Programs", "Python"),
            os.path.join(local, "Python"),
        ):
            try:
                if os.path.isdir(base):
                    for d in sorted(os.listdir(base), reverse=True):
                        exe = os.path.join(base, d, "python.exe")
                        if os.path.isfile(exe):
                            cands.append(exe)
            except Exception:
                pass
        for c in cands:
            if c.lower().endswith("python.exe") and os.path.isfile(c):
                return c
        return None

    def _write_python_shims(self):
        """Shim python/python3 to the real interpreter.

        The Microsoft Store alias (WindowsApps\\python.exe) hangs when launched
        with a scrubbed USERPROFILE/LOCALAPPDATA (it tries to register/install).
        Putting shims first on PATH avoids that.
        """
        try:
            real = self._real_python
            for name in ("python.cmd", "python3.cmd"):
                path = os.path.join(self.root, ".bin", name)
                if real:
                    content = f'@echo off\r\n"{real}" %*\r\n'
                else:
                    content = (
                        "@echo off\r\n"
                        "echo [sandbox] Python interpreter not found 1>&2\r\n"
                        "exit /b 1\r\n"
                    )
                with open(path, "w", encoding="ascii", errors="ignore") as f:
                    f.write(content)
        except Exception:
            pass

    def env(self) -> dict:
        root = self.root
        tmp = os.path.join(root, ".tmp")
        appdata = os.path.join(root, "appdata")
        base_path = os.environ.get(
            "PATH", r"C:\Windows\System32;C:\Windows"
        )
        real_py = self._real_python or self._find_real_python()
        py_dir = os.path.dirname(real_py) if real_py else ""
        shim_dir = os.path.join(root, ".bin")
        path = shim_dir + (os.pathsep + py_dir if py_dir else "") + os.pathsep + base_path
        return {
            "PATH": path,
            "SystemRoot": os.environ.get("SystemRoot", r"C:\Windows"),
            "WINDIR": os.environ.get("WINDIR", r"C:\Windows"),
            "SystemDrive": os.environ.get("SystemDrive", "C:"),
            "COMSPEC": os.environ.get(
                "COMSPEC", r"C:\Windows\System32\cmd.exe"
            ),
            "PATHEXT": os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD"),
            "USERPROFILE": root,
            "HOME": root,
            "TEMP": tmp,
            "TMP": tmp,
            "APPDATA": appdata,
            "LOCALAPPDATA": appdata,
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
        }

    # ---- Job Object ------------------------------------------------
    def _create_job(self):
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            job = kernel32.CreateJobObjectW(None, None)
            if not job:
                return None
            info = _JOBOBJECT_EXTENDED_LIMIT_INFORMATION()
            info.BasicLimitInformation.LimitFlags = (
                JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
                | JOB_OBJECT_LIMIT_PROCESS_MEMORY
                | JOB_OBJECT_LIMIT_JOB_MEMORY
                | JOB_OBJECT_LIMIT_ACTIVE_PROCESS
            )
            info.BasicLimitInformation.ActiveProcessLimit = self.max_processes
            mb = 1024 * 1024
            info.ProcessMemoryLimit = self.max_memory_mb * mb
            info.JobMemoryLimit = self.max_memory_mb * mb
            ok = kernel32.SetInformationJobObject(
                job,
                JobObjectExtendedLimitInformation,
                ctypes.byref(info),
                ctypes.sizeof(info),
            )
            if not ok:
                kernel32.CloseHandle(job)
                return None
            return (kernel32, job)
        except Exception:
            return None

    @staticmethod
    def _assign_job(job_tuple, proc):
        if not job_tuple:
            return False
        try:
            kernel32, job = job_tuple
            return bool(
                kernel32.AssignProcessToJobObject(job, int(proc._handle))
            )
        except Exception:
            return False

    def _close_job(self, job_tuple, terminate=False):
        if not job_tuple:
            return
        try:
            kernel32, job = job_tuple
            if terminate:
                kernel32.TerminateJobObject(job, 1)
            kernel32.CloseHandle(job)
        except Exception:
            pass

    # ---- command execution ----------------------------------------
    def _kill_tree(self, proc, job):
        """Terminate the command and every descendant (Job Object + taskkill tree)."""
        if job:
            self._close_job(job, terminate=True)
        try:
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
        except Exception:
            pass
        try:
            proc.kill()
        except Exception:
            pass

    def run_powershell(
        self, command: str, timeout: int | None = None, stop_event=None
    ) -> dict:
        timeout = max(1, min(int(timeout or self.default_timeout), 300))
        wrapped = (
            "$ProgressPreference='SilentlyContinue';"
            "[Console]::OutputEncoding=[System.Text.Encoding]::UTF8;"
            "$ErrorActionPreference='Continue';\n" + command
        )
        creationflags = 0
        for flag in ("CREATE_NO_WINDOW", "CREATE_NEW_PROCESS_GROUP"):
            creationflags |= getattr(subprocess, flag, 0)
        job = self._create_job()
        started = time.time()
        timed_out = False
        stopped = False
        job_assigned = False
        rc = -1
        chunks = []
        reader_done = threading.Event()
        proc = None
        try:
            proc = subprocess.Popen(
                [
                    "powershell.exe",
                    "-NoLogo",
                    "-NoProfile",
                    "-NonInteractive",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-Command",
                    wrapped,
                ],
                cwd=self.root,
                env=self.env(),
                # 关键：命令不得从父进程/控制台读输入，否则 `python -`、Read-Host 之类会永久挂起
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                text=True,
                encoding="utf-8",
                errors="replace",
                creationflags=creationflags,
            )
            job_assigned = self._assign_job(job, proc)

            def _reader():
                try:
                    for line in proc.stdout:
                        chunks.append(line)
                except Exception:
                    pass
                finally:
                    reader_done.set()

            threading.Thread(target=_reader, daemon=True).start()
            while not reader_done.wait(0.15):
                if stop_event is not None and stop_event.is_set():
                    stopped = True
                    self._kill_tree(proc, job)
                    job = None
                    break
                if time.time() - started > timeout:
                    timed_out = True
                    self._kill_tree(proc, job)
                    job = None
                    break
            if not reader_done.wait(4):
                # 孤儿进程仍占着 stdout 管道：不等待 reader（daemon 线程会在其退出后自行结束），
                # 也不要在这里 close(proc.stdout)——会与阻塞中的 reader 线程抢锁导致死锁
                pass
            try:
                rc = proc.wait(timeout=3)
            except Exception:
                rc = -1
        finally:
            self._close_job(job)
        output = "".join(chunks)
        if timed_out:
            output += f"\n[timeout] 命令超过 {timeout}s，已终止"
        if stopped:
            output += "\n[stopped] 用户请求停止，已终止命令"
        return {
            "exit_code": rc,
            "output": output[-self.output_limit:],
            "timed_out": timed_out,
            "stopped": stopped,
            "job_object": bool(job_assigned),
            "elapsed": round(time.time() - started, 2),
        }

    # ---- file helpers ---------------------------------------------
    def list_dir(self, path: str = ".", limit: int = 200) -> list:
        target = self.resolve(path)
        if not os.path.isdir(target):
            raise SandboxError(f"不是目录：{path}")
        items = []
        for name in sorted(os.listdir(target))[:limit]:
            full = os.path.join(target, name)
            try:
                st = os.stat(full)
                items.append({
                    "name": name,
                    "type": "dir" if os.path.isdir(full) else "file",
                    "size": st.st_size if os.path.isfile(full) else None,
                    "modified": time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)
                    ),
                })
            except OSError:
                continue
        return items

    def read_file(self, path: str, max_chars: int = 20000) -> str:
        target = self.resolve(path)
        if not os.path.isfile(target):
            raise SandboxError(f"文件不存在：{path}")
        with open(target, "rb") as f:
            raw = f.read(max_chars * 4 + 4)
        text = raw.decode("utf-8", errors="replace")
        if len(text) > max_chars:
            text = text[:max_chars] + f"\n...[截断，共 {len(raw)} 字节]"
        return text

    def write_file(self, path: str, content: str, append: bool = False) -> str:
        target = self.resolve(path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        with open(target, "a" if append else "w", encoding="utf-8") as f:
            f.write(content)
        return self.rel(target)

    def make_dir(self, path: str) -> str:
        target = self.resolve(path)
        os.makedirs(target, exist_ok=True)
        return self.rel(target)

    def delete_path(self, path: str) -> str:
        target = self.resolve(path)
        if os.path.normcase(target) == os.path.normcase(self.root):
            raise SandboxError("不允许删除沙箱根目录")
        if os.path.isdir(target):
            import shutil

            shutil.rmtree(target)
        elif os.path.exists(target):
            os.remove(target)
        return self.rel(target)

"""Local process-level sandbox for the macOS CUA client.

This is not a VM and gives no OS-level security isolation. What it does:
- confines file-tool paths to ROOT (resolved through realpath, blocking `..` and symlink escapes);
- runs shell commands with a scrubbed environment and a fresh process group,
  killing the whole process group on timeout or stop;
- keeps temp/appdata directories inside ROOT and limits captured output.
"""

import os
import shutil
import signal
import subprocess
import threading
import time


class SandboxError(Exception):
    pass


class Sandbox:
    def __init__(
        self,
        root,
        max_memory_mb=1024,
        max_processes=8,
        default_timeout=60,
        output_limit=20000,
    ):
        self.root = os.path.abspath(os.path.expanduser(str(root or "~/CUA-Sandbox")))
        self.max_memory_mb = int(max_memory_mb)
        self.max_processes = int(max_processes)
        self.default_timeout = int(default_timeout)
        self.output_limit = int(output_limit)
        for sub in ("screenshots", ".tmp", ".bin"):
            os.makedirs(os.path.join(self.root, sub), exist_ok=True)
        self._root_real = os.path.realpath(self.root)

    # ------------------------------------------------------------------ paths
    def resolve(self, path):
        raw = str(path).strip() if path is not None else "."
        if not raw:
            raw = "."
        if not os.path.isabs(raw):
            raw = os.path.join(self.root, raw)
        candidate = os.path.realpath(os.path.abspath(raw))
        try:
            inside = os.path.commonpath([self._root_real, candidate]) == self._root_real
        except ValueError:
            inside = False
        if not inside:
            raise SandboxError(
                f"路径越界：{path!r} 不在沙箱目录 {self.root} 内"
            )
        return candidate

    def rel(self, path):
        return os.path.relpath(self.resolve(path), self._root_real)

    # -------------------------------------------------------------------- env
    def env(self):
        root = self.root
        tmp = os.path.join(root, ".tmp")
        path_dirs = [os.path.join(root, ".bin"), "/usr/bin", "/bin", "/usr/sbin", "/sbin"]
        for extra in ("/opt/homebrew/bin", "/usr/local/bin"):
            if os.path.isdir(extra) and extra not in path_dirs:
                path_dirs.append(extra)
        return {
            "HOME": root,
            "USERPROFILE": root,
            "TMPDIR": tmp,
            "TMP": tmp,
            "TEMP": tmp,
            "PATH": os.pathsep.join(path_dirs),
            "SHELL": "/bin/zsh",
            "LANG": "en_US.UTF-8",
            "LC_ALL": "en_US.UTF-8",
            "TERM": "dumb",
            "NO_COLOR": "1",
            "PYTHONIOENCODING": "utf-8",
            "PYTHONUTF8": "1",
            "PYTHONDONTWRITEBYTECODE": "1",
        }

    # ------------------------------------------------------------------ shell
    @staticmethod
    def _kill_process_group(proc):
        try:
            pgid = os.getpgid(proc.pid)
        except Exception:
            pgid = None
        if pgid is not None:
            try:
                os.killpg(pgid, signal.SIGTERM)
            except Exception:
                pass
            time.sleep(0.15)
            try:
                os.killpg(pgid, signal.SIGKILL)
            except Exception:
                pass
        try:
            proc.kill()
        except Exception:
            pass
        try:
            proc.wait(timeout=2)
        except Exception:
            pass

    def run_shell(self, command, timeout=None, stop_event=None):
        try:
            timeout = int(timeout if timeout is not None else self.default_timeout)
        except Exception:
            timeout = self.default_timeout
        timeout = max(1, min(300, timeout))
        command = str(command or "")
        started = time.time()
        chunks = []
        timed_out = False
        stopped = False
        proc = subprocess.Popen(
            ["/bin/zsh", "-f", "-c", command],
            cwd=self.root,
            env=self.env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            start_new_session=True,
        )

        def reader():
            try:
                while True:
                    data = proc.stdout.read(4096)
                    if not data:
                        break
                    chunks.append(data)
            except Exception:
                pass

        th = threading.Thread(target=reader, daemon=True)
        th.start()
        while True:
            rc = proc.poll()
            if rc is not None:
                break
            if stop_event is not None and stop_event.is_set():
                stopped = True
                self._kill_process_group(proc)
                break
            if time.time() - started > timeout:
                timed_out = True
                self._kill_process_group(proc)
                break
            time.sleep(0.1)
        try:
            proc.wait(timeout=2)
        except Exception:
            pass
        th.join(timeout=1.0)
        try:
            if proc.stdout:
                proc.stdout.close()
        except Exception:
            pass
        output = "".join(chunks)
        if timed_out:
            output += f"\n[timeout] 命令超过 {timeout}s，已终止"
        if stopped:
            output += "\n[stopped] 用户请求停止，已终止命令"
        return {
            "exit_code": proc.returncode,
            "output": output[-self.output_limit:],
            "timed_out": timed_out,
            "stopped": stopped,
            "process_group": True,
            "elapsed": round(time.time() - started, 2),
        }

    # ------------------------------------------------------------------ files
    def list_dir(self, path=".", limit=200):
        target = self.resolve(path)
        if not os.path.isdir(target):
            raise SandboxError(f"不是目录：{path}")
        try:
            limit = max(1, min(1000, int(limit)))
        except Exception:
            limit = 200
        entries = []
        names = sorted(os.listdir(target))
        for name in names[:limit]:
            full = os.path.join(target, name)
            try:
                st = os.stat(full)
            except OSError:
                continue
            entries.append(
                {
                    "name": name,
                    "type": "dir" if os.path.isdir(full) else "file",
                    "size": st.st_size,
                    "modified": time.strftime(
                        "%Y-%m-%d %H:%M:%S", time.localtime(st.st_mtime)
                    ),
                }
            )
        return entries

    def read_file(self, path, max_chars=20000):
        target = self.resolve(path)
        if not os.path.isfile(target):
            raise FileNotFoundError(f"文件不存在：{path}")
        with open(target, "rb") as f:
            raw = f.read()
        text = raw.decode("utf-8", errors="replace")
        try:
            max_chars = max(1, int(max_chars))
        except Exception:
            max_chars = 20000
        if len(text) > max_chars:
            text = text[:max_chars] + f"\n...[截断，共 {len(raw)} 字节]"
        return text

    def write_file(self, path, content, append=False):
        target = self.resolve(path)
        parent = os.path.dirname(target)
        if parent:
            os.makedirs(parent, exist_ok=True)
        mode = "a" if append else "w"
        with open(target, mode, encoding="utf-8", newline="") as f:
            f.write(str(content))
        return self.rel(target)

    def make_dir(self, path):
        target = self.resolve(path)
        os.makedirs(target, exist_ok=True)
        return self.rel(target)

    def delete_path(self, path):
        target = self.resolve(path)
        if target == self._root_real:
            raise SandboxError("不允许删除沙箱根目录")
        if os.path.isdir(target) and not os.path.islink(target):
            shutil.rmtree(target)
        elif os.path.lexists(target):
            os.remove(target)
        else:
            raise FileNotFoundError(f"路径不存在：{path}")
        return os.path.relpath(target, self._root_real)

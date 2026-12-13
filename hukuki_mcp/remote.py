"""Run the temporary HTTPS tunnel and its protected listener together."""

import json
import re
import secrets
import subprocess
import sys
import time

import httpx
from filelock import FileLock, Timeout

from .config import DATA, ROOT


class ExistingWindowsTunnel:
    """Keep the already running tunnel while replacing its supervisor/listener."""

    def __init__(self, pid):
        import _winapi

        self.api = _winapi
        self.pid = pid
        self.handle = _winapi.OpenProcess(0x101001, False, pid)

    def poll(self):
        if self.api.WaitForSingleObject(self.handle, 0) == self.api.WAIT_TIMEOUT:
            return None
        return self.api.GetExitCodeProcess(self.handle)

    def wait(self, timeout=None):
        milliseconds = int(timeout * 1000) if timeout is not None else 0xFFFFFFFF
        if self.api.WaitForSingleObject(self.handle, milliseconds) == self.api.WAIT_TIMEOUT:
            raise subprocess.TimeoutExpired("existing cloudflared", timeout)
        return self.api.GetExitCodeProcess(self.handle)

    def kill(self):
        self.api.TerminateProcess(self.handle, 1)

    def close(self):
        self.api.CloseHandle(self.handle)


def run(existing_tunnel_pid=None):
    DATA.mkdir(parents=True, exist_ok=True)
    lock = FileLock(str(DATA / "remote.lock"), timeout=0)
    try:
        lock.acquire()
    except Timeout:
        return
    stop, state = DATA / "remote.stop", DATA / "remote-state.json"
    children = []
    log = None
    tunnel_log = None
    existing_tunnel = None
    try:
        stop.unlink(missing_ok=True)
        key_path = DATA / "mve-owner-key.txt"
        if not key_path.exists():
            key_path.write_text(secrets.token_urlsafe(24), encoding="utf-8")
            if sys.platform == "win32":
                sid = subprocess.check_output(["whoami", "/user", "/fo", "csv", "/nh"], text=True).strip().split(",")[-1].strip('"')
                subprocess.run(["icacls", str(key_path), "/inheritance:r", "/grant:r", f"*{sid}:(F)"], check=True, capture_output=True)
            else:
                key_path.chmod(0o600)
        executable = DATA / "bin" / ("cloudflared.exe" if sys.platform == "win32" else "cloudflared")
        if not executable.exists():
            raise FileNotFoundError("Cloudflared data/bin altında bulunamadı.")
        flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
        tunnel_path = DATA / "tunnel.log"
        if existing_tunnel_pid is not None:
            if sys.platform != "win32":
                raise ValueError("Tunnel adoption is Windows-only.")
            previous = json.loads(state.read_text(encoding="utf-8"))
            if previous["tunnel_pid"] != existing_tunnel_pid:
                raise ValueError("Tunnel PID does not match saved state.")
            existing_tunnel = ExistingWindowsTunnel(existing_tunnel_pid)
            tunnel = existing_tunnel
        else:
            tunnel_log = tunnel_path.open("w", encoding="utf-8")
            tunnel = subprocess.Popen([str(executable), "--no-autoupdate", "tunnel", "--url", "http://127.0.0.1:8766", "--protocol", "http2"],
                stdout=tunnel_log, stderr=subprocess.STDOUT, cwd=ROOT, creationflags=flags)
        children.append(tunnel)
        state.write_text(json.dumps({"state": "starting", "tunnel_pid": tunnel.pid}), encoding="utf-8")
        public_url = None
        for _ in range(90):
            if stop.exists() or tunnel.poll() is not None:
                raise RuntimeError("Tünel başlamadı; data/tunnel.log kontrol edin.")
            match = re.search(r"https://[a-z0-9-]+\.trycloudflare\.com", tunnel_path.read_text(encoding="utf-8", errors="replace"))
            if match:
                public_url = match[0]
                break
            time.sleep(1)
        if not public_url:
            raise TimeoutError("Tünel adresi alınamadı.")
        (DATA / "remote-config.json").write_text(json.dumps({"public_url": public_url}), encoding="utf-8")
        log = (DATA / "remote-server.log").open("a", encoding="utf-8")
        server = subprocess.Popen([sys.executable, "-m", "hukuki_mcp.remote_app"], stdout=log, stderr=subprocess.STDOUT, cwd=ROOT, creationflags=flags)
        children.append(server)
        for _ in range(60):
            if stop.exists() or server.poll() is not None:
                raise RuntimeError("Remote sunucu başlamadı; remote-server.log kontrol edin.")
            try:
                response = httpx.get("http://127.0.0.1:8766/health", timeout=2)
                if response.status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(1)
        else:
            raise TimeoutError("Remote sağlık kontrolü tamamlanmadı.")
        info = {"state": "running", "name": "MVE", "url": public_url + "/mcp", "server_pid": server.pid, "tunnel_pid": tunnel.pid}
        state.write_text(json.dumps(info, indent=2), encoding="utf-8")
        (ROOT / "MVE-BAGLANTI.md").write_text(
            "# MVE geçici uzak bağlantı\n\n"
            f"MCP adresi: `{public_url}/mcp`\n\n"
            "Ad: **MVE**. Kimlik doğrulama: **OAuth**. Dinamik istemci kaydı var; istemci kimliği ve sırrını boş bırakın.\n\n"
            "Bağlanırken MVE giriş sayfası açılır. Anahtar `data/mve-owner-key.txt` dosyasındadır; ChatGPT şifresi değildir.\n\n"
            "ChatGPT web'de geliştirici modu ve özel MCP bağlantısı gerekir; arayüz/hesap desteğine göre telefon uygulamasında seçilebilirliği ayrıca deneyin.\n\n"
            "Bilgisayar ve tünel açık kalmalıdır. Uyku/ağ kesintisinde erişim durur. Tüneli yeniden başlatınca adres değişebilir; bu dosyadaki yeni adresi kullanın.\n\n"
            "Başlat: MVE-REMOTE-BASLAT.cmd. Durdur: MVE-REMOTE-DURDUR.cmd. Durum: MVE-REMOTE-DURUM.cmd.\n",
            encoding="utf-8")
        while not stop.exists() and all(p.poll() is None for p in children):
            time.sleep(2)
        state.write_text(json.dumps({**info, "state": "stopped" if stop.exists() else "failed"}), encoding="utf-8")
    except Exception as exc:  # noqa: BLE001 - record failure and close both owned processes
        state.write_text(json.dumps({"state": "failed", "error": str(exc)}), encoding="utf-8")
    finally:
        for process in reversed(children):
            if process.poll() is None:
                if sys.platform == "win32":
                    # The venv launcher has a child Python process on Windows.
                    # Close this owned tree so a stale listener cannot survive.
                    subprocess.run(
                        ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                        check=False, capture_output=True, timeout=15,
                        creationflags=subprocess.CREATE_NO_WINDOW,
                    )
                else:
                    process.terminate()
                try:
                    process.wait(timeout=10)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        if log:
            log.close()
        if tunnel_log:
            tunnel_log.close()
        if existing_tunnel:
            existing_tunnel.close()
        lock.release()


if __name__ == "__main__":
    import argparse

    parser = argparse.ArgumentParser()
    parser.add_argument("--existing-tunnel-pid", type=int)
    run(parser.parse_args().existing_tunnel_pid)

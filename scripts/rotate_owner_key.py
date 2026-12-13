"""MVE giriş anahtarını döndürür: anahtar dosyası VE kayıtlı istemci deposu (oauth-clients.enc) birlikte yeniden şifrelenir.

Neden gerekli: oauth-clients.enc'in şifre anahtarı giriş anahtarından türetilir (OwnerOAuth). Yalnız anahtar dosyasını
değiştirmek depoyu okunamaz yapar; servis "boş başlar" ve Claude/ChatGPT/Notion/Cursor/Grok/Perplexity bağlantıları kopar.
Bu betik depoyu eski anahtarla okuyup yeni anahtarla yazar; sayılar (istemci, kod, erişim ve yenileme belirteci) aynı
değilse hiçbir şeyi değiştirmeden durur. Eski dosyalar ``anahtar-yedek-<zaman>/`` içine kopyalanır.

Kullanım (anahtar ASLA ekrana basılmaz):
  python scripts/rotate_owner_key.py --generate YENI-ANAHTAR.txt          # 6 rastgele kelime üretir, dosyaya yazar
  python scripts/rotate_owner_key.py --apply YENI-ANAHTAR.txt --data-dir /var/lib/mve --public-url https://...
VPS'te --apply'dan önce ``systemctl stop mve`` gerekir (servis çalışırken reddedilir); sonra ``systemctl start mve``.
Başarı iletisini görmeden servisi BAŞLATMAYIN ve anahtar dosyasını silmeyin. Hata iletisi "geri yüklendi" diyorsa eski durum geri gelmiştir.
VPS: ``PYTHONPATH=/opt/mve/current /opt/mve/current/.venv/bin/python rotate_owner_key.py ...`` (kelime listesi betikle aynı klasörde olmalı).
"""

from __future__ import annotations

import argparse
import math
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if (ROOT / "hukuki_mcp").is_dir():
    sys.path.insert(0, str(ROOT))  # VPS'te /root'tan çalışırken PYTHONPATH=/opt/mve/current verin

WORD_FILE = Path(__file__).with_name("kelime_listesi_tr.txt")
WORD_COUNT = 6
MIN_KEY_LENGTH = 24  # OwnerOAuth ile aynı sınır
MIN_WORDS = 1000


class RotateError(Exception):
    """Döndürme güvenle yapılamadı; hiçbir dosya değiştirilmedi."""


def load_words(path: Path = WORD_FILE) -> list[str]:
    words: list[str] = []
    seen: set[str] = set()
    for line in path.read_text(encoding="utf-8").split():
        if re.fullmatch(r"[a-z]{4,7}", line) and line not in seen:
            seen.add(line)
            words.append(line)
    if len(words) < MIN_WORDS:
        raise RotateError(f"Kelime listesi yetersiz ({len(words)} < {MIN_WORDS}).")
    return words


def generate_key(words: list[str] | None = None, count: int = WORD_COUNT) -> str:
    words = words or load_words()
    chosen: list[str] = []
    while len(chosen) < count:
        word = secrets.choice(words)
        if word not in chosen:
            chosen.append(word)
    return "-".join(chosen)


def entropy_bits(word_total: int, count: int = WORD_COUNT) -> float:
    return count * math.log2(word_total)


def check_key(key: str) -> None:
    if key != key.strip() or any(ch.isspace() for ch in key):
        raise RotateError("Anahtarda boşluk/satır sonu olmamalı.")
    if len(key) < MIN_KEY_LENGTH:
        raise RotateError(f"Anahtar en az {MIN_KEY_LENGTH} karakter olmalı (şu an {len(key)}).")
    if len(set(key)) < 10:
        raise RotateError("Anahtar çok tekrarlı; daha rastgele bir ifade seçin.")
    parts = [p for p in key.split("-") if p]
    if len(parts) > 1 and len(set(parts)) < len(parts):
        raise RotateError("Anahtardaki kelimeler birbirini tekrar ediyor.")


def service_active(name: str = "mve") -> bool:
    """Linux'ta mve servisi çalışıyor mu (systemctl yoksa False: yerel/test ortamı)."""
    if shutil.which("systemctl") is None:
        return False
    # Restart=always: çöküp yeniden başlamayı bekleyen servis "activating" görünür; yalnız inactive/failed güvenlidir.
    state = subprocess.run(["systemctl", "is-active", name], check=False, capture_output=True, text=True).stdout.strip()
    return state not in ("inactive", "failed", "unknown", "")


def _counts(auth) -> dict[str, int]:
    return {
        "istemci": len(auth.clients),
        "kod": len(auth.codes),
        "erisim_belirteci": len(auth.access),
        "yenileme_belirteci": len(auth.refresh),
        "bekleyen": len(auth.pending),
    }


def _copy_state(source, target) -> None:
    target.clients, target.codes = dict(source.clients), dict(source.codes)
    target.access, target.refresh = dict(source.access), dict(source.refresh)
    target.pending, target.failures = dict(source.pending), list(source.failures)


def _swap(source: Path, target: Path) -> None:
    os.replace(source, target)


def _secure_write(path: Path, text: str) -> None:
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as handle:
        handle.write(text)
        handle.flush()
        os.fsync(handle.fileno())


def _fsync_path(path: Path) -> None:
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:  # Windows: dizin açılamaz
        return
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _chown(path: Path, owner) -> None:
    if hasattr(os, "chown") and hasattr(os, "geteuid") and os.geteuid() == 0:
        os.chown(path, owner.st_uid, owner.st_gid)


def _restore(backup: Path, key_file: Path, store: Path, owner) -> None:
    """Yedekteki eski anahtar+depoyu geri yazar (döndürme yarıda kalırsa)."""
    for name, target in (("oauth-clients.enc", store), ("mve-owner-key.txt", key_file)):
        source = backup / name
        if source.exists():
            temporary = target.with_name(target.name + ".geri")
            shutil.copy2(source, temporary)
            os.chmod(temporary, 0o600)
            _chown(temporary, owner)
            os.replace(temporary, target)
        elif target.exists() and name == "oauth-clients.enc":
            target.unlink()  # döndürmeden önce depo yoktu


def rotate(data_dir: Path, new_key: str, public_url: str, *, check_service: bool = True) -> dict:
    from hukuki_mcp.remote_auth import OwnerOAuth

    data = Path(data_dir)
    key_file, store = data / "mve-owner-key.txt", data / "oauth-clients.enc"
    env_key = os.getenv("MVE_OWNER_KEY_FILE")
    if env_key and Path(env_key).resolve() != key_file.resolve():
        raise RotateError("MVE_OWNER_KEY_FILE veri dizinindeki mve-owner-key.txt'den farklı bir yolu gösteriyor; desteklenmiyor.")
    if check_service and service_active():
        raise RotateError("mve servisi çalışıyor; önce `systemctl stop mve` yapın (çalışan servis eski depoyu geri yazar).")
    check_key(new_key)
    if not key_file.is_file():
        raise RotateError("Mevcut anahtar dosyası bulunamadı.")
    old_key = key_file.read_text(encoding="utf-8").strip()
    if new_key == old_key:
        raise RotateError("Yeni anahtar mevcut anahtarla aynı.")

    old = OwnerOAuth(public_url, old_key, client_store=store if store.exists() else None)
    if old.store_error:
        raise RotateError(f"Mevcut depo mevcut anahtarla okunamadı ({old.store_error}); hiçbir şey değiştirilmedi.")
    if store.exists():
        # public_url depodakiyle uyuşmazsa OwnerOAuth depoyu SESSİZCE boş yükler; boş durumu "döndürmek" gerçek içeriği kaybettirir.
        saved = old._load_saved_store()
        if saved is None:
            raise RotateError("Mevcut depo okunamadı; hiçbir şey değiştirilmedi.")
        if saved.get("public_url") != old.public_url:
            raise RotateError(
                "Depodaki public_url verilen --public-url ile aynı değil; yanlış adresle döndürme istemcileri silerdi. "
                "Hiçbir şey değiştirilmedi."
            )
    before = _counts(old)

    stage = data / f".rotasyon-{int(time.time())}"
    stage.mkdir(mode=0o700)
    try:
        staged_store = stage / "oauth-clients.enc"
        new = OwnerOAuth(public_url, new_key, client_store=staged_store)
        _copy_state(old, new)
        new.save_clients()
        verify = OwnerOAuth(public_url, new_key, client_store=staged_store)
        after = _counts(verify)
        if verify.store_error or after != before:
            raise RotateError(f"Doğrulama başarısız: önce {before}, sonra {after} ({verify.store_error}). Hiçbir şey değiştirilmedi.")
        staged_key = stage / "mve-owner-key.txt"
        _secure_write(staged_key, new_key)
        # İzin ve sahiplik DEĞİŞTİRMEDEN ÖNCE ayarlanır: arada çökme servisin anahtarı okuyamamasına yol açmasın.
        owner = key_file.stat()
        os.chmod(staged_store, 0o600)
        with open(staged_store, "rb+") as handle:
            os.fsync(handle.fileno())
        for path in (staged_store, staged_key):
            _chown(path, owner)

        backup = data / f"anahtar-yedek-{time.strftime('%Y%m%dT%H%M%S')}"
        backup.mkdir(mode=0o700)
        shutil.copy2(key_file, backup / "mve-owner-key.txt")
        if store.exists():
            shutil.copy2(store, backup / "oauth-clients.enc")
        try:
            _swap(staged_store, store)
            _swap(staged_key, key_file)
            _fsync_path(data)
            # Canlı dosyalarla yeniden doğrula (yeni anahtar + yeni depo gerçekten uyumlu mu).
            live = OwnerOAuth(public_url, key_file.read_text(encoding="utf-8").strip(), client_store=store)
            if live.store_error or _counts(live) != before:
                raise RotateError(f"Değişiklik sonrası doğrulama başarısız ({live.store_error}).")
        except RotateError as exc:
            _restore(backup, key_file, store, owner)
            raise RotateError(f"{exc} Eski anahtar ve depo yedekten geri yüklendi.") from exc
        except BaseException:
            _restore(backup, key_file, store, owner)  # yarım değişim: eski çift geri gelir, sonra özgün hata yükselir
            raise
        return {"yedek": backup.name, "once": before, "sonra": after}
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    action = parser.add_mutually_exclusive_group(required=True)
    action.add_argument("--generate", metavar="DOSYA", help="Yeni anahtarı üretip DOSYA'ya yazar (ekrana basmaz).")
    action.add_argument("--apply", metavar="DOSYA", help="DOSYA'daki anahtarı canlı dizine uygular.")
    parser.add_argument("--data-dir", default=os.getenv("MVE_DATA_DIR", ""))
    parser.add_argument("--public-url", default=os.getenv("MVE_PUBLIC_URL", ""))
    parser.add_argument("--yerel", action="store_true", help="Servis denetimini atlar (yerel deneme).")
    args = parser.parse_args(argv)
    try:
        if args.generate:
            target = Path(args.generate)
            words = load_words()
            key = generate_key(words)
            try:
                _secure_write(target, key + "\n")  # O_EXCL: var olanın üzerine yazılmaz; 0600
            except FileExistsError:
                raise RotateError(f"{target} zaten var; üzerine yazılmaz.") from None
            print(f"Anahtar {target} dosyasına yazıldı: {WORD_COUNT} kelime, {len(key)} karakter, "
                  f"≈{entropy_bits(len(words)):.0f} bit. Ekrana basılmadı.")
            return 0
        if not args.data_dir or not args.public_url:
            raise RotateError("--data-dir ve --public-url (ya da MVE_DATA_DIR/MVE_PUBLIC_URL) gerekli.")
        new_key = Path(args.apply).read_text(encoding="utf-8").strip()
        report = rotate(Path(args.data_dir), new_key, args.public_url, check_service=not args.yerel)
        print("Anahtar döndürüldü. Yedek:", report["yedek"])
        print("İstemci/belirteç sayıları (önce = sonra):", report["once"], "->", report["sonra"])
        return 0
    except RotateError as exc:
        print("HATA:", exc, file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

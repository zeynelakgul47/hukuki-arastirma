"""Giriş anahtarı döndürme: kayıtlı istemciler/belirteçler yeni anahtarla da yüklenir, hata durumunda hiçbir şey değişmez."""

import importlib.util
import os
import sys
import time
from pathlib import Path

import pytest
from mcp.server.auth.provider import AccessToken, RefreshToken
from mcp.shared.auth import OAuthClientInformationFull

from hukuki_mcp.remote_auth import OwnerOAuth

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("rotate_owner_key", ROOT / "scripts" / "rotate_owner_key.py")
rotate_mod = importlib.util.module_from_spec(spec)
sys.modules["rotate_owner_key"] = rotate_mod
spec.loader.exec_module(rotate_mod)

URL = "https://mve.example.com"
OLD_KEY = "eski-anahtar-rastgele-uzun-ve-guvenli-0123456789"
NEW_KEY = "sahil-kopru-yildiz-kavak-lavanta-limon"


def seed(data: Path, key: str = OLD_KEY) -> dict:
    """Eski anahtarla 2 istemci, 2 erişim ve 2 yenileme belirteci olan gerçekçi bir depo yazar."""
    data.mkdir(parents=True, exist_ok=True)
    (data / "mve-owner-key.txt").write_text(key, encoding="utf-8")
    auth = OwnerOAuth(URL, key, client_store=data / "oauth-clients.enc")
    for index in range(2):
        cid = f"client-{index}"
        auth.clients[cid] = OAuthClientInformationFull(
            client_id=cid,
            redirect_uris=["https://claude.ai/api/mcp/auth_callback"],
            token_endpoint_auth_method="none",
            grant_types=["authorization_code", "refresh_token"],
            response_types=["code"],
            scope="mve:read",
        )
        auth.access[f"acc-{index}"] = AccessToken(
            token=f"acc-{index}", client_id=cid, scopes=["mve:read"], expires_at=int(time.time()) + 3600, resource=auth.resource
        )
        auth.refresh[f"ref-{index}"] = RefreshToken(
            token=f"ref-{index}", client_id=cid, scopes=["mve:read"], expires_at=int(time.time()) + 86400
        )
    auth.save_clients()
    return {"istemci": 2, "kod": 0, "erisim_belirteci": 2, "yenileme_belirteci": 2, "bekleyen": 0}


def test_rotation_keeps_clients_and_tokens_and_switches_key(tmp_path):
    expected = seed(tmp_path)
    report = rotate_mod.rotate(tmp_path, NEW_KEY, URL, check_service=False)
    assert report["once"] == expected == report["sonra"]
    # Yeni anahtarla aynı istemciler ve belirteçler yüklenir ...
    fresh = OwnerOAuth(URL, (tmp_path / "mve-owner-key.txt").read_text(encoding="utf-8").strip(), client_store=tmp_path / "oauth-clients.enc")
    assert fresh.store_error is None and set(fresh.clients) == {"client-0", "client-1"}
    assert set(fresh.access) == {"acc-0", "acc-1"} and set(fresh.refresh) == {"ref-0", "ref-1"}
    assert (tmp_path / "mve-owner-key.txt").read_text(encoding="utf-8") == NEW_KEY
    # ... eski anahtarla yüklenmez (depo gerçekten yeniden şifrelendi)
    stale = OwnerOAuth(URL, OLD_KEY, client_store=tmp_path / "oauth-clients.enc")
    assert stale.store_error is not None and not stale.clients
    # Geri dönüş yedeği eski anahtarı ve eski depoyu tutar; geçici klasör kalmaz
    backup = tmp_path / report["yedek"]
    assert (backup / "mve-owner-key.txt").read_text(encoding="utf-8") == OLD_KEY
    assert OwnerOAuth(URL, OLD_KEY, client_store=backup / "oauth-clients.enc").clients
    assert not [p for p in tmp_path.iterdir() if p.name.startswith(".rotasyon")]
    # Girişte yeni anahtarın özeti kullanılır
    import hashlib

    assert fresh.key_hash == hashlib.sha256(NEW_KEY.encode()).digest()


def test_wrong_public_url_aborts_instead_of_wiping_the_store(tmp_path):
    seed(tmp_path)
    before = (tmp_path / "oauth-clients.enc").read_bytes()
    with pytest.raises(rotate_mod.RotateError, match="public_url"):
        rotate_mod.rotate(tmp_path, NEW_KEY, "https://baska.example.com", check_service=False)
    assert (tmp_path / "oauth-clients.enc").read_bytes() == before
    assert (tmp_path / "mve-owner-key.txt").read_text(encoding="utf-8") == OLD_KEY


def test_unreadable_store_or_bad_keys_change_nothing(tmp_path):
    seed(tmp_path)
    key_before = (tmp_path / "mve-owner-key.txt").read_text(encoding="utf-8")
    store_before = (tmp_path / "oauth-clients.enc").read_bytes()
    for bad in ("kisa", "bosluklu anahtar degeri uzun uzun", OLD_KEY, "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "sahil-sahil-kopru-kopru-yildiz"):
        with pytest.raises(rotate_mod.RotateError):
            rotate_mod.rotate(tmp_path, bad, URL, check_service=False)
    # Mevcut anahtar depoyu açamıyorsa (anahtar dosyası depoyla uyumsuz) durur
    (tmp_path / "mve-owner-key.txt").write_text("depoyla-uyumsuz-baska-bir-uzun-anahtar-123456", encoding="utf-8")
    with pytest.raises(rotate_mod.RotateError, match="okunamad"):
        rotate_mod.rotate(tmp_path, NEW_KEY, URL, check_service=False)
    assert (tmp_path / "oauth-clients.enc").read_bytes() == store_before
    (tmp_path / "mve-owner-key.txt").write_text(key_before, encoding="utf-8")


def test_verification_failure_leaves_original_files_untouched(tmp_path, monkeypatch):
    seed(tmp_path)
    key_before = (tmp_path / "mve-owner-key.txt").read_bytes()
    store_before = (tmp_path / "oauth-clients.enc").read_bytes()
    monkeypatch.setattr(rotate_mod, "_counts", lambda auth: {"istemci": id(auth)})  # önce/sonra eşit olamaz
    with pytest.raises(rotate_mod.RotateError, match="Doğrulama"):
        rotate_mod.rotate(tmp_path, NEW_KEY, URL, check_service=False)
    assert (tmp_path / "mve-owner-key.txt").read_bytes() == key_before
    assert (tmp_path / "oauth-clients.enc").read_bytes() == store_before
    assert not [p for p in tmp_path.iterdir() if p.name.startswith((".rotasyon", "anahtar-yedek"))]


def test_running_service_is_refused(tmp_path, monkeypatch):
    seed(tmp_path)
    monkeypatch.setattr(rotate_mod, "service_active", lambda name="mve": True)
    with pytest.raises(rotate_mod.RotateError, match="servisi çalışıyor"):
        rotate_mod.rotate(tmp_path, NEW_KEY, URL)


def test_generate_writes_six_words_from_the_list_and_never_prints_the_key(tmp_path, capsys):
    target = tmp_path / "yeni.txt"
    assert rotate_mod.main(["--generate", str(target)]) == 0
    written = target.read_text(encoding="utf-8").strip()
    out = capsys.readouterr()
    assert written not in out.out and written not in out.err and "Ekrana basılmadı" in out.out
    words = written.split("-")
    allowed = set(rotate_mod.load_words())
    assert len(words) == 6 and len(set(words)) == 6 and set(words) <= allowed
    assert len(written) >= rotate_mod.MIN_KEY_LENGTH and written.isascii()
    rotate_mod.check_key(written)
    # Var olan dosyanın üzerine yazılmaz
    assert rotate_mod.main(["--generate", str(target)]) == 1
    assert target.read_text(encoding="utf-8").strip() == written


def test_word_list_is_clean_and_large_enough():
    words = rotate_mod.load_words()
    assert len(words) >= 1000 and len(set(words)) == len(words)
    assert all(w.isascii() and w.islower() and 4 <= len(w) <= 7 for w in words)
    assert rotate_mod.entropy_bits(len(words)) >= 59


def test_apply_cli_uses_key_file_and_reports_counts_only(tmp_path, capsys):
    seed(tmp_path / "veri")
    keyfile = tmp_path / "yeni.txt"
    keyfile.write_text(NEW_KEY + "\n", encoding="utf-8")
    code = rotate_mod.main(["--apply", str(keyfile), "--data-dir", str(tmp_path / "veri"), "--public-url", URL, "--yerel"])
    out = capsys.readouterr().out
    assert code == 0 and NEW_KEY not in out and OLD_KEY not in out and "istemci" in out
    assert os.path.exists(tmp_path / "veri" / "oauth-clients.enc")


# --- kontrolcü bulguları (anahtar döndürme 1. tur) ----------------------------------------------------------------
def test_crash_between_the_two_swaps_restores_the_old_pair(tmp_path, monkeypatch):
    seed(tmp_path)
    key_before = (tmp_path / "mve-owner-key.txt").read_bytes()
    store_before = (tmp_path / "oauth-clients.enc").read_bytes()
    real = rotate_mod._swap
    calls = []

    def flaky(source, target):
        calls.append(target.name)
        if len(calls) == 2:  # depo değişti, anahtar değişmeden çöküş
            raise OSError("disk dolu (deneme)")
        real(source, target)

    monkeypatch.setattr(rotate_mod, "_swap", flaky)
    with pytest.raises(OSError, match="disk dolu"):
        rotate_mod.rotate(tmp_path, NEW_KEY, URL, check_service=False)
    assert (tmp_path / "mve-owner-key.txt").read_bytes() == key_before
    assert (tmp_path / "oauth-clients.enc").read_bytes() == store_before
    stale = OwnerOAuth(URL, OLD_KEY, client_store=tmp_path / "oauth-clients.enc")
    assert stale.store_error is None and len(stale.clients) == 2  # eski çift hâlâ çalışır


def test_post_swap_verification_failure_rolls_back(tmp_path, monkeypatch):
    seed(tmp_path)
    key_before = (tmp_path / "mve-owner-key.txt").read_bytes()
    calls = {"n": 0}
    real_counts = rotate_mod._counts

    def counts(auth):  # 1.-3. çağrı (eski, hazırlık doğrulaması) gerçek; 4. (canlı doğrulama) sapar
        calls["n"] += 1
        result = real_counts(auth)
        return {**result, "istemci": 99} if calls["n"] >= 3 else result

    monkeypatch.setattr(rotate_mod, "_counts", counts)
    with pytest.raises(rotate_mod.RotateError, match="geri yüklendi"):
        rotate_mod.rotate(tmp_path, NEW_KEY, URL, check_service=False)
    assert (tmp_path / "mve-owner-key.txt").read_bytes() == key_before
    assert OwnerOAuth(URL, OLD_KEY, client_store=tmp_path / "oauth-clients.enc").store_error is None


def test_rotation_without_an_existing_store_writes_a_fresh_one(tmp_path):
    tmp_path.joinpath("mve-owner-key.txt").write_text(OLD_KEY, encoding="utf-8")
    report = rotate_mod.rotate(tmp_path, NEW_KEY, URL, check_service=False)
    assert report["once"] == report["sonra"] and report["once"]["istemci"] == 0
    assert (tmp_path / "mve-owner-key.txt").read_text(encoding="utf-8") == NEW_KEY
    assert OwnerOAuth(URL, NEW_KEY, client_store=tmp_path / "oauth-clients.enc").store_error is None


@pytest.mark.skipif(os.name == "nt", reason="POSIX izinleri")
def test_new_files_are_private(tmp_path):
    seed(tmp_path)
    rotate_mod.rotate(tmp_path, NEW_KEY, URL, check_service=False)
    for name in ("mve-owner-key.txt", "oauth-clients.enc"):
        assert (tmp_path / name).stat().st_mode & 0o077 == 0, name


@pytest.mark.parametrize(
    ("state", "active"),
    [("active", True), ("activating", True), ("reloading", True), ("inactive", False), ("failed", False)],
)
def test_service_states(monkeypatch, state, active):
    monkeypatch.setattr(rotate_mod.shutil, "which", lambda name: "/bin/systemctl")
    monkeypatch.setattr(
        rotate_mod.subprocess, "run", lambda *a, **k: type("R", (), {"stdout": state + "\n", "returncode": 0})()
    )
    assert rotate_mod.service_active() is active


def test_key_file_env_pointing_elsewhere_is_refused(tmp_path, monkeypatch):
    seed(tmp_path)
    monkeypatch.setenv("MVE_OWNER_KEY_FILE", str(tmp_path / "baska" / "anahtar.txt"))
    with pytest.raises(rotate_mod.RotateError, match="MVE_OWNER_KEY_FILE"):
        rotate_mod.rotate(tmp_path, NEW_KEY, URL, check_service=False)

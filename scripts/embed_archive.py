"""Arşivi dizüstü ekran kartında vektörler (embeddinggemma-300m); kaldığı yerden güvenle devam eder.

Çalıştırma (.venv-embed ile, `-I` ile):
    python -I scripts/embed_archive.py queue       # karar sırasını (yeniden→eskiye) bir kez kurar
    python -I scripts/embed_archive.py calibrate   # int8 ölçeğini 30k tabakalı örnekten çıkarıp dondurur
    python -I scripts/embed_archive.py run         # hedefe kadar vektörler (Ctrl+C güvenli; yeniden başlatınca sürer)
    python -I scripts/embed_archive.py ek          # kuyruktan sonra gelen yeni kararları vektörler
    python -I scripts/embed_archive.py status [--verify]

Arşive yalnız `mode=ro` ile bakar. Çıktı: data/semantic/ (meta.json, scale.npy, queue.npz, courts.json, hedef.json,
shards/p*.npz = ana parçalar [kuyruk konumu n*10000..], shards/e*.npz = ek parçalar, run.log).
Hedef: data/semantic/hedef.json -> {"limit": 3000000} ya da {"limit": "all"}; her parçadan önce yeniden okunur.
Parça = tmp yaz + fsync + os.replace → yarım parça asla görünmez; kayıp en çok son parçadır (~2 dk).
"""

from __future__ import annotations

import argparse
import ctypes
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "data" / "arsiv-index.sqlite"
OUT = ROOT / "data" / "semantic"
SHARDS = OUT / "shards"
MODEL = "google/embeddinggemma-300m"
Q_PREFIX = "task: search result | query: "
D_PREFIX = "title: none | text: "
MAX_SEQ, HEAD, TAIL = 512, 376, 128
DIM = 768
SHARD_ROWS = 10_000
TEMP_PAUSE, TEMP_RESUME = 83, 76
DATE_RE = re.compile(r"^(\d{4})-(\d{2})-(\d{2})")


def log(message: str) -> None:
    line = f"{datetime.now():%Y-%m-%d %H:%M:%S} {message}"
    print(line, flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    with (OUT / "run.log").open("a", encoding="utf-8") as handle:
        handle.write(line + "\n")


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{ARCHIVE.as_posix()}?mode=ro", uri=True, timeout=60)
    con.execute("PRAGMA query_only=ON")
    return con


def date_int(text: str | None) -> int:
    m = DATE_RE.match(text or "")
    if not m:
        return 0
    y, mo, d = int(m[1]), int(m[2]), int(m[3])
    return y * 10000 + mo * 100 + d if 1900 <= y <= 2100 and 1 <= mo <= 12 and 1 <= d <= 31 else 0


def atomic_save(path: Path, **arrays) -> None:
    tmp = path.with_name(path.name + ".tmp")
    with tmp.open("wb") as handle:
        np.savez(handle, **arrays)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


def atomic_json(path: Path, data) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
    os.replace(tmp, path)


# ---------- Windows: kilit, güç, uyku, GPU ----------
class Lock:
    def __init__(self) -> None:
        import msvcrt
        self.msvcrt = msvcrt
        OUT.mkdir(parents=True, exist_ok=True)
        self.handle = open(OUT / "run.lock", "a+")

    def acquire(self) -> bool:
        try:
            self.handle.seek(0)
            self.msvcrt.locking(self.handle.fileno(), self.msvcrt.LK_NBLCK, 1)
            return True
        except OSError:
            return False


def on_battery() -> bool:
    class Status(ctypes.Structure):
        _fields_ = [("ACLineStatus", ctypes.c_ubyte), ("BatteryFlag", ctypes.c_ubyte), ("BatteryLifePercent", ctypes.c_ubyte),
                    ("SystemStatusFlag", ctypes.c_ubyte), ("BatteryLifeTime", ctypes.c_ulong), ("BatteryFullLifeTime", ctypes.c_ulong)]
    status = Status()
    ctypes.windll.kernel32.GetSystemPowerStatus(ctypes.byref(status))
    return status.ACLineStatus == 0


def keep_awake() -> None:
    ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)  # CONTINUOUS | SYSTEM_REQUIRED


def gpu_temp() -> int:
    import subprocess
    out = subprocess.run(["nvidia-smi", "--query-gpu=temperature.gpu", "--format=csv,noheader,nounits"],
                         capture_output=True, text=True, check=True).stdout
    return int(out.strip().splitlines()[0])


def wait_until_safe() -> None:
    """Pilde ya da GPU çok sıcaksa bekler (histerezis: ≥83 °C dur, ≤76 °C devam)."""
    announced = False
    while on_battery():
        if not announced:
            log("Pilde: priz bekleniyor")
            announced = True
        time.sleep(30)
    if gpu_temp() >= TEMP_PAUSE:
        log(f"GPU {gpu_temp()} °C: soğuması bekleniyor")
        while gpu_temp() > TEMP_RESUME:
            time.sleep(10)


# ---------- model ----------
def load_model():
    import torch
    from sentence_transformers import SentenceTransformer
    model = SentenceTransformer(MODEL, device="cuda")
    model.to(torch.bfloat16)  # gemma fp16'da bozulur
    model.max_seq_length = MAX_SEQ
    return model


def prepare(model, courts: list[str], texts: list[str]) -> list[str]:
    """Belge metni: önek + daire + gövde; uzunsa ilk HEAD + son TAIL jeton."""
    full = [f"{D_PREFIX}{c}\n{t or ''}" for c, t in zip(courts, texts)]
    tok = model.tokenizer
    ids = tok(full, add_special_tokens=False)["input_ids"]
    return [tok.decode(i[:HEAD] + i[-TAIL:], skip_special_tokens=True) if len(i) > HEAD + TAIL + 8 else t
            for i, t in zip(ids, full)]


def encode(model, texts: list[str]) -> np.ndarray:
    return model.encode(texts, batch_size=64, normalize_embeddings=True, convert_to_numpy=True,
                        show_progress_bar=False).astype(np.float32)


def quantize(vectors: np.ndarray, scale: np.ndarray) -> np.ndarray:
    return np.clip(np.rint(vectors / scale), -127, 127).astype(np.int8)


# ---------- kuyruk ----------
def load_queue():
    z = np.load(OUT / "queue.npz")
    return z["rowid"], z["date"], z["source"], int(z["max_rowid"])


def cmd_queue(_args) -> None:
    if (OUT / "queue.npz").exists():
        sys.exit("queue.npz zaten var (sabit tutulur). Yeniden kurmak için önce silin; parçalar sıraya bağlıdır.")
    started = time.time()
    con = connect()
    sources = [r[0] for r in con.execute(
        "WITH RECURSIVE s(src) AS (SELECT min(source) FROM docs UNION ALL "
        "SELECT (SELECT min(source) FROM docs WHERE source > s.src) FROM s WHERE src IS NOT NULL) "
        "SELECT src FROM s WHERE src IS NOT NULL")]
    max_rowid = con.execute("SELECT max(rowid) FROM docs").fetchone()[0]
    rowids, dates, srcs = [], [], []
    for index, source in enumerate(sources):
        cursor = con.execute("SELECT rowid, karar_tarihi FROM docs WHERE source=? AND rowid<=?", (source, max_rowid))
        count = 0
        while True:
            chunk = cursor.fetchmany(200_000)
            if not chunk:
                break
            rowids.append(np.fromiter((r[0] for r in chunk), np.int64, len(chunk)))
            dates.append(np.fromiter((date_int(r[1]) for r in chunk), np.int32, len(chunk)))
            srcs.append(np.full(len(chunk), index, np.uint8))
            count += len(chunk)
        log(f"kuyruk: {source} {count} karar ({time.time() - started:.0f} sn)")
    rowid, date, source = np.concatenate(rowids), np.concatenate(dates), np.concatenate(srcs)
    # yeniden→eskiye; geçersiz tarih (0) sona; eşitlikte rowid büyük önce (kararlı)
    order = np.lexsort((-rowid, -date.astype(np.int64)))
    atomic_save(OUT / "queue.npz", rowid=rowid[order], date=date[order], source=source[order],
                max_rowid=np.int64(max_rowid))
    atomic_json(OUT / "sources.json", sources)
    if not (OUT / "hedef.json").exists():
        atomic_json(OUT / "hedef.json", {"limit": 3_000_000})
    log(f"kuyruk hazır: {len(rowid)} karar, kaynaklar {sources}, ilk tarih {date[order][0]}, "
        f"geçersiz tarihli {(date == 0).sum()}")


# ---------- kalibrasyon ----------
def fetch_rows(con: sqlite3.Connection, rowids: np.ndarray):
    """rowid listesi -> {rowid: (id, court, text_len, text, source, karar_tarihi)} (IN parçalarıyla)."""
    result = {}
    ordered = sorted(int(r) for r in rowids)
    for start in range(0, len(ordered), 500):
        part = ordered[start:start + 500]
        marks = ",".join("?" * len(part))
        for rid, did, court, tlen, text, src, day in con.execute(
                f"SELECT rowid, id, court, text_len, text, source, karar_tarihi FROM docs WHERE rowid IN ({marks})", part):
            result[rid] = (did, court or "", tlen or 0, text or "", src or "", day or "")
    return result


def cmd_calibrate(_args) -> None:
    if (OUT / "scale.npy").exists() or (SHARDS.exists() and any(SHARDS.glob("*.npz"))):
        sys.exit("Ölçek donduruldu ve parçalar var: yeniden kalibrasyon eski/yeni parçaları tutarsız yapar. Reddedildi.")
    rowid, _date, _src, _ = load_queue()
    picks = rowid[np.linspace(0, len(rowid) - 1, 30_000).astype(int)]
    con = connect()
    model = load_model()
    rows = fetch_rows(con, picks)
    present = [int(r) for r in picks if int(r) in rows]
    texts = prepare(model, [rows[r][1] for r in present], [rows[r][3] for r in present])
    log(f"kalibrasyon: {len(present)} örnek vektörleniyor")
    vectors = encode(model, texts)
    scale = np.maximum(np.percentile(np.abs(vectors), 99.99, axis=0) / 127.0, 1e-6).astype(np.float32)
    deq = quantize(vectors, scale).astype(np.float32) * scale
    cos = (deq * vectors).sum(axis=1) / (np.linalg.norm(deq, axis=1) * np.linalg.norm(vectors, axis=1))
    np.save(OUT / "scale.npy", scale)
    try:
        from huggingface_hub import HfApi
        revision = HfApi().model_info(MODEL).sha
    except Exception:  # noqa: BLE001
        revision = "unknown"
    atomic_json(OUT / "meta.json", {
        "model": MODEL, "revision": revision, "q_prefix": Q_PREFIX, "d_prefix": D_PREFIX, "max_seq": MAX_SEQ,
        "head_tokens": HEAD, "tail_tokens": TAIL, "dim": DIM, "dtype": "bf16", "quant": "int8-per-dim-scale",
        "shard_rows": SHARD_ROWS, "created": datetime.now().isoformat(timespec="seconds"),
        "calibration_cosine_mean": float(cos.mean()), "calibration_cosine_min": float(cos.min())})
    log(f"ölçek donduruldu: int8 kosinüs ort {cos.mean():.5f} min {cos.min():.5f}; model revizyonu {revision}")


PROBES = ("kiracı kirayı ödemediği için evin tahliyesi", "işçinin fazla çalışma ücreti alacağı", "tapu iptal ve tescil davası")


def cmd_probe(_args) -> None:
    """Sunucu ONNX sorgu kodlayıcısının uyum denetimi için 3 örnek sorgunun dizüstü (bf16) vektörünü meta.json'a yazar."""
    import base64
    meta = json.loads((OUT / "meta.json").read_text(encoding="utf-8"))
    model = load_model()
    vectors = encode(model, [Q_PREFIX + text for text in PROBES])
    meta["probe"] = [{"text": text, "vec": base64.b64encode(v.astype(np.float32).tobytes()).decode()}
                     for text, v in zip(PROBES, vectors)]
    atomic_json(OUT / "meta.json", meta)
    log(f"probe yazıldı: {len(PROBES)} sorgu")


# ---------- parça yazma ----------
def courts_table() -> list[str]:
    path = OUT / "courts.json"
    return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []


def court_ids(courts: list[str], names: list[str]) -> np.ndarray:
    index = {c: i for i, c in enumerate(courts)}
    out = np.empty(len(names), np.uint16)
    for k, name in enumerate(names):
        if name not in index:
            index[name] = len(courts)
            courts.append(name)
        assert index[name] < 65535, "daire sözlüğü u16'yı aştı"
        out[k] = index[name]
    return out


def source_ids(names: list[str]) -> np.ndarray:
    """Kaynak adı → u8 dizin; bilinmeyen kaynak sözlüğe EKLENİR (parçadan önce yazılır)."""
    table = json.loads((OUT / "sources.json").read_text(encoding="utf-8"))
    out = np.empty(len(names), np.uint8)
    grown = False
    for k, name in enumerate(names):
        if name not in table:
            table.append(name)
            grown = True
        assert table.index(name) < 255, "kaynak sözlüğü u8'i aştı"
        out[k] = table.index(name)
    if grown:
        atomic_json(OUT / "sources.json", table)
    return out


def write_shard(path: Path, model, con, scale, courts, queue_rows) -> int:
    rows = fetch_rows(con, queue_rows)
    keep = [k for k, r in enumerate(queue_rows) if int(r) in rows]  # rowid silinmişse atla
    if not keep:
        return 0
    rid = np.array([int(queue_rows[k]) for k in keep], np.int64)
    ids = [rows[int(r)][0] for r in rid]
    court_names = [rows[int(r)][1] for r in rid]
    texts = prepare(model, court_names, [rows[int(r)][3] for r in rid])
    vec = quantize(encode(model, texts), scale)
    new_courts = list(courts)
    cid = court_ids(new_courts, court_names)
    if len(new_courts) != len(courts):  # sözlük yalnız ekler ve parçadan ÖNCE yazılır (çökmede fazlalık zararsız)
        courts[:] = new_courts
        atomic_json(OUT / "courts.json", courts)
    day = np.array([date_int(rows[int(r)][5]) for r in rid], np.int32)  # tarih/kaynak SATIRDAN (rollback sonrası rowid yeniden kullanılsa da doğru)
    src = source_ids([rows[int(r)][4] for r in rid])
    atomic_save(path, id=np.array(ids), rowid=rid, date=day, source=src, court=cid,
                text_len=np.array([rows[int(r)][2] for r in rid], np.int32), vec=vec)
    return len(keep)


def hedef(total: int) -> int:
    try:
        limit = json.loads((OUT / "hedef.json").read_text(encoding="utf-8"))["limit"]
    except (OSError, ValueError, KeyError):
        limit = 0
    return total if limit == "all" else min(int(limit), total)


def shard_path(n: int) -> Path:
    return SHARDS / f"p{n:06d}.npz"


def shard_ok(path: Path) -> bool:
    try:
        with np.load(path) as z:
            return z["vec"].shape[1] == DIM and len(z["id"]) == len(z["vec"])
    except Exception:  # noqa: BLE001
        return False


def prepare_run(quiet_if_locked=False):
    if not (OUT / "queue.npz").exists() or not (OUT / "scale.npy").exists():
        sys.exit("Önce `queue` ve `calibrate` çalıştırın.")
    SHARDS.mkdir(parents=True, exist_ok=True)
    lock = Lock()
    if not lock.acquire():
        if quiet_if_locked:
            return None
        sys.exit("Başka bir vektörleme süreci çalışıyor (run.lock).")
    for stale in SHARDS.glob("*.tmp"):  # yalnız kilidi alan süreç yarım dosyaları siler
        stale.unlink()
    keep_awake()
    return lock


def cmd_run(_args) -> None:
    lock = prepare_run()  # noqa: F841 (tutamak açık kalmalı)
    rowid, date, source, _ = load_queue()
    scale = np.load(OUT / "scale.npy")
    courts = courts_table()
    first = 0
    while first < len(rowid) and shard_path(first).exists():
        first += 1
    for back in (first - 1, first - 2):  # son iki parçayı doğrula (elektrik kesintisi ihtimali)
        if back >= 0 and not shard_ok(shard_path(back)):
            log(f"bozuk parça {back}: yeniden yapılacak")
            shard_path(back).unlink()
            first = min(first, back)
    goal = hedef(len(rowid))
    if first * SHARD_ROWS >= goal:
        log(f"hedef tamam ({first * SHARD_ROWS} ≥ {goal}); çıkılıyor")
        return
    model = load_model()
    con = connect()
    log(f"başlıyor: parça {first}, hedef {goal} karar")
    n, started, done_docs = first, time.time(), 0
    try:
        while n * SHARD_ROWS < hedef(len(rowid)):
            if shard_path(n).exists():  # aradaki boşluktan sonra var olan parçayı yeniden üretme
                n += 1
                continue
            wait_until_safe()
            lo, hi = n * SHARD_ROWS, min((n + 1) * SHARD_ROWS, len(rowid))
            t0 = time.time()
            written = write_shard(shard_path(n), model, con, scale, courts, rowid[lo:hi])
            done_docs += hi - lo
            rate = done_docs / (time.time() - started)
            left = (hedef(len(rowid)) - hi) / rate / 3600
            log(f"parça {n}: {written}/{hi - lo} karar, {time.time() - t0:.0f} sn, tarih {date[lo]}→{date[hi - 1]}, "
                f"{rate:.0f} karar/sn, kalan ≈ {max(left, 0):.1f} sa, GPU {gpu_temp()} °C")
            n += 1
    except KeyboardInterrupt:
        log("Durduruldu (Ctrl+C): tamamlanmış parçalar korunur")


def cmd_ek(_args) -> None:
    """Kuyruktan SONRA arşive eklenen kararlar (rowid > kuyruk max_rowid): sync_documents'taki yeni id'ler."""
    lock = prepare_run(quiet_if_locked=True)  # noqa: F841
    if lock is None:
        log("ek: ana vektörleme (run) sürüyor; yeni kararlar run bitince `ek` ile eklenir")
        return
    _rid, _date, _src, max_rowid = load_queue()
    scale = np.load(OUT / "scale.npy")
    courts = courts_table()
    done_ids: set[str] = set()
    last = -1
    for path in sorted(SHARDS.glob("e*.npz")):
        with np.load(path) as z:
            done_ids.update(z["id"].tolist())
        last = int(path.stem[1:])
    con = connect()
    todo = [(r[0], r[1]) for r in con.execute(
        "SELECT d.rowid, d.id FROM docs d WHERE d.rowid > ? ORDER BY d.rowid", (max_rowid,)) if r[1] not in done_ids]
    if not todo:
        log("ek: yeni karar yok")
        return
    model = load_model()
    log(f"ek: {len(todo)} yeni karar")
    for start in range(0, len(todo), SHARD_ROWS):
        wait_until_safe()
        part = todo[start:start + SHARD_ROWS]
        rowids = np.array([r for r, _ in part], np.int64)
        last += 1
        write_shard(SHARDS / f"e{last:06d}.npz", model, con, scale, courts, rowids)
        log(f"ek parçası {last}: {len(part)} karar")


SERVE = ROOT / "data" / "semantic-serve"  # VPS'e giden düzenin birebir yerel kopyası (hukuki_mcp/semantic.py biçimi)
SEGMENT_SHARDS = 100  # ~1M satır
SEGMENT_FILES = ("head", "tail", "date", "source", "court", "text_len", "id")
HEAD_DIMS = 256  # hukuki_mcp/semantic.py HEAD ile aynı: kaba tarama yalnız ilk 256 boyutu okur


def _sha256(path: Path) -> str:
    import hashlib
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for block in iter(lambda: handle.read(1 << 24), b""):
            digest.update(block)
    return digest.hexdigest()


def _build_segment(name: str, paths: list[Path]) -> int:
    """Parçaları tek segment dizinine birleştirir (tmp dizin → os.replace); değişmez, aynı adla yeniden yazılmaz."""
    target = SERVE / "segments" / name
    if target.exists():
        return len(np.load(target / "id.npy", mmap_mode="r"))
    parts = {key: [] for key in ("id", "date", "source", "court", "text_len", "vec")}
    for path in paths:
        with np.load(path) as z:
            for key in parts:
                parts[key].append(z[key])
    arrays = {key: np.concatenate(value) for key, value in parts.items()}
    vec = arrays.pop("vec")
    arrays["head"] = np.ascontiguousarray(vec[:, :HEAD_DIMS])
    arrays["tail"] = np.ascontiguousarray(vec[:, HEAD_DIMS:])
    tmp = target.with_name(name + ".tmp")
    if tmp.exists():
        import shutil
        shutil.rmtree(tmp)
    tmp.mkdir(parents=True)
    for key in SEGMENT_FILES:
        with (tmp / f"{key}.npy").open("wb") as handle:
            np.save(handle, arrays[key])
            handle.flush()
            os.fsync(handle.fileno())
    os.replace(tmp, target)
    return len(arrays["id"])


def cmd_compact(_args) -> None:
    """Parçaları ~1M'lik segmentlere toplar ve manifest.json'u EN SON yazar. Tekrar çalıştırmak güvenlidir."""
    rowid, date, _source, _ = load_queue()
    meta = json.loads((OUT / "meta.json").read_text(encoding="utf-8"))
    contiguous = 0
    while contiguous < len(rowid) and shard_path(contiguous).exists():
        contiguous += 1
    segments = []
    for first in range(0, contiguous, SEGMENT_SHARDS):
        last = min(first + SEGMENT_SHARDS, contiguous) - 1
        name = f"p{first:06d}-{last:06d}"
        rows = _build_segment(name, [shard_path(n) for n in range(first, last + 1)])
        segments.append({"name": name, "rows": rows})
    extras = sorted(SHARDS.glob("e*.npz"))
    extra_rows = 0
    if extras:
        name = f"e{int(extras[0].stem[1:]):06d}-{int(extras[-1].stem[1:]):06d}"
        extra_rows = _build_segment(name, extras)
        segments.append({"name": name, "rows": extra_rows})
    for item in segments:
        item["sha256"] = {part: _sha256(SERVE / "segments" / item["name"] / f"{part}.npy") for part in SEGMENT_FILES}
    covered = min(contiguous * SHARD_ROWS, len(rowid))
    complete = covered >= len(rowid)
    frontier = None  # sınır günü kısmen kapsanmış olabilir → tam kapsanan ilk gün (sınır+1)
    if covered and not complete:
        from datetime import date as _date_cls, timedelta
        d = int(date[covered - 1])
        frontier = int((_date_cls(d // 10000, d // 100 % 100, d % 100) + timedelta(days=1)).strftime("%Y%m%d")) if d else None
    pending = 0
    try:
        con = connect()
        ek_ids = set()
        for path in extras:
            with np.load(path) as z:
                ek_ids.update(z["id"].tolist())
        pending = sum(1 for (_i,) in con.execute("SELECT id FROM docs WHERE rowid > ?", (load_queue()[3],)) if _i not in ek_ids)
    except Exception:  # noqa: BLE001 - yalnız bilgi amaçlı
        pending = -1
    old = json.loads((SERVE / "manifest.json").read_text(encoding="utf-8")) if (SERVE / "manifest.json").exists() else {}
    manifest = {**{k: meta[k] for k in ("model", "revision", "q_prefix", "d_prefix", "max_seq", "dim", "quant")},
                "truncation": f"ilk {meta['head_tokens']} + son {meta['tail_tokens']} jeton (uzun kararlarda)",
                "layout": "head256-tail512", "generation": int(old.get("generation", 0)) + 1, "segments": segments,
                "frontier_date": frontier, "complete": complete, "newest_date": int(date[0]),
                "snapshot_at": datetime.now().isoformat(timespec="seconds"), "pending_new_documents": pending,
                "probe": meta.get("probe"),
                "main_documents": covered, "extra_documents": extra_rows, "created": datetime.now().isoformat(timespec="seconds")}
    import shutil
    SERVE.mkdir(parents=True, exist_ok=True)
    for fixed in ("scale.npy", "courts.json", "sources.json"):
        shutil.copyfile(OUT / fixed, SERVE / (fixed + ".tmp"))
        os.replace(SERVE / (fixed + ".tmp"), SERVE / fixed)
    if old and {s["name"] for s in old.get("segments", [])} == {s["name"] for s in segments}:
        log("compact: değişiklik yok")
        return
    manifest["aux_sha256"] = {name: _sha256(SERVE / name) for name in ("scale.npy", "courts.json", "sources.json")}
    atomic_json(SERVE / "manifest.json", manifest)
    keep = {s["name"] for s in segments}
    for stale in (SERVE / "segments").iterdir():
        if stale.is_dir() and stale.name not in keep and not stale.name.endswith(".tmp"):
            shutil.rmtree(stale)  # yalnız manifest yeni nesle geçtikten SONRA eski segmentler silinir
    log(f"compact: nesil {manifest['generation']}, {len(segments)} segment, ana {covered} + ek {extra_rows}, "
        f"kapsam sınırı {manifest['frontier_date']}")


VPS_DATA = "/var/lib/mve"
MODEL_DIR = ROOT / "data" / "models" / "embeddinggemma"


def _run(args: list[str]) -> str:
    import subprocess
    try:
        return subprocess.run(args, check=True, capture_output=True, text=True).stdout
    except subprocess.CalledProcessError as error:
        sys.exit(f"komut başarısız ({args[0]}): {(error.stderr or '').strip()[-400:]}")


def _ssh(target: str, command_line: str) -> str:
    return _run(["ssh", "--", target, command_line])


def _scp(target: str, source: Path, destination: str) -> None:
    _run(["scp", "-r", "-q", "--", str(source), f"{target}:{destination}"])


def cmd_upload(args) -> None:
    """compact çıktısını VPS'e yükler ve `manage.py semantic-install` çalıştırır (CANLIYA AKTARIM: yalnız kullanıcı onayıyla).

    Yalnız VPS'te olmayan segmentler gider (ad aralığı içerir → değişmez); manifest en son kurulumla canlıya geçer.
    """
    manifest_path = SERVE / "manifest.json"
    if not manifest_path.exists():
        sys.exit("Önce `compact` çalıştırın.")
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    listing = _ssh(args.target, f"ls -1 {VPS_DATA}/semantic/segments {VPS_DATA}/semantic-incoming/segments 2>/dev/null; true")
    have = {line.strip() for line in listing.splitlines() if line.strip() and not line.endswith(":")}
    _ssh(args.target, f"mkdir -p {VPS_DATA}/semantic-incoming/partial {VPS_DATA}/semantic-incoming/segments")
    for item in manifest["segments"]:
        name = item["name"]
        if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", name):
            sys.exit(f"geçersiz segment adı: {name}")
        if name in have:
            log(f"upload: {name} VPS'te var, atlanıyor")
            continue
        log(f"upload: {name} yükleniyor")
        _ssh(args.target, f"rm -rf {VPS_DATA}/semantic-incoming/partial/{name}")
        _scp(args.target, SERVE / "segments" / name, f"{VPS_DATA}/semantic-incoming/partial/")
        _ssh(args.target, f"mv {VPS_DATA}/semantic-incoming/partial/{name} {VPS_DATA}/semantic-incoming/segments/{name}")
    for fixed in ("scale.npy", "courts.json", "sources.json", "manifest.json"):
        _scp(args.target, SERVE / fixed, f"{VPS_DATA}/semantic-incoming/{fixed}")
    if args.model:
        sums = []
        for name in ("model.onnx", "model.onnx_data", "tokenizer.json"):
            sums.append(f"{_sha256(MODEL_DIR / name)} {name}")
        (MODEL_DIR / "sha256sums.txt").write_text("\n".join(sums) + "\n", encoding="utf-8")
        _ssh(args.target, f"rm -rf {VPS_DATA}/semantic-incoming/models; mkdir -p {VPS_DATA}/semantic-incoming/models")
        _scp(args.target, MODEL_DIR, f"{VPS_DATA}/semantic-incoming/models/")
    if args.no_install:
        log("upload tamam (kurulum atlandı: --no-install)")
        return
    out = _ssh(args.target, "/opt/mve/current/.venv/bin/python /opt/mve/current/deploy/manage.py semantic-install")
    log(f"upload+kurulum tamam: {out.strip()}")


def cmd_status(args) -> None:
    if not (OUT / "queue.npz").exists():
        print("Kuyruk yok (queue çalıştırılmadı).")
        return
    rowid, date, source, max_rowid = load_queue()
    main = sorted(SHARDS.glob("p*.npz")) if SHARDS.exists() else []
    extra = sorted(SHARDS.glob("e*.npz")) if SHARDS.exists() else []
    contiguous = 0
    while contiguous < len(rowid) and shard_path(contiguous).exists():
        contiguous += 1
    covered = min(contiguous * SHARD_ROWS, len(rowid))
    print(f"kuyruk: {len(rowid)} karar | hedef: {hedef(len(rowid))} | tamam: {covered} "
          f"({100 * covered / len(rowid):.1f}%) | ana parça {len(main)} (ardışık {contiguous}), ek parça {len(extra)}")
    if covered:
        print(f"kapsam sınırı D = karar_tarihi ≥ {date[covered - 1]} (en yeniden {date[0]})")
    size = sum(p.stat().st_size for p in main + extra) / 1e9
    print(f"parça disk: {size:.2f} GB")
    if args.verify:
        bad = [p.name for p in main + extra if not shard_ok(p)]
        print("bozuk parça:", bad or "yok")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, fn in (("queue", cmd_queue), ("calibrate", cmd_calibrate), ("probe", cmd_probe), ("run", cmd_run), ("ek", cmd_ek), ("compact", cmd_compact),
                     ("upload", cmd_upload), ("status", cmd_status)):
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)
        if name == "status":
            p.add_argument("--verify", action="store_true")
        if name == "upload":
            p.add_argument("--target", required=True, help="SSH hedefi (ör. mve-admin@example.org)")
            p.add_argument("--model", action="store_true", help="sorgu kodlayıcı modelini de gönder (ilk kurulumda)")
            p.add_argument("--no-install", action="store_true")
    args = parser.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()

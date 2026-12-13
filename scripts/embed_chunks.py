"""Faz C1/C2: kararların TAM METNİNİ parçalara bölüp vektörler (embeddinggemma-300m, yerel ekran kartı).

Neden: canlı dizin karar başına tek "baş+son" vektörü tutar; kararın ortasındaki gerekçeyi göremez
(iğne testi: ilk-10 isabeti 0,14 → parçalı 0,59). Bu betik her karar için örtüşen 480 jetonluk parçaların
vektörünü ve her parçanın KARAKTER başlangıç/bitişini üretir (sonuçta pasajı göstermek için).

Çalıştırma (.venv-embed ile, `-I` ile):
    python -I scripts/embed_chunks.py sample [--docs 300]   # küçük deneme: data/semantic/chunk-test/, canlıya dokunmaz
    python -I scripts/embed_chunks.py queue                 # C2 sırasını kurar (tek seferlik tarama; ~yarım saat)
    python -I scripts/embed_chunks.py run                   # hedefe kadar vektörler (Ctrl+C güvenli; sürdürülebilir)
    python -I scripts/embed_chunks.py ek                    # kuyruktan sonra gelen yeni kararları vektörler
    python -I scripts/embed_chunks.py status [--verify]

C2 sırası: (a) üst kurul kararları TÜM yıllar (HGK, CGK, İBK, Danıştay İDDK/VDDK/İBK, Başkanlar Kurulları),
(b) mevcut kapsam karar_tarihi >= 2020-09-29 (yeniden→eskiye). 2020 öncesi (c) ayrı karar: hedef dosyasında "c" yok.
Hedef: data/semantic/chunk-hedef.json -> {"tiers": ["a", "b"]}; her parçadan önce yeniden okunur.

Arşive yalnız `mode=ro` ile bakar. Ana vektörleme (`embed_archive.py`) ile aynı run.lock'u kullanır (ikisi birlikte çalışmaz).
Parça = tmp yaz + fsync + os.replace → yarım parça görünmez. Ölçek: ana dizinin dondurulmuş scale.npy'si (yeniden kalibre edilmez).
Parça biçimi (c######.npz / e######.npz): id, rowid, date, source, court, text_len (karar başına); doc (parça→karar sırası),
k (parça no), start, end (karakter, karar metninde [start:end]), vec (int8, parça × 768, TAM boyut).
"""

from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent))
import embed_archive as ea  # noqa: E402
from embed_archive import OUT, D_PREFIX, Q_PREFIX, DIM, log  # noqa: E402

CHUNK, STRIDE = 480, 416  # iğne testi parametreleri (needle_eval.py): 64 jeton örtüşme
SHARD_DOCS = 2_000
CSHARDS = OUT / "chunk-shards"
TEST_DIR = OUT / "chunk-test"
DATE_FLOOR = 20200929  # canlı dizin kapsamı
# Üst kurullar: Yargıtay HGK/CGK/Büyük Genel Kurul/İçtihadı Birleştirme/Başkanlar Kurulu, Danıştay İDDK/VDDK/İBK/DBGK, AYM Genel Kurul.
BOARD_RE = re.compile(
    r"hukuk genel kurul|ceza genel kurul|b[uü]y[uü]k genel kurul|i[cç]tihad[ıi]? birle[sş]tirme|"
    r"daireleri ba[sş]kanlar kurul|dava daireleri kurul|ba[sş]kanlar kurul|"
    r"^genel kurul|dan[ıi][sş]tay.*genel kurul|dan[ıi][sş]tay.*birle[sş]tirme",
    re.IGNORECASE)


def fold(text: str) -> str:
    return text.replace("İ", "i").replace("I", "ı").lower()


def is_board(court: str) -> bool:
    return bool(BOARD_RE.search(fold(court or "")))


# ---------- parçalama ----------
def chunk_spans(tok, texts: list[str]) -> list[list[tuple[int, int]]]:
    """Her karar için [(başlangıç_karakter, bitiş_karakter)]: 480 jeton, adım 416; boş metin → parça yok."""
    enc = tok(texts, add_special_tokens=False, return_offsets_mapping=True, truncation=False)
    result = []
    for offsets in enc["offset_mapping"]:
        n = len(offsets)
        spans = []
        for s in range(0, max(1, n - (CHUNK - STRIDE)), STRIDE):
            if s >= n:
                break
            e = min(s + CHUNK, n)
            spans.append((int(offsets[s][0]), int(offsets[e - 1][1])))
        result.append(spans)
    return result


def build_shard(model, con, scale, courts, queue_rows) -> dict | None:
    rows = ea.fetch_rows(con, queue_rows)
    keep = [int(r) for r in queue_rows if int(r) in rows]
    if not keep:
        return None
    docs = [rows[r] for r in keep]  # (id, court, text_len, text, source, karar_tarihi)
    spans = chunk_spans(model.tokenizer, [d[3] for d in docs])
    owner, ks, starts, ends, texts = [], [], [], [], []
    for i, (doc, doc_spans) in enumerate(zip(docs, spans)):
        for k, (a, b) in enumerate(doc_spans):
            if b <= a:
                continue
            owner.append(i)
            ks.append(k)
            starts.append(a)
            ends.append(b)
            texts.append(f"{D_PREFIX}{doc[1]}\n{doc[3][a:b]}")
    if not texts:
        return None
    order = np.argsort([len(t) for t in texts])  # benzer uzunlukları birlikte kodla (hız)
    vec = np.empty((len(texts), DIM), np.int8)
    for s in range(0, len(order), 2048):
        part = order[s:s + 2048]
        vec[part] = ea.quantize(ea.encode(model, [texts[i] for i in part]), scale)
    new_courts = list(courts)
    cid = ea.court_ids(new_courts, [d[1] for d in docs])
    if len(new_courts) != len(courts):
        courts[:] = new_courts
        ea.atomic_json(OUT / "courts.json", courts)
    return dict(
        id=np.array([d[0] for d in docs]), rowid=np.array(keep, np.int64),
        date=np.array([ea.date_int(d[5]) for d in docs], np.int32), source=ea.source_ids([d[4] for d in docs]),
        court=cid, text_len=np.array([d[2] for d in docs], np.int32),
        doc=np.array(owner, np.uint32), k=np.array(ks, np.uint16),
        start=np.array(starts, np.uint32), end=np.array(ends, np.uint32), vec=vec)


# ---------- kuyruk ----------
def cmd_queue(_args) -> None:
    path = OUT / "chunk-queue.npz"
    if path.exists():
        sys.exit("chunk-queue.npz zaten var (sabit). Yeniden kurmak için önce silin; parçalar sıraya bağlıdır.")
    started = time.time()
    main_rowid, main_date, _src, max_rowid = ea.load_queue()
    con = ea.connect()
    log("chunk-kuyruk: üst kurul taraması başlıyor (tüm arşiv, yalnız rowid+court)")
    court_flag: dict[str, bool] = {}
    board_rows, board_dates = [], []
    cursor = con.execute("SELECT rowid, court, karar_tarihi FROM docs WHERE rowid<=?", (int(max_rowid),))
    seen = 0
    while True:
        chunk = cursor.fetchmany(200_000)
        if not chunk:
            break
        for rid, court, day in chunk:
            flag = court_flag.get(court)
            if flag is None:
                flag = court_flag[court] = is_board(court or "")
            if flag:
                board_rows.append(rid)
                board_dates.append(ea.date_int(day))
        seen += len(chunk)
        log(f"  tarandı {seen}, üst kurul {len(board_rows)} ({time.time() - started:.0f} sn)")
    boards = np.array(board_rows, np.int64)
    bdates = np.array(board_dates, np.int64)
    boards = boards[np.lexsort((-boards, -bdates))]  # yeniden→eskiye
    in_board = np.isin(main_rowid, boards)
    tier_b = main_rowid[(main_date >= DATE_FLOOR) & ~in_board]  # ana kuyruk zaten yeniden→eskiye
    rowid = np.concatenate([boards, tier_b])
    tier = np.concatenate([np.zeros(len(boards), np.uint8), np.ones(len(tier_b), np.uint8)])
    ea.atomic_save(path, rowid=rowid, tier=tier, max_rowid=np.int64(max_rowid))
    ea.atomic_json(OUT / "chunk-courts-kurul.json", sorted(c for c, f in court_flag.items() if f))
    if not (OUT / "chunk-hedef.json").exists():
        ea.atomic_json(OUT / "chunk-hedef.json", {"tiers": ["a", "b"]})
    log(f"chunk-kuyruk hazır: (a) üst kurul {len(boards)}, (b) 2020-09-29 sonrası {len(tier_b)}; "
        f"üst kurul sayılan daire adları chunk-courts-kurul.json'da ({time.time() - started:.0f} sn)")


def load_cqueue():
    z = np.load(OUT / "chunk-queue.npz")
    return z["rowid"], z["tier"], int(z["max_rowid"])


def goal(tier: np.ndarray) -> int:
    try:
        wanted = json.loads((OUT / "chunk-hedef.json").read_text(encoding="utf-8"))["tiers"]
    except (OSError, ValueError, KeyError):
        wanted = []
    allowed = {"a": 0, "b": 1, "c": 2}
    top = max((allowed[t] for t in wanted if t in allowed), default=-1)  # kademeler sıralı: istenen en son kademeye kadar
    return int((tier <= top).sum())


def spath(n: int, prefix: str = "c") -> Path:
    return CSHARDS / f"{prefix}{n:06d}.npz"


def shard_ok(path: Path) -> bool:
    try:
        with np.load(path) as z:
            return z["vec"].shape[1] == DIM and len(z["doc"]) == len(z["vec"]) == len(z["start"]) and len(z["id"]) == len(z["rowid"])
    except Exception:  # noqa: BLE001
        return False


def start_run(quiet_if_locked=False):
    for need in ("scale.npy", "meta.json", "sources.json"):
        if not (OUT / need).exists():
            sys.exit(f"{need} yok: ana vektörleme betiğinin çıktıları gerekli.")
    CSHARDS.mkdir(parents=True, exist_ok=True)
    lock = ea.Lock()
    if not lock.acquire():
        if quiet_if_locked:
            return None
        sys.exit("Başka bir vektörleme süreci çalışıyor (run.lock).")
    for stale in CSHARDS.glob("*.tmp"):
        stale.unlink()
    ea.keep_awake()
    return lock


def cmd_run(_args) -> None:
    if not (OUT / "chunk-queue.npz").exists():
        sys.exit("Önce `queue` çalıştırın.")
    lock = start_run()  # noqa: F841
    rowid, tier, _ = load_cqueue()
    scale = np.load(OUT / "scale.npy")
    courts = ea.courts_table()
    first = 0
    while first < len(rowid) and spath(first).exists():
        first += 1
    for back in (first - 1, first - 2):
        if back >= 0 and not shard_ok(spath(back)):
            log(f"bozuk parça {back}: yeniden yapılacak")
            spath(back).unlink()
            first = min(first, back)
    if first * SHARD_DOCS >= goal(tier):
        log(f"hedef tamam ({first * SHARD_DOCS} ≥ {goal(tier)}); çıkılıyor")
        return
    model = ea.load_model()
    con = ea.connect()
    log(f"chunk başlıyor: parça {first}, hedef {goal(tier)} karar")
    n, started, done_docs, done_chunks = first, time.time(), 0, 0
    try:
        while n * SHARD_DOCS < goal(tier):
            if spath(n).exists():
                n += 1
                continue
            ea.wait_until_safe()
            lo, hi = n * SHARD_DOCS, min((n + 1) * SHARD_DOCS, len(rowid))
            t0 = time.time()
            data = build_shard(model, con, scale, courts, rowid[lo:hi])
            if data is not None:
                ea.atomic_save(spath(n), **data)
                done_chunks += len(data["vec"])
            done_docs += hi - lo
            rate = done_docs / (time.time() - started)
            left = (goal(tier) - hi) / rate / 3600
            log(f"parça {n}: {0 if data is None else len(data['id'])}/{hi - lo} karar, "
                f"{0 if data is None else len(data['vec'])} parça, {time.time() - t0:.0f} sn, kademe {'ab'[int(tier[lo])]}, "
                f"{done_chunks / (time.time() - started):.0f} parça/sn, kalan ≈ {max(left, 0):.1f} sa, GPU {ea.gpu_temp()} °C")
            n += 1
    except KeyboardInterrupt:
        log("Durduruldu (Ctrl+C): tamamlanmış parçalar korunur")


def cmd_ek(_args) -> None:
    """Kuyruktan SONRA arşive eklenen kararlar (rowid > chunk-queue max_rowid) — e######.npz."""
    if not (OUT / "chunk-queue.npz").exists():
        sys.exit("Önce `queue` çalıştırın.")
    lock = start_run(quiet_if_locked=True)  # noqa: F841
    if lock is None:
        log("chunk-ek: başka vektörleme sürüyor; sonra tekrar çalıştırın")
        return
    _r, _t, max_rowid = load_cqueue()
    scale = np.load(OUT / "scale.npy")
    courts = ea.courts_table()
    done: set[str] = set()
    last = -1
    for path in sorted(CSHARDS.glob("e*.npz")):
        with np.load(path) as z:
            done.update(z["id"].tolist())
        last = int(path.stem[1:])
    con = ea.connect()
    todo = [r[0] for r in con.execute("SELECT rowid, id FROM docs WHERE rowid > ? ORDER BY rowid", (max_rowid,))
            if r[1] not in done]
    if not todo:
        log("chunk-ek: yeni karar yok")
        return
    model = ea.load_model()
    log(f"chunk-ek: {len(todo)} yeni karar")
    for start in range(0, len(todo), SHARD_DOCS):
        ea.wait_until_safe()
        last += 1
        data = build_shard(model, con, scale, courts, np.array(todo[start:start + SHARD_DOCS], np.int64))
        if data is not None:
            ea.atomic_save(spath(last, "e"), **data)
        log(f"chunk-ek parçası {last}: {len(todo[start:start + SHARD_DOCS])} karar")


# ---------- küçük deneme ----------
def cmd_sample(args) -> None:
    """Canlı/ana çıktıya DOKUNMAZ: ana kuyruktan eşit aralıklı N karar → chunk-test/; süre, boyut, ofset ve ortadan-sorgu denetimi."""
    ea.OUT.mkdir(parents=True, exist_ok=True)
    TEST_DIR.mkdir(parents=True, exist_ok=True)
    rowid, _d, _s, _m = ea.load_queue()
    picks = rowid[np.linspace(0, len(rowid) - 1, args.docs).astype(int)]
    scale = np.load(OUT / "scale.npy")
    courts = ea.courts_table()
    con = ea.connect()
    model = ea.load_model()
    t0 = time.time()
    data = build_shard(model, con, scale, courts, picks)
    secs = time.time() - t0
    assert data is not None
    ea.atomic_save(TEST_DIR / "c000000.npz", **data)
    n_docs, n_chunks = len(data["id"]), len(data["vec"])
    size = (TEST_DIR / "c000000.npz").stat().st_size
    print(f"{n_docs} karar → {n_chunks} parça (karar başına {n_chunks / n_docs:.1f}); {secs:.0f} sn = {n_chunks / secs:.0f} parça/sn; "
          f"dosya {size / 1e6:.1f} MB (parça başına {size / n_chunks:.0f} bayt)")
    # tahmin
    print(f"tahmin 3M karar: ≈ {3e6 * n_chunks / n_docs / 1e6:.1f} M parça, ≈ {3e6 * n_chunks / n_docs / (n_chunks / secs) / 3600:.0f} sa, "
          f"≈ {3e6 * size / n_docs / 1e9:.0f} GB")
    # ofset denetimi + niceleme + ortadan sorgu
    rows = ea.fetch_rows(con, data["rowid"])
    texts = {int(r): rows[int(r)][3] for r in data["rowid"]}
    rid_of_doc = data["rowid"]
    bad = 0
    for j in range(n_chunks):
        text = texts[int(rid_of_doc[data["doc"][j]])]
        a, b = int(data["start"][j]), int(data["end"][j])
        if not (0 <= a < b <= len(text)):
            bad += 1
    print(f"ofset sınır hatası: {bad}")
    full = data["vec"].astype(np.float32) * scale
    cover = []
    for i in range(n_docs):
        mask = data["doc"] == i
        L = len(texts[int(rid_of_doc[i])])
        cover.append(int(data["end"][mask].max()) / max(L, 1) if mask.any() else 0)
    print(f"kapsama (son parça sonu / metin uzunluğu) ortalama {np.mean(cover):.3f}, min {np.min(cover):.3f}")
    rng = np.random.default_rng(1)
    long_docs = [i for i in range(n_docs) if (data["doc"] == i).sum() >= 4]
    chosen = list(rng.choice(long_docs, size=min(30, len(long_docs)), replace=False))
    queries, targets = [], []
    for i in chosen:
        text = texts[int(rid_of_doc[i])]
        mid = len(text) // 2
        snippet = " ".join(text[mid:mid + 400].split()[1:30])
        queries.append(Q_PREFIX + snippet)
        targets.append(i)
    qv = ea.encode(model, queries)
    scores = qv @ full.T
    per_doc = np.full((len(queries), n_docs), -9.0, np.float32)
    for j in range(len(queries)):
        np.maximum.at(per_doc[j], data["doc"], scores[j])
    ranks = [int((per_doc[j] > per_doc[j, t]).sum()) + 1 for j, t in enumerate(targets)]
    print(f"ortadan 30 kelimelik alıntı → karar sırası (örnek havuzunda {n_docs} karar): ilk-1 {np.mean(np.array(ranks) <= 1):.2f}, "
          f"ilk-5 {np.mean(np.array(ranks) <= 5):.2f}; sıralar {ranks}")
    # niceleme sağlığı: fp32 yeniden kodla, int8 ile kosinüs
    sel = rng.choice(n_chunks, size=min(200, n_chunks), replace=False)
    fresh = ea.encode(model, [f"{D_PREFIX}{rows[int(rid_of_doc[data['doc'][j]])][1]}\n"
                              f"{texts[int(rid_of_doc[data['doc'][j]])][data['start'][j]:data['end'][j]]}" for j in sel])
    deq = full[sel]
    cos = (deq * fresh).sum(1) / (np.linalg.norm(deq, axis=1) * np.linalg.norm(fresh, axis=1))
    sat = float((np.abs(data["vec"]) == 127).mean())
    print(f"int8 kosinüs ort {cos.mean():.5f} min {cos.min():.5f}; doygun (±127) oran {sat:.5f}")


def cmd_status(args) -> None:
    if not (OUT / "chunk-queue.npz").exists():
        print("chunk-kuyruk yok.")
        return
    rowid, tier, _ = load_cqueue()
    main = sorted(CSHARDS.glob("c*.npz")) if CSHARDS.exists() else []
    extra = sorted(CSHARDS.glob("e*.npz")) if CSHARDS.exists() else []
    contiguous = 0
    while contiguous < len(rowid) and spath(contiguous).exists():
        contiguous += 1
    covered = min(contiguous * SHARD_DOCS, len(rowid))
    print(f"kuyruk: {len(rowid)} karar (a={(tier == 0).sum()}, b={(tier == 1).sum()}) | hedef {goal(tier)} | tamam {covered} "
          f"({100 * covered / max(len(rowid), 1):.1f}%) | parça {len(main)} (ardışık {contiguous}), ek {len(extra)}")
    print(f"disk: {sum(p.stat().st_size for p in main + extra) / 1e9:.2f} GB")
    if args.verify:
        print("bozuk parça:", [p.name for p in main + extra if not shard_ok(p)] or "yok")


def main() -> None:
    if hasattr(sys.stdout, "reconfigure"):
        sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd", required=True)
    for name, fn in (("sample", cmd_sample), ("queue", cmd_queue), ("run", cmd_run), ("ek", cmd_ek), ("status", cmd_status)):
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)
        if name == "sample":
            p.add_argument("--docs", type=int, default=300)
        if name == "status":
            p.add_argument("--verify", action="store_true")
    args = parser.parse_args()
    args.fn(args)


if __name__ == "__main__":
    main()

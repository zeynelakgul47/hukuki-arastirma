"""Otomatik, kaynağa dayalı ölçüm seti ("mahkemenin kendi sorusu") — Ek 1.

Yalnız arşive `mode=ro` ile bakar; GPU, run.lock ve embed betiklerine dokunmaz.

Komutlar:
    python -I scripts/olcum_oto.py uret         # kademe-a HGK/CGK kararlarından uyuşmazlık cümleleri
                                                # -> data/olcum-ictihat/oto-adaylar.json, oto-sorular.json (400)
    python -I scripts/olcum_oto.py atif         # hedef künyesini anan sonraki kararlar -> ilgili_ids (oto-sorular.json'a yazar)
    python -I scripts/olcum_oto.py olc <etiket> # kelime/anlamsal/karma ölçümü -> sonuc-oto-<etiket>.json (kaldığı yerden sürer)
    python -I scripts/olcum_oto.py ozet <etiket>

Soru = mahkemenin kendi yazdığı uyuşmazlık cümlesi (model üretimi değil). Hedef = o karar.
Sızıntı: soru cümlesi hedefte birebir geçer; kelime yöntemi için asıl ölçüt atıflı alt kümedir.
"""

from __future__ import annotations

import json
import random
import re
import sqlite3
import sys
import time
from collections import defaultdict
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE = ROOT / "data" / "arsiv-index.sqlite"
QUEUE = ROOT / "data" / "semantic" / "chunk-queue.npz"
OUT = ROOT / "data" / "olcum-ictihat"
SEED = 20261116
N_SELECT = 400

CAP = "A-ZÇĞİÖŞÜ"
# Hukuk Genel Kurulu: "... gelen uyuşmazlık; <soru> noktasında toplanmaktadır."
HGK_RE = re.compile(
    r"uyuşmazlık(?:lar)?\s*[;:,]?\s*(?P<q>(?:(?!\.\s+[" + CAP + r"]).){20,700}?)\s*"
    r"(?:nokta(?:s[ıi]|lar[ıi])nda|husus(?:u|lar[ıi])nda|konu(?:su|lar[ıi])nda)\s+toplanmaktad[ıi]r",
    re.S,
)
# Ceza Genel Kurulu: "... çözümlenmesi gereken uyuşmazlık; <soru> ilişkindir/noktasında toplanmaktadır."
CGK_RE = re.compile(
    r"(?:çözümlenmesi|çözülmesi)\s+gereken\s+uyuşmazlık(?:lar)?\s*[;:,]\s*(?P<q>(?:(?!\.\s+[" + CAP + r"]).){25,700}?)\s*"
    r"(?:noktalar[ıi]nda\s+toplanmaktad[ıi]r|ilişkindir|ilişkin\s+olup|toplanmaktad[ıi]r|noktas[ıi]ndad[ıi]r)",
    re.S,
)
LEAD_RE = re.compile(r"^(?:ise|ise,|ve|ile|ise;|olup|ise:)\s+", re.I)


def connect() -> sqlite3.Connection:
    con = sqlite3.connect(f"file:{ARCHIVE.as_posix()}?mode=ro", uri=True, timeout=60)
    con.execute("PRAGMA query_only=ON")
    return con


def kind_of(source: str, court: str) -> str | None:
    c = (court or "").lower().replace("i̇", "i")
    if source == "yargitay" and "hukuk genel" in c:
        return "HGK"
    if source == "yargitay" and "ceza genel" in c:
        return "CGK"
    return None


def clean(q: str) -> str | None:
    q = re.sub(r"\s+", " ", q).strip()
    q = q.strip(" ;:,-")
    q = LEAD_RE.sub("", q)
    if len(q.split()) < 8:
        return None
    return q


def extract(text: str, kind: str):
    rx = HGK_RE if kind == "HGK" else CGK_RE
    best = None
    for m in rx.finditer(text):
        q = m.group("q")
        # aynı eşleşmede yinelenen "uyuşmazlık" varsa en dar (sondaki) parçayı al
        if "uyuşmazlık" in q.lower():
            tail = re.split(r"(?i)uyuşmazlık(?:lar)?(?:ın|ın|ı)?\s*[;:,]?\s*", q)[-1]
            q = tail if len(tail.split()) >= 8 else q
        q = clean(q)
        if q:
            best = (q, m.start("q"), m.end("q"))
            break
    return best


def cmd_uret() -> None:
    z = np.load(QUEUE)
    rows = np.sort(z["rowid"][z["tier"] == 0]).astype(np.int64).tolist()
    con = connect()
    cands, scanned, t0 = [], 0, time.time()
    for s in range(0, len(rows), 400):
        part = rows[s:s + 400]
        marks = ",".join("?" * len(part))
        for rid, did, source, court, esas, karar, tarih, text in con.execute(
            f"SELECT rowid, id, source, court, esas_no, karar_no, karar_tarihi, text FROM docs WHERE rowid IN ({marks})", part
        ):
            kind = kind_of(source, court or "")
            if not kind:
                continue
            scanned += 1
            hit = extract(text or "", kind)
            if hit:
                q, a, b = hit
                cands.append({"id": did, "rowid": rid, "kind": kind, "court": court, "esas_no": esas, "karar_no": karar,
                              "tarih": tarih, "soru": q, "konum": [a, b], "text_len": len(text or "")})
        if (s // 400) % 20 == 0:
            print(f"{s + len(part)}/{len(rows)} satır, tarananHGK/CGK={scanned}, aday={len(cands)}, {time.time() - t0:.0f} sn", flush=True)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "oto-adaylar.json").write_text(json.dumps(cands, ensure_ascii=False), encoding="utf-8")
    by = defaultdict(int)
    for c in cands:
        by[c["kind"]] += 1
    print("taranan HGK/CGK:", scanned, "aday:", dict(by))
    select(cands)


def year_of(tarih: str | None) -> str:
    return (tarih or "")[:4] or "?"


def select(cands: list[dict]) -> None:
    rnd = random.Random(SEED)
    groups = defaultdict(list)
    for c in cands:
        groups[(c["kind"], year_of(c["tarih"]))].append(c)
    for g in groups.values():
        rnd.shuffle(g)
    keys = sorted(groups)
    chosen = []
    while len(chosen) < N_SELECT and any(groups[k] for k in keys):
        for k in keys:
            if groups[k] and len(chosen) < N_SELECT:
                chosen.append(groups[k].pop())
    chosen.sort(key=lambda c: (c["kind"], c["tarih"] or ""))
    for n, c in enumerate(chosen):
        c["n"] = n
    (OUT / "oto-sorular.json").write_text(json.dumps(chosen, ensure_ascii=False, indent=1), encoding="utf-8")
    yil = defaultdict(int)
    for c in chosen:
        yil[(c["kind"], year_of(c["tarih"])[:3] + "x")] += 1
    print(f"seçilen {len(chosen)}:", dict(sorted(yil.items())))


def cmd_atif() -> None:
    """Hedef künyesini ("2016 1264" ve "2018 392" ikisi birden) anan, hedeften SONRA verilmiş kararlar = ilgili_ids."""
    sorular = json.loads((OUT / "oto-sorular.json").read_text(encoding="utf-8"))
    con = connect()
    for q in sorular:
        for stale in ("ilgili", "atif_adayi"):
            q.pop(stale, None)
        e, k = q["esas_no"].replace("/", " "), q["karar_no"].replace("/", " ")
        if q["esas_no"] in ("-", "", "0") or q["karar_no"] in ("-", "", "0"):
            q["ilgili_ids"], q["atif_toplam"] = [], 0
            continue
        rows = [r for (r,) in con.execute("SELECT rowid FROM body_fts WHERE body_fts MATCH ? LIMIT 600", (f'"{e}" AND "{k}"',))]
        out = []
        for s in range(0, len(rows), 300):
            part = rows[s:s + 300]
            for rid, did, esas, karar, tarih in con.execute(
                f"SELECT rowid, id, esas_no, karar_no, karar_tarihi FROM docs WHERE rowid IN ({','.join('?' * len(part))})", part
            ):
                if did == q["id"] or rid == q["rowid"] or (esas == q["esas_no"] and karar == q["karar_no"]):
                    continue
                if (tarih or "") > (q["tarih"] or ""):
                    out.append(did)
        q["ilgili_ids"], q["atif_toplam"] = out[:200], len(out)
        print(q["n"], q["kind"], q["esas_no"], q["karar_no"], "atıf:", len(out), flush=True)
    (OUT / "oto-sorular.json").write_text(json.dumps(sorular, ensure_ascii=False, indent=1), encoding="utf-8")
    sub = [q for q in sorular if q["atif_toplam"] >= 3]
    print(f"atıflı alt küme (>=3): {len(sub)} / {len(sorular)}")


STOP = set("""olup olmadığı olmadığına olmadığının belirlenmesine belirlenmesi noktasında toplanmaktadır ilişkin ilişkindir
olarak sonucu halinde bulunup bulunmadığı gerekip gerekmediği hangi ilgili ayrıca bunun buna bununla davacı davalı
sanık sanığın somut olayda dava davanın hususu hakkında uyarınca nedeniyle üzerine ancak yoksa mümkün
olmayacağı gerektiği hükmün yapılması yapılıp yapılmadığı olduğu gerekmektedir""".split())


def pick_words(archive, soru: str) -> list[str]:
    """Kural tabanlı: ≥5 harfli içerik sözcükleri arasından arşivde en nadir (ama ≥30 kez geçen) 3 sözcük."""
    toks = []
    for w in re.findall(r"[0-9A-Za-zÇĞİÖŞÜçğıöşü]+", soru):
        wl = w.replace("İ", "i").replace("I", "ı").lower()
        if len(wl) >= 5 and wl not in STOP and wl not in toks and not wl.isdigit():
            toks.append(wl)
    counts = archive.term_counts(toks[:14], cap=20000) or {}
    ok = sorted((c, w) for w, c in counts.items() if c >= 30)
    return [w for _, w in ok[:3]]


def cmd_olc(tag: str) -> None:
    import asyncio
    import os
    import tempfile
    from types import SimpleNamespace

    sys.path[:0] = [str(ROOT), str(ROOT / "vendor" / "yargi-mcp"), str(ROOT / "vendor" / "mevzuat-mcp")]
    os.environ.setdefault("MVE_SEMANTIC_DIR", str(ROOT / "data" / "semantic-serve"))
    os.environ.setdefault("MVE_SEMANTIC_THREADS", "2")
    from fastmcp import Client, FastMCP
    from hukuki_mcp.cache import IctihatCache
    from hukuki_mcp.index import ArchiveIndex
    from hukuki_mcp.semantic import SemanticIndex
    from hukuki_mcp.tools_v2 import register

    out_path = OUT / f"sonuc-oto-{tag}.json"
    sorular = json.loads((OUT / "oto-sorular.json").read_text(encoding="utf-8"))
    state = SemanticIndex(Path(os.environ["MVE_SEMANTIC_DIR"])).state()
    present: set[str] = set()
    for seg in state.segments:
        present.update(str(x) for x in np.asarray(seg.ids))
    done = {}
    if out_path.exists():
        done = {r["n"]: r for r in json.loads(out_path.read_text(encoding="utf-8"))["sonuclar"]}
    archive = ArchiveIndex()

    async def main() -> None:
        app = FastMCP("olcum")
        register(app, IctihatCache(Path(tempfile.mkdtemp()) / "c.sqlite"), archive, SimpleNamespace(states={}))
        results = list(done.values())
        async with Client(app) as client:
            for q in sorular:
                if q["n"] in done:
                    continue
                words = await asyncio.to_thread(pick_words, archive, q["soru"])
                arms = {"kelime": {"kelimeler": words, "yontem": "kelime"},
                        "anlamsal": {"soru": q["soru"], "yontem": "anlamsal"},
                        "karma": {"kelimeler": words, "soru": q["soru"], "yontem": "karma"}}
                item = {"n": q["n"], "id": q["id"], "kind": q["kind"], "tarih": q["tarih"], "kelimeler": words,
                        "anlamsal_dizinde": q["id"] in present, "atif_toplam": q.get("atif_toplam", 0), "yontemler": {}}
                rel = set(q.get("ilgili_ids", []))
                rel_present = {i for i in rel if i in present}
                item["ilgili_dizinde"] = len(rel_present)
                for arm, params in arms.items():
                    t0 = time.time()
                    try:
                        data = (await client.call_tool("arsiv_ara", {**params, "limit": 50, "page": 1})).data
                        ids = [r["id"] for r in data.get("results", [])]
                        err = data.get("error")
                    except Exception as exc:  # noqa: BLE001
                        ids, err = [], f"{type(exc).__name__}: {str(exc)[:160]}"
                    item["yontemler"][arm] = {
                        "sira": next((i for i, x in enumerate(ids, 1) if x == q["id"]), None), "n": len(ids),
                        "ilgili_ilk50": len(rel & set(ids)), "ilgili_dizinde_ilk50": len(rel_present & set(ids)),
                        "hata": err, "sn": round(time.time() - t0, 1)}
                results.append(item)
                print(q["n"], q["kind"], words, {a: r["sira"] for a, r in item["yontemler"].items()}, flush=True)
                out_path.write_text(json.dumps({"surum": tag, "sonuclar": sorted(results, key=lambda r: r["n"])},
                                               ensure_ascii=False, indent=1), encoding="utf-8")

    asyncio.run(main())


def cmd_ozet(tag: str) -> None:
    d = json.loads((OUT / f"sonuc-oto-{tag}.json").read_text(encoding="utf-8"))["sonuclar"]
    print(f"{tag}: {len(d)} soru")
    for arm in ("kelime", "anlamsal", "karma"):
        # hedef sırası: anlamsal/karma için yalnız hedefi anlamsal dizinde olanlar; kelime için hepsi (sızıntı: bkz. Ek 1)
        pool = [r for r in d if arm == "kelime" or r["anlamsal_dizinde"]]

        def top(k):
            return sum(1 for r in pool if (r["yontemler"][arm]["sira"] or 999) <= k)

        errs = sum(1 for r in d if r["yontemler"][arm]["hata"])
        line = f"{arm:9} hedef n={len(pool)} ilk1={top(1)} ilk10={top(10)} ilk50={top(50)} hata={errs}"
        for esik in (3, 1):
            sub = [r for r in d if r["atif_toplam"] >= esik and r["ilgili_dizinde"] >= 1]
            den = sum(r["ilgili_dizinde"] for r in sub)
            num = sum(r["yontemler"][arm]["ilgili_dizinde_ilk50"] for r in sub)
            line += f" | atıf>={esik}: {len(sub)} soru, ilgili ilk-50 " + (f"{num}/{den}={num / den:.3f}" if den else "yok")
        print(line)


def main() -> None:
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    if cmd == "uret":
        cmd_uret()
    elif cmd == "atif":
        cmd_atif()
    elif cmd == "olc":
        cmd_olc(sys.argv[2])
    elif cmd == "ozet":
        cmd_ozet(sys.argv[2])
    else:
        sys.exit(__doc__)


if __name__ == "__main__":
    main()

"""Dimdik konu başlıkları ile arama kalitesi ölçümü (yalnız ölçüm; derleme içeriği ürüne girmez).

Mantık: bir konu başlığı altında derleyenin seçtiği kararlar "bulunursa iyi olur" kümesidir (eksik küme: alt sınır ölçer).
Sorgu = başlığın kendisi (soru) ve başlıktan türeyen en çok 4 anahtar kelime. Üç kol: kelime / anlamsal / karma.
Ölçüt: ilk-10'daki küme üyesi sayısı (kesinlik@10, alt sınır) ve ilk-50'de en az bir üye var mı (isabet@50).

  python -I scripts/olcum_dimdik.py sec                 # konuları seç -> data/derleme-dimdik/konular.json
  python -I scripts/olcum_dimdik.py olc <etiket> [N]    # ölç (kaldığı yerden sürer) -> sonuc-<etiket>.json
  python -I scripts/olcum_dimdik.py ozet <etiket> [<etiket2>]
"""

import asyncio
import gzip
import json
import os
import random
import re
import sys
import tempfile
import time
from collections import defaultdict
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "vendor" / "yargi-mcp"))
sys.path.insert(0, str(ROOT / "vendor" / "mevzuat-mcp"))
os.environ.setdefault("MVE_SEMANTIC_DIR", str(ROOT / "data" / "semantic-serve"))
os.environ.setdefault("MVE_SEMANTIC_THREADS", "2")
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

DIR = ROOT / "data" / "derleme-dimdik"
MIN_UYE, N_KONU, SEED = 20, 60, 20261128
STOP = set("ve ile veya bir bu şu olan olarak için ise gibi daha çok en de da ki mi hukuk hukuku hukukunda "
           "halinde halde durumunda kararlar kararı emsal sözleşmesi sözleşmesinin madde kanun kanunu".split())


def sade(s: str) -> str:
    s = re.sub(r"^[\s\W]*(?:[IVXLC]+|[A-ZÇĞİÖŞÜ]|\d+(?:\.\d+)*)[\.\)]\s+", "", s.strip())
    return re.sub(r"\s+", " ", s).strip()


def kelimeler(baslik: str) -> list[str]:
    out = []
    for w in re.findall(r"[0-9A-Za-zÇĞİÖŞÜçğıöşü]+", baslik.replace("İ", "i").replace("I", "ı").lower()):
        if len(w) >= 4 and w not in STOP and w not in out:
            out.append(w)
    return out[:4]


def sec() -> None:
    uye: dict[tuple[str, str], list[str]] = defaultdict(list)
    for kod in ("kira", "itiraz"):
        eslesme = {e["id"]: e for e in json.loads((DIR / f"eslesme-{kod}.json").read_text(encoding="utf-8"))}
        for l in gzip.open(DIR / f"{kod}.jsonl.gz", "rt", encoding="utf-8"):
            r = json.loads(l)
            e = eslesme.get(r["id"])
            if e and e["durum"] == "tek" and r["konu"]:
                uye[(kod, r["konu"][-1])].append(e["arsiv"][0])
    adaylar = []
    for (kod, baslik), ids in uye.items():
        b = sade(baslik)
        if len(set(ids)) >= MIN_UYE and len(kelimeler(b)) >= 2 and len(b) >= 12:
            adaylar.append({"kod": kod, "baslik": b, "soru": b[:240], "kelimeler": kelimeler(b), "uyeler": sorted(set(ids))})
    random.Random(SEED).shuffle(adaylar)
    sec_ = adaylar[:N_KONU]
    for n, k in enumerate(sec_, 1):
        k["n"] = n
    (DIR / "konular.json").write_text(json.dumps(sec_, ensure_ascii=False, indent=1), encoding="utf-8")
    print(f"aday konu {len(adaylar)}, seçilen {len(sec_)}")
    for k in sec_[:8]:
        print(k["n"], k["kod"], len(k["uyeler"]), k["kelimeler"], "|", k["baslik"][:90])


async def olc(tag: str, limit_n: int | None) -> None:
    from fastmcp import Client, FastMCP

    from hukuki_mcp.cache import IctihatCache
    from hukuki_mcp.index import ArchiveIndex
    from hukuki_mcp.tools_v2 import register

    konular = json.loads((DIR / "konular.json").read_text(encoding="utf-8"))[:limit_n]
    if tag.startswith("dogal"):  # başlık yerine doğal soru cümlesi (sorular-dogal.json), kelimeler aynı
        dogal = json.loads((DIR / "sorular-dogal.json").read_text(encoding="utf-8"))
        for k in konular:
            k["soru"] = dogal[str(k["n"])]
    cikti = DIR / f"sonuc-{tag}.json"
    sonuc = json.loads(cikti.read_text(encoding="utf-8")) if cikti.exists() else []
    yapilan = {s["n"] for s in sonuc}
    app = FastMCP("dimdik")
    register(app, IctihatCache(Path(tempfile.mkdtemp()) / "c.sqlite"), ArchiveIndex(), SimpleNamespace(states={}))
    async with Client(app) as client:
        for k in konular:
            if k["n"] in yapilan:
                continue
            uye = set(k["uyeler"])
            item = {"n": k["n"], "kod": k["kod"], "baslik": k["baslik"], "uye_sayisi": len(uye), "kollar": {}}
            kollar = {"kelime": {"kelimeler": k["kelimeler"], "yontem": "kelime"},
                      "anlamsal": {"soru": k["soru"], "yontem": "anlamsal"},
                      "karma": {"kelimeler": k["kelimeler"], "soru": k["soru"], "yontem": "karma"}}
            idler = {}
            for ad, params in kollar.items():
                t0 = time.time()
                try:
                    out = (await client.call_tool("arsiv_ara", {**params, "limit": 50, "page": 1})).data
                    rows = out.get("results", [])
                    ids = [r.get("id") for r in rows]
                    idler[ad] = ids
                    item["kollar"][ad] = {"n": len(ids), "uye_ilk10": sum(i in uye for i in ids[:10]),
                                          "uye_ilk50": sum(i in uye for i in ids[:50]),
                                          "hata": out.get("error"), "sn": round(time.time() - t0, 1)}
                except Exception as exc:  # noqa: BLE001
                    item["kollar"][ad] = {"n": 0, "uye_ilk10": 0, "uye_ilk50": 0, "hata": f"{type(exc).__name__}: {str(exc)[:150]}",
                                          "sn": round(time.time() - t0, 1)}
            # Türetilmiş kollar (yalnız karşılaştırma; üründe yok): kelime önde / 1:1 (kelime ilk)
            if idler.get("kelime") is not None and idler.get("anlamsal") is not None:
                kw, sem = idler["kelime"], [i for i in idler["anlamsal"] if i not in set(idler["kelime"])]
                kw_once = (kw + sem)[:50]
                bir = [x for pair in zip(kw, sem) for x in pair] + kw[len(sem):] + sem[len(kw):]
                for ad, ids in (("kelime_once", kw_once), ("bir_bir", bir[:50])):
                    item["kollar"][ad] = {"n": len(ids), "uye_ilk10": sum(i in uye for i in ids[:10]),
                                          "uye_ilk50": sum(i in uye for i in ids[:50]), "hata": None, "sn": 0.0}
            sonuc.append(item)
            cikti.write_text(json.dumps(sonuc, ensure_ascii=False, indent=1), encoding="utf-8")
            print(k["n"], k["kelimeler"], {a: (v["uye_ilk10"], v["uye_ilk50"]) for a, v in item["kollar"].items()}, flush=True)


def ozet(tags: list[str]) -> None:
    for tag in tags:
        d = json.loads((DIR / f"sonuc-{tag}.json").read_text(encoding="utf-8"))
        print(f"== {tag}: {len(d)} konu")
        for ad in ("kelime", "anlamsal", "karma", "kelime_once", "bir_bir"):
            v = [x["kollar"][ad] for x in d if ad in x["kollar"]]
            ok = [x for x in v if not x["hata"]]
            p10 = sum(x["uye_ilk10"] for x in ok) / max(1, 10 * len(ok))
            isabet = sum(1 for x in ok if x["uye_ilk50"] > 0) / max(1, len(ok))
            bos = sum(1 for x in v if x["n"] == 0)
            sn = sum(x["sn"] for x in v) / max(1, len(v))
            print(f"{ad:<9} kesinlik@10(alt sınır)={p10:.3f}  isabet@50={isabet:.2f}  boş={bos}  hata={len(v)-len(ok)}  ort_sn={sn:.1f}")


if __name__ == "__main__":
    c = sys.argv[1]
    if c == "sec":
        sec()
    elif c == "olc":
        asyncio.run(olc(sys.argv[2], int(sys.argv[3]) if len(sys.argv) > 3 else None))
    elif c == "ozet":
        ozet(sys.argv[2:])
